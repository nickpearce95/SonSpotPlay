"""
PulseAudio sink-volume compensation for "sync" volume mode.

Soloist attenuates its PCM with Spotify's cubic volume curve, gain = (v/100)^3.
PulseAudio software volume is also cubic in percent, linear = (p/100)^3, so a sink
volume of p = 10000 / v percent is the exact inverse and the FIFO stays at unity
gain while the Sonos group volume does the audible attenuation. (Same approach and
reasoning as Music Assistant's soloist backend.)
"""

from __future__ import annotations

import asyncio
import logging

LOG = logging.getLogger(__name__)


def compensation_percent(spotify_volume: int) -> float:
    """Sink volume (percent) that cancels Soloist's attenuation at ``spotify_volume``."""
    v = max(1, min(100, int(spotify_volume)))
    return 10000.0 / v


async def set_sink_volume(server: str, sink: str, percent: float) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "pactl", "--server", server, "set-sink-volume", sink, f"{percent:.2f}%",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        LOG.warning("pactl set-sink-volume failed: %s", err.decode(errors="replace").strip())
        return False
    return True
