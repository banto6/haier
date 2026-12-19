# 网页授权登录：mDNS 与访问地址要求

海尔服务端只登记了一个固定回调地址；插件在授权请求和 token 交换阶段都固定使用该登记地址。若 Home Assistant 当前访问地址恰好就是登记地址，可以直接在浏览器完成回调；否则配置流会先展示提示页，你需要先在浏览器完成授权，再手动把自动跳转的回调地址前缀改为实际 Home Assistant 推导出的网址，保留路径和查询参数不变。下文同时说明直接回调所需的 mDNS/地址配置和手动改写方法。

## 不同安装方式是否需要配置 mDNS

| 安装方式 | 是否已经广播 `homeassistant.local` | 需要做什么 |
| --- | --- | --- |
| Home Assistant OS（裸机安装 / 官方镜像虚拟机） | 是。系统自带 avahi-daemon，默认主机名就是 `homeassistant` | 无需额外配置，`external_url` 保持默认即可 |
| Home Assistant Supervised（Debian 宿主机） | 通常否。广播的是宿主机的机名（如 `debian.local`） | 在宿主机上补一条 `homeassistant.local` 的别名记录 |
| Home Assistant Container（Docker） | 否 | 在宿主机上安装 avahi-daemon 并发布别名，容器建议使用 host 网络 |
| Home Assistant Core（Python venv） | 视宿主机而定（有没有装 avahi-daemon、主机名是否叫 `homeassistant`） | 同 Supervised，按下面步骤确认并补上 |

几个容易踩的点：

- **在容器里改 `hostname` 没用**。Home Assistant 的 zeroconf 广播用的是实例 uuid（形如 `<32位十六进制>.local`），不是容器 hostname，改完依然解析不到 `homeassistant.local`。
- **虚拟机请用桥接网络**。NAT 模式下虚拟机之外的浏览器访问不到虚拟机的 8123，网页授权即使地址匹配也会卡在回调那一步。
- 「主机名就是 `homeassistant`」只有 Home Assistant OS 才有这个前提。在 OS 里改过主机名后，`homeassistant.local` 会跟着变成 `<新机名>.local`，此时要么改回 `homeassistant`，要么用账号密码登录。

## 为什么需要额外配置

海尔只为网页授权注册了一个固定的回调地址 `http://homeassistant.local:8123/auth/external/callback`，并且在用 `code` 换 `access_token` 时会对 `redirectUri` 做逐字符比对——协议、主机名、端口、路径任一不同，都会在最后一步被判为 `invalid_grant: Invalid redirect`。这个白名单在服务端，插件无法修改。

如果希望浏览器授权后直接跳回 Home Assistant、无需手动改写地址，需要同时满足三条：

1. Home Assistant 的对外地址是 `http://homeassistant.local:8123`（即 `external_url`；未配置时用 `internal_url`）；
2. `homeassistant.local` 能解析到这台 Home Assistant 所在主机的 IP；
3. 发起授权的浏览器（电脑或手机）能直接访问该 IP 的 8123 端口。

如果 HA 当前推导出的地址不是登记地址（例如使用 HTTPS 域名），配置流会先展示提示页，而不是直接中止：

- 提示页会明确说明本次授权将强制使用服务器登记的固定回调地址 `http://homeassistant.local:8123/auth/external/callback`；
- 点击继续后进入海尔官方授权页，授权请求和后续 code 换 token 都使用该登记地址，保证海尔服务端逐字符校验通过；
- 授权成功后浏览器会自动跳转到 `http://homeassistant.local:8123/auth/external/callback?code=...&state=...`；
- 如果该地址无法访问，请手动把地址栏中的回调地址前缀替换为当前 HA 推导出的网址（例如 `https://你的域名/auth/external/callback?code=...&state=...`），保留 `/auth/external/callback` 路径以及 `?code=...&state=...` 查询参数不变，回车打开即可完成授权。

