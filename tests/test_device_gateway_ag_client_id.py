"""云端网关控制指令与当前连接 agClientId 保持一致（#315）。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

pytest.importorskip("homeassistant")

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from homeassistant.core import HomeAssistant  # noqa: E402

from custom_components.haier.const import DOMAIN  # noqa: E402
import custom_components.haier.core.device_gateway as gw_mod  # noqa: E402
from custom_components.haier.core.device_gateway import HaierDeviceGateway  # noqa: E402

_CLOSE = object()


class _FakeWs:
    """记录发出的消息；收到 _CLOSE 时模拟服务端关闭连接。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self._inbox: asyncio.Queue = asyncio.Queue()

    async def send_str(self, data: str) -> None:
        self.sent.append(json.loads(data))

    def close_from_server(self) -> None:
        self._inbox.put_nowait(_CLOSE)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._inbox.get()
        if item is _CLOSE:
            self.closed = True
            return SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=None)
        return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=item)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> None:
        self.closed = True


class _FakeSession:
    """每次 ws_connect 返回新的 _FakeWs，并记录握手参数。"""

    def __init__(self) -> None:
        self.connections: list[tuple[dict[str, str], _FakeWs]] = []

    def ws_connect(self, url: str, params: dict[str, str]):
        ws = _FakeWs()
        self.connections.append((dict(params), ws))
        return ws


class _FakeClient:
    async def get_device_gateway(self) -> str:
        return "wss://gateway.invalid"

    async def get_devices_online_status(self) -> dict[str, bool]:
        return {}

    async def get_device_snapshot_data(self, device_id: str) -> dict[str, Any]:
        return {}


def _commands(ws: _FakeWs) -> list[dict[str, Any]]:
    return [m for m in ws.sent if m.get("topic") == "BatchCmdReq"]


async def _wait_connected(session: _FakeSession, count: int) -> _FakeWs:
    for _ in range(200):
        if len(session.connections) >= count and session.connections[count - 1][1].sent:
            return session.connections[count - 1][1]
        await asyncio.sleep(0.01)
    raise AssertionError("gateway did not connect")


@pytest.mark.asyncio
async def test_cloud_command_uses_current_connection_ag_client_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _FakeSession()
    monkeypatch.setattr(gw_mod, "async_get_clientsession", lambda _hass: session)
    hass = HomeAssistant(str(tmp_path))
    hass.data[DOMAIN] = {}
    try:
        gateway = HaierDeviceGateway(hass, _FakeClient(), "token", "13800000000")
        devices = [SimpleNamespace(id="DEVICE1", product_name="test")]

        # 未连接时不下发，也不使用任何标识
        assert await gateway.async_send_command("DEVICE1", {"onOffStatus": "true"}) is False

        # 第一次连接
        task = hass.async_create_background_task(gateway._connect(devices), "gw1")
        ws1 = await _wait_connected(session, 1)
        handshake_id_1 = session.connections[0][0]["agClientId"]
        assert handshake_id_1 != "13800000000"  # #310：每次连接使用随机标识

        assert await gateway.async_send_command("DEVICE1", {"onOffStatus": "true"}) is True
        sent_ids_1 = {m["agClientId"] for m in ws1.sent}
        assert sent_ids_1 == {handshake_id_1}, sent_ids_1  # 订阅与控制使用同一标识
        assert _commands(ws1)[-1]["agClientId"] == handshake_id_1

        # 服务端断开后，未连接期间不下发
        ws1.close_from_server()
        with pytest.raises(RuntimeError):
            await task
        assert await gateway.async_send_command("DEVICE1", {"onOffStatus": "false"}) is False
        assert len(_commands(ws1)) == 1

        # 重连得到新的随机标识，控制指令跟随新连接
        task = hass.async_create_background_task(gateway._connect(devices), "gw2")
        ws2 = await _wait_connected(session, 2)
        handshake_id_2 = session.connections[1][0]["agClientId"]
        assert handshake_id_2 not in (handshake_id_1, "13800000000")

        assert await gateway.async_send_command("DEVICE1", {"onOffStatus": "false"}) is True
        assert {m["agClientId"] for m in ws2.sent} == {handshake_id_2}

        ws2.close_from_server()
        with pytest.raises(RuntimeError):
            await task
    finally:
        await hass.async_stop(force=True)
