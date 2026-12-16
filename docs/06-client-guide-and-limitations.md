# 6. 内网开发者使用指南与已知限制

## 6.1 访问 Web 门户

在公司内网浏览器打开 `http://10.113.108.211:8082/`（以实际部署入口为准）：
- 首页展示当前已收录的包项目数、版本数与文件数；
- 在搜索框输入包名（支持根包、传递依赖及 `@scope/name` 命名空间包）即可检索版本清单并一键复制对应安装命令；
- 在 HTTP 环境下若浏览器限制自动复制，门户会自动为您选中命令文本，按 `Ctrl+C` 复制即可。

## 6.2 Python (`pip`) 客户端配置

由于内网入口使用 HTTP 明文协议，执行 `pip` 时必须指定 `--trusted-host`：

```sh
# 单次安装示例
pip install --index-url http://10.113.108.211:8082/pypi/simple/ \
  --trusted-host 10.113.108.211 <包名>
```

**Linux / 麒麟永久配置**（写入 `~/.config/pip/pip.conf`）：

```ini
[global]
index-url = http://10.113.108.211:8082/pypi/simple/
trusted-host = 10.113.108.211
```

**Windows / Win7 永久配置**（写入 `%APPDATA%\pip\pip.ini`）：

```ini
[global]
index-url = http://10.113.108.211:8082/pypi/simple/
trusted-host = 10.113.108.211
```

## 6.3 Node.js (`npm`) 客户端配置

```sh
# 单次安装示例（建议附带 --no-audit，默认不传遇 405 也可正常安装）
npm install --registry http://10.113.108.211:8082/npm/ --no-audit <包名>

# 永久配置用户默认源
npm config set registry http://10.113.108.211:8082/npm/
npm config set audit false
```

## 6.4 缺包反馈流程

本镜像站严格离线运行，未收录的包或版本会直接返回本地未找到错误，不会回源公网。  
请按以下格式记录需求并联系镜像站管理员离线补充导入：
1. 仓库类型（PyPI / npm）与完整包名（含 `@scope/`）；
2. 期望版本号或版本范围；
3. 客户端操作系统与运行时版本（如 Win7 x64 / 麒麟 V10 ARM64、Python 版本、Node/npm 版本）。

## 6.5 已知限制与安全边界声明

1. **纯离线无回源**：不自动补齐未导入的包；不提供在线代理。
2. **Python 仅收 Wheel**：V1 不收录 `.tar.gz` / `.zip` 源码包（sdist），依赖包本身是否提供适配客户端 OS/架构/Python 版本的二进制或纯 Python Wheel。
3. **跨平台兼容性责任边界**：镜像站服务端部署于 ARM64，但并不限制客户端平台；客户端能否成功安装取决于仓库是否已备齐对应目标平台的完整依赖链，以及业务锁文件（`package-lock.json` / `requirements.txt`）是否包含硬编码的公网 URL 或包安装期联网编译脚本。
4. **HTTP 传输与校验和语义**：V1 复用内网 `8082` HTTP 入口（不含 HTTPS/TLS）；内部与清单使用的 SHA256/SHA512 校验和用于保证文件与传输完整性，不等同于数字签名来源认证，输入包裹的来源可信性由企业线下合规介质传递流程保证。
