# K8sOps Agent

基于 **Deep Agents SDK** 的 Kubernetes 智能运维 Agent。连接 Kubernetes **1.20 及以上**集群，支持资源查询、故障诊断、受控变更、巡检报告、人工审批和全链路审计。

> 设计原则：**先观测、再诊断、后变更**。默认只读；所有写操作必须经过确定性策略校验和人工审批。

---

## 1. 已实现能力（MVP）

| 模块 | 能力 |
| --- | --- |
| 集群接入 | kubeconfig 加密存储、context 选择、连接测试、1.20+ 版本校验、只读开关、命名空间白名单 |
| 资源查询 | 动态 Discovery（支持 CRD）、list/get/describe、事件、日志、metrics、资源关系追踪 |
| 故障诊断 | 8 个 Skill SOP：CrashLoopBackOff、ImagePullBackOff、Pending、OOMKilled、Service 无 Endpoint、Ingress、PVC Pending、NodeNotReady |
| 健康巡检 | `k8s_cluster_health` 一键检查节点、异常 Pod、重启、Warning 事件、PVC、失败 Job，输出分级报告 |
| 资源变更 | SSA Apply、Patch、删除、扩缩容、滚动重启、Deployment 回滚、镜像更新、标签/注解 |
| 变更安全 | 服务端 Dry-Run、Diff、影响分析、变更前 YAML 快照、风险分级、HITL 审批、编辑参数 |
| 持久化 | LangGraph checkpoint（SQLite/PostgreSQL）、Store 长期记忆、会话恢复 |
| 审计 | 用户消息、工具调用、策略拒绝、审批决策、耗时与脱敏参数 |
| 前端 | 中文 Web 控制台：对话、执行过程、审批卡片、产物下载、集群接入、Memory、Skills、审计 |
| 安全 | 默认只读、受保护命名空间、Secret 仅元数据、日志/结果脱敏、Prompt Injection 防护、viewer/operator/admin 角色 |

---

## 2. 架构

```mermaid
flowchart TB
    UI["Web 控制台<br/>对话 / 审批 / 产物"] --> API["FastAPI<br/>REST + SSE"]
    API --> AUTH["JWT 认证 / 角色"]
    API --> RT["AgentRuntime<br/>create_deep_agent"]
    RT --> MAIN["主协调 Agent"]
    MAIN -->|task| GP["general-purpose<br/>只读"]
    MAIN -->|task| EX["explorer<br/>只读"]
    MAIN -->|task| DG["diagnostician<br/>只读 + Skills"]
    MAIN -->|task| ME["manifest-engineer<br/>校验 / Dry-Run / Diff"]
    MAIN -->|task| OP["operator<br/>写操作 + HITL"]
    GP --> TOOLS["K8s Tools<br/>kubernetes Python client"]
    EX --> TOOLS
    DG --> TOOLS
    ME --> TOOLS
    OP --> TOOLS
    TOOLS --> K8S["Kubernetes 1.20+"]
    RT --> CP["Checkpointer<br/>SQLite / PostgreSQL"]
    RT --> STORE["Store<br/>Memory / 会话状态"]
    RT --> SKILLS["Skills<br/>故障 SOP"]
    RT --> AUDIT["审计库"]
```

### Agent 设计

- **主协调 Agent**：规划、委派、汇总；不直接执行写操作。
- **explorer / diagnostician / manifest-engineer**：只读或仅在服务端 Dry-Run，上下文隔离，避免日志和 YAML 污染主上下文。
- **operator**：唯一持有写工具的子代理；每个写工具都配置了 `interrupt_on`，执行前弹出审批。
- **OpsGuardMiddleware**：在工具执行前做确定性策略校验（命名空间、只读、资源类型、副本上限、批量上限），并把调用写入审计。
- **HITL 谓词**：策略已拒绝的操作不会弹审批，直接向模型返回结构化错误。

---

## 3. 本地开发（独立虚拟环境）

> 所有命令都在项目根目录执行。虚拟环境为 `.venv`，不会影响全局 Python。

### 3.1 创建环境

