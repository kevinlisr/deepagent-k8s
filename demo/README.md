# Deep Agents 可复用框架 Demo

本目录是一个与具体业务解耦的 Deep Agents 框架骨架。它把长任务 Agent
常见的基础设施集中在框架层，业务模块只需要声明 Prompt、工具、子代理、
Skills、Memory 和审批规则。

该目录可以作为一个独立 Demo 运行，也可以作为后续业务场景的复制模板。

Demo 代码不导入主应用；模型配置只读 `demo/.env`，数据、Skills 和审计也都
在 Demo 目录内。运行命令示例复用仓库根目录的 `.venv` 只是为了方便安装依赖，
配置层面与主应用完全独立；复制 `demo/` 后也可以单独创建虚拟环境。

当前交付形态是“后端核心 + 命令行交互”：

- 不新增 Demo 前端页面；
- 现有项目的 FastAPI API 保持不变；
- `AgentRuntime` 不依赖 CLI，后续可以增加一个轻量 API 适配层，把同一套
  `stream/resume/history` 能力暴露给 Web 前端；
- 当前通过命令行即可完成多轮对话、审批和恢复。

## 1. 已包含的 Deep Agents 核心能力

| 能力 | Demo 中的实现位置 | 说明 |
| --- | --- | --- |
| 主协调 Agent | `demo/scenarios/general.py` | 负责规划、委派和最终答复 |
| 同步子代理 | `WorkerSpec`、`demo/builder.py` | researcher、analyst、operator |
| 子代理工具隔离 | `ScenarioSpec.main_tools`、`WorkerSpec.tools` | 主 Agent 无写工具，operator 唯一可写 |
| 任务规划 | `TodoListMiddleware` | 复杂任务自动维护 todo |
| Tools | `demo/services.py` | 知识检索、工单查询、工单创建 |
| Skills | `demo/skills/demo-guide/SKILL.md` | 按需加载程序性知识 |
| Memory | `StoreBackend`、`/memories/AGENTS.md` | 按租户和用户隔离长期记忆 |
| 线程文件系统 | `StateBackend` | 会话内草稿和工具上下文卸载 |
| 宿主机虚拟文件 | `FilesystemBackend` | Skills 只读映射，避免直接暴露项目目录 |
| 上下文压缩 | Deep Agents 默认 SummarizationMiddleware | 接近上下文上限时自动摘要 |
| 工具调用修复 | Deep Agents 默认 PatchToolCallsMiddleware | 修复悬空或无效工具调用 |
| 运行时上下文 | `demo/context.py` | 用户、租户、角色、只读、运行标识 |
| 确定性策略 | `demo/middleware.py` | 模型无法绕过工具前策略检查 |
| 工具预算 | `PolicyGuardMiddleware` | 单次运行最大工具调用数 |
| 审计 | `MemoryAuditSink`、`JsonlAuditSink` | 工具开始、失败、拒绝均记录 |
| HITL | `ApprovalRule`、`interrupt_on` | 支持批准、修改参数和拒绝 |
| Checkpoint | `demo/persistence.py` | 支持 memory、SQLite、PostgreSQL |
| Store | `demo/persistence.py` | 跨 thread 的长期 Memory |
| 流式事件 | `demo/events.py`、`demo/runtime.py` | 统一为可 JSON 序列化事件 |
| 中断恢复 | `AgentRuntime.resume()` | 从 checkpoint 继续执行 |
| 会话历史 | `AgentRuntime.history()` | 读取消息、todo 和中断 |
| 结构化输出扩展位 | `ScenarioSpec.response_format` | 业务可传 Pydantic 模型或 ProviderStrategy |
| 场景模板 | `demo/scenarios/template.py` | 复制后开发新的业务场景 |

## 2. 目录结构

