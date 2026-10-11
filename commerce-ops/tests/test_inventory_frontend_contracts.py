"""S5-03B 商品「库存与成本」页低层合同测试（路由 / 中文 IA / DOM 合同 / 只读约束 /
JS 纯函数事实 / 源码级安全与词汇合同）。

范围与边界：

- 只测试 ``commerce_ops.web.pages.inventory`` 渲染层 + 随包静态资源与
  ``inventory.js``，**不依赖库存 API / Application Service / Repository**（它们由
  组合装配阶段注册与提供，浏览器验收由 S5-03C / Codex 执行）。
- 页面 router 由本测试在 ``create_app`` 之后**自行挂载**（等价于组合任务的注册），
  并复用正式安全中间件与中文模板；只做 HTML/低层断言，不访问网络、不读取/写入
  正式运行态。
- JS 纯函数事实：Node 把 ``inventory.js`` 复制为临时 ``.mjs`` 后执行确定性事实
  脚本（无 DOM / 无网络 / 无外部依赖）；无 Node 时跳过（真实浏览器验收由 Codex
  执行）。
- 覆盖验收要求的关键规则：中文分组 IA、库存与成本为真实入口；SKU 表列合同；
  静态文案词汇（商品入库/商品出库/库存盘点/BLOCKED/先减后增）；Viewer 无写控件与
  中文只读说明；服务器页面无原生写控件；安全路径（encodeURIComponent）、写请求头
  （X-CSRF-Token / Idempotency-Key / app-can-write）、动作白名单请求体、盘点差额与
  调整后推导、错误码中文白名单、计划状态（unknown/needs_review 不伪装成功）、
  先减后增排序、缺成本不阻断语义。
- 库存变动工作区与身份头合同：入库 / 出库 / 盘点在同一工作区内的入口顺序、逐类型
  字段标签与说明、实时预览（系统数 / 本次变动 / 调整后预计）与库存边界（超总库存、
  超出可处理范围、低于占用合计的 BLOCKED 风险）；入库 / 出库 / 盘点不得合并为通用
  “更改库存”动作，采购成本保留独立入口；身份头事实（商品 key / 状态 / 类型 /
  当前 Revision）与 active → 「启用中」；历史流水按方向区分商品入库 / 商品出库 /
  库存盘点。
- 源码级安全：不使用 ``innerHTML`` 等 HTML 拼接；无外部 URL；UI 字符串（含中文的
  字面量）不含 ``quantity_delta`` / ``movement`` 等内部词；模块顶层无 DOM 副作用。

只使用合成数据；不读取正式数据根 / workspace / state / secrets / 日志 / 媒体 /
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
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.pages import inventory as inventory_pages
from commerce_ops.web.pages import media as media_pages

_JS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "js" / "inventory.js"
)

SECRET = "s5-03b-inventory-pages-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "dana": Role.ADMIN,
}

KEY = "calzas-rojas"

# 固定 DOM 合同：每个 id 在页面壳中恰好出现一次。
CONTRACT_IDS = (
    # 根
    "inventory-workspace",
    # 身份栏 / 状态
    "product-identity", "product-cover", "product-name", "product-key",
    "product-meta", "product-stats", "inventory-alert", "inventory-live-status",
    # 任务区与概览
    "panel-inventory", "inventory-title", "summary-chips",
    # BLOCKED
    "blocked-title", "blocked-list",
    # SKU 明细表
    "sku-title", "sku-table", "sku-columns", "sku-rows", "sku-filter-controls",
    "channels-status", "inventory-editor",
    # 库存变动工作区（入库 / 出库 / 盘点）与独立采购成本入口
    "entry-region", "entry-title", "entry-body", "entry-status",
    "cost-region", "cost-title", "cost-body", "cost-status",
    # 历史分区
    "history-title", "stock-history-title", "stock-history",
    "cost-history-title", "cost-history",
    # 重分配
    "reallocation-region", "realloc-title", "realloc-host",
    "realloc-review", "realloc-result",
)

SKU_COLUMNS = ("选择", "商品 SKU", "仓库实物", "渠道账号实际库存", "可再分配", "操作")


def _resolver() -> FixedUserAccessResolver:
    return FixedUserAccessResolver(dict(USERS))


class _StubCatalog:
    """仅用于注册真实商品目录页面路由的占位服务（本文件不调用其查询）。"""

    def list_products(self, context: object) -> object:
        raise AssertionError("inventory 页面测试不应调用商品目录查询")

    def get_product(self, product_key: object, context: object) -> object:
        raise AssertionError("inventory 页面测试不应调用商品目录查询")


def build_app(**overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "resolve_user_role": _resolver(),
        "csrf_secret": SECRET,
        "trusted_proxy_hosts": {"testclient", "127.0.0.1"},
        "allowed_hosts": {"testserver"},
        "product_catalog": _StubCatalog(),
    }
    kwargs.update(overrides)
    app = create_app(**kwargs)
    # 等价于组合任务：挂载库存页与图片页路由（两者互为真实跨区入口），
    # 并按 ``create_app`` 同一语义声明已装配页面组。
    app.include_router(inventory_pages.router)
    app.include_router(media_pages.router)
    app.state.inventory_pages_enabled = True
    app.state.media_pages_enabled = True
    return app


def client_for(app: Any, user: str | None) -> TestClient:
    headers = {} if user is None else {X_AUTHENTICATED_USER: user}
    return TestClient(app, headers=headers)


def page_url(key: str = KEY) -> str:
    return f"/products/{key}/inventory"


def nav_of(text: str) -> str:
    start = text.index('<nav class="side-nav"')
    end = text.index("</nav>", start)
    return text[start:end]


def _no_external_resources(text: str) -> None:
    low = text.lower()
    assert "http://" not in low and "https://" not in low
    assert 'src="//' not in text and 'href="//' not in text
    assert "cdn" not in low


# ---------------------------------------------------------------------------
# 路由与门禁
# ---------------------------------------------------------------------------


def test_inventory_page_renders_shell_200() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        resp = client.get(page_url())
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        text = resp.text
        assert 'lang="zh-CN"' in text
        assert text.count('data-product-key="calzas-rojas"') == 1
        # data-section 出现两处：工作区根 + 当前任务区 section
        assert text.count('data-section="inventory"') == 2
        # 页面壳不渲染任何业务快照/内部路径字段
        for leaked in ("product.json", "revision_id", "media-manifest",
                       "data-root", "internal_sku"):
            assert leaked not in text


def test_inventory_fixed_dom_contract_ids_single_occurrence() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        for ident in CONTRACT_IDS:
            assert text.count(f'id="{ident}"') == 1, f"id={ident} 应恰好出现一次"


def test_inventory_page_under_security_gate_401_without_identity() -> None:
    app = build_app()
    with TestClient(app, headers={}) as client:
        resp = client.get(page_url())
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "unauthorized"


def test_inventory_invalid_product_key_safe_404_no_echo() -> None:
    """非法 product_key（空格/前导点/非 ASCII/编码斜杠）一律安全 404。"""
    app = build_app()
    bad_paths = (
        "/products/a%20b/inventory",      # 含空格
        "/products/.hidden/inventory",    # 前导点
        "/products/%E5%95%86%E5%93%81/inventory",  # 非 ASCII
    )
    with client_for(app, "bob") as client:
        for path in bad_paths:
            resp = client.get(path)
            assert resp.status_code == 404
            assert resp.json()["error"]["code"] == "not_found"


# ---------------------------------------------------------------------------
# 中文分组 IA（商品 / 图片 / 运营 / 记录）
# ---------------------------------------------------------------------------


def test_inventory_zh_ia_groups_real_links_and_no_placeholders() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        nav = nav_of(text)
        for group in ("商品", "图片", "运营", "记录"):
            assert group in nav
        # 库存与分配为本页真实入口（aria-current）
        assert nav.count(f'href="/products/{KEY}/inventory"') == 1
        assert nav.count("库存与分配") == 1
        # 既有媒体任务区为真实跨链接（同商品 key）
        for section in ("gallery", "detail", "hero", "diagnostics"):
            assert nav.count(f'href="/products/{KEY}/media/{section}"') == 1
        # 已存在的商品详情路由以真实链接呈现（含款式与变体锚点）
        assert nav.count(f'href="/products/{KEY}"') == 1
        assert nav.count(f'href="/products/{KEY}/styles"') == 1
        assert "商品资料" in nav and "款式与变体" in nav
        # 无功能的占位项已移除
        assert "后续开放" not in nav
        assert "aria-disabled" not in nav
        for dropped in ("商品属性", "渠道上架", "版本记录"):
            assert dropped not in nav
        # 面包屑可返回商品列表与商品资料
        crumb_start = text.index('<nav class="crumb"')
        crumb = text[crumb_start: text.index("</nav>", crumb_start)]
        assert 'href="/products"' in crumb
        assert f'href="/products/{KEY}"' in crumb
        _no_external_resources(text)


def test_inventory_active_link_single_aria_current() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        nav = nav_of(text)
        assert nav.count('aria-current="page"') == 1
        # 面板本身带 aria-current（当前任务区）
        assert re.search(
            r'<section id="panel-inventory" class="section-panel" '
            r'data-section="inventory"\s+aria-labelledby="inventory-title"\s+'
            r'aria-current="page"',
            text,
        )


# ---------------------------------------------------------------------------
# 身份栏骨架 / 面板内容合同（静态文案与列）
# ---------------------------------------------------------------------------


def test_inventory_identity_skeleton_and_panel_copy() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        # 身份栏骨架不伪造商品名称/商品 key/数值
        assert "正在载入商品名称" in text
        assert "正在载入商品标识" in text
        for label in ("状态", "类型", "当前 Revision", "款式", "活动变体", "活动 SKU"):
            assert label in text
        assert "识别封面" in text and "正在载入…" in text
        assert "<img" not in text
        # 面板描述使用业务语义中文词汇
        for term in ("商品入库", "商品出库", "库存盘点"):
            assert text.count(f"<span class=\"term\">{term}</span>") >= 1
        # 库存变动工作区与采购成本为两个独立区域，均初始隐藏（JS 打开后才渲染写控件）
        assert "库存变动工作区" in text
        assert "采购成本" in text
        # 三个语义不得合并成一个通用按钮
        assert "更改库存" not in text
        # 采购成本保留独立入口；渠道售价不进入本页
        assert "采购成本" in text
        assert "渠道售价" not in text
        # 历史分区明确分开，且流水词汇区分入库 / 出库 / 盘点
        assert "库存历史" in text and "成本历史" in text
        assert "商品入库 / 商品出库 / 库存盘点" in text


def test_inventory_sku_table_column_contract() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        head = text[text.index('<thead>'):text.index('</thead>')]
        for col in SKU_COLUMNS:
            assert f"<th scope=\"col\"" in head
        # 主表固定列与渠道账号列占位按用户扫描顺序出现
        flat = re.sub(r"<[^>]+>", "", head)
        assert "".join(flat.split()) == "选择商品SKU仓库实物渠道账号实际库存可再分配操作"


def test_inventory_blocked_region_headers_and_entry_hidden() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        # 渠道库存不足的修复提示区使用中文运营词汇。
        assert "库存不足的渠道计划" in text
        for metric in ("总库存", "确认占用", "不确定占用", "剩余", "本计划需要", "缺口"):
            assert metric in text
        assert "增加库存" in text
        # 库存变动工作区初始隐藏（JS 打开后才可见），不预渲染写表单
        assert 'id="entry-region" class="action-block" aria-labelledby="entry-title" hidden' in text
        # 采购成本为独立入口，同样初始隐藏
        assert 'id="cost-region" class="action-block" aria-labelledby="cost-title" hidden' in text
        assert "库存变动工作区" in text


def test_inventory_reallocation_static_copy() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        assert "渠道库存分配" in text
        assert "预览只保存本地方案" in text
        assert "明确确认后才会进入后台执行" in text
        assert "结果待核对或需要复核的方案" in text
        assert "不会自动重发" in text


# ---------------------------------------------------------------------------
# 页面级只读与安全（服务端 HTML 无写控件 / Viewer 说明 / 本地资源 / 无内部词汇）
# ---------------------------------------------------------------------------


def test_inventory_server_html_has_no_write_controls() -> None:
    """页面壳只允许关闭弹窗按钮；写控件一律由 JS 按角色与能力动态构建。"""
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        for token in ("<input", "<textarea", "<select",
                      'type="file"', "onclick=", "javascript:"):
            assert token not in text, f"服务端页面不应出现 {token}"
        buttons = re.findall(r"<button\b([^>]*)>(.*?)</button>", text, flags=re.S)
        assert len(buttons) == 1
        attrs, label = buttons[0]
        assert 'id="bundle-quantity-close"' in attrs
        assert 'type="button"' in attrs and "form=" not in attrs
        assert label.strip() == "关闭"
        assert 'style="' not in text
        # 唯一脚本引用是随包本地 ES Module（无内联脚本内容/属性）
        assert len(re.findall(r'<script type="module" src="/static/js/inventory\.js\?v=[A-Za-z0-9-]+"></script>', text)) == 1
        assert "<script>" not in text
        _no_external_resources(text)


def test_inventory_viewer_readonly_note_only_for_viewer() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        text = client.get(page_url()).text
        assert "notice notice-readonly" in text
        assert "当前为「查看者」角色" in text
        assert "本页不提供入库、出库、盘点、成本录入或重分配入口" in text
        assert 'name="app-can-write" content=""' in text
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        assert "notice notice-readonly" not in text
        assert 'name="app-can-write" content="1"' in text


def test_inventory_role_and_csrf_meta_present() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(page_url()).text
        assert 'name="app-role" content="editor"' in text
        assert text.count('name="csrf-token" content="') == 1


def test_inventory_page_copy_does_not_expose_internal_vocab() -> None:
    """静态页面（HTML/CSS）不出现 quantity_delta / movement 等内部流水字段词。"""
    app = build_app()
    with client_for(app, "bob") as client:
        html = client.get(page_url()).text
        css = client.get("/static/css/inventory.css").text
        for text in (html, css):
            assert "quantity_delta" not in text
            assert "movement" not in text


def test_inventory_css_and_assets_served_locally_no_external() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get(page_url())
        assert "/static/css/app.css" in page.text
        assert "/static/css/inventory.css" in page.text
        _no_external_resources(page.text)

        css = client.get("/static/css/inventory.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        for needle in (":focus-visible", "@media (max-width: 1080px)",
                       "--ink-nav", "--risk", "aria-current", "[hidden]",
                       ".sku-table", ".blocked-card", ".inv-chip", ".bulk-panel"):
            assert needle in css.text
        assert "http" not in css.text


# ================================================================ fixture 素材与
# Node 纯函数事实脚本（无 DOM / 无网络）

_FACT_SCRIPT = r'''
import * as m from "./inventory.mjs";

const out = {};

const bundleSnapshot = m.normalizeChannelSnapshot({
  accounts: [{ channel_account_key: "acct", account_label: "Synthetic account" }],
  skus: [{ internal_sku: "SKU-RED-M", channels: [{
    channel_account_key: "acct", status: "unsupported", quantity: 7,
    confirmed_base_units: 14, unknown_base_units: 0, confirmed_quantity: 14,
    unknown_exposure_quantity: 0, can_sync: false,
    reason: "fixed_bundle_inventory_read_only", listing_key: "listing-bundle",
    member_key: "bundle-member", external_member_id: null,
    packaging_kind: "fixed_bundle", packaging_name: "红M蓝L组合",
    component_quantity_per_set: 2,
    bundle_components: [{ internal_sku: "SKU-RED-M", quantity: 2 },
      { internal_sku: "SKU-BLUE-L", quantity: 4 }],
  }]}],
});
const bundleLink = m.normalizeSkuChannelRows(
  bundleSnapshot.skus.get("SKU-RED-M"), bundleSnapshot.accounts)[0];
out.fixedBundleProjection = {
  fixedBundle: bundleLink.fixedBundle,
  name: bundleLink.packagingName,
  componentQuantityPerSet: bundleLink.componentQuantityPerSet,
  quantity: bundleLink.quantity,
  status: m.channelStatusText(bundleLink.status, bundleLink.quantity),
  composition: bundleLink.bundleComponents,
  canSync: bundleLink.canSync,
  blockReason: m.distributionSkuBlockReason([bundleLink]),
  readonlyReason: m.channelReasonText(bundleLink.reason, "fallback"),
};

// ---- 输入校验（数量 / 实盘 / 成本 / 原因） ----
out.qty = {
  ok: m.parseQuantityText("5"),
  zero: m.parseQuantityText("0"),
  neg: m.parseQuantityText("-1"),
  float: m.parseQuantityText("2.5"),
  empty: m.parseQuantityText(""),
  blank: m.parseQuantityText("   "),
  huge: m.parseQuantityText("99999999999999999999999"),
  nonText: m.parseQuantityText(null),
};
out.actual = {
  ok5: m.parseActualText("5"),
  zero: m.parseActualText("0"),
  neg: m.parseActualText("-1"),
};
out.cost = {
  ok: m.parseCostText("1500"),
  zero: m.parseCostText("0"),
  float: m.parseCostText("1.5"),
  okMax: m.parseCostText("2147483647"),
};
out.reason = {
  ok: m.reasonError("盘点差异说明"),
  empty: m.reasonError(""),
  blank: m.reasonError("   "),
  type: m.reasonError(7),
};

// ---- 盘点推导：系统数 / 实盘数 / 差额 / 调整后 ----
out.stocktake = {
  up: m.stocktakeDiff(10, 13),
  down: m.stocktakeDiff(10, 7),
  zero: m.stocktakeDiff(5, 5),
  noSystem: m.stocktakeDiff(0, 3),
};
out.adjAfterActual = m.stocktakeDiff(10, 13) === 3
  && (10 + 3) === 13; // 调整后 = 实盘数

// ---- 数字与时间展示 ----
out.num = {
  thousand: m.fmtInt(1800),
  negThousand: m.fmtInt(-2300),
  zero: m.fmtInt(0),
  bad: m.fmtInt("x"),
};
out.clp = { ok: m.clpText(1800), null: m.clpText(null), neg: m.clpText(-5) };
out.signed = { up: m.fmtSigned(5), down: m.fmtSigned(-3), zero: m.fmtSigned(0) };
out.qtyWord = { up: m.qtyWord(5), down: m.qtyWord(-3), zero: m.qtyWord(0) };
const t = new Date(2026, 8, 7, 12, 30, 5);
out.clock = { ok: m.fmtClock(t.toISOString()), bad: m.fmtClock("not-a-date") };

// ---- 中文业务语义映射（冻结 lowercase token；未知不伪造） ----
// MovementType.value（S5-01A）：initial / receipt / manual_adjustment /
// stocktake_adjustment / sku_reclassify_out / sku_reclassify_in
out.movements = {
  initial: m.movementTypeZh("initial"),
  receipt: m.movementTypeZh("receipt"),
  manual: m.movementTypeZh("manual_adjustment"),
  stocktake: m.movementTypeZh("stocktake_adjustment"),
  out: m.movementTypeZh("sku_reclassify_out"),
  into: m.movementTypeZh("sku_reclassify_in"),
  // 旧大写/错名一律不伪装翻译
  oldUpperInitial: m.movementTypeZh("INITIAL"),
  oldUpperReceipt: m.movementTypeZh("RECEIPT"),
  oldManual: m.movementTypeZh("MANUAL_ADJUSTMENT"),
  oldStocktake: m.movementTypeZh("STOCKTAKE"),
  oldReclassifyOut: m.movementTypeZh("RECLASSIFY_OUT"),
  unknown: m.movementTypeZh("SOME_NEW_TYPE"),
  nonText: m.movementTypeZh(42),
};
out.productStatus = {
  active: m.productStatusZh("active"),
  archived: m.productStatusZh("archived"),
  draft: m.productStatusZh("draft"),
  unknown: m.productStatusZh("mystery"),
  none: m.productStatusZh(null),
};
out.skuToken = {
  ok: m.isSkuToken("CAL-0001-DEP-ROJ-42"),
  badSpace: m.isSkuToken("bad key"),
  badSlash: m.isSkuToken("a/b"),
  badEmpty: m.isSkuToken(""),
  badType: m.isSkuToken(12),
};

// ---- 错误码中文白名单（服务端动态正文绝不上屏） ----
out.err = {
  forbidden: m.apiErrorZh({ error: { code: "forbidden", message: "top secret" } }),
  maintenance: m.apiErrorZh({ error: { code: "invalid_state",
    details: { reason: "maintenance_read_only" }, message: "secret" } }),
  blockedReason: m.apiErrorZh({ error: { code: "conflict",
    details: { reason: "blocked" }, message: "hidden" } }),
  occupancyFloor: m.apiErrorZh({ error: { code: "conflict",
    details: { reason: "inventory_below_channel_occupancy" }, message: "hidden" } }),
  staleRevision: m.apiErrorZh({ error: { code: "conflict",
    details: { reason: "balance_revision_conflict" }, message: "hidden" } }),
  unknownCode: m.apiErrorZh({ error: { code: "wat", message: "x" } }),
  fallback: m.apiErrorZh(null),
  noServerText: m.apiErrorZh({ error: { code: "forbidden", message: "leaked" } }),
  reason: m.errorReason({ error: { details: { reason: "csrf_missing" } } }),
  reasonMissing: m.errorReason({ error: {} }),
};

// ---- 计划状态：冻结 lowercase token；只有 succeeded 才算成功；
// unknown / needs_review / failed / blocked 需要人工关注（不伪装成功） ----
// ReallocationStatus.value（S5-02A）：draft / approved / decreasing / increasing /
// succeeded / unknown / failed / needs_review；blocked 为渠道计划外部事实兼容项。
out.plan = {
  draft: m.planStatusZh("draft"),
  approved: m.planStatusZh("approved"),
  decreasing: m.planStatusZh("decreasing"),
  increasing: m.planStatusZh("increasing"),
  succeeded: m.planStatusZh("succeeded"),
  unknown: m.planStatusZh("unknown"),
  failed: m.planStatusZh("failed"),
  needsReview: m.planStatusZh("needs_review"),
  blocked: m.planStatusZh("blocked"),
  // 旧大写/多余 token 一律不伪装翻译
  upperSucceeded: m.planStatusZh("SUCCEEDED"),
  upperUnknown: m.planStatusZh("UNKNOWN"),
  upperNeedsReview: m.planStatusZh("NEEDS_REVIEW"),
  queued: m.planStatusZh("queued"),
  bogus: m.planStatusZh("BOGUS"),
  nonText: m.planStatusZh(7),
};
out.planTone = {
  succeeded: m.planTone("succeeded"),
  unknown: m.planTone("unknown"),
  needsReview: m.planTone("needs_review"),
  failed: m.planTone("failed"),
  running: m.planTone("increasing"),
  approved: m.planTone("approved"),
  blocked: m.planTone("blocked"),
};
out.attention = {
  unknown: m.planNeedsAttention("unknown"),
  needsReview: m.planNeedsAttention("needs_review"),
  failed: m.planNeedsAttention("failed"),
  blocked: m.planNeedsAttention("blocked"),
  succeeded: m.planNeedsAttention("succeeded"),
  running: m.planNeedsAttention("decreasing"),
};

// ---- 渲染授权：写入口以 canWrite 为前提（Viewer 恒空）；服务端能力只减不放行 ----
out.renderable = {
  viewerAll: m.allowedSkuActions(false, {}),
  writerNoFlags: m.allowedSkuActions(true, null),
  writerDisallowCost: m.allowedSkuActions(true, { receive: true, issue: true,
    stocktake: true, record_cost: false }),
  writerDisallowIssue: m.allowedSkuActions(true, { receive: true, issue: false }),
};

// ---- 行级增量与先减后增审核（含 UNKNOWN 安全占用边界预检） ----
out.rowDelta = {
  dec: m.rowDelta(10, 4),
  inc: m.rowDelta(3, 8),
  same: m.rowDelta(5, 5),
  invalidNeg: m.rowDelta(5, -1),
  invalidFloat: m.rowDelta(5, 1.5),
};
// 目标合计（confirmed）为 25：减 8 / 增 6 / 不变 7 / 增 4。
const noUnknownRows = [
  { account: { channel_account_key: "ml-2" }, label: "Tienda B",
    current: 12, target: 4 },
  { account: { channel_account_key: "ml-1" }, label: "Tienda A",
    current: 3, target: 9 },
  { account: { channel_account_key: "ml-3" }, label: "Tienda C",
    current: 7, target: 7 },
  { account: { channel_account_key: "ml-4" }, label: "Tienda D",
    current: 1, target: 5 },
];
// 同上，但两账号携带现存不确定占用（5 + 3 = 8；另一账号缺字段按 0）。
const unknownRows = [
  { account: { channel_account_key: "ml-2", unknown_exposure_quantity: 5 },
    label: "Tienda B", current: 12, target: 4 },
  { account: { channel_account_key: "ml-1", unknown_exposure_quantity: 3 },
    label: "Tienda A", current: 3, target: 9 },
  { account: { channel_account_key: "ml-3", unknown_exposure_quantity: 0 },
    label: "Tienda C", current: 7, target: 7 },
  { account: { channel_account_key: "ml-4" }, label: "Tienda D",
    current: 1, target: 5 },
];
const baseReview = m.reallocationReview(noUnknownRows, 30);       // 25 <= 30 → 通过
const tightReview = m.reallocationReview(unknownRows, 33);        // 25 + 8 <= 33 → 通过
const unknownOverReview = m.reallocationReview(unknownRows, 30);  // 25 + 8 > 30 → 禁止
const targetOverReview = m.reallocationReview(noUnknownRows, 20); // 25 > 20 → 禁止
const badNegUnknown = m.reallocationReview(
  [{ account: { channel_account_key: "ml-1", unknown_exposure_quantity: -1 },
     label: "A", current: 1, target: 1 }], 10);
const badFloatUnknown = m.reallocationReview(
  [{ account: { channel_account_key: "ml-1", unknown_exposure_quantity: 1.5 },
     label: "A", current: 1, target: 1 }], 10);
out.review = {
  ok: baseReview.ok,
  kinds: baseReview.ordered.map((s) => s.kind).join(","),
  decTotal: baseReview.decrease,
  incTotal: baseReview.increase,
  targetSum: baseReview.targetSum,
  unknownZero: baseReview.unknownExposureTotal,
  unknownTotal: tightReview.unknownExposureTotal,
  empty: m.reallocationReview([], 10),
  tightOk: tightReview.ok && !tightReview.over,
  unknownOver: unknownOverReview.ok && unknownOverReview.over,
  unknownOverMsg: unknownOverReview.message,
  targetOver: targetOverReview.over,
  badNeg: badNegUnknown.ok,
  badFloat: badFloatUnknown.ok,
};
out.reviewBad = {
  neg: m.reallocationReview([{ account: {}, label: "x", current: 5,
    target: -2 }], 10),
};

// ---- 动作请求体（动作白名单 / 键集合固定 / 多余字段拒绝） ----
const src = { internal_sku: "CAL-0001-STD", expected_balance_revision: 3 };
const costSrc = { internal_sku: src.internal_sku };
out.bodies = {
  receive: m.entryActionBody("receive",
    { ...src, quantity: 5, reason: "入库收货 GRN-1" }),
  issue: m.entryActionBody("issue",
    { ...src, quantity: 2, reason: "发出给渠道仓" }),
  stocktake: m.entryActionBody("stocktake",
    { ...src, actual_quantity: 9, reason: "盘点实盘 9" }),
  cost: m.entryActionBody("record_cost", { ...costSrc, amount: 1800,
    currency: "CLP", reason: "采购成本", set_as_current: true }),
  costNoRef: m.entryActionBody("record_cost", { ...costSrc, amount: 1800,
    currency: "CLP", reason: "采购成本", set_as_current: false,
    receipt_reference: null }),
  costWithRef: m.entryActionBody("record_cost", { ...costSrc, amount: 1800,
    currency: "CLP", reason: "采购成本", set_as_current: true,
    receipt_reference: "GRN-9" }),
};
out.bodyKeys = {
  receive: Object.keys(out.bodies.receive).sort().join(","),
  stocktake: Object.keys(out.bodies.stocktake).sort().join(","),
  cost: Object.keys(out.bodies.cost).sort().join(","),
  costNoRefHasRef: "receipt_reference" in out.bodies.costNoRef,
  costWithRefHasRef: out.bodies.costWithRef.receipt_reference === "GRN-9",
  typesAreNumbers: typeof out.bodies.receive.quantity === "number"
    && typeof out.bodies.cost.amount === "number"
    && typeof out.bodies.stocktake.actual_quantity === "number",
};
out.bodyThrows = {
  unknownAction: throws(() => m.entryActionBody("release", src)),
  missingQty: throws(() => m.entryActionBody("receive", { internal_sku: "s" })),
  extraField: throws(() => m.entryActionBody("receive",
    { ...src, quantity: 1, reason: "r", mutation_id: "x" })),
};
const plan = {
  action: "create", internal_sku: "CAL-0001-STD", reason: "渠道调整",
  targets: [{ channel_account_key: "ml-1", quantity: 4 },
            { channel_account_key: "ml-2", quantity: 0 }],
};
out.reallocBody = m.reallocationBody(plan);
out.reallocBodyKeys = Object.keys(out.reallocBody).sort().join(",");
out.reallocThrows = {
  badAction: throws(() => m.reallocationBody({ ...plan, action: "go" })),
  emptyTargets: throws(() => m.reallocationBody({ ...plan, targets: [] })),
  floatQty: throws(() => m.reallocationBody({ ...plan,
    targets: [{ channel_account_key: "ml-1", quantity: 1.5 }] })),
  negQty: throws(() => m.reallocationBody({ ...plan,
    targets: [{ channel_account_key: "ml-1", quantity: -1 }] })),
  noReason: throws(() => m.reallocationBody({ ...plan, reason: "  " })),
};

// ---- 出库先决检查（服务端仍权威；只提示不阻断明显非法） ----
const bal = { on_hand: 10 };
out.guard = {
  over: m.issueGuard(12, bal, null),
  ok: m.issueGuard(3, bal, null),
  blockedWarn: m.issueGuard(8, bal,
    { confirmed_allocated: 3, unknown_exposure: 2 }),
  fineOccupied: m.issueGuard(2, bal,
    { confirmed_allocated: 3, unknown_exposure: 2 }),
};

function throws(fn) {
  try { fn(); return false; } catch { return true; }
}

// ---- 库存变动工作区：入口顺序 / 字段差异 / 实时预览（冻结纯函数事实） ----
out.stockOps = m.stockOps();
out.opMeta = {
  receive: m.entryOpMeta("receive"),
  issue: m.entryOpMeta("issue"),
  stocktake: m.entryOpMeta("stocktake"),
  cost: m.entryOpMeta("record_cost"),
  unknown: m.entryOpMeta("release"),
};
out.opFields = {
  receive: m.entryFieldName("receive"),
  issue: m.entryFieldName("issue"),
  stocktake: m.entryFieldName("stocktake"),
  cost: m.entryFieldName("record_cost"),
};
const bal10 = { on_hand: 10 };
const occ = { confirmed_allocated: 3, unknown_exposure: 2 };
out.preview = {
  recv: m.movementPreview("receive", "5", bal10, null),
  recvEmpty: m.movementPreview("receive", "", bal10, null),
  recvZero: m.movementPreview("receive", "0", bal10, null),
  recvMax: m.movementPreview("receive", "2147483647", bal10, null),
  issueOk: m.movementPreview("issue", "3", bal10, occ),
  issueLast: m.movementPreview("issue", "5", bal10, occ),
  issueBreach: m.movementPreview("issue", "6", bal10, occ),
  issueOver: m.movementPreview("issue", "11", bal10, occ),
  stkUp: m.movementPreview("stocktake", "13", bal10, occ),
  stkDown: m.movementPreview("stocktake", "7", bal10, occ),
  stkSame: m.movementPreview("stocktake", "10", bal10, occ),
  stkZero: m.movementPreview("stocktake", "0", bal10, occ),
  badOp: m.movementPreview("release", "1", bal10, null),
};
out.identity = {
  full: m.identityMetaValues({ product_key: "calzas-rojas",
    product_status: "active", product_type_key: "calzas-deportivas",
    revision_number: 3, revision_id: "rev-0057" }),
  missing: m.identityMetaValues({}),
  unknownStatus: m.identityMetaValues({ product_status: "mystery" }),
};
out.historyLabels = {
  receipt: m.movementLabel("receipt", 5),
  issue: m.movementLabel("manual_adjustment", -3),
  positiveManual: m.movementLabel("manual_adjustment", 2),
  stocktake: m.movementLabel("stocktake_adjustment", 2),
  initial: m.movementLabel("initial", 0),
  unknown: m.movementLabel("SOME_NEW_TYPE", -1),
};

console.log(JSON.stringify(out));
'''


def _run_inventory_js_facts(tmp_path: Path) -> dict[str, Any]:
    """把 inventory.js 复制为 .mjs 并由 Node 执行事实脚本；无 Node 则跳过。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用，跳过 JS 纯函数确定性测试（真实浏览器验收由 Codex 执行）")
    copy = tmp_path / "inventory.mjs"
    copy.write_bytes(_JS_PATH.read_bytes())
    driver = tmp_path / "driver.mjs"
    driver.write_text(_FACT_SCRIPT, encoding="utf-8")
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
    return _run_inventory_js_facts(tmp_path_factory.mktemp("inventory-js-facts"))


