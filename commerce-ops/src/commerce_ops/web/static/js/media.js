/* Commerce Ops Platform · 商品图片管理前端模块（S4-03B；对接 S4-02 冻结媒体 API）。
 *
 * 职责边界（严格保持 allowlist；页面壳 / 模板 / CSS 属页面壳 DOM 合同）：
 *   - 只调用冻结媒体 API：
 *       · GET  /api/v1/products/{key}/media-workspace   （工作区摘要 / 款式 / 变体 /
 *         详情图有序列表，source Revision 身份）
 *       · GET  /api/v1/products/{key}/gallery            （素材库只读列表）
 *       · GET  /api/v1/products/{key}/gallery/{sha256}   （受控媒体读取，<img> 直连）
 *       · POST /api/v1/products/{key}/gallery            （multipart 单文件，字段 file）
 *       · GET  /api/v1/products/{key}/hero-versions      （主图版本只读列表）
 *       · POST /api/v1/products/{key}/detail-media/actions（set_ordered/replace_at/
 *         move/apply_source_to_all）
 *       · POST /api/v1/products/{key}/hero-versions/actions（create_draft/clone_draft/
 *         rename_draft/set_binding/remove_binding/promote/archive/delete_draft）
 *   - 服务端投影是权威状态：写成功后重新 GET 工作区 / 素材库 / 版本列表并整体重渲染，
 *     不把 DOM 当权威状态、不模拟成功；加载失败只显示中文错误。
 *   - 主图版本：版本列表 + 选中版本详情。列表显示版本名、created_at / updated_at 与
 *     绑定进度；默认优先选最近可用且未归档的 READY 版本，否则选最近更新时间版本。
 *     详情按款式分组逐个启用中变体展示绑定主图缩略图、未绑定状态与可预览大图。READY
 *     只是“可用”的版本状态，不产生当前主图 / 默认主图业务字段。
 *   - 详情图：先选款式、再选变体，页面只展示并编辑当前选中变体的有序缩略图条（不再按
 *     款式同屏铺开全部变体编辑组）；添加 / 替换 / 移除 / 上移 / 下移 / 拖拽排序全部走
 *     既有动作合同（set_ordered / replace_at / move）。移除按索引从有序数组删除（重复
 *     SHA 也能精确删除指定位置），替换按索引定位，不新增删除 API；拖拽用 Pointer
 *     Events（图片本体与卡片顶部 ⋮⋮ 手柄均可 pointerdown，4px 位移阈值后
 *     setPointerCapture，按指针相对卡片中心实时计算插入位置），不依赖原生透明拖影 /
 *     drop 命中 / HTML5 drag/drop。
 *   - 替换图片是单次交互：文件选择 change 后先上传 Gallery，再用返回 sha256 发
 *     replace_at；链路任一阶段失败都保留原列表并显示具体中文阶段。文件 input 每次
 *     完成后清空以允许重选同文件。
 *   - 大图预览统一调用已存在的共享预览层 window.CommerceOpsMediaPreview（素材库缩略图、
 *     详情图卡片、主图绑定缩略图共用）；本模块不构造预览层 DOM，共享层缺失时安全降级。
 *   - 写请求串行（单飞队列），全部带每次用户意图唯一的 Idempotency-Key 与
 *     X-CSRF-Token；保存中明确提示并阻止第二次重排。
 *   - 所有动态文本用 textContent / DOM API，绝不用 HTML 字符串拼接用户数据；媒体
 *     URL 只由 encodeURIComponent(product_key/sha256) 组成受控相对路径，无外部资源。
 *   - 顶层无 DOM 副作用：纯函数以 ``export`` 导出（Node 可导入做确定性测试）；浏览器
 *     初始化在文件末尾以 ``typeof document`` 守卫。
 */

/* ---------------------------------------------------------------------------
 * 冻结常量与中文映射
 * ------------------------------------------------------------------------- */

//: 拖拽激活位移阈值（px）：短拖（未达阈值）不写、不进入捕获。
export const DRAG_THRESHOLD_PX = 4;

//: 不透明 token：与 S4-02 路径 / 身份清洗一致的宽松形状。
export const OPAQUE_TOKEN_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$/;
//: 媒体内容引用 sha256：严格小写 64 位十六进制。
export const SHA256_RE = /^[0-9a-f]{64}$/;

//: 冻结 API 相对路径构造器（全部经 encodeURIComponent 的受控相对路径）。
export const API = {
  workspace: (key) => `/api/v1/products/${encodeURIComponent(key)}/media-workspace`,
  gallery: (key) => `/api/v1/products/${encodeURIComponent(key)}/gallery`,
  galleryMedia: (key, sha256) =>
    `/api/v1/products/${encodeURIComponent(key)}/gallery/${encodeURIComponent(sha256)}`,
  heroVersions: (key) => `/api/v1/products/${encodeURIComponent(key)}/hero-versions`,
  detailActions: (key) =>
    `/api/v1/products/${encodeURIComponent(key)}/detail-media/actions`,
  heroActions: (key) =>
    `/api/v1/products/${encodeURIComponent(key)}/hero-versions/actions`,
};

//: 详情图写动作白名单（与 detail-media/actions 判别一致）。
export const DETAIL_ACTIONS = Object.freeze([
  "set_ordered", "replace_at", "move", "apply_source_to_all",
]);
//: Hero 版本写动作白名单（八动作；不含切换 / 默认语义）。
export const HERO_ACTIONS = Object.freeze([
  "create_draft", "clone_draft", "rename_draft", "set_binding",
  "remove_binding", "promote", "archive", "delete_draft",
]);

//: Hero 版本名称规则（V2 10.3 / require_hero_version_name；后端仍为权威）：
//: 1-60 字符，仅 Unicode 字母（含中文）/ 十进制数字 / - / _，不允许任何空白。
export const HERO_VERSION_NAME_MAX = 60;
export const HERO_VERSION_NAME_RE = /^[\p{L}\p{Nd}_-]{1,60}$/u;

//: 商品状态 token → 中文（product-core ProductStatus：active / stopping / stopped /
//: archived；未知 / 非字符串如实标注为未知状态）。
export const PRODUCT_STATUS_ZH = Object.freeze({
  active: "启用中", stopping: "停售中", stopped: "已停售", archived: "已归档",
});
//: 条目（款式 / 变体）状态 token → 中文（active 统一表达为“启用中”；未知状态如实标注）。
export const STATUS_UNKNOWN_ZH = "未知状态";
export const ITEM_STATUS_ZH = Object.freeze({
  active: "启用中", archived: "已归档", inactive: "停用", draft: "草稿",
});
//: 主图版本状态 token → 中文（READY 只表达为“可用”，不表达“当前 / 默认”语义）。
export const HERO_STATUS_ZH = Object.freeze({
  draft: "草稿", ready: "可用", archived: "已归档",
});
//: 动作结果状态 → 中文（写响应 data.status）。
export const APPLY_STATUS_ZH = Object.freeze({
  applied: "已保存", no_change: "无变化", needs_review: "需复核",
});

//: 严重程度 → 中文（诊断）。
export const SEVERITY_ZH = Object.freeze({ high: "高", medium: "中", low: "低" });
export const SEVERITY_RANK = Object.freeze({ high: 0, medium: 1, low: 2 });

