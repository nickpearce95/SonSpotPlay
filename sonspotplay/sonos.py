"""
Minimal Sonos UPnP control (port 1400), proven on the Kitchen Play:1 pair.

Only what the bridge needs: find the speakers on the network (SSDP), find the
room's group coordinator, load and play an ``x-rincon-mp3radio://`` stream, stop,
read transport state and current URI, and get/set the group volume.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import socket
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse

import aiohttp

from .logs import duration

LOG = logging.getLogger(__name__)

# a speaker's reply is a few KB (the topology maybe 100 KB); refuse anything huge
MAX_SOAP_BYTES = 2 * 1024 * 1024


def lan_ip(host: str | None) -> str | None:
    """Speakers report IP addresses on the local network; refuse anything else (names,
    public or multicast addresses), so a fake reply can't point the bridge elsewhere."""
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return None
    if ip.is_multicast or ip.is_unspecified or not (ip.is_private or ip.is_link_local):
        return None
    return str(ip)

def host_of(url: str) -> str | None:
    """The LAN IP in a speaker URL, or None (malformed URLs included: "http://[x")."""
    try:
        return lan_ip(urlparse(url).hostname)
    except ValueError:
        return None

AVT = ("/MediaRenderer/AVTransport/Control", "urn:schemas-upnp-org:service:AVTransport:1")
GRC = (
    "/MediaRenderer/GroupRenderingControl/Control",
    "urn:schemas-upnp-org:service:GroupRenderingControl:1",
)
ZGT = ("/ZoneGroupTopology/Control", "urn:schemas-upnp-org:service:ZoneGroupTopology:1")


SSDP_ADDR = ("239.255.255.250", 1900)
SONOS_ST = "urn:schemas-upnp-org:device:ZonePlayer:1"
SSDP_SEARCH = (
    "M-SEARCH * HTTP/1.1\r\n"
    "HOST: 239.255.255.250:1900\r\n"
    'MAN: "ssdp:discover"\r\n'
    "MX: 1\r\n"
    f"ST: {SONOS_ST}\r\n\r\n"
).encode()
# don't flood the network with searches while the speakers are unreachable
DISCOVERY_INTERVAL = 60.0
SLOW_CALL = 2.0  # seconds; slower replies are logged (Wi-Fi trouble shows up here first)
# speaker attributes from the topology worth logging, with short labels
SPEAKER_DETAILS = {
    "SoftwareVersion": "sw",
    "SWGen": "gen",
    "BootSeq": "boot",
    "WirelessMode": "wireless_mode",
    "BehindWifiExtender": "extender",
    "WifiEnabled": "wifi",
    "EthLink": "wired",
    "ChannelFreq": "channel",
}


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
                host = host_of(member.get("Location", ""))
                if host:
                    return Coordinator(host=host, uuid=coord_uuid, room=member.get("ZoneName", ""))
    return None


@dataclass
class Speaker:
    uuid: str
    room: str
    host: str
    group: str
    coordinator: bool
    hidden: bool
    details: dict[str, str] = field(default_factory=dict)

    def describe(self) -> str:
        parts = [f"{self.room} {self.host}"]
        if self.coordinator:
            parts.append("(group coordinator)")
        if self.hidden:
            parts.append("(hidden: second speaker of a pair or a satellite)")
        parts += [f"{k}={v}" for k, v in self.details.items()]
        return " ".join(parts)


