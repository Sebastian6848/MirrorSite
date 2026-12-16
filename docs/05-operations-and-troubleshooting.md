# 5. 日常运维与故障排查手册

## 5.1 `mirrorctl` 常用命令速查

已安装实例统一使用 `/data/mirror-site/bin/mirrorctl`（自动挂载 `/data/mirror-site/python/venv` 与 `/data/mirror-site/app`）：

| 命令 | 用途 | 示例 |
| --- | --- | --- |
| `version` | 查看软件版本号 | `/data/mirror-site/bin/mirrorctl version` |
| `start` | 先拉起后端并探测就绪，再起 Nginx | `/data/mirror-site/bin/mirrorctl start --root /data/mirror-site` |
| `stop` | 先停 Nginx，再逆序停双后端 | `/data/mirror-site/bin/mirrorctl stop --root /data/mirror-site` |
| `restart` | 顺序停服后再启动 | `/data/mirror-site/bin/mirrorctl restart --root /data/mirror-site` |
| `status` | 查看三服务托管模式、PID 与运行状态 | `/data/mirror-site/bin/mirrorctl status --root /data/mirror-site` |
| `health` | 独立探测双后端、公开路由与 405 写守卫 | `/data/mirror-site/bin/mirrorctl health --root /data/mirror-site` |
| `import` | 干跑或正式导入 V1 增量包 | `/data/mirror-site/bin/mirrorctl import --root /data/mirror-site <batch>` |
| `inventory` | 直接核对真实磁盘与 Verdaccio 存储库存 | `/data/mirror-site/bin/mirrorctl inventory --root /data/mirror-site` |
| `history` | 查看全量或指定 `batch_id` 导入历史 | `/data/mirror-site/bin/mirrorctl history --root /data/mirror-site [batch_id]` |
| `rebuild-index` | 核对双仓库并原子重建 `web/inventory.json` | `/data/mirror-site/bin/mirrorctl rebuild-index --root /data/mirror-site` |

## 5.2 日志与状态定位

- **Nginx 访问与错误日志**：`/data/mirror-site/nginx/logs/access.log`、`/data/mirror-site/nginx/logs/error.log`
- **systemd 模式后端日志**：`journalctl -u mirror-site-pypi.service -u mirror-site-npm.service -u mirror-site-nginx.service -n 100`
- **后台回退模式日志**：`/data/mirror-site/private/{pypi,npm,nginx}.log`
- **批次导入历史**：`/data/mirror-site/private/imports/<batch_id>.json`

## 5.3 常见问题排查

1. **门户提示“尚未生成库存目录或 `/inventory.json` 暂不可用”**
   - 原因：新装实例尚未执行 `rebuild-index`，或 `web/inventory.json` 被误删/损坏。
   - 处置：运行 `/data/mirror-site/bin/mirrorctl rebuild-index --root /data/mirror-site`。此故障不影响客户端通过 `pip`/`npm` 正常下载包。
2. **`mirrorctl status` 显示 `unmanaged` 或 `start` 报端口被占用**
   - 原因：旧 PoC 或其他未知进程仍在占用 `8082`/`18080`/`14873`。
   - 处置：运行 `bash /data/mirror-site/app/scripts/preflight.sh --root /data/mirror-site --require-ports-free` 定位占用 PID 与命令行；确认属旧 PoC 后按第 3 章安全停用。
3. **`npm` 导入报 `unregistered npm attachment`**
   - 原因：上次导入时 Verdaccio 在提交附件后、登记版本前异常退出，导致存储目录残留未登记 `.tgz` 附件。
   - 处置：按 [Phase 3 交接文档](../Spec/2026-12-17-incremental-import-ops/handoff.md) 处置——停止当前实例，核对存储 `package.json` 中确无该版本且该孤立 `.tgz` 的 SHA256 与原批次一致后，将其移入 `private/` 下 `0700` 隔离目录留存，再启动服务并重跑原批次 `import`。
4. **Nginx worker 无法读取门户静态文件（返回 403/404）**
   - 原因：父目录缺少 `o+x` 遍历权限或 `web/` 内文件非 `0644` / 含有符号链接。
   - 处置：确认非符号链接后执行 `chmod 0755 /data/mirror-site/web`、`chmod 0644 /data/mirror-site/web/*`，或重跑 `install.sh` 刷新受控静态资源。
5. **`systemd` 重启/自启测试**
   - 说明：如果当前以无 systemd 权限账号运行 `mirrorctl start`（后台回退模式），SSH 退出后进程仍可保活，但主机重启后不会自启。需联系系统运维执行第 3.2 节完成 unit 注册与 `enable`。
