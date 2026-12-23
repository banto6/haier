import logging
from abc import abstractmethod, ABC
from typing import List

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.const import Platform, UnitOfTemperature, PERCENTAGE, UnitOfVolume, UnitOfEnergy, UnitOfTime

from custom_components.haier.helpers import equals_ignore_case, contains_any_ignore_case, infer_command_value_type

_LOGGER = logging.getLogger(__name__)

class HaierAttribute:

    def __init__(self, key: str, display_name: str, platform: Platform, options: dict = {}, ext: dict = {}):
        self._key = key
        self._display_name = display_name
        self._platform = platform
        self._options = options
        self._ext = ext

    @property
    def key(self) -> str:
        return self._key

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def platform(self) -> Platform:
        return self._platform

    @property
    def options(self) -> dict:
        return self._options

    @property
    def ext(self) -> dict:
        return self._ext


class HaierAttributeParser(ABC):

    @abstractmethod
    def parse_attribute(self, attribute: dict) -> HaierAttribute:
        pass

    @abstractmethod
    def parse_global(self, attributes: List[dict]):
        pass

class V1SpecAttributeParser(HaierAttributeParser, ABC):

    def parse_attribute(self, attribute: dict) -> HaierAttribute:
        # 没有value的attribute后续无法正常使用，所以需要过滤掉
        if 'value' not in attribute:
            return None

        if not attribute['writable'] and attribute['readable']:
            return self._parse_as_sensor(attribute)

        if attribute['writable'] and equals_ignore_case(attribute['valueRange']['type'], 'STEP') and contains_any_ignore_case(attribute['valueRange']['dataStep']['dataType'], ['Integer', 'Double']):
            return self._parse_as_number(attribute)

        # One-way boolean commands (for example the refrigerator's forced
        # sterilization actions) are represented by a one-item LIST.  They are
        # not selects: the returned false value means "not currently firing"
        # and is not one of the selectable options.  Expose them as buttons so
        # HA never presents an invalid current option or a misleading toggle.
        if attribute['writable'] and V1SpecAttributeParser._is_one_way_boolean_command(attribute):
            return self._parse_as_button(attribute)

        # 一定要在select之前，不然会被select覆盖
        if attribute['writable'] and V1SpecAttributeParser._is_binary_attribute(attribute):
            return self._parse_as_switch(attribute)

        if attribute['writable'] and equals_ignore_case(attribute['valueRange']['type'], 'LIST'):
            return self._parse_as_select(attribute)

        return None

    def parse_global(self, attributes: List[dict]):
        all_attribute_keys = [attribute['name'] for attribute in attributes]

        # 空调特征字段
        climate_feature_fields = [
            ['targetTemperature', 'operationMode', 'windSpeed'],
            # https://github.com/banto6/haier/issues/53 有空调分左右风区
            ['targetTemperature', 'operationMode', 'windSpeedL', 'windSpeedR']
        ]
        is_climate = False
        for feature_fields in climate_feature_fields:
            if len(list(set(feature_fields) - set(all_attribute_keys))) == 0:
                yield self._parse_as_climate(attributes, feature_fields)
                is_climate = True
                break

        # 燃气热水器
        if 'outWaterTemp' in all_attribute_keys and 'targetTemp' in all_attribute_keys and 'totalUseGasL' in all_attribute_keys:
            yield self._parse_as_gas_water_heater(attributes)
        # 储水式电热水器
        # 这类设备的 targetTemperature 是只读属性，实际通过可写的“洗浴温度”组命令
        # scourTargetTemp 控温，heatingMode 提供半胆/整胆加热模式。
        # 空调也带 targetTemperature，需要用 is_climate 排除。
        elif not is_climate \
                and 'targetTemperature' in all_attribute_keys \
                and 'currentTemperature' in all_attribute_keys \
                and 'heatingMode' in all_attribute_keys \
                and self._find_temperature_setter(attributes) is not None:
            yield self._parse_as_electric_water_heater(attributes)

        # 窗帘
        if 'openDegree' in all_attribute_keys:
            yield self._parse_as_cover(attributes)

        # 洗碗机/洗衣机：对只读LIST类型的洗涤模式属性，保留原Sensor作为状态读取，
        # 同时额外生成Select实体用于在HA中切换模式
        # 干衣机：drycycle(干燥程序)固件实际接受写入（含一键智烘），据此生成Select支持远程选程序
        _control_attrs = {'washprog', 'partitionwashstatus', 'runningmode', 'drycycle'}
        for attr in attributes:
            if attr['name'].lower() in _control_attrs \
                    and equals_ignore_case(attr['valueRange']['type'], 'LIST'):
                yield self._parse_as_select(attr, entity_key=attr['name'] + '_sel')


    @staticmethod
    def _parse_as_sensor(attribute):
        if V1SpecAttributeParser._is_binary_attribute(attribute):
            return HaierAttribute(attribute['name'], attribute['desc'], Platform.BINARY_SENSOR)

        options = {}
        ext = {}
        if equals_ignore_case(attribute['valueRange']['type'], 'LIST'):
            value_comparison_table = {}
            for item in attribute['valueRange']['dataList']:
                value_comparison_table[str(item['data'])] = item['desc']

            options['device_class'] = SensorDeviceClass.ENUM
            options['options'] = list(value_comparison_table.values())
            ext['value_comparison_table'] = value_comparison_table

        if equals_ignore_case(attribute['valueRange']['type'], 'STEP'):
            state_class, device_class, unit = V1SpecAttributeParser._guess_state_class_device_class_and_unit(attribute)
            if device_class:
                options['device_class'] = device_class

            if state_class:
                options['state_class'] = state_class

            if unit:
                options['native_unit_of_measurement'] = unit

        return HaierAttribute(attribute['name'], attribute['desc'], Platform.SENSOR, options, ext)

    @staticmethod
    def _parse_as_number(attribute):
        step = attribute['valueRange']['dataStep']
        options = {
            'native_min_value': float(step['minValue']),
            'native_max_value': float(step['maxValue']),
            'native_step': step['step']
        }

        _, _, unit = V1SpecAttributeParser._guess_state_class_device_class_and_unit(attribute)
        if unit:
            options['native_unit_of_measurement'] = unit

        return HaierAttribute(
            attribute['name'], attribute['desc'], Platform.NUMBER, options,
            ext={'data_type': step['dataType']},
        )

    @staticmethod
    def _parse_as_select(attribute, *, entity_key=None):
        data_key = attribute['name']
        data_list = attribute['valueRange']['dataList']
        ext = {
            'data_key': data_key,
            'option_by_value': {str(item['data']): item['desc'] for item in data_list},
            'value_by_option': {str(item['desc']): item['data'] for item in data_list},
        }
        options = {'options': [item['desc'] for item in data_list]}
        return HaierAttribute(entity_key or data_key, attribute['desc'], Platform.SELECT, options, ext)

    @staticmethod
    def _parse_as_switch(attribute):
        options = {
            'device_class': SwitchDeviceClass.SWITCH
        }

        # 记录物模型值类型，下发时按类型编码（字符串"true"机型发布尔报 S00004）
        ext = {'command_value_type': infer_command_value_type(attribute)}
        return HaierAttribute(attribute['name'], attribute['desc'], Platform.SWITCH, options, ext)

    @staticmethod
    def _parse_as_button(attribute):
        item = attribute['valueRange']['dataList'][0]
        return HaierAttribute(
            attribute['name'],
            attribute['desc'],
            Platform.BUTTON,
            ext={'command_value': item['data']}
        )

    @staticmethod
    def _is_one_way_boolean_command(attribute):
        value_range = attribute.get('valueRange', {})
        data_list = value_range.get('dataList', [])
        return (
            equals_ignore_case(value_range.get('type'), 'LIST')
            and len(data_list) == 1
            and str(data_list[0].get('data')).lower() in ('true', 'false')
        )

    @staticmethod
    def _parse_as_climate(attributes: List[dict], feature_fields: List[str]):
        for attr in attributes:
            if attr['name'] == 'targetTemperature':
                target_temperature_attr = attr
                break
        else:
            raise RuntimeError('targetTemperature attr not found')

        options = {
            'min_temp': float(target_temperature_attr['valueRange']['dataStep']['minValue']),
            'max_temp': float(target_temperature_attr['valueRange']['dataStep']['maxValue']),
            'target_temperature_step': float(target_temperature_attr['valueRange']['dataStep']['step'])
        }

        # 记录各可写属性在物模型中的值类型，下发指令时按类型编码。
        # 同一属性在不同机型上可能是布尔/字符串"true"/整数/字符串数字，
        # 发错类型设备报 S00004（如 KFR-35G 的 onOffStatus 为字符串）。
        command_value_types = {}
        for attr in attributes:
            if attr.get('writable'):
                value_type = infer_command_value_type(attr)
                if value_type is not None:
                    command_value_types[attr['name']] = value_type

        ext = {
            'customize': True,
            # 是否存在多个风口
            'exist_multiple_vents': 'windSpeedL' in feature_fields,
            'command_value_types': command_value_types
        }

        return HaierAttribute('climate', 'Climate', Platform.CLIMATE, options, ext)

    @staticmethod
    def _parse_as_gas_water_heater(attributes: List[dict]):
        for attr in attributes:
            if attr['name'] == 'targetTemp':
                target_temperature_attr = attr
                break
        else:
            raise RuntimeError('targetTemp attr not found')

        data_step = target_temperature_attr['valueRange']['dataStep']
        options = {
            'min_temp': float(data_step['minValue']),
            'max_temp': float(data_step['maxValue']),
            'target_temperature_step': float(data_step['step'])
        }

        ext = {
            'customize': True,
        }

        return HaierAttribute('gas_water_heater', 'GasWaterHeater', Platform.WATER_HEATER, options, ext)

    @staticmethod
    def _find_temperature_setter(attributes: List[dict]):
        """查找真正可写的温度控制属性。

        燃气热水器为 targetTemp；储水式电热水器的 targetTemperature 只读
        （其可写标记还可能随设备状态变化），控温实际使用可写组命令
        scourTargetTemp（物模型描述为“洗浴温度”），因此优先选择它。
        """
        candidates = ('scourTargetTemp', 'targetTemperature', 'targetTemp')
        for name in candidates:
            for attr in attributes:
                if attr['name'] == name \
                        and attr.get('writable') \
                        and equals_ignore_case(attr['valueRange']['type'], 'STEP'):
                    return attr

        return None

    @staticmethod
    def _parse_as_electric_water_heater(attributes: List[dict]):
        setter = V1SpecAttributeParser._find_temperature_setter(attributes)
        if setter is None:
            raise RuntimeError('writable temperature attribute not found')

        data_step = setter['valueRange']['dataStep']
        options = {
            'min_temp': float(data_step['minValue']),
            'max_temp': float(data_step['maxValue']),
            'target_temperature_step': float(data_step.get('step', 1))
        }

        heating_mode_value_by_option = {}
        for attr in attributes:
            if attr['name'] == 'heatingMode':
                for item in attr['valueRange']['dataList']:
                    # 0 为“未设置”，不作为可选的加热模式
                    if str(item['data']) != '0':
                        heating_mode_value_by_option[item['desc']] = str(item['data'])
                break

        heating_mode_option_by_value = {
            value: option for option, value in heating_mode_value_by_option.items()
        }
        # 设备上报“未设置”时使用的兜底模式，优先整胆加热
        default_operation = '整胆加热' if '整胆加热' in heating_mode_value_by_option \
            else next(iter(heating_mode_value_by_option), None)

        ext = {
            'customize': True,
            'water_heater_type': 'electric',
            'set_temperature_key': setter['name'],
            'target_temperature_key': 'targetTemperature',
            'current_temperature_key': 'currentTemperature',
            'on_off_key': 'onOffStatus',
            'heating_mode_key': 'heatingMode',
            'heating_mode_value_by_option': heating_mode_value_by_option,
            'heating_mode_option_by_value': heating_mode_option_by_value,
            'default_operation': default_operation
        }

        return HaierAttribute('water_heater', 'ElectricWaterHeater', Platform.WATER_HEATER, options, ext)

    @staticmethod
    def _parse_as_cover(attributes: List[dict]):
        for attr in attributes:
            if attr["name"] == "openDegree":
                step = attr['valueRange']['dataStep']
        options = {
            'native_min_value': float(step['minValue']),
            'native_max_value': float(step['maxValue']),
            'native_step': step['step']
        }
        ext = {
            'customize': True,
        }
        return HaierAttribute('cover', 'Cover', Platform.COVER, options,ext)

    @staticmethod
    def _is_binary_attribute(attribute):
        valueRange = attribute['valueRange']

        return (equals_ignore_case(valueRange['type'], 'LIST')
                and len(valueRange['dataList']) == 2
                and contains_any_ignore_case(valueRange['dataList'][0]['data'], ['true', 'false'])
                and contains_any_ignore_case(valueRange['dataList'][1]['data'], ['true', 'false']))

    @staticmethod
    def _guess_state_class_device_class_and_unit(attribute) -> (str, str, str):
        """
        猜测 state class, device class和unit
        :return:
        """

        state_class = None

        if '累计' in attribute['desc']:
            state_class = SensorStateClass.TOTAL
        
        if '本次' in attribute['desc']:
            state_class = SensorStateClass.TOTAL_INCREASING

        if '温度' in attribute['desc']:
            return state_class, SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS

        if '湿度' in attribute['desc']:
            return state_class, SensorDeviceClass.HUMIDITY, PERCENTAGE

        if '用水量' in attribute['desc']:
            return state_class, SensorDeviceClass.WATER, UnitOfVolume.LITERS

        if '用气量' in attribute['desc']:
            return state_class, SensorDeviceClass.GAS, UnitOfVolume.LITERS

        if '用电量' in attribute['desc']:
            return state_class, SensorDeviceClass.ENERGY, UnitOfEnergy.KILO_WATT_HOUR

        if '时间' in attribute['desc'] or '时长' in attribute['desc']:
            return state_class, SensorDeviceClass.DURATION, UnitOfTime.MINUTES

        return state_class, None, None
