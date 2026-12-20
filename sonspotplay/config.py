"""Configuration loading (TOML, stdlib only)."""

from __future__ import annotations

import dataclasses
import ipaddress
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
    # extra names the player page may be opened by (besides IP addresses, single-label
    # names and LAN-only names such as .local/.lan); anything else is refused so a
    # web page can't reach the bridge by DNS rebinding
    allowed_hosts: list[str] = field(default_factory=list)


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


LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
# the constant bit rates lame accepts
BITRATES = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)


def _apply(target: object, values: dict) -> None:
    for key, value in values.items():
        if not hasattr(target, key):
            raise ValueError(f"unknown config key: {type(target).__name__}.{key}")
        setattr(target, key, value)


def _check_types(section: str, target: object) -> None:
    """Each value must have its default's type (an int is fine where a float is expected)."""
    for f in dataclasses.fields(target):
        default = f.default if f.default is not dataclasses.MISSING else f.default_factory()
        value = getattr(target, f.name)
        if isinstance(default, float) and isinstance(value, int) and not isinstance(value, bool):
            setattr(target, f.name, float(value))
        elif type(value) is not type(default):
            raise ValueError(
                f"{section}.{f.name} must be {type(default).__name__}, "
                f"not {type(value).__name__}"
            )


def _has_control_chars(text: str) -> bool:
    return any(ch < " " or "\x7f" <= ch <= "\x9f" for ch in text)


def _check_values(cfg: Config) -> None:
    b, s, a = cfg.bridge, cfg.sonos, cfg.audio
    if not b.device_name or len(b.device_name) > 64 or _has_control_chars(b.device_name):
        raise ValueError("bridge.device_name must be 1-64 characters with no line breaks")
    if not 1 <= b.http_port <= 65535:
        raise ValueError("bridge.http_port must be 1..65535")
    if b.log_level.upper() not in LOG_LEVELS:
        raise ValueError(f"bridge.log_level must be one of {', '.join(LOG_LEVELS)}")
    if not all(isinstance(h, str) and h.strip() for h in b.allowed_hosts):
        raise ValueError("bridge.allowed_hosts must be a list of host names")
    if s.volume_mode not in ("sync", "fixed"):
        raise ValueError("sonos.volume_mode must be 'sync' or 'fixed'")
    if not all(isinstance(h, str) and h for h in s.seed_hosts):
        raise ValueError("sonos.seed_hosts must be a list of speaker IPs")
    for host in s.seed_hosts:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise ValueError(f"sonos.seed_hosts: {host!r} is not an IP address") from None
    if not 1 <= s.max_volume <= 100:
        raise ValueError("sonos.max_volume must be 1..100")
    if not 0.5 <= s.poll_interval <= 60:
        raise ValueError("sonos.poll_interval must be 0.5..60 seconds")
    if a.encoder not in ("lame", "ffmpeg"):
        raise ValueError("audio.encoder must be 'lame' or 'ffmpeg'")
    if a.bitrate_kbps not in BITRATES:
        raise ValueError(f"audio.bitrate_kbps must be one of {', '.join(map(str, BITRATES))}")
    if not 0 <= a.burst_seconds <= 10:
        raise ValueError("audio.burst_seconds must be 0..10")
    if not 2 <= a.stall_seconds <= 120:
        raise ValueError("audio.stall_seconds must be 2..120")


def load_config(path: Path | None = None) -> Config:
    """Load the config file; missing sections or keys fall back to defaults.

    Raises ValueError with a readable message for anything the bridge can't use, so
    a typo is caught by ``--check-config`` at install time rather than breaking
    playback later."""
    cfg = Config()
    path = path or DEFAULT_CONFIG_PATH
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    unknown = set(data) - {"bridge", "sonos", "audio", "soloist"}
    if unknown:
        raise ValueError(f"unknown config section: [{sorted(unknown)[0]}]")
    for section in ("bridge", "sonos", "audio", "soloist"):
        if section in data:
            if not isinstance(data[section], dict):
                raise ValueError(f"[{section}] must be a table")
            _apply(getattr(cfg, section), data[section])
            _check_types(section, getattr(cfg, section))
    _check_values(cfg)
    return cfg
