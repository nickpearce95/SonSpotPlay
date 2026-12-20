import pytest

from sonspotplay.sonos import (
    SonosError,
    find_coordinator,
    parse_soap_response,
    soap_envelope,
    stream_didl,
    to_radio_uri,
)

# Kitchen is a stereo pair (hidden right speaker), Study is grouped with the Beam
ZGS = """<ZoneGroupState><ZoneGroups>
<ZoneGroup Coordinator="RINCON_K1" ID="RINCON_K1:1">
  <ZoneGroupMember UUID="RINCON_K1" Location="http://10.0.0.21:1400/xml/device_description.xml" ZoneName="Kitchen"/>
  <ZoneGroupMember UUID="RINCON_K2" Location="http://10.0.0.22:1400/xml/device_description.xml" ZoneName="Kitchen" Invisible="1"/>
</ZoneGroup>
<ZoneGroup Coordinator="RINCON_B1" ID="RINCON_B1:7">
  <ZoneGroupMember UUID="RINCON_B1" Location="http://10.0.0.23:1400/xml/device_description.xml" ZoneName="Sitting Room"/>
  <ZoneGroupMember UUID="RINCON_S1" Location="http://10.0.0.24:1400/xml/device_description.xml" ZoneName="Study"/>
</ZoneGroup>
</ZoneGroups></ZoneGroupState>"""


def test_coordinator_of_stereo_pair():
    coord = find_coordinator(ZGS, "kitchen")
    assert coord is not None
    assert (coord.host, coord.uuid) == ("10.0.0.21", "RINCON_K1")


def test_grouped_room_returns_group_coordinator():
    coord = find_coordinator(ZGS, "Study")
    assert coord is not None and coord.host == "10.0.0.23" and coord.room == "Sitting Room"


def test_unknown_room():
    assert find_coordinator(ZGS, "Garage") is None


def test_soap_envelope_escapes_arguments():
    body = soap_envelope("urn:x", "SetAVTransportURI", {"CurrentURIMetaData": "<a b='1'>&</a>"})
    assert "&lt;a b='1'&gt;&amp;&lt;/a&gt;" in body
    assert '<u:SetAVTransportURI xmlns:u="urn:x">' in body


def test_parse_soap_response_and_fault():
    ok = (
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
        '<u:GetTransportInfoResponse xmlns:u="urn:x"><CurrentTransportState>PLAYING'
        "</CurrentTransportState><CurrentSpeed>1</CurrentSpeed></u:GetTransportInfoResponse>"
        "</s:Body></s:Envelope>"
    )
    assert parse_soap_response(ok) == {"CurrentTransportState": "PLAYING", "CurrentSpeed": "1"}
    fault = (
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><s:Fault>'
        "<faultcode>s:Client</faultcode><detail><UPnPError xmlns=\"urn:schemas-upnp-org:control-1-0\">"
        "<errorCode>714</errorCode></UPnPError></detail></s:Fault></s:Body></s:Envelope>"
    )
    with pytest.raises(SonosError, match="714"):
        parse_soap_response(fault)


def test_radio_uri():
    assert to_radio_uri("http://10.0.0.5:8097/stream/3.mp3") == "x-rincon-mp3radio://10.0.0.5:8097/stream/3.mp3"
    with pytest.raises(ValueError):
        to_radio_uri("https://x/y")


def test_didl_escapes_title():
    didl = stream_didl('Tom & "Jerry" <live>')
    assert "Tom &amp; &quot;Jerry&quot; &lt;live&gt;" in didl
    assert "audioBroadcast" in didl


# ---------------------------------------------------------------- discovery & logging
import asyncio
import logging

from sonspotplay.sonos import (
    SonosController,
    group_rooms,
    household,
    parse_ssdp_response,
    topology_hosts,
)

SSDP_REPLY = (
    b"HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age = 1800\r\n"
    b"LOCATION: http://10.0.0.23:1400/xml/device_description.xml\r\n"
    b"SERVER: Linux UPnP/1.0 Sonos/86.11-62140 (ZPS9)\r\n"
    b"ST: urn:schemas-upnp-org:device:ZonePlayer:1\r\n"
    b"USN: uuid:RINCON_B1::urn:schemas-upnp-org:device:ZonePlayer:1\r\n\r\n"
)


