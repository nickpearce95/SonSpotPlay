"""Configuration loading (TOML, stdlib only)."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("/etc/sonspotplay/sonspotplay.toml")


@dataclass
class BridgeConfig:
    device_name: str = "Kitchen (bridge)"
    http_port: int = 8097
    # LAN address the speakers use to reach this box; empty = auto-detect
    advertise_host: str = ""
    log_level: str = "INFO"
    # survives reboots (the journal on the box is RAM only); empty = journal only
    log_file: str = "/var/log/sonspotplay/bridge.log"


@dataclass
class SonosConfig:
    # room (zone) name as shown in the Sonos app
    room: str = "Kitchen"
    # optional speaker IPs to ask for the topology (any speaker works); empty =
    # find the speakers with a network search
    seed_hosts: list[str] = field(default_factory=list)
    # "sync": Spotify slider drives the Sonos group volume (with gain compensation)
    # "fixed": Soloist pinned at 100%, loudness set only from Sonos
    volume_mode: str = "sync"
    # Sonos volume that Spotify 100% maps to (protects small speakers)
    max_volume: int = 100
    poll_interval: float = 3.0


@dataclass
class AudioConfig:
    pulse_server: str = "unix:/run/sonspotplay/pulse/native"
    sink: str = "sonspotplay"
    fifo: str = "/run/sonspotplay/pulse/sonspotplay.pcm"
    # "lame" (small) or "ffmpeg"
    encoder: str = "lame"
    bitrate_kbps: int = 320
    # seconds of audio sent ahead of real time when a stream starts
    burst_seconds: float = 1.5
    # restart the stream if no PCM arrives this long while Spotify says "playing"
    stall_seconds: float = 8.0


@dataclass
class SoloistConfig:
    data_dir: str = "/var/lib/sonspotplay/soloist"
    # written by tools/soloist-update
    metadata_file: str = "/opt/soloist/metadata.json"


@dataclass
class Config:
    bridge: BridgeConfig = field(default_factory=BridgeConfig)
    sonos: SonosConfig = field(default_factory=SonosConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    soloist: SoloistConfig = field(default_factory=SoloistConfig)


def _apply(target: object, values: dict) -> None:
    for key, value in values.items():
        if not hasattr(target, key):
            raise ValueError(f"unknown config key: {type(target).__name__}.{key}")
        setattr(target, key, value)


def load_config(path: Path | None = None) -> Config:
    """Load the config file; missing sections or keys fall back to defaults."""
    cfg = Config()
    path = path or DEFAULT_CONFIG_PATH
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    for section in ("bridge", "sonos", "audio", "soloist"):
        if section in data:
            _apply(getattr(cfg, section), data[section])
    if cfg.sonos.volume_mode not in ("sync", "fixed"):
        raise ValueError("sonos.volume_mode must be 'sync' or 'fixed'")
    if cfg.audio.encoder not in ("lame", "ffmpeg"):
        raise ValueError("audio.encoder must be 'lame' or 'ffmpeg'")
    if not all(isinstance(h, str) and h for h in cfg.sonos.seed_hosts):
        raise ValueError("sonos.seed_hosts must be a list of speaker IPs")
    if not 1 <= cfg.sonos.max_volume <= 100:
        raise ValueError("sonos.max_volume must be 1..100")
    return cfg
