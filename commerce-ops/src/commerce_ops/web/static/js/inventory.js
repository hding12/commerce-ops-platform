/* Commerce Ops Platform · 商品「库存与成本」页 ES Module（S5-03B）。
 *
 * 职责与边界（延续 S4 media.js 纪律）：
 * - 本模块只调用**冻结 API**（见下方 API 表与“工作区视图合同”），由 JS 组装请求体，
 *   不直接拼写任何业务状态变更；写操作一律携带 X-CSRF-Token + Idempotency-Key。
 * - 页面状态以服务端为准：成功写之后重新拉取工作区渲染持久化结果；失败不改变本地
 *   数字（无乐观写，回滚即“保持不变”并展示中文错误）；写队列串行 + 按钮禁用防重复
 *   提交；unknown / needs_review 等状态如实展示，绝不伪装成成功。
 * - 库存变动工作区：商品入库 / 商品出库 / 库存盘点在**同一工作区**内以切换式操作入口
 *   呈现（`stockOps()` 冻结顺序 receive → issue → stocktake）。数量字段、说明、余额 /
 *   可用量校验与实时预览随类型变化；入库 / 出库 / 盘点保持各自独立语义，不合成
 *   通用“更改库存”动作。采购成本为独立入口（`record_cost`），不改动库存数量。
 * - 界面语言为中文（商品内容字段为 es-CL 原语言）。SKU 行、操作与历史均使用
 *   「商品入库 / 商品出库 / 库存盘点」等业务语义中文，不向用户暴露底层流水字段词。
 * - Viewer（只读）不渲染任何写控件；编辑者仅按服务端能力提示显示可用的写入口
 *   （后端 Capability 才是权威边界）。
 *
 * 冻结 API 面（与 S5-03A 对齐；后端路径或字段如有漂移只应在此表与解析处修正，
 * 并在组合验收中复核）：
 *
 *   GET  /api/v1/products/{key}/inventory-workspace      → 工作区视图（见下）
 *   GET  /api/v1/products/{key}/inventory/channels        → 账号库存单次快照（进入时查询；滚动不刷新）
 *   GET  /api/v1/products/{key}/inventory/skus/{sku}/movements → {data:[流水]}
 *   POST /api/v1/products/{key}/inventory/actions        → {data:结果}
 *   POST /api/v1/products/{key}/inventory/distributions/preview → {data:本地预览计划，不写渠道}
 *   POST /api/v1/products/{key}/inventory/distributions/{id}/confirm → 显式确认后进入 Worker
 *   GET  /api/v1/products/{key}/inventory/distributions/{id} → 当前计划状态
 *   POST /api/v1/products/{key}/inventory/distributions/{id}/reconcile → 仅 UNKNOWN，只读核对
 *   GET  /api/v1/products/{key}/gallery/{sha256}         → 受控缩略图读取（复用既有
 *                                                          商品媒体读取，<img> 直连）
 *
 * 工作区视图合同（workspace；缺失字段用“—”/空态表达，不伪造事实）：
 * {
 *   product_key, product_name, product_status, product_type_key,
 *   revision_id, revision_number, style_count, variant_count, active_variant_count,
 *   cover_sha256: string|null,
 *   capabilities: { receive, issue, stocktake, record_cost, reallocate } | null,
 *   skus: [{
 *     internal_sku: 不透明 SKU token,
 *     variant_label: string|null,          // es-CL 展示文本（款式/变体维度）
 *     thumbnail_sha256: string|null,
 *     balance: { on_hand:int, revision:int, updated_at } | null,   // null=账本未开户(0)
 *     availability: { confirmed_allocated, unknown_exposure,
 *                     remaining_publishable } | null,               // null=暂无占用快照
 *     allocations: [{ channel_account_key, account_label, confirmed_quantity,
 *                     unknown_exposure_quantity }] | null,          // 重分配目标候选
 *     cost_current: { amount, currency, receipt_reference, created_at } | null,
 *     cost_history: [{ amount, currency, set_as_current, receipt_reference,
 *                      reason, created_by, created_at }],
 *   }],
 *   blocked: [{ internal_sku, account_label, plan_id,
 *               on_hand, confirmed_allocated, unknown_exposure,
 *               remaining_publishable, required, shortage }]
 * }
 *
 * 请求体合同（actions.action 白名单；数量一律严格正整数/非负整数，金额 CLP 正整数）：
 *   receive    { action:"receive",    internal_sku, quantity:int>0, reason }
 *   issue      { action:"issue",      internal_sku, quantity:int>0, reason }
 *   stocktake  { action:"stocktake",  internal_sku, actual_quantity:int>=0, reason }
 *   record_cost{ action:"record_cost",internal_sku, amount:int>0, currency:"CLP",
 *                reason, set_as_current:bool, receipt_reference?:string }
 * 渠道库存分配预览（仅本地持久化草稿；confirm capability 才能显式确认）：
 *   { reason, rows:[{ internal_sku,
 *     targets:[{ channel_account_key, quantity:int>=0 }] }] }
 * 冻结 token（与 Application 序列化 enum.value 精确一致，均为 lowercase）：
 *   - 流水类型：initial / receipt / manual_adjustment / stocktake_adjustment /
 *     sku_reclassify_out / sku_reclassify_in；本页商品出库产生的就是**负**
 *     manual_adjustment，因此历史按方向把负 manual_adjustment 展示为「商品出库」
 *     （`movementLabel`），token 本身的翻译表保持冻结不改。
 *   - 商品状态：active / draft / archived；active 统一文案为「启用中」。
 *   - 重分配计划状态：draft / approved / decreasing / increasing / succeeded /
 *     unknown / failed / needs_review（另有 blocked 作为渠道计划外部事实兼容项）
 * 重分配预检的安全占用边界：目标确认分配合计 + 现存不确定占用合计 ≤ 总库存；
 * UNKNOWN 安全占用不可释放（仅可经渠道侧对账收敛），前端在审核区明示不确定占用
 * 并在超出时禁止确认（服务端仍为权威）。
 *
 * 模块顶层零 DOM 副作用；Node import 零副作用（纯函数可确定性测试）。
 */

const SKU_ACTIONS = ["receive", "issue", "stocktake", "record_cost"];
//: 库存变动工作区的操作入口顺序（冻结：入库 → 出库 → 盘点）；采购成本独立于此工作区。
const MOVEMENT_OPS = ["receive", "issue", "stocktake"];
const REALLOC_ACTION = "create";
// 冻结 token：与 S5-01A inventory/contracts.py MovementType.value 精确一致（lowercase）。
const MOVEMENT_TYPE_ZH = Object.freeze({
  initial: "期初",
  receipt: "商品入库",
  manual_adjustment: "手动调整",
  stocktake_adjustment: "库存盘点",
  sku_reclassify_out: "重分类转出",
  sku_reclassify_in: "重分类转入",
});
// 冻结 token：与 S5-02A allocation 的 ReallocationStatus.value 精确一致（lowercase）；
// blocked 属渠道计划外部事实的显式兼容项（不改变 Application token）。
const PLAN_STATUS_ZH = Object.freeze({
  draft: "草稿",
  approved: "已批准 · 等待后台推进",
  decreasing: "执行中 · 先减",
  increasing: "执行中 · 后增",
  succeeded: "成功",
  unknown: "状态未知",
  failed: "失败（原占用保留）",
  needs_review: "需人工复核",
  blocked: "库存不足",
});
const PRODUCT_STATUS_ZH = Object.freeze({
  active: "启用中",
  draft: "草稿",
  archived: "已归档",
});
const ERROR_CODE_ZH = Object.freeze({
  unauthorized: "请先登录后再试",
  forbidden: "当前账号无此操作权限",
  not_found: "未找到对应商品或 SKU，请刷新后重试",
  conflict: "数据已变化或与当前状态冲突，请刷新后重试",
  invalid_state: "当前状态不允许该操作，请刷新后重试",
  validation_failed: "提交内容未通过校验，请检查后重试",
  invalid_argument: "提交内容未通过校验，请检查后重试",
  idempotency_conflict: "该操作已用其它请求执行过，请刷新后查看最新状态",
  maintenance_read_only: "系统当前处于只读维护状态，暂不能执行写入",
  internal_error: "服务暂时不可用，请稍后重试",
});
const ERROR_REASON_ZH = Object.freeze({
  csrf_missing: "页面安全令牌缺失，请刷新后重试",
  csrf_invalid: "页面安全令牌已失效，请刷新后重试",
  csrf_expired: "页面安全令牌已过期，请刷新后重试",
  csrf_unavailable: "页面安全令牌暂不可用，请刷新后重试",
  maintenance_read_only: "系统当前处于只读维护状态，暂不能执行写入",
  blocked: "库存不足：渠道占用已超过总库存，请先增加库存或调整发布数量",
  insufficient_balance: "总库存不足，无法完成本次操作",
  unknown_state: "渠道状态未知，需人工核对，不能当作成功",
  needs_review: "操作进入“需复核”状态，请核对渠道侧结果",
  conflict_stale: "操作基于的库存已变化，请刷新后重试",
  balance_revision_conflict: "库存版本已变化。请刷新工作区，重新核对并确认；旧请求不会自动重发。",
  inventory_below_channel_occupancy: "本次操作会令总库存低于渠道确认与状态未知占用合计。请先减少渠道占用，再重新盘点或扣减。",
});
const ERROR_FALLBACK_TEXT = "操作未完成，请稍后重试";

const API = Object.freeze({
  workspace: (key) =>
    `/api/v1/products/${encodeURIComponent(key)}/inventory-workspace`,
  skuMovements: (key, sku) =>
    `/api/v1/products/${encodeURIComponent(key)}/inventory/skus/${encodeURIComponent(sku)}/movements`,
  actions: (key) =>
    `/api/v1/products/${encodeURIComponent(key)}/inventory/actions`,
  reallocate: (key) =>
    `/api/v1/products/${encodeURIComponent(key)}/inventory/reallocations`,
  channels: (key) =>
    `/api/v1/products/${encodeURIComponent(key)}/inventory/channels`,
  distributionPreview: (key) =>
    `/api/v1/products/${encodeURIComponent(key)}/inventory/distributions/preview`,
  distribution: (key, id) =>
    `/api/v1/products/${encodeURIComponent(key)}/inventory/distributions/${encodeURIComponent(id)}`,
  distributionConfirm: (key, id) =>
    `/api/v1/products/${encodeURIComponent(key)}/inventory/distributions/${encodeURIComponent(id)}/confirm`,
  distributionReconcile: (key, id) =>
    `/api/v1/products/${encodeURIComponent(key)}/inventory/distributions/${encodeURIComponent(id)}/reconcile`,
  mediaRead: (key, sha256) =>
    `/api/v1/products/${encodeURIComponent(key)}/gallery/${encodeURIComponent(sha256)}`,
});

/* ---------------------------------------------------------------------------
 * 纯校验与展示（导出；Node 事实脚本可测）
 * ------------------------------------------------------------------------- */

const DIGITS_RE = /^\d+$/;
const SKU_TOKEN_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const INT_MAX = 2147483647; // 服务端严格 int；超限一律拒绝

export function isStrictIntText(raw) {
  return typeof raw === "string" && DIGITS_RE.test(raw.trim());
}

function parseBound(raw, { min, what }) {
  const text = typeof raw === "string" ? raw.trim() : "";
  if (text === "") return { ok: false, message: `请填写${what}` };
  if (!DIGITS_RE.test(text)) {
    return { ok: false, message: `${what}必须是整数（不能为小数、负数或非数字）` };
  }
  const value = Number(text);
  if (!Number.isSafeInteger(value) || value > INT_MAX) {
    return { ok: false, message: `${what}超出可处理范围` };
  }
  if (value < min) {
    return { ok: false, message: min > 0 ? `${what}不能小于 ${min}` : `${what}不能为负数` };
  }
  return { ok: true, value };
}

//: 入库 / 出库数量：严格正整数。
export function parseQuantityText(raw) {
  return parseBound(raw, { min: 1, what: "数量" });
}

//: 盘点实盘数：允许 0（清点为零）。
export function parseActualText(raw) {
  return parseBound(raw, { min: 0, what: "实盘数" });
}

//: 成本金额：CLP 正整数。
export function parseCostText(raw) {
  return parseBound(raw, { min: 1, what: "金额" });
}

//: 缺失 status 只兼容旧 fixture；显式未知值保持不可编辑。
export function bulkSkuStatus(sku) {
  const value = sku && sku.status;
  if (value === undefined || value === null || value === "active") return "active";
  if (value === "archived") return "archived";
  return "unknown";
}

export function bulkEditableSkus(skus, canWrite, flags, action) {
  if (!canWrite || !Array.isArray(skus) || SKU_ACTIONS.indexOf(action) < 0) return [];
  if (flags && typeof flags === "object" && flags[action] === false) return [];
  return skus.filter((sku) => bulkSkuStatus(sku) === "active"
    && isSkuToken(sku && sku.internal_sku));
}

const CHANNEL_STATUSES = new Set(["ok", "unpublished", "error", "unsupported", "blocked"]);
const DISTRIBUTION_STATES = new Set([
  "PREVIEW", "QUEUED", "RUNNING", "UNKNOWN", "SUCCEEDED", "FAILED", "NEEDS_REVIEW",
]);

//: 将渠道查询合同集中规整；字段缺失保持未知，不能将 null 或坏值显示成 0。
export function normalizeChannelSnapshot(data) {
  const source = data && typeof data === "object" ? data : {};
  const accounts = Array.isArray(source.accounts) ? source.accounts
    .filter((account) => account && typeof account.channel_account_key === "string"
      && account.channel_account_key.trim() !== "")
    .map((account) => ({
      key: account.channel_account_key,
      label: typeof account.account_label === "string" && account.account_label.trim()
        ? account.account_label.trim() : account.channel_account_key,
      channel: typeof account.channel === "string" ? account.channel : "",
    })) : [];
  const skus = new Map();
  const pendingSkus = new Set();
  if (Array.isArray(source.skus)) {
    for (const row of source.skus) {
      if (!row || !isSkuToken(row.internal_sku)) continue;
      if (row.pending_distribution === true) pendingSkus.add(row.internal_sku);
      if (!Array.isArray(row.channels)) continue;
      const channels = new Map();
      for (const channel of row.channels) {
        const key = channel && channel.channel_account_key;
        if (typeof key !== "string" || key.trim() === "") continue;
        const rawStatus = channel.status;
        const status = CHANNEL_STATUSES.has(rawStatus) ? rawStatus : "error";
        const integer = (value) => Number.isInteger(value) && value >= 0 ? value : null;
        const linkRow = {
          key,
          quantity: integer(channel.quantity),
          status,
          queriedAt: typeof channel.queried_at === "string" ? channel.queried_at : null,
          confirmedQuantity: Object.hasOwn(channel, "confirmed_base_units")
            ? integer(channel.confirmed_base_units) : integer(channel.confirmed_quantity),
          unknownExposureQuantity: Object.hasOwn(channel, "unknown_base_units")
            ? integer(channel.unknown_base_units) : integer(channel.unknown_exposure_quantity),
          accountConfirmedQuantity: integer(channel.confirmed_quantity),
          accountUnknownExposureQuantity: integer(channel.unknown_exposure_quantity),
          canSync: channel.can_sync === true,
          canAdjustBundle: channel.can_adjust_bundle === true,
          adjustBundleReason: typeof channel.bundle_adjust_reason === "string"
            ? channel.bundle_adjust_reason : (typeof channel.reason === "string" ? channel.reason : ""),
          reason: typeof channel.reason === "string" ? channel.reason : "",
          listingKey: typeof channel.listing_key === "string" ? channel.listing_key : null,
          memberKey: typeof channel.member_key === "string" ? channel.member_key : null,
          externalMemberId: typeof channel.external_member_id === "string" ? channel.external_member_id : null,
          packagingId: typeof channel.packaging_id === "string" ? channel.packaging_id : null,
          fixedBundle: channel.packaging_kind === "fixed_bundle",
          packagingName: typeof channel.packaging_name === "string" ? channel.packaging_name : null,
          componentQuantityPerSet: integer(channel.component_quantity_per_set),
          bundleComponents: Array.isArray(channel.bundle_components)
            ? channel.bundle_components.filter((component) => component
              && isSkuToken(component.internal_sku)
              && Number.isInteger(component.quantity) && component.quantity > 0)
              .map((component) => ({ internalSku: component.internal_sku, quantity: component.quantity }))
            : [],
          snapshotSeq: integer(channel.snapshot_seq),
          unitsPerSale: Number.isInteger(channel.units_per_sale) && channel.units_per_sale >= 1 ? channel.units_per_sale : 1,
          linkDetailKnown: typeof channel.listing_key === "string" && typeof channel.member_key === "string"
            && Number.isInteger(channel.confirmed_base_units) && Number.isInteger(channel.unknown_base_units),
        };
        const existing = channels.get(key);
        channels.set(key, existing ? [...(Array.isArray(existing) ? existing : [existing]), linkRow] : linkRow);
      }
      skus.set(row.internal_sku, channels);
    }
  }
  const capabilities = source.capabilities && typeof source.capabilities === "object"
    ? { preview: source.capabilities.preview === true, confirm: source.capabilities.confirm === true }
    : { preview: false, confirm: false };
  const distributions = Array.isArray(source.distributions) ? source.distributions
    .filter((item) => item && typeof item.distribution_id === "string")
    .map((item) => ({
      id: item.distribution_id,
      status: DISTRIBUTION_STATES.has(item.status) ? item.status : "UNKNOWN",
      reason: typeof item.reason === "string" ? item.reason : "",
      createdAt: typeof item.created_at === "string" ? item.created_at : null,
      targetKind: item.target_kind === "fixed_bundle" ? "fixed_bundle" : null,
      bundleTarget: item.bundle_target && typeof item.bundle_target === "object" ? {
        channelAccountKey: item.bundle_target.channel_account_key,
        listingKey: item.bundle_target.listing_key,
        memberKey: item.bundle_target.member_key,
        packagingName: typeof item.bundle_target.packaging_name === "string"
          ? item.bundle_target.packaging_name : "固定组合",
      } : null,
    })) : [];
  return { accounts, skus, pendingSkus, capabilities, distributions };
}

export function normalizeSkuChannelRows(channels, accounts) {
  const map = channels instanceof Map ? channels : new Map();
  return (Array.isArray(accounts) ? accounts : []).flatMap((account) => {
    const value = map.get(account.key);
    const rows = Array.isArray(value) ? value : value ? [value] : [];
    return rows.length ? rows.map((row) => {
      const projected = { ...row, accountLabel: account.label };
      // 唯一链接的旧快照没有逐链接基础件字段时，只有服务端明确允许同步，且
      // 账号聚合与远端套数 × N 精确相等、没有未知占用，才可回填已证明的基础件数。
      // 多链接绝不从账号合计猜归属。
      const units = projected.unitsPerSale || 1;
      if (rows.length === 1 && projected.canSync === true
          && Number.isInteger(projected.quantity) && Number.isInteger(projected.accountConfirmedQuantity)
          && projected.accountUnknownExposureQuantity === 0
          && projected.quantity * units === projected.accountConfirmedQuantity) {
        projected.confirmedQuantity = projected.accountConfirmedQuantity;
        projected.unknownExposureQuantity = 0;
        projected.linkDetailKnown = true;
      }
      return projected;
    }) : [{
      key: account.key, accountLabel: account.label, quantity: null, status: "unpublished", queriedAt: null,
      confirmedQuantity: 0, unknownExposureQuantity: 0, canSync: false,
      reason: "unpublished", listingKey: null, memberKey: null, unitsPerSale: 1, linkDetailKnown: true,
    }];
  });
}

export function channelStatusText(status, quantity) {
  if (status === "ok") return Number.isInteger(quantity) && quantity >= 0
    ? String(quantity) : "数量未知";
  if (status === "unpublished") return "未上架";
  if (status === "error") return "查询失败";
  if (status === "unsupported") return Number.isInteger(quantity) && quantity >= 0
    ? `${quantity} · 仅查询` : "仅查询";
  if (status === "blocked") return "已阻断";
  return "状态未知";
}

//: 优先采用库存工作区的完整本地占用快照；缺失时才按各渠道确认与未知占用回算。
export function safeDistributable(onHand, channelRows, availability = null) {
  const local = availability && typeof availability === "object" ? availability : null;
  const localRemaining = local && local.remaining_publishable;
  if (Number.isInteger(localRemaining) && localRemaining >= 0
      && Number.isInteger(local.confirmed_allocated) && local.confirmed_allocated >= 0
      && Number.isInteger(local.unknown_exposure) && local.unknown_exposure >= 0) {
    return localRemaining;
  }
  if (!Number.isInteger(onHand) || onHand < 0 || !Array.isArray(channelRows)
      || channelRows.length === 0) return null;
  let occupied = 0;
  for (const row of channelRows) {
    if (!row || !Number.isInteger(row.confirmedQuantity)
        || !Number.isInteger(row.unknownExposureQuantity)) return null;
    occupied += row.confirmedQuantity + row.unknownExposureQuantity;
  }
  return Math.max(0, onHand - occupied);
}

//: 渠道账号只控制自己是否可编辑；只读账号的确认占用仍计入总量。
export function distributionChannelEditable(row) {
  if (!row || row.canSync !== true || row.status !== "ok"
      || !Number.isInteger(row.confirmedQuantity) || row.confirmedQuantity < 0
      || !Number.isInteger(row.unknownExposureQuantity) || row.unknownExposureQuantity !== 0) {
    return false;
  }
  return !(row.status === "ok" && row.quantity != null
    && row.quantity * (row.unitsPerSale || 1) !== row.confirmedQuantity);
}

export function distributionSkuBlockReason(rows, unresolved = false) {
  if (Array.isArray(rows) && rows.some((row) => row && row.fixedBundle)) {
    return "组合需整体调整，暂不能在单个 SKU 行修改";
  }
  if (unresolved) return "此 SKU 有未完成的渠道分配，请先核对结果";
  if (!Array.isArray(rows) || rows.length === 0) return "渠道占用信息不完整";
  for (const row of rows) {
    if (!row || !Number.isInteger(row.confirmedQuantity)
        || !Number.isInteger(row.unknownExposureQuantity)) return "渠道占用信息不完整";
    if (row.unknownExposureQuantity > 0) return "此 SKU 有结果待核对的占用，请先核对原操作";
    if ((row.unitsPerSale || 1) > 1 && !row.linkDetailKnown) return "包装链接身份不完整，刷新并核对渠道链接后再分配";
    if (["error", "blocked"].includes(row.status)) return "渠道状态异常，暂不能调整此 SKU";
    if (row.status === "ok" && row.quantity == null) return "渠道数量未知，暂不能调整此 SKU";
    if (row.quantity != null && row.quantity * (row.unitsPerSale || 1) !== row.confirmedQuantity) {
      return "渠道数量与已确认占用不一致，请先核对";
    }
    if (!["ok", "unpublished", "unsupported"].includes(row.status)) {
      return "渠道状态未知，暂不能调整此 SKU";
    }
  }
  return null;
}

export function buildDistributionPreviewBody(reason, rows) {
  const cleanReason = typeof reason === "string" ? reason.trim() : "";
  const reasonProblem = reasonError(cleanReason);
  if (reasonProblem) return { ok: false, message: reasonProblem, body: null };
  if (!Array.isArray(rows) || rows.length === 0) {
    return { ok: false, message: "请至少选择一个可分配 SKU", body: null };
  }
  const seen = new Set();
  const normalized = [];
  for (const row of rows) {
    if (!row || !isSkuToken(row.internal_sku) || seen.has(row.internal_sku)
        || !Array.isArray(row.targets) || row.targets.length === 0) {
      return { ok: false, message: "SKU 或账号目标不完整，请检查后重试", body: null };
    }
    seen.add(row.internal_sku);
    const targets = [];
    const accountKeys = new Set();
    for (const target of row.targets) {
      const identity = `${target?.channel_account_key || ""}\u0000${target?.listing_key || ""}\u0000${target?.member_key || ""}`;
      if (!target || typeof target.channel_account_key !== "string"
          || !target.channel_account_key.trim() || accountKeys.has(identity)) {
        return { ok: false, message: "渠道账号信息不完整，请刷新后重试", body: null };
      }
      const hasListing = target.listing_key !== undefined && target.listing_key !== null;
      const hasMember = target.member_key !== undefined && target.member_key !== null;
      if (hasListing !== hasMember || (hasListing && (typeof target.listing_key !== "string"
          || !target.listing_key.trim() || typeof target.member_key !== "string" || !target.member_key.trim()))) {
        return { ok: false, message: "多链接目标必须同时指定 listing_key 与 member_key", body: null };
      }
      const quantity = target.quantity;
      if (!Number.isInteger(quantity) || quantity < 0 || quantity > INT_MAX) {
        return { ok: false, message: "目标数量必须是大于等于 0 的整数", body: null };
      }
      accountKeys.add(identity);
      targets.push({ channel_account_key: target.channel_account_key,
        ...(hasListing ? { listing_key: target.listing_key, member_key: target.member_key } : {}), quantity });
    }
    normalized.push({ internal_sku: row.internal_sku, targets });
  }
  return { ok: true, body: { reason: cleanReason, rows: normalized } };
}

