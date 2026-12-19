"""Official DroidDeck catalog parsing and stable watch planning."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .errors import ConfigError
from .models import Catalog, Channel, ChannelConfig, ReleaseRef, WatchAction

__all__ = [
    "ExistingRelease",
    "parse_catalog",
    "parse_existing_release",
    "plan_watch",
]

_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_TAG_PATTERNS = {
    Channel.STABLE: re.compile(r"^offline-stable-(?P<version>.+)-(?P<sha>[0-9a-f]{12})$"),
    Channel.PREVIEW: re.compile(r"^offline-preview-(?P<date>\d{8})-(?P<sha>[0-9a-f]{12})$"),
    Channel.TESTS: re.compile(r"^offline-tests-pr(?P<pr>\d+)-(?P<sha>[0-9a-f]{12})$"),
}


@dataclass(frozen=True)
class ExistingRelease:
    tag: str
    created_at: str
    channel: Channel | None
    short_commit: str | None
    date: str | None = None
    pr: int = 0
    commit: str | None = None


def _release(raw: Any, name: str) -> ReleaseRef:
    if not isinstance(raw, dict):
        raise ConfigError(f"catalog: {name} must be an object")
    commit = raw.get("commit")
    if not isinstance(commit, str) or not _HEX40.fullmatch(commit):
        raise ConfigError(f"catalog: {name}.commit must be a 40-char SHA")
    version_code = raw.get("versionCode")
    if isinstance(version_code, bool) or not isinstance(version_code, int) or version_code <= 0:
        raise ConfigError(f"catalog: {name}.versionCode must be positive")
    version = raw.get("version")
    if version is not None and not isinstance(version, str):
        raise ConfigError(f"catalog: {name}.version must be a string or null")
    tag = raw.get("tag")
    if not isinstance(tag, str) or not tag:
        raise ConfigError(f"catalog: {name}.tag is required")
    pr = raw.get("pr", 0)
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 0:
        raise ConfigError(f"catalog: {name}.pr must be a non-negative integer")
    return ReleaseRef(
        commit=commit,
        tag=tag,
        version=version,
        version_code=version_code,
        pr=pr,
        title=str(raw.get("title", "")),
    )


def parse_catalog(text: str) -> Any:
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid catalog JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("catalog must be a JSON object")
    if raw.get("schema") != 1 or raw.get("sourceRepo") != "Droid-Deck/DroidDeck" or raw.get("ciRepo") != "Droid-Deck/DroidDeck-CI":
        raise ConfigError("catalog identity/schema mismatch")
    stable = _release(raw.get("stable"), "stable")
    generated = raw.get("generatedAt", 0)
    if isinstance(generated, bool) or not isinstance(generated, int) or generated < 0:
        generated = 0
    main_code = raw.get("mainVersionCode", 0)
    if isinstance(main_code, bool) or not isinstance(main_code, int) or main_code < 0:
        main_code = 0
    # Preview-related fields may be absent or malformed; only the official stable release is consumed.
    return Catalog(stable=stable, preview=None, generated_at=generated, main_version_code=main_code)


def parse_existing_release(raw: dict[str, Any]) -> ExistingRelease:
    tag = str(raw.get("tag") or raw.get("tagName") or "")
    created = str(raw.get("createdAt") or raw.get("publishedAt") or raw.get("created_at") or "")
    channel: Channel | None = None
    short: str | None = None
    date: str | None = None
    pr = 0
    for candidate, pattern in _TAG_PATTERNS.items():
        match = pattern.fullmatch(tag)
        if match:
            channel = candidate
            short = match.group("sha")
            date = match.groupdict().get("date")
            pr = int(match.groupdict().get("pr", 0))
            break
    commit = raw.get("commit")
    if not isinstance(commit, str) or not _HEX40.fullmatch(commit):
        commit = None
    return ExistingRelease(tag=tag, created_at=created, channel=channel, short_commit=short, date=date, pr=pr, commit=commit)


def _matches_commit(existing: ExistingRelease, commit: str) -> bool:
    if existing.commit is not None:
        return existing.commit == commit
    return existing.short_commit is not None and commit.startswith(existing.short_commit)


def plan_watch(
    *,
    catalog: Catalog,
    channels: dict[Channel, ChannelConfig],
    existing: list[dict[str, Any]],
) -> list[WatchAction]:
    releases = [parse_existing_release(item) for item in existing]
    stable = catalog.stable
    already = any(r.channel is Channel.STABLE and _matches_commit(r, stable.commit) for r in releases)
    if already:
        return []
    cfg = channels[Channel.STABLE]
    version = stable.version or stable.tag
    return [
        WatchAction(
            channel=Channel.STABLE,
            commit=stable.commit,
            tag=f"{cfg.tag_prefix}{version}-{stable.commit[:12]}",
            package=cfg.package,
            version=version,
            version_code=stable.version_code,
            title=stable.title or f"DroidDeck {version}",
            reason="new stable release",
            upstream_tag=stable.tag,
        )
    ]
