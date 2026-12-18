"""Official DroidDeck catalog parsing and watch/PR planning."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .errors import ConfigError
from .models import Catalog, Channel, ChannelConfig, ManualPr, Pin, ReleaseRef, WatchAction

__all__ = [
    "ExistingRelease",
    "parse_catalog",
    "parse_existing_release",
    "plan_watch",
    "resolve_manual_pr",
    "utc_day",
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


def _release(raw: Any, name: str, *, allow_missing: bool = False) -> ReleaseRef | None:
    if raw is None and allow_missing:
        return None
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
    assert stable is not None
    preview = _release(raw.get("preview"), "preview", allow_missing=True)
    generated = raw.get("generatedAt", 0)
    if isinstance(generated, bool) or not isinstance(generated, int) or generated < 0:
        raise ConfigError("catalog: generatedAt must be a non-negative integer")
    main_code = raw.get("mainVersionCode", 0)
    if isinstance(main_code, bool) or not isinstance(main_code, int) or main_code < 0:
        raise ConfigError("catalog: mainVersionCode must be a non-negative integer")
    return Catalog(stable=stable, preview=preview, generated_at=generated, main_version_code=main_code)


def resolve_manual_pr(number: int, api: Callable[[str], dict[str, Any]]) -> ManualPr:
    if number <= 0 or number > 999_999_999:
        raise ConfigError(f"invalid pull request number: {number}")
    try:
        data = api(f"repos/Droid-Deck/DroidDeck/pulls/{number}")
    except Exception as exc:  # boundary failure is a config/release error
        raise ConfigError(f"cannot resolve pull request #{number}: {exc}") from exc
    if not isinstance(data, dict) or data.get("state") != "open":
        raise ConfigError(f"pull request #{number} is not open")
    head = data.get("head")
    if not isinstance(head, dict):
        raise ConfigError(f"pull request #{number} has no head")
    commit = head.get("sha")
    if not isinstance(commit, str) or not _HEX40.fullmatch(commit):
        raise ConfigError(f"pull request #{number} has an invalid head SHA")
    repo = ""
    head_repo = head.get("repo")
    if isinstance(head_repo, dict) and isinstance(head_repo.get("full_name"), str):
        repo = head_repo["full_name"]
    return ManualPr(number=number, commit=commit, title=str(data.get("title", "")), head_repo=repo)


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


def _day(now: int) -> str:
    return datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d")


def utc_day(iso: str) -> int:
    """Convert an ISO-8601 UTC timestamp to epoch seconds."""
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ConfigError(f"invalid UTC timestamp: {iso}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.astimezone(timezone.utc).timestamp())


def plan_watch(
    *,
    catalog: Any,
    pin: Pin,
    channels: dict[Channel, ChannelConfig],
    existing: list[dict[str, Any]],
    now: int,
    pr: ManualPr | None = None,
) -> list[WatchAction]:
    releases = [parse_existing_release(item) for item in existing]
    actions: list[WatchAction] = []
    today = _day(now)

    if pr is not None:
        already = any(r.channel is Channel.TESTS and _matches_commit(r, pr.commit) for r in releases)
        if already:
            return []
        cfg = channels[Channel.TESTS]
        version = f"pr-{pr.number}"
        actions.append(
            WatchAction(
                channel=Channel.TESTS,
                commit=pr.commit,
                tag=f"{cfg.tag_prefix}pr{pr.number}-{pr.commit[:12]}",
                package=cfg.package,
                version=version,
                version_code=catalog.main_version_code
                or (catalog.preview.version_code if catalog.preview else catalog.stable.version_code),
                pr=pr.number,
                title=pr.title or f"PR #{pr.number}",
                reason=f"manual pull request #{pr.number}",
                upstream_tag=version,
            )
        )
        return actions

    if catalog.preview is not None:
        preview = catalog.preview
        already = any(r.channel is Channel.PREVIEW and _matches_commit(r, preview.commit) for r in releases)
        already_today = any(r.channel is Channel.PREVIEW and r.date == today for r in releases)
        if not already and not already_today:
            cfg = channels[Channel.PREVIEW]
            version = preview.version or preview.tag
            actions.append(
                WatchAction(
                    channel=Channel.PREVIEW,
                    commit=preview.commit,
                    tag=f"{cfg.tag_prefix}{today}-{preview.commit[:12]}",
                    package=cfg.package,
                    version=version,
                    version_code=preview.version_code,
                    title=preview.title or f"Preview {preview.commit[:7]}",
                    reason="new preview build",
                    upstream_tag=preview.tag,
                )
            )

    stable = catalog.stable
    already = any(r.channel is Channel.STABLE and _matches_commit(r, stable.commit) for r in releases)
    if not already:
        cfg = channels[Channel.STABLE]
        version = stable.version or stable.tag
        actions.append(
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
        )
    # Deterministic order: explicit PR first, then preview, then stable.
    order = {Channel.TESTS: 0, Channel.PREVIEW: 1, Channel.STABLE: 2}
    actions.sort(key=lambda action: order[action.channel])
    return actions
