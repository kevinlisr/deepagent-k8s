"""可复用的 Deep Agents 框架演示包。

这个包与具体的 Kubernetes 业务解耦，主要用于展示并复用以下能力：

1. 主协调 Agent 与显式声明的子代理；
2. 工具调用前的确定性策略、预算控制和审计；
3. Skills、Memory、线程级文件和持久化 Store；
4. LangGraph checkpoint、流式事件、中断恢复和会话历史；
5. Human-in-the-loop（HITL）审批；
6. 面向不同业务场景的插件式 ScenarioSpec。

后续业务开发时，建议优先新增 ``demo/scenarios`` 下的场景，
而不是直接修改框架核心。
"""

from demo.config import DemoConfig
from demo.context import AgentContext
from demo.runtime import AgentRuntime
from demo.scenarios.base import (
    ApprovalRule,
    ScenarioSpec,
    ToolLike,
    WorkerSpec,
)

__all__ = [
    "AgentContext",
    "AgentRuntime",
    "ApprovalRule",
    "DemoConfig",
    "ScenarioSpec",
    "ToolLike",
    "WorkerSpec",
]

__version__ = "0.1.0"
