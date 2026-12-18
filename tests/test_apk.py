import hashlib
import json
import os
import stat
import zipfile
from pathlib import Path
from typing import Callable

import pytest

from droiddeck_offline.apk import (
    ApkReport,
    check_offline_entries,
    find_build_tools,
    inspect_apk,
    parse_aapt_badging,
    parse_apksigner_certs,
)
from droiddeck_offline.assets import build_offline_manifest
from droiddeck_offline.errors import InspectionError
from droiddeck_offline.models import (
    BuildMetadata,
    Channel,
    PackPin,
    Pin,
    ResourcePin,
    SteamPartPin,
    SteamPin,
    UpstreamPin,
)
from droiddeck_offline.steam import render_valve_manifest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "com.droiddeck.offline.preview"
SIGNER = "a" * 64
OTHER_SIGNER = "b" * 64


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sample() -> tuple[Pin, dict[str, bytes], BuildMetadata]:
    blobs = {
        "rootfs": b"ROOTFS-UNIQUE-CONTENT",
        "proton": b"PROTON-UNIQUE-CONTENT",
        "proot": b"PROOT-PACK-CONTENT",
        "directaudio": b"DIRECTAUDIO-PACK-CONTENT",
        "part1": b"STEAM-PART-ONE-CONTENT",
        "part2": b"STEAM-PART-TWO-CONTENT",
    }
    parts = (
        SteamPartPin(
            block="bins_linuxarm64_linuxarm64",
            file="bins_linuxarm64_linuxarm64.zip.bbb",
            sha256=_sha(blobs["part1"]),
            size=len(blobs["part1"]),
        ),
        SteamPartPin(
            block="strings_all",
            file="strings_all.zip.aaa",
            sha256=_sha(blobs["part2"]),
            size=len(blobs["part2"]),
        ),
    )
    pin = Pin(
        upstream=UpstreamPin(
            repo="Droid-Deck/DroidDeck",
            tag="0.8.0085",
            version="0.8.0085",
            version_code=22,
            commit="a" * 40,
            catalog_url="https://example.test/catalog.json",
        ),
        rootfs=ResourcePin(
            id="rootfs",
            name="runtime",
            version="ubuntu-r1-rc7",
            url="https://example.test/rootfs.tar.zst",
            sha256=_sha(blobs["rootfs"]),
            size=len(blobs["rootfs"]),
        ),
        proton=ResourcePin(
            id="proton",
            name="DroidDeck-Proton",
            version="DroidDeck-Proton-test",
            tag="DroidDeck-Proton-test",
            url="https://example.test/proton.tar.gz",
            sha256=_sha(blobs["proton"]),
            size=len(blobs["proton"]),
            file_name="DroidDeck-Proton-test-aarch64.tar.gz",
            dir="DroidDeck-Proton-test",
        ),
        packs={
            "proot": PackPin(version="p", url="https://example.test/p", sha256=_sha(blobs["proot"]), size=len(blobs["proot"])),
            "directaudio": PackPin(
                version="d",
                url="https://example.test/d",
                sha256=_sha(blobs["directaudio"]),
                size=len(blobs["directaudio"]),
            ),
        },
        steam=SteamPin(
            channel="steamdeck_publicbeta",
            manifest_name="steam_client_steamdeck_publicbeta_linuxarm64",
            version="42",
            manifest_url="https://example.test/manifest",
            manifest_sha256=_sha(b"valve-manifest"),
            cdn_urls=("https://example.test",),
            parts=parts,
        ),
    )
    blobs["steam_manifest"] = render_valve_manifest(pin.steam.channel, pin.steam.version, pin.steam.parts).encode("utf-8")
    metadata = BuildMetadata(
        channel=Channel.PREVIEW,
        package=PACKAGE,
        commit="d" * 40,
        tag="offline-preview-20261217-dddddddddddd",
        version="main-cdf8a69",
        version_code=23,
        upstream_tag="main-cdf8a69",
    )
    return pin, blobs, metadata


