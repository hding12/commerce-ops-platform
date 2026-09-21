"""S4-03B 图片管理页 ES Module（media.js）前端合同回归测试。

范围与边界：

- **只测 media.js 导出的纯函数与源码级合同**：Node 把 ``media.js`` 复制为临时
  ``.mjs`` 后执行确定性事实脚本（无 DOM / 无网络 / 无外部依赖），pytest 对事实断言；
  无 Node 时跳过纯函数部分（真实浏览器验收由 Codex 主代理执行）。
- 覆盖验收标准要求的关键规则：安全路径构造（只经 ``encodeURIComponent`` 的受控相对
  路径）、拖拽 4px 短拖阈值 / 前后与跨卡片索引 / 快速松手无写 / 数组 move 与快照回滚 /
  越界与同位边界、管理缩略图 fallback 顺序、媒体就绪诊断派生（含 DRAFT 覆盖缺口与
  引用不在素材库）、API 错误码中文白名单映射、READY 不可编辑与动作集合、详情 / Hero
  写动作请求体关键字段与 extra-forbid。
- 源码级检查：不使用 ``innerHTML`` / ``outerHTML`` / ``insertAdjacentHTML`` /
  ``document.write``、不使用 HTML5 ``dataTransfer`` / drop 事件、不出现外部 URL
  （``http(s)://``）、媒体 URL 只由 ``encodeURIComponent(product_key / sha256)``
  组成、写动作只走冻结动作白名单、模块顶层无 DOM 副作用。
- 只使用合成数据；不读取正式数据根 / workspace / state / secrets / 日志 / 媒体 /
  环境变量，不访问网络。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

_JS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "js" / "media.js"
)

# ================================================================ fixture 素材

#: 合成 sha256（tag 0..9 → '0X' + '0'*62）。
def _sha(tag: int) -> str:
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


SHA0, SHA1, SHA2, SHA3 = (_sha(i) for i in range(4))

#: 冻结 media-workspace DTO 形状（S4-02H1）的合成视图：归档样式遮蔽活动变体、
#: 归档变体、详情图有序列表（含重复 sha 不应被前端折叠）。
def _workspace_view() -> dict[str, Any]:
    return {
        "product_key": "calzas-rojas",
        "product_name": "Calzas rojas",
        "product_status": "active",
        "product_type_key": "calzas",
        "revision_id": "rev-0001",
        "revision_number": 3,
        "style_count": 2,
        "variant_count": 4,
        "active_variant_count": 2,
        "styles": [
            {
                "style_id": "s-1", "style_key": "default", "name": "Dinosaurio",
                "status": "active",
                "variants": [
                    {"variant_id": "v-1", "variant_key": "azul",
                     "status": "active",
                     "dimensions": {"color": "azul", "size": "m"},
                     "internal_sku": "SKU-1",
                     "detail_media": [
                         {"sha256": SHA1, "filename": "a.png"},
                         {"sha256": SHA1, "filename": None},
                     ]},
                    {"variant_id": "v-2", "variant_key": "verde",
                     "status": "active",
                     "dimensions": {"color": "verde"},
                     "internal_sku": None,
                     "detail_media": [{"sha256": SHA2, "filename": "c.png"}]},
                    {"variant_id": "v-3", "variant_key": "rojo",
                     "status": "archived", "dimensions": {},
                     "internal_sku": None, "detail_media": []},
                ],
            },
            {
                "style_id": "s-2", "style_key": "viejo", "name": "Viejo",
                "status": "archived",
                "variants": [
                    {"variant_id": "v-4", "variant_key": "negro",
                     "status": "active", "dimensions": {"size": "uni"},
                     "internal_sku": None,
                     "detail_media": [{"sha256": SHA1, "filename": None}]},
                ],
            },
        ],
    }


def _hero(hero_version_id: str, *, name: str, status: str, tag: int,
          variant_id: str = "v-1", updated_tag: int | None = None,
          bindings: tuple[tuple[str, str], ...] | None = None) -> dict[str, Any]:
    updated = _sha(updated_tag) if updated_tag is not None else _sha(9)
    return {
        "hero_version_id": hero_version_id,
        "product_key": "calzas-rojas",
        "version_name": name,
        "status": status,
        "created_by": "alice",
        "created_at": "2026-09-01T08:00:00Z",
        "updated_at": f"2026-09-0{tag}T08:00:00Z",
        "bindings": list(bindings or [(variant_id, _sha(tag))]),
    }


# ================================================================ Node 事实脚本

_JS_FACT_SCRIPT = r'''
import * as m from "./media.mjs";

const SHA1 = "01" + "0".repeat(62);
const SHA2 = "02" + "0".repeat(62);
const SHA3 = "03" + "0".repeat(62);
const SHA9 = "09" + "0".repeat(62);

const view = {
  product_key: "calzas-rojas", product_name: "Calzas rojas",
  product_status: "active", product_type_key: "calzas",
  revision_id: "rev-0001", revision_number: 3,
  style_count: 2, variant_count: 4, active_variant_count: 2,
  styles: [
    { style_id: "s-1", style_key: "default", name: "Dinosaurio",
      status: "active", variants: [
        { variant_id: "v-1", variant_key: "azul", status: "active",
          dimensions: { color: "azul", size: "m" }, internal_sku: "SKU-1",
          detail_media: [{ sha256: SHA1, filename: "a.png" },
                         { sha256: SHA1, filename: null }] },
        { variant_id: "v-2", variant_key: "verde", status: "active",
          dimensions: { color: "verde" }, internal_sku: null,
          detail_media: [{ sha256: SHA2, filename: "c.png" }] },
        { variant_id: "v-3", variant_key: "rojo", status: "archived",
          dimensions: {}, internal_sku: null, detail_media: [] },
      ] },
    { style_id: "s-2", style_key: "viejo", name: "Viejo",
      status: "archived", variants: [
        { variant_id: "v-4", variant_key: "negro", status: "active",
          dimensions: { size: "uni" }, internal_sku: null,
          detail_media: [{ sha256: SHA1, filename: null }] },
      ] },
  ],
};

const actives = m.activeVariantsOf(view);

const readyOld = { hero_version_id: "h-old", product_key: "calzas-rojas",
  version_name: "旧版", status: "ready", created_by: "alice",
  created_at: "2026-09-01T08:00:00Z", updated_at: "2026-09-02T08:00:00Z",
  bindings: [{ variant_id: "v-1", sha256: SHA9 }] };
const readyNew = { hero_version_id: "h-new", product_key: "calzas-rojas",
  version_name: "新版", status: "ready", created_by: "alice",
  created_at: "2026-09-01T08:00:00Z", updated_at: "2026-09-05T08:00:00Z",
  bindings: [{ variant_id: "v-2", sha256: SHA2 },
             { variant_id: "v-1", sha256: SHA1 }] };
const draftGap = { hero_version_id: "h-draft", product_key: "calzas-rojas",
  version_name: "补缺草稿", status: "draft", created_by: "bob",
  created_at: "2026-09-06T08:00:00Z", updated_at: "2026-09-06T09:00:00Z",
  bindings: [{ variant_id: "v-1", sha256: SHA1 }] };
const readyPartialLatest = { hero_version_id: "h-partial", product_key: "calzas-rojas",
  version_name: "最新部分绑定", status: "ready", created_by: "alice",
  created_at: "2026-09-07T08:00:00Z", updated_at: "2026-09-07T08:00:00Z",
  bindings: [{ variant_id: "v-1", sha256: SHA3 }] };

const gallery = [
  { sha256: SHA1, basename: "a.png", image_format: "png", width: 800,
    height: 800, byte_size: 2048, created_at: "2026-09-01T08:00:00Z" },
  { sha256: SHA2, basename: "c.png", image_format: "png", width: 900,
    height: 1200, byte_size: 4096, created_at: "2026-09-02T08:00:00Z" },
];

const cards = [
  { left: 0, right: 100 }, { left: 100, right: 200 },
  { left: 200, right: 300 }, { left: 300, right: 400 },
];

const out = {};

// ---- 校验与受控路径 ----
const SHA_AB = "ab" + "0".repeat(62);   // 含十六进制字母，可验证大小写规则
out.shaOk = m.isSha256(SHA1);
out.shaAbcOk = m.isSha256(SHA_AB);
out.shaBadUpper = m.isSha256(SHA_AB.toUpperCase());
out.shaBadLen = m.isSha256("ab");
out.shaBadNonHex = m.isSha256("zz".repeat(32));
out.shaBadType = m.isSha256(42);
out.tokenOk = m.isOpaqueToken("hero-0001") && m.isOpaqueToken("rev_1.x");
out.tokenBadSpace = !m.isOpaqueToken("bad key");
out.urls = {
  plain: m.mediaUrls("calzas-rojas", SHA1),
  enc: m.mediaUrls("a/b c", SHA1),
  badSha: m.mediaUrls("k", "not-a-sha"),
};
out.urlNoRawSpace = !out.urls.enc.read.includes("a/b") && !out.urls.enc.read.includes(" ");
out.urlHasEncoded = out.urls.enc.read.includes("%2F") && out.urls.enc.read.includes("%20");

// ---- 拖拽纯规则 ----
out.drag = {
  below: m.dragReached(3, 0),
  hitX: m.dragReached(4, 0),
  hitNeg: m.dragReached(-5, 1),
  hitY: m.dragReached(0, 4),
  diagonalSmall: m.dragReached(2, 2),      // 2.83px < 4px
  diagonalBig: m.dragReached(3, 3),        // 4.24px >= 4px
  nan: m.dragReached(NaN, 0),
  customTight: m.dragReached(4, 0, 5),   // 4px < 自定义 5px → 未激活
  customHit: m.dragReached(5, 0, 5),     // 5px >= 5px → 激活
};
out.drop = {
  dragLastToFront: m.dropIndexAtPointer(40, cards, 2),   // → 0
  dragFirstToEnd: m.dropIndexAtPointer(360, cards, 0),   // → 3
  ownSlot: m.dropIndexAtPointer(150, cards, 1),          // → 1（无换位）
  betweenTwo: m.dropIndexAtPointer(251, cards, 1),       // → 2
  draggedIgnored: m.dropIndexAtPointer(90, cards, 0),    // → 0（其它卡片中心都不在左）
  clampedBeyondEnd: m.dropIndexAtPointer(9999, cards, 2),// → 3
};
out.noop = {
  same: m.moveNoop(1, 1),
  real: !m.moveNoop(0, 2),
  crossType: m.moveNoop("2", 2),
};

// ---- 激活即用触发 pointer 事件算落点（快速松手回归） ----
// 模拟：pointerdown 后一次大位移的首次 pointermove 即激活会话，随后立即 pointerup。
const mkDragSession = (fromIndex, x, y) => ({
  card: {}, pointerId: 1, index: fromIndex, fromIndex,
  startX: x, startY: y, active: false, lastK: null,
});
out.quickRelease = (() => {
  const s = mkDragSession(0, 100, 50);
  // 首次 pointermove 位移 ~260px：激活函数必须用“触发事件”坐标立即算落点
  const after = m.activateDragOnMove(s, 360, 60, cards);
  const move = m.settleDrag(after); // 立刻松手（无后续 pointermove）
  return {
    changed: after !== s,
    active: after.active,
    lastK: after.lastK,
    lastKFromEvent: after.lastK === m.dropIndexAtPointer(360, cards, 0),
    settle: move,
  };
})();
out.quickReleaseShort = (() => {
  const s = mkDragSession(1, 100, 50);
  const after = m.activateDragOnMove(s, 102, 51, cards); // 位移 2px：未达阈值
  return { changed: after !== s, active: after.active, lastK: after.lastK,
           settle: m.settleDrag(after) };
})();
out.quickReleaseOwnSlot = (() => {
  const s = mkDragSession(1, 100, 50);
  const after = m.activateDragOnMove(s, 150, 300, cards); // 位移达标但落回原位
  return { active: after.active, lastK: after.lastK,
           settle: m.settleDrag(after) };
})();
out.quickReleaseNoRects = (() => {
  const s = mkDragSession(0, 100, 50);
  const after = m.activateDragOnMove(s, 360, 60, null); // 无卡片几何：不能定落点
  return { changed: after !== s, active: after.active, settle: m.settleDrag(after) };
})();
const base = ["A", "B", "C", "D"];
out.move = {
  toEnd: m.arrayMove(base, 0, 3),
  toFront: m.arrayMove(base, 3, 0),
  adjacent: m.arrayMove(base, 1, 2),
  sameIndex: m.arrayMove(base, 1, 1),
  outOfRange: m.arrayMove(base, 0, 7),
  negative: m.arrayMove(base, -1, 2),
  noMutate: base.join("") === "ABCD",
  rollback: m.sameShaOrder(m.arrayMove(m.arrayMove(base, 1, 3), 3, 1), base),
  dupPreserved: m.arrayMove(["x", "x", "y"], 0, 2),
};
out.sameOrder = {
  yes: m.sameShaOrder(["a", "b"], ["a", "b"]),
  no: m.sameShaOrder(["a", "b"], ["b", "a"]),
  len: m.sameShaOrder(["a"], ["a", "b"]),
};

// ---- 变体展开 / 尺寸 / 状态 ----
out.activeIds = actives.map((v) => v.variant_id);
out.activeCount = actives.length;
out.dupDetailKept = actives[0].shas.length === 2;
out.latestReadyHero = {
  newest: m.latestReadyHeroSha([readyOld, readyNew], "v-1"),
  other: m.latestReadyHeroSha([readyOld, readyNew], "v-2"),
  missing: m.latestReadyHeroSha([readyOld, readyNew], "v-9"),
  missingFromLatest: m.latestReadyHeroSha(
    [readyOld, readyNew, readyPartialLatest], "v-2"),
};

// ---- 详情图：先选款式再选变体的纯规则 ----
// 启用中款式（归档款式遮蔽其启用中变体）+ 款式内启用中变体筛选 + 紧凑变体标签
out.styleGroups = m.activeStyleGroups(actives)
  .map((g) => ({ value: g.style_value, name: g.style_name, count: g.count }));
out.styleVariants = {
  defaultStyle: m.variantsForStyle(actives, "default").map((v) => v.variant_id),
  unknownStyle: m.variantsForStyle(actives, "viejo").length,
  emptyValue: m.variantsForStyle(actives, "").length,
};
out.shortLabels = actives.map((v) => v.short_label);
out.styleGroupsEmpty = m.activeStyleGroups([]).length;
out.dims = m.dimensionText({ color: "azul", size: "m" });
out.dimsEmpty = m.dimensionText({});
out.dimsArr = m.dimensionText([{ color: "negro" }, { size: "uni" }]);
out.dimsNull = m.dimensionText(null);
out.statusZh = { active: m.itemStatusZh("active"), archived: m.itemStatusZh("archived"),
                 unknown: m.itemStatusZh("mystery"),
                 nullStatus: m.itemStatusZh(null),
                 heroDraft: m.heroStatusZh("draft"),
                 heroReady: m.heroStatusZh("ready"),
                 heroArchived: m.heroStatusZh("archived"),
                 heroUnknown: m.heroStatusZh("bogus"),
                 heroNull: m.heroStatusZh(null) };

// ---- 商品状态（product-core ProductStatus：active / stopping / stopped / archived） ----
out.productStatus = {
  active: m.productStatusZh("active"),
  stopping: m.productStatusZh("stopping"),
  stopped: m.productStatusZh("stopped"),
  archived: m.productStatusZh("archived"),
  unknown: m.productStatusZh("mystery"),
  nullStatus: m.productStatusZh(null),
  // 款式 / 变体仍用 itemStatusZh（不受商品状态词表影响）
  itemActive: m.itemStatusZh("active"),
  itemStopping: m.itemStatusZh("stopping"),
  itemStopped: m.itemStatusZh("stopped"),
  itemUnknown: m.itemStatusZh("mystery"),
};

// ---- 主图版本：默认选中（最近可用 READY，其次最近更新时间）/ 日期 / 绑定进度 ----
const draftNewer = { ...draftGap, hero_version_id: "h-draft-new",
  updated_at: "2026-09-09T08:00:00Z" };
out.heroPick = {
  prefersRecentReady: m.pickDefaultHeroVersion([draftGap, readyOld, readyNew]),
  readyBeatsNewerDraft: m.pickDefaultHeroVersion([draftNewer, readyOld]),
  fallbackRecent: m.pickDefaultHeroVersion([draftGap, draftNewer]),
  single: m.pickDefaultHeroVersion([readyOld]),
  empty: m.pickDefaultHeroVersion([]),
  invalid: m.pickDefaultHeroVersion(null),
  skipInvalidEntry: m.pickDefaultHeroVersion([{ status: "ready" }, readyOld]),
};
out.heroDates = {
  created: m.versionTimeText(readyNew, "created_at"),
  updated: m.versionTimeText(readyNew, "updated_at"),
  missing: m.versionTimeText({ hero_version_id: "h" }, "updated_at"),
  bad: m.versionTimeText({ updated_at: "not-a-date" }, "updated_at"),
  nullVersion: m.versionTimeText(null, "created_at"),
};
out.binding = (() => {
  const full = m.heroBindingProgress(readyNew, actives);
  const partial = m.heroBindingProgress(draftGap, actives);
  const groups = m.heroBindingGroups(readyNew, actives);
  return {
    bound: full.bound, total: full.total, missing: full.missing.length,
    text: m.heroProgressText(full),
    partialBound: partial.bound,
    partialText: m.heroProgressText(partial),
    emptyText: m.heroProgressText(m.heroBindingProgress(readyNew, [])),
    groups: groups.map((g) => ({ style: g.style_name,
      rows: g.variants.map((r) => ({ id: r.variant_id, sha: r.sha256 })) })),
  };
})();

// ---- 详情图：按索引移除（重复 SHA）/ 上移下移边界 / 预览请求 ----
const dupList = [SHA1, SHA2, SHA1, SHA3];
out.removeByIndex = {
  first: m.shasWithoutIndex(dupList, 0),
  secondDup: m.shasWithoutIndex(dupList, 2),
  last: m.shasWithoutIndex(dupList, 3),
  outOfRange: m.shasWithoutIndex(dupList, 9),
  negative: m.shasWithoutIndex(dupList, -1),
  notArray: m.shasWithoutIndex(null, 0),
  noMutate: dupList.length === 4,
};
out.shift = {
  upFirst: m.shiftIndex(0, "up", 4),
  up: m.shiftIndex(2, "up", 4),
  down: m.shiftIndex(1, "down", 4),
  downLast: m.shiftIndex(3, "down", 4),
  badDirection: m.shiftIndex(1, "side", 4),
  badIndex: m.shiftIndex(9, "up", 4),
  emptyList: m.shiftIndex(0, "up", 0),
};
out.preview = {
  req: m.previewRequest("calzas-rojas", SHA1, { filename: "a.png", title: "图 A" }),
  defaultTitle: m.previewRequest("k", SHA2, {}),
  encoded: m.previewRequest("a/b c", SHA1, {}),
  badSha: m.previewRequest("k", "nope", {}),
  noWindow: m.openSharedPreview("k", SHA1, {}),
};
// 移除动作兼容：set_ordered 按索引重建有序数组（重复 SHA 只删该位置）
out.removeAction = m.detailActionBody("set_ordered",
  { revision_id: "rev-0001", revision_number: 3 },
  { variant_id: "v-1", sha256s: m.shasWithoutIndex([SHA1, SHA1, SHA2], 1) });

// ---- 商品头缩略图（V2 10.4：只来自最近未归档 READY 版本的有效 Variant 绑定） ----
// 1) 最近 updated_at 的 READY 版本中第一个活动 Variant 绑定（h-new 更新更晚）
const coverNewest = m.coverPick({ view, versions: [readyOld, readyNew] });
// 只绑定归档样式变体（v-4）的 READY：无有效活动绑定 → 占位（不回退详情图）
const coverArchiveOnly = m.coverPick({
  view,
  versions: [{ ...readyNew, bindings: [{ variant_id: "v-4", sha256: SHA2 }] }],
});
// 无 READY 版本（但商品有详情图 / 素材库）：一律占位，不回退
const coverDetailOnly = m.coverPick({ view, versions: [] });
const noDetailView = {
  product_key: "p", styles: [
    { style_id: "s", style_key: "sk", name: "S", status: "active",
      variants: [
        { variant_id: "v1", variant_key: "k1", status: "active",
          dimensions: {}, internal_sku: null, detail_media: [] },
      ] },
  ],
};
const coverGalleryOnly = m.coverPick({
  view: noDetailView, versions: [],
});
const coverNone = m.coverPick({ view: { styles: [] }, versions: [] });
// 存在 READY 有效绑定时：即使详情图 / Gallery 存在也只取 READY 绑定
const detailView = {
  product_key: "p", styles: [
    { style_id: "s", style_key: "sk", name: "S", status: "active",
      variants: [
        { variant_id: "v1", variant_key: "k1", status: "active",
          dimensions: {}, internal_sku: null,
          detail_media: [{ sha256: SHA1, filename: null }] },
      ] },
  ],
};
const coverReadyWithActive = m.coverPick({ view: detailView, versions:
  [{ ...readyOld, bindings: [{ variant_id: "v1", sha256: SHA9 }] }] });
const coverReadyNoBinding = m.coverPick({ view: detailView, versions:
  [{ ...readyOld, bindings: [] }] });
out.cover = {
  heroNewest: coverNewest,
  heroArchiveVariantOnly: coverArchiveOnly,
  detailOnly: coverDetailOnly,
  galleryOnly: coverGalleryOnly,
  none: coverNone,
  readyWithActive: { kind: coverReadyWithActive.kind,
    sha256: coverReadyWithActive.sha256 },
  readyNoBinding: { kind: coverReadyNoBinding.kind,
    sha256: coverReadyNoBinding.sha256 },
};

// ---- 乐观移动：按 sha 重组 detail_media（filename 跟随 sha，不按旧下标错配） ----
const optimisticView = {
  product_key: "p", styles: [
    { style_id: "s", style_key: "sk", name: "S", status: "active",
      variants: [
        { variant_id: "v1", variant_key: "k1", status: "active",
          dimensions: {}, internal_sku: null,
          detail_media: [
            { sha256: SHA1, filename: "a.png" },
            { sha256: SHA2, filename: "b.png" },
            { sha256: SHA3, filename: "c.png" },
            { sha256: SHA1, filename: "a.png" }, // 重复引用同一 sha
          ] },
      ] },
  ],
};
out.optimistic = {
  moved: m.optimisticViewFor(optimisticView, "v1",
    [SHA3, SHA1, SHA2, SHA1]).styles[0].variants[0].detail_media,
  untouched: m.optimisticViewFor(optimisticView, "other-v", [SHA1])
    .styles[0].variants[0].detail_media.length,
  unknownSha: m.optimisticViewFor(optimisticView, "v1",
    [SHA3, "04" + "0".repeat(62)]).styles[0].variants[0].detail_media,
};

// ---- 诊断派生 ----
const activesNorm = (vs) => vs.map((v) => ({ variant_id: v.variant_id,
  label: v.label, shas: v.shas }));
out.diag = {
  healthy: m.deriveMediaDiagnostics({
    activeVariants: activesNorm(actives),
    heroVersions: [readyNew],
    galleryShas: [SHA1, SHA2],
  }),
  missingDetail: m.deriveMediaDiagnostics({
    activeVariants: [{ variant_id: "v-x", label: "D / k", shas: [] }],
    heroVersions: [{ ...readyOld, bindings: [{ variant_id: "v-x",
      sha256: SHA1 }] }],
    galleryShas: [SHA1],
  }),
  missingAllBinding: m.deriveMediaDiagnostics({
    activeVariants: [{ variant_id: "v-x", label: "D / k", shas: [SHA1] }],
    heroVersions: [], galleryShas: [SHA1],
  }),
  draftCovers: m.deriveMediaDiagnostics({
    activeVariants: [{ variant_id: "v-1", label: "D / azul", shas: [SHA1] }],
    heroVersions: [draftGap], galleryShas: [SHA1, SHA2],
  }),
  orphanDetail: m.deriveMediaDiagnostics({
    activeVariants: [{ variant_id: "v-1", label: "D / azul",
      shas: ["05" + "0".repeat(62)] }],
    heroVersions: [readyNew], galleryShas: [SHA1, SHA2],
  }),
  orphanBinding: m.deriveMediaDiagnostics({
    activeVariants: [{ variant_id: "v-1", label: "D / azul", shas: [SHA1] }],
    heroVersions: [
      { ...readyNew, bindings: [{ variant_id: "v-1", sha256: SHA1 }] },
      { hero_version_id: "h-orphan", product_key: "calzas-rojas",
        version_name: "孤版", status: "archived", created_by: "alice",
        created_at: "2026-09-01T08:00:00Z",
        updated_at: "2026-09-03T08:00:00Z",
        bindings: [{ variant_id: "v-2", sha256: "06" + "0".repeat(62) }] },
    ],
    galleryShas: [SHA1, SHA2],
  }),
  ordered: m.deriveMediaDiagnostics({
    activeVariants: [
      { variant_id: "v-1", label: "D / azul", shas: [] },
      { variant_id: "v-2", label: "D / verde",
        shas: ["07" + "0".repeat(62)] },
    ],
    heroVersions: [draftGap, { ...readyNew, bindings: [] }],
    galleryShas: [SHA1, SHA2],
  }),
};

// ---- 错误码中文映射 ----
out.err = {
  codeText: m.apiErrorZh({ error: { code: "forbidden", message: "top secret" } }),
  unknownCode: m.apiErrorZh({ error: { code: "wat", message: "x" } }),
  fallback: m.apiErrorZh(null),
  reason: m.errorReason({ error: { details: { reason: "csrf_missing" } } }),
  reasonMissing: m.errorReason({ error: {} }),
};

// ---- Hero 按状态动作 ----
out.heroActions = {
  draft: m.heroActionsFor("draft"),
  ready: m.heroActionsFor("ready"),
  archived: m.heroActionsFor("archived"),
  unknown: m.heroActionsFor("bogus"),
};
out.readyNotEditable =
  ["set_binding", "remove_binding", "rename_draft", "promote", "delete_draft"]
    .every((a) => out.heroActions.ready.indexOf(a) === -1);

// ---- 渲染授权：写入口必须以 canWrite 为前提（只读 Viewer 对任何状态都无写动作） ----
// renderableHeroActions(status, canWrite)：Viewer（canWrite=false）→ []；
// Editor（canWrite=true）→ 与 heroActionsFor(status) 一致，绝不靠状态单因子放行。
out.renderable = {
  viewer: {
    draft: m.renderableHeroActions("draft", false),
    ready: m.renderableHeroActions("ready", false),
    archived: m.renderableHeroActions("archived", false),
    bogus: m.renderableHeroActions("bogus", false),
  },
  editor: {
    draft: m.renderableHeroActions("draft", true),
    ready: m.renderableHeroActions("ready", true),
    archived: m.renderableHeroActions("archived", true),
  },
};
out.viewerReadOnly =
  out.renderable.viewer.draft.length === 0
  && out.renderable.viewer.ready.length === 0
  && out.renderable.viewer.archived.length === 0
  && out.renderable.viewer.bogus.length === 0;
// Editor 行为保持不变：可写时渲染集合与 heroActionsFor 完全一致
out.editorMatchesHeroActions =
  JSON.stringify(out.renderable.editor) === JSON.stringify({
    draft: out.heroActions.draft,
    ready: out.heroActions.ready,
    archived: out.heroActions.archived,
  });

// ---- 动作请求体（extra forbid 关键字段） ----
const src = { revision_id: "rev-0001", revision_number: 3 };
out.detailBody = {
  move: m.detailActionBody("move", src,
    { variant_id: "v-1", from_index: 1, to_index: 2 }),
  replace: m.detailActionBody("replace_at", src,
    { variant_id: "v-1", index: 0, sha256: SHA1 }),
  ordered: m.detailActionBody("set_ordered", src,
    { variant_id: "v-1", sha256s: [SHA2, SHA1, SHA1] }),
  applyAll: m.detailActionBody("apply_source_to_all", src,
    { source_variant_id: "v-1" }),
  withReason: m.detailActionBody("move", { ...src, change_reason: "调整顺序" },
    { variant_id: "v-1", from_index: 1, to_index: 0 }),
};
out.detailBodyKeys = {
  move: Object.keys(out.detailBody.move).sort().join(","),
  replace: Object.keys(out.detailBody.replace).sort().join(","),
  applyAll: Object.keys(out.detailBody.applyAll).sort().join(","),
  noReason: !("change_reason" in out.detailBody.move),
};
out.detailTypes = {
  revNumberIsNumber: typeof out.detailBody.move.source_revision_number === "number",
  indexesAreNumbers: typeof out.detailBody.move.from_index === "number"
    && typeof out.detailBody.move.to_index === "number"
    && typeof out.detailBody.replace.index === "number",
};
out.detailThrows = {
  badAction: throws(() => m.detailActionBody("delete", src, {})),
  extraField: throws(() => m.detailActionBody("move", src,
    { variant_id: "v-1", from_index: 0, to_index: 1, mutation_id: "x" })),
  noRevision: throws(() => m.detailActionBody("move", {}, {})),
};

out.heroBody = {
  create: m.heroActionBody("create_draft", { version_name: "首版" }),
  clone: m.heroActionBody("clone_draft",
    { source_version_id: "h-ready", version_name: "副本" }),
  rename: m.heroActionBody("rename_draft",
    { hero_version_id: "h-1", version_name: "新名" }),
  binding: m.heroActionBody("set_binding",
    { hero_version_id: "h-1", variant_id: "v-1", sha256: SHA1 }),
  promote: m.heroActionBody("promote", { hero_version_id: "h-1" }),
};
out.heroBodyKeys = {
  create: Object.keys(out.heroBody.create).sort().join(","),
  clone: Object.keys(out.heroBody.clone).sort().join(","),
  promote: Object.keys(out.heroBody.promote).sort().join(","),
  createHasNoId: !("hero_version_id" in out.heroBody.create),
  cloneHasNoNewId: !("hero_version_id" in out.heroBody.clone),
};
out.heroThrows = {
  badAction: throws(() => m.heroActionBody("activate", {})),
  createWithId: throws(() => m.heroActionBody("create_draft",
    { version_name: "x", hero_version_id: "h-9" })),
  bindingMissingSha: throws(() => m.heroActionBody("set_binding",
    { hero_version_id: "h-1", variant_id: "v-1" })),
};

// ---- Hero 版本名称规则（V2 10.3 / require_hero_version_name；后端仍为权威） ----
out.nameRule = {
  okCn: m.validateHeroVersionName("秋冬首版主图"),
  okEn: m.validateHeroVersionName("Hero-2"),
  okMix: m.validateHeroVersionName("秋冬2026_主"),
  okBoundary60: m.validateHeroVersionName("a".repeat(60)),
  badSpace: m.validateHeroVersionName("秋冬 首版"),
  badIdeographicSpace: m.validateHeroVersionName("秋冬\u3000首版"),
  badNbsp: m.validateHeroVersionName("Hero\u00A0-2"),
  badTab: m.validateHeroVersionName("Hero\t2"),
  badParens: m.validateHeroVersionName("秋冬（副本）"),
  badDot: m.validateHeroVersionName("v1.2"),
  badColon: m.validateHeroVersionName("秋冬:2"),
  bad61: m.validateHeroVersionName("a".repeat(61)),
  badEmpty: m.validateHeroVersionName(""),
  badType: m.validateHeroVersionName(null),
};
out.cloneSuggestion = {
  normal: m.cloneNameSuggestion("首版"),
  long: m.cloneNameSuggestion("a".repeat(60)),
  empty: m.cloneNameSuggestion(""),
  longIsValid: (() => {
    const s = m.cloneNameSuggestion("a".repeat(60));
    return s.length === 60 && m.validateHeroVersionName(s).ok;
  })(),
  normalIsValid: m.validateHeroVersionName(m.cloneNameSuggestion("秋冬首版主图")).ok,
};

// ---- 时间 / 字节 / 用途筛选 ----
const t = new Date(2026, 8, 7, 12, 30, 5);
out.fmtTime = m.formatCheckTime(t);
out.fmtTimeBad = m.formatCheckTime(new Date(NaN));
out.bytes = { b: m.fmtBytes(500), kb: m.fmtBytes(200 * 1024),
              mb: m.fmtBytes(1024 * 1024) };
const used = m.usedShas(view, [readyNew, readyOld]);
out.used = {
  containsDetail: used.indexOf(SHA1) !== -1 && used.indexOf(SHA2) !== -1,
  containsHeroOnly: used.indexOf(SHA9) !== -1,
  unique: new Set(used).size === used.length,
};
out.galleryFilter = {
  all: m.galleryFilter(gallery, used, "all").length,
  used: m.galleryFilter(gallery, used, "used").length,
  unused: m.galleryFilter(gallery, used, "unused").length,
};

function throws(fn) {
  try { fn(); return false; } catch { return true; }
}

console.log(JSON.stringify(out));
'''

# ================================================================ 运行器

def _run_media_js_facts(tmp_path: Path) -> dict[str, Any]:
    """把 media.js 复制为 .mjs 并由 Node 执行事实脚本；无 Node 则跳过。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用，跳过 JS 纯函数确定性测试（真实浏览器验收由 Codex 执行）")
    copy = tmp_path / "media.mjs"
    copy.write_bytes(_JS_PATH.read_bytes())
    driver = tmp_path / "driver.mjs"
    driver.write_text(_JS_FACT_SCRIPT, encoding="utf-8")
    proc = subprocess.run(
        [node, str(driver)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"node 失败：{proc.stderr}"
    return json.loads(proc.stdout)


@pytest.fixture(scope="module")
def facts(tmp_path_factory: Any) -> dict[str, Any]:
    return _run_media_js_facts(tmp_path_factory.mktemp("media-js-facts"))


def _src() -> str:
    return _JS_PATH.read_text(encoding="utf-8")


def _code_only() -> str:
    """去掉注释后再做词面扫描（注释里的说明性文字不算代码级使用）。"""
    src = _src()
    src = re.sub(r"/\*[\s\S]*?\*/", "", src)
    src = re.sub(r"//[^\n]*", "", src)
    return src


# ================================================================ 源码级合同

def test_media_js_exists_and_is_es_module() -> None:
    assert _JS_PATH.exists()
    src = _src()
    assert src.startswith("/*")
    assert "export function" in src
    # 顶层 DOM 副作用守卫：Node import 零副作用。
    assert 'if (typeof document !== "undefined")' in src
    assert 'document.addEventListener("DOMContentLoaded", initMediaPage)' in src


def test_media_js_no_innerhtml_no_external_urls_no_html5_dnd() -> None:
    """动态内容只用 DOM API；无 HTML 字符串拼接、无外部资源、无原生 drag/drop。"""
    src = _code_only()
    for token in ("innerHTML", "outerHTML", "insertAdjacentHTML",
                  "document.write", "eval(", "new Function",
                  "dataTransfer", 'addEventListener("drop"',
                  "addEventListener('drop'", "draggable: true",
                  "http://", "https://", "//cdn."):
        assert token not in src, f"media.js 代码禁止出现：{token}"
    # 拖拽只使用 Pointer Events 词面（pointerdown/pointermove/pointerup/cancel/
    # setPointerCapture）且没有上下箭头 UI 的上下移动动作。
    for token in ("pointerdown", "pointermove", "setPointerCapture",
                  "pointerup", "pointercancel"):
        assert token in src
    # 领域无 current/default/activate 语义：动作名不做切换/默认激活。
    for token in ('"activate"', "current/default", 'action: "activate"',
                  '"current_version"', "default_version"):
        assert token not in src, f"禁止出现语义词：{token}"


def test_media_js_controlled_relative_urls_and_write_action_whitelist() -> None:
    src = _src()
    # 媒体 URL 只由 encodeURIComponent(product_key/sha256) 组成的受控相对路径。
    assert src.count("encodeURIComponent(") >= 6
    assert "/api/v1/products/" in src and "/gallery" in src
    assert "/media-workspace" in src and "/hero-versions" in src
    assert "/detail-media/actions" in src and "/hero-versions/actions" in src
    for action in ("set_ordered", "replace_at", "move", "apply_source_to_all"):
        assert action in src
    for action in ("create_draft", "clone_draft", "rename_draft",
                   "set_binding", "remove_binding", "promote", "archive",
                   "delete_draft"):
        assert action in src
    # 不实现 current/default/activate 语义（动作白名单见 HERO_ACTIONS 冻结数组）。
    assert src.count('"create_draft"') >= 1 and src.count('"delete_draft"') >= 1
    for token in ('"activate"', "current/default"):
        assert token not in _code_only(), f"禁止出现语义词：{token}"


def test_media_js_uses_frozen_dom_contract_ids() -> None:
    src = _src()
    # media.js 消费 S4-03A 冻结 DOM 合同中的内容区 / 控件 id（#product-identity 等
    # 区块容器由页面壳持有，media.js 只填其子节点）。
    for ident in ("media-workspace", "product-cover",
                  "product-name", "product-meta", "product-stats",
                  "media-alert", "media-live-status", "panel-gallery",
                  "panel-detail", "panel-hero", "panel-diagnostics",
                  "gallery-summary", "gallery-filters", "gallery-grid",
                  "detail-style-select", "detail-variant-list",
                  "detail-actions", "detail-add-input", "detail-apply-all",
                  "detail-list", "hero-summary", "hero-create", "hero-list",
                  "hero-editor", "diagnostic-summary", "diagnostic-list"):
        assert f'"{ident}"' in src or f"'{ident}'" in src or f"#{ident}" in src, \
            f"应引用冻结 DOM id：{ident}"


def test_media_js_reads_csrf_and_idempotency_headers_on_writes() -> None:
    src = _src()
    assert 'X-CSRF-Token' in src and 'readMeta("csrf-token")' in src
    assert "Idempotency-Key" in src
    assert 'readMeta("app-can-write")' in src
    assert "textContent" in src


# ================================================================ 纯函数事实断言

def test_js_validators_and_controlled_urls(facts: dict[str, Any]) -> None:
    assert facts["shaOk"] is True and facts["shaAbcOk"] is True
    assert facts["shaBadUpper"] is False and facts["shaBadLen"] is False
    assert facts["shaBadNonHex"] is False and facts["shaBadType"] is False
    assert facts["tokenOk"] is True and facts["tokenBadSpace"] is True
    # 受控相对路径：普通 key 原样，特殊字符经 encodeURIComponent，无裸空白/分隔符。
    assert facts["urls"]["plain"] == {
        "read": f"/api/v1/products/calzas-rojas/gallery/{'01' + '0' * 62}"}
    assert facts["urlNoRawSpace"] is True
    assert facts["urlHasEncoded"] is True
    # 非法 sha → 拒绝进入受控读取段（不拼接任意用户串）。
    assert facts["urls"]["badSha"]["read"].endswith("/gallery/")


def test_js_detail_variant_uses_latest_ready_hero_without_fallback(facts: dict[str, Any]) -> None:
    assert facts["latestReadyHero"] == {
        "newest": SHA1,
        "other": SHA2,
        "missing": None,
        "missingFromLatest": None,
    }


def test_js_drag_threshold_short_drag(facts: dict[str, Any]) -> None:
    d = facts["drag"]
    assert d["below"] is False and d["hitX"] is True and d["hitNeg"] is True
    assert d["hitY"] is True
    assert d["diagonalSmall"] is False   # 2.83px < 4px → 短拖
    assert d["diagonalBig"] is True      # 4.24px >= 4px → 真正拖拽
    assert d["nan"] is False
    assert d["customTight"] is False   # 自定义阈值 5px：4px 位移不算拖拽
    assert d["customHit"] is True


def test_js_drop_index_front_back_cross_card(facts: dict[str, Any]) -> None:
    drop = facts["drop"]
    assert drop["dragLastToFront"] == 0        # 最后一张拖到最前
    assert drop["dragFirstToEnd"] == 3         # 第一张拖到最后
    assert drop["ownSlot"] == 1                # 落回原位（下标相同 → 不写）
    assert drop["betweenTwo"] == 2             # 跨卡片：拖到第二、三张之间
    assert drop["draggedIgnored"] == 0         # 拖动卡片自身中心不参与计数
    assert drop["clampedBeyondEnd"] == 3       # 最右端边界 → 队尾
    noop = facts["noop"]
    assert noop["same"] is True and noop["real"] is True and noop["crossType"] is True


def test_js_quick_release_uses_trigger_event_for_drop(facts: dict[str, Any]) -> None:
    """回归：首次 pointermove 跨过阈值时即用触发事件算落点，大位移后立即松手也可提交。"""
    q = facts["quickRelease"]
    # 激活由触发事件完成（返回新会话），且落点由该事件坐标算出（而非留空待后续 move）
    assert q["changed"] is True
    assert q["active"] is True
    assert q["lastK"] == 3
    assert q["lastKFromEvent"] is True
    # 立刻松手（无后续 pointermove）也能得出待提交 move
    assert q["settle"] == {"fromIndex": 0, "toIndex": 3}
    # 短拖（<4px）不激活、不写
    short = facts["quickReleaseShort"]
    assert short["changed"] is False and short["active"] is False
    assert short["lastK"] is None and short["settle"] is None
    # 位移达标但落回原位：激活但不写
    own = facts["quickReleaseOwnSlot"]
    assert own["active"] is True and own["lastK"] == 1
    assert own["settle"] is None
    # 无卡片几何（rects 缺失）：无法定落点 → 不激活、不写（防御分支）
    none = facts["quickReleaseNoRects"]
    assert none["changed"] is False and none["active"] is False
    assert none["settle"] is None


def test_media_js_drag_wiring_feeds_trigger_event_into_activation() -> None:
    """浏览器接线层：window pointermove 必须把触发事件坐标交给激活函数（防回归）。"""
    src = _code_only()
    assert "const onWindowMove = (ev) => {" in src
    assert "activateDragOnMove(drag, ev.clientX, ev.clientY," in src
    assert "drag = next" in src and "activateDragCapture(drag, commitMove)" in src
    # 松手只经 settleDrag 决定是否写（lastK 为空 / 原位 → 不写）。
    assert "const move = settleDrag(session)" in src


def test_media_js_file_triggers_are_independent_buttons() -> None:
    """文件触发控件：独立 type=button 触发隐藏 input；input 不嵌套在 label/button 内，
    避免原生 label 转发与手动 click 的重复激活；拖拽排除按钮与输入。"""
    src = _code_only()
    # 四个文件触发点（详情替换 / 添加详情图 / 无图变体同位置添加 / Hero 上传绑定）
    # 都是 md-file-trigger 按钮，各自由独立隐藏 input + input.click() 触发
    assert src.count('class: "md-file-trigger') >= 4
    assert src.count("input.click()") == 4
    # input 与按钮/标签解耦：不存在把 file input 嵌套进 label/button 的拼接
    assert "label.append(input)" not in src
    assert "button.append(input)" not in src
    assert 'for: ""' not in src
    # 拖拽起点排除隐藏输入与触发按钮
    assert '".md-file-input, .md-file-trigger"' in src
    # 每个触发按钮都在点击时先做 busy 守卫
    assert src.count("if (isBusy()) {") >= 3
    # 选文件后立即执行 + 完成后清空以允许重选同文件
    assert src.count('input.value = ""') >= 3


def test_js_array_move_and_rollback_snapshot(facts: dict[str, Any]) -> None:
    mv = facts["move"]
    assert mv["toEnd"] == ["B", "C", "D", "A"]
    assert mv["toFront"] == ["D", "A", "B", "C"]
    assert mv["adjacent"] == ["A", "C", "B", "D"]
    assert mv["sameIndex"] == ["A", "B", "C", "D"]
    assert mv["outOfRange"] == ["A", "B", "C", "D"]   # 越界边界：安全拷贝
    assert mv["negative"] == ["A", "B", "C", "D"]
    assert mv["noMutate"] is True
    assert mv["rollback"] is True                       # move 后反向 move 完整恢复
    assert mv["dupPreserved"] == ["x", "y", "x"]        # 重复项不折叠
    so = facts["sameOrder"]
    assert so["yes"] is True and so["no"] is False and so["len"] is False


def test_js_active_variants_dimension_and_status(facts: dict[str, Any]) -> None:
    assert facts["activeIds"] == ["v-1", "v-2"]   # 归档样式（含活动变体）被遮蔽
    assert facts["activeCount"] == 2
    assert facts["dupDetailKept"] is True         # 详情图重复 sha 原样保留
    assert facts["dims"] == "azul · m"
    assert facts["dimsEmpty"] == ""
    assert facts["dimsArr"] == "negro · uni"
    assert facts["dimsNull"] == ""
    zh = facts["statusZh"]
    assert zh["active"] == "启用中" and zh["archived"] == "已归档"
    assert zh["unknown"] == "未知状态"
    assert zh["nullStatus"] == "未知状态"
    assert zh["heroDraft"] == "草稿"
    assert zh["heroReady"] == "可用"
    assert zh["heroArchived"] == "已归档"
    assert zh["heroUnknown"] == "未知状态" and zh["heroNull"] == "未知状态"
    ps = facts["productStatus"]
    # 商品状态词表：active / stopping / stopped / archived（未知不静默吞掉）
    assert ps["active"] == "启用中"
    assert ps["stopping"] == "停售中"
    assert ps["stopped"] == "已停售"
    assert ps["archived"] == "已归档"
    assert ps["unknown"] == "未知状态" and ps["nullStatus"] == "未知状态"
    # 款式 / 变体仍走 itemStatusZh：商品独有的 stopping/stopped 不进入条目词表
    assert ps["itemActive"] == "启用中"
    assert ps["itemStopping"] == "未知状态"
    assert ps["itemStopped"] == "未知状态"
    assert ps["itemUnknown"] == "未知状态"


def test_js_detail_style_groups_and_style_scoped_variants(facts: dict[str, Any]) -> None:
    """先选款式再选变体：款式列表只含启用中款式（归档款式遮蔽其变体），变体列表必须
    按款式筛选（未知 / 空款式值不回退到全量）；变体 chip 用紧凑标签（不含款式名前缀）。"""
    assert facts["styleGroups"] == [
        {"value": "default", "name": "Dinosaurio", "count": 2}]
    assert facts["styleGroupsEmpty"] == 0
    sv = facts["styleVariants"]
    assert sv["defaultStyle"] == ["v-1", "v-2"]
    assert sv["unknownStyle"] == 0   # 归档 / 未知款式值 → 空，不跨款式回退
    assert sv["emptyValue"] == 0
    assert facts["shortLabels"] == ["azul · m", "verde"]


def test_js_hero_version_default_selection_and_dates(facts: dict[str, Any]) -> None:
    """默认选中规则：优先最近可用（READY）且未归档的版本，否则最近更新时间版本；
    列表日期取自 created_at / updated_at，无效值显示为 —。"""
    p = facts["heroPick"]
    assert p["prefersRecentReady"] == "h-new"      # READY 中最新的 updated_at
    assert p["readyBeatsNewerDraft"] == "h-old"     # 可用优先于更新的草稿
    assert p["fallbackRecent"] == "h-draft-new"     # 无可用 → 最近更新时间
    assert p["single"] == "h-old"
    assert p["empty"] is None and p["invalid"] is None
    assert p["skipInvalidEntry"] == "h-old"         # 缺 id 的条目不参与选择
    d = facts["heroDates"]
    for key in ("created", "updated"):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", d[key])
    assert d["missing"] == "—" and d["bad"] == "—" and d["nullVersion"] == "—"


def test_js_hero_binding_progress_and_groups(facts: dict[str, Any]) -> None:
    """绑定进度只统计启用中变体；详情按款式分组逐变体给出绑定 sha 或未绑定。"""
    b = facts["binding"]
    assert b["bound"] == 2 and b["total"] == 2 and b["missing"] == 0
    assert b["text"] == "全部绑定（2/2）"
    assert b["partialBound"] == 1
    assert b["partialText"] == "已绑定 1/2 个启用中变体"
    assert b["emptyText"] == "无启用中变体"
    assert len(b["groups"]) == 1
    group = b["groups"][0]
    assert group["style"] == "Dinosaurio"
    assert group["rows"] == [
        {"id": "v-1", "sha": "01" + "0" * 62},
        {"id": "v-2", "sha": "02" + "0" * 62},
    ]


def test_js_detail_remove_by_index_and_move_bounds(facts: dict[str, Any]) -> None:
    """重复 SHA 只能按索引删除与排序：删除不得折叠其它相同 SHA；上移 / 下移首尾与
    非法输入不产生写入。"""
    r = facts["removeByIndex"]
    sha1, sha2, sha3 = ("01" + "0" * 62, "02" + "0" * 62, "03" + "0" * 62)
    assert r["first"] == [sha2, sha1, sha3]
    assert r["secondDup"] == [sha1, sha2, sha3]   # 删的是第 3 位的重复 SHA1
    assert r["last"] == [sha1, sha2, sha1]
    assert r["outOfRange"] == [sha1, sha2, sha1, sha3]
    assert r["negative"] == [sha1, sha2, sha1, sha3]
    assert r["notArray"] == []
    assert r["noMutate"] is True
    s = facts["shift"]
    assert s["upFirst"] is None and s["downLast"] is None
    assert s["up"] == 1 and s["down"] == 2
    assert s["badDirection"] is None and s["badIndex"] is None
    assert s["emptyList"] is None
    # 删除动作仍走既有 set_ordered 合同（不新增删除 API）
    action = facts["removeAction"]
    assert action["action"] == "set_ordered"
    assert action["variant_id"] == "v-1"
    assert action["sha256s"] == [sha1, sha2]


def test_js_shared_preview_request_and_absent_layer(facts: dict[str, Any]) -> None:
    """共享预览请求只由受控 gallery 相对路径组成；共享层缺失（Node / 无全局）时
    openSharedPreview 安全返回 false，不自行构造预览 DOM。"""
    p = facts["preview"]
    sha1, sha2 = "01" + "0" * 62, "02" + "0" * 62
    assert p["req"]["src"] == f"/api/v1/products/calzas-rojas/gallery/{sha1}"
    assert p["req"]["title"] == "图 A" and p["req"]["alt"] == "a.png"
    assert p["defaultTitle"]["src"] == f"/api/v1/products/k/gallery/{sha2}"
    assert p["defaultTitle"]["title"] == "图片预览"
    assert "%2F" in p["encoded"]["src"] and "%20" in p["encoded"]["src"]
    assert p["badSha"] is None
    assert p["noWindow"] is False


def test_js_cover_only_ready_binding(facts: dict[str, Any]) -> None:
    """V2 10.4：商品头缩略图只来自最近未归档 READY 版本的有效活动 Variant 绑定；
    无可用版本显示占位，不回退详情图 / Gallery。"""
    cover = facts["cover"]
    # 1) 最近 updated_at 的 READY 版本中第一个活动 Variant 绑定
    assert cover["heroNewest"]["kind"] == "hero"
    assert cover["heroNewest"]["sha256"] == "02" + "0" * 62   # 新版 h-new 首个活动绑定
    # READY 只绑定归档样式变体（v-4）→ 无有效绑定：占位（不回退详情图）
    assert cover["heroArchiveVariantOnly"]["kind"] == "none"
    assert cover["heroArchiveVariantOnly"]["sha256"] is None
    # 无 READY 版本，即使商品有详情图 / Gallery → 占位（不回退）
    assert cover["detailOnly"]["kind"] == "none"
    assert cover["detailOnly"]["sha256"] is None
    assert cover["galleryOnly"]["kind"] == "none"
    assert cover["galleryOnly"]["sha256"] is None
    # 空商品 / 无版本 → 中文占位（只用于后台识别）
    assert cover["none"]["kind"] == "none"
    assert cover["none"]["placeholder"] == "暂无可用主图"
    assert cover["none"]["sha256"] is None
    # 存在 READY 有效绑定时只取该绑定；无绑定的 READY 即使有详情图也占位
    assert cover["readyWithActive"] == {"kind": "hero",
                                        "sha256": "09" + "0" * 62}
    assert cover["readyNoBinding"] == {"kind": "none", "sha256": None}


def test_js_optimistic_move_keeps_sha_filename_mapping(facts: dict[str, Any]) -> None:
    """乐观重排按 sha 重组 detail_media：filename 跟随 sha，不按旧下标错配；
    其它变体不受影响；列表外的 sha 安全补 null。"""
    moved = facts["optimistic"]["moved"]
    # 旧序 [a(SHA1), b(SHA2), c(SHA3), a(SHA1)] → 新序 [SHA3, SHA1, SHA2, SHA1]
    assert moved == [
        {"sha256": "03" + "0" * 62, "filename": "c.png"},
        {"sha256": "01" + "0" * 62, "filename": "a.png"},
        {"sha256": "02" + "0" * 62, "filename": "b.png"},
        {"sha256": "01" + "0" * 62, "filename": "a.png"},
    ]
    assert facts["optimistic"]["untouched"] == 4   # 其它变体保持原状
    unknown = facts["optimistic"]["unknownSha"]
    assert unknown[1] == {"sha256": "04" + "0" * 62, "filename": None}


def test_js_diagnostics_derivation(facts: dict[str, Any]) -> None:
    diag = facts["diag"]
    assert diag["healthy"] == []
    # 每个活动变体必须至少 1 张详情图
    missing_detail = diag["missingDetail"]
    assert len(missing_detail) == 1
    issue = missing_detail[0]
    assert issue["severity"] == "high"
    assert issue["code"] == "variant_missing_detail_media"
    assert issue["impact"] and issue["fact"] and issue["suggestion"]
    assert issue["entry"] == "详情图"
    # 没有任何绑定（无 DRAFT/READY）→ 高
    assert diag["missingAllBinding"][0]["code"] == "variant_missing_hero_binding"
    assert diag["missingAllBinding"][0]["severity"] == "high"
    # DRAFT 覆盖缺口 → 中（可经发布草稿消除）
    draft = diag["draftCovers"]
    assert len(draft) == 1
    assert draft[0]["code"] == "variant_missing_ready_binding"
    assert draft[0]["severity"] == "medium"
    assert "补缺草稿" in draft[0]["fact"]
    # 引用 sha 不在 Gallery → 高（详情图引用与 Hero 绑定引用分别定位影响对象）
    orphan_detail = diag["orphanDetail"][0]
    assert orphan_detail["code"] == "sha_not_in_gallery"
    assert orphan_detail["severity"] == "high"
    assert "详情图" in orphan_detail["impact"]
    orphan_binding = diag["orphanBinding"][0]
    assert orphan_binding["code"] == "sha_not_in_gallery"
    assert "主图版本" in orphan_binding["impact"]
    # 严重程度排序稳定：high 全部在 medium 之前
    ordered = diag["ordered"]
    ranks = [("high", "medium", "low").index(i["severity"]) for i in ordered]
    assert ranks == sorted(ranks)
    codes = [i["code"] for i in ordered]
    assert codes[0] == "variant_missing_detail_media" or codes[0] == "sha_not_in_gallery"


def test_js_api_error_zh_whitelist(facts: dict[str, Any]) -> None:
    err = facts["err"]
    # 只显示白名单中文，服务端动态正文（message）绝不上屏
    assert err["codeText"] == "当前账号无此操作权限"
    assert "top secret" not in err["codeText"]
    assert err["unknownCode"] == "操作未完成，请稍后重试"
    assert err["fallback"] == "操作未完成，请稍后重试"
    assert err["reason"] == "csrf_missing"
    assert err["reasonMissing"] is None


def test_js_hero_version_name_rule_and_suggestion(facts: dict[str, Any]) -> None:
    """V2 10.3 名称规则：1-60 字符，仅 Unicode 字母 / 十进制数字 / - / _，
    不允许任何空白；克隆默认建议必须合法（后端仍为权威）。"""
    n = facts["nameRule"]
    for key in ("okCn", "okEn", "okMix", "okBoundary60"):
        assert n[key]["ok"] is True, key
    # 各种空白（ASCII 空格 / 表意空格 / NBSP / 制表符）一律拒绝
    for key in ("badSpace", "badIdeographicSpace", "badNbsp", "badTab"):
        assert n[key]["ok"] is False, key
        assert isinstance(n[key]["message"], str) and n[key]["message"]
        assert "空格" in n[key]["message"]
    # 非法符号（括号 / 点 / 冒号）拒绝
    for key in ("badParens", "badDot", "badColon"):
        assert n[key]["ok"] is False, key
    # 61 字符拒绝并给出长度提示；空名与非法类型拒绝
    assert n["bad61"]["ok"] is False and "60" in n["bad61"]["message"]
    assert n["badEmpty"]["ok"] is False and "不能为空" in n["badEmpty"]["message"]
    assert n["badType"]["ok"] is False
    c = facts["cloneSuggestion"]
    assert c["normal"] == "首版-2"
    assert len(c["long"]) == 60          # 原名超长时截断并预留 -2 后缀
    assert c["longIsValid"] is True
    assert c["normalIsValid"] is True
    assert c["empty"] == ""


def test_media_js_hero_version_name_frontend_uses_same_rule() -> None:
    """前端输入与示例全部符合同一名称规则：maxlength=60、无含空格/中文括号示例、
    创建/重命名/克隆提交前都做同规则校验并给中文提示。"""
    src = _code_only()
    assert "HERO_VERSION_NAME_MAX" in src and "HERO_VERSION_NAME_RE" in src
    assert "validateHeroVersionName" in src and "cloneNameSuggestion" in src
    # 不再使用旧 120 上限、含空格/括号的示例、trim 后直接提交
    assert 'maxlength: "120"' not in src
    assert "（副本）" not in src
    assert 'input.value.trim()' not in src
    # 占位只放合法无空格名称；输入框统一 60 上限；创建与行内编辑器都先校验
    assert "秋冬首版主图" in src
    assert 'maxlength: String(HERO_VERSION_NAME_MAX)' in src
    assert src.count("validateHeroVersionName(input.value)") >= 2
    assert "不能包含任何空格" in src
    assert "最多 60 个字符" in src


def test_js_hero_status_actions_ready_readonly(facts: dict[str, Any]) -> None:
    actions = facts["heroActions"]
    assert set(actions["draft"]) == {
        "set_binding", "remove_binding", "rename_draft", "promote",
        "delete_draft"}
    assert set(actions["ready"]) == {"clone_draft", "archive"}
    assert set(actions["archived"]) == {"clone_draft"}
    assert actions["unknown"] == []
    assert facts["readyNotEditable"] is True  # READY 不可绑定 / 改名 / 发布 / 删除


def test_js_viewer_renderable_hero_actions_all_status_readonly(facts: dict[str, Any]) -> None:
    """Viewer（canWrite=false）在 DRAFT / READY / ARCHIVED 任一主图版本下都没有写入口。
    渲染用动作集（renderableHeroActions）必须以 canWrite 为前提，不能单靠 heroActionsFor
    (status) 放行——否则 READY/ARCHIVED 的克隆 / 归档会绕过只读门禁。"""
    r = facts["renderable"]
    # 只读视图对三种状态（含未知状态）均无写动作
    assert facts["viewerReadOnly"] is True
    for status in ("draft", "ready", "archived"):
        assert r["viewer"][status] == [], f"Viewer {status} 不应有写入口：{r['viewer'][status]}"
    # Editor（可写）行为保持：渲染集合与 heroActionsFor(status) 完全一致
    assert facts["editorMatchesHeroActions"] is True
    assert set(r["editor"]["draft"]) == {
        "set_binding", "remove_binding", "rename_draft", "promote",
        "delete_draft"}
    assert set(r["editor"]["ready"]) == {"clone_draft", "archive"}
    assert set(r["editor"]["archived"]) == {"clone_draft"}


def test_media_js_hero_list_write_controls_gated_by_canwrite() -> None:
    """源码级防回归：主图版本列表的写操作控件必须经 renderableHeroActions(status,
    canWrite) 授权渲染，不能直接以 heroActionsFor(status) 作为渲染依据（否则会绕过
    state.canWrite 让 Viewer 看到归档 / 克隆等按钮）。"""
    src = _src()
    # 纯函数存在且同时消费状态与可写标志
    assert "export function renderableHeroActions(status, canWrite)" in src
    assert "if (!canWrite)" in src and "return [];" in src
    # 列表渲染把 status 与会话 canWrite 一起交给授权 helper
    assert "renderableHeroActions(version.status, state.canWrite)" in src
    # 旧绕过形态必须消失：不再用 heroActionsFor(version.status) 单因子决定按钮
    assert "const allowed = heroActionsFor(version.status);" not in src
    # 渲染只保留只读事实区，写控件整体只在可写前提下构建
    assert "if (allowed.length > 0)" in src
    assert 'class: "md-hero-actions"' in src


def test_js_detail_action_bodies_payload_keys(facts: dict[str, Any]) -> None:
    b = facts["detailBody"]
    assert b["move"] == {
        "action": "move", "source_revision_id": "rev-0001",
        "source_revision_number": 3, "variant_id": "v-1",
        "from_index": 1, "to_index": 2,
    }
    assert b["replace"] == {
        "action": "replace_at", "source_revision_id": "rev-0001",
        "source_revision_number": 3, "variant_id": "v-1", "index": 0,
        "sha256": "01" + "0" * 62,
    }
    assert b["ordered"]["sha256s"] == ["02" + "0" * 62, "01" + "0" * 62,
                                       "01" + "0" * 62]
    assert b["applyAll"] == {
        "action": "apply_source_to_all", "source_revision_id": "rev-0001",
        "source_revision_number": 3, "source_variant_id": "v-1",
    }
    # 每次用户意图提供可选 change_reason；未提供时绝不出现该键
    assert b["withReason"]["change_reason"] == "调整顺序"
    keys = facts["detailBodyKeys"]
    assert keys["move"] == "action,from_index,source_revision_id,source_revision_number,to_index,variant_id"
    assert keys["applyAll"] == "action,source_revision_id,source_revision_number,source_variant_id"
    assert keys["noReason"] is True
    types = facts["detailTypes"]
    assert types["revNumberIsNumber"] is True
    assert types["indexesAreNumbers"] is True
    throws = facts["detailThrows"]
    assert throws["badAction"] and throws["extraField"] and throws["noRevision"]


def test_js_hero_action_bodies_payload_keys(facts: dict[str, Any]) -> None:
    b = facts["heroBody"]
    assert b["create"] == {"action": "create_draft", "version_name": "首版"}
    assert b["clone"] == {"action": "clone_draft",
                          "source_version_id": "h-ready",
                          "version_name": "副本"}
    assert b["rename"]["hero_version_id"] == "h-1"
    assert b["binding"] == {"action": "set_binding", "hero_version_id": "h-1",
                            "variant_id": "v-1", "sha256": "01" + "0" * 62}
    assert b["promote"] == {"action": "promote", "hero_version_id": "h-1"}
    keys = facts["heroBodyKeys"]
    assert keys["create"] == "action,version_name"
    assert keys["clone"] == "action,source_version_id,version_name"
    assert keys["promote"] == "action,hero_version_id"
    # create/clone 不接受客户端 hero_version_id（服务端确定性派生）
    assert keys["createHasNoId"] is True and keys["cloneHasNoNewId"] is True
    throws = facts["heroThrows"]
    assert throws["badAction"] and throws["createWithId"]
    assert throws["bindingMissingSha"]


def test_js_time_bytes_and_gallery_usage_filter(facts: dict[str, Any]) -> None:
    # 检查时间展示：本地时区固定格式
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}",
                        facts["fmtTime"])
    assert facts["fmtTimeBad"] == "—"
    assert facts["bytes"]["b"] == "500 B"
    assert facts["bytes"]["kb"] == "200 KB"
    assert facts["bytes"]["mb"] == "1.0 MB"
    used = facts["used"]
    assert used["containsDetail"] is True       # 详情图引用计入已使用
    assert used["containsHeroOnly"] is True     # 只被 Hero 绑定引用的 sha 也计入
    assert used["unique"] is True
    g = facts["galleryFilter"]
    assert g["all"] == 2 and g["used"] == 2 and g["unused"] == 0