def test_ssdp_reply_from_a_speaker():
    assert parse_ssdp_response(SSDP_REPLY) == "10.0.0.23"


def test_ssdp_reply_from_something_else_is_ignored():
    other = SSDP_REPLY.replace(b"ZonePlayer:1\r\nUSN", b"MediaRenderer:1\r\nUSN")
    assert parse_ssdp_response(other) is None
    assert parse_ssdp_response(b"NOTIFY * HTTP/1.1\r\n\r\n") is None
    assert parse_ssdp_response(b"") is None


def test_topology_hosts_lists_every_speaker():
    assert topology_hosts(ZGS) == ["10.0.0.21", "10.0.0.22", "10.0.0.23", "10.0.0.24"]


def zgs_with(kitchen_group="RINCON_K1:1", kitchen_boot="34", kitchen_ip="10.0.0.21",
             vanished=""):
    """Kitchen pair and the Beam, with the attributes S2 speakers report."""
    beam = ('<ZoneGroupMember UUID="RINCON_B1" Location="http://10.0.0.23:1400/x.xml" '
            'ZoneName="Sitting Room" SoftwareVersion="98.1-71240" SWGen="2" BootSeq="12"/>')
    kitchen = (
        f'<ZoneGroupMember UUID="RINCON_K1" Location="http://{kitchen_ip}:1400/x.xml" '
        f'ZoneName="Kitchen" SoftwareVersion="86.11-62140" SWGen="2" BootSeq="{kitchen_boot}" '
        'WirelessMode="1" EthLink="0"/>'
        '<ZoneGroupMember UUID="RINCON_K2" Location="http://10.0.0.22:1400/x.xml" '
        'ZoneName="Kitchen" Invisible="1" SoftwareVersion="86.11-62140"/>'
    )
    if kitchen_group == "RINCON_B1:7":
        groups = f'<ZoneGroup Coordinator="RINCON_B1" ID="RINCON_B1:7">{beam}{kitchen}</ZoneGroup>'
    else:
        groups = (f'<ZoneGroup Coordinator="RINCON_K1" ID="RINCON_K1:1">{kitchen}</ZoneGroup>'
                  f'<ZoneGroup Coordinator="RINCON_B1" ID="RINCON_B1:7">{beam}</ZoneGroup>')
    return (f"<ZoneGroupState><ZoneGroups>{groups}</ZoneGroups>"
            f"<VanishedDevices>{vanished}</VanishedDevices></ZoneGroupState>")


def test_household_reads_versions_and_vanished_speakers():
    vanished = '<Device UUID="RINCON_S1" ZoneName="Study" Reason="powered off"/>'
    speakers, gone = household(zgs_with(vanished=vanished))
    kitchen = speakers["RINCON_K1"]
    assert kitchen.details["sw"] == "86.11-62140" and kitchen.details["boot"] == "34"
    assert speakers["RINCON_K2"].hidden and not kitchen.hidden
    assert "Kitchen 10.0.0.21 (group coordinator)" in kitchen.describe()
    assert gone == ["Study (powered off)"]


def test_group_rooms_shows_coordinator_and_versions():
    speakers, _ = household(zgs_with(kitchen_group="RINCON_B1:7"))
    assert group_rooms(speakers, "kitchen") == [
        "Sitting Room (coordinator, sw 98.1-71240)",
        "Kitchen (sw 86.11-62140)",
    ]
    assert group_rooms(speakers, "Garage") == []


class FakeSpeakers(SonosController):
    """Answers GetZoneGroupState from a dict of host -> topology (missing = unreachable)."""

    def __init__(self, answers, seed_hosts=(), found=()):
        self.searches = 0

        async def discover():
            self.searches += 1
            return list(found)

        super().__init__(None, "Kitchen", list(seed_hosts), discover=discover)
        self.answers = answers

    async def _call(self, host, service, action, **args):
        if host not in self.answers:
            self._failed()
            raise SonosError(f"{action} to {host} failed: timeout")
        self._answered()
        return {"ZoneGroupState": self.answers[host]}


