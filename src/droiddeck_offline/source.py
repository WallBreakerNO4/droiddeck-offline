"""Upstream source export and patch application."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigError, PatchError

_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_PATCH_PATH = re.compile(r"^[ab]/(.+)$")


@dataclass(frozen=True)
class ExportedSource:
    commit: str
    url: str
    tree: Path
    tree_digest: str


def _run(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, cwd=cwd, env=env, capture_output=True)


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


def _mirror(repo_url: str, cache_root: Path) -> Path:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", repo_url)
    mirror = cache_root / "upstream" / f"{slug}.git"
    if not (mirror / "HEAD").is_file():
        mirror.parent.mkdir(parents=True, exist_ok=True)
        result = _run(["git", "init", "--bare", "-q", str(mirror)])
        _check(result.returncode == 0, f"cannot create upstream mirror: {result.stderr.decode(errors='replace')}")
    return mirror


def _git(mirror: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return _run(["git", "--git-dir", str(mirror), *args])


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for base, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        base_path = Path(base)
        for name in sorted(files):
            if name == ".git":
                continue
            path = base_path / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink():
                digest.update(b"L" + rel.encode("utf-8") + b"\0" + os.readlink(path).encode("utf-8") + b"\0")
            elif path.is_file():
                digest.update(b"F" + rel.encode("utf-8") + b"\0")
                with path.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1 << 20), b""):
                        digest.update(chunk)
                digest.update(b"\0")
    return digest.hexdigest()


def export_upstream(
    repo: str,
    commit: str,
    dest: Path,
    cache_root: Path,
    *,
    repo_url: str | None = None,
    ref: str | None = None,
    with_submodules: bool = True,
) -> ExportedSource:
    if not _SHA40.fullmatch(commit):
        raise ConfigError(f"upstream commit must be a 40-char lowercase SHA: {commit!r}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) and repo_url is None:
        raise ConfigError(f"invalid upstream repository: {repo!r}")
    if dest.exists():
        raise ConfigError(f"upstream destination already exists: {dest}")
    url = repo_url or f"https://github.com/{repo}.git"
    mirror = _mirror(url, cache_root)
    fetch_ref = ref or commit
    fetch = _git(mirror, "fetch", "--no-tags", "--depth", "1", url, fetch_ref)
    if fetch.returncode != 0:
        raise ConfigError(f"cannot fetch {repo}@{fetch_ref}: {fetch.stderr.decode(errors='replace').strip()[:400]}")
    fetched = _git(mirror, "rev-parse", "FETCH_HEAD")
    if fetched.returncode != 0 or fetched.stdout.decode().strip() != commit:
        actual = fetched.stdout.decode().strip() if fetched.returncode == 0 else "unknown"
        raise ConfigError(f"fetched commit {actual} does not match pinned commit {commit}")
    # Make sure the fetched commit is reachable by a ref so a shared clone can check it out.
    pinned_ref = f"refs/ddoffline/pinned-{commit[:16]}"
    if _git(mirror, "update-ref", pinned_ref, commit).returncode != 0:
        raise ConfigError(f"cannot record pinned ref in upstream mirror for {commit}")
    dest.mkdir(parents=True)
    init = _run(["git", "init", "-q", str(dest)])
    if init.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise ConfigError(f"cannot initialise upstream work tree: {init.stderr.decode(errors='replace').strip()[:400]}")
    checkout = _run(["git", "-C", str(dest), "fetch", "-q", "--no-tags", "--depth", "1", str(mirror), f"{pinned_ref}:refs/ddoffline/pinned"])
    if checkout.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise ConfigError(f"cannot fetch pinned source from mirror: {checkout.stderr.decode(errors='replace').strip()[:400]}")
    resolved = _run(["git", "-C", str(dest), "rev-parse", "FETCH_HEAD"])
    if resolved.returncode != 0 or resolved.stdout.decode().strip() != commit:
        shutil.rmtree(dest, ignore_errors=True)
        raise ConfigError(f"mirror returned unexpected commit for {commit}")
    checkout = _run(["git", "-C", str(dest), "checkout", "-q", "--detach", commit])
    if checkout.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise ConfigError(f"cannot check out {commit}: {checkout.stderr.decode(errors='replace').strip()[:400]}")
    _run(["git", "-C", str(dest), "remote", "add", "origin", url])
    if with_submodules and (dest / ".gitmodules").is_file():
        sub = _run(
            [
                "git", "-C", str(dest),
                "-c", "protocol.file.allow=never",
                "-c", "protocol.ext.allow=never",
                "submodule", "update", "--init", "--recursive",
            ]
        )
        if sub.returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)
            raise ConfigError(f"cannot fetch upstream submodules: {sub.stderr.decode(errors='replace').strip()[:400]}")
    return ExportedSource(commit=commit, url=url, tree=dest, tree_digest=tree_digest(dest))


def patch_files(patches_dir: Path) -> list[Path]:
    files = sorted(path for path in patches_dir.glob("*.patch") if path.is_file())
    if not files:
        raise PatchError(f"no patch files found in {patches_dir}")
    for path in files:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("+++ ") or line.startswith("--- "):
                target = line[4:].split("\t", 1)[0].strip()
                if target == "/dev/null":
                    continue
                match = _PATCH_PATH.fullmatch(target)
                if not match:
                    raise PatchError(f"{path.name}: invalid patch path {target!r}")
                parts = Path(match.group(1)).parts
                if not parts or ".." in parts or Path(match.group(1)).is_absolute():
                    raise PatchError(f"{path.name}: unsafe patch path {target!r}")
    return files


def patch_digest(patches_dir: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(patches_dir.glob("*.patch")):
        digest.update(path.read_bytes())
    return digest.hexdigest()


def apply_patches(tree: Path, patches_dir: Path) -> list[str]:
    if not tree.is_dir():
        raise PatchError(f"source tree does not exist: {tree}")
    files = patch_files(patches_dir)
    applied: list[str] = []
    for patch in files:
        # Check first so a partial series never leaves a half-patched tree.
        check = _run(["git", "apply", "--check", "--whitespace=nowarn", str(patch.resolve())], cwd=tree)
        if check.returncode != 0:
            raise PatchError(f"{patch.name} does not apply: {check.stderr.decode(errors='replace').strip()[:600]}")
        result = _run(["git", "apply", "--whitespace=nowarn", str(patch.resolve())], cwd=tree)
        if result.returncode != 0:
            raise PatchError(f"{patch.name} failed to apply: {result.stderr.decode(errors='replace').strip()[:600]}")
        applied.append(patch.name)
    return applied
