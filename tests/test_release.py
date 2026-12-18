import json
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from droiddeck_offline.config import load_channels
from droiddeck_offline.errors import ConfigError, ReleaseError
from droiddeck_offline.models import Channel
from droiddeck_offline.release import (
    check_signer_isolation,
    list_releases,
    make_release_metadata,
    plan_retention,
    prune_releases,
    publish_release,
    release_notes,
    target_from_env,
    verify_private_repo,
)

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "WallBreakerNO4/droiddeck-offline"
TARGET = SOURCE
TOKEN = "github_actions_token_should_not_leak"


def _env() -> dict[str, str]:
    return {"GITHUB_REPOSITORY": TARGET, "GH_TOKEN": TOKEN}


def test_target_uses_current_repository_and_builtin_token_only() -> None:
    env = _env()
    env.update({
        "DROIDDECK_OFFLINE_RELEASE_REPO": "someone/else",
        "DROIDDECK_OFFLINE_RELEASE_CONFIRM": "private:someone/else",
        "DROIDDECK_OFFLINE_RELEASE_TOKEN": "must-not-be-used",
    })
    target = target_from_env(env)
    assert target.repo == SOURCE
    assert TOKEN not in repr(target)
    for missing in list(_env()):
        incomplete = _env()
        incomplete.pop(missing)
        with pytest.raises(ConfigError):
            target_from_env(incomplete)
    fallback = {"GITHUB_REPOSITORY": SOURCE, "GITHUB_TOKEN": TOKEN}
    assert target_from_env(fallback).repo == SOURCE
    with pytest.raises(ConfigError):
        target_from_env({"GITHUB_REPOSITORY": "not a repo", "GH_TOKEN": TOKEN})


def test_verify_private_repo_requires_confirmed_private_visibility() -> None:
    assert verify_private_repo(TARGET, api=lambda path: {"private": True, "visibility": "private"})["private"] is True
    for response in (
        {"private": False, "visibility": "public"},
        {"private": True, "visibility": "public"},
        {"private": False, "visibility": "private"},
        {"visibility": "private"},
        {},
    ):
        with pytest.raises(ReleaseError):
            verify_private_repo(TARGET, api=lambda path, r=response: r)  # type: ignore[misc]

    def broken(path: str) -> dict[str, object]:
        raise RuntimeError("404 not found")

    with pytest.raises(ReleaseError):
        verify_private_repo(TARGET, api=broken)


class FakeGh:
    def __init__(
        self,
        private: bool = True,
        releases: list[dict[str, object]] | None = None,
        pages: dict[int, list[dict[str, object]]] | None = None,
    ) -> None:
        self.private = private
        self.releases = releases or []
        self.pages = pages
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.api_calls: list[str] = []

    def api(self, path: str) -> object:
        self.api_calls.append(path)
        if path == f"repos/{TARGET}":
            return {"private": self.private, "visibility": "private" if self.private else "public"}
        if path.startswith(f"repos/{TARGET}/releases"):
            if self.pages is not None:
                query = parse_qs(urlsplit(path).query)
                page = int(query.get("page", ["1"])[0])
                return self.pages.get(page, [])
            return self.releases
        raise RuntimeError(f"unexpected API path {path}")

    def run(self, args: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        self.calls.append((args, dict(env)))
        return subprocess.CompletedProcess(["gh", *args], 0, "https://github.com/target/releases/tag/x\n", "")


def test_publish_release_checks_current_private_repository(tmp_path: Path) -> None:
    target = target_from_env(_env())
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"apk")
    notes = tmp_path / "notes.md"
    notes.write_text("notes", encoding="utf-8")
    gh = FakeGh(private=True)
    publish_release(
        target,
        tag="offline-preview-20261217-aaaaaaaaaaaa",
        title="Preview",
        notes_file=notes,
        files=[apk],
        channel=Channel.PREVIEW,
        api=gh.api,
        runner=gh.run,
    )
    assert gh.api_calls[0] == f"repos/{TARGET}"
    args, env = gh.calls[0]
    assert args[:3] == ["gh", "release", "create"]
    assert "--repo" in args and args[args.index("--repo") + 1] == SOURCE
    assert "--prerelease" in args
    assert env["GH_TOKEN"] == TOKEN
    assert TOKEN not in " ".join(args)
    # Public repo is refused before any upload command runs.
    public = FakeGh(private=False)
    with pytest.raises(ReleaseError):
        publish_release(
            target, tag="x", title="x", notes_file=notes, files=[apk], channel=Channel.STABLE,
            api=public.api, runner=public.run,
        )
    assert public.calls == []


