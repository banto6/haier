"""Haier uSS v2 (TCP 56800), UDISCOVERY_UWT (UDP 7083), and China localKey client.

Clean-room implementation of Haier's local LAN appliance protocol with zero
Home Assistant runtime dependencies (stdlib + ``cryptography`` only).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Iterable
import contextlib
from dataclasses import dataclass
import functools
import hashlib
import inspect
import json
import logging
import random
import secrets
import socket
import ssl
import struct
import time
from typing import Any
import zlib

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

USS_PORT = 56800
UDISCOVERY_PORT = 7083

INFO_HELLO = 0
INFO_HELLO_RESP = 1
INFO_HELLO_DONE = 2
INFO_HELLO_DONE_RESP = 3
INFO_HEARTBEAT = 4
INFO_HEARTBEAT_RESP = 5
INFO_BIZ = 0x64

USS_CODE_BASE = 0xEA60
TYPE_BYTE_V2 = 0x01
FLAG_BIZ_ENCRYPTED = 1

EPP_HEAD = b"\xff\xff"
EPP_FRAME_TYPE_CTRL = 0x01
EPP_FRAME_TYPE_REFUSED = 0x03
EPP_CMD_GET_ALL = b"\x4d\x01"
EPP_RPT_STATUS = b"\x6d\x01"
EPP_RPT_ALARM = b"\x0f\x5a"

CAE_OP_REQUEST = 0x2714
CAE_OP_REPORT = 0x2715

_ZERO_IV = b"\x00" * 16
_HDR_FMT = ">IHBBIHH"
_HDR_LEN = struct.calcsize(_HDR_FMT)
_MAX_USS_BUF = 65536
_UDISC_MAGIC = b"Haier"
_UDISC_CMD_SEARCH = 0x6915
_UDISC_CMD_INFO = 0x684D
_EPP_ESCAPE = b"\xff\x55"

CHINA_GW_HOST = "39.107.46.61"
CHINA_GW_PORT = 56262
CHINA_GW_SNI = "gw.haier.net"
CHINA_PACKAGE = "com.haier.uhome.uplus"
_GATEWAY_SALT = b"haier_sdk"

# Trust anchor for Haier's China uSDK MQTT gateway (gw.haier.net).
_CHINA_GW_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIC+zCCAmSgAwIBAgIJALAzf2S68LuUMA0GCSqGSIb3DQEBBAUAMF0xEzARBgNVBAoTCmhhaWVy
IHViaWMxEDAOBgNVBAcTB0JlaUppbmcxEDAOBgNVBAgTB0JlaUppbmcxCzAJBgNVBAYTAkNOMRUw
EwYDVQQDEwxndy5oYWllci5uZXQwHhcNMTQxMDMwMDUyMjQ5WhcNNDQxMDIyMDUyMjQ5WjBdMRMw
EQYDVQQKEwpoYWllciB1YmljMRAwDgYDVQQHEwdCZWlKaW5nMRAwDgYDVQQIEwdCZWlKaW5nMQsw
CQYDVQQGEwJDTjEVMBMGA1UEAxMMZ3cuaGFpZXIubmV0MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCB
iQKBgQDYumqy7zPpMwaCeZz3jORg7aRG3O0SjgVV0XII8v0uUAKUMWTgg4TkCp2CtLU3HcnN1R36
F7fOVtgscmIcqDYrfS8Q1Y5o2WL/j+GJkYvDWx+wZ0OfVCUDjs1sn9+iMD2up00R0XtQNrncj+fJ
OYlkCCFTaBi2aarYQHRM0jjWkwIDAQABo4HCMIG/MAwGA1UdEwQFMAMBAf8wHQYDVR0OBBYEFMai
7HidORmppPsFMPjtKAFHzb+4MIGPBgNVHSMEgYcwgYSAFMai7HidORmppPsFMPjtKAFHzb+4oWGk
XzBdMRMwEQYDVQQKEwpoYWllciB1YmljMRAwDgYDVQQHEwdCZWlKaW5nMRAwDgYDVQQIEwdCZWlK
aW5nMQswCQYDVQQGEwJDTjEVMBMGA1UEAxMMZ3cuaGFpZXIubmV0ggkAsDN/ZLrwu5QwDQYJKoZI
hvcNAQEEBQADgYEAIT0N0QE+YWg6KcEBm3f8T3+EvnzUM+zdojTLUf3lXGhs5RG5RPh8DF/nlYQk
VbUbiP++/dVpewi1ubCdFGlpPA13krct3LhlTDAcypvjwIaWqiN6ugui3M36ue+VSmHCkxdm6bVP
B0EuvUqKTc8+eqe/1SDk2RoOQR67Y4PeH60=
-----END CERTIFICATE-----"""


class HaierLocalProtocolError(Exception):
    """Malformed frame, invalid crypto/MAC, or unexpected uSS reply."""


