"""产物读写工具。

Agent 用这些工具保存诊断报告、巡检报告或整理后的分析结果，
避免把长文本直接留在对话上下文里。产物按用户/会话隔离，
读取时会校验归属。
"""

from __future__ import annotations

from langchain.tools import tool

from app.agent.context import get_context
from app.services import get_services
from app.tools.common import fail, ok


@tool
async def artifact_write(
    filename: str, content: str, content_type: str = "text/markdown; charset=utf-8"
) -> str:
    """把报告、诊断结论、变更快照等产物写入当前会话的产物目录。

    适合写入 Markdown 报告、整理后的分析结果或用户要求保存的文件。
    不要用它保存 Secret 明文。
    """
    context = get_context()
    try:
        artifact = get_services().artifacts.save(
            context,
            filename=filename,
            content=content,
            content_type=content_type,
        )
        return ok(
            f"已保存产物 {artifact['filename']}（{artifact['size']} 字节）",
            data=artifact,
        )
    except Exception as exc:
        return fail(exc)


@tool
async def artifact_list() -> str:
    """列出当前会话已保存的产物文件。"""
    context = get_context()
    try:
        items = get_services().artifacts.list_for_thread(
            context.thread_id, context.user_id, is_admin=context.role == "admin"
        )
        return ok(f"当前会话共有 {len(items)} 个产物", data={"items": items})
    except Exception as exc:
        return fail(exc)


@tool
async def artifact_read(artifact_id: str) -> str:
    """按 artifact_id 读取产物内容。先使用 artifact_list 获取 ID。"""
    context = get_context()
    try:
        found = get_services().artifacts.get(
            artifact_id, context.user_id, is_admin=context.role == "admin"
        )
        if found is None:
            return ok("未找到产物或无权访问", data=None)
        path, meta = found
        content = path.read_text(encoding="utf-8", errors="replace")
        # 防止一次读取把超大产物全部塞回模型上下文
        if len(content) > 200_000:
            content = content[:200_000] + "\n...[truncated]"
        return ok(
            f"已读取产物 {meta['filename']}",
            data={"artifact": meta, "content": content},
        )
    except Exception as exc:
        return fail(exc)


ARTIFACT_TOOLS = [artifact_write, artifact_list, artifact_read]
