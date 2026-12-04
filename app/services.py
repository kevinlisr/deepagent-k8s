"""工具与 API 共用的服务注册表。

Agent 工具函数无法直接拿到 FastAPI 的 `request.app.state`，
因此应用启动时把数据库、K8s 客户端管理器、审计、产物、策略等对象
注册到一个进程级单例中，工具通过 `get_services()` 获取。

注意：这是单进程 MVP 的简化设计；多进程部署时每个 worker
仍会各自初始化一份服务，数据库和 Store 需支持并发访问。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.agent.policies import PolicyEngine
from app.artifacts import ArtifactService
from app.audit import AuditService
from app.config import Settings
from app.db import Database
from app.k8s.connection import K8sClientManager
from app.security import KubeconfigCipher


@dataclass
class Services:
    """一组应用级依赖。"""

    settings: Settings  # 运行时配置
    db: Database  # 业务数据库
    cipher: KubeconfigCipher  # kubeconfig 加解密器
    manager: K8sClientManager  # K8s 客户端缓存与连接管理
    artifacts: ArtifactService  # 产物存取
    audit: AuditService  # 审计写入
    policy: PolicyEngine  # 确定性安全策略


_services: Services | None = None


def configure_services(services: Services) -> None:
    """应用启动时注册服务；测试中也可用独立应用覆盖。"""
    global _services
    _services = services


def get_services() -> Services:
    """获取服务单例；未初始化时明确报错，避免工具在无依赖情况下运行。"""
    if _services is None:
        raise RuntimeError("服务尚未初始化")
    return _services
