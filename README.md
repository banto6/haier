# Haier

本插件可将海尔智家中的设备接入HomeAssistant，理论上支持所有设备。

> [!NOTE]
> 提交 Issue 前，请先查阅[常见问题](docs/faq.md)。如果问题仍未解决，请按模板填写并提交 Issue。未按模板填写的 Issue 会被忽略并关闭。

## 已支持实体
- Switch
- Number
- Select
- Sensor
- Binary Sensor
- Climate

## 安装

方法1：下载并复制`custom_components/haier`文件夹到HomeAssistant根目录下的`custom_components`文件夹即可完成安装

方法2：已经安装了HACS，可以点击按钮快速安装 [![通过HACS添加集成](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=banto6&repository=haier&category=integration)

## 配置

配置 > 设备与服务 >  集成 >  添加集成 > 搜索`haier`

或者点击: [![添加集成](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start?domain=haier)

添加集成时，优先选择官方授权页登录。也可以使用账号密码或已有的 Token。登录方式的区别见[常见问题](docs/faq.md#登录与认证)。如果提示回调地址不匹配，请查看[网页授权配置指南](docs/web-auth.md)。

## 发送原始指令

通过 `haier.send_raw_command` 可向指定海尔设备发送原始控制指令。

- `device_id`：海尔侧的原始设备ID，可在对应设备信息的“序列号”中查看，填写时需保留大小写。
- `attrs`： 原始控制指令

以支持以下属性的热水器为例，将目标温度设为 42℃：

```yaml
action: haier.send_raw_command
data:
  device_id: AABBCCDDEEFF
  attrs:
    targetTemp: "42"
```

集成会将 `attrs` 原样提交给网关，不校验或转换其中的内容。调用成功仅表示控制事件已提交，不代表设备已执行指令。

## 局域网本地控制（实验性）

集成默认仅使用云端网关（行为与此前完全一致）。可在「配置 → 选项 → 局域网本地控制（实验性）」中按需开启本地直连：

- **协议栈**：
  1. **设备发现**：`UDP 7083`（`UDISCOVERY_UWT` 广播及可选指定 IP 单播发现）。
  2. **密钥获取**：首次发现设备后，自动使用当前账号 Token 连接中国区 uSDK 网关 `gw.haier.net:56262`（TLS + `devLocalkey`）拉取并缓存设备 `localKey`；设备密钥轮转时自动重新拉取。
  3. **本地长连接**：通过 `TCP 56800` 建立 **uSS v2** 长连接（`0xEA60` 握手、`MD5(localKey)` AES-128-CBC 加解密、`EPP 0xFFFF` 状态推拉与 `5Dxx` 控制指令、12 秒 `4D01` + `0xEA64` 心跳保活）。
- **已内置编解码机型与扩展**：
  - 首批内置并实机验证：`LHPA200-1.0HU1`（海尔空气能热水器，产品码 `GK0GXP009`）。
  - 卡萨帝冰箱 `BCD-645WGCTDM7Y9U1` 支持本地读取三个温区的显示温度和设定档位、婴爱空间、四个门的开关状态及速冻等模式。支持本地调节冷藏、冷冻、变温和婴爱空间档位，以及速冻、智能存储、人感和外出节能开关。每次写入后会重新查询状态。分时用电等未验证的控制仍走云端。
    - 开启本地直连后，保留冷藏、冷冻原有的只读传感器，新增两个带 (LAN) 的温度选择器。它们仅走局域网，不回退到云端。
    - 手动调整冷藏或冷冻前请先关闭智能存储。实测开启速冻或外出节能会使冰箱退出智能存储，关闭后需手动恢复。
  - 编解码注册表位于 `custom_components/haier/core/local/codec.py`（`LocalDeviceCodec` / `register_local_codec`），便于后续按机型逐步补充更多设备的 EPP 位域映射。
- **自动云端回退**：未命中本地编解码的机型、局域网断线、或单次控制包含未在本地实现的属性（例如预约定时等）时，集成会自动回退至原有云端 WebSocket 网关下发。

### 参考与致谢

- 协议实现整理自 [elvin-li/unihome](https://github.com/elvin-li/unihome) 中的净室海尔本地协议模块（按 Apache-2.0 许可贡献至本仓库）。
- 协议规范参考了 [enapt/haismart-local](https://github.com/enapt/haismart-local) 与 [heyuhang0/haier-local](https://github.com/heyuhang0/haier-local)（MIT）。

## 调试
在`configuration.yaml`中加入以下配置来打开调试日志。

```yaml
logger:
  default: warn
  logs:
    custom_components.haier: debug
```
