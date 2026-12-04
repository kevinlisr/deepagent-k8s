"""API 与 Agent 流程测试的共享 fixture。

测试使用临时 SQLite、独立 data 目录和确定性 Fake 模型，
不依赖真实 Kubernetes 集群或模型 API Key。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from app.config import PROJECT_ROOT, Settings
from app.main import create_app


class FakeToolModel(BaseChatModel):
    """按预设顺序返回 AIMessage 的确定性模型。

    用于模拟“调用工具 → 等待审批 → 恢复执行”等流程。
    """

    responses: list[AIMessage]
    index: int = 0

    @property
    def _llm_type(self) -> str:
        return "fake-tool-model"

    def bind_tools(self, tools, **kwargs):  # noqa: ANN001, ANN201
        # 测试模型忽略工具绑定，直接按预设响应返回
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop=None,
        run_manager=None,
        **kwargs,
    ) -> ChatResult:
        # 超出预设数量后重复最后一条，避免测试因额外模型调用而失败
        message = self.responses[min(self.index, len(self.responses) - 1)]
        object.__setattr__(self, "index", self.index + 1)
        return ChatResult(generations=[ChatGeneration(message=message)])


class CaptureModel(BaseChatModel):
    """记录收到的全部消息，用于断言 Memory / Skills 是否注入 system prompt。"""

    seen: list = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "capture-model"

    def bind_tools(self, tools, **kwargs):  # noqa: ANN001, ANN201
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop=None,
        run_manager=None,
        **kwargs,
    ) -> ChatResult:
        object.__setattr__(self, "seen", list(messages))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    """每个测试用独立的临时目录和 SQLite，避免相互污染。"""
    data_dir = tmp_path / "data"
    test_settings = Settings(
        database_url=f"sqlite:///{data_dir / 'test.db'}",
        data_dir=data_dir,
        skills_dir=PROJECT_ROOT / "skills",
        secret_key="test-secret-key-that-is-long-enough-32",
        admin_username="admin",
        admin_password="admin123",
        read_only_default=True,
        allowed_origins=["http://testserver"],
    )
    test_settings.ensure_dirs()
    return test_settings


@pytest.fixture()
def client(settings: Settings):
    """带 lifespan 的 TestClient：会真正初始化数据库、checkpointer、Store 和 Agent。"""
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def token(client: TestClient) -> str:
    """用默认管理员登录，返回 JWT。"""
    response = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "admin123"},
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


@pytest.fixture()
def auth(token: str) -> dict:
    """可直接用于请求头的 Authorization 字典。"""
    return {"Authorization": f"Bearer {token}"}


# 仅用于解析/存储的测试 kubeconfig，不会真正连接
KUBECONFIG = """apiVersion: v1
kind: Config
clusters:
- name: test
  cluster:
    server: https://127.0.0.1:6443
    insecure-skip-tls-verify: true
contexts:
- name: test
  context:
    cluster: test
    user: test
current-context: test
users:
- name: test
  user:
    token: test-token
"""


def create_cluster(
    client: TestClient,
    auth: dict,
    name: str = "test-cluster",
    read_only: bool = True,
) -> dict:
    """创建测试集群（skip_test=True，不发起真实连接）。"""
    response = client.post(
        "/api/v1/clusters",
        headers=auth,
        json={
            "name": name,
            "environment": "dev",
            "kubeconfig": KUBECONFIG,
            "skip_test": True,
            "read_only": read_only,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_thread(client: TestClient, auth: dict, cluster_id: int) -> dict:
    """创建测试会话。"""
    response = client.post(
        "/api/v1/threads", headers=auth, json={"cluster_id": cluster_id}
    )
    assert response.status_code == 201, response.text
    return response.json()


def parse_sse(text: str) -> list[dict]:
    """把 SSE 文本解析为事件字典列表。"""
    events = []
    for frame in text.split("\n\n"):
        data = "\n".join(
            line[5:].lstrip() for line in frame.split("\n") if line.startswith("data:")
        )
        if data:
            try:
                events.append(json.loads(data))
            except json.JSONDecodeError:
                continue
    return events
