"""工具策略与审计中间件。

`OpsGuardMiddleware` 包裹每一次工具调用：
1. 检查单次运行的工具调用预算；
2. 调用 PolicyEngine 做确定性安全校验，拒绝时返回结构化 ToolMessage；
3. 执行工具并记录耗时；
4. 成功/失败都写入审计；
5. 对工具结果再做一次脱敏（防御性，工具层通常已脱敏）。

无论同步还是异步调用路径，行为保持一致。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from langchain.agents.middleware.types import AgentMiddleware, ToolCallRequest
from langchain_core.messages import ToolMessage

from app.agent.context import maybe_get_context
from app.agent.policies import PolicyEngine
from app.audit import AuditService
from app.k8s.redaction import redact_text


class OpsGuardMiddleware(AgentMiddleware):
    """工具执行前的策略检查与执行后的审计记录。"""

    name = "OpsGuardMiddleware"

    def __init__(self, policy: PolicyEngine, audit: AuditService, max_tool_calls: int = 40) -> None:
        """注入策略、审计服务和单次运行的工具调用预算。"""
        super().__init__()
        self.policy = policy
        self.audit = audit
        self.max_tool_calls = max_tool_calls

    def _budget_error(self, request: ToolCallRequest, context) -> ToolMessage | None:
        """累计工具调用次数；超过预算时返回错误消息而不是抛异常。"""
        context.tool_call_count += 1
        if context.tool_call_count <= self.max_tool_calls:
            return None
        return ToolMessage(
            content=json.dumps(
                {
                    "ok": False,
                    "error_code": "TOOL_BUDGET_EXCEEDED",
                    "message": f"单次运行的工具调用次数超过上限 {self.max_tool_calls}",
                    "hint": "请缩小任务范围，或拆分为多次会话",
                    "retryable": False,
                },
                ensure_ascii=False,
            ),
            name=request.tool_call.get("name", "unknown"),
            tool_call_id=request.tool_call.get("id", ""),
            status="error",
        )

    async def awrap_tool_call(self, request: ToolCallRequest, handler):
        """异步工具调用路径（FastAPI + astream 使用此路径）。"""
        context = maybe_get_context()
        tool_name = request.tool_call.get("name", "unknown")
        args = request.tool_call.get("args", {}) or {}

        # 没有运行时上下文时直接拒绝，避免在无身份/无权限信息下执行工具
        if context is None:
            return ToolMessage(
                content=json.dumps(
                    {"ok": False, "error_code": "NO_CONTEXT", "message": "缺少运行时上下文"},
                    ensure_ascii=False,
                ),
                name=tool_name,
                tool_call_id=request.tool_call.get("id", ""),
                status="error",
            )

        budget_error = self._budget_error(request, context)
        if budget_error is not None:
            return budget_error

        decision = self.policy.check_tool_call(context, tool_name, args)
        if not decision.allowed:
            # 策略拒绝也写入审计，便于追踪“为什么没有执行”
            await asyncio.to_thread(
                self.audit.record,
                event_type="policy_denied",
                user_id=context.user_id,
                username=context.username,
                cluster_id=context.cluster_id,
                thread_id=context.thread_id,
                run_id=context.run_id,
                tool_name=tool_name,
                risk_level=decision.risk_level,
                payload={
                    "args": args,
                    "code": decision.code,
                    "reason": decision.reason,
                    "details": decision.details,
                },
                success=False,
            )
            return ToolMessage(
                content=json.dumps(
                    {
                        "ok": False,
                        "error_code": decision.code,
                        "message": decision.reason,
                        "hint": "该操作被安全策略拒绝；如确需执行，请调整集群/命名空间配置或联系管理员",
                        "risk_level": decision.risk_level,
                    },
                    ensure_ascii=False,
                ),
                name=tool_name,
                tool_call_id=request.tool_call.get("id", ""),
                status="error",
            )

        started = time.perf_counter()
        try:
            result = await handler(request)
        except Exception as exc:
            # 工具内部异常：记录失败审计后继续向上抛，让 LangGraph 按工具错误处理
            duration_ms = int((time.perf_counter() - started) * 1000)
            await asyncio.to_thread(
                self.audit.record,
                event_type="tool_call",
                user_id=context.user_id,
                username=context.username,
                cluster_id=context.cluster_id,
                thread_id=context.thread_id,
                run_id=context.run_id,
                tool_name=tool_name,
                risk_level=decision.risk_level,
                payload={"args": args, "error": str(exc)},
                success=False,
                duration_ms=duration_ms,
            )
            raise

        duration_ms = int((time.perf_counter() - started) * 1000)
        summary = _tool_result_summary(result)
        await asyncio.to_thread(
            self.audit.record,
            event_type="tool_call",
            user_id=context.user_id,
            username=context.username,
            cluster_id=context.cluster_id,
            thread_id=context.thread_id,
            run_id=context.run_id,
            tool_name=tool_name,
            risk_level=decision.risk_level,
            payload={"args": args, "result": summary},
            success=True,
            duration_ms=duration_ms,
        )
        return _redact_result(result)

    def wrap_tool_call(self, request: ToolCallRequest, handler):
        """同步工具调用路径（兼容同步 invoke）。逻辑与异步版本一致。"""
        context = maybe_get_context()
        tool_name = request.tool_call.get("name", "unknown")
        args = request.tool_call.get("args", {}) or {}
        if context is None:
            return ToolMessage(
                content=json.dumps(
                    {"ok": False, "error_code": "NO_CONTEXT", "message": "缺少运行时上下文"},
                    ensure_ascii=False,
                ),
                name=tool_name,
                tool_call_id=request.tool_call.get("id", ""),
                status="error",
            )
        budget_error = self._budget_error(request, context)
        if budget_error is not None:
            return budget_error
        decision = self.policy.check_tool_call(context, tool_name, args)
        if not decision.allowed:
            return ToolMessage(
                content=json.dumps(
                    {
                        "ok": False,
                        "error_code": decision.code,
                        "message": decision.reason,
                        "risk_level": decision.risk_level,
                    },
                    ensure_ascii=False,
                ),
                name=tool_name,
                tool_call_id=request.tool_call.get("id", ""),
                status="error",
            )
        started = time.perf_counter()
        try:
            result = handler(request)
        except Exception as exc:
            self.audit.record(
                event_type="tool_call",
                user_id=context.user_id,
                username=context.username,
                cluster_id=context.cluster_id,
                thread_id=context.thread_id,
                run_id=context.run_id,
                tool_name=tool_name,
                risk_level=decision.risk_level,
                payload={"args": args, "error": str(exc)},
                success=False,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            raise
        self.audit.record(
            event_type="tool_call",
            user_id=context.user_id,
            username=context.username,
            cluster_id=context.cluster_id,
            thread_id=context.thread_id,
            run_id=context.run_id,
            tool_name=tool_name,
            risk_level=decision.risk_level,
            payload={"args": args, "result": _tool_result_summary(result)},
            success=True,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        return _redact_result(result)


def _tool_result_summary(result: Any) -> Any:
    """为审计生成简短结果摘要，避免把完整日志写进数据库。"""
    if isinstance(result, ToolMessage):
        content = result.content
    else:
        content = result
    if isinstance(content, str):
        return redact_text(content, max_length=2000)
    return content


def _redact_result(result: Any) -> Any:
    """对工具返回内容做最终脱敏（字符串或 ToolMessage 内容）。"""
    if isinstance(result, ToolMessage):
        content = result.content
        if isinstance(content, str):
            result.content = redact_text(content)
        elif isinstance(content, list):
            result.content = [
                redact_text(item) if isinstance(item, str) else item for item in content
            ]
        return result
    if isinstance(result, str):
        return redact_text(result)
    return result