# ================================================================ 源码级回归（媒体控件生命周期 S4-03B）

def test_media_js_detail_style_select_enables_on_active_styles() -> None:
    """款式选择器：载入成功且有启用中款式 → 移除 disabled 与 aria-busy，选项只来自
    启用中款式（无“全部款式”通配项）；无启用中款式 → 保持 disabled 并显示明确空态；
    change 监听只绑定一次，切换款式时把当前变体回退到该款式第一个启用中变体。"""
    src = _code_only()
    # 模板初始为 disabled + aria-busy：载入结束必须二者都处理
    assert 'select.removeAttribute("aria-busy")' in src
    assert "select.disabled = false;" in src          # 有启用中款式 → 启用
    assert "select.disabled = true;" in src           # 无启用中款式 → 保持不可写
    # 无启用中款式时不残留“载入中”占位，给出明确空态文案
    assert "无启用中款式或变体" in src
    # 选项每次按当前启用中款式重建（数据刷新后不残留旧款式），change 监听只绑一次
    assert "activeStyleGroups(actives)" in src
    assert "select.replaceChildren();" in src
    assert 'select.dataset.mdBound = "1";' in src
    assert "if (!select.dataset.mdBound) {" in src
    # 不再提供“全部款式”通配：必须先落到具体款式才能选变体
    assert "全部款式" not in src
    # 切换款式 → 当前变体回退到该款式第一个启用中变体
    assert "variantsForStyle(currentVariants(state), next)[0]" in src
    assert "state.selectedStyleId = next;" in src
    # 选择器 value 与模型中的当前款式同步
    assert "select.value = state.selectedStyleId || " in src


