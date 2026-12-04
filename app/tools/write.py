"""可修改 Kubernetes 资源的写工具。

安全约定：
- 本模块每个工具都属于 WRITE_TOOLS，由 operator 子代理持有；
- 运行时为每个工具配置了 HITL `interrupt_on`，执行前必须人工审批；
- 工具执行前 PolicyEngine 还会再次校验（包括审批时被编辑过的参数）；
- 删除/修改前保存快照，执行后尽量回读验证。
"""

from __future__ import annotations

import json

import yaml
from langchain.tools import tool

from app.agent.context import get_context
from app.k8s.ops import parse_manifests
from app.tools.common import fail, ok, run_ops, save_artifact


def _save_snapshot(context, result: dict) -> None:
    """把写操作前的对象快照保存为 YAML 产物。

    同时从返回值中移除完整 snapshot，避免大对象进入模型上下文。
    """
    snapshot = result.get("snapshot")
    if not snapshot:
        return
    filename = f"snapshot-{result.get('kind', 'resource')}-{result.get('name', 'unknown')}.yaml"
    artifact = save_artifact(
        context,
        filename,
        yaml.safe_dump(snapshot, sort_keys=False, allow_unicode=True),
        content_type="application/yaml; charset=utf-8",
    )
    result.pop("snapshot", None)
    result["snapshot_artifact"] = artifact


async def _verify_result(
    context, kind: str, name: str, namespace: str | None
) -> dict | None:
    """变更后回读验证；失败只返回 error，不抛异常影响主结果。"""
    if not namespace:
        return None
    try:
        if kind in {"Deployment", "StatefulSet", "DaemonSet"}:
            status = await run_ops(
                context, lambda ops: ops.rollout_status(kind, name, namespace)
            )
            return {
                "complete": status.get("complete"),
                "desired": status.get("desired"),
                "updated": status.get("updated"),
                "ready": status.get("ready"),
                "available": status.get("available"),
                "conditions": status.get("summary", {}).get("conditions", []),
            }
        if kind == "Service":
            related = await run_ops(
                context, lambda ops: ops.relationship("Service", name, namespace)
            )
            return {
                "pod_count": len(related.get("pods") or []),
                "endpoints": related.get("endpoints"),
            }
    except Exception as exc:
        return {"error": str(exc)}
    return None


# ===== 创建/更新 =====
@tool
async def k8s_apply_manifest(manifest_yaml: str, namespace: str | None = None) -> str:
    """创建或更新 Kubernetes 资源（Server-Side Apply，带服务端 Dry-Run）。

    写操作会触发人工审批。调用前应先用 k8s_diff_manifest 获取 Diff 和影响分析。
    支持多文档 YAML；禁止 Secret、Namespace、RBAC、CRD 等资源。
    执行后会自动读取工作负载/Service 的验证结果。
    """
    context = get_context()
    try:
        manifests = parse_manifests(manifest_yaml)
        results = await run_ops(
            context,
            lambda ops: ops.apply_manifests(manifests, default_namespace=namespace),
        )
        for result in results:
            _save_snapshot(context, result)
            # 写完后尽量回读一次状态；不阻塞等待 rollout 完成
            verification = await _verify_result(
                context,
                result.get("kind", ""),
                result.get("name", ""),
                result.get("namespace"),
            )
            if verification is not None:
                result["verification"] = verification
        resources = ", ".join(f"{r['kind']}/{r['name']}" for r in results)
        return ok(f"已应用 {len(results)} 个资源：{resources}", data={"results": results})
    except Exception as exc:
        return fail(exc)


# ===== Patch / 删除 =====
@tool
async def k8s_patch_resource(
    kind: str,
    name: str,
    namespace: str | None,
    patch_json: str,
    patch_type: str = "merge",
) -> str:
    """Patch 修改资源。patch_type 支持 merge、strategic、json。

    写操作会触发人工审批。patch_json 必须是合法的 JSON 对象（json patch 为数组）。
    """
    context = get_context()
    try:
        try:
            patch = json.loads(patch_json)
        except json.JSONDecodeError as exc:
            return fail(ValueError(f"patch_json 不是合法 JSON: {exc}"))
        # 先取变更前对象，用于生成快照和后续审计
        before = await run_ops(
            context, lambda ops: ops.get_resource(kind, name, namespace=namespace)
        )
        result = await run_ops(
            context,
            lambda ops: ops.patch_resource(
                kind, name, namespace, patch=patch, patch_type=patch_type
            ),
        )
        artifact = save_artifact(
            context,
            f"snapshot-{kind}-{name}.yaml",
            yaml.safe_dump(before, sort_keys=False, allow_unicode=True),
            content_type="application/yaml; charset=utf-8",
        )
        verification = await _verify_result(
            context, result.get("kind", ""), name, namespace
        )
        if verification is not None:
            result["verification"] = verification
        return ok(
            f"已 Patch {kind}/{name}",
            data={"patch": result, "snapshot_artifact": artifact},
        )
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_delete_resource(
    kind: str,
    name: str,
    namespace: str | None,
    propagation_policy: str = "Background",
) -> str:
    """删除单个资源。删除前保存 YAML 快照，写操作会触发人工审批。

    propagation_policy 支持 Background、Foreground、Orphan。禁止删除 Namespace、CRD、PV 等。
    """
    context = get_context()
    try:
        result = await run_ops(
            context,
            lambda ops: ops.delete_resource(
                kind, name, namespace, propagation_policy=propagation_policy
            ),
        )
        # 删除前快照由 ops.delete_resource 返回，这里落盘
        _save_snapshot(context, result)
        return ok(
            f"已删除 {kind}/{name}",
            data=result,
            next_actions=["如需恢复，可根据 snapshot_artifact 重新创建资源"],
        )
    except Exception as exc:
        return fail(exc)


