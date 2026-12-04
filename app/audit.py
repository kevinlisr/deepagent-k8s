"""审计事件持久化。

审计是安全边界的一部分：用户消息、工具调用、策略拒绝、审批决策、
运行取消等都会写入 `audit_events` 表。写入前统一脱敏，审计失败不会中断 Agent。
"""

from __future__ import annotations

from typing import Any

from app.db import Database
from app.k8s.redaction import redact_obj
from app.models import AuditEvent


class AuditService:
    """审计事件写入服务。"""

    def __init__(self, db: Database) -> None:
        """绑定业务数据库。"""
        self.db = db

    def record(
        self,
        *,
        event_type: str,
        user_id: int | None = None,
        username: str | None = None,
        cluster_id: int | None = None,
        thread_id: str | None = None,
        run_id: str | None = None,
        tool_name: str | None = None,
        risk_level: str | None = None,
        payload: dict[str, Any] | None = None,
        success: bool | None = None,
        duration_ms: int | None = None,
    ) -> None:
        """写入一条审计事件。

        - `event_type`：user_message / tool_call / policy_denied / approval / run_cancelled；
        - `payload`：参数、结果摘要、错误等，写入前递归脱敏；
        - `duration_ms`：工具执行耗时（审批等待时间也会计入，审批本身另有记录）。
        """
        try:
            with self.db.session() as session:
                session.add(
                    AuditEvent(
                        user_id=user_id,
                        username=username,
                        cluster_id=cluster_id,
                        thread_id=thread_id,
                        run_id=run_id,
                        event_type=event_type,
                        tool_name=tool_name,
                        risk_level=risk_level,
                        payload=redact_obj(payload) if payload else None,
                        success=success,
                        duration_ms=duration_ms,
                    )
                )
                session.commit()
        except Exception:
            # 审计失败不能影响主流程（例如数据库短时不可用）；
            # 生产环境应通过应用日志/监控捕获该异常。
            pass
