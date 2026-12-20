"""
Audio path: PulseAudio pipe-sink FIFO -> paced PCM -> MP3 encoder -> HTTP listeners.

- The pipe-sink only renders as fast as its FIFO is read, so this reader is the
  single pacing owner: it reads at real time after a short initial burst. While no
  stream runs nothing reads the FIFO, the FIFO fills, and Soloist holds back
  (reporting "buffering").
- The FIFO carries s32le/44.1 kHz/2ch (volume compensation happens in PulseAudio at
  full precision). We keep the top 16 bits of each sample with C-speed slicing,
  giving s16le for the encoder.
- The pipe-sink never signals end of stream; the bridge stops the stream itself.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator

from .logs import duration

LOG = logging.getLogger(__name__)

RATE = 44100
CHANNELS = 2
IN_BYTES_PER_FRAME = 4 * CHANNELS  # s32le
IN_BYTES_PER_SEC = RATE * IN_BYTES_PER_FRAME
READ_CHUNK = IN_BYTES_PER_FRAME * 1024  # ~23 ms
# With no audio for this long (Spotify buffering), feed silence in real time so the
# speaker's connection never starves; the bridge's stall watchdog still counts only
# real audio (last_pcm_at), so a long outage restarts the stream as before.
SILENCE_AFTER = 0.5
SILENCE_STEP = IN_BYTES_PER_FRAME * 4410  # 100 ms
# Never fall more than this far behind the real-time schedule: Pulse's pipe sink has
# no clock of its own, so "catching up" after a gap would make Soloist play fast and
# burst audio at the speaker.
MAX_LATE = 0.25
ICY_METAINT = 16000


def s32le_to_s16le(data: bytes) -> bytes:
    """Keep the high 16 bits of every little-endian 32-bit sample."""
    usable = len(data) - (len(data) % 4)
    out = bytearray(usable // 2)
    out[0::2] = data[2:usable:4]
    out[1::2] = data[3:usable:4]
    return bytes(out)


def drain_fifo(path: str) -> int:
    """Read and drop whatever the FIFO holds right now, without waiting for more."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return 0
    drained = 0
    try:
        while chunk := os.read(fd, 65536):
            drained += len(chunk)
    except BlockingIOError:
        pass
    finally:
        os.close(fd)
    return drained


def icy_block(title: str) -> bytes:
    """One ICY metadata block: length byte (x16) + padded ``StreamTitle='...';``."""
    # shorten before formatting, so the closing "';" always survives (255 blocks of 16
    # bytes is the ICY maximum; 1000 characters of UTF-8 fit comfortably)
    safe = title.replace("'", "’")[:1000]
    payload = f"StreamTitle='{safe}';".encode("utf-8")[: 255 * 16]
    blocks = (len(payload) + 15) // 16
    return bytes([blocks]) + payload.ljust(blocks * 16, b"\0")


def encoder_command(kind: str, bitrate_kbps: int) -> list[str]:
    if kind == "ffmpeg":
        return [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "s16le", "-ar", str(RATE), "-ac", str(CHANNELS), "-i", "pipe:0",
            "-c:a", "libmp3lame", "-b:a", f"{bitrate_kbps}k", "-f", "mp3", "pipe:1",
        ]
    return [
        "lame", "--silent", "-r", "-s", "44.1", "--bitwidth", "16", "--signed",
        "--little-endian", "-m", "j", "--cbr", "-b", str(bitrate_kbps), "-q", "5", "--flush",
        "-", "-",
    ]


class Listener:
    """One HTTP client (normally the Sonos coordinator)."""

    def __init__(self, icy: bool, remote: str = "?") -> None:
        self.icy = icy
        self.remote = remote
        self.connected_at = time.monotonic()
        self.sent_bytes = 0
        self.dropped = False
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=256)
        self._until_meta = ICY_METAINT
        self._last_title: str | None = None

    def feed(self, chunk: bytes, title: str) -> bool:
        """Queue a chunk (with ICY blocks interleaved). False if the client is too slow."""
        if self.icy:
            parts = []
            while chunk:
                take = min(self._until_meta, len(chunk))
                parts.append(chunk[:take])
                chunk = chunk[take:]
                self._until_meta -= take
                if self._until_meta == 0:
                    if title != self._last_title:
                        parts.append(icy_block(title))
                        self._last_title = title
                    else:
                        parts.append(b"\0")
                    self._until_meta = ICY_METAINT
            chunk = b"".join(parts)
        try:
            self.queue.put_nowait(chunk)
            return True
        except asyncio.QueueFull:
            return False

    def close(self) -> None:
        try:
            self.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

    async def chunks(self) -> AsyncIterator[bytes]:
        while (chunk := await self.queue.get()) is not None:
            yield chunk