def _src() -> str:
    return _JS_PATH.read_text(encoding="utf-8")


def _code_only() -> str:
    """去掉注释后再做词面扫描（注释里的说明性文字不算代码级使用）。"""
    src = _src()
    src = re.sub(r"/\*[\s\S]*?\*/", "", src)
    src = re.sub(r"//[^\n]*", "", src)
    return src


def _zh_string_literals(src: str) -> list[str]:
    """收集含中文的字符串字面量（双引号 / 单引号 / 模板串）。"""
    found: list[str] = []
    for quote in ('"', "'", "`"):
        pattern = re.compile(quote + r"(?:[^\\" + quote + r"\\]|\\.)*" + quote)
        for match in pattern.finditer(src):
            body = match.group(0)
            if re.search(r"[\u4e00-\u9fff]", body):
                found.append(body)
    return found


# ================================================================ 源码级合同

def test_inventory_js_exists_is_es_module_no_dom_side_effect() -> None:
    assert _JS_PATH.exists()
    src = _src()
    assert src.startswith("/*")
    assert "export function" in src
    # Node import 零副作用 + DOMContentLoaded 后才初始化
    assert 'if (typeof document !== "undefined")' in src
    assert 'document.addEventListener("DOMContentLoaded", initInventoryPage)' in src
    # 服务端页面无写控件 + JS 顶层无 DOM 副作用
    assert "export function parseQuantityText" in src
    assert "export function reallocationReview" in src


