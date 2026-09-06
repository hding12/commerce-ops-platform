/* Commerce Ops Platform · 商品入库前端模块（S3-04D）。
 * 单一 ES Module，同时服务于新建页与四步工作台。职责边界：
 *   - 只调用冻结 API（见下方 API 常量），渲染服务端返回的会话/运行状态；
 *   - 服务端为权威状态：刷新后从 GET API 恢复，绝不把 DOM 当权威状态；
 *   - 不承载业务状态机、不模拟成功；写操作一律携带 CSRF + Idempotency-Key +
 *     expected_version（Apply 在同一生成版本上复用同一幂等键）；
 *   - Viewer（只读）在前端不呈现写控件；
 *   - 用户可见错误一律经安全中文映射，绝不输出业务正文 / raw text / 路径。
 * 无 CDN、无外部网络：只 fetch 同源相对路径。
 */

/* ---------- 元信息与常量 ---------- */
function readMeta(name) {
  const n = document.querySelector(`meta[name="${name}"]`);
  return n ? n.content : "";
}

const API = {
  sessions: "/api/v1/intake/sessions",
  session: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}`,
  aiRuns: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/ai-runs`,
  aiCancel: (id, runId) =>
    `/api/v1/intake/sessions/${encodeURIComponent(id)}/ai-runs/${encodeURIComponent(runId)}/cancel`,
  review: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/review/actions`,
  validate: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/validate`,
  apply: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/apply`,
};

// 稳定 AI 运行状态 → 中文展示（模型名来自服务端，仅作展示）。
const AI_STATES = {
  queued: "排队中",
  preparing: "准备上下文",
  running: "分析中",
  validating: "校验输出",
  success: "成功",
  failed: "失败",
  cancelled: "已取消",
  idle: "未开始",
};
// 运行/校验中：编辑锁定（可取消，不自动重试/换模型）。
const AI_BUSY = new Set(["queued", "preparing", "running", "validating"]);

// 错误码 → 安全中文（绝不回显业务正文/raw text/路径）。
const ERROR_TEXT = {
  internal_error: "服务内部错误，请稍后重试",
  invalid_argument: "请求参数有误，请检查后重试",
  unauthorized: "会话已失效，请刷新页面后重试",
  forbidden: "当前账号无此操作权限",
  not_found: "未找到对应内容，可能已被移除",
  conflict: "内容状态冲突，请刷新后重试",
  invalid_state: "当前状态不允许该操作",
  validation_failed: "存在校验未通过项，请先修正",
  idempotency_conflict: "该操作正在处理，请勿重复提交",
  configuration_error: "服务配置异常，请稍后重试",
};

function safeMessage(payload) {
  if (payload && payload.error) {
    const code = payload.error.code;
    if (code && Object.prototype.hasOwnProperty.call(ERROR_TEXT, code)) {
      return ERROR_TEXT[code];
    }
  }
  return "操作未完成，请稍后重试";
}

/* ---------- DOM 助手 ---------- */
function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("data-")) node.setAttribute(k, v);
    else if (k === "ariaLabel") node.setAttribute("aria-label", v);
    else if (k === "for") node.setAttribute("for", v);
    else if (k === "type") node.type = v;
    else if (k === "disabled") node.disabled = v;
    else if (k === "value") node.value = v;
    else if (k === "hidden") node.hidden = v;
    else node[k] = v;
  }
  const kids = Array.isArray(children) ? children : [children];
  for (const c of kids) {
    if (c == null) continue;
    node.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return node;
}
function pick(obj, dotted, fallback = undefined) {
  if (obj == null) return fallback;
  let cur = obj;
  for (const p of String(dotted).split(".")) {
    if (cur == null) return fallback;
    cur = cur[p];
  }
  return cur === undefined ? fallback : cur;
}
function announce(node, text) {
  if (node) node.textContent = text;
}
function showError(region, text) {
  if (!region) return;
  region.textContent = text;
  region.hidden = false;
}
function clearError(region) {
  if (region) region.hidden = true;
}

/* ---------- 写请求封装（CSRF + Idempotency-Key） ---------- */
async function apiFetch(path, { method = "GET", body, idempotency, isForm = false } = {}) {
  const headers = {};
  if (method !== "GET") {
    headers["X-CSRF-Token"] = readMeta("csrf-token");
    if (!isForm) headers["Content-Type"] = "application/json";
    headers["Idempotency-Key"] = idempotency || crypto.randomUUID();
  }
  let resp;
  try {
    resp = await fetch(path, { method, headers, body });
  } catch {
    throw new Error("无法连接服务，请检查网络后重试");
  }
  let payload = null;
  try {
    payload = await resp.json();
  } catch {
    /* 非 JSON 一律不解析正文，避免回显 */
  }
  if (!resp.ok || (payload && payload.error)) {
    const errCode = payload && payload.error && payload.error.code;
    const reason = payload && payload.error && payload.error.reason;
    if (method !== "GET" && errCode === "forbidden" && reason && reason.indexOf("csrf") === 0) {
      window.location.reload(); // 短期令牌过期：整页刷新领取新令牌并恢复状态
      throw new Error("页面令牌已更新，正在刷新…");
    }
    throw new Error(safeMessage(payload));
  }
  return payload && payload.data !== undefined ? payload.data : payload || {};
}
function newId() {
  return crypto.randomUUID();
}
function validSessionId(id) {
  return typeof id === "string" && /^[0-9a-fA-F-]{8,128}$/.test(id);
}

/* =====================================================================
 * 新建页
 * ===================================================================== */
const ALLOWED_TYPES = new Set(["image/jpeg", "image/png", "image/webp"]);
const FILE_ZH = {
  pending: "待上传", passed: "通过", rejected: "拒绝", duplicate: "重复", warning: "警告",
};

function initNewPage() {
  const form = document.getElementById("intake-new-form");
  const alert = document.getElementById("intake-alert");
  if (!form || !alert) return;

  const dropzone = document.getElementById("dropzone");
  const input = document.getElementById("file-input");
  const list = document.getElementById("file-status-list");
  const submitBtn = document.getElementById("submit-intake");
  const resetBtn = document.getElementById("reset-intake");
  const description = document.getElementById("description");
  const files = new Map(); // key -> {file,row}

  function renderEmpty() {
    list.innerHTML = "";
    list.append(el("li", { class: "file-item file-empty muted", text: "尚未选择图片" }));
  }

  function setState(row, status, reason = "") {
    row.classList.remove("f-pending", "f-passed", "f-rejected", "f-duplicate", "f-warning");
    row.classList.add("f-" + status);
    row.querySelector(".file-badge").textContent = FILE_ZH[status] || status;
    row.querySelector(".file-reason").textContent = reason || "";
  }

  function formatBytes(bytes) {
    const kb = bytes / 1024;
    return kb < 1024 ? `${Math.round(kb)} KB` : `${(kb / 1024).toFixed(1)} MB`;
  }

  function readDims(file) {
    return new Promise((resolve) => {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = () => {
        const w = img.naturalWidth;
        const h = img.naturalHeight;
        URL.revokeObjectURL(url);
        resolve(w && h ? { w, h } : null);
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        resolve(null);
      };
      img.src = url;
    });
  }

  async function addFiles(fileList) {
    const arr = Array.from(fileList || []);
    for (const file of arr) {
      const key = newId();
      [...list.querySelectorAll(".file-empty")].forEach((n) => n.remove());
      const row = el("li", { class: "file-item f-pending", "data-key": key }, [
        el("img", { class: "file-thumb", alt: "" }),
        el("div", { class: "file-mid" }, [
          el("div", { class: "file-name", text: file.name }),
          el("div", { class: "file-meta", text: formatBytes(file.size) }),
        ]),
        el("div", { class: "file-right" }, [
          el("span", { class: "file-badge", text: "待上传" }),
          el("span", { class: "file-reason muted" }),
        ]),
      ]);
      const thumbUrl = URL.createObjectURL(file);
      row.querySelector("img").src = thumbUrl;
      list.append(row);
      files.set(key, { file, row });

      // 本机预检（仅明显确定性规则；权威判定以上传响应为准）
      if (!ALLOWED_TYPES.has(file.type)) {
        setState(row, "rejected", "仅支持 JPEG / PNG / WebP");
        continue;
      }
      const dims = await readDims(file);
      if (dims && dims.w < 800 && dims.h < 800) {
        setState(row, "warning", "图片较短边不足 800px，可能影响入库门禁");
      } else if (dims && dims.w > dims.h) {
        setState(row, "warning", "横图：方图或竖图更适合做主视觉");
      }
    }
    submitBtn.disabled = files.size === 0;
  }

  function eligibleFiles() {
    const out = [];
    for (const rec of files.values()) {
      if (!rec.row.classList.contains("f-rejected")) out.push(rec);
    }
    return out;
  }

  function resetAll() {
    for (const rec of files.values()) {
      const img = rec.row.querySelector("img");
      if (img && img.src) URL.revokeObjectURL(img.src);
    }
    files.clear();
    input.value = "";
    renderEmpty();
    submitBtn.disabled = true;
    clearError(alert);
  }

  dropzone.addEventListener("click", () => input.click());
  dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      input.click();
    }
  });
  input.addEventListener("change", () => addFiles(input.files));
  ["dragenter", "dragover"].forEach((ev) =>
    dropzone.addEventListener(ev, (e) => {
      e.preventDefault();
      dropzone.classList.add("drag-over");
    }),
  );
  ["dragleave", "drop"].forEach((ev) =>
    dropzone.addEventListener(ev, (e) => {
      e.preventDefault();
      dropzone.classList.remove("drag-over");
    }),
  );
  dropzone.addEventListener("drop", (e) => addFiles(e.dataTransfer && e.dataTransfer.files));
  resetBtn.addEventListener("click", resetAll);

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    clearError(alert);
    const text = description.value.trim();
    const eligible = eligibleFiles();
    if (!text && eligible.length === 0) {
      showError(alert, "请填写商品描述，或至少选择一张合格图片后再提交。");
      return;
    }
    submitBtn.disabled = true;
    const idem = newId();
    const fd = new FormData();
    fd.set("description", text);
    eligible.forEach((rec) => fd.append("files", rec.file, rec.file.name));
    try {
      const data = await apiFetch(API.sessions, {
        method: "POST", body: fd, isForm: true, idempotency: idem,
      });
      // 逐文件权威判定（如服务端返回）：通过/重复/拒绝/警告
      const uploads = pick(data, "uploads");
      if (Array.isArray(uploads)) {
        const verdicts = new Map(uploads.map((u) => [u.name, u]));
        const toStatus = {
          ok: "passed", accepted: "passed", duplicate: "duplicate",
          rejected: "rejected", warning: "warning",
          accepted_with_warning: "warning",
        };
        for (const rec of files.values()) {
          const v = verdicts.get(rec.file.name);
          if (!v) continue;
          setState(rec.row, toStatus[v.status] || "pending", v.reason || "");
        }
      }
      const location = pick(data, "location", pick(data, "url"));
      const sessionId = pick(data, "session_id");
      const target = location || (validSessionId(sessionId) ? `/intake/${sessionId}` : null);
      if (target) {
        window.location.assign(target);
        return;
      }
      showError(alert, "会话已创建，但未返回跳转地址；请刷新列表查看。");
    } catch (err) {
      showError(alert, err.message);
    } finally {
      submitBtn.disabled = files.size === 0;
    }
  });
}

/* =====================================================================
 * 四步工作台
 * ===================================================================== */
function initSessionPage() {
  const labelEl = document.getElementById("session-id-label");
  if (!labelEl) return;
  const sessionId = labelEl.getAttribute("data-session-id");
  if (!validSessionId(sessionId)) {
    showError(document.getElementById("session-alert"), "会话标识无效，请从商品入库列表进入。");
    return;
  }
  const canWrite = readMeta("app-can-write") === "1";
  const alert = document.getElementById("session-alert");
  const summary = document.getElementById("session-summary");

  let session = null;
  let currentStep = 1;
  let runEpoch = 0; // 生成代际：取消后的迟到结果不得覆盖
  let pollTimer = null;
  let applyVersion = null;
  let applyIdem = newId(); // 同一次生成版本内的 Apply 复用同一幂等键

  function isBusy() {
    const st = pick(session, "ai.status", "idle");
    return AI_BUSY.has(st);
  }
  function stepFromSession() {
    const explicit = pick(session, "current_step");
    if (typeof explicit === "number" && explicit >= 1 && explicit <= 4) return explicit;
    if (proposalReady()) return 4;
    return 1;
  }
  function proposalReady() {
    return !!(pick(session, "proposal.structure") || pick(session, "proposal"));
  }

  async function refresh() {
    session = await apiFetch(API.session(sessionId));
    const version = pick(session, "expected_version", "");
    if (version !== applyVersion) {
      applyVersion = version;
      applyIdem = newId();
    }
    renderAll();
  }

  async function withRefresh(fn) {
    try {
      await fn();
      await refresh();
    } catch (err) {
      showError(alert, err.message);
    }
  }

  function renderAll() {
    const name = pick(session, "summary.product_name") || pick(session, "product_name");
    const statusLabel = pick(session, "status_label") || pick(session, "status");
    announce(
      summary,
      name
        ? `会话：${name}${statusLabel ? `（${statusLabel}）` : ""}`
        : `正在审核的资料 · 状态：${statusLabel || "进行中"}`,
    );
    currentStep = stepFromSession();
    renderAI();
    renderActive();
    toggleEditing(!isBusy());
    switchStep(currentStep, false);
  }

  /* ---------- 步骤导航 ---------- */
  function switchStep(n, render = true) {
    if (!(n >= 1 && n <= 4)) return;
    currentStep = n;
    document.querySelectorAll(".step").forEach((li) => {
      const num = Number(li.getAttribute("data-step"));
      li.classList.toggle("current", num === currentStep);
      li.classList.toggle("done", num < currentStep);
    });
    document.querySelectorAll("[data-panel]").forEach((p) => {
      p.hidden = Number(p.getAttribute("data-panel")) !== currentStep;
    });
    if (render) {
      renderActive();
      toggleEditing(!isBusy());
    }
    if (currentStep === 4 && proposalReady()) runValidate();
  }

  /* ---------- AI 区域 ---------- */
  function renderAI() {
    const run = pick(session, "ai", null);
    const st = run ? pick(run, "status", "idle") : "idle";
    const zh = AI_STATES[st] || "进行中";
    const statusEl = document.getElementById("ai-status");
    const badgeEl = document.getElementById("ai-role-badge");
    const modelEl = document.getElementById("ai-model");
    const startedEl = document.getElementById("ai-started");
    const elapsedEl = document.getElementById("ai-elapsed");
    const messageEl = document.getElementById("ai-message");
    const startBtn = document.getElementById("ai-start");
    const cancelBtn = document.getElementById("ai-cancel");
    if (!statusEl) return;

    statusEl.textContent = zh;
    statusEl.className = "ai-status " + aiStateClass(st);
    if (badgeEl) {
      badgeEl.textContent = zh;
      badgeEl.className = "badge " + aiBadgeClass(st);
    }
    if (modelEl) modelEl.textContent = run ? pick(run, "model", "—") || "—" : "—";
    if (startedEl) startedEl.textContent = run ? pick(run, "started_at", "—") || "—" : "—";
    if (elapsedEl) {
      const secs = run ? pick(run, "elapsed_seconds", null) : null;
      elapsedEl.textContent = secs == null ? "—" : formatElapsed(secs);
    }

    const busy = AI_BUSY.has(st);
    const started = st !== "idle";
    if (startBtn) {
      startBtn.hidden = !canWrite || busy || started;
      startBtn.disabled = !canWrite || busy || started;
    }
    if (cancelBtn) cancelBtn.hidden = !canWrite || !busy;

    const msg =
      st === "success" ? "审核稿已生成，可到各步审核并修正。" :
      st === "failed" ? "生成失败。你可再次点击生成（系统不会自动重试或换模型）。" :
      st === "cancelled" ? "生成已取消，可重新生成。" :
      busy ? "正在生成 / 校验，期间结构、内容编辑已临时锁定；可点击「取消生成」。" :
      st === "idle" ? "" : "";
    announce(messageEl, msg);

    clearTimeout(pollTimer);
    if (busy) pollTimer = setTimeout(pollRun, 3000);
  }

  async function pollRun() {
    const epoch = runEpoch;
    try {
      const fresh = await apiFetch(API.session(sessionId));
      if (epoch !== runEpoch) return; // 迟到的旧轮询结果丢弃
      session = fresh;
      renderAll();
    } catch {
      /* 轮询失败不打断，下次轮询重试 */
    }
  }

  function startGeneration() {
    runEpoch += 1;
    clearTimeout(pollTimer);
    withRefresh(() => apiFetch(API.aiRuns(sessionId), { method: "POST" }));
  }
  async function cancelGeneration() {
    runEpoch += 1;
    clearTimeout(pollTimer);
    const runId = pick(session, "ai.id") || pick(session, "ai.run_id");
    if (!runId) {
      showError(alert, "暂无可取消的生成任务。");
      return;
    }
    withRefresh(() => apiFetch(API.aiCancel(sessionId, runId), { method: "POST" }));
  }

  /* ---------- 编辑锁 ---------- */
  function toggleEditing(enabled) {
    const scope = document.querySelectorAll(
      "#step-panels textarea, #step-panels input, #step-panels select, .write-action",
    );
    scope.forEach((n) => {
      n.disabled = !enabled;
    });
    const lock = document.getElementById("edit-lock-note");
    if (lock) lock.hidden = enabled;
  }

  function runReviewAction(op, data) {
    return apiFetch(API.review(sessionId), {
      method: "POST",
      body: JSON.stringify({
        op,
        data: data || {},
        expected_version: pick(session, "expected_version", ""),
      }),
    });
  }

  /* ---------- 渲染：摘要 & 当前步骤内容 ---------- */
  function renderActive() {
    const body = document.querySelector(`[data-panel-body="${currentStep}"]`);
    if (!body) return;
    body.innerHTML = "";
    if (currentStep === 1) renderInputPanel(body);
    else if (currentStep === 2) renderStructurePanel(body);
    else if (currentStep === 3) renderContentPanel(body);
    else if (currentStep === 4) renderCheckPanel(body);
  }

  function renderInputPanel(body) {
    body.append(el("p", { class: "muted", text: "本次入库输入的资料；可在此补充或修正商品描述。" }));
    const ta = el("textarea", { id: "desc-session", rows: 6, disabled: !canWrite });
    ta.value = pick(session, "description", "");
    body.append(el("label", { class: "field-label", for: "desc-session", text: "商品描述（自然语言）" }), ta);
    if (canWrite) {
      const save = el("button", { class: "button button-primary write-action", type: "button", text: "保存描述" });
      save.addEventListener("click", () => {
        const value = ta.value;
        withRefresh(() => runReviewAction("update_description", { description: value }));
      });
      body.append(el("div", { class: "button-row" }, [save]));
    }
    body.append(el("h3", { class: "h-card", text: "已选用图片" }));
    const fileArr = pick(session, "files", []);
    if (Array.isArray(fileArr) && fileArr.length) {
      const ul = el("ul", { class: "file-status-list" });
      const toZh = {
        ok: "通过", accepted: "通过", passed: "通过", rejected: "拒绝",
        duplicate: "重复", warning: "警告", pending: "待上传",
      };
      fileArr.forEach((f) => {
        const st = pick(f, "status", "ok");
        const cls = { ok: "f-passed", accepted: "f-passed", passed: "f-passed", rejected: "f-rejected", duplicate: "f-duplicate", warning: "f-warning", pending: "f-pending" }[st] || "f-passed";
        ul.append(el("li", { class: "file-item " + cls }, [
          el("div", { class: "file-mid" }, [el("div", { class: "file-name", text: pick(f, "name", "图片") })]),
          el("span", { class: "file-badge", text: toZh[st] || "已入库" }),
        ]));
      });
      body.append(ul);
    } else {
      body.append(el("div", { class: "empty-state", text: "未选择图片。" }));
    }
  }

  /* ---- 通用菜单 ---- */
  function menuOpener(label) {
    const wrap = el("span", { class: "menu-wrap" });
    const btn = el("button", { class: "icon-btn write-action", type: "button", ariaLabel: label, text: "⋯" });
    const pop = el("div", { class: "menu-pop", hidden: true, role: "menu", ariaLabel });
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      pop.hidden = !pop.hidden;
    });
    pop.addEventListener("click", () => {
      pop.hidden = true;
    });
    wrap.append(btn, pop);
    return { wrap, pop };
  }

  function popItem(pop, label, onClick) {
    const b = el("button", { type: "button", text: label });
    b.addEventListener("click", () => {
      pop.hidden = true;
      onClick();
    });
    pop.append(b);
  }

  function nodeMenu(node, kind) {
    const { wrap, pop } = menuOpener(kind + " 操作");
    const id = pick(node, "id");
    const typeLabel = kind === "style" ? "Style" : "变体";
    popItem(pop, `重命名${typeLabel}`, () =>
      withRefresh(async () => {
        const name = window.prompt(`输入新的${typeLabel}名称`, pick(node, "name", ""));
        if (name == null) return;
        await runReviewAction(kind === "style" ? "rename_style" : "rename_variant", {
          style_id: id, name,
        });
      }),
    );
    popItem(pop, `移动${typeLabel}`, () => withRefresh(() => moveFlow(kind, id)));
    if (kind === "style") {
      popItem(pop, "新建该 Style 下的变体", () => withRefresh(() => createFlow("variant", id)));
      popItem(pop, "与另一 Style 合并", () => withRefresh(() => mergeFlow(id)));
    } else {
      popItem(pop, "拆分变体", () => withRefresh(() => runReviewAction("split_variant", { variant_id: id })));
    }
    popItem(pop, `删除${typeLabel}`, () =>
      withRefresh(async () => {
        if (!window.confirm(`确认删除该${typeLabel}？此操作会影响关联内容。`)) return;
        await runReviewAction(kind === "style" ? "delete_style" : "delete_variant", {
          style_id: id, variant_id: id,
        });
      }),
    );
    return wrap;
  }

  async function createFlow(kind, parentStyleId) {
    const name = window.prompt(`输入新${kind === "style" ? "Style" : "变体"}名称`, "");
    if (name == null) return;
    await runReviewAction(kind === "style" ? "new_style" : "new_variant", {
      style_id: parentStyleId, name,
    });
  }
  async function moveFlow(kind, id) {
    const target = window.prompt(
      `移动${kind === "style" ? "Style" : "变体"}：输入目标 Style id（若为空则移动到根/末尾）`,
      "",
    );
    await runReviewAction(kind === "style" ? "move_style" : "move_variant", {
      style_id: id, variant_id: id, target_style_id: target || null,
    });
  }
  async function mergeFlow(id) {
    const other = window.prompt("输入要合并进来的另一个 Style id", "");
    if (other == null) return;
    await runReviewAction("merge_styles", { style_id: id, other_style_id: other });
  }

  function renderStructurePanel(body) {
    const structure = pick(session, "proposal.structure") || pick(session, "structure");
    const gallery = pick(session, "media") || { assets: [] };
    if (!structure) {
      body.append(el("div", { class: "empty-state", text: "尚未生成商品结构。请先在右侧点击「生成审核稿」。" }));
      return;
    }
    const wrap = el("div", { class: "struct-layout" });

    const tree = el("div", { class: "tree" });
    const treeHead = el("div", { class: "tree-head" }, [el("strong", { text: "Style / 变体树" })]);
    if (canWrite) {
      // 新建 Style / 变体：显式按钮 + 菜单（不依赖拖拽）
      const addBtn = el("button", { class: "button button-ghost write-action", type: "button", text: "新增…" });
      const addWrap = el("span", { class: "menu-wrap" });
      const addPop = el("div", { class: "menu-pop", hidden: true, role: "menu" });
      addBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        addPop.hidden = !addPop.hidden;
      });
      addPop.addEventListener("click", () => {
        addPop.hidden = true;
      });
      popItem(addPop, "新建 Style", () => withRefresh(() => createFlow("style")));
      popItem(addPop, "新建变体", () => withRefresh(() => createFlow("variant")));
      addWrap.append(addBtn, addPop);
      treeHead.append(addWrap);
    }
    tree.append(treeHead);

    const treeList = el("ul", { class: "tree-list" });
    (structure.styles || []).forEach((style) => {
      const styleRow = el("li", { class: "style-node" }, [
        el("div", { class: "node-row" }, [
          el("span", { class: "node-name", text: pick(style, "name", "（未命名 Style）") }),
          canWrite ? nodeMenu(style, "style") : null,
        ]),
      ]);
      const variants = el("ul", { class: "tree-list" });
      (style.variants || []).forEach((v) => {
        variants.append(el("li", { class: "variant-node" }, [
          el("div", { class: "node-row" }, [
            el("span", { class: "node-name", text: pick(v, "name", "（未命名变体）") }),
            canWrite ? nodeMenu(v, "variant") : null,
          ]),
        ]));
      });
      styleRow.append(variants);
      treeList.append(styleRow);
    });
    tree.append(treeList);
    wrap.append(tree);

    const gal = el("div", { class: "gallery" });
    const assets = gallery.assets || [];
    gal.append(el("div", { class: "sec-head" }, [
      el("h3", { text: "素材 Gallery" }),
      el("span", { class: "muted", text: "分配/排序均有按钮与菜单替代拖拽" }),
    ]));
    const grid = el("div", { class: "media-grid" });
    assets.forEach((a) => grid.append(mediaCard(a)));
    gal.append(grid);
    wrap.append(gal);
    body.append(wrap);
  }

  function mediaCard(asset) {
    const role = pick(asset, "role", "unused");
    const roleZh = { main: "主图", detail: "详情图", unused: "未采用" };
    const roleTag = { main: "main", detail: "detail", unused: "unused" }[role] || "unused";
    const cardCls = { main: "m-main", detail: "m-detail", unused: "m-unused" }[role] || "m-unused";
    const fig = el("figure", { class: "media-card " + cardCls });
    const img = el("img", { class: "thumb", alt: "" });
    img.src = pick(asset, "thumb_url") || pick(asset, "url") || "";
    const cap = el("figcaption", { class: "media-meta" }, [
      el("span", { class: "media-role role-tag " + roleTag, text: roleZh[role] || "未采用" }),
      el("div", { class: "file-meta", text: pick(asset, "name", "") }),
    ]);
    fig.append(img, cap);
    if (canWrite) {
      const { wrap, pop } = menuOpener("素材操作");
      wrap.classList.add("node-actions");
      const id = pick(asset, "id");
      if (role !== "main") {
        popItem(pop, "设为主图", () => withRefresh(() => runReviewAction("assign_main_media", { asset_id: id })));
      }
      if (role === "unused") {
        popItem(pop, "设为详情图", () => withRefresh(() => runReviewAction("assign_detail_media", { asset_id: id })));
      }
      if (role !== "unused") {
        popItem(pop, "标记为未采用", () => withRefresh(() => runReviewAction("unassign_media", { asset_id: id })));
      }
      if (role === "main") {
        popItem(pop, "取消主图（改未采用）", () => withRefresh(() => runReviewAction("unassign_media", { asset_id: id })));
      }
      fig.append(wrap);
    }
    return fig;
  }

  function renderContentPanel(body) {
    const proposal = pick(session, "proposal");
    const productType = pick(session, "product_type") || pick(proposal, "product_type") || "";
    body.append(el("p", { class: "muted", text: "字段值以西班牙语为主；中文仅为字段名、解释与依据。" }));

    if (canWrite) {
      const typeRow = el("div", { class: "field-row" }, [
        el("div", { class: "field-top" }, [
          el("span", { class: "field-name", text: "商品类型（Product Type）" }),
          el("span", { class: "tag tag-regen", text: "切换需重新生成" }),
        ]),
        el("p", { class: "field-explain", text: "切换商品类型会作废当前结构/内容草稿并要求重新生成审核稿。" }),
      ]);
      const select = el("select", { "data-ptype": "1" });
      const types = pick(session, "product_types", []);
      (types.length ? types : ["默认"]).forEach((t) => {
        select.append(el("option", { value: t === "默认" ? "" : t, text: t }));
      });
      select.value = productType;
      const apply = el("button", { class: "button button-ghost write-action", type: "button", text: "应用类型" });
      apply.addEventListener("click", () => {
        if (window.confirm("切换商品类型将作废当前草案并要求重新生成，是否继续？")) {
          withRefresh(() => runReviewAction("set_product_type", { product_type: select.value }));
        }
      });
      typeRow.append(select, el("div", { class: "button-row" }, [apply]));
      body.append(typeRow);
    }

    const sections = pick(proposal, "fields", []);
    if (!Array.isArray(sections) || !sections.length) {
      body.append(el("div", { class: "empty-state", text: "暂无内容草稿，请先生成审核稿。" }));
      return;
    }
    sections.forEach((sec) => {
      const box = el("div", { class: "content-section" });
      box.append(el("h3", { text: pick(sec, "label_zh", pick(sec, "section", "内容区")) }));
      (sec.fields || []).forEach((f) => box.append(fieldRow(f)));
      body.append(box);
    });
  }

  function fieldRow(field) {
    const box = el("div", { class: "field-row", "data-field": pick(field, "key", "") });
    const top = el("div", { class: "field-top" }, [
      el("span", { class: "field-name", text: pick(field, "label_zh", pick(field, "name", "字段")) }),
    ]);
    const tags = [];
    const conf = pick(field, "confidence");
    if (conf) {
      const cls = conf === "high" ? "conf-high" : conf === "low" ? "conf-low" : "conf-mid";
      const zh = { high: "置信度高", mid: "置信度中", low: "置信度低" }[conf] || "置信度中";
      tags.push(el("span", { class: "tag " + cls, text: zh }));
    }
    if (pick(field, "warning")) {
      tags.push(el("span", { class: "tag tag-warning", text: pick(field, "warning") }));
    }
    if (pick(field, "edited")) {
      tags.push(el("span", { class: "tag tag-edited", text: "已人工修改" }));
    }
    top.append(el("span", { class: "field-tags" }, tags));
    box.append(top);
    if (pick(field, "explain")) box.append(el("p", { class: "field-explain", text: pick(field, "explain") }));
    if (pick(field, "basis")) box.append(el("p", { class: "field-basis", text: "依据：" + pick(field, "basis") }));

    const input = el("input", { type: "text", value: pick(field, "value", ""), disabled: !canWrite });
    input.addEventListener("change", () => {
      if (!canWrite) return;
      const key = pick(field, "key");
      const value = input.value;
      withRefresh(() => runReviewAction("update_field", { key, value }));
    });
    box.append(input);
    return box;
  }

  function renderCheckPanel(body) {
    const review = pick(session, "review") || pick(session, "validation") || {};
    const errors = review.errors || [];
    const warnings = review.warnings || [];
    const stats = review.stats || {};
    const pct = pick(stats, "required_completion", errors.length ? 0 : warnings.length ? 60 : 100);

    body.append(el("div", { class: "summary-strip" }, [
      chip(`Style ${pick(stats, "style_count", "—")}`),
      chip(`变体 ${pick(stats, "variant_count", "—")}`),
      chip(`素材 ${pick(stats, "media_count", "—")}`),
      chip(`初始主图版本 ${pick(stats, "main_image_version", "—")}`),
      chip(`必填完成度 ${pct}%`),
    ]));

    const lists = el("div", { class: "check-lists" });
    lists.append(
      el("div", { class: "check-col" }, [
        el("h3", { text: "错误（Error）" }),
        issueList(errors, "error"),
      ]),
      el("div", { class: "check-col" }, [
        el("h3", { text: "警告（Warning）" }),
        issueList(warnings, "warning"),
      ]),
    );
    body.append(lists);

    const gate = el("div", { class: "apply-gate" });
    if (errors.length) {
      gate.append(el("p", { class: "alert alert-error", text: "存在错误，暂不能入库，请先修正。" }));
    }
    if (!canWrite) {
      gate.append(el("p", { class: "muted", text: "只读角色：无法执行入库操作。" }));
      body.append(gate);
      return;
    }
    const warnConfirm = el("input", { type: "checkbox", id: "warn-confirm", disabled: !warnings.length });
    gate.append(
      el("div", { class: "checkbox-row" }, [
        warnConfirm,
        el("label", { for: "warn-confirm", text: warnings.length ? "我已了解上述警告并确认继续" : "无警告" }),
      ]),
    );
    const applyBtn = el("button", { class: "button button-primary write-action", type: "button", text: "确认并入库" });
    const gateError = errors.length > 0 || warnings.length > 0;
    applyBtn.disabled = gateError;
    warnConfirm.addEventListener("change", (e) => {
      applyBtn.disabled = errors.length > 0 || (warnings.length > 0 && !e.target.checked);
    });
    applyBtn.addEventListener("click", async () => {
      if (errors.length > 0) return;
      if (warnings.length > 0 && !warnConfirm.checked) return;
      announce(alert, "正在入库，请勿重复提交或关闭页面…");
      applyBtn.disabled = true;
      try {
        const data = await apiFetch(API.apply(sessionId), {
          method: "POST", idempotency: applyIdem, // 同一次提交复用同一幂等键
        });
        const target = pick(data, "location", pick(data, "url", pick(data, "product_url")));
        if (target) {
          window.location.assign(target); // 成功只按 API 返回地址跳转
          return;
        }
        announce(alert, "入库成功：已写入正式商品（未返回跳转地址，请到商品页查看）。");
      } catch (err) {
        showError(alert, err.message);
        applyBtn.disabled = false;
      }
    });
    gate.append(applyBtn);
    body.append(gate);
  }

  function chip(text) {
    return el("span", { class: "summary-chip", text });
  }
  function issueList(items, kind) {
    const ul = el("ul", { class: "issue-list" });
    if (!items || !items.length) {
      ul.append(el("li", { class: "issue-" + kind, text: kind === "error" ? "无错误" : "无警告" }));
      return ul;
    }
    items.forEach((it) => {
      ul.append(
        el("li", { class: "issue-" + kind }, [
          el("span", { class: "issue-glyph", "aria-hidden": "true", text: kind === "error" ? "✕" : "!" }),
          el("span", { text: pick(it, "message", "未分类提示") }),
        ]),
      );
    });
    return ul;
  }

  function aiStateClass(st) {
    return {
      idle: "st-idle", queued: "st-queued", preparing: "st-preparing",
      running: "st-running", validating: "st-validating",
      success: "st-success", failed: "st-failed", cancelled: "st-cancelled",
    }[st] || "st-running";
  }
  function aiBadgeClass(st) {
    if (st === "success") return "badge-success";
    if (st === "failed" || st === "cancelled") return "badge-error";
    if (AI_BUSY.has(st)) return "badge-running";
    return "badge-neutral";
  }
  function formatElapsed(secs) {
    secs = Math.max(0, Number(secs) || 0);
    if (secs < 60) return `${Math.floor(secs)} 秒`;
    const m = Math.floor(secs / 60);
    const s = Math.floor(secs % 60);
    return `${m} 分 ${s} 秒`;
  }

  async function runValidate() {
    try {
      const data = await apiFetch(API.validate(sessionId), { method: "POST" });
      session = Object.assign({}, session, { review: data });
      renderActive();
    } catch (err) {
      showError(alert, err.message);
    }
  }

  // 编辑锁提示（运行时锁定编辑并提供取消）
  const lock = el("div", { id: "edit-lock-note", class: "notice notice-readonly", hidden: true }, [
    el("p", { text: "AI 正在生成或校验输出：为保持一致，结构 / 内容编辑已临时锁定。可在右侧「取消生成」。" }),
  ]);
  const panels = document.getElementById("step-panels");
  if (panels) panels.prepend(lock);

  const startBtn = document.getElementById("ai-start");
  const cancelBtn = document.getElementById("ai-cancel");
  if (startBtn) startBtn.addEventListener("click", startGeneration);
  if (cancelBtn) cancelBtn.addEventListener("click", cancelGeneration);
  document.querySelectorAll("[data-goto]").forEach((b) => {
    b.addEventListener("click", () => switchStep(Number(b.getAttribute("data-goto"))));
  });

  switchStep(1);
  refresh().catch(() => {
    announce(summary, "会话载入失败");
    showError(alert, "无法载入会话资料，请刷新页面重试。");
  });
}

/* =====================================================================
 * 启动分派
 * ===================================================================== */
document.addEventListener("DOMContentLoaded", () => {
  if (document.getElementById("intake-new-form")) {
    initNewPage();
  } else if (document.getElementById("intake-steps")) {
    initSessionPage();
  }
});
