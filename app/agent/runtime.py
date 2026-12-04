"""Deep Agents 运行时：Agent 装配、流式事件与审批恢复。

核心职责：
- 用 `create_deep_agent()` 组装主协调器、5 个子代理、Skills/Memory 和 HITL；
- 为写工具生成 `interrupt_on` 配置，并让确定性策略决定“是否需要弹审批”；
- 把 LangGraph 的原始更新转换为前端可消费的事件流；
- 支持审批通过/拒绝/修改参数后的 `Command(resume=...)` 恢复。
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from deepagents import FilesystemPermission, SubAgent, create_deep_agent
from deepagents.backends import (
    CompositeBackend,
    FilesystemBackend,
    StateBackend,
    StoreBackend,
)
from langchain.agents.middleware import TodoListMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from app.agent.context import AgentContext, maybe_get_context
from app.agent.middleware import OpsGuardMiddleware
from app.agent.policies import PolicyEngine
from app.agent.prompts import (
    DIAGNOSTICIAN_PROMPT,
    EXPLORER_PROMPT,
    GENERAL_PURPOSE_PROMPT,
    MAIN_PROMPT,
    MANIFEST_ENGINEER_PROMPT,
    OPERATOR_PROMPT,
)
from app.audit import AuditService
from app.config import Settings
from app.k8s.redaction import redact_text
from app.tools import ALL_READ_TOOLS, WRITE_TOOLS

logger = logging.getLogger(__name__)


def _make_interrupt_config(policy: PolicyEngine) -> dict:
    """为所有写工具生成 HITL 审批配置。

    关键点：`when` 谓词会先跑一遍确定性策略。
    - 策略允许：返回 True，弹出审批卡片；
    - 策略已拒绝（只读集群、受保护命名空间、viewer 角色、禁止资源等）：
      返回 False，不弹审批，由 OpsGuardMiddleware 直接向模型返回策略错误。

    这样可以避免“用户审批了一个永远不可能执行的操作”。
    """

    def predicate(tool_name: str):
        """为某个写工具生成 HITL `when` 谓词。"""
        def should_interrupt(request) -> bool:
            """策略允许才中断审批；策略已拒绝则跳过审批直接报错。"""
            context = maybe_get_context()
            if context is None:
                # 没有上下文时宁可要求审批，不能放行
                return True
            args = getattr(request, "tool_call", {}).get("args", {}) or {}
            return policy.check_tool_call(context, tool_name, args).allowed

        return should_interrupt

    return {
        tool.name: {
            "allowed_decisions": ["approve", "edit", "reject"],
            "description": f"Kubernetes 写操作 {tool.name} 需要人工审批",
            "when": predicate(tool.name),
        }
        for tool in WRITE_TOOLS
    }


def _memory_namespace(runtime: Any) -> tuple[str, ...]:
    """StoreBackend 的命名空间：按用户 + 集群隔离 Memory。

    LangGraph 运行时会把 AgentContext 放到 `runtime.context`，
    这里同时兼容对象和 dict 两种形式。
    """
    context = getattr(runtime, "context", None)
    if isinstance(context, dict):
        user_id = context.get("user_id", "anonymous")
        cluster_id = context.get("cluster_id", "unknown")
    else:
        user_id = getattr(context, "user_id", "anonymous")
        cluster_id = getattr(context, "cluster_id", "unknown")
    return ("memories", str(user_id), str(cluster_id))


def _read_permissions() -> list[FilesystemPermission]:
    """文件系统权限：Skills 只读，Memory 可写。

    未匹配的路径默认允许，但默认后端是线程级 StateBackend，
    不会接触宿主机文件系统；Skills 路由使用独立的 FilesystemBackend。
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
            mode="allow",
        ),
    ]


