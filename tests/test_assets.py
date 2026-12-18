import hashlib
import json
from pathlib import Path

import pytest

from droiddeck_offline.assets import build_offline_manifest, stage_offline_bundle, validate_manifest
from droiddeck_offline.config import load_pin
from droiddeck_offline.errors import ConfigError, FetchError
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


def _bytes_sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _small_pin(tmp_path: Path) -> tuple[Pin, dict[str, Path], dict[str, bytes]]:
    blobs = {
        "rootfs": b"roots",
        "proton": b"proton",
        "proot": b"proot-pack",
        "directaudio": b"audio-pack",
        "steam": b"steam-zip",
    }
    paths: dict[str, Path] = {}
    for key, data in blobs.items():
        path = tmp_path / f"{key}.bin"
        path.write_bytes(data)
        paths[key] = path
    part = SteamPartPin(block="strings_all", file="strings_all.zip.abc", sha256=_bytes_sha(blobs["steam"]), size=len(blobs["steam"]))
    pin = Pin(
        upstream=UpstreamPin(
            repo="Droid-Deck/DroidDeck",
            tag="0.8.0085",
            version="0.8.0085",
            version_code=22,
            commit="2934f5b96a007afd4184a5e9f746e4599c1a9ca9",
            catalog_url="https://example.test/catalog.json",
        ),
        rootfs=ResourcePin(
            id="rootfs",
            name="runtime",
            version="ubuntu-r1-rc7",
            url="https://example.test/rootfs.tar.zst",
            sha256=_bytes_sha(blobs["rootfs"]),
            size=len(blobs["rootfs"]),
        ),
        proton=ResourcePin(
            id="proton",
            name="DroidDeck-Proton",
            version="DroidDeck-Proton-test",
            tag="DroidDeck-Proton-test",
            url="https://example.test/proton.tar.gz",
            sha256=_bytes_sha(blobs["proton"]),
            size=len(blobs["proton"]),
            file_name="DroidDeck-Proton-test-aarch64.tar.gz",
            dir="DroidDeck-Proton-test",
        ),
        packs={
            "proot": PackPin(version="p", url="https://example.test/p", sha256=_bytes_sha(blobs["proot"]), size=len(blobs["proot"])),
            "directaudio": PackPin(version="d", url="https://example.test/d", sha256=_bytes_sha(blobs["directaudio"]), size=len(blobs["directaudio"])),
        },
        steam=SteamPin(
            channel="steamdeck_publicbeta",
            manifest_name="steam_client_steamdeck_publicbeta_linuxarm64",
            version="42",
            manifest_url="https://example.test/manifest",
            manifest_sha256=_bytes_sha(b"valve-manifest"),
            cdn_urls=("https://example.test",),
            parts=(part,),
        ),
    )
    return pin, paths, blobs


def test_offline_proton_asset_avoids_agp_asset_gunzip() -> None:
    # AGP's MergedAssetWriter gunzips every *.gz asset, turning the 672 MB proton archive into a 2 GB tar.
    pin = load_pin(ROOT / "config" / "pinned.json")
    manifest = build_offline_manifest(pin, Channel.STABLE, "com.droiddeck.offline")
    assert manifest["proton"]["asset"] == "offline/proton.tar.gzip"
    patch = (ROOT / "patches" / "0001-offline-build-and-bundle.patch").read_text(encoding="utf-8")
    assert "noCompress += ['zip', 'gz', 'gzip'" in patch


def test_build_manifest_contains_all_resources_and_no_accounts_or_kde() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    manifest = build_offline_manifest(pin, Channel.STABLE, "com.droiddeck.offline")
    assert manifest["schema"] == 1
    assert manifest["package"] == "com.droiddeck.offline"
    assert manifest["channel"] == "stable"
    assert manifest["rootfs"]["asset"] == "offline/rootfs.tar.zst"
    assert manifest["rootfs"]["sha256"] == pin.rootfs.sha256
    assert manifest["proton"]["asset"] == "offline/proton.tar.gzip"
    assert manifest["proton"]["file"] == "DroidDeck-Proton-11-19.1-aarch64.tar.gz"
    assert manifest["steam"]["parts"][0]["asset"].startswith("offline/steam/")
    assert manifest["steam"]["manifest_asset"] == "offline/steam/manifest"
    assert manifest["steam"]["valve_manifest_sha256"] == pin.steam.manifest_sha256
    rendered = render_valve_manifest(pin.steam.channel, pin.steam.version, pin.steam.parts)
    assert manifest["steam"]["manifest_sha256"] == _bytes_sha(rendered.encode())
    validate_manifest(manifest)


