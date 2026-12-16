import asyncio
import json
import time

from aiohttp.test_utils import TestClient, TestServer

from sonspotplay.config import Config
from sonspotplay.stream import Listener
from sonspotplay.web import build_app, soloist_build_info


class FakeLive:
    running = True

    def __init__(self):
        self.listeners = set()

    def add_listener(self, icy):
        listener = Listener(icy)
        self.listeners.add(listener)
        return listener

    def remove_listener(self, listener):
        self.listeners.discard(listener)


class FakeBridge:
    def __init__(self, meta_path):
        self.cfg = Config()
        self.cfg.soloist.metadata_file = str(meta_path)
        self.stream = FakeLive()
        self.generation = 3

    def status_dict(self):
        return {"active": True, "status": "playing"}


def test_stream_and_status(tmp_path, run):
    meta = tmp_path / "metadata.json"
    meta.write_text(json.dumps({"version": "2.0.0", "build_timestamp": time.time() - 10 * 86400}))
    bridge = FakeBridge(meta)

    async def go():
        async with TestClient(TestServer(build_app(bridge))) as client:
            assert (await client.get("/stream/2.mp3")).status == 404  # old generation

            async def feed():
                while not bridge.stream.listeners:
                    await asyncio.sleep(0.01)
                (listener,) = bridge.stream.listeners
                listener.feed(b"\xff\xfb" + b"\0" * 100, "x")
                listener.close()

            feeder = asyncio.create_task(feed())
            resp = await client.get("/stream/3.mp3", headers={"Icy-MetaData": "1"})
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "audio/mpeg"
            assert resp.headers["icy-metaint"] == "16000"
            assert (await resp.read()).startswith(b"\xff\xfb")
            await feeder

            data = await (await client.get("/status.json")).json()
            assert data["status"] == "playing"
            assert data["soloist_build"]["version"] == "2.0.0"
            assert 79 < data["soloist_build"]["days_left"] < 81
            page = await (await client.get("/")).text()
            assert "SonSpotPlay" in page and "playing" in page

    run(go())


def test_build_info_missing(tmp_path):
    assert soloist_build_info(str(tmp_path / "nope.json")) == {"installed": False}
