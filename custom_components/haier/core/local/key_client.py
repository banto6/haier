"""China uSDK MQTT gateway (gw.haier.net:56262) devLocalkey client."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import secrets
import ssl
import struct
import time
import zlib

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .protocol import HaierLocalProtocolError, normalize_device_id_str

CHINA_GW_HOST = "39.107.46.61"
CHINA_GW_PORT = 56262
CHINA_GW_SNI = "gw.haier.net"
CHINA_PACKAGE = "com.haier.uhome.uplus"

_GATEWAY_SALT = b"haier_sdk"
_ZERO_IV = b"\x00" * 16
_MAX_MQTT_BUF = 65536
_U16_STRUCT = struct.Struct(">H")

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


def _mqtt_field(text: str) -> bytes:
    raw = text.encode("utf-8")
    return _U16_STRUCT.pack(len(raw)) + raw


def _mqtt_encode_len(n: int) -> bytes:
    if n < 128:
        return bytes((n,))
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
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            decompressed = decomp.decompress(raw_data, _MAX_MQTT_BUF + 1)
            if len(decompressed) > _MAX_MQTT_BUF:
                return None, None, None
            inner = json.loads(decompressed)
        if not isinstance(inner, dict):
            return None, None, None
    except Exception:
        return None, None, None

    key = inner.get("key") or inner.get("localkey")
    vers_raw = inner.get("vers") if inner.get("vers") is not None else inner.get("localkey_vers")
    err_raw = inner.get("errNo")
    try:
        vers = int(vers_raw) if vers_raw is not None else None
    except (TypeError, ValueError):
        vers = None
    try:
        err_no = int(err_raw) if err_raw is not None else None
    except (TypeError, ValueError):
        err_no = None
    return (str(key) if key else None), vers, err_no


def _china_gateway_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cadata=_CHINA_GW_CA_PEM)
    # Keep pinned CA verification while handling CN-only legacy certs via _verify_gateway_peer_hostname.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    with contextlib.suppress(ssl.SSLError):
        ctx.set_ciphers("DEFAULT@SECLEVEL=0")
    return ctx


def _verify_gateway_peer_hostname(writer: asyncio.StreamWriter, expected_host: str) -> None:
    """Verify gateway peer certificate SAN DNS/IP or legacy CN matches *expected_host*."""
    ssl_obj = writer.get_extra_info("ssl_object")
    if ssl_obj is None:
        return
    cert = ssl_obj.getpeercert()
    if not isinstance(cert, dict):
        raise HaierLocalProtocolError("gateway certificate details unavailable")
    want = str(expected_host or "").strip().lower()
    if not want:
        return
    sans = cert.get("subjectAltName") or ()
    if sans:
        for kind, val in sans:
            if kind in ("DNS", "IP Address") and str(val).strip().lower() == want:
                return
        raise HaierLocalProtocolError("gateway certificate hostname mismatch")
    for rdn in cert.get("subject") or ():
        for k, v in rdn:
            if k == "commonName" and str(v).strip().lower() == want:
                return
    raise HaierLocalProtocolError("gateway certificate hostname mismatch")


async def _get_china_gateway_ssl_context() -> ssl.SSLContext:
    return await asyncio.to_thread(_china_gateway_ssl_context)


def _decode_mqtt_packet(buf: bytearray) -> tuple[int, int, bytes] | None:
    if len(buf) < 2:
        return None
    hdr_byte = buf[0]
    pkt_type = hdr_byte >> 4
    mult = 1
    rem_len = 0
    idx = 1
    while True:
        if idx >= len(buf):
            return None
        b = buf[idx]
        rem_len += (b & 0x7F) * mult
        idx += 1
        if not (b & 0x80):
            break
        if idx > 4:
            raise HaierLocalProtocolError("malformed MQTT remaining length (>4 bytes)")
        mult *= 128
    if rem_len > _MAX_MQTT_BUF:
        raise HaierLocalProtocolError(f"MQTT packet too large: {rem_len}")
    if idx + rem_len > len(buf):
        return None
    pkt = bytes(buf[idx : idx + rem_len])
    del buf[: idx + rem_len]
    return pkt_type, hdr_byte & 0x0F, pkt


async def _open_gateway_connection(
    host: str,
    port: int,
    sni: str,
    ssl_ctx: ssl.SSLContext,
    deadline: float,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    hosts = [host]
    if host == CHINA_GW_HOST and sni and sni != host:
        hosts.append(sni)

    last_err: Exception | None = None
    for idx, target in enumerate(hosts):
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        attempt_timeout = rem if idx == len(hosts) - 1 else min(rem, max(0.5, rem * 0.6))
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(target, port, ssl=ssl_ctx, server_hostname=sni),
                timeout=attempt_timeout,
            )
            try:
                _verify_gateway_peer_hostname(writer, sni)
            except Exception:
                writer.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
                raise
            return reader, writer
        except (OSError, TimeoutError) as err:
            last_err = err
    if isinstance(last_err, TimeoutError):
        raise last_err
    raise HaierLocalProtocolError(
        f"failed to connect to Haier gateway {host}:{port}: {last_err}"
    ) from last_err


async def fetch_china_local_key(
    access_token: str,
    device_id: str,
    *,
    host: str = CHINA_GW_HOST,
    port: int = CHINA_GW_PORT,
    sni: str = CHINA_GW_SNI,
    package: str = CHINA_PACKAGE,
    timeout: float = 8.0,
    ssl_ctx: ssl.SSLContext | None = None,
) -> tuple[str, int | None]:
    """Fetch a Mainland China device's ``(local_key, version)`` via Haier's uSDK MQTT gateway."""
    token = access_token.strip()
    if not token:
        raise HaierLocalProtocolError("access_token is required to fetch localKey")

    deadline = time.monotonic() + max(0.5, float(timeout))
    cid = hashlib.md5(f"{secrets.token_hex(16)}_{package}".encode("ascii")).hexdigest()
    username, password = derive_gateway_auth()
    ctx = ssl_ctx if ssl_ctx is not None else await _get_china_gateway_ssl_context()

    reader, writer = await _open_gateway_connection(host, port, sni, ctx, deadline)
    buf = bytearray()

    def _remaining() -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("timed out waiting for gateway devLocalkey reply")
        return rem

    try:
        vh = b"\x00\x04MQTT\x04\xc2\x00\x3c"
        conn_body = vh + _mqtt_field(cid) + _mqtt_field(username) + _mqtt_field(password)
        writer.write(b"\x10" + _mqtt_encode_len(len(conn_body)) + conn_body)
        await asyncio.wait_for(writer.drain(), timeout=_remaining())

        try:
            ack = await asyncio.wait_for(reader.readexactly(4), timeout=_remaining())
        except asyncio.IncompleteReadError as err:
            raise HaierLocalProtocolError("gateway closed connection before CONNACK") from err
        if ack[0] != 0x20 or ack[1] != 0x02 or ack[3] != 0:
            raise HaierLocalProtocolError(f"gateway CONNACK rejected (rc={ack[3]})")

        sub_topic = f"Client/{cid}/Business/Down"
        pub_topic = f"Client/{cid}/Business/Up"
        sub_body = _U16_STRUCT.pack(1) + _mqtt_field(sub_topic) + b"\x00"
        writer.write(b"\x82" + _mqtt_encode_len(len(sub_body)) + sub_body)
        await asyncio.wait_for(writer.drain(), timeout=_remaining())

        suback_seen = False
        while True:
            while True:
                decoded = _decode_mqtt_packet(buf)
                if decoded is None:
                    break
                pkt_type, flags, pkt = decoded
                if pkt_type == 9:
                    if len(pkt) < 3:
                        raise HaierLocalProtocolError("truncated gateway SUBACK packet")
                    (pid,) = _U16_STRUCT.unpack_from(pkt, 0)
                    if pid == 1:
                        if pkt[2] == 0x80:
                            raise HaierLocalProtocolError("gateway SUBACK rejected subscription")
                        suback_seen = True
                        sn = str(int(time.time() * 1000) % 1_000_000_000)
                        req = localkey_request_payload(device_id, token, sn=sn).encode("utf-8")
                        pub_body = _mqtt_field(pub_topic) + req
                        writer.write(b"\x30" + _mqtt_encode_len(len(pub_body)) + pub_body)
                        await asyncio.wait_for(writer.drain(), timeout=_remaining())
                elif pkt_type == 3 and len(pkt) >= 2:
                    qos = (flags >> 1) & 3
                    if qos == 3:
                        raise HaierLocalProtocolError("invalid MQTT PUBLISH QoS=3")
                    tlen = _U16_STRUCT.unpack_from(pkt, 0)[0]
                    offset = 2 + tlen + (2 if qos > 0 else 0)
                    if offset > len(pkt):
                        raise HaierLocalProtocolError("truncated MQTT PUBLISH packet")
                    payload = pkt[offset:]
                    key, vers, err_no = parse_localkey_response(payload)
                    if key:
                        return key, vers
                    if err_no not in (None, 0):
                        raise HaierLocalProtocolError(
                            f"gateway devLocalkey refused (errNo={err_no}); "
                            "verify account token validity/app_source"
                        )

            chunk = await asyncio.wait_for(reader.read(4096), timeout=_remaining())
            if not chunk:
                stage = "SUBACK" if not suback_seen else "devLocalkey reply"
                raise HaierLocalProtocolError(f"gateway closed connection before {stage}")
            buf.extend(chunk)
            if len(buf) > _MAX_MQTT_BUF:
                raise HaierLocalProtocolError("gateway MQTT receive buffer exceeded limit")
    finally:
        with contextlib.suppress(Exception):
            if not writer.is_closing():
                writer.write(b"\xe0\x00")
                await asyncio.wait_for(writer.drain(), timeout=0.2)
        writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