class AgentRuntime:
    """封装一次应用生命周期内的 Deep Agent。"""

    def __init__(
        self,
        *,
        settings: Settings,
        policy: PolicyEngine,
        audit: AuditService,
        checkpointer: Any,
        store: Any,
        model: Any | None = None,
    ) -> None:
        """保存依赖并立即构建一次 Agent（进程内复用）。"""
        self.settings = settings
        self.policy = policy
        self.audit = audit
        self.checkpointer = checkpointer
        self.store = store
        # 测试时可以传入 FakeChatModel；生产使用配置中的 provider:model 字符串
        self.model = model or settings.llm_model
        self.agent = self._build()

    def _build(self):
        """装配 Deep Agent。

        路径设计：
        - `/skills/`   → 只读文件系统目录，存放故障 SOP；
        - `/memories/` → LangGraph Store，按用户+集群持久化；
        - 其他路径     → StateBackend，随会话线程存活，只用于临时草稿。
        """
        backend = CompositeBackend(
            default=StateBackend(),
            routes={
                "/skills/": FilesystemBackend(
                    root_dir=self.settings.skills_dir, virtual_mode=True
                ),
                "/memories/": StoreBackend(
                    namespace=_memory_namespace,
                    store=self.store,
                ),
            },
        )
        # 所有 Agent 共享同一套策略与审计中间件
        guard = OpsGuardMiddleware(
            self.policy, self.audit, max_tool_calls=self.settings.max_tool_calls_per_run
        )
        permissions = _read_permissions()

        def subagent(
            name: str,
            description: str,
            prompt: str,
            tools: list,
            *,
            skills: bool = False,
            interrupt_on: dict | None = None,
        ) -> SubAgent:
            """构造声明式子代理的公共字段。"""
            spec: SubAgent = {
                "name": name,
                "description": description,  # 主 Agent 依据 description 决定何时委派
                "system_prompt": prompt,
                "tools": tools,
                "middleware": [guard],
                "permissions": permissions,
            }
            if skills:
                spec["skills"] = ["/skills/"]
            if interrupt_on:
                spec["interrupt_on"] = interrupt_on
            return spec

        subagents: list[SubAgent] = [
            # 通用只读调查，也是默认 general-purpose 子代理的显式替代，
            # 避免 Deep Agents 自动生成一个没有 OpsGuardMiddleware 的宽权限子代理。
            subagent(
                "general-purpose",
                "通用只读调查：资源状态、日志、事件、关系等不属于专用子代理的问题。",
                GENERAL_PURPOSE_PROMPT,
                ALL_READ_TOOLS,
            ),
            subagent(
                "explorer",
                "只读资源探查：查询 Deployment/Pod/Service/Ingress/Node/PVC，追踪资源关系，采集事件和日志。",
                EXPLORER_PROMPT,
                ALL_READ_TOOLS,
            ),
            subagent(
                "diagnostician",
                "故障诊断：对 CrashLoopBackOff、Pending、OOMKilled、Service 无 Endpoint、PVC 未绑定、节点异常等做根因分析，输出带证据的报告。",
                DIAGNOSTICIAN_PROMPT,
                ALL_READ_TOOLS,
                skills=True,
            ),
            subagent(
                "manifest-engineer",
                "清单工程：根据需求生成 YAML，调用 validate/diff，返回 Dry-Run、Diff 和影响分析；不执行变更。",
                MANIFEST_ENGINEER_PROMPT,
                ALL_READ_TOOLS,
            ),
            # operator 是唯一持有写工具的子代理，所有写工具都配置 HITL
            subagent(
                "operator",
                "变更执行：唯一允许执行 Kubernetes 写操作的子代理；所有写工具都会触发人工审批，执行后验证结果。",
                OPERATOR_PROMPT,
                [*ALL_READ_TOOLS, *WRITE_TOOLS],
                interrupt_on=_make_interrupt_config(self.policy),
            ),
        ]

        return create_deep_agent(
            model=self.model,
            tools=ALL_READ_TOOLS,  # 主协调器只持有只读工具
            system_prompt=MAIN_PROMPT,
            middleware=[TodoListMiddleware(), guard],
            subagents=subagents,
            skills=["/skills/"],
            memory=["/memories/AGENTS.md"],
            permissions=permissions,
            backend=backend,
            checkpointer=self.checkpointer,
            store=self.store,
            context_schema=AgentContext,
            name="k8sops-agent",
            debug=self.settings.debug,
        )

    def _config(self, thread_id: str) -> dict:
        """LangGraph 配置：thread_id 决定 checkpoint 的隔离范围。"""
        return {"configurable": {"thread_id": thread_id}}

    async def stream(
        self,
        *,
        thread_id: str,
        input_value: Any,
        context: AgentContext,
    ) -> AsyncIterator[dict[str, Any]]:
        """运行 Agent 并输出前端可消费的事件。

        事件类型：
        - assistant_message：主/子代理的文本消息；
        - tool_call / tool_result：工具调用与结果；
        - todo：TodoListMiddleware 写入的计划；
        - interrupt：需要人工审批；
        - run_status：completed / failed；
        - error：运行异常。
        """
        config = self._config(thread_id)
        seen_messages: set[str] = set()  # 防止同一消息在多个 update 中重复展示
        emitted_interrupts: set[str] = set()
        failed = False
        try:
            async for update in self.agent.astream(
                input_value,
                config=config,
                context=context,
                stream_mode="updates",
            ):
                if not isinstance(update, dict):
                    continue
                # LangGraph 在遇到 interrupt 时会在 update 中放入 __interrupt__
                if "__interrupt__" in update:
                    for interrupt in update.get("__interrupt__") or []:
                        event = self._interrupt_event(interrupt)
                        if event and event["interrupt_id"] not in emitted_interrupts:
                            emitted_interrupts.add(event["interrupt_id"])
                            yield event
                    continue
                for node, payload in update.items():
                    # PatchToolCallsMiddleware 产生的是内部修复消息，不展示给用户
                    if node.startswith("__") or "PatchToolCallsMiddleware" in node:
                        continue
                    for event in self._extract_update(node, payload, seen_messages):
                        yield event
        except Exception as exc:
            failed = True
            logger.exception("Agent run failed")
            yield {
                "type": "error",
                "message": redact_text(str(exc)),
                "error_class": type(exc).__name__,
            }
            yield {"type": "run_status", "status": "failed"}
            return

        # 流结束后检查快照，确保没有遗漏的 interrupt
        try:
            snapshot = await self.agent.aget_state(config)
            interrupts = list(getattr(snapshot, "interrupts", ()) or ())
        except Exception:
            interrupts = []
        for interrupt in interrupts:
            event = self._interrupt_event(interrupt)
            if event and event["interrupt_id"] not in emitted_interrupts:
                emitted_interrupts.add(event["interrupt_id"])
                yield event
        if not interrupts and not failed:
            yield {"type": "run_status", "status": "completed"}

    def _interrupt_event(self, interrupt: Any) -> dict[str, Any] | None:
        """把 LangGraph Interrupt 转换为审批事件，并补充风险等级。"""
        value = getattr(interrupt, "value", None)
        interrupt_id = getattr(interrupt, "id", None)
        if value is None and isinstance(interrupt, dict):
            value = interrupt.get("value")
            interrupt_id = interrupt.get("id")
        if value is None:
            return None
        if not isinstance(value, dict):
            value = {"raw": str(value)}
        action_requests = value.get("action_requests") or []
        review_configs = value.get("review_configs") or []
        risk_levels = []
        for action in action_requests:
            if isinstance(action, dict):
                risk_levels.append(self.policy.risk_level(str(action.get("name", ""))))
        return {
            "type": "interrupt",
            "interrupt_id": str(interrupt_id or ""),
            "action_requests": action_requests,
            "review_configs": review_configs,
            "risk_levels": risk_levels,
        }

    def _extract_update(
        self, node: str, payload: Any, seen: set[str]
    ) -> list[dict[str, Any]]:
        """从 LangGraph 的节点更新中提取消息和 todo 事件。"""
        events: list[dict[str, Any]] = []
        if not isinstance(payload, dict):
            return events

        # TodoListMiddleware 会把计划写入 state["todos"]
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
                message_id = getattr(message, "id", None) or f"ai-{len(seen)}"
                if message_id in seen:
                    continue
                seen.add(message_id)
                text = _message_text(message.content)
                if text:
                    events.append(
                        {
                            "type": "assistant_message",
                            "node": node,
                            "id": message_id,
                            "content": text,
                        }
                    )
                # AI 消息中的工具调用单独拆成事件，前端可以展示执行步骤
                for call in getattr(message, "tool_calls", []) or []:
                    events.append(
                        {
                            "type": "tool_call",
                            "node": node,
                            "id": call.get("id"),
                            "name": call.get("name"),
                            "args": _safe_args(call.get("args") or {}),
                        }
                    )
            elif isinstance(message, ToolMessage):
                message_id = getattr(message, "id", None) or f"tool-{len(seen)}"
                if message_id in seen:
                    continue
                seen.add(message_id)
                content = _message_text(message.content)
                events.append(
                    {
                        "type": "tool_result",
                        "node": node,
                        "id": message_id,
                        "name": getattr(message, "name", None),
                        "status": getattr(message, "status", None),
                        # UI 不需要完整日志，最多展示 4000 字符
                        "content": redact_text(content, max_length=4000),
                    }
                )
        return events

    async def history(self, thread_id: str) -> dict[str, Any]:
        """读取会话历史，转换为前端可渲染的结构。"""
        snapshot = await self.agent.aget_state(self._config(thread_id))
        messages = (snapshot.values or {}).get("messages", []) or []
        serialized = []
        for message in messages:
            if isinstance(message, HumanMessage):
                serialized.append(
                    {"role": "user", "content": _message_text(message.content)}
                )
            elif isinstance(message, AIMessage):
                serialized.append(
                    {
                        "role": "assistant",
                        "content": _message_text(message.content),
                        "tool_calls": [
                            {"name": call.get("name"), "args": _safe_args(call.get("args") or {})}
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
                        "content": redact_text(_message_text(message.content), max_length=2000),
                    }
                )
        interrupts = []
        for interrupt in getattr(snapshot, "interrupts", ()) or ():
            event = self._interrupt_event(interrupt)
            if event:
                interrupts.append(event)
        return {
            "thread_id": thread_id,
            "messages": serialized,
            "interrupts": interrupts,
            "status": "interrupted" if interrupts else "idle",
        }

    async def resume(
        self,
        *,
        thread_id: str,
        decisions: list[dict[str, Any]],
        context: AgentContext,
    ) -> AsyncIterator[dict[str, Any]]:
        """用人工审批结果恢复被中断的运行。

        `Command(resume=...)` 会让 LangGraph 从 checkpoint 继续，
        HITL 中间件根据 decisions 执行/修改/拒绝原工具调用。
        """
        async for event in self.stream(
            thread_id=thread_id,
            input_value=Command(resume={"decisions": decisions}),
            context=context,
        ):
            yield event


def _message_text(content: Any) -> str:
    """兼容字符串和多模态内容块，提取纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") in {"text", "text_delta"} and block.get("text"):
                    parts.append(str(block["text"]))
                elif block.get("type") == "output_text" and block.get("text"):
                    parts.append(str(block["text"]))
        return "".join(parts)
    return str(content) if content is not None else ""


def _safe_args(args: dict[str, Any]) -> dict[str, Any]:
    """限制工具参数的展示大小，避免超大 manifest 撑爆 SSE 事件。"""
    try:
        rendered = json.dumps(args, ensure_ascii=False, default=str)
        if len(rendered) > 8000:
            return {"_truncated": rendered[:8000] + "..."}
        return json.loads(rendered)
    except Exception:
        return {"_raw": str(args)[:2000]}
