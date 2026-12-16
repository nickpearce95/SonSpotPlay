"""
Minimal Sonos UPnP control (port 1400), proven on the Kitchen Play:1 pair.

Only what the bridge needs: find the room's group coordinator, load and play an
``x-rincon-mp3radio://`` stream, stop, read transport state and current URI, and
get/set the group volume.
"""

from __future__ import annotations

import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import urlparse

import aiohttp

LOG = logging.getLogger(__name__)

AVT = ("/MediaRenderer/AVTransport/Control", "urn:schemas-upnp-org:service:AVTransport:1")
GRC = (
    "/MediaRenderer/GroupRenderingControl/Control",
    "urn:schemas-upnp-org:service:GroupRenderingControl:1",
)
ZGT = ("/ZoneGroupTopology/Control", "urn:schemas-upnp-org:service:ZoneGroupTopology:1")


class SonosError(Exception):
    pass


@dataclass
class Coordinator:
    host: str
    uuid: str
    room: str


def soap_envelope(service_type: str, action: str, args: dict[str, str | int]) -> str:
    body = "".join(f"<{k}>{html.escape(str(v), quote=False)}</{k}>" for k, v in args.items())
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{service_type}">{body}</u:{action}>'
        "</s:Body></s:Envelope>"
    )


def parse_soap_response(xml_text: str) -> dict[str, str]:
    """Return the out-arguments of a SOAP response as a flat dict."""
    root = ET.fromstring(xml_text)
    body = next((el for el in root.iter() if el.tag.endswith("Body")), None)
    if body is None or not len(body):
        return {}
    response = body[0]
    if response.tag.endswith("Fault"):
        code = next((el.text for el in response.iter() if el.tag.endswith("errorCode")), "?")
        raise SonosError(f"UPnP fault {code}")
    return {re.sub(r"^\{.*\}", "", child.tag): (child.text or "") for child in response}


def stream_didl(title: str) -> str:
    """DIDL-Lite metadata for a radio-style stream (shown in the Sonos app)."""
    t = html.escape(title, quote=True)
    return (
        '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
        'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
        f'<item id="R:0/0/0" parentID="R:0/0" restricted="true"><dc:title>{t}</dc:title>'
        "<upnp:class>object.item.audioItem.audioBroadcast</upnp:class>"
        '<desc id="cdudn" nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/">'
        "SA_RINCON65031_</desc></item></DIDL-Lite>"
    )


def to_radio_uri(http_url: str) -> str:
    """http://host:port/path -> x-rincon-mp3radio://host:port/path (what the Play:1 accepts)."""
    parsed = urlparse(http_url)
    if parsed.scheme != "http":
        raise ValueError("stream url must be http://")
    rest = http_url[len("http://"):]
    return f"x-rincon-mp3radio://{rest}"


def find_coordinator(zone_group_state_xml: str, room: str) -> Coordinator | None:
    """
    Find the coordinator of the group that contains ``room``.

    A stereo pair has two members with the same ZoneName; the hidden one carries
    ``Invisible="1"``. If the room is grouped with others, the group's coordinator
    (possibly another room) is returned, since that is who accepts transport commands.
    """
    root = ET.fromstring(zone_group_state_xml)
    groups = root.iter("ZoneGroup")
    for group in groups:
        members = list(group.iter("ZoneGroupMember"))
        if not any(m.get("ZoneName", "").casefold() == room.casefold() for m in members):
            continue
        coord_uuid = group.get("Coordinator", "")
        for member in members:
            if member.get("UUID") == coord_uuid:
                host = urlparse(member.get("Location", "")).hostname
                if host:
                    return Coordinator(host=host, uuid=coord_uuid, room=member.get("ZoneName", ""))
    return None


class SonosController:
    def __init__(
        self, session: aiohttp.ClientSession, room: str, seed_hosts: list[str], port: int = 1400
    ) -> None:
        self.session = session
        self.port = port
        self.room = room
        self.seed_hosts = list(seed_hosts)
        self.coordinator: Coordinator | None = None
        self.last_ok: float | None = None

    async def _call(self, host: str, service: tuple[str, str], action: str, **args) -> dict:
        path, service_type = service
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"{service_type}#{action}"',
        }
        url = f"http://{host}:{self.port}{path}"
        try:
            async with self.session.post(
                url,
                data=soap_envelope(service_type, action, args),
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                text = await resp.text()
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise SonosError(f"{action} to {host} failed: {err}") from err
        result = parse_soap_response(text)
        self.last_ok = time.time()
        return result

    async def refresh_coordinator(self) -> Coordinator:
        hosts = ([self.coordinator.host] if self.coordinator else []) + self.seed_hosts
        last_err: Exception | None = None
        for host in dict.fromkeys(hosts):
            try:
                out = await self._call(host, ZGT, "GetZoneGroupState")
                coord = find_coordinator(out.get("ZoneGroupState", ""), self.room)
                if coord is None:
                    raise SonosError(f"room {self.room!r} not found in topology")
                if self.coordinator is None or coord.host != self.coordinator.host:
                    LOG.info("Coordinator for %s is %s (%s)", self.room, coord.host, coord.room)
                self.coordinator = coord
                return coord
            except (SonosError, ET.ParseError) as err:
                last_err = err
        raise SonosError(f"cannot find coordinator: {last_err}")

    async def _coord(self) -> str:
        if self.coordinator is None:
            await self.refresh_coordinator()
        assert self.coordinator is not None
        return self.coordinator.host

    async def play_stream(self, http_url: str, title: str) -> None:
        host = await self._coord()
        try:
            await self._set_uri_and_play(host, http_url, title)
        except SonosError:
            # topology may have changed (regroup, coordinator moved); retry once
            host = (await self.refresh_coordinator()).host
            await self._set_uri_and_play(host, http_url, title)

    async def _set_uri_and_play(self, host: str, http_url: str, title: str) -> None:
        await self._call(
            host,
            AVT,
            "SetAVTransportURI",
            InstanceID=0,
            CurrentURI=to_radio_uri(http_url),
            CurrentURIMetaData=stream_didl(title),
        )
        await self._call(host, AVT, "Play", InstanceID=0, Speed=1)

    async def stop(self) -> None:
        host = await self._coord()
        try:
            await self._call(host, AVT, "Stop", InstanceID=0)
        except SonosError as err:
            # 701 = transition not available (already stopped)
            if "701" not in str(err):
                raise

    async def transport(self) -> tuple[str, str]:
        """Return (state, current_uri), e.g. ("PLAYING", "x-rincon-mp3radio://...")."""
        host = await self._coord()
        info = await self._call(host, AVT, "GetTransportInfo", InstanceID=0)
        media = await self._call(host, AVT, "GetMediaInfo", InstanceID=0)
        return info.get("CurrentTransportState", ""), media.get("CurrentURI", "")

    async def get_group_volume(self) -> int:
        host = await self._coord()
        out = await self._call(host, GRC, "GetGroupVolume", InstanceID=0)
        return int(out.get("CurrentVolume", "0") or 0)

    async def set_group_volume(self, volume: int) -> None:
        host = await self._coord()
        # Sonos computes per-speaker ratios from a snapshot (same as SoCo does)
        await self._call(host, GRC, "SnapshotGroupVolume", InstanceID=0)
        await self._call(
            host, GRC, "SetGroupVolume", InstanceID=0, DesiredVolume=max(0, min(100, volume))
        )
