"""Haier UDISCOVERY_UWT (UDP 7083) LAN appliance discovery."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import contextlib
from dataclasses import dataclass
import ipaddress
import logging
import socket
import struct
from typing import Any

from .protocol import USS_PORT, normalize_device_id_str

_LOGGER = logging.getLogger(__name__)

UDISCOVERY_PORT = 7083
_UDISC_MAGIC = b"Haier"
_UDISC_CMD_SEARCH = 0x6915
_UDISC_CMD_INFO = 0x684D
_U32_STRUCT = struct.Struct(">I")
_U16_STRUCT = struct.Struct(">H")


def _build_udiscovery_packet() -> bytes:
    payload = bytearray(56)
    payload[0x10:0x15] = b"2.0.0"
    payload[0x18:0x26] = b"UDISCOVERY_SDK"
    return (
        _UDISC_MAGIC
        + _U32_STRUCT.pack(_UDISC_CMD_SEARCH)
        + b"\x00" * 8
        + _U32_STRUCT.pack(len(payload))
        + bytes(payload)
    )


_UDISC_QUERY_PACKET = _build_udiscovery_packet()


@dataclass(frozen=True, slots=True)
class UDiscoveryInfo:
    """Decoded UDISCOVERY_UWT UDP :7083 reply."""

    device_id: str
    host: str
    uplus_id: str = ""
    port: int = USS_PORT
    sdk_version: str = ""
    firmware: tuple[str, ...] = ()
    protocol_tag: str = ""
    cloud_state: int | None = None


class _UnicastProto(asyncio.DatagramProtocol):
    __slots__ = ("_fut", "_target_ip")

    def __init__(self, fut: asyncio.Future[UDiscoveryInfo | None], target_ip: str) -> None:
        self._fut = fut
        self._target_ip = target_ip

    def datagram_received(self, data: bytes, addr: Any) -> None:
        if self._fut.done():
            return
        src = str(addr[0]) if isinstance(addr, tuple) and addr else self._target_ip
        if src != self._target_ip:
            return
        info = parse_udiscovery_reply(data, source_host=src)
        if info is not None and info.device_id:
            self._fut.set_result(info)

    def error_received(self, _exc: Exception) -> None:
        pass

    def connection_lost(self, _exc: Exception | None) -> None:
        if not self._fut.done():
            self._fut.set_result(None)


class _DiscoverProto(asyncio.DatagramProtocol):
    __slots__ = ("_found", "_expected", "_all_found")

    def __init__(
        self,
        found: dict[str, UDiscoveryInfo],
        expected: frozenset[str],
        all_found: asyncio.Event | None,
    ) -> None:
        self._found = found
        self._expected = expected
        self._all_found = all_found

    def datagram_received(self, data: bytes, addr: Any) -> None:
        src = str(addr[0]) if isinstance(addr, tuple) and addr else ""
        info = parse_udiscovery_reply(data, source_host=src)
        if info is not None and info.device_id:
            norm = normalize_device_id_str(info.device_id)
            self._found[norm] = info
            if (
                self._all_found is not None
                and not self._all_found.is_set()
                and self._expected.issubset(self._found)
            ):
                self._all_found.set()

    def error_received(self, _exc: Exception) -> None:
        pass

    def connection_lost(self, _exc: Exception | None) -> None:
        pass


def _ascii_field(buf: bytes, start: int, end: int) -> str:
    if len(buf) < end:
        return ""
    return buf[start:end].split(b"\x00", 1)[0].decode("ascii", "replace").strip()


def _is_loopback_ip(host: str) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.strip().lower() == "localhost"


def _select_valid_host(embedded_host: str, source_host: str) -> str:
    if embedded_host:
        try:
            ip = ipaddress.IPv4Address(embedded_host)
            if (
                not ip.is_unspecified
                and not ip.is_multicast
                and (not ip.is_loopback or _is_loopback_ip(source_host))
            ):
                return str(ip)
        except ValueError:
            pass
    return source_host.strip()


def build_udiscovery_query() -> bytes:
    """Return the pre-built 77-byte UDISCOVERY_UWT UDP :7083 search datagram."""
    return _UDISC_QUERY_PACKET


def parse_udiscovery_reply(data: bytes, source_host: str = "") -> UDiscoveryInfo | None:
    """Parse a UDISCOVERY_UWT UDP :7083 reply, or return ``None`` if invalid."""
    if len(data) < 0x49 or data[:5] != _UDISC_MAGIC:
        return None
    (cmd,) = _U32_STRUCT.unpack_from(data, 5)
    if cmd != _UDISC_CMD_INFO:
        return None

    dev_id = _ascii_field(data, 0x15, 0x25)
    tlv_dev_id = ""
    cloud_state: int | None = None
    (count,) = _U32_STRUCT.unpack_from(data, 0x45)
    pos = 0x49
    for _ in range(min(count, 32)):
        if pos + 2 > len(data):
            break
        kind, length = data[pos], data[pos + 1]
        if kind == 0:
            break
        end = pos + 2 + length
        if end > len(data):
            break
        if kind == 0x01 and not dev_id and not tlv_dev_id:
            tlv_dev_id = data[pos + 2 : end].split(b"\x00", 1)[0].decode("ascii", "replace").strip()
        elif kind == 0x03 and cloud_state is None and length == 4:
            (cloud_state,) = _U32_STRUCT.unpack_from(data, pos + 2)
        pos = end

    if not dev_id:
        dev_id = tlv_dev_id
    if not dev_id:
        return None

    uplus_id = data[0x25:0x45].hex()
    embedded_host = _ascii_field(data, 0xE5, 0xF5)
    host = _select_valid_host(embedded_host, source_host)
    port = _U16_STRUCT.unpack_from(data, 0xF5)[0] if len(data) >= 0xF7 else USS_PORT
    sdk_ver = _ascii_field(data, 0xFD, 0x102)
    fw = tuple(
        s for s in (_ascii_field(data, 0x105, 0x10D), _ascii_field(data, 0x10D, 0x115)) if s
    )
    proto_tag = _ascii_field(data, 0x115, 0x135)
    return UDiscoveryInfo(
        device_id=dev_id,
        host=host,
        uplus_id=uplus_id,
        port=port or USS_PORT,
        sdk_version=sdk_ver,
        firmware=fw,
        protocol_tag=proto_tag,
        cloud_state=cloud_state,
    )


async def _resolve_ipv4(host: str, port: int) -> str | None:
    clean = host.strip()
    if not clean:
        return None
    try:
        return str(ipaddress.IPv4Address(clean))
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(
            clean, port, family=socket.AF_INET, type=socket.SOCK_DGRAM
        )
    except OSError as err:
        _LOGGER.debug("Failed to resolve Haier host %s to IPv4: %s", clean, err)
        return None
    for info in infos:
        sockaddr = info[4]
        if sockaddr and sockaddr[0]:
            return str(sockaddr[0])
    return None


async def async_udiscovery_query(
    host: str,
    *,
    port: int = UDISCOVERY_PORT,
    timeout: float = 2.0,
    retries: int = 2,
) -> UDiscoveryInfo | None:
    """Send a read-only UDISCOVERY_UWT unicast query on UDP 7083 using an unconnected socket."""
    target_ip = await _resolve_ipv4(host, port)
    if target_ip is None:
        return None

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[UDiscoveryInfo | None] = loop.create_future()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _UnicastProto(fut, target_ip),
        local_addr=("0.0.0.0", 0),
        family=socket.AF_INET,
    )
    attempts = max(1, int(retries))
    total_timeout = max(0.1, float(timeout))
    per_try = total_timeout / attempts
    try:
        for idx in range(attempts):
            transport.sendto(_UDISC_QUERY_PACKET, (target_ip, port))
            wait_s = per_try if idx < attempts - 1 else max(0.05, total_timeout - per_try * idx)
            done, _ = await asyncio.wait({fut}, timeout=wait_s)
            if done:
                return fut.result()
        return None
    except asyncio.CancelledError:
        raise
    finally:
        transport.close()


async def async_udiscovery_discover(
    *,
    timeout: float = 2.5,
    extra_hosts: Iterable[str] = (),
    broadcast_addrs: Iterable[str] = ("255.255.255.255",),
    expected_device_ids: Iterable[str] | None = None,
    port: int = UDISCOVERY_PORT,
    retries: int = 2,
) -> dict[str, UDiscoveryInfo]:
    """Discover Haier appliances via single-socket UDP 7083 broadcast and optional unicast hosts."""
    found: dict[str, UDiscoveryInfo] = {}
    unique_hosts = list(dict.fromkeys(h.strip() for h in extra_hosts if h and h.strip()))
    unique_bcasts = list(dict.fromkeys(b.strip() for b in broadcast_addrs if b and b.strip()))
    if not unique_bcasts:
        unique_bcasts = ["255.255.255.255"]
    expected = (
        frozenset(normalize_device_id_str(d) for d in expected_device_ids if d)
        if expected_device_ids is not None
        else frozenset()
    )
    all_found = asyncio.Event() if expected else None

    resolved_unicast: list[str] = []
    if unique_hosts:
        resolved = await asyncio.gather(*(_resolve_ipv4(h, port) for h in unique_hosts))
        resolved_unicast = [ip for ip in resolved if ip is not None]

    targets = list(dict.fromkeys([*unique_bcasts, *resolved_unicast]))
    loop = asyncio.get_running_loop()
    transport = None
    allow_bcast = True
    try:
        try:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _DiscoverProto(found, expected, all_found),
                local_addr=("0.0.0.0", 0),
                family=socket.AF_INET,
                allow_broadcast=True,
            )
        except OSError as err:
            _LOGGER.debug("UDP 7083 broadcast socket failed (%s); falling back to unicast", err)
            allow_bcast = False
            if not resolved_unicast:
                return found
            targets = list(dict.fromkeys(resolved_unicast))
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _DiscoverProto(found, expected, all_found),
                local_addr=("0.0.0.0", 0),
                family=socket.AF_INET,
                allow_broadcast=False,
            )

        attempts = max(1, int(retries))
        total_timeout = max(0.2, float(timeout))
        step_sleep = total_timeout / attempts
        for idx in range(attempts):
            if all_found is not None and all_found.is_set():
                break
            send_list = targets if allow_bcast else resolved_unicast
            for target_ip in send_list:
                try:
                    transport.sendto(_UDISC_QUERY_PACKET, (target_ip, port))
                except OSError as err:
                    _LOGGER.debug("UDP 7083 send to %s failed: %s", target_ip, err)
            wait_s = step_sleep if idx < attempts - 1 else max(0.05, total_timeout - step_sleep * idx)
            if all_found is not None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(all_found.wait(), timeout=wait_s)
                if all_found.is_set():
                    break
            else:
                await asyncio.sleep(wait_s)
    except asyncio.CancelledError:
        raise
    except OSError as err:
        _LOGGER.debug("UDP 7083 discovery socket error: %s", err)
    finally:
        if transport is not None:
            transport.close()
    return found
