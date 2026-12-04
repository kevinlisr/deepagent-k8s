"""产物下载接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse

from app.api.deps import get_current_user
from app.models import User
from app.services import get_services

router = APIRouter(prefix="/artifacts", tags=["artifacts"])


@router.get("/{artifact_id}")
def download_artifact(artifact_id: str, user: User = Depends(get_current_user)):
    """下载产物文件。

    产物服务会校验文件归属：普通用户只能下载自己的文件，管理员不受限。
    下载响应使用原始 content-type，文件名保持保存时的名称。
    """
    found = get_services().artifacts.get(
        artifact_id, user.id, is_admin=user.role == "admin"
    )
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="产物不存在或无权访问")
    path, meta = found
    return FileResponse(
        path,
        media_type=meta.get("content_type") or "application/octet-stream",
        filename=meta.get("filename") or path.name,
    )
