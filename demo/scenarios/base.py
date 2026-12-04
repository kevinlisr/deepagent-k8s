"""业务场景声明模型。

业务开发者通过声明 ``ScenarioSpec`` 告诉框架：

- 主 Agent 是什么角色、拥有哪些只读工具；
- 有哪些子代理，每个子代理负责什么独立交付物；
- 哪些工具属于高影响操作，需要何种审批和风险等级；
- 是否需要 Skills、Memory 和结构化输出。

框架核心负责把这些声明装配成 Deep Agent，不需要业务代码重复处理
checkpoint、Store、中间件、HITL 和事件解析。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias

from langchain_core.tools import BaseTool

# 工具既可以是 LangChain BaseTool，也可以是普通 Python 函数。
ToolLike: TypeAlias = BaseTool | Callable[..., Any] | dict[str, Any]


@dataclass(frozen=True, slots=True)
class ApprovalRule:
    """声明一个需要人工审批的工具。

    PolicyGuard 会先执行确定性检查：

    - viewer 或只读上下文不能执行；
    - 当前角色不在 ``allowed_roles`` 中时拒绝；
    - 检查通过后才进入 HITL 中断。

    审批之后工具仍会再次经过 PolicyGuard，避免审批参数被修改后绕过策略。
    """

    risk_level: str = "L1"
    allowed_decisions: tuple[str, ...] = ("approve", "edit", "reject")
    description: str = "该操作会改变业务数据，需要人工确认"
    allowed_roles: frozenset[str] = field(default_factory=lambda: frozenset({"operator", "admin"}))


@dataclass(frozen=True, slots=True)
class WorkerSpec:
    """一个同步子代理的声明。

    ``mode=isolated`` 表示子代理拥有独立上下文，只把最终结果返回主 Agent。
    ``mode=fork`` 会复制主会话上下文，适合确有必要共享完整上下文的场景。
    Deep Agents 0.7.x 中 fork 子代理不能单独声明 skills，本框架会在构建时校验。
    """

    name: str
    description: str
    system_prompt: str
    tools: Sequence[ToolLike] = ()
    skills: Sequence[str] = ()
    mode: Literal["isolated", "fork"] = "isolated"


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    """一个完整业务场景的不可变声明。

    ``main_tools`` 只应放主协调 Agent 直接使用的工具。高影响写工具建议只给
    专门的 operator 子代理，从而形成清晰的工具权限边界。
    """

    name: str
    description: str
    main_prompt: str
    main_tools: Sequence[ToolLike] = ()
    workers: Sequence[WorkerSpec] = ()
    approval_rules: dict[str, ApprovalRule] = field(default_factory=dict)
    skills: Sequence[str] = ("/skills/",)
    memory: Sequence[str] = ("/memories/AGENTS.md",)
    response_format: Any | None = None

    def validate(self) -> None:
        """在构建 Agent 前检查明显错误的场景声明。"""

        if not self.name.strip():
            raise ValueError("ScenarioSpec.name 不能为空")
        if not self.main_prompt.strip():
            raise ValueError("ScenarioSpec.main_prompt 不能为空")

        worker_names: set[str] = set()
        for worker in self.workers:
            if worker.name in worker_names:
                raise ValueError(f"子代理名称重复: {worker.name}")
            worker_names.add(worker.name)
            if worker.mode == "fork" and worker.skills:
                raise ValueError(f"fork 子代理 {worker.name} 不能单独声明 skills")

        registered_names = {
            _tool_name(tool) for tool in [*self.main_tools, *(tool for worker in self.workers for tool in worker.tools)]
        }
        missing = set(self.approval_rules) - registered_names
        if missing:
            raise ValueError(f"审批规则引用了未注册工具: {', '.join(sorted(missing))}")

        # 高影响工具必须隔离在子代理中，否则默认 general-purpose 子代理
        # 可能在缺少策略守卫的情况下直接调用它。
        main_tool_names = {_tool_name(tool) for tool in self.main_tools}
        leaked = set(self.approval_rules) & main_tool_names
        if leaked:
            raise ValueError(
                "审批工具不能放在 main_tools 中，必须只暴露给受控子代理: "
                + ", ".join(sorted(leaked))
            )


def _tool_name(tool: ToolLike) -> str:
    """获取工具的可调用名称，兼容 BaseTool、函数和 JSON schema 字典。"""

    if isinstance(tool, BaseTool):
        return tool.name
    if isinstance(tool, dict):
        return str(tool.get("name") or tool.get("function", {}).get("name") or "")
    return str(getattr(tool, "__name__", type(tool).__name__))


def all_scenario_tools(scenario: ScenarioSpec) -> list[ToolLike]:
    """收集场景内所有自定义工具，供策略层建立允许清单。"""

    tools = list(scenario.main_tools)
    for worker in scenario.workers:
        tools.extend(worker.tools)
    return tools