//: 诊断建议入口 → 中文标签。
export const ENTRY_ZH = Object.freeze({
  hero: "主图版本", detail: "详情图", gallery: "素材库",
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

/* ---------------------------------------------------------------------------
 * 纯函数（导出；Node 可确定性测试）
 * ------------------------------------------------------------------------- */

function hasOwn(obj, key) {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

export function isOpaqueToken(value) {
  return typeof value === "string" && OPAQUE_TOKEN_RE.test(value);
}

export function isSha256(value) {
  return typeof value === "string" && SHA256_RE.test(value);
}

//: Hero 版本名称前端同规则校验（后端仍为权威）：返回 {ok:true} 或 {ok:false, message}，
//: message 为明确中文提示；校验不依赖 trim（任何空白都拒绝）。
export function validateHeroVersionName(name) {
  if (typeof name !== "string") {
    return { ok: false, message: "版本名称格式无效，请重新输入。" };
  }
  if (name.length === 0) {
    return { ok: false, message: "版本名称不能为空。" };
  }
  if (name.length > HERO_VERSION_NAME_MAX) {
    return { ok: false, message: "版本名称最多 60 个字符，请缩短后重试。" };
  }
  if (!HERO_VERSION_NAME_RE.test(name)) {
    return { ok: false, message: "版本名称只允许中英文等字母、数字、-、_，"
      + "且不能包含任何空格。" };
  }
  return { ok: true, message: "" };
}

//: 克隆新草稿的默认名称建议：原名加“-2”（保证合法无空格；原名超过 58 字符时
//: 截断预留后缀，仍符合 1-60 规则）。
export function cloneNameSuggestion(name) {
  const base = typeof name === "string" ? name : "";
  if (!base) return "";
  const maxBase = HERO_VERSION_NAME_MAX - 2; // 预留 "-2" 两个字符
  const trimmed = base.length > maxBase ? base.slice(0, maxBase) : base;
  return `${trimmed}-2`;
}

//: 受控媒体相对路径：只由 encodeURIComponent(product_key / sha256) 组成。
export function mediaUrls(productKey, sha256) {
  const key = typeof productKey === "string" ? productKey : "";
  const sha = isSha256(sha256) ? sha256 : "";
  return { read: API.galleryMedia(key, sha) };
}

//: 共享预览层请求参数（唯一的大图数据形状）：非法 sha → null（fail-closed）。
//: src 复用受控 gallery 相对路径；title / alt / filename 全部走 textContent。
export function previewRequest(productKey, sha256, meta) {
  if (!isSha256(sha256)) return null;
  const m = meta && typeof meta === "object" ? meta : {};
  const filename = typeof m.filename === "string" ? m.filename : "";
  const title = typeof m.title === "string" && m.title
    ? m.title : (filename || "图片预览");
  const alt = typeof m.alt === "string" && m.alt ? m.alt : (filename || title);
  return { src: mediaUrls(productKey, sha256).read, alt, title, filename };
}

//: 拖拽激活判定：位移（欧氏距离）≥ 阈值（4px）才算真正拖拽（短拖不写）。
export function dragReached(dx, dy, threshold = DRAG_THRESHOLD_PX) {
  const t = Number(threshold);
  if (!Number.isFinite(t) || t < 0) return false;
  const x = Number(dx) || 0;
  const y = Number(dy) || 0;
  return Math.hypot(x, y) >= t;
}

//: 指针相对卡片中心计算插入位置：返回「落在 draggedIndex 卡片左侧的其它卡片数」，
//: 该值即移动后的目标下标（0..length-1，与服务端 move 的 to_index 语义一致）。
export function dropIndexAtPointer(clientX, cardRects, draggedIndex) {
  const x = Number(clientX);
  if (!Number.isFinite(x)) return null;
  if (!Array.isArray(cardRects)) return null;
  let count = 0;
  for (let i = 0; i < cardRects.length; i += 1) {
    if (i === draggedIndex) continue;
    const r = cardRects[i];
    if (!r || typeof r !== "object") return null;
    const left = Number(r.left);
    const right = Number(r.right);
    if (!Number.isFinite(left) || !Number.isFinite(right)) return null;
    const center = (left + right) / 2;
    if (x >= center) count += 1;
  }
  return count;
}

//: 目标下标与来源相同 → 无真实换位（不写）。
export function moveNoop(fromIndex, toIndex) {
  return Number(fromIndex) === Number(toIndex);
}

//: 有序数组 move（remove-then-insert 语义；返回新数组，不改原数组）。
//: 越界 / 同位 / 非数组一律安全返回（同位与越界返回拷贝）。
export function arrayMove(list, fromIndex, toIndex) {
  if (!Array.isArray(list)) return list;
  const n = list.length;
  const from = Number(fromIndex);
  const to = Number(toIndex);
  if (!Number.isInteger(from) || !Number.isInteger(to)) return list.slice();
  if (from === to || from < 0 || from >= n || to < 0 || to >= n) {
    return list.slice();
  }
  const out = list.slice();
  const [item] = out.splice(from, 1);
  out.splice(to, 0, item);
  return out;
}

//: 按索引移除（重复 SHA 也能精确删除指定位置；非法下标返回拷贝而非报错）。
//: 删除必须经 set_ordered 提交，不新增删除 API。
export function shasWithoutIndex(list, index) {
  if (!Array.isArray(list)) return [];
  const target = Number(index);
  const out = [];
  for (let i = 0; i < list.length; i += 1) {
    if (i !== target) out.push(list[i]);
  }
  return out;
}

//: 上移 / 下移目标下标：direction ∈ up|down；越界或非法 → null（不写）。
export function shiftIndex(index, direction, length) {
  const i = Number(index);
  const n = Number(length);
  if (!Number.isInteger(i) || !Number.isInteger(n)) return null;
  if (i < 0 || i >= n) return null;
  const delta = direction === "up" ? -1 : (direction === "down" ? 1 : 0);
  if (delta === 0) return null;
  const target = i + delta;
  if (target < 0 || target >= n) return null;
  return target;
}

//: 两个有序 sha 数组是否逐项相同（回滚 / 快照核验）。
export function sameShaOrder(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b)) return false;
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

//: 尺寸展示文本：dimensions 只含非空 color/size（对象或数组都兼容；其余原样忽略）。
export function dimensionText(dimensions) {
  if (dimensions == null) return "";
  const parts = [];
  const pushScalar = (d) => {
    if (typeof d === "string" && d) parts.push(d);
  };
  if (Array.isArray(dimensions)) {
    for (const d of dimensions) {
      if (d == null) continue;
      if (typeof d === "string") pushScalar(d);
      else if (typeof d === "object") {
        pushScalar(d.color || d.value);
        pushScalar(d.size);
      }
    }
  } else if (typeof dimensions === "object") {
    pushScalar(dimensions.color);
    pushScalar(dimensions.size);
  }
  return parts.join(" · ");
}

//: 商品状态 token → 中文：active = 启用中；未知 token / 非字符串 = 未知状态。
export function productStatusZh(status) {
  if (typeof status !== "string" || !hasOwn(PRODUCT_STATUS_ZH, status)) {
    return STATUS_UNKNOWN_ZH;
  }
  return PRODUCT_STATUS_ZH[status];
}

//: 条目（款式 / 变体）状态 token → 中文：active = 启用中；未知 = 未知状态。
export function itemStatusZh(status) {
  if (typeof status !== "string" || !hasOwn(ITEM_STATUS_ZH, status)) {
    return STATUS_UNKNOWN_ZH;
  }
  return ITEM_STATUS_ZH[status];
}

//: Hero 版本状态 token → 中文：ready = 可用；未知 = 未知状态。
export function heroStatusZh(status) {
  if (typeof status !== "string" || !hasOwn(HERO_STATUS_ZH, status)) {
    return STATUS_UNKNOWN_ZH;
  }
  return HERO_STATUS_ZH[status];
}

export function applyStatusZh(status) {
  if (typeof status !== "string" || !hasOwn(APPLY_STATUS_ZH, status)) return "";
  return APPLY_STATUS_ZH[status];
}

//: 版本时间戳（优先 updated_at，其次 created_at；无效返回 0）。
export function versionTimeMs(version) {
  if (!version || typeof version !== "object") return 0;
  const raw = version.updated_at || version.created_at || "";
  const t = typeof raw === "string" ? Date.parse(raw) : NaN;
  return Number.isFinite(t) ? t : 0;
}

//: 版本时间展示（列表同时给出 created_at 与 updated_at；无效 → "—"）。
export function versionTimeText(version, field) {
  if (!version || typeof version !== "object") return "—";
  const raw = field === "created_at" ? version.created_at : version.updated_at;
  if (typeof raw !== "string" || raw === "") return "—";
  const t = Date.parse(raw);
  if (!Number.isFinite(t)) return "—";
  return formatCheckTime(new Date(t));
}

//: 选中版本默认规则：优先最近可用（READY）且未归档的版本，否则最近更新时间版本；
//: 无版本 → null。这里只决定界面默认选中项，不产生任何业务默认 / 当前主图字段。
export function pickDefaultHeroVersion(versions) {
  const list = (Array.isArray(versions) ? versions : []).filter(
    (v) => v && typeof v === "object" && typeof v.hero_version_id === "string"
      && v.hero_version_id !== "");
  if (list.length === 0) return null;
  const byRecent = (a, b) => versionTimeMs(b) - versionTimeMs(a);
  const ready = list.filter((v) => v.status === "ready").sort(byRecent);
  if (ready.length > 0) return ready[0].hero_version_id;
  const rest = list.slice().sort(byRecent);
  return rest.length > 0 ? rest[0].hero_version_id : null;
}

//: 变体展开（含样式上下文）：只取「启用中样式中的启用中变体」（归档样式遮蔽启用中
//: 变体，与服务端口径一致），保持原始顺序。detail_media 每项只读 sha256/filename。
export function activeVariantsOf(view) {
  const styles = view && Array.isArray(view.styles) ? view.styles : [];
  const out = [];
  for (const style of styles) {
    if (!style || typeof style !== "object") continue;
    // 归档样式遮蔽规则与服务端一致：只把 status === "active" 的样式计入。
    if (style.status !== "active") continue;
    const variants = Array.isArray(style.variants) ? style.variants : [];
    for (const v of variants) {
      if (!v || typeof v !== "object") continue;
      if (v.status !== "active") continue;
      const media = Array.isArray(v.detail_media) ? v.detail_media : [];
      const shas = [];
      for (const item of media) {
        if (item && typeof item === "object" && isSha256(item.sha256)) {
          shas.push(item.sha256);
        }
      }
      const styleValue = (typeof style.style_key === "string" && style.style_key)
        ? style.style_key
        : (typeof style.style_id === "string" ? style.style_id : "");
      out.push({
        variant_id: typeof v.variant_id === "string" ? v.variant_id : "",
        variant_key: typeof v.variant_key === "string" ? v.variant_key : "",
        style_name: typeof style.name === "string" ? style.name : "",
        style_key: typeof style.style_key === "string" ? style.style_key : "",
        style_value: styleValue,
        dimensions: dimensionText(v.dimensions),
        internal_sku: typeof v.internal_sku === "string" ? v.internal_sku : null,
        detail_media: media,
        shas,
        label: variantLabel(v, style),
        short_label: variantShortLabel(v),
      });
    }
  }
  return out;
}

//: 变体所属款式值（与服务端口径一致：style_key 优先，style_id 兜底，最后退回展示名）。
export function variantStyleValue(v) {
  if (!v || typeof v !== "object") return "";
  if (typeof v.style_value === "string" && v.style_value) return v.style_value;
  if (typeof v.style_key === "string" && v.style_key) return v.style_key;
  return typeof v.style_name === "string" ? v.style_name : "";
}

//: 启用中款式列表（按工作区顺序去重；只含当前有启用中变体的款式）。详情图先选款式，
//: 所以这里就是款式选择器的唯一数据源。
export function activeStyleGroups(actives) {
  const groups = [];
  const byKey = new Map();
  for (const v of (Array.isArray(actives) ? actives : [])) {
    if (!v || typeof v !== "object") continue;
    const key = variantStyleValue(v);
    let group = byKey.get(key);
    if (!group) {
      group = {
        style_value: key,
        style_name: v.style_name || key || "（未命名款式）",
        count: 0,
      };
      byKey.set(key, group);
      groups.push(group);
    }
    group.count += 1;
  }
  return groups;
}

//: 指定款式的启用中变体；款式值缺失或已不存在时返回空数组（绝不跨款式回退）。
export function variantsForStyle(actives, styleValue) {
  const key = typeof styleValue === "string" ? styleValue : "";
  if (!key) return [];
  return (Array.isArray(actives) ? actives : []).filter(
    (v) => v && typeof v === "object" && variantStyleValue(v) === key);
}

//: 变体紧凑标签（不含款式名前缀）：用于当前款式下的 chip 选择器。
export function variantShortLabel(v) {
  const key = v && typeof v.variant_key === "string" ? v.variant_key : "";
  const dims = v ? dimensionText(v.dimensions) : "";
  const dimParts = dims ? dims.split(" · ") : [];
  // variant_key 常与尺寸颜色重复（azul + azul · m）：去重后只保留差异部分。
  const cleanDims = key && dimParts.length > 0 && dimParts[0] === key
    ? dimParts.slice(1).join(" · ") : dims;
  const bits = [key, cleanDims].filter(Boolean);
  return bits.length ? bits.join(" · ") : "（未命名变体）";
}

export function variantLabel(v, style) {
  const styleName = style && typeof style.name === "string" ? style.name : "";
  const base = variantShortLabel(v);
  return styleName ? `${styleName} / ${base}` : base;
}

//: 详情图编辑时使用最近 READY 版本的主图帮助识别变体；无绑定时返回 null，
//: 绝不回退到详情图，避免把其它图片误显示成当前变体主图。
export function latestReadyHeroSha(versions, variantId) {
  if (!Array.isArray(versions) || typeof variantId !== "string" || !variantId) return null;
  const latest = versions.filter(version => version && version.status === "ready")
    .sort((a, b) => versionTimeMs(b) - versionTimeMs(a))[0];
  const binding = latest?.bindings?.find(item => item
    && item.variant_id === variantId && isSha256(item.sha256));
  return binding ? binding.sha256 : null;
}

//: 按款式分组（保持工作区顺序）；用于详情图分组展示与主图绑定行分组。
export function groupVariantsByStyle(variants) {
  const groups = [];
  const byKey = new Map();
  for (const v of (Array.isArray(variants) ? variants : [])) {
    if (!v || typeof v !== "object") continue;
    const key = v.style_value || v.style_key || v.style_name || "";
    let group = byKey.get(key);
    if (!group) {
      group = {
        style_key: key,
        style_name: v.style_name || key || "（未命名款式）",
        variants: [],
      };
      byKey.set(key, group);
      groups.push(group);
    }
    group.variants.push(v);
  }
  return groups;
}

//: 选中版本的绑定行（按款式分组）：只覆盖启用中变体，每行给出绑定 sha 或未绑定。
export function heroBindingGroups(version, activeVariants) {
  const bound = new Map();
  const bindings = version && Array.isArray(version.bindings)
    ? version.bindings : [];
  for (const b of bindings) {
    if (b && typeof b === "object" && typeof b.variant_id === "string"
        && isSha256(b.sha256) && !bound.has(b.variant_id)) {
      bound.set(b.variant_id, b.sha256);
    }
  }
  const rows = (Array.isArray(activeVariants) ? activeVariants : []).map((v) => ({
    variant_id: v.variant_id,
    label: v.label,
    internal_sku: v.internal_sku || null,
    style_value: v.style_value,
    style_name: v.style_name,
    sha256: bound.has(v.variant_id) ? bound.get(v.variant_id) : null,
  }));
  return groupVariantsByStyle(rows);
}

//: 绑定进度：只统计启用中变体（与工作区口径一致）。
export function heroBindingProgress(version, activeVariants) {
  const rows = [];
  for (const group of heroBindingGroups(version, activeVariants)) {
    for (const row of group.variants) rows.push(row);
  }
  const bound = rows.filter((r) => isSha256(r.sha256)).length;
  return {
    bound,
    total: rows.length,
    missing: rows.filter((r) => !isSha256(r.sha256)),
  };
}

//: 绑定进度文案（列表与详情共用；低权重文本，不表达“当前主图”）。
export function heroProgressText(progress) {
  const bound = Number(progress && progress.bound) || 0;
  const total = Number(progress && progress.total) || 0;
  if (total === 0) return "无启用中变体";
  if (bound >= total) return `全部绑定（${bound}/${total}）`;
  return `已绑定 ${bound}/${total} 个启用中变体`;
}

//: 商品头缩略图（V2 10.4；只用于后台识别，不写回）：只取最近 updated_at 的
//: 未归档 READY 版本中第一个有效启用中 Variant 绑定；无可用 READY 绑定 →
//: 中文占位图。不回退详情图 / Gallery，也不产生默认主图语义。
export function coverPick({ view, versions }) {
  const actives = activeVariantsOf(view);
  const activeIds = new Set(actives.map((v) => v.variant_id));
  const heroList = Array.isArray(versions) ? versions : [];
  const readyVersions = heroList
    .filter((v) => v && typeof v === "object" && v.status === "ready")
    .slice()
    .sort((a, b) => versionTimeMs(b) - versionTimeMs(a));
  for (const version of readyVersions) {
    const bindings = Array.isArray(version.bindings) ? version.bindings : [];
    for (const b of bindings) {
      if (b && typeof b === "object" && isSha256(b.sha256)
          && activeIds.has(b.variant_id)) {
        return {
          kind: "hero",
          sha256: b.sha256,
          label: `主图版本「${version.version_name || ""}」绑定`,
          placeholder: "",
        };
      }
    }
  }
  return { kind: "none", sha256: null, label: "暂无可用主图",
           placeholder: "暂无可用主图" };
}

//: Hero 版本按状态允许的动作（可用 / 已归档只读；可用只可克隆 / 归档）。
export function heroActionsFor(status) {
  if (status === "draft") {
    return ["set_binding", "remove_binding", "rename_draft", "promote",
            "delete_draft"];
  }
  if (status === "ready") {
    return ["clone_draft", "archive"];
  }
  if (status === "archived") {
    return ["clone_draft"];
  }
  return [];
}

//: 渲染用写动作集合：写入口以“当前会话可写”为前提，再按版本状态取 heroActionsFor 子集。
//: 只读视图（Viewer / canWrite=false）对 DRAFT、READY、ARCHIVED 任一版本都无写动作，
//: 仅保留版本名称 / 状态 / 绑定计数 / 更新时间等只读事实。不要把 heroActionsFor(status)
//: 单独当作渲染授权依据——它只描述“该状态技术上允许哪些动作”，不描述会话是否可写。
export function renderableHeroActions(status, canWrite) {
  if (!canWrite) {
    return [];
  }
  return heroActionsFor(status);
}

//: 错误 reason 读取（只用于语义判断，不做展示正文）。
export function errorReason(payload) {
  if (payload && payload.error && payload.error.details
      && typeof payload.error.details.reason === "string") {
    return payload.error.details.reason;
  }
  return null;
}

//: 用户可见错误文案只经中文白名单；绝不显示服务端动态正文。
export function apiErrorZh(payload, fallback = ERROR_FALLBACK_TEXT) {
  if (payload && payload.error && payload.error.code) {
    const code = payload.error.code;
    if (typeof code === "string" && hasOwn(ERROR_TEXT, code)) {
      return ERROR_TEXT[code];
    }
  }
  return fallback;
}

//: 诊断派生（只读；只从当前查询事实生成媒体就绪问题，无自动修复）。
//: activeVariants: [{variant_id,label,shas:[...]}]（已含样式上下文的活动变体）
//: heroVersions: [{hero_version_id,version_name,status,bindings:[{variant_id,sha256}]}]
//: galleryShas: [sha256...]（素材库全部 sha）
//: 返回按严重程度稳定排序的 issue：{severity,code,impact,fact,suggestion,entry}。
export function deriveMediaDiagnostics({ activeVariants, heroVersions, galleryShas }) {
  const variants = Array.isArray(activeVariants) ? activeVariants : [];
  const versions = Array.isArray(heroVersions) ? heroVersions : [];
  const gallery = new Set(Array.isArray(galleryShas) ? galleryShas : []);
  const issues = [];
  const push = (issue) => {
    issues.push({
      severity: issue.severity,
      code: issue.code,
      impact: issue.impact,
      fact: issue.fact,
      suggestion: issue.suggestion,
      entry: issue.entry,
    });
  };

  for (const v of variants) {
    const bound = versions.filter((ver) =>
      ver && typeof ver === "object"
      && Array.isArray(ver.bindings)
      && ver.bindings.some((b) => b && b.variant_id === v.variant_id));
    const hasReady = bound.some((ver) => ver.status === "ready");
    const hasDraft = bound.some((ver) => ver.status === "draft");
    if (!hasReady && !hasDraft) {
      push({
        severity: "high",
        code: "variant_missing_hero_binding",
        impact: `启用中变体 ${v.label}`,
        fact: "没有任何 DRAFT / READY 主图绑定，商品无法选用可用主图。",
        suggestion: "新建草稿并为该变体绑定主图后发布（可用）。",
        entry: ENTRY_ZH.hero,
      });
    } else if (!hasReady && hasDraft) {
      const names = bound
        .filter((ver) => ver.status === "draft")
        .map((ver) => ver.version_name || ver.hero_version_id || "未命名")
        .join("、");
      push({
        severity: "medium",
        code: "variant_missing_ready_binding",
        impact: `启用中变体 ${v.label}`,
        fact: `暂无可用主图；草稿「${names}」已覆盖该缺口。`,
        suggestion: "把覆盖该变体的草稿发布为可用版本后即可消除。",
        entry: ENTRY_ZH.hero,
      });
    }
    if (!Array.isArray(v.shas) || v.shas.length === 0) {
      push({
        severity: "high",
        code: "variant_missing_detail_media",
        impact: `启用中变体 ${v.label}`,
        fact: "详情图为空，至少需要 1 张详情图。",
        suggestion: "在详情图区为该变体添加详情图。",
        entry: ENTRY_ZH.detail,
      });
    }
  }

  for (const v of variants) {
    for (const sha of v.shas || []) {
      if (!gallery.has(sha)) {
        push({
          severity: "high",
          code: "sha_not_in_gallery",
          impact: `启用中变体 ${v.label} 的详情图`,
          fact: `引用的图片（${sha.slice(0, 12)}…）不在素材库中。`,
          suggestion: "在素材库重新上传对应图片并替换该详情图。",
          entry: ENTRY_ZH.gallery,
        });
      }
    }
  }
  for (const ver of versions) {
    for (const b of ver.bindings || []) {
      if (b && typeof b === "object" && isSha256(b.sha256)
          && !gallery.has(b.sha256)) {
        push({
          severity: "high",
          code: "sha_not_in_gallery",
          impact: `主图版本「${ver.version_name || ver.hero_version_id || ""}」的绑定`,
          fact: `引用的图片（${b.sha256.slice(0, 12)}…）不在素材库中。`,
          suggestion: "在素材库重新上传对应图片并重新绑定。",
          entry: ENTRY_ZH.gallery,
        });
      }
    }
  }

  const ranked = issues.map((issue, seq) => ({ issue, seq }));
  ranked.sort((a, b) => {
    const ra = SEVERITY_RANK[a.issue.severity] != null
      ? SEVERITY_RANK[a.issue.severity] : 9;
    const rb = SEVERITY_RANK[b.issue.severity] != null
      ? SEVERITY_RANK[b.issue.severity] : 9;
    if (ra !== rb) return ra - rb;
    return a.seq - b.seq;
  });
  return ranked.map(({ issue }) => issue);
}

//: 全量素材使用集合（详情图引用 + Hero 全部版本绑定引用），用于用途筛选。
export function usedShas(view, heroVersions) {
  const used = new Set();
  const styles = view && Array.isArray(view.styles) ? view.styles : [];
  for (const style of styles) {
    for (const v of (style && Array.isArray(style.variants)
      ? style.variants : [])) {
      for (const item of (v && Array.isArray(v.detail_media)
        ? v.detail_media : [])) {
        if (item && typeof item === "object" && isSha256(item.sha256)) {
          used.add(item.sha256);
        }
      }
    }
  }
  for (const ver of (Array.isArray(heroVersions) ? heroVersions : [])) {
    for (const b of (ver && Array.isArray(ver.bindings) ? ver.bindings : [])) {
      if (b && typeof b === "object" && isSha256(b.sha256)) {
        used.add(b.sha256);
      }
    }
  }
  return Array.from(used);
}

//: Gallery 用途筛选：filter ∈ all|used|unused。
export function galleryFilter(assets, usedShaArray, filter) {
  const list = Array.isArray(assets) ? assets : [];
  const used = new Set(Array.isArray(usedShaArray) ? usedShaArray : []);
  if (filter === "used") return list.filter((a) => used.has(a.sha256));
  if (filter === "unused") return list.filter((a) => !used.has(a.sha256));
  return list.slice();
}

//: 详情图动作请求体（extra forbid 语义：只允许动作专属字段；未知字段抛错）。
//: source = {revision_id, revision_number}；fields 为该动作专属字段。
export function detailActionBody(action, source, fields) {
  const allowedByAction = {
    set_ordered: ["variant_id", "sha256s"],
    replace_at: ["variant_id", "index", "sha256"],
    move: ["variant_id", "from_index", "to_index"],
    apply_source_to_all: ["source_variant_id"],
  };
  if (DETAIL_ACTIONS.indexOf(action) === -1) {
    throw new Error("未知详情图动作");
  }
  const src = source || {};
  if (!isOpaqueToken(src.revision_id)) throw new Error("缺少 source Revision 身份");
  const revisionNumber = Number(src.revision_number);
  if (!Number.isInteger(revisionNumber) || revisionNumber < 1) {
    throw new Error("缺少 source Revision 编号");
  }
  const body = {
    action,
    source_revision_id: src.revision_id,
    source_revision_number: revisionNumber,
  };
  const allowed = allowedByAction[action];
  const input = fields || {};
  for (const key of Object.keys(input)) {
    if (allowed.indexOf(key) === -1) {
      throw new Error(`详情图动作不允许字段：${key}`);
    }
    body[key] = input[key];
  }
  if (typeof src.change_reason === "string" && src.change_reason) {
    body.change_reason = src.change_reason;
  }
  return body;
}

//: Hero 版本动作请求体（同样 extra forbid；create/clone 不接受 hero_version_id）。
export function heroActionBody(action, fields) {
  const allowedByAction = {
    create_draft: ["version_name"],
    clone_draft: ["source_version_id", "version_name"],
    rename_draft: ["hero_version_id", "version_name"],
    set_binding: ["hero_version_id", "variant_id", "sha256"],
    remove_binding: ["hero_version_id", "variant_id"],
    promote: ["hero_version_id"],
    archive: ["hero_version_id"],
    delete_draft: ["hero_version_id"],
  };
  if (HERO_ACTIONS.indexOf(action) === -1) {
    throw new Error("未知主图版本动作");
  }
  const body = { action };
  const allowed = allowedByAction[action];
  const input = fields || {};
  for (const key of Object.keys(input)) {
    if (allowed.indexOf(key) === -1) {
      throw new Error(`主图版本动作不允许字段：${key}`);
    }
    body[key] = input[key];
  }
  for (const key of allowed) {
    if (body[key] === undefined) throw new Error(`缺少字段：${key}`);
  }
  return body;
}

//: 检查时间展示（本地时区，固定格式 YYYY-MM-DD HH:MM:SS）。
export function formatCheckTime(date) {
  const d = date instanceof Date ? date : new Date(Number(date) || 0);
  if (Number.isNaN(d.getTime())) return "—";
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} `
    + `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

//: 字节数展示（中文友好）。
export function fmtBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return "";
  if (n < 1024) return `${n} B`;
  const kb = n / 1024;
  return kb < 1024 ? `${Math.round(kb)} KB` : `${(kb / 1024).toFixed(1)} MB`;
}

//: 用新有序 sha 数组生成指定变体的详情图视图（乐观显示 / 回滚共用；入参为纯
//: media-workspace view，不含模块运行态）。元数据（filename 等）按 sha 建立映射后
//: 重组，保证乐观态 sha ↔ filename 对应，移动后不出现“新顺序配旧文件名”错位。
//: 导出供 Node 定向测试。
export function optimisticViewFor(view, variantId, shas) {
  const styles = (view && Array.isArray(view.styles) ? view.styles : [])
    .map((style) => {
      const variants = (Array.isArray(style.variants) ? style.variants : [])
        .map((v) => {
          if (v.variant_id !== variantId) return v;
          const metaBySha = new Map();
          for (const item of (Array.isArray(v.detail_media)
            ? v.detail_media : [])) {
            if (!item || typeof item !== "object") continue;
            if (typeof item.sha256 === "string" && !metaBySha.has(item.sha256)) {
              metaBySha.set(item.sha256, item);
            }
          }
          const detailMedia = shas.map((sha) => {
            const meta = metaBySha.get(sha);
            return { sha256: sha, filename: meta
              && typeof meta.filename === "string" ? meta.filename : null };
          });
          return { ...v, detail_media: detailMedia };
        });
      return { ...style, variants };
    });
  return { ...(view || {}), styles };
}

/* ---------------------------------------------------------------------------
 * 共享预览层接线（window.CommerceOpsMediaPreview；本模块不构造预览 DOM）
 * ------------------------------------------------------------------------- */

//: 读取共享预览层全局入口（缺失 / 非浏览器环境 → null，调用方安全降级）。
export function sharedPreviewApi() {
  if (typeof window === "undefined" || !window) return null;
  const api = window.CommerceOpsMediaPreview;
  if (api && typeof api.open === "function") return api;
  return null;
}

//: 打开共享预览层（唯一大图入口）。返回是否成功交给共享层；缺层 / 非法 sha → false。
export function openSharedPreview(productKey, sha256, meta) {
  const request = previewRequest(productKey, sha256, meta);
  if (!request) return false;
  const api = sharedPreviewApi();
  if (!api) return false;
  return api.open(request) === true;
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

async function apiFetch(path, { method = "GET", body, idempotency,
  isForm = false } = {}) {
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
    /* 非 JSON 正文不解析 */
  }
  if (!resp.ok || (payload && payload.error)) {
    const reason = errorReason(payload);
    if (method !== "GET" && payload && payload.error
        && payload.error.code === "forbidden"
        && reason && reason.indexOf("csrf") === 0) {
      window.location.reload();
      throw new Error("页面令牌已更新，正在刷新…");
    }
    throw new Error(apiErrorZh(payload));
  }
  return payload;
}

//: 统一校验 {data: ...} 形状；违约抛中文错误（不伪造成功）。
function requireData(payload, label) {
  if (!payload || typeof payload !== "object" || payload.error
      || !Object.prototype.hasOwnProperty.call(payload, "data")) {
    throw new Error(`${label}：${LOAD_FALLBACK_TEXT}`);
  }
  return payload.data;
}

function requireArray(payload, label) {
  const data = requireData(payload, label);
  if (!Array.isArray(data)) throw new Error(`${label}：${LOAD_FALLBACK_TEXT}`);
  return data;
}

function requireObject(payload, label) {
  const data = requireData(payload, label);
  if (!data || typeof data !== "object" || Array.isArray(data)) {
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
    else if (k === "style") node.style.cssText = v;
    else if (k === "disabled") node.disabled = v;
    else if (k === "hidden") node.hidden = v;
    else if (k === "checked") node.checked = v;
    else if (k.startsWith("aria-") || k.startsWith("data-")) {
      node.setAttribute(k, v);
    } else if (k === "src" || k === "alt" || k === "value" || k === "type"
      || k === "name" || k === "for" || k === "accept" || k === "role"
      || k === "tabindex" || k === "title") {
      node.setAttribute(k, v);
    } else if (k === "draggable") node.draggable = v;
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

function button(text, extraClass, onClick) {
  const b = el("button", {
    class: "md-btn " + (extraClass || ""), type: "button", text,
  });
  if (onClick) b.addEventListener("click", onClick);
  return b;
}

//: 低权重状态标签（草稿 / 可用 / 已归档等；状态不只靠颜色，含文本）。
function statusTag(label, statusToken, prefixClass) {
  return el("span", {
    class: `${prefixClass} is-${statusToken || "unknown"}`,
    text: label,
  });
}

/* ---------------------------------------------------------------------------
 * 页面状态与串行写队列
 * ------------------------------------------------------------------------- */

let state = null; // { key, section, view, gallery, hero, canWrite, selectedStyleId,
//                   selectedVariantId, selectedHeroId, galleryFilter }

let writeTail = Promise.resolve();
let busy = false;

function isBusy() { return busy; }

async function enqueueWrite(label, task) {
  const prev = writeTail;
  let done;
  writeTail = new Promise((resolve) => { done = resolve; });
  await prev;
  busy = true;
  paintBusy(true, label);
  try {
    return await task();
  } finally {
    busy = false;
    paintBusy(false, "");
    done();
  }
}

function liveStatus(text) {
  const node = document.getElementById("media-live-status");
  if (node) node.textContent = text;
}

function alertError(text) {
  const node = document.getElementById("media-alert");
  if (!node) return;
  node.textContent = text;
  node.hidden = false;
}

function clearAlert() {
  const node = document.getElementById("media-alert");
  if (node) node.hidden = true;
}

function paintBusy(on, label) {
  liveStatus(on ? `正在保存：${label} …` : "");
  const busies = document.querySelectorAll("[data-md-busy]");
  for (const node of busies) {
    node.textContent = on ? "正在保存…" : "";
  }
  // 详情图写控件（变体 chip / 卡片工具 / 无图添加入口）与“应用到全部启用中变体”
  // 按钮在保存期间禁用，写结束立即恢复（与写队列生命周期同步）。
  syncBusyControls();
}

/* ---------------------------------------------------------------------------
 * 数据加载与整体渲染
 * ------------------------------------------------------------------------- */

async function loadAll(key) {
  const [wsResp, galResp, heroResp] = await Promise.all([
    apiFetch(API.workspace(key)),
    apiFetch(API.gallery(key)),
    apiFetch(API.heroVersions(key)),
  ]);
  const view = requireObject(wsResp, "工作区数据");
  const gallery = requireArray(galResp, "素材库数据");
  const hero = requireArray(heroResp, "主图版本数据");
  return { view, gallery, hero };
}

function clearNode(node) {
  if (node) node.replaceChildren();
}

//: 选中款式（详情图先选款式）：保留仍存在的选择；否则取当前选中变体所属款式，
//: 再否则回退到第一个启用中款式（与服务端默认一致）。
function defaultStyleSelection(stateNow) {
  const actives = currentVariants(stateNow);
  const groups = activeStyleGroups(actives);
  if (groups.length === 0) {
    stateNow.selectedStyleId = null;
    return;
  }
  const want = stateNow.selectedStyleId;
  if (want && groups.some((g) => g.style_value === want)) return;
  const holder = actives.find((v) => v.variant_id === stateNow.selectedVariantId);
  const holderStyle = holder ? variantStyleValue(holder) : "";
  stateNow.selectedStyleId = holderStyle || groups[0].style_value;
}

//: 选中变体（当前编辑对象）：在当前款式内保留仍存在的选择，否则回退到该款式第一个
//: 启用中变体；款式无变体时（数据异常）才退回全量首个。
function defaultSelection(stateNow) {
  const actives = currentVariants(stateNow);
  const pool = variantsForStyle(actives, stateNow.selectedStyleId);
  const visible = pool.length > 0 ? pool : actives;
  if (visible.length === 0) {
    stateNow.selectedVariantId = null;
    return;
  }
  const want = stateNow.selectedVariantId;
  if (want && visible.some((v) => v.variant_id === want)) return;
  stateNow.selectedVariantId = visible[0].variant_id;
}

//: 选中版本：保留仍存在的选择，否则按默认规则（最近可用 READY，其次最近更新时间）。
function defaultHeroSelection(stateNow) {
  const list = Array.isArray(stateNow.hero) ? stateNow.hero : [];
  const want = stateNow.selectedHeroId;
  if (want && list.some((h) => h && h.hero_version_id === want)) return;
  stateNow.selectedHeroId = pickDefaultHeroVersion(list);
}

async function refreshAll({ label = "" } = {}) {
  const loaded = await loadAll(state.key);
  state.view = loaded.view;
  state.gallery = loaded.gallery;
  state.hero = loaded.hero;
  defaultStyleSelection(state);
  defaultSelection(state);
  defaultHeroSelection(state);
  renderAll();
}

function renderAll() {
  renderIdentity();
  renderGalleryPanel();
  renderDetailPanel();
  renderHeroPanel();
  renderDiagnostics();
}

/* ---------------------------------------------------------------------------
 * 身份头（商品摘要 / 封面 / 统计；与商品详情 / 库存页同一层级）
 * ------------------------------------------------------------------------- */

//: 身份头加载结束：清除 #product-identity 的 aria-busy。成功路径内容已由 renderIdentity
//: 填充真实数据；失败路径只留错误事实（不伪装就绪）。两种情况下都不再处于“忙”态。
function endIdentityBusy() {
  const identity = document.getElementById("product-identity");
  if (identity) identity.removeAttribute("aria-busy");
}

function setCellTexts(host, selector, values) {
  if (!host) return;
  const cells = host.querySelectorAll(selector);
  values.forEach((value, i) => {
    const cell = cells[i];
    if (cell) cell.textContent = value == null ? "—" : String(value);
  });
}

function renderIdentity() {
  const view = state.view || {};
  const nameNode = document.getElementById("product-name");
  if (nameNode) nameNode.textContent = view.product_name || "（未命名商品）";
  const keyNode = document.getElementById("product-key");
  if (keyNode) keyNode.textContent = state.key || view.product_key || "";
  // 身份层级与商品详情 / 库存页一致：状态 / 类型 / 当前 Revision 各占一格。
  const revision = view.revision_id
    ? `#${view.revision_number != null ? view.revision_number : "—"}`
      + ` · ${view.revision_id}`
    : "—";
  setCellTexts(document.getElementById("product-meta"), "dd", [
    productStatusZh(view.product_status),
    view.product_type_key || "未分类",
    revision,
  ]);
  setCellTexts(document.getElementById("product-stats"), ".stat-value", [
    view.style_count != null ? view.style_count : "—",
    view.variant_count != null ? view.variant_count : "—",
    view.active_variant_count != null ? view.active_variant_count : "—",
    state.gallery.length,
  ]);
  renderCover();
  endIdentityBusy();
  liveStatus("已载入");
}

function renderCover() {
  const coverEl = document.getElementById("product-cover");
  if (!coverEl) return;
  const cover = coverPick({ view: state.view, versions: state.hero });
  clearNode(coverEl);
  coverEl.append(el("span", { class: "cover-title", text: "识别封面" }));
  if (!cover.sha256) {
    coverEl.append(el("span", { class: "cover-state",
      text: cover.placeholder || "暂无可用主图" }));
    return;
  }
  const img = el("img", {
    class: "cover-img", alt: cover.label || "后台识别封面缩略图",
    draggable: false,
  });
  img.src = mediaUrls(state.key, cover.sha256).read;
  img.addEventListener("error", () => {
    clearNode(coverEl);
    coverEl.append(el("span", { class: "cover-title", text: "识别封面" }));
    coverEl.append(el("span", { class: "cover-state", text: "封面暂不可用" }));
  });
  coverEl.append(img);
}

/* ---------------------------------------------------------------------------
 * 素材库（只读浏览 + 用途筛选 + 共享预览）
 * ------------------------------------------------------------------------- */

function thumbnailImg(key, sha256, altText, sizePx) {
  const img = el("img", {
    alt: altText || "图片", draggable: false,
    class: "md-thumb",
    style: `--md-thumb:${sizePx}px;`,
  });
  img.src = mediaUrls(key, sha256).read;
  img.addEventListener("error", () => {
    img.replaceWith(el("span", {
      class: "md-img-missing", text: "图片缺失",
      style: `--md-thumb:${sizePx}px;`,
    }));
  });
  return img;
}

function galleryItemMeta(asset) {
  const meta = [];
  if (asset.basename) meta.push(asset.basename);
  if (asset.width != null && asset.height != null) {
    meta.push(`${asset.width} × ${asset.height}`);
  }
  if (asset.byte_size != null) meta.push(fmtBytes(asset.byte_size));
  return meta.join(" · ");
}

//: 共享预览入口（素材库 / 详情图 / 主图绑定共用）。共享层缺失时回退到内联查看器，
//: 保证只读浏览能力不因脚本缺失而中断。
function openPreviewFor(sha256, meta, fallback) {
  if (openSharedPreview(state.key, sha256, meta)) return;
  if (typeof fallback === "function") fallback();
}

function renderGalleryViewer(asset) {
  const viewer = document.getElementById("gallery-viewer");
  if (!viewer) return;
  clearNode(viewer);
  viewer.append(el("h3", { class: "block-title", text: "大图查看器" }));
  const img = el("img", {
    class: "md-viewer-img", alt: asset.basename || "图片", draggable: false,
  });
  img.src = mediaUrls(state.key, asset.sha256).read;
  viewer.append(img);
  viewer.append(el("p", { class: "md-viewer-meta",
    text: galleryItemMeta(asset) }));
}

function renderGalleryPanel() {
  const panel = document.getElementById("panel-gallery");
  const summary = document.getElementById("gallery-summary");
  const filters = document.getElementById("gallery-filters");
  const grid = document.getElementById("gallery-grid");
  if (!panel) return;
  const assets = state.gallery;
  const used = usedShas(state.view, state.hero);
  const filter = state.galleryFilter || "all";
  const visible = galleryFilter(assets, used, filter);
  const usedCount = assets.filter((a) => used.indexOf(a.sha256) !== -1).length;
  if (summary) {
    summary.textContent = `素材库共 ${assets.length} 张图片`
      + `（已使用 ${usedCount} / 未使用 ${assets.length - usedCount}）`;
  }
  if (filters && !filters.querySelector("select")) {
    const select = el("select", {
      class: "md-filter", "aria-label": "素材用途筛选",
    }, [
      el("option", { value: "all", text: "全部图片" }),
      el("option", { value: "used", text: "仅已使用" }),
      el("option", { value: "unused", text: "仅未使用" }),
    ]);
    select.value = filter;
    select.addEventListener("change", () => {
      state.galleryFilter = select.value;
      renderGalleryPanel();
    });
    filters.append(select);
  }
  if (!grid) return;
  clearNode(grid);
  if (visible.length === 0) {
    grid.append(el("p", { class: "md-empty",
      text: assets.length === 0 ? "素材库为空" : "没有符合筛选的图片" }));
    return;
  }
  for (const asset of visible) {
    if (!asset || typeof asset !== "object" || !isSha256(asset.sha256)) continue;
    const item = el("figure", { class: "md-gallery-item",
      "data-sha": asset.sha256 });
    const usedMark = used.indexOf(asset.sha256) !== -1 ? "已使用" : "未使用";
    const openBtn = el("button", {
      type: "button", class: "md-gallery-thumb",
      "aria-label": `预览大图：${asset.basename || ""}`,
    }, [thumbnailImg(state.key, asset.sha256, asset.basename, 96)]);
    openBtn.addEventListener("click", () => {
      openPreviewFor(asset.sha256, {
        alt: asset.basename || "素材库图片",
        title: asset.basename || "素材库图片",
        filename: asset.basename || "",
      }, () => renderGalleryViewer(asset));
    });
    item.append(openBtn);
    item.append(el("figcaption", {
      class: "md-gallery-meta",
      text: `${usedMark} · ${asset.sha256.slice(0, 10)}…`,
    }));
    grid.append(item);
  }
}

/* ---------------------------------------------------------------------------
 * 详情图区（先选款式 → 再选变体 → 只维护当前选中变体的有序详情图）
 * ------------------------------------------------------------------------- */

function currentVariants(stateNow) {
  return activeVariantsOf(stateNow.view);
}

//: 当前选中变体（只在当前款式内查找；该款式无可选变体时才退回全量首个）。
function currentVariant(stateNow) {
  const actives = currentVariants(stateNow);
  const pool = variantsForStyle(actives, stateNow.selectedStyleId);
  const visible = pool.length > 0 ? pool : actives;
  return visible.find((v) => v.variant_id === stateNow.selectedVariantId)
    || visible[0] || null;
}

function currentDetailShas(stateNow) {
  const v = currentVariant(stateNow);
  return v ? v.shas.slice() : [];
}

//: 款式选择器状态同步：载入成功且存在启用中款式 → 移除 disabled 与 aria-busy，选项
//: 只来自当前启用中款式（无“全部款式”通配，必须先落到具体款式）；无启用中款式 →
//: 保持 disabled（不可写）并给出明确空态文案，同时结束加载标记。选项每次按最新数据
//: 重建（刷新后不残留旧款式），change 监听只绑定一次。
function syncStyleSelect(select, actives) {
  // 载入标记结束：选择器不再处于“忙”态（成功或空态都移除，避免永久 loading）。
  select.removeAttribute("aria-busy");
  const groups = activeStyleGroups(actives);
  if (groups.length === 0) {
    select.disabled = true;
    select.replaceChildren(el("option", { value: "", text: "无启用中款式或变体" }));
    select.value = "";
    return;
  }
  select.disabled = false;
  select.replaceChildren();
  for (const group of groups) {
    select.append(el("option", {
      value: group.style_value,
      text: `${group.style_name}（${group.count} 个启用中变体）`,
    }));
  }
  select.value = state.selectedStyleId || "";
  if (!select.dataset.mdBound) {
    select.dataset.mdBound = "1";
    select.addEventListener("change", () => {
      const next = select.value || "";
      state.selectedStyleId = next;
      // 换款式即换编辑上下文：当前变体回退到该款式第一个启用中变体。
      const first = variantsForStyle(currentVariants(state), next)[0];
      state.selectedVariantId = first ? first.variant_id : null;
      renderDetailPanel();
    });
  }
}

//: 详情“编辑操作”区的动态状态宿主。宿主与页面壳固定的 #detail-add-input /
//: #detail-apply-all 容器长期保留；每次只重建宿主子内容，避免重复渲染叠加内容。
function editStatusHost(actions) {
  let host = actions.querySelector(".md-edit-status");
  if (host) return host;
  host = el("div", { class: "md-edit-status" });
  const h3 = actions.querySelector("h3");
  if (h3 && h3.nextSibling) {
    actions.insertBefore(host, h3.nextSibling);
  } else {
    actions.prepend(host);
  }
  return host;
}

//: 编辑操作区渲染：绝不因清空 / 重渲染 #detail-actions 而永久移除 #detail-add-input /
//: #detail-apply-all。编辑角色重渲染仍见同一组（各自只构建一次的）写控件；Viewer /
//: 空态不出现写控件，只给明确的只读文案。
function renderDetailActions(actions, variant, actives) {
  if (!actions) return;
  const addHost = document.getElementById("detail-add-input");
  const applyHost = document.getElementById("detail-apply-all");
  const host = editStatusHost(actions);
  clearNode(host);
  const editor = !!state.canWrite && actives.length > 0 && !!variant;
  if (!editor) {
    // 非编辑角色 / 无启用中变体：隐藏写控件，不把它们当作授权；只给只读文案。
    if (addHost) addHost.hidden = true;
    if (applyHost) applyHost.hidden = true;
    host.append(el("p", { class: "md-actions-line",
      text: !state.canWrite
        ? "当前为只读视图：可预览与查看详情图，不能修改。"
        : "没有可选的启用中变体，暂不能编辑详情图。" }));
    return;
  }
  if (addHost) {
    addHost.hidden = false;
    bindAddInput(); // 内部 mdBound 守卫：控件只填充一次，重复渲染不重复创建
  }
  if (applyHost) {
    applyHost.hidden = false;
    ensureApplyAllButton();
  }
  host.append(el("p", { class: "md-actions-line",
    text: `当前变体：${variant.label} · ${variant.shas.length} 张详情图`
      + `（款式：${variant.style_name || "（未命名款式）"}）` }));
  // 即使当前变体没有详情图也显示并展开素材库选择器，空态可直接复用已有素材。
  host.append(renderDetailGalleryPicker(variant));
  host.append(el("p", { class: "md-actions-hint",
    text: "先选款式再选变体，本页只维护当前变体的有序详情图。"
      + "拖动缩略图或卡片顶部 ⋮⋮ 手柄可调整顺序；每张图提供上移、下移、替换与移除。"
      + "保存期间请勿再次操作。" }));
  host.append(el("span", { "data-md-busy": "1", class: "md-busy" }));
  syncBusyControls();
}

//: 从本商品素材库复用已有 SHA，避免 VLM 误配后再次上传同一图片。
export function detailGalleryChoices(gallery, variant) {
  const current = variant && Array.isArray(variant.shas) ? variant.shas : [];
  return (Array.isArray(gallery) ? gallery : []).filter((asset) =>
    asset && isSha256(asset.sha256) && current.indexOf(asset.sha256) === -1);
}

export function detailGalleryPickerOpen(variant) {
  return !!variant && Array.isArray(variant.shas) && variant.shas.length === 0;
}

function renderDetailGalleryPicker(variant) {
  const picker = el("details", {
    class: "md-detail-gallery-picker",
    open: detailGalleryPickerOpen(variant),
  });
  picker.append(el("summary", { text: "从素材库选择已有图片" }));
  const choices = el("div", { class: "md-detail-gallery-choices" });
  let count = 0;
  for (const asset of detailGalleryChoices(state.gallery, variant)) {
    count += 1;
    const choice = el("button", {
      type: "button", class: "md-detail-gallery-choice",
      "aria-label": `将素材库图片添加到${variant.label}`,
      disabled: isBusy(),
    }, [thumbnailImg(state.key, asset.sha256, asset.basename || "素材库图片", 56),
      el("span", { class: "md-detail-gallery-choice-name",
        text: asset.basename || asset.sha256.slice(0, 10) + "…" })]);
    choice.addEventListener("click", () => {
      addExistingDetailImage(variant, asset.sha256).catch(() => { /* 错误已提示 */ });
    });
    choices.append(choice);
  }
  picker.append(choices);
  if (count === 0) {
    picker.append(el("p", { class: "md-empty", text: "素材库中没有可添加到当前变体的图片。" }));
  }
  return picker;
}

function renderDetailPanel() {
  const panel = document.getElementById("panel-detail");
  if (!panel) return;
  const styleSelect = document.getElementById("detail-style-select");
  const variantList = document.getElementById("detail-variant-list");
  const actions = document.getElementById("detail-actions");
  const listEl = document.getElementById("detail-list");
  const actives = currentVariants(state);
  const variant = currentVariant(state);

  if (styleSelect) syncStyleSelect(styleSelect, actives);
  renderVariantChips(variantList, actives, variant);
  renderDetailActions(actions, variant, actives);
  renderCurrentVariantWorkspace(listEl, variant, actives.length);
}

//: 变体选择器：只展示当前选中款式下的启用中变体；chip 用 aria-pressed 表达当前态，
//: 点击只切换当前编辑上下文（不改款式、不写数据）；写入期间禁用，避免写错对象。
function renderVariantChips(variantList, actives, variant) {
  if (!variantList) return;
  clearNode(variantList);
  variantList.append(el("p", { class: "field-label", text: "变体" }));
  if (actives.length === 0) {
    variantList.append(el("p", { class: "md-empty",
      text: "没有启用中款式与变体：详情图为只读空态。" }));
    return;
  }
  const styleVariants = variantsForStyle(actives, state.selectedStyleId);
  if (styleVariants.length === 0) {
    variantList.append(el("p", { class: "md-empty",
      text: "该款式下没有启用中变体。" }));
    return;
  }
  const chipRow = el("div", { class: "md-variant-chips" });
  for (const v of styleVariants) {
    const selected = !!variant && v.variant_id === variant.variant_id;
    const chip = button("", "md-variant-chip" + (selected ? " is-selected" : ""), () => {
        if (isBusy()) {
          alertError("上一操作仍在保存，请稍候再试");
          return;
        }
        state.selectedVariantId = v.variant_id;
        renderDetailPanel();
      });
    chip.setAttribute("aria-pressed", selected ? "true" : "false");
    chip.setAttribute("aria-label",
      `${selected ? "当前变体：" : "切换到变体："}${v.label}`
      + `（${v.shas.length} 张详情图）`);
    chip.disabled = isBusy();
    const heroSha = latestReadyHeroSha(state.hero, v.variant_id);
    chip.append(heroSha
      ? thumbnailImg(state.key, heroSha, `${v.label} 最新可用版本主图`, 40)
      : el("span", { class: "md-variant-chip-empty", text: "无主图" }));
    chip.append(el("span", { class: "md-variant-chip-copy" }, [
      el("strong", { text: v.short_label || v.label }),
      el("small", { text: `${v.shas.length} 张详情图` }),
    ]));
    chipRow.append(chip);
  }
  variantList.append(chipRow);
}

//: 当前变体工作区：只渲染当前选中变体的有序缩略图条；无图时在同一位置给出添加入口。
function renderCurrentVariantWorkspace(listEl, variant, activeCount) {
  if (!listEl) return;
  clearNode(listEl);
  listEl.append(el("h3", { class: "block-title", text: "当前变体详情图" }));
  if (!variant) {
    listEl.append(el("p", { class: "md-empty", text: activeCount === 0
      ? "没有启用中变体，暂无详情图可显示。"
      : "请先选择款式与变体，再维护其详情图。" }));
    return;
  }
  const head = el("header", { class: "md-current-head" });
  const heroSha = latestReadyHeroSha(state.hero, variant.variant_id);
  head.append(heroSha
    ? thumbnailImg(state.key, heroSha, `${variant.label} 最新可用版本主图`, 64)
    : el("span", { class: "md-current-hero-empty", text: "暂无主图" }));
  head.append(el("h4", { class: "md-current-name", text: variant.label }));
  head.append(statusTag(itemStatusZh("active"), "active", "md-status-chip"));
  const bits = [];
  if (variant.internal_sku) bits.push(`SKU ${variant.internal_sku}`);
  bits.push(`${variant.shas.length} 张详情图`);
  bits.push(`款式：${variant.style_name || "（未命名款式）"}`);
  bits.push(heroSha ? "主图：最新可用版本" : "主图：未绑定");
  head.append(el("span", { class: "md-current-meta muted",
    text: bits.join(" · ") }));
  listEl.append(head);

  const strip = el("div", { class: "md-strip", "data-variant": variant.variant_id,
    "aria-label": `${variant.label} 详情图缩略图条` });
  if (variant.shas.length === 0) {
    strip.append(el("p", { class: "md-empty", text: state.canWrite
      ? "该变体暂无详情图，可在同一位置直接添加第一张。"
      : "该变体暂无详情图。" }));
  } else {
    for (let i = 0; i < variant.shas.length; i += 1) {
      strip.append(renderMediaCard(variant, i, strip));
    }
  }
  // 空态与非空列表都在同一位置提供添加入口（旧版交互：卡片末尾的“添加图片”卡）。
  if (state.canWrite) strip.append(stripAddControl(variant));
  if (variant.shas.length > 0) {
    strip.append(el("span", { class: "md-drop-marker", hidden: true }));
  }
  listEl.append(strip);
  // workspace 重绘会新建卡片工具 / 写控件，写入中重绘后必须再次同步 busy 禁用态
  // （在 listEl 追加完成之后调用，保证新建控件立即进入正确的禁用态）。
  syncBusyControls();
}

//: 当前变体缩略图条的同位置添加入口（空态与非空列表共用）：选文件后立即上传并追加到
//: 当前变体有序列表末尾。
function stripAddControl(variant) {
  const input = el("input", {
    type: "file", accept: "image/jpeg,image/png,image/webp",
    class: "md-file-input", "aria-label": "为当前变体添加详情图", tabindex: "-1",
  });
  const btn = el("button", {
    type: "button", class: "md-file-trigger md-add-tile", text: "添加图片",
    "aria-label": "选择文件为当前变体添加详情图（选后立即上传追加）",
    disabled: isBusy(),
  });
  btn.addEventListener("click", () => {
    if (isBusy()) {
      alertError("上一操作仍在保存，请稍候再试");
      return;
    }
    input.click();
  });
  input.addEventListener("change", () => {
    if (!input.files || input.files.length === 0) return;
    const file = input.files[0];
    input.value = "";
    const target = currentVariant(state);
    if (!target || target.variant_id !== variant.variant_id) return;
    addDetailImage(target, file).catch(() => { /* 错误已提示 */ });
  });
  const wrap = el("span", { class: "md-file-trigger-wrap md-add-tile-wrap" });
  wrap.append(btn, input);
  return wrap;
}

function renderMediaCard(variant, index, strip) {
  const sha = variant.shas[index];
  const media = variant.detail_media[index];
  const filename = media && typeof media.filename === "string"
    ? media.filename : null;
  const card = el("article", {
    class: "md-media-card", "data-index": String(index), "data-sha": sha,
  });
  // 顶部：⋮⋮ 拖拽手柄 + 序号
  const head = el("div", { class: "md-card-head" });
  head.append(el("span", {
    class: "md-grip", text: "⋮⋮", "aria-hidden": "true",
  }));
  head.append(el("span", { class: "md-idx", text: `#${index + 1}` }));
  card.append(head);
  const body = el("div", { class: "md-card-body", "aria-label": "拖动排序" });
  body.append(thumbnailImg(state.key, sha, filename, 104));
  card.append(body);
  const foot = el("div", { class: "md-card-foot" });
  foot.append(el("div", { class: "md-filename",
    text: filename || sha.slice(0, 12) + "…" }));
  foot.append(el("div", { class: "md-short-sha", text: sha.slice(0, 8) + "…" }));
  card.append(foot);

  const tools = el("div", { class: "md-card-tools" });
  const previewBtn = el("button", {
    type: "button", class: "md-card-tool md-preview-btn", text: "预览",
    "aria-label": `预览第 ${index + 1} 张详情图`,
  });
  previewBtn.addEventListener("click", () => {
    openPreviewFor(sha, {
      alt: filename || "详情图",
      title: filename || `详情图 #${index + 1}`,
      filename: filename || "",
    }, () => renderGalleryViewer({ sha256: sha, basename: filename }));
  });
  tools.append(previewBtn);
  if (state.canWrite) {
    tools.append(moveToolButton(variant, index, sha, "上移", "up"));
    tools.append(moveToolButton(variant, index, sha, "下移", "down"));
    tools.append(replaceToolButton(variant, index, sha));
    tools.append(removeToolButton(variant, index, sha));
  }
  card.append(tools);
  bindCardDrag(card, head, body, variant, index, sha, strip);
  return card;
}

//: 上移 / 下移（既有 move 动作，按索引；首尾边界不可点）。
function moveToolButton(variant, index, sha, label, direction) {
  const target = shiftIndex(index, direction, variant.shas.length);
  const btn = el("button", {
    type: "button", class: "md-card-tool md-move-btn",
    text: label, disabled: target == null,
    "data-md-boundary": target == null ? "1" : null,
    "aria-label": `${label}第 ${index + 1} 张详情图`,
  });
  btn.addEventListener("click", () => {
    if (isBusy()) {
      alertError("上一操作仍在保存，请稍候再试");
      return;
    }
    if (target == null) return;
    moveDetailImage(variant, index, sha, target)
      .catch(() => { /* 错误已提示 */ });
  });
  return btn;
}

//: 移除（按索引 set_ordered 重写有序数组；重复 SHA 也能精确删除指定位置）。
function removeToolButton(variant, index, sha) {
  const btn = el("button", {
    type: "button", class: "md-card-tool md-remove-btn", text: "移除",
    "aria-label": `从该变体移除第 ${index + 1} 张详情图`,
  });
  btn.addEventListener("click", () => {
    if (isBusy()) {
      alertError("上一操作仍在保存，请稍候再试");
      return;
    }
    if (!window.confirm("确定从该变体移除这张详情图？素材仍保留在素材库。")) {
      return;
    }
    removeDetailImage(variant, index, sha).catch(() => { /* 错误已提示 */ });
  });
  return btn;
}

//: 替换（文件触发按钮 + 隐藏 input；input 不嵌套在按钮 / label 内）。
function replaceToolButton(variant, index, sha) {
  const input = el("input", {
    type: "file", accept: "image/jpeg,image/png,image/webp",
    class: "md-file-input", "aria-label": `替换第 ${index + 1} 张详情图`,
    tabindex: "-1",
  });
  const btn = el("button", {
    type: "button", class: "md-file-trigger md-card-tool md-replace-btn",
    text: "替换",
    "aria-label": `选择新文件替换第 ${index + 1} 张详情图（选后立即生效）`,
  });
  btn.addEventListener("click", () => {
    if (isBusy()) {
      alertError("上一操作仍在保存，请稍候再试");
      return;
    }
    input.click();
  });
  input.addEventListener("change", () => {
    if (!input.files || input.files.length === 0) return;
    const file = input.files[0];
    input.value = "";
    replaceDetailImage(variant, index, sha, file)
      .catch(() => { /* 错误已提示 */ });
  });
  const wrap = el("span", { class: "md-file-trigger-wrap" });
  wrap.append(btn, input);
  return wrap;
}

/* ---------------------------------------------------------------------------
 * Pointer Events 拖拽（图片本体与顶部手柄；4px 阈值；捕获目标处理 up/cancel）
 * ------------------------------------------------------------------------- */

let drag = null;

//: 指定缩略图条内的卡片几何（真实 DOM 调用；Node 测试注入等价 rects）。
function detailCardRects(strip) {
  const host = strip || document.querySelector(".md-strip");
  if (!host) return null;
  const cards = Array.from(host.querySelectorAll(".md-media-card"));
  if (cards.length === 0) return null;
  return cards.map((c) => c.getBoundingClientRect());
}

//: 阈值触发（激活即用触发 pointer 事件算落点）：位移达标时把该事件坐标交给落点
//: 计算并置 ``lastK``，保证“大位移后立即松手”也能提交；未达阈值或无法定落点则
//: 返回原会话（不激活、不写）。Node 可确定性测试（快速松手回归）。
export function activateDragOnMove(session, clientX, clientY, cardRects,
  threshold = DRAG_THRESHOLD_PX) {
  if (!session || session.active || !session.card) return session;
  if (!dragReached(clientX - session.startX, clientY - session.startY,
    threshold)) {
    return session;
  }
  const k = dropIndexAtPointer(clientX, cardRects, session.fromIndex);
  if (k == null) return session; // 无法确定落点：保持未激活（不写）
  return Object.assign({}, session, { active: true, lastK: k });
}

//: 松手结算：只有激活、落点明确且真实换位才返回待写 move（短拖 / 原位不写）。
export function settleDrag(session) {
  if (!session || !session.active) return null;
  if (session.lastK == null) return null;
  if (moveNoop(session.fromIndex, session.lastK)) return null;
  return { fromIndex: session.fromIndex, toIndex: session.lastK };
}

function bindCardDrag(card, head, body, variant, index, sha, strip) {
  const onPointerDown = (e) => {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    if (isBusy()) {
      alertError("上一操作仍在保存，请稍候再试");
      return;
    }
    if (e.target.closest(".md-file-input, .md-file-trigger")) return;
    if (e.target.closest(".md-card-tool")) return;
    const startX = e.clientX;
    const startY = e.clientY;
    const session = {
      pointerId: e.pointerId,
      card, index, strip,
      sha,
      startX, startY,
      active: false,
      fromIndex: index,
    };
    drag = session;
    card.classList.add("md-drag-source");
    const onWindowMove = (ev) => {
      if (!drag || drag !== session || drag.active) return;
      const next = activateDragOnMove(drag, ev.clientX, ev.clientY,
        detailCardRects(drag.strip));
      if (next === drag) return; // 未达阈值 / 无法定落点
      drag = next; // 触发事件已算出 lastK：激活即展示落点，快速松手可提交
      activateDragCapture(drag, commitMove);
    };
    // 未激活（短拖 / 取消）时的结束处理；激活后由捕获目标处理 up/cancel。
    const onWindowUp = () => {
      if (drag === session && !drag.active) finishDrag(false);
    };
    window.addEventListener("pointermove", onWindowMove);
    window.addEventListener("pointerup", onWindowUp);
    window.addEventListener("pointercancel", onWindowUp);
    session._cleanup = () => {
      window.removeEventListener("pointermove", onWindowMove);
      window.removeEventListener("pointerup", onWindowUp);
      window.removeEventListener("pointercancel", onWindowUp);
    };
  };
  const onPointerUp = (e) => {
    if (!drag || drag.pointerId !== e.pointerId || !drag.active) return;
    finishDrag(true);
  };
  const onPointerCancel = (e) => {
    if (!drag || drag.pointerId !== e.pointerId || !drag.active) return;
    finishDrag(false);
  };
  head.addEventListener("pointerdown", onPointerDown);
  body.addEventListener("pointerdown", onPointerDown);
  card.addEventListener("pointerup", onPointerUp);
  card.addEventListener("pointercancel", onPointerCancel);
  card.addEventListener("lostpointercapture", () => {
    if (drag && drag.active) finishDrag(false);
  });
  const commitMove = (fromIndex, shaHint, targetIndex) => {
    return moveDetailImage(variant, fromIndex, shaHint, targetIndex);
  };
}

function activateDragCapture(session, commitMove) {
  const strip = session.strip || document.querySelector(".md-strip");
  if (!strip) {
    finishDrag(false);
    return;
  }
  const card = session.card;
  try {
    card.setPointerCapture(session.pointerId);
  } catch {
    /* 捕获失败：不进入拖拽，安全结束 */
    finishDrag(false);
    return;
  }
  if (session._cleanup) session._cleanup(); // 激活后不再依赖 window 冒泡监听
  const marker = strip.querySelector(".md-drop-marker");
  session.marker = marker;
  card.classList.add("md-dragging");
  const place = (k) => {
    if (!marker) return;
    const cs = Array.from(strip.querySelectorAll(".md-media-card"));
    if (k === session.fromIndex || cs.length === 0) {
      marker.hidden = true;
      return;
    }
    const pos = k < session.fromIndex ? k : k + 1;
    if (pos <= 0) strip.insertBefore(marker, cs[0]);
    else if (pos >= cs.length) strip.append(marker);
    else strip.insertBefore(marker, cs[pos]);
    marker.hidden = false;
  };
  session.place = place;
  session.commit = commitMove;
  const onCardMove = (ev) => {
    if (!drag || drag !== session || !drag.active) return;
    if (ev.pointerId !== session.pointerId) return;
    const rects = detailCardRects(session.strip);
    if (!rects) return;
    const k = dropIndexAtPointer(ev.clientX, rects, session.fromIndex);
    if (k == null) return;
    if (session.lastK !== k) {
      session.lastK = k;
      session.place(k);
    }
  };
  session._cardMove = onCardMove;
  card.addEventListener("pointermove", onCardMove);
  // 激活事件已算好落点（activateDragOnMove 置 lastK）：立即展示，等待松手。
  if (session.lastK != null) session.place(session.lastK);
}

function finishDrag(write) {
  const session = drag;
  if (!session) return;
  drag = null;
  session.card.classList.remove("md-drag-source", "md-dragging");
  if (session.marker) session.marker.hidden = true;
  if (session._cardMove) {
    session.card.removeEventListener("pointermove", session._cardMove);
  }
  if (session._cleanup) session._cleanup();
  try {
    if (session.card.hasPointerCapture(session.pointerId)) {
      session.card.releasePointerCapture(session.pointerId);
    }
  } catch {
    /* 释放失败忽略 */
  }
  if (!write) return;
  const move = settleDrag(session);
  if (!move) return; // 短拖 / 无落点 / 落回原位：不写
  session.commit(move.fromIndex, session.sha, move.toIndex).catch(() => {
    /* 错误已提示并回滚 */
  });
}

/* ---------------------------------------------------------------------------
 * 详情图写动作（全部走既有动作合同）
 * ------------------------------------------------------------------------- */

function sourceRevision(stateNow) {
  const view = stateNow.view;
  return {
    revision_id: view.revision_id,
    revision_number: view.revision_number,
  };
}

async function postDetailAction(action, fields) {
  const body = detailActionBody(action, sourceRevision(state), fields);
  const payload = await apiFetch(API.detailActions(state.key), {
    method: "POST", body: JSON.stringify(body),
  });
  return requireData(payload, "保存结果");
}

function phaseError(phaseText, err) {
  return new Error(`${phaseText}${err && err.message ? err.message
    : "操作未完成，请稍后重试"}`);
}

async function uploadGalleryFile(file) {
  const fd = new FormData();
  fd.append("file", file);
  const payload = await apiFetch(API.gallery(state.key), {
    method: "POST", body: fd, isForm: true,
  });
  const data = requireData(payload, "上传结果");
  if (!data || typeof data !== "object" || !isSha256(data.sha256)) {
    throw new Error("上传成功但未返回图片标识，请刷新后重试");
  }
  return data.sha256;
}

//: 按索引校验当前有序列表（重复 SHA 下索引才是唯一位置标识）。
//: 模型状态可能已被乐观更新：一律以执行时的最新有序列表为准。
function verifyIndex(variant, index, shaHint) {
  const current = currentDetailShas(state);
  if (!Number.isInteger(index) || index < 0 || index >= current.length) {
    throw new Error("图片顺序已变化，请刷新后重试");
  }
  if (typeof shaHint === "string" && shaHint && current[index] !== shaHint) {
    throw new Error("图片顺序已变化，请刷新后重试");
  }
  return current;
}

//: 选中指定变体（详情图写操作的作用对象；不改变任何业务默认语义）。
function selectVariant(variant) {
  if (variant && state.selectedVariantId !== variant.variant_id) {
    state.selectedVariantId = variant.variant_id;
  }
}

//: 移动（上移 / 下移 / 拖拽共用）：按索引发既有 move 动作 + 乐观显示 + 失败回滚。
async function moveDetailImage(variant, fromIndexHint, shaHint, toIndexHint) {
  selectVariant(variant);
  return enqueueWrite("调整详情图顺序", async () => {
    const current = verifyIndex(variant, fromIndexHint, shaHint);
    const toIndex = Math.min(Math.max(0, Number(toIndexHint) || 0),
      current.length - 1);
    if (moveNoop(fromIndexHint, toIndex)) return; // 快速松手 / 实际无换位：不写
    const snapshot = current.slice();
    const optimistic = arrayMove(current, fromIndexHint, toIndex);
    state.view = optimisticViewFor(state.view, variant.variant_id, optimistic);
    renderDetailPanel();
    try {
      await postDetailAction("move", {
        variant_id: variant.variant_id,
        from_index: fromIndexHint,
        to_index: toIndex,
      });
    } catch (err) {
      // 仅动作失败才完整回滚到原快照；回滚后与最新服务端状态一致。
      state.view = optimisticViewFor(state.view, variant.variant_id, snapshot);
      renderDetailPanel();
      alertError(`调整详情图顺序失败：${err.message}`);
      throw err;
    }
    try {
      await refreshAll(); // 成功 → 重新加载最新 workspace Revision
    } catch (err) {
      alertError(`排序已保存，但刷新失败：${err.message}（请刷新页面核对）`);
    }
  });
}

//: 移除：按索引重写有序数组（重复 SHA 只删除该位置），不新增删除 API。
async function removeDetailImage(variant, index, sha) {
  selectVariant(variant);
  await enqueueWrite("移除详情图", async () => {
    const current = verifyIndex(variant, index, sha);
    const ordered = shasWithoutIndex(current, index);
    if (ordered.length === current.length) {
      throw new Error("要移除的图片已不在当前列表中，请刷新后重试");
    }
    try {
      await postDetailAction("set_ordered", {
        variant_id: variant.variant_id,
        sha256s: ordered,
      });
    } catch (err) {
      alertError(`移除详情图失败：${err.message}`);
      throw err;
    }
    try {
      await refreshAll();
    } catch (err) {
      alertError(`移除已保存，但刷新失败：${err.message}`);
      throw err;
    }
  });
}

//: 替换：单次交互（选文件即替换）；按索引定位（重复 SHA 也能替换指定位置）。
//: 上传成功但 replace 失败 → 保留原列表并分阶段提示。
async function replaceDetailImage(variant, index, shaHint, file) {
  await enqueueWrite("替换详情图", async () => {
    let sha;
    try {
      sha = await uploadGalleryFile(file);
    } catch (err) {
      alertError(phaseError("图片上传失败：", err).message);
      throw err;
    }
    selectVariant(variant);
    let targetIndex;
    try {
      verifyIndex(variant, index, shaHint);
      targetIndex = index;
    } catch (err) {
      alertError("要替换的图片已不在当前列表中，请刷新后重试");
      throw err;
    }
    try {
      await postDetailAction("replace_at", {
        variant_id: variant.variant_id,
        index: targetIndex,
        sha256: sha,
      });
    } catch (err) {
      alertError(phaseError("图片已上传至素材库，但替换详情图失败：", err).message);
      throw err;
    }
    try {
      await refreshAll();
    } catch (err) {
      alertError(`替换已保存，但刷新失败：${err.message}`);
      throw err;
    }
  });
}

//: 添加：上传后以 set_ordered 追加到当前选中变体有序列表末尾。
async function addDetailImage(variant, file) {
  await enqueueWrite("添加详情图", async () => {
    let sha;
    try {
      sha = await uploadGalleryFile(file);
    } catch (err) {
      alertError(phaseError("图片上传失败：", err).message);
      throw err;
    }
    const current = currentDetailShas(state);
    if (current.indexOf(sha) !== -1) {
      await refreshAll();
      alertError("该图片已在当前详情图列表中。");
      return;
    }
    const ordered = current.concat([sha]);
    try {
      await postDetailAction("set_ordered", {
        variant_id: variant.variant_id,
        sha256s: ordered,
      });
    } catch (err) {
      alertError(phaseError("图片已上传至素材库，但添加详情图失败：", err).message);
      throw err;
    }
    try {
      await refreshAll();
    } catch (err) {
      alertError(`添加已保存，但刷新失败：${err.message}`);
      throw err;
    }
  });
}

async function addExistingDetailImage(variant, sha) {
  if (!isSha256(sha)) return;
  await enqueueWrite("从素材库添加详情图", async () => {
    selectVariant(variant);
    const current = currentDetailShas(state);
    if (current.indexOf(sha) !== -1) {
      alertError("该图片已在当前详情图列表中。");
      return;
    }
    try {
      await postDetailAction("set_ordered", {
        variant_id: variant.variant_id,
        sha256s: current.concat([sha]),
      });
    } catch (err) {
      alertError(`从素材库添加详情图失败：${err.message}`);
      throw err;
    }
    try {
      await refreshAll();
    } catch (err) {
      alertError(`详情图已保存，但刷新失败：${err.message}`);
      throw err;
    }
  });
}

function bindAddInput() {
  const addInput = document.getElementById("detail-add-input");
  if (!addInput) return;
  if (addInput.dataset.mdBound) return;
  if (addInput.tagName === "INPUT") {
    addInput.dataset.mdBound = "1";
    addInput.addEventListener("change", () => {
      const variant = currentVariant(state);
      if (!variant || !addInput.files || addInput.files.length === 0) return;
      const file = addInput.files[0];
      addInput.value = "";
      addDetailImage(variant, file).catch(() => { /* 错误已提示 */ });
    });
    return;
  }
  // 容器形态：内部渲染隐藏 file input + 独立按钮（input 不嵌套在按钮/label 内，
  // 避免原生 label 转发与手动 input.click 重复激活）。容器本身也打守卫标记，
  // 保证重复调用（重渲染）不会清空重建 → 不重复创建控件 / 不重复绑定事件。
  addInput.dataset.mdBound = "1";
  clearNode(addInput);
  const input = el("input", {
    type: "file", accept: "image/jpeg,image/png,image/webp",
    class: "md-file-input",
    "aria-label": "添加详情图",
    tabindex: "-1",
  });
  input.dataset.mdBound = "1";
  const addBtn = el("button", {
    type: "button", class: "md-file-trigger md-add-btn",
    text: "添加图片",
    "aria-label": "选择文件为当前选中变体添加详情图（选后立即上传追加）",
  });
  addBtn.addEventListener("click", () => {
    if (isBusy()) {
      alertError("上一操作仍在保存，请稍候再试");
      return;
    }
    input.click();
  });
  input.addEventListener("change", () => {
    const variant = currentVariant(state);
    if (!variant || !input.files || input.files.length === 0) return;
    const file = input.files[0];
    input.value = "";
    addDetailImage(variant, file).catch(() => { /* 错误已提示 */ });
  });
  addInput.append(addBtn, input);
}

//: “应用到全部启用中变体”真实按钮（编辑角色专属）。按钮由页面壳容器
//: #detail-apply-all 承接，容器长期保留、只填充一次（mdBound 守卫），重复渲染不重复
//: 创建；真实 type=button 触发 applyToAllClicked；写队列繁忙时由 syncApplyAllDisabled
//: 禁用。
function ensureApplyAllButton() {
  const host = document.getElementById("detail-apply-all");
  if (!host) return;
  if (host.dataset.mdBound) return;
  host.dataset.mdBound = "1";
  clearNode(host);
  const btn = el("button", {
    type: "button", class: "md-primary md-apply-all",
    text: "应用到全部启用中变体",
    "aria-label": "把当前选中变体的详情图顺序应用到该款式下的全部启用中变体"
      + "（会覆盖其它变体现有顺序）",
  });
  btn.addEventListener("click", () => applyToAllClicked());
  host.append(btn);
}

//: 同步“应用到全部”按钮的禁用态：写队列繁忙（isBusy）时禁用，其余情形启用。
//: paintBusy 与每次详情渲染都会调用，保证写结束（finally 置 busy=false）立即恢复可用。
function syncApplyAllDisabled() {
  const host = document.getElementById("detail-apply-all");
  if (!host) return;
  const btn = host.querySelector("button");
  if (btn) btn.disabled = isBusy();
}

//: 详情图写控件禁用态同步：写入期间锁定变体 chip / 卡片写工具 / 无图添加入口；
//: 首尾边界本来不可用的上移 / 下移（data-md-boundary）在写结束后仍保持不可用；
//: 只读入口（大图预览）不因写入被禁用。
function syncBusyControls() {
  const busy = isBusy();
  const nodes = document.querySelectorAll(
    ".md-variant-chip, .md-move-btn, .md-remove-btn, .md-replace-btn,"
    + " .md-add-tile");
  for (const node of nodes) {
    node.disabled = busy || node.dataset.mdBoundary === "1";
  }
  syncApplyAllDisabled();
}

function applyToAllClicked() {
  if (isBusy()) return;
  const variant = currentVariant(state);
  if (!variant) return;
  const confirmed = window.confirm(
    `将变体「${variant.label}」的详情图列表应用到全部启用中变体？`
    + "该操作将覆盖其它启用中变体现有的详情图顺序。");
  if (!confirmed) return;
  enqueueWrite("应用到全部启用中变体", async () => {
    try {
      await postDetailAction("apply_source_to_all", {
        source_variant_id: variant.variant_id,
      });
    } catch (err) {
      alertError(`应用到全部启用中变体失败：${err.message}`);
      throw err;
    }
    try {
      await refreshAll();
    } catch (err) {
      alertError(`已保存，但刷新失败：${err.message}`);
      throw err;
    }
  }).catch(() => { /* 错误已提示 */ });
}

/* ---------------------------------------------------------------------------
 * 主图版本区（版本列表 + 选中版本详情）
 * ------------------------------------------------------------------------- */

async function postHeroAction(action, fields) {
  const body = heroActionBody(action, fields);
  const payload = await apiFetch(API.heroActions(state.key), {
    method: "POST", body: JSON.stringify(body),
  });
  return requireData(payload, "保存结果");
}

function selectedHero(stateNow) {
  const list = stateNow.hero || [];
  return list.find((h) => h.hero_version_id === stateNow.selectedHeroId)
    || null;
}

function heroStatusSummary(versions) {
  const counts = { draft: 0, ready: 0, archived: 0, other: 0 };
  for (const v of (Array.isArray(versions) ? versions : [])) {
    const status = v && typeof v === "object" ? v.status : null;
    if (hasOwn(counts, status)) counts[status] += 1;
    else counts.other += 1;
  }
  return counts;
}

function renderHeroPanel() {
  const panel = document.getElementById("panel-hero");
  const summary = document.getElementById("hero-summary");
  const create = document.getElementById("hero-create");
  const listEl = document.getElementById("hero-list");
  const editor = document.getElementById("hero-editor");
  if (!panel) return;
  const actives = activeVariantsOf(state.view);
  if (summary) {
    const counts = heroStatusSummary(state.hero);
    summary.textContent = `主图版本 ${state.hero.length} 个 · 草稿 ${counts.draft}`
      + ` · 可用 ${counts.ready} · 已归档 ${counts.archived}`
      + ` · 启用中变体 ${actives.length} 个（每个变体一张主图）`;
  }
  renderHeroCreate(create, actives);
  renderHeroList(listEl);
  renderHeroEditor(editor, actives);
}

function renderHeroCreate(create, actives) {
  if (!create) return;
  clearNode(create);
  create.append(el("h3", { class: "block-title", text: "创建版本" }));
  if (!state.canWrite) {
    create.append(el("p", { class: "md-readonly-note",
      text: "当前为只读视图：可查看与预览主图版本，不能创建或修改。" }));
    return;
  }
  const input = el("input", {
    type: "text", class: "md-name-input",
    maxlength: String(HERO_VERSION_NAME_MAX),
    placeholder: "秋冬首版主图",
  });
  const createBtn = button("创建草稿", "md-primary", async () => {
    const check = validateHeroVersionName(input.value);
    if (!check.ok) {
      alertError(check.message);
      return;
    }
    const name = input.value;
    try {
      await enqueueWrite("创建草稿", async () => {
        const data = await postHeroAction("create_draft", { version_name: name });
        const created = data && typeof data.hero_version_id === "string"
          ? data.hero_version_id : null;
        await refreshAll();
        if (created) {
          state.selectedHeroId = created;
          renderHeroPanel();
        }
      });
    } catch (err) {
      alertError(`创建草稿失败：${err.message}`);
    }
  });
  const enter = (e) => {
    if (e.key === "Enter") createBtn.click();
  };
  input.addEventListener("keydown", enter);
  create.append(input, createBtn);
  create.append(el("p", { class: "md-name-rule",
    text: `名称规则：1-${HERO_VERSION_NAME_MAX} 字符，仅中英文等字母、数字、`
      + "-、_，不能包含任何空格。" }));
  create.append(el("p", { class: "md-create-hint",
    text: `新建空草稿后逐一为 ${actives.length} 个启用中变体绑定主图，`
      + "绑定完整再发布为可用版本。" }));
}

function renderHeroList(listEl) {
  if (!listEl) return;
  clearNode(listEl);
  listEl.append(el("h3", { class: "block-title", text: "版本列表" }));
  const versions = state.hero || [];
  if (versions.length === 0) {
    listEl.append(el("p", { class: "md-empty",
      text: state.canWrite
        ? "尚无主图版本：在上方输入名称并点击「创建草稿」。"
        : "尚无主图版本。" }));
    return;
  }
  const actives = activeVariantsOf(state.view);
  for (const version of versions) {
    if (!version || typeof version !== "object") continue;
    const status = typeof version.status === "string" ? version.status : "unknown";
    const progress = heroBindingProgress(version, actives);
    const row = el("article", {
      class: `md-hero-row is-${status}`
        + (version.hero_version_id === state.selectedHeroId ? " selected" : ""),
      "data-version": version.hero_version_id || "",
    });
    const head = el("div", { class: "md-hero-head" });
    const nameBtn = button(version.version_name || "（未命名版本）",
      "md-hero-name", () => {
        state.selectedHeroId = version.hero_version_id;
        renderHeroPanel();
      });
    nameBtn.setAttribute("aria-pressed",
      version.hero_version_id === state.selectedHeroId ? "true" : "false");
    head.append(nameBtn);
    head.append(statusTag(heroStatusZh(version.status), status, "hero-tag"));
    const progressBar = el("span", { class: "md-progress",
      "aria-hidden": "true" }, [
      el("span", { class: "md-progress-fill",
        style: `width:${progress.total === 0 ? 0
          : Math.round((progress.bound / progress.total) * 100)}%;` }),
    ]);
    head.append(progressBar);
    head.append(el("span", { class: "md-hero-fill", style: "flex:1;" }));
    row.append(head);
    const metaBits = [
      `创建 ${versionTimeText(version, "created_at")}`,
      `更新 ${versionTimeText(version, "updated_at")}`,
      heroProgressText(progress),
    ];
    row.append(el("p", { class: "md-hero-meta muted",
      text: metaBits.join(" · ") }));
    // 写入口渲染以“当前会话可写”为前提：只读视图（Viewer / canWrite=false）对 DRAFT、
    // READY、ARCHIVED 任一版本都不渲染编辑绑定 / 重命名 / 发布 / 删除草稿 / 归档 /
    // 克隆为新草稿等写操作控件，仅展示名称 / 状态 / 创建更新时间 / 绑定进度等只读事实。
    // renderableHeroActions 先判 canWrite 再按状态取 heroActionsFor 子集；不得把
    // heroActionsFor(status) 单独当作渲染授权依据，否则会绕过 state.canWrite。
    const allowed = renderableHeroActions(version.status, state.canWrite);
    if (allowed.length > 0) {
      const actionsLine = el("div", { class: "md-hero-actions" });
      if (allowed.indexOf("set_binding") !== -1) {
        actionsLine.append(button("编辑绑定", "", () => {
          state.selectedHeroId = version.hero_version_id;
          renderHeroPanel();
        }));
      }
      if (allowed.indexOf("rename_draft") !== -1) {
        actionsLine.append(button("重命名", "", () => {
          inlineEditor(row, version.version_name || "", "保存名称",
            (name) => runHeroAction("rename_draft", { hero_version_id:
              version.hero_version_id, version_name: name }, "重命名草稿"));
        }));
      }
      if (allowed.indexOf("promote") !== -1) {
        actionsLine.append(button("发布为可用", "md-primary", () => {
          const missing = progress.missing;
          if (missing.length > 0) {
            alertError(`还有 ${missing.length} 个启用中变体未绑定主图`
              + "（如：" + missing[0].label + "），建议先绑定完整再发布。");
            return;
          }
          runHeroAction("promote", { hero_version_id: version.hero_version_id },
            "发布草稿");
        }));
      }
      if (allowed.indexOf("delete_draft") !== -1) {
        actionsLine.append(button("删除草稿", "md-danger", () => {
          if (!window.confirm(`确定删除草稿「${version.version_name || ""}」？`
            + "删除后不可恢复。")) return;
          runHeroAction("delete_draft", { hero_version_id:
            version.hero_version_id }, "删除草稿");
        }));
      }
      if (allowed.indexOf("archive") !== -1) {
        actionsLine.append(button("归档", "", () => {
          if (!window.confirm(`确定归档版本「${version.version_name || ""}」？`
            + "归档后仍可被渠道计划选用但会警示。")) return;
          runHeroAction("archive", { hero_version_id: version.hero_version_id },
            "归档版本");
        }));
      }
      if (allowed.indexOf("clone_draft") !== -1) {
        actionsLine.append(button("修改主图", "md-primary", () => {
          void startHeroEdit(version);
        }));
      }
      row.append(actionsLine);
    }
    listEl.append(row);
  }
}

//: 行内名称输入（重命名 / 克隆共用；与 create 同规则校验）。
function inlineEditor(host, initial, confirmText, onSubmit) {
  const editor = el("div", { class: "md-inline-name" });
  const input = el("input", {
    type: "text", class: "md-name-input", value: initial,
    maxlength: String(HERO_VERSION_NAME_MAX),
  });
  const ok = button(confirmText, "md-primary", () => {
    const check = validateHeroVersionName(input.value);
    if (!check.ok) {
      alertError(check.message);
      return;
    }
    ok.disabled = true;
    onSubmit(input.value).finally(() => { ok.disabled = false; });
  });
  const cancel = button("取消", "", () => editor.remove());
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") ok.click();
    if (e.key === "Escape") editor.remove();
  });
  input.focus();
  editor.append(input, ok, cancel);
  host.append(editor);
}

// Reuse this browser's in-progress edit after refresh; historical ready versions remain immutable.
async function startHeroEdit(version) {
  if (isBusy() || !state.canWrite) return;
  clearAlert();
  const storageKey = `hero-edit:${state.key}:${version.hero_version_id}`;
  let existingId;
  try { existingId = sessionStorage.getItem(storageKey); } catch { /* storage may be disabled */ }
  const existing = state.hero.find(item => item.hero_version_id === existingId && item.status === "draft");
  if (existing) {
    state.selectedHeroId = existing.hero_version_id;
    renderHeroPanel();
    document.getElementById("hero-editor")?.scrollIntoView({ block: "start" });
    return;
  }
  try {
    await enqueueWrite("开始修改主图", async () => {
      // A successful clone followed by a failed refresh must not create another draft.
      if (existingId) {
        await refreshAll();
        const recovered = state.hero.find(item => item.hero_version_id === existingId && item.status === "draft");
        if (recovered) {
          state.selectedHeroId = recovered.hero_version_id;
          renderHeroPanel();
          document.getElementById("hero-editor")?.scrollIntoView({ block: "start" });
          return;
        }
      }
      const suffix = Date.now().toString(36);
      const name = `${(version.version_name || "主图").slice(0, HERO_VERSION_NAME_MAX - suffix.length - 4)}-改-${suffix}`;
      const data = await postHeroAction("clone_draft", { source_version_id: version.hero_version_id, version_name: name });
      const id = data?.hero_version_id;
      if (id) {
        state.selectedHeroId = id;
        try { sessionStorage.setItem(storageKey, id); } catch { /* editing still works */ }
      }
      await refreshAll();
      renderHeroPanel();
      document.getElementById("hero-editor")?.scrollIntoView({ block: "start" });
    });
  } catch (err) { alertError(`开始修改主图失败：${err.message}`); }
}

async function runHeroAction(action, fields, label) {
  try {
    await enqueueWrite(label, async () => {
      const data = await postHeroAction(action, fields);
      const created = data && typeof data.hero_version_id === "string"
        ? data.hero_version_id : null;
      await refreshAll();
      // 创建 / 克隆后选中新草稿；删除后按默认规则回退；其余保持当前选择。
      if (created) state.selectedHeroId = created;
      if (action === "delete_draft") {
        state.selectedHeroId = pickDefaultHeroVersion(state.hero);
      }
      renderHeroPanel();
    });
  } catch (err) {
    alertError(`${label}失败：${err.message}`);
  }
}

function renderHeroEditor(editor, actives) {
  if (!editor) return;
  clearNode(editor);
  editor.append(el("h3", { class: "block-title", text: "当前主图" }));
  const version = selectedHero(state);
  if (!version) {
    editor.append(el("p", { class: "md-empty",
      text: state.canWrite
        ? "从左侧版本列表选择一个版本查看绑定；草稿可继续编辑，可用 / 已归档版本只读。"
        : "主图版本为只读视图。" }));
    return;
  }
  const status = typeof version.status === "string" ? version.status : "unknown";
  const isDraft = version.status === "draft";
  const head = el("header", { class: "md-editor-head" });
  head.append(el("h4", { class: "md-editor-title",
    text: version.version_name || "（未命名版本）" }));
  head.append(statusTag(heroStatusZh(version.status), status, "hero-tag"));
  editor.append(head);
  const progress = heroBindingProgress(version, actives);
  if (state.canWrite && version.status === "ready") {
    editor.append(button("修改主图", "md-primary md-edit-hero", () => { void startHeroEdit(version); }));
  } else if (state.canWrite && isDraft) {
    const save = button("保存为可用主图", "md-primary md-save-hero", () => {
      if (progress.missing.length) {
        alertError(`还有 ${progress.missing.length} 个变体未设置主图，请先补齐。`);
        return;
      }
      void runHeroAction("promote", { hero_version_id: version.hero_version_id }, "保存主图");
    });
    editor.append(save, el("p", { class: "md-actions-hint", text: "更换图片会保存到当前草稿；完成后点击“保存为可用主图”。" }));
  }
  editor.append(el("p", { class: "md-hero-meta muted",
    text: `创建 ${versionTimeText(version, "created_at")}`
      + ` · 更新 ${versionTimeText(version, "updated_at")}`
      + ` · ${heroProgressText(progress)}` }));
  if (!isDraft) {
    editor.append(el("p", { class: "md-readonly-note",
      text: "点击“修改主图”即可更换图片；系统保留原版本供已有渠道计划使用。" }));
  }
  if (!state.canWrite) {
    editor.append(el("p", { class: "md-readonly-note",
      text: "当前为只读视图，不能修改主图绑定。" }));
  } else if (isDraft && progress.total > 0) {
    editor.append(el("p", {
      class: progress.missing.length > 0 ? "md-warn" : "md-ok",
      text: progress.missing.length > 0
        ? `还有 ${progress.missing.length} 个启用中变体未绑定；绑定全部后可发布为可用版本。`
        : "全部启用中变体已绑定，可发布为可用版本。",
    }));
  }

  const groups = heroBindingGroups(version, actives);
  if (groups.length === 0) {
    editor.append(el("p", { class: "md-empty", text: "该商品没有启用中变体。" }));
    return;
  }
  for (const group of groups) {
    const section = el("section", { class: "md-bind-group" });
    section.append(el("h5", { class: "md-style-name",
      text: group.style_name || "（未命名款式）" }));
    for (const row of group.variants) {
      section.append(renderBindRow(version, row, isDraft));
    }
    editor.append(section);
  }
}

//: 单个启用中变体的绑定行：绑定缩略图（可预览）/ 未绑定状态；草稿可改绑定。
function renderBindRow(version, row, editable) {
  const section = el("article", {
    class: "md-bind-row" + (row.sha256 ? "" : " is-unbound"),
    "data-variant": row.variant_id,
  });
  const label = el("div", { class: "md-bind-label" });
  label.append(el("span", { class: "md-bind-label-text", text: row.label }));
  label.append(statusTag(itemStatusZh("active"), "active", "md-status-chip"));
  const detail = el("div", { class: "md-bind-detail" });
  const boundArea = el("div", { class: "md-bind-current" });
  if (row.sha256) {
    const previewBtn = el("button", {
      type: "button", class: "md-bind-preview",
      "aria-label": `预览 ${row.label} 的绑定主图`,
    }, [thumbnailImg(state.key, row.sha256, `${row.label} 绑定主图`, 56)]);
    previewBtn.addEventListener("click", () => {
      openPreviewFor(row.sha256, {
        alt: `${row.label} 绑定主图`,
        title: `${version.version_name || ""} · ${row.label}`,
      }, null);
    });
    boundArea.append(previewBtn);
    boundArea.append(el("span", { class: "md-bind-sha",
      text: row.sha256.slice(0, 10) + "…" }));
    if (editable && state.canWrite) {
      boundArea.append(button("移除绑定", "", () => {
        runHeroAction("remove_binding", { hero_version_id:
          version.hero_version_id, variant_id: row.variant_id }, "移除绑定");
      }));
    }
  } else {
    boundArea.append(el("span", { class: "md-bind-none", text: "未绑定" }));
  }
  detail.append(boundArea);
  section.append(label, detail);
  if (!editable || !state.canWrite) return section;

  // 从素材库选择（折叠，保持详情可扫描）。
  const picker = el("details", { class: "md-bind-picker" });
  picker.append(el("summary", { text: "从素材库选择主图" }));
  const choices = el("div", { class: "md-bind-choices" });
  for (const asset of state.gallery) {
    if (!asset || !isSha256(asset.sha256)) continue;
    const choice = el("button", {
      type: "button", class: "md-bind-choice"
        + (row.sha256 === asset.sha256 ? " selected" : ""),
      "aria-label": `绑定：${asset.basename || asset.sha256.slice(0, 10)}`,
    }, [thumbnailImg(state.key, asset.sha256,
      asset.basename || "图片", 44)]);
    choice.addEventListener("click", () => {
      if (row.sha256 === asset.sha256) return;
      runHeroAction("set_binding", { hero_version_id: version.hero_version_id,
        variant_id: row.variant_id, sha256: asset.sha256 }, "设置主图绑定");
    });
    choices.append(choice);
  }
  picker.append(choices);
  detail.append(picker);

  // 上传后 set_binding（隐藏 input + 独立按钮，input 不嵌套于按钮/label）。
  const upWrap = el("div", { class: "md-bind-upload" });
  const input = el("input", {
    type: "file", accept: "image/jpeg,image/png,image/webp",
    class: "md-file-input",
    "aria-label": `上传并绑定 ${row.label} 的主图`,
    tabindex: "-1",
  });
  const upBtn = el("button", {
    type: "button", class: "md-file-trigger md-upload-bind-btn",
    text: "上传图片并绑定",
    "aria-label": `选择图片上传并绑定为 ${row.label} 的主图`,
  });
  upBtn.addEventListener("click", () => {
    if (isBusy()) {
      alertError("上一操作仍在保存，请稍候再试");
      return;
    }
    input.click();
  });
  input.addEventListener("change", () => {
    if (!input.files || input.files.length === 0) return;
    const file = input.files[0];
    input.value = "";
    uploadThenBind(version, row, file).catch(() => { /* 错误已提示 */ });
  });
  upWrap.append(upBtn, input);
  detail.append(upWrap);
  return section;
}

async function uploadThenBind(version, variant, file) {
  await enqueueWrite("上传并绑定主图", async () => {
    let sha;
    try {
      sha = await uploadGalleryFile(file);
    } catch (err) {
      alertError(phaseError("图片上传失败：", err).message);
      throw err;
    }
    try {
      await postHeroAction("set_binding", {
        hero_version_id: version.hero_version_id,
        variant_id: variant.variant_id,
        sha256: sha,
      });
    } catch (err) {
      alertError(phaseError("图片已上传至素材库，但绑定主图失败：", err).message);
      throw err;
    }
    try {
      await refreshAll();
    } catch (err) {
      alertError(`绑定已保存，但刷新失败：${err.message}`);
      throw err;
    }
  });
}

/* ---------------------------------------------------------------------------
 * 图片诊断（只读：由当前查询事实派生，无自动修复）
 * ------------------------------------------------------------------------- */

function renderDiagnostics() {
  const panel = document.getElementById("panel-diagnostics");
  const summary = document.getElementById("diagnostic-summary");
  const listEl = document.getElementById("diagnostic-list");
  if (!panel) return;
  const actives = activeVariantsOf(state.view);
  const facts = {
    activeVariants: actives.map((v) => ({
      variant_id: v.variant_id, label: v.label, shas: v.shas,
    })),
    heroVersions: state.hero,
    galleryShas: state.gallery
      .filter((a) => a && typeof a === "object" && isSha256(a.sha256))
      .map((a) => a.sha256),
  };
  const issues = deriveMediaDiagnostics(facts);
  const now = formatCheckTime(new Date());
  if (summary) {
    summary.textContent = issues.length === 0
      ? `全部就绪：${actives.length} 个启用中变体均有可用主图与详情图，`
        + "引用均在素材库中。"
      : `发现 ${issues.length} 项媒体就绪问题（启用中变体 ${actives.length} 个）。`;
    const time = document.createElement("p");
    time.className = "md-check-time";
    time.textContent = `本次检查时间：${now}`;
    summary.append(time);
  }
  if (!listEl) return;
  clearNode(listEl);
  if (issues.length === 0) return;
  for (const issue of issues) {
    const card = el("article", { class: `md-issue md-issue-${issue.severity}` });
    const head = el("div", { class: "md-issue-head" });
    head.append(el("span", { class: "md-severity",
      text: `严重程度：${SEVERITY_ZH[issue.severity] || issue.severity}` }));
    head.append(el("span", { class: "md-issue-code", text: issue.code }));
    card.append(head);
    card.append(el("p", { class: "md-issue-impact",
      text: `影响对象：${issue.impact}` }));
    card.append(el("p", { class: "md-issue-fact", text: `事实：${issue.fact}` }));
    card.append(el("p", { class: "md-issue-suggestion",
      text: `建议：${issue.suggestion}` }));
    card.append(el("p", { class: "md-issue-entry",
      text: `建议入口：${issue.entry}` }));
    listEl.append(card);
  }
}

/* ---------------------------------------------------------------------------
 * 启动分派（顶层无 DOM 副作用；Node import 零副作用）
 * ------------------------------------------------------------------------- */

function initMediaPage() {
  const root = document.getElementById("media-workspace");
  if (!root) return;
  const key = root.getAttribute("data-product-key");
  const section = root.getAttribute("data-section") || "";
  if (!key) {
    alertError("页面缺少商品标识，无法加载图片资料。");
    liveStatus("出错了");
    return;
  }
  state = {
    key, section,
    view: { styles: [] },
    gallery: [],
    hero: [],
    canWrite: readMeta("app-can-write") === "1",
    selectedStyleId: null,
    selectedVariantId: null,
    selectedHeroId: null,
    galleryFilter: "all",
  };
  liveStatus("加载中…");
  // 写控件由 renderDetailActions 在编辑角色且有可选变体时才按需构建（mdBound 守卫），
  // 不在启动阶段提前绑定，避免 Viewer 角色拿到未显示的写控件。
  refreshAll()
    .catch((err) => {
      alertError(`图片资料加载失败：${err.message}`);
      liveStatus("出错了");
      // 失败不伪装就绪：只结束“加载中”的 busy 标记并保留错误事实。
      endIdentityBusy();
      const productName = document.getElementById("product-name");
      if (productName && !productName.textContent.trim()) {
        productName.textContent = "商品资料加载失败";
      }
    });
}

if (typeof document !== "undefined") {
  document.addEventListener("DOMContentLoaded", initMediaPage);
}
