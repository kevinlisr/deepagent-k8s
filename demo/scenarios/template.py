"""新业务场景模板。

复制本文件并改名为业务模块，例如 ``contract_review.py``，然后：

1. 替换 Prompt、工具和 WorkerSpec；
2. 将真正修改数据的工具加入 ``approval_rules``；
3. 在 ``demo/scenarios/__init__.py`` 中注册工厂；
4. 为只读、拒绝、批准、修改参数和异常路径补测试。

本文件故意不注册到 CLI，避免模板被误当正式业务场景使用。
"""

from __future__ import annotations

from demo.config import DemoConfig
from demo.scenarios.base import ScenarioSpec, WorkerSpec


def build_template_scenario(config: DemoConfig) -> ScenarioSpec:
    """返回一个可复制的最小业务场景骨架。"""

    del config  # 业务工具如果需要数据目录，可在这里创建 toolkit。
    return ScenarioSpec(
        name="template",
        description="复制后替换成真实业务",
        main_prompt="""你是业务协调 Agent。
先判断任务是否需要专业人员；能直接回答时直接回答，复杂任务再委派子代理。
修改业务数据时必须委派给 operator，并等待人工审批。""",
        main_tools=(),  # 建议主 Agent 只持有只读工具。
        workers=(
            WorkerSpec(
                name="specialist",
                description="处理业务领域的只读调查",
                system_prompt="你是业务只读专家。仅输出事实、证据和建议。",
                tools=(),
            ),
            WorkerSpec(
                name="operator",
                description="唯一允许修改业务数据的受控子代理",
                system_prompt="只执行用户明确要求、且已通过审批的变更。",
                tools=(),
            ),
        ),
        approval_rules={
            # 示例：
            # "update_business_record": ApprovalRule(risk_level="L2"),
        },
    )
