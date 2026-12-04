"""会话、运行、SSE 流式输出与审批接口。

这是前端与 Agent 之间的核心通道：
- `POST /threads/{id}/messages`：发送消息并流式返回 Agent 事件；
- `POST /runs/{id}/approval`：提交审批决策并恢复运行；
- `POST /runs/{id}/cancel`：取消正在运行的任务；
- 会话/产物/审批记录查询。

SSE 使用 POST + fetch 流式读取，而不是 EventSource，
因为需要携带 Authorization 头和 JSON 请求体。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agent.context import AgentContext, reset_context, set_context
from app.api.deps import get_current_user, get_session
from app.k8s.redaction import redact_obj
from app.models import Approval, Artifact, Cluster, Run, Thread, User
from app.schemas import (
    ApprovalOut,
    ApprovalRequest,
    ArtifactOut,
    MessageRequest,
    RunOut,
    ThreadCreate,
    ThreadOut,
)

router = APIRouter(prefix="/threads", tags=["threads"])
runs_router = APIRouter(prefix="/runs", tags=["runs"])


def _thread_out(thread: Thread, cluster: Cluster | None = None) -> ThreadOut:
    """ORM → 响应模型，并补充集群名称。"""
    data = ThreadOut.model_validate(thread)
    if cluster is not None:
        data.cluster_name = cluster.name
    return data


def _get_thread(session: Session, thread_id: str, user: User) -> Thread:
    """加载会话并校验归属；管理员可以访问所有会话。"""
    thread = session.get(Thread, thread_id)
    if thread is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    if thread.user_id != user.id and user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该会话")
    return thread


def _get_cluster(session: Session, cluster_id: int) -> Cluster:
    """加载集群，不存在时返回 404。"""
    cluster = session.get(Cluster, cluster_id)
    if cluster is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="集群不存在")
    return cluster


def _build_context(
    user: User, thread: Thread, cluster: Cluster, run_id: str, settings
) -> AgentContext:
    """构建本次运行的权限上下文。

    只读判定：集群开启只读，或用户角色为 viewer。
    受保护命名空间取系统默认值与集群自定义值的并集。
    """
    return AgentContext(
        user_id=user.id,
        username=user.username,
        role=user.role,
        cluster_id=cluster.id,
        cluster_name=cluster.name,
        environment=cluster.environment,
        thread_id=thread.id,
        run_id=run_id,
        read_only=cluster.read_only or user.role == "viewer",
        allowed_namespaces=list(cluster.allowed_namespaces or []),
        protected_namespaces=list(
            set(settings.protected_namespaces) | set(cluster.protected_namespaces or [])
        ),
    )


def _sse(event: dict[str, Any]) -> str:
    """把事件编码为 SSE 帧：`event: <type>\\ndata: <json>\\n\\n`。"""
    event_type = event.get("type", "message")
    return f"event: {event_type}\ndata: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


def _set_run_status(db, run_id: str, status_value: str, error: str | None = None) -> None:
    """更新运行状态，并同步会话状态。

    终态（completed/failed/cancelled）会写入结束时间；
    interrupted 表示正在等待审批。
    """
    with db.session() as session:
        run = session.get(Run, run_id)
        if run is None:
            return
        run.status = status_value
        if error:
            run.error = error
        if status_value in {"completed", "failed", "cancelled"}:
            run.ended_at = datetime.now(timezone.utc)
        thread = session.get(Thread, run.thread_id)
        if thread:
            thread.status = "interrupted" if status_value == "interrupted" else "active"
        session.commit()


def _persist_approval(db, run_id: str, event: dict[str, Any], settings) -> str:
    """把 HITL interrupt 转为数据库中的待审批记录。

    - 同一 run 之前 pending 的审批会被标记为 superseded；
    - action_requests 脱敏后入库，真实参数仍保留在 LangGraph checkpoint 中；
    - 记录过期时间，超时后审批接口会拒绝执行。
    """
    approval_id = uuid.uuid4().hex
    action_requests = event.get("action_requests") or []
    tool_name = str(action_requests[0].get("name")) if action_requests else "unknown"
    expires_at = datetime.now(timezone.utc) + timedelta(
        seconds=settings.approval_timeout_seconds
    )
    with db.session() as session:
        # 同一运行可能因为上一轮审批未处理而存在旧的 pending 记录
        previous = session.scalars(
            select(Approval).where(
                Approval.run_id == run_id, Approval.status == "pending"
            )
        ).all()
        for item in previous:
            item.status = "superseded"
        session.add(
            Approval(
                id=approval_id,
                run_id=run_id,
                thread_id=event.get("thread_id") or _thread_for_run(session, run_id),
                tool_name=tool_name,
                action_requests=redact_obj(action_requests),
                review_configs=event.get("review_configs") or [],
                risk_levels=event.get("risk_levels") or [],
                status="pending",
                expires_at=expires_at,
            )
        )
        session.commit()
    # 运行进入等待审批状态；恢复后由审批接口改回 running
    _set_run_status(db, run_id, "interrupted")
    return approval_id


def _thread_for_run(session: Session, run_id: str) -> str | None:
    """根据运行 ID 反查会话 ID。"""
    run = session.get(Run, run_id)
    return run.thread_id if run else None


async def _stream_generator(
    *,
    request: Request,
    thread: Thread,
    cluster: Cluster,
    user: User,
    run_id: str,
    input_value: Any = None,
    resume_decisions: list[dict[str, Any]] | None = None,
) -> AsyncIterator[str]:
    """统一的 SSE 生成器：首次运行和审批恢复共用。

    - `input_value` 为 None 且提供 `resume_decisions` 时，走 `runtime.resume`；
    - 每次 interrupt 都会创建审批记录，并把 approval_id 放进事件；
    - 运行结束/异常/取消时更新数据库状态；
    - 通过 ContextVar 把权限上下文传给工具，结束后 reset，避免串请求；
    - 把 asyncio.Task 登记到 app.state.active_runs，供取消接口使用。
    """
    settings = request.app.state.settings
    db = request.app.state.db
    runtime = request.app.state.runtime
    context = _build_context(user, thread, cluster, run_id, settings)
    token = set_context(context)
    interrupted = False
    active_runs = getattr(request.app.state, "active_runs", None)
    if active_runs is not None:
        active_runs[run_id] = asyncio.current_task()
    try:
        if resume_decisions is not None:
            # 审批恢复路径
            events = runtime.resume(
                thread_id=thread.id, decisions=resume_decisions, context=context
            )
        else:
            # 首次运行路径
            events = runtime.stream(
                thread_id=thread.id, input_value=input_value, context=context
            )
        async for event in events:
            if event.get("type") == "interrupt":
                # 写操作等待审批：落库并补充 approval_id 给前端
                interrupted = True
                approval_id = _persist_approval(db, run_id, event, settings)
                event["approval_id"] = approval_id
                event["thread_id"] = thread.id
            elif event.get("type") == "run_status":
                if event.get("status") == "completed":
                    _set_run_status(db, run_id, "completed")
                elif event.get("status") == "failed":
                    _set_run_status(db, run_id, "failed")
            # 所有事件都带上 run_id/thread_id，方便前端取消和关联
            event.setdefault("run_id", run_id)
            event.setdefault("thread_id", thread.id)
            yield _sse(event)
            # 主动让出事件循环，保证多个 SSE 流可以并发写入
            await asyncio.sleep(0)
    except asyncio.CancelledError:
        # 取消接口会 cancel 当前任务
        _set_run_status(db, run_id, "cancelled")
        raise
    except Exception as exc:
        _set_run_status(db, run_id, "failed", error=str(exc))
        yield _sse({"type": "error", "message": "运行失败", "error_class": type(exc).__name__})
    finally:
        if active_runs is not None:
            active_runs.pop(run_id, None)
        # 如果既没有中断也没有正常结束，说明连接断开或进程异常，标记失败
        if not interrupted:
            with db.session() as session:
                run = session.get(Run, run_id)
                if run and run.status == "running":
                    run.status = "failed"
                    run.error = run.error or "运行中断"
                    run.ended_at = datetime.now(timezone.utc)
                    session.commit()
        reset_context(token)


def _ensure_thread_idle(session: Session, thread: Thread) -> None:
    """发送新消息前确认会话空闲。

    - 有未过期的待审批记录：409，要求先处理审批；
    - 待审批已过期：自动标记 expired，并把关联运行标记 cancelled；
    - 有 running/interrupted 的运行：409，避免同一 thread 并发执行；
    - interrupted 但没有待审批（例如异常退出）：自动关闭该运行，让会话恢复可用。
    """
    pending = session.scalar(
        select(Approval)
        .where(Approval.thread_id == thread.id, Approval.status == "pending")
        .order_by(Approval.created_at.desc())
    )
    if pending is not None:
        expires_at = pending.expires_at
        # SQLite 读出的时间可能没有时区信息，统一按 UTC 处理
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at and expires_at < datetime.now(timezone.utc):
            pending.status = "expired"
            run = session.get(Run, pending.run_id)
            if run and run.status == "interrupted":
                run.status = "cancelled"
                run.ended_at = datetime.now(timezone.utc)
            thread.status = "active"
            session.commit()
        else:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="当前会话有待审批的变更，请先批准或拒绝",
            )
    active = session.scalar(
        select(Run).where(
            Run.thread_id == thread.id,
            Run.status.in_(["running", "interrupted"]),
        )
    )
    if active is not None and active.status == "interrupted":
        # interrupted 且没有 pending 审批，说明无法恢复；关闭后允许新消息
        active.status = "cancelled"
        active.ended_at = datetime.now(timezone.utc)
        thread.status = "active"
        session.commit()
        active = None
    if active is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前会话有运行中的任务，请等待完成或取消",
        )


@router.post("", response_model=ThreadOut, status_code=status.HTTP_201_CREATED)
def create_thread(
    payload: ThreadCreate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """创建会话；会话 ID 同时作为 LangGraph 的 thread_id。"""
    cluster = _get_cluster(session, payload.cluster_id)
    thread = Thread(
        id=uuid.uuid4().hex,
        user_id=user.id,
        cluster_id=cluster.id,
        title=payload.title or "新会话",
    )
    session.add(thread)
    session.commit()
    session.refresh(thread)
    return _thread_out(thread, cluster)


@router.get("", response_model=list[ThreadOut])
def list_threads(
    user: User = Depends(get_current_user), session: Session = Depends(get_session)
):
    """列出当前用户（管理员为全部）的会话，按更新时间倒序。"""
    stmt = select(Thread).order_by(Thread.updated_at.desc())
    if user.role != "admin":
        stmt = stmt.where(Thread.user_id == user.id)
    threads = session.scalars(stmt).all()
    clusters = {c.id: c for c in session.scalars(select(Cluster)).all()}
    return [_thread_out(thread, clusters.get(thread.cluster_id)) for thread in threads]


@router.get("/{thread_id}")
async def get_thread_detail(
    thread_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """获取会话详情、历史消息和待审批记录。"""
    thread = _get_thread(session, thread_id, user)
    cluster = session.get(Cluster, thread.cluster_id)
    runtime = request.app.state.runtime
    try:
        history = await runtime.history(thread_id)
    except Exception as exc:
        # checkpoint 可能尚未建立；返回空历史而不是让整个详情接口失败
        history = {"messages": [], "interrupts": [], "error": str(exc), "status": "unknown"}
    pending = session.scalars(
        select(Approval)
        .where(Approval.thread_id == thread_id, Approval.status == "pending")
        .order_by(Approval.created_at.desc())
    ).all()
    return {
        "thread": _thread_out(thread, cluster),
        "history": history,
        "pending_approvals": [ApprovalOut.model_validate(item) for item in pending],
    }


@router.delete("/{thread_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_thread(
    thread_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """删除会话及其关联的运行、审批、产物和 LangGraph checkpoint。"""
    thread = _get_thread(session, thread_id, user)
    artifacts = session.scalars(select(Artifact).where(Artifact.thread_id == thread_id)).all()
    artifact_root = request.app.state.settings.artifact_dir
    # 先删除数据库记录，避免外键/索引残留
    for artifact in artifacts:
        session.delete(artifact)
    session.query(Approval).filter(Approval.thread_id == thread_id).delete()
    session.query(Run).filter(Run.thread_id == thread_id).delete()
    session.delete(thread)
    session.commit()
    # 再清理磁盘上的产物目录
    if artifacts:
        first = artifacts[0].relative_path.split("/")
        if len(first) >= 2:
            directory = artifact_root / first[0] / first[1]
            if directory.exists():
                shutil.rmtree(directory, ignore_errors=True)
    # 清理 LangGraph checkpoint；不同版本的 saver 方法可能不存在，忽略失败
    try:
        await request.app.state.checkpointer.adelete_thread(thread_id)
    except Exception:
        pass


@router.get("/{thread_id}/artifacts", response_model=list[ArtifactOut])
def list_thread_artifacts(
    thread_id: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """列出会话产物。"""
    _get_thread(session, thread_id, user)
    return [ArtifactOut(**item) for item in request_artifacts(session, thread_id, user)]


def request_artifacts(session: Session, thread_id: str, user: User) -> list[dict]:
    """从产物服务读取当前会话文件列表（非管理员仅看自己的）。"""
    from app.services import get_services

    return get_services().artifacts.list_for_thread(
        thread_id, user.id, is_admin=user.role == "admin"
    )


@router.get("/{thread_id}/approvals", response_model=list[ApprovalOut])
def list_approvals(
    thread_id: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """列出会话的全部审批记录（含已处理和已过期）。"""
    _get_thread(session, thread_id, user)
    approvals = session.scalars(
        select(Approval)
        .where(Approval.thread_id == thread_id)
        .order_by(Approval.created_at.desc())
    ).all()
    return [ApprovalOut.model_validate(item) for item in approvals]


@router.post("/{thread_id}/messages")
def send_message(
    thread_id: str,
    payload: MessageRequest,
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """发送用户消息并返回 SSE 流。

    每次发送都会创建一个新的 Run；会话必须处于空闲状态。
    首条消息会自动把会话标题设置为用户输入的前 60 个字符。
    """
    thread = _get_thread(session, thread_id, user)
    cluster = _get_cluster(session, thread.cluster_id)
    _ensure_thread_idle(session, thread)
    run = Run(
        id=uuid.uuid4().hex,
        thread_id=thread.id,
        user_id=user.id,
        cluster_id=cluster.id,
        status="running",
        model=request.app.state.settings.llm_model,
    )
    session.add(run)
    if thread.title == "新会话":
        thread.title = payload.content.strip().replace("\n", " ")[:60] or "新会话"
    thread.updated_at = datetime.now(timezone.utc)
    session.commit()
    # 用户消息也进入审计（内容会在 AuditService 中脱敏）
    request.app.state.audit.record(
        event_type="user_message",
        user_id=user.id,
        username=user.username,
        cluster_id=cluster.id,
        thread_id=thread.id,
        run_id=run.id,
        payload={"content": payload.content},
    )
    input_value = {"messages": [{"role": "user", "content": payload.content}]}
    return StreamingResponse(
        _stream_generator(
            request=request,
            thread=thread,
            cluster=cluster,
            user=user,
            run_id=run.id,
            input_value=input_value,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@runs_router.get("/{run_id}", response_model=RunOut)
def get_run(
    run_id: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """查询运行状态。"""
    run = session.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="运行不存在")
    if run.user_id != user.id and user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该运行")
    return RunOut.model_validate(run)


@runs_router.post("/{run_id}/cancel", response_model=RunOut)
async def cancel_run(
    run_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """取消运行。

    - 更新数据库状态并让待审批记录失效；
    - 如果对应的 SSE 任务仍在运行，直接 cancel 该 asyncio.Task；
    - 已处于终态的 run 直接返回，不重复处理。
    """
    run = session.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="运行不存在")
    if run.user_id != user.id and user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权取消该运行")
    if run.status in {"completed", "failed", "cancelled"}:
        return RunOut.model_validate(run)
    run.status = "cancelled"
    run.ended_at = datetime.now(timezone.utc)
    thread = session.get(Thread, run.thread_id)
    if thread:
        thread.status = "active"
    for approval in session.scalars(
        select(Approval).where(Approval.run_id == run_id, Approval.status == "pending")
    ).all():
        approval.status = "expired"
    session.commit()
    request.app.state.audit.record(
        event_type="run_cancelled",
        user_id=user.id,
        username=user.username,
        cluster_id=run.cluster_id,
        thread_id=run.thread_id,
        run_id=run.id,
    )
    task = (getattr(request.app.state, "active_runs", {}) or {}).get(run_id)
    if task is not None:
        task.cancel()
    return RunOut.model_validate(run)


@runs_router.post("/{run_id}/approval")
def approve_run(
    run_id: str,
    payload: ApprovalRequest,
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """提交审批决策并恢复运行。

    校验顺序：
    1. run 归属；
    2. 存在 pending 审批且未过期；
    3. 决策数量与 action_requests 一致；
    4. 每个决策类型在该动作的 allowed_decisions 中；
    5. edit 决策的动作名必须一致。

    校验通过后更新审批记录和运行状态，返回 SSE 流继续执行。
    """
    run = session.get(Run, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="运行不存在")
    if run.user_id != user.id and user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="无权审批该运行")
    approval = session.scalar(
        select(Approval)
        .where(Approval.run_id == run_id, Approval.status == "pending")
        .order_by(Approval.created_at.desc())
    )
    if approval is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="没有待审批的请求")
    if approval.expires_at:
        expires_at = approval.expires_at
        # SQLite 读出的时间可能无时区，按 UTC 处理
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at < datetime.now(timezone.utc):
            approval.status = "expired"
            session.commit()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="审批已超时，请重新发起操作"
            )
    actions = approval.action_requests or []
    if len(payload.decisions) != len(actions):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"需要 {len(actions)} 个审批决策，收到 {len(payload.decisions)} 个",
        )

    # 把 API 的决策模型转换为 LangChain HITL 期望的结构
    decisions = []
    for index, decision in enumerate(payload.decisions):
        action = actions[index] if index < len(actions) else {}
        allowed = ["approve", "edit", "reject"]
        for config in approval.review_configs or []:
            if config.get("action_name") == action.get("name"):
                allowed = config.get("allowed_decisions") or allowed
                break
        if decision.type not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"动作 {action.get('name')} 不允许 {decision.type} 决策",
            )
        if decision.type == "edit":
            if decision.edited_action is None:
                raise HTTPException(status_code=400, detail="edit 决策必须提供 edited_action")
            if decision.edited_action.name != action.get("name"):
                raise HTTPException(
                    status_code=400, detail="edited_action.name 必须与原动作一致"
                )
            decisions.append(
                {
                    "type": "edit",
                    "edited_action": {
                        "name": decision.edited_action.name,
                        "args": decision.edited_action.args,
                    },
                }
            )
        elif decision.type == "reject":
            decisions.append({"type": "reject", "message": decision.message or "用户拒绝执行"})
        else:
            decisions.append({"type": "approve"})

    # 审批记录状态：只要有一个拒绝就是 rejected；有编辑则 edited；否则 approved
    if any(item["type"] == "reject" for item in decisions):
        approval.status = "rejected"
    elif any(item["type"] == "edit" for item in decisions):
        approval.status = "edited"
    else:
        approval.status = "approved"
    # 入库前脱敏；恢复执行使用上面的原始 decisions
    approval.decisions = redact_obj(decisions)
    approval.decided_by = user.id
    approval.decided_at = datetime.now(timezone.utc)
    run.status = "running"
    thread = session.get(Thread, run.thread_id)
    if thread:
        thread.status = "active"
        thread.updated_at = datetime.now(timezone.utc)
    session.commit()
    request.app.state.audit.record(
        event_type="approval",
        user_id=user.id,
        username=user.username,
        cluster_id=run.cluster_id,
        thread_id=run.thread_id,
        run_id=run.id,
        tool_name=approval.tool_name,
        risk_level=(approval.risk_levels or [None])[0],
        payload={
            "approval_id": approval.id,
            "actions": actions,
            "decisions": decisions,
            "status": approval.status,
        },
        success=approval.status != "rejected",
    )
    if thread is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    cluster = _get_cluster(session, thread.cluster_id)
    return StreamingResponse(
        _stream_generator(
            request=request,
            thread=thread,
            cluster=cluster,
            user=user,
            run_id=run.id,
            resume_decisions=decisions,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
