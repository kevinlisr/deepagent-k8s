"""Kubernetes 资源别名、版本兼容与 API 版本选择。

本模块解决 1.20+ 多版本兼容：
- 模型可能传入 deploy/svc/hpa 等简称，需要归一化为标准 Kind；
- 同一 Kind 在不同集群版本可能暴露多个 API 版本（如 HPA 的 v2beta2/v2），
  需要按优先级选择；
- 低于 1.20 的集群默认不支持。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

MIN_SUPPORTED_MINOR = 20  # 最低支持 Kubernetes 1.20
PRIMARY_TESTED_MINOR = 30  # 主验证基线 1.30

# 常用简称/复数 → 标准 Kind
KIND_ALIASES = {
    "po": "Pod",
    "pod": "Pod",
    "pods": "Pod",
    "deploy": "Deployment",
    "deployment": "Deployment",
    "deployments": "Deployment",
    "sts": "StatefulSet",
    "statefulset": "StatefulSet",
    "statefulsets": "StatefulSet",
    "ds": "DaemonSet",
    "daemonset": "DaemonSet",
    "daemonsets": "DaemonSet",
    "rs": "ReplicaSet",
    "replicaset": "ReplicaSet",
    "replicasets": "ReplicaSet",
    "svc": "Service",
    "service": "Service",
    "services": "Service",
    "ing": "Ingress",
    "ingress": "Ingress",
    "ingresses": "Ingress",
    "cm": "ConfigMap",
    "configmap": "ConfigMap",
    "configmaps": "ConfigMap",
    "secret": "Secret",
    "secrets": "Secret",
    "pvc": "PersistentVolumeClaim",
    "persistentvolumeclaim": "PersistentVolumeClaim",
    "pv": "PersistentVolume",
    "persistentvolume": "PersistentVolume",
    "ns": "Namespace",
    "namespace": "Namespace",
    "namespaces": "Namespace",
    "node": "Node",
    "nodes": "Node",
    "job": "Job",
    "jobs": "Job",
    "cronjob": "CronJob",
    "cronjobs": "CronJob",
    "hpa": "HorizontalPodAutoscaler",
    "horizontalpodautoscaler": "HorizontalPodAutoscaler",
    "pdb": "PodDisruptionBudget",
    "poddisruptionbudget": "PodDisruptionBudget",
    "ep": "Endpoints",
    "endpoints": "Endpoints",
    "endpointslice": "EndpointSlice",
    "endpointslices": "EndpointSlice",
    "event": "Event",
    "events": "Event",
    "crd": "CustomResourceDefinition",
    "customresourcedefinition": "CustomResourceDefinition",
}

# 当 Discovery 返回多个可用版本时，按这里的顺序优先选择。
# 例如 1.20 集群同时提供 autoscaling/v1 和 v2beta2，应优先 v2beta2。
API_VERSION_PREFERENCES: dict[str, list[str]] = {
    "Deployment": ["apps/v1"],
    "StatefulSet": ["apps/v1"],
    "DaemonSet": ["apps/v1"],
    "ReplicaSet": ["apps/v1"],
    "Service": ["v1"],
    "Pod": ["v1"],
    "ConfigMap": ["v1"],
    "Secret": ["v1"],
    "Node": ["v1"],
    "Namespace": ["v1"],
    "Event": ["v1"],
    "PersistentVolumeClaim": ["v1"],
    "PersistentVolume": ["v1"],
    "Ingress": ["networking.k8s.io/v1"],
    "HorizontalPodAutoscaler": ["autoscaling/v2", "autoscaling/v2beta2", "autoscaling/v1"],
    "CronJob": ["batch/v1", "batch/v1beta1"],
    "Job": ["batch/v1"],
    "PodDisruptionBudget": ["policy/v1", "policy/v1beta1"],
    "EndpointSlice": ["discovery.k8s.io/v1", "discovery.k8s.io/v1beta1"],
    "Endpoints": ["v1"],
    "CustomResourceDefinition": ["apiextensions.k8s.io/v1"],
}

# MVP 允许写操作的资源类型白名单
WRITE_ALLOWED_KINDS = {
    "Deployment",
    "StatefulSet",
    "DaemonSet",
    "ReplicaSet",
    "Service",
    "Ingress",
    "ConfigMap",
    "Job",
    "CronJob",
    "Pod",
    "PersistentVolumeClaim",
    "HorizontalPodAutoscaler",
    "PodDisruptionBudget",
}

# MVP 明确禁止写操作的资源类型（L4）
FORBIDDEN_WRITE_KINDS = {
    "Namespace",
    "Node",
    "CustomResourceDefinition",
    "PersistentVolume",
    "Secret",
    "ClusterRole",
    "ClusterRoleBinding",
    "Role",
    "RoleBinding",
    "ServiceAccount",
    "MutatingWebhookConfiguration",
    "ValidatingWebhookConfiguration",
    "APIService",
}

# 支持 scale 的资源
SCALABLE_KINDS = {"Deployment", "StatefulSet", "ReplicaSet"}

# 支持 rollout restart/undo 的资源
ROLLOUT_KINDS = {"Deployment", "StatefulSet", "DaemonSet"}


def normalize_kind(kind: str) -> str:
    """把用户/模型输入归一化为 Kubernetes 标准 Kind。"""
    raw = (kind or "").strip()
    if not raw:
        raise ValueError("kind 不能为空")
    lowered = raw.lower().replace("_", "").replace("-", "")
    if lowered in KIND_ALIASES:
        return KIND_ALIASES[lowered]
    # 已经是 CamelCase 的标准 Kind（或 CRD 自定义 Kind）原样返回
    if raw[0].isupper():
        return raw
    return raw[:1].upper() + raw[1:]


def parse_minor(version: str | None) -> int | None:
    """从 `v1.30.4` 这类 gitVersion 中解析 minor 版本号。

    注意：不同 Kubernetes Python client 版本的 VersionInfo 字段可能是
    camelCase 或 snake_case，调用方需要先归一化为 gitVersion。
    """
    if not version:
        return None
    match = re.search(r"v?1\.(\d+)", version)
    return int(match.group(1)) if match else None


def support_level(version_minor: int | None) -> str:
    """返回支持级别：unsupported / compatible / supported / unknown。"""
    if version_minor is None:
        return "unknown"
    if version_minor < MIN_SUPPORTED_MINOR:
        return "unsupported"
    if version_minor in (20, 21):
        # 1.20/1.21 已 EOL，只做兼容支持
        return "compatible"
    return "supported"


def is_supported(version_minor: int | None) -> bool:
    """是否达到最低支持版本（1.20）。"""
    return version_minor is not None and version_minor >= MIN_SUPPORTED_MINOR


def version_warning(version_minor: int | None) -> str | None:
    """返回给前端展示的版本提示；无需提示时返回 None。"""
    if version_minor is None:
        return "无法识别 Kubernetes 版本"
    if version_minor < MIN_SUPPORTED_MINOR:
        return f"Kubernetes 1.{version_minor} 低于最低支持版本 1.20"
    if version_minor in (20, 21):
        return (
            f"Kubernetes 1.{version_minor} 已停止官方维护，当前为兼容支持模式，"
            "建议升级到 1.22 及以上版本"
        )
    return None


def pick_resource(resources: Iterable[Any], kind: str) -> Any | None:
    """从 Discovery 结果中选择最合适的 Resource。

    选择顺序：
    1. 命中 `API_VERSION_PREFERENCES` 中的显式优先版本；
    2. 否则优先稳定版本（非 alpha/beta）；
    3. 再优先服务端标记的 preferred 版本。
    """
    candidates = list(resources or [])
    if not candidates:
        return None
    preferred_versions = API_VERSION_PREFERENCES.get(kind, [])
    for version in preferred_versions:
        for resource in candidates:
            if getattr(resource, "group_version", None) == version:
                return resource

    def sort_key(resource: Any) -> tuple:
        """稳定版本优先，其次是服务端 preferred 版本，最后按版本字符串排序。"""
        group_version = str(getattr(resource, "group_version", ""))
        beta_penalty = 1 if ("beta" in group_version or "alpha" in group_version) else 0
        return (beta_penalty, 0 if getattr(resource, "preferred", False) else 1, group_version)

    return sorted(candidates, key=sort_key)[0]


def resource_version_chain(kind: str) -> list[str]:
    """返回某 Kind 的 API 版本优先链（供调试/扩展使用）。"""
    return API_VERSION_PREFERENCES.get(kind, [])
