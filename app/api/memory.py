"""按“用户 + 集群”隔离的 Memory 接口。

Memory 文件路径固定为 `/memories/AGENTS.md`，底层使用 LangGraph Store，
命名空间为 `("memories", user_id, cluster_id)`。
它与 Agent 运行时中 StoreBackend 的命名空间保持一致，
因此这里写入的内容会在下一轮对话注入 system prompt。
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_session
from app.models import Cluster, User
from app.schemas import MemoryUpdate

router = APIRouter(prefix="/clusters", tags=["memory"])

MEMORY_KEY = "/AGENTS.md"


def _namespace(user: User, cluster_id: int) -> tuple[str, ...]:
    """与 AgentRuntime._memory_namespace 保持一致的命名空间。"""
    return ("memories", str(user.id), str(cluster_id))


@router.get("/{cluster_id}/memory")
async def get_memory(
    cluster_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """读取当前用户在该集群下的 Memory 内容。"""
    if session.get(Cluster, cluster_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="集群不存在")
    store = request.app.state.store
    try:
        item = await store.aget(_namespace(user, cluster_id), MEMORY_KEY)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取 Memory 失败: {exc}") from exc
    content = ""
    if item is not None:
        content = (item.value or {}).get("content", "")
    return {
        "content": content,
        "updated_at": (item.value or {}).get("modified_at") if item else None,
    }


@router.put("/{cluster_id}/memory")
async def update_memory(
    cluster_id: int,
    payload: MemoryUpdate,
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """覆盖保存当前用户在该集群下的 Memory。

    Store 中保存的是 `FileData` 结构（content + encoding + 时间戳），
    这样 StoreBackend 可以直接作为虚拟文件读取。
    """
    if session.get(Cluster, cluster_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="集群不存在")
    store = request.app.state.store
    now = datetime.now(timezone.utc).isoformat()
    try:
        await store.aput(
            _namespace(user, cluster_id),
            MEMORY_KEY,
            {
                "content": payload.content,
                "encoding": "utf-8",
                "modified_at": now,
                "created_at": now,
            },
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"保存 Memory 失败: {exc}") from exc
    return {"ok": True, "updated_at": now}