def household(zone_group_state_xml: str) -> tuple[dict[str, Speaker], list[str]]:
    """Every speaker in the topology by UUID, plus speakers Sonos reports as vanished."""
    root = ET.fromstring(zone_group_state_xml)
    speakers: dict[str, Speaker] = {}
    for group in root.iter("ZoneGroup"):
        coord = group.get("Coordinator", "")
        members = [el for el in group.iter() if el.tag in ("ZoneGroupMember", "Satellite")]
        for member in members:
            uuid = member.get("UUID", "")
            if not uuid:
                continue
            details = {
                label: member.get(attr, "")
                for attr, label in SPEAKER_DETAILS.items()
                if member.get(attr) not in (None, "")
            }
            speakers[uuid] = Speaker(
                uuid=uuid,
                room=member.get("ZoneName", "?"),
                host=host_of(member.get("Location", "")) or "?",
                group=group.get("ID", ""),
                coordinator=uuid == coord,
                hidden=member.get("Invisible") == "1" or member.tag == "Satellite",
                details=details,
            )
    vanished = []
    for parent in root.iter("VanishedDevices"):
        for dev in parent:
            reason = dev.get("Reason")
            vanished.append(f"{dev.get('ZoneName', dev.get('UUID', '?'))}"
                            + (f" ({reason})" if reason else ""))
    return speakers, vanished


def group_rooms(speakers: dict[str, Speaker], room: str) -> list[str]:
    """The rooms grouped with ``room``, coordinator first, with software versions."""
    ours = next((s for s in speakers.values() if s.room.casefold() == room.casefold()), None)
    if ours is None:
        return []
    members = sorted(
        (s for s in speakers.values() if s.group == ours.group and not s.hidden),
        key=lambda s: (not s.coordinator, s.room),
    )
    out = []
    for s in members:
        notes = (["coordinator"] if s.coordinator else []) + (
            [f"sw {s.details['sw']}"] if "sw" in s.details else []
        )
        out.append(s.room + (f" ({', '.join(notes)})" if notes else ""))
    return out


def parse_ssdp_response(data: bytes) -> str | None:
    """Return the speaker's IP from an SSDP search reply, or None if it isn't a Sonos one."""
    lines = data.decode("latin-1").split("\r\n")
    if not lines or not lines[0].startswith("HTTP/1.1 200"):
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        key, sep, value = line.partition(":")
        if sep:
            headers[key.strip().lower()] = value.strip()
    if headers.get("st", "").lower() != SONOS_ST.lower():
        return None
    return host_of(headers.get("location", ""))


