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

    def add_listener(self, icy, remote="?"):
        listener = Listener(icy, remote)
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
        self.calls = []

    CONTROLS = ("play", "pause", "next", "previous")

    def status_dict(self):
        return {"active": True, "status": "playing"}

    calls: list

    async def control(self, action):
        self.calls.append(action)
        return action != "next"  # pretend Spotify refused this one

    async def set_volume_from_web(self, volume):
        self.calls.append(("volume", volume))
        return True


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
            assert "now" in data and "uptime_s" in data
            page = await (await client.get("/")).text()
            assert "<title>SonSpotPlay</title>" in page and "/static/app.js" in page
            for asset in ("/static/app.js", "/static/app.css", "/static/icon.svg"):
                assert (await client.get(asset)).status == 200

    run(go())


def test_build_info_missing(tmp_path):
    assert soloist_build_info(str(tmp_path / "nope.json")) == {"installed": False}


def test_controls(tmp_path, run):
    bridge = FakeBridge(tmp_path / "none.json")
    js = {"Content-Type": "application/json"}

    async def go():
        async with TestClient(TestServer(build_app(bridge))) as client:
            resp = await client.post("/api/control/pause", data="{}", headers=js)
            assert resp.status == 200 and (await resp.json()) == {"ok": True}
            assert (await client.post("/api/control/next", data="{}", headers=js)).status == 409
            assert (await client.post("/api/control/explode", data="{}", headers=js)).status == 404
            resp = await client.post("/api/volume", data=json.dumps({"volume": 37}), headers=js)
            assert resp.status == 200
            assert (await client.post("/api/volume", data="{}", headers=js)).status == 400
            assert (await client.post("/api/volume", data="nope", headers=js)).status == 400
            assert bridge.calls == ["pause", "next", ("volume", 37)]

            # another website can't drive the speaker: a plain form post is refused,
            # and so is JSON whose Origin names a different host
            assert (await client.post("/api/control/play", data="x=1")).status == 403
            evil = {**js, "Origin": "http://evil.example"}
            assert (await client.post("/api/control/play", data="{}", headers=evil)).status == 403
            same = {**js, "Origin": f"http://{client.host}:{client.port}"}
            assert (await client.post("/api/control/play", data="{}", headers=same)).status == 200
            assert bridge.calls[-1] == "play"
            assert (await client.get("/api/control/play")).status == 405

    run(go())


def test_stream_visits_and_controls_are_logged(tmp_path, run, caplog):
    import logging

    bridge = FakeBridge(tmp_path / "missing.json")

    async def go():
        async with TestClient(TestServer(build_app(bridge))) as client:
            async def feed():
                while not bridge.stream.listeners:
                    await asyncio.sleep(0.01)
                (listener,) = bridge.stream.listeners
                listener.feed(b"\xff\xfb" + b"\0" * 1000, "x")
                listener.close()

            feeder = asyncio.create_task(feed())
            await (await client.get("/stream/3.mp3", headers={"User-Agent": "Sonos/86"})).read()
            await feeder
            await client.get("/stream/2.mp3")
            await client.post("/api/control/next", json={})
            await client.post("/api/control/pause", data="x")

    with caplog.at_level(logging.INFO, logger="sonspotplay.web"):
        run(go())
    text = caplog.text
    assert "connected to stream 3" in text and "Sonos/86" in text
    assert "left stream 3 after" in text and "stream ended" in text
    assert "asked for stream 2, but the current one is 3" in text
    assert "Page control next from" in text and "refused" in text
    assert "Blocked /api/control/pause" in text


def test_diagnostics_report(tmp_path, run):
    import logging

    from sonspotplay.logs import setup_logging

    setup_logging("INFO", "")
    logging.getLogger("sonspotplay.test").warning("speaker check failed: test marker")
    bridge = FakeBridge(tmp_path / "missing.json")

    async def go():
        async with TestClient(TestServer(build_app(bridge))) as client:
            resp = await client.get("/diagnostics.txt")
            assert resp.status == 200 and resp.content_type == "text/plain"
            return await resp.text()

    text = run(go())
    assert "== Settings" in text and '"room": "Kitchen"' in text
    assert "none (network search)" in text
    assert "== Status" in text and "== Sonos speakers" in text
    assert "speaker check failed: test marker" in text
    assert "api_key" not in text.lower() and "api-key" not in text.lower()


# --- hardening: DNS rebinding, Cloudflare Access tripwire, limits, headers ---

