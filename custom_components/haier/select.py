import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import async_register_entity
from .const import DOMAIN
from .core.attribute import HaierAttribute
from .core.config import DeviceFilterConfig, EntityFilterConfig, LocalControlConfig
from .core.device import HaierDevice
from .core.local.codec import Casarte645LocalCodec
from .entity import HaierAbstractEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    await async_register_entity(
        hass,
        entry,
        async_add_entities,
        Platform.SELECT,
        lambda device, attribute: HaierSelect(device, attribute)
    )

    # The cloud model exposes these two levels as read-only LIST sensors.
    # Keep their original entities and add separate LAN-only controls.
    if LocalControlConfig(hass, entry).enabled:
        entities = []
        for device in hass.data[DOMAIN]['devices']:
            if DeviceFilterConfig.is_skip(hass, entry, device.id):
                continue
            for attr in _local_temperature_attributes(device):
                if not EntityFilterConfig.is_skip(hass, entry, device.id, attr.ext['data_key']):
                    entities.append(CasarteTemperatureSelect(device, attr))
        if entities:
            async_add_entities(entities)


def _local_temperature_attributes(device: HaierDevice):
    if not Casarte645LocalCodec().matches(device.product_name):
        return
    for attr in device.attributes:
        if attr.platform != Platform.SENSOR or attr.key not in (
            'refrigeratorTargetTempLevel', 'freezerTargetTempLevel'
        ):
            continue
        table = attr.ext.get('value_comparison_table')
        if not table or len(set(table.values())) != len(table):
            continue
        yield HaierAttribute(
            attr.key + '_local', attr.display_name + ' (LAN)', Platform.SELECT,
            options={'options': list(table.values())},
            ext={'data_key': attr.key, 'option_by_value': table,
                 'value_by_option': {v: k for k, v in table.items()}},
        )


class HaierSelect(HaierAbstractEntity, SelectEntity):

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)

        if 'option_by_value' not in attribute.ext or 'value_by_option' not in attribute.ext:
            raise ValueError('option_by_value and value_by_option must exist')

    def _update_value(self):
        data_key = self._attribute.ext.get('data_key', self._attribute.key)
        self._attr_current_option = self._lookup(
            self._attribute.ext['option_by_value'], self._attributes_data[data_key]
        )

    def select_option(self, option: str) -> None:
        data_key = self._attribute.ext.get('data_key', self._attribute.key)
        self._send_command({
            data_key: self._lookup(self._attribute.ext['value_by_option'], option)
        })

    def _lookup(self, mapping, value):
        try:
            return mapping[str(value)]
        except KeyError:
            _LOGGER.warning('Device [{}] attribute [{}] value [{}] not recognizable'.format(
                self._device.id, self._attribute.key, value
            ))
            return value


class CasarteTemperatureSelect(HaierAbstractEntity, SelectEntity):
    """Only issue LAN writes for levels marked read-only by the cloud model."""

    def _update_value(self):
        self._attr_current_option = self._attribute.ext['option_by_value'].get(
            str(self._attributes_data[self._data_key])
        )

    @property
    def available(self) -> bool:
        return super().available and self._is_local_connected()

    async def async_select_option(self, option: str) -> None:
        gateway = self.hass.data[DOMAIN].get('local_gateway')
        value = self._attribute.ext['value_by_option'].get(option)
        if gateway is None or not self.available or value is None:
            raise HomeAssistantError("Local fridge temperature control unavailable")
        if not await gateway.async_try_send_command(self._device_id, {self._data_key: value}):
            raise HomeAssistantError(
                "Temperature change not confirmed. Check the LAN connection and disable smart storage first."
            )
