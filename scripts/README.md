# 工程脚本

此目录用于离线构建、预检和安装脚本。阶段 1 的配置加载与模板渲染入口位于
`mirrorctl.config.load_config` 和 `mirrorctl.templates.render_templates`。

阶段 2 的运行目录初始化入口为 `python3 -m mirrorctl init --config <配置文件>`。
命令使用 Linux 或 WSL2 上的 Python 3.11+ 与 OpenSSL，生成文件和本机导入凭据，保留已有文件。
开发机全栈验证的运行时前置条件见 [测试说明](../tests/README.md)。
