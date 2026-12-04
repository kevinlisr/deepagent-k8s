"""LangGraph checkpoint 与 Store 生命周期管理。

Deep Agents 的“持久化”至少涉及两类数据：

- Checkpointer：对话、todo、interrupt 和运行中的 graph state；
- Store：跨 thread 的长期 Memory 或其他共享资源。

这两个对象通常都是异步上下文管理器，本模块用 AsyncExitStack 统一管理，
避免业务代码重复编写启动和释放逻辑。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from demo.config import DemoConfig


@dataclass(slots=True)
class Persistence:
    """一组可用的 checkpoint 和 Store。"""

    checkpointer: Any
    store: Any
    mode: str


@asynccontextmanager
async def open_persistence(config: DemoConfig) -> AsyncIterator[Persistence]:
    """打开配置指定的持久化后端。

    用法::

        async with open_persistence(config) as persistence:
            built = build_agent(..., checkpointer=persistence.checkpointer,
                                store=persistence.store)
    """

    config.validate()
    stack = AsyncExitStack()
    try:
        if config.persistence == "memory":
            # 内存后端仅用于测试或单进程 Demo，不跨进程、不跨重启。
            from langgraph.checkpoint.memory import InMemorySaver
            from langgraph.store.memory import InMemoryStore

            yield Persistence(
                checkpointer=InMemorySaver(),
                store=InMemoryStore(),
                mode="memory",
            )
            return

        config.ensure_dirs()
        if config.persistence == "postgres":
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
            from langgraph.store.postgres.aio import AsyncPostgresStore

            checkpointer = await stack.enter_async_context(
                AsyncPostgresSaver.from_conn_string(str(config.postgres_checkpoint_url))
            )
            await checkpointer.setup()
            store = await stack.enter_async_context(AsyncPostgresStore.from_conn_string(str(config.postgres_store_url)))
            await store.setup()
        else:
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
            from langgraph.store.sqlite.aio import AsyncSqliteStore

            checkpointer = await stack.enter_async_context(
                AsyncSqliteSaver.from_conn_string(str(config.sqlite_path / "checkpoints.sqlite"))
            )
            store = await stack.enter_async_context(
                AsyncSqliteStore.from_conn_string(str(config.sqlite_path / "store.sqlite"))
            )

        yield Persistence(
            checkpointer=checkpointer,
            store=store,
            mode=config.persistence,
        )
    finally:
        await stack.aclose()
