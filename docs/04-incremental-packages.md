# 4. 增量交付包规范、制作与导入指南

## 4.1 V1 增量交付包契约

增量批次可采用 `.tar.gz` 归档（建议伴随 `<归档名>.sha256`）或经完整校验的本地解压目录，根目录结构如下：

```text
<batch>/
├── manifest.json
├── SHA256SUMS
├── python/                  # 可选：纯 .whl 文件（V1 明确拒绝源码包 sdist）
│   └── demo-1.0.0-py3-none-any.whl
└── npm/                     # 可选：.tgz 归档（scoped 包放在 @scope/ 子目录）
    ├── leaf-1.0.0.tgz
    └── @scope/
        └── pkg-1.0.0.tgz
```

- `manifest.json` 必填字段：`schema_version`（`1`）、`batch_id`（全局唯一批次标识）、`created_at`（UTC 时间戳）、`type`（`python` / `npm` / `mixed`）、`artifacts` 数组（含 `kind`、`path`、`name`、`version`、`sha256`，npm 条目须额外提供 `integrity: "sha512-..."`）。
- 安全校验规则：自动拒绝路径穿越（`..`）、绝对路径、软硬链接、特殊文件、未申报文件、大小超限（单文件上限 256 MiB，npm `.tgz` 上限 90 MiB，总批次 2 GiB）、包内元数据篡改及 sdist 源码包；**全程不执行包内任何脚本**。

## 4.2 外网制作增量包工具

1. **生成最小测试增量包**（零外网即可确定性产出，含 Python 依赖链与 npm `@mirrorsite/smoke-scoped`）：

```sh
PYTHONPATH=../Mirror-PoC/dist/mirror-bootstrap-v1/pypiserver/wheelhouse/packaging-26.3-py3-none-any.whl \
  python3 scripts/build_minimal_test_batch.py --output-dir dist
```

2. **转换 PoC 29+92 测试包**（自动剥离旧控制脚本并生成 V1 合规批次）：

```sh
PYTHONPATH=../Mirror-PoC/dist/mirror-bootstrap-v1/pypiserver/wheelhouse/packaging-26.3-py3-none-any.whl \
  python3 scripts/convert_poc.py \
  --source ../Mirror-PoC/dist/mirror-test-packages-20260929.tar.gz \
  --output-dir dist
```

## 4.3 内网导入、失败续导与展示索引重建

1. **介质核验与干跑预检**：

```sh
cd /data/mirror-install
sha256sum -c <batch>.tar.gz.sha256
/data/mirror-site/bin/mirrorctl import --root /data/mirror-site --dry-run <batch>.tar.gz
```

2. **执行正式导入**：
   - 导入期间要求仓库服务处于运行状态（npm 导入需要通过实例验证的 `127.0.0.1:14873` 监听）。
   - 同内容制品自动跳过；若目标库已存在同版本或同文件名但摘要冲突的制品，将在预检阶段直接拒绝（零写入）。
   - 已 `completed` 的同一 `batch_id` + 同一摘要再次传入时幂等跳过（退出码 `0`）；同 `batch_id` 但内容被改动将被严格拒绝。

```sh
/data/mirror-site/bin/mirrorctl import --root /data/mirror-site <batch>.tar.gz
```

3. **部分失败后安全重试**：
   - 若写入中途中断（如进程被杀或某一步失败），已落盘并经 HTTP 校验的制品会被保留，退出报告将给出 `success` / `skipped` / `failed` / `not_attempted` 清单与 `retry` 命令。修正故障原因后直接重跑原 `import` 命令即可续导。

4. **更新 Web 门户目录**：

```sh
/data/mirror-site/bin/mirrorctl rebuild-index --root /data/mirror-site
```

执行后门户 `/inventory.json` 将原子更新并反映最新的包项目数、版本数与文件数。
