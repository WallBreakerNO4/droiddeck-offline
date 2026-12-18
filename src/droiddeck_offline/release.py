"""Private release repository safety, publishing, metadata and retention."""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .errors import ConfigError, ReleaseError
from .models import Channel, ChannelConfig

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SIGNER_RE = re.compile(r"offline-signer:\s*([0-9a-f]{64})")
_API = Callable[[str], Any]
_RUN = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class ReleaseTarget:
    repo: str
    source_repo: str
    token: str = field(repr=False)

    @property
    def confirmed(self) -> str:
        return f"private:{self.repo}"


def target_from_env(environ: dict[str, str] | os._Environ[str], *, source_repo: str) -> ReleaseTarget:
    repo = environ.get("DROIDDECK_OFFLINE_RELEASE_REPO", "").strip()
    confirm = environ.get("DROIDDECK_OFFLINE_RELEASE_CONFIRM", "").strip()
    token = environ.get("DROIDDECK_OFFLINE_RELEASE_TOKEN", "").strip()
    missing = [
        name
        for name, value in (
            ("DROIDDECK_OFFLINE_RELEASE_REPO", repo),
            ("DROIDDECK_OFFLINE_RELEASE_CONFIRM", confirm),
            ("DROIDDECK_OFFLINE_RELEASE_TOKEN", token),
        )
        if not value
    ]
    if missing:
        raise ConfigError("missing private release configuration: " + ", ".join(missing))
    if not REPO_RE.fullmatch(repo):
        raise ConfigError(f"invalid release repository name: {repo!r}")
    if not REPO_RE.fullmatch(source_repo):
        raise ConfigError(f"invalid source repository name: {source_repo!r}")
    if repo.lower() == source_repo.lower():
        raise ConfigError("release targets must be a separate repository from the source repository")
    if confirm != f"private:{repo}":
        raise ConfigError("DROIDDECK_OFFLINE_RELEASE_CONFIRM must be exactly 'private:<owner>/<repo>' for the target")
    return ReleaseTarget(repo=repo, source_repo=source_repo, token=token)


def verify_private_repo(repo: str, *, api: _API) -> dict[str, Any]:
    try:
        data = api(f"repos/{repo}")
    except Exception as exc:
        raise ReleaseError(f"cannot confirm release repository {repo} is private: {exc}") from exc
    if not isinstance(data, dict):
        raise ReleaseError(f"unexpected GitHub response for {repo}")
    if data.get("private") is not True or data.get("visibility") == "public":
        raise ReleaseError(f"release repository {repo} is not confirmed private")
    return data


def list_releases(repo: str, *, api: _API) -> list[dict[str, Any]]:
    releases: list[dict[str, Any]] = []
    seen: set[object] = set()
    page = 1
    while True:
        try:
            data = api(f"repos/{repo}/releases?per_page=100&page={page}")
        except Exception as exc:
            raise ReleaseError(f"cannot list releases in {repo}: {exc}") from exc
        if not isinstance(data, list):
            raise ReleaseError(f"unexpected release list response for {repo}")
        new_on_page = 0
        for item in data:
            if not isinstance(item, dict):
                continue
            identity: object = item.get("id")
            if identity is None:
                identity = (
                    item.get("tagName") or item.get("tag_name"),
                    item.get("createdAt") or item.get("created_at") or item.get("publishedAt") or item.get("published_at"),
                    item.get("body"),
                )
            if identity in seen:
                continue
            seen.add(identity)
            releases.append(item)
            new_on_page += 1
        if len(data) < 100 or new_on_page == 0:
            break
        page += 1
    return releases


