/* Commerce Ops Platform · 渠道运营前端模块（S6-05B；对接 S6-05A 冻结渠道 JSON API 与
 * S4 媒体只读端点）。
 *
 * 职责边界（严格保持 allowlist；页面壳 / 模板 / CSS 为冻结 DOM 合同）：
 *   - 只调用冻结渠道 API（前缀 /api/v1/channel）与媒体只读端点：
 *       · GET  /api/v1/channel/overview                    总览：每账号轻量检查 + 本地统计
 *       · GET  /api/v1/channel/accounts/{account_key}      账号详情（只读本地数据）
 *       · GET  /api/v1/channel/listings/{account}/{listing} Listing 详情（每次请求执行
 *         一次实时渠道查询；query 与 snapshot 独立返回）
 *       · POST /api/v1/channel/prices                     设置渠道售价（pricing.write）
 *       · GET  /api/v1/channel/categories/search          官方类目候选（只读，渠道实时）
 *       · POST /api/v1/channel/ai/suggestions             VLM 类目搜索词建议（仅
 *         kind=category_search_term；只产生建议文本）
 *       · POST /api/v1/channel/ai/category-recommendation 完整官方候选类目建议；结果
 *         仅供人工确认，不自动写正式 category_id
 *       · GET/POST/PATCH /api/v1/channel/plans[…]/actions 草稿与确认动作
 *       · POST /api/v1/channel/submissions/{id}/actions   cancel/requeue/resubmit/
 *         reconcile
 *       · GET  /api/v1/channel/jobs/{job_id}              Job 状态（只读轮询）
 *       · GET  /api/v1/products/{key}/media-workspace /hero-versions（S4 只读）
 *       · GET  /api/v1/products/catalog                   全局活动商品只读 JSON 列表
 *         （S7 商品库修复；与商品库页面同组注册）——新建计划商品下拉的唯一来源，
 *         与账号详情本地 ``products``（仅该账号已有记录）无关；目录项会派生受控
 *         Gallery 缩略图 URL，供入库直达渠道时识别商品。
 *
 * 响应形状（S6-05B 冻结数据合同；S6-05A 据此实现。成功统一 {data:…}；错误由全局
 * 异常处理器返回 {error:{code,message,details}}，动态正文绝不上屏）：
 *
 *   GET /api/v1/channel/overview → {data:{
 *       "fetched_at": ISO,
 *       "accounts": [{            // 每账号做一次轻量检查；不逐 Listing 实时请求
 *           "channel": "mercado_libre"|"paris",
 *           "channel_account_key": token, "display_name": str,
 *           "status": "enabled"|"disabled",
 *           "check": {"ok": bool, "authorized": bool,
 *                      "credential_expires_at": ISO|null, "message": str|null},
 *           "local": {"plan_drafts": int, "plans_confirmed": int,
 *                      "plans_blocked_price_changed": int, "listings_active": int,
 *                      "listings_total": int, "pending": int, "jobs_running": int,
 *                      "submissions_total": int}
 *       }]}
 *
 *   GET /api/v1/products/catalog → {data:{"items":[
 *       CatalogProductSummary 公开投影…   // product_key/name(es-CL)/revision_id/
 *       // status/计数/thumbnail_sha256；空库为空数组
 *   ]}}   // 全渠道无关商品库；新建计划商品来源
 *
 *   GET /api/v1/channel/accounts/{account_key} → {data:{
 *       "account": {ChannelAccount 公开字段 + "check": 同上},   // 本地静态
 *       "products": [{              // 本账号有本地记录的商品（仅账号详情聚合）
 *           "product_key": token, "listing_count": int,
 *           "draft_plan_count": int, "source_revision_id": str|null}],
 *       "plans": [ListingPlan 公开字段…],      // to_public
 *       "listings": [ChannelListing 公开字段…],
 *       "submissions": [Submission 公开字段…],
 *       "jobs": [Job 公开字段…],
 *       "prices": [ChannelPriceRecord 公开字段…]}   // 按保存顺序（升序）追加历史
 *
 *   GET /api/v1/channel/listings/{account}/{listing} → {data:{
 *       "listing": ChannelListing 公开字段…,        // 本地身份
 *       "plan": ListingPlan 公开字段…|null,          // 来源计划
 *       "query": {                                  // 本次请求恰执行一次实时渠道查询
 *           "query_status": "succeeded"|"failed", "queried_at": ISO,
 *           "is_current": bool, "snapshot_is_stale": bool,
 *           "snapshot": {"listing_key":…, "channel_account_key":…,
 *                        "external_listing_id": str|null, "observed_at": ISO,
 *                        "values": {str:int|str}}|null,
 *           "failure": {"kind":…, "scope":…, "code":…, "message": str|null,
 *                        "details":…, "occurred_at": ISO}|null},
 *       "submissions": [{"submission": Submission 公开字段…,
 *                        "jobs": [Job 公开字段…]}]}
 *
 *   POST /api/v1/channel/prices {channel_account_key, internal_sku,
 *        amount(CLP 正整数), note?} → {data:{"record": ChannelPriceRecord 公开字段…}}
 *
 *   GET  /api/v1/channel/categories/search?channel_account_key=&q=
 *        → {data:{"search_term":str,"searched_at":ISO,
 *                 "candidates":[{"category_id":token,"name":str}]}}
 *   GET  /api/v1/channel/categories/{category_id}/attributes?channel_account_key=
 *        → {data:{"category_id":token,"retrieved_at":ISO,
 *                 "attributes":[{"attribute_id":token,"required":bool,
 *                                 "allow_variations":bool,
 *                                 "domain":[str]|null,
 *                                 "allow_custom":bool?}]}}
 *        // allow_variations（S7-01s 官方事实）：该属性是否可作变体维度（每 SKU 值）；
 *        // 非真值属性始终按商品级属性填写（S7-01x 向导据此区分商品级/变体属性）
 *   POST /api/v1/channel/ai/suggestions {kind:"category_search_term",
 *        channel_account_key, current?} → {data:{"suggestions":[str]}}
 *        // VLM 只辅助类目搜索词；标题/描述等发布内容来自正式商品数据与用户编辑，
 *        // 不经 VLM（V2/Codex 冻结决策），VLM 也不产生价格/数量/发布决定。
 *
 *   GET    /api/v1/channel/plans/{plan_id} → {data:{"plan": ListingPlan 公开字段…,
 *        "media_preparation": 安全状态|null}}  // S7-01o：草稿非 stale/已确认窗口内
 *        附带渠道图片准备状态（只含身份/total/五类计数/overall_ready；窗口外 null）
 *   POST   /api/v1/channel/plans/{plan_id}/media/actions
 *        {"action":"prepare"} → {data:{"media_preparation": 安全状态}}
 *        // S7-01o2：显式渠道图片上传（Publisher+，channel.publish）。prepare 是 Web
 *        // 层唯一触发上传的动作；点击确认**绝不**隐式上传。前端只发送一次，成功后以
 *        // 响应安全状态立即重绘并联动确认按钮（overall_ready=true 才允许确认）。
 *   POST   /api/v1/channel/plans {channel_account_key, product_key,
 *        source_revision_id, listing_mode, members:[{internal_sku, variant_key,
 *        price_clp, publish_quantity, units_per_sale, seller_sku?}],
 *        content:{category_id, title, description, attributes,
 *                 variation_attributes?:{internal_sku→attribute_id→string},
 *                 catalog_snapshot_hash?},
 *        hero_version_refs:[token]}          // 新建草稿（Editor+）
 *         或 {clone_of_plan_id}              // 克隆价格阻断计划为新草稿（Publisher+）
 *        → {data:{"plan": ListingPlan 公开字段…}}  // content 含 variation_attributes（空映射兼容）
 *   PATCH  /api/v1/channel/plans/{plan_id}（草稿字段子集）→ {data:{"plan":…}}
 *        // S7-01x：内容模型接受 variation_attributes（每 SKU 变体属性值；只引用已选
 *        // 成员 SKU）。变体维度事实来自官方 Schema 的 allow_variations=true，向导
 *        // 新类目首次按官方适用字段默认勾选；不从 variant_key/规格名猜值、不调用 VLM。
 *   POST   /api/v1/channel/plans/{plan_id}/actions
 *        {"action":"confirm"} → {data:{"plan":…,"submission":…,"job":…}}
 *        {"action":"cancel","reason":str} → {data:{"plan":…}}
 *   POST   /api/v1/channel/submissions/{submission_id}/actions
 *        {"action":"cancel"|"requeue"|"resubmit"|"reconcile", "reason"?:str}
 *        → {data:{"submission":…,"jobs":[Job 公开字段…]}}
 *   GET    /api/v1/channel/jobs/{job_id} → {data:{"job": Job 公开字段…}}
 *
 * 角色门禁（前端只用于隐藏控件；后端 Capability 权威）：set price / plan 草稿保存为
 * Editor+（pricing.write / product.write）；confirm / cancel / requeue / resubmit 为
 * Publisher+（channel.publish）；reconcile 为 channel.sync（Viewer+ 只读对账）；
 * UNKNOWN 禁止自动重发。
 *   - 服务端投影是权威状态：写成功后重新 GET 并整体重渲染，不把 DOM 当权威、不模拟成功。
 *   - 状态展示纪律（S6-01）：
 *       · Listing 详情载入只查询一次；成功标注「观测时间」；失败醒目标注「本次查询失败」，
 *         旧快照只作为「历史记录（不代表当前渠道状态）」展示并标注历史时间，无历史则空态；
 *         超时不自动重试（只有显式按钮）。
 *       · FAILED / UNKNOWN / BLOCKED / NEEDS_REVIEW 等状态显示中文解释与允许动作；
 *         UNKNOWN 只提供只读对账，禁止自动重发。
 *       · Viewer 不渲染发布控件；Editor 可编辑草稿与售价但不可发布/重提；仅
 *         Publisher/Admin 显示确认发布/重提/取消（后端 Capability 仍为权威）。
 *   - 角色/能力取自 base.html meta（app-can-write / app-can-publish / app-role）；
 *     VLM 只辅助类目搜索词（kind=category_search_term）且建议只可被用户采纳；标题/描述
 *     可用独立事实型 listing-copy 建议并由用户核对编辑；正式 category_id / 价格 / 数量 /
 *     发布决定一律由用户决定。
 *   - 写请求串行单飞、带每次用户意图唯一 Idempotency-Key 与 X-CSRF-Token；提交中明确
 *     提示并禁用按钮，防重复提交；不展示 secret 或原始响应（错误只走白名单中文映射 +
 *     领域安全 message，绝不上屏原始 JSON）。
 *   - 所有动态文本经 textContent / DOM API，绝不用 HTML 字符串拼接用户数据；无外部资源。
 *   - 顶层无 DOM 副作用：纯函数以 ``export`` 导出（Node 可导入做确定性测试）；浏览器
 *     初始化在文件末尾以 ``typeof document`` 守卫。
 */

import {latestPublicationRows, groupedPublicationIssues, recoveryErrorText} from "/static/js/channel_progress.js?v=publication-recovery-permission-20261019";
import {mountChannelSizeGuidance} from "/static/js/channel_size_guidance.js?v=size-guidance-ui-v1";

/* ---------------------------------------------------------------------------
 * 冻结常量与中文映射
 * ------------------------------------------------------------------------- */

//: 不透明身份 token（与 S6-01 clean_identity_token 一致的宽松形状）。
export const OPAQUE_TOKEN_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$/;
//: CLP 售价输入：正整数（拒绝 0/小数/负号/空白/非数字）。
export const POSITIVE_INT_RE = /^[1-9]\d*$/;
const SHA256_RE = /^[0-9a-f]{64}$/;

// Browser-local publish recovery uses explicit, bounded fields only. These
// helpers are pure so the stored contract can be checked without a browser.
const PUBLISH_RECOVERY_VERSION = 1;
const PUBLISH_RECOVERY_SOURCE_ALLOWLIST = new Set([
  "product", "product_style", "default_brand", "product_code", "sku_code",
  "published_listing", "packaging", "manual", "ai", "paris_policy_default",
]);
const recoveryToken = (value) => typeof value === "string" && value.length <= 256 ? value : "";
const recoveryText = (value, limit = 4000) => typeof value === "string" ? value.slice(0, limit) : "";
const recoveryMap = (value, limit = 160) => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  return Object.fromEntries(Object.entries(value).slice(0, limit)
    .filter(([key, item]) => typeof key === "string" && key.length <= 128 && typeof item === "string")
    .map(([key, item]) => [key, item.slice(0, 1000)]));
};

export function sanitizeParisPriceOverrides(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  const result = {};
  for (const [storeId, rows] of Object.entries(value).slice(0, 50)) {
    if (!isOpaqueToken(storeId) || !rows || typeof rows !== "object" || Array.isArray(rows)) continue;
    const prices = {};
    for (const [saleKey, price] of Object.entries(rows).slice(0, 300)) {
      if (!isOpaqueToken(saleKey) || (typeof price !== "string" && typeof price !== "number")) continue;
      prices[saleKey] = String(price).slice(0, 32);
    }
    if (Object.keys(prices).length) result[storeId] = prices;
  }
  return result;
}

export function recoveredVariantValueIds(dimensionIds, { isParis = false, sizeGridId = "" } = {}) {
  const ids = new Set(dimensionIds);
  // Chart row identity is metadata, never a user-selectable variation dimension.
  if (!isParis && typeof sizeGridId === "string" && sizeGridId.trim()) ids.add("SIZE_GRID_ROW_ID");
  return ids;
}

export function publishRecoveryStorageKey({ actor, accountKey, productKey, packagingId = "", planId = "", revisionId = "" } = {}) {
  if (![actor, accountKey, productKey].every((value) => typeof value === "string" && value.trim())) return "";
  return `commerce-ops:publish-recovery:v1:${[actor, accountKey, productKey, packagingId || "single", planId || "new", revisionId || "unknown-revision"]
    .map((part) => encodeURIComponent(String(part))).join(":")}`;
}

export function publishRecoveryTargetKey(actor, productKey) {
  if (![actor, productKey].every((value) => typeof value === "string" && value.trim())) return "";
  return `commerce-ops:publish-recovery-target:v1:${encodeURIComponent(actor)}:${encodeURIComponent(productKey)}`;
}

export function sanitizePublishRecoverySnapshot(snapshot) {
  if (!snapshot || typeof snapshot !== "object" || Array.isArray(snapshot)) return null;
  if (snapshot.version !== PUBLISH_RECOVERY_VERSION) return null;
  const selected = Array.isArray(snapshot.selected) ? snapshot.selected.slice(0, 300).map((member) => ({
    internal_sku: recoveryToken(member?.internal_sku),
    sale_identity: recoveryToken(member?.sale_identity),
    variant_key: recoveryToken(member?.variant_key),
    variant_id: recoveryToken(member?.variant_id),
    price: recoveryText(member?.price, 32),
    qty: recoveryText(member?.qty, 32),
    units: recoveryText(member?.units, 32),
    seller_sku: recoveryText(member?.seller_sku, 256),
  })).filter((member) => member.internal_sku || member.sale_identity) : [];
  const sources = (value) => Object.fromEntries(Object.entries(recoveryMap(value))
    .filter(([, source]) => PUBLISH_RECOVERY_SOURCE_ALLOWLIST.has(source)));
  const variationAttributes = {};
  for (const [sku, attrs] of Object.entries(snapshot.variationAttributes || {}).slice(0, 300)) {
    if (typeof sku === "string" && sku.length <= 256) variationAttributes[sku] = recoveryMap(attrs, 120);
  }
  const variationAttributeSources = {};
  for (const [sku, attrs] of Object.entries(snapshot.variationAttributeSources || {}).slice(0, 300)) {
    if (typeof sku === "string" && sku.length <= 256) variationAttributeSources[sku] = sources(attrs);
  }
  return {
    version: PUBLISH_RECOVERY_VERSION,
    accountKey: recoveryToken(snapshot.accountKey), productKey: recoveryToken(snapshot.productKey),
    packagingId: recoveryToken(snapshot.packagingId), packagingVersion: Number.isInteger(snapshot.packagingVersion) ? snapshot.packagingVersion : null,
    revisionId: recoveryToken(snapshot.revisionId), category: snapshot.category && typeof snapshot.category === "object"
      ? { category_id: recoveryToken(snapshot.category.category_id), name: recoveryText(snapshot.category.name, 300) } : null,
    parisClassification: snapshot.parisClassification && typeof snapshot.parisClassification === "object"
      ? { category_id: recoveryToken(snapshot.parisClassification.category_id), name: recoveryText(snapshot.parisClassification.name, 300), path: recoveryText(snapshot.parisClassification.path, 1000) } : null,
    selected, modeValue: snapshot.modeValue === "one_listing_per_sku" ? "one_listing_per_sku" : "one_listing_with_variations",
    categoryAttributes: recoveryMap(snapshot.categoryAttributes), attributeSources: sources(snapshot.attributeSources),
    variationAttributes, variationAttributeSources,
    variationDims: Array.isArray(snapshot.variationDims) ? snapshot.variationDims.slice(0, 120).map((v) => recoveryToken(v)).filter(Boolean) : [],
    heroRef: recoveryToken(snapshot.heroRef),
    parisDescriptionAttributeId: recoveryToken(snapshot.parisDescriptionAttributeId),
    parisPricing: snapshot.parisPricing && typeof snapshot.parisPricing === "object" ? {
      storePriceId: recoveryToken(snapshot.parisPricing.storePriceId),
      priceTypeId: recoveryToken(snapshot.parisPricing.priceTypeId),
      selectedStorePriceIds: Array.isArray(snapshot.parisPricing.selectedStorePriceIds)
        ? [...new Set(snapshot.parisPricing.selectedStorePriceIds.slice(0, 50).map(recoveryToken).filter(Boolean))] : [],
      siteSelectionInitialized: snapshot.parisPricing.siteSelectionInitialized === true
        || Boolean(snapshot.parisPricing.storePriceId),
      priceOverrides: sanitizeParisPriceOverrides(snapshot.parisPricing.priceOverrides),
      samePrice: typeof snapshot.parisPricing.samePrice === "boolean" ? snapshot.parisPricing.samePrice
        : Object.keys(sanitizeParisPriceOverrides(snapshot.parisPricing.priceOverrides)).length === 0,
    } : { storePriceId: "", priceTypeId: "", selectedStorePriceIds: [],
      siteSelectionInitialized: false, samePrice: true, priceOverrides: {} },
    reviewRequiredAttributes: Array.isArray(snapshot.reviewRequiredAttributes)
      ? snapshot.reviewRequiredAttributes.slice(0, 120).map(recoveryToken).filter(Boolean) : [],
    reviewRequiredVariantAttributes: Object.fromEntries(Object.entries(snapshot.reviewRequiredVariantAttributes || {}).slice(0, 300)
      .filter(([key, values]) => typeof key === "string" && key.length <= 256 && Array.isArray(values))
      .map(([key, values]) => [key, values.slice(0, 120).map(recoveryToken).filter(Boolean)])),
    title: recoveryText(snapshot.title), description: recoveryText(snapshot.description, 10000),
    listingCopySuggestion: snapshot.listingCopySuggestion && typeof snapshot.listingCopySuggestion === "object"
      ? { title: recoveryText(snapshot.listingCopySuggestion.title),
        description: recoveryText(snapshot.listingCopySuggestion.description, 10000),
        context: recoveryText(snapshot.listingCopySuggestion.context, 2000),
        editVersion: Number.isInteger(snapshot.listingCopySuggestion.editVersion) ? snapshot.listingCopySuggestion.editVersion : 0 } : null,
    step: Number.isInteger(snapshot.step) ? Math.max(1, Math.min(4, snapshot.step)) : 1,
    modelCleared: snapshot.modelCleared === true,
    aiTaskIds: snapshot.aiTaskIds && typeof snapshot.aiTaskIds === "object" && !Array.isArray(snapshot.aiTaskIds)
      ? Object.fromEntries(Object.entries(snapshot.aiTaskIds).filter(([key, value]) =>
        ["optional_attributes", "listing_copy"].includes(key) && isOpaqueToken(value))) : {},
  };
}

export function publishRecoverySnapshotMatches(snapshot, identity = {}) {
  const safe = sanitizePublishRecoverySnapshot(snapshot);
  return Boolean(safe && safe.version === PUBLISH_RECOVERY_VERSION
    && safe.accountKey === identity.accountKey && safe.productKey === identity.productKey
    && safe.revisionId === identity.revisionId && safe.packagingId === (identity.packagingId || "")
    && safe.packagingVersion === (identity.packagingVersion ?? null));
}

export function publishRecoveryBlocksAutomaticAi(state = {}) {
  return Boolean(state.recoveryApplying || state.localRecoveryRestored);
}

export function publishRecoveryContextChanged(state = {}) {
  if (state.recoveryApplying) return false;
  state.localRecoveryRestored = false;
  return true;
}

export function publishRecoveryMayPersist({ restoreSettled = false, mode = "new", hasPlan = false,
  confirmed = false, canWrite = false, productLoaded = false, accountReady = false, revisionId = "" } = {}) {
  return restoreSettled && mode === "new" && !hasPlan && !confirmed && canWrite
    && productLoaded && accountReady && Boolean(revisionId);
}

export function parisRecoveryPreviewNeeded({ channel = "", planStatus = "", previewStatus = "" } = {}) {
  return channel === "paris" && planStatus === "draft" && previewStatus === "idle";
}

//: 冻结渠道 API 相对路径构造器（身份均经 encodeURIComponent 的受控相对路径）。
export const CHANNEL_API = {
  overview: () => `/api/v1/channel/overview`,
  accounts: () => `/api/v1/channel/accounts`,
  account: (accountKey) =>
    `/api/v1/channel/accounts/${encodeURIComponent(accountKey)}`,
  accountCheck: (accountKey) =>
    `/api/v1/channel/accounts/${encodeURIComponent(accountKey)}/check`,
  publishContext: (productKey, accountKey) =>
    `/api/v1/channel/products/${encodeURIComponent(productKey)}/publish-context/${encodeURIComponent(accountKey)}`,
  listing: (accountKey, listingKey) =>
    `/api/v1/channel/listings/${encodeURIComponent(accountKey)}/${encodeURIComponent(listingKey)}`,
  descriptionPreview: (submissionId) =>
    `/api/v1/channel/submissions/${encodeURIComponent(submissionId)}/description-preview`,
  descriptionBackfill: (submissionId) =>
    `/api/v1/channel/submissions/${encodeURIComponent(submissionId)}/description-backfill`,
  setPrice: () => `/api/v1/channel/prices`,
  salesPackagings: (productKey) => `/api/v1/products/${encodeURIComponent(productKey)}/sales-packagings`,
  categorySearch: (accountKey, q) =>
    `/api/v1/channel/categories/search?channel_account_key=${encodeURIComponent(accountKey)}&q=${encodeURIComponent(q)}`,
  parisFamilyCategories: (accountKey, familyId) =>
    `/api/v1/channel/paris/families/${encodeURIComponent(familyId)}/categories?channel_account_key=${encodeURIComponent(accountKey)}`,
  parisFamilyVariantAttributes: (accountKey, familyId) =>
    `/api/v1/channel/paris/families/${encodeURIComponent(familyId)}/variant-attributes?channel_account_key=${encodeURIComponent(accountKey)}`,
  parisPricingOptions: (accountKey, categoryId) =>
    `/api/v1/channel/paris/pricing-options?channel_account_key=${encodeURIComponent(accountKey)}&category_id=${encodeURIComponent(categoryId)}`,
  aiSuggestions: () => `/api/v1/channel/ai/suggestions`,
  categoryRecommendation: () => `/api/v1/channel/ai/category-recommendation`,
  optionalAttributes: () => `/api/v1/channel/ai/optional-attributes`,
  optionalAttributeTasks: () => `/api/v1/channel/ai/optional-attributes/tasks`,
  optionalAttributeTask: (taskId, accountKey) => `/api/v1/channel/ai/optional-attributes/tasks/${encodeURIComponent(taskId)}?channel_account_key=${encodeURIComponent(accountKey)}`,
  planDrafts: () => `/api/v1/channel/plan-drafts`,
  planDraft: (draftId) => `/api/v1/channel/plan-drafts/${encodeURIComponent(draftId)}`,
  planDraftLink: (draftId) => `/api/v1/channel/plan-drafts/${encodeURIComponent(draftId)}/link`,
  listingCopy: () => `/api/v1/channel/ai/listing-copy`,
  attributeEvidencePreview: () => `/api/v1/channel/ai/attribute-evidence-preview`,
  plan: (planId) => `/api/v1/channel/plans/${encodeURIComponent(planId)}`,
  planRecovery: (planId) => `/api/v1/channel/plans/${encodeURIComponent(planId)}/recovery`,
  planRecoveryPreview: (planId) => `/api/v1/channel/plans/${encodeURIComponent(planId)}/recovery-preview`,
  plans: () => `/api/v1/channel/plans`,
  planAction: (planId) =>
    `/api/v1/channel/plans/${encodeURIComponent(planId)}/actions`,
  planMediaAction: (planId) =>
    `/api/v1/channel/plans/${encodeURIComponent(planId)}/media/actions`,
  submissionAction: (submissionId) =>
    `/api/v1/channel/submissions/${encodeURIComponent(submissionId)}/actions`,
  job: (jobId) => `/api/v1/channel/jobs/${encodeURIComponent(jobId)}`,
};

export function listingCopyRequestBody({ channel_account_key, product_key, source_revision_id,
  category_id, packaging_id = null, packaging_version = null, variant_keys = [] } = {}) {
  for (const [label, value] of Object.entries({ channel_account_key, product_key, source_revision_id, category_id })) {
    if (!isOpaqueToken(value)) throw new Error(`${label} 格式不正确`);
  }
  if (packaging_id != null && !isOpaqueToken(packaging_id)) throw new Error("packaging_id 格式不正确");
  if (packaging_version != null && (!Number.isInteger(packaging_version) || packaging_version < 1)) {
    throw new Error("packaging_version 格式不正确");
  }
  if (!Array.isArray(variant_keys) || variant_keys.some((key) => !isOpaqueToken(key))) {
    throw new Error("variant_keys 格式不正确");
  }
  return { channel_account_key, product_key, source_revision_id, category_id,
    packaging_id, packaging_version, variant_keys: [...new Set(variant_keys)] };
}

export function listingCopyContextKey(context = {}) {
  const variants = Array.isArray(context.variant_keys) ? [...new Set(context.variant_keys)].sort() : [];
  return JSON.stringify([context.channel_account_key || "", context.product_key || "",
    context.source_revision_id || "", context.category_id || "", context.packaging_id || null,
    context.packaging_version ?? null, variants]);
}

export function listingCopyAutoEligible({ newPlan = false, categoryReady = false, historyReady = false,
  historyReused = false, manuallyEdited = false, attempted = false } = {}) {
  return newPlan && categoryReady && historyReady && !historyReused && !manuallyEdited && !attempted;
}

export function listingCopyResponseIsCurrent({ requestedContext, currentContext, requestedEditVersion,
  currentEditVersion } = {}) {
  return requestedContext === currentContext && requestedEditVersion === currentEditVersion;
}

export function listingCopyAutomaticApplyAllowed({ requestedContext, currentContext, requestedEditVersion,
  currentEditVersion, manuallyEdited = false } = {}) {
  return !manuallyEdited && listingCopyResponseIsCurrent({ requestedContext, currentContext,
    requestedEditVersion, currentEditVersion });
}

export function listingCopyResultOf(value, context) {
  if (!value || typeof value !== "object" || Array.isArray(value)
      || typeof value.title !== "string" || !value.title.trim()
      || typeof value.description !== "string"
      || value.source_revision_id !== context.source_revision_id
      || (value.packaging_id ?? null) !== (context.packaging_id ?? null)
      || (value.packaging_version ?? null) !== (context.packaging_version ?? null)) {
    throw new Error("AI 文案响应与当前商品或包装不匹配，请重新生成");
  }
  return {
    title: value.title,
    description: value.description,
    source_revision_id: value.source_revision_id,
    packaging_id: value.packaging_id ?? null,
    packaging_version: value.packaging_version ?? null,
    warnings: Array.isArray(value.warnings)
      ? value.warnings.filter((warning) => typeof warning === "string").slice(0, 8).map((warning) => warning.slice(0, 500)) : [],
  };
}

//: S4 媒体只读端点（主图版本 / 商品工作区；与 media.js 同路径）。
export const MEDIA_API = {
  workspace: (productKey) =>
    `/api/v1/products/${encodeURIComponent(productKey)}/media-workspace`,
  heroVersions: (productKey) =>
    `/api/v1/products/${encodeURIComponent(productKey)}/hero-versions`,
};

//: 全局商品目录只读 JSON 端点（S7 商品库修复；与商品库页面同组注册）：
//: 新建计划商品下拉的**唯一来源**。只读、无参数；空库 data.items=[]；
//: 未接入商品库时端点不存在（404），前端按加载失败给清晰中文提示。
export const CATALOG_API = {
  list: () => `/api/v1/products/catalog`,
};

//: 渠道 → 中文。
export const CHANNEL_ZH = Object.freeze({
  mercado_libre: "Mercado Libre",
  paris: "Paris",
});
//: 账号本地状态 → 中文。
export const ACCOUNT_STATUS_ZH = Object.freeze({ enabled: "启用", disabled: "停用" });
//: Listing 生命周期状态 → 中文。
export const LIFECYCLE_ZH = Object.freeze({
  active: "活动",
  stopping: "下架中",
  stopped: "已下架",
  archived: "已归档",
  external_deleted: "外部已删除",
});
//: Listing Plan 状态 → 中文。
export const PLAN_STATUS_ZH = Object.freeze({
  draft: "草稿",
  confirmed: "已确认",
  blocked_price_changed: "价格阻断",
  partially_canceled: "部分取消",
  canceled: "已取消",
});
//: 渠道图片准备状态 → 中文（S7-01o2：未准备 / 正在处理 / 已就绪 / 确定失败 /
//: 结果未知；与后端上传记录状态与安全计数一一对应）。
export const MEDIA_PREP_STATE_ZH = Object.freeze({
  missing: "未准备",
  pending: "正在处理",
  ready: "已就绪",
  failed: "确定失败",
  unknown: "结果未知",
});
//: 组合方式 → 中文。
export const LISTING_MODE_ZH = Object.freeze({
  one_listing_with_variations: "单 Listing 多变体",
  one_listing_per_sku: "每 SKU 独立 Listing",
});
//: Submission 状态 → 中文。
export const SUBMISSION_STATUS_ZH = Object.freeze({
  draft: "草稿",
  confirmed: "已确认",
  queued: "排队",
  blocked: "阻断",
  sending: "发送中",
  succeeded: "成功",
  failed: "失败",
  unknown: "未知",
  reconciling: "对账中",
  needs_review: "需复核",
  canceled: "已取消",
});
//: Submission 动作意图 → 中文。
export const OPERATION_ZH = Object.freeze({
  publish: "发布",
  update: "更新",
  stop: "下架",
});
//: Job 状态 → 中文。
export const JOB_STATUS_ZH = Object.freeze({
  pending: "等待中",
  running: "运行中",
  succeeded: "成功",
  failed: "失败",
  unknown: "未知",
  canceled: "已取消",
});
//: 查询结果状态 → 中文。
export const QUERY_STATUS_ZH = Object.freeze({ succeeded: "成功", failed: "失败" });
//: 不确定传输原因 → 中文。
export const UNCERTAIN_REASON_ZH = Object.freeze({
  timeout: "渠道请求超时",
  connection_dropped: "连接中断",
  response_parse_failed: "渠道响应解析失败",
  response_lost: "渠道响应丢失",
  reconcile_unresolved: "只读对账仍无法确认结果",
});
//: Attempt 结果 → 中文。
export const ATTEMPT_OUTCOME_ZH = Object.freeze({
  succeeded: "成功",
  failed: "失败",
  unknown: "未知",
});
//: 失败范围 → 中文。
export const ERROR_SCOPE_ZH = Object.freeze({
  local: "仅影响当前 SKU/Listing",
  global: "影响同计划全部未发送项",
});

//: 稳定 API 错误码 → 中文（用户可见文案只走白名单，绝不显示服务端动态正文）。
export const ERROR_TEXT = Object.freeze({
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
export const ERROR_FALLBACK_TEXT = "操作未完成，请稍后重试";
export const LOAD_FALLBACK_TEXT = "加载失败，请刷新页面重试";

//: 观测值键 → 中文标签（未知键原样显示，不伪造翻译）。
export const SNAPSHOT_VALUE_LABEL = Object.freeze({
  channel_status: "渠道状态",
  variant_approval: "变体审核回读",
  media_slots: "图片槽位回读",
  stock_skus: "库存 SKU 回读",
  stock_visible_skus: "库存可见 SKU 数",
  stock_units: "库存数量回读",
  stock_visible: "库存可见状态",
  stock_query_status: "库存查询状态",
  stock_query_error_code: "库存查询错误码",
  price_clp: "渠道售价 (CLP)",
  available_units: "渠道可售数量",
  title: "渠道标题",
});

/* ---------------------------------------------------------------------------
 * 纯函数（导出；Node 可确定性测试）
 * ------------------------------------------------------------------------- */

export function isOpaqueToken(value) {
  return typeof value === "string" && OPAQUE_TOKEN_RE.test(value);
}

const PACKAGE_TITLE_LIMIT = 60;
const PACKAGE_DESCRIPTION_LIMIT = 20000;

/** Advisory text only: the user decides whether to add it to either field. */
export function packagingCopySuggestions(title, units, descriptionSuggestion = "") {
  const count = Number(units);
  if (!Number.isInteger(count) || count < 2) {
    return { title: "", description: "" };
  }
  const marker = `Pack de ${count} unidades`;
  const titleSuffix = String(title || "").trim() ? ` | ${marker}` : marker;
  return {
    title: `建议补充：${titleSuffix}`,
    description: `建议补充：${descriptionSuggestion || `Presentación: ${marker}.`}`,
  };
}

/** Bundle images are usable only when the package read model confirms the full image set. */
export function fixedBundleMediaReady(packaging) {
  if (!packaging || packaging.kind !== "fixed_bundle"
      || packaging.publish_readiness?.ready !== true
      || !SHA256_RE.test(packaging.hero_sha256 || "")
      || !Array.isArray(packaging.detail_sha256s) || packaging.detail_sha256s.length < 1) return false;
  const refs = [packaging.hero_sha256, ...packaging.detail_sha256s];
  return refs.every((sha) => typeof sha === "string" && SHA256_RE.test(sha))
    && new Set(refs).size === refs.length;
}

/** Build the stable sale identity from the trusted packaging DTO identity/version. */
export function fixedBundleSaleIdentity(packaging) {
  if (!packaging || !isOpaqueToken(packaging.packaging_id)
      || !Number.isInteger(packaging.version) || packaging.version < 1) {
    throw new Error("固定组合配置身份无效，请刷新包装后重试");
  }
  return `${packaging.packaging_id}-v${packaging.version}`;
}

/** Create the sole sale member from the trusted package response (which has no sale_identity). */
export function fixedBundleMemberFromPackaging(packaging, previous = {}) {
  return {
    ...previous,
    internal_sku: null,
    variant_key: null,
    sale_identity: fixedBundleSaleIdentity(packaging),
    packaging_kind: "fixed_bundle",
    packaging_name: packaging.name,
    components: packaging.components.map(({ internal_sku, quantity }) => ({ internal_sku, quantity })),
    units: String(packaging.units_per_sale),
  };
}

export function fixedBundleComponentLabel(component, options = []) {
  const option = Array.isArray(options)
    ? options.find((row) => row?.internal_sku === component?.internal_sku) : null;
  const style = option?.style_name || option?.style_key || "款式待核对";
  const color = option?.dimensions?.color || option?.dimensions?.COLOR || "颜色待核对";
  const size = option?.dimensions?.size || option?.dimensions?.SIZE || "尺码待核对";
  return `${style} · ${color} · ${size}`;
}

/** Return only dimensions shared by every physical component; never select the first SKU's value. */
export function sharedBundleDimensionFacts(components, options) {
  if (!Array.isArray(components) || components.length === 0 || !Array.isArray(options)) return {};
  const selected = components.map((component) => options.find((option) =>
    option?.internal_sku === component?.internal_sku));
  if (selected.some((option) => !option)) return {};
  const facts = {};
  for (const [key, dimension] of [["color", "color"], ["size", "size"]]) {
    const values = selected.map((option) => {
      const value = option.dimensions?.[dimension] || option.dimensions?.[dimension.toUpperCase()];
      return typeof value === "string" && value.trim() ? value.trim() : "";
    });
    if (values[0] && values.every((value) => value === values[0])) facts[key] = values[0];
  }
  return facts;
}

/** 正整数输入校验（售价/数量/units_per_sale）：返回 {ok,message,value}。 */
export function parsePositiveInt(value) {
  if (typeof value === "number") {
    if (!Number.isInteger(value)) {
      return { ok: false, message: "只接受正整数（不含小数）", value: null };
    }
    value = String(value);
  }
  if (typeof value !== "string") {
    return { ok: false, message: "必须填写正整数", value: null };
  }
  if (value !== value.trim()) {
    return { ok: false, message: "输入不能包含首尾空格", value: null };
  }
  if (!POSITIVE_INT_RE.test(value)) {
    return { ok: false, message: "只接受正整数（不含 0、小数、负号或空格）", value: null };
  }
  const num = Number(value);
  if (!Number.isSafeInteger(num)) {
    return { ok: false, message: "数值过大，请检查输入", value: null };
  }
  return { ok: true, message: "", value: num };
}

/** Apply a valid positive integer to a selected member subset without mutating on invalid input. */
export function applyBulkMemberInteger({ members = [], field, value, scope = "all", scopeOf = () => "" } = {}) {
  if (field !== "price" && field !== "qty") {
    return { ok: false, members, changed: 0, message: "仅支持批量设置售价或发布数量。" };
  }
  const parsed = parsePositiveInt(value);
  if (!parsed.ok) return { ok: false, members, changed: 0, message: parsed.message };
  let changed = 0;
  const updated = (Array.isArray(members) ? members : []).map((member) => {
    if (scope !== "all" && scopeOf(member) !== scope) return member;
    changed++;
    return { ...member, [field]: String(parsed.value) };
  });
  return { ok: true, members: updated, changed, value: parsed.value, message: "" };
}

/** CLP 金额展示：千分位 + “ CLP”（仅正整数；非正整数原样返回）。 */
export function formatClp(value) {
  if (!Number.isInteger(value) || value <= 0) return String(value);
  return String(value).replace(/\B(?=(\d{3})+(?!\d))/g, ".") + " CLP";
}

/** Paris descriptions are sent through the selected official text attribute only. */
export function parisProductSchemaWithoutMappedDescription(schema, descriptionAttributeId) {
  return (Array.isArray(schema) ? schema : []).filter((attr) =>
    !descriptionAttributeId || attr?.attribute_id !== descriptionAttributeId);
}

/** Keep only explicitly compatible Paris fields when recovery changes family. */
export function migrateParisRecoveryAttributes({
  previousProductSchema = [], previousVariantSchema = [], productSchema = [], variantSchema = [],
  attributes = {}, attributeSources = {}, variationAttributes = {}, variationAttributeSources = {},
  variationDims = [], descriptionAttributeId = "",
} = {}) {
  const migrate = (beforeSchema, afterSchema, values, sources) => {
    const before = new Map((Array.isArray(beforeSchema) ? beforeSchema : []).map((item) => [item?.attribute_id, item]));
    const after = new Map((Array.isArray(afterSchema) ? afterSchema : []).map((item) => [item?.attribute_id, item]));
    const nextValues = {}, nextSources = {};
    for (const [id, value] of Object.entries(values || {})) {
      const oldAttr = before.get(id), newAttr = after.get(id);
      const oldType = String(oldAttr?.value_type || oldAttr?.type || "");
      const newType = String(newAttr?.value_type || newAttr?.type || "");
      if (!oldAttr || !newAttr || oldAttr.read_only === true || newAttr.read_only === true
          || !oldType || oldType !== newType || typeof value !== "string" || !value.trim()) continue;
      const domain = Array.isArray(newAttr.domain) ? newAttr.domain : null;
      if (domain && (!domain.every((item) => typeof item === "string") || !domain.includes(value))) continue;
      nextValues[id] = value;
      if (typeof sources?.[id] === "string") nextSources[id] = sources[id];
    }
    return { values: nextValues, sources: nextSources };
  };
  const product = migrate(previousProductSchema, productSchema, attributes, attributeSources);
  const variants = {}, variantSources = {};
  for (const [saleKey, values] of Object.entries(variationAttributes || {})) {
    const result = migrate(previousVariantSchema, variantSchema, values, variationAttributeSources?.[saleKey]);
    if (Object.keys(result.values).length) variants[saleKey] = result.values;
    if (Object.keys(result.sources).length) variantSources[saleKey] = result.sources;
  }
  const descriptionTypes = new Set(["text", "string", "textarea", "richtext", "rich_text"]);
  const oldDescription = (Array.isArray(previousProductSchema) ? previousProductSchema : [])
    .find((item) => item?.attribute_id === descriptionAttributeId);
  const newDescription = (Array.isArray(productSchema) ? productSchema : [])
    .find((item) => item?.attribute_id === descriptionAttributeId);
  const descriptionType = String(newDescription?.value_type || newDescription?.type || "").toLocaleLowerCase();
  const mappedDescription = oldDescription && newDescription && newDescription.read_only !== true
    && descriptionTypes.has(descriptionType) && newDescription.domain == null ? descriptionAttributeId : "";
  const validVariantIds = new Set((Array.isArray(variantSchema) ? variantSchema : [])
    .filter((item) => item && item.read_only !== true && item.allow_variations !== false)
    .map((item) => item.attribute_id));
  return { attributes: product.values, attributeSources: product.sources,
    variationAttributes: variants, variationAttributeSources: variantSources,
    variationDims: (Array.isArray(variationDims) ? variationDims : []).filter((id) => validVariantIds.has(id)),
    descriptionAttributeId: mappedDescription };
}

const PARIS_MEASUREMENT_TYPES = Object.freeze({
  body: "Medidas corporales", garment: "Medidas de la prenda", flat: "Medidas en plano",
});

/** Format only explicit, revision-matched measurements for selected active SKUs. */
export function parisMeasurementGuide(data, revisionId, selected = [], options = []) {
  if (!data || data.revision_id !== revisionId || !Array.isArray(data.records)
      || !Array.isArray(selected) || !Array.isArray(options)) return "";
  const selectedSkus = new Set(selected.map((item) => item?.internal_sku).filter(Boolean));
  const active = new Map(options.filter((item) => item?.active !== false && item?.internal_sku)
    .map((item) => [item.internal_sku, item]));
  const facts = new Map();
  for (const record of data.records) {
    if (typeof record?.size_label !== "string" || !record.size_label.trim()
        || !PARIS_MEASUREMENT_TYPES[record.measurement_type] || !Array.isArray(record.values)) continue;
    const matched = (Array.isArray(record.sku_refs) ? record.sku_refs : [])
      .filter((sku) => selectedSkus.has(sku) && active.has(sku));
    if (!matched.length) continue;
    const values = record.values.filter((value) => typeof value?.label_es === "string" && value.label_es.trim()
      && typeof value.minimum === "string" && typeof value.maximum === "string"
      && typeof value.unit === "string").map((value) =>
      `${value.label_es.trim()}: ${value.minimum === value.maximum ? value.minimum : `${value.minimum}–${value.maximum}`} ${value.unit}`);
    const row = values.length ? values.join("; ") : "";
    const bySize = new Map();
    for (const sku of matched) {
      const option = active.get(sku);
      const dimensions = option?.dimensions && typeof option.dimensions === "object" ? option.dimensions : {};
      const localOneSize = Object.entries(dimensions).some(([name, value]) =>
        /^(size|talla)$/i.test(name) && /^(one[_ -]?size|talla\s+única|única|unica)$/i.test(String(value || "").trim()));
      const label = record.size_label.trim().replace(/^Talla\s+/i, "");
      const size = localOneSize || /^one[_ -]?size$/i.test(label) || /^única$/i.test(label)
        ? "única" : label;
      const group = bySize.get(size) || [];
      group.push({dimensions});
      bySize.set(size, group);
    }
    for (const [size, skuRows] of bySize) {
      const key = `${size}\u0000${record.measurement_type}\u0000${row}`;
      const variants = new Set(facts.get(key)?.variants || []);
      for (const {dimensions} of skuRows) {
        const variant = Object.entries(dimensions).filter(([name, value]) =>
          !/^(size|talla)$/i.test(name) && value != null && String(value).trim())
          .map(([, value]) => String(value).trim()).join(" / ");
        if (variant) variants.add(variant);
      }
      facts.set(key, {size, type: PARIS_MEASUREMENT_TYPES[record.measurement_type], row,
        variants, hasMeasures: values.length > 0});
    }
  }
  if (!facts.size) return "";
  const rowsPerSizeType = new Map();
  for (const fact of facts.values()) {
    const key = `${fact.size}\u0000${fact.type}`;
    rowsPerSizeType.set(key, (rowsPerSizeType.get(key) || 0) + 1);
  }
  const rows = [...facts.values()].map((fact) => {
    const variant = rowsPerSizeType.get(`${fact.size}\u0000${fact.type}`) > 1 && fact.variants.size
      ? ` (${[...fact.variants].sort().join(", ")})` : "";
    return `Talla ${fact.size}${variant}${fact.hasMeasures ? ` — ${fact.type}: ${fact.row}` : ""}`;
  }).sort((a, b) => a.localeCompare(b, "es"));
  return `---\nGuía de tallas\n${rows.join("\n")}`;
}

/** Remove one trailing guide from a saved/editable description, keeping its base text. */
export function parisDescriptionBase(description, generatedGuide = "") {
  const text = typeof description === "string" ? description.trimEnd() : "";
  if (!generatedGuide) return text;
  if (text === generatedGuide) return "";
  if (text.endsWith(`\n\n${generatedGuide}`)) return text.slice(0, -(generatedGuide.length + 2)).trimEnd();
  return text;
}

export function appendParisMeasurementGuide(description, generatedGuide) {
  const base = parisDescriptionBase(description, generatedGuide);
  return generatedGuide ? `${base}${base ? "\n\n" : ""}${generatedGuide}` : base;
}

/** Paris official domains can be very large (for example, thousands of brands).
 * Return only a small, label-backed window for an accessible local search picker. */
export function searchParisAttributeValues(attr, query = "", limit = 25) {
  const domain = Array.isArray(attr?.domain) ? attr.domain : [];
  const labels = new Map((Array.isArray(attr?.value_labels) ? attr.value_labels : [])
    .filter((item) => typeof item?.value_id === "string" && typeof item?.label === "string")
    .map((item) => [item.value_id, item.label]));
  const needle = String(query || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLocaleLowerCase().trim();
  const cap = Number.isInteger(limit) ? Math.max(1, Math.min(limit, 50)) : 25;
  const matches = [];
  for (const valueId of domain) {
    if (typeof valueId !== "string") continue;
    const label = labels.get(valueId);
    if (!label) continue;
    const normalized = label.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLocaleLowerCase();
    if (needle && !normalized.includes(needle)) continue;
    matches.push({ value_id: valueId, label });
    if (matches.length >= cap) break;
  }
  return matches;
}

export function matchAttributeDomainValue(attr, rawValue) {
  if (!Array.isArray(attr?.domain)) return "";
  const direct = matchDomainValue(attr.domain, rawValue);
  if (direct) return direct;
  const target = normalizeFactToken(rawValue);
  if (!target) return "";
  const row = (Array.isArray(attr.value_labels) ? attr.value_labels : [])
    .find((item) => typeof item?.value_id === "string" && attr.domain.includes(item.value_id)
      && typeof item.label === "string" && normalizeFactToken(item.label) === target);
  return row?.value_id || "";
}

/** Paris only requires equal member prices when all members share one listing. */
export function parisMemberPricesMismatch(members, listingMode) {
  if (listingMode !== "one_listing_with_variations") return false;
  const prices = (Array.isArray(members) ? members : [])
    .map((member) => member?.price).filter((value) => value !== "" && value != null);
  return prices.length > 1 && prices.some((value) => value !== prices[0]);
}

export function normalizeParisSiteName(value) {
  return String(value || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "")
    .toLocaleLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
}

export function parisSiteKind(store) {
  const name = normalizeParisSiteName(typeof store === "string" ? store : store?.name);
  if (name === "paris ecommers") return "paris";
  if (name === "easy cl ecommerce") return "easy";
  return "";
}

export function normalizeParisStoreOptions(value) {
  if (!Array.isArray(value)) return [];
  const seen = new Set();
  return value.filter((row) => row && isOpaqueToken(row.id) && typeof row.name === "string" && row.name.trim())
    .map((row) => ({ id: row.id, name: row.name.trim(),
      ...(isOpaqueToken(row.channel_id) ? { channel_id: row.channel_id } : {}),
      ...(typeof row.channel_name === "string" && row.channel_name.trim() ? { channel_name: row.channel_name.trim() } : {}),
      ...(typeof row.channel_url === "string" && row.channel_url.trim() ? { channel_url: row.channel_url.trim() } : {}) }))
    .filter((row) => !seen.has(row.id) && seen.add(row.id));
}

export function defaultParisSiteSelection(stores = []) {
  const paris = stores.find((store) => parisSiteKind(store) === "paris");
  const easy = stores.find((store) => parisSiteKind(store) === "easy");
  const selectedStorePriceIds = [...new Set([paris?.id, easy?.id].filter((id) => isOpaqueToken(id)))];
  return { storePriceId: paris?.id || easy?.id || "", selectedStorePriceIds };
}

export function parisEligibleStoreIds({ categoryId, responseCategoryId, eligibleChannelIds, stores = [] } = {}) {
  if (!isOpaqueToken(categoryId) || responseCategoryId !== categoryId || !Array.isArray(eligibleChannelIds)
      || eligibleChannelIds.some((id) => !isOpaqueToken(id))) return null;
  const eligibleChannels = new Set(eligibleChannelIds);
  return normalizeParisStoreOptions(stores)
    .filter((store) => store.channel_id && eligibleChannels.has(store.channel_id))
    .map((store) => store.id);
}

export function parisPricingEligibilityMatches({ categoryId, eligibilityCategoryId, eligibleChannelIds } = {}) {
  return isOpaqueToken(categoryId) && eligibilityCategoryId === categoryId && Array.isArray(eligibleChannelIds);
}

export function parisPricingResponseIsCurrent({ request, latestRequest, accountKey, currentAccountKey,
  categoryId, currentCategoryId } = {}) {
  return request === latestRequest && accountKey === currentAccountKey && categoryId === currentCategoryId;
}

export function parisSiteSelectionForEligibility({ stores = [], eligibleStoreIds = [], selectedStorePriceIds = [],
  storePriceId = "", siteSelectionInitialized = false } = {}) {
  const eligible = new Set(eligibleStoreIds);
  const eligibleStores = normalizeParisStoreOptions(stores).filter((store) => eligible.has(store.id));
  const defaultSelection = defaultParisSiteSelection(eligibleStores);
  let selected = siteSelectionInitialized && Array.isArray(selectedStorePriceIds)
    ? [...new Set(selectedStorePriceIds.filter((id) => eligible.has(id)))] : [];
  if (selected.length === 0) selected = defaultSelection.selectedStorePriceIds;
  const primary = selected.includes(storePriceId) ? storePriceId
    : selected.includes(defaultSelection.storePriceId) ? defaultSelection.storePriceId : selected[0] || "";
  return { storePriceId: primary, selectedStorePriceIds: selected };
}

export function buildParisPricingPayload({ storePriceId = "", priceTypeId = "", selectedStorePriceIds = [],
  samePrice = true, priceOverrides = {}, members = [] } = {}) {
  if (!isOpaqueToken(storePriceId) || !isOpaqueToken(priceTypeId)) throw new Error("Paris 主站店铺价目与价格类型必须选择");
  const selected = new Set((Array.isArray(selectedStorePriceIds) ? selectedStorePriceIds : []).filter(isOpaqueToken));
  selected.add(storePriceId);
  const additionalStorePriceIds = [...selected].filter((id) => id !== storePriceId);
  const overrides = {};
  if (!samePrice) {
    const memberKeys = new Set((Array.isArray(members) ? members : [])
      .map((member) => member?.sale_identity || member?.internal_sku).filter(isOpaqueToken));
    for (const storeId of additionalStorePriceIds) {
      const sourceRows = priceOverrides && typeof priceOverrides === "object" ? priceOverrides[storeId] : null;
      if (!sourceRows || typeof sourceRows !== "object" || Array.isArray(sourceRows)) continue;
      const prices = {};
      for (const [saleKey, rawPrice] of Object.entries(sourceRows)) {
        if (!memberKeys.has(saleKey)) continue;
        const parsed = parsePositiveInt(String(rawPrice));
        if (!parsed.ok) throw new Error(`Paris 额外站点 ${storeId} 的 ${saleKey} 售价：${parsed.message}`);
        prices[saleKey] = parsed.value;
      }
      if (Object.keys(prices).length) overrides[storeId] = prices;
    }
  }
  return { store_price_id: storePriceId, price_type_id: priceTypeId,
    additional_store_price_ids: additionalStorePriceIds,
    ...(Object.keys(overrides).length ? { price_overrides: overrides } : {}) };
}

/** 时间展示：本地时区 “YYYY-MM-DD HH:mm:ss”；非法输入返回 “—”。 */
export function formatDateTime(value) {
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  const p = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${p(date.getMonth() + 1)}-${p(date.getDate())} ` +
    `${p(date.getHours())}:${p(date.getMinutes())}:${p(date.getSeconds())}`;
}

/** 白名单中文状态函数：未知 token 保留原文（不伪造翻译）。 */
function zhLookup(map) {
  return (token) => (map[token] !== undefined ? map[token] : token);
}
export const channelZh = zhLookup(CHANNEL_ZH);
export const accountStatusZh = zhLookup(ACCOUNT_STATUS_ZH);
export const lifecycleZh = zhLookup(LIFECYCLE_ZH);
const PACKAGE_ID_ATTRIBUTES = new Set(["GTIN", "EAN", "UPC", "ISBN", "MPN", "PRODUCT_ID", "PRODUCT_IDENTIFIER", "ITEM_ID", "SELLER_SKU", "SALE_FORMAT", "UNITS_PER_PACK", "CERTIFICATION", "CERTIFICATION_NUMBER", "CERTIFICATE_NUMBER", "REGISTRATION_NUMBER"]);

/** True historical source rows only; multiple listings from one plan are one source. */
export function publishedSourceRows(context = {}) {
  const unique = new Map();
  for (const source of Array.isArray(context.sources) ? context.sources : []) {
    if (source?.listing?.external_listing_id && source?.plan?.content
        && source.plan.status !== "draft" && source.plan.frozen_payload
        && !unique.has(source.plan.plan_id)) unique.set(source.plan.plan_id, source);
  }
  return [...unique.values()].sort((a, b) => String(b.listing.created_at || "").localeCompare(String(a.listing.created_at || "")));
}

function publishedSingleUnitSources(sources = []) {
  return sources.filter((source) => {
    const plan = source?.plan || {};
    const members = Array.isArray(plan.members) ? plan.members : [];
    const fixedBundle = plan.packaging_kind === "fixed_bundle"
      || members.some((member) => member?.packaging_kind === "fixed_bundle");
    const unitsAreSingle = members.length
      ? members.every((member) => Number(member?.units_per_sale) === 1)
      : Number(plan.units_per_sale) === 1;
    return !plan.packaging_id && !fixedBundle && unitsAreSingle;
  });
}

function preferredPublishedPrefillCandidates(sources = [], packagingId = null) {
  const rows = Array.isArray(sources) ? sources : [];
  const singles = publishedSingleUnitSources(rows);
  if (singles.length) return singles;
  if (!packagingId) return [];
  return rows.filter((source) => (source?.plan?.packaging_id || null) === (packagingId || null));
}

/**
 * Choose safe historical text evidence. Single-unit history is reusable for
 * every sale package; exact-package history is a fallback when no single-unit
 * source exists. Category disagreement never picks an arbitrary source.
 */
export function selectPublishedPrefillSource(sources = [], {
  packagingId = null, categoryId = "", explicitSourceId = "", explicitSelection = false,
} = {}) {
  const rows = Array.isArray(sources) ? sources : [];
  if (explicitSelection) return rows.find((source) => source?.plan?.plan_id === explicitSourceId) || null;
  let candidates = preferredPublishedPrefillCandidates(rows, packagingId);
  if (categoryId) candidates = candidates.filter((source) => source?.plan?.content?.category_id === categoryId);
  if (!candidates.length) return null;
  if (!categoryId && new Set(candidates.map((source) => source?.plan?.content?.category_id || "")).size !== 1) return null;
  return [...candidates].sort((a, b) => String(b.listing?.created_at || b.plan?.created_at || "")
    .localeCompare(String(a.listing?.created_at || a.plan?.created_at || "")))[0] || null;
}

/** Pick an exact package-bound main image; never substitute another package's image. */
export function packagingHeroVersionId(packaging, singleHeroVersionId = "", selectedPackagingId = null) {
  if (!packaging && selectedPackagingId) return "";
  return packaging ? (packaging.kind === "fixed_bundle" ? "" : (packaging.hero_version_id || ""))
    : (singleHeroVersionId || "");
}

/** Categories for preferred text history: single-unit sources first, then exact package. */
export function publishedCategoryIds(sources = [], packagingId = null) {
  const rows = preferredPublishedPrefillCandidates(sources, packagingId);
  return [...new Set(rows.map((source) => source.plan.content?.category_id).filter(Boolean))];
}

/** Return one safe SIZE_GRID_ROW_ID shared by every fixed-bundle component.
 * Each component must have unambiguous published evidence from the current
 * category and exact grid. Conflicting or incomplete history returns null. */
export function fixedBundleSizeGridConsensus({sources = [], components = [], gridId = "", categoryId = ""} = {}) {
  const grid = typeof gridId === "string" ? gridId.trim() : "";
  if (!grid || !categoryId || !Array.isArray(components) || components.length === 0) return null;
  const skus = components.map(component => component?.internal_sku);
  if (skus.some(sku => typeof sku !== "string" || !sku.trim())) return null;
  const candidates = [];
  for (const source of Array.isArray(sources) ? sources : []) {
    const plan = source?.plan;
    const content = plan?.content;
    if (content?.category_id !== categoryId || content?.attributes?.SIZE_GRID_ID !== grid) continue;
    const members = Array.isArray(plan?.members) ? plan.members : [];
    const rows = [];
    for (const sku of skus) {
      if (!members.some(member => member?.internal_sku === sku && member.packaging_kind !== "fixed_bundle")) break;
      const values = content.variation_attributes?.[sku];
      const rowId = typeof values?.SIZE_GRID_ROW_ID === "string" ? values.SIZE_GRID_ROW_ID.trim() : "";
      const size = typeof values?.SIZE === "string" ? values.SIZE.trim() : "";
      if (sizeGridRowIssue(grid, rowId) || !size) break;
      rows.push({rowId, size});
    }
    if (rows.length !== skus.length) continue;
    const signatures = new Set(rows.map(item => `${item.rowId}\u001f${item.size}`));
    if (signatures.size === 1) candidates.push(rows[0]);
  }
  const signatures = new Set(candidates.map(item => `${item.rowId}\u001f${item.size}`));
  if (candidates.length === 0 || signatures.size !== 1) return null;
  return candidates[0];
}

/** Fixed-bundle identity includes the exact immutable packaging version and composition. */
export function sameFixedPackaging(plan, packaging) {
  if (!plan || !packaging || plan.packaging_id !== packaging.packaging_id
      || plan.packaging_version !== packaging.version) return false;
  const signature = (rows) => (Array.isArray(rows) ? rows : []).map((row) =>
    `${row.internal_sku || ""}\u0000${Number(row.quantity) || 0}`
  ).sort().join("\u0001");
  const planComponents = plan.members?.[0]?.components;
  return signature(planComponents) !== "" && signature(planComponents) === signature(packaging.components);
}

/** Keep historical per-SKU values only for attributes the active schema permits as variations. */
export function applicableHistoricalVariationAttributes(values = {}, schema = []) {
  const allowed = new Set((Array.isArray(schema) ? schema : [])
    .filter((attribute) => attribute?.allow_variations === true && attribute.read_only !== true)
    .map((attribute) => attribute.attribute_id));
  allowed.add("SIZE_GRID_ROW_ID");
  return Object.fromEntries(Object.entries(values || {}).filter(([id]) =>
    allowed.has(id) && !PACKAGE_ID_ATTRIBUTES.has(id)
  ));
}

export function defaultVariationDimsForSchema(schema = [], userProduct = false) {
  return variationCapableAttrs(schema, userProduct)
    .map((attribute) => attribute.attribute_id)
    .filter((attributeId) => attributeId !== "SIZE_GRID_ROW_ID");
}

/** Apply the current Paris variant schema's existing eligibility rule by attribute ID. */
export function parisVariationAttributeIds(schema = []) {
  return new Set((Array.isArray(schema) ? schema : [])
    .filter((attribute) => attribute && attribute.read_only !== true && attribute.allow_variations !== false
      && typeof attribute.attribute_id === "string" && attribute.attribute_id)
    .map((attribute) => attribute.attribute_id));
}

/** Keep saved optional dimensions and always include the current official required dimensions. */
export function parisVariationDims(schema = [], selected = []) {
  const validIds = parisVariationAttributeIds(schema);
  const requiredIds = (Array.isArray(schema) ? schema : [])
    .filter((attribute) => attribute && attribute.read_only !== true && attribute.required === true
      && attribute.allow_variations !== false && typeof attribute.attribute_id === "string"
      && attribute.attribute_id)
    .map((attribute) => attribute.attribute_id);
  return [...new Set([
    ...(Array.isArray(selected) ? selected.filter((id) => validIds.has(id)) : []),
    ...requiredIds,
  ])];
}

export function modeChangeClearsVariationValues(nextMode, { userProduct = false, paris = false } = {}) {
  return nextMode === "one_listing_per_sku" && !userProduct && !paris;
}

/** Drop cached selection edits when the account/product/revision/category scope changes. */
export function scopedVariationAttributeCache(cache, scope) {
  return cache && cache.scope === scope && cache.values && typeof cache.values === "object"
    ? cache : { scope, values: {} };
}

/** Keep deselected values local and restore them exactly, including an explicit manual clear. */
export function toggleVariationAttributeValue({
  attributeId, checked, selected = [], existing = {}, sources = {}, cache = {},
} = {}) {
  const values = Object.fromEntries(Object.entries(existing || {}).map(([sku, row]) => [sku, Object.assign({}, row)]));
  const nextSources = Object.fromEntries(Object.entries(sources || {}).map(([sku, row]) => [sku, Object.assign({}, row)]));
  const nextCache = Object.fromEntries(Object.entries(cache || {}).map(([sku, row]) => [sku, Object.assign({}, row)]));
  for (const item of Array.isArray(selected) ? selected : []) {
    const sku = item?.sale_identity || item?.internal_sku;
    if (!sku) continue;
    if (checked && !Object.prototype.hasOwnProperty.call(nextCache[sku] || {}, attributeId)) continue;
    const row = values[sku] || (values[sku] = {});
    const sourceRow = nextSources[sku] || (nextSources[sku] = {});
    const cached = nextCache[sku] || (nextCache[sku] = {});
    if (checked) {
      const saved = cached[attributeId];
      if (saved.hasValue) row[attributeId] = saved.value;
      else delete row[attributeId];
      if (saved.source) sourceRow[attributeId] = saved.source;
      else delete sourceRow[attributeId];
      delete cached[attributeId];
    } else {
      const hasValue = Object.prototype.hasOwnProperty.call(row, attributeId);
      const hasSource = Object.prototype.hasOwnProperty.call(sourceRow, attributeId);
      if (hasValue || hasSource) cached[attributeId] = {
        hasValue, value: typeof row[attributeId] === "string" ? row[attributeId] : "",
        source: hasSource ? sourceRow[attributeId] : "",
      };
      delete row[attributeId];
      delete sourceRow[attributeId];
    }
    if (Object.keys(row).length === 0) delete values[sku];
    if (Object.keys(sourceRow).length === 0) delete nextSources[sku];
    if (Object.keys(cached).length === 0) delete nextCache[sku];
  }
  return { values, sources: nextSources, cache: nextCache };
}

/** Keep historical published copy unchanged across packaging choices. */
export function adjustPublishedText(text, fromUnits, toUnits) {
  const original = String(text || "");
  // Published copy is user-reviewed. Packaging quantity belongs to the plan
  // identity and must not rewrite historical title or description text.
  return { text: original, safe: true };
}
export const planStatusZh = zhLookup(PLAN_STATUS_ZH);
export const listingModeZh = zhLookup(LISTING_MODE_ZH);
export function planModeZh(plan) {
  return plan?.account_config_snapshot?.publishing_model === "user_product"
    ? "同一商品系列 · 变体平铺" : listingModeZh(plan?.listing_mode);
}
export const submissionStatusZh = zhLookup(SUBMISSION_STATUS_ZH);
export const operationZh = zhLookup(OPERATION_ZH);
export const mediaStateZh = zhLookup(MEDIA_PREP_STATE_ZH);
export const jobStatusZh = zhLookup(JOB_STATUS_ZH);
export const queryStatusZh = zhLookup(QUERY_STATUS_ZH);
export const uncertainReasonZh = zhLookup(UNCERTAIN_REASON_ZH);

/** 状态 → 视觉 tone（chip 底色；字形 + 文本双信号在渲染层保证）。 */
const TONE = Object.freeze({ ok: "ok", warn: "warn", error: "error", neutral: "neutral" });
export function submissionTone(status) {
  switch (status) {
    case "succeeded": return TONE.ok;
    case "queued":
    case "sending":
    case "reconciling": return TONE.neutral;
    case "blocked":
    case "unknown":
    case "needs_review": return TONE.warn;
    case "failed": return TONE.error;
    default: return TONE.neutral;
  }
}
export function jobTone(status) {
  switch (status) {
    case "succeeded": return TONE.ok;
    case "running":
    case "pending": return TONE.neutral;
    case "failed":
    case "unknown": return TONE.warn;
    default: return TONE.neutral;
  }
}
export function planTone(status) {
  switch (status) {
    case "confirmed": return TONE.ok;
    case "blocked_price_changed": return TONE.warn;
    case "canceled":
    case "partially_canceled": return TONE.neutral;
    default: return TONE.neutral;
  }
}
export function lifecycleTone(status) {
  switch (status) {
    case "active": return TONE.ok;
    case "stopping": return TONE.warn;
    default: return TONE.neutral;
  }
}
export function queryTone(status) {
  return status === "succeeded" ? TONE.ok : TONE.error;
}

//: 需要留意的开放状态集合。
export const OPEN_SUBMISSION_STATUSES = Object.freeze([
  "queued", "blocked", "sending", "unknown", "reconciling", "needs_review", "failed",
]);
export function submissionIsOpen(status) {
  return OPEN_SUBMISSION_STATUSES.indexOf(status) !== -1;
}
export function jobIsRunning(status) {
  return status === "pending" || status === "running";
}
export function isOpaque(value) { return isOpaqueToken(value); }

/** 全局商品目录项 → 商品下拉选项（纯函数；确定性、可 Node 测试）。
 *
 * 输入为目录 JSON ``data.items``（每项为现有 ``CatalogProductSummary`` 公开投影）。
 * 只保留合法 token 的身份，不猜测 / 不补默认值；选项文本 = 西语 ``name`` +
 * ``product_key``（无名称时退化为 product_key）；``revision_id`` 一并带出，供选中时
 * 锁定来源 Revision。顺序 = 目录顺序（服务端已按 product_key 升序）。
 */
export function catalogProductOptions(items) {
  const list = Array.isArray(items) ? items : [];
  const out = [];
  for (const item of list) {
    if (!item || typeof item !== "object" || Array.isArray(item)) continue;
    if (!isOpaqueToken(item.product_key)) continue;
    const name = typeof item.name === "string" ? item.name.trim() : "";
    const revisionId = isOpaqueToken(item.revision_id) ? item.revision_id : "";
    const thumbnailSha = typeof item.thumbnail_sha256 === "string"
      && SHA256_RE.test(item.thumbnail_sha256) ? item.thumbnail_sha256 : "";
    out.push({
      product_key: item.product_key,
      name,
      revision_id: revisionId,
      thumbnail_sha256: thumbnailSha,
      thumbnail_url: thumbnailSha
        ? `/api/v1/products/${encodeURIComponent(item.product_key)}/gallery/${thumbnailSha}`
        : "",
      label: name ? `${name}（${item.product_key}）` : item.product_key,
    });
  }
  return out;
}

/** 账号角色 → 写/发布能力（机器 token；前端只用于隐藏控件）。 */
export function roleCanWrite(roleValue) {
  return roleValue !== "viewer";
}
export function roleCanPublish(roleValue) {
  return roleValue === "publisher" || roleValue === "admin";
}

/** Submission 在当前状态与能力下允许显示的动作集合（顺序稳定；空 = 无动作）。 */
export function submissionActionsFor(status, caps = {}, submission = null) {
  const canWrite = !!caps.canWrite;
  const canPublish = !!caps.canPublish;
  const canSync = caps.canSync !== false;
  const actions = [];
  switch (status) {
    case "confirmed":
      if (canPublish) {
        actions.push({ action: "cancel", label: "取消", needsReason: true });
      }
      break;
    case "queued":
      if (canPublish) {
        actions.push({ action: "cancel", label: "取消", needsReason: true });
      }
      break;
    case "blocked":
      if (canPublish) {
        actions.push({ action: "requeue", label: "重新检查并执行", needsReason: false });
        actions.push({ action: "cancel", label: "取消", needsReason: true });
      }
      break;
    case "failed":
      if (canPublish && submission?.recovery?.can_resubmit === true) {
        actions.push({ action: "resubmit", label: "重新提交（生成新提交记录）", needsReason: false });
      }
      if (canSync && submission?.recovery?.can_reconcile === true) {
        actions.push({ action: "reconcile", label: "发起只读对账", needsReason: false });
      }
      break;
    case "needs_review":
      if (canPublish && submission?.recovery?.can_resubmit === true) {
        actions.push({ action: "resubmit", label: "重新提交（生成新提交记录）", needsReason: false });
      }
      break;
    case "unknown":
      if (canSync) {
        actions.push({ action: "reconcile", label: "发起只读对账", needsReason: false });
      }
      break;
    default:
      break;
  }
  return actions;
}

/** 账号页待处理清单（只聚合需要人关注的事项，运行中的 Job 在提交行内展示）。 */
export function pendingItemsOf({ plans = [], listings = [], submissions = [] } = {}) {
  const items = [];
  for (const plan of plans) {
    if (plan.status === "blocked_price_changed") {
      items.push({
        kind: "plan",
        id: plan.plan_id,
        title: plan.plan_id,
        detail: "确认后售价变化；原计划不执行，需克隆为新草稿重新确认。",
        statusText: planStatusZh(plan.status),
        tone: planTone(plan.status),
        time: plan.updated_at || plan.created_at,
        href: `/channel/plans/${encodeURIComponent(plan.plan_id)}`,
      });
    }
  }
  for (const listing of listings) {
    if (listing.lifecycle_status === "stopping") {
      items.push({
        kind: "listing",
        id: listing.listing_key,
        title: listing.listing_key,
        detail: "下架处理中；结果未知前仍可能在线。",
        statusText: lifecycleZh(listing.lifecycle_status),
        tone: lifecycleTone(listing.lifecycle_status),
        time: listing.created_at,
        href: `/channel/listings/${encodeURIComponent(listing.channel_account_key)}/${encodeURIComponent(listing.listing_key)}`,
      });
    }
  }
  for (const sub of submissions) {
    if (!submissionIsOpen(sub.status)) continue;
    const detail = {
      queued: "排队等待 Worker 领取；发布者可在领取前取消。",
      blocked: sub.blocked_reason || "发送前门禁未通过（如库存不足、价格变化）；修复后由发布者重新检查并执行。",
      sending: "渠道写请求执行中。",
      unknown: "超时/断线/响应丢失等不确定结果；禁止自动重发，请先发起只读对账。",
      reconciling: "只读对账执行中。",
      needs_review: sub.needs_review_reason || "对账仍无法确认目标状态，需人工核对渠道后台。",
      failed: "渠道明确拒绝或执行失败；可查看 Listing 详情后由发布者重新提交。",
    }[sub.status];
    items.push({
      kind: "submission",
      id: sub.submission_id,
      title: sub.submission_id,
      detail: detail || "",
      statusText: submissionStatusZh(sub.status),
      tone: submissionTone(sub.status),
      time: sub.updated_at || sub.created_at,
      href: `/channel/listings/${encodeURIComponent(sub.channel_account_key)}/${encodeURIComponent(sub.listing_key)}`,
    });
  }
  items.sort((a, b) => String(a.time || "").localeCompare(String(b.time || "")));
  return items;
}

/** 本地统计（派生；总览与账号页共用同一规则）。 */
export function deriveStats({ plans = [], listings = [], submissions = [], jobs = [] } = {}) {
  const count = (list, pred) => list.filter(pred).length;
  const planDrafts = count(plans, (p) => p.status === "draft");
  const plansConfirmed = count(plans, (p) => p.status === "confirmed");
  const plansBlocked = count(plans, (p) => p.status === "blocked_price_changed");
  const listingsActive = count(listings, (l) => l.lifecycle_status === "active");
  const jobsRunning = count(jobs, (j) => jobIsRunning(j.status));
  const pending = pendingItemsOf({ plans, listings, submissions }).length;
  return {
    plan_drafts: planDrafts,
    plans_confirmed: plansConfirmed,
    plans_blocked_price_changed: plansBlocked,
    listings_active: listingsActive,
    listings_total: listings.length,
    pending,
    jobs_running: jobsRunning,
    submissions_total: submissions.length,
  };
}

/** 观测值键 → 中文标签（未知键原样保留）。 */
export function snapshotValueLabel(key) {
  return SNAPSHOT_VALUE_LABEL[key] !== undefined ? SNAPSHOT_VALUE_LABEL[key] : key;
}

/** 账号轻量检查 → 展示信息 {tone, text, expiresText}。 */
export function accountCheckInfo(check) {
  if (!check || typeof check !== "object") {
    return { tone: "neutral", text: "无检查记录", expiresText: "" };
  }
  if (check.ok === true && check.authorized !== false) {
    return { tone: "ok", text: "凭证授权正常", expiresText: check.credential_expires_at || "" };
  }
  if (check.ok === true) {
    return { tone: "warn", text: "未授权（凭证无效）", expiresText: check.credential_expires_at || "" };
  }
  return {
    tone: "error",
    text: check.message || "轻量授权检查失败",
    expiresText: check.credential_expires_at || "",
  };
}

//: VLM 建议种类白名单（Codex 冻结决策：渠道层 VLM 只辅助类目搜索词，不得辅助
//: 标题/描述等发布内容，也不产生 category_id / 数值）。
export const AI_SUGGESTION_KINDS = Object.freeze([
  "category_search_term",
]);

/** 建议请求体：只允许 category_search_term；只携带账号/搜索上下文文本。 */
export function aiSuggestionBody(kind, { channel_account_key, current } = {}) {
  if (kind !== "category_search_term") {
    throw new Error(`unsupported ai suggestion kind: ${kind}`);
  }
  if (!isOpaqueToken(channel_account_key)) {
    throw new Error("invalid channel_account_key");
  }
  const body = { kind, channel_account_key };
  if (typeof current === "string" && current.length > 0 && current.length <= 200) {
    body.current = current;
  }
  return body;
}

/** 类目建议请求只绑定本地账号、商品 Revision 与搜索词，不携带属性或原始描述。 */
export function mergeCategorySearchTerms(existingTerms = [], addedTerms = []) {
  if (!Array.isArray(existingTerms) || !Array.isArray(addedTerms)) throw new Error("invalid search_terms");
  const terms = [];
  const seen = new Set();
  for (const raw of [...existingTerms, ...addedTerms]) {
    if (typeof raw !== "string") throw new Error("invalid search_terms");
    const term = raw.trim();
    if (!term) continue;
    const key = term.toLocaleLowerCase();
    if (!seen.has(key)) { seen.add(key); terms.push(term); }
  }
  return terms;
}

const CATEGORY_SEARCH_FAILURE_LABELS = Object.freeze({
  search_failed: "暂未取得结果，请稍后重新查询",
  rate_limited: "官方查询频率受限，请稍后重试",
  credential_unavailable: "官方查询授权暂不可用，请检查本地账号配置",
  unauthorized: "官方查询授权暂不可用",
  forbidden: "官方查询授权暂不可用",
  not_found: "该关键词未取得官方候选",
  timeout: "官方查询暂时超时，请稍后重试",
});

export function categorySearchFailureMessage(reason) {
  return typeof reason === "string" ? CATEGORY_SEARCH_FAILURE_LABELS[reason] || "查询失败" : "查询失败";
}

export function normalizeCategorySearchTerms(searchTerms = []) {
  if (!Array.isArray(searchTerms)) throw new Error("invalid search_terms");
  const terms = mergeCategorySearchTerms(searchTerms);
  if (terms.some((term) => term.length > 200)) throw new Error("search term exceeds 200 characters");
  if (terms.length === 0) throw new Error("at least one search term is required");
  if (terms.length > 12) throw new Error("at most 12 search terms are supported");
  return terms;
}

function normalizeCategoryRecommendationTerms(searchTerms = []) {
  if (!Array.isArray(searchTerms)) throw new Error("invalid search_terms");
  const terms = mergeCategorySearchTerms(searchTerms);
  if (terms.some((term) => term.length > 200)) throw new Error("search term exceeds 200 characters");
  if (terms.length === 0) throw new Error("at least one search term is required");
  return terms;
}

function categoryRecommendationBatches(searchTerms, batchSize = 12) {
  if (!Array.isArray(searchTerms) || !Number.isInteger(batchSize) || batchSize < 1) {
    throw new Error("invalid recommendation batches");
  }
  const batches = [];
  for (let index = 0; index < searchTerms.length; index += batchSize) {
    batches.push(searchTerms.slice(index, index + batchSize));
  }
  return batches;
}

export function channelSourceRevision(workspaceRevision, catalogRevision = "") {
  return typeof workspaceRevision === "string" && workspaceRevision.trim()
    ? workspaceRevision : (typeof catalogRevision === "string" ? catalogRevision : "");
}

export function channelRevisionRecoveryConflict({ selected = [], options = [], packagingId = "",
  packagingVersion = null, packagings = [], heroRef = "", heroes = [] } = {}) {
  const activeSkus = new Set(options.map((option) => option?.internal_sku).filter(Boolean));
  const missingSkus = selected.flatMap((member) => member?.packaging_kind === "fixed_bundle"
    ? (Array.isArray(member.components) ? member.components : [])
      .filter((component) => !activeSkus.has(component?.internal_sku)).map((component) => component?.internal_sku).filter(Boolean)
    : activeSkus.has(member?.internal_sku) ? [] : [member?.internal_sku].filter(Boolean));
  if (missingSkus.length) return `所选 SKU 已不在最新商品资料中：${[...new Set(missingSkus)].join("、")}。原填写内容已保留`;
  if (packagingId && !packagings.some((item) => item?.packaging_id === packagingId && item.version === packagingVersion)) {
    return "当前销售包装已更新或停用。原填写内容已保留，请先复核包装";
  }
  if (heroRef && !heroes.some((item) => (item.version_id || item.hero_version_id || item.id) === heroRef)) {
    return "当前主图版本已不可用。原填写内容已保留，请先重新选择主图";
  }
  return "";
}

export function channelRevisionRecoveryManualVariationAttributes(values = {}, sources = {}, options = []) {
  const activeSkus = new Set(options.map((option) => option?.internal_sku).filter(Boolean));
  return Object.fromEntries(Object.entries(values).map(([sku, attrs]) => [sku,
    Object.fromEntries(Object.entries(attrs || {}).filter(([id, value]) => sources[sku]?.[id] === "manual"
      && typeof value === "string"))]).filter(([sku, attrs]) => activeSkus.has(sku) && Object.keys(attrs).length));
}

function categoryRecommendationRequestMustStop(error) {
  const signals = [error?.code, error?.reason].filter((value) => typeof value === "string")
    .map((value) => value.toLocaleLowerCase());
  if (signals.some((value) => ["unauthorized", "forbidden", "csrf_refreshed", "csrf_refresh_failed",
    "input_context_invalid",
    "network_error", "revision_drift", "http_401", "http_403", "http_502", "http_503", "http_504"].includes(value)
    || /^http_(401|403|502|503|504)$/.test(value) || value.startsWith("csrf_"))) return true;
  const message = typeof error?.message === "string" ? error.message : "";
  return message.includes("安全令牌") || message.includes("无法连接服务");
}

function categoryRecommendationSafeApiMessage(error) {
  if (error?.reason === "revision_drift") return "商品资料已更新，需先重新读取最新资料。";
  if (error?.reason === "input_context_invalid") {
    const field = typeof error?.field === "string" && /^[a-z][a-z0-9_]{0,63}$/.test(error.field)
      ? error.field : "";
    const limit = Number.isSafeInteger(error?.limit) && error.limit > 0 && error.limit <= 20_000
      ? error.limit.toLocaleString("en-US") : "";
    if (field && limit) {
      return `商品资料无法用于推荐：字段“${field}”超过支持长度（上限 ${limit} 字符）；请联系管理员处理。`;
    }
    return field
      ? `商品资料无法用于推荐：字段“${field}”结构或内容不符合支持范围；请联系管理员处理。`
      : "商品资料无法用于推荐：商品事实结构或总上下文超出支持范围；请联系管理员处理。";
  }
  if (typeof error?.code !== "string" && typeof error?.reason !== "string"
      && !categoryRecommendationRequestMustStop(error)) return "";
  const message = typeof error?.message === "string" ? error.message.trim() : "";
  return message && message.length <= 500 ? message : "推荐请求失败，请检查账号状态后重试。";
}

function mergeCategoryRecommendationBatchResults(results, sourceRevisionId, isParis) {
  const candidatesById = new Map();
  const searchResults = [];
  const recommendations = [];
  let failedBatches = 0;
  const familyTreeResults = new Map();
  const selectedFamilies = new Set();
  const familySelectionStatuses = [];
  let familySelectionFailed = false;
  const omissions = {};

  for (const item of results) {
    if (item?.status === "skipped") {
      for (const term of item.terms || []) {
        searchResults.push({ search_term: term, status: "not_run", reason: "request_stopped" });
      }
      continue;
    }
    if (!item || item.status !== "success" || !item.data) {
      failedBatches += 1;
      for (const term of item?.terms || []) {
        searchResults.push({ search_term: term, status: "failed", reason: "search_failed" });
      }
      continue;
    }
    const data = item.data;
    searchResults.push(...(Array.isArray(data.search_results) ? data.search_results : []));
    for (const candidate of data.candidates) {
      const key = isParis ? `${candidate.family_id}\u0000${candidate.category_id}` : candidate.category_id;
      const previous = candidatesById.get(key);
      if (!previous) {
        candidatesById.set(key, { ...candidate,
          source_search_terms: [...new Set(candidate.source_search_terms || [])] });
        continue;
      }
      const stableFields = isParis
        ? ["family_id", "family_name", "category_id", "category_name", "official_path"]
        : ["category_id", "name"];
      if (stableFields.some((field) => previous[field] !== candidate[field])
          || (!isParis && previous.path_status === "verified" && candidate.path_status === "verified"
            && JSON.stringify(previous.path_from_root) !== JSON.stringify(candidate.path_from_root))) {
        throw new Error("conflicting category candidate across recommendation batches");
      }
      previous.source_search_terms = [...new Set([
        ...(previous.source_search_terms || []), ...(candidate.source_search_terms || []),
      ])];
      if (!isParis && candidate.path_status === "verified") {
        previous.path_status = "verified";
        previous.path_from_root = candidate.path_from_root;
      }
    }
    const recommendation = data.recommendation || {};
    const id = recommendation.recommended_category_id;
    const familyId = isParis ? recommendation.recommended_family_id : null;
    recommendations.push({ id: typeof id === "string" && id ? id : null,
      familyId: typeof familyId === "string" && familyId ? familyId : null,
      reason: typeof recommendation.reason === "string" ? recommendation.reason : "",
      uncertainties: Array.isArray(recommendation.uncertainties) ? recommendation.uncertainties : [] });
    if (isParis) {
      const selection = data.family_selection || {};
      if (typeof selection.status === "string") familySelectionStatuses.push(selection.status);
      if (selection.status === "failed") familySelectionFailed = true;
      for (const familyIdValue of selection.selected_family_ids || []) selectedFamilies.add(familyIdValue);
      for (const row of data.family_tree_results || []) {
        const previous = familyTreeResults.get(row.family_id);
        if (!previous || (previous.status === "failed" && row.status === "success")) {
          familyTreeResults.set(row.family_id, { ...row });
        }
      }
      for (const [key, value] of Object.entries(data.omissions || {})) {
        if (typeof value === "boolean") omissions[key] = omissions[key] === true || value;
        else if (typeof value === "number") omissions[key] = Math.max(omissions[key] || 0, value);
      }
    }
  }

  const candidates = [...candidatesById.values()];
  const hasSearchFailures = searchResults.some((row) => row?.status === "failed");
  const allBatchesSucceeded = failedBatches === 0;
  const firstRecommendation = recommendations[0];
  const hasParisFailures = isParis && (familySelectionFailed
    || [...familyTreeResults.values()].some((row) => row.status === "failed")
    || omissions.family_selection_failed === true || omissions.tree_failures > 0);
  const recommendationsMatch = recommendations.length === results.length
    && recommendations.every((row) => row.id === firstRecommendation?.id
      && (!isParis || row.familyId === firstRecommendation?.familyId));
  const recommendationsAgree = allBatchesSucceeded && !hasSearchFailures && !hasParisFailures
    && recommendationsMatch && Boolean(firstRecommendation?.id);
  const recommendedCandidate = recommendationsAgree && candidates.some((candidate) => isParis
    ? candidate.category_id === firstRecommendation.id && candidate.family_id === firstRecommendation.familyId
    : candidate.category_id === firstRecommendation.id);
  const recommendationId = recommendedCandidate ? firstRecommendation.id : null;
  const reason = recommendationId
    ? [...new Set(recommendations.map((row) => row.reason).filter(Boolean))].join("；").slice(0, 1000)
    : failedBatches || hasSearchFailures
      ? "部分关键词批次查询失败；以下仅为部分官方结果，请手动核对候选后选择。"
      : results.length > 1 && recommendationsMatch && !firstRecommendation?.id
        ? "所有批次均未取得可靠推荐；已汇总官方候选，请按完整路径人工核对。"
        : results.length > 1 && !recommendationsMatch
        ? "分批分析得到的推荐不一致；已汇总官方候选，请按完整路径人工核对。"
        : (firstRecommendation?.reason || "没有取得一致的类目推荐，请人工核对候选。");
  const stopError = results.find((item) => item?.stop === true);
  const batchErrorMessages = [...new Set(results.map((item) => item?.errorMessage)
    .filter((message) => typeof message === "string" && message))];
  const aggregate = {
    source_revision_id: sourceRevisionId,
    candidates,
    search_results: searchResults,
    recommendation: isParis
      ? { recommended_family_id: recommendationId ? firstRecommendation.familyId : null,
        recommended_family_name: recommendationId
          ? candidates.find((candidate) => candidate.category_id === recommendationId
            && candidate.family_id === firstRecommendation.familyId)?.family_name || null : null,
        recommended_category_id: recommendationId, reason,
        uncertainties: recommendationId ? [...new Set(recommendations.flatMap((row) => row.uncertainties || []))].slice(0, 8)
          : [reason] }
      : { recommended_category_id: recommendationId, reason,
        uncertainties: recommendationId ? [...new Set(recommendations.flatMap((row) => row.uncertainties || []))].slice(0, 8)
          : [reason] },
    batch_count: results.length,
    failed_batch_count: failedBatches,
    stopped_early: Boolean(stopError),
    request_error_message: stopError?.errorMessage || "",
    not_run_count: searchResults.filter((row) => row?.status === "not_run").length,
    not_run_terms: searchResults.filter((row) => row?.status === "not_run").map((row) => row.search_term),
    batch_error_messages: batchErrorMessages,
    partial_results: failedBatches > 0 || hasSearchFailures || Boolean(hasParisFailures) || Boolean(stopError),
  };
  if (results.length === 1 && results[0]?.status === "success") {
    const mergedRecommendation = aggregate.recommendation;
    Object.assign(aggregate, results[0].data);
    aggregate.candidates = candidates;
    aggregate.search_results = searchResults;
    aggregate.recommendation = mergedRecommendation;
    aggregate.batch_count = 1;
    aggregate.failed_batch_count = 0;
    aggregate.stopped_early = false;
    aggregate.request_error_message = "";
    aggregate.not_run_count = 0;
    aggregate.not_run_terms = [];
    aggregate.batch_error_messages = [];
    aggregate.partial_results = Boolean(hasSearchFailures || hasParisFailures);
  }
  if (isParis) {
    aggregate.family_selection = {
      status: familySelectionFailed ? "failed"
        : familySelectionStatuses.includes("success") ? "success"
          : familySelectionStatuses.length && familySelectionStatuses.every((status) => status === "no_match") ? "no_match"
            : familySelectionStatuses.includes("skipped") ? "skipped" : "success",
      selected_family_ids: [...selectedFamilies], selected_count: selectedFamilies.size,
    };
    aggregate.family_tree_results = [...familyTreeResults.values()];
    aggregate.omissions = omissions;
  }
  return aggregate;
}

export function categoryRecommendationBody({ channel_account_key, product_key, source_revision_id, search_terms } = {}) {
  if (!isOpaqueToken(channel_account_key)) throw new Error("invalid channel_account_key");
  if (!isOpaqueToken(product_key)) throw new Error("invalid product_key");
  if (!isOpaqueToken(source_revision_id)) throw new Error("invalid source_revision_id");
  return { channel_account_key, product_key, source_revision_id, search_terms: normalizeCategorySearchTerms(search_terms) };
}

/** 售价写请求体：只携带用户显式输入（CLP 正整数；无内部推导）。 */
export function priceSetBody({ channel_account_key, internal_sku, amount, note, product_key = "", packaging_id = "" } = {}) {
  if (!isOpaqueToken(channel_account_key)) {
    throw new Error("invalid channel_account_key");
  }
  if (!isOpaqueToken(internal_sku)) {
    throw new Error("invalid internal_sku");
  }
  if (packaging_id && (!isOpaqueToken(packaging_id) || !isOpaqueToken(product_key))) {
    throw new Error("包装售价必须绑定商品与销售包装");
  }
  const parsed = parsePositiveInt(amount);
  if (!parsed.ok) throw new Error(parsed.message);
  const body = {
    channel_account_key,
    internal_sku,
    amount: parsed.value,
  };
  if (packaging_id) { body.product_key = product_key; body.packaging_id = packaging_id; }
  if (typeof note === "string" && note.trim().length > 0) {
    body.note = note.trim().slice(0, 500);
  }
  return body;
}

/** 计划草稿写请求体：只携带用户决定字段（VLM 不参与数值/决定）。
 *
 * S7-01x：content.variation_attributes（每 SKU 变体属性值）与 members 一起归一化：
 * 只保留已选成员 SKU；值 trim 后必须非空、无控制字符、≤2000 字符；同一计划全部成员
 * 使用完全相同的维度集合且每个成员每维度必填（不完整 → 明确中文错误，不静默代填）。
 * 禁止猜测：本函数不做任何自动选择维度或从 variant_key/规格名推导值。
 */
export function planDraftBody({
  channel_account_key, product_key, source_revision_id,
  listing_mode, members, content, hero_version_refs, publishing_model = null,
  packaging_id = null, packaging_version = null,
}) {
  if (!isOpaqueToken(channel_account_key)) throw new Error("invalid account");
  if (!isOpaqueToken(product_key)) throw new Error("invalid product");
  if (!isOpaqueToken(source_revision_id)) throw new Error("invalid source_revision_id");
  if (!LISTING_MODE_ZH[listing_mode]) throw new Error("invalid listing_mode");
  const fixedBundle = Array.isArray(members) && members.some((m) => m?.packaging_kind === "fixed_bundle");
  if (fixedBundle && members.length !== 1) throw new Error("一个计划只能发布一个固定组合");
  if (fixedBundle && listing_mode !== "one_listing_per_sku") throw new Error("固定组合只能作为一个独立销售成员发布");
  const memberRows = Array.isArray(members)
    ? members.map((m) => {
        const price = parsePositiveInt(m.price_clp);
        const qty = parsePositiveInt(m.publish_quantity);
        const units = parsePositiveInt(m.units_per_sale);
        if (!price.ok || !qty.ok || !units.ok) {
          throw new Error("成员数值必须为正整数");
        }
        const row = {
          price_clp: price.value,
          publish_quantity: qty.value,
          units_per_sale: units.value,
        };
        if (m.packaging_kind === "fixed_bundle") {
          const expectedSaleIdentity = fixedBundleSaleIdentity({ packaging_id, version: packaging_version });
          if ((m.sale_identity !== undefined && m.sale_identity !== expectedSaleIdentity)
              || typeof m.packaging_name !== "string"
              || !m.packaging_name.trim() || !Array.isArray(m.components) || m.components.length === 0) {
            throw new Error("固定组合配置不完整，请刷新包装后重新选择");
          }
          const components = m.components.map((component) => {
            const componentQty = parsePositiveInt(component?.quantity);
            if (!isOpaqueToken(component?.internal_sku) || !componentQty.ok) {
              throw new Error("固定组合组成与配置不一致，请刷新包装后重试");
            }
            return { internal_sku: component.internal_sku, quantity: componentQty.value };
          });
          row.internal_sku = null;
          row.variant_key = null;
          row.packaging_kind = "fixed_bundle";
          row.sale_identity = expectedSaleIdentity;
          row.components = components;
          row.packaging_name = m.packaging_name.trim();
        } else {
          if (!isOpaqueToken(m.internal_sku) || !isOpaqueToken(m.variant_key)) {
            throw new Error("成员 SKU 无效");
          }
          row.internal_sku = m.internal_sku;
          row.variant_key = m.variant_key;
        }
        if (m.seller_sku && isOpaqueToken(m.seller_sku)) row.seller_sku = m.seller_sku;
        return row;
      })
    : [];
  if (memberRows.length === 0) throw new Error("至少选择一个发布成员");
  if (!content || !isOpaqueToken(content.category_id)) {
    throw new Error("类目必须从官方候选中确认");
  }
  const title = typeof content.title === "string" ? content.title.trim() : "";
  if (!title || title.length > 500) throw new Error("标题不能为空（最多 500 字符）");
  const description = typeof content.description === "string"
    ? content.description.trim().slice(0, 20000)
    : "";
  const parisClassification = content.paris_classification;
  if (parisClassification !== undefined && parisClassification !== null) {
    if (!parisClassification || typeof parisClassification !== "object"
        || !isOpaqueToken(parisClassification.family_id)
        || parisClassification.family_id !== content.category_id
        || !isOpaqueToken(parisClassification.category_id)) {
      throw new Error("Paris 商品家族与具体类目不匹配");
    }
  }
  const parisPricing = content.paris_pricing;
  if (parisPricing !== undefined && parisPricing !== null
      && (!parisPricing || typeof parisPricing !== "object"
        || !isOpaqueToken(parisPricing.store_price_id) || !isOpaqueToken(parisPricing.price_type_id))) {
    throw new Error("Paris 店铺价目与价格类型必须同时选择");
  }
  const additionalStorePriceIds = parisPricing && Array.isArray(parisPricing.additional_store_price_ids)
    ? parisPricing.additional_store_price_ids : [];
  if (additionalStorePriceIds.some((id) => !isOpaqueToken(id) || id === parisPricing?.store_price_id)
      || new Set(additionalStorePriceIds).size !== additionalStorePriceIds.length) {
    throw new Error("Paris 附加站点选择无效");
  }
  const memberSaleKeys = new Set(memberRows.map((member) => member.sale_identity || member.internal_sku).filter(isOpaqueToken));
  const normalizedPriceOverrides = {};
  const sourcePriceOverrides = parisPricing?.price_overrides;
  if (sourcePriceOverrides !== undefined && (!sourcePriceOverrides || typeof sourcePriceOverrides !== "object" || Array.isArray(sourcePriceOverrides))) {
    throw new Error("Paris 站点售价格式无效");
  }
  for (const [storeId, prices] of Object.entries(sourcePriceOverrides || {})) {
    if (!additionalStorePriceIds.includes(storeId) || !prices || typeof prices !== "object" || Array.isArray(prices)) {
      throw new Error("Paris 站点售价必须对应已选附加站点");
    }
    const clean = {};
    for (const [saleKey, value] of Object.entries(prices)) {
      if (!memberSaleKeys.has(saleKey)) throw new Error("Paris 站点售价包含未选销售成员");
      const parsed = parsePositiveInt(value);
      if (!parsed.ok) throw new Error(`Paris 附加站点售价：${parsed.message}`);
      clean[saleKey] = parsed.value;
    }
    if (Object.keys(clean).length) normalizedPriceOverrides[storeId] = clean;
  }
  const parisDescriptionAttributeId = content.paris_description_attribute_id;
  if (parisDescriptionAttributeId !== undefined && parisDescriptionAttributeId !== null
      && !isOpaqueToken(parisDescriptionAttributeId)) {
    throw new Error("Paris 描述字段无效");
  }
  const attributes = {};
  if (content.attributes && typeof content.attributes === "object") {
    for (const [key, value] of Object.entries(content.attributes)) {
      if (typeof value === "string" && value.length > 0) {
        attributes[key] = value.slice(0, 2000);
      }
    }
  }
  const heroRefs = (Array.isArray(hero_version_refs) ? hero_version_refs : [])
    .filter((ref) => isOpaqueToken(ref));
  // ---- 每 SKU 变体属性组合（S7-01x）----
  // 只有 one_listing_with_variations 模式携带变体组合；one_listing_per_sku 模式不要求
  // 变体组合（保持商品级填写语义），草稿中残留的每 SKU 变体值不进入写请求体。
  const isParisContent = parisClassification !== undefined && parisClassification !== null;
  const variationAttributes = variationBodyOf(
    content.variation_attributes, listing_mode, memberRows, publishing_model, isParisContent,
  );
  const body = {
    channel_account_key,
    product_key,
    source_revision_id,
    listing_mode,
    members: memberRows,
    content: {
      category_id: content.category_id,
      ...(isParisContent ? { paris_classification: {
        family_id: parisClassification.family_id,
        category_id: parisClassification.category_id,
      } } : {}),
      ...(parisPricing ? { paris_pricing: {
        store_price_id: parisPricing.store_price_id,
        price_type_id: parisPricing.price_type_id,
        additional_store_price_ids: additionalStorePriceIds,
        ...(Object.keys(normalizedPriceOverrides).length ? { price_overrides: normalizedPriceOverrides } : {}),
      } } : {}),
      ...(parisDescriptionAttributeId ? { paris_description_attribute_id: parisDescriptionAttributeId } : {}),
      title,
      description,
      attributes,
      variation_attributes: variationAttributes,
      catalog_snapshot_hash: isOpaqueToken(content.catalog_snapshot_hash)
        ? content.catalog_snapshot_hash
        : undefined,
    },
    hero_version_refs: heroRefs,
  };
  if (packaging_id !== null && packaging_id !== undefined && packaging_id !== "") {
    if (!isOpaqueToken(packaging_id) || !Number.isInteger(packaging_version) || packaging_version < 1) {
      throw new Error("销售包装版本无效，请刷新包装后重试");
    }
    if (memberRows.some((member) => member.units_per_sale < 2)
        || memberRows.some((member) => member.units_per_sale !== memberRows[0].units_per_sale)) {
      throw new Error("包装计划中的销售行必须使用配置的每套件数");
    }
    if (fixedBundle && (memberRows[0].packaging_kind !== "fixed_bundle"
        || memberRows[0].units_per_sale !== memberRows[0].components.reduce((sum, item) => sum + item.quantity, 0))) {
      throw new Error("固定组合件数与组成不一致，请刷新包装后重试");
    }
    body.packaging_id = packaging_id;
    body.packaging_version = packaging_version;
  } else if (fixedBundle) {
    throw new Error("固定组合必须绑定一个有效的销售包装版本");
  }
  if (fixedBundle) body.listing_mode = "one_listing_per_sku";
  return body;
}

/** 变体属性组合 → 规范写请求值（纯函数；planDraftBody 内部与复查共用）。
 *
 * 输入为 ``internal_sku → attribute_id → 字符串``（可含空串/未知 SKU/残留脏值）；输出
 * 为规范映射：只保留已选成员 SKU、非空 trim 值、无控制字符、值长度 ≤2000。若某成员
 * 传统变体组合须所有成员具有相同维度；User Product 允许 SKU 属性部分填写。两者都
 * 不自动补值；unknown SKU 抛错。
 */
export function variationBodyOf(rawVariation, listingMode, memberRows, publishingModel = null, preservePerSku = false) {
  const fixedBundle = Array.isArray(memberRows) && memberRows.some((m) => m?.packaging_kind === "fixed_bundle");
  const skus = (Array.isArray(memberRows) ? memberRows : []).map((m) =>
    m?.packaging_kind === "fixed_bundle" ? m.sale_identity : m.internal_sku);
  if (listingMode !== "one_listing_with_variations" && publishingModel !== "user_product"
      && !fixedBundle && !preservePerSku) return {};
  if (rawVariation == null) return {};
  if (typeof rawVariation !== "object" || Array.isArray(rawVariation)) {
    throw new Error("变体属性格式不正确");
  }
  const cleaned = {};
  for (const [sku, row] of Object.entries(rawVariation)) {
    if (skus.indexOf(sku) === -1) {
      throw new Error(`变体属性包含未选成员 SKU：${sku}`);
    }
    if (!row || typeof row !== "object" || Array.isArray(row)) {
      throw new Error(`SKU ${sku} 的变体属性格式不正确`);
    }
    const inner = {};
    for (const [attr, value] of Object.entries(row)) {
      if (typeof value !== "string") {
        throw new Error(`SKU ${sku} 的变体属性 ${attr} 值必须为文本`);
      }
      if (/[\x00-\x1f\x7f]/.test(value)) {
        throw new Error(`SKU ${sku} 的变体属性 ${attr} 值不能包含控制字符`);
      }
      const trimmed = value.trim();
      if (!trimmed) {
        if (publishingModel === "user_product" && !fixedBundle) continue;
        throw new Error(`SKU ${sku} 的变体属性 ${attr} 不能为空`);
      }
      if (trimmed.length > 2000) {
        throw new Error(`SKU ${sku} 的变体属性 ${attr} 值过长（最多 2000 字符）`);
      }
      inner[attr] = trimmed;
    }
    if (Object.keys(inner).length > 0) cleaned[sku] = inner;
  }
  if (Object.keys(cleaned).length === 0) return {};
  // User Product attributes are independent per SKU. Optional values may be
  // absent on some rows, so only legacy variation listings use uniformity checks.
  if (publishingModel === "user_product" && !fixedBundle) return cleaned;
  // 均匀性：同一计划所有成员 SKU 使用完全相同的已选维度集合且每个 SKU 每维度必填。
  const firstRow = cleaned[skus.find((s) => cleaned[s])];
  const dims = Object.keys(firstRow);
  for (const sku of skus) {
    const row = cleaned[sku] || {};
    for (const attr of dims) {
      if (!row[attr]) {
        throw new Error(`变体属性 ${attr} 在 SKU ${sku} 尚未填写`);
      }
    }
    for (const attr of Object.keys(row)) {
      if (dims.indexOf(attr) === -1) {
        throw new Error(`SKU ${sku} 存在其它 SKU 未选择的变体维度 ${attr}`);
      }
    }
  }
  return cleaned;
}

/** 传统模式按 allow_variations；User Products 按 CHILD_PK / CHILD_DEPENDENT / ITEM 层级。 */
export function variationCapableAttrs(schema, userProduct = false) {
  if (!Array.isArray(schema)) return [];
  return schema.filter((a) => a && a.read_only !== true && (userProduct
    ? ["CHILD_PK", "CHILD_DEPENDENT", "ITEM"].includes(a.hierarchy) || (!a.hierarchy && a.allow_variations === true)
    : a.allow_variations === true));
}

/** 属性取值方式（S7-01x 纪律）：官方值域存在 → 只能选择官方西语值（official）；
 * 无值域 → 接受用户西语文本（free）。商品级与变体属性共用同一规则。 */
export function variationValueKind(attr) {
  return attr && Array.isArray(attr.domain) && attr.domain.length > 0
    ? "official" : "free";
}

/** 新建计划首次绘制时，把默认全选写入状态；已初始化/草稿选择保持原样。 */
export function initializeDefaultMemberSelection({
  selected = [], options = [], initialized = false, defaultPriceFor = () => "", units = 1,
} = {}) {
  const current = Array.isArray(selected) ? selected : [];
  const candidates = Array.isArray(options) ? options : [];
  if (initialized || current.length > 0 || candidates.length === 0) {
    return { selected: current, initialized: Boolean(initialized || current.length > 0), defaulted: false };
  }
  return {
    selected: candidates.map((option) => ({
      internal_sku: option.internal_sku,
      variant_key: option.variant_key,
      variant_id: option.variant_id,
      price: defaultPriceFor(option.internal_sku),
      qty: "1",
      units: String(units || 1),
    })),
    initialized: true,
    defaulted: true,
  };
}

/** Schema 中的取值规则：官方值域不等于强制下拉。
 * 新版渠道 Schema 可通过 allow_custom/customizable 声明允许自定义值；COLOR
 * 保持向后兼容。未声明时默认官方枚举，避免把受限字段误放开。
 */
export function captureSizeGridHandoffValues(state, root = document) {
  const title = root.getElementById("plan-title-input");
  const description = root.getElementById("plan-description-input");
  if (title) state.title = title.value;
  if (description) state.description = description.value;
  state.attributes ||= {};
  for (const input of root.querySelectorAll("[data-attr]")) {
    const id = input.dataset?.attr || input.getAttribute("data-attr");
    if (!id) continue;
    const value = input.value ?? "";
    const changed = (state.attributes[id] ?? "") !== value;
    state.attributes[id] = value;
    if (changed) {
      state.attributeSources ||= {};
      state.attributeSources[id] = "manual";
      state.autoAttributes?.delete?.(id);
    }
  }
  state.variationAttributes ||= {};
  for (const input of root.querySelectorAll("[data-var-sku][data-var-attr]")) {
    const sku = input.dataset?.varSku || input.getAttribute("data-var-sku");
    const attr = input.dataset?.varAttr || input.getAttribute("data-var-attr");
    if (!sku || !attr) continue;
    const value = input.value ?? "";
    const changed = (state.variationAttributes[sku]?.[attr] ?? "") !== value;
    state.variationAttributes[sku] ||= {};
    if (value) state.variationAttributes[sku][attr] = value;
    else delete state.variationAttributes[sku][attr];
    if (changed && !input.readOnly) {
      state.variationAttributeSources ||= {};
      state.variationAttributeSources[sku] ||= {};
      state.variationAttributeSources[sku][attr] = "manual";
    }
  }
  return state;
}

export function restoreSizeGridHandoffText(state, root = document) {
  const title = root.getElementById("plan-title-input");
  const description = root.getElementById("plan-description-input");
  if (title) title.value = state.title ?? "";
  if (description) description.value = state.description ?? "";
}

function readableSizeGridMeasure(value) {
  if (Array.isArray(value)) return value.map(readableSizeGridMeasure).filter(Boolean).join(", ");
  if (value && typeof value === "object") {
    const struct = value.struct && typeof value.struct === "object" ? value.struct : value;
    const number = struct.number ?? struct.value;
    const unit = struct.unit || value.unit;
    if (number != null) return `${number}${unit ? ` ${unit}` : ""}`;
    return String(value.name || value.id || JSON.stringify(value));
  }
  return value == null ? "" : String(value);
}

export function sizeGridRowLabel(row) {
  const labels = {
    CHEST_CIRCUMFERENCE_FROM: "胸围从", CHEST_CIRCUMFERENCE_TO: "胸围至",
    CHEST_WIDTH_FROM: "胸宽从", CHEST_WIDTH_TO: "胸宽至", CHEST_WIDTH: "胸宽",
    WAIST_CIRCUMFERENCE_FROM: "腰围从", WAIST_CIRCUMFERENCE_TO: "腰围至",
    HIP_CIRCUMFERENCE_FROM: "臀围从", HIP_CIRCUMFERENCE_TO: "臀围至",
    GARMENT_LENGTH_FROM: "衣长从", GARMENT_LENGTH_TO: "衣长至",
    FOOT_LENGTH: "脚长", FOOT_LENGTH_TO: "脚长至",
    chest_from_cm: "胸围从(cm)", chest_to_cm: "胸围至(cm)",
  };
  const measures = Object.entries(row.measurements || {}).map(([name, value]) => `${labels[name] || name} ${readableSizeGridMeasure(value)}`);
  return [row.size, ...measures].join(" · ");
}

// A locally disabled legacy grid remains selectable only when it is already
// the confirmed value on this plan; it cannot become a new target.
export function sizeGridCanSelect(grid, currentGridId = "") {
  return grid?.management_enabled !== false || grid.grid_id === currentGridId;
}

const ONE_SIZE_ALIASES = new Set([
  "one_size", "onesize", "one size", "unica", "única", "talla unica", "talla única",
]);

/** Stable size identity for matching; callers retain the original row/display value. */
export function canonicalSizeKey(value) {
  if (value == null) return "";
  const key = String(value).normalize("NFKC").trim().replace(/\s+/gu, " ").toLocaleLowerCase("es");
  return ONE_SIZE_ALIASES.has(key) ? "one_size" : key;
}

function sizeSourceColorKey(value) {
  return typeof value === "string"
    ? value.normalize("NFKC").trim().replace(/\s+/gu, " ").toLocaleLowerCase("es")
    : "";
}

/** Return selected SKU candidates that describe one style/color/canonical-size identity.
 * The returned option copies retain the original color/size for user-facing labels. */
export function selectedEquivalentSizeGroups(options = [], selected = [], variationAttributes = {}) {
  const bySku = new Map((Array.isArray(options) ? options : [])
    .filter(option => option && typeof option.internal_sku === "string")
    .map(option => [option.internal_sku, option]));
  const groups = new Map();
  for (const member of Array.isArray(selected) ? selected : []) {
    const option = bySku.get(member?.internal_sku);
    if (!option) continue;
    const dimensions = option.dimensions || {};
    const rawColor = dimensions.color || dimensions.COLOR;
    const rawSize = dimensions.size || dimensions.SIZE;
    const color = sizeSourceColorKey(rawColor);
    const mappedSize = variationAttributes?.[member?.internal_sku]?.SIZE;
    const size = canonicalSizeKey(mappedSize || rawSize);
    if (!color || !size) continue;
    const key = JSON.stringify([option.style_key || "", color, size]);
    const group = groups.get(key) || [];
    group.push({ ...option, color: typeof rawColor === "string" ? rawColor.trim() : "", size: rawSize || mappedSize });
    groups.set(key, group);
  }
  return [...groups.values()].filter(group => group.length > 1);
}

/** Keep one explicitly chosen candidate and preserve every unrelated selection. */
export function chooseEquivalentSku(selected = [], group = [], chosenSku = "") {
  const candidates = new Set((Array.isArray(group) ? group : [])
    .map(item => typeof item === "string" ? item : item?.internal_sku)
    .filter(Boolean));
  if (!chosenSku || !candidates.has(chosenSku)) return Array.isArray(selected) ? selected.slice() : [];
  return (Array.isArray(selected) ? selected : [])
    .filter(item => !candidates.has(item?.internal_sku) || item.internal_sku === chosenSku);
}

/** On explicit user action, associate every selected SKU lacking a row with a
 * one-row chart. Existing row IDs are intentionally untouched. */
export function linkUnassignedToSingleSizeGridRow({grid = null, selected = [], variationAttributes = {}, variationAttributeSources = {}} = {}) {
  const rows = Array.isArray(grid?.rows) ? grid.rows : [];
  if (rows.length !== 1 || !rows[0]?.row_id || typeof rows[0].size !== "string" || !rows[0].size.trim()) return {linked: 0};
  const row = rows[0];
  let linked = 0;
  for (const member of Array.isArray(selected) ? selected : []) {
    const sku = member?.internal_sku;
    if (!sku) continue;
    const attrs = variationAttributes[sku] || (variationAttributes[sku] = {});
    if (typeof attrs.SIZE_GRID_ROW_ID === "string" && attrs.SIZE_GRID_ROW_ID.trim()) continue;
    attrs.SIZE = row.size;
    attrs.SIZE_GRID_ROW_ID = row.row_id;
    const sources = variationAttributeSources[sku] || (variationAttributeSources[sku] = {});
    sources.SIZE = sources.SIZE_GRID_ROW_ID = "manual";
    linked++;
  }
  return {linked};
}

/** Return rows matching one value. Main ``size`` always wins over the current
 * Grid's official ``filtrable_size`` fallback; values from another Grid are
 * never inferred or compared here. */
function sizeGridValueCandidates(rows, value) {
  const key = canonicalSizeKey(value);
  if (!key) return [];
  const main = rows.filter(row => canonicalSizeKey(row?.size) === key);
  if (main.length) return main;
  return rows.filter(row => canonicalSizeKey(row?.filtrable_size) === key);
}

function sizeGridRowSizeMatches(row, value) {
  const key = canonicalSizeKey(value);
  return !key || key === canonicalSizeKey(row?.size);
}

function sizeGridMatchReason(code, detail = {}) {
  return {code, ...detail};
}

/**
 * Fill only blank selected SKU rows when the internal and channel size values
 * identify one consistent row in the current Grid. Existing row IDs are
 * validated and preserved, including a manually entered valid SIZE value.
 */
export function matchSizeGridRows({grid = null, selected = [], options = [], variationAttributes = {}, variationAttributeSources = {}} = {}) {
  const rows = Array.isArray(grid?.rows) ? grid.rows : [];
  const bySku = new Map((Array.isArray(options) ? options : []).map(option => [option.internal_sku, option]));
  const members = (Array.isArray(selected) ? selected : []).filter(member => typeof member?.internal_sku === "string" && member.internal_sku.trim());
  let matched = 0, ambiguous = 0, assigned = 0, conflicts = 0, invalidExisting = 0;
  const reasons = {};
  for (const member of members) {
    const sku = member.internal_sku;
    const attrs = variationAttributes[sku] || {};
    const existingRowId = typeof attrs.SIZE_GRID_ROW_ID === "string" ? attrs.SIZE_GRID_ROW_ID.trim() : "";
    if (existingRowId) {
      const selectedRow = rows.find(row => row?.row_id === existingRowId);
      if (!selectedRow) {
        invalidExisting++;
        reasons[sku] = sizeGridMatchReason("invalid_existing", {message: "已填写的尺码表行不在当前尺码表中", rowId: existingRowId});
        continue;
      }
      if (!sizeGridRowSizeMatches(selectedRow, attrs.SIZE)) {
        invalidExisting++;
        reasons[sku] = sizeGridMatchReason("invalid_existing", {message: `已选行与尺码 ${attrs.SIZE} 不一致`, rowId: existingRowId});
        continue;
      }
      // A valid manually selected SIZE is user data. Only recover SIZE when it
      // is absent (e.g. a restored plan that stored the row ID alone).
      if (!canonicalSizeKey(attrs.SIZE) && selectedRow.size) {
        attrs.SIZE = selectedRow.size;
        variationAttributes[sku] = attrs;
        const sources = variationAttributeSources[sku] || (variationAttributeSources[sku] = {});
        sources.SIZE = "manual";
      }
      assigned++;
      reasons[sku] = sizeGridMatchReason("existing_valid", {message: "已关联现有尺码表行", rowId: existingRowId, size: attrs.SIZE || selectedRow.size});
      continue;
    }

    const option = bySku.get(sku);
    const internalSize = option?.dimensions?.size || option?.dimensions?.SIZE || "";
    const channelSize = typeof attrs.SIZE === "string" ? attrs.SIZE : "";
    const internalCandidates = sizeGridValueCandidates(rows, internalSize);
    const channelCandidates = sizeGridValueCandidates(rows, channelSize);
    const channelIds = new Set(channelCandidates.map(row => row?.row_id).filter(Boolean));
    let candidates = [];
    if (canonicalSizeKey(internalSize) && canonicalSizeKey(channelSize)
        && (!internalCandidates.length || !channelCandidates.length)) {
      reasons[sku] = sizeGridMatchReason("unmatched", {message: "内部尺码或渠道尺码不在当前尺码表中", internalSize, channelSize});
      continue;
    }
    if (internalCandidates.length && channelCandidates.length) {
      candidates = internalCandidates.filter(row => channelIds.has(row?.row_id));
      if (!candidates.length) {
        conflicts++;
        reasons[sku] = sizeGridMatchReason("conflict", {message: "内部尺码与渠道尺码分别指向不同尺码表行", internalSize, channelSize});
        continue;
      }
    } else if (internalCandidates.length) {
      // An unknown channel value must not mask a valid internal size.
      candidates = internalCandidates;
    } else if (channelCandidates.length) {
      candidates = channelCandidates;
    }
    if (candidates.length !== 1) {
      if (candidates.length > 1) {
        ambiguous++;
        reasons[sku] = sizeGridMatchReason("ambiguous", {message: "存在多个候选尺码表行", candidates: candidates.map(row => row.row_id)});
      } else if (!canonicalSizeKey(internalSize) && !canonicalSizeKey(channelSize)) {
        reasons[sku] = sizeGridMatchReason("missing_size", {message: "商品尺码和渠道尺码均未填写"});
      } else {
        reasons[sku] = sizeGridMatchReason("unmatched", {message: "未找到当前尺码表对应行", internalSize, channelSize});
      }
      continue;
    }
    const row = candidates[0];
    attrs.SIZE = row.size;
    attrs.SIZE_GRID_ROW_ID = row.row_id;
    variationAttributes[sku] = attrs;
    const sources = variationAttributeSources[sku] || (variationAttributeSources[sku] = {});
    sources.SIZE = sources.SIZE_GRID_ROW_ID = "manual";
    matched++;
    assigned++;
    reasons[sku] = sizeGridMatchReason("matched", {message: "已自动关联尺码表行", rowId: row.row_id, size: attrs.SIZE});
  }
  const total = members.length;
  return {
    matched, ambiguous, assigned, total, unmatched: Math.max(0, total - assigned), conflicts, invalidExisting,
    reasons,
  };
}

/** Human-readable status for the current SKU-to-Grid association pass. */
export function sizeGridMatchStatusText(result = {}) {
  const total = Number.isFinite(result.total) ? result.total : 0;
  const assigned = Number.isFinite(result.assigned) ? result.assigned : 0;
  const unmatched = Number.isFinite(result.unmatched) ? result.unmatched : Math.max(0, total - assigned);
  let text = `已关联${assigned}/${total}个SKU`;
  if (!unmatched) return `${text}。`;
  const details = Object.entries(result.reasons || {})
    .filter(([, reason]) => reason?.code && !["matched", "existing_valid"].includes(reason.code))
    .map(([sku, reason]) => `${sku}：${reason.message || "需要手动选择"}`);
  text += `，剩余${unmatched}个需要选择`;
  if (!details.length) return `${text}。`;
  const shown = details.slice(0, 3);
  if (details.length > shown.length) shown.push(`另有${details.length - shown.length}个待处理`);
  return `${text}（${shown.join("；")}）`;
}

export function attributeAllowsCustom(attr) {
  if (!attr || typeof attr !== "object") return false;
  if (typeof attr.allow_custom_value === "boolean") return attr.allow_custom_value;
  return attr.allow_custom === true || attr.customizable === true
    || attributeSemantic(attr.attribute_id) === "color";
}

/** Identify Paris' official Color field from schema metadata, never from its opaque ID. */
export function isParisOfficialColorAttribute(attr) {
  const name = String(attr?.name || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "")
    .toLocaleLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  return ["color", "colour", "color principal", "main color", "main colour"].includes(name);
}

export function lockedVariantAttributeIds({ schema = [], dims = [], selected = [], values = {}, sources = {}, paris = false } = {}) {
  const byId = new Map((Array.isArray(schema) ? schema : []).map((attr) => [attr.attribute_id, attr]));
  const locked = {};
  for (const item of Array.isArray(selected) ? selected : []) {
    if (!item?.variant_key) continue;
    const row = values[item.internal_sku] || {};
    const sourceRow = sources[item.internal_sku] || {};
    const attrs = [];
    for (const id of Array.isArray(dims) ? dims : []) {
      const attr = byId.get(id);
      const refinableColor = (paris && isParisOfficialColorAttribute(attr) && sourceRow[id] === "product")
        || (!paris && id === "COLOR" && sourceRow[id] === "product" && attr && attributeAllowsCustom(attr));
      if (sourceRow[id] === "manual"
          || (!refinableColor && sourceRow[id] !== "ai" && typeof row[id] === "string" && row[id].trim())) attrs.push(id);
    }
    if (attrs.length) locked[item.variant_key] = attrs;
  }
  return locked;
}

/** number_unit 是组合数值与单位的输入，不应被枚举下拉锁住。 */
export function attributeUsesEditableText(attr) {
  return attributeAllowsCustom(attr)
    || (attr?.allow_custom_value !== false && attr?.value_type === "number_unit");
}

export function attributeTextMaxLength(attr) {
  const maximum = attr?.value_max_length;
  return Number.isInteger(maximum) && maximum > 0 ? Math.min(maximum, 2000) : 2000;
}

/** 将官方 Schema 的必填语义统一为必填、条件必填、可选。 */
export function attributeRequirement(attr) {
  if (!attr || typeof attr !== "object") return "optional";
  if (attr.required === true || attr.required === "required") return "required";
  if (attr.conditional_required === true || attr.business_conditional === true
      || attr.required === "conditional" || attr.requirement === "conditional"
      || attr.required_when) return "conditional";
  return "optional";
}

/** Legacy variation combinations require every selected field; User Product follows official required metadata. */
export function variationAttributeValueRequired(attr, { userProduct = false } = {}) {
  return !userProduct || attributeRequirement(attr) === "required";
}

/* ---------------------------------------------------------------------------
 * 渠道内容确定性预填（S7 内容预填）：商品事实 → 渠道属性
 *
 * 纪律：只用确定性的商品事实与官方 Schema/值域映射；不调用 VLM、不猜测、不派生
 * 渠道专属值。未知/无依据一律留空（“待补充”），绝不伪造。
 * ------------------------------------------------------------------------- */

/** 渠道属性官方 ID → 中文语义标签（只按 ID 词义匹配；未知 ID 不伪造翻译）。 */
export const ATTRIBUTE_SEMANTIC_ZH = Object.freeze({
  brand: "品牌",
  model: "型号",
  material: "材质",
  measurements: "尺寸",
  color: "颜色",
  size: "尺码",
});

/** 商品事实 canonical key + 兼容别名（小写）；只做强语义匹配。
 *
 * - brand/marca、model/modelo、medidas/dimensiones；
 * - ``material`` **只**接受显式成分字段 ``material``；``material_visual``（从图片
 *   推断的视觉材质/纹理）**不**映射为成分 MATERIAL；
 * - color/size 优先取变体规格（在预填时注入）。
 */
export const PRODUCT_FACT_ALIASES = Object.freeze({
  brand: Object.freeze(["brand", "marca"]),
  model: Object.freeze(["model", "modelo"]),
  material: Object.freeze(["material"]),
  measurements: Object.freeze(["medidas", "dimensiones", "measurements"]),
  color: Object.freeze(["color"]),
  size: Object.freeze(["size", "talla"]),
});

/** 属性填充来源 → 固定中文提示（来源只说明“值从哪来”，不代表渠道已接受）。 */
export const ATTRIBUTE_SOURCE_ZH = Object.freeze({
  product: "商品库",
  product_style: "商品库颜色与款式（可修改）",
  default_brand: "默认品牌",
  product_code: "商品编码",
  sku_code: "SKU 编码",
  published_listing: "历史发布资料",
  packaging: "销售包装（自动确定）",
  paris_policy_default: "已确认默认规则 · 请审核",
  manual: "人工修改",
  missing: "待补充",
});

/** 缺省品牌：官方值域按重音/大小写不敏感匹配；无官方值域时按此西语文本填写。 */
export const DEFAULT_BRAND_TEXT = "Genérica";

/** 占位符事实（入库单款默认 style_key=default 等）不算商品事实，不参与映射。 */
const PLACEHOLDER_FACT_TOKENS = Object.freeze([
  "default", "generico", "generica", "sin-nombre", "sin nombre", "n/a",
  "na", "-", "—", "desconocido", "unknown", "faltante",
]);

/** 事实/值域比较用归一键：去重音、trim、小写、折叠空白（不改变展示值）。 */
export function normalizeFactToken(value) {
  return String(value == null ? "" : value)
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .trim()
    .toLowerCase()
    .replace(/\s+/g, " ");
}

/** Paris 文本事实映射到官方枚举 ID；重复同义标签按官方 domain 顺序稳定选择。 */
export function parisFactValue(attr, raw) {
  if (typeof raw !== "string" || !raw.trim()) return "";
  const rawLabel = raw.trim();
  const name = normalizeFactToken(attr?.name).replace(/[^a-z0-9]+/g, " ").trim();
  const sizeAxis = attr?.allow_variations === true && ["talla", "size"].includes(name);
  const normalizeLabel = (value) => {
    let token = normalizeFactToken(value).replace(/[^a-z0-9]+/g, " ").trim();
    if (sizeAxis) {
      token = token.replace(/\s*[-/]\s*/g, " ");
      if (["one size", "onesize", "talla unica", "unica"].includes(token)) return "unica";
    }
    return token;
  };
  const domain = Array.isArray(attr?.domain) ? attr.domain : [];
  const order = new Map(domain.map((id, index) => [id, index]));
  const labels = (Array.isArray(attr?.value_labels) ? attr.value_labels : [])
    .filter((entry) => typeof entry?.value_id === "string" && order.has(entry.value_id)
      && typeof entry.label === "string")
    .sort((left, right) => order.get(left.value_id) - order.get(right.value_id));
  const exact = labels.find((entry) => entry.label.trim() === rawLabel);
  if (exact) return exact.value_id;
  const equivalent = labels.find((entry) => normalizeLabel(entry.label) === normalizeLabel(rawLabel));
  if (equivalent) return equivalent.value_id;
  if (domain.includes(rawLabel)) return rawLabel;
  return domain.length === 0 ? rawLabel : "";
}

/** Paris 的默认品牌规则；明确人工/AI/已发布值及未映射真实品牌均保留。 */
export function parisBrandPrefillDecision(attr, productBrand, currentValue = "", currentSource = "") {
  const current = typeof currentValue === "string" ? currentValue.trim() : "";
  if (["manual", "published_listing", "ai"].includes(currentSource)
      || (current && currentSource !== "default_brand")) return { action: "keep" };
  const mappedProductBrand = parisFactValue(attr, productBrand);
  if (typeof productBrand === "string" && productBrand.trim() && !mappedProductBrand) {
    return currentSource === "default_brand" ? { action: "clear" } : { action: "keep" };
  }
  const value = mappedProductBrand || parisFactValue(attr, "Genérica")
    || parisFactValue(attr, "Genérico") || parisFactValue(attr, "Generic");
  if (!value) return currentSource === "default_brand" ? { action: "clear" } : { action: "keep" };
  return { action: "set", value,
    source: mappedProductBrand && productBrand ? "product" : "default_brand" };
}

/** 占位符/空事实判定（default、genérico、sin nombre 等不当作商品事实）。 */
export function isPlaceholderFact(value) {
  const token = normalizeFactToken(value);
  return !token || PLACEHOLDER_FACT_TOKENS.indexOf(token) !== -1;
}

/** 渠道属性官方 ID → 语义的**显式**别名集合（大小写不敏感、精确匹配）。
 *
 * 不用子串匹配，避免把 ``MODEL_YEAR``/``PACKAGE_SIZE``/``MATERIAL_VISUAL`` 之类
 * 的其它属性误归为 model/size/material。未知 ID 返回空串（不猜）。
 */
export const ATTRIBUTE_SEMANTIC_IDS = Object.freeze({
  brand: Object.freeze(["BRAND", "MARCA"]),
  model: Object.freeze(["MODEL", "MODELO"]),
  material: Object.freeze(["MATERIAL", "MAIN_MATERIAL"]),
  measurements: Object.freeze(["MEDIDAS", "MEASUREMENTS", "DIMENSIONS"]),
  color: Object.freeze(["COLOR", "COLOUR", "COLOR_PRINCIPAL"]),
  size: Object.freeze(["SIZE", "TALLA"]),
});

/** 渠道属性官方 ID → 语义（显式别名集合精确匹配；未知 ID 返回空串，不猜）。 */
export function attributeSemantic(attributeId) {
  const key = String(attributeId == null ? "" : attributeId).trim().toUpperCase();
  if (!key) return "";
  for (const semantic of Object.keys(ATTRIBUTE_SEMANTIC_IDS)) {
    if (ATTRIBUTE_SEMANTIC_IDS[semantic].indexOf(key) !== -1) return semantic;
  }
  return "";
}

/** 官方值域内按重音/大小写不敏感匹配；返回**官方原值**，不匹配返回空串。 */
export function matchDomainValue(domain, value) {
  if (!Array.isArray(domain)) return "";
  const target = normalizeFactToken(value);
  if (!target) return "";
  for (const item of domain) {
    if (normalizeFactToken(item) === target) return String(item);
  }
  return "";
}

/** 单个事实值 → 展示文本（支持 canonical FieldValue 文档/FormalText/标量）。
 *
 * 只接受确定性标量文本：``{"state":"value","value":…}``、``{"locale":…,
 * "value":…}``、字符串/有限数字；unset/inherit/not_applicable/数组/对象一律空。
 * 不猜测、不拼接。
 */
function factScalarText(raw) {
  if (raw == null) return "";
  if (typeof raw === "string") return raw.trim();
  if (typeof raw === "number" && Number.isFinite(raw)) return String(raw);
  if (Array.isArray(raw) || typeof raw !== "object") return "";
  if (raw.state !== undefined && raw.state !== "value") return "";
  if (raw.value !== undefined) return factScalarText(raw.value);
  return "";
}

/** 商品工作区（含未来商品事实投影）→ 小写 field_key → 文本事实。
 *
 * 兼容 ``workspace.product_facts`` / ``workspace.facts`` / ``workspace.fields``
 * 三种容器：对象映射或 ``[{field_key,value}]`` 列表；只保留非占位符的非空文本；
 * 缺失/未知一律不产出键（“保持未知为空”）。
 */
export function productFactsOf(workspace) {
  const out = {};
  if (!workspace || typeof workspace !== "object") return out;
  const containers = [workspace.product_facts, workspace.facts, workspace.fields];
  const add = (key, raw) => {
    const fieldKey = typeof key === "string" ? key.trim().toLowerCase() : "";
    if (!fieldKey) return;
    const value = factScalarText(raw);
    if (!value || isPlaceholderFact(value)) return;
    if (!out[fieldKey]) out[fieldKey] = value;
  };
  for (const container of containers) {
    if (!container) continue;
    if (Array.isArray(container)) {
      for (const entry of container) {
        if (!entry || typeof entry !== "object") continue;
        add(entry.field_key || entry.key || entry.id,
          entry.value !== undefined ? entry.value : entry);
      }
    } else if (typeof container === "object") {
      for (const [key, raw] of Object.entries(container)) add(key, raw);
    }
  }
  return out;
}

/** 商品事实 → 指定语义的文本值（按别名顺序取首个非占位符值；无 → 空串）。 */
export function productFactValue(facts, semantic) {
  const aliases = PRODUCT_FACT_ALIASES[semantic] || [];
  if (!facts || typeof facts !== "object") return "";
  for (const key of aliases) {
    const value = facts[key];
    if (typeof value === "string" && value.trim() && !isPlaceholderFact(value)) {
      return value.trim();
    }
  }
  return "";
}

/** 属性标签：中文语义优先；没有语义映射时显示官方名称与 ID。 */
export function attributeLabelText(attr) {
  const id = attr && attr.attribute_id ? String(attr.attribute_id) : "";
  if (!id) return "";
  const zh = ({ SIZE_GRID_ID: "尺码表 ID", SIZE_GRID_ROW_ID: "尺码表行 ID" })[id] || ATTRIBUTE_SEMANTIC_ZH[attributeSemantic(id)] || "";
  const requirement = attributeRequirement(attr);
  const required = requirement === "required" ? "必填"
    : requirement === "conditional" ? "条件必填" : "可选";
  const officialName = typeof attr?.name === "string" ? attr.name.trim() : "";
  const label = zh ? `${zh} ${id}` : officialName ? `${officialName} ${id}` : id;
  return `${label}（${required}）`;
}

/** 短标签：中文语义 + 官方 ID（用于表格表头 / aria-label）。 */
export function attributeShortLabel(attributeId, attribute = null) {
  const id = String(attribute?.attribute_id || attributeId || "");
  if (id === "PANTIES_NUMBER_BY_PACK") return "每包件数";
  if (!id) return "";
  const zh = ({ SIZE_GRID_ID: "尺码表 ID", SIZE_GRID_ROW_ID: "尺码表行 ID" })[id] || ATTRIBUTE_SEMANTIC_ZH[attributeSemantic(id)] || "";
  const officialName = typeof attribute?.name === "string" ? attribute.name.trim() : "";
  return zh ? `${zh} ${id}` : officialName ? `${officialName} ${id}` : id;
}

/** MODEL 的确定性取值计划（纯函数；只计算计划，不写任何值）。
 *
 * - 商品已有型号（facts.model/modelo）→ 全部 Listing 都用该型号（商品事实优先）；
 * - 否则 ``one_listing_with_variations`` → 合并 Listing 用 ``product_key``（商品编码）；
 * - 否则 ``one_listing_per_sku`` → 每个独立 Listing 用对应 ``internal_sku``（SKU 编码）。
 *
 * 返回 ``{source, single, values:[{internal_sku, model}]}``：``single`` 为合并 Listing
 * 语义下的唯一 MODEL；``values`` 为逐 Listing 期望值。独立 Listing 的每 SKU 值必须
 * 落到各自 Listing，商品级 attributes 不能承载（写入侧由后端 payload compositor 负责；
 * 见交付说明中的缺口）。本函数不调用 VLM、不猜值。
 */
export function channelModelPlan({ mode, productKey, members, facts } = {}) {
  const modelFact = productFactValue(facts, "model");
  const skus = (Array.isArray(members) ? members : [])
    .map((m) => (m && typeof m.internal_sku === "string" ? m.internal_sku : ""))
    .filter(Boolean);
  if (modelFact) {
    return {
      source: "product",
      single: modelFact,
      values: skus.map((sku) => ({ internal_sku: sku, model: modelFact })),
    };
  }
  if (mode === "one_listing_with_variations") {
    const model = typeof productKey === "string" ? productKey : "";
    return {
      source: "product_code",
      single: model,
      values: skus.map((sku) => ({ internal_sku: sku, model })),
    };
  }
  return {
    source: "sku_code",
    single: "",
    values: skus.map((sku) => ({ internal_sku: sku, model: sku })),
  };
}

/** 单属性预填：官方值域命中才写入官方值；无值域写自由文本；否则留空“待补充”。 */
export function attributePrefillValue(attr, { mode, facts, productKey } = {}) {
  const semantic = attributeSemantic(attr && attr.attribute_id);
  const domain = Array.isArray(attr?.domain) ? attr.domain : [];
  if (!semantic) {
    // Exact official-ID ↔ fact-key correspondence is deterministic and does not
    // infer meaning from an internal alias list or an ID substring.
    const key = typeof attr?.attribute_id === "string" ? attr.attribute_id.trim().toLowerCase() : "";
    const fact = key && typeof facts?.[key] === "string" ? facts[key].trim() : "";
    if (!fact || isPlaceholderFact(fact)) return { value: "", source: "missing", auto: false };
    const hit = matchDomainValue(domain, fact);
    if (hit) return { value: hit, source: "product", auto: true };
    if (attributeAllowsCustom(attr)) return { value: fact, source: "product", auto: true };
    return { value: "", source: "missing", auto: true };
  }
  const fact = productFactValue(facts, semantic);
  const official = (value) => matchDomainValue(domain, value);
  if (semantic === "brand") {
    // Generic aliases describe the fallback, not a distinct manufacturer.
    const genericAliases = [DEFAULT_BRAND_TEXT, "Generic", "Genérico"];
    const genericFact = genericAliases.some((value) => normalizeFactToken(value) === normalizeFactToken(fact));
    const explicitFact = fact && !genericFact;
    const hit = explicitFact ? official(fact)
      : genericAliases.map(official).find(Boolean);
    if (hit) return { value: hit, source: explicitFact ? "product" : "default_brand", auto: true };
    if (domain.length === 0 || attributeAllowsCustom(attr)) {
      return { value: explicitFact ? fact : DEFAULT_BRAND_TEXT,
        source: explicitFact ? "product" : "default_brand", auto: true };
    }
    return { value: "", source: "missing", auto: true };
  }
  if (semantic === "model") {
    if (fact) {
      if (domain.length === 0) return { value: fact, source: "product", auto: true };
      const hit = official(fact);
      if (hit) return { value: hit, source: "product", auto: true };
      if (attributeAllowsCustom(attr)) return { value: fact, source: "product", auto: true };
      return { value: "", source: "missing", auto: true };
    }
    if (mode === "one_listing_with_variations") {
      // 合并 Listing 的商品编码；官方值域存在时 product_key 一般不在值域内 → 留空。
      if (domain.length === 0 && productKey) {
        return { value: productKey, source: "product_code", auto: true };
      }
      return { value: "", source: "missing", auto: true };
    }
    // 独立 Listing：每 SKU 编码不能写进商品级 attributes（会共用一个 MODEL）。
    // 这里留空并标注 SKU 编码来源，由写入侧逐 Listing 落值（见交付说明缺口）。
    return { value: "", source: "sku_code", auto: true };
  }
  if (!fact) return { value: "", source: "missing", auto: false };
  if (domain.length === 0) return { value: fact, source: "product", auto: true };
  const hit = official(fact);
  if (hit) return { value: hit, source: "product", auto: true };
  if (attributeAllowsCustom(attr)) return { value: fact, source: "product", auto: true };
  return { value: "", source: "missing", auto: true };
}

/** 商品事实 + 已有属性 → 预填结果（确定性纯函数；保护人工值）。
 *
 * 规则：
 * - ``auto`` 中记录的属性是上一次自动预填值，可随商品/类目/模式变化重算；
 * - 不在 ``auto`` 中、但 ``existing`` 里存在的值视为人工值（含手动清空）或服务端
 *   已存草稿值，**原样保留**，绝不被重新映射覆盖；
 * - 新 Schema 之外的旧属性一律丢弃（换类目后非法残留不保留）；
 * - 缺省品牌优先匹配官方通用品牌别名，允许自定义时回退 Genérica；未知事实留空（“待补充”）。
 *
 * 返回 ``{values, sources, auto}``：``sources`` 为来源 token，``auto`` 为本次自动
 * 预填的属性 id 列表（下一次预填可重算，人工值不在其中）。
 */
export function prefillChannelAttributes({
  schema, existing, sources: existingSources, auto, mode, facts, productKey, skip,
} = {}) {
  const attrs = Array.isArray(schema) ? schema : [];
  const previous = existing && typeof existing === "object" ? existing : {};
  const hasSourceMap = existingSources && typeof existingSources === "object";
  const previousSources = hasSourceMap ? existingSources : {};
  const autoSet = new Set(Array.isArray(auto) ? auto : []);
  const skipSet = new Set(Array.isArray(skip) ? skip.map(String) : []);
  const values = {};
  const sources = {};
  const autoNext = [];
  for (const attr of attrs) {
    if (!attr || attr.read_only === true || !attr.attribute_id) continue;
    const id = String(attr.attribute_id);
    // 已选为变体维度的属性由每 SKU 变体值承担，不得同时写入商品级 attributes。
    if (skipSet.has(id)) continue;
    const hasPrevious = Object.prototype.hasOwnProperty.call(previous, id);
    if (hasPrevious && !autoSet.has(id)) {
      const priorValue = typeof previous[id] === "string" ? previous[id] : "";
      const priorSource = previousSources[id];
      if (!hasSourceMap || priorSource === "manual" || (priorSource && priorSource !== "missing"
          && (priorValue.trim() || priorSource === "published_listing"))
          || (!priorSource && priorValue.trim())) {
        values[id] = priorValue;
        sources[id] = priorSource || "manual";
        continue;
      }
    }
    const result = attributePrefillValue(attr, { mode, facts, productKey });
    values[id] = result.value;
    sources[id] = result.source;
    if (result.auto) autoNext.push(id);
  }
  return { values, sources, auto: autoNext };
}

/** 构造可选属性 VLM 请求；只传冻结合同字段，不把草稿/凭证信息带出。 */
export function writableChannelAttributes(attributes = {}, schema = []) {
  const readOnly = new Set(schema.filter((attr) => attr.read_only === true).map((attr) => attr.attribute_id));
  return Object.fromEntries(Object.entries(attributes).filter(([id]) => !readOnly.has(id)));
}

/** 每 SKU 发布属性允许官方尺码表行 ID 这一项结构化字段，其余只读属性继续过滤。 */
export function writableVariationAttributes(attributes = {}, schema = []) {
  const readOnly = new Set(schema.filter((attr) => attr.read_only === true).map((attr) => attr.attribute_id));
  readOnly.delete("SIZE_GRID_ROW_ID");
  return Object.fromEntries(Object.entries(attributes).filter(([id]) => !readOnly.has(id)));
}

/** Empty optional values are omitted from the draft payload; non-empty official rows stay intact. */
export function nonEmptyVariationAttributes(attributes = {}, schema = []) {
  return Object.fromEntries(Object.entries(writableVariationAttributes(attributes, schema))
    .filter(([, value]) => typeof value === "string" && value.trim()));
}

/** SIZE_GRID_ROW_ID 必须是当前 SIZE_GRID_ID 下的 ``<grid_id>:<row>``。 */
export function sizeGridRowIssue(gridId, rowId) {
  const grid = typeof gridId === "string" ? gridId.trim() : "";
  const row = typeof rowId === "string" ? rowId.trim() : "";
  if (!grid) return null;
  if (!row) return "missing";
  if (!/^\d+:\d+$/.test(row)) return "format";
  if (!row.startsWith(`${grid}:`)) return "mismatch";
  return null;
}

/** 当前 Grid 下仍需修正尺码表行 ID 的成员 SKU（保持成员顺序）。 */
export function sizeGridRowProblemSkus(gridId, rows = {}, members = []) {
  if (typeof gridId !== "string" || !gridId.trim()) return [];
  return (Array.isArray(members) ? members : [])
    .map((member) => member && (member.sale_identity || member.internal_sku))
    .filter((sku) => typeof sku === "string" && sku
      && sizeGridRowIssue(gridId, rows[sku] && rows[sku].SIZE_GRID_ROW_ID));
}

export function optionalAttributesRequest({
  channelAccountKey, productKey, sourceRevisionId, categoryId, parisCategoryId = "", heroVersionId = "", description = "",
  evidencePreviewId = "", approvedEvidenceIds = [], lockedAttributes = [], lockedVariantAttributes = {},
} = {}) {
  const clean = (value) => typeof value === "string" ? value.trim() : "";
  const idList = (value) => Array.isArray(value) ? [...new Set(value.filter((id) => typeof id === "string" && id.trim()).map(clean))] : [];
  const variantLocks = Object.fromEntries(Object.entries(lockedVariantAttributes || {})
    .filter(([key, ids]) => typeof key === "string" && Array.isArray(ids))
    .map(([key, ids]) => [key, idList(ids)]).filter(([, ids]) => ids.length));
  return {
    channel_account_key: clean(channelAccountKey),
    product_key: clean(productKey),
    source_revision_id: clean(sourceRevisionId),
    category_id: clean(categoryId),
    ...(clean(parisCategoryId) ? { paris_category_id: clean(parisCategoryId) } : {}),
    hero_version_id: clean(heroVersionId) || null,
    description: clean(description).slice(0, 12000) || null,
    ...(clean(evidencePreviewId) ? {
      evidence_preview_id: clean(evidencePreviewId),
      approved_evidence_ids: idList(approvedEvidenceIds),
      locked_attributes: idList(lockedAttributes),
      locked_variant_attributes: variantLocks,
    } : {}),
  };
}

/** Clear AI and Paris policy-default values when leaf scope changes, keeping operator/product facts. */
export function clearAiSourcedAttributeValues({
  attributes = {}, attributeSources = {}, variationAttributes = {}, variationAttributeSources = {},
} = {}) {
  const nextAttributes = { ...(attributes || {}) };
  const nextAttributeSources = { ...(attributeSources || {}) };
  const clearRow = (values, sources) => {
    for (const [id, source] of Object.entries(sources)) {
      if (source !== "ai" && source !== "paris_policy_default") continue;
      delete values[id];
      delete sources[id];
    }
  };
  clearRow(nextAttributes, nextAttributeSources);
  const nextVariationAttributes = Object.fromEntries(Object.entries(variationAttributes || {})
    .map(([sku, row]) => [sku, { ...(row || {}) }]));
  const nextVariationAttributeSources = Object.fromEntries(Object.entries(variationAttributeSources || {})
    .map(([sku, row]) => [sku, { ...(row || {}) }]));
  for (const [sku, sources] of Object.entries(nextVariationAttributeSources)) {
    clearRow(nextVariationAttributes[sku] || (nextVariationAttributes[sku] = {}), sources);
    if (!Object.keys(nextVariationAttributes[sku]).length) delete nextVariationAttributes[sku];
    if (!Object.keys(sources).length) delete nextVariationAttributeSources[sku];
  }
  return { attributes: nextAttributes, attributeSources: nextAttributeSources,
    variationAttributes: nextVariationAttributes, variationAttributeSources: nextVariationAttributeSources };
}

/** 将 AI 建议合并到现有属性：人工/确定性已有值、变体维度和值域外值一律保留/忽略。 */
export function mergeOptionalAttributes({ schema = [], existing = {}, sources = {}, suggestions = {}, defaultedAttributes = [] } = {}) {
  const values = Object.assign({}, existing || {});
  const nextSources = Object.assign({}, sources || {});
  const filled = [];
  const defaulted = new Set(Array.isArray(defaultedAttributes) ? defaultedAttributes : []);
  const byId = new Map((Array.isArray(schema) ? schema : []).map((item) => [item.attribute_id, item]));
  for (const [id, raw] of Object.entries(suggestions || {})) {
    const attr = byId.get(id);
    const value = typeof raw === "string" ? raw.trim() : "";
    if (!attr || attr.read_only === true || id === "BRAND"
        || attr.allow_variations || !value) continue;
    const isPolicyDefault = defaulted.has(id);
    if (isPolicyDefault && typeof values[id] === "string" && values[id].trim()) continue;
    let acceptedValue = value;
    if (!attributeAllowsCustom(attr) && Array.isArray(attr.domain) && attr.domain.length > 0) {
      acceptedValue = matchAttributeDomainValue(attr, value);
      if (!acceptedValue) continue;
    }
    if (nextSources[id] !== "ai" && typeof values[id] === "string" && values[id].trim()) continue;
    if (nextSources[id] === "manual") continue;
    values[id] = acceptedValue;
    nextSources[id] = isPolicyDefault ? "paris_policy_default" : "ai";
    filled.push(id);
  }
  return { values, sources: nextSources, filled };
}

/** Selected packaging owns these category attributes, even after schema or AI state rebuilds. */
export function packagingAttributeValues({ attributes = {}, sources = {}, unitsPerSale } = {}) {
  const values = Object.assign({}, attributes || {});
  const nextSources = Object.assign({}, sources || {});
  const units = Number(unitsPerSale);
  if (!Number.isInteger(units) || units < 1) return { values, sources: nextSources };
  values.SALE_FORMAT = "Pack";
  values.UNITS_PER_PACK = String(units);
  nextSources.SALE_FORMAT = "packaging";
  nextSources.UNITS_PER_PACK = "packaging";
  return { values, sources: nextSources };
}

/** Copy a shared product value into selected SKU rows when the operator makes it a SKU dimension. */
export function mergeSharedAttributeToVariants({
  attributeId, value = "", source = "product", selected = [], existing = {}, sources = {},
  authoritative = false,
} = {}) {
  const values = Object.fromEntries(Object.entries(existing || {}).map(([sku, row]) => [sku, Object.assign({}, row)]));
  const nextSources = Object.fromEntries(Object.entries(sources || {}).map(([sku, row]) => [sku, Object.assign({}, row)]));
  const shared = typeof value === "string" ? value.trim() : "";
  const conflicts = [];
  const applied = [];
  for (const item of Array.isArray(selected) ? selected : []) {
    const sku = item?.internal_sku;
    if (!sku) continue;
    if (!shared && source !== "manual") continue;
    const row = values[sku] || (values[sku] = {});
    const sourceRow = nextSources[sku] || (nextSources[sku] = {});
    const current = typeof row[attributeId] === "string" ? row[attributeId].trim() : "";
    const currentSource = sourceRow[attributeId];
    if (currentSource === "manual" || currentSource === "published_listing") {
      if (current !== shared) conflicts.push({ sku, attributeId, value: current, suggested: shared });
      continue;
    }
    if (current === shared && !(authoritative && currentSource !== source)) continue;
    if (current && current !== shared && !(authoritative && ["ai", "product", "packaging", "product_style"].includes(currentSource))) {
      conflicts.push({ sku, attributeId, value: current, suggested: shared });
      continue;
    }
    if (current && current !== shared && !authoritative) {
      conflicts.push({ sku, attributeId, value: current, suggested: shared });
      continue;
    }
    if (shared) row[attributeId] = shared;
    else delete row[attributeId];
    sourceRow[attributeId] = source;
    if (current !== shared) applied.push({ sku, attributeId, value: shared });
    if (!Object.keys(row).length) delete values[sku];
  }
  return { values, sources: nextSources, conflicts, applied };
}

/** 将 SKU 的正式 dimensions 投影到已选官方变体维度；不从 SKU/variant_key 猜属性。 */
export function prefillVariantAttributesFromDimensions({
  schema = [], dims = [], selected = [], options = [], existing = {}, sources = {}, userProduct = false,
} = {}) {
  const values = Object.fromEntries(Object.entries(existing || {}).map(([sku, row]) => [sku, Object.assign({}, row)]));
  const nextSources = Object.fromEntries(Object.entries(sources || {}).map(([sku, row]) => [sku, Object.assign({}, row)]));
  const byId = new Map((Array.isArray(schema) ? schema : []).map((attr) => [attr?.attribute_id, attr]));
  const optionBySku = new Map((Array.isArray(options) ? options : []).map((option) => [option?.internal_sku, option]));
  const colorIds = new Set(["COLOR", "COLOUR", "COLOR_PRINCIPAL", "MAIN_COLOR"]);
  const sizeIds = new Set(["SIZE", "TALLA"]);
  for (const item of Array.isArray(selected) ? selected : []) {
    const sku = item?.internal_sku;
    if (!sku) continue;
    const option = optionBySku.get(sku);
    const dimensions = option?.dimensions && typeof option.dimensions === "object" ? option.dimensions : {};
    const row = values[sku] || (values[sku] = {});
    const sourceRow = nextSources[sku] || (nextSources[sku] = {});
    for (const id of Array.isArray(dims) ? dims : []) {
      const attr = byId.get(id);
      if (!attr || attr.read_only === true || !variationCapableAttrs([attr], userProduct).length || id === "SIZE_GRID_ROW_ID") continue;
      const protectedSource = sourceRow[id];
      const current = typeof row[id] === "string" ? row[id].trim() : "";
      if (protectedSource === "manual" || protectedSource === "published_listing"
          || (current && protectedSource !== "product")) continue;

      const upperId = String(id).trim().toUpperCase();
      const direct = Object.keys(dimensions).find((key) => String(key).trim().toUpperCase() === upperId);
      const aliases = colorIds.has(upperId) ? ["color"] : sizeIds.has(upperId) ? ["size"] : [];
      const dimensionKey = direct || aliases.find((key) => Object.prototype.hasOwnProperty.call(dimensions, key));
      const raw = dimensionKey ? dimensions[dimensionKey] : "";
      const fact = typeof raw === "string" && !isPlaceholderFact(raw) ? raw.trim() : "";
      let accepted = "";
      if (fact) {
        const domain = Array.isArray(attr.domain) ? attr.domain : [];
        accepted = domain.length ? (matchDomainValue(domain, fact) || (attributeAllowsCustom(attr) ? fact : "")) : fact;
      }
      if (accepted) {
        row[id] = accepted;
        sourceRow[id] = "product";
      } else if (protectedSource === "product") {
        delete row[id];
        delete sourceRow[id];
      }
    }
    if (Object.keys(row).length === 0) delete values[sku];
    if (Object.keys(sourceRow).length === 0) delete nextSources[sku];
  }
  // A custom display color may include the existing style name to distinguish
  // equal-color/equal-size styles. Never invent a suffix or overwrite human input.
  const color = byId.get("COLOR");
  if (dims.includes("COLOR") && color && attributeAllowsCustom(color)) {
    const groups = new Map();
    for (const item of selected) {
      const option = optionBySku.get(item.internal_sku);
      const row = values[item.internal_sku] || {};
      if (!option || !row.COLOR) continue;
      const key = JSON.stringify([String(row.COLOR).trim().toLocaleLowerCase(),
        Object.entries(option.dimensions || {}).filter(([id]) => id.toUpperCase() !== "COLOR").sort()]);
      const group = groups.get(key) || [];
      group.push({ item, option, row }); groups.set(key, group);
    }
    for (const group of groups.values()) {
      if (group.length < 2) continue;
      const styles = group.map(({ option }) => String(option.style_name || "").trim());
      if (styles.some((name) => !name) || new Set(styles.map((name) => name.toLocaleLowerCase())).size !== styles.length) continue;
      for (const { item, option, row } of group) {
        if (nextSources[item.internal_sku]?.COLOR !== "product") continue;
        const label = `${row.COLOR} · ${option.style_name.trim()}`;
        if (color.value_max_length && label.length > color.value_max_length) continue;
        row.COLOR = label;
        nextSources[item.internal_sku].COLOR = "product_style";
      }
    }
  }
  return { values, sources: nextSources };
}

export function mergeVariantAttributes({ schema = [], dims = [], selected = [], existing = {}, sources = {}, suggestions = {}, userProduct = false,
  defaultedVariantAttributes = {}, parisOfficialColorIds = [] } = {}) {
  const values = Object.fromEntries(Object.entries(existing || {}).map(([sku, row]) => [sku, Object.assign({}, row)]));
  const nextSources = Object.fromEntries(Object.entries(sources || {}).map(([sku, row]) => [sku, Object.assign({}, row)]));
  const filled = [];
  const byId = new Map((Array.isArray(schema) ? schema : []).map((a) => [a.attribute_id, a]));
  const replaceableParisColorIds = new Set(Array.isArray(parisOfficialColorIds) ? parisOfficialColorIds : []);
  for (const item of Array.isArray(selected) ? selected : []) {
    const key = item && item.variant_key;
    if (!key || !suggestions[key]) continue;
    const row = values[item.internal_sku] || (values[item.internal_sku] = {});
    const sourceRow = nextSources[item.internal_sku] || (nextSources[item.internal_sku] = {});
    for (const id of Array.isArray(dims) ? dims : []) {
      const attr = byId.get(id); const value = typeof suggestions[key][id] === "string" ? suggestions[key][id].trim() : "";
      const isPolicyDefault = Array.isArray(defaultedVariantAttributes?.[key])
        && defaultedVariantAttributes[key].includes(id);
      const canReplaceParisProductColor = sourceRow[id] === "product" && replaceableParisColorIds.has(id)
        && isParisOfficialColorAttribute(attr);
      if (isPolicyDefault && typeof row[id] === "string" && row[id].trim()) continue;
      if (!attr || attr.read_only === true || !variationCapableAttrs([attr], userProduct).length || !value || sourceRow[id] === "manual"
          || (sourceRow[id] !== "ai" && (row[id] || "").trim()
            && !canReplaceParisProductColor
            && !(id === "COLOR" && sourceRow[id] === "product" && attributeAllowsCustom(attr)))) continue;
      let acceptedValue = value;
      if (!attributeAllowsCustom(attr) && Array.isArray(attr.domain) && attr.domain.length) {
        acceptedValue = matchAttributeDomainValue(attr, value);
        if (!acceptedValue) continue;
      }
      row[id] = acceptedValue; sourceRow[id] = isPolicyDefault ? "paris_policy_default" : "ai";
      filled.push({ sku: item.internal_sku, attributeId: id });
    }
  }
  const duplicate = duplicateColorSkus(values, selected);
  const unfilled = {};
  for (const item of selected) if (duplicate.has(item.internal_sku)) {
    const key = item.variant_key || "";
    (unfilled[key] || (unfilled[key] = {})).COLOR = "duplicate_color";
  }
  return { values, sources: nextSources, unfilled, filled };
}

/** 属性辅助结果按真正合并成功的商品级与 SKU 级值分别汇总。 */
export function optionalAttributeSummaryText({ source = "文本辅助", productCount = 0, variantCount = 0, pending = 0,
  newSuggestion = false } = {}) {
  const product = Number.isInteger(productCount) && productCount > 0 ? productCount : 0;
  const variant = Number.isInteger(variantCount) && variantCount > 0 ? variantCount : 0;
  const waiting = Number.isInteger(pending) && pending > 0 ? pending : 0;
  const countLabel = newSuggestion ? "本次建议填入" : "已填";
  if (waiting > 0) return `${source}${countLabel}商品级属性 ${product} 项、SKU 规格属性 ${variant} 项，待补 ${waiting} 项（请复核）`;
  if (product + variant > 0) return `${source}${countLabel}商品级属性 ${product} 项、SKU 规格属性 ${variant} 项（请核对）`;
  return `${source}未找到可补充的属性建议。`;
}

/** 说明不能自动应用的逐 SKU 建议，调用方据此提示人工下一步。 */
export function unappliedVariantSuggestions({ schema = [], dims = [], selected = [], options = [], suggestions = {}, userProduct = false } = {}) {
  const byId = new Map((Array.isArray(schema) ? schema : []).map((item) => [item.attribute_id, item]));
  const selectedKeys = new Set((Array.isArray(selected) ? selected : []).map((item) => item && item.variant_key).filter(Boolean));
  const skuByKey = new Map((Array.isArray(options) ? options : []).map((item) => [item && item.variant_key, item && item.internal_sku]));
  const pending = [];
  for (const [key, attrs] of Object.entries(suggestions || {})) {
    if (!attrs || typeof attrs !== "object" || Array.isArray(attrs)) continue;
    for (const [id, raw] of Object.entries(attrs)) {
      if (typeof raw !== "string" || !raw.trim()) continue;
      const attr = byId.get(id);
      let reason;
      if (!selectedKeys.has(key)) reason = "sku_not_selected";
      else if (!Array.isArray(dims) || !dims.includes(id)) reason = "dimension_not_selected";
      else if (!attr || attr.read_only === true || !variationCapableAttrs([attr], userProduct).length) reason = "attribute_not_variation";
      else if (!attributeAllowsCustom(attr) && Array.isArray(attr.domain) && attr.domain.length
          && !matchDomainValue(attr.domain, raw.trim())) reason = "value_outside_domain";
      if (reason) pending.push({ variantKey: key, sku: skuByKey.get(key) || "", attributeId: id, value: raw.trim(), reason });
    }
  }
  return pending;
}

export function unappliedVariantSuggestionText(item) {
  const sku = item && item.sku ? `SKU ${item.sku}` : "对应 SKU";
  const attribute = item && item.attributeId ? item.attributeId : "属性";
  const next = {
    sku_not_selected: `${sku} 当前未选中；请在「SKU 组合（成员）」确认是否选择该 SKU。`,
    dimension_not_selected: `${attribute} 尚未选为变体维度；如需逐 SKU 发布，请勾选该维度，否则请按商品级属性手动核对填写。`,
    attribute_not_variation: `当前类目不允许 ${attribute} 作为 SKU 变体；请按商品级属性手动核对填写。`,
    value_outside_domain: `${attribute} 建议值不在官方值域；请从官方值中选择或手动填写可发布值。`,
  }[item && item.reason] || `${attribute} 建议未应用；请手动核对填写。`;
  const value = item && item.value ? `建议值“${item.value}”` : "建议";
  return `${sku} 的 ${attribute} ${value}未应用：${next}`;
}

export function aiAttributeReviewLabel(reviewRequired = false) {
  return reviewRequired ? "推断建议·待确认" : "AI建议，请核对";
}

export function duplicateColorSkus(rows = {}, selected = []) {
  const groups = new Map();
  const identityOnly = new Set(["GTIN", "EAN", "UPC", "BARCODE", "SELLER_SKU", "SKU", "VARIANT_ID", "ITEM_ID"]);
  const otherDimensions = [...new Set(Object.values(rows || {}).flatMap((row) =>
    row && typeof row === "object" ? Object.keys(row) : []))]
    .filter((id) => !["COLOR", "COLOUR", "COLOR_PRINCIPAL", "SIZE", "TALLA", "SIZE_GRID_ROW_ID"].includes(id.toUpperCase())
      && !identityOnly.has(id.toUpperCase()))
    .sort();
  for (const item of selected) {
    const value = rows[item.internal_sku] && rows[item.internal_sku].COLOR;
    if (typeof value !== "string" || !value.trim()) continue;
    const normalized = sizeSourceColorKey(value);
    const row = rows[item.internal_sku] || {};
    // 同色多尺码/图案是合法组合；只在所有已填选定维度都相同才提示重复。
    const size = canonicalSizeKey(row.SIZE || row.TALLA || row.SIZE_GRID_ROW_ID || "");
    const rest = otherDimensions.map((id) => normalizeFactToken(row[id]));
    const key = JSON.stringify([normalized, size, rest]);
    const group = groups.get(key) || []; group.push(item.internal_sku); groups.set(key, group);
  }
  return new Set([...groups.values()].filter((group) => group.length > 1).flat());
}

/** Paris duplicate check uses every currently selected, fully populated official dimension. */
export function duplicateParisVariantCombinations({ schema = [], dims = [], selected = [], rows = {},
  listingMode = "one_listing_with_variations" } = {}) {
  if (listingMode !== "one_listing_with_variations") return new Set();
  const byId = new Map((Array.isArray(schema) ? schema : []).map((attr) => [attr.attribute_id, attr]));
  const requestedDims = Array.isArray(dims) ? dims : [];
  const selectedDims = requestedDims.filter((id) => byId.has(id));
  if (selectedDims.length !== requestedDims.length) return new Set();
  const colorId = selectedDims.find((id) => isParisOfficialColorAttribute(byId.get(id)));
  if (!colorId || !selectedDims.length) return new Set();
  const groups = new Map();
  for (const item of Array.isArray(selected) ? selected : []) {
    const sku = item?.sale_identity || item?.internal_sku;
    if (!sku) continue;
    const row = rows[sku] || (item.internal_sku ? rows[item.internal_sku] : null) || {};
    const values = selectedDims.map((id) => normalizeFactToken(row[id]));
    if (values.some((value) => !value)) continue;
    const key = JSON.stringify(values);
    const group = groups.get(key) || []; group.push(item.internal_sku || sku); groups.set(key, group);
  }
  return new Set([...groups.values()].filter((group) => group.length > 1).flat());
}

export function optionalAttributesContext({ channelAccountKey, productKey, sourceRevisionId, categoryId,
  parisCategoryId, heroVersionId } = {}) {
  const values = [channelAccountKey, productKey, sourceRevisionId, categoryId];
  if (typeof parisCategoryId === "string" && parisCategoryId.trim()) values.push(parisCategoryId);
  values.push(heroVersionId || "");
  return values
    .map((value) => typeof value === "string" ? value : "")
    .join("\u001f");
}

/** content.variation_attributes（服务端权威投影）→ {sku → {attr → 值}}。
 *
 * 防御性归一：坏类型/空串值丢弃、空行丢弃；不猜测、不改写、不补维度。
 */
export function variationAttrsOf(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {};
  const out = {};
  for (const [sku, row] of Object.entries(value)) {
    if (!isOpaqueToken(sku)) continue;
    if (!row || typeof row !== "object" || Array.isArray(row)) continue;
    const inner = {};
    for (const [attr, item] of Object.entries(row)) {
      if (typeof item === "string" && item.trim()) inner[attr] = item;
    }
    if (Object.keys(inner).length > 0) out[sku] = inner;
  }
  return out;
}

/** 每 SKU 变体映射 + 成员顺序 → 已选变体维度并集（顺序 = 成员行首次出现顺序；
 * 服务端权威数据本身各 SKU 使用同一集合，此处做防御性并集，不产生新值）。 */
export function variationDimsUnion(attrs, memberSkus) {
  const dims = [];
  for (const sku of Array.isArray(memberSkus) ? memberSkus : []) {
    const row = attrs && attrs[sku];
    if (!row || typeof row !== "object") continue;
    for (const attr of Object.keys(row)) {
      // 尺码表行是逐 SKU 发布元数据，不是用户可选的商品变体维度。
      if (attr === "SIZE_GRID_ROW_ID") continue;
      if (dims.indexOf(attr) === -1) dims.push(attr);
    }
  }
  return dims;
}

/** SKU 的变体组合展示文本（attr=value，顿号分隔）；无 → ""。 */
export function skuVariationText(attrs, sku) {
  const row = attrs && attrs[sku];
  if (!row || typeof row !== "object") return "";
  return Object.keys(row)
    .map((attr) => `${attr}=${String(row[attr])}`)
    .join("、");
}


/* ---------------------------------------------------------------------------
 * 渠道图片准备（S7-01o2）：安全公开状态归一 / 状态机 / 固定中文说明 / 确认门禁
 * ------------------------------------------------------------------------- */

/** 服务端 media_preparation 安全公开状态 → 归一计数对象（防御：坏值归 0；
 * 非对象/空 → null）。身份/计数之外不做透传，服务端动态正文绝不上屏。 */
export function mediaPrepOf(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const num = (v) => {
    const n = Number(v);
    return Number.isFinite(n) ? Math.max(0, Math.trunc(n)) : 0;
  };
  return {
    total: num(value.total),
    missing: num(value.missing),
    pending: num(value.pending),
    ready: num(value.ready),
    failed: num(value.failed),
    unknown: num(value.unknown),
    overall_ready: value.overall_ready === true,
    ...(typeof value.retry_token === "string" && /^[a-f0-9]{64}$/.test(value.retry_token)
      ? { retry_token: value.retry_token, retryable_failed: Math.min(num(value.retryable_failed), num(value.failed)) }
      : {}),
  };
}

/** 只有后端提供当前状态令牌的明确失败项可显式恢复；未知/处理中不能重发。 */
export function mediaRetryEnabled(media) {
  const m = mediaPrepOf(media);
  return !!(m && m.retry_token && m.retryable_failed > 0 && m.pending === 0 && m.unknown === 0);
}

/** 主导状态 token（与后端阻断优先级一致，确定性）：
 * READY（整体就绪）> UNKNOWN > FAILED > PENDING > MISSING；无可用状态 → "none"。 */
export function mediaPrepState(media) {
  const m = mediaPrepOf(media);
  if (!m) return "none";
  if (
    m.overall_ready && m.ready > 0
    && m.missing === 0 && m.pending === 0
    && m.failed === 0 && m.unknown === 0
  ) return "ready";
  if (m.unknown > 0) return "unknown";
  if (m.failed > 0) return "failed";
  if (m.pending > 0) return "pending";
  return "missing";
}

/** 主导状态 → chip tone（ok / warn / error / neutral）。 */
export function mediaPrepTone(media) {
  switch (mediaPrepState(media)) {
    case "ready": return "ok";
    case "unknown": return "warn";
    case "failed": return "error";
    default: return "neutral";
  }
}

/** 状态提示固定中文：READY 说明 / 非 READY 的确认阻断原因 / 无可用状态说明。
 * 全部为白名单固定文案（不携带服务端动态正文）；UNKNOWN 明确要求人工对账且禁止
 * 自动/盲目重试；FAILED 明确需人工处理后再尝试、不暗示自动重试；均不展示错误正文。 */
export function mediaPrepHintText(media) {
  switch (mediaPrepState(media)) {
    case "ready":
      return "全部渠道图片已就绪（READY），可以确认发布。";
    case "unknown":
      return "渠道图片存在结果未知项：渠道可能已收到图片，需人工与渠道核对确认后再决定下一步（禁止自动/盲目重试）；系统不会自动重试。";
    case "failed":
      if (mediaRetryEnabled(media)) return "修复素材或账号问题后，可重试确定失败的图片。已就绪图片不会重复上传，旧失败记录保留。";
      return "渠道图片存在确定失败项：请先人工处理（如素材或账号问题）后再重新执行「准备渠道图片」；系统不会自动重试。";
    case "pending":
      return "渠道图片准备正在进行中：请稍后刷新查看结果后再确认；不会自动重复准备。";
    case "missing":
      return "渠道图片尚未准备：请点击「准备渠道图片」执行一次显式上传。";
    default:
      return "渠道图片准备状态暂不可用：请保存草稿重新查询状态；确认仍由后端校验。";
  }
}

/** 确认按钮可用门禁（前端只用于禁用/启用；后端 Capability + media_not_ready 仍为
 * 权威，绝不代替后端）：Publisher/Admin、计划为草稿、未确认且
 * media_preparation.overall_ready === true 才可用。 */
export function mediaConfirmEnabled(caps, planStatus, media, confirmed = false) {
  if (!caps || caps.canPublish !== true) return false;
  if (confirmed) return false;
  if (planStatus !== "draft") return false;
  const m = mediaPrepOf(media);
  return !!(m && m.overall_ready === true);
}

/** 准备按钮可点击门禁（S7-01x 返修；状态机纪律）：只有 MISSING（尚未准备）才允许点击
 * 「准备渠道图片」。PENDING（处理中）与 READY（已就绪）禁用（READY 由绘制层隐藏）；
 * UNKNOWN 与 FAILED 一律禁用——后端禁止自动/盲目重试（409 门禁不变），前端不提供可
 * 点击的盲重重试入口。无可检查状态（如新建草稿尚未保存）允许发起首次显式准备；已确认
 * /上传运行中/角色不足同样禁用。 */
export function mediaPrepareEnabled(caps, media, { confirmed = false, busy = false } = {}) {
  if (!caps || caps.canPublish !== true) return false;
  if (confirmed || busy) return false;
  const token = mediaPrepState(media);
  if (token === "none") return true;  // 尚无服务端状态：允许首次显式准备（新建流程）
  return token === "missing" || (token === "failed" && mediaRetryEnabled(media));
}

/** 准备按钮固定中文（白名单；S7-01x）：按主导状态给动作标签，不携带服务端动态正文。
 * UNKNOWN 明示“需人工核对、禁止重试”；FAILED 明示“需人工处理后再尝试”（不暗示自动
 * 重试）；PENDING 处理中；READY 已就绪；MISSING/无状态保持可点击的“准备渠道图片”。 */
export function mediaPrepareLabel(media, { busy = false } = {}) {
  if (busy) return "正在上传渠道图片…";
  switch (mediaPrepState(media)) {
    case "ready": return "渠道图片已就绪";
    case "pending": return "渠道图片处理中";
    case "unknown": return "结果未知，需人工核对，禁止重试";
    case "failed": return mediaRetryEnabled(media)
      ? `重试确定失败图片（${mediaPrepOf(media).retryable_failed} 张）`
      : "准备失败，需人工处理后再尝试";
    case "missing": return "准备渠道图片";
    default: return "准备渠道图片";
  }
}

/** 渠道图片准备动作失败的固定中文说明（白名单；绝不携带任何服务端动态正文/异常原文）。
 * 只按安全公开状态派生：UNKNOWN → 人工与渠道核对后决定、禁止自动/盲目重试；FAILED →
 * 人工处理后再尝试；PENDING → 仍在处理；READY → 已就绪；MISSING/无可用状态 → 准备
 * 未完成、不会自动重试。 */
export function mediaPrepareFailureText(media) {
  switch (mediaPrepState(media)) {
    case "unknown":
      return "渠道图片准备未完成且结果未知：需人工与渠道核对后决定下一步；系统禁止自动/盲目重试。";
    case "failed":
      return "渠道图片准备未完成（确定失败）：请先人工处理问题后再重新尝试；系统不会自动重试。";
    case "pending":
      return "渠道图片准备仍在处理中：请稍后刷新查看结果；不会自动重复准备。";
    case "ready":
      return "渠道图片准备已完成（READY）。";
    default:
      return "渠道图片准备未完成：不会自动重试，请按上方状态处理或稍后重试。";
  }
}

/** Bounded, text-only details returned for a concrete channel validation rejection. */
export function attemptValidationDetails(attempt) {
  if (!attempt || typeof attempt !== "object" || Array.isArray(attempt)) return [];
  const details = [];
  const summary = typeof attempt.validation_message === "string" ? attempt.validation_message.trim() : "";
  if (summary) details.push(`渠道校验：${summary.slice(0, 240)}`);
  const fields = [...new Set((Array.isArray(attempt.validation_fields) ? attempt.validation_fields : [])
    .filter((field) => typeof field === "string" && field.trim()).map((field) => field.trim().slice(0, 80)))].slice(0, 8);
  if (fields.length && details.length < 8) details.push(`校验字段：${fields.join("、")}`.slice(0, 240));
  for (const error of Array.isArray(attempt.validation_errors) ? attempt.validation_errors.slice(0, 8) : []) {
    if (!error || typeof error !== "object" || Array.isArray(error)) continue;
    const parts = [];
    if (typeof error.sku_seller === "string" && error.sku_seller.trim()) parts.push(error.sku_seller.trim().slice(0, 80));
    if (typeof error.type === "string" && error.type.trim()) parts.push(error.type.trim().slice(0, 80));
    if (typeof error.message === "string" && error.message.trim()) parts.push(error.message.trim().slice(0, 160));
    if (parts.length) details.push(`字段校验：${parts.join(" · ")}`.slice(0, 240));
    if (details.length >= 8) break;
  }
  return details;
}

/** 计划复查所需的展示摘要（纯派生；供第 4 步与只读复查共用）。
 *
 * S7-01x：one_listing_with_variations 计划若已冻结/草稿含每 SKU 变体组合
 * （content.variation_attributes），为每个成员 SKU 输出一行变体属性摘要
 * （attr=value，只展示服务端已有值，不做猜测）。
 */
export function planReviewSummary(plan) {
  if (!plan) return [];
  const rows = [];
  rows.push({ label: "计划", value: plan.plan_id });
  rows.push({ label: "账号", value: `${channelZh(plan.channel)} · ${plan.channel_account_key}` });
  rows.push({ label: "商品", value: plan.product_key });
  rows.push({ label: "组合方式", value: planModeZh(plan) });
  if (plan.packaging_id) rows.push({ label: "销售包装", value: `${plan.packaging_id} · 每套 ${plan.units_per_sale || "—"} 件` });
  rows.push({ label: "状态", value: planStatusZh(plan.status) });
  if (typeof plan.channel_status === "string" && plan.channel_status) {
    rows.push({ label: "渠道审核状态", value: plan.channel_status });
  }
  if (plan.paris_channel_names !== undefined) {
    const names = Array.isArray(plan.paris_channel_names) ? plan.paris_channel_names.filter((value) => typeof value === "string" && value.trim())
      : typeof plan.paris_channel_names === "string" && plan.paris_channel_names.trim() ? [plan.paris_channel_names.trim()] : [];
    rows.push({ label: "平台记录的关联站点", value: names.join("、") || "暂无关联站点记录" });
  }
  if (plan.paris_channel_ids !== undefined) {
    const ids = Array.isArray(plan.paris_channel_ids) ? plan.paris_channel_ids.filter((value) => typeof value === "string" && value.trim())
      : typeof plan.paris_channel_ids === "string" && plan.paris_channel_ids.trim() ? [plan.paris_channel_ids.trim()] : [];
    rows.push({ label: "平台站点 ID", value: ids.join("、") || "—" });
  }
  rows.push({ label: "SKU 数", value: String((plan.members || []).length) });
  if (plan.content) {
    rows.push({ label: "类目 ID", value: plan.content.category_id || "—" });
    rows.push({ label: "标题", value: plan.content.title || "—" });
  }
  for (const row of planVariationRows(plan)) {
    rows.push(row);
  }
  const requiredUnits = (plan.members || []).reduce(
    (sum, m) => sum + (m.publish_quantity || 0) * (m.units_per_sale || 0), 0);
  rows.push({ label: plan.packaging_id ? "实际占用基础件数（销售套数 × 每套件数）" : "占用基础件数", value: String(requiredUnits) });
  if (plan.frozen_payload) {
    rows.push({
      label: "冻结 payload",
      value: `版本 ${plan.frozen_payload.payload_schema_version || "—"} · sha256 ${plan.frozen_payload.sha256 || "—"}`,
    });
  }
  rows.push({ label: "创建人", value: plan.created_by || "—" });
  rows.push({ label: "创建时间", value: formatDateTime(plan.created_at) });
  rows.push({ label: "更新时间", value: formatDateTime(plan.updated_at) });
  return rows;
}

/** 计划 → 每成员 SKU 变体组合摘要行（{label,value}；只在 one_listing_with_variations
 * 且有已存组合时输出；行顺序 = 成员顺序；纯展示不做猜测）。 */
export function planVariationRows(plan) {
  if (!plan) return [];
  if (plan.listing_mode !== "one_listing_with_variations") return [];
  const variation = variationAttrsOf(plan.content && plan.content.variation_attributes);
  const rows = [];
  for (const member of plan.members || []) {
    const text = skuVariationText(variation, member.internal_sku);
    if (text) rows.push({ label: `变体属性（${member.internal_sku}）`, value: text });
  }
  return rows;
}


/** 计划校验结果 → 展示行（{ok,text,time}；确认前全绿才允许）。 */
export function planCheckRows(validation) {
  const checks = (validation && Array.isArray(validation)) ? validation : [];
  if (checks.length === 0) {
    return [{ ok: false, pending: true, text: "尚未执行校验：准备渠道图片后，点击确认时由后端执行校验。", time: "" }];
  }
  return checks.map((c) => ({
    ok: c.ok === true,
    text: c.ok === true
      ? `校验通过：${c.check || ""}`
      : `未通过：${c.check || ""}${c.message ? "（" + c.message + "）" : ""}`,
    time: formatDateTime(c.checked_at),
  }));
}

/** Job 状态 → 提示行 {tone,text,help}（确认后 Job 明示 + FAILED/UNKNOWN 中文解释）。 */
export function jobStatusLine(job, submission = null) {
  if (!job) return { tone: "neutral", text: "任务状态未知", help: "" };
  const status = job.status;
  if (jobIsRunning(status)) {
    const text = status === "pending"
      ? "发布任务已排队，正在等待 Worker 执行"
      : "发布任务正在运行";
    return {
      tone: "running",
      text: `${text}（${jobStatusZh(status)}）`,
      help: "任务完成前请保持本页；可点击「刷新任务状态」查看最新进度。",
    };
  }
  if (status === "succeeded") {
    return { tone: "ok", text: "发布任务已成功完成", help: "已确认发布；可进入对应 Listing 详情页发起一次实时查询核验渠道状态。" };
  }
  if (status === "failed") {
    return { tone: "error", text: "发布任务失败", help: "本次提交明确失败；原计划不会被修改。可在 Listing 详情页查看失败说明并决定是否重新提交。" };
  }
  if (status === "unknown") {
    return { tone: "warn", text: "任务结果未知（UNKNOWN）", help: "执行过程中断/结果不确定：系统不会自动重发，请先发起只读对账确认渠道状态。" };
  }
  if (status === "canceled" && submission && submission.status === "blocked") {
    return { tone: "error", text: "发布已阻断，尚未发送", help: submission.blocked_reason || "发送前检查未通过，请在该项详情中修正后重新检查并执行。" };
  }
  if (status === "canceled") {
    return { tone: "neutral", text: "任务已取消", help: "该任务在 Worker 领取前被取消。" };
  }
  return { tone: "neutral", text: `任务状态：${jobStatusZh(status)}`, help: "" };
}

export function trackedJobRole(submission) {
  return submission && submission.payload
    && submission.payload.payload_schema_version === DESCRIPTION_PAYLOAD_SCHEMA_VERSION
    ? "description" : "publish";
}

export function trackedJobProgressState(row) {
  const subStatus = row && row.submission && row.submission.status;
  const jobStatus = row && row.job && row.job.status;
  if (["unknown", "needs_review", "reconciling"].includes(subStatus)
      || (subStatus === "failed" && row.submission.recovery?.can_reconcile === true)) return "unknown";
  if (["failed", "blocked", "canceled"].includes(subStatus)) return "failed";
  if (subStatus === "succeeded") return "succeeded";
  if (jobStatus === "unknown") return "unknown";
  if (["failed", "canceled"].includes(jobStatus)) return "failed";
  if (jobStatus === "succeeded") return "succeeded";
  return "pending";
}

export function trackedJobSummary(rows) {
  const all = Array.isArray(rows) ? rows : [];
  const render = (role, title) => {
    let items = all.filter((row) => row.role === role);
    if (role === "description") {
      const latestBySource = new Map();
      for (const row of items) {
        const submissionId = row.submission && row.submission.submission_id;
        const source = descriptionSourceOf(submissionId) || submissionId;
        const previous = latestBySource.get(source);
        const created = String(row.submission && row.submission.created_at || "");
        const previousCreated = String(previous && previous.submission && previous.submission.created_at || "");
        if (!previous || created > previousCreated
            || (created === previousCreated && String(submissionId) > String(previous.submission.submission_id))) {
          latestBySource.set(source, row);
        }
      }
      items = [...latestBySource.values()];
    }
    const counts = { succeeded: 0, failed: 0, blocked: 0, unknown: 0, canceled: 0, running: 0 };
    for (const row of items) {
      const status = row.job && row.job.status;
      if (status === "succeeded") counts.succeeded += 1;
      else if (status === "failed") counts.failed += 1;
      else if (status === "unknown") counts.unknown += 1;
      else if (status === "canceled" && row.submission && row.submission.status === "blocked") counts.blocked += 1;
      else if (status === "canceled") counts.canceled += 1;
      else if (!row.job || !["succeeded", "failed", "unknown", "canceled"].includes(row.job.status)) counts.running += 1;
    }
    return `${title}：${counts.succeeded}/${items.length} 成功，${counts.failed} 失败，${counts.blocked} 阻断，${counts.unknown} 未知，${counts.canceled} 已取消，${counts.running} 处理中`;
  };
  return {
    publish: render("publish", "商品创建"),
    description: render("description", "描述补写"),
  };
}

export function trackedJobStatusLine(job, submission = null) {
  const role = trackedJobRole(submission);
  const submissionStatus = submission && submission.status;
  if (submissionStatus === "failed" && submission.recovery?.can_reconcile === true) return {
    tone: "warn",
    text: role === "description" ? "描述结果待核对" : "发布结果待核对",
    help: "渠道结果尚未确认，请先进行只读核对；核对完成前不要按明确失败处理。",
  };
  if (submissionStatus === "needs_review") return {
    tone: "warn",
    text: role === "description" ? "商品已创建，描述补写需核对" : "发布结果待核对",
    help: submission.needs_review_reason || "渠道结果尚未确认，请先进行只读核对。",
  };
  if (submissionStatus === "reconciling") return {
    tone: "running",
    text: role === "description" ? "商品已创建，描述补写正在核对" : "正在只读核对发布结果",
    help: "渠道结果核对完成前请稍后刷新查看。",
  };
  // Submission 是进度页的持久业务状态权威来源。Job 可能只表示较早的发送阶段已
  // 成功，但其后仍可能需要对账或人工复核；无已知 Submission 状态时才回退到 Job。
  const statusToJob = {
    queued: "pending", sending: "running", blocked: "canceled", succeeded: "succeeded",
    failed: "failed", unknown: "unknown", canceled: "canceled",
  };
  const effectiveJob = Object.hasOwn(statusToJob, submissionStatus)
    ? { ...(job || {}), status: statusToJob[submissionStatus] } : job;
  if (role !== "description") return jobStatusLine(effectiveJob, submission);
  if (!effectiveJob) return { tone: "neutral", text: "描述补写状态未知", help: "商品已创建；请刷新查询补写状态。" };
  const blocked = effectiveJob.status === "canceled" && submission && submission.status === "blocked";
  if (jobIsRunning(effectiveJob.status)) {
    return { tone: "running", text: "商品已创建，描述补写处理中", help: "描述尚未补齐；可刷新查询状态。" };
  }
  if (effectiveJob.status === "succeeded") {
    return { tone: "ok", text: "描述补写成功", help: "商品已创建，描述已补齐。" };
  }
  if (effectiveJob.status === "unknown") {
    return { tone: "warn", text: "商品已创建，描述补写结果未知（UNKNOWN）", help: "请在 Listing 详情发起只读对账确认；结果核实前系统不会重发描述。" };
  }
  if (blocked) {
    return { tone: "error", text: "商品已创建，描述待补齐（发送前被阻断）", help: `${submission.blocked_reason ? submission.blocked_reason + "；" : ""}描述尚未发送；请在 Listing 详情查看阻断原因并重新检查后继续。` };
  }
  if (effectiveJob.status === "failed") {
    const attempt = submission && submission.latest_attempt;
    const errorCodes = [attempt && attempt.error_code, attempt && attempt.error_kind,
      ...(attempt && Array.isArray(attempt.cause_codes) ? attempt.cause_codes : [])];
    const rateLimited = Number(attempt && attempt.http_status) === 429
      || errorCodes.some((code) => code === "429" || code === "rate_limited" || code === "rate_limit");
    return {
      tone: "error",
      text: "商品已创建，描述补写失败",
      help: rateLimited
        ? "渠道请求限流；商品已创建，描述尚未补齐。仅补写未发出的描述，可在 Listing 详情查看并处理。"
        : "商品已创建，描述尚未补齐。可在 Listing 详情查看失败说明并处理描述补写。",
    };
  }
  if (effectiveJob.status === "canceled") {
    return { tone: "neutral", text: "商品已创建，描述补写已取消", help: "描述尚未补齐；可在 Listing 详情查看并处理描述补写。" };
  }
  return { tone: "neutral", text: `商品已创建，描述补写状态：${jobStatusZh(effectiveJob.status)}`, help: "描述尚未确认补齐；请刷新查询状态。" };
}

export function trackedJobDetailAction(job, submission = null) {
  const submissionAnchor = submission && isOpaqueToken(submission.submission_id)
    ? `listing-submission-${submission.submission_id}` : "listing-submissions";
  if (submission && submission.status === "blocked") {
    return { label: "重新检查并执行", anchor: submissionAnchor };
  }
  if (submission && (submission.status === "needs_review" || submission.status === "unknown"
      || submission.status === "reconciling" || submission.recovery?.can_reconcile === true)) {
    return { label: "核对结果", anchor: submissionAnchor };
  }
  if (submission && (submission.status === "failed" || submission.recovery?.can_resubmit === true)) {
    return { label: "处理失败", anchor: submissionAnchor };
  }
  if (trackedJobRole(submission) !== "description") return { label: "查看该项详情", anchor: "" };
  if (job && job.status === "unknown") return { label: "核对结果", anchor: submissionAnchor };
  if (job && job.status === "canceled" && submission && submission.status === "blocked") {
    return { label: "重新检查并继续", anchor: submissionAnchor };
  }
    if (job && ["failed", "canceled"].includes(job.status)) {
    return { label: "预览并补齐描述", anchor: "listing-description-state" };
  }
  return { label: "查看 Listing 详情", anchor: "listing-description-state" };
}

/** 计划行动作（账号页计划面板）：{action,label,href?}。 */
export function planActionsFor(plan, caps = {}) {
  const canWrite = !!caps.canWrite;
  const canPublish = !!caps.canPublish;
  const actions = [];
  if (!plan) return actions;
  if (plan.status === "draft") {
    if (canWrite) {
      actions.push({ action: "edit", label: "继续编辑", href: `/channel/plans/${encodeURIComponent(plan.plan_id)}` });
    } else {
      actions.push({ action: "view", label: "查看", href: `/channel/plans/${encodeURIComponent(plan.plan_id)}` });
    }
  } else if (plan.status === "blocked_price_changed") {
    if (canPublish) {
      actions.push({ action: "edit", label: "克隆为新草稿并编辑", href: `/channel/plans/${encodeURIComponent(plan.plan_id)}` });
    } else {
      actions.push({ action: "view", label: "查看", href: `/channel/plans/${encodeURIComponent(plan.plan_id)}` });
    }
  } else {
    if (plan.status === "confirmed" && canPublish) {
      actions.push({ action: "cancel", label: "取消计划", needsReason: true });
    }
    actions.push({ action: "view", label: "查看", href: `/channel/plans/${encodeURIComponent(plan.plan_id)}` });
  }
  return actions;
}

/* ---------------------------------------------------------------------------
 * 浏览器元信息 / 请求封装（只在 document 环境被调用）
 * ------------------------------------------------------------------------- */

function readMeta(name) {
  if (typeof document === "undefined") return "";
  const node = document.querySelector(`meta[name="${name}"]`);
  return node ? node.content : "";
}

function newOpaqueId() {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

/** 错误包 → 白名单中文（服务端动态正文绝不上屏）。 */
export function errorReason(payload) {
  if (payload && payload.error && payload.error.details
      && payload.error.details.reason) {
    return String(payload.error.details.reason);
  }
  return null;
}
export function apiErrorZh(payload, fallback = ERROR_FALLBACK_TEXT) {
  const code = payload && payload.error ? payload.error.code : null;
  const details = payload && payload.error ? payload.error.details : null;
  if (code === "configuration_error" && details
      && details.field === "bff" && details.reason === "not_configured") {
    return "Paris 图片上传未配置，请管理员补齐上传接口与凭证；无需更换图片";
  }
  const packagingErrors = {
    packaging_title_too_long: "包装标题超过 60 字符，请缩短到 60 字符以内。",
    packaging_description_too_long: "包装描述超过 20,000 字符，请缩短描述。",
    packaging_text_conflict: "文案中的套装数量或单件销售说明与所选包装不一致，请核对标题和描述后重试。",
    packaging_label_not_cleared: "已切换为单件销售，请删除标题和描述中的多件装说明后保存。",
    single_unit_reconfirmation_required: "切换为单件销售后，请重新核对规格、售价、数量、主图和文案，再保存。",
    fixed_bundle_selection_mismatch: "组合组成或图片版本与已保存配置不一致。请刷新包装列表、重新选择组合，并核对每套组成后再次保存。",
    fixed_bundle_configuration_stale: "固定组合配置已变化或已停用。请刷新包装列表后选择当前有效版本，再次核对售价和套数。",
  };
  const reason = errorReason(payload);
  if ((code === "invalid_argument" || code === "invalid_state")
      && Object.prototype.hasOwnProperty.call(packagingErrors, reason)) return packagingErrors[reason];
  if (code && ERROR_TEXT[code] !== undefined) return ERROR_TEXT[code];
  return fallback;
}

export function officialValidationMessage(payload) {
  const error = payload && payload.error;
  const details = error && error.details;
  if (!details || details.reason !== "official_validation_failed") return "";
  const failures = Array.isArray(details.validation_failures) ? details.validation_failures.slice(0, 8) : [];
  const statusCodes = failures
    .map((failure) => failure && failure.http_status)
    .filter((status) => Number.isInteger(status) && status >= 100 && status <= 599);
  if (Number.isInteger(details.http_status) && details.http_status >= 100 && details.http_status <= 599) {
    statusCodes.push(details.http_status);
  }
  const skus = [...new Set(failures.flatMap((failure) => {
    const values = [];
    if (typeof failure?.internal_sku === "string") values.push(failure.internal_sku);
    if (Array.isArray(failure?.internal_skus)) values.push(...failure.internal_skus);
    return values.filter((sku) => typeof sku === "string" && sku.length > 0 && sku.length <= 80
      && !/[\u0000-\u001f\u007f]/.test(sku));
  }))].slice(0, 3);
  const skuLabel = skus.length ? `（SKU：${skus.join("、")}）` : "";
  const failureCodes = failures.flatMap((failure) => Array.isArray(failure?.cause_codes) ? failure.cause_codes : []);
  const codes = [...(Array.isArray(details.cause_codes) ? details.cause_codes : []), ...failureCodes]
    .filter((code) => typeof code === "string" && /^[A-Za-z][A-Za-z0-9_.-]{0,159}$/.test(code))
    .filter((code, index, all) => all.indexOf(code) === index)
    .slice(0, 8);
  if (statusCodes.includes(429)) {
    return `官方校验触发请求限流，系统已等待并重试但仍未通过${skuLabel}。尚未创建发布任务，请稍后再次确认，无需修改账号或类目。`;
  }
  if (statusCodes.includes(403)) {
    return `官方校验未获账号授权${skuLabel}。尚未创建发布任务，请检查该店铺的授权状态后再确认。`;
  }
  if (failures.some((failure) => failure?.reason === "timeout")) {
    return `官方校验暂不可用${skuLabel}。尚未创建发布任务，请稍后重试。`;
  }
  return `官方发布前校验未通过${codes.length ? "：" + codes.join("、") : ""}${skuLabel}。尚未创建发布任务。${codes.length ? "请依据诊断码核对对应字段后再确认。" : "当前没有可识别的字段诊断码，请稍后核对后重试。"}`;
}

async function apiFetch(path, { method = "GET", body, idempotency } = {}) {
  const headers = {};
  if (method !== "GET") {
    headers["X-CSRF-Token"] = readMeta("csrf-token");
    headers["Content-Type"] = "application/json";
    headers["Idempotency-Key"] = idempotency || newOpaqueId();
  }
  let resp;
  try {
    resp = await fetch(path, { method, headers, body: body ? JSON.stringify(body) : undefined });
  } catch {
    const err = new Error("无法连接服务，请检查网络后重试");
    err.reason = "network_error";
    throw err;
  }
  let payload = null;
  try {
    payload = await resp.json();
  } catch {
    /* 非 JSON 正文不解析 */
  }
  if (!resp.ok || (payload && payload.error)) {
    const reason = errorReason(payload) || ([502, 503, 504].includes(resp.status) ? `http_${resp.status}` : null);
    if (method !== "GET" && payload && payload.error
        && payload.error.code === "forbidden"
        && reason && reason.indexOf("csrf") === 0) {
      const refreshed = await refreshCsrfToken();
      const err = new Error(refreshed
        ? "页面安全令牌已更新，当前输入已保留；请再次点击刚才的操作。"
        : "页面安全令牌更新失败，当前输入仍保留；请复制重要内容后手动刷新页面。");
      err.reason = refreshed ? "csrf_refreshed" : "csrf_refresh_failed";
      throw err;
    }
    //: 抛出白名单中文错误；同时携带稳定 error code/reason，供调用方做确定性分支
    //: （如 invalid_state + checks_failed）。服务端动态正文绝不进入 Error.message。
    const err = new Error(officialValidationMessage(payload) || apiErrorZh(payload));
    const code = payload && payload.error ? payload.error.code : null;
    if (typeof code === "string" && code) err.code = code;
    if (typeof reason === "string" && reason) err.reason = reason;
    const field = payload && payload.error && payload.error.details
      ? payload.error.details.field : null;
    if (typeof field === "string" && field) err.field = field;
    const details = payload && payload.error ? payload.error.details : null;
    if (details && Number.isSafeInteger(details.limit) && details.limit > 0 && details.limit <= 20_000) {
      err.limit = details.limit;
    }
    throw err;
  }
  return payload;
}

async function refreshCsrfToken() {
  if (typeof window === "undefined" || typeof document === "undefined") return false;
  const current = document.querySelector('meta[name="csrf-token"]');
  const previousToken = current ? current.content : "";
  try {
    const response = await fetch(window.location.href, {
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error",
      headers: { "Accept": "text/html" },
    });
    if (!response.ok) return false;
    const responseUrl = new URL(response.url || window.location.href, window.location.href);
    if (responseUrl.origin !== window.location.origin) return false;
    const html = await response.text();
    const parsed = new DOMParser().parseFromString(html, "text/html");
    const next = parsed.querySelector('meta[name="csrf-token"]');
    if (!current || !next || !next.content || next.content === previousToken) return false;
    current.content = next.content;
    return true;
  } catch {
    return false;
  }
}

function requireData(payload, label) {
  if (!payload || typeof payload !== "object" || payload.error
      || !Object.prototype.hasOwnProperty.call(payload, "data")) {
    throw new Error(`${label}：${LOAD_FALLBACK_TEXT}`);
  }
  return payload.data;
}

function requireObject(payload, label) {
  const data = requireData(payload, label);
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new Error(`${label}：${LOAD_FALLBACK_TEXT}`);
  }
  return data;
}

/**
 * hero-versions 的 data 是数组（主图版本列表），不能按对象解析（requireObject 会把合法
 * 数组误判为非法而抛错，连带清空已成功载入的 media-workspace/SKU）。这里用 requireData
 * 取 data 并显式要求它是数组；非法/缺 data 一律 fail-closed（固定中文加载失败文案）。
 */
export function requireHeroVersions(payload, label = "主图版本") {
  const data = requireData(payload, label);
  if (!Array.isArray(data)) {
    throw new Error(`${label}：${LOAD_FALLBACK_TEXT}`);
  }
  return data;
}

/* ---------------------------------------------------------------------------
 * DOM 助手（动态文本一律经 textContent / DOM API 写入）
 * ------------------------------------------------------------------------- */

function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k === "disabled") node.disabled = v;
    else if (k === "hidden") node.hidden = v;
    else if (k === "checked") node.checked = v;
    else if (k === "value") node.value = v;
    else if (k === "href" || k === "role" || k === "aria-label"
      || k === "aria-hidden" || k === "aria-live" || k === "aria-busy"
      || k === "aria-selected" || k === "aria-controls" || k === "aria-current"
      || k === "aria-invalid" || k === "aria-describedby"
      || k === "title" || k === "type" || k === "colspan" || k === "name"
      || k === "for" || k === "id" || k === "tabindex" || k === "min"
      || k === "step" || k === "inputmode" || k === "autocomplete"
      || k === "maxlength" || k === "list" || k === "rows" || k === "data-action"
      || k === "data-kind" || k === "data-id" || k === "data-sku"
      || k === "data-variant" || k === "data-attr") {
      node.setAttribute(k, v);
    } else if (k.startsWith("data-")) node.setAttribute(k, v);
    else node[k] = v;
  }
  for (const c of Array.isArray(children) ? children : [children]) {
    if (c == null) continue;
    node.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return node;
}

function clearNode(node) {
  if (node) node.replaceChildren();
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

function button(text, extraClass, onClick, attrs = {}) {
  const b = el("button", { class: "linklike " + (extraClass || ""), type: "button", text, ...attrs });
  if (onClick) b.addEventListener("click", onClick);
  return b;
}

function chip(statusText, tone) {
  return el("span", { class: `ch-tag ch-${tone || "neutral"}` },
    [el("span", { class: "ch-glyph", "aria-hidden": "true", text: toneGlyph(tone) }),
      document.createTextNode(statusText)]);
}

function toneGlyph(tone) {
  switch (tone) {
    case "ok": return "✓";
    case "warn": return "!";
    case "error": return "✕";
    case "running": return "⟳";
    default: return "·";
  }
}

function liveStatus(node, text) {
  if (node) {
    node.textContent = text;
    node.hidden = false;
  }
}

function clearLiveStatus(node) {
  if (node) node.hidden = true;
}

function alertError(node, text) {
  if (!node) return;
  node.textContent = text;
  node.hidden = false;
}

function clearAlert(node) {
  if (node) node.hidden = true;
}

/* ---------------------------------------------------------------------------
 * 状态渲染：总览 / 账号 / Listing / 计划页共用小件
 * ------------------------------------------------------------------------- */

function renderAccountCard(account) {
  const accountKey = account.channel_account_key || "";
  const stats = account.local && typeof account.local === "object"
    ? account.local : {};
  const check = accountCheckInfo(account.check);
  const head = el("div", { class: "account-card-head" },
    [el("h2", { class: "account-card-name", text: account.display_name || accountKey }),
      chip(channelZh(account.channel), "info"),
      el("span", { class: "account-card-key mono muted", text: accountKey })]);
  const statusLine = el("p", { class: "account-check-line" },
    [chip(accountStatusZh(account.status), account.status === "enabled" ? "ok" : "neutral"),
      el("span", { text: check.text }), " ",
      check.expiresText
        ? el("span", { class: "muted", text: `凭证到期 ${formatDateTime(check.expiresText)}` })
        : null]);
  const mini = (label, value) =>
    el("span", { class: "mini-stat", text: "" }, [
      document.createTextNode(`${label} `),
      el("strong", { text: String(value) }),
    ]);
  const localStats = el("div", { class: "account-stats", "aria-label": "本地统计" }, [
    mini("草稿计划", stats.plan_drafts != null ? stats.plan_drafts : 0),
    mini("已确认计划", stats.plans_confirmed != null ? stats.plans_confirmed : 0),
    mini("活动 Listing", stats.listings_active != null ? stats.listings_active : 0),
    mini("待处理", stats.pending != null ? stats.pending : 0),
    mini("运行中 Job", stats.jobs_running != null ? stats.jobs_running : 0),
  ]);
  const actions = el("p", { class: "account-card-actions" }, [
    el("a", { class: "button button-ghost", href: `/channel/accounts/${encodeURIComponent(accountKey)}`,
      text: "查看账号详情" }),
  ]);
  return el("article", { class: "account-card", "aria-label": `渠道账号 ${accountKey}` },
    [head, statusLine, localStats, actions]);
}

/** 渲染观测快照（key/value 网格）；values 为 {key:int|str}。 */
function renderSnapshot(host, snapshot, { stale = false } = {}) {
  clearNode(host);
  if (!snapshot || !snapshot.values || typeof snapshot.values !== "object") {
    host.append(el("p", { class: "state-line muted", text: stale ? "历史快照无观测值。" : "观测快照无可用值。" }));
    return;
  }
  if (snapshot.values.stock_query_status === "unavailable") host.append(el("p", { class: "hint", text: "库存暂无法查询；商品与审核状态已读取成功。库存未知不代表 0 件。" }));
  const entries = Object.entries(snapshot.values).filter(([key]) => !key.startsWith("moderation."));
  const parisReadback = ["variant_approval", "media_slots", "stock_skus", "stock_visible_skus", "stock_units", "stock_visible"]
    .some((key) => Object.prototype.hasOwnProperty.call(snapshot.values, key));
  if (parisReadback) host.append(el("p", { class: "hint muted paris-readback-note",
    text: "以下是渠道回读状态：创建已受理不表示商品已可售；库存可见不代表数量与本次计划目标相等。未返回对应回读字段时，请将该状态视为待核对。" }));
  const moderation = snapshot.values;
  if (Object.prototype.hasOwnProperty.call(moderation, "moderation.query_status")) {
    const status = moderation["moderation.query_status"];
    const count = Number.isInteger(moderation["moderation.count"])
      ? Math.max(0, Math.min(5, moderation["moderation.count"])) : 0;
    const historical = stale || moderation["moderation.is_stale"] === 1 || moderation["moderation.is_stale"] === "1";
    const listingStatus = moderation.status ?? moderation.channel_status ?? moderation.item_status;
    const activeListing = listingStatus === "active";
    const subStatuses = String(moderation.sub_status || "").split(",").map((part) => part.trim());
    const statusDisallowsOnlineLabel = ["paused", "closed", "stopped", "deleted", "inactive"]
      .includes(listingStatus) || subStatuses.some((value) => ["deleted", "forbidden", "paused_by_seller"].includes(value));
    const unavailableForActive = status === "failed" && moderation["moderation.error_code"] === "not_found"
      && activeListing && !historical && !statusDisallowsOnlineLabel;
    const box = el("section", { class: "snapshot-cell", "aria-label": "平台审核信息" });
    box.append(el("strong", { text: "平台审核信息" }));
    const message = unavailableForActive
      ? "当前链接在线；平台未提供可查询的审核原因记录。"
      : status === "failed"
      ? (historical && count ? "审核原因查询失败；以下为历史原因，商品状态可能已变化。" : "审核原因查询失败，暂时无法取得官方原因。")
      : historical ? "以下审核原因来自历史记录，商品状态可能已变化。"
        : count ? "官方审核原因" : "本次未返回具体审核原因；这不表示商品已通过审核。";
    box.append(el("p", { class: status === "failed" && !unavailableForActive ? "state-line error" : "state-line muted", text: message }));
    const observed = moderation["moderation.observed_at"];
    if (observed) box.append(el("p", { class: "state-line muted", text: `${historical ? "历史原因记录时间" : "审核原因更新时间"}：${String(observed)}` }));
    if (status === "failed" && moderation["moderation.queried_at"]) {
      box.append(el("p", { class: "state-line muted", text: `${moderation["moderation.error_code"] === "not_found" ? "审核信息查询时间" : "本次查询失败时间"}：${String(moderation["moderation.queried_at"])}` }));
    }
    if (moderation["moderation.error_code"]) {
      box.append(el("details", { class: "snapshot-moderation-tech" }, [
        el("summary", { text: "技术详情" }),
        el("dl", {}, [
          el("dt", { text: "审核信息错误代码" }),
          el("dd", { text: String(moderation["moderation.error_code"]) }),
        ]),
      ]));
    }
    const start = 0;
    for (let i = 0; i < count; i++) {
      const prefix = `moderation.${start + i}`;
      const reason = moderation[`${prefix}.reason`];
      const remedy = moderation[`${prefix}.remedy`];
      const evidenceCount = Number.isInteger(moderation[`${prefix}.evidence_count`])
        ? Math.max(0, Math.min(5, moderation[`${prefix}.evidence_count`])) : 0;
      if ((reason == null || reason === "") && !remedy && !moderation[`${prefix}.code`] && evidenceCount === 0) continue;
      const article = el("article", { class: "snapshot-cell" });
      const low = String(reason).toLowerCase();
      const code = String(moderation[`${prefix}.code`] || "").toLowerCase();
      const brandDenied = /(not accredited|not authorized|unauthorized|no ten[ií]as acreditaci[oó]n|no (?:está )?acreditad[oa]|no (?:está )?autorizad[oa]|sin autorización|sin autorizacion).{0,80}(brand|marca)|(brand|marca).{0,80}(not accredited|not authorized|unauthorized|no ten[ií]as acreditaci[oó]n|no (?:está )?acreditad[oa]|no (?:está )?autorizad[oa]|sin autorización|sin autorizacion)/.test(low);
      const summary = brandDenied
        ? "品牌销售未获授权" : /(wrong|incorrect) categor|categor(y|ía).{0,24}(wrong|incorrect|equivocad)/.test(low)
          || /categoría incorrecta|categoria incorrecta|mal categorizad|categoría equivocada/.test(low) || code === "domain"
          ? "类目不匹配" : "平台审核限制";
      article.append(el("strong", { text: summary }), el("p", { text: `官方原因原文：${reason == null || reason === "" ? "平台未返回原因正文" : String(reason)}` }));
      if (remedy) article.append(el("p", { text: `官方办法：${String(remedy)}` }));
      if (evidenceCount) {
        const details = el("details", {} , [el("summary", { text: "查看平台命中位置" })]);
        const list = el("ul");
        for (let j = 0; j < evidenceCount; j++) {
          const ep = `${prefix}.evidence.${j}`;
          const section = String(moderation[`${ep}.section`] || "");
          const sectionLabel = ({ brand: "品牌", brand_name: "品牌", category: "类目", category_id: "类目",
            image: "图片", images: "图片", picture: "图片", pictures: "图片", title: "标题", product_title: "标题", description: "描述" })[section.toLowerCase()] || section || "命中内容";
          list.append(el("li", { text: `${sectionLabel}：${moderation[`${ep}.text`] || "—"}` }));
        }
        details.append(list); article.append(details);
      }
      box.append(article);
    }
    host.append(box);
  }
  if (entries.length === 0) {
    if (!host.children.length) host.append(el("p", { class: "state-line muted", text: "渠道侧未返回可展示的观测值。" }));
    return;
  }
  for (const [key, value] of entries) {
    const formatted = key === "price_clp" && Number.isInteger(value) && value > 0
      ? formatClp(value) : String(value);
    host.append(el("dl", { class: "snapshot-cell" },
      [el("dt", { text: snapshotValueLabel(key) }),
        el("dd", { class: stale ? "muted" : "", text: formatted })]));
  }
}

/* ---------------------------------------------------------------------------
 * 页面状态与串行写队列
 * ------------------------------------------------------------------------- */

let writeTail = Promise.resolve();
let busy = false;
function isBusy() { return busy; }

async function enqueueWrite(label, task) {
  const prev = writeTail;
  let done;
  writeTail = new Promise((resolve) => { done = resolve; });
  await prev;
  busy = true;
  document.body.setAttribute("data-ch-busy", "1");
  try {
    return await task();
  } finally {
    busy = false;
    document.body.removeAttribute("data-ch-busy");
    done();
  }
}

function setControlsBusy(disabled) {
  const nodes = document.querySelectorAll("[data-ch-write]");
  for (const n of nodes) n.disabled = disabled;
}

/* ---------------------------------------------------------------------------
 * 总览页
 * ------------------------------------------------------------------------- */

async function loadOverviewData() {
  const payload = await apiFetch(CHANNEL_API.overview());
  return requireObject(payload, "渠道总览");
}

function renderOverview(view, state) {
  const accounts = Array.isArray(view.accounts) ? view.accounts : [];
  const accountsHost = document.getElementById("overview-accounts");
  clearNode(accountsHost);
  accountsHost.removeAttribute("aria-busy");
  if (accounts.length === 0) {
    const empty = el("div", { class: "empty-state" }, [
      el("p", { text: "还没有渠道账号。" }),
      el("p", { class: "muted", text: "渠道账号由管理员维护（创建账号与凭证不在本页面提供）。" }),
    ]);
    accountsHost.append(empty);
  } else {
    for (const account of accounts) {
      accountsHost.append(renderAccountCard(account));
    }
  }
  liveStatus(document.getElementById("overview-status"),
    accounts.length > 0
      ? `已载入 ${accounts.length} 个渠道账号（轻量检查时间 ${formatDateTime(view.fetched_at)}）。`
      : "总览载入完成。");
}

async function initOverviewPage() {
  const root = document.getElementById("channel-overview");
  if (!root) return;
  const alertNode = document.getElementById("overview-alert");
  const refreshBtn = document.getElementById("overview-refresh");
  refreshBtn.hidden = false;
  let loading = false;
  async function load() {
    if (loading) return;
    loading = true;
    refreshBtn.disabled = true;
    clearAlert(alertNode);
    try {
      const view = await loadOverviewData();
      renderOverview(view, {});
    } catch (err) {
      alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
      liveStatus(document.getElementById("overview-status"), "总览加载失败。");
    } finally {
      loading = false;
      refreshBtn.disabled = false;
    }
  }
  refreshBtn.addEventListener("click", load);
  await load();
}

/* ---------------------------------------------------------------------------
 * 账号页
 * ------------------------------------------------------------------------- */

function fillText(id, text) {
  const node = document.getElementById(id);
  if (node) node.textContent = text != null ? String(text) : "";
}

async function loadAccountData(accountKey) {
  const payload = await apiFetch(CHANNEL_API.account(accountKey));
  return requireObject(payload, "账号数据");
}

function bindTabBar() {
  const tabs = document.querySelectorAll("#account-tabs .account-tab");
  const panels = document.querySelectorAll(".account-panels .section-panel");
  const show = (name) => {
    for (const tab of tabs) {
      const on = tab.id === `tab-${name}`;
      tab.setAttribute("aria-selected", on ? "true" : "false");
      tab.tabIndex = on ? 0 : -1;
    }
    for (const panel of panels) {
      panel.hidden = panel.dataset.panel !== name;
    }
  };
  for (const tab of tabs) {
    tab.addEventListener("click", () => show(tab.id.replace("tab-", "")));
  }
  return show;
}

function renderIdentityAccount(account) {
  document.getElementById("account-identity").removeAttribute("aria-busy");
  fillText("account-name", account.display_name || account.channel_account_key);
  fillText("account-channel", channelZh(account.channel));
  fillText("account-key", account.channel_account_key);
  const statusCell = document.getElementById("account-status");
  clearNode(statusCell);
  statusCell.append(chip(accountStatusZh(account.status),
    account.status === "enabled" ? "ok" : "neutral"));
  const checkCell = document.getElementById("account-check");
  const info = accountCheckInfo(account.check);
  clearNode(checkCell);
  checkCell.append(chip(info.text, info.tone));
  if (info.expiresText) {
    checkCell.append(document.createTextNode(" · 到期 " + formatDateTime(info.expiresText)));
  }
}

function linkForSubmission(sub) {
  return `/channel/listings/${encodeURIComponent(sub.channel_account_key || "")}/${encodeURIComponent(sub.listing_key || "")}`;
}

/** 提交行动作按钮（含取消原因内联输入）；点按后回调 {action, reason}。 */
function submissionActionControls(sub, caps, onRun) {
  const actions = submissionActionsFor(sub.status, caps, sub);
  const host = el("span", { class: "row-actions" });
  for (const act of actions) {
    const run = () => {
      if (act.needsReason) {
        const input = el("input", { type: "text", class: "reason-input", "aria-label": "取消原因",
          maxlength: 500, placeholder: "原因（必填）" });
        const okBtn = button("确认", "", () => {
          const reason = input.value.trim();
          if (!reason) { input.focus(); return; }
          host.replaceChildren();
          onRun(act.action, reason);
        });
        host.replaceChildren(input, okBtn,
          button("取消", "", () => {
            host.replaceChildren();
            const host2 = submissionActionControls(sub, caps, onRun);
            host.replaceChildren(host2.childNodes.length ? host2 : undefined);
          }));
        input.focus();
        return;
      }
      onRun(act.action);
    };
    host.append(button(act.label, "", run));
  }
  return host;
}

function renderSubmissionsTable(host, submissions, jobs, caps, onSubmissionAction) {
  clearNode(host);
  const rows = Array.isArray(submissions) ? submissions : [];
  if (rows.length === 0) {
    const empty = document.getElementById("submissions-empty");
    if (empty) empty.hidden = false;
    return;
  }
  const emptyNode = document.getElementById("submissions-empty");
  if (emptyNode) emptyNode.hidden = true;
  const bySubmission = new Map();
  for (const job of Array.isArray(jobs) ? jobs : []) {
    if (!bySubmission.has(job.submission_id)) bySubmission.set(job.submission_id, []);
    bySubmission.get(job.submission_id).push(job);
  }
  for (const sub of rows) {
    const relatedJobs = bySubmission.get(sub.submission_id) || [];
    const statusCell = el("td", {}, [chip(submissionStatusZh(sub.status), submissionTone(sub.status))]);
    const jobCell = el("td", {}, relatedJobs.length
      ? relatedJobs.map((job) => el("span", { class: "job-inline" },
        [chip(jobStatusZh(job.status), jobTone(job.status)),
          el("span", { class: "muted mono", text: job.job_id })]))
      : [el("span", { class: "muted", text: "—" })]);
    const reasonText = sub.blocked_reason || sub.needs_review_reason || sub.canceled_reason || sub.scheduler_reason || "";
    const actionTd = el("td", {});
    actionTd.append(submissionActionControls(sub, caps, (action, reason) => {
      onSubmissionAction(sub, action, reason, actionTd);
    }));
    host.append(el("tr", { "data-kind": "submission", "data-id": sub.submission_id }, [
      el("td", {}, [el("a", { href: linkForSubmission(sub), text: sub.submission_id })]),
      el("td", { text: operationZh(sub.operation) }),
      el("td", { class: "mono muted", text: sub.listing_key || "" }),
      statusCell,
      jobCell,
      el("td", { class: "muted", text: reasonText }),
      el("td", { class: "muted", text: formatDateTime(sub.updated_at || sub.created_at) }),
    ]));
  }
}

async function initAccountPage() {
  const root = document.getElementById("channel-account");
  if (!root) return;
  const accountKey = root.dataset.accountKey || root.dataset.accountKey;
  if (!isOpaqueToken(accountKey)) return;
  const caps = {
    canWrite: readMeta("app-can-write") === "1",
    canPublish: readMeta("app-can-publish") === "1",
    canSync: true,
  };
  const alertNode = document.getElementById("account-alert");
  const show = bindTabBar();
  const accountLive = document.getElementById("account-live-status");
  let data = null;

  function fillStats() {
    const stats = deriveStats({
      plans: data.plans, listings: data.listings,
      submissions: data.submissions, jobs: data.jobs,
    });
    fillText("stat-plans-draft", stats.plan_drafts);
    fillText("stat-plans-confirmed", stats.plans_confirmed);
    fillText("stat-listings-active", stats.listings_active);
    fillText("stat-pending", stats.pending);
    fillText("stat-jobs-running", stats.jobs_running);
    document.getElementById("account-summary").hidden = false;
  }

  async function runSubmissionAction(sub, action, reason, cell) {
    clearAlert(alertNode);
    cell.replaceChildren(button("处理中…", "", null));
    liveStatus(accountLive, `正在处理「${submissionStatusZh(sub.status)}」…`);
    try {
      const body = { action };
      if (reason) body.reason = reason;
      await enqueueWrite(action, () =>
        apiFetch(CHANNEL_API.submissionAction(sub.submission_id),
          { method: "POST", body }));
      liveStatus(accountLive, "已提交操作，正在刷新本地记录…");
    } catch (err) {
      alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
    } finally {
      clearLiveStatus(accountLive);
    }
    await load();
  }

  function renderPrices(rows) {
    const host = document.getElementById("prices-body");
    const emptyNode = document.getElementById("prices-empty");
    const list = Array.isArray(rows) ? rows : [];
    if (list.length === 0) {
      clearNode(host);
      emptyNode.hidden = false;
      return;
    }
    emptyNode.hidden = true;
    const latestBySku = new Map();
    for (const record of list) {
      if (!isOpaqueToken(record.internal_sku)) continue;
      latestBySku.set(record.internal_sku, record);
    }
    const skus = [...latestBySku.keys()];
    clearNode(host);
    for (const sku of skus) {
      const record = latestBySku.get(sku);
      const actionTd = el("td", {});
      if (caps.canWrite) {
        actionTd.append(button("修改售价", "", () => openPriceEditor(record)));
      }
      host.append(el("tr", { "data-sku": sku }, [
        el("td", { class: "mono", text: sku }),
        el("td", { text: formatClp(record.amount) }),
        el("td", { class: "muted", text: record.set_by || "—" }),
        el("td", { class: "muted", text: formatDateTime(record.occurred_at) }),
        el("td", { class: "muted", text: record.note || "" }),
        actionTd,
      ]));
    }
  }

  function openPriceEditor(record) {
    const host = document.getElementById("price-editor-host");
    const sku = record.internal_sku;
    fillText("price-editor-target", `内部 SKU：${sku}`);
    const amount = document.getElementById("price-amount-input");
    const note = document.getElementById("price-note-input");
    const statusNode = document.getElementById("price-editor-status");
    amount.value = String(record.amount);
    note.value = record.note || "";
    amount.disabled = false;
    document.getElementById("price-save-btn").disabled = false;
    host.hidden = false;
    clearAlert(alertNode);
    amount.focus();
    const finish = (text) => {
      liveStatus(statusNode, text);
      setTimeout(() => clearLiveStatus(statusNode), 4000);
    };
    document.getElementById("price-save-btn").onclick = async () => {
      const parsed = parsePositiveInt(amount.value);
      if (!parsed.ok) { alertError(alertNode, parsed.message); amount.focus(); return; }
      document.getElementById("price-save-btn").disabled = true;
      try {
        await enqueueWrite("保存售价", () =>
          apiFetch(CHANNEL_API.setPrice(), {
            method: "POST",
            body: priceSetBody({
              channel_account_key: accountKey,
              internal_sku: sku,
              amount: parsed.value,
              note: note.value,
            }),
          }));
        host.hidden = true;
        finish("售价已保存（本地记录，不会自动推送渠道）。");
        await load();
      } catch (err) {
        alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
      } finally {
        document.getElementById("price-save-btn").disabled = false;
      }
    };
    document.getElementById("price-cancel-btn").onclick = () => {
      host.hidden = true;
    };
  }

  function renderPlans(rows) {
    const host = document.getElementById("plans-body");
    const emptyNode = document.getElementById("plans-empty");
    const list = Array.isArray(rows) ? rows : [];
    if (list.length === 0) {
      clearNode(host);
      emptyNode.hidden = false;
      return;
    }
    emptyNode.hidden = true;
    clearNode(host);
    for (const plan of list) {
      const actionCell = el("td", {});
      for (const act of planActionsFor(plan, caps)) {
        if (act.href) {
          actionCell.append(el("a", { class: "linklike", href: act.href, text: act.label }));
        } else if (act.action === "cancel") {
          actionCell.append(button(act.label, "", () => {
            const input = el("input", { type: "text", class: "reason-input", "aria-label": "取消原因",
              placeholder: "原因（必填）", maxlength: 500 });
            const go = button("确认取消", "", async () => {
              const reason = input.value.trim();
              if (!reason) { input.focus(); return; }
              actionCell.replaceChildren(button("处理中…", "", null));
              try {
                await enqueueWrite("取消计划", () =>
                  apiFetch(CHANNEL_API.planAction(plan.plan_id),
                    { method: "POST", body: { action: "cancel", reason } }));
              } catch (err) {
                alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
              }
              await load();
            });
            actionCell.replaceChildren(input, go);
            input.focus();
          }));
        }
      }
      const modeText = planModeZh(plan);
      host.append(el("tr", { "data-kind": "plan", "data-id": plan.plan_id }, [
        el("td", { text: plan.plan_id }),
        el("td", { class: "mono muted", text: plan.product_key || "" }),
        el("td", { text: modeText }),
        el("td", { text: String((plan.members || []).length) }),
        el("td", {}, [chip(planStatusZh(plan.status), planTone(plan.status))]),
        el("td", { class: "muted", text: formatDateTime(plan.updated_at || plan.created_at) }),
        actionCell,
      ]));
    }
  }

  function renderListings(rows) {
    const host = document.getElementById("listings-body");
    const emptyNode = document.getElementById("listings-empty");
    const list = Array.isArray(rows) ? rows : [];
    if (list.length === 0) {
      clearNode(host);
      emptyNode.hidden = false;
      return;
    }
    emptyNode.hidden = true;
    clearNode(host);
    for (const listing of list) {
      host.append(el("tr", { "data-kind": "listing", "data-id": listing.listing_key }, [
        el("td", {}, [el("a", {
          href: `/channel/listings/${encodeURIComponent(listing.channel_account_key)}/${encodeURIComponent(listing.listing_key)}`,
          text: listing.listing_key }) ]),
        el("td", { class: "mono muted", text: listing.product_key || "" }),
        el("td", { text: listingModeZh(listing.listing_mode) }),
        el("td", { text: String((listing.members || []).length) }),
        el("td", { class: "mono muted", text: listing.external_listing_id || "—" }),
        el("td", {}, [chip(lifecycleZh(listing.lifecycle_status), lifecycleTone(listing.lifecycle_status))]),
        el("td", { class: "muted", text: formatDateTime(listing.created_at) }),
      ]));
    }
  }

  function renderPending(rows) {
    const host = document.getElementById("pending-body");
    const emptyNode = document.getElementById("pending-empty");
    const items = pendingItemsOf({
      plans: data.plans, listings: data.listings, submissions: data.submissions,
    });
    if (items.length === 0) {
      clearNode(host);
      emptyNode.hidden = false;
      return;
    }
    emptyNode.hidden = true;
    clearNode(host);
    for (const item of items) {
      const typeText = { plan: "上架计划", submission: "提交", listing: "Listing" }[item.kind] || item.kind;
      const detail = el("td", { class: "muted" }, [document.createTextNode(item.detail || "")]);
      const statusCell = el("td", {}, [chip(item.statusText, item.tone)]);
      host.append(el("tr", { "data-kind": item.kind, "data-id": item.id }, [
        el("td", { text: typeText }),
        el("td", {}, [el("a", { href: item.href, text: item.title })]),
        statusCell,
        detail,
        el("td", { class: "muted", text: formatDateTime(item.time) }),
      ]));
    }
  }

  function renderProducts(rows) {
    const section = document.getElementById("account-products");
    const list = (Array.isArray(rows) ? rows : [])
      .filter((p) => p && isOpaqueToken(p.product_key));
    section.hidden = false;
    clearNode(section);
    const title = el("h3", { class: "block-title", text: "本账号商品" });
    section.append(title);
    if (list.length === 0) {
      // 空账号：本地无记录仍提供通用新建入口（商品下拉来自全局商品目录）。
      section.append(el("p", { class: "state-line muted",
        text: "本账号暂无本地商品记录；可基于全局商品目录新建上架计划。" }));
      if (caps.canWrite) {
        section.append(el("div", { class: "account-stats" }, [
          el("a", {
            class: "button button-ghost",
            href: `/channel/plans/new?channel_account_key=${encodeURIComponent(accountKey)}`,
            text: "新建上架计划",
          }),
        ]));
      }
      return;
    }
    const wrap = el("div", { class: "account-stats" });
    for (const product of list) {
      if (!isOpaqueToken(product.product_key)) continue;
      const chipNode = el("span", { class: "product-chip" }, [
        el("span", { class: "mono", text: product.product_key }),
        el("span", { class: "muted", text: `Listing ${product.listing_count ?? 0} · 草稿 ${product.draft_plan_count ?? 0}` }),
      ]);
      // 本地 chip 仍只展示账号已有记录；新建计划商品下拉改为全局商品目录。
      if (caps.canWrite) {
        const link = el("a", {
          class: "linklike",
          href: `/channel/plans/new?channel_account_key=${encodeURIComponent(accountKey)}&product_key=${encodeURIComponent(product.product_key)}`,
          text: "新建上架计划",
        });
        chipNode.append(link);
      }
      wrap.append(chipNode);
    }
    section.append(wrap);
  }

  async function load() {
    clearAlert(alertNode);
    liveStatus(accountLive, "正在载入账号本地记录…");
    try {
      data = await loadAccountData(accountKey);
      renderIdentityAccount(data.account);
      fillStats();
      renderPending();
      renderPlans(data.plans);
      renderListings(data.listings);
      renderSubmissionsTable(document.getElementById("submissions-body"),
        data.submissions, data.jobs, caps, runSubmissionAction);
      renderPrices(data.prices);
      renderProducts(data.products);
      document.getElementById("account-tabs").hidden = false;
      show("pending");
      clearLiveStatus(accountLive);
    } catch (err) {
      alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
      liveStatus(accountLive, "账号数据加载失败。");
    }
  }

  await load();
}

/* ---------------------------------------------------------------------------
 * Listing 详情页
 * ------------------------------------------------------------------------- */

async function loadListingData(accountKey, listingKey) {
  const payload = await apiFetch(CHANNEL_API.listing(accountKey, listingKey));
  return requireObject(payload, "Listing 数据");
}

function renderListingQuery(query) {
  const loadingNode = document.getElementById("listing-query-loading");
  const successNode = document.getElementById("listing-query-success");
  const failureNode = document.getElementById("listing-query-failure");
  const historyNode = document.getElementById("listing-history");
  const historyEmptyNode = document.getElementById("listing-history-empty");
  const retryBtn = document.getElementById("listing-query-retry");
  loadingNode.hidden = true;
  failureNode.hidden = true;
  successNode.hidden = true;
  historyNode.hidden = true;
  historyEmptyNode.hidden = true;
  retryBtn.hidden = false;
  if (!query) {
    failureNode.hidden = false;
    fillText("listing-query-failure-text", "未返回本次查询结果（query 缺失）。");
    return;
  }
  const status = query.query_status;
  if (status === "succeeded" && query.snapshot) {
    successNode.hidden = false;
    fillText("listing-query-observed", formatDateTime(query.snapshot.observed_at));
    renderSnapshot(document.getElementById("listing-snapshot"), query.snapshot, { stale: false });
  } else if (status === "failed") {
    failureNode.hidden = false;
    fillText("listing-query-failed-at", formatDateTime(query.queried_at));
    const failText = query.failure && query.failure.message
      ? String(query.failure.message) : "渠道实时查询失败，请稍后手动重试。";
    fillText("listing-query-failure-text", failText);
    if (query.snapshot_is_stale && query.snapshot) {
      historyNode.hidden = false;
      fillText("listing-history-observed", formatDateTime(query.snapshot.observed_at));
      renderSnapshot(document.getElementById("listing-snapshot-stale"), query.snapshot, { stale: true });
    } else {
      historyEmptyNode.hidden = false;
    }
  } else {
    failureNode.hidden = false;
    fillText("listing-query-failure-text", "未返回本次查询结果（状态未知），请手动重试。");
  }
}

function renderListingIdentity(listing) {
  listing = (listing && typeof listing === "object") ? listing : {};
  const identity = document.getElementById("listing-identity");
  identity.removeAttribute("aria-busy");
  fillText("listing-kicker", `渠道 Listing${listing.channel ? " · " + channelZh(listing.channel) : ""}`);
  fillText("listing-title", listing.listing_key || "（未知 Listing）");
  const statusCell = document.getElementById("listing-status");
  clearNode(statusCell);
  const lifecycle = listing.lifecycle_status || "";
  statusCell.append(chip(lifecycle ? lifecycleZh(lifecycle) : "—", lifecycle ? lifecycleTone(lifecycle) : "neutral"));
  fillText("listing-mode", listing.listing_mode ? listingModeZh(listing.listing_mode) : "—");
  fillText("listing-external", listing.external_listing_id || "—（尚未回填）");
  const planLinkCell = document.getElementById("listing-plan-link");
  clearNode(planLinkCell);
  if (listing.created_from_plan_id && isOpaqueToken(listing.created_from_plan_id)) {
    planLinkCell.append(el("a", {
      href: `/channel/plans/${encodeURIComponent(listing.created_from_plan_id)}`,
      text: listing.created_from_plan_id }));
  } else {
    planLinkCell.append(document.createTextNode("—"));
  }
  fillText("listing-created", listing.created_at ? formatDateTime(listing.created_at) : "—");
}

// 描述独立写步骤（2026-09-14 紧急修复）：描述不被塞进 create item payload，而是
// 独立 Submission/Job 维护；此处用 payload schema 识别步骤并显式提示「已创建、
// 描述待补齐」，绝不在描述未成功时显示全部成功；始终保留外部 Item ID。
const DESCRIPTION_PAYLOAD_SCHEMA_VERSION = "mercado.item-description.v1";

function descriptionStepsOf(groups) {
  const rows = Array.isArray(groups) ? groups : [];
  const steps = [];
  for (const row of rows) {
    const sub = row && typeof row === "object" ? row.submission : null;
    const payload = sub && typeof sub === "object" ? sub.payload : null;
    if (payload && payload.payload_schema_version === DESCRIPTION_PAYLOAD_SCHEMA_VERSION) {
      steps.push(sub);
    }
  }
  return steps;
}

function descriptionSourceOf(submissionId) {
  const match = /^(.+)\.description(?:\.\d+)?$/.exec(typeof submissionId === "string" ? submissionId : "");
  return match ? match[1] : "";
}

export function latestDescriptionStep(steps) {
  let best = null;
  for (const step of steps) {
    if (!best) { best = step; continue; }
    const a = step.created_at || "";
    const b = best.created_at || "";
    if (a > b || (a === b && String(step.submission_id) > String(best.submission_id))) best = step;
  }
  return best;
}

export function descriptionParentSubmissionOf(groups, listingKey) {
  if (typeof listingKey !== "string" || !listingKey) return null;
  const candidates = (Array.isArray(groups) ? groups : []).map((row) => row && row.submission)
    .filter((sub) => sub && trackedJobRole(sub) === "publish"
      && sub.operation === "publish" && sub.status === "succeeded" && sub.listing_key === listingKey);
  candidates.sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
  return candidates[0] || null;
}

function renderListingDescriptionState(listing, plan, groups, {
  canPublish = false, onPreviewBackfill = null, backfill = null,
} = {}) {
  const host = document.getElementById("listing-description-state");
  if (!host) return;
  clearNode(host);
  const itemId = listing && listing.external_listing_id ? listing.external_listing_id : "";
  const content = plan && typeof plan === "object" ? plan.content : null;
  const planText = content && typeof content.description === "string" ? content.description.trim() : "";
  const steps = descriptionStepsOf(groups);
  // 描述「应该有」：item 已创建且（已确认计划有描述 或 已存在描述步骤）。
  // 任务缺失 / 被取消 也属于待补齐，不会被当成全部成功。
  const expected = Boolean(itemId) && (planText !== "" || steps.length > 0);
  // 按同来源最新步骤投影：更新的步骤取代旧 failed，不被历史失败永久影响。
  const latest = latestDescriptionStep(steps);
  const status = latest ? latest.status : "";
  if (!expected) {
    host.hidden = true;
    return;
  }
  const blocked = status === "blocked" || (status === "canceled" && latest && latest.status === "blocked");
  const label = status === "succeeded" ? "描述已补齐"
    : status === "needs_review" ? "描述需人工复核"
      : blocked ? "描述补写被阻断"
        : status === "unknown" ? "描述补写结果未知" : status === "failed" ? "描述补齐失败" : "描述待补齐";
  host.hidden = false;
  host.append(el("p", {}, [el("strong", { text: `商品已创建，${label}` })]));
  host.append(el("p", {}, [
    el("span", { text: "外部 Item ID：" }),
    el("span", { class: "mono", text: itemId || "—（尚未回填）" }),
    el("span", { text: status
      ? `；描述补写：${latest.submission_id}（${status}）`
      : "；尚未创建描述补写步骤。" }),
  ]));
  if (status === "unknown") {
    host.append(el("p", { class: "hint muted", text: "结果未知时只做只读对账；核实前不会重发描述。" }));
  } else if (blocked) {
    host.append(el("p", { class: "hint muted", text: "描述尚未发送。请查看下方提交记录的阻断原因，并使用已有可用操作处理。" }));
  } else if (status === "succeeded") {
    host.append(el("p", { class: "hint muted", text: "描述补写已成功；商品与 Listing 保持不变。" }));
  } else {
    host.append(el("p", { class: "hint muted", text: "描述由独立步骤补写；补写失败不会撤销已创建的商品或 Listing。" }));
  }
  const recoveryAllowed = !latest || ["failed", "canceled"].includes(latest.status);
  if (canPublish && recoveryAllowed && !backfill?.uncertain && !backfill?.preview
      && typeof onPreviewBackfill === "function") {
    const parent = descriptionParentSubmissionOf(groups, listing.listing_key);
    if (parent) {
      const actions = el("div", { class: "submission-actions" });
      actions.append(button(backfill && backfill.loading ? "正在读取待补描述…" : "预览并补齐描述", "",
        () => onPreviewBackfill(parent), { disabled: Boolean(backfill && backfill.loading) }));
      host.append(actions);
    }
  }
  if (backfill && backfill.preview) {
    const preview = backfill.preview;
    host.append(el("div", { class: "notice-box" }, [
      el("p", {}, [el("strong", { text: "补写前预览" })]),
      el("p", { class: "hint muted", text: `外部 Item ID：${preview.external_listing_id || itemId || "—"}` }),
      el("pre", { class: "listing-copy-preview", text: preview.plain_text }),
      el("p", { class: "hint muted", text: "确认后仅补写以上描述，不会再次创建商品或发布 Listing。" }),
      backfill.uncertain ? null : button(backfill.loading ? "正在提交…" : "确认补齐描述", "",
        backfill.loading ? null : () => onPreviewBackfill(descriptionParentSubmissionOf(groups, listing.listing_key), true),
        { disabled: Boolean(backfill.loading) }),
    ]));
  }
  if (backfill && backfill.message) host.append(el("p", { class: "state-line muted", role: "status", text: backfill.message }));
  if (backfill && backfill.error) host.append(el("p", { class: "state-line error", role: "alert", text: backfill.error }));
}

function renderListingPlanInfo(plan, listing) {
  const host = document.getElementById("listing-plan-info");
  clearNode(host);
  const title = el("h3", { class: "block-title", text: "来源上架计划" });
  if (!plan) {
    host.append(title);
    host.append(el("p", { class: "state-line muted", text: "本地无来源计划记录（可能来自历史迁移或旧版本）。" }));
    return;
  }
  const dl = el("dl", { class: "identity-meta review-row" }, [
    el("div", { class: "meta-cell" }, [el("dt", { text: "计划 ID" }), el("dd", { class: "mono", text: plan.plan_id })]),
    el("div", { class: "meta-cell" }, [el("dt", { text: "状态" }), el("dd", {}, [chip(planStatusZh(plan.status), planTone(plan.status))])]),
    el("div", { class: "meta-cell" }, [el("dt", { text: "组合方式" }), el("dd", { text: planModeZh(plan) })]),
    el("div", { class: "meta-cell" }, [el("dt", { text: "更新时间" }), el("dd", { text: formatDateTime(plan.updated_at) })]),
  ]);
  const actions = el("p", {});
  actions.append(el("a", { class: "button button-ghost", href: `/channel/plans/${encodeURIComponent(plan.plan_id)}`,
    text: plan.status === "draft" ? "进入计划（继续编辑/确认）" : "查看计划" }));
  host.append(title, dl, actions);
  if (listing.supersedes_listing_key) {
    host.append(el("p", { class: "hint muted" }, [
      document.createTextNode("本 Listing 替代自："),
      el("a", { class: "mono", href: `/channel/listings/${encodeURIComponent(listing.channel_account_key)}/${encodeURIComponent(listing.supersedes_listing_key)}`,
        text: listing.supersedes_listing_key }),
      document.createTextNode("（外部删除后重新发布会新建 listing_key，不覆盖旧记录）"),
    ]));
  }
}

export async function initListingPage() {
  const root = document.getElementById("channel-listing");
  if (!root) return;
  const accountKey = root.dataset.accountKey;
  const listingKey = root.dataset.listingKey;
  if (!isOpaqueToken(accountKey) || !isOpaqueToken(listingKey)) return;
  const alertNode = document.getElementById("listing-alert");
  const caps = {
    canWrite: readMeta("app-can-write") === "1",
    canPublish: readMeta("app-can-publish") === "1",
    canSync: true,
    isAdmin: readMeta("app-role") === "admin",
  };
  let data = null;
  let loading = false;
  const descriptionBackfill = { loading: false, preview: null, parentId: "", idempotencyKey: "", uncertain: false, message: "", error: "" };
  const live = document.getElementById("listing-live-status");
  const retryBtn = document.getElementById("listing-query-retry");

  function renderSubmissionGroups(groups) {
    const host = document.getElementById("listing-submissions");
    clearNode(host);
    const title = el("h3", { class: "block-title", text: "提交与任务" });
    host.append(title);
    const list = Array.isArray(groups) ? groups : [];
    if (list.length === 0) {
      host.append(el("p", { class: "state-line muted", text: "暂无提交记录。" }));
      return;
    }
    const descriptionSubmissions = list.map((group) => group && group.submission)
      .filter((sub) => sub && trackedJobRole(sub) === "description");
    for (const group of list) {
      const sub = group.submission || {};
      const isDescription = trackedJobRole(sub) === "description";
      const latestDescription = isDescription
        ? latestDescriptionStep(descriptionSubmissions.filter((item) =>
          descriptionSourceOf(item.submission_id) === descriptionSourceOf(sub.submission_id)))
        : null;
      const isHistoricalDescription = Boolean(latestDescription
        && latestDescription.submission_id !== sub.submission_id);
      const jobs = Array.isArray(group.jobs) ? group.jobs : [];
      const latestAttempt = sub.latest_attempt;
      const describeAttempt = (label, attempt) => {
        if (!attempt || typeof attempt !== "object" || Array.isArray(attempt)) return null;
        const parts = [];
        if (Number.isInteger(attempt.http_status) && attempt.http_status >= 100 && attempt.http_status <= 599) {
          parts.push(`HTTP ${attempt.http_status}`);
        }
        for (const [name, value] of [["开始", attempt.started_at], ["结束", attempt.finished_at]]) {
          if (typeof value === "string" && Number.isFinite(Date.parse(value))) parts.push(`${name} ${formatDateTime(value)}`);
        }
        const codes = [attempt.error_code,
          ...(Array.isArray(attempt.cause_codes) ? attempt.cause_codes.slice(0, 8) : [])]
          .filter((code) => typeof code === "string" && /^[A-Za-z0-9_.-]{1,160}$/.test(code));
        if (codes.length) parts.push(`错误代码 ${codes.join("、")}`);
        if (typeof attempt.uncertain_reason === "string" && attempt.uncertain_reason.length <= 200) {
          parts.push(`待确认原因 ${attempt.uncertain_reason}`);
        }
        return parts.length ? `${label}：${parts.join(" · ")}` : null;
      };
      const attemptDetails = [describeAttempt("最近尝试", latestAttempt)];
      const latestSendAttempt = sub.latest_send_attempt;
      if (latestSendAttempt && (!latestAttempt || latestAttempt.kind !== "send")) {
        attemptDetails.push(describeAttempt("最近 SEND", latestSendAttempt));
      }
      const validationDetails = [
        ...attemptValidationDetails(latestAttempt),
        ...(latestSendAttempt && (!latestAttempt || latestAttempt.kind !== "send")
          ? attemptValidationDetails(latestSendAttempt) : []),
      ];
      const box = el("div", { class: "submission-card", "data-id": sub.submission_id,
        id: isOpaqueToken(sub.submission_id) ? `listing-submission-${sub.submission_id}` : null }, [
        el("div", { class: "submission-head" }, [
          el("span", { class: "mono", text: sub.submission_id }),
          chip(submissionStatusZh(sub.status), submissionTone(sub.status)),
          el("span", { class: "muted", text: `${operationZh(sub.operation)} · ${formatDateTime(sub.updated_at || sub.created_at)}` }),
        ]),
        sub.status === "blocked" && sub.blocked_reason
          ? el("p", { class: "hint muted", text: `阻断原因：${sub.blocked_reason}` })
          : null,
        isHistoricalDescription
          ? el("p", { class: "hint muted", text: "历史描述补写记录；已有更新任务，请处理最新记录。" })
          : null,
        sub.needs_review_reason
          ? el("p", { class: "hint muted", text: `复核说明：${sub.needs_review_reason}` })
          : null,
        ...attemptDetails.filter(Boolean).map((detail) => el("p", { class: "hint muted", text: detail })),
        ...validationDetails.map((detail) => el("p", { class: "hint muted", text: detail })),
        sub.status === "unknown"
          ? el("p", { class: "hint muted", text: "结果未知：系统不会自动重发，请先发起只读对账确认渠道是否存在该 Listing。" })
          : null,
        sub.status === "needs_review"
          ? el("p", { class: "hint muted", text: "允许动作：人工在渠道后台核对目标状态后决定后续；本系统不会自动重发。" })
          : null,
        jobs.length
          ? el("div", { class: "sub-row-job" }, jobs.map((job) =>
              el("span", { class: "job-inline" }, [
                chip(jobStatusZh(job.status), jobTone(job.status)),
                el("span", { class: "muted mono", text: `${job.job_id} · ${formatDateTime(job.updated_at)}` }),
              ])))
          : null,
      ]);
      const actionRow = el("div", { class: "submission-actions" });
      const submissionActions = submissionActionsFor(sub.status, caps, sub)
        .filter((act) => !(isDescription && act.action === "resubmit"));
      for (const act of submissionActions) {
        actionRow.append(button(act.label, "", () => runSubmissionAction(sub, act, actionRow)));
      }
      if (isDescription && !isHistoricalDescription && caps.canPublish
          && latestDescription && latestDescription.submission_id === sub.submission_id
          && ["failed", "canceled"].includes(sub.status)) {
        actionRow.append(el("a", { class: "button button-ghost", href: "#listing-description-state",
          text: "预览并补齐描述" }));
      }
      if (actionRow.childNodes.length > 0) box.append(actionRow);
      host.append(box);
    }
  }

  async function runSubmissionAction(sub, act, host) {
    clearAlert(alertNode);
    const run = async (reason) => {
      host.replaceChildren(button("处理中…", "", null));
      try {
        await enqueueWrite(act.action, () =>
          apiFetch(CHANNEL_API.submissionAction(sub.submission_id),
            { method: "POST", body: act.needsReason ? { action: act.action, reason } : { action: act.action } }));
        liveStatus(live, "已提交操作，正在刷新…");
        await load({ keepQuery: true });
      } catch (err) {
        alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
      } finally {
        clearLiveStatus(live);
        renderSubmissionGroups(data.submissionGroups);
      }
    };
    if (act.needsReason) {
      const input = el("input", { type: "text", class: "reason-input", "aria-label": "原因（必填）",
        placeholder: "原因（必填）", maxlength: 500 });
      const okBtn = button("确认", "", () => {
        const reason = input.value.trim();
        if (!reason) { input.focus(); return; }
        run(reason);
      });
      host.replaceChildren(input, okBtn);
      input.focus();
    } else {
      await run("");
    }
  }

  async function load({ keepQuery = false } = {}) {
    if (loading) return;
    loading = true;
    retryBtn.disabled = true;
    clearAlert(alertNode);
    if (!keepQuery) {
      liveStatus(live, "正在载入 Listing 并执行一次渠道实时查询…");
    }
    try {
      data = await loadListingData(accountKey, listingKey);
      renderListingIdentity(data.listing || {});
      renderListingQuery(data.query);
      renderListingPlanInfo(data.plan || null, data.listing || {});
      renderMembers(data.listing ? data.listing.members : []);
      data.submissionGroups = Array.isArray(data.submissions) ? data.submissions : [];
      renderSubmissionGroups(data.submissionGroups);
      const anchor = typeof window !== "undefined" ? window.location.hash.slice(1) : "";
      const anchorTarget = anchor && document.getElementById(anchor);
      if (anchorTarget && typeof anchorTarget.scrollIntoView === "function") {
        anchorTarget.scrollIntoView({ block: "center" });
      }
      renderListingDescriptionState(data.listing || {}, data.plan || null, data.submissionGroups, {
        canPublish: caps.canPublish,
        onPreviewBackfill: handleDescriptionBackfill,
        backfill: descriptionBackfill,
      });
      clearLiveStatus(live);
    } catch (err) {
      alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
      liveStatus(live, "Listing 数据加载失败。");
    } finally {
      loading = false;
      retryBtn.disabled = false;
    }
  }

  async function handleDescriptionBackfill(parent, confirm = false) {
    if (!caps.canPublish || !parent || !isOpaqueToken(parent.submission_id) || descriptionBackfill.loading) return;
    descriptionBackfill.loading = true;
    descriptionBackfill.error = "";
    descriptionBackfill.message = "";
    if (data && data.listing) renderListingDescriptionState(data.listing, data.plan, data.submissionGroups, {
      canPublish: caps.canPublish, onPreviewBackfill: handleDescriptionBackfill, backfill: descriptionBackfill,
    });
    try {
      if (!confirm) {
        const response = await apiFetch(CHANNEL_API.descriptionPreview(parent.submission_id));
        const preview = requireObject(response, "描述补写预览");
        const current = data && data.listing ? data.listing.external_listing_id : "";
        if (typeof preview.plain_text !== "string" || !SHA256_RE.test(preview.description_sha256 || "")
            || !preview.external_listing_id || (current && preview.external_listing_id !== current)) {
          throw new Error("描述预览与当前 Listing 不匹配，请刷新后重试。");
        }
        descriptionBackfill.preview = preview;
        descriptionBackfill.parentId = parent.submission_id;
        descriptionBackfill.idempotencyKey = newOpaqueId();
      } else {
        const preview = descriptionBackfill.preview;
        if (!preview || descriptionBackfill.parentId !== parent.submission_id
            || !SHA256_RE.test(preview.description_sha256 || "")
            || !isOpaqueToken(descriptionBackfill.idempotencyKey)) {
          throw new Error("描述预览已失效，请重新预览。");
        }
        const response = await apiFetch(CHANNEL_API.descriptionBackfill(parent.submission_id), {
          method: "POST", idempotency: descriptionBackfill.idempotencyKey,
          body: { expected_description_sha256: preview.description_sha256 },
        });
        const result = requireObject(response, "描述补写");
        if (!result.submission || !result.job || typeof result.job.job_id !== "string") throw new Error(LOAD_FALLBACK_TEXT);
        if (data) {
          data.submissionGroups = Array.isArray(data.submissionGroups) ? data.submissionGroups : [];
          data.submissionGroups.unshift({ submission: result.submission, jobs: [result.job] });
          renderSubmissionGroups(data.submissionGroups);
        }
        descriptionBackfill.preview = null;
        descriptionBackfill.parentId = "";
        descriptionBackfill.idempotencyKey = "";
        descriptionBackfill.message = "描述补写任务已创建；商品不会重复发布。任务状态将在下方提交记录中显示。";
        await load({ keepQuery: true });
      }
    } catch (err) {
      if (confirm) {
        descriptionBackfill.uncertain = true;
        descriptionBackfill.message = "补写请求结果待核对，请刷新并查看该任务状态；确认前不会再次发送。";
      } else {
        descriptionBackfill.error = err && err.message ? err.message : LOAD_FALLBACK_TEXT;
      }
    } finally {
      descriptionBackfill.loading = false;
      if (data && data.listing) renderListingDescriptionState(data.listing, data.plan, data.submissionGroups, {
        canPublish: caps.canPublish,
        onPreviewBackfill: handleDescriptionBackfill,
        backfill: descriptionBackfill,
      });
    }
  }

  function renderMembers(members) {
    const host = document.getElementById("listing-members-body");
    clearNode(host);
    const list = Array.isArray(members) ? members : [];
    if (list.length === 0) {
      host.append(el("tr", {}, [el("td", { colspan: "5", class: "muted", text: "无成员记录。" })]));
      return;
    }
    for (const member of list) {
      host.append(el("tr", {}, [
        el("td", { class: "mono muted", text: member.member_key || "" }),
        el("td", { class: "mono", text: member.internal_sku || "" }),
        el("td", { class: "muted", text: member.variant_key || "" }),
        el("td", { class: "mono muted", text: member.seller_sku || "—" }),
        el("td", { class: "mono muted", text: member.external_variant_id || "—" }),
      ]));
    }
  }

  retryBtn.addEventListener("click", () => load({ keepQuery: false }));
  await load();
}

/* ---------------------------------------------------------------------------
 * Listing Plan 向导页
 * ------------------------------------------------------------------------- */

//: 向导步骤固定标题（严格顺序：发布目标 → 发布内容 → 售价与库存 → 检查并确认）。
export const WIZARD_STEPS = Object.freeze([
  { step: 1, title: "发布目标" },
  { step: 2, title: "发布内容" },
  { step: 3, title: "售价与库存" },
  { step: 4, title: "检查并确认" },
]);

/** 商品工作区（S4 media-workspace）→ 可发布 SKU 选项。 */
export function skuOptionsOf(workspace) {
  const out = [];
  const styles = (workspace && Array.isArray(workspace.styles)) ? workspace.styles : [];
  for (const style of styles) {
    if (style.status && style.status !== "active") continue;
    for (const variant of Array.isArray(style.variants) ? style.variants : []) {
      if (!variant.internal_sku) continue;
      if (variant.status && variant.status !== "active") continue;
      out.push({
        variant_id: variant.variant_id,
        variant_key: variant.variant_key,
        style_name: style.name || style.style_key || "",
        style_key: style.style_key,
        dimensions: variant.dimensions || {},
        thumbnail_sha256: variant.thumbnail_sha256
          || "",
        internal_sku: variant.internal_sku,
      });
    }
  }
  return out;
}

/** SKU 选项 → 规格文本（样式名 + 维度值；无则回落 variant_key）。 */
export function skuLabelText(option) {
  if (!option) return "";
  const dims = option.dimensions && typeof option.dimensions === "object"
    ? Object.keys(option.dimensions)
        .filter((k) => option.dimensions[k] != null && option.dimensions[k] !== "")
        .sort()
        .map((k) => String(option.dimensions[k]))
    : [];
  const parts = [option.style_name || option.style_key, ...dims].filter(Boolean);
  return parts.length > 0 ? parts.join(" · ") : option.variant_key || option.internal_sku;
}

async function initPlanPage() {
  const root = document.getElementById("listing-plan");
  if (!root) return;
  //: 页面默认正文为“正在载入计划…”（见模板）。新建/恢复/守卫提前结束/异常都必须
  //: 在初始化结束后隐藏它，避免真实页面载入完成后仍残留加载提示。
  const live = document.getElementById("plan-live-status");
  const mode = root.dataset.planMode || "new";
  const planId = root.dataset.planId || "";
  const workDraftId = root.dataset.workDraftId || "";
  const preselectAccount = root.dataset.preselectAccount || "";
  const preselectProduct = root.dataset.preselectProduct || "";
  if (mode === "resume" && !isOpaqueToken(planId)) { clearLiveStatus(live); return; }
  if (mode === "new" && preselectAccount && !isOpaqueToken(preselectAccount)) { clearLiveStatus(live); return; }

  const caps = {
    canWrite: readMeta("app-can-write") === "1",
    canPublish: readMeta("app-can-publish") === "1",
    canSync: true,
    isAdmin: readMeta("app-role") === "admin",
  };
  const alertNode = document.getElementById("plan-alert");
  const noticeNode = document.getElementById("plan-notice");
  const wizard = document.getElementById("plan-wizard");
  const readonlyReview = document.getElementById("plan-readonly-review");

  //: 页面状态（计划草稿字段只来自用户决定 + 服务端计划视图）
  const state = {
    mode, planId, workDraftId,
    workDraftVersion: null,
    workDraftSnapshot: null,
    planView: null,            // ListingPlan.to_public（服务端权威）
    account: null,             // 账号行（总览）
    accounts: [],
    targetAccountKey: "",      // 新建计划目标账号（与恢复计划保持同一字段）
    accountCheckReady: false,
    accountCheckLoading: false,
    publishContextReady: false,
    publishContextLoading: false,
    publishContextFailed: false,
    productLoading: false,
    contentEditVersion: 0,
    priceSaveErrors: {},
    priceSaveNotice: "",
    listingCopy: { status: "idle", request: 0, context: "", autoAttemptContext: "", error: "",
      suggestion: null, warnings: [], manuallyEdited: false, inputDisabledSnapshot: null },
    pendingGridRestore: false,
    sizeGuidanceCreateKey: "",
    sizeGuidancePendingBody: "",
    sizeGuidanceInFlight: false,
    accountData: null,         // GET account 视图（含 products；仅账号已有记录聚合）
    catalogItems: [],          // 全局商品目录选项（新建计划商品下拉来源）
    publishContext: null,
    publishingSourceId: "",
    publishingSourceExplicit: false,
    historicalPrefill: null,
    productDraftBaseline: null,
    workspace: null,           // S4 media-workspace
    parisMeasurements: null,
    parisMeasurementsStatus: "idle",
    parisMeasurementsError: "",
    parisMeasurementGuide: "",
    heroes: [],                // S4 hero-versions
    packagings: [],             // 当前商品的活动销售包装配置
    packagingId: null,
    packagingVersion: null,
    packagingKind: null,
    packagingUnits: null,
    packagingOriginalAttributes: null,
    packagingUnavailable: false,
    options: [],               // skuOptionsOf(workspace)
    selected: [],              // {internal_sku, variant_key, variant_id, price, qty, units}
    modeValue: "one_listing_with_variations",
    heroRef: "",
    category: null,            // {category_id, name}
    parisClassification: null, // {category_id, name, path} concrete Paris category
    parisCategories: [],
    parisCategoriesStatus: "idle",
    parisCategoriesError: "",
    parisCategoriesRetrievedAt: "",
    parisProductSchema: [],
    parisVariantSchema: [],
    parisVariantStatus: "idle",
    parisVariantError: "",
    parisVariantSelectionInitialized: false,
    parisDescriptionAttributeId: "",
    parisPricing: { status: "idle", stores: [], priceTypes: [], storePriceId: "", priceTypeId: "",
      selectedStorePriceIds: [], siteSelectionInitialized: false, samePrice: true, priceOverrides: {}, error: "",
      eligibilityCategoryId: "", eligibleChannelIds: [], eligibleStoreIds: [], loadingCategoryId: "", loadingPromise: null },
    categorySearchBusy: false,
    categorySearchTermSuggestionBusy: false,
    categoryRecommendationBusy: false,
    parisRecoveryCategoryPicker: false,
    categoryRecommendationId: "",
    categoryRecommendationConfirmedId: "",
    categoryRecommendationAiTerms: [],
    categorySchema: [],        // {attribute_id, required, allow_variations, domain}
    sizeGrids: { context: "", status: "idle", grids: [], required: false, error: "" },
    originalSizeGridId: "",   // 已保存计划中的尺码表，仅此旧引用可在本地停用后保留
    loadedCategoryId: "",      // 已成功载入官方 Schema 的类目 ID（恢复草稿/重选判定）
    schemaLoadingFor: "",      // 正在请求 Schema 的类目 ID（防并发重复请求）
    attributes: {},            // {attribute_id: value}（商品级；与变体维度互斥）
    attributeSources: {},      // {attribute_id: 来源 token（商品库/默认品牌/…）}
    autoAttributes: new Set(), // 本次自动预填的属性 id（人工值不在此集合）
    optionalAi: { status: "idle", context: "", request: 0, attempted: false, error: "", variantAttributes: {}, unfilledVariant: {},
      defaultedVariantAttributes: {},
      reviewRequiredAttributes: [], reviewRequiredVariantAttributes: {}, promptRevision: "", unappliedVariant: [] },
    attributeEvidence: { status: "idle", mode: "", context: "", request: 0, previewId: "", claims: [], excludedCount: 0, selected: {}, error: "", imageCount: 0, visualStatus: "", visualReason: "", heroVersionId: "" },
    attributeAnalysisBusy: false,
    modelCleared: false,       // 用户是否显式清空 MODEL（区别于“从未填写”的自动默认）
    variationAttributes: {},   // S7-01x：{internal_sku → attribute_id → 西语值}（每 SKU）
    variationAttributeSources: {},
    variationDims: [],         // S7-01x：已选变体维度 attribute_id（全成员一致，官方顺序）
    variationSelectionInitialized: false,
    variationAttributeCache: null,
    title: "",
    description: "",
    packagingCopyIssues: [],
    step: 1,
    inFlight: false,
    confirmed: false,     // 已确认（幂等终态）：禁二次确认、禁继续编辑/导航
    mediaPrep: null,      // 渠道图片准备安全状态（服务端 GET / prepare 响应权威）
    mediaBusy: false,     // prepare 运行中：按钮禁用并明示“正在上传渠道图片”
    recoveryApplying: false,
    localRecoveryRestored: false,
    workDraftSaving: false,
  };
  state.workDraftId = root.dataset.workDraftId || "";
  state.workDraftLinked = false;
  state.workDraftCreateKey = root.dataset.workDraftKey || "";

  let memberSelectionInitialized = false;
  const recoveryActor = readMeta("app-actor").trim();
  let recoveryTimer = null;
  let recoveryAttemptedFor = "";
  let recoveryStorageKey = "";
  let recoveryPointerKey = "";
  let recoveryStatusNode = null;
  let recoveryCleared = false;
  let recoveryStaleBlocked = false;
  let recoveryRestoreSettled = false;
  let workDraftTimer = null;
  let workDraftPendingSnapshot = null;
  let workDraftRetry = null;
  let workDraftFlushPromise = null;
  let workDraftSaveError = false;
  let optionalAttributePollTimer = null;
  let optionalAttributePollResolve = null;
  const OPTIONAL_ATTRIBUTE_TASK_STORAGE_PREFIX = "commerce-ops:optional-attribute-task:v1:";

  function optionalAttributeTaskIdentity() {
    return {
      actor: recoveryActor,
      channel_account_key: state.targetAccountKey || "",
      product_key: state.targetProductKey || "",
      source_revision_id: state.targetRevision || "",
      category_id: state.category?.category_id || "",
      paris_category_id: isParisTarget() ? state.parisClassification?.category_id || "" : "",
      hero_version_id: state.heroRef || "",
    };
  }

  function readOptionalAttributeTasks() {
    const tasks = [];
    try {
      for (let index = 0; index < sessionStorage.length; index += 1) {
        const key = sessionStorage.key(index);
        if (!key?.startsWith(OPTIONAL_ATTRIBUTE_TASK_STORAGE_PREFIX)) continue;
        const value = JSON.parse(sessionStorage.getItem(key) || "null");
        if (value && value.version === 1 && typeof value.request_key === "string"
            && value.request_body && typeof value.request_body === "object"
            && value.context && typeof value.context === "object") tasks.push({ key, ...value });
      }
    } catch { /* Private browsing may disable session storage. */ }
    return tasks;
  }

  function saveOptionalAttributeTask(task) {
    try {
      const key = task.key || `${OPTIONAL_ATTRIBUTE_TASK_STORAGE_PREFIX}${encodeURIComponent(task.context.actor)}:${task.request_key}`;
      sessionStorage.setItem(key, JSON.stringify({ version: 1, request_key: task.request_key,
        request_body: task.request_body, context: task.context, task_id: task.task_id || "",
        status: task.status || "submitting", deadline_at: task.deadline_at || "",
        updated_at: new Date().toISOString(), error: task.error || "" }));
      return key;
    } catch {
      return "";
    }
  }

  function cancelOptionalAttributePoll() {
    if (optionalAttributePollTimer) clearTimeout(optionalAttributePollTimer);
    optionalAttributePollTimer = null;
    if (optionalAttributePollResolve) optionalAttributePollResolve(false);
    optionalAttributePollResolve = null;
  }

  function setRecoveryStatus(message, { clearable = false } = {}) {
    if (!recoveryStatusNode) {
      recoveryStatusNode = document.createElement("div");
      recoveryStatusNode.className = "hint";
      recoveryStatusNode.setAttribute("role", "status");
      recoveryStatusNode.hidden = true;
      noticeNode?.insertAdjacentElement("afterend", recoveryStatusNode);
    }
    clearNode(recoveryStatusNode);
    recoveryStatusNode.hidden = !message;
    if (!message) return;
    recoveryStatusNode.append(document.createTextNode(message));
    if (clearable) {
      const clearButton = el("button", { type: "button", class: "button button-secondary", text: "清除此浏览器草稿" });
      clearButton.addEventListener("click", () => clearPublishRecovery(true));
      recoveryStatusNode.append(document.createTextNode(" "), clearButton);
    }
  }

  function readRecoveryTarget(productKey = preselectProduct) {
    const key = publishRecoveryTargetKey(recoveryActor, productKey);
    if (!key) return null;
    try {
      const raw = localStorage.getItem(key);
      if (!raw) return null;
      const value = JSON.parse(raw);
      return value && value.version === PUBLISH_RECOVERY_VERSION
        && typeof value.accountKey === "string" && typeof value.packagingId === "string"
        && typeof value.revisionId === "string" ? value : null;
    } catch {
      setRecoveryStatus("浏览器本地草稿索引不可用；本次不会恢复旧内容。");
      return null;
    }
  }

  function recoverySnapshot() {
    return sanitizePublishRecoverySnapshot({
      version: PUBLISH_RECOVERY_VERSION,
      accountKey: state.targetAccountKey, productKey: state.targetProductKey,
      packagingId: state.packagingId || "", packagingVersion: state.packagingVersion,
      revisionId: state.targetRevision, category: state.category,
      parisClassification: state.parisClassification, selected: state.selected,
      heroRef: state.heroRef, parisDescriptionAttributeId: state.parisDescriptionAttributeId,
      parisPricing: state.parisPricing,
      reviewRequiredAttributes: state.optionalAi.reviewRequiredAttributes,
      reviewRequiredVariantAttributes: state.optionalAi.reviewRequiredVariantAttributes,
      modeValue: state.modeValue, categoryAttributes: state.attributes, attributeSources: state.attributeSources,
      variationAttributes: state.variationAttributes, variationAttributeSources: state.variationAttributeSources,
      variationDims: state.variationDims, title: $("plan-title-input")?.value ?? state.title,
      description: $("plan-description-input")?.value ?? state.description,
      listingCopySuggestion: state.listingCopy.suggestion, step: state.step,
      modelCleared: state.modelCleared,
      aiTaskIds: { optional_attributes: state.optionalAi.taskId || "" },
    });
  }

  function workDraftCreateKey() {
    if (isOpaqueToken(state.workDraftCreateKey)) return state.workDraftCreateKey;
    throw new Error("当前页面缺少草稿创建凭据，请从“新建计划”重新进入。");
  }

  function initialWorkDraftSnapshot() {
    return sanitizePublishRecoverySnapshot({ version: PUBLISH_RECOVERY_VERSION,
      accountKey: state.targetAccountKey, productKey: state.targetProductKey,
      revisionId: state.targetRevision || "", step: 1 });
  }

  async function flushWorkDraft() {
    if (workDraftFlushPromise) return workDraftFlushPromise;
    workDraftFlushPromise = (async () => {
      while (workDraftRetry || workDraftPendingSnapshot) {
        const retry = workDraftRetry;
        const snapshot = retry?.snapshot || workDraftPendingSnapshot;
        if (!retry) workDraftPendingSnapshot = null;
        state.workDraftSaving = true;
        try {
          let payload;
          if (!state.workDraftId) {
            const key = workDraftCreateKey();
            const initialSnapshot = initialWorkDraftSnapshot();
            payload = await apiFetch(CHANNEL_API.planDrafts(), { method: "POST", idempotency: key,
              body: { account_key: state.targetAccountKey, product_key: state.targetProductKey, snapshot: initialSnapshot } });
            if (JSON.stringify(snapshot) !== JSON.stringify(initialSnapshot) && !workDraftPendingSnapshot) {
              workDraftPendingSnapshot = snapshot;
            }
          } else {
            const operation = retry || { snapshot, expectedVersion: state.workDraftVersion, key: newOpaqueId() };
            if (!retry) workDraftRetry = operation;
            payload = await apiFetch(CHANNEL_API.planDraft(state.workDraftId), { method: "PATCH",
              idempotency: operation.key,
              body: { expected_version: operation.expectedVersion, snapshot: operation.snapshot } });
            workDraftRetry = null;
          }
          const data = requireObject(payload, "服务端填写草稿");
          const draft = data.draft;
          if (!draft || !isOpaqueToken(draft.draft_id) || !Number.isInteger(draft.version)
              || draft.account_key !== state.targetAccountKey || draft.product_key !== state.targetProductKey) {
            throw new Error("服务端填写草稿响应与当前发布目标不匹配。");
          }
          state.workDraftId = draft.draft_id;
          state.workDraftVersion = draft.version;
          state.workDraftSnapshot = draft.snapshot;
          state.workDraftSaveError = false;
          state.workDraftLinked = draft.status === "linked";
          fillText("plan-status", "填写草稿 · 已保存到服务端");
          fillText("plan-updated", formatDateTime(draft.updated_at));
          const url = new URL(window.location.href);
          url.searchParams.delete("draft_key");
          url.searchParams.set("draft_id", state.workDraftId);
          history.replaceState(null, "", `${url.pathname}${url.search}`);
          setRecoveryStatus("填写内容已保存到服务端，可关闭页面后从固定草稿链接继续。", { clearable: false });
        } catch (err) {
          if (!workDraftPendingSnapshot) workDraftPendingSnapshot = snapshot;
          workDraftSaveError = true;
          const localFallback = saveLocalRecoveryFallback(snapshot);
          setRecoveryStatus(localFallback
            ? "服务端草稿尚未保存；填写内容已保留在此浏览器，可继续编辑并重试。"
            : "服务端草稿尚未保存；当前填写内容仍在页面内，请保持页面打开并重试。", { clearable: false });
          throw err;
        } finally {
          state.workDraftSaving = false;
        }
      }
      return true;
    })();
    try { return await workDraftFlushPromise; }
    finally { workDraftFlushPromise = null; }
  }

  function queueWorkDraftSave(snapshot = recoverySnapshot()) {
    if (!recoveryActor || !state.targetAccountKey || !state.targetProductKey || state.confirmed
        || (state.planView && state.planView.status !== "draft")) return false;
    workDraftPendingSnapshot = snapshot;
    if (workDraftTimer) clearTimeout(workDraftTimer);
    workDraftTimer = setTimeout(() => {
      workDraftTimer = null;
      void flushWorkDraft().catch((err) => alertError(alertNode, err instanceof Error ? err.message : "服务端草稿保存失败，请重试。"));
    }, 500);
    return true;
  }

  function saveLocalRecoveryFallback(snapshot) {
    const safe = sanitizePublishRecoverySnapshot(snapshot);
    if (!safe || !recoveryActor || !safe.accountKey || !safe.productKey || !safe.revisionId) return false;
    const key = publishRecoveryStorageKey({ actor: recoveryActor, accountKey: safe.accountKey,
      productKey: safe.productKey, packagingId: safe.packagingId || "", revisionId: safe.revisionId });
    const pointer = publishRecoveryTargetKey(recoveryActor, safe.productKey);
    try {
      localStorage.setItem(key, JSON.stringify(safe));
      localStorage.setItem(pointer, JSON.stringify({ version: PUBLISH_RECOVERY_VERSION,
        accountKey: safe.accountKey, packagingId: safe.packagingId || "", revisionId: safe.revisionId }));
      recoveryStorageKey = key;
      recoveryPointerKey = pointer;
      return true;
    } catch { return false; }
  }

  function persistPublishRecovery() {
    if (!recoveryRestoreSettled || !caps.canWrite || !state.productLoaded || !state.accountCheckReady
        || (state.planView && state.planView.status !== "draft") || state.confirmed
        || state.recoveryApplying || recoveryCleared || recoveryStaleBlocked
        || !recoveryActor || !state.targetAccountKey || !state.targetProductKey) return false;
    const snapshot = recoverySnapshot();
    saveLocalRecoveryFallback(snapshot);
    return queueWorkDraftSave(snapshot);
  }

  function schedulePublishRecovery(userEdit = false, immediate = false) {
    if (state.recoveryApplying) return;
    if (userEdit) { recoveryCleared = false; recoveryStaleBlocked = false; }
    if (recoveryCleared || recoveryStaleBlocked) return;
    if (recoveryTimer) clearTimeout(recoveryTimer);
    if (immediate) {
      recoveryTimer = null;
      persistPublishRecovery();
      return;
    }
    recoveryTimer = setTimeout(() => { recoveryTimer = null; persistPublishRecovery(); }, 350);
  }

  function clearPublishRecovery(showStatus = false) {
    if (recoveryTimer) clearTimeout(recoveryTimer);
    recoveryTimer = null;
    recoveryCleared = true;
    const pointer = recoveryPointerKey || publishRecoveryTargetKey(recoveryActor, state.targetProductKey || preselectProduct);
    const key = recoveryStorageKey || publishRecoveryStorageKey({ actor: recoveryActor, accountKey: state.targetAccountKey,
      productKey: state.targetProductKey, packagingId: state.packagingId || "", revisionId: state.targetRevision });
    try {
      if (key) localStorage.removeItem(key);
      if (pointer) localStorage.removeItem(pointer);
    } catch { /* Storage may be disabled; the server save remains authoritative. */ }
    recoveryStorageKey = "";
    recoveryPointerKey = "";
    if (showStatus) setRecoveryStatus("已清除此浏览器本地草稿。", { clearable: false });
    else setRecoveryStatus("");
  }

  async function restorePublishRecovery() {
    if ((!state.planView && state.mode !== "new") || !caps.canWrite
        || (state.planView && state.planView.status !== "draft") || state.confirmed
        || !recoveryActor || !state.productLoaded || !state.accountCheckReady || !state.targetAccountKey
        || !state.targetProductKey) return false;
    const serverSnapshot = state.workDraftSnapshot;
    const pointerKey = publishRecoveryTargetKey(recoveryActor, state.targetProductKey);
    const pointer = serverSnapshot ? { accountKey: state.targetAccountKey, packagingId: serverSnapshot.packagingId || "",
      revisionId: serverSnapshot.revisionId || "" } : readRecoveryTarget(state.targetProductKey);
    if (!pointer || pointer.accountKey !== state.targetAccountKey) return false;
    if (pointer.revisionId !== state.targetRevision) {
      recoveryStaleBlocked = true;
      recoveryPointerKey = pointerKey;
      recoveryStorageKey = publishRecoveryStorageKey({ actor: recoveryActor, accountKey: state.targetAccountKey,
        productKey: state.targetProductKey, packagingId: pointer.packagingId || "", revisionId: pointer.revisionId });
      setRecoveryStatus("商品版本已变化，旧浏览器草稿已保留但未恢复。请重新核对当前商品内容。", { clearable: true });
      return false;
    }
    const key = state.workDraftId || publishRecoveryStorageKey({ actor: recoveryActor, accountKey: state.targetAccountKey,
      productKey: state.targetProductKey, packagingId: pointer.packagingId || "", revisionId: pointer.revisionId });
    if (!key || recoveryAttemptedFor === key) return false;
    recoveryAttemptedFor = key;
    let saved;
    try {
      if (serverSnapshot) saved = sanitizePublishRecoverySnapshot(serverSnapshot);
      else {
        const raw = localStorage.getItem(key);
        if (!raw) return false;
        saved = sanitizePublishRecoverySnapshot(JSON.parse(raw));
      }
    } catch {
      setRecoveryStatus("浏览器本地草稿损坏，未恢复任何内容。", { clearable: true });
      recoveryStorageKey = key; recoveryPointerKey = pointerKey;
      return false;
    }
    if (!saved || saved.version !== PUBLISH_RECOVERY_VERSION || saved.accountKey !== state.targetAccountKey
        || saved.productKey !== state.targetProductKey) {
      setRecoveryStatus("浏览器本地草稿身份不匹配，未恢复任何内容。", { clearable: true });
      recoveryStorageKey = key; recoveryPointerKey = pointerKey;
      return false;
    }
    if (saved.revisionId !== state.targetRevision) {
      setRecoveryStatus("商品版本已变化，旧浏览器草稿未恢复。请重新核对当前商品内容。", { clearable: true });
      recoveryStorageKey = key; recoveryPointerKey = pointerKey;
      return false;
    }
    const packaging = state.packagings.find((item) => item.packaging_id === saved.packagingId
      && item.version === saved.packagingVersion);
    if (saved.packagingId && !packaging) {
      setRecoveryStatus("销售包装已更新或停用，旧浏览器草稿未恢复。", { clearable: true });
      recoveryStorageKey = key; recoveryPointerKey = pointerKey;
      return false;
    }
    if (isParisTarget()) {
      const savedSites = saved.parisPricing.selectedStorePriceIds.length
        ? saved.parisPricing.selectedStorePriceIds : (saved.parisPricing.storePriceId ? [saved.parisPricing.storePriceId] : []);
      state.parisPricing = { ...state.parisPricing, storePriceId: saved.parisPricing.storePriceId,
        priceTypeId: saved.parisPricing.priceTypeId, selectedStorePriceIds: savedSites,
        siteSelectionInitialized: saved.parisPricing.siteSelectionInitialized,
        samePrice: saved.parisPricing.samePrice, priceOverrides: saved.parisPricing.priceOverrides };
      if (state.parisPricing.status !== "success") await loadParisPricingOptions();
    }
    recoveryStorageKey = key;
    recoveryPointerKey = pointerKey;
    state.recoveryApplying = true;
    try {
      if (packaging) applyPackagingSelection(packaging);
      const availableSkus = new Set(state.options.map((item) => item.internal_sku));
      if (isFixedBundle()) {
        const savedMember = saved.selected.find((member) => member.sale_identity === state.selected[0]?.sale_identity);
        if (savedMember) state.selected = [{ ...state.selected[0], price: savedMember.price,
          qty: savedMember.qty || "1", units: String(state.packagingUnits || savedMember.units || "1"),
          seller_sku: savedMember.seller_sku }];
      } else {
        state.selected = saved.selected.filter((member) => availableSkus.has(member.internal_sku));
      }
      state.modeValue = isFixedBundle() ? "one_listing_per_sku" : saved.modeValue;
      ensureContentPainted();
      if (!isFixedBundle()) {
        const selectedSkus = new Set(state.selected.map((member) => member.internal_sku));
        for (const input of document.querySelectorAll(".member-check")) {
          input.checked = selectedSkus.has(input.value);
        }
      }
      if (saved.heroRef && !isFixedBundle()) {
        const hero = state.heroes.find((item) => item.hero_version_id === saved.heroRef && item.status === "ready");
        const packageHero = packaging?.hero_version_id || "";
        if (hero && (!packageHero || packageHero === saved.heroRef)) state.heroRef = saved.heroRef;
      }
      if (saved.category?.category_id && isOpaqueToken(saved.category.category_id)) {
        await selectCategory(saved.category);
        if (state.loadedCategoryId !== saved.category.category_id) throw new Error("当前官方类目结构未能确认");
        if (saved.parisClassification?.category_id && isParisTarget()) {
          if (!state.parisCategories.some((item) => item.category_id === saved.parisClassification.category_id && item.is_selectable === true)) {
            throw new Error("当前 Paris 叶子类目不可用");
          }
          selectParisClassification(saved.parisClassification.category_id, { reloadEligibility: false });
          await loadParisPricingOptions(state.targetAccountKey, saved.parisClassification.category_id);
        }
        const schemaIds = new Set(state.categorySchema.map((item) => item.attribute_id));
        if (saved.parisDescriptionAttributeId && isParisTarget()
            && parisDescriptionCandidates().some((item) => item.attribute_id === saved.parisDescriptionAttributeId)) {
          state.parisDescriptionAttributeId = saved.parisDescriptionAttributeId;
        }
        state.attributes = Object.fromEntries(Object.entries(saved.categoryAttributes).filter(([id]) => schemaIds.has(id)));
        state.attributeSources = Object.fromEntries(Object.entries(saved.attributeSources).filter(([id]) => schemaIds.has(id)));
        // User Products permits SKU-level fields by hierarchy even when
        // allow_variations is false; use the same schema predicate as the
        // editor/default-selection path so recovery does not discard them.
        const variationIds = new Set(isParisTarget()
          ? parisVariationAttributeIds(state.parisVariantSchema)
          : variationCapableAttrs(state.categorySchema, isUserProduct()).map((item) => item.attribute_id));
        const valueIds = recoveredVariantValueIds(variationIds, { isParis: isParisTarget(), sizeGridId: state.attributes.SIZE_GRID_ID });
        state.variationAttributes = Object.fromEntries(Object.entries(saved.variationAttributes).map(([sku, attrs]) => [sku,
          Object.fromEntries(Object.entries(attrs).filter(([id]) => valueIds.has(id)))]).filter(([sku]) => availableSkus.has(sku)));
        state.variationAttributeSources = Object.fromEntries(Object.entries(saved.variationAttributeSources).map(([sku, attrs]) => [sku,
          Object.fromEntries(Object.entries(attrs).filter(([id]) => valueIds.has(id)))]).filter(([sku]) => availableSkus.has(sku)));
        state.variationDims = isParisTarget()
          ? parisVariationDims(state.parisVariantSchema, saved.variationDims)
          : saved.variationDims.filter((id) => variationIds.has(id));
        state.optionalAi.reviewRequiredAttributes = saved.reviewRequiredAttributes.filter((id) => schemaIds.has(id));
        state.optionalAi.reviewRequiredVariantAttributes = Object.fromEntries(Object.entries(saved.reviewRequiredVariantAttributes)
          .map(([key, ids]) => [key, ids.filter((id) => variationIds.has(id))]).filter(([, ids]) => ids.length));
      }
      if (isParisTarget()) {
        // The category-scoped fetch above has already intersected saved sites with the
        // current eligibility result. Keep that filtered selection; do not reapply the
        // stale IDs from local storage after the official check.
        state.parisPricing = { ...state.parisPricing,
          siteSelectionInitialized: true, samePrice: saved.parisPricing.samePrice,
          priceOverrides: sanitizeParisPriceOverrides(saved.parisPricing.priceOverrides) };
      }
      state.title = saved.title; state.description = saved.description; state.modelCleared = saved.modelCleared;
      $("plan-title-input").value = state.title;
      $("plan-description-input").value = state.description;
      $("plan-mode-variations").checked = state.modeValue === "one_listing_with_variations";
      $("plan-mode-per-sku").checked = state.modeValue === "one_listing_per_sku";
      if (saved.listingCopySuggestion?.context && state.category) {
        try {
          const listingContextKey = listingCopyContextKey(listingCopyContextBody());
          if (saved.listingCopySuggestion.context === listingContextKey) state.listingCopy.suggestion = saved.listingCopySuggestion;
        } catch { /* Ignore a suggestion whose current context cannot be reconstructed. */ }
      }
      if (!isParisTarget() && state.attributes.SIZE_GRID_ID) await restoreExplicitSizeGrid();
      memberSelectionInitialized = state.selected.length > 0;
      state.localRecoveryRestored = true;
      state.step = saved.step;
      paintContent();
      paintCategoryAttributes($("category-attributes"));
      // Paris renders per-SKU fields in its own table; repaint it from the
      // recovered state instead of leaving the pre-recovery schema defaults visible.
      if (isParisTarget()) paintParisVariantAttributes();
      // The snapshot restores state, while the controls may still reflect the
      // pre-restore defaults from the initial options response.
      paintParisPricingOptions();
      // 恢复应用的是已保存的视图，不是一次用户导航。类目/AI/文案请求若仍在收尾，
      // 普通 gotoStep 会因 busy guard 静默返回，导致 state.step 已恢复但页面仍显示第 1 步。
      gotoStep(state.step, { restoring: true });
      state.optionalAi.taskId = saved.aiTaskIds?.optional_attributes || "";
      if (state.optionalAi.taskId) {
        state.optionalAi.status = "pending";
        state.optionalAi.attempted = true;
        state.optionalAi.autoAttemptContext = optionalAiContext();
        void restoreServerOptionalTaskStatus(state.optionalAi.taskId, state.targetRevision);
      }
      setRecoveryStatus(serverSnapshot
        ? "已从服务端恢复未发布填写内容；权限、商品与类目资料已重新读取。"
        : "已从此浏览器恢复未提交的填写内容；权限、商品与类目资料已重新读取。", { clearable: !serverSnapshot });
      return true;
    } catch {
      setRecoveryStatus("浏览器本地草稿无法应用到当前资料，未恢复未验证字段。", { clearable: true });
      return false;
    } finally {
      state.recoveryApplying = false;
      if (isParisTarget() && parisPricingEligibilityMatches({ categoryId: state.parisClassification?.category_id,
        eligibilityCategoryId: state.parisPricing.eligibilityCategoryId,
        eligibleChannelIds: state.parisPricing.eligibleChannelIds })) schedulePublishRecovery(true);
    }
  }

  async function restoreServerOptionalTaskStatus(taskId, revisionId) {
    if (!isOpaqueToken(taskId) || !state.targetAccountKey) return false;
    const expectedCategory = state.category?.category_id || "";
    const expectedHero = state.heroRef || "";
    const delays = [0, 1000, 2000, 3000, 5000, 8000];
    try {
      for (const delay of delays) {
        if (delay) await new Promise((resolve) => setTimeout(resolve, delay));
        if (revisionId !== state.targetRevision || expectedCategory !== (state.category?.category_id || "")
            || expectedHero !== (state.heroRef || "")) return false;
        const payload = await apiFetch(CHANNEL_API.optionalAttributeTask(taskId, state.targetAccountKey));
        const status = requireObject(payload, "属性辅助任务状态");
        if (status.task_id !== taskId || status.source_revision_id !== revisionId) return false;
        state.optionalAi.taskId = taskId;
        if (["running", "pending"].includes(status.status)) {
          state.optionalAi.status = "pending";
          state.optionalAi.error = "已恢复服务端属性辅助任务，正在查询进度；不会重复提交分析。";
          if (state.step === 2) paintCategoryAttributes($("category-attributes"));
          continue;
        }
        if (status.status === "succeeded" && status.result && typeof status.result === "object") {
          const data = status.result;
          const merged = mergeOptionalAttributes({ schema: state.categorySchema,
            existing: state.attributes, sources: state.attributeSources,
            suggestions: data.attributes || data.optional_attributes || {},
            defaultedAttributes: data.defaulted_attributes });
          state.attributes = merged.values;
          state.attributeSources = merged.sources;
          applyPackagingAttributeValues();
          state.optionalAi.variantAttributes = data.variant_attributes && typeof data.variant_attributes === "object"
            ? data.variant_attributes : {};
          state.optionalAi.unfilledVariant = data.unfilled_variant_attributes && typeof data.unfilled_variant_attributes === "object"
            ? data.unfilled_variant_attributes : {};
          state.optionalAi.defaultedVariantAttributes = data.defaulted_variant_attributes
            && typeof data.defaulted_variant_attributes === "object" ? data.defaulted_variant_attributes : {};
          const variantMerge = applyVariantAiSuggestions();
          const reviewRequiredAttributes = Array.isArray(data.review_required_attributes)
            ? [...new Set(data.review_required_attributes.filter((id) => state.categorySchema.some((attr) => attr.attribute_id === id)))] : [];
          const reviewRequiredVariantAttributes = data.review_required_variant_attributes
            && typeof data.review_required_variant_attributes === "object" ? data.review_required_variant_attributes : {};
          state.optionalAi = { ...state.optionalAi, status: "success", taskId, taskTerminal: true,
            attempted: true, error: "已恢复任务结果；人工填写值保持不变。", filled: merged.filled.length,
            filledVariant: variantMerge.applied.length, reviewRequiredAttributes, reviewRequiredVariantAttributes,
            promptRevision: typeof data.prompt_revision === "string" ? data.prompt_revision : "" };
          if (state.step === 2) paintCategoryAttributes($("category-attributes"));
          schedulePublishRecovery(true);
          return true;
        }
        if (["failed", "interrupted"].includes(status.status)) {
          state.optionalAi.status = "error";
          state.optionalAi.taskTerminal = true;
          state.optionalAi.error = "已恢复的属性辅助任务已结束；不会自动重新运行。";
          if (state.step === 2) paintCategoryAttributes($("category-attributes"));
          return true;
        }
      }
      if (state.optionalAi.taskId === taskId) state.optionalAi.error = "任务仍在处理中；稍后再次打开页面可继续查询。";
      if (state.step === 2) paintCategoryAttributes($("category-attributes"));
      return true;
    } catch { /* Keep the persisted task id and never start a duplicate task. */ }
    return false;
  }

  async function restorePublishRecoverySettled() {
    recoveryRestoreSettled = false;
    try {
      const restored = await restorePublishRecovery();
      if (restored && isParisTarget()) {
        // An empty/older recovery snapshot can erase the category-load default.
        // Reapply it after recovery while preserving explicit and real values.
        prefillParisBrand();
        paintCategoryAttributes($("category-attributes"));
      }
      return restored;
    }
    finally {
      recoveryRestoreSettled = true;
      applyParisMeasurementDescription();
      if (isParisTarget() && state.parisMeasurementsStatus === "error") {
        setNotice(`Paris 尺码测量读取失败：${state.parisMeasurementsError}。请刷新商品资料后再保存或确认。`, "editor");
      }
    }
  }

  async function recoverRevisionDrift() {
    if (!caps.canWrite || state.mode !== "new" || !state.productLoaded || state.productLoading
        || state.categoryRecommendationBusy || state.attributeAnalysisBusy || state.inFlight
        || !state.targetProductKey || !state.targetAccountKey) return false;
    const productKey = state.targetProductKey;
    const accountKey = state.targetAccountKey;
    syncSelectionsFromContent();
    const recoveryControls = document.querySelectorAll("#plan-wizard input, #plan-wizard select, #plan-wizard textarea, #plan-wizard button");
    for (const control of recoveryControls) {
      control.dataset.revisionRecoveryDisabled = control.disabled ? "1" : "0";
      control.disabled = true;
    }
    state.productLoading = true;
    setNotice("正在读取最新商品资料，当前填写内容会保留。", "editor");
    paintSteps();
    try {
      const [workspace, heroes, packagings] = await Promise.all([
        apiFetch(MEDIA_API.workspace(productKey)).then((payload) => requireObject(payload, "商品工作区")),
        apiFetch(MEDIA_API.heroVersions(productKey)).then((payload) => requireHeroVersions(payload)),
        loadPackagings(productKey),
      ]);
      if (state.targetProductKey !== productKey || state.targetAccountKey !== accountKey) return false;
      if (!isOpaqueToken(workspace.revision_id)) throw new Error("商品工作区未返回可确认的 Revision");
      const options = skuOptionsOf(workspace);
      const conflict = channelRevisionRecoveryConflict({ selected: state.selected, options,
        packagingId: state.packagingId, packagingVersion: state.packagingVersion, packagings,
        heroRef: state.heroRef, heroes });
      if (conflict) throw new Error(conflict);
      const manualAttributes = Object.fromEntries(Object.entries(state.attributes)
        .filter(([id, value]) => state.attributeSources[id] === "manual" && typeof value === "string"));
      const manualAttributeSources = Object.fromEntries(Object.keys(manualAttributes).map((id) => [id, "manual"]));
      const manualVariationAttributes = channelRevisionRecoveryManualVariationAttributes(
        state.variationAttributes, state.variationAttributeSources, options);
      const manualVariationSources = Object.fromEntries(Object.entries(manualVariationAttributes).map(([sku, attrs]) => [sku,
        Object.fromEntries(Object.keys(attrs).map((id) => [id, "manual"]))]));
      productFactsPromises.delete(productKey);
      const currentMembers = new Map(options.map((option) => [option.internal_sku, option]));
      state.selected = state.selected.map((member) => member.internal_sku && currentMembers.has(member.internal_sku)
        ? { ...currentMembers.get(member.internal_sku), price: member.price, qty: member.qty,
          units: member.units, seller_sku: member.seller_sku } : member);
      state.workspace = workspace;
      state.heroes = heroes;
      state.options = options;
      state.packagings = packagings;
      state.packagingUnavailable = false;
      state.targetRevision = workspace.revision_id;
      state.productLoaded = true;
      state.productLoading = false;
      state.attributes = manualAttributes;
      state.attributeSources = manualAttributeSources;
      state.variationAttributes = manualVariationAttributes;
      state.variationAttributeSources = manualVariationSources;
      state.publishContext = null;
      state.publishContextReady = false;
      state.publishContextFailed = false;
      invalidateOptionalAi();
      invalidateCategoryRecommendation();
      clearAiSuggestedCategoryTerms();
      state.variationAttributeCache = null;
      state.optionalAi = { status: "idle", context: "", request: state.optionalAi.request + 1,
        attempted: false, error: "", autoAttemptContext: "" };
      await loadParisMeasurements(productKey, state.targetRevision);
      if (state.targetProductKey !== productKey || state.targetAccountKey !== accountKey) return false;
      state.localRecoveryRestored = false;
      state.contentEditVersion += 1;
      fillText("plan-revision", state.targetRevision);
      paintProductPreview((state.catalogItems || []).find((item) => item.product_key === productKey) || {}, workspace);
      paintContent();
      paintCategoryAttributes($("category-attributes"));
      paintSteps();
      schedulePublishRecovery(true, true);
      const contextRefresh = loadPublishedContextForSelection(productSelectionRequest);
      state.contentEditVersion += 1;
      await contextRefresh;
      if (state.targetProductKey !== productKey || state.targetAccountKey !== accountKey) return false;
      setNotice("商品资料已更新，已保留你的填写，正在重新推荐类目。", "editor");
      return true;
    } catch (error) {
      state.productLoading = false;
      setNotice(`重新读取商品资料失败：${error?.message || "请稍后重试"}。当前填写内容仍保留。`, "editor");
      paintSteps();
      return false;
    } finally {
      for (const control of recoveryControls) {
        if (control.dataset.revisionRecoveryDisabled === undefined) continue;
        control.disabled = control.dataset.revisionRecoveryDisabled === "1";
        delete control.dataset.revisionRecoveryDisabled;
      }
      if (state.productLoading) {
        state.productLoading = false;
        paintSteps();
      }
    }
  }

  let accountSelectionRequest = 0;
  let productSelectionRequest = 0;
  let productFactsSelectionRequest = 0;
  let parisMeasurementRequest = 0;
  let publishingContextRequest = 0;
  let publishContextLoadRequest = 0;
  const categorySchemaLoads = new Map();
  let catalogPromise = null;
  const productFactsPromises = new Map();
  let sizeGridRequest = 0;
  let categoryRequest = 0;
  let categorySearchRequest = 0;
  let parisFamilyRequest = 0;
  let parisCategoryTreeRequest = 0;
  let parisVariantRequest = 0;
  let parisPricingRequest = 0;
  let parisFamilyCandidates = [];
  let parisFamilyCandidateRows = [];
  let parisFamilyCandidateSearchTime = "";
  let categoryRecommendationRequest = 0;
  let categorySuggestionRequest = 0;
  const $ = (id) => document.getElementById(id);

  async function loadParisMeasurements(productKey, revisionId) {
    const requestId = ++parisMeasurementRequest;
    const accountKey = state.targetAccountKey;
    state.parisMeasurements = null;
    state.parisMeasurementsError = "";
    state.parisMeasurementsStatus = isParisTarget() ? "loading" : "idle";
    paintSteps();
    if (!isParisTarget()) {
      const input = $("plan-description-input");
      const base = parisDescriptionBase(input ? input.value : state.description, state.parisMeasurementGuide);
      state.parisMeasurementGuide = "";
      state.description = base;
      if (input) input.value = base;
      return true;
    }
    try {
      const payload = requireObject(await apiFetch(`/api/v1/products/${encodeURIComponent(productKey)}/size-measurements`), "商品尺码测量");
      if (requestId !== parisMeasurementRequest || state.targetProductKey !== productKey
          || state.targetAccountKey !== accountKey || state.targetRevision !== revisionId) return false;
      if (payload.revision_id !== revisionId || !Array.isArray(payload.records)) {
        throw new Error("商品尺码测量与当前商品 Revision 不一致");
      }
      if (payload.records.length > 128 || payload.records.some((record) => !record
          || typeof record.size_label !== "string" || !record.size_label.trim()
          || !PARIS_MEASUREMENT_TYPES[record.measurement_type] || !Array.isArray(record.sku_refs)
          || !Array.isArray(record.values) || record.values.some((value) => !value
            || typeof value.label_es !== "string" || !value.label_es.trim()
            || typeof value.minimum !== "string" || typeof value.maximum !== "string"
            || !["cm", "mm", "in"].includes(value.unit)))) {
        throw new Error("商品尺码测量格式无效");
      }
      state.parisMeasurements = payload;
      state.parisMeasurementsStatus = "ready";
      applyParisMeasurementDescription();
      paintSteps();
      return true;
    } catch (error) {
      if (requestId !== parisMeasurementRequest || state.targetProductKey !== productKey
          || state.targetAccountKey !== accountKey || state.targetRevision !== revisionId) return false;
      state.parisMeasurementsStatus = "error";
      state.parisMeasurementsError = error?.message || "商品尺码测量读取失败";
      setNotice(`Paris 尺码测量读取失败：${state.parisMeasurementsError}。请刷新商品资料后再保存或确认。`, "editor");
      paintSteps();
      return false;
    }
  }

  function applyParisMeasurementDescription() {
    if (!isParisTarget()) return;
    const input = $("plan-description-input");
    const current = input ? input.value : state.description;
    const guide = parisMeasurementGuide(state.parisMeasurements, state.targetRevision, state.selected, state.options);
    const base = parisDescriptionBase(current, state.parisMeasurementGuide || guide);
    state.parisMeasurementGuide = guide;
    const description = appendParisMeasurementGuide(base, guide);
    state.description = description;
    if (input) input.value = description;
  }

  function parisMeasurementsReady() {
    return !isParisTarget() || state.parisMeasurementsStatus === "ready";
  }

  function isParisTarget() {
    return (state.targetAccount && state.targetAccount.channel === "paris")
      || (state.planView && state.planView.channel === "paris");
  }

  function parisAttributeName(attr) {
    return typeof attr?.name === "string" && attr.name.trim()
      ? attr.name.trim() : attributeShortLabel(attr?.attribute_id || "");
  }

  function parisAttributeValueLabel(attr, value) {
    const labels = Array.isArray(attr?.value_labels) ? attr.value_labels : [];
    const label = labels.find((entry) => entry && entry.value_id === value)?.label;
    return typeof label === "string" && label.trim() ? label.trim() : "官方选项（名称暂不可用）";
  }

  function parisSkuVariationText(attrs, sku) {
    const row = attrs && attrs[sku];
    if (!row || typeof row !== "object") return "";
    return Object.entries(row).map(([id, value]) => {
      const attr = state.parisVariantSchema.find((item) => item?.attribute_id === id);
      const name = attr ? parisAttributeName(attr) : "官方属性（当前 schema 未提供）";
      const displayValue = Array.isArray(attr?.domain) && attr.domain.includes(value)
        ? parisAttributeValueLabel(attr, value) : String(value);
      return `${name}=${displayValue}`;
    }).join("、");
  }

  function parisFactName(value) {
    return String(value || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "")
      .toLocaleLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  }

  function parisVariantFactKey(attr, dimensions) {
    const officialName = parisFactName(attr?.name);
    const keys = Object.keys(dimensions || {});
    const exact = keys.find((key) => parisFactName(key) === officialName);
    if (exact) return exact;
    if (/\b(color|colour|color principal|main color|colou?r)\b/.test(officialName)) {
      return keys.find((key) => ["color", "colour"].includes(parisFactName(key))) || "";
    }
    if (/\b(size|talla|tamano)\b/.test(officialName)) {
      return keys.find((key) => ["size", "talla", "tamano"].includes(parisFactName(key))) || "";
    }
    return "";
  }

  function parisProductFactForAttribute(attr, facts) {
    const name = parisFactName(attr?.name);
    const semantic = /\b(brand|marca)\b/.test(name) ? "brand"
      : /\b(model|modelo)\b/.test(name) ? "model"
        : /\b(material|composicion)\b/.test(name) ? "material"
          : /\b(medidas|dimensiones|measurements)\b/.test(name) ? "measurements"
            : /\b(color|colour|color principal)\b/.test(name) ? "color"
              : /\b(size|talla|tamano)\b/.test(name) ? "size" : "";
    if (semantic) return productFactValue(facts, semantic);
    const exactKey = Object.keys(facts || {}).find((key) => parisFactName(key) === name);
    return exactKey ? facts[exactKey] : "";
  }

  function parisPackagingFactValue(attr) {
    if (parisFactName(attr?.name) !== "pack unitario") return "";
    const units = state.packagingId ? Number(state.packagingUnits) : 1;
    if (!Number.isSafeInteger(units) || units < 1 || !Array.isArray(attr?.domain)) return "";
    const value = parisFactValue(attr, units === 1 ? "Unitario" : "Pack");
    return attr.domain.includes(value) ? value : "";
  }

  function prefillParisProductFacts() {
    const facts = productFactsOf(state.workspace);
    for (const attr of state.parisProductSchema) {
      const id = attr?.attribute_id;
      if (typeof id === "string" && attr.read_only !== true
          && state.attributeSources[id] !== "manual" && state.attributeSources[id] !== "published_listing") {
        const packagingValue = parisPackagingFactValue(attr);
        if (packagingValue) {
          state.attributes[id] = packagingValue;
          state.attributeSources[id] = "packaging";
          continue;
        }
      }
      if (typeof id !== "string" || attr.read_only === true || id === state.parisDescriptionAttributeId
          || state.attributeSources[id] === "manual" || state.attributeSources[id] === "published_listing"
          || ((state.attributes[id] || "").trim() && state.attributeSources[id] !== "product"
            && state.attributeSources[id] !== "default_brand")) continue;
      const fact = parisProductFactForAttribute(attr, facts);
      const value = parisFactValue(attr, fact);
      if (!value) continue;
      state.attributes[id] = value;
      state.attributeSources[id] = "product";
    }
  }

  function prefillParisVariantFacts() {
    const schema = Array.isArray(state.parisVariantSchema) ? state.parisVariantSchema : [];
    for (const member of state.selected) {
      const sku = member.sale_identity || member.internal_sku;
      const option = state.options.find((row) => row.internal_sku === member.internal_sku) || {};
      const dimensions = option.dimensions && typeof option.dimensions === "object" ? option.dimensions : {};
      const row = state.variationAttributes[sku] || (state.variationAttributes[sku] = {});
      const sources = state.variationAttributeSources[sku] || (state.variationAttributeSources[sku] = {});
      for (const id of state.variationDims) {
        const attr = schema.find((item) => item?.attribute_id === id);
        if (!attr || attr.read_only === true || sources[id] === "manual"
            || ((row[id] || "").trim() && sources[id] !== "product")) continue;
        const key = parisVariantFactKey(attr, dimensions);
        const value = key ? parisFactValue(attr, dimensions[key]) : "";
        if (value) { row[id] = value; sources[id] = "product"; }
        else if (sources[id] === "product") { delete row[id]; delete sources[id]; }
      }
      if (!Object.keys(row).length) delete state.variationAttributes[sku];
      if (!Object.keys(sources).length) delete state.variationAttributeSources[sku];
    }
  }

  function prefillParisBrand() {
    const attr = state.parisProductSchema.find((item) => item && item.read_only !== true
      && /^(brand|marca)$/iu.test(String(item.name || "").trim()));
    if (!attr) return;
    const id = attr.attribute_id;
    const facts = productFactsOf(state.workspace);
    const productBrand = parisProductFactForAttribute(attr, facts);
    const decision = parisBrandPrefillDecision(attr, productBrand,
      state.attributes[id], state.attributeSources[id]);
    if (decision.action === "clear") {
      delete state.attributes[id];
      delete state.attributeSources[id];
    } else if (decision.action === "set") {
      state.attributes[id] = decision.value;
      state.attributeSources[id] = decision.source;
    }
  }

  function parisAttributeRequirementText(attr) {
    if (isParisTarget() && typeof attr?.required !== "boolean") return "";
    const requirement = attributeRequirement(attr);
    return requirement === "required" ? "必填" : requirement === "conditional" ? "条件必填" : "可选";
  }

  function parisDescriptionCandidates() {
    return state.parisProductSchema.filter((attr) => {
      const type = String(attr?.value_type || attr?.type || "").trim().toLocaleLowerCase();
      return typeof attr?.attribute_id === "string"
        && ["text", "string", "textarea", "richtext", "rich_text"].includes(type)
        && attr.read_only !== true && attr.domain == null;
    });
  }

  function paintParisDescriptionMapping() {
    const section = $("paris-description-mapping");
    const select = $("paris-description-attribute-select");
    const status = $("paris-description-status");
    if (section) section.hidden = !isParisTarget();
    if (!isParisTarget() || !select) return;
    const label = section?.querySelector(`label[for="${select.id}"]`);
    if (label) label.hidden = true;
    select.hidden = true;
    const ready = state.category?.category_id && state.loadedCategoryId === state.category.category_id;
    const candidates = parisDescriptionCandidates();
    const descriptions = candidates.filter((attr) => /^descripcion(?: (?:larga(?: emocional)?|emocional|corta))?$/iu.test(parisFactName(attr.name)));
    const longDescription = descriptions.filter((attr) => /^descripcion larga(?: emocional)?$/iu.test(parisFactName(attr.name)));
    const preferredDescription = longDescription.length === 1 ? longDescription[0]
      : descriptions.filter((attr) => /^descripcion corta$/iu.test(parisFactName(attr.name))).length === 1
        ? descriptions.find((attr) => /^descripcion corta$/iu.test(parisFactName(attr.name)))
        : descriptions.length === 1 ? descriptions[0] : null;
    if (ready && preferredDescription && !candidates.some((attr) => attr.attribute_id === state.parisDescriptionAttributeId)) {
      state.parisDescriptionAttributeId = preferredDescription.attribute_id;
    } else if (ready && (!state.parisDescriptionAttributeId
        || !candidates.some((attr) => attr.attribute_id === state.parisDescriptionAttributeId))) {
      state.parisDescriptionAttributeId = "";
    }
    const selectedValid = candidates.some((attr) => attr.attribute_id === state.parisDescriptionAttributeId);
    clearNode(select);
    select.append(el("option", { value: "", text: ready ? "选择官方文本属性…" : "先选择商品家族…" }));
    for (const attr of candidates) {
      select.append(el("option", { value: attr.attribute_id,
        text: parisAttributeName(attr) }));
    }
    if (state.parisDescriptionAttributeId && !candidates.some((attr) => attr.attribute_id === state.parisDescriptionAttributeId)) {
      select.append(el("option", { value: state.parisDescriptionAttributeId,
        text: "已保存的描述字段当前不可用 · 请重新选择" }));
    }
    select.value = state.parisDescriptionAttributeId;
    select.disabled = !ready || candidates.length === 0;
    if (status) {
      status.className = selectedValid ? "hint muted" : "hint attr-unfilled";
      status.textContent = !ready ? "选择商品家族并载入官方商品属性后，系统会自动匹配可写的描述字段。"
        : selectedValid ? `描述将自动映射到官方字段“${parisAttributeName(candidates.find((attr) => attr.attribute_id === state.parisDescriptionAttributeId))}”。`
          : descriptions.length > 1 ? "官方 schema 有多个可写描述字段，暂未能唯一匹配；请联系管理员核对类目 schema。"
            : "官方 schema 未提供可确认的可写描述字段；非空描述暂不能随计划提交。";
    }
  }

  function parisFamilyContextCurrent(request, familyId, accountKey) {
    return request === parisFamilyRequest && familyId === state.category?.category_id
      && accountKey === state.targetAccountKey && isParisTarget();
  }

  function paintParisCategories() {
    const select = $("paris-category-select");
    const status = $("paris-categories-status");
    const retry = $("paris-categories-retry");
    const summary = $("paris-family-summary");
    const category = state.parisClassification;
    const picker = $("paris-family-picker");
    const pickerSummary = $("paris-family-picker-summary");
    const nextStep = $("paris-category-next-step");
    const selectableCount = state.parisCategories.filter((item) => item?.is_selectable === true).length;
    if (pickerSummary) pickerSummary.textContent = state.category?.category_id
      ? `已选家族：${state.category.name || state.category.category_id} · 更换家族`
      : "选择官方商品家族";
    if (picker && category) picker.open = false;
    if (nextStep) nextStep.hidden = !category;
    if (summary) summary.textContent = state.category?.category_id
      ? `商品家族：${state.category.name || "已保存家族"}${category ? ` · 具体类目：${category.path || category.name}` : " · 尚未选择具体类目"}`
      : "请选择商品家族。";
    if (status) {
      status.className = `state-line ${state.parisCategoriesStatus === "error" ? "attr-unfilled" : "muted"}`
        + (state.parisCategoriesStatus === "loading" ? " is-loading" : "");
      status.textContent = state.parisCategoriesStatus === "loading" ? "正在读取该家族的官方具体类目…"
        : state.parisCategoriesStatus === "error" ? `具体类目读取失败：${state.parisCategoriesError || "暂不可用"}。可重试；家族搜索和商品资料会保留。`
        : state.parisCategoriesStatus === "success"
            ? `已读取 ${state.parisCategories.length} 个官方类目${state.parisCategoriesRetrievedAt ? ` · ${formatDateTime(state.parisCategoriesRetrievedAt)}` : ""}。`
              + (selectableCount === 1
                ? " 唯一可发布具体类目已自动选中，请核对后继续。" : "")
              + (selectableCount > 1 && !category ? " 请选择下方具体类目以继续。" : "")
            : "选择商品家族后载入类目。";
    }
    if (retry) retry.hidden = state.parisCategoriesStatus !== "error";
    if (!select) return;
    const currentValue = category?.category_id || "";
    clearNode(select);
    if (state.parisCategoriesStatus === "loading") {
      select.append(el("option", { value: "", text: "正在载入官方类目…" }));
      select.disabled = true;
      return;
    }
    if (state.parisCategoriesStatus === "error") {
      select.append(el("option", { value: "", text: "类目暂不可用，请重试" }));
      select.disabled = true;
      return;
    }
    const selectable = state.parisCategories.filter((item) => item && item.is_selectable === true
      && typeof item.category_id === "string" && item.category_id.trim());
    select.append(el("option", { value: "", text: selectable.length ? "选择具体类目…" : "没有官方标记可发布的类目" }));
    for (const item of selectable) {
      const path = typeof item.path === "string" && item.path.trim() ? item.path.trim()
        : (typeof item.name === "string" ? item.name : "");
      select.append(el("option", { value: item.category_id, text: path || "官方具体类目" }));
    }
    select.value = currentValue;
    select.disabled = state.parisCategoriesStatus !== "success" || selectable.length === 0;
  }

  function paintParisVariantAttributes() {
    const host = $("paris-variant-attributes");
    if (!host) return;
    clearNode(host);
    host.hidden = !isParisTarget() || !state.parisClassification;
    if (host.hidden || !state.category) return;
    host.append(el("h4", { class: "block-subtitle", text: "变体属性（按 SKU 填写）" }));
    if (state.parisVariantStatus === "loading") {
      host.append(el("p", { class: "state-line muted", role: "status", text: "正在读取该家族的官方变体属性…" }));
      return;
    }
    if (state.parisVariantStatus === "error") {
      host.append(el("p", { class: "state-line attr-unfilled", role: "status",
        text: `官方变体属性读取失败：${state.parisVariantError || "暂不可用"}。请重试后再配置 SKU。` }));
      host.append(button("重试读取变体属性", "button button-ghost", () => { void loadParisVariantAttributes(); }));
      return;
    }
    if (state.parisVariantStatus !== "success") {
      host.append(el("p", { class: "state-line muted", text: "选择商品家族后载入官方变体属性。" }));
      return;
    }
    state.variationDims = parisVariationDims(state.parisVariantSchema, state.variationDims);
    prefillParisVariantFacts();
    if (!state.parisVariantSchema.length) {
      host.append(el("p", { class: "state-line muted", text: "官方未返回该家族的变体属性；没有可配置的变体字段。" }));
      return;
    }
    const unknownRequirementCount = state.parisVariantSchema.filter((attr) => typeof attr?.required !== "boolean").length;
    if (unknownRequirementCount) host.append(el("p", { class: "hint muted", role: "note",
      text: `官方未标明 ${unknownRequirementCount} 项变体属性的必填规则；请按商品事实与渠道要求整体核对。` }));
    const requiredDimensionNames = state.parisVariantSchema.filter((attr) => attr && attr.read_only !== true
      && attr.required === true && attr.allow_variations !== false).map(parisAttributeName);
    const hasRequiredDimensions = requiredDimensionNames.length > 0;
    host.append(el("p", { class: "hint muted", text: hasRequiredDimensions
      ? `官方必填项已自动选中（${requiredDimensionNames.join("、")}）；请为每个已选 SKU 分别填写。可选属性可按需勾选。`
      : "勾选要用于区分 SKU 的官方属性。所选属性需要为每个已选 SKU 分别填写；官方未提供的必填规则会单独标明。" }));
    const list = el("div", { class: "paris-variant-dimensions" });
    for (const attr of state.parisVariantSchema) {
      const id = attr.attribute_id;
      const readOnly = attr.read_only === true;
      const required = attr.required === true && !readOnly;
      const checked = !readOnly && (required || state.variationDims.includes(id));
      const checkbox = el("input", { type: "checkbox", id: `paris-dim-${id}`, checked,
        disabled: readOnly || required || state.categorySearchBusy || state.parisVariantStatus !== "success"
          || state.schemaLoadingFor === state.category?.category_id, "data-paris-dim": id });
      checkbox.addEventListener("change", () => onVariationDimToggle(attr, checkbox.checked));
      list.append(el("label", { class: "variation-dim-option paris-variant-dimension", for: `paris-dim-${id}` }, [
        checkbox,
        el("span", { class: "variation-dim-name", text: parisAttributeName(attr) }),
        el("span", { class: "variation-dim-meta", text: readOnly ? "官方暂无可选值"
          : `${typeof attr.required === "boolean" ? `${parisAttributeRequirementText(attr)} · ` : ""}${Array.isArray(attr.domain) && attr.domain.length ? "官方选项" : "填写官方值"}` }),
        el("span", { class: "variation-dim-choice", text: readOnly ? "只读"
          : required ? "官方必填 · 按 SKU 填写" : checked ? "用于区分 SKU" : "选择后逐 SKU 填写" }),
      ]));
    }
    host.append(list);
    if (!state.variationDims.length) {
      host.append(el("p", { class: "state-line muted", text: "尚未选择变体属性。" }));
      return;
    }
    if (!state.selected.length) {
      host.append(el("p", { class: "state-line muted", text: "请先选择 SKU，再填写所选变体属性。" }));
      return;
    }
    const byId = new Map(state.parisVariantSchema.map((attr) => [attr.attribute_id, attr]));
    const table = el("table", { class: "data-table variation-table" });
    const head = el("thead", {}, [el("tr", {}, [
      el("th", { scope: "col", text: "内部 SKU" }),
      el("th", { scope: "col", text: "规格" }),
      ...state.variationDims.map((id) => el("th", { scope: "col", text: parisAttributeName(byId.get(id)) })),
    ])]);
    const body = el("tbody");
    for (const member of state.selected) {
      const option = state.options.find((row) => row.internal_sku === member.internal_sku) || {};
      const variationMember = member.sale_identity
        ? { ...member, internal_sku: member.sale_identity } : member;
      body.append(el("tr", {}, [
        el("td", { class: "mono sku-cell", text: member.sale_identity || member.internal_sku }),
        el("td", { class: "muted", text: skuLabelText(option) || option.variant_key || member.variant_key || "" }),
        ...state.variationDims.map((id) => el("td", {}, [variationCellFor(variationMember, id, byId.get(id))])),
      ]));
    }
    table.append(head, body);
    host.append(el("div", { class: "variation-table-wrap" }, [table]));
  }

  function changeParisPrimaryStore(storeId, selectedStorePriceIds = state.parisPricing.selectedStorePriceIds || []) {
    if (!parisPricingEligibilityMatches({ categoryId: state.parisClassification?.category_id,
      eligibilityCategoryId: state.parisPricing.eligibilityCategoryId,
      eligibleChannelIds: state.parisPricing.eligibleChannelIds })
        || !state.parisPricing.eligibleStoreIds.includes(storeId)) return;
    const previousStoreId = state.parisPricing.storePriceId;
    const selectedIds = new Set(selectedStorePriceIds.filter((id) => state.parisPricing.eligibleStoreIds.includes(id)));
    selectedIds.add(storeId);
    if (!state.parisPricing.samePrice && previousStoreId && previousStoreId !== storeId) {
      const previousPrices = state.parisPricing.priceOverrides[previousStoreId]
        || (state.parisPricing.priceOverrides[previousStoreId] = {});
      for (const member of state.selected) {
        const saleKey = member.sale_identity || member.internal_sku;
        previousPrices[saleKey] = String(member.price || "");
      }
      const promotedPrices = state.parisPricing.priceOverrides[storeId] || {};
      for (const member of state.selected) {
        const saleKey = member.sale_identity || member.internal_sku;
        if (promotedPrices[saleKey] !== undefined) member.price = String(promotedPrices[saleKey]);
      }
      delete state.parisPricing.priceOverrides[storeId];
    }
    state.parisPricing.storePriceId = storeId;
    state.parisPricing.selectedStorePriceIds = [...selectedIds];
    paintParisPricingOptions();
    syncStep3Rows();
    paintSteps();
    if (state.step === 4) paintStep4();
  }

  function paintParisPricingOptions() {
    const section = $("paris-pricing-options");
    const storeSelect = $("paris-store-price-select");
    const typeSelect = $("paris-price-type-select");
    const sitesHost = $("paris-site-options");
    const samePriceControl = $("paris-same-price");
    const overridesHost = $("paris-additional-price-overrides");
    const status = $("paris-pricing-status");
    const retry = $("paris-pricing-retry");
    const paris = isParisTarget();
    if (section) section.hidden = !paris;
    if (!paris || !storeSelect || !typeSelect) return;
    const pricing = state.parisPricing;
    const eligibleCurrent = parisPricingEligibilityMatches({ categoryId: state.parisClassification?.category_id,
      eligibilityCategoryId: pricing.eligibilityCategoryId, eligibleChannelIds: pricing.eligibleChannelIds });
    const canChooseSites = pricing.status === "success" && eligibleCurrent;
    const fill = (select, placeholder, rows, selectedId) => {
      clearNode(select);
      select.append(el("option", { value: "", text: placeholder }));
      for (const row of rows) select.append(el("option", { value: row.id, text: row.name || row.id }));
      select.value = selectedId;
    };
    const selectedIds = new Set(pricing.selectedStorePriceIds || []);
    if (sitesHost) {
      clearNode(sitesHost);
      for (const store of pricing.stores) {
        const eligible = canChooseSites && pricing.eligibleStoreIds.includes(store.id);
        const unavailableLabel = canChooseSites ? " · 该类目不可发布" : " · 资格待确认";
        const checkbox = el("input", { type: "checkbox", checked: eligible && selectedIds.has(store.id),
          "data-paris-store-site": store.id, disabled: !eligible || state.inFlight });
        checkbox.addEventListener("change", () => {
          if (!parisPricingEligibilityMatches({ categoryId: state.parisClassification?.category_id,
            eligibilityCategoryId: state.parisPricing.eligibilityCategoryId,
            eligibleChannelIds: state.parisPricing.eligibleChannelIds })
              || !state.parisPricing.eligibleStoreIds.includes(store.id)) {
            checkbox.checked = false;
            return;
          }
          const nextIds = new Set(state.parisPricing.selectedStorePriceIds || []);
          let nextPrimary = state.parisPricing.storePriceId;
          if (checkbox.checked) {
            nextIds.add(store.id);
            if (!nextPrimary) nextPrimary = store.id; // Explicit user choice can select an otherwise unknown site as primary.
          } else {
            nextIds.delete(store.id);
            if (store.id === nextPrimary) {
              const replacement = ["paris", "easy"].map((kind) => [...nextIds]
                .find((id) => parisSiteKind(pricing.stores.find((row) => row.id === id)) === kind)).find(Boolean)
                || [...nextIds][0] || "";
              if (!replacement) {
                checkbox.checked = true;
                return;
              }
              nextPrimary = replacement;
            }
          }
          state.parisPricing.selectedStorePriceIds = [...nextIds];
          if (nextPrimary !== state.parisPricing.storePriceId) changeParisPrimaryStore(nextPrimary, [...nextIds]);
          else {
            paintParisPricingOptions();
            paintSteps();
            if (state.step === 4) paintStep4();
          }
        });
        sitesHost.append(el("label", { class: "field-label" }, [checkbox,
          ` ${store.name}${eligible ? "" : unavailableLabel}`]));
      }
    }
    const selectedStores = pricing.stores.filter((row) => canChooseSites
      && pricing.eligibleStoreIds.includes(row.id) && selectedIds.has(row.id));
    fill(storeSelect, pricing.status === "loading" ? "正在载入…" : "选择主站…", selectedStores, pricing.storePriceId);
    fill(typeSelect, pricing.status === "loading" ? "正在载入…" : "选择价格类型…", pricing.priceTypes, pricing.priceTypeId);
    storeSelect.disabled = !canChooseSites || selectedStores.length < 2 || state.inFlight;
    typeSelect.disabled = !canChooseSites || pricing.priceTypes.length === 0 || state.inFlight;
    if (samePriceControl) {
      samePriceControl.checked = pricing.samePrice !== false;
      samePriceControl.disabled = !canChooseSites || selectedStores.length < 2 || state.inFlight;
    }
    const additionalStores = selectedStores.filter((row) => row.id !== pricing.storePriceId);
    if (overridesHost) {
      clearNode(overridesHost);
      overridesHost.hidden = pricing.samePrice !== false || additionalStores.length === 0;
      if (!overridesHost.hidden) for (const store of additionalStores) {
        const group = el("fieldset", { class: "field-group" }, [el("legend", { class: "field-label", text: `${store.name} 售价（CLP）` })]);
        for (const member of state.selected) {
          const saleKey = member.sale_identity || member.internal_sku;
          const value = pricing.priceOverrides?.[store.id]?.[saleKey] ?? "";
          const input = el("input", { type: "text", inputmode: "numeric", autocomplete: "off", value: String(value),
            placeholder: String(member.price || ""),
            "aria-label": `${store.name} · ${saleKey} 售价（CLP）`, "data-paris-store-price": store.id,
            "data-paris-sale-key": saleKey, disabled: !canChooseSites || state.inFlight });
          input.addEventListener("input", () => {
            const row = state.parisPricing.priceOverrides[store.id]
              || (state.parisPricing.priceOverrides[store.id] = {});
            if (input.value === "") delete row[saleKey];
            else row[saleKey] = input.value;
            if (Object.keys(row).length === 0) delete state.parisPricing.priceOverrides[store.id];
            const valid = input.value === "" || parsePositiveInt(input.value).ok;
            if (valid) input.removeAttribute("aria-invalid"); else input.setAttribute("aria-invalid", "true");
            paintSteps();
            if (state.step === 4) paintStep4();
          });
          group.append(el("label", { class: "field-label" }, [saleKey, input]));
        }
        group.append(el("small", { class: "hint muted", text: "留空或保留主站价格时沿用主站价；输入其他正整数可单独定价。" }));
        overridesHost.append(group);
      }
    }
    if (status) {
      status.className = pricing.status === "error" ? "state-line attr-unfilled" : "state-line muted";
      const currentCategoryId = state.parisClassification?.category_id || "";
      status.textContent = pricing.status === "loading" ? "正在确认当前 Paris 具体类目的可发布站点…"
        : pricing.status === "error" ? `当前具体类目的站点资格读取失败：${pricing.error || "暂不可用"}。你的文案和售价仍保留，可重新读取。`
          : !currentCategoryId ? "请先选择 Paris 具体类目，系统才能确认哪些站点可发布。"
            : !canChooseSites ? "当前类目的站点资格尚未确认，旧结果不会用于保存；可重新读取。"
              : pricing.eligibleStoreIds.length === 0
                ? `已确认具体类目 ${state.parisClassification?.name || currentCategoryId} 暂无可发布站点。`
                : `${pricing.eligibilitySource === "official_default_paris"
                  ? "该类目未配置多站发布，按官方页面默认规则仅开放 Paris；Easy 不可选。"
                  : `已按具体类目 ${state.parisClassification?.name || currentCategoryId} 确认 ${pricing.eligibleStoreIds.length} 个可发布站点；其他站点已禁选。`}${pricing.retrievedAt ? ` · ${formatDateTime(pricing.retrievedAt)}` : ""}`;
    }
    if (retry) retry.hidden = !state.parisClassification?.category_id;
    if (retry) retry.disabled = pricing.status === "loading" || state.inFlight;
  }

  function invalidateParisPricingEligibility({ load = true } = {}) {
    ++parisPricingRequest;
    state.parisPricing = { ...state.parisPricing, status: "idle", eligibilityCategoryId: "",
      eligibleChannelIds: [], eligibleStoreIds: [], loadingCategoryId: "", loadingPromise: null, error: "" };
    paintParisPricingOptions();
    paintSteps();
    const categoryId = state.parisClassification?.category_id || "";
    if (load && categoryId && state.targetAccountKey && isParisTarget()) {
      void loadParisPricingOptions(state.targetAccountKey, categoryId);
    }
  }

  function parisPricingEligibilityIssue() {
    const categoryId = state.parisClassification?.category_id || "";
    if (!categoryId) return "请先选择 Paris 具体类目，再确认可发布站点";
    if (state.parisPricing.status === "loading") return "正在确认该 Paris 具体类目的可发布站点，请稍候";
    if (state.parisPricing.status === "error") return "Paris 具体类目的站点资格读取失败，请重试";
    if (!parisPricingEligibilityMatches({ categoryId, eligibilityCategoryId: state.parisPricing.eligibilityCategoryId,
      eligibleChannelIds: state.parisPricing.eligibleChannelIds })) return "Paris 站点资格尚未针对目前具体类目确认，请重新读取";
    if (!state.parisPricing.eligibleStoreIds.length) return "目前 Paris 具体类目没有可发布站点";
    const selected = state.parisPricing.selectedStorePriceIds || [];
    if (!selected.length || selected.some((id) => !state.parisPricing.eligibleStoreIds.includes(id))) {
      return "请只选择目前具体类目可发布的 Paris 站点";
    }
    if (!state.parisPricing.storePriceId || !selected.includes(state.parisPricing.storePriceId)) {
      return "请选择一个目前具体类目可发布的主站";
    }
    return "";
  }

  async function loadParisPricingOptions(accountKey = state.targetAccountKey,
    categoryId = state.parisClassification?.category_id || "") {
    if (!accountKey || !isParisTarget()) return;
    if (!categoryId) {
      ++parisPricingRequest;
      state.parisPricing = { ...state.parisPricing, status: "idle", eligibilityCategoryId: "",
        eligibleChannelIds: [], eligibleStoreIds: [], loadingCategoryId: "", loadingPromise: null, error: "" };
      paintParisPricingOptions();
      paintSteps();
      return;
    }
    if (state.parisPricing.status === "loading" && state.parisPricing.loadingCategoryId === categoryId
        && state.parisPricing.loadingPromise) return state.parisPricing.loadingPromise;
    const request = ++parisPricingRequest;
    let resolvePricingLoad;
    const loadingPromise = new Promise((resolve) => { resolvePricingLoad = resolve; });
    state.parisPricing = { ...state.parisPricing, status: "loading", eligibilityCategoryId: "",
      eligibleChannelIds: [], eligibleStoreIds: [], loadingCategoryId: categoryId,
      loadingPromise, error: "" };
    paintParisPricingOptions();
    try {
      const payload = await apiFetch(CHANNEL_API.parisPricingOptions(accountKey, categoryId));
      if (!parisPricingResponseIsCurrent({ request, latestRequest: parisPricingRequest, accountKey,
        currentAccountKey: state.targetAccountKey, categoryId,
        currentCategoryId: state.parisClassification?.category_id }) || !isParisTarget()) return;
      const data = requireObject(payload, "Paris 类目站点资格");
      if (!Array.isArray(data.stores) || !Array.isArray(data.price_types)) {
        throw new Error("官方站点资格响应缺少价目或价格类型列表");
      }
      const rows = (value) => value.filter((row) => row
        && typeof row.id === "string" && row.id.trim()
        && typeof row.name === "string" && row.name.trim()).map((row) => ({ id: row.id, name: row.name }));
      const stores = normalizeParisStoreOptions(data.stores);
      const eligibleStoreIds = parisEligibleStoreIds({ categoryId, responseCategoryId: data.category_id,
        eligibleChannelIds: data.eligible_channel_ids, stores });
      if (eligibleStoreIds === null) throw new Error("官方站点资格与当前具体类目不匹配或格式无效");
      const priceTypes = rows(data.price_types);
      const previousSelection = [...(state.parisPricing.selectedStorePriceIds || [])];
      const previousPrimary = state.parisPricing.storePriceId;
      const priorSelection = parisSiteSelectionForEligibility({ stores, eligibleStoreIds,
        selectedStorePriceIds: previousSelection, storePriceId: previousPrimary,
        siteSelectionInitialized: state.parisPricing.siteSelectionInitialized });
      const priorType = priceTypes.some((row) => row.id === state.parisPricing.priceTypeId)
        ? state.parisPricing.priceTypeId : priceTypes.find((row) => normalizeParisSiteName(row.name) === "precio")?.id || "";
      state.parisPricing = { status: "success", stores, priceTypes,
        storePriceId: priorSelection.storePriceId, priceTypeId: priorType,
        selectedStorePriceIds: priorSelection.selectedStorePriceIds,
        siteSelectionInitialized: true, samePrice: state.parisPricing.samePrice !== false,
        priceOverrides: sanitizeParisPriceOverrides(state.parisPricing.priceOverrides), error: "",
        eligibilityCategoryId: categoryId, eligibleChannelIds: [...new Set(data.eligible_channel_ids)],
        eligibilitySource: data.eligibility_source || "category_config",
        eligibleStoreIds, loadingCategoryId: "", loadingPromise: null,
        retrievedAt: typeof data.retrieved_at === "string" ? data.retrieved_at : "" };
      if (previousSelection.length && previousSelection.some((id) => !eligibleStoreIds.includes(id))) {
        setNotice("已按当前 Paris 具体类目资格移除不可发布站点；其他文案与价格输入已保留。", "editor");
      }
    } catch (err) {
      if (!parisPricingResponseIsCurrent({ request, latestRequest: parisPricingRequest, accountKey,
        currentAccountKey: state.targetAccountKey, categoryId,
        currentCategoryId: state.parisClassification?.category_id }) || !isParisTarget()) return;
      state.parisPricing = { ...state.parisPricing, status: "error", eligibilityCategoryId: "",
        eligibleChannelIds: [], eligibleStoreIds: [], loadingCategoryId: "", loadingPromise: null,
        error: err?.message || "暂不可用" };
    } finally {
      if (request !== parisPricingRequest || accountKey !== state.targetAccountKey
          || categoryId !== state.parisClassification?.category_id || !isParisTarget()) resolvePricingLoad();
    }
    paintParisPricingOptions();
    paintSteps();
    if (state.step >= 3) syncStep3Rows();
    if (state.step === 4) paintStep4();
    schedulePublishRecovery(true);
    resolvePricingLoad();
  }

  async function loadParisCategories(request = parisFamilyRequest) {
    const familyId = state.category?.category_id || "";
    const accountKey = state.targetAccountKey;
    if (!familyId || !accountKey || !isParisTarget()) return;
    const treeRequest = ++parisCategoryTreeRequest;
    state.parisCategoriesStatus = "loading";
    state.parisCategoriesError = "";
    paintParisCategories();
    try {
      const payload = await apiFetch(CHANNEL_API.parisFamilyCategories(accountKey, familyId));
      if (!parisFamilyContextCurrent(request, familyId, accountKey) || treeRequest !== parisCategoryTreeRequest) return;
      const data = requireObject(payload, "Paris 具体类目");
      if (data.family_id !== familyId || !Array.isArray(data.categories)) {
        throw new Error("Paris 官方具体类目与当前商品家族不匹配，请重试");
      }
      state.parisCategories = Array.isArray(data.categories) ? data.categories : [];
      state.parisCategoriesRetrievedAt = typeof data.retrieved_at === "string" ? data.retrieved_at : "";
      state.parisCategoriesStatus = "success";
      const previousLeafId = state.parisClassification?.category_id || "";
      const savedCategoryId = state.parisClassification?.category_id || "";
      const savedCategory = state.parisCategories.find((item) => item?.category_id === savedCategoryId && item.is_selectable === true);
      if (savedCategory) {
        state.parisClassification = { category_id: savedCategory.category_id,
          name: typeof savedCategory.name === "string" ? savedCategory.name : "",
          path: typeof savedCategory.path === "string" ? savedCategory.path : "" };
      } else if (savedCategoryId) {
        state.parisClassification = null;
        setNotice("已保存的 Paris 具体类目不在当前家族可发布类目中，已清除选择；请重新选择官方可发布类目。", "editor");
      } else {
        const selectable = state.parisCategories.filter((item) => item && item.is_selectable === true
          && typeof item.category_id === "string" && item.category_id.trim());
        if (selectable.length === 1) {
          state.parisClassification = { category_id: selectable[0].category_id,
            name: typeof selectable[0].name === "string" ? selectable[0].name : "",
            path: typeof selectable[0].path === "string" ? selectable[0].path : "" };
        }
      }
      if (previousLeafId !== (state.parisClassification?.category_id || "")) {
        invalidateParisPricingEligibility({ load: false });
      }
    } catch (err) {
      if (!parisFamilyContextCurrent(request, familyId, accountKey) || treeRequest !== parisCategoryTreeRequest) return;
      state.parisCategoriesStatus = "error";
      state.parisCategoriesError = err?.message || "暂不可用";
    }
    paintParisCategories();
    if (state.parisClassification) {
      paintCategoryAttributes($("category-attributes"));
      paintParisVariantAttributes();
      if (!parisPricingEligibilityMatches({ categoryId: state.parisClassification.category_id,
        eligibilityCategoryId: state.parisPricing.eligibilityCategoryId,
        eligibleChannelIds: state.parisPricing.eligibleChannelIds })
          && !(state.parisPricing.status === "loading"
            && state.parisPricing.loadingCategoryId === state.parisClassification.category_id)) {
        void loadParisPricingOptions(accountKey, state.parisClassification.category_id);
      }
    }
    paintSteps();
    syncCategorySearchControls();
  }

  async function loadParisVariantAttributes(request = parisFamilyRequest) {
    const familyId = state.category?.category_id || "";
    const accountKey = state.targetAccountKey;
    if (!familyId || !accountKey || !isParisTarget()) return;
    const variantRequest = ++parisVariantRequest;
    state.parisVariantStatus = "loading";
    state.parisVariantError = "";
    paintParisVariantAttributes();
    try {
      const payload = await apiFetch(CHANNEL_API.parisFamilyVariantAttributes(accountKey, familyId));
      if (!parisFamilyContextCurrent(request, familyId, accountKey) || variantRequest !== parisVariantRequest) return;
      const data = requireObject(payload, "Paris 变体属性");
      if (data.category_id !== familyId || !Array.isArray(data.attributes)) {
        throw new Error("Paris 官方变体属性与当前商品家族不匹配，请重试");
      }
      state.parisVariantSchema = Array.isArray(data.attributes) ? data.attributes : [];
      state.categorySchema = [...state.parisProductSchema, ...state.parisVariantSchema];
      state.parisVariantStatus = "success";
      const validIds = parisVariationAttributeIds(state.parisVariantSchema);
      state.variationDims = parisVariationDims(state.parisVariantSchema,
        state.parisVariantSelectionInitialized ? state.variationDims : [...validIds]);
      state.parisVariantSelectionInitialized = true;
      for (const values of Object.values(state.variationAttributes)) {
        if (!values || typeof values !== "object") continue;
        for (const id of Object.keys(values)) if (!validIds.has(id)) delete values[id];
      }
    } catch (err) {
      if (!parisFamilyContextCurrent(request, familyId, accountKey) || variantRequest !== parisVariantRequest) return;
      state.parisVariantStatus = "error";
      state.parisVariantError = err?.message || "暂不可用";
    }
    paintParisVariantAttributes();
    paintCategoryAttributes($("category-attributes"));
    paintSteps();
    syncCategorySearchControls();
    if (state.parisVariantStatus === "success" && state.loadedCategoryId === state.category?.category_id
        && state.step === 2) void startOptionalAttributeAnalysis();
  }

  async function selectParisFamily(candidate) {
    if (!candidate || !isOpaqueToken(candidate.category_id)) return;
    schedulePublishRecovery(true);
    const changed = state.category?.category_id !== candidate.category_id;
    if (changed) publishRecoveryContextChanged(state);
    if (changed) invalidateParisPricingEligibility({ load: false });
    const request = ++parisFamilyRequest;
    if (changed) state.parisClassification = null;
    state.parisCategories = [];
    state.parisCategoriesRetrievedAt = "";
    state.parisCategoriesStatus = "loading";
    state.parisCategoriesError = "";
    const previousProductSchema = changed ? [...state.parisProductSchema] : [];
    const previousVariantSchema = changed ? [...state.parisVariantSchema] : [];
    if (changed) state.parisVariantSchema = [];
    if (changed) state.parisProductSchema = [];
    state.parisVariantStatus = "loading";
    state.parisVariantError = "";
    if (changed) {
      const previousAttributes = state.attributes;
      const previousAttributeSources = state.attributeSources;
      const previousVariationAttributes = state.variationAttributes;
      const previousVariationAttributeSources = state.variationAttributeSources;
      const previousVariationDims = [...state.variationDims];
      const previousDescriptionAttributeId = state.parisDescriptionAttributeId;
      state.variationDims = [];
      state.parisVariantSelectionInitialized = false;
      state.categorySchema = [];
      state.loadedCategoryId = "";
      state.variationAttributes = previousVariationAttributes;
      state.variationAttributeSources = previousVariationAttributeSources;
      state.attributes = previousAttributes;
      state.attributeSources = previousAttributeSources;
      state.autoAttributes = new Set();
      state.parisDescriptionAttributeId = previousDescriptionAttributeId;
      state._parisRecoveryAttributeMigration = {
        previousProductSchema, previousVariantSchema,
        attributes: previousAttributes, attributeSources: previousAttributeSources,
        variationAttributes: previousVariationAttributes,
        variationAttributeSources: previousVariationAttributeSources,
        variationDims: previousVariationDims,
        descriptionAttributeId: previousDescriptionAttributeId,
      };
    }
    paintParisCategories();
    paintParisVariantAttributes();
    syncCategorySearchControls();
    const tasks = [
      selectCategory(candidate, { skipParisFamily: true }),
      loadParisCategories(request),
      loadParisVariantAttributes(request),
    ];
    await Promise.all(tasks);
    if (!parisFamilyContextCurrent(request, candidate.category_id, state.targetAccountKey)) return;
    if (changed && state._parisRecoveryAttributeMigration) {
      const migration = state._parisRecoveryAttributeMigration;
      const result = migrateParisRecoveryAttributes({
        ...migration, productSchema: state.parisProductSchema, variantSchema: state.parisVariantSchema,
      });
      state.attributes = result.attributes;
      state.attributeSources = result.attributeSources;
      state.variationAttributes = result.variationAttributes;
      state.variationAttributeSources = result.variationAttributeSources;
      state.variationDims = parisVariationDims(state.parisVariantSchema, result.variationDims);
      state.parisDescriptionAttributeId = result.descriptionAttributeId;
      delete state._parisRecoveryAttributeMigration;
      setNotice("已保留标题、描述、图片与价格/数量。只有属性 ID、类型一致且仍符合新类目允许值的填写会保留；请审核并补齐新类目的必填项。", "editor");
    }
    paintCategoryAttributes($("category-attributes"));
    paintParisVariantAttributes();
    paintSteps();
    syncCategorySearchControls();
    if (state.parisClassification && state.parisVariantStatus === "success"
        && state.loadedCategoryId === state.category?.category_id && state.step === 2) {
      void startOptionalAttributeAnalysis();
    }
  }

  function selectParisClassification(categoryId, { reloadEligibility = true } = {}) {
    const option = state.parisCategories.find((item) => item?.category_id === categoryId && item.is_selectable === true);
    if (!option) return;
    const changed = state.parisClassification?.category_id !== option.category_id;
    if (changed) {
      publishRecoveryContextChanged(state);
      const current = clearAiSourcedAttributeValues({ attributes: state.attributes,
        attributeSources: state.attributeSources, variationAttributes: state.variationAttributes,
        variationAttributeSources: state.variationAttributeSources });
      state.attributes = current.attributes;
      state.attributeSources = current.attributeSources;
      state.variationAttributes = current.variationAttributes;
      state.variationAttributeSources = current.variationAttributeSources;
      invalidateOptionalAi();
    }
    state.parisClassification = {
      category_id: option.category_id,
      name: typeof option.name === "string" ? option.name : "",
      path: typeof option.path === "string" ? option.path : "",
    };
    if (changed) invalidateParisPricingEligibility({ load: false });
    if (reloadEligibility && !parisPricingEligibilityMatches({ categoryId: option.category_id,
      eligibilityCategoryId: state.parisPricing.eligibilityCategoryId,
      eligibleChannelIds: state.parisPricing.eligibleChannelIds })
        && !(state.parisPricing.status === "loading"
          && state.parisPricing.loadingCategoryId === option.category_id)) {
      void loadParisPricingOptions(state.targetAccountKey, option.category_id);
    }
    paintParisCategories();
    paintCategoryAttributes($("category-attributes"));
    paintParisVariantAttributes();
    paintSteps();
    syncCategorySearchControls();
    if (changed && state.step === 2 && state.loadedCategoryId === state.category?.category_id
        && state.parisVariantStatus === "success") void startOptionalAttributeAnalysis();
  }

  function focusParisCategoryAssistance() {
    const target = $("category-attributes") || $("plan-category-block");
    if (!target) return;
    target.setAttribute("tabindex", "-1");
    target.scrollIntoView({ behavior: "smooth", block: "start" });
    target.focus({ preventScroll: true });
  }

  function paintParisFamilyOptions(candidates, searchedAt = "", recommendedCategoryId = "") {
    const host = $("paris-family-options");
    if (!host) return;
    const rows = Array.isArray(candidates) ? candidates : [];
    parisFamilyCandidateRows = rows;
    const families = new Map();
    for (const row of rows) {
      if (!row || !isOpaqueToken(row.category_id)) continue;
      const familyId = isOpaqueToken(row.family_id) ? row.family_id : row.category_id;
      const familyName = isOpaqueToken(row.family_id)
        ? (row.family_name || "Paris 商品家族") : (row.name || "Paris 商品家族");
      const current = families.get(familyId) || { category_id: familyId, name: familyName, leaves: [], recommended: false };
      if (isOpaqueToken(row.family_id) && isOpaqueToken(row.category_id)) {
        current.leaves.push(row);
        if (row.category_id === recommendedCategoryId) current.recommended = true;
      }
      families.set(familyId, current);
    }
    parisFamilyCandidates = [...families.values()];
    parisFamilyCandidateSearchTime = searchedAt;
    const input = $("paris-family-search");
    const query = (input?.value || "").trim().toLocaleLowerCase();
    const visible = parisFamilyCandidates.filter((family) => !query
      || `${family.name} ${family.category_id}`.toLocaleLowerCase().includes(query));
    clearNode(host);
    if (state.parisRecoveryCategoryPicker) {
      paintParisRecoveryCategoryOptions(host, rows, searchedAt, recommendedCategoryId);
      return;
    }
    if (!parisFamilyCandidates.length) {
      host.append(el("p", { class: "state-line muted", text: "暂无家族候选。请分析推荐或手动搜索官方类目。" }));
      return;
    }
    if (!visible.length) {
      host.append(el("p", { class: "state-line muted", text: "没有匹配的家族，请更换搜索词。" }));
      return;
    }
    const count = el("p", { class: "hint muted paris-family-count", role: "status", text:
      `${searchedAt ? `搜索时间 ${formatDateTime(searchedAt)} · ` : ""}显示 ${visible.length} / ${parisFamilyCandidates.length} 个官方家族` });
    host.append(count);
    for (const family of visible) {
      const selected = state.category?.category_id === family.category_id;
      const leafHint = family.leaves.length
        ? `推荐结果含 ${family.leaves.length} 个具体类目` : "选择后读取该家族的具体类目";
      const option = button(`${family.name} · ${leafHint}`, "paris-family-option", () => {
        if (state.categorySearchBusy || state.categoryRecommendationBusy) return;
        const picker = $("paris-family-picker");
        if (picker) picker.open = false;
        if (family.recommended) {
          const panel = $("category-adjustment-panel");
          if (panel) panel.open = false;
        }
        void selectParisFamily(family);
      }, { "aria-pressed": selected ? "true" : "false", "data-paris-family-id": family.category_id });
      if (family.recommended) option.classList.add("category-candidate-recommended");
      host.append(option);
    }
    syncCategorySearchControls();
  }

  function categoryRejectionReasonZh(reason) {
    const labels = {
      category_invalid: "平台判定该类目无效或不可用",
      category_not_found: "平台未找到该类目",
      invalid_category: "平台拒绝该类目",
      category_validation_failed: "类目校验未通过",
      family_invalid: "平台判定该商品家族无效",
      family_not_found: "平台未找到该商品家族",
      invalid_family: "平台拒绝该商品家族",
      family_validation_failed: "商品家族校验未通过",
      category_family_unavailable: "该类目不适用于此商品家族",
    };
    return labels[reason] || "平台返回明确的类目或家族校验拒绝";
  }

  function paintParisRecoveryCategoryOptions(host, candidates, searchedAt = "", recommendedCategoryId = "") {
    const history = Array.isArray(recoveryPreview.data?.category_rejection_history)
      ? recoveryPreview.data.category_rejection_history : [];
    const search = ($("paris-family-search")?.value || "").trim().toLocaleLowerCase();
    const valid = candidates.filter((row) => row && isOpaqueToken(row.family_id)
      && isOpaqueToken(row.category_id) && typeof row.official_path === "string" && row.official_path.trim());
    if (!valid.length) {
      host.append(el("p", { class: "state-line muted", role: "status",
        text: "当前没有完整的家族与叶子类目候选；可重试推荐或展开下方手动查询。" }));
      return;
    }
    const visible = search ? valid.filter((row) => [
      row.family_id, row.family_name, row.category_id, row.category_name, row.official_path,
    ].some((value) => typeof value === "string" && value.toLocaleLowerCase().includes(search))) : valid;
    const familyIntro = $("paris-classification")?.querySelector(":scope > .hint");
    if (familyIntro) familyIntro.textContent = "每行都是完整的商品家族与具体类目；单击候选即可同时选择两者。";
    const familySummary = $("paris-family-summary");
    if (familySummary) familySummary.textContent = state.parisClassification
      ? `当前已选：${state.parisClassification.path || state.parisClassification.category_id}。核对后继续审核下方属性。`
      : "请在上方单击一条完整候选。";
    const familySearchHint = $("paris-family-search-hint");
    if (familySearchHint) familySearchHint.textContent = "输入名称、家族、类目或路径片段，筛选下方完整候选。";
    if (!visible.length) {
      host.append(el("p", { class: "state-line muted", role: "status", text: "没有匹配的完整家族与类目候选，请修改搜索词。" }));
      return;
    }
    host.append(el("p", { class: "hint muted", role: "status", text:
      (search ? "筛选后显示 " + visible.length + " / " + valid.length + " 条。" : "")
      + (searchedAt ? "官方候选读取时间 " + formatDateTime(searchedAt) + "。" : "候选来自当前官方类目目录。")
      + "站点资格未按每个候选预读；选择后将读取所选类目的资格。" }));
    if (state.parisRecoveryRecommendationReason) {
      const reason = state.parisRecoveryRecommendationReason.replace(/^推荐理由\s*[:：]\s*/, "");
      host.append(el("p", { class: "category-recommendation-reason", text:
        "推荐理由：" + reason }));
    }
    const hasRejection = (candidate) => history.some((item) => item.channel_account_key === state.targetAccountKey
      && item.product_key === state.targetProductKey && item.family_id === candidate.family_id
      && item.category_id === candidate.category_id);
    visible.sort((left, right) => Number(hasRejection(left)) - Number(hasRejection(right))
      || Number(right.category_id === recommendedCategoryId) - Number(left.category_id === recommendedCategoryId));
    for (const candidate of visible) {
      const recommended = candidate.category_id === recommendedCategoryId;
      const selected = state.category?.category_id === candidate.family_id
        && state.parisClassification?.category_id === candidate.category_id;
      const rejected = history.filter((item) => item.channel_account_key === state.targetAccountKey
        && item.product_key === state.targetProductKey && item.family_id === candidate.family_id
        && item.category_id === candidate.category_id);
      const row = el("article", { class: `paris-recovery-candidate${recommended ? " is-recommended" : ""}${rejected.length ? " has-rejection" : ""}` });
      const identity = el("div", { class: "paris-recovery-candidate-copy" }, [
        el("strong", { text: `${candidate.family_name || candidate.family_id} · ${candidate.category_name || candidate.category_id}` }),
        el("span", { class: "candidate-path", text: candidate.official_path }),
        el("span", { class: "hint muted", text: selected && state.parisPricing.status === "success"
          && state.parisPricing.eligibilityCategoryId === candidate.category_id
          ? `站点资格：已读取，${(state.parisPricing.stores || []).filter((store) => state.parisPricing.eligibleStoreIds.includes(store.id)).map((store) => store.name).join("、") || "没有可发布站点"}`
          : selected && state.parisPricing.status === "loading" ? "站点资格：正在读取…"
            : selected && state.parisPricing.status === "error" ? `站点资格：读取失败（${state.parisPricing.error || "未知错误"}）`
              : "站点资格：尚未读取（未知）" }),
        ...(recommended ? [el("span", { class: "category-recommendation-badge", text: "推荐候选 · 需人工确认" })] : []),
        ...(selected ? [el("span", { class: "category-recommendation-accepted", text: "当前已选择" })] : []),
      ]);
      if (rejected.length) {
        const mostRecent = rejected.at(-1);
        identity.append(el("span", { class: "paris-recovery-rejection", text:
          "此账号此商品曾因类目被拒 " + rejected.length + " 次；最近 "
          + formatDateTime(mostRecent.occurred_at) + "：" + categoryRejectionReasonZh(mostRecent.reason) }));
      }
      const select = button(selected ? "当前选择" : "选择家族与具体类目", selected ? "button button-ghost" : "button button-primary", async () => {
        if (state.categorySearchBusy || state.categoryRecommendationBusy) return;
        if (selected) return;
        select.disabled = true;
        select.textContent = "正在复核并读取资格…";
        const applied = await confirmParisRecommendation(candidate);
        if (applied) {
          const pricingPromise = state.parisPricing.loadingPromise;
          if (pricingPromise) await pricingPromise;
          paintCandidates(parisFamilyCandidateRows, parisFamilyCandidateSearchTime, state.categoryRecommendationId);
        } else {
          select.disabled = false;
          select.textContent = "选择家族与具体类目";
        }
      }, { "data-paris-recovery-category": candidate.category_id,
        "aria-label": `选择 ${candidate.family_name || candidate.family_id}，${candidate.official_path}` });
      row.append(identity, select);
      host.append(row);
    }
  }

  function syncParisCategoryControls() {
    const paris = isParisTarget();
    const familySearchLabel = document.querySelector('label[for="category-search-input"]');
    const searchHint = $("category-search-hint");
    const searchButton = $("category-search-btn");
    const recommendationButton = $("category-ai-recommend");
    const suggestButton = $("category-ai-suggest");
    const recommendationTerms = $("category-recommendation-terms");
    const recommendationTermsGroup = recommendationTerms?.closest(".field-group");
    const adjustmentSummary = $("category-adjustment-panel")?.querySelector("summary");
    const adjustmentPanel = $("category-adjustment-panel");
    const familyPanel = $("paris-classification");
    if (familyPanel) familyPanel.hidden = !paris;
    const recoveryPicker = paris && state.parisRecoveryCategoryPicker === true;
    const familyIntro = familyPanel?.querySelector(":scope > .hint");
    if (familyIntro) familyIntro.textContent = recoveryPicker
      ? "候选已包含完整家族与具体类目；选择一行即可同时应用两者。"
      : "先选官方商品家族，再确认该家族可发布的具体类目；两者分别保存。";
    const familySummary = $("paris-family-picker-summary");
    if (familySummary) familySummary.textContent = recoveryPicker
      ? "完整家族与类目候选" : "选择官方商品家族";
    const familyPicker = $("paris-family-picker");
    if (familyPicker && recoveryPicker) familyPicker.open = true;
    const leafStatus = $("paris-categories-status");
    if (leafStatus) leafStatus.hidden = recoveryPicker;
    const leafSelect = $("paris-category-select");
    const leafGroup = leafSelect?.closest(".field-group");
    if (leafGroup) leafGroup.hidden = recoveryPicker;
    const leafRetry = $("paris-categories-retry");
    if (leafRetry && recoveryPicker) leafRetry.hidden = true;
    const productAttributes = $("category-attributes");
    if (productAttributes) productAttributes.hidden = paris && !state.parisClassification;
    const variantAttributes = $("paris-variant-attributes");
    if (variantAttributes) variantAttributes.hidden = !paris || !state.parisClassification;
    if (familySearchLabel) familySearchLabel.textContent = paris ? "官方商品家族关键词" : "商品关键词";
    if (searchHint) searchHint.textContent = recoveryPicker
      ? "下方每行包含完整家族与类目，一次选择即可；曾被拒绝的候选会标注原因。"
      : paris ? "搜索结果是官方商品家族。选择家族后，再选择其下官方标记为可发布的具体类目。"
      : "可修改关键词。搜索建议与类目推荐仅供参考，确认后才应用正式类目；不参与标题、描述等发布内容。";
    if (searchButton) searchButton.textContent = paris ? "搜索商品家族" : "搜索官方候选";
    if (recommendationButton) recommendationButton.textContent = paris ? "推荐 Paris 家族与类目" : "分析推荐类目";
    if (recommendationButton) recommendationButton.hidden = false;
    if (recommendationTermsGroup) recommendationTermsGroup.hidden = false;
    if (adjustmentSummary && paris) adjustmentSummary.textContent = "搜索 Paris 官方商品家族";
    if (adjustmentPanel && paris && !state.category) adjustmentPanel.open = true;
    for (const id of ["category-recommendation-loading", "category-recommendation-status",
      "category-same-product-reference", "category-recommendation-result",
      "category-recommendation-search-results"]) {
      const node = $(id);
      if (!node) continue;
      if (id === "category-same-product-reference") node.hidden = false;
      else if (id === "category-recommendation-loading") {
        node.hidden = !(state.categoryRecommendationBusy || state.categorySearchTermSuggestionBusy);
      } else if (id === "category-recommendation-status") {
        node.hidden = !node.textContent.trim();
      } else node.hidden = !node.childNodes.length;
    }
    if (suggestButton) {
      suggestButton.hidden = false;
      suggestButton.textContent = paris ? "补充家族搜索词建议" : "补充搜索词建议";
    }
  }

  function syncCategorySearchControls() {
    const input = $("category-search-input");
    const recommendationTerms = $("category-recommendation-terms");
    const button = $("category-search-btn");
    const suggestButton = $("category-ai-suggest");
    const recommendButton = $("category-ai-recommend");
    const host = $("category-candidates");
    const loading = $("category-search-loading");
    const recommendationLoading = $("category-recommendation-loading");
    const busy = state.categorySearchBusy || state.categoryRecommendationBusy || state.categorySearchTermSuggestionBusy
      || state.parisCategoriesStatus === "loading" || state.parisVariantStatus === "loading";
    const currentSummary = $("category-current-summary");
    if (currentSummary) {
      currentSummary.textContent = state.category?.category_id
        ? (isParisTarget()
      ? `当前商品家族：${state.category.name || "已选官方商品家族"}`
          : `当前已选类目：${state.category.name || state.category.category_id} · ${state.category.category_id}`)
        : isParisTarget()
          ? "系统将推荐 Paris 商品家族与具体类目，请核对后确认。"
          : "当前尚未选择类目。";
      currentSummary.classList.toggle("has-category", Boolean(state.category?.category_id));
    }
    if (button) button.disabled = busy || !(input && input.value.trim());
    if (suggestButton) suggestButton.disabled = busy;
    if (recommendButton) recommendButton.disabled = busy || !state.targetAccountKey
      || !state.targetProductKey || !state.targetRevision;
    if (input) input.disabled = busy;
    if (recommendationTerms) recommendationTerms.disabled = busy;
    if (loading) loading.hidden = !state.categorySearchBusy;
    if (recommendationLoading) {
      const searchingTerms = state.categorySearchTermSuggestionBusy;
      const selectingParisFamily = isParisTarget()
        && (state.parisCategoriesStatus === "loading" || state.parisVariantStatus === "loading");
      const active = state.categoryRecommendationBusy || selectingParisFamily || searchingTerms;
      const label = recommendationLoading.querySelector("span:last-child");
      if (label) label.textContent = searchingTerms ? "正在整理搜索词建议…"
        : selectingParisFamily ? "正在核对官方家族与具体类目并载入属性…"
          : "正在分析商品事实并推荐官方类目…";
      recommendationLoading.hidden = !active;
    }
    if (host) {
      if (busy) host.setAttribute("aria-busy", "true");
      else host.removeAttribute("aria-busy");
      host.querySelectorAll("input[name='category_candidate']").forEach((node) => {
        node.disabled = busy || Boolean(node.closest(".category-candidate-recommended"));
      });
      host.querySelectorAll("[data-category-recommendation-confirm]").forEach((node) => {
        node.disabled = busy || state.categoryRecommendationConfirmedId === state.categoryRecommendationId;
      });
    }
    const parisOptions = $("paris-family-options");
    if (parisOptions) {
      if (busy) parisOptions.setAttribute("aria-busy", "true");
      else parisOptions.removeAttribute("aria-busy");
      parisOptions.querySelectorAll(".paris-family-option").forEach((node) => { node.disabled = busy; });
    }
    const result = $("category-recommendation-result");
    if (result) result.querySelectorAll("[data-category-recommendation-confirm]").forEach((node) => {
      node.disabled = busy || state.categoryRecommendationConfirmedId === state.categoryRecommendationId;
    });
    syncParisCategoryControls();
  }

  function invalidateCategoryRecommendation() {
    categoryRecommendationRequest++;
    state.categoryRecommendationBusy = false;
    const previousRecommendationId = state.categoryRecommendationId;
    state.categoryRecommendationId = "";
    state.categoryRecommendationConfirmedId = "";
    const loading = $("category-recommendation-loading");
    const status = $("category-recommendation-status");
    const searchResults = $("category-recommendation-search-results");
    const result = $("category-recommendation-result");
    if (loading) loading.hidden = true;
    if (status) { status.hidden = true; clearNode(status); }
    if (searchResults) { searchResults.hidden = true; clearNode(searchResults); }
    if (result) { result.hidden = true; clearNode(result); }
    const candidates = $("category-candidates");
    if (candidates && previousRecommendationId) {
      candidates.querySelectorAll(".category-candidate-recommended").forEach((node) => {
        const input = node.querySelector("input[name='category_candidate']");
        if (input && input.value === previousRecommendationId) {
          node.classList.remove("category-candidate-recommended");
          node.querySelectorAll(".category-recommendation-badge").forEach((badge) => badge.remove());
        }
      });
    }
    syncCategorySearchControls();
  }

  function invalidateCategorySearch() {
    categorySearchRequest++;
    state.categorySearchBusy = false;
    invalidateCategoryRecommendation();
    syncCategorySearchControls();
  }

  function invalidateCategorySuggestion() {
    categorySuggestionRequest++;
    state.categorySearchTermSuggestionBusy = false;
    const host = $("ai-suggestion-host");
    if (host) { clearNode(host); host.hidden = true; }
    const status = $("category-recommendation-status");
    if (status) { status.hidden = true; clearNode(status); }
    syncCategorySearchControls();
  }

  function clearCategoryCandidates() {
    const host = $("category-candidates");
    if (host) {
      clearNode(host);
      host.append(el("p", { class: "state-line muted", text: "尚无候选。分析推荐或手动搜索后，可在此比较官方候选。" }));
    }
    if (isParisTarget()) {
      parisFamilyCandidateRows = [];
      paintParisFamilyOptions([], "");
    }
  }

  function clearAiSuggestedCategoryTerms() {
    const field = $("category-recommendation-terms");
    const oldTerms = new Set((state.categoryRecommendationAiTerms || [])
      .map((term) => typeof term === "string" ? term.trim().toLocaleLowerCase() : "").filter(Boolean));
    if (field && oldTerms.size) {
      field.value = (field.value || "").split(/\r?\n/)
        .filter((term) => !oldTerms.has(term.trim().toLocaleLowerCase())).join("\n");
    }
    state.categoryRecommendationAiTerms = [];
    invalidateCategoryRecommendation();
  }

  function clearAllCategoryRecommendationTerms() {
    const field = $("category-recommendation-terms");
    if (field) field.value = "";
    state.categoryRecommendationAiTerms = [];
    invalidateCategoryRecommendation();
  }

  function appendAiSuggestedCategoryTerms(suggestions) {
    const field = $("category-recommendation-terms");
    if (!field) return;
    const existing = (field.value || "").split(/\r?\n/).filter((term) => term.trim());
    const seen = new Set(existing.map((term) => term.trim().toLocaleLowerCase()));
    const appended = [];
    for (const text of suggestions) {
      if (typeof text !== "string" || !text.trim()) continue;
      const term = text.trim();
      const key = term.toLocaleLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      existing.push(term);
      appended.push(term);
    }
    field.value = mergeCategorySearchTerms(existing, appended).join("\n");
    const tracked = new Set((state.categoryRecommendationAiTerms || []).map((term) => term.toLocaleLowerCase()));
    state.categoryRecommendationAiTerms = [...(state.categoryRecommendationAiTerms || []),
      ...appended.filter((term) => !tracked.has(term.toLocaleLowerCase()))];
    invalidateCategoryRecommendation();
  }

  function setNotice(text, kind = "") {
    noticeNode.textContent = text;
    noticeNode.hidden = !text;
    noticeNode.className = "notice" + (kind ? ` notice-${kind}` : "");
  }

  function isListingCopyBusy() {
    return state.listingCopy.status === "loading";
  }

  function isAttributeAnalysisBusy() {
    return state.attributeAnalysisBusy === true || state.optionalAi.status === "loading"
      || state.attributeEvidence.status === "loading" || Boolean(state.schemaLoadingFor);
  }

  function syncAttributeAnalysisBusy() {
    const busy = isAttributeAnalysisBusy();
    const pane = $("plan-step-2");
    const content = $("plan-step-2-content");
    const overlay = $("attribute-analysis-overlay");
    if (pane) {
      if (busy) pane.setAttribute("aria-busy", "true");
      else pane.removeAttribute("aria-busy");
    }
    if (content) content.inert = busy;
    if (overlay) overlay.hidden = !busy;
    const status = $("attribute-analysis-status");
    if (status && busy) {
      status.textContent = state.optionalAi.status === "loading"
        ? state.optionalAi.taskId ? "属性辅助任务已提交，正在后台分析商品属性；发布内容已锁定，请等待…"
          : "AI 正在分析商品属性，发布内容已锁定，请等待…"
        : "正在准备属性证据预览，发布内容已锁定，请等待…";
    }
    // Evidence-preview failures can return before the next full wizard repaint.
    // Keep navigation in sync with the released busy state immediately.
    const prevBtn = $("wizard-prev");
    const nextBtn = $("wizard-next");
    if (prevBtn) prevBtn.disabled = busy || isListingCopyBusy();
    if (nextBtn) nextBtn.disabled = ((state.step === 1 || state.step === 2)
      && (busy || isListingCopyBusy()))
      || (state.step === 1 && isFirstStepReadPending());
  }

  function paintSteps() {
    for (const s of WIZARD_STEPS) {
      const li = document.querySelector(`.wizard-step[data-wizard-step="${s.step}"]`);
      if (!li) continue;
      li.classList.toggle("is-done", s.step < state.step);
      if (s.step === state.step) li.setAttribute("aria-current", "step");
      else li.removeAttribute("aria-current");
    }
    const prevBtn = $("wizard-prev");
    const nextBtn = $("wizard-next");
    const attributeBusy = isAttributeAnalysisBusy();
    prevBtn.hidden = state.step === 1;
    nextBtn.hidden = state.step === 4;
    prevBtn.disabled = attributeBusy || isListingCopyBusy();
    nextBtn.disabled = ((state.step === 1 || state.step === 2)
      && (attributeBusy || isListingCopyBusy()))
      || (state.step === 1 && isFirstStepReadPending());
    for (const pane of document.querySelectorAll(".wizard-pane")) {
      pane.hidden = pane.dataset.wizardPane !== String(state.step);
    }
    $("wizard-hint").textContent = wizardHint();
    nextBtn.textContent = state.step === 3 && caps.canWrite
      ? (isFixedBundle() ? "确认手工套装售价并下一步" : "保存渠道售价并下一步") : "下一步";
    syncAttributeAnalysisBusy();
  }

  function wizardHint() {
    if (state.step === 1 && isFirstStepReadPending()) return "正在载入发布目标所需资料，请稍候…";
    if (state.step === 1) return "确认发布目标（渠道账号 + 商品）后进入内容编辑。";
    if (state.step === 2) return "内容为原语言（es-CL）文案；正式类目 ID 与属性值由你确认。";
    if (state.step === 3) return "数值只来自你的显式输入；确认后会冻结这些数值。";
    return "";
  }

  function isFirstStepReadPending() {
    return Boolean(state.accountCheckLoading || state.productLoading || state.publishContextLoading
      || (isParisTarget() && state.parisMeasurementsStatus === "loading"));
  }

  const parisAutoCategoryAttempts = new Set();
  function maybeAutoRecommendParisCategory() {
    if (!isParisTarget() || state.mode !== "new" || state.planView || state.category
        || publishRecoveryBlocksAutomaticAi(state)
        || !state.targetAccountKey || !state.targetProductKey || !state.targetRevision) return;
    const key = JSON.stringify([state.targetAccountKey, state.targetProductKey, state.targetRevision]);
    if (parisAutoCategoryAttempts.has(key)) return;
    parisAutoCategoryAttempts.add(key);
    void analyzeRecommendedCategory();
  }

  function gotoStep(step, { restoring = false } = {}) {
    if (!restoring && (isAttributeAnalysisBusy() || isListingCopyBusy())) return;
    const previousStep = state.step;
    state.step = step;
    if (previousStep === 2 && step !== 2) suspendOptionalAi();
    if (step === 3) {
      syncStep3Rows();
      paintParisPricingOptions();
    }
    if (step === 4) paintStep4();
    // Navigation changes the recovery checkpoint. Persist it before starting
    // asynchronous analysis/copy work so a quick refresh can resume this step.
    schedulePublishRecovery(false, true);
    if (step === 2) {
      ensureContentPainted();
      // VLM 建议在后台运行，不阻塞导航或人工填写。
      if (state.categorySchema.length > 0) void startOptionalAttributeAnalysis();
    }
    paintSteps();
    if (step === 2) {
      maybeAutoRecommendParisCategory();
      void maybeAutoGenerateListingCopy();
    }
    document.querySelector(".wizard-pane").scrollIntoView({ block: "start", behavior: "smooth" });
  }

  function bindStepNav() {
    $("plan-title-input")?.addEventListener("input", () => {
      state.contentEditVersion++;
      state.listingCopy.manuallyEdited = true;
      refreshPackagingTextPreview();
    });
    $("plan-description-input")?.addEventListener("input", () => {
      state.contentEditVersion++;
      state.listingCopy.manuallyEdited = true;
      refreshPackagingTextPreview();
    });
    document.addEventListener("input", (event) => {
      if (event.target?.matches?.("#plan-title-input, #plan-description-input, [data-field], [data-sku], [data-attr], [data-var-sku][data-var-attr], [data-paris-store-price]")) schedulePublishRecovery(true);
    });
    document.addEventListener("change", (event) => {
      if (event.target?.matches?.(".member-check, #plan-hero-select, #plan-mode-variations, #plan-mode-per-sku, #paris-category-select, #paris-description-attribute-select, #paris-store-price-select, #paris-price-type-select, #paris-same-price, [data-paris-store-site], [data-field], [data-sku], [data-attr], [data-var-sku][data-var-attr], [data-paris-dim]")) schedulePublishRecovery(true);
    });
    $("plan-copy-optimize")?.addEventListener("click", () => { void requestListingCopy({ manual: true }); });
    $("wizard-prev").addEventListener("click", () => {
      if (state.confirmed) return;
      if (state.inFlight) return; // 保存期间禁止切换步骤
      if (isAttributeAnalysisBusy()) return;
      if (state.step > 1) gotoStep(state.step - 1);
    });
    $("wizard-next").addEventListener("click", async () => {
      if (state.confirmed) return;
      if (state.inFlight) return; // 保存期间禁止重复操作
      if (isAttributeAnalysisBusy() || isListingCopyBusy()) return;
      // 默认勾选也必须在校验前收集，不能依赖用户触发 change。
      if (state.step === 2) syncSelectionsFromContent();
      const issue = currentStepIssue();
      if (issue) {
        const message = `暂时无法进入下一步：${issue}`;
        setNotice(message, "editor");
        $("wizard-hint").textContent = message;
        return;
      }
      if (state.step === 3 && caps.canWrite && !await saveSelectedChannelPrices()) return;
      setNotice("");
      gotoStep(state.step + 1);
    });
  }

  function currentStepIssue() {
    if (state.step === 1) {
      if (state.planView) return ""; // 已存在计划的发布目标锁定，不需重选
      if (!state.targetAccount || !state.targetProductKey) return "请选择渠道账号与商品。";
      if (!state.accountCheckReady) return "渠道账号检查尚未完成，请稍候。";
      if (!state.productLoaded) return "商品数据尚未载入完成，请稍候再点下一步。";
      if (!state.publishContextReady) return "正在读取该账号的已发布资料，请稍候。";
      return "";
    }
    if (state.step === 2) return contentIssues().join("；");
    if (state.step === 3) return step3Issues().join("；");
    return "";
  }

  function ensureContentPainted() {
    // 进入第 2 步前保证成员/主图选项已渲染（恢复草稿时由 initResume 完成）
    const body = $("plan-members-body");
    if (state.options.length > 0 && body && body.childNodes.length === 0) {
      paintContent();
    }
  }

  function firstWorkspaceThumbnailSha(workspace) {
    const styles = workspace && Array.isArray(workspace.styles) ? workspace.styles : [];
    for (const style of styles) {
      if (style && style.status && style.status !== "active") continue;
      const variants = style && Array.isArray(style.variants) ? style.variants : [];
      for (const variant of variants) {
        if (variant && variant.status && variant.status !== "active") continue;
        const media = variant && Array.isArray(variant.detail_media)
          ? variant.detail_media : [];
        for (const asset of media) {
          const sha = asset && typeof asset.sha256 === "string" ? asset.sha256 : "";
          if (SHA256_RE.test(sha)) return sha;
        }
      }
    }
    return "";
  }

  function previewItemWithWorkspace(item, workspace) {
    const productKey = item && isOpaqueToken(item.product_key)
      ? item.product_key
      : (workspace && isOpaqueToken(workspace.product_key) ? workspace.product_key : "");
    if (!productKey) return null;
    const sha = item && SHA256_RE.test(item.thumbnail_sha256 || "")
      ? item.thumbnail_sha256 : firstWorkspaceThumbnailSha(workspace);
    return {
      ...(item || {}),
      product_key: productKey,
      name: (item && item.name) || (workspace && workspace.product_name) || productKey,
      revision_id: (item && item.revision_id) || (workspace && workspace.revision_id) || "",
      thumbnail_sha256: sha,
      thumbnail_url: sha
        ? `/api/v1/products/${encodeURIComponent(productKey)}/gallery/${sha}` : "",
    };
  }

  function paintProductPreview(item, workspace = null) {
    const host = $("plan-product-preview");
    if (!host) return;
    clearNode(host);
    const preview = previewItemWithWorkspace(item, workspace);
    if (!preview) {
      host.hidden = true;
      return;
    }
    host.hidden = false;
    const image = preview.thumbnail_url
      ? el("img", { class: "product-preview-image", src: preview.thumbnail_url,
        alt: preview.name || preview.product_key })
      : el("span", { class: "product-preview-placeholder", text: "暂无图" });
    if (image.tagName === "IMG") {
      image.addEventListener("error", () => {
        const fallback = el("span", { class: "product-preview-placeholder", text: "暂无图" });
        image.replaceWith(fallback);
      }, { once: true });
    }
    host.append(image, el("div", { class: "product-preview-copy" }, [
      el("p", { class: "product-preview-name", text: preview.name || preview.product_key }),
      el("p", { class: "product-preview-meta", text: `商品 ${preview.product_key} · Revision ${preview.revision_id || "待读取"}` }),
    ]));
  }

  function publishedSources() {
    return publishedSourceRows(state.publishContext || {});
  }

  function hasCurrentCategoryPublishedSource() {
    if (!state.packagingId || !state.historicalPrefill || !state.category?.category_id || !state.publishingSourceId) return false;
    const source = publishedSources().find((item) => item.plan.plan_id === state.publishingSourceId);
    return source?.plan?.content?.category_id === state.category.category_id;
  }

  function paintPublishedContext() {
    const host = $("plan-published-context");
    if (!host) return;
    clearNode(host);
    const listings = Array.isArray(state.publishContext?.listings) ? state.publishContext.listings : [];
    const unknownPackagingCount = listings.filter((listing) => listing.packaging_known !== true).length;
    const sources = publishedSources();
    host.hidden = false;
    const summary = el("p", { class: "publish-context-summary",
      text: !state.targetAccountKey
        ? "选择店铺后查看该账号的已发布资料。"
        : !state.targetProductKey
        ? "选择商品后读取该账号的已发布资料。"
        : !state.accountCheckLoading && !state.accountCheckReady
        ? "店铺检查未完成，已发布资料未知；请重新选择店铺后重试。"
        : state.publishContextFailed
        ? "已发布资料读取失败，数量未知；请重新选择店铺后重试。"
        : !state.publishContextReady
        ? "正在读取该账号的已发布资料…"
        : state.publishContext?.unavailable
        ? "已发布链接读取失败，当前数量未知；可继续填写发布计划。"
        : `此店铺已有 ${listings.length} 个已发布或关联链接（仅供参考，可继续发布）${unknownPackagingCount ? `；${unknownPackagingCount} 个链接的包装来源未知` : ""}。` });
    host.append(summary);
    if (listings.length) {
      const details = el("details", { class: "publish-context-links" }, [el("summary", { text: "展开已发布链接" })]);
      const list = el("ul");
      for (const listing of listings) {
        const lifecycle = lifecycleZh(listing.lifecycle_status || "");
        const link = el("a", { href: `/channel/listings/${encodeURIComponent(listing.channel_account_key)}/${encodeURIComponent(listing.listing_key)}`,
          text: `${listing.external_listing_id} · ${lifecycle}` });
        list.append(el("li", {}, [link]));
      }
      details.append(list); host.append(details);
    }
    const selectedSource = selectPublishedPrefillSource(sources, {
      packagingId: state.packagingId,
      categoryId: state.category?.category_id || "",
      explicitSourceId: state.publishingSourceExplicit ? state.publishingSourceId : "",
      explicitSelection: state.publishingSourceExplicit,
    });
    if (sources.length > 1) {
      const select = el("select", { id: "plan-published-source-select", "aria-label": "选择已发布资料来源" });
      select.append(el("option", { value: "", text: "选择一条已发布资料作为预填来源" }));
      for (const source of sources) {
        const id = source.plan.plan_id;
        const status = lifecycleZh(source.listing.lifecycle_status || "");
        const date = String(source.plan.created_at || "").slice(0, 10);
        select.append(el("option", { value: id, text: `历史发布资料 · ${id} · ${date} · ${status}` }));
      }
      select.value = selectedSource?.plan?.plan_id || "";
      select.addEventListener("change", () => {
        invalidateListingCopyForContentSourceChange();
        state.publishingSourceId = select.value;
        state.publishingSourceExplicit = true;
        const contextRequest = ++publishingContextRequest;
        invalidateOptionalAi();
        clearPublishedPrefill();
        const source = sources.find((item) => item.plan.plan_id === select.value) || null;
        if (!state.publishContextReady && state.accountCheckReady && state.productLoaded) {
          void loadPublishedContextForSelection(productSelectionRequest, { reuseContext: !!state.publishContext });
        } else if (source) void applyPublishedSource(source, productSelectionRequest, contextRequest);
        else { paintContent(); paintCategoryAttributes($("category-attributes")); }
      });
      host.append(el("label", { class: "publish-source-label" }, [el("span", { text: "复用已发布内容" }), select]));
    }
    if (sources.length) {
      if (selectedSource) {
        const date = String(selectedSource.plan.created_at || "").slice(0, 10);
        host.append(el("p", { class: "publish-source-origin", text:
          `预填来源：历史发布资料 · ${selectedSource.plan.plan_id} · ${date} · ${lifecycleZh(selectedSource.listing.lifecycle_status || "")}` }));
      }
      host.append(el("p", { class: "hint muted", text: "历史计划记录用于预填，不代表当前渠道页面内容；标题与描述请核对。" }));
      if (sources.length > 1) host.append(el("p", { class: "hint muted", text: "店铺有多条成功发布记录，可选择历史资料来源；类目冲突时请按本次计划选择。" }));
    }
  }

  function clearPublishedPrefill() {
    const previous = state.historicalPrefill;
    if (!previous) return;
    const title = $("plan-title-input");
    const description = $("plan-description-input");
    if (title && previous.title && title.value === previous.title) {
      title.value = state.productDraftBaseline?.title || ""; state.title = title.value;
    }
    if (description && previous.description && description.value === previous.description) {
      description.value = state.productDraftBaseline?.description || ""; state.description = description.value;
    }
    for (const [id, value] of Object.entries(previous.attributes || {})) {
      if (state.attributeSources[id] === "published_listing" && state.attributes[id] === value) {
        delete state.attributes[id]; delete state.attributeSources[id];
      }
    }
    for (const [sku, values] of Object.entries(previous.variationAttributes || {})) {
      for (const [id, value] of Object.entries(values)) {
        if (state.variationAttributeSources?.[sku]?.[id] === "published_listing"
            && state.variationAttributes?.[sku]?.[id] === value) {
          delete state.variationAttributes[sku][id];
          delete state.variationAttributeSources[sku][id];
        }
      }
    }
    state.historicalPrefill = null;
  }

  async function resolvePublishedContext(requestId) {
    const contextRequest = ++publishingContextRequest;
    if (state.planView) return;
    const sources = publishedSources();
    if (!sources.some((source) => source.plan.plan_id === state.publishingSourceId)) state.publishingSourceId = "";
    const categoryIds = publishedCategoryIds(sources, state.packagingId);
    if (!state.category && !state.planView && categoryIds.length === 1) {
      await selectCategory({ category_id: categoryIds[0], name: categoryIds[0] });
    }
    if (requestId !== productSelectionRequest || contextRequest !== publishingContextRequest || !state.targetProductKey) return;
    if (state.publishingSourceExplicit
        && !sources.some((source) => source.plan.plan_id === state.publishingSourceId)) {
      state.publishingSourceId = "";
      state.publishingSourceExplicit = false;
    }
    const source = selectPublishedPrefillSource(sources, {
      packagingId: state.packagingId,
      categoryId: state.category?.category_id || "",
      explicitSourceId: state.publishingSourceExplicit ? state.publishingSourceId : "",
      explicitSelection: state.publishingSourceExplicit,
    });
    if (source) {
      state.publishingSourceId = source.plan.plan_id;
      await applyPublishedSource(source, requestId, contextRequest);
    } else if (!state.publishingSourceExplicit) {
      state.publishingSourceId = "";
    }
    paintPublishedContext();
  }

  async function applyPublishedSource(source, requestId = productSelectionRequest,
    contextRequest = ++publishingContextRequest) {
    if (!source?.plan?.content || !state.productLoaded) return;
    const plan = source.plan;
    const accountKey = state.targetAccountKey;
    const packagingId = state.packagingId;
    const sourcePlanId = plan.plan_id;
    const isCurrent = () => requestId === productSelectionRequest
      && contextRequest === publishingContextRequest
      && state.targetAccountKey === accountKey
      && state.targetProductKey === plan.product_key
      && state.packagingId === packagingId
      && state.publishingSourceId === sourcePlanId;
    const content = plan.content;
    const previous = state.historicalPrefill || {};
    const sourceFixed = plan.packaging_kind === "fixed_bundle"
      || plan.members?.some((member) => member.packaging_kind === "fixed_bundle");
    const titleInput = $("plan-title-input");
    const descriptionInput = $("plan-description-input");
    const title = adjustPublishedText(content.title);
    const description = adjustPublishedText(content.description);
    const canReplace = (input, key) => input && (!input.value.trim() || input.value === previous[key]
      || input.value === state.productDraftBaseline?.[key]);
    let appliedTitle = previous.title || "";
    let appliedDescription = previous.description || "";
    if (canReplace(titleInput, "title")) {
      titleInput.value = title.text; state.title = title.text; appliedTitle = title.text;
    }
    if (canReplace(descriptionInput, "description")) {
      descriptionInput.value = description.text; state.description = description.text; appliedDescription = description.text;
    }
    applyParisMeasurementDescription();
    if (!state.category && !state.planView && content.category_id) {
      await selectCategory({ category_id: content.category_id, name: content.category_id });
      if (!isCurrent()) return;
    }
    const applicableCategory = state.category?.category_id === content.category_id;
    if (!applicableCategory) {
      state.historicalPrefill = { ...previous, title: appliedTitle, description: appliedDescription };
      setNotice("历史发布资料的类目与当前选择不同；只预填标题和描述，属性与尺码映射需要按当前类目重新核对。", "editor");
      paintContent();
      return;
    }
    const schemaIds = new Set((state.categorySchema || []).map((item) => item.attribute_id));
    for (const [id, value] of Object.entries(content.attributes || {})) {
      if (!schemaIds.has(id)) continue;
      if ((isFixedBundle() || sourceFixed) && !sameFixedPackaging(plan, selectedPackaging())
          && ["COLOR", "COLOR_FAMILY", "SIZE", "TALLA"].includes(id)) continue;
      const oldValue = previous.attributes?.[id];
      const sourceKind = state.attributeSources[id];
      const canReplaceAttribute = !state.attributes[id] || state.attributes[id] === oldValue
        || sourceKind === "published_listing"
        || ["product", "default_brand", "product_code", "sku_code", "missing"].includes(sourceKind);
      if (PACKAGE_ID_ATTRIBUTES.has(id) || state.attributeSources[id] === "manual" || !canReplaceAttribute) continue;
      state.attributes[id] = value;
      state.attributeSources[id] = "published_listing";
    }
    const historicalAttributes = {};
    for (const id of Object.keys(content.attributes || {})) {
      if (state.attributeSources[id] === "published_listing") historicalAttributes[id] = state.attributes[id];
    }
    const fixed = isFixedBundle() || sourceFixed;
    const currentSkus = new Set(state.options.map((option) => option.internal_sku));
    const mapped = {};
    if (!fixed) {
      for (const [sku, values] of Object.entries(content.variation_attributes || {})) {
        if (currentSkus.has(sku)) {
          mapped[sku] = applicableHistoricalVariationAttributes(values, state.categorySchema);
        }
      }
    }
    const variationAttributes = { ...state.variationAttributes };
    for (const [sku, values] of Object.entries(mapped)) {
      variationAttributes[sku] = { ...(variationAttributes[sku] || {}) };
      for (const [id, value] of Object.entries(values)) {
        const oldValue = previous.variationAttributes?.[sku]?.[id];
        const oldSource = state.variationAttributeSources?.[sku]?.[id];
        if (oldSource === "manual") continue;
        if (oldValue == null || variationAttributes[sku][id] === oldValue || oldSource === "published_listing") {
          variationAttributes[sku][id] = value;
        }
      }
    }
    state.variationAttributes = variationAttributes;
    state.variationAttributeSources ||= {};
    for (const [sku, values] of Object.entries(mapped)) {
      state.variationAttributeSources[sku] ||= {};
      for (const id of Object.keys(values)) {
        if (state.variationAttributeSources[sku][id] !== "manual") state.variationAttributeSources[sku][id] = "published_listing";
      }
    }
    state.historicalPrefill = { ...previous, title: appliedTitle,
      description: appliedDescription, attributes: historicalAttributes,
      variationAttributes: Object.fromEntries(Object.entries(mapped).map(([sku, values]) => [sku, { ...values }])) };
    if (!fixed && state.attributes.SIZE_GRID_ID && schemaIds.has("SIZE_GRID_ID")) {
      await restoreExplicitSizeGrid();
      if (!isCurrent()) return;
    } else if (isFixedBundle() && state.attributes.SIZE_GRID_ID && schemaIds.has("SIZE_GRID_ID")) {
      await restoreExplicitSizeGrid();
      if (!isCurrent()) return;
      if (restoreFixedBundleSizeFromPublishedComponents()) paintCategoryAttributes($("category-attributes"));
    }
    paintContent();
    if (state.categorySchema.length) paintCategoryAttributes($("category-attributes"));
  }

  function autoFillProductDraft(catalogItem, workspace, { force = false } = {}) {
    const facts = productFactsOf(workspace);
    const name = (typeof facts.name === "string" && facts.name)
      || (typeof workspace.product_name === "string" && workspace.product_name.trim()
        ? workspace.product_name.trim()
        : (catalogItem && catalogItem.name) || "");
    const options = skuOptionsOf(workspace);
    const specs = options.slice(0, 6).map(skuLabelText).filter(Boolean);
    const titleInput = $("plan-title-input");
    const descriptionInput = $("plan-description-input");
    if (name && titleInput && (force || !titleInput.value.trim())) {
      titleInput.value = name;
      state.title = name;
    }
    // 描述：商品事实 descripcion/descripcion_factual/description 优先（若后端提供；
    // Python 投影已把换行/制表归一为普通空格）；否则用商品名 + 规格的确定性拼装
    // （与既有行为一致，不调用 VLM）。
    const factDescription = typeof facts.descripcion === "string" ? facts.descripcion
      : (typeof facts.descripcion_factual === "string" ? facts.descripcion_factual
        : (typeof facts.description === "string" ? facts.description : ""));
    if (descriptionInput && (force || !descriptionInput.value.trim())) {
      const suffix = specs.length > 0 ? ` Opciones: ${specs.join(", ")}.` : "";
      const description = (factDescription
        || (name ? `${name}.${suffix}` : "")).slice(0, 20000);
      if (description) {
        descriptionInput.value = description;
        state.description = description;
      }
    }
    const categoryInput = $("category-search-input");
    if (name && categoryInput && (force || !categoryInput.value.trim())) categoryInput.value = name;
    state.productDraftBaseline = { title: titleInput?.value || "", description: descriptionInput?.value || "" };
  }

  function isUserProduct() {
    const snapshot = state.planView && state.planView.account_config_snapshot;
    if (snapshot && snapshot.publishing_model) return snapshot.publishing_model === "user_product";
    return !!(state.targetAccount && state.targetAccount.check
      && state.targetAccount.check.publishing_model === "user_product");
  }

  function usesSkuAttributes() {
    return !isFixedBundle() && (isParisTarget() || isUserProduct() || state.modeValue === "one_listing_with_variations");
  }

  // ----- 第 1 步：目标 -----
  async function loadAccounts() {
    const payload = await apiFetch(CHANNEL_API.accounts());
    const view = requireObject(payload, "渠道总览");
    state.accounts = Array.isArray(view.accounts) ? view.accounts : [];
  }

  function populateAccountSelect() {
    const select = $("plan-account-select");
    select.replaceChildren();
    const enabled = state.accounts.filter((a) => a.status === "enabled" || a.status === "disabled");
    if (enabled.length === 0) {
      select.append(el("option", { value: "", text: "没有可用渠道账号" }));
      select.disabled = true;
      return;
    }
    select.disabled = false;
    select.append(el("option", { value: "", text: "请选择渠道账号…" }));
    for (const account of enabled) {
      const opt = el("option", { value: account.channel_account_key,
        text: `${account.display_name || account.channel_account_key}（${channelZh(account.channel)}）` });
      select.append(opt);
    }
  }

  async function loadCatalog() {
    //: 全局商品目录（渠道无关）：新建计划商品下拉的唯一来源。
    if (!catalogPromise) {
      catalogPromise = apiFetch(CATALOG_API.list()).then((payload) => {
        const data = requireData(payload, "商品目录");
        if (!data || typeof data !== "object" || Array.isArray(data)) {
          throw new Error(`商品目录：${LOAD_FALLBACK_TEXT}`);
        }
        return catalogProductOptions(data.items);
      }).catch((error) => { catalogPromise = null; throw error; });
    }
    return catalogPromise;
  }

  async function loadPackagings(productKey) {
    const payload = await apiFetch(CHANNEL_API.salesPackagings(productKey));
    const data = requireObject(payload, "销售包装");
    return (Array.isArray(data.items) ? data.items : []).filter((item) => item
      && item.active === true && isOpaqueToken(item.packaging_id)
      && Number.isInteger(item.units_per_sale) && item.units_per_sale >= 2
      && Number.isInteger(item.version) && item.version > 0
      && (item.kind === "fixed_bundle"
        ? Array.isArray(item.components) && item.components.length > 0
        : Array.isArray(item.internal_skus)));
  }

  function selectedPackaging() {
    return state.packagings.find((item) => item.packaging_id === state.packagingId
      && (!state.packagingVersion || item.version === state.packagingVersion)) || null;
  }

  function isFixedBundle() { return state.packagingKind === "fixed_bundle"; }

  function packagingHeroSha(packaging = null) {
    if (packaging?.kind === "fixed_bundle") return SHA256_RE.test(packaging.hero_sha256 || "") ? packaging.hero_sha256 : "";
    const heroId = packagingHeroVersionId(packaging, state.heroRef, state.packagingId);
    const hero = state.heroes.find((item) => item.hero_version_id === heroId && item.status === "ready");
    return (hero?.bindings || []).find((binding) => SHA256_RE.test(binding.sha256 || ""))?.sha256 || "";
  }

  function packagingPublishedStatus(count) {
    if (!state.targetAccountKey) return "待选店铺";
    if (!state.targetProductKey) return "待选商品";
    if (!state.accountCheckLoading && !state.accountCheckReady) return "未知";
    if (state.publishContextFailed) return "未知";
    if (!state.publishContextReady) return "查询中";
    if (state.publishContext?.unavailable) return "未知";
    return String(count);
  }

  function paintPackagingCards() {
    const host = $("plan-packaging-cards");
    if (!host) return;
    clearNode(host);
    const options = [{ id: "", item: null }, ...state.packagings.map((item) => ({ id: item.packaging_id, item }))];
    for (const option of options) {
      const item = option.item;
      const selected = (state.packagingId || "") === option.id;
      const label = item?.kind === "fixed_bundle"
        ? `固定组合 · ${item.name || `${item.units_per_sale} 件`}`
        : item ? `${item.units_per_sale} 件装` : "单件销售";
      const imageSha = packagingHeroSha(item);
      const image = imageSha && state.targetProductKey
        ? el("img", { class: "packaging-card-image", src: `/api/v1/products/${encodeURIComponent(state.targetProductKey)}/gallery/${imageSha}`, alt: "" })
        : el("span", { class: "packaging-card-placeholder", text: item ? "未绑定主图"
          : state.packagingId ? "切回单件后预览" : "请先选主图" });
      if (image.tagName === "IMG") image.addEventListener("error", () => {
        image.replaceWith(el("span", { class: "packaging-card-placeholder", text: "主图暂不可用" }));
      }, { once: true });
      const count = (Array.isArray(state.publishContext?.listings) ? state.publishContext.listings : [])
        .filter((listing) => listing.packaging_known === true
          && (item ? listing.packaging_id === item.packaging_id : !listing.packaging_id)).length;
      const details = item?.kind === "fixed_bundle"
        ? `${item.components.length} 种 SKU · 共 ${item.units_per_sale} 件`
        : item ? `${item.internal_skus.length} 个规格` : "1 件实物商品";
      const radio = el("input", { type: "radio", name: "plan_packaging_card", value: option.id, checked: selected,
        "aria-label": label, disabled: Boolean(state.planView && state.planView.status !== "draft") });
      radio.addEventListener("change", () => {
        const select = $("plan-packaging-select");
        select.value = option.id;
        select.dispatchEvent(new Event("change", { bubbles: true }));
      });
      host.append(el("label", { class: `packaging-card${selected ? " is-selected" : ""}` }, [
        radio, image, el("span", { class: "packaging-card-copy" }, [
          el("strong", { text: label }), el("small", { text: `${details} · 已发布 ${packagingPublishedStatus(count)}` }),
        ]),
      ]));
    }
  }

  function componentDescription(packaging) {
    if (!packaging || !Array.isArray(packaging.components)) return "";
    return packaging.components.map((component) => {
      return `${component.quantity} × ${fixedBundleComponentLabel(component, state.options)}（${component.internal_sku}）`;
    }).join("；");
  }

  function paintPackagingSelector() {
    const select = $("plan-packaging-select");
    if (!select) return;
    select.replaceChildren(el("option", { value: "", text: "单件销售" }));
    for (const item of state.packagings) {
      if (item.packaging_id === state.packagingId && state.packagingVersion
          && item.version !== state.packagingVersion) continue;
      const label = item.kind === "fixed_bundle"
        ? `${item.units_per_sale} 件固定组合 · ${item.components.length} 种实物 SKU`
        : `${item.units_per_sale} 件装 · ${item.internal_skus.length} 个规格`;
      select.append(el("option", { value: item.packaging_id, text: label }));
    }
    select.value = state.packagingId || "";
    const savedPackage = state.packagings.find((item) => item.packaging_id === state.packagingId);
    if (state.packagingId && (!savedPackage || (state.packagingVersion && savedPackage.version !== state.packagingVersion))) {
      select.append(el("option", { value: state.packagingId, text: savedPackage ? "当前包装配置已更新，需重新选择" : "当前包装已不可用" }));
      select.value = state.packagingId;
    }
    select.disabled = Boolean(state.planView && state.planView.status !== "draft");
    paintPackagingCards();
    const hint = $("plan-packaging-hint");
    const schemaIds = new Set((Array.isArray(state.categorySchema) ? state.categorySchema : [])
      .map((item) => item && item.attribute_id).filter((id) => typeof id === "string"));
    const hasPackageAttributes = schemaIds.has("SALE_FORMAT") || schemaIds.has("UNITS_PER_PACK");
    const packageMarkup = !state.category
      ? "选择平台类目后会显示可用的包装属性；发布内容会明确标记销售套数。"
      : hasPackageAttributes
        ? "包装方式由此配置固定；类目提供的 SALE_FORMAT / UNITS_PER_PACK 将使用确定值，AI 不会覆盖。发布内容也会明确标记销售套数。"
        : "当前类目未提供包装属性；发布内容会明确标记 Pack de N unidades，不会发送不支持的属性。平台预检仍会核对实际发布要求。";
    if (hint) hint.textContent = state.packagingAttributeConflicts?.length
      ? `包装固定值与 ${state.packagingAttributeConflicts.map((item) => `${item.sku ? `${item.sku} 的 ` : ""}${item.attributeId}`).join("、")} 人工值冲突；SKU 人工值未覆盖，商品级值按所选包装固定值显示，请核对。`
      : state.packagingUnavailable
      ? "销售包装暂时无法读取；当前只能按单件销售继续。"
      : state.packagingId && state.packagings.some((item) => item.packaging_id === state.packagingId && item.version !== state.packagingVersion)
        ? "此草稿引用的包装版本已更新。请切换到单件或其他包装，再按当前配置重新选择；原售价与图片预览会清空。"
        : state.packagingId
        ? `${state.packagingUnits} 件装已锁定每套件数；选择发布数量时请同时核对实际占用件数。${packageMarkup}切换将清空本页售价和图片预览。`
        : "每个计划只选一种销售方式。包装件数固定；切换销售方式会清空本页售价与图片预览。";
  }

  function setPackagingAttributes(packaging) {
    if (packaging && !state.packagingOriginalAttributes) {
      state.packagingOriginalAttributes = {
        values: Object.fromEntries(["SALE_FORMAT", "UNITS_PER_PACK"].map((id) => [id, state.attributes[id]])),
        sources: Object.fromEntries(["SALE_FORMAT", "UNITS_PER_PACK"].map((id) => [id, state.attributeSources[id]])),
      };
    }
    if (packaging) {
      applyPackagingAttributeValues(packaging);
      state.autoAttributes.delete("SALE_FORMAT"); state.autoAttributes.delete("UNITS_PER_PACK");
    } else if (state.packagingOriginalAttributes) {
      for (const id of ["SALE_FORMAT", "UNITS_PER_PACK"]) {
        const value = state.packagingOriginalAttributes.values[id];
        const source = state.packagingOriginalAttributes.sources[id];
        if (value === undefined) delete state.attributes[id]; else state.attributes[id] = value;
        if (source === undefined) delete state.attributeSources[id]; else state.attributeSources[id] = source;
      }
      state.packagingOriginalAttributes = null;
    }
  }

  function applyPackagingAttributeValues(packaging = selectedPackaging()) {
    if (!packaging) return;
    const units = Number(packaging.units_per_sale);
    const fixedValues = Number.isInteger(units) && units >= 1
      ? { SALE_FORMAT: "Pack", UNITS_PER_PACK: String(units) } : {};
    const productConflicts = Object.entries(fixedValues)
      .filter(([id, value]) => state.attributeSources[id] === "manual" && state.attributes[id] !== value)
      .map(([attributeId, value]) => ({ sku: "", attributeId, value: state.attributes[attributeId] || "", suggested: value }));
    const result = packagingAttributeValues({
      attributes: state.attributes,
      sources: state.attributeSources,
      unitsPerSale: packaging.units_per_sale,
    });
    state.attributes = result.values;
    state.attributeSources = result.sources;
    state.autoAttributes.delete("SALE_FORMAT");
    state.autoAttributes.delete("UNITS_PER_PACK");
    state.packagingAttributeConflicts = productConflicts;
    if (isUserProduct()) {
      for (const id of ["SALE_FORMAT", "UNITS_PER_PACK"]) {
        const attr = state.categorySchema.find((item) => item.attribute_id === id);
        if (!attr || !state.variationDims.includes(id)
            || !variationCapableAttrs([attr], true).length) continue;
        const synced = mergeSharedAttributeToVariants({
          attributeId: id, value: state.attributes[id], source: "packaging", selected: state.selected,
          existing: state.variationAttributes, sources: state.variationAttributeSources, authoritative: true,
        });
        state.variationAttributes = synced.values;
        state.variationAttributeSources = synced.sources;
        state.packagingAttributeConflicts.push(...synced.conflicts);
      }
    }
    paintPackagingSelector();
  }

  function applyPackagingSelection(packaging, { resetValues = true } = {}) {
    const wasFixedBundle = isFixedBundle();
    state.packagingId = packaging?.packaging_id || null;
    state.packagingVersion = packaging?.version ?? null;
    state.packagingKind = packaging?.kind || null;
    state.packagingUnits = packaging?.units_per_sale ?? null;
    setPackagingAttributes(packaging || null);
    if (state.workspace) state.options = skuOptionsOf(state.workspace);
    const fixedBundle = packaging?.kind === "fixed_bundle";
    const allowed = packaging && !fixedBundle ? new Set(packaging.internal_skus) : null;
    if (allowed) state.options = state.options.filter((option) => allowed.has(option.internal_sku));
    if (resetValues) {
      state.selected = fixedBundle ? [{
        ...fixedBundleMemberFromPackaging(packaging), price: "", qty: "1",
      }] : state.options.map((option) => ({
        internal_sku: option.internal_sku, variant_key: option.variant_key, variant_id: option.variant_id,
        price: "", qty: "1", units: String(packaging?.units_per_sale || 1),
      }));
      memberSelectionInitialized = state.selected.length > 0;
      state.modeValue = fixedBundle ? "one_listing_per_sku" : state.modeValue;
      if (fixedBundle) {
        state.variationDims = [];
        state.variationAttributes = {};
        state.variationAttributeSources = {};
        if (state.attributeSources.SIZE_GRID_ID === "published_listing") {
          delete state.attributes.SIZE_GRID_ID;
          delete state.attributeSources.SIZE_GRID_ID;
        }
      } else if (wasFixedBundle && usesSkuAttributes()) {
        state.variationDims = defaultVariationDimsForSchema(state.categorySchema, isUserProduct());
        state.variationSelectionInitialized = true;
      }
      currentVariationAttributeCache();
      state.heroRef = fixedBundle ? "" : (packaging?.hero_version_id || "");
      state.mediaPrep = null;
    } else if (packaging) {
      for (const member of state.selected) member.units = String(packaging.units_per_sale);
      if (fixedBundle) {
        state.selected = [{
          ...fixedBundleMemberFromPackaging(packaging),
          price: state.selected[0]?.price || "", qty: state.selected[0]?.qty || "1",
        }];
        state.modeValue = "one_listing_per_sku";
        state.heroRef = "";
      } else state.heroRef = packaging.hero_version_id || state.heroRef;
    }
    paintPackagingSelector();
    if (Array.isArray(state.categorySchema) && state.categorySchema.length) autoFillAttributesFromProduct();
    if (state.step === 2) paintCategoryAttributes($("category-attributes"));
    paintContent();
    invalidateStaleListingCopy();
    if (state.step >= 3) syncStep3Rows();
    if (state.step >= 3) paintParisPricingOptions();
    if (state.step === 4) paintStep4();
    refreshPackagingTextPreview();
    paintSteps();
  }

  function onPackagingChanged(packagingId) {
    if (state.inFlight || state.confirmed) return;
    syncSelectionsFromContent();
    const packaging = state.packagings.find((item) => item.packaging_id === packagingId) || null;
    if (packagingId && !packaging) { setNotice("所选销售包装已停用或更新，请刷新页面后重选。", "editor"); return; }
    if ((packaging?.packaging_id || null) === state.packagingId) return;
    publishRecoveryContextChanged(state);
    ++publishingContextRequest;
    // Packaging changes can replace the bound hero and therefore invalidate an
    // in-flight evidence preview; clear its busy state before navigation unlocks.
    invalidateOptionalAi();
    clearPublishedPrefill();
    applyPackagingSelection(packaging);
    invalidateStaleListingCopy();
    const sources = publishedSources();
    if (state.publishingSourceExplicit
        && !sources.some((source) => source.plan.plan_id === state.publishingSourceId)) {
      state.publishingSourceExplicit = false;
      state.publishingSourceId = "";
    }
    const source = selectPublishedPrefillSource(sources, {
      packagingId: state.packagingId,
      categoryId: state.category?.category_id || "",
      explicitSourceId: state.publishingSourceExplicit ? state.publishingSourceId : "",
      explicitSelection: state.publishingSourceExplicit,
    });
    state.publishingSourceId = source?.plan?.plan_id || "";
    paintPublishedContext();
    if (!state.publishContextReady && state.accountCheckReady && state.productLoaded) {
      void loadPublishedContextForSelection(productSelectionRequest, { reuseContext: !!state.publishContext });
    } else if (source) Promise.resolve(applyPublishedSource(source, productSelectionRequest, ++publishingContextRequest))
      .then(() => { refreshPackagingTextPreview(); void maybeAutoGenerateListingCopy(); }, refreshPackagingTextPreview);
    else void maybeAutoGenerateListingCopy();
    if (state.step === 2 && state.categorySchema.length > 0) void startOptionalAttributeAnalysis();
    setNotice(packaging
      ? packaging.kind === "fixed_bundle"
        ? `已切换为固定组合（每套 ${packaging.units_per_sale} 件）：售价与图片预览已清空，请手工填写每套售价和销售套数。`
        : `已切换为 ${packaging.units_per_sale} 件装：售价和预览已清空，请重新选择 SKU、主图并手工填写包装售价与销售套数。`
      : "已切换为单件销售：原包装售价和预览已清空，请重新核对 SKU、主图、售价与数量。", "editor");
    schedulePublishRecovery(true);
  }

  async function onAccountSelected(accountKey) {
    const requestId = ++accountSelectionRequest;
    recoveryRestoreSettled = false;
    state.localRecoveryRestored = false;
    recoveryAttemptedFor = "";
    recoveryCleared = false;
    recoveryStaleBlocked = false;
    ++parisFamilyRequest;
    ++parisCategoryTreeRequest;
    ++parisVariantRequest;
    ++parisPricingRequest;
    ++productSelectionRequest;
    clearPublishedPrefill();
    invalidateCategorySuggestion();
    clearAllCategoryRecommendationTerms();
    invalidateCategorySearch();
    clearCategoryCandidates();
    invalidateOptionalAi();
    resetListingCopyForNewTarget();
    state.selected = [];
    memberSelectionInitialized = false;
    state.category = null;
    state.parisClassification = null;
    state.parisCategories = [];
    state.parisCategoriesStatus = "idle";
    state.parisCategoriesError = "";
    state.parisCategoriesRetrievedAt = "";
    state.parisProductSchema = [];
    state.parisVariantSchema = [];
    state.parisVariantStatus = "idle";
    state.parisVariantError = "";
    state.parisVariantSelectionInitialized = false;
    state.parisPricing = { status: "idle", stores: [], priceTypes: [], storePriceId: "", priceTypeId: "",
      selectedStorePriceIds: [], siteSelectionInitialized: false, samePrice: true, priceOverrides: {}, error: "", retrievedAt: "",
      eligibilityCategoryId: "", eligibleChannelIds: [], eligibleStoreIds: [], loadingCategoryId: "", loadingPromise: null };
    paintParisCategories();
    paintParisVariantAttributes();
    paintParisPricingOptions();
    syncCategorySearchControls();
    state.categorySchema = [];
    state.variationDims = [];
    state.loadedCategoryId = "";
    resetAttributeState();
    categoryRequest++;
    sizeGridRequest++;
    state.accountData = null;
    // Product facts are account independent. Keep them when switching shops so
    // the first step can render immediately without another workspace request.
    state.targetAccount = null;
    state.accountCheckReady = false;
    state.accountCheckLoading = Boolean(accountKey);
    state.publishContextReady = false;
    state.publishContextLoading = false;
    state.publishContextFailed = false;
    state.targetAccountKey = "";
    state.publishContext = null;
    state.publishingSourceId = "";
    state.publishingSourceExplicit = false;
    state.historicalPrefill = null;
    const productSelect = $("plan-product-select");
    productSelect.value = state.targetProductKey || "";
    paintPackagingSelector();
    paintPublishedContext();
    paintContent();
    paintSteps();
    if (!accountKey) {
      if (!state.targetProductKey) populateProductSelect([]);
      fillText("plan-account-label", "—");
      state.title = ""; state.description = ""; state.accountData = null;
      $("plan-title-input").value = ""; $("plan-description-input").value = "";
      paintContent(); paintPublishedContext();
      return true;
    }
    state.targetAccount = state.accounts.find((a) => a.channel_account_key === accountKey) || null;
    state.targetAccountKey = accountKey;
    if (state.productLoaded && state.targetProductKey && state.targetRevision) {
      void loadParisMeasurements(state.targetProductKey, state.targetRevision);
    }
    syncCategorySearchControls();
    if (state.targetAccount?.channel === "paris") void loadParisPricingOptions(accountKey);
    fillText("plan-account-label", state.targetAccount?.display_name || accountKey);
    paintPublishedContext();
    paintContent();
    paintSteps();
    try {
      const checkResult = await apiFetch(CHANNEL_API.accountCheck(accountKey)).then((payload) => requireObject(payload, "账号检查"));
      if (requestId !== accountSelectionRequest || state.targetAccountKey !== accountKey) return false;
      const check = checkResult.account && checkResult.account.check;
      if (state.targetAccount?.status === "enabled"
          && (!check || check.ok !== true
            || (state.targetAccount.channel === "mercado_libre"
              && !["legacy", "user_product"].includes(check.publishing_model)))) {
        throw new Error("渠道账号检查未返回有效的发布模式，请重试或联系管理员检查账号。");
      }
      state.targetAccount = { ...state.targetAccount, check: check || null };
      state.accountCheckReady = true;
      state.accountCheckLoading = false;
      if (isUserProduct()) {
        state.modeValue = "one_listing_per_sku";
        $("plan-mode-variations").checked = false;
        $("plan-mode-per-sku").checked = true;
      }
      updateModeLockUI();
      paintSteps();
      if (state.targetProductKey && state.productLoaded) {
        void loadPublishedContextForSelection(productSelectionRequest);
      }
    } catch (err) {
      if (requestId !== accountSelectionRequest || state.targetAccountKey !== accountKey) return false;
      state.accountCheckLoading = false;
      paintSteps();
      //: 未装配商品目录（部分 fixture / 部署）时给清晰中文提示，不静默禁用。
      setNotice(err instanceof Error && err.message.includes("商品目录")
        ? "商品目录加载失败：无法读取全局商品列表，请联系管理员确认商品库已接入。"
        : (err instanceof Error ? err.message : "渠道账号检查失败，请重试。"), "editor");
      populateProductSelect([]);
      return false;
    }
    // 账号历史价格提示在后台加载，不阻塞商品目录和商品结构。
    apiFetch(CHANNEL_API.account(accountKey)).then((payload) => {
      if (requestId !== accountSelectionRequest || state.targetAccountKey !== accountKey) return;
      state.accountData = requireObject(payload, "账号数据");
      if (state.step === 4) paintStep4();
    }).catch(() => { /* 历史价格提示读取失败时保留手动输入能力。 */ });
    if (!state.targetProductKey) populateProductSelect([]);
    return requestId === accountSelectionRequest && state.targetAccountKey === accountKey;
  }

  async function loadPublishedContextForSelection(productRequestId, { reuseContext = false } = {}) {
    const productKey = state.targetProductKey;
    const accountKey = state.targetAccountKey;
    if (!state.accountCheckReady || !state.productLoaded || !productKey || !accountKey) return false;
    const contextRequest = ++publishContextLoadRequest;
    const editVersion = state.contentEditVersion;
    const reusableContext = reuseContext ? state.publishContext : null;
    if (!reusableContext) state.publishContext = null;
    state.publishContextReady = false;
    state.publishContextLoading = true;
    state.publishContextFailed = false;
    paintPublishedContext();
    paintPackagingCards();
    paintSteps();
    let context = reusableContext;
    if (!context) {
      try {
        context = requireObject(await apiFetch(CHANNEL_API.publishContext(productKey, accountKey)), "已发布资料");
      } catch {
        context = { product_key: productKey, channel_account_key: accountKey, sources: [], unavailable: true };
      }
    }
    if (contextRequest !== publishContextLoadRequest || productRequestId !== productSelectionRequest
        || state.targetProductKey !== productKey || state.targetAccountKey !== accountKey || !state.accountCheckReady) return false;
    try {
      state.publishContext = context;
      if (editVersion === state.contentEditVersion) await resolvePublishedContext(productRequestId);
      else paintPublishedContext();
      if (contextRequest !== publishContextLoadRequest || productRequestId !== productSelectionRequest
          || state.targetProductKey !== productKey || state.targetAccountKey !== accountKey) return false;
      if (state.pendingGridRestore) {
        state.pendingGridRestore = false;
        await selectCategory(state.category);
        if (contextRequest !== publishContextLoadRequest || productRequestId !== productSelectionRequest
            || state.targetProductKey !== productKey || state.targetAccountKey !== accountKey) return false;
        try {
          await restoreExplicitSizeGrid();
          if (contextRequest !== publishContextLoadRequest || productRequestId !== productSelectionRequest
              || state.targetProductKey !== productKey || state.targetAccountKey !== accountKey) return false;
          clearResolvedSchemaSizeNotice();
        } catch (err) {
          setNotice("尺码表自动恢复失败：" + (err?.message || "可稍后重试查询") + "。已保留已有行 ID。", "editor");
        }
      }
    } catch {
      if (contextRequest !== publishContextLoadRequest || productRequestId !== productSelectionRequest
          || state.targetProductKey !== productKey || state.targetAccountKey !== accountKey) return false;
      state.publishContextLoading = false;
      state.publishContextReady = false;
      state.publishContextFailed = true;
      setNotice("已发布资料处理失败，数量未知；请重新选择店铺后重试。", "editor");
      paintPublishedContext();
      paintPackagingCards();
      paintSteps();
      return false;
    }
    if (contextRequest !== publishContextLoadRequest || productRequestId !== productSelectionRequest
        || state.targetProductKey !== productKey || state.targetAccountKey !== accountKey) return false;
    state.publishContextReady = true;
    state.publishContextLoading = false;
    state.publishContextFailed = false;
    paintPublishedContext();
    paintPackagingCards();
    paintSteps();
    void maybeAutoGenerateListingCopy();
    return true;
  }

  function populateProductSelect(products) {
    const select = $("plan-product-select");
    const selectedKey = state.targetProductKey;
    const list = (Array.isArray(products) ? products : [])
      .filter((p) => p && isOpaqueToken(p.product_key));
    select.replaceChildren();
    if (list.length === 0) {
      select.append(el("option", { value: "", text: "商品目录暂无可选商品" }));
      select.disabled = true;
      return;
    }
    select.disabled = false;
    select.append(el("option", { value: "", text: "请选择商品…" }));
    for (const product of list) {
      const opt = el("option", { value: product.product_key,
        text: product.label || product.product_key });
      select.append(opt);
    }
    if (selectedKey && list.some((product) => product.product_key === selectedKey)) select.value = selectedKey;
    const current = list.find((p) => p.product_key === select.value);
    paintProductPreview(current);
  }

  function ensureKnownProductOption(productKey) {
    const select = $("plan-product-select");
    if (![...select.options].some((option) => option.value === productKey)) {
      select.replaceChildren(el("option", { value: productKey, text: productKey }));
    }
    select.value = productKey;
    select.disabled = false;
  }

  function sizeSelectionKey() {
    return `commerce:size-selection:${state.targetAccountKey}:${state.targetProductKey}`;
  }

  function sizeGridNavigationKey() { return `commerce:grid-navigation:${state.targetAccountKey}:${state.targetProductKey}:${state.planId}`; }
  function saveSizeGridNavigation() {
    syncSelectionsFromContent();
    captureSizeGridHandoffValues(state);
    const fields = ["selected", "heroRef", "category", "attributes", "attributeSources", "variationAttributes",
      "variationAttributeSources", "variationDims", "title", "description", "modelCleared", "step", "modeValue"];
    try {
      sessionStorage.setItem(sizeGridNavigationKey(), JSON.stringify({ revision: state.targetRevision,
        plan_version: state.planView?.version ?? null, fields: Object.fromEntries(fields.map(key => [key, state[key]])) }));
      suspendOptionalAi();
      return true;
    } catch { setNotice("浏览器暂时无法保存当前编辑内容，请先保存发布草稿后再打开尺码管理。", "editor"); return false; }
  }
  async function restoreSizeGridNavigation() {
    if (isParisTarget() || state.localRecoveryRestored) return;
    let saved;
    try { saved = JSON.parse(sessionStorage.getItem(sizeGridNavigationKey()) || "null"); } catch { return; }
    if (!saved) return;
    const fields = saved.fields;
    if (saved.revision !== state.targetRevision || saved.plan_version !== (state.planView?.version ?? null)
        || !fields || !Array.isArray(fields.selected) || !fields.selected.every(member =>
          state.options.some(option => option.internal_sku === member.internal_sku && option.variant_id === member.variant_id))) return;
    if (fields.category?.category_id) await selectCategory(fields.category);
    invalidateOptionalAi();
    for (const key of ["selected", "heroRef", "category", "attributes", "attributeSources", "variationAttributes",
      "variationAttributeSources", "variationDims", "title", "description", "modelCleared", "step", "modeValue"]) {
      if (Object.hasOwn(fields, key)) state[key] = fields[key];
    }
    restoreSizeGridHandoffText(state);
    paintContent(); paintMembersTable(); paintCategoryAttributes($("category-attributes")); paintSteps();
    try { sessionStorage.removeItem(sizeGridNavigationKey()); } catch { /* restored in memory */ }
  }

  function rememberSizeSelection(force = false) {
    if (isParisTarget() || state.planId || !state.targetProductKey) return;
    try {
      if (force || sessionStorage.getItem(sizeSelectionKey())) {
        sessionStorage.setItem(sizeSelectionKey(), JSON.stringify({
          revision_id: state.targetRevision, hero_version_id: state.heroRef, selected: state.selected,
          size_grid_id: state.attributes.SIZE_GRID_ID || "", variation_attributes: state.variationAttributes,
          category: state.category, gender: state.attributes.GENDER || "",
        }));
      }
    } catch { /* 成功结果仍保留在当前表单，用户可保存草稿。 */ }
  }

  function restoreSizeSelection(ws) {
    if (isParisTarget() || state.planId) return;
    try {
      const saved = JSON.parse(sessionStorage.getItem(sizeSelectionKey()) || "null");
      if (!saved) return;
      const valid = saved.revision_id === ws.revision_id && Array.isArray(saved.selected)
        && new Set(saved.selected.map(item => item.internal_sku)).size === saved.selected.length
        && saved.selected.every(item => state.options.some(option => option.internal_sku === item.internal_sku
          && option.variant_id === item.variant_id));
      if (!valid) { sessionStorage.removeItem(sizeSelectionKey()); return; }
      state.selected = saved.selected;
      state.targetRevision = saved.revision_id;
      state.heroRef = saved.hero_version_id || "";
      if (typeof saved.size_grid_id === "string" && saved.size_grid_id) {
        if (saved.category && typeof saved.category.category_id === "string") state.category = saved.category;
        if (typeof saved.gender === "string" && saved.gender) {
          state.attributes.GENDER = saved.gender;
          state.attributeSources.GENDER = "manual";
        }
        state.attributes.SIZE_GRID_ID = saved.size_grid_id;
        state.attributeSources.SIZE_GRID_ID = "manual";
        for (const item of state.selected) {
          const attrs = saved.variation_attributes?.[item.internal_sku];
          if (!attrs || typeof attrs !== "object" || Array.isArray(attrs)) continue;
          // SIZE may have been cleared by the official schema during a previous
          // render, but an explicit row ID remains authoritative until the grid
          // is loaded again. Never manufacture a row or a size here.
          const restored = Object.fromEntries(Object.entries(attrs)
            .filter(([key, value]) => isOpaqueToken(key) && typeof value === "string"));
          if (!restored.SIZE_GRID_ROW_ID && !restored.SIZE) continue;
          state.variationAttributes[item.internal_sku] = restored;
          state.variationAttributeSources[item.internal_sku] = Object.fromEntries(Object.keys(state.variationAttributes[item.internal_sku]).map(key => [key,"manual"]));
        }
      }
      memberSelectionInitialized = true;
      return !!saved.size_grid_id && !!saved.category?.category_id;
    } catch { /* 损坏的本地草稿不覆盖服务端商品。 */ }
  }

  window.addEventListener("pagehide", () => {
    rememberSizeSelection();
    if (recoveryTimer) { clearTimeout(recoveryTimer); recoveryTimer = null; }
    persistPublishRecovery();
    invalidateOptionalAi();
  });

  async function onProductSelected(productKey) {
    if (!productKey) {
      ++productFactsSelectionRequest;
      ++productSelectionRequest; ++publishingContextRequest;
      invalidateCategorySuggestion();
      clearCategoryCandidates();
      state.targetProductKey = ""; state.productLoaded = false; state.targetRevision = "";
      resetListingCopyForNewTarget();
      state.productLoading = false; state.publishContextLoading = false; state.pendingGridRestore = false;
      state.workspace = null; state.options = []; state.heroes = []; state.heroRef = "";
      state.packagings = []; state.packagingId = null; state.packagingVersion = null;
      state.packagingKind = null; state.packagingUnits = null; state.publishContext = null;
      state.publishContextReady = false;
      state.publishContextFailed = false;
      state.publishingSourceId = ""; state.publishingSourceExplicit = false;
      state.historicalPrefill = null; state.productDraftBaseline = null;
      state.selected = []; state.category = null; state.categorySchema = []; state.variationDims = [];
      state.parisVariantSelectionInitialized = false;
      state.loadedCategoryId = ""; state.schemaLoadingFor = ""; categoryRequest++;
      syncCategorySearchControls();
      resetAttributeState(); state.title = ""; state.description = "";
      $("plan-title-input").value = ""; $("plan-description-input").value = "";
      fillText("plan-product-label", "—"); fillText("plan-revision", "—");
      paintPackagingSelector(); paintContent(); paintPublishedContext(); paintCategoryAttributes($("category-attributes")); paintSteps();
      return true;
    }
    const factsRequestId = ++productFactsSelectionRequest;
    recoveryRestoreSettled = false;
    state.localRecoveryRestored = false;
    recoveryAttemptedFor = "";
    recoveryCleared = false;
    recoveryStaleBlocked = false;
    const accountKey = state.targetAccountKey;
    const requestId = ++productSelectionRequest;
    invalidateCategorySuggestion();
    clearCategoryCandidates();
    clearAllCategoryRecommendationTerms();
    const previousProductKey = state.targetProductKey;
    if (previousProductKey && previousProductKey !== productKey) productFactsPromises.delete(previousProductKey);
    const catalogItem = (state.catalogItems || [])
      .find((p) => p.product_key === productKey) || {};
    state.targetProductKey = productKey;
    resetListingCopyForNewTarget();
    state.publishContext = null;
    state.publishContextReady = false;
    state.publishContextLoading = false;
    state.publishContextFailed = false;
    state.publishingSourceId = "";
    state.publishingSourceExplicit = false;
    state.historicalPrefill = null;
    state.productDraftBaseline = null;
    state.selected = [];
    memberSelectionInitialized = false;
    state.category = null;
    state.categorySchema = [];
    state.loadedCategoryId = "";
    state.schemaLoadingFor = "";
    categoryRequest++;
    // 主图版本严格归属于商品。切换商品时必须立即清掉旧引用，避免新商品请求
    // 携带上一商品的 hero_version_id 并被后端以 product_mismatch 拒绝。
    state.heroRef = "";
    state.heroes = [];
    state.workspace = null;
    state.options = [];
    state.targetRevision = "";
    state.parisMeasurements = null;
    state.parisMeasurementsStatus = "idle";
    state.parisMeasurementsError = "";
    state.parisMeasurementGuide = "";
    syncCategorySearchControls();
    invalidateOptionalAi();
    // 换商品 = 商品事实改变：清理全部商品级属性状态（自动+人工）与标题/描述草稿，
    // 随后按新商品重算；避免上一商品的属性残留（“换商品要正确清理和重新计算”）。
    resetAttributeState();
    state.title = "";
    state.description = "";
    const titleNode = $("plan-title-input");
    if (titleNode) titleNode.value = "";
    const descNode = $("plan-description-input");
    if (descNode) descNode.value = "";
    paintProductPreview(catalogItem);
    state.productLoaded = false;
    state.productLoading = Boolean(productKey);
    paintSteps();
    state.packagings = []; state.packagingId = null; state.packagingVersion = null; state.packagingKind = null;
    state.packagingUnits = null; state.packagingOriginalAttributes = null; state.packagingUnavailable = false;
    paintPackagingSelector();
    liveStatus(live, "正在载入商品结构与主图版本…");
    try {
      let factsPromise = productFactsPromises.get(productKey);
      if (!factsPromise) {
        let facts;
        facts = Promise.all([
          apiFetch(MEDIA_API.workspace(productKey)).then((p) => requireObject(p, "商品工作区")),
          apiFetch(MEDIA_API.heroVersions(productKey)).then((p) => requireHeroVersions(p)),
          loadPackagings(productKey).then((items) => ({ items, unavailable: false }))
            .catch(() => ({ items: [], unavailable: true })),
        ]).catch((error) => {
          if (productFactsPromises.get(productKey) === facts) productFactsPromises.delete(productKey);
          throw error;
        });
        productFactsPromises.set(productKey, facts);
        factsPromise = facts;
      }
      const [ws, heroes, packageResult] = await factsPromise;
      // Keep this map only as an in-flight deduplicator. A resolved product
      // workspace is a snapshot and must not become a permanent browser cache.
      if (productFactsPromises.get(productKey) === factsPromise) productFactsPromises.delete(productKey);
      // 用户快速连续切换商品时，较早请求可能较晚返回；旧响应不得覆盖当前商品。
      if (factsRequestId !== productFactsSelectionRequest || state.targetProductKey !== productKey) return false;
      state.workspace = ws;
      state.heroes = heroes;
      state.options = skuOptionsOf(ws);
      state.packagings = packageResult.items;
      state.packagingUnavailable = packageResult.unavailable;
      state.publishContext = null;
      paintPackagingSelector();
      // The media workspace is the fresh product snapshot used by downstream
      // operations; catalog summaries may lag behind it.
      state.targetRevision = channelSourceRevision(ws.revision_id, catalogItem.revision_id);
      clearAiSuggestedCategoryTerms();
      syncCategorySearchControls();
      const restoredGridSelection = restoreSizeSelection(ws);
      state.productLoaded = true;
      state.productLoading = false;
      fillText("plan-product-label", catalogItem.label || productKey);
      fillText("plan-revision", state.targetRevision || "—");
      // 目录摘要缺少缩略图时，从同一 Product 的工作区首张 detail media
      // 回补受控 Gallery URL；仍没有媒体则明确显示“暂无图”，不猜测外部地址。
      paintProductPreview(catalogItem, ws);
      paintPublishedContext();
      autoFillProductDraft(catalogItem, ws, { force: true });
      await loadParisMeasurements(productKey, state.targetRevision);
      if (factsRequestId !== productFactsSelectionRequest || state.targetProductKey !== productKey) return false;
      paintContent();
      paintSteps();
      // Schema 已载入时按新商品事实重新映射商品级属性（人工值已在换商品时清理）。
      if (Array.isArray(state.categorySchema) && state.categorySchema.length > 0) {
        autoFillAttributesFromProduct();
        paintCategoryAttributes($("category-attributes"));
      }
      updateModeLockUI();
      setNotice("");
      const hint = $("step-1-target");
      hint.textContent = state.targetAccount
        ? `目标：${channelZh(state.targetAccount.channel)} 账号 ${state.targetAccount.channel_account_key} · 商品 ${productKey} · 来源 Revision ${state.targetRevision || "（未知）"}`
        : `商品 ${productKey} · 来源 Revision ${state.targetRevision || "（未知）"}`;
      // Account-dependent prefill follows in the background after the account
      // check. Packaging remains selectable while that read is pending.
      if (state.accountCheckReady) void loadPublishedContextForSelection(productSelectionRequest);
      if (factsRequestId !== productFactsSelectionRequest || state.targetProductKey !== productKey) return false;
      state.pendingGridRestore = restoredGridSelection;
      return true;
    } catch (err) {
      if (factsRequestId !== productFactsSelectionRequest || state.targetProductKey !== productKey) return false;
      state.productLoaded = false;
      state.productLoading = false;
      setNotice((err && err.message) || "商品数据加载失败", "editor");
      paintSteps();
      return false;
    } finally {
      if (factsRequestId !== productFactsSelectionRequest || state.targetProductKey !== productKey) return false;
      clearLiveStatus(live);
    }
  }

  // ----- 第 2 步：内容 -----
  function paintContent() {
    paintHeroSelect();
    paintMembersTable();
    paintPackagingCards();
    paintListingCopyAssist();
  }

  function listingCopyContextBody() {
    const variantKeys = isFixedBundle() ? [] : state.selected
      .map((member) => member.variant_key).filter((key) => typeof key === "string" && key.trim());
    return listingCopyRequestBody({
      channel_account_key: state.targetAccountKey,
      product_key: state.targetProductKey,
      source_revision_id: state.targetRevision,
      category_id: state.category?.category_id || "",
      packaging_id: state.packagingId || null,
      packaging_version: state.packagingVersion ?? null,
      variant_keys: variantKeys,
    });
  }

  function listingCopyCategoryReady() {
    return Boolean(state.category?.category_id
      && state.loadedCategoryId === state.category.category_id
      && !state.schemaLoadingFor
      && (!isParisTarget() || state.parisVariantStatus === "success"));
  }

  function listingCopyHistoryPending() {
    return !state.planView && state.mode === "new" && Boolean(state.targetAccountKey && state.targetProductKey)
      && !state.publishContextReady && !state.publishContextFailed;
  }

  function startOptionalAttributeAnalysis(options = {}) {
    return requestOptionalAttributes(options).finally(() => {
      void maybeAutoGenerateListingCopy();
    });
  }

  function historicalCopyReused() {
    if (state.publishingSourceId) return true;
    return Boolean(state.historicalPrefill
      && (state.historicalPrefill.title || state.historicalPrefill.description));
  }

  function releaseListingCopyInputLock() {
    const snapshot = state.listingCopy.inputDisabledSnapshot;
    if (!snapshot) return;
    const title = $("plan-title-input");
    const description = $("plan-description-input");
    if (title) title.disabled = snapshot.title;
    if (description) description.disabled = snapshot.description;
    const sourceSelect = $("plan-published-source-select");
    if (sourceSelect) sourceSelect.disabled = snapshot.source;
    state.listingCopy.inputDisabledSnapshot = null;
  }

  function paintListingCopyAssist() {
    const buttonNode = $("plan-copy-optimize");
    const statusNode = $("plan-copy-status");
    const suggestionNode = $("plan-copy-suggestion");
    if (!buttonNode || !statusNode || !suggestionNode) return;
    const editable = caps.canWrite && !state.confirmed
      && (!state.planView || state.planView.status === "draft");
    buttonNode.disabled = !editable || !listingCopyCategoryReady() || listingCopyHistoryPending()
      || isListingCopyBusy() || isAttributeAnalysisBusy();
    buttonNode.textContent = state.listingCopy.status === "error" ? "重试文案建议" : "优化文案建议";
    buttonNode.setAttribute("aria-label", isListingCopyBusy() ? "正在生成文案建议" : "优化标题与描述建议");
    const title = $("plan-title-input");
    const description = $("plan-description-input");
    if (isListingCopyBusy() && !state.listingCopy.inputDisabledSnapshot) {
      state.listingCopy.inputDisabledSnapshot = {
        title: title?.disabled || false, description: description?.disabled || false,
        source: $("plan-published-source-select")?.disabled || false,
      };
      if (title) title.disabled = true;
      if (description) description.disabled = true;
      const sourceSelect = $("plan-published-source-select");
      if (sourceSelect) sourceSelect.disabled = true;
    } else if (!isListingCopyBusy()) releaseListingCopyInputLock();
    const statusText = isListingCopyBusy()
      ? "正在根据商品事实、类目和所选 SKU 生成文案…标题与描述暂不可编辑。"
      : state.listingCopy.error || (state.listingCopy.status === "success"
        ? state.listingCopy.suggestion
          ? "AI 建议已生成；先核对，再选择是否应用，不会自动替换现有文案。"
          : state.listingCopy.applied ? "来源：AI 草稿 · 请核对后保存。" : "文案建议已处理。"
        : listingCopyHistoryPending()
          ? "正在读取历史文案，完成后可生成建议；按当前销售包装生成，未选包装时按单件。"
          : "按当前销售包装生成；未选包装时按单件。仅提供 AI 草稿，不会自动保存或发布；历史文案优先保留。");
    statusNode.className = `hint ${state.listingCopy.status === "error" ? "attr-unfilled" : "muted"}`;
    statusNode.replaceChildren();
    if (isListingCopyBusy()) {
      statusNode.append(el("span", { class: "attribute-analysis-spinner listing-copy-spinner", "aria-hidden": "true" }));
    }
    statusNode.append(document.createTextNode(statusText));
    if (state.listingCopy.warnings.length) {
      const warnings = el("ul", { class: "listing-copy-warnings" }, state.listingCopy.warnings.map((warning) => el("li", { text: warning })));
      statusNode.append(warnings);
    }
    suggestionNode.replaceChildren();
    suggestionNode.hidden = !state.listingCopy.suggestion;
    if (state.listingCopy.suggestion) {
      const suggestion = state.listingCopy.suggestion;
      suggestionNode.append(el("p", { class: "hint", text: "建议标题" }),
        el("p", { class: "listing-copy-preview", text: suggestion.title }),
        el("p", { class: "hint", text: "建议描述" }),
        el("p", { class: "listing-copy-preview", text: suggestion.description }));
      const actions = el("div", { class: "listing-copy-actions" });
      actions.append(button("应用 AI 草稿", "button button-primary button-small", () => applyListingCopySuggestion()),
        button("保留当前文案", "button button-ghost button-small", () => {
          state.listingCopy.suggestion = null;
          state.listingCopy.error = "";
          paintListingCopyAssist();
        }));
      suggestionNode.append(actions);
    }
    const group = buttonNode.closest(".listing-copy-assist");
    if (group) {
      if (isListingCopyBusy()) group.setAttribute("aria-busy", "true");
      else group.removeAttribute("aria-busy");
    }
  }

  function invalidateStaleListingCopy() {
    if (!state.listingCopy.context) return;
    let currentContext;
    try { currentContext = listingCopyContextKey(listingCopyContextBody()); } catch { currentContext = ""; }
    if (currentContext === state.listingCopy.context) return;
    if (!isListingCopyBusy() && !state.listingCopy.suggestion) return;
    state.listingCopy.request++;
    state.listingCopy.status = "idle";
    state.listingCopy.suggestion = null;
    state.listingCopy.error = "商品、包装或 SKU 选择已变化；旧建议已丢弃，现有文案保留。可重新生成。";
    releaseListingCopyInputLock();
    paintListingCopyAssist();
    const next = $("wizard-next");
    if (next && state.step === 2) next.disabled = isAttributeAnalysisBusy();
  }

  function invalidateListingCopyForContentSourceChange() {
    if (!isListingCopyBusy() && !state.listingCopy.suggestion) return;
    state.listingCopy.request++;
    state.listingCopy.status = "idle";
    state.listingCopy.suggestion = null;
    state.listingCopy.error = "历史文案来源已变化；旧建议已丢弃，当前内容保留。可重新生成。";
    releaseListingCopyInputLock();
    paintListingCopyAssist();
    paintSteps();
  }

  function resetListingCopyForNewTarget() {
    state.listingCopy.request++;
    state.listingCopy.status = "idle";
    state.listingCopy.context = "";
    state.listingCopy.autoAttemptContext = "";
    state.listingCopy.error = "";
    state.listingCopy.suggestion = null;
    state.listingCopy.warnings = [];
    state.listingCopy.applied = false;
    state.listingCopy.manuallyEdited = false;
    releaseListingCopyInputLock();
    paintListingCopyAssist();
  }

  function applyListingCopySuggestion() {
    const suggestion = state.listingCopy.suggestion;
    if (!suggestion || isListingCopyBusy()) return;
    let currentContext = "";
    try { currentContext = listingCopyContextKey(listingCopyContextBody()); } catch { /* stale context */ }
    if (!listingCopyResponseIsCurrent({ requestedContext: suggestion.context,
      currentContext, requestedEditVersion: suggestion.editVersion,
      currentEditVersion: state.contentEditVersion })) {
      state.listingCopy.suggestion = null;
      state.listingCopy.status = "idle";
      state.listingCopy.error = "商品、包装、类目、SKU 或文案已变化；旧建议已丢弃，当前文案保留。可重新生成。";
      paintListingCopyAssist();
      return;
    }
    const title = $("plan-title-input");
    const description = $("plan-description-input");
    if (!title || !description || state.confirmed || state.inFlight) return;
    title.value = suggestion.title;
    description.value = suggestion.description;
    state.title = suggestion.title;
    state.description = suggestion.description;
    applyParisMeasurementDescription();
    state.contentEditVersion++;
    state.listingCopy.suggestion = null;
    state.listingCopy.applied = true;
    state.listingCopy.error = "";
    refreshPackagingTextPreview();
    paintListingCopyAssist();
  }

  function maybeAutoGenerateListingCopy() {
    if (publishRecoveryBlocksAutomaticAi(state)) return false;
    let context;
    try { context = listingCopyContextBody(); } catch { return false; }
    const contextKey = listingCopyContextKey(context);
    const historyReady = state.publishContextReady && !state.publishContextFailed
      && state.publishContext?.unavailable !== true;
    const eligible = listingCopyAutoEligible({
      newPlan: !state.planView && state.mode === "new",
      categoryReady: listingCopyCategoryReady() && state.step === 2,
      historyReady,
      historyReused: historicalCopyReused(),
      manuallyEdited: state.listingCopy.manuallyEdited,
      attempted: state.listingCopy.autoAttemptContext === contextKey,
    });
    if (!eligible || isListingCopyBusy() || isAttributeAnalysisBusy()) return false;
    state.listingCopy.autoAttemptContext = contextKey;
    return requestListingCopy({ automatic: true, context });
  }

  async function requestListingCopy({ manual = false, automatic = false, context = null } = {}) {
    if (!manual && !automatic) return false;
    if (isListingCopyBusy() || isAttributeAnalysisBusy() || !listingCopyCategoryReady() || listingCopyHistoryPending()
        || !caps.canWrite || state.confirmed || state.inFlight
        || (state.planView && state.planView.status !== "draft")) return false;
    let requestContext;
    try { requestContext = context || listingCopyContextBody(); }
    catch (err) {
      state.listingCopy.status = "error";
      state.listingCopy.error = err?.message || "文案建议所需商品信息不完整。";
      paintListingCopyAssist();
      return false;
    }
    const contextKey = listingCopyContextKey(requestContext);
    const requestId = ++state.listingCopy.request;
    const editVersion = state.contentEditVersion;
    state.listingCopy.context = contextKey;
    state.listingCopy.status = "loading";
    state.listingCopy.error = "";
    state.listingCopy.suggestion = null;
    state.listingCopy.warnings = [];
    state.listingCopy.applied = false;
    paintListingCopyAssist();
    paintSteps();
    try {
      const response = await apiFetch(CHANNEL_API.listingCopy(), { method: "POST", body: requestContext });
      if (requestId !== state.listingCopy.request) return false;
      const currentContext = listingCopyContextKey(listingCopyContextBody());
      if (!listingCopyResponseIsCurrent({ requestedContext: contextKey, currentContext,
        requestedEditVersion: editVersion, currentEditVersion: state.contentEditVersion })) {
        state.listingCopy.status = "idle";
        state.listingCopy.error = "商品、包装、类目或文案已变化；旧建议已丢弃，现有文案保留。可重新生成。";
        releaseListingCopyInputLock();
        paintListingCopyAssist();
        paintSteps();
        return false;
      }
      const payload = requireObject(response, "AI 文案");
      const result = listingCopyResultOf(payload, requestContext);
      state.listingCopy.warnings = result.warnings;
      if (automatic) {
        const title = $("plan-title-input");
        const description = $("plan-description-input");
        const currentRequestContext = listingCopyContextKey(listingCopyContextBody());
        if (!title || !description || !listingCopyAutomaticApplyAllowed({
          requestedContext: contextKey, currentContext: currentRequestContext,
          requestedEditVersion: editVersion, currentEditVersion: state.contentEditVersion,
          manuallyEdited: state.listingCopy.manuallyEdited,
        })) {
          state.listingCopy.status = "idle";
          state.listingCopy.error = "文案已人工修改，AI 结果已丢弃并保留当前内容。";
          releaseListingCopyInputLock();
          paintListingCopyAssist();
          paintSteps();
          return false;
        }
        title.value = result.title;
        description.value = result.description;
        state.title = result.title;
        state.description = result.description;
        applyParisMeasurementDescription();
        state.listingCopy.applied = true;
        refreshPackagingTextPreview();
      } else {
        state.listingCopy.suggestion = { title: result.title, description: result.description,
          context: contextKey, editVersion };
      }
      state.listingCopy.status = "success";
      state.listingCopy.error = "";
      if (automatic && state.listingCopy.applied) schedulePublishRecovery();
      paintListingCopyAssist();
      paintSteps();
      return true;
    } catch (err) {
      if (requestId !== state.listingCopy.request) return false;
      state.listingCopy.status = "error";
      state.listingCopy.error = err?.message || "文案建议失败；现有文案已保留，可点击重试。";
      state.listingCopy.suggestion = null;
      releaseListingCopyInputLock();
      paintListingCopyAssist();
      paintSteps();
      return false;
    }
  }

  async function openSizeExpansion() {
    if (!caps.canWrite || state.inFlight || state.confirmed || !state.targetProductKey) return;
    syncSelectionsFromContent();
    const productKey = state.targetProductKey;
    const pendingKey = `commerce:size-variants:${state.targetAccountKey}:${productKey}`;
    let pending = null;
    try { pending = JSON.parse(sessionStorage.getItem(pendingKey) || "null"); } catch { /* invalid local state */ }
    if (pending && (!isOpaqueToken(pending.key) || !pending.body || !Array.isArray(pending.body.source_variant_ids) || !Array.isArray(pending.body.sizes)
      || (pending.body.retire_variant_ids != null && !Array.isArray(pending.body.retire_variant_ids)))) pending = null;
    const selected = new Set(state.selected.map(item => item.internal_sku));
    // 重试时源 SKU 可能已经归档；使用本次请求保存的来源显示信息继续原幂等请求。
    let sources = pending && Array.isArray(pending.sources) ? pending.sources : state.options.filter(option => pending
      ? pending.body.source_variant_ids.includes(option.variant_id) : selected.has(option.internal_sku));
    if (!sources.length) { setNotice("请先勾选要添加尺码的变体。", "editor"); return; }
    const revision = state.targetRevision;
    const previous = Array.isArray(pending?.previous) ? pending.previous : state.selected.slice();
    try {
      const {openSizeVariantEditor, groupSizeSources} = await import("/static/js/size_variant_editor.js?v=size-grid-match-clarity-20261001");
      if (!pending && state.targetAccount?.channel === "mercado_libre"
        && (!state.category?.category_id || state.loadedCategoryId !== state.category.category_id)) {
        throw new Error("请先选择类目并加载官方属性，再根据尺码表配置 SKU。");
      }
      if (!pending) sources = groupSizeSources(sources);
      let chart = pending?.grid || selectedSizeGrid();
      if (!pending && state.attributes.SIZE_GRID_ID?.trim() && !chart) {
        if (!state.category?.category_id) throw new Error("请先选择类目，再读取尺码表。");
        await loadSizeGrids(); chart = selectedSizeGrid();
        if (!chart) throw new Error(state.sizeGrids.error || "未能读取所填尺码表，请核对类目、性别和尺码表 ID。");
      }
      if (!pending && !chart && state.categorySchema.some(attr => attr.attribute_id === "SIZE_GRID_ID")) {
        throw new Error("请先填写并查询尺码表，再按表内尺码配置 SKU。");
      }
      if (chart && !chart.rows?.length) throw new Error("这张尺码表没有可用尺码行，请选择有效尺码表。");
      openSizeVariantEditor({sources:sources.map(option => ({...option, label:skuLabelText(option)})), previousPlan:!!state.planId, existingOptions:state.options, sizeGrid:chart, initialSizes:pending?.body.sizes || [...new Set(state.options.filter(option => sources.some(source => source.style_key === option.style_key && (source.dimensions?.color || "") === (option.dimensions?.color || ""))).map(option => option.dimensions?.size).filter(Boolean))], initialColors:pending?.body.source_colors || {}, initialRetireVariantIds:pending?.body.retire_variant_ids || [], resumePending:!!pending, inventoryUrl:`/products/${encodeURIComponent(productKey)}/inventory`,
        submit:async(body, grid) => {
          pending ||= {key:newOpaqueId(), grid, sources, previous, kind:"configure-sizes", body:{...body, expected_revision_id:revision, hero_version_id:state.heroRef}};
          try { sessionStorage.setItem(pendingKey, JSON.stringify(pending)); }
          catch { throw new Error("浏览器无法保存重试记录，请允许本网站使用会话存储后再生成。"); }
          try {
            return requireObject(await apiFetch(`/api/v1/products/${encodeURIComponent(productKey)}/structure/${pending.kind === "configure-sizes" ? "configure-sizes" : "size-variants"}`, {
              method:"POST", idempotency:pending.key, body:pending.body,
            }), "尺码 SKU");
          } catch (err) {
            const reasons = {
              inventory_not_zero:"旧 SKU 仍有库存，请先在库存页面核对和处理，再配置尺码。",
              channel_allocation_active:"旧 SKU 仍有渠道分配或未知占用，请先完成对账再配置尺码。",
              channel_listing_active:"旧 SKU 仍关联在线商品或下架任务，请先处理渠道关联。",
              channel_plan_active:"旧 SKU 仍有关联的已确认发布计划，请先处理该计划。",
              channel_submission_active:"旧 SKU 仍有未完成的渠道提交，请先完成对账。",
              archived_identity:"目标尺码组合已有历史 SKU，请先核对历史记录，不能重复创建。",
              retirement_blocked:"旧 SKU 仍有库存、分配或渠道关联，请先处理这些记录再配置尺码。",
              variant_in_use:"旧 SKU 仍有库存或渠道关联，不能直接归档。",
              duplicate_identity:"这些款式、颜色和尺码已有 SKU，请关闭此对话框，在 SKU 列表中点击“本次使用此 SKU”或直接选择已有行；不要新建重复 SKU。",
              ambiguous_identity:"目标尺码组合已有多个同义 SKU，请关闭此对话框，在 SKU 列表中点击“本次使用此 SKU”明确选择要复用的已有行。",
              duplicate_variant_name:"生成的变体名称已存在，请检查来源变体和尺码。",
              hero_coverage_missing:"所选主图版本没有覆盖来源变体，请先补齐对应主图。",
              detail_media_missing:"来源变体缺少详情图，请先补充详情图后再添加尺码。",
              hero_coverage_incomplete:"尺码 SKU 已保存，主图尚未准备完成。请点击重试继续同一次操作。",
              revision_chain_mismatch:"商品已更新，请刷新页面后重新选择来源变体。",
              revision_conflict:"商品已更新，请刷新页面后重新选择来源变体。",
            };
            err.message = reasons[err.reason] || err.message;
            err.keepRequest = !err.code || err.reason === "hero_coverage_incomplete" || err.code === "internal_error";
            if (!err.keepRequest) { sessionStorage.removeItem(pendingKey); pending = null; }
            throw err;
          }
        },
        onComplete:async(result) => {
          const [ws, heroes] = await Promise.all([
            apiFetch(MEDIA_API.workspace(productKey)).then(value => requireObject(value, "商品工作区")),
            apiFetch(MEDIA_API.heroVersions(productKey)).then(requireHeroVersions),
          ]);
          if (state.targetProductKey !== productKey) throw new Error("当前商品已切换。新 SKU 已保存，请重新打开该商品。");
          const assignments = Array.isArray(result.assignments) ? result.assignments : [];
          const options = skuOptionsOf(ws), created = new Set(assignments.map(item => item.internal_sku));
          if (!assignments.length || options.filter(option => created.has(option.internal_sku)).length !== assignments.length) {
            throw new Error("新 SKU 已保存，但列表尚未完整载入，请重试载入。");
          }
          const appliedGrid = pending?.grid || chart;
          state.workspace = ws; state.heroes = heroes; state.options = options;
          state.targetRevision = result.revision_id; state.heroRef = result.hero_version_id || "";
          clearAiSuggestedCategoryTerms();
          state.planId = ""; state.planView = null; state.mode = "new"; state.mediaPrep = null;
          state.selected = options.filter(option => created.has(option.internal_sku)).map(option => {
            const assignment = assignments.find(item => item.internal_sku === option.internal_sku);
            const source = sources.find(item => item.variant_id === assignment.source_variant_id);
            const existing = previous.find(item => item.internal_sku === option.internal_sku);
            const old = existing || previous.find(item => item.internal_sku === source?.internal_sku);
            return {internal_sku:option.internal_sku, variant_id:option.variant_id, variant_key:option.variant_key,
                    price:old?.price || "", qty:existing?.qty || "0", units:old?.units || "1"};
          });
          memberSelectionInitialized = true;
          state.variationAttributes = Object.fromEntries(state.selected.map(item => [item.internal_sku, {...(state.variationAttributes[item.internal_sku] || {})}]));
          state.variationAttributeSources = Object.fromEntries(state.selected.map(item => [item.internal_sku, {...(state.variationAttributeSources[item.internal_sku] || {})}]));
          invalidateOptionalAi();
          if (appliedGrid) {
            state.attributes.SIZE_GRID_ID = appliedGrid.grid_id;
            state.attributeSources.SIZE_GRID_ID = "manual";
            matchSizeGridRows({
              grid: appliedGrid, selected: state.selected, options,
              variationAttributes: state.variationAttributes,
              variationAttributeSources: state.variationAttributeSources,
            });
          }
          const colorSchema = state.categorySchema.find(attr => attr.attribute_id === "COLOR");
          if (colorSchema && state.variationDims.includes("COLOR")) for (const option of options.filter(option => created.has(option.internal_sku))) {
            const attrs = state.variationAttributes[option.internal_sku];
            if (!attrs.COLOR) {
              const color = attributePrefillValue(colorSchema, {facts:{color:option.dimensions?.color}}).value;
              if (color) {
                attrs.COLOR = color;
                state.variationAttributeSources[option.internal_sku].COLOR = "product";
              }
            }
          }
          rememberSizeSelection(true);
          sessionStorage.removeItem(pendingKey);
          fillText("plan-revision", state.targetRevision); paintContent();
          autoFillAttributesFromProduct(); paintCategoryAttributes($("category-attributes"));
          history.replaceState(null, "", `/channel/plans/new?channel_account_key=${encodeURIComponent(state.targetAccountKey)}&product_key=${encodeURIComponent(productKey)}`);
          const createdCount = result.created_count ?? 0;
          const reusedCount = result.reused_count ?? assignments.length;
          const retiredCount = result.retired_count ?? 0;
          const changes = [];
          if (createdCount) changes.push(`新增 ${createdCount} 个 SKU`);
          if (reusedCount) changes.push(`沿用 ${reusedCount} 个现有 SKU 和图片`);
          if (retiredCount) changes.push(`已归档 ${retiredCount} 个 SKU，历史记录已保留`);
          const inventoryNote = createdCount ? "新 SKU 初始库存为 0，已有库存不变。" : "库存不变。";
          setNotice(`尺码配置已保存：${changes.join("，") || "已关联现有 SKU"}。${inventoryNote}`);
        },
      });
    } catch (err) { setNotice(err.message || "无法打开尺码表单。", "editor"); }
  }

  function paintMembersTable() {
    const hint = $("plan-members-hint");
    const activeFixed = selectedPackaging();
    const savedFixed = state.selected[0] || null;
    const fixed = isFixedBundle()
      ? (activeFixed || (savedFixed && {
        ...savedFixed, version: state.packagingVersion,
        name: savedFixed.packaging_name,
        units_per_sale: Number(savedFixed.units || state.packagingUnits || 0),
        hero_sha256: savedFixed.hero_sha256, detail_sha256s: savedFixed.detail_sha256s,
      })) : null;
    const modeSet = $("plan-mode-set")?.closest(".block");
    const heroBlock = $("plan-hero-block");
    const bundlePreview = $("plan-fixed-bundle-preview");
    const memberHead = $("plan-members-body")?.closest("table")?.querySelector("thead");
    if (modeSet) modeSet.hidden = Boolean(fixed);
    if (heroBlock) heroBlock.hidden = Boolean(fixed);
    if (memberHead) memberHead.hidden = Boolean(fixed);
    if (bundlePreview) {
      bundlePreview.hidden = !fixed;
      clearNode(bundlePreview);
      if (fixed) {
        bundlePreview.append(el("h3", { class: "block-title", text: `固定组合 · Pack de ${fixed.units_per_sale} unidades` }));
        bundlePreview.append(el("p", { class: "muted", text: `组合名称：${fixed.name || "固定组合"}。每套 ${fixed.units_per_sale} 件；以下各项组成一套。` }));
        const list = el("ul", { class: "fixed-bundle-components" });
        for (const component of fixed.components || []) {
          list.append(el("li", {}, [
            el("strong", { text: `${component.quantity} 件` }),
            el("span", { text: fixedBundleComponentLabel(component, state.options) }),
            el("small", { class: "mono muted", text: `内部 SKU：${component.internal_sku}` }),
          ]));
        }
        bundlePreview.append(list);
        const componentDimensionsDiffer = ["color", "size"].some((dimension) => {
          const values = (fixed.components || []).map((component) => {
            const option = state.options.find((row) => row.internal_sku === component.internal_sku);
            const value = option?.dimensions?.[dimension] || option?.dimensions?.[dimension.toUpperCase()];
            return typeof value === "string" ? value.trim() : "";
          });
          return values.some((value) => value !== values[0]);
        });
        if (componentDimensionsDiffer) bundlePreview.append(el("p", { class: "hint attr-unfilled", role: "status",
          text: "组成包含不同颜色或尺码；系统只会预填所有组成共有的属性，不会用首个 SKU 代表整套。请确认类目级属性确实描述整套；平台必填项若无法合法表达，校验会阻断发布。" }));
        const gallery = el("div", { class: "fixed-bundle-gallery", "aria-label": "固定组合图片" });
        const hashes = [
          ...(SHA256_RE.test(fixed.hero_sha256 || "") ? [{ sha: fixed.hero_sha256, label: "组合主图" }] : []),
          ...(Array.isArray(fixed.detail_sha256s) ? fixed.detail_sha256s : [])
            .filter((sha) => SHA256_RE.test(sha) && sha !== fixed.hero_sha256)
            .map((sha, index) => ({ sha, label: `组合详情图 ${index + 1}` })),
        ];
        for (const imageRef of hashes) {
          const image = el("img", { src: `/api/v1/products/${encodeURIComponent(state.targetProductKey || "")}/gallery/${imageRef.sha}`,
            alt: imageRef.label, loading: "lazy" });
          image.addEventListener("error", () => { image.replaceWith(el("span", { class: "fixed-bundle-image-missing", text: `${imageRef.label}暂不可预览` })); }, { once: true });
          gallery.append(image);
        }
        if (!hashes.length) gallery.append(el("p", { class: "hint", text: "该配置没有可预览的组合图片；保存时服务端会核验图片并在缺失时阻断发布。" }));
        bundlePreview.append(gallery);
        if (!selectedPackaging()) bundlePreview.append(el("p", { class: "hint attr-unfilled", role: "alert",
          text: "当前包装配置版本不可用或已更新；保留草稿冻结组成，不能用新配置替换确认内容。" }));
        const body = $("plan-members-body");
        clearNode(body);
        body.append(el("tr", { class: "fixed-bundle-member-row" }, [
          el("td", { colspan: "4" }, [
            el("strong", { text: `${fixed.units_per_sale} 件固定组合` }),
            el("span", { class: "muted", text: ` · ${componentDescription(fixed)}` }),
          ]),
        ]));
        if (hint) hint.textContent = "本计划只创建一条组合销售行；每套组成均为商品库中已有规格，不会新增实物 SKU。";
        state.selected = [{
          ...fixedBundleMemberFromPackaging(fixed, state.selected[0] || {}),
          price: state.selected[0]?.price || "", qty: state.selected[0]?.qty || "1", units: String(fixed.units_per_sale),
        }];
        state.modeValue = "one_listing_per_sku";
        state.heroRef = "";
        memberSelectionInitialized = true;
        paintVariationPanel();
        return;
      }
    }
    if (hint && state.targetProductKey) {
      hint.replaceChildren(el("span", { text: "选择要发布的颜色、尺码组合。一个尺码对应一个独立 SKU。 " }),
        el("a", { href: `/products/${encodeURIComponent(state.targetProductKey)}/styles`,
          target: "_blank", rel: "noopener", text: "打开款式与变体" }));
      if (caps.canWrite && !state.confirmed && recoveryPreview.status !== "ready") {
        const expand = el("button", {type:"button", class:"button button-ghost button-small", text:"配置尺码组合"});
        expand.addEventListener("click", openSizeExpansion); hint.append(expand);
      }
    }
    const body = $("plan-members-body");
    clearNode(body);
    if (state.options.length === 0) {
      body.append(el("tr", {}, [el("td", { colspan: "4", class: "muted",
        text: "该商品没有可发布的变体/SKU（无 internal_sku 的变体不可选）。" })]));
      return;
    }
    const recoveryLocked = recoveryPreview.status === "ready";
    if (recoveryLocked && hint) hint.replaceChildren(
      el("span", { text: "恢复范围已按来源销售项锁定，已成功项不会重复发布。需要改变范围，请返回来源计划选择。" }),
      el("a", { href: `/channel/plans/${encodeURIComponent(recoveryPreview.data.source_plan_id)}`, text: "返回来源计划" }),
    );
    const groups = new Map();
    for (const option of state.options) {
      const rawColor = option.dimensions && (option.dimensions.color || option.dimensions.COLOR);
      const color = typeof rawColor === "string" && rawColor.trim() ? rawColor.trim() : "未填写颜色";
      const key = JSON.stringify([option.style_key, sizeSourceColorKey(color)]);
      const group = groups.get(key) || { label: color, style:option.style_name || option.style_key, items: [] };
      group.items.push(option);
      groups.set(key, group);
    }
    const selection = initializeDefaultMemberSelection({
      selected: state.selected,
      options: state.options,
      initialized: memberSelectionInitialized,
      defaultPriceFor,
      units: state.packagingUnits,
    });
    state.selected = selection.selected;
    const defaultSelectAll = selection.defaulted;
    memberSelectionInitialized = selection.initialized;
    const selectedForConflict = state.selected;
    for (const group of groups.values()) {
      const groupId = `sku-group-${[...groups.values()].indexOf(group)}`;
      const conflicts = selectedEquivalentSizeGroups(group.items, selectedForConflict, state.variationAttributes);
      body.append(el("tr", { class: "sku-group-row" }, [
        el("th", { colspan: "4", scope: "colgroup" }, [
          el("span", { class: "sku-group-label", text: `${group.style} · ${group.label}` }),
          el("button", { type: "button", class: "button button-ghost button-small sku-group-toggle",
            disabled: recoveryLocked, "data-sku-group": groupId, text: defaultSelectAll || group.items.every(item => state.selected.some(selected => selected.internal_sku === item.internal_sku)) ? "取消本组" : "全选本组" }),
          el("span", { class: "hint muted", text: `${group.items.length} 个 SKU` }),
        ]),
      ]));
      if (conflicts.length > 0) {
        for (const conflict of conflicts) {
          const choiceButtons = conflict.map(candidate => {
            const choice = caps.canWrite && !state.confirmed
              ? el("button", { type: "button", class: "button button-ghost button-small",
                text: `本次使用此 SKU：${candidate.internal_sku}（尺码：${candidate.size || "未填写"}）` })
              : el("span", { class: "hint muted", text: `已有候选 SKU：${candidate.internal_sku}（尺码：${candidate.size || "未填写"}）` });
            if (choice.addEventListener) choice.addEventListener("click", () => {
              if (!caps.canWrite || state.confirmed || state.inFlight) return;
              // Sync first so a new-plan default selection (state.selected is
              // intentionally empty before the first edit) is represented too.
              syncSelectionsFromContent();
              const narrowed = chooseEquivalentSku(state.selected, conflict, candidate.internal_sku);
              const keep = new Set(narrowed.map(item => item.internal_sku));
              const conflictSkus = new Set(conflict.map(item => item.internal_sku));
              for (const input of document.querySelectorAll(".member-check")) {
                if (conflictSkus.has(input.value)) input.checked = keep.has(input.value);
              }
              syncSelectionsFromContent();
              rememberSizeSelection(true);
              paintMembersTable();
              if (Array.isArray(state.categorySchema) && state.categorySchema.length > 0) paintVariationPanel();
            });
            return choice;
          });
          body.append(el("tr", { class: "sku-identity-conflict", role: "alert" }, [
            el("td", { colspan: "4" }, [
              el("span", { class: "attr-unfilled", text: "同色同义尺码 SKU 已同时选中，请明确本次使用的已有 SKU：" }),
              ...choiceButtons,
            ]),
          ]));
        }
      }
      for (const option of group.items) {
      const existing = state.selected.find((s) => s.internal_sku === option.internal_sku);
      // 新建计划默认全选（可手动取消）；恢复草稿时按已存成员勾选。
      const shouldCheck = !!existing || defaultSelectAll;
      const hero = state.heroes.find(item => item.hero_version_id === state.heroRef);
      const sha = hero?.bindings?.find(binding => binding.variant_id === option.variant_id)?.sha256 || "";
      const preview = SHA256_RE.test(sha)
        ? el("img", { class: "sku-thumb", src: `/api/v1/products/${encodeURIComponent(state.targetProductKey || "")}/gallery/${sha}`, alt: `${option.variant_key} 主图`, loading: "lazy" })
        : el("span", { class: "sku-thumb sku-thumb-empty", text: "—" });
      const row = el("tr", { "data-sku": option.internal_sku, "data-sku-group": groupId }, [
        el("td", {}, [el("input", { type: "checkbox", class: "member-check", value: option.internal_sku,
          checked: shouldCheck, disabled: recoveryLocked, "data-variant": option.variant_key, "aria-label": `选择 ${option.internal_sku}` })]),
        el("td", { class: "sku-identity" }, [preview, el("span", { text: option.dimensions?.size || "未配置尺码" })]),
        el("td", { class: "muted", text: `${option.style_name || option.style_key} · ${option.dimensions?.color || "未填写颜色"}` }),
        el("td", { class: "mono", text: option.internal_sku }),
      ]);
      body.append(row);
      }
    }
  }

  function paintHeroSelect() {
    const select = $("plan-hero-select");
    clearNode(select);
    if (isFixedBundle()) {
      state.heroRef = "";
      return;
    }
    const selectedPackaging = state.packagings.find((item) => item.packaging_id === state.packagingId
      && (!state.packagingVersion || item.version === state.packagingVersion));
    if (state.packagingId) {
      const heroId = selectedPackaging?.hero_version_id || "";
      const hero = state.heroes.find((item) => item.hero_version_id === heroId && item.status === "ready");
      const requiredIds = state.options.filter(option => !state.selected.length || state.selected.some(member => member.internal_sku === option.internal_sku)).map(option => option.variant_id);
      const covers = hero && requiredIds.every(id => (hero.bindings || []).some(binding => binding.variant_id === id));
      select.append(el("option", { value: heroId, text: hero ? (hero.version_name || heroId) : "包装未配置可用主图" }));
      select.value = heroId;
      select.disabled = true;
      state.heroRef = hero && covers ? heroId : "";
      const hint = $("plan-hero-hint");
      if (hint) hint.textContent = !hero || !covers
        ? "包装未配置覆盖全部成员 SKU 的就绪主图，请先到商品「销售包装」补图或更新绑定版本。"
        : "主图来自所选销售包装，发布时会使用此绑定版本。";
      return;
    }
    const hint = $("plan-hero-hint");
    if (hint) hint.textContent = "主图必须覆盖所有已选 SKU。";
    const ready = state.heroes.filter((h) => h.status === "ready");
    if (ready.length === 0) {
      state.heroRef = "";
      select.append(el("option", { value: "", text: "没有就绪（READY）主图版本" }));
      select.disabled = true;
      return;
    }
    select.disabled = false;
    // 入库直达新草稿自动挑选首个 READY 主图；优先匹配当前渠道命名，
    // 仍保留下拉让用户在确认前切换，不把渠道写入提前发生。
    const requiredIds = state.options.filter(option => !state.selected.length || state.selected.some(member => member.internal_sku === option.internal_sku)).map(option => option.variant_id);
    const covers = hero => requiredIds.every(id => (hero.bindings || []).some(binding => binding.variant_id === id));
    const covering = ready.filter(covers).sort((a,b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
    // A recovery must retain its saved media identity; coverage is validated by
    // the server, never repaired by silently selecting another hero version.
    const savedRecoveryHero = recoveryPreview.status === "ready" && state.heroRef
      && ready.some((hero) => hero.hero_version_id === state.heroRef);
    if (!savedRecoveryHero && !ready.some((hero) => hero.hero_version_id === state.heroRef && covers(hero))) {
      state.heroRef = "";
      const channel = state.targetAccount && state.targetAccount.channel;
      const hint = channel === "paris" ? "paris" : channel === "mercado_libre" ? "ml" : "";
      const preferred = hint
        ? covering.find((hero) => `${hero.hero_version_id} ${hero.version_name || ""}`.toLowerCase().includes(hint))
        : null;
      state.heroRef = (preferred || covering[0] || ready[0]).hero_version_id;
    }
    select.append(el("option", { value: "", text: "请选择主图版本…" }));
    for (const hero of ready) {
      const label = hero.version_name
        ? `${hero.version_name}（${hero.hero_version_id}）`
        : hero.hero_version_id;
      select.append(el("option", { value: hero.hero_version_id, text: label }));
    }
    select.value = state.heroRef;
  }

  function contentIssues() {
    refreshPackagingTextPreview();
    const issues = [];
    if (state.selected.length === 0) issues.push("请至少选择一个成员 SKU");
    if (isFixedBundle()) {
      const packaging = selectedPackaging();
      if (!packaging) issues.push("当前固定组合配置不可用或版本已变化，请刷新后重新选择组合");
      else if (!fixedBundleMediaReady(packaging)) issues.push("固定组合必须有一张有效主图和至少一张详情图，并且图片状态就绪");
    } else {
      if (!state.heroRef) issues.push("请选择一个就绪主图版本");
      if (state.packagingId && !state.packagings.some((item) => item.packaging_id === state.packagingId && item.hero_version_id === state.heroRef)) {
        issues.push("销售包装未绑定有效主图，请先到商品销售包装补图");
      }
    }
    if (!state.category) issues.push("请从官方候选中选择类目");
    if (isParisTarget()) {
      if (state.parisCategoriesStatus === "loading" || state.parisVariantStatus === "loading"
          || state.schemaLoadingFor === state.category?.category_id) issues.push("正在读取 Paris 官方类目和属性，请等待完成");
      if (state.parisCategoriesStatus === "error") issues.push("Paris 官方具体类目读取失败，请重试");
      if (state.parisVariantStatus === "error") issues.push("Paris 官方变体属性读取失败，请重试");
      if (state.category && state.loadedCategoryId !== state.category.category_id) issues.push("Paris 官方商品属性尚未成功载入，请重试");
      if (!state.parisClassification?.category_id) issues.push("请选择官方标记为可发布的 Paris 具体类目");
      const description = ($("plan-description-input").value || "").trim();
      if (description && !parisDescriptionCandidates().some((attr) => attr.attribute_id === state.parisDescriptionAttributeId)) {
        issues.push(parisDescriptionCandidates().length
          ? "Paris 官方描述字段尚未能自动匹配，非空描述暂不能提交"
          : "官方商品属性中没有可确认的可写描述字段，非空描述暂不能提交");
      }
    }
    const missingAttrs = requiredAttributeIssues();
    if (missingAttrs.length > 0) issues.push(`请填写必填属性：${missingAttrs.join("、")}`);
    const missingVariation = variationAttributeIssues();
    if (missingVariation.length > 0) issues.push(missingVariation.join("；"));
    const title = ($("plan-title-input").value || "").trim();
    if (!title) issues.push("请填写标题");
    issues.push(...state.packagingCopyIssues);
    return issues;
  }

  function fixedBundleCopyPreview() {
    if (!isFixedBundle()) return { text: "", known: true };
    const packaging = selectedPackaging();
    const workspace = state.workspace;
    if (!packaging || !workspace || workspace.revision_id !== state.targetRevision) return { text: "", known: false };
    const variants = new Map();
    for (const style of Array.isArray(workspace.styles) ? workspace.styles : []) {
      for (const variant of Array.isArray(style.variants) ? style.variants : []) {
        if (variant?.internal_sku) variants.set(variant.internal_sku, { style, variant });
      }
    }
    const rows = [];
    for (const component of packaging.components || []) {
      const pair = variants.get(component.internal_sku);
      const styleName = pair?.style?.name;
      const variantName = pair?.variant?.name;
      const dims = pair?.variant?.dimensions || {};
      if (typeof styleName !== "string" || !styleName.trim()
          || (variantName != null && (typeof variantName !== "string" || !variantName.trim()))) {
        return { text: "", known: false };
      }
      const label = [styleName.trim().replace(/\s+/g, " ")];
      if (typeof variantName === "string") label.push(variantName.trim().replace(/\s+/g, " "));
      const color = dims.color;
      const size = dims.size;
      if (color != null) {
        if (typeof color !== "string" || !color.trim() || color.includes("\n")) return { text: "", known: false };
        label.push(`color ${color.trim()}`);
      }
      if (size != null) {
        if (typeof size !== "string" || !size.trim() || size.includes("\n")) return { text: "", known: false };
        const sizeAlias = size.normalize("NFKC").trim().replace(/\s+/g, " ").toLocaleLowerCase();
        label.push(["one_size", "onesize", "one size", "unica", "única", "talla unica", "talla única"].includes(sizeAlias)
          ? "Talla única" : `talla ${size.trim()}`);
      }
      rows.push(`- ${component.quantity} ${component.quantity === 1 ? "unidad" : "unidades"}: ${label.join(", ")}.`);
    }
    return rows.length === packaging.components.length
      ? { text: ["Composición fija seleccionada:", ...rows, `Total por venta: Pack de ${packaging.units_per_sale} unidades.`].join("\n"), known: true }
      : { text: "", known: false };
  }

  function refreshPackagingTextPreview() {
    const titleInput = $("plan-title-input");
    const descriptionInput = $("plan-description-input");
    if (!titleInput || !descriptionInput) return;
    const packagingMode = Boolean(state.packagingId && Number(state.packagingUnits) > 1);
    const titleCount = Array.from(titleInput.value).length;
    const descriptionCount = Array.from(descriptionInput.value).length;
    const titleLimit = packagingMode ? PACKAGE_TITLE_LIMIT : 500;
    const issues = [];
    if (titleCount > titleLimit) issues.push(`标题最多 ${titleLimit} 字符`);
    if (descriptionCount > PACKAGE_DESCRIPTION_LIMIT) issues.push(`描述最多 ${PACKAGE_DESCRIPTION_LIMIT} 字符`);
    state.packagingCopyIssues = issues;
    const titleHint = $("plan-title-packaging");
    const descHint = $("plan-description-packaging");
    if (!packagingMode) {
      if (titleHint) { titleHint.hidden = true; titleHint.textContent = ""; titleHint.classList.remove("is-invalid"); }
      if (descHint) { descHint.hidden = true; descHint.textContent = ""; descHint.classList.remove("is-invalid"); }
      return;
    }
    const fixed = fixedBundleCopyPreview();
    const suggestion = packagingCopySuggestions(titleInput.value, state.packagingUnits,
      isFixedBundle() ? (fixed.known ? fixed.text : "可按销售包装核对后填写固定组合清单")
        : `Presentación: Pack de ${state.packagingUnits} unidades.`);
    if (titleHint) {
      titleHint.hidden = false;
      titleHint.classList.toggle("is-invalid", titleCount > titleLimit);
      titleHint.textContent = `${suggestion.title} · 当前 ${titleCount}/${titleLimit} 字符${titleCount > titleLimit ? " · 标题超限，请缩短" : ""}`;
    }
    if (descHint) {
      descHint.hidden = false;
      descHint.classList.toggle("is-invalid", descriptionCount > PACKAGE_DESCRIPTION_LIMIT);
      descHint.textContent = `${suggestion.description} · 当前 ${descriptionCount}/${PACKAGE_DESCRIPTION_LIMIT} 字符${descriptionCount > PACKAGE_DESCRIPTION_LIMIT ? " · 描述超限，请缩短" : ""}`;
    }
  }

  function requiredAttributeIssues() {
    // 商品级必填检查跳过已被选为变体维度的属性（其必填由每 SKU 值满足）；
    // 其余属性（allow_variations=false 或未选为维度的属性）保持商品级必填语义。
    // MODEL 不再做“自动默认即视为已填”豁免：官方必填校验必须看到真实值，
    // 不得用占位绕过；合并 Listing 的商品编码由预填写入 attributes（真实值），
    // 独立 Listing 若官方必填则要求用户填写显式型号（或用商品库型号）。
    const dims = usesSkuAttributes()
      ? state.variationDims : [];
    const schema = isParisTarget()
      ? parisProductSchemaWithoutMappedDescription(state.parisProductSchema, state.parisDescriptionAttributeId)
      : (state.categorySchema || []);
    return (schema || [])
      .filter((attr) => attr.read_only !== true
        && !(usesSkuAttributes() && attr.attribute_id === "SIZE_GRID_ROW_ID")
        && (attributeRequirement(attr) === "required" || (attr.attribute_id === "SIZE_GRID_ID" && state.sizeGrids.required))
        && dims.indexOf(attr.attribute_id) === -1
        && !(state.attributes[attr.attribute_id] || "").trim())
      .map((attr) => attr.attribute_id);
  }

  //: 变体属性完整性（S7-01x）：每个已选变体维度对每个已选成员 SKU 均必填；
  //: 未填/已清空 → 返回明确中文（不让保存/进入下一步，不留脏值）。
  function variationAttributeIssues() {
    const issues = [];
    if (!usesSkuAttributes() && !isFixedBundle()) return issues;
    const gridId = (usesSkuAttributes() || isFixedBundle()) && typeof state.attributes.SIZE_GRID_ID === "string"
      ? state.attributes.SIZE_GRID_ID.trim() : "";
    const parisColorId = state.variationDims.find((id) => isParisTarget()
      && isParisOfficialColorAttribute(state.categorySchema.find((attr) => attr.attribute_id === id)));
    if (parisColorId) {
      const duplicate = duplicateParisVariantCombinations({ schema: state.categorySchema, dims: state.variationDims,
        selected: state.selected, rows: state.variationAttributes, listingMode: state.modeValue });
      if (duplicate.size) issues.push(`颜色与尺码组合仍重复：${[...duplicate].join("、")}，请核对图片中的次主色；无法区分时需调整分组`);
    } else if (state.variationDims.indexOf("COLOR") !== -1) {
      const duplicate = duplicateColorSkus(state.variationAttributes, state.selected);
      if (duplicate.size) issues.push(`已填写的变体规格组合重复：${[...duplicate].join("、")}，请核对规格`);
    }
    for (const member of state.selected) {
      const subject = member.sale_identity || member.internal_sku;
      const row = state.variationAttributes[subject] || {};
      for (const dim of state.variationDims) {
        const value = row[dim];
        const attr = state.categorySchema.find((item) => item.attribute_id === dim);
        if ((typeof value !== "string" || !value.trim())
            && variationAttributeValueRequired(attr, { userProduct: isUserProduct() })) {
          issues.push(`${member.sale_identity ? "整套" : `SKU ${member.internal_sku}`} 的变体属性 ${dim} 未填写`);
        }
      }
      if ((usesSkuAttributes() || isFixedBundle()) && gridId) {
        const reason = sizeGridRowIssue(gridId, row.SIZE_GRID_ROW_ID);
        const label = member.sale_identity ? "整套适用尺码" : `SKU ${member.internal_sku} 的尺码表行 ID`;
        if (reason === "missing") issues.push(`${label}未填写`);
        if (reason === "format") issues.push(`${label}格式应为 ${gridId}:<行号>`);
        if (reason === "mismatch") issues.push(`${label}必须属于当前 Grid ${gridId}`);
        const grid = selectedSizeGrid();
        const chartRow = grid?.rows.find(item => item.row_id === row.SIZE_GRID_ROW_ID);
        if (grid && row.SIZE_GRID_ROW_ID && !chartRow) issues.push(`${label}不在当前尺码表中`);
        if (chartRow && row.SIZE && String(row.SIZE).trim().toLocaleLowerCase() !== chartRow.size.trim().toLocaleLowerCase()) {
          issues.push(`${member.sale_identity ? "整套" : `SKU ${member.internal_sku}`} 的尺码 ${row.SIZE} 与所选尺码表行 ${chartRow.size} 不一致`);
        }
      }
    }
    return issues;
  }

  //: 结构归一（不猜值）：把 state.variationAttributes 收敛到当前已选成员与已选维度。
  //: 删除已取消成员/维度的残留值与空值，避免保存时提交隐藏脏值；不新增任何值。
  function reconcileVariationState() {
    const memberSkus = new Set(state.selected.map((m) => m.sale_identity || m.internal_sku));
    for (const sku of Object.keys(state.variationAttributes)) {
      const row = state.variationAttributes[sku];
      if (!row || !memberSkus.has(sku)) {
        delete state.variationAttributes[sku];
        continue;
      }
      const dims = new Set(usesSkuAttributes()
        ? state.variationDims : []);
      if ((usesSkuAttributes() || isFixedBundle()) && typeof state.attributes.SIZE_GRID_ID === "string"
          && state.attributes.SIZE_GRID_ID.trim()) dims.add("SIZE_GRID_ROW_ID");
      for (const attr of Object.keys(row)) {
        const value = row[attr];
        if (!dims.has(attr) || typeof value !== "string" || !value.trim()) {
          delete row[attr];
        }
      }
      if (Object.keys(row).length === 0) delete state.variationAttributes[sku];
    }
  }

  //: 换类目/重新载入官方 Schema 后清理不再有效的每 SKU 变体值（不自动代填、不猜值）：
  //: 维度只保留当前 Schema 中 allow_variations=true 的属性；某属性值域（domain）存在而
  //: 现值不在官方值域内 → 删除该格（需用户按官方值重新选择）。返回被清理的属性列表。
  function reconcileVariationToSchema() {
    const schemaAttrs = Array.isArray(state.categorySchema) ? state.categorySchema : [];
    const byId = new Map(schemaAttrs.map((a) => [a.attribute_id, a]));
    const capableIds = new Set(variationCapableAttrs(schemaAttrs, isUserProduct()).map(a => a.attribute_id));
    state.variationDims = state.variationDims.filter((attr) => {
      return capableIds.has(attr);
    });
    const cleared = [];
    for (const sku of Object.keys(state.variationAttributes)) {
      const row = state.variationAttributes[sku];
      for (const attr of Object.keys(row)) {
        if (attr === "SIZE_GRID_ROW_ID" && (usesSkuAttributes() || isFixedBundle())
            && typeof state.attributes.SIZE_GRID_ID === "string"
            && state.attributes.SIZE_GRID_ID.trim()) continue;
        const schema = byId.get(attr);
        if (!capableIds.has(attr)) {
          delete row[attr];
          if (cleared.indexOf(attr) === -1) cleared.push(attr);
          continue;
        }
        if (!attributeAllowsCustom(schema) && Array.isArray(schema.domain) && schema.domain.length > 0) {
          const value = String(row[attr] || "");
          if (value && schema.domain.indexOf(value) === -1) {
            delete row[attr];
            if (cleared.indexOf(attr) === -1) cleared.push(attr);
          }
        }
      }
      if (Object.keys(row).length === 0) delete state.variationAttributes[sku];
    }
    return cleared;
  }


  // ----- 第 3 步：数值 -----
  function syncSelectionsFromContent() {
    if (isFixedBundle()) {
      const packaging = selectedPackaging();
      if (!packaging) return;
      const previous = state.selected[0] || {};
      state.selected = [fixedBundleMemberFromPackaging(packaging, previous)];
      state.modeValue = "one_listing_per_sku";
      state.heroRef = "";
      state.title = ($("plan-title-input").value || "").trim() || state.title;
      state.description = ($("plan-description-input").value || "").trim() || state.description;
      applyParisMeasurementDescription();
      invalidateStaleListingCopy();
      return;
    }
    const checked = new Set();
    for (const input of document.querySelectorAll(".member-check:checked")) {
      checked.add(input.value);
    }
    if (state.options.length > 0) {
      state.selected = state.options
        .filter((o) => checked.has(o.internal_sku))
        .map((o) => {
          const prev = state.selected.find((s) => s.internal_sku === o.internal_sku);
          return {
            internal_sku: o.internal_sku,
            variant_key: o.variant_key,
            variant_id: o.variant_id,
            price: prev ? prev.price : defaultPriceFor(o.internal_sku),
            qty: prev ? prev.qty : "1",
            units: prev ? prev.units : String(state.packagingUnits || 1),
          };
        });
    }
    // 商品选项不可用（恢复草稿时媒体端点失败）时保留已存成员（服务端仍为权威）
    state.modeValue = (function () {
      const variations = $("plan-mode-variations");
      return variations && variations.checked ? "one_listing_with_variations" : "one_listing_per_sku";
    })();
    state.heroRef = $("plan-hero-select").value || state.heroRef;
    state.title = ($("plan-title-input").value || "").trim() || state.title;
    state.description = ($("plan-description-input").value || "").trim() || state.description;
    applyParisMeasurementDescription();
    // 成员集合可能已变化：同步清理不再有效的每 SKU 变体值（成员变化/收集前调用）。
    reconcileVariationState();
    rememberSizeSelection();
    applyVariantAiSuggestions();
    invalidateStaleListingCopy();
    // 成员集合变化会影响逐 Listing MODEL 计划提示（每 SKU 编码）；仅刷新提示文本。
    updateModeLockUI();
  }

  function defaultPriceFor(internalSku) {
    // New packaging publications require an explicit price, even if a previous
    // publication of this packaging had a saved price. Existing drafts retain members.
    if (state.packagingId) return "";
    const records = (state.accountData && Array.isArray(state.accountData.prices))
      ? state.accountData.prices : [];
    let found = null;
    for (const record of records) {
      if (record.internal_sku === internalSku
          && (record.packaging_id || null) === (state.packagingId || null)) found = record;
    }
    return found ? String(found.amount) : "";
  }

  function unitsFor(member) {
    const q = parseInt(member.qty, 10);
    const u = parseInt(member.units, 10);
    return Number.isInteger(q) && q > 0 && Number.isInteger(u) && u > 0 ? q * u : 0;
  }

  function recalcStep3Note() {
    const total = state.selected.reduce((sum, member) => sum + unitsFor(member), 0);
    $("plan-step3-note").textContent = state.selected.length > 0
      ? isFixedBundle()
        ? `本次发布一条组合销售行，占用基础件数合计 ${total}（${state.selected[0]?.qty || 0} 套 × 每套 ${state.packagingUnits} 件）。售价按每套手动填写；不会生成组件 SKU 的独立 Listing。`
        : `本次发布共 ${state.selected.length} 个成员 SKU，占用基础件数合计 ${total}。`
      : "";
    if (caps.canWrite && state.selected.length && !isFixedBundle()) {
      const save = button("将当前售价保存为渠道售价", "", saveSelectedChannelPrices);
      save.setAttribute("data-ch-write", "");
      save.disabled = state.inFlight;
      $("plan-step3-note").append(
        el("span", { class: "hint", text: " 发布前需保存本地渠道售价（与上表金额一致，不自动推送渠道）：" }),
        save,
        el("span", { id: "plan-price-save-status", role: "status", "aria-live": "polite",
          text: state.priceSaveNotice }),
      );
    }
    const productKey = state.targetProductKey || (state.planView && state.planView.product_key);
    if (productKey) {
      $("plan-step3-note").append(el("p", { class: "hint" }, [
        el("span", { text: isFixedBundle()
          ? "销售套数不会增加实物库存；请确认每套组成对应的实物库存："
          : "商品入库仅创建商品与 SKU；发布数量不会增加实际库存。发布前请录入实际库存：" }),
        el("a", { href: `/products/${encodeURIComponent(productKey)}/inventory`,
          target: "_blank", rel: "noopener", text: "打开库存与成本（新窗口）" }),
      ]));
    }
  }

  async function saveSelectedChannelPrices() {
    if (state.inFlight || !caps.canWrite) return false;
    if (isFixedBundle()) return true; // 固定组合售价只保存在 Listing Plan，不走 SKU 价格 API。
    const status = $("plan-price-save-status");
    const report = (message, kind = "") => {
      state.priceSaveNotice = message;
      if (status) status.textContent = message;
      setNotice(message, kind);
    };
    let bodies;
    try {
      if (!state.selected.length) throw new Error("请先选择成员 SKU。");
      bodies = state.selected.map(member => priceSetBody({
        channel_account_key: state.targetAccountKey || (state.planView && state.planView.channel_account_key),
        product_key: state.targetProductKey || (state.planView && state.planView.product_key),
        packaging_id: state.packagingId || undefined,
        internal_sku: member.internal_sku, amount: member.price,
        note: "发布页显式保存渠道售价",
      }));
    } catch (err) {
      const invalidMember = state.selected.find((member) => !parsePositiveInt(member.price).ok);
      if (invalidMember) {
        state.priceSaveErrors[invalidMember.internal_sku] = {
          message: "请输入大于 0 的整数售价。", invalid: true,
        };
        report(`SKU ${invalidMember.internal_sku} 的售价无效，请输入大于 0 的 CLP 正整数。`, "editor");
        syncStep3Rows();
        document.getElementById(`member-price-${invalidMember.internal_sku}`)?.focus();
      } else {
        report(err?.message || "无法准备渠道售价保存请求，请检查已选 SKU。", "editor");
      }
      return false;
    }
    state.inFlight = true;
    setControlsBusy(true);
    let saved = 0;
    let failedControl = null;
    report("正在保存渠道售价，请等待…");
    try {
      for (const body of bodies) {
        await apiFetch(CHANNEL_API.setPrice(), { method: "POST", body });
        saved += 1;
        delete state.priceSaveErrors[body.internal_sku];
      }
      report(`已保存 ${saved} 个 SKU 的渠道售价（仅本地记录），可以继续确认。`);
      return true;
    } catch (err) {
      const failedSku = bodies[saved]?.internal_sku || "";
      const message = `已保存 ${saved} / ${bodies.length} 个 SKU；${failedSku} 保存失败：${err?.message || "请稍后重试"}。售价格式有效，输入已保留，未自动重试。`;
      state.priceSaveErrors[failedSku] = { message: `保存失败：${err?.message || "请稍后重试"}。售价格式有效，可修改后重试。`, invalid: false };
      report(message, "editor");
      syncStep3Rows();
      failedControl = document.getElementById(`member-price-${failedSku}`);
      return false;
    } finally {
      state.inFlight = false;
      setControlsBusy(false);
      updateModeLockUI();
      if (failedControl) failedControl.focus();
    }
  }

  function updateUnitsCell(member) {
    const key = member.sale_identity || member.internal_sku;
    const row = document.querySelector(`#plan-step3-members tr[data-sku="${CSS.escape(key)}"]`);
    const lastCell = row && row.lastElementChild;
    if (lastCell) lastCell.textContent = String(unitsFor(member) || "—");
    recalcStep3Note();
  }

  function renderBulkPricing() {
    let host = $("plan-bulk-pricing");
    if (!host) {
      host = el("div", { id: "plan-bulk-pricing", class: "sku-bulk-toolbar" });
      $("plan-step3-members").closest("table").before(host);
    }
    clearNode(host);
    if (!state.selected.length) return;
    const scope = el("select", { "aria-label": "批量设置范围" }, [
      el("option", { value: "all", text: `全部 ${state.selected.length} 个 SKU` }),
    ]);
    const colors = new Map();
    for (const member of state.selected) {
      const option = state.options.find(o => o.internal_sku === member.internal_sku);
      const color = option?.dimensions?.color || option?.dimensions?.COLOR || "";
      if (typeof color === "string" && color) colors.set(color, true);
    }
    for (const color of colors.keys()) scope.append(el("option", { value: color, text: `颜色：${color}` }));
    const price = el("input", { type: "number", min: "1", step: "1", inputmode: "numeric",
      placeholder: "统一售价 CLP", "aria-label": "批量售价 CLP" });
    const quantity = el("input", { type: "number", min: "1", step: "1", inputmode: "numeric",
      placeholder: state.packagingId ? "每个 SKU 销售套数" : "每个 SKU 发布数量",
      "aria-label": state.packagingId ? "批量每个 SKU 销售套数" : "批量每个 SKU 发布数量" });
    const feedback = el("span", { role: "status", class: "hint", "aria-live": "polite" });
    const applyValue = (field, input, label) => {
      const scopeOf = (member) => {
        const option = state.options.find(o => o.internal_sku === member.internal_sku);
        return option?.dimensions?.color || option?.dimensions?.COLOR || "";
      };
      const result = applyBulkMemberInteger({ members: state.selected, field, value: input.value,
        scope: scope.value, scopeOf });
      if (!result.ok) { feedback.textContent = `请输入大于 0 的整数${label}。`; input.focus(); return; }
      state.selected = result.members;
      for (const member of state.selected) {
        const matching = scope.value === "all" || scopeOf(member) === scope.value;
        if (!matching) continue;
        const rowKey = member.sale_identity || member.internal_sku;
        const control = document.getElementById(`member-${field}-${rowKey}`);
        if (control) control.value = member[field];
        if (field === "qty") {
          const row = document.querySelector(`#plan-step3-members tr[data-sku="${CSS.escape(rowKey)}"]`);
          if (row?.lastElementChild) row.lastElementChild.textContent = String(unitsFor(member) || "—");
        }
        if (field === "price") {
          delete state.priceSaveErrors[member.internal_sku];
          control?.removeAttribute("aria-invalid");
          control?.removeAttribute("aria-describedby");
          control?.closest(".numeric-cell")?.querySelector(".alert-error")?.remove();
        }
      }
      if (field === "price" && state.priceSaveNotice) {
        state.priceSaveNotice = "";
        setNotice("");
      }
      feedback.textContent = `已填写 ${result.changed} 个 SKU 的${label}，请核对后保存。`;
      recalcStep3Note();
    };
    const applyPrice = button("应用售价", "", () => applyValue("price", price, "售价"));
    const applyQuantity = button("应用数量", "", () => applyValue("qty", quantity, "发布数量"));
    host.append(el("strong", { text: "批量填写" }), scope,
      el("label", { class: "field-label", text: "售价（CLP）" }), price, applyPrice,
      el("label", { class: "field-label", text: state.packagingId ? "每个 SKU 销售套数" : "每个 SKU 发布数量" }),
      quantity, applyQuantity, feedback);
  }

  function syncStep3Rows() {
    const body = $("plan-step3-members");
    renderBulkPricing();
    clearNode(body);
    if (state.selected.length === 0) {
      body.append(el("tr", {}, [el("td", { colspan: "6", class: "muted",
        text: "请先在第 2 步选择至少一个成员 SKU。" })]));
      return;
    }
    const packageMode = Boolean(state.packagingId);
    const fixedBundle = isFixedBundle();
    const bulk = $("plan-bulk-pricing");
    if (bulk) bulk.hidden = fixedBundle;
    const headers = body.closest("table")?.querySelectorAll("thead th") || [];
    if (headers[0]) headers[0].textContent = fixedBundle ? "销售成员" : "内部 SKU";
    if (headers[1]) headers[1].textContent = fixedBundle ? "每套组成" : "规格";
    if (headers[2]) headers[2].textContent = isParisTarget() && state.parisPricing.samePrice === false
      ? `${state.parisPricing.stores.find((row) => row.id === state.parisPricing.storePriceId)?.name || "主站"} 售价（CLP）`
      : "售价（CLP）";
    if (headers[3]) headers[3].textContent = packageMode ? "销售套数 Q" : "发布数量";
    if (headers[4]) headers[4].textContent = packageMode ? "每套实物件数 N" : "每件组数";
    if (headers[5]) headers[5].textContent = packageMode ? "实际占用件数 Q × N" : "占用基础件数";
    for (const member of state.selected) {
      if (packageMode) member.units = String(state.packagingUnits);
      const option = state.options.find((o) => o.internal_sku === member.internal_sku) || {};
      const required = unitsFor(member) > 0 ? String(unitsFor(member)) : "—";
      const rowKey = fixedBundle ? member.sale_identity : member.internal_sku;
      const row = el("tr", { "data-sku": rowKey }, [
        el("td", { class: fixedBundle ? "fixed-bundle-row-label" : "mono", text: fixedBundle ? `固定组合 · Pack de ${member.units} unidades` : member.internal_sku }),
        el("td", { class: "muted", text: fixedBundle ? componentDescription(member) : (skuLabelText(option) || option.variant_key || member.variant_key) }),
        numericCell("price", member, fixedBundle ? "每套售价（CLP）" : "售价（CLP）", false, rowKey),
        numericCell("qty", member, packageMode ? "销售套数 Q" : "发布数量", false, rowKey),
        numericCell("units", member, packageMode ? "每套实物件数 N（固定）" : "每件组数", packageMode, rowKey),
        el("td", { text: required }),
      ]);
      body.append(row);
    }
    recalcStep3Note();
    syncParisOverrideFallbacks();
  }

  function syncParisOverrideFallbacks() {
    for (const input of document.querySelectorAll("[data-paris-store-price][data-paris-sale-key]")) {
      const storeId = input.dataset.parisStorePrice;
      const saleKey = input.dataset.parisSaleKey;
      if (state.parisPricing.priceOverrides?.[storeId]?.[saleKey] !== undefined) continue;
      const member = state.selected.find((item) => (item.sale_identity || item.internal_sku) === saleKey);
      if (member) {
        input.value = "";
        input.placeholder = String(member.price || "");
      }
    }
  }

  function numericCell(field, member, labelText, readOnly = false, rowKey = member.internal_sku) {
    const priceError = field === "price" ? state.priceSaveErrors[member.internal_sku] : null;
    const cell = el("div", { class: "numeric-cell" }, [
      el("label", { class: "field-label", for: `member-${field}-${rowKey}`, text: labelText }),
      el("input", { type: "number", min: "1", step: "1", inputmode: "numeric",
        id: `member-${field}-${rowKey}`, value: member[field], readonly: readOnly,
        "data-field": field, "data-sku": rowKey, autocomplete: "off",
        "aria-invalid": priceError?.invalid ? "true" : null,
        "aria-describedby": priceError ? `member-price-error-${rowKey}` : null }),
    ]);
    if (priceError) cell.append(el("span", { id: `member-price-error-${rowKey}`, class: "alert alert-error",
      role: "alert", text: priceError.message }));
    const wrap = el("td", {}, [cell]);
    return wrap;
  }

  function step3Issues() {
    const issues = [];
    for (const member of state.selected) {
      for (const field of ["price", "qty", "units"]) {
        const parsed = parsePositiveInt(member[field]);
        if (!parsed.ok) {
          issues.push(`${isFixedBundle() ? "固定组合" : `SKU ${member.internal_sku}`} 的${field === "price" ? "售价" : field === "qty" ? "发布数量" : "每件组数"}：${parsed.message}`);
        }
      }
    }
    if (isParisTarget()) {
      const eligibilityIssue = parisPricingEligibilityIssue();
      if (eligibilityIssue) issues.push(eligibilityIssue);
      if (state.parisPricing.status === "success" && parisPricingEligibilityMatches({
        categoryId: state.parisClassification?.category_id,
        eligibilityCategoryId: state.parisPricing.eligibilityCategoryId,
        eligibleChannelIds: state.parisPricing.eligibleChannelIds })) {
        if (!state.parisPricing.stores.some((row) => row.id === state.parisPricing.storePriceId)) issues.push("请选择 Paris 官方店铺价目");
        const selectedSites = new Set(state.parisPricing.selectedStorePriceIds || []);
        if (state.parisPricing.storePriceId && !selectedSites.has(state.parisPricing.storePriceId)) {
          issues.push("主站必须包含在已选择的 Paris 可用站点中");
        }
        if (!selectedSites.size) issues.push("请至少选择一个 Paris 可用站点");
        for (const id of selectedSites) if (!state.parisPricing.eligibleStoreIds.includes(id)) {
          issues.push("所选 Paris 站点未获当前具体类目发布资格，请重新选择");
        }
        if (!state.parisPricing.priceTypes.some((row) => row.id === state.parisPricing.priceTypeId)) issues.push("请选择 Paris 官方价格类型");
        if (!state.parisPricing.samePrice) for (const [storeId, rows] of Object.entries(state.parisPricing.priceOverrides || {})) {
          if (!selectedSites.has(storeId) || storeId === state.parisPricing.storePriceId) continue;
          for (const [saleKey, value] of Object.entries(rows || {})) {
            if (value !== "" && !parsePositiveInt(String(value)).ok) issues.push(`Paris 附加站点 ${storeId} 的 ${saleKey} 售价必须为正整数`);
          }
        }
      }
      if (parisMemberPricesMismatch(state.selected, state.modeValue)) {
        issues.push("Paris 同一 Listing 中的全部变体必须使用相同售价");
      }
    }
    return issues;
  }

  // ----- 第 4 步：复查与确认 -----
  function collectDraftInput() {
    syncSelectionsFromContent();
    syncStep3Rows();
    return {
      channel_account_key: state.targetAccountKey
        || (state.targetAccount && state.targetAccount.channel_account_key)
        || (state.planView && state.planView.channel_account_key) || "",
      product_key: state.targetProductKey || (state.planView && state.planView.product_key) || "",
      source_revision_id: state.targetRevision || (state.planView && state.planView.source_revision_id) || "",
      publishing_model: isUserProduct() ? "user_product" : null,
      listing_mode: state.modeValue || (state.planView && state.planView.listing_mode) || "",
      packaging_id: state.packagingId || undefined,
      packaging_version: state.packagingVersion || undefined,
      members: state.selected.map((m) => ({
        ...(m.packaging_kind === "fixed_bundle" ? {
          packaging_kind: "fixed_bundle", sale_identity: m.sale_identity,
          components: m.components, packaging_name: m.packaging_name,
        } : { internal_sku: m.internal_sku, variant_key: m.variant_key }),
        price_clp: m.price, publish_quantity: m.qty, units_per_sale: m.units,
      })),
      content: {
        category_id: state.category ? state.category.category_id : "",
        ...(isParisTarget() && state.parisClassification ? {
          paris_classification: { family_id: state.category.category_id,
            category_id: state.parisClassification.category_id },
        } : {}),
        ...(isParisTarget() && state.parisDescriptionAttributeId ? {
          paris_description_attribute_id: state.parisDescriptionAttributeId,
        } : {}),
        ...(isParisTarget() && state.parisPricing.storePriceId && state.parisPricing.priceTypeId ? {
          paris_pricing: buildParisPricingPayload({ ...state.parisPricing, members: state.selected }),
        } : {}),
        title: ($("plan-title-input").value || "").trim(),
        description: ($("plan-description-input").value || "").trim(),
        attributes: Object.fromEntries(Object.entries(writableChannelAttributes(modelAttributesForDraft(), isParisTarget() ? state.parisProductSchema : state.categorySchema))
          .filter(([id]) => !isParisTarget() || id !== state.parisDescriptionAttributeId)
          .filter(([id]) => !state.packagingId || !["SALE_FORMAT", "UNITS_PER_PACK"].includes(id))),
        // 每 SKU 变体属性值（内容模型第六键；只含非空值；归一/完整性由
        // planDraftBody 校验，严禁从 variant_key/规格名猜测值或自动选择维度）。
        variation_attributes: isFixedBundle()
          ? (() => {
              const saleIdentity = state.selected[0]?.sale_identity;
              const values = saleIdentity ? state.variationAttributes[saleIdentity] : null;
              const clean = values ? nonEmptyVariationAttributes(values, isParisTarget() ? state.parisVariantSchema : state.categorySchema) : {};
              return Object.keys(clean).length ? { [saleIdentity]: clean } : {};
            })()
          : Object.fromEntries(Object.entries(state.variationAttributes).map(([sku, values]) =>
            [sku, nonEmptyVariationAttributes(values, isParisTarget() ? state.parisVariantSchema : state.categorySchema)]
          ).filter(([, values]) => Object.keys(values).length > 0)),
      },
      hero_version_refs: state.heroRef ? [state.heroRef] : [],
    };
  }

  function sizeGuidanceRecoveryStorageKey(accountKey, productKey, revisionId) {
    return `commerce-size-guidance-plan:${accountKey}:${productKey}:${revisionId}`;
  }

  function storeSizeGuidanceRecovery(body, requestKey) {
    const storageKey = sizeGuidanceRecoveryStorageKey(body.channel_account_key, body.product_key, body.source_revision_id);
    state.sizeGuidanceCreateKey = requestKey;
    state.sizeGuidancePendingBody = JSON.stringify(body);
    try { sessionStorage.setItem(storageKey, JSON.stringify({body, requestKey})); } catch { /* live form stays available */ }
    const url = new URL("/channel/plans/new", window.location.origin);
    url.searchParams.set("channel_account_key", body.channel_account_key);
    url.searchParams.set("product_key", body.product_key);
    window.history.replaceState({}, "", url.pathname + url.search);
  }

  function clearSizeGuidanceRecovery(body) {
    try { sessionStorage.removeItem(sizeGuidanceRecoveryStorageKey(body.channel_account_key, body.product_key, body.source_revision_id)); } catch { /* server draft remains authoritative */ }
    state.sizeGuidanceCreateKey = "";
    state.sizeGuidancePendingBody = "";
  }

  async function restoreSizeGuidanceRecovery() {
    const key = sizeGuidanceRecoveryStorageKey(state.targetAccountKey, state.targetProductKey, state.targetRevision);
    let saved;
    try { saved = JSON.parse(sessionStorage.getItem(key) || "null"); } catch { saved = null; }
    const body = saved?.body;
    if (!body || body.source_revision_id !== state.targetRevision || body.product_key !== state.targetProductKey
        || body.channel_account_key !== state.targetAccountKey || !Array.isArray(body.members)) return false;
    const activeSkus = new Set(state.options.map(option => option.internal_sku));
    const validMembers = body.members.every(member => member.packaging_kind === "fixed_bundle"
      ? Array.isArray(member.components) && member.components.every(component => activeSkus.has(component.internal_sku))
      : activeSkus.has(member.internal_sku));
    if (!validMembers) {
      setNotice("已找到新 Revision 的本地恢复草稿，但其成员 SKU 已不在当前商品中。原草稿仍保留；请人工核对后重建成员。", "editor");
      return false;
    }
    const packaging = state.packagings.find(item => item.packaging_id === body.packaging_id
      && item.version === body.packaging_version);
    fromPlanView({...body, units_per_sale: packaging?.units_per_sale ?? null,
      plan_id: "", status: "draft", channel: state.targetAccount?.channel || ""});
    state.planId = "";
    state.sizeGuidanceCreateKey = typeof saved.requestKey === "string" ? saved.requestKey : "";
    state.sizeGuidancePendingBody = JSON.stringify(body);
    $("plan-title-input").value = body.content?.title || "";
    $("plan-description-input").value = body.content?.description || "";
    // selectCategory preserves checked rows from the DOM. Populate the recovered
    // members first so an empty pre-recovery table cannot clear their selection.
    paintMembersTable();
    await selectCategory(state.category);
    state.planView = null;
    paintMembersTable(); paintCategoryAttributes($("category-attributes")); paintPackagingSelector(); paintContent(); paintSteps();
    setNotice("已恢复尺码 Revision 更新后的本地计划内容。检查主图、包装与字段后保存；上次创建结果若未知，会用相同请求键安全核对。", "editor");
    return true;
  }

  function recoveryContentKey() {
    try { return JSON.stringify(planDraftBody(collectDraftInput())); }
    catch { return ""; }
  }

  function recoveryDiffText(value) {
    if (value == null || value === "") return "（空）";
    if (typeof value !== "object") return String(value);
    const labels = {
      category_id: "类目 ID", category: "类目", title: "标题", description: "描述",
      internal_sku: "SKU", price_clp: "售价（CLP）", publish_quantity: "发布数量",
      units_per_sale: "每件销售单位", attributes: "属性", variations: "变体",
      listing_mode: "刊登方式", family_id: "家族 ID", quantity: "数量",
    };
    const lines = [];
    const visit = (node, path = "") => {
      if (node == null || typeof node !== "object") {
        const key = path.split(".").at(-1) || "值";
        const label = labels[key] || key;
        lines.push(`${label}：${node == null ? "（空）" : String(node)}`);
        return;
      }
      if (Array.isArray(node)) {
        if (!node.length) lines.push(`${path ? `${path}：` : ""}（空）`);
        node.forEach((item, index) => visit(item, `${path}[${index + 1}]`));
        return;
      }
      const entries = Object.entries(node);
      if (!entries.length) { lines.push(`${path ? `${path}：` : ""}（空）`); return; }
      for (const [key, child] of entries) {
        const label = labels[key] || key;
        visit(child, path ? `${path} · ${label}` : label);
      }
    };
    visit(value);
    return lines.join("；");
  }

  function recoveryDiffCategoryText(value) {
    if (value && typeof value === "object") {
      const categoryId = value.category_id || value.categoryId || value.id;
      const name = value.path || value.name;
      if (name) return `${name}${categoryId && name !== categoryId ? `（${categoryId}）` : ""}`;
      if (categoryId && state.category?.category_id === categoryId && state.category.name) {
        return `${state.category.name}（${categoryId}）`;
      }
      if (categoryId) return `类目 ${categoryId}`;
    }
    if (typeof value === "string" && state.category?.category_id === value && state.category.name) {
      return `${state.category.name}（${value}）`;
    }
    return recoveryDiffText(value);
  }

  function paintRecoveryPreview() {
    const host = $("plan-recovery-preview");
    if (!host) return;
    host.replaceChildren();
    const preview = recoveryPreview.data;
    if (recoveryPreview.status === "ordinary") { host.hidden = true; return; }
    if (recoveryPreview.status === "loading") {
      host.hidden = false;
      host.append(el("h3", { class: "block-title", text: "恢复来源与差异" }),
        el("p", { class: "hint muted", text: "正在读取来源关联和类目差异…" }));
      return;
    }
    if (recoveryPreview.status === "error") {
      host.hidden = false;
      host.append(el("h3", { class: "block-title", text: "恢复来源与差异" }),
        el("p", { class: "progress-error", role: "alert", text: recoveryPreview.error }),
        button("重试读取恢复差异", "button button-ghost", () => { void loadRecoveryPreview({ retry: true }); }));
      if (recoveryPreview.sourceChanged && recoveryPreview.data?.source_plan_id) {
        host.append(el("a", { class: "button button-ghost", href: `/channel/plans/${encodeURIComponent(recoveryPreview.data.source_plan_id)}`, text: "返回来源计划刷新恢复资格" }));
      }
      return;
    }
    if (!preview) { host.hidden = true; return; }
    host.hidden = false;
    host.append(el("h3", { class: "block-title", text: "恢复来源与差异" }),
      el("p", { class: "hint muted", text: `来源计划：${preview.source_plan_id}。来源提交与商品成员保持关联；此新尝试不会重发已成功的源销售项。` }));
    host.append(el("p", { class: "hint muted", text: "以下差异来自最近保存的恢复草稿。修改后请保存草稿更新差异；最终确认前系统会再次核对。" }));
    const differences = Array.isArray(preview.differences) ? preview.differences : [];
    if (differences.length) {
      const table = el("table", { class: "data-table recovery-diff-table" });
      table.append(el("thead", {}, [el("tr", {}, ["字段", "来源内容", "恢复计划"].map((text) => el("th", { scope: "col", text })))]));
      const body = el("tbody");
      for (const diff of differences) {
        body.append(el("tr", {}, [
          el("th", { scope: "row", text: String(diff.label || diff.field || "字段") }),
          el("td", { text: /categor|类目|family/i.test(String(diff.field || diff.label || ""))
            ? recoveryDiffCategoryText(diff.before) : recoveryDiffText(diff.before) }),
          el("td", { text: /categor|类目|family/i.test(String(diff.field || diff.label || ""))
            ? recoveryDiffCategoryText(diff.after) : recoveryDiffText(diff.after) }),
        ]));
      }
      table.append(body);
      host.append(table);
    } else host.append(el("p", { class: "hint muted", text: "当前没有字段差异。" }));
    const unitCount = Array.isArray(preview.units) ? preview.units.length : 0;
    host.append(el("p", { class: "hint muted", text: `恢复计划包含 ${unitCount} 个来源销售项；逐项提交状态见计划进度。` }));
    const unknownIds = Array.isArray(preview.unknown_submission_ids) ? preview.unknown_submission_ids : [];
    if (unknownIds.length) {
      if (preview.inventory_notice?.source_unknown_reservation_retained === true) {
        host.append(el("p", { class: "progress-error", role: "status", text: "原未知占用保留，新尝试需额外预留库存。" }));
      }
      host.append(el("p", { class: "hint muted", text: `包含 ${unknownIds.length} 个结果未知的来源提交。必须先由管理员核对渠道后台，确认不存在商品并接受重复创建风险。` }));
    }
    const reason = el("textarea", { id: "recovery-confirm-reason", rows: "2", maxlength: "500",
      "aria-label": "恢复确认原因", placeholder: "填写本次恢复与核对理由（必填）" });
    reason.value = recoveryPreview.reason || "";
    reason.addEventListener("input", () => {
      recoveryPreview.reason = reason.value;
      paintWriteControls();
    });
    host.append(el("label", { class: "hint muted", for: "recovery-confirm-reason", text: "确认原因" }), reason);
    if (unknownIds.length && caps.isAdmin) {
      const notFound = el("input", { id: "recovery-manual-not-found", type: "checkbox", checked: recoveryPreview.manualNotFound === true });
      notFound.addEventListener("change", () => { recoveryPreview.manualNotFound = notFound.checked; paintWriteControls(); });
      const risk = el("input", { id: "recovery-duplicate-risk", type: "checkbox", checked: recoveryPreview.duplicateRisk === true });
      risk.addEventListener("change", () => { recoveryPreview.duplicateRisk = risk.checked; paintWriteControls(); });
      host.append(el("label", {}, [notFound, document.createTextNode(" 我已在渠道后台核对，确认没有对应商品")]),
        el("label", {}, [risk, document.createTextNode(" 我接受再次创建可能造成重复商品的风险")]),
        el("p", { class: "hint muted", text: "未知结果不会自动重试；上述人工核对和风险确认将随本次确认一并留痕。" }));
    } else if (unknownIds.length) {
      host.append(el("p", { class: "progress-error", role: "status", text: "当前角色不能确认结果未知的恢复计划；请管理员完成后台核对。" }));
    }
  }

  async function loadRecoveryPreview({ retry = false, captureContent = true } = {}) {
    if (!state.planId || state.planView?.status !== "draft") return;
    if (recoveryPreview.loading || (!retry && recoveryPreview.status !== "idle")) return;
    recoveryPreview.loading = true;
    recoveryPreview.status = "loading";
    paintRecoveryPreview();
    paintWriteControls();
    try {
      const payload = await apiFetch(CHANNEL_API.planRecoveryPreview(state.planId));
      const data = requireObject(payload, "恢复差异");
      recoveryPreview.data = data;
      if (data.source_changed_since_draft === true) {
        const changed = new Error("来源提交状态已变化，请返回来源计划核对，不能继续确认。");
        changed.reason = "source_changed_since_draft";
        throw changed;
      }
      recoveryPreview.status = "ready";
      recoveryPreview.sourceChanged = false;
      // During resume, controls still hold template defaults. Do not collect them
      // until hydration has restored the saved plan. Confirmation always reloads.
      recoveryPreview.reviewedContentKey = captureContent ? recoveryContentKey() : "";
      if (!Array.isArray(data.unknown_submission_ids) || data.unknown_submission_ids.length === 0) {
        recoveryPreview.reason ||= "修正类目后重新提交";
      }
      recoveryPreview.manualNotFound = false;
      recoveryPreview.duplicateRisk = false;
    } catch (err) {
      if (err?.reason === "not_recovery_plan") {
        recoveryPreview.status = "ordinary";
        recoveryPreview.data = null;
      } else {
        recoveryPreview.status = "error";
      recoveryPreview.sourceChanged = err?.reason === "source_changed_since_draft" || err?.code === "source_changed_since_draft";
      recoveryPreview.error = recoveryPreview.sourceChanged
          ? "来源提交状态已变化，请刷新来源恢复资格并重新载入本恢复计划差异；确认已暂停。"
          : recoveryErrorText(err);
      }
    } finally {
      recoveryPreview.loading = false;
      paintRecoveryPreview();
      paintWriteControls();
    }
  }

  function recoveryConfirmationBody() {
    if (recoveryPreview.status !== "ready" || !recoveryPreview.data) return null;
    const preview = recoveryPreview.data;
    const reason = String(recoveryPreview.reason || "").trim();
    if (!reason) return null;
    const requiresAttestation = preview.attestation_required === true;
    if (requiresAttestation && (!caps.isAdmin || recoveryPreview.manualNotFound !== true || recoveryPreview.duplicateRisk !== true)) return null;
    return {
      expected_source_fingerprint: preview.source_fingerprint,
      manual_not_found: requiresAttestation ? true : false,
      duplicate_risk_acknowledged: requiresAttestation ? true : false,
      reason,
    };
  }

  function paintStep4() {
    paintRecoveryPreview();
    const reviewHost = $("plan-review");
    clearNode(reviewHost);
    if (isParisTarget()) {
      const eligibilityIssue = parisPricingEligibilityIssue();
      if (eligibilityIssue) {
        reviewHost.append(el("p", { class: "state-line attr-unfilled", role: "status", text: eligibilityIssue }));
        return;
      }
    }
    const draft = collectDraftInput();
    let body;
    try {
      body = planDraftBody(draft);
    } catch (err) {
      reviewHost.append(el("p", { class: "state-line", text: (err && err.message) || "计划内容不完整。" }));
      return;
    }
    const dl = el("dl", { class: "identity-meta" });
    const fixedBundle = body.members[0]?.packaging_kind === "fixed_bundle";
    const rows = [
      ["账号", body.channel_account_key],
      ["商品", body.product_key],
      ["来源 Revision", body.source_revision_id],
      ["组合方式", fixedBundle ? "固定组合 · 一个销售成员"
        : isUserProduct() ? "同一商品系列 · 变体平铺" : listingModeZh(body.listing_mode)],
      [fixedBundle ? "销售成员" : "成员 SKU", fixedBundle ? "1 个固定组合" : String(body.members.length)],
      ...(body.packaging_id ? [["销售包装", fixedBundle
        ? `${body.members[0].packaging_name} · ${body.members[0].sale_identity} · 每套 ${body.members[0].units_per_sale} 件`
        : `${body.packaging_id} · 每套 ${body.members[0]?.units_per_sale || "—"} 件`]] : []),
      ...(isParisTarget() ? [["商品家族", state.category?.name || "已选官方商品家族"]]
        : [["类目 ID", body.content.category_id]]),
      ...(isParisTarget() && body.content.paris_classification ? [["Paris 具体类目",
        state.parisClassification?.path || state.parisClassification?.name || body.content.paris_classification.category_id]] : []),
      ...(isParisTarget() && body.content.paris_pricing ? [["Paris 发布站点", [body.content.paris_pricing.store_price_id,
        ...(body.content.paris_pricing.additional_store_price_ids || [])].map((id) =>
        state.parisPricing.stores.find((row) => row.id === id)?.name || id).join("、")],
        ["站点售价", state.parisPricing.samePrice ? "各站使用相同售价"
          : "各站可分别定价；附加站点未填写的成员沿用主站价格"],
        ["Paris 价格类型", state.parisPricing.priceTypes.find((row) => row.id === body.content.paris_pricing.price_type_id)?.name || body.content.paris_pricing.price_type_id]] : []),
      ["标题", body.content.title],
    ];
    for (const [label, value] of rows) {
      dl.append(el("div", { class: "meta-cell" },
        [el("dt", { text: label }), el("dd", { text: String(value) })]));
    }
    const modelPlan = effectiveModelPlan();
    const members = el("ul", { class: "review-members" });
    for (const member of body.members) {
      const fixedMember = member.packaging_kind === "fixed_bundle";
      const item = el("li", { text: "" }, [
        el("span", { class: fixedMember ? "fixed-bundle-row-label" : "mono",
          text: fixedMember ? `${member.packaging_name} · ${member.sale_identity}` : member.internal_sku }),
        el("span", { class: "muted", text: fixedMember
          ? ` 每套售价 ${formatClp(member.price_clp)} · ${member.publish_quantity} 套 × 每套 ${member.units_per_sale} 件 = ${member.publish_quantity * member.units_per_sale} 件实际占用`
          : body.packaging_id
            ? ` 包装售价 ${formatClp(member.price_clp)} · ${member.publish_quantity} 套 × 每套 ${member.units_per_sale} 件 = ${member.publish_quantity * member.units_per_sale} 件`
          : ` 售价 ${formatClp(member.price_clp)} · 数量 ${member.publish_quantity} × ${member.units_per_sale}/组` }),
      ]);
      if (isParisTarget() && body.content.paris_pricing?.additional_store_price_ids?.length) {
        const saleKey = member.sale_identity || member.internal_sku;
        const prices = body.content.paris_pricing.additional_store_price_ids.map((storeId) => {
          const storeName = state.parisPricing.stores.find((row) => row.id === storeId)?.name || storeId;
          const price = body.content.paris_pricing.price_overrides?.[storeId]?.[saleKey] ?? member.price_clp;
          return `${storeName} ${formatClp(price)}`;
        });
        item.append(el("span", { class: "muted", text: ` 附加站点售价：${prices.join("；")}` }));
      }
      if (fixedMember) item.append(el("span", { class: "variation-combo", text: componentDescription(member) }));
      // 确认冻结前的最终 MODEL 预览：逐 Listing 显示将写入渠道的型号值及其来源。
      const modelValue = fixedMember ? "" : (modelPlan.bySku[member.internal_sku] || "");
      const modelSource = ATTRIBUTE_SOURCE_ZH[modelPlan.source] || ATTRIBUTE_SOURCE_ZH.missing;
      const modelText = fixedMember ? " MODEL：整体组合，不从组件 SKU 推断。" : modelPlan.source === "none"
        ? " MODEL: （已清空，不会注入默认值）"
        : ` MODEL: ${modelValue || "（待补充）"}（${modelSource}）`;
      item.append(el("span", { class: "effective-model", text: modelText }));
      // S7-01x：第 4 步摘要显示该 SKU 的变体属性组合（每 SKU 值；无则不加）。
      const combo = fixedMember ? "" : isParisTarget()
        ? parisSkuVariationText(body.content.variation_attributes, member.internal_sku)
        : skuVariationText(body.content.variation_attributes, member.internal_sku);
      if (combo) {
        item.append(el("span", { class: "variation-combo", text: combo }));
      }
      members.append(item);
    }
    reviewHost.append(dl, members);
    // 第 4 步固定区块顺序（模板 DOM 顺序）：计划复查 → 渠道图片准备 → 校验结果 →
    // 写入操作（确认按钮与渠道图片就绪硬联动）。
    paintMediaPrep();
    paintChecks();
    paintWriteControls();
  }

  //: 渠道图片准备区块（S7-01o2）：安全计数统计 + 固定中文状态提示 + 显式准备按钮。
  //: 状态只来自服务端权威投影（GET 计划 / prepare 响应 / 阻断后只读回读一次）；
  //: 本区块绝不自动 prepare、不自动重试、不承载服务端动态错误正文。
  function paintMediaPrep() {
    const host = $("plan-media-status");
    if (!host) return;
    clearNode(host);
    const media = mediaPrepOf(state.mediaPrep);
    const token = mediaPrepState(media);
    if (!media) {
      host.append(el("p", { class: "state-line muted", text: state.planId ? "暂未取得渠道图片准备状态。" : "草稿尚未保存，渠道图片尚未准备。" }));
    } else {
      const overall = el("p", { class: "media-prep-overall" });
      overall.append(chip(mediaStateZh(token), mediaPrepTone(media)));
      overall.append(el("span", { class: "muted", text: `共 ${media.total} 张渠道图片` }));
      host.append(overall);
      const list = el("ul", { class: "media-prep-counts" });
      let shown = 0;
      const order = [
        ["ready", "ok"], ["missing", "neutral"], ["pending", "neutral"],
        ["failed", "error"], ["unknown", "warn"],
      ];
      for (const [key, tone] of order) {
        const count = media[key] || 0;
        if (count <= 0) continue;
        list.append(el("li", {}, [chip(`${mediaStateZh(key)} ${count}`, tone)]));
        shown += 1;
      }
      if (shown === 0) {
        list.append(el("li", { class: "muted", text: "尚无渠道图片可上传" }));
      }
      host.append(list);
    }
    const hint = $("plan-media-hint");
    if (hint) {
      hint.textContent = state.mediaBusy
        ? "正在上传渠道图片…（显式动作只执行一次，不会自动重复上传）"
        : !state.planId
          ? "点击「准备渠道图片」将先保存草稿，再执行一次上传；也可先保存草稿查看状态。"
          : mediaPrepHintText(media);
      hint.className = "media-prep-hint "
        + (state.mediaBusy ? "media-hint-neutral"
          : token === "ready" ? "media-hint-ok"
            : token === "unknown" ? "media-hint-warn"
              : token === "failed" ? "media-hint-error" : "media-hint-neutral");
    }
    // Editor/Viewer 提示补充：本角色不能触发上传，需发布者/管理员处理。
    const roleNote = $("plan-media-role-note");
    if (roleNote) {
      const missingUploadRole = !caps.canPublish && (!media || !media.overall_ready);
      roleNote.hidden = !missingUploadRole;
      roleNote.textContent = missingUploadRole
        ? "当前角色不能上传渠道图片：需发布者/管理员执行「准备渠道图片」后再确认（后端同样校验）。"
        : "";
    }
    // 准备按钮（S7-01x 返修）：可点击门禁按主导状态——MISSING/无状态才允许点击；
    // PENDING（处理中）禁用；READY（已就绪）隐藏；UNKNOWN/FAILED 禁用并给出“需人工
    // 核对/处理、禁止重试”的明确文案（不产生自动/盲目重试入口）。后端 409 门禁不变。
    const btn = $("plan-media-prepare");
    if (btn) {
      const prepareBusy = !!state.mediaBusy;
      const tokenNow = mediaPrepState(media);
      btn.hidden = !!state.confirmed || !caps.canPublish || tokenNow === "ready";
      btn.disabled = !mediaPrepareEnabled(caps, state.mediaPrep, {
        confirmed: !!state.confirmed, busy: prepareBusy,
      });
      btn.textContent = mediaPrepareLabel(state.mediaPrep, { busy: prepareBusy });
    }
  }

  //: prepare 运行中/结束专用重绘：唯一入口统一重绘按钮/提示/确认联动（按当前权威状态
  //: 派生，杜绝“准备渠道图片”默认文案覆盖 UNKNOWN/FAILED 禁用态）。
  function setPrepareBusyUI(on) {
    state.mediaBusy = !!on;
    paintMediaPrep();
    paintWriteControls();
  }

  //: 第 4 步写控件（保存/确认/准备 + 写入说明）：幂等终态守卫 + 角色门禁 +
  //: 渠道图片就绪联动（media_preparation.overall_ready=true 才可用确认；未就绪时
  //: 保留确认按钮但禁用并给出中文原因，绝不把确认动作兼作上传）。
  function paintWriteControls() {
    const saveBtn = $("plan-save-draft");
    const confirmBtn = $("plan-confirm");
    // 已确认计划是幂等终态：即使向导被重绘也不允许再次露出保存/确认（防二次确认）。
    if (saveBtn) saveBtn.hidden = state.confirmed || !caps.canWrite;
    if (confirmBtn) confirmBtn.hidden = state.confirmed || !caps.canPublish;
    const media = mediaPrepOf(state.mediaPrep);
    const planStatus = state.planView ? state.planView.status : "";
    const canConfirm = mediaConfirmEnabled(caps, planStatus, media, state.confirmed);
    const note = $("plan-write-note");
    if (!caps.canWrite) {
      note.textContent = "当前为只读角色：仅可复查计划内容，不能保存草稿或确认发布。";
      if (saveBtn) saveBtn.disabled = true;
      if (confirmBtn) confirmBtn.disabled = true;
    } else if (!caps.canPublish) {
      note.textContent = "当前为编辑者：可保存草稿，但确认发布/重提需要发布者或管理员权限（后端同样校验）。";
      if (confirmBtn) confirmBtn.disabled = true;
    } else if (state.mediaBusy) {
      note.textContent = "正在上传渠道图片：完成后才可确认发布。";
      if (confirmBtn) confirmBtn.disabled = true;
    } else if (!canConfirm) {
      // 未就绪（或尚无可用状态）：保留确认按钮但禁用并说明中文原因；前端不自动准备。
      if (confirmBtn) confirmBtn.disabled = true;
      note.textContent = planStatus !== "draft" && media && media.overall_ready
        ? "渠道图片已全部就绪，但当前计划不是可确认草稿，请刷新查看。"
        : `确认发布前需渠道图片全部就绪（READY）：${mediaPrepHintText(state.mediaPrep)}`;
    } else if (recoveryPreview.status === "loading" || recoveryPreview.status === "error"
        || (state.planView?.channel === "paris" && planStatus === "draft"
          && !["ready", "ordinary"].includes(recoveryPreview.status))) {
      if (confirmBtn) confirmBtn.disabled = true;
      note.textContent = recoveryPreview.status === "loading"
        ? "正在读取恢复来源与差异，读取完成后才能确认。"
        : recoveryPreview.status === "error"
          ? "恢复来源与差异暂不可用；请先重新读取，避免跳过恢复确认。"
          : "正在检查此草稿是否关联恢复来源；读取完成后才能确认。";
    } else if (recoveryPreview.status === "ready" && !recoveryConfirmationBody()) {
      if (confirmBtn) confirmBtn.disabled = true;
      note.textContent = recoveryPreview.data?.attestation_required === true
        ? caps.isAdmin
          ? "请填写恢复理由，并确认已在渠道后台核对无商品且接受重复创建风险。"
          : "结果未知的恢复计划需管理员完成后台核对并确认重复创建风险。"
        : "请填写本次恢复与核对理由后再确认。";
    } else {
      note.textContent = "";
      if (confirmBtn) confirmBtn.disabled = false;
    }
  }

  function paintChecks() {
    const host = $("plan-checks");
    clearNode(host);
    const title = el("h3", { class: "block-title", text: "校验结果" });
    host.append(title);
    const list = el("ul", { class: "check-list" });
    for (const row of planCheckRows(state.planView ? state.planView.validation : null)) {
      list.append(el("li", { class: "check-item" }, [
        chip(row.pending ? "待校验" : row.ok ? "通过" : "未通过", row.pending ? "neutral" : row.ok ? "ok" : "error"),
        el("span", { text: row.text }),
        row.time ? el("span", { class: "muted", text: row.time }) : null,
      ]));
    }
    host.append(list);
  }

  //: 保存/确认的统一写路径：collectDraftInput 只做 DOM 收集（数值字段仍为表单字符串），
  //: 唯一归一化由 planDraftBody 负责——把 price_clp / publish_quantity / units_per_sale
  //: 解析为 JSON number 并在发送前做完整校验（后端严格整数合同不放宽），非法输入在此
  //: 一并前端阻断并给出中文错误。新建与恢复草稿都走这里（POST/PATCH）。
  async function ensureDraft() {
    if (!state.planId && (!state.accountCheckReady || !state.productLoaded || !state.publishContextReady)) {
      throw new Error(currentStepIssue() || "账号和商品资料尚未载入完成，请稍候。");
    }
    refreshPackagingTextPreview();
    if (state.packagingCopyIssues.length) {
      throw new Error(state.packagingCopyIssues.join("；"));
    }
    if (isParisTarget()) {
      const eligibilityIssue = parisPricingEligibilityIssue();
      if (eligibilityIssue) throw new Error(eligibilityIssue);
    }
    const raw = collectDraftInput();
    const body = planDraftBody(raw);
    let plan;
    if (state.planId && isOpaqueToken(state.planId)) {
      if (state.workDraftId) {
        if (workDraftTimer) { clearTimeout(workDraftTimer); workDraftTimer = null; }
        workDraftPendingSnapshot = recoverySnapshot();
        await flushWorkDraft();
      }
      const payload = await apiFetch(CHANNEL_API.plan(state.planId), { method: "PATCH", body });
      const data = requireObject(payload, "计划保存");
      state.planView = data.plan || null;
      plan = data.plan;
    } else {
      if (workDraftTimer) { clearTimeout(workDraftTimer); workDraftTimer = null; }
      workDraftPendingSnapshot = recoverySnapshot();
      await flushWorkDraft();
      const serializedBody = JSON.stringify(body);
      if (state.sizeGuidanceCreateKey && state.sizeGuidancePendingBody && serializedBody !== state.sizeGuidancePendingBody) {
        throw new Error("新草稿创建结果尚待核对；请先用完全相同的内容恢复请求，确认草稿后再编辑。");
      }
      const payload = await apiFetch(CHANNEL_API.plans(), { method: "POST", body,
        idempotency: state.workDraftId
          ? `draft-plan-${state.workDraftId}`
          : (serializedBody === state.sizeGuidancePendingBody ? state.sizeGuidanceCreateKey : undefined) });
      const data = requireObject(payload, "计划创建");
      state.planView = data.plan || null;
      if (state.planView && isOpaqueToken(state.planView.plan_id)) {
        state.planId = state.planView.plan_id;
      }
      plan = state.planView;
      clearSizeGuidanceRecovery(body);
    }
    if (plan && plan.plan_id && state.workDraftId && Number.isInteger(state.workDraftVersion)) {
      if (!state.workDraftLinked) {
        const linked = requireObject(await apiFetch(CHANNEL_API.planDraftLink(state.workDraftId), {
          method: "POST", body: { expected_version: state.workDraftVersion, plan_id: plan.plan_id },
          idempotency: `draft-link-${state.workDraftId}`,
        }), "服务端填写草稿关联").draft;
        if (!linked || linked.status !== "linked" || linked.plan_id !== plan.plan_id) {
          throw new Error("正式发布计划已创建，但填写草稿关联尚未确认；请重试保存以恢复同一计划。");
        }
        state.workDraftVersion = linked.version;
        state.workDraftSnapshot = linked.snapshot;
        state.workDraftLinked = true;
      }
      history.replaceState(null, "", `/channel/plans/${encodeURIComponent(plan.plan_id)}?draft_id=${encodeURIComponent(state.workDraftId)}`);
    }
    // The application persists canonical packaging labels in plan.content. Reflect
    // that exact returned text in the editor and review before the user confirms;
    // the browser must not maintain a second implementation of the label rules.
    applySavedPlanContent(plan);
    // 保存成功即成为既有草稿：组合方式锁定（服务端 PATCH 亦校验，防误改后清空变体值）。
    if (plan && plan.plan_id) {
      try { sessionStorage.removeItem(sizeSelectionKey()); } catch { /* 草稿已由服务端保存。 */ }
      state.modeValue = plan.listing_mode;
      $("plan-mode-variations").checked = state.modeValue === "one_listing_with_variations";
      $("plan-mode-per-sku").checked = state.modeValue === "one_listing_per_sku";
      updateModeLockUI();
    }
    clearPublishRecovery(false);
    // 新建 Paris 计划不会经过 initResume；此处读取恢复状态。失败保留可重试错误态，不能降级为普通计划。
    if (plan && parisRecoveryPreviewNeeded({ channel: plan.channel, planStatus: plan.status,
      previewStatus: recoveryPreview.status })) {
      await loadRecoveryPreview({ captureContent: true });
    }
    return plan;
  }

  function applySavedPlanContent(plan) {
    const content = plan && plan.content && typeof plan.content === "object" ? plan.content : null;
    if (!content) return;
    if (typeof content.title === "string") $("plan-title-input").value = content.title;
    if (typeof content.description === "string") $("plan-description-input").value = content.description;
    if (state.step === 4) paintStep4();
  }

  //: 确认/重提后追踪任务：以本地计划快照低频刷新；不逐 Job 并发轮询。
  const jobTracker = { jobId: "", submissionId: "", timer: null, autoAttempts: 0, rows: [], filter: "all", lastUpdated: "", refreshPromise: null, detailsOpen: new Set() };
  const recoveryState = { planId: "", status: "idle", data: null, error: "", busy: false,
    selectedIds: new Set(), selectionInitialized: false, issueDetailsOpen: new Set(), busySubmissionIds: new Set() };
  const recoveryPreview = { status: "idle", data: null, error: "", reviewedContentKey: "", savedReviewKey: "", loading: false, sourceChanged: false };

  function stopJobPolling() {
    if (jobTracker.timer) {
      clearTimeout(jobTracker.timer);
      jobTracker.timer = null;
    }
  }

  function safeAttemptToken(value) {
    return typeof value === "string" && /^[A-Za-z][A-Za-z0-9_.-]{0,159}$/.test(value);
  }

  function showJobPanel(job, submission, { focus = false } = {}) {
    $("plan-job").hidden = false;
    const line = job ? jobStatusLine(job, submission) : { tone: "neutral", text: "发布结果", help: "状态按销售项显示。" };
    const statusNode = $("plan-job-status");
    statusNode.textContent = line.text;
    statusNode.className = line.tone === "running"
      ? "job-running" : line.tone === "ok" ? "job-ok"
        : line.tone === "error" ? "job-failed" : "";
    fillText("plan-job-updated", formatDateTime((job && job.updated_at) || jobTracker.lastUpdated || null));
    fillText("plan-job-help", line.help);
    const accountLink = $("plan-job-account-link");
    accountLink.href = `/channel/accounts/${encodeURIComponent((submission && submission.channel_account_key) || (state.planView && state.planView.channel_account_key) || "")}`;
    if (focus) statusNode.focus({ preventScroll: false });
  }

  async function loadSourceRecovery({ retry = false } = {}) {
    const planIdNow = state.planId;
    if (!planIdNow || !isOpaqueToken(planIdNow)) return;
    if (state.planView?.channel !== "paris") {
      recoveryState.planId = planIdNow;
      recoveryState.status = "ordinary";
      return;
    }
    if (!retry && recoveryState.planId === planIdNow && recoveryState.status !== "idle") return;
    if (recoveryState.planId !== planIdNow) {
      recoveryState.selectedIds = new Set();
      recoveryState.selectionInitialized = false;
      recoveryState.issueDetailsOpen = new Set();
    }
    recoveryState.planId = planIdNow;
    recoveryState.status = "loading";
    recoveryState.error = "";
    renderTrackedJobs();
    try {
      const payload = await apiFetch(CHANNEL_API.planRecovery(planIdNow));
      const data = requireObject(payload, "恢复资格");
      if (state.planId !== planIdNow) return;
      recoveryState.data = data;
      recoveryState.status = "ready";
      if (!recoveryState.selectionInitialized) {
        recoveryState.selectedIds = new Set((Array.isArray(data.units) ? data.units : [])
          .filter((unit) => unit?.eligible === true && unit?.status !== "succeeded"
            && !unit?.associated_recovery_plan_id)
          .map((unit) => unit.source_submission_id).filter(isOpaqueToken));
        recoveryState.selectionInitialized = true;
      }
    } catch (err) {
      if (state.planId !== planIdNow) return;
      recoveryState.status = "error";
      recoveryState.error = recoveryErrorText(err);
    }
    renderTrackedJobs();
  }

  async function createCategoryRecovery(submissionIds, trigger) {
    const ids = [...new Set((Array.isArray(submissionIds) ? submissionIds : []).filter(isOpaqueToken))];
    if (!caps.canPublish || ids.length === 0 || recoveryState.busy) return;
    recoveryState.busy = true;
    trigger.disabled = true;
    trigger.textContent = "正在准备恢复计划…";
    const error = $("plan-job-error");
    if (error) { error.hidden = true; error.textContent = ""; }
    try {
      const payload = await enqueueWrite("创建类目恢复计划", () => apiFetch(CHANNEL_API.planRecovery(state.planId), {
        method: "POST", body: { submission_ids: ids },
      }));
      const data = requireObject(payload, "恢复计划");
      const planId = data.plan?.plan_id;
      if (!isOpaqueToken(planId)) throw new Error("服务端未返回有效恢复计划，原计划仍保留。");
      window.location.assign(`/channel/plans/${encodeURIComponent(planId)}`);
    } catch (err) {
      recoveryState.busy = false;
      if (error) {
        error.hidden = false;
        error.textContent = recoveryErrorText(err);
      }
      renderTrackedJobs();
    }
  }

  async function runProgressAction(row, action, trigger) {
    const sub = row?.submission;
    if (!sub?.submission_id || trigger.disabled || recoveryState.busySubmissionIds.has(sub.submission_id)) return;
    recoveryState.busySubmissionIds.add(sub.submission_id);
    trigger.disabled = true;
    trigger.textContent = action.action === "reconcile" ? "正在核对…" : "正在提交…";
    renderTrackedJobs();
    const error = $("plan-job-error");
    if (error) { error.hidden = true; error.textContent = ""; }
    try {
      await enqueueWrite(action.action, () => apiFetch(CHANNEL_API.submissionAction(sub.submission_id), {
        method: "POST", body: { action: action.action },
      }));
      await refreshPlanProgress({ manual: true, focus: false });
    } catch (err) {
      if (error) {
        error.hidden = false;
        error.textContent = recoveryErrorText(err);
      }
    } finally {
      recoveryState.busySubmissionIds.delete(sub.submission_id);
      renderTrackedJobs();
    }
  }

  function renderRecoveryIssues(items, stateOf) {
    const host = $("plan-recovery-issues");
    if (!host) return;
    recoveryState.issueDetailsOpen = new Set([...host.querySelectorAll("details.progress-issue-items[open]")]
      .map((node) => node.dataset.issueKey).filter(Boolean));
    const rangeOpen = host.querySelector("details[data-recovery-range]")?.open === true;
    host.replaceChildren();
    const issues = groupedPublicationIssues(items, stateOf);
    const paris = state.planView?.channel === "paris";
    if (paris && recoveryState.status === "loading") {
      host.hidden = false;
      host.append(el("p", { class: "hint muted", text: "正在读取服务端恢复资格…" }));
    } else if (paris && recoveryState.status === "error") {
      host.hidden = false;
      host.append(el("p", { class: "progress-error", role: "alert", text: recoveryState.error }),
        button("重试读取恢复资格", "button button-ghost", () => { void loadSourceRecovery({ retry: true }); }));
    }
    const units = paris && recoveryState.status === "ready" && Array.isArray(recoveryState.data?.units)
      ? recoveryState.data.units : [];
    if (!issues.length && !units.length) {
      if (recoveryState.status !== "loading" && recoveryState.status !== "error") host.hidden = true;
      return;
    }
    host.hidden = false;
    if (issues.length) host.append(el("h3", { text: "需要处理的问题" }));
    const names = new Map(items.flatMap((item) => [item.publish, item.description]
      .filter(Boolean).map((row) => [row.submission?.submission_id, row.saleItem || row.submission?.sale_item || "销售项"])));
    const selectableUnits = units.filter((unit) => unit?.eligible === true && !unit?.associated_recovery_plan_id);
    for (const id of [...recoveryState.selectedIds]) {
      if (!selectableUnits.some((unit) => unit.source_submission_id === id)) recoveryState.selectedIds.delete(id);
    }
    if (selectableUnits.length) {
      const selectedCount = selectableUnits.filter((unit) => recoveryState.selectedIds.has(unit.source_submission_id)).length;
      const selector = el("details", { class: "progress-diagnostics" }, [
        el("summary", { text: `选择类目恢复范围（已选 ${selectedCount}/${selectableUnits.length}）` }),
      ]);
      selector.dataset.recoveryRange = "1";
      selector.open = rangeOpen;
      for (const unit of selectableUnits) {
        const submissionId = unit.source_submission_id;
        const checked = recoveryState.selectedIds.has(submissionId);
        const checkbox = el("input", { type: "checkbox", checked, disabled: recoveryState.busy,
          "aria-label": `选择${names.get(submissionId) || unit.listing_key || submissionId}` });
        checkbox.addEventListener("change", () => {
          if (checkbox.checked) recoveryState.selectedIds.add(submissionId);
          else recoveryState.selectedIds.delete(submissionId);
          renderTrackedJobs();
        });
        const status = unit.status === "unknown" ? "结果待核对"
          : unit.status === "queued" || unit.status === "confirmed" ? "尚未发送"
            : unit.status === "succeeded" ? "已成功" : unit.status === "failed" ? "明确失败" : String(unit.status || "状态待核对");
        const row = el("div", {}, [el("label", {}, [checkbox,
          document.createTextNode(` ${names.get(submissionId) || unit.listing_key || submissionId} · ${status}`)])]);
        if (Array.isArray(unit.internal_skus) && unit.internal_skus.length) {
          row.append(el("p", { class: "hint muted", text: `${unit.internal_skus.length} 个 SKU：${unit.internal_skus.join("、")}` }));
        }
        if (unit.reason) row.append(el("p", { class: "hint muted", text: unit.reason }));
        if (unit.unknown === true) row.append(el("p", { class: "hint muted", text: "原未知库存占用保留，新尝试需额外预留；继续前必须管理员核对后台并确认重复创建风险。" }));
        selector.append(row);
      }
      host.append(selector);
      if (selectedCount && caps.canPublish && !recoveryState.busy) {
        const create = button(`修改类目并恢复（${selectedCount} 项）`, "button button-primary", null);
        create.addEventListener("click", () => createCategoryRecovery(
          selectableUnits.filter((unit) => recoveryState.selectedIds.has(unit.source_submission_id)
            && unit.eligible === true).map((unit) => unit.source_submission_id), create));
        host.append(create);
      } else if (!caps.canPublish) {
        host.append(el("p", { class: "hint muted", text: "当前角色可查看恢复资格；创建恢复计划需发布者或管理员。" }));
      }
    }
    for (const issue of issues) {
      const submissions = new Set(issue.rows.map((row) => row.submission?.submission_id).filter(Boolean));
      const issueUnits = units.filter((unit) => submissions.has(unit.source_submission_id));
      const causeLabels = { category_invalid: "类目校验失败", category_not_found: "类目不存在",
        official_validation_failed: "官方校验未通过", seller_error: "渠道明确拒绝", http_400: "渠道返回 HTTP 400" };
      const reasonText = causeLabels[issue.reason] || (issue.reason.startsWith("HTTP ")
        ? `渠道返回 ${issue.reason}` : "相同诊断码的失败项");
      const card = el("article", { class: "submission-card" }, [
        el("strong", { text: `${reasonText} · ${issue.rows.length} 个销售项` }),
        el("span", { class: "progress-result", text: issue.status === "unknown" ? "结果待核对" : "明确失败" }),
      ]);
      card.append(el("p", { class: "hint muted", text: issue.detailHint || (issue.groupedByStableCause
        ? `按相同诊断码归组（${issue.reason}）；具体原因仍需逐项核对。`
        : "诊断缺少可安全归组的原因码，单独列出。") }));
      const affected = el("details", { class: "progress-diagnostics progress-issue-items" }, [
        el("summary", { text: `展开受影响销售项（${issue.rows.length}）` }),
      ]);
      affected.dataset.issueKey = issue.key;
      affected.open = recoveryState.issueDetailsOpen.has(issue.key);
      for (const row of issue.rows) {
        const sub = row.submission || {};
        const role = row.role === "description" ? "描述补写" : "发布";
        const statusText = issue.status === "unknown" ? "结果待核对" : "明确失败";
        const entry = el("div", {}, [
          el("strong", { text: `${row.saleItem || sub.sale_item || "销售项"} · ${role} · ${statusText}` }),
        ]);
        if (sub.listing_key) entry.append(el("a", {
          href: `/channel/listings/${encodeURIComponent(sub.channel_account_key || "")}/${encodeURIComponent(sub.listing_key)}`,
          text: "查看来源 Listing",
        }));
        const attempt = sub.latest_send_attempt || sub.latest_attempt || {};
        for (const detail of attemptValidationDetails(attempt)) entry.append(el("p", { class: "hint muted", text: detail }));
        for (const [label, value] of [["错误代码", attempt.error_code], ["原因代码", Array.isArray(attempt.cause_codes) ? attempt.cause_codes.join("、") : ""]]) {
          if (value) entry.append(el("p", { class: "mono hint muted", text: `${label}：${value}` }));
        }
        const actions = submissionActionsFor(sub.status, caps, sub);
        for (const action of actions) {
          const actionButton = button(action.label, "button button-ghost", null);
          const actionBusy = recoveryState.busySubmissionIds.has(sub.submission_id);
          actionButton.disabled = actionBusy;
          if (actionBusy) actionButton.textContent = action.action === "reconcile" ? "正在核对…" : "正在提交…";
          actionButton.addEventListener("click", () => { void runProgressAction(row, action, actionButton); });
          entry.append(actionButton);
        }
        const unit = issueUnits.find((candidate) => candidate.source_submission_id === sub.submission_id);
        if (unit?.reason) entry.append(el("p", { class: "hint muted", text: `恢复资格：${unit.reason}` }));
        if (unit?.associated_recovery_plan_id) entry.append(button("继续恢复计划", "button button-ghost", () => {
          window.location.assign(`/channel/plans/${encodeURIComponent(unit.associated_recovery_plan_id)}`);
        }));
        if (unit?.unknown === true) entry.append(el("p", { class: "hint muted", text: "该提交结果未知；必须先核对后台状态，原未知占用将保留，新尝试需额外预留库存。" }));
        affected.append(entry);
      }
      card.append(affected);
      host.append(card);
    }
  }

  function renderTrackedJobs() {
    const host = $("plan-job-list");
    if (!host) return;
    jobTracker.detailsOpen = new Set([...host.querySelectorAll("details.progress-diagnostics[open]")]
      .map((details) => details.dataset.progressKey).filter(Boolean));
    host.replaceChildren();
    const items = latestPublicationRows(jobTracker.rows);
    const publishState = trackedJobProgressState;
    const countBy = { pending: 0, succeeded: 0, failed: 0, unknown: 0 };
    const descriptionCounts = { pending: 0, succeeded: 0, failed: 0, unknown: 0 };
    for (const item of items) countBy[publishState(item.publish)] += 1;
    for (const item of items) {
      if (item.description) descriptionCounts[publishState(item.description)] += 1;
    }
    for (const key of Object.keys(countBy)) {
      const node = document.querySelector(`[data-progress-count="${key}"]`);
      if (node) node.textContent = String(countBy[key]);
    }
    renderRecoveryIssues(items, publishState);
    const filtered = jobTracker.filter === "pending"
      ? items.filter((item) => publishState(item.publish) !== "succeeded"
        || (item.description && publishState(item.description) !== "succeeded"))
      : items;
    const empty = $("plan-job-empty");
    if (empty) empty.hidden = filtered.length > 0;
    for (const item of filtered) {
      const rows = [item.publish, item.description].filter(Boolean);
      const card = el("article", { class: "submission-card" }, [
        el("strong", { text: item.name || "销售项" }),
      ]);
      const diagnostics = el("details", { class: "progress-diagnostics" }, [
        el("summary", { text: "诊断详情" }),
      ]);
      diagnostics.dataset.progressKey = item.key;
      diagnostics.open = jobTracker.detailsOpen.has(item.key);
      let diagnosticCount = 0;
      for (const row of rows) {
        const sub = row.submission || {};
        const role = row.role || trackedJobRole(sub);
        const line = row.job ? trackedJobStatusLine(row.job, sub) : {
          tone: "neutral", text: submissionStatusZh(sub.status || "unknown"), help: "暂未发现任务记录，请刷新核对。",
        };
        const title = role === "description" ? "描述补写" : "发布";
        const toneClass = line.tone === "error" ? "job-failed"
          : line.tone === "ok" ? "job-ok" : line.tone === "running" ? "job-running" : "";
        card.append(el("span", { class: `progress-result ${toneClass}`, text: `${title}：${line.text}${row.error ? ` · ${row.error}` : ""}` }));
        if (sub.scheduler_reason) card.append(el("p", { class: "hint muted", text: sub.scheduler_reason }));
        for (const [label, value] of [["提交 ID", sub.submission_id], ["任务 ID", row.job?.job_id]]) {
          if (!value) continue;
          diagnosticCount += 1;
          const copyStatus = el("span", { class: "hint muted", "aria-live": "polite" });
          const copy = button(`复制${label}`, "button button-ghost", async () => {
            try {
              if (!navigator.clipboard?.writeText) throw new Error("clipboard unavailable");
              await navigator.clipboard.writeText(value);
              copyStatus.textContent = `${label}已复制`;
            } catch { copyStatus.textContent = `复制失败，可手动选择 ${value}`; }
          });
          diagnostics.append(el("p", { class: "mono", text: `${label}：${value}` }), copy, copyStatus);
        }
        const attempt = sub.latest_attempt;
        if (attempt && typeof attempt === "object" && !Array.isArray(attempt)) {
          const kindLabels = { send: "发布请求", reconcile: "只读渠道核对" };
          const outcomeLabels = { succeeded: "成功", failed: "失败", unknown: "结果未知" };
          if (kindLabels[attempt.kind]) diagnostics.append(el("p", {
            class: "hint muted", text: `最近执行：${kindLabels[attempt.kind]}`,
          }));
          if (outcomeLabels[attempt.outcome]) diagnostics.append(el("p", {
            class: "hint muted", text: `执行结果：${outcomeLabels[attempt.outcome]}`,
          }));
          for (const [label, value] of [["开始时间", attempt.started_at], ["结束时间", attempt.finished_at]]) {
            if (typeof value === "string" && Number.isFinite(Date.parse(value))) {
              diagnostics.append(el("p", { class: "hint muted", text: `${label}：${formatDateTime(value)}` }));
            }
          }
          if (Number.isInteger(attempt.http_status) && attempt.http_status >= 100 && attempt.http_status <= 599) {
            diagnostics.append(el("p", { class: "hint muted", text: `HTTP 状态：${attempt.http_status}` }));
          }
          if (typeof attempt.no_remote_side_effect === "boolean") {
            diagnostics.append(el("p", { class: "hint muted", text: attempt.no_remote_side_effect
              ? "已确认未产生远端副作用" : "未确认远端无副作用" }));
          }
          if (safeAttemptToken(attempt.error_code)) {
            diagnostics.append(el("p", { class: "mono", text: `错误代码：${attempt.error_code}` }));
          }
          if (Array.isArray(attempt.cause_codes)) {
            const causes = attempt.cause_codes.filter(safeAttemptToken).slice(0, 8);
            if (causes.length) diagnostics.append(el("p", {
              class: "mono", text: `原因代码：${causes.join("、")}`,
            }));
          }
          for (const detail of attemptValidationDetails(attempt)) {
            diagnostics.append(el("p", { class: "hint muted", text: detail }));
          }
        }
        const latestSendAttempt = sub.latest_send_attempt;
        if (latestSendAttempt && (!attempt || attempt.kind !== "send")) {
          diagnostics.append(el("p", { class: "hint muted", text: "最近 SEND" }));
          for (const [label, value] of [["开始时间", latestSendAttempt.started_at], ["结束时间", latestSendAttempt.finished_at]]) {
            if (typeof value === "string" && Number.isFinite(Date.parse(value))) {
              diagnostics.append(el("p", { class: "hint muted", text: `${label}：${formatDateTime(value)}` }));
            }
          }
          if (Number.isInteger(latestSendAttempt.http_status)
              && latestSendAttempt.http_status >= 100 && latestSendAttempt.http_status <= 599) {
            diagnostics.append(el("p", { class: "hint muted", text: `HTTP 状态：${latestSendAttempt.http_status}` }));
          }
          if (safeAttemptToken(latestSendAttempt.error_code)) {
            diagnostics.append(el("p", { class: "mono", text: `错误代码：${latestSendAttempt.error_code}` }));
          }
          if (Array.isArray(latestSendAttempt.cause_codes)) {
            const causes = latestSendAttempt.cause_codes.filter(safeAttemptToken).slice(0, 8);
            if (causes.length) diagnostics.append(el("p", {
              class: "mono", text: `原因代码：${causes.join("、")}`,
            }));
          }
          for (const detail of attemptValidationDetails(latestSendAttempt)) {
            diagnostics.append(el("p", { class: "hint muted", text: detail }));
          }
        }
        if (line.help) diagnostics.append(el("p", { class: "hint muted", text: line.help }));
      }
      if (diagnosticCount) card.append(diagnostics);
      const detailRow = [item.publish, item.description]
        .find((row) => row && publishState(row) !== "succeeded") || item.publish || item.description;
      const sub = detailRow?.submission || {};
      const accountKey = sub.channel_account_key || state.targetAccountKey;
      if (sub.listing_key) {
        const action = trackedJobDetailAction(detailRow?.job, sub);
        const anchor = action.anchor ? `#${action.anchor}` : "";
        card.append(el("a", {
          href: `/channel/listings/${encodeURIComponent(accountKey)}/${encodeURIComponent(sub.listing_key)}${anchor}`,
          text: action.label,
        }));
      }
      host.append(card);
    }
    fillText("plan-job-status", items.length
      ? `${countBy.succeeded} 项商品创建成功 · ${countBy.pending} 项待处理 · ${countBy.failed} 项失败或阻断 · ${countBy.unknown} 项结果待核对`
      : "尚无该计划的提交记录");
    const descriptionTotal = Object.values(descriptionCounts).reduce((sum, count) => sum + count, 0);
    fillText("plan-job-description-summary", descriptionTotal
      ? `描述补写（${descriptionTotal} 项）：${descriptionCounts.succeeded} 项完成 · ${descriptionCounts.pending} 项待处理 · ${descriptionCounts.failed} 项失败 · ${descriptionCounts.unknown} 项结果待核对`
      : "描述补写：暂无独立补写任务");
    fillText("plan-job-help", "商品创建与描述补写分别计数；商品创建成功不代表描述补写也已完成。结果未知时请先核对渠道状态；系统不会自动重发。");
    fillText("plan-job-updated", formatDateTime(jobTracker.lastUpdated || null));
  }

  function latestProgressJob(jobs) {
    return (Array.isArray(jobs) ? jobs : []).filter((job) => job && isOpaqueToken(job.job_id))
      .reduce((latest, candidate) => {
        if (!latest) return candidate;
        const left = String(candidate.created_at || "");
        const right = String(latest.created_at || "");
        return left > right || (left === right && String(candidate.job_id) > String(latest.job_id))
          ? candidate : latest;
      }, null);
  }

  function restorePlanProgress(progress, { focus = false, resetAttempts = false } = {}) {
    const groups = Array.isArray(progress?.submissions) ? progress.submissions : [];
    const rows = [];
    for (const group of groups) {
      const sub = group?.submission;
      if (!sub || !isOpaqueToken(sub.submission_id)) continue;
      const jobs = Array.isArray(group.jobs) ? group.jobs : [];
      const role = trackedJobRole(sub);
      rows.push({ job: latestProgressJob(jobs), submission: sub, error: "", role, saleItem: sub.sale_item || "销售项" });
    }
    jobTracker.rows = rows;
    jobTracker.jobId = rows.find((row) => row.role === "publish" && row.job)?.job?.job_id
      || rows.find((row) => row.job)?.job?.job_id || "";
    jobTracker.submissionId = rows.find((row) => row.role === "publish")?.submission?.submission_id || "";
    const timestamps = rows.map((row) => row.job?.updated_at || row.submission?.updated_at || row.submission?.created_at)
      .filter((value) => typeof value === "string");
    jobTracker.lastUpdated = timestamps.sort().at(-1) || "";
    if (resetAttempts) jobTracker.autoAttempts = 40;
    stopJobPolling();
    showJobPanel(rows.find((row) => row.role === "publish" && row.job)?.job || null,
      rows.find((row) => row.role === "publish")?.submission || null, { focus });
    renderTrackedJobs();
    const pending = rows.some((row) => !row.job || !jobIsTerminal(row.job));
    if (pending && jobTracker.autoAttempts > 0) refreshJobOnce({ delay: 4000 });
    else if (pending) $("plan-job-refresh").hidden = false;
  }

  async function refreshPlanProgress({ manual = true, focus = manual } = {}) {
    if (jobTracker.refreshPromise) return jobTracker.refreshPromise;
    const refresh = $("plan-job-refresh");
    const error = $("plan-job-error");
    if (refresh) refresh.disabled = true;
    if (error) { error.hidden = true; error.textContent = ""; }
    const request = (async () => {
      try {
        const payload = await apiFetch(CHANNEL_API.plan(state.planId));
        const data = requireObject(payload, "计划进度");
        if (!data.plan || data.plan.plan_id !== state.planId || data.plan.status === "draft") {
          throw new Error("计划进度尚未确认");
        }
        if (manual) jobTracker.autoAttempts = 40;
        restorePlanProgress(data.progress, { focus, resetAttempts: manual });
        if (manual) void loadSourceRecovery({ retry: true });
        return true;
      } catch {
        if (error) {
          error.hidden = false;
          error.textContent = "刷新失败；页面仍保留上次读取的发布结果，请稍后再试。";
        }
        return false;
      }
    })();
    jobTracker.refreshPromise = request;
    try {
      return await request;
    } finally {
      if (jobTracker.refreshPromise === request) jobTracker.refreshPromise = null;
      if (refresh) refresh.disabled = false;
    }
  }

  function jobIsTerminal(job) {
    return !!job && ["succeeded", "failed", "unknown", "canceled"].includes(job.status);
  }

  function refreshJobOnce({ delay = 1200 } = {}) {
    if (!jobTracker.rows.length) return;
    stopJobPolling();
    const tick = async () => {
      if (jobTracker.autoAttempts <= 0) {
        $("plan-job-refresh").hidden = false;
        return;
      }
      jobTracker.autoAttempts -= 1;
      const ok = await refreshPlanProgress({ manual: false, focus: false });
      const pending = jobTracker.rows.some((row) => !row.job || !jobIsTerminal(row.job));
      if (!ok && pending && jobTracker.autoAttempts > 0) refreshJobOnce({ delay: 4000 });
      else if (!pending || jobTracker.autoAttempts <= 0) $("plan-job-refresh").hidden = false;
    };
    jobTracker.timer = setTimeout(tick, delay);
  }

  function trackJob(job, submission, jobs = [], submissions = []) {
    const list = jobs.length ? jobs : (job ? [job] : []);
    jobTracker.rows = list.filter((item) => item && isOpaqueToken(item.job_id)).map((item) => ({
      job: item,
      submission: submissions.find((sub) => sub.submission_id === item.submission_id) || submission || {},
      error: "",
      saleItem: (submissions.find((sub) => sub.submission_id === item.submission_id) || submission || {}).internal_sku || "销售项",
      role: trackedJobRole(submissions.find((sub) => sub.submission_id === item.submission_id) || submission || {}),
    }));
    jobTracker.submissionId = (submission && submission.submission_id) || "";
    jobTracker.jobId = (job && job.job_id) || (list[0] && list[0].job_id) || "";
    jobTracker.autoAttempts = 40;
    stopJobPolling();
    renderTrackedJobs();
    if (isOpaqueToken(jobTracker.jobId)) refreshJobOnce();
  }

  //: 只读 GET 当前计划一次并写回权威状态（plan + media_preparation）。用于确认被
  //: 阻断（media_not_ready）与 prepare 失败后的状态校准：恰一次、无轮询、不构成
  //: 自动重试循环；计划 id 不可用时直接返回 null。
  async function fetchPlanViewOnce() {
    if (!state.planId || !isOpaqueToken(state.planId)) return null;
    const payload = await apiFetch(CHANNEL_API.plan(state.planId));
    const view = requireObject(payload, "计划状态");
    if (view.plan) state.planView = view.plan;
    state.mediaPrep = mediaPrepOf(view.media_preparation);
    return view;
  }

  async function runConfirm() {
    if (state.inFlight) return;
    if (!parisMeasurementsReady()) {
      setNotice("Paris 尺码测量尚未成功读取或 Revision 不匹配；请刷新商品资料后再确认。", "editor");
      return;
    }
    state.inFlight = true;
    setControlsBusy(true);
    setNotice("");
    clearAlert(alertNode);
    try {
      liveStatus(live, "正在保存并确认发布…");
      const plan = await ensureDraft();
      if (!plan || plan.status !== "draft") {
        setNotice("计划已不是草稿状态（可能已被确认或取消），请刷新查看。", "editor");
        return;
      }
      if (state.planView?.channel === "paris" && recoveryPreview.status === "idle") {
        await loadRecoveryPreview({ retry: true });
        if (recoveryPreview.status === "ready") {
          recoveryPreview.savedReviewKey = recoveryContentKey();
          setNotice("已保存草稿并读取恢复差异。请先复核来源关联与字段变化，再次确认。", "editor");
          return;
        }
        if (recoveryPreview.status !== "ordinary") {
          setNotice(recoveryPreview.error || "无法确认此计划的恢复来源状态，请刷新后重试。", "editor");
          return;
        }
      }
      if (plan.channel === "paris" && !["ready", "ordinary"].includes(recoveryPreview.status)) {
        setNotice(recoveryPreview.error || "无法确认此计划的恢复来源状态，请先重新读取。", "editor");
        return;
      }
      let recoveryConfirmation = null;
      if (recoveryPreview.status === "ready") {
        const currentKey = recoveryContentKey();
        if (currentKey !== recoveryPreview.reviewedContentKey || currentKey !== recoveryPreview.savedReviewKey) {
          await loadRecoveryPreview({ retry: true });
          if (recoveryPreview.status !== "ready") {
            setNotice(recoveryPreview.error || "无法重新读取恢复差异；请刷新来源恢复资格后再确认。", "editor");
            return;
          }
          recoveryPreview.savedReviewKey = recoveryContentKey();
          setNotice("恢复计划已保存，来源关联与字段差异已更新。请复核差异和保留内容后，再次确认。", "editor");
          return;
        }
        recoveryConfirmation = recoveryConfirmationBody();
        if (!recoveryConfirmation) {
          paintRecoveryPreview();
          paintWriteControls();
          setNotice("请完成恢复理由及所需的管理员后台核对确认，再提交。", "editor");
          return;
        }
      }
      const confirmBody = { action: "confirm" };
      if (recoveryConfirmation) confirmBody.recovery_confirmation = recoveryConfirmation;
      let payload;
      try {
        payload = await apiFetch(CHANNEL_API.planAction(plan.plan_id), { method: "POST", body: confirmBody });
      } catch (err) {
        if (err?.reason === "source_changed_since_draft" || err?.code === "source_changed_since_draft") {
          recoveryPreview.sourceChanged = true;
          recoveryPreview.data ||= { source_plan_id: state.planView?.recovery?.source_plan_id };
          recoveryPreview.status = "error";
          recoveryPreview.error = "来源提交状态已变化，确认已阻止。请返回来源计划刷新恢复资格，再重新载入差异。";
          recoveryPreview.savedReviewKey = "";
          paintRecoveryPreview();
          paintWriteControls();
          setNotice(recoveryPreview.error, "editor");
          return;
        }
        throw err;
      }
      const data = requireObject(payload, "发布确认");
      const confirmedPlan = data.plan || null;
      // 确认成功：服务端已返回冻结的 confirmed 计划（携带最新 validation）。立即以该
      // 服务端计划重绘页首身份/状态/更新时间（renderPlanIdentity）与校验区
      // （paintChecks 依 state.planView.validation 重建），不等用户刷新才把页首/校验区
      // 从草稿改成已确认。确认是幂等终态：标记 state.confirmed 以锁定向导。
      if (confirmedPlan) {
        state.planView = confirmedPlan;
        state.confirmed = true;
        renderPlanIdentity(confirmedPlan);
        paintChecks();
        setNotice("该计划已确认（确认即冻结 payload），只读复查；任务状态见下方。", "editor");
      }
      // 确认响应中的 submissions/jobs 没有权威成员身份映射，不能按顺序猜 SKU。
      // 从已确认计划的只读快照恢复精确关联及持久状态。
      jobTracker.rows = [];
      jobTracker.jobId = "";
      jobTracker.submissionId = "";
      jobTracker.lastUpdated = "";
      showJobPanel(null, null, { focus: true });
      await refreshPlanProgress({ manual: true, focus: false });
      $("plan-job-refresh").hidden = false;
      // 发布控件已用完：隐藏保存/确认/准备并锁定向导导航，禁止二次确认。注意不能隐藏
      // #plan-wizard：Job 面板位于向导内部，隐藏向导会让 Job 被祖先 hidden 遮住；
      // 因此保持第 4 步/Job 所在向导可见，仅禁用无需继续编辑的导航控件。
      const saveBtn = $("plan-save-draft");
      const confirmBtn = $("plan-confirm");
      const mediaPrepareBtn = $("plan-media-prepare");
      if (saveBtn) saveBtn.hidden = true;
      if (confirmBtn) confirmBtn.hidden = true;
      // 计划已确认：准备动作不再适用（后端也拒绝非草稿 prepare），一并隐藏。
      if (mediaPrepareBtn) mediaPrepareBtn.hidden = true;
      lockWizardAfterConfirm();
    } catch (err) {
      //: 确认被服务端只读校验阻断：稳定分支 invalid_state + checks_failed。计划保持
      //: 草稿，未创建 Submission/Job，也不自动重试确认或渠道请求。后端已把最新校验
      //: 结果（如 final_preflight 库存不足及相关 SKU）持久化到该计划，这里只额外 GET
      //: 当前计划一次、读取服务端已持久化 validation 并立即重绘校验结果，用户无需刷新
      //: 即可看到需要先修正的项，之后可手动再次确认。
      if (err && err.code === "invalid_state" && err.reason === "checks_failed"
          && state.planId && isOpaqueToken(state.planId)) {
        try {
          const refreshed = await apiFetch(CHANNEL_API.plan(state.planId));
          const view = requireObject(refreshed, "计划校验");
          const plan = view.plan || null;
          if (plan) {
            state.planView = plan;
            paintChecks();
          }
        } catch {
          // 读取最新校验失败：保留白名单提示，不显示服务端动态正文。
        }
        clearAlert(alertNode);
        setNotice("确认被阻断：存在未通过的校验（如库存不足）。请先修正后再确认；下方校验结果已更新。", "editor");
      } else if (err && err.code === "invalid_state" && err.reason === "media_not_ready"
          && state.planId && isOpaqueToken(state.planId)) {
        //: 渠道图片硬门禁阻断（media_not_ready）：后端在 compose/Submission/Job 前
        //: inspect 一次，非 overall_ready 即阻断且绝不隐式上传。前端只额外 GET 当前
        //: 计划一次、读取服务端权威 media_preparation 并立即重绘状态与确认禁用原因
        //: （不会创建前端重试循环）；图片仍由用户显式「准备渠道图片」后再确认。
        try {
          await fetchPlanViewOnce();
        } catch {
          // 读取失败：保留白名单提示，不显示服务端动态正文。
        }
        paintMediaPrep();
        paintWriteControls();
        clearAlert(alertNode);
        const hint = $("plan-media-hint");
        if (hint) hint.focus({ preventScroll: false });
        setNotice("确认被阻断：渠道图片尚未全部就绪（READY）。请完成「准备渠道图片」后再确认；系统不会自动重试，下方状态已更新。", "editor");
      } else {
        alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
      }
    } finally {
      state.inFlight = false;
      setControlsBusy(false);
      updateModeLockUI();
      clearLiveStatus(live);
    }
  }

  //: 确认成功后锁定向导导航。不能隐藏 #plan-wizard（#plan-job 在向导内部，隐藏会让 Job
  //: 被祖先 hidden 遮住）；只禁用无需继续编辑的上一步/下一步与步骤切换，保存/确认由调用
  //: 方隐藏，确保不能二次确认。后续 gotoStep/paintStep4 亦受 state.confirmed 守卫。
  function lockWizardAfterConfirm() {
    const prevBtn = $("wizard-prev");
    const nextBtn = $("wizard-next");
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    if (nextBtn) nextBtn.hidden = true;
  }

  async function runSaveDraft() {
    if (state.inFlight) return;
    if (!parisMeasurementsReady()) {
      setNotice("Paris 尺码测量尚未成功读取或 Revision 不匹配；请刷新商品资料后再保存。", "editor");
      return;
    }
    state.inFlight = true;
    setControlsBusy(true);
    setNotice("");
    clearAlert(alertNode);
    try {
      liveStatus(live, "正在保存草稿…");
      const plan = await ensureDraft();
      if (plan) {
        // 保存已成功：状态查询失败不应伪装为保存失败，也不触发图片上传。
        try { await fetchPlanViewOnce(); } catch { state.mediaPrep = null; }
        if (recoveryPreview.status === "ready") {
          await loadRecoveryPreview({ retry: true });
          if (recoveryPreview.status === "ready") recoveryPreview.savedReviewKey = recoveryContentKey();
        }
        paintMediaPrep();
        paintWriteControls();
        paintChecks();
        setNotice(`草稿已保存：${plan.plan_id}（${planStatusZh(plan.status)}）`, "editor");
        if (state.planId && isOpaqueToken(state.planId)) {
          const suffix = state.workDraftId ? `?draft_id=${encodeURIComponent(state.workDraftId)}` : "";
          history.replaceState(null, "", `/channel/plans/${encodeURIComponent(state.planId)}${suffix}`);
        }
      }
    } catch (err) {
      alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
    } finally {
      state.inFlight = false;
      setControlsBusy(false);
      updateModeLockUI();
      clearLiveStatus(live);
    }
  }

  //: 显式渠道图片准备（S7-01o2；仅 Publisher/Admin 渲染按钮）。点击后先经既有
  //: ensureDraft 取得真实 draft plan_id（新建/恢复统一），随后对 /media/actions
  //: 只发送一次 {action: "prepare"}；运行中按钮禁用并明示“正在上传渠道图片”。
  //: 成功以响应 media_preparation 立即重绘并把 READY 与确认按钮联动；失败不自动
  //: 重试，只做一次只读 GET 校准状态并给出白名单中文提示（无重试循环）。
  async function runPrepare() {
    if (state.inFlight) return;
    if (!caps.canPublish) return;
    const btn = $("plan-media-prepare");
    if (btn && btn.disabled) return;
    state.inFlight = true;
    state.mediaBusy = true;
    setNotice("");
    clearAlert(alertNode);
    setPrepareBusyUI(true);
    try {
      liveStatus(live, "正在上传渠道图片…");
      let plan;
      try {
        plan = await ensureDraft();
      } catch (err) {
        // 草稿保存发生在媒体请求之前。按现有安全 API 错误处理展示可行动提示，
        // 不做媒体状态校准，也不把尚未发送的媒体请求报告为失败。
        alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
        return;
      }
      if (!plan || plan.status !== "draft") {
        setNotice("计划已不是草稿状态（可能已被确认或取消），请刷新查看。", "editor");
        return;
      }
      const payload = await apiFetch(CHANNEL_API.planMediaAction(plan.plan_id),
        { method: "POST", body: { action: "prepare" } });
      const data = requireObject(payload, "渠道图片准备");
      state.mediaPrep = mediaPrepOf(data.media_preparation) || state.mediaPrep;
      paintMediaPrep();
      paintWriteControls();
      if (state.mediaPrep && state.mediaPrep.overall_ready) {
        setNotice("渠道图片已全部就绪（READY），可以确认发布。", "editor");
      }
    } catch (err) {
      //: 准备失败：**绝不展示服务端动态正文**（异常原文/动态消息均不上屏）。准备可能
      //: 已把部分内容推进终态（READY/FAILED/UNKNOWN/PENDING），只读 GET 恰一次校准权威
      //: 状态，然后按安全媒体准备状态给出固定中文提示；不自动重试、不构成重试循环。
      try {
        await fetchPlanViewOnce();
      } catch {
        // 校准失败：保留现有状态，仍按当前安全状态提示（固定白名单文案）。
      }
      paintMediaPrep();
      paintWriteControls();
      const isParisBffMissing = err && err.code === "configuration_error"
        && err.field === "bff" && err.reason === "not_configured";
      const safeErrorText = isParisBffMissing
        ? apiErrorZh({ error: { code: err.code, details: { field: err.field, reason: err.reason } } })
        : mediaPrepareFailureText(state.mediaPrep);
      setNotice(safeErrorText, "editor");
    } finally {
      state.inFlight = false;
      state.mediaBusy = false;
      setPrepareBusyUI(false);
      paintWriteControls();
      clearLiveStatus(live);
    }
  }

  const saveDraftBtn = $("plan-save-draft");
  if (saveDraftBtn) saveDraftBtn.addEventListener("click", runSaveDraft);
  const confirmBtn = $("plan-confirm");
  if (confirmBtn) confirmBtn.addEventListener("click", runConfirm);
  // 恢复只针对已保存计划；不隐式保存表单、不发布商品。令牌和幂等键绑定同一预览。
  async function runMediaRetry(expectedToken) {
    if (state.inFlight || state.confirmed || !caps.canPublish || !state.planId) return;
    if (!mediaRetryEnabled(state.mediaPrep) || state.mediaPrep.retry_token !== expectedToken) {
      setNotice("图片状态已变化，请刷新后重新核对。", "editor");
      return;
    }
    const planId = state.planId;
    state.inFlight = true;
    state.mediaBusy = true;
    setNotice("");
    clearAlert(alertNode);
    setPrepareBusyUI(true);
    try {
      liveStatus(live, "正在重试确定失败图片…");
      const payload = await apiFetch(CHANNEL_API.planMediaAction(planId), {
        method: "POST",
        body: { action: "retry_failed", expected_retry_token: expectedToken },
        idempotency: `media-retry-${expectedToken}`,
      });
      const data = requireObject(payload, "渠道图片恢复");
      state.mediaPrep = mediaPrepOf(data.media_preparation) || state.mediaPrep;
      setNotice(state.mediaPrep?.overall_ready
        ? "渠道图片已全部就绪，可以确认发布。旧失败记录已保留。"
        : "本次重试已结束，请查看各项结果；系统不会自动继续重试。", "editor");
    } catch (err) {
      try { await fetchPlanViewOnce(); } catch { /* 保留当前状态，不重复发送 */ }
      const configMissing = err?.code === "configuration_error" && err?.field === "bff" && err?.reason === "not_configured";
      setNotice(configMissing
        ? apiErrorZh({error: {code: err.code, details: {field: err.field, reason: err.reason}}})
        : state.mediaPrep?.overall_ready
          ? "回读确认图片已全部就绪，可以确认发布。"
          : "本次恢复尚未确认完成，请刷新核对图片状态。状态已变化时需重新确认；结果未知时不可重发。", "editor");
    } finally {
      state.inFlight = false;
      state.mediaBusy = false;
      setPrepareBusyUI(false);
      paintWriteControls();
      clearLiveStatus(live);
    }
  }

  function confirmMediaRetry() {
    if (state.inFlight || state.confirmed || !caps.canPublish || !state.planId || !mediaRetryEnabled(state.mediaPrep)) return;
    const host = $("plan-media-block");
    if (!host || $("plan-media-retry-confirm")) return;
    const token = state.mediaPrep.retry_token;
    const panel = el("div", {id: "plan-media-retry-confirm", role: "group", "aria-label": "确认图片重试", class: "state-line"});
    panel.append(el("p", {text: `将为当前已保存计划的 ${state.mediaPrep.retryable_failed} 张确定失败图片创建新上传尝试。旧记录保留，已就绪图片不重传，不提交商品发布。确认已处理导致失败的问题后继续。`}));
    const yes = el("button", {type: "button", text: "确认重试"});
    const no = el("button", {type: "button", text: "取消"});
    yes.addEventListener("click", () => { panel.remove(); runMediaRetry(token); });
    no.addEventListener("click", () => { panel.remove(); $("plan-media-prepare")?.focus(); });
    panel.append(yes, no);
    host.append(panel);
    yes.focus();
  }
  const mediaPrepareBtn = $("plan-media-prepare");
  if (mediaPrepareBtn) mediaPrepareBtn.addEventListener("click", () => {
    if (mediaRetryEnabled(state.mediaPrep)) confirmMediaRetry();
    else runPrepare();
  });
  // 尺码表页经浏览器返回时接收服务端回读的真实 Grid/row ID；保留当前
  // Listing Plan 内存状态，不创建 SKU、不改价格或库存。
  const applySizeGridHandoff = () => {
    if (isParisTarget()) return;
    let handoff;
    try {
      handoff = JSON.parse(sessionStorage.getItem("commerce-size-grid-handoff") || "null");
    } catch { handoff = null; }
    const grid = handoff?.grid;
    if (!handoff || handoff.account !== state.targetAccountKey || handoff.product !== state.targetProductKey
        || handoff.category !== state.category?.category_id
        || !grid || (grid.grid_id !== grid.id && !isOpaqueToken(grid.grid_id))
        || !Array.isArray(grid.rows) || grid.rows.some(row => sizeGridRowIssue(grid.grid_id, row.row_id))) return;
    try { sessionStorage.removeItem("commerce-size-grid-handoff"); } catch { /* current page state remains usable */ }
    state.attributes.SIZE_GRID_ID = grid.grid_id;
    state.originalSizeGridId = grid.grid_id;
    state.attributeSources.SIZE_GRID_ID = "manual";
    state.sizeGrids = { context: sizeGridContext(), status: "success", grids: [grid], required: false, error: "" };
    matchSizeGridRows({ grid, selected: state.selected, options: state.options,
      variationAttributes: state.variationAttributes, variationAttributeSources: state.variationAttributeSources });
    rememberSizeSelection(true);
    paintMembersTable();
    paintCategoryAttributes($("category-attributes"));
    setNotice("尺码表已回读并关联到当前发布草稿。请检查每个 SKU 对应的真实尺码行。", "editor");
  };
  window.addEventListener("pageshow", (event) => { if (event.persisted) applySizeGridHandoff(); });
  $("plan-job-refresh").addEventListener("click", () => {
    void refreshPlanProgress();
  });
  for (const filter of document.querySelectorAll("[data-progress-filter]")) {
    filter.addEventListener("click", () => {
      jobTracker.filter = filter.dataset.progressFilter === "pending" ? "pending" : "all";
      for (const buttonNode of document.querySelectorAll("[data-progress-filter]")) {
        const selected = buttonNode === filter;
        buttonNode.setAttribute("aria-pressed", selected ? "true" : "false");
        buttonNode.classList.toggle("is-active", selected);
      }
      renderTrackedJobs();
    });
  }

  // ----- 类目候选 / 属性 / VLM 建议 -----
  async function searchCategories() {
    if (state.categoryRecommendationBusy || state.categorySearchTermSuggestionBusy) return;
    const accountKey = state.targetAccountKey || (state.planView && state.planView.channel_account_key);
    if (!accountKey) { setNotice("请先在第 1 步选择发布账号。", "editor"); return; }
    const q = ($("category-search-input").value || "").trim();
    if (!q) { setNotice("请输入类目搜索词。", "editor"); $("category-search-input").focus(); return; }
    invalidateCategoryRecommendation();
    const request = ++categorySearchRequest;
    state.categorySearchBusy = true;
    syncCategorySearchControls();
    clearAlert(alertNode);
    try {
      const payload = await apiFetch(CHANNEL_API.categorySearch(accountKey, q));
      if (request !== categorySearchRequest || accountKey !== state.targetAccountKey
          || q !== ($("category-search-input").value || "").trim()) return;
      const data = requireObject(payload, "类目候选");
      paintCandidates(data.candidates || [], data.searched_at || "");
    } catch (err) {
      if (request === categorySearchRequest && accountKey === state.targetAccountKey
          && q === ($("category-search-input").value || "").trim()) {
        alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);
      }
    } finally {
      if (request === categorySearchRequest) {
        state.categorySearchBusy = false;
        syncCategorySearchControls();
      }
    }
  }

  function paintCandidates(candidates, searchedAt, recommendedCategoryId = "") {
    const host = $("category-candidates");
    if (isParisTarget()) {
      paintParisFamilyOptions(candidates, searchedAt, recommendedCategoryId);
      return;
    }
    clearNode(host);
    const paris = isParisTarget();
    const titleText = searchedAt
      ? `官方候选（搜索时间 ${formatDateTime(searchedAt)}）：正式类目 ID 只从候选中选择。`
      : "官方候选（本次推荐请求）：正式类目 ID 只从候选中选择。";
    const title = el("p", { class: "hint muted", text: titleText });
    host.append(title);
    if (!Array.isArray(candidates) || candidates.length === 0) {
      host.append(el("p", { class: "state-line muted", text: "没有匹配的官方类目，请更换搜索词后重试。" }));
      return;
    }
    for (const candidate of candidates) {
      if (!candidate || !isOpaqueToken(candidate.category_id)) continue;
      const isParisLeaf = paris && isOpaqueToken(candidate.family_id);
      const isCurrent = state.category && state.category.category_id === (isParisLeaf ? candidate.family_id : candidate.category_id)
        && (!isParisLeaf || state.parisClassification?.category_id === candidate.category_id);
      const isRecommended = candidate.category_id === recommendedCategoryId;
      const verifiedPath = candidate.path_status === "verified" && Array.isArray(candidate.path_from_root)
        && candidate.path_from_root.length > 0
        && candidate.path_from_root.every((part) => part && typeof part.name === "string" && part.name.trim());
      const details = el("span", { class: "candidate-details" }, [
        el("span", { class: "candidate-name", text: isParisLeaf
          ? `${candidate.family_name || "Paris 商品家族"} · ${candidate.category_name || candidate.category_id}`
          : candidate.name || (paris ? "未命名官方商品家族" : candidate.category_id) }),
        ...(isParisLeaf ? [el("span", { class: "candidate-path", text: candidate.official_path || "官方路径暂未提供" })]
          : !paris ? [el("span", { class: verifiedPath ? "candidate-path" : "candidate-path candidate-path-unavailable",
          text: verifiedPath ? candidate.path_from_root.map((part) => part.name).join(" › ")
            : "类目路径暂未取得，请核对后选择" }),
          el("span", { class: "candidate-id mono", text: candidate.category_id })] : []),
      ]);
      if (Array.isArray(candidate.source_search_terms) && candidate.source_search_terms.length) {
        details.append(el("span", { class: "hint muted", text: `来源关键词：${candidate.source_search_terms
          .filter((term) => typeof term === "string" && term.trim()).slice(0, 12).join("、")}` }));
      }
      const item = el("label", { class: `candidate-item${isRecommended ? " category-candidate-recommended" : ""}` }, [
        el("input", { type: "radio", name: "category_candidate", value: candidate.category_id,
          checked: isCurrent ? true : false,
          disabled: state.categorySearchBusy || state.categoryRecommendationBusy || isRecommended || isParisLeaf }),
        details,
        ...(isRecommended ? [el("span", { class: "category-recommendation-badge", text: "AI 建议 · 待确认" })] : []),
      ]);
      item.addEventListener("change", () => {
        if (state.categorySearchBusy || isRecommended || isParisLeaf) return;
        if (isParisTarget()) void selectParisFamily(candidate);
        else void selectCategory(candidate);
      });
      host.append(item);
    }
    syncCategorySearchControls();
  }

  function paintCategoryRecommendation(data, requestContext) {
    const result = $("category-recommendation-result");
    if (!result) return;
    const status = $("category-recommendation-status");
    const recommendation = data.recommendation;
    const candidates = data.candidates;
    const searchResults = $("category-recommendation-search-results");
    if (searchResults) {
      clearNode(searchResults);
      searchResults.hidden = false;
      if (isParisTarget()) {
        const selection = data.family_selection && typeof data.family_selection === "object" ? data.family_selection : {};
        const selectedCount = Number.isInteger(selection.selected_count) ? selection.selected_count : 0;
        const trees = Array.isArray(data.family_tree_results) ? data.family_tree_results : [];
        const loadedLeaves = trees.reduce((sum, row) => sum + (Number.isInteger(row?.candidate_count) ? row.candidate_count : 0), 0);
        const failedTrees = trees.filter((row) => row?.status === "failed").length;
        searchResults.append(el("strong", { text: "官方家族与类目读取" }));
        searchResults.append(el("p", { class: "hint muted", text: selection.status === "failed"
          ? "官方商品家族清单读取失败；当前推荐结果不可用于确认。"
          : selection.status === "no_match" ? "官方清单中没有与当前商品匹配的家族。"
            : selection.status === "skipped" ? "没有可用于查询官方家族的有效关键词。"
              : `已读取官方家族，并选择 ${selectedCount} 个家族核对具体类目；${loadedLeaves} 个具体类目候选已返回。`
          + (failedTrees ? ` ${failedTrees} 个家族的类目树读取失败。` : "") }));
      } else {
        searchResults.append(el("strong", { text: "逐词查询结果" }));
        const rows = Array.isArray(data.search_results) ? data.search_results : [];
        if (rows.length === 0) {
          searchResults.append(el("p", { class: "hint muted", text: "服务未返回逐词查询状态。" }));
        } else {
          const list = el("ul");
          rows.forEach((row) => {
            if (!row || typeof row.search_term !== "string") return;
            const outcome = row.status === "success" ? "查询成功" : row.status === "failed" ? "查询失败"
              : row.status === "not_run" ? "未执行" : "状态未知";
            const reason = row.status === "failed" ? `：${categorySearchFailureMessage(row.reason)}` : "";
            list.append(el("li", { text: `${row.search_term} — ${outcome}${reason}` }));
          });
          searchResults.append(list);
        }
      }
    }
    let recommendedId = recommendation.recommended_category_id;
    if (isParisTarget() && state.parisRecoveryCategoryPicker && typeof recommendedId === "string") {
      const history = Array.isArray(recoveryPreview.data?.category_rejection_history)
        ? recoveryPreview.data.category_rejection_history : [];
      if (history.some((item) => item.channel_account_key === state.targetAccountKey
          && item.product_key === state.targetProductKey
          && item.family_id === recommendation.recommended_family_id
          && item.category_id === recommendedId)) recommendedId = "";
      state.parisRecoveryRecommendationReason = typeof recommendation.reason === "string"
        ? recommendation.reason : "";
    }
    const candidate = typeof recommendedId === "string" && recommendedId
      ? candidates.find((item) => item && item.category_id === recommendedId) : null;
    state.categoryRecommendationId = candidate ? candidate.category_id : "";
    paintCandidates(candidates, "", state.categoryRecommendationId);
    clearNode(result);
    result.hidden = false;
    result.append(el("p", { class: "category-recommendation-title", text: "推荐类目（需人工确认）" }));
    result.append(el("p", { class: "category-recommendation-reason",
      text: typeof recommendation.reason === "string" && recommendation.reason.trim()
        ? recommendation.reason.slice(0, 1000) : "推荐理由暂不可用，请按完整路径核对。" }));
    if (!candidate) {
      result.append(el("p", { class: "state-line muted", text: "暂无可靠推荐，请按完整路径选择。" }));
      const panel = $("category-adjustment-panel");
      if (panel) panel.open = true;
      if (status) { status.hidden = false; status.textContent = "暂无可靠推荐；已展开官方候选，可手动搜索或选择。"; }
    } else {
      const paris = isParisTarget();
      const verifiedPath = candidate.path_status === "verified" && Array.isArray(candidate.path_from_root)
        && candidate.path_from_root.length > 0
        && candidate.path_from_root.every((part) => part && typeof part.name === "string" && part.name.trim());
      result.append(el("p", { class: "category-recommendation-path",
        text: paris
          ? `${candidate.family_name || "Paris 商品家族"} · ${candidate.official_path || candidate.category_name || "官方具体类目"}`
          : verifiedPath ? candidate.path_from_root.map((part) => part.name).join(" › ")
            : "类目路径暂未取得，请核对后选择" }));
      result.append(el("p", { class: "category-recommendation-id mono",
        text: paris ? `家族 ${candidate.family_id} · 具体类目 ${candidate.category_id}` : candidate.category_id }));
      const confirm = button(paris ? "确认家族与具体类目" : "确认使用此类目", "button button-primary", async (event) => {
        if (confirm.disabled || state.categoryRecommendationConfirmedId === candidate.category_id) return;
        if (requestContext.request !== categoryRecommendationRequest
            || requestContext.accountKey !== state.targetAccountKey
            || requestContext.productKey !== state.targetProductKey
            || requestContext.revision !== state.targetRevision
            || requestContext.searchTermsSignature !== (() => {
              try { return JSON.stringify(normalizeCategoryRecommendationTerms([
                ($("category-search-input").value || "").trim(),
                ...($("category-recommendation-terms").value || "").split(/\r?\n/),
              ])); } catch { return ""; }
            })()
            || state.categoryRecommendationBusy) return;
        confirm.disabled = true;
        confirm.textContent = "正在应用类目…";
        const applied = paris ? await confirmParisRecommendation(candidate) : (await selectCategory(candidate), true);
        const selectedId = paris ? candidate.family_id : candidate.category_id;
        if (applied && state.category?.category_id === selectedId
            && state.loadedCategoryId === selectedId
            && (!paris || state.parisClassification?.category_id === candidate.category_id)
            && requestContext.request === categoryRecommendationRequest) {
          state.categoryRecommendationConfirmedId = candidate.category_id;
          confirm.textContent = paris ? "家族与类目已采用" : "已使用该类目";
      const candidateHost = paris ? $("paris-family-options") : $("category-candidates");
      const candidateRow = candidateHost?.querySelector(".category-candidate-recommended");
          const badge = candidateRow?.querySelector(".category-recommendation-badge");
          if (badge) badge.textContent = "已采用";
          if (candidateRow) candidateRow.classList.add("category-recommendation-accepted");
          syncCategorySearchControls();
        } else {
          confirm.disabled = false;
          confirm.textContent = "确认使用此类目";
        }
      }, { "data-ai-role": "1", "data-category-recommendation-confirm": "1" });
      result.append(confirm);
    }
    const uncertainties = Array.isArray(recommendation.uncertainties)
      ? recommendation.uncertainties.filter((item) => typeof item === "string" && item.trim()).slice(0, 8) : [];
    if (uncertainties.length) {
      result.append(el("p", { class: "hint muted", text: "待核实" }));
      const list = el("ul", { class: "category-recommendation-uncertainties" });
      uncertainties.forEach((item) => list.append(el("li", { text: item.slice(0, 500) })));
      result.append(list);
    }
    if (isParisTarget()) {
      const omissions = data.omissions && typeof data.omissions === "object" ? data.omissions : {};
      const treeResults = Array.isArray(data.family_tree_results) ? data.family_tree_results : [];
      const failedTrees = Number.isInteger(omissions.tree_failures) ? omissions.tree_failures
        : treeResults.filter((row) => row?.status === "failed").length;
      const limited = omissions.family_catalog_truncated === true || omissions.family_selection_truncated === true
        || omissions.leaf_limit_reached === true || failedTrees > 0 || omissions.family_selection_failed === true;
      if (limited) {
        result.append(el("p", { class: "hint muted", role: "note", text:
          `推荐范围有未完成部分：${failedTrees ? `${failedTrees} 个家族树读取失败；` : ""}`
          + `${omissions.family_catalog_truncated === true ? `家族目录达到 ${omissions.family_catalog_limit || 500} 项上限；` : ""}`
          + `${omissions.family_selection_truncated === true ? `家族推荐达到 ${omissions.family_selection_limit || 12} 项上限；` : ""}`
          + `${omissions.leaf_limit_reached === true ? `每个家族最多读取 ${omissions.leaf_limit || 96} 个具体类目；` : ""}`
          + `${omissions.family_selection_failed === true ? "家族推荐清单读取失败；" : ""}请展开查询状态并手动核对。` }));
      }
    }
    const runId = data.ai_run && data.ai_run.run_id;
    if (isOpaqueToken(runId)) {
      const runRow = el("div", { class: "category-recommendation-run" }, [
        el("code", { text: runId }),
        button("复制 Run ID", "", async () => {
          const status = $("category-recommendation-status");
          try {
            if (!navigator.clipboard || !navigator.clipboard.writeText) throw new Error("clipboard unavailable");
            await navigator.clipboard.writeText(runId);
            if (status) { status.hidden = false; status.textContent = "Run ID 已复制。"; }
          } catch {
            if (status) { status.hidden = false; status.textContent = "复制失败，请手动复制上方 Run ID。"; }
          }
        }, { "data-ai-role": "1" }),
      ]);
      result.append(runRow);
    }
    syncCategorySearchControls();
  }

  async function requestCategoryRecommendation() {
    if (state.categorySearchBusy || state.categoryRecommendationBusy || state.categorySearchTermSuggestionBusy) return;
    const accountKey = state.targetAccountKey || (state.planView && state.planView.channel_account_key) || "";
    const productKey = state.targetProductKey || (state.planView && state.planView.product_key) || "";
    const revision = state.targetRevision || (state.planView && state.planView.source_revision_id) || "";
    const searchTerm = ($("category-search-input").value || "").trim();
    const keywordText = $("category-recommendation-terms").value || "";
    let searchTerms;
    try {
      searchTerms = normalizeCategoryRecommendationTerms([searchTerm, ...keywordText.split(/\r?\n/)]);
    } catch {
      setNotice("请先选择账号和商品，并提供有效关键词（每词不超过 200 字）。", "editor");
      return;
    }
    const request = ++categoryRecommendationRequest;
    const searchTermsSignature = JSON.stringify(searchTerms);
    const requestContext = { request, accountKey, productKey, revision, searchTermsSignature };
    const isCurrent = () => request === categoryRecommendationRequest
      && accountKey === state.targetAccountKey && productKey === state.targetProductKey
      && revision === state.targetRevision
      && searchTermsSignature === JSON.stringify((() => {
        try { return normalizeCategoryRecommendationTerms([($("category-search-input").value || "").trim(),
          ...($("category-recommendation-terms").value || "").split(/\r?\n/)]); }
        catch { return []; }
      })());
    const loading = $("category-recommendation-loading");
    const status = $("category-recommendation-status");
    state.categoryRecommendationBusy = true;
    if (loading) loading.hidden = false;
    if (status) { status.hidden = false; status.textContent = "正在分析商品事实并推荐官方类目…"; }
    syncCategorySearchControls();
    try {
      const batches = categoryRecommendationBatches(searchTerms);
      const batchResults = [];
      for (let batchIndex = 0; batchIndex < batches.length; batchIndex += 1) {
        const terms = batches[batchIndex];
        if (!isCurrent()) return;
        const batchBody = categoryRecommendationBody({ channel_account_key: accountKey, product_key: productKey,
          source_revision_id: revision, search_terms: terms });
        try {
          const payload = await apiFetch(CHANNEL_API.categoryRecommendation(), { method: "POST", body: batchBody });
          if (!isCurrent()) return;
          const data = requireObject(payload, "类目推荐");
          if (data.source_revision_id !== revision || !Array.isArray(data.candidates)
              || !data.recommendation || typeof data.recommendation !== "object") {
            throw new Error("category recommendation response did not match the current revision");
          }
          if (isParisTarget()) {
            const recommendation = data.recommendation;
            const familyId = recommendation.recommended_family_id;
            const leafId = recommendation.recommended_category_id;
            if ((familyId == null) !== (leafId == null)
                || (familyId != null && (!isOpaqueToken(familyId) || !isOpaqueToken(leafId)
                  || !data.candidates.some((item) => item?.family_id === familyId && item?.category_id === leafId)))) {
              throw new Error("Paris family and category recommendation did not match");
            }
          }
          batchResults.push({ status: "success", terms, data });
        } catch (error) {
          if (!isCurrent()) return;
          const stop = categoryRecommendationRequestMustStop(error);
          batchResults.push({ status: "failed", terms, stop, errorReason: error?.reason || "",
            errorMessage: categoryRecommendationSafeApiMessage(error) });
          if (stop) {
            for (const notRunTerms of batches.slice(batchIndex + 1)) {
              batchResults.push({ status: "skipped", terms: notRunTerms });
            }
            break;
          }
        }
      }
      if (!isCurrent()) return;
      if (batchResults.some((row) => row.status === "failed" && row.stop && row.errorReason === "revision_drift")) {
        state.categoryRecommendationId = "";
        state.categoryRecommendationConfirmedId = "";
        for (const id of ["category-recommendation-result", "category-recommendation-search-results"]) {
          const node = $(id);
          if (node) { node.hidden = true; clearNode(node); }
        }
        if (status) {
          status.hidden = false;
          status.textContent = "商品资料已更新。请更新资料后继续推荐；已填写的关键词会保留。";
          status.append(button("更新资料并继续推荐", "button-ghost",
            async () => { if (await recoverRevisionDrift()) void requestCategoryRecommendation(); }));
        }
        const panel = $("category-adjustment-panel");
        if (panel) panel.open = true;
        return;
      }
      const invalidInput = batchResults.find((row) => row.status === "failed" && row.stop
        && row.errorReason === "input_context_invalid");
      if (invalidInput) {
        state.categoryRecommendationId = "";
        state.categoryRecommendationConfirmedId = "";
        for (const id of ["category-recommendation-result", "category-recommendation-search-results"]) {
          const node = $(id);
          if (node) { node.hidden = true; clearNode(node); }
        }
        if (status) { status.hidden = false; status.textContent = invalidInput.errorMessage; }
        const panel = $("category-adjustment-panel");
        if (panel) panel.open = true;
        return;
      }
      const data = mergeCategoryRecommendationBatchResults(batchResults, revision, isParisTarget());
      paintCategoryRecommendation(data, requestContext);
      if (status && state.categoryRecommendationId && !data.partial_results) {
        if (data.batch_count > 1) {
          status.hidden = false;
          status.textContent = `已按 ${data.batch_count} 批查询全部关键词，并取得一致推荐；请核对后确认。`;
        } else { status.hidden = true; clearNode(status); }
      } else if (status && (data.batch_count > 1 || data.partial_results)) {
        status.hidden = false;
        status.textContent = data.stopped_early
          ? `${data.request_error_message || "推荐请求已停止。"}`
            + (data.not_run_count ? ` 后续 ${data.not_run_count} 个关键词未执行：${data.not_run_terms.join("、")}` : "")
          : data.failed_batch_count
          ? `已成功 ${data.batch_count - data.failed_batch_count} / ${data.batch_count} 批；结果不完整，请手动核对官方候选。`
          : data.partial_results
            ? `部分关键词或官方分类树查询失败；${data.batch_error_messages.join("；")} 请手动核对候选。`
            : data.recommendation?.recommended_category_id == null
              ? data.recommendation.reason
              : "已汇总全部批次，但推荐不一致；请手动核对官方候选。";
      }
    } catch {
      if (isCurrent() && status) {
        status.hidden = false;
        const hasCandidates = Boolean($("category-candidates")
          ?.querySelector("input[name='category_candidate']"));
        status.textContent = hasCandidates
          ? "类目推荐暂不可用；现有官方候选仍可手动选择。"
          : "类目推荐暂不可用；可调整关键词后手动搜索官方类目。";
        const panel = $("category-adjustment-panel");
        if (panel) panel.open = true;
      }
    } finally {
      if (request === categoryRecommendationRequest) {
        state.categoryRecommendationBusy = false;
        if (loading) loading.hidden = true;
        syncCategorySearchControls();
        if (state.parisRecoveryCategoryPicker && isParisTarget()) {
          requestAnimationFrame(() => $("paris-family-options")?.scrollIntoView({
            block: "start", behavior: "smooth",
          }));
        }
      }
    }
  }

  async function confirmParisRecommendation(candidate) {
    if (!candidate || !isOpaqueToken(candidate.family_id) || !isOpaqueToken(candidate.category_id)) return false;
    await selectParisFamily({ category_id: candidate.family_id, name: candidate.family_name || "" });
    const leaf = state.parisCategories.find((item) => item?.category_id === candidate.category_id
      && item.is_selectable === true);
    if (!leaf || state.category?.category_id !== candidate.family_id
        || state.parisCategoriesStatus !== "success") {
      setNotice("推荐的 Paris 具体类目未能在当前官方家族中复核，请重新推荐或手动选择。", "editor");
      return false;
    }
    selectParisClassification(leaf.category_id);
    return state.parisClassification?.category_id === leaf.category_id;
  }

  // ----- 变体属性（S7-01x）：官方 allow_variations 维度选择 + 每 SKU 值 -----

  //: 变体维度区域只属于 one_listing_with_variations，且以官方 Schema 已载入为前提。
  function variationAreaEnabled() {
    if (isParisTarget()) return Array.isArray(state.parisVariantSchema) && state.parisVariantSchema.length > 0;
    return usesSkuAttributes()
      && Array.isArray(state.categorySchema) && state.categorySchema.length > 0;
  }

  //: 商品级属性 = Schema 属性减去已选变体维度（互斥：选中维度不写入商品级属性）。
  function productGridAttrs() {
    const dims = variationAreaEnabled() ? state.variationDims : [];
    const schema = isParisTarget() ? state.parisProductSchema : state.categorySchema;
    return (Array.isArray(schema) ? schema : [])
      .filter((a) => a.read_only !== true && dims.indexOf(a.attribute_id) === -1
        && !(usesSkuAttributes() && a.attribute_id === "SIZE_GRID_ROW_ID")
        && !(isParisTarget() && a.attribute_id === state.parisDescriptionAttributeId));
  }

  //: 商品事实 + 官方 Schema → 属性预填（确定性；人工值不被覆盖）。
  //: 事实来源：workspace 的商品事实投影（product_facts/facts/fields，若后端提供）
  //: 与变体规格（color/size）；未知事实一律留空（“待补充”），不调用 VLM、不猜值。
  function currentVariationAttributeScope() {
    return JSON.stringify([state.targetAccountKey, state.targetProductKey, state.targetRevision,
      state.category?.category_id || "", state.modeValue || "", state.packagingId || "",
      state.packagingVersion ?? null, state.packagingKind || ""]);
  }

  function currentVariationAttributeCache() {
    state.variationAttributeCache = scopedVariationAttributeCache(
      state.variationAttributeCache, currentVariationAttributeScope());
    return state.variationAttributeCache;
  }

  function autoFillAttributesFromProduct() {
    const productSchema = isParisTarget() ? state.parisProductSchema : state.categorySchema;
    if (!Array.isArray(productSchema) || productSchema.length === 0) return;
    const facts = Object.assign({}, productFactsOf(state.workspace));
    if (isFixedBundle()) {
      // COLOR/SIZE are variant facts; for a bundle only the intersection shared by
      // every configured component can safely become a single-listing attribute.
      delete facts.color;
      delete facts.size;
      const packaging = selectedPackaging();
      const components = packaging?.components || state.selected[0]?.components || [];
      Object.assign(facts, sharedBundleDimensionFacts(components, state.options));
    } else if (!usesSkuAttributes()) {
      for (const option of state.options) {
        const values = option && option.dimensions && typeof option.dimensions === "object"
          ? option.dimensions : {};
        for (const key of ["color", "size"]) {
          const value = typeof values[key] === "string" ? values[key].trim() : "";
          if (value && !facts[key] && !isPlaceholderFact(value)) facts[key] = value;
        }
      }
    }
    const productKey = state.targetProductKey
      || (state.planView && state.planView.product_key) || "";
    const result = prefillChannelAttributes({
      schema: productSchema,
      existing: state.attributes,
      sources: state.attributeSources,
      auto: Array.from(state.autoAttributes),
      mode: isUserProduct() ? "one_listing_with_variations" : state.modeValue,
      facts,
      productKey,
      skip: [],
    });
    state.attributes = result.values;
    state.attributeSources = result.sources;
    state.autoAttributes = new Set(result.auto);
    transferSelectedProductAttributesToVariants();
    if (isParisTarget()) {
      prefillParisVariantFacts();
    } else if (usesSkuAttributes()) {
      const variation = prefillVariantAttributesFromDimensions({
        schema: state.categorySchema,
        dims: state.variationDims,
        selected: state.selected,
        options: state.options,
        existing: state.variationAttributes,
        sources: state.variationAttributeSources,
        userProduct: isUserProduct(),
      });
      state.variationAttributes = variation.values;
      state.variationAttributeSources = variation.sources;
    }
    applyPackagingAttributeValues();
    // 显式清空 MODEL 优先于任何自动预填：不从自动集合回填，也不写入商品级值。
    if (state.modelCleared) {
      delete state.attributes.MODEL;
      state.autoAttributes.delete("MODEL");
    }
  }

  function transferSelectedProductAttributesToVariants() {
    if (!usesSkuAttributes() || isFixedBundle()) return;
    const capable = new Set(variationCapableAttrs(state.categorySchema, isUserProduct()));
    for (const id of state.variationDims) {
      const attr = state.categorySchema.find((item) => item.attribute_id === id);
      if (!attr || !capable.has(attr)) continue;
      if (state.selected.length === 0) continue;
      const value = typeof state.attributes[id] === "string" ? state.attributes[id] : "";
      const source = state.attributeSources[id] || (value.trim() ? "product" : "");
      if (source) {
        const shared = mergeSharedAttributeToVariants({
          attributeId: id, value, source, selected: state.selected,
          existing: state.variationAttributes, sources: state.variationAttributeSources,
        });
        state.variationAttributes = shared.values;
        state.variationAttributeSources = shared.sources;
        if (shared.conflicts.length) setNotice(
          `属性 ${id} 的共用值未覆盖已有 SKU 值（${shared.conflicts.map((item) => item.sku).join("、")}），请核对。`, "editor");
      }
      delete state.attributes[id];
      delete state.attributeSources[id];
      state.autoAttributes.delete(id);
    }
  }

  function initializeVariationAttributeSelection() {
    if (state.variationSelectionInitialized || !usesSkuAttributes() || isFixedBundle()
        || isParisTarget() || state.planView) return false;
    state.variationDims = defaultVariationDimsForSchema(state.categorySchema, isUserProduct());
    state.variationSelectionInitialized = true;
    // A newly selected SKU field migrates an existing shared value after prefill.
    transferSelectedProductAttributesToVariants();
    return true;
  }

  //: 清除全部商品级属性状态（换商品时调用；换商品 = 商品事实改变，自动与人工值
  //: 都重新计算，避免旧商品的属性残留）。
  function resetAttributeState() {
    state.sizeGrids = { context: "", status: "idle", grids: [], required: false, error: "" };
    state.originalSizeGridId = "";
    state.attributes = {};
    state.attributeSources = {};
    state.autoAttributes = new Set();
    state.modelCleared = false;
    state.variationAttributes = {};
    state.variationAttributeSources = {};
    state.variationAttributeCache = null;
    state.variationSelectionInitialized = false;
  }

  //: 来源提示文本（未知来源 → 待补充；不伪造）。
  function attributeSourceText(id) {
    const token = state.attributeSources[id];
    const aiLabel = isEvidenceAttributeResearch()
      ? (state.attributeEvidence.mode === "bound_vision" ? "文本＋主图辅助建议" : "文本辅助建议")
      : "VLM 建议";
    const hasValue = typeof state.attributes[id] === "string" && state.attributes[id].trim();
    if (token === "paris_policy_default" && hasValue) return ATTRIBUTE_SOURCE_ZH.paris_policy_default;
    if (token === "ai" && hasValue && state.optionalAi.reviewRequiredAttributes?.includes(id)) return aiAttributeReviewLabel(true);
    return token === "ai" && hasValue ? `来源：${aiLabel} · ${aiAttributeReviewLabel()}`
      : `来源：${ATTRIBUTE_SOURCE_ZH[token] || ATTRIBUTE_SOURCE_ZH.missing}`;
  }

  const OPTIONAL_UNFILLED_ZH = Object.freeze({
    no_evidence: "没有可用的商品证据，请手动填写",
    input_missing: "商品资料中缺少可用信息，请手动填写",
    conflicting_evidence: "商品资料中的信息有冲突，请手动确认",
    weak_visual_only: "图片线索较弱，不能作为文本证据",
    not_applicable: "该属性不适用",
    schema_mismatch: "属性已不符合当前类目要求，请手动核对",
    manual_value_locked: "已保留你的人工值",
    insufficient_evidence: "VLM 暂无法判断，请补充信息或手动填写",
    not_returned: "VLM 未返回建议，可重试或手动填写",
    invalid_suggestion: "VLM 建议不符合官方要求，请手动填写",
    model_output_missing: "辅助未返回该项建议，可手动补充或重试",
    model_output_duplicate: "辅助返回了多份冲突结果，请手动确认后补充或重试",
    model_output_invalid: "该项辅助结果未通过校验，可手动填写或重试",
    candidate_retrieval_incomplete: "官方选项匹配未完成，可重试",
    provider_unavailable: "辅助服务暂不可用，已保留其他填写结果；可稍后重试",
  });

  function optionalUnfilledReason(id) {
    return OPTIONAL_UNFILLED_ZH[state.optionalAi.unfilled && state.optionalAi.unfilled[id]] || "";
  }

  function optionalAiSummaryText() {
    const pending = Object.keys(state.optionalAi.unfilled || {}).length;
    const source = isEvidenceAttributeResearch()
      ? (state.attributeEvidence.mode === "bound_vision" ? "文本＋主图辅助" : "文本辅助")
      : "VLM";
    return optionalAttributeSummaryText({ source,
      productCount: state.optionalAi.filled || 0,
      variantCount: state.optionalAi.filledVariant || 0,
      pending,
      newSuggestion: isParisTarget(),
    });
  }

  function attributeEvidenceContext() {
    return [state.targetAccountKey || "", state.targetProductKey || "", state.targetRevision || "",
      state.category?.category_id || "", state.heroRef || ""].join("\u001f");
  }

  function isEvidenceAttributeResearch() {
    return ["text", "bound_vision"].includes(state.attributeEvidence.mode)
      && state.attributeEvidence.context === attributeEvidenceContext();
  }

  function evidenceAssistanceLabel() {
    return state.attributeEvidence.mode === "bound_vision" ? "文本＋主图辅助" : "文本辅助";
  }

  function lockedAttributeValues() {
    const locked = [];
    for (const attr of (Array.isArray(state.categorySchema) ? state.categorySchema : [])) {
      const id = attr.attribute_id;
      const value = state.attributes[id];
      if (state.attributeSources[id] === "manual"
          || (state.attributeSources[id] !== "ai" && typeof value === "string" && value.trim())) locked.push(id);
    }
    return locked;
  }

  function lockedVariantAttributeValues() {
    return lockedVariantAttributeIds({ schema: state.categorySchema, dims: state.variationDims,
      selected: state.selected, values: state.variationAttributes, sources: state.variationAttributeSources,
      paris: isParisTarget() });
  }

  function optionalAttributeTaskContext(requestBody) {
    const identity = optionalAttributeTaskIdentity();
    const manualAttributes = Object.fromEntries((Array.isArray(state.categorySchema) ? state.categorySchema : [])
      .filter((attr) => state.attributeSources[attr.attribute_id] === "manual")
      .map((attr) => [attr.attribute_id, typeof state.attributes[attr.attribute_id] === "string" ? state.attributes[attr.attribute_id] : ""])
      .sort(([left], [right]) => left.localeCompare(right)));
    const manualVariants = {};
    for (const item of state.selected || []) {
      const sku = item?.internal_sku;
      if (!sku) continue;
      const row = state.variationAttributes[sku] || {};
      const sources = state.variationAttributeSources[sku] || {};
      const values = Object.fromEntries(Object.keys(sources).filter((id) => sources[id] === "manual")
        .sort().map((id) => [id, typeof row[id] === "string" ? row[id] : ""]));
      if (Object.keys(values).length) manualVariants[sku] = values;
    }
    return { ...identity,
      evidence_preview_id: typeof requestBody?.evidence_preview_id === "string" ? requestBody.evidence_preview_id : "",
      evidence_mode: state.attributeEvidence.mode || "",
      evidence_selected_ids: Object.entries(state.attributeEvidence.selected || {})
        .filter(([, selected]) => selected).map(([id]) => id).sort(),
      manual_attributes: manualAttributes,
      manual_variant_attributes: manualVariants,
      selected_members: (state.selected || []).map((item) => item?.sale_identity || item?.internal_sku || "").filter(Boolean).sort(),
    };
  }

  function optionalAttributeTaskContextMatches(expected, actual) {
    return Boolean(expected && actual && JSON.stringify(expected) === JSON.stringify(actual));
  }

  function findOptionalAttributeTask() {
    const identity = optionalAttributeTaskIdentity();
    return readOptionalAttributeTasks().filter((task) => Object.entries(identity).every(([key, value]) => task.context[key] === value))
      .sort((left, right) => String(right.updated_at || "").localeCompare(String(left.updated_at || "")))[0] || null;
  }

  function updateOptionalAttributeTask(task, patch) {
    const next = { ...task, ...patch, updated_at: new Date().toISOString() };
    const key = saveOptionalAttributeTask(next);
    return key ? { ...next, key } : null;
  }

  function restoreOptionalTaskEvidenceContext(task) {
    const expectedPreview = task?.context?.evidence_preview_id;
    if (!expectedPreview) return true;
    const evidenceContext = attributeEvidenceContext();
    if (state.attributeEvidence.context === evidenceContext && state.attributeEvidence.status === "ready") {
      return state.attributeEvidence.previewId === expectedPreview;
    }
    const selectedIds = Array.isArray(task.context.evidence_selected_ids) ? task.context.evidence_selected_ids : [];
    state.attributeEvidence = { status: "ready", mode: task.context.evidence_mode || "text", context: evidenceContext,
      request: (state.attributeEvidence.request || 0) + 1, previewId: expectedPreview, claims: [], excludedCount: 0,
      selected: Object.fromEntries(selectedIds.map((id) => [id, true])), error: "",
      imageCount: 0, visualStatus: "text_only", visualReason: "", heroVersionId: task.context.hero_version_id || "" };
    return true;
  }

  function optionalTaskPendingMessage(error) {
    const message = typeof error?.message === "string" && error.message.trim()
      ? error.message.trim() : "暂时无法确认后台属性辅助任务状态。";
    return `${message}任务凭据已保留；可点击“查询任务进度”继续核对。`;
  }

  async function resumeOptionalAttributeTask(task, { manual = false } = {}) {
    if (!task || !task.request_key || !task.request_body || state.step !== 2) return false;
    cancelOptionalAttributePoll();
    const contextKey = optionalAiContext();
    const requestId = state.optionalAi.request + 1;
    state.optionalAi = { ...state.optionalAi, status: "loading", context: contextKey, request: requestId,
      attempted: true, taskId: task.task_id || "", taskStorageKey: task.key || "", taskTerminal: false, error: "" };
    state.attributeAnalysisBusy = true;
    syncAttributeAnalysisBusy();
    paintCategoryAttributes($("category-attributes"));
    paintSteps();
    const stillCurrent = () => requestId === state.optionalAi.request && state.step === 2
      && contextKey === optionalAiContext();
    const failPending = (error, updatedTask = task) => {
      if (!stillCurrent()) return false;
      const saved = updateOptionalAttributeTask(updatedTask, { status: "pending", error: error?.message || "" });
      state.optionalAi = { ...state.optionalAi, status: "pending", taskId: updatedTask.task_id || "",
        taskStorageKey: saved?.key || updatedTask.key || "", taskTerminal: false,
        error: optionalTaskPendingMessage(error) };
      state.attributeAnalysisBusy = false;
      syncAttributeAnalysisBusy(); paintCategoryAttributes($("category-attributes")); paintSteps();
      return false;
    };
    let currentTask = task;
    try {
      const taskIdentity = optionalAttributeTaskIdentity();
      if (!Object.entries(taskIdentity).every(([key, value]) => task.context[key] === value)) {
        throw Object.assign(new Error("当前账号、商品、版本、类目或主图已变化；旧任务不会回填。"), { taskContextMismatch: true });
      }
      if (task.context.evidence_preview_id) {
        if (!restoreOptionalTaskEvidenceContext(task)) {
          throw Object.assign(new Error("当前属性证据预览已变化；旧结果不会回填。"), { taskContextMismatch: true });
        }
      }
      const actualContext = optionalAttributeTaskContext(task.request_body);
      if (!optionalAttributeTaskContextMatches(task.context, actualContext)) {
        throw Object.assign(new Error("提交任务后填写值或证据选择已变化；旧结果不会覆盖当前内容。"), { taskContextMismatch: true });
      }
      if (!currentTask.task_id) {
        const stored = updateOptionalAttributeTask(currentTask, { status: "submitting", error: "" });
        currentTask = { ...currentTask, ...stored };
        const payload = await apiFetch(CHANNEL_API.optionalAttributeTasks(), { method: "POST",
          body: { ...currentTask.request_body, request_key: currentTask.request_key }, idempotency: currentTask.request_key });
        if (!stillCurrent()) return false;
        const accepted = requireObject(payload, "属性辅助任务");
        if (!isOpaqueToken(accepted.task_id) || accepted.source_revision_id !== currentTask.context.source_revision_id) {
          throw new Error("属性辅助任务响应与当前商品版本不匹配；可使用同一请求恢复任务。");
        }
        currentTask = updateOptionalAttributeTask(currentTask, { task_id: accepted.task_id,
          status: accepted.status === "running" ? "running" : "pending", deadline_at: accepted.deadline_at || "", error: "" });
        if (!currentTask) throw Object.assign(new Error("浏览器会话存储不可用，任务进度无法安全恢复。"), { taskPending: true });
        state.optionalAi.taskId = currentTask.task_id;
        state.optionalAi.taskStorageKey = currentTask.key;
        schedulePublishRecovery(true);
        syncAttributeAnalysisBusy();
      }
      const delays = [500, 1000, 2000, 4000, 8000, 12000];
      const deadline = Date.parse(currentTask.deadline_at || "") || (Date.now() + 180000);
      const endAt = Math.min(deadline, Date.now() + 180000);
      let pollIndex = 0;
      while (pollIndex < 20 && (pollIndex === 0 || Date.now() < endAt)) {
        if (!stillCurrent()) return false;
        const shouldContinue = await new Promise((resolve) => {
          optionalAttributePollResolve = resolve;
          optionalAttributePollTimer = setTimeout(() => {
            optionalAttributePollTimer = null;
            optionalAttributePollResolve = null;
            resolve(true);
          }, pollIndex === 0 && (currentTask.status === "succeeded" || Date.now() >= endAt)
            ? 0 : delays[Math.min(pollIndex, delays.length - 1)]);
        });
        if (!shouldContinue || !stillCurrent()) return false;
        const payload = await apiFetch(CHANNEL_API.optionalAttributeTask(currentTask.task_id,
          currentTask.context.channel_account_key));
        if (!stillCurrent()) return false;
        const status = requireObject(payload, "属性辅助任务状态");
        if (status.task_id !== currentTask.task_id || status.source_revision_id !== currentTask.context.source_revision_id) {
          throw new Error("属性辅助任务状态与当前商品版本不匹配。请手动核对后再重新分析。");
        }
        if (["pending", "running"].includes(status.status)) {
          currentTask = updateOptionalAttributeTask(currentTask, { status: status.status,
            deadline_at: status.deadline_at || currentTask.deadline_at || "", error: "" });
          if (!currentTask) throw Object.assign(new Error("浏览器会话存储不可用，任务进度无法安全恢复。"), { taskPending: true });
          pollIndex += 1;
          continue;
        }
        if (["failed", "interrupted"].includes(status.status)) {
          const rawCode = status.error?.code || status.error?.reason || status.status;
          const code = typeof rawCode === "string" && /^[A-Za-z0-9_.-]{1,80}$/.test(rawCode) ? rawCode : "状态未知";
          const message = `属性辅助任务${status.status === "interrupted" ? "已中断" : "失败"}（${code}）；当前填写内容已保留，可手动重新分析。`;
          updateOptionalAttributeTask(currentTask, { status: status.status, error: message });
          if (!stillCurrent()) return false;
          state.optionalAi = { ...state.optionalAi, status: "error", taskId: currentTask.task_id,
            taskStorageKey: currentTask.key, taskTerminal: true, error: message };
          state.attributeAnalysisBusy = false;
          syncAttributeAnalysisBusy(); paintCategoryAttributes($("category-attributes")); paintSteps();
          return false;
        }
        if (status.status !== "succeeded" || !status.result || typeof status.result !== "object") {
          throw new Error("属性辅助任务返回了无法识别的状态；任务仍保留，可手动查询。");
        }
        const finalContext = optionalAttributeTaskContext(currentTask.request_body);
        const returnedHeroVersion = typeof status.hero_version_id === "string" ? status.hero_version_id : "";
        if (!optionalAttributeTaskContextMatches(currentTask.context, finalContext)
            || returnedHeroVersion !== currentTask.context.hero_version_id) {
          throw Object.assign(new Error("账号、商品、版本、类目、主图、证据选择或人工填写值已变化；旧结果未回填。"), { taskContextMismatch: true });
        }
        updateOptionalAttributeTask(currentTask, { status: "succeeded", error: "" });
        state.optionalAi.taskResult = status.result;
        return status.result;
      }
      throw Object.assign(new Error("后台属性辅助仍在处理中；可稍后点击“查询任务进度”。"), { taskPending: true });
    } catch (error) {
      if (error?.taskContextMismatch) {
        if (!stillCurrent()) return false;
        const saved = updateOptionalAttributeTask(currentTask, { status: "blocked_context", error: error.message });
        state.optionalAi = { ...state.optionalAi, status: "error", taskId: currentTask.task_id || "",
          taskStorageKey: saved?.key || currentTask.key || "", taskTerminal: true, error: error.message };
        state.attributeAnalysisBusy = false;
        syncAttributeAnalysisBusy(); paintCategoryAttributes($("category-attributes")); paintSteps();
        return false;
      }
      return failPending(error, currentTask);
    }
  }

  async function applyResumedOptionalAttributeTask(task, options = {}) {
    const result = await resumeOptionalAttributeTask(task, options);
    return result && typeof result === "object" ? result : false;
  }

  function paintAttributeEvidence(host) {
    const research = state.attributeEvidence;
    const inCurrentContext = research.context === attributeEvidenceContext();
    if (!inCurrentContext || research.mode === "vision" || (!isEvidenceAttributeResearch() && !["loading", "error"].includes(research.status))) return;
    const boundVision = research.mode === "bound_vision";
    const box = el("section", { class: "attribute-evidence-preview", "aria-label": boundVision ? "文本与绑定主图属性证据预览" : "文本属性证据预览" });
    box.append(el("p", { class: "attributes-group-title", text: boundVision ? "文本＋主图辅助证据预览" : "文本属性证据预览（不分析图片）" }));
    if (research.status === "loading") {
      box.append(el("p", { class: "state-line muted", role: "status", "aria-live": "polite", text: "正在准备证据…" }));
    } else if (research.status === "error") {
      box.append(el("p", { class: "state-line error", role: "status", text: research.error || "证据准备失败，可手动填写或重试。" }));
      box.append(button("重新准备证据", "button-ghost", () => { void requestAttributeEvidencePreview({ retry: true }); }));
    } else {
      if (boundVision) {
        const visualFallback = {
          no_visual_candidates: "当前属性已有资料依据，或无需图片识别；本次使用商品资料辅助。",
          hero_binding_missing: "主图绑定信息不完整，本次使用商品资料辅助。",
          text_profile: "当前模式不使用图片，已改用商品资料辅助。",
        }[research.visualReason];
        const imageSummary = research.visualStatus === "ready" && research.imageCount > 0
          ? `已绑定 ${research.imageCount} 张主图，将用于本次辅助。`
          : visualFallback || "绑定主图当前不可用于辅助，已改用商品资料辅助。";
        box.append(el("p", { class: "state-line muted", role: "status", text: imageSummary }));
      } else if (research.mode === "text") {
        box.append(el("p", { class: "state-line muted", role: "status", text: "本次仅使用文本资料辅助，未使用主图。" }));
      }
      box.append(el("p", { class: "state-line muted", role: "status", text: "可勾选商品属性证据" }));
      box.append(el("p", { class: "hint muted", text: "勾选表示你确认该属性信息准确，并同意仅用于本次辅助填写。" }));
      const claims = Array.isArray(research.claims) ? research.claims : [];
      if (claims.length) {
        for (const claim of claims) {
          if (!claim || typeof claim.evidence_id !== "string") continue;
          const id = claim.evidence_id;
          const label = claim.attribute_id === "GENDER" ? "性别 GENDER" : attributeShortLabel(claim.attribute_id);
          const text = `${label || "属性"}：${claim.value || ""}（来自原始描述）`;
          const checkbox = el("input", { type: "checkbox", checked: research.selected[id] === true,
            "aria-label": `确认以下信息准确并同意用于本次辅助填写：${text}` });
          checkbox.addEventListener("change", () => { research.selected[id] = checkbox.checked; });
          box.append(el("label", { class: "attribute-evidence-claim" }, [checkbox, el("span", { text })]));
        }
        box.append(button("确认并辅助填写", "button-primary", () => {
          void startOptionalAttributeAnalysis({ manual: true, approvedEvidenceIds: Object.keys(research.selected).filter((id) => research.selected[id]) });
        }));
      } else {
        box.append(el("p", { class: "state-line muted", text: boundVision
          ? (research.imageCount > 0
            ? "暂无可勾选的原始描述短证据；仍可使用商品资料与主图辅助，或手动填写。"
            : "暂无可勾选的原始描述短证据；可使用商品资料辅助，或手动填写。")
          : "无可用文本证据，可仅使用商品资料生成辅助建议，或手动填写。" }));
      }
      const sourceOnlyLabel = boundVision
        ? (research.imageCount > 0 ? "不选原始描述短证据，仅用商品资料与主图" : "不选原始描述短证据，仅用商品资料")
        : "仅使用商品资料";
      box.append(button(sourceOnlyLabel, "button-ghost",
        () => { void startOptionalAttributeAnalysis({ manual: true, approvedEvidenceIds: [] }); }));
    }
    host.append(box);
  }

  //: 一个商品级属性的输入控件（官方值域存在 → 只能选官方值；无值域 → 自由文本）。
  //: 标签 = 中文语义 + 官方 ID + 必填/可选；输入下方显示确定性的填充来源。
  function productInputFor(attr) {
    const id = attr.attribute_id;
    const current = state.attributes[id] || "";
    const labelText = isParisTarget()
      ? `${parisAttributeName(attr)}${typeof attr.required === "boolean" ? ` · ${parisAttributeRequirementText(attr)}` : ""}`
      : attributeLabelText(attr);
    const label = el("label", { class: "field-label", for: `attr-${id}`, text: labelText });
    const domain = variationValueKind(attr) === "official" ? attr.domain : null;
    let input;
    let domainPicker = null;
    const editableText = attributeUsesEditableText(attr);
    if (isParisTarget() && domain && domain.length > 500 && !editableText) {
      const currentLabel = current ? parisAttributeValueLabel(attr, current) : "";
      input = el("input", { type: "search", id: `attr-${id}`, value: currentLabel,
        autocomplete: "off", "aria-label": `${parisAttributeName(attr)} 官方选项搜索` });
      domainPicker = el("div", { class: "paris-domain-picker" }, [input]);
      const results = el("div", { class: "paris-domain-results", role: "listbox",
        "aria-label": `${parisAttributeName(attr)} 官方选项` });
      const paintMatches = () => {
        clearNode(results);
        const matches = searchParisAttributeValues(attr, input.value, 25);
        if (!matches.length) {
          results.append(el("p", { class: "hint muted", text: "没有匹配的官方选项，请更换搜索词。" }));
          return;
        }
        for (const match of matches) {
          const option = button(match.label, "button button-ghost paris-domain-option", () => {
            state.attributes[id] = match.value_id;
            state.attributeSources[id] = "manual";
            state.optionalAi.reviewRequiredAttributes = (state.optionalAi.reviewRequiredAttributes || []).filter((item) => item !== id);
            paintCategoryAttributes($("category-attributes"));
          }, { role: "option", "aria-selected": String(match.value_id === current) });
          results.append(option);
        }
      };
      input.addEventListener("input", paintMatches);
      input.addEventListener("focus", paintMatches);
      domainPicker.append(results);
    } else if (domain && domain.length > 0 && !editableText) {
      input = el("select", { id: `attr-${id}`, "data-attr": id }, [
        el("option", { value: "", text: "— 请选择 —" }),
        ...domain.map((d) => el("option", { value: d, text: isParisTarget() ? parisAttributeValueLabel(attr, d) : d })),
      ]);
      input.value = current;
    } else {
      input = el("input", { type: "text", id: `attr-${id}`, value: current, "data-attr": id,
        autocomplete: "off", maxlength: attributeTextMaxLength(attr),
        ...(domain && domain.length ? { list: `attr-domain-${id}` } : {}) });
    }
    const source = el("p", { class: "attr-source" + (state.attributeSources[id] === "manual" ? " attr-source-manual" : ""),
      id: `attr-source-${id}`, text: attributeSourceText(id) });
    if (state.packagingId && ["SALE_FORMAT", "UNITS_PER_PACK"].includes(id)) {
      input.disabled = true;
      input.setAttribute("aria-label", `${attributeLabelText(attr)}：包装固定值 ${current}`);
    }
    const unfilled = optionalUnfilledReason(id);
    if (unfilled) input.setAttribute("aria-describedby", `attr-unfilled-${id}`);
    const unfilledNode = el("p", { class: "attr-unfilled", id: `attr-unfilled-${id}`, text: unfilled });
    const onUserEdit = () => {
      state.attributes[id] = input.value;
      // 用户显式编辑（包括手动清空）→ 人工值，从自动集合移除；重新映射不得覆盖。
      state.attributeSources[id] = "manual";
      state.optionalAi.reviewRequiredAttributes = (state.optionalAi.reviewRequiredAttributes || []).filter((item) => item !== id);
      source.textContent = attributeSourceText(id);
      source.className = "attr-source attr-source-manual";
      state.autoAttributes.delete(id);
      if (state.optionalAi.unfilled) delete state.optionalAi.unfilled[id];
      unfilledNode.textContent = "";
      unfilledNode.hidden = true;
      input.removeAttribute("aria-describedby");
      const group = input.closest(".field-group");
      if (group) group.classList.remove("has-unfilled");
      const summary = $("category-attributes")?.querySelector(".optional-ai-status-text");
      if (summary && state.optionalAi.status === "success") summary.textContent = optionalAiSummaryText();
      // MODEL 显式清空 = 与“从未填写（自动默认）”不同的显式语义，需传给后端。
      if (attributeSemantic(id) === "model") {
        state.modelCleared = input.value.trim() === "";
      }
      if (id === "SIZE_GRID_ID" || id === "GENDER") {
        sizeGridRequest++;
        if (state.sizeGrids.status === "loading") {
          state.sizeGrids.status = "idle";
          const queryButton = document.querySelector("[data-grid-query]");
          if (queryButton) { queryButton.disabled = false; queryButton.textContent = "查询尺码表"; }
        }
        paintVariationPanel();
      }
      source.textContent = attributeSourceText(id);
      source.className = "attr-source attr-source-manual";
    };
    if (!domainPicker) {
      input.addEventListener("input", onUserEdit);
      input.addEventListener("change", onUserEdit);
    }
    unfilledNode.hidden = !unfilled;
    const nodes = [label, domainPicker || input];
    if (attr.value_type === "number_unit" && Array.isArray(attr.allowed_units) && attr.allowed_units.length) {
      const defaultUnit = typeof attr.default_unit === "string" && attr.default_unit.trim()
        ? `（默认 ${attr.default_unit.trim()}）` : "";
      nodes.push(el("small", { class: "hint muted", text: `单位：${attr.allowed_units.join("、")}${defaultUnit}` }));
    }
    if (domain && domain.length && editableText) {
      nodes.push(el("datalist", { id: `attr-domain-${id}` }, domain.map((value) => el("option", { value }))));
    }
    if (editableText && domain?.length) nodes.push(el("small", { class: "hint muted", text: "可选建议值，也可直接输入" }));
    nodes.push(source, unfilledNode);
    return nodes;
  }

  function fixedCategoryAudienceNotice(schema) {
    const values = [...new Set((Array.isArray(schema) ? schema : [])
      .filter((attr) => attr && attr.read_only === true && ["GENDER", "AGE_GROUP"].includes(attr.attribute_id)
        && Array.isArray(attr.domain) && attr.domain.length === 1 && typeof attr.domain[0] === "string")
      .map((attr) => attr.domain[0].trim()).filter(Boolean))];
    if (!values.length) return "";
    return `该类目固定适用人群：${values.join("、")}。若与商品不符，请重新选择类目；AI 不能修改此项。`;
  }

  //: 商品级属性区：必填优先分组，可选属性折叠（含已填值默认展开）；
  //: 变体属性区（#plan-variation-block）单独绘制。保留既有 attributes-grid /
  //: field-group / field-label / attr-<id> DOM hooks。
  function paintCategoryAttributes(host) {
    syncAttributeAnalysisBusy();
    clearNode(host);
    paintParisDescriptionMapping();
    const title = el("h4", { class: "block-subtitle", text: isParisTarget()
      ? `Paris 商品属性：${state.category ? state.category.name || "已选家族" : ""}`
      : `类目属性：${state.category ? state.category.category_id : ""}` });
    host.append(title);
    if (isParisTarget() && state.category
        && state.loadedCategoryId !== state.category.category_id) {
      host.append(el("p", { class: "state-line muted", role: "status",
        text: state.schemaLoadingFor === state.category.category_id
          ? "正在读取该商品家族的官方商品属性…"
          : "官方商品属性尚未载入成功。" }));
      if (state.schemaLoadingFor !== state.category.category_id) {
        host.append(button("重试读取商品属性", "button button-ghost",
          () => { void selectCategory(state.category, { skipParisFamily: true }); }));
      }
      paintParisVariantAttributes();
      return;
    }
    const aiStatus = el("div", { class: "optional-ai-status", role: "status", "aria-live": "polite" });
    const aiText = state.optionalAi.status === "pending" ? (state.optionalAi.error || "属性辅助任务仍在后台；可查询进度。") : "";
    const aiStatusText = state.optionalAi.status === "pending" ? aiText : state.optionalAi.status === "loading" ? (isEvidenceAttributeResearch()
      ? (state.attributeEvidence.mode === "bound_vision"
          && state.attributeEvidence.visualStatus === "ready" && state.attributeEvidence.imageCount > 0
        ? "正在依据已确认的商品资料和绑定主图生成属性建议，请等待"
        : "正在依据已确认的商品资料生成文本属性建议，请等待")
      : "正在分析商品图片并填充可选属性，请等待")
      : state.attributeEvidence.status === "loading" ? (state.attributeEvidence.mode === "bound_vision"
        ? "正在准备商品资料与绑定主图辅助，请等待"
        : "正在准备文本属性辅助，请等待")
      : state.optionalAi.status === "success" ? optionalAiSummaryText()
      : state.optionalAi.status === "error" ? (state.optionalAi.error || "属性辅助失败，可手动填写或重试。")
      : hasCurrentCategoryPublishedSource()
        ? "已复用匹配包装和类目的历史发布资料，请核对；需要补充时可手动使用 AI。"
      : isEvidenceAttributeResearch() ? "正在准备属性辅助，也可直接手动填写。"
      : "属性辅助建议仅供参考，也可手动填写。";
    aiStatus.append(el("span", { class: "optional-ai-status-text", text: aiStatusText || aiText }));
    if (state.optionalAi.status === "pending") {
      aiStatus.append(button("查询任务进度", "button-ghost optional-ai-retry",
        () => startOptionalAttributeAnalysis({ resumeTask: true })));
    }
    if (state.optionalAi.status === "error" || state.optionalAi.status === "success") {
      const retryLabel = state.optionalAi.taskTerminal ? "重新分析" : isEvidenceAttributeResearch()
        ? (state.attributeEvidence.mode === "text" ? "仅用商品资料重试" : `${evidenceAssistanceLabel()}重试`)
        : "重试";
      aiStatus.append(button(retryLabel, "button-ghost optional-ai-retry",
        () => startOptionalAttributeAnalysis({ manual: true })));
    }
    host.append(aiStatus);
    const fixedAudience = fixedCategoryAudienceNotice(state.categorySchema);
    if (fixedAudience) host.append(el("p", { class: "hint muted category-fixed-audience", role: "note", text: fixedAudience }));
    paintAttributeEvidence(host);
    if (state.packagingId && !isParisTarget()) {
      host.append(el("p", { class: "hint", text: `销售包装固定发布属性：SALE_FORMAT = Pack，UNITS_PER_PACK = ${state.packagingUnits}。发布时由系统按实时类目 schema 校验允许值。` }));
    }
    const productSchema = isParisTarget() ? state.parisProductSchema : state.categorySchema;
    if (!Array.isArray(productSchema) || productSchema.length === 0) {
      host.append(el("p", { class: "state-line muted", text: "该类目无额外属性要求。" }));
      if (!isParisTarget()) host.append(renderSizeGridBlock());
    } else {
      const gridAttrs = productGridAttrs().filter(attr => attr.attribute_id !== "SIZE_GRID_ID");
      if (!isParisTarget()) host.append(renderSizeGridBlock());
      if (gridAttrs.length === 0) {
        host.append(el("p", { class: "state-line muted", text: "所选属性已全部作为变体维度（按 SKU 填写），无单独商品级属性。" }));
      } else {
        const cell = (attr) => el("div", { class: "field-group" + (optionalUnfilledReason(attr.attribute_id) ? " has-unfilled" : "") }, productInputFor(attr));
        const textResearch = isEvidenceAttributeResearch();
        const required = gridAttrs.filter((attr) => attributeRequirement(attr) === "required"
          || (attr.attribute_id === "SIZE_GRID_ID" && state.sizeGrids.required));
        const conditional = gridAttrs.filter((attr) => attributeRequirement(attr) === "conditional"
          && required.indexOf(attr) === -1);
        const optional = gridAttrs.filter((attr) => required.indexOf(attr) === -1
          && conditional.indexOf(attr) === -1);
        const unknown = isParisTarget() ? optional.filter((attr) => typeof attr.required !== "boolean") : [];
        const optionalKnown = optional.filter((attr) => !unknown.includes(attr));
        if (required.length > 0) {
          host.append(el("p", { class: "attributes-group-title", text: "必填属性（优先填写）" }));
          host.append(el("div", { class: "attributes-grid" }, required.map(cell)));
        }
        if (conditional.length > 0) {
          host.append(el("p", { class: "attributes-group-title conditional-title", text: "条件必填（满足发布条件后必须填写）" }));
          host.append(el("div", { class: "attributes-grid" }, conditional.map(cell)));
        }
        if (unknown.length > 0) {
          host.append(el("p", { class: "attributes-group-title conditional-title", role: "note",
            text: `官方未标明 ${unknown.length} 项商品属性的必填规则；请整体核对这些字段是否适用于商品。` }));
          host.append(el("div", { class: "attributes-grid" }, unknown.map(cell)));
        }
        if (optionalKnown.length > 0) {
          const details = el("details", { class: "attributes-optional" });
          // Optional attributes stay collapsed; the summary shows completion counts.
          const filled = optionalKnown.filter((attr) => (state.attributes[attr.attribute_id] || "").trim()).length;
          details.append(el("summary", { class: "attributes-optional-summary",
            text: `可选属性（已填 ${filled}/${optionalKnown.length}）` }));
          details.append(el("div", { class: "attributes-grid" }, optionalKnown.map(cell)));
          host.append(details);
        }
        host.append(el("p", { class: "hint muted", text: "属性来源：商品库/默认品牌/商品编码/SKU 编码 为确定性预填；"
          + "“人工修改”表示你已显式确认该值（包括手动清空）；“待补充”表示缺少可映射的商品事实或值不在官方值域，请手动填写。" }));
      }
    }
    paintVariationPanel();
  }

  function optionalAiContext() {
    return optionalAttributesContext({
      channelAccountKey: state.targetAccountKey || (state.planView && state.planView.channel_account_key) || "",
      productKey: state.targetProductKey || (state.planView && state.planView.product_key) || "",
      sourceRevisionId: state.targetRevision || (state.planView && state.planView.source_revision_id) || "",
      categoryId: state.category && state.category.category_id,
      parisCategoryId: isParisTarget() ? state.parisClassification?.category_id : undefined,
      heroVersionId: state.heroRef,
    });
  }

  function invalidateOptionalAi() {
    if (typeof cancelOptionalAttributePoll === "function") cancelOptionalAttributePoll();
    state.attributeAnalysisBusy = false;
    state.optionalAi = { status: "idle", context: "", request: state.optionalAi.request + 1,
      attempted: false, autoAttemptContext: "", error: "", reviewRequiredAttributes: [],
      reviewRequiredVariantAttributes: {}, defaultedVariantAttributes: {}, promptRevision: "", unappliedVariant: [] };
    state.attributeEvidence = { status: "idle", mode: "", context: "", request: state.attributeEvidence.request + 1,
      previewId: "", claims: [], excludedCount: 0, selected: {}, error: "" };
    syncAttributeAnalysisBusy();
  }

  function suspendOptionalAi() {
    if (typeof cancelOptionalAttributePoll === "function") cancelOptionalAttributePoll();
    const previous = state.optionalAi;
    const wasInterrupted = previous.status === "loading"
      || (state.attributeEvidence.status === "loading" && previous.autoAttemptContext === optionalAiContext());
    state.optionalAi = { ...previous, status: wasInterrupted && previous.taskId ? "pending" : wasInterrupted ? "error" : previous.status,
      context: previous.context || "", request: previous.request + 1,
      attempted: Boolean(previous.attempted || wasInterrupted), autoAttemptContext: previous.autoAttemptContext || "",
      error: wasInterrupted ? previous.taskId ? "已暂停查询；任务仍保留，可返回后查询进度。" : "辅助请求已中断，可手动重试。" : previous.error || "" };
    state.attributeAnalysisBusy = false;
    if (state.attributeEvidence.status === "loading") {
      state.attributeEvidence = { status: "idle", mode: "", context: "", request: state.attributeEvidence.request + 1,
        previewId: "", claims: [], excludedCount: 0, selected: {}, error: "" };
    }
    syncAttributeAnalysisBusy();
  }

  async function requestAttributeEvidencePreview({ retry = false } = {}) {
    if (state.step !== 2 || !caps.canWrite || !state.category || !state.targetProductKey || !state.targetAccountKey || !state.targetRevision) return false;
    const context = attributeEvidenceContext();
    const current = state.attributeEvidence;
    if (current.context === context && current.status === "loading") return false;
    if (!retry && current.context === context && current.status !== "idle" && current.status !== "error") return true;
    const requestId = current.request + 1;
    state.attributeEvidence = { status: "loading", mode: "", context, request: requestId,
      previewId: "", claims: [], excludedCount: 0, selected: {}, error: "" };
    paintCategoryAttributes($("category-attributes"));
    try {
      const payload = await apiFetch(CHANNEL_API.attributeEvidencePreview(), { method: "POST", body: {
        channel_account_key: state.targetAccountKey,
        product_key: state.targetProductKey,
        source_revision_id: state.targetRevision,
        category_id: state.category.category_id,
        hero_version_id: state.heroRef || null,
      } });
      if (requestId !== state.attributeEvidence.request) return false;
      if (context !== attributeEvidenceContext() || state.step !== 2) {
        state.attributeEvidence = { status: "idle", mode: "", context: "", request: requestId + 1,
          previewId: "", claims: [], excludedCount: 0, selected: {}, error: "" };
        state.attributeAnalysisBusy = false;
        syncAttributeAnalysisBusy();
        return false;
      }
      const data = requireObject(payload, "属性证据预览");
      if (data.source_revision_id !== state.targetRevision || !["text", "vision", "bound_vision"].includes(data.mode)) {
        throw new Error("商品版本或证据模式已变化，请刷新后重试。");
      }
      if (["text", "bound_vision"].includes(data.mode)
          && (typeof data.evidence_preview_id !== "string" || !data.evidence_preview_id.trim())) {
        throw new Error("证据预览已失效，请重试或手动填写。");
      }
      if (data.mode === "bound_vision") {
        if (!Number.isInteger(data.image_count) || data.image_count < 0
            || !["ready", "text_only"].includes(data.visual_status)
            || (data.visual_status === "ready" && data.image_count === 0)
            || (data.hero_version_id !== null && typeof data.hero_version_id !== "string")
            || (state.heroRef && data.hero_version_id !== state.heroRef)) {
          throw new Error("主图版本或图像状态已变化，请重新准备证据。");
        }
      }
      state.attributeEvidence = { status: "ready", mode: data.mode, context, request: requestId,
        previewId: typeof data.evidence_preview_id === "string" ? data.evidence_preview_id : "",
        claims: Array.isArray(data.claims) ? data.claims.filter((claim) => claim && typeof claim.evidence_id === "string"
          && typeof claim.attribute_id === "string" && typeof claim.value === "string") : [],
        excludedCount: Number.isInteger(data.excluded_count) ? data.excluded_count : 0, selected: {}, error: "",
        imageCount: data.mode === "bound_vision" ? data.image_count : 0,
        visualStatus: data.mode === "bound_vision" ? data.visual_status : "text_only",
        visualReason: data.mode === "bound_vision" && typeof data.visual_reason === "string" ? data.visual_reason : "",
        heroVersionId: typeof data.hero_version_id === "string" ? data.hero_version_id : "" };
      syncAttributeAnalysisBusy();
      paintCategoryAttributes($("category-attributes"));
      return true;
    } catch (err) {
      if (requestId !== state.attributeEvidence.request) return false;
      if (context !== attributeEvidenceContext() || state.step !== 2) {
        state.attributeEvidence = { status: "idle", mode: "", context: "", request: requestId + 1,
          previewId: "", claims: [], excludedCount: 0, selected: {}, error: "" };
        state.attributeAnalysisBusy = false;
        syncAttributeAnalysisBusy();
        return false;
      }
      state.attributeEvidence = { status: "error", mode: "", context, request: requestId,
        previewId: "", claims: [], excludedCount: 0, selected: {}, error: err && err.message ? err.message : "证据准备失败，可手动填写或重试。" };
      syncAttributeAnalysisBusy();
      paintCategoryAttributes($("category-attributes"));
      return false;
    }
  }

  function applyVariantAiSuggestions() {
    const defaultedVariantAttributes = state.optionalAi.defaultedVariantAttributes || {};
    state.optionalAi.unfilledVariant = state.optionalAi.unfilledVariant || {};
    const selected = state.selected.length ? state.selected : state.options.filter((o) => {
      const node = [...document.querySelectorAll(".member-check")].find((item) => item.value === o.internal_sku);
      return node ? node.checked : true;
    });
    // Show a dimension when any selected SKU has a valid suggestion. Missing
    // per-SKU values remain visible with their reason and can be entered manually.
    // An explicit deselection in this context remains authoritative.
    const excluded = state.variantDimensionChoices?.context === optionalAiContext()
      ? state.variantDimensionChoices.excluded : [];
    for (const attr of state.categorySchema) {
      const id = attr.attribute_id;
      if (!variationCapableAttrs([attr], isUserProduct()).length || attr.read_only || state.variationDims.includes(id)
          || excluded.includes(id) || state.attributeSources[id] === "manual"
          || (state.attributes[id] || "").trim() || !selected.length) continue;
      if (selected.some((item) => {
        const value = state.optionalAi.variantAttributes?.[item.variant_key]?.[id];
        return typeof value === "string" && value.trim()
          && (attributeAllowsCustom(attr) || !attr.domain?.length || matchDomainValue(attr.domain, value));
      })) state.variationDims.push(id);
    }
    const result = mergeVariantAttributes({ schema: state.categorySchema, dims: state.variationDims,
      selected, existing: state.variationAttributes, sources: state.variationAttributeSources,
      suggestions: state.optionalAi.variantAttributes || {}, userProduct: isUserProduct(), defaultedVariantAttributes,
      parisOfficialColorIds: isParisTarget() ? state.categorySchema.filter(isParisOfficialColorAttribute)
        .map((attr) => attr.attribute_id) : [] });
    state.variationAttributes = result.values;
    state.variationAttributeSources = result.sources;
    state.optionalAi.unappliedVariant = unappliedVariantSuggestions({ schema: state.categorySchema,
      dims: state.variationDims, selected, options: state.options,
      suggestions: state.optionalAi.variantAttributes || {}, userProduct: isUserProduct() });
    for (const [key, row] of Object.entries(result.unfilled || {})) {
      state.optionalAi.unfilledVariant[key] = Object.assign({}, state.optionalAi.unfilledVariant[key], row);
    }
    if (state.step === 2 && state.categorySchema.length) paintVariationPanel();
    return { count: result.filled.length, applied: result.filled };
  }

  async function requestOptionalAttributes({ manual = false, resumeTask = false, approvedEvidenceIds = [] } = {}) {
    if (isParisTarget() && (!state.parisClassification?.category_id || state.parisVariantStatus !== "success"
        || state.loadedCategoryId !== state.category?.category_id)) return;
    if (state.step !== 2) return false;
    if (!caps.canWrite || !state.category || !state.targetProductKey || !state.targetAccountKey) return false;
    if (state.optionalAi.status === "loading" || state.attributeAnalysisBusy
        || state.attributeEvidence.status === "loading") return false;
    const taskRuntimeAvailable = typeof findOptionalAttributeTask === "function"
      && typeof applyResumedOptionalAttributeTask === "function"
      && typeof optionalAttributeTaskIdentity === "function";
    const savedTask = taskRuntimeAvailable ? findOptionalAttributeTask() : null;
    if (savedTask && state.optionalAi.status === "pending" && !manual && !resumeTask) return false;
    const resumeExistingTask = Boolean(savedTask && !manual
      && ["submitting", "pending", "running", "succeeded"].includes(savedTask.status));
    if (savedTask && !manual && ["failed", "interrupted", "blocked_context"].includes(savedTask.status)) {
      state.optionalAi = { ...state.optionalAi, status: "error", attempted: true, taskId: savedTask.task_id || "",
        taskStorageKey: savedTask.key || "", taskTerminal: true,
        error: savedTask.error || ("属性辅助任务" + (savedTask.status === "interrupted" ? "已中断" : "失败") + "；可手动重新分析。") };
      paintCategoryAttributes($("category-attributes"));
      return false;
    }
    if (!manual && !resumeExistingTask && hasCurrentCategoryPublishedSource()) return false;
    if (!manual && !resumeExistingTask && publishRecoveryBlocksAutomaticAi(state)) return false;
    if (!Array.isArray(state.categorySchema) || state.categorySchema.length === 0) return false;
    const context = optionalAiContext();
    if (!manual && !resumeExistingTask && state.optionalAi.autoAttemptContext === context) return false;
    if (!manual && !resumeExistingTask) state.optionalAi.autoAttemptContext = context;
    const evidenceContext = attributeEvidenceContext();
    if (!resumeExistingTask && (state.attributeEvidence.context !== evidenceContext || state.attributeEvidence.status === "idle"
        || state.attributeEvidence.status === "error")) {
      state.attributeAnalysisBusy = true;
      syncAttributeAnalysisBusy();
      if (!await requestAttributeEvidencePreview()) {
        state.attributeAnalysisBusy = false;
        syncAttributeAnalysisBusy();
        return false;
      }
      if (state.step !== 2 || context !== optionalAiContext() || state.optionalAi.status === "loading"
          || (!manual && state.optionalAi.autoAttemptContext !== context)) {
        state.attributeAnalysisBusy = false;
        syncAttributeAnalysisBusy();
        return false;
      }
    }
    if (state.attributeEvidence.status === "loading") {
      state.attributeAnalysisBusy = false;
      syncAttributeAnalysisBusy();
      return false;
    }
    const textResearch = !resumeExistingTask && isEvidenceAttributeResearch();
    if (!resumeExistingTask && textResearch && (state.attributeEvidence.status !== "ready" || !state.attributeEvidence.previewId
        || state.attributeEvidence.context !== evidenceContext)) {
      state.attributeAnalysisBusy = false;
      syncAttributeAnalysisBusy();
      return false;
    }
    if (!manual && !resumeExistingTask && state.optionalAi.attempted) {
      state.attributeAnalysisBusy = false;
      syncAttributeAnalysisBusy();
      return false;
    }
    const variantEligibleSet = new Set(variationCapableAttrs(state.categorySchema, isUserProduct()));
    const eligible = (Array.isArray(state.categorySchema) ? state.categorySchema : [])
      .filter((attr) => attr.read_only !== true && attr.attribute_id !== "BRAND" && !variantEligibleSet.has(attr));
    const variantEligible = (Array.isArray(state.categorySchema) ? state.categorySchema : [])
      .filter((attr) => variantEligibleSet.has(attr));
    if (!resumeExistingTask && !textResearch && ((eligible.length === 0 && variantEligible.length === 0)
        || (variantEligible.length === 0 && eligible.every((attr) => {
      const value = state.attributes[attr.attribute_id];
      return (typeof value === "string" && value.trim()) || state.attributeSources[attr.attribute_id] === "manual";
    })))) {
      state.optionalAi = { status: "success", context: optionalAiContext(), request: state.optionalAi.request,
        attempted: true, error: "", filled: 0,
        defaultedVariantAttributes: state.optionalAi.defaultedVariantAttributes || {} };
      state.attributeAnalysisBusy = false;
      syncAttributeAnalysisBusy();
      paintCategoryAttributes($("category-attributes"));
      return false;
    }
    if (!state.targetRevision) {
      state.attributeAnalysisBusy = false;
      syncAttributeAnalysisBusy();
      return false;
    }
    state.optionalAi = { ...state.optionalAi, status: "loading", context, request: state.optionalAi.request + 1, attempted: true,
      autoAttemptContext: state.optionalAi.autoAttemptContext || "", error: "" };
    let requestId = state.optionalAi.request;
    let failureStage = "准备页面";
    try {
      paintCategoryAttributes($("category-attributes"));
      applyVariantAiSuggestions();
      paintSteps();
      const description = $("plan-description-input") ? $("plan-description-input").value : state.description;
      failureStage = "准备请求";
      const requestBody = resumeExistingTask ? savedTask.request_body : optionalAttributesRequest({
          channelAccountKey: state.targetAccountKey,
          productKey: state.targetProductKey,
          sourceRevisionId: state.targetRevision,
          categoryId: state.category.category_id,
          parisCategoryId: isParisTarget() ? state.parisClassification?.category_id : "",
          heroVersionId: state.heroRef,
          description: textResearch ? "" : description,
          evidencePreviewId: textResearch ? state.attributeEvidence.previewId : "",
          approvedEvidenceIds: textResearch && manual ? approvedEvidenceIds.filter((id) => state.attributeEvidence.claims
            .some((claim) => claim.evidence_id === id)) : [],
          lockedAttributes: textResearch ? lockedAttributeValues() : {},
          lockedVariantAttributes: textResearch ? lockedVariantAttributeValues() : {},
      });
      failureStage = "请求服务";
      let data;
      if (taskRuntimeAvailable) {
        let taskRecord = savedTask && resumeExistingTask ? savedTask : null;
        if (!taskRecord) {
          taskRecord = { request_key: newOpaqueId(), request_body: requestBody,
            context: optionalAttributeTaskContext(requestBody), task_id: "", status: "submitting", error: "" };
          const taskKey = saveOptionalAttributeTask(taskRecord);
          if (!taskKey) throw Object.assign(new Error("当前浏览器会话存储不可用；未提交属性辅助任务。"), { reason: "task_storage_unavailable" });
          taskRecord = { ...taskRecord, key: taskKey };
        }
        data = await applyResumedOptionalAttributeTask(taskRecord, { manual });
        if (!data) return false;
        requestId = state.optionalAi.request;
      } else {
        data = requireObject(await apiFetch(CHANNEL_API.optionalAttributes(), { method: "POST", body: requestBody }), "可选属性");
      }
      failureStage = "回填结果";
      if (requestId !== state.optionalAi.request) return false;
      if (state.step !== 2 || context !== optionalAiContext()) {
        state.attributeAnalysisBusy = false;
        state.optionalAi = { ...state.optionalAi, status: "idle", context: "", request: requestId + 1, error: "" };
        syncAttributeAnalysisBusy();
        paintSteps();
        return false;
      }
      const result = mergeOptionalAttributes({
        schema: state.categorySchema,
        existing: state.attributes,
        sources: state.attributeSources,
        suggestions: data.attributes || data.optional_attributes || {},
        defaultedAttributes: data.defaulted_attributes,
      });
      state.attributes = result.values;
      state.attributeSources = result.sources;
      applyPackagingAttributeValues();
      const sharedVariantApplied = new Set();
      const variationCapable = new Set(variationCapableAttrs(state.categorySchema, isUserProduct()));
      for (const id of state.variationDims) {
        const attr = state.categorySchema.find((item) => item.attribute_id === id);
        if (!attr || !variationCapable.has(attr)) continue;
        const sharedValue = typeof state.attributes[id] === "string" ? state.attributes[id] : "";
        const sharedSource = state.attributeSources[id] || (sharedValue.trim() ? "ai" : "");
        if (!sharedSource) continue;
        const synced = mergeSharedAttributeToVariants({
          attributeId: id, value: sharedValue, source: sharedSource, selected: state.selected,
          existing: state.variationAttributes, sources: state.variationAttributeSources,
        });
        state.variationAttributes = synced.values;
        state.variationAttributeSources = synced.sources;
        if (sharedSource === "ai" || sharedSource === "paris_policy_default") for (const item of synced.applied) {
          sharedVariantApplied.add(`${item.sku}\u0000${item.attributeId}`);
        }
        if (synced.conflicts.length) setNotice(
          `属性 ${id} 的商品级建议未覆盖已有 SKU 值（${synced.conflicts.map((item) => item.sku).join("、")}），请核对。`, "editor");
        delete state.attributes[id];
        delete state.attributeSources[id];
        state.autoAttributes.delete(id);
      }
      state.optionalAi.variantAttributes = data.variant_attributes && typeof data.variant_attributes === "object"
        ? data.variant_attributes : {};
      state.optionalAi.unfilledVariant = data.unfilled_variant_attributes && typeof data.unfilled_variant_attributes === "object"
        ? data.unfilled_variant_attributes : {};
      state.optionalAi.defaultedVariantAttributes = data.defaulted_variant_attributes
        && typeof data.defaulted_variant_attributes === "object" && !Array.isArray(data.defaulted_variant_attributes)
        ? data.defaulted_variant_attributes : {};
      const reviewRequiredAttributes = Array.isArray(data.review_required_attributes)
        ? [...new Set(data.review_required_attributes.filter((id) => typeof id === "string"
          && state.categorySchema.some((attr) => attr.attribute_id === id)))] : [];
      const reviewRequiredVariantAttributes = data.review_required_variant_attributes
        && typeof data.review_required_variant_attributes === "object" && !Array.isArray(data.review_required_variant_attributes)
        ? Object.fromEntries(Object.entries(data.review_required_variant_attributes).filter(([key, ids]) => typeof key === "string"
          && Array.isArray(ids)).map(([key, ids]) => [key, [...new Set(ids.filter((id) => typeof id === "string"
            && state.categorySchema.some((attr) => attr.attribute_id === id)))]]).filter(([, ids]) => ids.length)) : {};
      const variantMerge = applyVariantAiSuggestions();
      const filledVariantKeys = new Set(sharedVariantApplied);
      for (const item of variantMerge.applied) filledVariantKeys.add(`${item.sku}\u0000${item.attributeId}`);
      const filledVariant = filledVariantKeys.size;
      const unfilled = {};
      const rawUnfilled = data.unfilled_attributes && typeof data.unfilled_attributes === "object"
        ? data.unfilled_attributes : {};
      for (const attr of (Array.isArray(state.categorySchema) ? state.categorySchema : [])) {
        if (attr.attribute_id === "BRAND" || state.variationDims.includes(attr.attribute_id) || (state.attributes[attr.attribute_id] || "").trim()
            || state.attributeSources[attr.attribute_id] === "manual") continue;
        const reason = rawUnfilled[attr.attribute_id];
        if (OPTIONAL_UNFILLED_ZH[reason]) unfilled[attr.attribute_id] = reason;
      }
      const filledProduct = result.filled.filter((id) => ["ai", "paris_policy_default"].includes(state.attributeSources[id])
        && state.attributes[id] === result.values[id]);
      state.optionalAi = { ...state.optionalAi, status: "success", context, request: requestId, attempted: true, error: "",
        autoAttemptContext: state.optionalAi.autoAttemptContext || "", filled: filledProduct.length, filledVariant, unfilled,
        variantAttributes: state.optionalAi.variantAttributes || {},
        unfilledVariant: state.optionalAi.unfilledVariant || {},
        defaultedVariantAttributes: state.optionalAi.defaultedVariantAttributes || {},
        reviewRequiredAttributes, reviewRequiredVariantAttributes,
        taskTerminal: true,
        promptRevision: typeof data.prompt_revision === "string" ? data.prompt_revision : "",
        unappliedVariant: state.optionalAi.unappliedVariant || [] };
      state.attributeAnalysisBusy = false;
      paintCategoryAttributes($("category-attributes"));
      paintSteps();
      schedulePublishRecovery();
      return true;
    } catch (err) {
      if (requestId !== state.optionalAi.request) return false;
      if (state.step !== 2 || context !== optionalAiContext()) {
        state.attributeAnalysisBusy = false;
        state.optionalAi = { ...state.optionalAi, status: "idle", context: "", request: requestId + 1, error: "" };
        syncAttributeAnalysisBusy();
        paintSteps();
        return false;
      }
      const code = err && err.reason;
      if (textResearch && ["evidence_preview_expired", "evidence_preview_mismatch"].includes(code)) {
        state.attributeEvidence = { status: "error", mode: "", context: attributeEvidenceContext(),
          request: state.attributeEvidence.request + 1, previewId: "", claims: [], excludedCount: 0,
          selected: {}, error: "证据预览已过期或资料已变化，请重新准备并确认。" };
      }
      const reason = {
        network_error: "浏览器未能连接属性辅助服务，已保留填写内容；请检查连接后重试。",
        http_502: "属性辅助请求遇到网关错误（HTTP 502），尚未取得分析结果；填写内容已保留。",
        http_503: "属性辅助服务暂不可用（HTTP 503），填写内容已保留，请稍后重试。",
        http_504: "属性辅助请求在网关超时（HTTP 504），尚未取得分析结果；填写内容已保留。",
        csrf_refreshed: "页面安全令牌已更新，填写内容已保留；请再次点击辅助重试。本次尚未进行模型分析。",
        csrf_refresh_failed: "页面安全令牌更新失败，填写内容仍保留；请保存或复制当前内容后刷新页面，再进行辅助分析。",
        hero_version_unavailable: "主图版本不可用，请重新选择 READY 主图后重试。",
        hero_version_product_mismatch: "主图版本与当前商品不匹配，请重新选择主图后重试。",
        hero_binding_missing: "主图绑定不完整，请重新选择主图后重试。",
        revision_drift: "商品 Revision 已变化，请刷新商品上下文后重试。",
        channel_unavailable: "渠道官方属性暂时读取失败，分析未完成；已保留填写内容，请稍后点击辅助重试。",
        provider_unavailable: "VLM 服务暂不可用，请稍后手动重试。",
        model_output_invalid: "模型返回的属性格式或证据不符合要求，未应用结果；请重试或手动填写。",
      }[code];
      const diagnostic = typeof err?.message === "string" && /^[A-Za-z_$][A-Za-z0-9_$]* is not defined$/.test(err.message)
        ? err.message : typeof code === "string" && /^[a-z_]{1,80}$/.test(code) ? code
        : ["TypeError", "ReferenceError", "RangeError"].includes(err?.name) ? err.name : "request_failed";
      const genericError = state.attributeEvidence.mode === "bound_vision"
        ? "文本＋主图辅助失败，可手动填写或重试。"
        : textResearch ? "文本属性辅助失败，可手动填写或重试。" : "VLM 可选属性识别失败，可手动填写。";
      state.optionalAi = { ...state.optionalAi, status: "error", context, request: requestId, attempted: true,
        autoAttemptContext: state.optionalAi.autoAttemptContext || "", error: reason || `${genericError}（失败阶段：${failureStage}；错误类型：${diagnostic}）` };
      state.attributeAnalysisBusy = false;
      try {
        syncAttributeAnalysisBusy();
        paintCategoryAttributes($("category-attributes"));
        paintSteps();
      } catch (_) {
        state.optionalAi = { ...state.optionalAi, status: "error",
          error: `${state.optionalAi.error}（界面更新失败，请刷新后检查当前填写状态）` };
      }
      return false;
    }
  }

  //: 隐藏变体属性区（换类目载入期间/不适用时，避免显示陈旧选择器）。
  function hideVariationPanel() {
    const host = $("plan-variation-block");
    if (host) {
      clearNode(host);
      host.hidden = true;
    }
  }

  //: 绘制“变体属性（每 SKU 值）”区：官方可按 SKU 填写属性的选择 +
  //: 选中维度后按成员 SKU 逐行填写的表格（domain → 只能选官方西语值；否则自由西语文本）。
  //: 新类目首次默认勾选全部适用属性；不从 variant_key/颜色名/尺码名猜值、不改价格/库存。
  function sizeGridContext() {
    // Product is part of the render context even though the chart endpoint is
    // category-scoped: an old product's response must never fill this product's
    // selected SKU rows during a fast switch/reload.
    return [state.targetAccountKey, state.targetProductKey || "", state.category?.category_id, state.attributes.GENDER || ""].join("|");
  }

  function selectedSizeGrid() {
    if (state.sizeGrids.context !== sizeGridContext()) return null;
    return state.sizeGrids.grids.find(grid => grid.grid_id === (state.attributes.SIZE_GRID_ID || "").trim()) || null;
  }

  async function loadSizeGrids() {
    const context = sizeGridContext();
    const request = ++sizeGridRequest;
    const query = new URLSearchParams({ channel_account_key: state.targetAccountKey });
    if (state.attributes.GENDER) query.set("gender", state.attributes.GENDER);
    if (state.attributes.SIZE_GRID_ID?.trim()) query.set("grid_id", state.attributes.SIZE_GRID_ID.trim());
    state.sizeGrids = { context, status: "loading", grids: [], required: false, error: "" };
    paintCategoryAttributes($("category-attributes"));
    try {
      const result = requireObject(await apiFetch(`/api/v1/channel/categories/${encodeURIComponent(state.category.category_id)}/size-grids?${query}`), "尺码表");
      if (request !== sizeGridRequest || context !== sizeGridContext()) return;
      state.sizeGrids = { context, status: "success", grids: Array.isArray(result.grids) ? result.grids : [], required: result.required === true, error: "" };
      const requestedGridId = (state.attributes.SIZE_GRID_ID || "").trim();
      const requestedGrid = state.sizeGrids.grids.find(grid => grid.grid_id === requestedGridId);
      if (requestedGrid?.management_enabled === false && requestedGrid.grid_id !== state.originalSizeGridId) {
        state.attributes.SIZE_GRID_ID = "";
        state.attributeSources.SIZE_GRID_ID = "manual";
        setNotice("该尺码表已在本地停用，不能作为新选择；当前已有引用保持不变。", "editor");
      } else if (requestedGrid && requestedGrid.management_enabled !== false) state.originalSizeGridId = requestedGrid.grid_id;
      const chart = selectedSizeGrid();
      if (chart) {
        matchSizeGridRows({
          grid: chart, selected: state.selected, options: state.options,
          variationAttributes: state.variationAttributes,
          variationAttributeSources: state.variationAttributeSources,
        });
        rememberSizeSelection(true);
        paintMembersTable();
      }
    } catch (err) {
      if (request !== sizeGridRequest || context !== sizeGridContext()) return;
      state.sizeGrids = { context, status: "error", grids: [], required: false, error: err?.message || "查询失败" };
    }
    paintCategoryAttributes($("category-attributes"));
  }

  // Restore only an explicitly saved chart ID. The chart response is the sole
  // source for row labels, so the existing row ID is refreshed only when that
  // exact row is present; an unknown row remains visible to validation.
  async function restoreExplicitSizeGrid() {
    const gridId = typeof state.attributes.SIZE_GRID_ID === "string"
      ? state.attributes.SIZE_GRID_ID.trim() : "";
    if (!gridId || !state.category?.category_id || !state.targetAccountKey) return null;
    const productKey = state.targetProductKey;
    await loadSizeGrids();
    if (productKey !== state.targetProductKey) return null;
    return selectedSizeGrid();
  }

  function restoreFixedBundleSizeFromPublishedComponents() {
    if (!isFixedBundle() || !state.selected[0]?.sale_identity) return false;
    const grid = selectedSizeGrid();
    const gridId = typeof state.attributes.SIZE_GRID_ID === "string" ? state.attributes.SIZE_GRID_ID.trim() : "";
    const identity = state.selected[0].sale_identity;
    const current = state.variationAttributes[identity] || {};
    if (!grid || grid.grid_id !== gridId || (typeof current.SIZE_GRID_ROW_ID === "string" && current.SIZE_GRID_ROW_ID.trim())) return false;
    const match = fixedBundleSizeGridConsensus({
      sources: publishedSources(), components: state.selected[0].components,
      gridId, categoryId: state.category?.category_id || "",
    });
    if (!match) return false;
    const chartRow = grid.rows.find(row => row.row_id === match.rowId);
    if (!chartRow || canonicalSizeKey(chartRow.size) !== canonicalSizeKey(match.size)) return false;
    if (typeof current.SIZE === "string" && current.SIZE.trim()
        && canonicalSizeKey(current.SIZE) !== canonicalSizeKey(match.size)) return false;
    current.SIZE_GRID_ROW_ID = match.rowId;
    if (!current.SIZE?.trim()) current.SIZE = chartRow.size;
    state.variationAttributes[identity] = current;
    state.variationAttributeSources[identity] ||= {};
    if (!state.variationAttributeSources[identity].SIZE_GRID_ROW_ID) state.variationAttributeSources[identity].SIZE_GRID_ROW_ID = "published_listing";
    if (!state.variationAttributeSources[identity].SIZE) state.variationAttributeSources[identity].SIZE = "published_listing";
    return true;
  }

  function clearResolvedSchemaSizeNotice() {
    if (noticeNode?.textContent !== "官方属性 Schema 已更新：SIZE 不再适用的每 SKU 变体值已清除（不自动代填），请重新填写。") return;
    const gridId = typeof state.attributes.SIZE_GRID_ID === "string"
      ? state.attributes.SIZE_GRID_ID.trim() : "";
    if (!gridId || !selectedSizeGrid()) return;
    const chart = selectedSizeGrid();
    if (state.selected.length && state.selected.every(member => {
      const attrs = state.variationAttributes[member.internal_sku] || {};
      return chart.rows.some(row => row.row_id === attrs.SIZE_GRID_ROW_ID && row.size === attrs.SIZE);
    })) {
      setNotice("");
    }
  }

  function renderSizeGridBlock() {
    const attr = state.categorySchema.find(item => item.attribute_id === "SIZE_GRID_ID");
    const host = el("section", { class: "size-grid-section", "aria-label": "尺码表设置" });
    const required = attr?.required || state.sizeGrids.required;
    host.append(el("h4", { text: `尺码表${required ? " · 必填" : " · 按类目发布条件填写"}` }),
      el("p", { class: "hint muted", text: isFixedBundle()
        ? "固定组合是一条销售成员，不会按尺码表扩展实物 SKU。若所选类目要求一个尺码行代表整套，请提供整套适用的官方值；无法合法表达时平台校验会阻断。"
        : "整个商品使用一张尺码表，每个 SKU 对应其中一行。已有 SKU 只需关联对应尺码，不必新增或归档。填写已有 ID 后加载，或留空查询可用表；先核对性别等商品属性。" }));
    const manageUrl = new URL("/channel/size-grids/new", window.location.origin);
    if (state.targetAccountKey) manageUrl.searchParams.set("channel_account_key", state.targetAccountKey);
    if (state.targetProductKey) manageUrl.searchParams.set("product_key", state.targetProductKey);
    if (state.category?.category_id) manageUrl.searchParams.set("category_id", state.category.category_id);
    const returnUrl = new URL(window.location.pathname, window.location.origin);
    if (!state.planId) {
      returnUrl.searchParams.set("channel_account_key", state.targetAccountKey);
      returnUrl.searchParams.set("product_key", state.targetProductKey);
    }
    manageUrl.searchParams.set("return_to", returnUrl.pathname + returnUrl.search);
    const manageLink = el("a", { href: manageUrl.pathname + manageUrl.search, text: "管理或新建尺码表" });
    manageLink.addEventListener("click", event => { if (!saveSizeGridNavigation()) event.preventDefault(); });
    host.append(el("p", { class: "hint" }, [manageLink]));
    if (attr) host.append(el("div", { class: "field-group" }, productInputFor({ ...attr, required: !!required })));
    const load = button(state.sizeGrids.status === "loading" ? "正在查询…" : "查询尺码表", "button-ghost", () => { void loadSizeGrids(); });
    load.setAttribute("data-grid-query", "");
    load.disabled = state.sizeGrids.status === "loading";
    host.append(load);
    if (state.sizeGrids.status === "error") host.append(el("p", { role: "status", class: "attr-unfilled", text: `尺码表查询失败：${state.sizeGrids.error}。可重试；已填写的 ID 保留。` }));
    if (state.sizeGrids.context === sizeGridContext() && state.sizeGrids.status === "success") {
      const choices = el("select", { "aria-label": "选择已查询的尺码表" }, [el("option", { value: "", text: "选择尺码表…" })]);
      for (const grid of state.sizeGrids.grids) choices.append(el("option", {
        value: grid.grid_id, disabled: !sizeGridCanSelect(grid, state.originalSizeGridId),
        text: `${grid.name} · ${grid.grid_id} · ${grid.rows.length} 个尺码${grid.management_enabled === false ? " · 本地停用" : ""}`,
      }));
      choices.value = state.attributes.SIZE_GRID_ID || "";
      choices.addEventListener("change", () => {
        const existing = state.originalSizeGridId || "";
        const requested = choices.value;
        const target = state.sizeGrids.grids.find(grid => grid.grid_id === requested);
        if (target && !sizeGridCanSelect(target, existing)) {
          choices.value = existing;
          setNotice("该尺码表已在本地停用，不能新选择；当前已有引用保持不变。", "editor");
          return;
        }
        state.attributes.SIZE_GRID_ID = requested;
        if (target) state.originalSizeGridId = requested;
        if (target) state.originalSizeGridId = requested;
        state.attributeSources.SIZE_GRID_ID = "manual";
        const grid = selectedSizeGrid();
        if (grid) {
          matchSizeGridRows({
            grid, selected: state.selected, options: state.options,
            variationAttributes: state.variationAttributes,
            variationAttributeSources: state.variationAttributeSources,
          });
          rememberSizeSelection(true);
          paintMembersTable();
        }
        paintCategoryAttributes($("category-attributes"));
      });
      if (state.sizeGrids.grids.length) host.append(choices);
      else host.append(el("p", { class: "hint", text: "未查到可用尺码表，请核对 ID、类目和性别。" }));
      const grid = selectedSizeGrid();
      if (grid) {
        if (isFixedBundle()) {
          host.append(el("p", { class: "hint", text: `${grid.name} · ${grid.rows.map(row => row.size).join(" / ")}。固定组合不会生成目标尺码 SKU。` }));
          if (caps.canWrite && !state.confirmed && state.selected[0]?.sale_identity) {
            host.append(el("div", { class: "field-group", "aria-label": "整套适用尺码" }, [
              el("span", { class: "field-label", text: "整套适用尺码" }),
              sizeGridRowCellFor(state.selected[0], grid.grid_id),
            ]));
          }
        } else {
          const selected = new Set(state.selected.map(item => item.internal_sku));
          const groups = new Set(state.options.filter(option => selected.has(option.internal_sku)).map(option => JSON.stringify([option.style_key, option.dimensions?.color || ""])));
          host.append(el("p", { class: "hint", text: `${grid.name} · ${grid.rows.map(row => row.size).join(" / ")}。${groups.size} 组颜色 × ${grid.rows.length} 个尺码 = ${groups.size * grid.rows.length} 个目标 SKU；保存前可取消不销售的尺码。` }));
        }
        if (!isFixedBundle() && caps.canWrite && !state.confirmed) {
          host.append(button("设置销售尺码", "button-ghost", () => { void openSizeExpansion(); }));
          if (grid.rows.length === 1) {
            const unlinked = state.selected.filter(member => {
              const row = state.variationAttributes[member.internal_sku] || {};
              return !(typeof row.SIZE_GRID_ROW_ID === "string" && row.SIZE_GRID_ROW_ID.trim());
            });
            if (unlinked.length > 0 && !state.inFlight) {
              host.append(button(`将未关联的现有 SKU 关联到 ${grid.rows[0].size}`, "button-ghost", () => {
                if (!caps.canWrite || state.confirmed || state.inFlight) return;
                linkUnassignedToSingleSizeGridRow({
                  grid, selected: state.selected,
                  variationAttributes: state.variationAttributes,
                  variationAttributeSources: state.variationAttributeSources,
                });
                rememberSizeSelection(true);
                paintMembersTable();
                paintCategoryAttributes($("category-attributes"));
              }));
            }
          }
        }
      }
    }
    const gridId = typeof state.attributes.SIZE_GRID_ID === "string" ? state.attributes.SIZE_GRID_ID.trim() : "";
    if (isFixedBundle() && gridId && !selectedSizeGrid() && caps.canWrite && !state.confirmed && state.selected[0]?.sale_identity) {
      host.append(el("div", { class: "field-group", "aria-label": "整套适用尺码" }, [
        el("span", { class: "field-label", text: "整套适用尺码" }),
        sizeGridRowCellFor(state.selected[0], gridId),
      ]));
    }
    const guidanceHost = el("div", { class: "size-guidance-mount" });
    host.append(guidanceHost);
    mountChannelSizeGuidance(guidanceHost, {
      account: state.targetAccountKey || (state.planView && state.planView.channel_account_key) || "",
      product: state.targetProductKey || (state.planView && state.planView.product_key) || "",
      revision: state.targetRevision || (state.planView && state.planView.source_revision_id) || "",
      category: state.category?.category_id || "",
      // 固定组合的 sale identity 不是实物 SKU，暂不把组件集合当单一尺码建议对象。
      skus: isFixedBundle() ? [] : state.selected.map(member => member.internal_sku).filter(Boolean),
      fixedBundle: isFixedBundle(),
      attributes: {...state.attributes}, originalSizeGridId: state.originalSizeGridId,
      schema: state.categorySchema,
      schemaFingerprint: JSON.stringify(state.categorySchema.map(attr => [attr.attribute_id, attr.required, attr.domain || null])),
      evidence: isEvidenceAttributeResearch() && state.attributeEvidence.status === "ready"
        ? {previewId: state.attributeEvidence.previewId,
          approvedIds: Object.entries(state.attributeEvidence.selected || {}).filter(([, selected]) => selected).map(([id]) => id),
          heroVersionId: state.attributeEvidence.mode === "bound_vision" ? state.attributeEvidence.heroVersionId : ""}
        : null,
      canWrite: caps.canWrite && !state.confirmed && !state.inFlight,
      canPublish: caps.canPublish && !state.confirmed && !state.inFlight,
    }, {
      onRender: guidance => {
        state.sizeGrids.required = guidance.required === true;
        const controls = document.querySelectorAll("#plan-wizard input, #plan-wizard select, #plan-wizard textarea, #plan-wizard button");
        for (const control of controls) {
          if (guidance.writing) {
            if (control.dataset.sizeGuidanceDisabled === undefined) control.dataset.sizeGuidanceDisabled = control.disabled ? "1" : "0";
            control.disabled = true;
          } else if (control.dataset.sizeGuidanceDisabled !== undefined) {
            control.disabled = control.dataset.sizeGuidanceDisabled === "1";
            delete control.dataset.sizeGuidanceDisabled;
          }
        }
      },
      onBusy: busy => {
        state.sizeGuidanceInFlight = Boolean(busy);
        for (const selector of ["plan-account-select", "plan-product-select"]) {
          const input = $(selector);
          if (input) input.disabled = Boolean(busy) || state.mode === "resume" || input.dataset.locked === "1";
        }
      },
      onGridSelected: grid => {
        const gridId = grid.grid_id || grid.id;
        if (!gridId || !state.category?.category_id) return;
        state.sizeGrids = {context: sizeGridContext(), status: "success", grids: [grid], required: state.sizeGrids.required, error: ""};
        state.attributes.SIZE_GRID_ID = gridId;
        state.attributeSources.SIZE_GRID_ID = "manual";
        state.originalSizeGridId = gridId;
        if (!isFixedBundle()) matchSizeGridRows({grid, selected: state.selected, options: state.options,
          variationAttributes: state.variationAttributes, variationAttributeSources: state.variationAttributeSources});
        else restoreFixedBundleSizeFromPublishedComponents();
        rememberSizeSelection(true);
        paintMembersTable();
        paintVariationPanel();
        if (isFixedBundle()) {
          const attrs = state.variationAttributes[state.selected[0]?.sale_identity] || {};
          return Boolean(attrs.SIZE_GRID_ROW_ID && grid.rows?.some(row => row.row_id === attrs.SIZE_GRID_ROW_ID));
        }
        return state.selected.length > 0 && state.selected.every(member => {
          const attrs = state.variationAttributes[member.internal_sku] || {};
          return grid.rows?.some(row => row.row_id === attrs.SIZE_GRID_ROW_ID && sizeGridRowSizeMatches(row, attrs.SIZE));
        });
      },
      onNoGrid: () => { if (!state.originalSizeGridId) state.attributes.SIZE_GRID_ID = ""; },
      onRevisionChanged: async revisionId => {
        const productKey = state.targetProductKey;
        const accountKey = state.targetAccountKey;
        const wasSavedDraft = Boolean(state.planView?.plan_id && state.planView.status === "draft");
        const oldPlanId = wasSavedDraft ? state.planView.plan_id : "";
        const preservedDraft = wasSavedDraft ? planDraftBody(collectDraftInput()) : null;
        const requestId = ++productFactsSelectionRequest;
        const selectionRequest = ++productSelectionRequest;
        ++publishingContextRequest; ++publishContextLoadRequest;
        ++categoryRequest; ++categorySearchRequest; ++categoryRecommendationRequest; ++sizeGridRequest;
        productFactsPromises.delete(productKey);
        invalidateOptionalAi(); clearAllCategoryRecommendationTerms();
        if (wasSavedDraft) {
          state.planId = "";
          state.planView = null;
        }
        state.contentEditVersion += 1;
        const [workspace, heroes, packagings] = await Promise.all([
          apiFetch(MEDIA_API.workspace(productKey)).then(payload => requireObject(payload, "商品工作区")),
          apiFetch(MEDIA_API.heroVersions(productKey)).then(payload => requireHeroVersions(payload)),
          loadPackagings(productKey),
        ]);
        if (requestId !== productFactsSelectionRequest || productKey !== state.targetProductKey
            || accountKey !== state.targetAccountKey) return;
        if (workspace.revision_id !== revisionId) {
          state.productLoaded = false;
          state.publishContextReady = false;
          state.sizeGuidanceNeedsReload = true;
          setNotice(`测量保存返回 Revision ${revisionId}，但商品工作区已变为 ${workspace.revision_id || "未知"}。可能有并发商品变更；已停止创建新计划，请重新读取商品资料。原计划 ${oldPlanId || "（无）"} 保留。`, "editor");
          paintSteps();
          return;
        }
        state.workspace = workspace;
        state.heroes = heroes;
        state.options = skuOptionsOf(workspace);
        state.packagings = packagings;
        state.productLoaded = true;
        state.targetRevision = revisionId || workspace.revision_id || state.targetRevision;
        if (preservedDraft) {
          const recoveryBody = {...preservedDraft, source_revision_id: state.targetRevision};
          storeSizeGuidanceRecovery(recoveryBody, "");
        }
        const activeSkus = new Set(state.options.map(option => option.internal_sku));
        const selectedStillValid = state.selected.every(member => member.packaging_kind === "fixed_bundle"
          ? Array.isArray(member.components) && member.components.every(component => activeSkus.has(component.internal_sku))
          : activeSkus.has(member.internal_sku));
        if (!selectedStillValid) {
          setNotice(`尺码资料已保存为新 Revision ${state.targetRevision}，但所选成员中有 SKU 已不在当前商品工作区。原计划 ${oldPlanId || "（无）"} 保留；请人工刷新成员后再建新计划。`, "editor");
          paintMembersTable(); paintSteps();
          return;
        }
        state.publishContext = null;
        const contextRefresh = loadPublishedContextForSelection(selectionRequest);
        // Refresh the historical source list without letting its old text or attributes overwrite
        // the user's current form after the measurement revision changes.
        state.contentEditVersion += 1;
        await contextRefresh;
        const heroAvailable = !state.heroRef || heroes.some(hero =>
          (hero.version_id || hero.hero_version_id || hero.id) === state.heroRef);
        const selectedPackaging = state.packagings.find(item => item.packaging_id === state.packagingId);
        const packagingAvailable = !state.packagingId || (selectedPackaging && selectedPackaging.version === state.packagingVersion);
        paintPackagingSelector();
        paintPublishedContext();
        if (!heroAvailable || !packagingAvailable) {
          setNotice(`商品测量资料已保存为新 Revision ${state.targetRevision}。${!heroAvailable ? "当前主图版本不再可用；请明确重选。" : ""}${!packagingAvailable ? "销售包装版本已变化；请明确复核后再建立新计划。" : ""}原计划 ${oldPlanId || ""} 已保留。`, "editor");
          return;
        }
        if (wasSavedDraft) {
          // The size chart is still being completed. Preserve the new-revision
          // form locally; create its server draft only when the user saves it.
          // No request has been sent, so this is not an UNKNOWN write to freeze.
          storeSizeGuidanceRecovery(planDraftBody(collectDraftInput()), "");
          setNotice(`尺码资料已保存。原草稿 ${oldPlanId} 保留；文案和成员配置已带入新版本，请继续完成尺码表后保存草稿。刷新可恢复当前内容。`, "editor");
          fillText("plan-revision", state.targetRevision);
          paintSteps();
          return;
        }
        setNotice(`尺码资料已保存为新 Revision ${state.targetRevision}；商品、主图、包装和历史发布资料已重新读取。请重新核对尺码建议与渠道内容。`, "editor");
        fillText("plan-revision", state.targetRevision);
        paintSteps();
      },
    });
    const advanced = el("details", { class: "size-grid-advanced" }, [
      el("summary", { text: "高级尺码设置 · ID、独立管理与 SKU 配置" }),
    ]);
    for (const child of [...host.childNodes]) {
      if (child !== guidanceHost) advanced.append(child);
    }
    host.replaceChildren(guidanceHost, advanced);
    return host;
  }

  function paintVariationPanel() {
    const host = $("plan-variation-block");
    if (!host) return;
    clearNode(host);
    if (isParisTarget()) {
      host.hidden = true;
      paintParisVariantAttributes();
      return;
    }
    if (!variationAreaEnabled()) {
      host.hidden = true;
      return;
    }
    host.hidden = false;
    state.optionalAi.unappliedVariant = unappliedVariantSuggestions({ schema: state.categorySchema,
      dims: state.variationDims, selected: state.selected, options: state.options,
      suggestions: state.optionalAi.variantAttributes || {}, userProduct: isUserProduct() });
    host.append(el("h4", { class: "block-subtitle", text: isUserProduct() ? "SKU 属性 · 逐 SKU 填写" : "规格与尺码 · 每个 SKU 一行" }));
    const unapplied = Array.isArray(state.optionalAi.unappliedVariant) ? state.optionalAi.unappliedVariant : [];
    for (const item of unapplied) {
      host.append(el("p", { role: "status", class: "attr-unfilled", text: unappliedVariantSuggestionText(item) }));
    }
    const capable = variationCapableAttrs(state.categorySchema, isUserProduct());
    const gridId = usesSkuAttributes() && typeof state.attributes.SIZE_GRID_ID === "string"
      ? state.attributes.SIZE_GRID_ID.trim() : "";
    if (capable.length === 0 && !gridId) {
      host.append(el("p", { class: "hint muted", text: "该类目没有可作变体维度的官方属性（allow_variations=false）：全部属性按商品级填写。" }));
      return;
    }
    if (capable.length > 0) {
      host.append(el("p", { class: "hint muted", text: isUserProduct()
        ? "商品共用属性在上方填写；按 SKU 区分的属性默认勾选。取消后保留本次编辑值，再次勾选可恢复；仅勾选的 SKU 属性参与提交。可选字段可留空，官方必填字段仍需完成。"
        : "勾选需要逐 SKU 区分的属性，每个 SKU 都需填写。每行填写一个真实规格；同色可有不同尺码，请保持规格组合唯一。支持自定义的字段可直接输入西语值。" }));
    }
    if (gridId) {
      host.append(el("p", { class: "hint size-grid-row-hint", text: `尺码表 ${gridId}：为每行 SKU 选择对应尺码。未加载尺码表时，可填写真实行 ID；同一尺码可用于不同颜色。` }));
    }
    if (state.selected.length === 0) {
      host.append(el("p", { class: "state-line muted", text: "请先在「SKU 组合（成员）」勾选至少一个 SKU，再选择按 SKU 填写的属性。" }));
      return;
    }
    const byId = new Map(state.categorySchema.map((a) => [a.attribute_id, a]));
    const list = el("div", { class: "variation-dims" });
    for (const attr of capable) {
      const id = attr.attribute_id;
      const checked = state.variationDims.indexOf(id) !== -1;
      const domain = Array.isArray(attr.domain) && attr.domain.length > 0;
      const box = el("input", {
        type: "checkbox", id: `dim-${id}`, name: "variation_dim", value: id,
        checked, "data-dim": id, "aria-label": `按 SKU 填写 ${attributeShortLabel(id, attr)}`,
      });
      const metaText = (attributeRequirement(attr) === "required" ? "必填；" : attributeRequirement(attr) === "conditional" ? "条件必填；" : "可选；")
        + (domain ? (attributeAllowsCustom(attr) ? "可选建议值或自行输入" : "请选择官方值") : "填写西语值");
      const option = el("label", { class: "variation-dim-option" }, [
        box,
        el("span", { class: "variation-dim-name", text: attributeShortLabel(id, attr) }),
        el("span", { class: "variation-dim-meta", text: metaText }),
        el("span", { class: "variation-dim-choice", text: checked ? "按 SKU 填写" : "未按 SKU 填写" }),
      ]);
      box.addEventListener("change", () => onVariationDimToggle(attr, box.checked));
      list.append(option);
    }
    if (capable.length > 0) host.append(list);
    if (state.variationDims.length === 0 && !gridId) {
      host.append(el("p", { class: "state-line muted", text: "尚未选择按 SKU 填写的属性。勾选后可逐行填写；可选字段可以留空。" }));
      return;
    }
    if (state.variationDims.length > 0) {
      host.append(el("p", { class: "hint muted", text: isUserProduct()
        ? `按 SKU 填写：${state.variationDims.join("、")}。可选字段可留空；官方标注必填的字段需补齐。取消后保留本次编辑值，再次勾选恢复。`
        : `按 SKU 填写：${state.variationDims.join("、")}。传统变体组合要求每个 SKU 填齐所有选中规格。` }));
    }
    const chart = selectedSizeGrid();
    if (chart) {
      const matchStatus = el("span", { role: "status", class: "hint" });
      const match = button("按 SKU 尺码匹配空行", "button-ghost", () => {
        const result = matchSizeGridRows({
          grid: chart, selected: state.selected, options: state.options,
          variationAttributes: state.variationAttributes,
          variationAttributeSources: state.variationAttributeSources,
        });
        paintVariationPanel();
        const notice = $("plan-variation-block").querySelector("[data-grid-match-status]");
        if (notice) notice.textContent = sizeGridMatchStatusText(result);
      });
      matchStatus.setAttribute("data-grid-match-status", "");
      host.append(el("div", { class: "sku-bulk-toolbar" }, [match, matchStatus]));
    }
    const wrap = el("div", { class: "variation-table-wrap" });
    const table = el("table", { class: "data-table variation-table" });
    const head = el("thead");
    const headRow = el("tr", {}, [
      el("th", { scope: "col", text: "内部 SKU" }),
      el("th", { scope: "col", text: "规格" }),
      ...state.variationDims.map((d) => el("th", { scope: "col", text: attributeShortLabel(d, byId.get(d)) })),
      ...(gridId ? [el("th", { scope: "col", text: "对应尺码（必填）" })] : []),
    ]);
    head.append(headRow);
    table.append(head);
    const body = el("tbody");
    for (const member of state.selected) {
      const option = state.options.find((o) => o.internal_sku === member.internal_sku) || {};
      const cells = [
        el("td", { class: "mono sku-cell", text: member.internal_sku }),
        el("td", { class: "muted", text: skuLabelText(option) || option.variant_key || member.variant_key || "" }),
        ...state.variationDims.map((dim) => el("td", {}, [
          variationCellFor(member, dim, byId.get(dim)),
        ])),
        ...(gridId ? [el("td", {}, [sizeGridRowCellFor(member, gridId)])] : []),
      ];
      body.append(el("tr", {}, cells));
    }
    table.append(body);
    wrap.append(table);
    host.append(wrap);
  }

  //: user_product 单 SKU item 的尺码表行是官方结构化字段，按 SKU 显式填写并校验。
  function sizeGridRowCellFor(member, gridId) {
    const sku = member.sale_identity || member.internal_sku;
    const subject = member.sale_identity ? `销售成员 ${sku}` : `SKU ${sku}`;
    const current = state.variationAttributes[sku]?.SIZE_GRID_ROW_ID || "";
    const grid = selectedSizeGrid();
    const control = grid ? el("select", { "data-size-grid-row-sku": sku, "aria-label": `${subject} 的对应尺码` }, [
      el("option", { value: "", text: "选择对应尺码…" }),
      ...grid.rows.map(row => el("option", { value: row.row_id, text: sizeGridRowLabel(row) })),
    ]) : el("input", {
      type: "text", autocomplete: "off", maxlength: 2000,
      placeholder: `${gridId}:1`, "data-size-grid-row-sku": sku,
      "aria-label": `${subject} 的尺码表行 ID`,
    });
    if (grid && current && !grid.rows.some(row => row.row_id === current)) {
      control.append(el("option", { value: current, text: `${current}（不在当前尺码表中，请重选）` }));
    }
    control.value = current;
    const message = el("p", { class: "variation-duplicate-error", hidden: true });
    const rowInfo = el("small", { class: "hint muted", text: current ? `行 ID：${current}` : "" });
    const holder = el("div", { "data-size-grid-row-cell": sku }, [control, rowInfo, message]);
    const updateError = () => {
      const value = state.variationAttributes[sku]?.SIZE_GRID_ROW_ID || "";
      rowInfo.textContent = value ? `行 ID：${value}` : "";
      const reason = sizeGridRowIssue(gridId, value) || (grid && value && !grid.rows.some(row => row.row_id === value) ? "unknown" : null);
      holder.className = reason ? "variation-cell-error" : "";
      if (reason) control.setAttribute("aria-invalid", "true");
      else control.removeAttribute("aria-invalid");
      message.hidden = !reason;
      message.textContent = reason === "missing" ? "请填写尺码表行 ID"
        : reason === "format" ? `格式应为 ${gridId}:<行号>`
          : reason === "mismatch" ? `必须属于当前 Grid ${gridId}`
            : reason === "unknown" ? "此行不在已查询的尺码表中，请重新选择" : "";
    };
    control.addEventListener("input", () => {
      const row = state.variationAttributes[sku] || (state.variationAttributes[sku] = {});
      const value = control.value.trim();
      if (value) row.SIZE_GRID_ROW_ID = value;
      else delete row.SIZE_GRID_ROW_ID;
      const chartRow = grid?.rows.find(item => item.row_id === value);
      if (chartRow?.size) {
        row.SIZE = chartRow.size;
        const sources = state.variationAttributeSources[sku] || (state.variationAttributeSources[sku] = {});
        sources.SIZE = sources.SIZE_GRID_ROW_ID = "manual";
      }
      if (Object.keys(row).length === 0) delete state.variationAttributes[sku];
      updateError();
      if (grid) paintVariationPanel();
    });
    updateError();
    return holder;
  }

  //: 一个 SKU × 维度的取值控件（domain → 官方值下拉；否则自由文本）。空值不入库。
  function variationCellFor(member, dim, schema) {
    const sku = member.internal_sku;
    const row = state.variationAttributes[sku] || {};
    const current = typeof row[dim] === "string" ? row[dim] : "";
    const label = `SKU ${sku} 的变体属性 ${isParisTarget() ? parisAttributeName(schema) : attributeShortLabel(dim, schema)} 值`;
    const chartRow = dim === "SIZE" ? selectedSizeGrid()?.rows.find(item => item.row_id === row.SIZE_GRID_ROW_ID) : null;
    if (chartRow?.size) {
      const holder = el("div", {}, [el("input", {type:"text", value:chartRow.size, readOnly:true,
        "data-var-sku":sku, "data-var-attr":dim, "aria-label":label}),
        el("small", {class:"hint muted", text:"尺码由右侧所选尺码表行确定"})]);
      if (state.variationAttributeSources[sku]?.[dim] === "ai" && typeof row[dim] === "string" && row[dim].trim()) holder.append(el("small", { class: "attr-source",
        text: aiAttributeReviewLabel(state.optionalAi.reviewRequiredVariantAttributes?.[member.variant_key]?.includes(dim)) }));
      else if (state.variationAttributeSources[sku]?.[dim] === "paris_policy_default"
          && typeof row[dim] === "string" && row[dim].trim()) holder.append(el("small", { class: "attr-source",
        text: ATTRIBUTE_SOURCE_ZH.paris_policy_default }));
      return holder;
    }
    const domain = schema && variationValueKind(schema) === "official" ? schema.domain : null;
    let control;
    const editableText = attributeUsesEditableText(schema);
    if (domain && domain.length > 0 && !editableText) {
      control = el("select", { "data-var-sku": sku, "data-var-attr": dim, "aria-label": label }, [
        el("option", { value: "", text: "— 请选择官方值 —" }),
        ...domain.map((d) => el("option", { value: d,
          text: isParisTarget() ? parisAttributeValueLabel(schema, d) : d })),
      ]);
      control.value = current;
    } else {
      control = el("input", { type: "text", "data-var-sku": sku, "data-var-attr": dim,
        value: current, "aria-label": label, autocomplete: "off", maxlength: attributeTextMaxLength(schema),
        ...(domain && domain.length ? { list: `variant-domain-${sku}-${dim}` } : {}) });
    }
    let aiReviewLabel = null;
    let sourceLabel = null;
    control.addEventListener("input", () => {
      const innerRow = state.variationAttributes[sku]
        || (state.variationAttributes[sku] = {});
      const value = control.value;
      const sourceRow = state.variationAttributeSources[sku] || (state.variationAttributeSources[sku] = {});
      sourceRow[dim] = "manual";
      state.optionalAi.reviewRequiredVariantAttributes ||= {};
      const reviewRow = state.optionalAi.reviewRequiredVariantAttributes[member.variant_key] || [];
      state.optionalAi.reviewRequiredVariantAttributes[member.variant_key] = reviewRow.filter((item) => item !== dim);
      if (aiReviewLabel) aiReviewLabel.textContent = "人工修改";
      if (sourceLabel) sourceLabel.textContent = "人工修改";
      if (state.optionalAi.unfilledVariant && state.optionalAi.unfilledVariant[member.variant_key || ""]) {
        delete state.optionalAi.unfilledVariant[member.variant_key || ""][dim];
      }
      if (typeof value === "string" && value.trim()) innerRow[dim] = value;
      else delete innerRow[dim];
      if (Object.keys(innerRow).length === 0) delete state.variationAttributes[sku];
      for (const cell of document.querySelectorAll("[data-variation-cell]")) cell.updateVariationError?.();
      updateError();
    });
    const holder = el("div", { "data-variation-cell": sku, "data-variation-dim": dim }, [control]);
    if (schema?.value_type === "number_unit" && Array.isArray(schema.allowed_units) && schema.allowed_units.length) {
      const defaultUnit = typeof schema.default_unit === "string" && schema.default_unit.trim()
        ? `（默认 ${schema.default_unit.trim()}）` : "";
      holder.append(el("small", { class: "hint muted", text: `单位：${schema.allowed_units.join("、")}${defaultUnit}` }));
    }
    if (state.variationAttributeSources[sku]?.[dim] === "ai" && current.trim()) {
      aiReviewLabel = el("small", { class: "attr-source",
        text: aiAttributeReviewLabel(state.optionalAi.reviewRequiredVariantAttributes?.[member.variant_key]?.includes(dim)) });
      holder.append(aiReviewLabel);
    } else if (state.variationAttributeSources[sku]?.[dim] === "paris_policy_default" && current.trim()) {
      sourceLabel = el("small", { class: "attr-source", text: ATTRIBUTE_SOURCE_ZH.paris_policy_default });
      holder.append(sourceLabel);
    } else if (["product", "product_style"].includes(state.variationAttributeSources[sku]?.[dim]) && current.trim()) {
      sourceLabel = el("small", { class: "attr-source", text: `来源：${ATTRIBUTE_SOURCE_ZH[state.variationAttributeSources[sku][dim]]}` });
      holder.append(sourceLabel);
    }
    if (domain && domain.length && editableText) {
      holder.append(el("datalist", { id: `variant-domain-${sku}-${dim}` }, domain.map((value) => el("option", { value }))));
    }
    const message = el("p", { "data-variation-message": "", hidden: true });
    holder.append(message);
    const updateError = () => {
      const value = state.variationAttributes[sku]?.[dim] || "";
      const reason = state.optionalAi.unfilledVariant?.[member.variant_key || ""]?.[dim];
      const parisColor = isParisTarget() && isParisOfficialColorAttribute(schema);
      const duplicate = parisColor
        ? duplicateParisVariantCombinations({ schema: state.categorySchema, dims: state.variationDims,
          selected: state.selected, rows: state.variationAttributes, listingMode: state.modeValue }).has(sku)
        : dim === "COLOR" && duplicateColorSkus(state.variationAttributes, state.selected).has(sku);
      const mustFix = duplicate || (!value.trim() && reason === "duplicate_color");
      holder.className = mustFix ? "variation-cell-error" : "";
      if (mustFix) control.setAttribute("aria-invalid", "true");
      else control.removeAttribute("aria-invalid");
      message.hidden = !mustFix && (!!value.trim() || !reason);
      message.className = mustFix ? "variation-duplicate-error" : "attr-unfilled";
      message.textContent = duplicate && parisColor
        ? "颜色与尺码组合仍重复，请核对图片中的次主色；无法区分时需调整分组"
        : mustFix ? "已填写的变体规格组合重复，请核对所有规格值" : (OPTIONAL_UNFILLED_ZH[reason] || "请手动补充");
    };
    holder.updateVariationError = updateError;
    updateError();
    return holder;
  }

  //: 变体维度勾选切换：与商品级属性互斥清理（不猜测、不留脏值），并重建两个区域。
  function onVariationDimToggle(attr, checked) {
    const id = attr.attribute_id;
    const cache = currentVariationAttributeCache();
    const hasCachedValue = state.selected.some((member) => {
      const sku = member.sale_identity || member.internal_sku;
      return Object.prototype.hasOwnProperty.call(cache.values[sku] || {}, id);
    });
    const toggled = toggleVariationAttributeValue({
      attributeId: id, checked, selected: state.selected,
      existing: state.variationAttributes, sources: state.variationAttributeSources,
      cache: cache.values,
    });
    state.variationAttributes = toggled.values;
    state.variationAttributeSources = toggled.sources;
    cache.values = toggled.cache;
    state.variationSelectionInitialized = true;
    const context = optionalAiContext();
    if (state.variantDimensionChoices?.context !== context) state.variantDimensionChoices = { context, excluded: [] };
    state.variantDimensionChoices.excluded = state.variantDimensionChoices.excluded.filter((value) => value !== id);
    if (!checked) state.variantDimensionChoices.excluded.push(id);
    const wasDim = state.variationDims.indexOf(id) !== -1;
    if (checked && !wasDim) state.variationDims.push(id);
    if (!checked && wasDim) state.variationDims = state.variationDims.filter((d) => d !== id);
    if (checked && !hasCachedValue) {
      syncSelectionsFromContent();
      if (!isParisTarget()) {
        const variation = prefillVariantAttributesFromDimensions({
          schema: state.categorySchema,
          dims: state.variationDims,
          selected: state.selected,
          options: state.options,
          existing: state.variationAttributes,
          sources: state.variationAttributeSources,
          userProduct: isUserProduct(),
        });
        state.variationAttributes = variation.values;
        state.variationAttributeSources = variation.sources;
      }
      const sharedValue = typeof state.attributes[id] === "string" ? state.attributes[id] : "";
      const sharedSource = state.attributeSources[id] || (sharedValue.trim() ? "product" : "");
      if (sharedSource) {
        const shared = mergeSharedAttributeToVariants({
          attributeId: id, value: sharedValue, source: sharedSource, selected: state.selected,
          existing: state.variationAttributes, sources: state.variationAttributeSources,
        });
        state.variationAttributes = shared.values;
        state.variationAttributeSources = shared.sources;
        if (shared.conflicts.length) setNotice(
          `属性 ${id} 的商品级值未覆盖已有 SKU 值（${shared.conflicts.map((item) => item.sku).join("、")}），请核对。`, "editor");
      }
      applyVariantAiSuggestions();
      // 选中 SKU 维度后，将共享商品值转入空 SKU 行，再清除商品级字段。
      delete state.attributes[id];
      delete state.attributeSources[id];
      state.autoAttributes.delete(id);
    } else if (checked) {
      // A shared value added while unchecked may still be useful, but must not
      // remain duplicated in the product-level payload after restoring the SKU field.
      const sharedValue = typeof state.attributes[id] === "string" ? state.attributes[id] : "";
      const sharedSource = state.attributeSources[id] || (sharedValue.trim() ? "product" : "");
      if (sharedSource) {
        const shared = mergeSharedAttributeToVariants({
          attributeId: id, value: sharedValue, source: sharedSource, selected: state.selected,
          existing: state.variationAttributes, sources: state.variationAttributeSources,
        });
        state.variationAttributes = shared.values;
        state.variationAttributeSources = shared.sources;
      }
      delete state.attributes[id];
      delete state.attributeSources[id];
      state.autoAttributes.delete(id);
    } else {
      setNotice("取消后保留本次编辑值，再次勾选恢复；仅勾选的 SKU 属性参与提交。", "editor");
    }
    paintCategoryAttributes($("category-attributes"));
    if (isParisTarget()) paintParisVariantAttributes();
    const box = document.getElementById(`dim-${id}`);
    if (box) {
      box.checked = checked;
      box.focus({ preventScroll: false });
    }
  }

  //: 组合方式切换（新建草稿阶段可切换；既有草稿/计划锁定不可切）。切换清理不再有效的
  //: 每 SKU 变体值并重绘内容区，保证不留隐藏脏值；不做任何猜测/代填。
  function onModeSelected(nextMode) {
    if (isFixedBundle()) nextMode = "one_listing_per_sku";
    if (isUserProduct()) nextMode = "one_listing_per_sku";
    if (nextMode === state.modeValue) return;
    const hadVariation = state.variationDims.length > 0
      || Object.keys(state.variationAttributes).length > 0;
    state.modeValue = nextMode;
    const modeVariations = $("plan-mode-variations");
    const modePerSku = $("plan-mode-per-sku");
    if (modeVariations) modeVariations.checked = nextMode === "one_listing_with_variations";
    if (modePerSku) modePerSku.checked = nextMode === "one_listing_per_sku";
    if (modeChangeClearsVariationValues(nextMode, { userProduct: isUserProduct(), paris: isParisTarget() })) {
      // one_listing_per_sku 不使用每 SKU 变体组合（商品级属性语义保持）：清空并明示。
      state.variationDims = [];
      state.variationAttributes = {};
      state.variationAttributeSources = {};
      if (hadVariation) {
        setNotice("已切换到“每个 SKU 独立 Listing”：该模式不使用每 SKU 变体组合，先前按 SKU 填写的变体值已清除（不自动代填）；需要时请按商品级属性填写。", "editor");
      }
    }
    // 组合方式改变 MODEL 的确定性取值（合并 Listing=商品编码 / 独立 Listing=SKU 编码）：
    // 只重算上次自动预填的值；人工值（包括手动清空）严格保留。
    autoFillAttributesFromProduct();
    paintCategoryAttributes($("category-attributes"));
    updateModeLockUI();
  }

  //: 计划写请求体的商品级 attributes：显式清空 MODEL 时携带内部语义键
  //: MODEL_MODE=none（后端据此不注入默认值；不会作为渠道属性发送）。
  function modelAttributesForDraft() {
    const out = Object.assign({}, state.attributes);
    delete out.MODEL_MODE;
    if (state.modelCleared) {
      delete out.MODEL;
      out.MODEL_MODE = "none";
    }
    return out;
  }

  //: 当前草稿的最终逐 Listing MODEL 预览（与后端组合器同一确定性规则；
  //: 商品级已冻结 MODEL（人工/商品事实）时全部 Listing 用该值，否则合并 Listing 用
  //: 商品编码、独立 Listing 用各自 SKU 编码）。
  function effectiveModelPlan() {
    const attrs = state.attributes || {};
    const frozen = typeof attrs.MODEL === "string" ? attrs.MODEL.trim() : "";
    const members = state.selected || [];
    const bySku = {};
    if (state.modelCleared) {
      // 人工显式清空：不注入默认值，也不共享任何 MODEL（待补充/缺失提示）。
      return { source: "none", single: "", bySku };
    }
    if (frozen) {
      const source = state.attributeSources.MODEL || "manual";
      for (const member of members) bySku[member.internal_sku] = frozen;
      return { source, single: frozen, bySku };
    }
    const plan = channelModelPlan({
      mode: isUserProduct() ? "one_listing_with_variations" : state.modeValue,
      productKey: state.targetProductKey || (state.planView && state.planView.product_key) || "",
      members,
      facts: productFactsOf(state.workspace),
    });
    for (const row of plan.values) bySku[row.internal_sku] = row.model;
    return { source: plan.source, single: plan.single, bySku };
  }

  //: MODEL 确定性取值的中文提示（只描述取值规则，不写值）。
  function modelPlanNoteText() {
    const plan = effectiveModelPlan();
    if (plan.source === "none") {
      return "MODEL：你已显式清空，系统不会注入默认值；请在保存/确认前填写（否则校验会给出缺失提示）。";
    }
    if (plan.source === "product" || plan.source === "manual") {
      const from = plan.source === "manual" ? "人工修改" : "商品库";
      return `MODEL：使用已确认型号 ${plan.single || "（待补充）"}（${from}），全部 Listing 共用该显式值。`;
    }
    if (plan.source === "product_code") {
      return `MODEL：合并 Listing 使用商品编码 ${plan.single || "（商品编码缺失）"}。`;
    }
    if (plan.source === "sku_code") {
      return "MODEL：每个独立 Listing 使用各自 SKU 编码（确认前可在第 4 步复查每 SKU 值）。";
    }
    return "MODEL：缺少可映射型号且当前组合方式无默认编码，请手动填写（待补充）。";
  }

  //: 组合方式单选锁定提示（既有草稿/计划创建后不可改组合方式；新建保持可切换）。
  function updateModeLockUI() {
    const locked = !!state.planView || isUserProduct();
    const modeVariations = $("plan-mode-variations");
    const modePerSku = $("plan-mode-per-sku");
    if (modeVariations) modeVariations.disabled = locked;
    if (modePerSku) modePerSku.disabled = locked;
    fillText("plan-per-sku-label", isFixedBundle() ? "固定组合 · 一个销售成员"
      : isUserProduct() ? "同一商品系列 · 变体平铺" : "每个 SKU 独立 Listing");
    fillText("plan-per-sku-desc", isFixedBundle()
      ? "整套组成只对应一条销售行；下一步手动填写每套售价与销售套数。组件不会拆成多个 Listing。"
      : isUserProduct()
        ? "各 Style 的 SKU 平铺为系列变体；系统按新版接口逐项提交，并检查归组属性一致性。"
        : "所选每个 SKU 分别生成一个 Listing；属性按商品级填写。");
    const note = $("plan-mode-note");
    if (!note) return;
    if (isParisTarget()) {
      note.textContent = "Paris 商品属性与变体属性分别按官方 schema 填写；官方未提供必填规则的字段需要你核对渠道要求。";
      return;
    }
    if (isUserProduct()) {
      note.textContent = "该账号使用 User Products 模式。系列名称及品牌等共用属性统一填写；颜色、尺码、每包件数等可逐 SKU 填写。属性分区按官方 hierarchy 判断，最终归组以渠道返回结果为准。";
      return;
    }
    const base = isFixedBundle()
      ? "固定组合以完整组成作为一个销售成员；平台必填属性只按类目规则填写，不从首个组件推断。"
      : locked
      ? "该草稿/计划的组合方式已锁定（创建后不可修改，后端同样校验）。"
      : "每 SKU 变体属性值只在“一个 Listing 含全部所选变体”下使用；变体维度只来自官方 allow_variations 属性。";
    note.textContent = `${base} ${modelPlanNoteText()}`;
  }

  async function selectCategory(candidate, { skipParisFamily = false } = {}) {
    if (isParisTarget() && !skipParisFamily) return selectParisFamily(candidate);
    if (state.sizeGuidanceInFlight && candidate.category_id !== state.category?.category_id) {
      setNotice("尺码表写入正在处理中，完成或核对后再切换类目。", "editor");
      return;
    }
    if (state.categorySearchBusy || state.categoryRecommendationBusy || state.categorySearchTermSuggestionBusy) return;
    if (state.categoryRecommendationId && candidate.category_id !== state.categoryRecommendationId) {
      invalidateCategoryRecommendation();
    }
    const previousCategoryId = state.category ? state.category.category_id : "";
    const categoryChanged = previousCategoryId !== candidate.category_id;
    if (categoryChanged) {
      publishRecoveryContextChanged(state);
      invalidateOptionalAi();
      state.sizeGrids = { context: "", status: "idle", grids: [], required: false, error: "" };
      state.variationAttributeCache = null;
      if (!state.planView) state.variationSelectionInitialized = false;
    }
    state.category = { category_id: candidate.category_id, name: candidate.name || "" };
    schedulePublishRecovery(true);
    invalidateStaleListingCopy();
    syncCategorySearchControls();
    const accountKey = state.targetAccountKey || (state.planView && state.planView.channel_account_key);
    const host = $("category-attributes");
    if (!accountKey) return;
    // 同一类目已成功载入 Schema：只重绘，不重复请求（恢复草稿回第 2 步/重复点击）。
    const alreadyLoaded = !categoryChanged
      && state.loadedCategoryId === candidate.category_id
      && Array.isArray(state.categorySchema) && state.categorySchema.length > 0;
    if (alreadyLoaded) {
      paintCategoryAttributes(host);
      paintPackagingSelector();
      updateModeLockUI();
      void maybeAutoGenerateListingCopy();
      return;
    }
    // 恢复可能与发布资料的自动预填同时请求同一类目。等待原请求完成，
    // 否则恢复方会把“仍在加载”误判为失败并留在第 1 步。
    const loadKey = JSON.stringify([accountKey, candidate.category_id]);
    if (state.schemaLoadingFor === candidate.category_id) {
      const pending = categorySchemaLoads.get(loadKey);
      if (pending) await pending.promise;
      return;
    }
    // 防并发：同一类目正在请求时不重复发请求（change + click 双事件）。
    let resolveSchemaLoad;
    const schemaLoad = { promise: new Promise((resolve) => { resolveSchemaLoad = resolve; }) };
    categorySchemaLoads.set(loadKey, schemaLoad);
    state.schemaLoadingFor = candidate.category_id;
    syncAttributeAnalysisBusy();
    const request = ++categoryRequest;
    // 换类目 = 官方属性事实改变：旧类目的每 SKU 变体值不再有效，立即清理（不猜值、
    // 不留隐藏脏值），并在 Schema 载入期间隐藏变体区。
    const hadVariation = state.variationDims.length > 0
      || Object.keys(state.variationAttributes).length > 0;
    if (categoryChanged && hadVariation) {
      state.variationDims = [];
      state.variationAttributes = {};
    }
    if (categoryChanged) hideVariationPanel();
    clearNode(host);
    host.append(el("p", { class: "state-line muted", text: "正在载入官方属性 Schema…" }));
    try {
      const payload = await apiFetch(
        `/api/v1/channel/categories/${encodeURIComponent(candidate.category_id)}/attributes?channel_account_key=${encodeURIComponent(accountKey)}`);
      if (request !== categoryRequest || state.category?.category_id !== candidate.category_id || accountKey !== state.targetAccountKey) return;
      const data = requireObject(payload, "类目属性");
      if (isParisTarget() && (data.category_id !== candidate.category_id || !Array.isArray(data.attributes))) {
        throw new Error("Paris 官方商品属性与当前商品家族不匹配，请重试");
      }
      state.categorySchema = Array.isArray(data.attributes) ? data.attributes : [];
      if (isParisTarget()) {
        state.parisProductSchema = state.categorySchema.slice();
        state.categorySchema = [...state.parisProductSchema, ...state.parisVariantSchema];
      }
      state.loadedCategoryId = candidate.category_id;
      if (!isParisTarget() && !state.planView && usesSkuAttributes()) {
        if (state.options.length > 0) {
          const checked = new Set([...document.querySelectorAll(".member-check:checked")].map((node) => node.value));
          state.selected = state.options.filter((option) => checked.has(option.internal_sku)).map((option) => ({
            internal_sku: option.internal_sku, variant_key: option.variant_key, variant_id: option.variant_id,
            price: state.selected.find((m) => m.internal_sku === option.internal_sku)?.price || defaultPriceFor(option.internal_sku),
            qty: state.selected.find((m) => m.internal_sku === option.internal_sku)?.qty || "1",
            units: state.selected.find((m) => m.internal_sku === option.internal_sku)?.units || "1",
          }));
        }
        initializeVariationAttributeSelection();
      }
      autoFillAttributesFromProduct();
      if (isParisTarget()) {
        prefillParisProductFacts();
        prefillParisBrand();
      }
      // Schema 已更新：清理不再有效的变体值（同一类目重选时保留仍有效值；不代填）。
      const cleared = isParisTarget() ? [] : reconcileVariationToSchema();
      paintCategoryAttributes(host);
      paintPackagingSelector();
      updateModeLockUI();
      if (state.step === 2) void startOptionalAttributeAnalysis();
      void maybeAutoGenerateListingCopy();
      if (cleared.length > 0) {
        setNotice(`官方属性 Schema 已更新：${cleared.join("、")} 不再适用的每 SKU 变体值已清除（不自动代填），请重新填写。`, "editor");
      } else if (categoryChanged) {
        setNotice("类目已更新：已默认勾选可按 SKU 填写的官方属性。可取消不需要的字段。", "editor");
      }
      // Selection schedules a checkpoint before the async schema request so a
      // quick refresh keeps the chosen category. Once official attributes,
      // product-prefilled values, SKU dimensions, and the member context are
      // settled, replace that provisional checkpoint with the complete state.
      schedulePublishRecovery(false, true);
    } catch (err) {
      if (request !== categoryRequest || state.category?.category_id !== candidate.category_id) return;
      alertError(alertNode, (err && err.message) || "属性 Schema 加载失败");
      clearNode(host);
      host.append(el("p", { class: "state-line muted", text: "属性 Schema 加载失败。可保留当前类目并重试。" }),
        button("重试载入属性", "button button-ghost", () => { void selectCategory(candidate); }));
    } finally {
      if (state.schemaLoadingFor === candidate.category_id) state.schemaLoadingFor = "";
      resolveSchemaLoad();
      if (categorySchemaLoads.get(loadKey) === schemaLoad) categorySchemaLoads.delete(loadKey);
      syncAttributeAnalysisBusy();
      void maybeAutoGenerateListingCopy();
    }
  }

  function applySuggestion(text) {
    const target = $("category-search-input");
    if (!target) return;
    target.value = text;
    state.variationAttributeCache = null;
    state.variationSelectionInitialized = false;
    state.category = null;
    syncCategorySearchControls();
    state.categorySchema = [];
    state.loadedCategoryId = "";
    state.schemaLoadingFor = "";
    state.sizeGrids = { context: "", status: "idle", grids: [], required: false, error: "" };
    state.originalSizeGridId = "";
    state.attributes = {};
    state.attributeSources = {};
    state.autoAttributes = new Set();
    state.modelCleared = false;
    applyPackagingAttributeValues();
    // 采纳新搜索词 = 放弃当前类目：同时清理每 SKU 变体值并隐藏变体区（不猜值、不留脏值）。
    state.variationDims = [];
    state.parisVariantSelectionInitialized = false;
    state.variationAttributes = {};
    state.variationAttributeSources = {};
    paintVariationPanel();
    const host = $("category-attributes");
    clearNode(host);
    host.append(el("p", { class: "state-line muted", text: "搜索词已填入：请点击「搜索类目」后从官方候选中确认。" }));
    target.focus();
  }

  async function requestAiSuggestion() {
    if (state.categoryRecommendationBusy || state.categorySearchBusy || state.categorySearchTermSuggestionBusy) return false;
    const productRequest = productSelectionRequest;
    const accountKey = state.targetAccountKey || (state.planView && state.planView.channel_account_key);
    if (!accountKey) { setNotice("请先在第 1 步选择发布账号。", "editor"); return false; }
    const current = ($("category-search-input").value || "").trim();
    const initialTerms = $("category-recommendation-terms").value || "";
    const body = aiSuggestionBody("category_search_term", { channel_account_key: accountKey, current });
    const host = $("ai-suggestion-host");
    const requestId = ++categorySuggestionRequest;
    state.categorySearchTermSuggestionBusy = true;
    syncCategorySearchControls();
    const isCurrentRequest = () => requestId === categorySuggestionRequest
      && accountKey === state.targetAccountKey
      && productRequest === productSelectionRequest
      && current === ($("category-search-input").value || "").trim()
      && initialTerms === ($("category-recommendation-terms").value || "");
    host.hidden = false;
    clearNode(host);
    host.append(el("p", { class: "ai-suggestion-title", text: "VLM 类目搜索词建议（仅供采纳；不代填正式类目）" }));
    host.append(el("p", { class: "state-line muted", text: "正在请求类目搜索词建议…" }));
    try {
      const payload = await apiFetch(CHANNEL_API.aiSuggestions(), { method: "POST", body });
      if (!isCurrentRequest()) return false;
      const data = requireObject(payload, "VLM 建议");
      const suggestions = Array.isArray(data.suggestions) ? data.suggestions : [];
      clearNode(host);
      if (suggestions.length === 0) {
        host.append(el("p", { class: "state-line muted", text: "暂无可用建议，请稍后重试或手动输入搜索词。" }));
        return false;
      }
      clearAiSuggestedCategoryTerms();
      appendAiSuggestedCategoryTerms(suggestions);
      clearNode(host);
      for (const text of suggestions) {
        if (typeof text !== "string" || text.length === 0 || text.length > 200) continue;
        const row = el("div", { class: "suggestion-row" }, [
          el("span", { text: text }),
          button("采纳", "", () => applySuggestion(text)),
        ]);
        host.append(row);
      }
      host.append(el("p", { class: "ai-note", text: "有效建议词已加入逐词查询框，可编辑或移除；每个关键词都会参与类目查询。" }));
      return true;
    } catch (err) {
      if (!isCurrentRequest()) return false;
      alertError(alertNode, (err && err.message) || "VLM 建议请求失败");
      clearNode(host);
      host.append(el("p", { class: "state-line muted", text: "搜索词建议暂不可用；已输入的关键词仍保留，可继续分析或手动修改。" }));
      host.hidden = false;
      return false;
    } finally {
      if (requestId === categorySuggestionRequest) {
        state.categorySearchTermSuggestionBusy = false;
        syncCategorySearchControls();
      }
    }
  }

  async function analyzeRecommendedCategory() {
    if (state.categorySearchBusy || state.categoryRecommendationBusy || state.categorySearchTermSuggestionBusy) return;
    const context = {
      accountKey: state.targetAccountKey,
      productKey: state.targetProductKey,
      revision: state.targetRevision,
      selectionRequest: productSelectionRequest,
    };
    const isCurrentContext = () => context.accountKey === state.targetAccountKey
      && context.productKey === state.targetProductKey
      && context.revision === state.targetRevision
      && context.selectionRequest === productSelectionRequest;
    const query = $("category-search-input");
    if (!query.value.trim()) {
      const facts = productFactsOf(state.workspace);
      const productName = facts.name || (typeof state.workspace?.product_name === "string"
        ? state.workspace.product_name.trim() : "");
      if (!productName || productName.length > 200) {
        setNotice(productName
          ? "商品名称超过搜索词长度限制，请编辑为不超过 200 字的搜索词。"
          : "商品名称不可用，请输入一个类目搜索词。", "editor");
        return;
      }
      query.value = productName;
    }
    const status = $("category-recommendation-status");
    if (status) { status.hidden = false; status.textContent = "正在整理搜索词建议…"; }
    await requestAiSuggestion();
    if (!isCurrentContext()) return;
    if (state.targetAccountKey && state.targetProductKey && state.targetRevision) {
      await requestCategoryRecommendation();
    } else if (status) {
      status.textContent = "请先选择账号和商品，再分析推荐类目。";
    }
  }

  $("category-search-btn").addEventListener("click", searchCategories);
  $("category-search-input").addEventListener("input", invalidateCategorySearch);
  $("category-recommendation-terms").addEventListener("input", invalidateCategoryRecommendation);
  syncCategorySearchControls();
  $("category-ai-suggest").addEventListener("click", requestAiSuggestion);
  $("category-ai-recommend").addEventListener("click", analyzeRecommendedCategory);
  $("paris-category-select")?.addEventListener("change", (event) => selectParisClassification(event.target.value));
  $("paris-family-search")?.addEventListener("input", () => {
    paintParisFamilyOptions(parisFamilyCandidateRows, parisFamilyCandidateSearchTime, state.categoryRecommendationId);
  });
  $("paris-review-category-assistance")?.addEventListener("click", focusParisCategoryAssistance);
  $("paris-categories-retry")?.addEventListener("click", () => { void loadParisCategories(); });
  $("paris-pricing-retry")?.addEventListener("click", () => { void loadParisPricingOptions(); });
  $("paris-store-price-select")?.addEventListener("change", (event) => {
    changeParisPrimaryStore(event.target.value || "");
  });
  $("paris-price-type-select")?.addEventListener("change", (event) => {
    state.parisPricing.priceTypeId = event.target.value || "";
    paintSteps();
    if (state.step === 4) paintStep4();
  });
  $("paris-same-price")?.addEventListener("change", (event) => {
    state.parisPricing.samePrice = event.target.checked;
    paintParisPricingOptions();
    paintSteps();
    if (state.step === 4) paintStep4();
  });
  $("paris-description-attribute-select")?.addEventListener("change", (event) => {
    state.parisDescriptionAttributeId = event.target.value || "";
    paintParisDescriptionMapping();
    paintCategoryAttributes($("category-attributes"));
    paintSteps();
    if (state.step === 4) paintStep4();
  });

  // 第 3 步输入变化收集（只更新受影响单元格与合计，避免重建输入框打断输入）
  document.addEventListener("input", (event) => {
    const node = event.target;
    if (!node || !node.dataset || !node.dataset.field || !node.dataset.sku) return;
    const member = state.selected.find((m) => (m.sale_identity || m.internal_sku) === node.dataset.sku);
    if (!member) return;
    member[node.dataset.field] = node.value;
    if (node.dataset.field === "price") syncParisOverrideFallbacks();
    if (node.dataset.field === "price") {
      delete state.priceSaveErrors[member.internal_sku];
      node.removeAttribute("aria-invalid");
      node.removeAttribute("aria-describedby");
      node.closest(".numeric-cell")?.querySelector(".alert-error")?.remove();
      if (state.priceSaveNotice) { state.priceSaveNotice = ""; setNotice(""); }
      const status = $("plan-price-save-status");
      if (status) status.textContent = "";
    }
    if (node.dataset.field === "qty" || node.dataset.field === "units") {
      updateUnitsCell(member);
    }
  });
  document.addEventListener("change", (event) => {
    const node = event.target;
    if (!node) return;
    if (node.classList && node.classList.contains("member-check")) {
      const focusSku = node.value;
      syncSelectionsFromContent();
      // Rebuild the member block so an equivalent-SKU conflict appears as soon
      // as a second candidate is checked. Restore focus to the edited checkbox
      // after the rebuild so keyboard selection is not interrupted.
      paintMembersTable();
      const focused = [...document.querySelectorAll(".member-check")]
        .find(input => input.value === focusSku);
      focused?.focus?.();
      // 成员变化后重建每 SKU 变体表格（残留值已在 syncSelectionsFromContent 清理；
      // 新成员的各维度值需用户填写，校验会阻止保存直到填齐）。
      if (Array.isArray(state.categorySchema) && state.categorySchema.length > 0) {
        paintVariationPanel();
      }
      if (isParisTarget()) paintParisVariantAttributes();
      return;
    }
    if (node.id === "plan-mode-variations" || node.id === "plan-mode-per-sku") {
      const nextMode = node.id === "plan-mode-variations"
        ? "one_listing_with_variations" : "one_listing_per_sku";
      onModeSelected(nextMode);
    }
    if (node.id === "plan-hero-select") {
      syncSelectionsFromContent();
      publishRecoveryContextChanged(state);
      state.heroRef = node.value || "";
      paintMembersTable();
      invalidateOptionalAi();
      if (state.step === 2 && state.category && state.categorySchema.length > 0) {
        paintCategoryAttributes($("category-attributes"));
        void startOptionalAttributeAnalysis();
      }
    }
  });
  document.addEventListener("click", (event) => {
    const buttonNode = event.target && event.target.closest
      ? event.target.closest(".sku-group-toggle") : null;
    if (!buttonNode) return;
    event.preventDefault();
    const groupId = buttonNode.dataset.skuGroup;
    const rows = [...document.querySelectorAll(`tr[data-sku-group="${CSS.escape(groupId || "")}"] .member-check`)]
      .filter((node) => !node.disabled);
    const shouldCheck = rows.some((node) => !node.checked);
    rows.forEach((node) => { node.checked = shouldCheck; });
    syncSelectionsFromContent();
    if (Array.isArray(state.categorySchema) && state.categorySchema.length > 0) paintVariationPanel();
    if (isParisTarget()) paintParisVariantAttributes();
    buttonNode.textContent = shouldCheck ? "取消本组" : "全选本组";
  });

  // ----- 恢复既有计划 / 新计划初始化 -----
  function fromPlanView(plan) {
    clearAllCategoryRecommendationTerms();
    state.planView = plan;
    state.publishContext = null;
    state.planId = plan.plan_id;
    state.variationSelectionInitialized = true;
    state.variationAttributeCache = null;
    state.targetAccountKey = plan.channel_account_key;
    state.targetProductKey = plan.product_key;
    state.targetRevision = plan.source_revision_id;
    state.packagingId = plan.packaging_id || null;
    state.packagingVersion = plan.packaging_version ?? null;
    state.packagingKind = (plan.members || []).some((member) => member.packaging_kind === "fixed_bundle")
      ? "fixed_bundle" : (state.packagingId ? "uniform_multi_pack" : null);
    state.packagingUnits = plan.units_per_sale ?? null;
    state.modeValue = plan.listing_mode;
    state.selected = (plan.members || []).map((m) => ({
      internal_sku: m.internal_sku,
      variant_key: m.variant_key,
      packaging_kind: m.packaging_kind || null,
      sale_identity: m.sale_identity || null,
      packaging_name: m.packaging_name || null,
      components: Array.isArray(m.components) ? m.components.map((component) => ({ ...component })) : [],
      hero_sha256: m.hero_sha256 || null,
      detail_sha256s: Array.isArray(m.detail_sha256s) ? [...m.detail_sha256s] : [],
      price: String(m.price_clp),
      qty: String(m.publish_quantity),
      units: String(m.units_per_sale),
    }));
    // A restored draft owns its member set even when it currently has no rows.
    memberSelectionInitialized = true;
    state.heroRef = (plan.hero_version_refs || [])[0] || "";
    state.category = plan.content ? { category_id: plan.content.category_id, name: plan.content.category_id } : null;
    state.parisClassification = plan.content?.paris_classification
      && typeof plan.content.paris_classification.category_id === "string"
      ? { category_id: plan.content.paris_classification.category_id, name: "", path: "" } : null;
    state.parisDescriptionAttributeId = typeof plan.content?.paris_description_attribute_id === "string"
      ? plan.content.paris_description_attribute_id : "";
    const savedParisPricing = plan.content?.paris_pricing || {};
    const storePriceId = typeof savedParisPricing.store_price_id === "string" ? savedParisPricing.store_price_id : "";
    const priceOverrides = sanitizeParisPriceOverrides(savedParisPricing.price_overrides);
    const additionalStorePriceIds = Array.isArray(savedParisPricing.additional_store_price_ids)
      ? savedParisPricing.additional_store_price_ids.filter((id) => isOpaqueToken(id) && id !== storePriceId) : [];
    state.parisPricing = { ...state.parisPricing,
      status: "idle", eligibilityCategoryId: "", eligibleChannelIds: [], eligibleStoreIds: [], loadingCategoryId: "", loadingPromise: null,
      stores: [], priceTypes: [],
      storePriceId,
      priceTypeId: typeof savedParisPricing.price_type_id === "string" ? savedParisPricing.price_type_id : "",
      selectedStorePriceIds: [...new Set([storePriceId, ...additionalStorePriceIds].filter(isOpaqueToken))],
      siteSelectionInitialized: Boolean(storePriceId),
      samePrice: Object.keys(priceOverrides).length === 0, priceOverrides };
    paintParisPricingOptions();
    state.categorySchema = [];
    state.loadedCategoryId = "";
    state.schemaLoadingFor = "";
    state.attributes = plan.content && plan.content.attributes
      ? Object.assign({}, plan.content.attributes) : {};
    state.originalSizeGridId = typeof state.attributes.SIZE_GRID_ID === "string" ? state.attributes.SIZE_GRID_ID.trim() : "";
    // 服务端草稿值 = 已存权威值：全部视为“人工/已存”，预填不得覆盖（包括空）。
    state.attributeSources = {};
    state.autoAttributes = new Set();
    // 内部 MODEL_MODE 语义：显式清空（none）不在表单属性里；单独恢复标志。
    state.modelCleared = state.attributes.MODEL_MODE === "none";
    delete state.attributes.MODEL_MODE;
    // S7-01x：以服务端为权威恢复每 SKU 变体属性组合（不自动选择维度、不做任何猜测）。
    const memberSkus = state.selected.map((m) => m.internal_sku);
    const loadedVariation = variationAttrsOf(plan.content && plan.content.variation_attributes);
    state.parisVariantSelectionInitialized = true;
    if (isFixedBundle()) {
      // 固定组合没有 physical SKU 变体行，但仍可能携带平台对整套销售成员要求的
      // 属性。按 sale_identity 单独恢复，避免刷新后保存草稿时静默丢掉合法属性。
      const saleIdentity = state.selected[0]?.sale_identity;
      state.variationDims = variationDimsUnion(loadedVariation, saleIdentity ? [saleIdentity] : []);
      state.variationAttributes = {};
      state.variationAttributeSources = {};
      if (saleIdentity && loadedVariation[saleIdentity]) {
        state.variationAttributes[saleIdentity] = Object.assign({}, loadedVariation[saleIdentity]);
        state.variationAttributeSources[saleIdentity] = Object.fromEntries(
          Object.keys(loadedVariation[saleIdentity]).map((id) => [id, "manual"]),
        );
      }
    } else if (usesSkuAttributes()) {
      state.variationDims = variationDimsUnion(loadedVariation, memberSkus);
      state.variationAttributes = {};
      state.variationAttributeSources = {};
      for (const sku of memberSkus) {
        if (loadedVariation[sku]) {
          state.variationAttributes[sku] = Object.assign({}, loadedVariation[sku]);
          state.variationAttributeSources[sku] = Object.fromEntries(Object.keys(loadedVariation[sku]).map((id) => [id, "manual"]));
        }
      }
      // 互斥归一：已作变体维度的属性不得同时残留于商品级 attributes（维度为准，不猜值）。
      for (const dim of state.variationDims) delete state.attributes[dim];
    } else {
      // one_listing_per_sku 不要求变体组合（保持商品级语义）：草稿中残留变体值不保留。
      state.variationDims = [];
      state.variationAttributes = {};
      state.variationAttributeSources = {};
      if (Object.keys(loadedVariation).length > 0) {
        setNotice("该草稿为“每个 SKU 独立 Listing”：不使用每 SKU 变体组合，草稿中多余的变体值在保存时不会保留；请按商品级属性填写。", "editor");
      }
    }
    state.title = plan.content ? plan.content.title : "";
    state.description = plan.content ? plan.content.description : "";
  }

  async function initResume() {
    const hydrationStatus = $("plan-hydration-status");
    if (hydrationStatus) {
      hydrationStatus.hidden = false;
      hydrationStatus.textContent = "正在恢复草稿原资料…";
    }
    wizard.hidden = true;
    const payload = await apiFetch(CHANNEL_API.plan(state.planId));
    const data = requireObject(payload, "计划数据");
    const plan = data.plan || null;
    // S7-01o2：草稿恢复时读取 GET 返回的 data.media_preparation（安全计数；窗口外
    // null），由 paintMediaPrep 绘制未准备/正在处理/已就绪/确定失败/结果未知。
    state.mediaPrep = mediaPrepOf(data.media_preparation);
    const identity = document.getElementById("plan-identity");
    identity.removeAttribute("aria-busy");
    if (!plan) {
      setNotice("未找到该 Listing Plan，可能已被删除。", "editor");
      fillText("plan-title-head", "计划不存在");
      return;
    }
    fromPlanView(plan);
    if (plan.status === "draft") await loadRecoveryPreview({ captureContent: false });
    if (state.workDraftId && plan.status === "draft") {
      try {
        const draftPayload = await apiFetch(CHANNEL_API.planDraft(state.workDraftId));
        const linkedDraft = requireObject(draftPayload, "服务端填写草稿").draft;
        if (!linkedDraft || linkedDraft.status !== "linked" || linkedDraft.plan_id !== plan.plan_id
            || linkedDraft.account_key !== plan.channel_account_key || linkedDraft.product_key !== plan.product_key) {
          throw new Error("填写草稿与当前计划不匹配，未恢复未保存内容。");
        }
        if (linkedDraft.editable !== true) { caps.canWrite = false; caps.canPublish = false; }
        state.workDraftVersion = linkedDraft.version;
        state.workDraftSnapshot = linkedDraft.snapshot;
        state.workDraftLinked = true;
      } catch (err) {
        setNotice(err instanceof Error ? err.message : "服务端填写草稿读取失败。", "editor");
        state.workDraftId = "";
      }
    }
    if (plan.channel === "paris") void loadParisPricingOptions(plan.channel_account_key,
      state.parisClassification?.category_id || "");
    renderPlanIdentity(plan);
    if (plan.status !== "draft") {
      if (hydrationStatus) hydrationStatus.hidden = true;
      wizard.hidden = true;
      readonlyReview.hidden = false;
      renderReadonlyReview(plan);
      restorePlanProgress(data.progress, { focus: true, resetAttempts: true });
      void loadSourceRecovery();
      if (plan.status === "blocked_price_changed") {
        setNotice("价格阻断：确认后售价已变化，原计划不执行。可克隆为新草稿后重新确认（发布者）。", "editor");
      } else if (plan.status === "canceled" || plan.status === "partially_canceled") {
        setNotice(`该计划已${planStatusZh(plan.status)}（${plan.canceled_reason || "未提供原因"}），只读复查。`, "editor");
      } else {
        setNotice(`该计划已确认（确认即冻结 payload），只读复查。`, "editor");
      }
      return;
    }
    // 草稿：载入商品上下文后进入向导
    renderPlanIdentity(plan);
    setNotice("继续编辑草稿：修改后请保存草稿；发布者确认后即冻结。", caps.canWrite ? "editor" : "");
    if (!caps.canWrite) {
      if (hydrationStatus) hydrationStatus.hidden = true;
      wizard.hidden = true;
      readonlyReview.hidden = false;
      renderReadonlyReview(plan);
      return;
    }
    const isParisRecovery = plan.channel === "paris" && recoveryPreview.status !== "ordinary";
    if (hydrationStatus) hydrationStatus.textContent = "正在恢复账号、商品、媒体与已保存内容…";
    state.accounts = [];
    state.targetAccountKey = plan.channel_account_key;
    state.targetProductKey = plan.product_key;
    state.targetRevision = plan.source_revision_id;
    state.accountCheckReady = false;
    state.productLoaded = false;
    populateAccountSelectFromPlan(plan);
    populateProductSelect([{ product_key: plan.product_key }]);
    $("plan-product-select").value = plan.product_key;
    $("plan-account-select").disabled = true;
    $("plan-product-select").disabled = true;
    const hint = $("step-1-target");
    hint.textContent = `目标已锁定：${channelZh(plan.channel)} 账号 ${plan.channel_account_key} · 商品 ${plan.product_key} · 来源 Revision ${plan.source_revision_id}`;
    try {
      const accountsPayload = requireObject(await apiFetch(CHANNEL_API.accounts()), "账号列表");
      state.accounts = Array.isArray(accountsPayload.accounts) ? accountsPayload.accounts : [];
      state.targetAccount = state.accounts.find((item) => item.channel_account_key === plan.channel_account_key) || null;
      if (!state.targetAccount || state.targetAccount.channel !== plan.channel || state.targetAccount.status !== "enabled") {
        throw new Error("计划账号当前不可用，未恢复可编辑上下文。");
      }
      const checkPayload = requireObject(await apiFetch(CHANNEL_API.accountCheck(plan.channel_account_key)), "账号检查");
      const check = checkPayload.account?.check;
      if (!check || check.ok !== true || (plan.channel === "mercado_libre"
          && !["legacy", "user_product"].includes(check.publishing_model))) {
        throw new Error("渠道账号检查未通过，未恢复可编辑上下文。");
      }
      state.targetAccount = { ...state.targetAccount, check };
      state.accountCheckReady = true;
    } catch (err) {
      state.accountCheckReady = false;
      setNotice(err instanceof Error ? err.message : "渠道账号检查失败；填写内容不会自动保存。", "editor");
    }
    // 载入媒体上下文以渲染可编辑内容（失败不阻断读取草稿已保存字段）
    const publishContextRequest = apiFetch(CHANNEL_API.publishContext(plan.product_key, plan.channel_account_key))
      .then((p) => requireObject(p, "已发布资料"))
      .catch(() => ({ product_key: plan.product_key, channel_account_key: plan.channel_account_key, sources: [], unavailable: true }));
    try {
      const [ws, heroes] = await Promise.all([
        apiFetch(MEDIA_API.workspace(plan.product_key)).then((p) => requireObject(p, "商品工作区")),
        apiFetch(MEDIA_API.heroVersions(plan.product_key)).then((p) => requireHeroVersions(p)),
      ]);
      state.workspace = ws;
      state.productLoaded = true;
      if (typeof ws.revision_id === "string" && ws.revision_id) state.targetRevision = ws.revision_id;
      state.heroes = heroes;
      try {
        state.packagings = await loadPackagings(plan.product_key);
      } catch {
        state.packagings = [];
        state.packagingUnavailable = true;
      }
      const selectedPackaging = state.packagings.find((item) => item.packaging_id === state.packagingId);
      if (selectedPackaging && (!state.packagingVersion || selectedPackaging.version === state.packagingVersion)) {
        state.packagingUnits = selectedPackaging.units_per_sale;
      }
      const currentPackaging = selectedPackaging && (!state.packagingVersion || selectedPackaging.version === state.packagingVersion)
        ? selectedPackaging : null;
      if (currentPackaging) state.packagingKind = currentPackaging.kind || "uniform_multi_pack";
      setPackagingAttributes(currentPackaging);
      state.options = skuOptionsOf(ws);
      if (currentPackaging && currentPackaging.kind !== "fixed_bundle") state.options = state.options.filter((option) => currentPackaging.internal_skus.includes(option.internal_sku));
      paintPackagingSelector();
      // 勾选与草稿成员一致的 SKU；找不到的 SKU 保留在 selected（服务器仍权威）
      const known = new Set(state.options.map((o) => o.internal_sku));
      for (const member of state.selected) {
        if (!known.has(member.internal_sku)) {
          state.options.push({
            variant_id: "", variant_key: member.variant_key,
            style_name: "", style_key: "", dimensions: {},
            internal_sku: member.internal_sku,
          });
        }
      }
      paintContent();
      preselectFromDraft();
      await loadParisMeasurements(plan.product_key, state.targetRevision);
    } catch (err) {
      state.productLoaded = false;
      // 媒体上下文不可用：仍允许以已保存草稿字段复查/保存
      state.options = [];
      paintMembersTable();
      const heroSel = $("plan-hero-select");
      clearNode(heroSel);
      heroSel.append(el("option", { value: state.heroRef, text: state.heroRef || "（无）" }));
      heroSel.disabled = true;
      preselectFromDraft();
    }
    state.publishContext = await publishContextRequest;
    paintPublishedContext();
    // 恢复草稿：显式载入已有类目的官方 Schema（否则属性区停留在“选中候选类目后载入”），
    // 已存属性在预填中作为人工/权威值受保护（不覆盖）。载入失败只给中文提示，不阻断。
    if (state.category && isOpaqueToken(state.category.category_id)) {
      await selectCategory(state.category);
      if (!isParisTarget()) {
        try {
          await restoreExplicitSizeGrid();
          if (restoreFixedBundleSizeFromPublishedComponents()) paintCategoryAttributes($("category-attributes"));
          clearResolvedSchemaSizeNotice();
        } catch (err) {
          setNotice("尺码表自动恢复失败：" + (err?.message || "可稍后重试查询") + "。已保留已有行 ID。", "editor");
        }
      }
    }
    const gridId = (usesSkuAttributes() || isFixedBundle()) && typeof state.attributes.SIZE_GRID_ID === "string"
      ? state.attributes.SIZE_GRID_ID.trim() : "";
    const gridRowProblems = sizeGridRowProblemSkus(
      gridId, state.variationAttributes, state.selected,
    );
    if (gridRowProblems.length > 0 && !isParisRecovery) {
      gotoStep(2);
      setNotice(isFixedBundle()
        ? "整套适用尺码待填写：请在「发布内容」的尺码表设置中选择一行。"
        : `尺码表行 ID 待填写：已定位到「发布内容」底部的「变体属性（每 SKU 值）」；请补齐 ${gridRowProblems.length} 个 SKU。`, "editor");
    } else {
      gotoStep(isParisRecovery ? 2 : recoveryPreview.status === "ready" ? 2 : 4, { restoring: true });
    }
    if (state.workDraftSnapshot && caps.canWrite) {
      recoveryRestoreSettled = true;
      await restorePublishRecoverySettled();
    }
    if (isParisRecovery) {
      state.parisRecoveryCategoryPicker = true;
      wizard.hidden = false;
      if (hydrationStatus) {
        hydrationStatus.hidden = recoveryPreview.status === "ready";
        if (recoveryPreview.status !== "ready") {
          clearNode(hydrationStatus);
          hydrationStatus.append(el("span", { text: "恢复状态尚未读取成功；原计划身份和已保存内容已保留。" }),
            button("重试恢复读取", "button button-ghost", () => { void initResume(); }));
        }
      }
      const title = typeof state.title === "string" ? state.title.trim() : "";
      if (title && title.length <= 200) $("category-search-input").value = title;
      gotoStep(2, { restoring: true });
      void requestCategoryRecommendation();
    } else {
      wizard.hidden = false;
      if (hydrationStatus) hydrationStatus.hidden = true;
    }
  }

  function populateAccountSelectFromPlan(plan) {
    const select = $("plan-account-select");
    clearNode(select);
    select.append(el("option", { value: plan.channel_account_key,
      text: `${plan.channel_account_key}（${channelZh(plan.channel)}）` }));
  }

  function preselectFromDraft() {
    for (const input of document.querySelectorAll(".member-check")) {
      input.checked = state.selected.some((s) => s.internal_sku === input.value);
    }
    const heroSel = $("plan-hero-select");
    if (state.heroRef) {
      const matches = [...heroSel.options].filter((o) => o.value === state.heroRef);
      if (matches.length === 0) {
        heroSel.append(el("option", { value: state.heroRef, text: `${state.heroRef}（草稿中引用）` }));
      }
      heroSel.value = state.heroRef;
    }
    $("plan-mode-variations").checked = state.modeValue === "one_listing_with_variations";
    $("plan-mode-per-sku").checked = state.modeValue === "one_listing_per_sku";
    updateModeLockUI();
    $("plan-title-input").value = state.title;
    $("plan-description-input").value = state.description;
    if (state.category) {
      const catHost = $("category-candidates");
      clearNode(catHost);
      catHost.append(el("p", { class: "hint muted", text: "" }, [
        document.createTextNode(`已确认类目：`),
        el("span", { class: "mono", text: state.category.category_id }),
      ]));
      paintChecks();
    }
    syncSelectionsFromContent();
  }

  function renderPlanIdentity(plan) {
    document.getElementById("plan-identity").removeAttribute("aria-busy");
    fillText("plan-title-head",
      plan.status === "draft" ? `上架计划 ${plan.plan_id}` : `上架计划 ${plan.plan_id}（${planStatusZh(plan.status)}）`);
    fillText("plan-account-label", `${channelZh(plan.channel)} · ${plan.channel_account_key}`);
    fillText("plan-product-label", plan.product_key);
    fillText("plan-revision", plan.source_revision_id);
    fillText("plan-updated", formatDateTime(plan.updated_at || plan.created_at));
    const statusCell = document.getElementById("plan-status");
    clearNode(statusCell);
    statusCell.append(chip(planStatusZh(plan.status), planTone(plan.status)));
  }

  //: 只读复查页的“克隆为草稿”动作（价格阻断计划；仅 Publisher/Admin）。
  function bindCloneAction(plan) {
    const host = $("plan-review-content");
    const row = el("p", { class: "button-row" });
    const cloneBtn = button("克隆为新草稿并编辑", "", async () => {
      if (state.inFlight) return;
      state.inFlight = true;
      cloneBtn.disabled = true;
      clearAlert(alertNode);
      try {
        liveStatus(live, "正在克隆为新草稿…");
        const payload = await apiFetch(CHANNEL_API.plans(),
          { method: "POST", body: { clone_of_plan_id: plan.plan_id } });
        const data = requireObject(payload, "克隆计划");
        const newPlan = data.plan || null;
        if (newPlan && isOpaqueToken(newPlan.plan_id)) {
          window.location.assign(`/channel/plans/${encodeURIComponent(newPlan.plan_id)}`);
          return;
        }
        setNotice("克隆未返回新计划，请刷新后重试。", "editor");
      } catch (err) {
        alertError(alertNode, (err && err.message) || "克隆失败");
      } finally {
        state.inFlight = false;
        cloneBtn.disabled = false;
        clearLiveStatus(live);
      }
    });
    row.append(el("span", { class: "hint muted", text: "价格阻断：确认后售价已变化，原计划不执行、不改写。克隆得到新草稿后可重新确认（数值由你重新填写）。" }), cloneBtn);
    host.append(row);
  }

  function renderReadonlyReview(plan) {
    const host = $("plan-review-content");
    clearNode(host);
    const dl = el("dl", { class: "identity-meta" });
    for (const row of planReviewSummary(plan)) {
      dl.append(el("div", { class: "meta-cell" },
        [el("dt", { text: row.label }), el("dd", { text: row.value })]));
    }
    host.append(dl);
    const checks = el("ul", { class: "check-list" });
    for (const row of planCheckRows(plan.validation)) {
      checks.append(el("li", { class: "check-item" }, [
        chip(row.pending ? "待校验" : row.ok ? "通过" : "未通过", row.pending ? "neutral" : row.ok ? "ok" : "error"),
        el("span", { text: row.text }),
        row.time ? el("span", { class: "muted", text: row.time }) : null,
      ]));
    }
    host.append(el("div", { class: "block" }, [el("h3", { class: "block-title", text: "校验结果" }), checks]));
    if (plan.status === "blocked_price_changed" && caps.canPublish) {
      bindCloneAction(plan);
    }
  }

  async function initNew() {
    const identity = document.getElementById("plan-identity");
    identity.removeAttribute("aria-busy");
    fillText("plan-title-head", "新建 Listing Plan");
    fillText("plan-status", "草稿 · 尚未保存");
    fillText("plan-updated", "—");
    wizard.hidden = false;
    if (!state.workDraftId && !isOpaqueToken(state.workDraftCreateKey)) {
      state.workDraftCreateKey = newOpaqueId();
      const url = new URL(window.location.href);
      url.searchParams.set("draft_key", state.workDraftCreateKey);
      history.replaceState(null, "", `${url.pathname}${url.search}`);
    }
    updateModeLockUI();
    // Packaging cards render before the asynchronous account list resolves, so
    // bind their selector before the user can choose one.
    $("plan-packaging-select")?.addEventListener("change", (event) => onPackagingChanged(event.currentTarget.value));
    // The product-detail entry already identifies the product. Start its
    // account-independent reads while the account list is loading.
    if (preselectProduct && isOpaqueToken(preselectProduct)) {
      ensureKnownProductOption(preselectProduct);
      void onProductSelected(preselectProduct);
    }
    try {
      await loadAccounts();
      populateAccountSelect();
    } catch (err) {
      const select = $("plan-account-select");
      clearNode(select);
      select.append(el("option", { value: "", text: "账号列表加载失败" }));
      select.disabled = true;
      alertError(alertNode, (err && err.message) || "账号列表加载失败");
      return;
    }
    let serverDraft = null;
    if (state.workDraftId) {
      try {
        const response = await apiFetch(CHANNEL_API.planDraft(state.workDraftId));
        serverDraft = requireObject(response, "服务端填写草稿").draft;
        if (!serverDraft || serverDraft.draft_id !== state.workDraftId
            || !isOpaqueToken(serverDraft.account_key) || !isOpaqueToken(serverDraft.product_key)) {
          throw new Error("服务端填写草稿身份无效。");
        }
        if (serverDraft.status === "linked" && isOpaqueToken(serverDraft.plan_id)) {
          window.location.replace(`/channel/plans/${encodeURIComponent(serverDraft.plan_id)}?draft_id=${encodeURIComponent(serverDraft.draft_id)}`);
          return;
        }
        if (serverDraft.status !== "draft") throw new Error("服务端填写草稿状态无法恢复。");
        if (serverDraft.editable !== true) {
          caps.canWrite = false;
          caps.canPublish = false;
        }
        state.workDraftVersion = serverDraft.version;
        state.workDraftSnapshot = serverDraft.snapshot;
        fillText("plan-status", "填写草稿 · 已保存到服务端");
        fillText("plan-updated", formatDateTime(serverDraft.updated_at));
        state.targetProductKey = serverDraft.product_key;
      } catch (err) {
        alertError(alertNode, err instanceof Error ? err.message : "服务端填写草稿读取失败。");
        return;
      }
    }
    if (!caps.canWrite) {
      setNotice(serverDraft && serverDraft.editable === false
        ? "此填写草稿由其他用户创建；你可以查看，但不能修改或保存。"
        : "当前为只读角色：不能创建或编辑上架计划。", "editor");
      wizard.hidden = true;
      readonlyReview.hidden = false;
      const host = $("plan-review-content");
      clearNode(host);
      host.append(el("p", { class: "state-line", text: "新建或编辑上架计划需要编辑者及以上角色（后端同样校验）。" }));
      return;
    }
    const accountSelect = $("plan-account-select");
    const loadSelectedAccount = async (accountKey) => {
      if (state.sizeGuidanceInFlight && accountKey !== state.targetAccountKey) {
        accountSelect.value = state.targetAccountKey;
        setNotice("尺码表或新草稿写入正在处理中，完成或核对后再切换账号。", "editor");
        return;
      }
      setNotice("");
      if (!accountKey) {
        try { await onAccountSelected(""); }
        finally { recoveryRestoreSettled = true; }
        return;
      }
      try {
        const accountPromise = onAccountSelected(accountKey);
        const knownProduct = state.targetProductKey || (preselectProduct && isOpaqueToken(preselectProduct) ? preselectProduct : "");
        if (knownProduct) {
          ensureKnownProductOption(knownProduct);
          if (!state.productLoaded) await onProductSelected(knownProduct);
        }
        const selected = await accountPromise;
        if (!selected || state.targetAccountKey !== accountKey) return;
        if (state.productLoaded && !state.publishContextReady) {
          await loadPublishedContextForSelection(productSelectionRequest);
        }
        try { await restoreSizeGuidanceRecovery(); }
        finally { await restorePublishRecoverySettled(); }
      } catch (err) {
        alertError(alertNode, (err && err.message) || "账号数据加载失败");
      } finally {
        // Failed account/product reads are settled too; persist still requires
        // fresh account, product, and revision facts below.
        recoveryRestoreSettled = true;
      }
    };
    accountSelect.addEventListener("change", async () => loadSelectedAccount(accountSelect.value));
    const productSelect = $("plan-product-select");
    productSelect.addEventListener("change", async () => {
      if (state.sizeGuidanceInFlight && productSelect.value !== state.targetProductKey) {
        productSelect.value = state.targetProductKey;
        setNotice("尺码表或新草稿写入正在处理中，完成或核对后再切换商品。", "editor");
        return;
      }
      setNotice("");
      const productKey = productSelect.value;
      try {
        await onProductSelected(productKey);
        if (state.accountCheckReady && state.productLoaded && !state.publishContextReady) {
          await loadPublishedContextForSelection(productSelectionRequest);
        }
        try { await restoreSizeGuidanceRecovery(); }
        finally { await restorePublishRecoverySettled(); }
      } finally {
        recoveryRestoreSettled = true;
      }
    });
    $("plan-change-product")?.addEventListener("click", async () => {
      const button = $("plan-change-product");
      button.disabled = true;
      try {
        const products = await loadCatalog();
        state.catalogItems = products;
        populateProductSelect(products);
        productSelect.hidden = false;
        productSelect.focus();
      } catch (err) {
        setNotice(err instanceof Error ? err.message : "商品目录加载失败，请重试。", "editor");
      } finally { button.disabled = false; }
    });
    // 预选（从账号页进入）：触发一次 change 完成目标载入
    const desiredAccount = serverDraft?.account_key || preselectAccount;
    const desiredProduct = serverDraft?.product_key || preselectProduct;
    if (desiredAccount && isOpaqueToken(desiredAccount)
        && state.accounts.some((a) => a.channel_account_key === desiredAccount)) {
      if (desiredProduct) state.targetProductKey = desiredProduct;
      accountSelect.value = desiredAccount;
      await loadSelectedAccount(desiredAccount);
    } else if (desiredProduct && isOpaqueToken(desiredProduct)) {
      // 入库直达场景：只有一个启用账号时连账号也自动带入；多个账号只保留
      // 一次账号选择，选中后同样自动锁定商品上下文。
      const savedTarget = readRecoveryTarget(desiredProduct);
      const savedAccount = (serverDraft && state.accounts.find((a) => a.channel_account_key === serverDraft.account_key))
        || (savedTarget && state.accounts.find((a) => a.channel_account_key === savedTarget.accountKey));
      const enabled = state.accounts.filter((a) => a.status === "enabled");
      const account = savedAccount || (enabled.length === 1 ? enabled[0] : null);
      if (account) {
        accountSelect.value = account.channel_account_key;
        await loadSelectedAccount(account.channel_account_key);
      }
    }
  }

  try {
    bindStepNav();
    if (mode === "resume") {
      await initResume();
    } else {
      await initNew();
    }
    await restoreSizeGridNavigation();
    applySizeGridHandoff();
  } catch (err) {
    //: 初始化抛出的未预期异常也以白名单中文提示，不显示服务端动态正文。
    alertError(alertNode, LOAD_FALLBACK_TEXT);
    const hydrationStatus = $("plan-hydration-status");
    if (mode === "resume" && hydrationStatus) {
      hydrationStatus.hidden = false;
      clearNode(hydrationStatus);
      hydrationStatus.append(el("span", { text: "原计划恢复失败，身份和已保存草稿仍保留。" }),
        button("重试恢复", "button button-ghost", () => { void initResume(); }));
    }
  } finally {
    //: 成功、分支内可理解失败或未预期异常：初始化结束后都隐藏默认加载提示。
    clearLiveStatus(live);
  }
}

/* ---------------------------------------------------------------------------
 * 初始化分发（按 data-channel-page 区分页面）
 * ------------------------------------------------------------------------- */

async function initChannelPage() {
  const root = document.getElementById("channel-overview");
  if (root) {
    await initOverviewPage();
    return;
  }
  if (document.getElementById("channel-size-grids")) return;
  if (document.getElementById("channel-account")) {
    await initAccountPage();
    return;
  }
  if (document.getElementById("channel-listing")) {
    await initListingPage();
    return;
  }
  if (document.getElementById("listing-plan")) {
    await initPlanPage();
    return;
  }
}

if (typeof document !== "undefined") {
  document.addEventListener("DOMContentLoaded", initChannelPage);
}
