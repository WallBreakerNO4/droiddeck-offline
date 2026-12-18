"""Run the upstream APK build without exposing any release credentials."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import BuildError

_SENSITIVE = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|KEYSTORE|PRIVATE|CREDENTIAL|COOKIE|AUTH|SIGNING|API_KEY|ACCESS_KEY|_KEY$)",
    re.IGNORECASE,
)
_DROP_EXACT = {"SSH_AUTH_SOCK", "GPG_AGENT_INFO", "GH_CONFIG_DIR"}
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_SAFE_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_SAFE_TAG = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class BuildRequest:
    channel: str
    package: str
    commit: str
    tag: str
    version: str | None = None
    version_code: int = 0
    pr: int = 0
    title: str = ""
    upstream_tag: str = ""


@dataclass(frozen=True)
class BuildResult:
    apk: Path
    log_path: Path


def sanitize_env(raw: dict[str, str] | os._Environ[str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for key, value in raw.items():
        if key in _DROP_EXACT or _SENSITIVE.search(key):
            continue
        clean[key] = value
    return clean


def build_env(request: BuildRequest, base: dict[str, str] | None = None) -> dict[str, str]:
    if not request.version or not _SAFE_VERSION.fullmatch(request.version):
        raise BuildError(f"build request needs a valid planned versionName: {request.version!r}")
    if isinstance(request.version_code, bool) or request.version_code <= 0:
        raise BuildError(f"build request needs a positive planned versionCode: {request.version_code!r}")
    if not _SHA40.fullmatch(request.commit):
        raise BuildError(f"build request needs a 40-char lowercase source commit: {request.commit!r}")
    if not request.tag or not _SAFE_TAG.fullmatch(request.tag):
        raise BuildError(f"build request needs a valid release tag: {request.tag!r}")
    if request.pr < 0:
        raise BuildError(f"build request needs a non-negative PR number: {request.pr!r}")
    upstream_tag = request.upstream_tag or request.version
    if not _SAFE_TAG.fullmatch(upstream_tag):
        raise BuildError(f"build request has an unsafe upstream tag: {upstream_tag!r}")
    env = sanitize_env(base if base is not None else os.environ)
    env.update(
        {
            "DROIDDECK_OFFLINE_BUILD": "true",
            "DROIDDECK_OFFLINE_CHANNEL": request.channel,
            "DROIDDECK_OFFLINE_APPLICATION_ID": request.package,
            "DROIDDECK_SOURCE_COMMIT": request.commit,
            "DROIDDECK_VERSION_NAME": request.version,
            "DROIDDECK_VERSION_CODE": str(request.version_code),
            "DROIDDECK_BUILD_TAG": request.tag,
            "DROIDDECK_UPSTREAM_TAG": upstream_tag,
            "DROIDDECK_BUILD_LABEL": f"offline {request.channel} {request.tag}",
            "DROIDDECK_BUILD_VARIANT": "release",
        }
    )
    env["DROIDDECK_PR_NUMBER"] = str(request.pr) if request.pr > 0 else "0"
    if request.title:
        env["DROIDDECK_PR_TITLE"] = request.title
    return env


def _find_apk(tree: Path) -> Path:
    release_dir = tree / "app" / "build" / "outputs" / "apk" / "release"
    candidates = sorted(release_dir.glob("*.apk"))
    if not candidates:
        raise BuildError(f"upstream build produced no APK under {release_dir}")
    unsigned = [p for p in candidates if "unsigned" in p.name]
    if len(candidates) == 1:
        return candidates[0]
    if len(unsigned) == 1:
        return unsigned[0]
    raise BuildError(f"expected one release APK, found: {[p.name for p in candidates]}")


def build_apk(
    tree: Path,
    command: list[str],
    *,
    env: dict[str, str],
    log_path: Path,
    timeout: int | None = None,
) -> BuildResult:
    if not tree.is_dir():
        raise BuildError(f"source tree not found: {tree}")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("wb") as log:
        try:
            process = subprocess.run(
                command,
                cwd=tree,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
        except OSError as exc:
            raise BuildError(f"cannot start upstream build command {command!r}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise BuildError(f"upstream build timed out after {timeout}s") from exc
    if process.returncode != 0:
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-4_000:]
        raise BuildError(f"upstream build exited {process.returncode}:\n{tail}")
    return BuildResult(apk=_find_apk(tree), log_path=log_path)
