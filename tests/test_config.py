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
    ('[sonos]\nseed_hosts="192.0.2.50"\n', "seed_hosts must be list"),
    ('[sonos]\nseed_hosts=["kitchen-speaker"]\n', "not an IP address"),
    ('[sonos]\npoll_interval=0\n', "poll_interval"),
    ('[sonos]\nmax_volume=true\n', "max_volume must be int"),
    ('[bridge]\ndevice_name="Kitchen\\nbridge"\n', "device_name"),
    ('[bridge]\ndevice_name=""\n', "device_name"),
    ('[bridge]\nhttp_port=0\n', "http_port"),
    ('[bridge]\nlog_level="LOUD"\n', "log_level"),
    ('[bridge]\nallowed_hosts="box.lan"\n', "allowed_hosts must be list"),
    ('[bridge]\nallowed_hosts=[""]\n', "allowed_hosts"),
    ('[audio]\nbitrate_kbps="abc"\n', "bitrate_kbps must be int"),
    ('[audio]\nbitrate_kbps=100\n', "bitrate_kbps must be one of"),
    ('[audio]\nburst_seconds=60\n', "burst_seconds"),
    ('[audio]\nstall_seconds=1\n', "stall_seconds"),
    ('[sonoss]\nroom="Kitchen"\n', "unknown config section"),
    ('sonos="Kitchen"\n', "must be a table"),
])
def test_bad_config_rejected(tmp_path, body, message):
    path = tmp_path / "c.toml"
    path.write_text(body)
    with pytest.raises(ValueError, match=message):
        load_config(path)


def test_int_accepted_where_float_expected(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[sonos]\npoll_interval = 2\n[audio]\nburst_seconds = 1\n")
    cfg = load_config(path)
    assert cfg.sonos.poll_interval == 2.0 and isinstance(cfg.sonos.poll_interval, float)


def test_check_config_command(tmp_path, capsys):
    from sonspotplay.__main__ import check_config

    good = tmp_path / "good.toml"
    good.write_text(EXAMPLE.read_text())
    assert check_config(good) == 0
    bad = tmp_path / "bad.toml"
    bad.write_text("[sonos]\npoll_interval = 0\n")
    assert check_config(bad) == 1
    broken = tmp_path / "broken.toml"
    broken.write_text("[sonos\n")
    assert check_config(broken) == 1
    assert check_config(tmp_path / "missing.toml") == 1
    out = capsys.readouterr().out
    assert "config OK" in out and "poll_interval" in out