def test_build_manifest_threads_planned_version_code_tag_and_sha() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    metadata = BuildMetadata(
        channel=Channel.PREVIEW,
        package="com.droiddeck.offline.preview",
        commit="cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648",
        tag="offline-preview-20261217-cdf8a69ba8a2",
        version="main-cdf8a69",
        version_code=23,
        upstream_tag="main-cdf8a69",
    )
    manifest = build_offline_manifest(pin, Channel.PREVIEW, "com.droiddeck.offline.preview", metadata=metadata)
    assert manifest["channel"] == "preview"
    assert manifest["package"] == "com.droiddeck.offline.preview"
    assert manifest["build"] == {
        "tag": "offline-preview-20261217-cdf8a69ba8a2",
        "version": "main-cdf8a69",
        "versionCode": 23,
        "commit": "cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648",
        "upstreamTag": "main-cdf8a69",
        "pr": 0,
    }
    assert manifest["upstream"]["tag"] == "main-cdf8a69"
    assert manifest["upstream"]["version"] == "main-cdf8a69"
    assert manifest["upstream"]["versionCode"] == 23
    assert manifest["upstream"]["commit"] == "cdf8a69ba8a23a2a8ca9627c0bf403f7c12c9648"
    assert manifest["upstream"]["release_tag"] == "offline-preview-20261217-cdf8a69ba8a2"
    validate_manifest(manifest)


def test_build_manifest_rejects_mismatched_metadata_package_or_channel() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    metadata = BuildMetadata(
        channel=Channel.PREVIEW,
        package="com.droiddeck.offline.preview",
        commit="d" * 40,
        tag="offline-preview-20261217-dddddddddddd",
        version="main-ddddddd",
        version_code=24,
        upstream_tag="main-ddddddd",
    )
    with pytest.raises(ConfigError):
        build_offline_manifest(pin, Channel.STABLE, "com.droiddeck.offline", metadata=metadata)
    bad = BuildMetadata(
        channel=Channel.STABLE,
        package="com.droiddeck.offline",
        commit="d" * 40,
        tag="offline-stable-0.9.0-dddddddddddd",
        version="0.9.0",
        version_code=24,
        upstream_tag="0.9.0",
        pr=3,
    )
    manifest = build_offline_manifest(pin, Channel.STABLE, "com.droiddeck.offline", metadata=bad)
    manifest["build"]["commit"] = "e" * 40
    with pytest.raises(ConfigError):
        validate_manifest(manifest)
    manifest = build_offline_manifest(pin, Channel.STABLE, "com.droiddeck.offline", metadata=bad)
    manifest["packs"]["proot"]["sha256"] = "0" * 64
    validate_manifest(manifest)
    del manifest["packs"]["directaudio"]
    with pytest.raises(ConfigError):
        validate_manifest(manifest)


@pytest.mark.parametrize(
    "forbidden",
    ["loginusers.vdf", "ssfn123", "desktop-kde.tar.zst", "userdata/7/remote", "config/loginusers.vdf"],
)
def test_manifest_rejects_account_and_kde_content(forbidden: str) -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    manifest = build_offline_manifest(pin, Channel.STABLE, "com.droiddeck.offline")
    manifest["steam"]["parts"][0]["file"] = forbidden
    with pytest.raises(ConfigError):
        validate_manifest(manifest)


def test_stage_offline_bundle_writes_assets_packs_and_manifest(tmp_path: Path) -> None:
    pin, paths, blobs = _small_pin(tmp_path)
    tree = tmp_path / "upstream"
    (tree / "app" / "src" / "main" / "assets").mkdir(parents=True)
    (tree / "app" / "src" / "main" / "assets" / "offline").mkdir()
    (tree / "app" / "src" / "main" / "assets" / "offline" / "stale.txt").write_text("old", encoding="utf-8")

    class Resources:
        rootfs = paths["rootfs"]
        proton = paths["proton"]
        packs = {"proot": paths["proot"], "directaudio": paths["directaudio"]}
        steam_parts = {"strings_all.zip.abc": paths["steam"]}

    staged = stage_offline_bundle(tree, pin, Resources(), Channel.PREVIEW, "com.droiddeck.offline.preview")  # type: ignore[arg-type]
    base = tree / "app" / "src" / "main" / "assets" / "offline"
    assert (base / "rootfs.tar.zst").read_bytes() == blobs["rootfs"]
    assert (base / "proton.tar.gzip").read_bytes() == blobs["proton"]
    assert (base / "steam" / "strings_all.zip.abc").read_bytes() == blobs["steam"]
    assert (base / "steam" / "manifest").is_file()
    assert not (base / "stale.txt").exists()
    assert (tree / "app" / "build" / "packs" / "proot.tar.zst").read_bytes() == blobs["proot"]
    assert (tree / "app" / "build" / "packs" / "directaudio.tar.zst").read_bytes() == blobs["directaudio"]
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    assert staged.manifest == manifest
    assert manifest["package"] == "com.droiddeck.offline.preview"
    assert manifest["channel"] == "preview"
    validate_manifest(manifest)


def test_stage_rejects_corrupt_resource_without_leaving_partial_output(tmp_path: Path) -> None:
    pin, paths, _ = _small_pin(tmp_path)
    tree = tmp_path / "upstream"
    tree.mkdir()
    paths["rootfs"].write_bytes(b"corrupt")
    staged_dir = tree / "app" / "src" / "main" / "assets" / "offline"

    class Resources:
        rootfs = paths["rootfs"]
        proton = paths["proton"]
        packs = {"proot": paths["proot"], "directaudio": paths["directaudio"]}
        steam_parts = {"strings_all.zip.abc": paths["steam"]}

    with pytest.raises(FetchError):
        stage_offline_bundle(tree, pin, Resources(), Channel.STABLE, "com.droiddeck.offline")  # type: ignore[arg-type]
    assert not staged_dir.exists()
    assert not (tree / "app" / "build" / "packs").exists()
