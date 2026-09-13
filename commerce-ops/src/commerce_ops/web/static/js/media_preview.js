/* Commerce Ops Platform · 共享图片预览层（media_preview.js）。
 *
 * 定位：商品详情页与图片管理页共用的**同页大图预览层**。无框架、无第三方依赖、无构建
 * 步骤，按现有静态资源方式加载（与 channel.js / media.js 等一致）：
 *     <link rel="stylesheet" href="/static/css/media_preview.css" />
 *     <script type="module" src="/static/js/media_preview.js"></script>
 * 加载后暴露稳定全局入口 ``window.CommerceOpsMediaPreview``（同时保留 ES Module 具名
 * 导出，页面也可 ``import``）。页面只调用该 API，不直接构造预览层 DOM。
 *
 * 冻结合同（后续页面依赖，变更须走 Codex 审核）：
 *   · ``open({ src, alt, title, filename, onClose })`` → boolean。``src`` 必须是受控
 *     相对路径：拒绝 ``javascript:`` / ``data:`` / 绝对 ``scheme:`` 来源、协议相对
 *     ``//host``、空白字符与控制字符。
 *   · ``close(reason)`` 幂等；显式关闭按钮、点击遮罩、Escape 均可关闭，不存在“无法
 *     关闭的遮罩”。
 *   · 打开时焦点移入预览层（关闭按钮），关闭后恢复到触发缩略图（触发元素已被移除时
 *     不强行聚焦，且不影响关闭）。
 *   · 图片加载失败显示中文失败态（``role="alert"``），遮罩与关闭按钮保持可用。
 *   · 所有动态文本走 ``textContent`` / DOM API；无 innerHTML / 内联事件 / 外部资源 /
 *     网络请求。
 *   · 模块顶层零 DOM 副作用：无 ``document`` / ``window`` 时 import 不触碰 DOM。
 *
 * 可测性：``createMediaPreview({ document, window, container, onClose })`` 返回一个
 * 独立实例（确定性注入依赖，供 Node 合同测试使用）；模块级默认实例只在浏览器
 * 首次调用时按全局 ``document`` / ``window`` 惰性创建。
 */

/* ---------------------------------------------------------------------------
 * 冻结常量
 * ------------------------------------------------------------------------- */

//: 预览层 DOM 合同 id（结构断言与后续页面样式一并依赖）。
export const MEDIA_PREVIEW_IDS = Object.freeze({
  overlay: "media-preview",
  dialog: "media-preview-dialog",
  title: "media-preview-title",
  close: "media-preview-close",
  stage: "media-preview-stage",
  image: "media-preview-image",
  status: "media-preview-status",
  error: "media-preview-error",
  alt: "media-preview-alt",
});

//: 预览层 CSS class 合同（与 static/css/media_preview.css 一一对应）。
export const MEDIA_PREVIEW_CLASSES = Object.freeze({
  overlay: "media-preview",
  dialog: "media-preview-dialog",
  head: "media-preview-head",
  title: "media-preview-title",
  close: "media-preview-close",
  stage: "media-preview-stage",
  image: "media-preview-image",
  status: "media-preview-status",
  error: "media-preview-error",
  alt: "media-preview-alt",
  bodyOpen: "media-preview-open",
});

//: 预览层状态机取值（写入 overlay 的 ``data-state``，供样式与测试使用）。
export const MEDIA_PREVIEW_STATES = Object.freeze({
  loading: "loading",
  loaded: "loaded",
  error: "error",
  closed: "closed",
});

//: 中文文案（界面语言为中文；服务端 / 平台字段不在此翻译）。
export const MEDIA_PREVIEW_STRINGS = Object.freeze({
  dialogLabel: "图片预览",
  closeLabel: "关闭图片预览",
  closeText: "关闭",
  loading: "正在加载图片…",
  error: "图片加载失败，请关闭预览后重试",
  altFallback: "商品图片",
  titleFallback: "图片预览",
});

//: 关闭原因（``close(reason)`` 与 ``onClose({ reason })`` 使用）。
export const MEDIA_PREVIEW_CLOSE_REASONS = Object.freeze({
  manual: "manual",
  closeButton: "close-button",
  backdrop: "backdrop",
  escape: "escape",
  destroy: "destroy",
});