def test_media_js_detail_current_variant_only_and_index_actions() -> None:
    """详情图：只渲染当前选中变体的有序缩略图条（不再按款式铺开全部变体的编辑组）；
    上移 / 下移 / 拖拽走既有 move，移除按索引走既有 set_ordered（重复 SHA 不折叠），
    不新增删除动作。"""
    src = _code_only()
    # 单当前变体工作区：旧的“按款式分组 + 多块变体编辑组”渲染已移除
    for dropped in ("renderDetailGroups", "renderVariantBlock",
                    "md-style-group", "md-variant-block"):
        assert dropped not in src, f"详情图不应再铺开多变体编辑组：{dropped}"
    # 当前变体工作区渲染唯一入口
    assert "function renderCurrentVariantWorkspace(listEl, variant, activeCount)" in src
    assert "renderCurrentVariantWorkspace(listEl, variant, actives.length)" in src
    assert "variantsForStyle(" in src
    assert "md-strip" in src
    # 上移 / 下移：纯函数算目标下标 + 既有 move 动作
    assert "shiftIndex(index, direction, variant.shas.length)" in src
    assert 'postDetailAction("move", {' in src
    # 移除：按索引重建有序数组后走既有 set_ordered
    assert "shasWithoutIndex(current, index)" in src
    assert 'postDetailAction("set_ordered", {' in src
    # 不新增删除动作 / 不引入其它详情图写动作
    assert "remove_at" not in src and "delete_media" not in src
    for action in ("set_ordered", "replace_at", "move", "apply_source_to_all"):
        assert f'"{action}"' in src
    # 应用操作文案统一为“全部启用中变体”
    assert "应用到全部启用中变体" in src
    assert "应用到全部变体" not in src