def test_unsigned_stable_release_is_always_a_non_latest_prerelease(tmp_path: Path) -> None:
    target = target_from_env(_env())
    apk = tmp_path / "app-release-unsigned.apk"
    apk.write_bytes(b"apk")
    notes = tmp_path / "notes.md"
    notes.write_text("UNSIGNED", encoding="utf-8")
    gh = FakeGh(private=True)
    publish_release(
        target,
        tag="offline-stable-0.8.0085-2934f5b96a00",
        title="DroidDeck Offline stable [unsigned prerelease]",
        notes_file=notes,
        files=[apk],
        channel=Channel.STABLE,
        api=gh.api,
        runner=gh.run,
        unsigned=True,
    )
    args, _ = gh.calls[0]
    assert "--prerelease" in args
    assert "--latest=false" in args


def test_publish_refuses_existing_tag_without_overwrite(tmp_path: Path) -> None:
    target = target_from_env(_env())
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"apk")
    notes = tmp_path / "notes.md"
    notes.write_text("notes\n", encoding="utf-8")
    gh = FakeGh(releases=[{"tagName": "offline-tests-pr12-dddddddddddd"}])
    with pytest.raises(ReleaseError):
        publish_release(
            target, tag="offline-tests-pr12-dddddddddddd", title="t", notes_file=notes, files=[apk],
            channel=Channel.TESTS, api=gh.api, runner=gh.run,
        )
    assert gh.calls == []


def test_retention_keeps_seven_previews_three_tests_and_all_stable() -> None:
    channels = load_channels(ROOT / "config" / "channels.json")
    releases: list[dict[str, object]] = [
        {"tagName": f"offline-preview-202612{d:02d}-aaaaaaaaaaaa", "publishedAt": f"2026-12-{d:02d}T00:00:00Z"}
        for d in range(1, 12)
    ]
    releases += [
        {"tagName": f"offline-tests-pr{i}-bbbbbbbbbbbb", "publishedAt": f"2026-12-{i:02d}T00:00:00Z"}
        for i in range(1, 7)
    ]
    releases += [
        {"tagName": f"offline-stable-0.8.00{i:02d}-cccccccccccc", "publishedAt": f"2026-01-{i:02d}T00:00:00Z"}
        for i in range(1, 5)
    ]
    releases += [{"tagName": "unrelated-release", "publishedAt": "2026-12-01T00:00:00Z"}]
    prune = plan_retention(releases, channels)
    assert len([t for t in prune if t.startswith("offline-preview-")]) == 4
    assert len([t for t in prune if t.startswith("offline-tests-")]) == 3
    assert not [t for t in prune if t.startswith("offline-stable-")]
    assert "unrelated-release" not in prune
    # newest previews/tests are kept
    assert "offline-preview-20261211-aaaaaaaaaaaa" not in prune
    assert "offline-preview-20261205-aaaaaaaaaaaa" not in prune
    assert "offline-preview-20261204-aaaaaaaaaaaa" in prune
    assert "offline-tests-pr6-bbbbbbbbbbbb" not in prune
    assert "offline-tests-pr4-bbbbbbbbbbbb" not in prune
    assert "offline-tests-pr3-bbbbbbbbbbbb" in prune


