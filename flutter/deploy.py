#!/usr/bin/env python3
"""Build and publish committed Flutter releases on the local machine."""

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile


DEFAULT_CONFIG = Path(".config/release.json")
BUILD_COMMANDS = {"web": "web", "ios": "ipa", "android": "appbundle", "macos": "macos"}
MOBILE_ARTIFACTS = {"ios": "app.ipa", "android": "app.aab"}
FASTLANE_CREDENTIALS = {"ios": ("key_id", "issuer_id", "key_filepath"), "android": ("json_key",)}
FASTLANE_ACTIONS = {
    "ios": """    api_key = app_store_connect_api_key(
      key_id: ENV.fetch("FLUTTER_RELEASE_KEY_ID"),
      issuer_id: ENV.fetch("FLUTTER_RELEASE_ISSUER_ID"),
      key_filepath: ENV.fetch("FLUTTER_RELEASE_KEY_FILEPATH"),
    )
    upload_to_testflight(
      api_key: api_key,
      app_identifier: ENV.fetch("FLUTTER_RELEASE_APP_ID"),
      ipa: ENV.fetch("FLUTTER_RELEASE_ARTIFACT"),
      skip_waiting_for_build_processing: ENV.fetch("FLUTTER_RELEASE_SKIP_WAITING") == "true",
    )
""",
    "android": """    upload_to_play_store(
      track: ENV.fetch("FLUTTER_RELEASE_TRACK"),
      package_name: ENV.fetch("FLUTTER_RELEASE_APP_ID"),
      json_key: ENV.fetch("FLUTTER_RELEASE_JSON_KEY"),
      aab: ENV.fetch("FLUTTER_RELEASE_ARTIFACT"),
    )
""",
}


class ReleaseError(Exception):
    pass


def config_fields(value, section, required, **fields):
    if not isinstance(value, dict):
        raise ReleaseError(f"{section} must be an object.")
    for name in value.keys() - fields.keys():
        raise ReleaseError(f"Unknown option: {section}.{name}.")
    for name in required - value.keys():
        raise ReleaseError(f"Missing option: {section}.{name}.")
    for name, item in value.items():
        kind = fields[name]
        if (type(item) is not kind or (kind is str and not item.strip())
                or (kind is list and not all(isinstance(part, str) and part for part in item))):
            raise ReleaseError(f"Invalid option: {section}.{name}.")


def validate_relative_path(value, option):
    path = Path(value)
    if path == Path(".") or path.is_absolute() or ".." in path.parts:
        raise ReleaseError(f"{option} must be a path inside the project.")


def render(values, flavor):
    return [value.replace("{flavor}", flavor) for value in values]


def validate_mobile_publish(target, publish, section):
    platform_fields = {"skip_waiting_for_build_processing": bool} if target == "ios" else {"track": str}
    config_fields(publish, section, {"label"},
                  fastfile=str, label=str, app_id_env=str, artifact_env=str,
                  metadata=str, credentials=dict, **platform_fields)
    env_names = [publish[name] for name in ("app_id_env", "artifact_env") if name in publish]
    for name in ("fastfile", "metadata"):
        if name in publish:
            validate_relative_path(publish[name], f"{section}.{name}")
    required = {"app_id_env", "artifact_env"} if "fastfile" in publish else {"credentials"}
    if target == "android" and "fastfile" not in publish:
        required.add("track")
    missing = required - publish.keys()
    if missing:
        raise ReleaseError(f"Missing option: {section}.{sorted(missing)[0]}.")
    if "credentials" in publish:
        keys = FASTLANE_CREDENTIALS[target]
        config_fields(publish["credentials"], f"{section}.credentials",
                      set(keys), **dict.fromkeys(keys, dict))
        for name, settings in publish["credentials"].items():
            config_fields(settings, f"{section}.credentials.{name}", {"env"}, env=str, default=str)
            env_names.append(settings["env"])
    if len(set(env_names)) != len(env_names) or not all(
        re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", name) for name in env_names
    ):
        raise ReleaseError(f"Invalid environment names in {section}.")


