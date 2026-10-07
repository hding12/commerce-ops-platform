"""S3-04D Intake 页面低层定向测试（页面包迁移 / 中文区块 / 安全头 / Viewer 只读）。

范围与边界：

- 只测试 ``commerce_ops.web.pages.intake`` 渲染层 + 随包静态资源，**不依赖 Intake
  API / Application Service / Repository**（它们由组合装配阶段注册与提供）。
- 由于 ``app.py`` 不允许修改，本测试在 ``create_app`` 之后**自行挂载** intake router
  （等价于后续组合任务的注册），并复用正式安全中间件与中文模板。
- 关键前端契约（session token / 最短边 OR 规则 / 非 review 写请求 expected_version /
  ReviewAction 参数映射 / error.details.reason / 逐文件结果按提交顺序关联）经
  ``intake.js`` 导出的**纯函数**做确定性测试：测试把该模块复制为临时 ``.mjs`` 并交给
  Node 运行（本机有 Node；无 Node 时跳过）。
- 测试在 TestClient（ASGI 进程内）+ Node 子进程上运行，不访问网络、不读取/写入正式运行态。
- 真实浏览器端交互验收留给 S3-04E；此处不做 DOM 行为测试。
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.api import IntakeApiServices, create_intake_router
from commerce_ops.web.pages import intake as intake_pages

_INT_AKE_JS = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "js" / "intake.js"
)

SECRET = "s3-04d-intake-pages-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "dana": Role.ADMIN,
}


def _resolver() -> FixedUserAccessResolver:
    return FixedUserAccessResolver(dict(USERS))


def build_app(**overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "resolve_user_role": _resolver(),
        "csrf_secret": SECRET,
        "trusted_proxy_hosts": {"testclient", "127.0.0.1"},
        "allowed_hosts": {"testserver"},
    }
    kwargs.update(overrides)
    app = create_app(**kwargs)
    # 等价于后续组合任务：显式注册 Intake 页面路由
    app.include_router(intake_pages.router)
    return app


def client_for(app: Any, user: str) -> TestClient:
    return TestClient(app, headers={X_AUTHENTICATED_USER: user})


def _no_external_resources(text: str) -> None:
    # 只断言不含任何网络 URL / 协议相对引用：所有脚本、样式、字体均随包本地提供。
    low = text.lower()
    assert "http://" not in low and "https://" not in low
    assert 'src="//' not in text and 'href="//' not in text


# ---------------------------------------------------------------------------
# 新建页（GET /intake）
# ---------------------------------------------------------------------------


def test_intake_new_page_zh_blocks_and_hints() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        resp = client.get("/intake")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        text = resp.text
        assert 'lang="zh-CN"' in text
        for item in ("新建商品入库", "描述商品", "选择商品所有变体的主图"):
            assert item in text
        assert text.count("（必填）") == 2
        assert "输入中文/西语产品描述并选择商品所有变体的主图" in text
        assert "至少满足其一即可开始" not in text
        assert 'aria-required="true"' in text
        assert text.count('required aria-required="true"') == 2
        # 自然语言输入
        assert 'id="description"' in text
        # 图片多选 / 拖入 + 格式与最短边提示（“仅方图或竖图”规则文案）
        assert 'type="file"' in text and "multiple" in text
        assert "image/jpeg,image/png,image/webp" in text
        assert "JPEG / PNG / WebP" in text
        assert "最短边至少 800px" in text
        assert "仅采用方图或竖图" in text
        # 自然语言单独即可提交：提交按钮服务端初始禁用，由 JS 按输入/文件增删刷新
        assert 'id="submit-intake"' in text and 'id="submit-intake" class="button button-primary" type="submit" disabled' in text
        # 逐文件状态区域骨架（状态徽标由前端渲染；低层只验证容器存在）
        assert 'id="file-status-list"' in text
        assert "提交入库" in text
        # 页面 CSS / ES Module 本地资源
        assert "/static/css/intake.css" in text
        assert "/static/js/intake.js" in text
        _no_external_resources(text)


def test_intake_new_page_csrf_and_role_meta() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get("/intake")
        assert 'name="app-role" content="editor"' in page.text
        assert 'name="app-can-write" content="1"' in page.text
        # CSRF meta 已注入（编辑器写操作所需）
        assert 'name="csrf-token" content="' in page.text
        # 编辑器：自然语言 textarea 可编辑（无 readonly）
        assert 'id="description"' in page.text
        assert "readonly" not in page.text


def test_intake_new_page_description_readonly_for_viewer() -> None:
    """Viewer：自然语言 textarea 可见但 readonly/disabled（明确只读，页面零交互报错）。"""
    app = build_app()
    with client_for(app, "alice") as client:
        page = client.get("/intake")
        assert page.status_code == 200
        text = page.text
        assert 'id="description"' in text  # textarea 对 Viewer 仍可见
        assert "readonly" in text
        assert 'name="app-can-write" content=""' in text


def test_intake_new_page_viewer_readonly() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        page = client.get("/intake")
        assert page.status_code == 200
        text = page.text
        assert "只读查看" in text
        assert "查看者" in text
        # Viewer：不呈现上传控件与提交按钮（隐藏按钮不代表授权，服务端据此收敛 UI）
        assert 'id="file-input"' not in text
        assert "提交入库" not in text
        assert 'name="app-can-write" content=""' in text
        _no_external_resources(text)


# ---------------------------------------------------------------------------
# 四步工作台（GET /intake/{session_id}）
# ---------------------------------------------------------------------------


def test_intake_session_shell_zh_four_steps_and_ai_region() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get("/intake/abc-123-4567")
        assert page.status_code == 200
        text = page.text
        # 四步
        for step in ("输入资料", "商品结构", "商品内容", "检查并入库"):
            assert step in text
        # 会话标识以 data 属性透出（JS 用它调用 GET API），刷新后据此恢复
        assert 'data-session-id="abc-123-4567"' in text
        assert "会话载入失败" not in text  # 无数据时是"正在载入…"，非伪造成功
        assert "正在载入会话资料" in text
        # VLM 常驻区域：不显示虚假百分比 / 不自动重试
        assert "VLM 辅助生成" in text
        assert "生成审核稿" in text
        assert "取消生成" in text
        assert "不显示虚假" in text
        # 中文区块本地资源
        assert "/static/css/intake.css" in text
        assert "/static/js/intake.js" in text
        _no_external_resources(text)


def test_intake_session_page_viewer_readonly() -> None:
    app = build_app()
    with client_for(app, "alice") as client:
        page = client.get("/intake/abc-123-4567")
        assert page.status_code == 200
        text = page.text
        # 只读说明
        assert "只读查看" in text
        assert "无法上传、运行 VLM、编辑或入库" in text
        # VLM 动作区对只读角色隐藏（服务端收敛写控件）
        assert '<div id="ai-actions"' in text and "hidden" in text
        assert 'name="app-can-write" content=""' in text


def test_intake_session_page_editor_ai_actions_enabled() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get("/intake/abc-123-4567")
        text = page.text
        assert "只读查看" not in text
        assert 'name="app-can-write" content="1"' in text
        # VLM 区带商品类型选择（VLM start 需用户选择 product_type_key）
        assert 'id="ai-product-type"' in text
        assert 'id="ai-start"' in text
        assert 'id="ai-cancel"' in text


# ---------------------------------------------------------------------------
# 静态资源与基础导航
# ---------------------------------------------------------------------------


def test_static_intake_assets_served_locally() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        css = client.get("/static/css/intake.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        # 键盘焦点、非颜色状态；颜色非唯一信号
        assert ":focus-visible" in css.text
        assert "st-success" in css.text and "st-failed" in css.text
        assert "http" not in css.text

        # 中文字体栈定义于基础样式（随包内网，无外部字体/CDN）
        base_css = client.get("/static/css/app.css")
        assert "Noto Sans SC" in base_css.text
        assert "http" not in base_css.text

        js = client.get("/static/js/intake.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]
        _no_external_resources(js.text)
        # 冻结 API 相对路径存在于模块（与合同一致）
        for needle in (
            "/api/v1/intake/sessions",
            "/ai-runs",
            "/review/actions",
            "/validate",
            "/apply",
        ):
            assert needle in js.text


def test_intake_js_review_actions_only_whitelist() -> None:
    """JS 只引用 ReviewAction 白名单；不存在已删除动作（Codex 首轮修正）。"""
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    for action in (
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
    ):
        assert action in js
    for removed in (
        "update_description",
        "new_style",
        "new_variant",
        "move_style",
        "merge_styles",
        "assign_main_media",
        "assign_detail_media",
        "set_product_type",
        "update_field",
        "refresh_validation",
    ):
        if removed == "assign_detail_media":
            assert '"assign_detail_media"' not in js, f"不应存在已删除动作：{removed}"
        else:
            assert removed not in js, f"不应存在已删除动作：{removed}"
    # 状态版本读 data.version（不读 expected_version）
    assert 'pick(session, "version"' in js
    # 非 review 写请求（VLM start/cancel、validate、apply）用导出纯函数构造，杜绝用
    # version 键直接拼装 body（D1 strict schema 会以 422 拒绝）
    for builder in (
        "aiStartBody",
        "aiCancelBody",
        "validateBody",
        "applyBody",
    ):
        assert f"export function {builder}" in js
    assert "JSON.stringify({ version: version()" not in js
    # 创建 multipart：文本字段名 description（不是 natural_language）+ 重复 files
    assert 'fd.set("description"' in js
    assert 'fd.append("files"' in js
    assert 'fd.set("natural_language"' not in js
    assert "rec.fileRef" not in js
    # GET 投影：media 是 {assets:[...]}（thumbnail_url/filename），不读 session.files
    assert '"media.assets"' in js or "pick(session, \"media.assets\"" in js
    assert "thumbnail_url" in js
    assert "session.files" not in js and "session.review" not in js and "{ review: data }" not in js
    # product_types 用 product_type_key/label_es；诊断读的是问题码而非正文
    assert "product_type_key" in js and "label_es" in js
    assert "category_catalog" in js
    assert "VLM 会先自动分类" in js
    assert "AUTO_CATEGORY_KEY" in js
    # 变体媒体编辑：详情图为空时必须给出素材库添加入口，
    # 素材库卡片也提供直接的详情图按钮，避免用户只能依赖隐藏菜单。
    assert 'id: "intake-unused-media"' in js
    assert "从素材库添加详情图" in js
    assert "添加详情图" in js
    # 现有会话中可以直接从本地选择并追加详情图（multipart API）。
    assert "从本地上传详情图" in js
    assert "上传中…" in js
    assert 'aria-busy' in js
    assert "mediaUpload" in js
    assert 'fd.append("files"' in js
    assert "it.message" not in js
    # 进入第 4 步不得自动 POST validate（只由「重新校验」按钮执行）
    assert "currentStep === 4 && proposalReady()" not in js


def test_intake_pages_render_under_security_gate_and_404_unknown_route() -> None:
    """intake 页面同样受安全中间件保护；无身份请求被拒。"""
    app = build_app()
    with TestClient(app, headers={}) as client:
        resp = client.get("/intake")
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "unauthorized"


# ---------------------------------------------------------------------------
# 冻结前端契约纯函数（Node 确定性测试；无 Node 时跳过）
# ---------------------------------------------------------------------------

_JS_FACT_SCRIPT = r'''
import * as m from "./intake.mjs";
function has(p, k) { return Object.prototype.hasOwnProperty.call(p, k); }
function R(a, args) { return m.reviewActionParams(a, args); }
function throws(fn) { try { fn(); return false; } catch { return true; } }
const out = {
  opaqueOk: ["abc123", "A1._-9", "run_01.x"].every(m.isOpaqueToken),
  opaqueBad: ["", "-lead", "1".repeat(129), "/abs", "a b", "x$y", "../x"].every((x) => !m.isOpaqueToken(x)),
  shortOr: [
    [799, 900, true], [900, 799, true], [800, 800, false], [1200, 900, false],
  ].map(([w, h, want]) => m.shortEdgeTooSmall(w, h) === want),
  submit: [
    [true, 0, 0, 0, false],
    [false, 1, 0, 0, false],
    [true, 1, 0, 0, true],
    [true, 1, 1, 0, false],
    [true, 2, 0, 1, false],
    [true, 2, 0, 0, true],
  ].map(([t, c, pending, invalid, want]) => m.canEnableSubmit(t, c, pending, invalid) === want),
  imageGate: {
    square: m.imageValidationIssues({ mimeType: "image/jpeg", decoded: true, width: 800, height: 800 }),
    portrait: m.imageValidationIssues({ mimeType: "image/png", decoded: true, width: 800, height: 1200 }),
    landscape: m.imageValidationIssues({ mimeType: "image/webp", decoded: true, width: 1200, height: 800 }),
    shortEdge: m.imageValidationIssues({ mimeType: "image/jpeg", decoded: true, width: 799, height: 1200 }),
    badFormat: m.imageValidationIssues({ mimeType: "image/gif", decoded: true, width: 800, height: 800 }),
    decodeFailed: m.imageValidationIssues({ mimeType: "image/jpeg", decoded: false, width: null, height: null }),
    multiple: m.imageValidationIssues({ mimeType: "image/jpeg", decoded: true, width: 700, height: 600 }),
  },
  imageBatch: {
    valid: m.allImagesValid([{ status: "passed", issues: [] }, { status: "passed", issues: [] }]),
    empty: m.allImagesValid([]),
    pending: m.allImagesValid([{ issues: [], status: "validating" }]),
    invalid: m.allImagesValid([{ issues: ["dimensions_too_small"] }]),
  },
  createStyle: R("create_style", { name_es: "Ropa" }),
  createStyleNoId: !has(R("create_style", { name_es: "Ropa" }), "style_id"),
  createVariant: R("create_variant", { style_id: "s1", review_name: "Talla M" }),
  createVariantNoNewId: !has(R("create_variant", { style_id: "s1", review_name: "x" }), "variant_id"),
  splitParams: R("split_variant", { variant_id: "v1", new_review_name: "n" }),
  splitNoNewId: !has(R("split_variant", { variant_id: "v1", new_review_name: "n" }), "new_variant_id"),
  switchParams: R("switch_product_type", { product_type_key: "apparel", adapter_version: "9" }),
  switchNoAdapter: !has(R("switch_product_type", { product_type_key: "apparel", adapter_version: "9" }), "adapter_version"),
  renameVariant: R("rename_variant", { variant_id: "v1", review_name: "Nuevo" }),
  moveVariant: R("move_variant", { variant_id: "v1", to_style_id: "s2" }),
  mergeVariants: R("merge_variants", { target_variant_id: "t1", source_variant_id: "s1" }),
  assignMedia: R("assign_media", { variant_id: "v1", media_id: "m1", role: "hero" }),
  assignDetailBatch: R("assign_detail_media_batch", { media_id: "m1", variant_ids: ["v1", "v2", "v1"] }),
  assignDetailBatchBad: throws(() => R("assign_detail_media_batch", { media_id: "m1", variant_ids: ["../v1"] })),
  unassignMediaDetail: R("unassign_media", { variant_id: "v1", media_id: "m1", role: "detail" }),
  reorderMedia: R("reorder_media", { variant_id: "v1", media_id: "m1", role: "hero", position: 2 }),
  reorderUnused: R("reorder_unused_media", { media_id: "m1", position: 0 }),
  mediaRejectsBadRole: throws(() => R("assign_media", { variant_id: "v1", media_id: "m1", role: "unused" })),
  editFieldVariant: R("edit_field", {
    field_key: "k", original_value_json: JSON.stringify({ es: "Ropa" }), value: "Camisa",
    scope: "variant", variant_id: "v1" }),
  editFieldProduct: R("edit_field", {
    field_key: "k", original_value_json: JSON.stringify({ es: "Ropa" }), value: "Camisa", scope: "product" }),
  body: m.reviewRequestBody(7, "delete_variant", { variant_id: "v1" }),
  fieldAutoRepairBody: m.reviewRequestBody(8, "auto_repair_fields", {}),
  fieldResolveBody: m.reviewRequestBody(9, "resolve_field", {
    source_scope: "variant", source_variant_id: "v1", source_field_key: "material",
    action: "map", target_scope: "style", target_style_id: "s1", target_field_key: "material",
  }),
  fieldActionsRecognized: m.isReviewAction("auto_repair_fields") && m.isReviewAction("resolve_field"),
  fieldAutoParams: m.reviewActionParams("auto_repair_fields", { forged: "ignored" }),
  fieldResolveMapParams: m.reviewActionParams("resolve_field", {
    source_scope: "variant", source_style_id: "s1", source_variant_id: "v1", source_field_key: "material",
    action: "map", target_scope: "variant", target_style_id: "s1", target_variant_id: "v2", target_field_key: "material",
  }),
  fieldResolveNoteParams: m.reviewActionParams("resolve_field", {
    source_scope: "product", source_field_key: "material", action: "note",
    target_scope: "variant", target_variant_id: "forged", target_field_key: "forged",
  }),
  fieldResolveDeferParams: m.reviewActionParams("resolve_field", {
    source_scope: "variant", source_style_id: "s1", source_variant_id: "v1",
    source_field_key: "appearance_texture", action: "defer",
  }),
  fieldAllowedActions: m.allowedFieldRepairActions({
    allowed_actions: ["map", "defer", "unknown", "defer", null],
  }),
  fieldAllowedActionsFailClosed: [
    m.allowedFieldRepairActions({}),
    m.allowedFieldRepairActions({ allowed_actions: "defer" }),
    m.allowedFieldRepairActions(null),
  ],
  fieldResolveRejectsMissingTarget: throws(() => m.reviewActionParams("resolve_field", {
    source_scope: "variant", source_variant_id: "v1", source_field_key: "material", action: "map",
  })),
  fieldResolveRejectsBadAction: throws(() => m.reviewActionParams("resolve_field", {
    source_scope: "product", source_field_key: "material", action: "random",
  })),
  aiStart: m.aiStartBody(3, "apparel"),
  aiStartHasExpected: has(m.aiStartBody(3, "apparel"), "expected_version"),
  aiStartNoVersionKey: !has(m.aiStartBody(3, "apparel"), "version"),
  aiCancel: m.aiCancelBody(9),
  aiCancelNoVersionKey: !has(m.aiCancelBody(9), "version"),
  validateReq: m.validateBody(4),
  applyReq: m.applyBody(5, true),
  applyReqKeys: (() => { const b = m.applyBody(5, false); return has(b, "expected_version") && b.warnings_confirmed === false && !has(b, "version"); })(),
  autoCategoryKey: m.AUTO_CATEGORY_KEY,
  appliedProduct: m.appliedProductUrl("calza-deportiva"),
  appliedProductBad: m.appliedProductUrl("../bad"),
  channelPlan: m.channelPlanUrl("calza-deportiva"),
  channelPlanBad: m.channelPlanUrl("bad key"),
  safeTextCode: m.safeErrorText({ error: { code: "forbidden", message: "SECRET body /etc/passwd" } }),
  safeTextMaintenance: m.safeErrorText({ error: { code: "forbidden", details: { reason: "maintenance_read_only" } } }),
  safeTextUnknown: m.safeErrorText({ error: { code: "weird", message: "leak-text" } }),
  safeTextMediaField: m.safeErrorText({ error: { code: "validation_failed", details: { fields: [
    { field: "styles[0].variants[0].media", code: "media_insufficient_details", message: "SECRET path" },
  ] } } }),
  safeTextUnknownField: m.safeErrorText({ error: { code: "validation_failed", details: { fields: [
    { field: "/var/secret", code: "future_media_issue", message: "SECRET message" },
  ] } } }),
  applyValidation: [
    m.applyValidationDecision({ status: "review", projection: true, nextErrors: ["variant_missing_detail_media"] }),
    m.applyValidationDecision({ status: "review", projection: true, priorWarnings: [], nextWarnings: ["new_warning"] }),
    m.applyValidationDecision({ status: "review", projection: false }),
    m.applyValidationDecision({ status: "applying", projection: false }),
    m.applyValidationDecision({ status: "review", projection: true, priorWarnings: ["same_warning"], nextWarnings: ["same_warning"] }),
  ],
  reasonCsrf: m.reasonFromError({ error: { details: { reason: "csrf_missing" } } }),
  reasonMissing: m.reasonFromError({ error: { code: "forbidden" } }),
  issueZh: m.uploadIssueZh("dimensions_too_small"),
  issueZhUnknown: m.uploadIssueZh("zzz"),
  rejectedSummary: m.uploadRejectionSummary(
    [
      { file_ref: "file-1", issues: ["dimensions_too_small"] },
      { file_ref: "file-2", issues: ["format_unsupported", "orientation_invalid"] },
    ],
    [{ name: "small.jpg" }, { name: "wide.png" }],
  ),
  contentTypeOptions: m.productTypeOptions(
    [{ product_type_key: "leggings", label_es: "Calza" }],
    [
      { key: "alfombras", label_es: "ALFOMBRA LIMPIA PIE", adapter_available: false },
      { key: "leggings", label_es: "calza", adapter_available: true },
    ],
  ),
  aiZh: m.aiStatusZh("running"),
  aiFailureCredits: m.aiFailureMessage(["provider_http_402"]),
  aiFailureParams: m.aiFailureMessage(["provider_http_422"]),
  aiFailureRateLimit: m.aiFailureMessage(["proposal_mapping_failed", "provider_http_429"]),
  aiFailureUnknownStatus: m.aiFailureMessage(["provider_http_418"]),
  aiFailureGeneric: m.aiFailureMessage(["provider_transport_error"]),
  startableDraft: m.aiStartable("draft"),
  startableReview: m.aiStartable("review"),
  startableRegen: m.aiStartable("needs_regeneration"),
  startableRunning: m.aiStartable("ai_running"),
  startableApplied: m.aiStartable("applied"),
  editAllowedViewer: m.editAllowed(false, true),
  editAllowedEditorIdle: m.editAllowed(true, true),
  editAllowedEditorBusy: m.editAllowed(true, false),
  lockNoteViewerBusy: m.lockNoteVisible(false, false),
  lockNoteEditorBusy: m.lockNoteVisible(true, false),
  lockNoteEditorIdle: m.lockNoteVisible(true, true),
  fileRefIndex: ["file-1", "file-12", "file-0", "x1", "file-01", "", null].map((x) => [x, m.fileRefIndex(x)]),
  // product_types 公开面 [{product_type_key,label_es}]：value 用 key、文案用 label_es
  ptypeOptions: m.productTypeOptions([
    { product_type_key: "apparel", label_es: "Ropa" },
    { product_type_key: "shoes" },
    { product_type_key: "blank", label_es: "", adapter_version: "v9" },
  ]),
  // VLM 初始品类候选只读文案（label + machine token；无候选 → 空串）
  ptypeCandidateLabelKey: m.productTypeCandidateText("categoria_generica", "Categoría genérica"),
  ptypeCandidateKeyOnly: m.productTypeCandidateText("categoria_generica", null),
  ptypeCandidateBlankLabel: m.productTypeCandidateText("categoria_generica", "   "),
  ptypeCandidateTrim: m.productTypeCandidateText(" cat ", " Label "),
  ptypeCandidateEmpty: [
    m.productTypeCandidateText(null, "X"),
    m.productTypeCandidateText(undefined, "X"),
    m.productTypeCandidateText("", "X"),
    m.productTypeCandidateText("   ", "X"),
  ],
  categoryCandidateKnown: m.categoryCandidateText("alfombras", [
    { key: "alfombras", label_es: "ALFOMBRA LIMPIA PIE", label_zh: "地垫" },
  ]),
  categoryCandidateUnknown: m.categoryCandidateText("categoria_nueva", []),
  diagKnown: m.diagnosticsZh("variant_missing_hero_media"),
  currentMissingMedia: m.missingMediaStructureIssues({ structure_issues: [
    { code: "variant_missing_hero_media", style_id: "s1", variant_id: "v1" },
    { code: "variant_missing_detail_media", style_id: "s1", variant_id: "v1" },
    { code: "product_type_not_registered", style_id: "s1", variant_id: "v1" },
    { code: "variant_missing_hero_media", style_id: "s1", variant_id: "../bad" },
    { code: "variant_missing_hero_media", style_id: "s1", variant_id: "v1" },
  ] }),
  diagFallback: m.diagnosticsZh("some_unknown_code"),
  // 通用「待补适配器」：既有确定性校验码 product_type_not_registered → 中文提示
  diagAdapterMissing: m.diagnosticsZh("product_type_not_registered"),
  // 通用兼容类目缺失事实 warning（仅提醒补充，不阻断 Apply）
  diagGenericMissing: m.diagnosticsZh("generic_missing_facts"),
  // 创建响应「全部被拒」：只有 rejected（无 accepted/duplicates）才留在上传页
  allRejectedOnly: m.allUploadsRejected({ accepted: [], duplicates: [], rejected: [{ file_ref: "file-1", issues: ["dimensions_too_small"] }], warnings: [] }),
  allRejectedPartial: m.allUploadsRejected({ accepted: [{ file_ref: "file-1", media_id: "m1" }], duplicates: [], rejected: [{ file_ref: "file-2", issues: ["decode_failed"] }], warnings: [] }),
  allRejectedDuplicateOnly: m.allUploadsRejected({ accepted: [], duplicates: [{ file_ref: "file-1", media_id: "m1" }], rejected: [], warnings: [] }),
  allRejectedTextOnly: m.allUploadsRejected({ accepted: [], duplicates: [], rejected: [], warnings: [] }),
  allRejectedMissing: m.allUploadsRejected({}),
  // accepted/rejected/duplicate 交错：按响应 file_ref 数字序号恢复原提交顺序
  interleaved: m.createOutcomeMap(["k0", "k1", "k2", "k3"], {
    accepted: [
      { file_ref: "file-2", media_id: "m2" },
      { file_ref: "file-1", media_id: "m1" },
    ],
    duplicates: [{ file_ref: "file-4", media_id: "m1" }],
    rejected: [{ file_ref: "file-3", issues: ["dimensions_too_small"] }],
    warnings: [{ left_media_id: "m1", right_media_id: "m9", distance: 1 }],
  }),
  // 重复文件名用例：文件名不参与匹配，仍按 file_ref 序号对应本地顺序
  dupNamesByRef: m.createOutcomeMap(["k0", "k1"], {
    accepted: [
      { file_ref: "file-1", media_id: "m1" },
      { file_ref: "file-2", media_id: "m2" },
    ],
    duplicates: [],
    rejected: [],
    warnings: [],
  }),
  displayEs: m.fieldDisplayText({ value_json: JSON.stringify({ es: "Ropa", en: "Clothes" }) }),
  editedJson: m.editFieldValueJson(JSON.stringify({ es: "Ropa" }), "Camisa"),
  badActionThrows: throws(() => R("new_style", {})),
  isActionOk: m.isReviewAction("edit_field"),
  isActionBad: m.isReviewAction("update_description"),
  // 颜色 / 尺码维度动作：严格载荷为 {variant_id, current}，current 为 {code,label_es} 或 null。
  dimActionColorOk: m.isReviewAction("edit_variant_color"),
  dimActionSizeOk: m.isReviewAction("edit_variant_size"),
  dimActionUnknown: m.isReviewAction("edit_variant_material"),
  dimColorSet: R("edit_variant_color", { variant_id: "va-1", current: { code: "azul", label_es: "Azul" } }),
  dimColorBody: (() => { const p = R("edit_variant_color", { variant_id: "va-1", current: { code: "azul", label_es: "Azul" } }); return m.reviewRequestBody(2, "edit_variant_color", p); })(),
  dimSizeClear: R("edit_variant_size", { variant_id: "va-1", current: null }),
  dimSizeClearKeys: (() => { const p = R("edit_variant_size", { variant_id: "va-1", current: null }); return has(p, "variant_id") && p.current === null; })(),
  dimCodeSpaceThrows: throws(() => R("edit_variant_color", { variant_id: "va-1", current: { code: "azul oscuro", label_es: "Azul oscuro" } })),
  dimCodeEmptyThrows: throws(() => R("edit_variant_color", { variant_id: "va-1", current: { code: "  ", label_es: "Azul" } })),
  dimNoLabelThrows: throws(() => R("edit_variant_color", { variant_id: "va-1", current: { code: "azul" } })),
  dimMissingCurrentThrows: throws(() => R("edit_variant_color", { variant_id: "va-1" })),
  dimCodeValid: m.dimensionCodeValid("azul-oscuro") && m.dimensionCodeValid("R400") && !m.dimensionCodeValid("azul oscuro") && !m.dimensionCodeValid("") && !m.dimensionCodeValid(" x") && !m.dimensionCodeValid(null),
  ctrlValueText: m.controlledValueText({ code: "black", label_es: "Negro" }),
  ctrlValueNull: m.controlledValueText(null),
  auditEdited: m.dimensionAuditText({ original_ai_value: { code: "black", label_es: "Negro" }, confidence: "low", evidence: [{ summary_zh: "主图可见该颜色。" }], warning_codes: ["w_dim_low_confidence"], manually_edited: true }),
  auditNotEdited: m.dimensionAuditText({ original_ai_value: null, evidence: [], confidence: null, warning_codes: [], manually_edited: false }),
  // 整维为 D1 合法 null（color:null / size:null）时的归一化与只读/Editor 初值
  asDimNull: m.asDimension(null),
  asDimArray: m.asDimension(["x", "y"]),
  asDimKeep: m.asDimension({ current: null, original_ai_value: { code: "s", label_es: "S" } }),
  dimCurNullWhole: m.dimensionCurrentText(null),
  dimCurNullCurrent: m.dimensionCurrentText({ current: null, original_ai_value: { code: "s", label_es: "S" } }),
  dimCurValue: m.dimensionCurrentText({ current: { code: "black", label_es: "Negro" } }),
  edNull: m.dimensionEditorDefaults(null),
  edCurrentNull: m.dimensionEditorDefaults({ current: null }),
  edValue: m.dimensionEditorDefaults({ current: { code: "azul", label_es: "Azul" } }),
  // 显式完整变体：color:null 与 size:null（整维 null）只读展示 + Editor 初值
  wholeNullVariant: (() => {
    const v = { variant_id: "va-1", review_name: "R", color: null, size: null };
    const cText = m.dimensionCurrentText(m.asDimension(v.color));
    const sText = m.dimensionCurrentText(m.asDimension(v.size));
    const cEd = m.dimensionEditorDefaults(m.asDimension(v.color));
    const sEd = m.dimensionEditorDefaults(m.asDimension(v.size));
    return { cText, sText, cEd, sEd };
  })(),
  // 对象存在但 current:null：展示仍为不适用，且保留 VLM 原建议来源（审计保留）
  currentNullObject: (() => {
    const v = {
      variant_id: "va-1", review_name: "R",
      color: { current: null, original_ai_value: { code: "black", label_es: "Negro" } },
    };
    const text = m.dimensionCurrentText(v.color);
    const ed = m.dimensionEditorDefaults(v.color);
    const audit = m.dimensionAuditText(v.color);
    return { text, ed, audit };
  })(),
};
console.log(JSON.stringify(out));
'''


def _run_intake_js_facts(tmp_path: Path) -> dict[str, Any]:
    """把 intake.js 复制为 .mjs 并由 Node 执行事实脚本；无 Node 则跳过。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用，跳过 JS 纯函数确定性测试（真实浏览器验收在 S3-04E）")
    copy = tmp_path / "intake.mjs"
    copy.write_bytes(_INT_AKE_JS.read_bytes())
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


