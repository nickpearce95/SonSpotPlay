"""HTTP: the MP3 stream for the speaker, plus status JSON and a tiny status page."""

from __future__ import annotations

import html
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

if TYPE_CHECKING:
    from .bridge import Bridge

LOG = logging.getLogger(__name__)
STARTED = time.time()


def soloist_build_info(metadata_file: str) -> dict:
    try:
        meta = json.loads(Path(metadata_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"installed": False}
    build_ts = meta.get("build_timestamp")
    days_left = None
    if isinstance(build_ts, (int, float)):
        days_left = round((build_ts + 90 * 86400 - time.time()) / 86400, 1)
    return {
        "installed": True,
        "version": meta.get("version"),
        "build_timestamp": build_ts,
        "days_left": days_left,
        "sha256": meta.get("sha256"),
    }


def build_app(bridge: Bridge) -> web.Application:
    app = web.Application()

    async def stream(request: web.Request) -> web.StreamResponse:
        gen = request.match_info["gen"]
        live = bridge.stream
        if live is None or not live.running or gen != str(bridge.generation):
            raise web.HTTPNotFound()
        icy = request.headers.get("Icy-MetaData") == "1"
        headers = {
            "Content-Type": "audio/mpeg",
            "Cache-Control": "no-cache, no-store",
            "icy-name": bridge.cfg.bridge.device_name,
        }
        if icy:
            from .stream import ICY_METAINT

            headers["icy-metaint"] = str(ICY_METAINT)
        resp = web.StreamResponse(status=200, headers=headers)
        if request.method == "HEAD":
            await resp.prepare(request)
            return resp
        await resp.prepare(request)
        listener = live.add_listener(icy)
        LOG.info("Speaker connected from %s (icy=%s)", request.remote, icy)
        try:
            async for chunk in listener.chunks():
                await resp.write(chunk)
        except (ConnectionResetError, ConnectionError):
            pass
        finally:
            live.remove_listener(listener)
            LOG.info("Speaker disconnected from %s", request.remote)
        return resp

    async def status_json(_request: web.Request) -> web.Response:
        data = bridge.status_dict()
        data["soloist_build"] = soloist_build_info(bridge.cfg.soloist.metadata_file)
        data["uptime_s"] = round(time.time() - STARTED)
        return web.json_response(data)

    async def status_page(_request: web.Request) -> web.Response:
        data = bridge.status_dict()
        data["soloist_build"] = soloist_build_info(bridge.cfg.soloist.metadata_file)
        rows = "".join(
            f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(str(v))}</td></tr>"
            for k, v in data.items()
        )
        page = (
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<meta http-equiv=refresh content=5><title>SonSpotPlay</title>"
            "<style>body{font:15px system-ui;margin:16px}th{text-align:left;padding-right:12px;"
            "color:#555}td,th{padding:3px 0;vertical-align:top}</style>"
            f"<h1>SonSpotPlay</h1><table>{rows}</table>"
        )
        return web.Response(text=page, content_type="text/html")

    app.router.add_route("GET", "/stream/{gen}.mp3", stream)
    app.router.add_route("HEAD", "/stream/{gen}.mp3", stream)
    app.router.add_get("/status.json", status_json)
    app.router.add_get("/", status_page)
    return app
