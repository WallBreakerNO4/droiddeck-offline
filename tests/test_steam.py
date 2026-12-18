from pathlib import Path

import pytest

from droiddeck_offline.config import load_pin
from droiddeck_offline.errors import ConfigError
from droiddeck_offline.steam import (
    parse_valve_manifest,
    render_valve_manifest,
    select_linuxarm64_parts,
)

ROOT = Path(__file__).resolve().parents[1]

SAMPLE = '''"linuxarm64"
{
\t"version"\t\t"42"
\t"strings_all"
\t{
\t\t"file"\t\t"strings_all.zip.aaa"
\t\t"size"\t\t"10"
\t\t"sha2"\t\t"%s"
\t}
\t"bins_linuxarm64_linuxarm64"
\t{
\t\t"file"\t\t"bins_linuxarm64_linuxarm64.zip.bbb"
\t\t"size"\t\t"20"
\t\t"sha2"\t\t"%s"
\t}
\t"webkit_linuxarm64_linuxarm64"
\t{
\t\t"file"\t\t"webkit_linuxarm64_linuxarm64.zip.ccc"
\t\t"size"\t\t"30"
\t\t"sha2"\t\t"%s"
\t}
\t"bins_steamrt_linuxarm64"
\t{
\t\t"file"\t\t"bins_steamrt_linuxarm64.zip.ddd"
\t\t"size"\t\t"40"
\t\t"sha2"\t\t"%s"
\t}
\t"bins_linuxarm64"
\t{
\t\t"file"\t\t"bins_linuxarm64.zip.eee"
\t\t"size"\t\t"50"
\t\t"sha2"\t\t"%s"
\t}
\t"bins_androidarm64_linuxarm64"
\t{
\t\t"file"\t\t"bins_androidarm64_linuxarm64.zip.fff"
\t\t"size"\t\t"60"
\t\t"sha2"\t\t"%s"
\t}
}
''' % ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64, "f" * 64)


def test_selects_exactly_the_upstream_arm64_blocks() -> None:
    parsed = parse_valve_manifest(SAMPLE)
    assert parsed.version == "42"
    selected = select_linuxarm64_parts(parsed)
    assert [p.block for p in selected] == [
        "bins_linuxarm64_linuxarm64",
        "strings_all",
        "webkit_linuxarm64_linuxarm64",
    ]
    assert selected[0].file == "bins_linuxarm64_linuxarm64.zip.bbb"
    assert selected[0].size == 20


def test_recorded_manifest_round_trips_through_the_upstream_parser() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    rendered = render_valve_manifest(pin.steam.channel, pin.steam.version, pin.steam.parts)
    parsed = parse_valve_manifest(rendered)
    assert parsed.version == pin.steam.version
    assert select_linuxarm64_parts(parsed) == list(pin.steam.parts)


def test_manifest_rejects_unsafe_paths_and_missing_required_parts() -> None:
    evil = SAMPLE.replace("strings_all.zip.aaa", "../strings_all.zip.aaa")
    with pytest.raises(ConfigError):
        select_linuxarm64_parts(parse_valve_manifest(evil))
    with pytest.raises(ConfigError):
        parse_valve_manifest('"linuxarm64"\n{\n}\n')
    with pytest.raises(ConfigError):
        parse_valve_manifest("not a manifest")


def test_pinned_parts_are_unique_and_complete() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    files = [p.file for p in pin.steam.parts]
    assert len(files) == len(set(files))
    for part in pin.steam.parts:
        assert "/" not in part.file and "\\" not in part.file and ".." not in part.file
        assert len(part.sha256) == 64
        assert part.size > 0
        assert part.block.endswith("_all") or part.block.endswith("_linuxarm64_linuxarm64")
