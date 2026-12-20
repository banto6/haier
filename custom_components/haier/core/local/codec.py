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


class Compact12AcLocalCodec(LocalDeviceCodec):
    """Read-only compact-12 AC codec validated on KFR-35G/XAB13TU1 (117-byte report).

    The compact-12 layout is a 12-word (24-byte) big-endian status report identified
    by uPlusId/wifi_type ``00000000000000008080000000041410``.  This initial codec
    intentionally decodes state only: ``encode_command`` returns ``None`` so all
    control writes stay on the cloud path until each write is validated separately.
    """

    __slots__ = ()
    name = "compact12_ac"
    _PRODUCT_NAMES = frozenset({"kfr-35g/xab13tu1 室内机总成"})
    _PRODUCT_CODES = frozenset({"aaabv5007"})
    _WIFI_TYPES = frozenset({"00000000000000008080000000041410"})
    _MODE = {0: "0", 1: "1", 2: "4", 3: "6", 4: "2"}  # auto/cool/heat/fan_only/dry
    _FAN = {0: "1", 1: "2", 2: "3", 3: "5"}  # high/medium/low/auto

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
        if wifi_type and wifi_type.strip().lower() in self._WIFI_TYPES:
            return True
        return False

    @staticmethod
    def _bool_str(flag: bool) -> str:
        return "true" if flag else "false"

    def decode_epp(self, frame_type: int, cmd: bytes, data: bytes) -> dict[str, Any] | None:
        if frame_type == EPP_FRAME_TYPE_REFUSED or cmd == EPP_RPT_ALARM:
            return None
        if cmd != EPP_RPT_STATUS or len(data) != 24:
            return None

        words = [int.from_bytes(data[i : i + 2], "big") for i in range(0, 24, 2)]
        # Keep the 1-based compact-12 word numbering intact: words 2-5 (outdoor
        # temperature/air-quality raw, input power raw, PM raw, and reserved)
        # are not exposed as cloud attributes, so mark them with a leading "_".
        (
            w1,
            _w2,
            _w3,
            _w4,
            _w5,
            w6,
            w7,
            w8,
            w9,
            w10,
            w11,
            w12,
        ) = words

        indoor = w1
        target = w12 + 16
        if not (0 <= indoor <= 60 and 16 <= target <= 30):
            return None

        out: dict[str, Any] = {
            "onOffStatus": self._bool_str(bool(w9 & 0x0001)),
            "targetTemperature": str(target),
            "indoorTemperature": str(indoor),
            "windDirectionVertical": "8" if (w8 & 0x0001) else "0",
            "windDirectionHorizontal": "7" if (w8 & 0x0002) else "0",
            "electricHeatingStatus": self._bool_str(bool(w9 & 0x0002)),
            "selfCleaningStatus": self._bool_str(bool(w9 & 0x0004)),
            "healthMode": self._bool_str(bool(w9 & 0x0008)),
            # Pending positive-state validation on KFR-35G/XAB13TU1 (public compact-12 map).
            "humidificationStatus": self._bool_str(bool(w9 & 0x0040)),
            "energySavingStatus": self._bool_str(bool(w9 & 0x0400)),
            "tempUnit": "2" if (w9 & 0x0800) else "1",
            "humanSensingStatus": "3" if (w9 & 0x1000) else "0",
            "cloudControlStatus": self._bool_str(bool(w9 & 0x2000)),
            "sleepCurveStatus": self._bool_str(bool(w9 & 0x4000)),
            "lockStatus": self._bool_str(bool(w9 & 0x8000)),
            "freshAirStatus": self._bool_str(bool(w10 & 0x0001)),
            "rapidMode": self._bool_str(bool(w10 & 0x0002)),
            "muteStatus": self._bool_str(bool(w10 & 0x0004)),
            "healthyWindUpStatus": self._bool_str(bool(w10 & 0x0008)),
            "healthyWindDownUpStatus": self._bool_str(bool(w10 & 0x0010)),
            # Observed on KFR-35G/XAB13TU1: bit5 is a screen-off flag (inverse of
            # cloud screenDisplayStatus); kept explicit until more models confirm it.
            "screenDisplayStatus": self._bool_str(not bool(w10 & 0x0020)),
        }
        mode = self._MODE.get(w6)
        if mode is not None:
            out["operationMode"] = mode
        fan = self._FAN.get(w7)
        if fan is not None:
            out["windSpeed"] = fan
        target_humidity = (w11 >> 8) & 0xFF
        if 0 <= target_humidity <= 100:
            out["targetHumidity"] = str(target_humidity)
        return out

    def decode_status(self, blob: bytes) -> dict[str, Any] | None:
        parts = epp_frame_parts(blob)
        if parts is None:
            return None
        return self.decode_epp(*parts)

    def encode_command(self, attr_name: str, value: Any) -> bytes | None:
        # Read-only stage: intentionally keep every write on the cloud fallback path.
        return None


LOCAL_CODECS: list[LocalDeviceCodec] = [
    Lhpa200LocalCodec(),
    Compact12AcLocalCodec(),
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
