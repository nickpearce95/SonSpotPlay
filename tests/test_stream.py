import asyncio
import os
import shutil
import threading
import time

import pytest

from sonspotplay.stream import (
    ICY_METAINT,
    IN_BYTES_PER_SEC,
    LiveStream,
    Listener,
    drain_fifo,
    icy_block,
    s32le_to_s16le,
)


def test_s32_to_s16_keeps_high_bits():
    # two samples: 0x12345678 and -1 (0xffffffff), plus a stray trailing byte
    data = bytes.fromhex("78563412") + bytes.fromhex("ffffffff") + b"\x01"
    assert s32le_to_s16le(data) == bytes.fromhex("3412") + bytes.fromhex("ffff")


def test_icy_block_format():
    block = icy_block("Band - It's")
    assert block[0] * 16 == len(block) - 1
    assert block[1:].rstrip(b"\0") == "StreamTitle='Band - It’s';".encode()


def test_listener_interleaves_metadata_at_metaint():
    listener = Listener(icy=True)
    audio = bytes(range(256)) * 160  # 40960 bytes
    for i in range(0, len(audio), 3000):
        assert listener.feed(audio[i:i + 3000], "Song A")
    out = b""
    while not listener.queue.empty():
        out += listener.queue.get_nowait()
    # walk the stream as a client would
    pos, recovered, blocks = 0, b"", []
    while pos < len(out):
        recovered += out[pos:pos + ICY_METAINT]
        pos += ICY_METAINT
        if pos >= len(out):
            break
        n = out[pos] * 16
        blocks.append(out[pos + 1:pos + 1 + n])
        pos += 1 + n
    assert recovered == audio
    assert blocks[0].rstrip(b"\0") == b"StreamTitle='Song A';"
    assert blocks[1] == b""  # unchanged title -> empty block


def test_listener_reports_slow_client():
    listener = Listener(icy=False)
    for _ in range(256):
        assert listener.feed(b"x", "")
    assert not listener.feed(b"x", "")


def test_drain_fifo_discards_stale_audio(tmp_path):
    fifo = str(tmp_path / "a.pcm")
    os.mkfifo(fifo)
    holder = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)  # stands in for nobody reading
    writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    os.write(writer, b"\0" * 1000)
    assert drain_fifo(fifo) == 1000
    assert drain_fifo(str(tmp_path / "missing")) == 0
    os.close(writer)
    os.close(holder)


@pytest.mark.skipif(shutil.which("lame") is None, reason="lame not installed")
def test_fifo_to_mp3_end_to_end(tmp_path, run):
    """Real FIFO + real lame: PCM written like Pulse's pipe sink comes out as MP3 frames."""
    fifo = str(tmp_path / "sink.pcm")
    os.mkfifo(fifo)

    async def go():
        stream = LiveStream(fifo, "lame", 128, burst_seconds=3.0)
        await stream.start()
        writer = os.open(fifo, os.O_WRONLY)  # reader already open, so no block
        listener = stream.add_listener(icy=False)
        pcm = (b"\x00\x00\x00\x10\x00\x00\x00\xf0" * 44100)  # 1 s of s32le stereo
        def write_all():
            try:
                os.write(writer, pcm)
            except OSError:
                pass  # reader closed on failure; don't hang the suite

        thread = threading.Thread(target=write_all, daemon=True)
        thread.start()
        got = b""

        async def collect():
            nonlocal got
            async for chunk in listener.chunks():
                got += chunk
                if len(got) > 8000:
                    return

        try:
            await asyncio.wait_for(collect(), 10)
        finally:
            await stream.stop()
        thread.join(5)
        assert stream.last_pcm_at is not None
        os.close(writer)
        return got

    mp3 = run(go())
    i = mp3.find(b"\xff")
    assert i >= 0 and mp3[i + 1] & 0xE0 == 0xE0, "MPEG frame sync expected"


def test_stream_does_not_read_before_listener(tmp_path, run):
    """Audio must wait in the FIFO (holding Soloist back) until the speaker connects."""
    fifo = str(tmp_path / "sink.pcm")
    os.mkfifo(fifo)

    async def go():
        stream = LiveStream(fifo, "lame", 128, burst_seconds=1.0)
        if shutil.which("lame") is None:
            pytest.skip("lame not installed")
        await stream.start()
        writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.write(writer, b"\1" * 4096)
        await asyncio.sleep(0.3)
        assert stream.last_pcm_at is None
        await stream.stop()
        os.close(writer)

    run(go())


def test_icy_block_keeps_terminator_for_long_titles():
    block = icy_block("x" * 5000)
    assert block[0] * 16 == len(block) - 1
    assert block[1:].rstrip(b"\0").endswith(b"';")


def test_missing_fifo_starts_no_encoder(tmp_path, run, monkeypatch):
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        raise AssertionError("encoder should not start")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    live = LiveStream(str(tmp_path / "missing.pcm"), "lame", 128, 1.0)
    with pytest.raises(OSError):
        run(live.start())
    assert spawned == [] and not live.running


@pytest.mark.skipif(shutil.which("lame") is None, reason="lame not installed")
def test_gap_in_audio_is_filled_with_silence_without_a_burst_after(tmp_path, run):
    """Soloist buffering: the speaker keeps getting data at real time, then no catch-up burst."""
    fifo = str(tmp_path / "pipe.pcm")
    os.mkfifo(fifo)
    second = bytes(IN_BYTES_PER_SEC)

    async def go():
        stream = LiveStream(fifo, "lame", 128, burst_seconds=0.5)
        await stream.start()
        listener = stream.add_listener(icy=False)
        writer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        got: list[tuple[float, int]] = []
        total = 0

        async def collect():
            nonlocal total
            async for chunk in listener.chunks():
                total += len(chunk)
                got.append((time.monotonic(), total))

        task = asyncio.create_task(collect())
        loop = asyncio.get_running_loop()
        t0 = time.monotonic()

        async def write(seconds):
            for _ in range(int(seconds * 10)):
                await loop.run_in_executor(None, _write_all, writer, second[: len(second) // 10])
                await asyncio.sleep(0.1)

        await write(1.0)           # real audio
        await asyncio.sleep(3.0)   # Soloist buffering: nothing written
        gap_start = time.monotonic()
        mid_gap = [b for t, b in got if t0 + 1.5 < t < t0 + 3.5]
        await write(1.5)           # audio again, at real time
        await asyncio.sleep(0.5)
        await stream.stop()
        task.cancel()
        os.close(writer)
        return t0, got, mid_gap, gap_start

    t0, got, mid_gap, _ = run(go())
    # data kept arriving during the gap (silence), not a 3 s stall
    assert len(mid_gap) >= 2 and mid_gap[-1] > mid_gap[0]
    # no burst: 128 kbps is 16 kB/s; over any 1 s window allow 3x for encoder jitter
    for i, (t, b) in enumerate(got):
        later = [b2 for t2, b2 in got[i:] if t2 - t <= 1.0]
        assert later[-1] - b < 48_000


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            n = os.write(fd, view)
            view = view[n:]
        except BlockingIOError:
            time.sleep(0.01)
