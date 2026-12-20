"""Mock-only gateway tests for compact-12 read-modify-write group writes (no device I/O)."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

pytest.importorskip("homeassistant")

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from custom_components.haier.core.local.codec import Compact12AcLocalCodec  # noqa: E402
from custom_components.haier.core.local.gateway import (  # noqa: E402
    HaierLocalGateway,
    _LocalSessionEntry,
)
from custom_components.haier.core.local.protocol import epp_frame_parts  # noqa: E402

_BASELINE = bytes.fromhex("00100000007f00000000000200000000000000100000000a")


class _FakeSession:
    def __init__(self, status: bytes | None = _BASELINE, *, fail_send: bool = False):
        self.connected = True
        self.status = status
        self.fail_send = fail_send
        self.read_calls = 0
        self.sent: list[bytes] = []

    async def async_read_status_data(self, *_args, **_kwargs) -> bytes | None:
        self.read_calls += 1
        return self.status

    async def send_epp(self, frame: bytes, *_args, **_kwargs) -> dict:
        if self.fail_send:
            raise TimeoutError("injected send timeout")
        self.sent.append(frame)
        return {}


def _make_gateway(session: _FakeSession) -> HaierLocalGateway:
    entry = _LocalSessionEntry(
        device_id="aaBBccDDeeFF",
        codec=Compact12AcLocalCodec(),
        session=session,  # type: ignore[arg-type]
    )
    gw = object.__new__(HaierLocalGateway)
    gw._sessions = {"AABBCCDDEEFF": entry}
    gw._sessions_by_raw_id = {"aaBBccDDeeFF": entry}
    return gw


@pytest.mark.asyncio
async def test_gateway_group_write_reads_fresh_baseline_and_sends_one_frame() -> None:
    session = _FakeSession()
    gw = _make_gateway(session)
    attrs = {
        "onOffStatus": True,
        "targetTemperature": "28",
        "operationMode": "1",
        "windSpeed": "5",
        "windDirectionVertical": "8",
        "windDirectionHorizontal": "7",
    }
    remaining = await gw.async_send_command_partial("aaBBccDDeeFF", attrs)
    assert remaining == {}
    assert session.read_calls == 1
    assert len(session.sent) == 1
    parts = epp_frame_parts(session.sent[0])
    assert parts is not None
    assert parts[0] == 0x01 and parts[1] == b"\x4d\x5f"
    assert len(parts[2]) == 24
    expected = Compact12AcLocalCodec().encode_group_command(attrs, _BASELINE)
    assert session.sent[0] == expected


@pytest.mark.asyncio
async def test_gateway_group_write_falls_back_without_fresh_status() -> None:
    session = _FakeSession(status=None)
    gw = _make_gateway(session)
    attrs = {"onOffStatus": True}
    assert await gw.async_send_command_partial("aaBBccDDeeFF", attrs) == attrs
    assert session.read_calls == 1
    assert session.sent == []


@pytest.mark.asyncio
async def test_gateway_group_write_falls_back_on_unsupported_or_invalid() -> None:
    session = _FakeSession()
    gw = _make_gateway(session)
    unsupported = {"onOffStatus": True, "unknownAttr": 1}
    assert await gw.async_send_command_partial("aaBBccDDeeFF", unsupported) == unsupported
    assert session.sent == []

    invalid = {"targetTemperature": "99"}
    assert await gw.async_send_command_partial("aaBBccDDeeFF", invalid) == invalid
    assert session.sent == []


@pytest.mark.asyncio
async def test_gateway_group_write_send_failure_returns_whole_batch_for_cloud() -> None:
    session = _FakeSession(fail_send=True)
    gw = _make_gateway(session)
    attrs = {"onOffStatus": True, "windSpeed": "5"}
    assert await gw.async_send_command_partial("aaBBccDDeeFF", attrs) == attrs
    assert session.read_calls == 1
