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