```text
demo/
  .env.example              # Demo 独立模型/运行配置模板（复制为 demo/.env）
  __init__.py               # 对外公共 API
  __main__.py               # CLI 入口，支持交互式审批
  builder.py                # 场景 → Deep Agent 的统一装配器
  config.py                 # 模型、持久化、目录和预算配置
  context.py                # ContextVar 运行上下文
  events.py                 # LangGraph update → 稳定事件
  middleware.py             # 策略、预算、审计
  persistence.py            # checkpoint + Store 生命周期
  runtime.py                # stream / resume / history
  services.py               # 演示业务工具工厂
  smoke_test.py             # 确定性 HITL 集成自测
  scenarios/
    __init__.py             # 场景注册表
    base.py                 # ScenarioSpec / WorkerSpec / ApprovalRule
    general.py              # 通用协作场景
    template.py             # 新业务场景模板
  skills/
    demo-guide/SKILL.md     # 演示 Skill
```

## 3. 快速运行

### 3.1 查看场景

```powershell
.venv\Scripts\python.exe -m demo --list-scenarios
```

### 3.2 配置模型（Demo 独立配置）

Demo 是独立项目，只读取 **`demo/.env`** 或进程环境变量：

- 不读取仓库根目录的 `.env`；
- 不回退到主应用的 `LLM_MODEL`；
- Demo 的模型变量统一使用 `DEMO_MODEL`。

首次运行先复制配置模板：

```powershell
Copy-Item demo\.env.example demo\.env
```

然后编辑 `demo\.env`。Anthropic 示例：

```dotenv
DEMO_MODEL=anthropic:claude-sonnet-5-5
ANTHROPIC_API_KEY=你的 API Key
```

OpenAI 示例：

```dotenv
DEMO_MODEL=openai:gpt-5.4
OPENAI_API_KEY=你的 API Key
OPENAI_API_BASE=https://api.openai.com/v1
```

DeepSeek 示例（OpenAI 兼容协议，需选择支持 tool calling 的模型）：

```dotenv
DEMO_MODEL=openai:deepseek-chat
DEEPSEEK_API_KEY=你的 DeepSeek API Key
DEEPSEEK_BASE_URL=https://api.deepseek.com/v1
```

也可以直接用 PowerShell 环境变量（优先级高于 `demo/.env`）：

```powershell
$env:DEMO_MODEL="openai:deepseek-chat"
$env:DEEPSEEK_API_KEY="你的 DeepSeek API Key"
$env:DEEPSEEK_BASE_URL="https://api.deepseek.com/v1"
```

如需使用其他环境文件，可在启动前设置 `DEMO_ENV_FILE`：

```powershell
$env:DEMO_ENV_FILE="D:\configs\demo.env"
```

Deep Agents 依赖工具调用能力，请确认所选 DeepSeek 模型支持 function calling；
通常使用 `deepseek-chat`。

### 3.3 进入命令行多轮对话

不传 `--message` 时，程序进入交互式对话模式：

```powershell
.venv\Scripts\python.exe -m demo --scenario general
```

命令行命令：

- `/help`：查看帮助
- `/history`：查看当前会话历史摘要
- `/new`：新建 thread
- `/exit`：退出

普通文本会作为用户消息发送给 Agent。同一个 thread 会复用 checkpoint，
因此可以连续追问；每轮消息会创建新的 `run_id`。

如果希望在脚本中保留结构化事件，可以增加 `--json-events`：

```powershell
.venv\Scripts\python.exe -m demo --json-events
```

### 3.4 单次消息模式

```powershell
.venv\Scripts\python.exe -m demo `
  --scenario general `
  --message "请检索安全变更流程，然后创建一个 medium 优先级演示工单" `
  --thread-id demo-thread-1
```

默认启动交互式审批：

- `a`：批准
- `e`：修改完整参数 JSON 后执行
- `r`：拒绝
- `q`：退出等待

自动审批仅适合本地演示：

```powershell
.venv\Scripts\python.exe -m demo --approval approve --message "创建一个演示工单"
```

### 3.5 使用 SQLite 持久化

```powershell
.venv\Scripts\python.exe -m demo `
  --persistence sqlite `
  --thread-id demo-thread-1 `
  --message "检索变更流程"
```

