"""
Whole bridge against a fake Soloist (WebSocket) and a fake Sonos speaker (UPnP +
an HTTP client that fetches the stream like a Play:1 does). Real FIFO, real lame.
"""

import asyncio
import os
import re
import shutil
import threading

import aiohttp
import pytest
from aiohttp import web

from sonspotplay.bridge import Bridge
from sonspotplay.config import Config
from sonspotplay.soloist import SoloistClient
from sonspotplay.sonos import SonosController
from sonspotplay.stream import ICY_METAINT, LiveStream
from sonspotplay.web import build_app

pytestmark = pytest.mark.skipif(shutil.which("lame") is None, reason="lame not installed")

ZGS = (
    '<ZoneGroupState><ZoneGroups><ZoneGroup Coordinator="RINCON_K1">'
    '<ZoneGroupMember UUID="RINCON_K1" Location="http://127.0.0.1:1400/x.xml" ZoneName="Kitchen"/>'
    "</ZoneGroup></ZoneGroups></ZoneGroupState>"
)


def soap_ok(action, **out):
    body = "".join(f"<{k}>{v}</{k}>" for k, v in out.items())
    return (
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
        f'<u:{action}Response xmlns:u="urn:x">{body}</u:{action}Response></s:Body></s:Envelope>'
    )


class FakeSpeaker:
    """Answers UPnP like a Play:1 and, on Play, fetches the stream with ICY metadata."""

    def __init__(self):
        self.actions = []
        self.uri = ""
        self.state = "STOPPED"
        self.audio = bytearray()
        self.titles = []
        self.fetch_task = None

    async def handle(self, request):
        action = request.headers["SOAPACTION"].strip('"').split("#")[1]
        body = await request.text()
        self.actions.append(action)
        if action == "GetZoneGroupState":
            from html import escape
            return web.Response(text=soap_ok(action, ZoneGroupState=escape(ZGS)))
        if action == "SetAVTransportURI":
            self.uri = re.search(r"<CurrentURI>(.*?)</CurrentURI>", body).group(1)
        elif action == "Play":
            self.state = "PLAYING"
            self.fetch_task = asyncio.create_task(self.fetch())
        elif action == "Stop":
            self.state = "STOPPED"
        out = {
            "GetTransportInfo": {"CurrentTransportState": self.state},
            "GetMediaInfo": {"CurrentURI": self.uri},
            "GetGroupVolume": {"CurrentVolume": 25},
        }.get(action, {})
        return web.Response(text=soap_ok(action, **out))

    async def fetch(self):
        url = self.uri.replace("x-rincon-mp3radio://", "http://")
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers={"Icy-MetaData": "1"}) as resp:
                assert resp.headers["icy-metaint"] == str(ICY_METAINT)
                buf = b""
                async for chunk in resp.content.iter_any():
                    buf += chunk
                    while len(buf) > ICY_METAINT:
                        n = buf[ICY_METAINT] * 16
                        if len(buf) < ICY_METAINT + 1 + n:
                            break
                        self.audio += buf[:ICY_METAINT]
                        meta = buf[ICY_METAINT + 1:ICY_METAINT + 1 + n].rstrip(b"\0")
                        if meta:
                            self.titles.append(meta.decode())
                        buf = buf[ICY_METAINT + 1 + n:]
                self.audio += buf


async def start_site(app):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, runner.addresses[0][1]


