"""Deep Agent 装配器。

业务场景只声明 ScenarioSpec，本模块统一完成以下基础设施装配：

- CompositeBackend：StateBackend + Skills 文件目录 + Memory Store；
- TodoListMiddleware：复杂任务规划；
- PolicyGuardMiddleware：策略、预算和审计；
- 子代理工具隔离；
- HITL 审批配置；
- Deep Agents 默认上下文压缩和工具调用修复。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from deepagents import FilesystemPermission, SubAgent, create_deep_agent
from deepagents.backends import (
    CompositeBackend,
    FilesystemBackend,
    StateBackend,
    StoreBackend,
)
from langchain.agents.middleware import TodoListMiddleware
from langchain.agents.middleware.types import ToolCallRequest

from demo.config import DemoConfig
from demo.context import AgentContext, context_from_runtime
from demo.middleware import (
    AuditSink,
    JsonlAuditSink,
    MemoryAuditSink,
    PolicyGuardMiddleware,
    ScenarioPolicy,
)
from demo.scenarios.base import ScenarioSpec, WorkerSpec

# 如果场景没有显式声明 general-purpose，框架会补一个带 PolicyGuard 的通用只读子代理。
# 这样可以避免 Deep Agents 自动生成一个不经过 Demo 策略/审计的默认子代理。
DEFAULT_GENERAL_PURPOSE_PROMPT = """你是通用只读调查子代理。