Windows PowerShell / CMD：

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
```

Git Bash：

```bash
python -m venv .venv
source .venv/Scripts/activate
pip install -r requirements-dev.txt
```

本项目已在 `.venv` 中验证：Python 3.14 + `deepagents==0.7.44`。

### 3.2 配置

```bash
cp .env.example .env
```

至少修改：

```dotenv
SECRET_KEY=至少32字节的随机字符串
ADMIN_PASSWORD=你的管理员密码
ANTHROPIC_API_KEY=你的模型API Key
# 如使用 OpenAI 兼容模型：
# LLM_MODEL=openai:gpt-5.4
# OPENAI_API_KEY=...
# OPENAI_API_BASE=https://api.openai.com/v1

# 如使用 DeepSeek（OpenAI 兼容协议）：
# LLM_MODEL=openai:deepseek-chat
# DEEPSEEK_API_KEY=...
# DEEPSEEK_BASE_URL=https://api.deepseek.com/v1
```

默认模型为 `anthropic:claude-sonnet-5-5`，也可配置任何支持 tool calling 的模型。

### 3.3 启动

```bash
.venv/Scripts/python.exe -m uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

访问：

- Web 控制台：<http://localhost:8000>
- API 文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/api/v1/health>

默认管理员：`admin / admin123`。首次启动后请立即通过 `.env` 修改，或使用管理员账号创建新用户并禁用默认密码。

> **注意**：`ADMIN_USERNAME` / `ADMIN_PASSWORD` 只在首次启动、数据库中不存在该用户时用于创建管理员。修改 `.env` 不会自动覆盖已有管理员的密码。如果登录提示“用户名或密码错误”，执行：
>
> ```bash
> .venv/Scripts/python.exe scripts/reset_admin_password.py
> ```
>
> 按提示输入新密码即可。不要为了重置密码删除 `data/`，否则会丢失集群、会话和审计数据。

### 3.4 测试

```bash
.venv/Scripts/python.exe -m pytest
.venv/Scripts/ruff check app tests
```

测试使用独立的临时 SQLite 数据库和确定性 Fake 模型，不需要真实集群或模型 API Key。

---

## 4. 接入 Kubernetes

### 4.1 通过 Web 控制台

1. 登录后点击集群选择器旁的 `＋`。
2. 粘贴 kubeconfig，选择环境、只读模式、允许的命名空间。
3. 保存时会自动测试连接；网络暂不可达时可勾选“跳过连接测试”。

### 4.2 kubeconfig 安全

- 使用 AES-256-GCM 加密存储；密钥由 `ENCRYPTION_KEY` 或 `SECRET_KEY` 派生。
- API 不回显 kubeconfig；模型与工具参数永远看不到凭据。
- 建议为 Agent 创建专用 ServiceAccount，而不是使用个人 admin kubeconfig。

### 4.3 RBAC 示例

- `deploy/rbac-readonly.yaml`：只读诊断权限；**不授予 secrets 读取**。
- `deploy/rbac-write-example.yaml`：`team-a` 命名空间的写权限示例。

```bash
kubectl apply -f deploy/rbac-readonly.yaml
kubectl apply -f deploy/rbac-write-example.yaml
```

> MVP 通过 kubeconfig 从集群外接入；in-cluster ServiceAccount 接入为 P1。

---

## 5. 安全模型

| 边界 | 实现 |
| --- | --- |
| 写操作 | 默认只读；管理员显式关闭 `read_only`；写工具仅 operator 持有 |
| 人工审批 | `interrupt_on` + checkpointer；支持批准、修改参数、拒绝；超时失效 |
| 策略拦截 | 受保护命名空间、命名空间白名单、资源类型白名单、副本/批量上限 |
| 危险资源 | 禁止写 Namespace、Secret、RBAC、CRD、PV；禁止 exec |
| Secret | 只返回名称/类型/键名，不返回值 |
| 数据脱敏 | Token、密码、私钥、AK/SK、Secret data 全链路脱敏 |
| Prompt Injection | 集群数据视为不可信输入；策略层独立于模型判断 |
| 审计 | 用户、集群、会话、运行、工具、参数、风险等级、结果、审批人、耗时 |

风险分级：

| 等级 | 示例 | 策略 |
| --- | --- | --- |
| L0 | 查询、日志、事件、Dry-Run | 自动执行 |
| L1 | 标签/注解 | 审批（MVP 统一审批） |
| L2 | Apply、Patch、扩缩容、重启、镜像更新 | 审批 |
| L3 | 删除资源、回滚 | 审批 |
| L4 | Namespace/Secret/RBAC/CRD/PV/exec | 拒绝 |

---

## 6. 项目结构

