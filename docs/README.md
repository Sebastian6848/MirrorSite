# MirrorSite V1.0 交付与运维文档

本目录面向镜像站管理员、系统运维及内网开发用户，覆盖 MirrorSite V1.0 从外网打包、麒麟 V10 ARM64 实机预检部署、PoC 切换与回退、增量导入到客户端使用的完整流程。

## 文档导航

1. [01-prerequisites-and-architecture.md](01-prerequisites-and-architecture.md) — 目标服务器前置条件、目录结构、权限边界与安全红线
2. [02-deployment-and-upgrade.md](02-deployment-and-upgrade.md) — 外网构建发行包、U 盘校验、只读预检、首次部署、断点续装与非破坏重装
3. [03-poc-cutover-and-rollback.md](03-poc-cutover-and-rollback.md) — 维护窗口 PoC 停用切换、systemd 启用、健康验收与回退方案
4. [04-incremental-packages.md](04-incremental-packages.md) — V1 增量包格式、最小测试包、PoC 样本转换、导入重试与门户索引重建
5. [05-operations-and-troubleshooting.md](05-operations-and-troubleshooting.md) — `mirrorctl` 日常运维、服务托管、日志定位与常见故障排查
6. [06-client-guide-and-limitations.md](06-client-guide-and-limitations.md) — 内网开发者使用说明（Linux / Win7）、缺包反馈流程与已知限制