//: 绝对 URL scheme（``javascript:`` / ``data:`` / ``https:`` …）一律拒绝。
const ABSOLUTE_SCHEME_RE = /^[A-Za-z][A-Za-z0-9+.-]*:/;
//: 图片 src 中的空白（含编码前裸空格 / 制表 / 换行）与控制字符一律拒绝。
const SRC_FORBIDDEN_RE = /[\s\u0000-\u001F\u007F]/;
//: 展示文本清洗：控制字符替换为空格，避免不可见字符进入 textContent。
const TEXT_CONTROL_RE = /[\u0000-\u001F\u007F]/g;

/* ---------------------------------------------------------------------------
 * 纯函数（确定性、无 DOM）
 * ------------------------------------------------------------------------- */

/**
 * 受控图片地址校验：只接受同源相对路径。
 *
 * 拒绝：非字符串 / 空串 / 仅空白 / 含任何空白或控制字符 / 含 ``scheme:`` 前缀
 * （``javascript:``、``data:``、``https:`` 等）/ 协议相对（``//host``）。
 */
export function isSafePreviewSrc(src) {
  if (typeof src !== "string") return false;
  if (src === "" || src.trim() === "") return false;
  if (SRC_FORBIDDEN_RE.test(src)) return false;
  if (src.startsWith("//")) return false;
  if (ABSOLUTE_SCHEME_RE.test(src)) return false;
  return true;
}

/** 展示文本清洗：非字符串 → 空串；控制字符 → 空格；去首尾空白。 */
export function cleanPreviewText(value) {
  if (typeof value !== "string") return "";
  return value.replace(TEXT_CONTROL_RE, " ").trim();
}

/**
 * 归一化预览请求。
 *
 * 返回冻结的 ``{ src, alt, title }``；``src`` 非法时返回 ``null``（调用方 fail-closed，
 * 不构建任何 DOM）。``alt`` 取 alt → title → filename → 兜底；``title`` 取 title →
 * filename → alt → 兜底，保证对话框始终有可读名称。
 */
export function normalizePreviewContent(input) {
  if (input === null || typeof input !== "object") return null;
  if (!isSafePreviewSrc(input.src)) return null;
  const alt = cleanPreviewText(input.alt);
  const title = cleanPreviewText(input.title);
  const filename = cleanPreviewText(input.filename);
  const altText = alt || title || filename || MEDIA_PREVIEW_STRINGS.altFallback;
  const titleText = title || filename || alt || MEDIA_PREVIEW_STRINGS.titleFallback;
  return Object.freeze({ src: input.src, alt: altText, title: titleText });
}

/**
 * 键盘动作判定：Escape / Esc → ``"close"``；Tab → ``"trap"``（焦点留在预览层内）；
 * 其余按键不拦截（返回 ``null``）。
 */
export function keyboardPreviewAction(event) {
  if (event === null || typeof event !== "object") return null;
  const key = event.key;
  if (key === "Escape" || key === "Esc") return "close";
  if (key === "Tab") return "trap";
  return null;
}

/* ---------------------------------------------------------------------------
 * 实例
 * ------------------------------------------------------------------------- */

/**
 * 创建一个图片预览层实例。
 *
 * ``options.document`` / ``options.window`` 可显式注入（测试）；省略时按全局对象惰性
 * 解析。``options.container`` 覆盖挂载点（默认 ``document.body``）。``options.onClose``
 * 为实例级关闭回调，调用级 ``onClose`` 优先。
 */
