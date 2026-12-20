"""HTTP: the MP3 stream for the speaker, the status JSON, the player page with its
controls, and a plain-text diagnostics report for troubleshooting."""

from __future__ import annotations

import ipaddress
import json
import logging
import math
import time
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from aiohttp import web

from . import __version__
from .logs import RECENT, duration

if TYPE_CHECKING:
    from .bridge import Bridge

LOG = logging.getLogger(__name__)
STARTED = time.time()
STATIC = Path(__file__).with_name("static")

# names that public DNS can never answer, so a web page can't rebind them to the box
LAN_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain")
# a speaker, a second room, a check from a laptop; more than this is not a real use
MAX_LISTENERS = 4
# the controls only ever send a tiny JSON body
MAX_BODY = 16 * 1024
INDEX_CSP = (
    "default-src 'self'; img-src 'self' https: data:; style-src 'self'; font-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


def is_loopback(remote: str | None) -> bool:
    try:
        return remote is not None and ipaddress.ip_address(remote).is_loopback
    except ValueError:
        return False


def host_allowed(host_header: str, remote: str | None, extra: frozenset[str]) -> bool:
    """Refuse DNS-rebinding requests: a browser on the LAN must use an IP address, a
    single-label name or a LAN-only name. Requests from the box itself (cloudflared,
    the health check) are always fine; no browser runs on the box."""
    if is_loopback(remote):
        return True
    try:
        name = (urlsplit("//" + host_header).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return "." not in name or name.endswith(LAN_SUFFIXES) or name in extra


def via_tunnel_without_access(request: web.Request) -> bool:
    """A request cloudflared forwarded (Cloudflare adds Cf-Connecting-IP) that Cloudflare
    Access didn't sign. That means the Access app is missing or doesn't cover this
    hostname, so the page would be open to the internet. This is a tripwire, not a
    signature check: cloudflared's own Access check is the real lock."""
    return (
        is_loopback(request.remote)
        and "Cf-Connecting-IP" in request.headers
        and "Cf-Access-Jwt-Assertion" not in request.headers
    )


def same_origin_json(request: web.Request) -> bool:
    """Controls need a JSON body (so another site can't post a plain form at the bridge)
    and, when the browser says where the request came from, the same host."""
    if request.content_type != "application/json":
        return False
    origin = request.headers.get("Origin")
    return origin is None or urlsplit(origin).netloc == request.host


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


def config_summary(bridge: Bridge) -> dict:
    """The settings that matter when troubleshooting (there are no secrets in the config)."""
    cfg = bridge.cfg
    return {
        "device_name": cfg.bridge.device_name,
        "room": cfg.sonos.room,
        "seed_hosts": cfg.sonos.seed_hosts or "none (network search)",
        "advertise_host": getattr(bridge, "advertise_host", None),
        "http_port": cfg.bridge.http_port,
        "volume_mode": cfg.sonos.volume_mode,
        "max_volume": cfg.sonos.max_volume,
        "encoder": cfg.audio.encoder,
        "bitrate_kbps": cfg.audio.bitrate_kbps,
        "log_level": cfg.bridge.log_level,
        "log_file": cfg.bridge.log_file,
    }


def diagnostics_text(bridge: Bridge) -> str:
    status = bridge.status_dict()
    status["soloist_build"] = soloist_build_info(bridge.cfg.soloist.metadata_file)
    lines = [
        f"SonSpotPlay {__version__} diagnostics",
        f"Generated {time.strftime('%Y-%m-%d %H:%M:%S %Z')}, running for "
        f"{duration(time.time() - STARTED)}",
        "",
        "== Settings",
        json.dumps(config_summary(bridge), indent=2, default=str),
        "",
        "== Status",
        json.dumps(status, indent=2, default=str),
        "",
        "== Sonos speakers (last topology read)",
    ]
    speakers = getattr(getattr(bridge, "sonos", None), "speakers", None) or {}
    lines += [f"  {sp.describe()}" for sp in speakers.values()] or ["  none read yet"]
    lines += ["", f"== Recent events (last {len(RECENT.lines)})", *RECENT.lines, ""]
    return "\n".join(lines)


def build_app(bridge: Bridge) -> web.Application:
    extra = frozenset(
        h.strip().rstrip(".").lower()
        for h in [*bridge.cfg.bridge.allowed_hosts, bridge.cfg.bridge.advertise_host]
        if isinstance(h, str) and h.strip()
    )

    @web.middleware
    async def guard(request: web.Request, handler):
        if via_tunnel_without_access(request):
            LOG.warning(
                "Blocked tunnelled request to %s without Cloudflare Access (check the "
                "Access app covers this hostname)", request.path,
            )
            raise web.HTTPForbidden()
        if not host_allowed(request.host, request.remote, extra):
            LOG.warning(
                "Blocked %s for host %r from %s (add it to bridge.allowed_hosts if it's yours)",
                request.path, request.host, request.remote,
            )
            raise web.HTTPMisdirectedRequest()
        return await handler(request)

    async def security_headers(_request: web.Request, response: web.StreamResponse) -> None:
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")

    app = web.Application(middlewares=[guard], client_max_size=MAX_BODY)
    app.on_response_prepare.append(security_headers)

    def who(host: str | None) -> str:
        finder = getattr(getattr(bridge, "sonos", None), "room_for_host", None)
        room = finder(host) if callable(finder) and host else None
        return f"{room} {host}" if room else str(host)

    async def stream(request: web.Request) -> web.StreamResponse:
        gen = request.match_info["gen"]
        live = bridge.stream
        if live is None or not live.running or gen != str(bridge.generation):
            LOG.info(
                "Speaker %s asked for stream %s, but %s",
                who(request.remote), gen,
                f"the current one is {bridge.generation}" if live and live.running
                else "nothing is streaming",
            )
            raise web.HTTPNotFound()
        if request.method == "GET" and len(live.listeners) >= MAX_LISTENERS:
            LOG.warning(
                "Refused stream %s to %s: already %d listeners", gen, who(request.remote),
                len(live.listeners),
            )
            raise web.HTTPServiceUnavailable()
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
        listener = live.add_listener(icy, request.remote or "?")
        requested = getattr(bridge, "play_requested_at", None)
        LOG.info(
            "Speaker %s connected to stream %s%s (%s)",
            who(request.remote), gen,
            f" {time.monotonic() - requested:.1f}s after the play command"
            if isinstance(requested, float) else "",
            request.headers.get("User-Agent", "no user agent"),
        )
        reason = "stream ended"
        try:
            async for chunk in listener.chunks():
                await resp.write(chunk)
                listener.sent_bytes += len(chunk)
        except (ConnectionResetError, ConnectionError) as err:
            reason = f"speaker closed the connection ({type(err).__name__})"
        finally:
            live.remove_listener(listener)
            if listener.dropped:
                reason = "speaker fell behind"
            LOG.info(
                "Speaker %s left stream %s after %s, %.1f MB sent: %s",
                who(request.remote), gen, duration(time.monotonic() - listener.connected_at),
                listener.sent_bytes / 1e6, reason,
            )
        return resp

    async def status_json(_request: web.Request) -> web.Response:
        data = bridge.status_dict()
        data["soloist_build"] = soloist_build_info(bridge.cfg.soloist.metadata_file)
        data["uptime_s"] = round(time.time() - STARTED)
        data["now"] = time.time()  # so the page can say "3 s ago" without trusting its own clock
        return web.json_response(data)

    async def index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(
            STATIC / "index.html",
            headers={"Cache-Control": "no-cache", "Content-Security-Policy": INDEX_CSP},
        )

    def forbidden(request: web.Request) -> web.HTTPForbidden:
        LOG.warning(
            "Blocked %s from %s (origin %s, type %s)", request.path, request.remote,
            request.headers.get("Origin", "none"), request.content_type,
        )
        return web.HTTPForbidden()

    async def control(request: web.Request) -> web.Response:
        if not same_origin_json(request):
            raise forbidden(request)
        action = request.match_info["action"]
        if action not in bridge.CONTROLS:
            raise web.HTTPNotFound()
        ok = await bridge.control(action)
        LOG.info(
            "Page control %s from %s: %s", action, request.remote,
            "sent to Spotify" if ok else "refused (Spotify hasn't picked the bridge)",
        )
        return web.json_response({"ok": ok}, status=200 if ok else 409)

    async def volume(request: web.Request) -> web.Response:
        if not same_origin_json(request):
            raise forbidden(request)
        try:
            raw = (await request.json())["volume"]
        except (ValueError, KeyError, TypeError) as exc:
            raise web.HTTPBadRequest() from exc
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
            raise web.HTTPBadRequest()
        value = int(raw)
        ok = await bridge.set_volume_from_web(value)
        LOG.info(
            "Page volume %d from %s: %s", value, request.remote,
            "sent to Spotify" if ok else "refused (fixed volume mode or not picked)",
        )
        return web.json_response({"ok": ok}, status=200 if ok else 409)

    async def diagnostics(_request: web.Request) -> web.Response:
        return web.Response(
            text=diagnostics_text(bridge),
            content_type="text/plain",
            headers={"Cache-Control": "no-store"},
        )

    app.router.add_route("GET", "/stream/{gen}.mp3", stream)
    app.router.add_route("HEAD", "/stream/{gen}.mp3", stream)
    app.router.add_get("/status.json", status_json)
    app.router.add_post("/api/control/{action}", control)
    app.router.add_post("/api/volume", volume)
    app.router.add_get("/diagnostics.txt", diagnostics)
    app.router.add_get("/", index)
    app.router.add_static("/static/", STATIC)
    return app