class LocalKeyRotatedError(HaierLocalProtocolError):
    """Appliance reported a different localKey version than the held key."""

    def __init__(self, device_version: int, held_version: int) -> None:
        super().__init__(
            f"haier localKey rotated on device (device v{device_version} != held v{held_version})"
        )
        self.device_version = device_version
        self.held_version = held_version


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


@dataclass(frozen=True, slots=True)
class UssMessage:
    """Decoded Haier uSS transport message."""

    info_type: int
    info_code: int
    type_byte: int
    flag: int
    sn: int
    session: int
    payload: bytes


def _ascii_field(buf: bytes, start: int, end: int) -> str:
    if len(buf) < end:
        return ""
    return buf[start:end].split(b"\x00", 1)[0].decode("ascii", "replace").strip()


def normalize_device_id_str(device_id: str) -> str:
    """Normalize device ID / MAC into uppercase hex without separators."""
    return device_id.replace(":", "").replace("-", "").strip().upper()


def normalize_device_id(device_id: str) -> bytes:
    """Encode normalized device ID into a 32-byte null-padded ASCII field."""
    clean = normalize_device_id_str(device_id)
    if not clean:
        raise HaierLocalProtocolError("haier uSS requires device_id/mac")
    raw = clean.encode("ascii")
    if len(raw) > 32:
        raise HaierLocalProtocolError("device_id exceeds 32 bytes")
    return raw.ljust(32, b"\x00")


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

    cloud_state: int | None = None
    if 0x03 in tlvs and len(tlvs[0x03]) == 4:
        (cloud_state,) = struct.unpack(">I", tlvs[0x03])

    uplus_id = data[0x25:0x45].hex()
    host = _ascii_field(data, 0xE5, 0xF5)
    if (not host or host == "0.0.0.0") and source_host:
        host = source_host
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


async def async_udiscovery_query(
    host: str, *, port: int = UDISCOVERY_PORT, timeout: float = 2.0
) -> UDiscoveryInfo | None:
    """Send a read-only UDISCOVERY_UWT unicast query on UDP 7083."""

    class _Proto(asyncio.DatagramProtocol):
        def __init__(self, fut: asyncio.Future[UDiscoveryInfo | None]) -> None:
            self._fut = fut

        def datagram_received(self, data: bytes, addr: Any) -> None:
            if not self._fut.done():
                src = addr[0] if isinstance(addr, tuple) and addr else host
                info = parse_udiscovery_reply(data, source_host=str(src))
                if info is not None:
                    self._fut.set_result(info)

        def error_received(self, _exc: Exception) -> None:
            if not self._fut.done():
                self._fut.set_result(None)

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[UDiscoveryInfo | None] = loop.create_future()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _Proto(fut), remote_addr=(host, port)
    )
    try:
        transport.sendto(build_udiscovery_query())
        return await asyncio.wait_for(fut, timeout=timeout)
    except TimeoutError:
        return None
    finally:
        transport.close()


async def async_udiscovery_discover(
    *,
    timeout: float = 2.5,
    extra_hosts: Iterable[str] = (),
    broadcast_addr: str = "255.255.255.255",
    port: int = UDISCOVERY_PORT,
) -> dict[str, UDiscoveryInfo]:
    """Discover Haier appliances via UDP 7083 broadcast and optional unicast hosts."""
    found: dict[str, UDiscoveryInfo] = {}
    unique_hosts = list(dict.fromkeys(h.strip() for h in extra_hosts if h and h.strip()))

    class _BroadcastProto(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: Any) -> None:
            src = addr[0] if isinstance(addr, tuple) and addr else ""
            info = parse_udiscovery_reply(data, source_host=str(src))
            if info is not None and info.device_id:
                found[normalize_device_id_str(info.device_id)] = info

        def error_received(self, _exc: Exception) -> None:
            pass

    async def _run_broadcast() -> None:
        loop = asyncio.get_running_loop()
        transport = None
        try:
            transport, _ = await loop.create_datagram_endpoint(
                _BroadcastProto,
                local_addr=("0.0.0.0", 0),
                allow_broadcast=True,
            )
            transport.sendto(build_udiscovery_query(), (broadcast_addr, port))
            await asyncio.sleep(max(0.1, float(timeout)))
        except OSError as err:
            _LOGGER.debug("UDP 7083 broadcast discovery failed: %s", err)
        finally:
            if transport is not None:
                transport.close()

    async def _probe_one(host: str) -> None:
        try:
            info = await async_udiscovery_query(host, port=port, timeout=timeout)
        except OSError as err:
            _LOGGER.debug("UDP 7083 unicast query to %s failed: %s", host, err)
            return
        if info is not None and info.device_id:
            found[normalize_device_id_str(info.device_id)] = info

    tasks: list[Awaitable[Any]] = [_run_broadcast()]
    tasks.extend(_probe_one(h) for h in unique_hosts)
    await asyncio.gather(*tasks, return_exceptions=True)
    return found


