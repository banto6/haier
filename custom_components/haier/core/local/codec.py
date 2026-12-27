"""Pluggable EPP local device codecs mapping Haier uSS frames to cloud attribute names."""

from __future__ import annotations

from abc import ABC, abstractmethod
import math
import struct
from typing import Any

from .protocol import (
    EPP_CMD_GET_ALL,
    EPP_FRAME_TYPE_CTRL,
    EPP_FRAME_TYPE_REFUSED,
    EPP_FRAME_TYPE_REPORT,
    EPP_FRAME_TYPE_RESP,
    EPP_RPT_ALARM,
    EPP_RPT_STATUS,
    HaierLocalProtocolError,
    build_epp_frame,
    epp_frame_parts,
)

MODE_NAME_TO_EPP: dict[str, int] = {
    "eco": 0,
    "smart": 1,
    "fast_heat": 2,
    "vacation": 3,
}

_U32_STRUCT = struct.Struct(">I")
_U16_STRUCT = struct.Struct(">H")


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("true", "1", "on"):
            return True
        if norm in ("false", "0", "off"):
            return False
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value in (0, 1):
        return bool(value)
    raise HaierLocalProtocolError(f"invalid boolean attribute value: {value!r}")


class LocalDeviceCodec(ABC):
    """Base interface for translating Haier EPP payloads to/from cloud digital-model attrs."""

    __slots__ = ()
    name: str = ""

    @abstractmethod
    def matches(
        self,
        product_name: str | None,
        product_code: str | None = None,
        device_type: str | None = None,
        wifi_type: str | None = None,
    ) -> bool:
        """Return whether this codec handles the given Haier device."""

    @abstractmethod
    def decode_status(self, blob: bytes) -> dict[str, Any] | None:
        """Decode a decrypted CAE/EPP payload into cloud attribute key/value pairs."""

    @abstractmethod
    def encode_command(self, attr_name: str, value: Any) -> bytes | None:
        """Encode one cloud attribute write into an EPP frame, or ``None`` for cloud fallback."""


class Lhpa200LocalCodec(LocalDeviceCodec):
    """Verified EPP 6D01/5Dxx codec for Haier LHPA200-1.0HU1 air-source heat-pump water heater."""

    __slots__ = ()
    name = "lhpa200"
    _PRODUCT_NAMES = frozenset({"lhpa200-1.0hu1"})
    _PRODUCT_CODES = frozenset({"gk0gxp009"})

    def matches(
        self,
        product_name: str | None,
        product_code: str | None = None,
        device_type: str | None = None,
        wifi_type: str | None = None,
    ) -> bool:
        if product_name and product_name.strip().lower() in self._PRODUCT_NAMES:
            return True
        if product_code and product_code.strip().lower() in self._PRODUCT_CODES:
            return True
        return False

    def decode_epp(self, frame_type: int, cmd: bytes, data: bytes) -> dict[str, Any] | None:
        """Decode pre-extracted EPP frame parts into cloud attribute values."""
        if frame_type == EPP_FRAME_TYPE_REFUSED or cmd == EPP_RPT_ALARM:
            return None
        if cmd != EPP_RPT_STATUS or len(data) < 48:
            return None

        w23_hi = data[44]
        w23_lo = data[45]
        return {
            "onOffStatus": "true" if (w23_lo & 1) else "false",
            "runningMode": str(((w23_lo >> 1) & 0x1F) + 1),
            "targetTemperature": str(data[1] + 30),
            "currentTemperature": str(data[0]),
            "envTemperature": str(data[36] - 50),
            "workStatus": "2" if (w23_lo & 0x80) else "1",
            "defrostStatus": "true" if (w23_hi & 0x10) else "false",
            "runPower": str(data[10] * 100),
            "energySaved": str(_U32_STRUCT.unpack_from(data, 38)[0]),
            "dualHeaterMode": "true" if (w23_lo & 0x40) else "false",
            "oddHotWater": str((data[4] << 8) | data[5]),
        }

    def decode_status(self, blob: bytes) -> dict[str, Any] | None:
        parts = epp_frame_parts(blob)
        if parts is None:
            return None
        return self.decode_epp(*parts)

    def encode_command(self, attr_name: str, value: Any) -> bytes | None:
        if attr_name == "onOffStatus":
            flag = _parse_bool(value)
            return build_epp_frame(EPP_FRAME_TYPE_CTRL, b"\x5d\x00", _U16_STRUCT.pack(1 if flag else 0))

        if attr_name == "targetTemperature":
            if isinstance(value, bool):
                raise HaierLocalProtocolError(f"invalid targetTemperature value: {value!r}")
            try:
                temp_f = float(value)
            except (TypeError, ValueError) as err:
                raise HaierLocalProtocolError(f"invalid targetTemperature value: {value!r}") from err
            if not math.isfinite(temp_f):
                raise HaierLocalProtocolError(f"non-finite targetTemperature value: {value!r}")
            temp = max(35, min(75, int(round(temp_f))))
            return build_epp_frame(EPP_FRAME_TYPE_CTRL, b"\x5d\x01", _U16_STRUCT.pack(temp - 30))

        if attr_name == "runningMode":
            if isinstance(value, bool):
                raise HaierLocalProtocolError(f"unsupported runningMode: {value!r}")
            if isinstance(value, str):
                norm_mode = value.strip().lower()
                if norm_mode in MODE_NAME_TO_EPP:
                    code = MODE_NAME_TO_EPP[norm_mode]
                else:
                    try:
                        num_f = float(norm_mode)
                    except ValueError as err:
                        raise HaierLocalProtocolError(f"unsupported runningMode: {value!r}") from err
                    if not math.isfinite(num_f) or not num_f.is_integer():
                        raise HaierLocalProtocolError(f"unsupported runningMode: {value!r}")
                    mode_idx = int(num_f)
                    if not (1 <= mode_idx <= 15):
                        raise HaierLocalProtocolError(f"runningMode out of range (1..15): {value!r}")
                    code = mode_idx - 1
            else:
                try:
                    num_f = float(value)
                except (TypeError, ValueError) as err:
                    raise HaierLocalProtocolError(f"unsupported runningMode: {value!r}") from err
                if not math.isfinite(num_f) or not num_f.is_integer():
                    raise HaierLocalProtocolError(f"unsupported runningMode: {value!r}")
                mode_idx = int(num_f)
                if not (1 <= mode_idx <= 15):
                    raise HaierLocalProtocolError(f"runningMode out of range (1..15): {value!r}")
                code = mode_idx - 1
            return build_epp_frame(EPP_FRAME_TYPE_CTRL, b"\x5d\x04", _U16_STRUCT.pack(code))

        if attr_name == "dualHeaterMode":
            flag = _parse_bool(value)
            return build_epp_frame(EPP_FRAME_TYPE_CTRL, b"\x5d\x05", _U16_STRUCT.pack(1 if flag else 0))

        if attr_name == "getAllProperty":
            return build_epp_frame(EPP_FRAME_TYPE_CTRL, EPP_CMD_GET_ALL)

        return None


