"""集群接入、配置更新与连接测试接口。

kubeconfig 只在创建/更新时传入，后端解析后使用 AES-256-GCM 加密存储；
所有响应模型都不包含 kubeconfig 或任何凭据字段。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_session, require_admin
from app.k8s.connection import ClusterConnectionError, check_connection
from app.models import Cluster, Thread, User
from app.schemas import (
    ClusterCreate,
    ClusterOut,
    ClusterUpdate,
    ConnectionTestResult,
)
from app.security import KubeconfigCipher

router = APIRouter(prefix="/clusters", tags=["clusters"])


def _parse_kubeconfig(raw: str) -> dict:
    """解析并做最小合法性校验，返回 kubeconfig 字典。"""
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"kubeconfig 解析失败: {exc}"
        ) from exc
    if not isinstance(data, dict) or not data.get("clusters"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="kubeconfig 内容不合法")
    return data


def _selected_context(kubeconfig: dict, context: str | None) -> str | None:
    """确定要使用的 context：优先显式传入，否则使用 current-context。"""
    if context:
        return context
    return kubeconfig.get("current-context")


def _api_server(kubeconfig: dict, context: str | None) -> str | None:
    """从 kubeconfig 中提取当前 context 对应的 API Server 地址（仅用于展示）。"""
    selected = _selected_context(kubeconfig, context)
    context_entry = next(
        (item for item in kubeconfig.get("contexts", []) if item.get("name") == selected), None
    )
    if not context_entry:
        return None
    cluster_name = (context_entry.get("context") or {}).get("cluster")
    cluster_entry = next(
        (item for item in kubeconfig.get("clusters", []) if item.get("name") == cluster_name),
        None,
    )
    if not cluster_entry:
        return None
    return (cluster_entry.get("cluster") or {}).get("server")


def _out(cluster: Cluster) -> ClusterOut:
    """ORM → 响应模型，避免把加密后的 kubeconfig 带出去。"""
    return ClusterOut.model_validate(cluster)


@router.get("", response_model=list[ClusterOut])
def list_clusters(
    _user: User = Depends(get_current_user), session: Session = Depends(get_session)
):
    """列出所有已接入集群（所有登录用户可见，写操作仍受角色和只读开关约束）。"""
    clusters = session.scalars(select(Cluster).order_by(Cluster.name)).all()
    return [_out(cluster) for cluster in clusters]


@router.get("/{cluster_id}", response_model=ClusterOut)
def get_cluster(
    cluster_id: int,
    _user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """获取单个集群详情。"""
    cluster = session.get(Cluster, cluster_id)
    if cluster is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="集群不存在")
    return _out(cluster)


@router.post("", response_model=ClusterOut, status_code=status.HTTP_201_CREATED)
def create_cluster(
    payload: ClusterCreate,
    request: Request,
    admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """接入新集群（仅管理员）。

    流程：
    1. 解析 kubeconfig 并确定 context；
    2. 除非 skip_test，否则立即做连接/版本测试；
    3. 低于 1.20 默认拒绝，force=true 可强制保存；
    4. 加密 kubeconfig 后入库。
    """
    existing = session.scalar(select(Cluster).where(Cluster.name == payload.name))
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="集群名称已存在")
    kubeconfig = _parse_kubeconfig(payload.kubeconfig)
    context_name = _selected_context(kubeconfig, payload.context)
    settings = request.app.state.settings

    version = None
    support_level = "unknown"
    status_value = "unverified"
    api_server = _api_server(kubeconfig, context_name)
    if not payload.skip_test:
        try:
            result = check_connection(
                kubeconfig=kubeconfig,
                context_name=context_name,
                name=payload.name,
                environment=payload.environment,
            )
        except ClusterConnectionError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"message": str(exc), "code": exc.code},
            ) from exc
        version = result.get("version")
        support_level = result.get("support_level") or "unknown"
        api_server = result.get("api_server") or api_server
        status_value = "ready" if support_level != "unsupported" else "unsupported"
        # 低于 1.20 默认阻断；force 仅用于临时兼容场景
        if support_level == "unsupported" and not payload.force:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Kubernetes 版本低于 1.20；如确需接入请设置 force=true",
            )

    cipher: KubeconfigCipher = request.app.state.cipher
    cluster = Cluster(
        name=payload.name,
        environment=payload.environment,
        api_server=api_server,
        context_name=context_name,
        # 只保存密文；API 永远不会回显该字段
        kubeconfig_encrypted=cipher.encrypt(json.dumps(kubeconfig)),
        version=version,
        support_level=support_level,
        status=status_value,
        read_only=settings.read_only_default if payload.read_only is None else payload.read_only,
        allowed_namespaces=[n.strip() for n in payload.allowed_namespaces if n.strip()],
        protected_namespaces=payload.protected_namespaces
        if payload.protected_namespaces is not None
        else list(settings.protected_namespaces),
        created_by=admin.id,
        last_checked_at=datetime.now(timezone.utc) if not payload.skip_test else None,
    )
    session.add(cluster)
    session.commit()
    session.refresh(cluster)
    return _out(cluster)


@router.put("/{cluster_id}", response_model=ClusterOut)
def update_cluster(
    cluster_id: int,
    payload: ClusterUpdate,
    request: Request,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """更新集群配置（仅管理员）。

    支持部分更新：只处理请求中显式提供的字段。
    如果更新了 kubeconfig，除非 skip_test，否则会重新测试连接并校验版本。
    """
    cluster = session.get(Cluster, cluster_id)
    if cluster is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="集群不存在")
    # 名称冲突检查
    if payload.name and payload.name != cluster.name:
        if session.scalar(select(Cluster).where(Cluster.name == payload.name)):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="集群名称已存在")
        cluster.name = payload.name
    if payload.environment is not None:
        cluster.environment = payload.environment
    if payload.read_only is not None:
        cluster.read_only = payload.read_only
    if payload.allowed_namespaces is not None:
        cluster.allowed_namespaces = [n.strip() for n in payload.allowed_namespaces if n.strip()]
    if payload.protected_namespaces is not None:
        cluster.protected_namespaces = payload.protected_namespaces

    if payload.kubeconfig is not None:
        # 更新凭据时重新解析、测试并加密
        kubeconfig = _parse_kubeconfig(payload.kubeconfig)
        context_name = _selected_context(kubeconfig, payload.context)
        if not payload.skip_test:
            try:
                result = check_connection(
                    kubeconfig=kubeconfig,
                    context_name=context_name,
                    name=cluster.name,
                    environment=cluster.environment,
                )
            except ClusterConnectionError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"message": str(exc), "code": exc.code},
                ) from exc
            cluster.version = result.get("version")
            cluster.support_level = result.get("support_level") or "unknown"
            cluster.status = "ready" if cluster.support_level != "unsupported" else "unsupported"
            cluster.api_server = result.get("api_server")
            cluster.last_checked_at = datetime.now(timezone.utc)
            if cluster.support_level == "unsupported" and not payload.force:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Kubernetes 版本低于 1.20；如确需接入请设置 force=true",
                )
        cipher: KubeconfigCipher = request.app.state.cipher
        cluster.kubeconfig_encrypted = cipher.encrypt(json.dumps(kubeconfig))
        cluster.context_name = context_name
        if cluster.api_server is None:
            cluster.api_server = _api_server(kubeconfig, context_name)
        if payload.skip_test:
            cluster.status = "unverified"
            cluster.last_checked_at = None
    elif payload.context is not None:
        cluster.context_name = payload.context

    cluster.updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(cluster)
    # 配置变化后必须清除旧客户端缓存，下一次工具调用会重新建立连接
    request.app.state.manager.invalidate(cluster_id)
    return _out(cluster)


@router.post("/{cluster_id}/test", response_model=ConnectionTestResult)
def test_cluster(
    cluster_id: int,
    request: Request,
    _user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """测试已保存集群的连接、版本、节点与 metrics 可用性。"""
    cluster = session.get(Cluster, cluster_id)
    if cluster is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="集群不存在")
    cipher: KubeconfigCipher = request.app.state.cipher
    # 仅在服务端解密，用于建立临时连接
    kubeconfig = json.loads(cipher.decrypt(cluster.kubeconfig_encrypted))
    try:
        result = check_connection(
            kubeconfig=kubeconfig,
            context_name=cluster.context_name,
            cluster_id=cluster.id,
            name=cluster.name,
            environment=cluster.environment,
        )
    except ClusterConnectionError as exc:
        cluster.status = "error"
        cluster.last_checked_at = datetime.now(timezone.utc)
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": str(exc), "code": exc.code},
        ) from exc
    cluster.version = result.get("version")
    cluster.support_level = result.get("support_level") or "unknown"
    cluster.status = "ready"
    cluster.api_server = result.get("api_server") or cluster.api_server
    cluster.last_checked_at = datetime.now(timezone.utc)
    session.commit()
    request.app.state.manager.invalidate(cluster_id)
    return ConnectionTestResult(**result)


@router.delete("/{cluster_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_cluster(
    cluster_id: int,
    request: Request,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
):
    """删除集群（仅管理员）。

    如果集群下还有会话，返回 409，避免误删会话/审计关联数据。
    """
    cluster = session.get(Cluster, cluster_id)
    if cluster is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="集群不存在")
    thread = session.scalar(select(Thread).where(Thread.cluster_id == cluster_id))
    if thread:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该集群下仍存在会话，请先清理会话后再删除",
        )
    session.delete(cluster)
    session.commit()
    request.app.state.manager.invalidate(cluster_id)
