import json
from pathlib import Path
from typing import Any

import pytest

from droiddeck_offline.catalog import parse_catalog, parse_existing_release, plan_watch
from droiddeck_offline.config import ConfigError, load_channels, load_pin
from droiddeck_offline.models import Channel, ReleaseRef

ROOT = Path(__file__).resolve().parents[1]

CATALOG: dict[str, Any] = {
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


def test_parse_catalog_reads_stable_and_ignores_preview() -> None:
    catalog = parse_catalog(json.dumps(CATALOG))
    assert catalog.stable == ReleaseRef(
        commit="2934f5b96a007afd4184a5e9f746e4599c1a9ca9",
        tag="0.8.0085",
        version="0.8.0085",
        version_code=22,
        pr=0,
        title="DroidDeck 0.8.0085",
    )
    assert catalog.preview is None


@pytest.mark.parametrize(
    "preview",
    [
        None,
        "broken-preview",
        [],
        {"commit": "not-a-sha", "tag": "", "versionCode": -1},
        {"commit": None},
    ],
)
def test_parse_catalog_ignores_corrupt_preview_without_affecting_stable(preview: object) -> None:
    data = json.loads(json.dumps(CATALOG))
    data["preview"] = preview
    catalog = parse_catalog(json.dumps(data))
    assert catalog.stable.commit == "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"
    assert catalog.stable.version == "0.8.0085"
    assert catalog.preview is None


def test_parse_catalog_ignores_missing_or_corrupt_preview_collections() -> None:
    data = json.loads(json.dumps(CATALOG))
    del data["preview"]
    data["previews"] = "broken"
    data["recentPreviews"] = None
    data["tests"] = {"unexpected": True}
    data["mainVersionCode"] = "broken"
    data["generatedAt"] = -1
    catalog = parse_catalog(json.dumps(data))
    assert catalog.stable.commit == "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"
    assert catalog.preview is None
    assert catalog.main_version_code == 0
    assert catalog.generated_at == 0


def test_parse_catalog_rejects_wrong_identity_or_missing_stable_commits() -> None:
    with pytest.raises(ConfigError):
        parse_catalog("{")
    bad = dict(CATALOG, sourceRepo="someone/else")
    with pytest.raises(ConfigError):
        parse_catalog(json.dumps(bad))
    missing = json.loads(json.dumps(CATALOG))
    missing["stable"]["commit"] = "not-a-sha"
    with pytest.raises(ConfigError):
        parse_catalog(json.dumps(missing))
    missing = json.loads(json.dumps(CATALOG))
    del missing["stable"]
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


def test_watch_skips_published_stable_and_never_plans_historical_channels() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    assert pin.upstream.version == "0.8.0085"
    channels = load_channels(ROOT / "config" / "channels.json")
    assert len(channels) == 3
    catalog = parse_catalog(json.dumps(CATALOG))
    plan = plan_watch(catalog=catalog, channels=channels, existing=_releases())
    assert plan == []


def test_watch_plans_only_latest_stable_with_planned_metadata() -> None:
    channels = load_channels(ROOT / "config" / "channels.json")
    data = json.loads(json.dumps(CATALOG))
    data["mainVersionCode"] = 41
    data["preview"]["versionCode"] = 40
    data["preview"]["tag"] = "main-cdf8a69"
    data["stable"]["versionCode"] = 39
    catalog = parse_catalog(json.dumps(data))
    plan = plan_watch(catalog=catalog, channels=channels, existing=[])
    assert [action.channel for action in plan] == [Channel.STABLE]
    action = plan[0]
    assert action.version == "0.8.0085"
    assert action.upstream_tag == "0.8.0085"
    assert action.version_code == 39
    assert action.commit == "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"
    assert action.tag == "offline-stable-0.8.0085-2934f5b96a00"
    assert action.package == "com.droiddeck.offline"
    assert action.reason == "new stable release"


def test_watch_builds_new_stable_when_catalog_moves() -> None:
    channels = load_channels(ROOT / "config" / "channels.json")
    data = json.loads(json.dumps(CATALOG))
    data["stable"]["tag"] = "0.9.0"
    data["stable"]["version"] = "0.9.0"
    data["stable"]["versionCode"] = 23
    data["stable"]["commit"] = "a" * 40
    plan = plan_watch(
        catalog=parse_catalog(json.dumps(data)),
        channels=channels,
        existing=_releases(),
    )
    assert [action.channel for action in plan] == [Channel.STABLE]
    assert plan[0].commit == "a" * 40
    assert plan[0].version == "0.9.0"
    assert plan[0].upstream_tag == "0.9.0"
    assert plan[0].tag == "offline-stable-0.9.0-aaaaaaaaaaaa"


def test_watch_deduplicates_stable_ignoring_preview_and_tests_entries() -> None:
    channels = load_channels(ROOT / "config" / "channels.json")
    catalog = parse_catalog(json.dumps(CATALOG))
    existing = [
        {"tag": "offline-preview-20261210-cdf8a69ba8a2", "createdAt": "2026-12-10T01:00:00Z",
         "commit": "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"},
        {"tag": "offline-tests-pr12-2934f5b96a00", "createdAt": "2026-12-10T02:00:00Z",
         "commit": "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"},
    ]
    assert [action.channel for action in plan_watch(catalog=catalog, channels=channels, existing=existing)] == [
        Channel.STABLE
    ]
    existing.append({"tag": "offline-stable-0.8.0085-2934f5b96a00", "createdAt": "2026-12-15T09:00:00Z"})
    assert plan_watch(catalog=catalog, channels=channels, existing=existing) == []


def test_watch_skips_when_no_new_stable_even_if_preview_changes() -> None:
    channels = load_channels(ROOT / "config" / "channels.json")
    data = json.loads(json.dumps(CATALOG))
    data["preview"]["commit"] = "f" * 40
    data["preview"]["versionCode"] = 99
    catalog = parse_catalog(json.dumps(data))
    assert plan_watch(catalog=catalog, channels=channels, existing=_releases()) == []


def test_existing_release_parser_keeps_historical_channel_tags() -> None:
    preview = parse_existing_release({
        "tag": "offline-preview-20261217-111111111111",
        "createdAt": "2026-12-17T01:00:00Z",
    })
    assert preview.channel is Channel.PREVIEW
    assert preview.date == "20261217"
    assert preview.short_commit == "111111111111"
    tests = parse_existing_release({
        "tag": "offline-tests-pr4399-cccccccccccc",
        "createdAt": "2026-12-17T02:00:00Z",
    })
    assert tests.channel is Channel.TESTS
    assert tests.pr == 4399
    stable = parse_existing_release({
        "tag": "offline-stable-0.8.0085-2934f5b96a00",
        "createdAt": "2026-12-15T09:00:00Z",
    })
    assert stable.channel is Channel.STABLE
    assert stable.short_commit == "2934f5b96a00"
