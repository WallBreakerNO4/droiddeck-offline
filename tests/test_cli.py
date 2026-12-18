import json
from pathlib import Path
from typing import Any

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


def test_watch_requires_current_repo_and_builtin_token(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    rc = cli.main(["watch", "--stable", "--now", "2026-12-17T12:00:00Z"])
    assert rc == 2
    message = capsys.readouterr().err
    assert "GITHUB_REPOSITORY" in message and "GH_TOKEN" in message
    assert "DROIDDECK_OFFLINE_RELEASE" not in message


def test_watch_stable_uses_pin_without_catalog_and_deduplicates_current_release(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    releases_path = tmp_path / "releases.json"
    releases_path.write_text("[]", encoding="utf-8")
    assert cli.main([
        "watch", "--stable", "--releases-file", str(releases_path), "--now", "2026-12-18T12:00:00Z",
    ]) == 0
    actions = json.loads(capsys.readouterr().out)
    assert len(actions) == 1
    action = actions[0]
    assert action["channel"] == "stable"
    assert action["commit"] == "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"
    assert action["tag"] == "offline-stable-0.8.0085-2934f5b96a00"
    assert action["version"] == "0.8.0085" and action["version_code"] == 22
    releases_path.write_text(json.dumps([{"tagName": action["tag"]}]), encoding="utf-8")
    assert cli.main(["watch", "--stable", "--releases-file", str(releases_path)]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_record_verified_and_scheduled_watch_deduplicates_against_state(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    state_path = tmp_path / "verification-state.json"
    stable_commit = "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"
    preview_commit = "c" * 40
    for channel, tag, commit in (
        ("stable", "offline-stable-0.8.0085-2934f5b96a00", stable_commit),
        ("preview", "offline-preview-20261217-cccccccccccc", preview_commit),
    ):
        assert cli.main([
            "record-verified", "--file", str(state_path), "--channel", channel,
            "--tag", tag, "--commit", commit, "--verified-at", "2026-12-17T12:00:00Z",
        ]) == 0
        assert json.loads(capsys.readouterr().out)["changed"] is True
    assert cli.main([
        "record-verified", "--file", str(state_path), "--channel", "stable",
        "--tag", "offline-stable-0.8.0085-2934f5b96a00", "--commit", stable_commit,
        "--verified-at", "2026-12-17T12:00:00Z",
    ]) == 0
    assert json.loads(capsys.readouterr().out)["changed"] is False
    catalog = {
        "schema": 1,
        "sourceRepo": "Droid-Deck/DroidDeck",
        "ciRepo": "Droid-Deck/DroidDeck-CI",
        "generatedAt": 1,
        "stable": {
            "tag": "0.8.0085", "version": "0.8.0085", "versionCode": 22,
            "commit": stable_commit, "pr": 0, "title": "DroidDeck 0.8.0085",
        },
        "preview": {
            "tag": "main-ccccccc", "version": None, "versionCode": 22,
            "commit": preview_commit, "pr": 0, "title": "preview",
        },
        "previews": [], "recentPreviews": [], "tests": [],
    }
    catalog_path = tmp_path / "catalog.json"
    releases_path = tmp_path / "releases.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    releases_path.write_text("[]", encoding="utf-8")
    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(releases_path),
        "--verified-file", str(state_path), "--now", "2026-12-17T18:00:00Z",
    ]) == 0
    assert json.loads(capsys.readouterr().out) == []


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
    for name in ("GITHUB_REPOSITORY", "GH_TOKEN", "GITHUB_TOKEN", "DDOFFLINE_PREVIEW_KEYSTORE_B64",
                 "DDOFFLINE_PREVIEW_KEYSTORE_PASSWORD", "DDOFFLINE_PREVIEW_KEY_ALIAS",
                 "DDOFFLINE_PREVIEW_KEY_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    calls: list[object] = []
    monkeypatch.setattr(cli, "_gh_api", lambda token: (lambda path: {}))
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


def test_publish_requires_explicit_signed_or_unsigned_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"apk")
    base = [
        "publish", "--channel", "stable", "--apk", str(apk),
        "--tag", "offline-stable-0.8.0085-2934f5b96a00", "--commit", "2934f5b96a007afd4184a5e9f746e4599c1a9ca9",
        "--out-dir", str(tmp_path / "out"),
    ]
    assert cli.main(base) == 2
    assert "signed publishing requires --signer-sha256" in capsys.readouterr().err
    assert cli.main([*base, "--signer-sha256", "a" * 64, "--allow-unsigned"]) == 2
    assert "mutually exclusive" in capsys.readouterr().err


def test_publish_unsigned_validates_contents_and_marks_prerelease_metadata(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from droiddeck_offline.apk import ApkReport
    from droiddeck_offline.release import ReleaseTarget

    apk = tmp_path / "app-release-unsigned.apk"
    apk.write_bytes(b"validated unsigned apk")
    report = ApkReport(
        package_name="com.droiddeck.offline",
        version_code=22,
        version_name="0.8.0085",
        signer_sha256=(),
        manifest={},
        manifest_sha256="1" * 64,
        apk_sha256="2" * 64,
        apk_size=apk.stat().st_size,
    )
    inspected: dict[str, Any] = {}

    def fake_inspect(*args: object, **kwargs: object) -> ApkReport:
        inspected.update(kwargs)
        return report

    published: dict[str, Any] = {}
    monkeypatch.setattr(cli, "inspect_apk", fake_inspect)
    monkeypatch.setattr(cli, "_target", lambda: ReleaseTarget(repo="WallBreakerNO4/droiddeck-offline", token="token"))
    monkeypatch.setattr(cli, "_gh_api", lambda token: (lambda path: {}))
    monkeypatch.setattr(cli, "publish_release", lambda target, **kwargs: published.update(kwargs))
    monkeypatch.setattr(cli, "prune_releases", lambda *args, **kwargs: [])
    out_dir = tmp_path / "publish"
    assert cli.main([
        "publish", "--channel", "stable", "--apk", str(apk), "--allow-unsigned",
        "--tag", "offline-stable-0.8.0085-2934f5b96a00", "--commit", "2934f5b96a007afd4184a5e9f746e4599c1a9ca9",
        "--version", "0.8.0085", "--version-code", "22", "--upstream-tag", "0.8.0085",
        "--out-dir", str(out_dir),
    ]) == 0
    assert inspected["require_signed"] is False
    assert inspected["expected_signer_sha256"] is None
    assert published["unsigned"] is True and published["signer_sha256"] is None
    assert "[unsigned prerelease]" in published["title"]
    notes = (out_dir / "notes.md").read_text(encoding="utf-8")
    assert "NOT AN INSTALLABLE PRODUCTION RELEASE" in notes
    meta = json.loads((out_dir / "release-meta.json").read_text(encoding="utf-8"))
    assert meta["signed"] is False and meta["signer_sha256"] is None
    assert json.loads(capsys.readouterr().out)["signed"] is False