使用场景提供给你的工具完成独立调查；优先只读，不要执行未明确授权的变更。
返回事实、证据和结论；信息不足时明确说明，不编造。"""


@dataclass(slots=True)
class BuiltAgent:
    """装配完成后的 Agent 及其配套对象。"""

    agent: Any
    scenario: ScenarioSpec
    policy: ScenarioPolicy
    audit: AuditSink
    permissions: list[FilesystemPermission]


def default_permissions() -> list[FilesystemPermission]:
    """返回框架默认文件权限。

    规则按顺序匹配，第一条命中即生效：

    - Skills 是程序性知识，业务 Agent 只能读，不能改；
    - Memory 可以写，但必须经过人工审批；
    - 未匹配路径继续交给当前后端处理。
    """

    return [
        FilesystemPermission(
            operations=["write"],
            paths=["/skills/**"],
            mode="deny",
        ),
        FilesystemPermission(
            operations=["write"],
            paths=["/memories/**"],
            mode="interrupt",
        ),
    ]


def _memory_namespace(runtime: object) -> tuple[str, ...]:
    """按租户和用户隔离长期 Memory。

    StoreBackend 的 namespace 工厂由 LangGraph 传入 Runtime。这里不使用
    cluster_id 等业务字段，由未来场景通过 AgentContext.metadata 扩展。
    """

    context = context_from_runtime(runtime)
    if context is None:
        return ("demo-memory", "anonymous", "anonymous")
    return ("demo-memory", context.tenant_id, context.user_id)


def _approval_predicate(
    policy: ScenarioPolicy,
) -> Callable[[ToolCallRequest], bool]:
    """生成 HITL 的 ``when`` 谓词。

    当策略拒绝时返回 False，HITL 不弹出“批准了也无法执行”的审批；
    工具随后仍会经过 PolicyGuard，并由它返回结构化拒绝消息。
    当策略允许时返回 True，进入人工审批。
    """

    def should_interrupt(request: ToolCallRequest) -> bool:
        tool_name = str(request.tool_call.get("name", ""))
        args = dict(request.tool_call.get("args") or {})
        context = context_from_runtime(getattr(request, "runtime", None))
        decision = policy.check(context, tool_name, args)
        return decision.allowed

    return should_interrupt


def build_interrupt_config(
    scenario: ScenarioSpec,
    policy: ScenarioPolicy,
) -> dict[str, dict[str, Any]]:
    """把场景中的 ApprovalRule 转换为 HITL 配置。"""

    configs: dict[str, dict[str, Any]] = {}
    for tool_name, rule in scenario.approval_rules.items():
        configs[tool_name] = {
            "allowed_decisions": list(rule.allowed_decisions),
            "description": rule.description,
            "when": _approval_predicate(policy),
        }
    return configs


def _build_worker(
    worker,
    *,
    guard: PolicyGuardMiddleware,
    permissions: list[FilesystemPermission],
) -> SubAgent:
    """把 WorkerSpec 转换为 Deep Agents 的 SubAgent。"""

    spec: SubAgent = {
        "name": worker.name,
        "description": worker.description,
        "system_prompt": worker.system_prompt,
        "tools": list(worker.tools),
        "middleware": [guard],
        "permissions": permissions,
        "mode": worker.mode,
    }
    if worker.skills:
        spec["skills"] = list(worker.skills)
    return spec


def build_agent(
    scenario: ScenarioSpec,
    config: DemoConfig,
    *,
    model: Any | None = None,
    checkpointer: Any = None,
    store: Any = None,
    audit: AuditSink | None = None,
) -> BuiltAgent:
    """按场景声明构建一个 Deep Agent。

    Args:
        scenario:
            业务场景声明。构建前会执行基础校验。
        config:
            进程级配置。
        model:
            可选模型对象。为空时使用 ``config.model``。
        checkpointer:
            LangGraph checkpoint；HITL 和跨轮次恢复必须提供。
        store:
            LangGraph Store，用于跨线程 Memory。
        audit:
            审计接收器。为空时使用进程内审计，便于本地 Demo。

    Returns:
        BuiltAgent：已编译 Agent、策略、审计和权限对象。
    """

    scenario.validate()
    config.validate()
    audit_sink: AuditSink = audit or MemoryAuditSink()
    policy = ScenarioPolicy(scenario)
    guard = PolicyGuardMiddleware(
        policy,
        audit_sink,
        max_tool_calls=config.max_tool_calls,
    )
    permissions = default_permissions()

    backend = CompositeBackend(
        default=StateBackend(),
        routes={
            "/skills/": FilesystemBackend(
                root_dir=config.skills_dir,
                virtual_mode=True,
            ),
            "/memories/": StoreBackend(
                namespace=_memory_namespace,
                store=store,
            ),
        },
    )

    subagents = [_build_worker(worker, guard=guard, permissions=permissions) for worker in scenario.workers]
    # Deep Agents 在缺少 general-purpose 时会自动补一个默认子代理，
    # 但它不会经过本 Demo 的 PolicyGuard。显式补一个受控版本，确保策略和审计覆盖所有子代理。
    if not any(worker.name == "general-purpose" for worker in scenario.workers):
        general_worker = WorkerSpec(
            name="general-purpose",
            description="通用只读调查：处理不属于专用子代理的查询",
            system_prompt=DEFAULT_GENERAL_PURPOSE_PROMPT,
            tools=tuple(scenario.main_tools),
            skills=tuple(scenario.skills),
        )
        subagents.insert(
            0,
            _build_worker(general_worker, guard=guard, permissions=permissions),
        )
    interrupt_on = build_interrupt_config(scenario, policy)

    agent = create_deep_agent(
        model=model or config.model,
        tools=list(scenario.main_tools),
        system_prompt=scenario.main_prompt,
        # TodoListMiddleware 是可选规划能力；复杂任务建议启用。
        middleware=[TodoListMiddleware(), guard],
        subagents=subagents,
        skills=list(scenario.skills),
        memory=list(scenario.memory),
        permissions=permissions,
        # 顶层 interrupt_on 默认由声明式子代理继承。
        # 主 Agent 没有写工具，因此不会自行执行高影响动作。
        interrupt_on=interrupt_on or None,
        backend=backend,
        response_format=scenario.response_format,
        context_schema=AgentContext,
        checkpointer=checkpointer,
        store=store,
        debug=config.debug,
        name=f"demo-{scenario.name}",
    )
    return BuiltAgent(
        agent=agent,
        scenario=scenario,
        policy=policy,
        audit=audit_sink,
        permissions=permissions,
    )


def create_default_audit(config: DemoConfig) -> AuditSink:
    """根据配置创建审计接收器。

    文件模式适合展示真实落盘；测试可以直接使用 MemoryAuditSink。
    """

    if config.persistence == "memory":
        return MemoryAuditSink()
    return JsonlAuditSink(config.audit_path)