def _entries(
    pin: Pin,
    blobs: dict[str, bytes],
    metadata: BuildMetadata,
    *,
    mutate_manifest: Callable[[dict[str, object]], None] | None = None,
    omit: str | None = None,
) -> dict[str, bytes]:
    manifest = build_offline_manifest(pin, metadata.channel, metadata.package, metadata=metadata)
    if mutate_manifest is not None:
        mutate_manifest(manifest)
    entries: dict[str, bytes] = {
        "AndroidManifest.xml": b"binary-manifest",
        "assets/offline/manifest.json": (json.dumps(manifest) + "\n").encode(),
        "assets/offline/rootfs.tar.zst": blobs["rootfs"],
        "assets/offline/proton.tar.gzip": blobs["proton"],
        "assets/offline/steam/manifest": blobs["steam_manifest"],
        "assets/packs/proot.tar.zst": blobs["proot"],
        "assets/packs/directaudio.tar.zst": blobs["directaudio"],
    }
    for part, blob in zip(pin.steam.parts, (blobs["part1"], blobs["part2"]), strict=True):
        entries["assets/offline/steam/" + part.file] = blob
    if omit:
        entries.pop(omit, None)
    return entries


def _write_apk(path: Path, entries: dict[str, bytes], *, duplicates: list[str] | None = None) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
        for name in duplicates or []:
            archive.writestr(name, entries[name])


def _make_apk(
    path: Path,
    *,
    mutate_manifest: Callable[[dict[str, object]], None] | None = None,
    omit: str | None = None,
    extra: dict[str, bytes] | None = None,
    duplicates: list[str] | None = None,
) -> tuple[Pin, dict[str, bytes], BuildMetadata]:
    pin, blobs, metadata = _sample()
    entries = _entries(pin, blobs, metadata, mutate_manifest=mutate_manifest, omit=omit)
    if extra:
        entries.update(extra)
    _write_apk(path, entries, duplicates=duplicates)
    return pin, blobs, metadata


def _build_tools(tmp_path: Path, *, badging: str, certs: str, verify_rc: int = 0) -> Path:
    tools = tmp_path / "build-tools" / "36.0.0"
    tools.mkdir(parents=True, exist_ok=True)
    for name in ("aapt", "apksigner", "zipalign"):
        script = tools / name
        if name == "aapt":
            body = "#!/bin/sh\necho \"$FAKE_BADGING\"\n"
        elif name == "apksigner":
            body = (
                "#!/bin/sh\n"
                "if [ \"$1\" = verify ]; then\n"
                "  echo \"$FAKE_CERTS\"\n"
                "  exit \"$FAKE_VERIFY_RC\"\n"
                "fi\n"
                "exit 1\n"
            )
        else:
            body = "#!/bin/sh\nexit 0\n"
        script.write_text(body, encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return tools


def _env(badging: str, certs: str, verify_rc: int = 0) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "FAKE_BADGING": badging,
        "FAKE_CERTS": certs,
        "FAKE_VERIFY_RC": str(verify_rc),
    }


def _inspect(
    apk: Path,
    pin: Pin,
    metadata: BuildMetadata,
    tools: Path,
    env: dict[str, str],
    **kwargs: object,
) -> ApkReport:
    expected_package = str(kwargs.pop("expected_package", metadata.package))
    return inspect_apk(
        apk,
        expected_package=expected_package,
        expected_signer_sha256=kwargs.pop("expected_signer_sha256", SIGNER),  # type: ignore[arg-type]
        require_signed=bool(kwargs.pop("require_signed", True)),
        tools=tools,
        env=env,
        pin=pin,
        channel=metadata.channel,
        expected_version=metadata.version,
        expected_version_code=metadata.version_code,
        expected_commit=metadata.commit,
        expected_tag=metadata.tag,
        expected_upstream_tag=metadata.upstream_tag,
        expected_pr=metadata.pr,
        **kwargs,
    )