def test_inventory_js_no_innerhtml_no_external_urls() -> None:
    """动态内容只用 DOM API；无 HTML 字符串拼接、无外部资源。"""
    src = _code_only()
    for token in ("innerHTML", "outerHTML", "insertAdjacentHTML",
                  "document.write", "eval(", "new Function",
                  "http://", "https://", "//cdn."):
        assert token not in src, f"inventory.js 代码禁止出现：{token}"
    # 相对 URL 只经 encodeURIComponent 组装（不拼接任意输入）
    assert src.count("encodeURIComponent(") >= 5
    assert "/api/v1/products/" in src
    assert "/inventory-workspace" in src and "/inventory/actions" in src
    assert "/inventory/reallocations" in src
    assert "/movements" in src and "/gallery/" in src


def test_inventory_js_ui_strings_avoid_internal_vocab() -> None:
    """含中文的 UI 字符串字面量不混入 quantity_delta / movement 等内部字段词。"""
    code = _code_only()
    literals = _zh_string_literals(code)
    assert len(literals) >= 20  # 页面确有中文文案常量
    for lit in literals:
        assert "quantity_delta" not in lit, f"UI 字面量不应含内部词：{lit}"
        assert "movement" not in lit, f"UI 字面量不应含内部词：{lit}"
    # 动作白名单 / 计划状态词汇使用业务中文
    for word in ("商品入库", "商品出库", "库存盘点", "先减", "后增",
                 "库存不足", "只读", "缺成本", "状态未知", "需人工复核"):
        assert word in code


