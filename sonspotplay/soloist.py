"""
Client for Spotify Soloist's local WebSocket API.

Protocol (as used by Music Assistant's soloist backend, Soloist 1.3.x-2.0):
- The daemon is started with ``--ws 127.0.0.1:0`` and writes the bound address to
  ``ws.addr`` / ``ws.port`` in its ``--data-dir``.
- Events are JSON objects with a ``type`` field (auth_state, playback_state,
  playback_changed, track_changed, position_sync, volume_changed, device_changed,
  context_changed, options_changed, queue_changed, command_result, error).
- Commands are sent on the same connection as
  ``{"type": "command", "command": "<name>", ...fields}`` and acknowledged with a
  ``command_result`` event carrying only the command name.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from .logs import duration

LOG = logging.getLogger(__name__)

UNREACHABLE_WARN_AFTER = 30.0  # seconds without Soloist before a warning
UNREACHABLE_REPEAT = 600.0  # then remind every 10 minutes
# events that arrive often and say little; logged at DEBUG only without detail
QUIET_EVENTS = ("position_sync", "command_result", "queue_changed")


def describe_event(event: "SoloistEvent") -> str:
    """One line for the debug log, without account details."""
    f = event.fields
    parts = [event.type]
    for key in ("status", "is_active", "logged_in", "volume", "message", "code", "command"):
        if key in f and not isinstance(f[key], (dict, list)):
            parts.append(f"{key}={f[key]}")
    item = f.get("item")
    if isinstance(item, dict) and isinstance(item.get("uri"), str):
        parts.append(f"uri={item['uri']}")
    return " ".join(parts)

WS_ADDR_FILE = "ws.addr"
WS_PORT_FILE = "ws.port"


@dataclass
class TrackInfo:
    uri: str | None = None
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    image_url: str | None = None
    duration_s: float | None = None

    def display(self) -> str:
        if self.artist and self.title:
            return f"{self.artist} - {self.title}"
        return self.title or ""


@dataclass
class SoloistEvent:
    """A decoded event; ``fields`` is the raw JSON object."""

    type: str
    fields: dict[str, Any] = field(default_factory=dict)

    # convenience accessors, all defensive: the payload is an extensible bag
    @property
    def status(self) -> str | None:
        value = self.fields.get("status")
        return value if isinstance(value, str) else None

    @property
    def is_active(self) -> bool | None:
        """Whether this event says our device is the active one (None = it doesn't say)."""
        if self.type == "auth_state":
            return bool(self.fields.get("logged_in")) and bool(self.fields.get("is_active"))
        if self.type in ("device_changed", "playback_state", "playback_changed"):
            value = self.fields.get("is_active")
            return bool(value) if isinstance(value, bool) else None
        return None

    @property
    def volume(self) -> int | None:
        value = self.fields.get("volume")
        return int(value) if isinstance(value, (int, float)) else None

    @property
    def track(self) -> TrackInfo | None:
        item = self.fields.get("item")
        return parse_track(item) if isinstance(item, dict) else None


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _as_str(value: Any) -> str | None:
    """A non-empty string with control characters removed (a title with line breaks
    would forge lines in the log and diagnostics), capped at a sane length."""
    if not isinstance(value, str) or not value:
        return None
    clean = "".join(ch for ch in value if ch >= " " and not "\x7f" <= ch <= "\x9f")
    return clean[:512] or None


def _entity_name(value: Any) -> str | None:
    if isinstance(value, str):
        return _as_str(value)
    if isinstance(value, dict):
        return _as_str(value.get("name")) or _as_str(_as_dict(value.get("identity")).get("name"))
    return None


def _nested_entity_name(value: Any) -> str | None:
    entity = _as_dict(_as_dict(value).get("entity"))
    return _entity_name(_as_dict(entity.get("decorations"))) or _entity_name(entity)


def parse_track(item: dict) -> TrackInfo:
    """Extract display metadata from a Soloist entity (wire format observed in 1.3.7)."""
    deco = _as_dict(item.get("decorations"))
    identity = _as_dict(deco.get("identity"))
    creators = deco.get("creators")
    artist = _nested_entity_name(creators[0]) if isinstance(creators, list) and creators else None
    covers = _as_dict(deco.get("visual_identity")).get("cover")
    image = None
    if isinstance(covers, list):
        entries = [c for c in covers if isinstance(c, dict) and _as_str(c.get("url"))]
        large = [c for c in entries if c.get("size") == "large"]
        if large or entries:
            image = (large[0] if large else entries[-1])["url"]
    duration = _as_dict(deco.get("playback")).get("duration_ms")
    return TrackInfo(
        uri=_as_str(item.get("uri")),
        title=_as_str(identity.get("name")) or _as_str(identity.get("title")),
        artist=artist,
        album=_nested_entity_name(deco.get("parent")),
        image_url=image,
        duration_s=duration / 1000 if isinstance(duration, (int, float)) else None,
    )


def decode_event(raw: str) -> SoloistEvent | None:
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
        return None
    return SoloistEvent(type=payload["type"], fields=payload)


EventCallback = Callable[[SoloistEvent], Awaitable[None]]


class SoloistClient:
    """Reconnecting client; ``run()`` never returns until cancelled."""

    def __init__(self, data_dir: Path, on_event: EventCallback) -> None:
        self.data_dir = data_dir
        self.on_event = on_event
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self.connected_since: float | None = None
        self.on_connect: Callable[[], Awaitable[None]] | None = None
        self._down_since: float | None = None
        self._last_down_warning: float | None = None
        self._auth: tuple[bool, bool] | None = None

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    def _read_endpoint(self) -> tuple[str, int] | None:
        try:
            addr = (self.data_dir / WS_ADDR_FILE).read_text(encoding="utf-8").strip()
            port = int((self.data_dir / WS_PORT_FILE).read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None
        if not addr or not 0 < port <= 65535:
            return None
        return addr, port

    def _unreachable(self, reason: str) -> None:
        """Warn once Soloist has been unreachable for a while, then every 10 minutes."""
        now = time.monotonic()
        if self._down_since is None:
            self._down_since = now
        down_for = now - self._down_since
        if down_for < UNREACHABLE_WARN_AFTER:
            LOG.debug("Soloist not reachable yet: %s", reason)
            return
        if self._last_down_warning is None or now - self._last_down_warning >= UNREACHABLE_REPEAT:
            self._last_down_warning = now
            LOG.warning(
                "Can't reach Soloist for %s: %s (check: journalctl -u soloist)",
                duration(down_for), reason,
            )

    async def run(self) -> None:
        backoff = 1.0
        async with aiohttp.ClientSession() as session:
            while True:
                endpoint = self._read_endpoint()
                if endpoint is None:
                    self._unreachable(f"no {WS_ADDR_FILE}/{WS_PORT_FILE} in {self.data_dir}")
                    await asyncio.sleep(1.0)
                    continue
                addr, port = endpoint
                host = f"[{addr}]" if ":" in addr else addr
                try:
                    async with session.ws_connect(
                        f"ws://{host}:{port}/",
                        heartbeat=20,
                    ) as ws:
                        self._ws = ws
                        self.connected_since = asyncio.get_running_loop().time()
                        backoff = 1.0
                        if self._down_since is not None:
                            LOG.info(
                                "Connected to Soloist at %s:%s (unreachable for %s)",
                                addr, port, duration(time.monotonic() - self._down_since),
                            )
                        else:
                            LOG.info("Connected to Soloist at %s:%s", addr, port)
                        self._down_since = None
                        self._last_down_warning = None
                        if self.on_connect:
                            await self.on_connect()
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                event = decode_event(msg.data)
                                if event is None:
                                    LOG.debug("Unreadable Soloist message: %.200s", msg.data)
                                    continue
                                self._log_event(event)
                                try:
                                    await self.on_event(event)
                                except Exception:  # never let one event kill the stream
                                    LOG.exception("Error handling soloist event %s", event.type)
                            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                                break
                except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as err:
                    self._unreachable(str(err) or type(err).__name__)
                finally:
                    ws_was = self._ws
                    if ws_was is not None:
                        since = self.connected_since
                        up = asyncio.get_running_loop().time() - since if since else 0.0
                        LOG.warning(
                            "Soloist connection closed after %s (code %s%s)",
                            duration(up), ws_was.close_code,
                            f", {ws_was.exception()}" if ws_was.exception() else "",
                        )
                        self._down_since = time.monotonic()
                    self._ws = None
                    self.connected_since = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10.0)

    def _log_event(self, event: SoloistEvent) -> None:
        if event.type in QUIET_EVENTS:
            LOG.debug("Soloist event %s", event.type)
            return
        LOG.debug("Soloist event %s", describe_event(event))
        if event.type == "auth_state":
            state = (bool(event.fields.get("logged_in")), bool(event.fields.get("is_active")))
            if state != self._auth:
                LOG.info(
                    "Soloist sign-in: %s, %s",
                    "signed in to Spotify" if state[0] else "NOT signed in to Spotify",
                    "picked as the device" if state[1] else "not the picked device",
                )
                self._auth = state
        elif event.type == "device_changed":
            LOG.info("Spotify device change: %s", describe_event(event))

    async def send(self, command: str, **fields: Any) -> bool:
        ws = self._ws
        if ws is None or ws.closed:
            LOG.warning("Cannot send %s: soloist not connected", command)
            return False
        LOG.debug("To Soloist: %s %s", command, fields or "")
        try:
            await ws.send_json({"type": "command", "command": command, **fields})
        except (aiohttp.ClientError, ConnectionError, RuntimeError) as err:
            LOG.warning("Sending %s to Soloist failed: %s", command, err)
            return False
        return True

    async def pause(self) -> bool:
        return await self.send("pause")

    async def resume(self) -> bool:
        # a bare play after a deactivate would start local playback without a Connect
        # transfer; claim active device status first (idempotent when already active)
        await self.send("activate")
        return await self.send("play")

    async def deactivate(self) -> bool:
        return await self.send("deactivate")

    async def skip_next(self) -> bool:
        return await self.send("skip_next")

    async def skip_prev(self) -> bool:
        return await self.send("skip_prev")

    async def set_volume(self, volume: int) -> bool:
        return await self.send("set_volume", volume=max(0, min(100, int(volume))))

    async def get_state(self) -> bool:
        return await self.send("get_state")

    async def get_auth_state(self) -> bool:
        return await self.send("get_auth_state")
