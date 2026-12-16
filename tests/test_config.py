from pathlib import Path

import pytest

from sonspotplay.config import load_config

EXAMPLE = Path(__file__).parent.parent / "deploy/config/sonspotplay.toml.example"


def test_example_config_loads():
    cfg = load_config(EXAMPLE)
    assert cfg.sonos.room == "Kitchen"
    assert cfg.sonos.seed_hosts == [] and cfg.audio.encoder == "lame"


@pytest.mark.parametrize("body, message", [
    ('[sonos]\nseed_hosts=["1.2.3.4"]\nvolume_mode="loud"\n', "volume_mode"),
    ('[sonos]\nseed_hosts=[""]\n', "seed_hosts"),
    ('[sonos]\nseed_hosts=["1.2.3.4"]\nbogus=1\n', "unknown config key"),
    ('[sonos]\nseed_hosts=["1.2.3.4"]\n[audio]\nencoder="flac"\n', "encoder"),
])
def test_bad_config_rejected(tmp_path, body, message):
    path = tmp_path / "c.toml"
    path.write_text(body)
    with pytest.raises(ValueError, match=message):
        load_config(path)
