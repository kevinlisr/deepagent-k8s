"""同步 Kubernetes 操作层。

Agent 工具不直接拼 kubectl 命令，而是调用这里的 Python 方法：
- 读操作：列表、详情、事件、日志、metrics、关系、rollout、巡检；
- 写操作：Apply、Patch、删除、扩缩容、重启、回滚、镜像更新、标签/注解；
- 变更前：服务端 Dry-Run、Diff、影响分析；
- 所有返回对象在交给模型前做脱敏。

本层只负责“怎么做”，不负责“能不能做”；权限与风险由 PolicyEngine 判断。
所有方法都是同步阻塞调用，工具层会用 asyncio.to_thread 包装。
"""

from __future__ import annotations

import copy
import difflib
import json
import time
from datetime import datetime, timezone
from typing import Any

import yaml
from kubernetes import client as k8s_client
from kubernetes.dynamic.exceptions import ResourceNotFoundError

from app.k8s.connection import K8sClusterClient
from app.k8s.redaction import redact_obj, sanitize_secret_resource
from app.k8s.versioning import normalize_kind, pick_resource

# 这些字段由服务端管理，Diff 时移除，避免产生无意义差异
SERVER_MANAGED_FIELDS = {
    "status",
    "resourceVersion",
    "uid",
    "creationTimestamp",
    "generation",
    "managedFields",
    "selfLink",
}


class OpsError(RuntimeError):
    """K8s 操作失败，携带稳定错误码和修复提示。"""

    def __init__(self, message: str, *, code: str = "OPS_ERROR", hint: str | None = None):
        """保存错误码与修复提示。"""
        super().__init__(message)
        self.code = code
        self.hint = hint


def _obj_to_dict(obj: Any) -> dict:
    """把动态/强类型 K8s 对象转换为 camelCase 字典。

    强类型模型的 `to_dict()` 输出 snake_case，而 Kubernetes API 的
    wire format 是 camelCase；`sanitize_for_serialization()` 会正确转换，
    也顺便处理 datetime 等不可 JSON 序列化的类型。
    """
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    try:
        serialized = k8s_client.ApiClient().sanitize_for_serialization(obj)
        if isinstance(serialized, dict):
            return serialized
    except Exception:
        pass
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    return {}


def _metadata(obj: dict) -> dict:
    """安全获取 metadata。"""
    return obj.get("metadata", {}) or {}


def _labels(obj: dict) -> dict:
    """安全获取 labels。"""
    return _metadata(obj).get("labels", {}) or {}


def _age(created: str | None) -> str | None:
    """把 creationTimestamp 转换为 `5m`/`3h`/`2d` 形式的年龄。"""
    if not created:
        return None
    try:
        dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
        seconds = int((datetime.now(timezone.utc) - dt).total_seconds())
        if seconds < 3600:
            return f"{seconds // 60}m"
        if seconds < 86400:
            return f"{seconds // 3600}h"
        return f"{seconds // 86400}d"
    except Exception:
        return None


def _container_summary(pod: dict) -> dict:
    """提取 Pod 诊断最常用的状态：phase、容器状态、重启次数、Conditions。"""
    status = pod.get("status", {}) or {}
    statuses = status.get("containerStatuses") or []
    containers = []
    restarts = 0
    for item in statuses:
        restarts += int(item.get("restartCount") or 0)
        state = item.get("state") or {}
        # state 只会有一个键：running / waiting / terminated
        state_name = next(iter(state.keys()), "unknown")
        detail = state.get(state_name) or {}
        containers.append(
            {
                "name": item.get("name"),
                "ready": item.get("ready"),
                "restartCount": item.get("restartCount"),
                "state": state_name,
                "reason": detail.get("reason"),
                "image": item.get("image"),
            }
        )
    return {
        "phase": status.get("phase"),
        "podIP": status.get("podIP"),
        "nodeName": pod.get("spec", {}).get("nodeName"),
        "qosClass": status.get("qosClass"),
        "restarts": restarts,
        "containers": containers,
        "conditions": [
            {
                "type": c.get("type"),
                "status": c.get("status"),
                "reason": c.get("reason"),
                "message": c.get("message"),
            }
            for c in status.get("conditions", [])
        ],
    }


def _workload_summary(obj: dict) -> dict:
    """提取 Deployment/StatefulSet/DaemonSet/ReplicaSet 的副本与 Conditions。"""
    spec = obj.get("spec", {}) or {}
    status = obj.get("status", {}) or {}
    return {
        "replicas": spec.get("replicas"),
        "readyReplicas": status.get("readyReplicas", 0),
        "updatedReplicas": status.get("updatedReplicas", 0),
        "availableReplicas": status.get("availableReplicas", 0),
        "unavailableReplicas": status.get("unavailableReplicas", 0),
        "conditions": [
            {
                "type": c.get("type"),
                "status": c.get("status"),
                "reason": c.get("reason"),
                "message": c.get("message"),
            }
            for c in status.get("conditions", [])
        ],
    }


