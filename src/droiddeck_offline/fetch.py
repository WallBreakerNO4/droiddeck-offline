"""Verified resource fetching with an out-of-tree content-addressed cache."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from .errors import ConfigError, FetchError
from .models import Pin

DownloadFn = Callable[[str, Path], None]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def curl_download(url: str, dest: Path) -> None:
    """Download with curl; retries cover transient GitHub asset CDN failures."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "curl",
        "-4",
        "-fsSL",
        "--http1.1",
        "--retry",
        "5",
        "--retry-all-errors",
        "--retry-delay",
        "2",
        "--connect-timeout",
        "30",
        "--max-time",
        "3600",
        "-o",
        str(dest),
        url,
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise FetchError(f"curl failed ({result.returncode}) for {url}: {result.stderr.strip()[:400]}")


class ResourceStore:
    """Content-addressed cache; the cache root must live outside the source checkout."""

    def __init__(self, cache_root: Path, repo_root: Path | None = None) -> None:
        self.root = cache_root.expanduser().resolve()
        if repo_root is not None:
            repo = repo_root.expanduser().resolve()
            if self.root == repo or self.root.is_relative_to(repo):
                raise ConfigError(f"cache directory {self.root} must be outside the source repository {repo}")
        self.root.mkdir(parents=True, exist_ok=True)

    def object_path(self, sha256: str) -> Path:
        return self.root / "objects" / sha256[:2] / sha256

    def fetch(
        self,
        url: str,
        sha256: str,
        size: int,
        *,
        label: str = "",
        download: DownloadFn = curl_download,
        candidate_urls: Sequence[str] | None = None,
    ) -> Path:
        urls = tuple(candidate_urls) if candidate_urls else (url,)
        final = self.object_path(sha256)
        if final.is_file():
            if final.stat().st_size == size and _sha256_file(final) == sha256:
                return final
            final.unlink(missing_ok=True)
        final.parent.mkdir(parents=True, exist_ok=True)
        errors: list[str] = []
        for candidate in urls:
            fd, name = tempfile.mkstemp(prefix=f".{sha256[:12]}.", suffix=".part", dir=final.parent)
            os.close(fd)
            part = Path(name)
            try:
                download(candidate, part)
                if not part.is_file():
                    raise FetchError("download produced no file")
                actual_size = part.stat().st_size
                if actual_size != size:
                    raise FetchError(f"size mismatch: expected {size}, got {actual_size}")
                actual_sha = _sha256_file(part)
                if actual_sha != sha256:
                    raise FetchError(f"sha256 mismatch: expected {sha256}, got {actual_sha}")
                os.replace(part, final)
                return final
            except FetchError as exc:
                part.unlink(missing_ok=True)
                errors.append(f"{candidate}: {exc}")
        raise FetchError(f"could not fetch {label or sha256}: " + "; ".join(errors))

    def fetch_candidates(
        self,
        urls: Sequence[str],
        sha256: str,
        size: int,
        *,
        label: str = "",
        download: DownloadFn = curl_download,
    ) -> Path:
        if not urls:
            raise FetchError("no candidate URLs supplied")
        return self.fetch(urls[0], sha256, size, label=label, download=download, candidate_urls=urls)


@dataclass(frozen=True)
class FetchedResources:
    rootfs: Path
    proton: Path
    packs: dict[str, Path]
    steam_parts: dict[str, Path]


def fetch_resources(
    pin: Pin,
    store: ResourceStore,
    *,
    download: DownloadFn = curl_download,
    progress: Callable[[str], None] | None = None,
) -> FetchedResources:
    def note(message: str) -> None:
        if progress is not None:
            progress(message)

    note(f"fetching rootfs {pin.rootfs.version}")
    rootfs = store.fetch(pin.rootfs.url, pin.rootfs.sha256, pin.rootfs.size, label="rootfs", download=download)
    note(f"fetching proton {pin.proton.version}")
    proton = store.fetch(pin.proton.url, pin.proton.sha256, pin.proton.size, label="proton", download=download)
    packs: dict[str, Path] = {}
    for name, pack in pin.packs.items():
        note(f"fetching pack {name} {pack.version}")
        packs[name] = store.fetch(pack.url, pack.sha256, pack.size, label=f"pack {name}", download=download)
    parts: dict[str, Path] = {}
    for part in pin.steam.parts:
        candidates = [f"{base}/{part.file}" for base in pin.steam.cdn_urls]
        note(f"fetching Steam part {part.block}")
        parts[part.file] = store.fetch_candidates(
            candidates,
            part.sha256,
            part.size,
            label=f"Steam {part.block}",
            download=download,
        )
    return FetchedResources(rootfs=rootfs, proton=proton, packs=packs, steam_parts=parts)
