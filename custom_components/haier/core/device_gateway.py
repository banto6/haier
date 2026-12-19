import asyncio
import base64
import json
import logging
import random
import zlib
from datetime import timedelta
from typing import List

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval

from ..const import DOMAIN
from .client import HaierClient
from .device import HaierDevice
from .event import EVENT_DEVICE_DATA_CHANGED, EVENT_GATEWAY_DISCONNECTED, \
    EVENT_DEVICE_ONLINE_CHANGED
from .event import fire_event

_LOGGER = logging.getLogger(__name__)

FORCE_REFRESH_PRODUCT_NAMES = [
    'JSQ30-16R3BWU1'
]


def random_str(length: int = 32) -> str:
    if length == 32:
        return f'{random.getrandbits(128):032x}'
    return ''.join(random.choice('abcdef1234567890') for _ in range(length))


class HaierDeviceGateway:

    def __init__(self, hass: HomeAssistant, client: HaierClient, token: str, client_id: str):
        self._hass = hass
        self._client = client
        self._token = token
        self._client_id = client_id or random_str(32)
        self._session = async_get_clientsession(hass)
        self._ws = None
        self._ag_client_id = self._client_id
        self._last_cloud_attrs: dict[str, dict] = {}

    def invalidate_device_cache(self, device_id: str | None = None) -> None:
        cache = getattr(self, '_last_cloud_attrs', None)
        if cache is None:
            return
        if device_id is None:
            cache.clear()
        else:
            cache.pop(device_id, None)

    def _diff_cloud_attributes(self, device_id: str, attributes: dict, *, reset: bool = False) -> dict | None:
        cache = getattr(self, '_last_cloud_attrs', None)
        if cache is None:
            cache = {}
            self._last_cloud_attrs = cache
        prev = None if reset else cache.get(device_id)
        if not prev:
            cache[device_id] = dict(attributes)
            return attributes
        delta = {
            k: v
            for k, v in attributes.items()
            if k not in prev or type(prev[k]) is not type(v) or prev[k] != v
        }
        if not delta:
            return None
        prev.update(delta)
        return delta

    async def connect(self, target_devices: List[HaierDevice]):
        """
        循环监听设备状态
        :param target_devices:  需要监听数据变化的设备
        :return:
        """
        while True:
            try:
                await self._connect(target_devices)
            except asyncio.CancelledError:
                _LOGGER.debug("device gateway stopped")
                return
            except:
                _LOGGER.exception("device gateway disconnected. Waiting to retry.")
                await asyncio.sleep(30)

    async def _connect(self, target_devices: List[HaierDevice]):
        server = await self._client.get_device_gateway()
        _LOGGER.debug('device gateway: {}'.format(server))

        # 每次连接使用随机标识：固定标识在网关侧可能残留失效会话，导致控制被拒(errNo 1)且收不到推送
        agClientId = random_str(32)
        cancels = []
        was_connected = False
        try:
            params = {'token': self._token, 'agClientId': agClientId}
            async with self._session.ws_connect(f'{server}/userag', params=params) as ws:
                _LOGGER.debug('device gateway connected')
                was_connected = True
                self._ws = ws
                # 控制指令必须使用与当前连接一致的 agClientId，否则网关会断开连接（#315）
                self._ag_client_id = agClientId
                self._set_connected(True)

                # 订阅设备状态
                await ws.send_str(json.dumps({
                    'agClientId': agClientId,
                    'topic': 'BoundDevs',
                    'content': {
                        'devs': [device.id for device in target_devices]
                    }
                }))

                # 定期发送心跳包
                cancels.append(await self._start_heartbeat_sender(ws, agClientId))

                # 对于部分设备需要定时发送刷新命令以保持数据更新
                force_refresh_devices = [d for d in target_devices if d.product_name in FORCE_REFRESH_PRODUCT_NAMES]
                if force_refresh_devices:
                    cancels.append(
                        await self._start_force_refresh_property_tracker(ws, agClientId, force_refresh_devices)
                    )

                # 网关只会在设备数据有变更的时候才会下发数据，所以刚连上网关时需要手动拉取一下数据
                await self._init_devices(target_devices)

                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._parse_message(msg.data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                        raise RuntimeError("WebSocket 连接已关闭")
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        raise RuntimeError(f"WebSocket 连接发生异常: {ws.exception()}")
                    else:
                        _LOGGER.warning("收到未知类型的消息: {}".format(msg.type))
        finally:
            for cancel in cancels:
                cancel()
            self._ws = None
            self.invalidate_device_cache()
            domain_data = self._hass.data.get(DOMAIN)
            if domain_data is not None:
                domain_data.get('cloud_device_online', {}).clear()
            self._set_connected(False)
            if was_connected:
                fire_event(self._hass, EVENT_GATEWAY_DISCONNECTED, {})

    def _set_connected(self, connected: bool) -> None:
        """
        记录网关连接状态，供服务调用判断指令能否下发
        :param connected:
        :return:
        """
        # 集成卸载时会先取消网关任务再清理hass.data，此处需要兼容data已被清理的情况
        if DOMAIN in self._hass.data:
            self._hass.data[DOMAIN]['gateway_connected'] = connected

    async def _start_heartbeat_sender(self, ws, agClientId: str):
        async def task(now):
            try:
                await ws.send_str(json.dumps({
                    'agClientId': agClientId,
                    'topic': 'HeartBeat',
                    'content': {
                        'sn': random_str(32),
                        'duration': 0
                    }
                }))

                _LOGGER.debug('Sending heartbeat')
            except Exception:
                _LOGGER.exception('Failed to send heartbeat')

        return async_track_time_interval(self._hass, task, timedelta(seconds=60))

    async def _start_force_refresh_property_tracker(self, ws, agClientId: str, devices: List[HaierDevice]):
        async def task(now):
            for device in devices:
                try:
                    await self._send_command(ws, agClientId, device.id, {'getAllProperty': 'getAllProperty'})
                    _LOGGER.debug('Sent force refresh command to device: %s', device.id)
                except Exception:
                    _LOGGER.exception('Failed to send force refresh to device: %s', device.id)

        return async_track_time_interval(self._hass, task, timedelta(seconds=60))

    def _filter_local_attributes(self, device_id: str, attributes: dict) -> dict | None:
        if not attributes:
            return None
        domain_data = self._hass.data.get(DOMAIN)
        local_gw = domain_data.get('local_gateway') if domain_data is not None else None
        if local_gw is not None and local_gw.is_device_connected(device_id):
            live_keys = local_gw.get_live_attributes(device_id)
            if live_keys:
                cache = getattr(self, '_last_cloud_attrs', None)
                if cache is not None and device_id in cache:
                    cached = cache[device_id]
                    for k in live_keys:
                        cached.pop(k, None)
                attributes = {k: v for k, v in attributes.items() if k not in live_keys}
                if not attributes:
                    return None
        return attributes

    async def _init_devices(self, target_devices: List[HaierDevice]):
        device_online_statues = await self._client.get_devices_online_status()
        domain_data = self._hass.data.get(DOMAIN)
        cloud_online = (
            domain_data.setdefault('cloud_device_online', {})
            if domain_data is not None
            else {}
        )

        for device in target_devices:
            is_online = device_online_statues.get(device.id) is not False
            cloud_online[device.id] = is_online
            if not is_online:
                fire_event(self._hass, EVENT_DEVICE_ONLINE_CHANGED, {
                    'deviceId': device.id,
                    'online': False
                })

        async def _fetch_snapshot(device):
            # 跳过已离线的设备
            if device.id in device_online_statues and device_online_statues[device.id] is False:
                return

            _LOGGER.debug("Fetching snapshot data for device: %s", device.id)

            snapshot_data = await self._client.get_device_snapshot_data(device.id)
            filtered = self._filter_local_attributes(device.id, snapshot_data)
            if filtered is None:
                return
            payload = self._diff_cloud_attributes(device.id, filtered, reset=True)
            if payload is None:
                return
            fire_event(self._hass, EVENT_DEVICE_DATA_CHANGED, {
                'deviceId': device.id,
                'attributes': payload,
                'source': 'cloud',
                'local_filtered': True,
            })

        async def _fetch_snapshot_safely(device):
            try:
                await _fetch_snapshot(device)
            except Exception:
                _LOGGER.exception("Failed to fetch initial snapshot for device: %s", device.id)

        await asyncio.gather(*[_fetch_snapshot_safely(d) for d in target_devices])

    async def _parse_message(self, msg):
        msg = json.loads(msg)
        if msg['topic'] != 'GenMsgDown':
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug('Received websocket data: %s', json.dumps(msg))
            return

        # {
        #     "agClientId": "xxxxxxx",
        #     "topic": "GenMsgDown",
        #     "content": {
        #         "businType": "DigitalModel",
        #         "data": "base64...",
        #         "dataFmt": "",
        #         "sn": "xxxxxxxxx"
        #     }
        # }

        data = base64.b64decode(msg['content']['data'])
        data = json.loads(data)

        # 设备attributes数据变动
        if msg['content']['businType'] == 'DigitalModel':
            await self._process_digital_model(data)
            return

        # 设备在线/离线监听
        if msg['content']['businType'] in ('DevOfflineNotify', 'DevOnlineNotify'):
            domain_data = self._hass.data.get(DOMAIN)
            cloud_online = (
                domain_data.setdefault('cloud_device_online', {})
                if domain_data is not None
                else {}
            )
            local_gw = domain_data.get('local_gateway') if domain_data is not None else None
            ignore_offline = bool(domain_data.get('ignore_device_offline')) if domain_data is not None else False
            online = msg['content']['businType'] == 'DevOnlineNotify'
            for device_id in data['devs']:
                prev = cloud_online.get(device_id)
                cloud_online[device_id] = online
                _LOGGER.info('Device %s is %s', device_id, 'Online' if online else 'Offline')
                if prev is not online:
                    self.invalidate_device_cache(device_id)
                if prev is online or ignore_offline:
                    continue
                if not online and local_gw is not None and local_gw.is_device_connected(device_id):
                    continue
                fire_event(self._hass, EVENT_DEVICE_ONLINE_CHANGED, {
                    'deviceId': device_id,
                    'online': online
                })
            return

        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug('Received websocket data: %s', json.dumps(msg))

    async def _process_digital_model(self, data):
        # {
        #     "args": "xxxxxxx",
        #     "dev": "deviceId.."
        # }
        deviceId = data['dev']
        data = json.loads(zlib.decompress(base64.b64decode(data['args']), 16 + zlib.MAX_WBITS))

        # {
        #     "alarms": [],
        #     "attributes": [
        #         {
        #             "defaultValue": "35",
        #             "desc": "目标温度",
        #             "invisible": false,
        #             "name": "targetTemp",
        #             "operationType": "IG",
        #             "readable": true,
        #             "value": "40",
        #             "valueRange": {
        #                 "dataStep": {
        #                     "dataType": "Integer",
        #                     "maxValue": "60",
        #                     "minValue": "35",
        #                     "step": "1"
        #                 },
        #                 "type": "STEP"
        #             },
        #             "writable": true
        #         }
        #         ....
        #     ],
        #     "businessAttr": []
        # }
        attributes = {}
        for attribute in data['attributes']:
            # 有些attribute没有value字段。。。
            if 'value' not in attribute:
                continue

            attributes[attribute['name']] = attribute['value']

        filtered = self._filter_local_attributes(deviceId, attributes)
        if filtered is None:
            return
        delta = self._diff_cloud_attributes(deviceId, filtered)
        if delta is None:
            return
        fire_event(self._hass, EVENT_DEVICE_DATA_CHANGED, {
            'deviceId': deviceId,
            'attributes': delta,
            'source': 'cloud',
            'local_filtered': True,
        })

    async def async_send_command(self, device_id: str, attributes: dict) -> bool:
        """通过云端 WebSocket 网关下发控制指令，未连接时返回 False。"""
        ws = self._ws
        if ws is None or ws.closed:
            return False
        await self._send_command(ws, self._ag_client_id, device_id, attributes)
        return True

    @staticmethod
    async def _send_command(ws, agClientId, deviceId: str, attributes: dict):
        """
        通过websocket发送控制命令
        :param ws:
        :param agClientId:
        :param deviceId: 设备ID
        :param attributes: 获取设备attributes (如: { "targetTemp": "42" })
        :return:
        """
        sn = random_str(32)
        await ws.send_str(json.dumps({
            'agClientId': agClientId,
            "topic": "BatchCmdReq",
            'content': {
                'trace': random_str(32),
                'sn': sn,
                'data': [
                    {
                        'sn': sn,
                        'index': 0,
                        'delaySeconds': 0,
                        'subSn': sn + ':0',
                        'deviceId': deviceId,
                        'cmdArgs': attributes
                    }
                ]
            }
        }))