class _SsdpCollector(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.hosts: dict[str, None] = {}

    def datagram_received(self, data: bytes, addr) -> None:
        host = parse_ssdp_response(data)
        # a real speaker reports its own address; a reply naming another host is fake
        if host and host == addr[0]:
            self.hosts[host] = None
        elif host:
            LOG.warning("Ignored a speaker search reply from %s naming %s", addr[0], host)

    def error_received(self, exc: Exception) -> None:
        LOG.debug("SSDP error: %s", exc)


async def discover_speakers(timeout: float = 2.0) -> list[str]:
    """
    Ask the network for Sonos speakers (SSDP) and return their IPs.

    Mesh routers can drop multicast between access points, so this may miss
    speakers; ``seed_hosts`` stays available as a fallback.
    """
    loop = asyncio.get_running_loop()
    try:
        transport, proto = await loop.create_datagram_endpoint(
            _SsdpCollector, local_addr=("0.0.0.0", 0), family=socket.AF_INET
        )
    except OSError as err:
        LOG.warning("Speaker search failed: %s", err)
        return []
    try:
        sock = transport.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        # UDP can be lost: ask twice
        for _ in range(2):
            transport.sendto(SSDP_SEARCH, SSDP_ADDR)
            await asyncio.sleep(timeout / 2)
    except OSError as err:
        LOG.warning("Speaker search failed: %s", err)
    finally:
        transport.close()
    return list(proto.hosts)


def topology_hosts(zone_group_state_xml: str) -> list[str]:
    """Every speaker IP in the household's topology (to fall back on if one moves)."""
    root = ET.fromstring(zone_group_state_xml)
    hosts = (host_of(m.get("Location", ""))
             for m in root.iter("ZoneGroupMember"))
    return list(dict.fromkeys(h for h in hosts if h))


async def _read_capped(resp: aiohttp.ClientResponse, action: str, host: str) -> str:
    if (resp.content_length or 0) > MAX_SOAP_BYTES:
        raise SonosError(f"{action} reply from {host} too large")
    chunks, size = [], 0
    async for chunk in resp.content.iter_chunked(65536):
        size += len(chunk)
        if size > MAX_SOAP_BYTES:
            raise SonosError(f"{action} reply from {host} too large")
        chunks.append(chunk)
    return b"".join(chunks).decode(resp.charset or "utf-8", errors="replace")


class SonosController:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        room: str,
        seed_hosts: list[str],
        port: int = 1400,
        discover: Callable[[], Awaitable[list[str]]] | None = discover_speakers,
    ) -> None:
        self.session = session
        self.port = port
        self.room = room
        self.seed_hosts = list(seed_hosts)
        self.discover = discover
        # every speaker seen in the last topology read, so a moved IP isn't fatal
        self.known_hosts: list[str] = []
        self.coordinator: Coordinator | None = None
        self.last_ok: float | None = None
        self._last_discovery: float | None = None
        self.speakers: dict[str, Speaker] | None = None
        self._vanished: list[str] = []
        self._group: list[str] | None = None
        self._fail_since: float | None = None
        self._fail_count = 0

    async def _call(self, host: str, service: tuple[str, str], action: str, **args) -> dict:
        path, service_type = service
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"{service_type}#{action}"',
        }
        url = f"http://{host}:{self.port}{path}"
        started = time.monotonic()
        try:
            async with self.session.post(
                url,
                data=soap_envelope(service_type, action, args),
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                text = await _read_capped(resp, action, host)
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            self._failed()
            reason = str(err) or type(err).__name__
            raise SonosError(f"{action} to {host} failed: {reason}") from err
        took = time.monotonic() - started
        try:
            result = parse_soap_response(text)
        except SonosError as err:
            # the speaker answered, so the network is fine; the command was refused
            self._answered()
            LOG.debug("%s on %s refused in %.2fs: %s", action, host, took, err)
            raise SonosError(f"{action} on {host}: {err}") from err
        except ET.ParseError as err:
            # something answered, but not with SOAP (a half-booted speaker, a proxy page)
            self._answered()
            raise SonosError(f"{action} on {host}: unreadable reply") from err
        self._answered()
        if took > SLOW_CALL:
            LOG.warning("Slow reply: %s on %s took %.1fs", action, host, took)
        else:
            LOG.debug("%s on %s ok in %.2fs", action, host, took)
        self.last_ok = time.time()
        return result

    def _failed(self) -> None:
        if self._fail_since is None:
            self._fail_since = time.monotonic()
        self._fail_count += 1

    def _answered(self) -> None:
        if self._fail_since is not None:
            LOG.info(
                "Speakers answering again after %d failed call(s) over %s",
                self._fail_count, duration(time.monotonic() - self._fail_since),
            )
        self._fail_since = None
        self._fail_count = 0

    def room_for_host(self, host: str) -> str | None:
        """Room name of the speaker at ``host`` (from the last topology read)."""
        for speaker in (self.speakers or {}).values():
            if speaker.host == host:
                return speaker.room + (" (hidden)" if speaker.hidden else "")
        return None

    def note_topology(self, state: str) -> None:
        """Log the household on first sight, then only what changed."""
        try:
            speakers, vanished = household(state)
        except ET.ParseError:
            return
        old = self.speakers
        if old is None:
            LOG.info("Sonos household: %d speaker(s)", len(speakers))
            for speaker in speakers.values():
                LOG.info("  %s", speaker.describe())
        else:
            for uuid, sp in speakers.items():
                prev = old.get(uuid)
                if prev is None:
                    LOG.info("Speaker appeared: %s", sp.describe())
                    continue
                if prev.host != sp.host:
                    LOG.warning("Speaker %s changed IP: %s -> %s", sp.room, prev.host, sp.host)
                if prev.room != sp.room:
                    LOG.info("Speaker %s renamed to %s", prev.room, sp.room)
                for key in sp.details.keys() | prev.details.keys():
                    before, after = prev.details.get(key), sp.details.get(key)
                    if before == after:
                        continue
                    if key == "boot":
                        LOG.warning(
                            "Speaker %s (%s) restarted or reconnected (boot count %s -> %s)",
                            sp.room, sp.host, before, after,
                        )
                    else:
                        LOG.info("Speaker %s (%s) %s: %s -> %s", sp.room, sp.host, key, before, after)
            for uuid in old.keys() - speakers.keys():
                LOG.warning("Speaker gone from the topology: %s", old[uuid].describe())
        if vanished != self._vanished:
            if vanished:
                LOG.warning("Sonos lists vanished speakers: %s", ", ".join(vanished))
            elif self._vanished:
                LOG.info("No vanished speakers any more")
            self._vanished = vanished
        group = group_rooms(speakers, self.room)
        if group != self._group:
            if not group:
                LOG.warning("Room %r is not in the Sonos topology", self.room)
            elif len(group) == 1:
                LOG.info("%s is playing on its own: %s", self.room, group[0])
            else:
                LOG.info("%s is grouped: %s", self.room, " + ".join(group))
            self._group = group
        self.speakers = speakers

    async def refresh_coordinator(self) -> Coordinator:
        """
        Find the room's group coordinator.

        Tries, in order: the last coordinator, the configured ``seed_hosts``, every
        speaker seen last time, and finally a network search (at most once a minute).
        """
        hosts = ([self.coordinator.host] if self.coordinator else []) + self.seed_hosts
        hosts += self.known_hosts
        tried: set[str] = set()
        coord = await self._try_hosts(hosts, tried)
        if isinstance(coord, Coordinator):
            return coord
        last_err = coord
        if self.discover is not None and self._discovery_due():
            self._last_discovery = time.monotonic()
            found = await self.discover()
            if found:
                LOG.info("Speaker search found %d: %s", len(found), ", ".join(found))
            else:
                LOG.warning(
                    "Speaker search found nothing (the router may block multicast "
                    "between access points); set sonos.seed_hosts to a speaker IP"
                )
            coord = await self._try_hosts(found, tried)
            if isinstance(coord, Coordinator):
                return coord
            last_err = coord or last_err
        if last_err is None:
            last_err = SonosError("no speakers found; set sonos.seed_hosts")
        raise SonosError(f"cannot find coordinator: {last_err}")

    def _discovery_due(self) -> bool:
        return (
            self._last_discovery is None
            or time.monotonic() - self._last_discovery >= DISCOVERY_INTERVAL
        )

    async def _try_hosts(
        self, hosts: list[str], tried: set[str]
    ) -> Coordinator | Exception | None:
        last_err: Exception | None = None
        for host in dict.fromkeys(hosts):
            if host in tried:
                continue
            tried.add(host)
            try:
                out = await self._call(host, ZGT, "GetZoneGroupState")
                state = out.get("ZoneGroupState", "")
                coord = find_coordinator(state, self.room)
                if coord is None:
                    raise SonosError(f"room {self.room!r} not found in topology")
                self.known_hosts = topology_hosts(state)
                self.note_topology(state)
                if self.coordinator is None or coord.host != self.coordinator.host:
                    LOG.info(
                        "Commands for %s go to %s (%s), asked via %s",
                        self.room, coord.host, coord.room, host,
                    )
                self.coordinator = coord
                return coord
            except (SonosError, ET.ParseError) as err:
                LOG.debug("Topology from %s failed: %s", host, err)
                last_err = err
        return last_err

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
        LOG.info("Asking %s (%s) to play %s", host, self.room_for_host(host) or "?", http_url)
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
