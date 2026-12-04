"""工具调用的确定性安全策略。

这是独立于 LLM 的安全边界：无论模型输出什么，工具执行前都会经过这里校验。
策略按以下顺序判断：
1. 工具是否在允许清单中；
2. 只读操作：命名空间白名单、受保护命名空间、Secret 特殊处理；
3. 写操作：角色、集群只读、资源类型白名单、命名空间、副本数、批量上限；
4. 返回风险等级，供 HITL 审批和审计使用。

策略只负责“允许/拒绝”，不负责弹审批；审批由 HITL 中间件完成。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml

from app.agent.context import AgentContext
from app.config import Settings
from app.k8s.versioning import (
    FORBIDDEN_WRITE_KINDS,
    WRITE_ALLOWED_KINDS,
    normalize_kind,
)

# 只读工具：不修改集群，但仍可能受命名空间白名单限制
READ_TOOL_NAMES = {
    "k8s_cluster_info",
    "k8s_list_resources",
    "k8s_get_resource",
    "k8s_describe_resource",
    "k8s_get_events",
    "k8s_get_logs",
    "k8s_top",
    "k8s_relationship",
    "k8s_rollout_status",
    "k8s_capacity_check",
    "k8s_cluster_health",
    "k8s_validate_manifest",
    "k8s_diff_manifest",
    "artifact_write",
    "artifact_list",
    "artifact_read",
}

# 写工具：仅 operator 子代理持有，且全部经过 HITL 审批
WRITE_TOOL_NAMES = {
    "k8s_apply_manifest",
    "k8s_patch_resource",
    "k8s_delete_resource",
    "k8s_scale_workload",
    "k8s_rollout_restart",
    "k8s_rollout_undo",
    "k8s_update_image",
    "k8s_label_annotate",
}

# Deep Agents / LangChain 内置工具。它们不直接操作 K8s，
# 文件系统权限由 FilesystemMiddleware 的 permissions 规则约束。
INTERNAL_TOOL_NAMES = {
    "task",
    "write_todos",
    "ls",
    "read_file",
    "write_file",
    "edit_file",
    "delete",
    "glob",
    "grep",
}

# 风险等级：L0 只读；L1 低风险；L2 中风险；L3 高风险；L4 禁止
TOOL_RISK = {
    # 只读
    "k8s_cluster_info": "L0",
    "k8s_list_resources": "L0",
    "k8s_get_resource": "L0",
    "k8s_describe_resource": "L0",
    "k8s_get_events": "L0",
    "k8s_get_logs": "L0",
    "k8s_top": "L0",
    "k8s_relationship": "L0",
    "k8s_rollout_status": "L0",
    "k8s_capacity_check": "L0",
    "k8s_cluster_health": "L0",
    "k8s_validate_manifest": "L0",
    "k8s_diff_manifest": "L0",
    "artifact_write": "L0",
    "artifact_list": "L0",
    "artifact_read": "L0",
    # 框架内置
    "task": "L0",
    "write_todos": "L0",
    "ls": "L0",
    "read_file": "L0",
    "write_file": "L0",
    "edit_file": "L0",
    "delete": "L0",
    "glob": "L0",
    "grep": "L0",
    # 写操作
    "k8s_apply_manifest": "L2",
    "k8s_patch_resource": "L2",
    "k8s_delete_resource": "L3",
    "k8s_scale_workload": "L2",
    "k8s_rollout_restart": "L2",
    "k8s_rollout_undo": "L3",
    "k8s_update_image": "L2",
    "k8s_label_annotate": "L1",
}


@dataclass
class PolicyDecision:
    """一次策略校验的结果。"""

    allowed: bool
    code: str = "OK"
    reason: str = ""
    risk_level: str = "L0"
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        """转换为可 JSON 序列化的结构，用于审计和工具错误返回。"""
        return {
            "ok": self.allowed,
            "code": self.code,
            "reason": self.reason,
            "risk_level": self.risk_level,
            "details": self.details,
        }


class PolicyEngine:
    """根据运行上下文校验工具调用。"""

    def __init__(self, settings: Settings) -> None:
        """保存配置（限额、受保护命名空间等）。"""
        self.settings = settings

    def risk_level(self, tool_name: str) -> str:
        """返回工具风险等级；未知写工具按 L2 处理，未知工具按 L0。"""
        return TOOL_RISK.get(tool_name, "L2" if tool_name in WRITE_TOOL_NAMES else "L0")

    def check_tool_call(
        self, context: AgentContext, tool_name: str, args: dict[str, Any]
    ) -> PolicyDecision:
        """工具执行前的统一入口。"""
        risk = self.risk_level(tool_name)
        if tool_name in INTERNAL_TOOL_NAMES:
            return PolicyDecision(True, "OK", "框架内置工具", "L0")
        if tool_name in READ_TOOL_NAMES:
            return self._check_read(context, tool_name, args, risk)
        if tool_name in WRITE_TOOL_NAMES:
            return self._check_write(context, tool_name, args, risk)
        # 未登记的工具一律拒绝，避免新增工具意外绕过策略
        return PolicyDecision(
            allowed=False,
            code="UNKNOWN_TOOL",
            reason=f"工具 {tool_name} 不在允许的工具清单中",
            risk_level=risk,
        )

    # ---------- 只读校验 ----------
    def _check_read(
        self, context: AgentContext, tool_name: str, args: dict[str, Any], risk: str
    ) -> PolicyDecision:
        """只读工具校验：命名空间白名单、受保护命名空间、Secret 特殊说明。"""
        kind = args.get("kind")
        namespace = args.get("namespace")

        # 资源查询：如果指定了 namespace，必须在白名单内；
        # 如果未指定且集群配置了白名单，则要求明确 namespace，避免越权全量读取。
        if tool_name in {"k8s_list_resources", "k8s_get_resource", "k8s_describe_resource"} and kind:
            try:
                normalized = normalize_kind(kind)
            except ValueError:
                return PolicyDecision(False, "INVALID_KIND", f"无效的 kind: {kind}", risk)
            if namespace:
                allowed, reason = self._namespace_allowed(context, namespace, write=False)
                if not allowed:
                    return PolicyDecision(False, "NAMESPACE_DENIED", reason, risk)
            elif context.allowed_namespaces:
                return PolicyDecision(
                    False,
                    "NAMESPACE_REQUIRED",
                    "该集群配置了命名空间白名单，读取列表时必须指定 namespace",
                    risk,
                )
            # Secret 允许读取元数据，但工具层必须保证不返回值
            if normalized == "Secret":
                return PolicyDecision(
                    True,
                    "OK",
                    "Secret 只返回元数据，不返回值",
                    risk,
                    {"kind": normalized},
                )

        # 日志必须明确命名空间
        if tool_name == "k8s_get_logs":
            namespace = args.get("namespace")
            allowed, reason = self._namespace_allowed(context, namespace, write=False)
            if not allowed:
                return PolicyDecision(False, "NAMESPACE_DENIED", reason, risk)

        # 事件查询：允许全集群查询的前提是没有配置命名空间白名单
        if tool_name == "k8s_get_events":
            namespace = args.get("namespace")
            if namespace:
                allowed, reason = self._namespace_allowed(context, namespace, write=False)
                if not allowed:
                    return PolicyDecision(False, "NAMESPACE_DENIED", reason, risk)
            elif context.allowed_namespaces:
                return PolicyDecision(
                    False,
                    "NAMESPACE_REQUIRED",
                    "该集群配置了命名空间白名单，查询事件时必须指定 namespace",
                    risk,
                )

        # 资源用量/巡检：node 维度是集群级，其余要求命名空间
        if tool_name in {"k8s_top", "k8s_capacity_check", "k8s_cluster_health"}:
            resource = str(args.get("resource") or "pods").lower()
            namespace = args.get("namespace")
            if tool_name == "k8s_top" and resource.startswith("node"):
                pass
            elif namespace:
                allowed, reason = self._namespace_allowed(context, namespace, write=False)
                if not allowed:
                    return PolicyDecision(False, "NAMESPACE_DENIED", reason, risk)
            elif context.allowed_namespaces:
                return PolicyDecision(
                    False,
                    "NAMESPACE_REQUIRED",
                    "该集群配置了命名空间白名单，查询资源用量时必须指定 namespace",
                    risk,
                )

        # 关系追踪和 rollout 状态必须限定在允许的命名空间
        if tool_name in {"k8s_relationship", "k8s_rollout_status"} and args.get("namespace"):
            allowed, reason = self._namespace_allowed(context, args["namespace"], write=False)
            if not allowed:
                return PolicyDecision(False, "NAMESPACE_DENIED", reason, risk)

        return PolicyDecision(True, "OK", "只读操作", risk)

    # ---------- 写操作校验 ----------
    def _check_write(
        self, context: AgentContext, tool_name: str, args: dict[str, Any], risk: str
    ) -> PolicyDecision:
        """写工具校验：角色、只读、资源类型、命名空间、副本/批量上限。"""
        # 角色和集群只读开关是第一道门槛
        if context.role == "viewer":
            return PolicyDecision(False, "ROLE_DENIED", "viewer 角色不允许执行写操作", risk)
        if context.read_only:
            return PolicyDecision(
                False, "READ_ONLY", "当前集群处于只读模式，禁止执行写操作", risk
            )

        # 解析本次操作涉及的 (kind, namespace) 列表；Apply 可能包含多个资源
        scopes = self._write_scopes(tool_name, args)
        if isinstance(scopes, PolicyDecision):
            return scopes
        if not scopes:
            return PolicyDecision(False, "INVALID_ARGS", "无法从参数中确定目标资源", risk)

        if len(scopes) > self.settings.max_batch_resources:
            return PolicyDecision(
                False,
                "BATCH_LIMIT",
                f"单次操作最多 {self.settings.max_batch_resources} 个资源",
                risk,
            )

        for kind, namespace in scopes:
            normalized = normalize_kind(kind)
            if normalized in FORBIDDEN_WRITE_KINDS:
                return PolicyDecision(
                    False,
                    "FORBIDDEN_KIND",
                    f"MVP 禁止写操作资源类型: {normalized}",
                    "L4",
                    {"kind": normalized},
                )
            if normalized not in WRITE_ALLOWED_KINDS:
                return PolicyDecision(
                    False,
                    "KIND_NOT_ALLOWED",
                    f"资源类型 {normalized} 不在 MVP 写操作白名单中",
                    risk,
                    {"kind": normalized},
                )
            if not namespace:
                return PolicyDecision(
                    False, "NAMESPACE_REQUIRED", f"{normalized} 写操作必须指定 namespace", risk
                )
            allowed, reason = self._namespace_allowed(context, namespace, write=True)
            if not allowed:
                return PolicyDecision(False, "NAMESPACE_DENIED", reason, risk)

        # 副本数上限
        if tool_name == "k8s_scale_workload":
            replicas = int(args.get("replicas") or 0)
            if replicas < 0 or replicas > self.settings.max_replicas:
                return PolicyDecision(
                    False,
                    "REPLICA_LIMIT",
                    f"副本数必须在 0 到 {self.settings.max_replicas} 之间",
                    risk,
                )

        # Apply 的批量上限与 YAML 合法性
        if tool_name == "k8s_apply_manifest":
            manifests = _parse_manifests_safe(args.get("manifest_yaml"))
            if manifests is None:
                return PolicyDecision(
                    False, "INVALID_MANIFEST", "manifest_yaml 不是合法的 Kubernetes YAML", risk
                )
            if len(manifests) > self.settings.max_batch_resources:
                return PolicyDecision(
                    False, "BATCH_LIMIT", "单次 Apply 的清单数量超过限制", risk
                )

        return PolicyDecision(
            True, "OK", "策略校验通过", risk, {"scopes": [list(s) for s in scopes]}
        )

    def _write_scopes(
        self, tool_name: str, args: dict[str, Any]
    ) -> list[tuple[str, str | None]] | PolicyDecision:
        """解析写操作的目标资源列表。

        Apply 需要解析多文档 YAML；其他工具直接从 kind/namespace 参数获取。
        """
        if tool_name == "k8s_apply_manifest":
            manifests = _parse_manifests_safe(args.get("manifest_yaml"))
            if manifests is None:
                return PolicyDecision(
                    False, "INVALID_MANIFEST", "manifest_yaml 不是合法的 Kubernetes YAML", "L2"
                )
            default_namespace = args.get("namespace")
            scopes: list[tuple[str, str | None]] = []
            for manifest in manifests:
                kind = manifest.get("kind")
                namespace = (manifest.get("metadata") or {}).get("namespace") or default_namespace
                if kind == "Namespace":
                    return PolicyDecision(
                        False, "FORBIDDEN_KIND", "MVP 禁止创建/修改 Namespace", "L4"
                    )
                scopes.append((str(kind), namespace))
            return scopes

        kind = args.get("kind")
        if not kind:
            return PolicyDecision(False, "INVALID_ARGS", "缺少 kind", "L2")
        return [(str(kind), args.get("namespace"))]

    def _namespace_allowed(
        self, context: AgentContext, namespace: str | None, *, write: bool
    ) -> tuple[bool, str]:
        """判断命名空间是否允许访问。

        - 受保护命名空间：只读允许，写操作拒绝；
        - 配置了白名单时：只允许白名单内的命名空间；
        - 空白名单：不做额外限制。
        """
        if not namespace:
            return False, "必须指定 namespace"
        protected = set(self.settings.protected_namespaces) | set(context.protected_namespaces)
        if namespace in protected:
            if write:
                return False, f"命名空间 {namespace} 是受保护命名空间，禁止写操作"
            return True, "受保护命名空间允许只读"
        allowed = set(context.allowed_namespaces or [])
        if allowed and namespace not in allowed:
            return False, f"命名空间 {namespace} 不在当前集群的允许列表中"
        return True, "命名空间允许"


def _parse_manifests_safe(text: Any) -> list[dict] | None:
    """安全解析多文档 YAML；失败或缺少 kind 时返回 None。"""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        docs = [doc for doc in yaml.safe_load_all(text) if doc]
    except yaml.YAMLError:
        return None
    if not docs or not all(isinstance(doc, dict) and doc.get("kind") for doc in docs):
        return None
    return docs
