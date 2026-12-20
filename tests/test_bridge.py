import asyncio

import pytest

import sonspotplay.bridge as bridge_mod
from sonspotplay.bridge import GRACE_AFTER_COMMAND, Bridge
from sonspotplay.config import Config
from sonspotplay.soloist import SoloistEvent, TrackInfo
from sonspotplay.sonos import Coordinator, SonosError


class FakeSoloist:
    connected = True

    def __init__(self):
        self.calls = []

    async def _rec(self, *call):
        self.calls.append(call)
        return True

    async def pause(self): return await self._rec("pause")
    async def resume(self): return await self._rec("resume")
    async def skip_next(self): return await self._rec("skip_next")
    async def skip_prev(self): return await self._rec("skip_prev")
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


def test_speaker_refusal_records_the_error_and_schedules_a_retry(run):
    async def go():
        bridge, soloist, sonos, *_ = make()
        sonos.fail_play = True
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        assert not bridge.streaming and "714" in bridge.last_error
        assert bridge._retry_task is not None
        bridge._retry_task.cancel()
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


def test_web_controls_only_while_spotify_has_picked_the_bridge(run):
    async def go():
        bridge, soloist, *_ = make()
        assert await bridge.control("pause") is False  # nobody has picked the bridge yet
        assert await bridge.set_volume_from_web(50) is False
        assert soloist.calls == []

        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        soloist.calls.clear()
        for action in ("play", "pause", "next", "previous"):
            assert await bridge.control(action) is True
        assert await bridge.set_volume_from_web(150) is True  # clamped
        assert soloist.calls == [("resume",), ("pause",), ("skip_next",), ("skip_prev",), ("set_volume", 100)]

        soloist.connected = False
        assert await bridge.control("play") is False
    run(go())


def test_web_volume_refused_in_fixed_mode(run):
    async def go():
        bridge, soloist, *_ = make(volume_mode="fixed")
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        soloist.calls.clear()
        assert await bridge.set_volume_from_web(30) is False
        assert soloist.calls == []
    run(go())


def test_status_carries_track_details_for_the_page():
    bridge, *_ = make()
    bridge.track = TrackInfo(uri="spotify:track:1", title="Song", artist="Band", album="LP",
                             image_url="https://i.example/a.jpg", duration_s=200.0)
    status = bridge.status_dict()
    assert status["track_info"]["title"] == "Song"
    assert status["track_info"]["image_url"] == "https://i.example/a.jpg"
    assert status["track"] == "Band - Song" and status["bitrate_kbps"] == 320


def test_start_speaker_state_and_stop_reasons_are_logged(run, caplog):
    import logging

    async def go():
        bridge, _, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        await bridge.poll_once()
        await bridge.poll_once()  # same state: logged once
        stream = bridge.stream
        stream.listeners = {type("L", (), {"remote": "10.0.0.21", "sent_bytes": 2_500_000,
                                          "connected_at": 0.0})()}
        bridge.log_stats()
        await bridge.on_soloist_event(ev("device_changed", is_active=False))

    with caplog.at_level(logging.INFO, logger="sonspotplay.bridge"):
        run(go())
    text = caplog.text
    assert "Starting stream 1" in text
    assert text.count("Speaker state PLAYING, playing our stream") == 1
    assert "Streaming 1: listeners 10.0.0.21 2.5 MB" in text
    assert "Stopping: Spotify picked another device" in text


