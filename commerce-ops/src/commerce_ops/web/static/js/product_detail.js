/* Commerce Ops Platform · 商品详情页只读媒体模块（S7；product_detail.js）。
 *
 * 定位：商品详情页（``/products/{product_key}``）顶部身份卡主图位与「款式与变体」
 * 分组的**只读**媒体展示。无框架、无第三方依赖、无构建步骤，按现有静态资源方式
 * 以 ES Module 加载（与 media.js / intake.js 一致）：
 *     <script type="module" src="/static/js/product_detail.js"></script>
 *
 * 数据来源（**只用既有只读接口**，不新增 / 不修改任何后端 API 或 DTO）：
 *   · GET /api/v1/products/{key}/media-workspace  → ``{data:{styles:[…]}}``
 *     （当前 Revision 的款式 / 变体 / 变体有序详情图 sha256）
 *   · GET /api/v1/products/{key}/hero-versions    → ``{data:[…]}``
 *     （主图版本只读列表；DRAFT / READY / ARCHIVED，无 current/default 语义）
 * 图片读取沿用既有受控 Gallery 相对路径
 * ``/api/v1/products/{key}/gallery/{sha256}``（``encodeURIComponent`` 构造，无外部资源）。
 *
 * 主图预览规则（**仅界面展示**，不是业务默认主图 / 当前主图）：
 *   在 ``status === "ready"``（READY 即未归档）的版本中按 ``updated_at`` 从新到旧，
 *   取第一个包含该变体绑定的版本，再取该绑定的 ``sha256``。领域无 current/default
 *   状态，本页不引入全局默认主图概念；界面明确标注「展示预览 · 非业务默认主图」。
 *   无可用绑定 / 绑定图片读取失败时显示稳定中文占位，不回退详情图。
 *
 * 预览：调用共享预览层 ``window.CommerceOpsMediaPreview``
 * （static/js/media_preview.js 的冻结合同；本模块不自行构造预览 DOM）。
 *
 * 纪律：所有动态文本走 ``textContent`` / DOM API，无 ``innerHTML`` / 内联事件 /
 * 外部 URL；模块顶层零 DOM 副作用（浏览器初始化在文件末尾以 ``typeof document``
 * 守卫），纯函数以 ``export`` 导出供 Node 确定性测试。
 */

/* ---------------------------------------------------------------------------
 * 冻结常量与中文文案
 * ------------------------------------------------------------------------- */

//: 媒体内容引用 sha256：严格小写 64 位十六进制（与 media.js / Application 一致）。
export const SHA256_RE = /^[0-9a-f]{64}$/;
//: product_key 路径段形状（与 ``web/api/media_workspace`` 的清洗规则一致）：
//: 非空、≤200、无空白 / 控制字符 / 路径分隔符。
export const PRODUCT_KEY_RE = /^[^\s\u0000-\u001F\u007F/\\]{1,200}$/;

//: 详情图缩略图最多展示数量（总数始终显示）。
export const DETAIL_THUMB_LIMIT = 3;

//: 商品详情页图片导航固定顺序与中文标签（与服务端 ``IMAGE_NAV_ORDER`` 一致）。
export const IMAGE_NAV_ORDER = Object.freeze(["hero", "detail", "gallery"]);
export const IMAGE_NAV_LABELS = Object.freeze({
  hero: "主图版本",
  detail: "详情图",
  gallery: "素材库",
});

//: 可作为主图展示预览的版本状态（READY 即未归档；DRAFT / ARCHIVED 不参与）。
export const HERO_STATUS_READY = "ready";

//: 商品状态 token → 中文（``active`` 统一为「启用中」；未知 token 明确标注未知状态）。
export const PRODUCT_STATUS_ZH = Object.freeze({
  active: "启用中",
  stopping: "停售中",
  stopped: "已停售",
  archived: "已归档",
});
//: 款式 / 变体状态 token → 中文（同上）。
export const ITEM_STATUS_ZH = Object.freeze({
  active: "启用中",
  archived: "已归档",
});
//: 无法识别的状态 token 统一前缀（不静默吞掉未知状态）。
export const UNKNOWN_STATUS_TEXT = "未知状态";

