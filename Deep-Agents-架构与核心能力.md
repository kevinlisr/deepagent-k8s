# Deep Agents 架构与核心能力

> 本文依据 LangChain 官方 Deep Agents 文档、官方仓库架构说明及官方 Deep Research 示例整理。  
> 资料核验时间：2026-12-03；核验到的 Python SDK 最新 GitHub Release 为 `deepagents==0.7.44`。  
> 本文重点讨论开源自托管 SDK；Managed Deep Agents 是同一套 harness 的托管运行方式。

## 1. 先建立正确的心智模型

Deep Agents 官方将其定义为 **agent harness（智能体执行框架/外壳）**：它不是一个新的基础模型，也不是替代 LangGraph 的新图运行时，而是在 LangChain 和 LangGraph 之上，为长周期、多步骤任务预装了一组能力。

一句话概括：

> **Deep Agents = LangGraph 运行能力 + LangChain agent loop + 面向长任务的文件系统、上下文管理、委派、规划与人工控制。**

它主要解决下面这些问题：

- 任务步骤很多，单次回答不足以完成；
- 工具会产生大量中间结果，迅速占满上下文窗口；
- 不同子任务需要隔离上下文、使用不同工具或模型；
- 任务需要使用文件、命令和外部系统，并要求状态可恢复；
- 高风险动作需要在执行前由人审批；
- 领域流程、经验和长期偏好需要跨任务复用。

官方概括的核心能力可以分为四组：

| 能力组 | 解决的问题 | 典型机制 |
| --- | --- | --- |
| Execution environment | 智能体如何“做事” | 工具、MCP、虚拟文件系统、后端、沙箱、代码执行、流式事件 |
| Context management | 智能体在长任务中“记得什么” | Memory、Skills、摘要压缩、大结果卸载、子代理上下文隔离 |
| Delegation | 复杂任务如何“拆开做” | 可选任务规划、同步/异步子代理、自定义或编译子图 |
| Steering | 人如何“控制过程” | 中断、审批、编辑工具参数、拒绝、恢复执行 |

## 2. Deep Agents 在 LangChain 技术栈中的位置

理解 Deep Agents 时，最容易混淆的是它与 LangChain、LangGraph、LangSmith 的边界。

| 层次 | 主要职责 | 在 Deep Agents 中的角色 |
| --- | --- | --- |
| LangGraph | 图运行时、共享状态、checkpoint、interrupt、流式输出 | 提供持久执行、暂停/恢复和可观察运行机制 |
| LangChain `create_agent()` | 模型、工具、middleware 组成基础 agent loop | Deep Agents 的轻量 agent 基座 |
| Deep Agents SDK | 预装并装配文件系统、子代理、上下文管理等 middleware 和 backend | 可直接嵌入手写应用，也可自托管 |
| Managed Deep Agents | 托管 harness、Agent Server、沙箱、调度与部署基础设施 | 使用同一套 Deep Agents 概念，但由 LangSmith 运行 |
| LangSmith | tracing、evaluation、监控、部署与运行历史 | 开发和运维横切层 |
| Deep Agents Code | 预构建的终端编程智能体产品 | Deep Agents 的一个具体产品化应用，不等于 SDK 本身 |

可以把分层理解为：

```mermaid
flowchart TB
    App["你的应用 / Agent Server / Managed 平台"]
    Harness["Deep Agents Harness<br/>默认 middleware、backend、subagent、skills、memory"]
    LC["LangChain create_agent<br/>模型 + 工具 + middleware 的 agent loop"]
    LG["LangGraph Runtime<br/>State、Checkpoint、Interrupt、Streaming"]
    Ext["外部能力<br/>LLM、MCP、API、文件系统、沙箱、Store"]

    App --> Harness
    Harness --> LC
    LC --> LG
    LC <--> Ext
```

官方仓库将其概括为三层：

```text
Deep Agents      opinionated harness
LangChain        agent abstraction
LangGraph        runtime
```

因此，不应把 Deep Agents 理解为“更复杂的 LangChain API”，更准确的理解是：**它把长任务 agent 常常需要重复实现的工程能力，组织成一个可替换的默认架构。**

### 2.1 应该选择哪一层

- 只想要一个轻量工具调用 agent：优先 LangChain `create_agent()`。
- agent loop 本身不适合业务，需要自定义节点和状态机：直接使用 LangGraph。
- 需要规划、文件、长上下文、委派、人工审批等完整外壳：使用 Deep Agents。
- 不想管理部署、沙箱、运行基础设施：考虑 Managed Deep Agents。
- 想直接使用现成的终端编程智能体：使用 Deep Agents Code。

Deep Agents 的一个设计优势是分层可组合：自定义的 LangGraph `CompiledStateGraph` 也可以作为子代理接入 Deep Agents。

## 3. 总体架构

Deep Agents 的核心不是某一个“超级 Agent 类”，而是一组协作组件：

