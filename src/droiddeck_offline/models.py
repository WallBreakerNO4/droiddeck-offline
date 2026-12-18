"""Public data models."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Channel(str, Enum):
    STABLE = "stable"
    PREVIEW = "preview"
    TESTS = "tests"


@dataclass(frozen=True)
class UpstreamPin:
    repo: str
    tag: str
    version: str
    version_code: int
    commit: str
    catalog_url: str


@dataclass(frozen=True)
class ResourcePin:
    id: str
    name: str
    version: str
    url: str
    sha256: str
    size: int
    catalog_url: str = ""
    tag: str = ""
    file_name: str = ""
    dir: str = ""


@dataclass(frozen=True)
class PackPin:
    version: str
    url: str
    sha256: str
    size: int


@dataclass(frozen=True)
class SteamPartPin:
    block: str
    file: str
    sha256: str
    size: int


@dataclass(frozen=True)
class SteamPin:
    channel: str
    manifest_name: str
    version: str
    manifest_url: str
    manifest_sha256: str
    cdn_urls: tuple[str, ...]
    parts: tuple[SteamPartPin, ...]


@dataclass(frozen=True)
class Pin:
    upstream: UpstreamPin
    rootfs: ResourcePin
    proton: ResourcePin
    packs: dict[str, PackPin]
    steam: SteamPin


@dataclass(frozen=True)
class ChannelConfig:
    channel: Channel
    package: str
    tag_prefix: str
    retention: int | None
    signing_secret_prefix: str
    environment: str
    manual_approval: bool


@dataclass(frozen=True)
class ReleaseRef:
    commit: str
    tag: str
    version: str | None
    version_code: int
    pr: int = 0
    title: str = ""


@dataclass(frozen=True)
class Catalog:
    stable: ReleaseRef
    preview: ReleaseRef | None
    generated_at: int
    main_version_code: int = 0


@dataclass(frozen=True)
class BuildMetadata:
    channel: Channel
    package: str
    commit: str
    tag: str
    version: str
    version_code: int
    upstream_tag: str = ""
    pr: int = 0
    title: str = ""


@dataclass(frozen=True)
class ManualPr:
    number: int
    commit: str
    title: str = ""
    head_repo: str = "Droid-Deck/DroidDeck"


@dataclass(frozen=True)
class WatchAction:
    channel: Channel
    commit: str
    tag: str
    package: str
    version: str | None = None
    version_code: int = 0
    pr: int = 0
    title: str = ""
    reason: str = ""
    upstream_tag: str = ""