//: 稳定 DOM 选择器合同（与 product_detail.html 的 data 属性一一对应）。
export const SELECTORS = Object.freeze({
  root: "[data-product-detail]",
  cover: "[data-detail-cover]",
  coverFrame: "[data-media-frame]",
  mediaStatus: "[data-media-status]",
  variantRow: "[data-variant-id]",
  variantStatus: "[data-variant-status]",
  heroSlot: '[data-media-role="hero"]',
  detailSlot: '[data-media-role="detail"]',
  heroFrame: "[data-media-frame]",
  heroNote: "[data-media-note]",
  detailThumbs: "[data-detail-thumbs]",
  detailNote: "[data-detail-note]",
});

//: 中文界面文案（服务端 / 平台字段不在此翻译）。
export const MEDIA_STRINGS = Object.freeze({
  loading: "正在读取媒体…",
  loaded: "媒体预览已载入；主图预览仅用于展示，不代表业务默认主图。",
  noHero: "暂无可用主图",
  noDetail: "无详情图",
  imageBroken: "图片暂时无法显示",
  partial: "部分媒体数据暂时无法读取，已显示可读取的部分。",
  failed: "媒体数据暂时无法读取，结构信息仍来自当前 Revision。",
  unavailable: "当前部署未启用媒体管理模块，仅显示商品结构信息。",
  coverNote: "展示预览 · 非业务默认主图",
  heroNote: "READY 主图绑定 · 仅展示预览",
  noHeroNote: "未找到该变体的 READY 主图绑定 · 仅展示预览",
  failedHeroNote: "媒体数据未载入 · 仅展示预览",
});

/* ---------------------------------------------------------------------------
 * 纯函数（确定性；无 DOM / 无网络）
 * ------------------------------------------------------------------------- */

export function isSha256(value) {
  return typeof value === "string" && SHA256_RE.test(value);
}

export function isSafeProductKey(value) {
  return typeof value === "string" && PRODUCT_KEY_RE.test(value);
}

function statusLabel(table, value) {
  if (typeof value !== "string" || value === "") return UNKNOWN_STATUS_TEXT;
  if (Object.prototype.hasOwnProperty.call(table, value)) return table[value];
  return `${UNKNOWN_STATUS_TEXT}（${value}）`;
}

//: 商品状态 token → 中文标签（未知 token → ``未知状态（token）``）。
export function productStatusZh(value) {
  return statusLabel(PRODUCT_STATUS_ZH, value);
}

//: 款式 / 变体状态 token → 中文标签（``active`` → 「启用中」）。
export function itemStatusZh(value) {
  return statusLabel(ITEM_STATUS_ZH, value);
}

//: 冻结只读媒体 API 相对路径构造器（全部为同源相对路径）。
export const MEDIA_API = Object.freeze({
  workspace: (key) => `/api/v1/products/${encodeURIComponent(key)}/media-workspace`,
  heroVersions: (key) => `/api/v1/products/${encodeURIComponent(key)}/hero-versions`,
  galleryMedia: (key, sha256) =>
    `/api/v1/products/${encodeURIComponent(key)}/gallery/${encodeURIComponent(sha256)}`,
});

//: 受控 Gallery 图片读取地址；product_key / sha256 形状非法时不返回地址（fail-closed）。
export function galleryMediaUrl(productKey, sha256) {
  if (!isSafeProductKey(productKey) || !isSha256(sha256)) return null;
  return MEDIA_API.galleryMedia(productKey, sha256);
}

//: 版本时间戳（优先 ``updated_at``，其次 ``created_at``；无效返回 0）。
export function versionTimeMs(version) {
  if (!version || typeof version !== "object") return 0;
  const raw = version.updated_at || version.created_at || "";
  const parsed = typeof raw === "string" ? Date.parse(raw) : NaN;
  return Number.isFinite(parsed) ? parsed : 0;
}

/**
 * 可作为展示预览的 READY 版本（未归档），按 ``updated_at`` 从新到旧。
 *
 * 排序稳定：时间相同时保持输入顺序（``updated_at`` 无法解析视为 0）。
 */
export function readyVersionsNewestFirst(versions) {
  const list = Array.isArray(versions) ? versions : [];
  return list
    .map((version, index) => ({ version, index }))
    .filter(({ version }) =>
      version && typeof version === "object"
      && version.status === HERO_STATUS_READY)
    .sort((a, b) => (versionTimeMs(b.version) - versionTimeMs(a.version))
      || (a.index - b.index))
    .map(({ version }) => version);
}