```mermaid
flowchart LR
    User["用户 / API 请求"]
    Factory["create_deep_agent()<br/>装配器"]
    Prompt["System Prompt 装配<br/>用户指令 + 内置指令 + Memory + Skills 元数据"]
    Stack["Middleware Stack<br/>文件、摘要、委派、缓存、HITL 等"]
    Loop["LangChain Agent Loop<br/>模型决策 ↔ 工具执行"]
    State["LangGraph State<br/>消息、任务、临时数据"]
    Backend["Backend<br/>State / Disk / Store / Sandbox / Composite"]
    Subagents["Subagents<br/>同步 / fork / compiled / async"]
    Tools["Tools / MCP / execute / eval"]
    Obs["Streaming / Tracing / Evaluation"]

    User --> Factory
    Factory --> Prompt
    Factory --> Stack
    Factory --> Subagents
    Prompt --> Loop
    Stack --> Loop
    Loop <--> State
    Loop <--> Tools
    Loop <--> Subagents
    Tools <--> Backend
    Subagents <--> Backend
    Loop --> Obs
    Subagents --> Obs
```

### 3.1 组装阶段：`create_deep_agent()`

`create_deep_agent()` 是公开的装配入口。根据官方架构说明，它在构建阶段大致完成：

1. 解析模型，并加载对应的 provider/model harness profile；
2. 解析 filesystem、memory、skills 和代码执行所共用的 backend；
3. 构建主代理 middleware stack；
4. 创建默认 `general-purpose` 子代理以及调用方提供的子代理；
5. 组合用户 system prompt、SDK 默认 prompt 和 profile prompt；
6. 调用 LangChain `create_agent()`，得到可运行的 LangGraph graph；
7. 附加 Deep Agents 元数据和递归配置。

一个典型的配置面如下：

```python
agent = create_deep_agent(
    model="provider:model",
    tools=[my_tool],
    system_prompt="你的角色、目标、工具使用约束和输出要求",
    middleware=[...],
    subagents=[...],
    backend=...,
    memory=["/memories/AGENTS.md"],
    skills=["/skills/"],
    permissions=[...],
    interrupt_on={...},
    checkpointer=...,
    store=...,
)
```

### 3.2 运行阶段：一个受 middleware 控制的 agent loop

运行一个 turn 时，LangGraph 驱动基本循环：

1. 读取消息历史、graph state 和运行时配置；
2. middleware 在模型调用前后执行，补 prompt、选择工具、压缩上下文或执行策略；
3. 模型决定直接回答，或发起一个/多个工具调用；
4. 工具调用被路由到内置文件工具、自定义工具、MCP、沙箱或 `task` 子代理；
5. 工具结果写回状态；
6. 需要时进行大结果卸载、摘要或人工中断；
7. 继续循环，直到模型自然结束或被人工/策略终止；
8. 全程可通过事件流和 trace 观察。

```mermaid
stateDiagram-v2
    [*] --> Prepare
    Prepare --> Model: middleware 准备 prompt / tools
    Model --> Done: 模型直接回答
    Model --> Tools: 模型请求工具
    Tools --> Prepare: 工具结果写回 State
    Tools --> Interrupt: 命中审批规则
    Interrupt --> Tools: 批准 / 修改参数
    Interrupt --> Prepare: 拒绝 / 人工回复
    Done --> [*]
```

### 3.3 Middleware 是架构的核心扩展点

Deep Agents 主要不是靠新增几十个“特殊 Agent 类型”工作，而是通过 middleware 改变 agent loop 的行为。Middleware 可以在模型调用前、模型调用后、工具执行前后以及状态准备阶段介入。

它能做的事情包括：

- 动态增加或排除工具；
- 向 system prompt 注入文件系统、memory、skills、子代理或 HITL 指令；
- 压缩消息、卸载大结果、修复中断后的悬空工具调用；
- 在 graph state 中保存 typed value；
- 在文件工具执行前检查权限；
- 应用 provider-specific 的 prompt cache 或内容适配。

这与普通 `tools=` 有本质区别：

| 机制 | 何时运行 | 能力 |
| --- | --- | --- |
| 普通 tool | 只有模型选择该工具后执行 | 完成一个具体动作 |
| middleware | 每个模型/工具调用周期都可介入 | 改写 prompt、工具面、状态和调用策略 |

如果需求是“查询一次订单”，写 tool；如果需求是“每轮模型调用前根据用户权限改变可用工具”，写 middleware。

### 3.4 默认 middleware stack

当前完整栈的顺序可简化为：

```text
FilesystemMiddleware
  → SubAgentMiddleware（存在同步子代理时）
  → SummarizationMiddleware
  → PatchToolCallsMiddleware
  → AsyncSubAgentMiddleware（配置异步子代理时）
  → 用户自定义 middleware
  → Harness Profile extras
  → SkillsMiddleware（配置 skills 时）
  → Prompt Caching
  → MemoryMiddleware（配置 memory 时）
  → HumanInTheLoopMiddleware（配置 interrupt_on 时）
  → UnsupportedContentMiddleware
  → ModelRefusalMiddleware
  → excluded_tools 过滤
```

这体现了几个重要设计：

- 文件系统和同步委派属于基础骨架；
- 用户 middleware 插在主核心之后、provider/profile 尾部之前；
- skills 在用户 middleware 之后运行，能看到实际模型和压缩后的上下文；
- memory 位于缓存 middleware 之后，以减少 memory 更新对缓存前缀的破坏；
- HITL 和工具过滤放置在尾部，尽量贴近最终请求边界。

需要特别注意：**从 `0.7` 开始，`write_todos` 任务规划不再是默认能力。** 如需规划，应显式加入 `TodoListMiddleware`。

## 4. 核心能力一：执行环境

执行环境决定 agent 能对世界做什么。Deep Agents 将其拆成工具、虚拟文件系统、权限和代码执行四层。

### 4.1 工具与 MCP

