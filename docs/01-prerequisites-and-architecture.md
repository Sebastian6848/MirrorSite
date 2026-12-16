# 1. 前置条件、目录架构与权限边界

## 1.1 目标服务器环境基线（Kylin V10 ARM64）

| 项目 | 基线要求 | 说明 |
| --- | --- | --- |
| 操作系统 | 银河麒麟 V10（`ID=kylin`，`VERSION_ID=v10`） | 裸机部署，禁用容器 |
| 硬件架构与 libc | `aarch64`，`glibc >= 2.28` | 发行包内置 ARM64 Node.js 22.23.3 |
| Python | 系统 `Python 3.11+`（含 `venv` 模块） | 仅用于创建私有 venv，严禁修改系统 Python |
| OpenSSL | 支持 `openssl passwd -apr1 -stdin` | 用于生成 Verdaccio htpasswd 条目 |
| Nginx | 宿主独立 Nginx 1.28.0（默认 `/data/nginx/sbin/nginx`） | 发行包不捆绑 Nginx；严禁修改 `/etc/nginx/` |
| 磁盘空间 | 安装路径所在分区（默认 `/data`）至少 `1 GiB` 可用 | 建议预留充足存储用于后续增量导入 |
| 监听端口 | 对外 `8082`；回环 `127.0.0.1:18080` 与 `127.0.0.1:14873` | 不新开对外端口，后端绝不绑定 `0.0.0.0` |

## 1.2 运行实例目录架构（默认 `/data/mirror-site`）

运行态目录与源码、旧 PoC（`/data/mirror-poc`）严格物理隔离：

```text
/data/mirror-site/
├── .mirrorsite-install.json       # 安装状态与版本标记（用于续装/重装识别）
├── app/                           # 受控 MirrorSite 源码、模板、脚本与文档
├── bin/mirrorctl                  # 统一运维 CLI 包装入口（自动绑定私有 venv）
├── config/
│   ├── mirror.json                # 生效的主配置快照
│   ├── nginx.conf                 # 独立 Nginx 配置（不触碰 /etc/nginx/）
│   └── verdaccio.yaml             # 离线 Verdaccio 配置（uplinks: {}）
├── deploy/systemd/                # 渲染后的 3 个独立 systemd unit 文件
├── web/                           # 静态门户根目录（index.html, styles.css, app.js, site.json, inventory.json）
├── runtime/node22/                # 私有 Node.js 22.23.3 ARM64 运行时
├── python/
│   ├── venv/                      # 私有 Python 3.11 虚拟环境（pypiserver 2.4.2, packaging 26.3）
│   └── packages/                  # PyPI Wheel 持久化仓库目录
├── npm/
│   ├── app/                       # Verdaccio 6.10.4 离线安装目录
│   ├── storage/                   # npm tarball 与 packument 持久化存储目录
│   └── htpasswd                   # 0600 仅属主可读的 mirror-import 认证哈希
├── nginx/                         # 独立 Nginx prefix、PID、logs/ 与 temp/
└── private/                       # 0700 仅属主目录
    ├── npm-import.json            # 0600 本机导入凭据（mirror-import）
    ├── imports/                   # 0600 增量导入批次历史记录
    └── *.pid.json / *.log         # 后台模式 PID 记录与服务日志
```

## 1.3 最小侵入与权限边界

- **严禁操作**：不得修改 `/etc/nginx/*`、系统 `site-packages`、`/etc/profile`、SELinux、firewalld 或删除未验收前的 `/data/mirror-poc/`。
- **管理员（或共享主机 root）职责**：可执行 `preflight.sh`、`install.sh`、在维护窗口停用 PoC、将 `deploy/systemd/*.service` 注册至 `/etc/systemd/system/` 并启停服务、执行 `mirrorctl import` 等运维操作。
- **权限受限场景**：若操作账号无权向 `/etc/systemd/system/` 写文件或操作 `systemctl`，`mirrorctl start` 将自动以 `background` 脱离会话模式运行并给出明确提示；生产开机自启与异常重启恢复仍需系统运维协助安装 unit 文件。
- **Nginx worker 权限**：`nginx.conf` 未硬编码 `user` 指令；以 `root` 启动 Nginx master 时，worker 将降权为编译默认账号（如 `nobody`）。`mirrorctl init` 会保证 `/data/mirror-site/web/` 可读（`0755`/`0644`）、`nginx/logs` 与 `nginx/temp` 可遍历，同时严格封锁 `private/`（`0700`）与 `npm/htpasswd`（`0600`）。