class Casarte645LocalCodec(LocalDeviceCodec):
    """Read-only 6D01 status for the Casarte BCD-645WGCTDM7Y9U1 refrigerator."""

    __slots__ = ()
    name = "casarte645"

    def matches(
        self,
        product_name: str | None,
        product_code: str | None = None,
        device_type: str | None = None,
        wifi_type: str | None = None,
    ) -> bool:
        return (product_name or "").strip().upper() == "BCD-645WGCTDM7Y9U1"

    def decode_epp(self, frame_type: int, cmd: bytes, data: bytes) -> dict[str, Any] | None:
        if frame_type not in (EPP_FRAME_TYPE_REPORT, EPP_FRAME_TYPE_RESP):
            return None
        if cmd != EPP_RPT_STATUS or len(data) != 54:
            return None

        # Match the cloud attribute types, including the numeric human-sensing enum.
        attrs = {
            "refrigeratorDoorStatus": "true" if data[15] & 0x01 else "false",
            "freezerDoorStatus": "true" if data[15] & 0x02 else "false",
            "vtRoomDoorStatus": "true" if data[15] & 0x04 else "false",
            "refrigerator2DoorStatus": "true" if data[17] & 0x02 else "false",
            "quickFreezingMode": "true" if data[13] & 0x08 else "false",
            "intelligenceMode": "true" if data[13] & 0x02 else "false",
            "humanSensingStatus": "true" if data[15] & 0x40 else "false",
            "humanSensingResult": "1" if data[14] & 0x80 else "0",
            "travelMode": "true" if data[18] & 0x10 else "false",
            "refSterilizationModuleStatus": "true" if data[20] & 0x02 else "false",
            "daypartingElectricityStatus": "true" if data[24] & 0x40 else "false",
        }

        # Display temperatures use a +38 offset. Target levels are LIST keys:
        # the device model maps them to temperatures and named modes in HA.
        for index, key in enumerate(("refrigeratorTemperatureC", "freezerTemperatureC", "vtRoomTemperature")):
            if data[index] <= 88:
                attrs[key] = str(data[index] - 38)
        if 2 <= data[6] <= 10:
            attrs["refrigeratorTargetTempLevel"] = str(data[6])
        if 6 <= data[7] <= 16:
            attrs["freezerTargetTempLevel"] = str(data[7])
        if 11 <= data[8] <= 36:
            attrs["vtRoomTargetTempLevel"] = str(data[8])
        if data[9] in (31, 33, 35, 37):
            attrs["vtRoom2TargetTempLevel"] = str(data[9])
        return attrs

    def decode_status(self, blob: bytes) -> dict[str, Any] | None:
        parts = epp_frame_parts(blob)
        return self.decode_epp(*parts) if parts is not None else None

    def encode_command(self, attr_name: str, value: Any) -> bytes | None:
        # The session already queries status. Leave all writes to the cloud.
        return None


LOCAL_CODECS: list[LocalDeviceCodec] = [
    Lhpa200LocalCodec(),
    Casarte645LocalCodec(),
]


def register_local_codec(codec: LocalDeviceCodec) -> None:
    """Register an additional local EPP codec (replacing any existing codec with the same name)."""
    for idx, existing in enumerate(LOCAL_CODECS):
        if existing.name == codec.name:
            LOCAL_CODECS[idx] = codec
            return
    LOCAL_CODECS.append(codec)


def find_local_codec(
    product_name: str | None,
    product_code: str | None = None,
    device_type: str | None = None,
    wifi_type: str | None = None,
) -> LocalDeviceCodec | None:
    """Return the first registered codec matching the Haier appliance, or ``None``."""
    for codec in LOCAL_CODECS:
        if codec.matches(product_name, product_code, device_type, wifi_type):
            return codec
    return None
