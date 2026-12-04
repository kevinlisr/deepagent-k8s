"""请求级 Agent 上下文。

一次对话运行（run）对应一个 AgentContext，保存用户身份、目标集群、命名空间权限、
是否只读以及本轮工具调用次数等信息。工具和中间件通过 ContextVar 读取它，
避免把敏感或运行时参数直接塞进模型 prompt。

使用 ContextVar 而不是全局变量的原因：
- 多用户并发时，每个异步任务拥有独立的上下文副本；
- 主 Agent 与子代理之间可以自动传播同一份上下文；
- 请求结束后通过 reset 恢复，不会串到下一次请求。
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass, field


@dataclass
class AgentContext:
    """单次运行所需的全部身份与权限信息。"""

    user_id: int  # 发起运行的用户 ID
    username: str  # 用户名，用于审计
    role: str  # admin / operator / viewer
    cluster_id: int  # 目标集群 ID，工具据此选择 K8s 客户端
    cluster_name: str  # 集群名称，仅用于提示和审计
    environment: str  # dev / staging / prod
    thread_id: str  # 会话 ID，同时也是 LangGraph 的 thread_id
    run_id: str  # 本次运行 ID，用于审批与审计关联
    read_only: bool  # 集群只读或 viewer 角色时为 True，写工具会被拒绝
    allowed_namespaces: list[str] = field(default_factory=list)  # 命名空间白名单；空表示不限制
    protected_namespaces: list[str] = field(default_factory=list)  # 受保护命名空间，禁止写操作
    request_id: str | None = None  # 可选的请求追踪 ID
    tool_call_count: int = 0  # 本轮已执行的工具调用次数，用于限制预算


# 默认值为 None，便于在工具中区分“尚未初始化”和“已初始化但字段为空”
_current_context: ContextVar[AgentContext | None] = ContextVar(
    "k8sops_agent_context", default=None
)


def set_context(context: AgentContext) -> Token:
    """设置当前异步上下文的 AgentContext，并返回用于恢复的 Token。"""
    return _current_context.set(context)


def reset_context(token: Token) -> None:
    """请求结束时恢复之前的上下文，防止上下文泄漏到其他请求。"""
    _current_context.reset(token)


def get_context() -> AgentContext:
    """获取当前上下文；未初始化时直接报错，避免工具在无权限信息下执行。"""
    context = _current_context.get()
    if context is None:
        raise RuntimeError("Agent context 未初始化")
    return context


def maybe_get_context() -> AgentContext | None:
    """获取当前上下文；允许为空，供中间件的防御性判断使用。"""
    return _current_context.get()
