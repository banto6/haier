"""Haier uSS v2 framing, AES-128-CBC/MD5 biz crypto, and EPP 0xFFFF frame codec."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import secrets
import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

USS_PORT = 56800

INFO_HELLO = 0
INFO_HELLO_RESP = 1
INFO_HELLO_DONE = 2
INFO_HELLO_DONE_RESP = 3
INFO_HEARTBEAT = 4
INFO_HEARTBEAT_RESP = 5
INFO_BIZ = 0x64

USS_CODE_BASE = 0xEA60
TYPE_BYTE_V2 = 0x01
FLAG_BIZ_ENCRYPTED = 1

EPP_HEAD = b"\xff\xff"
EPP_FRAME_TYPE_CTRL = 0x01
EPP_FRAME_TYPE_RESP = 0x02
EPP_FRAME_TYPE_REFUSED = 0x03
EPP_FRAME_TYPE_REPORT = 0x06
EPP_CMD_GET_ALL = b"\x4d\x01"
EPP_RPT_STATUS = b"\x6d\x01"
EPP_RPT_ALARM = b"\x0f\x5a"

CAE_OP_REQUEST = 0x2714
CAE_OP_REPORT = 0x2715

MAX_USS_BUF = 65544

_ZERO_IV = b"\x00" * 16
_HDR_STRUCT = struct.Struct(">IHBBIHH")
_HDR_LEN = _HDR_STRUCT.size
_U32_STRUCT = struct.Struct(">I")
_U16_STRUCT = struct.Struct(">H")
_HELLO_RESP_STRUCT = struct.Struct(">II")
_BIZ_HDR_STRUCT = struct.Struct(">HI")
_CAE_TAIL_STRUCT = struct.Struct(">II")
_CAE_OP_REQUEST_PREFIX = _U32_STRUCT.pack(CAE_OP_REQUEST) + b"\x00" * 36
_EPP_ESCAPE = b"\xff\x55"
_MAX_BIZ_DATA_LEN = 0xE000


class HaierLocalProtocolError(Exception):
    """Malformed frame, invalid crypto/MAC, or unexpected uSS reply."""


class IncompleteUssFrameError(HaierLocalProtocolError):
    """Receive buffer does not yet hold a complete uSS frame."""


class LocalKeyAuthError(HaierLocalProtocolError):
    """LocalKey authentication, decryption, or integrity check failed."""


class LocalKeyRotatedError(LocalKeyAuthError):
    """Appliance reported a different localKey version than the held key."""

    def __init__(self, device_version: int, held_version: int) -> None:
        super().__init__(
            f"haier localKey rotated on device (device v{device_version} != held v{held_version})"
        )
        self.device_version = device_version
        self.held_version = held_version


@dataclass(frozen=True, slots=True)
class UssMessage:
    """Decoded Haier uSS transport message."""

    info_type: int
    info_code: int
    type_byte: int
    flag: int
    sn: int
    session: int
    payload: bytes


def normalize_device_id_str(device_id: str) -> str:
    """Normalize device ID / MAC into uppercase hex without separators."""
    return device_id.replace(":", "").replace("-", "").strip().upper()


def normalize_device_id(device_id: str) -> bytes:
    """Encode normalized device ID into a 32-byte null-padded ASCII field."""
    clean = normalize_device_id_str(device_id)
    if not clean:
        raise HaierLocalProtocolError("haier uSS requires device_id/mac")
    try:
        raw = clean.encode("ascii")
    except UnicodeEncodeError as err:
        raise HaierLocalProtocolError("device_id must be ASCII") from err
    if len(raw) > 32:
        raise HaierLocalProtocolError("device_id exceeds 32 bytes")
    return raw.ljust(32, b"\x00")


def encode_uss(
    info_type: int,
    sn: int,
    payload: bytes = b"",
    *,
    type_byte: int = TYPE_BYTE_V2,
    flag: int = 0,
    session: int = 0,
) -> bytes:
    """Encode a uSS message header and payload."""
    if len(payload) > 0xFFFF - 0x0A:
        raise HaierLocalProtocolError(f"uSS payload too large: {len(payload)}")
    hdr = _HDR_STRUCT.pack(
        USS_CODE_BASE + info_type,
        len(payload) + 0x0A,
        type_byte & 0xFF,
        flag & 0xFF,
        sn & 0xFFFFFFFF,
        0,
        session & 0xFFFF,
    )
    return hdr + payload


def decode_uss(buf: bytes | bytearray | memoryview) -> tuple[UssMessage, int]:
    """Decode one uSS message from *buf*, returning ``(message, bytes_consumed)``."""
    own_mv = not isinstance(buf, memoryview)
    mv = memoryview(buf) if own_mv else buf
    try:
        if len(mv) < _HDR_LEN:
            raise IncompleteUssFrameError("incomplete uSS frame")
        info_code, length, type_byte, flag, sn, _code2, session = _HDR_STRUCT.unpack_from(mv, 0)
        if length < 0x0A or not (USS_CODE_BASE <= info_code <= USS_CODE_BASE + 0xFF):
            raise HaierLocalProtocolError(f"invalid uSS header: code=0x{info_code:x} len={length}")
        total = 6 + length
        if total > MAX_USS_BUF:
            raise HaierLocalProtocolError(f"uSS frame length {total} exceeds buffer limit")
        if len(mv) < total:
            raise IncompleteUssFrameError("incomplete uSS frame body")
        msg = UssMessage(
            info_type=info_code - USS_CODE_BASE,
            info_code=info_code,
            type_byte=type_byte,
            flag=flag,
            sn=sn,
            session=session,
            payload=bytes(mv[_HDR_LEN:total]),
        )
        return msg, total
    finally:
        if own_mv:
            mv.release()


def hello_frame(device_id: str, *, sn: int = 1) -> bytes:
    """Build uSS v2 HELLO frame for *device_id*."""
    return encode_uss(INFO_HELLO, sn, normalize_device_id(device_id), type_byte=TYPE_BYTE_V2)


def parse_hello_resp(
    msg: UssMessage, *, expected_version: int | None = None
) -> tuple[int, int]:
    """Validate HELLO_RESP and return ``(session, localkey_version)``."""
    if msg.info_type != INFO_HELLO_RESP:
        raise HaierLocalProtocolError(f"unexpected uSS handshake reply 0x{msg.info_code:x}")
    if len(msg.payload) < 8:
        raise HaierLocalProtocolError("truncated uSS HELLO_RESP payload")
    status, version = _HELLO_RESP_STRUCT.unpack_from(msg.payload, 0)
    if status != 1:
        raise HaierLocalProtocolError(
            f"haier uSS rejected handshake (status={status}); check device_id/mac"
        )
    if expected_version is not None and version and version != expected_version:
        raise LocalKeyRotatedError(version, expected_version)
    return msg.session, version


def uss_aes_key(local_key: str) -> bytes:
    """Derive 16-byte uSS AES-128 key as MD5 of the ASCII *local_key*."""
    clean = local_key.strip()
    if not clean:
        raise LocalKeyAuthError("haier uSS requires localKey")
    try:
        raw = clean.encode("ascii")
    except UnicodeEncodeError as err:
        raise LocalKeyAuthError("haier uSS localKey must be ASCII") from err
    return hashlib.md5(raw).digest()


def uss_aes_cipher(local_key: str) -> Cipher:
    """Build a reusable AES-128-CBC cipher instance for *local_key*."""
    return Cipher(algorithms.AES(uss_aes_key(local_key)), modes.CBC(_ZERO_IV))


def _aes_cbc(cipher: Cipher, data: bytes | memoryview, *, decrypt: bool) -> bytes:
    op = cipher.decryptor() if decrypt else cipher.encryptor()
    return op.update(data) + op.finalize()


def destuff_epp(blob: bytes) -> bytes:
    """Unescape ``FF 55 -> FF`` inside an EPP frame starting with ``FF FF``."""
    at = blob.find(EPP_HEAD)
    if at < 0 or blob.find(_EPP_ESCAPE, at + 2) < 0:
        return blob
    return blob[: at + 2] + blob[at + 2 :].replace(_EPP_ESCAPE, b"\xff")


def stuff_epp(frame: bytes) -> bytes:
    """Escape ``FF -> FF 55`` after the leading ``FF FF`` delimiter of *frame*."""
    if not frame.startswith(EPP_HEAD) or frame.find(0xFF, 2) < 0:
        return frame
    return EPP_HEAD + frame[2:].replace(b"\xff", _EPP_ESCAPE)


def biz_decrypt(
    ciphertext: bytes,
    local_key: str,
    *,
    cipher: Cipher | None = None,
) -> tuple[int, bytes]:
    """Decrypt a uSS biz-data payload, verify integrity MD5, and return ``(biz_sn, body)``."""
    n = (len(ciphertext) // 16) * 16
    if n < 48:
        raise LocalKeyAuthError("uSS biz ciphertext too short")
    aes = cipher if cipher is not None else uss_aes_cipher(local_key)
    ct_mv: memoryview | None = None
    pt_mv: memoryview | None = None
    try:
        if n != len(ciphertext):
            ct_mv = memoryview(ciphertext)[:n]
            pt = _aes_cbc(aes, ct_mv, decrypt=True)
        else:
            pt = _aes_cbc(aes, ciphertext, decrypt=True)
        pt_mv = memoryview(pt)
        rawlen, sn = _BIZ_HDR_STRUCT.unpack_from(pt_mv, 0)
        datalen = rawlen - 0x28
        if not 0x28 < rawlen <= min(len(ciphertext) - 2, 0xE028) or 0x2A + datalen > len(pt):
            raise LocalKeyAuthError(
                f"uSS biz decrypt bad rawlen={rawlen} (payload={len(ciphertext)}B); check localKey"
            )
        if not hmac.compare_digest(
            hashlib.md5(pt_mv[0x26 : 0x26 + datalen + 4]).digest(),
            pt_mv[6:22],
        ):
            raise LocalKeyAuthError("uSS biz MD5 integrity check failed; wrong or stale localKey")
        return sn, pt[0x2A : 0x2A + datalen]
    finally:
        if pt_mv is not None:
            pt_mv.release()
        if ct_mv is not None:
            ct_mv.release()


def biz_encrypt(
    sn: int,
    data: bytes,
    local_key: str,
    *,
    pre4: bytes | None = None,
    cipher: Cipher | None = None,
) -> bytes:
    """Encrypt an outbound biz-data payload with AES-128-CBC (IV=0) and 5-digit nonce trailer."""
    data_len = len(data)
    if data_len > _MAX_BIZ_DATA_LEN:
        raise HaierLocalProtocolError(f"uSS biz payload too large: {data_len}")
    if pre4 is None:
        nonce5 = f"{secrets.randbelow(90000) + 10000}".encode("ascii")
    else:
        if len(pre4) < 4:
            raise HaierLocalProtocolError("uSS biz pre4 nonce must be at least 4 bytes")
        if len(pre4) == 4:
            nonce5 = pre4 + f"{secrets.randbelow(10)}".encode("ascii")
        else:
            nonce5 = pre4[:5]
    pre4b = nonce5[:4]
    rawlen = 0x28 + data_len
    padded_len = (0x2A + data_len + 15) & ~15
    pt = bytearray(padded_len)
    _BIZ_HDR_STRUCT.pack_into(pt, 0, rawlen, sn & 0xFFFFFFFF)
    md5 = hashlib.md5(pre4b)
    md5.update(data)
    pt[6:22] = md5.digest()
    pt[0x26:0x2A] = pre4b
    pt[0x2A : 0x2A + data_len] = data
    aes = cipher if cipher is not None else uss_aes_cipher(local_key)
    return _aes_cbc(aes, memoryview(pt), decrypt=False) + nonce5


def build_epp_frame(frame_type: int, cmd: bytes, data: bytes = b"") -> bytes:
    """Build an EPP ``FF FF | len | 00*6 | type | cmd(2) | data | checksum`` frame."""
    if len(cmd) != 2:
        raise HaierLocalProtocolError("EPP cmd must be exactly 2 bytes")
    data_len = len(data)
    body_len = 10 + data_len
    if body_len > 0xFF:
        raise HaierLocalProtocolError(f"EPP frame body too large: {body_len}")
    out = bytearray(13 + data_len)
    out[0:2] = EPP_HEAD
    out[2] = body_len
    out[9] = frame_type & 0xFF
    out[10:12] = cmd
    end = 12 + data_len
    if data_len:
        out[12:end] = data
    with memoryview(out)[2:end] as body_mv:
        checksum = sum(body_mv)
    ff_count = out.count(b"\xff", 2, end)
    if ff_count:
        checksum += 0x55 * ff_count
    out[end] = checksum & 0xFF
    return bytes(out)


def build_cae_op_request(
    epp_frame: bytes,
    device_id: str,
    counter: int = 1,
    *,
    did_bytes: bytes | None = None,
) -> bytes:
    """Wrap an EPP frame inside a CAE 0x2714 outbound request envelope."""
    wire = stuff_epp(epp_frame)
    did = did_bytes if did_bytes is not None else normalize_device_id(device_id)
    return (
        _CAE_OP_REQUEST_PREFIX
        + did
        + _CAE_TAIL_STRUCT.pack(counter & 0xFFFFFFFF, len(wire))
        + wire
    )


def read_epp_field(data: bytes, start_word: int, start_bit: int, length: int) -> int | None:
    """Extract an unsigned bitfield from a 16-bit big-endian word array (1-based *start_word*)."""
    if start_word < 1 or start_bit < 0 or length <= 0:
        return None
    high = start_word - start_bit // 16
    low = start_word - (start_bit + length - 1) // 16
    end = 2 * high
    if low < 1 or end > len(data):
        return None
    with memoryview(data) as mv:
        raw = int.from_bytes(mv[2 * (low - 1) : end], "big")
    return (raw >> (start_bit % 16)) & ((1 << length) - 1)


def _try_parse_epp_candidate(candidate: bytes) -> tuple[int, bytes, bytes] | None:
    if not candidate.startswith(EPP_HEAD):
        return None
    frame = destuff_epp(candidate)
    if len(frame) < 13:
        return None
    declared = frame[2]
    end = 2 + declared  # index of trailing checksum byte
    if declared < 10 or end >= len(frame):
        return None
    body = frame[2:end]
    got_cs = frame[end]
    raw_sum = sum(body) & 0xFF
    if got_cs != raw_sum:
        if 0xFF not in body:
            return None
        if got_cs != (raw_sum + 0x55 * body.count(0xFF)) & 0xFF:
            return None
    return frame[9], frame[10:12], frame[12:end]


def epp_frame_parts(blob: bytes) -> tuple[int, bytes, bytes] | None:
    """Extract and checksum-validate ``(frame_type, cmd, data)`` from a CAE/EPP payload."""
    if len(blob) >= 82 and blob[80:82] == EPP_HEAD:
        (op,) = _U32_STRUCT.unpack_from(blob, 0)
        cae_len = 0
        if op == CAE_OP_REPORT:
            (cae_len,) = _U16_STRUCT.unpack_from(blob, 78)
        elif op == CAE_OP_REQUEST:
            (cae_len,) = _U32_STRUCT.unpack_from(blob, 76)
        if op in (CAE_OP_REPORT, CAE_OP_REQUEST):
            if 13 <= cae_len <= len(blob) - 80:
                parsed = _try_parse_epp_candidate(blob[80 : 80 + cae_len])
                if parsed is not None:
                    return parsed
            if 80 + cae_len != len(blob):
                parsed = _try_parse_epp_candidate(blob[80:])
                if parsed is not None:
                    return parsed

    pos = 0
    while True:
        at = blob.find(EPP_HEAD, pos)
        if at < 0:
            return None
        parsed = _try_parse_epp_candidate(blob[at:])
        if parsed is not None:
            return parsed
        pos = at + 2