```text
app/
  agent/             # AgentRuntime、提示词、策略、中间件、上下文
  api/               # auth / clusters / threads / approvals / artifacts / audit / skills / memory
  k8s/               # 连接管理、版本适配、K8s 操作、脱敏
  tools/             # 只读工具、写工具、产物工具
  static/            # 无构建步骤的 Web 控制台
  main.py            # FastAPI + lifespan
  models.py          # SQLAlchemy 模型
  security.py        # PBKDF2、JWT、AES-256-GCM
demo/                # 可复用 Deep Agents 框架 Demo（独立配置 demo/.env，见 demo/README.md）
skills/              # 8 个故障诊断 SOP
deploy/              # RBAC 示例
tests/               # 单元 + API + Agent + Demo 流程测试
docs/                # PRD
```

---

## 7. 主要 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/auth/login` | 登录 |
| GET/POST | `/api/v1/clusters` | 集群列表/接入 |
| POST | `/api/v1/clusters/{id}/test` | 连接测试 |
| GET/POST | `/api/v1/threads` | 会话列表/创建 |
| POST | `/api/v1/threads/{id}/messages` | 发送消息，SSE 流式 |
| GET | `/api/v1/runs/{id}` | 运行状态 |
| POST | `/api/v1/runs/{id}/cancel` | 取消运行 |
| POST | `/api/v1/runs/{id}/approval` | 批准/修改/拒绝，SSE 流式恢复 |
| GET | `/api/v1/threads/{id}/artifacts` | 会话产物 |
| GET | `/api/v1/artifacts/{id}` | 下载产物 |
| GET | `/api/v1/audit` | 审计查询 |
| GET/POST | `/api/v1/skills` | Skill 列表/管理 |
| GET/PUT | `/api/v1/clusters/{id}/memory` | 当前用户在该集群的 Memory |

SSE 事件：`assistant_message`、`tool_call`、`tool_result`、`todo`、`interrupt`、`run_status`、`error`。

---

## 8. Docker

```bash
docker compose up --build
```

- `app` + PostgreSQL 16。
- 通过环境变量传入 `ANTHROPIC_API_KEY`、`SECRET_KEY`、`ADMIN_PASSWORD`。
- 数据卷：`k8sops_data`（产物/文件）、`pgdata`（数据库）。

---

## 9. 版本兼容

- 支持 Kubernetes **1.20+**，1.30 为主验证基线。
- 通过 Discovery API 动态选择资源版本，不硬编码。
- 版本敏感 API 自动回退：

| 能力 | 1.20 | 1.21–1.22 | 1.23+ |
| --- | --- | --- | --- |
| HPA | `autoscaling/v2beta2` | `autoscaling/v2beta2` | `autoscaling/v2` |
| CronJob | `batch/v1beta1` | `batch/v1` | `batch/v1` |
| PDB | `policy/v1beta1` | `policy/v1` | `policy/v1` |
| EndpointSlice | `discovery.k8s.io/v1beta1` | `discovery.k8s.io/v1` | `discovery.k8s.io/v1` |
| SSA | Beta（需 fieldManager） | 1.22 GA | GA |

- 1.20/1.21 已停止官方维护，仅兼容支持；建议生产使用 1.22+。
- 低于 1.20 默认阻断。

---

## 10. 已知限制（MVP 之后）

- 仅支持单集群会话；多集群切换为 P1。
- 定时巡检、Webhook 通知为 P1。
- 节点 cordon/drain 为 P1。
- OIDC/LDAP、双人审批、变更窗口为 P1。
- StatefulSet/DaemonSet 回滚、Helm/Kustomize、GitOps 为 P1/P2。
- 不提供容器 `exec`、端口转发、任意 Shell。
- 没有自动修复；所有修复都需要变更审批。

---

## 11. 开发约定

- Python 代码使用 `.venv`，不要全局安装依赖。
- 新增 K8s 能力时：
  1. 在 `app/k8s/ops.py` 实现同步操作；
  2. 在 `app/tools/read.py` 或 `write.py` 暴露工具；
  3. 在 `app/agent/policies.py` 增加风险等级与策略；
  4. 如果是写工具，加入 `WRITE_TOOLS` 并确认 HITL 配置；
  5. 增加测试。
- 新增故障 SOP：在 `skills/<name>/SKILL.md` 添加 frontmatter + 步骤；管理员也可通过 Web 控制台管理。