def test_check_offline_entries_accepts_complete_bundle_and_forbids_kde_or_accounts() -> None:
    pin, blobs, metadata = _sample()
    manifest = build_offline_manifest(pin, metadata.channel, metadata.package, metadata=metadata)
    entries = list(_entries(pin, blobs, metadata))
    check_offline_entries(entries, manifest, metadata.package, pin=pin, channel=metadata.channel, metadata=metadata)
    for bad in (
        "assets/offline/desktop-kde.tar.zst",
        "assets/steam/loginusers.vdf",
        "assets/offline/steam/userdata/1/config/loginusers.vdf",
        "assets/offline/steam/ssfn123",
    ):
        with pytest.raises(InspectionError):
            check_offline_entries(
                entries + [bad], manifest, metadata.package, pin=pin, channel=metadata.channel, metadata=metadata
            )
    with pytest.raises(InspectionError):
        check_offline_entries([e for e in entries if not e.endswith("rootfs.tar.zst")], manifest, metadata.package)
    with pytest.raises(InspectionError):
        check_offline_entries(entries, manifest, "com.droiddeck.offline")
    with pytest.raises(InspectionError):
        check_offline_entries(entries + ["assets/packs/proot.tar.zst"], manifest, metadata.package)
    # Upstream desktop-removal inventories are not KDE payloads.
    check_offline_entries(
        entries + ["assets/desktop-removal/kde-remove.tsv.gzip"], manifest, metadata.package,
        pin=pin, channel=metadata.channel, metadata=metadata,
    )


def test_parse_tool_outputs() -> None:
    badging = "package: name='com.droiddeck.offline.preview' versionCode='22' versionName='0.8.0085' platformBuildVersionName='14'\n"
    assert parse_aapt_badging(badging) == (PACKAGE, 22, "0.8.0085")
    certs = (
        "Signer #1 certificate DN: CN=DroidDeck Offline Preview\n"
        "Signer #1 certificate SHA-256 digest: " + "a" * 64 + "\n"
        "Signer #2 certificate SHA-256 digest: " + "b" * 64 + "\n"
    )
    assert parse_apksigner_certs(certs) == ("a" * 64, "b" * 64)
    modern = (
        "V3.0 Signer: certificate DN: CN=DroidDeck Offline Stable\n"
        "V3.0 Signer: certificate SHA-256 digest: " + "c" * 64 + "\n"
    )
    assert parse_apksigner_certs(modern) == ("c" * 64,)


def test_inspect_apk_verifies_package_assets_metadata_and_signer(tmp_path: Path) -> None:
    apk = tmp_path / "app.apk"
    pin, _, metadata = _make_apk(apk)
    tools = _build_tools(
        tmp_path,
        badging=f"package: name='{PACKAGE}' versionCode='{metadata.version_code}' versionName='{metadata.version}'\n",
        certs=f"Signer #1 certificate SHA-256 digest: {SIGNER}\n",
    )
    env = _env(
        f"package: name='{PACKAGE}' versionCode='{metadata.version_code}' versionName='{metadata.version}'",
        f"Signer #1 certificate SHA-256 digest: {SIGNER}",
    )
    report = _inspect(apk, pin, metadata, tools, env)
    assert isinstance(report, ApkReport)
    assert report.package_name == PACKAGE
    assert report.version_code == metadata.version_code
    assert report.version_name == metadata.version
    assert report.signer_sha256 == (SIGNER,)
    assert report.manifest["package"] == PACKAGE
    assert report.manifest["build"]["tag"] == metadata.tag
    assert report.manifest["build"]["commit"] == metadata.commit
    assert report.manifest["build"]["versionCode"] == metadata.version_code
    assert len(report.apk_sha256) == 64