def test_signer_isolation_rejects_shared_key_across_channels() -> None:
    signer = "a" * 64
    other = "b" * 64
    releases = [
        {"tagName": "offline-stable-0.8.0085-2934f5b96a00", "body": f"offline-signer: {signer}"},
        {"tagName": "offline-preview-20261217-aaaaaaaaaaaa", "body": f"offline-signer: {other}"},
    ]
    check_signer_isolation(Channel.STABLE, signer, releases)
    check_signer_isolation(Channel.PREVIEW, other, releases)
    with pytest.raises(ReleaseError):
        check_signer_isolation(Channel.PREVIEW, signer, releases)
    with pytest.raises(ReleaseError):
        check_signer_isolation(Channel.TESTS, other, releases)


def _page_releases(count: int, *, start: int = 0, prefix: str = "unrelated") -> list[dict[str, object]]:
    return [
        {"tagName": f"{prefix}-{index:04d}", "publishedAt": "2026-12-01T00:00:00Z"}
        for index in range(start, start + count)
    ]


def test_list_releases_paginates_until_the_final_partial_page() -> None:
    gh = FakeGh()
    gh.pages = {
        1: _page_releases(100, start=0),
        2: _page_releases(100, start=100),
        3: _page_releases(5, start=200),
    }
    releases = list_releases(TARGET, api=gh.api)
    assert len(releases) == 205
    assert releases[-1]["tagName"] == "unrelated-0204"
    release_paths = [path for path in gh.api_calls if "/releases" in path]
    assert len(release_paths) == 3
    for page, path in enumerate(release_paths, start=1):
        assert parse_qs(urlsplit(path).query)["page"] == [str(page)]
        assert parse_qs(urlsplit(path).query)["per_page"] == ["100"]


def test_list_releases_stops_when_a_page_repeats_to_avoid_infinite_pagination() -> None:
    class Repeated:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, path: str) -> object:
            self.calls += 1
            return _page_releases(100, start=0)

    api = Repeated()
    releases = list_releases(TARGET, api=api)
    assert len(releases) == 100
    assert api.calls == 2


def test_publish_refuses_existing_tag_and_signer_conflict_found_on_later_pages(tmp_path: Path) -> None:
    target = target_from_env(_env())
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"apk")
    notes = tmp_path / "notes.md"
    notes.write_text("notes\n", encoding="utf-8")

    later_tag = FakeGh(pages={1: _page_releases(100), 2: [{"tagName": "offline-tests-pr12-dddddddddddd"}]})
    with pytest.raises(ReleaseError):
        publish_release(
            target, tag="offline-tests-pr12-dddddddddddd", title="t", notes_file=notes, files=[apk],
            channel=Channel.TESTS, api=later_tag.api, runner=later_tag.run,
        )
    assert later_tag.calls == []

    signer = "a" * 64
    later_signer = FakeGh(
        pages={
            1: _page_releases(100),
            2: [{"tagName": "offline-preview-20261217-aaaaaaaaaaaa", "body": f"offline-signer: {signer}"}],
        }
    )
    with pytest.raises(ReleaseError):
        publish_release(
            target, tag="offline-stable-0.9.0-bbbbbbbbbbbb", title="t", notes_file=notes, files=[apk],
            channel=Channel.STABLE, api=later_signer.api, runner=later_signer.run, signer_sha256=signer,
        )
    assert later_signer.calls == []


def test_prune_releases_plans_retention_from_paginated_history() -> None:
    channels = load_channels(ROOT / "config" / "channels.json")
    target = target_from_env(_env())
    previews: list[dict[str, object]] = [
        {"tagName": f"offline-preview-202612{d:02d}-aaaaaaaaaaaa", "publishedAt": f"2026-12-{d:02d}T00:00:00Z"}
        for d in range(1, 9)
    ]
    gh = FakeGh(pages={1: _page_releases(100), 2: previews})
    assert prune_releases(target, channels, api=gh.api, dry_run=True) == ["offline-preview-20261201-aaaaaaaaaaaa"]


