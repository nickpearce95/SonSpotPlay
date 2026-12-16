import asyncio

import pytest

from sonspotplay.bridge import GRACE_AFTER_COMMAND, Bridge
from sonspotplay.config import Config
from sonspotplay.soloist import SoloistEvent
from sonspotplay.sonos import Coordinator, SonosError


class FakeSoloist:
    connected = True

    def __init__(self):
        self.calls = []

    async def _rec(self, *call):
        self.calls.append(call)
        return True

    async def pause(self): return await self._rec("pause")
    async def deactivate(self): return await self._rec("deactivate")
    async def set_volume(self, v): return await self._rec("set_volume", v)
    async def get_state(self): return await self._rec("get_state")
    async def get_auth_state(self): return await self._rec("get_auth_state")


class FakeSonos:
    def __init__(self):
        self.calls = []
        self.state = "STOPPED"
        self.uri = ""
        self.volume = 30
        self.fail_play = False
        self.coordinator = Coordinator("10.0.0.2", "RINCON_X", "Kitchen")
        self.last_ok = None

    async def play_stream(self, url, title):
        self.calls.append(("play_stream", url))
        if self.fail_play:
            raise SonosError("UPnP fault 714")
        self.uri, self.state = url.replace("http://", "x-rincon-mp3radio://"), "PLAYING"

    async def stop(self):
        self.calls.append(("stop",))
        self.state = "STOPPED"

    async def transport(self):
        return self.state, self.uri

    async def get_group_volume(self):
        return self.volume

    async def set_group_volume(self, v):
        self.calls.append(("set_group_volume", v))
        self.volume = v

    async def refresh_coordinator(self):
        self.calls.append(("refresh",))
        return self.coordinator


class FakeStream:
    def __init__(self):
        self.running = False
        self.title = ""
        self.last_pcm_at = None
        self.listeners = set()
        self.encoder_alive = True

    async def start(self):
        self.running = True

    async def stop(self):
        self.running = False


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def make(volume_mode="sync", max_volume=100):
    cfg = Config()
    cfg.sonos.volume_mode = volume_mode
    cfg.sonos.max_volume = max_volume
    cfg.sonos.seed_hosts = ["10.0.0.2"]
    soloist, sonos, clock = FakeSoloist(), FakeSonos(), Clock()
    sink_calls = []

    async def sink(pct):
        sink_calls.append(pct)
        return True

    bridge = Bridge(cfg, soloist, sonos, FakeStream, sink, "10.0.0.9", clock=clock)
    return bridge, soloist, sonos, clock, sink_calls


def ev(type_, **fields):
    return SoloistEvent(type=type_, fields={"type": type_, **fields})


def test_no_stream_while_another_device_is_active(run):
    async def go():
        bridge, _, sonos, *_ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=False))
        assert not bridge.streaming and sonos.calls == []
    run(go())


def test_starts_on_buffering_and_adopts_speaker_volume(run):
    async def go():
        bridge, soloist, sonos, *_ = make()
        await bridge.on_soloist_event(ev("auth_state", logged_in=True, is_active=True))
        await bridge.on_soloist_event(ev("playback_state", status="buffering", is_active=True, volume=100))
        assert bridge.streaming
        assert sonos.calls[0] == ("play_stream", "http://10.0.0.9:8097/stream/1.mp3")
        assert ("set_volume", 30) in soloist.calls  # Spotify slider follows the speaker
    run(go())


def test_pause_stops_stream_and_speaker(run):
    async def go():
        bridge, _, sonos, *_ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        await bridge.on_soloist_event(ev("playback_state", status="paused", is_active=True))
        assert not bridge.streaming and sonos.calls[-1] == ("stop",)
    run(go())


def test_losing_connect_device_stops(run):
    async def go():
        bridge, _, sonos, *_ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        await bridge.on_soloist_event(ev("device_changed", is_active=False))
        assert not bridge.streaming and ("stop",) in sonos.calls
    run(go())


