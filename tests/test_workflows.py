import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def test_schedule_follows_stable_and_preview_while_manual_dispatch_requires_explicit_publish() -> None:
    workflow = _text("offline-release.yml")
    assert 'cron: "0 */6 * * *"' in workflow
    assert "workflow_dispatch:" in workflow
    assert re.search(
        r"mode:\n\s+description:.*\n\s+type: choice\n\s+options:\n\s+- verify-only\n\s+- publish\n\s+default: verify-only",
        workflow,
    )
    assert re.search(r"stable:\n\s+description:.*\n\s+type: boolean\n\s+default: true", workflow)
    assert re.search(r"pr:\n\s+description:.*\n\s+required: false", workflow)
    assert "args+=(--stable)" in workflow
    assert "--pr" in workflow
    watch = workflow.split("\n  watch:\n", 1)[1].split("\n  publish:\n", 1)[0]
    assert "EVENT_NAME: ${{ github.event_name }}" in watch
    assert 'if [ "${EVENT_NAME:-}" = "schedule" ]; then' in watch
    assert "args+=(--verified-file config/verification-state.json)" in watch
    assert 'elif [ "${MODE_INPUT:-verify-only}" = "verify-only" ] && [ -z "${PR_INPUT:-}" ]; then' in watch
    assert "args+=(--releases-file" in watch
    report = workflow.split("- name: Report verify-only result", 1)[1]
    assert "if: github.event_name == 'schedule' || github.event.inputs.mode != 'publish'" in report.split("run:", 1)[0]
    assert "verify-only: skipped publishing" in report.split("- name: Publish to the current repository", 1)[0]
    publish = workflow.split("- name: Publish to the current repository", 1)[1]
    header = publish.split("run:", 1)[0]
    assert "if: github.event_name == 'workflow_dispatch' && github.event.inputs.mode == 'publish'" in header
    record = workflow.split("- name: Record scheduled verification success", 1)[1]
    record_header = record.split("run:", 1)[0]
    assert "if: github.event_name == 'schedule'" in record_header
    assert "GH_TOKEN: ${{ github.token }}" in record_header
    record_body = record.split("- name: Remove plaintext build outputs from the runner", 1)[0]
    assert "record-verified" in record_body and "--file config/verification-state.json" in record_body
    assert "commit -m" in record_body and "push origin" in record_body
    assert "gh auth git-credential" in record_body
    assert (
        workflow.index("- name: Report verify-only result")
        < workflow.index("- name: Publish to the current repository")
        < workflow.index("- name: Record scheduled verification success")
    )


def test_workflows_avoid_artifact_caches_and_untrusted_pr_target() -> None:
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


def test_release_uses_current_repo_builtin_token_and_minimum_permissions() -> None:
    text = _text("offline-release.yml")
    assert "permissions: {}" in text
    watch = text.split("\n  watch:\n", 1)[1].split("\n  publish:\n", 1)[0]
    publish = text.split("\n  publish:\n", 1)[1]
    assert "contents: read" in watch
    assert "contents: write" in publish
    assert "GITHUB_REPOSITORY: ${{ github.repository }}" in watch
    assert "GH_TOKEN: ${{ github.token }}" in watch
    assert "GITHUB_REPOSITORY: ${{ github.repository }}" in publish
    assert "GH_TOKEN: ${{ github.token }}" in publish
    for removed in (
        "DDOFFLINE_RELEASE_REPO",
        "DDOFFLINE_RELEASE_CONFIRM",
        "DDOFFLINE_RELEASE_TOKEN",
        "DROIDDECK_OFFLINE_RELEASE",
        "DROIDDECK_OFFLINE_SOURCE_TOKEN",
    ):
        assert removed not in text


def test_release_build_is_secretless_and_builds_local_builder_image() -> None:
    text = _text("offline-release.yml")
    image = text.split("- name: Build the disposable builder image", 1)[1]
    image = image.split("- name: Build inside disposable container without secrets", 1)[0]
    assert "docker build --file docker/Dockerfile.build" in image
    assert "secrets." not in image and "github.token" not in image
    build = text.split("- name: Build inside disposable container without secrets", 1)[1]
    build = build.split("- name: Sign APK with the channel's isolated key", 1)[0]
    assert "secrets." not in build and "github.token" not in build
    assert "run_isolated_build.sh" in build
    assert "DDOFFLINE_BUILDER_IMAGE: ddoffline-builder:" in build
    assert "vars.DDOFFLINE_BUILDER_IMAGE" not in text
    assert "vars.DDOFFLINE_BUILD_COMMAND" not in text


