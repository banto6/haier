"""Single-setting Casarte writes use model keys and a two-byte payload."""
import pytest

from custom_components.haier.core.local.codec import Casarte645LocalCodec
from custom_components.haier.core.local.protocol import (
    EPP_FRAME_TYPE_CTRL, HaierLocalProtocolError, epp_frame_parts,
)


@pytest.mark.parametrize("name,code,values", [
    ("refrigeratorTargetTempLevel", 2, range(2, 11)),
    ("freezerTargetTempLevel", 3, range(6, 17)),
    ("vtRoomTargetTempLevel", 4, range(11, 37)),
    ("vtRoom2TargetTempLevel", 5, (31, 33, 35, 37)),
])
def test_casarte_levels(name, code, values):
    codec = Casarte645LocalCodec()
    for level in values:
        for value in (level, str(level)):
            assert epp_frame_parts(codec.encode_command(name, value)) == (
                EPP_FRAME_TYPE_CTRL, bytes([0x5D, code]), bytes([0, level])
            )
    for invalid in (min(values) - 1, max(values) + 1, None, True, "1.5", 7.5, -18, "3e1"):
        with pytest.raises(HaierLocalProtocolError):
            codec.encode_command(name, invalid)


@pytest.mark.parametrize("name,code", [
    ("intelligenceMode", 0x20),
    ("quickFreezingMode", 0x21),
    ("humanSensingStatus", 0x2B),
    ("travelMode", 0x18),
])
def test_casarte_flags(name, code):
    codec = Casarte645LocalCodec()
    for flag in (True, False):
        for value in (flag, str(flag).lower(), int(flag)):
            assert epp_frame_parts(codec.encode_command(name, value)) == (
                EPP_FRAME_TYPE_CTRL, bytes([0x5D, code]), bytes([0, flag])
            )
    with pytest.raises(HaierLocalProtocolError):
        codec.encode_command(name, "yes")


def test_casarte_rejects_unknown_baby_zone_and_missing_readback():
    codec = Casarte645LocalCodec()
    with pytest.raises(HaierLocalProtocolError):
        codec.encode_command("vtRoom2TargetTempLevel", 32)
    frame = codec.encode_command("quickFreezingMode", True)
    assert not codec.single_write_matches("quickFreezingMode", frame, bytes(53))
    assert codec.encode_command("refSterilizationForcedOn", True) is None