export function createMediaPreview(options = {}) {
  const IDS = MEDIA_PREVIEW_IDS;
  const CLASSES = MEDIA_PREVIEW_CLASSES;
  const STRINGS = MEDIA_PREVIEW_STRINGS;
  const STATES = MEDIA_PREVIEW_STATES;
  const REASONS = MEDIA_PREVIEW_CLOSE_REASONS;

  let doc = options.document || null;
  let win = options.window || null;
  let nodes = null;
  let isOpen = false;
  let current = null;
  let restoreTarget = null;
  let keydownHost = null;

  function resolveDocument() {
    if (!doc && typeof document !== "undefined" && document) doc = document;
    return doc;
  }

  function resolveWindow() {
    if (!win && typeof window !== "undefined" && window) win = window;
    return win;
  }

  //: 键盘监听宿主：优先 window（与全局 API 名一致），退化到 document。
  function resolveKeydownHost() {
    const w = resolveWindow();
    if (w && typeof w.addEventListener === "function") return w;
    const d = resolveDocument();
    if (d && typeof d.addEventListener === "function") return d;
    return null;
  }

  function mountPoint(d) {
    return options.container || (d ? d.body : null);
  }

  /* ---- DOM 构建（只做一次；打开只切换 hidden / 文本） ---- */

  function buildNodes() {
    const d = resolveDocument();
    if (!d || typeof d.createElement !== "function") return null;

    const overlay = d.createElement("div");
    overlay.id = IDS.overlay;
    overlay.className = CLASSES.overlay;
    overlay.setAttribute("role", "presentation");
    overlay.setAttribute("data-state", STATES.closed);
    overlay.hidden = true;

    const dialog = d.createElement("div");
    dialog.id = IDS.dialog;
    dialog.className = CLASSES.dialog;
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-label", STRINGS.dialogLabel);
    dialog.setAttribute("aria-labelledby", IDS.title);

    const head = d.createElement("div");
    head.className = CLASSES.head;

    const title = d.createElement("p");
    title.id = IDS.title;
    title.className = CLASSES.title;
    title.textContent = "";

    const closeButton = d.createElement("button");
    closeButton.id = IDS.close;
    closeButton.className = CLASSES.close;
    closeButton.setAttribute("type", "button");
    closeButton.setAttribute("aria-label", STRINGS.closeLabel);
    closeButton.textContent = STRINGS.closeText;

    head.appendChild(title);
    head.appendChild(closeButton);

    const stage = d.createElement("div");
    stage.id = IDS.stage;
    stage.className = CLASSES.stage;

    const image = d.createElement("img");
    image.id = IDS.image;
    image.className = CLASSES.image;
    image.setAttribute("alt", "");
    image.setAttribute("decoding", "async");

    const status = d.createElement("p");
    status.id = IDS.status;
    status.className = CLASSES.status;
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    status.textContent = STRINGS.loading;
    status.hidden = true;

    const error = d.createElement("p");
    error.id = IDS.error;
    error.className = CLASSES.error;
    error.setAttribute("role", "alert");
    error.textContent = STRINGS.error;
    error.hidden = true;

    stage.appendChild(image);
    stage.appendChild(status);
    stage.appendChild(error);

    const alt = d.createElement("p");
    alt.id = IDS.alt;
    alt.className = CLASSES.alt;
    alt.hidden = true;

    dialog.appendChild(head);
    dialog.appendChild(stage);
    dialog.appendChild(alt);
    overlay.appendChild(dialog);

    return {
      overlay, dialog, head, title, closeButton, stage, image, status, error, alt,
    };
  }

  function ensureNodes() {
    if (nodes) return nodes;
    const built = buildNodes();
    if (!built) return null;
    built.closeButton.addEventListener("click", onCloseButtonClick);
    built.overlay.addEventListener("click", onOverlayClick);
    built.image.addEventListener("load", onImageLoad);
    built.image.addEventListener("error", onImageError);
    nodes = built;
    return nodes;
  }

  function adopt() {
    const d = resolveDocument();
    const mount = mountPoint(d);
    if (!mount || typeof mount.appendChild !== "function") return;
    const overlay = nodes.overlay;
    if (overlay.parentNode !== mount) mount.appendChild(overlay);
  }

  /* ---- 状态绘制 ---- */

  function focusCloseButton() {
    const button = nodes ? nodes.closeButton : null;
    if (button && typeof button.focus === "function") {
      try {
        button.focus();
      } catch (err) {
        /* 关闭按钮不可聚焦时仍保持层可关闭（Escape / 遮罩 / 点击关闭按钮） */
      }
    }
  }

  function paintState(state) {
    if (!nodes) return;
    nodes.overlay.setAttribute("data-state", state);
    const busy = state === STATES.loading ? "true" : "false";
    nodes.stage.setAttribute("aria-busy", busy);
  }

  function paintLoaded() {
    if (!nodes) return;
    nodes.image.hidden = false;
    nodes.status.hidden = true;
    nodes.status.textContent = "";
    nodes.error.hidden = true;
    paintState(STATES.loaded);
  }

  function paintFailed() {
    if (!nodes) return;
    nodes.image.hidden = true;
    nodes.status.hidden = true;
    nodes.status.textContent = "";
    nodes.error.hidden = false;
    paintState(STATES.error);
  }

  /* ---- 事件回调 ---- */

  function onCloseButtonClick(event) {
    if (event && typeof event.preventDefault === "function") event.preventDefault();
    close(REASONS.closeButton);
  }

  function onOverlayClick(event) {
    if (!isOpen || !nodes || !event) return;
    // 只有直接点击遮罩本身才关闭；点击对话框 / 图片不关闭。
    if (event.target === nodes.overlay) close(REASONS.backdrop);
  }

  function onImageLoad() {
    if (!isOpen) return;
    paintLoaded();
  }

  function onImageError() {
    if (!isOpen) return;
    paintFailed();
  }

  function onKeydown(event) {
    if (!isOpen) return;
    const action = keyboardPreviewAction(event);
    if (action === "close") {
      if (typeof event.preventDefault === "function") event.preventDefault();
      close(REASONS.escape);
      return;
    }
    if (action === "trap") {
      // 预览层内只有关闭按钮可聚焦：Tab / Shift+Tab 都停留在它上面。
      if (typeof event.preventDefault === "function") event.preventDefault();
      focusCloseButton();
    }
  }

  /* ---- 公共 API ---- */

  /** 打开预览。返回是否成功打开（非法 src 或缺 DOM 环境时返回 false）。 */
  function open(input) {
    const content = normalizePreviewContent(input);
    if (!content) return false;
    const d = resolveDocument();
    if (!d || typeof d.createElement !== "function") return false;
    const mount = mountPoint(d);
    if (!mount || typeof mount.appendChild !== "function") return false;
    const dom = ensureNodes();
    if (!dom) return false;

    const reopening = isOpen;
    if (!reopening) {
      restoreTarget = d.activeElement || null;
    }
    isOpen = true;
    current = {
      ...content,
      onClose: input && typeof input.onClose === "function"
        ? input.onClose
        : (typeof options.onClose === "function" ? options.onClose : null),
    };

    adopt();

    dom.overlay.hidden = false;
    dom.title.textContent = content.title;
    dom.image.setAttribute("alt", content.alt);
    const altDiffers = content.alt !== content.title;
    dom.alt.textContent = altDiffers ? content.alt : "";
    dom.alt.hidden = !altDiffers;
    // 加载中不显示图片（避免重新打开时短暂展示上一张图），成功加载后才显示。
    dom.image.hidden = true;
    dom.error.hidden = true;
    dom.status.hidden = false;
    dom.status.textContent = STRINGS.loading;
    dom.image.setAttribute("src", content.src);
    paintState(STATES.loading);

    if (d && d.body && d.body.classList && typeof d.body.classList.add === "function") {
      d.body.classList.add(CLASSES.bodyOpen);
    }
    if (!reopening) {
      keydownHost = resolveKeydownHost();
      if (keydownHost) keydownHost.addEventListener("keydown", onKeydown);
      focusCloseButton();
    }

    // 命中浏览器缓存时不会再次触发 load：按 complete / naturalWidth 立即定态。
    if (dom.image.complete === true) {
      const width = typeof dom.image.naturalWidth === "number" ? dom.image.naturalWidth : 0;
      if (width > 0) paintLoaded();
      else paintFailed();
    }
    return true;
  }

  /** 关闭预览（幂等）。返回是否真的由“打开”转为“关闭”。 */
  function close(reason = REASONS.manual) {
    if (!isOpen) return false;
    isOpen = false;
    const requested = current;
    current = null;

    const d = resolveDocument();
    const dom = nodes;
    if (dom) {
      dom.overlay.hidden = true;
      dom.image.removeAttribute("src");
      dom.image.setAttribute("alt", "");
      dom.image.hidden = false;
      dom.title.textContent = "";
      dom.alt.textContent = "";
      dom.alt.hidden = true;
      dom.status.hidden = true;
      dom.status.textContent = "";
      dom.error.hidden = true;
      dom.stage.setAttribute("aria-busy", "false");
      paintState(STATES.closed);
    }
    if (keydownHost && typeof keydownHost.removeEventListener === "function") {
      keydownHost.removeEventListener("keydown", onKeydown);
    }
    keydownHost = null;

    const target = restoreTarget;
    restoreTarget = null;
    if (target && target.isConnected !== false && typeof target.focus === "function") {
      try {
        target.focus();
      } catch (err) {
        /* 触发元素已不可聚焦：跳过恢复，不能因此阻断关闭 */
      }
    }

    if (d && d.body && d.body.classList && typeof d.body.classList.remove === "function") {
      d.body.classList.remove(CLASSES.bodyOpen);
    }

    if (requested && typeof requested.onClose === "function") {
      try {
        requested.onClose({ reason: reason || REASONS.manual });
      } catch (err) {
        /* 页面回调异常不得影响遮罩已关闭的事实 */
      }
    }
    return true;
  }

  /** 当前是否打开。 */
  function isVisible() {
    return isOpen;
  }

  /** 当前预览内容的只读快照（未打开时为 null）。 */
  function content() {
    if (!current) return null;
    return Object.freeze({ src: current.src, alt: current.alt, title: current.title });
  }

  /** 销毁实例：关闭并移除预览层 DOM 与全局键盘监听（幂等）。 */
  function destroy() {
    if (isOpen) close(REASONS.destroy);
    if (nodes) {
      const dom = nodes;
      dom.closeButton.removeEventListener("click", onCloseButtonClick);
      dom.overlay.removeEventListener("click", onOverlayClick);
      dom.image.removeEventListener("load", onImageLoad);
      dom.image.removeEventListener("error", onImageError);
      if (dom.overlay.parentNode && typeof dom.overlay.remove === "function") {
        dom.overlay.remove();
      }
      nodes = null;
    }
    if (keydownHost && typeof keydownHost.removeEventListener === "function") {
      keydownHost.removeEventListener("keydown", onKeydown);
    }
    keydownHost = null;
    restoreTarget = null;
    current = null;
    return true;
  }

  return Object.freeze({
    open,
    close,
    isOpen: isVisible,
    current: content,
    destroy,
  });
}

