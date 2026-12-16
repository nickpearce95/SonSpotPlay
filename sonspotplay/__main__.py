"""Entry point: ``python3 -m sonspotplay [--config PATH]``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import socket
from pathlib import Path

import aiohttp
from aiohttp import web

from .bridge import Bridge
from .config import DEFAULT_CONFIG_PATH, load_config
from .pulse import set_sink_volume
from .soloist import SoloistClient
from .sonos import SonosController
from .stream import LiveStream
from .web import build_app

LOG = logging.getLogger("sonspotplay")


def detect_lan_ip(towards: str) -> str:
    """The local address used to reach the speaker (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((towards, 1400))
        return sock.getsockname()[0]


async def main_async(config_path: Path) -> None:
    cfg = load_config(config_path)
    logging.getLogger().setLevel(cfg.bridge.log_level.upper())
    host = cfg.bridge.advertise_host or detect_lan_ip(cfg.sonos.seed_hosts[0])
    LOG.info("SonSpotPlay starting; speakers will fetch from %s:%d", host, cfg.bridge.http_port)

    async with aiohttp.ClientSession() as session:
        sonos = SonosController(session, cfg.sonos.room, cfg.sonos.seed_hosts)

        def stream_factory() -> LiveStream:
            return LiveStream(
                cfg.audio.fifo, cfg.audio.encoder, cfg.audio.bitrate_kbps, cfg.audio.burst_seconds
            )

        async def sink_volume(percent: float) -> bool:
            return await set_sink_volume(cfg.audio.pulse_server, cfg.audio.sink, percent)

        bridge: Bridge
        soloist = SoloistClient(Path(cfg.soloist.data_dir), lambda e: bridge.on_soloist_event(e))
        bridge = Bridge(cfg, soloist, sonos, stream_factory, sink_volume, host)
        soloist.on_connect = bridge.on_soloist_connected

        with contextlib.suppress(Exception):
            await sonos.refresh_coordinator()

        runner = web.AppRunner(build_app(bridge), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", cfg.bridge.http_port).start()

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)

        tasks = [
            asyncio.create_task(soloist.run(), name="soloist"),
            asyncio.create_task(bridge.poll_forever(), name="poll"),
        ]
        await stop.wait()
        LOG.info("Shutting down")
        await bridge.shutdown()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runner.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="Spotify Soloist to Sonos bridge")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    asyncio.run(main_async(args.config))


if __name__ == "__main__":
    main()
