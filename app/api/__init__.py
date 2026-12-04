"""API 路由子包。

按业务域拆分：
- `auth`：登录与用户管理；
- `clusters`：集群接入与连接测试；
- `threads`：会话、运行、SSE、审批与取消；
- `artifacts`：产物下载；
- `audit`：审计查询；
- `skills`：故障 SOP 管理；
- `memory`：按用户/集群隔离的 Memory；
- `system`：健康检查与公开配置。
"""
