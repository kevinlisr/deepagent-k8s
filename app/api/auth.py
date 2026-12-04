"""认证与用户管理接口。"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_session, require_admin
from app.models import User
from app.schemas import LoginRequest, TokenResponse, UserCreate, UserOut
from app.security import create_access_token, hash_password, verify_password

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, request: Request, session: Session = Depends(get_session)):
    """用户名密码登录，成功后返回 JWT。

    无论用户不存在、被禁用还是密码错误，都返回同一句提示，
    避免通过错误信息枚举用户名。
    """
    user = session.scalar(select(User).where(User.username == payload.username))
    if user is None or not user.is_active or not verify_password(payload.password, user.password_hash):
        # 只记录用户名，绝不记录密码；便于排查“数据库密码与 .env 不一致”
        logger.warning("Login failed for username=%r", payload.username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="用户名或密码错误"
        )
    settings = request.app.state.settings
    token = create_access_token(
        user_id=user.id,
        username=user.username,
        role=user.role,
        secret_key=settings.secret_key,
        expires_minutes=settings.access_token_expire_minutes,
    )
    return TokenResponse(access_token=token, user=UserOut.model_validate(user))


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    """返回当前登录用户信息，前端启动时用于校验 token 是否有效。"""
    return UserOut.model_validate(user)


@router.get("/users", response_model=list[UserOut])
def list_users(
    _admin: User = Depends(require_admin), session: Session = Depends(get_session)
):
    """管理员查看用户列表。"""
    return [UserOut.model_validate(user) for user in session.scalars(select(User)).all()]


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserCreate,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """管理员创建用户。密码以 PBKDF2 哈希存储。"""
    existing = session.scalar(select(User).where(User.username == payload.username))
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="用户名已存在")
    user = User(
        username=payload.username,
        password_hash=hash_password(payload.password),
        role=payload.role,
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    return UserOut.model_validate(user)


@router.patch("/users/{user_id}", response_model=UserOut)
def update_user(
    user_id: int,
    payload: dict,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """管理员修改用户角色、启用状态或重置密码。

    使用宽松的 dict 入参，便于后续扩展字段；只处理明确支持的键。
    """
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    if "role" in payload:
        if payload["role"] not in {"admin", "operator", "viewer"}:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="无效角色")
        user.role = payload["role"]
    if "is_active" in payload:
        user.is_active = bool(payload["is_active"])
    if payload.get("password"):
        user.password_hash = hash_password(str(payload["password"]))
    session.commit()
    session.refresh(user)
    return UserOut.model_validate(user)
