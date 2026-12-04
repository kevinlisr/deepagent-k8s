"""暴露给 Agent 的只读 Kubernetes 工具。

这些工具不会修改集群，但会受策略层的命名空间白名单限制。
所有工具返回统一 JSON 结构（ok/summary/data/artifact/next_actions），
大结果自动落盘为 artifact，避免撑爆模型上下文。
"""

from __future__ import annotations

import json

from langchain.tools import tool

from app.agent.context import get_context
from app.k8s.ops import parse_manifests
from app.services import get_services
from app.tools.common import fail, maybe_artifact, ok, run_ops, save_artifact


# ===== 集群与资源查询 =====
@tool
async def k8s_cluster_info() -> str:
    """获取当前集群的版本、节点概览、metrics-server 可用性。用于确认集群状态和版本兼容性。"""
    try:
        data = await run_ops(get_context(), lambda ops: ops.cluster_info())
        return ok(
            f"集群 {data['cluster']} 版本 {data.get('version')}，节点 {data.get('node_count')} 个",
            data=data,
        )
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_list_resources(
    kind: str,
    namespace: str | None = None,
    label_selector: str | None = None,
    field_selector: str | None = None,
    limit: int = 100,
) -> str:
    """列出指定类型的 Kubernetes 资源。

    kind 支持 Pod、Deployment、StatefulSet、Service、Ingress、ConfigMap、Event、Node、
    PVC 等，也支持 CRD 的 Kind。namespace 为空表示所有命名空间（集群白名单可能要求指定）。
    label_selector 使用 key=value 或 key!=value 语法。大结果会自动写入产物文件。
    """
    context = get_context()
    try:
        data = await run_ops(
            context,
            lambda ops: ops.list_resources(
                kind,
                namespace=namespace,
                label_selector=label_selector,
                field_selector=field_selector,
                limit=limit,
            ),
        )
        artifact = None
        if len(data.get("items", [])) > 40:
            artifact = maybe_artifact(
                context,
                f"list-{kind.lower()}-{namespace or 'all'}.json",
                data,
                threshold=20_000,
            )
            if artifact:
                data["items"] = data["items"][:40]
                data["items_truncated_in_message"] = True
        return ok(
            f"找到 {data['count']} 个 {data['kind']} 资源"
            + (f"（namespace={namespace}）" if namespace else "（全部命名空间）"),
            data=data,
            artifact=artifact,
        )
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_get_resource(
    kind: str, name: str, namespace: str | None = None
) -> str:
    """获取单个资源的完整 YAML/JSON（已脱敏）。Secret 仅返回元数据和键名，不返回值。"""
    try:
        data = await run_ops(
            get_context(),
            lambda ops: ops.get_resource(kind, name, namespace=namespace),
        )
        return ok(f"已获取 {kind}/{name}", data=data)
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_describe_resource(
    kind: str, name: str, namespace: str | None = None
) -> str:
    """以结构化方式描述资源：状态摘要、Conditions、容器状态、最近事件和关联资源。

    适用于排查 Pod、Deployment、Service、Ingress、PVC、Node 等问题。
    """
    try:
        data = await run_ops(
            get_context(),
            lambda ops: ops.describe_resource(kind, name, namespace=namespace),
        )
        return ok(f"已描述 {kind}/{name}", data=data)
    except Exception as exc:
        return fail(exc)


# ===== 事件与日志 =====
@tool
async def k8s_get_events(
    namespace: str | None = None,
    kind: str | None = None,
    name: str | None = None,
    since_minutes: int = 60,
    limit: int = 100,
) -> str:
    """查询 Kubernetes 事件，可按命名空间、资源 Kind 和资源名称过滤。

    排查 CrashLoopBackOff、调度失败、镜像拉取失败、探针失败时优先使用。
    """
    try:
        data = await run_ops(
            get_context(),
            lambda ops: ops.get_events(
                namespace=namespace,
                kind=kind,
                name=name,
                since_minutes=since_minutes,
                limit=limit,
            ),
        )
        return ok(f"找到 {data['count']} 条事件", data=data)
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_get_logs(
    pod: str,
    namespace: str,
    container: str | None = None,
    previous: bool = False,
    tail_lines: int = 200,
    since_seconds: int | None = None,
) -> str:
    """读取 Pod 容器日志。

    container 为空时读取第一个容器；容器刚重启过可设置 previous=True 读取上一轮日志。
    tail_lines 默认 200，最大受系统限制。完整日志会保存为产物文件。
    """
    context = get_context()
    try:
        data = await run_ops(
            context,
            lambda ops: ops.get_logs(
                pod,
                namespace,
                container=container,
                previous=previous,
                tail_lines=tail_lines,
                since_seconds=since_seconds,
            ),
        )
        content = data.pop("content", "")
        # 完整日志写入产物，对话中只返回预览；两者都经过脱敏
        artifact = save_artifact(
            context,
            f"logs-{namespace}-{pod}-{data.get('container') or 'container'}"
            + ("-previous" if previous else "")
            + ".log",
            content,
        )
        data["preview"] = content[-20_000:] if len(content) > 20_000 else content
        return ok(
            f"已读取 Pod {pod} 的日志，共 {data.get('line_count')} 行",
            data=data,
            artifact=artifact,
        )
    except Exception as exc:
        return fail(exc)


