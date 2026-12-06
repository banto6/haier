"""Unit and loopback integration tests for Haier uSS v2 local LAN control."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
from pathlib import Path
import struct
import sys
import types
from typing import Any
import zlib

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CORE_DIR = _REPO_ROOT / "custom_components" / "haier" / "core"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _ensure_ha_stubs() -> None:
    """Install minimal Home Assistant stubs so core modules can be tested standalone."""
    if "custom_components" not in sys.modules:
        pkg = types.ModuleType("custom_components")
        pkg.__path__ = [str(_REPO_ROOT / "custom_components")]
        sys.modules["custom_components"] = pkg
    if "custom_components.haier" not in sys.modules:
        haier_pkg = types.ModuleType("custom_components.haier")
        haier_pkg.__path__ = [str(_REPO_ROOT / "custom_components" / "haier")]
        haier_pkg.DOMAIN = "haier"
        sys.modules["custom_components.haier"] = haier_pkg
    if "custom_components.haier.const" not in sys.modules:
        const_mod = types.ModuleType("custom_components.haier.const")
        const_mod.DOMAIN = "haier"
        sys.modules["custom_components.haier.const"] = const_mod
    if "custom_components.haier.core" not in sys.modules:
        core_pkg = types.ModuleType("custom_components.haier.core")
        core_pkg.__path__ = [str(_CORE_DIR)]
        sys.modules["custom_components.haier.core"] = core_pkg

    if "homeassistant" not in sys.modules:
        ha = types.ModuleType("homeassistant")
        ha_core = types.ModuleType("homeassistant.core")
        ha_helpers = types.ModuleType("homeassistant.helpers")
        ha_storage = types.ModuleType("homeassistant.helpers.storage")

        class _FakeBus:
            def __init__(self) -> None:
                self.events: list[tuple[str, dict[str, Any]]] = []

            def fire(self, event_type: str, data: dict[str, Any]) -> None:
                self.events.append((event_type, data))

            def async_listen(self, _event_type: str, _cb: Any) -> Any:
                return lambda: None

        class HomeAssistant:
            def __init__(self) -> None:
                self.bus = _FakeBus()
                self.data: dict[str, Any] = {}
                self._stores: dict[str, Any] = {}

        class Store:
            def __init__(self, hass: HomeAssistant, _version: int, key: str) -> None:
                self._hass = hass
                self._key = key

            async def async_load(self) -> Any:
                return self._hass._stores.get(self._key)

            async def async_save(self, data: Any) -> None:
                self._hass._stores[self._key] = json.loads(json.dumps(data))

            async def async_remove(self) -> None:
                self._hass._stores.pop(self._key, None)

        ha_core.HomeAssistant = HomeAssistant
        ha_core.CALLBACK_TYPE = Any
        ha_core.Event = Any
        ha_storage.Store = Store

        sys.modules["homeassistant"] = ha
        sys.modules["homeassistant.core"] = ha_core
        sys.modules["homeassistant.helpers"] = ha_helpers
        sys.modules["homeassistant.helpers.storage"] = ha_storage

    if "custom_components.haier.core.device" not in sys.modules:
        dev_mod = types.ModuleType("custom_components.haier.core.device")

        class HaierDevice:
            def __init__(
                self,
                device_id: str,
                product_name: str = "LHPA200-1.0HU1",
                product_code: str = "GK0GXP009",
                device_type: str = "20001005",
            ) -> None:
                self.id = device_id
                self.product_name = product_name
                self.product_code = product_code
                self.type = device_type

        dev_mod.HaierDevice = HaierDevice
        sys.modules["custom_components.haier.core.device"] = dev_mod


_ensure_ha_stubs()
local_uss = _load_module("custom_components.haier.core.local_uss", _CORE_DIR / "local_uss.py")
local_codec = _load_module("custom_components.haier.core.local_codec", _CORE_DIR / "local_codec.py")
event_mod = _load_module("custom_components.haier.core.event", _CORE_DIR / "event.py")
local_gateway = _load_module("custom_components.haier.core.local_gateway", _CORE_DIR / "local_gateway.py")

from homeassistant.core import HomeAssistant  # noqa: E402
from custom_components.haier.core.device import HaierDevice  # noqa: E402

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


def _status_blob(ft: int = 0x06, words: bytes = _SAMPLE_WORDS) -> bytes:
    epp = local_uss.build_epp_frame(ft, local_uss.EPP_RPT_STATUS, words)
    prefix = bytes.fromhex("00002715000000004e56010000030200000401" + "00" * 59)
    return prefix + struct.pack(">H", len(epp)) + epp


def test_uss_framing_crypto_and_version_check() -> None:
    pkt = local_uss.hello_frame("aa:bb:cc:dd:ee:ff", sn=1)
    msg, consumed = local_uss.decode_uss(pkt)
    assert consumed == len(pkt)
    assert msg.info_type == local_uss.INFO_HELLO
    assert msg.sn == 1
    assert msg.payload == b"AABBCCDDEEFF".ljust(32, b"\x00")

    blob = _status_blob()
    ct = local_uss.biz_encrypt(784, blob, _TEST_KEY, pre4=b"12345")
    assert ct.endswith(b"12345")
    sn, plain = local_uss.biz_decrypt(ct, _TEST_KEY)
    assert sn == 784
    assert plain == blob

    with pytest.raises(local_uss.HaierLocalProtocolError, match="localKey"):
        local_uss.biz_decrypt(ct, "ff" * 16)

    resp = local_uss.UssMessage(
        info_type=local_uss.INFO_HELLO_RESP,
        info_code=local_uss.USS_CODE_BASE + local_uss.INFO_HELLO_RESP,
        type_byte=local_uss.TYPE_BYTE_V2,
        flag=0,
        sn=1,
        session=42,
        payload=struct.pack(">II", 1, 5133),
    )
    assert local_uss.parse_hello_resp(resp, expected_version=5133) == (42, 5133)
    with pytest.raises(local_uss.LocalKeyRotatedError) as exc_info:
        local_uss.parse_hello_resp(resp, expected_version=5132)
    assert exc_info.value.device_version == 5133
    assert exc_info.value.held_version == 5132


def test_epp_stuffing_checksum_cae_and_bitfield() -> None:
    assert (
        local_uss.build_epp_frame(0x01, b"\x5d\x23", b"\x00\x02").hex()
        == "ffff0c000000000000015d2300028f"
    )
    assert (
        local_uss.build_epp_frame(local_uss.EPP_FRAME_TYPE_CTRL, local_uss.EPP_CMD_GET_ALL).hex()
        == "ffff0a000000000000014d0159"
    )

    with_ff = b"\xff\xff\x06\x01\xff\x02\xaa"
    stuffed = local_uss.stuff_epp(with_ff)
    assert stuffed == b"\xff\xff\x06\x01\xff\x55\x02\xaa"
    assert local_uss.destuff_epp(b"\x00" * 10 + stuffed) == b"\x00" * 10 + with_ff

    cae = local_uss.build_cae_op_request(
        local_uss.build_epp_frame(0x01, b"\x4d\x01"), "aabbccddeeff", counter=3
    )
    assert cae[:4] == b"\x00\x00\x27\x14"
    assert cae[40:72] == b"AABBCCDDEEFF".ljust(32, b"\x00")
    assert local_uss.read_epp_field(b"\x31\x14", 1, 8, 8) == 0x31
    assert local_uss.read_epp_field(b"\x31\x14", 1, 0, 8) == 0x14


def test_udiscovery_query_and_reply_parse() -> None:
    q = local_uss.build_udiscovery_query()
    assert len(q) == 77
    assert q[:5] == b"Haier"

    buf = bytearray(0x135)
    buf[0:5] = b"Haier"
    struct.pack_into(">I", buf, 5, 0x684D)
    buf[0x15:0x21] = b"AABBCCDDEEFF"
    buf[0x25:0x29] = b"\x01\x02\x03\x04"
    struct.pack_into(">I", buf, 0x45, 1)
    buf[0x49] = 0x03
    buf[0x4A] = 4
    struct.pack_into(">I", buf, 0x4B, 1)
    # Leave host field blank at 0xE5..0xF5 to test source_host fallback.
    struct.pack_into(">H", buf, 0xF5, 56800)
    buf[0xFD:0x102] = b"5.1.0"
    buf[0x105:0x10B] = b"FW0001"
    buf[0x115:0x11B] = b"uSSv2!"

    info = local_uss.parse_udiscovery_reply(bytes(buf), source_host="192.0.2.10")
    assert info is not None
    assert info.device_id == "AABBCCDDEEFF"
    assert info.host == "192.0.2.10"
    assert info.port == 56800
    assert info.cloud_state == 1
    assert info.sdk_version == "5.1.0"
    assert info.firmware == ("FW0001",)


def test_china_gateway_auth_and_devlocalkey_parsing() -> None:
    user, pw = local_uss.derive_gateway_auth("12345678")
    assert user == "0112345678"
    assert len(pw) == 32

    req_obj = json.loads(
        local_uss.localkey_request_payload("aa:bb:cc:dd:ee:ff", "tok-1", sn=99)
    )
    assert req_obj["type"] == "devLocalkey"
    assert req_obj["tokens"] == ["tok-1"]
    inner = json.loads(base64.b64decode(req_obj["data"]).decode("utf-8"))
    assert inner == {"sn": "99", "dev": "AABBCCDDEEFF", "flag": 0}

    plain_reply = json.dumps(
        {
            "type": "devLocalkey",
            "data": base64.b64encode(
                json.dumps({"key": _TEST_KEY, "vers": 5132, "errNo": 0}).encode("utf-8")
            ).decode("ascii"),
        }
    )
    assert local_uss.parse_localkey_response(plain_reply) == (_TEST_KEY, 5132, 0)

    gz_blob = zlib.compress(
        json.dumps({"localkey": _TEST_KEY, "localkey_vers": 5133, "errNo": 0}).encode("utf-8"),
        wbits=16 + zlib.MAX_WBITS,
    )
    gz_reply = json.dumps(
        {
            "type": "devLocalkey",
            "data": base64.b64encode(gz_blob).decode("ascii"),
        }
    )
    assert local_uss.parse_localkey_response(gz_reply) == (_TEST_KEY, 5133, 0)

    err_reply = json.dumps(
        {
            "type": "devLocalkey",
            "data": base64.b64encode(json.dumps({"errNo": -100}).encode("utf-8")).decode("ascii"),
        }
    )
    assert local_uss.parse_localkey_response(err_reply) == (None, None, -100)


def test_lhpa200_codec_decode_encode_and_registry() -> None:
    codec = local_codec.find_local_codec("LHPA200-1.0HU1")
    assert codec is not None
    assert local_codec.find_local_codec(None, "GK0GXP009") is codec
    assert local_codec.find_local_codec("UNKNOWN-MODEL") is None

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

    words_heating = bytearray(_SAMPLE_WORDS)
    words_heating[45] = 0x82  # w23 low byte: power=0, mode=1('2'), workStatus=1('2')
    heating_decoded = codec.decode_status(_status_blob(words=bytes(words_heating)))
    assert heating_decoded is not None
    assert heating_decoded["workStatus"] == "2"
    assert heating_decoded["onOffStatus"] == "false"

    assert codec.encode_command("onOffStatus", True) == local_uss.build_epp_frame(
        0x01, b"\x5d\x00", b"\x00\x01"
    )
    assert codec.encode_command("onOffStatus", "false") == local_uss.build_epp_frame(
        0x01, b"\x5d\x00", b"\x00\x00"
    )
    assert codec.encode_command("targetTemperature", 100) == local_uss.build_epp_frame(
        0x01, b"\x5d\x01", struct.pack(">H", 45)
    )
    assert codec.encode_command("targetTemperature", "20") == local_uss.build_epp_frame(
        0x01, b"\x5d\x01", struct.pack(">H", 5)
    )
    assert codec.encode_command("runningMode", "2") == local_uss.build_epp_frame(
        0x01, b"\x5d\x04", b"\x00\x01"
    )
    assert codec.encode_command("dualHeaterMode", "true") == local_uss.build_epp_frame(
        0x01, b"\x5d\x05", b"\x00\x01"
    )
    assert codec.encode_command("getAllProperty", "getAllProperty") == local_uss.build_epp_frame(
        0x01, b"\x4d\x01"
    )
    assert codec.encode_command("resn1TimeHH", 8) is None


async def _start_mock_uss_server(*, auto_push: bool = True):
    words = bytearray(_SAMPLE_WORDS)
    state: dict[str, Any] = {
        "connections": 0,
        "queries_4d01": 0,
        "heartbeats": 0,
        "refuse_next": False,
        "key": _TEST_KEY,
        "key_version": 5132,
        "writers": [],
    }
    sess_id = 5150
    biz_sn = 300

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        state["connections"] += 1
        state["writers"].append(writer)
        buf = bytearray()
        speak = local_uss.TYPE_BYTE_V2
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                while buf:
                    try:
                        msg, consumed = local_uss.decode_uss(bytes(buf))
                    except local_uss.HaierLocalProtocolError as err:
                        if "incomplete" in str(err):
                            break
                        return
                    del buf[:consumed]
                    if msg.info_type == local_uss.INFO_HELLO:
                        writer.write(
                            local_uss.encode_uss(
                                local_uss.INFO_HELLO_RESP,
                                msg.sn,
                                struct.pack(">II", 1, state["key_version"]),
                                type_byte=speak,
                                session=sess_id,
                            )
                        )
                        await writer.drain()
                    elif msg.info_type == local_uss.INFO_HELLO_DONE:
                        done_ct = local_uss.biz_encrypt(1, struct.pack(">I", biz_sn), state["key"])
                        pkt = local_uss.encode_uss(
                            local_uss.INFO_HELLO_DONE_RESP,
                            msg.sn,
                            done_ct,
                            type_byte=speak,
                            session=sess_id,
                        )
                        if auto_push:
                            push_ct = local_uss.biz_encrypt(
                                1, _status_blob(0x06, bytes(words)), state["key"]
                            )
                            pkt += local_uss.encode_uss(
                                local_uss.INFO_BIZ,
                                0,
                                push_ct,
                                type_byte=speak,
                                flag=local_uss.FLAG_BIZ_ENCRYPTED,
                                session=sess_id,
                            )
                        writer.write(pkt)
                        await writer.drain()
                    elif msg.info_type == local_uss.INFO_HEARTBEAT:
                        state["heartbeats"] += 1
                        writer.write(
                            local_uss.encode_uss(
                                local_uss.INFO_HEARTBEAT_RESP,
                                msg.sn,
                                b"",
                                type_byte=speak,
                                session=sess_id,
                            )
                        )
                        await writer.drain()
                    elif msg.info_type == local_uss.INFO_BIZ and len(msg.payload) >= 48:
                        _, body = local_uss.biz_decrypt(msg.payload, state["key"])
                        parts = local_uss.epp_frame_parts(body)
                        if parts is None:
                            continue
                        _ft, cmd, data = parts
                        if cmd == local_uss.EPP_CMD_GET_ALL:
                            state["queries_4d01"] += 1
                            rsp_ct = local_uss.biz_encrypt(
                                1, _status_blob(0x02, bytes(words)), state["key"]
                            )
                            writer.write(
                                local_uss.encode_uss(
                                    local_uss.INFO_BIZ,
                                    0,
                                    rsp_ct,
                                    type_byte=speak,
                                    flag=local_uss.FLAG_BIZ_ENCRYPTED,
                                    session=sess_id,
                                )
                            )
                            await writer.drain()
                        elif cmd == b"\x5d\x00":
                            if state["refuse_next"]:
                                state["refuse_next"] = False
                                epp = local_uss.build_epp_frame(
                                    local_uss.EPP_FRAME_TYPE_REFUSED, b"\x5d\x00", b"\x00\x01"
                                )
                                prefix = bytes.fromhex(
                                    "00002715000000004e56010000030200000401" + "00" * 59
                                )
                                ref_blob = prefix + struct.pack(">H", len(epp)) + epp
                                rsp_ct = local_uss.biz_encrypt(1, ref_blob, state["key"])
                            else:
                                val = struct.unpack(">H", data[:2])[0]
                                if val:
                                    words[45] |= 0x01
                                else:
                                    words[45] &= ~0x01
                                rsp_ct = local_uss.biz_encrypt(
                                    1, _status_blob(0x02, bytes(words)), state["key"]
                                )
                            writer.write(
                                local_uss.encode_uss(
                                    local_uss.INFO_BIZ,
                                    0,
                                    rsp_ct,
                                    type_byte=speak,
                                    flag=local_uss.FLAG_BIZ_ENCRYPTED,
                                    session=sess_id,
                                )
                            )
                            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port, state, words


@pytest.mark.asyncio
async def test_persistent_session_passive_push_command_and_refusal() -> None:
    codec = local_codec.Lhpa200LocalCodec()
    server, port, state, _words = await _start_mock_uss_server(auto_push=True)
    statuses: list[dict[str, Any]] = []
    states: list[tuple[bool, Exception | None]] = []

    sess = local_uss.HaierUssSession(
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
        assert sess.connected
        assert states[0] == (True, None)

        rtt = await sess.probe_heartbeat(timeout_s=1.5)
        assert rtt is not None and rtt > 0
        assert state["heartbeats"] >= 1

        frame_off = codec.encode_command("onOffStatus", False)
        assert frame_off is not None
        updated = await sess.send_epp(frame_off)
        assert updated["onOffStatus"] == "false"

        state["refuse_next"] = True
        frame_on = codec.encode_command("onOffStatus", True)
        assert frame_on is not None
        with pytest.raises(local_uss.HaierLocalProtocolError, match="refused"):
            await sess.send_epp(frame_on)
    finally:
        await sess.stop()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_persistent_session_active_4d01_when_no_passive_push() -> None:
    codec = local_codec.Lhpa200LocalCodec()
    server, port, state, _words = await _start_mock_uss_server(auto_push=False)
    sess = local_uss.HaierUssSession(
        "127.0.0.1",
        "AABBCCDDEEFF",
        _TEST_KEY,
        decode_status=codec.decode_status,
        port=port,
        timeout=2.0,
        keepalive_s=5.0,
    )
    try:
        sess.start()
        initial = await sess.wait_ready(timeout=2.5)
        assert initial["currentTemperature"] == "49"
        assert state["queries_4d01"] >= 1
    finally:
        await sess.stop()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_persistent_session_key_rotation_recovery() -> None:
    codec = local_codec.Lhpa200LocalCodec()
    new_key = "ffeeddccbbaa99887766554433221100"
    server, port, state, _words = await _start_mock_uss_server(auto_push=True)
    state["key"] = new_key
    state["key_version"] = 5133
    rotations: list[tuple[int | None, int | None]] = []

    async def on_rotated(dev_ver: int | None, held_ver: int | None) -> tuple[str, int | None]:
        rotations.append((dev_ver, held_ver))
        return new_key, 5133

    sess = local_uss.HaierUssSession(
        "127.0.0.1",
        "AABBCCDDEEFF",
        _TEST_KEY,
        decode_status=codec.decode_status,
        port=port,
        timeout=2.0,
        keepalive_s=5.0,
        expected_version=5132,
        on_key_rotated=on_rotated,
    )
    try:
        sess.start()
        initial = await sess.wait_ready(timeout=3.5)
        assert initial["currentTemperature"] == "49"
        assert rotations == [(5133, 5132)]
        assert sess.localkey_version == 5133
    finally:
        await sess.stop()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_local_gateway_routing_fallback_and_availability(monkeypatch: pytest.MonkeyPatch) -> None:
    hass = HomeAssistant()
    hass.data["haier"] = {"gateway_connected": True}
    dev_id = "aaBBccDDeeFF"
    device = HaierDevice(dev_id, "LHPA200-1.0HU1", "GK0GXP009")
    server, port, _state, _words = await _start_mock_uss_server(auto_push=True)

    async def fake_discover(**_kwargs: Any) -> dict[str, Any]:
        return {
            "AABBCCDDEEFF": local_uss.UDiscoveryInfo(
                device_id=dev_id,
                host="127.0.0.1",
                port=port,
            )
        }

    async def fake_fetch_key(token: str, did: str) -> tuple[str, int | None]:
        assert token == "test-token"
        assert did == dev_id
        return _TEST_KEY, 5132

    monkeypatch.setattr(local_gateway, "async_udiscovery_discover", fake_discover)
    monkeypatch.setattr(local_gateway, "fetch_china_local_key", fake_fetch_key)

    gw = local_gateway.HaierLocalGateway(hass, lambda: "test-token", extra_hosts=("127.0.0.1",))
    try:
        await gw.async_start([device])
        entry = gw._sessions["AABBCCDDEEFF"]
        await entry.session.wait_ready(timeout=2.0)

        assert gw.is_device_connected(dev_id)
        data_events = [
            e for name, e in hass.bus.events if name == f"haier_{event_mod.EVENT_DEVICE_DATA_CHANGED}"
        ]
        assert data_events and data_events[0]["deviceId"] == dev_id

        # Cached key persisted cleanly.
        cached = await gw._store.async_load()
        assert cached["AABBCCDDEEFF"]["local_key"] == _TEST_KEY

        # Supported command routes locally.
        assert await gw.async_try_send_command(dev_id, {"onOffStatus": False}) is True

        # Mixed payload containing unsupported attribute falls back atomically without partial send.
        assert (
            await gw.async_try_send_command(
                dev_id, {"targetTemperature": 55, "resn1TimeHH": 8}
            )
            is False
        )

        # Transient LAN drop should NOT fire offline while cloud gateway_connected is True.
        before_offline = [
            e
            for name, e in hass.bus.events
            if name == f"haier_{event_mod.EVENT_DEVICE_ONLINE_CHANGED}" and e["online"] is False
        ]
        assert before_offline == []
        await entry.session.stop()
        mid_offline = [
            e
            for name, e in hass.bus.events
            if name == f"haier_{event_mod.EVENT_DEVICE_ONLINE_CHANGED}" and e["online"] is False
        ]
        assert mid_offline == []

        # Disconnected session falls back to cloud.
        assert await gw.async_try_send_command(dev_id, {"onOffStatus": True}) is False

        # When cloud is also disconnected, local drop emits offline.
        hass.data["haier"]["gateway_connected"] = False
        on_state = entry.session._on_state
        assert on_state is not None
        on_state(False, RuntimeError("drop"))
        after_offline = [
            e
            for name, e in hass.bus.events
            if name == f"haier_{event_mod.EVENT_DEVICE_ONLINE_CHANGED}" and e["online"] is False
        ]
        assert len(after_offline) == 1
        assert after_offline[0]["deviceId"] == dev_id
    finally:
        await gw.async_stop()
        server.close()
        await server.wait_closed()