开发者的自定义函数、LangChain tools 或 MCP server 提供的 tools 都可以通过 `tools` 接入。官方强调，只要模型支持 tool calling，Deep Agents 就可以工作，包括前沿 API 模型、开源模型和本地模型。

适当地划分工具粒度很重要：

- 工具应描述“可执行的动作”，而不是把全部业务流程塞进一个巨型工具；
- tool docstring 应说明何时使用、输入含义、输出格式和错误行为；
- 高风险动作应具备可审计、可拦截的明确边界；
- 高输出量动作应尽量返回结构化摘要或文件引用。

### 4.2 虚拟文件系统

Deep Agents 内置文件工具：

| 工具 | 用途 |
| --- | --- |
| `ls` | 浏览目录 |
| `read_file` | 读取文件，支持 offset/limit 和多模态内容 |
| `write_file` | 新建或覆盖文件 |
| `edit_file` | 精确字符串替换 |
| `delete` | 删除文件或目录，`deepagents>=0.7` |
| `glob` | 按模式查找文件 |
| `grep` | 搜索文件内容 |
| `execute` | 在支持沙箱的 backend 中执行 shell 命令 |

这里的“虚拟文件系统”不等于真实主机磁盘。Agent 看到的是统一的路径和文件工具，底层可以由不同 backend 实现。

### 4.3 Backend：动作与存储的适配层

| Backend | 持久范围与特点 | 适用场景 |
| --- | --- | --- |
| `StateBackend` | 默认；文件存在 LangGraph state，同一 thread 跨 turn 保留，不跨 thread；依赖 checkpointer 持久化 | 临时草稿、工具结果卸载、thread 内协作 |
| `FilesystemBackend` | 映射到真实目录，可设置 `root_dir` | 本地开发、CI、需要直接编辑项目文件 |
| `StoreBackend` | 通过 LangGraph Store 跨 thread 持久化 | 长期记忆、用户偏好、跨会话共享数据 |
| `CompositeBackend` | 默认后端 + 按路径前缀路由 | 如 `/workspace/` 用磁盘，`/memories/` 用 Store |
| Sandbox backend | 隔离环境中的文件和 shell | 编码、数据分析和不可信代码执行 |
| `LocalShellBackend` | 直接在主机执行，无隔离 | 仅限受控开发环境 |
| `ContextHubBackend` | 持久存储到 LangSmith Hub repo | 无需单独 Store 的上下文文件资源 |
| Custom backend | 实现统一 Backend Protocol | 接入企业文件系统、对象存储或自研沙箱 |

一个典型的企业级组合是：

```text
/workspace/   → 隔离沙箱
/memories/    → 跨 thread 的 Store
/skills/      → 只读或受控可写的版本化资源
临时文件       → thread-scoped StateBackend
```

#### 关键区别：上下文隔离不等于存储隔离

默认 `StateBackend` 下，主代理和子代理拥有独立的消息/context，但它们共享同一 thread 的 graph files。子代理写入的文件可能在子代理结束后继续存在，供主代理或其他子代理读取。

因此应区分：

- **消息隔离**：防止中间工具调用污染主代理上下文；
- **文件隔离**：防止跨 agent 或跨用户读取、覆盖文件；
- **进程/OS 隔离**：防止 shell 和代码突破主机边界；
- **租户隔离**：防止不同最终用户访问彼此数据。

只有第一项通常由“子代理隔离上下文”自动解决，其余需要 backend、sandbox、namespace 和鉴权设计。

### 4.4 文件权限

可以通过 `permissions` 声明规则：

- `operations`: `read` 和/或 `write`；
- `paths`: 文件或目录的 glob；
- `mode`: `allow`、`deny` 或当前版本支持的 `interrupt`；
- 规则按声明顺序执行，**首个匹配生效**。

权限主要施加在内置文件工具边界上。它不是模型安全性的替代品：

- 不应依赖 system prompt 让模型“自觉”不读密钥；
- 权限、HITL 和沙箱应在工具/执行环境层共同配置；
- 沙箱允许任意 shell 时，文件工具权限不能单独视为 OS 级隔离。

### 4.5 代码执行

官方提供两种不同的代码执行形态：

| 形态 | 能力 | 边界 |
| --- | --- | --- |
| Sandbox backend + `execute` | shell、CLI、安装依赖、测试、文件系统 | 应放在与主机隔离的容器/VM/云沙箱中 |
| QuickJS interpreter + `eval` | 受作用域的 JavaScript 计算、循环、批处理和程序化工具调用 | 不是 shell，不提供包安装、文件系统或网络访问 |

如果 agent 会执行模型生成或外部内容诱导出的代码，沙箱应进入架构基线，而不是上线前补丁。

### 4.6 Streaming

Deep Agents 使用 LangGraph 的 typed event stream 暴露运行过程，并提供 `stream.subagents`。每个子代理可拥有独立句柄，观察：

- messages；
- tool calls；
- values；
- output；
- nested subagents；
- `started`、`completed`、`failed`、`interrupted` 等生命周期状态。

这使前端可以分别展示主协调器、某个子代理、某个工具调用的执行状态。

## 5. 核心能力二：上下文管理

“长任务能力”在工程上很大程度等价于“上下文能力”。Deep Agents 把上下文拆为输入上下文、运行时上下文、压缩、隔离和长期记忆。

### 5.1 输入上下文

最终 system prompt 通常由以下部分构成：