/**
 * 变体主图绑定（展示预览用）：按 READY 版本从新到旧，取第一个包含该变体绑定的
 * 版本；无匹配返回 ``null``（调用方显示「暂无可用主图」占位，不回退详情图）。
 */
export function heroBindingPick(versions, variantId) {
  if (typeof variantId !== "string" || variantId === "") return null;
  for (const version of readyVersionsNewestFirst(versions)) {
    const bindings = Array.isArray(version.bindings) ? version.bindings : [];
    for (const binding of bindings) {
      if (binding && typeof binding === "object"
          && binding.variant_id === variantId && isSha256(binding.sha256)) {
        return {
          variant_id: binding.variant_id,
          sha256: binding.sha256,
          hero_version_id: version.hero_version_id || "",
          version_name: version.version_name || "",
        };
      }
    }
  }
  return null;
}

/**
 * 顶部身份卡主图展示预览：最新 READY 版本中第一个有效绑定；无则 ``null``。
 */
export function coverPick(versions) {
  for (const version of readyVersionsNewestFirst(versions)) {
    const bindings = Array.isArray(version.bindings) ? version.bindings : [];
    for (const binding of bindings) {
      if (binding && typeof binding === "object" && isSha256(binding.sha256)) {
        return {
          variant_id: binding.variant_id || "",
          sha256: binding.sha256,
          hero_version_id: version.hero_version_id || "",
          version_name: version.version_name || "",
        };
      }
    }
  }
  return null;
}

/**
 * 详情图缩略图切片：按权威顺序保留前 ``limit`` 张，并给出总数与剩余数。
 */
export function detailThumbnails(detailMedia, limit = DETAIL_THUMB_LIMIT) {
  const items = Array.isArray(detailMedia) ? detailMedia : [];
  const max = Number.isInteger(limit) && limit > 0 ? limit : DETAIL_THUMB_LIMIT;
  return {
    shown: items.slice(0, max),
    total: items.length,
    hiddenCount: Math.max(0, items.length - max),
  };
}

//: 详情图计数文案：总数始终显示，超出展示上限时说明只展示前 N 张。
export function detailCountText(summary) {
  const total = summary && Number.isInteger(summary.total) ? summary.total : 0;
  const shown = summary && Array.isArray(summary.shown) ? summary.shown.length : 0;
  if (total <= 0) return MEDIA_STRINGS.noDetail;
  if (shown >= total) return `共 ${total} 张`;
  return `共 ${total} 张 · 仅显示前 ${shown} 张`;
}

//: 变体主图预览的替代文本 / 标题（明确是展示预览）。
export function heroPreviewTitle(binding, variantKey) {
  const version = binding && binding.version_name ? `「${binding.version_name}」` : "";
  const variant = variantKey ? ` · 变体 ${variantKey}` : "";
  return `主图预览${version}${variant}`;
}

//: 详情图缩略图的替代文本 / 标题（含位置与文件名）。
export function detailThumbTitle({ variantKey, index, total, filename }) {
  const base = variantKey ? `变体 ${variantKey}` : "商品详情图";
  const position = `第 ${index + 1} / ${total} 张`;
  const name = typeof filename === "string" && filename ? ` · ${filename}` : "";
  return `${base} · ${position}${name}`;
}

//: 变体维度展示文本（color → size 固定顺序，与服务端一致）。
export function dimensionText(dimensions) {
  if (!dimensions || typeof dimensions !== "object") return "";
  const parts = [];
  for (const key of ["color", "size"]) {
    const value = dimensions[key];
    if (typeof value === "string" && value.trim() !== "") {
      parts.push(value.trim());
    }
  }
  return parts.join(" · ");
}

/**
 * 归一化 media-workspace 公开投影（只读；坏形状 / 跨商品漂移 fail-closed）。
 *
 * 只保留展示所需的 ``variant_id`` / ``variant_key`` / ``status`` / 维度与有序
 * ``detail_media``（每项只取合法 ``sha256`` + 可空 ``filename``）；顺序原样透传，
 * 不排序、不去重。
 */
