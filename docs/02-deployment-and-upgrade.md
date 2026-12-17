# 2. 离线交付打包、预检与幂等安装指南

## 2.1 外网构建端生成离线安装包

在具备公网（或已备齐受信任缓存）的 Linux x86_64（如 WSL2 Ubuntu）源码根目录执行：

```sh
# 方式 A：联网从头下载并校验 ARM64 Node 22、pypiserver wheelhouse 与 Verdaccio ARM64 离线缓存
bash scripts/build_release.sh

# 方式 B：复用已校验的 PoC bootstrap 离线归档快速打包（适合离线复现）
bash scripts/build_release.sh \
  --bootstrap-archive ../Mirror-PoC/dist/mirror-bootstrap-v1.tar.gz
```

构建完成后将在 `dist/` 产出以下两套文件（共 4 个文件）：
- `dist/mirror-server-v1.0.0.tar.gz` 与 `dist/mirror-server-v1.0.0.tar.gz.sha256`（完整服务端离线安装包）
- `dist/mirror-test-minimal-v1.0.0.tar.gz` 与 `dist/mirror-test-minimal-v1.0.0.tar.gz.sha256`（零外网自制最小测试增量包）

如需将 PoC 测试包一并转换为 V1 正式增量包，可继续执行：

```sh
PYTHONPATH=../Mirror-PoC/dist/mirror-bootstrap-v1/pypiserver/wheelhouse/packaging-26.3-py3-none-any.whl \
  python3 scripts/convert_poc.py \
  --source ../Mirror-PoC/dist/mirror-test-packages-20260929.tar.gz \
  --output-dir dist
```

将上述 `.tar.gz` 与 `.sha256` 文件经合规 U 盘拷贝至内网目标服务器（例如 `/data/mirror-install/`）。

## 2.2 内网目标机校验与只读环境预检

在内网目标服务器上核对介质 SHA256 并解压（不会写入任何系统配置或安装目录）：

```sh
cd /data/mirror-install
sha256sum -c mirror-server-v1.0.0.tar.gz.sha256
sha256sum -c mirror-test-minimal-v1.0.0.tar.gz.sha256
tar -xzf mirror-server-v1.0.0.tar.gz
cd mirror-server-v1.0.0

# 执行 100% 只读环境预检（如有定制路径或入口 IP，请一并传入）
bash scripts/preflight.sh \
  --root /data/mirror-site \
  --public-url http://10.113.108.211:8082 \
  --nginx-binary /data/nginx/sbin/nginx
```

**预检输出解读**：
- 请核对输出中的 `Host identity: hostname=..., local_ips=[...], configured public_url=...`，确认当前 SSH/上传操作主机与目标 `10.113.108.211` 一致。
- 若旧 PoC 仍在运行，`preflight.sh` 会输出 `[WARN] Port 8082/18080/14873 is occupied by Mirror-PoC ...` 并正常退出（`0`），代表可**先行离线落盘安装**，待维护窗口再停 PoC 切换；若发现未知进程占用，将输出 `[FAIL]` 并退出 `1`。
- 保留已校验的解压目录。维护窗口停用 PoC 后，从该目录运行 `bash scripts/preflight.sh --config /data/mirror-site/config/mirror.json --require-ports-free`，按已落盘的实际配置检查三个端口。

## 2.3 首次安装、断点续装与同版本非破坏重装

### 首次安装（默认不强停 PoC、不强起服务）

```sh
cd /data/mirror-install/mirror-server-v1.0.0
bash scripts/install.sh \
  --root /data/mirror-site \
  --public-url http://10.113.108.211:8082 \
  --nginx-binary /data/nginx/sbin/nginx
```

常用可选参数：
- `--site-name "<名称>"`：自定义门户展示站点名称
- `--listen-port <端口>` / `--pypi-port <端口>` / `--npm-port <端口>`：覆盖监听端口
- `--enable-systemd` 要求三端口空闲，安装后注册并启用 unit，遇到现有定义冲突时退出。
- `--start` 要求三端口空闲，安装后按 `--mode auto|systemd|background` 启动并执行 `health` 检查。默认 `auto` 优先使用匹配的现有 systemd unit，必要时回退后台模式。需要同时注册 unit 时请显式传入 `--enable-systemd`。

### 安全护栏与重跑机制

1. **未知非空目录拒绝接管**：若 `--root` 指向非空目录且既没有 `.mirrorsite-install.json` 也没有合法 `config/mirror.json`，`install.sh` 会直接拒绝退出并保持目录零修改。
2. **任意步骤中断续装**：若安装过程中在解压 Node、构建 Python venv 或离线安装 Verdaccio 时被中断，直接重新执行原 `install.sh` 命令即可自动清理半成品步骤并继续完成剩余步骤，已导入或预置的数据不受影响。
3. **同版本非破坏性重装**：在已运行实例上重跑同参数 `install.sh`，会保留 `python/packages/`、`npm/storage/`、`private/npm-import.json`、`npm/htpasswd`、`private/imports/` 及 `web/inventory.json`，仅安全刷新 `app/` 与门户静态前端（`index.html`, `styles.css`, `app.js`, `site.json`）；若传入与实例不一致的 `public_url` 或端口，将明确报错阻止混用配置。
