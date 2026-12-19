import json
from pathlib import Path
from typing import Any

import pytest

from droiddeck_offline import cli

ROOT = Path(__file__).resolve().parents[1]
PINNED_COMMIT = "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"
_UNSET = object()


def _catalog(*, preview: Any = _UNSET, include_preview: bool = True, **stable: Any) -> dict[str, Any]:
    stable_entry: dict[str, Any] = {
        "tag": "0.8.0085",
        "version": "0.8.0085",
        "versionCode": 22,
        "commit": PINNED_COMMIT,
        "pr": 0,
        "title": "DroidDeck 0.8.0085",
    }
    stable_entry.update(stable)
    data: dict[str, Any] = {
        "schema": 1,
        "sourceRepo": "Droid-Deck/DroidDeck",
        "ciRepo": "Droid-Deck/DroidDeck-CI",
        "generatedAt": 1,
        "mainVersionCode": 22,
        "stable": stable_entry,
        "previews": [],
        "recentPreviews": [],
        "tests": [],
    }
    if include_preview:
        data["preview"] = {
            "tag": "main-deadbeef",
            "version": None,
            "versionCode": 22,
            "commit": "d" * 40,
            "pr": 0,
            "title": "preview",
        } if preview is _UNSET else preview
    return data


def test_verify_config_and_refuse_cache_inside_repo(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["verify-config"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["stable_package"] == "com.droiddeck.offline"
    rc = cli.main(["fetch", "--cache-dir", str(ROOT / ".cache-test")])
    assert rc == 2
    assert "outside the source repository" in capsys.readouterr().err


def test_watch_dry_run_from_local_inputs(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    catalog = _catalog(preview={"commit": "not-a-sha", "versionCode": -1})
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
    ]) == 0
    actions = json.loads(capsys.readouterr().out)
    assert actions == []


def test_watch_requires_current_repo_and_builtin_token(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(json.dumps(_catalog()), encoding="utf-8")
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    rc = cli.main(["watch", "--catalog-file", str(catalog_path)])
    assert rc == 2
    message = capsys.readouterr().err
    assert "GITHUB_REPOSITORY" in message and "GH_TOKEN" in message
    assert "DROIDDECK_OFFLINE_RELEASE" not in message


def test_watch_tracks_latest_stable_from_catalog_and_skips_published(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    catalog_path = tmp_path / "catalog.json"
    releases_path = tmp_path / "releases.json"
    releases_path.write_text("[]", encoding="utf-8")
    catalog_path.write_text(
        json.dumps(_catalog(
            preview={"commit": "not-a-sha", "tag": "", "versionCode": -1},
            tag="0.9.0", version="0.9.0", versionCode=23, commit="a" * 40, title="DroidDeck 0.9.0",
        )),
        encoding="utf-8",
    )
    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(releases_path),
    ]) == 0
    actions = json.loads(capsys.readouterr().out)
    assert len(actions) == 1
    action = actions[0]
    assert action["channel"] == "stable"
    assert action["commit"] == "a" * 40 != PINNED_COMMIT
    assert action["tag"] == "offline-stable-0.9.0-aaaaaaaaaaaa"
    assert action["version"] == "0.9.0" and action["version_code"] == 23
    assert action["upstream_tag"] == "0.9.0" and action["upstream_version"] == "0.9.0"
    assert action["package"] == "com.droiddeck.offline"
    assert action["environment"] == "offline-stable"
    assert action["manual_approval"] is False
    assert "pr" not in action

    releases_path.write_text(json.dumps([{"tagName": action["tag"]}]), encoding="utf-8")
    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(releases_path),
    ]) == 0
    assert json.loads(capsys.readouterr().out) == []

    catalog_path.write_text(
        json.dumps(_catalog(
            preview={"commit": "f" * 40, "versionCode": 99, "tag": "main-new"},
            tag="0.9.1", version="0.9.1", versionCode=24, commit="b" * 40, title="DroidDeck 0.9.1",
        )),
        encoding="utf-8",
    )
    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(releases_path),
    ]) == 0
    updated = json.loads(capsys.readouterr().out)
    assert [item["channel"] for item in updated] == ["stable"]
    assert updated[0]["commit"] == "b" * 40
    assert updated[0]["tag"] == "offline-stable-0.9.1-bbbbbbbbbbbb"
    assert updated[0]["version_code"] == 24


@pytest.mark.parametrize(
    "preview, include_preview",
    [
        (None, False),
        (None, True),
        ("broken", True),
        ([], True),
        ({"commit": None}, True),
        ({"tag": "x", "commit": "c" * 40, "versionCode": "bad"}, True),
    ],
)
def test_watch_ignores_missing_or_corrupt_preview(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    preview: object,
    include_preview: bool,
) -> None:
    catalog_path = tmp_path / "catalog.json"
    releases_path = tmp_path / "releases.json"
    catalog_path.write_text(json.dumps(_catalog(preview=preview, include_preview=include_preview)), encoding="utf-8")
    releases_path.write_text("[]", encoding="utf-8")
    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(releases_path),
    ]) == 0
    actions = json.loads(capsys.readouterr().out)
    assert [action["channel"] for action in actions] == ["stable"]
    assert actions[0]["commit"] == PINNED_COMMIT