export function normalizeWorkspace(data, productKey) {
  if (!data || typeof data !== "object" || Array.isArray(data)) return null;
  const key = data.product_key;
  if (typeof key !== "string" || key === "" || key !== productKey) return null;
  if (!Array.isArray(data.styles)) return null;
  const styles = [];
  for (const style of data.styles) {
    if (!style || typeof style !== "object") continue;
    const variants = [];
    for (const raw of (Array.isArray(style.variants) ? style.variants : [])) {
      if (!raw || typeof raw !== "object") continue;
      if (typeof raw.variant_id !== "string" || raw.variant_id === "") continue;
      const detailMedia = [];
      for (const item of (Array.isArray(raw.detail_media) ? raw.detail_media : [])) {
        if (item && typeof item === "object" && isSha256(item.sha256)) {
          detailMedia.push({
            sha256: item.sha256,
            filename: typeof item.filename === "string" && item.filename
              ? item.filename : null,
          });
        }
      }
      variants.push({
        variant_id: raw.variant_id,
        variant_key: typeof raw.variant_key === "string" ? raw.variant_key : "",
        status: typeof raw.status === "string" ? raw.status : "",
        dimensions: dimensionText(raw.dimensions),
        detail_media: detailMedia,
      });
    }
    styles.push({
      style_id: typeof style.style_id === "string" ? style.style_id : "",
      style_key: typeof style.style_key === "string" ? style.style_key : "",
      name: typeof style.name === "string" ? style.name : "",
      status: typeof style.status === "string" ? style.status : "",
      variants,
    });
  }
  return { product_key: key, styles, variants: indexVariants(styles) };
}

//: ``variant_id → variant`` 索引（供行匹配；重复 id 后者不覆盖前者）。
export function indexVariants(styles) {
  const index = new Map();
  for (const style of (Array.isArray(styles) ? styles : [])) {
    for (const variant of ((style && style.variants) || [])) {
      if (variant && typeof variant.variant_id === "string"
          && !index.has(variant.variant_id)) {
        index.set(variant.variant_id, variant);
      }
    }
  }
  return index;
}

/**
 * 归一化 hero-versions 公开投影（只读；非数组或坏项 fail-closed）。
 *
 * 只保留 ``hero_version_id`` / ``version_name`` / ``status`` / 更新时间与合法绑定。
 */
export function normalizeHeroVersions(data) {
  if (!Array.isArray(data)) return null;
  const versions = [];
  for (const raw of data) {
    if (!raw || typeof raw !== "object") continue;
    if (typeof raw.hero_version_id !== "string" || raw.hero_version_id === "") {
      continue;
    }
    const bindings = [];
    for (const binding of (Array.isArray(raw.bindings) ? raw.bindings : [])) {
      if (binding && typeof binding === "object"
          && typeof binding.variant_id === "string" && binding.variant_id !== ""
          && isSha256(binding.sha256)) {
        bindings.push({
          variant_id: binding.variant_id,
          sha256: binding.sha256,
        });
      }
    }
    versions.push({
      hero_version_id: raw.hero_version_id,
      version_name: typeof raw.version_name === "string" ? raw.version_name : "",
      status: typeof raw.status === "string" ? raw.status : "",
      updated_at: typeof raw.updated_at === "string" ? raw.updated_at : "",
      created_at: typeof raw.created_at === "string" ? raw.created_at : "",
      bindings,
    });
  }
  return versions;
}

/**
 * 读取一个只读 JSON 端点：``{ok:true,data}`` / ``{ok:false,routeMissing,reason}``。
 *
 * 不抛异常、不回显服务端正文；非 2xx、坏 JSON、缺 ``data`` 一律 fail-closed。
 */
export async function fetchMediaData(fetchImpl, url) {
  if (typeof fetchImpl !== "function" || typeof url !== "string" || url === "") {
    return { ok: false, routeMissing: false };
  }
  try {
    const response = await fetchImpl(url, { headers: { Accept: "application/json" } });
    if (!response || typeof response !== "object") {
      return { ok: false, routeMissing: false };
    }
    if (response.status === 404) return { ok: false, routeMissing: true };
    if (response.ok !== true) return { ok: false, routeMissing: false };
    const payload = await response.json();
    const data = payload && typeof payload === "object" && !Array.isArray(payload)
      ? payload.data : undefined;
    if (data === undefined || data === null) {
      return { ok: false, routeMissing: false };
    }
    return { ok: true, data };
  } catch (error) {
    void error;
    return { ok: false, routeMissing: false };
  }
}