class ReleaseConfig:
    def __init__(self, path):
        path = Path(path).expanduser().resolve()
        data = json.loads(path.read_text(encoding="utf-8"))
        config_fields(data, "release config", {"flavors", "targets"},
                      project_dir=str, output_dir=str, setup=dict, prepare=list, flavors=dict, targets=dict)
        self.root = (path.parent / data.get("project_dir", ".")).resolve()
        self.output_dir = data.get("output_dir", "~/flutter-releases")
        self.prepare = data.get("prepare", [])
        if self.prepare:
            validate_relative_path(self.prepare[0], "prepare")
        self.setup = data.get("setup", {})
        config_fields(self.setup, "setup", set(), create_if_missing=dict, command=list)
        for name, content in self.setup.get("create_if_missing", {}).items():
            validate_relative_path(name, "setup.create_if_missing")
            if not isinstance(content, str):
                raise ReleaseError(f"setup.create_if_missing.{name} must contain text.")
        self.flavors = {
            name: options for name, options in data["flavors"].items()
            if not name.startswith("_")
        }
        self.targets = data["targets"]
        if not self.flavors or not self.targets:
            raise ReleaseError("Configure at least one active flavor and one target.")

        target_options = {
            "web": {"required_files": list, "version_bootstrap": bool},
            "ios": {},
            "android": {"signing_properties": str, "store_file_base": str,
                        "bundle_dir": str, "mapping_file": str},
            "macos": {"app_dir": str},
        }
        for target, options in self.targets.items():
            label = f"targets.{target}"
            if target not in BUILD_COMMANDS:
                raise ReleaseError(f"Unsupported target: {target}.")
            publish_options = {} if target == "macos" else {"publish": dict}
            config_fields(options, label, set(), build_args=list,
                          **publish_options, **target_options[target])
            for name in ("signing_properties", "bundle_dir", "mapping_file", "app_dir"):
                if name in options:
                    validate_relative_path(options[name], f"{label}.{name}")
            for name in options.get("required_files", []):
                validate_relative_path(name, f"{label}.required_files")
            if "publish" not in options:
                continue
            publish = options["publish"]
            if target == "web":
                config_fields(publish, f"{label}.publish", {"subdir"},
                              subdir=str, upload_well_known=bool)
                if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", publish["subdir"]):
                    raise ReleaseError(f"Invalid option: {label}.publish.subdir.")
            else:
                validate_mobile_publish(target, publish, f"{label}.publish")

        for flavor, options in self.flavors.items():
            label = f"flavors.{flavor}"
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", flavor):
                raise ReleaseError(f"Invalid flavor name: {flavor}.")
            config_fields(options, label, {"targets"},
                          targets=list, app_id=str, host=str, web_root=str, copy_files=dict)
            for source, destination in options.get("copy_files", {}).items():
                validate_relative_path(source, f"{label}.copy_files")
                if not isinstance(destination, str):
                    raise ReleaseError(f"{label}.copy_files.{source} must be a destination path.")
                validate_relative_path(destination, f"{label}.copy_files.{source}")
            validate_targets(self, flavor, options["targets"])
            requires_app_id = "ios" in options["targets"] or (
                "android" in options["targets"] and self.can_publish(flavor, "android")
            )
            if requires_app_id and "app_id" not in options:
                raise ReleaseError(f"Missing option: {label}.app_id.")
            if ("host" in options) != ("web_root" in options):
                raise ReleaseError(f"Configure both host and web_root in {label}.")
            if "host" in options:
                if not re.fullmatch(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_-]*@)?[a-zA-Z0-9][a-zA-Z0-9.-]*",
                                    options["host"]):
                    raise ReleaseError(f"Invalid option: {label}.host.")
                if not re.fullmatch(r"(?:/[a-zA-Z0-9_-][a-zA-Z0-9._-]*)+", options["web_root"]):
                    raise ReleaseError(f"Invalid option: {label}.web_root.")

    def can_publish(self, flavor, target):
        return ("publish" in self.targets[target]
                and (target != "web" or "host" in self.flavors[flavor]))

    def web_files(self):
        return ("index.html", *self.targets["web"].get("required_files", []))


