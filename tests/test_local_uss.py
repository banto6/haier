"""Standalone protocol, discovery, MQTT key_client, codec, and session tests (zero HA deps)."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
from pathlib import Path
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import types
from typing import Any
import zlib

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_LOCAL_DIR = _REPO_ROOT / "custom_components" / "haier" / "core" / "local"
_PKG_NAME = "_haier_local_pkg"


def _load_local_package() -> tuple[Any, Any, Any, Any, Any, Any]:
    """Load core/local modules in isolation without touching homeassistant or custom_components."""
    if _PKG_NAME not in sys.modules:
        pkg = types.ModuleType(_PKG_NAME)
        pkg.__path__ = [str(_LOCAL_DIR)]
        sys.modules[_PKG_NAME] = pkg

    mods = {}
    for mod_name in ("protocol", "discovery", "key_client", "session", "codec", "__init__"):
        full_name = f"{_PKG_NAME}.{mod_name}" if mod_name != "__init__" else _PKG_NAME
        if mod_name == "__init__":
            continue
        spec = importlib.util.spec_from_file_location(full_name, _LOCAL_DIR / f"{mod_name}.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)
        mods[mod_name] = mod
    return (
        mods["protocol"],
        mods["discovery"],
        mods["key_client"],
        mods["session"],
        mods["codec"],
        sys.modules[_PKG_NAME],
    )


protocol, discovery, key_client, session_mod, codec_mod, _pkg = _load_local_package()

_TEST_KEY = "00112233445566778899aabbccddeeff"
_SAMPLE_WORDS = bytes.fromhex(
    "3114"  # w01: current=49, target=20+30=50
    "021e"  # w02
    "0003"  # w03: oddHotWater=3
    "03e8"  # w04
    "0000"  # w05
    "0000"  # w06: runPower=0
    "0000"  # w07
    "0800"  # w08
    "1914"  # w09
    "0019"  # w10
    "0000"  # w11
    "0000"  # w12
    "0000"  # w13
    "2222"  # w14
    "0000"  # w15
    "0000"  # w16
    "0000"  # w17
    "0000"  # w18
    "4bc5"  # w19: envTemperature=75-50=25
    "0000"  # w20
    "2279"  # w21: energySaved=8825
    "0000"  # w22
    "0003"  # w23: onOffStatus=1, runningMode=1('2'), workStatus=0('1')
    "0000"  # w24
)


def _status_blob(
    ft: int = 0x06,
    words: bytes = _SAMPLE_WORDS,
    *,
    stuff: bool = False,
    cae_prefix: bytes | None = None,
) -> bytes:
    epp = protocol.build_epp_frame(ft, protocol.EPP_RPT_STATUS, words)
    wire = protocol.stuff_epp(epp) if stuff else epp
    if cae_prefix is not None:
        prefix = cae_prefix
    else:
        prefix = bytes.fromhex("00002715000000004e56010000030200000401" + "00" * 59)
    return prefix + struct.pack(">H", len(wire)) + wire


def test_no_homeassistant_imported_in_standalone_suite() -> None:
    script = (
        "import importlib.util, sys, types; "
        "from pathlib import Path; "
        "p = Path('custom_components/haier/core/local'); "
        "pkg = types.ModuleType('_p'); pkg.__path__ = [str(p)]; sys.modules['_p'] = pkg; "
        "[(__import__ if False else None) for _ in ()]; "
        "\nfor m in ('protocol', 'discovery', 'key_client', 'session', 'codec'):\n"
        "  s = importlib.util.spec_from_file_location(f'_p.{m}', p / f'{m}.py'); "
        "  mod = importlib.util.module_from_spec(s); sys.modules[f'_p.{m}'] = mod; s.loader.exec_module(mod)\n"
        "assert 'homeassistant' not in sys.modules and 'custom_components' not in sys.modules"
    )
    res = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


def test_uss_framing_crypto_binary_safety_and_bounds() -> None:
    pkt = protocol.hello_frame("aa:bb-cc:dd:ee:ff", sn=1)
    msg, consumed = protocol.decode_uss(memoryview(pkt))
    assert consumed == len(pkt)
    assert msg.info_type == protocol.INFO_HELLO
    assert msg.sn == 1
    assert msg.payload == b"AABBCCDDEEFF".ljust(32, b"\x00")

    with pytest.raises(protocol.HaierLocalProtocolError):
        protocol.normalize_device_id(":::")
    with pytest.raises(protocol.HaierLocalProtocolError):
        protocol.normalize_device_id("非ASCII")
    with pytest.raises(protocol.HaierLocalProtocolError):
        protocol.normalize_device_id("A" * 33)

    # Incomplete and invalid header bounds
    with pytest.raises(protocol.IncompleteUssFrameError):
        protocol.decode_uss(pkt[:8])
    with pytest.raises(protocol.IncompleteUssFrameError):
        protocol.decode_uss(pkt[:-1])
    with pytest.raises(protocol.HaierLocalProtocolError):
        protocol.decode_uss(struct.pack(">IHBBIHH", 0x1234, 10, 1, 0, 1, 0, 0))
    with pytest.raises(protocol.HaierLocalProtocolError):
        protocol.decode_uss(struct.pack(">IHBBIHH", protocol.USS_CODE_BASE, 9, 1, 0, 1, 0, 0))
    with pytest.raises(protocol.HaierLocalProtocolError):
        protocol.encode_uss(0, 1, b"x" * (0xFFFF - 0x0A + 1))

    # Binary payload with FF FF ... FF 55 must NOT be destuffed by biz_decrypt (HELLO_DONE_RESP safety)
    binary_biz_sn = b"\xff\xff\xff\x55"
    ct_bin = protocol.biz_encrypt(1, binary_biz_sn, _TEST_KEY, pre4=b"1234")
    sn, plain_bin = protocol.biz_decrypt(ct_bin, _TEST_KEY)
    assert sn == 1
    assert plain_bin == binary_biz_sn

    # Wrong key & corrupted MD5 both raise LocalKeyAuthError
    with pytest.raises(protocol.LocalKeyAuthError):
        protocol.biz_decrypt(ct_bin, "ff" * 16)
    with pytest.raises(protocol.LocalKeyAuthError):
        protocol.uss_aes_key("")
    with pytest.raises(protocol.LocalKeyAuthError):
        protocol.uss_aes_key("密钥")

    # pre4 validation
    with pytest.raises(protocol.HaierLocalProtocolError):
        protocol.biz_encrypt(1, b"abcd", _TEST_KEY, pre4=b"123")
    assert protocol.biz_encrypt(1, b"abcd", _TEST_KEY).endswith(b"0") or len(
        protocol.biz_encrypt(1, b"abcd", _TEST_KEY)
    ) >= 53

    # parse_hello_resp version checks
    resp = protocol.UssMessage(
        info_type=protocol.INFO_HELLO_RESP,
        info_code=protocol.USS_CODE_BASE + protocol.INFO_HELLO_RESP,
        type_byte=protocol.TYPE_BYTE_V2,
        flag=0,
        sn=1,
        session=42,
        payload=struct.pack(">II", 1, 5133),
    )
    assert protocol.parse_hello_resp(resp, expected_version=5133) == (42, 5133)
    with pytest.raises(protocol.LocalKeyRotatedError) as exc_info:
        protocol.parse_hello_resp(resp, expected_version=5132)
    assert exc_info.value.device_version == 5133
    assert exc_info.value.held_version == 5132
    bad_status = protocol.UssMessage(
        info_type=protocol.INFO_HELLO_RESP,
        info_code=protocol.USS_CODE_BASE + protocol.INFO_HELLO_RESP,
        type_byte=protocol.TYPE_BYTE_V2,
        flag=0,
        sn=1,
        session=42,
        payload=struct.pack(">II", 0, 5133),
    )
    with pytest.raises(protocol.HaierLocalProtocolError, match="rejected"):
        protocol.parse_hello_resp(bad_status)


def test_epp_stuffing_checksum_validation_cae_and_bitfield() -> None:
    assert (
        protocol.build_epp_frame(0x01, b"\x5d\x23", b"\x00\x02").hex()
        == "ffff0c000000000000015d2300028f"
    )
    assert (
        protocol.build_epp_frame(protocol.EPP_FRAME_TYPE_CTRL, protocol.EPP_CMD_GET_ALL).hex()
        == "ffff0a000000000000014d0159"
    )

    with_ff = b"\xff\xff\x06\x01\xff\x02\xaa"
    stuffed = protocol.stuff_epp(with_ff)
    assert stuffed == b"\xff\xff\x06\x01\xff\x55\x02\xaa"
    assert protocol.destuff_epp(b"\x00" * 10 + stuffed) == b"\x00" * 10 + with_ff

    # Checksum validation on incoming EPP frames (including 0xFF stuffed content)
    words_with_ff = bytearray(_SAMPLE_WORDS)
    words_with_ff[4] = 0xFF
    blob_stuffed = _status_blob(0x06, bytes(words_with_ff), stuff=True)
    parts = protocol.epp_frame_parts(blob_stuffed)
    assert parts is not None
    assert parts[0] == 0x06 and parts[1] == protocol.EPP_RPT_STATUS
    assert parts[2][4] == 0xFF

    # CAE header containing false FF FF must not confuse epp_frame_parts
    bad_cae = bytearray(bytes.fromhex("00002715" + "00" * 74))
    bad_cae[20:22] = b"\xff\xff"
    blob_false_hdr = _status_blob(0x06, bytes(words_with_ff), stuff=True, cae_prefix=bytes(bad_cae))
    assert protocol.epp_frame_parts(blob_false_hdr) is not None

    # Corrupted checksum or truncated frame must be rejected (None)
    corrupted = bytearray(blob_stuffed)
    corrupted[-1] ^= 0x01
    assert protocol.epp_frame_parts(bytes(corrupted)) is None
    assert protocol.epp_frame_parts(blob_stuffed[:-3]) is None

    cae = protocol.build_cae_op_request(
        protocol.build_epp_frame(0x01, b"\x4d\x01"), "aabbccddeeff", counter=0x1_0000_0003
    )
    assert cae[:4] == b"\x00\x00\x27\x14"
    assert cae[40:72] == b"AABBCCDDEEFF".ljust(32, b"\x00")
    assert struct.unpack_from(">I", cae, 72)[0] == 3
    assert protocol.read_epp_field(b"\x31\x14", 1, 8, 8) == 0x31
    assert protocol.read_epp_field(b"\x31\x14", 1, 0, 8) == 0x14
    assert protocol.read_epp_field(b"\x31\x14", 1, -1, 8) is None
    assert protocol.read_epp_field(b"\x31\x14", 0, 0, 8) is None


def _build_udisc_reply(
    dev_id: str,
    *,
    embedded_host: str = "",
    port: int = 56800,
    cloud_state: int = 1,
) -> bytes:
    buf = bytearray(0x135)
    buf[0:5] = b"Haier"
    struct.pack_into(">I", buf, 5, 0x684D)
    raw_id = dev_id.encode("ascii")[:16]
    buf[0x15 : 0x15 + len(raw_id)] = raw_id
    buf[0x25:0x29] = b"\x01\x02\x03\x04"
    struct.pack_into(">I", buf, 0x45, 1)
    buf[0x49] = 0x03
    buf[0x4A] = 4
    struct.pack_into(">I", buf, 0x4B, cloud_state)
    if embedded_host:
        hb = embedded_host.encode("ascii")[:16]
        buf[0xE5 : 0xE5 + len(hb)] = hb
    struct.pack_into(">H", buf, 0xF5, port)
    buf[0xFD:0x102] = b"5.1.0"
    buf[0x105:0x10B] = b"FW0001"
    buf[0x115:0x11B] = b"uSSv2!"
    return bytes(buf)


def test_udiscovery_reply_parse_edge_cases() -> None:
    q = discovery.build_udiscovery_query()
    assert len(q) == 77 and q[:5] == b"Haier"

    # Empty device_id returns None
    assert discovery.parse_udiscovery_reply(_build_udisc_reply(""), source_host="192.0.2.10") is None

    # Invalid/multicast/0.0.0.0 embedded hosts fall back to source_host
    for bad in ("", "0.0.0.0", "224.0.0.1", "not-an-ip", "127.0.0.1"):
        info = discovery.parse_udiscovery_reply(
            _build_udisc_reply("AABBCCDDEEFF", embedded_host=bad),
            source_host="192.0.2.10",
        )
        assert info is not None
        assert info.host == "192.0.2.10"

    # Valid non-loopback IP is kept
    info_lan = discovery.parse_udiscovery_reply(
        _build_udisc_reply("AABBCCDDEEFF", embedded_host="192.0.2.55"),
        source_host="192.0.2.10",
    )
    assert info_lan is not None and info_lan.host == "192.0.2.55"


@pytest.mark.asyncio
async def test_udiscovery_loopback_ephemeral_port_and_discover() -> None:
    received: list[tuple[bytes, tuple[str, int]]] = []

    class _Responder(asyncio.DatagramProtocol):
        def __init__(self) -> None:
            self.transport: asyncio.DatagramTransport | None = None
            self.count = 0

        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self.transport = transport  # type: ignore[assignment]

        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            self.count += 1
            received.append((data, addr))
            assert self.transport is not None
            # Drop 1st packet to exercise retry, reply on 2nd from ephemeral port!
            if self.count >= 2:
                self.transport.sendto(
                    _build_udisc_reply("AABBCCDDEEFF", embedded_host="127.0.0.1", port=56801),
                    addr,
                )

    loop = asyncio.get_running_loop()
    # Bind responder on ephemeral port; sends replies from that same bound ephemeral port.
    resp_transport, _ = await loop.create_datagram_endpoint(
        _Responder, local_addr=("127.0.0.1", 0)
    )
    try:
        sock = resp_transport.get_extra_info("socket")
        udp_port = sock.getsockname()[1]

        info = await discovery.async_udiscovery_query(
            "127.0.0.1", port=udp_port, timeout=0.6, retries=2
        )
        assert info is not None
        assert info.device_id == "AABBCCDDEEFF"
        assert info.host == "127.0.0.1"
        assert info.port == 56801

        found = await discovery.async_udiscovery_discover(
            timeout=0.35,
            extra_hosts=("127.0.0.1",),
            broadcast_addrs=("127.0.0.1",),
            port=udp_port,
            retries=2,
        )
        assert "AABBCCDDEEFF" in found
        assert found["AABBCCDDEEFF"].port == 56801
    finally:
        resp_transport.close()


def test_china_gateway_auth_and_devlocalkey_parsing() -> None:
    user, pw = key_client.derive_gateway_auth("12345678")
    assert user == "0112345678" and len(pw) == 32

    req_obj = json.loads(
        key_client.localkey_request_payload("aa:bb:cc:dd:ee:ff", "tok-1", sn=99)
    )
    assert req_obj["type"] == "devLocalkey"
    assert json.loads(base64.b64decode(req_obj["data"]).decode("utf-8")) == {
        "sn": "99",
        "dev": "AABBCCDDEEFF",
        "flag": 0,
    }

    plain_reply = json.dumps(
        {
            "type": "devLocalkey",
            "data": base64.b64encode(
                json.dumps({"key": _TEST_KEY, "vers": 0, "errNo": 0}).encode("utf-8")
            ).decode("ascii"),
        }
    )
    assert key_client.parse_localkey_response(plain_reply) == (_TEST_KEY, 0, 0)

    gz_blob = zlib.compress(
        json.dumps({"localkey": _TEST_KEY, "localkey_vers": 5133, "errNo": 0}).encode("utf-8"),
        wbits=16 + zlib.MAX_WBITS,
    )
    gz_reply = json.dumps(
        {"type": "devLocalkey", "data": base64.b64encode(gz_blob).decode("ascii")}
    )
    assert key_client.parse_localkey_response(gz_reply) == (_TEST_KEY, 5133, 0)

    # Malformed non-numeric vers/errNo must not raise ValueError
    weird = json.dumps(
        {
            "type": "devLocalkey",
            "data": base64.b64encode(
                json.dumps({"key": _TEST_KEY, "vers": "", "errNo": "ERR"}).encode("utf-8")
            ).decode("ascii"),
        }
    )
    assert key_client.parse_localkey_response(weird) == (_TEST_KEY, None, None)

    # Unbounded varint (>4 bytes) rejected by _decode_mqtt_packet
    bad_varint = bytearray(b"\x30\x80\x80\x80\x80\x01")
    with pytest.raises(protocol.HaierLocalProtocolError, match="remaining length"):
        key_client._decode_mqtt_packet(bad_varint)


def _create_ephemeral_tls_pair(
    tmp_dir: Path, *, cn: str = "localhost", with_san: bool = True
) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    cert_path = tmp_dir / "cert.pem"
    key_path = tmp_dir / "key.pem"
    cmd = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(key_path),
        "-out",
        str(cert_path),
        "-days",
        "1",
        "-subj",
        f"/CN={cn}",
    ]
    if with_san:
        cmd.extend(["-addext", f"subjectAltName=DNS:{cn},IP:127.0.0.1"])
    subprocess.run(
        cmd,
        check=True,
        capture_output=True,
    )
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    cli_ctx = ssl.create_default_context(cafile=str(cert_path))
    cli_ctx.check_hostname = False
    cli_ctx.verify_mode = ssl.CERT_REQUIRED
    return srv_ctx, cli_ctx


@pytest.mark.asyncio
async def test_fetch_china_local_key_tls_mqtt_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(protocol.HaierLocalProtocolError):
        await key_client.fetch_china_local_key("   ", "AABBCCDDEEFF")

    real_ctx = key_client._china_gateway_ssl_context()
    assert real_ctx.verify_mode == ssl.CERT_REQUIRED
    assert real_ctx.check_hostname is False

    with tempfile.TemporaryDirectory() as tmp:
        srv_ctx, cli_ctx = _create_ephemeral_tls_pair(Path(tmp))

        async def _fake_get_ctx() -> ssl.SSLContext:
            return cli_ctx

        monkeypatch.setattr(key_client, "_get_china_gateway_ssl_context", _fake_get_ctx)

        mode = {"behavior": "qos1_gz"}
        writers: list[asyncio.StreamWriter] = []

        def _mqtt_pkt(hdr: int, body: bytes) -> bytes:
            return bytes([hdr]) + key_client._mqtt_encode_len(len(body)) + body

        async def handle_mqtt(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writers.append(writer)
            buf = bytearray()
            sub_sent = False
            try:
                while True:
                    chunk = await reader.read(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while True:
                        pkt = key_client._decode_mqtt_packet(buf)
                        if pkt is None:
                            break
                        ptype, _flags, body = pkt
                        if ptype == 1:  # CONNECT
                            if mode["behavior"] == "bad_connack":
                                writer.write(b"\x20\x02\x00\x05")
                                await writer.drain()
                                return
                            writer.write(b"\x20\x02\x00\x00")
                            await writer.drain()
                        elif ptype == 8:  # SUBSCRIBE
                            pid = struct.unpack_from(">H", body, 0)[0]
                            rc = 0x80 if mode["behavior"] == "bad_suback" else 0x00
                            writer.write(_mqtt_pkt(0x90, struct.pack(">HB", pid, rc)))
                            await writer.drain()
                            sub_sent = True
                        elif ptype == 3:  # PUBLISH
                            assert sub_sent is True  # Must wait for SUBACK before PUBLISH
                            tlen = struct.unpack_from(">H", body, 0)[0]
                            topic = body[2 : 2 + tlen].decode("utf-8")
                            down_topic = topic.replace("/Business/Up", "/Business/Down")
                            if mode["behavior"] == "errno":
                                inner = json.dumps({"errNo": -100}).encode("utf-8")
                            else:
                                gz = zlib.compress(
                                    json.dumps(
                                        {"key": _TEST_KEY, "vers": 5133, "errNo": 0}
                                    ).encode("utf-8"),
                                    wbits=16 + zlib.MAX_WBITS,
                                )
                                inner = gz
                            outer = json.dumps(
                                {
                                    "type": "devLocalkey",
                                    "data": base64.b64encode(inner).decode("ascii"),
                                }
                            ).encode("utf-8")
                            # QoS 1 (hdr 0x32) with 2-byte packet ID and multi-byte remaining length (>=128)
                            pub_body = key_client._mqtt_field(down_topic) + b"\x00\x07" + outer
                            writer.write(_mqtt_pkt(0x32, pub_body))
                            await writer.drain()
                        elif ptype == 14:  # DISCONNECT
                            return
            finally:
                writer.close()

        server = await asyncio.start_server(handle_mqtt, "127.0.0.1", 0, ssl=srv_ctx)
        port = server.sockets[0].getsockname()[1]
        try:
            key, vers = await key_client.fetch_china_local_key(
                "tok-1",
                "AABBCCDDEEFF",
                host="127.0.0.1",
                port=port,
                sni="localhost",
                timeout=3.0,
            )
            assert key == _TEST_KEY and vers == 5133

            mode["behavior"] = "bad_connack"
            with pytest.raises(protocol.HaierLocalProtocolError, match="CONNACK"):
                await key_client.fetch_china_local_key(
                    "tok-1", "AABBCCDDEEFF", host="127.0.0.1", port=port, sni="localhost"
                )

            mode["behavior"] = "bad_suback"
            with pytest.raises(protocol.HaierLocalProtocolError, match="SUBACK"):
                await key_client.fetch_china_local_key(
                    "tok-1", "AABBCCDDEEFF", host="127.0.0.1", port=port, sni="localhost"
                )

            mode["behavior"] = "errno"
            with pytest.raises(protocol.HaierLocalProtocolError, match="errNo=-100"):
                await key_client.fetch_china_local_key(
                    "tok-1", "AABBCCDDEEFF", host="127.0.0.1", port=port, sni="localhost"
                )

            with pytest.raises(protocol.HaierLocalProtocolError, match="hostname mismatch"):
                await key_client.fetch_china_local_key(
                    "tok-1", "AABBCCDDEEFF", host="127.0.0.1", port=port, sni="wrong.haier.net"
                )
        finally:
            for w in writers:
                w.close()
            server.close()
            await server.wait_closed()

    # Legacy CN-only cert (no SAN, matching gw.haier.net) succeeds via _verify_gateway_peer_hostname
    with tempfile.TemporaryDirectory() as tmp_cn:
        cn_srv_ctx, cn_cli_ctx = _create_ephemeral_tls_pair(
            Path(tmp_cn), cn="gw.haier.net", with_san=False
        )
        cn_writers: list[asyncio.StreamWriter] = []

        async def handle_cn_mqtt(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            cn_writers.append(writer)
            buf = bytearray()
            sub_sent = False
            try:
                while True:
                    chunk = await reader.read(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while True:
                        decoded = key_client._decode_mqtt_packet(buf)
                        if decoded is None:
                            break
                        ptype, _flags, pkt = decoded
                        if ptype == 1:
                            writer.write(b"\x20\x02\x00\x00")
                            await writer.drain()
                        elif ptype == 8:
                            writer.write(b"\x90\x03\x00\x01\x00")
                            await writer.drain()
                        elif ptype == 3 and not sub_sent:
                            sub_sent = True
                            tlen = struct.unpack_from(">H", pkt, 0)[0]
                            up_topic = pkt[2 : 2 + tlen].decode("utf-8")
                            down_topic = up_topic.replace("/Up", "/Down")
                            outer = json.dumps(
                                {
                                    "type": "devLocalkey",
                                    "data": base64.b64encode(
                                        json.dumps({"key": _TEST_KEY, "vers": 5134, "errNo": 0}).encode("utf-8")
                                    ).decode("ascii"),
                                }
                            ).encode("utf-8")
                            pub_body = key_client._mqtt_field(down_topic) + outer
                            writer.write(b"\x30" + key_client._mqtt_encode_len(len(pub_body)) + pub_body)
                            await writer.drain()
                        elif ptype == 14:
                            return
            finally:
                writer.close()

        cn_server = await asyncio.start_server(handle_cn_mqtt, "127.0.0.1", 0, ssl=cn_srv_ctx)
        cn_port = cn_server.sockets[0].getsockname()[1]
        try:
            key, vers = await key_client.fetch_china_local_key(
                "tok-1",
                "AABBCCDDEEFF",
                host="127.0.0.1",
                port=cn_port,
                sni="gw.haier.net",
                timeout=3.0,
                ssl_ctx=cn_cli_ctx,
            )
            assert key == _TEST_KEY and vers == 5134
            with pytest.raises(protocol.HaierLocalProtocolError, match="hostname mismatch"):
                await key_client.fetch_china_local_key(
                    "tok-1",
                    "AABBCCDDEEFF",
                    host="127.0.0.1",
                    port=cn_port,
                    sni="other.haier.net",
                    timeout=3.0,
                    ssl_ctx=cn_cli_ctx,
                )
        finally:
            for w in cn_writers:
                w.close()
            cn_server.close()
            await cn_server.wait_closed()


def test_lhpa200_codec_decode_encode_and_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    codec = codec_mod.find_local_codec("LHPA200-1.0HU1")
    assert codec is not None
    assert codec_mod.find_local_codec(None, "GK0GXP009") is codec
    assert codec_mod.find_local_codec("UNKNOWN-MODEL") is None

    decoded = codec.decode_status(_status_blob())
    assert decoded == {
        "onOffStatus": "true",
        "runningMode": "2",
        "targetTemperature": "50",
        "currentTemperature": "49",
        "envTemperature": "25",
        "workStatus": "1",
        "defrostStatus": "false",
        "runPower": "0",
        "energySaved": "8825",
        "dualHeaterMode": "false",
        "oddHotWater": "3",
    }

    assert codec.encode_command("onOffStatus", True) == protocol.build_epp_frame(
        0x01, b"\x5d\x00", b"\x00\x01"
    )
    assert codec.encode_command("onOffStatus", "0") == protocol.build_epp_frame(
        0x01, b"\x5d\x00", b"\x00\x00"
    )
    assert codec.encode_command("targetTemperature", 100) == protocol.build_epp_frame(
        0x01, b"\x5d\x01", struct.pack(">H", 45)
    )
    assert codec.encode_command("runningMode", "2") == protocol.build_epp_frame(
        0x01, b"\x5d\x04", b"\x00\x01"
    )
    assert codec.encode_command("dualHeaterMode", "true") == protocol.build_epp_frame(
        0x01, b"\x5d\x05", b"\x00\x01"
    )
    assert codec.encode_command("getAllProperty", "getAllProperty") == protocol.build_epp_frame(
        0x01, b"\x4d\x01"
    )
    assert codec.encode_command("resn1TimeHH", 8) is None

    for bad_temp in (True, float("nan"), float("inf"), "abc"):
        with pytest.raises(protocol.HaierLocalProtocolError):
            codec.encode_command("targetTemperature", bad_temp)
    for bad_mode in (True, 0, 16, float("nan"), "turbo", "1.5"):
        with pytest.raises(protocol.HaierLocalProtocolError):
            codec.encode_command("runningMode", bad_mode)

    # Register & replace custom codec
    monkeypatch.setattr(codec_mod, "LOCAL_CODECS", list(codec_mod.LOCAL_CODECS))

    class _DummyCodec(codec_mod.LocalDeviceCodec):
        name = "dummy"

        def matches(self, product_name, product_code=None, device_type=None, wifi_type=None):
            return wifi_type == "W123"

        def decode_status(self, blob):
            return {"k": "1"}

        def encode_command(self, attr_name, value):
            return None

    c1 = _DummyCodec()
    c2 = _DummyCodec()
    codec_mod.register_local_codec(c1)
    assert codec_mod.find_local_codec(None, wifi_type="W123") is c1
    codec_mod.register_local_codec(c2)
    assert codec_mod.find_local_codec(None, wifi_type="W123") is c2


async def _start_mock_uss_server(*, auto_push: bool = True, drip_bytes: int = 0):
    words = bytearray(_SAMPLE_WORDS)
    state: dict[str, Any] = {
        "connections": 0,
        "queries_4d01": 0,
        "commands": [],
        "heartbeats": 0,
        "refuse_next": False,
        "inject_passive_before_cmd_ack": False,
        "stuff_status": False,
        "key": _TEST_KEY,
        "key_version": 5132,
        "writers": [],
        "errors": [],
    }
    sess_id = 5150
    biz_sn = 300

    async def _send_bytes(writer: asyncio.StreamWriter, payload: bytes) -> None:
        if drip_bytes > 0:
            for i in range(0, len(payload), drip_bytes):
                writer.write(payload[i : i + drip_bytes])
                await writer.drain()
                await asyncio.sleep(0)
        else:
            writer.write(payload)
            await writer.drain()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        state["connections"] += 1
        state["writers"].append(writer)
        buf = bytearray()
        speak = protocol.TYPE_BYTE_V2
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                while buf:
                    try:
                        msg, consumed = protocol.decode_uss(memoryview(buf))
                    except protocol.IncompleteUssFrameError:
                        break
                    del buf[:consumed]
                    if msg.info_type == protocol.INFO_HELLO:
                        await _send_bytes(
                            writer,
                            protocol.encode_uss(
                                protocol.INFO_HELLO_RESP,
                                msg.sn,
                                struct.pack(">II", 1, state["key_version"]),
                                type_byte=speak,
                                session=sess_id,
                            ),
                        )
                    elif msg.info_type == protocol.INFO_HELLO_DONE:
                        done_ct = protocol.biz_encrypt(1, struct.pack(">I", biz_sn), state["key"])
                        pkt = protocol.encode_uss(
                            protocol.INFO_HELLO_DONE_RESP,
                            msg.sn,
                            done_ct,
                            type_byte=speak,
                            session=sess_id,
                        )
                        if auto_push:
                            push_ct = protocol.biz_encrypt(
                                1,
                                _status_blob(0x06, bytes(words), stuff=state["stuff_status"]),
                                state["key"],
                            )
                            pkt += protocol.encode_uss(
                                protocol.INFO_BIZ,
                                0,
                                push_ct,
                                type_byte=speak,
                                flag=protocol.FLAG_BIZ_ENCRYPTED,
                                session=sess_id,
                            )
                        await _send_bytes(writer, pkt)
                    elif msg.info_type == protocol.INFO_HEARTBEAT:
                        state["heartbeats"] += 1
                        await _send_bytes(
                            writer,
                            protocol.encode_uss(
                                protocol.INFO_HEARTBEAT_RESP,
                                msg.sn,
                                b"",
                                type_byte=speak,
                                session=sess_id,
                            ),
                        )
                    elif msg.info_type == protocol.INFO_BIZ and len(msg.payload) >= 48:
                        _, body = protocol.biz_decrypt(msg.payload, state["key"])
                        parts = protocol.epp_frame_parts(body)
                        if parts is None:
                            continue
                        _ft, cmd, data = parts
                        if cmd == protocol.EPP_CMD_GET_ALL:
                            state["queries_4d01"] += 1
                            rsp_ct = protocol.biz_encrypt(
                                1, _status_blob(0x02, bytes(words)), state["key"]
                            )
                            await _send_bytes(
                                writer,
                                protocol.encode_uss(
                                    protocol.INFO_BIZ,
                                    0,
                                    rsp_ct,
                                    type_byte=speak,
                                    flag=protocol.FLAG_BIZ_ENCRYPTED,
                                    session=sess_id,
                                ),
                            )
                        elif cmd in (b"\x5d\x00", b"\x5d\x01", b"\x5d\x04", b"\x5d\x05"):
                            state["commands"].append((cmd, data))
                            if state["refuse_next"]:
                                state["refuse_next"] = False
                                epp = protocol.build_epp_frame(
                                    protocol.EPP_FRAME_TYPE_REFUSED, cmd, b"\x00\x01"
                                )
                                prefix = bytes.fromhex(
                                    "00002715000000004e56010000030200000401" + "00" * 59
                                )
                                ref_blob = prefix + struct.pack(">H", len(epp)) + epp
                                rsp_ct = protocol.biz_encrypt(1, ref_blob, state["key"])
                                await _send_bytes(
                                    writer,
                                    protocol.encode_uss(
                                        protocol.INFO_BIZ,
                                        0,
                                        rsp_ct,
                                        type_byte=speak,
                                        flag=protocol.FLAG_BIZ_ENCRYPTED,
                                        session=sess_id,
                                    ),
                                )
                                continue

                            if state["inject_passive_before_cmd_ack"]:
                                state["inject_passive_before_cmd_ack"] = False
                                passive_ct = protocol.biz_encrypt(
                                    1, _status_blob(0x06, bytes(words)), state["key"]
                                )
                                await _send_bytes(
                                    writer,
                                    protocol.encode_uss(
                                        protocol.INFO_BIZ,
                                        0,
                                        passive_ct,
                                        type_byte=speak,
                                        flag=protocol.FLAG_BIZ_ENCRYPTED,
                                        session=sess_id,
                                    ),
                                )

                            val = struct.unpack(">H", data[:2])[0]
                            if cmd == b"\x5d\x00":
                                if val:
                                    words[45] |= 0x01
                                else:
                                    words[45] &= ~0x01
                            elif cmd == b"\x5d\x01":
                                words[1] = val & 0xFF
                            elif cmd == b"\x5d\x04":
                                words[45] = (words[45] & ~0x3E) | ((val & 0x1F) << 1)
                            elif cmd == b"\x5d\x05":
                                if val:
                                    words[45] |= 0x40
                                else:
                                    words[45] &= ~0x40

                            rsp_ct = protocol.biz_encrypt(
                                1, _status_blob(0x02, bytes(words)), state["key"]
                            )
                            await _send_bytes(
                                writer,
                                protocol.encode_uss(
                                    protocol.INFO_BIZ,
                                    0,
                                    rsp_ct,
                                    type_byte=speak,
                                    flag=protocol.FLAG_BIZ_ENCRYPTED,
                                    session=sess_id,
                                ),
                            )
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception as err:
            state["errors"].append(err)
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port, state, words


async def _close_server(server: asyncio.AbstractServer, state: dict[str, Any]) -> None:
    for w in list(state["writers"]):
        if not w.is_closing():
            w.close()
    server.close()
    await server.wait_closed()
    assert state["errors"] == []


@pytest.mark.asyncio
async def test_persistent_session_partial_reads_passive_ack_and_refusal() -> None:
    codec = codec_mod.Lhpa200LocalCodec()
    server, port, state, _words = await _start_mock_uss_server(auto_push=True, drip_bytes=3)
    state["stuff_status"] = True
    statuses: list[dict[str, Any]] = []
    states: list[tuple[bool, Exception | None]] = []

    sess = session_mod.HaierUssSession(
        "127.0.0.1",
        "AABBCCDDEEFF",
        _TEST_KEY,
        decode_status=codec.decode_status,
        port=port,
        timeout=2.0,
        keepalive_s=5.0,
        expected_version=5132,
        on_status=lambda attrs, _ft: statuses.append(attrs),
        on_state=lambda up, err: states.append((up, err)),
    )
    try:
        sess.start()
        initial = await sess.wait_ready(timeout=2.0)
        assert initial["targetTemperature"] == "50"
        assert len(statuses) >= 1
        assert states[0] == (True, None)

        # Concurrent heartbeat probes must both succeed via sn correlation
        r1, r2 = await asyncio.gather(
            sess.probe_heartbeat(timeout_s=1.5),
            sess.probe_heartbeat(timeout_s=1.5),
        )
        assert r1 is not None and r2 is not None
        assert state["heartbeats"] >= 2

        # Passive push ft=0x06 before cmd ack ft=0x02 must NOT resolve send_epp prematurely
        state["inject_passive_before_cmd_ack"] = True
        frame_off = codec.encode_command("onOffStatus", False)
        assert frame_off is not None
        updated = await sess.send_epp(frame_off)
        assert updated["onOffStatus"] == "false"

        # Refusal raises HaierLocalProtocolError
        state["refuse_next"] = True
        frame_on = codec.encode_command("onOffStatus", True)
        assert frame_on is not None
        with pytest.raises(protocol.HaierLocalProtocolError, match="refused"):
            await sess.send_epp(frame_on)
    finally:
        await sess.stop()
        await _close_server(server, state)

    # Intentional stop() must NOT emit spurious on_state(False, None)
    assert all(up is True for up, _ in states)


@pytest.mark.asyncio
async def test_session_last_status_data_and_fresh_read_baseline() -> None:
    codec = codec_mod.Lhpa200LocalCodec()
    server, port, state, _words = await _start_mock_uss_server(auto_push=False)
    sess = session_mod.HaierUssSession(
        "127.0.0.1",
        "AABBCCDDEEFF",
        _TEST_KEY,
        decode_status=codec.decode_status,
        decode_epp=codec.decode_epp,
        port=port,
        timeout=2.0,
        keepalive_s=5.0,
        passive_wait_s=0.05,
        expected_version=5132,
    )
    try:
        sess.start()
        await sess.wait_ready(timeout=2.0)
        assert sess.last_status_data == _SAMPLE_WORDS
        before = state["queries_4d01"]
        fresh = await sess.async_read_status_data(timeout=1.5)
        assert fresh == _SAMPLE_WORDS
        assert sess.last_status_data == _SAMPLE_WORDS
        assert state["queries_4d01"] == before + 1
    finally:
        await sess.stop()
        await _close_server(server, state)
    assert sess.last_status_data is None


@pytest.mark.asyncio
async def test_persistent_session_active_4d01_and_keepalive_reconnect() -> None:
    codec = codec_mod.Lhpa200LocalCodec()
    server, port, state, _words = await _start_mock_uss_server(auto_push=False)
    states: list[tuple[bool, Exception | None]] = []
    sess = session_mod.HaierUssSession(
        "127.0.0.1",
        "AABBCCDDEEFF",
        _TEST_KEY,
        decode_status=codec.decode_status,
        port=port,
        timeout=2.0,
        keepalive_s=0.15,
        passive_wait_s=0.04,
        transient_retry_s=0.03,
        on_state=lambda up, err: states.append((up, err)),
    )
    try:
        sess.start()
        initial = await sess.wait_ready(timeout=2.0)
        assert initial["currentTemperature"] == "49"
        assert state["queries_4d01"] >= 1

        # Wait for at least one periodic keepalive 4D01 cycle
        deadline = time.monotonic() + 1.5
        while state["queries_4d01"] < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert state["queries_4d01"] >= 2

        # Single transient server drop reconnects silently WITHOUT emitting False
        for w in list(state["writers"]):
            if not w.is_closing():
                w.close()
        deadline = time.monotonic() + 2.5
        while state["connections"] < 2 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        while not sess.connected and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert state["connections"] >= 2
        assert sess.connected
        assert all(up is True for up, _ in states)

        # Repeated transient drops (>2 within 30s) escalate and emit on_state(False, ...)
        for target_conns in (3, 4):
            for w in list(state["writers"]):
                if not w.is_closing():
                    w.close()
            deadline = time.monotonic() + 2.5
            while (
                state["connections"] < target_conns or not sess.connected
            ) and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
        assert any(up is False for up, _ in states)
    finally:
        await sess.stop()
        await _close_server(server, state)


@pytest.mark.asyncio
async def test_persistent_session_key_rotation_and_rediscover() -> None:
    codec = codec_mod.Lhpa200LocalCodec()
    new_key = "ffeeddccbbaa99887766554433221100"
    server, port, state, _words = await _start_mock_uss_server(auto_push=True)
    state["key"] = new_key
    state["key_version"] = 5133
    rotations: list[tuple[int | None, int | None]] = []

    async def on_rotated(dev_ver: int | None, held_ver: int | None) -> tuple[str, int | None]:
        rotations.append((dev_ver, held_ver))
        return new_key, 5133

    sess = session_mod.HaierUssSession(
        "127.0.0.1",
        "AABBCCDDEEFF",
        _TEST_KEY,
        decode_status=codec.decode_status,
        port=port,
        timeout=2.0,
        keepalive_s=5.0,
        key_rotation_retry_s=0.05,
        expected_version=5132,
        on_key_rotated=on_rotated,
    )
    try:
        sess.start()
        initial = await sess.wait_ready(timeout=2.0)
        assert initial["currentTemperature"] == "49"
        assert rotations == [(5133, 5132)]
        assert sess.localkey_version == 5133
    finally:
        await sess.stop()
        await _close_server(server, state)


@pytest.mark.asyncio
async def test_resource_efficiency_slots_cipher_fast_discovery_and_keepalive_hb() -> None:
    codec = codec_mod.Lhpa200LocalCodec()
    assert not hasattr(codec, "__dict__")

    # Default keepalive is 9.0s (safe margin under module ~17s INFO_BIZ watchdog)
    default_sess = session_mod.HaierUssSession(
        "127.0.0.1",
        "AABBCCDDEEFF",
        _TEST_KEY,
        decode_status=codec.decode_status,
    )
    assert default_sess.keepalive_s == 9.0

    # decode_uss releases temporary memoryview on incomplete frame so bytearray remains resizable
    partial_buf = bytearray(b"\x00\x00\xea\x60")
    try:
        protocol.decode_uss(partial_buf)
    except protocol.IncompleteUssFrameError as caught_incomplete:
        saved_exc = caught_incomplete
    partial_buf.extend(b"\x00" * 16)
    assert saved_exc is not None and len(partial_buf) == 20

    # build_epp_frame zero-copy checksum matches explicit computation when payload contains 0xFF
    epp_with_ff = protocol.build_epp_frame(protocol.EPP_FRAME_TYPE_CTRL, b"\x5d\x09", b"\xff\x01\xff")
    assert epp_with_ff.endswith(bytes([(13 + 0x5D + 0x09 + 0x01 + 0xFF + 0x01 + 0xFF + 2 * 0x55) & 0xFF]))

    sess = session_mod.HaierUssSession(
        "127.0.0.1",
        "AABBCCDDEEFF",
        _TEST_KEY,
        decode_status=codec.decode_status,
        port=1,
        timeout=0.3,
        keepalive_s=0.1,
    )
    assert not hasattr(sess, "__dict__")
    c1 = sess._get_cipher()
    assert sess._get_cipher() is c1
    sess.local_key = "ff" * 16
    assert sess._aes_cipher is None
    assert sess._get_cipher() is not c1

    # _last_error must not retain __traceback__, and stop() clears it
    err = RuntimeError("boom")
    try:
        raise err
    except RuntimeError as caught:
        sess._last_error = caught.with_traceback(None)
    assert sess._last_error.__traceback__ is None
    await sess.stop()
    assert sess._last_error is None

    # Early exit when expected_device_ids all respond (< 0.5s vs 2.0s full timeout)
    class _FastResponder(asyncio.DatagramProtocol):
        def __init__(self) -> None:
            self.transport: asyncio.DatagramTransport | None = None

        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            self.transport = transport  # type: ignore[assignment]

        def datagram_received(self, _data: bytes, addr: tuple[str, int]) -> None:
            assert self.transport is not None
            self.transport.sendto(
                _build_udisc_reply("AABBCCDDEEFF", embedded_host="127.0.0.1", port=56800),
                addr,
            )

    loop = asyncio.get_running_loop()
    resp_transport, _ = await loop.create_datagram_endpoint(
        _FastResponder, local_addr=("127.0.0.1", 0)
    )
    try:
        udp_port = resp_transport.get_extra_info("socket").getsockname()[1]
        t0 = time.monotonic()
        found = await discovery.async_udiscovery_discover(
            timeout=2.0,
            broadcast_addrs=("127.0.0.1",),
            expected_device_ids=("aa:bb:cc:dd:ee:ff",),
            port=udp_port,
            retries=2,
        )
        elapsed = time.monotonic() - t0
        assert "AABBCCDDEEFF" in found
        assert elapsed < 0.6
    finally:
        resp_transport.close()

    # Keepalive avoids redundant 0xEA64 heartbeat on every 4D01 cycle when on_rtt is None
    server, port, state, _words = await _start_mock_uss_server(auto_push=False)
    sess2 = session_mod.HaierUssSession(
        "127.0.0.1",
        "AABBCCDDEEFF",
        _TEST_KEY,
        decode_status=codec.decode_status,
        port=port,
        timeout=2.0,
        keepalive_s=0.1,
        passive_wait_s=0.03,
    )
    try:
        sess2.start()
        await sess2.wait_ready(timeout=2.0)
        deadline = time.monotonic() + 1.5
        while state["queries_4d01"] < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert state["queries_4d01"] >= 3
        assert state["heartbeats"] == 0
    finally:
        await sess2.stop()
        await _close_server(server, state)


@pytest.mark.parametrize("frame_type", [protocol.EPP_FRAME_TYPE_REPORT, protocol.EPP_FRAME_TYPE_RESP])
def test_bcd_345_only_reports_two_temperatures_and_raw_levels(frame_type: int) -> None:
    codec = codec_mod.find_local_codec(" bcd-345wllfdd9cw1u1 ")
    assert isinstance(codec, codec_mod.Bcd345LocalCodec)
    # Synthetic: make the display values differ from the selected settings.
    # Other zones and flags must not be inferred from the similar 645 layout.
    data = bytearray(54)
    data[:3] = bytes([38, 16, 43])
    data[6:10] = bytes([8, 9, 21, 35])
    data[13], data[15] = 0x0A, 0x07
    assert codec.decode_status(_status_blob(frame_type, bytes(data))) == {
        "refrigeratorTemperatureC": "0",
        "freezerTemperatureC": "-22",
        "refrigeratorTargetTempLevel": "8",
        "freezerTargetTempLevel": "9",
    }
    assert not codec.group_write
    assert codec.encode_command("refrigeratorTargetTempLevel", "4") is None
    assert codec.encode_command("quickFreezingMode", "true") is None


def test_bcd_345_requires_exact_model_and_valid_status() -> None:
    model = "BCD-345WLLFDD9CW1U1"
    for other in (None, "", model + "-A", model[:-1]):
        assert codec_mod.find_local_codec(other, product_code="B00UUC000") is None
    codec = codec_mod.find_local_codec(model)
    assert codec is not None
    for size in (53, 55):
        assert codec.decode_status(_status_blob(words=bytes(size))) is None
    assert codec.decode_status(_status_blob(protocol.EPP_FRAME_TYPE_REFUSED, bytes(54))) is None
    assert codec.decode_epp(protocol.EPP_FRAME_TYPE_RESP, protocol.EPP_RPT_ALARM, bytes(54)) is None
    broken = bytearray(_status_blob(words=bytes(54)))
    broken[-1] ^= 1
    assert codec.decode_status(bytes(broken)) is None


def test_bcd_345_field_bounds_are_independent() -> None:
    codec = codec_mod.Bcd345LocalCodec()
    data = bytearray(54)
    data[:2] = bytes([0, 88])
    data[6:8] = bytes([2, 16])
    assert codec.decode_status(_status_blob(words=bytes(data))) == {
        "refrigeratorTemperatureC": "-38",
        "freezerTemperatureC": "50",
        "refrigeratorTargetTempLevel": "2",
        "freezerTargetTempLevel": "16",
    }
    data[:2] = bytes([89, 90])
    data[6:8] = bytes([10, 6])
    assert codec.decode_status(_status_blob(words=bytes(data))) == {
        "refrigeratorTargetTempLevel": "10",
        "freezerTargetTempLevel": "6",
    }
    for levels in ((1, 17), (11, 5)):
        data[6:8] = bytes(levels)
        assert codec.decode_status(_status_blob(words=bytes(data))) is None


@pytest.mark.parametrize("frame_type", [protocol.EPP_FRAME_TYPE_REPORT, protocol.EPP_FRAME_TYPE_RESP])
def test_casarte_645_status_and_cloud_writes(frame_type: int) -> None:
    codec = codec_mod.find_local_codec(" bcd-645wgctdm7y9u1 ")
    assert isinstance(codec, codec_mod.Casarte645LocalCodec)
    assert not codec.group_write
    assert codec_mod.find_local_codec("BCD-645WGCTDM7Y9U1-A") is None
    assert codec_mod.find_local_codec(None, device_type="0121") is None

    # Synthetic payload with different values in each compartment.
    data = bytearray(54)
    data[:3] = bytes([41, 17, 39])
    data[6:10] = bytes([4, 9, 32, 37])
    data[13:16] = bytes([0x08, 0x80, 0x45])
    data[18], data[20], data[24] = 0x10, 0x02, 0x40
    assert codec.decode_status(_status_blob(frame_type, bytes(data))) == {
        "refrigeratorTemperatureC": "3",
        "freezerTemperatureC": "-21",
        "vtRoomTemperature": "1",
        "refrigeratorTargetTempLevel": "4",
        "freezerTargetTempLevel": "9",
        "vtRoomTargetTempLevel": "32",
        "vtRoom2TargetTempLevel": "37",
        "refrigeratorDoorStatus": "true",
        "refrigerator2DoorStatus": "false",
        "freezerDoorStatus": "false",
        "vtRoomDoorStatus": "true",
        "quickFreezingMode": "true",
        "intelligenceMode": "false",
        "humanSensingStatus": "true",
        "humanSensingResult": "1",
        "travelMode": "true",
        "refSterilizationModuleStatus": "true",
        "daypartingElectricityStatus": "true",
    }
    assert codec.encode_command("quickFreezingMode", "true") is None
    assert codec.encode_command("vtRoomTargetTempLevel", "13") is None


@pytest.mark.parametrize(
    "index, mask, door",
    [(15, 1, "refrigerator"), (15, 2, "freezer"), (15, 4, "vtRoom"), (17, 2, "refrigerator2")],
)
def test_casarte_645_independent_doors(index: int, mask: int, door: str) -> None:
    data = bytearray(54)
    data[index] = mask
    status = codec_mod.Casarte645LocalCodec().decode_status(_status_blob(words=bytes(data)))
    assert [k for k, v in status.items() if k.endswith("DoorStatus") and v == "true"] == [door + "DoorStatus"]


def test_casarte_645_rejects_unrecognized_frames_and_out_of_range_values() -> None:
    codec = codec_mod.Casarte645LocalCodec()
    data = bytearray(54)
    data[:3] = bytes([0, 88, 89])
    data[6:10] = bytes([1, 17, 37, 32])
    status = codec.decode_status(_status_blob(words=bytes(data)))
    assert status["refrigeratorTemperatureC"] == "-38"
    assert status["freezerTemperatureC"] == "50"
    assert "vtRoomTemperature" not in status
    assert not any(k.endswith("TargetTempLevel") for k in status)
    assert codec.decode_status(_status_blob(words=bytes(53))) is None
    assert codec.decode_status(_status_blob(words=bytes(55))) is None
    assert codec.decode_status(_status_blob(0x03, bytes(data))) is None
    assert codec.decode_epp(0x06, protocol.EPP_RPT_ALARM, bytes(data)) is None
    broken = bytearray(_status_blob(words=bytes(data)))
    broken[-1] ^= 1
    assert codec.decode_status(bytes(broken)) is None