/* ---------------------------------------------------------------------------
 * 模块级默认实例 + 稳定全局 API
 * ------------------------------------------------------------------------- */

let defaultPreview = null;

function defaultInstance() {
  if (!defaultPreview) defaultPreview = createMediaPreview();
  return defaultPreview;
}

/** 打开共享预览层（浏览器默认实例）。 */
export function openMediaPreview(input) {
  return defaultInstance().open(input);
}

/** 关闭共享预览层（幂等）。 */
export function closeMediaPreview(reason) {
  return defaultInstance().close(reason);
}

/** 共享预览层当前是否打开。 */
export function isMediaPreviewOpen() {
  return defaultInstance().isOpen();
}

/** 稳定全局 API（window.CommerceOpsMediaPreview）的冻结形状。 */
export const MEDIA_PREVIEW_API = Object.freeze({
  open: openMediaPreview,
  close: closeMediaPreview,
  isOpen: isMediaPreviewOpen,
  create: createMediaPreview,
  isSafePreviewSrc,
  normalizePreviewContent,
  cleanPreviewText,
  keyboardPreviewAction,
  ids: MEDIA_PREVIEW_IDS,
  classes: MEDIA_PREVIEW_CLASSES,
  states: MEDIA_PREVIEW_STATES,
  strings: MEDIA_PREVIEW_STRINGS,
  closeReasons: MEDIA_PREVIEW_CLOSE_REASONS,
});

if (typeof window !== "undefined" && window) {
  window.CommerceOpsMediaPreview = MEDIA_PREVIEW_API;
}
