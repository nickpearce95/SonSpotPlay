"""
The bridge state machine: Soloist events in, stream + Sonos commands out.

Rules (behaviour borrowed from Music Assistant's soloist backend where noted):
- Stream while our device is the active Connect device AND Soloist reports
  "playing" or "buffering" (MA: the FIFO holds Soloist back until it is read, so it
  reports buffering, not playing, before the stream starts).
- On "paused", "stopped"/"idle" or inactive: stop the stream and the speaker. The
  pipe-sink never signals end-of-stream, so we must end it ourselves (MA).
- React only to our own device's activity; another device's session is ignored.
- While streaming, poll the speaker: someone picked another source in the Sonos app
  -> release the Spotify session (deactivate); speaker paused -> pause Spotify;
  speaker stopped unexpectedly -> restart the stream (bounded).
- Volume: "sync" mode mirrors the Spotify slider and the Sonos group volume, with
  PulseAudio gain compensation; "fixed" mode pins Soloist at 100%.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import asdict
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from .config import Config
from .logs import duration
from .pulse import compensation_percent
from .soloist import SoloistEvent, TrackInfo
from .sonos import SonosError

LOG = logging.getLogger(__name__)

STREAM_STATES = ("playing", "buffering")
GRACE_AFTER_COMMAND = 8.0  # seconds to ignore speaker state right after we start/stop it
VOLUME_GRACE = 2.5  # seconds to ignore speaker volume read-back after we set it
MAX_RESTARTS = 3
POLL_FAILURES_BEFORE_SEARCH = 3
RETRY_STEP = 3.0  # seconds; failed starts retry after 3, 6, 9 s
RESTART_WINDOW = 120.0
TOPOLOGY_REFRESH = 300.0
# while playing, re-read the group often enough to log regrouping as it happens
STREAMING_TOPOLOGY_REFRESH = 30.0
STATS_INTERVAL = 300.0  # one "still streaming" line every 5 minutes


class SoloistLike(Protocol):
    connected: bool

    async def pause(self) -> bool: ...
    async def resume(self) -> bool: ...
    async def skip_next(self) -> bool: ...
    async def skip_prev(self) -> bool: ...
    async def deactivate(self) -> bool: ...
    async def set_volume(self, volume: int) -> bool: ...
    async def get_state(self) -> bool: ...
    async def get_auth_state(self) -> bool: ...


class StreamLike(Protocol):
    running: bool
    title: str
    last_pcm_at: float | None
    listeners: set
    encoder_alive: bool

    async def start(self) -> None: ...
    async def stop(self) -> None: ...


class Bridge:
    def __init__(
        self,
        cfg: Config,
        soloist: SoloistLike,
        sonos: Any,
        stream_factory: Callable[[], StreamLike],
        set_sink_volume: Callable[[float], Awaitable[bool]],
        advertise_host: str,
        clock: Callable[[], float] = time.monotonic,
        detect_host: Callable[[], str] | None = None,
    ) -> None:
        self.cfg = cfg
        self.soloist = soloist
        self.sonos = sonos
        self.stream_factory = stream_factory
        self.set_sink_volume = set_sink_volume
        self.advertise_host = advertise_host
        # works out this box's LAN address again (None = fixed in the config)
        self.detect_host = detect_host
        self.clock = clock

        self.active = False
        self.status = "idle"
        self.volume: int | None = None  # Soloist (Spotify) volume 0..100
        self.track = TrackInfo()
        self.stream: StreamLike | None = None
        self.generation = 0
        self.last_error: str | None = None
        self.last_error_at: float | None = None

        self._lock = asyncio.Lock()
        self._grace_until = 0.0
        self._volume_grace_until = 0.0
        self._sonos_volume: int | None = None
        self._restarts: deque[float] = deque()
        self._start_failures = 0
        self._retry_task: asyncio.Task | None = None
        self._played_on: str | None = None  # uuid of the coordinator we started on
        self._poll_failures = 0
        self._compensation: float | None = None
        self.play_requested_at: float | None = None
        self._last_transport: tuple[str, bool] | None = None

    # ------------------------------------------------------------------ helpers
    @property
    def streaming(self) -> bool:
        return self.stream is not None and self.stream.running

    def stream_url(self, generation: int | None = None) -> str:
        gen = self.generation if generation is None else generation
        return f"http://{self.advertise_host}:{self.cfg.bridge.http_port}/stream/{gen}.mp3"

    def _refresh_advertise_host(self) -> None:
        """The box's address can change (a new DHCP lease, another interface), so work it
        out again before each stream instead of trusting the one found at startup."""
        if self.detect_host is None:
            return
        try:
            host = self.detect_host()
        except OSError as err:
            LOG.warning("Can't work out this box's address (%s); keeping %s", err,
                        self.advertise_host)
            return
        if host and host != self.advertise_host:
            LOG.warning("This box's address changed from %s to %s", self.advertise_host, host)
            self.advertise_host = host

    def _error(self, message: str) -> None:
        LOG.warning(message)
        self.last_error = message
        self.last_error_at = time.time()

    def _to_sonos(self, spotify_volume: int) -> int:
        return round(spotify_volume * self.cfg.sonos.max_volume / 100)

    def _to_spotify(self, sonos_volume: int) -> int:
        return max(0, min(100, round(sonos_volume * 100 / self.cfg.sonos.max_volume)))

    # ------------------------------------------------------------ soloist side
    async def on_soloist_connected(self) -> None:
        await self.soloist.get_auth_state()
        await self.soloist.get_state()
        if self.cfg.sonos.volume_mode == "fixed":
            await self.soloist.set_volume(100)

    async def on_soloist_event(self, event: SoloistEvent) -> None:
        if (active := event.is_active) is not None:
            if active != self.active:
                LOG.info("Spotify Connect device %s", "active" if active else "inactive")
            self.active = active
        if event.type in ("playback_state", "playback_changed"):
            if event.status:
                if event.status != self.status:
                    LOG.info("Soloist status: %s", event.status)
                self.status = event.status
            if (track := event.track) is not None:
                self._set_track(track)
            if event.volume is not None and event.volume != self.volume:
                await self._on_spotify_volume(event.volume)
        elif event.type == "track_changed":
            if (track := event.track) is not None:
                self._set_track(track)
        elif event.type == "volume_changed":
            if event.volume is not None:
                await self._on_spotify_volume(event.volume)
        elif event.type == "error":
            message = event.fields.get("message")
            if not self.active and "requires authentication" in str(message).lower():
                # normal while nobody has picked the device yet: get_state at startup
                # is answered this way until someone signs in from the Spotify app
                LOG.info("Soloist isn't signed in to Spotify yet (normal until someone "
                         "picks %s in Spotify)", self.cfg.bridge.device_name)
            else:
                self._error(f"soloist error: {message}")
        await self.reconcile()

    def _set_track(self, track: TrackInfo) -> None:
        if track.uri != self.track.uri:
            LOG.info("Track: %s", track.display() or track.uri)
        self.track = track
        if self.stream is not None:
            self.stream.title = track.display()

    async def _on_spotify_volume(self, volume: int) -> None:
        LOG.debug("Spotify volume %s -> %s", self.volume, volume)
        self.volume = volume
        if self.cfg.sonos.volume_mode == "fixed":
            if volume != 100:
                await self.soloist.set_volume(100)
            await self._apply_compensation(100)
            return
        await self._apply_compensation(volume)
        if not self.streaming:
            return  # never touch the speaker's volume while it isn't ours
        target = self._to_sonos(volume)
        if self._sonos_volume is not None and abs(target - self._sonos_volume) < 1:
            return
        try:
            await self.sonos.set_group_volume(target)
            self._sonos_volume = target
            self._volume_grace_until = self.clock() + VOLUME_GRACE
        except SonosError as err:
            self._error(f"set volume failed: {err}")

    async def _apply_compensation(self, volume: int) -> None:
        percent = 100.0 if self.cfg.sonos.volume_mode == "fixed" else compensation_percent(volume)
        if self._compensation == percent:
            return
        if await self.set_sink_volume(percent):
            self._compensation = percent

    # -------------------------------------------------------------- reconcile
    async def reconcile(self) -> None:
        async with self._lock:
            want = self.active and self.status in STREAM_STATES
            if want and not self.streaming:
                if self._retry_task is not None and not self._retry_task.done():
                    return  # a retry is due; Soloist's other events must not skip its wait
                await self._start_stream()
            elif not want:
                self._start_failures = 0  # the next press of play gets every attempt again
            if not want and self.streaming:
                LOG.info(
                    "Stopping: Spotify %s, status %s",
                    "still picked" if self.active else "picked another device", self.status,
                )
                await self._stop_stream(stop_speaker=True)

    async def _start_stream(self) -> None:
        self.generation += 1
        LOG.info(
            "Starting stream %d for %s (Spotify status %s)",
            self.generation, self.track.display() or "unknown track", self.status,
        )
        stream = self.stream_factory()
        stream.title = self.track.display()
        try:
            await stream.start()
        except Exception as err:  # encoder missing, FIFO missing, ...
            self._error(f"cannot start stream: {err}")
            await self._schedule_retry()
            return
        self.stream = stream
        self._refresh_advertise_host()
        if not self.advertise_host:
            self._error("cannot start stream: this box has no network address yet")
            await stream.stop()
            self.stream = None
            await self._schedule_retry()
            return
        try:
            if self.cfg.sonos.volume_mode == "sync":
                await self._adopt_speaker_volume()
            self.play_requested_at = time.monotonic()
            await self.sonos.play_stream(self.stream_url(), self.cfg.bridge.device_name)
        except SonosError as err:
            self._error(f"speaker refused stream: {err}")
            await stream.stop()
            self.stream = None
            await self._schedule_retry()
            return
        self._grace_until = self.clock() + GRACE_AFTER_COMMAND
        self._start_failures = 0
        self._last_transport = None
        self._played_on = self._coordinator_uuid()
        self._poll_failures = 0
        LOG.info("Playing on %s via %s", self.cfg.sonos.room, self.stream_url())

    async def _adopt_speaker_volume(self) -> None:
        """On (re)start the speaker's current volume wins; mirror it to the Spotify slider."""
        sonos_volume = await self.sonos.get_group_volume()
        self._sonos_volume = sonos_volume
        self._volume_grace_until = self.clock() + VOLUME_GRACE
        spotify = self._to_spotify(sonos_volume)
        LOG.info("Speaker volume is %d; Spotify slider set to %d", sonos_volume, spotify)
        if self.volume != spotify:
            await self.soloist.set_volume(spotify)
            # compensation follows when Soloist confirms with volume_changed

    async def _stop_stream(self, stop_speaker: bool) -> None:
        stream, self.stream = self.stream, None
        if stream is not None:
            await stream.stop()
        if stop_speaker:
            try:
                await self.sonos.stop()
            except SonosError as err:
                self._error(f"stop failed: {err}")
        self._grace_until = self.clock() + GRACE_AFTER_COMMAND

    async def _schedule_retry(self) -> None:
        self._start_failures += 1
        if self._start_failures > MAX_RESTARTS:
            self._error("giving up starting the stream; pausing Spotify")
            self._start_failures = 0
            await self.soloist.pause()
            return
        delay = RETRY_STEP * self._start_failures
        LOG.info("Retrying the stream in %.0fs (attempt %d of %d)",
                 delay, self._start_failures, MAX_RESTARTS)
        if self._retry_task is None or self._retry_task.done():
            self._retry_task = asyncio.create_task(self._retry_after(delay))

    async def _retry_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        # no longer pending: a failure in this attempt must be able to schedule the next
        self._retry_task = None
        await self.reconcile()

    # ------------------------------------------------------------ speaker side
    async def poll_once(self) -> None:
        """One check of the speaker and the stream; called periodically while streaming."""
        async with self._lock:
            if not self.streaming:
                return
            now = self.clock()
            coordinator = getattr(self.sonos, "coordinator", None)
            if self._played_on and coordinator is not None and coordinator.uuid != self._played_on:
                if coordinator.room.casefold() != self.cfg.sonos.room.casefold():
                    # the room joined another room's group: never take over that music
                    LOG.info("%s joined %s's group; releasing Spotify",
                             self.cfg.sonos.room, coordinator.room)
                    await self.soloist.deactivate()
                    await self._stop_stream(stop_speaker=False)
                    return
                # e.g. one speaker of a pair lost power and the other now leads the group
                await self._restart(
                    f"group coordinator moved to {coordinator.room} {coordinator.host}")
                return
            try:
                state, uri = await self.sonos.transport()
            except SonosError as err:
                self._error(f"poll failed: {err}")
                self._poll_failures += 1
                if self._poll_failures >= POLL_FAILURES_BEFORE_SEARCH:
                    # don't wait for the regular topology refresh to find a new coordinator
                    self._poll_failures = 0
                    try:
                        await self.sonos.refresh_coordinator()
                    except SonosError as err2:
                        self._error(f"speaker check failed: {err2}")
                return
            self._poll_failures = 0
            ours = f"/stream/{self.generation}.mp3" in uri
            if (state, ours) != self._last_transport:
                LOG.info(
                    "Speaker state %s, %s", state or "?",
                    "playing our stream" if ours else f"on another source ({uri[:80] or 'none'})",
                )
                self._last_transport = (state, ours)
            if now >= self._grace_until:
                if not ours and not uri:
                    # nothing loaded at all (a speaker back from a reboot): not a user choice
                    await self._restart("speaker lost our stream")
                    return
                if not ours:
                    LOG.info("Speaker switched to another source (%s); releasing Spotify", uri[:60])
                    await self.soloist.deactivate()
                    await self._stop_stream(stop_speaker=False)
                    return
                if state == "PAUSED_PLAYBACK":
                    LOG.info("Speaker paused; pausing Spotify")
                    await self.soloist.pause()
                    return
                if state == "STOPPED":
                    await self._restart("speaker stopped unexpectedly")
                    return
            stream = self.stream
            if (
                stream is not None
                and self.status == "playing"
                and stream.listeners
                and stream.last_pcm_at is not None
                and now - stream.last_pcm_at > self.cfg.audio.stall_seconds
            ):
                await self._restart("no audio from Soloist")
                return
            if stream is not None and not stream.encoder_alive:
                await self._restart("encoder died")
                return
            if self.cfg.sonos.volume_mode == "sync" and now >= self._volume_grace_until:
                try:
                    sonos_volume = await self.sonos.get_group_volume()
                except SonosError as err:
                    self._error(f"volume poll failed: {err}")
                    return
                if sonos_volume != self._sonos_volume:
                    self._sonos_volume = sonos_volume
                    spotify = self._to_spotify(sonos_volume)
                    if spotify != self.volume:
                        LOG.info("Speaker volume %d -> Spotify %d", sonos_volume, spotify)
                        await self.soloist.set_volume(spotify)

    async def _restart(self, reason: str) -> None:
        now = self.clock()
        while self._restarts and now - self._restarts[0] > RESTART_WINDOW:
            self._restarts.popleft()
        if len(self._restarts) >= MAX_RESTARTS:
            self._error(f"{reason}; too many restarts, pausing Spotify")
            self._restarts.clear()
            await self._stop_stream(stop_speaker=True)
            await self.soloist.pause()
            return
        self._restarts.append(now)
        self._error(f"{reason}; restarting stream")
        await self._stop_stream(stop_speaker=False)
        await self._start_stream()

    def log_stats(self) -> None:
        stream = self.stream
        if stream is None:
            return
        now = time.monotonic()
        listeners = ", ".join(
            f"{self._who(lst.remote)} {lst.sent_bytes / 1e6:.1f} MB "
            f"in {duration(now - lst.connected_at)}"
            for lst in stream.listeners
        ) or "none"
        last_pcm = (
            f"{now - stream.last_pcm_at:.1f}s ago" if stream.last_pcm_at is not None else "never"
        )
        LOG.info(
            "Streaming %d: listeners %s; last audio %s; restarts in last %s: %d",
            self.generation, listeners, last_pcm, duration(RESTART_WINDOW), len(self._restarts),
        )

    def _coordinator_uuid(self) -> str | None:
        coordinator = getattr(self.sonos, "coordinator", None)
        return getattr(coordinator, "uuid", None)

    def _who(self, host: str) -> str:
        finder = getattr(self.sonos, "room_for_host", None)
        room = finder(host) if callable(finder) else None
        return f"{room} {host}" if room else host

    async def poll_forever(self) -> None:
        last_topology = self.clock()
        last_stats = self.clock()
        while True:
            await asyncio.sleep(self.cfg.sonos.poll_interval)
            try:
                now = self.clock()
                if self.streaming:
                    await self.poll_once()
                    if now - last_stats >= STATS_INTERVAL:
                        last_stats = now
                        self.log_stats()
                refresh = STREAMING_TOPOLOGY_REFRESH if self.streaming else TOPOLOGY_REFRESH
                if now - last_topology > refresh:
                    # keep the coordinator current (regrouping, IP changes), log group
                    # changes, and prove the speakers are reachable for the health check
                    last_topology = now
                    await self.sonos.refresh_coordinator()
            except SonosError as err:
                self._error(f"speaker check failed: {err}")
            except Exception:
                LOG.exception("poll error")

    async def shutdown(self) -> None:
        async with self._lock:
            if self.streaming:
                await self._stop_stream(stop_speaker=True)

    # ------------------------------------------------------------------ status
    # ------------------------------------------------------------- web controls
    CONTROLS = ("play", "pause", "next", "previous")

    async def control(self, action: str) -> bool:
        """Play/pause/skip from the web page; only while Spotify has picked this device."""
        if action not in self.CONTROLS:
            raise ValueError(action)
        if not getattr(self.soloist, "connected", False) or not self.active:
            return False
        if action == "play":
            return await self.soloist.resume()
        if action == "pause":
            return await self.soloist.pause()
        if action == "next":
            return await self.soloist.skip_next()
        return await self.soloist.skip_prev()

    async def set_volume_from_web(self, volume: int) -> bool:
        """Move the Spotify slider; the usual volume sync then moves the speaker."""
        if self.cfg.sonos.volume_mode != "sync" or not self.active:
            return False
        if not getattr(self.soloist, "connected", False):
            return False
        return await self.soloist.set_volume(max(0, min(100, int(volume))))

    def status_dict(self) -> dict[str, Any]:
        stream = self.stream
        coord = getattr(self.sonos, "coordinator", None)
        return {
            "device_name": self.cfg.bridge.device_name,
            "soloist_connected": bool(getattr(self.soloist, "connected", False)),
            "active": self.active,
            "status": self.status,
            "streaming": self.streaming,
            "listeners": len(stream.listeners) if stream else 0,
            "track": self.track.display(),
            "track_info": asdict(self.track),
            "spotify_volume": self.volume,
            "sonos_volume": self._sonos_volume,
            "volume_mode": self.cfg.sonos.volume_mode,
            "bitrate_kbps": self.cfg.audio.bitrate_kbps,
            "room": self.cfg.sonos.room,
            "coordinator": coord.host if coord else None,
            "sonos_last_ok": getattr(self.sonos, "last_ok", None),
            "stream_url": self.stream_url() if self.streaming else None,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
        }