def test_media_js_detail_style_then_variant_selection_and_empty_add_entry() -> None:
    """先选款式再选变体：变体 chip 只在当前款式下渲染、当前态用 aria-pressed；当前变体
    无图时在缩略图条同一位置提供添加入口；每张卡片保留共享大图预览入口。"""
    src = _code_only()
    # 变体 chip 只取当前款式的启用中变体，并用 aria-pressed 表达当前态
    assert "variantsForStyle(actives, state.selectedStyleId)" in src
    assert '"md-variant-chips"' in src
    assert '"md-variant-chip"' in src
    assert 'chip.setAttribute("aria-pressed"' in src
    # 切换变体只改当前编辑上下文，不改变款式选择
    assert "state.selectedVariantId = v.variant_id;" in src
    # 无图时在同一缩略图条位置提供添加入口（选文件即上传追加）；非空列表也在卡片末尾
    # 提供同一入口（旧版交互），两处共用同一实现
    assert "md-add-tile" in src
    assert "该变体暂无详情图" in src
    assert "addDetailImage(target, file)" in src
    workspace = src.split("function renderCurrentVariantWorkspace")[1]
    workspace = workspace.split("function ")[0]
    assert "\n  if (state.canWrite) strip.append(stripAddControl(variant));" in workspace
    # 添加入口不在 length === 0 分支内：空态与非空列表都会渲染
    empty_branch = workspace.split("if (variant.shas.length === 0) {")[1]
    empty_branch = empty_branch.split("} else {")[0]
    assert "stripAddControl" not in empty_branch
    assert "strip.append(renderMediaCard(variant, i, strip));" in workspace
    # workspace 重绘完成后再次同步 busy 禁用态（卡片工具在保存中视觉 disabled）
    assert workspace.index("listEl.append(strip);") \
        < workspace.index("syncBusyControls();")
    assert "renderCurrentVariantWorkspace(listEl, variant, actives.length)" in src
    # 每张卡片保留共享预览入口（共享层缺失时才回退内联查看器）
    assert "openPreviewFor(sha" in src
    assert "openSharedPreview" in src
    # 写入期间只锁定写控件：大图预览（只读能力）不被禁用
    busy_body = src.split("function syncBusyControls")[1][:400]
    for control in (".md-variant-chip", ".md-move-btn", ".md-remove-btn",
                    ".md-replace-btn", ".md-add-tile"):
        assert control in busy_body, f"写入期间应锁定 {control}"
    assert ".md-preview-btn" not in busy_body


