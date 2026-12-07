"""Local LAN gateway coordinator for Haier uSS v2 appliances."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import logging
import time
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ...const import DOMAIN
from ..device import HaierDevice
from ..event import EVENT_DEVICE_DATA_CHANGED, EVENT_DEVICE_ONLINE_CHANGED, fire_event
from .codec import LocalDeviceCodec, find_local_codec
from .discovery import async_udiscovery_discover
from .key_client import fetch_china_local_key
from .protocol import USS_PORT, HaierLocalProtocolError, normalize_device_id_str
from .session import HaierUssSession

_LOGGER = logging.getLogger(__name__)

_KEY_STORE_KEY = "haier/local_keys.json"
_KEY_ROTATION_COOLDOWN_S = 60.0
_REDISCOVER_COOLDOWN_S = 300.0
_monotonic = time.monotonic


def _safe_int(val: Any, default: int | None) -> int | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


@dataclass(slots=True)
class _LocalSessionEntry:
    device: HaierDevice
    codec: LocalDeviceCodec
    session: HaierUssSession
    local_marked_offline: bool = False


class HaierLocalGateway:
    """Manage local LAN uSS v2 sessions with automatic cloud fallback."""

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
        self._sessions: dict[str, _LocalSessionEntry] = {}
        self._last_rotation_at: dict[str, float] = {}
        self._last_rediscover_at: dict[str, float] = {}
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
                    normalize_device_id_str(k): dict(v)
                    for k, v in loaded.items()
                    if isinstance(k, str) and isinstance(v, dict)
                }
            else:
                self._key_cache = {}
            return {k: dict(v) for k, v in self._key_cache.items()}

    async def _save_entry(
        self,
        norm_did: str,
        *,
        host: str,
        port: int,
        local_key: str,
        version: int | None,
    ) -> None:
        record = {
            "host": host,
            "port": int(port),
            "local_key": local_key,
            "version": version,
        }
        async with self._store_lock:
            if self._key_cache.get(norm_did) == record:
                return
            self._key_cache[norm_did] = record
            try:
                await self._store.async_save(self._key_cache)
            except Exception as err:
                _LOGGER.warning("Failed to save Haier local key cache: %s", err)

    async def _broadcast_addrs(self) -> tuple[str, ...]:
        try:
            from homeassistant.components.network import async_get_ipv4_broadcast_addresses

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
        discovered = await async_udiscovery_discover(
            timeout=2.5,
            extra_hosts=self._extra_hosts,
            broadcast_addrs=bcast_addrs,
        )
        if self._stopped:
            return

        for device, codec in supported:
            if self._stopped:
                break
            norm_did = normalize_device_id_str(device.id)
            cached = cache.get(norm_did, {})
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

            if not local_key:
                try:
                    token = self._token_provider()
                    local_key, key_ver = await fetch_china_local_key(token, device.id)
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    _LOGGER.warning(
                        "Failed to fetch localKey for Haier device %s (%s): %s; staying on cloud",
                        device.id,
                        device.product_name,
                        err,
                    )
                    continue

            await self._save_entry(
                norm_did,
                host=host,
                port=port,
                local_key=local_key,
                version=key_ver,
            )
            if self._stopped:
                break

            existing = self._sessions.pop(norm_did, None)
            if existing is not None:
                await existing.session.stop()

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
            entry.session.start()
            _LOGGER.info(
                "Started Haier uSS v2 local session for %s (%s) at %s:%s",
                device.id,
                codec.name,
                host,
                port,
            )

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
        original_id = device.id
        entry_ref: list[_LocalSessionEntry] = []

        def on_status(attrs: dict[str, Any], _ft: int) -> None:
            if self._stopped:
                return
            fire_event(
                self._hass,
                EVENT_DEVICE_DATA_CHANGED,
                {
                    "deviceId": original_id,
                    "attributes": attrs,
                    "source": "local",
                },
            )

        def on_state(up: bool, _err: Exception | None) -> None:
            if self._stopped or not entry_ref:
                return
            entry = entry_ref[0]
            if up:
                if entry.local_marked_offline:
                    entry.local_marked_offline = False
                    fire_event(
                        self._hass,
                        EVENT_DEVICE_ONLINE_CHANGED,
                        {
                            "deviceId": original_id,
                            "online": True,
                        },
                    )
                return
            domain_data = self._hass.data.get(DOMAIN, {})
            cloud_up = bool(domain_data.get("gateway_connected"))
            cloud_dev_online = domain_data.get("cloud_device_online", {}).get(original_id)
            if not cloud_up or cloud_dev_online is False:
                entry.local_marked_offline = True
                fire_event(
                    self._hass,
                    EVENT_DEVICE_ONLINE_CHANGED,
                    {
                        "deviceId": original_id,
                        "online": False,
                    },
                )

        async def on_key_rotated(
            _dev_ver: int | None, _held_ver: int | None
        ) -> tuple[str, int | None] | None:
            if self._stopped:
                return None
            now = _monotonic()
            last = self._last_rotation_at.get(norm_did)
            if last is not None and now - last < _KEY_ROTATION_COOLDOWN_S:
                return None
            self._last_rotation_at[norm_did] = now
            token = self._token_provider()
            new_key, new_ver = await fetch_china_local_key(token, original_id)
            cur_sess = entry_ref[0].session if entry_ref else None
            cur_host = cur_sess.host if cur_sess is not None else host
            cur_port = cur_sess.port if cur_sess is not None else port
            await self._save_entry(
                norm_did,
                host=cur_host,
                port=cur_port,
                local_key=new_key,
                version=new_ver,
            )
            return new_key, new_ver

        async def on_rediscover() -> tuple[str, int] | None:
            if self._stopped:
                return None
            now = _monotonic()
            last = self._last_rediscover_at.get(norm_did)
            if last is not None and now - last < _REDISCOVER_COOLDOWN_S:
                return None
            self._last_rediscover_at[norm_did] = now
            bcast_addrs = await self._broadcast_addrs()
            discovered = await async_udiscovery_discover(
                timeout=2.0,
                extra_hosts=self._extra_hosts,
                broadcast_addrs=bcast_addrs,
            )
            uinfo = discovered.get(norm_did)
            if uinfo is None or not uinfo.host:
                return None
            cur_sess = entry_ref[0].session if entry_ref else None
            cur_key = cur_sess.local_key if cur_sess is not None else local_key
            cur_ver = cur_sess.expected_version if cur_sess is not None else key_ver
            await self._save_entry(
                norm_did,
                host=uinfo.host,
                port=uinfo.port,
                local_key=cur_key,
                version=cur_ver,
            )
            return uinfo.host, uinfo.port

        session = HaierUssSession(
            host,
            original_id,
            local_key,
            decode_status=codec.decode_status,
            port=port,
            expected_version=key_ver,
            on_status=on_status,
            on_state=on_state,
            on_key_rotated=on_key_rotated,
            on_rediscover=on_rediscover,
        )
        entry = _LocalSessionEntry(device=device, codec=codec, session=session)
        entry_ref.append(entry)
        return entry

    def is_device_connected(self, device_id: str) -> bool:
        """Return whether a device currently has an active uSS v2 LAN session."""
        entry = self._sessions.get(normalize_device_id_str(device_id))
        return bool(entry is not None and entry.session.connected)

    def get_live_attributes(self, device_id: str) -> set[str]:
        """Return attribute names actively populated by a connected local session."""
        entry = self._sessions.get(normalize_device_id_str(device_id))
        if entry is None or not entry.session.connected:
            return set()
        return set(entry.session.attrs.keys())

    async def async_send_command_partial(
        self, device_id: str, attributes: dict[str, Any]
    ) -> dict[str, Any]:
        """Send supported attributes locally and return any remaining unsent attributes."""
        if not isinstance(attributes, dict) or not attributes:
            return {}
        entry = self._sessions.get(normalize_device_id_str(device_id))
        if entry is None or not entry.session.connected:
            return dict(attributes)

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

        for idx, (_attr_name, _value, frame) in enumerate(encoded):
            try:
                await entry.session.send_epp(frame)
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
        """Stop all active uSS v2 sessions."""
        self._stopped = True
        sessions = [entry.session for entry in self._sessions.values()]
        self._sessions.clear()
        for session in sessions:
            await session.stop()