def encode_uss(
    info_type: int,
    sn: int,
    payload: bytes = b"",
    *,
    type_byte: int = TYPE_BYTE_V2,
    flag: int = 0,
    session: int = 0,
) -> bytes:
    """Encode a uSS message header and payload."""
    hdr = struct.pack(
        _HDR_FMT,
        USS_CODE_BASE + info_type,
        len(payload) + 0x0A,
        type_byte & 0xFF,
        flag & 0xFF,
        sn & 0xFFFFFFFF,
        0,
        session & 0xFFFF,
    )
    return hdr + payload


def decode_uss(buf: bytes) -> tuple[UssMessage, int]:
    """Decode one uSS message from *buf*, returning ``(message, bytes_consumed)``."""
    if len(buf) < _HDR_LEN:
        raise HaierLocalProtocolError("incomplete uSS frame")
    info_code, length, type_byte, flag, sn, _code2, session = struct.unpack_from(_HDR_FMT, buf, 0)
    if length < 0x0A or info_code < USS_CODE_BASE:
        raise HaierLocalProtocolError(f"invalid uSS header: code=0x{info_code:x} len={length}")
    total = 6 + length
    if len(buf) < total:
        raise HaierLocalProtocolError("incomplete uSS frame body")
    msg = UssMessage(
        info_type=info_code - USS_CODE_BASE,
        info_code=info_code,
        type_byte=type_byte,
        flag=flag,
        sn=sn,
        session=session,
        payload=buf[_HDR_LEN:total],
    )
    return msg, total


def hello_frame(device_id: str, *, sn: int = 1) -> bytes:
    """Build uSS v2 HELLO frame for *device_id*."""
    return encode_uss(INFO_HELLO, sn, normalize_device_id(device_id), type_byte=TYPE_BYTE_V2)


def parse_hello_resp(
    msg: UssMessage, *, expected_version: int | None = None
) -> tuple[int, int]:
    """Validate HELLO_RESP and return ``(session, localkey_version)``."""
    if msg.info_type != INFO_HELLO_RESP:
        raise HaierLocalProtocolError(f"unexpected uSS handshake reply 0x{msg.info_code:x}")
    if len(msg.payload) < 8:
        raise HaierLocalProtocolError("truncated uSS HELLO_RESP payload")
    status, version = struct.unpack_from(">II", msg.payload, 0)
    if status != 1:
        raise HaierLocalProtocolError(
            f"haier uSS rejected handshake (status={status}); check device_id/mac"
        )
    if expected_version is not None and version and version != expected_version:
        raise LocalKeyRotatedError(version, expected_version)
    return msg.session, version


@functools.lru_cache(maxsize=32)
def uss_aes_key(local_key: str) -> bytes:
    """Derive 16-byte uSS AES-128 key as MD5 of the 32-char ASCII hex *local_key*."""
    clean = local_key.strip()
    if not clean:
        raise HaierLocalProtocolError("haier uSS requires localKey")
    return hashlib.md5(clean.encode("ascii")).digest()


def _aes_cbc(key: bytes, data: bytes, *, decrypt: bool) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CBC(_ZERO_IV))
    op = cipher.decryptor() if decrypt else cipher.encryptor()
    return op.update(data) + op.finalize()


def destuff_epp(blob: bytes) -> bytes:
    """Unescape ``FF 55 -> FF`` inside any EPP frame carried by *blob*."""
    at = blob.find(EPP_HEAD)
    if at < 0:
        return blob
    body = blob[at + 2 :]
    if _EPP_ESCAPE not in body:
        return blob
    out = bytearray()
    i = 0
    while i < len(body):
        b = body[i]
        out.append(b)
        i += 1
        if b == 0xFF and i < len(body) and body[i] == 0x55:
            i += 1
    return blob[: at + 2] + bytes(out)


def stuff_epp(frame: bytes) -> bytes:
    """Escape ``FF -> FF 55`` after the leading ``FF FF`` delimiter of *frame*."""
    if not frame.startswith(EPP_HEAD):
        return frame
    out = bytearray(EPP_HEAD)
    for b in frame[2:]:
        out.append(b)
        if b == 0xFF:
            out.append(0x55)
    return bytes(out)