//: 顶部状态行文案：按工作区 / 主图列表的可读状态给出稳定中文说明。
export function mediaStatusText({ workspaceOk, versionsOk, routeMissing }) {
  if (workspaceOk && versionsOk) return MEDIA_STRINGS.loaded;
  if (!workspaceOk && !versionsOk) {
    return routeMissing ? MEDIA_STRINGS.unavailable : MEDIA_STRINGS.failed;
  }
  return MEDIA_STRINGS.partial;
}

/**
 * 调用共享预览层（``window.CommerceOpsMediaPreview``）。
 *
 * 预览层不可用 / ``src`` 非法时返回 ``false`` 且不抛异常；不自行构造预览 DOM。
 */
export function openSharedPreview(api, request) {
  if (!api || typeof api.open !== "function") return false;
  if (!request || typeof request !== "object" || typeof request.src !== "string") {
    return false;
  }
  const content = {
    src: request.src,
    alt: typeof request.alt === "string" ? request.alt : "",
    title: typeof request.title === "string" ? request.title : "",
    filename: typeof request.filename === "string" ? request.filename : "",
  };
  return api.open(content) === true;
}

/* ---------------------------------------------------------------------------
 * DOM 渲染（只用 DOM API；无 innerHTML / 内联事件）
 * ------------------------------------------------------------------------- */

function emptyNode(node) {
  if (!node) return;
  while (node.firstChild) node.removeChild(node.firstChild);
}

function buildPlaceholder(doc, text) {
  const span = doc.createElement("span");
  span.className = "media-placeholder";
  span.setAttribute("data-media-placeholder", "");
  span.textContent = text;
  return span;
}

function query(node, selector) {
  return node && typeof node.querySelector === "function"
    ? node.querySelector(selector) : null;
}

function queryAll(node, selector) {
  return node && typeof node.querySelectorAll === "function"
    ? Array.from(node.querySelectorAll(selector)) : [];
}

/**
 * 构建缩略图按钮（详情图 / 主图共用）。
 *
 * 图片读取失败时移除 ``img`` 并显示中文占位（绝不保留破图），按钮同时禁用。
 * 点击经 ``openSharedPreview`` 调用共享预览层放大。
 */
export function buildMediaThumb({ doc, src, title, filename, preview, className }) {
  const button = doc.createElement("button");
  button.setAttribute("type", "button");
  button.className = className || "media-thumb";
  button.setAttribute("aria-label", `放大查看：${title}`);
  if (typeof src !== "string" || src === "") {
    button.setAttribute("disabled", "disabled");
    button.appendChild(buildPlaceholder(doc, MEDIA_STRINGS.imageBroken));
    return button;
  }
  const image = doc.createElement("img");
  image.setAttribute("src", src);
  image.setAttribute("alt", title);
  image.setAttribute("loading", "lazy");
  image.setAttribute("decoding", "async");
  image.addEventListener("error", () => {
    emptyNode(button);
    button.classList.add("is-broken");
    button.setAttribute("disabled", "disabled");
    button.appendChild(buildPlaceholder(doc, MEDIA_STRINGS.imageBroken));
  });
  button.appendChild(image);
  button.addEventListener("click", () => {
    openSharedPreview(preview, { src, alt: title, title, filename });
  });
  return button;
}

/** 渲染单个变体的主图位（READY 绑定展示预览；无绑定显示明确占位）。 */
export function renderHeroSlot({
  doc, slot, productKey, variantId, variantKey, versions, preview,
  emptyText = MEDIA_STRINGS.noHero,
}) {
  const frame = query(slot, SELECTORS.heroFrame);
  if (!frame) return false;
  const binding = heroBindingPick(versions, variantId);
  const src = binding ? galleryMediaUrl(productKey, binding.sha256) : null;
  const note = query(slot, SELECTORS.heroNote);
  emptyNode(frame);
  frame.classList.remove("is-empty", "is-broken");
  if (!binding || !src) {
    frame.classList.add("is-empty");
    frame.appendChild(buildPlaceholder(doc, emptyText));
    if (note) {
      note.textContent = emptyText === MEDIA_STRINGS.failed
        ? MEDIA_STRINGS.failedHeroNote : MEDIA_STRINGS.noHeroNote;
    }
    return false;
  }
  const title = heroPreviewTitle(binding, variantKey);
  const button = buildMediaThumb({
    doc,
    src,
    title,
    filename: "",
    preview,
    className: "media-thumb media-thumb-hero",
  });
  frame.appendChild(button);
  if (note) {
    const version = binding.version_name ? ` ·「${binding.version_name}」` : "";
    note.textContent = `${MEDIA_STRINGS.heroNote}${version}`;
  }
  return true;
}

