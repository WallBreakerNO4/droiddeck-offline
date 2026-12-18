import json
from pathlib import Path

import pytest

from droiddeck_offline.catalog import (
    parse_catalog,
    parse_verification_state,
    plan_watch,
    record_verification_success,
    resolve_manual_pr,
    utc_day,
    verification_release_entries,
)
from droiddeck_offline.config import ConfigError, load_channels, load_pin
from droiddeck_offline.models import Channel, ManualPr, ReleaseRef

ROOT = Path(__file__).resolve().parents[1]

CATALOG = {
    "schema": 1,
    "sourceRepo": "Droid-Deck/DroidDeck",
    "ciRepo": "Droid-Deck/DroidDeck-CI",
    "generatedAt": 1797504815030,
    "mainVersionCode": 22,
    "stable": {
        "tag": "0.8.0085",
        "title": "DroidDeck 0.8.0085",
        "summary": "stable",
        "commit": "2934f5b96a007afd4184a5e9f746e4599c1a9ca9",
        "pr": 0,
        "version": "0.8.0085",
        "versionCode": 22,
        "publishedAt": 1797023413000,
        "url": "https://github.com/Droid-Deck/DroidDeck/releases/tag/0.8.0085",
        "apks": {},
    },
    "preview": {
        "tag": "main-cdf8a69",
        "title": "preview",
        "summary": "preview",
        "commit": "cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648",
        "pr": 0,
        "version": None,
        "versionCode": 22,
        "publishedAt": 1797504722000,
        "url": "https://github.com/Droid-Deck/DroidDeck-CI/releases/tag/main-cdf8a69",
        "mergedPr": 4399,
        "apks": {},
    },
    "previews": [],
    "recentPreviews": [],
    "tests": [],
}


def test_parse_catalog_keeps_stable_and_preview_identity() -> None:
    catalog = parse_catalog(json.dumps(CATALOG))
    assert catalog.stable == ReleaseRef(
        commit="2934f5b96a007afd4184a5e9f746e4599c1a9ca9",
        tag="0.8.0085",
        version="0.8.0085",
        version_code=22,
        pr=0,
        title="DroidDeck 0.8.0085",
    )
    assert catalog.preview is not None
    assert catalog.preview.commit == "cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648"
    assert catalog.preview.pr == 0


def test_parse_catalog_rejects_wrong_identity_or_missing_commits() -> None:
    with pytest.raises(ConfigError):
        parse_catalog("{")
    bad = dict(CATALOG, sourceRepo="someone/else")
    with pytest.raises(ConfigError):
        parse_catalog(json.dumps(bad))
    missing = json.loads(json.dumps(CATALOG))
    missing["preview"]["commit"] = "not-a-sha"
    with pytest.raises(ConfigError):
        parse_catalog(json.dumps(missing))


def _releases() -> list[dict[str, object]]:
    return [
        {"tag": "offline-preview-20261216-cdf8a69ba8a2", "createdAt": "2026-12-16T10:00:00Z", "channel": "preview",
         "commit": "cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648"},
        {"tag": "offline-tests-pr12-abcdef123456", "createdAt": "2026-12-16T11:00:00Z", "channel": "tests",
         "commit": "2" * 40},
        {"tag": "offline-stable-0.8.0085-2934f5b96a00", "createdAt": "2026-12-15T09:00:00Z", "channel": "stable",
         "commit": "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"},
    ]


def test_watch_skips_stable_already_published_and_preview_already_published() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    catalog = parse_catalog(json.dumps(CATALOG))
    plan = plan_watch(
        catalog=catalog,
        pin=pin,
        channels=load_channels(ROOT / "config" / "channels.json"),
        existing=_releases(),
        now=1_800_000_000,
        pr=None,
    )
    assert plan == []