> 注意：这是本地 workaround，依赖 Home Assistant `/auth/external/callback` 视图只校验 `state` JWT、不校验请求 Host 的行为；授权请求和换 token 阶段都必须使用同一个登记地址，只改其中一处会被海尔以 `invalid_grant: Invalid redirect` 拒绝。

## external_url 怎么配

「设置 → 系统 → 网络 → 外部 URL」填 `http://homeassistant.local:8123`。

用 `configuration.yaml` 时注意写在 `homeassistant:` 块下面，写在根级不生效：

```yaml
homeassistant:
  external_url: "http://homeassistant.local:8123"
  internal_url: "http://192.168.1.10:8123"
```

如果出现官方授权提示页并显示推导出的地址与登记地址不一致，常见差异是协议为 HTTPS、主机名为公网域名或 IP、端口不是 8123，或地址中带有 `/lovelace` 等路径。可以按提示页说明在授权后手动改写浏览器回调地址，或直接改用账号密码登录。

## 在 Linux 宿主机上发布 homeassistant.local

以 Debian / Ubuntu 宿主机为例（Supervised、Container、Core 都适用），把 `192.168.1.10` 换成宿主机实际 IP。

**第一步：安装并启动 avahi**

```bash
sudo apt update
sudo apt install -y avahi-daemon avahi-utils
sudo systemctl enable --now avahi-daemon
```

**第二步：新建 `/etc/systemd/system/haier-mdns.service`**

```ini
[Unit]
Description=Publish homeassistant.local via mDNS (Haier OAuth callback)
After=avahi-daemon.service
Requires=avahi-daemon.service

[Service]
Type=simple
ExecStart=/usr/bin/avahi-publish -a -R homeassistant.local 192.168.1.10
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

**第三步：启用服务**

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now haier-mdns
```

另一种写法是把记录直接写进 `/etc/avahi/hosts`，然后重启 avahi-daemon：

```text
192.168.1.10 homeassistant.local
```

```bash
sudo systemctl restart avahi-daemon
```

`/etc/avahi/hosts` 和上面的 `avahi-publish` 服务**只能用其中一种**，同时启用会互相争抢同名记录，avahi 日志里出现 `Local name collision`，别名反而不稳定。

## 验证

先在宿主机上确认记录已发布：

```bash
avahi-resolve -n homeassistant.local
# 期望输出：homeassistant.local	192.168.1.10
```

再在准备用来授权的电脑或手机上确认能解析、能访问：

```bash
ping homeassistant.local
```

浏览器打开 `http://homeassistant.local:8123` 能看到 Home Assistant 登录页，就可以回去添加集成了。

## 排查

| 现象 | 原因与处理 |
| --- | --- |
| 出现「官方授权（使用登记回调地址）」提示页 | HA 推导地址与海尔登记回调不同；按提示页在授权后手动把浏览器回调地址前缀改为推导出的 HA 网址，保留路径和 query；或把 `external_url` 配成登记地址，或改用账号密码登录 |
| 授权页登录成功后仍报 `invalid_grant: Invalid redirect` | 实际发出的 `redirectUri` 与注册值不同：确认授权请求和换 token 都固定使用 `http://homeassistant.local:8123/auth/external/callback`，不要只改其中一处；也检查反向代理是否改写了回调地址 |
| `avahi-resolve` 没有任何输出 | avahi-daemon 没运行、主机不在同一广播域，或路由器禁止组播 / 开了 AP 隔离 |
| avahi 日志出现 `Local name collision` | `/etc/avahi/hosts` 与 `avahi-publish` 同时在发布同名记录，只保留一个 |
| 电脑能访问、手机不能 | 两台设备不在同一子网或被 AP 隔离；部分 Android 浏览器不解析 `.local` 域名，改用电脑 / iPhone 授权 |
| 不想动 mDNS | 在浏览器所在电脑的 hosts 文件里加一行 `192.168.1.10 homeassistant.local`（仅对该电脑生效），或改用账号密码登录 |