export function buildBundleQuantityPreviewBody(reason, target, quantityText) {
  const cleanReason = typeof reason === "string" ? reason.trim() : "";
  const reasonProblem = reasonError(cleanReason);
  if (reasonProblem) return { ok: false, message: reasonProblem, body: null };
  const parsed = parseBound(quantityText, { min: 0, what: "组合可售套数" });
  if (!parsed.ok) return { ok: false, message: parsed.message, body: null };
  if (!target || typeof target.channelAccountKey !== "string" || !target.channelAccountKey.trim()
      || typeof target.listingKey !== "string" || !target.listingKey.trim()
      || typeof target.memberKey !== "string" || !target.memberKey.trim()) {
    return { ok: false, message: "固定组合链接身份不完整，请刷新后重试", body: null };
  }
  return { ok: true, body: {
    target_kind: "fixed_bundle",
    reason: cleanReason,
    bundle_target: {
      channel_account_key: target.channelAccountKey,
      listing_key: target.listingKey,
      member_key: target.memberKey,
      quantity: parsed.value,
    },
  } };
}

export function bindSubmitButtonToForm(button, form) {
  button.setAttribute("form", form.id);
  return button;
}

export function distributionStatusText(status) {
  const normalized = typeof status === "string" ? status.toUpperCase() : "";
  const labels = {
    PREVIEW: "待确认", QUEUED: "待执行", RUNNING: "后台执行中", UNKNOWN: "结果待核对",
    SUCCEEDED: "已完成", FAILED: "失败", NEEDS_REVIEW: "需人工复核",
  };
  return labels[normalized] || "状态未知";
}

export function canReconcileDistribution(status) {
  const normalized = typeof status === "string" ? status.toUpperCase() : "";
  return normalized === "UNKNOWN";
}

function executionStatusText(status) {
  const normalized = typeof status === "string" ? status.toLowerCase() : "";
  const labels = {
    queued: "等待执行", pending: "等待执行", running: "执行中", in_flight: "执行中",
    succeeded: "已完成", failed: "失败", unknown: "状态未知", needs_review: "需人工复核",
  };
  return labels[normalized] || "状态未知";
}

export function channelReasonText(reason, fallback = "渠道返回异常，请核对账号与上架状态") {
  const value = typeof reason === "string" ? reason.trim().toLowerCase() : "";
  const labels = {
    unsupported: "该渠道暂不支持库存同步",
    unpublished: "此账号尚未上架",
    blocked: "该账号库存同步受阻",
    quantity_mismatch: "平台数量与已确认占用不一致，请核对",
    listing_not_found: "未找到对应的上架记录",
    account_unavailable: "渠道账号暂不可用",
    permission_denied: "当前账号无权同步此渠道",
    inventory_sync_unsupported: "该渠道目前仅支持查询，暂不能同步库存",
    no_active_listing: "此账号尚未上架，可从渠道发布入口创建链接",
    unknown_exposure: "有结果待核对的占用，请先核对原操作",
    pending_distribution: "此 SKU 有正在执行或待核对的分配，请先查看原操作",
    product_or_variant_archived: "商品或规格已归档，不能增加渠道库存",
    ambiguous_listing_link: "同一账号关联了多个链接，请先核对 SKU 映射",
    listing_link_changed: "链接映射已变化，请刷新并核对后重新预览",
    channel_quantity_changed: "平台库存已变化，请刷新并核对后重新预览",
    balance_revision_conflict: "实物库存已变化，请刷新后重新预览",
    allocation_revision_conflict: "渠道占用已变化，请刷新后重新预览",
    inventory_or_allocation_changed: "实物库存或渠道占用已变化，本项未执行，请刷新后重新预览",
    would_over_allocate: "分配将超过实物库存，请降低目标数量后重新预览",
    distribution_pending: "此 SKU 有未完成分配，请先查看原操作结果",
    channel_job_pending: "此 SKU 有渠道操作尚未完成，请先查看渠道状态",
    inventory_distribution_pending_for_sku: "此 SKU 正在分配库存，请先完成或核对原操作",
    worker_interrupted: "后台执行曾中断，结果尚未确认，请核对原操作",
    no_change: "没有数量变化，请修改目标后重新预览",
    channel_read_unverified: "未能确认平台数量，请重新查询",
    channel_read_failed: "平台查询失败，请检查账号连接后重试",
    channel_write_uncertain: "无法确定平台是否收到修改，请核对原操作，不要重复提交",
    readback_not_confirmed: "修改后未能确认平台结果，请点击核对结果",
    target_not_confirmed: "平台数量尚未与目标一致，安全占用继续保留，请核对",
    prior_step_incomplete: "前一步未完成，本项尚未执行；处理前一步后重新预览",
    account_disabled: "渠道账号已停用，请先检查账号状态",
    inventory_credentials_unavailable: "渠道授权不可用，请检查账号连接",
    inventory_mapping_unavailable: "无法确定该 SKU 的平台链接，请核对映射",
    inventory_identity_mismatch: "平台链接身份与本地记录不符，请核对映射",
    inventory_seller_mismatch: "平台链接不属于此账号，请核对账号和映射",
    inventory_sku_mismatch: "平台 SKU 与本地记录不符，请核对映射",
    inventory_sku_unavailable: "平台缺少可核实的 SKU 标识，请先核对链接",
    inventory_listing_not_active: "平台链接状态暂不支持修改，请先查看渠道链接状态",
    inventory_bundle_read_only: "组合商品暂仅支持查询，请在平台管理库存",
    fixed_bundle_inventory_read_only: "组合需整体调整，暂不能在单个 SKU 行修改",
    inventory_bundle_seller_sku_unavailable: "组合链接缺少可核实的平台 SKU，暂仅显示查询结果",
    inventory_bundle_variations_read_only: "组合链接包含多变体，暂仅支持查询",
    inventory_full_read_only: "平台仓库存暂仅支持查询，请在平台管理库存",
    inventory_multiwarehouse_read_only: "多仓库存暂仅支持查询，请在平台管理库存",
    inventory_distributed_stock_read_only: "分布式库存暂仅支持查询，请在平台管理库存",
    inventory_shared_user_product_read_only: "多个链接共享库存，暂仅支持查询，请在平台管理库存",
    inventory_variations_read_only: "多变体链接暂仅支持查询，请在平台管理库存",
    inventory_model_unavailable: "平台库存模式尚未确认，暂仅支持查询",
    inventory_quantity_unavailable: "平台未返回可核实的数量，请重新查询",
    inventory_query_failed: "平台查询失败，请检查账号连接后重试",
    inventory_remote_changed: "平台库存已变化，请刷新并核对后重新预览",
    inventory_stock_views_differ: "平台返回的库存记录不一致，请先在平台核对",
    inventory_write_rejected: "平台拒绝了修改，请检查链接状态后重新预览",
    inventory_write_uncertain: "修改结果待核对，请核对原操作，不要重复提交",
  };
  if (!value) return "";
  return labels[value] || fallback;
}

//: 先整批校验，再生成逐行固定请求体 / 幂等键；失败时不返回任何请求。
export function buildBulkOperations(skus, action, rawValue, rawReason, keyFactory) {
  const selected = Array.isArray(skus) ? skus : [];
  if (selected.length === 0) return { ok: false, message: "请至少选择一个活动 SKU", items: [] };
  if (!["receive", "stocktake", "record_cost"].includes(action)) {
    return { ok: false, message: "不支持的批量操作", items: [] };
  }
  const parsed = action === "stocktake" ? parseActualText(rawValue)
    : action === "record_cost" ? parseCostText(rawValue) : parseQuantityText(rawValue);
  if (!parsed.ok) return { ok: false, message: parsed.message, items: [] };
  const reason = typeof rawReason === "string" ? rawReason.trim() : "";
  const reasonProblem = reasonError(reason);
  if (reasonProblem) return { ok: false, message: reasonProblem, items: [] };
  if (selected.some((sku) => bulkSkuStatus(sku) !== "active"
      || !isSkuToken(sku && sku.internal_sku))) {
    return { ok: false, message: "所选项目包含非活动或无效 SKU，请重新选择", items: [] };
  }
  if (typeof keyFactory !== "function") {
    return { ok: false, message: "无法创建安全请求标识，请刷新后重试", items: [] };
  }
  const items = selected.map((sku) => {
    let body;
    if (action === "receive") {
      const expectedBalanceRevision = balanceRevision(sku);
      if (expectedBalanceRevision == null) return null;
      body = { action, internal_sku: sku.internal_sku, quantity: parsed.value,
        expected_balance_revision: expectedBalanceRevision, reason };
    } else if (action === "stocktake") {
      const expectedBalanceRevision = balanceRevision(sku);
      if (expectedBalanceRevision == null) return null;
      body = { action, internal_sku: sku.internal_sku, actual_quantity: parsed.value,
        expected_balance_revision: expectedBalanceRevision, reason };
    } else {
      body = { action, internal_sku: sku.internal_sku, amount: parsed.value,
        currency: "CLP", reason, set_as_current: true };
    }
    return { body, bodyText: JSON.stringify(body), key: keyFactory(), status: "pending", message: "" };
  });
  if (items.some((item) => item === null)) {
    return { ok: false, message: "库存版本不可用，请刷新工作区后重新预览", items: [] };
  }
  return { ok: true, items };
}

//: 顺序执行并在第一项失败 / 未知时停止；成功项和原 key/body 原地保留供显式恢复。
export async function runBulkOperations(items, send, onProgress = () => {}) {
  let stoppedAt = null;
  for (let index = 0; index < items.length; index += 1) {
    const item = items[index];
    if (item.status === "succeeded") continue;
    if (item.status === "failed") { stoppedAt = index; break; }
    item.status = "in_flight";
    try {
      await onProgress(items, index);
    } catch (error) {
      item.status = "pending";
      item.message = "无法保存恢复记录，本批次未发送";
      stoppedAt = index;
      break;
    }
    try {
      await send(item.bodyText, item.key);
      item.status = "succeeded";
      item.message = "已保存";
    } catch (error) {
      item.status = error && error.unknown === true ? "unknown" : "failed";
      item.message = error && error.message ? error.message : ERROR_FALLBACK_TEXT;
      stoppedAt = index;
      await onProgress(items, index);
      break;
    }
    await onProgress(items, index);
  }
  return { items, stoppedAt, complete: items.every((item) => item.status === "succeeded") };
}

//: 原因必填（去除首尾空白后非空）。
export function reasonError(raw) {
  const text = typeof raw === "string" ? raw.trim() : "";
  if (text === "") return "原因必填：请说明本次操作的业务原因";
  return null;
}

//: 盘点差额（实盘 − 系统），0 差额合法。
export function stocktakeDiff(system, actual) {
  const s = Number(system) || 0;
  const a = Number(actual) || 0;
  return a - s;
}

//: 千分位整数（确定性；非法输入回退 0）。
export function fmtInt(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "0";
  const neg = n < 0;
  const abs = Math.abs(Math.trunc(n)).toString();
  const grouped = abs.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return neg ? `-${grouped}` : grouped;
}

//: CLP 展示；null / 缺成本 → “—”。
export function clpText(value) {
  if (value === null || value === undefined) return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return `CLP ${fmtInt(n)}`;
}

//: 带符号数量（+5 / -3 / 0）。
export function fmtSigned(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return "0";
  if (n > 0) return `+${fmtInt(n)}`;
  if (n < 0) return `-${fmtInt(-n)}`;
  return "0";
}

//: 增减文字（字形 + 文本，颜色非唯一信号）。
export function qtyWord(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return "无变化";
  return n > 0 ? "增加" : "减少";
}

//: 时间（ISO 字符串 → 本地 YYYY-MM-DD HH:MM:SS；无效 → —）。
export function fmtClock(iso) {
  const d = iso ? new Date(iso) : new Date(NaN);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} `
    + `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

//: 流水类型 → 中文业务语义（白名单）；未知 token → null（不伪造翻译）。
export function movementTypeZh(token) {
  if (typeof token !== "string") return null;
  return Object.prototype.hasOwnProperty.call(MOVEMENT_TYPE_ZH, token)
    ? MOVEMENT_TYPE_ZH[token] : null;
}

//: 商品状态 → 中文（已知值）；未知原样返回（状态是事实，非错误正文）。
export function productStatusZh(token) {
  if (typeof token !== "string") return "—";
  return Object.prototype.hasOwnProperty.call(PRODUCT_STATUS_ZH, token)
    ? PRODUCT_STATUS_ZH[token] : token;
}

//: SKU token 白名单（受控路径用）。
export function isSkuToken(value) {
  return typeof value === "string" && SKU_TOKEN_RE.test(value);
}

//: 错误正文只显示中文白名单；服务端动态 message 绝不上屏。
export function errorReason(payload) {
  if (!payload || !payload.error || !payload.error.details) return null;
  const reason = payload.error.details.reason;
  return typeof reason === "string" ? reason : null;
}

export function apiErrorZh(payload, fallback = ERROR_FALLBACK_TEXT) {
  if (!payload || !payload.error) return fallback;
  const reason = errorReason(payload);
  if (reason && Object.prototype.hasOwnProperty.call(ERROR_REASON_ZH, reason)) {
    return ERROR_REASON_ZH[reason];
  }
  const distributionReason = channelReasonText(reason, "");
  if (distributionReason) {
    const sku = payload.error.details && payload.error.details.internal_sku;
    return `${isSkuToken(sku) ? `SKU ${sku}：` : ""}${distributionReason}`;
  }
  const code = payload.error.code;
  if (typeof code === "string"
      && Object.prototype.hasOwnProperty.call(ERROR_CODE_ZH, code)) {
    return ERROR_CODE_ZH[code];
  }
  return fallback;
}

//: 计划状态 → 中文；未知 → null（不伪造）。
export function planStatusZh(status) {
  if (typeof status !== "string") return null;
  return Object.prototype.hasOwnProperty.call(PLAN_STATUS_ZH, status)
    ? PLAN_STATUS_ZH[status] : null;
}

//: 计划状态语气（chip 样式）；只有 succeeded 才视为成功。
export function planTone(status) {
  if (status === "succeeded") return "ok";
  if (status === "draft" || status === "approved") {
    return "neutral";
  }
  if (status === "decreasing" || status === "increasing") return "warn";
  if (status === "failed") return "err";
  if (status === "unknown" || status === "needs_review") return "risk";
  if (status === "blocked") return "err";
  return "neutral";
}

//: 需要人工关注 / 不能当作成功的计划状态。
export function planNeedsAttention(status) {
  return status === "unknown" || status === "needs_review"
    || status === "failed" || status === "blocked";
}

//: 只读 / 可写角色的 SKU 操作集合（稳定顺序；Viewer 恒为空）。
export function allowedSkuActions(canWrite, flags) {
  if (!canWrite) return [];
  if (!flags || typeof flags !== "object") return SKU_ACTIONS.slice();
  const out = [];
  const key = { receive: "receive", issue: "issue", stocktake: "stocktake",
                record_cost: "record_cost" };
  for (const act of SKU_ACTIONS) {
    const allow = flags[key[act]];
    if (allow !== false) out.push(act);
  }
  return out;
}

//: 行级增量（重分配目标审核用）。
export function rowDelta(current, target) {
  const c = Number(current);
  const t = Number(target);
  if (!Number.isInteger(c) || !Number.isInteger(t) || c < 0 || t < 0) {
    return { kind: "invalid", delta: 0 };
  }
  if (t < c) return { kind: "decrease", delta: c - t };
  if (t > c) return { kind: "increase", delta: t - c };
  return { kind: "same", delta: 0 };
}

//: 重分配审核：rows=[{account,label,current,target}] → 先减后增有序步骤与合计。
//: 预检必须满足 S5-02 安全占用边界：目标确认分配合计 + 现存不确定占用合计 ≤ 总库存
//: （UNKNOWN 安全占用不可释放）。每行 account.unknown_exposure_quantity：缺失按 0；
//: 提供了但非严格非负整数 → review 失败，不得静默归零。非法目标 / 空列表同理。
//: 服务端仍为权威边界。
function unknownExposureOf(account) {
  const value = account == null ? undefined : account.unknown_exposure_quantity;
  if (value === undefined || value === null) return 0; // 字段缺失：按 0 兼容
  if (!Number.isInteger(value) || value < 0) return null; // 非法值：不静默归零
  return value;
}

export function reallocationReview(rows, totalStock) {
  if (!Array.isArray(rows) || rows.length === 0) {
    return { ok: false, message: "没有可调整的发布账号" };
  }
  const ordered = [];
  let decrease = 0;
  let increase = 0;
  let targetSum = 0;
  let unknownSum = 0;
  for (const row of rows) {
    if (!row || typeof row !== "object") {
      return { ok: false, message: "账号数据不完整，请刷新后重试" };
    }
    const delta = rowDelta(row.current, row.target);
    if (delta.kind === "invalid") {
      return { ok: false, message: "发布数量必须是大于等于 0 的整数" };
    }
    const unknown = unknownExposureOf(row.account);
    if (unknown === null) {
      return { ok: false, message: "不确定占用数据非法，请刷新后重试" };
    }
    targetSum += Number(row.target);
    unknownSum += unknown;
    if (delta.kind === "decrease") {
      decrease += delta.delta;
      ordered.push({ ...row, kind: "decrease", delta: delta.delta, seq: decrease });
    } else if (delta.kind === "increase") {
      increase += delta.delta;
      ordered.push({ ...row, kind: "increase", delta: delta.delta, seq: increase });
    }
  }
  // 先减后增：所有减量行在前、增量行在后（同向保持输入顺序）。
  ordered.sort((a, b) => {
    const ra = a.kind === "decrease" ? 0 : 1;
    const rb = b.kind === "decrease" ? 0 : 1;
    return ra - rb;
  });
  const stock = Number(totalStock);
  // UNKNOWN 安全占用不可释放：确认目标合计必须先加现存不确定占用再与总库存比较。
  const over = Number.isFinite(stock) && (targetSum + unknownSum) > stock;
  return {
    ok: true,
    ordered,
    decrease,
    increase,
    targetSum,
    unknownExposureTotal: unknownSum,
    over,
    message: over
      ? `目标确认分配合计 ${fmtInt(targetSum)} 加不确定占用 ${fmtInt(unknownSum)}`
        + ` 超过总库存 ${fmtInt(stock)}，请先处理不确定占用或减少发布数量`
      : null,
  };
}

//: 动作请求体（受控白名单 + 键集合固定；未知动作/多余键一律拒绝）。
const ENTRY_FIELDS = Object.freeze({
  receive: ["internal_sku", "quantity", "expected_balance_revision", "reason"],
  issue: ["internal_sku", "quantity", "expected_balance_revision", "reason"],
  stocktake: ["internal_sku", "actual_quantity", "expected_balance_revision", "reason"],
  record_cost: ["internal_sku", "amount", "currency", "reason",
                "set_as_current", "receipt_reference"],
});

export function entryActionBody(action, fields) {
  if (!Object.prototype.hasOwnProperty.call(ENTRY_FIELDS, action)) {
    throw new Error(`未知操作：${action}`);
  }
  if (!fields || typeof fields !== "object") {
    throw new Error("操作参数缺失");
  }
  const body = { action };
  for (const key of ENTRY_FIELDS[action]) {
    if (key === "receipt_reference") {
      if (fields[key] != null && String(fields[key]).trim() !== "") {
        body[key] = String(fields[key]).trim();
      }
      continue;
    }
    if (!Object.prototype.hasOwnProperty.call(fields, key)) {
      throw new Error(`缺少字段：${key}`);
    }
    body[key] = fields[key];
  }
  const extra = Object.keys(fields).filter((k) => !ENTRY_FIELDS[action].includes(k));
  if (extra.length > 0) throw new Error("包含不允许的字段");
  return body;
}

export function reallocationBody(plan) {
  if (!plan || typeof plan !== "object") throw new Error("重分配参数缺失");
  if (plan.action !== REALLOC_ACTION) throw new Error(`未知操作：${plan.action}`);
  if (!isSkuToken(plan.internal_sku)) throw new Error("SKU 标识无效");
  const reason = reasonError(plan.reason);
  if (reason) throw new Error(reason);
  if (!Array.isArray(plan.targets) || plan.targets.length === 0) {
    throw new Error("请至少填写一个发布账号的目标数量");
  }
  const targets = plan.targets.map((t) => {
    if (!t || typeof t !== "object") throw new Error("账号数据不完整");
    const key = t.channel_account_key;
    if (typeof key !== "string" || key.trim() === "") {
      throw new Error("账号标识缺失");
    }
    const q = Number(t.quantity);
    if (!Number.isInteger(q) || q < 0 || q > INT_MAX) {
      throw new Error("发布数量必须是大于等于 0 的整数");
    }
    return { channel_account_key: key, quantity: q };
  });
  return { action: "create", internal_sku: plan.internal_sku,
           reason: String(plan.reason).trim(), targets };
}

//: 客户端先决检查（服务端仍权威）。返回 null 表示通过或中文提示。
export function issueGuard(quantity, balance, availability) {
  const onHand = balance && Number.isInteger(balance.on_hand)
    ? balance.on_hand : 0;
  if (quantity > onHand) {
    return `商品出库数量 ${fmtInt(quantity)} 超过当前总库存 ${fmtInt(onHand)}，服务端将拒绝`;
  }
  if (availability && Number.isInteger(availability.confirmed_allocated)
      && Number.isInteger(availability.unknown_exposure)) {
    const occupied = availability.confirmed_allocated + availability.unknown_exposure;
    if (onHand - quantity < occupied) {
      return `出库后总库存将低于渠道占用合计 ${fmtInt(occupied)}，保存时会被拒绝；请先减少渠道占用`;
    }
  }
  return null;
}

//: 库存变动工作区的操作类型（稳定顺序；采购成本不在其中，保持独立入口）。
export function stockOps() {
  return MOVEMENT_OPS.slice();
}

//: 库存变动操作元数据（返回副本；未知类型 → null）。
//: `fieldLabel` / `fieldHint` / `intro` / `summary` 逐类型不同，保证入库 / 出库 /
//: 盘点在界面上有明确的业务区别，而不是一个通用“更改库存”动作。
export function entryOpMeta(op) {
  const meta = ENTRY_OP_META[op];
  if (!meta) return null;
  return { ...meta };
}

//: 该操作提交的请求体数量字段（与 `entryActionBody` 白名单一致）。
export function entryFieldName(op) {
  if (op === "stocktake") return "actual_quantity";
  if (op === "record_cost") return "amount";
  return "quantity";
}

//: 库存变动实时预览与边界校验（纯函数；服务端仍是权威边界）。
//: `op` ∈ receive / issue / stocktake；`raw` 为输入原文（内部按类型解析）。
//: 返回 `{ op, ok, tone, system, delta, projected, message }`：
//:   - `ok=false` + `tone="error"`：当前输入不可提交（非法或越过库存边界）；
//:   - `ok=true` + `tone="warn"`：预览低于占用；服务端按提交时占用原子拒绝；
//:   - `ok=true` + `tone="ok"`：可提交。
//: `delta` 为本次变动量（入库为正、出库为负、盘点为实盘 − 系统），`projected` 为
//: 调整后预计总库存。
export function movementPreview(op, raw, balance, availability) {
  const system = balance && Number.isInteger(balance.on_hand)
    ? balance.on_hand : 0;
  const base = {
    op, ok: false, tone: "error", system,
    delta: null, projected: null, message: "",
  };
  if (MOVEMENT_OPS.indexOf(op) === -1) {
    return { ...base, message: "不支持的库存变动类型" };
  }
  const parsed = op === "stocktake" ? parseActualText(raw) : parseQuantityText(raw);
  if (!parsed.ok) return { ...base, message: parsed.message };
  const value = parsed.value;
  if (op === "receive") {
    const projected = system + value;
    if (projected > INT_MAX) {
      return { ...base, message: "入库后预计总库存超出可处理范围" };
    }
    return {
      ...base, ok: true, tone: "ok", delta: value, projected,
      message: `入库后预计总库存 ${fmtInt(projected)}`
        + `（当前 ${fmtInt(system)}，本次入库 ${fmtInt(value)}）`,
    };
  }
  if (op === "issue") {
    const projected = system - value;
    if (value > system) {
      return { ...base, message: issueGuard(value, balance, availability) };
    }
    const guard = issueGuard(value, balance, availability);
    return {
      ...base, ok: true, tone: guard ? "warn" : "ok",
      delta: -value, projected,
      message: guard || `出库后预计总库存 ${fmtInt(projected)}`
        + `（当前 ${fmtInt(system)}，本次出库 ${fmtInt(value)}）`,
    };
  }
  // stocktake：以实盘数为准，调整后账面 = 实盘数。
  const diff = stocktakeDiff(system, value);
  if (availability && Number.isInteger(availability.confirmed_allocated)
      && Number.isInteger(availability.unknown_exposure)) {
    const minimum = availability.confirmed_allocated + availability.unknown_exposure;
    if (value < minimum) {
      const shortage = minimum - value;
      return { ...base, op, ok: false, tone: "error", delta: diff,
        projected: value, minimum, shortage, blockedByAvailability: true,
        message: `当前至少需保留 ${fmtInt(minimum)} 件，本次少 ${fmtInt(shortage)} 件；`
          + "请先到渠道分配减少占用，再重新盘点。" };
    }
  }
  return {
    ...base, ok: true, tone: "ok", delta: diff, projected: value,
    message: `盘点后账面 ${fmtInt(value)}（系统数 ${fmtInt(system)}，`
      + `差额 ${fmtSigned(diff)}）`,
  };
}

