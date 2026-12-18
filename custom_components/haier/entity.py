import logging
from abc import ABC, abstractmethod
import weakref

from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.helpers.entity import DeviceInfo, Entity
from homeassistant.util import slugify

from . import DOMAIN
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .core.event import EVENT_DEVICE_DATA_CHANGED, EVENT_DEVICE_CONTROL, \
    EVENT_DEVICE_ONLINE_CHANGED, EVENT_GATEWAY_DISCONNECTED
from .core.event import listen_event, fire_event

_LOGGER = logging.getLogger(__name__)
_MISSING = object()
_DEVICE_INFO_CACHE: weakref.WeakKeyDictionary[HaierDevice, DeviceInfo] = weakref.WeakKeyDictionary()


def _get_device_info(device: HaierDevice) -> DeviceInfo:
    try:
        info = _DEVICE_INFO_CACHE.get(device)
    except TypeError:
        info = None
    if info is None:
        info = DeviceInfo(
            identifiers={(DOMAIN, device.id.lower())},
            name=device.name,
            manufacturer='海尔',
            model=device.product_name,
            serial_number=device.id,
        )
        try:
            _DEVICE_INFO_CACHE[device] = info
        except TypeError:
            pass
    return info


class HaierAbstractEntity(Entity, ABC):

    _device: HaierDevice

    _attribute: HaierAttribute

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        self._attr_unique_id = '{}.{}_{}'.format(DOMAIN, device.id, attribute.key).lower()
        self.entity_id = '{}.{}'.format(attribute.platform, slugify(self._attr_unique_id))
        self._attr_should_poll = False

        self._attr_device_info = _get_device_info(device)

        self._attr_name = attribute.display_name
        for key, value in attribute.options.items():
            setattr(self, '_attr_' + key, value)

        self._device = device
        self._device_id = device.id
        self._attribute = attribute
        self._is_customize = bool(attribute.ext.get('customize'))
        self._data_key = attribute.ext.get('data_key', attribute.key)
        self._is_button = attribute.platform == Platform.BUTTON
        self._parse_failed = False
        # 默认为不可用状态
        self._attr_available = False
        # 保存当前实体所需 attribute 的最新值
        self._attributes_data = {}

    def _send_command(self, attributes):
        """
        发送控制命令
        :param attributes:
        :return:
        """
        fire_event(self.hass, EVENT_DEVICE_CONTROL, {
            'deviceId': self._device_id,
            'attributes': attributes
        })

    @abstractmethod
    def _update_value(self):
        pass

    @callback
    def _is_local_connected(self) -> bool:
        domain_data = self.hass.data.get(DOMAIN)
        local_gw = domain_data.get('local_gateway') if domain_data is not None else None
        return bool(local_gw is not None and local_gw.is_device_connected(self._device_id))

    @callback
    def _handle_gateway_disconnected(self, _event) -> None:
        if not self._attr_available or self._is_local_connected():
            return
        self._attr_available = False
        self.async_write_ha_state()

    @callback
    def _handle_data_changed(self, event) -> None:
        if event.data['deviceId'] != self._device_id:
            return

        incoming = event.data['attributes']
        source = event.data.get('source')
        live_keys = None
        if source == 'cloud' and not event.data.get('local_filtered'):
            domain_data = self.hass.data.get(DOMAIN)
            local_gw = domain_data.get('local_gateway') if domain_data is not None else None
            if local_gw is not None and local_gw.is_device_connected(self._device_id):
                live_keys = local_gw.get_live_attributes(self._device_id)

        if self._is_button:
            if self._attr_available:
                return
            if source == 'local' and self._data_key not in incoming:
                return
            if live_keys and not any(k not in live_keys for k in incoming):
                return
            self._attr_available = True
            self.async_write_ha_state()
            return

        if not self._is_customize:
            key = self._data_key
            if key not in incoming or (live_keys and key in live_keys):
                return
            new_val = incoming[key]
            old_val = self._attributes_data.get(key, _MISSING)
            if (
                old_val is not _MISSING
                and type(old_val) is type(new_val)
                and old_val == new_val
                and (self._attr_available or self._parse_failed)
            ):
                return
            self._attributes_data[key] = new_val
            prev_available = self._attr_available
            self._attr_available = True
            self._parse_failed = False
            try:
                self._update_value()
            except KeyError as e:
                self._attr_available = prev_available
                _LOGGER.debug(
                    'entity [%s] attribute %s missing in this snapshot, keep previous value',
                    self._attr_unique_id, e
                )
                return
            if not self._attr_available:
                self._parse_failed = True
            self.async_write_ha_state()
            return

        changed = False
        for k, v in incoming.items():
            if live_keys and k in live_keys:
                continue
            old_v = self._attributes_data.get(k, _MISSING)
            if old_v is _MISSING or type(old_v) is not type(v) or old_v != v:
                self._attributes_data[k] = v
                changed = True
        if not changed and self._attr_available:
            return

        prev_available = self._attr_available
        self._attr_available = True
        try:
            self._update_value()
        except KeyError as e:
            # 云端下发的快照并不总是包含该设备的全部属性，缺少本实体所需的
            # 属性时保留上一次的值与可用状态，等待下一次包含该属性的推送。
            self._attr_available = prev_available
            _LOGGER.debug(
                'entity [%s] attribute %s missing in this snapshot, keep previous value',
                self._attr_unique_id, e
            )
            return
        self.async_write_ha_state()

    @callback
    def _handle_device_online(self, event) -> None:
        if event.data['deviceId'] != self._device_id:
            return

        # 配置为忽略设备在线/离线状态时，可用性完全由数据和网关连接驱动，
        # 不再随设备上线/离线变化，从而在设备离线时保留最后一次的状态
        domain_data = self.hass.data.get(DOMAIN)
        if domain_data is not None and domain_data.get('ignore_device_offline', False):
            return

        online = event.data['online']
        if not online and self._is_local_connected():
            return
        if self._attr_available == online:
            return

        self._attr_available = online
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            listen_event(self.hass, EVENT_GATEWAY_DISCONNECTED, self._handle_gateway_disconnected)
        )
        self.async_on_remove(
            listen_event(self.hass, EVENT_DEVICE_DATA_CHANGED, self._handle_data_changed)
        )
        self.async_on_remove(
            listen_event(self.hass, EVENT_DEVICE_ONLINE_CHANGED, self._handle_device_online)
        )
