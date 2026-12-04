/**
 * K8sOps Agent Web 控制台（无构建步骤的原生 JS）。
 *
 * 主要流程：
 * 1. 登录后加载集群/会话；
 * 2. 发送消息时用 fetch 读取 SSE 事件流；
 * 3. 收到 interrupt 时展示审批卡片，提交决策后继续读取恢复流；
 * 4. 支持产物下载、Memory、Skills、审计和集群接入。
 *
 * 注意：不要把用户/AI 内容直接拼进 innerHTML；统一走 escapeHtml/renderMarkdown。
 */

const API = "/api/v1";

// 前端全局状态；单页应用，刷新后只保留 token
const state = {
  token: localStorage.getItem("k8sops_token") || "",
  user: null, // { id, username, role }
  clusters: [],
  threads: [],
  currentThread: null,
  currentCluster: null,
  pendingApproval: null, // 当前待审批的 interrupt 事件
  streaming: false, // 是否正在读取 SSE
  awaitingApproval: false, // 是否等待用户审批
  seenMessageIds: new Set(), // 防止重复渲染同一条消息
  currentRunId: null, // 当前运行 ID，用于取消
  cancelledByUser: false, // 用户主动取消时抑制网络错误提示
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

/** 转义 HTML，防止集群数据/模型输出造成 XSS。 */
function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

/** 极简 Markdown 渲染：代码块、行内代码、粗体、标题、列表。 */
function renderMarkdown(text) {
  let source = escapeHtml(text || "");
  const fences = [];
  source = source.replace(/```([a-zA-Z0-9_-]*)\n?([\s\S]*?)```/g, (_, lang, code) => {
    fences.push(`<pre><code>${code.replace(/\n$/, "")}</code></pre>`);
    return `\u0000FENCE${fences.length - 1}\u0000`;
  });
  source = source
    .replace(/`([^`\n]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
    .replace(/^### (.+)$/gm, "<h4>$1</h4>")
    .replace(/^## (.+)$/gm, "<h3>$1</h3>")
    .replace(/^# (.+)$/gm, "<h3>$1</h3>")
    .replace(/^[-*] (.+)$/gm, "<li>$1</li>")
    .replace(/(<li>.*<\/li>\n?)+/g, (match) => `<ul>${match}</ul>`)
    .replace(/\n{2,}/g, "</p><p>")
    .replace(/\n/g, "<br>");
  source = `<p>${source}</p>`;
  source = source.replace(/\u0000FENCE(\d+)\u0000/g, (_, index) => fences[Number(index)]);
  return source;
}

function formatTime(value) {
  if (!value) return "";
  try {
    return new Date(value).toLocaleString("zh-CN", { hour12: false });
  } catch {
    return value;
  }
}

function authHeaders(json = false) {
  const headers = {};
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  if (json) headers["Content-Type"] = "application/json";
  return headers;
}

/** 统一 API 请求：自动带 JWT、解析错误、401 时退出登录。
 *
 * `skipAuthRedirect: true` 用于登录接口本身：
 * 登录失败的 401 是“用户名或密码错误”，不能当成会话过期处理。
 */
async function api(path, options = {}) {
  const { skipAuthRedirect = false, ...requestOptions } = options;
  const opts = {
    ...requestOptions,
    headers: { ...authHeaders(false), ...(requestOptions.headers || {}) },
  };
  if (opts.body !== undefined && !(opts.body instanceof FormData)) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const response = await fetch(`${API}${path}`, opts);
  if (!response.ok) {
    let detail = `请求失败 (${response.status})`;
    try {
      const payload = await response.json();
      if (typeof payload.detail === "string") detail = payload.detail;
      else if (payload.detail) detail = JSON.stringify(payload.detail);
    } catch {
      /* 响应不是 JSON 时保留默认错误 */
    }
    if (response.status === 401 && !skipAuthRedirect) {
      logout();
      throw new Error("登录已过期，请重新登录");
    }
    throw new Error(detail);
  }
  if (response.status === 204) return null;
  return response.json();
}

function showLogin() {
  $("#loginView").classList.remove("hidden");
  $("#appView").classList.add("hidden");
}

function showApp() {
  $("#loginView").classList.add("hidden");
  $("#appView").classList.remove("hidden");
}

function logout() {
  localStorage.removeItem("k8sops_token");
  state.token = "";
  state.user = null;
  state.currentThread = null;
  showLogin();
}

/** 登录成功后保存 token，并加载应用数据。 */
async function login(event) {
  event.preventDefault();
  $("#loginError").textContent = "";
  try {
    const payload = await api("/auth/login", {
      method: "POST",
      skipAuthRedirect: true,
      body: {
        username: $("#loginUsername").value.trim(),
        password: $("#loginPassword").value,
      },
    });
    state.token = payload.access_token;
    state.user = payload.user;
    localStorage.setItem("k8sops_token", state.token);
    await bootAfterLogin();
  } catch (error) {
    let message = error.message;
    // 首次部署最常见的问题：.env 改过密码，但数据库里的管理员密码不会自动更新
    if (message.includes("用户名或密码错误")) {
      message +=
        "。请确认 .env 的 ADMIN_USERNAME / ADMIN_PASSWORD；若修改过 .env，可执行 python scripts/reset_admin_password.py 重置已有管理员密码。";
    }
    $("#loginError").textContent = message;
  }
}

/** 登录后的初始化：加载集群、会话和用户信息。 */
async function bootAfterLogin() {
  showApp();
  $("#userLabel").textContent = `${state.user.username} · ${state.user.role}`;
  await Promise.all([loadClusters(), loadThreads()]);
  renderClusterBadges();
  if (!state.clusters.length) {
    openClusterModal(true);
  }
}

/** 加载集群列表并同步下拉框。 */
async function loadClusters() {
  state.clusters = await api("/clusters");
  const select = $("#clusterSelect");
  const previous = select.value;
  select.innerHTML = state.clusters
    .map((cluster) => `<option value="${cluster.id}">${escapeHtml(cluster.name)} · ${escapeHtml(cluster.environment)}</option>`)
    .join("");
  if (previous && state.clusters.some((c) => String(c.id) === previous)) select.value = previous;
  if (state.clusters.length) {
    state.currentCluster = state.clusters.find((c) => String(c.id) === select.value) || state.clusters[0];
  }
  renderClusterBadges();
}

/** 渲染环境、版本、只读状态徽标。 */
function renderClusterBadges() {
  const cluster =
    state.currentCluster ||
    state.clusters.find((item) => String(item.id) === $("#clusterSelect").value) ||
    null;
  state.currentCluster = cluster;
  const box = $("#clusterBadges");
  if (!cluster) {
    box.innerHTML = `<span class="badge readonly">未接入集群</span>`;
    return;
  }
  const env = ["prod", "production"].includes(cluster.environment)
    ? "prod"
    : ["staging", "stage", "test"].includes(cluster.environment)
      ? "staging"
      : "dev";
  box.innerHTML = `
    <span class="badge ${env}">${escapeHtml(cluster.environment || "dev")}</span>
    <span class="badge version">${escapeHtml(cluster.version || "版本未知")}</span>
    ${cluster.read_only ? '<span class="badge readonly">只读</span>' : ""}
    <span class="badge readonly">${cluster.status === "ready" ? "连接正常" : cluster.status === "unverified" ? "未验证" : escapeHtml(cluster.status || "未知")}</span>
  `;
  $("#threadMeta").textContent = `${cluster.name} · ${cluster.environment}${cluster.read_only ? " · 只读模式" : ""}`;
  $("#memoryBtn").disabled = false;
}

async function loadThreads() {
  state.threads = await api("/threads");
  renderThreadList();
}

function renderThreadList() {
  const list = $("#threadList");
  if (!state.threads.length) {
    list.innerHTML = `<div class="muted" style="padding:10px;font-size:12px">还没有会话</div>`;
    return;
  }
  list.innerHTML = state.threads
    .map(
      (thread) => `
      <div class="thread-item ${state.currentThread?.id === thread.id ? "active" : ""}" data-id="${thread.id}">
        <div class="t-title">${escapeHtml(thread.title || "新会话")}</div>
        <div class="t-meta">${escapeHtml(thread.cluster_name || "")} · ${formatTime(thread.updated_at)}</div>
      </div>`
    )
    .join("");
  $$(".thread-item").forEach((item) => {
    item.addEventListener("click", () => openThread(item.dataset.id));
  });
}

/** 新建会话，并自动打开。 */
async function newThread() {
  if (!state.clusters.length) {
    openClusterModal(true);
    return;
  }
  const clusterId = Number($("#clusterSelect").value || state.clusters[0].id);
  try {
    const thread = await api("/threads", { method: "POST", body: { cluster_id: clusterId } });
    await loadThreads();
    await openThread(thread.id);
    $("#chatInput").focus();
  } catch (error) {
    showToast(error.message, true);
  }
}

/** 打开会话：加载历史消息、待审批记录，并绑定当前集群。 */
async function openThread(threadId) {
  try {
    const detail = await api(`/threads/${threadId}`);
    state.currentThread = detail.thread;
    state.pendingApproval = null;
    state.awaitingApproval = false;
    state.seenMessageIds = new Set();
    state.currentRunId = null;
    state.cancelledByUser = false;
    const cluster = state.clusters.find((item) => item.id === detail.thread.cluster_id);
    if (cluster) {
      state.currentCluster = cluster;
      $("#clusterSelect").value = String(cluster.id);
    }
    $("#threadTitle").textContent = detail.thread.title || "会话";
    renderClusterBadges();
    $("#messages").innerHTML = "";
    $("#planPanel").classList.add("hidden");
    $("#approvalPanel").classList.add("hidden");
    renderHistory(detail.history?.messages || []);
    const pending = detail.pending_approvals?.[0];
    if (pending) {
      state.pendingApproval = {
        run_id: pending.run_id,
        approval_id: pending.id,
        action_requests: pending.action_requests,
        review_configs: pending.review_configs,
        risk_levels: pending.risk_levels,
      };
      renderApproval(state.pendingApproval);
    }
    renderThreadList();
    scrollToBottom();
    updateSendState();
  } catch (error) {
    showToast(error.message, true);
  }
}

/** 渲染历史消息；工具调用以折叠形式展示，避免刷屏。 */
function renderHistory(messages) {
  for (const message of messages) {
    if (message.role === "user") {
      appendBubble("user", message.content, null);
    } else if (message.role === "assistant") {
      if (message.content) appendBubble("assistant", message.content, null);
      for (const call of message.tool_calls || []) {
        appendActivity(call.name, "done", JSON.stringify(call.args || {}, null, 2));
      }
    } else if (message.role === "tool") {
      appendActivity(`工具结果 · ${message.name || ""}`, message.status === "error" ? "fail" : "done", message.content);
    }
  }
  if (!messages.length) {
    $("#messages").innerHTML = `
      <div class="empty-state">
        <h3>会话已就绪</h3>
        <p class="muted">描述你的运维需求。涉及写操作时会先展示 Dry-Run / Diff，并在执行前请求审批。</p>
      </div>`;
  }
}

/** 追加/更新一条聊天气泡；id 用于 SSE 重放时去重。 */
function appendBubble(role, content, id) {
  const existing = id ? document.querySelector(`.msg[data-id="${CSS.escape(id)}"] .bubble`) : null;
  if (existing) {
    existing.innerHTML = renderMarkdown(content);
    scrollToBottom();
    return;
  }
  const wrap = document.createElement("div");
  wrap.className = `msg ${role}`;
  if (id) wrap.dataset.id = id;
  wrap.innerHTML = `
    <div class="avatar">${role === "user" ? "你" : "AI"}</div>
    <div class="bubble">${role === "user" ? escapeHtml(content).replaceAll("\n", "<br>") : renderMarkdown(content)}</div>
  `;
  $("#messages").appendChild(wrap);
  scrollToBottom();
}

/** 展示工具调用/结果，可展开查看详情。 */
function appendActivity(name, status, detail) {
  let container = $("#messages .activity:last-child");
  if (!container || container.dataset.open === "false") {
    container = document.createElement("div");
    container.className = "activity";
    $("#messages").appendChild(container);
  }
  const item = document.createElement("div");
  item.className = `activity-item ${status === "fail" ? "fail" : status === "done" ? "done" : ""}`;
  item.innerHTML = `<span class="dot"></span><span>${escapeHtml(name || "工具")}</span>`;
  container.appendChild(item);
  if (detail) {
    const details = document.createElement("details");
    details.className = "activity-wrap";
    details.innerHTML = `<summary>查看详情</summary><div class="activity-detail">${escapeHtml(detail)}</div>`;
    container.appendChild(details);
  }
  scrollToBottom();
}

function appendError(message) {
  const wrap = document.createElement("div");
  wrap.className = "msg assistant";
  wrap.innerHTML = `<div class="avatar">!</div><div class="bubble" style="border-color:#fecaca;background:#fef2f2;color:#991b1b">${escapeHtml(message)}</div>`;
  $("#messages").appendChild(wrap);
  scrollToBottom();
}

/** 渲染 TodoListMiddleware 的计划面板。 */
function renderTodos(todos) {
  const panel = $("#planPanel");
  if (!Array.isArray(todos) || !todos.length) {
    panel.classList.add("hidden");
    return;
  }
  const icon = { completed: "✓", in_progress: "▶", pending: "○" };
  panel.innerHTML = `<h4>执行计划</h4>${todos
    .map(
      (todo) =>
        `<div class="todo ${escapeHtml(todo.status || "pending")}"><span class="state">${icon[todo.status] || "○"}</span><span>${escapeHtml(todo.content || todo.task || "")}</span></div>`
    )
    .join("")}`;
  panel.classList.remove("hidden");
  scrollToBottom();
}

/** 切换“执行中”状态：控制 typing 指示器和按钮。 */
function setBusy(busy) {
  state.streaming = busy;
  $("#typingIndicator").classList.toggle("hidden", !busy || state.awaitingApproval);
  updateSendState();
}

/** 根据流式/审批状态控制发送、停止按钮是否可用。 */
function updateSendState() {
  $("#sendBtn").disabled = state.streaming || state.awaitingApproval || !state.currentThread;
  $("#chatInput").disabled = state.awaitingApproval;
  $("#cancelBtn").classList.toggle("hidden", !state.streaming || !state.currentRunId);
}

function scrollToBottom() {
  const messages = $("#messages");
  messages.scrollTop = messages.scrollHeight;
}

/** 右下角轻提示；错误用红色样式。 */
function showToast(message, isError = false) {
  let toast = $("#toast");
  if (!toast) {
    toast = document.createElement("div");
    toast.id = "toast";
    toast.className = "toast";
    document.body.appendChild(toast);
  }
  toast.textContent = message;
  toast.classList.toggle("error", isError);
  toast.classList.add("show");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => toast.classList.remove("show"), 3200);
}

/** 计算一批动作中的最高风险等级，用于审批卡片徽标。 */
function maxRisk(risks) {
  const order = ["L0", "L1", "L2", "L3", "L4"];
  return (risks || []).reduce((max, risk) => (order.indexOf(risk) > order.indexOf(max) ? risk : max), "L0");
}

/**
 * 渲染审批卡片。
 * 展示动作名、参数/清单预览、风险等级；支持批准、编辑参数、拒绝。
 */
function renderApproval(data) {
  const actions = data.action_requests || [];
  const risks = data.risk_levels || [];
  const panel = $("#approvalPanel");
  const risk = maxRisk(risks);
  panel.innerHTML = `
    <div class="approval-card">
      <div class="approval-head">
        <h3>需要人工审批</h3>
        <span class="risk ${escapeHtml(risk)}">${escapeHtml(risk)}</span>
        <span class="muted">共 ${actions.length} 个动作</span>
      </div>
      ${actions
        .map((action, index) => {
          const args = action.args || {};
          const manifest = args.manifest_yaml || args.patch_json;
          const preview = manifest || JSON.stringify(args, null, 2);
          return `
            <div class="approval-action">
              <div class="action-name">${escapeHtml(action.name || "未知动作")}</div>
              <div class="action-desc">${escapeHtml(action.description || "")}</div>
              <pre class="args-preview">${escapeHtml(preview)}</pre>
            </div>`;
        })
        .join("")}
      <div class="approval-buttons">
        <button class="btn-approve" id="approveBtn">批准并执行</button>
        <button class="btn-edit" id="editApprovalBtn" ${actions.length === 1 ? "" : "disabled title='批量动作暂不支持编辑'"}>修改参数</button>
        <button class="btn-reject" id="rejectBtn">拒绝</button>
      </div>
      <div class="muted" style="margin-top:8px;font-size:12px">审批超时后自动失效；批准后执行参数以审批内容为准。</div>
    </div>`;
  panel.classList.remove("hidden");
  $("#approveBtn").addEventListener("click", () => {
    const decisions = actions.map(() => ({ type: "approve" }));
    submitDecisions(data.run_id, decisions);
  });
  $("#rejectBtn").addEventListener("click", () => {
    const decisions = actions.map(() => ({ type: "reject", message: "用户拒绝执行" }));
    submitDecisions(data.run_id, decisions);
  });
  $("#editApprovalBtn").addEventListener("click", () => openEditApproval(data));
  state.awaitingApproval = true;
  state.pendingApproval = data;
  setBusy(false);
  updateSendState();
}

/** 打开“修改审批参数”弹窗；仅支持单动作审批。 */
function openEditApproval(data) {
  const action = data.action_requests[0] || {};
  openModal(`
    <h3>修改审批参数</h3>
    <div class="sub">动作：${escapeHtml(action.name || "")}。修改后仍以你提交的参数执行。</div>
    <label>参数 JSON<textarea id="editArgs" style="min-height:260px">${escapeHtml(JSON.stringify(action.args || {}, null, 2))}</textarea></label>
    <div id="editError" class="error-text"></div>
    <div class="modal-actions">
      <button class="cancel" id="editCancel">取消</button>
      <button class="primary" id="editSubmit">提交并执行</button>
    </div>
  `);
  $("#editCancel").addEventListener("click", closeModal);
  $("#editSubmit").addEventListener("click", () => {
    try {
      const args = JSON.parse($("#editArgs").value);
      closeModal();
      submitDecisions(data.run_id, [
        { type: "edit", edited_action: { name: action.name, args } },
      ]);
    } catch (error) {
      $("#editError").textContent = `JSON 解析失败: ${error.message}`;
    }
  });
}

/** 提交审批决策，并继续读取恢复后的 SSE 流。 */
async function submitDecisions(runId, decisions) {
  if (!runId) {
    showToast("缺少 run_id，无法提交审批");
    return;
  }
  $("#approvalPanel").classList.add("hidden");
  state.pendingApproval = null;
  state.awaitingApproval = false;
  setBusy(true);
  try {
    await streamSSE(`/runs/${runId}/approval`, { decisions }, handleEvent);
  } catch (error) {
    appendError(error.message);
  } finally {
    setBusy(false);
    await refreshThreadsOnly();
  }
}

/** 发送用户消息，开始新的运行。 */
async function sendMessage(event) {
  event.preventDefault();
  const input = $("#chatInput");
  const content = input.value.trim();
  if (!content || !state.currentThread) return;
  if (state.streaming || state.awaitingApproval) return;
  input.value = "";
  autoResize();
  appendBubble("user", content, null);
  state.seenMessageIds = new Set();
  state.currentRunId = null;
  state.cancelledByUser = false;
  $("#planPanel").classList.add("hidden");
  setBusy(true);
  try {
    await streamSSE(
      `/threads/${state.currentThread.id}/messages`,
      { content },
      handleEvent
    );
  } catch (error) {
    if (!state.cancelledByUser) appendError(error.message);
  } finally {
    setBusy(false);
    await refreshThreadsOnly();
  }
}

/** 处理一条 SSE 事件：渲染消息、工具步骤、计划、审批或错误。 */
async function handleEvent(event) {
  if (event.run_id) {
    state.currentRunId = event.run_id;
    updateSendState();
  }
  switch (event.type) {
    case "assistant_message":
      // 同一个消息可能在多个 update 中重复出现，用 id 去重
      if (event.id && state.seenMessageIds.has(event.id)) break;
      if (event.id) state.seenMessageIds.add(event.id);
      appendBubble("assistant", event.content || "", event.id);
      break;
    case "tool_call":
      appendActivity(event.name, "done", JSON.stringify(event.args || {}, null, 2));
      break;
    case "tool_result": {
      const status = event.status === "error" ? "fail" : "done";
      appendActivity(`工具结果 · ${event.name || ""}`, status, event.content || "");
      break;
    }
    case "todo":
      renderTodos(event.todos);
      break;
    case "interrupt":
      // 运行暂停，等待审批；此时不能继续发送新消息
      setBusy(false);
      renderApproval(event);
      break;
    case "run_status":
      if (event.status === "completed" || event.status === "failed") {
        setBusy(false);
        state.awaitingApproval = false;
        updateSendState();
      }
      break;
    case "error":
      appendError(event.message || "运行失败");
      setBusy(false);
      break;
    default:
      break;
  }
}

/**
 * 用 fetch 读取 POST SSE 流。
 * EventSource 不支持 POST/自定义 Header，因此手动解析 `event:`/`data:` 帧。
 */
async function streamSSE(path, body, onEvent) {
  const response = await fetch(`${API}${path}`, {
    method: "POST",
    headers: authHeaders(true),
    body: JSON.stringify(body),
  });
  if (response.status === 401) {
    logout();
    throw new Error("登录已过期，请重新登录");
  }
  if (!response.ok) {
    let detail = `流式请求失败 (${response.status})`;
    try {
      const payload = await response.json();
      if (typeof payload.detail === "string") detail = payload.detail;
      else if (payload.detail) detail = JSON.stringify(payload.detail);
    } catch {
      /* ignore */
    }
    throw new Error(detail);
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    // SSE 帧以空行分隔
    let index;
    while ((index = buffer.indexOf("\n\n")) >= 0) {
      const frame = buffer.slice(0, index);
      buffer = buffer.slice(index + 2);
      dispatchFrame(frame, onEvent);
    }
  }
  if (buffer.trim()) dispatchFrame(buffer, onEvent);
}

/** 解析单个 SSE 帧并回调；忽略无法解析的数据。 */
function dispatchFrame(frame, onEvent) {
  let eventName = "message";
  const dataLines = [];
  for (const line of frame.split("\n")) {
    if (line.startsWith("event:")) eventName = line.slice(6).trim();
    else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
  }
  if (!dataLines.length) return;
  try {
    const payload = JSON.parse(dataLines.join("\n"));
    payload.type = payload.type || eventName;
    onEvent(payload);
  } catch (error) {
    console.warn("无法解析 SSE 数据", frame, error);
  }
}

async function refreshThreadsOnly() {
  try {
    state.threads = await api("/threads");
    renderThreadList();
    const current = state.threads.find((item) => item.id === state.currentThread?.id);
    if (current) {
      state.currentThread = current;
      $("#threadTitle").textContent = current.title || "会话";
    }
  } catch {
    /* ignore */
  }
}

/* ---------- modals ---------- */
/** 打开/关闭通用弹窗。 */
function openModal(html) {
  $("#modal").innerHTML = html;
  $("#modalBackdrop").classList.remove("hidden");
}

function closeModal() {
  $("#modalBackdrop").classList.add("hidden");
  $("#modal").innerHTML = "";
}

/** 集群接入弹窗：粘贴 kubeconfig、选择环境/只读/命名空间白名单。 */
function openClusterModal(isFirst = false) {
  openModal(`
    <h3>接入 Kubernetes 集群</h3>
    <div class="sub">支持 Kubernetes 1.20 及以上；kubeconfig 加密存储，不回显。</div>
    <label>集群名称<input id="clusterName" placeholder="例如 prod-shanghai" /></label>
    <label>环境
      <select id="clusterEnv">
        <option value="dev">dev</option>
        <option value="staging">staging</option>
        <option value="prod">prod</option>
      </select>
    </label>
    <label>kubeconfig<textarea id="clusterKubeconfig" placeholder="粘贴 kubeconfig 内容"></textarea></label>
    <label>Context（留空使用 current-context）<input id="clusterContext" placeholder="例如 kubernetes-admin@cluster" /></label>
    <label>允许的命名空间（逗号分隔，留空表示全部）<input id="clusterNamespaces" placeholder="team-a,team-b" /></label>
    <label style="display:flex;align-items:center;gap:8px;margin-top:14px;color:var(--ink)">
      <input type="checkbox" id="clusterReadOnly" checked style="width:auto;margin:0" /> 只读模式（推荐首次接入开启）
    </label>
    <label style="display:flex;align-items:center;gap:8px;margin-top:10px;color:var(--ink)">
      <input type="checkbox" id="clusterSkipTest" style="width:auto;margin:0" /> 跳过连接测试（网络暂不可达时使用）
    </label>
    <div id="clusterError" class="error-text"></div>
    <div class="modal-actions">
      <button class="cancel" id="clusterCancel">取消</button>
      <button class="primary" id="clusterSave">保存</button>
    </div>
  `);
  $("#clusterCancel").addEventListener("click", () => {
    closeModal();
  });
  $("#clusterSave").addEventListener("click", async () => {
    $("#clusterError").textContent = "";
    try {
      const namespaces = $("#clusterNamespaces").value
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean);
      const cluster = await api("/clusters", {
        method: "POST",
        body: {
          name: $("#clusterName").value.trim(),
          environment: $("#clusterEnv").value,
          kubeconfig: $("#clusterKubeconfig").value,
          context: $("#clusterContext").value.trim() || null,
          allowed_namespaces: namespaces,
          read_only: $("#clusterReadOnly").checked,
          skip_test: $("#clusterSkipTest").checked,
        },
      });
      closeModal();
      await loadClusters();
      $("#clusterSelect").value = String(cluster.id);
      state.currentCluster = cluster;
      renderClusterBadges();
      showToast(`集群 ${cluster.name} 已接入`);
    } catch (error) {
      $("#clusterError").textContent = error.message;
    }
  });
}

/** 产物列表弹窗。 */
async function openArtifactsModal() {
  if (!state.currentThread) {
    showToast("请先打开一个会话");
    return;
  }
  try {
    const items = await api(`/threads/${state.currentThread.id}/artifacts`);
    openModal(`
      <h3>会话产物</h3>
      <div class="sub">诊断报告、日志片段、YAML 快照。文件已脱敏。</div>
      <div id="artifactList">
        ${items.length ? items.map((item) => `
          <div class="artifact-row">
            <div>
              <div class="name">${escapeHtml(item.filename)}</div>
              <div class="meta">${formatTime(item.created_at)} · ${item.size} 字节 · ${escapeHtml(item.content_type)}</div>
            </div>
            <button class="download" data-id="${item.id}" data-name="${escapeHtml(item.filename)}">下载</button>
          </div>`).join("") : `<p class="muted">当前会话还没有产物。</p>`}
      </div>
      <div class="modal-actions"><button class="cancel" onclick="closeModal()">关闭</button></div>
    `);
    $$(".download").forEach((button) => {
      button.addEventListener("click", () => downloadArtifact(button.dataset.id, button.dataset.name));
    });
  } catch (error) {
    showToast(error.message, true);
  }
}

/** 带 JWT 下载产物（不能直接用 a 标签，因为需要 Authorization 头）。 */
async function downloadArtifact(id, filename) {
  try {
    const response = await fetch(`${API}/artifacts/${id}`, { headers: authHeaders(false) });
    if (!response.ok) throw new Error(`下载失败 (${response.status})`);
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename || "artifact";
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  } catch (error) {
    showToast(error.message, true);
  }
}

/** 当前用户在当前集群下的 Memory 编辑弹窗。 */
async function openMemoryModal() {
  const cluster = state.currentCluster;
  if (!cluster) {
    showToast("请先选择集群");
    return;
  }
  try {
    const data = await api(`/clusters/${cluster.id}/memory`);
    openModal(`
      <h3>集群 Memory</h3>
      <div class="sub">${escapeHtml(cluster.name)} · 仅当前用户可见，作为每轮对话的稳定上下文注入。</div>
      <label>AGENTS.md<textarea id="memoryContent" style="min-height:280px">${escapeHtml(data.content || "")}</textarea></label>
      <div id="memoryError" class="error-text"></div>
      <div class="modal-actions">
        <button class="cancel" onclick="closeModal()">取消</button>
        <button class="primary" id="memorySave">保存</button>
      </div>
    `);
    $("#memorySave").addEventListener("click", async () => {
      try {
        await api(`/clusters/${cluster.id}/memory`, {
          method: "PUT",
          body: { content: $("#memoryContent").value },
        });
        closeModal();
        showToast("Memory 已保存");
      } catch (error) {
        $("#memoryError").textContent = error.message;
      }
    });
  } catch (error) {
    showToast(error.message, true);
  }
}

/** Skills 列表/查看弹窗。 */
async function openSkillsModal() {
  try {
    const skills = await api("/skills");
    openModal(`
      <h3>运维技能库</h3>
      <div class="sub">Skills 按需加载，用于沉淀故障诊断 SOP。</div>
      <div id="skillList">
        ${skills.map((skill) => `
          <div class="skill-card" data-name="${escapeHtml(skill.name)}">
            <strong>${escapeHtml(skill.name)}</strong>
            <p>${escapeHtml(skill.description)}</p>
          </div>`).join("")}
      </div>
      <pre id="skillContent" class="skill-content hidden"></pre>
      <div class="modal-actions"><button class="cancel" onclick="closeModal()">关闭</button></div>
    `);
    $$(".skill-card").forEach((card) => {
      card.addEventListener("click", async () => {
        try {
          const skill = await api(`/skills/${encodeURIComponent(card.dataset.name)}`);
          const pre = $("#skillContent");
          pre.textContent = skill.content || "";
          pre.classList.remove("hidden");
          pre.scrollIntoView({ behavior: "smooth" });
        } catch (error) {
          showToast(error.message, true);
        }
      });
    });
  } catch (error) {
    showToast(error.message, true);
  }
}

/** 审计日志弹窗（最近 200 条）。 */
async function openAuditModal() {
  try {
    const events = await api("/audit?limit=200");
    openModal(`
      <h3>审计日志</h3>
      <div class="sub">记录工具调用、策略拒绝和审批决策；参数与结果已脱敏。</div>
      <div class="table-wrap">
        <table class="data">
          <thead><tr><th>时间</th><th>用户</th><th>事件</th><th>工具</th><th>风险</th><th>结果</th><th>耗时</th></tr></thead>
          <tbody>
            ${events.map((event) => `
              <tr>
                <td>${formatTime(event.created_at)}</td>
                <td>${escapeHtml(event.username || "-")}</td>
                <td>${escapeHtml(event.event_type)}</td>
                <td>${escapeHtml(event.tool_name || "-")}</td>
                <td>${event.risk_level ? `<span class="chip">${escapeHtml(event.risk_level)}</span>` : "-"}</td>
                <td>${event.success === false ? '<span class="chip bad">失败</span>' : event.success === true ? '<span class="chip ok">成功</span>' : "-"}</td>
                <td>${event.duration_ms != null ? `${event.duration_ms} ms` : "-"}</td>
              </tr>`).join("")}
          </tbody>
        </table>
      </div>
      <div class="modal-actions"><button class="cancel" onclick="closeModal()">关闭</button></div>
    `);
  } catch (error) {
    showToast(error.message, true);
  }
}

/** 根据内容自动调整输入框高度。 */
function autoResize() {
  const input = $("#chatInput");
  input.style.height = "auto";
  input.style.height = `${Math.min(input.scrollHeight, 160)}px`;
}

/** 页面入口：绑定事件、恢复登录态。 */
async function bootstrap() {
  $("#loginForm").addEventListener("submit", login);
  $("#newThreadBtn").addEventListener("click", newThread);
  $("#chatForm").addEventListener("submit", sendMessage);
  $("#chatInput").addEventListener("input", autoResize);
  $("#chatInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      $("#chatForm").requestSubmit();
    }
  });
  $("#logoutBtn").addEventListener("click", logout);
  $("#addClusterBtn").addEventListener("click", () => openClusterModal(false));
  $("#artifactsBtn").addEventListener("click", openArtifactsModal);
  $("#memoryBtn").addEventListener("click", openMemoryModal);
  $("#skillsBtn").addEventListener("click", openSkillsModal);
  $("#auditBtn").addEventListener("click", openAuditModal);
  $("#clusterSelect").addEventListener("change", () => {
    state.currentCluster = state.clusters.find((c) => String(c.id) === $("#clusterSelect").value) || null;
    renderClusterBadges();
  });
  $("#modalBackdrop").addEventListener("click", (event) => {
    if (event.target === $("#modalBackdrop")) closeModal();
  });
  $("#cancelBtn").addEventListener("click", async () => {
    if (!state.currentRunId) return;
    try {
      state.cancelledByUser = true;
      await api(`/runs/${state.currentRunId}/cancel`, { method: "POST" });
      showToast("已请求停止当前运行");
      setBusy(false);
    } catch (error) {
      state.cancelledByUser = false;
      showToast(error.message, true);
    }
  });

  if (state.token) {
    try {
      state.user = await api("/auth/me");
      await bootAfterLogin();
      return;
    } catch {
      state.token = "";
      localStorage.removeItem("k8sops_token");
    }
  }
  showLogin();
}

window.closeModal = closeModal;
document.addEventListener("DOMContentLoaded", bootstrap);
