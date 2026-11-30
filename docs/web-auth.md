# 网页授权登录：mDNS 与访问地址要求

官方授权页登录对访问地址有硬性要求，不同安装方式需要做的事不一样。先按自己的安装方式对号入座，具体原因和操作见后文。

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

所以走官方授权页登录时，要同时满足三条：

1. Home Assistant 的对外地址是 `http://homeassistant.local:8123`（即 `external_url`；未配置时用 `internal_url`）；
2. `homeassistant.local` 能解析到这台 Home Assistant 所在主机的 IP；
3. 发起授权的浏览器（电脑或手机）能直接访问该 IP 的 8123 端口。

插件在跳转授权页之前会先按当前地址推导一次回调地址，不匹配就直接中止，不会让用户白跑一趟授权页：

> 网页登录不可用：海尔只接受回调地址 http://homeassistant.local:8123/auth/external/callback，而根据当前 Home Assistant 的访问地址推导出的回调是 ……。请把「设置 → 系统 → 网络」中的 external_url 配置为与之匹配的地址后重试，或改用「账号密码登录」。

## external_url 怎么配

「设置 → 系统 → 网络 → 外部 URL」填 `http://homeassistant.local:8123`。

用 `configuration.yaml` 时注意写在 `homeassistant:` 块下面，写在根级不生效：

```yaml
homeassistant:
  external_url: "http://homeassistant.local:8123"
  internal_url: "http://192.168.1.10:8123"
```

如果提示回调地址不匹配，比较提示中的两个地址。常见差异是协议为 HTTPS、主机名为公网域名或 IP、端口不是 8123，或地址中带有 `/lovelace` 等路径。如果需要保留现有的对外地址，可以改用账号密码登录。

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
| 集成提示「网页登录不可用：海尔只接受回调地址 ……」 | `external_url` 与注册值不一致，按上文改；或直接用账号密码登录 |
| 授权页登录成功后仍报 `invalid_grant: Invalid redirect` | 实际发出的 `redirectUri` 与注册值不同：检查协议（必须 http）、端口（必须 8123）、主机名和路径，以及是否被反向代理改写了地址 |
| `avahi-resolve` 没有任何输出 | avahi-daemon 没运行、主机不在同一广播域，或路由器禁止组播 / 开了 AP 隔离 |
| avahi 日志出现 `Local name collision` | `/etc/avahi/hosts` 与 `avahi-publish` 同时在发布同名记录，只保留一个 |
| 电脑能访问、手机不能 | 两台设备不在同一子网或被 AP 隔离；部分 Android 浏览器不解析 `.local` 域名，改用电脑 / iPhone 授权 |
| 不想动 mDNS | 在浏览器所在电脑的 hosts 文件里加一行 `192.168.1.10 homeassistant.local`（仅对该电脑生效），或改用账号密码登录 |
