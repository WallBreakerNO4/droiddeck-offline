"""Pinned resource configuration and channel configuration loaders."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .errors import ConfigError

__all__ = ["ConfigError", "load_channels", "load_pin"]

from .models import (
    Channel,
    ChannelConfig,
    PackPin,
    Pin,
    ResourcePin,
    SteamPartPin,
    SteamPin,
    UpstreamPin,
)

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SAFE_FILE_RE = re.compile(r"^[A-Za-z0-9._+-]+$")


def _require(mapping: Any, key: str, context: str) -> Any:
    if not isinstance(mapping, dict) or key not in mapping:
        raise ConfigError(f"{context}: missing {key!r}")
    return mapping[key]


def _string(mapping: Any, key: str, context: str, *, allow_empty: bool = False) -> str:
    value = _require(mapping, key, context)
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise ConfigError(f"{context}: {key!r} must be a non-empty string")
    return value


def _integer(mapping: Any, key: str, context: str, *, minimum: int = 0) -> int:
    value = _require(mapping, key, context)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{context}: {key!r} must be an integer >= {minimum}")
    return value


def _https(mapping: Any, key: str, context: str) -> str:
    value = _string(mapping, key, context)
    if not value.startswith("https://"):
        raise ConfigError(f"{context}: {key!r} must use https")
    return value


def _sha256(mapping: Any, key: str, context: str) -> str:
    value = _string(mapping, key, context)
    if not SHA256_RE.fullmatch(value):
        raise ConfigError(f"{context}: {key!r} must be a lowercase SHA-256")
    return value


def _safe_file(value: str, context: str) -> str:
    if not SAFE_FILE_RE.fullmatch(value) or value in {".", ".."}:
        raise ConfigError(f"{context}: unsafe file name {value!r}")
    return value


def _load_json(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise ConfigError(f"{path}: unsupported or missing schema")
    return data


def _load_resource(raw: Any, context: str) -> ResourcePin:
    version = _string(raw, "version", context)
    _safe_file(version, f"{context}.version")
    catalog_url = _string(raw, "catalog_url", context, allow_empty=True) if isinstance(raw, dict) and "catalog_url" in raw else ""
    if catalog_url and not catalog_url.startswith("https://"):
        raise ConfigError(f"{context}: catalog_url must use https")
    tag = _string(raw, "tag", context, allow_empty=True) if isinstance(raw, dict) and "tag" in raw else ""
    file_name = _string(raw, "file_name", context, allow_empty=True) if isinstance(raw, dict) and "file_name" in raw else ""
    if file_name:
        _safe_file(file_name, f"{context}.file_name")
    directory = _string(raw, "dir", context, allow_empty=True) if isinstance(raw, dict) and "dir" in raw else ""
    if directory:
        _safe_file(directory, f"{context}.dir")
    return ResourcePin(
        id=_string(raw, "id", context),
        name=_string(raw, "name", context),
        version=version,
        url=_https(raw, "url", context),
        sha256=_sha256(raw, "sha256", context),
        size=_integer(raw, "size", context, minimum=1),
        catalog_url=catalog_url,
        tag=tag,
        file_name=file_name,
        dir=directory,
    )


def load_pin(path: Path) -> Pin:
    raw = _load_json(path)
    upstream_raw = _require(raw, "upstream", str(path))
    context = f"{path}: upstream"
    repo = _string(upstream_raw, "repo", context)
    if not REPO_RE.fullmatch(repo):
        raise ConfigError(f"{context}: invalid repo {repo!r}")
    commit = _string(upstream_raw, "commit", context)
    if not SHA40_RE.fullmatch(commit):
        raise ConfigError(f"{context}: commit must be a 40-char lowercase SHA")
    upstream = UpstreamPin(
        repo=repo,
        tag=_string(upstream_raw, "tag", context),
        version=_string(upstream_raw, "version", context),
        version_code=_integer(upstream_raw, "versionCode", context, minimum=1),
        commit=commit,
        catalog_url=_https(upstream_raw, "catalog_url", context),
    )
    rootfs = _load_resource(_require(raw, "rootfs", str(path)), f"{path}: rootfs")
    proton = _load_resource(_require(raw, "proton", str(path)), f"{path}: proton")
    if not proton.file_name or not proton.dir:
        raise ConfigError(f"{path}: proton needs file_name and dir")

    packs_raw = _require(raw, "packs", str(path))
    if not isinstance(packs_raw, dict) or set(packs_raw) != {"proot", "directaudio"}:
        raise ConfigError(f"{path}: packs must contain exactly proot and directaudio")
    packs: dict[str, PackPin] = {}
    for name, value in packs_raw.items():
        ctx = f"{path}: packs.{name}"
        packs[name] = PackPin(
            version=_string(value, "version", ctx),
            url=_https(value, "url", ctx),
            sha256=_sha256(value, "sha256", ctx),
            size=_integer(value, "size", ctx, minimum=1),
        )

    steam_raw = _require(raw, "steam", str(path))
    ctx = f"{path}: steam"
    parts_raw = _require(steam_raw, "parts", ctx)
    if not isinstance(parts_raw, list) or not parts_raw:
        raise ConfigError(f"{ctx}: parts must be a non-empty list")
    parts: list[SteamPartPin] = []
    seen_files: set[str] = set()
    seen_blocks: set[str] = set()
    for index, item in enumerate(parts_raw):
        pctx = f"{ctx}.parts[{index}]"
        block = _string(item, "block", pctx)
        if not (block.endswith("_all") or block.endswith("_linuxarm64_linuxarm64")):
            raise ConfigError(f"{pctx}: block {block!r} is not selected by the upstream installer")
        if block in seen_blocks:
            raise ConfigError(f"{pctx}: duplicate block {block!r}")
        file_name = _safe_file(_string(item, "file", pctx), f"{pctx}.file")
        if file_name in seen_files:
            raise ConfigError(f"{pctx}: duplicate file {file_name!r}")
        seen_blocks.add(block)
        seen_files.add(file_name)
        parts.append(
            SteamPartPin(
                block=block,
                file=file_name,
                sha256=_sha256(item, "sha256", pctx),
                size=_integer(item, "size", pctx, minimum=1),
            )
        )
    parts.sort(key=lambda part: part.block)
    cdn_raw = _require(steam_raw, "cdn_urls", ctx)
    if not isinstance(cdn_raw, list) or not cdn_raw or not all(isinstance(u, str) and u.startswith("https://") for u in cdn_raw):
        raise ConfigError(f"{ctx}: cdn_urls must be a non-empty list of https URLs")
    steam = SteamPin(
        channel=_string(steam_raw, "channel", ctx),
        manifest_name=_safe_file(_string(steam_raw, "manifest_name", ctx), f"{ctx}.manifest_name"),
        version=_string(steam_raw, "version", ctx),
        manifest_url=_https(steam_raw, "manifest_url", ctx),
        manifest_sha256=_sha256(steam_raw, "manifest_sha256", ctx),
        cdn_urls=tuple(cdn_raw),
        parts=tuple(parts),
    )
    return Pin(upstream=upstream, rootfs=rootfs, proton=proton, packs=packs, steam=steam)


def load_channels(path: Path) -> dict[Channel, ChannelConfig]:
    raw = _load_json(path)
    raw_channels = _require(raw, "channels", str(path))
    if not isinstance(raw_channels, dict) or set(raw_channels) != {c.value for c in Channel}:
        raise ConfigError(f"{path}: channels must contain exactly stable, preview and tests")
    result: dict[Channel, ChannelConfig] = {}
    seen_packages: set[str] = set()
    seen_prefixes: set[str] = set()
    seen_envs: set[str] = set()
    for name in Channel:
        ctx = f"{path}: channels.{name.value}"
        item = raw_channels[name.value]
        package = _string(item, "package", ctx)
        if not re.fullmatch(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+", package):
            raise ConfigError(f"{ctx}: invalid Android package {package!r}")
        if package in seen_packages:
            raise ConfigError(f"{ctx}: duplicate package {package!r}")
        seen_packages.add(package)
        prefix = _string(item, "signing_secret_prefix", ctx)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]+", prefix) or prefix in seen_prefixes:
            raise ConfigError(f"{ctx}: signing_secret_prefix must be unique uppercase identifier")
        seen_prefixes.add(prefix)
        environment = _string(item, "environment", ctx)
        if environment in seen_envs:
            raise ConfigError(f"{ctx}: environment must be unique per channel")
        seen_envs.add(environment)
        retention = item.get("retention") if isinstance(item, dict) else None
        if retention is not None and (isinstance(retention, bool) or not isinstance(retention, int) or retention < 1):
            raise ConfigError(f"{ctx}: retention must be null or a positive integer")
        expected_retention = {Channel.STABLE: None, Channel.PREVIEW: 7, Channel.TESTS: 3}[name]
        if retention != expected_retention:
            raise ConfigError(f"{ctx}: retention must be {expected_retention}")
        manual = item.get("manual_approval") if isinstance(item, dict) else None
        if not isinstance(manual, bool):
            raise ConfigError(f"{ctx}: manual_approval must be boolean")
        if manual != (name is Channel.TESTS):
            raise ConfigError(f"{ctx}: only tests requires manual approval")
        result[name] = ChannelConfig(
            channel=name,
            package=package,
            tag_prefix=_string(item, "tag_prefix", ctx),
            retention=retention,
            signing_secret_prefix=prefix,
            environment=environment,
            manual_approval=manual,
        )
    return result
