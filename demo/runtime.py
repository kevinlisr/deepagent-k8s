"""Deep Agent 运行时封装。

Runtime 负责把业务请求、运行上下文、流式事件、审批恢复和历史读取统一起来。
它不绑定 FastAPI，因此同一套核心可以用于：

- Web SSE / WebSocket；
- CLI；
- 后台任务；
- 自动化测试。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from demo.context import AgentContext, reset_context, set_context
from demo.events import extract_update_events, interrupt_event, message_text, safe_args
from demo.scenarios.base import ScenarioSpec


class AgentRuntime:
    """封装已编译 Deep Agent 的流式运行、恢复和历史读取。"""

    def __init__(self, built_agent: Any, scenario: ScenarioSpec) -> None:
        self.built_agent = built_agent
        self.agent = built_agent.agent
        self.scenario = scenario

    @staticmethod
    def config(thread_id: str) -> dict[str, Any]:
        """构造 LangGraph 配置。

        thread_id 是 checkpoint 的隔离键。同一会话跨轮次继续使用；
        新会话必须使用新的 thread_id。
        """

        return {"configurable": {"thread_id": thread_id}}

    async def stream(
        self,
        *,
        thread_id: str,
        message: str,
        context: AgentContext,
    ) -> AsyncIterator[dict[str, Any]]:
        """发送一条用户消息并输出框架统一事件。"""

        input_value = {"messages": [{"role": "user", "content": message}]}
        async for event in self._stream(
            thread_id=thread_id,
            input_value=input_value,
            context=context,
        ):
            yield event

    async def resume(
        self,
        *,
        thread_id: str,
        decisions: list[dict[str, Any]],
        context: AgentContext,
    ) -> AsyncIterator[dict[str, Any]]:
        """提交人工审批决策并恢复被中断的运行。

        LangGraph 会从 checkpoint 的 interrupt 点继续，不会重新执行此前
        已完成的节点。HITL 中间件会按 decisions 执行、修改或拒绝原工具调用。
        """

        async for event in self._stream(
            thread_id=thread_id,
            input_value=Command(resume={"decisions": decisions}),
            context=context,
        ):
            yield event

    async def _stream(
        self,
        *,
        thread_id: str,
        input_value: Any,
        context: AgentContext,
    ) -> AsyncIterator[dict[str, Any]]:
        """所有运行路径共用的流式实现。"""

        token = set_context(context)
        seen_message_ids: set[str] = set()
        emitted_interrupt_ids: set[str] = set()
        failed = False
        try:
            async for update in self.agent.astream(
                input_value,
                config=self.config(thread_id),
                context=context,
                stream_mode="updates",
            ):
                if not isinstance(update, dict):
                    continue

                # LangGraph 把中断信息放在 __interrupt__ 键中。
                if "__interrupt__" in update:
                    for interrupt in update.get("__interrupt__") or []:
                        event = interrupt_event(interrupt, self.scenario)
                        if not event:
                            continue
                        if event["interrupt_id"] in emitted_interrupt_ids:
                            continue
                        emitted_interrupt_ids.add(event["interrupt_id"])
                        event.update(self._event_context(context))
                        yield event
                    continue

                for node, payload in update.items():
                    # 工具调用修复等内部节点不需要展示给业务用户。
                    if node.startswith("__") or "PatchToolCallsMiddleware" in node:
                        continue
                    for event in extract_update_events(
                        node,
                        payload,
                        seen_message_ids,
                    ):
                        event.update(self._event_context(context))
                        yield event
        except Exception as exc:
            failed = True
            yield {
                "type": "error",
                "message": "Agent 运行失败",
                "error_class": type(exc).__name__,
                "error": str(exc),
                **self._event_context(context),
            }
            yield {
                "type": "run_status",
                "status": "failed",
                **self._event_context(context),
            }
            return
        finally:
            reset_context(token)

        # 流结束后再次读取快照，避免漏掉 HITL 中断。
        snapshot = await self.agent.aget_state(self.config(thread_id))
        interrupts = list(getattr(snapshot, "interrupts", ()) or ())
        for interrupt in interrupts:
            event = interrupt_event(interrupt, self.scenario)
            if not event or event["interrupt_id"] in emitted_interrupt_ids:
                continue
            event.update(self._event_context(context))
            yield event

        if not interrupts and not failed:
            yield {
                "type": "run_status",
                "status": "completed",
                **self._event_context(context),
            }

    async def history(self, thread_id: str) -> dict[str, Any]:
        """读取 thread 的持久化消息、todo 和待审批中断。"""

        snapshot = await self.agent.aget_state(self.config(thread_id))
        values = snapshot.values or {}
        serialized: list[dict[str, Any]] = []
        for message in values.get("messages", []) or []:
            if isinstance(message, HumanMessage):
                serialized.append({"role": "user", "content": message_text(message.content)})
            elif isinstance(message, AIMessage):
                serialized.append(
                    {
                        "role": "assistant",
                        "content": message_text(message.content),
                        "tool_calls": [
                            {
                                "name": call.get("name"),
                                "args": safe_args(dict(call.get("args") or {})),
                            }
                            for call in (getattr(message, "tool_calls", []) or [])
                        ],
                    }
                )
            elif isinstance(message, ToolMessage):
                serialized.append(
                    {
                        "role": "tool",
                        "name": getattr(message, "name", None),
                        "status": getattr(message, "status", None),
                        "content": message_text(message.content)[:2_000],
                    }
                )

        interrupts = [
            event
            for interrupt in (getattr(snapshot, "interrupts", ()) or ())
            if (event := interrupt_event(interrupt, self.scenario))
        ]
        return {
            "thread_id": thread_id,
            "messages": serialized,
            "todos": values.get("todos", []),
            "interrupts": interrupts,
            "status": "interrupted" if interrupts else "idle",
        }

    @staticmethod
    def _event_context(context: AgentContext) -> dict[str, str]:
        """为每个事件附加最小追踪字段。"""

        return {
            "thread_id": context.thread_id,
            "run_id": context.run_id,
            "request_id": context.request_id or "",
        }
