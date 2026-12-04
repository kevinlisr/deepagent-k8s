"""API 冒烟测试。

覆盖登录、集群、会话、Memory、Skills、审计、取消运行等接口，
不依赖真实 Kubernetes 集群。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import create_cluster, create_thread


def test_health_and_login(client: TestClient) -> None:
    """健康检查无需登录；正确密码可登录，错误密码返回 401。"""
    assert client.get("/api/v1/health").json()["status"] == "ok"
    response = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200
    assert response.json()["user"]["role"] == "admin"
    bad = client.post(
        "/api/v1/auth/login", json={"username": "admin", "password": "wrong"}
    )
    assert bad.status_code == 401


def test_cluster_thread_artifact_memory_flow(client: TestClient, auth: dict) -> None:
    """集群接入 → 更新只读/白名单 → 会话 → Memory → 审计 → 删除会话。"""
    cluster = create_cluster(client, auth, name="api-cluster")
    # skip_test=True 时状态为 unverified，默认只读
    assert cluster["read_only"] is True
    assert cluster["status"] == "unverified"

    clusters = client.get("/api/v1/clusters", headers=auth)
    assert clusters.status_code == 200
    assert any(item["id"] == cluster["id"] for item in clusters.json())

    updated = client.put(
        f"/api/v1/clusters/{cluster['id']}",
        headers=auth,
        json={"read_only": False, "allowed_namespaces": ["team-a"]},
    )
    assert updated.status_code == 200
    assert updated.json()["read_only"] is False
    assert updated.json()["allowed_namespaces"] == ["team-a"]

    thread = create_thread(client, auth, cluster["id"])
    threads = client.get("/api/v1/threads", headers=auth)
    assert threads.status_code == 200
    assert threads.json()[0]["cluster_name"] == "api-cluster"

    detail = client.get(f"/api/v1/threads/{thread['id']}", headers=auth)
    assert detail.status_code == 200
    assert detail.json()["thread"]["id"] == thread["id"]
    # 新会话尚未运行，历史为空
    assert detail.json()["history"]["messages"] == []

    memory = client.put(
        f"/api/v1/clusters/{cluster['id']}/memory",
        headers=auth,
        json={"content": "默认命名空间 team-a"},
    )
    assert memory.status_code == 200
    loaded = client.get(f"/api/v1/clusters/{cluster['id']}/memory", headers=auth)
    assert loaded.json()["content"] == "默认命名空间 team-a"

    audit = client.get("/api/v1/audit", headers=auth)
    assert audit.status_code == 200

    deleted = client.delete(f"/api/v1/threads/{thread['id']}", headers=auth)
    assert deleted.status_code == 204


def test_skills_and_config(client: TestClient, auth: dict) -> None:
    """内置 Skill 可列出/查看；配置接口暴露最低支持版本 1.20。"""
    skills = client.get("/api/v1/skills", headers=auth)
    assert skills.status_code == 200
    names = {item["name"] for item in skills.json()}
    assert "crashloopbackoff" in names
    assert "service-no-endpoints" in names
    skill = client.get("/api/v1/skills/crashloopbackoff", headers=auth)
    assert skill.status_code == 200
    assert "CrashLoopBackOff" in skill.json()["content"]
    config = client.get("/api/v1/config", headers=auth)
    assert config.status_code == 200
    assert config.json()["k8s_min_supported"] == "1.20"


def test_cluster_delete_conflict(client: TestClient, auth: dict) -> None:
    """集群下仍有会话时禁止删除，返回 409。"""
    cluster = create_cluster(client, auth, name="delete-cluster")
    create_thread(client, auth, cluster["id"])
    response = client.delete(f"/api/v1/clusters/{cluster['id']}", headers=auth)
    assert response.status_code == 409


def test_cancel_run(client: TestClient, auth: dict) -> None:
    """直接插入一个 running 运行，取消接口应把状态改为 cancelled。"""
    from app.models import Run

    cluster = create_cluster(client, auth, name="cancel-cluster")
    thread = create_thread(client, auth, cluster["id"])
    with client.app.state.db.session() as session:
        session.add(
            Run(
                id="run-to-cancel",
                thread_id=thread["id"],
                user_id=1,
                cluster_id=cluster["id"],
                status="running",
            )
        )
        session.commit()
    response = client.post("/api/v1/runs/run-to-cancel/cancel", headers=auth)
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