def test_release_reclaims_disk_without_removing_apk_inspection_tools() -> None:
    text = _text("offline-release.yml")
    cleanup = text.split("- name: Free runner disk space while retaining APK inspection tools", 1)[1]
    cleanup = cleanup.split("- name: Build the disposable builder image", 1)[0]
    assert "cp -a /usr/local/lib/android/sdk/build-tools" in cleanup
    assert "sudo mv \"$RUNNER_TEMP/android-build-tools\" /usr/local/lib/android/sdk/build-tools" in cleanup
    assert "/usr/share/dotnet" in cleanup
    assert "/usr/lib/jvm" not in cleanup
    cache = text.split("- name: Remove Docker build cache before fetching build inputs", 1)[1]
    cache = cache.split("- name: Build inside disposable container without secrets", 1)[0]
    assert "docker builder prune -af" in cache
    remove = text.split("- name: Remove the builder image after APK validation", 1)[1]
    remove = remove.split("- name: Sign APK with the channel's isolated key", 1)[0]
    assert "docker image rm ddoffline-builder:" in remove


def test_signing_is_optional_only_when_all_keys_are_absent() -> None:
    text = _text("offline-release.yml")
    select = text.split("- name: Select signed or unsigned prerelease mode", 1)[1]
    select = select.split("- name: Build the disposable builder image", 1)[0]
    assert "count=0" in select and "count=$((count + 1))" in select
    assert "refusing to fall back to unsigned" in select
    assert "GH_TOKEN" not in select and "GITHUB_TOKEN" not in select
    sign = text.split("- name: Sign APK with the channel's isolated key", 1)[1]
    sign = sign.split("- name: Publish to the current repository", 1)[0]
    assert "if: github.ref_name == github.event.repository.default_branch && steps.signing.outputs.mode == 'signed'" in sign
    assert "secrets.DDOFFLINE_SIGNING_KEYSTORE_B64" in sign
    for prefix in ("DDOFFLINE_STABLE", "DDOFFLINE_PREVIEW", "DDOFFLINE_TESTS"):
        assert prefix in sign
    assert "GH_TOKEN" not in sign and "GITHUB_TOKEN" not in sign
    publish = text.split("- name: Publish to the current repository", 1)[1]
    assert '--apk "$apk" --allow-unsigned' in publish
    assert '--apk "$apk" --signer-sha256 "$signer"' in publish
    assert "rm -rf \"$RUNNER_TEMP/work\"" in text


def test_release_publish_job_serializes_matrix_channels_to_prevent_first_release_signer_races() -> None:
    text = _text("offline-release.yml")
    publish = text.split("\n  publish:\n", 1)[1]
    header = publish.split("steps:", 1)[0]
    assert "concurrency:" in header
    assert "group: offline-publish" in header
    assert "cancel-in-progress: false" in header


def test_release_workflow_passes_planned_metadata_to_build_sign_and_publish() -> None:
    text = _text("offline-release.yml")
    build = text.split("- name: Build inside disposable container without secrets", 1)[1]
    build = build.split("- name: Sign APK with the channel's isolated key", 1)[0]
    assert "UPSTREAM_TAG: ${{ matrix.upstream_tag }}" in build
    assert "--upstream-tag" in build
    sign = text.split("- name: Sign APK with the channel's isolated key", 1)[1]
    sign = sign.split("- name: Publish to the current repository", 1)[0]
    for env in (
        "COMMIT: ${{ matrix.commit }}",
        "VERSION: ${{ matrix.version }}",
        "VERSION_CODE: ${{ matrix.version_code }}",
        "UPSTREAM_TAG: ${{ matrix.upstream_tag }}",
    ):
        assert env in sign
    for arg in ("--commit", "--tag", "--version", "--version-code", "--upstream-tag"):
        assert arg in sign
    publish = text.split("- name: Publish to the current repository", 1)[1]
    assert "UPSTREAM_TAG: ${{ matrix.upstream_tag }}" in publish
    assert "--upstream-tag" in publish and "--version-code" in publish
    script = (ROOT / "scripts" / "run_isolated_build.sh").read_text(encoding="utf-8")
    assert "--upstream-tag" in script


def test_release_workflow_pins_trusted_default_branch_and_does_not_run_upstream_in_sign_steps() -> None:
    text = _text("offline-release.yml")
    watch = text.split("\n  watch:\n", 1)[1].split("\n  publish:\n", 1)[0]
    publish = text.split("\n  publish:\n", 1)[1]
    assert "if: github.ref_name == github.event.repository.default_branch" in watch
    assert "if: github.ref_name == github.event.repository.default_branch && needs.watch.outputs.count != '0'" in publish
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

    raw = json.loads((ROOT / "config" / "channels.json").read_text(encoding="utf-8"))
    assert "source_repo" not in raw
    channels = raw["channels"]
    assert channels["stable"]["environment"] == "offline-stable"
    assert channels["preview"]["environment"] == "offline-preview"
    assert channels["tests"]["environment"] == "offline-tests"
    assert channels["tests"]["manual_approval"] is True


def test_ci_workflow_runs_patch_and_installer_integration_tests() -> None:
    text = _text("ci.yml")
    assert "pytest -q -m integration" in text
    assert "2934f5b96a007afd4184a5e9f746e4599c1a9ca9" in text
    assert "DDOFFLINE_UPSTREAM_LOCAL" in text