def watch_release_entries(releases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries = []
    for item in releases:
        tag = item.get("tagName") or item.get("tag_name")
        if not isinstance(tag, str):
            continue
        entries.append(
            {
                "tag": tag,
                "createdAt": item.get("createdAt") or item.get("created_at") or item.get("publishedAt") or "",
                "publishedAt": item.get("publishedAt") or item.get("published_at") or "",
                "body": item.get("body") or "",
            }
        )
    return entries


def _parse_time(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def plan_retention(releases: list[dict[str, Any]], channels: dict[Channel, ChannelConfig]) -> list[str]:
    by_channel: dict[Channel, list[tuple[datetime, str]]] = {Channel.PREVIEW: [], Channel.TESTS: []}
    for item in releases:
        tag = item.get("tagName") or item.get("tag_name")
        if not isinstance(tag, str):
            continue
        stamp = str(item.get("publishedAt") or item.get("createdAt") or item.get("published_at") or item.get("created_at") or "")
        for channel in (Channel.PREVIEW, Channel.TESTS):
            prefix = channels[channel].tag_prefix
            if tag.startswith(prefix) and re.fullmatch(r"[0-9a-zA-Z._-]+", tag):
                by_channel[channel].append((_parse_time(stamp), tag))
                break
    to_delete: list[str] = []
    for channel in (Channel.PREVIEW, Channel.TESTS):
        keep = channels[channel].retention
        if keep is None:
            continue
        ordered = sorted(by_channel[channel], key=lambda pair: (pair[0], pair[1]), reverse=True)
        to_delete.extend(tag for _, tag in ordered[keep:])
    return sorted(to_delete)


def check_signer_isolation(channel: Channel, signer_sha256: str, releases: list[dict[str, Any]]) -> None:
    signer = signer_sha256.lower()
    for item in releases:
        tag = str(item.get("tagName") or item.get("tag_name") or "")
        body = str(item.get("body") or "")
        match = _SIGNER_RE.search(body)
        if not match or match.group(1).lower() != signer:
            continue
        owner: Channel | None = None
        for candidate in Channel:
            if tag.startswith(f"offline-{candidate.value}-"):
                owner = candidate
                break
        if owner is not None and owner is not channel:
            raise ReleaseError(
                f"signer for {channel.value} is already used by {owner.value} release {tag}; use an isolated key"
            )


_PUBLISH_THREAD_LOCK = threading.Lock()


@contextmanager
def _publish_lock(repo: str) -> Iterator[None]:
    """Serialize release checks and creation for one target repository.

    GitHub Actions additionally serializes publish jobs through job-level concurrency;
    the local file lock covers concurrent CLI invocations on one runner or workstation.
    """
    with _PUBLISH_THREAD_LOCK:
        lock_path = Path(tempfile.gettempdir()) / f"ddoffline-publish-{re.sub(r'[^A-Za-z0-9_.-]+', '_', repo)}.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _default_run(command: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, text=True, capture_output=True, env=env)


def _gh_env(token: str, base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base if base is not None else os.environ)
    env["GH_TOKEN"] = token
    # Never let a source-repository token override the explicitly configured target token.
    env.pop("GITHUB_TOKEN", None)
    return env


def publish_release(
    target: ReleaseTarget,
    *,
    tag: str,
    title: str,
    notes_file: Path,
    files: list[Path],
    channel: Channel,
    api: _API,
    runner: _RUN = _default_run,
    base_env: dict[str, str] | None = None,
    signer_sha256: str | None = None,
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", tag):
        raise ReleaseError(f"invalid release tag: {tag!r}")
    if not notes_file.is_file():
        raise ReleaseError(f"release notes file not found: {notes_file}")
    for path in files:
        if not path.is_file():
            raise ReleaseError(f"release file not found: {path}")
    with _publish_lock(target.repo):
        verify_private_repo(target.repo, api=api)
        existing = list_releases(target.repo, api=api)
        if any((item.get("tagName") or item.get("tag_name")) == tag for item in existing):
            raise ReleaseError(f"release tag {tag} already exists in {target.repo}; refusing to overwrite")
        if signer_sha256 is not None:
            check_signer_isolation(channel, signer_sha256, existing)
        command = ["gh", "release", "create", tag, *[str(path) for path in files], "--repo", target.repo, "--title", title, "--notes-file", str(notes_file)]
        if channel in (Channel.PREVIEW, Channel.TESTS):
            command.append("--prerelease")
        result = runner(command, env=_gh_env(target.token, base_env))
    if result.returncode != 0:
        raise ReleaseError(f"gh release create failed: {(result.stderr or result.stdout).strip()[:500]}")


def prune_releases(
    target: ReleaseTarget,
    channels: dict[Channel, ChannelConfig],
    *,
    api: _API,
    runner: _RUN = _default_run,
    base_env: dict[str, str] | None = None,
    dry_run: bool = False,
) -> list[str]:
    verify_private_repo(target.repo, api=api)
    releases = list_releases(target.repo, api=api)
    doomed = plan_retention(releases, channels)
    if dry_run:
        return doomed
    deleted: list[str] = []
    env = _gh_env(target.token, base_env)
    for tag in doomed:
        result = runner(
            ["gh", "release", "delete", tag, "--repo", target.repo, "--yes", "--cleanup-tag"],
            env=env,
        )
        if result.returncode != 0:
            raise ReleaseError(f"could not delete old release {tag}: {(result.stderr or result.stdout).strip()[:300]}")
        deleted.append(tag)
    return deleted


def make_release_metadata(
    *,
    channel: Channel,
    package: str,
    commit: str,
    tag: str,
    upstream_tag: str,
    upstream_version: str,
    apk_sha256: str,
    apk_size: int,
    signer_sha256: str,
    manifest_sha256: str,
    resources: dict[str, str],
    pr: int = 0,
    version: str | None = None,
    version_code: int = 0,
) -> dict[str, Any]:
    return {
        "schema": 1,
        "channel": channel.value,
        "package": package,
        "tag": tag,
        "source_commit": commit,
        "upstream_tag": upstream_tag,
        "upstream_version": upstream_version,
        "version": version,
        "version_code": version_code,
        "pr": pr,
        "apk_sha256": apk_sha256,
        "apk_size": apk_size,
        "signer_sha256": signer_sha256,
        "offline_manifest_sha256": manifest_sha256,
        "resources": dict(sorted(resources.items())),
    }


def release_notes(meta: dict[str, Any]) -> str:
    lines = [
        f"DroidDeck Offline {meta['channel']} build",
        "",
        f"- Tag: `{meta['tag']}`",
        f"- Package: `{meta['package']}`",
        f"- Version: `{meta['version']}` (version code {meta['version_code']})",
        f"- Upstream: `{meta['upstream_tag']}` (`{meta['upstream_version']}`) commit `{meta['source_commit']}`",
    ]
    if meta.get("pr"):
        lines.append(f"- Pull request: #{meta['pr']}")
    lines += [
        f"- APK SHA-256: `{meta['apk_sha256']}`",
        f"- APK size: {meta['apk_size']} bytes",
        "- Bundled resources: " + ", ".join(f"{key} `{value}`" for key, value in meta["resources"].items()),
        "",
        f"offline-signer: {meta['signer_sha256']}",
        "",
        "Install with `adb install` after allowing installs from unknown sources. The APK is built for offline first-run provisioning of the Linux runtime, DroidDeck-Proton and the ARM64 Steam client. It contains no Steam account data and no desktop/KDE package.",
    ]
    return "\n".join(lines) + "\n"


def write_release_materials(
    out_dir: Path,
    apk: Path,
    meta: dict[str, Any],
) -> tuple[Path, Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_path = out_dir / "release-meta.json"
    notes_path = out_dir / "notes.md"
    sums_path = out_dir / "SHA256SUMS.txt"
    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    notes_path.write_text(release_notes(meta), encoding="utf-8")
    sums_path.write_text(f"{meta['apk_sha256']}  {apk.name}\n", encoding="utf-8")
    return meta_path, notes_path, sums_path
