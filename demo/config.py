"""Demo 框架运行配置。

Demo 是独立项目：只读取 ``demo/.env``（或已存在的进程环境变量），
不读取仓库根目录的 ``.env``，也不回退到主应用的 ``LLM_MODEL``。
配置只保存“框架如何运行”，不保存用户身份、租户和权限。
后者属于单次运行上下文，应由调用方在每次请求中传入。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

DEMO_ROOT = Path(__file__).resolve().parent
# 可通过 DEMO_ENV_FILE 指向其他文件；默认只加载 demo 自己的 .env
DEMO_ENV_FILE = Path(os.getenv("DEMO_ENV_FILE", str(DEMO_ROOT / ".env")))
load_dotenv(DEMO_ENV_FILE, override=False)


def apply_provider_env_aliases() -> None:
    """兼容 OpenAI 兼容网关（含 DeepSeek）的环境变量命名。"""
    if os.getenv("OPENAI_BASE_URL") and not os.getenv("OPENAI_API_BASE"):
        os.environ["OPENAI_API_BASE"] = os.environ["OPENAI_BASE_URL"]
    if os.getenv("DEEPSEEK_API_KEY") and not os.getenv("OPENAI_API_KEY"):
        os.environ["OPENAI_API_KEY"] = os.environ["DEEPSEEK_API_KEY"]
    if os.getenv("DEEPSEEK_BASE_URL") and not os.getenv("OPENAI_API_BASE"):
        os.environ["OPENAI_API_BASE"] = os.environ["DEEPSEEK_BASE_URL"]


apply_provider_env_aliases()


def _env_bool(name: str, default: bool) -> bool:
    """读取布尔环境变量，兼容常见的是/否写法。"""

    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(slots=True)
class DemoConfig:
    """Deep Agents Demo 的进程级配置。

    Attributes:
        model:
            传给 ``create_deep_agent`` 的模型标识或模型对象。
            开发和自动化测试时可以传入 ``BaseChatModel`` 对象。
        persistence:
            持久化模式。memory 适合测试；sqlite 适合本地演示；
            postgres 适合多进程部署。
        data_dir:
            本地产物、审计日志和 SQLite 文件目录。
        skills_dir:
            Skills 的宿主机根目录。Agent 内统一通过 ``/skills/`` 访问。
        sqlite_dir:
            SQLite checkpoint 和 Store 的目录，默认与 data_dir 一致。
        postgres_checkpoint_url:
            PostgreSQL checkpoint 连接串，仅在 persistence=postgres 时使用。
        postgres_store_url:
            PostgreSQL Store 连接串，仅在 persistence=postgres 时使用。
        max_tool_calls:
            单次运行允许的工具调用预算。
        debug:
            是否开启 LangGraph 调试输出。
    """

    model: str | object = field(
        default_factory=lambda: os.getenv("DEMO_MODEL", "anthropic:claude-sonnet-5-5")
    )
    persistence: Literal["memory", "sqlite", "postgres"] = "memory"
    data_dir: Path = DEMO_ROOT / ".data"
    skills_dir: Path = DEMO_ROOT / "skills"
    sqlite_dir: Path | None = None
    postgres_checkpoint_url: str | None = None
    postgres_store_url: str | None = None
    max_tool_calls: int = 40
    debug: bool = False

    @classmethod
    def from_env(cls) -> DemoConfig:
        """从环境变量创建配置。

        常用变量：

        - ``DEMO_MODEL``：模型标识，例如 ``openai:deepseek-chat``；
        - ``DEMO_PERSISTENCE``：memory/sqlite/postgres；
        - ``DEMO_DATA_DIR``：本地数据目录；
        - ``DEMO_ENV_FILE``：可选，自定义 Demo 环境文件路径；
        - ``CHECKPOINT_URL`` 与 ``STORE_URL``：PostgreSQL 连接串；
        - ``DEMO_DEBUG``：是否开启调试。

        这些变量可以写在 ``demo/.env``，也可以通过进程环境变量传入。
        """

        return cls(
            persistence=os.getenv("DEMO_PERSISTENCE", "memory").lower(),  # type: ignore[arg-type]
            data_dir=Path(os.getenv("DEMO_DATA_DIR", str(DEMO_ROOT / ".data"))),
            debug=_env_bool("DEMO_DEBUG", False),
            postgres_checkpoint_url=os.getenv("CHECKPOINT_URL"),
            postgres_store_url=os.getenv("STORE_URL"),
            max_tool_calls=int(os.getenv("DEMO_MAX_TOOL_CALLS", "40")),
        )

    @property
    def sqlite_path(self) -> Path:
        """返回 SQLite 数据库目录。"""

        return self.sqlite_dir or self.data_dir

    @property
    def audit_path(self) -> Path:
        """返回 JSONL 审计文件路径。"""

        return self.data_dir / "audit.jsonl"

    def ensure_dirs(self) -> None:
        """创建 Demo 运行所需目录。

        此方法只应在真正启动运行时调用。仅导入场景或执行静态配置检查时
        不应创建目录，避免测试或构建过程产生隐式文件。
        """

        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.sqlite_path.mkdir(parents=True, exist_ok=True)

    def validate(self) -> None:
        """在构建 Agent 前做快速配置校验。"""

        if self.persistence not in {"memory", "sqlite", "postgres"}:
            raise ValueError("persistence 必须是 memory、sqlite 或 postgres")
        if self.max_tool_calls < 1:
            raise ValueError("max_tool_calls 必须大于 0")
        if self.persistence == "postgres":
            if not self.postgres_checkpoint_url:
                raise ValueError("PostgreSQL 模式需要 CHECKPOINT_URL")
            if not self.postgres_store_url:
                raise ValueError("PostgreSQL 模式需要 STORE_URL")