def test_other_source_on_speaker_releases_spotify(run):
    async def go():
        bridge, soloist, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        sonos.uri = "x-sonos-spotify:spotify%3atrack%3a1"
        await bridge.poll_once()
        assert bridge.streaming, "ignored during grace period"
        clock.t += GRACE_AFTER_COMMAND + 1
        await bridge.poll_once()
        assert ("deactivate",) in soloist.calls
        assert not bridge.streaming and ("stop",) not in sonos.calls  # don't stop their music
    run(go())


def test_speaker_paused_pauses_spotify(run):
    async def go():
        bridge, soloist, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        clock.t += GRACE_AFTER_COMMAND + 1
        sonos.state = "PAUSED_PLAYBACK"
        await bridge.poll_once()
        assert ("pause",) in soloist.calls
    run(go())


def test_speaker_stopped_unexpectedly_restarts_stream(run):
    async def go():
        bridge, _, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        clock.t += GRACE_AFTER_COMMAND + 1
        sonos.state = "STOPPED"
        await bridge.poll_once()
        assert bridge.generation == 2 and sonos.calls[-1][0] == "play_stream"
        assert "/stream/2.mp3" in sonos.calls[-1][1]
    run(go())


def test_restart_limit_pauses_spotify(run):
    async def go():
        bridge, soloist, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        for _ in range(4):
            clock.t += GRACE_AFTER_COMMAND + 1
            sonos.state = "STOPPED"
            await bridge.poll_once()
        assert ("pause",) in soloist.calls
        assert "too many restarts" in bridge.last_error
    run(go())


def test_stalled_audio_restarts(run):
    async def go():
        bridge, *_ , clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        bridge.stream.listeners.add(object())
        bridge.stream.last_pcm_at = clock.t
        clock.t += 20
        await bridge.poll_once()
        assert bridge.generation == 2 and "no audio" in bridge.last_error
    run(go())


def test_spotify_volume_drives_speaker_with_compensation(run):
    async def go():
        bridge, _, sonos, _, sink = make(max_volume=60)
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        await bridge.on_soloist_event(ev("volume_changed", volume=80))
        assert ("set_group_volume", 48) in sonos.calls  # 80% of max 60
        assert sink[-1] == pytest.approx(125.0)  # 10000 / 80 cancels Soloist's attenuation
    run(go())


def test_volume_not_sent_to_speaker_when_idle(run):
    async def go():
        bridge, _, sonos, _, sink = make()
        await bridge.on_soloist_event(ev("volume_changed", volume=50))
        assert not any(c[0] == "set_group_volume" for c in sonos.calls)
        assert sink[-1] == pytest.approx(200.0)
    run(go())


def test_speaker_volume_change_updates_spotify(run):
    async def go():
        bridge, soloist, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        clock.t += GRACE_AFTER_COMMAND + 1
        sonos.volume = 45
        await bridge.poll_once()
        assert soloist.calls[-1] == ("set_volume", 45)
    run(go())


def test_fixed_mode_pins_soloist_at_full_volume(run):
    async def go():
        bridge, soloist, sonos, _, sink = make(volume_mode="fixed")
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        await bridge.on_soloist_event(ev("volume_changed", volume=40))
        assert soloist.calls[-1] == ("set_volume", 100)
        assert sink[-1] == 100.0
        assert not any(c[0] == "set_group_volume" for c in sonos.calls)
    run(go())


def test_speaker_refusal_retries_then_gives_up(run):
    async def go():
        bridge, soloist, sonos, *_ = make()
        sonos.fail_play = True
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        assert not bridge.streaming and "714" in bridge.last_error
        assert bridge._retry_task is not None
        bridge._retry_task.cancel()
        for _ in range(3):
            await bridge.reconcile()
            if bridge._retry_task:
                bridge._retry_task.cancel()
        assert ("pause",) in soloist.calls
    run(go())


def test_track_title_flows_to_stream_and_status(run):
    async def go():
        bridge, *_ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        await bridge.on_soloist_event(ev("track_changed", item={
            "uri": "spotify:track:1",
            "decorations": {"identity": {"name": "Song"},
                            "creators": [{"entity": {"name": "Band"}}]},
        }))
        assert bridge.stream.title == "Band - Song"
        status = bridge.status_dict()
        assert status["track"] == "Band - Song" and status["coordinator"] == "10.0.0.2"
    run(go())