def test_planning_threads_real_version_code_tag_and_sha_for_every_channel() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    channels = load_channels(ROOT / "config" / "channels.json")
    data = json.loads(json.dumps(CATALOG))
    data["mainVersionCode"] = 41
    data["preview"]["versionCode"] = 40
    data["preview"]["tag"] = "main-cdf8a69"
    data["stable"]["versionCode"] = 39
    catalog = parse_catalog(json.dumps(data))
    assert catalog.main_version_code == 41
    now = utc_day("2026-12-17T12:00:00Z")
    plan = plan_watch(catalog=catalog, pin=pin, channels=channels, existing=[], now=now, pr=None)
    by_channel = {action.channel: action for action in plan}
    assert by_channel[Channel.PREVIEW].version == "main-cdf8a69"
    assert by_channel[Channel.PREVIEW].upstream_tag == "main-cdf8a69"
    assert by_channel[Channel.PREVIEW].version_code == 40
    assert by_channel[Channel.PREVIEW].commit == "cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648"
    assert by_channel[Channel.PREVIEW].tag == "offline-preview-20261217-cdf8a69ba8a2"
    assert by_channel[Channel.STABLE].version == "0.8.0085"
    assert by_channel[Channel.STABLE].upstream_tag == "0.8.0085"
    assert by_channel[Channel.STABLE].version_code == 39
    manual = ManualPr(number=4399, commit="e" * 40, title="fix")
    tests = plan_watch(catalog=catalog, pin=pin, channels=channels, existing=[], now=now, pr=manual)
    assert len(tests) == 1
    assert tests[0].channel is Channel.TESTS
    assert tests[0].version == "pr-4399"
    assert tests[0].upstream_tag == "pr-4399"
    assert tests[0].version_code == 41
    assert tests[0].tag == "offline-tests-pr4399-eeeeeeeeeeee"


def test_watch_builds_new_stable_when_catalog_moves() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    data = json.loads(json.dumps(CATALOG))
    data["stable"]["tag"] = "0.9.0"
    data["stable"]["version"] = "0.9.0"
    data["stable"]["versionCode"] = 23
    data["stable"]["commit"] = "a" * 40
    plan = plan_watch(
        catalog=parse_catalog(json.dumps(data)),
        pin=pin,
        channels=load_channels(ROOT / "config" / "channels.json"),
        existing=_releases(),
        now=1_800_000_000,
        pr=None,
    )
    assert [a.channel for a in plan] == [Channel.STABLE]
    assert plan[0].commit == "a" * 40
    assert plan[0].version == "0.9.0"
    assert plan[0].upstream_tag == "0.9.0"
    assert plan[0].tag == "offline-stable-0.9.0-aaaaaaaaaaaa"


def test_preview_is_limited_to_one_per_utc_day() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    channels = load_channels(ROOT / "config" / "channels.json")
    catalog = parse_catalog(json.dumps(CATALOG))
    existing = [
        {"tag": "offline-preview-20261217-111111111111", "createdAt": "2026-12-17T01:00:00Z", "channel": "preview",
         "commit": "1" * 40},
        {"tag": "offline-stable-0.8.0085-2934f5b96a00", "createdAt": "2026-12-15T09:00:00Z"},
    ]
    now = utc_day("2026-12-17T12:00:00Z")
    plan = plan_watch(catalog=catalog, pin=pin, channels=channels, existing=existing, now=now, pr=None)
    assert all(a.channel != Channel.PREVIEW for a in plan)
    # Next UTC day allows a preview build.
    plan = plan_watch(
        catalog=catalog,
        pin=pin,
        channels=channels,
        existing=existing,
        now=utc_day("2026-12-18T00:00:01Z"),
        pr=None,
    )
    assert [a.channel for a in plan] == [Channel.PREVIEW]
    assert plan[0].tag.startswith("offline-preview-20261218-")
    assert plan[0].version == "main-cdf8a69"
    assert plan[0].upstream_tag == "main-cdf8a69"