def test_publish_release_serializes_concurrent_first_releases_with_same_signer(tmp_path: Path) -> None:
    target = target_from_env(_env())
    notes = tmp_path / "notes.md"
    notes.write_text("notes\n", encoding="utf-8")
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"apk")
    signer = "c" * 64
    lock = threading.Lock()
    released: list[dict[str, object]] = []
    created: list[str] = []

    class RacingGh(FakeGh):
        def __init__(self) -> None:
            super().__init__()
            self.first = True
            self.first_listed = threading.Event()

        def api(self, path: str) -> object:
            if path.startswith(f"repos/{TARGET}/releases"):
                with lock:
                    return list(released)
            return super().api(path)

        def run(self, args: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            with lock:
                created.append(args[3])
                released.append({
                    "tagName": args[3],
                    "body": f"offline-signer: {signer}",
                    "publishedAt": "2026-12-17T00:00:00Z",
                })
            time.sleep(0.05)
            return super().run(args, env=env)

    gh = RacingGh()
    errors: list[BaseException] = []

    def attempt(tag: str, channel: Channel) -> None:
        try:
            publish_release(
                target, tag=tag, title="t", notes_file=notes, files=[apk], channel=channel,
                api=gh.api, runner=gh.run, signer_sha256=signer,
            )
        except BaseException as exc:  # pragma: no cover - captured for the assertion
            errors.append(exc)

    threads = [
        threading.Thread(target=attempt, args=("offline-stable-0.9.0-dddddddddddd", Channel.STABLE)),
        threading.Thread(target=attempt, args=("offline-preview-20261217-dddddddddddd", Channel.PREVIEW)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(created) == 1
    assert len(errors) == 1 and isinstance(errors[0], ReleaseError)


def test_release_metadata_and_notes_contain_no_secrets_or_paths(tmp_path: Path) -> None:
    meta = make_release_metadata(
        channel=Channel.TESTS,
        package="com.droiddeck.offline.tests",
        commit="d" * 40,
        tag="offline-tests-pr12-dddddddddddd",
        upstream_tag="pr-12",
        upstream_version="pr-12",
        apk_sha256="e" * 64,
        apk_size=123,
        signer_sha256="f" * 64,
        manifest_sha256="1" * 64,
        resources={"rootfs": "ubuntu-r1-rc7", "proton": "DroidDeck-Proton-11-19.1", "steam": "1793740892"},
        pr=12,
        version="pr-12",
        version_code=41,
    )
    assert meta["channel"] == "tests" and meta["package"] == "com.droiddeck.offline.tests"
    assert meta["tag"] == "offline-tests-pr12-dddddddddddd"
    assert meta["version"] == "pr-12" and meta["version_code"] == 41
    assert meta["source_commit"] == "d" * 40
    notes = release_notes(meta)
    assert f"offline-signer: {'f' * 64}" in notes
    assert "DroidDeck-Proton-11-19.1" in notes and "176" not in notes
    assert "`offline-tests-pr12-dddddddddddd`" in notes
    assert "`pr-12`" in notes and "version code 41" in notes
    assert "`" + "d" * 40 + "`" in notes
    encoded = json.dumps(meta)
    assert meta["signed"] is True
    assert TOKEN not in encoded and "keystore" not in encoded.lower() and "/home/" not in encoded and "password" not in encoded.lower()


def test_unsigned_metadata_and_notes_cannot_look_installable() -> None:
    meta = make_release_metadata(
        channel=Channel.STABLE,
        package="com.droiddeck.offline",
        commit="2934f5b96a007afd4184a5e9f746e4599c1a9ca9",
        tag="offline-stable-0.8.0085-2934f5b96a00",
        upstream_tag="0.8.0085",
        upstream_version="0.8.0085",
        apk_sha256="e" * 64,
        apk_size=123,
        signer_sha256=None,
        manifest_sha256="1" * 64,
        resources={"rootfs": "ubuntu-r1-rc7"},
        version="0.8.0085",
        version_code=22,
    )
    notes = release_notes(meta)
    assert meta["signed"] is False and meta["signer_sha256"] is None
    assert "UNSIGNED PRERELEASE" in notes
    assert "NOT AN INSTALLABLE PRODUCTION RELEASE" in notes
    assert "offline-signer: unsigned" in notes
    assert "Install with `adb install`" not in notes
