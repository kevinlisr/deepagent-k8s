"""Agent 端到端流程测试。

使用确定性 Fake 模型验证：
- SSE 流式回答；
- Memory 注入 system prompt；
- 写操作触发 HITL，拒绝后运行正常结束；
- 只读集群的写操作不弹审批，直接由策略拒绝并记录审计。
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app.agent.runtime import AgentRuntime
from tests.conftest import (
    CaptureModel,
    FakeToolModel,
    create_cluster,
    create_thread,
    parse_sse,
)


def _replace_runtime(client: TestClient, responses: list[AIMessage]) -> None:
    """用 Fake 模型替换应用启动时构建的 AgentRuntime。

    复用真实的 checkpointer、Store、策略和审计，只替换模型，
    这样测试仍然走完整的工具/HITL/持久化链路。
    """
    app = client.app
    app.state.runtime = AgentRuntime(
        settings=app.state.settings,
        policy=app.state.policy,
        audit=app.state.audit,
        checkpointer=app.state.checkpointer,
        store=app.state.store,
        model=FakeToolModel(responses=responses),
    )


def test_streaming_answer(client: TestClient, auth: dict) -> None:
    """无工具调用的普通问答应返回 assistant_message 和 completed。"""
    cluster = create_cluster(client, auth, name="stream-cluster")
    thread = create_thread(client, auth, cluster["id"])
    _replace_runtime(client, [AIMessage(content="集群状态正常，节点全部 Ready。")])
    with client.stream(
        "POST",
        f"/api/v1/threads/{thread['id']}/messages",
        headers=auth,
        json={"content": "检查集群"},
    ) as response:
        assert response.status_code == 200
        events = parse_sse("".join(response.iter_text()))
    types = [event["type"] for event in events]
    assert "assistant_message" in types
    assert any(event.get("status") == "completed" for event in events)
    detail = client.get(f"/api/v1/threads/{thread['id']}", headers=auth).json()
    assert len(detail["history"]["messages"]) == 2
    assert detail["history"]["messages"][1]["content"] == "集群状态正常，节点全部 Ready。"


def test_memory_is_injected_into_system_prompt(client: TestClient, auth: dict) -> None:
    """写入的 Memory 和 Skills 元数据应出现在模型 system prompt 中。"""
    cluster = create_cluster(client, auth, name="memory-flow-cluster")
    thread = create_thread(client, auth, cluster["id"])
    response = client.put(
        f"/api/v1/clusters/{cluster['id']}/memory",
        headers=auth,
        json={"content": "MEMORY-MARKER：默认命名空间 team-a"},
    )
    assert response.status_code == 200

    # CaptureModel 会把收到的消息保存到 seen
    app = client.app
    model = CaptureModel()
    app.state.runtime = AgentRuntime(
        settings=app.state.settings,
        policy=app.state.policy,
        audit=app.state.audit,
        checkpointer=app.state.checkpointer,
        store=app.state.store,
        model=model,
    )
    with client.stream(
        "POST",
        f"/api/v1/threads/{thread['id']}/messages",
        headers=auth,
        json={"content": "你好"},
    ) as response:
        response.read()
    system_text = "\n".join(
        str(message.content)
        for message in model.seen
        if type(message).__name__ == "SystemMessage"
    )
    assert "MEMORY-MARKER" in system_text
    assert "crashloopbackoff" in system_text.lower() or "CrashLoopBackOff" in system_text


def test_hitl_reject_flow(client: TestClient, auth: dict) -> None:
    """operator 的写工具应触发 interrupt；拒绝后审批记录为 rejected，运行完成。"""
    cluster = create_cluster(client, auth, name="approval-cluster", read_only=False)
    thread = create_thread(client, auth, cluster["id"])
    _replace_runtime(
        client,
        [
            # 主 Agent 委派给 operator
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "args": {
                            "description": "给 default 的 Deployment demo 加标签 env=prod",
                            "subagent_type": "operator",
                        },
                        "id": "task-1",
                    }
                ],
            ),
            # operator 发起写工具调用，HITL 在此暂停
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "k8s_label_annotate",
                        "args": {
                            "kind": "Deployment",
                            "name": "demo",
                            "namespace": "default",
                            "labels": {"env": "prod"},
                        },
                        "id": "write-1",
                    }
                ],
            ),
            AIMessage(content="变更已取消。"),
            AIMessage(content="操作已取消。"),
        ],
    )
    with client.stream(
        "POST",
        f"/api/v1/threads/{thread['id']}/messages",
        headers=auth,
        json={"content": "给 demo 加标签"},
    ) as response:
        events = parse_sse("".join(response.iter_text()))

    interrupts = [event for event in events if event["type"] == "interrupt"]
    assert interrupts, events
    interrupt = interrupts[0]
    assert interrupt["action_requests"][0]["name"] == "k8s_label_annotate"
    assert interrupt["risk_levels"] == ["L1"]
    approvals = client.get(
        f"/api/v1/threads/{thread['id']}/approvals", headers=auth
    ).json()
    assert approvals[0]["status"] == "pending"

    # 拒绝审批，运行应恢复并正常结束
    with client.stream(
        "POST",
        f"/api/v1/runs/{interrupt['run_id']}/approval",
        headers=auth,
        json={"decisions": [{"type": "reject", "message": "测试拒绝"}]},
    ) as response:
        resumed = parse_sse("".join(response.iter_text()))
    assert any(event.get("status") == "completed" for event in resumed)
    approvals = client.get(
        f"/api/v1/threads/{thread['id']}/approvals", headers=auth
    ).json()
    assert approvals[0]["status"] == "rejected"
    run = client.get(f"/api/v1/runs/{interrupt['run_id']}", headers=auth).json()
    assert run["status"] == "completed"


def test_read_only_cluster_rejects_write(client: TestClient, auth: dict) -> None:
    """只读集群不应弹审批；策略层直接拒绝并写审计。"""
    cluster = create_cluster(client, auth, name="readonly-cluster", read_only=True)
    thread = create_thread(client, auth, cluster["id"])
    _replace_runtime(
        client,
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "args": {
                            "description": "删除 default 的 Deployment demo",
                            "subagent_type": "operator",
                        },
                        "id": "task-2",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "k8s_delete_resource",
                        "args": {
                            "kind": "Deployment",
                            "name": "demo",
                            "namespace": "default",
                        },
                        "id": "write-2",
                    }
                ],
            ),
            AIMessage(content="只读模式，无法执行。"),
            AIMessage(content="该集群为只读模式。"),
        ],
    )
    with client.stream(
        "POST",
        f"/api/v1/threads/{thread['id']}/messages",
        headers=auth,
        json={"content": "删除 demo"},
    ) as response:
        events = parse_sse("".join(response.iter_text()))

    # 策略拒绝发生在 HITL 之前，因此不应出现 interrupt
    assert not any(event["type"] == "interrupt" for event in events)
    denied = client.get("/api/v1/audit?event_type=policy_denied", headers=auth).json()
    assert denied, events
    assert denied[0]["payload"]["code"] == "READ_ONLY"
    assert denied[0]["tool_name"] == "k8s_delete_resource"