def test_inspect_apk_rejects_forged_manifest_metadata_packages_and_channels(tmp_path: Path) -> None:
    badging = f"package: name='{PACKAGE}' versionCode='23' versionName='main-cdf8a69'"
    certs = f"Signer #1 certificate SHA-256 digest: {SIGNER}"

    def check_reject(
        name: str,
        mutate: Callable[[dict[str, object]], None] | None = None,
        *,
        pin_override: Pin | None = None,
        metadata_override: BuildMetadata | None = None,
    ) -> None:
        apk = tmp_path / f"{name}.apk"
        pin, _, metadata = _make_apk(apk, mutate_manifest=mutate)
        tools = _build_tools(tmp_path, badging=badging + "\n", certs=certs + "\n")
        with pytest.raises(InspectionError):
            _inspect(apk, pin_override or pin, metadata_override or metadata, tools, _env(badging, certs))

    def set_upstream(key: str, value: object) -> Callable[[dict[str, object]], None]:
        def mutate(manifest: dict[str, object]) -> None:
            upstream = manifest["upstream"]
            assert isinstance(upstream, dict)
            upstream[key] = value

        return mutate

    def set_build(key: str, value: object) -> Callable[[dict[str, object]], None]:
        def mutate(manifest: dict[str, object]) -> None:
            build = manifest["build"]
            assert isinstance(build, dict)
            build[key] = value

        return mutate

    check_reject("commit", set_build("commit", "e" * 40))
    check_reject("tag", set_build("tag", "offline-preview-20261217-eeeeeeeeeeee"))
    check_reject("version", set_build("version", "main-eeeeeee"))
    check_reject("version-code", set_build("versionCode", 24))
    check_reject("upstream-tag", set_upstream("tag", "main-eeeeeee"))
    check_reject("package", set_upstream("repo", "Evil/Repo"))

    def set_package(manifest: dict[str, object]) -> None:
        manifest["package"] = "com.droiddeck.offline"

    check_reject("package-name", set_package)

    def set_channel(manifest: dict[str, object]) -> None:
        manifest["channel"] = "stable"

    check_reject("channel-name", set_channel)

    def set_pack_sha(manifest: dict[str, object]) -> None:
        packs = manifest["packs"]
        assert isinstance(packs, dict)
        proot = packs["proot"]
        assert isinstance(proot, dict)
        proot["sha256"] = "0" * 64

    check_reject("pack-sha", set_pack_sha)


def test_inspect_apk_rejects_tampered_missing_duplicate_and_corrupt_resources(tmp_path: Path) -> None:
    pin, blobs, metadata = _sample()
    badging = f"package: name='{PACKAGE}' versionCode='23' versionName='main-cdf8a69'"
    certs = f"Signer #1 certificate SHA-256 digest: {SIGNER}"
    tools = _build_tools(tmp_path, badging=badging + "\n", certs=certs + "\n")
    env = _env(badging, certs)

    def expect_reject(name: str, entries: dict[str, bytes], *, duplicates: list[str] | None = None) -> None:
        apk = tmp_path / f"{name}.apk"
        _write_apk(apk, entries, duplicates=duplicates)
        with pytest.raises(InspectionError):
            _inspect(apk, pin, metadata, tools, env)

    base = _entries(pin, blobs, metadata)
    # Same-size SHA-256 mismatch for rootfs and a pack.
    tampered = dict(base)
    tampered["assets/offline/rootfs.tar.zst"] = b"ROOTFS-UNIQUE-CONTENX"
    expect_reject("rootfs-sha", tampered)
    tampered = dict(base)
    tampered["assets/packs/proot.tar.zst"] = b"PROOT-PACK-CONTENX"
    expect_reject("proot-sha", tampered)
    tampered = dict(base)
    part = pin.steam.parts[0]
    tampered["assets/offline/steam/" + part.file] = b"STEAM-PART-ONE-CONTENX"
    expect_reject("steam-part-sha", tampered)
    # Size mismatch and missing directaudio pack.
    tampered = dict(base)
    tampered["assets/offline/rootfs.tar.zst"] = b"ROOTFS-UNIQUE"
    expect_reject("rootfs-size", tampered)
    expect_reject("missing-pack", {k: v for k, v in base.items() if k != "assets/packs/directaudio.tar.zst"})
    expect_reject("missing-steam-manifest", {k: v for k, v in base.items() if k != "assets/offline/steam/manifest"})
    # Duplicate ZIP entries are rejected even when the first copy is valid.
    expect_reject("duplicate", base, duplicates=["assets/packs/proot.tar.zst"])
    # Corrupt the stored bytes in place so the ZIP CRC fails while streaming.
    corrupt = tmp_path / "corrupt.apk"
    _write_apk(corrupt, base)
    raw = corrupt.read_bytes()
    index = raw.find(blobs["rootfs"])
    assert index > 0
    corrupt.write_bytes(raw[:index] + b"X" + raw[index + 1 :])
    with pytest.raises(InspectionError):
        _inspect(corrupt, pin, metadata, tools, env)
    corrupt_other = tmp_path / "corrupt-other.apk"
    _write_apk(corrupt_other, base)
    raw = corrupt_other.read_bytes()
    index = raw.find(b"binary-manifest")
    assert index > 0
    corrupt_other.write_bytes(raw[:index] + b"X" + raw[index + 1 :])
    with pytest.raises(InspectionError):
        _inspect(corrupt_other, pin, metadata, tools, env)
    not_zip = tmp_path / "not-zip.apk"
    not_zip.write_bytes(b"not a zip")
    with pytest.raises(InspectionError):
        _inspect(not_zip, pin, metadata, tools, env)


