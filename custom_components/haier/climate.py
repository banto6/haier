import logging

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode, FAN_HIGH, \
    FAN_MEDIUM, FAN_LOW, SWING_OFF, SWING_VERTICAL, SWING_HORIZONTAL, SWING_BOTH, FAN_OFF, FAN_AUTO
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, Platform
from homeassistant.core import HomeAssistant

from . import async_register_entity
from .core.attribute import HaierAttribute
from .core.device import HaierDevice
from .entity import HaierAbstractEntity
from .helpers import try_read_as_bool, encode_command_value

_LOGGER = logging.getLogger(__name__)

NATIVE_TEMPERATURE = hasattr(ClimateEntity, "native_current_temperature")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    await async_register_entity(
        hass,
        entry,
        async_add_entities,
        Platform.CLIMATE,
        lambda device, attribute: HaierClimate(device, attribute)
    )


class HaierClimate(HaierAbstractEntity, ClimateEntity):

    def __init__(self, device: HaierDevice, attribute: HaierAttribute):
        super().__init__(device, attribute)
        if NATIVE_TEMPERATURE:
            self._attr_native_temperature_unit = UnitOfTemperature.CELSIUS
        else:
            self._attr_temperature_unit = UnitOfTemperature.CELSIUS
        self._attr_hvac_modes = [
            HVACMode.OFF,
            HVACMode.AUTO,
            HVACMode.COOL,
            HVACMode.HEAT,
            HVACMode.DRY,
            HVACMode.FAN_ONLY
        ]

        self._attr_fan_modes = [
            FAN_AUTO,
            FAN_LOW,
            FAN_MEDIUM,
            FAN_HIGH
        ]

        self._attr_swing_modes = [
            SWING_OFF,
            SWING_VERTICAL,
            SWING_HORIZONTAL,
            SWING_BOTH
        ]

        self._attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE \
                                        | ClimateEntityFeature.FAN_MODE \
                                        | ClimateEntityFeature.SWING_MODE \
                                        | ClimateEntityFeature.TURN_OFF \
                                        | ClimateEntityFeature.TURN_ON

    def _update_value(self):
        if 'indoorTemperature' in self._attributes_data:
            if NATIVE_TEMPERATURE:
                self._attr_native_current_temperature = float(self._attributes_data['indoorTemperature'])
            else:
                self._attr_current_temperature = float(self._attributes_data['indoorTemperature'])

        if 'indoorHumidity' in self._attributes_data and float(self._attributes_data['indoorHumidity']) != 0:
            self._attr_current_humidity = float(self._attributes_data['indoorHumidity'])

        if NATIVE_TEMPERATURE:
            self._attr_native_target_temperature = float(self._attributes_data['targetTemperature'])
        else:
            self._attr_target_temperature = float(self._attributes_data['targetTemperature'])

        if not try_read_as_bool(self._attributes_data['onOffStatus']):
            # 关机状态
            self._attr_hvac_mode = HVACMode.OFF
            self._attr_fan_mode = FAN_OFF
            self._attr_swing_mode = SWING_OFF
        else:
            # 开机状态
            self._attr_hvac_mode = {
                0: HVACMode.AUTO,
                1: HVACMode.COOL,
                2: HVACMode.DRY,
                4: HVACMode.HEAT,
                6: HVACMode.FAN_ONLY
            }.get(int(self._attributes_data['operationMode']))

            self._attr_fan_mode = {
                1: FAN_HIGH,
                2: FAN_MEDIUM,
                3: FAN_LOW,
                5: FAN_AUTO
            }.get(int(self._get_wind_speed()))

            wind_direction_vertical = int(self._get_wind_direction_vertical())
            wind_direction_horizontal = int(self._get_wind_direction_horizontal())
            if wind_direction_horizontal == 0 and wind_direction_vertical == 0:
                self._attr_swing_mode = SWING_OFF
            else:
                if wind_direction_horizontal != 0 and wind_direction_vertical != 0:
                    self._attr_swing_mode = SWING_BOTH
                else:
                    if wind_direction_horizontal != 0:
                        self._attr_swing_mode = SWING_HORIZONTAL

                    if wind_direction_vertical != 0:
                        self._attr_swing_mode = SWING_VERTICAL

    def _encode(self, attributes: dict) -> dict:
        # 按物模型值类型编码指令值（布尔/字符串"true"/整数/字符串数字），
        # 类型不符设备会报 S00004。无类型记录时原样透传，兼容旧行为。
        value_types = self._attribute.ext.get('command_value_types') or {}
        return {
            name: encode_command_value(value_types.get(name), value)
            for name, value in attributes.items()
        }

    def _send_encoded(self, attributes: dict) -> None:
        self._send_command(self._encode(attributes))

    def turn_on(self) -> None:
        self.set_hvac_mode(HVACMode.AUTO)

    def turn_off(self) -> None:
        self.set_hvac_mode(HVACMode.OFF)

    def set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        # 关机
        if hvac_mode == HVACMode.OFF:
            self._send_encoded({
                'onOffStatus': False
            })
            return

        command = {
            'operationMode': {
                HVACMode.AUTO: 0,
                HVACMode.COOL: 1,
                HVACMode.DRY: 2,
                HVACMode.HEAT: 4,
                HVACMode.FAN_ONLY: 6
            }[hvac_mode]
        }

        # 关机状态下开机与模式合并为一条指令下发：分两条发时第二条
        # 可能在设备开机完成前到达，报 A00007（onOffStatus=false
        # 属性不可写）。
        if not try_read_as_bool(self._attributes_data['onOffStatus']):
            command['onOffStatus'] = True

        self._send_encoded(command)

    def set_fan_mode(self, fan_mode: str) -> None:
        value = {
            FAN_HIGH: 1,
            FAN_MEDIUM: 2,
            FAN_LOW: 3,
            FAN_AUTO: 5
        }[fan_mode]

        if self._attribute.ext['exist_multiple_vents']:
            self._send_encoded({
                'windSpeedL': value,
                'windSpeedR': value
            })
        else:
            self._send_encoded({
                'windSpeed': value
            })

    def set_swing_mode(self, swing_mode: str) -> None:
        v_h_values = [0, 0]
        if swing_mode == SWING_OFF:
            v_h_values = [0, 0]

        if swing_mode == SWING_HORIZONTAL:
            v_h_values = [0, 7]

        if swing_mode == SWING_VERTICAL:
            v_h_values = [8, 0]

        if swing_mode == SWING_BOTH:
            v_h_values = [8, 7]

        if self._attribute.ext['exist_multiple_vents']:
            self._send_encoded({
                'windDirectionVerticalL': v_h_values[0],
                'windDirectionVerticalR': v_h_values[0],
                'windDirectionHorizontalL': v_h_values[1],
                'windDirectionHorizontalR': v_h_values[1]
            })
        else:
            self._send_encoded({
                'windDirectionVertical': v_h_values[0],
                'windDirectionHorizontal': v_h_values[1]
            })

    def set_temperature(self, **kwargs) -> None:
        self._send_encoded({
            'targetTemperature': kwargs['temperature']
        })

    def _get_wind_speed(self) -> str:
        if self._attribute.ext['exist_multiple_vents']:
            return self._attributes_data['windSpeedL']

        return self._attributes_data['windSpeed']

    def _get_wind_direction_vertical(self) -> str:
        if self._attribute.ext['exist_multiple_vents']:
            return self._attributes_data.get('windDirectionVerticalL', '0')
        return self._attributes_data.get('windDirectionVertical', '0')

    def _get_wind_direction_horizontal(self) -> str:
        if self._attribute.ext['exist_multiple_vents']:
            return self._attributes_data.get('windDirectionHorizontalL', '0')
        return self._attributes_data.get('windDirectionHorizontal', '0')
