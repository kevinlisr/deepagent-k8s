"""应用配置。

所有配置优先从环境变量读取，其次读取项目根目录的 `.env` 文件。
配置项分为基础信息、数据存储、模型、初始管理员、安全限额五组。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from dotenv import load_dotenv
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# 项目根目录（app 目录的上一级），用于定位 .env、skills、data 等资源
PROJECT_ROOT = Path(__file__).resolve().parent.parent

# pydantic-settings 只会把 .env 读取到 Settings 字段，不会把
# ANTHROPIC_API_KEY / OPENAI_API_KEY 等第三方 SDK 使用的变量写入 os.environ。
# 这里显式加载一次，确保 LangChain 模型客户端能读到 .env 中的 Key。
# override=False：已经存在的系统环境变量优先，避免 .env 覆盖生产环境配置。
load_dotenv(PROJECT_ROOT / ".env", override=False)


def apply_provider_env_aliases() -> None:
    """兼容不同 provider SDK 的环境变量命名。

    - langchain-openai 1.8.x 读取 ``OPENAI_API_BASE``，而部分文档使用
      ``OPENAI_BASE_URL``；这里把后者同步为前者。
    - DeepSeek 使用 OpenAI 兼容协议，允许直接写 DEEPSEEK_API_KEY /
      DEEPSEEK_BASE_URL，避免用户同时维护两套变量。
    """
    if os.getenv("OPENAI_BASE_URL") and not os.getenv("OPENAI_API_BASE"):
        os.environ["OPENAI_API_BASE"] = os.environ["OPENAI_BASE_URL"]
    if os.getenv("DEEPSEEK_API_KEY") and not os.getenv("OPENAI_API_KEY"):
        os.environ["OPENAI_API_KEY"] = os.environ["DEEPSEEK_API_KEY"]
    if os.getenv("DEEPSEEK_BASE_URL") and not os.getenv("OPENAI_API_BASE"):
        os.environ["OPENAI_API_BASE"] = os.environ["DEEPSEEK_BASE_URL"]


apply_provider_env_aliases()


class Settings(BaseSettings):
    """从环境变量 / .env 加载的运行时配置。"""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",  # 忽略未声明的环境变量，避免与系统环境冲突
        case_sensitive=False,
    )

    # ===== 基础信息 =====
    app_name: str = "K8sOps Agent"
    environment: str = "dev"  # dev / staging / prod
    debug: bool = False
    secret_key: str = "dev-insecure-change-me-please-use-32-bytes"  # JWT 签名密钥
    encryption_key: str | None = None  # 可选：32 字节 AES 密钥的 base64 编码

    # ===== 数据存储 =====
    data_dir: Path = PROJECT_ROOT / "data"
    skills_dir: Path = PROJECT_ROOT / "skills"
    # 默认使用 SQLite，生产可切换 PostgreSQL
    database_url: str = "sqlite:///./data/k8sops.db"
    checkpoint_url: str | None = None  # LangGraph checkpoint 连接串
    store_url: str | None = None  # LangGraph Store 连接串

    # ===== 模型 =====
    llm_model: str = "anthropic:claude-sonnet-5-5"
    llm_temperature: float = 0.0
    llm_max_tokens: int = 8192

    # ===== 初始管理员 =====
    admin_username: str = "admin"
    admin_password: str = "admin123"

    # ===== 安全与限额 =====
    access_token_expire_minutes: int = 720  # JWT 有效期
    read_only_default: bool = True  # 新接入集群默认只读
    approval_timeout_seconds: int = 1800  # 审批超时时间
    max_replicas: int = 20  # 单次扩缩容的副本数上限
    max_batch_resources: int = 20  # 单次批量操作资源数上限
    max_log_lines: int = 2000  # 单次读取日志的最大行数
    max_artifact_mb: int = 10  # 单个产物文件大小上限
    max_tool_calls_per_run: int = 40  # 单次运行的工具调用预算
    max_parallel_subagents: int = 4  # 预留的并行子代理上限
    offload_threshold_bytes: int = 262_144  # 大结果落盘阈值（约 256KB）

    # 列表字段默认值。NoDecode 关闭 pydantic-settings 的 JSON 预解析，
    # 这样 .env 中可以直接写逗号分隔值（如 ALLOWED_ORIGINS=a,b）。
    # 校验器同时兼容 CSV 和 JSON 数组两种格式。
    protected_namespaces: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["kube-system", "kube-public", "kube-node-lease"]
    )
    allowed_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:8000", "http://127.0.0.1:8000"]
    )

    @field_validator("allowed_origins", "protected_namespaces", mode="before")
    @classmethod
    def _split_csv(cls, value):
        """解析列表配置。

        支持两种写法：
        - `ALLOWED_ORIGINS=http://a,http://b`（逗号分隔，推荐）
        - `ALLOWED_ORIGINS=["http://a","http://b"]`（JSON 数组）
        """
        if value is None:
            return value
        if isinstance(value, str):
            text = value.strip()
            # 兼容历史/手工编写的 JSON 数组
            if text.startswith("["):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        return [str(item).strip() for item in parsed if str(item).strip()]
                except json.JSONDecodeError:
                    pass
            return [item.strip() for item in text.split(",") if item.strip()]
        if isinstance(value, (list, tuple, set)):
            return [str(item).strip() for item in value if str(item).strip()]
        return value

    @property
    def checkpoint_dsn(self) -> str:
        """LangGraph checkpointer 使用的连接串。

        SQLite 模式下使用独立的 checkpoint 文件；PostgreSQL 模式下默认与主库共用。
        """
        if self.checkpoint_url:
            return self.checkpoint_url
        if self.database_url.startswith("sqlite"):
            return str(self.data_dir / "checkpoints.sqlite")
        return self.database_url

    @property
    def store_dsn(self) -> str:
        """LangGraph Store 使用的连接串（用于 Memory 等跨会话数据）。"""
        if self.store_url:
            return self.store_url
        if self.database_url.startswith("sqlite"):
            return str(self.data_dir / "store.sqlite")
        return self.database_url

    @property
    def use_postgres(self) -> bool:
        """是否使用 PostgreSQL 作为持久化后端。"""
        return self.database_url.startswith("postgresql")

    @property
    def sqlalchemy_url(self) -> str:
        """转换为 SQLAlchemy 可识别的驱动 URL。

        `postgresql://` 默认使用 psycopg2；本项目安装的是 psycopg3，
        因此显式改写为 `postgresql+psycopg://`。
        """
        url = self.database_url
        if url.startswith("postgresql://") and "+psycopg" not in url:
            return url.replace("postgresql://", "postgresql+psycopg://", 1)
        return url

    @property
    def artifact_dir(self) -> Path:
        """诊断报告、日志片段和 YAML 快照的存储根目录。"""
        return self.data_dir / "artifacts"

    @property
    def encryption_bytes(self) -> bytes:
        """返回 32 字节 AES-256-GCM 密钥。

        优先使用显式配置的 ENCRYPTION_KEY；未配置时由 SECRET_KEY 做 SHA-256 派生。
        后者适合开发环境，生产环境建议单独配置 ENCRYPTION_KEY。
        """
        if self.encryption_key:
            raw = base64.urlsafe_b64decode(self.encryption_key.encode())
            if len(raw) != 32:
                raise ValueError("ENCRYPTION_KEY must decode to 32 bytes")
            return raw
        return hashlib.sha256(self.secret_key.encode("utf-8")).digest()

    def ensure_dirs(self) -> None:
        """确保运行所需目录存在（数据目录、产物目录、Skills 目录）。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.skills_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """全局配置单例；进程内只解析一次 .env。"""
    return Settings()