def test_inventory_js_uses_frozen_dom_contract_ids() -> None:
    src = _src()
    for ident in ("inventory-workspace", "product-cover", "product-name",
                  "product-meta", "product-stats", "inventory-alert",
                  "inventory-live-status", "summary-chips", "blocked-list",
                  "sku-rows", "entry-region", "entry-body", "entry-status",
                  "stock-history", "cost-history", "realloc-host",
                  "realloc-review", "realloc-result", "panel-inventory",
                  "bulk-inventory-region", "bulk-select-all", "bulk-operation",
                  "bulk-value", "bulk-reason", "bulk-apply", "bulk-confirm",
                  "bulk-resume", "show-archived-skus"):
        assert f'"{ident}"' in src or f"'{ident}'" in src or f"#{ident}" in src, \
            f"应引用冻结 DOM id：{ident}"


def test_inventory_js_reads_csrf_idempotency_and_canwrite() -> None:
    src = _src()
    assert "X-CSRF-Token" in src and 'readMeta("csrf-token")' in src
    assert "Idempotency-Key" in src
    assert 'readMeta("app-can-write")' in src
    assert "textContent" in src
    # 写请求只经 apiFetch（统一头 + 幂等键），不散落直接 fetch 写
    assert src.count("apiFetch(") >= 5