1. 开发者提供的 system prompt；
2. harness 内置的行为和工具说明；
3. provider/model profile 提供的补充；
4. 配置的 memory 文件；
5. skills 的 `name` 和 `description` 元数据；
6. 当前工具面相关提示。

### 5.2 Memory：始终加载的稳定上下文

`memory` 使用 `AGENTS.md` 一类的文件，适合保存：

- 用户或项目偏好；
- 编码规范；
- 固定业务约束；
- 每次任务都必须遵守的简短规则。

Memory 是“显式注入”的上下文：当配置了 memory，它会在启动或 request 构建时加入 prompt，而不是等 agent 主动检索。

因此应保持精简。不要把整本手册、完整 API 文档或大量参考资料直接塞入 memory。

### 5.3 Skills：按需披露的程序性知识

Skill 是一个包含 `SKILL.md` 的目录，可选包含：

```text
skills/
└── report-builder/
    ├── SKILL.md
    ├── scripts/
    │   └── build_report.py
    ├── references/
    │   └── style-guide.md
    └── assets/
        └── template.md
```

它采用三级渐进式披露：

| 层级 | 何时进入上下文 | 内容 |
| --- | --- | --- |
| 1. Metadata | 每个 skill 启动时 | `name`、`description` |
| 2. Instructions | 判断 skill 与任务相关后 | 完整 `SKILL.md` |
| 3. Resources | 按 skill 指令需要时 | scripts、references、assets |

这使 agent 可以拥有很多领域能力，而不必把全部流程一次性放入 prompt。

Memory 与 Skill 的选择：

- 每次都必须遵守、内容短：Memory；
- 只在特定任务出现、步骤较多：Skill；
- 需要脚本、模板和参考资料：Skill；
- 跨会话保存的用户偏好和历史：filesystem-backed Memory + 持久 backend。

### 5.4 上下文压缩

Deep Agents 默认包含压缩机制，不需要额外写 middleware。

#### 大结果卸载（offloading）

当工具结果过大时，harness 会将内容写入 backend，并在消息中放入：

- 文件路径；
- 简短预览；
- 后续可通过 `read_file`、`grep` 等按需读取的引用。

官方文档当前描述的默认大结果阈值为约 20,000 tokens。这样主上下文只保留“结果在哪里”，而不是完整网页、数据库返回或日志。

#### 摘要（summarization）

当上下文接近模型窗口限制时，系统会：

1. 用 LLM 生成包含任务目标、已创建产物和下一步计划的结构化摘要；
2. 将原始消息的历史文本渲染写入文件系统；
3. 用摘要替换“发给模型的 effective history”；
4. 保留原始持久化 `state["messages"]`，支持回放、调试和取证。

当前文档给出的默认策略包括：

- 在约模型 `max_input_tokens` 的 85% 触发；
- 保留约 10% 的最近上下文；
- 模型 profile 不可用时回退到约 170,000 tokens；
- 遇到 `ContextOverflowError` 时立即摘要并重试。

“修改发送给模型的 history”与“删除持久化消息”是两件事。摘要机制刻意保留后者，以避免损失可追溯性。

### 5.5 运行时上下文

每次 `invoke` / `ainvoke` 可以通过 `context` 传入 per-run 配置，例如：

- 用户 ID、角色和租户；
- feature flags；
- 数据库连接或外部 client；
- 需要传给工具、但不能直接展示给模型的配置。

运行时上下文不会自动进入 prompt。只有 tool 或 middleware 显式读取 `runtime.context` 后，它才会影响行为。因此敏感连接信息和 user identity 不应默认写进 system prompt。

### 5.6 长期记忆

默认 filesystem 的 `StateBackend` 只跨同一 thread 的 turn 保留。若需要跨 conversation 记忆，通常将特定路径路由到 `StoreBackend`：

```python
from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, StateBackend, StoreBackend

agent = create_deep_agent(
    model="provider:model",
    memory=["/memories/AGENTS.md"],
    backend=CompositeBackend(
        default=StateBackend(),
        routes={
            "/memories/": StoreBackend(
                namespace=lambda rt: (rt.server_info.user.identity,),
            ),
        },
    ),
    store=store,
)
```

Namespace 决定记忆隔离范围：

- `(assistant_id,)`：所有使用该 agent 的用户共享；
- `(user_id,)`：每个用户独立；
- `(thread_id,)`：仅单次会话；
- 更复杂的业务维度：由 namespace factory 自行设计。

## 6. 核心能力三：委派与编排

### 6.1 任务规划是可选项

对于长任务，可以让 agent 维护结构化 todo：

- `pending`
- `in_progress`
- `completed`

当前推荐显式启用：

```python
from deepagents import create_deep_agent
from langchain.agents.middleware import TodoListMiddleware

agent = create_deep_agent(
    model="provider:model",
    middleware=[TodoListMiddleware()],
)
```

启用后，模型获得 `write_todos`，todo 会写入 graph state，前端可流式展示进度。

规划不一定对每个 agent 都有益。对能力较强且短任务较多的 agent，额外 todo 工具可能增加调用噪声；对复杂长任务或需要可解释进度的产品，它很适合。

### 6.2 同步子代理

主代理通过 `task` tool 委派给同步子代理。默认行为是：

- 子代理在隔离上下文中开始；
- 自主执行直到完成；
- 只向主代理返回一份 final report；
- 中间的搜索、文件读取和工具调用不直接进入主代理上下文；
- 主代理调用通常等待子代理完成。

