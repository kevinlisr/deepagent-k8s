"""业务场景注册表。

新增场景时：

1. 在独立模块中创建 ``build_xxx_scenario(config) -> ScenarioSpec``；
2. 在本模块的 ``_FACTORIES`` 中注册名称；
3. 为场景补充工具测试和 HITL 测试。
"""

from __future__ import annotations

from collections.abc import Callable

from demo.config import DemoConfig
from demo.scenarios.base import ScenarioSpec
from demo.scenarios.general import build_general_scenario

ScenarioFactory = Callable[[DemoConfig], ScenarioSpec]

_FACTORIES: dict[str, ScenarioFactory] = {
    "general": build_general_scenario,
}


def list_scenarios() -> list[str]:
    """返回已注册场景名称。"""

    return sorted(_FACTORIES)


def get_scenario(name: str, config: DemoConfig) -> ScenarioSpec:
    """根据名称构建一个独立场景对象。"""

    try:
        factory = _FACTORIES[name]
    except KeyError as exc:
        available = "、".join(list_scenarios()) or "无"
        raise ValueError(f"未知场景 {name!r}；可用场景：{available}") from exc
    scenario = factory(config)
    scenario.validate()
    return scenario


__all__ = ["ScenarioFactory", "get_scenario", "list_scenarios"]
