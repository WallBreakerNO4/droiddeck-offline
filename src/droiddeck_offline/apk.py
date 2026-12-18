"""APK inspection: package identity, trusted offline inventory, content integrity and signature."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .assets import (
    FORBIDDEN_PARTS,
    build_offline_manifest,
    validate_manifest,
)
from .config import load_channels, load_pin
from .errors import ConfigError, InspectionError
from .models import BuildMetadata, Channel, Pin
from .steam import render_valve_manifest

_SIGNER_LINE = re.compile(
    r"(?:Signer #\d+ certificate|V\d+(?:\.\d+)? Signer: certificate) SHA-256 digest:\s*([0-9a-fA-F]{64})"
)
_BADGING = re.compile(r"package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'")

_KEY_FILE_SUFFIXES = (".p12", ".jks", ".keystore", ".pfx", ".pk8", ".pem", ".key")


@dataclass(frozen=True)
class ApkReport:
    package_name: str
    version_code: int
    version_name: str
    signer_sha256: tuple[str, ...]
    manifest: dict[str, Any]
    manifest_sha256: str
    apk_sha256: str
    apk_size: int


def _default_root() -> Path:
    configured = os.environ.get("DROIDDECK_OFFLINE_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    cwd = Path.cwd().resolve()
    if (cwd / "config" / "pinned.json").is_file():
        return cwd
    return Path(__file__).resolve().parents[2]


def _trusted_config(
    pin: Pin | None,
    channel: Channel | str | None,
    expected_package: str,
) -> tuple[Pin, Channel]:
    root = _default_root()
    resolved_pin = pin if pin is not None else load_pin(root / "config" / "pinned.json")
    if channel is None:
        channels = load_channels(root / "config" / "channels.json")
        matches = [name for name, cfg in channels.items() if cfg.package == expected_package]
        if len(matches) != 1:
            raise InspectionError(f"no unique trusted channel owns package {expected_package!r}")
        return resolved_pin, matches[0]
    try:
        resolved_channel = channel if isinstance(channel, Channel) else Channel(channel)
    except ValueError as exc:
        raise InspectionError(f"unknown channel: {channel!r}") from exc
    return resolved_pin, resolved_channel


def _expected_metadata(
    pin: Pin,
    channel: Channel,
    expected_package: str,
    *,
    version: str | None,
    version_code: int | None,
    commit: str | None,
    tag: str | None,
    upstream_tag: str | None,
    pr: int | None,
) -> BuildMetadata:
    return BuildMetadata(
        channel=channel,
        package=expected_package,
        commit=commit if commit is not None else pin.upstream.commit,
        tag=tag if tag is not None else pin.upstream.tag,
        version=version if version is not None else pin.upstream.version,
        version_code=version_code if version_code is not None else pin.upstream.version_code,
        upstream_tag=upstream_tag if upstream_tag is not None else pin.upstream.tag,
        pr=pr if pr is not None else 0,
    )


def find_build_tools(android_sdk: Path | str | None = None) -> Path:
    candidates: list[Path] = []
    if android_sdk is not None:
        candidates.append(Path(android_sdk))
    else:
        for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
            value = os.environ.get(key)
            if value:
                candidates.append(Path(value))
        candidates += [
            Path.home() / "Android" / "Sdk",
            Path("/usr/local/lib/android/sdk"),
            Path("/opt/android-sdk"),
            Path("/usr/lib/android-sdk"),
        ]
    for root in candidates:
        build_tools = root / "build-tools"
        if not build_tools.is_dir():
            continue
        versions = sorted(
            (p for p in build_tools.iterdir() if p.is_dir() and all((p / n).is_file() for n in ("aapt", "apksigner", "zipalign"))),
            key=lambda p: [int(x) if x.isdigit() else 0 for x in p.name.split(".")],
        )
        if versions:
            return versions[-1]
    raise InspectionError("no Android build-tools with aapt, apksigner and zipalign were found")


def parse_aapt_badging(text: str) -> tuple[str, int, str]:
    match = _BADGING.search(text)
    if not match:
        raise InspectionError("aapt did not report a package identity")
    return match.group(1), int(match.group(2)), match.group(3)


def parse_apksigner_certs(text: str) -> tuple[str, ...]:
    found = {m.group(1).lower() for m in _SIGNER_LINE.finditer(text)}
    return tuple(sorted(found))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _forbidden(entries: list[str]) -> list[str]:
    problems: list[str] = []
    for name in entries:
        lowered = name.lower()
        # desktop-removal inventories are upstream's own removal lists (kde-remove.tsv.gzip), not KDE payloads.
        removal_inventory = lowered.startswith("assets/desktop-removal/")
        for part in FORBIDDEN_PARTS:
            if part in {"desktop-kde", "kde-"} and removal_inventory:
                continue
            if part in lowered:
                problems.append(f"forbidden content in APK: {name}")
                break
        if lowered.endswith(_KEY_FILE_SUFFIXES) or Path(lowered).name in {".env", "local.properties"}:
            problems.append(f"credential/key file in APK: {name}")
    return problems


def check_offline_entries(
    entries: list[str],
    manifest: dict[str, Any],
    expected_package: str,
    *,
    pin: Pin | None = None,
    channel: Channel | str | None = None,
    metadata: BuildMetadata | None = None,
) -> None:
    duplicates = sorted(name for name, count in Counter(entries).items() if count > 1)
    if duplicates:
        raise InspectionError("APK contains duplicate ZIP entries: " + ", ".join(duplicates[:12]))
    try:
        validate_manifest(manifest)
    except ConfigError as exc:
        raise InspectionError(f"invalid offline manifest: {exc}") from exc
    if manifest.get("package") != expected_package:
        raise InspectionError(f"offline manifest package {manifest.get('package')!r} != {expected_package!r}")
    problems = _forbidden(entries)
    if problems:
        raise InspectionError("; ".join(problems))
    required = {
        "assets/offline/manifest.json",
        "assets/offline/rootfs.tar.zst",
        "assets/offline/proton.tar.gzip",
        "assets/offline/steam/manifest",
        "assets/packs/proot.tar.zst",
        "assets/packs/directaudio.tar.zst",
    }
    for item in (manifest["rootfs"], manifest["proton"]):
        required.add("assets/" + str(item["asset"]))
    for part in manifest["steam"]["parts"]:
        required.add("assets/" + str(part["asset"]))
    present = set(entries)
    missing = sorted(required - present)
    if missing:
        raise InspectionError("APK is missing required offline assets: " + ", ".join(missing[:12]))
    expected_offline = {name for name in required if name.startswith("assets/offline/")}
    actual_offline = {name for name in entries if name.startswith("assets/offline/")}
    unexpected = sorted(actual_offline - expected_offline)
    if unexpected:
        raise InspectionError("unexpected offline assets in APK: " + ", ".join(unexpected[:12]))
    if pin is not None:
        resolved_channel = channel if isinstance(channel, Channel) else (Channel(channel) if channel is not None else None)
        if resolved_channel is None:
            try:
                resolved_channel = Channel(str(manifest.get("channel", "")))
            except ValueError as exc:
                raise InspectionError("offline manifest has an unknown channel") from exc
        try:
            expected_manifest = build_offline_manifest(pin, resolved_channel, expected_package, metadata=metadata)
        except ConfigError as exc:
            raise InspectionError(f"trusted configuration is invalid: {exc}") from exc
        if manifest != expected_manifest:
            raise InspectionError("offline manifest does not match the trusted configuration and planned metadata")


def _run(command: list[str], *, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, text=True, capture_output=True, env=env)


def _verify_entry(
    archive: zipfile.ZipFile,
    name: str,
    *,
    expected_sha256: str,
    expected_size: int,
    label: str,
) -> None:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise InspectionError(f"APK is missing {label}: {name}") from exc
    if info.is_dir():
        raise InspectionError(f"APK entry for {label} is a directory: {name}")
    digest = hashlib.sha256()
    total = 0
    try:
        with archive.open(info, "r") as handle:
            while True:
                chunk = handle.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > expected_size:
                    raise InspectionError(f"{label} in APK is larger than trusted size {expected_size}")
                digest.update(chunk)
    except InspectionError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError, NotImplementedError) as exc:
        raise InspectionError(f"corrupt APK entry for {label} ({name}): {exc}") from exc
    if total != expected_size:
        raise InspectionError(f"{label} size mismatch: expected {expected_size}, got {total}")
    actual = digest.hexdigest()
    if actual != expected_sha256:
        raise InspectionError(f"{label} SHA-256 mismatch: expected {expected_sha256}, got {actual}")


def _verify_trusted_assets(archive: zipfile.ZipFile, pin: Pin) -> None:
    examples: list[tuple[str, str, int, str]] = [
        ("assets/offline/rootfs.tar.zst", pin.rootfs.sha256, pin.rootfs.size, "rootfs"),
        ("assets/offline/proton.tar.gzip", pin.proton.sha256, pin.proton.size, "proton"),
        ("assets/packs/proot.tar.zst", pin.packs["proot"].sha256, pin.packs["proot"].size, "proot pack"),
        ("assets/packs/directaudio.tar.zst", pin.packs["directaudio"].sha256, pin.packs["directaudio"].size, "directaudio pack"),
    ]
    for part in pin.steam.parts:
        examples.append((f"assets/offline/steam/{part.file}", part.sha256, part.size, f"steam part {part.block}"))
    rendered_manifest = render_valve_manifest(pin.steam.channel, pin.steam.version, pin.steam.parts).encode("utf-8")
    examples.append(
        (
            "assets/offline/steam/manifest",
            hashlib.sha256(rendered_manifest).hexdigest(),
            len(rendered_manifest),
            "steam manifest",
        )
    )
    for name, sha256, size, label in examples:
        _verify_entry(archive, name, expected_sha256=sha256, expected_size=size, label=label)


def inspect_apk(
    apk: Path,
    *,
    expected_package: str,
    expected_signer_sha256: str | None = None,
    require_signed: bool = True,
    tools: Path | None = None,
    env: dict[str, str] | None = None,
    run: Any = None,
    pin: Pin | None = None,
    channel: Channel | str | None = None,
    expected_version: str | None = None,
    expected_version_code: int | None = None,
    expected_commit: str | None = None,
    expected_tag: str | None = None,
    expected_upstream_tag: str | None = None,
    expected_pr: int | None = None,
) -> ApkReport:
    if not apk.is_file():
        raise InspectionError(f"APK not found: {apk}")
    resolved_pin, resolved_channel = _trusted_config(pin, channel, expected_package)
    metadata = _expected_metadata(
        resolved_pin,
        resolved_channel,
        expected_package,
        version=expected_version,
        version_code=expected_version_code,
        commit=expected_commit,
        tag=expected_tag,
        upstream_tag=expected_upstream_tag,
        pr=expected_pr,
    )
    try:
        expected_manifest = build_offline_manifest(resolved_pin, resolved_channel, expected_package, metadata=metadata)
    except ConfigError as exc:
        raise InspectionError(f"trusted metadata is invalid: {exc}") from exc
    runner = run or _run
    build_tools = tools or find_build_tools()
    try:
        with zipfile.ZipFile(apk) as archive:
            names = archive.namelist()
            duplicates = sorted(name for name, count in Counter(names).items() if count > 1)
            if duplicates:
                raise InspectionError("APK contains duplicate ZIP entries: " + ", ".join(duplicates[:12]))
            if "assets/offline/manifest.json" not in names:
                raise InspectionError("APK has no assets/offline/manifest.json")
            manifest_raw = archive.read("assets/offline/manifest.json")
            try:
                manifest = json.loads(manifest_raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise InspectionError(f"invalid offline manifest in APK: {exc}") from exc
            if not isinstance(manifest, dict):
                raise InspectionError("offline manifest must be a JSON object")
            check_offline_entries(
                names,
                manifest,
                expected_package,
                pin=resolved_pin,
                channel=resolved_channel,
                metadata=metadata,
            )
            if manifest != expected_manifest:
                raise InspectionError("offline manifest does not match trusted metadata")
            _verify_trusted_assets(archive, resolved_pin)
            try:
                corrupt_entry = archive.testzip()
            except (zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError, NotImplementedError) as exc:
                raise InspectionError(f"corrupt APK/ZIP: {apk}: {exc}") from exc
            if corrupt_entry is not None:
                raise InspectionError(f"corrupt APK entry: {corrupt_entry}")
    except zipfile.BadZipFile as exc:
        raise InspectionError(f"not a valid APK/ZIP: {apk}") from exc
    except (zlib.error, EOFError, OSError, RuntimeError, NotImplementedError) as exc:
        raise InspectionError(f"corrupt APK/ZIP: {apk}: {exc}") from exc

    badging = runner([str(build_tools / "aapt"), "dump", "badging", str(apk)], env=env)
    if badging.returncode != 0:
        raise InspectionError(f"aapt failed: {badging.stderr.strip()[:400]}")
    package_name, version_code, version_name = parse_aapt_badging(badging.stdout)
    if package_name != expected_package:
        raise InspectionError(f"APK package {package_name!r} != expected {expected_package!r}")
    if version_code != metadata.version_code:
        raise InspectionError(f"APK versionCode {version_code} != expected planned versionCode {metadata.version_code}")
    if version_name != metadata.version:
        raise InspectionError(f"APK versionName {version_name!r} != expected planned version {metadata.version!r}")

    certs = runner([str(build_tools / "apksigner"), "verify", "--min-sdk-version", "26", "--print-certs", str(apk)], env=env)
    signers = parse_apksigner_certs(certs.stdout + "\n" + certs.stderr) if certs.returncode == 0 else ()
    if certs.returncode != 0 and (require_signed or expected_signer_sha256 is not None):
        raise InspectionError(f"APK signature check failed: {(certs.stderr or certs.stdout).strip()[:400]}")
    if require_signed and not signers:
        raise InspectionError("APK has no verifiable v2/v3 signer")
    if expected_signer_sha256 is not None:
        expected_signer = expected_signer_sha256.lower()
        if signers != (expected_signer,):
            raise InspectionError(f"APK signer(s) {signers} != expected [{expected_signer}]")

    return ApkReport(
        package_name=package_name,
        version_code=version_code,
        version_name=version_name,
        signer_sha256=signers,
        manifest=manifest,
        manifest_sha256=hashlib.sha256(manifest_raw).hexdigest(),
        apk_sha256=_sha256_file(apk),
        apk_size=apk.stat().st_size,
    )