def test_media_js_detail_selection_survives_refresh_when_still_present() -> None:
    """数据刷新（载入 / 写入后重载）后保留仍存在的款式与变体选择，选择消失才回退到
    第一个启用中款式及其第一个启用中变体。"""
    src = _code_only()
    assert "function defaultStyleSelection(stateNow)" in src
    assert "defaultStyleSelection(state);" in src
    assert "function defaultSelection(stateNow)" in src
    assert "groups.some((g) => g.style_value === want)" in src
    assert "variantsForStyle(actives, stateNow.selectedStyleId)" in src
    assert "visible.some((v) => v.variant_id === want)" in src
    assert "stateNow.selectedVariantId = visible[0].variant_id;" in src



def test_media_js_detail_actions_preserve_controls_lifecycle() -> None:
    """详情编辑操作区：不得因清空 #detail-actions 永久移除 #detail-add-input /
    #detail-apply-all；编辑角色重渲染见同一组控件（mdBound 守卫防重复），Viewer 不出现写控件，
    “应用到全部”是真实 type=button 且保存中禁用。"""
    src = _code_only()
    # 不再整块清空 #detail-actions（旧实现因此永久丢掉 add/apply 容器）
    assert "clearNode(actions)" not in src
    # 冻结容器在编辑操作区渲染中显式保留 / 显隐，而非删除重建
    assert 'getElementById("detail-add-input")' in src
    assert 'getElementById("detail-apply-all")' in src
    # 添加控件容器自身加 mdBound 守卫（重复渲染不重复创建控件）
    assert "addInput.dataset.mdBound" in src
    assert 'addInput.dataset.mdBound = "1"' in src
    assert "if (addInput.dataset.mdBound) return;" in src
    # “应用到全部”容器同样 mdBound 守卫 + 真实 type=button
    assert "host.dataset.mdBound" in src
    assert 'host.dataset.mdBound = "1"' in src
    assert "if (host.dataset.mdBound) return;" in src
    assert '"md-primary md-apply-all"' in src
    assert 'btn.addEventListener("click", () => applyToAllClicked())' in src
    # 非编辑角色 / 空态：隐藏写控件，不把它们当作授权实现
    assert "addHost.hidden = true" in src
    assert "applyHost.hidden = true" in src
    assert "addHost.hidden = false" in src
    assert "applyHost.hidden = false" in src
    # 写队列保存中（busy）禁用“应用到全部”按钮；写结束 paintBusy 恢复
    assert "btn.disabled = isBusy()" in src


