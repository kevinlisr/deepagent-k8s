"""Demo 框架的集成回归测试。

直接复用 `demo.smoke_test` 的确定性脚本，验证：
- 场景装配与子代理；
- 写工具触发 HITL；
- 审批恢复后真正写入工单；
- checkpoint 历史和审计记录存在。
"""

from __future__ import annotations

import pytest

from demo.config import DemoConfig
from demo.scenarios.base import ApprovalRule, ScenarioSpec
from demo.smoke_test import run_smoke_test


@pytest.mark.asyncio
async def test_demo_hitl_flow_memory() -> None:
    """内存持久化模式下的完整 HITL 流程。"""
    await run_smoke_test("memory")


@pytest.mark.asyncio
async def test_demo_hitl_flow_sqlite() -> None:
    """SQLite 持久化模式下的完整 HITL 流程。"""
    await run_smoke_test("sqlite")


def test_demo_model_config_is_independent(monkeypatch) -> None:
    """Demo 只认 DEMO_MODEL，不回退到主应用 LLM_MODEL。"""

    monkeypatch.delenv("DEMO_MODEL", raising=False)
    monkeypatch.setenv("LLM_MODEL", "openai:project-only-model")
    assert DemoConfig.from_env().model == "anthropic:claude-sonnet-5-5"



def test_approval_tool_is_not_allowed_on_main_agent() -> None:
    """审批级写工具必须隔离在受控子代理，不能暴露给主协调器。"""

    def create_record() -> None:
        """模拟一个需要审批的写工具。"""

    scenario = ScenarioSpec(
        name="invalid-scenario",
        description="用于校验",
        main_prompt="你是协调器",
        main_tools=(create_record,),
        approval_rules={"create_record": ApprovalRule(risk_level="L2")},
    )
    with pytest.raises(ValueError, match="main_tools"):
        scenario.validate()

