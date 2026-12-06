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

from ..const import DOMAIN
from .device import HaierDevice
from .event import EVENT_DEVICE_DATA_CHANGED, EVENT_DEVICE_ONLINE_CHANGED, fire_event
from .local_codec import LocalDeviceCodec, find_local_codec
from .local_uss import (
    USS_PORT,
    HaierLocalProtocolError,
    HaierUssSession,
    async_udiscovery_discover,
    fetch_china_local_key,
    normalize_device_id_str,
)

_LOGGER = logging.getLogger(__name__)

_KEY_STORE_KEY = "haier/local_keys.json"
_KEY_ROTATION_COOLDOWN_S = 60.0


@dataclass(slots=True)
class _LocalSessionEntry:
    device: HaierDevice
    codec: LocalDeviceCodec
    session: HaierUssSession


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
        self._store = Store(hass, 1, _KEY_STORE_KEY)
        self._store_lock = asyncio.Lock()
        self._key_cache: dict[str, dict[str, Any]] = {}
        self._sessions: dict[str, _LocalSessionEntry] = {}
        self._last_rotation_at: dict[str, float] = {}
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
            return self._key_cache

    async def _save_entry(
        self,
        norm_did: str,
        *,
        host: str,
        port: int,
        local_key: str,
        version: int | None,
    ) -> None:
        async with self._store_lock:
            self._key_cache[norm_did] = {
                "host": host,
                "port": int(port),
                "local_key": local_key,
                "version": version,
            }
            try:
                await self._store.async_save(self._key_cache)
            except Exception as err:
                _LOGGER.warning("Failed to save Haier local key cache: %s", err)

    async def async_start(self, target_devices: list[HaierDevice]) -> None:
        """Discover supported local devices, ensure localKeys, and start uSS sessions."""
        self._stopped = False
        supported: list[tuple[HaierDevice, LocalDeviceCodec]] = []
        for device in target_devices:
            codec = find_local_codec(device.product_name, device.product_code, device.type)
            if codec is not None:
                supported.append((device, codec))

        if not supported:
            _LOGGER.debug("No Haier devices match a local uSS codec; staying on cloud gateway")
            return

        cache = await self._load_cache()
        discovered = await async_udiscovery_discover(timeout=2.5, extra_hosts=self._extra_hosts)
        if self._stopped:
            return

        for device, codec in supported:
            if self._stopped:
                break
            norm_did = normalize_device_id_str(device.id)
            cached = cache.get(norm_did, {})
            uinfo = discovered.get(norm_did)

            host = (uinfo.host if uinfo and uinfo.host else str(cached.get("host") or "")).strip()
            port = int(uinfo.port if uinfo and uinfo.port else (cached.get("port") or USS_PORT))
            if not host:
                _LOGGER.debug(
                    "Haier device %s (%s) not found via UDISCOVERY; keeping cloud-only",
                    device.id,
                    device.product_name,
                )
                continue

            local_key = str(cached.get("local_key") or "").strip()
            raw_ver = cached.get("version")
            key_ver = int(raw_ver) if raw_ver is not None else None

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

            session = self._build_session(
                device=device,
                codec=codec,
                norm_did=norm_did,
                host=host,
                port=port,
                local_key=local_key,
                key_ver=key_ver,
            )
            self._sessions[norm_did] = _LocalSessionEntry(
                device=device,
                codec=codec,
                session=session,
            )
            session.start()
            _LOGGER.info(
                "Started Haier uSS v2 local session for %s (%s) at %s:%s",
                device.id,
                codec.name,
                host,
                port,
            )

    def _build_session(
        self,
        *,
        device: HaierDevice,
        codec: LocalDeviceCodec,
        norm_did: str,
        host: str,
        port: int,
        local_key: str,
        key_ver: int | None,
    ) -> HaierUssSession:
        original_id = device.id

        def on_status(attrs: dict[str, Any], _ft: int) -> None:
            fire_event(
                self._hass,
                EVENT_DEVICE_DATA_CHANGED,
                {
                    "deviceId": original_id,
                    "attributes": attrs,
                },
            )

        def on_state(up: bool, _err: Exception | None) -> None:
            if up:
                fire_event(
                    self._hass,
                    EVENT_DEVICE_ONLINE_CHANGED,
                    {
                        "deviceId": original_id,
                        "online": True,
                    },
                )
                return
            cloud_up = bool(self._hass.data.get(DOMAIN, {}).get("gateway_connected"))
            if not cloud_up:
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
            now = time.monotonic()
            last = self._last_rotation_at.get(norm_did, 0.0)
            if now - last < _KEY_ROTATION_COOLDOWN_S:
                return None
            self._last_rotation_at[norm_did] = now
            token = self._token_provider()
            new_key, new_ver = await fetch_china_local_key(token, original_id)
            await self._save_entry(
                norm_did,
                host=host,
                port=port,
                local_key=new_key,
                version=new_ver,
            )
            return new_key, new_ver

        return HaierUssSession(
            host,
            original_id,
            local_key,
            decode_status=codec.decode_status,
            port=port,
            expected_version=key_ver,
            on_status=on_status,
            on_state=on_state,
            on_key_rotated=on_key_rotated,
        )

    def is_device_connected(self, device_id: str) -> bool:
        """Return whether a device currently has an active uSS v2 LAN session."""
        entry = self._sessions.get(normalize_device_id_str(device_id))
        return bool(entry is not None and entry.session.connected)

    async def async_try_send_command(self, device_id: str, attributes: dict[str, Any]) -> bool:
        """Attempt to send *attributes* over LAN uSS v2; return ``False`` to fall back to cloud."""
        if not isinstance(attributes, dict) or not attributes:
            return False
        entry = self._sessions.get(normalize_device_id_str(device_id))
        if entry is None or not entry.session.connected:
            return False

        frames: list[bytes] = []
        for attr_name, value in attributes.items():
            try:
                frame = entry.codec.encode_command(attr_name, value)
            except (ValueError, HaierLocalProtocolError) as err:
                _LOGGER.debug(
                    "Local codec %s rejected %s=%r for %s (%s); falling back to cloud",
                    entry.codec.name,
                    attr_name,
                    value,
                    device_id,
                    err,
                )
                return False
            if frame is None:
                return False
            frames.append(frame)

        for frame in frames:
            try:
                await entry.session.send_epp(frame)
            except (TimeoutError, HaierLocalProtocolError, OSError) as err:
                _LOGGER.warning(
                    "Local uSS command failed for %s (%s); falling back to cloud",
                    device_id,
                    err,
                )
                return False

        return True

    async def async_stop(self) -> None:
        """Stop all active uSS v2 sessions."""
        self._stopped = True
        sessions = [entry.session for entry in self._sessions.values()]
        self._sessions.clear()
        for session in sessions:
            await session.stop()