def test_media_js_detail_viewer_has_no_write_controls_and_no_div_disabled() -> None:
    """Viewer 不出现写控件；禁止用容器 div 的 disabled / click 充当授权或交互实现。"""
    src = _code_only()
    # 不再对 #detail-apply-all / #detail-add-input 容器 div 直接设 disabled 或绑 click
    assert "applyAll.disabled" not in src
    assert 'addEventListener("click", () => applyToAllClicked())' in src
    # 编辑操作区里，只有（canWrite && 有活动变体 && 有当前变体）才展示写控件
    assert "!!state.canWrite && actives.length > 0 && !!variant" in src
    # 写按钮都在 if (addHost)/(applyHost) 内按需绑定，阅读与空态不进入
    assert "bindAddInput();" in src
    assert "ensureApplyAllButton();" in src


def test_media_js_load_identity_and_controls_busy_reset() -> None:
    """加载态无障碍复位：#product-identity 的 aria-busy 成功/失败都结束；失败只留错误事实
    不伪装就绪；款式选择器 aria-busy 也随载入结束移除。"""
    src = _code_only()
    # 身份栏 aria-busy 复位
    assert 'getElementById("product-identity")' in src
    assert 'identity.removeAttribute("aria-busy")' in src
    # 失败路径不伪装就绪：保留错误提示，不调用 renderIdentity 的“已就绪”
    assert "liveStatus(\"出错了\")" in src
    assert 'productName.textContent = "商品资料加载失败"' in src
    # 款式选择器也结束 aria-busy（见 select 同步）
    assert 'select.removeAttribute("aria-busy")' in src


