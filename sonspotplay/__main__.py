"""Entry point: ``python3 -m sonspotplay [--config PATH]``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import platform
import signal
import socket
from pathlib import Path

import aiohttp
from aiohttp import web

from . import __version__
from .bridge import Bridge
from .config import DEFAULT_CONFIG_PATH, load_config
from .logs import JOURNAL_FORMAT, setup_logging
from .pulse import set_sink_volume
from .soloist import SoloistClient
from .sonos import SSDP_ADDR, SonosController, SonosError
from .stream import LiveStream
from .web import build_app, config_summary, soloist_build_info

LOG = logging.getLogger("sonspotplay")


def detect_lan_ip(towards: str) -> str:
    """The local address used to reach the speaker (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((towards, 1400))
        return sock.getsockname()[0]


async def main_async(config_path: Path) -> None:
    cfg = load_config(config_path)
    setup_logging(cfg.bridge.log_level, cfg.bridge.log_file)
    LOG.info(
        "SonSpotPlay %s starting (Python %s, aiohttp %s)",
        __version__, platform.python_version(), aiohttp.__version__,
    )
    build = soloist_build_info(cfg.soloist.metadata_file)
    if build.get("installed"):
        LOG.info("Soloist build %s, %s days left", build.get("version"), build.get("days_left"))
    else:
        LOG.warning("Soloist build info missing at %s", cfg.soloist.metadata_file)

    async with aiohttp.ClientSession() as session:
        sonos = SonosController(session, cfg.sonos.room, cfg.sonos.seed_hosts)
        try:
            await sonos.refresh_coordinator()
        except SonosError as err:
            LOG.warning("Speakers not found at startup (will keep trying): %s", err)

        if cfg.bridge.advertise_host:
            host = cfg.bridge.advertise_host
        else:
            # the local address on the route to the speakers (no packet is sent)
            towards = (
                sonos.coordinator.host if sonos.coordinator
                else cfg.sonos.seed_hosts[0] if cfg.sonos.seed_hosts else SSDP_ADDR[0]
            )
            host = detect_lan_ip(towards)
        LOG.info("Speakers will fetch the stream from %s:%d", host, cfg.bridge.http_port)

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
        LOG.info("Settings: %s", config_summary(bridge))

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
        for task in tasks:
            task.add_done_callback(_report_crash)
        await stop.wait()
        LOG.info("Shutting down")
        await bridge.shutdown()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runner.cleanup()


def _report_crash(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        LOG.error("Task %s stopped: %r", task.get_name(), task.exception(),
                  exc_info=task.exception())


def main() -> None:
    parser = argparse.ArgumentParser(description="Spotify Soloist to Sonos bridge")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format=JOURNAL_FORMAT)
    try:
        asyncio.run(main_async(args.config))
    except Exception:
        LOG.exception("SonSpotPlay crashed")
        raise


if __name__ == "__main__":
    main()
