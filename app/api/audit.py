"""审计日志查询接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_session
from app.models import AuditEvent, User
from app.schemas import AuditOut

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("", response_model=list[AuditOut])
def list_audit(
    cluster_id: int | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    event_type: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """按条件查询审计事件。

    - 普通用户只能看到自己的事件，管理员可查看全部；
    - 支持按集群、会话、运行、事件类型过滤；
    - 按时间倒序分页返回。
    """
    stmt = select(AuditEvent).order_by(AuditEvent.created_at.desc())
    if user.role != "admin":
        stmt = stmt.where(AuditEvent.user_id == user.id)
    if cluster_id is not None:
        stmt = stmt.where(AuditEvent.cluster_id == cluster_id)
    if thread_id:
        stmt = stmt.where(AuditEvent.thread_id == thread_id)
    if run_id:
        stmt = stmt.where(AuditEvent.run_id == run_id)
    if event_type:
        stmt = stmt.where(AuditEvent.event_type == event_type)
    stmt = stmt.offset(offset).limit(limit)
    return [AuditOut.model_validate(item) for item in session.scalars(stmt).all()]
