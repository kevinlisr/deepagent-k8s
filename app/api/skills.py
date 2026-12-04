"""Skill 管理接口（文件系统存储）。

每个 Skill 是 `skills/<name>/SKILL.md`，包含 YAML frontmatter
（name、description）和 Markdown 正文。Agent 通过 SkillsMiddleware
按需加载，不在每轮 prompt 中携带完整内容。
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.api.deps import get_current_user, require_admin
from app.models import User
from app.schemas import SkillCreate, SkillOut, SkillUpdate

router = APIRouter(prefix="/skills", tags=["skills"])

# Skill 名称必须全小写、用连字符分隔，且至少 3 个字符；与目录名严格一致
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")


def _skills_dir(request: Request) -> Path:
    """获取 Skills 根目录，不存在时自动创建。"""
    path = request.app.state.settings.skills_dir
    path.mkdir(parents=True, exist_ok=True)
    return path


def _skill_path(request: Request, name: str) -> Path:
    """把 Skill 名称解析为 SKILL.md 路径，并防止路径穿越。"""
    if not _NAME_RE.match(name) or "--" in name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法 Skill 名称")
    root = _skills_dir(request).resolve()
    path = (root / name / "SKILL.md").resolve()
    if root not in path.parents:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="非法 Skill 路径")
    return path


def _parse_skill(path: Path) -> SkillOut | None:
    """读取 SKILL.md 并解析 frontmatter；文件不存在返回 None。"""
    if not path.exists():
        return None
    content = path.read_text(encoding="utf-8", errors="replace")
    name = path.parent.name
    description = ""
    if content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) >= 3:
            try:
                meta = yaml.safe_load(parts[1]) or {}
                name = str(meta.get("name") or name)
                description = str(meta.get("description") or "")
            except yaml.YAMLError:
                # frontmatter 损坏时仍然返回正文，便于管理员修复
                pass
    return SkillOut(name=name, description=description, content=content)


def _strip_frontmatter(content: str | None) -> str:
    """去掉已有的 YAML frontmatter，只保留正文。"""
    if content and content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) >= 3:
            return parts[2].lstrip("\n")
    return content or ""


def _render(name: str, description: str, body: str | None) -> str:
    """生成规范的 SKILL.md：用 yaml.safe_dump 保证描述中的冒号等字符正确转义。"""
    description = description.replace("\n", " ").strip()
    body_text = _strip_frontmatter(body).strip()
    frontmatter = yaml.safe_dump(
        {"name": name, "description": description},
        allow_unicode=True,
        sort_keys=False,
    ).strip()
    return f"---\n{frontmatter}\n---\n\n{body_text}\n"


@router.get("", response_model=list[SkillOut])
def list_skills(request: Request, _user: User = Depends(get_current_user)):
    """列出所有 Skill 的元数据（不返回正文，减少响应体积）。"""
    root = _skills_dir(request)
    items: list[SkillOut] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        skill = _parse_skill(child / "SKILL.md")
        if skill:
            items.append(
                SkillOut(name=skill.name, description=skill.description, content=None)
            )
    return items


@router.get("/{name}", response_model=SkillOut)
def get_skill(name: str, request: Request, _user: User = Depends(get_current_user)):
    """获取单个 Skill 的完整内容。"""
    skill = _parse_skill(_skill_path(request, name))
    if skill is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill 不存在")
    return skill


@router.post("", response_model=SkillOut, status_code=status.HTTP_201_CREATED)
def create_skill(
    payload: SkillCreate,
    request: Request,
    _admin: User = Depends(require_admin),
):
    """管理员创建 Skill。"""
    if "--" in payload.name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Skill 名称不能包含连续连字符"
        )
    path = _skill_path(request, payload.name)
    if path.exists():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Skill 已存在")
    path.parent.mkdir(parents=True, exist_ok=False)
    path.write_text(
        _render(payload.name, payload.description, payload.content), encoding="utf-8"
    )
    return _parse_skill(path)


@router.put("/{name}", response_model=SkillOut)
def update_skill(
    name: str,
    payload: SkillUpdate,
    request: Request,
    _admin: User = Depends(require_admin),
):
    """管理员更新 Skill 描述或正文；名称不可修改。"""
    path = _skill_path(request, name)
    existing = _parse_skill(path)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill 不存在")
    description = (
        payload.description if payload.description is not None else existing.description
    )
    body = payload.content if payload.content is not None else existing.content
    path.write_text(_render(name, description, body), encoding="utf-8")
    return _parse_skill(path)


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
def delete_skill(
    name: str,
    request: Request,
    _admin: User = Depends(require_admin),
):
    """管理员删除整个 Skill 目录。"""
    path = _skill_path(request, name)
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill 不存在")
    shutil.rmtree(path.parent, ignore_errors=True)