/** 渲染单个变体的详情图缩略图（权威顺序、最多前三张、总数可见）。 */
export function renderDetailSlot({
  doc, slot, productKey, variant, preview,
  emptyText = MEDIA_STRINGS.noDetail,
}) {
  const strip = query(slot, SELECTORS.detailThumbs);
  const note = query(slot, SELECTORS.detailNote);
  if (!strip) return false;
  emptyNode(strip);
  strip.classList.remove("is-empty");
  if (!variant) {
    strip.classList.add("is-empty");
    strip.appendChild(buildPlaceholder(doc, emptyText));
    return false;
  }
  const summary = detailThumbnails(variant.detail_media);
  if (summary.total === 0) {
    strip.classList.add("is-empty");
    strip.appendChild(buildPlaceholder(doc, MEDIA_STRINGS.noDetail));
    if (note) note.textContent = detailCountText(summary);
    return false;
  }
  const variantKey = variant.variant_key || "";
  summary.shown.forEach((item, index) => {
    const src = galleryMediaUrl(productKey, item.sha256);
    strip.appendChild(buildMediaThumb({
      doc,
      src: src || "",
      title: detailThumbTitle({
        variantKey, index, total: summary.total, filename: item.filename,
      }),
      filename: item.filename || "",
      preview,
    }));
  });
  if (note) note.textContent = detailCountText(summary);
  return true;
}

/**
 * 渲染单个变体行（状态徽标 + 主图位 + 详情图缩略图）。
 *
 * ``heroKnown === false`` / ``detailKnown === false`` 表示对应只读接口的数据不可读：
 * 该槽位显示稳定中文说明（「媒体数据暂时无法读取」），不用「暂无」掩盖接口失败；
 * 详情图总数（服务端已渲染）不被覆盖。
 */
export function renderVariantMedia({
  doc, row, productKey, variant = null, versions = null,
  preview = null, heroKnown = true, detailKnown = true,
}) {
  if (!doc || !row) return false;
  const variantId = (typeof row.getAttribute === "function"
    ? row.getAttribute("data-variant-id") : "") || "";
  const variantKey = (variant && variant.variant_key)
    || (typeof row.getAttribute === "function"
      ? row.getAttribute("data-variant-key") : "") || "";
  if (variant && variant.status) {
    const badge = query(row, SELECTORS.variantStatus);
    if (badge) badge.textContent = itemStatusZh(variant.status);
  }
  renderHeroSlot({
    doc,
    slot: query(row, SELECTORS.heroSlot),
    productKey,
    variantId,
    variantKey,
    versions: heroKnown ? (versions || []) : null,
    preview,
    emptyText: heroKnown ? MEDIA_STRINGS.noHero : MEDIA_STRINGS.failed,
  });
  renderDetailSlot({
    doc,
    slot: query(row, SELECTORS.detailSlot),
    productKey,
    variant: detailKnown ? variant : null,
    preview,
    emptyText: detailKnown ? MEDIA_STRINGS.noDetail : MEDIA_STRINGS.failed,
  });
  return true;
}

