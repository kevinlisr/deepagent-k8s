"""FastAPI 应用入口。

负责：
1. 应用启动/关闭生命周期（数据库、checkpointer、Store、AgentRuntime）；
2. 注册 REST / SSE 路由；
3. 挂载 Web 控制台静态资源；
4. 初始化默认管理员。
"""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select

from app import __version__
from app.agent.policies import PolicyEngine
from app.agent.runtime import AgentRuntime
from app.api import artifacts, audit, auth, clusters, memory, skills, system, threads
from app.artifacts import ArtifactService
from app.audit import AuditService
from app.config import PROJECT_ROOT, Settings, get_settings
from app.db import Database
from app.k8s.connection import K8sClientManager
from app.models import User
from app.security import KubeconfigCipher, hash_password
from app.services import Services, configure_services

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


def _seed_admin(db: Database, settings: Settings) -> None:
    """首次启动时创建默认管理员；已存在则跳过。"""
    with db.session() as session:
        existing = session.scalar(select(User).where(User.username == settings.admin_username))
        if existing is not None:
            return
        session.add(
            User(
                username=settings.admin_username,
                password_hash=hash_password(settings.admin_password),
                role="admin",
            )
        )
        session.commit()
        logger.info("Created bootstrap admin user %r", settings.admin_username)
        if settings.admin_password == "admin123":
            logger.warning(
                "Bootstrap admin is using the default password; change ADMIN_PASSWORD immediately."
            )


def create_app(settings: Settings | None = None) -> FastAPI:
    """创建 FastAPI 应用。

    传入 `settings` 主要用于测试隔离；生产环境使用 `get_settings()` 读取 .env。
    """
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """应用生命周期：启动时初始化依赖，关闭时释放连接。"""
        settings.ensure_dirs()

        # 业务库：用户、集群、会话、审批、审计、产物索引
        db = Database(settings.sqlalchemy_url)
        db.create_all()
        _seed_admin(db, settings)

        # 应用级服务
        cipher = KubeconfigCipher(settings.encryption_bytes)
        manager = K8sClientManager(db, cipher, settings)
        artifacts_service = ArtifactService(db, settings)
        audit_service = AuditService(db)
        policy = PolicyEngine(settings)
        services = Services(
            settings=settings,
            db=db,
            cipher=cipher,
            manager=manager,
            artifacts=artifacts_service,
            audit=audit_service,
            policy=policy,
        )
        configure_services(services)

        # LangGraph 持久化：checkpoint 保存对话/中断状态，store 保存 Memory 等跨会话数据。
        # 使用 AsyncExitStack 统一管理两种后端的生命周期。
        stack = AsyncExitStack()
        if settings.use_postgres:
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
            from langgraph.store.postgres.aio import AsyncPostgresStore

            saver = await stack.enter_async_context(
                AsyncPostgresSaver.from_conn_string(settings.checkpoint_dsn)
            )
            await saver.setup()
            store = await stack.enter_async_context(
                AsyncPostgresStore.from_conn_string(settings.store_dsn)
            )
            await store.setup()
        else:
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
            from langgraph.store.sqlite.aio import AsyncSqliteStore

            saver = await stack.enter_async_context(
                AsyncSqliteSaver.from_conn_string(str(settings.data_dir / "checkpoints.sqlite"))
            )
            store = await stack.enter_async_context(
                AsyncSqliteStore.from_conn_string(str(settings.data_dir / "store.sqlite"))
            )

        # Agent 在进程启动时构建一次，后续请求通过运行时上下文区分用户/集群
        runtime = AgentRuntime(
            settings=settings,
            policy=policy,
            audit=audit_service,
            checkpointer=saver,
            store=store,
        )

        # 暴露给路由和中间件使用
        app.state.settings = settings
        app.state.db = db
        app.state.cipher = cipher
        app.state.manager = manager
        app.state.artifacts = artifacts_service
        app.state.audit = audit_service
        app.state.policy = policy
        app.state.services = services
        app.state.checkpointer = saver
        app.state.store = store
        app.state.runtime = runtime
        app.state.active_runs = {}  # run_id -> asyncio.Task，用于取消运行

        logger.info(
            "K8sOps Agent started (env=%s, model=%s)", settings.environment, settings.llm_model
        )
        try:
            yield
        finally:
            # 优雅关闭：先断开 K8s 客户端，再释放数据库与 LangGraph 连接
            manager.close_all()
            db.close()
            await stack.aclose()

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description="Kubernetes 1.20+ 智能运维 Agent",
        lifespan=lifespan,
    )
    app.state.settings = settings

    # Web 控制台与 API 同源部署；开发时也允许配置额外的前端地址
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins or ["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 所有业务接口统一挂在 /api/v1 下
    prefix = "/api/v1"
    app.include_router(auth.router, prefix=prefix)
    app.include_router(clusters.router, prefix=prefix)
    app.include_router(threads.router, prefix=prefix)
    app.include_router(threads.runs_router, prefix=prefix)
    app.include_router(artifacts.router, prefix=prefix)
    app.include_router(audit.router, prefix=prefix)
    app.include_router(skills.router, prefix=prefix)
    app.include_router(memory.router, prefix=prefix)
    app.include_router(system.router, prefix=prefix)

    # 静态资源采用无构建步骤的 HTML/CSS/JS
    static_dir = PROJECT_ROOT / "app" / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        """返回 Web 控制台首页；静态资源缺失时回退到 JSON 提示。"""
        index_file: Path = static_dir / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
        return JSONResponse(
            {
                "app": settings.app_name,
                "version": __version__,
                "docs": "/docs",
                "message": "前端静态资源尚未构建，请访问 /docs 查看 API",
            }
        )

    return app


# uvicorn 入口：`uvicorn app.main:app`
app = create_app()
