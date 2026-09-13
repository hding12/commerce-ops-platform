"""S7 商品详情页媒体前端合同测试（product_detail.js / product_detail.html / catalog.css）。

范围与边界：

- **只测本任务的页面壳与只读媒体模块**：Node 以最小手写 DOM 桩执行 product_detail.js
  的真实代码路径（无 jsdom、无网络、无外部依赖），覆盖主图位 / 详情图缩略图顺序与
  上限 / 总数文案 / 共享预览层调用 / 图片失败占位 / 无图与接口失败空态 / 未知状态
  文案；另有源码级词面合同（无 innerHTML、无内联事件、无外部 URL、无写请求、
  模块顶层零 DOM 副作用）。
- **只使用合成数据与自建 DOM 桩**：不读取正式数据根 / workspace / state / secrets /
  日志 / 媒体 / `.env`，不访问网络，不调用任何后端 API。
- 服务端渲染部分（身份卡字段 / 导航顺序 / 媒体渲染钩子）在
  ``tests/test_product_catalog_web.py`` 用真实 TestClient + 临时数据根验证；
  真实浏览器点击验收仍由 Codex 主代理执行。
- 无 Node 时行为测试跳过（与 tests/test_media_frontend_contracts.py 一致）。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src" / "commerce_ops" / "web"
_JS_PATH = _SRC / "static" / "js" / "product_detail.js"
_CSS_PATH = _SRC / "static" / "css" / "catalog.css"
_HTML_PATH = _SRC / "templates" / "product_detail.html"

#: 页面壳与 JS 共用的 data 属性钩子（两文件必须同时出现）。
_HOOKS = (
    "data-product-detail",
    "data-product-key",
    "data-detail-cover",
    "data-media-frame",
    "data-media-placeholder",
    "data-media-status",
    "data-media-note",
    "data-variant-id",
    "data-variant-key",
    "data-variant-status",
    "data-detail-thumbs",
    "data-detail-note",
)
#: 角色槽选择器（JS 侧带引号值，HTML 侧为属性）。
_ROLE_NAMES = ("hero", "detail")


# ================================================================ Node 纯函数驱动

_FACT_DRIVER = r'''
import assert from "node:assert/strict";

import * as m from "./product_detail.mjs";

//: 合成 sha256（tag 0..99 → 两位十六进制 ×32）。
const SHA = (tag) => String(tag).padStart(2, "0").repeat(32);
const FIVE = Array.from({ length: 5 }, (_, i) => ({
  sha256: SHA(i + 1), filename: `f${i + 1}.png`,
}));

/* ---------------- 导航顺序与状态文案 ---------------- */

assert.deepEqual(m.IMAGE_NAV_ORDER, ["hero", "detail", "gallery"]);
assert.deepEqual(
  m.IMAGE_NAV_ORDER.map((slot) => m.IMAGE_NAV_LABELS[slot]),
  ["主图版本", "详情图", "素材库"],
);
assert.equal(m.itemStatusZh("active"), "启用中");
assert.equal(m.productStatusZh("active"), "启用中");
assert.equal(m.itemStatusZh("archived"), "已归档");
assert.equal(m.productStatusZh("stopping"), "停售中");
assert.equal(m.productStatusZh("stopped"), "已停售");
assert.equal(m.itemStatusZh("mystery"), "未知状态（mystery）");
assert.equal(m.itemStatusZh(""), "未知状态");
assert.equal(m.itemStatusZh(null), "未知状态");
assert.equal(m.itemStatusZh(undefined), "未知状态");

/* ---------------- 受控 Gallery URL ---------------- */

assert.equal(
  m.galleryMediaUrl("calzas-rojas", SHA(1)),
  `/api/v1/products/calzas-rojas/gallery/${SHA(1)}`,
);
assert.equal(m.galleryMediaUrl("calzas rojas", SHA(1)), null);
assert.equal(m.galleryMediaUrl("a/b", SHA(1)), null);
assert.equal(m.galleryMediaUrl("a\\b", SHA(1)), null);
assert.equal(m.galleryMediaUrl("", SHA(1)), null);
assert.equal(m.galleryMediaUrl("x".repeat(201), SHA(1)), null);
assert.equal(m.galleryMediaUrl("calzas-rojas", "AB" + "0".repeat(62)), null);
assert.equal(m.galleryMediaUrl("calzas-rojas", "abc"), null);
assert.equal(m.galleryMediaUrl("calzas-rojas", null), null);
assert.ok(m.isSafeProductKey("calzas-rojas"));
assert.ok(!m.isSafeProductKey("calzas rojas"));

/* ---------------- 主图绑定（最近更新的未归档 READY） ---------------- */

const versions = [
  { hero_version_id: "hv-1", version_name: "v1", status: "ready",
    updated_at: "2026-09-01T00:00:00Z",
    bindings: [{ variant_id: "v-1", sha256: SHA(1) }] },
  { hero_version_id: "hv-2", version_name: "v2", status: "ready",
    updated_at: "2026-09-03T00:00:00Z",
    bindings: [{ variant_id: "v-2", sha256: SHA(2) }] },
  { hero_version_id: "hv-3", version_name: "archived", status: "archived",
    updated_at: "2026-09-09T00:00:00Z",
    bindings: [{ variant_id: "v-1", sha256: SHA(3) }] },
  { hero_version_id: "hv-4", version_name: "draft", status: "draft",
    updated_at: "2026-09-10T00:00:00Z",
    bindings: [{ variant_id: "v-1", sha256: SHA(4) }] },
];
const pickOne = m.heroBindingPick(versions, "v-1");
assert.equal(pickOne.sha256, SHA(1));          // 归档 / 草稿版本不参与
assert.equal(pickOne.version_name, "v1");
assert.equal(pickOne.hero_version_id, "hv-1");
assert.equal(m.heroBindingPick(versions, "v-2").sha256, SHA(2));
assert.equal(m.heroBindingPick(versions, "v-9"), null);
assert.equal(m.heroBindingPick(versions, ""), null);
assert.equal(m.heroBindingPick([], "v-1"), null);
assert.equal(m.heroBindingPick(null, "v-1"), null);
assert.deepEqual(
  m.readyVersionsNewestFirst(versions).map((v) => v.hero_version_id),
  ["hv-2", "hv-1"],
);
// 同一变体在多个 READY 版本中都有绑定 → 取最新版本。
const duplicated = [
  { hero_version_id: "a", status: "ready", updated_at: "2026-09-01T00:00:00Z",
    bindings: [{ variant_id: "v-1", sha256: SHA(1) }] },
  { hero_version_id: "b", status: "ready", updated_at: "2026-09-05T00:00:00Z",
    bindings: [{ variant_id: "v-1", sha256: SHA(2) }] },
];
assert.equal(m.heroBindingPick(duplicated, "v-1").sha256, SHA(2));
assert.equal(m.heroBindingPick(duplicated, "v-2"), null);
// 坏 sha 绑定被忽略；时间无法解析时保持输入顺序（稳定）。
assert.equal(m.heroBindingPick([
  { hero_version_id: "c", status: "ready", updated_at: "not-a-date",
    bindings: [{ variant_id: "v-1", sha256: "zzz" }] },
], "v-1"), null);
assert.deepEqual(
  m.readyVersionsNewestFirst([
    { hero_version_id: "first", status: "ready" },
    { hero_version_id: "second", status: "ready" },
  ]).map((v) => v.hero_version_id),
  ["first", "second"],
);
// 顶部主图位：最新 READY 的第一个有效绑定；无 READY → null。
assert.equal(m.coverPick(versions).sha256, SHA(2));
assert.equal(m.coverPick([versions[2], versions[3]]), null);
assert.equal(m.coverPick([]), null);

/* ---------------- 详情图缩略图（最多前三张 + 总数） ---------------- */

const summary = m.detailThumbnails(FIVE);
assert.equal(m.DETAIL_THUMB_LIMIT, 3);
assert.equal(summary.shown.length, 3);
assert.equal(summary.total, 5);
assert.equal(summary.hiddenCount, 2);
assert.deepEqual(
  summary.shown.map((item) => item.sha256),
  [SHA(1), SHA(2), SHA(3)],
);
assert.equal(m.detailCountText(summary), "共 5 张 · 仅显示前 3 张");
assert.equal(m.detailCountText(m.detailThumbnails(FIVE.slice(0, 2))), "共 2 张");
assert.equal(m.detailCountText(m.detailThumbnails([])), "无详情图");
assert.equal(m.detailCountText(m.detailThumbnails(null)), "无详情图");
assert.equal(m.detailCountText(null), "无详情图");
assert.equal(m.detailThumbnails(FIVE, 1).shown.length, 1);
assert.equal(m.detailThumbnails(FIVE, 0).shown.length, 3);   // 非法上限回落默认
// 权威顺序与重复 sha 原样保留（不去重、不排序）。
const duplicates = m.detailThumbnails([{ sha256: SHA(1) }, { sha256: SHA(1) }]);
assert.equal(duplicates.shown.length, 2);
assert.deepEqual(duplicates.shown.map((i) => i.sha256), [SHA(1), SHA(1)]);

/* ---------------- 归一化（坏形状 / 跨商品漂移 fail-closed） ---------------- */

const workspaceData = {
  product_key: "calzas-rojas",
  styles: [{
    style_id: "s-1", style_key: "default", name: "Base", status: "active",
    variants: [{
      variant_id: "v-1", variant_key: "ROJO-M", status: "active",
      dimensions: { color: "rojo", size: "m" },
      detail_media: [
        { sha256: SHA(1), filename: "a.png" },
        { sha256: "bad" },
        { sha256: SHA(1), filename: null },
      ],
    }],
  }],
};
const workspace = m.normalizeWorkspace(workspaceData, "calzas-rojas");
assert.ok(workspace);
assert.equal(workspace.styles.length, 1);
assert.equal(workspace.variants.get("v-1").variant_key, "ROJO-M");
assert.equal(workspace.variants.get("v-1").dimensions, "rojo · m");
assert.deepEqual(
  workspace.variants.get("v-1").detail_media.map((item) => item.sha256),
  [SHA(1), SHA(1)],
);
assert.equal(workspace.variants.get("v-1").detail_media[0].filename, "a.png");
assert.equal(workspace.variants.get("v-1").detail_media[1].filename, null);
assert.deepEqual(workspace.styles[0].variants.map((v) => v.variant_id), ["v-1"]);
assert.equal(m.normalizeWorkspace(workspaceData, "otro-producto"), null);
assert.equal(m.normalizeWorkspace(null, "calzas-rojas"), null);
assert.equal(m.normalizeWorkspace([], "calzas-rojas"), null);
assert.equal(m.normalizeWorkspace({ product_key: "x", styles: "no" }, "x"), null);
assert.equal(m.normalizeWorkspace({ styles: [] }, "x"), null);
assert.equal(m.normalizeWorkspace({ product_key: "x", styles: [] }, "x").styles.length, 0);

const heroData = m.normalizeHeroVersions([{
  hero_version_id: "hv-1", version_name: "Verano", status: "ready",
  updated_at: "2026-09-03T00:00:00Z", created_at: "2026-09-01T00:00:00Z",
  bindings: [
    { variant_id: "v-1", sha256: SHA(1) },
    { variant_id: "v-2", sha256: "not-a-sha" },
    { variant_id: "", sha256: SHA(2) },
  ],
}]);
assert.equal(heroData.length, 1);
assert.equal(heroData[0].bindings.length, 1);
assert.equal(heroData[0].bindings[0].variant_id, "v-1");
assert.equal(m.normalizeHeroVersions(null), null);
assert.equal(m.normalizeHeroVersions({}), null);
assert.equal(m.normalizeHeroVersions([{ version_name: "no id" }]).length, 0);

/* ---------------- 只读获取与状态文案 ---------------- */

const okFetch = async () => ({
  ok: true, status: 200,
  json: async () => ({ data: { product_key: "x", styles: [] } }),
});
const okResult = await m.fetchMediaData(okFetch, "/api/v1/x");
assert.equal(okResult.ok, true);
assert.equal((await m.fetchMediaData(async () => ({
  ok: false, status: 404, json: async () => ({}),
}), "/api/v1/x")).routeMissing, true);
assert.equal((await m.fetchMediaData(async () => {
  throw new Error("network down");
}, "/api/v1/x")).ok, false);
assert.equal((await m.fetchMediaData(async () => ({
  ok: true, status: 200, json: async () => { throw new Error("bad json"); },
}), "/api/v1/x")).ok, false);
assert.equal((await m.fetchMediaData(async () => ({
  ok: true, status: 200, json: async () => ({}),
}), "/api/v1/x")).ok, false);
assert.equal((await m.fetchMediaData(null, "/api/v1/x")).ok, false);

assert.equal(
  m.mediaStatusText({ workspaceOk: true, versionsOk: true, routeMissing: false }),
  m.MEDIA_STRINGS.loaded,
);
assert.equal(
  m.mediaStatusText({ workspaceOk: false, versionsOk: false, routeMissing: true }),
  m.MEDIA_STRINGS.unavailable,
);
assert.equal(
  m.mediaStatusText({ workspaceOk: false, versionsOk: false, routeMissing: false }),
  m.MEDIA_STRINGS.failed,
);
assert.equal(
  m.mediaStatusText({ workspaceOk: true, versionsOk: false, routeMissing: false }),
  m.MEDIA_STRINGS.partial,
);
assert.ok(m.MEDIA_STRINGS.loaded.includes("不代表业务默认主图"));
assert.equal(m.MEDIA_STRINGS.coverNote, "展示预览 · 非业务默认主图");

/* ---------------- 预览调用（共享预览层，缺层不抛） ---------------- */

let opened = null;
const previewApi = { open: (content) => { opened = content; return true; } };
assert.equal(m.openSharedPreview(previewApi, {
  src: `/api/v1/products/x/gallery/${SHA(1)}`, alt: "alt", title: "title",
  filename: "f.png",
}), true);
assert.equal(opened.src, `/api/v1/products/x/gallery/${SHA(1)}`);
assert.equal(opened.title, "title");
assert.equal(opened.filename, "f.png");
assert.equal(m.openSharedPreview(null, { src: "/x" }), false);
assert.equal(m.openSharedPreview({}, { src: "/x" }), false);
assert.equal(m.openSharedPreview({ open: () => false }, { src: "/x" }), false);
assert.equal(m.openSharedPreview(previewApi, { src: 42 }), false);
assert.equal(m.openSharedPreview(previewApi, null), false);

console.log(JSON.stringify({ ok: true }));
'''

# ================================================================ Node DOM 驱动

_DOM_DRIVER = r'''
import assert from "node:assert/strict";

import * as m from "./product_detail.mjs";

const SHA = (tag) => String(tag).padStart(2, "0").repeat(32);
const GALLERY = (sha) => `/api/v1/products/calzas-rojas/gallery/${sha}`;
const FIVE = Array.from({ length: 5 }, (_, i) => ({ sha256: SHA(i + 1) }));

/* ---------------- 最小 DOM 桩（无外部依赖；只支持页面用到的选择器） --------- */

class FakeClassList {
  constructor() { this.items = new Set(); }
  add(...names) { names.forEach((name) => this.items.add(name)); }
  remove(...names) { names.forEach((name) => this.items.delete(name)); }
  contains(name) { return this.items.has(name); }
}

const ATTR_RE = /^\[([A-Za-z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]$/;

class FakeNode {
  constructor(tag, doc) {
    this.tagName = String(tag).toUpperCase();
    this.ownerDocument = doc || this;
    this.attrs = Object.create(null);
    this.children = [];
    this.parentNode = null;
    this.listeners = new Map();
    this.classList = new FakeClassList();
    this.textContent = "";
  }
  createElement(tag) { return new FakeNode(tag, this.ownerDocument); }
  set className(value) {
    this.classList.items = new Set(String(value).split(/\s+/).filter(Boolean));
  }
  get className() { return [...this.classList.items].join(" "); }
  setAttribute(name, value) { this.attrs[String(name)] = String(value); }
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
  removeAttribute(name) { delete this.attrs[name]; }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index >= 0) this.children.splice(index, 1);
    child.parentNode = null;
    return child;
  }
  get firstChild() { return this.children.length ? this.children[0] : null; }
  addEventListener(type, handler) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(handler);
  }
  removeEventListener(type, handler) {
    const list = this.listeners.get(type) || [];
    const index = list.indexOf(handler);
    if (index >= 0) list.splice(index, 1);
  }
  dispatch(type, event = {}) {
    for (const handler of [...(this.listeners.get(type) || [])]) handler(event);
  }
  get disabled() { return "disabled" in this.attrs; }
  set disabled(value) {
    if (value) this.attrs.disabled = "disabled";
    else delete this.attrs.disabled;
  }
  descendants() {
    const out = [];
    for (const child of this.children) out.push(child, ...child.descendants());
    return out;
  }
  matchesSelector(selector) {
    const text = String(selector).trim();
    const attr = ATTR_RE.exec(text);
    if (!attr) return this.tagName === text.toUpperCase();
    const [, name, doubleQuoted, singleQuoted, bare] = attr;
    if (!(name in this.attrs)) return false;
    const expected = doubleQuoted !== undefined ? doubleQuoted
      : (singleQuoted !== undefined ? singleQuoted : bare);
    if (expected === undefined) return true;
    return this.attrs[name] === expected;
  }
  querySelector(selector) {
    return this.descendants().find((node) => node.matchesSelector(selector)) || null;
  }
  querySelectorAll(selector) {
    return this.descendants().filter((node) => node.matchesSelector(selector));
  }
}

const el = (doc, tag, attrs = {}) => {
  const node = new FakeNode(tag, doc);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  return node;
};

function buildDoc() {
  return new FakeNode("#document", null);
}

function buildRow(doc, variantId, note = "共 5 张") {
  const row = el(doc, "li", { "data-variant-id": variantId, "data-variant-key": "ROJO-M" });
  const badge = el(doc, "span", { "data-variant-status": "" });
  badge.textContent = "启用中";
  row.appendChild(badge);
  const heroSlot = el(doc, "div", { "data-media-role": "hero" });
  const heroFrame = el(doc, "div", { "data-media-frame": "" });
  heroFrame.appendChild(el(doc, "span", { "data-media-placeholder": "" }));
  const heroNote = el(doc, "p", { "data-media-note": "" });
  heroSlot.appendChild(heroFrame);
  heroSlot.appendChild(heroNote);
  const detailSlot = el(doc, "div", { "data-media-role": "detail" });
  const strip = el(doc, "div", { "data-detail-thumbs": "" });
  const noteEl = el(doc, "p", { "data-detail-note": "" });
  noteEl.textContent = note;
  detailSlot.appendChild(strip);
  detailSlot.appendChild(noteEl);
  row.appendChild(heroSlot);
  row.appendChild(detailSlot);
  return row;
}

const collect = (root, selector) => {
  const out = [];
  const visit = (node) => {
    for (const child of node.children) {
      if (child.matchesSelector(selector)) out.push(child);
      visit(child);
    }
  };
  visit(root);
  return out;
};

const doc = buildDoc();
const previewCalls = [];
const preview = { open: (content) => { previewCalls.push(content); return true; } };
const readyVersions = [{
  hero_version_id: "hv-1", version_name: "Verano", status: "ready",
  updated_at: "2026-09-03T00:00:00Z",
  bindings: [{ variant_id: "v-1", sha256: SHA(9) }],
}];

/* ---------------- 变体行：主图位 + 详情图缩略图 ---------------- */

const row = buildRow(doc, "v-1");
m.renderVariantMedia({
  doc, row, productKey: "calzas-rojas",
  variant: {
    variant_id: "v-1", variant_key: "ROJO-M", status: "active",
    detail_media: FIVE,
  },
  versions: readyVersions, preview,
});
assert.equal(row.querySelector("[data-variant-status]").textContent, "启用中");
const heroSlot = row.querySelector('[data-media-role="hero"]');
assert.equal(heroSlot.querySelector("img").getAttribute("src"), GALLERY(SHA(9)));
assert.ok(heroSlot.querySelector("[data-media-note]").textContent.includes("仅展示预览"));
assert.ok(heroSlot.querySelector("[data-media-note]").textContent.includes("Verano"));
const strip = row.querySelector("[data-detail-thumbs]");
const thumbs = collect(strip, "button");
assert.equal(thumbs.length, 3);                              // 最多前三张
assert.deepEqual(
  thumbs.map((button) => button.querySelector("img").getAttribute("src")),
  [GALLERY(SHA(1)), GALLERY(SHA(2)), GALLERY(SHA(3))],       // 权威顺序
);
assert.equal(row.querySelector("[data-detail-note]").textContent,
  "共 5 张 · 仅显示前 3 张");
for (const button of thumbs) {
  assert.ok(button.querySelector("img").getAttribute("alt").includes("ROJO-M"));
}

/* ---------------- 缩略图点击 → 共享预览层 ---------------- */

thumbs[1].dispatch("click");
assert.equal(previewCalls.length, 1);
assert.equal(previewCalls[0].src, GALLERY(SHA(2)));
assert.ok(previewCalls[0].title.includes("第 2 / 5 张"));
assert.ok(previewCalls[0].title.includes("ROJO-M"));
thumbs[1].dispatch("click");
assert.equal(previewCalls.length, 2);                        // 再次点击仍可放大

/* ---------------- 图片读取失败 → 无破图 / 明确占位 ---------------- */

const secondButton = collect(strip, "button")[1];
const broken = secondButton.querySelector("img");
broken.dispatch("error");
assert.equal(secondButton.querySelector("img"), null);       // 破图被移除
assert.equal(secondButton.disabled, true);                   // 不可再放大
assert.equal(
  secondButton.querySelector("[data-media-placeholder]").textContent,
  m.MEDIA_STRINGS.imageBroken,
);
assert.ok(secondButton.classList.contains("is-broken"));

/* ---------------- 无绑定 / 无详情图 → 明确占位 ---------------- */

const rowNoBinding = buildRow(doc, "v-2");
m.renderVariantMedia({
  doc, row: rowNoBinding, productKey: "calzas-rojas",
  variant: { variant_id: "v-2", variant_key: "AZUL-S", status: "active", detail_media: [] },
  versions: readyVersions, preview,
});
assert.equal(
  rowNoBinding.querySelector('[data-media-role="hero"]')
    .querySelector("[data-media-placeholder]").textContent,
  m.MEDIA_STRINGS.noHero,
);
assert.equal(rowNoBinding.querySelector("[data-detail-note]").textContent, "无详情图");
assert.equal(collect(rowNoBinding.querySelector("[data-detail-thumbs]"), "button").length, 0);

/* ---------------- 未知状态不静默 ---------------- */

const rowUnknown = buildRow(doc, "v-3");
m.renderVariantMedia({
  doc, row: rowUnknown, productKey: "calzas-rojas",
  variant: { variant_id: "v-3", variant_key: "RARO", status: "mystery", detail_media: [] },
  versions: [], preview,
});
assert.equal(rowUnknown.querySelector("[data-variant-status]").textContent,
  "未知状态（mystery）");

/* ---------------- 接口失败 → 稳定空态，不覆盖服务端总数 ---------------- */

const rowFailed = buildRow(doc, "v-1", "共 4 张");
m.renderVariantMedia({
  doc, row: rowFailed, productKey: "calzas-rojas", variant: null,
  versions: null, preview, heroKnown: false, detailKnown: false,
});
assert.equal(
  rowFailed.querySelector('[data-media-role="hero"]')
    .querySelector("[data-media-placeholder]").textContent,
  m.MEDIA_STRINGS.failed,
);
assert.equal(
  rowFailed.querySelector("[data-detail-thumbs]")
    .querySelector("[data-media-placeholder]").textContent,
  m.MEDIA_STRINGS.failed,
);
assert.equal(rowFailed.querySelector("[data-detail-note]").textContent, "共 4 张");

/* ---------------- 整页套用：主图位 + 每个变体行 ---------------- */

function buildPage(doc) {
  const root = el(doc, "div", { "data-product-detail": "", "data-product-key": "calzas-rojas" });
  const cover = el(doc, "div", { "data-detail-cover": "" });
  const coverFrame = el(doc, "div", { "data-media-frame": "" });
  coverFrame.appendChild(el(doc, "span", { "data-media-placeholder": "" }));
  cover.appendChild(coverFrame);
  const status = el(doc, "p", { "data-media-status": "" });
  const rowA = buildRow(doc, "v-1");
  const rowB = buildRow(doc, "v-2");
  root.appendChild(cover);
  root.appendChild(status);
  root.appendChild(rowA);
  root.appendChild(rowB);
  return { root, coverFrame, status, rowA, rowB };
}

const workspace = m.normalizeWorkspace({
  product_key: "calzas-rojas",
  styles: [{
    style_id: "s-1", style_key: "default", name: "Base", status: "active",
    variants: [
      { variant_id: "v-1", variant_key: "ROJO-M", status: "active", dimensions: {},
        detail_media: [{ sha256: SHA(1) }, { sha256: SHA(2) }] },
      { variant_id: "v-2", variant_key: "AZUL-S", status: "active", dimensions: {},
        detail_media: [] },
    ],
  }],
}, "calzas-rojas");

const page = buildPage(doc);
m.applyDetailMedia({
  doc, root: page.root, productKey: "calzas-rojas",
  workspace, versions: readyVersions, preview,
});
assert.equal(page.coverFrame.querySelector("img").getAttribute("src"), GALLERY(SHA(9)));
assert.equal(page.rowA.querySelector("[data-detail-note]").textContent, "共 2 张");
assert.equal(page.rowB.querySelector("[data-detail-note]").textContent, "无详情图");
assert.equal(page.rowB.querySelector('[data-media-role="hero"]')
  .querySelector("[data-media-placeholder]").textContent, m.MEDIA_STRINGS.noHero);

// 无 READY 版本 → 顶部主图位显示明确占位（不回退详情图）。
const coverOnly = buildPage(doc);
m.renderDetailCover({
  doc, root: coverOnly.root, productKey: "calzas-rojas",
  versions: [{ hero_version_id: "d", status: "draft",
    updated_at: "2026-09-09T00:00:00Z", version_name: "D",
    bindings: [{ variant_id: "v-1", sha256: SHA(1) }] }],
  preview,
});
assert.equal(
  coverOnly.coverFrame.querySelector("[data-media-placeholder]").textContent,
  m.MEDIA_STRINGS.noHero,
);

/* ---------------- 端到端装配（initProductDetailMedia + fetch 桩） --------- */

function workspacePayload() {
  return { data: {
    product_key: "calzas-rojas",
    styles: [{
      style_id: "s-1", style_key: "default", name: "Base", status: "active",
      variants: [{
        variant_id: "v-1", variant_key: "ROJO-M", status: "active",
        dimensions: { color: "rojo", size: "m" },
        detail_media: FIVE.map((item) => ({ sha256: item.sha256 })),
      }],
    }],
  } };
}

function heroPayload() {
  return { data: [{
    hero_version_id: "hv-1", version_name: "Verano", status: "ready",
    updated_at: "2026-09-03T00:00:00Z",
    bindings: [{ variant_id: "v-1", sha256: SHA(9) }],
  }] };
}

async function runInit({ workspaceResponse, heroResponse }) {
  const bootDoc = buildDoc();
  const pageShell = buildPage(bootDoc);
  bootDoc.appendChild(pageShell.root);
  const urls = [];
  const fetchImpl = async (url) => {
    urls.push(url);
    const response = url.endsWith("/media-workspace") ? workspaceResponse() : heroResponse();
    return { ok: true, status: 200, json: async () => response };
  };
  const result = await m.initProductDetailMedia({
    document: bootDoc, window: {}, fetchImpl, preview,
  });
  return { pageShell, urls, result };
}

const happy = await runInit({
  workspaceResponse: workspacePayload, heroResponse: heroPayload,
});
assert.ok(happy.result);
assert.deepEqual(happy.urls, [
  "/api/v1/products/calzas-rojas/media-workspace",
  "/api/v1/products/calzas-rojas/hero-versions",
]);
assert.equal(happy.pageShell.status.textContent, m.MEDIA_STRINGS.loaded);
assert.equal(
  happy.pageShell.rowA.querySelector('[data-media-role="hero"]')
    .querySelector("img").getAttribute("src"),
  GALLERY(SHA(9)),
);
assert.equal(happy.pageShell.rowA.querySelector("[data-detail-note]").textContent,
  "共 5 张 · 仅显示前 3 张");
assert.equal(happy.pageShell.rowA.querySelector("[data-variant-status]").textContent,
  "启用中");

// 两个端点均 404（未装配媒体模块）→ 稳定「未启用」说明 + 明确占位。
const notFoundDoc = buildDoc();
const notFoundShell = buildPage(notFoundDoc);
notFoundDoc.appendChild(notFoundShell.root);
const notFoundResult = await m.initProductDetailMedia({
  document: notFoundDoc,
  window: {},
  fetchImpl: async () => ({ ok: false, status: 404, json: async () => ({}) }),
  preview,
});
assert.ok(notFoundResult);
assert.equal(notFoundShell.status.textContent, m.MEDIA_STRINGS.unavailable);
assert.equal(
  notFoundShell.rowA.querySelector('[data-media-role="hero"]')
    .querySelector("[data-media-placeholder]").textContent,
  m.MEDIA_STRINGS.failed,
);
assert.equal(notFoundShell.rowA.querySelector("[data-detail-note]").textContent, "共 5 张");

// 仅工作区可读（主图列表 500）→ 部分可读说明 + 详情图仍渲染。
const partialDoc = buildDoc();
const partialShell = buildPage(partialDoc);
partialDoc.appendChild(partialShell.root);
const partialResult = await m.initProductDetailMedia({
  document: partialDoc,
  window: {},
  fetchImpl: async (url) => (url.endsWith("/media-workspace")
    ? { ok: true, status: 200, json: async () => workspacePayload() }
    : { ok: false, status: 500, json: async () => ({}) }),
  preview,
});
assert.ok(partialResult);
assert.equal(partialShell.status.textContent, m.MEDIA_STRINGS.partial);
assert.equal(partialShell.rowA.querySelector("[data-detail-note]").textContent,
  "共 5 张 · 仅显示前 3 张");
assert.equal(
  partialShell.rowA.querySelector('[data-media-role="hero"]')
    .querySelector("[data-media-placeholder]").textContent,
  m.MEDIA_STRINGS.failed,
);

console.log("product-detail frontend contract ok");
'''


def _run_node(tmp_path: Path, driver: str) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用，跳过商品详情页前端行为测试（真实浏览器验收由 Codex 执行）")
    (tmp_path / "product_detail.mjs").write_bytes(_JS_PATH.read_bytes())
    (tmp_path / "driver.mjs").write_text(driver, encoding="utf-8")
    return subprocess.run(
        [node, str(tmp_path / "driver.mjs")],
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


def _html_source() -> str:
    assert _HTML_PATH.exists(), f"缺少文件：{_HTML_PATH}"
    return _HTML_PATH.read_text(encoding="utf-8")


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


def test_product_detail_js_is_read_only_and_self_contained() -> None:
    src = _js_source()
    assert src.startswith("/*")
    code = _strip_comments(src)
    # 无写请求 / 无第三方依赖 / 无外部资源。
    for token in ("POST", "PUT", "PATCH", "DELETE", "import ", "require(",
                  "node_modules", "cdn.", "http://", "https://", "javascript:"):
        assert token not in code, f"product_detail.js 禁止出现：{token}"
    assert "method:" not in code and "method =" not in code
    # 无 HTML 字符串注入 / 动态求值 / 内联事件。
    for token in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                  "eval(", "new Function", "onclick=", "onerror="):
        assert token not in code, f"product_detail.js 禁止出现：{token}"
    # 只经既有只读接口 + 受控 Gallery 相对路径读取媒体。
    for token in ("media-workspace", "hero-versions", "/gallery/",
                  "encodeURIComponent", "MEDIA_API.workspace", "MEDIA_API.heroVersions"):
        assert token in src, f"product_detail.js 缺少：{token}"
    # 共享预览层（不自行构造预览 DOM）。
    assert "window.CommerceOpsMediaPreview" in src
    assert "openSharedPreview" in src
    # 主图规则：只取 READY，且明确标注展示预览 / 不引入全局默认主图。
    assert 'HERO_STATUS_READY = "ready"' in src
    assert "非业务默认主图" in src
    assert "不引入全局默认主图" in src
    assert "DETAIL_THUMB_LIMIT = 3" in src
    # 模块顶层零 DOM 副作用：初始化在 document 守卫内。
    assert 'if (typeof document !== "undefined" && document) {' in src
    assert src.index("initProductDetailMedia();") > src.index('if (typeof document !== "undefined" && document) {')


def test_product_detail_page_hooks_match_frontend_selectors() -> None:
    html = _html_source()
    js = _js_source()
    for hook in _HOOKS:
        assert hook in html, f"模板块缺少钩子：{hook}"
        assert hook in js, f"JS 缺少钩子：{hook}"
    for role in _ROLE_NAMES:
        assert f'[data-media-role="{role}"]' in js, f"JS 缺少槽选择器：{role}"
        assert f'data-media-role="{role}"' in html, f"页面壳缺少槽：{role}"
    # 图片导航顺序（服务端渲染）：主图版本 → 详情图 → 素材库；顺序由服务端
    # ``IMAGE_NAV_ORDER`` 决定（具体标签与顺序由 test_product_catalog_web.py 断言）。
    nav = html.split('data-nav-group="images"', 1)
    assert len(nav) == 2
    nav_block = nav[1].split("</ul>", 1)[0]
    assert "{% for slot in image_nav.order %}" in nav_block
    assert "image_nav.hrefs[slot]" in nav_block
    assert "image_nav.labels[slot]" in nav_block
    assert nav_block.count("<li>") == 1
    # 服务端固定顺序 / 标签与 JS 冻结常量一致。
    from commerce_ops.web.pages.products import IMAGE_NAV_LABELS, IMAGE_NAV_ORDER

    assert list(IMAGE_NAV_ORDER) == ["hero", "detail", "gallery"]
    assert [IMAGE_NAV_LABELS[slot] for slot in IMAGE_NAV_ORDER] == [
        "主图版本", "详情图", "素材库",
    ]
    assert 'IMAGE_NAV_ORDER = Object.freeze(["hero", "detail", "gallery"])' in js
    for slot, label in IMAGE_NAV_LABELS.items():
        assert f'{slot}: "{label}"' in js, f"JS 缺少图片导航标签：{slot}"
    # 身份卡与变体行：服务端只给占位，不内联媒体 URL / 内联事件。
    assert "data-detail-cover" in html
    assert "展示预览 · 非业务默认主图" in html
    assert "正在读取主图…" in html
    assert "/gallery/" not in html
    assert "onerror=" not in html and "onclick=" not in html
    assert "style=" not in html
    # 变体不再使用表格，改为按款式分组的变体行 / 卡片。
    assert "variant-table" not in html
    assert "variant-row" in html and "data-style-key" in html
    # 共享预览层与媒体模块随页面加载。
    assert 'src="/static/js/media_preview.js"' in html
    assert 'src="/static/js/product_detail.js"' in html
    assert 'href="/static/css/media_preview.css"' in html
    # 展示预览文案（模板静态占位）与 JS 冻结文案一致。
    assert 'heroNote: "READY 主图绑定 · 仅展示预览"' in js
    assert 'coverNote: "展示预览 · 非业务默认主图"' in js
    assert "READY 主图绑定 · 仅展示预览" in html


def test_catalog_css_styles_variant_media_slots() -> None:
    assert _CSS_PATH.exists(), f"缺少文件：{_CSS_PATH}"
    css = _CSS_PATH.read_text(encoding="utf-8")
    code = _strip_comments(css)
    for selector in (".variant-row", ".variant-list", ".variant-media", ".media-slot",
                     ".media-frame", ".media-thumb", ".media-thumb-row",
                     ".media-placeholder", ".media-thumb.is-broken",
                     ".variant-row.is-archived"):
        assert selector in code, f"catalog.css 缺少选择器：{selector}"
    # 焦点可见 + 窄屏回落 + 复用既有 token（无外部资源）。
    assert ":focus-visible" in code
    assert "@media (max-width: 560px)" in code
    for token in ("url(", "@import", "http://", "https://", "expression("):
        assert token not in code, f"catalog.css 禁止出现：{token}"
    assert "var(--primary)" in code and "var(--border)" in code


def test_product_detail_assets_are_in_contract_paths() -> None:
    """本任务新增 / 修改的静态资源只落在合同路径内。"""
    assert _JS_PATH.name == "product_detail.js"
    assert _JS_PATH.parent.name == "js" and _JS_PATH.parent.parent.name == "static"
    assert _CSS_PATH.name == "catalog.css"
    assert _HTML_PATH.name == "product_detail.html"


# ================================================================ Node 行为合同

def test_product_detail_js_pure_functions_contract(tmp_path: Path) -> None:
    """Node 执行纯函数事实脚本：导航顺序 / 状态文案 / 主图组合 / URL / 缩略图上限。"""
    result = _run_node(tmp_path, _FACT_DRIVER)
    assert result.returncode == 0, f"纯函数合同失败：\n{result.stderr}"
    assert '"ok":true' in result.stdout.replace(" ", "")


def test_product_detail_js_dom_rendering_contract(tmp_path: Path) -> None:
    """Node + 手写 DOM 桩执行渲染路径：占位 / 缩略图顺序 / 预览调用 / 失败态。"""
    result = _run_node(tmp_path, _DOM_DRIVER)
    assert result.returncode == 0, f"DOM 渲染合同失败：\n{result.stderr}"
    assert "product-detail frontend contract ok" in result.stdout
