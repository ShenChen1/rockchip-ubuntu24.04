# ANIMA Server FRP 远程调试

## 决策与范围

- 背景：ANIMA 的系统槽为只读 ext4，每次启动重建临时 OverlayFS 可写层。
- 目标：ARM64 ANIMA Server 镜像内置 frpc；自动发现任意数量的云主机配置，配置跨重启及 A/B 切换保留。
- 非目标：不在设备端安装 frps，不部署云端服务器，不修改现有 SSH 全局策略，也不在镜像中写入真实连接配置。
- 约束：无网不等待；配置与凭据只允许管理员直接读取；未配置实例不发起连接。

镜像通过 `overlay-anima/` 安装 ARM64 frpc v0.72.0、systemd 模板和 generator。连接配置由管理员在设备上录入。

选用 systemd generator，而不是启动后由服务扫描目录并调用 systemctl：前者在 systemd 装载单元时生成依赖，无需常驻扫描进程；代价是运行中新增、移除配置后需要重新加载 systemd。

两槽均采用本版镜像时，通过 `/etc/frp/` 访问同一份配置。此前使用 bind 的版本将文件保存在
`/overlay/.anima-persistent/state/etc/frp/`。升级后可从该目录按需迁移配置，回滚后旧槽仍使用原目录。

## 镜像集成

已有 `ubuntu-rk3576-server-rootfs.img` 时 SDK 会复用旧镜像而跳过 Ubuntu 制镜脚本。
将旧镜像移至其他文件名备份后，从已配置 CM5 Server defconfig 的 SDK 根目录运行
`./build.sh ubuntu`；已有 Ubuntu Base 压缩包可继续复用。

| 路径 | 用途 |
| --- | --- |
| `/usr/local/bin/frpc` | 客户端程序 |
| `/etc/systemd/system/frpc@.service` | 实例模板 |
| `/usr/lib/systemd/system-generators/frpc-generator` | 动态发现配置 |
| `/etc/frp/` | 持久化的 root 私有配置，目录权限为 0700 |
| `/overlay/.anima-persistent/overlays/etc/frp/upper` | 共享分区中存放手动配置的目录 |

镜像中的 `/etc/frp/frpc.toml.example` 提供配置示例和下层目录，anima-init 在启动 systemd 前将该目录与持久化可写层合并挂载。
generator 在开机与
`systemctl daemon-reload` 时扫描该目录中非空、root 所有的普通 `*.toml` 文件，
跳过 `.example` 文件、符号链接、非法名称和空文件。实例名由文件名确定，允许英文字母、数字、
`-`、`_`、`.`，且完整 unit 名称不超过 255 字节。
例如 `cloud-a.toml` 生成 `multi-user.target.wants/frpc@cloud-a.service`；
生成链接仅存在于 systemd 的运行时目录，不再维护固定的实例列表。
实例使用不同动态 UID，systemd 将对应 TOML 作为只读凭据传入进程。
没有 frpc 可执行文件或对应非空 TOML 时，服务跳过启动。配置非空时实例随系统启动，不依赖
`network-online.target`；`loginFailExit = false` 让 frpc 自行重连。generator 不解析 TOML 内容，
发布配置前应使用 frpc 校验。

## 设备部署

**先配置 SSH 公钥并验证登录，再禁止 SSH 密码和 root 远程登录。**
SDK 保留现有本地调试账号策略，不能将其默认密码暴露给未经授权的访问者。
云端 frps 应启用 TLS、使用独立 Token，并将 TCP 代理监听限制在云主机环回地址。
示例使用系统 CA 验证 frps 证书，云主机地址应与证书身份相符。

首次配置 Cloud A 时，复制示例为仅 root 可读的临时配置，并替换其中的占位值。

```bash
sudo install -m 0600 -o root -g root /etc/frp/frpc.toml.example /etc/frp/cloud-a.toml.new
sudoedit /etc/frp/cloud-a.toml.new
sudo /usr/local/bin/frpc verify -c /etc/frp/cloud-a.toml.new
# 仅在校验成功且 SSH 已加固后发布配置。
sudo mv /etc/frp/cloud-a.toml.new /etc/frp/cloud-a.toml
sudo systemctl daemon-reload
sudo systemctl start frpc@cloud-a.service
```

Cloud B 使用 `cloud-b.toml`、独立服务端地址、Token 和代理名称。
同一云主机连接多台 ANIMA 时，每台设备的代理名称和远端端口必须唯一。
配置文件更新后用 `systemctl restart frpc@cloud-a.service` 重新加载。
可通过 `systemctl status frpc@cloud-a.service` 和
`journalctl -u frpc@cloud-a.service -b` 查看状态；进程 active 不代表隧道已经连接成功。

临时停用使用 `systemctl stop`；若需跨重启停用，停止实例并将配置重命名为非活动文件
（例如 `cloud-a.toml.disabled`），然后执行 `systemctl daemon-reload`。
重载会重新生成依赖，但不会自动停止已运行的实例。不要将真实 Token 提交到 SDK、出厂镜像或日志。

## 验证

从 SDK 根目录运行：

```bash
sudo -n env LC_ALL=C PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=ubuntu24.04/tests \
    python3 -m unittest test_frp -v
```

测试覆盖镜像预装、生成器的多实例发现、配置新增和移除、非法文件拒绝、
示例文件不触发实例生成、实例凭据隔离配置以及实际 anima-init 的 A→B→A 挂载与配置保留。真实 systemd 凭据装载、
公网连接、离线重连与板端 OTA 仍需在具备云端配置的设备上验收。
