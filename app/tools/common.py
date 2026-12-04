"""Agent 工具共享辅助函数。

职责：
- 根据当前上下文获取/缓存 K8sOps；
- 把阻塞的 K8s 调用放进线程池，避免阻塞事件循环；
- 统一工具返回结构（ok/fail）；
- 对结果和产物做脱敏；
- 大结果自动落盘为 artifact。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from app.agent.context import AgentContext, get_context
from app.k8s.connection import k8s_error_payload
from app.k8s.ops import K8sOps, OpsError
from app.k8s.redaction import redact_obj, redact_text
from app.services import get_services

# (cluster_id, client 对象 id) → K8sOps
# 使用 client id 而不是 cluster_id 单独做 key，确保客户端重建后缓存也会更新。
_OPS_CACHE: dict[tuple[int, int], K8sOps] = {}


async def get_ops() -> K8sOps:
    """获取当前集群的 K8sOps（带缓存）。

    manager.get 是阻塞调用（可能建连/Discovery），放到线程池执行。
    """
    context = get_context()
    services = get_services()
    client = await asyncio.to_thread(services.manager.get, context.cluster_id)
    key = (context.cluster_id, id(client))
    ops = _OPS_CACHE.get(key)
    if ops is None:
        ops = K8sOps(client, max_log_lines=services.settings.max_log_lines)
        _OPS_CACHE[key] = ops
    return ops


async def run_ops(context: AgentContext, fn: Callable, *args, **kwargs) -> Any:
    """在线程池中执行 `fn(ops, *args, **kwargs)`。

    K8s Python client 是同步阻塞的，必须这样包装，否则会卡住 FastAPI 事件循环。
    """
    ops = await get_ops()
    return await asyncio.to_thread(fn, ops, *args, **kwargs)


def ok(
    summary: str,
    *,
    data: Any = None,
    evidence: list[dict] | None = None,
    next_actions: list[str] | None = None,
    artifact: dict | None = None,
) -> str:
    """构造成功返回的 JSON 字符串。

    模型看到的是结构化摘要，而不是随意拼接的自然语言；
    summary/data/next_actions 都会再次脱敏。
    """
    payload = {
        "ok": True,
        "summary": redact_text(summary),
        "data": redact_obj(data) if data is not None else None,
        "evidence": evidence or [],
        "next_actions": [redact_text(item) for item in (next_actions or [])],
        "artifact": artifact,
    }
    return json.dumps(payload, ensure_ascii=False, default=str)


def fail(exc: Exception) -> str:
    """构造失败返回的 JSON 字符串。

    OpsError 保留业务错误码/提示；其他异常走 Kubernetes HTTP 错误映射。
    """
    if isinstance(exc, OpsError):
        payload = {
            "ok": False,
            "error_code": exc.code,
            "message": redact_text(str(exc)),
            "hint": redact_text(exc.hint) if exc.hint else None,
            "retryable": False,
        }
    else:
        payload = k8s_error_payload(exc)
        payload["message"] = redact_text(str(payload.get("message", "")))
        if payload.get("hint"):
            payload["hint"] = redact_text(str(payload["hint"]))
    return json.dumps(payload, ensure_ascii=False, default=str)


def save_artifact(
    context: AgentContext,
    filename: str,
    content: str,
    *,
    content_type: str = "text/plain; charset=utf-8",
) -> dict:
    """保存产物，写入前统一脱敏。"""
    services = get_services()
    return services.artifacts.save(
        context,
        filename=filename,
        content=redact_text(content),
        content_type=content_type,
    )


def save_json_artifact(context: AgentContext, filename: str, value: Any) -> dict:
    """以格式化 JSON 保存产物。"""
    return save_artifact(
        context,
        filename,
        json.dumps(value, ensure_ascii=False, default=str, indent=2),
        content_type="application/json; charset=utf-8",
    )


def maybe_artifact(
    context: AgentContext,
    filename: str,
    value: Any,
    *,
    threshold: int | None = None,
    content_type: str = "application/json; charset=utf-8",
) -> dict | None:
    """超过阈值才落盘；返回值用于放进工具结果的 `artifact` 字段。"""
    services = get_services()
    limit = threshold or services.settings.offload_threshold_bytes
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, default=str)
    )
    if len(text.encode("utf-8")) < limit:
        return None
    return save_artifact(context, filename, text, content_type=content_type)