# ===== 指标、关系与发布状态 =====
@tool
async def k8s_top(resource: str = "pods", namespace: str | None = None) -> str:
    """查看 Pod 或 Node 的 CPU/内存使用量，依赖 metrics-server。"""
    try:
        data = await run_ops(
            get_context(),
            lambda ops: ops.top(resource=resource, namespace=namespace),
        )
        return ok(f"已获取 {data.get('count')} 条 metrics 记录", data=data)
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_relationship(kind: str, name: str, namespace: str) -> str:
    """追踪资源关系：Deployment→ReplicaSet→Pod、Service→Pod/Endpoints、Ingress→Service。"""
    try:
        data = await run_ops(
            get_context(),
            lambda ops: ops.relationship(kind, name, namespace),
        )
        return ok(f"已获取 {kind}/{name} 的关联关系", data=data)
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_rollout_status(kind: str, name: str, namespace: str) -> str:
    """查看工作负载的发布状态、副本就绪情况和历史 revision（Deployment）。"""
    try:
        data = await run_ops(
            get_context(),
            lambda ops: ops.rollout_status(kind, name, namespace),
        )
        state = "完成" if data.get("complete") else "未完成"
        return ok(f"{kind}/{name} rollout {state}", data=data)
    except Exception as exc:
        return fail(exc)


# ===== 容量与健康巡检 =====
@tool
async def k8s_capacity_check(namespace: str, replicas: int | None = None) -> str:
    """检查命名空间 ResourceQuota 使用情况与节点可分配资源，可选校验目标副本数。"""
    try:
        data = await run_ops(
            get_context(),
            lambda ops: ops.capacity_check(namespace, replicas=replicas),
        )
        return ok(f"已检查 namespace {namespace} 的配额与容量", data=data)
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_cluster_health(namespace: str | None = None) -> str:
    """执行集群/命名空间健康巡检：节点、异常 Pod、重启、Warning 事件、PVC、失败 Job。

    返回分级问题清单（critical/warning）和汇总统计，适合生成日常巡检报告。
    """
    context = get_context()
    try:
        data = await run_ops(context, lambda ops: ops.cluster_health(namespace))
        artifact = None
        # 问题过多时把完整清单落盘，消息中只保留 Top 20
        if data["issue_count"] > 30:
            artifact = save_artifact(
                context,
                f"inspection-{namespace or 'all'}.json",
                json.dumps(data, ensure_ascii=False, default=str, indent=2),
                content_type="application/json; charset=utf-8",
            )
            data["critical"] = data["critical"][:20]
            data["warnings"] = data["warnings"][:20]
        return ok(
            f"巡检完成：{data['issue_count']} 个问题（严重 {len(data['critical'])}，"
            f"警告 {len(data['warnings'])}）",
            data=data,
            artifact=artifact,
        )
    except Exception as exc:
        return fail(exc)


# ===== 清单校验与 Diff =====
@tool
async def k8s_validate_manifest(manifest_yaml: str, namespace: str | None = None) -> str:
    """校验 YAML 清单：解析、策略预检、API 版本解析和服务端 Dry-Run。

    该工具不会修改集群。变更前应先调用它或 k8s_diff_manifest。
    """
    context = get_context()
    try:
        manifests = parse_manifests(manifest_yaml)
        services = get_services()
        policy_preview = services.policy.check_tool_call(
            context,
            "k8s_apply_manifest",
            {"manifest_yaml": manifest_yaml, "namespace": namespace},
        )
        data = await run_ops(
            context,
            lambda ops: ops.validate_manifests(manifests, default_namespace=namespace),
        )
        return ok(
            f"清单校验通过，共 {len(data)} 个资源",
            data={"resources": data, "policy_preview": policy_preview.to_dict()},
        )
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_diff_manifest(manifest_yaml: str, namespace: str | None = None) -> str:
    """对 YAML 清单执行服务端 Dry-Run 并生成当前对象与目标对象的 Diff。

    该工具不会修改集群。返回 action=create/update、diff 和 Dry-Run 结果。
    """
    context = get_context()
    try:
        manifests = parse_manifests(manifest_yaml)
        services = get_services()
        policy_preview = services.policy.check_tool_call(
            context,
            "k8s_apply_manifest",
            {"manifest_yaml": manifest_yaml, "namespace": namespace},
        )
        data = await run_ops(
            context,
            lambda ops: ops.diff_manifests(manifests, default_namespace=namespace),
        )
        artifact = None
        combined = "\n\n".join(item.get("diff", "") for item in data)
        # Diff 过大时落盘，避免一次 SSE 事件携带几十万字符
        if len(combined.encode("utf-8")) > services.settings.offload_threshold_bytes:
            artifact = save_artifact(context, "manifest-diff.txt", combined)
            for item in data:
                item["diff"] = item.get("diff", "")[:8000] + "\n...[truncated, see artifact]"
        return ok(
            f"已生成 {len(data)} 个资源的 Diff 和 Dry-Run 结果",
            data={"resources": data, "policy_preview": policy_preview.to_dict()},
            artifact=artifact,
        )
    except Exception as exc:
        return fail(exc)


READ_TOOLS = [
    k8s_cluster_info,
    k8s_list_resources,
    k8s_get_resource,
    k8s_describe_resource,
    k8s_get_events,
    k8s_get_logs,
    k8s_top,
    k8s_relationship,
    k8s_rollout_status,
    k8s_capacity_check,
    k8s_cluster_health,
    k8s_validate_manifest,
    k8s_diff_manifest,
]
