"""框架级工具策略、预算与审计中间件。

不要依赖系统提示词充当安全边界。无论模型输出什么，工具真正执行前都必须
经过这里。这里提供的是 Demo 级确定性执行点，生产项目可以替换为
OPA/Cedar/业务策略中心，但仍应保留同一个拦截位置。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from langchain.agents.middleware.types import AgentMiddleware, ToolCallRequest
from langchain_core.messages import ToolMessage

from demo.context import AgentContext, context_from_runtime
from demo.scenarios.base import ScenarioSpec, _tool_name, all_scenario_tools

# 这些是 Deep Agents 自带的安全工具。execute 不在其中：
# Demo 不开放任意 Shell，生产代码执行应使用隔离沙箱。
INTERNAL_SAFE_TOOLS = {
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


class AuditSink(Protocol):
    """审计接收器协议。

    实现方可以写 JSONL、数据库、消息队列或外部审计系统。
    框架会在每次工具调用、策略拒绝和异常时写入事件。
    """

    def record(self, event: dict[str, Any]) -> None:
        """持久化一条审计事件。"""


class MemoryAuditSink:
    """进程内审计接收器，适合测试和交互式 Demo。"""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record(self, event: dict[str, Any]) -> None:
        """保存一份事件副本，避免调用方后续修改。"""

        with self._lock:
            self.events.append(json.loads(json.dumps(event, default=str)))


class JsonlAuditSink:
    """追加式 JSONL 审计接收器。

    这里使用严格模式：磁盘写入失败会阻止工具执行。生产系统建议改为
    durable outbox，但不应无日志地吞掉审计错误。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def record(self, event: dict[str, Any]) -> None:
        """将事件追加到审计文件。"""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False, default=str)
        with self._lock, self.path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """一次工具策略检查的结果。"""

    allowed: bool
    code: str
    reason: str
    risk_level: str = "L0"


class ScenarioPolicy:
    """根据 ScenarioSpec 做通用工具策略判断。

    业务可以在此类之外增加自己的 Policy，但建议继续返回相同的
    ``PolicyDecision``，便于 HITL、审计和错误事件共用。
    """

    def __init__(self, scenario: ScenarioSpec) -> None:
        self.scenario = scenario
        self.allowed_custom_tools = {_tool_name(tool) for tool in all_scenario_tools(scenario)}
        self.approval_rules = scenario.approval_rules

    def check(
        self,
        context: AgentContext | None,
        tool_name: str,
        args: dict[str, Any],
    ) -> PolicyDecision:
        """检查工具是否允许执行，以及是否需要审批。"""

        del args  # Demo 策略不检查工具内部参数；本行保留明确扩展位置。
        if tool_name in INTERNAL_SAFE_TOOLS:
            return PolicyDecision(True, "OK", "框架内置工具", "L0")
        if tool_name == "execute":
            return PolicyDecision(
                False,
                "EXECUTE_DENIED",
                "Demo 未启用沙箱，禁止执行 Shell",
                "L4",
            )
        if tool_name not in self.allowed_custom_tools:
            return PolicyDecision(
                False,
                "UNKNOWN_TOOL",
                f"工具 {tool_name} 不在当前场景允许清单中",
                "L2",
            )
        if context is None:
            return PolicyDecision(False, "NO_CONTEXT", "缺少运行上下文", "L2")

        rule = self.approval_rules.get(tool_name)
        if rule is None:
            return PolicyDecision(True, "OK", "只读或普通工具", "L0")
        if context.read_only or context.role == "viewer":
            return PolicyDecision(
                False,
                "READ_ONLY",
                "当前用户或会话处于只读模式",
                rule.risk_level,
            )
        if context.role not in rule.allowed_roles:
            return PolicyDecision(
                False,
                "ROLE_DENIED",
                f"角色 {context.role} 无权执行 {tool_name}",
                rule.risk_level,
            )
        return PolicyDecision(
            True,
            "APPROVAL_REQUIRED",
            "策略允许，等待人工审批",
            rule.risk_level,
        )


def _request_context(request: ToolCallRequest) -> AgentContext | None:
    """优先从 LangGraph Runtime 读取上下文，失败时回退到 ContextVar。"""

    return context_from_runtime(getattr(request, "runtime", None))


def _short(value: Any, limit: int = 2_000) -> Any:
    """截断审计参数或结果，避免完整日志进入审计表。"""

    try:
        rendered = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        rendered = str(value)
    if len(rendered) <= limit:
        return value
    return rendered[:limit] + "\n...[truncated]"


def _tool_error(
    request: ToolCallRequest,
    *,
    code: str,
    message: str,
    risk_level: str = "L0",
) -> ToolMessage:
    """构造 LangChain 可理解的工具错误消息。"""

    tool_call = request.tool_call
    return ToolMessage(
        content=json.dumps(
            {
                "ok": False,
                "error_code": code,
                "message": message,
                "risk_level": risk_level,
            },
            ensure_ascii=False,
        ),
        name=tool_call.get("name", "unknown"),
        tool_call_id=tool_call.get("id", ""),
        status="error",
    )


