# 3. PoC 切换、systemd 托管与回退方案

> 警告：切换操作须在已批准的维护窗口进行。**正式验收签收前，严禁删除 `/data/mirror-poc/`。**

## 3.1 维护窗口前核对与停用旧 PoC

1. 确认正式版已通过 `install.sh` 落盘至 `/data/mirror-site/`，并核对当前端口占用确实归属 `/data/mirror-poc/`：

```sh
ss -ltnp '( sport = :8082 or sport = :18080 or sport = :14873 )'
```

2. 按 PoC 停用流程（及 `nginx` 如由 PoC 独立拉起）停用旧服务：

```sh
# 停用 PoC 后端（视实机 PoC 部署路径调用）
bash /data/mirror-poc/install-media/mirror-bootstrap-v1/scripts/stop_verdaccio.sh || true
bash /data/mirror-poc/install-media/mirror-bootstrap-v1/scripts/stop_pypiserver.sh || true
# 若旧 8082 Nginx 也是 PoC 独立启动，请核对 PID 属于 PoC 后优雅停止：
# ss -ltnp 'sport = :8082'
```

3. 再次执行只读预检，确认三端口全部释放：

```sh
bash /data/mirror-site/app/scripts/preflight.sh \
  --root /data/mirror-site --require-ports-free
```

## 3.2 注册 systemd 与启用正式版服务

1. 验证 Nginx 配置与 systemd 单元语法：

```sh
/data/nginx/sbin/nginx -t -p /data/mirror-site/nginx/ \
  -c /data/mirror-site/config/nginx.conf \
  -e /data/mirror-site/nginx/logs/error.log
systemd-analyze verify /data/mirror-site/deploy/systemd/*.service
```

2. 安装并启用单元（具备系统权限时）：

```sh
cp /data/mirror-site/deploy/systemd/mirror-site-*.service /etc/systemd/system/
chmod 0644 /etc/systemd/system/mirror-site-*.service
systemctl daemon-reload
systemctl enable mirror-site-pypi.service mirror-site-npm.service mirror-site-nginx.service
```

3. 启动并做状态与健康检查：

```sh
/data/mirror-site/bin/mirrorctl start --root /data/mirror-site --mode systemd
/data/mirror-site/bin/mirrorctl status --root /data/mirror-site --mode systemd
/data/mirror-site/bin/mirrorctl health --root /data/mirror-site
```

4. 确认 Nginx worker 对门户及日志/临时目录具备所需权限且无法读取凭据（以实测 worker 账号验证）：

```sh
master=$(systemctl show -p MainPID --value mirror-site-nginx.service)
worker=$(ps -o user= --ppid "$master" | awk 'NF { print $1; exit }')
echo "Nginx worker=$worker"
runuser -u "$worker" -- test -r /data/mirror-site/web/index.html
runuser -u "$worker" -- test ! -r /data/mirror-site/npm/htpasswd
runuser -u "$worker" -- test ! -r /data/mirror-site/private/npm-import.json
```

## 3.3 导入测试增量包并核验门户与只读边界

```sh
# 1. 导入最小测试增量包并重建门户展示索引
/data/mirror-site/bin/mirrorctl import --root /data/mirror-site --dry-run /data/mirror-install/mirror-test-minimal-v1.0.0.tar.gz
/data/mirror-site/bin/mirrorctl import --root /data/mirror-site /data/mirror-install/mirror-test-minimal-v1.0.0.tar.gz
/data/mirror-site/bin/mirrorctl rebuild-index --root /data/mirror-site

# 2. 如需导入已转换的 PoC 29+92 样本包：
# /data/mirror-site/bin/mirrorctl import --root /data/mirror-site /data/mirror-install/mirror-incremental-poc-20260929.tar.gz
# /data/mirror-site/bin/mirrorctl rebuild-index --root /data/mirror-site

# 3. 验证公开入口、写保护（404 缺包，405 禁止写入）及空缓存客户端冒烟
curl --noproxy '*' -fsS http://10.113.108.211:8082/ >/dev/null
curl --noproxy '*' -fsS http://10.113.108.211:8082/inventory.json | head -n 20
curl --noproxy '*' -sS -o /dev/null -w 'absent pypi=%{http_code}\n' http://10.113.108.211:8082/pypi/simple/mirror-site-absent/
curl --noproxy '*' -sS -o /dev/null -w 'write guard=%{http_code}\n' -X PUT http://10.113.108.211:8082/npm/mirror-site-absent
bash /data/mirror-site/app/scripts/verify_deployment.sh --root /data/mirror-site --smoke-client
```

## 3.4 异常回退至 PoC 步骤

若切换期间发现严重异常需立即恢复原 PoC 服务：

1. 停止 MirrorSite 服务并确认端口已释放：

```sh
/data/mirror-site/bin/mirrorctl stop --root /data/mirror-site
ss -ltnp '( sport = :8082 or sport = :18080 or sport = :14873 )'
```

2. 如有需要禁用正式版开机自启：

```sh
systemctl disable mirror-site-pypi.service mirror-site-npm.service mirror-site-nginx.service
```

3. 重新拉起保留在 `/data/mirror-poc/` 的 PoC 服务（及其原 Nginx 8082 配置）并做基本访问确认；`/data/mirror-site/` 保持原地留存供后续排查，无需销毁已导入数据。
