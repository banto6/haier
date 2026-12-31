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
    EPP_RPT_ALARM,
    EPP_RPT_STATUS,
    HaierLocalProtocolError,
    build_epp_frame,
    epp_frame_parts,
    read_epp_field,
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


# ---------------------------------------------------------------------------
# Table-driven codecs generated from Haier's official device configuration
# ("hardwareconfig" byte maps).  Field specs:
#   BOOLS: name -> (word, bit)                      (1-bit boolean)
#   NUMS:  name -> (word, bit, length, k, c, dec)   (value = raw * k + c)
#   ENUMS: name -> (word, bit, length, {epp: std})  (eppValue -> cloud stdValue)
# Word numbering is 1-based 16-bit big-endian words, matching read_epp_field.
# ---------------------------------------------------------------------------

# JSQ31-16KN7SFRAGU1 / GD0RAY004 gas water heater (126-byte 6D01 report)
GAS_HEATER_BOOLS: dict[str, tuple[int, int]] = {
    "onOffStatus": (12, 0),
    "flameStatus": (12, 1),
    "fanStatus": (12, 2),
    "flowStatus": (12, 3),
    "safetyLockStatus": (12, 5),
    "tankWaterLevel": (12, 14),
    "zeroColdWaterFuncExist": (13, 4),
    "altitudeAdaptationStatus": (13, 13),
    "singleCycleFinish": (15, 0),
    "safeSelfTestStatus": (15, 8),
    "fanSelfCleaningStatus": (15, 9),
    "curveDownloadSuccess": (16, 8),
    "curveManualSetSuccess": (16, 9),
    "burnTimeHalfHourRemindStatus": (16, 10),
    "highTempRemindStatus": (16, 15),
    "internalCirculationStatus": (63, 9),
}

GAS_HEATER_NUMS: dict[str, tuple[int, int, int, float, float, int]] = {
    "targetTemp": (2, 0, 8, 1, 0, 0),
    "tankTargetTemp": (3, 8, 8, 1, 0, 0),
    "tankTargetFlux": (6, 0, 16, 10, 0, 0),
    "ratedPower": (5, 0, 8, 1, 0, 0),
    "targetRatedPower": (44, 8, 8, 1, 0, 0),
    "realTimePowerPct": (7, 8, 8, 1, 0, 0),
    "tankCurrentFlux": (8, 0, 16, 1, 0, 0),
    "totalWorkTime": (39, 0, 32, 1, 0, 0),
    "totalUseGasL": (41, 0, 32, 1, 0, 0),
    # Keep the raw litre count: the cloud value is also the raw integer, and
    # the sensor entity handles unit conversion to the display unit.
    "totalWaterL": (43, 0, 32, 1, 0, 0),
    "dateYY": (45, 0, 8, 1, 2000, 0),
    "dateMM": (46, 8, 8, 1, 0, 0),
    "dateDD": (46, 0, 8, 1, 0, 0),
    "timeHH": (17, 8, 8, 1, 0, 0),
    "timeMM": (17, 0, 8, 1, 0, 0),
    "timingCMTargetTemperature": (57, 8, 8, 1, 0, 0),
    "halfPipeLearningTime": (53, 0, 16, 1, 0, 0),
    "halfPipeTimeSet": (54, 0, 16, 1, 0, 0),
    "equAllPipeTimeSet": (52, 0, 16, 1, 0, 0),
    "ecoJudgeTemp": (33, 0, 16, 0.1, 0, 1),
    "inWaterTemp": (1, 0, 8, 0.5, 0, 1),
    "outWaterTemp": (1, 8, 8, 0.5, 0, 1),
}

GAS_HEATER_ENUMS: dict[str, tuple[int, int, int, dict[int, int]]] = {
    "zeroColdWaterStatus": (51, 0, 8, {i: i for i in range(11)}),
    "pressurizeMode": (35, 0, 8, {i: i for i in range(4)}),
    "scourState": (
        14,
        0,
        8,
        {
            **{i: i + 1 for i in range(26)},
            **{i: i + 1 for i in range(128, 140)},
        },
    ),
    "tankCode": (14, 12, 4, {i: i for i in range(16)}),
    "prtlVersion": (13, 5, 3, {i: i for i in range(8)}),
    "week": (18, 0, 8, {i: i + 1 for i in range(7)}),
    "curveID": (
        44,
        0,
        8,
        {**{i: i for i in range(10)}, **{i: i for i in range(11, 20)}},
    ),
    "targetCurveID": (
        45,
        8,
        8,
        {**{i: i for i in range(10)}, **{i: i for i in range(11, 20)}},
    ),
    "cycFuncSelect": (15, 5, 1, {0: 0, 1: 1}),
    "halfPipeOpModeSet": (55, 15, 1, {0: 0, 1: 1}),
}

