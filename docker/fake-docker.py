#!/usr/bin/env python3
"""Minimal docker shim used inside the builder image.

The builder image already contains the cross toolchains, so upstream build_local.sh's
`docker run` compilation steps can execute natively in the disposable container without
mounting a host Docker socket.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    if not argv:
        return 1
    if argv[0] == "info":
        print("offline-builder")
        return 0
    if argv[0] == "image" and len(argv) >= 2 and argv[1] == "inspect":
        if "--format" in argv:
            print("sha256:offline-builder")
        return 0
    if argv[0] == "build":
        return 0
    if argv[0] != "run":
        print(f"fake-docker: unsupported command {argv[0]}", file=sys.stderr)
        return 1
    args = argv[1:]
    env = dict(os.environ)
    cwd: str | None = None
    mounts: list[tuple[str, str]] = []
    value_options = {
        "--platform", "--user", "-u", "--name", "--pull", "--cap-add", "--cap-drop",
        "--security-opt", "--add-host", "--label", "--entrypoint", "--shm-size", "--ulimit",
        "--memory", "--cpus", "--pid", "--ipc", "--network", "--mount", "--hostname",
    }
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if arg in {"--rm", "--privileged", "-it", "-ti", "--init"} or arg.startswith(("--rm=", "--privileged=")):
            i += 1
        elif arg in value_options:
            i += 2
        elif arg.startswith(("--platform=", "--user=", "--pull=", "--network=")):
            i += 1
        elif arg in {"-e", "--env"}:
            item = args[i + 1]
            if "=" in item:
                key, _, value = item.partition("=")
                env[key] = value
            elif item in os.environ:
                env[item] = os.environ[item]
            i += 2
        elif arg.startswith(("--env=", "-e=")):
            item = arg.split("=", 1)[1]
            if "=" in item:
                key, _, value = item.partition("=")
                env[key] = value
            elif item in os.environ:
                env[item] = os.environ[item]
            i += 1
        elif arg in {"-v", "--volume"}:
            parts = args[i + 1].split(":")
            if len(parts) >= 2:
                mounts.append((parts[0], parts[1]))
            i += 2
        elif arg.startswith("--volume="):
            parts = arg.split("=", 1)[1].split(":")
            if len(parts) >= 2:
                mounts.append((parts[0], parts[1]))
            i += 1
        elif arg in {"-w", "--workdir"}:
            cwd = args[i + 1]
            i += 2
        elif arg.startswith(("--workdir=", "-w=")):
            cwd = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith("-"):
            i += 1
        else:
            break
    if i >= len(args):
        print("fake-docker: missing image", file=sys.stderr)
        return 1
    image = args[i]
    command = args[i + 1 :]
    del image
    resolved_cwd = os.getcwd()
    if cwd:
        if cwd == "/src":
            for host, container in mounts:
                if container == "/src":
                    resolved_cwd = host
                    break
        elif Path(cwd).exists():
            resolved_cwd = cwd
    if not command:
        print("fake-docker: missing command", file=sys.stderr)
        return 1
    os.chdir(resolved_cwd)
    os.execvpe(command[0], command, env)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