def test_stream_address_is_worked_out_again_for_each_stream(run, caplog):
    async def go():
        bridge, _, sonos, *_ = make()
        addresses = iter(["10.0.0.9", "10.0.0.44"])
        bridge.detect_host = lambda: next(addresses)
        playing = dict(status="playing", is_active=True)
        await bridge.on_soloist_event(ev("playback_state", **playing))
        await bridge.on_soloist_event(ev("playback_state", status="paused", is_active=True))
        await bridge.on_soloist_event(ev("playback_state", **playing))
        urls = [c[1] for c in sonos.calls if c[0] == "play_stream"]
        assert urls == ["http://10.0.0.9:8097/stream/1.mp3", "http://10.0.0.44:8097/stream/2.mp3"]

        def offline():
            raise OSError("network unreachable")

        bridge.detect_host = offline  # keeps the last good address
        await bridge.on_soloist_event(ev("playback_state", status="paused", is_active=True))
        await bridge.on_soloist_event(ev("playback_state", **playing))
        assert sonos.calls[-1] == ("play_stream", "http://10.0.0.44:8097/stream/3.mp3")

    with caplog.at_level("WARNING"):
        run(go())
    assert "address changed from 10.0.0.9 to 10.0.0.44" in caplog.text


def test_not_signed_in_reply_is_not_recorded_as_a_problem(run):
    async def go():
        bridge, *_ = make()
        await bridge.on_soloist_event(ev("auth_state", logged_in=False, is_active=False))
        await bridge.on_soloist_event(ev("error", message="command requires authentication"))
        assert bridge.last_error is None
        # a real error still counts, and so does an auth error once in use
        await bridge.on_soloist_event(ev("error", message="audio device lost"))
        assert bridge.last_error == "soloist error: audio device lost"
        await bridge.on_soloist_event(ev("auth_state", logged_in=True, is_active=True))
        await bridge.on_soloist_event(ev("error", message="command requires authentication"))
        assert bridge.last_error == "soloist error: command requires authentication"
    run(go())


def test_failed_start_keeps_retrying_on_its_own_then_gives_up(run, monkeypatch):
    # found in the speaker simulation: the retry task scheduled the next retry while
    # it was itself still running, saw a "pending" task and scheduled nothing, so
    # after one retry the bridge sat silent with Spotify still showing "playing"
    monkeypatch.setattr(bridge_mod, "RETRY_STEP", 0.01)

    async def go():
        bridge, soloist, sonos, *_ = make()
        sonos.fail_play = True
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        for _ in range(100):
            if ("pause",) in soloist.calls:
                break
            await asyncio.sleep(0.01)
        plays = sum(1 for c in sonos.calls if c[0] == "play_stream")
        assert plays == 1 + bridge_mod.MAX_RESTARTS
        assert ("pause",) in soloist.calls
    run(go())


def test_speaker_back_during_retries_plays(run, monkeypatch):
    monkeypatch.setattr(bridge_mod, "RETRY_STEP", 0.01)

    async def go():
        bridge, soloist, sonos, *_ = make()
        sonos.fail_play = True
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        await asyncio.sleep(0.015)
        sonos.fail_play = False
        for _ in range(100):
            if bridge.streaming:
                break
            await asyncio.sleep(0.01)
        assert bridge.streaming and ("pause",) not in soloist.calls
    run(go())


def test_soloist_events_do_not_skip_the_retry_back_off(run, monkeypatch):
    # Soloist sends several events for one press of play; each used to start the
    # stream again at once, burning every attempt within a second
    monkeypatch.setattr(bridge_mod, "RETRY_STEP", 60.0)

    async def go():
        bridge, soloist, sonos, *_ = make()
        sonos.fail_play = True
        for e in (ev("auth_state", logged_in=True, is_active=True),
                  ev("playback_state", status="playing", is_active=True),
                  ev("volume_changed", volume=40),
                  ev("track_changed", uri="spotify:track:1")):
            await bridge.on_soloist_event(e)
        assert sum(1 for c in sonos.calls if c[0] == "play_stream") == 1
        assert ("pause",) not in soloist.calls
        bridge._retry_task.cancel()
    run(go())


def test_pressing_play_again_starts_with_fresh_attempts(run, monkeypatch):
    monkeypatch.setattr(bridge_mod, "RETRY_STEP", 60.0)

    async def go():
        bridge, soloist, sonos, *_ = make()
        sonos.fail_play = True
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        bridge._retry_task.cancel()
        await bridge.on_soloist_event(ev("playback_state", status="paused", is_active=True))
        assert bridge._start_failures == 0
    run(go())