# BCD-461WGHTD45W9U1 / BC11AS000 refrigerator (54-byte 6D01 report)
FRIDGE_BOOLS: dict[str, tuple[int, int]] = {
    "quickFreezingMode": (7, 3),
    "intelligenceMode": (7, 1),
}

FRIDGE_NUMS: dict[str, tuple[int, int, int, float, float, int]] = {
    "freezerTemperatureC": (1, 0, 8, 1, -38, 0),
    "refrigeratorTemperatureC": (1, 8, 8, 1, -38, 0),
    "vtRoomTemperature": (2, 8, 8, 1, -38, 0),
}

FRIDGE_ENUMS: dict[str, tuple[int, int, int, dict[int, int]]] = {
    "refrigeratorTargetTempLevel": (4, 8, 8, {i: i for i in range(2, 11)}),
    "freezerTargetTempLevel": (4, 0, 8, {i: i for i in range(6, 17)}),
    "vtRoomTargetTempLevel": (5, 8, 8, {i: i for i in range(11, 37)}),
    "vtRoom2TargetTempLevel": (5, 0, 8, {31: 31, 35: 35, 37: 37}),
}


class _TableLocalCodec(LocalDeviceCodec):
    """Shared EPP 6D01/5Dxx implementation backed by generated byte-map tables."""

    __slots__ = ()
    _BOOLS: Mapping[str, tuple[int, int]] = {}
    _NUMS: Mapping[str, tuple[int, int, int, float, float, int]] = {}
    _ENUMS: Mapping[str, tuple[int, int, int, dict[int, int]]] = {}
    _WRITES: Mapping[str, str] = {}
    _MIN_STATUS_LEN: int = 0

    def decode_epp(self, frame_type: int, cmd: bytes, data: bytes) -> dict[str, Any] | None:
        if frame_type == EPP_FRAME_TYPE_REFUSED or cmd == EPP_RPT_ALARM:
            return None
        if cmd != EPP_RPT_STATUS or len(data) < self._MIN_STATUS_LEN:
            return None

        out: dict[str, Any] = {}
        for name, (word, bit) in self._BOOLS.items():
            raw = read_epp_field(data, word, bit, 1)
            if raw is not None:
                out[name] = "true" if raw else "false"
        for name, (word, bit, length, k, c, decimals) in self._NUMS.items():
            raw = read_epp_field(data, word, bit, length)
            if raw is None:
                continue
            value = raw * k + c
            out[name] = (
                f"{value:.{decimals}f}" if decimals else str(int(round(value)))
            )
        for name, (word, bit, length, mapping) in self._ENUMS.items():
            raw = read_epp_field(data, word, bit, length)
            if raw is None:
                continue
            out[name] = str(mapping.get(raw, raw))
        return out or None

    def decode_status(self, blob: bytes) -> dict[str, Any] | None:
        parts = epp_frame_parts(blob)
        if parts is None:
            return None
        return self.decode_epp(*parts)

    def _encode_raw(self, attr_name: str, value: Any) -> int:
        if attr_name in self._BOOLS:
            return 1 if _parse_bool(value) else 0

        num_spec = self._NUMS.get(attr_name)
        if num_spec is not None:
            if isinstance(value, bool):
                raise HaierLocalProtocolError(f"invalid {attr_name} value: {value!r}")
            try:
                num = float(value)
            except (TypeError, ValueError) as err:
                raise HaierLocalProtocolError(f"invalid {attr_name} value: {value!r}") from err
            if not math.isfinite(num):
                raise HaierLocalProtocolError(f"invalid {attr_name} value: {value!r}")
            _, _, _, k, c, _ = num_spec
            raw_f = (num - c) / k
            raw = int(round(raw_f))
            if abs(raw_f - raw) > 1e-6 or not (0 <= raw <= 0xFFFF):
                raise HaierLocalProtocolError(f"unsupported {attr_name} value: {value!r}")
            return raw

        enum_spec = self._ENUMS.get(attr_name)
        if enum_spec is not None:
            if isinstance(value, bool):
                raise HaierLocalProtocolError(f"invalid {attr_name} value: {value!r}")
            if isinstance(value, float):
                if not math.isfinite(value) or not value.is_integer():
                    raise HaierLocalProtocolError(f"invalid {attr_name} value: {value!r}")
                text = str(int(value))
            else:
                text = str(value).strip()
                try:
                    text = str(int(float(text)))
                except ValueError:
                    pass
            for epp_value, std_value in enum_spec[3].items():
                if str(std_value) == text:
                    return epp_value
            raise HaierLocalProtocolError(f"unsupported {attr_name} value: {value!r}")

        raise HaierLocalProtocolError(f"unsupported local attribute: {attr_name}")

    def encode_command(self, attr_name: str, value: Any) -> bytes | None:
        if attr_name == "getAllProperty":
            return build_epp_frame(EPP_FRAME_TYPE_CTRL, EPP_CMD_GET_ALL)
        cmd_hex = self._WRITES.get(attr_name)
        if cmd_hex is None:
            return None
        raw = self._encode_raw(attr_name, value)
        return build_epp_frame(
            EPP_FRAME_TYPE_CTRL, bytes.fromhex(cmd_hex), _U16_STRUCT.pack(raw)
        )


