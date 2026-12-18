import json
from pathlib import Path

import pytest

from droiddeck_offline import cli

ROOT = Path(__file__).resolve().parents[1]


def test_verify_config_and_refuse_cache_inside_repo(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["verify-config"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["stable_package"] == "com.droiddeck.offline"
    rc = cli.main(["fetch", "--cache-dir", str(ROOT / ".cache-test")])
    assert rc == 2
    assert "outside the source repository" in capsys.readouterr().err


def test_watch_dry_run_from_local_inputs(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    catalog = {
        "schema": 1,
        "sourceRepo": "Droid-Deck/DroidDeck",
        "ciRepo": "Droid-Deck/DroidDeck-CI",
        "generatedAt": 1,
        "stable": {
            "tag": "0.8.0085", "version": "0.8.0085", "versionCode": 22,
            "commit": "2934f5b96a007afd4184a5e9f746e4599c1a9ca9", "pr": 0, "title": "DroidDeck 0.8.0085",
        },
        "preview": {
            "tag": "main-deadbeef", "version": None, "versionCode": 22,
            "commit": "d" * 40, "pr": 0, "title": "preview",
        },
        "previews": [], "recentPreviews": [], "tests": [],
    }
    releases = [
        {"tagName": "offline-stable-0.8.0085-2934f5b96a00", "createdAt": "2026-12-15T00:00:00Z"},
        {"tagName": "offline-preview-20261217-111111111111", "createdAt": "2026-12-17T01:00:00Z"},
    ]
    catalog_path = tmp_path / "catalog.json"
    releases_path = tmp_path / "releases.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    releases_path.write_text(json.dumps(releases), encoding="utf-8")
    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(releases_path),
        "--now", "2026-12-17T12:00:00Z",
    ]) == 0
    actions = json.loads(capsys.readouterr().out)
    assert actions == []


def test_watch_safety_error_without_release_config(capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["watch", "--now", "2026-12-17T12:00:00Z"])
    assert rc == 2
    assert "DROIDDECK_OFFLINE_RELEASE" in capsys.readouterr().err


def test_watch_local_manual_pr_plans_only_tests_with_planned_metadata(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    catalog = {
        "schema": 1,
        "sourceRepo": "Droid-Deck/DroidDeck",
        "ciRepo": "Droid-Deck/DroidDeck-CI",
        "generatedAt": 1,
        "mainVersionCode": 41,
        "stable": {
            "tag": "0.8.0085", "version": "0.8.0085", "versionCode": 22,
            "commit": "2934f5b96a007afd4184a5e9f746e4599c1a9ca9", "pr": 0, "title": "DroidDeck 0.8.0085",
        },
        "preview": {
            "tag": "main-deadbeef", "version": None, "versionCode": 23,
            "commit": "d" * 40, "pr": 0, "title": "preview",
        },
        "previews": [], "recentPreviews": [], "tests": [],
    }
    catalog_path = tmp_path / "catalog.json"
    releases_path = tmp_path / "releases.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    releases_path.write_text("[]", encoding="utf-8")
    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(releases_path),
        "--now", "2026-12-17T12:00:00Z", "--pr", "4399", "--pr-commit", "c" * 40,
    ]) == 0
    actions = json.loads(capsys.readouterr().out)
    assert [action["channel"] for action in actions] == ["tests"]
    action = actions[0]
    assert action["version"] == "pr-4399"
    assert action["upstream_tag"] == "pr-4399"
    assert action["upstream_version"] == "pr-4399"
    assert action["version_code"] == 41
    assert action["commit"] == "c" * 40
    assert action["tag"] == "offline-tests-pr4399-cccccccccccc"


def test_sign_and_publish_inspect_before_loading_secrets_or_publishing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad.apk"
    bad.write_bytes(b"not an apk")
    for name in ("DROIDDECK_OFFLINE_RELEASE_REPO", "DROIDDECK_OFFLINE_RELEASE_CONFIRM",
                 "DROIDDECK_OFFLINE_RELEASE_TOKEN", "DDOFFLINE_PREVIEW_KEYSTORE_B64",
                 "DDOFFLINE_PREVIEW_KEYSTORE_PASSWORD", "DDOFFLINE_PREVIEW_KEY_ALIAS",
                 "DDOFFLINE_PREVIEW_KEY_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    calls: list[object] = []
    monkeypatch.setattr(cli, "verify_private_repo", lambda repo, api: {"private": True})
    monkeypatch.setattr(cli, "_gh_api", lambda token: (lambda path: {"private": True, "visibility": "private"}))
    monkeypatch.setattr(cli, "_gh_run", lambda token: (lambda command, env: calls.append(command)))
    rc = cli.main([
        "sign", "--channel", "preview", "--apk-in", str(bad), "--apk-out", str(tmp_path / "out.apk"),
        "--expected-signer-sha256", "a" * 64,
    ])
    assert rc == 1
    err = capsys.readouterr().err
    assert "missing isolated signing configuration" not in err
    assert "not a valid APK/ZIP" in err
    rc = cli.main([
        "publish", "--channel", "preview", "--apk", str(bad), "--tag", "offline-preview-20261217-dddddddddddd",
        "--commit", "d" * 40, "--version", "main-cdf8a69", "--version-code", "23",
        "--upstream-tag", "main-cdf8a69", "--signer-sha256", "a" * 64, "--out-dir", str(tmp_path / "publish"),
    ])
    assert rc == 1
    assert "not a valid APK/ZIP" in capsys.readouterr().err
    assert calls == []
