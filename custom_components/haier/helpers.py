def try_read_as_bool(value):
    if isinstance(value, bool):
        return value

    if isinstance(value, str):
        return value == 'true'

    raise ValueError('[{}]无法被转为bool'.format(value))

def equals_ignore_case(value, target):
    if isinstance(value, str) and isinstance(target, str):
        return value.lower() == target.lower()

    return value == target

def contains_any_ignore_case(value, targets: list):
    for target in targets:
        if equals_ignore_case(value, target):
            return True

    return False

def infer_command_value_type(attribute):
    """从物模型属性定义推断下发指令时应使用的值类型。

    海尔物模型逐机型定义值域：同一属性在不同机型上可能是布尔、
    字符串 "true"/"false"、整数或字符串数字。发错类型设备会报
    S00004（设备执行命令错误）。返回类型标记字符串，无法判断时
    返回 None（下发时原样透传）。
    """
    value_range = attribute.get('valueRange') or {}
    range_type = str(value_range.get('type') or '').upper()

    if range_type == 'LIST':
        data_list = value_range.get('dataList') or []
        values = [item.get('data') for item in data_list if isinstance(item, dict)]
        if not values:
            return None
        if all(isinstance(v, bool) for v in values):
            return 'bool'
        if all(isinstance(v, str) and v.lower() in ('true', 'false') for v in values):
            return 'bool_string'
        if all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            return 'int'
        if all(isinstance(v, str) and v.lstrip('-').isdigit() for v in values):
            return 'int_string'
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
            return 'float'
        return None

    if range_type == 'STEP':
        data_type = str((value_range.get('dataStep') or {}).get('dataType') or '')
        if equals_ignore_case(data_type, 'Integer'):
            return 'int'
        if equals_ignore_case(data_type, 'Double') or equals_ignore_case(data_type, 'Float'):
            return 'float'
        return None

    return None


def encode_command_value(value_type, value):
    """按 infer_command_value_type 推断的类型编码指令值。"""
    if value_type is None:
        return value
    if value_type == 'bool':
        return bool(value) if not isinstance(value, str) else value.lower() == 'true'
    if value_type == 'bool_string':
        if isinstance(value, str):
            return 'true' if value.lower() == 'true' else 'false'
        return 'true' if value else 'false'
    if value_type == 'int':
        return int(float(value))
    if value_type == 'int_string':
        return str(int(float(value)))
    if value_type == 'float':
        return float(value)
    return value