SQLite checkpoint、Store、审计和工单数据默认写入 `demo/.data`。

### 3.6 使用 PostgreSQL 持久化

```powershell
$env:DEMO_PERSISTENCE="postgres"
$env:CHECKPOINT_URL="postgresql://user:password@localhost:5432/demo"
$env:STORE_URL="postgresql://user:password@localhost:5432/demo"
.venv\Scripts\python.exe -m demo --message "检查已有演示工单"
```

## 4. 代码内使用

以下是最小使用模式：

```python
import uuid

from demo.builder import build_agent
from demo.config import DemoConfig
from demo.context import AgentContext
from demo.persistence import open_persistence
from demo.runtime import AgentRuntime
from demo.scenarios import get_scenario


async def run_agent(message: str):
    config = DemoConfig(
        model="openai:gpt-5.4",
        persistence="sqlite",
    )
    config.ensure_dirs()
    scenario = get_scenario("general", config)
    context = AgentContext(
        thread_id=uuid.uuid4().hex,
        run_id=uuid.uuid4().hex,
        user_id="user-1",
        tenant_id="tenant-a",
        role="operator",
        read_only=False,
    )

    async with open_persistence(config) as persistence:
        built = build_agent(
            scenario,
            config,
            checkpointer=persistence.checkpointer,
            store=persistence.store,
        )
        runtime = AgentRuntime(built, scenario)

        async for event in runtime.stream(
            thread_id=context.thread_id,
            message=message,
            context=context,
        ):
            print(event)

            if event["type"] == "interrupt":
                # 实际服务中应把 action_requests 展示给审批人，
                # 收到审批结果后调用 runtime.resume。
                decisions = [{"type": "reject", "message": "示例中先拒绝"}]
                async for resumed in runtime.resume(
                    thread_id=context.thread_id,
                    decisions=decisions,
                    context=context,
                ):
                    print(resumed)
                break
```

注意：

- 每个新会话必须使用新的 `thread_id`；
- 同一个 `thread_id` 的审批恢复必须继续使用原 checkpoint；
- 不要把 API Key、数据库密码或内部凭据放进 Prompt；
- 生产环境不要使用进程内临时任务表管理运行和取消。

## 5. 如何新增业务场景

推荐复制 `demo/scenarios/template.py`，按以下步骤开发。

### 5.1 定义业务工具

建议把工具放在独立业务模块中，并采用工具工厂，避免全局服务单例：

```python
from langchain_core.tools import tool


def build_crm_tools(client):
    @tool
    async def search_customer(keyword: str) -> str:
        """只读搜索客户，返回 ID、名称和状态。"""

        # 在这里调用真实 CRM API。
        return client.search(keyword)

    @tool
    async def update_customer_note(customer_id: str, note: str) -> str:
        """修改客户备注。该工具必须加入审批规则。"""

        return client.update_note(customer_id, note)

    return [search_customer], [update_customer_note]
```

### 5.2 声明场景

```python
from demo.scenarios.base import ApprovalRule, ScenarioSpec, WorkerSpec


def build_crm_scenario(config):
    read_tools, write_tools = build_crm_tools(create_client(config))
    return ScenarioSpec(
        name="crm",
        description="客户支持场景",
        main_prompt="你是客户支持协调器；写操作必须交给 operator。",
        main_tools=read_tools,
        workers=(
            WorkerSpec(
                name="researcher",
                description="只读客户资料调查",
                system_prompt="只读取事实并给出证据。",
                tools=read_tools,
            ),
            WorkerSpec(
                name="operator",
                description="唯一允许修改客户数据的子代理",
                system_prompt="只执行用户明确要求且已审批的修改。",
                tools=[*read_tools, *write_tools],
            ),
        ),
        approval_rules={
            "update_customer_note": ApprovalRule(
                risk_level="L2",
                description="修改客户备注需要审批",
            )
        },
    )
```

