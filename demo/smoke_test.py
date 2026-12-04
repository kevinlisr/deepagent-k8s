"""Demo 自测脚本。

运行::

    .venv/Scripts/python.exe -m demo.smoke_test

该脚本使用确定性 Fake Model，不需要真实模型 API Key 或外部服务，
覆盖 Agent 装配、子代理、工具调用、HITL 中断、审批恢复和本地写工具。
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from demo.builder import build_agent
from demo.config import DEMO_ROOT, DemoConfig
from demo.context import AgentContext
from demo.middleware import MemoryAuditSink
from demo.persistence import open_persistence
from demo.runtime import AgentRuntime
from demo.scenarios import get_scenario


class ScriptedModel(BaseChatModel):
    """按顺序返回预设 AIMessage 的模型，用于确定性集成测试。"""

    responses: list[AIMessage]
    index: int = 0

    @property
    def _llm_type(self) -> str:
        return "demo-scripted-model"

    def bind_tools(self, tools, **kwargs):  # noqa: ANN001, ANN201
        """Deep Agents 会调用 bind_tools；测试模型无需真正绑定。"""

        del tools, kwargs
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop=None,
        run_manager=None,
        **kwargs,
    ) -> ChatResult:
        """返回当前脚本响应并推进索引。"""

        del messages, stop, run_manager, kwargs
        response = self.responses[min(self.index, len(self.responses) - 1)]
        object.__setattr__(self, "index", self.index + 1)
        return ChatResult(generations=[ChatGeneration(message=response)])


class ApprovalModel(ScriptedModel):
    """用于触发 operator 子代理和审批的模型脚本。"""

    responses: list[AIMessage] = Field(
        default_factory=lambda: [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "args": {
                            "description": "创建一个 medium 优先级演示工单，标题为 smoke-test",
                            "subagent_type": "operator",
                        },
                        "id": "task-smoke-1",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_demo_ticket",
                        "args": {
                            "title": "smoke-test",
                            "detail": "由 demo.smoke_test 创建的审批测试工单",
                            "priority": "medium",
                        },
                        "id": "write-smoke-1",
                    }
                ],
            ),
            AIMessage(content="演示工单已创建。"),
            AIMessage(content="框架自测完成。"),
        ]
    )


async def run_smoke_test(persistence_mode: str = "memory") -> None:
    """执行一次完整的 HITL 审批恢复流程。"""

    with tempfile.TemporaryDirectory(prefix="deepagents-demo-") as temp_dir:
        config = DemoConfig(
            model=ApprovalModel(),
            persistence=persistence_mode,  # type: ignore[arg-type]
            data_dir=Path(temp_dir),
            skills_dir=DEMO_ROOT / "skills",
            max_tool_calls=20,
        )
        scenario = get_scenario("general", config)
        audit = MemoryAuditSink()

        async with open_persistence(config) as persistence:
            built = build_agent(
                scenario,
                config,
                model=config.model,
                checkpointer=persistence.checkpointer,
                store=persistence.store,
                audit=audit,
            )
            runtime = AgentRuntime(built, scenario)
            context = AgentContext(
                thread_id=f"smoke-thread-{persistence_mode}",
                run_id=f"smoke-run-{persistence_mode}",
                user_id="tester",
                tenant_id="smoke-tenant",
                role="operator",
                read_only=False,
            )

            first_events = [
                event
                async for event in runtime.stream(
                    thread_id=context.thread_id,
                    message="创建 smoke-test 演示工单",
                    context=context,
                )
            ]
            interrupts = [event for event in first_events if event["type"] == "interrupt"]
            assert interrupts, f"未产生审批中断: {first_events}"
            assert interrupts[0]["action_requests"][0]["name"] == "create_demo_ticket"

            resumed_events = [
                event
                async for event in runtime.resume(
                    thread_id=context.thread_id,
                    decisions=[{"type": "approve"}],
                    context=context,
                )
            ]
            assert any(
                event.get("type") == "run_status" and event.get("status") == "completed" for event in resumed_events
            ), resumed_events

            ticket_file = Path(temp_dir) / "tickets" / "smoke-tenant.jsonl"
            assert ticket_file.exists(), "审批后未写入演示工单"
            content = ticket_file.read_text(encoding="utf-8")
            assert "smoke-test" in content

            history = await runtime.history(context.thread_id)
            assert history["messages"], "checkpoint 中未保存消息历史"
            assert audit.events, "未产生审计事件"

    print(f"Demo 自测通过[{persistence_mode}]：装配、子代理、HITL、审批恢复、写入和审计均正常。")


if __name__ == "__main__":
    asyncio.run(run_smoke_test())