# ================================================================ 源码级回归（V2 图片工作区重构）

def test_media_js_shared_preview_layer_usage() -> None:
    """大图预览统一使用已存在的 window.CommerceOpsMediaPreview；media.js 不自行构造预览层
    DOM（预览层 id / class 只由 media_preview.js 持有）。"""
    src = _code_only()
    # 只在运行时读取共享全局入口，并调用其 open
    assert "window.CommerceOpsMediaPreview" in src
    assert "typeof api.open === \"function\"" in src
    assert "api.open(request) === true" in src
    # 共享层缺失时不构造替代 DOM：不出现预览层 id / class 合同
    for token in ("media-preview-dialog", "media-preview-overlay",
                  "media-preview-stage", "media-preview-close"):
        assert token not in src, f"media.js 不得自行构造共享预览层 DOM：{token}"
    # 受控 gallery 相对路径 + 中文标题/替代文本之外不传递其它字段
    assert "previewRequest(" in src
    assert "mediaUrls(productKey, sha256).read" in src


def test_media_js_hero_list_dates_progress_and_low_weight_tags() -> None:
    """主图版本列表：显示版本名 + created_at / updated_at + 绑定进度；草稿 / 可用 /
    已归档为低权重标签；READY 只表达为可用，不产生当前 / 默认主图字段。"""
    src = _code_only()
    assert 'versionTimeText(version, "created_at")' in src
    assert 'versionTimeText(version, "updated_at")' in src
    assert "heroProgressText(progress)" in src
    assert "heroBindingProgress(version, actives)" in src
    # 低权重标签由 hero-tag + 状态中文映射生成
    assert 'statusTag(heroStatusZh(version.status), status, "hero-tag")' in src
    # 默认选中规则走纯函数；列表点击即选中（不写业务字段）
    assert "pickDefaultHeroVersion(list)" in src
    # READY 不充当当前 / 默认主图：不出现对应业务字段名
    for token in ("is_default", "default_hero", "current_hero", "hero_is_default"):
        assert token not in src, f"不得引入默认 / 当前主图字段：{token}"


def test_media_js_status_wording_unified() -> None:
    """状态文案按对象语义统一：商品/款式/变体启用中，主图 READY 可用，未知为未知状态；
    商品状态单走 productStatusZh（含 stopping / stopped），款式 / 变体保持 itemStatusZh。"""
    src = _code_only()
    assert 'active: "启用中"' in src
    assert 'ready: "可用"' in src
    assert 'stopping: "停售中"' in src and 'stopped: "已停售"' in src
    assert 'STATUS_UNKNOWN_ZH = "未知状态"' in src
    assert 'export function productStatusZh(status)' in src
    # 身份头用商品状态词表，不使用条目词表
    assert 'productStatusZh(view.product_status)' in src
    assert 'itemStatusZh(view.product_status)' not in src
    assert '"活动变体"' not in src
    assert "启用中变体" in src