Deep Agents 默认自动提供一个 `general-purpose` 同步子代理；也可以将其替换或关闭。

声明式子代理可以分别配置：

- `name`
- `description`
- `system_prompt`
- `tools`
- `model`
- `middleware`
- `skills`
- `permissions`
- `interrupt_on`
- `response_format`
- `mode`

其中 `description` 很重要：主代理依靠它判断什么时候调用哪个子代理。

### 6.3 上下文模式：isolated 与 fork

| 模式 | 子代理看到什么 | 适合场景 |
| --- | --- | --- |
| `isolated`，默认 | 只看委派任务和自己的 system prompt，不继承主代理完整对话 | 研究、代码审查、独立分析、上下文隔离 |
| `fork`，实验性 | 继续主代理的对话历史和 prompt 前缀 | 子任务确实依赖大量主对话上下文 |

`fork` 不是默认更安全或更聪明的选项。它会增加上下文体积，也可能因工具或 prompt 差异降低缓存复用。

### 6.4 CompiledSubAgent

对于复杂流程，可以把预编译的 LangGraph graph 或 LangChain agent 作为 `CompiledSubAgent` 接入。

这使 Deep Agents 成为一个可组合的顶层 harness：

- 顶层负责长任务协调；
- 某个子代理可以是你已有的确定性 LangGraph 工作流；
- 其他子代理可以是 LLM agent；
- 两类能力在同一个 `task` 接口下被调度。

### 6.5 异步子代理

异步子代理适合：

- 工作可能持续很久；
- 需要后台运行；
- 需要并行工作流；
- 需要中途查看、更新或取消任务；
- 子代理运行在远程 Agent Server。

它通常提供 launch、check、update、cancel、list 等生命周期工具，并把 task/thread/run 标识和状态持久化到 graph state。与同步子代理的“一次调用、一次结果”不同，异步子代理支持多次状态汇报和中途 steering。

### 6.6 什么时候不要用子代理

以下情况通常不值得委派：

- 单步骤查询；
- 一次工具调用即可完成；
- 主代理必须持续掌握全部中间上下文；
- 任务很小，委派开销高于收益；
- 子代理描述模糊，主代理无法稳定判断何时调用。

子代理解决的是“上下文污染和任务专业化”，不是“所有任务都必须拆成更多 agent”。

## 7. 核心能力四：过程控制

### 7.1 Human-in-the-loop

`interrupt_on` 将工具名映射到审批配置：

```python
interrupt_on={
    "delete": True,
    "send_email": {"allowed_decisions": ["approve", "reject"]},
}
```

当模型请求受保护工具时，运行会暂停，人可以：

- 批准原始参数；
- 修改参数后执行；
- 拒绝调用；
- 直接提供工具结果或回复。

审批发生在**工具执行前**，而不是模型回答后。因此适用于：

- 删除或覆盖文件；
- 发邮件、发布内容；
- 付款、下单等财务动作；
- 调用昂贵或高配额 API；
- 修改生产环境。

Human-in-the-loop 需要 checkpointer。没有可恢复的 checkpoint，就无法可靠地暂停并从原状态继续。

### 7.2 中断恢复与工具调用修复

如果运行因审批、取消或其他原因中断，可能留下“模型已经请求工具，但没有对应 ToolMessage”的历史。Deep Agents 默认包含 `PatchToolCallsMiddleware`，用于在恢复时修复悬空工具调用，保持消息历史可继续运行。

### 7.3 权限、审批与沙箱的关系

三者解决不同问题：

| 机制 | 主要目的 |
| --- | --- |
| Filesystem permissions | 静态路径级 allow/deny/interrupt |
| Human-in-the-loop | 对关键工具调用进行运行期人工决策 |
| Sandbox | 隔离模型生成的代码和 shell，保护主机、凭据和网络 |

不能只用其中一项替代另外两项。例如 HITL 不是租户隔离，文件路径规则也不能约束沙箱中的任意 shell。

## 8. 状态、文件与记忆不能混为一谈

Deep Agents 中有多种“持久化”，用途不同：

| 数据 | 默认位置 | 生命周期 | 主要 API |
| --- | --- | --- | --- |
| 对话消息、todo、graph 字段 | LangGraph state | 单个 thread；配置 checkpointer 后可持久化/恢复 | `invoke` + `thread_id` |
| 临时文件、大结果卸载 | `StateBackend` | 同一 thread 内 | 文件工具 |
| 跨 thread 文件 | `StoreBackend` | 由 Store 和 namespace 决定 | CompositeBackend + `store` |
| 项目磁盘文件 | `FilesystemBackend` | 由真实文件系统决定 | 文件工具 |
| Memory prompt 内容 | 后端文件内容 | 文件存在多久，内容可存在多久 | `memory=` + `MemoryMiddleware` |
| Skills | 后端目录 | 由 skill source 和权限决定 | `skills=` + `SkillsMiddleware` |
| 异步任务状态 | LangGraph state 的 `async_tasks` | 随 checkpoint 持久化 | AsyncSubAgentMiddleware |
| 每轮运行时配置 | invocation context | 当前 invocation | `context=` |

最常见的生产错误是：

- 以为配置了 `memory` 就自动跨会话持久化；
- 以为子代理上下文隔离就自动隔离文件；
- 以为 `StateBackend` 会自动写磁盘；
- 以为 checkpointer 能替代长期记忆或文件存储；
- 在 HTTP 服务中直接把 `FilesystemBackend` 指向宿主机项目目录。