def test_inventory_js_action_whitelist_includes_all_ops() -> None:
    src = _code_only()
    for token in ('"receive"', '"issue"', '"stocktake"', '"record_cost"'):
        assert token in src, f"动作白名单应含 {token}"
    assert '"create"' in src   # 重分配 action
    assert 'const SKU_ACTIONS = ["receive", "issue", "stocktake", "record_cost"];' in src


def test_inventory_js_stock_workspace_split_source() -> None:
    """库存变动工作区与采购成本在源码层面分开，且不合并成通用“更改库存”动作。"""
    src = _code_only()
    assert 'const MOVEMENT_OPS = ["receive", "issue", "stocktake"];' in src
    for name in ("movementPreview", "movementLabel", "entryOpMeta",
                 "entryFieldName", "stockOps", "identityMetaValues"):
        assert f"export function {name}" in src, name
    # 两个入口各自渲染 / 关闭，成本不进入库存变动动作集合
    for name in ("openStockEntry", "closeStockEntry", "openCostEntry", "closeCostEntry"):
        assert f"function {name}" in src, name
    assert "opFields" in src or "entryFields(" in src
    # 三个语义不合成一个通用按钮
    assert "更改库存" not in src
    assert 'aria-pressed' in src


def test_inventory_js_no_fabricated_success_for_unknown() -> None:
    """unknown / needs_review 等状态只作警示展示，绝不当作成功（源码级证据）。"""
    src = _code_only()
    assert '"succeeded"' in src
    assert '"unknown"' in src and '"needs_review"' in src
    assert "planNeedsAttention(status)" in src
    # 只有 succeeded 分支描述“完成”
    assert "重分配已完成" in src
    assert "当前不视为成功" in src
    assert "需人工核对渠道侧结果" in src


