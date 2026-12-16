# 工程脚本

此目录用于离线构建、预检、安装及测试包制作脚本（完整操作指南见 [docs/](../docs/README.md)）：

- `scripts/build_release.sh` — 外网构建端打包脚本，产出 `dist/mirror-server-v<VERSION>.tar.gz`（含 `.sha256`）与最小测试增量包 `dist/mirror-test-minimal-v<VERSION>.tar.gz`（支持联网拉取与 `--bootstrap-archive`/`--bootstrap-dir` 本地离线缓存复用双模式）。
- `scripts/build_minimal_test_batch.py` — 零外网确定性生成含 Python 依赖链与 npm `@scope/pkg` 的 V1 最小测试增量包。
- `scripts/preflight.sh` — 目标机 100% 只读预检脚本（核验安装包、主机名/IP、OS/架构/glibc、Python/Nginx、磁盘与 `8082`/回环端口占用归属）。
- `scripts/install.sh` — 非破坏性幂等离线安装入口（拒接未知非空目录、支持断点续装与同版本重装、默认不强停 PoC 或强起服务）。
- `scripts/verify_deployment.sh` — 运行态巡检与隔离空缓存 `pip`/`npm` 冒烟核验脚本。
- `scripts/convert_poc.py` — PoC 29+92 测试包离线转换为 V1 增量包。

阶段 1 的配置加载与模板渲染入口位于 `mirrorctl.config.load_config` 和 `mirrorctl.templates.render_templates`。
阶段 2 的运行目录初始化入口为 `python3 -m mirrorctl init --config <配置文件>`。
开发机全栈验证的运行时前置条件见 [测试说明](../tests/README.md)。

## 离线转换 PoC 验收样本

在 Linux 或 WSL2 开发机的源码根目录运行。可以使用已包含 `packaging==26.3` 的 Python 3.11+ 私有环境，
也可以通过下列命令直接使用 PoC 离线 wheelhouse。

```sh
PYTHONPATH=../Mirror-PoC/dist/mirror-bootstrap-v1/pypiserver/wheelhouse/packaging-26.3-py3-none-any.whl \
  python3 scripts/convert_poc.py \
  --source ../Mirror-PoC/dist/mirror-test-packages-20260929.tar.gz \
  --output-dir dist
```

示例使用的是默认路径。`--source` 指定归档时，必须将其同名 `.sha256` 文件放在旁边。
转换器核对外置 SHA256 与 PoC `manifests/SHA256SUMS`，仅将 29 个 Python wheel 和 92 个 npm tarball
装入 V1 批次。旧脚本只参与摘要校验。npm 文件名根据包内元数据生成，制品字节保持原样。
SHA256 校验确认文件完整性，来源信任由离线交付流程确认。

输出 `mirror-incremental-poc-20260929.tar.gz` 及对应的 `.sha256` 文件。批次 ID 包含原归档 SHA256，
清单使用样本日期。同一原始归档重复转换时，输出内容一致，已有相同文件可复用。
目标目录已有不同内容时转换报错，可为该输入另选输出目录。

## V1 增量批次格式

归档解开后，根目录直接包含 `manifest.json`、`SHA256SUMS` 和制品目录。也可直接传入这个目录。
清单使用 UTF-8 JSON，字段为 `schema_version`（整数 `1`）、唯一 `batch_id`（最多 100 个
ASCII 字符，首字符为字母或数字，其余允许字母、数字、点、下划线、连字符）、
`created_at`（UTC 时间，例如 `2026-12-17T00:00:00Z`）、`type`（`python`、`npm`、
`mixed`）及 `artifacts` 数组。

每个制品条目包含 `kind`、`path`、`name`、`version`、`sha256`。npm 条目还须提供
`integrity`，格式为 `sha512-` 加 SHA512 原始摘要的标准 Base64。Wheel 放在
`python/<filename>.whl`，名称使用 PEP 503 规范形式，版本使用 PEP 440 规范形式。
npm 使用原始 SemVer 2.0.0 版本，普通包位于 `npm/<name>-<version>.tgz`，scoped 包位于
`npm/@scope/<name>-<version>.tgz`。

`SHA256SUMS` 为清单及每个制品记录一行小写 SHA256、两个空格和相对路径。可选的
`<归档名>.sha256` 使用同样格式，只记录归档本身。批次最多包含 10,000 个归档路径和
2 GiB 文件数据，单个文件最多 256 MiB，npm 压缩制品最多 90 MiB。命令另检查每个制品
的展开体积、包内元数据、npm 发布请求与项目累计元数据大小。

## 导入和运维

在源码根目录运行，运行时和端口沿用实例配置。先用 `init` 创建实例并按部署流程准备离线
运行时。增量导入和库存中的 Wheel 解析复用私有虚拟环境中的 `packaging`。

```sh
site=/data/mirror-site
python="$site/python/venv/bin/python"
"$python" -m mirrorctl start --root "$site"
"$python" -m mirrorctl health --root "$site"
"$python" -m mirrorctl import --root "$site" --dry-run dist/mirror-incremental-poc-20260929.tar.gz
"$python" -m mirrorctl import --root "$site" dist/mirror-incremental-poc-20260929.tar.gz
"$python" -m mirrorctl history --root "$site"
"$python" -m mirrorctl inventory --root "$site"
"$python" -m mirrorctl rebuild-index --root "$site"
```

运维命令也接受 `--config`。服务命令默认选择可用的 `systemd` 或后台托管模式，可以通过
`--mode systemd` 或 `--mode background` 显式选择。后台模式依赖 Linux PID 文件描述符。
npm 写请求在发送凭据前验证监听进程属于实例。导入中断后按报告中的 `retry` 重跑原始批次。
历史记录位于 `private/imports/`，公开展示缓存位于 `web/inventory.json`。