正确设计应分别回答：

1. 哪些数据需要跨 turn？
2. 哪些需要跨 thread？
3. 哪些需要跨用户共享？
4. 哪些文件应只读？
5. 哪些工具或 shell 必须放入隔离沙箱？

## 9. 官方 Deep Research Demo 拆解

官方示例 `examples/deep_research` 展示了非常典型的 **orchestrator-worker（协调器-工作者）** 架构。

### 9.1 Demo 的目标

用户提出一个研究问题，系统需要：

1. 保存原始请求；
2. 拆分研究任务；
3. 并行或串行委派给研究子代理；
4. 从多个网页收集事实和引用；
5. 合并结果与 URL 引用；
6. 写出最终报告；
7. 验证报告覆盖原始问题。

### 9.2 组件映射

| 组件 | Demo 中的实现 | 对应 Deep Agents 架构能力 |
| --- | --- | --- |
| 主协调器 | 顶层 Deep Agent | agent loop + planning + delegation |
| 研究工作者 | `research-agent` 声明式子代理 | isolated context + custom tools + prompt |
| 网页研究 | `tavily_search` | custom tool |
| 策略反思 | `think_tool` | 在循环中制造明确检查点 |
| 请求与报告 | `/research_request.md`、`/final_report.md` | virtual filesystem |
| 大网页内容 | 自动 offloading | context compression |
| 最终综合 | 主代理读取子代理报告并合并引用 | context isolation + single handoff |

### 9.3 适配当前版本的简化代码

官方 demo 声明依赖 `deepagents>=0.6.12`，而当前 `0.7` 的 todo 能力需要显式加入 `TodoListMiddleware`。下面是保留其架构、适配当前使用方式的最小示意：

```python
import os

from deepagents import create_deep_agent
from langchain.agents.middleware import TodoListMiddleware
from research_agent.tools import tavily_search, think_tool


research_subagent = {
    "name": "research-agent",
    "description": "研究一个明确且聚焦的问题，并返回带来源的发现。",
    "system_prompt": """
你是一名研究子代理。
- 每次只研究一个明确问题。
- 使用 tavily_search 收集事实和 URL。
- 每次搜索后调用 think_tool 评估证据、缺口和下一步。
- 最终返回简洁摘要，并保留来源 URL。
""",
    "tools": [tavily_search, think_tool],
}


orchestrator_prompt = """
你是研究协调器。
1. 用 write_todos 制定研究计划。
2. 将用户原始问题写入 /research_request.md。
3. 对可独立研究的主题调用 task，并优先减少不必要的拆分。
4. 汇总子代理结果，统一编号引用。
5. 将完整报告写入 /final_report.md。
6. 重新读取原始请求，核对覆盖度。
"""


agent = create_deep_agent(
    model=os.environ["DEEP_AGENT_MODEL"],  # provider:model
    tools=[tavily_search, think_tool],
    system_prompt=orchestrator_prompt,
    subagents=[research_subagent],
    middleware=[TodoListMiddleware()],
)

result = agent.invoke(
    {
        "messages": [
            {
                "role": "user",
                "content": "比较 Deep Agents 与 LangGraph 的定位，并给出选型建议。",
            }
        ]
    },
    config={"configurable": {"thread_id": "deep-research-demo"}},
)
```

### 9.4 运行时序

```mermaid
sequenceDiagram
    actor U as 用户
    participant M as 主协调器
    participant FS as 虚拟文件系统
    participant R1 as research-agent A
    participant R2 as research-agent B
    participant T as Tavily / Web

    U->>M: 提出复杂研究问题
    M->>M: write_todos 制定计划
    M->>FS: write_file /research_request.md
    M->>R1: task(主题 A)
    M->>R2: task(主题 B)
    par 子代理上下文隔离
        R1->>T: tavily_search(主题 A)
        T-->>R1: 大规模网页内容
        R1->>R1: think_tool 检查证据缺口
        R1-->>M: 聚焦发现 + 来源
    and
        R2->>T: tavily_search(主题 B)
        T-->>R2: 大规模网页内容
        R2->>R2: think_tool 检查证据缺口
        R2-->>M: 聚焦发现 + 来源
    end
    M->>M: 合并发现、统一引用、综合结论
    M->>FS: write_file /final_report.md
    M->>FS: read_file /research_request.md
    M-->>U: 最终回答 + 报告
```

### 9.5 从这个 Demo 可以学到什么

#### 主代理负责“协调”，子代理负责“执行”

主代理不直接反复搜索网页，而是保存请求、规划、委派和最终综合。这样网页全文、搜索错误和反思过程都被隔离在子代理上下文中。

#### `think_tool` 是一个有意设计的检查点

它并不执行外部副作用，而是让子代理在每次搜索后显式评估：

- 已找到什么；
- 还缺什么；
- 证据是否足够；
- 是否应停止搜索。

这会增加一次工具调用，但能抑制无目的搜索循环。

#### 文件系统承担长任务的外部工作记忆

原始请求、中间笔记和最终报告都写入文件。即使对话历史很长，主代理仍可重新读取关键产物，而不靠“记住整段聊天”。

#### 子代理输出应有边界

子代理不应该把全部网页原文返回主代理。官方 demo 要求子代理给出结构化发现和来源；原始大结果由 offloading 和应用设计共同控制。