class GasWaterHeaterLocalCodec(_TableLocalCodec):
    """Local EPP codec for Haier JSQ31-16KN7SFRAGU1 (GD0RAY004) gas water heater.

    Byte layout derived from Haier's official device configuration (statusCmd 6D01,
    126-byte report).  Only 5Dxx single-attribute writes verified against the live
    appliance are encoded; every other attribute returns ``None`` so the gateway
    falls back to the cloud path.
    """

    __slots__ = ()
    name = "gas_water_heater"
    _PRODUCT_NAMES = frozenset({"jsq31-16kn7sfragu1"})
    _PRODUCT_CODES = frozenset({"gd0ray004"})
    _WIFI_TYPES = frozenset(
        {"201c1200001186741817004180086700000000000000000000000000000040"}
    )
    _BOOLS = GAS_HEATER_BOOLS
    _NUMS = GAS_HEATER_NUMS
    _ENUMS = GAS_HEATER_ENUMS
    _MIN_STATUS_LEN = 126
    _WRITES = {
        # Accepted by the device:
        "targetTemp": "5D01",
        "safetyLockStatus": "5D08",
        "zeroColdWaterStatus": "5D14",
        "scourState": "5D16",
        "pressurizeMode": "5D18",
        "safeSelfTestStatus": "5D20",
        "fanSelfCleaningStatus": "5D21",
        "internalCirculationStatus": "5D53",
        # Best-effort: some firmware refuses no-op power writes; the gateway
        # falls back to cloud when send_epp raises on a refusal frame.
        "onOffStatus": "5D00",
    }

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


class FridgeLocalCodec(_TableLocalCodec):
    """Local EPP codec for Haier BCD-461WGHTD45W9U1 (BC11AS000) refrigerator.

    Byte layout derived from Haier's official device configuration (statusCmd 6D01,
    54-byte report).  Temperature-level writes (5D02-5D04) are refused by the
    appliance, so only the two verified mode toggles are encoded locally.
    """

    __slots__ = ()
    name = "fridge"
    _PRODUCT_NAMES = frozenset({"bcd-461wghtd45w9u1"})
    _PRODUCT_CODES = frozenset({"bc11as000"})
    _WIFI_TYPES = frozenset(
        {"200861051c408504012800618011894700000000000061801074420000000040"}
    )
    _BOOLS = FRIDGE_BOOLS
    _NUMS = FRIDGE_NUMS
    _ENUMS = FRIDGE_ENUMS
    _MIN_STATUS_LEN = 16
    _WRITES = {
        "intelligenceMode": "5D20",
        "quickFreezingMode": "5D21",
    }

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


LOCAL_CODECS: list[LocalDeviceCodec] = [
    Lhpa200LocalCodec(),
    Compact12AcLocalCodec(),
    GasWaterHeaterLocalCodec(),
    FridgeLocalCodec(),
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