def test_no_speaker_ips_configured_uses_the_network_search():
    sonos = FakeSpeakers({"10.0.0.23": zgs_with()}, found=["10.0.0.23"])
    coord = asyncio.run(sonos.refresh_coordinator())
    assert coord.host == "10.0.0.21" and sonos.searches == 1
    assert set(sonos.known_hosts) == {"10.0.0.21", "10.0.0.22", "10.0.0.23"}


def test_configured_speaker_means_no_search():
    sonos = FakeSpeakers({"10.0.0.23": zgs_with()}, seed_hosts=["10.0.0.23"])
    asyncio.run(sonos.refresh_coordinator())
    assert sonos.searches == 0


def test_moved_speaker_found_through_the_others_then_by_search_at_most_once_a_minute():
    sonos = FakeSpeakers({"10.0.0.23": zgs_with()}, seed_hosts=["10.0.0.23"])
    asyncio.run(sonos.refresh_coordinator())
    # the configured speaker and the coordinator disappear; another known one answers
    sonos.answers = {"10.0.0.22": zgs_with()}
    assert asyncio.run(sonos.refresh_coordinator()).host == "10.0.0.21"
    assert sonos.searches == 0
    # nothing answers: one search, then none until the interval has passed
    sonos.answers = {}
    for _ in range(3):
        with pytest.raises(SonosError):
            asyncio.run(sonos.refresh_coordinator())
    assert sonos.searches == 1


def test_topology_changes_are_logged(caplog):
    sonos = FakeSpeakers({}, seed_hosts=[])
    with caplog.at_level(logging.INFO, logger="sonspotplay.sonos"):
        sonos.note_topology(zgs_with())
        assert "Sonos household: 3 speaker(s)" in caplog.text
        assert "Kitchen is playing on its own" in caplog.text
        caplog.clear()
        sonos.note_topology(zgs_with())
        assert caplog.text == ""  # nothing changed, nothing logged
        sonos.note_topology(zgs_with(kitchen_group="RINCON_B1:7", kitchen_boot="35",
                                     kitchen_ip="10.0.0.31"))
    text = caplog.text
    assert "Kitchen is grouped: Sitting Room (coordinator, sw 98.1-71240) + Kitchen" in text
    assert "restarted or reconnected (boot count 34 -> 35)" in text
    assert "Kitchen changed IP: 10.0.0.21 -> 10.0.0.31" in text
    assert sonos.room_for_host("10.0.0.31") == "Kitchen"
    assert sonos.room_for_host("10.0.0.22") == "Kitchen (hidden)"


def test_speakers_answering_again_is_logged(caplog):
    sonos = FakeSpeakers({}, seed_hosts=["10.0.0.23"], found=[])
    with pytest.raises(SonosError):
        asyncio.run(sonos.refresh_coordinator())
    sonos.answers = {"10.0.0.23": zgs_with()}
    with caplog.at_level(logging.INFO, logger="sonspotplay.sonos"):
        asyncio.run(sonos.refresh_coordinator())
    assert "Speakers answering again after 1 failed call(s)" in caplog.text


def test_network_search_against_a_local_fake_speaker(monkeypatch):
    """Exercises the real UDP code; the 'speaker' answers on loopback only."""
    import sonspotplay.sonos as sonos_mod

    class FakeSpeaker(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, addr):
            if data.startswith(b"M-SEARCH") and b"ZonePlayer:1" in data:
                # a real speaker names itself; one naming another host is ignored
                self.transport.sendto(SSDP_REPLY.replace(b"10.0.0.23", b"127.0.0.1"), addr)
                self.transport.sendto(SSDP_REPLY, addr)
                self.transport.sendto(b"HTTP/1.1 200 OK\r\nST: upnp:rootdevice\r\n\r\n", addr)

    async def go():
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            FakeSpeaker, local_addr=("127.0.0.1", 0)
        )
        monkeypatch.setattr(sonos_mod, "SSDP_ADDR", transport.get_extra_info("sockname"))
        try:
            return await sonos_mod.discover_speakers(timeout=0.4)
        finally:
            transport.close()

    assert asyncio.run(go()) == ["127.0.0.1"]