### 5.3 注册场景

在 `demo/scenarios/__init__.py` 中注册：

```python
from demo.scenarios.crm import build_crm_scenario

_FACTORIES = {
    "general": build_general_scenario,
    "crm": build_crm_scenario,
}
```

## 6. 不同状态的放置建议

| 数据 | 推荐位置 | 生命周期 |
| --- | --- | --- |
| 用户消息、todo、graph 节点 | LangGraph checkpoint | 单 thread，可恢复 |
| 临时草稿、工具中间结果 | StateBackend | 单 thread |
| 长期偏好、稳定业务记忆 | StoreBackend | 跨 thread；本 Demo 按租户+用户隔离 |
| 程序性知识、SOP | Skills | 版本化文件；默认只读 |
| 运行身份与权限 | AgentContext | 单次运行 |
| 工具审计 | AuditSink | 跨运行；生产建议独立审计库 |
| 业务数据 | 业务数据库/API | 不由框架管理 |

不要把以下概念混为一谈：

- `checkpointer` 不等于长期 Memory；
- `memory=` 只是声明要注入哪些 Memory 文件；
- Store 中的内容不会自动成为用户可见的聊天历史；
- `thread_id` 隔离 checkpoint，不等于业务租户权限。

## 7. HITL 执行流程

1. 模型生成工具调用；
2. HITL 的 `when` 谓词先调用确定性策略；
3. 策略拒绝时不弹审批，工具由 PolicyGuard 返回结构化错误；
4. 策略允许时生成 interrupt，并持久化 checkpoint；
5. 审批人提交 `approve/edit/reject`；
6. Runtime 通过 `Command(resume=...)` 恢复；
7. 工具执行前再次经过 PolicyGuard；
8. AuditSink 记录策略拒绝、执行结果、耗时和异常。

审批参数被修改后仍会再次执行策略检查，不能通过审批接口绕过角色、
只读状态或工具白名单。

框架会在 `ScenarioSpec.validate()` 中拒绝把审批工具放进 `main_tools`，
避免主协调器或默认子代理绕过受控操作子代理。

## 8. 自测

自测使用确定性 Fake Model，不需要任何模型 API Key：

```powershell
.venv\Scripts\python.exe -m demo.smoke_test
```

验证链路：

```text
主 Agent 委派 operator
  → operator 请求 create_demo_ticket
  → HITL 中断
  → 批准
  → 恢复执行
  → 写入本地工单
  → checkpoint 历史可读取
  → 审计事件存在
```

静态检查：

```powershell
.venv\Scripts\ruff.exe check demo
```

## 9. 生产化边界

这个 Demo 重点展示框架结构和扩展方式，不代替生产基础设施。上线前至少还需要：

1. 将 Agent 运行改为持久化任务执行器，处理原子抢占、重试、取消和重启恢复；
2. 使用数据库事务或 outbox 保证审批、运行状态和审计的一致性；
3. 在审批记录中绑定目标对象的 UID、resourceVersion 或业务版本号；
4. 将 Snapshot、Diff、Dry-Run 和影响分析绑定到审批内容；
5. 使用真实鉴权、租户/数据域 ACL、限流和职责分离；
6. 对工具输出、Memory 和文件内容增加不可信数据边界与大小限制；
7. 增加 OpenTelemetry、结构化日志、指标、Token 和成本统计；
8. 为每个业务场景建立真实集成测试、故障注入和 Prompt Injection 测试；
9. 代码执行能力必须放在独立容器、VM 或云沙箱中；
10. 对模型、Deep Agents 和 LangGraph 版本做锁定与升级回归。

本 Demo 默认禁止 `execute` 工具，未配置沙箱，也不提供生产级任务调度。