def biz_decrypt(ciphertext: bytes, local_key: str) -> tuple[int, bytes]:
    """Decrypt a uSS biz-data payload, verify integrity MD5, and return ``(biz_sn, body)``."""
    n = (len(ciphertext) // 16) * 16
    if n < 48:
        raise HaierLocalProtocolError("uSS biz ciphertext too short")
    pt = _aes_cbc(uss_aes_key(local_key), ciphertext[:n], decrypt=True)
    rawlen, sn = struct.unpack_from(">HI", pt, 0)
    datalen = rawlen - 0x28
    if not 0x28 < rawlen <= min(len(ciphertext) - 2, 0xE028) or 0x2A + datalen > len(pt):
        raise HaierLocalProtocolError(
            f"uSS biz decrypt bad rawlen={rawlen} (payload={len(ciphertext)}B); check localKey"
        )
    if hashlib.md5(pt[0x26 : 0x26 + datalen + 4]).digest() != pt[6:22]:
        raise HaierLocalProtocolError("uSS biz MD5 integrity check failed; wrong or stale localKey")
    return sn, destuff_epp(pt[0x2A : 0x2A + datalen])


def biz_encrypt(sn: int, data: bytes, local_key: str, *, pre4: bytes | None = None) -> bytes:
    """Encrypt an outbound biz-data payload with AES-128-CBC (IV=0) and 5-digit nonce trailer."""
    if pre4 is None:
        nonce5 = f"{random.randint(10000, 99999)}".encode("ascii")
    elif len(pre4) >= 5:
        nonce5 = pre4[:5]
    else:
        nonce5 = pre4 + f"{random.randint(0, 9)}".encode("ascii")
    pre4b = nonce5[:4]
    rawlen = 0x28 + len(data)
    pt = (
        struct.pack(">HI", rawlen, sn & 0xFFFFFFFF)
        + hashlib.md5(pre4b + data).digest()
        + b"\x00" * 16
        + pre4b
        + data
    )
    if len(pt) % 16:
        pt += b"\x00" * (16 - len(pt) % 16)
    return _aes_cbc(uss_aes_key(local_key), pt, decrypt=False) + nonce5


def build_epp_frame(frame_type: int, cmd: bytes, data: bytes = b"") -> bytes:
    """Build an EPP ``FF FF | len | 00*6 | type | cmd(2) | data | checksum`` frame."""
    if len(cmd) != 2:
        raise HaierLocalProtocolError("EPP cmd must be exactly 2 bytes")
    payload = b"\x00" * 6 + bytes([frame_type & 0xFF]) + cmd + data
    body = bytes([len(payload) + 1]) + payload
    checksum = (sum(body) + 0x55 * body.count(0xFF)) & 0xFF
    return EPP_HEAD + body + bytes([checksum])


def build_cae_op_request(epp_frame: bytes, device_id: str, counter: int = 1) -> bytes:
    """Wrap an EPP frame inside a CAE 0x2714 outbound request envelope."""
    wire = stuff_epp(epp_frame)
    return (
        struct.pack(">I", CAE_OP_REQUEST)
        + b"\x00" * 36
        + normalize_device_id(device_id)
        + struct.pack(">II", counter, len(wire))
        + wire
    )


def read_epp_field(data: bytes, start_word: int, start_bit: int, length: int) -> int | None:
    """Extract an unsigned bitfield from a 16-bit big-endian word array (1-based *start_word*)."""
    if start_word < 1 or length <= 0:
        return None
    high = start_word - start_bit // 16
    low = start_word - (start_bit + length - 1) // 16
    end = 2 * high
    if low < 1 or end > len(data):
        return None
    raw = int.from_bytes(data[2 * (low - 1) : end], "big")
    return (raw >> (start_bit % 16)) & ((1 << length) - 1)


def epp_frame_parts(blob: bytes) -> tuple[int, bytes, bytes] | None:
    """Extract ``(frame_type, cmd, data)`` from a decrypted CAE/EPP payload."""
    at = blob.find(EPP_HEAD)
    if at < 0 or len(blob) < at + 13:
        return None
    declared = blob[at + 2]
    end = at + 2 + declared  # byte immediately before checksum is end - 1
    if declared < 10 or end >= len(blob):
        data = blob[at + 12 : -1] if len(blob) > at + 13 else b""
    else:
        data = blob[at + 12 : end]
    return blob[at + 9], bytes(blob[at + 10 : at + 12]), data


async def _read_uss_until(
    reader: asyncio.StreamReader,
    buf: bytearray,
    timeout: float,
    *,
    expect_type: int,
) -> UssMessage:
    deadline = time.monotonic() + max(0.1, float(timeout))
    while True:
        while buf:
            try:
                msg, consumed = decode_uss(bytes(buf))
            except HaierLocalProtocolError as err:
                if "incomplete" in str(err):
                    break
                raise
            del buf[:consumed]
            if msg.info_type == expect_type:
                return msg
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"timed out waiting for uSS info_type={expect_type}")
        chunk = await asyncio.wait_for(reader.read(4096), timeout=rem)
        if not chunk:
            raise HaierLocalProtocolError(f"peer closed before uSS info_type={expect_type}")
        buf.extend(chunk)
        if len(buf) > _MAX_USS_BUF:
            raise HaierLocalProtocolError("uSS receive buffer exceeded limit")