/** 渲染顶部身份卡主图位（只按 READY 绑定组合；失败显示稳定占位）。 */
export function renderDetailCover({
  doc, root, productKey, versions = [], preview = null, mediaKnown = true,
}) {
  const cover = query(root, SELECTORS.cover);
  if (!cover) return false;
  const frame = query(cover, SELECTORS.coverFrame);
  if (!frame) return false;
  const binding = mediaKnown ? coverPick(versions) : null;
  const src = binding ? galleryMediaUrl(productKey, binding.sha256) : null;
  emptyNode(frame);
  frame.classList.remove("is-empty", "is-broken");
  if (!binding || !src) {
    frame.classList.add("is-empty");
    frame.appendChild(buildPlaceholder(
      doc, mediaKnown ? MEDIA_STRINGS.noHero : MEDIA_STRINGS.failed));
    return false;
  }
  frame.appendChild(buildMediaThumb({
    doc,
    src,
    title: heroPreviewTitle(binding, ""),
    filename: "",
    preview,
    className: "media-thumb media-thumb-cover",
  }));
  return true;
}

/**
 * 把工作区 / 主图版本数据套用到页面壳（顶部主图位 + 每个变体行）。
 *
 * 只读渲染；不修改服务端渲染的商品资料、统计与链接。
 */
export function applyDetailMedia({
  doc, root, productKey, workspace = null, versions = null, preview = null,
}) {
  if (!doc || !root) return false;
  const variants = workspace ? workspace.variants : null;
  renderDetailCover({
    doc,
    root,
    productKey,
    versions: versions || [],
    preview,
    mediaKnown: Boolean(versions),
  });
  for (const row of queryAll(root, SELECTORS.variantRow)) {
    const variantId = (typeof row.getAttribute === "function"
      ? row.getAttribute("data-variant-id") : "") || "";
    renderVariantMedia({
      doc,
      row,
      productKey,
      variant: variants ? (variants.get(variantId) || null) : null,
      versions: versions || [],
      preview,
      heroKnown: Boolean(versions),
      detailKnown: Boolean(workspace),
    });
  }
  return true;
}

//: 更新顶部状态行（``aria-live="polite"``）。
export function setMediaStatus(root, text) {
  const status = query(root, SELECTORS.mediaStatus);
  if (!status) return false;
  status.textContent = text;
  return true;
}

/**
 * 拉取两个既有只读端点并整体套用渲染。
 *
 * 任一端点失败都保持页面其余内容可用，并给出稳定中文状态说明；不重试、不写回。
 */
export async function refreshDetailMedia({
  doc, root, productKey, preview = null, fetchImpl = null,
}) {
  setMediaStatus(root, MEDIA_STRINGS.loading);
  const [workspaceResult, versionsResult] = await Promise.all([
    fetchMediaData(fetchImpl, MEDIA_API.workspace(productKey)),
    fetchMediaData(fetchImpl, MEDIA_API.heroVersions(productKey)),
  ]);
  const workspace = workspaceResult.ok
    ? normalizeWorkspace(workspaceResult.data, productKey) : null;
  const versions = versionsResult.ok
    ? normalizeHeroVersions(versionsResult.data) : null;
  applyDetailMedia({ doc, root, productKey, workspace, versions, preview });
  setMediaStatus(root, mediaStatusText({
    workspaceOk: Boolean(workspace),
    versionsOk: Boolean(versions),
    routeMissing: Boolean(workspaceResult.routeMissing && versionsResult.routeMissing),
  }));
  return { workspace, versions };
}

/* ---------------------------------------------------------------------------
 * 浏览器初始化（模块顶层零 DOM 副作用；document 缺失时不执行）
 * ------------------------------------------------------------------------- */

/** 从页面壳初始化（返回 Promise；缺 DOM / 缺商品 key 时返回 ``null``）。 */
export function initProductDetailMedia(options = {}) {
  const doc = options.document
    || (typeof document !== "undefined" ? document : null);
  const win = options.window || (typeof window !== "undefined" ? window : null);
  if (!doc || typeof doc.querySelector !== "function") return null;
  const root = options.root || doc.querySelector(SELECTORS.root);
  if (!root) return null;
  const productKey = options.productKey
    || (typeof root.getAttribute === "function"
      ? root.getAttribute("data-product-key") : "") || "";
  if (!isSafeProductKey(productKey)) return null;
  const preview = options.preview
    || (win && win.CommerceOpsMediaPreview) || null;
  const fetchImpl = options.fetchImpl
    || (win && typeof win.fetch === "function" ? win.fetch.bind(win) : null);
  return refreshDetailMedia({ doc, root, productKey, preview, fetchImpl });
}

if (typeof document !== "undefined" && document) {
  initProductDetailMedia();
}