def test_lan_ip_accepts_only_local_addresses():
    from sonspotplay.sonos import lan_ip

    assert lan_ip("10.0.0.5") == "10.0.0.5"
    assert lan_ip("192.168.1.20") == "192.168.1.20"
    assert lan_ip("169.254.3.4") == "169.254.3.4"
    assert lan_ip("8.8.8.8") is None
    assert lan_ip("239.255.255.250") is None
    assert lan_ip("0.0.0.0") is None
    assert lan_ip("speaker.example") is None
    assert lan_ip(None) is None


def test_ssdp_reply_naming_a_public_or_named_host_is_ignored():
    assert parse_ssdp_response(SSDP_REPLY.replace(b"10.0.0.23", b"8.8.4.4")) is None
    assert parse_ssdp_response(SSDP_REPLY.replace(b"10.0.0.23", b"evil.example")) is None


def test_topology_ignores_members_with_non_lan_locations():
    xml = zgs_with().replace("10.0.0.23", "8.8.4.4")
    assert "8.8.4.4" not in topology_hosts(xml)


class _Reply:
    def __init__(self, body: bytes, content_length=None):
        self._body = body
        self.content_length = content_length
        self.charset = "utf-8"
        self.content = self

    async def iter_chunked(self, size):
        for i in range(0, len(self._body), size):
            yield self._body[i:i + size]


def test_huge_speaker_reply_is_refused():
    from sonspotplay.sonos import MAX_SOAP_BYTES, SonosError, _read_capped

    with pytest.raises(SonosError, match="too large"):
        asyncio.run(_read_capped(_Reply(b"x" * (MAX_SOAP_BYTES + 1)), "Play", "10.0.0.23"))
    with pytest.raises(SonosError, match="too large"):
        asyncio.run(_read_capped(_Reply(b"", content_length=MAX_SOAP_BYTES + 1), "Play", "h"))
    assert asyncio.run(_read_capped(_Reply(b"<ok/>"), "Play", "h")) == "<ok/>"


def test_unreadable_speaker_reply_becomes_sonos_error():
    """A non-XML answer (a proxy page, a half-booted speaker) must not escape as ParseError."""
    import aiohttp
    from aiohttp import web

    from sonspotplay.sonos import AVT, SonosError

    async def go():
        app = web.Application()
        async def not_soap(_request):
            return web.Response(text="<html>not soap")

        app.router.add_post(AVT[0], not_soap)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as session:
                ctl = SonosController(session, "Kitchen", [], port=port, discover=None)
                with pytest.raises(SonosError, match="unreadable reply"):
                    await ctl._call("127.0.0.1", AVT, "Play", InstanceID=0, Speed=1)
        finally:
            await runner.cleanup()

    asyncio.run(go())


def test_malformed_speaker_urls_are_ignored_not_raised():
    from sonspotplay import sonos
    # found by fuzzing: urlparse("http://[x").hostname raises ValueError, which used
    # to escape the poll loop and restart the bridge
    bad = "http://[192.168.1.20:1400/x"
    assert sonos.parse_ssdp_response(
        b"HTTP/1.1 200 OK\r\nLOCATION: " + bad.encode()
        + b"\r\nST: urn:schemas-upnp-org:device:ZonePlayer:1\r\n\r\n") is None
    state = ('<ZoneGroupState><ZoneGroups><ZoneGroup Coordinator="A" ID="g">'
             f'<ZoneGroupMember UUID="A" Location="{bad}" ZoneName="Kitchen"/>'
             '</ZoneGroup></ZoneGroups></ZoneGroupState>')
    assert sonos.topology_hosts(state) == []
    assert sonos.find_coordinator(state, "Kitchen") is None
    speakers, _ = sonos.household(state)
    assert speakers["A"].host == "?"
