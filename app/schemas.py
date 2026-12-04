"""API 请求体与响应体模型（Pydantic）。

这些模型只负责接口层的数据校验和序列化，不包含业务逻辑。
所有输出模型都避免包含 kubeconfig、密码哈希等敏感字段。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


# ===== 认证与用户 =====
class LoginRequest(BaseModel):
    """登录请求。"""

    username: str
    password: str


class UserOut(BaseModel):
    """用户公开信息；不包含密码哈希。"""

    id: int
    username: str
    role: str

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    """登录成功后返回的 JWT 与用户信息。"""

    access_token: str
    token_type: str = "bearer"
    user: UserOut


class UserCreate(BaseModel):
    """管理员创建用户。"""

    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=6, max_length=128)
    role: Literal["admin", "operator", "viewer"] = "viewer"


# ===== 集群 =====
class ClusterCreate(BaseModel):
    """接入新集群。

    `skip_test=True` 可在网络暂不可达时先保存 kubeconfig；
    `force=True` 允许接入低于 1.20 的集群（不推荐，后续工具仍可能拒绝）。
    """

    name: str = Field(min_length=1, max_length=128)
    environment: str = "dev"
    kubeconfig: str  # kubeconfig 原文（YAML/JSON），后端解析后加密存储
    context: str | None = None
    read_only: bool | None = None  # 为空时使用系统默认值
    allowed_namespaces: list[str] = Field(default_factory=list)
    protected_namespaces: list[str] | None = None
    skip_test: bool = False
    force: bool = False


class ClusterUpdate(BaseModel):
    """更新集群配置；所有字段可选，只更新提供的字段。"""

    name: str | None = None
    environment: str | None = None
    kubeconfig: str | None = None
    context: str | None = None
    read_only: bool | None = None
    allowed_namespaces: list[str] | None = None
    protected_namespaces: list[str] | None = None
    skip_test: bool = False
    force: bool = False


class ClusterOut(BaseModel):
    """集群公开信息；不包含 kubeconfig。"""

    id: int
    name: str
    environment: str
    api_server: str | None
    context_name: str | None
    version: str | None
    support_level: str
    status: str
    read_only: bool
    allowed_namespaces: list[str]
    protected_namespaces: list[str]
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_checked_at: datetime | None = None

    model_config = {"from_attributes": True}


class ConnectionTestResult(BaseModel):
    """集群连接测试结果。"""

    ok: bool
    api_server: str | None = None
    version: str | None = None
    minor: int | None = None
    support_level: str | None = None
    warning: str | None = None
    warnings: list[str] = Field(default_factory=list)
    node_count: int | None = None
    metrics_available: bool | None = None


# ===== 会话与消息 =====
class ThreadCreate(BaseModel):
    """创建会话时必须指定集群。"""

    cluster_id: int
    title: str | None = None


class ThreadOut(BaseModel):
    """会话列表/详情中的会话信息。"""

    id: str
    cluster_id: int
    cluster_name: str | None = None
    title: str
    status: str
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class MessageRequest(BaseModel):
    """发送给 Agent 的用户消息。"""

    content: str = Field(min_length=1, max_length=20_000)


# ===== 审批 =====
class EditedAction(BaseModel):
    """审批时修改后的工具动作；name 必须与原动作一致。"""

    name: str
    args: dict[str, Any]


class ApprovalDecision(BaseModel):
    """单个动作的审批决策。

    - approve：按原参数执行；
    - edit：使用 edited_action 中的参数执行；
    - reject：拒绝执行，可附带原因。
    """

    type: Literal["approve", "edit", "reject"]
    edited_action: EditedAction | None = None
    message: str | None = None


class ApprovalRequest(BaseModel):
    """一次审批请求中的全部决策，顺序与 action_requests 对应。"""

    decisions: list[ApprovalDecision]


class ApprovalOut(BaseModel):
    """审批记录公开信息；action_requests 已脱敏。"""

    id: str
    run_id: str
    thread_id: str
    tool_name: str
    action_requests: list[dict]
    review_configs: list[dict]
    risk_levels: list[str]
    status: str
    decisions: list[dict] | None = None
    decided_at: datetime | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None

    model_config = {"from_attributes": True}


class RunOut(BaseModel):
    """运行状态。"""

    id: str
    thread_id: str
    status: str
    error: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None

    model_config = {"from_attributes": True}


# ===== 产物与审计 =====
class ArtifactOut(BaseModel):
    """产物文件元数据。"""

    id: str
    filename: str
    content_type: str
    size: int
    created_at: str | None = None
    run_id: str | None = None


class AuditOut(BaseModel):
    """审计事件；payload 在入库前已脱敏。"""

    id: int
    user_id: int | None
    username: str | None
    cluster_id: int | None
    thread_id: str | None
    run_id: str | None
    event_type: str
    tool_name: str | None
    risk_level: str | None
    payload: dict | None
    success: bool | None
    duration_ms: int | None
    created_at: datetime | None

    model_config = {"from_attributes": True}


# ===== Memory 与 Skills =====
class MemoryUpdate(BaseModel):
    """当前用户在某集群下的 AGENTS.md 内容。"""

    content: str = Field(max_length=200_000)


class SkillCreate(BaseModel):
    """创建 Skill；名称必须全小写、用连字符分隔且与目录名一致。"""

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
    description: str = Field(min_length=1, max_length=1024)
    content: str | None = Field(default=None, max_length=200_000)


class SkillUpdate(BaseModel):
    """更新 Skill 的描述或正文。"""

    description: str | None = Field(default=None, max_length=1024)
    content: str | None = Field(default=None, max_length=200_000)


class SkillOut(BaseModel):
    """Skill 元数据；列表接口通常不返回 content。"""

    name: str
    description: str
    content: str | None = None
