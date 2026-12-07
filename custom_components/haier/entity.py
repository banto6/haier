import logging
from abc import ABC, abstractmethod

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


class HaierAbstractEntity(Entity, ABC):

    _device: HaierDevice

    _attribute: HaierAttribute

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        self._attr_unique_id = '{}.{}_{}'.format(DOMAIN, device.id, attribute.key).lower()
        self.entity_id = '{}.{}'.format(attribute.platform, slugify(self._attr_unique_id))
        self._attr_should_poll = False

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.id.lower())},
            name=device.name,
            manufacturer='海尔',
            model=device.product_name,
            serial_number=device.id,
        )

        self._attr_name = attribute.display_name
        for key, value in attribute.options.items():
            setattr(self, '_attr_' + key, value)

        self._device = device
        self._attribute = attribute
        # 默认为不可用状态
        self._attr_available = False
        # 保存当前设备下所有attribute的数据
        self._attributes_data = {}

    def _send_command(self, attributes):
        """
        发送控制命令
        :param attributes:
        :return:
        """
        fire_event(self.hass, EVENT_DEVICE_CONTROL, {
            'deviceId': self._device.id,
            'attributes': attributes
        })

    @abstractmethod
    def _update_value(self):
        pass

    async def async_added_to_hass(self) -> None:
        @callback
        def _is_local_connected() -> bool:
            local_gw = self.hass.data.get(DOMAIN, {}).get('local_gateway')
            return bool(local_gw is not None and local_gw.is_device_connected(self._device.id))

        # 监听网关状态
        @callback
        def gateway_disconnected_callback(event):
            if _is_local_connected():
                return
            self._attr_available = False
            self.async_write_ha_state()

        self.async_on_remove(listen_event(self.hass, EVENT_GATEWAY_DISCONNECTED, gateway_disconnected_callback))

        # 监听数据变化事件
        @callback
        def data_callback(event):
            if event.data['deviceId'] != self._device.id:
                return

            incoming = dict(event.data['attributes'])
            source = event.data.get('source')
            local_gw = self.hass.data.get(DOMAIN, {}).get('local_gateway')
            if (
                source == 'cloud'
                and local_gw is not None
                and local_gw.is_device_connected(self._device.id)
            ):
                live_keys = local_gw.get_live_attributes(self._device.id)
                incoming = {k: v for k, v in incoming.items() if k not in live_keys}
                if not incoming:
                    return

            self._attributes_data.update(incoming)
            if source == 'local' and not self._attribute.ext.get('customize'):
                data_key = self._attribute.ext.get('data_key', self._attribute.key)
                if data_key not in incoming:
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

        self.async_on_remove(listen_event(self.hass, EVENT_DEVICE_DATA_CHANGED, data_callback))

        # 监听设备在线状态
        @callback
        def device_online_callback(event):
            if event.data['deviceId'] != self._device.id:
                return

            # 配置为忽略设备在线/离线状态时，可用性完全由数据和网关连接驱动，
            # 不再随设备上线/离线变化，从而在设备离线时保留最后一次的状态
            if self.hass.data.get(DOMAIN, {}).get('ignore_device_offline', False):
                return

            if not event.data['online'] and _is_local_connected():
                return

            self._attr_available = event.data['online']
            self.async_write_ha_state()

        self.async_on_remove(listen_event(self.hass, EVENT_DEVICE_ONLINE_CHANGED, device_online_callback))