def _enable_tcp_nodelay(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if sock is not None:
        with contextlib.suppress(OSError, AttributeError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class HaierUssSession:
    """Persistent Haier uSS v2 TCP 56800 session with passive push, 4D01 keepalive, and 0xEA64 RTT probe."""

    def __init__(
        self,
        host: str,
        device_id: str,
        local_key: str,
        *,
        decode_status: Callable[[bytes], dict[str, Any] | None],
        port: int = USS_PORT,
        timeout: float = 4.0,
        keepalive_s: float = 12.0,
        expected_version: int | None = None,
        on_status: Callable[[dict[str, Any], int], None] | None = None,
        on_state: Callable[[bool, Exception | None], None] | None = None,
        on_rtt: Callable[[float], None] | None = None,
        on_key_rotated: Callable[[int | None, int | None], Awaitable[tuple[str, int | None] | None] | tuple[str, int | None] | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.host = host.strip()
        self.port = int(port)
        self.local_key = local_key
        self.timeout = max(0.3, float(timeout))
        self.keepalive_s = max(0.2, float(keepalive_s))
        self.expected_version = expected_version
        self._decode_status = decode_status
        self._on_status = on_status
        self._on_state = on_state
        self._on_rtt = on_rtt
        self._on_key_rotated = on_key_rotated
        self._clock = clock

        self._resolved_did = normalize_device_id_str(device_id)
        self._stopped = False
        self._connected = False
        self._attrs: dict[str, Any] = {}
        self._localkey_version = 0
        self._last_rtt_ms: float | None = None
        self._last_error: Exception | None = None

        self._writer: asyncio.StreamWriter | None = None
        self._reader: asyncio.StreamReader | None = None
        self._task: asyncio.Task[None] | None = None
        self._ka_task: asyncio.Task[None] | None = None
        self._ready_ev = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._cmd_lock = asyncio.Lock()
        self._cmd_fut: asyncio.Future[dict[str, Any]] | None = None
        self._hb_fut: asyncio.Future[float] | None = None
        self._biz_waiters: list[asyncio.Future[None]] = []

        self._session_id = 0
        self._speak = TYPE_BYTE_V2
        self._biz_sn = 0
        self._op_counter = 1
        self._hb_sn = 3
        self._last_rx_at = 0.0

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def attrs(self) -> dict[str, Any]:
        return dict(self._attrs)

    @property
    def localkey_version(self) -> int:
        return self._localkey_version

    @property
    def resolved_device_id(self) -> str:
        return self._resolved_did

    @property
    def last_rtt_ms(self) -> float | None:
        return self._last_rtt_ms

    def start(self) -> None:
        """Start background uSS v2 session supervisor without blocking."""
        self._stopped = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._supervisor(), name=f"haier_uss:{self.host}")

    async def stop(self) -> None:
        """Close the persistent session and stop background reconnects."""
        self._stopped = True
        tasks = [t for t in (self._ka_task, self._task) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        self._fail_waiters(HaierLocalProtocolError("haier uSS session closed"))
        await self._close_writer()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._ka_task = None
        self._task = None
        if self._connected:
            self._connected = False
            self._emit_state(False, None)

    async def wait_ready(self, timeout: float = 3.0) -> dict[str, Any]:
        """Wait for initial appliance status frame on this persistent session."""
        if self._attrs:
            return dict(self._attrs)
        try:
            await asyncio.wait_for(self._ready_ev.wait(), timeout=max(0.1, float(timeout)))
        except TimeoutError as err:
            if self._last_error is not None:
                raise self._last_error from err
            raise
        return dict(self._attrs)

    def _emit_state(self, up: bool, err: Exception | None) -> None:
        if self._on_state is not None:
            with contextlib.suppress(Exception):
                self._on_state(up, err)

    def _notify_biz_waiters(self) -> None:
        for fut in self._biz_waiters:
            if not fut.done():
                fut.set_result(None)
        self._biz_waiters.clear()

    def _fail_waiters(self, err: Exception) -> None:
        if self._cmd_fut is not None and not self._cmd_fut.done():
            self._cmd_fut.set_exception(err)
        if self._hb_fut is not None and not self._hb_fut.done():
            self._hb_fut.set_exception(err)
        self._notify_biz_waiters()

    async def _close_writer(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)

    async def _send_raw(self, frame: bytes) -> None:
        async with self._send_lock:
            writer = self._writer
            if writer is None:
                raise HaierLocalProtocolError("haier uSS session not connected")
            writer.write(frame)
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)

    async def _send_biz_epp(self, epp_frame: bytes) -> None:
        async with self._send_lock:
            writer = self._writer
            if writer is None:
                raise HaierLocalProtocolError("haier uSS session not connected")
            cae = build_cae_op_request(epp_frame, self._resolved_did, counter=self._op_counter)
            self._op_counter += 1
            ct = biz_encrypt(self._biz_sn, cae, self.local_key)
            self._biz_sn += 1
            frame = encode_uss(
                INFO_BIZ,
                0,
                ct,
                type_byte=self._speak,
                flag=FLAG_BIZ_ENCRYPTED,
                session=self._session_id,
            )
            writer.write(frame)
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)

    async def probe_heartbeat(self, *, timeout_s: float = 1.5) -> float | None:
        """Send an ``INFO_HEARTBEAT`` (0xEA64) and measure round-trip time in milliseconds."""
        if self._stopped or self._writer is None:
            return None
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[float] = loop.create_future()
        self._hb_fut = fut
        try:
            async with self._send_lock:
                writer = self._writer
                if writer is None:
                    return None
                sn = self._hb_sn
                self._hb_sn += 1
                t0 = self._clock()
                writer.write(
                    encode_uss(INFO_HEARTBEAT, sn, b"", type_byte=self._speak, session=self._session_id)
                )
                await asyncio.wait_for(writer.drain(), timeout=min(self.timeout, timeout_s))
            t1 = await asyncio.wait_for(fut, timeout=timeout_s)
            rtt_ms = max(0.05, (t1 - t0) * 1000.0)
            self._last_rtt_ms = rtt_ms
            if self._on_rtt is not None:
                with contextlib.suppress(Exception):
                    self._on_rtt(rtt_ms)
            return rtt_ms
        except Exception:
            return None
        finally:
            if self._hb_fut is fut:
                self._hb_fut = None

    async def send_epp(self, epp_frame: bytes, *, timeout: float | None = None) -> dict[str, Any]:
        """Send an EPP control frame over the live TCP session and await command acknowledgement."""
        op_timeout = max(0.3, float(self.timeout if timeout is None else timeout))
        async with self._cmd_lock:
            if not self._connected or self._writer is None:
                raise HaierLocalProtocolError("haier uSS session not connected")
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._cmd_fut = fut
            try:
                await self._send_biz_epp(epp_frame)
                return await asyncio.wait_for(fut, timeout=op_timeout)
            finally:
                if self._cmd_fut is fut:
                    self._cmd_fut = None

    async def _query_4d01(self) -> bool:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._biz_waiters.append(fut)
        try:
            await self._send_biz_epp(build_epp_frame(EPP_FRAME_TYPE_CTRL, EPP_CMD_GET_ALL))
            await asyncio.wait_for(fut, timeout=min(self.timeout, 4.0))
            return True
        except TimeoutError:
            return False
        finally:
            if fut in self._biz_waiters:
                self._biz_waiters.remove(fut)

    async def _keepalive_loop(self, initial_ev: asyncio.Event) -> None:
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(initial_ev.wait(), timeout=0.5)
            if not initial_ev.is_set() and not self._stopped and self._writer is not None:
                await self._query_4d01()
            await self.probe_heartbeat(timeout_s=min(self.timeout, 1.5))

            while not self._stopped and self._writer is not None:
                await asyncio.sleep(self.keepalive_s)
                if self._stopped or self._writer is None:
                    break
                # 4D01 refreshes all attributes and resets the module's ~17s INFO_BIZ watchdog.
                await self._query_4d01()
                if self._clock() - self._last_rx_at > self.keepalive_s + max(self.timeout, 6.0):
                    await self._close_writer()
                    break
                await self.probe_heartbeat(timeout_s=min(self.timeout, 1.5))
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._close_writer()

    async def _read_loop(
        self, reader: asyncio.StreamReader, buf: bytearray, initial_ev: asyncio.Event
    ) -> None:
        while not self._stopped:
            while buf:
                try:
                    msg, consumed = decode_uss(bytes(buf))
                except HaierLocalProtocolError as err:
                    if "incomplete" in str(err):
                        break
                    raise
                del buf[:consumed]
                self._last_rx_at = self._clock()
                if msg.info_type == INFO_HEARTBEAT_RESP:
                    if self._hb_fut is not None and not self._hb_fut.done():
                        self._hb_fut.set_result(self._last_rx_at)
                    continue
                if msg.info_type != INFO_BIZ or len(msg.payload) < 48:
                    continue
                _, body = biz_decrypt(msg.payload, self.local_key)
                self._notify_biz_waiters()
                parts = epp_frame_parts(body)
                if parts is not None and parts[0] == EPP_FRAME_TYPE_REFUSED:
                    if self._cmd_fut is not None and not self._cmd_fut.done():
                        self._cmd_fut.set_exception(
                            HaierLocalProtocolError("haier appliance refused outbound command")
                        )
                    continue
                decoded = self._decode_status(body)
                if decoded is not None:
                    ft = parts[0] if parts is not None else 0
                    self._attrs.update(decoded)
                    self._ready_ev.set()
                    initial_ev.set()
                    if self._on_status is not None:
                        with contextlib.suppress(Exception):
                            self._on_status(dict(decoded), ft)
                    if self._cmd_fut is not None and not self._cmd_fut.done() and (ft == 0x02 or ft != 0x06):
                        self._cmd_fut.set_result(dict(decoded))

            chunk = await reader.read(4096)
            if not chunk:
                raise HaierLocalProtocolError("haier uSS peer closed connection")
            buf.extend(chunk)
            if len(buf) > _MAX_USS_BUF:
                raise HaierLocalProtocolError("uSS receive buffer exceeded limit")

    async def _try_refresh_rotated_key(self, err: Exception) -> bool:
        if self._on_key_rotated is None:
            return False
        dev_ver = err.device_version if isinstance(err, LocalKeyRotatedError) else None
        held_ver = err.held_version if isinstance(err, LocalKeyRotatedError) else self.expected_version
        try:
            res = self._on_key_rotated(dev_ver, held_ver)
            if inspect.isawaitable(res):
                res = await res
        except Exception as refresh_err:
            _LOGGER.warning("Failed to refresh rotated Haier localKey: %s", refresh_err)
            return False
        if not res or not res[0]:
            return False
        new_key, new_ver = res
        self.local_key = str(new_key)
        self.expected_version = new_ver
        return True

    async def _supervisor(self) -> None:
        backoff = 1.0
        try:
            while not self._stopped:
                err_out: Exception | None = None
                try:
                    if not self._resolved_did:
                        uinfo = await async_udiscovery_query(self.host, timeout=min(self.timeout, 2.0))
                        if uinfo is not None and uinfo.device_id:
                            self._resolved_did = normalize_device_id_str(uinfo.device_id)
                    if not self._resolved_did:
                        raise HaierLocalProtocolError(
                            "haier uSS requires mac/device_id (UDISCOVERY returned none)"
                        )
                    if not self.local_key or not self.local_key.strip():
                        raise HaierLocalProtocolError("haier uSS requires localKey")

                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(self.host, self.port), timeout=self.timeout
                    )
                    _enable_tcp_nodelay(writer)
                    buf = bytearray()
                    self._writer = writer
                    self._reader = reader

                    await self._send_raw(hello_frame(self._resolved_did, sn=1))
                    resp = await _read_uss_until(reader, buf, self.timeout, expect_type=INFO_HELLO_RESP)
                    session, kv = parse_hello_resp(resp, expected_version=self.expected_version)
                    speak = resp.type_byte or TYPE_BYTE_V2

                    await self._send_raw(
                        encode_uss(INFO_HELLO_DONE, 2, b"", type_byte=speak, session=session)
                    )
                    done = await _read_uss_until(
                        reader, buf, self.timeout, expect_type=INFO_HELLO_DONE_RESP
                    )
                    _, done_body = biz_decrypt(done.payload, self.local_key)
                    if len(done_body) < 4:
                        raise HaierLocalProtocolError("uSS HELLO_DONE_RESP missing session sequence base")
                    (biz_sn,) = struct.unpack_from(">I", done_body, 0)

                    self._session_id = session
                    self._speak = speak
                    self._biz_sn = biz_sn
                    self._op_counter = 1
                    self._hb_sn = 3
                    self._localkey_version = kv
                    self._last_rx_at = self._clock()
                    self._last_error = None
                    backoff = 1.0
                    self._connected = True
                    self._emit_state(True, None)

                    initial_ev = asyncio.Event()
                    self._ka_task = asyncio.create_task(
                        self._keepalive_loop(initial_ev), name=f"haier_uss_ka:{self.host}"
                    )
                    await self._read_loop(reader, buf, initial_ev)
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    err_out = err
                    self._last_error = err
                finally:
                    if self._ka_task is not None and not self._ka_task.done():
                        self._ka_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await self._ka_task
                    self._ka_task = None
                    self._fail_waiters(err_out or HaierLocalProtocolError("haier uSS session disconnected"))
                    await self._close_writer()
                    was_up = self._connected
                    self._connected = False
                    if was_up or err_out is not None:
                        self._emit_state(False, err_out)

                if self._stopped:
                    break

                msg = str(err_out or "")
                is_key_err = isinstance(err_out, LocalKeyRotatedError) or "localKey" in msg
                if is_key_err and err_out is not None and await self._try_refresh_rotated_key(err_out):
                    backoff = 1.0
                    await asyncio.sleep(1.0)
                    continue

                delay = 30.0 if (is_key_err or "rejected handshake" in msg) else backoff
                backoff = min(30.0, max(1.0, backoff * 2.0))
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise


def _mqtt_field(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _mqtt_encode_len(n: int) -> bytes:
    out = bytearray()
    while True:
        digit = n % 128
        n //= 128
        if n > 0:
            digit |= 0x80
        out.append(digit)
        if n == 0:
            return bytes(out)


def derive_gateway_auth(username_body: str | None = None) -> tuple[str, str]:
    """Derive ``(username, password)`` for Haier's uSDK MQTT gateway CONNECT packet."""
    body = (
        username_body
        if username_body is not None
        else "".join(str(secrets.randbelow(10)) for _ in range(8))
    )
    block = len(_GATEWAY_SALT).to_bytes(2, "big") + _GATEWAY_SALT
    block += b"\x00" * (-len(block) % 16)
    key = hashlib.md5(body.encode("ascii")).digest()
    enc = Cipher(algorithms.AES(key), modes.CBC(_ZERO_IV)).encryptor()
    return "01" + body, (enc.update(block) + enc.finalize()).hex()


def localkey_request_payload(device_id: str, access_token: str, *, sn: str | int) -> str:
    """Build the ``devLocalkey`` JSON publish payload for the uSDK MQTT gateway."""
    clean_did = normalize_device_id_str(device_id)
    inner = json.dumps({"sn": str(sn), "dev": clean_did, "flag": 0}, separators=(",", ":"))
    data = base64.b64encode(inner.encode("utf-8")).decode("ascii")
    return json.dumps(
        {"type": "devLocalkey", "data": data, "tokens": [access_token]},
        separators=(",", ":"),
    )


def parse_localkey_response(payload: bytes | str) -> tuple[str | None, int | None, int | None]:
    """Parse a ``devLocalkey`` reply into ``(local_key, version, err_no)``."""
    try:
        outer = json.loads(payload)
        if not isinstance(outer, dict) or outer.get("type") != "devLocalkey" or "data" not in outer:
            return None, None, None
        raw_data = base64.b64decode(outer["data"])
        try:
            inner = json.loads(raw_data)
        except (ValueError, UnicodeDecodeError):
            inner = json.loads(zlib.decompress(raw_data, 16 + zlib.MAX_WBITS))
        if not isinstance(inner, dict):
            return None, None, None
    except Exception:
        return None, None, None

    key = inner.get("key") or inner.get("localkey")
    vers_raw = inner.get("vers") if inner.get("vers") is not None else inner.get("localkey_vers")
    err_raw = inner.get("errNo")
    vers = int(vers_raw) if vers_raw is not None else None
    err_no = int(err_raw) if err_raw is not None else None
    return (str(key) if key else None), vers, err_no


def _china_gateway_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cadata=_CHINA_GW_CA_PEM)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    with contextlib.suppress(ssl.SSLError):
        ctx.set_ciphers("DEFAULT@SECLEVEL=0")
    return ctx


async def fetch_china_local_key(
    access_token: str,
    device_id: str,
    *,
    host: str = CHINA_GW_HOST,
    port: int = CHINA_GW_PORT,
    sni: str = CHINA_GW_SNI,
    package: str = CHINA_PACKAGE,
    timeout: float = 8.0,
) -> tuple[str, int | None]:
    """Fetch a Mainland China device's ``(local_key, version)`` via Haier's uSDK MQTT gateway."""
    if not access_token:
        raise HaierLocalProtocolError("access_token is required to fetch localKey")
    cid = hashlib.md5(f"{secrets.token_hex(16)}_{package}".encode("ascii")).hexdigest()
    username, password = derive_gateway_auth()
    ssl_ctx = await asyncio.to_thread(_china_gateway_ssl_context)

    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=ssl_ctx, server_hostname=sni),
        timeout=timeout,
    )
    buf = bytearray()
    try:
        vh = b"\x00\x04MQTT\x04\xc2\x00\x3c"
        conn_body = vh + _mqtt_field(cid) + _mqtt_field(username) + _mqtt_field(password)
        writer.write(b"\x10" + _mqtt_encode_len(len(conn_body)) + conn_body)
        await asyncio.wait_for(writer.drain(), timeout=timeout)

        ack = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
        if ack[0] != 0x20 or ack[3] != 0:
            raise HaierLocalProtocolError(f"gateway CONNACK rejected (rc={ack[3]})")

        sub_topic = f"Client/{cid}/Business/Down"
        pub_topic = f"Client/{cid}/Business/Up"
        sub_body = struct.pack(">H", 1) + _mqtt_field(sub_topic) + b"\x00"
        writer.write(b"\x82" + _mqtt_encode_len(len(sub_body)) + sub_body)
        await asyncio.wait_for(writer.drain(), timeout=timeout)

        sn = str(int(time.time() * 1000) % 1_000_000_000)
        req = localkey_request_payload(device_id, access_token, sn=sn).encode("utf-8")
        pub_body = _mqtt_field(pub_topic) + req
        writer.write(b"\x30" + _mqtt_encode_len(len(pub_body)) + pub_body)
        await asyncio.wait_for(writer.drain(), timeout=timeout)

        deadline = time.monotonic() + max(0.5, float(timeout))
        while True:
            while len(buf) >= 2:
                hdr_byte = buf[0]
                pkt_type = hdr_byte >> 4
                mult, rem_len, idx = 1, 0, 1
                complete = False
                while idx < len(buf):
                    b = buf[idx]
                    rem_len += (b & 0x7F) * mult
                    mult *= 128
                    idx += 1
                    if not (b & 0x80):
                        complete = True
                        break
                if not complete or idx + rem_len > len(buf):
                    break
                pkt = bytes(buf[idx : idx + rem_len])
                del buf[: idx + rem_len]
                if pkt_type == 3 and len(pkt) >= 2:
                    tlen = struct.unpack_from(">H", pkt, 0)[0]
                    qos = (hdr_byte >> 1) & 3
                    payload = pkt[2 + tlen + (2 if qos > 0 else 0) :]
                    key, vers, err_no = parse_localkey_response(payload)
                    if key:
                        return key, vers
                    if err_no not in (None, 0):
                        raise HaierLocalProtocolError(f"gateway devLocalkey refused (errNo={err_no})")

            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("timed out waiting for gateway devLocalkey reply")
            chunk = await asyncio.wait_for(reader.read(4096), timeout=rem)
            if not chunk:
                raise HaierLocalProtocolError("gateway closed connection before devLocalkey reply")
            buf.extend(chunk)
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