def test_host_allowed_rules():
    from sonspotplay.web import host_allowed

    lan, extra = "192.168.1.50", frozenset({"music.example-router"})
    assert host_allowed("192.168.1.10:8097", lan, extra)
    assert host_allowed("[fe80::1]:8097", lan, extra)
    assert host_allowed("sonspotplay:8097", lan, extra)
    assert host_allowed("sonspotplay.lan", lan, extra)
    assert host_allowed("sonspotplay.local:8097", lan, extra)
    assert host_allowed("music.example-router:8097", lan, extra)
    assert not host_allowed("rebind.attacker.example:8097", lan, extra)
    assert not host_allowed("", lan, extra)
    # requests from the box itself (cloudflared, health check) are always fine
    assert host_allowed("sonspotplay.example.com", "127.0.0.1", extra)
    assert host_allowed("sonspotplay.example.com", "::1", extra)


def _lan_client_app(bridge):
    """The app as a LAN device would see it: the test client connects from 127.0.0.1,
    so pretend the peer is a LAN address."""
    from aiohttp import web

    @web.middleware
    async def pretend_lan(request, handler):
        return await handler(request.clone(remote="192.168.1.77"))

    app = build_app(bridge)
    app.middlewares.insert(0, pretend_lan)
    return app


def test_rebinding_host_is_refused_for_lan_clients(tmp_path, run):
    bridge = FakeBridge(tmp_path / "m.json")

    async def go():
        async with TestClient(TestServer(_lan_client_app(bridge))) as client:
            bad = {"Host": "rebind.attacker.example:8097"}
            assert (await client.get("/diagnostics.txt", headers=bad)).status == 421
            resp = await client.post(
                "/api/control/pause", json={},
                headers={**bad, "Origin": "http://rebind.attacker.example:8097"},
            )
            assert resp.status == 421 and bridge.calls == []
            good = {"Host": "192.168.1.20:8097"}
            assert (await client.get("/status.json", headers=good)).status == 200

    run(go())


def test_tunnel_requests_need_cloudflare_access(tmp_path, run):
    bridge = FakeBridge(tmp_path / "m.json")

    async def go():
        async with TestClient(TestServer(build_app(bridge))) as client:
            tunnel = {"Host": "sonspotplay.example.com", "Cf-Connecting-IP": "198.51.100.7"}
            assert (await client.get("/status.json", headers=tunnel)).status == 403
            signed = {**tunnel, "Cf-Access-Jwt-Assertion": "x"}
            assert (await client.get("/status.json", headers=signed)).status == 200
            assert (await client.get("/status.json")).status == 200  # local tools

    run(go())


def test_listener_cap(tmp_path, run):
    from sonspotplay.web import MAX_LISTENERS

    bridge = FakeBridge(tmp_path / "m.json")
    for _ in range(MAX_LISTENERS):
        bridge.stream.add_listener(False)

    async def go():
        async with TestClient(TestServer(build_app(bridge))) as client:
            assert (await client.get("/stream/3.mp3")).status == 503

    run(go())


def test_security_headers_and_csp(tmp_path, run):
    bridge = FakeBridge(tmp_path / "m.json")

    async def go():
        async with TestClient(TestServer(build_app(bridge))) as client:
            page = await client.get("/")
            assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
            assert "googleapis" not in await page.text()
            for path in ("/status.json", "/diagnostics.txt", "/nope"):
                resp = await client.get(path)
                assert resp.headers["X-Frame-Options"] == "DENY"
                assert resp.headers["X-Content-Type-Options"] == "nosniff"
                assert resp.headers["Referrer-Policy"] == "no-referrer"

    run(go())


def test_bad_volume_values_are_400(tmp_path, run):
    bridge = FakeBridge(tmp_path / "m.json")

    async def go():
        async with TestClient(TestServer(build_app(bridge))) as client:
            for body in ('{"volume": 1e999}', '{"volume": true}', '{"volume": "50"}',
                         '{"volume": null}', "[]"):
                resp = await client.post(
                    "/api/volume", data=body, headers={"Content-Type": "application/json"}
                )
                assert resp.status == 400, body
            ok = await client.post("/api/volume", json={"volume": 40.0})
            assert ok.status == 200 and bridge.calls == [("volume", 40)]
            big = await client.post(
                "/api/volume", data="x" * 20000, headers={"Content-Type": "application/json"}
            )
            assert big.status == 413

    run(go())
