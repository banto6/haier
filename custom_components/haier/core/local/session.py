"""Persistent Haier uSS v2 TCP 56800 session."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
import inspect
import logging
import socket
import struct
import time
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher

from .discovery import async_udiscovery_query
from .protocol import (
    EPP_CMD_GET_ALL,
    EPP_FRAME_TYPE_CTRL,
    EPP_FRAME_TYPE_REFUSED,
    EPP_FRAME_TYPE_REPORT,
    EPP_FRAME_TYPE_RESP,
    EPP_RPT_STATUS,
    FLAG_BIZ_ENCRYPTED,
    INFO_BIZ,
    INFO_HEARTBEAT,
    INFO_HEARTBEAT_RESP,
    INFO_HELLO,
    INFO_HELLO_DONE,
    INFO_HELLO_DONE_RESP,
    INFO_HELLO_RESP,
    MAX_USS_BUF,
    TYPE_BYTE_V2,
    USS_PORT,
    HaierLocalProtocolError,
    IncompleteUssFrameError,
    LocalKeyAuthError,
    LocalKeyRotatedError,
    UssMessage,
    biz_decrypt,
    biz_encrypt,
    build_cae_op_request,
    build_epp_frame,
    decode_uss,
    encode_uss,
    epp_frame_parts,
    hello_frame,
    normalize_device_id,
    normalize_device_id_str,
    parse_hello_resp,
    uss_aes_cipher,
)

_LOGGER = logging.getLogger(__name__)
_REDISCOVER_THRESHOLD = 3
_U32_STRUCT = struct.Struct(">I")
_EPP_GET_ALL_FRAME = build_epp_frame(EPP_FRAME_TYPE_CTRL, EPP_CMD_GET_ALL)


async def _read_uss_until(
    reader: asyncio.StreamReader,
    buf: bytearray,
    timeout: float,
    *,
    expect_type: int,
) -> UssMessage:
    deadline = time.monotonic() + max(0.1, float(timeout))
    while True:
        while buf:
            try:
                msg, consumed = decode_uss(buf)
            except IncompleteUssFrameError:
                break
            del buf[:consumed]
            if msg.info_type == expect_type:
                return msg
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"timed out waiting for uSS info_type={expect_type}")
        chunk = await asyncio.wait_for(reader.read(4096), timeout=rem)
        if not chunk:
            raise HaierLocalProtocolError(f"peer closed before uSS info_type={expect_type}")
        buf.extend(chunk)
        if len(buf) > MAX_USS_BUF:
            raise HaierLocalProtocolError("uSS receive buffer exceeded limit")


def _configure_tcp_socket(writer: asyncio.StreamWriter) -> None:
    """Enable TCP_NODELAY and SO_KEEPALIVE independently on *writer*'s socket."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    with contextlib.suppress(OSError, AttributeError):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    with contextlib.suppress(OSError, AttributeError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)


def _is_transient_peer_drop(err: Exception | None) -> bool:
    if err is None or isinstance(err, LocalKeyAuthError):
        return False
    if isinstance(err, (ConnectionResetError, BrokenPipeError, EOFError, TimeoutError)):
        return True
    return "peer closed connection" in str(err).lower()


def _consume_future_exception(fut: asyncio.Future[Any]) -> None:
    if fut.done() and not fut.cancelled():
        with contextlib.suppress(Exception):
            fut.exception()


