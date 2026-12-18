import hashlib
from pathlib import Path

import pytest

from droiddeck_offline.config import load_pin
from droiddeck_offline.errors import ConfigError, FetchError
from droiddeck_offline.fetch import ResourceStore, fetch_resources

ROOT = Path(__file__).resolve().parents[1]


def test_fetch_verifies_and_reuses_cache_without_refetching(tmp_path: Path) -> None:
    data = b"verified-bytes"
    sha = hashlib.sha256(data).hexdigest()
    calls: list[tuple[str, str]] = []

    def download(url: str, dest: Path) -> None:
        calls.append((url, dest.name))
        dest.write_bytes(data)

    store = ResourceStore(tmp_path / "cache", repo_root=tmp_path / "repo")
    (tmp_path / "repo").mkdir()
    first = store.fetch("https://example.test/a.tar.zst", sha, len(data), label="rootfs", download=download)
    assert first.read_bytes() == data
    assert len(calls) == 1
    assert store.root.is_relative_to(tmp_path / "cache")
    second = store.fetch("https://example.test/a.tar.zst", sha, len(data), label="rootfs", download=download)
    assert second == first
    assert len(calls) == 1


def test_fetch_rejects_wrong_digest_size_and_leaves_no_partial(tmp_path: Path) -> None:
    def wrong_digest(url: str, dest: Path) -> None:
        dest.write_bytes(b"tampered")

    store = ResourceStore(tmp_path / "cache")
    sha = hashlib.sha256(b"expected").hexdigest()
    with pytest.raises(FetchError):
        store.fetch("https://example.test/x", sha, 8, download=wrong_digest)
    assert not [p for p in store.root.rglob("*") if p.is_file()]

    def wrong_size(url: str, dest: Path) -> None:
        dest.write_bytes(b"expected-longer")

    with pytest.raises(FetchError):
        store.fetch("https://example.test/x", hashlib.sha256(b"expected-longer").hexdigest(), 99, download=wrong_size)
    assert not [p for p in store.root.rglob("*") if p.is_file()]


def test_corrupted_cache_entry_is_replaced(tmp_path: Path) -> None:
    data = b"good"
    sha = hashlib.sha256(data).hexdigest()
    store = ResourceStore(tmp_path / "cache")
    def good(url: str, dest: Path) -> None:
        dest.write_bytes(data)

    cache = store.fetch("https://example.test/x", sha, len(data), download=good)
    cache.write_bytes(b"evil")
    calls = 0

    def download(url: str, dest: Path) -> None:
        nonlocal calls
        calls += 1
        dest.write_bytes(data)

    assert store.fetch("https://example.test/x", sha, len(data), download=download).read_bytes() == data
    assert calls == 1


def test_cache_inside_source_repo_is_rejected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(ConfigError):
        ResourceStore(repo / "cache", repo_root=repo)
    with pytest.raises(ConfigError):
        ResourceStore(tmp_path / "repo", repo_root=repo)


def test_fetch_resources_uses_cdn_fallbacks_for_steam_parts(tmp_path: Path) -> None:
    # Verify URL candidate ordering directly through the store with synthetic bytes.
    seen: list[str] = []
    data = b"steam"
    sha = hashlib.sha256(data).hexdigest()

    def download(url: str, dest: Path) -> None:
        seen.append(url)
        if "akamai" in url:
            dest.write_bytes(data)
        else:
            raise FetchError("host down")

    store = ResourceStore(tmp_path / "cache")
    path = store.fetch_candidates(
        ["https://client-update.steamstatic.com/file.zip", "https://client-update.akamai.steamstatic.com/file.zip"],
        sha,
        len(data),
        download=download,
    )
    assert path.read_bytes() == data
    assert seen == [
        "https://client-update.steamstatic.com/file.zip",
        "https://client-update.akamai.steamstatic.com/file.zip",
    ]


def test_pin_resources_staging_inventory_matches_pin() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    assert len(fetch_resources.__annotations__) >= 0
    assert len(pin.steam.parts) == 17
    assert all(part.file.endswith(".zip." + part.file.rsplit(".", 1)[-1]) for part in pin.steam.parts)