class LiveStream:
    """One stream generation: started on play, stopped on pause/inactive."""

    def __init__(self, fifo: str, encoder: str, bitrate_kbps: int, burst_seconds: float) -> None:
        self.fifo = fifo
        self.encoder_kind = encoder
        self.bitrate_kbps = bitrate_kbps
        self.burst_bytes = int(burst_seconds * IN_BYTES_PER_SEC)
        self.listeners: set[Listener] = set()
        self.title = ""
        self.last_pcm_at: float | None = None
        self.started_at: float | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task] = []
        self._fd: int | None = None
        self._has_listener = asyncio.Event()
        self.running = False

    async def start(self) -> None:
        dropped = await asyncio.to_thread(drain_fifo, self.fifo)
        if dropped:
            LOG.debug("Discarded %d stale bytes from the FIFO", dropped)
        # open the FIFO first: if it's missing (PulseAudio restarting), no encoder is
        # started, so a failed start leaves nothing running behind it
        fd = os.open(self.fifo, os.O_RDONLY | os.O_NONBLOCK)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *encoder_command(self.encoder_kind, self.bitrate_kbps),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        self.running = True
        self.started_at = time.monotonic()
        self._tasks = [
            asyncio.create_task(self._pump_pcm(), name="pump-pcm"),
            asyncio.create_task(self._pump_mp3(), name="pump-mp3"),
            asyncio.create_task(self._log_encoder_errors(), name="encoder-stderr"),
        ]
        LOG.info("Stream started (%s, %d kbps)", self.encoder_kind, self.bitrate_kbps)

    async def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        if self._proc is not None:
            if self._proc.returncode is None:
                self._proc.kill()
                await self._proc.wait()
            self._proc = None
        for listener in list(self.listeners):
            listener.close()
        self.listeners.clear()
        ran = time.monotonic() - self.started_at if self.started_at else 0.0
        LOG.info("Stream stopped after %s", duration(ran))

    async def _read_fifo(self) -> bytes:
        """
        Read one chunk, waiting briefly for data; b"" means nothing yet (never EOF).

        Readiness notification on FIFOs is not fully reliable everywhere (macOS kqueue
        can miss a wake-up when the writer appears after the reader), so the wait is
        capped and the read retried: worst case is a 50 ms poll, never a stall.
        """
        assert self._fd is not None
        try:
            return os.read(self._fd, READ_CHUNK)
        except BlockingIOError:
            pass
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        loop.add_reader(self._fd, lambda: fut.done() or fut.set_result(None))
        try:
            await asyncio.wait_for(fut, 0.05)
        except TimeoutError:
            pass
        finally:
            loop.remove_reader(self._fd)
        try:
            return os.read(self._fd, READ_CHUNK)
        except BlockingIOError:
            return b""

    async def _pump_pcm(self) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        stdin = self._proc.stdin
        # do not read (and lose) audio before the speaker has connected; meanwhile the
        # FIFO fills and Soloist holds back, so nothing is skipped
        await self._has_listener.wait()
        sent = 0
        t0 = time.monotonic()
        silence = bytes(SILENCE_STEP // 2)  # s16le after conversion
        filling = False
        while self.running:
            data = await self._read_fifo()
            now = time.monotonic()
            if not data:
                # writer side not open yet (pulse restarting), spurious wakeup, or
                # Soloist buffering: after a short wait, keep the speaker fed
                if self.last_pcm_at is not None and now - self.last_pcm_at > SILENCE_AFTER:
                    if not filling:
                        LOG.info("No audio from Soloist for %.1fs; sending silence",
                                 now - self.last_pcm_at)
                        filling = True
                    # silence goes out at real-time pace only (never into the burst
                    # allowance), so a gap adds no delay once real audio returns
                    behind = (now - t0) - sent / IN_BYTES_PER_SEC
                    if behind > MAX_LATE:
                        t0 += behind - MAX_LATE
                        behind = MAX_LATE
                    if behind > -SILENCE_STEP / IN_BYTES_PER_SEC:
                        stdin.write(silence)
                        await stdin.drain()
                        sent += SILENCE_STEP
                    else:
                        await asyncio.sleep(0.05)
                else:
                    await asyncio.sleep(0.05)
                continue
            if self.last_pcm_at is None:
                LOG.info("First audio from Soloist %.1fs after the speaker connected",
                         now - t0)
            elif filling:
                LOG.info("Audio from Soloist again after %.1fs", now - self.last_pcm_at)
            filling = False
            self.last_pcm_at = now
            stdin.write(s32le_to_s16le(data))
            await stdin.drain()
            sent += len(data)
            t0 = await self._pace(sent, t0)

    async def _pace(self, sent: int, t0: float) -> float:
        """Keep within burst_bytes ahead of real time; returns the (maybe moved) origin."""
        ahead = (sent - self.burst_bytes) / IN_BYTES_PER_SEC - (time.monotonic() - t0)
        if ahead > 0:
            await asyncio.sleep(ahead)
        elif ahead < -MAX_LATE - self.burst_bytes / IN_BYTES_PER_SEC:
            # behind schedule (a gap): forget the debt instead of bursting to catch up
            t0 -= ahead + MAX_LATE + self.burst_bytes / IN_BYTES_PER_SEC
        return t0

    async def _pump_mp3(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        stdout = self._proc.stdout
        while self.running:
            chunk = await stdout.read(4096)
            if not chunk:
                if self.running:
                    code = self._proc.returncode if self._proc else None
                    LOG.warning("Encoder exited (code %s)", code)
                break
            for listener in list(self.listeners):
                if not listener.feed(chunk, self.title):
                    LOG.warning(
                        "Speaker %s not keeping up (buffer full); dropping it", listener.remote
                    )
                    listener.dropped = True
                    listener.close()
                    self.listeners.discard(listener)

    async def _log_encoder_errors(self) -> None:
        assert self._proc is not None
        stderr = self._proc.stderr
        if stderr is None:
            return
        while True:
            line = await stderr.readline()
            if not line:
                return
            text = line.decode(errors="replace").strip()
            if text:
                LOG.warning("Encoder: %s", text[:300])

    def add_listener(self, icy: bool, remote: str = "?") -> Listener:
        listener = Listener(icy, remote)
        self.listeners.add(listener)
        self._has_listener.set()
        return listener

    def remove_listener(self, listener: Listener) -> None:
        self.listeners.discard(listener)

    @property
    def encoder_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None