class HaierUssSession:
    """Persistent Haier uSS v2 TCP 56800 session with passive push, 4D01 keepalive, and 0xEA64 RTT probe."""

    __slots__ = (
        "host",
        "port",
        "_local_key",
        "_aes_cipher",
        "timeout",
        "keepalive_s",
        "_passive_wait_s",
        "_key_rotation_retry_s",
        "_transient_retry_s",
        "expected_version",
        "_decode_status",
        "_decode_epp",
        "_on_status",
        "_on_state",
        "_on_rtt",
        "_on_key_rotated",
        "_on_rediscover",
        "_clock",
        "_resolved_did",
        "_did_bytes",
        "_stopped",
        "_connected",
        "_attrs",
        "_attr_keys",
        "_last_status_data",
        "_status_fut",
        "_localkey_version",
        "_last_rtt_ms",
        "_last_error",
        "_writer",
        "_task",
        "_ka_task",
        "_ready_ev",
        "_send_lock",
        "_cmd_lock",
        "_hb_lock",
        "_cmd_fut",
        "_hb_pending",
        "_biz_waiters",
        "_session_id",
        "_speak",
        "_biz_sn",
        "_op_counter",
        "_hb_sn",
        "_last_rx_at",
    )

    def __init__(
        self,
        host: str,
        device_id: str,
        local_key: str,
        *,
        decode_status: Callable[[bytes], dict[str, Any] | None],
        decode_epp: Callable[[int, bytes, bytes], dict[str, Any] | None] | None = None,
        port: int = USS_PORT,
        timeout: float = 4.0,
        keepalive_s: float = 9.0,
        passive_wait_s: float = 0.5,
        key_rotation_retry_s: float = 1.0,
        transient_retry_s: float = 0.2,
        expected_version: int | None = None,
        on_status: Callable[[dict[str, Any], int], None] | None = None,
        on_state: Callable[[bool, Exception | None], None] | None = None,
        on_rtt: Callable[[float], None] | None = None,
        on_key_rotated: Callable[
            [int | None, int | None],
            Awaitable[tuple[str, int | None] | None] | tuple[str, int | None] | None,
        ]
        | None = None,
        on_rediscover: Callable[
            [], Awaitable[tuple[str, int] | None] | tuple[str, int] | None
        ]
        | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.host = host.strip()
        self.port = int(port)
        self._local_key = local_key
        self._aes_cipher: Cipher | None = None
        self.timeout = max(0.3, float(timeout))
        self.keepalive_s = max(0.1, float(keepalive_s))
        self._passive_wait_s = max(0.01, float(passive_wait_s))
        self._key_rotation_retry_s = max(0.01, float(key_rotation_retry_s))
        self._transient_retry_s = max(0.01, float(transient_retry_s))
        self.expected_version = expected_version
        self._decode_status = decode_status
        if decode_epp is not None:
            self._decode_epp = decode_epp
        else:
            bound_self = getattr(decode_status, "__self__", None)
            self._decode_epp = getattr(bound_self, "decode_epp", None)
        self._on_status = on_status
        self._on_state = on_state
        self._on_rtt = on_rtt
        self._on_key_rotated = on_key_rotated
        self._on_rediscover = on_rediscover
        self._clock = clock

        self._resolved_did = normalize_device_id_str(device_id)
        self._did_bytes = normalize_device_id(self._resolved_did) if self._resolved_did else None
        self._stopped = False
        self._connected = False
        self._attrs: dict[str, Any] = {}
        self._attr_keys: frozenset[str] = frozenset()
        self._last_status_data: bytes | None = None
        self._status_fut: asyncio.Future[bytes] | None = None
        self._localkey_version = 0
        self._last_rtt_ms: float | None = None
        self._last_error: Exception | None = None

        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._ka_task: asyncio.Task[None] | None = None
        self._ready_ev = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._cmd_lock = asyncio.Lock()
        self._hb_lock = asyncio.Lock()
        self._cmd_fut: asyncio.Future[dict[str, Any]] | None = None
        self._hb_pending: dict[int, asyncio.Future[float]] = {}
        self._biz_waiters: list[asyncio.Future[None]] = []

        self._session_id = 0
        self._speak = TYPE_BYTE_V2
        self._biz_sn = 0
        self._op_counter = 1
        self._hb_sn = 3
        self._last_rx_at = 0.0

    @property
    def local_key(self) -> str:
        return self._local_key

    @local_key.setter
    def local_key(self, value: str) -> None:
        if value != self._local_key:
            self._local_key = value
            self._aes_cipher = None

    def _get_cipher(self) -> Cipher:
        if self._aes_cipher is None:
            self._aes_cipher = uss_aes_cipher(self._local_key)
        return self._aes_cipher

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def attrs(self) -> dict[str, Any]:
        return dict(self._attrs)

    @property
    def live_attribute_keys(self) -> frozenset[str]:
        return self._attr_keys

    @property
    def last_status_data(self) -> bytes | None:
        """Raw EPP status payload from the latest live status frame, if any."""
        return self._last_status_data

    @property
    def localkey_version(self) -> int:
        return self._localkey_version

    @property
    def resolved_device_id(self) -> str:
        return self._resolved_did

    @property
    def last_rtt_ms(self) -> float | None:
        return self._last_rtt_ms

    def start(self) -> None:
        """Start background uSS v2 session supervisor without blocking."""
        self._stopped = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._supervisor(), name=f"haier_uss:{self.host}")

    async def stop(self, *, clear_callbacks: bool = False) -> None:
        """Close the persistent session and stop background reconnects."""
        self._stopped = True
        self._connected = False
        self._last_status_data = None
        self._last_error = None
        self._ready_ev.clear()
        tasks = [t for t in (self._ka_task, self._task) if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        self._fail_waiters(HaierLocalProtocolError("haier uSS session closed"))
        await self._close_writer()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._ka_task = None
        self._task = None
        if clear_callbacks:
            self._on_status = None
            self._on_state = None
            self._on_rtt = None
            self._on_key_rotated = None
            self._on_rediscover = None

    async def request_reconnect(self) -> None:
        """Close the active socket so the supervisor reconnects promptly."""
        await self._close_writer()

    async def wait_ready(self, timeout: float = 3.0) -> dict[str, Any]:
        """Wait for initial appliance status frame on this persistent session."""
        if self._attrs:
            return dict(self._attrs)
        try:
            await asyncio.wait_for(self._ready_ev.wait(), timeout=max(0.1, float(timeout)))
        except TimeoutError as err:
            if self._last_error is not None:
                raise self._last_error from err
            raise
        return dict(self._attrs)

    def _emit_state(self, up: bool, err: Exception | None) -> None:
        if self._stopped or self._on_state is None:
            return
        with contextlib.suppress(Exception):
            self._on_state(up, err)

    def _notify_biz_waiters(self) -> None:
        for fut in self._biz_waiters:
            if not fut.done():
                fut.set_result(None)
        self._biz_waiters.clear()

    def _fail_waiters(self, err: Exception) -> None:
        if self._cmd_fut is not None and not self._cmd_fut.done():
            self._cmd_fut.set_exception(err)
        if self._status_fut is not None and not self._status_fut.done():
            self._status_fut.set_exception(err)
        for fut in self._hb_pending.values():
            if not fut.done():
                fut.set_exception(err)
        self._hb_pending.clear()
        for fut in self._biz_waiters:
            if not fut.done():
                fut.set_exception(err)
        self._biz_waiters.clear()

    async def _close_writer(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)

    async def _send_raw(self, frame: bytes) -> None:
        async with self._send_lock:
            writer = self._writer
            if writer is None:
                raise HaierLocalProtocolError("haier uSS session not connected")
            writer.write(frame)
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)

    async def _send_biz_epp(self, epp_frame: bytes) -> None:
        async with self._send_lock:
            writer = self._writer
            if writer is None:
                raise HaierLocalProtocolError("haier uSS session not connected")
            cae = build_cae_op_request(
                epp_frame,
                self._resolved_did,
                counter=self._op_counter,
                did_bytes=self._did_bytes,
            )
            self._op_counter = ((self._op_counter + 1) & 0xFFFFFFFF) or 1
            ct = biz_encrypt(self._biz_sn, cae, self._local_key, cipher=self._get_cipher())
            self._biz_sn = (self._biz_sn + 1) & 0xFFFFFFFF
            frame = encode_uss(
                INFO_BIZ,
                0,
                ct,
                type_byte=self._speak,
                flag=FLAG_BIZ_ENCRYPTED,
                session=self._session_id,
            )
            writer.write(frame)
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)

    async def probe_heartbeat(self, *, timeout_s: float = 1.5) -> float | None:
        """Send an ``INFO_HEARTBEAT`` (0xEA64) and measure round-trip time in milliseconds."""
        if self._stopped or not self._connected or self._writer is None:
            return None
        async with self._hb_lock:
            if self._stopped or not self._connected or self._writer is None:
                return None
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[float] = loop.create_future()
            sn: int | None = None
            try:
                async with self._send_lock:
                    writer = self._writer
                    if writer is None or not self._connected:
                        return None
                    sn = self._hb_sn
                    self._hb_sn = ((self._hb_sn + 1) & 0xFFFFFFFF) or 1
                    self._hb_pending[sn] = fut
                    t0 = self._clock()
                    writer.write(
                        encode_uss(
                            INFO_HEARTBEAT,
                            sn,
                            b"",
                            type_byte=self._speak,
                            session=self._session_id,
                        )
                    )
                    await asyncio.wait_for(writer.drain(), timeout=min(self.timeout, timeout_s))
                t1 = await asyncio.wait_for(fut, timeout=timeout_s)
                rtt_ms = max(0.05, (t1 - t0) * 1000.0)
                self._last_rtt_ms = rtt_ms
                if self._on_rtt is not None:
                    with contextlib.suppress(Exception):
                        self._on_rtt(rtt_ms)
                return rtt_ms
            except asyncio.CancelledError:
                raise
            except Exception:
                return None
            finally:
                if sn is not None:
                    self._hb_pending.pop(sn, None)
                _consume_future_exception(fut)

    async def send_epp(self, epp_frame: bytes, *, timeout: float | None = None) -> dict[str, Any]:
        """Send an EPP control frame over the live TCP session and await command acknowledgement."""
        op_timeout = max(0.3, float(self.timeout if timeout is None else timeout))
        async with self._cmd_lock:
            if not self._connected or self._writer is None:
                raise HaierLocalProtocolError("haier uSS session not connected")
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            self._cmd_fut = fut
            try:
                await self._send_biz_epp(epp_frame)
                return await asyncio.wait_for(fut, timeout=op_timeout)
            finally:
                if self._cmd_fut is fut:
                    self._cmd_fut = None
                _consume_future_exception(fut)

    async def async_read_status_data(self, *, timeout: float | None = None) -> bytes | None:
        """Send a read-only 4D01 query and return the fresh EPP status payload.

        Used as the read step of a read-modify-write group control so stale cached
        state is never used as the baseline.  Returns ``None`` on timeout or error.
        """
        if self._stopped or not self._connected or self._writer is None:
            return None
        op_timeout = max(0.3, float(self.timeout if timeout is None else timeout))
        async with self._cmd_lock:
            if self._stopped or not self._connected or self._writer is None:
                return None
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[bytes] = loop.create_future()
            self._status_fut = fut
            try:
                await self._send_biz_epp(_EPP_GET_ALL_FRAME)
                return await asyncio.wait_for(fut, timeout=op_timeout)
            except (TimeoutError, HaierLocalProtocolError, OSError):
                return None
            finally:
                if self._status_fut is fut:
                    self._status_fut = None
                _consume_future_exception(fut)

    async def _query_4d01(self) -> bool:
        async with self._cmd_lock:
            if self._stopped or not self._connected or self._writer is None:
                return False
            fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._biz_waiters.append(fut)
            try:
                await self._send_biz_epp(_EPP_GET_ALL_FRAME)
                await asyncio.wait_for(fut, timeout=min(self.timeout, 4.0))
                return True
            except (TimeoutError, HaierLocalProtocolError, OSError):
                return False
            finally:
                if fut in self._biz_waiters:
                    self._biz_waiters.remove(fut)
                _consume_future_exception(fut)

    async def _keepalive_loop(self, initial_ev: asyncio.Event) -> None:
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(initial_ev.wait(), timeout=self._passive_wait_s)
            if not initial_ev.is_set() and not self._stopped and self._writer is not None:
                await self._query_4d01()
            if self._on_rtt is not None:
                await self.probe_heartbeat(timeout_s=min(self.timeout, 1.5))

            ka_tick = 0
            next_sleep = self.keepalive_s
            while not self._stopped and self._writer is not None:
                await asyncio.sleep(next_sleep)
                if self._stopped or self._writer is None:
                    break
                cycle_t0 = self._clock()
                ka_tick += 1
                # 4D01 refreshes all attributes and resets the module's ~17s INFO_BIZ watchdog.
                # Skip only if a user command already holds _cmd_lock (which also resets the watchdog).
                ran_4d01 = False
                ok_4d01 = True
                if not self._cmd_lock.locked():
                    ran_4d01 = True
                    ok_4d01 = await self._query_4d01()
                stale = (self._clock() - self._last_rx_at) > (self.keepalive_s + max(self.timeout, 6.0))
                need_hb = (
                    (not ok_4d01)
                    or (not ran_4d01)
                    or (self._on_rtt is not None)
                    or (ka_tick % 5 == 0)
                    or stale
                )
                hb_rtt = await self.probe_heartbeat(timeout_s=min(self.timeout, 1.5)) if need_hb else 1.0
                if (not ok_4d01 and hb_rtt is None) or stale:
                    await self._close_writer()
                    break
                elapsed = max(0.0, self._clock() - cycle_t0)
                next_sleep = max(min(0.1, self.keepalive_s), self.keepalive_s - elapsed)
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._close_writer()

    async def _read_loop(
        self, reader: asyncio.StreamReader, buf: bytearray, initial_ev: asyncio.Event
    ) -> None:
        cipher = self._get_cipher()
        while not self._stopped:
            while buf:
                try:
                    msg, consumed = decode_uss(buf)
                except IncompleteUssFrameError:
                    break
                del buf[:consumed]
                self._last_rx_at = self._clock()
                if msg.info_type == INFO_HEARTBEAT_RESP:
                    hb_fut = self._hb_pending.get(msg.sn)
                    if hb_fut is not None and not hb_fut.done():
                        hb_fut.set_result(self._last_rx_at)
                    continue
                if msg.info_type != INFO_BIZ or len(msg.payload) < 48:
                    continue
                _, body = biz_decrypt(msg.payload, self._local_key, cipher=cipher)
                self._notify_biz_waiters()
                parts = epp_frame_parts(body)
                if parts is not None and parts[0] == EPP_FRAME_TYPE_REFUSED:
                    if self._cmd_fut is not None and not self._cmd_fut.done():
                        self._cmd_fut.set_exception(
                            HaierLocalProtocolError("haier appliance refused outbound command")
                        )
                    continue
                if (
                    parts is not None
                    and parts[1] in (EPP_RPT_STATUS, b"\x6d\x5f")
                ):
                    raw_status = bytes(parts[2])
                    self._last_status_data = raw_status
                    status_fut = self._status_fut
                    if status_fut is not None and not status_fut.done():
                        status_fut.set_result(raw_status)
                try:
                    if parts is not None and self._decode_epp is not None:
                        decoded = self._decode_epp(*parts)
                    else:
                        decoded = self._decode_status(body)
                except Exception as err:
                    _LOGGER.debug("Haier local codec failed to decode frame: %s", err)
                    decoded = None
                if decoded is not None:
                    ft = parts[0] if parts is not None else 0
                    self._attrs.update(decoded)
                    if not (decoded.keys() <= self._attr_keys):
                        self._attr_keys = frozenset(self._attrs.keys())
                    self._ready_ev.set()
                    initial_ev.set()
                    need_cmd_res = (
                        self._cmd_fut is not None
                        and not self._cmd_fut.done()
                        and ft != EPP_FRAME_TYPE_REPORT
                        and (ft == EPP_FRAME_TYPE_RESP or ft != 0)
                    )
                    if self._on_status is not None and not self._stopped:
                        with contextlib.suppress(Exception):
                            self._on_status(dict(decoded) if need_cmd_res else decoded, ft)
                    if need_cmd_res and self._cmd_fut is not None and not self._cmd_fut.done():
                        self._cmd_fut.set_result(decoded)

            chunk = await reader.read(4096)
            if not chunk:
                raise HaierLocalProtocolError("haier uSS peer closed connection")
            buf.extend(chunk)
            if len(buf) > MAX_USS_BUF:
                raise HaierLocalProtocolError("uSS receive buffer exceeded limit")

    async def _try_refresh_rotated_key(self, err: Exception) -> bool:
        if self._stopped or self._on_key_rotated is None:
            return False
        dev_ver = err.device_version if isinstance(err, LocalKeyRotatedError) else None
        held_ver = err.held_version if isinstance(err, LocalKeyRotatedError) else self.expected_version
        try:
            res = self._on_key_rotated(dev_ver, held_ver)
            if inspect.isawaitable(res):
                res = await res
        except asyncio.CancelledError:
            raise
        except Exception as refresh_err:
            _LOGGER.warning("Failed to refresh rotated Haier localKey: %s", refresh_err)
            return False
        if not res or not res[0]:
            return False
        new_key, new_ver = res
        new_key_str = str(new_key).strip()
        if not new_key_str:
            return False
        changed = new_key_str != self._local_key or new_ver != self.expected_version
        self.local_key = new_key_str
        self.expected_version = new_ver
        return changed

    async def _try_rediscover(self) -> None:
        if self._stopped or self._on_rediscover is None:
            return
        try:
            res = self._on_rediscover()
            if inspect.isawaitable(res):
                res = await res
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("Haier local rediscovery callback failed: %s", err)
            return
        if res and res[0]:
            self.host = str(res[0]).strip()
            self.port = int(res[1])

    async def _supervisor(self) -> None:
        backoff = 1.0
        connect_failures = 0
        transient_drops = 0
        connected_at = 0.0
        had_silent_retry = False
        try:
            while not self._stopped:
                err_out: Exception | None = None
                was_up = False
                silent_retry = False
                try:
                    if not self._resolved_did:
                        uinfo = await async_udiscovery_query(self.host, timeout=min(self.timeout, 2.0))
                        if uinfo is not None and uinfo.device_id:
                            self._resolved_did = normalize_device_id_str(uinfo.device_id)
                            self._did_bytes = normalize_device_id(self._resolved_did)
                    if not self._resolved_did:
                        raise HaierLocalProtocolError(
                            "haier uSS requires mac/device_id (UDISCOVERY returned none)"
                        )
                    if not self._local_key or not self._local_key.strip():
                        raise LocalKeyAuthError("haier uSS requires localKey")

                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(self.host, self.port), timeout=self.timeout
                    )
                    _configure_tcp_socket(writer)
                    buf = bytearray()
                    self._writer = writer

                    await self._send_raw(hello_frame(self._resolved_did, sn=1))
                    resp = await _read_uss_until(reader, buf, self.timeout, expect_type=INFO_HELLO_RESP)
                    session, kv = parse_hello_resp(resp, expected_version=self.expected_version)
                    speak = resp.type_byte or TYPE_BYTE_V2

                    await self._send_raw(
                        encode_uss(INFO_HELLO_DONE, 2, b"", type_byte=speak, session=session)
                    )
                    done = await _read_uss_until(
                        reader, buf, self.timeout, expect_type=INFO_HELLO_DONE_RESP
                    )
                    _, done_body = biz_decrypt(done.payload, self._local_key, cipher=self._get_cipher())
                    if len(done_body) < 4:
                        raise HaierLocalProtocolError("uSS HELLO_DONE_RESP missing session sequence base")
                    (biz_sn,) = _U32_STRUCT.unpack_from(done_body, 0)

                    self._session_id = session
                    self._speak = speak
                    self._biz_sn = biz_sn
                    self._op_counter = 1
                    self._hb_sn = 3
                    self._localkey_version = kv
                    if kv and self.expected_version is None:
                        self.expected_version = kv
                    self._last_rx_at = self._clock()
                    self._last_error = None
                    backoff = 1.0
                    connect_failures = 0
                    connected_at = self._clock()
                    had_silent_retry = False
                    self._connected = True
                    was_up = True
                    self._emit_state(True, None)

                    initial_ev = asyncio.Event()
                    self._ka_task = asyncio.create_task(
                        self._keepalive_loop(initial_ev), name=f"haier_uss_ka:{self.host}"
                    )
                    await self._read_loop(reader, buf, initial_ev)
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    err_out = err
                    self._last_error = err.with_traceback(None)
                finally:
                    if self._ka_task is not None and not self._ka_task.done():
                        self._ka_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await self._ka_task
                    self._ka_task = None
                    self._connected = False
                    self._last_status_data = None
                    self._fail_waiters(err_out or HaierLocalProtocolError("haier uSS session disconnected"))
                    await self._close_writer()
                    self._session_id = 0
                    self._speak = TYPE_BYTE_V2
                    self._biz_sn = 0
                    self._op_counter = 1
                    self._hb_sn = 3
                    if was_up and not self._stopped and _is_transient_peer_drop(err_out):
                        if self._clock() - connected_at >= 30.0:
                            transient_drops = 0
                        transient_drops += 1
                        if transient_drops <= 2:
                            silent_retry = True
                            had_silent_retry = True
                            _LOGGER.debug(
                                "Haier uSS %s: transient peer disconnect (%s); reconnecting immediately",
                                self.host,
                                err_out,
                            )
                    if not silent_retry and (was_up or had_silent_retry) and not self._stopped:
                        had_silent_retry = False
                        self._emit_state(False, err_out)

                if self._stopped:
                    break
                if silent_retry:
                    await asyncio.sleep(self._transient_retry_s)
                    continue

                is_key_err = isinstance(err_out, LocalKeyAuthError)
                if is_key_err and err_out is not None and await self._try_refresh_rotated_key(err_out):
                    backoff = 1.0
                    await asyncio.sleep(self._key_rotation_retry_s)
                    continue

                if isinstance(err_out, (OSError, TimeoutError)):
                    connect_failures += 1
                    if connect_failures >= _REDISCOVER_THRESHOLD:
                        connect_failures = 0
                        await self._try_rediscover()

                msg = str(err_out or "")
                delay = 30.0 if (is_key_err or "rejected handshake" in msg) else backoff
                backoff = min(30.0, max(1.0, backoff * 2.0))
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
