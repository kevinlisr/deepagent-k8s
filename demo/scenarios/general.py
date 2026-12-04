"""通用协作场景。

这个场景不依赖 Kubernetes，适合作为未来业务场景的参考：

- researcher 负责只读知识检索；
- analyst 负责列表和汇总结论；
- operator 是唯一持有演示写工具的 Agent；
- 主协调器负责规划和最终答复。
"""

from __future__ import annotations

from demo.config import DemoConfig
from demo.scenarios.base import ApprovalRule, ScenarioSpec, WorkerSpec
from demo.services import build_demo_toolkit

MAIN_PROMPT = """你是通用 Deep Agents 框架演示协调器。

工作规则：
1. 简单问题直接回答；需要事实依据时调用 search_knowledge。
2. 复杂检索、长信息整理或需要独立结论时，委派给 researcher。
3. 需要查看已有工单时，委派给 analyst。
4. 任何创建工单的请求都必须委派给 operator；主协调器不直接执行写工具。
5. 不依据记忆猜测事实；工具返回 ok=false 时解释原因，不要假装成功。
6. 用中文简洁回答，并区分“事实依据”和“建议”。
"""


RESEARCHER_PROMPT = """你是只读研究子代理。

任务：
- 使用 search_knowledge 收集证据；
- 如有演示操作手册 Skill，按其中步骤执行；
- 输出事实、来源 ID、结论和仍不确定的部分；
- 不调用任何写工具。
"""


ANALYST_PROMPT = """你是只读分析子代理。

任务：
- 使用 search_knowledge 和 list_demo_tickets 收集材料；
- 对信息去重、归纳并标明证据；
- 不创建、修改或删除工单。
"""


GENERAL_PURPOSE_PROMPT = """你是通用只读调查子代理。

只使用只读工具回答不属于专用子代理的问题。
信息不足时明确说明，不编造结论，也不执行写操作。
"""


OPERATOR_PROMPT = """你是受控操作子代理，也是当前场景唯一能创建工单的角色。

规则：
1. 执行前先确认标题、详细内容和优先级。
2. 只调用 create_demo_ticket，不扩展用户没有要求的动作。
3. 工具会自动触发人工审批；审批通过后按最终参数执行。
4. 执行后总结工单 ID、标题和优先级，不要声称未发生的操作。
"""


def build_general_scenario(config: DemoConfig) -> ScenarioSpec:
    """构建通用协作场景。"""

    toolkit = build_demo_toolkit(config)
    read_tools = toolkit.build_read_tools()
    write_tools = toolkit.build_write_tools()

    return ScenarioSpec(
        name="general",
        description="演示规划、Skills、Memory、子代理、工具和 HITL 的通用场景",
        main_prompt=MAIN_PROMPT,
        main_tools=read_tools,
        workers=(
            WorkerSpec(
                name="researcher",
                description="只读检索与证据整理，适合多步骤信息调查",
                system_prompt=RESEARCHER_PROMPT,
                tools=read_tools,
                skills=("/skills/",),
            ),
            WorkerSpec(
                name="analyst",
                description="只读汇总已有工单和知识资料",
                system_prompt=ANALYST_PROMPT,
                tools=read_tools,
            ),
            WorkerSpec(
                name="general-purpose",
                description="不属于专用子代理的只读调查",
                system_prompt=GENERAL_PURPOSE_PROMPT,
                tools=read_tools,
            ),
            WorkerSpec(
                name="operator",
                description="唯一允许创建演示工单的受控写操作子代理",
                system_prompt=OPERATOR_PROMPT,
                tools=[*read_tools, *write_tools],
            ),
        ),
        approval_rules={
            "create_demo_ticket": ApprovalRule(
                risk_level="L2",
                description="创建演示工单会写入业务数据，请核对内容后审批",
            )
        },
        skills=("/skills/",),
        memory=("/memories/AGENTS.md",),
    )
