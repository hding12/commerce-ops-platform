/* Commerce Ops Platform · 商品入库前端模块（S3-04D；对接已合入 main 的 D1 API）。
 *
 * 职责边界（严格保持 allowlist，不改 pyproject/app.py/API）：
 *   - 只调用冻结 D1 API；把服务端投影（GET/写响应均返回完整 Session 投影）当作
 *     权威状态；刷新/写后从返回投影恢复，不把 DOM 当权威状态、不承载业务状态机、
 *     不模拟成功。
 *   - 所有写请求统一 expected_version：
 *       · 审核请求 { expected_version, action, params }（ReviewAction 白名单）；
 *       · VLM start { expected_version, product_type_key }（类型可省略，默认自动分类）；
 *       · cancel / validate { expected_version }；
 *       · apply { expected_version, warnings_confirmed }（同一生成版本复用同一
 *         幂等键，版本变化后更新）。
 *   - create_style/create_variant/split_variant 的新 id 由服务端注入；媒体操作必
 *     带 variant_id/media_id/role(hero|detail)/position；先选目标 Variant 再分配。
 *   - 创建 multipart：文本字段 description + 重复 files 字段；file_ref 由服务端按
 *     请求顺序生成（file-1..file-N）；客户端按响应 file_ref 数字序号恢复映射再对应
 *     本地 eligible 顺序，绝不按文件名匹配。创建响应只有 rejected（无 accepted /
 *     duplicates）时留在上传页显示逐文件中文原因并可再次提交，不跳转空会话。
 *   - GET 投影：version / status / natural_language / ai / proposal / media
 *     {assets:[{media_id,filename,mime_type,width,height,thumbnail_url}]} /
 *     diagnostics {errors,warnings 问题码} / product_types [{product_type_key,
 *     label_es}]。诊断为字符串问题码：以稳定码映射 + 安全兜底展示，不读取诊断对象
 *     的正文/message 字段。
 *   - 进入第 4 步不自动 POST validate；只由「重新校验」按钮执行（Viewer 导航零写
 *     请求）。首次载入选默认步，后续刷新/写后保持用户当前步骤。
 *   - VLM：DRAFT/REVIEW/NEEDS_REGENERATION 且未运行时可启动（失败/取消/成功的
 *     历史状态不隐藏重跑）；轮询遇瞬时 GET 失败只重试状态读取；不自动重试模型、
 *     不切模型。
 *   - Viewer（只读）服务端收敛写控件；错误 reason 只从 error.details.reason 读，
 *     用户可见文案只走中文白名单。
 *   - 无 CDN / 外部网络：只 fetch 同源相对路径。
 *
 * 顶层无 DOM 副作用：纯函数以 ``export`` 导出（Node 可导入做确定性测试）；浏览器
 * 初始化在文件末尾以 ``typeof document`` 守卫。
 */

/* ---------------------------------------------------------------------------
 * 常量（冻结 D1 API / ReviewAction 契约）
 * ------------------------------------------------------------------------- */

//: 不透明 token：`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`（session/style/variant/media/run）
export const OPAQUE_TOKEN_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
export const MIN_EDGE_PX = 800;
export const AUTO_CATEGORY_KEY = "ai-unclassified";
export const IMAGE_MIME_TYPES = Object.freeze(["image/jpeg", "image/png", "image/webp"]);

export const API = {
  sessions: "/api/v1/intake/sessions",
  session: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}`,
  aiRuns: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/ai-runs`,
  aiCancel: (id, runId) =>
    `/api/v1/intake/sessions/${encodeURIComponent(id)}/ai-runs/${encodeURIComponent(runId)}/cancel`,
  review: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/review/actions`,
  validate: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/validate`,
  recoveryReview: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/recover-review`,
  apply: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/apply`,
  mediaUpload: (id) => `/api/v1/intake/sessions/${encodeURIComponent(id)}/media`,
};

export const REVIEW_ACTIONS = Object.freeze([
  "recover_proposal",
  "create_manual_proposal",
  "edit_product_name",
  "edit_product_key_candidate",
  "edit_initial_hero_version_name",
  "edit_field",
  "create_style",
  "rename_style",
  "delete_style",
  "create_variant",
  "rename_variant",
  "delete_variant",
  "move_variant",
  "merge_variants",
  "split_variant",
  "assign_media",
  "assign_detail_media_batch",
  "unassign_media",
  "reorder_media",
  "reorder_unused_media",
  "switch_product_type",
  "edit_variant_color",
  "edit_variant_size",
  "auto_repair_fields",
  "resolve_field",
]);

//: VLM 运行状态（data.ai.status，D1 投影）→ 中文。
export const AI_STATES = Object.freeze({
  idle: "未开始",
  running: "分析中",
  success: "成功",
  failed: "失败",
  cancelled: "已取消",
  manual: "人工审核",
});
export const AI_ERROR_ZH = Object.freeze({
  invalid_type: "模型返回内容存在字段类型错误，输入已保留。可选择「继续人工填写」修复，或重新生成。",
  proposal_mapping_failed: "模型内容未通过商品结构或图片分配校验，输入已保留。请检查变体与图片说明后重新生成。",
  provider_transport_error: "模型服务连接失败，输入已保留，请稍后重试。",
  provider_http_400: "模型请求参数不被服务端接受（HTTP 400），请检查模型配置后重试。",
  provider_http_401: "模型服务凭证被拒绝（HTTP 401），请联系管理员检查凭证。",
  provider_http_402: "模型服务额度不足，或声明的最大输出 Token 超出当前额度可承担范围（HTTP 402）。",
  provider_http_403: "模型服务拒绝当前请求（HTTP 403），请联系管理员检查账号权限。",
  provider_http_404: "模型或接口不存在（HTTP 404），请联系管理员检查模型配置。",
  provider_http_408: "模型服务处理超时（HTTP 408），请稍后重试。",
  provider_http_413: "提交给模型的图片或请求内容过大（HTTP 413），请减少图片后重试。",
  provider_http_422: "模型请求参数不被服务端接受（HTTP 422），请检查模型配置后重试。",
  provider_http_429: "模型服务请求过于频繁（HTTP 429），请稍后重试。",
  provider_http_500: "模型服务发生内部错误（HTTP 500），请稍后重试。",
  provider_http_502: "模型上游网关异常（HTTP 502），请稍后重试。",
  provider_http_503: "模型服务暂时不可用（HTTP 503），请稍后重试。",
  provider_http_504: "模型上游网关超时（HTTP 504），请稍后重试。",
});
//: 会话处于运行中（可取消、需轮询、锁定编辑）。
const SESSION_RUNNING = new Set(["ai_running"]);
//: 可启动 VLM 生成的会话状态（DRAFT/REVIEW/NEEDS_REGENERATION）。
export const AI_STARTABLE_STATUSES = Object.freeze(["draft", "review", "needs_regeneration"]);

//: 确定性媒体门禁问题码 → 中文（UploadIssueCode）。
export const ISSUE_ZH = Object.freeze({
  empty: "文件为空",
  decode_failed: "无法作为受支持图片解码",
  format_unsupported: "格式不受支持（仅 JPEG / PNG / WebP）",
  orientation_invalid: "仅采用方图或竖图",
  dimensions_too_small: "最短边不足 800px",
  too_large: "文件超过大小上限",
  batch_too_large: "本批文件总大小超过上限",
  too_many_files: "文件数量超过上限",
  processing_failed: "文件处理失败",
});

//: Proposal 级诊断问题码 → 中文（稳定码映射；未知码安全兜底）。
//: ``product_type_not_registered`` 是确定性校验（Proposal 的
//: product_type_key/adapter_version 无精确 Definition）产生的 error，进入
//: ``session.diagnostics.errors`` 并阻止 Apply（compile 的 errors 门禁）；
//: ``generic_missing_facts`` 是通用兼容类目（历史类目 / ``ai-unclassified``）
//: 商品事实字段缺失产生的 **warning**：只提醒补充未知信息，**不**阻断 Apply。
//: 这里只做通用展示，不新增/假定任何具体品类，也不把候选伪装成已登记类型。
export const DIAGNOSTICS_ZH = Object.freeze({
  variant_missing_hero_media: "存在变体未分配主图",
  variant_missing_detail_media: "存在变体未分配详情图",
  media_hero_missing: "存在变体未分配主图",
  media_hero_duplicate: "一个变体不能分配多张主图",
  media_insufficient_details: "详情图数量不足，请到商品结构补齐图片后再入库",
  media_missing_evidence: "媒体证据不完整，请重新检查媒体分配",
  media_unknown_variant: "媒体绑定到不存在的变体",
  media_duplicate_evidence: "同一变体的媒体证据重复",
  media_decode_failed: "有图片无法解码",
  media_missing_metadata: "有图片缺少必要尺寸信息",
  media_invalid_format: "有图片格式不受支持",
  media_too_small: "图片尺寸不足，未达到该品类最低要求",
  media_not_square: "有图片不是方图",
  media_landscape: "有图片为横图",
  product_type_not_registered: "该品类缺少已登记的 Product Type Adapter（待补适配器），Apply 将被阻止；请补齐适配器后再重新生成。",
  generic_missing_facts: "通用兼容类目仍有商品事实字段缺失；缺失项已按未知处理，可补充后重新生成，不阻断入库。",
  sku_preflight_duplicate: "SKU 特征无法区分，请到「商品内容」确认真实颜色/尺码；若确为重复变体，到「商品结构」人工合并。",
});
export const DIAGNOSTICS_FALLBACK = "存在校验未通过项";

const ERROR_TEXT = Object.freeze({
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
});
const ERROR_REASON_TEXT = Object.freeze({
  maintenance_read_only: "系统当前处于只读维护状态，请管理员启用写入后重试",
  source_not_applying: "当前会话尚未进入待恢复状态，请等待恢复检查",
  source_session_missing: "未找到待恢复的失败入库会话",
  source_session_changed: "失败入库状态已变化，请重新读取会话状态",
  missing_apply_identity: "失败入库缺少恢复身份，当前记录仍待恢复检查",
  missing_source_apply_checkpoint: "失败入库缺少完整恢复检查点，暂不能创建返审会话",
  missing_mutation_journal: "失败入库缺少变更记录，暂不能创建返审会话",
  mutation_not_needs_review: "当前失败入库仍待恢复检查，暂不能创建返审会话",
  mutation_checkpoint_mismatch: "失败入库恢复检查点不一致，暂不能创建返审会话",
  missing_mutation_intent: "失败入库缺少变更意图，暂不能创建返审会话",
  missing_product_apply_intent: "失败入库缺少商品入库意图，暂不能创建返审会话",
  invalid_product_apply_intent: "失败入库意图无效，暂不能创建返审会话",
  missing_initial_hero_intent: "失败入库缺少主图意图，暂不能创建返审会话",
  invalid_initial_hero_intent: "失败入库主图意图无效，暂不能创建返审会话",
  corrupt_stored_record: "失败入库恢复记录损坏，暂不能创建返审会话",
  storage_failure: "失败入库恢复存储不可用，请稍后重试",
  schema_not_initialized: "失败入库恢复存储尚未初始化，请联系管理员",
  formal_apply_side_effect_detected: "当前入库状态仍需恢复检查，暂不能创建返审会话",
  child_association_mismatch: "返审会话关联不一致，暂不能继续操作",
  missing_recovery_audit: "返审记录不完整，暂不能继续操作",
});

/* ---------------------------------------------------------------------------
 * 纯函数（导出，Node 可确定性测试）
 * ------------------------------------------------------------------------- */

export function isOpaqueToken(value) {
  return typeof value === "string" && OPAQUE_TOKEN_RE.test(value);
}

export function appliedProductUrl(productKey) {
  return isOpaqueToken(productKey) ? `/products/${encodeURIComponent(productKey)}` : "";
}

export function recoverySourceUrl(sessionId) {
  return isOpaqueToken(sessionId) ? `/intake/${encodeURIComponent(sessionId)}` : "";
}

/** 可选的渠道发布入口；入库完成默认进入商品详情。 */
export function channelPlanUrl(productKey) {
  if (!isOpaqueToken(productKey)) return "";
  return `/channel/plans/new?product_key=${encodeURIComponent(productKey)}`;
}

//: 最短边不足：width<800 OR height<800（方图/竖图均适用）。
export function shortEdgeTooSmall(width, height, threshold = MIN_EDGE_PX) {
  const w = Number(width);
  const h = Number(height);
  if (!Number.isFinite(w) || !Number.isFinite(h)) return false;
  return w < threshold || h < threshold;
}

//: 客户端图片规格门禁：允许方图或竖图，竖图必须满足 height > width，且最短边至少 800px。
//: decoded 必须由浏览器 Image 成功读取；尺寸缺失时 fail-closed 归为解码失败。
export function imageValidationIssues(facts = {}) {
  const issues = [];
  const mimeType = facts && typeof facts.mimeType === "string" ? facts.mimeType : "";
  if (!IMAGE_MIME_TYPES.includes(mimeType)) {
    issues.push("format_unsupported");
    return issues;
  }

  const decoded = Boolean(facts && facts.decoded === true);
  const width = Number(facts && facts.width);
  const height = Number(facts && facts.height);
  if (!decoded || !Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
    issues.push("decode_failed");
    return issues;
  }
  if (shortEdgeTooSmall(width, height)) issues.push("dimensions_too_small");
  if (width > height) issues.push("orientation_invalid");
  return issues;
}

//: 提交门禁：描述、至少一张图片、图片校验完成且整批无错误均为必需条件。
export function canEnableSubmit(
  hasDescription,
  selectedFileCount,
  validationPendingCount = 0,
  invalidFileCount = 0,
) {
  return Boolean(hasDescription)
    && Number(selectedFileCount) > 0
    && Number(validationPendingCount) === 0
    && Number(invalidFileCount) === 0;
}

//: 只有所有记录都已完成且通过校验时，图片批次才可提交。
export function allImagesValid(records) {
  return Array.isArray(records)
    && records.length > 0
    && records.every((record) => (
      record
      && record.status === "passed"
      && Array.isArray(record.issues)
      && record.issues.length === 0
    ));
}

export function uploadIssueZh(code) {
  return Object.prototype.hasOwnProperty.call(ISSUE_ZH, code)
    ? ISSUE_ZH[code]
    : "该项未通过入库门禁";
}

//: 追加详情图拒绝项 → 可直接给用户看的逐文件原因（不回显路径/正文）。
//: file-N 是服务端按本次请求顺序分配的引用，因此优先使用本地文件名，
//: 即使浏览器没有保留文件对象也能回退到“第 N 张图片”。
export function uploadRejectionSummary(rejected, files) {
  const picked = Array.isArray(files) ? files : [];
  const rows = [];
  for (const item of Array.isArray(rejected) ? rejected : []) {
    if (!item || typeof item !== "object") continue;
    const index = fileRefIndex(item.file_ref);
    const file = index != null && picked[index - 1] ? picked[index - 1] : null;
    const name = file && typeof file.name === "string" && file.name
      ? file.name
      : (index != null ? `第 ${index} 张图片` : "图片");
    const issues = Array.isArray(item.issues)
      ? item.issues.map(uploadIssueZh).filter(Boolean)
      : [];
    rows.push(`${name}：${issues.length ? issues.join("；") : "该项未通过入库门禁"}`);
  }
  return rows.join("；");
}

export function diagnosticsZh(code) {
  if (typeof code === "string" && Object.prototype.hasOwnProperty.call(DIAGNOSTICS_ZH, code)) {
    return DIAGNOSTICS_ZH[code];
  }
  return DIAGNOSTICS_FALLBACK;
}

