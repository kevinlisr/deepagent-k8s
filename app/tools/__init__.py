"""Agent 工具子包。

按权限拆分工具面：
- `read`：只读查询、诊断、校验和 Diff；
- `write`：所有写操作（仅 operator 子代理持有，全部 HITL）；
- `artifacts`：产物读写；
- `common`：统一返回结构、脱敏、线程池执行等辅助函数。
"""

from app.tools.artifacts import ARTIFACT_TOOLS
from app.tools.read import READ_TOOLS
from app.tools.write import WRITE_TOOLS

__all__ = ["READ_TOOLS", "WRITE_TOOLS", "ARTIFACT_TOOLS", "ALL_READ_TOOLS"]

# 只读工具集 = 查询工具 + 产物工具
ALL_READ_TOOLS = [*READ_TOOLS, *ARTIFACT_TOOLS]
