"""Valve Steam client manifest parsing and deterministic reconstruction."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import _safe_file
from .errors import ConfigError
from .models import SteamPartPin


@dataclass(frozen=True)
class ValveBlock:
    name: str
    attrs: dict[str, str]


@dataclass(frozen=True)
class ValveManifest:
    version: str
    blocks: dict[str, ValveBlock]


def _parse_strict(text: str) -> tuple[str, dict[str, ValveBlock]]:
    lines = text.splitlines()
    version = ""
    blocks: dict[str, ValveBlock] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        indent = len(line) - len(line.lstrip("\t"))
        stripped = line.strip()
        if indent == 0:
            # Top-level platform header, metadata header or a bare brace.
            i += 1
            continue
        if indent == 1:
            m = re.match(r'^\t"version"\s+"([^"]+)"$', line)
            if m:
                version = m.group(1)
                i += 1
                continue
            m = re.match(r'^\t"([^"]+)"\s*$', line)
            if m:
                name = m.group(1)
                i += 1
                if i >= len(lines) or lines[i].strip() != "{":
                    raise ConfigError(f"Steam manifest block {name!r} has no body")
                i += 1
                attrs: dict[str, str] = {}
                while i < len(lines) and lines[i].strip() != "}":
                    am = re.match(r'^\t\t"([^"]+)"\s+"([^"]*)"\s*$', lines[i])
                    if not am:
                        raise ConfigError(f"invalid line in Steam manifest block {name!r}: {lines[i]!r}")
                    attrs[am.group(1)] = am.group(2)
                    i += 1
                if i >= len(lines):
                    raise ConfigError(f"unterminated Steam manifest block {name!r}")
                blocks[name] = ValveBlock(name=name, attrs=attrs)
                i += 1
                continue
            if stripped in {"{", "}"} or re.match(r'^\t"[^"]+"\s+"[^"]*"\s*$', line):
                i += 1
                continue
        if indent == 2 and re.match(r'^\t\t"[^"]+"\s+"[^"]*"\s*$', line):
            # Key/value pairs of top-level signed metadata blocks.
            i += 1
            continue
        raise ConfigError(f"unexpected Steam manifest line: {line!r}")
    if not version:
        raise ConfigError("Steam manifest has no version")
    return version, blocks


def parse_valve_manifest(text: str) -> ValveManifest:
    version, blocks = _parse_strict(text)
    if not blocks:
        raise ConfigError("Steam manifest has no blocks")
    return ValveManifest(version=version, blocks=blocks)


def select_linuxarm64_parts(manifest: ValveManifest) -> list[SteamPartPin]:
    parts: list[SteamPartPin] = []
    for name, block in manifest.blocks.items():
        if not (name.endswith("_all") or name.endswith("_linuxarm64_linuxarm64")):
            continue
        file_name = _safe_file(block.attrs.get("file", ""), f"Steam block {name}")
        sha = block.attrs.get("sha2", "")
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ConfigError(f"Steam block {name!r} has an invalid sha2")
        size_text = block.attrs.get("size", "")
        if not size_text.isdigit() or int(size_text) <= 0:
            raise ConfigError(f"Steam block {name!r} has an invalid size")
        parts.append(SteamPartPin(block=name, file=file_name, sha256=sha, size=int(size_text)))
    if not parts:
        raise ConfigError("Steam manifest has no arm64 client blocks")
    parts.sort(key=lambda part: part.block)
    return parts


def render_valve_manifest(channel: str, version: str, parts: tuple[SteamPartPin, ...] | list[SteamPartPin]) -> str:
    """Render the minimal manifest accepted by the upstream droiddeck-steam-install parser."""
    del channel  # the manifest body itself is platform-keyed, not channel-keyed
    lines = ['"linuxarm64"', "{", f'\t"version"\t\t"{version}"']
    for part in sorted(parts, key=lambda p: p.block):
        lines += [
            f'\t"{part.block}"',
            "\t{",
            f'\t\t"file"\t\t"{part.file}"',
            f'\t\t"size"\t\t"{part.size}"',
            f'\t\t"sha2"\t\t"{part.sha256}"',
            "\t}",
        ]
    lines.append("}")
    return "\n".join(lines) + "\n"
