"""Pluggable EPP local device codecs mapping Haier uSS frames to cloud attribute names."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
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
    # True for codecs whose writes are packed as a read-modify-write group frame.
    group_write: bool = False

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

    def encode_group_command(
        self, attributes: Mapping[str, Any], status_data: bytes | None
    ) -> bytes | None:
        """Encode a batch of writes from a live EPP status frame, or ``None`` to fall back."""
        return None

    def group_write_matches(
        self,
        attributes: Mapping[str, Any],
        expected_frame: bytes,
        status_data: bytes | None,
    ) -> bool:
        """Return whether a fresh status read reflects the sent group command."""
        return True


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


class Bcd345LocalCodec(LocalDeviceCodec):
    """Read-only temperatures and target levels for the Haier BCD-345WLLFDD9CW1U1."""

    __slots__ = ()
    name = "bcd345"

    def matches(
        self,
        product_name: str | None,
        product_code: str | None = None,
        device_type: str | None = None,
        wifi_type: str | None = None,
    ) -> bool:
        return (product_name or "").strip().upper() == "BCD-345WLLFDD9CW1U1"

    def decode_epp(self, frame_type: int, cmd: bytes, data: bytes) -> dict[str, Any] | None:
        if frame_type not in (EPP_FRAME_TYPE_REPORT, EPP_FRAME_TYPE_RESP):
            return None
        if cmd != EPP_RPT_STATUS or len(data) != 54:
            return None

        # Display temperatures use a +38 offset. Keep target levels as LIST
        # keys so the device's own value table maps them to temperatures once.
        attrs = {}
        if data[0] <= 88:
            attrs["refrigeratorTemperatureC"] = str(data[0] - 38)
        if data[1] <= 88:
            attrs["freezerTemperatureC"] = str(data[1] - 38)
        if 2 <= data[6] <= 10:
            attrs["refrigeratorTargetTempLevel"] = str(data[6])
        if 6 <= data[7] <= 16:
            attrs["freezerTargetTempLevel"] = str(data[7])
        return attrs or None

    def decode_status(self, blob: bytes) -> dict[str, Any] | None:
        parts = epp_frame_parts(blob)
        return self.decode_epp(*parts) if parts is not None else None

    def encode_command(self, attr_name: str, value: Any) -> bytes | None:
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


class Compact12AcLocalCodec(LocalDeviceCodec):
    """Compact-12 AC codec validated on KFR-35G/XAB13TU1 (117-byte report).

    The compact-12 layout is a 12-word (24-byte) big-endian status report identified
    by uPlusId/wifi_type ``00000000000000008080000000041410``.  Status display is
    read-only decoded from ``6D01``; writes are a read-modify-write ``4D5F`` group
    frame seeded from the live status data supplied by the session.
    """

    __slots__ = ()
    name = "compact12_ac"
    group_write = True
    _PRODUCT_NAMES = frozenset({"kfr-35g/xab13tu1 室内机总成"})
    _PRODUCT_CODES = frozenset({"aaabv5007"})
    _WIFI_TYPES = frozenset({"00000000000000008080000000041410"})
    _GROUP_CMD = b"\x4d\x5f"
    _STATUS_CMDS = (EPP_RPT_STATUS, b"\x6d\x5f")
    _MODE = {0: "0", 1: "1", 2: "4", 3: "6", 4: "2"}  # auto/cool/heat/fan_only/dry
    _FAN = {0: "1", 1: "2", 2: "3", 3: "5"}  # high/medium/low/auto
    _GROUP_WRITE_KEYS = frozenset(
        {
            "onOffStatus",
            "operationMode",
            "windSpeed",
            "windDirectionVertical",
            "windDirectionHorizontal",
            "targetTemperature",
            "humanSensingStatus",
        }
    )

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
        if cmd not in self._STATUS_CMDS or len(data) != 24:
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
        # Single-attribute calls have no live status baseline; use encode_group_command().
        return None

    @staticmethod
    def _set_word_field(
        words: bytearray, word_number: int, bit: int, length: int, value: int
    ) -> None:
        offset = (word_number - 1) * 2
        if offset + 1 >= len(words):
            raise HaierLocalProtocolError(
                f"word {word_number} outside compact-12 12-word array"
            )
        word = (words[offset] << 8) | words[offset + 1]
        mask = ((1 << length) - 1) << bit
        word = (word & ~mask) | ((value << bit) & mask)
        words[offset] = (word >> 8) & 0xFF
        words[offset + 1] = word & 0xFF

    @staticmethod
    def _enum_text(value: Any, attr_name: str) -> str:
        if isinstance(value, bool):
            raise HaierLocalProtocolError(
                f"invalid {attr_name} value: {value!r}"
            )
        if isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                raise HaierLocalProtocolError(
                    f"invalid {attr_name} value: {value!r}"
                )
            return str(int(value))
        text = str(value).strip()
        if not text:
            raise HaierLocalProtocolError(f"invalid {attr_name} value: {value!r}")
        return text

    def encode_group_command(
        self, attributes: Mapping[str, Any], status_data: bytes | None
    ) -> bytes | None:
        if not isinstance(attributes, Mapping) or not attributes:
            return None
        if status_data is None or len(status_data) != 24:
            return None
        if self.decode_epp(0x06, EPP_RPT_STATUS, bytes(status_data)) is None:
            return None

        words = bytearray(status_data)
        for attr_name, value in attributes.items():
            if attr_name not in self._GROUP_WRITE_KEYS:
                return None

            if attr_name == "onOffStatus":
                raw = 1 if _parse_bool(value) else 0
                self._set_word_field(words, 9, 0, 1, raw)
            elif attr_name == "operationMode":
                mode_map = {v: k for k, v in self._MODE.items()}
                code = mode_map.get(self._enum_text(value, attr_name))
                if code is None:
                    raise HaierLocalProtocolError(
                        f"unsupported operationMode value: {value!r}"
                    )
                self._set_word_field(words, 6, 0, 16, code)
            elif attr_name == "windSpeed":
                fan_map = {v: k for k, v in self._FAN.items()}
                code = fan_map.get(self._enum_text(value, attr_name))
                if code is None:
                    raise HaierLocalProtocolError(
                        f"unsupported windSpeed value: {value!r}"
                    )
                self._set_word_field(words, 7, 0, 16, code)
            elif attr_name == "windDirectionVertical":
                if isinstance(value, bool):
                    raw = 1 if value else 0
                else:
                    text = self._enum_text(value, attr_name)
                    if text == "0":
                        raw = 0
                    elif text == "8":
                        raw = 1
                    else:
                        raise HaierLocalProtocolError(
                            f"unsupported windDirectionVertical value: {value!r}"
                        )
                self._set_word_field(words, 8, 0, 1, raw)
            elif attr_name == "windDirectionHorizontal":
                if isinstance(value, bool):
                    raw = 1 if value else 0
                else:
                    text = self._enum_text(value, attr_name)
                    if text == "0":
                        raw = 0
                    elif text == "7":
                        raw = 1
                    else:
                        raise HaierLocalProtocolError(
                            f"unsupported windDirectionHorizontal value: {value!r}"
                        )
                self._set_word_field(words, 8, 1, 1, raw)
            elif attr_name == "targetTemperature":
                if isinstance(value, bool):
                    raise HaierLocalProtocolError(
                        f"invalid targetTemperature value: {value!r}"
                    )
                try:
                    temp_f = float(value)
                except (TypeError, ValueError) as err:
                    raise HaierLocalProtocolError(
                        f"invalid targetTemperature value: {value!r}"
                    ) from err
                if not math.isfinite(temp_f):
                    raise HaierLocalProtocolError(
                        f"invalid targetTemperature value: {value!r}"
                    )
                temp_i = int(round(temp_f))
                if abs(temp_f - temp_i) > 1e-6 or not (16 <= temp_i <= 30):
                    raise HaierLocalProtocolError(
                        f"unsupported targetTemperature value: {value!r}"
                    )
                self._set_word_field(words, 12, 0, 16, temp_i - 16)
            elif attr_name == "humanSensingStatus":
                if isinstance(value, bool):
                    raw = 1 if value else 0
                else:
                    text = self._enum_text(value, attr_name)
                    if text == "0":
                        raw = 0
                    elif text == "3":
                        raw = 1
                    else:
                        raise HaierLocalProtocolError(
                            f"unsupported humanSensingStatus value: {value!r}"
                        )
                self._set_word_field(words, 9, 12, 1, raw)

        return build_epp_frame(EPP_FRAME_TYPE_CTRL, self._GROUP_CMD, bytes(words))

    def group_write_matches(
        self,
        attributes: Mapping[str, Any],
        expected_frame: bytes,
        status_data: bytes | None,
    ) -> bool:
        if not isinstance(attributes, Mapping) or not attributes:
            return False
        if status_data is None or len(status_data) != 24:
            return False
        parts = epp_frame_parts(expected_frame)
        if parts is None or parts[1] != self._GROUP_CMD or len(parts[2]) != 24:
            return False
        actual = self.decode_epp(0x06, EPP_RPT_STATUS, status_data)
        expected = self.decode_epp(0x06, EPP_RPT_STATUS, parts[2])
        if actual is None or expected is None:
            return False
        return all(
            key in expected and actual.get(key) == expected.get(key)
            for key in attributes
        )


class _AcFieldSpec:
    """Bitfield descriptor for Haier AC 6D01 status / 6001 grSetDAC frames."""

    __slots__ = (
        "name",
        "word_1b",
        "start_bit",
        "length",
        "kind",
        "scale",
        "offset",
        "epp_to_std",
        "std_to_epp",
        "dac_word_1b",
    )

    def __init__(
        self,
        name: str,
        word_1b: int,
        start_bit: int,
        length: int,
        kind: str,
        scale: float = 1.0,
        offset: float = 0.0,
        epp_to_std: dict[int, int] | None = None,
        dac_word_1b: int | None = None,
    ) -> None:
        self.name = name
        self.word_1b = word_1b
        self.start_bit = start_bit
        self.length = length
        self.kind = kind
        self.scale = scale
        self.offset = offset
        self.epp_to_std = epp_to_std
        self.std_to_epp = {v: k for k, v in epp_to_std.items()} if epp_to_std else None
        self.dac_word_1b = dac_word_1b


_AC_WIND_SPEED_MAP: dict[int, int] = {
    2: 1,  # HIGH
    4: 2,  # MEDIUM
    6: 3,  # LOW
    7: 4,
    0: 5,  # AUTO
    1: 6,
    3: 7,
    5: 8,
}

_AC_V_SWING_MAP: dict[int, int] = {
    0: 0,
    1: 1,
    2: 2,
    3: 3,
    4: 4,
    6: 5,
    8: 6,
    10: 7,
    12: 8,
    14: 9,
    13: 10,
}

_AC_TEMP_UNIT_MAP: dict[int, int] = {0: 1, 1: 2}
_AC_SEASON_MAP: dict[int, int] = {0: 1, 1: 2}

# Derived from device EPP profile 挂机通用_V2D18S_0D13 (typeId 20086108008203240212001180083252...40).
_KFR35G_FIELDS: tuple[_AcFieldSpec, ...] = (
    _AcFieldSpec("targetTemperature", 20, 8, 8, "linear", 0.5, 0.0, dac_word_1b=1),
    _AcFieldSpec("windDirectionVerticalR", 20, 4, 4, "enum", epp_to_std=_AC_V_SWING_MAP, dac_word_1b=1),
    _AcFieldSpec("windDirectionVerticalL", 20, 0, 4, "enum", epp_to_std=_AC_V_SWING_MAP, dac_word_1b=1),
    _AcFieldSpec("operationMode", 21, 13, 3, "enum", dac_word_1b=2),
    _AcFieldSpec("specialMode", 21, 11, 2, "enum", dac_word_1b=2),
    _AcFieldSpec("windSpeedL", 21, 8, 3, "enum", epp_to_std=_AC_WIND_SPEED_MAP, dac_word_1b=2),
    _AcFieldSpec("energySavePeriod", 21, 0, 8, "linear", 1.0, 15.0, dac_word_1b=2),
    _AcFieldSpec("selfCleaning56Status", 22, 15, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("heatAccumulationStatus", 22, 14, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("tempUnit", 22, 13, 1, "enum", epp_to_std=_AC_TEMP_UNIT_MAP, dac_word_1b=3),
    _AcFieldSpec("pmvStatus", 22, 12, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("intelligenceStatus", 22, 11, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("screenDisplayStatus", 22, 9, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("10degreeHeatingStatus", 22, 8, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("echoStatus", 22, 7, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("lockStatus", 22, 6, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("silentSleepStatus", 22, 5, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("muteStatus", 22, 4, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("rapidMode", 22, 3, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("electricHeatingStatus", 22, 2, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("healthMode", 22, 1, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("onOffStatus", 22, 0, 1, "bool", dac_word_1b=3),
    _AcFieldSpec("targetHumidity", 23, 8, 8, "linear", 1.0, 30.0, dac_word_1b=4),
    _AcFieldSpec("windDirectionHorizontalL", 23, 0, 3, "enum", dac_word_1b=4),
    _AcFieldSpec("energySavingStatus", 24, 6, 1, "bool", dac_word_1b=5),
    _AcFieldSpec("lightStatus", 24, 5, 1, "bool", dac_word_1b=5),
    _AcFieldSpec("freshAirStatus", 24, 0, 1, "bool", dac_word_1b=5),
    _AcFieldSpec("windSpeedR", 25, 11, 3, "enum", epp_to_std=_AC_WIND_SPEED_MAP, dac_word_1b=6),
    _AcFieldSpec("windDirectionHorizontalR", 25, 8, 3, "enum", dac_word_1b=6),
    _AcFieldSpec("windDirectionVertical", 25, 0, 4, "enum", epp_to_std=_AC_V_SWING_MAP, dac_word_1b=6),
    _AcFieldSpec("windDirectionHorizontal", 26, 13, 3, "enum", dac_word_1b=7),
    _AcFieldSpec("windSpeed", 26, 8, 3, "enum", epp_to_std=_AC_WIND_SPEED_MAP, dac_word_1b=7),
    _AcFieldSpec("timingPowerOn", 28, 0, 16, "linear", 1.0, 0.0, dac_word_1b=9),
    _AcFieldSpec("timingPowerOff", 29, 0, 16, "linear", 1.0, 0.0, dac_word_1b=10),
    _AcFieldSpec("cleanningMode", 30, 0, 3, "enum", dac_word_1b=11),
    _AcFieldSpec("setFanSpeed", 31, 8, 8, "linear", 10.0, 300.0, dac_word_1b=12),
    _AcFieldSpec("setPressFrequency", 31, 0, 8, "linear", 1.0, 0.0, dac_word_1b=12),
    _AcFieldSpec("indoorTemperature", 33, 8, 8, "linear", 0.5, 0.0),
    _AcFieldSpec("indoorHumidity", 33, 0, 8, "linear", 1.0, 0.0),
    _AcFieldSpec("outdoorTemperature", 34, 8, 8, "linear", 1.0, -64.0),
    _AcFieldSpec("season", 34, 6, 1, "enum", epp_to_std=_AC_SEASON_MAP),
    _AcFieldSpec("errCode", 35, 8, 8, "enum"),
)

_KFR35G_WRITABLE_FIELDS: dict[str, _AcFieldSpec] = {
    f.name: f for f in _KFR35G_FIELDS if f.dac_word_1b is not None
}

_KFR35G_WIFI_TYPE = "2008610800820324021200118008325200000000000000000000000000000040"


class Kfr35gLaa81u1LocalCodec(LocalDeviceCodec):
    """Local EPP codec for Haier KFR-35G/LAA81U1 (AAC7C1000) split AC."""

    __slots__ = ()
    name = "haier_kfr35g_laa81u1"
    group_write = True
    _GROUP_CMD = b"\x60\x01"
    _DAC_SLICE_OFFSET = 38
    _DAC_SLICE_LEN = 26

    def matches(
        self,
        product_name: str | None,
        product_code: str | None = None,
        device_type: str | None = None,
        wifi_type: str | None = None,
    ) -> bool:
        if wifi_type and wifi_type.strip().lower() == _KFR35G_WIFI_TYPE:
            return True
        if product_code and product_code.strip().upper() == "AAC7C1000":
            return True
        if product_name and "KFR-35G/LAA81U1" in product_name.upper():
            return True
        return False

    def decode_epp(self, frame_type: int, cmd: bytes, data: bytes) -> dict[str, Any] | None:
        if frame_type in (EPP_FRAME_TYPE_RESP, EPP_FRAME_TYPE_REPORT) and cmd == EPP_RPT_STATUS:
            return self.decode_status(data)
        return None

    def decode_status(self, blob: bytes) -> dict[str, Any] | None:
        word_count = len(blob) // 2
        if word_count < 34:
            return None

        result: dict[str, Any] = {}
        for spec in _KFR35G_FIELDS:
            if spec.word_1b > word_count:
                continue
            offset = (spec.word_1b - 1) * 2
            word_val = _U16_STRUCT.unpack_from(blob, offset)[0]
            raw = (word_val >> spec.start_bit) & ((1 << spec.length) - 1)

            if spec.kind == "bool":
                result[spec.name] = bool(raw)
            elif spec.kind == "enum":
                if spec.epp_to_std is not None:
                    if raw not in spec.epp_to_std:
                        continue
                    result[spec.name] = spec.epp_to_std[raw]
                else:
                    result[spec.name] = raw
            elif spec.kind == "linear":
                val = raw * spec.scale + spec.offset
                if spec.scale == 1.0 and spec.offset.is_integer():
                    result[spec.name] = int(val)
                else:
                    result[spec.name] = round(val, 2)
        return result

    def encode_command(self, attr_name: str, value: Any) -> bytes | None:
        if attr_name == "getAllProperty":
            return build_epp_frame(EPP_FRAME_TYPE_CTRL, EPP_CMD_GET_ALL)
        if attr_name == "onOffStatus":
            flag = _parse_bool(value)
            return build_epp_frame(
                EPP_FRAME_TYPE_CTRL, b"\x5d\x01", _U16_STRUCT.pack(1 if flag else 0)
            )
        return None

    def encode_group_command(
        self,
        attributes: Mapping[str, Any],
        status_data: bytes | None,
    ) -> bytes | None:
        if not isinstance(attributes, Mapping) or not attributes:
            return None
        if status_data is None or len(status_data) < self._DAC_SLICE_OFFSET + self._DAC_SLICE_LEN:
            return None
        for attr_name in attributes:
            if attr_name not in _KFR35G_WRITABLE_FIELDS:
                return None

        dac_words = bytearray(
            status_data[self._DAC_SLICE_OFFSET : self._DAC_SLICE_OFFSET + self._DAC_SLICE_LEN]
        )
        for attr_name, value in attributes.items():
            spec = _KFR35G_WRITABLE_FIELDS[attr_name]
            epp_val = self._encode_field_value(spec, value)
            offset = (spec.dac_word_1b - 1) * 2
            word_val = _U16_STRUCT.unpack_from(dac_words, offset)[0]
            mask = ((1 << spec.length) - 1) << spec.start_bit
            new_word = (word_val & ~mask) | ((epp_val << spec.start_bit) & mask)
            _U16_STRUCT.pack_into(dac_words, offset, new_word)

        return build_epp_frame(EPP_FRAME_TYPE_CTRL, self._GROUP_CMD, bytes(dac_words))

    def group_write_matches(
        self,
        attributes: Mapping[str, Any],
        expected_frame: bytes,
        status_data: bytes | None,
    ) -> bool:
        if not isinstance(attributes, Mapping) or not attributes:
            return False
        if status_data is None or len(status_data) < self._DAC_SLICE_OFFSET + self._DAC_SLICE_LEN:
            return False
        parts = epp_frame_parts(expected_frame)
        if parts is None or parts[1] != self._GROUP_CMD or len(parts[2]) != self._DAC_SLICE_LEN:
            return False
        actual = self.decode_status(status_data)
        expected = self.decode_status(
            b"\x00" * self._DAC_SLICE_OFFSET + parts[2] + b"\x00" * 8
        )
        if actual is None or expected is None:
            return False
        return all(
            key in expected and actual.get(key) == expected.get(key)
            for key in attributes
        )

    @staticmethod
    def _encode_field_value(spec: _AcFieldSpec, value: Any) -> int:
        if spec.kind == "bool":
            epp_val = 1 if _parse_bool(value) else 0
        elif spec.kind == "enum":
            num_f = float(value)
            if not math.isfinite(num_f) or not num_f.is_integer():
                raise HaierLocalProtocolError(f"unsupported {spec.name}: {value!r}")
            std_val = int(num_f)
            if spec.std_to_epp is not None:
                if std_val not in spec.std_to_epp:
                    raise HaierLocalProtocolError(f"unsupported {spec.name}: {value!r}")
                epp_val = spec.std_to_epp[std_val]
            else:
                epp_val = std_val
        elif spec.kind == "linear":
            num_f = float(value)
            if not math.isfinite(num_f):
                raise HaierLocalProtocolError(f"unsupported {spec.name}: {value!r}")
            epp_val = int(round((num_f - spec.offset) / spec.scale))
        else:
            raise HaierLocalProtocolError(f"unsupported {spec.name}: {value!r}")

        max_val = (1 << spec.length) - 1
        if not (0 <= epp_val <= max_val):
            raise HaierLocalProtocolError(f"{spec.name} out of range: {value!r}")
        return epp_val


LOCAL_CODECS: list[LocalDeviceCodec] = [
    Lhpa200LocalCodec(),
    Bcd345LocalCodec(),
    Casarte645LocalCodec(),
    Compact12AcLocalCodec(),
    Kfr35gLaa81u1LocalCodec(),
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