def summarize_resource(obj: dict) -> dict:
    """把完整 K8s 对象压缩成适合模型阅读的摘要。

    不同类型的资源提取不同字段；完整对象仍可通过 get_resource 获取。
    所有摘要最后再经过一次 redact_obj 脱敏。
    """
    kind = obj.get("kind", "")
    meta = _metadata(obj)
    summary: dict[str, Any] = {
        "kind": kind,
        "apiVersion": obj.get("apiVersion"),
        "name": meta.get("name"),
        "namespace": meta.get("namespace"),
        "age": _age(meta.get("creationTimestamp")),
        "labels": _labels(obj),
    }
    if kind == "Pod":
        summary.update(_container_summary(obj))
        summary["ownerReferences"] = meta.get("ownerReferences", [])
    elif kind in {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"}:
        summary.update(_workload_summary(obj))
        summary["selector"] = (obj.get("spec", {}) or {}).get("selector")
    elif kind == "Service":
        summary.update(
            {
                "type": (obj.get("spec", {}) or {}).get("type"),
                "clusterIP": (obj.get("spec", {}) or {}).get("clusterIP"),
                "selector": (obj.get("spec", {}) or {}).get("selector"),
                "ports": (obj.get("spec", {}) or {}).get("ports"),
            }
        )
    elif kind == "Node":
        conditions = {
            c.get("type"): c.get("status")
            for c in (obj.get("status", {}) or {}).get("conditions", [])
        }
        summary.update(
            {
                "conditions": conditions,
                "unschedulable": (obj.get("spec", {}) or {}).get("unschedulable"),
                "capacity": (obj.get("status", {}) or {}).get("capacity"),
                "allocatable": (obj.get("status", {}) or {}).get("allocatable"),
            }
        )
    elif kind == "Event":
        summary.update(
            {
                "type": obj.get("type"),
                "reason": obj.get("reason"),
                "message": obj.get("message"),
                "count": obj.get("count"),
                "lastTimestamp": obj.get("lastTimestamp") or obj.get("eventTime"),
                "involvedObject": obj.get("involvedObject"),
            }
        )
    elif kind == "PersistentVolumeClaim":
        summary.update(
            {
                "phase": (obj.get("status", {}) or {}).get("phase"),
                "storageClass": (obj.get("spec", {}) or {}).get("storageClassName"),
                "volumeName": (obj.get("spec", {}) or {}).get("volumeName"),
                "capacity": (obj.get("status", {}) or {}).get("capacity"),
                "accessModes": (obj.get("spec", {}) or {}).get("accessModes"),
            }
        )
    elif kind == "Ingress":
        summary.update(
            {
                "class": (obj.get("spec", {}) or {}).get("ingressClassName"),
                "rules": (obj.get("spec", {}) or {}).get("rules"),
                "tls": (obj.get("spec", {}) or {}).get("tls"),
            }
        )
    elif kind == "HorizontalPodAutoscaler":
        summary.update(
            {
                "minReplicas": (obj.get("spec", {}) or {}).get("minReplicas"),
                "maxReplicas": (obj.get("spec", {}) or {}).get("maxReplicas"),
                "currentReplicas": (obj.get("status", {}) or {}).get("currentReplicas"),
                "desiredReplicas": (obj.get("status", {}) or {}).get("desiredReplicas"),
                "currentMetrics": (obj.get("status", {}) or {}).get("currentMetrics"),
            }
        )
    else:
        if "status" in obj:
            summary["status"] = obj.get("status")
    return redact_obj(summary)


def _strip_managed(obj: dict) -> dict:
    """移出服务端管理字段和注解，得到适合 Diff 的“期望对象”。"""
    cleaned = copy.deepcopy(obj)
    meta = cleaned.get("metadata", {}) or {}
    for key in SERVER_MANAGED_FIELDS:
        meta.pop(key, None)
    # kubectl 的 last-applied-configuration 等注解会造成噪音
    meta.pop("annotations", None)
    cleaned.pop("status", None)
    cleaned["metadata"] = meta
    return cleaned


def _selector_string(selector: dict | None) -> str | None:
    """把 label selector 对象转换为 `k=v,k2=v2` 字符串。

    Deployment 的 selector 通常是 `{"matchLabels": {...}}`；
    Service 的 selector 直接是 `{...}`。
    """
    if not selector:
        return None
    if "matchLabels" in selector:
        selector = selector.get("matchLabels") or {}
    return ",".join(f"{k}={v}" for k, v in selector.items())


def parse_manifests(text: str) -> list[dict]:
    """解析多文档 YAML 并做最小校验（apiVersion/kind/metadata.name）。"""
    try:
        docs = [doc for doc in yaml.safe_load_all(text) if doc]
    except yaml.YAMLError as exc:
        raise OpsError(f"YAML 解析失败: {exc}", code="INVALID_YAML") from exc
    if not docs:
        raise OpsError("清单为空", code="INVALID_MANIFEST")
    for doc in docs:
        if not isinstance(doc, dict):
            raise OpsError("清单必须是 YAML 对象", code="INVALID_MANIFEST")
        if not doc.get("apiVersion") or not doc.get("kind"):
            raise OpsError("清单缺少 apiVersion 或 kind", code="INVALID_MANIFEST")
        if not (doc.get("metadata") or {}).get("name"):
            raise OpsError("清单缺少 metadata.name", code="INVALID_MANIFEST")
    return docs


class K8sOps:
    """基于 DynamicClient 的 Kubernetes 操作集合。

    每个 K8sOps 实例绑定一个集群客户端，并缓存 Discovery 结果，
    避免同一轮对话中反复查询 API 资源。
    """

    def __init__(self, client: K8sClusterClient, *, max_log_lines: int = 2000):
        """绑定集群客户端并初始化 Discovery 缓存。"""
        self.client = client
        self.max_log_lines = max_log_lines
        # 缓存 (Kind, apiVersion) → Resource，减少 Discovery 开销
        self._resource_cache: dict[tuple[str, str | None], Any] = {}

    # ---------- Discovery / 集群信息 ----------
    def resolve_resource(self, kind: str, api_version: str | None = None):
        """通过 Discovery 找到 Kind 对应的 Resource 对象。

        - 优先使用传入的 apiVersion；
        - 如果该版本在集群中不存在（例如 1.20 上的 autoscaling/v2），
          回退到 Discovery 返回的兼容版本；
        - 结果按 (Kind, apiVersion) 缓存在当前 K8sOps 实例中。
        """
        normalized = normalize_kind(kind)
        cache_key = (normalized, api_version)
        if cache_key in self._resource_cache:
            return self._resource_cache[cache_key]
        try:
            resources = self.client.dynamic.resources.search(
                kind=normalized, api_version=api_version
            )
            if not resources and api_version:
                # 调用方可能写了比集群更新的 API 版本（如 1.20 的 HPA v2），
                # 这里回退到集群实际提供的版本。
                resources = self.client.dynamic.resources.search(kind=normalized)
        except ResourceNotFoundError as exc:
            raise OpsError(
                f"集群中找不到资源类型 {normalized}",
                code="RESOURCE_KIND_NOT_FOUND",
                hint="请使用 k8s_cluster_info 或 discovery 确认资源类型",
            ) from exc
        except Exception as exc:
            raise OpsError(f"资源发现失败: {exc}", code="DISCOVERY_FAILED") from exc
        resource = pick_resource(resources, normalized)
        if resource is None:
            raise OpsError(
                f"集群中找不到资源类型 {normalized}",
                code="RESOURCE_KIND_NOT_FOUND",
                hint="该资源可能是 CRD，请确认已安装并可通过 Discovery 发现",
            )
        self._resource_cache[cache_key] = resource
        return resource

    def cluster_info(self) -> dict:
        """返回集群版本、节点概览和 metrics-server 可用性。"""
        version = self.client.version_info
        nodes_summary: list[dict] = []
        try:
            nodes = self.client.core.list_node(limit=500)
            for node in nodes.items or []:
                data = _obj_to_dict(node)
                nodes_summary.append(
                    {
                        "name": _metadata(data).get("name"),
                        "ready": next(
                            (
                                c.get("status")
                                for c in (data.get("status", {}) or {}).get("conditions", [])
                                if c.get("type") == "Ready"
                            ),
                            None,
                        ),
                        "unschedulable": (data.get("spec", {}) or {}).get("unschedulable"),
                        "version": (data.get("status", {}) or {}).get("nodeInfo", {}).get(
                            "kubeletVersion"
                        ),
                    }
                )
        except Exception as exc:
            # 节点列表可能因 RBAC 失败；不影响返回集群版本
            nodes_summary = [{"error": f"无法列出节点: {exc}"}]
        metrics_available = False
        try:
            self.client.custom.list_cluster_custom_object(
                group="metrics.k8s.io", version="v1beta1", plural="nodes"
            )
            metrics_available = True
        except Exception:
            metrics_available = False
        return {
            "cluster": self.client.name,
            "environment": self.client.environment,
            "api_server": self.client.api_server,
            "version": version.get("gitVersion"),
            "minor": self.client.minor,
            "platform": version.get("platform"),
            "node_count": len([n for n in nodes_summary if n.get("name")]),
            "nodes": nodes_summary,
            "metrics_available": metrics_available,
        }

    # ---------- 只读操作 ----------
    def list_resources(
        self,
        kind: str,
        namespace: str | None = None,
        label_selector: str | None = None,
        field_selector: str | None = None,
        limit: int = 100,
    ) -> dict:
        """列出资源并返回摘要列表。

        namespace 为空时，对于命名空间资源会查询所有命名空间；
        Secret 会走专用脱敏，只返回键名。
        """
        resource = self.resolve_resource(kind)
        limit = max(1, min(int(limit or 100), 500))
        kwargs: dict[str, Any] = {"limit": limit}
        if label_selector:
            kwargs["label_selector"] = label_selector
        if field_selector:
            kwargs["field_selector"] = field_selector
        if resource.namespaced:
            kwargs["namespace"] = namespace or None
        elif namespace:
            kwargs["namespace"] = namespace
        result = self.client.dynamic.get(resource, **kwargs)
        data = _obj_to_dict(result)
        items = data.get("items", []) or []
        summarized = []
        for item in items[:limit]:
            if resource.kind == "Secret":
                summarized.append(sanitize_secret_resource(item))
            else:
                summarized.append(summarize_resource(item))
        return {
            "kind": resource.kind,
            "api_version": resource.group_version,
            "namespace": namespace,
            "count": len(items),
            "returned": len(summarized),
            "items": summarized,
            "truncated": len(items) >= limit,
        }

    def get_resource(self, kind: str, name: str, namespace: str | None = None) -> dict:
        """获取单个资源的完整对象（脱敏后）。"""
        resource = self.resolve_resource(kind)
        if resource.namespaced and not namespace:
            raise OpsError(
                f"{resource.kind} 是命名空间资源，必须提供 namespace",
                code="NAMESPACE_REQUIRED",
            )
        obj = self.client.dynamic.get(
            resource, name=name, namespace=namespace if resource.namespaced else None
        )
        data = _obj_to_dict(obj)
        if resource.kind == "Secret":
            return sanitize_secret_resource(data)
        return redact_obj(data)

    def describe_resource(self, kind: str, name: str, namespace: str | None = None) -> dict:
        """结构化描述：摘要 + 最近事件 + 关联资源。"""
        resource = self.resolve_resource(kind)
        full = self.get_resource(kind, name, namespace)
        summary = summarize_resource(full)
        events = self.get_events(
            namespace=namespace,
            kind=resource.kind,
            name=name,
            since_minutes=60,
            limit=30,
        )
        result: dict[str, Any] = {
            "kind": resource.kind,
            "api_version": resource.group_version,
            "summary": summary,
            "events": events.get("items", []),
        }
        # 工作负载/Service/Pod/Ingress 额外附带关系图，便于定位上下游
        if resource.kind in {"Deployment", "StatefulSet", "DaemonSet", "Service", "Pod", "Ingress"}:
            try:
                result["related"] = self.relationship(kind, name, namespace)
            except Exception as exc:
                result["related_error"] = str(exc)
        return redact_obj(result)

    def get_events(
        self,
        namespace: str | None = None,
        kind: str | None = None,
        name: str | None = None,
        since_minutes: int = 60,
        limit: int = 100,
    ) -> dict:
        """查询事件，支持按 involvedObject 和最近时间过滤。"""
        resource = self.resolve_resource("Event")
        kwargs: dict[str, Any] = {"limit": max(1, min(int(limit or 100), 500))}
        if namespace:
            kwargs["namespace"] = namespace
        data = _obj_to_dict(self.client.dynamic.get(resource, **kwargs))
        cutoff = datetime.now(timezone.utc).timestamp() - max(1, int(since_minutes or 60)) * 60
        items = []
        for event in data.get("items", []) or []:
            involved = event.get("involvedObject", {}) or {}
            if kind and str(involved.get("kind", "")).lower() != kind.lower():
                continue
            if name and involved.get("name") != name:
                continue
            timestamp = (
                event.get("lastTimestamp")
                or event.get("eventTime")
                or event.get("metadata", {}).get("creationTimestamp")
            )
            if timestamp:
                try:
                    parsed = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
                    if parsed.timestamp() < cutoff:
                        continue
                except Exception:
                    pass
            items.append(summarize_resource(event))
        items.sort(key=lambda x: str(x.get("lastTimestamp") or ""), reverse=True)
        return {
            "count": len(items),
            "items": items[: max(1, min(int(limit or 100), 500))],
        }

    def get_logs(
        self,
        pod: str,
        namespace: str,
        container: str | None = None,
        previous: bool = False,
        tail_lines: int = 200,
        since_seconds: int | None = None,
    ) -> dict:
        """读取 Pod 容器日志。

        container 为空时取第一个容器；previous=True 读取上一轮（用于 CrashLoop）。
        文本内容由工具层落盘并脱敏，这里返回原始文本供调用方处理。
        """
        if not namespace:
            raise OpsError("读取日志必须提供 namespace", code="NAMESPACE_REQUIRED")
        pod_obj = self.client.core.read_namespaced_pod(name=pod, namespace=namespace)
        pod_dict = _obj_to_dict(pod_obj)
        containers = [
            c.get("name")
            for c in (pod_dict.get("spec", {}) or {}).get("containers", [])
        ]
        selected = container or (containers[0] if containers else None)
        if not selected:
            raise OpsError(f"Pod {pod} 没有可读取的容器", code="NO_CONTAINER")
        tail = max(1, min(int(tail_lines or 200), self.max_log_lines))
        kwargs: dict[str, Any] = {
            "name": pod,
            "namespace": namespace,
            "container": selected,
            "previous": previous,
            "tail_lines": tail,
            "timestamps": False,
            "_preload_content": False,
        }
        if since_seconds:
            kwargs["since_seconds"] = int(since_seconds)
        try:
            response = self.client.core.read_namespaced_pod_log(**kwargs)
            content = response.data.decode("utf-8", errors="replace")
        except Exception as exc:
            raise OpsError(
                f"读取 Pod 日志失败: {exc}",
                code="LOG_READ_FAILED",
                hint="如容器已重启，可尝试 previous=true 读取上一轮日志",
            ) from exc
        lines = content.splitlines()
        return {
            "pod": pod,
            "namespace": namespace,
            "container": selected,
            "previous": previous,
            "containers": containers,
            "line_count": len(lines),
            "content": content,
            "truncated": len(lines) >= tail,
        }

    def top(self, resource: str = "pods", namespace: str | None = None) -> dict:
        """查询 metrics-server 的 Pod/Node CPU、内存使用量。

        该 API 是 metrics.k8s.io/v1beta1，需要集群安装 metrics-server；
        未安装或 RBAC 不足时返回 METRICS_UNAVAILABLE。
        """
        resource = (resource or "pods").lower()
        try:
            if resource.startswith("node"):
                data = self.client.custom.list_cluster_custom_object(
                    group="metrics.k8s.io", version="v1beta1", plural="nodes"
                )
                items = [
                    {
                        "name": item.get("metadata", {}).get("name"),
                        "cpu": (item.get("usage") or {}).get("cpu"),
                        "memory": (item.get("usage") or {}).get("memory"),
                    }
                    for item in data.get("items", [])
                ]
                return {"resource": "nodes", "count": len(items), "items": items}
            if namespace:
                data = self.client.custom.list_namespaced_custom_object(
                    group="metrics.k8s.io",
                    version="v1beta1",
                    namespace=namespace,
                    plural="pods",
                )
            else:
                data = self.client.custom.list_cluster_custom_object(
                    group="metrics.k8s.io", version="v1beta1", plural="pods"
                )
            items = []
            for item in data.get("items", []):
                containers = item.get("containers", []) or []
                items.append(
                    {
                        "name": item.get("metadata", {}).get("name"),
                        "namespace": item.get("metadata", {}).get("namespace"),
                        "cpu": _sum_quantity(containers, "cpu"),
                        "memory": _sum_quantity(containers, "memory"),
                    }
                )
            return {
                "resource": "pods",
                "namespace": namespace,
                "count": len(items),
                "items": items,
            }
        except Exception as exc:
            raise OpsError(
                f"无法获取 metrics: {exc}",
                code="METRICS_UNAVAILABLE",
                hint="请确认集群已安装 metrics-server",
            ) from exc

    def relationship(self, kind: str, name: str, namespace: str) -> dict:
        """追踪资源关系。

        支持：
        - Deployment/StatefulSet/DaemonSet → ReplicaSet/Pod；
        - Pod → OwnerReferences + 匹配的 Service；
        - Service → Pod/Endpoints/Ingress；
        - Ingress → 后端 Service/Endpoints。
        """
        resource = self.resolve_resource(kind)
        normalized = resource.kind
        if not namespace:
            raise OpsError("关系追踪必须提供 namespace", code="NAMESPACE_REQUIRED")
        result: dict[str, Any] = {
            "root": {"kind": normalized, "name": name, "namespace": namespace}
        }
        if normalized in {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"}:
            workload = self.get_resource(normalized, name, namespace)
            selector = _selector_string((workload.get("spec") or {}).get("selector"))
            result["workload"] = summarize_resource(workload)
            if normalized == "Deployment":
                result["replicasets"] = self._list_summary(
                    "ReplicaSet", namespace, selector, limit=20
                )
            result["pods"] = self._list_summary("Pod", namespace, selector, limit=50)
            return result
        if normalized == "Pod":
            pod = self.get_resource("Pod", name, namespace)
            meta = pod.get("metadata", {}) or {}
            owners = meta.get("ownerReferences", []) or []
            result["pod"] = summarize_resource(pod)
            result["owners"] = owners
            # 找出 selector 能匹配该 Pod 标签的 Service
            services = self._list_all("Service", namespace, limit=200)
            matching = [
                summarize_resource(svc)
                for svc in services
                if (svc.get("spec", {}) or {}).get("selector")
                and all(
                    _labels(pod).get(k) == v
                    for k, v in ((svc.get("spec", {}) or {}).get("selector") or {}).items()
                )
            ]
            result["matching_services"] = matching[:20]
            return result
        if normalized == "Service":
            service = self.get_resource("Service", name, namespace)
            selector = _selector_string((service.get("spec") or {}).get("selector"))
            result["service"] = summarize_resource(service)
            result["pods"] = self._list_summary("Pod", namespace, selector, limit=50)
            try:
                endpoints = self.get_resource("Endpoints", name, namespace)
                result["endpoints"] = endpoints.get("subsets", [])
            except Exception as exc:
                result["endpoints_error"] = str(exc)
            # 找出引用该 Service 的 Ingress
            ingresses = self._list_all("Ingress", namespace, limit=200)
            result["matching_ingresses"] = [
                summarize_resource(ing)
                for ing in ingresses
                if name in _ingress_backend_services(ing)
            ][:20]
            return result
        if normalized == "Ingress":
            ingress = self.get_resource("Ingress", name, namespace)
            result["ingress"] = summarize_resource(ingress)
            backends = []
            for svc_name in _ingress_backend_services(ingress):
                try:
                    backends.append(
                        {
                            "service": summarize_resource(
                                self.get_resource("Service", svc_name, namespace)
                            ),
                            "endpoints": self.get_resource(
                                "Endpoints", svc_name, namespace
                            ).get("subsets", []),
                        }
                    )
                except Exception as exc:
                    backends.append({"service": svc_name, "error": str(exc)})
            result["backends"] = backends
            return result
        result["resource"] = summarize_resource(self.get_resource(normalized, name, namespace))
        return result

    def _list_all(self, kind: str, namespace: str, limit: int = 100) -> list[dict]:
        """列出完整对象（内部使用，不经过 summarize）。"""
        resource = self.resolve_resource(kind)
        data = _obj_to_dict(
            self.client.dynamic.get(resource, namespace=namespace, limit=limit)
        )
        return data.get("items", []) or []

    def _list_summary(
        self, kind: str, namespace: str, selector: str | None, limit: int = 50
    ) -> list[dict]:
        """按 label selector 列出资源并返回摘要。"""
        resource = self.resolve_resource(kind)
        kwargs: dict[str, Any] = {"namespace": namespace, "limit": limit}
        if selector:
            kwargs["label_selector"] = selector
        data = _obj_to_dict(self.client.dynamic.get(resource, **kwargs))
        return [summarize_resource(item) for item in (data.get("items", []) or [])[:limit]]

    def rollout_status(self, kind: str, name: str, namespace: str) -> dict:
        """查看工作负载发布状态，并列出 Deployment 的历史 revision。"""
        normalized = self.resolve_resource(kind).kind
        workload = self.get_resource(normalized, name, namespace)
        summary = summarize_resource(workload)
        status = workload.get("status", {}) or {}
        spec_replicas = (workload.get("spec", {}) or {}).get("replicas", 0) or 0
        updated = status.get("updatedReplicas", 0) or 0
        ready = status.get("readyReplicas", 0) or 0
        available = status.get("availableReplicas", 0) or 0
        # 只有期望副本、更新副本、Ready、可用副本全部一致才算完成
        complete = spec_replicas == updated == ready == available
        revisions = []
        if normalized == "Deployment":
            selector = _selector_string((workload.get("spec") or {}).get("selector"))
            for rs in self._list_all("ReplicaSet", namespace, limit=200):
                if selector and not _labels_match(rs, selector):
                    continue
                annotations = (rs.get("metadata", {}) or {}).get("annotations", {}) or {}
                revisions.append(
                    {
                        "name": _metadata(rs).get("name"),
                        "revision": annotations.get("deployment.kubernetes.io/revision"),
                        "replicas": (rs.get("spec", {}) or {}).get("replicas"),
                        "readyReplicas": (rs.get("status", {}) or {}).get("readyReplicas", 0),
                        "images": _pod_images(rs),
                    }
                )
        return {
            "kind": normalized,
            "name": name,
            "namespace": namespace,
            "desired": spec_replicas,
            "updated": updated,
            "ready": ready,
            "available": available,
            "complete": complete,
            "summary": summary,
            "revisions": revisions,
        }

    def capacity_check(self, namespace: str, replicas: int | None = None) -> dict:
        """检查命名空间配额和节点可分配资源。

        如果传入 replicas，会与 ResourceQuota 的 pods 上限/剩余量做粗略比较，
        用于变更前的影响分析（不替代 Kubernetes 调度器的最终判断）。
        """
        quotas = []
        try:
            for quota in self._list_all("ResourceQuota", namespace, limit=100):
                quotas.append(
                    {
                        "name": _metadata(quota).get("name"),
                        "hard": (quota.get("status", {}) or {}).get("hard"),
                        "used": (quota.get("status", {}) or {}).get("used"),
                    }
                )
        except Exception as exc:
            quotas.append({"error": str(exc)})
        nodes = []
        try:
            for node in self.client.core.list_node(limit=500).items or []:
                data = _obj_to_dict(node)
                nodes.append(
                    {
                        "name": _metadata(data).get("name"),
                        "allocatable": (data.get("status", {}) or {}).get("allocatable"),
                        "conditions": {
                            c.get("type"): c.get("status")
                            for c in (data.get("status", {}) or {}).get("conditions", [])
                        },
                    }
                )
        except Exception as exc:
            nodes.append({"error": str(exc)})
        result: dict[str, Any] = {"namespace": namespace, "quotas": quotas, "nodes": nodes}
        if replicas is not None:
            for quota in quotas:
                hard_pods = (quota.get("hard") or {}).get("pods")
                used_pods = (quota.get("used") or {}).get("pods")
                try:
                    if hard_pods is not None and int(replicas) > int(hard_pods):
                        result.setdefault("warnings", []).append(
                            f"目标副本数 {replicas} 超过 ResourceQuota {quota.get('name')} 的 pods 上限 {hard_pods}"
                        )
                    if (
                        hard_pods is not None
                        and used_pods is not None
                        and int(replicas) > int(hard_pods) - int(used_pods)
                    ):
                        result.setdefault("warnings", []).append(
                            f"目标副本数 {replicas} 可能超过剩余配额（已用 {used_pods}/{hard_pods}）"
                        )
                except Exception:
                    pass
        return result

    def cluster_health(self, namespace: str | None = None) -> dict:
        """执行一次集群/命名空间健康巡检。

        检查项：
        - 节点 Ready / cordon；
        - Pod 非 Running、未 Ready、重启次数 >= 5；
        - 最近 1 小时的 Warning 事件；
        - PVC 未 Bound；
        - Job Failed=True。

        返回 summary + critical/warnings 分级列表。单项检查失败不会中断整体巡检，
        而是以 warning 形式记录，方便在权限受限的集群上使用。
        """
        issues: list[dict] = []
        summary: dict[str, Any] = {
            "namespace": namespace or "all",
            "node_count": 0,
            "nodes_not_ready": 0,
            "pod_count": 0,
            "pods_not_running": 0,
            "pods_not_ready": 0,
            "high_restart_pods": 0,
            "pending_pvcs": 0,
            "failed_jobs": 0,
            "warning_events": 0,
        }

        # ---- 节点检查 ----
        try:
            node_items = []
            for node in self.client.core.list_node(limit=1000).items or []:
                data = _obj_to_dict(node)
                node_items.append(data)
            summary["node_count"] = len(node_items)
            for node in node_items:
                name = _metadata(node).get("name")
                conditions = {
                    c.get("type"): c.get("status")
                    for c in (node.get("status", {}) or {}).get("conditions", [])
                }
                if conditions.get("Ready") != "True":
                    summary["nodes_not_ready"] += 1
                    issues.append(
                        {
                            "severity": "critical",
                            "type": "NodeNotReady",
                            "resource": f"node/{name}",
                            "message": "节点 Ready 不为 True",
                            "evidence": conditions,
                        }
                    )
                if (node.get("spec", {}) or {}).get("unschedulable"):
                    issues.append(
                        {
                            "severity": "warning",
                            "type": "NodeCordoned",
                            "resource": f"node/{name}",
                            "message": "节点被 cordon",
                        }
                    )
        except Exception as exc:
            issues.append(
                {
                    "severity": "warning",
                    "type": "NodeInspectionFailed",
                    "resource": "nodes",
                    "message": str(exc),
                }
            )

        # ---- Pod 检查 ----
        try:
            pod_resource = self.resolve_resource("Pod")
            data = _obj_to_dict(
                self.client.dynamic.get(
                    pod_resource, namespace=namespace, limit=1000
                )
            )
            pods = data.get("items", []) or []
            summary["pod_count"] = len(pods)
            for pod in pods:
                meta = _metadata(pod)
                status = pod.get("status", {}) or {}
                phase = status.get("phase")
                container_statuses = status.get("containerStatuses") or []
                ready = bool(container_statuses) and all(
                    c.get("ready") for c in container_statuses
                )
                restarts = sum(int(c.get("restartCount") or 0) for c in container_statuses)
                reasons = []
                for container in container_statuses:
                    waiting = (container.get("state") or {}).get("waiting") or {}
                    terminated = (container.get("state") or {}).get("terminated") or {}
                    if waiting.get("reason"):
                        reasons.append(waiting["reason"])
                    if terminated.get("reason"):
                        reasons.append(terminated["reason"])
                    last = (container.get("lastState") or {}).get("terminated") or {}
                    if last.get("reason"):
                        reasons.append(last["reason"])
                key = f"{meta.get('namespace')}/{meta.get('name')}"
                if phase not in {"Running", "Succeeded"}:
                    summary["pods_not_running"] += 1
                    issues.append(
                        {
                            "severity": "critical",
                            "type": "PodNotRunning",
                            "resource": f"pod/{key}",
                            "message": f"Pod phase={phase}",
                            "evidence": sorted(set(reasons))[:5],
                        }
                    )
                elif not ready:
                    summary["pods_not_ready"] += 1
                    issues.append(
                        {
                            "severity": "warning",
                            "type": "PodNotReady",
                            "resource": f"pod/{key}",
                            "message": "Pod 未 Ready",
                            "evidence": sorted(set(reasons))[:5],
                        }
                    )
                if restarts >= 5:
                    summary["high_restart_pods"] += 1
                    issues.append(
                        {
                            "severity": "warning",
                            "type": "PodHighRestarts",
                            "resource": f"pod/{key}",
                            "message": f"重启次数 {restarts}",
                            "evidence": sorted(set(reasons))[:5],
                        }
                    )
        except Exception as exc:
            issues.append(
                {
                    "severity": "warning",
                    "type": "PodInspectionFailed",
                    "resource": "pods",
                    "message": str(exc),
                }
            )

        # ---- Warning 事件检查（最近 1 小时） ----
        try:
            events = self.get_events(
                namespace=namespace, since_minutes=60, limit=200
            ).get("items", [])
            warnings = [event for event in events if event.get("type") == "Warning"]
            summary["warning_events"] = len(warnings)
            for event in warnings[:20]:
                issues.append(
                    {
                        "severity": "warning",
                        "type": "WarningEvent",
                        "resource": f"{event.get('involvedObject', {}).get('kind')}/"
                        f"{event.get('involvedObject', {}).get('name')}",
                        "message": event.get("reason"),
                        "evidence": [event.get("message")],
                    }
                )
        except Exception as exc:
            issues.append(
                {
                    "severity": "warning",
                    "type": "EventInspectionFailed",
                    "resource": "events",
                    "message": str(exc),
                }
            )

        # ---- PVC 检查 ----
        try:
            pvc_resource = self.resolve_resource("PersistentVolumeClaim")
            pvcs = _obj_to_dict(
                self.client.dynamic.get(pvc_resource, namespace=namespace, limit=500)
            ).get("items", []) or []
            for pvc in pvcs:
                phase = (pvc.get("status", {}) or {}).get("phase")
                if phase and phase != "Bound":
                    summary["pending_pvcs"] += 1
                    meta = _metadata(pvc)
                    issues.append(
                        {
                            "severity": "warning",
                            "type": "PvcNotBound",
                            "resource": f"pvc/{meta.get('namespace')}/{meta.get('name')}",
                            "message": f"PVC phase={phase}",
                        }
                    )
        except Exception:
            pass

        # ---- Job 失败检查 ----
        try:
            job_resource = self.resolve_resource("Job")
            jobs = _obj_to_dict(
                self.client.dynamic.get(job_resource, namespace=namespace, limit=500)
            ).get("items", []) or []
            for job in jobs:
                conditions = (job.get("status", {}) or {}).get("conditions") or []
                failed = any(c.get("type") == "Failed" and c.get("status") == "True" for c in conditions)
                if failed:
                    summary["failed_jobs"] += 1
                    meta = _metadata(job)
                    issues.append(
                        {
                            "severity": "warning",
                            "type": "JobFailed",
                            "resource": f"job/{meta.get('namespace')}/{meta.get('name')}",
                            "message": "Job 存在 Failed=True condition",
                        }
                    )
        except Exception:
            pass

        # 严重问题排在前面，方便模型和前端优先展示
        severity_order = {"critical": 0, "warning": 1, "info": 2}
        issues.sort(key=lambda item: severity_order.get(item.get("severity"), 9))
        return {
            "summary": summary,
            "critical": [item for item in issues if item["severity"] == "critical"],
            "warnings": [item for item in issues if item["severity"] == "warning"],
            "issue_count": len(issues),
        }

    # ---------- 校验 / Dry-Run ----------
    def _namespace_for(
        self, resource, manifest: dict, default_namespace: str | None
    ) -> str | None:
        """确定清单最终使用的命名空间。

        优先 metadata.namespace，其次调用方传入的默认 namespace；
        命名空间资源必须至少有一个，否则拒绝。
        """
        namespace = (manifest.get("metadata") or {}).get("namespace") or default_namespace
        if resource.namespaced and not namespace:
            raise OpsError(
                f"{resource.kind} 必须指定 metadata.namespace 或 namespace 参数",
                code="NAMESPACE_REQUIRED",
            )
        return namespace if resource.namespaced else None

    def _dry_run_apply(self, resource, manifest: dict, namespace: str | None) -> dict:
        """执行服务端 Dry-Run，不真正修改集群。

        优先使用 Server-Side Apply；若集群/资源不支持 SSA，
        回退到 replace（已存在）或 create（不存在）的 dry-run。
        同时把 manifest 的 apiVersion 改写为 Discovery 实际选择的版本，
        以兼容 1.20 等旧集群。
        """
        name = (manifest.get("metadata") or {}).get("name")
        body = dict(manifest)
        body["apiVersion"] = resource.group_version
        try:
            result = self.client.dynamic.server_side_apply(
                resource,
                body=body,
                name=name,
                namespace=namespace,
                field_manager="k8sops-agent",
                force_conflicts=False,
                dry_run="All",
            )
            return {"ok": True, "method": "server-side-apply", "result": _obj_to_dict(result)}
        except Exception as ssa_exc:
            # 旧集群可能不支持 apply；尝试 replace 或 create 的 dry-run
            try:
                self.client.dynamic.get(resource, name=name, namespace=namespace)
                result = self.client.dynamic.replace(
                    resource, body=body, name=name, namespace=namespace, dry_run="All"
                )
                return {
                    "ok": True,
                    "method": "replace-fallback",
                    "warning": f"SSA 不可用，已回退到 replace: {ssa_exc}",
                    "result": _obj_to_dict(result),
                }
            except Exception:
                result = self.client.dynamic.create(
                    resource, body=body, namespace=namespace, dry_run="All"
                )
                return {
                    "ok": True,
                    "method": "create-fallback",
                    "warning": f"SSA 不可用，已回退到 create: {ssa_exc}",
                    "result": _obj_to_dict(result),
                }

    def validate_manifests(
        self, manifests: list[dict], default_namespace: str | None = None
    ) -> list[dict]:
        """对每个清单做解析 + 服务端 Dry-Run，返回校验结果。"""
        results = []
        for manifest in manifests:
            resource = self.resolve_resource(manifest.get("kind"), manifest.get("apiVersion"))
            namespace = self._namespace_for(resource, manifest, default_namespace)
            dry = self._dry_run_apply(resource, manifest, namespace)
            results.append(
                {
                    "kind": resource.kind,
                    "api_version": resource.group_version,
                    "name": (manifest.get("metadata") or {}).get("name"),
                    "namespace": namespace,
                    "dry_run": dry,
                }
            )
        return results

    def diff_manifests(
        self, manifests: list[dict], default_namespace: str | None = None
    ) -> list[dict]:
        """生成当前对象与目标清单的 Diff，并给出影响分析。

        - 已存在资源：unified diff；
        - 不存在资源：展示将创建的完整 YAML；
        - 对工作负载/Service/Ingress 额外统计受影响的 Pod、Endpoints 或后端。
        """
        results = []
        for manifest in manifests:
            resource = self.resolve_resource(manifest.get("kind"), manifest.get("apiVersion"))
            namespace = self._namespace_for(resource, manifest, default_namespace)
            name = (manifest.get("metadata") or {}).get("name")
            current = None
            try:
                current = _obj_to_dict(
                    self.client.dynamic.get(resource, name=name, namespace=namespace)
                )
            except Exception:
                current = None
            dry = self._dry_run_apply(resource, manifest, namespace)
            desired = dict(manifest)
            desired["apiVersion"] = resource.group_version
            desired_clean = _strip_managed(desired)
            if current:
                current_clean = _strip_managed(current)
                diff = "\n".join(
                    difflib.unified_diff(
                        yaml.safe_dump(
                            current_clean, sort_keys=True, allow_unicode=True
                        ).splitlines(),
                        yaml.safe_dump(
                            desired_clean, sort_keys=True, allow_unicode=True
                        ).splitlines(),
                        fromfile=f"current/{resource.kind}/{name}",
                        tofile=f"desired/{resource.kind}/{name}",
                        lineterm="",
                    )
                )
                action = "update"
            else:
                diff = yaml.safe_dump(desired_clean, sort_keys=True, allow_unicode=True)
                action = "create"

            # 影响分析：只对已存在资源做关系追踪，避免创建场景产生额外请求
            impact = None
            if current and namespace:
                try:
                    related = self.relationship(resource.kind, name, namespace)
                    if resource.kind in {
                        "Deployment",
                        "StatefulSet",
                        "DaemonSet",
                        "ReplicaSet",
                    }:
                        pods = related.get("pods") or []
                        impact = {
                            "affected_pods": len(pods),
                            "ready_pods": sum(
                                1
                                for pod in pods
                                if pod.get("containers")
                                and all(c.get("ready") for c in pod.get("containers", []))
                            ),
                            "replicasets": len(related.get("replicasets") or []),
                        }
                    elif resource.kind == "Service":
                        impact = {
                            "matching_pods": len(related.get("pods") or []),
                            "endpoints": related.get("endpoints"),
                        }
                    elif resource.kind == "Ingress":
                        impact = {"backends": related.get("backends") or []}
                except Exception as exc:
                    impact = {"error": str(exc)}
            results.append(
                {
                    "kind": resource.kind,
                    "api_version": resource.group_version,
                    "name": name,
                    "namespace": namespace,
                    "action": action,
                    "diff": diff,
                    "impact": impact,
                    "dry_run": dry,
                }
            )
        return results

    # ---------- 写操作 ----------
    def apply_manifests(
        self, manifests: list[dict], default_namespace: str | None = None
    ) -> list[dict]:
        """创建或更新资源。

        每个资源都会先 Dry-Run，再执行 SSA；不支持 SSA 时回退 replace/create。
        已存在资源会保留变更前快照，供工具层写入产物。
        """
        results = []
        for manifest in manifests:
            resource = self.resolve_resource(manifest.get("kind"), manifest.get("apiVersion"))
            namespace = self._namespace_for(resource, manifest, default_namespace)
            name = (manifest.get("metadata") or {}).get("name")
            # 变更前快照：不存在时为 None
            snapshot = None
            try:
                snapshot = _obj_to_dict(
                    self.client.dynamic.get(resource, name=name, namespace=namespace)
                )
            except Exception:
                snapshot = None
            dry = self._dry_run_apply(resource, manifest, namespace)
            body = dict(manifest)
            body["apiVersion"] = resource.group_version
            try:
                result = self.client.dynamic.server_side_apply(
                    resource,
                    body=body,
                    name=name,
                    namespace=namespace,
                    field_manager="k8sops-agent",
                    force_conflicts=False,
                )
                method = "server-side-apply"
            except Exception as ssa_exc:
                if snapshot is not None:
                    result = self.client.dynamic.replace(
                        resource, body=body, name=name, namespace=namespace
                    )
                    method = f"replace-fallback: {ssa_exc}"
                else:
                    result = self.client.dynamic.create(
                        resource, body=body, namespace=namespace
                    )
                    method = f"create-fallback: {ssa_exc}"
            actual = _obj_to_dict(result)
            results.append(
                {
                    "kind": resource.kind,
                    "api_version": resource.group_version,
                    "name": name,
                    "namespace": namespace,
                    "action": "updated" if snapshot else "created",
                    "method": method,
                    "snapshot": snapshot,
                    "result": summarize_resource(actual),
                    "dry_run": dry,
                }
            )
        return results

    def patch_resource(
        self,
        kind: str,
        name: str,
        namespace: str | None,
        patch: dict,
        patch_type: str = "merge",
    ) -> dict:
        """使用 merge/strategic/json patch 修改资源。"""
        resource = self.resolve_resource(kind)
        if resource.namespaced and not namespace:
            raise OpsError("命名空间资源必须提供 namespace", code="NAMESPACE_REQUIRED")
        content_types = {
            "merge": "application/merge-patch+json",
            "strategic": "application/strategic-merge-patch+json",
            "json": "application/json-patch+json",
        }
        content_type = content_types.get((patch_type or "merge").lower())
        if not content_type:
            raise OpsError(
                "patch_type 必须是 merge/strategic/json", code="INVALID_PATCH_TYPE"
            )
        result = self.client.dynamic.patch(
            resource,
            body=patch,
            name=name,
            namespace=namespace if resource.namespaced else None,
            content_type=content_type,
        )
        return {
            "kind": resource.kind,
            "name": name,
            "namespace": namespace,
            "result": summarize_resource(_obj_to_dict(result)),
        }

    def delete_resource(
        self,
        kind: str,
        name: str,
        namespace: str | None,
        propagation_policy: str = "Background",
    ) -> dict:
        """删除资源，并在删除前保存完整快照。"""
        resource = self.resolve_resource(kind)
        if resource.namespaced and not namespace:
            raise OpsError("命名空间资源必须提供 namespace", code="NAMESPACE_REQUIRED")
        snapshot = self.get_resource(kind, name, namespace)
        self.client.dynamic.delete(
            resource,
            name=name,
            namespace=namespace if resource.namespaced else None,
            propagation_policy=propagation_policy,
        )
        return {
            "kind": resource.kind,
            "name": name,
            "namespace": namespace,
            "action": "deleted",
            "propagation_policy": propagation_policy,
            "snapshot": snapshot,
        }

    def scale_workload(
        self, kind: str, name: str, namespace: str, replicas: int
    ) -> dict:
        """通过 scale 子资源调整副本数，返回调整前后状态。"""
        resource = self.resolve_resource(kind)
        if resource.kind not in {"Deployment", "StatefulSet", "ReplicaSet"}:
            raise OpsError(f"{resource.kind} 不支持 scale", code="UNSUPPORTED_SCALE")
        before = self.get_resource(resource.kind, name, namespace)
        scale = resource.scale
        result = self.client.dynamic.patch(
            scale,
            body={"spec": {"replicas": int(replicas)}},
            name=name,
            namespace=namespace,
            content_type="application/merge-patch+json",
        )
        after = self.get_resource(resource.kind, name, namespace)
        return {
            "kind": resource.kind,
            "name": name,
            "namespace": namespace,
            "before": (before.get("spec") or {}).get("replicas"),
            "desired": int(replicas),
            "result": _obj_to_dict(result),
            "current": summarize_resource(after),
        }

    def rollout_restart(self, kind: str, name: str, namespace: str) -> dict:
        """通过修改 Pod 模板注解触发滚动重启（等价 kubectl rollout restart）。"""
        resource = self.resolve_resource(kind)
        if resource.kind not in {"Deployment", "StatefulSet", "DaemonSet"}:
            raise OpsError(f"{resource.kind} 不支持 rollout restart", code="UNSUPPORTED_ROLLOUT")
        current = self.get_resource(resource.kind, name, namespace)
        template = (current.get("spec") or {}).get("template") or {}
        annotations = (template.get("metadata") or {}).get("annotations") or {}
        # 时间戳变化会让模板 hash 变化，从而触发新 ReplicaSet/滚动更新
        annotations["kubectl.kubernetes.io/restartedAt"] = datetime.now(
            timezone.utc
        ).isoformat()
        patch = {
            "spec": {
                "template": {
                    "metadata": {
                        "annotations": {
                            "kubectl.kubernetes.io/restartedAt": annotations[
                                "kubectl.kubernetes.io/restartedAt"
                            ]
                        }
                    }
                }
            }
        }
        result = self.client.dynamic.patch(
            resource,
            body=patch,
            name=name,
            namespace=namespace,
            content_type="application/strategic-merge-patch+json",
        )
        return {
            "kind": resource.kind,
            "name": name,
            "namespace": namespace,
            "action": "restarted",
            "result": summarize_resource(_obj_to_dict(result)),
        }

    def rollout_undo(
        self, kind: str, name: str, namespace: str, revision: int | None = None
    ) -> dict:
        """把 Deployment 的 Pod 模板恢复到指定 revision。

        Kubernetes 没有直接的 "undo" API，这里通过 ReplicaSet 的
        `deployment.kubernetes.io/revision` 注解找到目标模板，再 patch 回 Deployment。
        MVP 只支持 Deployment。
        """
        resource = self.resolve_resource(kind)
        if resource.kind != "Deployment":
            raise OpsError(
                "MVP 仅支持 Deployment 回滚；StatefulSet/DaemonSet 回滚将在 P1 提供",
                code="UNSUPPORTED_UNDO",
            )
        deployment = self.get_resource("Deployment", name, namespace)
        annotations = (deployment.get("metadata", {}) or {}).get("annotations", {}) or {}
        current_revision = int(annotations.get("deployment.kubernetes.io/revision", "0") or 0)
        target_revision = int(revision) if revision is not None else current_revision - 1
        if target_revision < 1:
            raise OpsError("没有可回滚的历史版本", code="NO_REVISION")
        # 找到目标 revision 对应的 ReplicaSet
        replicasets = self._list_all("ReplicaSet", namespace, limit=500)
        target = None
        for rs in replicasets:
            rs_annotations = (rs.get("metadata", {}) or {}).get("annotations", {}) or {}
            if str(rs_annotations.get("deployment.kubernetes.io/revision")) == str(
                target_revision
            ):
                target = rs
                break
        if target is None:
            raise OpsError(
                f"找不到 revision {target_revision} 的 ReplicaSet",
                code="REVISION_NOT_FOUND",
                hint="请使用 k8s_rollout_status 查看可用 revision",
            )
        target_template = (target.get("spec") or {}).get("template") or {}
        result = self.client.dynamic.patch(
            resource,
            body={"spec": {"template": target_template}},
            name=name,
            namespace=namespace,
            content_type="application/strategic-merge-patch+json",
        )
        return {
            "kind": "Deployment",
            "name": name,
            "namespace": namespace,
            "from_revision": current_revision,
            "to_revision": target_revision,
            "result": summarize_resource(_obj_to_dict(result)),
        }

    def update_image(
        self, kind: str, name: str, namespace: str, container: str, image: str
    ) -> dict:
        """更新工作负载中指定容器的镜像，返回旧/新镜像。"""
        resource = self.resolve_resource(kind)
        current = self.get_resource(resource.kind, name, namespace)
        containers = (
            ((current.get("spec") or {}).get("template") or {}).get("spec") or {}
        ).get("containers", []) or []
        target = next((c for c in containers if c.get("name") == container), None)
        if target is None:
            names = [c.get("name") for c in containers]
            raise OpsError(
                f"容器 {container} 不存在；可用容器: {', '.join(str(n) for n in names)}",
                code="CONTAINER_NOT_FOUND",
            )
        old_image = target.get("image")
        # strategic merge patch 只改指定容器的 image，不会覆盖其他容器字段
        patch = {
            "spec": {
                "template": {
                    "spec": {"containers": [{"name": container, "image": image}]}
                }
            }
        }
        result = self.client.dynamic.patch(
            resource,
            body=patch,
            name=name,
            namespace=namespace,
            content_type="application/strategic-merge-patch+json",
        )
        return {
            "kind": resource.kind,
            "name": name,
            "namespace": namespace,
            "container": container,
            "old_image": old_image,
            "new_image": image,
            "result": summarize_resource(_obj_to_dict(result)),
        }

    def label_annotate(
        self,
        kind: str,
        name: str,
        namespace: str | None,
        labels: dict | None = None,
        annotations: dict | None = None,
    ) -> dict:
        """修改资源的标签或注解（merge patch，不会删除未提供的键）。"""
        resource = self.resolve_resource(kind)
        metadata_patch: dict[str, Any] = {}
        if labels:
            metadata_patch["labels"] = labels
        if annotations:
            metadata_patch["annotations"] = annotations
        if not metadata_patch:
            raise OpsError("labels 和 annotations 至少提供一个", code="INVALID_PATCH")
        if resource.namespaced and not namespace:
            raise OpsError("命名空间资源必须提供 namespace", code="NAMESPACE_REQUIRED")
        result = self.client.dynamic.patch(
            resource,
            body={"metadata": metadata_patch},
            name=name,
            namespace=namespace if resource.namespaced else None,
            content_type="application/merge-patch+json",
        )
        return {
            "kind": resource.kind,
            "name": name,
            "namespace": namespace,
            "updated": metadata_patch,
            "result": summarize_resource(_obj_to_dict(result)),
        }


def _sum_quantity(containers: list[dict], key: str) -> str | None:
    """汇总 Pod 各容器的 usage。

    metrics 返回的是带单位的字符串（如 `100m`、`64Mi`），这里不做单位换算，
    单容器直接返回，多容器用 ` + ` 连接，交由模型/用户理解。
    """
    values = []
    for container in containers:
        usage = container.get("usage") or {}
        if key in usage:
            values.append(usage[key])
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    return " + ".join(values)


def _labels_match(obj: dict, selector: str) -> bool:
    """判断对象的 labels 是否全部满足 `k=v,k2=v2` 选择器。"""
    labels = _labels(obj)
    for part in selector.split(","):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        if labels.get(key) != value:
            return False
    return True


def _pod_images(obj: dict) -> list[str]:
    """从 Pod 模板中提取所有容器镜像。"""
    containers = (
        ((obj.get("spec") or {}).get("template") or {}).get("spec") or {}
    ).get("containers", []) or []
    return [c.get("image") for c in containers if c.get("image")]


def _ingress_backend_services(ingress: dict) -> list[str]:
    """提取 Ingress 引用的所有后端 Service 名称（兼容 v1 和旧版 backend 字段）。"""
    names: list[str] = []
    spec = ingress.get("spec", {}) or {}
    default_backend = spec.get("defaultBackend") or spec.get("backend")
    if isinstance(default_backend, dict):
        name = (default_backend.get("service") or {}).get("name")
        if name:
            names.append(name)
    for rule in spec.get("rules", []) or []:
        for path in (rule.get("http") or {}).get("paths") or []:
            backend = path.get("backend") or {}
            name = (backend.get("service") or {}).get("name")
            if name and name not in names:
                names.append(name)
    return names


def wait_for_rollout(
    ops: K8sOps, kind: str, name: str, namespace: str, timeout: int = 60
) -> dict:
    """轮询 rollout 状态直到完成或超时（预留能力，当前工具默认不阻塞等待）。"""
    deadline = time.time() + max(1, timeout)
    last = None
    while time.time() < deadline:
        last = ops.rollout_status(kind, name, namespace)
        if last.get("complete"):
            return last
        time.sleep(3)
    return last or {"complete": False, "timeout": True}


def dump_json(value: Any) -> str:
    """统一的 JSON 序列化，兼容 datetime/Decimal 等对象。"""
    return json.dumps(value, ensure_ascii=False, default=str)
