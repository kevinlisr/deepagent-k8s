"""Demo 业务服务与工具工厂。

这个模块刻意保持业务轻量，只演示“如何把真实业务能力安全地暴露为工具”。
后续接入数据库、工单系统、RAG 或其他 API 时，可以替换这里的实现，
同时保留工具名称、策略声明和审批规则。
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langchain_core.tools import tool

from demo.config import DemoConfig
from demo.context import get_context

_KNOWLEDGE: tuple[dict[str, Any], ...] = (
    {
        "id": "KB-SAFE-001",
        "title": "安全变更流程",
        "tags": ["变更", "审批", "安全", "change"],
        "content": "所有影响业务数据的操作都应先读取当前状态、生成变更说明，再进入人工审批。",
    },
    {
        "id": "KB-SUPPORT-002",
        "title": "故障排查顺序",
        "tags": ["故障", "排查", "support", "troubleshoot"],
        "content": "先确认影响范围和最近变更，再查看日志与指标，最后给出可验证的修复建议。",
    },
    {
        "id": "KB-REPORT-003",
        "title": "长报告输出规范",
        "tags": ["报告", "上下文", "report"],
        "content": "大结果应保存为文件并在回复中引用文件名，避免把全部原文塞入模型上下文。",
    },
)


def _json(value: Any) -> str:
    """把工具返回值统一序列化为中文可读的 JSON。"""

    return json.dumps(value, ensure_ascii=False, default=str, indent=2)


def _safe_filename_part(value: str) -> str:
    """清洗用户或租户标识，防止其影响本地文件路径。"""

    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned[:48] or "default"


@dataclass(slots=True)
class DemoToolkit:
    """Demo 场景使用的轻量业务服务集合。"""

    config: DemoConfig
    # 使用 default_factory，避免所有 DemoToolkit 实例共享同一个 Lock
    _file_lock: threading.Lock = field(default_factory=threading.Lock)

    def build_read_tools(self) -> list[Any]:
        """创建只读工具。

        工具使用闭包捕获 ``self``，避免引入进程级全局服务单例。
        """

        @tool
        async def search_knowledge(query: str, limit: int = 3) -> str:
            """搜索内置知识库，返回与关键词最相关的演示资料。"""

            context = get_context()
            normalized = query.strip().lower()
            if not normalized:
                return _json({"ok": False, "message": "query 不能为空"})

            ranked: list[tuple[int, dict[str, Any]]] = []
            for item in _KNOWLEDGE:
                searchable = " ".join([item["title"], item["content"], *item["tags"]]).lower()
                # 简单演示打分：完整短语命中权重更高，再叠加关键词命中次数。
                score = 10 if normalized in searchable else 0
                score += sum(1 for token in re.split(r"\s+", normalized) if token and token in searchable)
                if score:
                    ranked.append((score, item))

            ranked.sort(key=lambda pair: pair[0], reverse=True)
            selected = [{**item, "score": score} for score, item in ranked[: max(1, min(int(limit), 10))]]
            return _json(
                {
                    "ok": True,
                    "tenant_id": context.tenant_id,
                    "query": query,
                    "count": len(selected),
                    "items": selected,
                }
            )

        @tool
        async def list_demo_tickets(limit: int = 10) -> str:
            """列出当前租户最近创建的演示工单，只读且不修改任何数据。"""

            context = get_context()
            path = self._ticket_path(context.tenant_id)
            # 与写入共用同一把锁，避免读到写了一半的行
            with self._file_lock:
                if not path.exists():
                    return _json({"ok": True, "count": 0, "items": []})
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            items = [json.loads(line) for line in lines if line.strip()]
            latest = items[-max(1, min(int(limit), 100)) :]
            return _json({"ok": True, "count": len(latest), "items": latest})

        return [search_knowledge, list_demo_tickets]

    def build_write_tools(self) -> list[Any]:
        """创建高影响工具。

        该工具在场景中被声明为审批工具，正常情况下只有 operator 子代理可见。
        """

        @tool
        async def create_demo_ticket(
            title: str,
            detail: str,
            priority: str = "medium",
        ) -> str:
            """创建一个演示工单。此操作会写入本地 JSONL，需要人工审批。"""

            context = get_context()
            priority_value = priority.strip().lower()
            if priority_value not in {"low", "medium", "high"}:
                return _json(
                    {
                        "ok": False,
                        "message": "priority 必须是 low、medium 或 high",
                    }
                )
            if not title.strip() or len(title) > 200:
                return _json({"ok": False, "message": "title 为空或超过 200 字符"})
            if len(detail) > 20_000:
                return _json({"ok": False, "message": "detail 超过 20000 字符"})

            record = {
                "id": f"DEMO-{uuid.uuid4().hex[:10].upper()}",
                "tenant_id": context.tenant_id,
                "created_by": context.user_id,
                "thread_id": context.thread_id,
                "run_id": context.run_id,
                "title": title.strip(),
                "detail": detail.strip(),
                "priority": priority_value,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            path = self._ticket_path(context.tenant_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._file_lock:
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            return _json({"ok": True, "message": "演示工单已创建", "ticket": record})

        return [create_demo_ticket]

    def _ticket_path(self, tenant_id: str) -> Path:
        """按租户隔离演示工单文件。"""

        safe_tenant = _safe_filename_part(tenant_id)
        return self.config.data_dir / "tickets" / f"{safe_tenant}.jsonl"


def build_demo_toolkit(config: DemoConfig) -> DemoToolkit:
    """构建业务工具集合；未来业务场景可以替换为自己的 toolkit。"""

    return DemoToolkit(config=config)
