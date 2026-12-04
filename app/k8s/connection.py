"""kubeconfig 加载、K8s 客户端缓存与连接健康检查。

设计要点：
- 每个集群使用独立的 `client.Configuration` 和 `ApiClient`，绝不修改全局 kubeconfig；
- DynamicClient 用于所有资源发现，天然支持不同 API 版本和 CRD；
- 客户端按 cluster_id 缓存，集群配置更新后通过 `invalidate()` 失效；
- 版本信息兼容 Kubernetes Python client 的 camelCase/snake_case 两种字段风格。
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from kubernetes import client as k8s_client
from kubernetes.config.kube_config import KubeConfigLoader
from kubernetes.dynamic import DynamicClient
from sqlalchemy import select

from app.config import Settings
from app.db import Database
from app.k8s.versioning import parse_minor, support_level, version_warning
from app.models import Cluster
from app.security import KubeconfigCipher


class ClusterConnectionError(RuntimeError):
    """集群连接/解析失败，携带稳定错误码供 API 返回。"""

    def __init__(self, message: str, *, code: str = "CONNECTION_ERROR", detail: Any = None):
        """保存错误码和可选详情，供 API/工具层原样返回。"""
        super().__init__(message)
        self.code = code
        self.detail = detail


@dataclass
class ClusterSnapshot:
    """从数据库读取的集群配置快照，避免在缓存逻辑中持有 ORM 对象。"""

    id: int
    name: str
    environment: str
    context_name: str | None
    kubeconfig_json: str
    read_only: bool
    allowed_namespaces: list[str]
    protected_namespaces: list[str]
    updated_at: datetime | None
    status: str


@dataclass
class K8sClusterClient:
    """一个集群的连接资源集合。"""

    cluster_id: int
    name: str
    environment: str
    configuration: k8s_client.Configuration
    api_client: k8s_client.ApiClient
    dynamic: DynamicClient
    version_info: dict[str, Any]
    minor: int | None
    api_server: str

    @property
    def core(self) -> k8s_client.CoreV1Api:
        """CoreV1 API（Pod/Service/Node/Event/日志等）。"""
        return k8s_client.CoreV1Api(self.api_client)

    @property
    def apps(self) -> k8s_client.AppsV1Api:
        """AppsV1 API（Deployment/StatefulSet/DaemonSet 等）。"""
        return k8s_client.AppsV1Api(self.api_client)

    @property
    def custom(self) -> k8s_client.CustomObjectsApi:
        """CustomObjects API（metrics.k8s.io、CRD 等）。"""
        return k8s_client.CustomObjectsApi(self.api_client)

    def close(self) -> None:
        """关闭底层 HTTP 连接池；异常忽略，避免影响应用关闭。"""
        try:
            self.api_client.close()
        except Exception:
            pass


def load_kubeconfig(
    kubeconfig: dict[str, Any], context_name: str | None = None
) -> tuple[k8s_client.Configuration, str | None, str]:
    """把 kubeconfig 加载到一个隔离的 Configuration。

    不使用 `load_kube_config()` 的全局配置模式，避免多集群互相覆盖。
    返回：(configuration, 实际使用的 context, API Server 地址)。
    """
    if not isinstance(kubeconfig, dict):
        raise ClusterConnectionError("kubeconfig 必须是对象")
    contexts = kubeconfig.get("contexts") or []
    available = [item.get("name") for item in contexts if isinstance(item, dict)]
    selected = context_name or kubeconfig.get("current-context")
    if not selected:
        raise ClusterConnectionError("kubeconfig 缺少 current-context，且未指定 context")
    if available and selected not in available:
        raise ClusterConnectionError(
            f"context {selected!r} 不存在；可用 context: {', '.join(str(x) for x in available)}"
        )
    configuration = k8s_client.Configuration()
    try:
        loader = KubeConfigLoader(config_dict=kubeconfig, active_context=selected)
        loader.load_and_set(configuration)
    except Exception as exc:
        raise ClusterConnectionError(
            f"kubeconfig 解析失败: {exc}", code="INVALID_KUBECONFIG"
        ) from exc
    # 工具可能并发查询多个资源，连接池适当放大
    configuration.connection_pool_maxsize = 20
    return configuration, selected, configuration.host


def build_cluster_client(
    *,
    cluster_id: int,
    name: str,
    environment: str,
    kubeconfig_json: str,
    context_name: str | None,
) -> K8sClusterClient:
    """根据 kubeconfig 构建客户端，并做版本与 Discovery 检查。"""
    import json

    kubeconfig = json.loads(kubeconfig_json)
    configuration, selected, host = load_kubeconfig(kubeconfig, context_name)
    api_client = k8s_client.ApiClient(configuration=configuration)
    try:
        version_obj = k8s_client.VersionApi(api_client).get_code()
        raw_version = version_obj.to_dict() if hasattr(version_obj, "to_dict") else {}
        # 不同 client 版本可能返回 git_version 或 gitVersion，这里统一成 camelCase
        version_info = {
            "gitVersion": raw_version.get("gitVersion")
            or raw_version.get("git_version")
            or getattr(version_obj, "git_version", None),
            "major": raw_version.get("major") or getattr(version_obj, "major", None),
            "minor": raw_version.get("minor") or getattr(version_obj, "minor", None),
            "platform": raw_version.get("platform") or getattr(version_obj, "platform", None),
            "goVersion": raw_version.get("goVersion")
            or raw_version.get("go_version")
            or getattr(version_obj, "go_version", None),
            "buildDate": raw_version.get("buildDate")
            or raw_version.get("build_date")
            or getattr(version_obj, "build_date", None),
        }
    except Exception as exc:
        api_client.close()
        raise ClusterConnectionError(
            f"无法连接 Kubernetes API Server ({host}): {exc}", code="UNREACHABLE"
        ) from exc

    minor = parse_minor(version_info.get("gitVersion"))
    # 低于 1.20 直接拒绝，避免后续 API 兼容性不可控
    if minor is not None and minor < 20:
        api_client.close()
        raise ClusterConnectionError(
            f"Kubernetes {version_info.get('gitVersion')} 低于最低支持版本 1.20",
            code="UNSUPPORTED_VERSION",
        )

    try:
        dynamic = DynamicClient(api_client)
        # 主动触发一次 Discovery：凭证错误、API 不可达会在建立连接时暴露
        dynamic.resources.search(kind="Pod", api_version="v1")
    except Exception as exc:
        api_client.close()
        raise ClusterConnectionError(
            f"Kubernetes Discovery 失败: {exc}", code="DISCOVERY_FAILED"
        ) from exc

    return K8sClusterClient(
        cluster_id=cluster_id,
        name=name,
        environment=environment,
        configuration=configuration,
        api_client=api_client,
        dynamic=dynamic,
        version_info=version_info,
        minor=minor,
        api_server=host,
    )


def check_connection(
    *,
    kubeconfig: dict[str, Any],
    context_name: str | None,
    cluster_id: int = 0,
    name: str = "test",
    environment: str = "dev",
) -> dict[str, Any]:
    """连接测试：版本、节点数、metrics-server 可用性。

    节点/指标查询可能因 RBAC 失败，但这不代表连接不可用；
    这类情况会放入 `warnings`，而不是让整个测试失败。
    """
    import json

    client = build_cluster_client(
        cluster_id=cluster_id,
        name=name,
        environment=environment,
        kubeconfig_json=json.dumps(kubeconfig),
        context_name=context_name,
    )
    try:
        node_count = None
        warnings: list[str] = []
        try:
            nodes = k8s_client.CoreV1Api(client.api_client).list_node(limit=500)
            node_count = len(nodes.items or [])
        except Exception as exc:
            warnings.append(f"无法列出节点（可能缺少 RBAC）: {exc}")

        metrics_available = False
        try:
            k8s_client.CustomObjectsApi(client.api_client).list_cluster_custom_object(
                group="metrics.k8s.io", version="v1beta1", plural="nodes"
            )
            metrics_available = True
        except Exception:
            metrics_available = False

        minor = client.minor
        return {
            "ok": True,
            "api_server": client.api_server,
            "version": client.version_info.get("gitVersion"),
            "minor": minor,
            "support_level": support_level(minor),
            "warning": version_warning(minor),
            "warnings": warnings,
            "node_count": node_count,
            "metrics_available": metrics_available,
        }
    finally:
        client.close()


class K8sClientManager:
    """按集群 ID 缓存 K8s 客户端（线程安全）。"""

    def __init__(self, db: Database, cipher: KubeconfigCipher, settings: Settings) -> None:
        """注入数据库、kubeconfig 解密器与配置。"""
        self._db = db
        self._cipher = cipher
        self._settings = settings
        # cluster_id -> (集群更新时间, 客户端)；更新时间用于判断配置是否变化
        self._cache: dict[int, tuple[datetime | None, K8sClusterClient]] = {}
        self._lock = threading.RLock()

    def _snapshot(self, cluster_id: int) -> ClusterSnapshot:
        """读取集群配置并解密 kubeconfig。"""
        with self._db.session() as session:
            cluster = session.scalar(select(Cluster).where(Cluster.id == cluster_id))
            if cluster is None:
                raise ClusterConnectionError(f"集群 {cluster_id} 不存在", code="NOT_FOUND")
            return ClusterSnapshot(
                id=cluster.id,
                name=cluster.name,
                environment=cluster.environment,
                context_name=cluster.context_name,
                kubeconfig_json=self._cipher.decrypt(cluster.kubeconfig_encrypted),
                read_only=cluster.read_only,
                allowed_namespaces=list(cluster.allowed_namespaces or []),
                protected_namespaces=list(cluster.protected_namespaces or []),
                updated_at=cluster.updated_at,
                status=cluster.status,
            )

    def get(self, cluster_id: int) -> K8sClusterClient:
        """获取（或创建）集群客户端。

        缓存命中条件：集群 `updated_at` 未变化。
        配置更新后调用 `invalidate()` 或等待时间戳变化即可重建。
        """
        with self._lock:
            snapshot = self._snapshot(cluster_id)
            cached = self._cache.get(cluster_id)
            if cached and cached[0] == snapshot.updated_at:
                return cached[1]
            if cached:
                cached[1].close()
            client = build_cluster_client(
                cluster_id=snapshot.id,
                name=snapshot.name,
                environment=snapshot.environment,
                kubeconfig_json=snapshot.kubeconfig_json,
                context_name=snapshot.context_name,
            )
            self._cache[cluster_id] = (snapshot.updated_at, client)
            return client

    async def aget(self, cluster_id: int) -> K8sClusterClient:
        """异步获取客户端：把阻塞的建连/Discovery 放到线程池。"""
        return await asyncio.to_thread(self.get, cluster_id)

    def invalidate(self, cluster_id: int) -> None:
        """清除指定集群的缓存客户端。"""
        with self._lock:
            cached = self._cache.pop(cluster_id, None)
            if cached:
                cached[1].close()

    def close_all(self) -> None:
        """关闭所有缓存客户端（应用退出时调用）。"""
        with self._lock:
            for _, client in self._cache.values():
                client.close()
            self._cache.clear()


def k8s_error_payload(exc: Exception) -> dict[str, Any]:
    """把 Kubernetes/HTTP 异常转换为稳定、可操作的错误结构。"""
    status = getattr(exc, "status", None)
    reason = getattr(exc, "reason", None)
    body = getattr(exc, "body", None)
    message = str(exc)
    code_map = {
        400: ("BAD_REQUEST", "请求参数不合法"),
        401: ("UNAUTHORIZED", "认证失败，请检查 kubeconfig 凭证"),
        403: ("FORBIDDEN", "当前身份无权执行该操作，请检查 RBAC 与命名空间白名单"),
        404: ("NOT_FOUND", "资源或 API 不存在"),
        409: ("CONFLICT", "资源版本冲突或已存在，请刷新后重试"),
        422: ("INVALID", "Kubernetes 校验失败，请检查资源定义"),
        429: ("RATE_LIMITED", "请求过于频繁，请稍后重试"),
    }
    code, hint = code_map.get(status, ("K8S_ERROR", "Kubernetes API 调用失败"))
    # Kubernetes 异常 body 通常是 JSON，优先提取其中的 message
    if isinstance(body, (bytes, str)):
        try:
            import json

            parsed = json.loads(body)
            message = parsed.get("message", message)
        except Exception:
            pass
    return {
        "ok": False,
        "error_code": code,
        "http_status": status,
        "reason": reason,
        "message": message,
        "hint": hint,
        "retryable": status in (429, 500, 502, 503, 504),
    }


def utcnow() -> datetime:
    """当前 UTC 时间（保留给外部调用）。"""
    return datetime.now(timezone.utc)