#### 不是每个研究问题都要拆成多个子代理

官方 demo 的协调指令明确建议：

- 普通问题先使用一个综合子代理；
- 明确比较或多地域/多独立维度时才并行拆分；
- 控制并行度和委派轮数。

这比“为每个关键词启动一个 agent”更可靠、更省 token。

## 10. 自建 Agent 的推荐路线

### 第一步：从最小可运行 agent 开始

不要一开始同时加入 subagent、memory、skills、sandbox 和 HITL。先验证：

- 模型是否会稳定调用最重要的工具；
- tool 输入输出是否清晰；
- 最终结果是否满足质量标准；
- 一次正常任务的 token 和延迟是否可接受。

```python
from deepagents import create_deep_agent


def check_order(order_id: str) -> str:
    """根据订单号返回当前状态。"""
    return f"Order {order_id}: shipped"


agent = create_deep_agent(
    model="provider:model",
    tools=[check_order],
    system_prompt="你是订单助手。只基于工具返回的事实回答。",
)

result = agent.invoke(
    {"messages": [{"role": "user", "content": "查询订单 A123"}]},
    config={"configurable": {"thread_id": "demo-thread"}},
)
print(result["messages"][-1].content)
```

即使没有额外配置，这个 agent 也会加载文件系统、默认 general-purpose 子代理和摘要 middleware。

### 第二步：按问题增加一个能力

每次只增加一个变量，并观察 trace：

1. 工具过多：用 harness profile 排除无用内置工具，或细化工具设计；
2. 输出太大：检查 offloading，并让工具返回结构化摘要；
3. 需要项目文件：选择 `FilesystemBackend` 或沙箱；
4. 需要跨会话偏好：引入 `CompositeBackend` + `StoreBackend`；
5. 单上下文过重：引入专用子代理；
6. 需要专业流程：写 Skill；
7. 需要审批：配置 `interrupt_on` + checkpointer；
8. 需要质量门禁：加入 rubric、evaluation 或业务验证工具。

### 第三步：建立可观察性

至少记录：

- 每次模型调用的输入/输出与 token；
- tool 名称、参数、耗时和错误；
- 子代理的启动、完成、失败和中断；
- 文件路径、读取/写入和权限拒绝；
- 摘要和 offloading 是否触发；
- HITL 决策与恢复过程；
- 端到端任务成功率，而不只是单次回答质量。

LangSmith 是官方推荐的 trace、evaluation 和 monitoring 路径；不使用 LangSmith 时也应保留等价的结构化 trace。

### 第四步：把评估建立为外层循环

Deep Agents 让 agent 能做更多事，也会让失败模式更复杂。建议分别评估：

- 工具选择正确率；
- 参数正确率；
- 事实准确性；
- 引用覆盖率；
- 任务完成率；
- 平均工具调用数和 token；
- 人工审批同意率；
- 从 checkpoint 恢复后的成功率。

官方 examples 中还有专门的 `better-harness` 和 rubric middleware，可用于 harness 优化与输出验收。

## 11. 架构设计建议

### 11.1 Prompt 写“策略”，不要重复框架提示

Deep Agents 已内置文件系统、子代理和工具使用说明。自定义 prompt 更适合写：

- 角色和目标；
- 业务规则；
- 何时委派；
- 工具选择策略；
- 输出格式和验收标准；
- 不能做的事及升级条件。

长流程应优先写成 Skill，而不是不断扩张 system prompt。

### 11.2 把大结果变成文件引用

工具直接返回超大数据，会消耗上下文和成本。更好的接口通常是：

```json
{
  "summary": "找到 42 条记录，其中 5 条相关",
  "artifact_path": "/artifacts/query-001.json",
  "next_step": "可用 read_file 和 grep 查看明细"
}
```

让 agent 需要细节时再读取，而不是每轮都携带全部内容。

### 11.3 子代理按“独立可交付成果”拆分

好的子代理任务：

- 有明确问题；
- 有清晰输入边界；
- 有可验收的输出格式；
- 不依赖主代理持续口头交流；
- 返回摘要和产物路径，而不是全部原始数据。

差的子代理任务：

- “帮我研究一下”；
- 多个互不相关目标塞入一个任务；
- 需要主代理每十几秒给一次新指令；
- 只做一次简单查询。

### 11.4 为状态选择正确的持久层

- 对话、todo、interrupt：LangGraph state + checkpointer；
- 临时文件：thread-scoped backend；
- 用户偏好：Store + user namespace；
- 项目文件：受控本地目录或沙箱 volume；
- 代码执行：隔离 sandbox；
- 大型只读资料：对象存储/自定义 backend + 按需读取。

### 11.5 把安全边界放在工具和执行环境上

官方 README 明确说明其安全模型是“trust the LLM”：agent 能做什么，本质上由暴露给它的工具决定。不要期待 prompt 让模型自行成为安全边界。

实际应采用：

- 最小工具面；
- 路径级权限；
- 每用户/每租户 backend namespace；
- 高敏操作 HITL；
- 代码和 shell 在隔离沙箱中运行；
- 最小凭据和网络出口；
- 不把 `.env`、密钥、云凭据放进可读工作区；
- memory、skills 和 MCP 返回值按不可信输入处理；
- 对工具输出做大小、类型和内容限制。

## 12. 常见误区与版本注意事项

