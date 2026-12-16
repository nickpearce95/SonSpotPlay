"""Preview the player page without a Wyse, Soloist or Sonos.

    .venv/bin/python dev/ui_preview.py            # http://127.0.0.1:8099/
    open http://127.0.0.1:8099/dev/scenario/idle  # playing, idle, offline-spotify, trouble

Serves the real page and the real control routes from sonspotplay.web, backed by a fake
bridge whose state the buttons change. The album art is generated here, not fetched.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sonspotplay.config import Config  # noqa: E402
from sonspotplay.web import build_app  # noqa: E402

TRACKS = [
    {"title": "Harbour Lights at Low Tide", "artist": "The Copper Wires", "album": "Saltmarsh", "hue": 18},
    {"title": "Kitchen Radio", "artist": "Ada Fenwick", "album": "Small Hours", "hue": 205},
    {"title": "Long Way Round the Common", "artist": "Brass Lantern Club", "album": "Allotment Songs", "hue": 140},
]


class FakeStream:
    running = True

    def __init__(self) -> None:
        self.listeners = {object()}


class FakeBridge:
    CONTROLS = ("play", "pause", "next", "previous")

    def __init__(self) -> None:
        self.cfg = Config()
        meta = Path(tempfile.gettempdir()) / "sonspotplay-preview-metadata.json"
        meta.write_text(json.dumps({"version": "1.3.7.345", "build_timestamp": time.time() - 28 * 86400}))
        self.cfg.soloist.metadata_file = str(meta)
        self.generation = 1
        self.stream = FakeStream()
        self.scenario = "playing"
        self.index = 0
        self.volume = 42
        self.status = "playing"

    def _track(self) -> dict:
        t = TRACKS[self.index % len(TRACKS)]
        return {"uri": f"spotify:track:demo{self.index}", "title": t["title"], "artist": t["artist"],
                "album": t["album"], "image_url": f"/dev/art/{self.index % len(TRACKS)}.svg",
                "duration_s": 214.0}

    def status_dict(self) -> dict:
        now = time.time()
        s = {
            "device_name": "Kitchen (bridge)", "soloist_connected": True, "active": True,
            "status": self.status, "streaming": self.status == "playing", "listeners": 1,
            "track_info": self._track(), "spotify_volume": self.volume, "sonos_volume": round(self.volume * 0.6),
            "volume_mode": "sync", "bitrate_kbps": 320, "room": "Kitchen", "coordinator": "10.0.0.2",
            "sonos_last_ok": now - 2, "last_error": None, "last_error_at": None,
        }
        if self.scenario == "idle":
            s.update(active=False, status="idle", streaming=False, listeners=0)
        elif self.scenario == "offline-spotify":
            s.update(soloist_connected=False, active=False, status="idle", streaming=False, listeners=0)
        elif self.scenario == "trouble":
            s.update(listeners=0, sonos_last_ok=now - 140,
                     last_error="Speaker stopped by itself; restarting the stream", last_error_at=now - 300)
        return s

    async def control(self, action: str) -> bool:
        if self.scenario in ("idle", "offline-spotify"):
            return False
        if action == "play":
            self.status = "playing"
        elif action == "pause":
            self.status = "paused"
        elif action == "next":
            self.index += 1
        else:
            self.index -= 1
        return True

    async def set_volume_from_web(self, volume: int) -> bool:
        self.volume = max(0, min(100, volume))
        return self.scenario not in ("idle", "offline-spotify")


def art_svg(n: int) -> str:
    hue = TRACKS[n % len(TRACKS)]["hue"]
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 600">
<defs><radialGradient id="g" cx="30%" cy="25%" r="90%">
<stop offset="0" stop-color="hsl({hue} 85% 62%)"/><stop offset="1" stop-color="hsl({(hue + 40) % 360} 70% 18%)"/>
</radialGradient></defs>
<rect width="600" height="600" fill="url(#g)"/>
<circle cx="420" cy="410" r="150" fill="none" stroke="hsl({hue} 90% 85% / .55)" stroke-width="18"/>
<circle cx="420" cy="410" r="92" fill="hsl({hue} 90% 85% / .2)"/>
<rect x="60" y="470" width="190" height="14" rx="7" fill="hsl(0 0% 100% / .8)"/>
<rect x="60" y="500" width="120" height="10" rx="5" fill="hsl(0 0% 100% / .45)"/>
</svg>"""


def main() -> None:
    bridge = FakeBridge()
    app = build_app(bridge)  # type: ignore[arg-type]

    async def art(request: web.Request) -> web.Response:
        return web.Response(text=art_svg(int(request.match_info["n"])), content_type="image/svg+xml")

    async def scenario(request: web.Request) -> web.Response:
        bridge.scenario = request.match_info["name"]
        bridge.status = "playing"
        raise web.HTTPFound("/")

    app.router.add_get(r"/dev/art/{n:\d+}.svg", art)
    app.router.add_get("/dev/scenario/{name}", scenario)
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8099
    web.run_app(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
