"""数据库初始化与连接管理。

本模块只负责业务库（用户、集群、会话、审批、审计、产物等），
LangGraph 的 checkpoint 和 Store 使用独立的连接串，在 `app.main` 中初始化。
"""

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base


class Database:
    """持有一个应用实例的 SQLAlchemy Engine 和 Session 工厂。"""

    def __init__(self, url: str) -> None:
        """创建 Engine 和 Session 工厂。"""
        connect_args = {}
        if url.startswith("sqlite"):
            # SQLite 默认禁止跨线程复用连接；FastAPI 的同步端点可能在线程池中执行，
            # 因此关闭该检查。写操作仍由 SQLAlchemy Session 串行管理。
            connect_args["check_same_thread"] = False
        self.engine = create_engine(
            url,
            connect_args=connect_args,
            pool_pre_ping=True,  # 取连接前 ping 一次，避免使用失效的数据库连接
            future=True,
        )
        self.session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            # 提交后不过期对象，便于流式响应生成器继续读取 ORM 字段
            expire_on_commit=False,
            class_=Session,
        )

    def create_all(self) -> None:
        """创建所有业务表。

        MVP 使用 `create_all` 而不是 Alembic 迁移；表结构变更时需要手工迁移或重建库。
        """
        Base.metadata.create_all(self.engine)

    def session(self) -> Session:
        """创建一个新的数据库会话，调用方负责关闭。"""
        return self.session_factory()

    def close(self) -> None:
        """应用关闭时释放连接池。"""
        self.engine.dispose()

    def dependency(self) -> Iterator[Session]:
        """FastAPI 依赖注入形式：请求结束后自动关闭会话。"""
        session = self.session()
        try:
            yield session
        finally:
            session.close()
