import base64
import hashlib
import stat
import subprocess
from pathlib import Path

import pytest

from droiddeck_offline.errors import ConfigError, SigningError
from droiddeck_offline.signing import SigningSecrets, secret_env_names, sign_apk

ROOT = Path(__file__).resolve().parents[1]


def test_each_channel_has_an_isolated_secret_prefix_and_missing_fails_safe() -> None:
    names = [secret_env_names(prefix) for prefix in ("DDOFFLINE_STABLE", "DDOFFLINE_PREVIEW", "DDOFFLINE_TESTS")]
    assert len({frozenset(item.values()) for item in names}) == 3
    assert all(set(item) == {"keystore_b64", "store_password", "key_alias", "key_password"} for item in names)
    with pytest.raises(ConfigError) as excinfo:
        SigningSecrets.from_env("DDOFFLINE_PREVIEW", {})
    message = str(excinfo.value)
    assert "DDOFFLINE_PREVIEW_KEYSTORE_B64" in message
    assert "secret-value" not in message
    # No fallback to another channel's complete secret set.
    env = {
        "DDOFFLINE_STABLE_KEYSTORE_B64": base64.b64encode(b"key").decode(),
        "DDOFFLINE_STABLE_KEYSTORE_PASSWORD": "stable-password",
        "DDOFFLINE_STABLE_KEY_ALIAS": "stable",
        "DDOFFLINE_STABLE_KEY_PASSWORD": "stable-key-password",
    }
    with pytest.raises(ConfigError):
        SigningSecrets.from_env("DDOFFLINE_PREVIEW", env)


def test_signing_secrets_do_not_leak_in_repr_and_reject_bad_base64() -> None:
    payload = base64.b64encode(b"keystore-bytes").decode()
    env = {
        "DDOFFLINE_TESTS_KEYSTORE_B64": payload,
        "DDOFFLINE_TESTS_KEYSTORE_PASSWORD": "pw-one",
        "DDOFFLINE_TESTS_KEY_ALIAS": "tests",
        "DDOFFLINE_TESTS_KEY_PASSWORD": "pw-two",
    }
    secrets = SigningSecrets.from_env("DDOFFLINE_TESTS", env)
    assert "pw-one" not in repr(secrets) and "pw-two" not in repr(secrets) and payload not in repr(secrets)
    assert secrets.keystore_bytes() == b"keystore-bytes"
    env["DDOFFLINE_TESTS_KEYSTORE_B64"] = "not base64!!"
    with pytest.raises(ConfigError):
        SigningSecrets.from_env("DDOFFLINE_TESTS", env).keystore_bytes()


class FakeRunner:
    def __init__(self, signer: str) -> None:
        self.signer = signer
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, command: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        assert env is not None
        self.calls.append((command, dict(env)))
        name = Path(command[0]).name
        if name == "zipalign":
            Path(command[-1]).write_bytes(b"aligned")
            return subprocess.CompletedProcess(command, 0, "", "")
        if name == "apksigner" and command[1] == "sign":
            out = Path(command[command.index("--out") + 1])
            out.write_bytes(b"signed-apk")
            return subprocess.CompletedProcess(command, 0, "", "")
        if name == "apksigner" and command[1] == "verify":
            return subprocess.CompletedProcess(
                command, 0, f"Signer #1 certificate SHA-256 digest: {self.signer}\n", ""
            )
        return subprocess.CompletedProcess(command, 1, "", "unexpected command")


def _tools(tmp_path: Path) -> Path:
    tools = tmp_path / "build-tools" / "36.0.0"
    tools.mkdir(parents=True, exist_ok=True)
    for name in ("zipalign", "apksigner", "aapt"):
        path = tools / name
        if not path.exists():
            path.write_text("#!/bin/sh\n", encoding="utf-8")
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return tools


