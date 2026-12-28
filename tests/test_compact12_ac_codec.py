"""Read-only compact-12 AC codec tests (standalone, no Home Assistant deps)."""

from __future__ import annotations

import importlib.util
import struct
import sys
import types
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_LOCAL_DIR = _REPO_ROOT / "custom_components" / "haier" / "core" / "local"
_PKG_NAME = "_haier_local_compact12_pkg"


def _load_local_package() -> tuple[Any, Any, Any]:
    if _PKG_NAME not in sys.modules:
        pkg = types.ModuleType(_PKG_NAME)
        pkg.__path__ = [str(_LOCAL_DIR)]
        sys.modules[_PKG_NAME] = pkg
    mods: dict[str, Any] = {}
    for mod_name in ("protocol", "codec"):
        full_name = f"{_PKG_NAME}.{mod_name}"
        spec = importlib.util.spec_from_file_location(full_name, _LOCAL_DIR / f"{mod_name}.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)
        mods[mod_name] = mod
    return mods["protocol"], mods["codec"], sys.modules[_PKG_NAME]


protocol, codec_mod, _pkg = _load_local_package()

_CAPTURED_FRAME_HEX = "00100000007f00000000000200000000000000100000000a"
_EXPECTED_CAPTURED = {
    "onOffStatus": "false",
    "targetTemperature": "26",
    "indoorTemperature": "16",
    "operationMode": "4",
    "windSpeed": "1",
    "windDirectionVertical": "0",
    "windDirectionHorizontal": "0",
    "electricHeatingStatus": "false",
    "selfCleaningStatus": "false",
    "healthMode": "false",
    "humidificationStatus": "false",
    "energySavingStatus": "false",
    "tempUnit": "1",
    "humanSensingStatus": "0",
    "cloudControlStatus": "false",
    "sleepCurveStatus": "false",
    "lockStatus": "false",
    "freshAirStatus": "false",
    "rapidMode": "false",
    "muteStatus": "false",
    "healthyWindUpStatus": "false",
    "healthyWindDownUpStatus": "true",
    "screenDisplayStatus": "true",
    "targetHumidity": "0",
}


def _words(overrides: dict[int, int] | None = None) -> bytes:
    values = [0] * 12
    values[0] = 16  # indoor 16 C
    values[5] = 1  # cool
    values[6] = 0  # fan high
    values[7] = 0
    values[8] = 0
    values[9] = 0
    values[10] = 0
    values[11] = 10  # target 26 C
    for word_index, value in (overrides or {}).items():
        values[word_index - 1] = value
    return b"".join(struct.pack(">H", v) for v in values)


def test_compact12_codec_matches_kfr35g():
    assert codec_mod.find_local_codec(
        "KFR-35G/XAB13TU1 室内机总成",
        "AAABV5007",
        "03001001",
        "00000000000000008080000000041410",
    ).name == "compact12_ac"
    assert codec_mod.find_local_codec(
        "unknown", "unknown", "unknown", "00000000000000008080000000041410"
    ).name == "compact12_ac"
    assert codec_mod.find_local_codec("LHPA200-1.0HU1", "GK0GXP009").name == "lhpa200"


def test_compact12_decode_captured_frame_matches_cloud_snapshot():
    codec = codec_mod.Compact12AcLocalCodec()
    decoded = codec.decode_epp(
        0x06, protocol.EPP_RPT_STATUS, bytes.fromhex(_CAPTURED_FRAME_HEX)
    )
    assert decoded is not None
    for key, value in _EXPECTED_CAPTURED.items():
        assert decoded[key] == value, key
    # echoStatus has no known compact-12 bit mapping yet.
    assert "echoStatus" not in decoded


def test_compact12_decode_status_from_full_cae_blob():
    codec = codec_mod.Compact12AcLocalCodec()
    epp = protocol.build_epp_frame(
        0x06, protocol.EPP_RPT_STATUS, bytes.fromhex(_CAPTURED_FRAME_HEX)
    )
    prefix = bytes.fromhex("00002715000000004e56010000030200000401" + "00" * 59)
    blob = prefix + struct.pack(">H", len(epp)) + epp
    decoded = codec.decode_status(blob)
    assert decoded == codec.decode_epp(
        0x06, protocol.EPP_RPT_STATUS, bytes.fromhex(_CAPTURED_FRAME_HEX)
    )


def test_compact12_decode_synthetic_modes_fans_swings_flags():
    codec = codec_mod.Compact12AcLocalCodec()
    # mode 0..4, fan 0..3, onOff=true, both swings on, flags set
    payload = _words(
        {
            6: 2,
            7: 3,
            8: 3,
            9: 0x0001 | 0x0002 | 0x0004 | 0x0008 | 0x0040 | 0x0400 | 0x0800 | 0x1000 | 0x2000 | 0x4000 | 0x8000,
            10: 0x0001 | 0x0002 | 0x0004 | 0x0008 | 0x0010,
            11: (42 << 8) | 55,
        }
    )
    decoded = codec.decode_epp(0x06, protocol.EPP_RPT_STATUS, payload)
    assert decoded["onOffStatus"] == "true"
    assert decoded["operationMode"] == "4"
    assert decoded["windSpeed"] == "5"
    assert decoded["windDirectionVertical"] == "8"
    assert decoded["windDirectionHorizontal"] == "7"
    assert decoded["electricHeatingStatus"] == "true"
    assert decoded["selfCleaningStatus"] == "true"
    assert decoded["healthMode"] == "true"
    assert decoded["humidificationStatus"] == "true"
    assert decoded["energySavingStatus"] == "true"
    assert decoded["tempUnit"] == "2"
    assert decoded["humanSensingStatus"] == "3"
    assert decoded["cloudControlStatus"] == "true"
    assert decoded["sleepCurveStatus"] == "true"
    assert decoded["lockStatus"] == "true"
    assert decoded["freshAirStatus"] == "true"
    assert decoded["rapidMode"] == "true"
    assert decoded["muteStatus"] == "true"
    assert decoded["healthyWindUpStatus"] == "true"
    assert decoded["healthyWindDownUpStatus"] == "true"
    assert decoded["screenDisplayStatus"] == "true"
    assert decoded["targetHumidity"] == "42"


def test_compact12_rejects_wrong_frame_or_length():
    codec = codec_mod.Compact12AcLocalCodec()
    assert codec.decode_epp(0x06, protocol.EPP_RPT_STATUS, b"\x00" * 48) is None
    assert codec.decode_epp(0x03, protocol.EPP_RPT_STATUS, bytes(24)) is None
    assert codec.decode_epp(0x06, protocol.EPP_RPT_ALARM, bytes(24)) is None
    bad_target = _words({12: 20})  # target 36 C outside plausible range
    assert codec.decode_epp(0x06, protocol.EPP_RPT_STATUS, bad_target) is None


@pytest.mark.parametrize(
    "attr_name,value",
    [
        ("onOffStatus", "true"),
        ("targetTemperature", "26"),
        ("operationMode", "4"),
        ("windSpeed", "1"),
        ("windDirectionVertical", "8"),
        ("getAllProperty", "getAllProperty"),
    ],
)
def test_compact12_codec_single_attribute_encode_requires_group_baseline(attr_name, value):
    codec = codec_mod.Compact12AcLocalCodec()
    assert codec.encode_command(attr_name, value) is None


def test_compact12_group_write_read_modify_write_batch():
    codec = codec_mod.Compact12AcLocalCodec()
    baseline = bytes.fromhex(_CAPTURED_FRAME_HEX)
    original = bytes(baseline)
    frame = codec.encode_group_command(
        {
            "onOffStatus": True,
            "targetTemperature": "28",
            "operationMode": "1",
            "windSpeed": "5",
            "windDirectionVertical": "8",
            "windDirectionHorizontal": "7",
            "humanSensingStatus": "3",
        },
        baseline,
    )
    assert frame is not None
    assert baseline == original  # read-modify-write must not mutate the input
    parts = protocol.epp_frame_parts(frame)
    assert parts is not None
    frame_type, cmd, data = parts
    assert frame_type == 0x01
    assert cmd == b"\x4d\x5f"
    assert len(data) == 24
    expected_words = [16, 0, 127, 0, 0, 1, 3, 3, 0x1001, 0x0010, 0, 12]
    assert data == struct.pack(">12H", *expected_words)
    assert frame == protocol.build_epp_frame(0x01, b"\x4d\x5f", data)

    decoded = codec.decode_epp(0x06, protocol.EPP_RPT_STATUS, data)
    assert decoded is not None
    assert decoded["onOffStatus"] == "true"
    assert decoded["targetTemperature"] == "28"
    assert decoded["operationMode"] == "1"
    assert decoded["windSpeed"] == "5"
    assert decoded["windDirectionVertical"] == "8"
    assert decoded["windDirectionHorizontal"] == "7"
    assert decoded["humanSensingStatus"] == "3"
    # Untouched baseline fields preserved (indoor temp, healthy down, screen, etc.)
    assert decoded["indoorTemperature"] == "16"
    assert decoded["healthyWindDownUpStatus"] == "true"
    assert decoded["screenDisplayStatus"] == "true"
    assert decoded["muteStatus"] == "false"


def test_compact12_group_write_single_change_preserves_other_words():
    codec = codec_mod.Compact12AcLocalCodec()
    baseline = bytes.fromhex(_CAPTURED_FRAME_HEX)
    frame = codec.encode_group_command({"onOffStatus": "true"}, baseline)
    assert frame is not None
    parts = protocol.epp_frame_parts(frame)
    assert parts is not None
    expected = bytearray(baseline)
    expected[16:18] = struct.pack(">H", 0x0001)  # word 9 bit0
    assert parts[2] == bytes(expected)


def test_compact12_group_write_rejects_unsupported_or_invalid():
    codec = codec_mod.Compact12AcLocalCodec()
    baseline = bytes.fromhex(_CAPTURED_FRAME_HEX)
    # Unsupported attribute -> None for atomic cloud fallback
    assert codec.encode_group_command({"randomAttr": 1}, baseline) is None
    # Mixed supported/unsupported -> None (never partial local write)
    assert codec.encode_group_command({"onOffStatus": True, "randomAttr": 1}, baseline) is None
    # Missing/invalid baseline -> None
    assert codec.encode_group_command({"onOffStatus": True}, None) is None
    assert codec.encode_group_command({"onOffStatus": True}, b"\x00" * 23) is None
    # Implausible indoor temperature baseline -> refused (not a real status frame)
    assert codec.encode_group_command({"onOffStatus": True}, _words({1: 99})) is None
    # Invalid values are refused
    with pytest.raises(protocol.HaierLocalProtocolError):
        codec.encode_group_command({"targetTemperature": "31"}, baseline)
    with pytest.raises(protocol.HaierLocalProtocolError):
        codec.encode_group_command({"targetTemperature": "26.5"}, baseline)
    with pytest.raises(protocol.HaierLocalProtocolError):
        codec.encode_group_command({"operationMode": "9"}, baseline)
    with pytest.raises(protocol.HaierLocalProtocolError):
        codec.encode_group_command({"windSpeed": "9"}, baseline)
    with pytest.raises(protocol.HaierLocalProtocolError):
        codec.encode_group_command({"windDirectionVertical": "7"}, baseline)
    with pytest.raises(protocol.HaierLocalProtocolError):
        codec.encode_group_command({"windDirectionHorizontal": "8"}, baseline)
    with pytest.raises(protocol.HaierLocalProtocolError):
        codec.encode_group_command({"humanSensingStatus": "2"}, baseline)


def test_compact12_decode_accepts_6d5f_status_alias():
    codec = codec_mod.Compact12AcLocalCodec()
    data = bytes.fromhex(_CAPTURED_FRAME_HEX)
    assert codec.decode_epp(0x06, b"\x6d\x5f", data) == codec.decode_epp(
        0x06, protocol.EPP_RPT_STATUS, data
    )


def test_compact12_group_write_matches_fresh_status():
    codec = codec_mod.Compact12AcLocalCodec()
    baseline = bytes.fromhex(_CAPTURED_FRAME_HEX)
    attrs = {"onOffStatus": True, "targetTemperature": "27"}
    frame = codec.encode_group_command(attrs, baseline)
    assert frame is not None
    after = bytearray(baseline)
    after[16:18] = struct.pack(">H", 0x0001)  # word 9 bit0
    after[22:24] = struct.pack(">H", 11)  # word 12: 16 + 11 = 27
    assert codec.group_write_matches(attrs, frame, bytes(after)) is True
    assert codec.group_write_matches(attrs, frame, baseline) is False
    assert codec.group_write_matches(attrs, frame, None) is False
