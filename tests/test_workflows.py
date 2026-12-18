import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def test_watch_runs_every_six_hours_and_supports_manual_pr() -> None:
    workflow = _text("offline-release.yml")
    assert 'cron: "0 */6 * * *"' in workflow
    assert "workflow_dispatch:" in workflow
    assert re.search(r"pr:\n\s+description:.*\n\s+required: false", workflow)
    assert "--pr" in workflow


def test_source_repo_never_uploads_artifacts_caches_or_runs_untrusted_pr_target() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        text = path.read_text(encoding="utf-8")
        assert "pull_request_target" not in text, path.name
        for forbidden in ("upload-artifact", "download-artifact", "actions/cache", "cache/save", "cache/restore", "gh release"):
            assert forbidden not in text, f"{path.name} contains {forbidden}"


def test_all_python_workflows_use_uv_locked_commands() -> None:
    for name in ("ci.yml", "offline-release.yml"):
        text = _text(name)
        assert "uv sync --locked" in text
        assert "uv run --locked" in text
        assert "pip install" not in text
        assert "enable-cache: false" in text


def test_release_uses_isolated_environment_and_keeps_build_step_secretless() -> None:
    text = _text("offline-release.yml")
    assert "environment: ${{ matrix.environment }}" in text
    assert "permissions:\n  contents: read" in text
    build = text.split("- name: Build inside disposable container without secrets", 1)[1]
    build = build.split("- name: Sign APK with the channel's isolated key", 1)[0]
    assert "secrets." not in build
    assert "run_isolated_build.sh" in build
    sign = text.split("- name: Sign APK with the channel's isolated key", 1)[1]
    sign = sign.split("- name: Publish to the confirmed private target repository", 1)[0]
    assert "secrets.DDOFFLINE_SIGNING_KEYSTORE_B64" in sign
    for prefix in ("DDOFFLINE_STABLE", "DDOFFLINE_PREVIEW", "DDOFFLINE_TESTS"):
        assert prefix in sign
    publish = text.split("- name: Publish to the confirmed private target repository", 1)[1]
    assert "ddoffline" in publish and "publish --channel" in publish
    assert "DROIDDECK_OFFLINE_RELEASE_CONFIRM" in publish
    assert "rm -rf \"$RUNNER_TEMP/work\"" in text


def test_release_publish_job_serializes_matrix_channels_to_prevent_first_release_signer_races() -> None:
    text = _text("offline-release.yml")
    publish = text.split("\n  publish:\n", 1)[1]
    assert "concurrency:" in publish.split("steps:", 1)[0]
    header = publish.split("steps:", 1)[0]
    assert "group: offline-publish" in header
    assert "cancel-in-progress: false" in header


def test_release_workflow_passes_planned_metadata_to_build_sign_and_publish() -> None:
    text = _text("offline-release.yml")
    build = text.split("- name: Build inside disposable container without secrets", 1)[1]
    build = build.split("- name: Sign APK with the channel's isolated key", 1)[0]
    assert "UPSTREAM_TAG: ${{ matrix.upstream_tag }}" in build
    assert "--upstream-tag" in build
    sign = text.split("- name: Sign APK with the channel's isolated key", 1)[1]
    sign = sign.split("- name: Publish to the confirmed private target repository", 1)[0]
    for env in ("COMMIT: ${{ matrix.commit }}", "VERSION: ${{ matrix.version }}", "VERSION_CODE: ${{ matrix.version_code }}", "UPSTREAM_TAG: ${{ matrix.upstream_tag }}"):
        assert env in sign
    for arg in ("--commit", "--tag", "--version", "--version-code", "--upstream-tag"):
        assert arg in sign
    publish = text.split("- name: Publish to the confirmed private target repository", 1)[1]
    assert "UPSTREAM_TAG: ${{ matrix.upstream_tag }}" in publish
    assert "--upstream-tag" in publish and "--version-code" in publish
    script = (ROOT / "scripts" / "run_isolated_build.sh").read_text(encoding="utf-8")
    assert "--upstream-tag" in script


def test_release_workflow_pins_trusted_default_branch_and_does_not_run_upstream_in_sign_steps() -> None:
    text = _text("offline-release.yml")
    assert "if: github.ref_name == github.event.repository.default_branch" in text
    sign = text.split("- name: Sign APK with the channel's isolated key", 1)[1]
    sign = sign.split("- name: Remove plaintext build outputs", 1)[0]
    assert "git fetch" not in sign and "gh release" not in sign
    assert "gradlew" not in sign and "build_local" not in sign
    assert "uv run --locked ddoffline" in sign


def test_isolated_build_script_refuses_missing_builder_image_without_leaking_secrets(tmp_path: Path) -> None:
    script = ROOT / "scripts" / "run_isolated_build.sh"
    text = script.read_text(encoding="utf-8")
    assert "DDOFFLINE_BUILDER_IMAGE" in text
    assert "GH_TOKEN" not in text and "KEYSTORE" not in text and "PASSWORD" not in text
    assert "--network bridge" in text
    result = subprocess.run(
        [
            "bash", str(script), "--channel", "tests", "--package", "com.droiddeck.offline.tests",
            "--commit", "d" * 40, "--tag", "offline-tests-pr1-dddddddddddd",
            "--work-dir", str(tmp_path / "w"), "--cache-dir", str(tmp_path / "c"), "--out-dir", str(tmp_path / "o"),
        ],
        env={"PATH": "/usr/bin:/bin", "DDOFFLINE_BUILDER_IMAGE": ""},
        text=True,
        capture_output=True,
    )
    assert result.returncode == 2
    assert "DDOFFLINE_BUILDER_IMAGE is not configured" in result.stderr


def test_channels_environment_names_match_workflow_settings() -> None:
    import json

    channels = json.loads((ROOT / "config" / "channels.json").read_text(encoding="utf-8"))["channels"]
    assert channels["stable"]["environment"] == "offline-stable"
    assert channels["preview"]["environment"] == "offline-preview"
    assert channels["tests"]["environment"] == "offline-tests"
    assert channels["tests"]["manual_approval"] is True
    for cfg in channels.values():
        assert f'"{cfg["environment"]}"' in json.dumps(channels)


def test_ci_workflow_runs_patch_and_installer_integration_tests() -> None:
    text = _text("ci.yml")
    assert "pytest -q -m integration" in text
    assert "2934f5b96a007afd4184a5e9f746e4599c1a9ca9" in text
    assert "DDOFFLINE_UPSTREAM_LOCAL" in text
