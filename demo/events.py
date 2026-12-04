"""把 LangGraph 原始更新转换为稳定的前端事件。

业务前端不应该直接依赖 LangChain 消息类或 LangGraph update 结构。
所有流式输出在这里统一转换为可 JSON 序列化的事件，后续可以很方便地
映射到 SSE、WebSocket、CLI 或审计系统。
"""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage

from demo.scenarios.base import ScenarioSpec


def message_text(content: Any) -> str:
    """从字符串或多模态内容块中提取文本。"""

    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                text = block.get("text")
                if text and block.get("type") in {"text", "text_delta", "output_text"}:
                    parts.append(str(text))
        return "".join(parts)
    return str(content) if content is not None else ""


def safe_args(args: dict[str, Any], *, limit: int = 8_000) -> dict[str, Any]:
    """限制事件中的参数体积，避免大型文件直接进入前端。"""

    try:
        rendered = json.dumps(args, ensure_ascii=False, default=str)
        if len(rendered) > limit:
            return {"_truncated": rendered[:limit] + "..."}
        return json.loads(rendered)
    except Exception:
        return {"_raw": str(args)[:2_000]}


def extract_update_events(
    node: str,
    payload: Any,
    seen_message_ids: set[str],
) -> list[dict[str, Any]]:
    """从一个 LangGraph 节点更新中提取消息、工具调用和 todo 事件。"""

    if not isinstance(payload, dict):
        return []
    events: list[dict[str, Any]] = []

    todos = payload.get("todos")
    if isinstance(todos, list):
        events.append({"type": "todo", "node": node, "todos": todos})

    messages = payload.get("messages")
    if messages is None:
        return events
    if not isinstance(messages, list):
        messages = [messages]

    for message in messages:
        if isinstance(message, AIMessage):
            message_id = getattr(message, "id", None) or f"ai-{len(seen_message_ids)}"
            if message_id not in seen_message_ids:
                seen_message_ids.add(message_id)
                text = message_text(message.content)
                if text:
                    events.append(
                        {
                            "type": "assistant_message",
                            "node": node,
                            "message_id": message_id,
                            "content": text,
                        }
                    )
            for tool_call in getattr(message, "tool_calls", []) or []:
                events.append(
                    {
                        "type": "tool_call",
                        "node": node,
                        "tool_call_id": tool_call.get("id"),
                        "name": tool_call.get("name"),
                        "args": safe_args(dict(tool_call.get("args") or {})),
                    }
                )
        elif isinstance(message, ToolMessage):
            message_id = getattr(message, "id", None) or f"tool-{len(seen_message_ids)}"
            if message_id in seen_message_ids:
                continue
            seen_message_ids.add(message_id)
            events.append(
                {
                    "type": "tool_result",
                    "node": node,
                    "message_id": message_id,
                    "name": getattr(message, "name", None),
                    "status": getattr(message, "status", None),
                    "content": message_text(message.content)[:4_000],
                }
            )
    return events


def interrupt_event(
    interrupt: Any,
    scenario: ScenarioSpec,
) -> dict[str, Any] | None:
    """把 LangGraph Interrupt 转换为审批事件。"""

    value = getattr(interrupt, "value", None)
    interrupt_id = getattr(interrupt, "id", None)
    if value is None and isinstance(interrupt, dict):
        value = interrupt.get("value")
        interrupt_id = interrupt.get("id")
    if value is None:
        return None
    if not isinstance(value, dict):
        value = {"raw": str(value)}

    actions = value.get("action_requests") or []
    # 文件系统权限产生的 interrupt（如写 /memories/）不在 approval_rules 中，
    # 但它同样需要审批，因此默认按 L1 展示，而不是误标为 L0 只读。
    risk_levels = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        rule = scenario.approval_rules.get(str(action.get("name", "")))
        risk_levels.append(rule.risk_level if rule else "L1")
    return {
        "type": "interrupt",
        "interrupt_id": str(interrupt_id or ""),
        "action_requests": actions,
        "review_configs": value.get("review_configs") or [],
        "risk_levels": risk_levels,
        "message": "写操作等待人工审批，请提交 decisions",
    }
