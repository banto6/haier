import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from . import async_register_entity
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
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
