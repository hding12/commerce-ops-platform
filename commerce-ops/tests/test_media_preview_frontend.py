"""共享图片预览层（media_preview.js / media_preview.css）前端合同测试。

范围与边界：

- **只测本任务新增的两个静态资源与它们的 DOM / 行为合同**：JS 侧用 Node 以最小
  手写 DOM 桩执行（无 jsdom、无网络、无外部依赖），覆盖打开 / 显式关闭 / 遮罩关闭 /
  Escape 关闭 / Tab 焦点陷阱 / 焦点恢复 / 图片加载失败空态 / 非法 src fail-closed /
  全局 API 暴露；另有源码级词面合同（无 innerHTML、无外部 URL、无依赖、无内联事件）。
- **只使用合成数据与自建 DOM 桩**：不读取正式数据根 / workspace / state / secrets /
  日志 / 媒体 / `.env`，不访问网络，不调用任何后端 API。
- 真实浏览器点击验收仍由 Codex 主代理执行；本测试提供可复现的契约证据。

无 Node 时行为测试跳过（与 tests/test_media_frontend_contracts.py 一致）。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_STATIC = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static"
)
_JS_PATH = _STATIC / "js" / "media_preview.js"
_CSS_PATH = _STATIC / "css" / "media_preview.css"

#: JS / CSS 共用的 class 合同（两文件必须同时出现）。
_CLASS_NAMES = (
    "media-preview",
    "media-preview-dialog",
    "media-preview-head",
    "media-preview-title",
    "media-preview-close",
    "media-preview-stage",
    "media-preview-image",
    "media-preview-status",
    "media-preview-error",
    "media-preview-alt",
    "media-preview-open",
)

#: 冻结 DOM id 合同。
_ID_NAMES = (
    "media-preview",
    "media-preview-dialog",
    "media-preview-title",
    "media-preview-close",
    "media-preview-stage",
    "media-preview-image",
    "media-preview-status",
    "media-preview-error",
    "media-preview-alt",
)


# ================================================================ Node 行为驱动

_DRIVER = r'''
import assert from "node:assert/strict";

import * as mod from "./media_preview.mjs";

/* ---------------- 最小 DOM 桩（无外部依赖） ---------------- */

class FakeClassList {
  constructor() { this.items = new Set(); }
  add(...names) { names.forEach((name) => this.items.add(name)); }
  remove(...names) { names.forEach((name) => this.items.delete(name)); }
  contains(name) { return this.items.has(name); }
}

class FakeNode {
  constructor(tag, doc) {
    this.tagName = String(tag).toUpperCase();
    this.ownerDocument = doc;
    this.attrs = Object.create(null);
    this.children = [];
    this.parentNode = null;
    this.listeners = new Map();
    this.classList = new FakeClassList();
    this.hidden = false;
    this.textContent = "";
    this.className = "";
    this.id = "";
    this.complete = false;
    this.naturalWidth = 0;
  }
  setAttribute(name, value) {
    const text = String(value);
    this.attrs[name] = text;
    if (!name.includes("-")) this[name] = text;
  }
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
  removeAttribute(name) {
    delete this.attrs[name];
    if (!name.includes("-")) this[name] = "";
  }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  append(...items) { items.forEach((item) => this.appendChild(item)); }
  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) this.children.splice(index, 1);
    child.parentNode = null;
    return child;
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }
  removeEventListener(type, handler) {
    const list = this.listeners.get(type) || [];
    const index = list.indexOf(handler);
    if (index >= 0) list.splice(index, 1);
  }
  listenerCount(type) { return (this.listeners.get(type) || []).length; }
  dispatch(type, event = {}) {
    for (const handler of [...(this.listeners.get(type) || [])]) handler(event);
  }
  focus() { if (this.ownerDocument) this.ownerDocument.activeElement = this; }
  findById(id) {
    if (this.id === id) return this;
    for (const child of this.children) {
      const hit = child.findById(id);
      if (hit) return hit;
    }
    return null;
  }
  get isConnected() {
    let node = this;
    while (node) {
      if (node === this.ownerDocument.documentElement) return true;
      node = node.parentNode;
    }
    return false;
  }
}

class FakeDocument extends FakeNode {
  constructor() {
    super("#document", null);
    this.ownerDocument = this;
    this.documentElement = new FakeNode("html", this);
    this.documentElement.parentNode = this;
    this.body = new FakeNode("body", this);
    this.documentElement.appendChild(this.body);
    this.activeElement = this.body;
  }
  createElement(tag) { return new FakeNode(tag, this); }
  getElementById(id) { return this.documentElement.findById(id); }
}

class FakeWindow extends FakeNode {
  constructor(doc) { super("#window", doc); }
}

function newEnv(options = {}) {
  const doc = new FakeDocument();
  const win = new FakeWindow(doc);
  const preview = mod.createMediaPreview({ document: doc, window: win, ...options });
  return { doc, win, preview };
}

function nodesOf(doc) {
  return {
    overlay: doc.getElementById("media-preview"),
    dialog: doc.getElementById("media-preview-dialog"),
    title: doc.getElementById("media-preview-title"),
    close: doc.getElementById("media-preview-close"),
    stage: doc.getElementById("media-preview-stage"),
    image: doc.getElementById("media-preview-image"),
    status: doc.getElementById("media-preview-status"),
    error: doc.getElementById("media-preview-error"),
    alt: doc.getElementById("media-preview-alt"),
  };
}

function addTrigger(doc, id) {
  const trigger = doc.createElement("button");
  trigger.id = id;
  doc.body.appendChild(trigger);
  return trigger;
}

/* ---------------- 1) 模块顶层零副作用（无 window / document） ---------------- */

assert.equal("CommerceOpsMediaPreview" in globalThis, false,
  "模块 import 不得写入全局命名空间");
assert.equal(typeof globalThis.document, "undefined");
assert.equal(typeof mod.createMediaPreview, "function");
assert.equal(typeof mod.openMediaPreview, "function");
assert.equal(typeof mod.closeMediaPreview, "function");
assert.equal(typeof mod.isMediaPreviewOpen, "function");
assert.equal(typeof mod.MEDIA_PREVIEW_API, "object");

/* ---------------- 2) 纯函数：受控 src / 内容归一 / 键盘动作 ---------------- */

const okSrc = "/api/v1/products/calzas-rojas/gallery/" + "a".repeat(64);
assert.equal(mod.isSafePreviewSrc(okSrc), true);
assert.equal(mod.isSafePreviewSrc("images/a.png"), true);
assert.equal(mod.isSafePreviewSrc(""), false);
assert.equal(mod.isSafePreviewSrc("   "), false);
assert.equal(mod.isSafePreviewSrc(42), false);
assert.equal(mod.isSafePreviewSrc(null), false);
assert.equal(mod.isSafePreviewSrc(undefined), false);
assert.equal(mod.isSafePreviewSrc("javascript:alert(1)"), false);
assert.equal(mod.isSafePreviewSrc("data:image/png;base64,AAAA"), false);
assert.equal(mod.isSafePreviewSrc("HTTPS://example.invalid/a.png"), false);
assert.equal(mod.isSafePreviewSrc("//example.invalid/a.png"), false);
assert.equal(mod.isSafePreviewSrc("/a b.png"), false);
assert.equal(mod.isSafePreviewSrc("/a\nb.png"), false);

const full = mod.normalizePreviewContent(
  { src: "/a.png", alt: "红色连衣裙正面", title: "主图 v3" });
assert.deepEqual({ ...full }, { src: "/a.png", alt: "红色连衣裙正面", title: "主图 v3" });
assert.equal(Object.isFrozen(full), true);

const byFilename = mod.normalizePreviewContent({ src: "/a.png", filename: "a.png" });
assert.equal(byFilename.alt, "a.png");
assert.equal(byFilename.title, "a.png");

const byTitle = mod.normalizePreviewContent({ src: "/a.png", title: "主图" });
assert.equal(byTitle.alt, "主图");
assert.equal(byTitle.title, "主图");

const fallback = mod.normalizePreviewContent({ src: "/a.png" });
assert.equal(fallback.alt, "商品图片");
assert.equal(fallback.title, "图片预览");

assert.equal(mod.normalizePreviewContent({ src: "javascript:1" }), null);
assert.equal(mod.normalizePreviewContent("x"), null);
assert.equal(mod.normalizePreviewContent(null), null);
assert.equal(mod.normalizePreviewContent({ src: "  " }), null);

const cleaned = mod.normalizePreviewContent({ src: "/a.png", alt: "  A\u0000B  " });
assert.equal(cleaned.alt, "A B");
assert.equal(cleaned.title, "A B");

assert.equal(mod.keyboardPreviewAction({ key: "Escape" }), "close");
assert.equal(mod.keyboardPreviewAction({ key: "Esc" }), "close");
assert.equal(mod.keyboardPreviewAction({ key: "Tab" }), "trap");
assert.equal(mod.keyboardPreviewAction({ key: "Enter" }), null);
assert.equal(mod.keyboardPreviewAction(null), null);

/* ---------------- 3) 打开：结构 / 焦点移入 / 加载中 ---------------- */

{
  const { doc, win, preview } = newEnv();
  const trigger = addTrigger(doc, "thumb-1");
  trigger.focus();
  assert.equal(doc.activeElement, trigger);

  const reasons = [];
  const opened = preview.open({
    src: okSrc, alt: "红色连衣裙正面", title: "主图 v3",
    onClose: (info) => reasons.push(info.reason),
  });
  assert.equal(opened, true);
  assert.equal(preview.isOpen(), true);
  assert.equal(win.listenerCount("keydown"), 1);

  const n = nodesOf(doc);
  for (const [name, node] of Object.entries(n)) {
    assert.ok(node, "预览层缺少节点：" + name);
  }
  assert.equal(n.overlay.className, "media-preview");
  assert.equal(n.overlay.getAttribute("role"), "presentation");
  assert.equal(n.overlay.hidden, false);
  assert.equal(n.overlay.getAttribute("data-state"), "loading");
  assert.equal(n.dialog.getAttribute("role"), "dialog");
  assert.equal(n.dialog.getAttribute("aria-modal"), "true");
  assert.equal(n.dialog.getAttribute("aria-label"), "图片预览");
  assert.equal(n.dialog.getAttribute("aria-labelledby"), "media-preview-title");
  assert.equal(n.title.textContent, "主图 v3");
  assert.equal(n.image.getAttribute("src"), okSrc);
  assert.equal(n.image.getAttribute("alt"), "红色连衣裙正面");
  assert.equal(n.image.hidden, true, "加载中不得显示上一张图");
  assert.equal(n.status.hidden, false);
  assert.equal(n.status.getAttribute("role"), "status");
  assert.equal(n.stage.getAttribute("aria-busy"), "true");
  assert.equal(n.error.hidden, true);
  assert.equal(n.error.getAttribute("role"), "alert");
  assert.match(n.error.textContent, /加载失败/);
  assert.equal(n.close.getAttribute("type"), "button");
  assert.equal(n.close.getAttribute("aria-label"), "关闭图片预览");
  assert.equal(n.close.textContent, "关闭");
  assert.equal(n.alt.textContent, "红色连衣裙正面");
  assert.equal(n.alt.hidden, false);
  assert.equal(doc.body.classList.contains("media-preview-open"), true);
  assert.equal(doc.activeElement, n.close, "打开后焦点应移入预览层关闭按钮");
  assert.equal(doc.body.children.filter((child) => child.id === "media-preview").length, 1);

  // 加载成功：隐藏加载态，遮罩仍打开
  n.image.dispatch("load", {});
  assert.equal(n.overlay.getAttribute("data-state"), "loaded");
  assert.equal(n.status.hidden, true);
  assert.equal(n.error.hidden, true);
  assert.equal(n.image.hidden, false);
  assert.equal(n.stage.getAttribute("aria-busy"), "false");

  // 显式关闭按钮：关闭 + 焦点恢复到触发缩略图 + 监听清理 + 回调原因
  n.close.dispatch("click", { preventDefault() {} });
  assert.equal(preview.isOpen(), false);
  assert.equal(n.overlay.hidden, true);
  assert.equal(n.overlay.getAttribute("data-state"), "closed");
  assert.equal(n.image.getAttribute("src"), null);
  assert.equal(doc.body.classList.contains("media-preview-open"), false);
  assert.equal(win.listenerCount("keydown"), 0);
  assert.equal(doc.activeElement, trigger, "关闭后焦点应恢复到触发缩略图");
  assert.deepEqual(reasons, ["close-button"]);
  assert.equal(preview.close(), false, "重复关闭必须幂等");
  assert.equal(preview.current(), null);
}

/* ---------------- 4) Escape 关闭 + 关闭后事件无副作用 ---------------- */

{
  const { doc, win, preview } = newEnv();
  const trigger = addTrigger(doc, "thumb-2");
  trigger.focus();
  const reasons = [];
  preview.open({ src: "/b.png", alt: "B", title: "B",
    onClose: (info) => reasons.push(info.reason) });
  const n = nodesOf(doc);

  win.dispatch("keydown", { key: "Escape", preventDefault() {} });
  assert.equal(preview.isOpen(), false);
  assert.equal(n.overlay.hidden, true);
  assert.equal(doc.activeElement, trigger);
  assert.deepEqual(reasons, ["escape"]);
  assert.equal(win.listenerCount("keydown"), 0);

  // 关闭后：Escape / 图片 error 事件都不得再产生状态变化或报错
  win.dispatch("keydown", { key: "Escape", preventDefault() {} });
  n.image.dispatch("error", {});
  assert.equal(preview.isOpen(), false);
  assert.equal(n.overlay.getAttribute("data-state"), "closed");

  // Tab 焦点陷阱：打开期间 Tab 停在关闭按钮上，且不关闭
  preview.open({ src: "/b2.png", alt: "B2", title: "B2" });
  trigger.focus();
  win.dispatch("keydown", { key: "Tab", preventDefault() {} });
  assert.equal(doc.activeElement, nodesOf(doc).close);
  assert.equal(preview.isOpen(), true);
  win.dispatch("keydown", { key: "Enter", preventDefault() {} });
  assert.equal(preview.isOpen(), true);
  preview.close();
}

/* ---------------- 5) 遮罩关闭：只认遮罩本体点击 ---------------- */

{
  const { doc, preview } = newEnv();
  const reasons = [];
  preview.open({ src: "/c.png", alt: "C", title: "C",
    onClose: (info) => reasons.push(info.reason) });
  const n = nodesOf(doc);

  n.dialog.dispatch("click", { target: n.dialog });
  assert.equal(preview.isOpen(), true, "点击对话框内部不得关闭");
  n.overlay.dispatch("click", { target: n.dialog });
  assert.equal(preview.isOpen(), true, "冒泡事件 target 非遮罩本体时不得关闭");
  n.overlay.dispatch("click", { target: n.image });
  assert.equal(preview.isOpen(), true, "点击图片不得关闭");
  n.overlay.dispatch("click", { target: n.overlay });
  assert.equal(preview.isOpen(), false, "点击遮罩本体会关闭");
  assert.equal(n.overlay.hidden, true);
  assert.deepEqual(reasons, ["backdrop"]);
}

/* ---------------- 6) 图片加载失败：明确失败态且仍可关闭 ---------------- */

{
  const { doc, preview } = newEnv();
  preview.open({ src: "/missing.png", alt: "缺失图", title: "缺失图" });
  const n = nodesOf(doc);
  assert.equal(n.overlay.getAttribute("data-state"), "loading");

  n.image.dispatch("error", {});
  assert.equal(n.overlay.getAttribute("data-state"), "error");
  assert.equal(n.error.hidden, false);
  assert.match(n.error.textContent, /图片加载失败，请关闭预览后重试/);
  assert.equal(n.status.hidden, true);
  assert.equal(n.image.hidden, true);
  assert.equal(n.stage.getAttribute("aria-busy"), "false");

  // 失败态仍可经关闭按钮关闭（不留下无法关闭的遮罩）
  assert.equal(n.close.listenerCount("click"), 1);
  n.close.dispatch("click", { preventDefault() {} });
  assert.equal(preview.isOpen(), false);
  assert.equal(n.overlay.hidden, true);

  // 命中缓存且 naturalWidth=0：open 即刻判定失败态
  n.image.complete = true;
  n.image.naturalWidth = 0;
  preview.open({ src: "/cached-bad.png", alt: "缓存坏图", title: "缓存坏图" });
  assert.equal(n.overlay.getAttribute("data-state"), "error");
  assert.equal(n.error.hidden, false);
  assert.equal(n.image.hidden, true);
  preview.close();

  // 命中缓存且 naturalWidth>0：open 即刻判定成功态
  n.image.complete = true;
  n.image.naturalWidth = 1024;
  preview.open({ src: "/cached-ok.png", alt: "缓存好图", title: "缓存好图" });
  assert.equal(n.overlay.getAttribute("data-state"), "loaded");
  assert.equal(n.error.hidden, true);
  assert.equal(n.image.hidden, false);
  preview.close();
  n.image.complete = false;
  n.image.naturalWidth = 0;
}

/* ---------------- 7) 非法 src fail-closed：不构建任何 DOM ---------------- */

{
  const { doc, win, preview } = newEnv();
  assert.equal(preview.open({ src: "javascript:alert(1)", alt: "x", title: "x" }), false);
  assert.equal(preview.open({ src: "   ", alt: "x", title: "x" }), false);
  assert.equal(preview.open({ src: "//evil.invalid/a.png" }), false);
  assert.equal(preview.open(null), false);
  assert.equal(preview.isOpen(), false);
  assert.equal(preview.close(), false);
  assert.equal(doc.getElementById("media-preview"), null);
  assert.equal(doc.body.children.length, 0);
  assert.equal(win.listenerCount("keydown"), 0);
}

/* ---------------- 8) 触发元素被移除 / 重复打开 ---------------- */

{
  const { doc, preview } = newEnv();
  const trigger = addTrigger(doc, "thumb-3");
  trigger.focus();
  preview.open({ src: "/d.png", alt: "D", title: "D" });
  trigger.remove();
  assert.equal(trigger.isConnected, false);
  assert.equal(preview.close(), true, "触发元素被移除时关闭不得抛错");
  assert.equal(preview.isOpen(), false);
  assert.equal(doc.getElementById("media-preview").hidden, true);

  // 重复打开：更新内容，不重建第二个遮罩，不重复挂监听，恢复目标保持最初触发元素
  const again = addTrigger(doc, "thumb-4");
  again.focus();
  preview.open({ src: "/e.png", alt: "E", title: "E" });
  preview.open({ src: "/f.png", alt: "F", title: "F" });
  const n = nodesOf(doc);
  assert.equal(preview.isOpen(), true);
  assert.equal(n.title.textContent, "F");
  assert.equal(n.image.getAttribute("src"), "/f.png");
  assert.equal(doc.body.children.filter((child) => child.id === "media-preview").length, 1);
  assert.equal(preview.close(), true);
  assert.equal(doc.activeElement, again, "重复打开后仍恢复到最初触发元素");
}

/* ---------------- 9) onClose 回调异常不得阻塞关闭；实例级回调 ---------------- */

{
  const { doc, preview } = newEnv();
  preview.open({ src: "/g.png", alt: "G", title: "G",
    onClose: () => { throw new Error("page callback boom"); } });
  assert.equal(preview.close(), true);
  assert.equal(doc.getElementById("media-preview").hidden, true);

  const instanceReasons = [];
  const second = newEnv({ onClose: (info) => instanceReasons.push(info.reason) });
  second.preview.open({ src: "/h.png", alt: "H", title: "H" });
  assert.equal(second.preview.close(), true);
  assert.deepEqual(instanceReasons, ["manual"]);
  assert.equal(second.preview.current(), null);
}

/* ---------------- 10) 稳定全局 API（window.CommerceOpsMediaPreview） ---------------- */

{
  const doc = new FakeDocument();
  const win = new FakeWindow(doc);
  globalThis.window = win;
  globalThis.document = doc;
  try {
    const globalMod = await import("./media_preview.mjs?globals=1");
    const api = globalThis.window.CommerceOpsMediaPreview;
    assert.ok(api, "必须暴露 window.CommerceOpsMediaPreview");
    assert.equal(api, globalMod.MEDIA_PREVIEW_API);
    assert.equal(Object.isFrozen(api), true);
    assert.equal(Object.isFrozen(api.ids), true);
    assert.equal(Object.isFrozen(api.strings), true);
    for (const name of ["open", "close", "isOpen", "create",
                        "isSafePreviewSrc", "normalizePreviewContent",
                        "keyboardPreviewAction"]) {
      assert.equal(typeof api[name], "function", "全局 API 缺少方法：" + name);
    }
    assert.equal(api.ids.overlay, "media-preview");
    assert.equal(api.ids.close, "media-preview-close");
    assert.equal(api.strings.error, "图片加载失败，请关闭预览后重试");

    assert.equal(api.open({ src: "/global.png", alt: "全局", title: "全局" }), true);
    assert.equal(api.isOpen(), true);
    const overlay = doc.getElementById("media-preview");
    assert.ok(overlay);
    assert.equal(overlay.hidden, false);
    assert.equal(win.listenerCount("keydown"), 1);
    api.close("manual");
    assert.equal(api.isOpen(), false);
    assert.equal(overlay.hidden, true);
    assert.equal(win.listenerCount("keydown"), 0);
  } finally {
    delete globalThis.window;
    delete globalThis.document;
  }
  assert.equal("CommerceOpsMediaPreview" in globalThis, false,
    "全局 API 只挂在 window 上，不污染 globalThis");
}

console.log("media-preview frontend contract ok");
'''


def _run_node_driver(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用，跳过预览层 DOM 行为测试（真实浏览器验收由 Codex 执行）")
    (tmp_path / "media_preview.mjs").write_bytes(_JS_PATH.read_bytes())
    driver = tmp_path / "driver.mjs"
    driver.write_text(_DRIVER, encoding="utf-8")
    return subprocess.run(
        [node, str(driver)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        cwd=str(tmp_path),
    )


# ================================================================ 源码级合同

def _js_source() -> str:
    assert _JS_PATH.exists(), f"缺少文件：{_JS_PATH}"
    return _JS_PATH.read_text(encoding="utf-8")


def _strip_comments(src: str) -> str:
    """去掉块 / 行注释（跳过字符串字面量），供词面合同扫描使用。"""
    out: list[str] = []
    index = 0
    length = len(src)
    while index < length:
        char = src[index]
        following = src[index + 1] if index + 1 < length else ""
        if char == "/" and following == "*":
            end = src.find("*/", index + 2)
            index = length if end == -1 else end + 2
            continue
        if char == "/" and following == "/":
            end = src.find("\n", index)
            index = length if end == -1 else end
            continue
        if char in "\"'`":
            quote = char
            out.append(char)
            index += 1
            while index < length:
                current = src[index]
                if current == "\\":
                    out.append(src[index:index + 2])
                    index += 2
                    continue
                out.append(current)
                index += 1
                if current == quote:
                    break
            continue
        out.append(char)
        index += 1
    return "".join(out)


def test_media_preview_js_is_dependency_free_module() -> None:
    src = _js_source()
    assert src.startswith("/*")
    code = _strip_comments(src)
    # 原生浏览器兼容：无 import / require / 打包器语法 / 外部脚本。
    for token in ("import ", "import(", "require(", "define(", "export * from",
                  "node_modules", "cdn.", "http://", "https://"):
        assert token not in code, f"media_preview.js 禁止出现：{token}"
    # 无 HTML 字符串注入、无动态求值、无内联事件属性。
    for token in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                  "eval(", "new Function", 'onclick=', 'onerror='):
        assert token not in code, f"media_preview.js 禁止出现：{token}"
    # 无网络请求 / 无请求库（预览层只设置 img src）。
    for token in ("fetch(", "XMLHttpRequest", "WebSocket", "localStorage",
                  "sessionStorage", "console."):
        assert token not in code, f"media_preview.js 禁止出现：{token}"


def test_media_preview_js_exports_stable_global_api() -> None:
    src = _js_source()
    code = _strip_comments(src)
    assert "window.CommerceOpsMediaPreview = MEDIA_PREVIEW_API;" in src
    # 只在浏览器环境（存在 window）挂全局，模块顶层无 DOM 副作用。
    assert "if (typeof window !== \"undefined\" && window) {" in src
    assert "export const MEDIA_PREVIEW_API = Object.freeze({" in src
    for method in ("open: openMediaPreview", "close: closeMediaPreview",
                   "isOpen: isMediaPreviewOpen", "create: createMediaPreview"):
        assert method in src, f"全局 API 缺少：{method}"
    for exported in ("export function createMediaPreview(",
                     "export function openMediaPreview(",
                     "export function closeMediaPreview(",
                     "export function isMediaPreviewOpen(",
                     "export function isSafePreviewSrc(",
                     "export function normalizePreviewContent(",
                     "export function keyboardPreviewAction("):
        assert exported in src, f"缺少具名导出：{exported}"
    # 顶层不直接访问 document / window（只经惰性解析与 typeof 守卫）。
    assert "typeof document !== \"undefined\"" in src
    assert "typeof window !== \"undefined\"" in src
    # 预览层 DOM 只用 textContent / setAttribute 承载动态内容。
    assert "textContent" in code and "setAttribute(" in code
    assert code.count("textContent") >= 8


def test_media_preview_js_frozen_dom_contract() -> None:
    """id / class / 状态 / 无障碍语义与关闭路径的源码级合同。"""
    src = _js_source()
    code = _strip_comments(src)
    for ident in _ID_NAMES:
        assert f'"{ident}"' in src, f"缺少 DOM id：{ident}"
    for cls in _CLASS_NAMES:
        assert f'"{cls}"' in src, f"缺少 class：{cls}"
    # 无障碍：对话框 / 模态 / 命名 / 状态播报 / 失败告警。
    for token in ('"role", "dialog"', '"aria-modal", "true"',
                  '"aria-labelledby"', '"aria-label", STRINGS.closeLabel',
                  '"role", "status"', '"aria-live", "polite"',
                  '"role", "alert"'):
        assert token in src, f"缺少无障碍属性：{token}"
    # 关闭路径：显式按钮 / 遮罩本体 / Escape 全部可达，且关闭幂等。
    for reason in ('closeButton: "close-button"', 'backdrop: "backdrop"',
                   'escape: "escape"', 'manual: "manual"'):
        assert reason in src, f"缺少关闭原因：{reason}"
    assert "if (!isOpen) return false;" in src
    assert "target.isConnected !== false" in src
    assert "focusCloseButton()" in src
    assert 'event.target === nodes.overlay' in src
    # 失败态文案为中文，且失败态保留关闭按钮（不隐藏 stage / head）。
    assert '"图片加载失败，请关闭预览后重试"' in src
    assert 'role="alert"' not in code  # 只用 DOM API，不写 HTML 字符串
    for html_fragment in ("<div", "<img", "<button", "<p "):
        assert html_fragment not in code, f"不得拼接 HTML 片段：{html_fragment}"
    for state in ('loading: "loading"', 'loaded: "loaded"',
                  'error: "error"', 'closed: "closed"'):
        assert state in src, f"缺少状态：{state}"


def test_media_preview_css_is_self_contained_and_accessible() -> None:
    assert _CSS_PATH.exists(), f"缺少文件：{_CSS_PATH}"
    css = _CSS_PATH.read_text(encoding="utf-8")
    css_code = _strip_comments(css)
    for token in ("url(", "@import", "http://", "https://", "expression(",
                  "javascript:"):
        assert token not in css_code, f"media_preview.css 禁止出现：{token}"
    # 遮罩铺满视口且层级高于页面内选择弹层（z-index 30）。
    assert "position: fixed" in css and "inset: 0" in css
    assert "z-index: 60" in css
    # hidden 必须胜出，关闭后不残留布局 / 无障碍树。
    assert ".media-preview[hidden]" in css
    assert "display: none !important" in css
    # 背景滚动锁与类名合同一致。
    assert "body.media-preview-open" in css
    for cls in _CLASS_NAMES:
        assert f".{cls}" in css, f"CSS 缺少 class 选择器：{cls}"
    # 焦点可见 + 减少动态 + 非颜色状态（失败态带边框 / 文本）。
    assert ":focus-visible" in css
    assert "outline: 3px solid var(--focus)" in css
    assert "prefers-reduced-motion" in css
    assert 'data-state="error"' in css
    for token in ("var(--surface)", "var(--border)", "var(--err)",
                  "var(--err-bg)", "var(--radius)", "var(--space-2)"):
        assert token in css, f"CSS 应复用 app.css token：{token}"


def test_media_preview_node_behavior_contract(tmp_path: Path) -> None:
    """Node + 手写 DOM 桩执行真实代码路径：打开 / 关闭 / Escape / 遮罩 / 焦点 / 失败态。"""
    result = _run_node_driver(tmp_path)
    assert result.returncode == 0, f"node 行为合同失败：\n{result.stderr}"
    assert "media-preview frontend contract ok" in result.stdout


def test_media_preview_files_are_static_assets_only() -> None:
    """新增资产只落在 static/js 与 static/css（本任务写集内），且不引入第三方目录。"""
    assert _JS_PATH.parent.name == "js" and _JS_PATH.parent.parent.name == "static"
    assert _CSS_PATH.parent.name == "css" and _CSS_PATH.parent.parent.name == "static"
    assert _JS_PATH.name == "media_preview.js"
    assert _CSS_PATH.name == "media_preview.css"