def _apk(tmp_path: Path) -> Path:
    import zipfile

    apk = tmp_path / "in.apk"
    with zipfile.ZipFile(apk, "w") as archive:
        archive.writestr("AndroidManifest.xml", b"manifest")
    return apk


def test_sign_apk_uses_isolated_key_and_never_puts_passwords_in_argv(tmp_path: Path) -> None:
    signer = hashlib.sha256(b"cert").hexdigest()
    payload = base64.b64encode(b"keystore-bytes").decode()
    secrets = SigningSecrets.from_env(
        "DDOFFLINE_PREVIEW",
        {
            "DDOFFLINE_PREVIEW_KEYSTORE_B64": payload,
            "DDOFFLINE_PREVIEW_KEYSTORE_PASSWORD": "store-secret",
            "DDOFFLINE_PREVIEW_KEY_ALIAS": "preview",
            "DDOFFLINE_PREVIEW_KEY_PASSWORD": "key-secret",
        },
    )
    runner = FakeRunner(signer)
    apk = _apk(tmp_path)
    out = tmp_path / "out.apk"
    base_env = {"PATH": "/usr/bin", "HOME": str(tmp_path), "GH_TOKEN": "never"}
    result = sign_apk(
        apk,
        out,
        secrets,
        _tools(tmp_path),
        expected_package="com.droiddeck.offline.preview",
        expected_signer_sha256=signer,
        env=base_env,
        runner=runner,
    )
    assert out.read_bytes() == b"signed-apk"
    assert result.signer_sha256 == signer
    assert result.apk_sha256 == hashlib.sha256(b"signed-apk").hexdigest()
    assert len(runner.calls) == 3
    for command, env in runner.calls:
        joined = " ".join(command)
        assert "store-secret" not in joined and "key-secret" not in joined
        assert "GH_TOKEN" not in env
        if Path(command[0]).name == "apksigner" and command[1] == "sign":
            assert "env:DDOFFLINE_SIGN_STORE_PASSWORD" in joined
            assert "env:DDOFFLINE_SIGN_KEY_PASSWORD" in joined
            assert env.get("DDOFFLINE_SIGN_STORE_PASSWORD") == "store-secret"
            assert env.get("DDOFFLINE_SIGN_KEY_PASSWORD") == "key-secret"
        else:
            assert "DDOFFLINE_SIGN_STORE_PASSWORD" not in env
            assert "DDOFFLINE_SIGN_KEY_PASSWORD" not in env
    assert not any(p.name == "signing.p12" for p in tmp_path.rglob("*"))


def test_sign_apk_rejects_wrong_signer_and_presigned_input(tmp_path: Path) -> None:
    secrets = SigningSecrets.from_env(
        "DDOFFLINE_STABLE",
        {
            "DDOFFLINE_STABLE_KEYSTORE_B64": base64.b64encode(b"k").decode(),
            "DDOFFLINE_STABLE_KEYSTORE_PASSWORD": "p",
            "DDOFFLINE_STABLE_KEY_ALIAS": "a",
            "DDOFFLINE_STABLE_KEY_PASSWORD": "q",
        },
    )
    runner = FakeRunner("b" * 64)
    apk = _apk(tmp_path)
    with pytest.raises(SigningError):
        sign_apk(
            apk,
            tmp_path / "out.apk",
            secrets,
            _tools(tmp_path),
            expected_package="com.droiddeck.offline",
            expected_signer_sha256="a" * 64,
            env={"PATH": "/usr/bin"},
            runner=runner,
        )
    signed = tmp_path / "signed-input.apk"
    import zipfile

    with zipfile.ZipFile(signed, "w") as archive:
        archive.writestr("META-INF/CERT.SF", b"sig")
        archive.writestr("AndroidManifest.xml", b"m")
    with pytest.raises(SigningError):
        sign_apk(
            signed,
            tmp_path / "out2.apk",
            secrets,
            _tools(tmp_path),
            expected_package="com.droiddeck.offline",
            env={"PATH": "/usr/bin"},
            runner=runner,
        )
