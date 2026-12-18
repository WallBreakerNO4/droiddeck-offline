import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHIM = ROOT / "docker" / "fake-docker.py"


def test_fake_docker_runs_build_local_style_command_without_host_socket(tmp_path: Path) -> None:
    assert "docker.sock" not in SHIM.read_text(encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable, str(SHIM), "run", "--rm", "--platform", "linux/amd64",
            "--user", "1000:1000", "-e", "CROSS=aarch64-linux-gnu",
            "-v", f"{tmp_path}:/src", "-w", "/src", "ubuntu:24.04",
            "bash", "-lc", 'printf "%s:%s" "$CROSS" "$PWD"',
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"aarch64-linux-gnu:{tmp_path}"


def test_fake_docker_handles_preflight_commands() -> None:
    info = subprocess.run([sys.executable, str(SHIM), "info", "--format", "{{.ServerVersion}}"], text=True, capture_output=True)
    assert info.returncode == 0 and info.stdout.strip() == "offline-builder"
    inspect = subprocess.run([sys.executable, str(SHIM), "image", "inspect", "--format", "{{.Id}}", "x"], text=True, capture_output=True)
    assert inspect.returncode == 0 and inspect.stdout.strip().startswith("sha256:")


def test_fake_docker_handles_inherited_and_equals_env_options(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable, str(SHIM), "run", "--rm",
            "--env", "PASSED=equals",
            "-e", "INHERITED",
            "-v", f"{tmp_path}:/src:ro", "-w", "/src", "image",
            "bash", "-c", 'printf "%s:%s:%s" "$PASSED" "$INHERITED" "$PWD"',
        ],
        text=True,
        capture_output=True,
        env={**__import__("os").environ, "INHERITED": "from-host"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"equals:from-host:{tmp_path}"


def test_builder_image_provides_a_shared_non_root_toolchain() -> None:
    dockerfile = (ROOT / "docker" / "Dockerfile.build").read_text(encoding="utf-8")
    assert "/root/.cargo" not in dockerfile
    assert "RUSTUP_HOME=/opt/rust/rustup" in dockerfile
    assert "CARGO_HOME=/opt/rust/cargo" in dockerfile
    assert "ARG RUSTUP_DIST_SERVER=https://static.rust-lang.org" in dockerfile
    assert "ARG RUSTUP_UPDATE_ROOT=https://static.rust-lang.org/rustup" in dockerfile
    assert "PATH=/opt/rust/cargo/bin" in dockerfile or "/opt/rust/cargo/bin" in dockerfile
    assert "chmod -R a+rX /opt/rust" in dockerfile or "chmod -R a+rwX /opt/rust" in dockerfile
    for package in ("gawk", "patch", "multilib", "openssl"):
        assert package in dockerfile
    assert "DEBIAN_FRONTEND=noninteractive" in dockerfile
    assert "ENV " in dockerfile
    assert "/etc/profile.d/ddoffline-toolchains.sh" in dockerfile
    assert "SYS_faccessat2" in dockerfile and "SYS_futex_waitv" in dockerfile and "SYS_pidfd_getfd" in dockerfile
    assert "VULKAN_HEADERS_VERSION=1.3.275" in dockerfile
    assert "KhronosGroup/Vulkan-Headers" in dockerfile
    assert "FROM ubuntu:24.04 AS ubuntu-clang" in dockerfile
    assert "patchelf --set-interpreter /opt/ubuntu-clang/lib64/ld-linux-x86-64.so.2" in dockerfile
    assert "/usr/include/x86_64-linux-gnu/asm /usr/include/asm" in dockerfile
    assert "/opt/android-sdk/cmake/3.22.1/bin/cmake /usr/local/bin/cmake" in dockerfile
    assert "bash -lc" in dockerfile


def test_offline_build_patch_uses_public_downloads_and_non_root_adaptation() -> None:
    patch = (ROOT / "patches" / "0006-offline-build-script.patch").read_text(encoding="utf-8")
    added = "\n".join(line[1:] for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))
    assert "gh release download" not in added
    assert "releases/download/${GAMESCOPE_TAG}/gamescope.tzst" in added
    assert "releases/download/${SYNC_BUNDLE_TAG}/${SYNC_BUNDLE_ASSET}" in added
    assert "releases/download/${SYNC_BUNDLE_TAG}" in added and "/index.json" in added
    assert 'cached "${GAMESCOPE_SHA256}"' in patch
    assert 'cached "${SYNC_BUNDLE_SHA256}"' in patch
    assert "openssl dgst -sha256 -verify" in added
    assert "DROIDDECK_OFFLINE_BUILD" in added
    offline_guards = [line for line in added.splitlines() if "DROIDDECK_OFFLINE_BUILD" in line and "!= true" in line]
    assert len(offline_guards) >= 2
    assert any("apt-get" in line for line in added.splitlines())
    assert any("chown" in line for line in added.splitlines())