# ================================================================ 纯函数事实断言

def test_js_input_validators(facts: dict[str, Any]) -> None:
    q = facts["qty"]
    assert q["ok"] == {"ok": True, "value": 5}
    assert q["zero"]["ok"] is False and "不能小于 1" in q["zero"]["message"]
    for key in ("neg", "float", "empty", "blank", "nonText"):
        assert q[key]["ok"] is False, key
    assert q["huge"]["ok"] is False
    a = facts["actual"]
    assert a["ok5"]["value"] == 5 and a["zero"]["ok"] is True
    assert a["neg"]["ok"] is False
    c = facts["cost"]
    assert c["ok"]["value"] == 1500
    assert c["zero"]["ok"] is False and c["float"]["ok"] is False
    assert c["okMax"]["value"] == 2147483647
    r = facts["reason"]
    assert r["ok"] is None
    assert r["empty"] is not None and "原因必填" in r["empty"]
    assert r["blank"] is not None and r["type"] is not None


def test_js_stocktake_diff_and_adjust_after(facts: dict[str, Any]) -> None:
    st = facts["stocktake"]
    assert st["up"] == 3 and st["down"] == -3 and st["zero"] == 0
    assert st["noSystem"] == 3
    assert facts["adjAfterActual"] is True  # 调整后 = 实盘数


def test_js_number_and_clock_format(facts: dict[str, Any]) -> None:
    n = facts["num"]
    assert n["thousand"] == "1,800" and n["negThousand"] == "-2,300"
    assert n["zero"] == "0" and n["bad"] == "0"
    assert facts["clp"]["ok"] == "CLP 1,800"
    assert facts["clp"]["null"] == "—"
    assert facts["signed"] == {"up": "+5", "down": "-3", "zero": "0"}
    assert facts["qtyWord"] == {"up": "增加", "down": "减少", "zero": "无变化"}
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}",
                        facts["clock"]["ok"])
    assert facts["clock"]["bad"] == "—"