def test_inspect_apk_rejects_wrong_signer_badging_and_missing_files(tmp_path: Path) -> None:
    apk = tmp_path / "app.apk"
    pin, _, metadata = _make_apk(apk)
    tools = _build_tools(
        tmp_path,
        badging=f"package: name='{PACKAGE}' versionCode='23' versionName='main-cdf8a69'\n",
        certs=f"Signer #1 certificate SHA-256 digest: {OTHER_SIGNER}\n",
    )
    env = _env(f"package: name='{PACKAGE}' versionCode='23' versionName='main-cdf8a69'", f"Signer #1 certificate SHA-256 digest: {OTHER_SIGNER}")
    with pytest.raises(InspectionError):
        _inspect(apk, pin, metadata, tools, env)
    wrong_version_tools = _build_tools(
        tmp_path / "wrong-version",
        badging=f"package: name='{PACKAGE}' versionCode='22' versionName='0.8.0085'\n",
        certs=f"Signer #1 certificate SHA-256 digest: {SIGNER}\n",
    )
    with pytest.raises(InspectionError):
        _inspect(
            apk,
            pin,
            metadata,
            wrong_version_tools,
            _env(f"package: name='{PACKAGE}' versionCode='22' versionName='0.8.0085'", f"Signer #1 certificate SHA-256 digest: {SIGNER}"),
        )
    good_tools = _build_tools(
        tmp_path / "good",
        badging=f"package: name='{PACKAGE}' versionCode='23' versionName='main-cdf8a69'\n",
        certs=f"Signer #1 certificate SHA-256 digest: {SIGNER}\n",
    )
    with pytest.raises(InspectionError):
        _inspect(
            apk,
            pin,
            metadata,
            good_tools,
            _env(f"package: name='{PACKAGE}' versionCode='23' versionName='main-cdf8a69'", f"Signer #1 certificate SHA-256 digest: {SIGNER}"),
            expected_package="com.droiddeck.offline",
        )
    bad = tmp_path / "bad.apk"
    pin2, _, metadata2 = _make_apk(bad, omit="assets/offline/rootfs.tar.zst")
    with pytest.raises(InspectionError):
        _inspect(bad, pin2, metadata2, good_tools, env)
    missing = tmp_path / "missing.apk"
    with pytest.raises(InspectionError):
        _inspect(missing, pin, metadata, good_tools, env)


def test_find_build_tools_uses_newest_complete_version(tmp_path: Path) -> None:
    for version, complete in (("35.0.0", True), ("36.0.0", True), ("37.0.0", False)):
        d = tmp_path / "build-tools" / version
        d.mkdir(parents=True)
        for name in ("aapt", "apksigner", "zipalign"):
            if complete or name != "zipalign":
                (d / name).write_text("x", encoding="utf-8")
    found = find_build_tools(tmp_path)
    assert found == tmp_path / "build-tools" / "36.0.0"
    with pytest.raises(InspectionError):
        find_build_tools(tmp_path / "nope")
