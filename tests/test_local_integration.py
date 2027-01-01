"""Home Assistant integration tests for Haier local uSS v2 wiring (real HA Core)."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import struct
import sys
import time
from types import MappingProxyType, SimpleNamespace
from typing import Any
import zlib

import pytest

pytest.importorskip("homeassistant")

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from homeassistant import loader  # noqa: E402
from homeassistant.config_entries import ConfigEntries, ConfigEntry  # noqa: E402
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform  # noqa: E402
from homeassistant.core import HomeAssistant, ServiceCall, callback  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402

import custom_components.haier as haier_init  # noqa: E402
from custom_components.haier.config_flow import (  # noqa: E402
    OptionsFlowHandler,
    _parse_local_hosts,
)
from custom_components.haier.const import DOMAIN  # noqa: E402
from custom_components.haier.core.attribute import HaierAttribute  # noqa: E402
from custom_components.haier.core.config import LocalControlConfig  # noqa: E402
from custom_components.haier.core.device import HaierDevice  # noqa: E402
from custom_components.haier.core.device_gateway import HaierDeviceGateway  # noqa: E402
from custom_components.haier.core.event import (  # noqa: E402
    EVENT_DEVICE_CONTROL,
    EVENT_DEVICE_DATA_CHANGED,
    EVENT_DEVICE_ONLINE_CHANGED,
    EVENT_GATEWAY_DISCONNECTED,
    fire_event,
)
from custom_components.haier.core.local import (  # noqa: E402
    EPP_CMD_GET_ALL,
    EPP_RPT_STATUS,
    FLAG_BIZ_ENCRYPTED,
    INFO_BIZ,
    INFO_HEARTBEAT,
    INFO_HEARTBEAT_RESP,
    INFO_HELLO,
    INFO_HELLO_DONE,
    INFO_HELLO_DONE_RESP,
    INFO_HELLO_RESP,
    TYPE_BYTE_V2,
    IncompleteUssFrameError,
    Lhpa200LocalCodec,
    UDiscoveryInfo,
    biz_decrypt,
    biz_encrypt,
    build_epp_frame,
    decode_uss,
    encode_uss,
    epp_frame_parts,
)
from custom_components.haier.core.local.gateway import HaierLocalGateway  # noqa: E402
from custom_components.haier.button import HaierButton  # noqa: E402
from custom_components.haier.sensor import HaierSensor  # noqa: E402
from custom_components.haier.services import (  # noqa: E402
    SERVICE_SEND_RAW_COMMAND,
    async_setup_services,
    async_unload_services,
)
from custom_components.haier.switch import HaierSwitch  # noqa: E402

_TEST_KEY = "00112233445566778899aabbccddeeff"
_SAMPLE_WORDS = bytes.fromhex(
    "3114021e000303e8000000000000080019140019000000000000222200000000000000004bc500002279000000030000"
)


def _status_blob(ft: int = 0x06, words: bytes = _SAMPLE_WORDS) -> bytes:
    epp = build_epp_frame(ft, EPP_RPT_STATUS, words)
    prefix = bytes.fromhex("00002715000000004e56010000030200000401" + "00" * 59)
    return prefix + struct.pack(">H", len(epp)) + epp


async def _make_hass(tmp_path: Path) -> HomeAssistant:
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    return hass


def _make_entry(
    *,
    local_control: dict[str, Any] | None = None,
    device_filter: dict[str, Any] | None = None,
) -> ConfigEntry:
    data: dict[str, Any] = {
        "account": {
            "client_id": "cid-1",
            "token": "tok-1",
            "refresh_token": "rt-1",
            "expires_at": 9999999999,
            "app_source": "app",
        }
    }
    if local_control is not None:
        data["local_control"] = local_control
    if device_filter is not None:
        data["device_filter"] = device_filter
    return ConfigEntry(
        version=3,
        minor_version=1,
        domain=DOMAIN,
        title="Haier: test",
        data=data,
        source="user",
        options={},
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
        unique_id=None,
    )


def _make_device(
    device_id: str = "aaBBccDDeeFF",
    *,
    product_name: str = "LHPA200-1.0HU1",
    product_code: str = "GK0GXP009",
) -> HaierDevice:
    return HaierDevice(
        None,
        {
            "deviceId": device_id,
            "deviceName": "测试空气能",
            "deviceType": "20001005",
            "productCodeT": product_code,
            "productNameT": product_name,
            "wifiType": "1",
        },
    )


async def _start_mock_uss_server(*, refuse_cmd: bytes | None = None, status: bytes = _SAMPLE_WORDS):
    words = bytearray(status)
    state: dict[str, Any] = {
        "connections": 0,
        "commands": [],
        "refuse_cmd": refuse_cmd,
        "writers": [],
    }
    sess_id = 5150
    biz_sn = 300

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        state["connections"] += 1
        state["writers"].append(writer)
        buf = bytearray()
        speak = TYPE_BYTE_V2
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                while buf:
                    try:
                        msg, consumed = decode_uss(memoryview(buf))
                    except IncompleteUssFrameError:
                        break
                    del buf[:consumed]
                    if msg.info_type == INFO_HELLO:
                        writer.write(
                            encode_uss(
                                INFO_HELLO_RESP,
                                msg.sn,
                                struct.pack(">II", 1, 5132),
                                type_byte=speak,
                                session=sess_id,
                            )
                        )
                        await writer.drain()
                    elif msg.info_type == INFO_HELLO_DONE:
                        done_ct = biz_encrypt(1, struct.pack(">I", biz_sn), _TEST_KEY)
                        push_ct = biz_encrypt(1, _status_blob(0x06, bytes(words)), _TEST_KEY)
                        writer.write(
                            encode_uss(
                                INFO_HELLO_DONE_RESP,
                                msg.sn,
                                done_ct,
                                type_byte=speak,
                                session=sess_id,
                            )
                            + encode_uss(
                                INFO_BIZ,
                                0,
                                push_ct,
                                type_byte=speak,
                                flag=FLAG_BIZ_ENCRYPTED,
                                session=sess_id,
                            )
                        )
                        await writer.drain()
                    elif msg.info_type == INFO_HEARTBEAT:
                        writer.write(
                            encode_uss(
                                INFO_HEARTBEAT_RESP,
                                msg.sn,
                                b"",
                                type_byte=speak,
                                session=sess_id,
                            )
                        )
                        await writer.drain()
                    elif msg.info_type == INFO_BIZ and len(msg.payload) >= 48:
                        _, body = biz_decrypt(msg.payload, _TEST_KEY)
                        parts = epp_frame_parts(body)
                        if parts is None:
                            continue
                        _ft, cmd, data = parts
                        if cmd == EPP_CMD_GET_ALL:
                            rsp_ct = biz_encrypt(1, _status_blob(0x02, bytes(words)), _TEST_KEY)
                            writer.write(
                                encode_uss(
                                    INFO_BIZ,
                                    0,
                                    rsp_ct,
                                    type_byte=speak,
                                    flag=FLAG_BIZ_ENCRYPTED,
                                    session=sess_id,
                                )
                            )
                            await writer.drain()
                        elif cmd in (b"\x5d\x00", b"\x5d\x01", b"\x5d\x04", b"\x5d\x05"):
                            state["commands"].append((cmd, data))
                            if state["refuse_cmd"] == cmd:
                                epp = build_epp_frame(0x03, cmd, b"\x00\x01")
                                prefix = bytes.fromhex(
                                    "00002715000000004e56010000030200000401" + "00" * 59
                                )
                                ref_blob = prefix + struct.pack(">H", len(epp)) + epp
                                rsp_ct = biz_encrypt(1, ref_blob, _TEST_KEY)
                            else:
                                rsp_ct = biz_encrypt(1, _status_blob(0x02, bytes(words)), _TEST_KEY)
                            writer.write(
                                encode_uss(
                                    INFO_BIZ,
                                    0,
                                    rsp_ct,
                                    type_byte=speak,
                                    flag=FLAG_BIZ_ENCRYPTED,
                                    session=sess_id,
                                )
                            )
                            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port, state


def test_parse_local_hosts_validation() -> None:
    assert _parse_local_hosts("") == []
    assert _parse_local_hosts(" 192.168.1.10 ， haier.local ； 192.168.1.10、HAIER.LOCAL ") == [
        "192.168.1.10",
        "haier.local",
    ]
    for bad in (
        "999.999.999.999",
        "192.168.1.999",
        "12345",
        "::1",
        "http://192.168.1.10",
        "192.168.1.10:56800",
        "-bad.local",
    ):
        with pytest.raises(ValueError):
            _parse_local_hosts(bad)


@pytest.mark.asyncio
async def test_local_config_and_options_flow_no_double_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hass = await _make_hass(tmp_path)
    try:
        entry = _make_entry()
        hass.config_entries._entries[entry.entry_id] = entry

        cfg = LocalControlConfig(hass, entry)
        assert cfg.enabled is False and cfg.hosts == []

        reload_calls: list[str] = []

        async def fake_reload(eid: str) -> bool:
            reload_calls.append(eid)
            return True

        monkeypatch.setattr(hass.config_entries, "async_reload", fake_reload)

        flow = OptionsFlowHandler(entry)
        flow.hass = hass
        flow.handler = entry.entry_id
        init_res = await flow.async_step_init()
        assert "local_control" in init_res["menu_options"]

        bad_res = await flow.async_step_local_control({"enabled": True, "hosts": "999.999.999.999"})
        assert bad_res["type"] == "form"
        assert bad_res["errors"] == {"hosts": "invalid_host"}
        assert LocalControlConfig(hass, entry).enabled is False

        ok_res = await flow.async_step_local_control(
            {"enabled": True, "hosts": "192.168.1.10, haier.local"}
        )
        assert ok_res["type"] == "create_entry"
        assert LocalControlConfig(hass, entry).enabled is True
        assert LocalControlConfig(hass, entry).hosts == ["192.168.1.10", "haier.local"]
        # Clearing hosts (UI omits Optional field) must actually clear cfg.hosts
        clear_res = await flow.async_step_local_control({"enabled": True})
        assert clear_res["type"] == "create_entry"
        assert LocalControlConfig(hass, entry).hosts == []
        # Must NOT call async_reload explicitly (update listener already triggers reload)
        assert reload_calls == []
    finally:
        await hass.async_stop()


@pytest.mark.asyncio
async def test_local_gateway_partial_fallback_cooldown_and_zombie_prevention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass = await _make_hass(tmp_path)
    server, port, state = await _start_mock_uss_server(refuse_cmd=b"\x5d\x01")
    dev_id = "aaBBccDDeeFF"
    device = _make_device(dev_id)

    events: list[tuple[str, dict[str, Any]]] = []
    unsub1 = hass.bus.async_listen(
        f"{DOMAIN}_{EVENT_DEVICE_DATA_CHANGED}",
        lambda e: events.append((e.event_type, dict(e.data))),
    )
    unsub2 = hass.bus.async_listen(
        f"{DOMAIN}_{EVENT_DEVICE_ONLINE_CHANGED}",
        lambda e: events.append((e.event_type, dict(e.data))),
    )

    try:
        hass.data[DOMAIN] = {"gateway_connected": True, "cloud_device_online": {dev_id: True}}

        async def fake_discover(**_kwargs: Any) -> dict[str, Any]:
            return {"AABBCCDDEEFF": UDiscoveryInfo(device_id=dev_id, host="127.0.0.1", port=port)}

        key_calls = 0

        async def fake_fetch_key(token: str, did: str) -> tuple[str, int | None]:
            nonlocal key_calls
            key_calls += 1
            assert token == "tok-1" and did == dev_id
            return _TEST_KEY, 5132

        import custom_components.haier.core.local.gateway as gw_mod

        monkeypatch.setattr(gw_mod, "async_udiscovery_discover", fake_discover)
        monkeypatch.setattr(gw_mod, "fetch_china_local_key", fake_fetch_key)

        gw = HaierLocalGateway(hass, lambda: "tok-1", extra_hosts=("127.0.0.1",))
        await gw.async_start([device])
        entry = gw._sessions["AABBCCDDEEFF"]
        await entry.session.wait_ready(timeout=2.0)
        await hass.async_block_till_done()

        assert gw.is_device_connected(dev_id)
        assert "targetTemperature" in gw.get_live_attributes(dev_id)
        data_ev = [d for t, d in events if t.endswith(EVENT_DEVICE_DATA_CHANGED)]
        assert data_ev and data_ev[0]["deviceId"] == dev_id and data_ev[0]["source"] == "local"

        # Atomic pre-validation rejects mixed unsupported attr without sending 5D01
        remaining_unsup = await gw.async_send_command_partial(
            dev_id, {"onOffStatus": True, "resn1TimeHH": 8}
        )
        assert remaining_unsup == {"onOffStatus": True, "resn1TimeHH": 8}
        assert state["commands"] == []

        # Partial failure mid-batch returns ONLY remaining unsent attributes
        remaining_partial = await gw.async_send_command_partial(
            dev_id, {"onOffStatus": True, "targetTemperature": 55, "dualHeaterMode": True}
        )
        assert remaining_partial == {"targetTemperature": 55, "dualHeaterMode": True}
        assert [cmd for cmd, _ in state["commands"]] == [b"\x5d\x00", b"\x5d\x01"]

        # on_key_rotated works even when monotonic() < 60s (fresh boot)
        monkeypatch.setattr(gw_mod, "_monotonic", lambda: 5.0)
        rot1 = await entry.session._on_key_rotated(5133, 5132)
        rot2 = await entry.session._on_key_rotated(5134, 5133)
        assert rot1 == (_TEST_KEY, 5132)
        assert rot2 is None  # 2nd rotation within 60s throttled
        assert key_calls == 2

        # When cloud_device_online[dev_id] is False (even though gateway_connected is True),
        # real LAN outage must emit online=False (no zombie entity!)
        hass.data[DOMAIN]["cloud_device_online"][dev_id] = False
        server.close()
        for w in list(state["writers"]):
            if not w.is_closing():
                w.close()
        await server.wait_closed()
        deadline = time.monotonic() + 2.0
        while not any(
            t.endswith(EVENT_DEVICE_ONLINE_CHANGED) and d["online"] is False
            for t, d in events
        ) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
            await hass.async_block_till_done()

        offline_ev = [
            d
            for t, d in events
            if t.endswith(EVENT_DEVICE_ONLINE_CHANGED) and d["online"] is False
        ]
        assert len(offline_ev) == 1 and offline_ev[0]["deviceId"] == dev_id

        # Second instance loads from cache without hitting cloud fetch_key
        await gw.async_stop()
        server2, port2, state2 = await _start_mock_uss_server()
        try:
            async def fake_discover2(**_kwargs: Any) -> dict[str, Any]:
                return {"AABBCCDDEEFF": UDiscoveryInfo(device_id=dev_id, host="127.0.0.1", port=port2)}

            gw2 = HaierLocalGateway(hass, lambda: "tok-1")
            monkeypatch.setattr(gw_mod, "async_udiscovery_discover", fake_discover2)
            await gw2.async_start([device])
            await gw2._sessions["AABBCCDDEEFF"].session.wait_ready(timeout=2.0)
            assert key_calls == 2
            await gw2.async_stop()
        finally:
            for w2 in list(state2["writers"]):
                if not w2.is_closing():
                    w2.close()
            server2.close()
            await server2.wait_closed()
    finally:
        unsub1()
        unsub2()
        for w in list(state["writers"]):
            if not w.is_closing():
                w.close()
        server.close()
        await server.wait_closed()
        await hass.async_stop()


@pytest.mark.asyncio
async def test_entity_merge_cloud_filter_availability_and_services(tmp_path: Path) -> None:
    hass = await _make_hass(tmp_path)
    try:
        device = _make_device("DevIdCase")
        local_connected = {"ok": True}
        live_keys = {"onOffStatus", "currentTemperature"}

        fake_local_gw = SimpleNamespace(
            is_device_connected=lambda did: local_connected["ok"] and did == "DevIdCase",
            get_live_attributes=lambda _did: set(live_keys),
        )
        sent_calls: list[tuple[str, dict[str, Any]]] = []

        async def fake_dispatcher(did: str, attrs: dict[str, Any]) -> bool:
            sent_calls.append((did, attrs))
            return did == "DevIdCase" and "onOffStatus" in attrs

        hass.data[DOMAIN] = {
            "ignore_device_offline": False,
            "gateway_connected": False,
            "local_gateway": fake_local_gw,
            "async_send_command": fake_dispatcher,
        }

        sw_attr = HaierAttribute("onOffStatus", "开关机", Platform.SWITCH)
        cloud_only_attr = HaierAttribute("resn1TimeHH", "预约1小时", Platform.SENSOR)
        btn_attr = HaierAttribute("stopCurrentAlarm", "停止报警", Platform.BUTTON, ext={"command_value": "stopCurrentAlarm"})

        sw = HaierSwitch(device, sw_attr)
        cloud_sensor = HaierSensor(device, cloud_only_attr)
        btn = HaierButton(device, btn_attr)
        for ent in (sw, cloud_sensor, btn):
            ent.hass = hass
            await ent.async_added_to_hass()

        # Local push brings switch online, leaves cloud-only sensor & button unavailable
        fire_event(
            hass,
            f"{EVENT_DEVICE_DATA_CHANGED}",
            {
                "deviceId": "DevIdCase",
                "attributes": {"onOffStatus": "true", "currentTemperature": "49"},
                "source": "local",
            },
        )
        await hass.async_block_till_done()
        assert sw.available is True and sw.is_on is True
        assert cloud_sensor.available is False
        assert btn.available is False

        # Cloud snapshot brings cloud-only sensor & button online, WITHOUT overwriting local onOffStatus
        fire_event(
            hass,
            EVENT_DEVICE_DATA_CHANGED,
            {
                "deviceId": "DevIdCase",
                "attributes": {"onOffStatus": "false", "resn1TimeHH": 8, "stopCurrentAlarm": None},
                "source": "cloud",
            },
        )
        await hass.async_block_till_done()
        assert sw.is_on is True
        assert cloud_sensor.available is True and cloud_sensor.native_value == 8
        assert btn.available is True

        # Cloud disconnect & cloud offline ignored while local is connected
        fire_event(hass, EVENT_GATEWAY_DISCONNECTED, {})
        fire_event(hass, EVENT_DEVICE_ONLINE_CHANGED, {"deviceId": "DevIdCase", "online": False})
        await hass.async_block_till_done()
        assert sw.available is True

        # Services test
        async_setup_services(hass)
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_RAW_COMMAND,
            {"device_id": "DevIdCase", "attrs": {"onOffStatus": False}},
            blocking=True,
        )
        assert sent_calls[-1] == ("DevIdCase", {"onOffStatus": False})

        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_RAW_COMMAND,
                {"device_id": "DevIdCase", "attrs": {"resn1TimeHH": 9}},
                blocking=True,
            )

        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_SEND_RAW_COMMAND,
                {"device_id": "DevIdCase", "attrs": ["bad"]},
                blocking=True,
            )
        async_unload_services(hass)
    finally:
        await hass.async_stop()


@pytest.mark.asyncio
async def test_setup_unload_and_ha_stop_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass = await _make_hass(tmp_path)
    try:
        entry = _make_entry(local_control={"enabled": True, "hosts": ["192.168.1.10"]})
        hass.config_entries._entries[entry.entry_id] = entry
        dev = _make_device("Dev1")

        class _FakeClient:
            def __init__(self, *_args: Any) -> None:
                pass

            async def get_devices(self) -> list[HaierDevice]:
                return [dev]

        gw_stopped = False
        local_started = False
        local_stopped = False

        class _FakeCloudGateway:
            def __init__(self, *_args: Any) -> None:
                pass

            async def connect(self, _devs: list[HaierDevice]) -> None:
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    nonlocal gw_stopped
                    gw_stopped = True
                    raise

            async def async_send_command(self, _did: str, _attrs: dict[str, Any]) -> bool:
                return True

        class _FakeLocalGateway:
            def __init__(self, *_args: Any) -> None:
                pass

            async def async_start(self, devs: list[HaierDevice]) -> None:
                nonlocal local_started
                local_started = len(devs) == 1

            async def async_send_command_partial(self, _did: str, attrs: dict[str, Any]) -> dict[str, Any]:
                return dict(attrs)

            async def async_stop(self) -> None:
                nonlocal local_stopped
                local_stopped = True

        async def fake_token_updater(_hass: HomeAssistant, _entry: ConfigEntry):
            return lambda: None

        async def fake_forward(_entry: ConfigEntry, _platforms: Any) -> None:
            return None

        async def fake_unload_platforms(_entry: ConfigEntry, _platforms: Any) -> bool:
            return True

        monkeypatch.setattr(haier_init, "token_updater", fake_token_updater)
        monkeypatch.setattr(haier_init, "HaierClient", _FakeClient)
        monkeypatch.setattr(haier_init, "HaierDeviceGateway", _FakeCloudGateway)
        monkeypatch.setattr(haier_init, "HaierLocalGateway", _FakeLocalGateway)
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", fake_forward)
        monkeypatch.setattr(hass.config_entries, "async_unload_platforms", fake_unload_platforms)

        assert await haier_init.async_setup_entry(hass, entry) is True
        await hass.async_block_till_done()
        assert local_started is True

        # Firing HA stop event triggers local_gateway.async_stop() cleanly
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        assert local_stopped is True

        assert await haier_init.async_unload_entry(hass, entry) is True
        assert gw_stopped is True
        assert DOMAIN not in hass.data
    finally:
        await hass.async_stop()


@pytest.mark.asyncio
async def test_resource_efficiency_delta_suppression_entity_footprint_and_noop_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hass = await _make_hass(tmp_path)
    try:
        # 1. No-op LocalControlConfig save / OptionsFlow submit triggers 0 disk writes
        entry = _make_entry()
        hass.config_entries._entries[entry.entry_id] = entry
        update_calls: list[dict[str, Any]] = []
        orig_update = hass.config_entries.async_update_entry

        def spy_update(e: ConfigEntry, **kwargs: Any) -> bool:
            update_calls.append(kwargs)
            return orig_update(e, **kwargs)

        monkeypatch.setattr(hass.config_entries, "async_update_entry", spy_update)
        flow = OptionsFlowHandler(entry)
        flow.hass = hass
        flow.handler = entry.entry_id
        res = await flow.async_step_local_control({"enabled": False, "hosts": ""})
        assert res["type"] == "create_entry"
        assert update_calls == []

        # 2. Gateway __slots__, delta suppression, and reconnect full resync
        gw = HaierLocalGateway(hass, lambda: "tok-1")
        assert not hasattr(gw, "__dict__")
        dev = _make_device("DevCase")
        codec = Lhpa200LocalCodec()
        gw._sessions["DEVCASE"] = gw._build_entry(
            device=dev,
            codec=codec,
            norm_did="DEVCASE",
            host="127.0.0.1",
            port=56800,
            local_key=_TEST_KEY,
            key_ver=5132,
        )
        gw._sessions_by_raw_id[dev.id] = gw._sessions["DEVCASE"]

        data_events: list[dict[str, Any]] = []

        @callback
        def _on_data_event(e: Any) -> None:
            data_events.append(dict(e.data))

        unsub = hass.bus.async_listen(
            f"{DOMAIN}_{EVENT_DEVICE_DATA_CHANGED}",
            _on_data_event,
        )
        try:
            full = {
                "onOffStatus": "true",
                "currentTemperature": "49",
                "targetTemperature": "50",
            }
            gw._on_session_status("DEVCASE", full, 0x06)
            gw._on_session_status("DEVCASE", dict(full), 0x06)  # identical keepalive -> suppressed!
            gw._on_session_status(
                "DEVCASE",
                {"onOffStatus": "true", "currentTemperature": "50", "targetTemperature": "50"},
                0x06,
            )
            # Reconnect clears last_published_attrs -> next frame emits full snapshot
            gw._on_session_state("DEVCASE", False, None)
            gw._on_session_status("DEVCASE", full, 0x06)
            await hass.async_block_till_done()

            assert len(data_events) == 3
            assert data_events[0]["attributes"] == full
            assert data_events[1]["attributes"] == {"currentTemperature": "50"}
            assert data_events[2]["attributes"] == full
        finally:
            unsub()

        # 3. Single-key entity stores ONLY its own key, shares DeviceInfo, and skips duplicate writes
        hass.data[DOMAIN] = {
            "ignore_device_offline": False,
            "gateway_connected": True,
            "local_gateway": gw,
        }
        sw_attr = HaierAttribute("onOffStatus", "开关机", Platform.SWITCH)
        sw = HaierSwitch(dev, sw_attr)
        sw.hass = hass
        temp_sensor = HaierSensor(
            dev, HaierAttribute("currentTemperature", "当前温度", Platform.SENSOR)
        )
        assert sw._attr_device_info is temp_sensor._attr_device_info
        write_count = 0
        orig_write = sw.async_write_ha_state

        def spy_write() -> None:
            nonlocal write_count
            write_count += 1
            orig_write()

        sw.async_write_ha_state = spy_write  # type: ignore[method-assign]
        await sw.async_added_to_hass()

        fire_event(
            hass,
            EVENT_DEVICE_DATA_CHANGED,
            {
                "deviceId": "DevCase",
                "attributes": {
                    "onOffStatus": "true",
                    "currentTemperature": "49",
                    "targetTemperature": "50",
                },
                "source": "local",
            },
        )
        fire_event(
            hass,
            EVENT_DEVICE_DATA_CHANGED,
            {
                "deviceId": "DevCase",
                "attributes": {"onOffStatus": "true", "currentTemperature": "51"},
                "source": "local",
            },
        )
        await hass.async_block_till_done()
        assert sw._attributes_data == {"onOffStatus": "true"}
        assert write_count == 1

        # 4. DeviceGateway pre-filters live local keys and suppresses duplicate cloud pushes
        cloud_gw = HaierDeviceGateway.__new__(HaierDeviceGateway)
        cloud_gw._hass = hass
        cloud_gw._last_cloud_attrs = {}
        hass.data[DOMAIN]["cloud_gateway"] = cloud_gw
        gw._sessions["DEVCASE"].session._connected = True
        gw._sessions["DEVCASE"].session._attr_keys = frozenset({"onOffStatus"})
        assert cloud_gw._filter_local_attributes("DevCase", {"onOffStatus": "false"}) is None
        assert cloud_gw._filter_local_attributes(
            "DevCase", {"onOffStatus": "false", "resn1TimeHH": 8}
        ) == {"resn1TimeHH": 8}

        cloud_events: list[dict[str, Any]] = []

        @callback
        def _on_cloud_event(e: Any) -> None:
            if e.data.get("source") == "cloud":
                cloud_events.append(dict(e.data))

        unsub_cloud = hass.bus.async_listen(
            f"{DOMAIN}_{EVENT_DEVICE_DATA_CHANGED}",
            _on_cloud_event,
        )
        try:
            def _dm_payload(attrs_dict: dict[str, Any]) -> dict[str, Any]:
                body = json.dumps(
                    {"attributes": [{"name": k, "value": v} for k, v in attrs_dict.items()]}
                ).encode("utf-8")
                gz = zlib.compress(body, wbits=16 + zlib.MAX_WBITS)
                return {"dev": "DevCase", "args": base64.b64encode(gz).decode("ascii")}

            await cloud_gw._process_digital_model(_dm_payload({"onOffStatus": "false", "resn1TimeHH": 8}))
            await cloud_gw._process_digital_model(_dm_payload({"onOffStatus": "false", "resn1TimeHH": 8}))
            await cloud_gw._process_digital_model(
                _dm_payload({"onOffStatus": "false", "resn1TimeHH": 8, "resn1TimeMM": 30})
            )
            # Local disconnect invalidates cloud cache -> next push emits full non-local baseline again
            gw._sessions["DEVCASE"].session._connected = False
            gw._on_session_state("DEVCASE", False, None)
            await cloud_gw._process_digital_model(
                _dm_payload({"onOffStatus": "false", "resn1TimeHH": 8, "resn1TimeMM": 30})
            )
            await hass.async_block_till_done()

            assert len(cloud_events) == 3
            assert cloud_events[0]["attributes"] == {"resn1TimeHH": 8}
            assert cloud_events[1]["attributes"] == {"resn1TimeMM": 30}
            assert cloud_events[2]["attributes"] == {
                "onOffStatus": "false",
                "resn1TimeHH": 8,
                "resn1TimeMM": 30,
            }
        finally:
            unsub_cloud()

        await gw.async_stop()
        assert gw._sessions == {} and gw._sessions_by_raw_id == {} and gw._key_cache == {}
    finally:
        await hass.async_stop()


@pytest.mark.asyncio
async def test_casarte_645_local_levels_and_write_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import custom_components.haier.core.local.gateway as gw_mod

    hass = await _make_hass(tmp_path)
    data = bytearray(54)
    data[6:10] = bytes([7, 10, 21, 33])
    server, port, state = await _start_mock_uss_server(status=bytes(data))
    device = _make_device(product_name="BCD-645WGCTDM7Y9U1", product_code="")
    gw = HaierLocalGateway(hass, lambda: "test")

    async def discover(**kwargs: Any) -> dict[str, UDiscoveryInfo]:
        return {device.id.upper(): UDiscoveryInfo(device_id=device.id, host="127.0.0.1", port=port)}

    async def fetch_key(token: str, did: str) -> tuple[str, int]:
        return _TEST_KEY, 5132

    monkeypatch.setattr(gw_mod, "async_udiscovery_discover", discover)
    monkeypatch.setattr(gw_mod, "fetch_china_local_key", fetch_key)
    hass.data[DOMAIN] = {"local_gateway": gw, "gateway_connected": True}
    attr = HaierAttribute(
        "refrigeratorTargetTempLevel", "冷藏室", Platform.SENSOR,
        ext={"value_comparison_table": {"7": "6"}},
    )
    sensor = HaierSensor(device, attr)
    sensor.hass = hass
    try:
        await sensor.async_added_to_hass()
        await gw.async_start([device])
        await gw._sessions[device.id.upper()].session.wait_ready(timeout=2)
        await hass.async_block_till_done()
        assert sensor.available and sensor.native_value == "6"
        assert len(gw.get_live_attributes(device.id)) == 18
        # A mixed batch with an unsupported field must not partially execute.
        writes = {"quickFreezingMode": "true", "daypartingElectricityStatus": "false"}
        assert await gw.async_send_command_partial(device.id, writes) == writes
        assert state["commands"] == []
    finally:
        await gw.async_stop()
        server.close()
        await server.wait_closed()
        await hass.async_stop()


@pytest.mark.asyncio
async def test_casarte_lan_select_and_readback(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from custom_components.haier.core.local.codec import Casarte645LocalCodec
    from custom_components.haier.core.local.gateway import _LocalSessionEntry
    from custom_components.haier.select import CasarteTemperatureSelect, async_setup_entry

    hass = await _make_hass(tmp_path)
    device = _make_device(product_name="BCD-645WGCTDM7Y9U1", product_code="")
    for key, table in (
        ("refrigeratorTargetTempLevel", {"5": "4", "6": "5"}),
        ("freezerTargetTempLevel", {"11": "-19", "12": "-18"}),
    ):
        device.attributes.append(HaierAttribute(
            key, key, Platform.SENSOR, ext={"value_comparison_table": table}
        ))
    gw = HaierLocalGateway(hass, lambda: "test")
    session = SimpleNamespace(connected=True, send_epp=AsyncMock(), async_read_status_data=AsyncMock())

    entry = _LocalSessionEntry(device.id, Casarte645LocalCodec(), session)
    gw._sessions_by_raw_id[device.id] = entry
    hass.data[DOMAIN] = {"devices": [device], "local_gateway": gw}
    entities = []
    try:
        await async_setup_entry(hass, _make_entry(), entities.extend)
        assert not entities
        config = _make_entry(local_control={"enabled": True})
        await async_setup_entry(hass, config, entities.extend)
        assert len(entities) == 2
        assert entities[1].options == ["-19", "-18"]
        entity = entities[0]
        assert isinstance(entity, CasarteTemperatureSelect)
        entity.hass = hass
        await entity.async_added_to_hass()
        fire_event(hass, EVENT_DEVICE_DATA_CHANGED, {
            "source": "local", "deviceId": device.id, "attributes": {"refrigeratorTargetTempLevel": "5"}
        })
        await hass.async_block_till_done()
        assert entity.available and entity.current_option == "4"
        status = bytearray(54)
        status[6] = 6
        session.async_read_status_data.return_value = bytes(status)
        await entity.async_select_option("5")
        session.send_epp.assert_awaited_once_with(build_epp_frame(1, b"\x5d\x02", b"\x00\x06"))
        session.async_read_status_data.assert_awaited_once()
        # An ACK alone is not sufficient if the appliance keeps its previous setting.
        with pytest.raises(HomeAssistantError):
            await entity.async_select_option("4")
        assert session.async_read_status_data.await_count == 4
        session.connected = False
        assert not entity.available
        with pytest.raises(HomeAssistantError):
            await entity.async_select_option("5")
        assert session.send_epp.await_count == 2
    finally:
        await hass.async_stop()
