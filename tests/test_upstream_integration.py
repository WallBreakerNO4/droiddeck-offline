import hashlib
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from droiddeck_offline.config import load_pin
from droiddeck_offline.models import SteamPartPin
from droiddeck_offline.source import apply_patches, export_upstream
from droiddeck_offline.steam import render_valve_manifest

ROOT = Path(__file__).resolve().parents[1]
PATCHES = ROOT / "patches"


@pytest.mark.integration
def test_pinned_upstream_exports_and_accepts_patch_series(tmp_path: Path) -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    local = os.environ.get("DDOFFLINE_UPSTREAM_LOCAL")
    repo_url = f"file://{local}" if local else None
    work = tmp_path / "source"
    exported = export_upstream(pin.upstream.repo, pin.upstream.commit, work, tmp_path / "cache", repo_url=repo_url, with_submodules=False)
    assert exported.commit == pin.upstream.commit
    applied = apply_patches(work, PATCHES)
    assert applied == sorted(p.name for p in PATCHES.glob("*.patch"))
    offline = work / "app/src/main/java/com/droiddeck/launcher/offline/OfflineBundle.kt"
    assert "prepareSteamAssets" in offline.read_text(encoding="utf-8")
    build_gradle = (work / "app/build.gradle").read_text(encoding="utf-8")
    assert "applicationId offlineApplicationId" in build_gradle
    assert "DROIDDECK_OFFLINE_BUILD" in build_gradle
    installer = (work / "app/src/main/java/com/droiddeck/launcher/runtime/LinuxRuntimeInstaller.java").read_text(encoding="utf-8")
    assert "copyRootfs" in installer and "offline://" in installer
    updates = (work / "app/src/main/java/com/droiddeck/launcher/update/AppUpdates.kt").read_text(encoding="utf-8")
    assert "if (BuildConfig.OFFLINE_BUILD || catalog == null) return false" in updates
    assert "Catalog(null, null, emptyList(), checkedAt)" in updates
    script = work / "tools/linuxfs/overlay/usr/local/bin/droiddeck-steam-install"
    assert os.access(script, os.X_OK)
    assert "DD_OFFLINE_STEAM_DIR" in script.read_text(encoding="utf-8")
    build_script = (work / "tools/build_local.sh").read_text(encoding="utf-8")
    assert "APK (unsigned offline build)" in build_script
    assert "app-${build_variant}-unsigned.apk" in build_script


@pytest.mark.integration
def test_upstream_steam_install_unit_tests_pass_with_patch(tmp_path: Path) -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    local = os.environ.get("DDOFFLINE_UPSTREAM_LOCAL")
    repo_url = f"file://{local}" if local else None
    work = tmp_path / "source"
    export_upstream(pin.upstream.repo, pin.upstream.commit, work, tmp_path / "cache", repo_url=repo_url, with_submodules=False)
    apply_patches(work, PATCHES)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        ["python3", "-m", "unittest", "tools.tests.test_steam_install"],
        cwd=work,
        env=env,
        text=True,
        capture_output=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]


def _offline_steam_env(tmp_path: Path, *, channel: str = "steamdeck_publicbeta") -> tuple[dict[str, str], Path, Path]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    data = tmp_path / "data"
    staged = tmp_path / "offline-steam"
    staged.mkdir(parents=True, exist_ok=True)
    payload = tmp_path / "client.zip"
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("steamrtarm64/steam", "#!/bin/sh\n")
        archive.writestr("linuxarm64/steamclient.so", "lib")
    data_bytes = payload.read_bytes()
    digest = hashlib.sha256(data_bytes).hexdigest()
    filename = "client_linuxarm64_linuxarm64.zip.abc"
    (staged / filename).write_bytes(data_bytes)
    part = SteamPartPin(block="client_linuxarm64_linuxarm64", file=filename, sha256=digest, size=len(data_bytes))
    manifest_name = f"steam_client_{channel}_linuxarm64"
    (staged / manifest_name).write_text(render_valve_manifest(channel, "777", [part]), encoding="utf-8")
    (staged / "channel").write_text(channel, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cursor = bin_dir / "curl"
    cursor.write_text("#!/bin/sh\necho curl-called > \"$TEST_CURL_LOG\"\nexit 99\n", encoding="utf-8")
    cursor.chmod(0o755)
    env = dict(
        os.environ,
        HOME=str(home),
        XDG_DATA_HOME=str(data),
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        DD_OFFLINE_STEAM_DIR=str(staged),
        TEST_CURL_LOG=str(tmp_path / "curl.log"),
        DD_STEAM_PARALLEL="2",
    )
    return env, home, staged


@pytest.mark.integration
def test_patched_steam_install_uses_offline_packages_without_network_and_recovers(tmp_path: Path) -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    local = os.environ.get("DDOFFLINE_UPSTREAM_LOCAL")
    repo_url = f"file://{local}" if local else None
    work = tmp_path / "source"
    export_upstream(pin.upstream.repo, pin.upstream.commit, work, tmp_path / "cache", repo_url=repo_url, with_submodules=False)
    apply_patches(work, PATCHES)
    script = work / "tools/linuxfs/overlay/usr/local/bin/droiddeck-steam-install"
    env, home, staged = _offline_steam_env(tmp_path)
    steam = tmp_path / "data" / "Steam"

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(script)], env=env, text=True, capture_output=True, timeout=120)

    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert (steam / "steamrtarm64/steam").is_file()
    assert (steam / "package/droiddeck-installed").read_text().strip() == "777"
    assert (steam / "package/beta").read_text().strip() == "steamdeck_publicbeta"
    assert not Path(env["TEST_CURL_LOG"]).exists()
    channel = subprocess.run(["bash", str(script), "--channel"], env=env, text=True, capture_output=True)
    assert channel.stdout.strip() == "steamdeck_publicbeta"

    # Existing install marker short-circuits without copying packages again.
    shutil.rmtree(staged)
    second = run()
    assert second.returncode == 0, second.stdout + second.stderr

    # Corrupt package fails safely without writing the install stamp, then repairs.
    shutil.rmtree(steam)
    env2, home2, staged2 = _offline_steam_env(tmp_path / "repair")
    package = next(staged2.glob("*.zip.*"))
    good = package.read_bytes()
    package.write_bytes(b"corrupt")
    bad = subprocess.run(["bash", str(script)], env=env2, text=True, capture_output=True, timeout=120)
    assert bad.returncode != 0
    assert not (tmp_path / "repair" / "data" / "Steam" / "package" / "droiddeck-installed").exists()
    package.write_bytes(good)
    fixed = subprocess.run(["bash", str(script)], env=env2, text=True, capture_output=True, timeout=120)
    assert fixed.returncode == 0, fixed.stdout + fixed.stderr
    assert (tmp_path / "repair" / "data" / "Steam" / "package" / "droiddeck-installed").is_file()
