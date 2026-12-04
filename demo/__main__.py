"""Demo CLI 入口。

启动示例::

    .venv/Scripts/python.exe -m demo --list-scenarios
    .venv/Scripts/python.exe -m demo --scenario general \
        --message "请检索安全变更流程，并创建一个演示工单"

CLI 采用交互式审批。模型会正常读取环境变量中的 API Key，例如
``ANTHROPIC_API_KEY`` 或 ``OPENAI_API_KEY``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

from demo.builder import build_agent
from demo.config import DemoConfig
from demo.context import AgentContext
from demo.middleware import JsonlAuditSink
from demo.persistence import open_persistence
from demo.runtime import AgentRuntime
from demo.scenarios import get_scenario, list_scenarios


def parse_args() -> argparse.Namespace:
    """解析命令行参数。"""

    parser = argparse.ArgumentParser(description="Deep Agents 可复用框架 Demo")
    parser.add_argument("--list-scenarios", action="store_true", help="列出可用场景")
    parser.add_argument("--scenario", default="general", help="场景名称")
    parser.add_argument(
        "--message",
        help="发送一条消息后退出；不传时进入多轮命令行对话",
    )
    parser.add_argument("--thread-id", help="会话 ID；默认随机生成")
    parser.add_argument(
        "--persistence",
        choices=["memory", "sqlite", "postgres"],
        help="覆盖 DEMO_PERSISTENCE",
    )
    parser.add_argument("--data-dir", type=Path, help="覆盖 Demo 数据目录")
    parser.add_argument(
        "--approval",
        choices=["interactive", "approve", "reject"],
        default="interactive",
        help="审批模式；自动模式仅用于本地演示",
    )
    parser.add_argument("--tenant-id", default="demo-tenant", help="租户 ID")
    parser.add_argument("--user-id", default="demo-user", help="用户 ID")
    parser.add_argument(
        "--role",
        choices=["viewer", "operator", "admin"],
        default="operator",
        help="Demo 运行角色",
    )
    parser.add_argument("--read-only", action="store_true", help="启用只读模式")
    parser.add_argument("--history", action="store_true", help="运行后打印历史摘要")
    parser.add_argument(
        "--json-events",
        action="store_true",
        help="输出原始 JSON 事件；默认输出更适合命令行阅读的文本",
    )
    return parser.parse_args()


def _print_json_event(event: dict[str, Any]) -> None:
    """把框架事件以 JSON 输出到终端。"""

    print(json.dumps(event, ensure_ascii=False, default=str, indent=2))


async def _consume(
    events: AsyncIterator[dict[str, Any]],
    *,
    json_events: bool,
) -> dict[str, Any] | None:
    """消费事件流并返回第一个审批中断。"""

    first_interrupt: dict[str, Any] | None = None
    async for event in events:
        if json_events:
            _print_json_event(event)
        else:
            _print_human_event(event)
        if event.get("type") == "interrupt" and first_interrupt is None:
            first_interrupt = event
    return first_interrupt


def _print_human_event(event: dict[str, Any]) -> None:
    """把框架事件转换成简洁的中文终端输出。"""

    event_type = event.get("type")
    if event_type == "assistant_message":
        print(f"\nAgent: {event.get('content', '')}")
    elif event_type == "tool_call":
        args = json.dumps(
            event.get("args") or {},
            ensure_ascii=False,
            default=str,
        )
        print(f"\n[工具调用] {event.get('name')} {args}")
    elif event_type == "tool_result":
        content = str(event.get("content") or "")
        if len(content) > 800:
            content = content[:800] + "...[已截断]"
        print(f"[工具结果] {event.get('name')}: {content}")
    elif event_type == "todo":
        todos = event.get("todos") or []
        print(f"[任务计划] 当前共 {len(todos)} 项")
    elif event_type == "interrupt":
        print("\n[等待审批]")
        for action in event.get("action_requests") or []:
            print(f"- {action.get('name')}: {json.dumps(action.get('args') or {}, ensure_ascii=False, default=str)}")
    elif event_type == "error":
        print(f"\n[运行失败] {event.get('error') or event.get('message')}")
    elif event_type == "run_status":
        print(f"\n[运行状态] {event.get('status')}")


async def _collect_decisions(
    interrupt: dict[str, Any],
    approval_mode: str,
) -> list[dict[str, Any]] | None:
    """根据审批模式生成 HITL decisions。"""

    actions = interrupt.get("action_requests") or []
    if not actions:
        return None

    decisions: list[dict[str, Any]] = []
    for action in actions:
        name = str(action.get("name", "unknown"))
        args = action.get("args") or {}
        if approval_mode == "approve":
            decisions.append({"type": "approve"})
            continue
        if approval_mode == "reject":
            decisions.append({"type": "reject", "message": "CLI 自动拒绝"})
            continue

        print(f"\n待审批工具: {name}")
        print(json.dumps(args, ensure_ascii=False, indent=2, default=str))
        choice = (
            (
                await asyncio.to_thread(
                    input,
                    "输入 a=批准，e=编辑参数，r=拒绝，q=退出: ",
                )
            )
            .strip()
            .lower()
        )
        if choice == "q":
            return None
        if choice == "r":
            decisions.append({"type": "reject", "message": "用户拒绝执行"})
            continue
        if choice == "e":
            raw = await asyncio.to_thread(input, "请输入完整参数 JSON: ")
            try:
                edited_args = json.loads(raw)
            except json.JSONDecodeError as exc:
                print(f"JSON 解析失败: {exc}")
                return None
            decisions.append(
                {
                    "type": "edit",
                    "edited_action": {"name": name, "args": edited_args},
                }
            )
            continue
        decisions.append({"type": "approve"})
    return decisions


async def _run_turn(
    *,
    runtime: AgentRuntime,
    thread_id: str,
    message: str,
    context: AgentContext,
    approval_mode: str,
    json_events: bool,
) -> None:
    """执行一轮用户消息，并持续恢复直到本轮结束或用户退出审批。"""

    interrupt = await _consume(
        runtime.stream(
            thread_id=thread_id,
            message=message,
            context=context,
        ),
        json_events=json_events,
    )
    while interrupt:
        decisions = await _collect_decisions(interrupt, approval_mode)
        if decisions is None:
            print("已停止等待审批；该 thread 仍可从 checkpoint 恢复。")
            break
        interrupt = await _consume(
            runtime.resume(
                thread_id=thread_id,
                decisions=decisions,
                context=context,
            ),
            json_events=json_events,
        )


async def _print_history(runtime: AgentRuntime, thread_id: str) -> None:
    """打印当前 thread 的简要历史信息。"""

    history = await runtime.history(thread_id)
    print("\n=== 会话历史摘要 ===")
    print(
        json.dumps(
            {
                "thread_id": history["thread_id"],
                "status": history["status"],
                "message_count": len(history["messages"]),
                "todo_count": len(history["todos"]),
                "interrupt_count": len(history["interrupts"]),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


async def _interactive_chat(
    *,
    runtime: AgentRuntime,
    thread_id: str,
    context: AgentContext,
    approval_mode: str,
    json_events: bool,
) -> str:
    """运行多轮命令行对话，返回最终 thread_id。"""

    current_thread_id = thread_id
    current_context = context
    print("\n已进入交互式对话。命令：/help 查看帮助，/history 查看历史，/new 新建会话，/exit 退出。")
    while True:
        try:
            message = (
                await asyncio.to_thread(
                    input,
                    f"\n你[{current_thread_id[:8]}]> ",
                )
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print("\n退出对话。")
            break
        if not message:
            continue
        if message in {"/exit", "/quit"}:
            print("退出对话。")
            break
        if message == "/help":
            print("直接输入问题即可对话；/history 查看当前会话；/new 新建 thread；/exit 退出。")
            continue
        if message == "/history":
            await _print_history(runtime, current_thread_id)
            continue
        if message == "/new":
            current_thread_id = uuid.uuid4().hex
            current_context = replace(
                current_context,
                thread_id=current_thread_id,
                run_id=uuid.uuid4().hex,
                tool_call_count=0,
            )
            print(f"已新建会话: {current_thread_id}")
            continue

        # 每轮都是一次新的 Run；工具预算从 0 重新计算，
        # 但 thread 的 checkpoint 和对话历史保持不变。
        turn_context = replace(
            current_context,
            run_id=uuid.uuid4().hex,
            tool_call_count=0,
        )
        await _run_turn(
            runtime=runtime,
            thread_id=current_thread_id,
            message=message,
            context=turn_context,
            approval_mode=approval_mode,
            json_events=json_events,
        )
        current_context = turn_context
    return current_thread_id


async def run_demo(args: argparse.Namespace) -> None:
    """执行一次完整 Demo，包括可能的多次审批恢复。"""

    config = DemoConfig.from_env()
    if args.persistence:
        config.persistence = args.persistence
    if args.data_dir:
        config.data_dir = args.data_dir
    config.ensure_dirs()

    scenario = get_scenario(args.scenario, config)
    thread_id = args.thread_id or uuid.uuid4().hex
    context = AgentContext(
        thread_id=thread_id,
        run_id=uuid.uuid4().hex,
        user_id=args.user_id,
        tenant_id=args.tenant_id,
        role=args.role,
        read_only=args.read_only,
        request_id=uuid.uuid4().hex,
    )

    async with open_persistence(config) as persistence:
        built = build_agent(
            scenario,
            config,
            checkpointer=persistence.checkpointer,
            store=persistence.store,
            # 命令行 Demo 默认落盘审计，便于检查工具是否真正执行。
            audit=JsonlAuditSink(config.audit_path),
        )
        runtime = AgentRuntime(built, scenario)

        if args.message:
            await _run_turn(
                runtime=runtime,
                thread_id=thread_id,
                message=args.message,
                context=context,
                approval_mode=args.approval,
                json_events=args.json_events,
            )
        else:
            thread_id = await _interactive_chat(
                runtime=runtime,
                thread_id=thread_id,
                context=context,
                approval_mode=args.approval,
                json_events=args.json_events,
            )

        if args.history:
            await _print_history(runtime, thread_id)


def main() -> None:
    """CLI 同步入口。"""

    args = parse_args()
    if args.list_scenarios:
        print("可用场景：")
        for name in list_scenarios():
            print(f"- {name}")
        return
    asyncio.run(run_demo(args))


if __name__ == "__main__":
    main()