def test_watch_skips_preview_with_an_older_existing_release_for_same_commit() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    channels = load_channels(ROOT / "config" / "channels.json")
    catalog = parse_catalog(json.dumps(CATALOG))
    existing = [
        {"tag": "offline-preview-20261210-cdf8a69ba8a2", "createdAt": "2026-12-10T01:00:00Z", "channel": "preview",
         "commit": "cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648"}
    ]
    plan = plan_watch(
        catalog=catalog,
        pin=pin,
        channels=channels,
        existing=existing,
        now=utc_day("2026-12-17T12:00:00Z"),
        pr=None,
    )
    assert all(a.channel != Channel.PREVIEW for a in plan)


def test_manual_pr_is_only_built_when_asked_and_deduplicates_by_commit() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    channels = load_channels(ROOT / "config" / "channels.json")
    catalog = parse_catalog(json.dumps(CATALOG))
    manual = ManualPr(number=4399, commit="cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648", title="fix")
    existing = [
        {"tag": "offline-preview-20261216-cdf8a69ba8a2", "createdAt": "2026-12-16T10:00:00Z"},
        {"tag": "offline-stable-0.8.0085-2934f5b96a00", "createdAt": "2026-12-15T09:00:00Z"},
    ]
    plan = plan_watch(catalog=catalog, pin=pin, channels=channels, existing=existing, now=0, pr=manual)
    assert [a.channel for a in plan] == [Channel.TESTS]
    test_action = plan[0]
    assert test_action.pr == 4399
    assert test_action.commit == manual.commit
    assert test_action.package == "com.droiddeck.offline.tests"
    assert test_action.tag == "offline-tests-pr4399-cdf8a69ba8a2"

    existing.append({"tag": test_action.tag, "createdAt": "2026-12-17T00:00:00Z"})
    assert plan_watch(catalog=catalog, pin=pin, channels=channels, existing=existing, now=0, pr=manual) == []
    # Without an explicit PR request no test build is scheduled.
    assert all(a.channel != Channel.TESTS for a in plan_watch(
        catalog=catalog, pin=pin, channels=channels, existing=existing, now=0, pr=None
    ))


def test_manual_pr_with_empty_history_only_plans_the_requested_test_build() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    channels = load_channels(ROOT / "config" / "channels.json")
    catalog = parse_catalog(json.dumps(CATALOG))
    manual = ManualPr(number=4399, commit="c" * 40, title="fix")
    plan = plan_watch(catalog=catalog, pin=pin, channels=channels, existing=[], now=0, pr=manual)
    assert [a.channel for a in plan] == [Channel.TESTS]
    action = plan[0]
    assert action.pr == 4399
    assert action.commit == "c" * 40
    assert action.tag == "offline-tests-pr4399-cccccccccccc"
    assert action.version == "pr-4399"
    assert action.upstream_tag == "pr-4399"
    assert action.version_code == (catalog.main_version_code or (catalog.preview.version_code if catalog.preview else catalog.stable.version_code))