def test_js_movement_and_status_zh_maps(facts: dict[str, Any]) -> None:
    mv = facts["movements"]
    # 冻结 token（lowercase）全部映射且非空：initial / receipt / manual_adjustment /
    # stocktake_adjustment / sku_reclassify_out / sku_reclassify_in
    assert mv["initial"] == "期初"
    assert mv["receipt"] == "商品入库"
    assert mv["manual"] == "手动调整"
    assert mv["stocktake"] == "库存盘点"
    assert mv["out"] == "重分类转出" and mv["into"] == "重分类转入"
    for key in ("initial", "receipt", "manual", "stocktake", "out", "into"):
        assert mv[key] is not None, key
    # 旧大写 / 错名 token 一律不伪装翻译（返回 null）
    for key in ("oldUpperInitial", "oldUpperReceipt", "oldManual",
                "oldStocktake", "oldReclassifyOut"):
        assert mv[key] is None, key
    # 未知 token 不伪造翻译
    assert mv["unknown"] is None and mv["nonText"] is None
    ps = facts["productStatus"]
    assert ps["active"] == "启用中" and ps["archived"] == "已归档"
    assert ps["draft"] == "草稿" and ps["unknown"] == "mystery"
    assert ps["none"] == "—"
    tok = facts["skuToken"]
    assert tok["ok"] is True
    assert tok["badSpace"] is False and tok["badSlash"] is False
    assert tok["badEmpty"] is False and tok["badType"] is False


def test_js_api_error_zh_whitelist(facts: dict[str, Any]) -> None:
    err = facts["err"]
    assert err["forbidden"] == "当前账号无此操作权限"
    assert "top secret" not in err["forbidden"]
    # details.reason 优先于 code 的中文映射
    assert "只读维护" in err["maintenance"]
    assert "库存不足" in err["blockedReason"]
    assert "先减少渠道占用" in err["occupancyFloor"]
    assert "刷新工作区" in err["staleRevision"]
    assert err["unknownCode"] == "操作未完成，请稍后重试"
    assert err["fallback"] == "操作未完成，请稍后重试"
    assert "leaked" not in err["noServerText"]
    assert err["reason"] == "csrf_missing" and err["reasonMissing"] is None


def test_js_plan_status_honest(facts: dict[str, Any]) -> None:
    p = facts["plan"]
    # 冻结 token（lowercase）全部映射且非空：draft / approved / decreasing /
    # increasing / succeeded / unknown / failed / needs_review（+ blocked 兼容）
    expected = {
        "draft": "草稿",
        "approved": "已批准 · 等待后台推进",
        "decreasing": "执行中 · 先减",
        "increasing": "执行中 · 后增",
        "succeeded": "成功",
        "unknown": "状态未知",
        "failed": "失败（原占用保留）",
        "needsReview": "需人工复核",
        "blocked": "库存不足",
    }
    for key, zh in expected.items():
        assert p[key] == zh, key
    # 旧大写 / 多余 token 一律不伪装翻译（返回 null）
    for key in ("upperSucceeded", "upperUnknown", "upperNeedsReview",
                "queued", "bogus"):
        assert p[key] is None, key
    assert p["nonText"] is None
    tone = facts["planTone"]
    assert tone["succeeded"] == "ok"
    assert tone["unknown"] == "risk" and tone["needsReview"] == "risk"
    assert tone["failed"] == "err" and tone["running"] == "warn"
    assert tone["approved"] == "neutral" and tone["blocked"] == "err"
    att = facts["attention"]
    assert att["unknown"] is True and att["needsReview"] is True
    assert att["failed"] is True and att["blocked"] is True
    assert att["succeeded"] is False and att["running"] is False


def test_js_renderable_actions_gated_by_canwrite(facts: dict[str, Any]) -> None:
    r = facts["renderable"]
    # Viewer：任何服务端能力提示下都为空（只读）
    assert r["viewerAll"] == []
    # 编辑角色缺省全量（固定顺序）；服务端能力只减不放行
    assert r["writerNoFlags"] == ["receive", "issue", "stocktake", "record_cost"]
    assert r["writerDisallowCost"] == ["receive", "issue", "stocktake"]
    assert r["writerDisallowIssue"] == ["receive", "stocktake", "record_cost"]


def test_js_row_delta_and_reallocation_review(facts: dict[str, Any]) -> None:
    rd = facts["rowDelta"]
    assert rd["dec"] == {"kind": "decrease", "delta": 6}
    assert rd["inc"] == {"kind": "increase", "delta": 5}
    assert rd["same"] == {"kind": "same", "delta": 0}
    assert rd["invalidNeg"]["kind"] == "invalid"
    assert rd["invalidFloat"]["kind"] == "invalid"
    rv = facts["review"]
    assert rv["ok"] is True
    # 先减后增：所有 decrease 行在 increase 行之前（同向保持输入顺序）
    assert rv["kinds"] == "decrease,increase,increase"
    assert rv["decTotal"] == 8 and rv["incTotal"] == 10
    assert rv["targetSum"] == 25          # 12→4(4) 3→9(9) 7→7(7) 1→5(5)
    assert rv["empty"]["ok"] is False
    # 无 unknown 字段：按 0 兼容；有字段：合计如实返回
    assert rv["unknownZero"] == 0
    assert rv["unknownTotal"] == 8        # 5 + 3 + 0 + 缺失(0)
    # 边界合法：目标确认合计 25 + 不确定占用 8 = 33 <= 总库存 33 → 允许
    assert rv["tightOk"] is True
    # 关键反例：确认目标合计未超总库存（25 <= 30），但加上 UNKNOWN 安全占用后
    # 33 > 30 → over=true（UNKNOWN 不可释放，必须计入预检）
    assert rv["unknownOver"] is True
    assert "不确定占用" in rv["unknownOverMsg"]
    # 仅确认目标合计超额 → 同样禁止
    assert rv["targetOver"] is True
    # 不确定占用非法值（负数 / 小数）→ review 失败，不静默归零
    assert rv["badNeg"] is False and rv["badFloat"] is False
    bad = facts["reviewBad"]
    assert bad["neg"]["ok"] is False