def test_spotify_play_reaches_speaker_and_pause_stops_it(tmp_path, run):
    fifo = str(tmp_path / "sink.pcm")
    os.mkfifo(fifo)
    data_dir = tmp_path / "soloist"
    data_dir.mkdir()

    async def go():
        # fake Soloist
        soloist_ws = []

        async def ws_handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            soloist_ws.append(ws)
            async for _ in ws:
                pass
            return ws

        app = web.Application()
        app.router.add_get("/", ws_handler)
        soloist_runner, soloist_port = await start_site(app)
        (data_dir / "ws.addr").write_text("127.0.0.1")
        (data_dir / "ws.port").write_text(str(soloist_port))

        # fake speaker
        speaker = FakeSpeaker()
        sapp = web.Application()
        sapp.router.add_post("/{tail:.*}", speaker.handle)
        speaker_runner, speaker_port = await start_site(sapp)

        cfg = Config()
        cfg.sonos.seed_hosts = ["127.0.0.1"]
        cfg.audio.fifo = fifo
        cfg.audio.encoder = "lame"
        cfg.audio.bitrate_kbps = 128

        async with aiohttp.ClientSession() as session:
            sonos = SonosController(session, "Kitchen", ["127.0.0.1"], port=speaker_port)
            bridge: Bridge
            client = SoloistClient(data_dir, lambda e: bridge.on_soloist_event(e))

            async def sink(_pct):
                return True

            bridge = Bridge(
                cfg, client, sonos,
                lambda: LiveStream(fifo, "lame", 128, 1.5), sink, "127.0.0.1",
            )
            client.on_connect = bridge.on_soloist_connected
            web_runner = web.AppRunner(build_app(bridge))
            await web_runner.setup()
            site = web.TCPSite(web_runner, "127.0.0.1", 0)
            await site.start()
            cfg.bridge.http_port = web_runner.addresses[0][1]
            client_task = asyncio.create_task(client.run())

            # Pulse's pipe sink: a writer that appears once the bridge opens the FIFO
            stop_writing = threading.Event()

            def pulse_writer():
                while not stop_writing.is_set():
                    try:
                        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                        break
                    except OSError:
                        stop_writing.wait(0.02)
                else:
                    return
                os.set_blocking(fd, True)
                chunk = b"\x00\x00\x00\x08\x00\x00\x00\xf8" * 4410  # 0.1 s
                try:
                    while not stop_writing.is_set():
                        os.write(fd, chunk)
                except OSError:
                    pass
                finally:
                    os.close(fd)

            writer = threading.Thread(target=pulse_writer, daemon=True)
            writer.start()

            while not soloist_ws:
                await asyncio.sleep(0.01)
            ws = soloist_ws[0]
            await ws.send_json({"type": "auth_state", "logged_in": True, "is_active": True})
            await ws.send_json({
                "type": "playback_state", "status": "buffering", "is_active": True, "volume": 100,
                "item": {"uri": "spotify:track:1", "decorations": {
                    "identity": {"name": "Test Song"},
                    "creators": [{"entity": {"name": "Test Band"}}]}},
            })

            for _ in range(300):
                if len(speaker.audio) > 40000 and speaker.titles:
                    break
                await asyncio.sleep(0.02)
            assert speaker.actions[:1] == ["GetZoneGroupState"]
            assert "SetAVTransportURI" in speaker.actions and "Play" in speaker.actions
            assert speaker.uri.startswith("x-rincon-mp3radio://127.0.0.1:")
            assert len(speaker.audio) > 40000, "speaker should be receiving MP3"
            assert speaker.titles[0] == "StreamTitle='Test Band - Test Song';"
            sync = speaker.audio.find(b"\xff")
            assert speaker.audio[sync + 1] & 0xE0 == 0xE0

            await ws.send_json({"type": "playback_state", "status": "paused", "is_active": True})
            for _ in range(100):
                if "Stop" in speaker.actions:
                    break
                await asyncio.sleep(0.02)
            assert "Stop" in speaker.actions
            assert not bridge.streaming

            stop_writing.set()
            await bridge.shutdown()
            client_task.cancel()
            await asyncio.gather(client_task, return_exceptions=True)
            if speaker.fetch_task:
                await asyncio.wait_for(speaker.fetch_task, 5)
            await web_runner.cleanup()
        await speaker_runner.cleanup()
        await soloist_runner.cleanup()
        writer.join(5)

    run(go())
