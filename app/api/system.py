"""健康检查与运行时配置接口。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app import __version__
from app.api.deps import get_current_user
from app.models import User

router = APIRouter(tags=["system"])


@router.get("/health")
def health():
    """无需登录的健康检查，供容器探针/负载均衡使用。"""
    return {"status": "ok", "version": __version__}


@router.get("/config")
def config(request: Request, _user: User = Depends(get_current_user)):
    """返回前端需要的非敏感运行时配置。

    不包含 SECRET_KEY、API Key、kubeconfig 等敏感信息。
    """
    settings = request.app.state.settings
    return {
        "app_name": settings.app_name,
        "environment": settings.environment,
        "version": __version__,
        "model": settings.llm_model,
        "read_only_default": settings.read_only_default,
        "max_replicas": settings.max_replicas,
        "max_batch_resources": settings.max_batch_resources,
        "max_log_lines": settings.max_log_lines,
        "approval_timeout_seconds": settings.approval_timeout_seconds,
        "k8s_min_supported": "1.20",
        "protected_namespaces": settings.protected_namespaces,
    }
