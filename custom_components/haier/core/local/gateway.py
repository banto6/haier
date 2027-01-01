"""Local LAN gateway coordinator for Haier uSS v2 appliances."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import contextlib
from dataclasses import dataclass, field
import functools
import logging
import ssl
import time
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

try:
    from homeassistant.components.network import async_get_ipv4_broadcast_addresses
except ImportError:  # pragma: no cover - defensive fallback
    async_get_ipv4_broadcast_addresses = None  # type: ignore[assignment]

from ...const import DOMAIN
from ..device import HaierDevice
from ..event import EVENT_DEVICE_DATA_CHANGED, EVENT_DEVICE_ONLINE_CHANGED, fire_event
from .codec import LocalDeviceCodec, find_local_codec
from .discovery import UDiscoveryInfo, async_udiscovery_discover
from .key_client import _get_china_gateway_ssl_context, fetch_china_local_key
from .protocol import USS_PORT, HaierLocalProtocolError, normalize_device_id_str
from .session import HaierUssSession

_LOGGER = logging.getLogger(__name__)

_KEY_STORE_KEY = "haier/local_keys.json"
_KEY_ROTATION_COOLDOWN_S = 60.0
_REDISCOVER_COOLDOWN_S = 300.0
_KEY_FETCH_CONCURRENCY = 4
_monotonic = time.monotonic
_EMPTY_ATTR_KEYS: frozenset[str] = frozenset()


def _safe_int(val: Any, default: int | None) -> int | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


@dataclass(slots=True)
class _LocalSessionEntry:
    device_id: str
    codec: LocalDeviceCodec
    session: HaierUssSession
    local_marked_offline: bool = False
    last_published_attrs: dict[str, Any] = field(default_factory=dict)
    command_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class HaierLocalGateway:
    """Manage local LAN uSS v2 sessions with automatic cloud fallback."""

    __slots__ = (
        "_hass",
        "_token_provider",
        "_extra_hosts",
        "_store",
        "_store_lock",
        "_key_cache",
        "_cache_dirty",
        "_sessions",
        "_sessions_by_raw_id",
        "_last_rotation_at",
        "_last_rediscover_at",
        "_rediscover_task",
        "_stopped",
    )

    def __init__(
        self,
        hass: HomeAssistant,
        token_provider: Callable[[], str],
        extra_hosts: Iterable[str] = (),
    ) -> None:
        self._hass = hass
        self._token_provider = token_provider
        self._extra_hosts = tuple(h.strip() for h in extra_hosts if h and h.strip())
        self._store = Store(hass, 1, _KEY_STORE_KEY, private=True, atomic_writes=True)
        self._store_lock = asyncio.Lock()
        self._key_cache: dict[str, dict[str, Any]] = {}
        self._cache_dirty = False
        self._sessions: dict[str, _LocalSessionEntry] = {}
        self._sessions_by_raw_id: dict[str, _LocalSessionEntry] = {}
        self._last_rotation_at: dict[str, float] = {}
        self._last_rediscover_at: dict[str, float] = {}
        self._rediscover_task: asyncio.Task[dict[str, UDiscoveryInfo]] | None = None
        self._stopped = False

    async def _load_cache(self) -> dict[str, dict[str, Any]]:
        async with self._store_lock:
            try:
                loaded = await self._store.async_load()
            except Exception as err:
                _LOGGER.warning("Failed to load Haier local key cache: %s", err)
                loaded = None
            if isinstance(loaded, dict):
                self._key_cache = {
                    normalize_device_id_str(k): v
                    for k, v in loaded.items()
                    if isinstance(k, str) and isinstance(v, dict)
                }
            else:
                self._key_cache = {}
            self._cache_dirty = False
            return self._key_cache

    async def _stage_entry(
        self,
        norm_did: str,
        *,
        host: str,
        port: int,
        local_key: str,
        version: int | None,
        flush: bool = True,
    ) -> None:
        record = {
            "host": host,
            "port": int(port),
            "local_key": local_key,
            "version": version,
        }
        async with self._store_lock:
            if self._key_cache.get(norm_did) != record:
                self._key_cache[norm_did] = record
                self._cache_dirty = True
            if not flush or not self._cache_dirty:
                return
            try:
                await self._store.async_save(self._key_cache)
                self._cache_dirty = False
            except Exception as err:
                _LOGGER.warning("Failed to save Haier local key cache: %s", err)

    async def _flush_cache(self) -> None:
        async with self._store_lock:
            if not self._cache_dirty:
                return
            try:
                await self._store.async_save(self._key_cache)
                self._cache_dirty = False
            except Exception as err:
                _LOGGER.warning("Failed to save Haier local key cache: %s", err)

    async def _broadcast_addrs(self) -> tuple[str, ...]:
        if async_get_ipv4_broadcast_addresses is None:
            return ("255.255.255.255",)
        try:
            addrs = await async_get_ipv4_broadcast_addresses(self._hass)
            out = tuple(str(a) for a in sorted(addrs, key=str))
            return out or ("255.255.255.255",)
        except Exception:
            return ("255.255.255.255",)

    async def async_start(self, target_devices: list[HaierDevice]) -> None:
        """Discover supported local devices, ensure localKeys, and start uSS sessions."""
        self._stopped = False
        supported: list[tuple[HaierDevice, LocalDeviceCodec]] = []
        for device in target_devices:
            codec = find_local_codec(
                device.product_name,
                device.product_code,
                device.type,
                getattr(device, "wifi_type", None),
            )
            if codec is not None:
                supported.append((device, codec))

        if not supported:
            _LOGGER.debug("No Haier devices match a local uSS codec; staying on cloud gateway")
            return

        cache = await self._load_cache()
        bcast_addrs = await self._broadcast_addrs()
        expected_ids = tuple(normalize_device_id_str(d.id) for d, _ in supported)
        discovered = await async_udiscovery_discover(
            timeout=2.5,
            extra_hosts=self._extra_hosts,
            broadcast_addrs=bcast_addrs,
            expected_device_ids=expected_ids,
        )
        if self._stopped:
            return

        candidates: list[tuple[HaierDevice, LocalDeviceCodec, str, str, int, str, int | None]] = []
        missing_key_indices: list[int] = []
        for device, codec in supported:
            norm_did = normalize_device_id_str(device.id)
            cached = cache.get(norm_did) or {}
            uinfo = discovered.get(norm_did)

            host = (uinfo.host if uinfo and uinfo.host else str(cached.get("host") or "")).strip()
            cached_port = _safe_int(cached.get("port"), USS_PORT) or USS_PORT
            port = int(uinfo.port if uinfo and uinfo.port else cached_port)
            if not host:
                _LOGGER.debug(
                    "Haier device %s (%s) not found via UDISCOVERY; keeping cloud-only",
                    device.id,
                    device.product_name,
                )
                continue

            local_key = str(cached.get("local_key") or "").strip()
            key_ver = _safe_int(cached.get("version"), None)
            idx = len(candidates)
            candidates.append((device, codec, norm_did, host, port, local_key, key_ver))
            if not local_key:
                missing_key_indices.append(idx)

        fetched_keys: dict[int, tuple[str, int | None]] = {}
        if missing_key_indices:
            token = self._token_provider()
            batch_ctx: ssl.SSLContext | None = None
            if len(missing_key_indices) > 1:
                with contextlib.suppress(Exception):
                    batch_ctx = await _get_china_gateway_ssl_context()
            sem = asyncio.Semaphore(_KEY_FETCH_CONCURRENCY)

            async def _fetch_one(idx: int) -> None:
                dev = candidates[idx][0]
                async with sem:
                    try:
                        if batch_ctx is not None:
                            fetched_keys[idx] = await fetch_china_local_key(
                                token, dev.id, ssl_ctx=batch_ctx
                            )
                        else:
                            fetched_keys[idx] = await fetch_china_local_key(token, dev.id)
                    except asyncio.CancelledError:
                        raise
                    except Exception as err:
                        _LOGGER.warning(
                            "Failed to fetch localKey for Haier device %s (%s): %s; staying on cloud",
                            dev.id,
                            dev.product_name,
                            err,
                        )

            await asyncio.gather(*(_fetch_one(idx) for idx in missing_key_indices))
            if self._stopped:
                return

        try:
            for idx, (device, codec, norm_did, host, port, local_key, key_ver) in enumerate(candidates):
                if self._stopped:
                    break
                if not local_key:
                    fetched = fetched_keys.get(idx)
                    if not fetched:
                        continue
                    local_key, key_ver = fetched

                await self._stage_entry(
                    norm_did,
                    host=host,
                    port=port,
                    local_key=local_key,
                    version=key_ver,
                    flush=False,
                )
                if self._stopped:
                    break

                existing = self._sessions.pop(norm_did, None)
                if existing is not None:
                    self._sessions_by_raw_id.pop(existing.device_id, None)
                    await existing.session.stop(clear_callbacks=True)

                entry = self._build_entry(
                    device=device,
                    codec=codec,
                    norm_did=norm_did,
                    host=host,
                    port=port,
                    local_key=local_key,
                    key_ver=key_ver,
                )
                self._sessions[norm_did] = entry
                self._sessions_by_raw_id[entry.device_id] = entry
                entry.session.start()
                _LOGGER.info(
                    "Started Haier uSS v2 local session for %s (%s) at %s:%s",
                    device.id,
                    codec.name,
                    host,
                    port,
                )
        finally:
            await self._flush_cache()

    def _on_session_status(self, norm_did: str, attrs: dict[str, Any], _ft: int) -> None:
        if self._stopped:
            return
        entry = self._sessions.get(norm_did)
        if entry is None:
            return
        prev = entry.last_published_attrs
        if not prev:
            entry.last_published_attrs = dict(attrs)
            payload = attrs
        else:
            payload = {
                k: v
                for k, v in attrs.items()
                if k not in prev or type(prev[k]) is not type(v) or prev[k] != v
            }
            if not payload:
                return
            prev.update(payload)
        fire_event(
            self._hass,
            EVENT_DEVICE_DATA_CHANGED,
            {
                "deviceId": entry.device_id,
                "attributes": payload,
                "source": "local",
            },
        )

    def _on_session_state(self, norm_did: str, up: bool, _err: Exception | None) -> None:
        if self._stopped:
            return
        entry = self._sessions.get(norm_did)
        if entry is None:
            return
        if up:
            if entry.local_marked_offline:
                entry.local_marked_offline = False
                fire_event(
                    self._hass,
                    EVENT_DEVICE_ONLINE_CHANGED,
                    {
                        "deviceId": entry.device_id,
                        "online": True,
                    },
                )
            return
        entry.last_published_attrs.clear()
        domain_data = self._hass.data.get(DOMAIN)
        cloud_gw = domain_data.get("cloud_gateway") if domain_data is not None else None
        if cloud_gw is not None and hasattr(cloud_gw, "invalidate_device_cache"):
            cloud_gw.invalidate_device_cache(entry.device_id)
        cloud_up = bool(domain_data.get("gateway_connected")) if domain_data is not None else False
        cloud_dev_online = (
            domain_data.get("cloud_device_online", {}).get(entry.device_id)
            if domain_data is not None
            else None
        )
        if not cloud_up or cloud_dev_online is False:
            entry.local_marked_offline = True
            fire_event(
                self._hass,
                EVENT_DEVICE_ONLINE_CHANGED,
                {
                    "deviceId": entry.device_id,
                    "online": False,
                },
            )

    async def _on_session_key_rotated(
        self, norm_did: str, _dev_ver: int | None, _held_ver: int | None
    ) -> tuple[str, int | None] | None:
        if self._stopped:
            return None
        entry = self._sessions.get(norm_did)
        if entry is None:
            return None
        now = _monotonic()
        last = self._last_rotation_at.get(norm_did)
        if last is not None and now - last < _KEY_ROTATION_COOLDOWN_S:
            return None
        self._last_rotation_at[norm_did] = now
        token = self._token_provider()
        new_key, new_ver = await fetch_china_local_key(token, entry.device_id)
        await self._stage_entry(
            norm_did,
            host=entry.session.host,
            port=entry.session.port,
            local_key=new_key,
            version=new_ver,
            flush=True,
        )
        return new_key, new_ver

    async def _run_coalesced_rediscovery(self) -> dict[str, UDiscoveryInfo]:
        task = self._rediscover_task
        if task is None or task.done():
            expected_ids = tuple(self._sessions.keys())

            async def _discover() -> dict[str, UDiscoveryInfo]:
                bcast_addrs = await self._broadcast_addrs()
                return await async_udiscovery_discover(
                    timeout=2.0,
                    extra_hosts=self._extra_hosts,
                    broadcast_addrs=bcast_addrs,
                    expected_device_ids=expected_ids,
                )

            task = asyncio.create_task(_discover(), name="haier_local_rediscover")
            self._rediscover_task = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self._rediscover_task is task:
                self._rediscover_task = None

    async def _on_session_rediscover(self, norm_did: str) -> tuple[str, int] | None:
        if self._stopped:
            return None
        entry = self._sessions.get(norm_did)
        if entry is None:
            return None
        now = _monotonic()
        last = self._last_rediscover_at.get(norm_did)
        if last is not None and now - last < _REDISCOVER_COOLDOWN_S:
            return None
        self._last_rediscover_at[norm_did] = now
        discovered = await self._run_coalesced_rediscovery()
        uinfo = discovered.get(norm_did)
        if uinfo is None or not uinfo.host:
            return None
        await self._stage_entry(
            norm_did,
            host=uinfo.host,
            port=uinfo.port,
            local_key=entry.session.local_key,
            version=entry.session.expected_version,
            flush=True,
        )
        return uinfo.host, uinfo.port

    def _build_entry(
        self,
        *,
        device: HaierDevice,
        codec: LocalDeviceCodec,
        norm_did: str,
        host: str,
        port: int,
        local_key: str,
        key_ver: int | None,
    ) -> _LocalSessionEntry:
        session = HaierUssSession(
            host,
            device.id,
            local_key,
            decode_status=codec.decode_status,
            decode_epp=getattr(codec, "decode_epp", None),
            port=port,
            expected_version=key_ver,
            on_status=functools.partial(self._on_session_status, norm_did),
            on_state=functools.partial(self._on_session_state, norm_did),
            on_key_rotated=functools.partial(self._on_session_key_rotated, norm_did),
            on_rediscover=functools.partial(self._on_session_rediscover, norm_did),
        )
        return _LocalSessionEntry(device_id=device.id, codec=codec, session=session)

    def _lookup_entry(self, device_id: str) -> _LocalSessionEntry | None:
        entry = self._sessions_by_raw_id.get(device_id)
        if entry is not None:
            return entry
        return self._sessions.get(normalize_device_id_str(device_id))

    def is_device_connected(self, device_id: str) -> bool:
        """Return whether a device currently has an active uSS v2 LAN session."""
        entry = self._lookup_entry(device_id)
        return bool(entry is not None and entry.session.connected)

    def get_live_attributes(self, device_id: str) -> frozenset[str]:
        """Return attribute names actively populated by a connected local session."""
        entry = self._lookup_entry(device_id)
        if entry is None or not entry.session.connected:
            return _EMPTY_ATTR_KEYS
        return entry.session.live_attribute_keys

    @staticmethod
    async def _confirm_single_write(entry: _LocalSessionEntry, name: str, frame: bytes) -> bool:
        """Compare a fresh status with the encoded request, independent of HA value types."""
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(0.2)
            data = await entry.session.async_read_status_data()
            if data is None:
                return False
            if entry.codec.single_write_matches(name, frame, data):
                return True
        return False

    async def _confirm_group_write(
        self,
        entry: _LocalSessionEntry,
        attributes: dict[str, Any],
        frame: bytes,
    ) -> bool:
        """Read fresh status after a group write and confirm requested fields landed."""
        for attempt in range(3):
            fresh = await entry.session.async_read_status_data()
            if fresh is not None:
                try:
                    if entry.codec.group_write_matches(attributes, frame, fresh):
                        return True
                except Exception as err:  # pragma: no cover - defensive logging
                    _LOGGER.debug(
                        "Local codec %s group confirmation failed: %s",
                        entry.codec.name,
                        err,
                    )
            if attempt < 2:
                await asyncio.sleep(0.05)
        return False

    async def async_send_command_partial(
        self, device_id: str, attributes: dict[str, Any]
    ) -> dict[str, Any]:
        """Send supported attributes locally and return any remaining unsent attributes."""
        if not isinstance(attributes, dict) or not attributes:
            return {}
        entry = self._lookup_entry(device_id)
        if entry is None or not entry.session.connected:
            return dict(attributes)

        # Serialize the whole per-device transaction.  A compact-12 group write is a
        # full-state read-modify-write; interleaving two logical commands from HA
        # (for example climate onOff + operationMode) would let a stale baseline
        # overwrite the previous command (e.g. open then immediately close).
        async with entry.command_lock:
            if getattr(entry.codec, "group_write", False):
                fresh_status = await entry.session.async_read_status_data()
                if fresh_status is None:
                    return dict(attributes)
                try:
                    frame = entry.codec.encode_group_command(attributes, fresh_status)
                except (ValueError, TypeError, OverflowError, HaierLocalProtocolError) as err:
                    _LOGGER.debug(
                        "Local codec %s rejected group control %r for %s (%s); falling back to cloud",
                        entry.codec.name,
                        attributes,
                        device_id,
                        err,
                    )
                    return dict(attributes)
                if frame is None:
                    return dict(attributes)
                try:
                    await entry.session.send_epp(frame)
                except (TimeoutError, HaierLocalProtocolError, OSError) as err:
                    _LOGGER.warning(
                        "Local uSS group command failed for %s (%s); falling back to cloud",
                        device_id,
                        err,
                    )
                    return dict(attributes)
                # Keep the lock until a fresh 4D01 read shows the command landed,
                # so the next queued command reads the updated baseline.
                if not await self._confirm_group_write(entry, attributes, frame):
                    _LOGGER.warning(
                        "Local uSS group command for %s sent but fresh status did not confirm it",
                        device_id,
                    )
                return {}

            encoded: list[tuple[str, Any, bytes]] = []
            for attr_name, value in attributes.items():
                try:
                    frame = entry.codec.encode_command(attr_name, value)
                except (ValueError, TypeError, OverflowError, HaierLocalProtocolError) as err:
                    _LOGGER.debug(
                        "Local codec %s rejected %s=%r for %s (%s); falling back to cloud",
                        entry.codec.name,
                        attr_name,
                        value,
                        device_id,
                        err,
                    )
                    return dict(attributes)
                if frame is None:
                    return dict(attributes)
                encoded.append((attr_name, value, frame))

            for idx, (attr_name, _value, frame) in enumerate(encoded):
                try:
                    await entry.session.send_epp(frame)
                    if getattr(entry.codec, "verify_single_write", False):
                        if not await self._confirm_single_write(entry, attr_name, frame):
                            _LOGGER.warning("Local status did not confirm %s on %s", attr_name, device_id)
                            return {k: v for k, v, _ in encoded[idx:]}
                except (TimeoutError, HaierLocalProtocolError, OSError) as err:
                    _LOGGER.warning(
                        "Local uSS command failed for %s (%s); falling back to cloud",
                        device_id,
                        err,
                    )
                    return {k: v for k, v, _ in encoded[idx:]}

            return {}

    async def async_try_send_command(self, device_id: str, attributes: dict[str, Any]) -> bool:
        """Attempt to send *attributes* over LAN uSS v2; return ``False`` to fall back to cloud."""
        if not isinstance(attributes, dict) or not attributes:
            return False
        remaining = await self.async_send_command_partial(device_id, attributes)
        return len(remaining) == 0

    async def async_stop(self) -> None:
        """Stop all active uSS v2 sessions concurrently and release transient caches."""
        self._stopped = True
        rediscover_task, self._rediscover_task = self._rediscover_task, None
        if rediscover_task is not None and not rediscover_task.done():
            rediscover_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await rediscover_task

        sessions = [entry.session for entry in self._sessions.values()]
        self._sessions.clear()
        self._sessions_by_raw_id.clear()
        self._key_cache.clear()
        self._last_rotation_at.clear()
        self._last_rediscover_at.clear()
        if sessions:
            await asyncio.gather(
                *(session.stop(clear_callbacks=True) for session in sessions),
                return_exceptions=True,
            )
