"""FastAPI 依赖项。

提供数据库会话、JWT 身份解析和角色校验。
路由通过 `Depends(...)` 使用这些依赖，避免每个接口重复写鉴权逻辑。
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import Database
from app.models import User
from app.security import decode_access_token

# auto_error=False：未携带 token 时由我们自己返回统一的中文 401
bearer = HTTPBearer(auto_error=False)


def get_db(request: Request) -> Database:
    """从应用状态获取数据库对象。"""
    return request.app.state.db


def get_session(db: Database = Depends(get_db)):
    """为每个请求创建独立 Session，请求结束后关闭。"""
    session = db.session()
    try:
        yield session
    finally:
        session.close()


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    session: Session = Depends(get_session),
) -> User:
    """解析 Bearer JWT 并加载当前用户。

    - 未携带 token：401；
    - token 无效/过期：401；
    - 用户不存在或已禁用：401。
    """
    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录")
    try:
        payload = decode_access_token(
            credentials.credentials, request.app.state.settings.secret_key
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    user = session.scalar(select(User).where(User.id == int(payload["sub"])))
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在或已禁用"
        )
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    """仅管理员可访问的依赖（集群、用户、Skills 管理）。"""
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要管理员权限")
    return user


def require_operator(user: User = Depends(get_current_user)) -> User:
    """operator 或 admin 可访问的依赖（预留）。"""
    if user.role not in {"admin", "operator"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="需要 operator 或 admin 权限"
        )
    return user
