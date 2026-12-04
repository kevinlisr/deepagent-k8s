"""Kubernetes 访问层。

- `connection`：kubeconfig 加载、客户端缓存、连接测试；
- `versioning`：Kind 别名、1.20+ 版本兼容、API 版本选择；
- `ops`：同步 K8s 操作（查询、诊断、变更、Dry-Run、Diff）；
- `redaction`：日志/对象/Secret 脱敏。
"""
