from pathlib import Path

import pytest

from droiddeck_offline.config import ConfigError, load_channels, load_pin
from droiddeck_offline.models import Channel

ROOT = Path(__file__).resolve().parents[1]


def test_pinned_config_describes_the_stable_offline_bundle() -> None:
    pin = load_pin(ROOT / "config" / "pinned.json")
    assert pin.upstream.tag == "0.8.0085"
    assert pin.upstream.version_code == 22
    assert len(pin.upstream.commit) == 40
    assert pin.rootfs.version == "ubuntu-r1-rc7"
    assert pin.rootfs.sha256 == "f618a68126864707c08bae3e4f1dae49b9335730a39db3d146a746df218aa0a4"
    assert pin.rootfs.size == 308229918
    assert pin.proton.version == "DroidDeck-Proton-11-19.1"
    assert pin.proton.sha256 == "7f5604dea29b6be430cf5b764985440cc76dd3406e666c65f21fbae28e19b879"
    assert pin.proton.size == 672737706
    assert set(pin.packs) == {"proot", "directaudio"}
    assert pin.packs["proot"].sha256 == "7800e188363f2b99485e8b9e4f68ea77eb65b088ca66b9e508a3a0938acea394"
    assert pin.steam.channel == "steamdeck_publicbeta"
    assert pin.steam.version == "1793740892"
    assert len(pin.steam.parts) == 17
    assert sum(part.size for part in pin.steam.parts) == 362175448
    assert [part.block for part in pin.steam.parts] == sorted(part.block for part in pin.steam.parts)


def test_channels_use_distinct_packages_secrets_and_environments() -> None:
    channels = load_channels(ROOT / "config" / "channels.json")
    assert channels[Channel.STABLE].package == "com.droiddeck.offline"
    assert channels[Channel.PREVIEW].package == "com.droiddeck.offline.preview"
    assert channels[Channel.TESTS].package == "com.droiddeck.offline.tests"
    assert channels[Channel.STABLE].retention is None
    assert channels[Channel.PREVIEW].retention == 7
    assert channels[Channel.TESTS].retention == 3
    assert channels[Channel.TESTS].manual_approval is True
    assert len({c.signing_secret_prefix for c in channels.values()}) == 3
    assert len({c.environment for c in channels.values()}) == 3


def test_missing_or_invalid_pin_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_pin(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text('{"schema": 1}', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_pin(bad)
    bad.write_text(
        '{"schema": 1, "upstream": {"repo": "x", "tag": "t", "version": "v", "versionCode": 1, "commit": "abc"},'
        ' "rootfs": {"id": "r", "name": "r", "version": "1", "url": "https://x", "sha256": "zz", "size": 1}}',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_pin(bad)
