"""单次 Agent 运行使用的上下文。

这个对象通过 LangGraph 的 ``context`` 参数传入，不会被自动写入对话消息，
因此适合放置用户身份、租户、权限和运行标识等不适合暴露给模型的元数据。
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass, field


@dataclass(slots=True)
class AgentContext:
    """一次运行的身份与安全上下文。

    ``tool_call_count`` 是本进程内的可变预算计数器。生产系统中如果需要
    跨进程、跨重启的强预算，应将该字段持久化到 Run 状态。
    """

    thread_id: str
    run_id: str
    user_id: str
    tenant_id: str = "default"
    role: str = "viewer"
    read_only: bool = True
    request_id: str | None = None
    tool_call_count: int = 0
    metadata: dict[str, str] = field(default_factory=dict)


_CURRENT_CONTEXT: ContextVar[AgentContext | None] = ContextVar(
    "demo_agent_context",
    default=None,
)


def set_context(context: AgentContext) -> Token:
    """设置当前异步任务上下文，并返回可恢复的 Token。"""

    return _CURRENT_CONTEXT.set(context)


def reset_context(token: Token) -> None:
    """恢复之前保存的上下文，避免请求间串数据。"""

    _CURRENT_CONTEXT.reset(token)


def get_context() -> AgentContext:
    """获取当前上下文；未初始化时直接失败，避免无身份执行工具。"""

    context = _CURRENT_CONTEXT.get()
    if context is None:
        raise RuntimeError("AgentContext 尚未初始化")
    return context


def maybe_get_context() -> AgentContext | None:
    """获取当前上下文；允许为空，供中间件做防御性判断。"""

    return _CURRENT_CONTEXT.get()


def context_from_runtime(runtime: object | None) -> AgentContext | None:
    """从 LangGraph Runtime 或工具请求中提取本框架的上下文。

    Deep Agents 的不同 hook 在不同版本里可能把上下文放在
    ``runtime.context`` 或请求对象的 ``runtime.context`` 中。这里统一兼容，
    同时保留 ContextVar 作为工具函数内的读取方式。
    """

    if runtime is None:
        return maybe_get_context()
    value = getattr(runtime, "context", None)
    if isinstance(value, AgentContext):
        return value
    return maybe_get_context()
