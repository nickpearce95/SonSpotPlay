import asyncio
import json

from aiohttp import web

from sonspotplay.soloist import SoloistClient, decode_event, parse_track

ITEM = {
    "uri": "spotify:track:abc",
    "decorations": {
        "identity": {"name": "Song"},
        "creators": [{"entity": {"decorations": {"identity": {"name": "Band"}}}}],
        "parent": {"entity": {"decorations": {"identity": {"name": "Album"}}}},
        "visual_identity": {"cover": [
            {"url": "https://i/small", "size": "small"},
            {"url": "https://i/large", "size": "large"},
        ]},
        "playback": {"duration_ms": 215000},
    },
}


def test_parse_track():
    t = parse_track(ITEM)
    assert (t.uri, t.title, t.artist, t.album) == ("spotify:track:abc", "Song", "Band", "Album")
    assert t.image_url == "https://i/large" and t.duration_s == 215.0
    assert t.display() == "Band - Song"


def test_parse_track_tolerates_garbage():
    t = parse_track({"decorations": {"creators": "x", "visual_identity": {"cover": [1, None]}}})
    assert t.title is None and t.artist is None and t.image_url is None


def test_decode_event_and_activity():
    assert decode_event("not json") is None
    assert decode_event('["list"]') is None
    e = decode_event(json.dumps({"type": "auth_state", "logged_in": True, "is_active": False}))
    assert e.is_active is False
    e = decode_event(json.dumps({"type": "playback_state", "status": "playing", "is_active": True, "volume": 40}))
    assert (e.status, e.is_active, e.volume) == ("playing", True, 40)
    assert decode_event('{"type": "track_changed"}').is_active is None


def test_client_reads_endpoint_files_and_exchanges_messages(tmp_path, run):
    async def scenario():
        received = []
        server_got = asyncio.Queue()

        async def ws_handler(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({"type": "playback_state", "status": "paused", "is_active": True})
            async for msg in ws:
                await server_got.put(json.loads(msg.data))
            return ws

        app = web.Application()
        app.router.add_get("/", ws_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        (tmp_path / "ws.addr").write_text("127.0.0.1\n")
        (tmp_path / "ws.port").write_text(f"{port}\n")

        got_event = asyncio.Event()

        async def on_event(ev):
            received.append(ev)
            got_event.set()

        client = SoloistClient(tmp_path, on_event)
        task = asyncio.create_task(client.run())
        await asyncio.wait_for(got_event.wait(), 5)
        assert received[0].status == "paused"
        assert await client.set_volume(150)
        cmd = await asyncio.wait_for(server_got.get(), 5)
        assert cmd == {"type": "command", "command": "set_volume", "volume": 100}
        await client.resume()
        assert (await server_got.get())["command"] == "activate"
        assert (await server_got.get())["command"] == "play"
        task.cancel()
        await runner.cleanup()

    run(scenario())


def test_client_waits_for_endpoint(tmp_path, run):
    async def scenario():
        client = SoloistClient(tmp_path, lambda e: None)
        assert client._read_endpoint() is None
        (tmp_path / "ws.addr").write_text("127.0.0.1")
        (tmp_path / "ws.port").write_text("99999")
        assert client._read_endpoint() is None
        assert not await client.pause()  # not connected: refuses quietly

    run(scenario())


def test_parse_track_strips_control_characters():
    item = {"decorations": {"identity": {"name": "Fake\nline\x1b[31m red\x85"},
                            "creators": [{"entity": {"decorations": {"identity": {
                                "name": "A\r\nB"}}}}]}}
    t = parse_track(item)
    assert t.title == "Fakeline[31m red" and t.artist == "AB"
    assert parse_track({"decorations": {"identity": {"name": "\n\t"}}}).title is None
    assert len(parse_track({"decorations": {"identity": {"name": "y" * 2000}}}).title) == 512