def _audit_payload(
    *,
    context: AgentContext,
    event_type: str,
    tool_name: str,
    args: dict[str, Any],
    risk_level: str,
    success: bool,
    duration_ms: int | None = None,
    result: Any = None,
    error: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """组装一条框架无关的审计事件。"""

    payload: dict[str, Any] = {
        "event_type": event_type,
        "timestamp": time.time(),
        "thread_id": context.thread_id,
        "run_id": context.run_id,
        "request_id": context.request_id,
        "tenant_id": context.tenant_id,
        "user_id": context.user_id,
        "role": context.role,
        "tool_name": tool_name,
        "risk_level": risk_level,
        "success": success,
        "args": _short(args),
        "duration_ms": duration_ms,
    }
    if result is not None:
        payload["result"] = _short(result)
    if error:
        payload["error"] = _short(error)
    if metadata:
        payload["metadata"] = _short(metadata)
    return payload


class PolicyGuardMiddleware(AgentMiddleware):
    """工具执行前策略检查、预算控制和审计中间件。"""

    name = "DemoPolicyGuardMiddleware"

    def __init__(
        self,
        policy: ScenarioPolicy,
        audit: AuditSink,
        *,
        max_tool_calls: int,
    ) -> None:
        super().__init__()
        self.policy = policy
        self.audit = audit
        self.max_tool_calls = max_tool_calls

    async def awrap_tool_call(self, request: ToolCallRequest, handler):
        """异步工具执行路径，FastAPI 和 ``astream`` 默认走这里。"""

        context = _request_context(request)
        tool_name = str(request.tool_call.get("name", "unknown"))
        args = dict(request.tool_call.get("args") or {})
        if context is None:
            return _tool_error(
                request,
                code="NO_CONTEXT",
                message="缺少 AgentContext，拒绝执行工具",
                risk_level="L2",
            )

        context.tool_call_count += 1
        if context.tool_call_count > self.max_tool_calls:
            return _tool_error(
                request,
                code="TOOL_BUDGET_EXCEEDED",
                message=f"本次运行工具调用超过上限 {self.max_tool_calls}",
                risk_level="L1",
            )

        decision = self.policy.check(context, tool_name, args)
        if not decision.allowed:
            try:
                await asyncio.to_thread(
                    self.audit.record,
                    _audit_payload(
                        context=context,
                        event_type="policy_denied",
                        tool_name=tool_name,
                        args=args,
                        risk_level=decision.risk_level,
                        success=False,
                        error=decision.reason,
                        metadata={"code": decision.code},
                    ),
                )
            except Exception as exc:
                return _tool_error(
                    request,
                    code="AUDIT_FAILED",
                    message=f"策略拒绝且审计写入失败: {exc}",
                    risk_level=decision.risk_level,
                )
            return _tool_error(
                request,
                code=decision.code,
                message=decision.reason,
                risk_level=decision.risk_level,
            )

        started = time.perf_counter()
        try:
            result = await handler(request)
        except Exception as exc:
            await asyncio.to_thread(
                self.audit.record,
                _audit_payload(
                    context=context,
                    event_type="tool_error",
                    tool_name=tool_name,
                    args=args,
                    risk_level=decision.risk_level,
                    success=False,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    error=str(exc),
                ),
            )
            raise

        await asyncio.to_thread(
            self.audit.record,
            _audit_payload(
                context=context,
                event_type="tool_call",
                tool_name=tool_name,
                args=args,
                risk_level=decision.risk_level,
                success=True,
                duration_ms=int((time.perf_counter() - started) * 1000),
                result=getattr(result, "content", result),
            ),
        )
        return result

    def wrap_tool_call(self, request: ToolCallRequest, handler):
        """同步工具执行路径。

        Demo 的运行时以异步为主，但保留同步实现，避免业务代码调用
        ``invoke`` 时完全绕开策略和审计。
        """

        context = _request_context(request)
        tool_name = str(request.tool_call.get("name", "unknown"))
        args = dict(request.tool_call.get("args") or {})
        if context is None:
            return _tool_error(
                request,
                code="NO_CONTEXT",
                message="缺少 AgentContext，拒绝执行工具",
                risk_level="L2",
            )

        context.tool_call_count += 1
        if context.tool_call_count > self.max_tool_calls:
            return _tool_error(
                request,
                code="TOOL_BUDGET_EXCEEDED",
                message=f"本次运行工具调用超过上限 {self.max_tool_calls}",
            )

        decision = self.policy.check(context, tool_name, args)
        if not decision.allowed:
            try:
                self.audit.record(
                    _audit_payload(
                        context=context,
                        event_type="policy_denied",
                        tool_name=tool_name,
                        args=args,
                        risk_level=decision.risk_level,
                        success=False,
                        error=decision.reason,
                        metadata={"code": decision.code},
                    )
                )
            except Exception as exc:
                return _tool_error(
                    request,
                    code="AUDIT_FAILED",
                    message=f"策略拒绝且审计写入失败: {exc}",
                    risk_level=decision.risk_level,
                )
            return _tool_error(
                request,
                code=decision.code,
                message=decision.reason,
                risk_level=decision.risk_level,
            )

        started = time.perf_counter()
        try:
            result = handler(request)
        except Exception as exc:
            self.audit.record(
                _audit_payload(
                    context=context,
                    event_type="tool_error",
                    tool_name=tool_name,
                    args=args,
                    risk_level=decision.risk_level,
                    success=False,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    error=str(exc),
                )
            )
            raise

        self.audit.record(
            _audit_payload(
                context=context,
                event_type="tool_call",
                tool_name=tool_name,
                args=args,
                risk_level=decision.risk_level,
                success=True,
                duration_ms=int((time.perf_counter() - started) * 1000),
                result=getattr(result, "content", result),
            )
        )
        return result