def test_group_coordinator_moving_restarts_the_stream_instead_of_releasing(run):
    # stereo pair: the left speaker loses power and the right one becomes the group
    # coordinator; it isn't playing our stream, but nobody picked another source
    async def go():
        bridge, soloist, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        assert bridge.streaming
        gen = bridge.generation
        clock.t += GRACE_AFTER_COMMAND + 1
        sonos.coordinator = Coordinator("10.0.0.3", "RINCON_Y", "Kitchen")
        sonos.state, sonos.uri = "STOPPED", ""
        await bridge.poll_once()
        assert ("deactivate",) not in soloist.calls
        assert bridge.streaming and bridge.generation == gen + 1
        assert sonos.calls[-1][0] == "play_stream"
    run(go())


def test_speaker_with_no_source_after_reboot_restarts(run):
    async def go():
        bridge, soloist, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        clock.t += GRACE_AFTER_COMMAND + 1
        sonos.state, sonos.uri = "STOPPED", ""
        await bridge.poll_once()
        assert ("deactivate",) not in soloist.calls and bridge.streaming
    run(go())


def test_user_picking_another_source_still_releases_spotify(run):
    async def go():
        bridge, soloist, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        clock.t += GRACE_AFTER_COMMAND + 1
        sonos.state, sonos.uri = "PLAYING", "x-sonosapi-stream:s1234?sid=254"
        await bridge.poll_once()
        assert ("deactivate",) in soloist.calls and not bridge.streaming
    run(go())


def test_repeated_poll_failures_look_for_the_coordinator_at_once(run):
    async def go():
        bridge, soloist, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        clock.t += GRACE_AFTER_COMMAND + 1

        async def gone():
            raise SonosError("timed out")
        sonos.transport = gone
        for _ in range(3):
            await bridge.poll_once()
        assert ("refresh",) in sonos.calls
    run(go())


def test_room_joining_another_rooms_group_releases_instead_of_taking_it_over(run):
    # someone adds the Kitchen to the living room's group in the Sonos app: the
    # coordinator changes too, but restarting there would replace that room's music
    async def go():
        bridge, soloist, sonos, clock, _ = make()
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        gen = bridge.generation
        clock.t += GRACE_AFTER_COMMAND + 1
        sonos.coordinator = Coordinator("10.0.0.7", "RINCON_BEAM", "Living Room")
        sonos.state, sonos.uri = "PLAYING", "x-sonos-htastream:RINCON_BEAM:spdif"
        await bridge.poll_once()
        assert ("deactivate",) in soloist.calls
        assert not bridge.streaming and bridge.generation == gen
        assert not any(c[0] == "play_stream" for c in sonos.calls[1:])
    run(go())


def test_no_network_address_yet_retries_instead_of_sending_a_broken_url(run, monkeypatch):
    # at boot the bridge can start before DHCP has given the box an address
    monkeypatch.setattr(bridge_mod, "RETRY_STEP", 60.0)

    async def go():
        bridge, soloist, sonos, *_ = make()
        bridge.advertise_host = ""

        def offline():
            raise OSError(101, "Network is unreachable")
        bridge.detect_host = offline
        await bridge.on_soloist_event(ev("playback_state", status="playing", is_active=True))
        assert not any(c[0] == "play_stream" for c in sonos.calls)
        assert not bridge.streaming and "no network address" in bridge.last_error
        assert bridge._retry_task is not None
        bridge._retry_task.cancel()
    run(go())


def test_startup_without_network_does_not_crash(caplog):
    from sonspotplay.__main__ import startup_host

    def offline():
        raise OSError(101, "Network is unreachable")
    assert startup_host("", offline) == ""
    assert "no network yet" in caplog.text.lower()
    assert startup_host("", lambda: "192.168.1.5") == "192.168.1.5"
    assert startup_host("10.0.0.9", offline) == "10.0.0.9"
