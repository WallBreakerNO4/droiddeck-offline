import os
import stat
from pathlib import Path

import pytest

from droiddeck_offline.builder import BuildRequest, build_apk, build_env, sanitize_env
from droiddeck_offline.errors import BuildError

REQUEST = BuildRequest(
    channel="stable",
    package="com.droiddeck.offline",
    commit="2934f5b96a007afd4184a5e9f746e4599c1a9ca9",
    tag="offline-stable-0.8.0085-2934f5b96a00",
    version="0.8.0085",
    version_code=22,
)


def test_build_request_uses_independent_package_per_channel() -> None:
    preview = BuildRequest(
        channel="preview",
        package="com.droiddeck.offline.preview",
        commit="c" * 40,
        tag="offline-preview-20261217-cccccccccccc",
    )
    tests = BuildRequest(
        channel="tests",
        package="com.droiddeck.offline.tests",
        commit="d" * 40,
        tag="offline-tests-pr12-dddddddddddd",
        pr=12,
    )
    assert len({REQUEST.package, preview.package, tests.package}) == 3


def test_sanitize_env_strips_all_credentials_before_upstream_code_runs() -> None:
    raw = {
        "PATH": "/usr/bin",
        "HOME": "/home/user",
        "JAVA_HOME": "/opt/java",
        "ANDROID_HOME": "/opt/android",
        "GH_TOKEN": "secret",
        "GITHUB_TOKEN": "secret",
        "DDOFFLINE_STABLE_KEYSTORE_B64": "secret",
        "DDOFFLINE_STABLE_KEYSTORE_PASSWORD": "secret",
        "RELEASE_KEYSTORE_PASSWORD": "secret",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "MY_API_KEY": "secret",
        "SSH_AUTH_SOCK": "/tmp/agent.sock",
        "DROIDDECK_OFFLINE_BUILD": "true",
    }
    clean = sanitize_env(raw)
    assert clean["PATH"] == "/usr/bin"
    assert clean["JAVA_HOME"] == "/opt/java"
    assert "GH_TOKEN" not in clean and "GITHUB_TOKEN" not in clean
    assert not any("KEYSTORE" in key or "PASSWORD" in key or "SECRET" in key or "API_KEY" in key for key in clean)
    assert "SSH_AUTH_SOCK" not in clean


def test_build_env_sets_offline_channel_package_and_commit() -> None:
    env = build_env(REQUEST, base={"PATH": "/usr/bin", "GH_TOKEN": "secret"})
    assert env["DROIDDECK_OFFLINE_BUILD"] == "true"
    assert env["DROIDDECK_OFFLINE_CHANNEL"] == "stable"
    assert env["DROIDDECK_OFFLINE_APPLICATION_ID"] == "com.droiddeck.offline"
    assert env["DROIDDECK_SOURCE_COMMIT"] == REQUEST.commit
    assert env["DROIDDECK_SOURCE_COMMIT"] == "2934f5b96a007afd4184a5e9f746e4599c1a9ca9"
    assert env["DROIDDECK_VERSION_NAME"] == "0.8.0085"
    assert env["DROIDDECK_VERSION_CODE"] == "22"
    assert env["DROIDDECK_BUILD_TAG"] == REQUEST.tag
    assert env["DROIDDECK_UPSTREAM_TAG"] == "0.8.0085"
    assert env["DROIDDECK_BUILD_LABEL"].startswith("offline stable")
    assert "GH_TOKEN" not in env


def test_build_env_threads_planned_preview_version_code_tag_and_sha() -> None:
    request = BuildRequest(
        channel="preview",
        package="com.droiddeck.offline.preview",
        commit="cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648",
        tag="offline-preview-20261217-cdf8a69ba8a2",
        version="main-cdf8a69",
        version_code=23,
        upstream_tag="main-cdf8a69",
    )
    env = build_env(request)
    assert env["DROIDDECK_VERSION_NAME"] == "main-cdf8a69"
    assert env["DROIDDECK_VERSION_CODE"] == "23"
    assert env["DROIDDECK_BUILD_TAG"] == "offline-preview-20261217-cdf8a69ba8a2"
    assert env["DROIDDECK_UPSTREAM_TAG"] == "main-cdf8a69"
    assert env["DROIDDECK_SOURCE_COMMIT"] == "cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648"


def test_build_env_rejects_missing_or_invalid_planned_metadata() -> None:
    with pytest.raises(BuildError):
        build_env(
            BuildRequest(
                channel="stable",
                package="com.droiddeck.offline",
                commit="d" * 40,
                tag="offline-stable-0.9.0-dddddddddddd",
                version=None,
                version_code=23,
            ),
            base={},
        )
    with pytest.raises(BuildError):
        build_env(
            BuildRequest(
                channel="stable",
                package="com.droiddeck.offline",
                commit="d" * 40,
                tag="offline-stable-0.9.0-dddddddddddd",
                version="0.9.0",
                version_code=0,
            ),
            base={},
        )
    with pytest.raises(BuildError):
        build_env(
            BuildRequest(
                channel="stable",
                package="com.droiddeck.offline",
                commit="not-a-sha",
                tag="offline-stable-0.9.0-dddddddddddd",
                version="0.9.0",
                version_code=23,
            ),
            base={},
        )


def test_build_apk_runs_upstream_command_in_sanitized_env_and_finds_apk(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    out = tree / "app" / "build" / "outputs" / "apk" / "release"
    script = tree / "fake_build.sh"
    script.write_text(
        "#!/bin/sh\nset -eu\nmkdir -p app/build/outputs/apk/release\n"
        "printf 'pkg=%s channel=%s token=%s\\n' \"$DROIDDECK_OFFLINE_APPLICATION_ID\" \"$DROIDDECK_OFFLINE_CHANNEL\" \"${GH_TOKEN:-none}\" > .seen\n"
        "printf 'apk' > app/build/outputs/apk/release/app-release-unsigned.apk\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    env = build_env(REQUEST, base={"PATH": os.environ["PATH"], "GH_TOKEN": "should-not-leak"})
    result = build_apk(tree, ["sh", "fake_build.sh"], env=env, log_path=tmp_path / "build.log")
    assert result.apk == out / "app-release-unsigned.apk"
    assert result.apk.read_bytes() == b"apk"
    assert (tree / ".seen").read_text(encoding="utf-8").strip() == "pkg=com.droiddeck.offline channel=stable token=none"
    assert (tmp_path / "build.log").is_file()


def test_build_failure_is_reported_with_log_tail(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    script = tree / "fail.sh"
    script.write_text("#!/bin/sh\necho 'compile exploded' >&2\nexit 7\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    with pytest.raises(BuildError) as excinfo:
        build_apk(tree, ["sh", "fail.sh"], env={"PATH": os.environ["PATH"]}, log_path=tmp_path / "build.log")
    assert "compile exploded" in str(excinfo.value)
    assert "exit 7" in str(excinfo.value) or "7" in str(excinfo.value)