//: 历史流水的业务标签：商品入库 / 商品出库 / 库存盘点在界面上明确区分。
//: 本页商品出库产生的就是负 `manual_adjustment` 流水，因此按方向显示为「商品出库」；
//: 正向 `manual_adjustment` 与其它 token 保留冻结翻译（未知 token → null，不伪造）。
export function movementLabel(token, delta) {
  const n = Number(delta);
  if (token === "manual_adjustment" && Number.isFinite(n) && n < 0) {
    return "商品出库";
  }
  return movementTypeZh(token);
}

//: 顶部身份头的事实值（商品 key / 状态 / 类型 / 当前 Revision）；缺失以 “—” 表达，不伪造事实。
export function identityMetaValues(data) {
  const key = pick(data, "product_key");
  const type = pick(data, "product_type_key");
  const number = pick(data, "revision_number", null);
  const revisionId = pick(data, "revision_id");
  const parts = [];
  if (number !== null && number !== undefined) parts.push(`#${number}`);
  if (typeof revisionId === "string" && revisionId.trim() !== "") {
    parts.push(revisionId.trim());
  }
  return {
    key: typeof key === "string" && key.trim() !== "" ? key.trim() : "—",
    status: productStatusZh(pick(data, "product_status")),
    type: typeof type === "string" && type.trim() !== "" ? type.trim() : "未分类",
    revision: parts.length > 0 ? parts.join(" · ") : "—",
  };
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

async function apiFetch(path, { method = "GET", body, idempotencyKey } = {}) {
  const headers = {};
  if (method !== "GET") {
    headers["X-CSRF-Token"] = readMeta("csrf-token");
    headers["Content-Type"] = "application/json";
    headers["Idempotency-Key"] = idempotencyKey || newOpaqueId();
  }
  let resp;
  try {
    resp = await fetch(path, { method, headers, body });
  } catch {
    const error = new Error("无法确认服务是否收到本次请求；可按原请求标识重试");
    error.unknown = true;
    throw error;
  }
  let payload = null;
  try {
    payload = await resp.json();
  } catch {
    /* 非 JSON 正文不解析 */
  }
  if (method !== "GET" && resp.status >= 500) {
    const error = new Error("服务未能确认本次请求结果；可按原请求标识重试");
    error.unknown = true;
    throw error;
  }
  if (!resp.ok || (payload && payload.error)) {
    const reason = errorReason(payload);
    if (method !== "GET" && payload && payload.error
        && payload.error.code === "forbidden"
        && reason && reason.indexOf("csrf") === 0) {
      window.location.reload();
      throw new Error("页面令牌已更新，正在刷新…");
    }
    const error = new Error(apiErrorZh(payload));
    error.code = payload && payload.error ? payload.error.code : null;
    error.reason = reason || null;
    throw error;
  }
  if (method !== "GET" && payload === null) {
    const error = new Error("服务响应无法解析，本次请求结果未知；可按原请求标识重试");
    error.unknown = true;
    throw error;
  }
  return payload;
}

function requireData(payload, label) {
  if (!payload || typeof payload !== "object" || payload.error
      || !Object.prototype.hasOwnProperty.call(payload, "data")) {
    throw new Error(`${label}：${ERROR_FALLBACK_TEXT}`);
  }
  return payload.data;
}

function requireArray(payload, label) {
  const data = requireData(payload, label);
  if (!Array.isArray(data)) throw new Error(`${label}：${ERROR_FALLBACK_TEXT}`);
  return data;
}

function requireObject(payload, label) {
  const data = requireData(payload, label);
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    throw new Error(`${label}：${ERROR_FALLBACK_TEXT}`);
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
    else if (k === "style") node.style.cssText = v;
    else if (k === "disabled") node.disabled = v;
    else if (k === "hidden") node.hidden = v;
    else if (k === "checked") node.checked = v;
    else if (k === "src" || k === "alt" || k === "value" || k === "type"
      || k === "name" || k === "for" || k === "accept" || k === "role"
      || k === "aria-label" || k === "aria-hidden" || k === "aria-live"
      || k === "aria-pressed" || k === "aria-checked"
      || k === "tabindex" || k === "title" || k === "min" || k === "max"
      || k === "maxlength" || k === "aria-describedby" || k === "scope"
      || k === "colspan" || k === "rowspan") {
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

function pick(obj, dotted, fallback = undefined) {
  if (obj == null) return fallback;
  let cur = obj;
  for (const p of String(dotted).split(".")) {
    if (cur == null) return fallback;
    cur = cur[p];
  }
  return cur === undefined ? fallback : cur;
}

function chip(text, tone, glyph) {
  if (glyph) {
    return el("span", { class: `inv-chip inv-chip-${tone}` }, [
      el("span", { class: "glyph", "aria-hidden": "true", text: glyph }),
      el("span", { text }),
    ]);
  }
  return el("span", { class: `inv-chip inv-chip-${tone}`, text });
}

function clearNode(node) {
  if (node) node.replaceChildren();
}

function byId(id) {
  return document.getElementById(id);
}

function setStatusOn(id, text, tone) {
  const node = byId(id);
  if (!node) return;
  node.textContent = text || "";
  node.className = "entry-status"
    + (tone ? ` is-${tone}` : "");
}

//: 库存变动工作区状态行。
function setStatus(text, tone) { setStatusOn("entry-status", text, tone); }

//: 采购成本（独立入口）状态行。
function setCostStatus(text, tone) { setStatusOn("cost-status", text, tone); }

function setResult(text, tone) {
  const node = byId("realloc-result");
  if (!node) return;
  if (!text) {
    node.replaceChildren();
    node.className = "entry-status";
    return;
  }
  node.replaceChildren();
  node.textContent = text;
  node.className = "entry-status"
    + (tone ? ` is-${tone}` : "");
}

function liveStatus(text) {
  const node = byId("inventory-live-status");
  if (node) node.textContent = text;
}

function alertError(text) {
  const node = byId("inventory-alert");
  if (!node) return;
  node.textContent = text;
  node.hidden = false;
}

function clearAlert() {
  const node = byId("inventory-alert");
  if (node) node.hidden = true;
}

/* ---------------------------------------------------------------------------
 * 页面状态与串行写队列
 * ------------------------------------------------------------------------- */

let state = null; // 页面状态；bulkDraft 只包含本批非凭证请求快照。

let writeTail = Promise.resolve();
let busy = false;

function isBusy() { return busy; }

async function enqueueWrite(label, task) {
  const prev = writeTail;
  let done;
  writeTail = new Promise((resolve) => { done = resolve; });
  await prev;
  busy = true;
  liveStatus(`正在保存：${label} …`);
  try {
    return await task();
  } finally {
    busy = false;
    liveStatus("");
    done();
  }
}

/* ---------------------------------------------------------------------------
 * 数据加载与整体渲染
 * ------------------------------------------------------------------------- */

async function loadWorkspace() {
  const payload = await apiFetch(API.workspace(state.key));
  return requireObject(payload, "工作区数据");
}

async function loadChannelSnapshot() {
  try {
    const payload = await apiFetch(API.channels(state.key));
    state.channelSnapshot = normalizeChannelSnapshot(requireData(payload, "渠道库存查询"));
    state.channelSnapshotStatus = "ready";
    state.channelSnapshotError = "";
    return true;
  } catch (err) {
    state.channelSnapshot = normalizeChannelSnapshot(null);
    state.channelSnapshotStatus = "failed";
    state.channelSnapshotError = err && err.message ? err.message : "查询失败，请稍后重试";
    return false;
  }
}

async function loadMovements(sku) {
  if (state.movements[sku]) return state.movements[sku];
  const payload = await apiFetch(API.skuMovements(state.key, sku));
  const list = requireArray(payload, "库存流水");
  state.movements[sku] = list;
  return list;
}

function skuOf(internalSku) {
  if (!state || !state.data) return null;
  const list = Array.isArray(state.data.skus) ? state.data.skus : [];
  return list.find((s) => s && s.internal_sku === internalSku) || null;
}

function balanceOnHand(sku) {
  const b = pick(sku, "balance");
  return b && Number.isInteger(b.on_hand) ? b.on_hand : 0;
}

function balanceRevision(sku) {
  const balance = pick(sku, "balance");
  if (balance == null) return 0;
  return Number.isInteger(balance.revision) && balance.revision >= 0
    ? balance.revision : null;
}

function availabilityOf(sku) {
  return pick(sku, "availability");
}

function skuLabel(sku) {
  const label = pick(sku, "variant_label");
  return typeof label === "string" && label.trim() !== "" ? label : pick(sku, "internal_sku");
}

async function refreshAll({ keepEntry = false } = {}) {
  const data = await loadWorkspace();
  state.data = data;
  state.movements = {};
  const still = skuOf(state.selectedSku);
  if (!still) state.selectedSku = null;
  renderAll(keepEntry);
}

function renderAll(keepEntry) {
  renderIdentity();
  renderSummary();
  renderBlocked();
  renderSkuTable();
  renderSkuFilters();
  renderChannelsStatus();
  renderHistory();
  renderDistributionWorkspace();
  renderBulkPanel();
  if (!keepEntry) {
    closeStockEntry();
    closeCostEntry();
  }
}

function endIdentityBusy() {
  const identity = byId("product-identity");
  if (identity) identity.removeAttribute("aria-busy");
}

function renderIdentity() {
  const data = state.data || {};
  const facts = identityMetaValues(data);
  const nameNode = byId("product-name");
  const name = pick(data, "product_name");
  if (nameNode && typeof name === "string" && name.trim() !== "") {
    nameNode.textContent = name;
  }
  const keyNode = byId("product-key");
  if (keyNode) keyNode.textContent = facts.key;
  const meta = byId("product-meta");
  if (meta) {
    const cells = meta.querySelectorAll("dd");
    const values = [facts.status, facts.type, facts.revision];
    values.forEach((v, i) => {
      if (cells[i]) cells[i].textContent = String(v);
    });
    if (cells[2]) cells[2].className = "mono";
  }
  const stats = byId("product-stats");
  if (stats) {
    const values = [
      pick(data, "style_count", 0),
      Number.isInteger(pick(data, "active_variant_count"))
        ? data.active_variant_count : "—",
      Array.isArray(data.skus) ? data.skus.filter((sku) => bulkSkuStatus(sku) === "active").length : 0,
    ];
    const cells = stats.querySelectorAll(".stat-value");
    values.forEach((v, i) => {
      if (cells[i]) cells[i].textContent = fmtInt(v);
    });
  }
  renderCover();
  endIdentityBusy();
}

//: 工作区加载失败：身份头只留“加载失败 / —”，不把骨架文案伪装成就绪事实。
function renderIdentityFailure() {
  const nameNode = byId("product-name");
  if (nameNode) nameNode.textContent = "商品资料加载失败";
  const keyNode = byId("product-key");
  if (keyNode) keyNode.textContent = "—";
  const meta = byId("product-meta");
  if (meta) {
    for (const cell of meta.querySelectorAll("dd")) cell.textContent = "—";
  }
  const stats = byId("product-stats");
  if (stats) {
    for (const cell of stats.querySelectorAll(".stat-value")) cell.textContent = "—";
  }
  endIdentityBusy();
}

function renderCover() {
  const cover = byId("product-cover");
  if (!cover) return;
  clearNode(cover);
  const sha = pick(state.data, "cover_sha256");
  const title = el("span", { class: "cover-title", text: "识别封面" });
  if (typeof sha === "string" && sha !== "") {
    const img = el("img", {
      class: "cover-img", alt: "后台识别封面缩略图",
      src: API.mediaRead(state.key, sha),
    });
    img.addEventListener("error", () => {
      clearNode(cover);
      cover.append(title, el("span", { text: "主图暂不可用" }));
    });
    cover.append(title, img);
    return;
  }
  cover.append(title, el("span", { class: "cover-state", text: "暂无可用主图" }));
}

function renderSummary() {
  const node = byId("summary-chips");
  if (!node) return;
  const skus = (Array.isArray(state.data.skus) ? state.data.skus : [])
    .filter((sku) => bulkSkuStatus(sku) === "active");
  const stock = skus.every((sku) => Number.isInteger(pick(sku, "balance.on_hand")))
    ? skus.reduce((sum, sku) => sum + balanceOnHand(sku), 0) : null;
  let distributable = 0;
  let distributableKnown = true;
  let pending = 0;
  for (const sku of skus) {
    if (skuHasPendingChannel(sku)) pending += 1;
    const value = safeDistributable(balanceOnHand(sku), channelRowsForSku(sku), availabilityOf(sku));
    if (value == null) distributableKnown = false;
    else distributable += value;
  }
  const chips = node.querySelectorAll(".chip-value");
  const values = [skus.length, stock == null ? "—" : fmtInt(stock),
    distributableKnown ? fmtInt(distributable) : "—", pending];
  values.forEach((v, i) => {
    if (chips[i]) chips[i].textContent = String(v);
  });
  if (chips[3]) chips[3].className = "chip-value" + (pending > 0 ? " is-warn" : "");
}

function channelRowsForSku(sku) {
  const snapshot = state && state.channelSnapshot;
  if (!snapshot || state.channelSnapshotStatus !== "ready") return [];
  const map = snapshot.skus.get(sku.internal_sku);
  return normalizeSkuChannelRows(map, snapshot.accounts);
}

function skuHasPendingChannel(sku) {
  if (state.channelSnapshotStatus !== "ready") return true;
  if (state.channelSnapshot.pendingSkus.has(sku.internal_sku)) return true;
  const available = availabilityOf(sku);
  if (available && (available.unknown_exposure > 0
      || available.confirmed_allocated + available.unknown_exposure > pick(sku, "balance.on_hand"))) return true;
  const rows = channelRowsForSku(sku);
  return rows.some((row) => !row || ["error", "blocked"].includes(row.status)
    || (row.status === "ok" && row.quantity == null)
    || (row.quantity != null && row.quantity * (row.unitsPerSale || 1) !== row.confirmedQuantity)
    || row.unknownExposureQuantity > 0
    || row.confirmedQuantity == null || row.unknownExposureQuantity == null);
}

function renderChannelsStatus() {
  const host = byId("channels-status");
  if (!host || !state) return;
  clearNode(host);
  host.className = "channels-status";
  if (state.channelSnapshotStatus === "ready") {
    const queried = Array.from(state.channelSnapshot.skus.values())
      .flatMap((channels) => Array.from(channels.values()).flatMap((value) => Array.isArray(value) ? value : [value]))
      .map((channel) => channel.queriedAt)
      .filter((value) => value && Number.isFinite(Date.parse(value)))
      .sort((a, b) => Date.parse(a) - Date.parse(b));
    const time = queried.length ? `最近查询：${fmtClock(queried[queried.length - 1])}。` : "尚无平台查询时间。";
    host.append(el("span", { text: `已查询 ${state.channelSnapshot.accounts.length} 个渠道账号；${time}滚动不会自动刷新。` }));
  } else if (state.channelSnapshotStatus === "loading") {
    host.append(el("span", { text: "正在查询渠道账号实际库存…" }));
  } else {
    host.classList.add("is-error");
    host.append(el("span", { text: `渠道库存暂不可用：${state.channelSnapshotError || "查询失败"}。账号数量保持未知。` }));
  }
  const retry = el("button", { class: "inv-btn inv-btn-small", type: "button", text: "重新查询渠道库存" });
  retry.disabled = state.channelSnapshotStatus === "loading";
  retry.addEventListener("click", async () => {
    state.channelSnapshotStatus = "loading";
    renderChannelsStatus();
    await loadChannelSnapshot();
    renderAll(true);
  });
  host.append(retry);
}

function renderBlocked() {
  const list = byId("blocked-list");
  if (!list) return;
  clearNode(list);
  const blocked = Array.isArray(state.data.blocked)
    ? state.data.blocked : [];
  if (blocked.length === 0) {
    list.append(el("li", {
      class: "state-line muted", text: "当前没有被阻断的渠道计划。",
    }));
    return;
  }
  for (const b of blocked) {
    const sku = typeof b.internal_sku === "string" ? b.internal_sku : "—";
    list.append(blockedCard(b, sku));
  }
}

function blockedMetrics(b) {
  const int = (v, fb) => (Number.isInteger(v) ? v : fb);
  return {
    on_hand: int(b.on_hand, 0),
    confirmed: int(b.confirmed_allocated, 0),
    unknown: int(b.unknown_exposure, 0),
    remaining: int(b.remaining_publishable, 0),
    required: int(b.required, 0),
    shortage: int(b.shortage, 0),
  };
}

function metricCell(label, value, cls) {
  return el("div", {}, [
    el("dt", { text: label }),
    el("dd", { class: cls || "", text: fmtInt(value) }),
  ]);
}

function blockedCard(b, sku) {
  const m = blockedMetrics(b);
  const account = typeof b.account_label === "string" && b.account_label !== ""
    ? b.account_label
    : (typeof b.plan_id === "string" ? `计划 ${b.plan_id}` : "渠道计划");
  const card = el("li", { class: "blocked-card" });
  const head = el("div", { class: "blocked-head" }, [
    el("p", { class: "blocked-account", text: account }),
    el("span", { class: "blocked-sku mono", text: `SKU ${sku}` }),
    chip("库存不足", "err", "✕"),
  ]);
  const dl = el("dl", { class: "blocked-metrics" }, [
    metricCell("总库存", m.on_hand),
    metricCell("确认占用", m.confirmed),
    metricCell("不确定占用", m.unknown),
    metricCell("剩余", m.remaining),
    metricCell("本计划需要", m.required),
    metricCell("缺口", m.shortage, "bm-short"),
  ]);
  const actions = el("div", { class: "blocked-actions" });
  const stockWriters = allowedSkuActions(state.canWrite, pick(state.data, "capabilities"));
  const canReceive = stockWriters.indexOf("receive") !== -1;
  const addBtn = el("button", {
    class: "inv-btn inv-btn-primary", type: "button", text: "增加库存：商品入库",
    "aria-label": `为 SKU ${sku} 增加库存（商品入库）`,
    disabled: !canReceive,
  });
  addBtn.addEventListener("click", () => {
    if (isBusy() || state.bulkDraft) { alertError("批量操作尚未完成，请先处理当前批次"); return; }
    const target = skuOf(sku);
    if (!target) { alertError("未找到对应 SKU，请刷新后重试"); return; }
    openStockEntry("receive", sku);
  });
  actions.append(addBtn);
  const lowerBtn = el("button", {
    class: "inv-btn", type: "button", text: "降低发布数量", disabled: true,
    title: "需在渠道上架工具中调整该计划的发布数量（后续版本开放）",
  });
  const cancelBtn = el("button", {
    class: "inv-btn", type: "button", text: "取消计划", disabled: true,
    title: "需在渠道上架工具中取消该计划（后续版本开放）",
  });
  actions.append(lowerBtn, cancelBtn,
    el("span", { class: "hint", text: "降低发布数量与取消计划在渠道上架工具中进行，本页不代执行。" }));
  card.append(head, dl, actions);
  return card;
}

function thumbnailCell(sku) {
  const wrap = el("span", { class: "sku-thumb" });
  const sha = pick(sku, "thumbnail_sha256");
  const alt = skuLabel(sku);
  if (typeof sha === "string" && sha !== "") {
    const img = el("img", { alt: `缩略图：${alt}`, src: API.mediaRead(state.key, sha) });
    img.addEventListener("error", () => {
      const slot = el("span", { class: "thumb-slot", text: "无图" });
      clearNode(wrap);
      wrap.append(slot);
    });
    wrap.append(img);
  } else {
    wrap.append(el("span", { class: "thumb-slot", text: "无图" }));
  }
  return wrap;
}

const bulkStoreKey = () => `commerce-ops:inventory-bulk:${state.key}`;

function skuSelectable(sku) {
  return bulkSkuStatus(sku) === "active" && isSkuToken(sku && sku.internal_sku);
}

function updateSelectAll() {
  const all = document.querySelectorAll("input[data-bulk-sku]");
  const selectAll = byId("bulk-select-all");
  if (!selectAll) return;
  const checked = Array.from(all).filter((input) => input.checked).length;
  selectAll.checked = all.length > 0 && checked === all.length;
  selectAll.indeterminate = checked > 0 && checked < all.length;
}

function updateBulkSelection() {
  const count = byId("bulk-selection-count");
  if (count) count.textContent = `已选择 ${state.selectedBulkSkus.length} 个活动 SKU`;
  for (const input of document.querySelectorAll("input[data-bulk-sku]")) {
    input.checked = state.selectedBulkSkus.includes(input.dataset.bulkSku);
  }
  updateSelectAll();
  renderBulkPreview();
  renderDistributionWorkspace();
}

function selectedBulkRows() {
  return state.selectedBulkSkus.map((code) => skuOf(code)).filter(Boolean);
}

function currentBulkAction() {
  const select = byId("bulk-operation");
  return select ? select.value : "receive";
}

function renderBulkPreview() {
  const host = byId("bulk-preview");
  if (!host || state.bulkDraft) return;
  clearNode(host);
  const rows = selectedBulkRows();
  const action = currentBulkAction();
  const raw = byId("bulk-value") ? byId("bulk-value").value : "";
  const reason = byId("bulk-reason") ? byId("bulk-reason").value : "";
  const parsed = action === "stocktake" ? parseActualText(raw)
    : action === "record_cost" ? parseCostText(raw) : parseQuantityText(raw);
  const reasonProblem = reasonError(reason);
  if (rows.length === 0) {
    host.append(el("p", { class: "muted", text: "请选择活动 SKU 后预览。" }));
    return;
  }
  if (reasonProblem) host.append(el("p", { class: "entry-status is-warn", text: reasonProblem }));
  const preview = el("ul", { class: "bulk-preview-list" });
  for (const sku of rows) {
    const current = balanceOnHand(sku);
    const valueInput = el("input", { type: "text", inputmode: "numeric",
      "aria-label": `本行${action === "receive" ? "入库数量" : action === "stocktake" ? "盘点实数" : "当前采购成本"}：${sku.internal_sku}`,
      "data-bulk-value-sku": String(sku.internal_sku), value: state.bulkOverrides[sku.internal_sku]
        ?? raw, disabled: Boolean(state.bulkDraft) });
    valueInput.addEventListener("click", (event) => event.stopPropagation());
    valueInput.addEventListener("input", () => {
      state.bulkOverrides[sku.internal_sku] = valueInput.value;
      const start = valueInput.selectionStart;
      const end = valueInput.selectionEnd;
      renderBulkPreview();
      const replacement = Array.from(document.querySelectorAll("input[data-bulk-value-sku]")).find(
        (input) => input.dataset.bulkValueSku === String(sku.internal_sku));
      if (replacement) {
        replacement.focus();
        if (start !== null && end !== null) replacement.setSelectionRange(start, end);
      }
    });
    const rowParsed = action === "stocktake" ? parseActualText(valueInput.value)
      : action === "record_cost" ? parseCostText(valueInput.value) : parseQuantityText(valueInput.value);
    let values;
    if (!rowParsed.ok) {
      values = ["预览", rowParsed.message];
    } else if (action === "receive") {
      values = ["库存", `${fmtInt(current)} → ${fmtInt(current + rowParsed.value)}`];
    } else if (action === "stocktake") {
      values = ["盘点后库存", `${fmtInt(current)} → ${fmtInt(rowParsed.value)}`];
    } else {
      const cost = pick(sku, "cost_current");
      values = ["当前成本", `${cost ? clpText(cost.amount) : "—"} → ${clpText(rowParsed.value)}`];
    }
    preview.append(el("li", { class: "bulk-preview-item" + (!rowParsed.ok ? " is-risk" : "") }, [
      el("strong", { text: skuLabel(sku) }),
      el("span", { class: "mono", text: String(sku.internal_sku) }),
      valueInput,
      el("span", { text: `${values[0]}：${values[1]}` }),
    ]));
  }
  host.append(preview);
}

function persistBulkDraft() {
  try {
    window.sessionStorage.setItem(bulkStoreKey(), JSON.stringify({
      version: 1, productKey: state.key, items: state.bulkDraft.items.map((item) => ({
        bodyText: item.bodyText, key: item.key, status: item.status, message: item.message,
      })),
    }));
  } catch {
    throw new Error("无法安全保存本批恢复记录，未继续发送请求");
  }
}

function clearBulkDraftStorage() {
  try { window.sessionStorage.removeItem(bulkStoreKey()); }
  catch { throw new Error("批次已完成，但无法清除本地恢复标记；请勿重复提交并刷新核对"); }
}

function loadBulkDraft() {
  try {
    const text = window.sessionStorage.getItem(bulkStoreKey());
    if (!text) return null;
    const value = JSON.parse(text);
    if (!value || value.version !== 1 || value.productKey !== state.key
        || !Array.isArray(value.items) || value.items.length === 0) return { invalid: true };
    const items = value.items.map((item) => {
      if (!item || typeof item.key !== "string" || !item.key
          || typeof item.bodyText !== "string") throw new Error("bad draft");
      const body = JSON.parse(item.bodyText);
      if (!body || !["receive", "stocktake", "record_cost"].includes(body.action)
          || !isSkuToken(body.internal_sku)) throw new Error("bad body");
      // Legacy drafts without a revision cannot be safely rebased. Require a fresh
      // preview; never synthesize a current revision into a previously confirmed body.
      if (["receive", "stocktake"].includes(body.action)
          && (!Number.isInteger(body.expected_balance_revision)
            || body.expected_balance_revision < 0)) throw new Error("missing balance revision");
      const status = item.status === "succeeded" ? "succeeded"
        : item.status === "failed" ? "failed"
          : item.status === "in_flight" ? "unknown"
            : item.status === "unknown" ? "unknown" : "pending";
      return { body, bodyText: item.bodyText, key: item.key, status,
        message: typeof item.message === "string" ? item.message : "" };
    });
    return { productKey: state.key, items, validated: false };
  } catch {
    return { invalid: true };
  }
}

function actionAllowed(action) {
  return allowedSkuActions(state.canWrite, pick(state.data, "capabilities")).includes(action);
}

function validateBulkDraftAgainstWorkspace() {
  if (!state.bulkDraft || state.bulkDraft.invalid) return false;
  for (const item of state.bulkDraft.items) {
    if (item.status === "succeeded") continue;
    const sku = skuOf(item.body.internal_sku);
    if (!sku || !skuSelectable(sku) || !actionAllowed(item.body.action)) return false;
  }
  return true;
}

export function bulkResultMatches(data, body) {
  if (!data || typeof data !== "object" || !body) return false;
  if (body.action === "record_cost") return data.internal_sku === body.internal_sku
    && data.amount === body.amount && data.currency === "CLP" && data.set_as_current === true;
  const row = Array.isArray(data.skus) && data.skus.length === 1 ? data.skus[0] : null;
  return Boolean(row && row.internal_sku === body.internal_sku
    && Number.isInteger(row.resulting_balance) && row.resulting_balance >= 0
    && (body.action !== "stocktake" || row.resulting_balance === body.actual_quantity));
}

export function bulkReleaseAllowed(draft, busy = false) {
  return !busy && Boolean(draft && !draft.invalid && draft.reviewed
    && Array.isArray(draft.items) && draft.items.some((item) => item.status === "failed")
    && !draft.items.some((item) => ["unknown", "in_flight"].includes(item.status)));
}

function renderBulkRecovery(host) {
  if (!state.bulkDraft) return;
  const note = el("p", { class: "bulk-lock-note" });
  note.textContent = state.bulkDraft.invalid
    ? "发现无法验证或缺少库存版本的旧批次记录。批量写入已锁定；先刷新核对服务端余额，再明确放弃旧批次并重新预览。"
    : "发现未完成批次；不会自动重提。请刷新工作区核对 SKU 状态；继续时仅重试未决项，并保持原请求体与幂等键。";
  host.append(note);
  const controls = el("div", { class: "form-buttons" });
  const refresh = el("button", { id: "bulk-refresh", class: "inv-btn", type: "button", text: "刷新工作区并核对" });
  refresh.addEventListener("click", () => {
    if (isBusy()) return;
    refreshAll({ keepEntry: true }).then(() => {
      if (state.bulkDraft.invalid) {
        state.bulkDraft.reviewed = true;
        renderBulkPanel();
        return;
      }
      state.bulkDraft.reviewed = true;
      state.bulkDraft.validated = validateBulkDraftAgainstWorkspace();
      renderBulkPanel();
    }).catch((error) => setBulkStatus(`刷新失败：${error.message}`, "error"));
  });
  controls.append(refresh);
  if (state.bulkDraft.invalid) {
    const discard = el("button", { id: "bulk-discard-invalid", class: "inv-btn",
      type: "button", text: "我已核对余额，放弃旧批次并重新预览",
      disabled: !state.bulkDraft.reviewed });
    discard.addEventListener("click", () => {
      if (isBusy() || !state.bulkDraft?.invalid || !state.bulkDraft.reviewed) return;
      clearBulkDraftStorage();
      state.bulkDraft = null;
      state.selectedBulkSkus = [];
      state.bulkOverrides = {};
      setInventoryWritesDisabled(false);
      renderAll();
      setBulkStatus("旧批次已放弃；请重新预览当前余额后确认。若旧请求可能已提交，请先核对流水。", "warn");
    });
    controls.append(discard);
  }
  const canResume = !state.bulkDraft.invalid
    && !state.bulkDraft.items.some((item) => item.status === "failed")
    && state.bulkDraft.validated && validateBulkDraftAgainstWorkspace();
  const resume = el("button", { id: "bulk-resume", class: "inv-btn inv-btn-primary",
    type: "button", text: "按原请求继续未决行", disabled: !canResume });
  resume.addEventListener("click", () => resumeBulkBatch());
  controls.append(resume);
  if (!state.bulkDraft.invalid && !state.bulkDraft.items.some((item) => item.status === "unknown")
      && state.bulkDraft.items.some((item) => item.status === "failed")) {
    const release = el("button", { id: "bulk-release-failed", class: "inv-btn",
      type: "button", text: "确认不重试失败行并刷新后开启新批次",
      disabled: !bulkReleaseAllowed(state.bulkDraft, isBusy()) });
    release.addEventListener("click", async () => {
      if (!bulkReleaseAllowed(state.bulkDraft, isBusy())) return;
      const draft = state.bulkDraft;
      draft.reviewed = false;
      release.disabled = true;
      try {
        await refreshAll({ keepEntry: true });
        if (state.bulkDraft !== draft) return;
        clearBulkDraftStorage();
        state.bulkDraft = null;
        state.selectedBulkSkus = [];
        state.bulkOverrides = {};
        setInventoryWritesDisabled(false);
        renderAll();
        setBulkStatus("已保留本批结果且未重试失败行；请重新选择 SKU 开始新批次。", "warn");
      } catch (error) { setBulkStatus(error.message, "error"); }
    });
    controls.append(release);
  }
  host.append(controls);
  const list = el("ul", { class: "bulk-preview-list" });
  for (const item of Array.isArray(state.bulkDraft.items) ? state.bulkDraft.items : []) {
    const body = item.body;
    list.append(el("li", { class: "bulk-preview-item" }, [
      el("strong", { text: String(body.internal_sku) }),
      el("span", { text: `${({ receive: "增加库存", stocktake: "库存盘点", record_cost: "采购成本" })[body.action] || "操作"} · ${({ pending: "未执行", in_flight: "结果未知", unknown: "结果未知", failed: "失败", succeeded: "已成功" })[item.status] || "需复核"}` }),
      el("span", { text: item.message || "" }),
    ]));
  }
  host.append(list);
}

function setBulkStatus(message, tone = "") {
  const node = byId("bulk-status");
  if (!node) return;
  node.textContent = message;
  node.className = "entry-status" + (tone ? ` is-${tone}` : "");
}

function setInventoryWritesDisabled(disabled) {
  const selectors = ["#bulk-inventory-region input", "#bulk-inventory-region select",
    "#bulk-inventory-region #bulk-apply", "#sku-rows .sku-actions button",
    "#sku-rows input[data-bulk-sku]", "#bulk-select-all", "#show-archived-skus",
    "#blocked-list .blocked-actions button",
    "#entry-region input", "#entry-region textarea", "#entry-region button",
    "#cost-region input", "#cost-region textarea", "#cost-region button",
    "#realloc-host input", "#realloc-host button", "#realloc-review input",
    "#realloc-review button"];
  for (const selector of selectors) {
    for (const control of document.querySelectorAll(selector)) control.disabled = disabled;
  }
}

function prepareBulkBatch() {
  if (isBusy() || state.bulkDraft) return;
  const built = buildCurrentBulkOperations(() => "preview");
  if (!built.ok) { setBulkStatus(built.message, "error"); return; }
  renderBulkPreview();
  let confirm = byId("bulk-confirm");
  if (!confirm) {
    confirm = el("button", { id: "bulk-confirm", class: "inv-btn inv-btn-primary",
      type: "button", text: `确认提交 ${built.items.length} 行` });
    byId("bulk-preview").append(confirm);
  }
  confirm.textContent = `确认提交 ${built.items.length} 行`;
  confirm.disabled = false;
  confirm.onclick = () => startBulkBatch();
  setBulkStatus("请核对每行的当前值与变更后值，再确认提交。", "warn");
}

function startBulkBatch() {
  if (isBusy() || state.bulkDraft) return;
  const built = buildCurrentBulkOperations(newOpaqueId);
  if (!built.ok) { setBulkStatus(built.message, "error"); return; }
  state.bulkDraft = { productKey: state.key, items: built.items, validated: true };
  try { persistBulkDraft(); }
  catch (error) {
    state.bulkDraft = null;
    setBulkStatus(error.message, "error");
    return;
  }
  renderBulkPanel();
  executeBulkBatch();
}

function buildCurrentBulkOperations(keyFactory) {
  const rows = selectedBulkRows();
  const action = currentBulkAction();
  if (!actionAllowed(action)) return { ok: false, message: "当前账号没有该操作能力", items: [] };
  const reason = byId("bulk-reason") ? byId("bulk-reason").value : "";
  const reasonProblem = reasonError(reason);
  if (reasonProblem) return { ok: false, message: reasonProblem, items: [] };
  if (rows.length === 0) return { ok: false, message: "请至少选择一个活动 SKU", items: [] };
  const prepared = [];
  for (const sku of rows) {
    if (!skuSelectable(sku)) return { ok: false, message: `SKU ${sku.internal_sku} 已非活动状态，请刷新后重选`, items: [] };
    const raw = state.bulkOverrides[sku.internal_sku]
      ?? (byId("bulk-value") ? byId("bulk-value").value : "");
    const built = buildBulkOperations([sku], action, raw, reason, keyFactory);
    if (!built.ok) return { ok: false, message: `SKU ${sku.internal_sku}：${built.message}`, items: [] };
    if (action !== "record_cost") {
      const preview = movementPreview(action, raw, pick(sku, "balance"), availabilityOf(sku));
      if (!preview.ok) return { ok: false, message: `SKU ${sku.internal_sku}：${preview.message}`, items: [] };
      built.items[0].previewWarning = action === "stocktake"
        ? stocktakeAllocationWarning(sku, preview.projected) : "";
    }
    prepared.push(...built.items);
  }
  return { ok: true, items: prepared };
}

function stocktakeAllocationWarning(sku, projected) {
  const availability = availabilityOf(sku);
  if (!availability) return "";
  const confirmed = Number.isInteger(availability.confirmed_allocated)
    ? availability.confirmed_allocated : 0;
  const unknown = Number.isInteger(availability.unknown_exposure)
    ? availability.unknown_exposure : 0;
  const occupied = confirmed + unknown;
  return projected < occupied
    ? `盘点后库存低于渠道占用 ${fmtInt(occupied)}，保存时会被拒绝；请先减少渠道占用` : "";
}

function executeBulkBatch() {
  if (!state.bulkDraft || isBusy()) return;
  enqueueWrite("批量库存与成本", async () => {
    setInventoryWritesDisabled(true);
    setBulkStatus("正在按顺序提交；任何错误或未知结果都会停止后续行。", "warn");
    try {
      const result = await runBulkOperations(state.bulkDraft.items,
        async (bodyText, key) => {
          const payload = await apiFetch(API.actions(state.key), {
            method: "POST", body: bodyText, idempotencyKey: key,
          });
          try {
            if (!bulkResultMatches(requireData(payload, "批量保存结果"), JSON.parse(bodyText))) {
              throw new Error("invalid result");
            }
          } catch {
            const error = new Error("服务响应不完整，本行结果未知；请刷新核对后按原请求恢复");
            error.unknown = true;
            throw error;
          }
        }, () => {
          persistBulkDraft();
          renderBulkPanel();
        });
      if (result.complete) {
        clearBulkDraftStorage();
        state.bulkDraft = null;
        state.selectedBulkSkus = [];
        await refreshAll();
        setBulkStatus("批量操作全部完成；工作区已重新读取服务器值。", "ok");
      } else {
        state.bulkDraft.validated = false;
        persistBulkDraft();
        const item = result.items[result.stoppedAt];
        const unknown = item && item.status === "unknown";
        setBulkStatus(unknown
          ? `SKU ${item.body.internal_sku} 结果未知，批次已停止。刷新核对后只能用原请求体与幂等键重试。`
          : `SKU ${item ? item.body.internal_sku : "—"} 操作失败，批次已停止；成功行不会重发，后续行未执行。`,
        unknown ? "warn" : "error");
      }
    } catch (error) {
      if (state.bulkDraft) state.bulkDraft.validated = false;
      setBulkStatus(error.message || ERROR_FALLBACK_TEXT, "error");
    } finally {
      setInventoryWritesDisabled(false);
      renderBulkPanel();
      renderSkuTable();
    }
  }).then(() => {
    renderAll();
  }).catch((error) => setBulkStatus(error.message || ERROR_FALLBACK_TEXT, "error"));
}

function resumeBulkBatch() {
  if (!state.bulkDraft || isBusy()) return;
  if (!state.bulkDraft.validated || !validateBulkDraftAgainstWorkspace()) {
    setBulkStatus("SKU 状态或操作能力已变化，不能继续该批次。请人工核对服务端状态。", "error");
    return;
  }
  state.bulkDraft.validated = false;
  executeBulkBatch();
}

function renderBulkPanel() {
  const region = byId("bulk-inventory-region");
  if (!region || !state || !state.data) return;
  const hasPermission = ["receive", "stocktake", "record_cost"].some(actionAllowed);
  region.hidden = !state.canWrite || (!hasPermission && !state.bulkDraft)
    || state.skuView !== "active";
  if (region.hidden) return;
  if (!state.bulkDraft) ensureBulkControls();
  const select = byId("bulk-operation");
  if (select && !state.bulkDraft) {
    for (const option of select.options) option.hidden = !actionAllowed(option.value);
    if (!actionAllowed(select.value)) {
      select.value = ["receive", "stocktake", "record_cost"].find(actionAllowed) || "receive";
    }
  }
  if (state.bulkDraft) {
    const host = byId("bulk-preview");
    clearNode(host);
    renderBulkRecovery(host);
    for (const input of region.querySelectorAll("input,select,button")) {
      if (["bulk-refresh", "bulk-resume", "bulk-release-failed"].includes(input.id)) continue;
      input.disabled = true;
    }
    setInventoryWritesDisabled(true);
    return;
  }
  const count = byId("bulk-selection-count");
  if (count) count.textContent = `已选择 ${state.selectedBulkSkus.length} 个活动 SKU`;
  renderBulkPreview();
}

function ensureBulkControls() {
  const host = byId("bulk-controls");
  if (!host || byId("bulk-operation")) return;
  const operation = el("select", { id: "bulk-operation", "aria-label": "批量操作" }, [
    el("option", { value: "receive", text: "增加库存" }),
    el("option", { value: "stocktake", text: "盘点为指定数量" }),
    el("option", { value: "record_cost", text: "设为当前采购成本" }),
  ]);
  const value = el("input", { id: "bulk-value", type: "text", inputmode: "numeric",
    "aria-label": "批量数量或成本" });
  const reason = el("input", { id: "bulk-reason", type: "text", maxlength: "500",
    "aria-label": "批量操作理由" });
  const apply = el("button", { id: "bulk-apply", class: "inv-btn inv-btn-primary",
    type: "button", text: "预览所选行" });
  const labels = [
    el("label", { text: "批量操作" }, [operation]),
    el("label", { text: "统一默认值" }, [value]),
    el("label", { text: "操作理由（必填）" }, [reason]),
  ];
  host.append(...labels, apply);
  for (const control of [value, reason]) control.addEventListener("input", () => renderBulkPreview());
  operation.addEventListener("change", () => {
    state.bulkOverrides = {};
    renderBulkPreview();
  });
  apply.addEventListener("click", () => prepareBulkBatch());
}

function initBulkControls() {}

function renderSkuFilters() {
  const host = byId("sku-filter-controls");
  if (!host || !state) return;
  clearNode(host);
  const accountSelect = el("select", { id: "channel-account-filter",
    "aria-label": "筛选渠道账号" });
  accountSelect.append(el("option", { value: "all", text: "全部渠道账号" }));
  for (const account of state.channelSnapshot.accounts) {
    accountSelect.append(el("option", { value: account.key, text: account.label }));
  }
  accountSelect.value = state.accountFilter || "all";
  accountSelect.disabled = state.channelSnapshotStatus !== "ready"
    || state.channelSnapshot.accounts.length < 2;
  accountSelect.addEventListener("change", () => {
    state.accountFilter = accountSelect.value;
    renderSkuTable();
  });
  host.append(el("label", { class: "filter-label", for: "channel-account-filter",
    text: "账号" }), accountSelect);
  const pending = el("input", { id: "pending-only-filter", type: "checkbox",
    checked: state.pendingOnly, "aria-label": "仅看待处理 SKU" });
  pending.addEventListener("change", () => {
    state.pendingOnly = pending.checked;
    renderSkuTable();
  });
  host.append(el("label", { class: "filter-check" }, [pending, "仅看待处理"]));
  const archived = el("button", { id: "show-archived-skus", class: "inv-btn",
    type: "button", text: state.skuView === "active" ? "查看归档 SKU" : "查看活动 SKU",
    "aria-pressed": state.skuView === "archived" ? "true" : "false" });
  archived.addEventListener("click", () => {
    if (isBusy() || state.bulkDraft) return;
    state.skuView = state.skuView === "active" ? "archived" : "active";
    state.selectedBulkSkus = [];
    archived.textContent = state.skuView === "active" ? "查看归档 SKU" : "查看活动 SKU";
    archived.setAttribute("aria-pressed", state.skuView === "archived" ? "true" : "false");
    renderSkuTable();
    renderBulkPanel();
  });
  host.append(archived);
}

function renderSkuTable() {
  const tbody = byId("sku-rows");
  if (!tbody) return;
  clearNode(tbody);
  const headRow = byId("sku-columns");
  if (headRow) {
    clearNode(headRow);
    const selectHead = el("th", { id: "bulk-select-header", scope: "col", text: "选择" });
    if (state.canWrite && state.skuView === "active" && !state.bulkDraft) {
      const selectAll = el("input", { id: "bulk-select-all", class: "bulk-checkbox",
        type: "checkbox", "aria-label": "全选当前活动 SKU" });
      selectAll.addEventListener("change", () => {
        const candidates = visibleSkus().filter((sku) => skuSelectable(sku));
        state.selectedBulkSkus = selectAll.checked
          ? candidates.map((sku) => sku.internal_sku) : [];
        updateBulkSelection();
        renderSkuTable();
      });
      selectHead.append(" ", selectAll);
    }
    headRow.append(selectHead,
      el("th", { scope: "col", text: "商品 SKU" }),
      el("th", { scope: "col", class: "num", text: "仓库实物" }));
    for (const account of visibleAccounts()) {
      headRow.append(el("th", { scope: "col", class: "num channel-heading",
        text: account.label, title: account.channel || account.label }));
    }
    headRow.append(el("th", { scope: "col", class: "num", text: "可再分配" }),
      el("th", { scope: "col", text: "操作" }));
  }
  const allSkus = Array.isArray(state.data.skus) ? state.data.skus : [];
  const skus = visibleSkus();
  state.bundleActionKeys = new Set();
  if (skus.length === 0) {
    const colspan = 5 + visibleAccounts().length;
    tbody.append(el("tr", {}, [el("td", {
      colspan: String(colspan), class: "state-line muted",
      text: state.skuView === "active" ? "当前没有活动 SKU。" : "当前没有归档或状态异常 SKU。",
    })]));
    renderBulkPanel();
    return;
  }
  for (const sku of skus) {
    tbody.append(skuRow(sku));
  }
  updateSelectAll();
}

function visibleSkus() {
  const all = Array.isArray(state.data.skus) ? state.data.skus : [];
  return all.filter((sku) => (state.skuView === "active"
    ? bulkSkuStatus(sku) === "active" : bulkSkuStatus(sku) !== "active")
    && (!state.pendingOnly || skuHasPendingChannel(sku)));
}

function visibleAccounts() {
  const accounts = state.channelSnapshot.accounts;
  if (state.accountFilter && state.accountFilter !== "all") {
    return accounts.filter((account) => account.key === state.accountFilter);
  }
  return accounts;
}

function skuRow(sku) {
  const code = String(sku.internal_sku);
  const onHand = balanceOnHand(sku);
  const balance = pick(sku, "balance");
  const channelRows = channelRowsForSku(sku);
  const status = bulkSkuStatus(sku);
  const actions = status === "unknown" ? []
    : allowedSkuActions(state.canWrite, pick(state.data, "capabilities"));

  const tr = el("tr", {
    class: "sku-row" + (state.selectedSku === code ? " is-selected" : "")
      + (skuHasPendingChannel(sku) ? " is-pending" : ""),
    "data-sku": code,
  });
  const selectTd = el("td", { class: "sku-select" });
  if (state.canWrite && status === "active" && state.skuView === "active"
      && !state.bulkDraft && skuSelectable(sku)) {
    const checkbox = el("input", { type: "checkbox", class: "bulk-checkbox",
      "data-bulk-sku": code, "aria-label": `选择活动 SKU ${code} 批量编辑` });
    checkbox.checked = state.selectedBulkSkus.includes(code);
    checkbox.addEventListener("click", (event) => event.stopPropagation());
    checkbox.addEventListener("click", (event) => event.stopPropagation());
    checkbox.addEventListener("change", () => {
      if (checkbox.checked && !state.selectedBulkSkus.includes(code)) state.selectedBulkSkus.push(code);
      if (!checkbox.checked) state.selectedBulkSkus = state.selectedBulkSkus.filter((item) => item !== code);
      updateBulkSelection();
      updateSelectAll();
    });
    selectTd.append(checkbox);
  } else if (status !== "active") {
    selectTd.append(el("span", { class: "sku-status-label",
      text: status === "archived" ? "归档" : "状态需复核" }));
  }
  const skuTd = el("td", { class: "sku-identity-cell" });
  const thumb = thumbnailCell(sku);
  skuTd.append(thumb);
  const currentCost = pick(sku, "cost_current");
  skuTd.append(el("div", {}, [
    el("p", { class: "sku-title" }, [
      el("span", { class: "sku-variant", text: skuLabel(sku) }),
      el("span", { class: "sku-code", text: code }),
    ]),
    el("span", { class: currentCost == null ? "sku-sub cost-none" : "sku-sub",
      text: currentCost == null ? "未记录采购成本" : `成本 ${clpText(pick(currentCost, "amount"))}` }),
    status !== "active" ? el("span", { class: "sku-sub", text: status === "archived" ? "已归档" : "状态需复核" }) : null,
  ]));
  const stockTd = el("td", {
    class: "num",
    title: balance == null ? "尚无已确认的库存余额" : "",
    text: balance == null ? "—" : fmtInt(onHand),
  });
  const channelMap = state.channelSnapshot.skus.get(code);
  const channelCells = [];
  for (const account of visibleAccounts()) {
    const linkRowsValue = channelMap && channelMap.get(account.key);
    const linkRows = Array.isArray(linkRowsValue) ? linkRowsValue : linkRowsValue ? [linkRowsValue] : [];
    const channel = linkRows[0];
    const statusText = state.channelSnapshotStatus === "ready"
      ? channelStatusText(channel ? channel.status : "unpublished", channel && channel.quantity) : "查询失败";
    const cellStatus = channel ? channel.status : "unpublished";
    const tone = !["ok", "unpublished"].includes(cellStatus) ? " is-channel-risk"
      : cellStatus === "unpublished" ? " is-channel-muted" : "";
    const accountRows = linkRows;
    const packagedRows = accountRows.filter((item) => item.unitsPerSale > 1 || item.packagingId);
    let cell;
    if (packagedRows.length || accountRows.length > 1) {
      const aggregate = channel?.accountConfirmedQuantity;
      const unknownAggregate = channel?.accountUnknownExposureQuantity;
      const aggregateText = Number.isInteger(aggregate) ? `${fmtInt(aggregate)} 件` : "未知";
      const summaryText = accountRows.length > 1
        ? `${accountRows.length} 个销售链接 · 共占用 ${aggregateText}`
        : channel.fixedBundle
          ? `${channel.packagingName || "固定组合"} · 本 SKU 每套 ${channel.componentQuantityPerSet ?? "未知"} 件 · 平台剩余 ${channel.quantity == null ? "未知" : fmtInt(channel.quantity)} 套 · 本 SKU 占用 ${Number.isInteger(channel.confirmedQuantity) ? `${fmtInt(channel.confirmedQuantity)} 件` : "未知"}`
          : `${channel.unitsPerSale} 件装 · 可售 ${channel.quantity == null ? "未知" : fmtInt(channel.quantity)} 套 · 占用 ${Number.isInteger(channel.confirmedQuantity) ? `${fmtInt(channel.confirmedQuantity)} 件` : "未知"}`;
      const details = el("details", { class: "channel-link-details" });
      details.append(el("summary", { text: summaryText }));
      const list = el("ul", { class: "channel-link-list" });
      for (const item of accountRows) {
        const unitLabel = item.unitsPerSale > 1 ? `${item.unitsPerSale} 件装` : "单件";
        const quantityLabel = item.unitsPerSale > 1 ? "套" : "件";
        const identity = [item.listingKey, item.memberKey, item.externalMemberId].filter(Boolean).join(" / ");
        const composition = item.bundleComponents.length
          ? ` · 组成 ${item.bundleComponents.map((component) => `${component.internalSku}×${component.quantity}`).join(" / ")}` : "";
        const text = item.fixedBundle
          ? `${item.packagingName || "固定组合"} · 本 SKU 每套 ${item.componentQuantityPerSet ?? "未知"} 件 · 平台剩余 ${item.quantity == null ? "未知" : fmtInt(item.quantity)} 套 · 本 SKU 占用 ${Number.isInteger(item.confirmedQuantity) ? `${fmtInt(item.confirmedQuantity)} 件` : "未知"}${item.unknownExposureQuantity > 0 ? ` · 未知占用 ${fmtInt(item.unknownExposureQuantity)} 件` : ""}${composition}${item.canAdjustBundle ? "" : item.adjustBundleReason ? ` · ${channelReasonText(item.adjustBundleReason)}` : ""}`
          : `${unitLabel} · 可售 ${item.quantity == null ? "未知" : fmtInt(item.quantity)} ${quantityLabel} · 占用 ${Number.isInteger(item.confirmedQuantity) ? `${fmtInt(item.confirmedQuantity)} 件` : "未知"}${item.unknownExposureQuantity > 0 ? ` · 未知占用 ${fmtInt(item.unknownExposureQuantity)} 件` : ""}`;
        const row = el("li", { text });
        if (identity) row.title = identity;
        if (item.fixedBundle && item.canAdjustBundle && state.canWrite
            && state.channelSnapshot.capabilities.preview && item.listingKey && item.memberKey) {
          const actionKey = JSON.stringify([item.key, item.listingKey, item.memberKey]);
          if (!state.bundleActionKeys.has(actionKey)) {
            state.bundleActionKeys.add(actionKey);
            const adjust = el("button", { class: "inv-btn bundle-quantity-action", type: "button",
              text: "调整组合可售套数",
              "aria-label": `调整${item.packagingName || "固定组合"}的可售套数` });
            adjust.addEventListener("click", (event) => {
              event.stopPropagation();
              openBundleQuantityEditor(item);
            });
            row.append(el("br"), adjust);
          }
        }
        list.append(row);
      }
      if (accountRows.length > 1 && Number.isInteger(unknownAggregate) && unknownAggregate > 0) {
        list.append(el("li", { text: `账号内另有未知占用 ${fmtInt(unknownAggregate)} 件` }));
      }
      details.append(list);
      cell = el("td", { class: `num channel-value${tone}` });
      cell.append(details);
    } else {
      cell = el("td", { class: `num channel-value${tone}`,
        text: statusText, title: channel && channel.reason ? channelReasonText(channel.reason) : account.label });
    }
    channelCells.push(cell);
  }
  const distributable = safeDistributable(onHand, channelRows, availabilityOf(sku));
  const remainingTd = el("td", { class: "num distributable-value",
    text: distributable == null ? "—" : fmtInt(distributable),
    title: distributable == null ? "本地占用快照不完整，暂无法计算" : "仓库库存扣除确认占用与不确定占用" });
  const actTd = el("td", { class: "sku-actions" });
  const histBtn = el("button", {
    class: "inv-btn", type: "button", text: actions.length > 0 ? "历史" : "查看历史",
    "aria-label": `查看 SKU ${code} 的库存与成本历史`,
  });
  histBtn.addEventListener("click", (event) => { event.stopPropagation(); selectSku(code, true); });
  if (actions.length > 0) {
    if (actions.includes("stocktake")) actTd.append(rowActionButton("盘点库存", "stocktake", code));
    else if (actions.includes("receive") || actions.includes("issue")) {
      actTd.append(rowActionButton("调整库存", actions.includes("receive") ? "receive" : "issue", code));
    }
    if (actions.includes("record_cost")) actTd.append(rowActionButton("成本", "record_cost", code));
    actTd.append(histBtn);
  } else if (!state.canWrite) {
    actTd.append(histBtn);
    actTd.append(el("span", { class: "hint", text: "只读查看，不可写入" }));
  } else {
    actTd.append(histBtn);
    actTd.append(el("span", { class: "hint", text: "当前无可执行操作" }));
  }
  if (status === "active" && state.canWrite && state.channelSnapshotStatus === "ready"
      && state.channelSnapshot.capabilities.preview && state.channelSnapshot.accounts.length) {
    const distribute = el("button", { class: "inv-btn", type: "button", text: "分配渠道",
      "aria-label": `为 SKU ${code} 设置渠道库存目标` });
    distribute.addEventListener("click", (event) => {
      event.stopPropagation();
      includeDistributionSkus([code], { focusCode: code });
    });
    actTd.append(distribute);
  }
  tr.append(selectTd, skuTd, stockTd, ...channelCells, remainingTd, actTd);
  tr.addEventListener("click", () => selectSku(code, false));
  return tr;
}

function cellNumber(avail, field) {
  if (avail == null) return "—";
  const v = avail[field];
  return Number.isInteger(v) ? fmtInt(v) : "—";
}

function rowActionButton(label, act, code) {
  const b = el("button", {
    class: "inv-btn", type: "button", text: label,
    "aria-label": `${label}：SKU ${code}`,
  });
  b.addEventListener("click", (event) => {
    event.stopPropagation();
    if (isBusy() || state.bulkDraft) { alertError("批量操作尚未完成，请先处理当前批次"); return; }
    if (act === "record_cost") openCostEntry(code);
    else openStockEntry(act === "stocktake" ? "stocktake" : act, code);
  });
  return b;
}

function selectSku(code, scroll) {
  if (state.selectedSku === code) {
    if (scroll) scrollToHistory();
    return;
  }
  state.selectedSku = code;
  const rows = document.querySelectorAll("#sku-rows .sku-row");
  for (const row of rows) {
    row.classList.toggle("is-selected", row.dataset.sku === code);
  }
  renderHistory();
  if (scroll) scrollToHistory();
}

function scrollToHistory() {
  const host = byId("panel-inventory");
  const title = byId("history-title");
  const disclosure = title && title.closest("details");
  if (disclosure) disclosure.open = true;
  if (title && title.scrollIntoView) {
    title.scrollIntoView({ behavior: "smooth", block: "center" });
    title.focus({ preventScroll: true });
  } else if (host) {
    host.focus();
  }
}

/* ---------------------------------------------------------------------------
 * 历史（库存历史 / 成本历史 分区）
 * ------------------------------------------------------------------------- */

function renderHistory() {
  const stockList = byId("stock-history");
  const costList = byId("cost-history");
  if (!stockList || !costList) return;
  clearNode(stockList);
  clearNode(costList);
  const sku = state.selectedSku ? skuOf(state.selectedSku) : null;
  if (!sku) {
    stockList.append(el("li", {
      class: "h-row-empty", text: "在上方选择一个 SKU 后查看库存流水。",
    }));
    costList.append(el("li", {
      class: "h-row-empty", text: "在上方选择一个 SKU 后查看成本历史。",
    }));
    return;
  }
  renderCostHistory(costList, sku);
  renderStockHistory(stockList, sku);
}

function renderCostHistory(list, sku) {
  const history = Array.isArray(pick(sku, "cost_history"))
    ? pick(sku, "cost_history") : [];
  if (history.length === 0) {
    list.append(el("li", {
      class: "h-row-empty",
      text: "该 SKU 暂无成本记录；缺成本仅提示，不阻断库存操作。",
    }));
    return;
  }
  for (const rec of history) {
    const li = el("li", { class: "h-row" });
    const top = el("div", { class: "h-top" }, [
      el("span", {
        class: "h-qty", text: clpText(pick(rec, "amount")),
      }),
    ]);
    if (rec.set_as_current === true) top.append(chip("当前成本", "ok", "✓"));
    li.append(top);
    const metaBits = [fmtClock(pick(rec, "created_at"))];
    const reference = pick(rec, "receipt_reference");
    if (reference) metaBits.push(`参考 ${reference}`);
    const actor = pick(rec, "created_by");
    if (actor) metaBits.push(`操作人 ${actor}`);
    li.append(el("p", { class: "h-meta", text: metaBits.join(" · ") }));
    const reason = pick(rec, "reason");
    if (reason) li.append(el("p", { class: "h-reason", text: reason }));
    list.append(li);
  }
}

function renderStockHistory(list, sku) {
  const code = sku.internal_sku;
  if (!isSkuToken(code)) {
    list.append(el("li", {
      class: "h-row-empty", text: "SKU 标识无效，无法读取库存流水。",
    }));
    return;
  }
  list.setAttribute("aria-busy", "true");
  list.dataset.reqSku = code;
  list.append(el("li", { class: "state-line muted", text: "正在载入库存流水…" }));
  const isCurrent = () => list.dataset.reqSku === code;
  loadMovements(code)
    .then((items) => {
      if (!isCurrent()) return; // 用户已切换 SKU：丢弃过期响应
      list.removeAttribute("aria-busy");
      clearNode(list);
      if (items.length === 0) {
        list.append(el("li", {
          class: "h-row-empty", text: "该 SKU 暂无库存流水（未开启账本时无流水）。",
        }));
        return;
      }
      for (const m of items) {
        list.append(movementRow(m));
      }
    })
    .catch((err) => {
      if (!isCurrent()) return;
      list.removeAttribute("aria-busy");
      clearNode(list);
      const li = el("li", { class: "h-row-empty" });
      li.append(el("span", { text: `库存流水加载失败：${err.message}` }));
      const retry = el("button", {
        class: "inv-btn", type: "button", text: "重试",
        "aria-label": "重新加载库存流水",
      });
      retry.addEventListener("click", () => {
        delete state.movements[code];
        clearNode(list);
        renderStockHistory(list, sku);
      });
      li.append(" ", retry);
      list.append(li);
    });
}

function movementRow(m) {
  const qty = Number(pick(m, "quantity_delta", 0));
  const typeToken = pick(m, "movement_type");
  const li = el("li", { class: "h-row" });
  const typeZh = movementLabel(typeToken, qty);
  const top = el("div", { class: "h-top" });
  top.append(chip(typeZh || "未知类型", typeZh ? "neutral" : "risk",
    typeZh ? "" : "?"));
  const qtyClass = qty > 0 ? "up" : (qty < 0 ? "down" : "zero");
  top.append(el("span", {
    class: `h-qty ${qtyClass}`,
    text: `${qtyWord(qty)} ${fmtSigned(qty)}`,
  }));
  const resulting = pick(m, "resulting_balance");
  if (Number.isInteger(resulting)) {
    top.append(el("span", { class: "sku-sub", text: `余额 ${fmtInt(resulting)}` }));
  }
  li.append(top);
  const metaBits = [fmtClock(pick(m, "occurred_at"))];
  const actor = pick(m, "actor_id");
  if (actor) metaBits.push(`操作人 ${actor}`);
  li.append(el("p", { class: "h-meta", text: metaBits.join(" · ") }));
  const reason = pick(m, "reason");
  if (reason) li.append(el("p", { class: "h-reason", text: reason }));
  return li;
}

/* ---------------------------------------------------------------------------
 * 库存变动工作区与采购成本（同一页面、两个独立入口）
 * 商品入库 / 商品出库 / 库存盘点在同一工作区内以切换式入口呈现，字段、说明、
 * 余额与可用量校验及实时预览随类型变化；采购成本独立渲染，不改动库存数量，
 * 也不合并进库存变动动作。
 * ------------------------------------------------------------------------- */

const ENTRY_OP_META = Object.freeze({
  receive: Object.freeze({
    title: "商品入库",
    tab: "商品入库",
    summary: "收货增加库存",
    intro: "按实际收货增加总库存：数量必须为正整数，提交后形成一笔商品入库流水。",
    fieldLabel: "入库数量（正整数）",
    fieldHint: "数量必须是大于等于 1 的整数；入库只增加总库存，不改变渠道占用。",
  }),
  issue: Object.freeze({
    title: "商品出库",
    tab: "商品出库",
    summary: "发出减少库存",
    intro: "按实际发出减少总库存：数量必须为正整数，且不得超过当前总库存。",
    fieldLabel: "出库数量（正整数）",
    fieldHint: "数量必须是大于等于 1 的整数；出库后库存不得低于渠道确认与状态未知占用合计。",
  }),
  stocktake: Object.freeze({
    title: "库存盘点",
    tab: "库存盘点",
    summary: "实盘校正账面",
    intro: "以实盘数校正账面；实盘数不能低于渠道确认与状态未知占用合计。无渠道占用时可填 0。",
    fieldLabel: "实盘数（物理清点结果）",
    fieldHint: "实盘数必须是大于等于 0 的整数；差额 = 实盘数 − 系统数。",
  }),
  record_cost: Object.freeze({
    title: "录入采购成本",
    tab: "采购成本",
    summary: "追加成本记录",
    intro: "追加一条采购成本记录：CLP 正整数，不改变库存数量。",
    fieldLabel: "金额（CLP，正整数）",
    fieldHint: "金额必须是大于等于 1 的整数（CLP）；采购成本与库存变动相互独立。",
  }),
});

//: 服务端能力允许的库存变动类型（稳定顺序；Viewer 恒为空）。
function allowedStockOps() {
  const allowed = allowedSkuActions(state.canWrite, pick(state.data, "capabilities"));
  return MOVEMENT_OPS.filter((op) => allowed.indexOf(op) !== -1);
}

function focusRegion(region) {
  const first = region.querySelector("#inv-qty, #cost-amount")
    || region.querySelector("input, textarea, button");
  if (!first) return;
  if (region.scrollIntoView) {
    region.scrollIntoView({ behavior: "smooth", block: "center" });
  }
  first.focus({ preventScroll: true });
}

//: 打开库存变动工作区（可指定初始操作类型；仅允许服务端能力内的类型）。
function openStockEntry(op, code, { focus = true, resetStatus = true,
  initialValue = "", initialReason = "" } = {}) {
  const region = byId("entry-region");
  const body = byId("entry-body");
  if (!region || !body) return;
  if (MOVEMENT_OPS.indexOf(op) === -1) { alertError("不支持的库存变动类型"); return; }
  const sku = skuOf(code);
  if (!sku) { alertError("未找到对应 SKU，请刷新后重试"); return; }
  if (allowedStockOps().indexOf(op) === -1) {
    alertError("当前角色没有该库存变动的权限（以服务端能力为准）");
    return;
  }
  closeCostEntry();
  const title = byId("entry-title");
  if (title) title.textContent = `库存变动工作区 — ${skuLabel(sku)}`;
  const drawer = byId("inventory-editor");
  if (drawer) drawer.setAttribute("aria-labelledby", "entry-title");
  const close = el("button", { class: "inv-btn drawer-close", type: "button",
    text: "关闭", "aria-label": "关闭库存编辑侧栏" });
  close.addEventListener("click", closeInventoryEditor);
  const drawerHead = region.querySelector(".drawer-head");
  if (drawerHead) {
    const prior = drawerHead.querySelector(".drawer-close");
    if (prior) prior.remove();
    drawerHead.append(close);
  }
  clearNode(body);
  if (resetStatus) setStatus("", "");
  body.append(stockEntryPanel(sku, op, { initialValue, initialReason }));
  region.hidden = false;
  if (drawer && !drawer.open) drawer.showModal();
  if (focus) focusRegion(region);
}

function closeStockEntry() {
  const region = byId("entry-region");
  if (!region) return;
  region.hidden = true;
  clearNode(byId("entry-body"));
  setStatus("", "");
  closeDrawerIfEmpty();
}

//: 打开采购成本入口（独立于库存变动工作区）。
function openCostEntry(code, { focus = true, resetStatus = true } = {}) {
  const region = byId("cost-region");
  const body = byId("cost-body");
  if (!region || !body) return;
  const sku = skuOf(code);
  if (!sku) { alertError("未找到对应 SKU，请刷新后重试"); return; }
  const allowed = allowedSkuActions(state.canWrite, pick(state.data, "capabilities"));
  if (allowed.indexOf("record_cost") === -1) {
    alertError("当前角色没有采购成本录入权限（以服务端能力为准）");
    return;
  }
  closeStockEntry();
  clearNode(body);
  if (resetStatus) setCostStatus("", "");
  const drawer = byId("inventory-editor");
  if (drawer) drawer.setAttribute("aria-labelledby", "cost-title");
  const close = el("button", { class: "inv-btn drawer-close", type: "button",
    text: "关闭", "aria-label": "关闭成本编辑侧栏" });
  close.addEventListener("click", closeInventoryEditor);
  const drawerHead = region.querySelector(".drawer-head");
  if (drawerHead) {
    const prior = drawerHead.querySelector(".drawer-close");
    if (prior) prior.remove();
    drawerHead.append(close);
  }
  body.append(costEntryForm(sku));
  region.hidden = false;
  if (drawer && !drawer.open) drawer.showModal();
  if (focus) focusRegion(region);
}

function closeCostEntry() {
  const region = byId("cost-region");
  if (!region) return;
  region.hidden = true;
  clearNode(byId("cost-body"));
  setCostStatus("", "");
  closeDrawerIfEmpty();
}

function closeDrawerIfEmpty() {
  const dialog = byId("inventory-editor");
  if (dialog && dialog.open && byId("entry-region")?.hidden && byId("cost-region")?.hidden) {
    dialog.close();
  }
}

function closeInventoryEditor() {
  const entry = byId("entry-region");
  const cost = byId("cost-region");
  if (entry) { entry.hidden = true; clearNode(byId("entry-body")); setStatus("", ""); }
  if (cost) { cost.hidden = true; clearNode(byId("cost-body")); setCostStatus("", ""); }
  const dialog = byId("inventory-editor");
  if (dialog && dialog.open) dialog.close();
}

function numberInput(attrs) {
  return el("input", Object.assign({ type: "number", min: "0" }, attrs));
}

function stockEntryPanel(sku, op, initial = {}) {
  const panel = el("div", { class: "entry-panel" });
  panel.append(entryContext(sku), entrySwitch(sku, op));
  panel.append(el("p", {
    class: "hint muted entry-intro", text: ENTRY_OP_META[op].intro,
  }));
  panel.append(stockEntryForm(sku, op, initial));
  return panel;
}

//: 工作区上下文：SKU + 当前总库存 + 渠道占用与剩余可用量（服务端事实，缺失以 “—” 表达）。
function entryContext(sku) {
  const avail = availabilityOf(sku);
  const dl = el("dl", { class: "entry-balance" });
  const cell = (label, text) => {
    const wrap = el("div");
    wrap.append(el("dt", { text: label }), el("dd", { class: "mono", text }));
    return wrap;
  };
  dl.append(
    cell("当前总库存", fmtInt(balanceOnHand(sku))),
    cell("确认占用", cellNumber(avail, "confirmed_allocated")),
    cell("不确定占用", cellNumber(avail, "unknown_exposure")),
    cell("剩余可发布", cellNumber(avail, "remaining_publishable")),
  );
  return el("div", { class: "entry-context" }, [
    el("p", { class: "entry-sku" }, [
      el("span", { class: "sku-variant", text: skuLabel(sku) }),
      el("span", { class: "sku-code", text: String(sku.internal_sku) }),
    ]),
    dl,
  ]);
}

//: 切换式操作入口：入库 / 出库 / 盘点各自独立（不合并为通用“更改库存”动作）。
function entrySwitch(sku, op) {
  const wrap = el("div", {
    class: "entry-switch", role: "group", "aria-label": "库存变动类型",
  });
  for (const candidate of allowedStockOps()) {
    const meta = ENTRY_OP_META[candidate];
    const active = candidate === op;
    const btn = el("button", {
      class: "entry-op" + (active ? " is-active" : ""),
      type: "button", "aria-pressed": active ? "true" : "false",
      "aria-label": `切换到${meta.tab}：${meta.summary}`,
    });
    btn.append(
      el("span", { class: "entry-op-title", text: meta.tab }),
      el("small", { text: meta.summary }),
    );
    btn.addEventListener("click", () => {
      if (isBusy() || state.bulkDraft) { setStatus("批量操作尚未完成，请先处理当前批次", "warn"); return; }
      if (!active) openStockEntry(candidate, String(sku.internal_sku));
    });
    wrap.append(btn);
  }
  return wrap;
}

function stockEntryForm(sku, op, initial = {}) {
  const code = String(sku.internal_sku);
  const meta = ENTRY_OP_META[op];
  const form = el("div", { class: "entry-form" });
  const field = el("div", { class: "field" });
  const input = numberInput({
    id: "inv-qty", "aria-label": meta.fieldLabel,
    min: op === "stocktake" ? "0" : "1",
    value: typeof initial.initialValue === "string" ? initial.initialValue : "",
  });
  const err = el("p", {
    class: "field-hint field-hint-error", "aria-live": "polite",
  });
  field.append(
    el("label", { class: "field-label", for: "inv-qty", text: meta.fieldLabel }),
    input,
    el("p", { class: "field-hint muted", text: meta.fieldHint }),
    err,
  );
  form.append(field);

  const preview = el("div", { class: "entry-preview", "aria-live": "polite" });
  form.append(preview);

  const reasonField = el("div", { class: "field" });
  const reasonInput = el("textarea", {
    id: "inv-reason", rows: "2", "aria-label": "原因（必填）",
    placeholder: "说明本次操作的业务原因（必填）…",
  });
  reasonInput.value = typeof initial.initialReason === "string" ? initial.initialReason : "";
  reasonField.append(el("label", {
    class: "field-label", for: "inv-reason", text: "原因（必填）",
  }), reasonInput);
  form.append(reasonField);

  const sync = () => {
    const raw = input.value;
    const parsed = op === "stocktake" ? parseActualText(raw) : parseQuantityText(raw);
    const previewData = raw.trim() === "" || !parsed.ok
      ? movementPreview(op, "", pick(sku, "balance"), availabilityOf(sku))
      : movementPreview(op, raw, pick(sku, "balance"), availabilityOf(sku));
    const hasValue = raw.trim() !== "" && parsed.ok;
    err.textContent = hasValue || raw.trim() === "" ? "" : parsed.message;
    renderPreview(preview, previewData, hasValue, raw.trim() !== "");
    submit.disabled = hasValue && !previewData.ok;
    submit.setAttribute("aria-label", submit.dataset.reviewed
      ? `确认保存${meta.title}（SKU ${code}）`
      : `预览${meta.title}（SKU ${code}）`);
    if (hasValue && previewData.blockedByAvailability) {
      const locate = el("button", { class: "inv-btn", type: "button",
        text: "前往渠道分配，先减少占用" });
      locate.addEventListener("click", () => {
        closeStockEntry();
        includeDistributionSkus([code], { focusCode: code });
      });
      preview.append(locate);
    }
    const snapshot = `${input.value}\n${reasonInput.value.trim()}`;
    if (submit && submit.dataset.reviewed !== snapshot) {
      delete submit.dataset.reviewed;
      submit.textContent = "预览本次库存变动";
    }
  };
  input.addEventListener("input", sync);
  reasonInput.addEventListener("input", sync);

  const buttons = el("div", { class: "form-buttons" });
  const submit = el("button", {
    class: "inv-btn inv-btn-primary", type: "button", text: "预览本次库存变动",
    "aria-label": `预览并确认${meta.title}（SKU ${code}）`,
  });
  sync();
  const cancel = el("button", {
    class: "inv-btn", type: "button", text: "关闭工作区",
  });
  cancel.addEventListener("click", () => closeStockEntry());
  submit.addEventListener("click", () => {
    if (isBusy() || state.bulkDraft) { setStatus("批量操作尚未完成，请先处理当前批次", "warn"); return; }
    const parsed = op === "stocktake" ? parseActualText(input.value) : parseQuantityText(input.value);
    if (!parsed.ok) { setStatus(parsed.message, "error"); input.focus(); return; }
    const reasonProblem = reasonError(reasonInput.value);
    if (reasonProblem) { setStatus(reasonProblem, "error"); reasonInput.focus(); return; }
    const current = skuOf(code);
    if (!current) { setStatus("未找到对应 SKU，请刷新后重试", "error"); return; }
    const checked = movementPreview(op, input.value, pick(current, "balance"), availabilityOf(current));
    if (!checked.ok) { setStatus(checked.message, "error"); input.focus(); return; }
    const snapshot = `${input.value}\n${reasonInput.value.trim()}`;
    if (submit.dataset.reviewed === snapshot) {
      commitStockEntry(op, code, { input, reasonInput }, submit);
      return;
    }
    submit.dataset.reviewed = snapshot;
    submit.textContent = "确认保存库存";
    submit.setAttribute("aria-label", `确认保存${meta.title}（SKU ${code}）`);
    clearNode(preview);
    renderPreview(preview, checked, true, true);
    preview.append(el("p", { class: "entry-confirm-note",
      text: `原因：${reasonInput.value.trim()}。请核对系统数、变化量与调整后预计，再确认保存。` }));
    setStatus("已生成本次库存预览；再次确认后才会保存。", "ok");
  });
  buttons.append(submit, cancel);
  form.append(buttons);
  return form;
}

//: 实时预览（系统数 / 本次变动 / 调整后预计 + 中文说明）；变化量带字形与文字。
//: `hasInput=false`（输入框为空）时只展示事实与占位，不报错、不提前警告。
function renderPreview(host, preview, hasValue, hasInput = hasValue) {
  clearNode(host);
  const tone = preview.ok ? (preview.tone === "warn" ? " is-warn" : "")
    : (hasValue ? " is-error" : "");
  host.className = `entry-preview${tone}`;
  const dl = el("dl");
  const cell = (label, text, cls) => {
    const wrap = el("div");
    wrap.append(el("dt", { text: label }),
      el("dd", { class: "mono" + (cls ? ` ${cls}` : ""), text }));
    return wrap;
  };
  const delta = preview.delta;
  const deltaCls = delta == null || delta === 0 ? "ep-zero"
    : (delta > 0 ? "ep-up" : "ep-down");
  dl.append(
    cell("系统数（当前总库存）", fmtInt(preview.system)),
    cell("本次变动", delta == null ? "—" : fmtSigned(delta), deltaCls),
    cell("调整后预计", preview.projected == null ? "—" : fmtInt(preview.projected)),
  );
  host.append(dl);
  if (hasInput && (hasValue || !preview.ok)) {
    const noteTone = preview.ok ? (preview.tone === "warn" ? " is-warn" : "")
      : " is-error";
    host.append(el("p", {
      class: `entry-preview-note${noteTone}`, text: preview.message,
    }));
  }
}

function costEntryForm(sku) {
  const meta = ENTRY_OP_META.record_cost;
  const code = String(sku.internal_sku);
  const form = el("div", { class: "entry-form" });
  const current = pick(sku, "cost_current");
  form.append(el("p", {
    class: "hint muted",
    text: `当前采购成本：${current == null
      ? "缺成本（仅提示，不阻断库存操作）" : clpText(pick(current, "amount"))}`,
  }));
  const amountField = el("div", { class: "field" });
  const amountInput = numberInput({
    id: "cost-amount", min: "1", "aria-label": meta.fieldLabel,
  });
  const amountErr = el("p", {
    class: "field-hint field-hint-error", "aria-live": "polite",
  });
  amountField.append(
    el("label", { class: "field-label", for: "cost-amount", text: meta.fieldLabel }),
    amountInput,
    el("p", { class: "field-hint muted", text: meta.fieldHint }),
    amountErr,
  );
  amountInput.addEventListener("input", () => {
    const parsed = parseCostText(amountInput.value);
    amountErr.textContent = parsed.ok || amountInput.value.trim() === ""
      ? "" : parsed.message;
  });
  form.append(amountField);

  const currentWrap = el("div", { class: "field-inline" });
  const currentInput = el("input", {
    type: "checkbox", id: "cost-current", checked: true,
    "aria-label": "设为当前成本",
  });
  currentWrap.append(currentInput,
    el("label", { for: "cost-current", text: "设为当前成本（最新记录作为当前参考）" }));
  form.append(currentWrap);

  const refField = el("div", { class: "field" });
  const refInput = el("input", {
    id: "cost-ref", type: "text", "aria-label": "单据参考（可选）",
    placeholder: "单据参考（可选，如 GRN-1）",
  });
  refField.append(el("label", {
    class: "field-label", for: "cost-ref", text: "单据参考（可选）",
  }), refInput);
  form.append(refField);

  const reasonField = el("div", { class: "field" });
  const reasonInput = el("textarea", {
    id: "cost-reason", rows: "2", "aria-label": "原因（必填）",
    placeholder: "说明本次采购成本的业务原因（必填）…",
  });
  reasonField.append(el("label", {
    class: "field-label", for: "cost-reason", text: "原因（必填）",
  }), reasonInput);
  form.append(reasonField);

  const buttons = el("div", { class: "form-buttons" });
  const submit = el("button", {
    class: "inv-btn inv-btn-primary", type: "button", text: `提交${meta.title}`,
    "aria-label": `提交${meta.title}（SKU ${code}）`,
  });
  const cancel = el("button", { class: "inv-btn", type: "button", text: "关闭" });
  cancel.addEventListener("click", () => closeCostEntry());
  submit.addEventListener("click", () => {
    if (isBusy() || state.bulkDraft) { setCostStatus("批量操作尚未完成，请先处理当前批次", "warn"); return; }
    commitCostEntry(code, { amountInput, currentInput, refInput, reasonInput }, submit);
  });
  buttons.append(submit, cancel);
  form.append(buttons);
  return form;
}

function entryFields(op, code, value, reason, expectedBalanceRevision) {
  if (op === "stocktake") {
    return { internal_sku: code, actual_quantity: value, expected_balance_revision: expectedBalanceRevision, reason };
  }
  return { internal_sku: code, quantity: value, expected_balance_revision: expectedBalanceRevision, reason };
}

async function postEntryAction(op, fields) {
  const body = entryActionBody(op, fields);
  const payload = await apiFetch(API.actions(state.key), {
    method: "POST", body: JSON.stringify(body),
  });
  return requireData(payload, "保存结果");
}

function commitStockEntry(op, code, controls, submitBtn) {
  const { input, reasonInput } = controls;
  const meta = ENTRY_OP_META[op];
  const parsed = op === "stocktake" ? parseActualText(input.value)
    : parseQuantityText(input.value);
  if (!parsed.ok) { setStatus(parsed.message, "error"); input.focus(); return; }
  const reasonErr = reasonError(reasonInput.value);
  if (reasonErr) { setStatus(reasonErr, "error"); reasonInput.focus(); return; }
  const sku = skuOf(code);
  if (!sku) { setStatus("未找到对应 SKU，请刷新后重试", "error"); return; }
  const preview = movementPreview(op, input.value, pick(sku, "balance"),
    availabilityOf(sku));
  if (!preview.ok) { setStatus(preview.message, "error"); return; }
  const reason = reasonInput.value.trim();
  submitBtn.disabled = true;
  enqueueWrite(meta.title, async () => {
    submitBtn.disabled = true;
    submitBtn.textContent = "提交中…";
    setStatus(`正在提交${meta.title}…`, "");
    try {
      const expectedRevision = balanceRevision(sku);
      if (expectedRevision == null) {
        throw new Error("库存版本不可用，请刷新工作区后重新预览");
      }
      await postEntryAction(op, entryFields(op, code, parsed.value, reason, expectedRevision));
      await refreshAll({ keepEntry: true });
      const after = skuOf(code);
      const onHand = after ? balanceOnHand(after) : null;
      setStatus(onHand != null
        ? `${meta.title}已保存：SKU ${code} 当前总库存 ${fmtInt(onHand)}`
        : `${meta.title}已保存。`, "ok");
      // 重新渲染工作区：刷新余额 / 可用量上下文并清空已提交的数量，避免重复提交。
      openStockEntry(op, code, { focus: false, resetStatus: false });
    } catch (err) {
      // 无乐观写：失败时本地数字保持服务端原值（“回滚”即零变更），仅提示中文错误。
      const stale = err && (err.code === "conflict"
        || ["balance_revision_conflict", "conflict_stale", "inventory_below_channel_occupancy"]
          .includes(err.reason));
      if (stale) {
        const attemptedValue = input.value;
        const attemptedReason = reasonInput.value;
        try {
          await Promise.all([refreshAll({ keepEntry: true }), loadChannelSnapshot()]);
          renderAll(true);
          openStockEntry(op, code, { focus: false, resetStatus: false,
            initialValue: attemptedValue, initialReason: attemptedReason });
          const refreshed = skuOf(code);
          const availability = refreshed ? availabilityOf(refreshed) : null;
          const minimum = availability && Number.isInteger(availability.confirmed_allocated)
            && Number.isInteger(availability.unknown_exposure)
            ? availability.confirmed_allocated + availability.unknown_exposure : null;
          setStatus(`库存信息已刷新：当前实物 ${refreshed ? fmtInt(balanceOnHand(refreshed)) : "—"}`
            + `${minimum == null ? "" : `，至少需保留 ${fmtInt(minimum)} 件`}`
            + "。请重新核对预览后再确认。", "warn");
        } catch {
          setStatus("库存版本已变化，刷新失败；请手动重新查询后再操作。", "error");
        }
      } else {
        setStatus(err && err.message ? err.message : ERROR_FALLBACK_TEXT, "error");
      }
      throw err;
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = `提交${meta.title}`;
    }
  }).catch(() => { /* 错误已提示 */ });
}

function commitCostEntry(code, controls, submitBtn) {
  const { amountInput, currentInput, refInput, reasonInput } = controls;
  const meta = ENTRY_OP_META.record_cost;
  const parsed = parseCostText(amountInput.value);
  if (!parsed.ok) { setCostStatus(parsed.message, "error"); amountInput.focus(); return; }
  const reasonErr = reasonError(reasonInput.value);
  if (reasonErr) { setCostStatus(reasonErr, "error"); reasonInput.focus(); return; }
  const reference = refInput.value.trim();
  submitBtn.disabled = true;
  enqueueWrite(meta.title, async () => {
    submitBtn.disabled = true;
    submitBtn.textContent = "提交中…";
    setCostStatus(`正在提交${meta.title}…`, "");
    try {
      await postEntryAction("record_cost", {
        internal_sku: code,
        amount: parsed.value,
        currency: "CLP",
        reason: reasonInput.value.trim(),
        set_as_current: currentInput.checked === true,
        receipt_reference: reference === "" ? null : reference,
      });
      await refreshAll({ keepEntry: true });
      setCostStatus("采购成本已保存；成本历史已刷新，可查看最新记录。", "ok");
      // 重新渲染成本入口：刷新当前成本并清空已提交的金额。
      openCostEntry(code, { focus: false, resetStatus: false });
    } catch (err) {
      setCostStatus(err && err.message ? err.message : ERROR_FALLBACK_TEXT, "error");
      throw err;
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = `提交${meta.title}`;
    }
  }).catch(() => { /* 错误已提示 */ });
}

/* ---------------------------------------------------------------------------
 * 渠道发布重分配（先减后增；审核 + 一次确认）
 * ------------------------------------------------------------------------- */

function includeDistributionSkus(codes, { focusCode = null } = {}) {
  for (const code of codes) {
    const sku = skuOf(code);
    if (sku && bulkSkuStatus(sku) === "active") state.distributionRows[code] = true;
  }
  state.distributionPlan = null;
  renderDistributionWorkspace();
  const target = focusCode
    ? document.querySelector(`[data-dist-sku-card="${CSS.escape(focusCode)}"]`)
    : document.querySelector("[data-dist-sku-card]");
  if (target) {
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    target.querySelector("input[data-dist-account]:not(:disabled)")?.focus({ preventScroll: true });
  } else {
    const heading = byId("realloc-title");
    heading?.scrollIntoView({ behavior: "smooth", block: "center" });
    heading?.focus({ preventScroll: true });
  }
}

function distributionSelectedSkus() {
  return Object.keys(state.distributionRows || {})
    .map((code) => skuOf(code)).filter((sku) => sku && bulkSkuStatus(sku) === "active");
}

function renderDistributionWorkspace() {
  const host = byId("realloc-host");
  if (!host || !state || !state.data) return;
  clearNode(host);
  clearNode(byId("realloc-review"));
  setResult("", "");
  const resultHost = byId("realloc-result");
  if (resultHost) resultHost.replaceChildren();

  const capabilities = state.channelSnapshot.capabilities;
  if (state.channelSnapshotStatus !== "ready") {
    host.append(el("p", { class: "hint muted",
      text: "渠道库存查询失败，暂不能安全准备分配。请先重新查询；本地库存操作仍可单独使用。" }));
    return;
  }
  if (!capabilities.preview) {
    host.append(el("p", { class: "hint muted", text: state.canWrite
      ? "当前账号没有渠道分配预览权限。"
      : "只读查看：当前账号不能准备渠道分配。" }));
    renderRecentDistributions(host);
    return;
  }
  if (state.distributionPlan) {
    renderDistributionPlan(host, state.distributionPlan);
    renderRecentDistributions(host);
    return;
  }

  const accounts = state.channelSnapshot.accounts;
  const active = (Array.isArray(state.data.skus) ? state.data.skus : [])
    .filter((sku) => bulkSkuStatus(sku) === "active");
  if (accounts.length === 0 || active.length === 0) {
    host.append(el("p", { class: "hint muted", text: accounts.length === 0
      ? "没有可用的渠道账号查询结果。"
      : "当前没有活动 SKU 可分配。" }));
    if (accounts.length === 0 && active.length > 0) {
      host.append(el("a", {
        href: `/channel/plans/new?product_key=${encodeURIComponent(state.key)}`,
        class: "inv-btn", text: "前往渠道发布",
      }));
    }
    renderRecentDistributions(host);
    return;
  }

  const builder = el("div", { class: "distribution-builder" });
  const intro = el("p", { class: "distribution-intro",
    text: "从上方 SKU 表选择商品；逐条渠道链接填写销售套数，系统按链接快照中的每套件数换算基础件占用。异常 SKU 会单独停用，不影响其他商品。" });
  builder.append(intro);
  if (state.selectedBulkSkus.length) {
    const addSelected = el("button", { class: "inv-btn", type: "button",
      text: `将表格已选 ${state.selectedBulkSkus.length} 个 SKU 加入分配` });
    addSelected.addEventListener("click", () => includeDistributionSkus(state.selectedBulkSkus));
    builder.append(addSelected);
  }
  const selected = distributionSelectedSkus();
  if (selected.length === 0) {
    builder.append(el("p", { class: "distribution-empty hint muted",
      text: "从上方 SKU 表选择“分配渠道”，或先勾选 SKU 再加入分配。" }));
    renderRecentDistributions(host);
    host.append(builder);
    return;
  }
  const defaults = el("div", { class: "distribution-bulk-defaults" });
  defaults.append(el("strong", { text: `统一填写已选 ${selected.length} 个 SKU 的各链接销售套数目标` }));
  const defaultControls = el("div", { class: "distribution-default-controls" });
  accounts.forEach((account) => {
    const label = el("label", { text: `${account.label}目标销售套数` });
    const input = el("input", { type: "number", min: "0", step: "1",
      inputmode: "numeric", "data-dist-default-account": account.key,
      "aria-label": `${account.label}统一目标数量` });
    label.append(input);
    defaultControls.append(label);
  });
  const applyDefaults = el("button", { class: "inv-btn", type: "button",
    text: "填入所选有效 SKU" });
  const bulkStatus = el("span", { class: "hint", role: "status", "aria-live": "polite" });
  applyDefaults.addEventListener("click", () => {
    let applied = 0;
    for (const card of host.querySelectorAll("[data-dist-sku-card][data-dist-eligible='true']")) {
      let changed = false;
      for (const input of defaultControls.querySelectorAll("input[data-dist-default-account]")) {
        const targets = card.querySelectorAll(`input[data-dist-account="${CSS.escape(input.dataset.distDefaultAccount)}"]`);
        for (const target of targets) if (!target.disabled && parseActualText(input.value).ok) {
          target.value = input.value;
          target.dispatchEvent(new Event("input", { bubbles: true }));
          changed = true;
        }
      }
      if (changed) applied += 1;
    }
    bulkStatus.textContent = applied
      ? `已填入 ${applied} 个可调整 SKU；请逐项核对后生成预览。`
      : "当前没有可批量填入的 SKU。";
  });
  defaults.append(defaultControls, applyDefaults, bulkStatus);
  builder.append(defaults);
  const cards = el("div", { class: "distribution-sku-list" });
  for (const sku of selected) cards.append(distributionSkuCard(sku, accounts));
  builder.append(cards);
  const reasonInput = el("textarea", { id: "distribution-reason", rows: "2",
    maxlength: "500", "aria-label": "渠道分配原因（必填）",
    placeholder: "说明本次渠道分配的业务原因（必填）…" });
  const reasonField = el("div", { class: "field" }, [
    el("label", { class: "field-label", for: "distribution-reason", text: "分配原因（必填）" }),
    reasonInput,
  ]);
  builder.append(reasonField);
  const preview = el("button", { id: "distribution-preview", class: "inv-btn inv-btn-primary",
    type: "button", text: `预览 ${selected.length} 个 SKU 的渠道分配` });
  preview.addEventListener("click", () => previewDistribution(cards, reasonInput, preview));
  builder.append(el("div", { class: "form-buttons" }, [preview]));
  host.append(builder);
  renderRecentDistributions(host);
}

function distributionSkuCard(sku, accounts) {
  const code = String(sku.internal_sku);
  const rows = channelRowsForSku(sku);
  const onHandValue = pick(sku, "balance.on_hand");
  const onHand = Number.isInteger(onHandValue) && onHandValue >= 0 ? onHandValue : null;
  const availability = availabilityOf(sku);
  const safe = safeDistributable(onHand, rows, availability);
  const unresolved = state.channelSnapshot.pendingSkus.has(code);
  const blockingReason = distributionSkuBlockReason(rows, unresolved);
  const editableRows = rows.filter(distributionChannelEditable);
  const canEdit = state.canWrite && safe != null && !blockingReason && editableRows.length > 0;
  const fieldset = el("fieldset", { class: `distribution-sku-card${canEdit ? "" : " is-disabled"}`,
    "data-dist-sku-card": code, "data-dist-eligible": canEdit ? "true" : "false" });
  const legend = el("legend", { class: "distribution-sku-legend" });
  legend.append(el("span", { class: "sku-variant", text: skuLabel(sku) }),
    el("span", { class: "sku-code", text: code }));
  const remove = el("button", { class: "inv-btn distribution-remove", type: "button",
    text: "移出列表", "aria-label": `将 SKU ${code} 移出分配列表` });
  remove.addEventListener("click", () => {
    delete state.distributionRows[code];
    renderDistributionWorkspace();
    byId("realloc-title")?.focus({ preventScroll: true });
  });
  fieldset.append(legend);
  fieldset.append(remove);
  const meta = el("div", { class: "distribution-stock-facts" });
  meta.append(el("span", { text: `仓库实物 ${onHand == null ? "—" : fmtInt(onHand)}` }),
    el("span", { text: `已确认占用 ${cellNumber(availability, "confirmed_allocated")}` }),
    el("span", { text: `未知占用 ${cellNumber(availability, "unknown_exposure")}` }),
    el("strong", { text: `可再分配 ${safe == null ? "—" : fmtInt(safe)}` }));
  if (!canEdit) {
    const warning = !state.canWrite ? "只读查看：不能准备渠道分配。"
      : blockingReason || (safe == null ? "本地占用快照不完整，暂不能安全准备分配。"
        : "没有可调整的渠道账号。");
    meta.append(el("span", { class: "distribution-row-warning", text: warning }));
  }
  fieldset.append(meta);
  const accountList = el("div", { class: "distribution-account-list" });
  rows.forEach((row, index) => {
    const account = { key: row.key, label: row.accountLabel || row.key };
    const editable = distributionChannelEditable(row);
    const accountRow = el("div", { class: "distribution-account-row" });
    const currentText = row && Number.isInteger(row.quantity) ? fmtInt(row.quantity) : "—";
    const baseText = row && Number.isInteger(row.confirmedQuantity) ? fmtInt(row.confirmedQuantity) : "—";
    const statusText = row ? channelStatusText(row.status, row.quantity) : "未上架";
    const reason = row && row.reason ? channelReasonText(row.reason) : "";
    const details = el("div", { class: "distribution-account-copy" }, [
      el("strong", { text: account.label }),
      el("span", { text: row?.fixedBundle
        ? `${row.packagingName || "固定组合"} · 平台剩余 ${currentText} 套 · 本 SKU 每套 ${row.componentQuantityPerSet ?? "未知"} 件 · 本 SKU 占用 ${baseText} 件${row.bundleComponents.length ? ` · 组成 ${row.bundleComponents.map((component) => `${component.internalSku}×${component.quantity}`).join(" / ")}` : ""}${row?.listingKey ? ` · Listing ${row.listingKey}` : ""}${reason ? ` · ${reason}` : ""}`
        : `${statusText} · 销售套数 ${currentText} · 基础件占用 ${baseText}${row?.unitsPerSale > 1 ? `（每套 ${row.unitsPerSale} 件）` : ""}${row?.listingKey ? ` · Listing ${row.listingKey}` : ""}${row?.externalMemberId ? ` · 渠道规格 ${row.externalMemberId}` : ""}${reason ? ` · ${reason}` : ""}` }),
    ]);
    if (row?.status === "unpublished") {
      details.append(el("a", {
        href: `/channel/plans/new?product_key=${encodeURIComponent(state.key)}&channel_account_key=${encodeURIComponent(account.key)}`,
        text: "前往渠道发布",
      }));
    }
    const input = el("input", { type: "number", min: "0", step: "1",
      value: editable && row.quantity != null ? String(row.quantity) : "",
      disabled: !state.canWrite || !editable,
      "data-dist-sku": code, "data-dist-account": account.key, "data-dist-index": String(index),
      "aria-label": `${skuLabel(sku)} ${account.label} ${row.listingKey || ""}销售套数目标` });
    const delta = el("span", { class: "distribution-delta",
      text: editable ? "不变" : `仅查询，保持 ${currentText}` });
    const sync = () => {
      const parsed = parseActualText(input.value);
      if (!parsed.ok || !editable || row.confirmedQuantity == null) {
        delta.textContent = "请填写整数";
        delta.className = "distribution-delta is-risk";
        return;
      }
      const difference = rowDelta(row.quantity, parsed.value);
      delta.textContent = difference.kind === "same" ? "不变"
        : `${difference.kind === "increase" ? "增加" : "减少"} ${fmtInt(difference.delta)}`;
      delta.className = `distribution-delta${difference.kind === "increase" ? " is-up"
        : difference.kind === "decrease" ? " is-down" : ""}`;
    };
    input.addEventListener("input", sync);
    if (editable) sync();
    accountRow.append(details, input, delta);
    accountList.append(accountRow);
  });
  fieldset.append(accountList);
  return fieldset;
}

function previewDistribution(cards, reasonInput, button) {
  if (isBusy() || !state.channelSnapshot.capabilities.preview) return;
  const selected = [];
  const excluded = [];
  for (const card of cards.querySelectorAll("[data-dist-sku-card]")) {
    const code = card.dataset.distSkuCard;
    const sku = skuOf(code);
    if (!sku || card.dataset.distEligible !== "true") {
      excluded.push(code);
      continue;
    }
    const targets = [];
    const snapshotRows = channelRowsForSku(sku);
    let targetSum = 0;
    let unknownSum = 0;
    const inputs = card.querySelectorAll("input[data-dist-account]");
    for (const input of inputs) {
      const channel = snapshotRows[Number(input.dataset.distIndex)];
      if (input.disabled) {
        if (!channel || !Number.isInteger(channel.confirmedQuantity)
            || !Number.isInteger(channel.unknownExposureQuantity)) {
          setResult(`${skuLabel(sku)}：只读渠道占用不完整，不能安全预览。`, "error");
          return;
        }
        targetSum += channel.confirmedQuantity;
        unknownSum += channel.unknownExposureQuantity;
        continue;
      }
      const parsed = parseActualText(input.value);
      if (!parsed.ok) {
        setResult(`${skuLabel(sku)}：${parsed.message}`, "error");
        input.focus();
        return;
      }
      if (!channel || !distributionChannelEditable(channel)) {
        setResult(`${skuLabel(sku)}：渠道账号状态不完整，不能预览。`, "error");
        input.focus();
        return;
      }
      targetSum += parsed.value * (channel.unitsPerSale || 1);
      unknownSum += channel.unknownExposureQuantity;
      if (parsed.value !== channel.quantity) {
        targets.push({ channel_account_key: channel.key,
          ...(channel.listingKey && channel.memberKey ? { listing_key: channel.listingKey, member_key: channel.memberKey } : {}),
          quantity: parsed.value });
      }
    }
    const stock = pick(sku, "balance.on_hand");
    if (!Number.isInteger(stock) || targetSum + unknownSum > stock) {
      setResult(`${skuLabel(sku)}：目标数量加不确定占用超过仓库实物库存，不能提交预览。`, "error");
      return;
    }
    if (targets.length) selected.push({ internal_sku: code, targets });
  }
  if (selected.length === 0) {
    setResult(excluded.length
      ? "所选 SKU 均有待核对的渠道状态，暂不能生成预览。"
      : "没有数量变化，请先修改所选 SKU 的目标可售数量。", "error");
    const first = cards.querySelector("[data-dist-sku-card]");
    first?.scrollIntoView({ behavior: "smooth", block: "center" });
    first?.querySelector("input[data-dist-account]:not(:disabled)")?.focus({ preventScroll: true });
    return;
  }
  const built = buildDistributionPreviewBody(reasonInput.value, selected);
  if (!built.ok) {
    setResult(built.message, "error");
    if (!selected.length) cards.querySelector("input[data-dist-account]:not(:disabled)")?.focus();
    else reasonInput.focus();
    return;
  }
  button.disabled = true;
  button.textContent = "正在准备预览…";
  enqueueWrite("渠道分配预览", async () => {
    try {
      const payload = await apiFetch(API.distributionPreview(state.key), {
        method: "POST", body: JSON.stringify(built.body),
      });
      const data = requireData(payload, "渠道分配预览");
      if (!data || typeof data.distribution_id !== "string"
          || !DISTRIBUTION_STATES.has(data.status)) {
        throw new Error("预览响应不完整；没有渠道写入，刷新后核对");
      }
      state.distributionPlan = data;
      renderDistributionWorkspace();
      const skipped = excluded.length ? ` ${excluded.length} 个待核对 SKU 已从本次预览排除。` : "";
      setResult(`预览已生成；平台渠道尚未写入。请核对 SKU、账号数量与影响后再确认。${skipped}`, "ok");
    } catch (err) {
      setResult(err && err.message ? err.message : ERROR_FALLBACK_TEXT, "error");
    }
  }).finally(() => {
    button.disabled = false;
    button.textContent = "预览所选 SKU 的渠道分配";
  });
}

function renderDistributionPlan(host, plan) {
  const status = DISTRIBUTION_STATES.has(plan.status) ? plan.status : "UNKNOWN";
  const card = el("div", { class: "distribution-plan-card" });
  const head = el("div", { class: "distribution-plan-head" });
  head.append(el("strong", { text: "渠道分配方案" }),
    chip(distributionStatusText(status), status === "SUCCEEDED" ? "ok"
      : ["FAILED", "UNKNOWN", "NEEDS_REVIEW"].includes(status) ? "risk"
        : status === "PREVIEW" ? "neutral" : "warn", toneGlyph(status === "SUCCEEDED" ? "ok" : "warn")));
  const technical = el("details", { class: "distribution-technical" }, [
    el("summary", { text: "方案编号与执行状态" }),
    el("code", { text: `编号：${plan.distribution_id} · 后台状态：${status}` }),
  ]);
  head.append(technical);
  card.append(head);
  if (plan.reason) card.append(el("p", { class: "distribution-reason", text: `原因：${plan.reason}` }));
  const items = Array.isArray(plan.items) ? plan.items : [];
  const changes = items.flatMap((item) => Array.isArray(item.steps) ? item.steps : []);
  const totalIncrease = changes.reduce((sum, step) => sum + Math.max(0, Number.isInteger(step.delta) ? step.delta : 0), 0);
  const totalDecrease = changes.reduce((sum, step) => sum + Math.max(0, Number.isInteger(step.delta) ? -step.delta : 0), 0);
  card.append(el("p", { class: "distribution-stock-facts",
    text: `${items.length} 个 SKU · 基础件占用合计减少 ${fmtInt(totalDecrease)} 件、增加 ${fmtInt(totalIncrease)} 件。按 SKU 先减后增。` }));
  const list = el("ul", { class: "distribution-plan-items" });
  for (const item of items) {
    const row = el("li", { class: "distribution-plan-item" });
    const sku = skuOf(item.internal_sku);
    row.append(el("strong", { text: sku ? skuLabel(sku) : item.internal_sku || "SKU 未知" }));
    if (sku) row.append(el("span", { class: "sku-code", text: item.internal_sku }));
    const links = Array.isArray(item.links) ? item.links : (Array.isArray(item.steps)
      ? item.steps.map((step) => ({
        channel_account_key: step.channel_account_key,
        listing_key: step.listing_key,
        observed_quantity: Number.isInteger(step.observed_quantity) ? step.observed_quantity
          : (Number.isInteger(step.observed_before) ? step.observed_before : null),
        target_quantity: Number.isInteger(step.target_quantity) ? step.target_quantity
          : (Number.isInteger(step.observed_quantity) && Number.isInteger(step.delta)
            ? step.observed_quantity + step.delta : null),
        delta: Number.isInteger(step.delta) ? step.delta : null,
      })) : []);
    const linkList = el("ul", { class: "distribution-plan-links" });
    for (const link of links) {
      const account = state.channelSnapshot.accounts.find((entry) => entry.key === link.channel_account_key);
      const observed = Number.isInteger(link.observed_quantity) ? fmtInt(link.observed_quantity) : "—";
      const target = Number.isInteger(link.target_quantity) ? fmtInt(link.target_quantity) : "—";
      const delta = Number.isInteger(link.delta) ? fmtSigned(link.delta) : "—";
      const n = Number.isInteger(link.units_per_sale) && link.units_per_sale > 1 ? link.units_per_sale : 1;
      const unitDelta = Number.isInteger(link.delta_base_units) ? ` · 基础件变化 ${fmtSigned(link.delta_base_units)}` : "";
      const saleDelta = Number.isInteger(link.delta_sale_units) ? ` · 套数变化 ${fmtSigned(link.delta_sale_units)}` : "";
      const identity = [link.listing_key, link.member_key].filter(Boolean).join(" / ");
      linkList.append(el("li", { text: `${account ? account.label : "渠道账号"}${identity ? ` · ${identity}` : ""}：销售 ${observed} → ${target} 套 · 每套 ${n} 件（${delta}）${unitDelta}${saleDelta}` }));
    }
    row.append(linkList);
    if (item.status && status !== "PREVIEW") row.append(chip(distributionStatusText(item.status), "neutral", "·"));
    const steps = Array.isArray(item.steps) ? item.steps : [];
    if (steps.length && status !== "PREVIEW") {
      const stepList = el("ul", { class: "distribution-step-list" });
      for (const step of steps) {
        const account = state.channelSnapshot.accounts.find((entry) => entry.key === step.channel_account_key);
        const reason = typeof step.reason === "string" && step.reason
          ? ` · ${channelReasonText(step.reason)}` : "";
        const saleDelta = Number.isInteger(step.delta_sale_units) ? ` · 套数 ${fmtSigned(step.delta_sale_units)}` : "";
        const baseDelta = Number.isInteger(step.delta_base_units) ? ` · 基础件 ${fmtSigned(step.delta_base_units)}` : "";
        const n = Number.isInteger(step.units_per_sale) && step.units_per_sale > 1 ? ` · 每套 ${step.units_per_sale} 件` : "";
        stepList.append(el("li", { text: `${Number.isInteger(step.index) ? step.index + 1 : ""} ${account ? account.label : "渠道账号"}：${saleDelta}${baseDelta}${n} · ${executionStatusText(step.status)}${reason}` }));
      }
      row.append(stepList);
    }
    list.append(row);
  }
  card.append(list);
  if (status === "PREVIEW") {
    if (state.channelSnapshot.capabilities.confirm) {
      const confirm = el("button", { class: "inv-btn inv-btn-primary", type: "button",
        text: "确认渠道分配" });
      confirm.addEventListener("click", () => confirmDistribution(plan, confirm));
      card.append(el("p", { class: "hint muted", text: "确认后才会进入渠道执行队列；请先核对目标数量与原因。" }), confirm);
    } else {
      card.append(el("p", { class: "hint muted", text: "预览已保存，当前账号没有确认权限；请由发布者或管理员核对并确认。" }));
    }
    const discard = el("button", { class: "inv-btn", type: "button", text: "返回修改目标" });
    discard.addEventListener("click", () => { state.distributionPlan = null; renderDistributionWorkspace(); });
    card.append(discard);
  } else if (status === "UNKNOWN") {
    card.append(el("p", { class: "distribution-row-warning",
      text: "该结果不视为成功；本页不会自动重发。请先核对平台状态。" }));
    if (state.channelSnapshot.capabilities.confirm) {
      const reconcile = el("button", { class: "inv-btn", type: "button", text: "只读核对当前状态" });
      reconcile.addEventListener("click", () => reconcileDistribution(plan, reconcile));
      card.append(reconcile);
    }
  } else if (["FAILED", "NEEDS_REVIEW"].includes(status)) {
    card.append(el("p", { class: "distribution-row-warning",
      text: "本次分配有未完成项目，原计划不会重试。已完成结果保留；请核对逐 SKU 原因，处理后重新预览剩余变更。" }));
    const edit = el("button", { class: "inv-btn", type: "button", text: "返回编辑分配目标" });
    edit.addEventListener("click", () => { state.distributionPlan = null; renderDistributionWorkspace(); });
    card.append(edit);
  }
  host.append(card);
  if (["QUEUED", "RUNNING"].includes(status)) scheduleDistributionPoll(plan.distribution_id);
  else clearDistributionPoll();
}

function renderRecentDistributions(host) {
  const recent = state.channelSnapshot.distributions;
  if (!recent.length) return;
  const section = el("section", { class: "distribution-recent", "aria-label": "最近渠道分配" });
  section.append(el("h4", { text: "最近分配记录" }));
  const list = el("ul");
  for (const item of recent) {
    const button = el("button", { class: "inv-btn", type: "button",
      text: item.targetKind === "fixed_bundle"
        ? `固定组合 · ${distributionStatusText(item.status)}` : distributionStatusText(item.status),
      "aria-label": item.targetKind === "fixed_bundle"
        ? `恢复固定组合套数调整 ${item.id}，${distributionStatusText(item.status)}`
        : `查看渠道分配方案 ${item.id}，${distributionStatusText(item.status)}` });
    button.addEventListener("click", () => item.targetKind === "fixed_bundle"
      ? loadBundleQuantityState(item.id, button) : loadDistributionState(item.id, button));
    list.append(el("li", {}, [button]));
  }
  section.append(list);
  host.append(section);
}

function bundleTargetIdentity(target) {
  if (!target) return "";
  return JSON.stringify([target.channel_account_key || target.channelAccountKey || "",
    target.listing_key || target.listingKey || "", target.member_key || target.memberKey || ""]);
}

function bundleConfirmStorageKey() {
  return `commerce-ops:bundle-quantity-confirmed:${state.key}`;
}

function bundleConfirmWasSent(id) {
  try {
    const values = JSON.parse(sessionStorage.getItem(bundleConfirmStorageKey()) || "[]");
    return Array.isArray(values) && values.includes(id);
  } catch { return false; }
}

function rememberBundleConfirm(id) {
  try {
    const key = bundleConfirmStorageKey();
    const values = JSON.parse(sessionStorage.getItem(key) || "[]");
    const next = Array.isArray(values) ? values.filter((value) => typeof value === "string") : [];
    if (!next.includes(id)) next.push(id);
    sessionStorage.setItem(key, JSON.stringify(next.slice(-100)));
  } catch { /* Server state remains authoritative; this is only a same-tab duplicate guard. */ }
}

function openBundleQuantityEditor(channel) {
  const dialog = byId("bundle-quantity-dialog");
  if (!dialog || !channel || !channel.canAdjustBundle) return;
  const target = {
    channelAccountKey: channel.key,
    listingKey: channel.listingKey,
    memberKey: channel.memberKey,
    packagingName: channel.packagingName || "固定组合",
    currentQuantity: channel.quantity,
    components: channel.bundleComponents,
  };
  const identity = bundleTargetIdentity(target);
  let operation = state.bundleQuantityOperations.get(identity);
  if (!operation) {
    operation = {
      target,
      draft: { quantity: Number.isInteger(channel.quantity) ? String(channel.quantity) : "", reason: "" },
      plan: null,
      busy: false,
      previewBody: null,
      previewKey: null,
      previewUnknown: false,
      confirmStarted: false,
      confirmKey: null,
    };
    state.bundleQuantityOperations.set(identity, operation);
  }
  state.bundleQuantity = operation;
  if (operation.plan && operation.plan.distribution_id) {
    operation.confirmStarted = operation.confirmStarted || bundleConfirmWasSent(operation.plan.distribution_id);
  }
  renderBundleQuantityDialog();
  if (!dialog.open) dialog.showModal();
  byId("bundle-target-quantity")?.focus({ preventScroll: true });
}

function closeBundleQuantityDialog() {
  const dialog = byId("bundle-quantity-dialog");
  if (dialog?.open) dialog.close();
}

function renderBundleQuantityDialog({ focusTarget = false } = {}) {
  const body = byId("bundle-quantity-body");
  if (!body || !state?.bundleQuantity) return;
  const operation = state.bundleQuantity;
  clearNode(body);
  setBundleQuantityStatus("", "");
  const plan = operation.plan;
  const target = plan?.bundle_target || operation.target;
  const accountKey = target.channel_account_key || target.channelAccountKey;
  const listingKey = target.listing_key || target.listingKey;
  const memberKey = target.member_key || target.memberKey;
  const account = state.channelSnapshot.accounts.find((row) => row.key === accountKey);
  const packagingName = target.packaging_name || target.packagingName || "固定组合";
  body.append(el("p", { class: "bundle-quantity-identity" }, [
    el("strong", { text: `${packagingName} · ${account?.label || accountKey || "渠道账号"}` }),
    el("span", { class: "mono", text: `${listingKey || "链接身份未知"} / ${memberKey || "成员身份未知"}` }),
  ]));

  if (plan && Array.isArray(plan.components)) {
    renderBundleQuantityPlan(body, plan, operation);
    return;
  }

  const form = el("form", { id: "bundle-quantity-form", class: "bundle-quantity-form" });
  form.addEventListener("submit", (event) => { event.preventDefault(); previewBundleQuantity(); });
  const quantityField = el("div", { class: "field" });
  const quantityInput = el("input", { id: "bundle-target-quantity", type: "number", min: "0",
    step: "1", inputmode: "numeric", value: operation.draft.quantity,
    disabled: operation.busy || operation.previewUnknown,
    "aria-describedby": "bundle-quantity-max-hint" });
  const currentText = Number.isInteger(operation.target.currentQuantity)
    ? `${fmtInt(operation.target.currentQuantity)} 套` : "未知";
  quantityField.append(
    el("label", { class: "field-label", for: "bundle-target-quantity", text: "目标可售套数" }),
    quantityInput,
    el("p", { id: "bundle-quantity-max-hint", class: "field-hint muted",
      text: `当前平台回读 ${currentText}。系统会根据每个组件的实物库存与占用计算本次最多可售套数。` }),
  );
  const reasonField = el("div", { class: "field" });
  const reasonInput = el("textarea", { id: "bundle-target-reason", rows: "2",
    maxlength: "500",
    disabled: operation.busy || operation.previewUnknown,
    placeholder: "例如：按本次组合库存重新核定可售数量" });
  reasonInput.value = operation.draft.reason;
  reasonField.append(el("label", { class: "field-label", for: "bundle-target-reason", text: "调整原因（必填）" }), reasonInput);
  const components = Array.isArray(operation.target.components) ? operation.target.components : [];
  const componentList = el("ul", { class: "bundle-quantity-components" });
  for (const component of components) {
    const sku = skuOf(component.internalSku);
    componentList.append(el("li", {}, [
      el("span", { class: "bundle-component-name",
        text: `${sku ? skuLabel(sku) : component.internalSku} · ${component.internalSku}` }),
      el("strong", { text: `每套 ${fmtInt(component.quantity)} 件` }),
    ]));
  }
  form.append(quantityField, reasonField);
  body.append(form, el("h3", { class: "block-title", text: "组合组成" }), componentList,
    el("p", { class: "hint muted", text: "所有组件共同决定最多可售套数；此处不以某一个 SKU 代表整包。" }));
  const actions = el("div", { class: "bundle-quantity-actions" });
  if (operation.previewUnknown) {
    const retry = el("button", { class: "inv-btn inv-btn-primary", type: "button",
      text: "按原请求取回预览", disabled: operation.busy });
    retry.addEventListener("click", previewBundleQuantity);
    actions.append(retry);
    body.append(el("p", { class: "distribution-row-warning", role: "note",
      text: "预览请求结果未知，已锁定数量与原因。请用同一请求标识取回结果；不要另建新目标。" }));
  } else {
    const preview = el("button", { class: "inv-btn inv-btn-primary", type: "submit",
      text: operation.busy ? "正在计算安全上限…" : "预览组合可售套数", disabled: operation.busy });
    bindSubmitButtonToForm(preview, form);
    actions.append(preview);
  }
  actions.append(el("button", { class: "inv-btn", type: "button", text: "关闭" }));
  actions.lastChild.addEventListener("click", closeBundleQuantityDialog);
  body.append(actions);
  if (focusTarget) quantityInput.focus({ preventScroll: true });
}

function setBundleQuantityStatus(message, tone) {
  const node = byId("bundle-quantity-status");
  if (!node) return;
  node.textContent = message;
  node.className = `entry-status${tone ? ` is-${tone}` : ""}`;
}

export function bundleQuantitySummaryLabels(current, requested, status) {
  const quantity = (value) => Number.isInteger(value) ? `${fmtInt(value)} 套` : "未知";
  return {
    before: `调整前 ${quantity(current)}`,
    target: status === "SUCCEEDED" ? `已确认 ${quantity(requested)}` : `目标 ${quantity(requested)}`,
    success: status === "SUCCEEDED" ? `渠道数量已回读确认：已确认 ${quantity(requested)}。` : "",
  };
}

function renderBundleQuantityPlan(body, plan, operation) {
  const target = plan.bundle_target || {};
  const current = Number.isInteger(target.current_quantity) ? target.current_quantity : null;
  const requested = Number.isInteger(target.target_quantity) ? target.target_quantity : null;
  const maximum = Number.isInteger(target.max_available_sets) ? target.max_available_sets : null;
  const status = DISTRIBUTION_STATES.has(plan.status) ? plan.status : "UNKNOWN";
  const labels = bundleQuantitySummaryLabels(current, requested, status);
  const capacityUnknown = requested == null || maximum == null;
  const tooHigh = requested != null && maximum != null && requested > maximum;
  body.append(el("p", { class: "bundle-quantity-summary" }, [
    el("span", { text: labels.before }),
    el("span", { text: labels.target }),
    el("strong", { text: `最多 ${maximum == null ? "未知" : `${fmtInt(maximum)} 套`}` }),
    el("span", { class: "bundle-quantity-state", text: distributionStatusText(status) }),
  ]));
  if (plan.reason) body.append(el("p", { class: "hint muted", text: `调整原因：${plan.reason}` }));
  const list = el("ul", { class: "bundle-quantity-components", "aria-label": "组件库存安全预览" });
  for (const component of plan.components) {
    if (!component || typeof component.internal_sku !== "string") continue;
    const sku = skuOf(component.internal_sku);
    const facts = el("div", { class: "bundle-component-facts" });
    for (const [label, value, suffix, signed] of [
      ["每套", component.quantity_per_set, "件", false], ["现存", component.on_hand, "件", false],
      ["当前链接占用", component.current_link_occupation, "件", false],
      ["目标占用", component.target_required, "件", false], ["可供本链接", component.available, "件", false],
      ["占用变化", component.reserve_delta, "件", true],
    ]) facts.append(el("span", { text: `${label} ${Number.isInteger(value)
      ? (signed ? fmtSigned(value) : fmtInt(value)) : "未知"}${suffix}` }));
    list.append(el("li", {}, [
      el("span", { class: "bundle-component-name",
        text: `${sku ? skuLabel(sku) : component.internal_sku} · ${component.internal_sku}` }), facts,
    ]));
  }
  body.append(el("h3", { class: "block-title", text: "全组件安全校验" }), list);
  const actions = el("div", { class: "bundle-quantity-actions" });
  if (status === "PREVIEW" && tooHigh) {
    actions.append(el("p", { class: "bundle-quantity-error",
      text: `目标超过后端计算的安全上限 ${fmtInt(maximum)} 套。请调整目标后重新预览。` }));
    const edit = el("button", { class: "inv-btn", type: "button", text: "调整目标数量" });
    edit.addEventListener("click", () => {
      operation.plan = null;
      operation.previewBody = null;
      operation.previewKey = null;
      operation.previewUnknown = false;
      renderBundleQuantityDialog({ focusTarget: true });
    });
    actions.append(edit);
  } else if (status === "PREVIEW" && capacityUnknown) {
    actions.append(el("p", { class: "distribution-row-warning",
      text: "后端没有返回完整的目标套数或安全上限；暂不能确认。请刷新计划状态。" }),
    bundleRefreshButton(plan.distribution_id));
  } else if (status === "PREVIEW" && operation.confirmStarted) {
    actions.append(el("p", { class: "distribution-row-warning",
      text: "本页面已提交过确认请求。为避免重复提交，请刷新计划状态或通过只读对账确认结果。" }));
    actions.append(bundleRefreshButton(plan.distribution_id));
  } else if (status === "PREVIEW") {
    if (state.channelSnapshot.capabilities.confirm) {
      const confirm = el("button", { class: "inv-btn inv-btn-primary", type: "button",
        text: "确认调整组合套数", disabled: operation.busy });
      confirm.addEventListener("click", () => confirmBundleQuantity(plan, confirm));
      actions.append(confirm, el("span", { class: "hint muted",
        text: "确认后由后台执行；本页不会乐观修改库存或渠道数量。" }));
    } else {
      actions.append(el("p", { class: "hint muted",
        text: "预览已保存；当前账号无发布确认权限，请由 Publisher 或 Admin 核对并确认。" }));
    }
  } else if (status === "UNKNOWN") {
    actions.append(el("p", { class: "distribution-row-warning",
      text: "结果待核对；不会自动重发。请只读刷新状态或执行核对。" }));
    actions.append(bundleRefreshButton(plan.distribution_id));
    if (state.channelSnapshot.capabilities.confirm) {
      const reconcile = el("button", { class: "inv-btn", type: "button", text: "对账当前渠道状态" });
      reconcile.addEventListener("click", () => reconcileBundleQuantity(plan, reconcile));
      actions.append(reconcile);
    }
  } else if (["QUEUED", "RUNNING"].includes(status)) {
    actions.append(el("p", { class: "hint muted", text: "后台正在执行；页面会自动回读计划状态。" }),
      bundleRefreshButton(plan.distribution_id));
  } else {
    actions.append(el("p", { class: status === "SUCCEEDED" ? "hint" : "distribution-row-warning",
      text: status === "SUCCEEDED" ? labels.success : "计划未完成；原计划不会自动重发。请核对组件及后台状态。" }),
      bundleRefreshButton(plan.distribution_id));
  }
  body.append(actions);
  if (["QUEUED", "RUNNING"].includes(status)) scheduleBundleQuantityPoll(plan.distribution_id);
}

function bundleRefreshButton(id) {
  const button = el("button", { class: "inv-btn", type: "button", text: "刷新计划状态" });
  button.addEventListener("click", () => loadBundleQuantityState(id, button));
  return button;
}

function validatedBundlePlan(value, id = null) {
  if (!value || typeof value !== "object" || typeof value.distribution_id !== "string"
      || (id && value.distribution_id !== id) || !DISTRIBUTION_STATES.has(value.status)
      || value.target_kind !== "fixed_bundle" || !value.bundle_target
      || !Array.isArray(value.components) || value.components.length === 0) {
    const error = new Error("固定组合预览响应不完整，请刷新计划状态");
    error.unknown = true;
    throw error;
  }
  return value;
}

async function previewBundleQuantity() {
  const operation = state?.bundleQuantity;
  if (!operation || operation.busy || operation.plan) return;
  if (!operation.previewBody) {
    const built = buildBundleQuantityPreviewBody(
      byId("bundle-target-reason")?.value,
      operation.target,
      byId("bundle-target-quantity")?.value,
    );
    if (!built.ok) {
      setBundleQuantityStatus(built.message, "error");
      if (!parseBound(byId("bundle-target-quantity")?.value, { min: 0, what: "组合可售套数" }).ok) {
        byId("bundle-target-quantity")?.focus();
      }
      else byId("bundle-target-reason")?.focus();
      return;
    }
    operation.previewBody = built.body;
    operation.previewKey = newOpaqueId();
    operation.draft = { quantity: String(built.body.bundle_target.quantity), reason: built.body.reason };
  }
  operation.busy = true;
  renderBundleQuantityDialog();
  let gotResponse = false;
  try {
    const payload = await apiFetch(API.distributionPreview(state.key), {
      method: "POST", body: JSON.stringify(operation.previewBody), idempotencyKey: operation.previewKey,
    });
    gotResponse = true;
    let plan;
    try { plan = validatedBundlePlan(requireData(payload, "固定组合预览")); }
    catch (err) { err.unknown = true; throw err; }
    operation.plan = plan;
    operation.previewUnknown = false;
    operation.busy = false;
    renderBundleQuantityDialog();
    if (["QUEUED", "RUNNING"].includes(plan.status)) scheduleBundleQuantityPoll(plan.distribution_id);
  } catch (err) {
    operation.busy = false;
    if (err?.unknown || gotResponse) operation.previewUnknown = true;
    else {
      operation.previewBody = null;
      operation.previewKey = null;
    }
    renderBundleQuantityDialog();
    setBundleQuantityStatus(err?.message || ERROR_FALLBACK_TEXT, err?.unknown ? "warn" : "error");
    if (!err?.unknown && !gotResponse) byId("bundle-target-quantity")?.focus({ preventScroll: true });
  }
}

async function loadBundleQuantityState(id, button = null) {
  if (button) { button.disabled = true; button.textContent = "正在读取计划…"; }
  try {
    const data = validatedBundlePlan(requireData(await apiFetch(API.distribution(state.key, id)), "固定组合计划状态"), id);
    state.bundleQuantity = {
      target: { ...data.bundle_target }, draft: null, plan: data, busy: false,
      previewBody: null, previewKey: null, previewUnknown: false,
      confirmStarted: bundleConfirmWasSent(id), confirmKey: null,
    };
    state.bundleQuantityOperations.set(bundleTargetIdentity(data.bundle_target), state.bundleQuantity);
    const dialog = byId("bundle-quantity-dialog");
    renderBundleQuantityDialog();
    if (dialog && !dialog.open) dialog.showModal();
    if (["QUEUED", "RUNNING"].includes(data.status)) scheduleBundleQuantityPoll(id);
  } catch (err) {
    setBundleQuantityStatus(err?.message || ERROR_FALLBACK_TEXT, "error");
  } finally {
    if (button) { button.disabled = false; button.textContent = "固定组合 · 查看状态"; }
  }
}

function confirmBundleQuantity(plan, button) {
  const operation = state?.bundleQuantity;
  if (!operation || operation.busy || operation.confirmStarted
      || !state.channelSnapshot.capabilities.confirm || plan?.status !== "PREVIEW") return;
  operation.confirmStarted = true;
  operation.confirmKey = newOpaqueId();
  rememberBundleConfirm(plan.distribution_id);
  operation.busy = true;
  renderBundleQuantityDialog();
  enqueueWrite("确认固定组合可售套数", async () => {
    try {
      const data = validatedBundlePlan(requireData(await apiFetch(
        API.distributionConfirm(state.key, plan.distribution_id), {
          method: "POST", body: JSON.stringify({}), idempotencyKey: operation.confirmKey,
        }), "固定组合确认"), plan.distribution_id);
      operation.plan = data;
      if (data.status === "SUCCEEDED") {
        await Promise.all([refreshAll({ keepEntry: true }), loadChannelSnapshot()]);
        renderAll(true);
      }
      if (["QUEUED", "RUNNING"].includes(data.status)) scheduleBundleQuantityPoll(data.distribution_id);
    } catch (err) {
      operation.plan = { ...plan, status: "UNKNOWN" };
      operation.plan.poll_error = err?.message || ERROR_FALLBACK_TEXT;
      setBundleQuantityStatus("确认请求已提交，当前无法确定结果。请通过状态回读或对账核验；不要再次确认。", "warn");
    } finally {
      operation.busy = false;
      renderBundleQuantityDialog();
    }
  });
}

async function reconcileBundleQuantity(plan, button) {
  const operation = state?.bundleQuantity;
  if (!operation || operation.busy || plan?.status !== "UNKNOWN"
      || !state.channelSnapshot.capabilities.confirm) return;
  operation.busy = true;
  if (button) button.disabled = true;
  try {
    const data = validatedBundlePlan(requireData(await apiFetch(
      API.distributionReconcile(state.key, plan.distribution_id), {
        method: "POST", body: JSON.stringify({}), idempotencyKey: newOpaqueId(),
      }), "固定组合对账"), plan.distribution_id);
    operation.plan = data;
    if (data.status === "SUCCEEDED") {
      await Promise.all([refreshAll({ keepEntry: true }), loadChannelSnapshot()]);
      renderAll(true);
    }
    if (["QUEUED", "RUNNING"].includes(data.status)) scheduleBundleQuantityPoll(data.distribution_id);
  } catch (err) {
    setBundleQuantityStatus(err?.message || ERROR_FALLBACK_TEXT, "error");
  } finally {
    operation.busy = false;
    renderBundleQuantityDialog();
  }
}

function clearBundleQuantityPoll() {
  if (state?.bundleQuantityPolling) window.clearTimeout(state.bundleQuantityPolling);
  if (state) state.bundleQuantityPolling = null;
}

function scheduleBundleQuantityPoll(id) {
  if (state.bundleQuantityPolling || document.hidden) return;
  state.bundleQuantityPolling = window.setTimeout(async () => {
    state.bundleQuantityPolling = null;
    if (state.bundleQuantity?.plan?.distribution_id !== id
        || !["QUEUED", "RUNNING"].includes(state.bundleQuantity.plan.status)) return;
    try {
      const data = validatedBundlePlan(requireData(await apiFetch(API.distribution(state.key, id)), "固定组合计划状态"), id);
      state.bundleQuantity.plan = data;
      if (data.status === "SUCCEEDED") {
        await Promise.all([refreshAll({ keepEntry: true }), loadChannelSnapshot()]);
        renderAll(true);
      }
    } catch (err) {
      state.bundleQuantity.plan = { ...state.bundleQuantity.plan, status: "UNKNOWN",
        poll_error: err?.message || ERROR_FALLBACK_TEXT };
    }
    renderBundleQuantityDialog();
  }, 4000);
}

async function loadDistributionState(id, button) {
  if (button) { button.disabled = true; button.textContent = "正在读取状态…"; }
  try {
    const data = requireData(await apiFetch(API.distribution(state.key, id)), "渠道分配状态");
    if (!data || typeof data.distribution_id !== "string" || !DISTRIBUTION_STATES.has(data.status)) {
      throw new Error("分配状态响应不完整");
    }
    state.distributionPlan = data;
    renderDistributionWorkspace();
  } catch (err) {
    setResult(err && err.message ? err.message : ERROR_FALLBACK_TEXT, "error");
  } finally {
    if (button) { button.disabled = false; button.textContent = `${id} · 查看状态`; }
  }
}

function confirmDistribution(plan, button) {
  if (!state.channelSnapshot.capabilities.confirm || isBusy()) return;
  button.disabled = true;
  enqueueWrite("确认渠道分配", async () => {
    try {
      const data = requireData(await apiFetch(API.distributionConfirm(state.key, plan.distribution_id), {
        method: "POST", body: JSON.stringify({}),
      }), "渠道分配确认");
      if (!data || data.distribution_id !== plan.distribution_id
          || !DISTRIBUTION_STATES.has(data.status)) {
        throw new Error("确认结果不完整；请刷新核对状态，不要重新提交");
      }
      state.distributionPlan = data;
      renderDistributionWorkspace();
      if (["QUEUED", "RUNNING"].includes(data.status)) scheduleDistributionPoll(data.distribution_id);
    } catch (err) {
      setResult(err && err.message ? err.message : ERROR_FALLBACK_TEXT, "error");
      if (err && err.unknown) {
        state.distributionPlan = { ...plan, status: "UNKNOWN" };
        renderDistributionWorkspace();
      } else {
        button.disabled = false;
      }
    }
  });
}

function reconcileDistribution(plan, button) {
  if (isBusy() || !canReconcileDistribution(plan && plan.status)) return;
  button.disabled = true;
  enqueueWrite("只读核对渠道分配", async () => {
    try {
      const data = requireData(await apiFetch(API.distributionReconcile(state.key, plan.distribution_id), {
        method: "POST", body: JSON.stringify({}),
      }), "渠道状态核对");
      if (!data || data.distribution_id !== plan.distribution_id
          || !DISTRIBUTION_STATES.has(data.status)) {
        throw new Error("核对结果不完整；请刷新后查看最新状态");
      }
      state.distributionPlan = data;
      renderDistributionWorkspace();
    } catch (err) {
      setResult(err && err.message ? err.message : ERROR_FALLBACK_TEXT, "error");
      button.disabled = false;
    }
  });
}

function clearDistributionPoll() {
  if (state && state.distributionPolling) window.clearTimeout(state.distributionPolling);
  if (state) state.distributionPolling = null;
}

function scheduleDistributionPoll(id) {
  if (state.distributionPolling || document.hidden) return;
  state.distributionPolling = window.setTimeout(async () => {
    state.distributionPolling = null;
    if (!state.distributionPlan || state.distributionPlan.distribution_id !== id
        || !["QUEUED", "RUNNING"].includes(state.distributionPlan.status)) return;
    try {
      const data = requireData(await apiFetch(API.distribution(state.key, id)), "渠道分配状态");
      if (!data || data.distribution_id !== id || !DISTRIBUTION_STATES.has(data.status)) {
        throw new Error("分配状态响应不完整");
      }
      state.distributionPlan = data;
      renderDistributionWorkspace();
    } catch (err) {
      state.distributionPlan.status = "UNKNOWN";
      state.distributionPlan.poll_error = err && err.message ? err.message : "状态未知";
      renderDistributionWorkspace();
    }
  }, 4000);
}

function reallocationAllowed() {
  if (!state.canWrite) return false;
  const caps = pick(state.data, "capabilities");
  if (caps && caps.reallocate === false) return false;
  return true;
}

function renderReallocation() {
  const host = byId("realloc-host");
  if (!host) return;
  clearNode(host);
  clearNode(byId("realloc-review"));
  setResult("", "");
  const resultHost = byId("realloc-result");
  if (resultHost) resultHost.replaceChildren();
  if (!reallocationAllowed()) {
    host.append(el("p", {
      class: "hint muted", text: state.canWrite
        ? "当前角色暂时没有重分配权限（以服务端能力为准）。"
        : "只读查看：本页不提供重分配入口。",
    }));
    return;
  }
  const skus = (Array.isArray(state.data.skus) ? state.data.skus : [])
    .filter((s) => Array.isArray(s.allocations) && s.allocations.length > 0);
  if (skus.length === 0) {
    host.append(el("p", {
      class: "hint muted",
      text: "当前没有带渠道发布占用的 SKU，无需重分配。",
    }));
    return;
  }
  const builder = el("div", { class: "realloc-builder" });
  const skuField = el("div", { class: "field" });
  const select = el("select", { "aria-label": "选择要重分配的 SKU" });
  for (const s of skus) {
    select.append(el("option", { value: s.internal_sku, text: `${skuLabel(s)} · ${s.internal_sku}` }));
  }
  skuField.append(el("label", { class: "field-label", text: "重分配 SKU" }), select);
  builder.append(skuField);
  const rowsHost = el("div", { class: "rt-fields" });
  builder.append(rowsHost);
  const reasonField = el("div", { class: "field" });
  const reasonInput = el("textarea", {
    rows: "2", "aria-label": "重分配原因（必填）",
    placeholder: "说明重分配的业务原因（必填）…",
  });
  reasonField.append(el("label", {
    class: "field-label", text: "原因（必填）",
  }), reasonInput);
  builder.append(reasonField);
  const btnRow = el("div", { class: "form-buttons" });
  const reviewBtn = el("button", {
    class: "inv-btn", type: "button", text: "预览：先减后增审核",
  });
  btnRow.append(reviewBtn);
  builder.append(btnRow);

  const renderTargetRows = () => {
    clearNode(rowsHost);
    const sku = skuOf(select.value);
    if (!sku) return;
    const balance = balanceOnHand(sku);
    const avail = availabilityOf(sku);
    rowsHost.append(el("p", {
      class: "hint muted",
      text: `当前总库存 ${fmtInt(balance)}；目标数量为 0 表示释放该账号的全部发布。`
        + (avail ? ` 剩余可发布 ${fmtInt(avail.remaining_publishable ?? 0)}。` : ""),
    }));
    for (const alloc of sku.allocations) {
      const current = Number.isInteger(alloc.confirmed_quantity)
        ? alloc.confirmed_quantity : 0;
      const label = typeof alloc.account_label === "string"
        && alloc.account_label.trim() !== "" ? alloc.account_label
        : String(alloc.channel_account_key);
      const row = el("div", { class: "rt-row" });
      const acc = el("span", { class: "rt-account" });
      acc.append(document.createTextNode(label));
      acc.append(el("span", {
        class: "rt-current mono",
        text: `当前发布 ${fmtInt(current)}`
          + (alloc.unknown_exposure_quantity ? ` · 不确定 ${fmtInt(alloc.unknown_exposure_quantity)}` : ""),
      }));
      const input = numberInput({
        value: String(current), "aria-label": `${label} 的新发布数量`,
      });
      const deltaNode = el("span", { class: "rt-delta" });
      const sync = () => {
        const parsed = parseActualText(input.value);
        if (!parsed.ok) {
          deltaNode.textContent = parsed.message;
          deltaNode.className = "rt-delta is-same";
          return;
        }
        const d = rowDelta(current, parsed.value);
        if (d.kind === "decrease") {
          deltaNode.textContent = `先减 ${fmtInt(d.delta)}`;
          deltaNode.className = "rt-delta is-dec";
        } else if (d.kind === "increase") {
          deltaNode.textContent = `后增 ${fmtInt(d.delta)}`;
          deltaNode.className = "rt-delta is-inc";
        } else {
          deltaNode.textContent = "不变";
          deltaNode.className = "rt-delta is-same";
        }
      };
      input.addEventListener("input", sync);
      row.append(acc, input, deltaNode);
      rowsHost.append(row);
      row._alloc = alloc;
      row._input = input;
      sync();
    }
  };

  renderTargetRows();
  select.addEventListener("change", renderTargetRows);

  reviewBtn.addEventListener("click", () => {
    if (isBusy() || state.bulkDraft) { setResult("批量操作尚未完成，请先处理当前批次", "warn"); return; }
    const sku = skuOf(select.value);
    if (!sku) { setResult("请选择 SKU", "error"); return; }
    const reasonErr = reasonError(reasonInput.value);
    if (reasonErr) { setResult(reasonErr, "error"); return; }
    const rows = [];
    const rowEls = rowsHost.querySelectorAll(".rt-row");
    for (const rowEl of rowEls) {
      const parsed = parseActualText(rowEl._input.value);
      if (!parsed.ok) { setResult(parsed.message, "error"); return; }
      rows.push({
        account: rowEl._alloc,
        label: typeof rowEl._alloc.account_label === "string"
          && rowEl._alloc.account_label.trim() !== "" ? rowEl._alloc.account_label
          : String(rowEl._alloc.channel_account_key),
        current: Number.isInteger(rowEl._alloc.confirmed_quantity)
          ? rowEl._alloc.confirmed_quantity : 0,
        target: parsed.value,
      });
    }
    const review = reallocationReview(rows, balanceOnHand(sku));
    renderReview(review, sku, reasonInput.value);
  });
  host.append(builder);
}

function renderReview(review, sku, reason) {
  const box = byId("realloc-review");
  clearNode(box);
  setResult("", "");
  if (!review.ok) {
    setResult(review.message, "error");
    return;
  }
  if (review.ordered.length === 0) {
    setResult("目标数量与当前一致，没有需要调整的账号。", "warn");
    return;
  }
  const wrap = el("div", { class: "review-box" });
  wrap.append(el("h4", { text: `审核：先减后增顺序（SKU ${sku.internal_sku}）` }));
  const seq = el("ol", { class: "review-seq" });
  for (const step of review.ordered) {
    const li = el("li");
    li.append(chip(step.kind === "decrease" ? "先减" : "后增",
      step.kind === "decrease" ? "warn" : "ok",
      step.kind === "decrease" ? "↓" : "↑"));
    li.append(el("span", { text: `${step.label}：${fmtInt(step.current)} → ${fmtInt(step.target)}` }));
    seq.append(li);
  }
  wrap.append(seq);
  wrap.append(el("p", {
    class: "review-note",
    text: `合计：先减 ${fmtInt(review.decrease)}，后增 ${fmtInt(review.increase)}；`
      + `现存不确定占用 ${fmtInt(review.unknownExposureTotal)}（此部分不可释放，保持现状、不参与本次分配）。`,
  }));
  wrap.append(el("p", {
    class: "review-note",
    text: "执行顺序为先减后增且不同步：减量失败或状态未知会立即停止，原占用保留，"
      + "不会凭空增加总量；服务端仍会复核安全占用边界。",
  }));
  if (review.over) wrap.append(el("p", { class: "review-note review-note-err", text: review.message }));
  const buttons = el("div", { class: "form-buttons" });
  const confirm = el("button", {
    class: "inv-btn inv-btn-danger", type: "button",
    text: `确认重分配（一次提交，共 ${review.ordered.length} 步）`,
  });
  const cancel = el("button", {
    class: "inv-btn", type: "button", text: "取消",
  });
  cancel.addEventListener("click", () => clearNode(box));
  buttons.append(confirm, cancel);
  wrap.append(buttons);
  box.append(wrap);
  confirm.addEventListener("click", () => {
    if (isBusy() || state.bulkDraft) { setResult("批量操作尚未完成，请先处理当前批次", "warn"); return; }
    if (review.over) { setResult(review.message, "error"); return; }
    commitReallocation(sku, review, reason, confirm);
  });
}

function commitReallocation(sku, review, reason, confirmBtn) {
  enqueueWrite("渠道发布重分配", async () => {
    confirmBtn.disabled = true;
    confirmBtn.textContent = "提交中…";
    setResult("提交中…", "");
    try {
      const targets = review.ordered
        .filter((s) => s.kind !== "same")
        .map((s) => ({
          channel_account_key: s.account.channel_account_key,
          quantity: s.target,
        }));
      const body = reallocationBody({
        action: REALLOC_ACTION,
        internal_sku: sku.internal_sku,
        reason: reason.trim(),
        targets,
      });
      const payload = await apiFetch(API.reallocate(state.key), {
        method: "POST", body: JSON.stringify(body),
      });
      const data = requireData(payload, "重分配结果");
      // 先刷新服务端状态（会重绘构建区与状态区），再展示本次受理结果，避免被重绘清除。
      await refreshAll();
      renderPlanState(data, sku);
      confirmBtn.dataset.submitted = "1";
      confirmBtn.disabled = true;
      confirmBtn.textContent = "已提交，请勿重复提交";
    } catch (err) {
      confirmBtn.disabled = false;
      confirmBtn.textContent = `确认重分配（一次提交，共 ${review.ordered.length} 步）`;
      setResult(err && err.message ? err.message : ERROR_FALLBACK_TEXT, "error");
      throw err;
    }
  }).catch(() => { /* 错误已提示 */ });
}

function renderPlanState(data, sku) {
  const host = byId("realloc-result");
  if (!host) return;
  const status = typeof data.status === "string" ? data.status : null;
  const zh = planStatusZh(status);
  const card = el("div", { class: "plan-state-card" });
  const line = el("div", { class: "plan-line" });
  line.append(el("strong", { text: `重分配计划（SKU ${sku.internal_sku}）` }));
  if (zh) {
    line.append(chip(zh, planTone(status) || "neutral", toneGlyph(planTone(status))));
  } else {
    line.append(chip("状态未知", "risk", "?"));
  }
  card.append(line);
  if (status === "succeeded") {
    card.append(el("p", { text: "重分配已完成：已按审核顺序先减后增调整各账号发布数量。" }));
  } else if (!zh || planNeedsAttention(status)) {
    card.append(el("p", {
      text: "本次重分配没有顺利结束：原占用保持 / 需人工核对渠道侧结果，当前不视为成功。"
        + "请刷新后查看最新状态并按提示对账。",
    }));
  } else {
    card.append(el("p", {
      text: "重分配已受理，正在按先减后增顺序在后台推进。刷新页面可查看每一步的最新状态。",
    }));
  }
  host.replaceChildren(card);
}

function toneGlyph(tone) {
  if (tone === "ok") return "✓";
  if (tone === "warn") return "!";
  if (tone === "err" || tone === "risk") return "✕";
  return "…";
}

/* ---------------------------------------------------------------------------
 * 启动分派（顶层无 DOM 副作用；Node import 零副作用）
 * ------------------------------------------------------------------------- */

function initInventoryPage() {
  const root = byId("inventory-workspace");
  if (!root) return;
  const key = root.getAttribute("data-product-key");
  const section = root.getAttribute("data-section") || "";
  if (!key) {
    alertError("页面缺少商品标识，无法加载库存与成本。");
    liveStatus("出错了");
    return;
  }
  state = {
    key,
    section,
    canWrite: readMeta("app-can-write") === "1",
    data: null,
    movements: {},
    selectedSku: null,
    skuView: "active",
    selectedBulkSkus: [],
    bulkOverrides: {},
    bulkDraft: null,
    channelSnapshot: normalizeChannelSnapshot(null),
    channelSnapshotStatus: "loading",
    channelSnapshotError: "",
    accountFilter: "all",
    pendingOnly: false,
    distributionRows: {},
    distributionPlan: null,
    distributionPolling: null,
    bundleQuantity: null,
    bundleQuantityOperations: new Map(),
    bundleQuantityPolling: null,
  };
  state.bulkDraft = loadBulkDraft();
  initBulkControls();
  const editor = byId("inventory-editor");
  if (editor) editor.addEventListener("close", () => {
    const entry = byId("entry-region");
    const cost = byId("cost-region");
    if (entry) { entry.hidden = true; clearNode(byId("entry-body")); }
    if (cost) { cost.hidden = true; clearNode(byId("cost-body")); }
  });
  const bundleClose = byId("bundle-quantity-close");
  if (bundleClose) bundleClose.addEventListener("click", closeBundleQuantityDialog);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.distributionPlan
        && ["QUEUED", "RUNNING"].includes(state.distributionPlan.status)) {
      scheduleDistributionPoll(state.distributionPlan.distribution_id);
    }
    if (!document.hidden && state.bundleQuantity?.plan
        && ["QUEUED", "RUNNING"].includes(state.bundleQuantity.plan.status)) {
      scheduleBundleQuantityPoll(state.bundleQuantity.plan.distribution_id);
    }
  });
  liveStatus("加载中…");
  const rootEls = [byId("sku-rows"), byId("blocked-list"), byId("summary-chips"),
    byId("channels-status"),
    byId("stock-history"), byId("cost-history"), byId("realloc-host")];
  for (const node of rootEls) {
    if (node) node.setAttribute("aria-busy", "true");
  }
  Promise.all([refreshAll(), loadChannelSnapshot()])
    .then(() => {
      renderAll();
      liveStatus("已就绪");
      for (const node of rootEls) {
        if (node) node.removeAttribute("aria-busy");
      }
    })
    .catch((err) => {
      liveStatus("出错了");
      for (const node of rootEls) {
        if (node) node.removeAttribute("aria-busy");
      }
      const msg = err && err.message ? err.message : "加载失败，请稍后重试";
      alertError(`库存与成本加载失败：${msg}`);
      renderIdentityFailure();
    });
}

if (typeof document !== "undefined") {
  document.addEventListener("DOMContentLoaded", initInventoryPage);
}
