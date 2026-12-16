# 开发机测试

从源码根目录运行。运行态初始化和进程联调使用 Linux 或 WSL2，需要 Python 3.11+ 和 OpenSSL 命令。

```sh
python3 -m unittest -v tests.test_scaffold tests.test_instance
```

合并前运行全部测试。联调基线为 Nginx 1.28.0、Node.js 22.23.3 自带的 npm 客户端、
Verdaccio 6.10.4，以及包含 pip 和 pypiserver 2.4.2 的离线 wheelhouse。PoC wheelhouse 可用于
Python 3.11 或 3.12。使用 Python 3.13 及以上版本联调时，另备包含 `legacy-cgi` 的匹配 wheelhouse。

| 环境变量 | 用途 | 默认查找位置 |
| --- | --- | --- |
| `MIRRORSITE_NGINX` | Nginx 可执行文件 | PATH |
| `MIRRORSITE_NODE` | Node 可执行文件 | PoC 的 `dist/.build-tools/node/bin/node`，其次是 PATH |
| `MIRRORSITE_NPM_CLI` | npm 的 `npm-cli.js` | PoC 的 `dist/.build-tools/node/lib/node_modules/npm/bin/npm-cli.js`，其次是 PATH |
| `MIRRORSITE_VERDACCIO` | Verdaccio 的 `bin/verdaccio` | PoC 的 `dist/.local-test/app/node_modules/verdaccio/bin/verdaccio`，其次是 PATH |
| `MIRRORSITE_WHEELHOUSE` | pip、pypiserver 及其依赖的 wheel 目录 | PoC 的 `dist/mirror-bootstrap-v1/pypiserver/wheelhouse` |

PoC 查找位置相对于源码目录旁的 `../Mirror-PoC/`。也可直接指定已备好的开发机运行时。
缺少组件时，全量测试会报告对应环境变量并失败。
Phase 3 增量校验测试同样需要在测试解释器中提供 `packaging 26.3`，并使用相邻
PoC 的 `dist/mirror-test-packages-20260929.tar.gz` 和同名 `.sha256` 完成真实转换与导入。
使用已有私有虚拟环境，或在源码根目录把离线 wheel 加入 `PYTHONPATH`：

```sh
export PYTHONPATH="$PWD/../Mirror-PoC/dist/mirror-bootstrap-v1/pypiserver/wheelhouse/packaging-26.3-py3-none-any.whl${PYTHONPATH:+:$PYTHONPATH}"
python3 -m unittest discover -s tests -t . -v
```

支持非特权用户命名空间的开发机可以在仅有回环网卡的环境中复验。先在当前 shell
导出需要覆盖的运行时环境变量，再执行：

```sh
unshare --user --map-current-user --net --keep-caps sh -c '
  ip link set lo up
  python3 -m unittest discover -s tests -t . -v
'
```

联调会创建独立的实例、空缓存、测试包和本地端口，使用生成的 unit 参数启动真实进程，
结束后关闭进程并清理临时目录。可信运行时和离线 wheelhouse 由调用方预先准备。
Phase 3 使用 Linux pidfd 在独立进程中验证后台托管和监听归属。systemd 单元匹配及启停顺序
在开发机使用受控替身测试，麒麟实机测试另行执行。
Phase 4 补充验证门户 ES5/IE 11 语法与无外链合规、双模式离线打包器、只读 `preflight.sh`、
断点续装/非破坏 `install.sh` 及 `verify_deployment.sh` 隔离客户端冒烟（`test_portal`、
`test_release_and_install`）。