def test_manual_publish_and_verify_only_paths_use_latest_stable_and_deduplicate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog_path = tmp_path / "catalog.json"
    releases_path = tmp_path / "releases.json"
    empty_releases_path = tmp_path / "empty.json"
    catalog_path.write_text(
        json.dumps(_catalog(tag="0.9.0", version="0.9.0", versionCode=23, commit="a" * 40)),
        encoding="utf-8",
    )
    releases = [
        {"tagName": "offline-stable-0.8.0085-2934f5b96a00", "createdAt": "2026-12-15T00:00:00Z"},
        {"tagName": "offline-preview-20261217-111111111111", "createdAt": "2026-12-17T00:00:00Z"},
    ]
    releases_path.write_text(json.dumps(releases), encoding="utf-8")
    empty_releases_path.write_text("[]", encoding="utf-8")
    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(releases_path),
    ]) == 0
    assert [action["channel"] for action in json.loads(capsys.readouterr().out)] == ["stable"]

    releases.append({"tagName": "offline-stable-0.9.0-aaaaaaaaaaaa"})
    releases_path.write_text(json.dumps(releases), encoding="utf-8")
    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(releases_path),
    ]) == 0
    assert json.loads(capsys.readouterr().out) == []

    assert cli.main([
        "watch", "--catalog-file", str(catalog_path), "--releases-file", str(empty_releases_path),
    ]) == 0
    verify_actions = json.loads(capsys.readouterr().out)
    assert [action["channel"] for action in verify_actions] == ["stable"]
    assert verify_actions[0]["tag"] == "offline-stable-0.9.0-aaaaaaaaaaaa"


def test_watch_and_channel_commands_reject_preview_tests_and_pr_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for option in (
        ["--pr", "4399"],
        ["--pr-commit", "c" * 40],
        ["--now", "2026-12-17T12:00:00Z"],
        ["--stable"],
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(["watch", *option])
        assert exc.value.code == 2
        capsys.readouterr()

    with pytest.raises(SystemExit):
        cli.main([
            "record-verified", "--file", str(tmp_path / "state.json"), "--channel", "stable",
            "--tag", "offline-stable-0.8.0085-2934f5b96a00", "--commit", PINNED_COMMIT,
        ])

    required = {
        "build": ["--work-dir", str(tmp_path / "work")],
        "stage": ["--source-tree", str(tmp_path)],
        "inspect": ["--apk", str(tmp_path / "app.apk")],
        "sign": ["--apk-in", str(tmp_path / "app.apk"), "--apk-out", str(tmp_path / "out.apk")],
        "publish": [
            "--apk", str(tmp_path / "app.apk"), "--tag", "offline-stable-0.8.0085-2934f5b96a00",
            "--commit", PINNED_COMMIT, "--out-dir", str(tmp_path / "publish"),
        ],
    }
    for command, extra in required.items():
        for channel in ("preview", "tests"):
            with pytest.raises(SystemExit) as exc:
                cli.main([command, "--channel", channel, *extra])
            assert exc.value.code == 2
            assert "invalid choice" in capsys.readouterr().err
        with pytest.raises(SystemExit) as exc:
            cli.main([command, "--pr", "12", *extra])
        assert exc.value.code == 2
        capsys.readouterr()

    for command in ("watch", "build", "stage", "inspect", "sign", "publish"):
        with pytest.raises(SystemExit) as exc:
            cli.main([command, "--help"])
        assert exc.value.code == 0
        help_text = capsys.readouterr().out.lower()
        assert "preview" not in help_text
        assert "tests" not in help_text
        assert "--pr" not in help_text
        assert "pinned" not in help_text


def test_sign_and_publish_inspect_before_loading_secrets_or_publishing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad.apk"
    bad.write_bytes(b"not an apk")
    for name in ("GITHUB_REPOSITORY", "GH_TOKEN", "GITHUB_TOKEN", "DDOFFLINE_STABLE_KEYSTORE_B64",
                 "DDOFFLINE_STABLE_KEYSTORE_PASSWORD", "DDOFFLINE_STABLE_KEY_ALIAS",
                 "DDOFFLINE_STABLE_KEY_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    calls: list[object] = []
    monkeypatch.setattr(cli, "_gh_api", lambda token: (lambda path: {}))
    monkeypatch.setattr(cli, "_gh_run", lambda token: (lambda command, env: calls.append(command)))
    rc = cli.main([
        "sign", "--channel", "stable", "--apk-in", str(bad), "--apk-out", str(tmp_path / "out.apk"),
        "--expected-signer-sha256", "a" * 64,
    ])
    assert rc == 1
    err = capsys.readouterr().err
    assert "missing isolated signing configuration" not in err
    assert "not a valid APK/ZIP" in err
    rc = cli.main([
        "publish", "--channel", "stable", "--apk", str(bad), "--tag", "offline-stable-0.8.0085-dddddddddddd",
        "--commit", "d" * 40, "--version", "0.8.0085", "--version-code", "23",
        "--upstream-tag", "0.8.0085", "--signer-sha256", "a" * 64, "--out-dir", str(tmp_path / "publish"),
    ])
    assert rc == 1
    assert "not a valid APK/ZIP" in capsys.readouterr().err
    assert calls == []


def test_publish_requires_explicit_signed_or_unsigned_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    apk = tmp_path / "app.apk"
    apk.write_bytes(b"apk")
    base = [
        "publish", "--channel", "stable", "--apk", str(apk),
        "--tag", "offline-stable-0.8.0085-2934f5b96a00", "--commit", PINNED_COMMIT,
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
        "--tag", "offline-stable-0.8.0085-2934f5b96a00", "--commit", PINNED_COMMIT,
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
