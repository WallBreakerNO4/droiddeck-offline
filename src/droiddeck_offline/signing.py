"""Isolated APK signing. Only Android build tools run here, never upstream build code."""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .apk import parse_apksigner_certs
from .builder import sanitize_env
from .errors import ConfigError, SigningError

Runner = Callable[..., subprocess.CompletedProcess[str]]

_STORE_ENV = "DDOFFLINE_SIGN_STORE_PASSWORD"
_KEY_ENV = "DDOFFLINE_SIGN_KEY_PASSWORD"


def secret_env_names(prefix: str) -> dict[str, str]:
    return {
        "keystore_b64": f"{prefix}_KEYSTORE_B64",
        "store_password": f"{prefix}_KEYSTORE_PASSWORD",
        "key_alias": f"{prefix}_KEY_ALIAS",
        "key_password": f"{prefix}_KEY_PASSWORD",
    }


@dataclass(frozen=True)
class SigningSecrets:
    prefix: str
    keystore_b64: str = field(repr=False)
    store_password: str = field(repr=False)
    key_alias: str
    key_password: str = field(repr=False)

    @classmethod
    def from_env(cls, prefix: str, environ: dict[str, str] | os._Environ[str] | None = None) -> "SigningSecrets":
        names = secret_env_names(prefix)
        source = os.environ if environ is None else environ
        missing = [name for name in names.values() if not source.get(name)]
        if missing:
            raise ConfigError("missing isolated signing configuration: " + ", ".join(missing))
        return cls(
            prefix=prefix,
            keystore_b64=source[names["keystore_b64"]],
            store_password=source[names["store_password"]],
            key_alias=source[names["key_alias"]],
            key_password=source[names["key_password"]],
        )

    def keystore_bytes(self) -> bytes:
        try:
            data = base64.b64decode(self.keystore_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ConfigError(f"{self.prefix}: keystore is not valid base64") from exc
        if not data:
            raise ConfigError(f"{self.prefix}: keystore is empty")
        return data


@dataclass(frozen=True)
class SigningResult:
    apk: Path
    signer_sha256: str
    apk_sha256: str
    size: int


def _run(command: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, text=True, capture_output=True, env=env)


def _has_old_signature(apk: Path) -> bool:
    try:
        with zipfile.ZipFile(apk) as archive:
            for name in archive.namelist():
                upper = name.upper()
                if upper.startswith("META-INF/") and upper.endswith((".SF", ".RSA", ".DSA", ".EC")):
                    return True
    except zipfile.BadZipFile:
        return False
    return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sign_apk(
    apk_in: Path,
    apk_out: Path,
    secrets: SigningSecrets,
    build_tools: Path,
    *,
    expected_package: str,
    expected_signer_sha256: str | None = None,
    env: dict[str, str] | None = None,
    runner: Runner = _run,
) -> SigningResult:
    del expected_package  # package identity is verified by inspect_apk before and after signing
    if not apk_in.is_file():
        raise SigningError(f"input APK not found: {apk_in}")
    if _has_old_signature(apk_in):
        raise SigningError("input APK is already signed; the build must produce an unsigned APK")
    keystore_bytes = secrets.keystore_bytes()
    apk_out.parent.mkdir(parents=True, exist_ok=True)
    if apk_out.exists():
        apk_out.unlink()
    clean_env = sanitize_env(env if env is not None else os.environ)
    with tempfile.TemporaryDirectory(prefix="ddoffline-sign-") as temp:
        work = Path(temp)
        keystore = work / "signing.p12"
        aligned = work / "aligned.apk"
        fd = os.open(keystore, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(keystore_bytes)
        except Exception:
            keystore.unlink(missing_ok=True)
            raise
        try:
            zip_result = runner(
                [str(build_tools / "zipalign"), "-p", "-f", "4", str(apk_in), str(aligned)],
                env=clean_env,
            )
            if zip_result.returncode != 0:
                raise SigningError(f"zipalign failed: {(zip_result.stderr or zip_result.stdout).strip()[:400]}")
            sign_env = dict(clean_env)
            sign_env[_STORE_ENV] = secrets.store_password
            sign_env[_KEY_ENV] = secrets.key_password
            sign_result = runner(
                [
                    str(build_tools / "apksigner"),
                    "sign",
                    "--ks",
                    str(keystore),
                    "--ks-type",
                    "PKCS12",
                    "--ks-pass",
                    f"env:{_STORE_ENV}",
                    "--ks-key-alias",
                    secrets.key_alias,
                    "--key-pass",
                    f"env:{_KEY_ENV}",
                    "--v1-signing-enabled",
                    "true",
                    "--v2-signing-enabled",
                    "true",
                    "--v3-signing-enabled",
                    "true",
                    "--v4-signing-enabled",
                    "false",
                    "--out",
                    str(apk_out),
                    str(aligned),
                ],
                env=sign_env,
            )
            if sign_result.returncode != 0:
                raise SigningError(f"apksigner sign failed: {(sign_result.stderr or sign_result.stdout).strip()[:400]}")
        finally:
            keystore.unlink(missing_ok=True)
            aligned.unlink(missing_ok=True)
            Path(str(apk_out) + ".idsig").unlink(missing_ok=True)
    verify_env = dict(clean_env)
    verify = runner(
        [
            str(build_tools / "apksigner"),
            "verify",
            "--min-sdk-version",
            "26",
            "--print-certs",
            str(apk_out),
        ],
        env=verify_env,
    )
    if verify.returncode != 0:
        apk_out.unlink(missing_ok=True)
        raise SigningError(f"apksigner verify failed: {(verify.stderr or verify.stdout).strip()[:400]}")
    signers = parse_apksigner_certs(verify.stdout + "\n" + verify.stderr)
    if len(signers) != 1:
        apk_out.unlink(missing_ok=True)
        raise SigningError(f"expected exactly one APK signer, got {signers}")
    signer = signers[0]
    if expected_signer_sha256 is not None and signer != expected_signer_sha256.lower():
        apk_out.unlink(missing_ok=True)
        raise SigningError(f"signer {signer} does not match expected {expected_signer_sha256.lower()}")
    return SigningResult(apk=apk_out, signer_sha256=signer, apk_sha256=_sha256_file(apk_out), size=apk_out.stat().st_size)