# ===== 扩缩容与发布 =====
@tool
async def k8s_scale_workload(kind: str, name: str, namespace: str, replicas: int) -> str:
    """调整工作负载副本数（Deployment/StatefulSet/ReplicaSet）。写操作会触发人工审批。

    副本数受系统上限和 ResourceQuota 约束。
    """
    context = get_context()
    try:
        result = await run_ops(
            context,
            lambda ops: ops.scale_workload(kind, name, namespace, replicas=replicas),
        )
        verification = await _verify_result(
            context, result.get("kind", ""), name, namespace
        )
        if verification is not None:
            result["verification"] = verification
        return ok(
            f"已把 {kind}/{name} 从 {result.get('before')} 副本调整为 {replicas}",
            data=result,
            next_actions=["使用 k8s_rollout_status 确认 Pod 就绪"],
        )
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_rollout_restart(kind: str, name: str, namespace: str) -> str:
    """滚动重启工作负载（Deployment/StatefulSet/DaemonSet）。写操作会触发人工审批。"""
    context = get_context()
    try:
        result = await run_ops(
            context,
            lambda ops: ops.rollout_restart(kind, name, namespace),
        )
        verification = await _verify_result(
            context, result.get("kind", ""), name, namespace
        )
        if verification is not None:
            result["verification"] = verification
        return ok(
            f"已触发 {kind}/{name} 滚动重启",
            data=result,
            next_actions=["使用 k8s_rollout_status 跟踪进度"],
        )
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_rollout_undo(
    kind: str, name: str, namespace: str, revision: int | None = None
) -> str:
    """回滚 Deployment 到上一个或指定 revision。写操作会触发人工审批。

    revision 为空时回滚到 current-1；可用 k8s_rollout_status 查看可用 revision。
    """
    context = get_context()
    try:
        result = await run_ops(
            context,
            lambda ops: ops.rollout_undo(kind, name, namespace, revision=revision),
        )
        verification = await _verify_result(
            context, result.get("kind", ""), name, namespace
        )
        if verification is not None:
            result["verification"] = verification
        return ok(
            f"已回滚 {kind}/{name} 到 revision {result.get('to_revision')}",
            data=result,
            next_actions=["使用 k8s_rollout_status 确认回滚完成"],
        )
    except Exception as exc:
        return fail(exc)


# ===== 镜像与元数据 =====
@tool
async def k8s_update_image(
    kind: str, name: str, namespace: str, container: str, image: str
) -> str:
    """更新工作负载容器镜像。写操作会触发人工审批。"""
    context = get_context()
    try:
        result = await run_ops(
            context,
            lambda ops: ops.update_image(
                kind, name, namespace, container=container, image=image
            ),
        )
        verification = await _verify_result(
            context, result.get("kind", ""), name, namespace
        )
        if verification is not None:
            result["verification"] = verification
        return ok(
            f"已把 {kind}/{name} 容器 {container} 镜像从 {result.get('old_image')} 更新为 {image}",
            data=result,
            next_actions=["使用 k8s_rollout_status 跟踪发布"],
        )
    except Exception as exc:
        return fail(exc)


@tool
async def k8s_label_annotate(
    kind: str,
    name: str,
    namespace: str | None,
    labels: dict[str, str] | None = None,
    annotations: dict[str, str] | None = None,
) -> str:
    """修改资源标签或注解。写操作会触发人工审批。labels 和 annotations 至少提供一个。"""
    context = get_context()
    try:
        before = await run_ops(
            context, lambda ops: ops.get_resource(kind, name, namespace=namespace)
        )
        result = await run_ops(
            context,
            lambda ops: ops.label_annotate(
                kind,
                name,
                namespace,
                labels=labels,
                annotations=annotations,
            ),
        )
        artifact = save_artifact(
            context,
            f"snapshot-{kind}-{name}.yaml",
            yaml.safe_dump(before, sort_keys=False, allow_unicode=True),
            content_type="application/yaml; charset=utf-8",
        )
        return ok(
            f"已更新 {kind}/{name} 的标签/注解",
            data={"result": result, "snapshot_artifact": artifact},
        )
    except Exception as exc:
        return fail(exc)


WRITE_TOOLS = [
    k8s_apply_manifest,
    k8s_patch_resource,
    k8s_delete_resource,
    k8s_scale_workload,
    k8s_rollout_restart,
    k8s_rollout_undo,
    k8s_update_image,
    k8s_label_annotate,
]