1. **“Deep Agents 是新模型或新运行时。”**  
   不是。它建立在 LangChain 和 LangGraph 上。

2. **“子代理隔离上下文，所以数据自动隔离。”**  
   不是。默认 StateBackend 文件仍可能被主代理和子代理共享；租户隔离需要 namespace、权限和 sandbox 设计。

3. **“Memory 自动跨 thread。”**  
   `memory=` 描述要注入哪些文件；跨 thread 持久性来自 StoreBackend 等 backend 配置。

4. **“Checkpointer 等于长期记忆。”**  
   Checkpointer 保存 graph state 和恢复点；长期记忆通常需要跨 thread 的 Store 或文件 backend。

5. **“配置了虚拟文件系统就不会碰主机。”**  
   取决于 backend。`FilesystemBackend` 和 `LocalShellBackend` 可以访问真实主机；隔离 shell 应使用 sandbox backend。

6. **“write_todos 默认存在。”**  
   在 `0.7` 中任务规划改为 opt-in，需要 `TodoListMiddleware()`。

7. **“Deep Agents 适合所有 agent。”**  
   短任务或不含工具的任务可能更适合 `create_agent()`；高度定制的状态机可能更适合 LangGraph。

8. **“工具多代表能力强。”**  
   工具越多，模型选择空间和 prompt schema 越大。应按业务和 profile 精简工具面。

9. **“人工审批就能保证安全。”**  
   HITL 是决策点，不是隔离层。代码执行、凭据和网络仍应由沙箱与权限控制。

10. **“Demo 可原样当作生产架构。”**  
    官方 Demo 主要展示模式。生产还需要持久 checkpointer、Store、认证、租户隔离、沙箱、重试、配额、成本和评估。

## 13. 建议的学习路径

1. **跑通最小 SDK agent**：理解 model、tools、system prompt、invoke 和 thread。
2. **观察 trace 和 stream**：识别模型调用、工具调用、文件写入和摘要事件。
3. **加入一个 backend**：先用 StateBackend，再比较 FilesystemBackend、StoreBackend、CompositeBackend。
4. **实现一个专用同步子代理**：学习 `task`、description、隔离上下文和单次 handoff。
5. **拆解 Deep Research demo**：观察 planning、delegation、reflection、artifact 和 citation 如何协同。
6. **加入 Skill 和 Memory**：把长流程与稳定偏好分开管理。
7. **加入 HITL 和 sandbox**：建立真实动作的安全边界。
8. **建立 evaluation**：从“看起来能跑”转向可度量、可回归的 agent 工程。
9. **再考虑异步子代理和 Managed Deep Agents**：当任务时长、并发、部署和多租户成为主要问题时。

## 14. 最终总结

Deep Agents 的架构价值不在于“多几个 agent”，而在于它为长任务 agent 提供了一套相互配合的运行时结构：

- **Middleware** 负责请求级、多轮行为控制；
- **Virtual filesystem + backend** 负责动作面、产物存储与上下文卸载；
- **Memory + Skills** 分别承载始终生效的上下文和按需加载的程序性知识；
- **Subagents** 通过独立 context 解决长任务中的上下文污染与专业化；
- **LangGraph state/checkpoint/interrupt** 提供持久执行、恢复与人工控制；
- **Streaming + LangSmith** 让复杂 agent 的行为可见、可调、可评估。

开发自己的 agent 时，最有效的思路不是把所有功能一次性打开，而是先定义任务长度、动作边界、状态边界和安全边界，再按需组合这些机制。对多数场景，一个工具设计良好、上下文受控、有评估闭环的单一 agent，往往已经比复杂但不可观测的多代理系统更可靠。

## 15. 官方资料

1. [Deep Agents Overview](https://docs.langchain.com/oss/python/deepagents/overview)
2. [Deep Agents SDK Quickstart](https://docs.langchain.com/oss/python/deepagents/quickstart)
3. [Customize Deep Agents](https://docs.langchain.com/oss/python/deepagents/customization)
4. [Execution Backends](https://docs.langchain.com/oss/python/deepagents/backends)
5. [Filesystem Permissions](https://docs.langchain.com/oss/python/deepagents/permissions)
6. [Sandboxes](https://docs.langchain.com/oss/python/deepagents/sandboxes)
7. [Context Engineering](https://docs.langchain.com/oss/python/deepagents/context-engineering)
8. [Skills](https://docs.langchain.com/oss/python/deepagents/skills)
9. [Memory](https://docs.langchain.com/oss/python/deepagents/memory)
10. [Subagents](https://docs.langchain.com/oss/python/deepagents/subagents)
11. [Async Subagents](https://docs.langchain.com/oss/python/deepagents/async-subagents)
12. [Human-in-the-loop](https://docs.langchain.com/oss/python/deepagents/human-in-the-loop)
13. [Event Streaming](https://docs.langchain.com/oss/python/deepagents/event-streaming)
14. [Official Repository README](https://github.com/langchain-ai/deepagents)
15. [Official Architecture Notes](https://github.com/langchain-ai/deepagents/blob/main/libs/ARCHITECTURE.md)
16. [Official Deep Research Example](https://github.com/langchain-ai/deepagents/tree/main/examples/deep_research)
17. [Deep Agents API Reference](https://reference.langchain.com/python/deepagents/)

> 说明：Deep Agents 仍在快速演进，API、默认 middleware 顺序和默认阈值可能变化。实际编码时应再次核对官方文档与所安装版本的 changelog。