def test_verification_state_records_successes_and_deduplicates_scheduled_runs(tmp_path: Path) -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    channels = load_channels(ROOT / "config" / "channels.json")
    catalog = parse_catalog(json.dumps(CATALOG))
    state = tmp_path / "verification-state.json"
    stable_commit = "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"
    preview_commit = "cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648"
    assert record_verification_success(
        state,
        channel=Channel.STABLE,
        tag="offline-stable-0.8.0085-2934f5b96a00",
        commit=stable_commit,
        verified_at="2026-12-17T12:00:00Z",
    ) is True
    assert record_verification_success(
        state,
        channel=Channel.PREVIEW,
        tag="offline-preview-20261217-cdf8a69ba8a2",
        commit=preview_commit,
        verified_at="2026-12-17T12:00:00Z",
    ) is True
    assert record_verification_success(
        state,
        channel=Channel.PREVIEW,
        tag="offline-preview-20261217-cdf8a69ba8a2",
        commit=preview_commit,
        verified_at="2026-12-17T12:00:00Z",
    ) is False
    records = parse_verification_state(state.read_text(encoding="utf-8"))
    assert set(records) == {Channel.STABLE, Channel.PREVIEW}
    entries = verification_release_entries(records)
    now = utc_day("2026-12-17T12:00:00Z")
    assert plan_watch(catalog=catalog, pin=pin, channels=channels, existing=entries, now=now, pr=None) == []
    # The same preview commit stays verified on later days; a new preview commit is
    # still limited to one scheduled preview build per UTC day.
    assert plan_watch(
        catalog=catalog, pin=pin, channels=channels, existing=entries,
        now=utc_day("2026-12-18T00:00:01Z"), pr=None,
    ) == []
    moved = json.loads(json.dumps(CATALOG))
    moved["preview"]["commit"] = "e" * 40
    moved["preview"]["tag"] = "main-eeeeeee"
    moved_catalog = parse_catalog(json.dumps(moved))
    assert plan_watch(
        catalog=moved_catalog, pin=pin, channels=channels, existing=entries,
        now=utc_day("2026-12-17T18:00:00Z"), pr=None,
    ) == []
    next_day = plan_watch(
        catalog=moved_catalog, pin=pin, channels=channels, existing=entries,
        now=utc_day("2026-12-18T00:00:01Z"), pr=None,
    )
    assert [action.channel for action in next_day] == [Channel.PREVIEW]
    assert next_day[0].commit == "e" * 40
    assert record_verification_success(
        state,
        channel=Channel.PREVIEW,
        tag="offline-preview-20261218-eeeeeeeeeeee",
        commit="e" * 40,
        verified_at="2026-12-18T00:00:01Z",
    ) is True
    updated = parse_verification_state(state.read_text(encoding="utf-8"))
    assert updated[Channel.PREVIEW].commit == "e" * 40
    assert updated[Channel.STABLE].commit == stable_commit


def test_verification_state_rejects_invalid_or_mismatched_entries(tmp_path: Path) -> None:
    state = tmp_path / "verification-state.json"
    with pytest.raises(ConfigError):
        parse_verification_state('{"schema": 2, "channels": {}}')
    with pytest.raises(ConfigError):
        parse_verification_state('{"schema": 1, "channels": {"unknown": {}}}')
    with pytest.raises(ConfigError):
        record_verification_success(
            state,
            channel=Channel.PREVIEW,
            tag="offline-stable-0.8.0085-2934f5b96a00",
            commit="2934f5b96a007afd4184a5e9f746e4599c1a9ca9",
            verified_at="2026-12-17T12:00:00Z",
        )
    with pytest.raises(ConfigError):
        record_verification_success(
            state,
            channel=Channel.STABLE,
            tag="offline-stable-0.8.0085-2934f5b96a00",
            commit="a" * 40,
            verified_at="2026-12-17T12:00:00Z",
        )


def test_manual_pr_deduplicates_against_older_test_tags_without_commit_field() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    channels = load_channels(ROOT / "config" / "channels.json")
    catalog = parse_catalog(json.dumps(CATALOG))
    manual = ManualPr(number=4399, commit="c" * 40, title="fix")
    existing = [{"tag": "offline-tests-pr4399-cccccccccccc", "createdAt": "2026-12-16T11:00:00Z"}]
    assert plan_watch(catalog=catalog, pin=pin, channels=channels, existing=existing, now=0, pr=manual) == []


def test_resolve_manual_pr_requires_matching_open_pr_head(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_api(path: str) -> dict[str, object]:
        assert path == "repos/Droid-Deck/DroidDeck/pulls/4399"
        return {
            "number": 4399,
            "state": "open",
            "head": {"sha": "c" * 40, "repo": {"full_name": "fork/DroidDeck"}},
            "title": "fix something",
        }

    pr = resolve_manual_pr(4399, api=fake_api)
    assert pr.number == 4399
    assert pr.commit == "c" * 40
    assert pr.head_repo == "fork/DroidDeck"

    def closed_api(path: str) -> dict[str, object]:
        return {"number": 4399, "state": "closed", "head": {"sha": "c" * 40}, "title": "x"}

    with pytest.raises(ConfigError):
        resolve_manual_pr(4399, api=closed_api)
    with pytest.raises(ConfigError):
        resolve_manual_pr(0, api=fake_api)