def test_intake_js_session_token_rule(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    assert facts["opaqueOk"] is True
    assert facts["opaqueBad"] is True
    assert facts["safeTextMediaField"] == "详情图数量不足，请到商品结构补齐图片后再入库"
    assert facts["safeTextUnknownField"] == "存在校验未通过项，请先修正"
    assert "SECRET" not in facts["safeTextUnknownField"]
    assert facts["applyValidation"] == ["blocked", "blocked", "refresh", "continue", "continue"]


def test_intake_js_min_edge_or_rule(tmp_path: Path) -> None:
    """最短边规则为 width<800 OR height<800（任一短边不足即提示）。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["shortOr"] == [True, True, True, True]


def test_intake_js_submit_enable_rule(tmp_path: Path) -> None:
    """产品描述与图片均必填，且校验中/失败的图片均阻断整批提交。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["submit"] == [True, True, True, True, True, True]


def test_intake_js_image_gate_rules(tmp_path: Path) -> None:
    """客户端允许方图/竖图且最短边达到 800px，逐项返回稳定问题码。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["imageGate"] == {
        "square": [],
        "portrait": [],
        "landscape": ["orientation_invalid"],
        "shortEdge": ["dimensions_too_small"],
        "badFormat": ["format_unsupported"],
        "decodeFailed": ["decode_failed"],
        "multiple": ["dimensions_too_small", "orientation_invalid"],
    }


def test_intake_js_image_batch_gate_rules(tmp_path: Path) -> None:
    """任意选中图片未通过或仍在校验时，整批都不可提交。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["imageBatch"] == {
        "valid": True,
        "empty": False,
        "pending": False,
        "invalid": False,
    }


def test_intake_js_review_request_bodies(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    # 审核请求体统一 {expected_version, action, params}
    assert facts["body"] == {
        "expected_version": 7,
        "action": "delete_variant",
        "params": {"variant_id": "v1"},
    }


def test_intake_js_non_review_writes_use_expected_version(tmp_path: Path) -> None:
    """VLM start/cancel、validate、apply 一律用 expected_version（D1 strict schema）。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["aiStart"] == {"expected_version": 3, "product_type_key": "apparel"}
    assert facts["aiStartHasExpected"] is True
    assert facts["aiStartNoVersionKey"] is True
    assert facts["autoCategoryKey"] == "ai-unclassified"
    assert facts["aiCancel"] == {"expected_version": 9}
    assert facts["aiCancelNoVersionKey"] is True
    assert facts["validateReq"] == {"expected_version": 4}
    assert facts["applyReq"] == {"expected_version": 5, "warnings_confirmed": True}
    assert facts["applyReqKeys"] is True


def test_intake_js_channel_plan_is_optional(tmp_path: Path) -> None:
    """可选渠道入口带商品身份，非法身份不生成链接。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["channelPlan"] == "/channel/plans/new?product_key=calza-deportiva"
    assert facts["channelPlanBad"] == ""
    assert facts["appliedProduct"] == "/products/calza-deportiva"
    assert facts["appliedProductBad"] == ""


def test_intake_js_review_params_no_invented_ids(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    # 服务端注入新 id：前端不生成/发送 style_id/variant_id/new_variant_id
    assert facts["createStyle"] == {"name_es": "Ropa"}
    assert facts["createStyleNoId"] is True
    assert facts["createVariant"] == {"style_id": "s1", "review_name": "Talla M"}
    assert facts["createVariantNoNewId"] is True
    assert facts["splitParams"] == {"variant_id": "v1", "new_review_name": "n"}
    assert facts["splitNoNewId"] is True
    # switch_product_type 只发 product_type_key
    assert facts["switchParams"] == {"product_type_key": "apparel"}
    assert facts["switchNoAdapter"] is True


def test_intake_js_review_params_reference_existing_ids(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    assert facts["renameVariant"] == {"variant_id": "v1", "review_name": "Nuevo"}
    assert facts["moveVariant"] == {"variant_id": "v1", "to_style_id": "s2"}
    assert facts["mergeVariants"] == {"target_variant_id": "t1", "source_variant_id": "s1"}
    # 媒体绑定：variant_id + media_id + role(hero|detail)
    assert facts["assignMedia"] == {"variant_id": "v1", "media_id": "m1", "role": "hero"}
    assert facts["unassignMediaDetail"] == {"variant_id": "v1", "media_id": "m1", "role": "detail"}
    assert facts["reorderMedia"] == {"variant_id": "v1", "media_id": "m1", "role": "hero", "position": 2}
    assert facts["reorderUnused"] == {"media_id": "m1", "position": 0}
    assert facts["mediaRejectsBadRole"] is True
    assert facts["assignDetailBatch"] == {"media_id": "m1", "variant_ids": ["v1", "v2"]}
    assert facts["assignDetailBatchBad"] is True


def test_intake_missing_media_navigation_contract(tmp_path: Path) -> None:
    """当前服务端缺图诊断决定定位；批量详情图 payload 只含素材和变体身份。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["currentMissingMedia"] == [
        {"code": "variant_missing_hero_media", "style_id": "s1", "variant_id": "v1", "role": "hero"},
        {"code": "variant_missing_detail_media", "style_id": "s1", "variant_id": "v1", "role": "detail"},
    ]
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    template = _INT_AKE_JS.parents[2] / "templates" / "intake_session.html"
    css = _INT_AKE_JS.parents[1] / "css" / "intake.css"
    template_text = template.read_text(encoding="utf-8")
    css_text = css.read_text(encoding="utf-8")
    assert 'pick(session, "diagnostics"' in js
    assert 'id="structure-missing-count"' in template_text
    assert "jumpToMissingMedia(issue)" in js
    assert "data-role-target" in js and "data-media-role" in js
    assert "window.confirm(message)" in js
    assert "step.has-missing-media" in css_text
    assert ".variant-select.has-missing-media" in css_text
    assert ".missing-media-jump:focus-visible" in css_text


def test_intake_js_edit_field_bodies(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    variant = facts["editFieldVariant"]
    assert variant["scope"] == "variant"
    assert variant["variant_id"] == "v1"
    assert "style_id" not in variant
    assert variant["value_json"] == '{"es":"Camisa"}'
    product = facts["editFieldProduct"]
    assert product["scope"] == "product"
    assert "style_id" not in product and "variant_id" not in product
    assert product["value_json"] == '{"es":"Camisa"}'


def test_intake_js_error_reason_and_safe_text(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    # error.details.reason 读取（语义分流）
    assert facts["reasonCsrf"] == "csrf_missing"
    assert facts["reasonMissing"] is None
    # 用户可见文案只走中文白名单，不显示服务端动态正文
    assert facts["safeTextCode"] == "当前账号无此操作权限"
    assert "SECRET" not in facts["safeTextCode"]
    assert facts["safeTextMaintenance"] == "系统当前处于只读维护状态，请管理员启用写入后重试"
    assert facts["safeTextUnknown"] == "操作未完成，请稍后重试"


def test_intake_js_upload_issue_and_ai_zh_maps(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    assert facts["issueZh"] == "最短边不足 800px"
    assert "未通过入库门禁" in facts["issueZhUnknown"]
    assert facts["aiZh"] == "分析中"
    assert "HTTP 402" in facts["aiFailureCredits"] and "额度不足" in facts["aiFailureCredits"]
    assert "HTTP 422" in facts["aiFailureParams"] and "参数" in facts["aiFailureParams"]
    assert "HTTP 429" in facts["aiFailureRateLimit"] and "频繁" in facts["aiFailureRateLimit"]
    assert "HTTP 418" in facts["aiFailureUnknownStatus"]
    assert "模型服务连接失败" in facts["aiFailureGeneric"]


def test_intake_js_create_outcomes_by_file_ref_order(tmp_path: Path) -> None:
    """创建成功：按响应 file_ref 数字序号恢复原提交顺序（accepted/duplicate/rejected
    交错不破坏顺序），再对应本地 eligible 顺序；不按分组拼接、不按文件名。"""
    facts = _run_intake_js_facts(tmp_path)
    outcome = facts["interleaved"]
    # 本地提交顺序 file-1..file-4：k0=file-1(通过 m1，命中近似重复→警告)、k1=file-2(通过 m2)、
    # k2=file-3(拒绝)、k3=file-4(重复)
    assert outcome["k0"] == {"status": "warning", "media_id": "m1", "reason": "与相似图片接近，请注意核对"}
    assert outcome["k1"] == {"status": "passed", "media_id": "m2", "reason": ""}
    assert outcome["k2"]["status"] == "rejected"
    assert "最短边不足 800px" in outcome["k2"]["reason"]
    assert outcome["k3"] == {"status": "duplicate", "media_id": "m1", "reason": ""}


def test_intake_js_create_outcomes_duplicate_filenames_by_file_ref(tmp_path: Path) -> None:
    """重复文件名用例：同名文件不参与匹配，仍按响应 file_ref 序号对应本地顺序。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["dupNamesByRef"] == {
        "k0": {"status": "passed", "media_id": "m1", "reason": ""},
        "k1": {"status": "passed", "media_id": "m2", "reason": ""},
    }


def test_intake_js_ai_startable_and_product_types_shape(tmp_path: Path) -> None:
    """VLM 在 DRAFT/REVIEW/NEEDS_REGENERATION 可启动；product_types 是
    [{product_type_key,label_es}]（value=key，文案=label_es，忽略 adapter_version）。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["startableDraft"] is True
    assert facts["startableReview"] is True
    assert facts["startableRegen"] is True
    assert facts["startableRunning"] is False
    assert facts["startableApplied"] is False
    assert facts["ptypeOptions"] == [
        {"value": "apparel", "label": "Ropa"},
        {"value": "shoes", "label": "shoes"},
        {"value": "blank", "label": "blank"},
    ]


def test_intake_js_product_type_candidate_readonly_display(tmp_path: Path) -> None:
    """VLM 初始品类候选只读文案：label + machine token；无候选不渲染。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["ptypeCandidateLabelKey"] == "Categoría genérica (categoria_generica)"
    assert facts["ptypeCandidateKeyOnly"] == "categoria_generica"
    assert facts["ptypeCandidateBlankLabel"] == "categoria_generica"
    assert facts["ptypeCandidateTrim"] == "Label (cat)"
    assert facts["ptypeCandidateEmpty"] == ["", "", "", ""]
    assert facts["categoryCandidateKnown"] == "地垫 / ALFOMBRA LIMPIA PIE (alfombras)"
    assert facts["categoryCandidateUnknown"] == "categoria_nueva"
    assert facts["rejectedSummary"] == "small.jpg：最短边不足 800px；wide.png：格式不受支持（仅 JPEG / PNG / WebP）；仅采用方图或竖图"
    assert facts["contentTypeOptions"] == [
        {"value": "leggings", "label": "Calza"},
        {"value": "alfombras", "label": "ALFOMBRA LIMPIA PIE（待补适配器）"},
    ]


def test_intake_js_product_type_candidate_not_applyable_source() -> None:
    """源码断言：候选仅作只读展示，不进入 select 选项/可提交类型，也不当渠道 ID。"""
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    assert "export function productTypeCandidateText(" in js
    start = js.index("function renderContentPanel(")
    seg = js[start: js.index("function dimensionTags(", start)]
    # 只读行文案与渲染（对所有角色可见，位于 canWrite 分支之前）
    assert "VLM 识别品类（候选参考）：" in seg
    assert "productTypeCandidateText(\n      prop.product_type_candidate, prop.product_type_candidate_label_es)" in seg
    assert seg.index("VLM 初始品类候选") < seg.index("if (canWrite) {")
    # 候选不得进入 select 选项，也不得作为 switch_product_type 的可提交值
    assert 'ptypeSelect.append(el("option", { value: o.value, text: o.label }))' in seg
    apply_seg = seg[seg.index('const apply = el("button"'):]
    assert "product_type_candidate" not in apply_seg
    assert "ptypeSelect.value = currentType" in seg  # 仅正式 product_type_key 决定选中值


def test_intake_js_field_repair_actions_and_projection_ui(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    assert facts["fieldAutoRepairBody"] == {
        "expected_version": 8, "action": "auto_repair_fields", "params": {},
    }
    assert facts["fieldResolveBody"]["action"] == "resolve_field"
    assert facts["fieldResolveBody"]["params"]["target_field_key"] == "material"
    assert facts["fieldActionsRecognized"] is True
    assert facts["fieldAutoParams"] == {}
    assert facts["fieldResolveMapParams"] == {
        "source_scope": "variant", "source_style_id": "s1", "source_variant_id": "v1", "source_field_key": "material",
        "action": "map", "target_scope": "variant", "target_style_id": "s1", "target_variant_id": "v2", "target_field_key": "material",
    }
    assert facts["fieldResolveNoteParams"] == {
        "source_scope": "product", "source_field_key": "material", "action": "note",
    }
    assert facts["fieldResolveDeferParams"] == {
        "source_scope": "variant", "source_style_id": "s1", "source_variant_id": "v1",
        "source_field_key": "appearance_texture", "action": "defer",
    }
    assert facts["fieldAllowedActions"] == ["map", "defer"]
    assert facts["fieldAllowedActionsFailClosed"] == [[], [], []]
    assert facts["fieldResolveRejectsMissingTarget"] is True
    assert facts["fieldResolveRejectsBadAction"] is True
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    for text in (
        "需要整理的字段", "自动整理无歧义字段", "确认映射",
        "保留为审核备注", "忽略（保留原值）", "已执行整理记录",
        "稍后补充，继续入库", "待补充（原始信息已保留）",
        "data-business-disabled", "field_repair", "allowed_actions",
        "材料成分与外观纹理等不同事实", "关键 SKU 与必填项仍需完成",
        "还需处理${fieldRepair.issues.length}项字段问题", "定位字段整理面板",
        "可以入库，有${deferredFieldCount}项待补充。",
    ):
        assert text in js
    assert 'reviewAction("auto_repair_fields", {})' in js
    assert 'reviewAction("resolve_field", params)' in js
    assert 'deferButton.addEventListener("click", () => runAction("defer", null))' in js
    assert "target_field_key" in js
    assert "await runValidate();" in js
    assert "generic_upgrade" in js
    assert "请先选择一个合法目标后再确认映射。" in js


def test_intake_js_file_ref_index_and_diagnostics_zh(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    assert facts["fileRefIndex"] == [
        ["file-1", 1], ["file-12", 12], ["file-0", None], ["x1", None],
        ["file-01", None], ["", None], [None, None],
    ]
    # 诊断：稳定码映射 + 安全兜底（不读取诊断对象正文/message 字段）
    assert facts["diagKnown"] == "存在变体未分配主图"
    assert facts["diagFallback"] == "存在校验未通过项"


def test_intake_js_viewer_never_unlocked(tmp_path: Path) -> None:
    """只读角色永远不被前端解锁；锁定提示只在 canWrite 且 VLM 运行时显示。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["editAllowedViewer"] is False
    assert facts["editAllowedEditorIdle"] is True
    assert facts["editAllowedEditorBusy"] is False
    assert facts["lockNoteViewerBusy"] is False
    assert facts["lockNoteEditorBusy"] is True
    assert facts["lockNoteEditorIdle"] is False


def test_intake_js_viewer_safe_init_and_readonly_fields_sources() -> None:
    """源码断言：Viewer 安全初始化（不对 null 绑定）、toggleEditing 永不解锁只读、
    顶层建议值与 Product Type 对所有角色渲染（disabled 只读可见）。"""
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    # 1) 新建页：写入控件不齐（Viewer 模板不渲染）时安全返回
    assert "!dropzone || !input || !list || !submitBtn || !resetBtn" in js
    assert "if (!form || !alert) return;" in js
    # 2) 编辑锁：allowed = canWrite && enabled；只读永不解锁
    assert "const allowed = editAllowed(canWrite, enabled);" in js
    assert "applyEditPermission(n, allowed);" in js
    assert "lock.hidden = !lockNoteVisible(canWrite, enabled);" in js
    assert "export function editAllowed(" in js
    assert "export function lockNoteVisible(" in js
    # 3) 顶层三值与 Product Type 对所有角色渲染为 disabled（Viewer 只读可见）
    assert "disabled: !canWrite" in js
    assert "商品名称（name_es）" in js
    assert "商品 key 候选（product_key_candidate）" in js
    assert "初始主图版本名（initial_hero_version_name）" in js
    assert "仅 canWrite 渲染「应用类型」" in js
    assert "edit_product_key_candidate" in js and "edit_initial_hero_version_name" in js


def test_intake_js_all_uploads_rejected_decision(tmp_path: Path) -> None:
    """只有 rejected（无 accepted/duplicates）→ 留在上传页；部分通过/纯文本照常跳转。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["allRejectedOnly"] is True
    assert facts["allRejectedPartial"] is False
    assert facts["allRejectedDuplicateOnly"] is False
    assert facts["allRejectedTextOnly"] is False
    assert facts["allRejectedMissing"] is False


def test_intake_js_all_uploads_rejected_source_no_navigation() -> None:
    """源码断言：全拒时先显示原因并刷新提交按钮，不直接跳转会话。"""
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    assert "export function allUploadsRejected(" in js
    assert "if (allUploadsRejected(filesOut)) {" in js
    assert "所有图片都未通过入库门禁" in js
    # 全拒分支必须先于会话跳转，且分支内 return（不落到 window.location.assign）
    start = js.index("if (allUploadsRejected(filesOut)) {")
    branch = js[start: js.index("      if (isOpaqueToken(sessionId)) {", start)]
    assert "window.location.assign" not in branch
    assert "refreshBatchState();" in branch


def test_intake_js_diagnostics_product_type_not_registered(tmp_path: Path) -> None:
    """通用「待补适配器」展示：既有稳定码 product_type_not_registered 有中文文案且说明 Apply 被阻止（不新增品类）。"""
    facts = _run_intake_js_facts(tmp_path)
    text = facts["diagAdapterMissing"]
    assert "待补适配器" in text
    assert "Apply" in text
    assert text != facts["diagFallback"]


def test_intake_js_diagnostics_generic_missing_facts(tmp_path: Path) -> None:
    """通用兼容类目缺失事实 warning：有中文文案且说明**不**阻断入库。"""
    facts = _run_intake_js_facts(tmp_path)
    text = facts["diagGenericMissing"]
    assert text != facts["diagFallback"]
    assert "不阻断" in text
    assert "事实" in text


def test_intake_js_sku_preflight_diagnostic_names_and_applying_text(tmp_path: Path) -> None:
    """重复 SKU 诊断列出全部关联变体，并对 APPLYING 保留入库中的状态提示。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    (tmp_path / "intake.mjs").write_bytes(_INT_AKE_JS.read_bytes())
    driver = tmp_path / "sku-preflight.mjs"
    driver.write_text(
        """import assert from 'node:assert/strict';
import {skuPreflightIssueText, applyErrorText} from './intake.mjs';
const variants = [
  {variant_id: 'va-1', review_name: 'Rojo / M'},
  {variant_id: 'va-2', review_name: 'Rojo / L'},
];
const text = skuPreflightIssueText({variant_ids: ['va-1', 'va-2']}, variants);
assert(text.includes('Rojo / M'));
assert(text.includes('Rojo / L'));
assert(text.includes('「商品内容」确认真实颜色/尺码'));
assert(text.includes('「商品结构」人工合并'));
assert.equal(applyErrorText('applying', '服务错误'), '资料已保存，入库尚未完成；服务错误');
assert.equal(applyErrorText('review', '服务错误'), '服务错误');
""",
        encoding="utf-8",
    )
    result = subprocess.run([node, str(driver)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_intake_js_apply_error_rechecks_authoritative_session_source() -> None:
    """Apply 异常先只读确认服务端状态，不自动再次提交。"""
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    start = js.index('const data = await apiFetch(API.apply(sessionId)')
    catch = js.index('} catch (err) {', start)
    end = js.index('    });', catch)
    segment = js[catch:end]
    assert "const latest = await apiFetch(API.session(sessionId));" in segment
    assert "adopt(latest);" in segment
    assert "未能确认最新入库状态" in segment
    assert "apiFetch(API.apply(sessionId)" not in segment


def test_intake_js_recovery_link_and_safe_reason_mapping(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    (tmp_path / "intake.mjs").write_bytes(_INT_AKE_JS.read_bytes())
    driver = tmp_path / "recovery.mjs"
    driver.write_text(
        """import assert from 'node:assert/strict';
import {recoverySourceUrl, safeErrorText, applyEditPermission} from './intake.mjs';
assert.equal(recoverySourceUrl('source-0001'), '/intake/source-0001');
assert.equal(recoverySourceUrl('../source'), '');
assert.equal(safeErrorText({error: {code: 'invalid_state', details: {reason: 'formal_apply_side_effect_detected'}}}), '当前入库状态仍需恢复检查，暂不能创建返审会话');
assert.equal(safeErrorText({error: {code: 'conflict', details: {reason: 'mutation_not_needs_review'}}}), '当前失败入库仍待恢复检查，暂不能创建返审会话');

class FakeButton {
  constructor() { this.attrs = new Map(); this.disabled = false; }
  setAttribute(name, value) { this.attrs.set(name, String(value)); }
  getAttribute(name) { return this.attrs.has(name) ? this.attrs.get(name) : null; }
}
const button = new FakeButton();
button.setAttribute('data-business-disabled', '1');
applyEditPermission(button, true);
assert.equal(button.disabled, true, 'permission unlock must preserve business disabled');
button.setAttribute('data-business-disabled', '0');
applyEditPermission(button, true);
assert.equal(button.disabled, false, 'permission unlock may enable a business-allowed button');
applyEditPermission(button, false);
assert.equal(button.disabled, true, 'permission lock must disable the button');
""",
        encoding="utf-8",
    )
    result = subprocess.run([node, str(driver)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    assert 'text: "修正失败入库"' in js
    assert "API.recoveryReview(sessionId)" in js
    assert "查看原入库记录" in js


def test_intake_js_apply_button_blocks_error_diagnostics_source() -> None:
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    start = js.index("function blocked() {")
    segment = js[start: js.index("warnInput.addEventListener", start)]
    assert "errorCodes.length > 0" in segment
    assert 'setApplyDisabled(blocked());' in segment
    assert 'data-business-disabled' in segment
    assert 'applyBtn.disabled = false;' not in js


# ---------------------------------------------------------------------------
# 创建端点结构化计数日志（只记数量；不含文件名 / 正文 / 路径 / bytes / token）
# ---------------------------------------------------------------------------


class _FakeCreate:
    """最小 create 服务：记录命令并返回预置结果（不触 Repository / 文件）。"""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: list[Any] = []

    def create(self, command: Any) -> Any:
        self.calls.append(command)
        return self.result


def _create_result(*, accepted: int, rejected: int) -> Any:
    # 鸭子类型结果对象：只提供投影所需字段（不构造 Application DTO）。
    accepted_items = tuple(
        SimpleNamespace(
            file_ref=f"file-{index + 1}",
            fact=SimpleNamespace(
                media_id="m-0001", filename=f"ok-{index}.jpg",
                image_format="jpeg", width=800, height=800,
            ),
        )
        for index in range(accepted)
    )
    rejected_items = tuple(
        SimpleNamespace(file_ref=f"file-{accepted + index + 1}",
                        issues=(SimpleNamespace(value="decode_failed"),))
        for index in range(rejected)
    )
    return SimpleNamespace(
        session_id="session-fake",
        status=SimpleNamespace(value="created"),
        accepted=accepted_items,
        duplicates=(),
        rejected=rejected_items,
        warnings=(),
    )


def _build_create_app(create_service: Any) -> Any:
    bundle = IntakeApiServices(
        query=None,
        create=create_service,
        generation_start=None,
        # 构造默认进程内调度器只消费 generation_complete。
        generation_complete=SimpleNamespace(complete=lambda **kwargs: None),
        review=None,
        validation=None,
        submission=None,
        media=None,
        product_types=None,
    )
    app = build_app()
    app.include_router(create_intake_router(bundle))
    return app


def test_intake_api_create_logs_only_structural_counts(caplog: Any) -> None:
    """创建处理只记 accepted/duplicates/rejected/warnings 计数；不泄露文件名 / 正文 / 幂等键。"""
    secret_name = "llave-secreta-9f3a.jpg"
    secret_text = "texto-secreto-7b21"
    secret_idem = "idem-secreto-4c07"
    create = _FakeCreate(_create_result(accepted=1, rejected=1))
    app = _build_create_app(create)
    with caplog.at_level(logging.INFO, logger="commerce_ops.web.api.intake"):
        with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"}) as client:
            csrf = app.state.csrf.issue(actor="bob", host="testserver")
            resp = client.post(
                "/api/v1/intake/sessions",
                data={"description": secret_text},
                files=[("files", (secret_name, b"fake-image", "image/jpeg"))],
                headers={
                    X_CSRF_TOKEN: csrf,
                    X_IDEMPOTENCY_KEY: secret_idem,
                    "Origin": "http://testserver",
                },
            )
    assert resp.status_code == 200
    assert len(create.calls) == 1
    records = [record for record in caplog.records
               if record.name == "commerce_ops.web.api.intake"]
    messages = [record.getMessage() for record in records]
    assert any(
        "accepted=1" in message and "duplicates=0" in message
        and "rejected=1" in message and "warnings=0" in message
        for message in messages
    ), messages
    joined = "\n".join(messages)
    assert secret_name not in joined
    assert secret_text not in joined
    assert secret_idem not in joined
    assert "http" not in joined


def test_intake_js_field_value_editing_and_action_gate(tmp_path: Path) -> None:
    facts = _run_intake_js_facts(tmp_path)
    assert facts["displayEs"] == "Ropa"
    assert facts["editedJson"] == '{"es":"Camisa"}'
    assert facts["badActionThrows"] is True
    assert facts["isActionOk"] is True
    assert facts["isActionBad"] is False


# ---------------------------------------------------------------------------
# Variant 颜色 / 尺码维度（S3-04D）：请求体 / null 清空 / 审计来源 / 前端阻止 / Viewer 永不解锁
# ---------------------------------------------------------------------------


def test_intake_js_dimension_request_bodies(tmp_path: Path) -> None:
    """edit_variant_color/size 请求体严格为 expected_version + action + {variant_id,current}。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["dimActionColorOk"] is True
    assert facts["dimActionSizeOk"] is True
    assert facts["dimActionUnknown"] is False  # 非白名单动作被 isReviewAction 阻止
    # params 恰含 variant_id + current（current 为 {code,label_es}，无额外键）
    assert facts["dimColorSet"] == {
        "variant_id": "va-1",
        "current": {"code": "azul", "label_es": "Azul"},
    }
    assert facts["dimColorBody"] == {
        "expected_version": 2,
        "action": "edit_variant_color",
        "params": {"variant_id": "va-1", "current": {"code": "azul", "label_es": "Azul"}},
    }


def test_intake_js_dimension_null_clear_body(tmp_path: Path) -> None:
    """显式选择不适用 → current=null（清空该维度）；仍保留 variant_id。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["dimSizeClear"] == {"variant_id": "va-1", "current": None}
    assert facts["dimSizeClearKeys"] is True


def test_intake_js_dimension_frontend_input_gate(tmp_path: Path) -> None:
    """未知 / 非法输入前端阻止：code 含空格、空 code、空 label_es、缺 current 一律抛错。"""
    facts = _run_intake_js_facts(tmp_path)
    assert facts["dimCodeSpaceThrows"] is True
    assert facts["dimCodeEmptyThrows"] is True
    assert facts["dimNoLabelThrows"] is True
    assert facts["dimMissingCurrentThrows"] is True
    assert facts["dimCodeValid"] is True


def test_intake_js_dimension_display_and_audit_source(tmp_path: Path) -> None:
    """维度审计展示来源：VLM 原建议 / 依据 / 置信度 / 警告 / 已人工修改（纯函数只读投影码）。"""
    facts = _run_intake_js_facts(tmp_path)
    # 西语当前值为主（label_es + code）；null（不适用）无文本
    assert facts["ctrlValueText"] == "Negro (black)"
    assert facts["ctrlValueNull"] == ""
    edited = facts["auditEdited"]
    assert "VLM 原建议：Negro (black)" in edited
    assert "依据：主图可见该颜色。" in edited
    assert "置信度低" in edited
    assert "存在警告" in edited
    assert "已人工修改" in edited
    assert facts["auditNotEdited"] == ""


def test_intake_js_dimension_viewer_readonly_and_single_flight_sources() -> None:
    """源码断言：Viewer 永不解锁、审计来源对所有角色先于 Viewer return 渲染、单飞与安全错误。"""
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    # Viewer：审计/来源展示在 Viewer return 之前；绝不渲染编辑控件
    assert js.index("const source = dimensionAuditText(dim);") < js.index(
        "if (!canWrite) return box;",
        js.index("function dimensionRow("),
    )
    assert "if (!canWrite) return box; // Viewer：只读可见，绝不渲染编辑控件（永不解锁）" in js
    # 编辑控件仅在 canWrite 分支之后构造：code / label_es / 不适用 / 保存
    assert 'el("div", { class: "dim-fields" }' in js
    assert 'text: "保存修正"' in js
    assert "不适用（清空该维度为不适用，VLM 原建议保留为参考）" in js
    # code 不允许空格的中文输入说明
    assert "code（内部标识）不允许空格" in js
    # 单飞：一次用户确认只发一次动作；成功采纳完整投影保持当前步
    assert "if (busy) return;" in js
    assert "withRefresh(() => reviewAction(action, { variant_id: v.variant_id, current }))" in js
    # 严格载荷：current 为 {code,label_es} 或 null（清空）
    assert "return { variant_id: args.variant_id, current: null };" in js
    # 维度审计纯函数与受控值展示已导出（来源展示）
    for needle in (
        "export function dimensionCodeValid(",
        "export function controlledValueText(",
        "export function dimensionAuditText(",
    ):
        assert needle in js


def test_intake_js_dimension_null_dim_readonly_not_applicable(tmp_path: Path) -> None:
    """整维为 D1 合法 null（color:null / size:null）时：只读展示为不适用，不抛异常。"""
    facts = _run_intake_js_facts(tmp_path)
    # 归一化：仅接受非 null、非数组对象；整维 null / 数组 / 缺省 → 空对象
    assert facts["asDimNull"] == {}
    assert facts["asDimArray"] == {}
    assert facts["asDimKeep"] == {
        "current": None,
        "original_ai_value": {"code": "s", "label_es": "S"},
    }
    # 只读当前值文本：整维 null 或 current:null → 不适用；有值 → 西语为主
    assert facts["dimCurNullWhole"] == "不适用"
    assert facts["dimCurNullCurrent"] == "不适用"
    assert facts["dimCurValue"] == "Negro (black)"


def test_intake_js_dimension_null_dim_editor_defaults_no_throw(tmp_path: Path) -> None:
    """整维 null（color:null / size:null）下 Editor 编辑控件可正常构造初值，不抛异常。"""
    facts = _run_intake_js_facts(tmp_path)
    # Editor 初值在整维 null 与 current:null 下一致：视为不适用，code/label 置空
    assert facts["edNull"] == {"code": "", "labelEs": "", "notApplicable": True}
    assert facts["edCurrentNull"] == {"code": "", "labelEs": "", "notApplicable": True}
    assert facts["edValue"] == {"code": "azul", "labelEs": "Azul", "notApplicable": False}


def test_intake_js_dimension_null_dim_guard_source() -> None:
    """源码断言：dimensionRow 先用 asDimension 归一化整维 null，绝不对 null 取属性。"""
    js = _INT_AKE_JS.read_text(encoding="utf-8")
    for needle in (
        "export function asDimension(",
        "export function dimensionCurrentText(",
        "export function dimensionEditorDefaults(",
    ):
        assert needle in js
    # dimensionRow 在任何 .current 读取前先归一化整维（避免 color:null/size:null 抛 TypeError）
    row_start = js.index("function dimensionRow(")
    row_seg = js[row_start: js.index("function variantContentBlock", row_start)]
    # 显式要求 v[kind] 非 null、类型为 object 且非数组，否则用空对象
    assert 'rawDim !== null && typeof rawDim === "object" && !Array.isArray(rawDim)' in row_seg
    assert "const dim = " in row_seg
    assert "const cur = dim.current" not in row_seg
    # 只读展示用 dimensionCurrentText；Editor 初值用 dimensionEditorDefaults
    assert "dimensionCurrentText(dim)" in row_seg
    assert "const draft = dimensionEditorDefaults(dim);" in row_seg


def test_intake_js_dimension_whole_null_variant_not_applicable(tmp_path: Path) -> None:
    """完整变体 color:null / size:null（整维 null）：只读展示不适用、Editor 可构造。"""
    facts = _run_intake_js_facts(tmp_path)
    w = facts["wholeNullVariant"]
    assert w["cText"] == "不适用"
    assert w["sText"] == "不适用"
    assert w["cEd"] == {"code": "", "labelEs": "", "notApplicable": True}
    assert w["sEd"] == {"code": "", "labelEs": "", "notApplicable": True}


def test_intake_js_dimension_object_current_null_preserved(tmp_path: Path) -> None:
    """对象存在但 current:null：展示不适用，且保留 VLM 原建议来源（与整维 null 有区别）。"""
    facts = _run_intake_js_facts(tmp_path)
    c = facts["currentNullObject"]
    assert c["text"] == "不适用"
    assert c["ed"] == {"code": "", "labelEs": "", "notApplicable": True}
    # 审计来源仍保留 VLM 原建议（对象存在语义未被清空逻辑吞掉）
    assert "VLM 原建议：Negro (black)" in c["audit"]


def test_normalization_notices_and_safe_field_errors(tmp_path: Path):
    node=shutil.which('node')
    if not node: pytest.skip('Node unavailable')
    (tmp_path/'intake.mjs').write_bytes(_INT_AKE_JS.read_bytes())
    driver=tmp_path/'normalization.mjs'
    driver.write_text('''import assert from 'node:assert/strict';
import {aiFailureMessage,aiNormalizationMessage} from './intake.mjs';
const msg=aiFailureMessage(['invalid_type','field_error.invalid_type.styles.0.variants.2.review_name']);
assert(msg.includes('款式 · 第1项 · 变体 · 第3项 · 变体名称：类型不符合要求'));
assert(!aiFailureMessage(['field_error.invalid_type.secret_token']).includes('secret_token'));
assert(aiFailureMessage(['provider_http_429']).includes('HTTP 429'));
assert(aiFailureMessage(['invalid_type']).includes('字段类型错误'));
const notice=aiNormalizationMessage(['normalized_default','field_warning.normalized_default.initial_hero_version_name','field_warning.normalized_candidate.product_key_candidate','field_warning.normalized_optional_empty.product_type_confidence']);
assert(notice.includes('首版主图名称') && notice.includes('商品标识候选') && notice.includes('可选空字段'));
assert.equal(aiNormalizationMessage(['field_warning.normalized_default.secret_token']), '');
assert.equal(aiNormalizationMessage([]),'');
''')
    result=subprocess.run([node,str(driver)],capture_output=True,text=True)
    assert result.returncode==0,result.stderr


def test_manual_takeover_action_params_are_narrow(tmp_path: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    (tmp_path / "intake.mjs").write_bytes(_INT_AKE_JS.read_bytes())
    driver = tmp_path / "manual.mjs"
    driver.write_text("""import assert from 'node:assert/strict';
import {reviewActionParams,isReviewAction,aiFailureMessage,fieldDisplayText,editFieldValueJson} from './intake.mjs';
assert(isReviewAction('recover_proposal'));
assert(isReviewAction('create_manual_proposal'));
assert.deepEqual(reviewActionParams('recover_proposal',{raw_text:'must not send'}),{});
const args={name_es:'Blusa',product_key_candidate:'blusa',style_name:'Lisa',variant_name:'Azul',product_type_key:'blusas'};
assert.deepEqual(reviewActionParams('create_manual_proposal',{...args,adapter_version:'forged',style_id:'forged'}),args);
assert(aiFailureMessage(['invalid_type']).includes('继续人工填写'));
const field={state:'value',value:{locale:'es-CL',value:'Algodón'}};
assert.equal(fieldDisplayText({value_json:JSON.stringify(field)}),'Algodón');
assert.equal(fieldDisplayText({value_json:'{"state":"unset"}'}),'');
assert.equal(JSON.parse(editFieldValueJson(JSON.stringify(field),'Seda')).value.value,'Seda');
assert.deepEqual(JSON.parse(reviewActionParams('edit_field',{scope:'product',field_key:'material',manual_source:true,value:'Algodón'}).value_json),{manual_text:'Algodón'});
""")
    result = subprocess.run([node, str(driver)],capture_output=True,text=True)
    assert result.returncode == 0, result.stderr