/** 只把服务端当前投影中的缺图诊断作为结构导航标记来源。 */
export function missingMediaStructureIssues(diagnostics) {
  const issues = diagnostics && Array.isArray(diagnostics.structure_issues)
    ? diagnostics.structure_issues : [];
  const seen = new Set();
  return issues.filter((issue) => {
    if (!issue || typeof issue !== "object") return false;
    if (!["variant_missing_hero_media", "variant_missing_detail_media"].includes(issue.code)) return false;
    if (!isOpaqueToken(issue.variant_id) || !isOpaqueToken(issue.style_id)) return false;
    const key = `${issue.variant_id}:${issue.code}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  }).map((issue) => ({
    code: issue.code,
    style_id: issue.style_id,
    variant_id: issue.variant_id,
    role: issue.code === "variant_missing_hero_media" ? "hero" : "detail",
  }));
}

/** 重复 SKU 诊断：只用稳定 variant_id 查找审核稿中的展示名。 */
export function skuPreflightIssueText(diagnostic, variants = []) {
  const rows = Array.isArray(variants) ? variants : [];
  const byId = new Map();
  for (const variant of rows) {
    if (!variant || typeof variant !== "object") continue;
    const id = variant.variant_id;
    if (typeof id !== "string" || !id || byId.has(id)) continue;
    const name = typeof variant.review_name === "string" && variant.review_name
      ? variant.review_name
      : id;
    byId.set(id, name);
  }
  const ids = diagnostic && Array.isArray(diagnostic.variant_ids)
    ? diagnostic.variant_ids
    : [];
  const names = ids
    .filter((id) => typeof id === "string" && id)
    .map((id) => byId.get(id) || id);
  const prefix = names.length
    ? `SKU 特征无法区分：${names.join("、")}。`
    : "SKU 特征无法区分。";
  return `${prefix}请到「商品内容」确认真实颜色/尺码；若确为重复变体，到「商品结构」人工合并。`;
}

/** APPLYING 期间服务端拒绝重提交时，保留“已保存、仍在处理”的用户语义。 */
export function applyErrorText(status, message) {
  if (status !== "applying") return message;
  const detail = typeof message === "string" ? message.trim() : "";
  return detail && detail !== "资料已保存，入库尚未完成"
    ? `资料已保存，入库尚未完成；${detail}`
    : "资料已保存，入库尚未完成";
}

//: Apply 期 ValidationFailedError.details.fields 的安全中文摘要。
//: 只读取固定 code 白名单，不回显 field/path/message 等服务端动态内容。
export function validationFieldsText(payload) {
  const fields = payload && payload.error && payload.error.details
    ? payload.error.details.fields
    : null;
  if (!Array.isArray(fields)) return "";
  const texts = [];
  for (const item of fields) {
    if (!item || typeof item !== "object") continue;
    const text = diagnosticsZh(item.code);
    if (text === DIAGNOSTICS_FALLBACK) continue;
    if (!texts.includes(text)) texts.push(text);
  }
  return texts.join("；");
}

export function aiStatusZh(status) {
  return Object.prototype.hasOwnProperty.call(AI_STATES, status)
    ? AI_STATES[status]
    : "进行中";
}

const AI_FIELD_LABELS = Object.freeze({
  name_es:"名称", product_key_candidate:"商品标识候选", initial_hero_version_name:"首版主图名称",
  product_type_candidate:"品类候选", product_type_candidate_label_es:"品类名称", product_type_confidence:"品类可信度", product_type_reason:"品类依据",
  styles:"款式", variants:"变体", product_fields:"商品属性", fields:"属性", field_key:"属性标识", value:"属性值",
  style_id:"款式标识", variant_id:"变体标识", review_name:"变体名称", color:"颜色", size:"尺码",
  label_zh:"中文标签", explanation_zh:"说明", confidence:"可信度", evidence:"依据", evidence_type:"依据类型", source_id:"依据来源", summary_zh:"依据说明",
  hero_media_ids:"主图分配", detail_media_ids:"详情图分配", unused_media_ids:"未采用图片", warning_codes:"警告标识",
});
function aiFieldIssue(code, prefix) {
  if(typeof code!=="string" || code.length>200 || !code.startsWith(prefix+".")) return null;
  const [reason,...parts]=code.slice(prefix.length+1).split(".");
  if(!parts.length || parts.some(p=>!Object.hasOwn(AI_FIELD_LABELS,p) && !/^[0-9]+$/.test(p))) return null;
  const label=parts.map(p=>Object.hasOwn(AI_FIELD_LABELS,p)?AI_FIELD_LABELS[p]:`第${Number(p)+1}项`).join(" · ");
  return {reason,label};
}
export function aiNormalizationMessage(warnings) {
  const issues=(Array.isArray(warnings)?warnings:[]).map(c=>aiFieldIssue(c,"field_warning")).filter(Boolean);
  const changed=[...new Set(issues.filter(i=>["normalized_default","normalized_candidate"].includes(i.reason)).map(i=>i.label))];
  const optional=issues.some(i=>i.reason==="normalized_optional_empty");
  return [changed.length?`系统已补齐${changed.join("、")}，请在审核稿中核对。`:"",optional?"可选空字段已按未填写处理。":""].filter(Boolean).join(" ");
}
export function aiFailureMessage(errors) {
  const codes = Array.isArray(errors) ? errors : [];
  const reasons={invalid_type:"类型不符合要求",missing_required_field:"必填项缺失",invalid_enum:"不在允许值范围",value_not_allowed:"不在允许值范围",empty:"不能为空",invalid_token:"格式不符合要求",required:"必填项缺失",invalid_value:"值不符合要求"};
  const details=[...new Set(codes.map(c=>aiFieldIssue(c,"field_error")).filter(Boolean).map(i=>`${i.label}：${reasons[i.reason] || "不符合字段规则"}`))];
  if(details.length) return `模型返回内容未通过校验：${details.slice(0,3).join("；")}${details.length>3?`；另有 ${details.length-3} 项`:""}。输入已保留，可选择「继续人工填写」修复，或重新生成。`;
  const httpCode = codes.find(code => typeof code === "string" && /^provider_http_[0-9]{3}$/.test(code) && Object.prototype.hasOwnProperty.call(AI_ERROR_ZH, code));
  if (httpCode) return AI_ERROR_ZH[httpCode];
  for (const code of codes) {
    if (typeof code === "string" && Object.prototype.hasOwnProperty.call(AI_ERROR_ZH, code)) {
      return AI_ERROR_ZH[code];
    }
    const match = typeof code === "string" ? /^provider_http_(\d{3})$/.exec(code) : null;
    if (match) return `模型服务请求失败（HTTP ${match[1]}），请稍后重试或联系管理员。`;
  }
  return "上一次生成失败，未生成可用审核稿。可重新生成（不会自动重试或换模型）。";
}

//: 会话状态是否允许启动 VLM（DRAFT / REVIEW / NEEDS_REGENERATION）。
export function aiStartable(status) {
  return AI_STARTABLE_STATUSES.indexOf(status) !== -1;
}

//: 编辑锁：enabled=是否处于可编辑（非 VLM 运行）。只读角色永远不被前端解锁。
export function editAllowed(canWrite, enabled) {
  return Boolean(canWrite) && Boolean(enabled);
}

//: 编辑锁提示只在 canWrite 且编辑被锁定（VLM 运行中）时显示。
export function lockNoteVisible(canWrite, enabled) {
  return Boolean(canWrite) && !Boolean(enabled);
}

//: 权限锁只能增加 disabled；业务门禁通过显式 data-business-disabled 标记保留。
//: 单独导出以便用最小 DOM 桩覆盖实际 disabled 结果。
export function applyEditPermission(node, allowed) {
  if (!node || typeof node.getAttribute !== "function") return;
  node.disabled = !allowed || node.getAttribute("data-business-disabled") === "1";
}

//: product_types 公开面 [{product_type_key,label_es}] → 下拉项 {value,label}。
//: 第二个参数可传 category_catalog，将历史已登记类目补进内容页；这些类目
//: 在服务端以兼容 Adapter 版本接收，未正式映射时在文案中明确标注待补。
export function productTypeOptions(items, catalog) {
  const result = [];
  const seen = new Set();
  for (const o of items || []) {
    if (!o || typeof o !== "object") continue;
    const key = o.product_type_key;
    if (typeof key !== "string" || !key || seen.has(key)) continue;
    seen.add(key);
    result.push({ value: key, label: typeof o.label_es === "string" && o.label_es ? o.label_es : key });
  }
  for (const row of Array.isArray(catalog) ? catalog : []) {
    if (!row || typeof row !== "object") continue;
    const key = row.key;
    if (typeof key !== "string" || !key || seen.has(key)) continue;
    seen.add(key);
    const label = typeof row.label_es === "string" && row.label_es
      ? row.label_es
      : (typeof row.label_zh === "string" && row.label_zh ? row.label_zh : key);
    result.push({
      value: key,
      label: row.adapter_available === false ? `${label}（待补适配器）` : label,
    });
  }
  return result;
}

//: Step1 VLM 候选：[catalog key] → 中文 / 西语标签 + machine token。
export function categoryCandidateText(candidate, catalog) {
  if (typeof candidate !== "string" || !candidate.trim()) return "";
  const key = candidate.trim();
  const rows = Array.isArray(catalog) ? catalog : [];
  const row = rows.find((item) => item && item.key === key);
  if (!row) return key;
  const zh = typeof row.label_zh === "string" && row.label_zh ? row.label_zh : "";
  const es = typeof row.label_es === "string" && row.label_es ? row.label_es : "";
  const labels = [zh, es].filter(Boolean).join(" / ");
  return labels ? `${labels} (${key})` : key;
}

//: VLM 初始品类候选只读文案：[candidate, label] → "西语标签 (machine_token)"。
// 候选只是 LLM 识别结果（通用兼容适配器场景），**不是**正式 Product Type，
// **不是**渠道 category ID；无候选 → 空串（不渲染只读行）。
export function productTypeCandidateText(candidate, label) {
  if (typeof candidate !== "string" || !candidate.trim()) return "";
  const key = candidate.trim();
  if (typeof label === "string" && label.trim()) return `${label.trim()} (${key})`;
  return key;
}

export function productTypeConfidenceText(value) {
  return ({ high: "高", medium: "中", low: "低" })[value] || "未提供";
}

export function productTypeMatchStatusText(value) {
  return ({ matched: "已匹配", manual: "人工确认", unknown: "未知", ambiguous: "存在歧义" })[value] || "未提供";
}

//: D1 file_ref 冻结为 file-N（1-based，服务端按请求顺序生成）。
export function fileRefIndex(fileRef) {
  if (typeof fileRef !== "string") return null;
  const m = /^file-([1-9][0-9]*)$/.exec(fileRef);
  return m ? Number(m[1]) : null;
}

//: 创建成功映射：把 accepted/duplicates/rejected 的条目按响应 file_ref 的数字序号
//: 恢复原提交顺序，再对应本地 rowKeys（eligible 顺序）。重复文件名不参与匹配；
//: 条目缺失/解析失败的位置保持 pending。warnings 命中已通过媒体 → 标警告。
export function createOutcomeMap(rowKeys, filesOut) {
  filesOut = filesOut || {};
  const entries = [];
  const push = (list, status, mediaField, issuesKey) => {
    for (const item of list || []) {
      if (!item || typeof item !== "object") continue;
      entries.push({
        file_ref: item.file_ref,
        status,
        media_id: mediaField && item[mediaField] != null ? item[mediaField] : null,
        reason: issuesKey
          ? (item[issuesKey] || []).map(uploadIssueZh).filter(Boolean).join("；")
          : "",
      });
    }
  };
  push(filesOut.accepted, "passed", "media_id", null);
  push(filesOut.duplicates, "duplicate", "media_id", null);
  push(filesOut.rejected, "rejected", null, "issues");

  const warned = new Set();
  for (const w of filesOut.warnings || []) {
    if (!w) continue;
    if (typeof w.left_media_id === "string") warned.add(w.left_media_id);
    if (typeof w.right_media_id === "string") warned.add(w.right_media_id);
  }

  const byPos = new Array(rowKeys.length).fill(null);
  const stray = [];
  for (const entry of entries) {
    const idx = fileRefIndex(entry.file_ref);
    if (idx != null && idx >= 1 && idx <= rowKeys.length && !byPos[idx - 1]) {
      byPos[idx - 1] = entry;
    } else {
      stray.push(entry);
    }
  }
  for (const entry of stray) {
    const emptyAt = byPos.findIndex((v) => v === null);
    if (emptyAt === -1) break;
    byPos[emptyAt] = entry;
  }

  const result = {};
  rowKeys.forEach((key, index) => {
    const raw = byPos[index];
    if (!raw) {
      result[key] = { status: "pending", reason: "", media_id: null };
      return;
    }
    let out = { status: raw.status, media_id: raw.media_id, reason: raw.reason };
    if (out.status === "passed" && out.media_id != null && warned.has(out.media_id)) {
      out = { status: "warning", media_id: out.media_id, reason: "与相似图片接近，请注意核对" };
    }
    result[key] = out;
  });
  return result;
}

//: 创建响应「全部被拒」判定：无 accepted / duplicates，且 rejected 非空。
// 该情形不跳转到空 media 会话，留在上传页显示逐文件中文拒绝原因。
// 纯文本创建（三个列表均空）与部分通过（有 accepted/duplicates）返回 false。
export function allUploadsRejected(filesOut) {
  const files = filesOut && typeof filesOut === "object" ? filesOut : {};
  const accepted = Array.isArray(files.accepted) ? files.accepted : [];
  const duplicates = Array.isArray(files.duplicates) ? files.duplicates : [];
  const rejected = Array.isArray(files.rejected) ? files.rejected : [];
  return accepted.length === 0 && duplicates.length === 0 && rejected.length > 0;
}

export function reasonFromError(payload) {
  if (payload && payload.error && payload.error.details) {
    return payload.error.details.reason || null;
  }
  return null;
}

//: 用户可见文案只经中文白名单；绝不显示服务端动态正文。
export function safeErrorText(payload) {
  if (payload && payload.error) {
    const fieldText = validationFieldsText(payload);
    if (fieldText) return fieldText;
    const reason = reasonFromError(payload);
    if (reason && Object.prototype.hasOwnProperty.call(ERROR_REASON_TEXT, reason)) {
      return ERROR_REASON_TEXT[reason];
    }
    const code = payload.error.code;
    if (code && Object.prototype.hasOwnProperty.call(ERROR_TEXT, code)) {
      return ERROR_TEXT[code];
    }
  }
  return "操作未完成，请稍后重试";
}

//: Apply 前校验后的纯决策：不允许非投影响应继续沿用旧 version。
export function applyValidationDecision({
  status,
  projection,
  priorWarnings = [],
  nextErrors = [],
  nextWarnings = [],
} = {}) {
  if (status !== "review") return "continue";
  if (!projection) return "refresh";
  if (Array.isArray(nextErrors) && nextErrors.length) return "blocked";
  const previous = Array.isArray(priorWarnings) ? priorWarnings : [];
  const current = Array.isArray(nextWarnings) ? nextWarnings : [];
  if (current.some((code) => !previous.includes(code))) return "blocked";
  return "continue";
}

export function isReviewAction(action) {
  return REVIEW_ACTIONS.indexOf(action) !== -1;
}

export function reviewRequestBody(version, action, params) {
  return { expected_version: version, action, params: params || {} };
}
export function aiStartBody(version, productTypeKey) {
  return { expected_version: version, product_type_key: productTypeKey };
}
export function aiCancelBody(version) {
  return { expected_version: version };
}
export function validateBody(version) {
  return { expected_version: version };
}
export function applyBody(version, warningsConfirmed) {
  return { expected_version: version, warnings_confirmed: Boolean(warningsConfirmed) };
}

export function parseValueJson(text) {
  if (typeof text !== "string") return null;
  try {
    const value = JSON.parse(text);
    return value && typeof value === "object" && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}
function singleScalarKey(obj) {
  const keys = Object.keys(obj);
  if (keys.length !== 1) return null;
  const v = obj[keys[0]];
  return v != null && !Array.isArray(v) && typeof v !== "object" ? keys[0] : null;
}

//: 字段展示文本：value_json 为 canonical JSON object 文本 → es / 单标量 / 原样 JSON。
export function fieldDisplayText(field) {
  const obj = parseValueJson(field && field.value_json);
  if (obj == null) return "";
  if (obj.state === "unset" || obj.state === "not_applicable") return "";
  if (obj.state === "value") {
    if (obj.value && typeof obj.value === "object" && typeof obj.value.value === "string" && obj.value.locale) return obj.value.value;
    if (obj.value != null && typeof obj.value !== "object") return String(obj.value);
    if (obj.value && typeof obj.value.code === "string") return obj.value.code;
  }
  if (typeof obj.es === "string") return obj.es;
  const key = singleScalarKey(obj);
  if (key != null) return String(obj[key]);
  try {
    return JSON.stringify(obj);
  } catch {
    return "";
  }
}

export function editFieldValueJson(originalValueJson, editedText) {
  const obj = parseValueJson(originalValueJson);
  if (obj == null) return originalValueJson;
  if (obj.state === "value" && obj.value && typeof obj.value === "object" && obj.value.locale && typeof obj.value.value === "string") {
    obj.value.value = editedText;
  } else if (typeof obj.es === "string") {
    obj.es = editedText;
  } else {
    const key = singleScalarKey(obj);
    if (key != null) obj[key] = editedText;
    else obj.es = editedText;
  }
  try {
    return JSON.stringify(obj);
  } catch {
    return originalValueJson;
  }
}

export const DIMENSION_CODE_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
//: 维度 code（内部标识）规则：非空且不含任何空白（含空格），仅字母 / 数字 / . _ -
//: （与服务端 token 校验一致，避免把含空格/非法字符值送入请求）。
export function dimensionCodeValid(code) {
  return typeof code === "string" && DIMENSION_CODE_RE.test(code);
}
export function dimensionLabelValid(label) {
  return typeof label === "string" && label.trim().length > 0;
}
//: 受控值展示文本（西语为主）：label_es (code)。
export function controlledValueText(cv) {
  if (!cv || typeof cv !== "object") return "";
  const parts = [];
  if (typeof cv.label_es === "string" && cv.label_es) parts.push(cv.label_es);
  if (typeof cv.code === "string" && cv.code) parts.push(`(${cv.code})`);
  return parts.join(" ");
}
export const DIMENSION_CONF_ZH = Object.freeze({ high: "置信度高", medium: "置信度中", low: "置信度低" });
//: 维度审计中文说明（来源展示，Viewer/Editor 均适用）：VLM 原建议 + 依据(summary_zh)
//: + 置信度 / 警告 / 已人工修改。只读投影稳定码/中文白名单，绝不输出 raw/路径正文。
export function dimensionAuditText(dim) {
  dim = dim || {};
  const parts = [];
  const orig = dim.original_ai_value;
  if (orig && typeof orig === "object" && (orig.label_es || orig.code)) {
    parts.push("VLM 原建议：" + controlledValueText(orig));
  }
  if (Array.isArray(dim.evidence)) {
    const ev = dim.evidence
      .map((e) => (e && typeof e.summary_zh === "string" ? e.summary_zh : ""))
      .filter(Boolean);
    if (ev.length) parts.push("依据：" + ev.join("；"));
  }
  if (dim.confidence && DIMENSION_CONF_ZH[dim.confidence]) parts.push(DIMENSION_CONF_ZH[dim.confidence]);
  if (Array.isArray(dim.warning_codes) && dim.warning_codes.length) parts.push("存在警告");
  if (dim.manually_edited) parts.push("已人工修改");
  return parts.join(" · ");
}
//: 维度归一化：仅接受非 null、非数组的普通对象；否则（整维为 D1 合法 null 或缺失 /
//: 异常）用空对象，避免对 null 取属性抛 TypeError。
export function asDimension(dim) {
  return dim && typeof dim === "object" && !Array.isArray(dim) ? dim : {};
}
//: 只读展示的当前值文本：无有效 current（整维 null 或 current:null → 不适用）。
export function dimensionCurrentText(dim) {
  dim = asDimension(dim);
  const cur = dim.current && typeof dim.current === "object" && !Array.isArray(dim.current) ? dim.current : null;
  return cur ? controlledValueText(cur) : "不适用";
}
//: Editor 人工修正初值：整维 null / current:null 视为不适用（notApplicable=true），
//: code/label_es 置空（可正常构造编辑控件，不抛异常）。
export function dimensionEditorDefaults(dim) {
  dim = asDimension(dim);
  const cur = dim.current && typeof dim.current === "object" && !Array.isArray(dim.current) ? dim.current : null;
  if (!cur) return { code: "", labelEs: "", notApplicable: true };
  return {
    code: typeof cur.code === "string" ? cur.code : "",
    labelEs: typeof cur.label_es === "string" ? cur.label_es : "",
    notApplicable: false,
  };
}

//: 审核动作 → params（ReviewAction 参数契约；新 id 由服务端注入）。
export function reviewActionParams(action, args) {
  args = args || {};
  switch (action) {
    case "recover_proposal":
      return {};
    case "create_manual_proposal":
      return { name_es: args.name_es, product_key_candidate: args.product_key_candidate, style_name: args.style_name, variant_name: args.variant_name, product_type_key: args.product_type_key };
    case "edit_product_name":
      return { name_es: args.name_es };
    case "edit_product_key_candidate":
      return { product_key_candidate: args.product_key_candidate };
    case "edit_initial_hero_version_name":
      return { initial_hero_version_name: args.initial_hero_version_name };
    case "edit_field":
      return scopeFieldParams(args);
    case "create_style":
      return { name_es: args.name_es };
    case "rename_style":
      return { style_id: args.style_id, name_es: args.name_es };
    case "delete_style":
      return { style_id: args.style_id };
    case "create_variant":
      return { style_id: args.style_id, review_name: args.review_name, ...(args.media_ids ? { media_ids: args.media_ids } : {}) };
    case "rename_variant":
      return { variant_id: args.variant_id, review_name: args.review_name };
    case "delete_variant":
      return { variant_id: args.variant_id };
    case "move_variant":
      return { variant_id: args.variant_id, to_style_id: args.to_style_id };
    case "merge_variants":
      return {
        target_variant_id: args.target_variant_id,
        source_variant_id: args.source_variant_id,
      };
    case "split_variant":
      return splitVariantParams(args);
    case "assign_media":
    case "unassign_media":
      return mediaBindParams(args);
    case "assign_detail_media_batch":
      if (!isOpaqueToken(args.media_id)) throw new Error("media id is invalid");
      if (!Array.isArray(args.variant_ids) || !args.variant_ids.length
        || args.variant_ids.some((id) => !isOpaqueToken(id))) {
        throw new Error("variant ids are invalid");
      }
      return { media_id: args.media_id, variant_ids: [...new Set(args.variant_ids)] };
    case "reorder_media":
      return { variant_id: args.variant_id, media_id: args.media_id, role: args.role, position: args.position };
    case "reorder_unused_media":
      return { media_id: args.media_id, position: args.position };
    case "switch_product_type":
      return { product_type_key: args.product_type_key };
    case "edit_variant_color":
    case "edit_variant_size":
      return editVariantDimensionParams(args);
    case "auto_repair_fields":
      return {};
    case "resolve_field":
      return resolveFieldParams(args);
    default:
      throw new Error("unknown review action");
  }
}

function resolveFieldParams(args) {
  const scope = args.source_scope;
  const action = args.action;
  if (!["product", "style", "variant"].includes(scope)) {
    throw new Error("field source scope is invalid");
  }
  if (!["map", "note", "ignore", "defer"].includes(action)) {
    throw new Error("field resolution action is invalid");
  }
  if (typeof args.source_field_key !== "string" || !args.source_field_key.trim()) {
    throw new Error("source field key is required");
  }
  const params = {
    source_scope: scope,
    source_field_key: args.source_field_key,
    action,
  };
  if (scope === "style") {
    if (!isOpaqueToken(args.source_style_id)) throw new Error("source style id is required");
    params.source_style_id = args.source_style_id;
    if (args.source_variant_id != null) {
      if (!isOpaqueToken(args.source_variant_id)) throw new Error("source variant id is invalid");
      params.source_variant_id = args.source_variant_id;
    }
  } else if (scope === "variant") {
    if (!isOpaqueToken(args.source_variant_id)) throw new Error("source variant id is required");
    params.source_variant_id = args.source_variant_id;
    if (args.source_style_id != null) {
      if (!isOpaqueToken(args.source_style_id)) throw new Error("source style id is invalid");
      params.source_style_id = args.source_style_id;
    }
  } else {
    if (args.source_style_id != null || args.source_variant_id != null) {
      throw new Error("product field source must not have style or variant id");
    }
  }
  if (action !== "map") return params;
  if (!["product", "style", "variant"].includes(args.target_scope)) {
    throw new Error("field target scope is required");
  }
  if (typeof args.target_field_key !== "string" || !args.target_field_key.trim()) {
    throw new Error("target field key is required");
  }
  params.target_scope = args.target_scope;
  params.target_field_key = args.target_field_key;
  if (args.target_scope === "style") {
    if (!isOpaqueToken(args.target_style_id)) throw new Error("target style id is required");
    params.target_style_id = args.target_style_id;
    if (args.target_variant_id != null) {
      if (!isOpaqueToken(args.target_variant_id)) throw new Error("target variant id is invalid");
      params.target_variant_id = args.target_variant_id;
    }
  } else if (args.target_scope === "variant") {
    if (!isOpaqueToken(args.target_variant_id)) throw new Error("target variant id is required");
    params.target_variant_id = args.target_variant_id;
    if (args.target_style_id != null) {
      if (!isOpaqueToken(args.target_style_id)) throw new Error("target style id is invalid");
      params.target_style_id = args.target_style_id;
    }
  }
  return params;
}

//: 每条服务端 field_repair issue 明确列出的操作才可展示；旧投影/畸形值 fail closed。
export function allowedFieldRepairActions(issue) {
  const allowed = ["map", "note", "ignore", "defer"];
  if (!issue || typeof issue !== "object" || !Array.isArray(issue.allowed_actions)) return [];
  return [...new Set(issue.allowed_actions.filter((action) => allowed.includes(action)))];
}

function scopeFieldParams(args) {
  const params = {
    field_key: args.field_key,
    value_json: args.manual_source ? JSON.stringify({manual_text: args.value}) : editFieldValueJson(args.original_value_json, args.value),
    scope: args.scope,
  };
  if (args.scope === "style") {
    if (!isOpaqueToken(args.style_id)) throw new Error("style scope requires style_id");
    params.style_id = args.style_id;
  } else if (args.scope === "variant") {
    if (!isOpaqueToken(args.variant_id)) throw new Error("variant scope requires variant_id");
    params.variant_id = args.variant_id;
  }
  return params;
}

function splitVariantParams(args) {
  const params = { variant_id: args.variant_id, new_review_name: args.new_review_name };
  if (Array.isArray(args.move_hero_media) && args.move_hero_media.length) {
    params.move_hero_media = args.move_hero_media;
  }
  if (Array.isArray(args.move_detail_media) && args.move_detail_media.length) {
    params.move_detail_media = args.move_detail_media;
  }
  return params;
}

function mediaBindParams(args) {
  if (!isOpaqueToken(args.variant_id)) throw new Error("media action requires variant_id");
  if (!isOpaqueToken(args.media_id)) throw new Error("media action requires media_id");
  if (args.role !== "hero" && args.role !== "detail") {
    throw new Error("media role must be hero or detail");
  }
  return { variant_id: args.variant_id, media_id: args.media_id, role: args.role };
}

//: 维度动作严格载荷：edit_variant_color/size 的 params 恰为 {variant_id, current}，
//: current 为 {code,label_es} 或 null（null = 清空为不适用）。code 不允许空格，
//: label_es 不可为空；未知/非法输入在此抛错（fail-closed，前端阻止）。
function editVariantDimensionParams(args) {
  if (!isOpaqueToken(args.variant_id)) throw new Error("dimension action requires variant_id");
  if (args.current === null) return { variant_id: args.variant_id, current: null };
  if (args.current === undefined) throw new Error("dimension current is required");
  const current = args.current;
  if (!current || typeof current !== "object" || Array.isArray(current)) {
    throw new Error("dimension current must be an object or null");
  }
  if (!dimensionCodeValid(current.code)) {
    throw new Error("dimension code must be a non-empty token without spaces");
  }
  if (!dimensionLabelValid(current.label_es)) {
    throw new Error("dimension label_es is required");
  }
  return { variant_id: args.variant_id, current: { code: current.code, label_es: current.label_es.trim() } };
}

/* ---------------------------------------------------------------------------
 * 浏览器元信息 / 请求封装
 * ------------------------------------------------------------------------- */
function readMeta(name) {
  const node = document.querySelector(`meta[name="${name}"]`);
  return node ? node.content : "";
}
function newOpaqueId() {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

async function apiFetch(path, { method = "GET", body, idempotency, isForm = false } = {}) {
  const headers = {};
  if (method !== "GET") {
    headers["X-CSRF-Token"] = readMeta("csrf-token");
    if (!isForm) headers["Content-Type"] = "application/json";
    headers["Idempotency-Key"] = idempotency || newOpaqueId();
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
    /* 非 JSON 不解析正文 */
  }
  if (!resp.ok || (payload && payload.error)) {
    const code = payload && payload.error && payload.error.code;
    const reason = reasonFromError(payload);
    if (method !== "GET" && code === "forbidden" && reason && reason.indexOf("csrf") === 0) {
      window.location.reload();
      throw new Error("页面令牌已更新，正在刷新…");
    }
    throw new Error(safeErrorText(payload));
  }
  return payload && payload.data !== undefined ? payload.data : payload || {};
}

//: 投影响应是否可整体采纳（含 version 的完整 Session 投影）。
function isProjection(data) {
  return Boolean(data && typeof data === "object" && typeof data.version === "number");
}

/* ---------------------------------------------------------------------------
 * DOM 助手
 * ------------------------------------------------------------------------- */
function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k === "for" || k === "type" || k === "name" || k === "value") node.setAttribute(k, v);
    else if (k.startsWith("data-") || k === "aria-label") node.setAttribute(k, v);
    else if (k === "disabled") node.disabled = v;
    else if (k === "hidden") node.hidden = v;
    else node[k] = v;
  }
  for (const c of Array.isArray(children) ? children : [children]) {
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
function showError(node, text) {
  if (!node) return;
  node.textContent = text;
  node.hidden = false;
}
function clearError(node) {
  if (node) node.hidden = true;
}
function fmtBytes(bytes) {
  const kb = bytes / 1024;
  return kb < 1024 ? `${Math.round(kb)} KB` : `${(kb / 1024).toFixed(1)} MB`;
}
function fmtElapsed(secs) {
  secs = Math.max(0, Number(secs) || 0);
  if (secs < 60) return `${Math.floor(secs)} 秒`;
  const m = Math.floor(secs / 60);
  const s = Math.floor(secs % 60);
  return `${m} 分 ${s} 秒`;
}
function elapsedSeconds(ai) {
  if (!ai || !ai.started_at) return null;
  const start = Date.parse(ai.started_at);
  if (!Number.isFinite(start)) return null;
  if (ai.status === "running") return Math.max(0, (Date.now() - start) / 1000);
  if (ai.finished_at) {
    const end = Date.parse(ai.finished_at);
    if (Number.isFinite(end)) return Math.max(0, (end - start) / 1000);
  }
  return null;
}
function menuHost(ariaLabel, { text, extraClass } = {}) {
  const host = el("span", { class: "menu-wrap node-actions" });
  const btn = text
    ? el("button", { class: "button button-ghost write-action " + (extraClass || ""), type: "button", text })
    : el("button", { class: "icon-btn write-action", type: "button", "aria-label": ariaLabel, text: "⋯" });
  host.append(btn);
  const pop = el("div", { class: "menu-pop", hidden: true, role: "menu" });
  host.append(pop);
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    pop.hidden = !pop.hidden;
    if (!pop.hidden) {
      const close = (ev) => {
        if (!pop.contains(ev.target) && ev.target !== btn) {
          pop.hidden = true;
          document.removeEventListener("click", close);
        }
      };
      setTimeout(() => document.addEventListener("click", close), 0);
    }
  });
  return {
    host,
    item(label, fn) {
      const b = el("button", { type: "button", text: label });
      b.addEventListener("click", () => {
        pop.hidden = true;
        fn();
      });
      pop.append(b);
      return b;
    },
  };
}

/* =====================================================================
 * 新建页
 * ===================================================================== */
const FILE_ZH = {
  validating: "校验中",
  pending: "待检查",
  passed: "符合要求",
  rejected: "不符合要求",
  duplicate: "重复",
  warning: "警告",
};
const CLIENT_IMAGE_ISSUE_ZH = Object.freeze({
  format_unsupported: "格式不符合：仅支持 JPEG / PNG / WebP",
  decode_failed: "无法读取图片：请重新选择有效的图片文件",
  dimensions_too_small: "尺寸不符合：最短边必须至少 800px",
  orientation_invalid: "方向不符合：仅支持方图或竖图（竖图高必须大于宽）",
});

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
  const batchSummary = document.getElementById("image-validation-summary");
  // Viewer 只读：模板不渲染 dropzone/input/提交按钮（textarea 已 readonly）；
  // 写入控件不齐时安全返回，绝不对 null 元素绑定监听器，页面不得报错。
  if (!dropzone || !input || !list || !submitBtn || !resetBtn || !description) return;
  const files = new Map(); // key -> {file, row, status, issues, dims, thumbUrl}；插入序即提交顺序

  function hasDescription() {
    return description.value.trim().length > 0;
  }
  function records() {
    return Array.from(files.values());
  }
  function issueText(issues) {
    return (Array.isArray(issues) ? issues : [])
      .map((code) => CLIENT_IMAGE_ISSUE_ZH[code] || uploadIssueZh(code))
      .filter(Boolean)
      .join("；");
  }
  function setState(row, status, reason = "", metaText = "") {
    row.classList.remove("f-validating", "f-pending", "f-passed", "f-rejected", "f-duplicate", "f-warning");
    row.classList.add("f-" + status);
    row.setAttribute("aria-busy", status === "validating" ? "true" : "false");
    row.setAttribute("aria-invalid", status === "rejected" ? "true" : "false");
    const badge = row.querySelector(".file-badge");
    const reasonNode = row.querySelector(".file-reason");
    const meta = row.querySelector(".file-meta");
    if (badge) badge.textContent = FILE_ZH[status] || status;
    if (reasonNode) {
      reasonNode.textContent = reason || "";
      reasonNode.hidden = !reason;
    }
    if (meta && metaText) meta.textContent = metaText;
  }
  function renderEmpty() {
    list.innerHTML = "";
    list.append(el("li", { class: "file-item file-empty muted", text: "尚未选择商品所有变体的主图" }));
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

  function renderRecord(record) {
    const dims = record.dims;
    const metaText = dims
      ? `${fmtBytes(record.file.size)} · ${dims.w} × ${dims.h}px`
      : `${fmtBytes(record.file.size)} · 尚未读取到图片尺寸`;
    const reason = record.status === "validating"
      ? "正在检查格式、尺寸和方向…"
      : issueText(record.issues);
    setState(record.row, record.status, reason, metaText);
  }

  function refreshBatchState() {
    const all = records();
    const pending = all.filter((record) => record.status === "validating").length;
    const invalid = all.filter((record) => record.status !== "validating" && record.status !== "passed").length;
    const allValid = allImagesValid(all);
    submitBtn.disabled = !canEnableSubmit(hasDescription(), all.length, pending, invalid) || !allValid;
    dropzone.classList.toggle("has-invalid", invalid > 0);
    dropzone.classList.toggle("has-valid", all.length > 0 && pending === 0 && invalid === 0 && allValid);

    if (!batchSummary) return;
    batchSummary.classList.remove("is-pending", "is-error", "is-success");
    if (!all.length) {
      batchSummary.hidden = true;
      batchSummary.textContent = "";
      batchSummary.setAttribute("role", "status");
      return;
    }
    batchSummary.hidden = false;
    if (pending > 0) {
      batchSummary.classList.add("is-pending");
      batchSummary.setAttribute("role", "status");
      batchSummary.textContent = `正在检查 ${pending} 张图片的规格，检查完成前不能提交。`;
    } else if (invalid > 0 || !allValid) {
      batchSummary.classList.add("is-error");
      batchSummary.setAttribute("role", "alert");
      batchSummary.textContent = `有 ${invalid || 1} 张图片不符合要求，当前批次不能提交。请移除不合格图片后重新选择。`;
    } else {
      batchSummary.classList.add("is-success");
      batchSummary.setAttribute("role", "status");
      batchSummary.textContent = `已检查 ${all.length} 张图片，全部符合规格，可以提交。`;
    }
  }

  async function validateRecord(record) {
    if (!files.has(record.key)) return;
    let dims = null;
    if (IMAGE_MIME_TYPES.includes(record.file.type)) dims = await readDims(record.file);
    if (!files.has(record.key)) return;
    record.dims = dims;
    record.issues = imageValidationIssues({
      mimeType: record.file.type,
      decoded: Boolean(dims),
      width: dims && dims.w,
      height: dims && dims.h,
    });
    record.status = record.issues.length ? "rejected" : "passed";
    renderRecord(record);
    refreshBatchState();
  }

  async function addFiles(fileList) {
    const incoming = Array.from(fileList || []).filter(Boolean);
    if (!incoming.length) return;
    const added = [];
    for (const file of incoming) {
      const key = newOpaqueId();
      [...list.querySelectorAll(".file-empty")].forEach((n) => n.remove());
      const removeBtn = el("button", { class: "button button-ghost file-remove", type: "button", text: "移除" });
      const row = el("li", { class: "file-item f-validating", "data-key": key, "aria-busy": "true" }, [
        el("img", { class: "file-thumb", alt: "所选图片缩略图", loading: "lazy" }),
        el("div", { class: "file-mid" }, [
          el("div", { class: "file-name", text: file.name }),
          el("div", { class: "file-meta", text: `${fmtBytes(file.size)} · 正在读取图片规格…` }),
        ]),
        el("div", { class: "file-right" }, [
          el("span", { class: "file-badge", text: "校验中" }),
          el("span", { class: "file-reason", text: "正在检查格式、尺寸和方向…" }),
          removeBtn,
        ]),
      ]);
      const thumbUrl = URL.createObjectURL(file);
      const record = { key, file, row, status: "validating", issues: [], dims: null, thumbUrl };
      row.querySelector("img").src = thumbUrl;
      row.querySelector("img").addEventListener("error", () => row.classList.add("thumb-failed"));
      removeBtn.addEventListener("click", () => {
        files.delete(key);
        URL.revokeObjectURL(record.thumbUrl);
        row.remove();
        if (!list.children.length) renderEmpty();
        refreshBatchState();
        clearError(alert);
      });
      list.append(row);
      files.set(key, record);
      added.push(record);
    }
    clearError(alert);
    refreshBatchState();
    await Promise.all(added.map(validateRecord));
    if (input) input.value = "";
  }

  function resetAll() {
    for (const rec of files.values()) {
      URL.revokeObjectURL(rec.thumbUrl);
    }
    files.clear();
    renderEmpty();
    description.value = "";
    refreshBatchState();
    clearError(alert);
  }

  dropzone.addEventListener("click", () => input.click());
  dropzone.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      input.click();
    }
  });
  input.addEventListener("change", () => { void addFiles(input.files); });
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
  dropzone.addEventListener("drop", (e) => { void addFiles(e.dataTransfer && e.dataTransfer.files); });
  resetBtn.addEventListener("click", resetAll);
  description.addEventListener("input", () => {
    refreshBatchState();
    clearError(alert);
  });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    clearError(alert);
    const text = description.value.trim();
    const selected = records();
    const pending = selected.filter((record) => record.status === "validating").length;
    const invalid = selected.filter((record) => record.status !== "validating" && record.status !== "passed").length;
    if (!canEnableSubmit(text.length > 0, selected.length, pending, invalid) || !allImagesValid(selected)) {
      showError(alert, pending > 0
        ? "图片规格仍在检查，请等待检查完成后再提交。"
        : (invalid > 0
          ? "当前批次存在不符合要求的图片，请按图片下方的原因移除后再提交。"
          : "请填写产品描述并选择商品所有变体的主图后再提交。"));
      return;
    }
    const eligible = selected;
    submitBtn.disabled = true;
    const idem = newOpaqueId();
    const fd = new FormData();
    // D1 multipart：文本字段名 description + 重复 files（顺序即提交顺序）。
    fd.set("description", text);
    for (const rec of eligible) fd.append("files", rec.file, rec.file.name);
    try {
      const data = await apiFetch(API.sessions, {
        method: "POST", body: fd, isForm: true, idempotency: idem,
      });
      const sessionId = pick(data, "session_id");
      // 按响应 item.file_ref 数字序号（file-N）恢复映射，再对应本地 eligible 顺序。
      const filesOut = pick(data, "files", {});
      const byRow = createOutcomeMap(
        eligible.map((r) => r.key),
        filesOut,
      );
      for (const rec of eligible) {
        const out = byRow[rec.key];
        if (out) {
          rec.status = out.status;
          rec.issues = out.status === "rejected" ? ["server_rejected"] : [];
          setState(rec.row, out.status, out.reason || "", rec.dims
            ? `${fmtBytes(rec.file.size)} · ${rec.dims.w} × ${rec.dims.h}px`
            : fmtBytes(rec.file.size));
        }
      }
      // 全部被服务端门禁拒绝且无可用媒体：留在本页显示逐文件中文拒绝原因（不跳转到
      // 空 media 会话，不制造空白体验）；调整后可再次提交。
      if (allUploadsRejected(filesOut)) {
        showError(alert, "所有图片都未通过入库门禁，未创建可用的媒体素材；请按下方逐文件原因调整后重新提交。");
        refreshBatchState();
        return;
      }
      if (isOpaqueToken(sessionId)) {
        window.location.assign(`/intake/${encodeURIComponent(sessionId)}`);
        return;
      }
      showError(alert, "会话已创建，但返回的会话标识无效，请刷新商品入库列表查看。");
    } catch (err) {
      showError(alert, err.message);
      refreshBatchState();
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
  const alert = document.getElementById("session-alert");
  if (!isOpaqueToken(sessionId)) {
    showError(alert, "会话标识无效，请从商品入库列表进入。");
    return;
  }
  const canWrite = readMeta("app-can-write") === "1";
  const summary = document.getElementById("session-summary");

  let session = null; // D1 完整 Session 投影（权威）
  let currentStep = 1;
  let defaultChosen = false; // 只在首次载入选默认步；此后保持用户当前步骤
  let pollTimer = null;
  let selectedVariantId = null;
  let bulkDetailMediaId = null;
  let bulkDetailVariantIds = new Set();
  let runEpoch = 0;
  let aiWriteBusy = false; // 单飞门闩：VLM start/cancel 一次点击只发一次请求
  let manualFormOpen = false;
  let manualBusy = false;
  let manualMessage = "";
  let manualValues = {};
  let manualAttempt = null;
  let lastVersion = null;
  let applyIdem = null; // 绑定版本：同一生成版本内复用同一幂等键
  let checkError = "";

  const version = () => pick(session, "version", null);
  function proposal() {
    return pick(session, "proposal");
  }
  function proposalReady() {
    return !!proposal();
  }
  function sessionStatus() {
    return pick(session, "status", "");
  }
  function aiState() {
    return pick(session, "ai", {});
  }
  function aiRunning() {
    return aiState().status === "running" || SESSION_RUNNING.has(sessionStatus());
  }
  function assets() {
    const list = pick(session, "media.assets", []);
    return Array.isArray(list) ? list : [];
  }
  function assetById(id) {
    return assets().find((a) => a.media_id === id) || null;
  }
  function mediaName(id) {
    const a = assetById(id);
    return a ? pick(a, "filename", id) : id;
  }
  function mediaUrl(id) {
    const a = assetById(id);
    return a ? pick(a, "thumbnail_url", "") : "";
  }
  function diagnostics() {
    return pick(session, "diagnostics", { errors: [], warnings: [] });
  }
  function missingMediaIssues() {
    const valid = new Set(allVariantIds());
    return missingMediaStructureIssues(diagnostics()).filter((issue) => valid.has(issue.variant_id)
      && (findStyle(issue.style_id)?.variants || []).some((variant) => variant.variant_id === issue.variant_id));
  }
  function missingForVariant(variantId) {
    return missingMediaIssues().filter((issue) => issue.variant_id === variantId);
  }
  function missingForRole(variantId, role) {
    return missingForVariant(variantId).some((issue) => issue.role === role);
  }

  // 采纳一份完整投影（写响应/GET 均返回投影）：替换权威 session 并同步版本/幂等键。
  function adopt(data) {
    session = data;
    checkError = "";
    const v = version();
    if (v !== lastVersion) {
      lastVersion = v;
      applyIdem = newOpaqueId();
    }
    if (!selectedVariantId || !findVariantById(selectedVariantId)) {
      selectedVariantId = firstVariantId();
    }
    for (const id of bulkDetailVariantIds) {
      if (!findVariantById(id)) bulkDetailVariantIds.delete(id);
    }
    if (bulkDetailMediaId && !assetById(bulkDetailMediaId)) {
      bulkDetailMediaId = null;
      bulkDetailVariantIds = new Set();
    }
  }

  async function refresh() {
    adopt(await apiFetch(API.session(sessionId)));
    renderAll();
  }
  async function withRefresh(fn) {
    try {
      const data = await fn();
      if (isProjection(data)) {
        adopt(data);
      } else {
        await refresh();
      }
      clearError(alert);
      renderAll();
      return true;
    } catch (err) {
      if (err.message === ERROR_TEXT.conflict) {
        try {
          await refresh();
          showError(alert, "内容已变化，页面已刷新为当前状态，请重新确认后再操作。");
        } catch {
          showError(alert, "内容状态冲突，当前状态读取失败，请刷新页面后重试。");
        }
      } else {
        showError(alert, err.message);
      }
      return false;
    }
  }
  function reviewAction(action, args) {
    if (!isReviewAction(action)) return Promise.reject(new Error("不支持的操作"));
    return apiFetch(API.review(sessionId), {
      method: "POST",
      body: JSON.stringify(reviewRequestBody(version(), action, reviewActionParams(action, args))),
    });
  }

  /* ---------- 结构辅助 ---------- */
  function styles() {
    return pick(proposal(), "styles", []) || [];
  }
  function findStyle(id) {
    return styles().find((s) => s.style_id === id) || null;
  }
  function findVariantById(id) {
    for (const s of styles()) for (const v of s.variants || []) if (v.variant_id === id) return v;
    return null;
  }
  function firstVariantId() {
    for (const s of styles()) if (s.variants && s.variants.length) return s.variants[0].variant_id;
    return null;
  }
  function allVariantIds() {
    const out = [];
    for (const s of styles()) for (const v of s.variants || []) out.push(v.variant_id);
    return out;
  }
  function selectedStyleId() {
    if (!selectedVariantId) return null;
    const s = styles().find((x) => (x.variants || []).some((v) => v.variant_id === selectedVariantId));
    return s ? s.style_id : null;
  }
  function variantRoleMedia(v, role) {
    return role === "hero" ? v.hero_media_ids || [] : v.detail_media_ids || [];
  }
  function unusedIds() {
    return pick(proposal(), "unused_media_ids", []) || [];
  }
  function boundMediaIds() {
    const set = new Set();
    for (const s of styles()) for (const v of s.variants || []) {
      (v.hero_media_ids || []).forEach((id) => set.add(id));
      (v.detail_media_ids || []).forEach((id) => set.add(id));
    }
    return set;
  }

  /* ---------- 步骤 ---------- */
  function defaultStep() {
    return proposalReady() ? 4 : 1;
  }
  function switchStep(n, render = true) {
    if (!(n >= 1 && n <= 4)) return;
    currentStep = n;
    document.querySelectorAll(".step").forEach((li) => {
      const num = Number(li.getAttribute("data-step"));
      li.classList.toggle("current", num === currentStep);
      li.classList.toggle("done", proposalReady() && num < currentStep);
    });
    document.querySelectorAll("[data-panel]").forEach((p) => {
      p.hidden = Number(p.getAttribute("data-panel")) !== currentStep;
    });
    if (render) {
      renderActive();
      toggleEditing(!aiRunning());
    }
  }

  function renderAll() {
    const name = pick(session, "proposal.name_es") || "";
    const st = sessionStatus();
    const stZh = { draft: "草稿", ai_running: "VLM 生成中", review: "待审核", needs_regeneration: "需重新生成", applying: "入库中", applied: "已入库", abandoned: "已放弃" }[st] || st;
    announce(summary, name ? `会话：${name}（${stZh}）` : `正在审核的资料 · 状态：${stZh}`);
    // 只在首次载入选默认步；后续刷新/写后保持用户当前步骤（不强制跳回第 4 步）。
    if (!defaultChosen && session) {
      currentStep = defaultStep();
      defaultChosen = true;
    }
    renderAI();
    updateMissingMediaStep();
    renderActive();
    toggleEditing(!aiRunning());
    switchStep(currentStep, false);
  }

  function updateMissingMediaStep() {
    const issues = missingMediaIssues();
    const li = document.querySelector('.step[data-step="2"]');
    const btn = li && li.querySelector(".step-btn");
    const count = document.getElementById("structure-missing-count");
    const amount = issues.length;
    if (li) li.classList.toggle("has-missing-media", amount > 0);
    if (btn) {
      btn.setAttribute("aria-label", amount
        ? `商品结构，缺少 ${amount} 项主图或详情图`
        : "商品结构");
      btn.setAttribute("aria-invalid", amount ? "true" : "false");
    }
    if (count) {
      count.hidden = amount === 0;
      count.textContent = amount ? `缺图 ${amount}` : "";
    }
  }

  function renderActive() {
    const body = document.querySelector(`[data-panel-body="${currentStep}"]`);
    if (!body) return;
    body.innerHTML = "";
    if (currentStep === 1) renderInputPanel(body);
    else if (currentStep === 2) renderStructurePanel(body);
    else if (currentStep === 3) renderContentPanel(body);
    else if (currentStep === 4) renderCheckPanel(body);
  }

  function toggleEditing(enabled) {
    // 只读角色永远不被前端解锁：allowed = canWrite && enabled。
    const allowed = editAllowed(canWrite, enabled);
    document.querySelectorAll("#step-panels textarea, #step-panels input, #step-panels select, .write-action").forEach((n) => {
      // 业务门禁（例如诊断错误或未确认警告）比编辑权限更严格；权限解锁
      // 只能减少可操作范围，不能覆盖业务按钮已经设置的 disabled 状态。
      applyEditPermission(n, allowed);
    });
    // 锁定提示只在 canWrite 且编辑被锁定（VLM 运行中）时显示。
    const lock = document.getElementById("edit-lock-note");
    if (lock) lock.hidden = !lockNoteVisible(canWrite, enabled);
  }

  /* ---------- 输入资料步（Step1，只读） ---------- */
  function renderInputPanel(body) {
    body.append(el("p", { class: "muted", text: "原始描述与上传图片保留在这里。接管后可在「商品结构」与「商品内容」中修正审核稿。" }));
    const box = el("div", { class: "field-row" }, [
      el("div", { class: "field-name", text: "商品描述（自然语言）" }),
    ]);
    const pre = el("pre", { class: "readonly-text" });
    pre.textContent = pick(session, "natural_language") || "（未填写描述）";
    box.append(pre);
    body.append(box);

    body.append(el("h3", { class: "h-card", text: "VLM 初始分类" }));
    const catalog = pick(session, "category_catalog", []);
    const candidate = pick(session, "proposal.product_type_candidate", "");
    const candidateText = categoryCandidateText(candidate, catalog);
    const categoryBox = el("div", { class: "field-row" });
    if (candidateText) {
      const item = Array.isArray(catalog)
        ? catalog.find((row) => row && row.key === candidate) || null
        : null;
      const status = item && item.adapter_available
        ? "已有正式 Adapter，可确认后使用"
        : "可识别，待补正式 Adapter";
      categoryBox.append(el("p", { class: "field-explain" }, [
        el("strong", { text: candidateText }),
        el("span", { class: "muted", text: ` · ${status}` }),
      ]));
    } else {
      categoryBox.append(el("p", {
        class: "muted",
        text: "尚未分类。点击右侧「生成审核稿」后，VLM 会先给出初始品类候选。",
      }));
    }
    if (Array.isArray(catalog) && catalog.length) {
      const catalogBox = el("div", { class: "category-catalog" });
      catalogBox.append(el("span", { class: "muted", text: "可识别目录：" }));
      for (const row of catalog) {
        if (!row || typeof row.key !== "string") continue;
        catalogBox.append(el("span", {
          class: "summary-chip",
          text: row.label_zh || row.label_es || row.key,
        }));
      }
      categoryBox.append(catalogBox);
    }
    body.append(categoryBox);

    body.append(el("h3", { class: "h-card", text: "已选用图片（assets）" }));
    const list = assets();
    if (list.length) {
      const grid = el("div", { class: "media-grid" });
      for (const a of list) {
        grid.append(
          el("figure", { class: "media-card" }, [
            el("img", { class: "thumb", alt: "", src: pick(a, "thumbnail_url", "") || undefined }),
            el("figcaption", { class: "media-meta" }, [
              el("div", { class: "file-name", text: pick(a, "filename", a.media_id) }),
              el("div", { class: "file-meta", text: [pick(a, "mime_type"), dimsText(a.width, a.height)].filter(Boolean).join(" · ") }),
            ]),
          ]),
        );
      }
      body.append(grid);
    } else {
      body.append(el("div", { class: "empty-state", text: "未选用图片。" }));
    }
  }
  function dimsText(w, h) {
    return w && h ? `${w}×${h}` : "";
  }

  /* ---------- 商品结构步（Step2） ---------- */
  function renderStructurePanel(body) {
    if (!proposalReady()) {
      if (manualFormOpen && canWrite && sessionStatus() === "draft") {
        renderManualForm(body);
      } else {
        body.append(el("div", { class: "empty-state", text: "还没有商品结构。可生成审核稿，或选择右侧「继续人工填写」。" }));
      }
      return;
    }
    const wrap = el("div", { class: "struct-layout" });

    const tree = el("div", { class: "tree" });
    const head = el("div", { class: "tree-head" }, [el("strong", { text: "Style / 变体树" })]);
    if (canWrite) {
      const actions = el("div", { class: "structure-actions" });
      const addStyle = el("button", { type: "button", class: "button button-primary", text: "新增款式" });
      addStyle.addEventListener("click", () => createStyleFlow().catch((err) => showError(alert, err.message)));
      const addVariant = el("button", { type: "button", class: "button button-ghost", text: "新增变体" });
      addVariant.addEventListener("click", () => createVariantFlow(selectedStyleId()).catch((err) => showError(alert, err.message)));
      actions.append(addStyle, addVariant); head.append(actions);
    }
    tree.append(head);

    const treeList = el("ul", { class: "tree-list" });
    for (const style of styles()) {
      const styleRow = el("li", { class: "style-node", "data-style-id": style.style_id });
      const styleHasMissing = (style.variants || []).some((v) => missingForVariant(v.variant_id).length > 0);
      if (styleHasMissing) styleRow.classList.add("has-missing-media");
      const nameRow = el("div", { class: "node-row" }, [
        el("span", { class: "node-name", text: pick(style, "name_es", "（未命名 Style）") }),
      ]);
      if (canWrite) {
        const addVariant = el("button", { type: "button", class: "button button-ghost", text: "新增变体" });
        addVariant.addEventListener("click", () => createVariantFlow(style.style_id).catch((err) => showError(alert, err.message)));
        nameRow.append(addVariant);
        const m = menuHost("Style 操作");
        m.item("重命名 Style", () => withRefresh(() => renameStyleFlow(style.style_id)));
        m.item("在此 Style 下新建变体", () => withRefresh(() => createVariantFlow(style.style_id)));
        m.item("删除 Style", () => withRefresh(() => deleteFlow("style", style.style_id)));
        nameRow.append(m.host);
      }
      styleRow.append(nameRow);

      const variantsUl = el("ul", { class: "tree-list" });
      for (const v of style.variants || []) {
        const active = v.variant_id === selectedVariantId;
        const missing = missingForVariant(v.variant_id);
        const variantButton = el("button", {
          class: "variant-select" + (active ? " selected" : "") + (missing.length ? " has-missing-media" : ""),
          type: "button",
          text: pick(v, "review_name", "（未命名变体）"),
          "aria-label": missing.length
            ? `${pick(v, "review_name", "未命名变体")}，缺少${missing.map((issue) => issue.role === "hero" ? "主图" : "详情图").join("、")}`
            : pick(v, "review_name", "（未命名变体）"),
        });
        if (missing.length) variantButton.setAttribute("aria-invalid", "true");
        const varRow = el("div", { class: "node-row variant-row" + (active ? " selected" : "") + (missing.length ? " has-missing-media" : "") }, [
          variantButton,
          ...(missing.length ? [el("span", { class: "missing-media-label", text: `缺图 ${missing.length}`, "aria-hidden": "true" })] : []),
        ]);
        variantButton.addEventListener("click", () => {
          selectedVariantId = v.variant_id;
          renderActive();
        });
        if (canWrite) {
          const m = menuHost("变体操作");
          m.item("选中此变体并分配媒体", () => {
            selectedVariantId = v.variant_id;
            renderActive();
          });
          m.item("重命名变体", () => withRefresh(() => renameVariantFlow(v.variant_id)));
          m.item("移动变体", () => withRefresh(() => moveVariantFlow(v.variant_id)));
          m.item("合并变体（作为来源）", () => withRefresh(() => mergeVariantFlow(v.variant_id)));
          m.item("拆分变体", () => withRefresh(() => splitVariantFlow(v.variant_id)));
          m.item("删除变体", () => withRefresh(() => deleteFlow("variant", v.variant_id)));
          varRow.append(m.host);
        }
        variantsUl.append(el("li", { class: "variant-node" }, [varRow]));
      }
      styleRow.append(variantsUl);
      treeList.append(styleRow);
    }
    tree.append(treeList);
    wrap.append(tree);

    const gal = el("div", { class: "gallery" });
    const sel = findVariantById(selectedVariantId);
    if (!sel) {
      gal.append(el("div", { class: "empty-state", text: "请在左侧选中一个变体后再分配 / 取消 / 排序媒体。" }));
    } else {
      gal.append(el("h3", { class: "h-card", text: `媒体 — ${sel.review_name || "（未命名变体）"}` }));
      gal.append(mediaRoleSection("hero", sel));
      gal.append(mediaRoleSection("detail", sel));
      gal.append(unusedSection());
    }
    wrap.append(gal);
    body.append(wrap);
  }

  function mediaRoleSection(role, variant) {
    const roleZh = role === "hero" ? "主图（hero）" : "详情图（detail）";
    const missing = missingForRole(variant.variant_id, role);
    const box = el("div", { class: "media-role-sec" + (missing ? " has-missing-media" : ""), "data-role-target": role });
    const heading = el("h4", { class: "sec-sub", text: roleZh, tabindex: "-1" });
    box.append(heading);
    if (missing) {
      const locate = el("button", {
        class: "button button-ghost missing-media-action",
        type: "button",
        text: role === "hero" ? "定位选择主图" : "定位添加详情图",
        "aria-label": `为 ${variant.review_name || "当前变体"} ${role === "hero" ? "选择主图" : "添加详情图"}`,
      });
      locate.addEventListener("click", () => focusRoleMedia(role));
      box.append(el("p", { class: "missing-media-hint", role: "status", text: role === "hero" ? "当前变体还没有单独分配主图；可从素材库选择，或上传图片后再选。" : "当前变体缺少详情图；可从素材库选择或上传。" }), locate);
    }
    const ids = variantRoleMedia(variant, role);
    if (!ids.length) {
      box.append(el("div", { class: "empty-state", text: "暂无" }));
      if (canWrite && mediaLibraryIds(variant, role).length) {
        const hint = el("div", { class: "media-add-hint" }, [
          el("span", {
            text: role === "detail"
              ? "请从下方素材库选择已上传图片作为详情图，也可在此上传新图片。"
              : "请先上传图片到素材库，再从下方选择主图。",
          }),
          el("button", {
            class: "button button-ghost",
            type: "button",
            text: role === "detail" ? "从素材库添加详情图" : "从素材库选择主图",
            "data-role-picker": role,
          }),
        ]);
        hint.querySelector("button").addEventListener("click", () => focusRoleMedia(role));
        box.append(hint);
      }
      if (role === "detail" && canWrite) box.append(detailUploadControl());
      return box;
    }
    const listEl = el("div", { class: "media-role-list" });
    ids.forEach((mediaId, index) => {
      const row = el("div", { class: "media-mini" }, [
        el("img", { class: "thumb-sm", alt: "", src: mediaUrl(mediaId) || undefined }),
        el("span", { class: "file-name", text: mediaName(mediaId) }),
      ]);
      if (canWrite) {
        const m = menuHost(roleZh + "操作");
        m.item("上移一位", () => withRefresh(() => reorderRoleMedia(role, mediaId, index - 1)));
        m.item("下移一位", () => withRefresh(() => reorderRoleMedia(role, mediaId, index + 1)));
        m.item("移至首位", () => withRefresh(() => reorderRoleMedia(role, mediaId, 0)));
        m.item("解绑（回到未采用）", () => withRefresh(() => unassignMediaFlow(role, mediaId)));
        row.append(m.host);
      }
      listEl.append(row);
    });
    box.append(listEl);
    if (role === "detail" && canWrite) box.append(detailUploadControl());
    return box;
  }

  function detailUploadControl() {
    const idleText = "从本地上传详情图";
    const input = el("input", {
      class: "media-upload-input",
      type: "file",
      accept: "image/jpeg,image/png,image/webp",
      multiple: true,
      hidden: true,
    });
    const button = el("button", {
      class: "button button-primary write-action",
      type: "button",
      text: idleText,
    });
    const setBusy = (busy) => {
      button.disabled = busy;
      button.textContent = busy ? "上传中…" : idleText;
      button.setAttribute("aria-busy", busy ? "true" : "false");
    };
    button.addEventListener("click", () => input.click());
    input.addEventListener("change", () => {
      const selected = Array.from(input.files || []);
      input.value = "";
      if (selected.length) {
        setBusy(true);
        withRefresh(() => uploadDetailMediaFlow(selected)).finally(() => setBusy(false));
      }
    });
    return el("div", { class: "media-upload-control" }, [button, input]);
  }

  function focusRoleMedia(role) {
    const target = document.getElementById("intake-unused-media");
    const selector = `button[data-media-role='${role}']`;
    const firstAction = target && target.querySelector(selector);
    const fallback = document.querySelector(`[data-role-target='${role}'] .missing-media-action`);
    const upload = document.querySelector(".media-upload-control .button");
    (target || fallback)?.scrollIntoView({ behavior: "smooth", block: "center" });
    (firstAction || upload || fallback)?.focus({ preventScroll: true });
  }

  function mediaLibraryIds(variant, role = null) {
    const alreadyInRole = role ? new Set(variantRoleMedia(variant, role)) : new Set();
    return assets()
      .map((asset) => asset && asset.media_id)
      .filter((mediaId) => typeof mediaId === "string" && mediaId && !alreadyInRole.has(mediaId));
  }

  function reorderRoleMedia(role, mediaId, rawPos) {
    const v = findVariantById(selectedVariantId);
    const ids = v ? variantRoleMedia(v, role) : [];
    if (ids.length < 2) return Promise.resolve();
    const pos = Math.max(0, Math.min(ids.length - 1, rawPos));
    if (pos === ids.indexOf(mediaId)) return Promise.resolve();
    return reviewAction("reorder_media", { variant_id: selectedVariantId, media_id: mediaId, role, position: pos });
  }

  function unusedSection() {
    const box = el("div", { class: "media-role-sec", id: "intake-unused-media" });
    box.append(el("h4", { class: "sec-sub", text: "素材库（已上传图片；分配需先选中左侧变体）" }));
    const selected = findVariantById(selectedVariantId);
    const pool = selected ? mediaLibraryIds(selected) : [];
    if (!pool.length) {
      box.append(el("div", { class: "empty-state", text: "素材库还没有可选图片。" }));
      return box;
    }
    const unused = new Set(unusedIds());
    const grid = el("div", { class: "media-grid" });
    for (const mediaId of pool) {
      const isUnused = unused.has(mediaId);
      const fig = el("figure", { class: "media-card" + (isUnused ? " m-unused" : "") }, [
        el("img", { class: "thumb", alt: "", src: mediaUrl(mediaId) || undefined }),
        el("figcaption", { class: "media-meta" }, [
          el("div", { class: "file-name", text: mediaName(mediaId) }),
          el("span", {
            class: "role-tag " + (isUnused ? "unused" : "bound"),
            text: isUnused ? "未采用" : "已绑定，可复用",
          }),
        ]),
      ]);
      if (canWrite) {
        const actions = el("div", { class: "media-card-actions" });
        const selected = findVariantById(selectedVariantId);
        const heroButton = el("button", {
          class: "button button-ghost",
          type: "button",
          text: "选择为主图",
          disabled: Boolean(selected && variantRoleMedia(selected, "hero").includes(mediaId)),
        });
        heroButton.dataset.mediaRole = "hero";
        heroButton.addEventListener("click", () => withRefresh(() => assignMediaFlow("hero", mediaId)));
        const detailButton = el("button", {
          class: "button button-ghost",
          type: "button",
          text: "添加详情图",
          disabled: Boolean(selected && variantRoleMedia(selected, "detail").includes(mediaId)),
        });
        detailButton.dataset.mediaRole = "detail";
        detailButton.addEventListener("click", () => withRefresh(() => assignMediaFlow("detail", mediaId)));
        actions.append(heroButton, detailButton);
        const bulkPick = el("button", {
          class: "button button-ghost",
          type: "button",
          text: bulkDetailMediaId === mediaId ? "当前批量详情图" : "选择作批量详情图",
          "aria-pressed": bulkDetailMediaId === mediaId ? "true" : "false",
        });
        bulkPick.addEventListener("click", () => {
          bulkDetailMediaId = mediaId;
          bulkDetailVariantIds = new Set();
          renderActive();
          document.querySelector("[data-bulk-detail-picker] input")?.focus();
        });
        actions.append(bulkPick);
        const m = menuHost("素材操作", { text: "操作" });
        m.item("设为主图（当前变体）", () => withRefresh(() => assignMediaFlow("hero", mediaId)));
        m.item("设为详情图（当前变体）", () => withRefresh(() => assignMediaFlow("detail", mediaId)));
        actions.append(m.host);
        fig.append(actions);
      }
      grid.append(fig);
    }
    box.append(grid);
    if (canWrite && bulkDetailMediaId && assetById(bulkDetailMediaId)) {
      box.append(renderBulkDetailAssignment());
    }
    return box;
  }

  function variantDisplayName(style, variant) {
    const color = dimensionCurrentText(asDimension(variant.color));
    return [style.name_es, color && color !== "不适用" ? color : "", variant.review_name]
      .filter((part) => typeof part === "string" && part.trim())
      .join(" · ");
  }

  function renderBulkDetailAssignment() {
    const mediaId = bulkDetailMediaId;
    const asset = assetById(mediaId);
    const box = el("section", { class: "bulk-detail-assignment", "aria-labelledby": "bulk-detail-title" });
    box.append(el("h4", { id: "bulk-detail-title", class: "sec-sub", text: "批量添加详情图" }));
    box.append(el("div", { class: "bulk-detail-preview" }, [
      el("img", { class: "thumb-sm", alt: "", src: mediaUrl(mediaId) || undefined }),
      el("span", { class: "file-name", text: mediaName(mediaId) }),
    ]));
    const list = el("div", { class: "bulk-detail-variants", "data-bulk-detail-picker": "true" });
    const selectable = [];
    for (const style of styles()) {
      for (const variant of style.variants || []) {
        const id = variant.variant_id;
        if (!isOpaqueToken(id)) continue;
        const label = variantDisplayName(style, variant) || "未命名变体";
        const checkbox = el("input", { type: "checkbox", value: id, checked: bulkDetailVariantIds.has(id) });
        checkbox.setAttribute("aria-label", `将图片添加到 ${label}`);
        checkbox.addEventListener("change", () => {
          if (checkbox.checked) bulkDetailVariantIds.add(id);
          else bulkDetailVariantIds.delete(id);
          updateBulkDetailCount();
        });
        list.append(el("label", { class: "bulk-detail-option" }, [checkbox, el("span", { text: label })]));
        selectable.push({ id, checkbox });
      }
    }
    box.append(list);
    const count = el("p", { class: "muted", "data-bulk-detail-count": "true", "aria-live": "polite" });
    box.append(count);
    const apply = el("button", {
      class: "button button-primary write-action",
      type: "button",
      text: "将这张详情图应用到所选款式",
      disabled: true,
    });
    const cancel = el("button", { class: "button button-ghost", type: "button", text: "取消批量选择" });
    const controls = el("div", { class: "button-row" }, [apply, cancel]);
    box.append(controls);
    const updateBulkDetailCount = () => {
      const affected = selectable.filter(({ id }) => bulkDetailVariantIds.has(id)
        && !(findVariantById(id).detail_media_ids || []).includes(mediaId)).length;
      const chosen = bulkDetailVariantIds.size;
      count.textContent = chosen
        ? `已选择 ${chosen} 个变体；将新增到 ${affected} 个变体，已有这张详情图的变体会跳过。`
        : "请选择要添加这张详情图的变体（默认未选中）。";
      apply.disabled = chosen === 0 || affected === 0;
      apply.setAttribute("aria-disabled", apply.disabled ? "true" : "false");
    };
    apply.addEventListener("click", async () => {
      const variantIds = selectable.map(({ id }) => id).filter((id) => bulkDetailVariantIds.has(id));
      const affected = variantIds.filter((id) => !(findVariantById(id).detail_media_ids || []).includes(mediaId));
      if (!affected.length) return;
      const message = `将“${mediaName(mediaId)}”添加到 ${affected.length} 个所选变体的详情图。已有详情图会保留；不会设置为主图。是否继续？`;
      if (!window.confirm(message)) return;
      apply.disabled = true;
      const saved = await withRefresh(() => reviewAction("assign_detail_media_batch", { media_id: mediaId, variant_ids: variantIds }));
      if (saved) {
        bulkDetailVariantIds = new Set();
        renderActive();
      } else {
        updateBulkDetailCount();
      }
    });
    cancel.addEventListener("click", () => {
      bulkDetailMediaId = null;
      bulkDetailVariantIds = new Set();
      renderActive();
    });
    updateBulkDetailCount();
    return box;
  }

  function assignMediaFlow(role, mediaId) {
    if (!selectedVariantId || !findVariantById(selectedVariantId)) {
      showError(alert, "请先在左侧选中一个变体，再分配媒体。");
      return Promise.resolve();
    }
    return reviewAction("assign_media", { variant_id: selectedVariantId, media_id: mediaId, role });
  }

  function uploadDetailMediaFlow(files) {
    if (!selectedVariantId || !findVariantById(selectedVariantId)) {
      showError(alert, "请先在左侧选中一个变体，再上传详情图。");
      return Promise.resolve();
    }
    const fd = new FormData();
    fd.set("expected_version", String(version()));
    fd.set("variant_id", selectedVariantId);
    fd.set("role", "detail");
    for (const file of files || []) {
      if (file) fd.append("files", file, file.name || "image");
    }
    return apiFetch(API.mediaUpload(sessionId), {
      method: "POST",
      body: fd,
      isForm: true,
    }).then((data) => {
      const rejected = pick(data, "upload.rejected", []);
      if (Array.isArray(rejected) && rejected.length) {
        const reason = uploadRejectionSummary(rejected, files);
        showError(
          alert,
          reason
            ? `已上传可用图片；以下图片未通过：${reason}`
            : `已上传可用图片；${rejected.length} 张图片未通过入库门禁。`,
        );
      }
      return data;
    });
  }
  function unassignMediaFlow(role, mediaId) {
    if (!selectedVariantId) return Promise.resolve();
    return reviewAction("unassign_media", { variant_id: selectedVariantId, media_id: mediaId, role });
  }

  /* ---------- 结构动作流程 ---------- */
  function promptZh(message, fallback) {
    return window.prompt(message, fallback == null ? "" : fallback);
  }
  async function openCreateEditor(kind, styleId) {
    const { openStructureEditor, structureFetch } = await import("/static/js/structure_editor.js");
    const knownVariantIds = new Set(allVariantIds());
    const knownStyleIds = new Set(styles().map((style) => style.style_id));
    let createdStyleId = null;
    const getMedia = () => assets().map((asset) => ({ id: asset.media_id, name: asset.filename, url: asset.thumbnail_url }));
    openStructureEditor({
      kind, styleId,
      styles: styles().map((style) => ({ id: style.style_id, name: style.name_es, variantNames: (style.variants || []).map((v) => v.review_name) })),
      media: getMedia(),
      mediaHint: kind === "style" ? "选择图片推荐款式名称。创建款式后，可在其中新增变体并分配图片。" : undefined,
      note: "名称保存为西语。同一款式内名称不能重复；颜色、尺码可在创建后的变体面板中继续确认。",
      onSuggest: (values) => structureFetch(`${API.session(sessionId)}/name-suggestions`, {
        method: "POST", body: { kind, style_id: kind === "variant" ? values.style_id : undefined, media_ids: values.media_ids.slice(0, 4), expected_version: version() },
      }),
      onUpload: async (files) => {
        const before = new Set(assets().map((asset) => asset.media_id));
        const form = new FormData(); form.set("expected_version", String(version()));
        for (const file of files) form.append("files", file, file.name);
        const result = await apiFetch(API.mediaUpload(sessionId), { method: "POST", body: form, isForm: true });
        if (isProjection(result)) adopt(result); else await refresh();
        const added = getMedia().filter((item) => !before.has(item.id));
        if (!added.length) throw new Error("没有新增图片。请检查图片格式、尺寸，或选择图库中已存在的图片。");
        renderAll();
        const rejected = pick(result, "upload.rejected", []);
        return {items:added, warning:rejected.length ? `${rejected.length} 张图片未通过上传检查，已上传的图片可继续使用。` : ""};
      },
      onSubmit: async (values, idempotency) => {
        const params = kind === "style" ? { name_es: values.name_es } : { style_id: values.style_id, review_name: values.name_es, ...(values.media_ids.length ? {media_ids:values.media_ids} : {}) };
        const data = await structureFetch(API.review(sessionId), { method: "POST", idempotency,
          body: reviewRequestBody(version(), kind === "style" ? "create_style" : "create_variant", params) });
        if (!isProjection(data)) throw new Error("保存响应不完整，请刷新确认；不要重复创建。");
        adopt(data);
        const added = allVariantIds().find((id) => !knownVariantIds.has(id));
        if (added) selectedVariantId = added;
        createdStyleId = styles().find((style) => !knownStyleIds.has(style.style_id))?.style_id || null;
        return data;
      },
      onClose: (result) => { if (result) {
        renderAll();
        const newStyle = [...document.querySelectorAll("[data-style-id]")].find((item) => item.dataset.styleId === createdStyleId);
        const active = newStyle?.querySelector("button") || document.querySelector(".variant-row.selected button");
        active?.focus(); active?.scrollIntoView({block:"nearest"});
      } },
    });
  }
  function createStyleFlow() { return openCreateEditor("style"); }
  function createVariantFlow(styleId) {
    const sid = styleId || selectedStyleId() || styles()[0]?.style_id;
    if (!sid) { showError(alert, "请先新增一个款式，再在款式中创建变体。"); return Promise.resolve(); }
    return openCreateEditor("variant", sid);
  }
  async function openRenameEditor(kind, id) {
    const { openStructureEditor, structureFetch } = await import("/static/js/structure_editor.js");
    const targetStyle = kind === "style" ? findStyle(id) : styles().find((style) => (style.variants || []).some((v) => v.variant_id === id));
    const target = kind === "style" ? targetStyle : findVariantById(id);
    if (!target) return;
    openStructureEditor({ kind, title: kind === "style" ? "重命名款式" : "重命名变体", submitLabel: "保存名称",
      name: kind === "style" ? target.name_es : target.review_name, styleId: targetStyle.style_id,
      styles: styles().filter((style) => kind !== "style" || style.style_id !== id).map((style) => ({id: style.style_id, name: style.name_es, variantNames: (style.variants || []).filter((v) => v.variant_id !== id).map((v) => v.review_name)})),
      lockStyle: true,
      media: assets().map((asset) => ({id:asset.media_id, name:asset.filename, url:asset.thumbnail_url})),
      mediaHint: "图片仅用于推荐名称。保存名称不会更改图片归属或变体身份。",
      onSuggest: (values) => structureFetch(`${API.session(sessionId)}/name-suggestions`, {method:"POST",body:{kind,style_id:kind === "variant" ? targetStyle.style_id : undefined,media_ids:values.media_ids.slice(0,4),expected_version:version()}}),
      onSubmit: async (values, idempotency) => {
        const action = kind === "style" ? "rename_style" : "rename_variant";
        const params = kind === "style" ? {style_id:id,name_es:values.name_es} : {variant_id:id,review_name:values.name_es};
        const result = await structureFetch(API.review(sessionId), {method:"POST",idempotency,body:reviewRequestBody(version(),action,params)});
        if (!isProjection(result)) throw new Error("保存响应不完整，请刷新确认。");
        adopt(result); return result;
      }, onClose:(result) => {if(result) renderAll();},
    });
  }
  function renameStyleFlow(styleId) { return openRenameEditor("style", styleId); }
  function renameVariantFlow(variantId) { return openRenameEditor("variant", variantId); }
  function deleteFlow(kind, id) {
    if (!window.confirm(`确认删除该${kind === "style" ? "Style" : "变体"}？此操作不可撤销。`)) {
      return Promise.resolve();
    }
    if (kind === "style") return reviewAction("delete_style", { style_id: id });
    return reviewAction("delete_variant", { variant_id: id });
  }
  function moveVariantFlow(variantId) {
    const options = styles()
      .filter((s) => !(s.variants || []).some((v) => v.variant_id === variantId))
      .map((s) => ({ value: s.style_id, label: s.name_es || s.style_id }));
    if (!options.length) {
      showError(alert, "没有其它 Style 可作为移动目标。");
      return Promise.resolve();
    }
    return pickOption("把变体移动到哪个 Style？", options).then((toStyleId) => {
      if (!toStyleId) return Promise.resolve();
      return reviewAction("move_variant", { variant_id: variantId, to_style_id: toStyleId });
    });
  }
  function mergeVariantFlow(sourceId) {
    const others = allVariantIds().filter((id) => id !== sourceId);
    if (!others.length) {
      showError(alert, "没有其它变体可作为合并目标。");
      return Promise.resolve();
    }
    return pickOption(
      "把当前变体作为来源，合并进哪个目标变体？",
      others.map((id) => ({ value: id, label: pick(findVariantById(id), "review_name", id) })),
    ).then((targetId) => {
      if (!targetId) return Promise.resolve();
      return reviewAction("merge_variants", { target_variant_id: targetId, source_variant_id: sourceId });
    });
  }
  function splitVariantFlow(variantId) {
    const name = promptZh("输入拆分出的新变体名称（new_review_name）");
    if (name == null) return Promise.resolve();
    return reviewAction("split_variant", { variant_id: variantId, new_review_name: name });
  }
  function pickOption(title, options) {
    return new Promise((resolve) => {
      const dim = el("div", { class: "choice-dim" });
      const box = el("div", { class: "choice-box", role: "dialog", "aria-label": title }, [
        el("p", { class: "choice-title", text: title }),
      ]);
      for (const opt of options) {
        const b = el("button", { type: "button", text: opt.label });
        b.addEventListener("click", () => {
          dim.remove();
          resolve(opt.value);
        });
        box.append(b);
      }
      const cancel = el("button", { type: "button", text: "取消" });
      cancel.addEventListener("click", () => {
        dim.remove();
        resolve(null);
      });
      box.append(cancel);
      dim.append(box);
      document.body.append(dim);
    });
  }

  function canTakeover() {
    return canWrite && sessionStatus() === "draft" && !proposalReady() && !aiRunning();
  }
  function openManualForm() {
    if (!canTakeover() || manualBusy) return;
    manualFormOpen = true;
    switchStep(2);
    document.getElementById("manual-name_es")?.focus();
  }
  async function takeOver(action, params) {
    if (!canTakeover() || manualBusy) return;
    const body = JSON.stringify(reviewRequestBody(version(), action, reviewActionParams(action, params)));
    if (!manualAttempt || manualAttempt.body !== body) manualAttempt = {body, key:newOpaqueId()};
    manualBusy = true;
    document.querySelectorAll("#manual-proposal-form input, #manual-proposal-form select, #manual-proposal-form button").forEach(node => { node.disabled = true; });
    manualMessage = action === "recover_proposal" ? "正在恢复已有内容，不会调用模型…" : "正在保存人工草稿…";
    renderAI();
    try {
      const data = await apiFetch(API.review(sessionId), {method:"POST", body, idempotency:manualAttempt.key});
      if (isProjection(data)) adopt(data); else await refresh();
      manualFormOpen = false;
      manualMessage = "已转入人工审核，请核对款式、变体与图片，再补齐商品内容。";
      switchStep(2, false);
    } catch (err) {
      manualMessage = action === "recover_proposal"
        ? "已有结果暂不能恢复。可填写下方信息建立人工草稿，已上传图片会保留。"
        : err.message;
      manualFormOpen = true;
      switchStep(2, false);
    } finally {
      manualBusy = false;
      renderAll();
      if (manualFormOpen) document.getElementById("manual-name_es")?.focus();
    }
  }
  function renderManualForm(body) {
    const form = el("form", {id:"manual-proposal-form", class:"manual-proposal-form"});
    form.append(el("h3", {class:"h-card", text:"建立人工草稿"}),
      el("p", {class:"muted", text:"先填写基本信息。保存后可继续新增款式、变体，分配已上传图片并补齐属性；不会调用模型。"}));
    if (manualMessage) form.append(el("p", {class:"notice", role:"status", text:manualMessage}));
    const fields = [
      ["name_es", "商品名称（西语）", "例如：Camisola para mujer"],
      ["product_key_candidate", "商品标识", "例如：camisola-mujer"],
      ["style_name", "首个款式名称（西语）", "填写款式名称"],
      ["variant_name", "首个变体名称（西语）", "例如：Azul"],
    ];
    const grid = el("div", {class:"manual-form-grid"});
    for (const [key,label,placeholder] of fields) {
      const input=el("input", {id:`manual-${key}`, name:key, type:"text", required:true, disabled:manualBusy, placeholder, maxlength:key === "product_key_candidate" ? "200" : key === "variant_name" ? "500" : "2000"});
      if (key === "product_key_candidate") input.pattern="[a-z0-9]+(-[a-z0-9]+)*";
      input.value=manualValues[key] || "";
      input.addEventListener("input",()=>{manualValues[key]=input.value;});
      grid.append(el("label", {class:"manual-form-field", for:`manual-${key}`},[el("span",{text:label}),input]));
    }
    const select=el("select", {id:"manual-product_type_key", name:"product_type_key", required:true, disabled:manualBusy});
    select.append(el("option",{value:"",text:"请选择商品类型"}));
    for (const option of productTypeOptions(pick(session,"product_types",[]))) select.append(el("option",{value:option.value,text:option.value === AUTO_CATEGORY_KEY ? "通用商品（暂不分类）" : option.label}));
    select.value=manualValues.product_type_key || "";
    select.addEventListener("change",()=>{manualValues.product_type_key=select.value;});
    grid.append(el("label", {class:"manual-form-field",for:"manual-product_type_key"},[el("span",{text:"商品类型"}),select]));
    form.append(grid,el("p",{class:"hint",text:"商品标识使用小写英文字母、数字和连字符。缺失属性会在后续审核时填写，校验通过后才能入库。"}));
    const submit=el("button", {type:"submit",class:"button button-primary",disabled:manualBusy,text:manualBusy?"正在保存…":"保存草稿并继续"});
    form.append(submit);
    form.addEventListener("submit",event=>{event.preventDefault();if(form.reportValidity()) takeOver("create_manual_proposal",manualValues);});
    body.append(form);
  }

  /* ---------- VLM 区域 ---------- */
  function fillProductTypeSelect() {
    const ptype = document.getElementById("ai-product-type");
    if (!ptype) return;
    const allOptions = productTypeOptions(pick(session, "product_types", []));
    // 组合层通常会注入通用入口；前端仍保留兜底，避免旧 release/异常投影让
    // 「生成审核稿」因下拉为空而不可用。
    if (!allOptions.some((o) => o.value === AUTO_CATEGORY_KEY)) {
      allOptions.push({ value: AUTO_CATEGORY_KEY, label: "VLM 自动分类（推荐）" });
    }
    const options = proposalReady()
      ? allOptions
      : allOptions.filter((o) => o.value === AUTO_CATEGORY_KEY);
    const sig = options.map((o) => o.value).join(",");
    if (ptype.dataset.ptypeSig === sig) return; // 目录未变：保留用户当前选择
    ptype.innerHTML = "";
    for (const o of options) ptype.append(el("option", { value: o.value, text: o.label }));
    ptype.dataset.ptypeSig = sig;
    // 当前类型来自 proposal.product_type_key（不依赖 adapter_version）。
    const current = pick(session, "proposal.product_type_key", "");
    if (current && options.some((o) => o.value === current)) {
      ptype.value = current;
    } else if (!proposalReady() && options.some((o) => o.value === AUTO_CATEGORY_KEY)) {
      ptype.value = AUTO_CATEGORY_KEY;
    }
  }

  function renderAI() {
    const ai = aiState();
    const rawStatus = ai.status || "idle";
    const zh = aiStatusZh(rawStatus);
    const running = aiRunning();
    const sessionSt = sessionStatus();

    const setText = (id, t) => {
      const node = document.getElementById(id);
      if (node) node.textContent = t == null ? "—" : String(t);
    };
    setText("ai-status-label", pick(session, "proposal_source") === "manual" && rawStatus !== "manual" ? "上次 AI 状态" : "状态");
    setText("ai-status", zh);
    const statusEl = document.getElementById("ai-status");
    if (statusEl) statusEl.className = "ai-status " + stClass(rawStatus, running);
    const badge = document.getElementById("ai-role-badge");
    if (badge) {
      const manualReview = pick(session, "proposal_source") === "manual" && !running;
      badge.textContent = manualReview ? "人工审核" : zh;
      badge.className = "badge " + (manualReview ? "badge-neutral" : badgeClass(rawStatus, running));
    }
    setText("ai-model", rawStatus === "manual" ? "人工填写（未调用模型）" : ai.model != null ? ai.model : null);
    setText("ai-started", ai.started_at != null ? ai.started_at : null);
    setText("ai-elapsed", elapsedSeconds(ai) != null ? fmtElapsed(elapsedSeconds(ai)) : null);

    const startBtn = document.getElementById("ai-start");
    const cancelBtn = document.getElementById("ai-cancel");
    const ptype = document.getElementById("ai-product-type");
    fillProductTypeSelect();
    const options = productTypeOptions(pick(session, "product_types", []));
    const hasType = ptype ? Boolean(ptype.value) && options.length > 0 : true;

    // 可启动：DRAFT/REVIEW/NEEDS_REGENERATION 且非运行中（失败/取消/成功历史状态不
    // 隐藏重跑按钮）。
    const startable = canWrite && aiStartable(sessionSt) && !running && options.length > 0 && !manualBusy;
    if (startBtn) {
      startBtn.hidden = !canWrite || !startable;
      startBtn.disabled = !startable || !hasType;
      const failedWithoutDraft = ["failed", "cancelled"].includes(rawStatus) && !proposalReady();
      startBtn.textContent = failedWithoutDraft ? "重新生成（调用模型）" : "生成审核稿";
      startBtn.classList.toggle("button-primary", !failedWithoutDraft);
      startBtn.classList.toggle("button-ghost", failedWithoutDraft);
    }
    if (cancelBtn) {
      cancelBtn.hidden = !canWrite || !running;
      cancelBtn.disabled = !canWrite || !running;
    }

    const takeover = document.getElementById("manual-takeover");
    if (takeover) takeover.hidden = !canTakeover();
    const recover = document.getElementById("manual-recover");
    if (recover) { recover.hidden = !["failed", "cancelled"].includes(rawStatus); recover.disabled = manualBusy; }
    const create = document.getElementById("manual-create");
    if (create) create.disabled = manualBusy;
    setText("manual-takeover-message", manualMessage);
    const msg =
      pick(session, "proposal_source") === "manual" && !running ? "已转入人工审核。请继续核对商品结构、图片和内容，校验通过后即可入库，无需重新生成。" :
      rawStatus === "success" ? "审核稿已生成，可到各步审核并修正；可再次生成覆盖。" + aiNormalizationMessage(ai.warnings) :
      rawStatus === "failed" ? aiFailureMessage(ai.errors) :
      rawStatus === "cancelled" ? "生成已取消，可重新生成。" :
      running ? "正在分析中：期间结构 / 内容编辑已锁定，可点击「取消生成」。" :
      rawStatus === "idle" && !proposalReady() ? "无需先选正式类型；VLM 会先自动分类。" :
      "";
    announce(document.getElementById("ai-message"), msg);

    clearTimeout(pollTimer);
    if (running) pollTimer = setTimeout(pollRun, 3000);
  }
  async function pollRun() {
    const epoch = runEpoch;
    try {
      const fresh = await apiFetch(API.session(sessionId));
      if (epoch !== runEpoch) return; // 迟到的旧结果丢弃
      adopt(fresh);
      renderAll();
    } catch {
      // 瞬时 GET 失败：只重试状态读取；保持明确的运行提示（不自动重试模型/切模型）。
      if (epoch === runEpoch && aiRunning()) {
        const statusEl = document.getElementById("ai-status");
        if (statusEl && statusEl.className.indexOf("st-running") !== -1) {
          announce(document.getElementById("ai-message"), "正在分析中：连接暂时中断，正在重试读取状态…");
        }
        clearTimeout(pollTimer);
        pollTimer = setTimeout(pollRun, 3000);
      }
    }
  }
  function runIdOf() {
    return pick(session, "ai.run_id") || pick(session, "ai_run_id") || "";
  }
  function startGeneration() {
    const ptype = document.getElementById("ai-product-type");
    const key = ptype && ptype.value ? ptype.value : AUTO_CATEGORY_KEY;
    if (aiWriteBusy) return; // 单飞：一次点击只发一次请求
    aiWriteBusy = true;
    const btn = document.getElementById("ai-start");
    if (btn) btn.disabled = true;
    runEpoch += 1;
    clearTimeout(pollTimer);
    withRefresh(() =>
      apiFetch(API.aiRuns(sessionId), {
        method: "POST",
        body: JSON.stringify(aiStartBody(version(), key)),
      }),
    ).finally(() => {
      aiWriteBusy = false;
    });
  }
  function cancelGeneration() {
    if (aiWriteBusy) return;
    aiWriteBusy = true;
    const btn = document.getElementById("ai-cancel");
    if (btn) btn.disabled = true;
    runEpoch += 1;
    clearTimeout(pollTimer);
    withRefresh(() =>
      apiFetch(API.aiCancel(sessionId, runIdOf()), {
        method: "POST",
        body: JSON.stringify(aiCancelBody(version())),
      }),
    ).finally(() => {
      aiWriteBusy = false;
    });
  }
  function stClass(st, running) {
    if (running || st === "running") return "st-running";
    return { idle: "st-idle", success: "st-success", manual: "st-success", failed: "st-failed", cancelled: "st-cancelled" }[st] || "st-running";
  }
  function badgeClass(st, running) {
    if (running || st === "running") return "badge-running";
    if (st === "success") return "badge-success";
    if (st === "failed" || st === "cancelled") return "badge-error";
    return "badge-neutral";
  }

  function fieldRepairProjection() {
    if (!Object.prototype.hasOwnProperty.call(session || {}, "field_repair")) return null;
    const value = pick(session, "field_repair", null);
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      return { invalid: true, issues: [], targets: [], history: { entries: [] } };
    }
    const issues = value.issues;
    const targets = value.targets;
    const history = value.history;
    const invalidItems = !Array.isArray(issues) || issues.some((item) => !item || typeof item !== "object")
      || !Array.isArray(targets) || targets.some((item) => !item || typeof item !== "object")
      || !history || typeof history !== "object"
      || !Array.isArray(history.entries)
      || history.entries.some((item) => !item || typeof item !== "object");
    return {
      ...value,
      invalid: invalidItems,
      issues: Array.isArray(issues) ? issues : [],
      targets: Array.isArray(targets) ? targets : [],
      history: history && typeof history === "object" && Array.isArray(history.entries)
        ? history : { entries: [] },
    };
  }

  function fieldRepairReviewable() {
    return canWrite && (sessionStatus() === "review" || sessionStatus() === "needs_regeneration");
  }

  function fieldRepairScopeText(scope) {
    return scope === "product" ? "商品"
      : scope === "style" ? "款式"
        : scope === "variant" ? "变体" : "未知范围";
  }

  function fieldRepairOwnerText(scope, styleId, variantId) {
    if (scope === "product") return "商品级";
    if (scope === "style") {
      const style = findStyle(styleId);
      return style ? `款式：${style.name_es || style.style_id}` : `款式：${styleId || "未知"}`;
    }
    if (scope === "variant") {
      const variant = findVariantById(variantId);
      return variant ? `变体：${variant.review_name || variant.variant_id}` : `变体：${variantId || "未知"}`;
    }
    return `${fieldRepairScopeText(scope)}：未知`;
  }

  function fieldRepairIssueText(issue) {
    const code = issue && typeof issue.code === "string" ? issue.code : "unknown";
    return issue && typeof issue.message_zh === "string" && issue.message_zh.trim()
      ? issue.message_zh.trim() : `字段整理问题（${code}）`;
  }

  function fieldRepairValue(issue) {
    const field = issue && issue.original_field;
    const text = fieldDisplayText(field);
    if (text) return text;
    if (issue && Object.prototype.hasOwnProperty.call(issue, "value")) {
      if (typeof issue.value === "string" && issue.value) return issue.value;
      if (issue.value != null) {
        try { return JSON.stringify(issue.value); } catch { return "（原始值不可展示）"; }
      }
    }
    return "（原始值为空或不可展示）";
  }

  function fieldRepairTargetMatches(issue, target) {
    return target && target.source_scope === issue.source_scope
      && (target.source_style_id || null) === (issue.source_style_id || null)
      && (target.source_variant_id || null) === (issue.source_variant_id || null)
      && target.source_field_key === issue.field_key;
  }

  function fieldRepairTargetText(target) {
    const label = typeof target.target_label_zh === "string" && target.target_label_zh.trim()
      ? target.target_label_zh.trim()
      : typeof target.label_zh === "string" && target.label_zh.trim()
        ? target.label_zh.trim() : "字段（名称未提供）";
    return `${fieldRepairOwnerText(target.target_scope, target.target_style_id, target.target_variant_id)} · ${label}`;
  }

  function fieldRepairActionText(action) {
    return action === "map" ? "确认映射"
      : action === "note" ? "保留为审核备注"
        : action === "ignore" ? "忽略（保留原值）"
          : action === "defer" ? "待补充（原始信息已保留）" : "已执行整理";
  }

  function fieldRepairHistoryText(entry) {
    if (entry && entry.action === "generic_upgrade") {
      const oldVersion = entry.old_adapter_version || "旧规则";
      const newVersion = entry.new_adapter_version || "新规则";
      return `已完成通用字段规则整理：${oldVersion} → ${newVersion}`;
    }
    const owner = fieldRepairOwnerText(entry && entry.source_scope,
      entry && entry.source_style_id, entry && entry.source_variant_id);
    const field = entry && entry.original_field;
    const key = field && field.field_key ? field.field_key : entry && entry.source_field_key;
    return `${fieldRepairActionText(entry && entry.action)} · ${owner} · ${key || "字段"} · 原始值：${fieldRepairValue({ original_field: field })}`;
  }

  function renderFieldRepairPanel() {
    const repair = fieldRepairProjection();
    if (!repair) return null;
    const box = el("section", { class: "field-repair-panel", id: "field-repair-panel" });
    box.append(el("h3", { class: "h-card", text: "需要整理的字段" }));
    box.append(el("p", {
      class: "muted",
      text: "自动整理会分别保留材料成分与外观纹理等不同事实。可选补充项可稍后处理；关键 SKU 与必填项仍需完成。",
    }));
    if (repair.invalid) {
      box.append(el("p", { class: "alert alert-error", text: "字段整理诊断格式异常，请重新读取页面或联系管理员。" }));
      return box;
    }
    const reviewable = fieldRepairReviewable();
    if (!reviewable) {
      box.append(el("p", {
        class: "muted",
        text: canWrite
          ? "当前会话状态暂不能整理字段；进入待审核后可继续处理。"
          : "只读角色：可以查看字段问题与历史，但不能执行整理。",
      }));
    }
    if (repair.upgrade_available || Number(repair.auto_change_count) > 0) {
      const count = Number(repair.auto_change_count);
      const autoButton = el("button", {
        class: "button button-primary write-action",
        type: "button",
        text: repair.upgrade_available ? "更新通用字段规则并自动整理"
          : count > 0 ? `自动整理无歧义字段（${count}项）` : "自动整理无歧义字段",
        disabled: !reviewable,
        "data-business-disabled": reviewable ? "0" : "1",
      });
      const autoError = el("p", { class: "field-error", hidden: true });
      let busy = false;
      autoButton.addEventListener("click", async () => {
        if (busy || !reviewable) return;
        busy = true;
        autoButton.disabled = true;
        autoButton.setAttribute("data-business-disabled", "1");
        clearError(autoError);
        try {
          const data = await reviewAction("auto_repair_fields", {});
          if (isProjection(data)) adopt(data);
          else await refresh();
          await runValidate();
        } catch (err) {
          showError(autoError, err.message);
          busy = false;
          autoButton.disabled = false;
          autoButton.setAttribute("data-business-disabled", reviewable ? "0" : "1");
        }
      });
      box.append(el("div", { class: "button-row" }, [autoButton]), autoError);
    }
    for (const issue of repair.issues) {
      if (!issue || typeof issue !== "object") continue;
      const card = el("article", { class: "field-repair-item" });
      const label = issue.original_field && issue.original_field.label_zh
        ? issue.original_field.label_zh : issue.field_key || "字段";
      card.append(
        el("h4", { class: "field-name", text: `${fieldRepairOwnerText(issue.source_scope, issue.source_style_id, issue.source_variant_id)} · ${label}` }),
        el("p", { class: "field-explain", text: fieldRepairIssueText(issue) }),
        el("p", { class: "field-basis", text: `原始值：${fieldRepairValue(issue)}（${issue.field_key || "字段 key 未知"}）` }),
      );
      const targets = repair.targets.filter((target) => fieldRepairTargetMatches(issue, target));
      const allowedActions = allowedFieldRepairActions(issue);
      const hasMap = allowedActions.includes("map");
      let select = null;
      if (hasMap) {
        select = el("select", {
          class: "field-repair-target",
          disabled: !reviewable,
          "data-business-disabled": reviewable ? "0" : "1",
        });
        select.append(el("option", {
          value: "",
          text: targets.length ? "选择合法目标后确认映射" : "没有可确认的无歧义目标",
        }));
        targets.forEach((target, index) => {
          select.append(el("option", { value: String(index), text: fieldRepairTargetText(target) }));
        });
      }
      const actionRow = el("div", { class: "button-row" });
      const errorLine = el("p", { class: "field-error", hidden: true });
      const actionButtons = [];
      const mapButton = el("button", {
        class: "button button-ghost write-action",
        type: "button",
        text: "确认映射",
        hidden: !hasMap,
        disabled: !reviewable || !hasMap || !targets.length,
        "data-business-disabled": "1",
      });
      const noteButton = el("button", {
        class: "button button-ghost write-action",
        type: "button",
        text: "保留为审核备注",
        hidden: !allowedActions.includes("note"),
        disabled: !reviewable || !allowedActions.includes("note"),
        "data-business-disabled": reviewable ? "0" : "1",
      });
      const ignoreButton = el("button", {
        class: "button button-ghost write-action",
        type: "button",
        text: "忽略（保留原值）",
        hidden: !allowedActions.includes("ignore"),
        disabled: !reviewable || !allowedActions.includes("ignore"),
        "data-business-disabled": reviewable ? "0" : "1",
      });
      const deferButton = el("button", {
        class: "button button-ghost write-action",
        type: "button",
        text: "稍后补充，继续入库",
        hidden: !allowedActions.includes("defer"),
        disabled: !reviewable || !allowedActions.includes("defer"),
        "data-business-disabled": reviewable && allowedActions.includes("defer") ? "0" : "1",
      });
      [mapButton, noteButton, ignoreButton, deferButton].forEach((button) => {
        if (!button.hidden) actionButtons.push(button);
      });
      let busy = false;
      const runAction = async (action, target) => {
        if (busy || !reviewable || !allowedActions.includes(action)) return;
        busy = true;
        actionButtons.forEach((button) => {
          button.disabled = true;
          button.setAttribute("data-business-disabled", "1");
        });
        clearError(errorLine);
        const params = {
          source_scope: issue.source_scope,
          source_field_key: issue.field_key,
          action,
        };
        if (issue.source_style_id != null) params.source_style_id = issue.source_style_id;
        if (issue.source_variant_id != null) params.source_variant_id = issue.source_variant_id;
        if (action === "map" && target) {
          params.target_scope = target.target_scope;
          params.target_field_key = target.target_field_key;
          if (target.target_style_id != null) params.target_style_id = target.target_style_id;
          if (target.target_variant_id != null) params.target_variant_id = target.target_variant_id;
        }
        try {
          const data = await reviewAction("resolve_field", params);
          if (isProjection(data)) adopt(data);
          else await refresh();
          await runValidate();
        } catch (err) {
          showError(errorLine, err.message);
          busy = false;
          actionButtons.forEach((button) => {
            const enabled = button === mapButton ? targets.length > 0 && Boolean(select && select.value) : true;
            button.disabled = !reviewable || !enabled;
            button.setAttribute("data-business-disabled", !reviewable || !enabled ? "1" : "0");
          });
        }
      };
      if (select) select.addEventListener("change", () => {
        if (!busy) {
          mapButton.disabled = !reviewable || !select.value;
          mapButton.setAttribute("data-business-disabled", !reviewable || !select.value ? "1" : "0");
        }
      });
      mapButton.addEventListener("click", () => {
        if (!select || !select.value) {
          showError(errorLine, "请先选择一个合法目标后再确认映射。");
          return;
        }
        const index = Number(select.value);
        const target = Number.isInteger(index) && index >= 0 ? targets[index] : null;
        if (!target) {
          showError(errorLine, "所选字段目标无效，请重新选择后再试。");
          return;
        }
        runAction("map", target);
      });
      noteButton.addEventListener("click", () => runAction("note", null));
      ignoreButton.addEventListener("click", () => runAction("ignore", null));
      deferButton.addEventListener("click", () => runAction("defer", null));
      actionRow.append(...actionButtons);
      if (select) card.append(select);
      if (actionButtons.length) card.append(actionRow);
      card.append(errorLine);
      box.append(card);
    }
    const historyEntries = repair.history.entries;
    if (historyEntries.length) {
      const details = el("details", { class: "field-repair-history" });
      details.append(el("summary", { text: `已执行整理记录（${historyEntries.length}）` }));
      const list = el("ul", { class: "issue-list" });
      for (const entry of historyEntries) {
        if (entry && typeof entry === "object") list.append(el("li", { text: fieldRepairHistoryText(entry) }));
      }
      details.append(list);
      box.append(details);
    }
    if (!repair.issues.length && !repair.upgrade_available
        && Number(repair.auto_change_count) <= 0 && !historyEntries.length) {
      box.append(el("p", { class: "muted", text: "当前没有需要整理的字段。" }));
    }
    return box;
  }

  /* ---------- 商品内容步（Step3） ---------- */
  function renderContentPanel(body) {
    if (!proposalReady()) {
      body.append(el("div", { class: "empty-state", text: "暂无内容草稿。可选择右侧「继续人工填写」，建立草稿后在这里编辑内容。" }));
      return;
    }
    const prop = proposal();
    body.append(el("p", { class: "muted", text: "字段正式值以西班牙语为主；中文为字段名 / 解释 / 依据，含置信度（高 / 中 / 低）、警告与已人工修改标记。" }));

    // 三个顶层建议值对所有角色渲染（Viewer 只读可见但不可编辑；既有 ReviewAction，
    // 不发明新合同）。行内输入以 disabled: !canWrite 创建，前端绝不因 VLM 状态解锁只读。
    body.append(topValueRow("商品名称（name_es）", prop.name_es, "edit_product_name", (v) => ({ name_es: v }), "建议商品名称（西语为主）"));
    body.append(topValueRow("商品 key 候选（product_key_candidate）", prop.product_key_candidate, "edit_product_key_candidate", (v) => ({ product_key_candidate: v }), "建议机器标识（kebab-case）"));
    body.append(topValueRow("初始主图版本名（initial_hero_version_name）", prop.initial_hero_version_name, "edit_initial_hero_version_name", (v) => ({ initial_hero_version_name: v }), "首个主图版本名称"));

    // Product Type：对所有角色展示当前选项/值；仅 canWrite 渲染「应用类型」按钮与
    // 切换警示（Viewer 只读可见当前类型）。
    const ptypeRow = el("div", { class: "field-row" }, [
      el("div", { class: "field-top" }, [
        el("span", { class: "field-name", text: "商品类型（Product Type）" }),
        canWrite ? el("span", { class: "tag tag-regen", text: "切换需重新生成" }) : null,
      ]),
      el("p", {
        class: "field-explain",
        text: canWrite
          ? "切换商品类型会作废当前类型字段并要求重新生成审核稿。"
          : "当前商品类型（只读展示；本角色不可切换）。",
      }),
    ]);
    const ptypeSelect = el("select", { "data-ptype": "1", "data-intake-product-type": "1", disabled: !canWrite });
    const typeOptions = productTypeOptions(
      pick(session, "product_types", []),
      pick(session, "category_catalog", []),
    );
    for (const o of typeOptions) ptypeSelect.append(el("option", { value: o.value, text: o.label }));
    const currentType = prop.product_type_key || "";
    if (currentType && !typeOptions.some((o) => o.value === currentType)) {
      ptypeSelect.append(el("option", { value: currentType, text: currentType }));
    }
    ptypeSelect.value = currentType || (ptypeSelect.options.length ? ptypeSelect.options[0].value : "");
    ptypeRow.append(ptypeSelect);
    // VLM 初始品类候选（只读）：通用兼容类目时让用户看到 LLM 识别结果。
    // 仅展示文本：不进入 select 选项，也不作为 switch_product_type 的可提交值，
    // 更不作为渠道 category ID（正式类型仍由用户显式选择）。
    const candidateText = productTypeCandidateText(
      prop.product_type_candidate, prop.product_type_candidate_label_es);
    if (candidateText) {
      ptypeRow.append(el("p", { class: "field-explain" }, [
        el("span", { class: "muted", text: "VLM 识别品类（候选参考）：" }),
        el("strong", { text: candidateText }),
      ]));
    }
    const confidence = productTypeConfidenceText(prop.product_type_confidence);
    const reason = typeof prop.product_type_reason === "string" ? prop.product_type_reason.trim() : "";
    const matchStatus = productTypeMatchStatusText(prop.product_type_match_status);
    ptypeRow.append(el("p", { class: "field-explain product-type-assessment" }, [
      el("span", { class: "muted", text: `VLM 置信度：${confidence} · 匹配状态：${matchStatus}` }),
      reason ? el("span", { class: "muted", text: ` · 理由：${reason}` }) : null,
    ]));
    if (canWrite) {
      const apply = el("button", { class: "button button-ghost write-action", type: "button", text: "应用类型" });
      apply.addEventListener("click", () => {
        if (!ptypeSelect.value) return;
        if (ptypeSelect.value === currentType) {
          showError(alert, "已是当前商品类型。");
          return;
        }
        if (!window.confirm("切换商品类型将作废当前类型字段并要求重新生成审核稿，是否继续？")) return;
        withRefresh(() => reviewAction("switch_product_type", { product_type_key: ptypeSelect.value }));
      });
      ptypeRow.append(el("div", { class: "button-row" }, [apply]));
    }
    body.append(ptypeRow);

    const fieldRepair = renderFieldRepairPanel();
    if (fieldRepair) body.append(fieldRepair);

    body.append(sectionBlock("商品（product）字段", prop.product_fields || [], "product", null, null));
    for (const style of styles()) {
      const styleFields = style.fields || [];
      if (styleFields.length) {
        body.append(sectionBlock(`Style：${style.name_es || style.style_id}`, styleFields, "style", style.style_id, null));
      }
      for (const v of style.variants || []) {
        body.append(variantContentBlock(v));
      }
    }
    document.dispatchEvent(new Event("intake:content-rendered"));
  }

  //: 颜色/尺码 置信度 / 警告 / 已人工修改 标签（对 Viewer/Editor 均渲染；只读展示来源）。
  function dimensionTags(dim) {
    dim = dim || {};
    const tags = [];
    const conf = dim.confidence;
    if (conf && pick(session, "proposal_source") !== "manual") {
      const cls = conf === "high" ? "conf-high" : conf === "low" ? "conf-low" : "conf-mid";
      const zh = DIMENSION_CONF_ZH[conf] || "置信度中";
      tags.push(el("span", { class: "tag " + cls, text: zh }));
    }
    if (dim.manually_edited) tags.push(el("span", { class: "tag tag-edited", text: "已人工修改" }));
    (dim.warning_codes || []).forEach(() => tags.push(el("span", { class: "tag tag-warning", text: "警告" })));
    return tags;
  }

  //: 颜色 / 尺码 审核卡：对所有角色渲染当前西语值、VLM 原建议 / 依据 / 置信度 / 警告 /
  //: 已人工修改来源；仅 Editor 渲染人工修正控件，Viewer 只读永远无编辑控件。
  function dimensionRow(v, kind, labelZh) {
    // 整维可能是 D1 合法 null（color:null / size:null）：显式要求 v[kind] 非 null、类型
    // 为 object 且非数组，否则用空对象——绝不对 null 取属性抛 TypeError。
    const rawDim = v && v[kind];
    const dim = rawDim !== null && typeof rawDim === "object" && !Array.isArray(rawDim) ? rawDim : {};
    const action = "edit_variant_" + kind;
    const box = el("div", { class: "dim-row" });
    box.append(
      el("div", { class: "field-top" }, [
        el("span", { class: "field-name", text: labelZh }),
        el("span", { class: "field-tags" }, dimensionTags(dim)),
      ]),
      el("p", { class: "dim-current" }, [
        el("span", { class: "muted", text: "当前值（西语为主）：" }),
        el("strong", { text: dimensionCurrentText(dim) }),
      ]),
    );
    const source = dimensionAuditText(dim);
    if (source) box.append(el("p", { class: "field-basis", text: source }));
    if (!canWrite) return box; // Viewer：只读可见，绝不渲染编辑控件（永不解锁）

    const hint = el("p", {
      class: "field-explain",
      text: kind === "color"
        ? "code（内部标识）不允许空格，仅可用字母 / 数字 / . _ -；label_es 为西语颜色名（可含空格）。"
        : "code（内部标识）不允许空格，仅可用字母 / 数字 / . _ -；label_es 为西语尺码名（可含空格）。",
    });
    const codeInput = el("input", { type: "text", disabled: !canWrite, placeholder: "code" });
    const labelInput = el("input", { type: "text", disabled: !canWrite, placeholder: "label_es（西语）" });
    const na = el("input", { type: "checkbox", disabled: !canWrite });
    // 整维 null / current:null → 不适用；对象缺省 code/label 容错置空（控件可正常构造）。
    const draft = dimensionEditorDefaults(dim);
    codeInput.value = draft.code;
    labelInput.value = draft.labelEs;
    na.checked = draft.notApplicable;
    const saveBtn = el("button", { class: "button button-ghost write-action", type: "button", text: "保存修正" });
    const errLine = el("p", { class: "field-error", hidden: true });
    const edit = el("div", { class: "dim-edit" }, [
      hint,
      el("div", { class: "dim-fields" }, [codeInput, labelInput]),
      el("label", { class: "checkbox-row dim-na" }, [
        na,
        el("span", { text: "不适用（清空该维度为不适用，VLM 原建议保留为参考）" }),
      ]),
      el("div", { class: "button-row" }, [saveBtn]),
      errLine,
    ]);
    // 单飞：一次用户确认只发一次动作；成功采纳完整投影并保持当前步；失败只显示安全
    // 中文错误（showError 文案均来自白名单，绝不回显用户输入或服务端正文）。
    let busy = false;
    saveBtn.addEventListener("click", () => {
      if (busy) return;
      if (!isOpaqueToken(v.variant_id)) {
        showError(errLine, "缺少该变体的有效标识，无法保存该维度。");
        return;
      }
      const naChecked = na.checked;
      if (!naChecked) {
        const code = codeInput.value.trim();
        if (!dimensionCodeValid(code)) {
          showError(errLine, "code 不允许空格且不能为空（仅字母 / 数字 / . _ -）。");
          return;
        }
        if (!dimensionLabelValid(labelInput.value.trim())) {
          showError(errLine, "请填写西班牙语标签 label_es（不可为空）。");
          return;
        }
      }
      clearError(errLine);
      busy = true;
      saveBtn.disabled = true;
      const current = naChecked ? null : { code: codeInput.value.trim(), label_es: labelInput.value.trim() };
      withRefresh(() => reviewAction(action, { variant_id: v.variant_id, current })).finally(() => {
        busy = false;
        saveBtn.disabled = false;
      });
    });
    box.append(edit);
    return box;
  }

  //: 每个 Variant 的内容块：颜色 / 尺码 维度审核卡 + 该变体的内容字段行。
  function variantContentBlock(v) {
    const name = pick(v, "review_name") || v.variant_id || "（未命名变体）";
    const box = el("div", { class: "content-section" }, [
      el("h3", { class: "h-card", text: `变体：${name} · 颜色 / 尺码与内容` }),
    ]);
    const dims = el("div", { class: "dimension-grid" });
    dims.append(dimensionRow(v, "color", "颜色（color）"));
    dims.append(dimensionRow(v, "size", "尺码（size）"));
    box.append(dims);
    const vf = v.fields || [];
    if (!vf.length) {
      box.append(el("p", { class: "field-note", text: "本变体暂无其它内容字段。" }));
    } else {
      for (const f of vf) box.append(fieldRow(f, "variant", null, v.variant_id));
    }
    return box;
  }

  function topValueRow(labelZh, value, action, toArgs, explain) {
    const box = el("div", { class: "field-row" }, [
      el("div", { class: "field-top" }, [el("span", { class: "field-name", text: labelZh })]),
      el("p", { class: "field-explain", text: explain || "" }),
    ]);
    const input = el("input", { type: "text", disabled: !canWrite });
    if (action === "edit_product_name") input.setAttribute("data-intake-product-name", "1");
    input.value = value || "";
    input.addEventListener("change", () => {
      if (!canWrite) return;
      withRefresh(() => reviewAction(action, toArgs(input.value)));
    });
    box.append(input);
    return box;
  }

  function sectionBlock(title, fields, scope, styleId, variantId) {
    const box = el("div", { class: "content-section" });
    box.append(el("h3", { class: "h-card", text: title }));
    if (!fields.length) {
      box.append(el("div", { class: "empty-state", text: "暂无字段。" }));
      return box;
    }
    for (const f of fields) box.append(fieldRow(f, scope, styleId, variantId));
    return box;
  }

  function fieldRow(field, scope, styleId, variantId) {
    const box = el("div", { class: "field-row", "data-field": pick(field, "field_key") });
    const top = el("div", { class: "field-top" }, [
      el("span", { class: "field-name", text: pick(field, "label_zh", pick(field, "field_key", "字段")) }),
    ]);
    const tags = [];
    const conf = pick(field, "confidence");
    if (conf && pick(session, "proposal_source") !== "manual") {
      const cls = conf === "high" ? "conf-high" : conf === "low" ? "conf-low" : "conf-mid";
      tags.push(el("span", { class: "tag " + cls, text: { high: "置信度高", medium: "置信度中", mid: "置信度中", low: "置信度低" }[conf] || "置信度中" }));
    }
    if (pick(field, "manually_edited")) tags.push(el("span", { class: "tag tag-edited", text: "已人工修改" }));
    (field.warning_codes || []).forEach((code) => {
      if (code === "manual_field_pending") {
        if (!pick(field, "manually_edited")) tags.push(el("span", { class: "tag", text: "待填写" }));
      } else tags.push(el("span", { class: "tag tag-warning", text: "警告" }));
    });
    top.append(el("span", { class: "field-tags" }, tags));
    box.append(top);
    if (pick(field, "explanation_zh")) box.append(el("p", { class: "field-explain", text: field.explanation_zh }));
    if (Array.isArray(field.evidence) && field.evidence.length) {
      box.append(el("p", { class: "field-basis", text: "依据：" + field.evidence.map((ev) => ev.summary_zh || "").filter(Boolean).join("；") }));
    }
    const input = el("input", { type: "text", disabled: !canWrite });
    input.value = fieldDisplayText(field);
    input.addEventListener("change", () => {
      if (!canWrite) return;
      withRefresh(() =>
        reviewAction("edit_field", {
          field_key: field.field_key,
          original_value_json: field.value_json,
          manual_source: pick(session, "proposal_source") === "manual",
          value: input.value,
          scope,
          style_id: scope === "style" ? styleId : undefined,
          variant_id: scope === "variant" ? variantId : undefined,
        }),
      );
    });
    box.append(input);
    return box;
  }

  /* ---------- 检查步（Step4） ---------- */
  // 进入第 4 步不自动 POST validate（尤其 Viewer 导航零写请求）；只由「重新校验」
  // 按钮执行。校验/写响应均返回完整投影，直接采纳并更新版本与幂等状态。
  async function runValidate() {
    try {
      const data = await apiFetch(API.validate(sessionId), {
        method: "POST",
        body: JSON.stringify(validateBody(version())),
      });
      if (isProjection(data)) {
        adopt(data);
        renderAll();
      } else {
        await refresh();
      }
    } catch (err) {
      checkError = err.message;
      clearError(alert);
      renderAll();
    }
  }

  function renderCheckPanel(body) {
    if (!proposalReady()) {
      body.append(el("div", { class: "empty-state", text: "请先生成审核稿。" }));
      return;
    }
    const diag = diagnostics(); // {errors:[code], warnings:[code], structure_issues:[...]}
    const errorCodes = Array.isArray(diag.errors) ? diag.errors : [];
    const warningCodes = Array.isArray(diag.warnings) ? diag.warnings : [];
    const structureIssues = Array.isArray(diag.structure_issues) ? diag.structure_issues : [];
    const missingIssues = missingMediaIssues();
    const skuPreflight = Array.isArray(diag.sku_preflight) ? diag.sku_preflight : [];
    const fieldRepair = fieldRepairProjection();
    const fieldRepairBlocked = Boolean(fieldRepair && (
      fieldRepair.invalid || fieldRepair.issues.length > 0 || fieldRepair.upgrade_available
      || Number(fieldRepair.auto_change_count) > 0
    ));
    const deferredFieldCount = fieldRepair && !fieldRepair.invalid
      ? fieldRepair.history.entries.filter((entry) => entry && entry.action === "defer").length : 0;
    const styleCount = styles().length;
    const variantCount = allVariantIds().length;
    const mediaCount = assets().length;
    const mainName = pick(proposal(), "initial_hero_version_name");

    body.append(el("div", { class: "summary-strip" }, [
      chip(`Style ${styleCount}`),
      chip(`变体 ${variantCount}`),
      chip(`素材 ${mediaCount}`),
      chip(`初始主图版本 ${mainName || "—"}`),
      chip(`诊断 · 错误 ${errorCodes.length}`),
      chip(`诊断 · 警告 ${warningCodes.length}`),
      ...(missingIssues.length ? [el("span", { class: "summary-chip summary-chip-error", text: `缺图 ${missingIssues.length}`, role: "status", "aria-label": `缺少 ${missingIssues.length} 项主图或详情图` })] : []),
    ]));

    const lists = el("div", { class: "check-lists" });
    lists.append(
      el("div", { class: "check-col" }, [
        el("h3", { text: "错误（Error）" }),
        codeIssueList(errorCodes, "error", structureIssues, skuPreflight),
      ]),
      el("div", { class: "check-col" }, [
        el("h3", { text: "警告（Warning）" }),
        codeIssueList(warningCodes, "warning"),
      ]),
    );
    body.append(lists);
    if (missingIssues.length) {
      const missingPanel = el("section", { class: "missing-media-list", "aria-labelledby": "missing-media-title" });
      missingPanel.append(
        el("h3", { id: "missing-media-title", text: `待补图片（${missingIssues.length}）` }),
        el("p", { class: "missing-media-hint", text: "以下项目来自当前服务端诊断；选择一项可直接定位到对应变体和图片角色。" }),
      );
      const list = el("ul", { class: "issue-list" });
      for (const issue of missingIssues) {
        const style = findStyle(issue.style_id);
        const variant = findVariantById(issue.variant_id);
        const name = style && variant ? variantDisplayName(style, variant) : (variant && variant.review_name) || issue.variant_id;
        const roleName = issue.role === "hero" ? "主图" : "详情图";
        const jump = el("button", {
          class: "missing-media-jump",
          type: "button",
          text: `${name} · 缺少${roleName} · 定位补图`,
          "aria-label": `${name}缺少${roleName}，切换到商品结构并定位图片操作`,
        });
        jump.addEventListener("click", () => jumpToMissingMedia(issue));
        list.append(el("li", { class: "issue-error" }, [
          el("span", { class: "issue-glyph", "aria-hidden": "true", text: "✕" }),
          jump,
        ]));
      }
      missingPanel.append(list);
      body.append(missingPanel);
    }
    const fieldRepairPanel = renderFieldRepairPanel();
    if (fieldRepairPanel) body.append(fieldRepairPanel);
    const recoverySource = pick(session, "recovery.source_session_id", "");
    const recoveryUrl = recoverySourceUrl(recoverySource);
    if (recoveryUrl) {
      body.append(el("p", { class: "notice notice-info" }, [
        el("span", { text: "本审核稿来自失败入库返审，原记录：" }),
        el("a", { href: recoveryUrl, text: "查看原入库记录" }),
      ]));
    }
    if (sessionStatus() === "applying" && canWrite) {
      const recoverButton = el("button", {
        class: "button button-ghost write-action",
        type: "button",
        text: "修正失败入库",
      });
      recoverButton.addEventListener("click", async () => {
        recoverButton.disabled = true;
        try {
          const data = await apiFetch(API.recoveryReview(sessionId), {
            method: "POST",
            body: JSON.stringify({ expected_version: version() }),
          });
          const childId = pick(data, "session_id");
          if (!isOpaqueToken(childId)) throw new Error("返审会话标识无效，请稍后重试");
          window.location.assign(`/intake/${encodeURIComponent(childId)}`);
        } catch (err) {
          checkError = err.message;
          clearError(alert);
          renderAll();
        }
      });
      body.append(el("div", { class: "button-row" }, [recoverButton]));
    }
    if (canWrite) {
      const recheck = el("button", { class: "button button-ghost write-action", type: "button", text: "重新校验" });
      recheck.addEventListener("click", () => runValidate());
      body.append(el("div", { class: "button-row" }, [
        recheck,
        el("span", { class: "muted", text: "页面载入与进入本步不会自动校验；以诊断为准。" }),
      ]));
    }

    const gate = el("div", { class: "apply-gate" });
    if (checkError) gate.append(el("p", { class: "alert alert-error", role: "alert", text: checkError }));
    if (errorCodes.length) gate.append(el("p", { class: "alert alert-error", text: "存在错误，暂不能入库，请先修正。" }));
    if (missingIssues.length) {
      const locate = el("button", {
        class: "button button-ghost missing-media-jump",
        type: "button",
        text: `定位商品结构缺图（${missingIssues.length}）`,
      });
      locate.addEventListener("click", () => jumpToMissingMedia(missingIssues[0]));
      gate.append(el("p", { class: "alert alert-error missing-media-blocker", role: "alert", text: `商品结构仍缺少 ${missingIssues.length} 项主图或详情图，暂不能入库。` }), locate);
    }
    if (fieldRepairBlocked) {
      gate.append(el("p", {
        class: "alert alert-error",
        text: fieldRepair && fieldRepair.invalid
          ? "字段整理诊断不可用，暂不能入库，请重新读取页面。"
          : `还需处理${fieldRepair.issues.length}项字段问题；请在上方“需要整理的字段”区域完成处理。`,
      }));
      if (fieldRepair && !fieldRepair.invalid) {
        gate.append(el("a", { href: "#field-repair-panel", text: "定位字段整理面板" }));
      }
    } else if (!errorCodes.length && deferredFieldCount > 0) {
      gate.append(el("p", {
        class: "notice notice-info",
        text: `可以入库，有${deferredFieldCount}项待补充。`,
      }));
    }
    if (!canWrite) {
      gate.append(el("p", { class: "muted", text: "只读角色：无法执行入库操作。" }));
      body.append(gate);
      return;
    }
    const warnInput = el("input", { type: "checkbox", id: "warn-confirm", disabled: !warningCodes.length });
    gate.append(
      el("div", { class: "checkbox-row" }, [
        warnInput,
        el("label", { for: "warn-confirm", text: warningCodes.length ? "我已了解上述警告并确认继续" : "无警告" }),
      ]),
    );
    const applyBtn = el("button", { class: "button button-primary write-action", type: "button", text: "确认并入库" });
    function blocked() {
      return sessionStatus() !== "review"
        || errorCodes.length > 0
        || fieldRepairBlocked
        || (warningCodes.length > 0 && !warnInput.checked);
    }
    function setApplyDisabled(disabled) {
      applyBtn.setAttribute("data-business-disabled", disabled ? "1" : "0");
      applyBtn.disabled = disabled;
    }
    setApplyDisabled(blocked());
    warnInput.addEventListener("change", () => {
      setApplyDisabled(blocked());
    });
    applyBtn.addEventListener("click", async () => {
      if (blocked()) return;
      announce(alert, "正在入库，请勿重复提交…");
      setApplyDisabled(true);
      try {
        // Apply 前重新刷新一次确定性诊断，清除用户补图后仍留在 Proposal 上的旧结构码。
        // 新增 warning 不自动确认；成功校验且 warning 未变化时沿用用户当前确认。
        const priorWarnings = warningCodes.slice();
        let validationDecision = "continue";
        // APPLYING/APPLIED 是恢复/清理路径，不能调用只允许 REVIEW 的 validate。
        if (sessionStatus() === "review") {
          const validated = await apiFetch(API.validate(sessionId), {
            method: "POST",
            body: JSON.stringify(validateBody(version())),
          });
          if (!isProjection(validated)) {
            await refresh();
            return;
          }
          adopt(validated);
        }
        const refreshedDiagnostics = diagnostics();
        const refreshedErrors = Array.isArray(refreshedDiagnostics.errors)
          ? refreshedDiagnostics.errors : [];
        const refreshedWarnings = Array.isArray(refreshedDiagnostics.warnings)
          ? refreshedDiagnostics.warnings : [];
        validationDecision = applyValidationDecision({
          status: sessionStatus(),
          projection: true,
          priorWarnings,
          nextErrors: refreshedErrors,
          nextWarnings: refreshedWarnings,
        });
        if (validationDecision === "blocked") {
          renderAll();
          return;
        }
        const data = await apiFetch(API.apply(sessionId), {
          method: "POST",
          idempotency: applyIdem || newOpaqueId(),
          body: JSON.stringify(
            applyBody(version(), warningCodes.length === 0 || warnInput.checked),
          ),
        });
        // 入库与渠道发布分离：成功后先查看正式商品。
        const productKey = pick(data, "product_key");
        const target = appliedProductUrl(productKey);
        if (target) {
          window.location.assign(target);
          return;
        }
        announce(alert, "入库成功：已写入正式商品。");
        await refresh();
      } catch (err) {
        // Apply 可能已经把服务端 Session 推进到 APPLYING，而本地仍停留在 REVIEW。
        // 只读 GET 一次确认权威状态；确认失败时不给出可误导的旧状态，也不自动重试 Apply。
        let latestConfirmed = false;
        try {
          const latest = await apiFetch(API.session(sessionId));
          if (isProjection(latest)) {
            adopt(latest);
            latestConfirmed = true;
          }
        } catch (_) {
          // 下面使用固定状态提示，不回显第二次 GET 的异常正文。
        }
        checkError = latestConfirmed
          ? applyErrorText(sessionStatus(), err.message)
          : "未能确认最新入库状态，请稍后重试。";
        clearError(alert);
        renderAll();
      }
    });
    gate.append(applyBtn);
    body.append(gate);
  }

  function codeIssueList(codes, kind, structureIssues = [], skuPreflight = []) {
    const ul = el("ul", { class: "issue-list" });
    if (!codes || !codes.length) {
      ul.append(el("li", { class: "issue-" + kind, text: kind === "error" ? "无错误" : "无警告" }));
      return ul;
    }
    for (const code of codes) {
      if (code === "sku_preflight_duplicate") {
        const related = skuPreflight.filter((item) => item && item.code === code);
        if (related.length) {
          for (const diagnostic of related) {
            ul.append(el("li", { class: "issue-" + kind }, [
              el("span", { class: "issue-glyph", "aria-hidden": "true", text: kind === "error" ? "✕" : "!" }),
              el("span", { text: skuPreflightIssueText(diagnostic, allVariants()) }),
            ]));
          }
          continue;
        }
      }
      const related = structureIssues.filter((item) => item && item.code === code);
      const text = related.length
        ? related.map(structureIssueText).join("；")
        : diagnosticsZh(code);
      ul.append(
        el("li", { class: "issue-" + kind }, [
          el("span", { class: "issue-glyph", "aria-hidden": "true", text: kind === "error" ? "✕" : "!" }),
          el("span", { text }),
        ]),
      );
    }
    return ul;
  }
  function allVariants() {
    const out = [];
    for (const style of styles()) for (const variant of style.variants || []) out.push(variant);
    return out;
  }
  function structureIssueText(issue) {
    const names = [];
    const style = findStyle(issue.style_id);
    const variant = findVariantById(issue.variant_id);
    if (style && typeof style.name_es === "string" && style.name_es) names.push(style.name_es);
    if (variant && typeof variant.review_name === "string" && variant.review_name) names.push(variant.review_name);
    const base = issue.code === "variant_missing_hero_media" || issue.code === "variant_missing_detail_media"
      ? `${diagnosticsZh(issue.code)}，请到商品结构补齐图片后再入库`
      : diagnosticsZh(issue.code);
    return names.length ? `${base}（${names.join(" / ")}）` : base;
  }
  function jumpToMissingMedia(issue) {
    if (!issue || !findVariantById(issue.variant_id)) return;
    selectedVariantId = issue.variant_id;
    switchStep(2);
    renderActive();
    const roleButton = document.querySelector(`[data-role-target='${issue.role}'] .missing-media-action`);
    const mediaAction = document.querySelector(`#intake-unused-media button[data-media-role='${issue.role}']`);
    const uploadAction = document.querySelector(".media-upload-control .button");
    (mediaAction || uploadAction || roleButton)?.focus({ preventScroll: true });
    (mediaAction || uploadAction || roleButton)?.scrollIntoView({ behavior: "smooth", block: "center" });
  }
  function chip(text) {
    return el("span", { class: "summary-chip", text });
  }

  /* ---------- 事件绑定 ---------- */
  const lock = el("div", { id: "edit-lock-note", class: "notice notice-readonly", hidden: true }, [
    el("p", { text: "VLM 正在分析中：结构 / 内容编辑已锁定。可在右侧「取消生成」。" }),
  ]);
  const panels = document.getElementById("step-panels");
  if (panels) panels.prepend(lock);

  const startBtn = document.getElementById("ai-start");
  const cancelBtn = document.getElementById("ai-cancel");
  const ptype = document.getElementById("ai-product-type");
  // VLM 按钮只在此处绑定一次（不在渲染路径重复 addEventListener），配合 aiWriteBusy
  // 单飞门闩与 in-flight 禁用：一次点击只发出一次请求。
  document.getElementById("manual-recover")?.addEventListener("click", () => takeOver("recover_proposal", {}));
  document.getElementById("manual-create")?.addEventListener("click", openManualForm);
  if (startBtn) startBtn.addEventListener("click", startGeneration);
  if (cancelBtn) cancelBtn.addEventListener("click", cancelGeneration);
  if (ptype) {
    ptype.addEventListener("change", () => {
      const btn = document.getElementById("ai-start");
      if (btn) btn.disabled = !ptype.value;
    });
  }
  document.querySelectorAll("[data-goto]").forEach((b) => {
    b.disabled = false; // 服务端壳初始禁用步骤 2-4；会话载入后按内容可浏览
    b.addEventListener("click", () => switchStep(Number(b.getAttribute("data-goto"))));
  });

  switchStep(1);
  refresh().catch(() => {
    announce(summary, "会话载入失败");
    showError(alert, "无法载入会话资料，请刷新页面重试。");
  });
}

/* =====================================================================
 * 启动分派（顶层无 DOM 副作用）
 * ===================================================================== */
if (typeof document !== "undefined") {
  document.addEventListener("DOMContentLoaded", () => {
    if (document.getElementById("intake-new-form")) initNewPage();
    else if (document.getElementById("intake-steps")) initSessionPage();
  });
}
