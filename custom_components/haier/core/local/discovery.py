"""Haier UDISCOVERY_UWT (UDP 7083) LAN appliance discovery."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterable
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
    """Build the 77-byte UDISCOVERY_UWT UDP :7083 search datagram."""
    payload = bytearray(56)
    payload[0x10:0x15] = b"2.0.0"
    payload[0x18:0x26] = b"UDISCOVERY_SDK"
    return (
        _UDISC_MAGIC
        + struct.pack(">I", _UDISC_CMD_SEARCH)
        + b"\x00" * 8
        + struct.pack(">I", len(payload))
        + bytes(payload)
    )


def parse_udiscovery_reply(data: bytes, source_host: str = "") -> UDiscoveryInfo | None:
    """Parse a UDISCOVERY_UWT UDP :7083 reply, or return ``None`` if invalid."""
    if len(data) < 0x49 or data[:5] != _UDISC_MAGIC:
        return None
    (cmd,) = struct.unpack_from(">I", data, 5)
    if cmd != _UDISC_CMD_INFO:
        return None

    tlvs: dict[int, bytes] = {}
    (count,) = struct.unpack_from(">I", data, 0x45)
    pos = 0x49
    for _ in range(min(count, 32)):
        if pos + 2 > len(data):
            break
        kind, length = data[pos], data[pos + 1]
        if kind == 0:
            break
        val = data[pos + 2 : pos + 2 + length]
        if len(val) < length:
            break
        tlvs.setdefault(kind, val)
        pos += 2 + length

    dev_id = _ascii_field(data, 0x15, 0x25)
    if not dev_id and 0x01 in tlvs:
        dev_id = tlvs[0x01].split(b"\x00", 1)[0].decode("ascii", "replace").strip()
    if not dev_id:
        return None

    cloud_state: int | None = None
    if 0x03 in tlvs and len(tlvs[0x03]) == 4:
        (cloud_state,) = struct.unpack(">I", tlvs[0x03])

    uplus_id = data[0x25:0x45].hex()
    embedded_host = _ascii_field(data, 0xE5, 0xF5)
    host = _select_valid_host(embedded_host, source_host)
    port = struct.unpack_from(">H", data, 0xF5)[0] if len(data) >= 0xF7 else USS_PORT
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

    class _Proto(asyncio.DatagramProtocol):
        def __init__(self, fut: asyncio.Future[UDiscoveryInfo | None]) -> None:
            self._fut = fut

        def datagram_received(self, data: bytes, addr: Any) -> None:
            if self._fut.done():
                return
            src = str(addr[0]) if isinstance(addr, tuple) and addr else target_ip
            if src != target_ip:
                return
            info = parse_udiscovery_reply(data, source_host=src)
            if info is not None and info.device_id:
                self._fut.set_result(info)

        def error_received(self, _exc: Exception) -> None:
            pass

        def connection_lost(self, _exc: Exception | None) -> None:
            if not self._fut.done():
                self._fut.set_result(None)

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[UDiscoveryInfo | None] = loop.create_future()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _Proto(fut),
        local_addr=("0.0.0.0", 0),
        family=socket.AF_INET,
    )
    query = build_udiscovery_query()
    attempts = max(1, int(retries))
    total_timeout = max(0.1, float(timeout))
    per_try = total_timeout / attempts
    try:
        for idx in range(attempts):
            transport.sendto(query, (target_ip, port))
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
    port: int = UDISCOVERY_PORT,
    retries: int = 2,
) -> dict[str, UDiscoveryInfo]:
    """Discover Haier appliances via UDP 7083 broadcast and optional unicast hosts."""
    found: dict[str, UDiscoveryInfo] = {}
    unique_hosts = list(dict.fromkeys(h.strip() for h in extra_hosts if h and h.strip()))
    unique_bcasts = list(dict.fromkeys(b.strip() for b in broadcast_addrs if b and b.strip()))
    if not unique_bcasts:
        unique_bcasts = ["255.255.255.255"]

    class _BroadcastProto(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: Any) -> None:
            src = str(addr[0]) if isinstance(addr, tuple) and addr else ""
            info = parse_udiscovery_reply(data, source_host=src)
            if info is not None and info.device_id:
                found[normalize_device_id_str(info.device_id)] = info

        def error_received(self, _exc: Exception) -> None:
            pass

        def connection_lost(self, _exc: Exception | None) -> None:
            pass

    async def _run_broadcast() -> None:
        loop = asyncio.get_running_loop()
        transport = None
        query = build_udiscovery_query()
        attempts = max(1, int(retries))
        total_timeout = max(0.2, float(timeout))
        step_sleep = total_timeout / attempts
        try:
            transport, _ = await loop.create_datagram_endpoint(
                _BroadcastProto,
                local_addr=("0.0.0.0", 0),
                family=socket.AF_INET,
                allow_broadcast=True,
            )
            for _ in range(attempts):
                for bcast in unique_bcasts:
                    try:
                        transport.sendto(query, (bcast, port))
                    except OSError as err:
                        _LOGGER.debug("UDP 7083 broadcast send to %s failed: %s", bcast, err)
                await asyncio.sleep(step_sleep)
        except OSError as err:
            _LOGGER.debug("UDP 7083 broadcast socket failed: %s", err)
        finally:
            if transport is not None:
                transport.close()

    async def _probe_one(host: str) -> None:
        try:
            info = await async_udiscovery_query(
                host, port=port, timeout=timeout, retries=retries
            )
        except OSError as err:
            _LOGGER.debug("UDP 7083 unicast query to %s failed: %s", host, err)
            return
        if info is not None and info.device_id:
            found[normalize_device_id_str(info.device_id)] = info

    tasks: list[Awaitable[Any]] = [_run_broadcast()]
    tasks.extend(_probe_one(h) for h in unique_hosts)
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for res in results:
        if isinstance(res, asyncio.CancelledError):
            raise res
        if isinstance(res, Exception):
            _LOGGER.debug("UDISCOVERY task error: %s", res)
    return found
