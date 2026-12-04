"""产物（Artifact）存储。

Agent 产生的诊断报告、日志片段、YAML 快照和巡检报告都会落盘，
避免大文本撑爆模型上下文。文件按“用户 / 会话”两级目录隔离，
数据库保存索引，下载时再次校验归属。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.agent.context import AgentContext
from app.config import Settings
from app.db import Database
from app.models import Artifact

# 只允许安全字符作为文件名，防止路径穿越和特殊字符问题
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class ArtifactService:
    """产物文件与索引的读写服务。"""

    def __init__(self, db: Database, settings: Settings) -> None:
        """绑定数据库与产物根目录。"""
        self.db = db
        self.settings = settings
        self.root = settings.artifact_dir
        self.root.mkdir(parents=True, exist_ok=True)

    def save(
        self,
        context: AgentContext,
        *,
        filename: str,
        content: str | bytes,
        content_type: str = "text/plain; charset=utf-8",
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """保存一个产物并返回其元数据。

        - 文件名会被清洗；重名时追加 8 位随机后缀；
        - 超过 `max_artifact_mb` 的内容会被截断；
        - 存储路径：`data/artifacts/<user_id>/<thread_id>/<filename>`。
        """
        safe = _SAFE_NAME.sub("_", (filename or "artifact.txt").strip())[:120] or "artifact.txt"
        thread_dir = self.root / str(context.user_id) / context.thread_id
        thread_dir.mkdir(parents=True, exist_ok=True)
        path = thread_dir / safe
        if path.exists():
            path = thread_dir / f"{path.stem}-{uuid.uuid4().hex[:8]}{path.suffix}"
        raw = content.encode("utf-8") if isinstance(content, str) else content
        max_bytes = self.settings.max_artifact_mb * 1024 * 1024
        if len(raw) > max_bytes:
            raw = raw[:max_bytes]
            content_type = content_type.split(";")[0] + "; charset=utf-8"
        path.write_bytes(raw)
        relative = path.relative_to(self.root).as_posix()
        artifact_id = uuid.uuid4().hex
        with self.db.session() as session:
            session.add(
                Artifact(
                    id=artifact_id,
                    thread_id=context.thread_id,
                    run_id=run_id or context.run_id,
                    user_id=context.user_id,
                    cluster_id=context.cluster_id,
                    filename=path.name,
                    relative_path=relative,
                    content_type=content_type,
                    size=len(raw),
                    created_at=datetime.now(timezone.utc),
                )
            )
            session.commit()
        return {
            "id": artifact_id,
            "filename": path.name,
            "relative_path": relative,
            "size": len(raw),
            "content_type": content_type,
            "truncated": len(raw) >= max_bytes,
        }

    def list_for_thread(
        self, thread_id: str, user_id: int, *, is_admin: bool = False
    ) -> list[dict[str, Any]]:
        """列出某会话的产物；非管理员只能看到自己的产物。"""
        with self.db.session() as session:
            stmt = select(Artifact).where(Artifact.thread_id == thread_id)
            if not is_admin:
                stmt = stmt.where(Artifact.user_id == user_id)
            rows = session.scalars(stmt.order_by(Artifact.created_at.desc())).all()
            return [
                {
                    "id": row.id,
                    "filename": row.filename,
                    "content_type": row.content_type,
                    "size": row.size,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                    "run_id": row.run_id,
                }
                for row in rows
            ]

    def get(
        self, artifact_id: str, user_id: int, *, is_admin: bool = False
    ) -> tuple[Path, dict] | None:
        """按 ID 获取产物路径与元数据；不存在或无权访问时返回 None。"""
        with self.db.session() as session:
            row = session.scalar(select(Artifact).where(Artifact.id == artifact_id))
            if row is None:
                return None
            if not is_admin and row.user_id != user_id:
                return None
            path = self.root / row.relative_path
            if not path.exists():
                return None
            return path, {
                "id": row.id,
                "filename": row.filename,
                "content_type": row.content_type,
                "size": row.size,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "thread_id": row.thread_id,
                "run_id": row.run_id,
            }