def run(command, *, cwd=None, env=None, log=None, capture=False):
    print("+", shlex.join(map(str, command)), flush=True)
    if capture:
        return subprocess.run(
            command, cwd=cwd, env=env, check=True, text=True, stdout=subprocess.PIPE
        ).stdout.strip()
    if log is None:
        subprocess.run(command, cwd=cwd, env=env, check=True)
        return None
    with log.open("a", encoding="utf-8") as output:
        output.write(f"+ {shlex.join(map(str, command))}\n")
        output.flush()
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace",
        )
        assert process.stdout is not None
        try:
            for line in process.stdout:
                print(line, end="", flush=True)
                output.write(line)
            status = process.wait()
        except BaseException:
            process.terminate()
            process.wait()
            raise
        if status:
            raise subprocess.CalledProcessError(status, command)


def validate_targets(config, flavor, targets):
    if not targets or len(set(targets)) != len(targets):
        raise ReleaseError("Select each target exactly once.")
    unsupported = set(targets) - set(config.targets).intersection(config.flavors[flavor]["targets"])
    if unsupported:
        raise ReleaseError(f"{flavor} does not support: {', '.join(sorted(unsupported))}")


@contextlib.contextmanager
def release_lock(config):
    common = Path(run(["git", "rev-parse", "--git-common-dir"], cwd=config.root, capture=True))
    if not common.is_absolute():
        common = config.root / common
    # Share the lock with deployment worktrees that still use the original script.
    with (common.resolve() / "release.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ReleaseError("Another release is running for this repository.") from error
        yield


def clean_commit(config):
    if run(["git", "status", "--porcelain", "--untracked-files=normal"], cwd=config.root, capture=True):
        raise ReleaseError("Commit or remove all worktree changes before building a release.")
    return run(["git", "rev-parse", "HEAD"], cwd=config.root, capture=True)


def check_flutter(config):
    return json.loads(run(["flutter", "--version", "--machine"], cwd=config.root, capture=True))


def check_fastlane(config):
    run(["fastlane", "--version"], cwd=config.root, capture=True)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def checksums(directory):
    result = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ReleaseError(f"Unexpected symlink in release: {path}")
        if path.is_file():
            result[path.relative_to(directory).as_posix()] = sha256(path)
    return result


def copy_android_signing(config, snapshot):
    options = config.targets["android"]
    settings = options["signing_properties"]
    source = config.root / settings
    if not source.is_file():
        raise ReleaseError(f"Android signing configuration not found: {source}")
    text = source.read_text(encoding="utf-8")
    match = re.search(r"(?m)^(\s*storeFile\s*[=:]\s*)([^\r\n]+)$", text)
    if not match:
        raise ReleaseError(f"{settings} must contain storeFile.")
    store = Path(match.group(2).strip())
    if not store.is_absolute():
        store = (config.root / options.get("store_file_base", "android/app") / store).resolve()
    if not store.is_file():
        raise ReleaseError(f"Android signing keystore not found: {store}")
    if any(character in str(store) for character in "\\\n\r"):
        raise ReleaseError("Android keystore path contains unsupported characters.")
    rewritten = text[:match.start(2)] + str(store) + text[match.end(2):]
    destination = snapshot / settings
    destination.write_text(rewritten, encoding="utf-8")
    destination.chmod(0o600)


def only_file(paths, description):
    files = list(paths)
    if len(files) != 1 or not files[0].is_file():
        raise ReleaseError(f"Expected exactly one {description}, found {len(files)}.")
    return files[0]


def verify_ipa(path, app_id, version):
    try:
        with zipfile.ZipFile(path) as archive:
            info_files = [
                name for name in archive.namelist()
                if len(Path(name).parts) == 3
                and name.startswith("Payload/")
                and name.endswith(".app/Info.plist")
            ]
            if len(info_files) != 1:
                raise ReleaseError("IPA must contain exactly one app Info.plist.")
            info = plistlib.loads(archive.read(info_files[0]))
    except (zipfile.BadZipFile, plistlib.InvalidFileException) as error:
        raise ReleaseError("Cannot read the IPA's app metadata.") from error
    version_name, separator, build_number = version.partition("+")
    if not separator or not build_number:
        raise ReleaseError("The release version must include a build number.")
    expected = {
        "CFBundleIdentifier": app_id,
        "CFBundleShortVersionString": version_name,
        "CFBundleVersion": build_number,
    }
    for key, value in expected.items():
        if str(info.get(key)) != value:
            raise ReleaseError(
                f"IPA {key} is {info.get(key)!r}; expected {value!r}."
            )


def setup_path(root, name):
    path = root / name
    if root not in path.resolve().parents:
        raise ReleaseError(f"Flavor setup path must stay inside the project: {path}")
    return path


def configure_flavor(config, flavor, root, *, env=None, log=None):
    files = config.flavors[flavor].get("copy_files", {})
    copies = [(setup_path(root, source), setup_path(root, destination))
              for source, destination in files.items()]
    initial_files = [(setup_path(root, name), content)
                     for name, content in config.setup.get("create_if_missing", {}).items()]
    for source, destination in copies:
        if not source.is_file():
            raise ReleaseError(f"Missing flavor configuration file: {source}")
        if not destination.parent.is_dir():
            raise ReleaseError(f"Missing destination directory: {destination.parent}")
        if destination.exists() and not destination.is_file():
            raise ReleaseError(f"Invalid flavor configuration destination: {destination}")
    for path, _ in initial_files:
        if path.exists() and not path.is_file():
            raise ReleaseError(f"Invalid flavor setup file: {path}")
    for source, destination in copies:
        shutil.copyfile(source, destination)
    for path, content in initial_files:
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as file:
                file.write(content)

    command = config.setup.get("command", [])
    if command:
        run(render(command, flavor), cwd=root, env=env, log=log)
    if config.prepare:
        run([sys.executable, *render(config.prepare, flavor)], cwd=root, env=env, log=log)


def build_artifacts(config, snapshot, release, flavor, targets, log, dart, version):
    run(["flutter", "pub", "get", "--enforce-lockfile"], cwd=snapshot, log=log)
    env = os.environ.copy()
    env["PATH"] = str(dart.parent) + os.pathsep + env.get("PATH", "")
    configure_flavor(config, flavor, snapshot, env=env, log=log)
    run(["flutter", "analyze"], cwd=snapshot, log=log)
    artifacts = release / "artifacts"
    artifacts.mkdir()
    for target in targets:
        options = config.targets[target]
        command = ["flutter", "build", BUILD_COMMANDS[target], *render(options.get("build_args", []), flavor)]
        if target == "web":
            run(command, cwd=snapshot, log=log)
            web = snapshot / "build/web"
            for required in config.web_files():
                if not (web / required).is_file():
                    raise ReleaseError(f"Missing web build output: {required}")
            if options.get("version_bootstrap", False):
                version_web_bootstrap(web / "index.html", version)
            shutil.copytree(web, artifacts / "web")
            continue

        symbols = release / "symbols" / target
        symbols.mkdir(parents=True)
        run([*command, f"--split-debug-info={symbols}"], cwd=snapshot, log=log)
        if not any(symbols.rglob("*.symbols")):
            raise ReleaseError(f"Missing {target} Dart debug symbols.")
        if target == "ios":
            ipa = only_file((snapshot / "build/ios/ipa").glob("*.ipa"), "IPA")
            verify_ipa(ipa, config.flavors[flavor]["app_id"], version)
            shutil.copy2(ipa, artifacts / MOBILE_ARTIFACTS[target])
            archives = list((snapshot / "build/ios/archive").glob("*.xcarchive"))
            if len(archives) != 1 or not (archives[0] / "dSYMs").is_dir():
                raise ReleaseError("Expected one iOS archive with dSYMs.")
            shutil.copytree(archives[0] / "dSYMs", symbols / "dSYMs")
        elif target == "android":
            bundle_dir = options.get("bundle_dir", "build/app/outputs/bundle/release")
            aab = only_file((snapshot / bundle_dir.replace("{flavor}", flavor)).glob("*.aab"), "AAB")
            shutil.copy2(aab, artifacts / MOBILE_ARTIFACTS[target])
            mapping_file = options.get("mapping_file", "build/app/outputs/mapping/release/mapping.txt")
            mapping = snapshot / mapping_file.replace("{flavor}", flavor)
            if mapping.is_file():
                shutil.copy2(mapping, symbols / "mapping.txt")
        else:
            app_dir = options.get("app_dir", "build/macos/Build/Products/Release")
            apps = list((snapshot / app_dir.replace("{flavor}", flavor)).glob("*.app"))
            if len(apps) != 1 or not apps[0].is_dir():
                raise ReleaseError(f"Expected exactly one macOS app, found {len(apps)}.")
            run(["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(apps[0]),
                 str(artifacts / "macos.zip")], cwd=snapshot, log=log)
        if config.can_publish(flavor, target):
            publish = options["publish"]
            lane = release / "publish" / target / "fastlane"
            lane.mkdir(parents=True)
            fastfile = lane / "Fastfile"
            if "fastfile" in publish:
                shutil.copy2(snapshot / publish["fastfile"], fastfile)
            else:
                fastfile.write_text(
                    f"default_platform(:{target})\n\nplatform :{target} do\n  lane :release do\n"
                    f"{FASTLANE_ACTIONS[target]}  end\nend\n",
                    encoding="utf-8",
                )
            if "metadata" in publish:
                shutil.copytree(snapshot / publish["metadata"], lane / "metadata")


def version_web_bootstrap(index, version):
    build_number = version.partition("+")[2]
    if not build_number:
        raise ReleaseError("The release version must include a build number.")
    html, replacements = re.subn(
        r'(?<=src=")flutter_bootstrap\.js(?:\?v=[^"]*)?(?=")',
        f"flutter_bootstrap.js?v={build_number}",
        index.read_text(encoding="utf-8"),
    )
    if replacements != 1:
        raise ReleaseError("Expected exactly one flutter_bootstrap.js reference in web/index.html.")
    index.write_text(html, encoding="utf-8")


def build(config, args, *, expected_commit=None):
    validate_targets(config, args.flavor, args.target)
    commit = clean_commit(config)
    if expected_commit is not None and commit != expected_commit:
        raise ReleaseError("The worktree commit changed after the release was confirmed.")
    flutter = check_flutter(config)
    toolchain = {"python": platform.python_version(), "platform": platform.platform()}
    if {"ios", "macos"} & set(args.target):
        toolchain["xcode"] = run(["xcodebuild", "-version"], cwd=config.root, capture=True)
    output = Path(args.output_dir).expanduser().resolve() if args.output_dir else (
        config.root / Path(config.output_dir).expanduser()
    ).resolve()
    if output == config.root or config.root in output.parents:
        raise ReleaseError("The release directory must be outside the worktree.")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    name = f"{stamp}-{args.flavor}-{commit[:12]}"
    print(f"Building {args.flavor} {', '.join(args.target)} from {commit}")
    with tempfile.TemporaryDirectory(prefix=".flutter-build-", dir=output) as temp:
        temporary = Path(temp)
        snapshot, release = temporary / "source", temporary / "release"
        snapshot.mkdir()
        release.mkdir(mode=0o700)
        archive = temporary / "source.tar"
        run(["git", "archive", "--format=tar", f"--output={archive}", commit], cwd=config.root)
        run(["tar", "-xf", str(archive), "-C", str(snapshot)])
        if "android" in args.target and "signing_properties" in config.targets["android"]:
            copy_android_signing(config, snapshot)
        version_match = re.search(r"(?m)^version:\s*(\S+)", (snapshot / "pubspec.yaml").read_text())
        if not version_match:
            raise ReleaseError("pubspec.yaml has no version.")
        log = release / "build.log"
        version = version_match.group(1)
        build_artifacts(config, snapshot, release, args.flavor, args.target, log,
                        Path(flutter["flutterRoot"]) / "bin/dart", version)
        info = config.flavors[args.flavor]
        manifest = {
            "schema": 1,
            "flavor": args.flavor,
            "targets": args.target,
            "commit": commit,
            "version": version,
            "created_utc": stamp,
            "flutter": {key: flutter[key] for key in ("frameworkVersion", "frameworkRevision", "dartSdkVersion")},
            "toolchain": toolchain,
            "app_id": info.get("app_id"),
            "web_host": info.get("host"),
            "web_root": info.get("web_root"),
            "checksums": checksums(release),
        }
        if "web" in args.target:
            manifest["web_subdir"] = (
                config.targets["web"]["publish"]["subdir"]
                if config.can_publish(args.flavor, "web") else None
            )
        if "android" in args.target and config.can_publish(args.flavor, "android"):
            track = config.targets["android"]["publish"].get("track")
            if track is not None:
                manifest["android_track"] = track
        (release / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        destination = output / name
        release.rename(destination)
        print(f"Release built: {destination}")
        return destination


def verify_release(config, directory):
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest.get("schema") != 1 or manifest.get("flavor") not in config.flavors:
        raise ReleaseError("Unsupported or invalid release manifest.")
    flavor = manifest["flavor"]
    targets = manifest.get("targets")
    if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
        raise ReleaseError("Invalid targets in release manifest.")
    validate_targets(config, flavor, targets)
    for key, config_key in (("app_id", "app_id"), ("web_host", "host"), ("web_root", "web_root")):
        if manifest.get(key) != config.flavors[flavor].get(config_key):
            raise ReleaseError(f"Release {key} does not match the configured destination.")
    if "web" in targets and config.can_publish(flavor, "web"):
        # Schema 1 releases created before external configuration always used /pwa.
        if manifest.get("web_subdir", "pwa") != config.targets["web"]["publish"]["subdir"]:
            raise ReleaseError("Release web subdirectory does not match the configured destination.")
    if "android" in targets and config.can_publish(flavor, "android"):
        track = config.targets["android"]["publish"].get("track")
        if track is not None and manifest.get("android_track", "internal") != track:
            raise ReleaseError("Release Android track does not match the configured destination.")
        if track is None and "android_track" in manifest:
            raise ReleaseError("Release Android track is missing from the current configuration.")
    expected = manifest.get("checksums")
    if not isinstance(expected, dict) or not expected:
        raise ReleaseError("Release has no checksums.")
    for relative, digest in expected.items():
        if not isinstance(relative, str) or not isinstance(digest, str):
            raise ReleaseError("Invalid release checksum entry.")
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ReleaseError("Invalid release checksum path.")
        file = directory / path
        if file.is_symlink() or not file.is_file() or sha256(file) != digest:
            raise ReleaseError(f"Release file is missing or changed: {relative}")
    for area in ("artifacts", "symbols"):
        path = directory / area
        if path.exists():
            actual = {f"{area}/{name}" for name in checksums(path)}
            recorded = {name for name in expected if name.startswith(f"{area}/")}
            if actual != recorded:
                raise ReleaseError(f"Unexpected or missing files in {area}.")
    for target in targets:
        if target in MOBILE_ARTIFACTS:
            lane = f"publish/{target}/fastlane/Fastfile"
            artifact = f"artifacts/{MOBILE_ARTIFACTS[target]}"
            if artifact not in expected or (config.can_publish(flavor, target) and lane not in expected):
                raise ReleaseError(f"Missing checksums for {target} release files.")
            metadata = directory / f"publish/{target}/fastlane/metadata"
            prefix = f"publish/{target}/fastlane/metadata/"
            actual = {prefix + name for name in checksums(metadata)} if metadata.exists() else set()
            recorded = {name for name in expected if name.startswith(prefix)}
            if actual != recorded:
                raise ReleaseError(f"Unexpected or missing {target} metadata files.")
        elif target == "macos" and "artifacts/macos.zip" not in expected:
            raise ReleaseError("Missing checksum for the macOS release.")
        elif target == "web":
            if any(f"artifacts/web/{name}" not in expected for name in config.web_files()):
                raise ReleaseError("Missing checksums for required web files.")
    return manifest


def confirm(message):
    print(message)
    if input("Type 'publish' to continue: ").strip() != "publish":
        raise ReleaseError("Publication cancelled.")


def publication_destination(config, flavor, target):
    info = config.flavors[flavor]
    publish = config.targets[target]["publish"]
    if target == "web":
        return f"{info['host']}:{info['web_root']}/{publish['subdir']}"
    label = publish["label"]
    if target == "android" and "track" in publish:
        label = f"{label} / {publish['track']}"
    return f"{label} ({info['app_id']})"


def record_publication(directory, target, destination, status):
    entry = {
        "time_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "target": target,
        "destination": destination,
        "status": status,
    }
    with (directory / "publications.jsonl").open("a", encoding="utf-8") as records:
        records.write(json.dumps(entry) + "\n")


def mobile_publish_env(config, options, app_id, artifact):
    env = os.environ.copy()
    env["FLUTTER_RELEASE_APP_ID"] = app_id
    env["FLUTTER_RELEASE_ARTIFACT"] = str(artifact)
    for name, value in (("app_id_env", app_id), ("artifact_env", str(artifact))):
        if name in options:
            env[options[name]] = value
    for name, settings in options.get("credentials", {}).items():
        variable = settings["env"]
        value = env.get(variable) or settings.get("default")
        if not value:
            raise ReleaseError(f"Missing publication credential setting: {variable}.")
        if name in {"key_filepath", "json_key"}:
            value = str((config.root / Path(value).expanduser()).resolve())
        env[variable] = value
        env[f"FLUTTER_RELEASE_{name.upper()}"] = value
    if "track" in options:
        env["FLUTTER_RELEASE_TRACK"] = options["track"]
    env["FLUTTER_RELEASE_SKIP_WAITING"] = str(
        options.get("skip_waiting_for_build_processing", True)
    ).lower()
    return env


def publish(config, args, *, confirm_publication=True):
    directory = Path(args.release).expanduser().resolve()
    manifest = verify_release(config, directory)
    target = args.target
    flavor = manifest["flavor"]
    if target not in manifest["targets"] or not config.can_publish(flavor, target):
        raise ReleaseError(f"{target} is not a publishable target in this release.")
    info = config.flavors[flavor]
    options = config.targets[target]["publish"]
    if target in {"ios", "android"}:
        check_fastlane(config)
    destination = publication_destination(config, flavor, target)
    if confirm_publication:
        confirm(f"Publish {flavor} {target} version {manifest['version']} from {manifest['commit']} to {destination}?")
    else:
        print(f"Publishing {flavor} {target} version {manifest['version']} from {manifest['commit']} to {destination}")
    log = directory / "publish.log"
    record_destination = destination if target == "web" or "track" in options else info["app_id"]
    record_publication(directory, target, record_destination, "started")
    try:
        if target == "web":
            web = directory / "artifacts/web"
            root = info["web_root"]
            remote_path = f"{root}/{options['subdir']}"
            command = f"rm -rf -- {remote_path} && mkdir -p {remote_path}"
            upload_well_known = options.get("upload_well_known", False)
            if upload_well_known:
                if not (web / ".well-known").is_dir():
                    raise ReleaseError("Required web artifact is missing: .well-known")
                command += f" {root}/.well-known"
            run(["ssh", info["host"], command], log=log)
            run(["scp", "-r", str(web) + "/.", f"{destination}/"], log=log)
            if upload_well_known:
                run(["scp", "-r", str(web / ".well-known") + "/.",
                     f"{info['host']}:{root}/.well-known/"], log=log)
        else:
            artifact = directory / "artifacts" / MOBILE_ARTIFACTS[target]
            if not artifact.is_file():
                raise ReleaseError(f"Missing {target} artifact.")
            env = mobile_publish_env(config, options, info["app_id"], artifact)
            run(["fastlane", target, "release"], cwd=directory / "publish" / target, env=env, log=log)
    except (OSError, subprocess.CalledProcessError, ReleaseError):
        try:
            record_publication(directory, target, record_destination, "failed")
        except OSError as error:
            print(f"Could not record publication failure: {error}", file=sys.stderr)
        print(f"Publication failed; it may be partial. See {log}", file=sys.stderr)
        raise
    try:
        record_publication(directory, target, record_destination, "succeeded")
    except OSError as error:
        raise ReleaseError(f"Publication succeeded but its result could not be recorded: {error}") from error
    print(f"Publication completed. See {log}")


def select_options(label, options):
    print(f"\n{label}:")
    for index, option in enumerate(options, start=1):
        print(f"  {index}. {option}")
    while True:
        choice = input("Select one or more names or numbers, separated by commas (q to cancel): ").strip()
        if choice.lower() == "q":
            raise ReleaseError("Release cancelled.")
        values = [value.strip().lower() for value in choice.split(",")]
        selected = []
        for value in values:
            if value.isascii() and value.isdigit() and 1 <= int(value) <= len(options):
                selected.append(options[int(value) - 1])
            elif value in options:
                selected.append(value)
            else:
                break
        else:
            if len(set(selected)) == len(selected):
                return selected
        print("Invalid selection. Choose each listed option at most once.")


def ask_automatic_publish():
    while True:
        answer = input("Publish automatically after all builds succeed? [y/N]: ").strip().lower()
        if answer in ("", "n", "no"):
            return False
        if answer in ("y", "yes"):
            return True
        print("Enter yes or no.")


def interactive_release(config):
    flavors = select_options("Flavors", list(config.flavors))
    plan = []
    for flavor in flavors:
        available = config.flavors[flavor]["targets"]
        plan.append((flavor, select_options(f"Targets for {flavor}", available)))
    execute_release_plan(config, plan)


def execute_release_plan(config, plan, *, unattended=False):
    publishable = [(flavor, target) for flavor, targets in plan
                   for target in targets if config.can_publish(flavor, target)]
    automatic = bool(publishable) and (unattended or ask_automatic_publish())
    commit = clean_commit(config)
    print(f"\nRelease commit: {commit}")
    for flavor, targets in plan:
        print(f"  {flavor}: {', '.join(targets)}")
    if automatic:
        print("After every build succeeds, publish to:")
        for flavor, target in publishable:
            print(f"  {flavor} {target}: {publication_destination(config, flavor, target)}")
        for flavor, targets in plan:
            for target in targets:
                if not config.can_publish(flavor, target):
                    print(f"  {flavor} {target}: build only")
        if not unattended:
            confirm("Approve all listed deployments?")
        if any(target in ("ios", "android") for _, target in publishable):
            check_fastlane(config)
    else:
        print("Build only; no automatic publication.")

    releases = []
    for flavor, targets in plan:
        args = argparse.Namespace(flavor=flavor, target=targets, output_dir=None)
        directory = build(config, args, expected_commit=commit)
        releases.append((flavor, targets, directory))
    if not automatic:
        return

    if clean_commit(config) != commit:
        raise ReleaseError("The worktree commit changed during the builds; nothing was published.")
    for flavor, targets, directory in releases:
        manifest = verify_release(config, directory)
        if (manifest["commit"] != commit or manifest["flavor"] != flavor
                or manifest["targets"] != targets):
            raise ReleaseError("Built release does not match the confirmed plan; nothing was published.")
    for flavor, targets, directory in releases:
        for target in targets:
            if config.can_publish(flavor, target):
                publish(config, argparse.Namespace(release=directory, target=target),
                        confirm_publication=False)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Run without arguments to select flavors and targets interactively.",
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help=f"Release config relative to the working directory (default: {DEFAULT_CONFIG})")
    parser.add_argument("--all", action="store_true",
                        help="Build and publish all configured flavors and targets without prompts")
    commands = parser.add_subparsers(dest="command")
    configure_parser = commands.add_parser("configure", help="Set up one flavor in the project worktree")
    configure_parser.add_argument("--flavor", required=True)
    build_parser = commands.add_parser("build", help="Build and test a committed snapshot")
    build_parser.add_argument("--flavor", required=True)
    build_parser.add_argument("--target", required=True, action="append", choices=BUILD_COMMANDS)
    build_parser.add_argument("--output-dir")
    publish_parser = commands.add_parser("publish", help="Publish one verified release target")
    publish_parser.add_argument("release", help="Release directory produced by build")
    publish_parser.add_argument("--target", required=True, choices=("web", "ios", "android"))
    args = parser.parse_args()
    if args.all and args.command is not None:
        parser.error("--all cannot be combined with a subcommand.")
    try:
        config = ReleaseConfig(args.config)
        if args.command in ("build", "configure") and args.flavor not in config.flavors:
            raise ReleaseError(f"Unknown flavor: {args.flavor}. Available: {', '.join(config.flavors)}.")
        if args.command == "configure":
            configure_flavor(config, args.flavor, config.root)
            return 0
        with release_lock(config):
            if args.all:
                plan = [(flavor, options["targets"]) for flavor, options in config.flavors.items()]
                execute_release_plan(config, plan, unattended=True)
            elif args.command is None:
                interactive_release(config)
            elif args.command == "build":
                build(config, args)
            else:
                publish(config, args)
    except KeyboardInterrupt:
        print("\nRelease cancelled.", file=sys.stderr)
        return 130
    except (ReleaseError, OSError, ValueError, KeyError, subprocess.CalledProcessError, EOFError) as error:
        print(f"Release error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
