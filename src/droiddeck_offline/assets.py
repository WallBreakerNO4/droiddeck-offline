"""Stage verified offline resources into the upstream source tree and build the runtime manifest."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ConfigError, FetchError
from .fetch import FetchedResources
from .models import BuildMetadata, Channel, Pin
from .steam import render_valve_manifest

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_SAFE_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_SAFE_TAG = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

FORBIDDEN_PARTS = (
    "loginusers.vdf",
    "ssfn",
    "userdata/",
    "desktop-kde",
    "kde-",
    "local.vdf",
    "config/loginusers",
    "steam.pid",
)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_safe(value: str, context: str) -> None:
    lowered = value.lower()
    if "/" in value or "\\" in value or ".." in value or not value:
        raise ConfigError(f"{context}: unsafe name {value!r}")
    for forbidden in FORBIDDEN_PARTS:
        if forbidden in lowered:
            raise ConfigError(f"{context}: forbidden offline content {value!r}")


def _sha256_value(value: Any, context: str) -> None:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ConfigError(f"{context}: invalid sha256")


def _asset_path(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.startswith("offline/"):
        raise ConfigError(f"{context}: invalid offline asset path")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ConfigError(f"{context}: unsafe offline asset path {value!r}")
    return value


def validate_manifest(manifest: dict[str, Any]) -> None:
    if manifest.get("schema") != 1:
        raise ConfigError("offline manifest schema must be 1")
    for key in ("channel", "package"):
        value = manifest.get(key)
        if not isinstance(value, str) or not value:
            raise ConfigError(f"offline manifest lacks {key}")
    if manifest.get("channel") not in {channel.value for channel in Channel}:
        raise ConfigError("offline manifest has an unknown channel")
    for key in ("rootfs", "proton"):
        item = manifest.get(key)
        if not isinstance(item, dict):
            raise ConfigError(f"offline manifest lacks {key}")
        _check_safe(str(item.get("file", "")), f"{key}.file")
        _asset_path(item.get("asset"), f"{key}.asset")
        _sha256_value(item.get("sha256"), key)
        if not isinstance(item.get("size"), int) or isinstance(item.get("size"), bool) or item["size"] <= 0:
            raise ConfigError(f"{key}: invalid size")
    steam = manifest.get("steam")
    if not isinstance(steam, dict) or not isinstance(steam.get("parts"), list) or not steam["parts"]:
        raise ConfigError("offline manifest lacks Steam parts")
    _check_safe(str(steam.get("manifest_name", "")), "steam.manifest_name")
    _asset_path(steam.get("manifest_asset"), "steam.manifest_asset")
    _sha256_value(steam.get("manifest_sha256"), "steam.manifest_sha256")
    _sha256_value(steam.get("valve_manifest_sha256"), "steam.valve_manifest_sha256")
    if not isinstance(steam.get("version"), str) or not steam["version"]:
        raise ConfigError("steam: missing version")
    seen_files: set[str] = set()
    seen_blocks: set[str] = set()
    for part in steam["parts"]:
        if not isinstance(part, dict):
            raise ConfigError("invalid Steam part")
        file_name = str(part.get("file", ""))
        _check_safe(file_name, "steam.part.file")
        _check_safe(str(part.get("block", "")), "steam.part.block")
        if file_name in seen_files or part.get("block") in seen_blocks:
            raise ConfigError("duplicate Steam part in offline manifest")
        seen_files.add(file_name)
        seen_blocks.add(str(part.get("block")))
        if part.get("asset") != f"offline/steam/{file_name}":
            raise ConfigError("Steam part asset path does not match its file")
        _sha256_value(part.get("sha256"), "steam.part")
        if not isinstance(part.get("size"), int) or isinstance(part.get("size"), bool) or part["size"] <= 0:
            raise ConfigError("invalid Steam part digest or size")
    packs = manifest.get("packs")
    if not isinstance(packs, dict) or set(packs) != {"proot", "directaudio"}:
        raise ConfigError("offline manifest must pin exactly the proot and directaudio packs")
    for name, pack in packs.items():
        if not isinstance(pack, dict) or not isinstance(pack.get("version"), str) or not pack["version"]:
            raise ConfigError(f"packs.{name}: missing version")
        _sha256_value(pack.get("sha256"), f"packs.{name}")
        if not isinstance(pack.get("size"), int) or isinstance(pack.get("size"), bool) or pack["size"] <= 0:
            raise ConfigError(f"packs.{name}: invalid size")
    upstream = manifest.get("upstream")
    build = manifest.get("build")
    if not isinstance(upstream, dict) or not isinstance(build, dict):
        raise ConfigError("offline manifest lacks build/upstream metadata")
    repo = upstream.get("repo")
    if not isinstance(repo, str) or not _SAFE_REPO.fullmatch(repo):
        raise ConfigError("upstream.repo is invalid")
    upstream_tag = upstream.get("tag")
    release_tag = upstream.get("release_tag")
    version = upstream.get("version")
    commit = upstream.get("commit")
    version_code = upstream.get("versionCode")
    if not isinstance(upstream_tag, str) or not _SAFE_TAG.fullmatch(upstream_tag):
        raise ConfigError("upstream.tag is invalid")
    if not isinstance(release_tag, str) or not _SAFE_TAG.fullmatch(release_tag):
        raise ConfigError("upstream.release_tag is invalid")
    if not isinstance(version, str) or not _SAFE_VERSION.fullmatch(version):
        raise ConfigError("upstream.version is invalid")
    if not isinstance(commit, str) or not _SHA40.fullmatch(commit):
        raise ConfigError("upstream.commit is invalid")
    if isinstance(version_code, bool) or not isinstance(version_code, int) or version_code <= 0:
        raise ConfigError("upstream.versionCode is invalid")
    pr = upstream.get("pr", 0)
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 0:
        raise ConfigError("upstream.pr is invalid")
    if (
        build.get("tag") != release_tag
        or build.get("version") != version
        or build.get("versionCode") != version_code
        or build.get("commit") != commit
        or build.get("upstreamTag") != upstream_tag
        or build.get("pr") != pr
    ):
        raise ConfigError("offline manifest build and upstream metadata disagree")


def validate_metadata(metadata: BuildMetadata, pin: Pin, channel: Channel, package: str) -> BuildMetadata:
    metadata_channel = getattr(metadata.channel, "value", metadata.channel)
    if metadata_channel != channel.value:
        raise ConfigError(f"metadata channel {metadata.channel!r} does not match {channel.value}")
    if metadata.package != package:
        raise ConfigError(f"metadata package {metadata.package!r} does not match {package}")
    if not _SHA40.fullmatch(metadata.commit):
        raise ConfigError(f"metadata commit is not a 40-char lowercase SHA: {metadata.commit!r}")
    if not _SAFE_TAG.fullmatch(metadata.tag):
        raise ConfigError(f"metadata release tag is unsafe: {metadata.tag!r}")
    if not _SAFE_VERSION.fullmatch(metadata.version):
        raise ConfigError(f"metadata version is unsafe: {metadata.version!r}")
    if isinstance(metadata.version_code, bool) or metadata.version_code <= 0:
        raise ConfigError(f"metadata versionCode must be positive: {metadata.version_code!r}")
    if not _SAFE_TAG.fullmatch(metadata.upstream_tag or metadata.version):
        raise ConfigError(f"metadata upstream tag is unsafe: {metadata.upstream_tag!r}")
    if metadata.pr < 0:
        raise ConfigError(f"metadata PR number must be non-negative: {metadata.pr!r}")
    if not _SAFE_REPO.fullmatch(pin.upstream.repo):
        raise ConfigError("pinned upstream repo is invalid")
    return metadata


def default_metadata(pin: Pin, channel: Channel, package: str) -> BuildMetadata:
    return BuildMetadata(
        channel=channel,
        package=package,
        commit=pin.upstream.commit,
        tag=pin.upstream.tag,
        version=pin.upstream.version,
        version_code=pin.upstream.version_code,
        upstream_tag=pin.upstream.tag,
    )


def build_offline_manifest(
    pin: Pin,
    channel: Channel,
    package: str,
    *,
    metadata: BuildMetadata | None = None,
) -> dict[str, Any]:
    if metadata is None:
        metadata = default_metadata(pin, channel, package)
    validate_metadata(metadata, pin, channel, package)
    upstream_tag = metadata.upstream_tag or metadata.version
    rendered = render_valve_manifest(pin.steam.channel, pin.steam.version, pin.steam.parts)
    parts = [
        {
            "block": part.block,
            "file": part.file,
            "asset": f"offline/steam/{part.file}",
            "sha256": part.sha256,
            "size": part.size,
        }
        for part in pin.steam.parts
    ]
    manifest: dict[str, Any] = {
        "schema": 1,
        "channel": channel.value,
        "package": package,
        "build": {
            "tag": metadata.tag,
            "version": metadata.version,
            "versionCode": metadata.version_code,
            "commit": metadata.commit,
            "upstreamTag": upstream_tag,
            "pr": metadata.pr,
        },
        "upstream": {
            "repo": pin.upstream.repo,
            "tag": upstream_tag,
            "version": metadata.version,
            "versionCode": metadata.version_code,
            "commit": metadata.commit,
            "release_tag": metadata.tag,
            "pr": metadata.pr,
        },
        "rootfs": {
            "id": pin.rootfs.id,
            "version": pin.rootfs.version,
            "asset": "offline/rootfs.tar.zst",
            "file": "rootfs.tar.zst",
            "sha256": pin.rootfs.sha256,
            "size": pin.rootfs.size,
        },
        "proton": {
            "id": pin.proton.id,
            "version": pin.proton.version,
            "tag": pin.proton.tag,
            "asset": "offline/proton.tar.gzip",
            "file": pin.proton.file_name,
            "dir": pin.proton.dir,
            "sha256": pin.proton.sha256,
            "size": pin.proton.size,
        },
        "packs": {
            name: {"version": pack.version, "sha256": pack.sha256, "size": pack.size}
            for name, pack in pin.packs.items()
        },
        "steam": {
            "channel": pin.steam.channel,
            "manifest_name": pin.steam.manifest_name,
            "manifest_asset": "offline/steam/manifest",
            "manifest_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
            "valve_manifest_sha256": pin.steam.manifest_sha256,
            "version": pin.steam.version,
            "parts": parts,
        },
    }
    validate_manifest(manifest)
    return manifest


@dataclass(frozen=True)
class StagedBundle:
    manifest: dict[str, Any]
    assets_dir: Path
    manifest_path: Path
    manifest_sha256: str
    files: tuple[str, ...]


def _copy_verified(source: Path, dest: Path, sha256: str, size: int, label: str) -> None:
    if not source.is_file():
        raise FetchError(f"missing fetched resource {label}: {source}")
    if source.stat().st_size != size:
        raise FetchError(f"{label}: size mismatch (expected {size}, got {source.stat().st_size})")
    digest = hashlib.sha256()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, dest.open("wb") as out:
        for chunk in iter(lambda: src.read(1 << 20), b""):
            digest.update(chunk)
            out.write(chunk)
    actual = digest.hexdigest()
    if actual != sha256:
        dest.unlink(missing_ok=True)
        raise FetchError(f"{label}: sha256 mismatch (expected {sha256}, got {actual})")


def stage_offline_bundle(
    tree: Path,
    pin: Pin,
    resources: FetchedResources,
    channel: Channel,
    package: str,
    *,
    metadata: BuildMetadata | None = None,
) -> StagedBundle:
    manifest = build_offline_manifest(pin, channel, package, metadata=metadata)
    app = tree / "app"
    assets_dir = app / "src" / "main" / "assets" / "offline"
    packs_dir = app / "build" / "packs"
    # Work in a sibling temp directory so a failed copy never leaves a half bundle behind.
    assets_tmp = assets_dir.parent / ".offline.tmp"
    packs_tmp = app / "build" / ".packs.tmp"
    shutil.rmtree(assets_tmp, ignore_errors=True)
    shutil.rmtree(packs_tmp, ignore_errors=True)
    try:
        _copy_verified(resources.rootfs, assets_tmp / "rootfs.tar.zst", pin.rootfs.sha256, pin.rootfs.size, "rootfs")
        _copy_verified(resources.proton, assets_tmp / "proton.tar.gzip", pin.proton.sha256, pin.proton.size, "proton")
        rendered = render_valve_manifest(pin.steam.channel, pin.steam.version, pin.steam.parts)
        _check_safe(pin.steam.manifest_name, "steam.manifest_name")
        (assets_tmp / "steam").mkdir(parents=True, exist_ok=True)
        (assets_tmp / "steam" / "manifest").write_text(rendered, encoding="utf-8")
        for part in pin.steam.parts:
            _check_safe(part.file, "steam.part.file")
            source = resources.steam_parts.get(part.file)
            if source is None:
                raise FetchError(f"missing fetched Steam part {part.file}")
            _copy_verified(source, assets_tmp / "steam" / part.file, part.sha256, part.size, f"steam {part.block}")
        packs_tmp.mkdir(parents=True, exist_ok=True)
        for name in ("proot", "directaudio"):
            pack = pin.packs[name]
            source = resources.packs.get(name)
            if source is None:
                raise FetchError(f"missing fetched pack {name}")
            _copy_verified(source, packs_tmp / f"{name}.tar.zst", pack.sha256, pack.size, f"pack {name}")
        manifest_text = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        (assets_tmp / "manifest.json").write_text(manifest_text, encoding="utf-8")
        # Verify allowed inventory before publishing into the tree.
        expected = {
            "manifest.json",
            "rootfs.tar.zst",
            "proton.tar.gzip",
            "steam/manifest",
            *(f"steam/{part.file}" for part in pin.steam.parts),
        }
        actual = {path.relative_to(assets_tmp).as_posix() for path in assets_tmp.rglob("*") if path.is_file()}
        if actual != expected:
            raise ConfigError(f"unexpected offline asset inventory: {sorted(actual ^ expected)}")
        shutil.rmtree(assets_dir, ignore_errors=True)
        assets_tmp.rename(assets_dir)
        shutil.rmtree(packs_dir, ignore_errors=True)
        packs_dir.parent.mkdir(parents=True, exist_ok=True)
        packs_tmp.rename(packs_dir)
    except Exception:
        shutil.rmtree(assets_tmp, ignore_errors=True)
        shutil.rmtree(packs_tmp, ignore_errors=True)
        raise
    return StagedBundle(
        manifest=manifest,
        assets_dir=assets_dir,
        manifest_path=assets_dir / "manifest.json",
        manifest_sha256=hashlib.sha256((assets_dir / "manifest.json").read_bytes()).hexdigest(),
        files=tuple(sorted(actual)),
    )