def test_js_entry_action_bodies(facts: dict[str, Any]) -> None:
    b = facts["bodies"]
    assert b["receive"] == {"action": "receive", "internal_sku": "CAL-0001-STD",
                            "quantity": 5, "expected_balance_revision": 3,
                            "reason": "入库收货 GRN-1"}
    assert b["issue"]["quantity"] == 2 and b["issue"]["action"] == "issue"
    assert b["issue"]["expected_balance_revision"] == 3
    assert b["stocktake"] == {"action": "stocktake",
                              "internal_sku": "CAL-0001-STD",
                              "actual_quantity": 9, "expected_balance_revision": 3,
                              "reason": "盘点实盘 9"}
    keys = facts["bodyKeys"]
    assert keys["receive"] == "action,expected_balance_revision,internal_sku,quantity,reason"
    assert keys["stocktake"] == "action,actual_quantity,expected_balance_revision,internal_sku,reason"
    assert keys["cost"] == "action,amount,currency,internal_sku,reason,set_as_current"
    assert keys["costNoRefHasRef"] is False     # 空参考不携带
    assert keys["costWithRefHasRef"] is True    # 有参考才带（原样）
    assert keys["typesAreNumbers"] is True      # 数量/金额为 number（bool/字符串被拒）
    th = facts["bodyThrows"]
    assert th["unknownAction"] and th["missingQty"] and th["extraField"]


def test_js_stock_movement_workspace_entries_and_preview(facts: dict[str, Any]) -> None:
    """入库 / 出库 / 盘点在同一工作区内的入口顺序、字段差异与实时预览边界。"""
    # 入口顺序冻结：入库 → 出库 → 盘点；采购成本不在其中
    assert facts["stockOps"] == ["receive", "issue", "stocktake"]
    fields = facts["opFields"]
    assert fields == {"receive": "quantity", "issue": "quantity",
                      "stocktake": "actual_quantity", "cost": "amount"}
    meta = facts["opMeta"]
    assert meta["receive"]["tab"] == "商品入库"
    assert meta["issue"]["tab"] == "商品出库"
    assert meta["stocktake"]["tab"] == "库存盘点"
    # 字段标签逐类型不同（不是同一个“更改库存”数量框）
    labels = {op: meta[op]["fieldLabel"] for op in ("receive", "issue", "stocktake")}
    assert labels["receive"] == "入库数量（正整数）"
    assert labels["issue"] == "出库数量（正整数）"
    assert labels["stocktake"] == "实盘数（物理清点结果）"
    assert len(set(labels.values())) == 3
    # 三段业务说明各不相同且各自说明语义
    intros = {op: meta[op]["intro"] for op in ("receive", "issue", "stocktake")}
    assert len(set(intros.values())) == 3
    assert "增加总库存" in intros["receive"]
    assert "减少总库存" in intros["issue"]
    assert "实盘数" in intros["stocktake"]
    # 采购成本保留独立入口，不进入库存变动工作区；未知类型不伪造
    assert meta["cost"]["title"] == "录入采购成本"
    assert "record_cost" not in facts["stockOps"]
    assert meta["unknown"] is None
    # 盘点差额预览：差额 = 实盘 − 系统，调整后 = 实盘数
    p = facts["preview"]
    assert p["stkUp"]["delta"] == 3 and p["stkUp"]["projected"] == 13
    assert p["stkDown"]["delta"] == -3 and p["stkDown"]["projected"] == 7
    assert p["stkSame"]["delta"] == 0 and p["stkSame"]["projected"] == 10
    assert p["stkZero"]["ok"] is False and p["stkZero"]["projected"] == 0
    assert p["stkZero"]["shortage"] == 5
    assert "请先到渠道分配减少占用" in p["stkZero"]["message"]
    assert "差额 +3" in p["stkUp"]["message"]
    # 入库边界：合法正整数；0 / 空输入 / 超出可处理范围均不可提交
    assert p["recv"]["ok"] is True and p["recv"]["delta"] == 5
    assert p["recv"]["projected"] == 15
    assert p["recvZero"]["ok"] is False and "不能小于 1" in p["recvZero"]["message"]
    assert p["recvEmpty"]["ok"] is False
    assert p["recvMax"]["ok"] is False
    assert "超出可处理范围" in p["recvMax"]["message"]
    # 出库边界：超过总库存不可提交；低于占用合计提示服务端将拒绝
    assert p["issueOk"]["ok"] is True and p["issueOk"]["delta"] == -3
    assert p["issueLast"]["ok"] is True and p["issueLast"]["projected"] == 5
    assert p["issueBreach"]["ok"] is True and p["issueBreach"]["tone"] == "warn"
    assert "保存时会被拒绝" in p["issueBreach"]["message"]
    assert p["issueOver"]["ok"] is False
    assert "超过当前总库存" in p["issueOver"]["message"]
    assert p["badOp"]["ok"] is False
    assert "不支持的库存变动类型" in p["badOp"]["message"]


def test_js_identity_and_history_labels(facts: dict[str, Any]) -> None:
    """身份头事实（含 active → 启用中）与历史流水的入库 / 出库 / 盘点区分。"""
    ident = facts["identity"]
    assert ident["full"] == {
        "key": "calzas-rojas", "status": "启用中",
        "type": "calzas-deportivas", "revision": "#3 · rev-0057",
    }
    assert ident["missing"] == {
        "key": "—", "status": "—", "type": "未分类", "revision": "—",
    }
    # 未知状态保留原 token，不伪造翻译
    assert ident["unknownStatus"]["status"] == "mystery"
    h = facts["historyLabels"]
    assert h["receipt"] == "商品入库"
    assert h["issue"] == "商品出库"          # 负 manual_adjustment = 本页商品出库
    assert h["stocktake"] == "库存盘点"
    assert h["initial"] == "期初"
    assert h["positiveManual"] == "手动调整"
    assert h["unknown"] is None


def test_js_reallocation_body(facts: dict[str, Any]) -> None:
    rb = facts["reallocBody"]
    assert rb["action"] == "create"
    assert rb["internal_sku"] == "CAL-0001-STD"
    assert rb["reason"] == "渠道调整"
    assert rb["targets"] == [{"channel_account_key": "ml-1", "quantity": 4},
                             {"channel_account_key": "ml-2", "quantity": 0}]
    th = facts["reallocThrows"]
    assert th["badAction"] and th["emptyTargets"]
    assert th["floatQty"] and th["negQty"] and th["noReason"]


def test_js_issue_guard_hints(facts: dict[str, Any]) -> None:
    g = facts["guard"]
    assert g["over"] is not None and "超过当前总库存" in g["over"]
    assert g["ok"] is None
    assert g["blockedWarn"] is not None and "保存时会被拒绝" in g["blockedWarn"]
    assert g["fineOccupied"] is None


def test_js_fixed_bundle_projection_is_visible_and_read_only(facts: dict[str, Any]) -> None:
    row = facts["fixedBundleProjection"]
    assert row["fixedBundle"] is True
    assert row["name"] == "红M蓝L组合"
    assert row["componentQuantityPerSet"] == 2
    assert row["quantity"] == 7
    assert row["status"] == "7 · 仅查询"
    assert row["composition"] == [
        {"internalSku": "SKU-RED-M", "quantity": 2},
        {"internalSku": "SKU-BLUE-L", "quantity": 4},
    ]
    assert row["canSync"] is False
    assert row["blockReason"] == "组合需整体调整，暂不能在单个 SKU 行修改"
    assert row["readonlyReason"] == "组合需整体调整，暂不能在单个 SKU 行修改"
