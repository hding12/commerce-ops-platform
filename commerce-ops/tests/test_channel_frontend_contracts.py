"""S6-05B 渠道页面壳 + channel.js 前端合同低层回归测试。

范围与边界：

- 只测试 ``commerce_ops.web.pages.channel`` 渲染层 + 随包静态资源与 ``channel.js``
  的**纯函数/源码合同**；不依赖渠道 API / Application Service / Repository（它们由
  S6-05A/05C 组合阶段注册并提供）。
- 由于 ``app.py`` 不允许本任务修改，本测试在 ``create_app`` 之后**自行挂载**
  channel 页面 router（等价于后续组合任务的注册），并复用正式安全中间件与中文模板。
- HTML 断言覆盖：中文 IA、固定 DOM 合同、四步向导固定标题与顺序、角色服务端
  gating（Viewer 无写控件与只读说明、Editor 无发布控件、Publisher/Admin 才渲染
  confirm）、meta 能力标记、Listing 详情「一次查询 / 观测时间 / 本次查询失败 /
  历史记录（不代表当前渠道状态）/ 无历史空态」文案、本地资源、无外部 URL。
- Node 驱动 channel.js 纯函数（无 Node 时跳过）：状态中文映射与回退、tone、角色
  动作集合（Viewer 只读 / UNKNOWN 只对账不重发 / BLOCKED 重新检查）、待处理派生、
  本地统计、CLP 正整数校验与格式化、写请求体只含用户决定字段（无内部 ID/价格推导/
  类目决定）、VLM 建议种类白名单、观测值中文标签、Job 状态行（含 FAILED/UNKNOWN
  解释）、SKU 选项派生。
- 源码级检查：不使用 innerHTML / 外链 / 顶层 DOM 副作用；错误只走白名单中文映射。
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
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import (
    X_AUTHENTICATED_USER,
    FixedUserAccessResolver,
    create_app,
)
from commerce_ops.web.pages import channel as channel_pages

SECRET = "s6-05b-channel-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "peter": Role.PUBLISHER,
    "dana": Role.ADMIN,
}

ACCOUNT_KEY = "ml-cuenta-01"
LISTING_KEY = "ML-100-abc"
PLAN_ID = "pln-0001"
PRODUCT_KEY = "calzas-rojas"

# 固定 DOM 合同（每个 id 在对应页面中最多出现一次）
OVERVIEW_IDS = ("channel-overview", "overview-status", "overview-refresh",
                "overview-alert", "overview-accounts")
ACCOUNT_IDS = ("channel-account", "account-identity", "account-name", "account-meta",
               "account-alert", "account-summary", "account-products", "account-tabs",
               "tab-pending", "tab-plans", "tab-listings", "tab-submissions", "tab-prices",
               "panel-pending", "pending-body", "panel-plans", "plans-body",
               "panel-listings", "listings-body", "panel-submissions", "submissions-body",
               "panel-prices", "prices-body", "prices-empty")
PRICE_EDITOR_IDS = ("price-editor-host", "price-amount-input", "price-save-btn")
LISTING_IDS = ("channel-listing", "listing-identity", "listing-title", "listing-status",
               "listing-mode", "listing-external", "listing-alert",
               "listing-description-state",
               "listing-query", "listing-query-loading", "listing-query-success",
               "listing-query-observed", "listing-snapshot", "listing-query-failure",
               "listing-query-failure-text", "listing-history", "listing-history-empty",
               "listing-query-retry", "listing-members-body", "listing-submissions")
PLAN_IDS = ("listing-plan", "plan-identity", "plan-status", "plan-alert", "plan-notice",
            "plan-wizard", "plan-step-1", "plan-step-2", "plan-step-3", "plan-step-4",
            "plan-account-select", "plan-product-select", "plan-mode-variations",
            "plan-product-preview",
            "plan-mode-per-sku", "plan-mode-note", "plan-members-body", "plan-hero-select",
            "category-search-input", "category-search-btn", "category-search-loading", "category-ai-suggest",
            "category-ai-recommend", "category-recommendation-loading", "category-recommendation-status",
            "category-recommendation-result",
            "category-candidates", "category-attributes", "plan-variation-block",
            "plan-title-input", "plan-description-input",
            "plan-step3-members", "plan-review", "plan-checks", "plan-job",
            "plan-job-status", "plan-job-refresh", "wizard-prev", "wizard-next")

# S7-01o2：第 4 步渠道图片准备区块固定 DOM 合同（准备按钮按角色条件渲染，不在其中）
PLAN_MEDIA_IDS = ("plan-media-block", "plan-media-status", "plan-media-loading",
                  "plan-media-hint", "plan-media-role-note")

_JS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "js" / "channel.js"
)
_CSS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "css" / "channel.css"
)
_SIZE_GUIDANCE_JS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "js" / "channel_size_guidance.js"
)
_CHANNEL_PROGRESS_JS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src" / "commerce_ops" / "web" / "static" / "js" / "channel_progress.js"
)


def _copy_channel_modules(tmp_path: Path) -> Path:
    """复制被测 ES modules，并把浏览器静态 URL 指向同目录真实模块副本。"""
    module = tmp_path / "channel.mjs"
    source = _JS_PATH.read_text(encoding="utf-8")
    source, replacements = re.subn(
        r'(["\'])/static/js/channel_size_guidance\.js(?:\?[^"\']*)?\1',
        '"./channel_size_guidance.mjs"',
        source,
    )
    assert replacements == 1, "channel.js 必须只引用一个尺码引导模块"
    source, progress_replacements = re.subn(
        r'(["\'])/static/js/channel_progress\.js(?:\?[^"\']*)?\1',
        '"./channel_progress.mjs"', source,
    )
    assert progress_replacements == 1, "channel.js 必须只引用一个发布进度模块"
    module.write_text(source, encoding="utf-8")
    (tmp_path / "channel_size_guidance.mjs").write_bytes(_SIZE_GUIDANCE_JS_PATH.read_bytes())
    (tmp_path / "channel_progress.mjs").write_bytes(_CHANNEL_PROGRESS_JS_PATH.read_bytes())
    return module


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
    # 等价于后续组合任务：显式注册渠道页面路由
    app.include_router(channel_pages.router)
    return app


def client_for(app: Any, user: str | None, *, follow_redirects: bool = True) -> TestClient:
    headers = {} if user is None else {X_AUTHENTICATED_USER: user}
    return TestClient(app, headers=headers, follow_redirects=follow_redirects)


def _no_external_resources(text: str) -> None:
    low = text.lower()
    assert "http://" not in low and "https://" not in low
    assert 'src="//' not in text and 'href="//' not in text
    assert "cdn" not in low


def _ids_count_once(text: str, ids: tuple[str, ...]) -> None:
    for ident in ids:
        assert text.count(f'id="{ident}"') == 1, f"id 应恰好出现一次：{ident}"


# ===========================================================================
# 路由与安全
# ===========================================================================

URLS = {
    "overview": "/channel",
    "account": f"/channel/accounts/{ACCOUNT_KEY}",
    "listing": f"/channel/listings/{ACCOUNT_KEY}/{LISTING_KEY}",
    "plan_new": "/channel/plans/new",
    "plan_resume": f"/channel/plans/{PLAN_ID}",
}


def test_channel_pages_render_for_all_roles() -> None:
    app = build_app()
    for user in ("alice", "bob", "peter", "dana"):
        with client_for(app, user) as client:
            for name, url in URLS.items():
                resp = client.get(url)
                assert resp.status_code == 200, (user, name)
                assert "text/html" in resp.headers["content-type"]
                assert 'lang="zh-CN"' in resp.text


def test_channel_pages_require_identity() -> None:
    app = build_app()
    with TestClient(app, headers={}) as client:
        for url in URLS.values():
            resp = client.get(url)
            assert resp.status_code == 401
            assert resp.json()["error"]["code"] == "unauthorized"


def test_channel_invalid_tokens_safe_404() -> None:
    """非法身份 token（空格/前导点/非 ASCII/编码斜杠）一律安全 404 且不回显输入。"""
    app = build_app()
    bad_paths = (
        f"/channel/accounts/a%20b",
        f"/channel/accounts/.hidden",
        f"/channel/accounts/%E5%95%86%E5%93%81",
        f"/channel/listings/a%2Fb/{LISTING_KEY}",
        f"/channel/listings/{ACCOUNT_KEY}/bad%20key",
        f"/channel/plans/%E8%AE%A1%E5%88%92",
        f"/channel/plans/a%2Fb",
    )
    with client_for(app, "bob") as client:
        for path in bad_paths:
            resp = client.get(path)
            assert resp.status_code == 404, path
            assert resp.json()["error"]["code"] == "not_found"


def test_plan_new_preselect_attrs_only_valid() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        good = client.get(
            "/channel/plans/new"
            f"?channel_account_key={ACCOUNT_KEY}&product_key={PRODUCT_KEY}"
            "&junk=should-be-ignored"
        )
        assert good.status_code == 200
        assert f'data-preselect-account="{ACCOUNT_KEY}"' in good.text
        assert f'data-preselect-product="{PRODUCT_KEY}"' in good.text
        assert "junk" not in good.text
        # 非法预选参数被静默丢弃
        bad = client.get("/channel/plans/new?channel_account_key=a%20b&product_key=%2Fetc")
        assert bad.status_code == 200
        assert 'data-preselect-account=""' in bad.text
        assert 'data-preselect-product=""' in bad.text


# ===========================================================================
# 固定 DOM 合同与中文 IA
# ===========================================================================


def test_channel_overview_dom_contract_and_legend() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(URLS["overview"]).text
        _ids_count_once(text, OVERVIEW_IDS)
        # 总览语义：本地账号状态 + 每账号一次轻量检查；明确不做逐 Listing 实时请求
        for needle in ("渠道运营", "不逐 Listing 请求渠道实时状态", "启用", "停用", "凭证异常"):
            assert needle in text
        assert "channel-overview" in text
        _no_external_resources(text)


def test_channel_account_dom_contract_and_tabs() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(URLS["account"]).text
        _ids_count_once(text, ACCOUNT_IDS)
        for label in ("待处理", "上架计划", "Listing", "提交与任务", "渠道售价"):
            assert label in text
        # 本页明确只展示本地数据
        assert "本页展示本地记录与本地统计" in text
        _no_external_resources(text)


def test_channel_listing_page_real_time_semantics_labels() -> None:
    """Listing 详情静态壳必须承载：一次查询 / 观测时间 / 失败 / 历史与空态语义。"""
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(URLS["listing"]).text
        _ids_count_once(text, LISTING_IDS)
        for needle in ("执行一次实时渠道查询", "观测时间", "本次查询失败",
                       "历史观测记录", "不代表当前渠道状态", "尚无任何历史观测记录",
                       "重新查询渠道状态", "禁止自动重发", "超时"):
            assert needle in text, needle
        # 状态说明：FAILED / UNKNOWN / BLOCKED / NEEDS_REVIEW 中文解释
        for needle in ("失败 FAILED", "未知 UNKNOWN", "阻断 BLOCKED", "需复核 NEEDS_REVIEW"):
            assert needle in text, needle
        _no_external_resources(text)


def test_channel_listing_description_step_state_is_visible() -> None:
    """描述独立写步骤：页面必须能显式展示「已创建、描述待补齐」（不显示全部成功）。"""
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(URLS["listing"]).text
        assert 'id="listing-description-state"' in text
    src = _src()
    assert "mercado.item-description.v1" in src
    assert "renderListingDescriptionState" in src
    assert "商品已创建" in src
    assert "描述待补齐" in src
    assert "描述补齐失败" in src
    assert "描述需人工复核" in src
    assert "外部 Item ID" in src
    # 按同来源最新步骤投影（旧 failed 不永久压制），且任务缺失也视为待补齐。
    assert "descriptionSourceOf" in src
    assert "latestDescriptionStep" in src
    assert "尚未创建描述补写步骤" in src


def test_channel_plan_progress_uses_single_snapshot_and_latest_job_attempt() -> None:
    """计划进度由本地 plan 快照恢复/轮询，历史 Job 不覆盖同提交的最新尝试。"""
    src = _src()
    assert "function latestProgressJob(jobs)" in src
    assert 'candidate.created_at' in src
    restore = src[src.index("function restorePlanProgress"):src.index("async function refreshPlanProgress")]
    assert "latestProgressJob(jobs)" in restore
    assert "rows.push({ job: latestProgressJob(jobs), submission: sub" in restore
    assert "refreshJobOnce({ delay: 4000 })" in restore
    polling = src[src.index("function refreshJobOnce"):src.index("function trackJob")]
    assert "refreshPlanProgress({ manual: false, focus: false })" in polling
    assert "CHANNEL_API.job(" not in polling
    assert "Promise.all" not in polling
    assert "showJobPanel(first.job" not in polling
    assert "if (focus) statusNode.focus" in src
    assert "if (subStatus === \"succeeded\") return \"succeeded\";" in src
    diagnostics = src[src.index('const diagnostics = el("details"'):src.index('if (diagnosticCount) card.append(diagnostics)')]
    assert 'text: "诊断详情"' in diagnostics
    assert 'button(`复制${label}`' in diagnostics
    for field in ("latest_attempt", "kind", "outcome", "started_at", "finished_at",
                  "http_status", "no_remote_side_effect", "error_code", "cause_codes"):
        assert field in diagnostics
    assert "attempt.details" not in diagnostics
    assert "Number.isInteger(attempt.http_status)" in diagnostics
    assert "const latestSendAttempt = sub.latest_send_attempt" in diagnostics
    assert "latestSendAttempt.http_status" in diagnostics
    assert 'const title = role === "description" ? "描述补写" : "发布";' in src
    assert '${title}：${line.text}' in src
    assert "描述补写（${descriptionTotal} 项）" in src
    assert "商品创建成功 · ${countBy.pending}" in src
    assert "商品创建成功不代表描述补写也已完成" in src
    confirm = src[src.index("async function runConfirm"):src.index("//: 确认成功后锁定向导导航")]
    assert "await refreshPlanProgress({ manual: true, focus: false })" in confirm
    assert "data.submissions" not in confirm
    assert "confirmedPlan.members[index]" not in confirm
    assert 'id="plan-job-description-summary"' in (Path(__file__).resolve().parents[1]
        / "src/commerce_ops/web/templates/listing_plan.html").read_text(encoding="utf-8")
    assert 'host.querySelectorAll("details.progress-diagnostics[open]")' in src
    assert 'diagnostics.open = jobTracker.detailsOpen.has(item.key)' in src
    assert 'submission?.recovery?.can_resubmit === true' in src
    assert 'submission?.recovery?.can_reconcile === true' in src
    assert 'submissionActionsFor(sub.status, caps, sub)' in src
    assert 'const latestSendAttempt = sub.latest_send_attempt' in src
    assert 'describeAttempt("最近 SEND", latestSendAttempt)' in src
    assert 'text: action.label' in src
    assert 'return { label: "处理失败", anchor: submissionAnchor }' in src
    assert 'return { label: "核对结果", anchor: submissionAnchor }' in src
    assert 'const detailRow = [item.publish, item.description]' in src
    assert 'find((row) => row && publishState(row) !== "succeeded")' in src


def test_channel_plan_progress_refresh_failure_preserves_snapshot_and_time() -> None:
    src = _src()
    start = src.index("async function refreshPlanProgress")
    end = src.index("function jobIsTerminal", start)
    refresh = src[start:end]
    failure = refresh[refresh.index("} catch {"):refresh.index("return false;", refresh.index("} catch {"))]
    assert "刷新失败；页面仍保留上次读取的发布结果" in failure
    assert "jobTracker.rows =" not in failure
    assert "jobTracker.lastUpdated =" not in failure
    assert "CHANNEL_API.plan(state.planId)" in refresh
    assert "CHANNEL_API.job(" not in refresh


def test_channel_plan_job_tracker_separates_product_and_description_outcomes(tmp_path: Path) -> None:
    module = _copy_channel_modules(tmp_path)
    driver = tmp_path / "description-status-contract.mjs"
    driver.write_text(r'''import * as m from './channel.mjs';
import assert from 'node:assert/strict';
const publish=(status, id='publish-1', extra={})=>({job:{job_id:`job-${id}`,submission_id:id,status},
  submission:{submission_id:id,operation:'publish',...extra}});
const desc=(status, id='publish-1.description', extra={})=>({job:{job_id:`job-${id}`,submission_id:id,status},
  submission:{submission_id:id,operation:'update',payload:{payload_schema_version:'mercado.item-description.v1'},
    listing_key:'listing-1',channel_account_key:'account-1',...extra}});
const make=(rows)=>rows.map(row=>({...row,role:m.trackedJobRole(row.submission)}));
let rows=make([publish('succeeded'),desc('failed','publish-1.description',{latest_attempt:{http_status:429,error_kind:'http_error'}})]);
assert.deepEqual(rows.map(r=>r.role),['publish','description']);
let summary=m.trackedJobSummary(rows);
assert.equal(summary.publish,'商品创建：1/1 成功，0 失败，0 阻断，0 未知，0 已取消，0 处理中');
assert.equal(summary.description,'描述补写：0/1 成功，1 失败，0 阻断，0 未知，0 已取消，0 处理中');
let line=m.trackedJobStatusLine(rows[1].job,rows[1].submission);
assert.match(line.text,/商品已创建/); assert.match(line.text,/描述补写失败/);
assert.match(line.help,/限流/); assert.match(line.help,/Listing 详情/); assert.doesNotMatch(line.text,/发布任务失败/);
rows=make([publish('succeeded'),desc('canceled','publish-1.description',{status:'blocked',blocked_reason:'仅合成门禁'})]);
line=m.trackedJobStatusLine(rows[1].job,rows[1].submission);
assert.match(line.text,/商品已创建/); assert.match(line.text,/描述待补齐/); assert.match(line.help,/尚未发送/);
rows=make([desc('unknown')]);
line=m.trackedJobStatusLine(rows[0].job,rows[0].submission);
assert.match(line.text,/结果未知/); assert.match(line.help,/只读对账/); assert.match(line.help,/不会重发/);
assert.deepEqual(m.trackedJobDetailAction(rows[0].job,rows[0].submission),
  {label:'核对结果',anchor:'listing-submission-publish-1.description'});
const ambiguousFailed={submission_id:'publish-ambiguous',status:'failed',operation:'publish',
  recovery:{can_reconcile:true,can_resubmit:false},latest_send_attempt:{kind:'send',http_status:500,
    started_at:'2026-10-17T01:00:00Z',finished_at:'2026-10-17T01:00:01Z',error_code:'remote_error'}};
assert.deepEqual(m.submissionActionsFor('failed',{canPublish:true,canSync:true},ambiguousFailed).map(a=>a.action),['reconcile']);
assert.deepEqual(m.trackedJobDetailAction({status:'failed'},ambiguousFailed),
  {label:'核对结果',anchor:'listing-submission-publish-ambiguous'});
assert.equal(m.trackedJobProgressState({job:{status:'failed'},submission:ambiguousFailed}),'unknown');
line=m.trackedJobStatusLine({status:'failed'},ambiguousFailed);
assert.equal(line.text,'发布结果待核对'); assert.equal(line.tone,'warn');
assert.doesNotMatch(line.text,/明确失败/);
const ambiguousDescription={...ambiguousFailed,operation:'update',payload:{payload_schema_version:'mercado.item-description.v1'}};
line=m.trackedJobStatusLine({status:'failed'},ambiguousDescription);
assert.equal(line.text,'描述结果待核对'); assert.equal(line.tone,'warn');
const retryableFailed={...ambiguousFailed,recovery:{can_reconcile:false,can_resubmit:true}};
assert.deepEqual(m.submissionActionsFor('failed',{canPublish:true,canSync:true},retryableFailed).map(a=>a.action),['resubmit']);
assert.deepEqual(m.submissionActionsFor('failed',{canPublish:false,canSync:true},retryableFailed),[]);
assert.deepEqual(m.trackedJobDetailAction({status:'canceled'},
  {submission_id:'publish-blocked',status:'blocked',operation:'publish'}),
  {label:'重新检查并执行',anchor:'listing-submission-publish-blocked'});
line=m.trackedJobStatusLine(publish('succeeded').job,
  {...publish('succeeded').submission,status:'needs_review',needs_review_reason:'合成待核对'});
assert.equal(line.tone,'warn'); assert.match(line.text,/待核对/); assert.match(line.help,/合成待核对/);
line=m.trackedJobStatusLine(publish('succeeded').job,
  {...publish('succeeded').submission,status:'reconciling'});
assert.equal(line.tone,'running'); assert.match(line.text,/只读核对/);
rows=make([publish('succeeded'),desc('failed','publish-1.description',{latest_attempt:{http_status:429,error_kind:'http_error'},created_at:'2026-10-15T01:00:00Z'}),
  desc('succeeded','publish-1.description.2',{created_at:'2026-10-16T01:00:00Z'})]);
summary=m.trackedJobSummary(rows);
assert.equal(summary.publish,'商品创建：1/1 成功，0 失败，0 阻断，0 未知，0 已取消，0 处理中');
assert.equal(summary.description,'描述补写：1/1 成功，0 失败，0 阻断，0 未知，0 已取消，0 处理中');
const latest=m.latestDescriptionStep([
  {submission_id:'publish-1.description',status:'failed',created_at:'2026-10-15T01:00:00Z'},
  {submission_id:'publish-1.description.2',status:'succeeded',created_at:'2026-10-15T02:00:00Z'},
]);
assert.equal(latest.status,'succeeded','new success clears the current failure state while history remains queryable');
const parent={submission_id:'publish-1',operation:'publish',status:'succeeded',listing_key:'listing-1',created_at:'2026-10-15'};
assert.equal(m.descriptionParentSubmissionOf([{submission:parent}],'listing-1'),parent);
assert.equal(m.descriptionParentSubmissionOf([{submission:parent}],'other-listing'),null);
assert.equal(m.CHANNEL_API.descriptionPreview('publish/1'),'/api/v1/channel/submissions/publish%2F1/description-preview');
assert.equal(m.CHANNEL_API.descriptionBackfill('publish/1'),'/api/v1/channel/submissions/publish%2F1/description-backfill');
assert.deepEqual(m.trackedJobDetailAction(rows[1].job,rows[1].submission),
  {label:'预览并补齐描述',anchor:'listing-description-state'});
assert.deepEqual(m.trackedJobDetailAction(rows[0].job,rows[0].submission),
  {label:'查看该项详情',anchor:''});
rows=make([publish('succeeded'),publish('failed','publish-2'),desc('failed','publish-1.description')]);
summary=m.trackedJobSummary(rows);
    assert.equal(summary.publish,'商品创建：1/2 成功，1 失败，0 阻断，0 未知，0 已取消，0 处理中');
    assert.equal(summary.description,'描述补写：0/1 成功，1 失败，0 阻断，0 未知，0 已取消，0 处理中');
console.log(JSON.stringify({publish:summary.publish,description:summary.description}));
''', encoding="utf-8")
    result = subprocess.run([shutil.which("node") or "node", str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_channel_listing_description_ui_has_no_implementation_terms() -> None:
    """描述展示文案不得暴露 endpoint / body / schema 等实现术语。"""
    src = _src()
    start = src.index("function renderListingDescriptionState")
    end = src.index("function renderListingPlanInfo", start)
    body = src[start:end]
    visible_literals = re.findall(r'text:\s*"([^"]*)"', body)
    for token in ("plain_text", "POST /items", "/items/", "schema", "payload"):
        assert all(token not in literal for literal in visible_literals), token
    assert "描述由独立步骤补写" in body


def test_channel_listing_description_recovery_is_previewed_and_role_gated() -> None:
    src = _src()
    start = src.index("function renderListingDescriptionState")
    end = src.index("function renderListingPlanInfo", start)
    body = src[start:end]
    assert 'button(backfill && backfill.loading ? "正在读取待补描述…" : "预览并补齐描述"' in body
    assert 'button(backfill.loading ? "正在提交…" : "确认补齐描述"' in body
    assert "descriptionParentSubmissionOf" in body
    assert "unknown" in body and "只读对账" in body
    assert 'canPublish: caps.canPublish' in src
    assert 'expected_description_sha256: preview.description_sha256' in src
    assert "不会再次创建商品或发布 Listing" in src
    assert "CHANNEL_API.descriptionPreview" in src
    assert "CHANNEL_API.descriptionBackfill" in src
    assert 'label: "预览并补齐描述", anchor: "listing-description-state"' in src
    assert 'label: "重新检查并继续", anchor: submissionAnchor' in src
    assert 'label: "核对结果", anchor: submissionAnchor' in src
    assert 'id: isOpaqueToken(sub.submission_id) ? `listing-submission-${sub.submission_id}`' in src
    assert 'anchorTarget.scrollIntoView({ block: "center" })' in src


def test_channel_listing_description_backfill_real_dom_flow(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    module = _copy_channel_modules(tmp_path)
    driver = tmp_path / "description-backfill-dom.mjs"
    driver.write_text(r'''import assert from 'node:assert/strict';
class N {
  constructor(tag='div', text='') { this.tagName=tag.toUpperCase(); this.children=[]; this.attrs={}; this.nodeType=1; this._text=text; this.listeners={}; this.hidden=false; this.disabled=false; this.value=''; }
  append(...nodes) { for (const n of nodes) { n.parentNode=this; this.children.push(n); } }
  replaceChildren(...nodes) { this.children=[]; this._text=''; this.append(...nodes); }
  set textContent(v) { this._text=String(v); this.children=[]; }
  get textContent() { return this._text+this.children.map(n=>n.textContent).join(''); }
  get childNodes() { return this.children; }
  set className(v) { this.attrs.class=String(v); }
  setAttribute(k,v) { this.attrs[k]=String(v); if(k==='id') this.id=String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(k,fn) { (this.listeners[k] ||= []).push(fn); }
  scrollIntoView() {}
  focus() {}
  descendants() { return this.children.flatMap(n=>[n,...(n.descendants?n.descendants():[])]); }
}
const {initListingPage}=await import('./channel.mjs');
const listing={listing_key:'listing-synthetic-1',channel:'mercado_libre',lifecycle_status:'active',
  listing_mode:'one_listing_per_sku',external_listing_id:'ML-SYNTH-100',created_from_plan_id:'plan-synth-1',members:[]};
const plan={plan_id:'plan-synth-1',status:'confirmed',listing_mode:'one_listing_per_sku',members:[],content:{description:'Descripción sintética congelada'}};
const parent={submission_id:'publish-synthetic-1',operation:'publish',status:'succeeded',listing_key:listing.listing_key,
  channel_account_key:'account-synthetic-1',payload:{payload_schema_version:'mercado.publish.v1'},created_at:'2026-10-15T01:00:00Z'};
const oldDesc={submission_id:'publish-synthetic-1.description',operation:'update',status:'failed',listing_key:listing.listing_key,
  channel_account_key:'account-synthetic-1',payload:{payload_schema_version:'mercado.item-description.v1'},created_at:'2026-10-15T02:00:00Z'};
async function scenario(canPublish) {
  const nodes=new Map();
  const ids=['channel-listing','listing-alert','listing-live-status','listing-query-retry','listing-identity','listing-kicker',
    'listing-title','listing-status','listing-mode','listing-external','listing-plan-link','listing-created',
    'listing-query-loading','listing-query-success','listing-query-failure','listing-history','listing-history-empty',
    'listing-query-failure-text','listing-query-observed','listing-query-failed-at','listing-history-observed',
    'listing-snapshot','listing-snapshot-stale','listing-plan-info','listing-members-body','listing-submissions',
    'listing-description-state'];
  for(const id of ids) nodes.set(id,new N());
  nodes.get('channel-listing').dataset={accountKey:'account-synthetic-1',listingKey:listing.listing_key};
  globalThis.document={getElementById:id=>nodes.get(id)||null,createElement:tag=>new N(tag),
    createTextNode:v=>{const n=new N('#text',String(v));n.nodeType=3;return n;},
    querySelector:q=>({content:q.includes('app-can-publish')?(canPublish?'1':'0'):q.includes('csrf-token')?'synthetic-csrf':'0'}),
    addEventListener(){}};
  globalThis.window={location:{hash:'',href:'http://localhost/channel/listings/account-synthetic-1/listing-synthetic-1'},history:{replaceState(){}}};
  const calls=[]; let listingReads=0;
  globalThis.fetch=async (path,options={})=>{
    calls.push({path:String(path),options});
    let payload;
    if(String(path).includes('/description-preview')) payload={data:{publish_submission_id:parent.submission_id,plan_id:plan.plan_id,
      channel_account_key:parent.channel_account_key,listing_key:listing.listing_key,external_listing_id:listing.external_listing_id,
      plain_text:'Descripción revisada sintética',description_sha256:'a'.repeat(64),sequence:1}};
    else if(String(path).includes('/description-backfill')) payload={data:{submission:{...oldDesc,submission_id:'publish-synthetic-1.description.2',status:'queued',
        created_at:'2026-10-16T01:00:00Z'},job:{job_id:'job-description-synthetic-2',submission_id:'publish-synthetic-1.description.2',status:'pending'}}};
    else if(String(path).includes('/listings/')) {
      listingReads+=1;
      const latest=listingReads>1?{...oldDesc,submission_id:'publish-synthetic-1.description.2',status:'queued',created_at:'2026-10-16T01:00:00Z'}:oldDesc;
      payload={data:{listing,plan,query:null,submissions:[{submission:parent,jobs:[]},{submission:oldDesc,jobs:[]},
        ...(listingReads>1?[{submission:latest,jobs:[{job_id:'job-description-synthetic-2',submission_id:latest.submission_id,status:'pending'}]}]:[])]}};
    } else throw new Error(`unexpected fetch ${path}`);
    return {ok:true,json:async()=>payload};
  };
  await initListingPage();
  const host=nodes.get('listing-description-state');
  const buttons=()=>host.descendants().filter(n=>n.tagName==='BUTTON');
  const findButton=text=>buttons().find(n=>n.textContent===text);
  const submissionCards=()=>nodes.get('listing-submissions').descendants().filter(n=>n.attrs.id?.startsWith('listing-submission-'));
  const failedCard=()=>submissionCards().find(n=>n.attrs.id==='listing-submission-publish-synthetic-1.description');
  const links=card=>card?card.descendants().filter(n=>n.tagName==='A'):[];
  if(!canPublish) {
    assert.equal(findButton('预览并补齐描述'),undefined);
    assert.equal(links(failedCard()).some(n=>n.textContent==='预览并补齐描述'),false);
    assert.equal(calls.filter(c=>c.path.includes('description-preview')).length,0);
    return;
  }
  assert.equal(links(failedCard()).some(n=>n.textContent==='预览并补齐描述'&&n.attrs.href==='#listing-description-state'),true,
    'latest failed description points to the explicit preview/backfill control');
  assert.equal(failedCard().textContent.includes('重新提交（生成新提交记录）'),false,
    'description failure must not expose the generic resubmit action');
  assert.ok(findButton('预览并补齐描述'),`missing preview button; alert=${nodes.get('listing-alert').textContent}; description=${host.textContent}`);
  await findButton('预览并补齐描述').listeners.click[0]();
  assert.match(host.textContent,/Descripción revisada sintética/);
  assert.match(host.textContent,/ML-SYNTH-100/);
  await findButton('确认补齐描述').listeners.click[0]();
  const post=calls.find(c=>c.path.includes('description-backfill'));
  assert.ok(post);
  assert.equal(post.options.method,'POST');
  assert.equal(JSON.parse(post.options.body).expected_description_sha256,'a'.repeat(64));
  assert.ok(post.options.headers['Idempotency-Key']);
  assert.equal(calls.filter(c=>c.path.includes('listing-synthetic-1')&&!c.path.includes('description-')).length,2,
    'backfill only refreshes the existing Listing; it never republishes');
  assert.match(host.textContent,/描述补写任务已创建/);
  assert.equal(links(failedCard()).some(n=>n.textContent==='预览并补齐描述'),false,
    'an older failed description becomes history after a newer backfill task exists');
  assert.match(failedCard().textContent,/已有更新任务/);
  assert.equal(failedCard().textContent.includes('重新提交（生成新提交记录）'),false);
}
await scenario(true);
await scenario(false);
console.log('synthetic Listing description preview/backfill DOM flow ok');
''', encoding="utf-8")
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "synthetic Listing description preview/backfill DOM flow ok" in result.stdout


def test_plan_wizard_four_steps_in_fixed_order() -> None:
    app = build_app()
    with client_for(app, "peter") as client:
        text = client.get(URLS["plan_resume"]).text
        steps = re.findall(r'data-wizard-step="([1-4])"', text)
        assert steps == ["1", "2", "3", "4"]
        # 固定顺序：发布目标 → 发布内容 → 售价与库存 → 检查并确认
        titles = re.findall(r'<span class="wizard-title">(.*?)</span>', text)
        assert titles == ["发布目标", "发布内容", "售价与库存", "检查并确认"]
        _ids_count_once(text, PLAN_IDS)


def test_plan_wizard_role_gated_controls_server_side() -> None:
    """Viewer/Editor/Publisher 的发布控件服务端 gating（隐藏按钮不代替后端授权）。"""
    app = build_app()
    url = URLS["plan_resume"]
    with client_for(app, "alice") as client:
        text = client.get(url).text
        assert "notice notice-readonly" in text
        assert "只读查看" in text
        assert 'id="plan-save-draft"' not in text
        assert 'id="plan-confirm"' not in text
        assert 'name="app-can-write" content=""' in text
        assert 'name="app-can-publish" content=""' in text
        assert 'id="price-editor-host"' not in client.get(URLS["account"]).text
    with client_for(app, "bob") as client:
        text = client.get(url).text
        assert "notice notice-editor" in text
        assert "编辑者" in text
        assert 'id="plan-save-draft"' in text
        assert 'id="plan-confirm"' not in text  # Editor 不可发布
        assert 'name="app-can-write" content="1"' in text
        assert 'name="app-can-publish" content=""' in text
        account = client.get(URLS["account"]).text
        assert 'id="price-editor-host"' in account  # Editor 可维护售价
    with client_for(app, "peter") as client:
        text = client.get(url).text
        assert 'id="plan-confirm"' in text
        assert 'name="app-can-publish" content="1"' in text
        assert "但不可确认发布/重提" not in text
        # S7-01o2：Publisher 才渲染显式「准备渠道图片」按钮（Web 层唯一上传入口）
        assert 'id="plan-media-prepare"' in text
        assert "准备渠道图片" in text
    with client_for(app, "dana") as client:
        text = client.get(url).text
        assert 'id="plan-confirm"' in text
        assert 'name="app-can-publish" content="1"' in text
        assert 'name="app-can-admin" content="1"' in text
        assert 'id="plan-media-prepare"' in text


def test_plan_step4_media_block_order_and_contract() -> None:
    """第 4 步固定区块顺序：计划复查 → 渠道图片准备 → 校验结果 → 写入操作；
    渠道图片准备是独立区块（中文标题/状态容器/aria-live/提示/角色说明），不混入
    商品资料或通用 Gallery。Viewer/Editor 服务端不渲染准备按钮。"""
    app = build_app()
    with client_for(app, "peter") as client:
        text = client.get(URLS["plan_resume"]).text
        _ids_count_once(text, PLAN_IDS)
        _ids_count_once(text, PLAN_MEDIA_IDS)
        # 严格顺序（同在第 4 步向导内）：复查 → 渠道图片准备 → 校验 → 写入控件
        order = ["id=\"plan-review\"", "id=\"plan-media-block\"",
                 "id=\"plan-checks\"", "id=\"plan-write-controls\""]
        positions = [text.index(needle) for needle in order]
        assert positions == sorted(positions), "第 4 步区块顺序必须固定"
        # 中文标题与能力说明（准备只发生在点击后；不会自动上传/重试）
        for needle in ("渠道图片准备", "主图 + 详情图", "READY",
                       "不会自动上传", "不会自动重试失败/未知项"):
            assert needle in text, needle
        # 可访问性：状态区 aria-live；提示 role=status + 键盘焦点 tabindex；按钮可禁用
        assert 'id="plan-media-status" class="media-prep-status" aria-live="polite"' in text
        assert 'id="plan-media-hint"' in text and 'role="status"' in text
        assert 'tabindex="-1"' in text
        assert 'id="plan-media-prepare"' in text
    with client_for(app, "bob") as client:
        text = client.get(URLS["plan_resume"]).text
        _ids_count_once(text, PLAN_MEDIA_IDS)  # 区块仍在（编辑器可见状态）
        assert 'id="plan-media-prepare"' not in text  # Editor 服务端不渲染上传按钮
        assert 'id="plan-media-role-note"' in text
    with client_for(app, "alice") as client:
        text = client.get(URLS["plan_resume"]).text
        assert 'id="plan-media-prepare"' not in text  # Viewer 服务端不渲染上传按钮


def test_plan_wizard_variation_block_dom_contract() -> None:
    """S7-01x：第 2 步类目区“商品级属性 / 变体属性（每 SKU 值）”分块 DOM 合同。

    #plan-variation-block 固定存在于类目块内且缺省 hidden（由 JS 在官方 Schema 载入
    后绘制）；组合方式说明含 allow_variations 语义；channel.js 源码提供中文
    按 SKU 填写入口和默认勾选/可选字段说明。低层
    HTML/源码断言；真实点击/输入/刷新由 Codex 浏览器验收。
    """
    app = build_app()
    with client_for(app, "bob") as client:
        text = client.get(URLS["plan_resume"]).text
        _ids_count_once(text, PLAN_IDS)
        # 变体属性容器：初始 hidden，位于类目属性区之后（同在第 2 步类目块内）
        variation_tag = text[text.index('<div id="plan-variation-block"'):]
        variation_tag = variation_tag[:variation_tag.index(">")]
        assert 'aria-label="变体属性（每 SKU 值）"' in variation_tag
        assert "hidden" in variation_tag
        pos_candidates = text.index('id="category-candidates"')
        pos_attrs = text.index('id="category-attributes"')
        pos_variation = text.index('id="plan-variation-block"')
        assert pos_candidates < pos_attrs < pos_variation
        # 组合方式锁定提示容器（创建后不可改；JS 控制文本）
        assert 'id="plan-mode-note"' in text
    js = _JS_PATH.read_text(encoding="utf-8")
    for needle in ("按 SKU 填写", "变体属性（每 SKU 值）", "allow_variations",
                   "variation_attributes", "默认勾选", "取消后保留本次编辑值",
                   "可选字段可留空", "每个 SKU 都需填写", "只能选择官方西语值",
                   "尺码表行 ID", "SIZE_GRID_ROW_ID", "data-size-grid-row-sku",
                   "该草稿/计划的组合方式已锁定"):
        assert needle in js, f"channel.js 缺少中文文案/标识：{needle}"
    for needle in ("整套适用尺码", "fixedBundleSizeGridConsensus",
                   "restoreFixedBundleSizeFromPublishedComponents",
                   "publishContext(plan.product_key, plan.channel_account_key)"):
        assert needle in js, f"fixed-bundle 尺码行恢复缺少合同标识：{needle}"
    css = _CSS_PATH.read_text(encoding="utf-8")
    for needle in ("variation-block", "variation-dim-option", "variation-table-wrap",
                   "variation-combo", "variation-dim-choice"):
        assert needle in css, needle


def test_channel_local_static_assets_and_no_inline_scripts() -> None:
    app = build_app()
    with client_for(app, "bob") as client:
        page = client.get(URLS["account"])
        assert "/static/css/app.css" in page.text
        assert "/static/css/channel.css" in page.text
        assert '<script type="module" src="/static/js/channel.js?v=sales-packaging-v1"></script>' in page.text
        assert page.text.count('<script type="module"') == 1
        assert "<script>" not in page.text
        assert "onclick=" not in page.text
        assert "javascript:" not in page.text
        assert 'style="' not in page.text
        _no_external_resources(page.text)

        css = client.get("/static/css/channel.css")
        assert css.status_code == 200
        assert "text/css" in css.headers["content-type"]
        for needle in (":focus-visible", "@media", "[hidden]", "wizard-steps",
                       "query-failure", "ch-tag"):
            assert needle in css.text
        assert "http" not in css.text


# ===========================================================================
# channel.js 纯函数合同（Node；无 Node 跳过）
# ===========================================================================

_JS_FACT_SCRIPT = r"""
import * as m from "./channel.mjs";

const out = {};
const packagePreview = m.packagingCopySuggestions("Polera", 5);
const packageFixedBlock = "Composición fija seleccionada:\n- 1 unidad: Polera, talla S.\n- 2 unidades: Polera, talla M.\nTotal por venta: Pack de 3 unidades.";
const fixedPreview = m.packagingCopySuggestions("", 3, packageFixedBlock);
const ordinaryFixedSuggestion = m.packagingCopySuggestions("", 3, "可按销售包装核对后填写固定组合清单");
out.packagingText = {
  title: packagePreview.title,
  description: packagePreview.description,
  fixedDescription: fixedPreview.description,
  fixedFallback: ordinaryFixedSuggestion.description,
  noPackage: JSON.stringify(m.packagingCopySuggestions("Polera", 1)) === JSON.stringify({ title: "", description: "" }),
};
const aiPackageAttributes = m.mergeOptionalAttributes({
  schema: [{ attribute_id: "UNITS_PER_PACK" }, { attribute_id: "SALE_FORMAT" }],
  suggestions: { UNITS_PER_PACK: "99", SALE_FORMAT: "Unidad" },
});
const lockedPackageAttributes = m.packagingAttributeValues({ ...aiPackageAttributes, unitsPerSale: 4 });
const resetPackageAttributes = m.packagingAttributeValues({ unitsPerSale: 4 });
out.packagingAttributeAuthority = {
  aiCannotOverrideUnits: lockedPackageAttributes.values.UNITS_PER_PACK === "4"
    && lockedPackageAttributes.sources.UNITS_PER_PACK === "packaging",
  aiCannotOverrideFormat: lockedPackageAttributes.values.SALE_FORMAT === "Pack"
    && lockedPackageAttributes.sources.SALE_FORMAT === "packaging",
  fillsAfterAttributeReset: resetPackageAttributes.values.UNITS_PER_PACK === "4"
    && resetPackageAttributes.sources.UNITS_PER_PACK === "packaging",
  ignoresInvalidQuantity: Object.keys(m.packagingAttributeValues({ unitsPerSale: 0 }).values).length === 0,
};

// ---- 正整数 / CLP ----
out.parse = {
  ok: m.parsePositiveInt("123"),
  intInput: m.parsePositiveInt(123),
  zero: m.parsePositiveInt("0"),
  float: m.parsePositiveInt("12.5"),
  negative: m.parsePositiveInt("-3"),
  space: m.parsePositiveInt(" 12"),
  blank: m.parsePositiveInt("  "),
  text: m.parsePositiveInt("abc"),
  big: m.parsePositiveInt("99999999999999999999999999"),
};
out.clp = m.formatClp(1234567);
out.clpBad = m.formatClp(0);

// ---- token / 时间 ----
out.tokens = {
  ok: m.isOpaqueToken("ml-cuenta-01") && m.isOpaqueToken("rev_1.x"),
  badSpace: !m.isOpaqueToken("bad key"),
  badSlash: !m.isOpaqueToken("a/b"),
  badType: !m.isOpaqueToken(42),
};

// ---- 全局商品目录 → 商品下拉选项（S7 商品库修复；只保留合法 token 身份） ----
out.catalog = (() => {
  const options = m.catalogProductOptions([
    { product_key: "cal-1", name: "Calza roja", revision_id: "rev-9", thumbnail_sha256: "a".repeat(64) },
    { product_key: "sin-nombre", name: "  ", revision_id: "rev-2" },
    null,
    { product_key: "bad key", name: "X", revision_id: "rev-1" },
    { product_key: "sin-rev", name: "Polera", revision_id: "bad rev" },
  ]);
  return {
    count: options.length,
    keys: options.map((o) => o.product_key).join(","),
    labels: options.map((o) => o.label).join(" | "),
    revisions: options.map((o) => o.revision_id).join(","),
    thumbnails: options.map((o) => o.thumbnail_url || "").join(" | "),
    empty: m.catalogProductOptions([]).length,
    nullInput: m.catalogProductOptions(null).length,
    notArray: m.catalogProductOptions("cal-1").length,
  };
})();
out.fmtTime = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(m.formatDateTime("2026-09-07T12:30:05Z"));
out.fmtTimeBad = m.formatDateTime("nope") === "—";

// ---- 中文映射与回退 ----
out.zh = {
  channel: m.channelZh("mercado_libre"),
  account: m.accountStatusZh("disabled"),
  lifecycle: m.lifecycleZh("external_deleted"),
  plan: m.planStatusZh("blocked_price_changed"),
  mode: m.listingModeZh("one_listing_per_sku"),
  submission: m.submissionStatusZh("needs_review"),
  op: m.operationZh("publish"),
  job: m.jobStatusZh("unknown"),
  query: m.queryStatusZh("failed"),
  unknownLifecycle: m.lifecycleZh("mystery_token"),   // 未知 token 不伪造翻译
};

// ---- tone ----
out.tone = {
  blocked: m.submissionTone("blocked"),
  failed: m.submissionTone("failed"),
  unknown: m.submissionTone("unknown"),
  okSub: m.submissionTone("succeeded"),
  jobRun: m.jobTone("running"),
  jobWarn: m.jobTone("unknown"),
  planOk: m.planTone("confirmed"),
  planWarn: m.planTone("blocked_price_changed"),
  lifecycleActive: m.lifecycleTone("active"),
};

// ---- 开放状态 ----
out.open = {
  open: m.submissionIsOpen("blocked") && m.submissionIsOpen("unknown")
    && m.submissionIsOpen("needs_review") && m.submissionIsOpen("failed"),
  notOpen: !m.submissionIsOpen("succeeded") && !m.submissionIsOpen("canceled"),
  jobRunning: m.jobIsRunning("running") && m.jobIsRunning("pending"),
  jobDone: !m.jobIsRunning("succeeded"),
};

// ---- 角色 ----
out.roles = {
  write: !m.roleCanWrite("viewer") && m.roleCanWrite("editor")
    && m.roleCanWrite("publisher") && m.roleCanWrite("admin"),
  publish: !m.roleCanPublish("viewer") && !m.roleCanPublish("editor")
    && m.roleCanPublish("publisher") && m.roleCanPublish("admin"),
};

// ---- 动作集合（Viewer 只读；UNKNOWN 只对账；Publisher 才 cancel/requeue） ----
out.actions = {
  viewerBlocked: m.submissionActionsFor("blocked", { canWrite: false, canPublish: false, canSync: true }),
  editorBlocked: m.submissionActionsFor("blocked", { canWrite: true, canPublish: false, canSync: true }),
  publisherBlocked: m.submissionActionsFor("blocked", { canWrite: true, canPublish: true, canSync: true }),
  unknownSync: m.submissionActionsFor("unknown", { canWrite: false, canPublish: false, canSync: true }),
  unknownNoSync: m.submissionActionsFor("unknown", { canWrite: false, canPublish: false, canSync: false }),
  failedNoProjection: m.submissionActionsFor("failed", { canPublish: true }).map((a) => a.action),
  failedResubmit: m.submissionActionsFor("failed", { canPublish: true }, { recovery: { can_resubmit: true } }).map((a) => a.action),
  failedReconcile: m.submissionActionsFor("failed", { canPublish: true, canSync: true }, { recovery: { can_reconcile: true } }).map((a) => a.action),
  failedNoSync: m.submissionActionsFor("failed", { canPublish: true, canSync: false }, { recovery: { can_reconcile: true } }).map((a) => a.action),
  needsReview: m.submissionActionsFor("needs_review", { canPublish: true }, { recovery: { can_resubmit: true } }).map((a) => a.action),
  needsReviewNoPermission: m.submissionActionsFor("needs_review", { canPublish: false }, { recovery: { can_resubmit: true } }).map((a) => a.action),
  sending: m.submissionActionsFor("sending", { canPublish: true }),
};
out.planActions = {
  draftEditor: m.planActionsFor({ plan_id: "p1", status: "draft" }, { canWrite: true }).map((a) => a.action),
  blockedWriter: m.planActionsFor({ plan_id: "p1", status: "blocked_price_changed" }, { canWrite: true }).map((a) => a.action),
  blockedPublisher: m.planActionsFor({ plan_id: "p1", status: "blocked_price_changed" }, { canWrite: true, canPublish: true }).map((a) => a.action),
  confirmedPublisher: m.planActionsFor({ plan_id: "p1", status: "confirmed" }, { canWrite: true, canPublish: true }).map((a) => a.action),
  confirmedEditor: m.planActionsFor({ plan_id: "p1", status: "confirmed" }, { canWrite: true, canPublish: false }).map((a) => a.action),
  canceled: m.planActionsFor({ plan_id: "p1", status: "canceled" }, { canPublish: true }).map((a) => a.action),
};

// ---- 待处理派生 / 统计 ----
const pendingInput = {
  plans: [{ plan_id: "p1", status: "blocked_price_changed", updated_at: "2026-09-01T08:00:00Z" }],
  listings: [{ listing_key: "L1", channel_account_key: "acct", lifecycle_status: "stopping", created_at: "2026-09-01T08:00:00Z" }],
  submissions: [{
    submission_id: "s1", channel_account_key: "acct", listing_key: "L1",
    status: "blocked", blocked_reason: "库存不足",
    created_at: "2026-09-01T08:00:00Z", updated_at: "2026-09-01T08:00:00Z",
  }, {
    submission_id: "s2", channel_account_key: "acct", listing_key: "L1",
    status: "unknown", created_at: "2026-09-01T09:00:00Z", updated_at: "2026-09-01T09:00:00Z",
  }, {
    submission_id: "s3", channel_account_key: "acct", listing_key: "L1",
    status: "succeeded", created_at: "2026-09-01T10:00:00Z", updated_at: "2026-09-01T10:00:00Z",
  }],
};
const pending = m.pendingItemsOf(pendingInput);
out.pending = {
  kinds: pending.map((i) => i.kind).sort().join(","),
  includesUnknownText: pending.some((i) => i.detail.indexOf("禁止自动重发") !== -1),
  allHaveHref: pending.every((i) => i.href && i.href.indexOf("/channel/") === 0),
};
out.stats = m.deriveStats({
  plans: [{ status: "draft" }, { status: "draft" }, { status: "confirmed" }, { status: "blocked_price_changed" }],
  listings: [{ lifecycle_status: "active" }, { lifecycle_status: "stopped" }],
  submissions: [{ status: "blocked" }, { status: "succeeded" }],
  jobs: [{ status: "running" }],
});

// ---- 观测快照 ----
out.snapshot = {
  price: m.snapshotValueLabel("price_clp"),
  unknownKey: m.snapshotValueLabel("some_channel_field"),
};
out.check = {
  ok: m.accountCheckInfo({ ok: true, authorized: true }).text,
  notAuthorized: m.accountCheckInfo({ ok: true, authorized: false }).tone,
  failed: m.accountCheckInfo({ ok: false, message: "检查失败" }).text,
  none: m.accountCheckInfo(null).text,
};

// ---- 写请求体：只含用户决定字段 ----
out.priceBody = m.priceSetBody({ channel_account_key: "acct-1", internal_sku: "SKU-1", amount: "15990", note: "note" });
out.packagePriceBody = m.priceSetBody({ channel_account_key: "acct-1", internal_sku: "SKU-1", amount: "23990", product_key: "prod-1", packaging_id: "pkg-5" });
out.priceThrows = (() => {
  const r = {};
  try { m.priceSetBody({ channel_account_key: "bad key", internal_sku: "SKU-1", amount: "1" }); r.badAccount = false; } catch { r.badAccount = true; }
  try { m.priceSetBody({ channel_account_key: "acct-1", internal_sku: "SKU-1", amount: "0" }); r.badAmount = false; } catch { r.badAmount = true; }
  return r;
})();
out.ai = {
  bodyKeys: Object.keys(m.aiSuggestionBody("category_search_term", { channel_account_key: "acct-1", current: "zapato" })).sort().join(","),
  throwsTitle: (() => { try { m.aiSuggestionBody("title", { channel_account_key: "acct-1" }); return false; } catch { return true; } })(),
  throwsDescription: (() => { try { m.aiSuggestionBody("description", { channel_account_key: "acct-1" }); return false; } catch { return true; } })(),
  throwsBadKind: (() => { try { m.aiSuggestionBody("price", {}); return false; } catch { return true; } })(),
  throwsBadAccount: (() => { try { m.aiSuggestionBody("category_search_term", { channel_account_key: "bad key" }); return false; } catch { return true; } })(),
};
out.categoryRecommendationBody = m.categoryRecommendationBody({
  channel_account_key: "acct-1", product_key: "prod-1", source_revision_id: "rev-0001",
  search_terms: ["  zapatillas  ", "running", "ZAPATILLAS"],
});
out.categorySearchTermMerge = m.mergeCategorySearchTerms([" zapato ", "running"], ["ZAPATO", "sandalia", "" ]);
out.categorySearchFailureMessages = [
  m.categorySearchFailureMessage("search_failed"),
  m.categorySearchFailureMessage("rate_limited"),
  m.categorySearchFailureMessage("credential_unavailable"),
  m.categorySearchFailureMessage("unrecognized_internal_code"),
];
out.categoryRecommendationThrows = (() => {
  const r = {};
  for (const body of [
    { channel_account_key: "bad key", product_key: "prod-1", source_revision_id: "rev-1", search_terms: ["shoe"] },
    { channel_account_key: "acct-1", product_key: "prod-1", source_revision_id: "rev-1", search_terms: [] },
    { channel_account_key: "acct-1", product_key: "prod-1", source_revision_id: "rev-1", search_terms: Array.from({length: 13}, (_, i) => `word${i}`) },
    { channel_account_key: "acct-1", product_key: "prod-1", source_revision_id: "rev-1", search_terms: ["x".repeat(201)] },
  ]) {
    try { m.categoryRecommendationBody(body); r[`bad${Object.keys(r).length}`] = false; }
    catch { r[`bad${Object.keys(r).length}`] = true; }
  }
  return r;
})();
const parisBrand = { attribute_id: "brand-uuid", name: "Marca", domain: ["brand-1", "brand-2", "brand-3"],
  value_labels: [{ value_id: "brand-1", label: "Genérica" }, { value_id: "brand-2", label: "Casa Norte" },
    { value_id: "brand-3", label: "Casa Sur" }] };
out.parisSchemaValues = {
  labelMapsToOfficialId: m.matchAttributeDomainValue(parisBrand, "casa norte") === "brand-2",
  defaultBrandMapsToOfficialId: m.matchAttributeDomainValue(parisBrand, "generica") === "brand-1",
  searchFiltersAndCaps: JSON.stringify(m.searchParisAttributeValues(parisBrand, "casa", 1))
    === JSON.stringify([{ value_id: "brand-2", label: "Casa Norte" }]),
  hugeDomainIsCapped: m.searchParisAttributeValues({ ...parisBrand,
    domain: Array.from({ length: 1000 }, (_, i) => `id-${i}`),
    value_labels: Array.from({ length: 1000 }, (_, i) => ({ value_id: `id-${i}`, label: `Marca ${i}` })) }, "marca", 500).length === 50,
  aiLabelMapsToId: m.mergeOptionalAttributes({ schema: [parisBrand], suggestions: { "brand-uuid": "Casa Sur" } })
    .values["brand-uuid"] === "brand-3",
};
const goodDraft = {
  channel_account_key: "acct-1", product_key: "prod-1", source_revision_id: "rev-0001",
  listing_mode: "one_listing_with_variations",
  members: [{ internal_sku: "SKU-1", variant_key: "azul", price_clp: "12990", publish_quantity: "2", units_per_sale: "3" }],
  content: { category_id: "MLC1051", title: "Zapatillas rojas", description: "desc", attributes: { BRAND: "X" } },
  hero_version_refs: ["hero-0001"],
};
out.draft = {
  keys: Object.keys(m.planDraftBody(goodDraft)).sort().join(","),
  member: m.planDraftBody(goodDraft).members[0],
};
out.packagedDraft = m.planDraftBody(Object.assign({}, goodDraft, {
  packaging_id: "pkg-5", packaging_version: 2,
  members: [{ internal_sku: "SKU-1", variant_key: "azul", price_clp: "23990", publish_quantity: "3", units_per_sale: "5" }],
}));
const fixedBundleQueryDto = {
  kind: "fixed_bundle", packaging_id: "pkg-fixed", version: 7, name: "Kit interno",
  units_per_sale: 5,
  components: [{ internal_sku: "SKU-A", quantity: 2 }, { internal_sku: "SKU-B", quantity: 1 },
    { internal_sku: "SKU-C", quantity: 2 }],
};
const fixedBundleMember = m.fixedBundleMemberFromPackaging(fixedBundleQueryDto, {
  price: "24990", qty: "4",
});
out.fixedBundleQueryDtoHasNoIdentity = !Object.hasOwn(fixedBundleQueryDto, "sale_identity");
out.fixedBundleDraft = m.planDraftBody(Object.assign({}, goodDraft, {
  listing_mode: "one_listing_per_sku", packaging_id: fixedBundleQueryDto.packaging_id,
  packaging_version: fixedBundleQueryDto.version,
  hero_version_refs: [],
  members: [{ ...fixedBundleMember, price_clp: fixedBundleMember.price,
    publish_quantity: fixedBundleMember.qty, units_per_sale: fixedBundleMember.units }],
}));
out.fixedBundleDraftRejects = (() => {
  try {
    m.planDraftBody(Object.assign({}, goodDraft, { listing_mode: "one_listing_with_variations",
      packaging_id: "pkg-fixed", packaging_version: 7,
      members: [{ packaging_kind: "fixed_bundle", sale_identity: "wrong-v7", packaging_name: "Kit",
        components: [{ internal_sku: "SKU-A", quantity: 2 }], price_clp: "100", publish_quantity: "1", units_per_sale: "2" }] }));
    return false;
  } catch { return true; }
})();
const bundleMediaSha = "a".repeat(64);
out.fixedBundleRules = {
  mediaReady: m.fixedBundleMediaReady({ kind: "fixed_bundle", publish_readiness: { ready: true },
    hero_sha256: bundleMediaSha, detail_sha256s: ["b".repeat(64)] }),
  mediaMissingDetail: m.fixedBundleMediaReady({ kind: "fixed_bundle", publish_readiness: { ready: true },
    hero_sha256: bundleMediaSha, detail_sha256s: [] }),
  mediaNotReady: m.fixedBundleMediaReady({ kind: "fixed_bundle", publish_readiness: { ready: false },
    hero_sha256: bundleMediaSha, detail_sha256s: ["b".repeat(64)] }),
  sharedDimensions: m.sharedBundleDimensionFacts([
    { internal_sku: "SKU-A", quantity: 2 }, { internal_sku: "SKU-B", quantity: 1 },
  ], [
    { internal_sku: "SKU-A", dimensions: { color: "Negro", size: "S" } },
    { internal_sku: "SKU-B", dimensions: { color: "Rojo", size: "M" } },
  ]),
  sharedDimensionOnly: m.sharedBundleDimensionFacts([
    { internal_sku: "SKU-A", quantity: 2 }, { internal_sku: "SKU-C", quantity: 1 },
  ], [
    { internal_sku: "SKU-A", dimensions: { color: "Negro", size: "S" } },
    { internal_sku: "SKU-C", dimensions: { color: "Negro", size: "M" } },
  ]),
  componentLabel: m.fixedBundleComponentLabel({ internal_sku: "SKU-A" }, [
    { internal_sku: "SKU-A", style_name: "Calza deportiva", dimensions: { color: "Negro", size: "S" } },
  ]),
};
out.packageDraftThrows = (() => {
  const r = {};
  const base = { packaging_id: "pkg-5", packaging_version: 2 };
  try { m.planDraftBody(Object.assign({}, goodDraft, base, { packaging_version: null })); r.missingVersion = false; } catch { r.missingVersion = true; }
  try { m.planDraftBody(Object.assign({}, goodDraft, base, { members: [Object.assign({}, goodDraft.members[0], { units_per_sale: "1" })] })); r.singleUnit = false; } catch { r.singleUnit = true; }
  return r;
})();
// 写路径必须把数值字段归一化为 JSON number（后端严格整数合同），且拒绝非法值。
out.draftWire = (() => {
  const body = m.planDraftBody(goodDraft);
  const mem = body.members[0];
  const json = JSON.stringify(body);
  return {
    types: [typeof mem.price_clp, typeof mem.publish_quantity, typeof mem.units_per_sale].join(","),
    numericEncoding: json.indexOf('"price_clp":12990') !== -1 && json.indexOf('"price_clp":"12990"') === -1,
  };
})();
out.draftStrict = (() => {
  const r = {};
  const member = { internal_sku: "SKU-1", variant_key: "azul" };
  const mk = (price, qty, units) => m.planDraftBody(Object.assign({}, goodDraft, {
    members: [Object.assign({}, member, { price_clp: price, publish_quantity: qty, units_per_sale: units })],
  }));
  const cases = [
    ["zero", "0", "2", "3"], ["float", "12.5", "2", "3"],
    ["negative", "-5", "2", "3"], ["space", " 12", "2", "3"],
    ["blank", " ", "2", "3"], ["empty", "", "2", "3"],
    ["qtyZero", "12990", "0", "3"], ["qtyFloat", "12990", "2.5", "3"],
    ["unitsNeg", "12990", "2", "-1"], ["unitsBlank", "12990", "2", "  "],
  ];
  for (const [k, p, q, u] of cases) {
    try { mk(p, q, u); r[k] = false; } catch { r[k] = true; }
  }
  return r;
})();
out.draftThrows = (() => {
  const r = {};
  const clone = (patch) => Object.assign({}, goodDraft, patch);
  try { m.planDraftBody(clone({ members: [{ internal_sku: "SKU-1", variant_key: "azul", price_clp: "abc", publish_quantity: "2", units_per_sale: "3" }] })); r.badPrice = false; } catch { r.badPrice = true; }
  try { m.planDraftBody(clone({ members: [] })); r.emptyMembers = false; } catch { r.emptyMembers = true; }
  try { m.planDraftBody(clone({ content: { category_id: "", title: "x", description: "" } })); r.noCategory = false; } catch { r.noCategory = true; }
  try { m.planDraftBody(clone({ content: { category_id: "a/b", title: "x", description: "" } })); r.badCategory = false; } catch { r.badCategory = true; }
  try { m.planDraftBody(clone({ content: { category_id: "MLC1051", title: "x", description: "" }, listing_mode: "custom" })); r.badMode = false; } catch { r.badMode = true; }
  return r;
})();
out.aiSuggestNotInDraft = (() => {
  const json = JSON.stringify(m.planDraftBody(goodDraft));
  return { hasNoAi: json.indexOf("ai_") === -1, hasNoSecret: json.toLowerCase().indexOf("token") === -1 };
})();

// ---- Job 状态行（FAILED/UNKNOWN 中文解释） ----
out.job = {
  blocked: m.jobStatusLine({status: "canceled"}, {status: "blocked", blocked_reason: "库存检查未通过"}),
  canceled: m.jobStatusLine({status: "canceled"}, {status: "canceled"}),
  running: m.jobStatusLine({ job_id: "j1", status: "running" }),
  pending: m.jobStatusLine({ job_id: "j1", status: "pending" }),
  ok: m.jobStatusLine({ job_id: "j1", status: "succeeded" }).text,
  failed: m.jobStatusLine({ job_id: "j1", status: "failed" }).text,
  unknownText: m.jobStatusLine({ job_id: "j1", status: "unknown" }).text,
  unknownHelp: m.jobStatusLine({ job_id: "j1", status: "unknown" }).help,
  none: m.jobStatusLine(null).text,
};

// ---- 复查摘要 / 校验行 ----
out.review = m.planReviewSummary({
  plan_id: "p1", channel: "mercado_libre", channel_account_key: "acct",
  product_key: "prod", listing_mode: "one_listing_per_sku", status: "draft",
  members: [{ publish_quantity: 2, units_per_sale: 3 }],
  content: { category_id: "MLC1051", title: "Titulo" },
  created_by: "bob", created_at: "2026-09-01T00:00:00Z", updated_at: "2026-09-01T00:00:00Z",
}).length;
out.checks = {
  empty: m.planCheckRows(null),
  mixed: m.planCheckRows([
    { check: "prices_set", ok: true, checked_at: "2026-09-01T00:00:00Z", message: null },
    { check: "final_preflight", ok: false, checked_at: "2026-09-01T00:00:00Z", message: "库存不足" },
  ]),
};

// ---- SKU 选项 ----
const ws = {
  product_key: "prod-1",
  styles: [
    { style_id: "s1", style_key: "default", name: "Dinosaurio", status: "active",
      variants: [
        { variant_id: "v1", variant_key: "azul", status: "active",
          dimensions: { color: "azul", size: "m" }, internal_sku: "SKU-1" },
        { variant_id: "v2", variant_key: "sin-sku", status: "active", dimensions: {}, internal_sku: null },
      ] },
    { style_id: "s2", style_key: "old", name: "Viejo", status: "archived",
      variants: [{ variant_id: "v3", variant_key: "rojo", status: "active",
        dimensions: {}, internal_sku: "SKU-9" }] },
  ],
};
const options = m.skuOptionsOf(ws);
out.sku = {
  count: options.length,
  first: m.skuLabelText(options[0]),
  labelEmpty: m.skuLabelText(null),
};

// ---- 错误白名单（服务端动态正文绝不上屏） ----
out.err = {
  codeText: m.apiErrorZh({ error: { code: "forbidden", message: "top secret" } }),
  packTitle: m.apiErrorZh({ error: { code: "invalid_state", message: "secret", details: { reason: "packaging_title_too_long" } } }),
  packConflict: m.apiErrorZh({ error: { code: "invalid_state", details: { reason: "packaging_text_conflict" } } }),
  forbiddenPack: m.apiErrorZh({ error: { code: "forbidden", details: { reason: "packaging_title_too_long" } } }),
  bffNotConfigured: m.apiErrorZh({ error: { code: "configuration_error", message: "credential leaked", details: { field: "bff", reason: "not_configured" } } }),
  otherConfiguration: m.apiErrorZh({ error: { code: "configuration_error", details: { field: "session", reason: "not_configured" } } }),
  unknownCode: m.apiErrorZh({ error: { code: "wat", message: "x" } }),
  reason: m.errorReason({ error: { details: { reason: "csrf_missing" } } }),
};

// ---- 渠道图片准备（S7-01o2）：安全状态归一 / 状态机 / 中文 / 确认联动 ----
const readyMedia = { total: 6, ready: 6, missing: 0, pending: 0, failed: 0, unknown: 0, overall_ready: true };
const missingMedia = { total: 6, ready: 1, missing: 5, pending: 0, failed: 0, unknown: 0, overall_ready: false };
const pendingMedia = { total: 6, ready: 1, missing: 0, pending: 5, failed: 0, unknown: 0, overall_ready: false };
const failedMedia = { total: 6, ready: 1, missing: 0, pending: 0, failed: 5, unknown: 0, overall_ready: false };
const unknownMedia = { total: 6, ready: 1, missing: 0, pending: 0, failed: 0, unknown: 5, overall_ready: false };
const mixedMedia = { total: 6, ready: 0, missing: 1, pending: 1, failed: 2, unknown: 2, overall_ready: false };
out.media = {
  zh: {
    missing: m.mediaStateZh("missing"), pending: m.mediaStateZh("pending"),
    ready: m.mediaStateZh("ready"), failed: m.mediaStateZh("failed"),
    unknown: m.mediaStateZh("unknown"), none: m.mediaStateZh("none"),
  },
  stateOf: {
    ready: m.mediaPrepState(readyMedia),
    missing: m.mediaPrepState(missingMedia),
    pending: m.mediaPrepState(pendingMedia),
    failed: m.mediaPrepState(failedMedia),
    unknown: m.mediaPrepState(unknownMedia),
    mixed: m.mediaPrepState(mixedMedia),
    none: m.mediaPrepState(null),
  },
  tones: {
    ready: m.mediaPrepTone(readyMedia),
    failed: m.mediaPrepTone(failedMedia),
    unknown: m.mediaPrepTone(unknownMedia),
    missing: m.mediaPrepTone(missingMedia),
  },
  hint: {
    unknown: m.mediaPrepHintText(unknownMedia),
    failed: m.mediaPrepHintText(failedMedia),
    pending: m.mediaPrepHintText(pendingMedia),
    missing: m.mediaPrepHintText(missingMedia),
    ready: m.mediaPrepHintText(readyMedia),
    none: m.mediaPrepHintText(null),
  },
  norm: m.mediaPrepOf({ total: "6", ready: 6, missing: "", pending: 0, failed: 0, unknown: 0, overall_ready: true }),
  normNull: m.mediaPrepOf(null),
  confirm: {
    publisherReady: m.mediaConfirmEnabled({ canPublish: true }, "draft", readyMedia, false),
    publisherMissing: m.mediaConfirmEnabled({ canPublish: true }, "draft", missingMedia, false),
    publisherUnknown: m.mediaConfirmEnabled({ canPublish: true }, "draft", unknownMedia, false),
    editorReady: m.mediaConfirmEnabled({ canPublish: false }, "draft", readyMedia, false),
    confirmed: m.mediaConfirmEnabled({ canPublish: true }, "draft", readyMedia, true),
    notDraft: m.mediaConfirmEnabled({ canPublish: true }, "confirmed", readyMedia, false),
    noMedia: m.mediaConfirmEnabled({ canPublish: true }, "draft", null, false),
  },
  // S7-01x 返修：准备按钮只在 MISSING（或无服务端状态的首建草稿）可点击；
  // PENDING 处理中禁用、READY 就绪（绘制层隐藏）、UNKNOWN/FAILED 禁用并明示中文。
  prepare: {
    enabled: {
      missing: m.mediaPrepareEnabled({ canPublish: true }, missingMedia, {}),
      pending: m.mediaPrepareEnabled({ canPublish: true }, pendingMedia, {}),
      ready: m.mediaPrepareEnabled({ canPublish: true }, readyMedia, {}),
      failed: m.mediaPrepareEnabled({ canPublish: true }, failedMedia, {}),
      unknown: m.mediaPrepareEnabled({ canPublish: true }, unknownMedia, {}),
      none: m.mediaPrepareEnabled({ canPublish: true }, null, {}),
      editorMissing: m.mediaPrepareEnabled({ canPublish: false }, missingMedia, {}),
      confirmed: m.mediaPrepareEnabled({ canPublish: true }, missingMedia, { confirmed: true }),
      busy: m.mediaPrepareEnabled({ canPublish: true }, missingMedia, { busy: true }),
    },
    label: {
      missing: m.mediaPrepareLabel(missingMedia, {}),
      pending: m.mediaPrepareLabel(pendingMedia, {}),
      ready: m.mediaPrepareLabel(readyMedia, {}),
      failed: m.mediaPrepareLabel(failedMedia, {}),
      unknown: m.mediaPrepareLabel(unknownMedia, {}),
      none: m.mediaPrepareLabel(null, {}),
      busy: m.mediaPrepareLabel(missingMedia, { busy: true }),
    },
    // 准备动作失败后的固定中文说明（只按安全状态派生；不携带服务端动态正文）
    failureText: {
      unknown: m.mediaPrepareFailureText(unknownMedia),
      failed: m.mediaPrepareFailureText(failedMedia),
      pending: m.mediaPrepareFailureText(pendingMedia),
      ready: m.mediaPrepareFailureText(readyMedia),
      missing: m.mediaPrepareFailureText(missingMedia),
      none: m.mediaPrepareFailureText(null),
    },
  },
};

const retryMedia = { ...failedMedia, retry_token: "a".repeat(64), retryable_failed: failedMedia.failed };
out.mediaRetry = {
  enabled: m.mediaRetryEnabled(retryMedia),
  publisher: m.mediaPrepareEnabled({canPublish:true}, retryMedia),
  editor: m.mediaPrepareEnabled({canPublish:false}, retryMedia),
  pending: m.mediaRetryEnabled({...retryMedia, pending:1}),
  unknown: m.mediaRetryEnabled({...retryMedia, unknown:1}),
  legacy: m.mediaRetryEnabled(failedMedia),
  invalidToken: m.mediaRetryEnabled({...retryMedia, retry_token:"bad"}),
  label: m.mediaPrepareLabel(retryMedia),
  hint: m.mediaPrepHintText(retryMedia),
};

// ---- 变体属性（S7-01x）：官方 allow_variations 事实 / planDraftBody 变体归一 / ----
const varSchema = [
  { attribute_id: "COLOR", required: true, allow_variations: true, domain: ["rojo", "azul"] },
  { attribute_id: "TALLA", required: true, allow_variations: true, domain: ["S", "M"] },
  { attribute_id: "MARCA", required: false, allow_variations: false, domain: null },
  { attribute_id: "SIZE_GRID_ROW_ID", read_only: true, allow_variations: false, domain: null },
  { attribute_id: "LOCKED", read_only: true, allow_variations: false, domain: null },
];
const twoMembers = [
  { internal_sku: "SKU-1", variant_key: "azul", price_clp: "12990", publish_quantity: "2", units_per_sale: "3" },
  { internal_sku: "SKU-2", variant_key: "rojo", price_clp: "13990", publish_quantity: "1", units_per_sale: "3" },
];
const varGoodDraft = Object.assign({}, goodDraft, {
  members: twoMembers,
  content: Object.assign({}, goodDraft.content, {
    variation_attributes: {
      "SKU-1": { COLOR: " rojo ", TALLA: "M" },
      "SKU-2": { COLOR: "azul", TALLA: "S" },
    },
  }),
});
const varBody = m.planDraftBody(varGoodDraft);
const userProductGridBody = m.planDraftBody(Object.assign({}, varGoodDraft, {
  publishing_model: "user_product",
  listing_mode: "one_listing_per_sku",
  content: Object.assign({}, varGoodDraft.content, {
    variation_attributes: {
      "SKU-1": { SIZE_GRID_ROW_ID: "8174398:1" },
      "SKU-2": { SIZE_GRID_ROW_ID: "8174398:1" },
    },
  }),
}));
const userProductPartialBody = m.planDraftBody(Object.assign({}, varGoodDraft, {
  publishing_model: "user_product",
  listing_mode: "one_listing_per_sku",
  content: Object.assign({}, varGoodDraft.content, {
    variation_attributes: {
      "SKU-1": { LENGTH: "55 cm", OPTIONAL_NOTE: "" },
      "SKU-2": { PATTERN_NAME: "Rayas" },
    },
  }),
}));
const varContentPatch = (variation_attributes) => m.planDraftBody(Object.assign({}, varGoodDraft, {
  content: Object.assign({}, varGoodDraft.content, { variation_attributes }),
}));
out.variation = {
  requirements: {
    required: m.attributeRequirement({ attribute_id: "SIZE_GRID_ID", required: true }),
    conditional: m.attributeRequirement({ attribute_id: "BRAND", business_conditional: true }),
    optional: m.attributeRequirement({ attribute_id: "MATERIAL" }),
    sizeGridIdLabel: m.attributeLabelText({ attribute_id: "SIZE_GRID_ID", required: true }),
  },
  custom: {
    officialCustom: m.attributeAllowsCustom({ attribute_id: "BRAND", domain: ["x"], allow_custom_value: true }),
    officialRestrictedColor: m.attributeAllowsCustom({ attribute_id: "COLOR", domain: ["rojo"], allow_custom_value: false }),
    declared: m.attributeAllowsCustom({ attribute_id: "BRAND", domain: ["x"], allow_custom: true }),
    colorCompat: m.attributeAllowsCustom({ attribute_id: "COLOR", domain: ["rojo"] }),
    restricted: m.attributeAllowsCustom({ attribute_id: "BRAND", domain: ["x"] }),
  },
  colorDuplicates: {
    sameColorDifferentSize: [...m.duplicateColorSkus({
      "SKU-1": { COLOR: "negro", TALLA: "S" },
      "SKU-2": { COLOR: "negro", TALLA: "M" },
    }, [{ internal_sku: "SKU-1" }, { internal_sku: "SKU-2" }])],
    sameColorSameSize: [...m.duplicateColorSkus({
      "SKU-1": { COLOR: "negro", TALLA: "S" },
      "SKU-2": { COLOR: "negro", TALLA: "S" },
    }, [{ internal_sku: "SKU-1" }, { internal_sku: "SKU-2" }])],
  },
  capable: m.variationCapableAttrs(varSchema).map((a) => a.attribute_id).join(","),
  selection: {
    userProduct: m.defaultVariationDimsForSchema([
      { attribute_id: "PATTERN_NAME", hierarchy: "CHILD_PK", allow_variations: false },
      { attribute_id: "LENGTH", hierarchy: "CHILD_DEPENDENT", allow_variations: false },
      { attribute_id: "ITEM_FACT", hierarchy: "ITEM", allow_variations: false },
      { attribute_id: "PARENT", hierarchy: "PARENT", allow_variations: true },
      { attribute_id: "SIZE_GRID_ROW_ID", hierarchy: "CHILD_PK", allow_variations: true },
      { attribute_id: "LOCKED", hierarchy: "CHILD_PK", read_only: true },
    ], true).join(","),
    legacy: m.defaultVariationDimsForSchema([
      { attribute_id: "COLOR", allow_variations: true },
      { attribute_id: "LENGTH", hierarchy: "CHILD_DEPENDENT", allow_variations: false },
      { attribute_id: "READ_ONLY", allow_variations: true, read_only: true },
    ]).join(","),
    optionalRequired: m.variationAttributeValueRequired({ required: false }, { userProduct: true }),
    officialRequired: m.variationAttributeValueRequired({ required: true }, { userProduct: true }),
    legacyOptional: m.variationAttributeValueRequired({ required: false }),
  },
  selectionCache: (() => {
    const selected = [{ internal_sku: "SKU-1" }, { internal_sku: "SKU-2" }];
    let state = { values: { "SKU-1": { LENGTH: "55 cm" }, "SKU-2": { LENGTH: "" } },
      sources: { "SKU-1": { LENGTH: "manual" }, "SKU-2": { LENGTH: "manual" } }, cache: {} };
    const firstOff = m.toggleVariationAttributeValue({ attributeId: "LENGTH", checked: false,
      selected, existing: state.values, sources: state.sources, cache: state.cache });
    const firstOn = m.toggleVariationAttributeValue({ attributeId: "LENGTH", checked: true,
      selected, existing: firstOff.values, sources: firstOff.sources, cache: firstOff.cache });
    const secondOff = m.toggleVariationAttributeValue({ attributeId: "LENGTH", checked: false,
      selected, existing: firstOn.values, sources: firstOn.sources, cache: firstOn.cache });
    const secondOn = m.toggleVariationAttributeValue({ attributeId: "LENGTH", checked: true,
      selected, existing: secondOff.values, sources: secondOff.sources, cache: secondOff.cache });
    return {
      excludedPayload: JSON.stringify(m.nonEmptyVariationAttributes(firstOff.values["SKU-1"] || {})),
      first: JSON.stringify(firstOn.values),
      second: JSON.stringify(secondOn.values),
      sources: JSON.stringify(secondOn.sources),
      scopeReset: Object.keys(m.scopedVariationAttributeCache({ scope: "account/product/revision/category/mode/package", values: firstOff.cache },
        "other-scope").values).length === 0,
    };
  })(),
  kind: {
    official: m.variationValueKind(varSchema[0]),
    free: m.variationValueKind(varSchema[2]),
    none: m.variationValueKind(null),
    freeEmptyDomain: m.variationValueKind({ attribute_id: "X", domain: [] }),
  },
  dimsUnion: m.variationDimsUnion({ "SKU-2": { TALLA: "S", COLOR: "azul" } }, ["SKU-1", "SKU-2"]).join(","),
  dimsWithoutGridRow: m.variationDimsUnion({ "SKU-1": { SIZE_GRID_ROW_ID: "8174398:1", TALLA: "M" } }, ["SKU-1"]).join(","),
  attrsOf: m.variationAttrsOf({ "SKU-1": { COLOR: "" }, "SKU-2": { TALLA: "S", COLOR: 5 }, "bad key": { X: "1" } }),
  writableGridRow: m.writableVariationAttributes({ SIZE_GRID_ROW_ID: "8174398:1", LOCKED: "x", COLOR: "rojo" }, varSchema),
  gridRowIssues: {
    valid: m.sizeGridRowIssue("8174398", "8174398:1"),
    missing: m.sizeGridRowIssue("8174398", ""),
    format: m.sizeGridRowIssue("8174398", "8174398"),
    mismatch: m.sizeGridRowIssue("8174398", "999:1"),
    noGrid: m.sizeGridRowIssue("", ""),
  },
  gridRowProblemSkus: {
    mixed: m.sizeGridRowProblemSkus("8174398", {
      "SKU-1": { SIZE_GRID_ROW_ID: "8174398:1" },
      "SKU-2": { SIZE_GRID_ROW_ID: "999:1" },
    }, twoMembers),
    noGrid: m.sizeGridRowProblemSkus("", {}, twoMembers),
    fixedBundleMissing: m.sizeGridRowProblemSkus("8174398", {
      "bundle-sale-identity": {},
    }, [{sale_identity: "bundle-sale-identity", internal_sku: null}]),
  },
  userProductGrid: JSON.stringify(userProductGridBody.content.variation_attributes),
  userProductPartial: JSON.stringify(userProductPartialBody.content.variation_attributes),
  skuText: m.skuVariationText(varBody.content.variation_attributes, "SKU-1"),
  values: JSON.stringify(varBody.content.variation_attributes),
  empty: JSON.stringify(m.planDraftBody(goodDraft).content.variation_attributes),
  perSku: JSON.stringify(m.planDraftBody(Object.assign({}, varGoodDraft, { listing_mode: "one_listing_per_sku" })).content.variation_attributes),
  throws: {
    incomplete: (() => { try { varContentPatch({ "SKU-1": { COLOR: "rojo", TALLA: "M" } }); return false; } catch { return true; } })(),
    unknownSku: (() => { try { varContentPatch(Object.assign({}, varGoodDraft.content.variation_attributes, { "SKU-9": { COLOR: "rojo", TALLA: "M" } })); return false; } catch { return true; } })(),
    control: (() => { try { varContentPatch({ "SKU-1": { COLOR: "ro\njo", TALLA: "M" }, "SKU-2": { COLOR: "azul", TALLA: "S" } }); return false; } catch { return true; } })(),
    emptyValue: (() => { try { varContentPatch({ "SKU-1": { COLOR: "", TALLA: "M" }, "SKU-2": { COLOR: "azul", TALLA: "S" } }); return false; } catch { return true; } })(),
    extraDim: (() => { try { varContentPatch({ "SKU-1": { COLOR: "rojo", TALLA: "M" }, "SKU-2": { COLOR: "azul", TALLA: "S", EXTRA: "x" } }); return false; } catch { return true; } })(),
    nonText: (() => { try { varContentPatch({ "SKU-1": { COLOR: 7, TALLA: "M" }, "SKU-2": { COLOR: "azul", TALLA: "S" } }); return false; } catch { return true; } })(),
  },
  review: m.planVariationRows({ listing_mode: "one_listing_with_variations", members: [{ internal_sku: "SKU-1" }], content: { variation_attributes: { "SKU-1": { COLOR: "rojo" } } } }),
  reviewPerSku: m.planVariationRows({ listing_mode: "one_listing_per_sku", members: [{ internal_sku: "SKU-1" }], content: { variation_attributes: { "SKU-1": { COLOR: "rojo" } } } }),
  noGuess: (() => {
    const json = JSON.stringify(m.planDraftBody(varGoodDraft));
    return { noAi: json.indexOf("ai_") === -1, noSecret: json.toLowerCase().indexOf("token") === -1 };
  })(),
};

// ---- hero-versions 响应形状（S7-01x2）：data 必须是数组，非法/缺 data fail-closed ----
const hvMsg = (() => {
  try { m.requireHeroVersions({ data: { id: "x" } }); return ""; } catch (e) { return e.message; }
})();
out.heroVersions = {
  isArray: Array.isArray(m.requireHeroVersions({ data: [{ version_id: "hv1" }] })),
  len: m.requireHeroVersions({ data: ["a", "b"] }).length,
  emptyArray: m.requireHeroVersions({ data: [] }).length,
  missingData: (() => { try { m.requireHeroVersions({}); return false; } catch { return true; } })(),
  objectData: (() => { try { m.requireHeroVersions({ data: { id: "x" } }); return false; } catch { return true; } })(),
  errorPayload: (() => { try { m.requireHeroVersions({ error: { code: "forbidden" } }); return false; } catch { return true; } })(),
  nullData: (() => { try { m.requireHeroVersions({ data: null }); return false; } catch { return true; } })(),
  primitiveData: (() => { try { m.requireHeroVersions({ data: "abc" }); return false; } catch { return true; } })(),
  failureText: hvMsg,
};
console.log(JSON.stringify(out));
"""


def _run_channel_js_facts(tmp_path: Path) -> dict[str, Any]:
    """把 channel.js 复制为 .mjs 并由 Node 执行事实脚本；无 Node 则跳过。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用，跳过 JS 纯函数确定性测试（真实浏览器验收由 Codex 执行）")
    _copy_channel_modules(tmp_path)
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
    return _run_channel_js_facts(tmp_path_factory.mktemp("channel-js-facts"))


def _src() -> str:
    return _JS_PATH.read_text(encoding="utf-8")


def test_default_members_and_attribute_assistance_merge_are_stable(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = _JS_PATH.read_text(encoding="utf-8").replace(
        "/static/js/channel_size_guidance.js?v=size-guidance-ui-v1", "./channel_size_guidance.mjs"
    )
    source, progress_replacements = re.subn(
        r'(["\'])/static/js/channel_progress\.js(?:\?[^"\']*)?\1',
        '"./channel_progress.mjs"', source,
    )
    assert progress_replacements == 1
    (tmp_path / "channel.mjs").write_text(source, encoding="utf-8")
    (tmp_path / "channel_size_guidance.mjs").write_bytes(
        (_JS_PATH.parent / "channel_size_guidance.js").read_bytes()
    )
    (tmp_path / "channel_progress.mjs").write_bytes(
        (_JS_PATH.parent / "channel_progress.js").read_bytes()
    )
    driver = tmp_path / "attribute-ui-assist.mjs"
    driver.write_text(r'''
import * as m from './channel.mjs';
import assert from 'node:assert/strict';

const options=[{internal_sku:'SKU-A',variant_key:'a',variant_id:'v-a'},
  {internal_sku:'SKU-B',variant_key:'b',variant_id:'v-b'}];
const first=m.initializeDefaultMemberSelection({options,initialized:false,defaultPriceFor:sku=>sku==='SKU-A'?'100':''});
assert.equal(first.defaulted,true);
assert.equal(first.initialized,true);
assert.deepEqual(first.selected.map(item=>item.internal_sku),['SKU-A','SKU-B']);
assert.equal(first.selected[0].price,'100');
assert.deepEqual(m.initializeDefaultMemberSelection({selected:first.selected,options,initialized:first.initialized}).selected,
  first.selected,'a second render preserves the initial selection');
const cancelled=m.initializeDefaultMemberSelection({selected:[],options,initialized:true});
assert.deepEqual(cancelled,{selected:[],initialized:true,defaulted:false},'manual full cancellation is not reselected');
const restored=m.initializeDefaultMemberSelection({selected:[{internal_sku:'SKU-B',price:'250'}],options,initialized:true});
assert.deepEqual(restored.selected,[{internal_sku:'SKU-B',price:'250'}],'saved draft membership and prices survive rendering');
assert.deepEqual(m.initializeDefaultMemberSelection({selected:[],options,initialized:false}).selected.map(x=>x.internal_sku),
  ['SKU-A','SKU-B'],'reset for a different product gets the new default');

const schema=[{attribute_id:'MATERIAL',domain:['Microfibra','Algodón'],allow_custom_value:false},
  {attribute_id:'MAIN_MATERIAL',domain:['Microfibra'],allow_custom_value:false},
  {attribute_id:'COMPOSITION',domain:['Algodón'],allow_custom_value:true},
  {attribute_id:'MODEL_YEAR',domain:['2025'],allow_custom_value:true},
  {attribute_id:'MEASURE',value_type:'number_unit',domain:['82 cm'],allow_custom_value:false,value_max_length:32}];
const filled=m.prefillChannelAttributes({schema,existing:{},auto:[],facts:{material:'microfibra',model_year:'2026'},mode:'one_listing_per_sku'});
assert.equal(filled.values.MATERIAL,'Microfibra','material facts map to the official canonical value');
assert.equal(filled.values.MAIN_MATERIAL,'Microfibra','known official material aliases do not block legal values');
assert.equal(filled.values.COMPOSITION,'','composition is not inferred from an unrelated material fact');
assert.equal(filled.values.MODEL_YEAR,'2026','official allow_custom_value permits an out-of-domain fact');
assert.equal(m.attributeUsesEditableText(schema[3]),true,'allow_custom_value keeps a domain-backed attribute editable');
assert.equal(m.attributeUsesEditableText(schema[4]),false,'official allow_custom_value=false remains authoritative for number_unit');
assert.equal(m.attributeUsesEditableText({...schema[4],allow_custom_value:true}),true,'an explicitly custom number_unit remains editable');
assert.equal(m.attributeTextMaxLength(schema[4]),32,'official maximum length is honored');
assert.equal(m.attributeTextMaxLength({value_max_length:5000}),2000,'UI length limits stay within its existing safety cap');
assert.equal(m.attributeLabelText({attribute_id:'PATTERN_NAME',name:'Patrón'}),'Patrón PATTERN_NAME（可选）',
  'unknown semantic IDs use the official name and ID');
assert.equal(m.attributeShortLabel('PATTERN_NAME',{attribute_id:'PATTERN_NAME',name:'Patrón'}),'Patrón PATTERN_NAME',
  'short variation labels can include the official name while keeping the ID');
assert.equal(m.attributeUsesEditableText({attribute_id:'COLOR',domain:['rojo'],allow_custom_value:false}),false,
  'closed official enumerations remain restricted');

const variationSchema=[
  {attribute_id:'COLOR',allow_variations:true,domain:['Rojo','Azul'],allow_custom_value:false},
  {attribute_id:'SIZE',allow_variations:true,domain:['S','M','L'],allow_custom_value:false},
  {attribute_id:'COLOR_PRINCIPAL',allow_variations:true,domain:['Rojo'],allow_custom_value:false},
  {attribute_id:'PATTERN_NAME',allow_variations:true,domain:['Rayas'],allow_custom_value:true},
  {attribute_id:'MODEL_YEAR',allow_variations:true,domain:['2025'],allow_custom_value:true},
  {attribute_id:'SIZE_GRID_ROW_ID',allow_variations:true,allow_custom_value:true},
];
const variationOptions=[
  {internal_sku:'SKU-A',variant_key:'rayas-M',dimensions:{color:'rojo',size:'m',color_principal:'ROJO',model_year:'2026',size_grid_row_id:'99:1'}},
  {internal_sku:'SKU-B',variant_key:'sin-patron-L',dimensions:{color:'Verde',size:'L'}},
];
const dimensionPrefill=m.prefillVariantAttributesFromDimensions({schema:variationSchema,
  dims:variationSchema.map(attr=>attr.attribute_id),selected:options,options:variationOptions});
assert.deepEqual(dimensionPrefill.values['SKU-A'],{COLOR:'Rojo',SIZE:'M',COLOR_PRINCIPAL:'Rojo',MODEL_YEAR:'2026'},
  'SKU dimensions canonicalize closed values and permit official custom values without guessing grid row or pattern');
assert.deepEqual(dimensionPrefill.values['SKU-B'],{SIZE:'L'},
  'a closed-domain mismatch stays blank while valid SKU dimensions are prefetched');
assert.deepEqual(dimensionPrefill.sources['SKU-A'],{COLOR:'product',SIZE:'product',COLOR_PRINCIPAL:'product',MODEL_YEAR:'product'},
  'dimension prefill records 商品库 as the source');
const colorOptions=[{internal_sku:'A',style_name:'Santa',dimensions:{color:'rojo',size:'one_size'}},
 {internal_sku:'B',style_name:'Estrellas',dimensions:{color:'rojo',size:'one_size'}}];
const colorSchema=[{attribute_id:'COLOR',allow_variations:true,allow_custom_value:true,domain:['Rojo']},
 {attribute_id:'MAIN_COLOR',allow_variations:true,allow_custom_value:false,domain:['Rojo']}];
const distinguished=m.prefillVariantAttributesFromDimensions({schema:colorSchema,dims:['COLOR','MAIN_COLOR'],
 selected:colorOptions,options:colorOptions});
assert.equal(distinguished.values.A.COLOR,'Rojo · Santa');
assert.equal(distinguished.values.B.COLOR,'Rojo · Estrellas');
assert.equal(distinguished.values.A.MAIN_COLOR,'Rojo');
assert.equal(m.mergeVariantAttributes({schema:colorSchema,dims:['COLOR'],selected:[{internal_sku:'A',variant_key:'a'}],
 existing:distinguished.values,sources:distinguished.sources,suggestions:{a:{COLOR:'Rojo'}}}).values.A.COLOR,
 'Rojo · Santa','AI cannot undo a factual distinguishing style label');

const differentSizes=colorOptions.map((o,i)=>({...o,dimensions:{color:'rojo',size:i?'L':'M'}}));
assert.equal(m.prefillVariantAttributesFromDimensions({schema:colorSchema,dims:['COLOR'],selected:differentSizes,
 options:differentSizes}).values.A.COLOR,'Rojo','same color at different sizes is valid');
const refined=m.mergeVariantAttributes({schema:[{attribute_id:'COLOR',allow_variations:true,allow_custom_value:true}],
  dims:['COLOR'],selected:[{internal_sku:'A',variant_key:'a'},{internal_sku:'B',variant_key:'b'},{internal_sku:'C',variant_key:'c'}],
  existing:{A:{COLOR:'Rojo'},B:{COLOR:'Mi rojo'},C:{COLOR:'Rojo publicado'}},
  sources:{A:{COLOR:'product'},B:{COLOR:'manual'},C:{COLOR:'published_listing'}},
  suggestions:{a:{COLOR:'Rojo Santa'},b:{COLOR:'Rojo Santa'},c:{COLOR:'Rojo Santa'}}});
assert.equal(refined.values.A.COLOR,'Rojo Santa','custom color can refine unconfirmed product prefill');
assert.equal(refined.values.B.COLOR,'Mi rojo','manual color is preserved');
assert.equal(refined.values.C.COLOR,'Rojo publicado','published source is preserved');
const protectedPrefill=m.prefillVariantAttributesFromDimensions({schema:variationSchema,
  dims:variationSchema.map(attr=>attr.attribute_id),selected:options,options:variationOptions,
  existing:{'SKU-A':{COLOR:'',SIZE:'L',PATTERN_NAME:'Rayas'}},
  sources:{'SKU-A':{COLOR:'manual',SIZE:'ai',PATTERN_NAME:'ai'}}});
assert.deepEqual(protectedPrefill.values['SKU-A'],{COLOR:'',SIZE:'L',PATTERN_NAME:'Rayas',COLOR_PRINCIPAL:'Rojo',MODEL_YEAR:'2026'},
  'manual clear and filled AI values remain protected while missing facts can be prefetched');
assert.equal(protectedPrefill.sources['SKU-A'].COLOR,'manual');
assert.equal(protectedPrefill.sources['SKU-A'].SIZE,'ai');
assert.equal(protectedPrefill.sources['SKU-A'].PATTERN_NAME,'ai');

const userProductSchema=[
  {attribute_id:'PATTERN_NAME',hierarchy:'CHILD_PK',allow_variations:false,domain:['Rayas','Lunares'],allow_custom_value:true},
  {attribute_id:'LENGTH',hierarchy:'CHILD_DEPENDENT',allow_variations:false,value_type:'number_unit',allow_custom_value:true},
  {attribute_id:'SALE_FORMAT',hierarchy:'CHILD_PK',allow_variations:false,domain:['Pack','Unidad'],allow_custom_value:false},
  {attribute_id:'UNITS_PER_PACK',hierarchy:'CHILD_PK',allow_variations:false,value_type:'number_unit',allow_custom_value:true},
  {attribute_id:'ITEM_FACT',hierarchy:'ITEM',allow_variations:false,allow_custom_value:true},
];
const userProductSelected=[{internal_sku:'SKU-A',variant_key:'a'},{internal_sku:'SKU-B',variant_key:'b'}];
const userPrefill=m.prefillVariantAttributesFromDimensions({schema:userProductSchema,dims:['LENGTH'],selected:userProductSelected,
  options:userProductSelected.map((item)=>({...item,dimensions:{LENGTH:'55 cm'}})),userProduct:true});
assert.deepEqual(userPrefill.values,{'SKU-A':{LENGTH:'55 cm'},'SKU-B':{LENGTH:'55 cm'}},
  'User Product CHILD_DEPENDENT dimensions prefill despite allow_variations=false');
assert.deepEqual(m.prefillVariantAttributesFromDimensions({schema:userProductSchema,dims:['LENGTH'],selected:userProductSelected,
  options:userProductSelected.map((item)=>({...item,dimensions:{LENGTH:'55 cm'}}))}).values,{},
  'traditional mode does not use hierarchy-only dimension facts');
const userPattern=m.mergeVariantAttributes({schema:userProductSchema,dims:['PATTERN_NAME'],selected:userProductSelected,
  suggestions:{a:{PATTERN_NAME:'Rayas'},b:{PATTERN_NAME:'Lunares'}},userProduct:true});
assert.deepEqual(userPattern.values,{'SKU-A':{PATTERN_NAME:'Rayas'},'SKU-B':{PATTERN_NAME:'Lunares'}},
  'User Product CHILD_PK per-SKU AI suggestions apply even when allow_variations is false');
assert.deepEqual(m.mergeVariantAttributes({schema:userProductSchema,dims:['PATTERN_NAME'],selected:userProductSelected,
  suggestions:{a:{PATTERN_NAME:'Rayas'},b:{PATTERN_NAME:'Lunares'}}}).filled,[],
  'legacy accounts do not gain User Product hierarchy dimensions');
assert.deepEqual(m.unappliedVariantSuggestions({schema:userProductSchema,dims:['PATTERN_NAME'],selected:userProductSelected,
  suggestions:{a:{PATTERN_NAME:'Rayas'},b:{PATTERN_NAME:'Lunares'}},userProduct:true}),[],
  'valid User Product hierarchy suggestions are not left pending');
const sharedLength=m.mergeSharedAttributeToVariants({attributeId:'LENGTH',value:'55 cm',source:'ai',selected:userProductSelected,
  existing:{'SKU-A':{LENGTH:'old manual'},'SKU-B':{LENGTH:''}},
  sources:{'SKU-A':{LENGTH:'manual'},'SKU-B':{LENGTH:'manual'}}});
assert.deepEqual(sharedLength.values,{'SKU-A':{LENGTH:'old manual'},'SKU-B':{LENGTH:''}},
  'shared product suggestions preserve manual SKU values and explicit clears');
assert.deepEqual(sharedLength.conflicts.map((item)=>item.sku),['SKU-A','SKU-B'],
  'a differing manual SKU value or explicit clear is surfaced for review');
const packageRows=m.mergeSharedAttributeToVariants({attributeId:'UNITS_PER_PACK',value:'12',source:'packaging',
  selected:userProductSelected,existing:{'SKU-A':{UNITS_PER_PACK:'99'},'SKU-B':{UNITS_PER_PACK:'4'}},
  sources:{'SKU-A':{UNITS_PER_PACK:'ai'},'SKU-B':{UNITS_PER_PACK:'manual'}},authoritative:true});
assert.deepEqual(packageRows.values,{'SKU-A':{UNITS_PER_PACK:'12'},'SKU-B':{UNITS_PER_PACK:'4'}},
  'fixed packaging values replace model values but preserve conflicting manual SKU values');
assert.deepEqual(packageRows.conflicts.map((item)=>item.sku),['SKU-B'],
  'packaging/manual conflicts are reported rather than silently overwritten');

const merged=m.mergeOptionalAttributes({schema:[schema[0],schema[2],schema[3]],suggestions:{
  MATERIAL:'microfibra',MODEL_YEAR:'2030',MEASURE:'83 cm'}});
assert.deepEqual(merged.values,{MATERIAL:'Microfibra',MODEL_YEAR:'2030'},
  'suggestions normalize legal official values and allow custom values; a closed number_unit domain still validates');
assert.deepEqual(merged.filled,['MATERIAL','MODEL_YEAR'],'product merge reports only suggestions that were actually applied');
const factual=m.mergeOptionalAttributes({schema:[schema[0]],existing:{MATERIAL:'Algodón'},
  sources:{MATERIAL:'product'},suggestions:{MATERIAL:'Microfibra'}});
assert.equal(factual.values.MATERIAL,'Algodón','known product facts remain protected from a later model suggestion');
const emptyPrefill=m.mergeOptionalAttributes({schema:[schema[0]],existing:{MATERIAL:''},
  sources:{MATERIAL:'missing'},suggestions:{MATERIAL:'Microfibra'}});
assert.equal(emptyPrefill.values.MATERIAL,'Microfibra','a missing deterministic prefill does not lock out an evidence suggestion');
const customUnit=m.mergeOptionalAttributes({schema:[{attribute_id:'MEASURE',value_type:'number_unit',domain:['82 cm'],allow_custom_value:true}],
  suggestions:{MEASURE:'83 cm'}});
assert.deepEqual(customUnit.values,{MEASURE:'83 cm'});
const variants=m.mergeVariantAttributes({schema:[{attribute_id:'MATERIAL',allow_variations:true,
  domain:['Microfibra'],allow_custom_value:false}],dims:['MATERIAL'],
  selected:[{internal_sku:'SKU-A',variant_key:'a'}],suggestions:{a:{MATERIAL:'microfibra'}}});
assert.equal(variants.values['SKU-A'].MATERIAL,'Microfibra','SKU suggestions use the canonical legal domain value');
assert.deepEqual(variants.filled,[{sku:'SKU-A',attributeId:'MATERIAL'}],'variant merge reports applied SKU attributes');
assert.deepEqual(m.unappliedVariantSuggestions({schema:[{attribute_id:'MATERIAL',allow_variations:true,
  domain:['Microfibra'],allow_custom_value:false}],dims:['MATERIAL'],selected:[{variant_key:'a'}],
  options:[{variant_key:'a',internal_sku:'SKU-A'}],suggestions:{a:{MATERIAL:'microfibra'}}}),[],
  'legal canonical values are not reported as unapplied');
const appliedVariantCounts=m.mergeVariantAttributes({schema:[{attribute_id:'PATTERN_NAME',allow_variations:true,
  domain:['Rayas'],allow_custom_value:true}],dims:['PATTERN_NAME'],
  selected:[{internal_sku:'SKU-A',variant_key:'a'},{internal_sku:'SKU-B',variant_key:'b'}],
  suggestions:{a:{PATTERN_NAME:'Rayas'},b:{PATTERN_NAME:'Rayas'}}});
assert.equal(appliedVariantCounts.filled.length,2,'two accepted SKU suggestions count separately');
const lockedVariantCounts=m.mergeVariantAttributes({schema:[{attribute_id:'PATTERN_NAME',allow_variations:true,
  domain:['Rayas'],allow_custom_value:true}],dims:['PATTERN_NAME'],
  selected:[{internal_sku:'SKU-A',variant_key:'a'},{internal_sku:'SKU-B',variant_key:'b'}],
  existing:{'SKU-A':{PATTERN_NAME:'Rayas'},'SKU-B':{PATTERN_NAME:''}},
  sources:{'SKU-A':{PATTERN_NAME:'product'},'SKU-B':{PATTERN_NAME:'manual'}},
  suggestions:{a:{PATTERN_NAME:'Rayas'},b:{PATTERN_NAME:'Rayas'}}});
assert.deepEqual(lockedVariantCounts.filled,[],'locked or manually cleared SKU values do not count as applied suggestions');
assert.equal(m.optionalAttributeSummaryText({source:'文本辅助',productCount:1,variantCount:2}),
  '文本辅助已填商品级属性 1 项、SKU 规格属性 2 项（请核对）');
assert.equal(m.optionalAttributeSummaryText({source:'文本辅助',productCount:0,variantCount:1,pending:2}),
  '文本辅助已填商品级属性 0 项、SKU 规格属性 1 项，待补 2 项（请复核）');
const patternRows={A:{COLOR:'Negro',SIZE:'M',PATTERN_NAME:'Rayas',GTIN:'100'},
  B:{COLOR:'Negro',SIZE:'M',PATTERN_NAME:'Lunares',GTIN:'200'},
  C:{COLOR:'Negro',SIZE:'M',PATTERN_NAME:'Rayas',GTIN:'300'}};
assert.deepEqual([...m.duplicateColorSkus(patternRows,[{internal_sku:'A'},{internal_sku:'B'}])],[],
  'different official patterns make distinct same-color/size variants');
assert.deepEqual([...m.duplicateColorSkus(patternRows,[{internal_sku:'A'},{internal_sku:'C'}])].sort(),['A','C'],
  'GTIN does not disguise two otherwise identical variant combinations');
''', encoding="utf-8")
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr

    src = _JS_PATH.read_text(encoding="utf-8")
    assert "const editableText = attributeUsesEditableText(attr);" in src
    assert "const editableText = attributeUsesEditableText(schema);" in src
    assert "memberSelectionInitialized = true;" in src[src.index("  function fromPlanView("):src.index("  async function initResume(")]
    request_body = src[src.index("  async function requestOptionalAttributes("):src.index("  //: 隐藏变体属性区")]
    loading_index = request_body.index("let requestId = state.optionalAi.request;")
    guarded_render_index = request_body.index("try {", loading_index)
    assert request_body.index("paintCategoryAttributes($(\"category-attributes\"));", guarded_render_index) > guarded_render_index
    assert request_body.index("applyVariantAiSuggestions();", guarded_render_index) > guarded_render_index
    assert "for (const id of state.variationDims)" in request_body
    assert "mergeSharedAttributeToVariants({" in request_body
    unfilled_body = request_body[request_body.index("const unfilled = {};"):request_body.index("const filledProduct =")]
    assert "state.variationDims.includes(attr.attribute_id)" in unfilled_body
    assert "variantEligibleSet.has(attr)" not in unfilled_body


def _code_only() -> str:
    src = _src()
    src = re.sub(r"/\*[\s\S]*?\*/", "", src)
    src = re.sub(r"//[^\n]*", "", src)
    return src


def test_channel_js_exists_and_is_es_module() -> None:
    assert _JS_PATH.exists()
    src = _src()
    assert src.startswith("/*")
    assert "export function" in src
    # 顶层无 DOM 副作用；浏览器初始化以 typeof document 守卫
    assert 'if (typeof document !== "undefined")' in src
    assert 'document.addEventListener("DOMContentLoaded", initChannelPage)' in src


def test_channel_js_no_innerhtml_no_external_urls() -> None:
    src = _code_only()
    for token in ("innerHTML", "outerHTML", "insertAdjacentHTML",
                  "document.write", "eval(", "new Function",
                  "http://", "https://", "//cdn."):
        assert token not in src, f"channel.js 代码禁止出现：{token}"
    assert "错误代码 ${codes.join" in src
    assert "text: detail" in src
    # 只使用本地 ES Module（路径前缀 /static/ 与相对 /api 均不含外链协议）
    assert "/static/js/channel.js" not in src  # 模块自身不引用自己
    assert "encodeURIComponent(" in src


def test_listing_snapshot_moderation_is_rendered_as_readable_text() -> None:
    src = _code_only()
    assert 'filter(([key]) => !key.startsWith("moderation."))' in src
    assert 'hasOwnProperty.call(moderation, "moderation.query_status")' in src
    assert "官方原因原文" in src
    assert "官方办法" in src
    assert "查看平台命中位置" in src
    assert "这不表示商品已通过审核" in src
    assert "当前链接在线；平台未提供可查询的审核原因记录。" in src
    assert 'moderation["moderation.error_code"] === "not_found"' in src
    assert "审核信息查询时间" in src
    assert "审核信息错误代码" in src
    assert 'code === "domain"' in src


def test_channel_listing_not_found_moderation_dom_contract(tmp_path: Path) -> None:
    """活动链接审核 not_found 用中性提示，历史原因仍清楚标为历史。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不可用，跳过 channel.js DOM 合同（真实浏览器验收由 Codex 执行）")
    module = _copy_channel_modules(tmp_path)
    module.write_text(module.read_text(encoding="utf-8") + "\nexport { renderSnapshot };\n", encoding="utf-8")
    driver = r'''
import assert from "node:assert/strict";
class N {
  constructor(tag="div", text="") { this.tagName=tag.toUpperCase(); this.children=[]; this.attrs={}; this._text=text; this.nodeType=1; }
  append(...nodes) { for(const node of nodes) { node.parentNode=this; this.children.push(node); } }
  replaceChildren(...nodes) { this.children=[]; this._text=""; this.append(...nodes); }
  set textContent(value) { this._text=String(value); this.children=[]; }
  get textContent() { return this._text+this.children.map(n=>n.textContent).join(""); }
  set className(value) { this.attrs.class=String(value); }
  setAttribute(key,value) { this.attrs[key]=String(value); }
  matches(selector) { return selector.startsWith(".") && (this.attrs.class||"").split(/\s+/).includes(selector.slice(1)); }
  descendants() { return this.children.flatMap(n=>[n,...n.descendants()]); }
  querySelector(selector) { return this.descendants().find(n=>n.matches(selector))||null; }
}
globalThis.document={createElement:tag=>new N(tag),createTextNode:value=>{const n=new N("text",String(value));n.nodeType=3;return n;},addEventListener(){}};
const {renderSnapshot}=await import("./channel.mjs");
const host=new N(); renderSnapshot(host,{values:{channel_status:"active","moderation.query_status":"failed","moderation.error_code":"not_found","moderation.count":0,"moderation.queried_at":"2026-10-09T02:00:00Z"}});
assert.match(host.textContent,/当前链接在线；平台未提供可查询的审核原因记录/); assert.match(host.textContent,/审核信息查询时间/); assert.doesNotMatch(host.textContent,/通过审核/);
const technical=host.querySelector(".snapshot-moderation-tech"); assert.ok(technical); assert.match(technical.textContent,/not_found/);
const history=new N(); renderSnapshot(history,{stale:true,values:{channel_status:"active","moderation.query_status":"failed","moderation.error_code":"not_found","moderation.count":1,"moderation.is_stale":1,"moderation.queried_at":"2026-10-09T02:00:00Z","moderation.observed_at":"2026-10-08T02:00:00Z","moderation.0.reason":"Synthetic historical reason"}});
assert.match(history.textContent,/审核原因查询失败；以下为历史原因/); assert.match(history.textContent,/历史原因记录时间/); assert.match(history.textContent,/Synthetic historical reason/);
const paused=new N(); renderSnapshot(paused,{values:{status:"paused",channel_status:"active","moderation.query_status":"failed","moderation.error_code":"not_found","moderation.count":0}});
assert.doesNotMatch(paused.textContent,/当前链接在线/);
const forbidden=new N(); renderSnapshot(forbidden,{values:{status:"active",channel_status:"active",sub_status:"forbidden","moderation.query_status":"failed","moderation.error_code":"not_found","moderation.count":0}});
assert.doesNotMatch(forbidden.textContent,/当前链接在线/);
console.log("channel moderation not_found DOM ok");
'''
    driver_path = tmp_path / "driver.mjs"
    driver_path.write_text(driver, encoding="utf-8")
    proc = subprocess.run([node, str(driver_path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"channel.js moderation DOM contract failed:\n{proc.stdout}\n{proc.stderr}"
    assert "channel moderation not_found DOM ok" in proc.stdout


def test_channel_js_api_and_media_paths_controlled() -> None:
    src = _src()
    for needle in ('/api/v1/channel/overview', '/api/v1/channel/accounts/',
                   '/api/v1/channel/listings/', '/api/v1/channel/prices',
                   '/api/v1/channel/ai/suggestions', '/api/v1/channel/jobs/',
                   '/api/v1/channel/plans/',
                   '/api/v1/products/', '/api/v1/products/catalog',
                   '/media-workspace', '/hero-versions'):
        assert needle in src, needle
    assert "encodeURIComponent(accountKey)" in src
    assert "encodeURIComponent(listingKey)" in src
    assert "encodeURIComponent(productKey)" in src
    assert "apiErrorZh(payload)" in src
    assert 'X-CSRF-Token' in src
    assert "Idempotency-Key" in src
    assert 'readMeta("csrf-token")' in src
    assert 'readMeta("app-can-write")' in src
    assert 'readMeta("app-can-publish")' in src
    assert "textContent" in src


def test_selected_packaging_remains_authoritative_after_schema_and_ai_updates(facts: dict[str, Any]) -> None:
    assert facts["packagingAttributeAuthority"] == {
        "aiCannotOverrideUnits": True,
        "aiCannotOverrideFormat": True,
        "fillsAfterAttributeReset": True,
        "ignoresInvalidQuantity": True,
    }
    src = _src()
    autofill = src[src.index("function autoFillAttributesFromProduct"):src.index("//: 清除全部商品级属性状态")]
    merge_start = src.index("const result = mergeOptionalAttributes({")
    ai_merge = src[merge_start:src.index("const reviewRequiredAttributes", merge_start)]
    assert "applyPackagingAttributeValues();" in autofill
    assert "applyPackagingAttributeValues();" in ai_merge


def test_channel_js_writes_have_idempotency_and_busy_guard() -> None:
    src = _code_only()
    # 写请求统一带每次用户意图唯一幂等键；提交中禁用写控件（防重复提交）
    assert "headers[\"Idempotency-Key\"]" in src
    assert "state.inFlight" in src
    assert "setControlsBusy(true)" in src
    # 不为空跑自动重试：轮询上限存在，UNKNOWN 不自动重发
    assert "autoAttempts" in src
    # 服务端动态正文/secret 不上屏
    assert 'ERROR_FALLBACK_TEXT' in src


def test_channel_js_plan_save_normalizes_through_plan_draft_body() -> None:
    """防回归：保存/确认的 POST/PATCH 必须把 collectDraftInput 的输出先经唯一
    planDraftBody 归一化（数值字段→number）再发送；不得直接把 DOM 收集的原始草稿
    （字符串数值）当请求体提交给后端（后端严格整数合同不放宽）。"""
    src = _src()
    assert "const raw = collectDraftInput();" in src
    assert "const body = planDraftBody(raw);" in src
    # POST（新建）与 PATCH（恢复草稿）都发送归一化后的 body，而非原始 draft。
    assert re.search(r'const payload = await apiFetch\(CHANNEL_API\.plans\(\), \{\s*method: "POST", body,', src)
    assert ('const payload = await apiFetch(CHANNEL_API.plan(state.planId), { method: "PATCH", body });' in src)
    assert "body: draft" not in src, "不得把 collectDraftInput 原始输出直接当请求体发送"


def test_plan_wizard_offers_listing_copy_assist_without_vlm_warning() -> None:
    """类目搜索词与文案辅助分开；文案仅基于正式事实给可编辑草稿。"""
    app = build_app()
    for user in ("bob", "peter"):
        with client_for(app, user) as client:
            for url in (URLS["plan_resume"], URLS["plan_new"]):
                text = client.get(url).text
                assert 'id="content-ai-title"' not in text
                assert 'id="content-ai-description"' not in text
                assert "VLM 建议标题" not in text
                assert "VLM 建议描述" not in text
                # 类目搜索词仍可辅助；文案入口单独说明，不显示已过时的禁用提示。
                assert 'id="category-ai-suggest"' in text
                assert "补充搜索词建议" in text
                assert 'id="plan-copy-optimize"' in text
                assert "AI 草稿可直接编辑" in text
                assert "不通过 VLM" not in text


def test_channel_js_ai_only_category_search_term() -> None:
    """channel.js 源码级防回归：VLM 请求只允许 category_search_term，无 title/description
    的 VLM 触发与处理分支。"""
    src = _src()
    for token in ('"content-ai-title"', '"content-ai-description"',
                  'kind === "title"', 'kind === "description"',
                  'requestAiSuggestion("title"', 'requestAiSuggestion("description"',
                  '"title", "plan-title-input"', '"description", "plan-description-input"'):
        assert token not in src, f"channel.js 不应再包含 VLM 辅助 title/description：{token}"
    assert 'kind !== "category_search_term"' in src
    assert "VLM 只辅助类目搜索词" in src
    assert 'addEventListener("click", requestAiSuggestion)' in src


def test_category_candidates_render_verified_breadcrumb_or_explicit_fallback() -> None:
    src = _code_only()
    assert 'candidate.path_status === "verified"' in src
    assert 'candidate.path_from_root.map((part) => part.name).join(" › ")' in src
    assert "类目路径暂未取得，请核对后选择" in src
    assert 'text: candidate.category_id' in src
    assert 'category-fixed-audience' in src
    template = (Path(__file__).resolve().parents[1]
                / "src" / "commerce_ops" / "web" / "templates" / "listing_plan.html").read_text(encoding="utf-8")
    assert 'id="category-search-loading"' in template
    assert "正在查询官方类目路径…" in template
    assert 'role="status"' in template
    css = _CSS_PATH.read_text(encoding="utf-8")
    assert ".category-search-loading[hidden] { display: none; }" in css


def test_category_search_discards_stale_replies_and_blocks_candidate_selection_while_busy() -> None:
    src = _code_only()
    assert "let categorySearchRequest = 0" in src
    assert "request !== categorySearchRequest" in src
    assert 'q !== ($("category-search-input").value || "").trim()' in src
    assert 'accountKey !== state.targetAccountKey' in src
    assert 'if (request === categorySearchRequest)' in src
    assert "node.disabled = busy" in src
    assert "if (state.categorySearchBusy || state.categoryRecommendationBusy || state.categorySearchTermSuggestionBusy) return" in src
    assert 'addEventListener("input", invalidateCategorySearch)' in src


def test_category_recommendation_is_revision_bound_explicit_and_stale_safe() -> None:
    src = _code_only()
    assert 'categoryRecommendation: () => `/api/v1/channel/ai/category-recommendation`' in src
    assert 'return { channel_account_key, product_key, source_revision_id, search_terms: normalizeCategorySearchTerms(search_terms) }' in src
    assert 'search_terms' in src and 'at most 12 search terms are supported' in src
    assert 'apiFetch(CHANNEL_API.categoryRecommendation(), { method: "POST", body: batchBody })' in src
    assert "function normalizeCategoryRecommendationTerms" in src
    assert "function categoryRecommendationBatches" in src
    assert "mergeCategoryRecommendationBatchResults(batchResults, revision, isParisTarget())" in src
    assert "推荐不一致" in src and "部分关键词批次查询失败" in src
    assert 'headers["X-CSRF-Token"] = readMeta("csrf-token")' in src
    assert 'data.source_revision_id !== revision' in src
    assert 'request !== categoryRecommendationRequest' in src
    assert 'productKey === state.targetProductKey' in src
    assert 'revision === state.targetRevision' in src
    assert 'searchTermsSignature === JSON.stringify' in src
    assert 'addEventListener("input", invalidateCategoryRecommendation)' in src
    assert 'node.disabled = busy' in src
    assert 'state.categoryRecommendationBusy' in src
    # The recommendation renderer only writes a proposed id; category selection happens
    # from an explicit confirmation click and uses the existing Schema/selection path.
    paint = src[src.index("function paintCategoryRecommendation"):src.index("async function requestCategoryRecommendation")]
    assert 'await selectCategory(candidate)' in paint
    request = src[src.index("async function requestCategoryRecommendation"):src.index("function variationAreaEnabled")]
    assert "selectCategory(" not in request
    assert "evidence_preview_id" not in request and "source_description" not in request
    assert "类目推荐暂不可用；现有官方候选仍可手动选择。" in request
    assert "类目推荐暂不可用；可调整关键词后手动搜索官方类目。" in request
    assert "clearNode(result)" not in request

    template = (Path(__file__).resolve().parents[1]
                / "src" / "commerce_ops" / "web" / "templates" / "listing_plan.html").read_text(encoding="utf-8")
    assert 'id="category-ai-recommend"' in template and 'data-ai-role="1">分析推荐类目' in template
    assert 'id="category-adjustment-panel"' in template
    assert '<summary>手动搜索官方类目 / 调整关键词 / 比较候选</summary>' in template
    assert 'id="category-current-summary"' in template
    assert 'void requestAiSuggestion({ auto: true })' not in src
    assert 'id="category-recommendation-terms"' in template
    assert '每行完整短语作为一个词，系统按每批最多 12 词依次查询。每词最多 200 字。' in template
    assert '公开同款参考当前不可用；这不会阻止类目推荐或计划填写。' in template
    assert '搜索建议与类目推荐仅供参考，确认后才应用正式类目' in template
    assert '逐词查询结果' in src and '来源关键词：' in src
    assert 'categorySearchFailureMessage(row.reason)' in src
    assert 'const CATEGORY_SEARCH_FAILURE_LABELS' in src
    assert '有效建议词已加入逐词查询框' in src
    assert 'clearAiSuggestedCategoryTerms();' in src
    assert 'clearAllCategoryRecommendationTerms();' in src
    assert 'appendAiSuggestedCategoryTerms(suggestions)' in src
    assert 'disabled: state.categorySearchBusy || state.categoryRecommendationBusy || isRecommended || isParisLeaf' in src
    candidate_start = src.index("function paintCandidates(")
    candidate_end = src.index("function paintCategoryRecommendation(", candidate_start)
    candidate_renderer = src[candidate_start:candidate_end]
    assert 'if (isParisTarget()) {\n      paintParisFamilyOptions(candidates, searchedAt, recommendedCategoryId);\n      return;' in candidate_renderer
    assert 'item.addEventListener("change", () =>' in candidate_renderer
    assert 'if (state.categorySearchBusy || isRecommended || isParisLeaf) return;' in candidate_renderer
    assert 'else void selectCategory(candidate);' in candidate_renderer
    assert 'selectCategory(candidate);' in candidate_renderer
    paris_picker = src[src.index("function paintParisFamilyOptions("):src.index("function syncParisCategoryControls(")]
    assert '"paris-family-option"' in paris_picker
    assert 'void selectParisFamily(family)' in paris_picker
    assert 'family.leaves.length' in paris_picker
    assert 'parisFamilyCandidateRows = rows;' in paris_picker
    assert 'parisFamilyCandidateRows, parisFamilyCandidateSearchTime, state.categoryRecommendationId' in src
    assert 'function focusParisCategoryAssistance()' in src
    focus = src[src.index("function focusParisCategoryAssistance("):src.index("function paintParisFamilyOptions(")]
    assert 'const target = $("category-attributes") || $("plan-category-block")' in focus
    assert 'selectable.length === 1' in src and '唯一可发布具体类目已自动选中' in src
    assert 'selectableCount > 1 && !category ? " 请选择下方具体类目以继续。"' in src
    assert 'productAttributes.hidden = paris && !state.parisClassification' in src
    assert 'variantAttributes.hidden = !paris || !state.parisClassification' in src
    assert 'state.parisCategoriesStatus === "loading" ? " is-loading"' in src
    assert 'confirm.textContent = paris ? "家族与类目已采用" : "已使用该类目"' in src
    assert "async function confirmParisRecommendation(candidate)" in src
    assert 'item?.category_id === candidate.category_id' in src
    assert 'item.is_selectable === true' in src
    assert 'selection.status === "failed"' in src
    assert 'omissions.family_catalog_truncated' in src
    assert 'omissions.family_selection_truncated' in src
    assert 'omissions.leaf_limit_reached' in src
    assert 'omissions.tree_failures' in src
    assert 'state.parisVariantSelectionInitialized' in src
    assert 'function prefillParisVariantFacts()' in src
    assert 'function prefillParisBrand()' in src
    assert 'function parisSkuVariationText(attrs, sku)' in src
    assert 'parisSkuVariationText(body.content.variation_attributes, member.internal_sku)' in src
    assert 'skuVariationText(body.content.variation_attributes, member.internal_sku)' in src
    assert 'attr.allow_variations !== false' in src
    assert 'searchParisAttributeValues(attr, input.value, 25)' in src
    assert 'candidate_retrieval_incomplete: "官方选项匹配未完成，可重试"' in src
    assert 'const longDescription = descriptions.filter((attr) => /^descripcion larga(?: emocional)?$/iu.test(parisFactName(attr.name)))' in src
    assert 'if (typeof productBrand === "string" && productBrand.trim() && !mappedProductBrand)' in src
    assert 'state.parisDescriptionAttributeId = preferredDescription.attribute_id' in src
    assert 'parisProductSchema.find((item) => item && item.read_only !== true' in src
    assert 'if (isParisTarget()) return;' not in request
    assert 'candidate.category_id !== state.categoryRecommendationId' in src
    assert 'id="category-recommendation-loading"' in template
    assert "正在分析商品事实并推荐官方类目…" in template
    assert 'id="category-recommendation-result"' in template
    assert 'id="paris-family-picker"' in template and 'id="paris-family-search"' in template
    assert 'id="paris-family-options"' in template and 'id="paris-category-next-step"' in template
    assert '下一步：审核类目辅助结果' in template
    assert '核对自动填写的属性、标题和描述' in template
    assert '核对辅助填写' in template
    assert template.index('id="paris-variant-attributes"') > template.index('id="category-attributes"')
    assert template.index('id="category-recommendation-result"') < template.index('id="paris-classification"')
    assert 'id="plan-title-input"' in template and 'id="plan-description-input"' in template
    css = _CSS_PATH.read_text(encoding="utf-8")
    assert ".category-candidate-recommended" in css
    assert ".category-recommendation-result[hidden] { display: none; }" in css
    assert ".category-adjustment-panel > summary" in css
    app_css = (Path(__file__).resolve().parents[1]
               / "src" / "commerce_ops" / "web" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    assert ".paris-family-options {" in app_css and "max-height: 15rem;" in app_css and "overflow-y: auto;" in app_css
    assert "#paris-categories-status.is-loading::before" in app_css


def test_channel_js_plan_init_hides_loading_status_after_ready() -> None:
    """防回归：Listing Plan 页初始化（恢复/新建/守卫提前返回/可理解失败/异常）结束时
    都必须隐藏默认加载提示 plan-live-status（模板默认正文为“正在载入计划…”），
    真实页面载入完成不得残留 loading。"""
    src = _code_only()
    # 计划页读取自己的加载状态节点；守卫提前返回也先隐藏，避免残留。
    assert 'const live = document.getElementById("plan-live-status")' in src
    assert "clearLiveStatus(live); return;" in src
    # 初始化两条分支均被 await；其外层有 finally 保证异常/成功都清除 loading。
    assert "await initResume();" in src
    assert "await initNew();" in src
    assert "finally {" in src
    assert "clearLiveStatus(live);" in src
    # 旧缺陷形态：守卫直接 return 而未隐藏 loading，不得回退。
    assert 'if (mode === "resume" && !isOpaqueToken(planId)) return;' not in src
    assert 'if (mode === "new" && preselectAccount && !isOpaqueToken(preselectAccount)) return;' not in src


def test_channel_js_confirm_checks_failed_refetches_once_and_repaints() -> None:
    """防回归：确认返回 invalid_state/checks_failed（只读校验阻断）时，前端只额外 GET
    当前计划一次、读取服务端已持久化 validation 并立即重绘校验结果（无需刷新即可看到
    库存不足及相关 SKU）；计划保持草稿，不创建/展示 Submission/Job，不自动重试。
    错误只走稳定 error code/reason 分支 + 白名单文案，绝不显示服务端动态正文。"""
    src = _src()
    # apiFetch 抛出的错误携带稳定 code/reason（message 仍为白名单中文）。
    assert "err.code = code;" in src
    assert "err.reason = reason;" in src
    # 确认失败只对稳定分支处理；用当前计划 id 额外 GET 一次并重绘。
    assert 'err.code === "invalid_state" && err.reason === "checks_failed"' in src
    assert "state.planId && isOpaqueToken(state.planId)" in src
    assert "CHANNEL_API.plan(state.planId)" in src
    assert "paintChecks();" in src
    # 明确的“先修正后再确认”白名单提示；不会展示服务端动态正文。
    assert "请先修正后再确认" in src
    assert "已更新。" in src
    # 阻断路径不进入 Job 追踪/成功面板（不伪装成功、不自动重发）。
    assert "showJobPanel(null, null, { focus: true });" in src  # 成功分支仍存在
    assert "await refreshPlanProgress({ manual: true, focus: false });" in src
    assert "alertError(alertNode, LOAD_FALLBACK_TEXT);" in src  # 其它错误仍白名单


def test_channel_js_confirm_success_redraws_confirmed_plan_immediately() -> None:
    """防回归：确认成功且服务端返回 confirmed 计划时，立即以该服务端计划重绘页首身份/状态/
    更新时间和校验区（renderPlanIdentity + paintChecks），不等用户刷新才把草稿改成已确认。
    确认成功仍锁定编辑向导；Job 面板位于向导之外，使刷新恢复的只读复查页也能显示结果。
    旧缺陷形态（仅赋值 state.planView 而不重绘）不得回退。"""
    src = _src()
    # 服务端返回冻结的 confirmed 计划（携带最新 validation）作为重绘来源。
    assert "const confirmedPlan = data.plan || null;" in src
    # 成功分支切片：从拿到 confirmedPlan 到展示 Job 之间。
    start = src.index("const confirmedPlan = data.plan || null;")
    end = src.index("showJobPanel(null, null, { focus: true });")
    block = src[start:end]
    # 立即重绘：页首身份/状态/更新时间 + 更新校验区（以服务端 validation 重建）。
    assert "state.planView = confirmedPlan;" in block
    assert "state.confirmed = true;" in block
    assert "renderPlanIdentity(confirmedPlan);" in block
    assert "paintChecks();" in block
    # 确认响应仍先重绘 confirmed 计划；Job 面板现在位于向导之外。
    assert "wizard.hidden" not in block
    assert "readonlyReview" not in block
    # draft 确认页仍锁定导航并隐藏保存/确认，防止二次确认。
    assert "lockWizardAfterConfirm();" in src
    assert "if (prevBtn) prevBtn.disabled = true;" in src
    assert "if (nextBtn) nextBtn.disabled = true;" in src
    # 幂等终态防二次确认：隐藏保存/确认，且任何向导重绘也不能再露出（state.confirmed 守卫）。
    assert "if (saveBtn) saveBtn.hidden = true;" in src
    assert "if (confirmBtn) confirmBtn.hidden = true;" in src
    assert "saveBtn.hidden = state.confirmed || !caps.canWrite;" in src
    assert "confirmBtn.hidden = state.confirmed || !caps.canPublish;" in src
    # 向导前后导航也受 confirmed 守卫，无法回改编辑步骤。
    assert "if (state.confirmed) return;" in src
    # 确认响应与只读恢复都能初始化追踪器。
    assert "showJobPanel(null, null, { focus: true });" in src
    assert "await refreshPlanProgress({ manual: true, focus: false });" in src
    assert "restorePlanProgress(data.progress, { focus: true, resetAttempts: true });" in src
    template = (Path(__file__).resolve().parents[1] / "src/commerce_ops/web/templates/listing_plan.html").read_text(encoding="utf-8")
    assert template.index('id="plan-job"') < template.index('id="plan-wizard"')
    assert 'data-progress-count="unknown"' in template
    # 旧缺陷形态：只把 data.plan 赋值给 state.planView 而不同步重绘页首/校验区，不得回退。
    assert "state.planView = data.plan || state.planView;" not in src


def test_channel_js_media_prep_path_and_explicit_single_prepare() -> None:
    """S7-01o2 源码级防回归：CHANNEL_API 提供 /media/actions；显式准备只经
    runPrepare 发送恰一次 {action: prepare}——先用既有 ensureDraft 拿到真实
    draft plan_id 再 POST；任何加载/恢复/绘制路径都不得自动 prepare（也不把确认
    动作兼作上传），没有自动重试循环。"""
    src = _code_only()
    # 端点路径
    assert "planMediaAction: (planId) =>" in src
    assert "/media/actions" in src
    assert "encodeURIComponent(planId)}/media/actions" in src
    # 整个模块只有 runPrepare 一处发送 prepare 动作；且只发送一次
    assert src.count('CHANNEL_API.planMediaAction(plan.plan_id)') == 1
    assert src.count('{ action: "prepare" }') == 1
    assert src.count('body: { action: "prepare" }') == 1
    # prepare 前先经既有 ensureDraft 拿真实 plan_id（新建/恢复统一）
    prep_start = src.index("async function runPrepare")
    assert "plan = await ensureDraft();" in src[prep_start:]
    assert "plan.status !== \"draft\"" in src[prep_start:]
    # 运行中按钮禁用并明示“正在上传渠道图片”
    assert "正在上传渠道图片…" in src
    assert "mediaBusy" in src
    # 不自动重试：prepare 失败只做一次只读 GET 校准（fetchPlanViewOnce），无轮询
    assert "fetchPlanViewOnce" in src
    # 确认路径绝不调用 prepare（runConfirm 到 confirm 动作之间无 mediaAction）
    run_confirm = src[src.index("async function runConfirm"):src.index("async function runPrepare")]
    assert "planMediaAction" not in run_confirm
    # 恢复草稿从 GET data.media_preparation 读取权威状态（窗口外 null 安全）
    full = _src()
    assert "state.mediaPrep = mediaPrepOf(data.media_preparation);" in full
    assert "mediaPrepOf(" in full


def test_channel_js_media_not_ready_refetch_once_and_confirm_linkage() -> None:
    """S7-01o2 防回归：确认被后端 media_not_ready 阻断后只重新 GET 当前计划一次并
    重绘状态（无前端重试循环）；确认按钮仅 Publisher/Admin + 草稿 + overall_ready
    才可用，未就绪保留按钮但禁用并给中文原因；后端仍为权威。"""
    src = _src()
    # 阻断分支：稳定 code/reason + 单次只读 GET（fetchPlanViewOnce）+ 重绘状态
    assert 'err.reason === "media_not_ready"' in src
    assert 'err.code === "invalid_state" && err.reason === "media_not_ready"' in src
    assert "await fetchPlanViewOnce();" in src
    assert "paintMediaPrep();" in src
    assert "paintWriteControls();" in src
    # 白名单阻断文案：不展示服务端动态正文，且明确不会自动重试
    assert "渠道图片尚未全部就绪（READY）" in src
    assert "系统不会自动重试" in src
    # 确认可用门禁（纯函数 + 写控件应用）；未就绪不自动上传/不兼作上传
    assert "mediaConfirmEnabled(caps, planStatus, media, state.confirmed)" in src
    assert "确认发布前需渠道图片全部就绪（READY）" in src
    # 成功确认后隐藏准备按钮（终态不再适用）
    assert "mediaPrepareBtn.hidden = true;" in src
    # runConfirm 中不存在任何 fetch 循环/定时重试
    confirm_tail = src[src.index("async function runConfirm"):src.index("async function runSaveDraft")]
    assert "setTimeout" not in confirm_tail


def test_channel_js_media_paint_loading_error_unknown_zh() -> None:
    """S7-01o2：加载态/固定中文提示/UNKNOWN 说明/角色补充说明均以 textContent/DOM
    API 写入，不使用 HTML 字符串拼接；提示不携带服务端动态正文。"""
    src = _code_only()
    assert "草稿尚未保存，渠道图片尚未准备。" in src
    assert "暂未取得渠道图片准备状态。" in src
    assert "mediaPrepHintText(media)" in src
    # 文本写入只走 textContent / DOM API（el 助手白名单属性）
    assert "hint.textContent =" in src
    assert "hint.className =" in src
    assert "roleNote.textContent" in src
    # 状态中文只在白名单常量中出现
    assert "MEDIA_PREP_STATE_ZH" in _src()


# ---------------------------------------------------------------------------
# 纯函数事实断言
# ---------------------------------------------------------------------------


def test_js_positive_int_and_clp(facts: dict[str, Any]) -> None:
    p = facts["parse"]
    assert p["ok"] == {"ok": True, "message": "", "value": 123}
    assert p["intInput"]["value"] == 123 and p["intInput"]["ok"] is True
    for key in ("zero", "float", "negative", "space", "blank", "text", "big"):
        assert p[key]["ok"] is False, key
    assert facts["clp"] == "1.234.567 CLP"
    assert facts["clpBad"] == "0"


def test_js_time_and_tokens(facts: dict[str, Any]) -> None:
    assert facts["fmtTime"] is True
    assert facts["fmtTimeBad"] is True
    t = facts["tokens"]
    assert t["ok"] is True and t["badSpace"] is True and t["badSlash"] is True
    assert t["badType"] is True


def test_js_catalog_product_options(facts: dict[str, Any]) -> None:
    """全局商品目录 → 下拉选项：显示西语 name + product_key、带 revision_id、
    非法 token 丢弃、空/非数组安全退化为空列表（S7 商品库修复）。"""
    c = facts["catalog"]
    assert c["count"] == 3
    assert c["keys"] == "cal-1,sin-nombre,sin-rev"
    assert c["labels"] == "Calza roja（cal-1） | sin-nombre | Polera（sin-rev）"
    # 空名称退化为 product_key；非法 revision_id 归空串（不伪造）；顺序保持目录顺序。
    assert c["revisions"] == "rev-9,rev-2,"
    assert c["thumbnails"].startswith("/api/v1/products/cal-1/gallery/" + "a" * 64)
    assert c["thumbnails"].endswith(" |  | ")
    assert c["empty"] == 0 and c["nullInput"] == 0 and c["notArray"] == 0


def test_channel_js_new_plan_products_come_from_global_catalog() -> None:
    """S7 商品库修复：新建计划的商品下拉来自全局目录 JSON 端点，不再要求账号详情
    已有本地 products；未接入商品库时给出清晰中文提示而非静默禁用。"""
    src = _src()
    assert "export const CATALOG_API" in src
    assert "list: () => `/api/v1/products/catalog`" in src
    assert "catalogProductOptions(data.items)" in src
    # Known products load without waiting for catalog; general product choice is explicit.
    assert "apiFetch(CHANNEL_API.accountCheck(accountKey))" in src
    assert '$("plan-change-product")?.addEventListener("click"' in src
    assert "const products = await loadCatalog();" in src
    assert "Promise.all([" in src
    assert "商品目录暂无可选商品" in src
    assert "商品目录加载失败" in src


def test_js_zh_maps_with_fallback(facts: dict[str, Any]) -> None:
    z = facts["zh"]
    assert z["channel"] == "Mercado Libre"
    assert z["account"] == "停用"
    assert z["lifecycle"] == "外部已删除"
    assert z["plan"] == "价格阻断"
    assert z["mode"] == "每 SKU 独立 Listing"
    assert z["submission"] == "需复核"
    assert z["op"] == "发布"
    assert z["job"] == "未知"
    assert z["query"] == "失败"
    assert z["unknownLifecycle"] == "mystery_token"  # 未知 token 不伪造翻译


def test_js_tone_maps(facts: dict[str, Any]) -> None:
    tone = facts["tone"]
    assert tone["blocked"] == "warn" and tone["failed"] == "error"
    assert tone["unknown"] == "warn" and tone["okSub"] == "ok"
    assert tone["jobRun"] == "neutral" and tone["jobWarn"] == "warn"
    assert tone["planOk"] == "ok" and tone["planWarn"] == "warn"
    assert tone["lifecycleActive"] == "ok"


def test_js_open_status_and_roles(facts: dict[str, Any]) -> None:
    assert facts["open"]["open"] is True and facts["open"]["notOpen"] is True
    assert facts["open"]["jobRunning"] is True and facts["open"]["jobDone"] is True
    assert facts["roles"]["write"] is True and facts["roles"]["publish"] is True


def test_js_submission_actions_role_gated(facts: dict[str, Any]) -> None:
    a = facts["actions"]
    # Viewer：任何状态都没有发布类动作
    assert a["viewerBlocked"] == []
    # Editor：无 publish 能力 → blocked 无动作（requeue/cancel 需要 channel.publish）
    assert a["editorBlocked"] == []
    pub = [x["action"] for x in a["publisherBlocked"]]
    assert pub == ["requeue", "cancel"]
    # UNKNOWN：只有只读对账（channel.sync 即 Viewer 亦可）；无同步能力则无动作
    assert [x["action"] for x in a["unknownSync"]] == ["reconcile"]
    assert a["unknownNoSync"] == []
    # failed 只允许发布者重新提交（生成新提交记录，不改旧记录）
    assert a["failedNoProjection"] == []
    assert a["failedResubmit"] == ["resubmit"]
    assert a["failedReconcile"] == ["reconcile"]
    assert a["failedNoSync"] == []
    assert a["needsReview"] == ["resubmit"]
    assert a["needsReviewNoPermission"] == []
    assert a["sending"] == []


def test_js_plan_actions_role_gated(facts: dict[str, Any]) -> None:
    pa = facts["planActions"]
    assert pa["draftEditor"] == ["edit"]
    # 价格阻断：可写但不可发布（Editor）只能查看；发布者才能克隆为新草稿
    assert pa["blockedWriter"] == ["view"]
    assert pa["blockedPublisher"] == ["edit"]
    assert "cancel" in pa["confirmedPublisher"]
    # Editor 对已确认计划只能查看，不能取消
    assert pa["confirmedEditor"] == ["view"]
    assert pa["canceled"] == ["view"]


def test_js_pending_derivation_and_stats(facts: dict[str, Any]) -> None:
    p = facts["pending"]
    # 阻断 + 未知 两个 Submission 都进入待处理（成功的不算）；含「禁止自动重发」说明
    assert p["kinds"] == "listing,plan,submission,submission"
    assert p["includesUnknownText"] is True
    assert p["allHaveHref"] is True
    stats = facts["stats"]
    assert stats["plan_drafts"] == 2
    assert stats["plans_confirmed"] == 1
    assert stats["plans_blocked_price_changed"] == 1
    assert stats["listings_active"] == 1
    assert stats["pending"] >= 1
    assert stats["jobs_running"] == 1


def test_js_snapshot_labels_and_check_info(facts: dict[str, Any]) -> None:
    assert facts["snapshot"]["price"] == "渠道售价 (CLP)"
    assert facts["snapshot"]["unknownKey"] == "some_channel_field"
    assert facts["check"]["ok"] == "凭证授权正常"
    assert facts["check"]["notAuthorized"] == "warn"
    assert "失败" in facts["check"]["failed"]
    assert facts["check"]["none"] == "无检查记录"


def test_js_price_and_ai_bodies_strict(facts: dict[str, Any]) -> None:
    body = facts["priceBody"]
    assert body == {
        "channel_account_key": "acct-1", "internal_sku": "SKU-1",
        "amount": 15990, "note": "note",
    }
    assert facts["priceThrows"]["badAccount"] is True
    assert facts["priceThrows"]["badAmount"] is True
    # Codex 冻结决策：VLM 只辅助类目搜索词；title/description 等发布内容不通过 VLM
    assert facts["ai"]["bodyKeys"] == "channel_account_key,current,kind"
    assert facts["ai"]["throwsTitle"] is True
    assert facts["ai"]["throwsDescription"] is True
    assert facts["ai"]["throwsBadKind"] is True
    assert facts["ai"]["throwsBadAccount"] is True


def test_js_category_recommendation_body_is_revision_bound_and_minimal(facts: dict[str, Any]) -> None:
    assert facts["categorySearchTermMerge"] == ["zapato", "running", "sandalia"]
    assert facts["categorySearchFailureMessages"] == [
        "暂未取得结果，请稍后重新查询",
        "官方查询频率受限，请稍后重试",
        "官方查询授权暂不可用，请检查本地账号配置",
        "查询失败",
    ]
    assert facts["categoryRecommendationBody"] == {
        "channel_account_key": "acct-1", "product_key": "prod-1",
        "source_revision_id": "rev-0001", "search_terms": ["zapatillas", "running"],
    }
    assert facts["categoryRecommendationThrows"] == {"bad0": True, "bad1": True, "bad2": True, "bad3": True}
    assert facts["parisSchemaValues"] == {
        "labelMapsToOfficialId": True,
        "defaultBrandMapsToOfficialId": True,
        "searchFiltersAndCaps": True,
        "hugeDomainIsCapped": True,
        "aiLabelMapsToId": True,
    }


def test_js_plan_draft_body_whitelist(facts: dict[str, Any]) -> None:
    assert facts["draft"]["keys"] == (
        "channel_account_key,content,hero_version_refs,listing_mode,members,"
        "product_key,source_revision_id"
    )
    member = facts["draft"]["member"]
    assert member["price_clp"] == 12990
    assert member["publish_quantity"] == 2 and member["units_per_sale"] == 3
    # 写请求体三个数值字段必须为 number（JSON number），不放宽后端严格整数合同。
    wire = facts["draftWire"]
    assert wire["types"] == "number,number,number"
    assert wire["numericEncoding"] is True
    # 非法值前端阻断（不静默修正 / 不发送字符串）。
    strict = facts["draftStrict"]
    for key in ("zero", "float", "negative", "space", "blank", "empty",
                "qtyZero", "qtyFloat", "unitsNeg", "unitsBlank"):
        assert strict[key] is True, key
    assert facts["draftThrows"]["badPrice"] is True
    assert facts["draftThrows"]["emptyMembers"] is True
    # 类目必须存在且为受限身份 token（形如官方候选）；正式来源由后端 Capability 判定
    assert facts["draftThrows"]["noCategory"] is True
    assert facts["draftThrows"]["badCategory"] is True
    assert facts["draftThrows"]["badMode"] is True
    assert facts["aiSuggestNotInDraft"]["hasNoAi"] is True
    assert facts["aiSuggestNotInDraft"]["hasNoSecret"] is True
    assert facts["packagedDraft"]["packaging_id"] == "pkg-5"
    assert facts["packagedDraft"]["packaging_version"] == 2
    assert facts["packagedDraft"]["members"][0]["units_per_sale"] == 5
    fixed = facts["fixedBundleDraft"]
    assert fixed["packaging_id"] == "pkg-fixed" and fixed["packaging_version"] == 7
    assert facts["fixedBundleQueryDtoHasNoIdentity"] is True
    assert fixed["members"] == [{
        "internal_sku": None, "variant_key": None, "packaging_kind": "fixed_bundle",
        "sale_identity": "pkg-fixed-v7", "packaging_name": "Kit interno",
        "components": [{"internal_sku": "SKU-A", "quantity": 2},
                       {"internal_sku": "SKU-B", "quantity": 1},
                       {"internal_sku": "SKU-C", "quantity": 2}],
        "price_clp": 24990, "publish_quantity": 4, "units_per_sale": 5,
    }]
    assert fixed["hero_version_refs"] == []
    assert facts["fixedBundleDraftRejects"] is True
    assert facts["fixedBundleRules"] == {
        "mediaReady": True,
        "mediaMissingDetail": False,
        "mediaNotReady": False,
        "sharedDimensions": {},
        "sharedDimensionOnly": {"color": "Negro"},
        "componentLabel": "Calza deportiva · Negro · S",
    }
    assert facts["packageDraftThrows"] == {"missingVersion": True, "singleUnit": True}
    assert facts["packagePriceBody"] == {
        "channel_account_key": "acct-1", "internal_sku": "SKU-1", "amount": 23990,
        "product_key": "prod-1", "packaging_id": "pkg-5",
    }


def test_js_variation_attributes_pure_facts(facts: dict[str, Any]) -> None:
    """S7-01x：官方 allow_variations 事实 → 变体维度候选；每 SKU 映射归一；
    planDraftBody 内容模型带出 variation_attributes（写请求体含第六键）。"""
    var = facts["variation"]
    assert var["requirements"] == {
        "required": "required", "conditional": "conditional", "optional": "optional",
        "sizeGridIdLabel": "尺码表 ID SIZE_GRID_ID（必填）",
    }
    assert var["custom"] == {"declared": True, "colorCompat": True, "restricted": False, "officialCustom": True, "officialRestrictedColor": False}
    assert var["colorDuplicates"] == {"sameColorDifferentSize": [], "sameColorSameSize": ["SKU-1", "SKU-2"]}
    # 只有 allow_variations === true 才作为变体维度候选（false 属性保持商品级）
    assert var["capable"] == "COLOR,TALLA"
    # 取值纪律：官方值域存在 → official（只能选官方西语值）；无值域/空值域 → free 文本
    assert var["kind"] == {"official": "official", "free": "free",
                            "none": "free", "freeEmptyDomain": "free"}
    # 恢复草稿：按成员顺序并集确定维度（不产生新值）
    assert var["dimsUnion"] == "TALLA,COLOR"
    assert var["dimsWithoutGridRow"] == "TALLA"
    assert var["writableGridRow"] == {
        "SIZE_GRID_ROW_ID": "8174398:1", "COLOR": "rojo",
    }
    assert var["gridRowIssues"] == {
        "valid": None, "missing": "missing", "format": "format",
        "mismatch": "mismatch", "noGrid": None,
    }
    assert var["gridRowProblemSkus"] == {
        "mixed": ["SKU-2"], "noGrid": [],
        "fixedBundleMissing": ["bundle-sale-identity"],
    }
    # 防御性归一：空值/非字符串/坏 SKU 丢弃
    assert var["attrsOf"] == {"SKU-2": {"TALLA": "S"}}
    assert var["skuText"] == "COLOR=rojo、TALLA=M"
    # 值 trim 后原样保留（不猜测、不补默认值）
    assert json.loads(var["values"]) == {
        "SKU-1": {"COLOR": "rojo", "TALLA": "M"},
        "SKU-2": {"COLOR": "azul", "TALLA": "S"},
    }
    # 无变体值/每 SKU 独立模式 → 空映射（内容模型向后兼容第六键）
    assert var["empty"] == "{}"
    assert var["perSku"] == "{}"
    assert json.loads(var["userProductGrid"]) == {
        "SKU-1": {"SIZE_GRID_ROW_ID": "8174398:1"},
        "SKU-2": {"SIZE_GRID_ROW_ID": "8174398:1"},
    }
    assert json.loads(var["userProductPartial"]) == {
        "SKU-1": {"LENGTH": "55 cm"},
        "SKU-2": {"PATTERN_NAME": "Rayas"},
    }
    assert var["selection"] == {
        "userProduct": "PATTERN_NAME,LENGTH,ITEM_FACT",
        "legacy": "COLOR",
        "optionalRequired": False,
        "officialRequired": True,
        "legacyOptional": True,
    }
    assert var["selectionCache"] == {
        "excludedPayload": "{}",
        "first": '{"SKU-1":{"LENGTH":"55 cm"},"SKU-2":{"LENGTH":""}}',
        "second": '{"SKU-1":{"LENGTH":"55 cm"},"SKU-2":{"LENGTH":""}}',
        "sources": '{"SKU-1":{"LENGTH":"manual"},"SKU-2":{"LENGTH":"manual"}}',
        "scopeReset": True,
    }
    # 复查摘要：只在 one_listing_with_variations 且存在值时输出每 SKU 变体行
    assert var["review"] == [{"label": "变体属性（SKU-1）", "value": "COLOR=rojo"}]
    assert var["reviewPerSku"] == []


def test_js_variation_draft_body_strict_and_no_guess(facts: dict[str, Any]) -> None:
    """S7-01x：planDraftBody 对每 SKU 变体组合的严格性与“禁止猜测”纪律。

    传统变体组合要求全部 SKU 使用完全相同的维度集合且每 SKU 每维度必填；User Product
    可按 SKU 省略可选字段。拒绝未选成员 SKU、控制字符、空值、非文本值与传统组合中的
    跨 SKU 不统一维度。写请求体只含用户决定字段
    （无 VLM/无 secret），变体值只能来自用户显式选择/填写（本测试不构造任何猜测源）。"""
    var = facts["variation"]
    throws = var["throws"]
    assert throws["incomplete"] is True     # 维度存在而某 SKU 未填
    assert throws["unknownSku"] is True     # 未知 SKU
    assert throws["control"] is True        # 控制字符值
    assert throws["emptyValue"] is True     # 空值
    assert throws["extraDim"] is True       # 某 SKU 多出其它 SKU 没有的维度
    assert throws["nonText"] is True        # 非文本值
    assert var["noGuess"]["noAi"] is True
    assert var["noGuess"]["noSecret"] is True


def test_js_media_prep_state_zh_and_confirm_gate(facts: dict[str, Any]) -> None:
    """渠道图片准备（S7-01o2）纯函数：五类状态中文、状态机（UNKNOWN 优先、READY 仅
    整体就绪）、归一防御、固定中文提示（UNKNOWN 需人工对账且不会自动重试、FAILED
    不展示动态错误正文）与确认按钮门禁联动。"""
    media = facts["media"]
    zh = media["zh"]
    assert zh == {
        "missing": "未准备", "pending": "正在处理", "ready": "已就绪",
        "failed": "确定失败", "unknown": "结果未知", "none": "none",
    }
    state = media["stateOf"]
    assert state == {
        "ready": "ready", "missing": "missing", "pending": "pending",
        "failed": "failed", "unknown": "unknown",
        "mixed": "unknown",  # UNKNOWN 优先（确定性阻断优先级）
        "none": "none",
    }
    assert media["tones"] == {"ready": "ok", "failed": "error",
                               "unknown": "warn", "missing": "neutral"}
    hint = media["hint"]
    assert "READY" in hint["ready"]
    assert "人工与渠道核对" in hint["unknown"]
    assert "不会自动重试" in hint["unknown"]
    # FAILED 只给固定说明：引导修正后重新执行显式准备，不含任何服务端动态错误正文
    assert "确定失败项" in hint["failed"]
    assert "重新执行「准备渠道图片」" in hint["failed"]
    assert "{" not in hint["failed"]  # 不内插任何服务端动态字段
    assert "exception" not in hint["failed"].lower()
    assert "http" not in hint["failed"]
    assert "进行中" in hint["pending"]
    assert "尚未准备" in hint["missing"]
    assert "后端校验" in hint["none"]
    # 归一：total 字符串与空串计数都防御为安全数字
    assert media["norm"] == {
        "total": 6, "ready": 6, "missing": 0, "pending": 0,
        "failed": 0, "unknown": 0, "overall_ready": True,
    }
    assert media["normNull"] is None
    # 确认联动：仅 Publisher/Admin + 草稿 + 未确认 + overall_ready=true 才可用
    conf = media["confirm"]
    assert conf["publisherReady"] is True
    assert conf["publisherMissing"] is False
    assert conf["publisherUnknown"] is False
    assert conf["editorReady"] is False
    assert conf["confirmed"] is False
    assert conf["notDraft"] is False
    assert conf["noMedia"] is False


def test_js_media_prepare_button_gate_and_zh(facts: dict[str, Any]) -> None:
    """S7-01x 返修：准备按钮只在 MISSING（或无服务端状态的首建草稿）可点击；
    PENDING 处理中禁用；READY 已就绪（绘制层隐藏）；UNKNOWN/FAILED 一律禁用，按钮与
    邻近提示明确“需人工核对、禁止重试”/“需人工处理后再尝试”，绝不暗示自动重试。"""
    prep = facts["media"]["prepare"]
    assert prep["enabled"] == {
        "missing": True, "pending": False, "ready": False, "failed": False,
        "unknown": False, "none": True, "editorMissing": False,
        "confirmed": False, "busy": False,
    }
    label = prep["label"]
    assert label["missing"] == "准备渠道图片"
    assert "处理中" in label["pending"]
    assert "已就绪" in label["ready"]
    assert "需人工核对" in label["unknown"]
    assert "禁止重试" in label["unknown"]
    assert "需人工处理" in label["failed"]
    assert label["none"] == "准备渠道图片"
    assert "正在上传渠道图片" in label["busy"]
    # 邻近中文提示（mediaPrepHintText）同样明确禁止自动/盲目重试与需人工处理
    hint = facts["media"]["hint"]
    assert "禁止自动/盲目重试" in hint["unknown"]
    assert "需人工与渠道核对" in hint["unknown"]
    assert "不会自动重试" in hint["unknown"]
    assert "人工处理" in hint["failed"]
    assert "重新执行「准备渠道图片」" in hint["failed"]


def test_channel_js_media_prepare_button_derived_state_gate() -> None:
    """S7-01x 返修源码级防回归：准备按钮的隐藏/禁用/文案由主导状态纯函数派生
    （mediaPrepareEnabled + mediaPrepareLabel），不再无条件可点击；UNKNOWN/FAILED 明示
    “禁止重试 / 需人工处理”；运行中 UI 改为按当前状态统一重绘，避免把禁用态/文案
    覆盖回“准备渠道图片”。后端 409 门禁保持不变（本层不改任何服务端语义）。"""
    src = _src()
    assert "mediaPrepareEnabled(caps, state.mediaPrep, {" in src
    assert "btn.disabled = !mediaPrepareEnabled(caps, state.mediaPrep, {" in src
    assert "btn.textContent = mediaPrepareLabel(state.mediaPrep, { busy: prepareBusy });" in src
    assert 'btn.hidden = !!state.confirmed || !caps.canPublish || tokenNow === "ready";' in src
    # 白名单中文（固定文案，不携带服务端动态正文）
    assert "结果未知，需人工核对，禁止重试" in src
    assert "准备失败，需人工处理后再尝试" in src
    assert "渠道图片处理中" in src
    assert "禁止自动/盲目重试" in src
    # 运行中 UI：统一重绘派生（禁止把非 MISSING 状态覆盖回默认可点击文案）
    assert "function setPrepareBusyUI(on) {" in src
    assert "state.mediaBusy = !!on;" in src
    assert "mediaPrepareEnabled(caps, media" in src


def test_js_media_prepare_failure_text_whitelist(facts: dict[str, Any]) -> None:
    """S7-01x 二次验收返修：准备动作失败的固定中文只按安全媒体状态派生，明确人工
    处理/禁止重试语义，不携带任何服务端动态正文、异常原文或 URL。"""
    t = facts["media"]["prepare"]["failureText"]
    assert "人工与渠道核对" in t["unknown"]
    assert "禁止自动/盲目重试" in t["unknown"]
    assert "人工处理" in t["failed"]
    assert "不会自动重试" in t["failed"]
    assert "处理中" in t["pending"]
    assert "READY" in t["ready"]
    assert "未完成" in t["missing"] and "不会自动重试" in t["missing"]
    assert "未完成" in t["none"] and "不会自动重试" in t["none"]
    for value in t.values():
        assert "{" not in value
        assert "exception" not in value.lower()
        assert "http" not in value


def test_channel_js_run_prepare_never_renders_err_message() -> None:
    """S7-01x 二次验收返修源码级防回归：runPrepare 失败路径绝不上屏服务端动态正文/
    异常原文（不读取 err.message 渲染）；先做一次只读状态刷新（fetchPlanViewOnce 恰一
    次），再按安全媒体准备状态给出固定中文提示；不构成自动重试循环。"""
    src = _src()
    start = src.index("async function runPrepare")
    end = src.index("const saveDraftBtn", start)
    block = src[start:end]
    draft_boundary = block.index('const payload = await apiFetch(CHANNEL_API.planMediaAction')
    draft_phase = block[:draft_boundary]
    media_phase = block[draft_boundary:]
    # 草稿失败使用 apiFetch 已净化的中文错误，不进入媒体失败校准/提示。
    assert "alertError(alertNode, err && err.message ? err.message : LOAD_FALLBACK_TEXT);" in draft_phase
    assert "catch (err)" in draft_phase
    assert "await fetchPlanViewOnce();" not in draft_phase
    assert 'setNotice(mediaPrepareFailureText(state.mediaPrep), "editor");' not in draft_phase
    # 媒体 POST 失败仍不读取/渲染异常正文，只按安全媒体状态只读校准一次；
    # Paris BFF 缺配置按稳定 code/field/reason 保留可操作提示。
    assert "err.message" not in media_phase
    assert "err && err.message" not in media_phase
    assert "渠道图片准备未完成，请稍后重试。" not in block
    assert 'err.field === "bff" && err.reason === "not_configured"' in media_phase
    assert "apiErrorZh({ error: { code: err.code, details: { field: err.field, reason: err.reason } } })" in media_phase
    assert 'setNotice(safeErrorText, "editor");' in media_phase
    assert ": mediaPrepareFailureText(state.mediaPrep);" in media_phase
    # 缺配置特例通过 API error 的安全中文白名单展示，而不泄露动态服务端正文。
    assert 'if (typeof field === "string" && field) err.field = field;' in _src()
    assert "await fetchPlanViewOnce();" in media_phase
    assert media_phase.count("fetchPlanViewOnce") == 1
    # 白名单固定文案存在（状态机语义：人工核对/人工处理/不自动重试）
    full = _src()
    assert "mediaPrepareFailureText(media)" in full
    assert "需人工与渠道核对后决定下一步" in full
    assert "请先人工处理问题后再重新尝试" in full
    assert "渠道图片准备未完成：不会自动重试" in full


def test_channel_js_csrf_recovery_preserves_input_without_reloading() -> None:
    src = _src()
    start = src.index("async function apiFetch(")
    end = src.index("function requireObject", start)
    block = src[start:end]
    assert "window.location.reload()" not in block
    assert "const refreshed = await refreshCsrfToken();" in block
    assert "请再次点击刚才的操作" in block
    refresh_start = block.index("async function refreshCsrfToken()")
    refresh = block[refresh_start:]
    assert 'method: "GET"' in refresh
    assert 'credentials: "same-origin"' in refresh
    assert 'cache: "no-store"' in refresh
    assert 'redirect: "error"' in refresh
    assert 'document.querySelector(\'meta[name="csrf-token"]\')' in refresh
    assert "current.content = next.content;" in refresh
    assert "new URL(response.url || window.location.href, window.location.href)" in refresh
    assert "responseUrl.origin !== window.location.origin" in refresh
    assert "return false;" in refresh


def test_js_job_status_lines_explain_failure_and_unknown(facts: dict[str, Any]) -> None:
    job = facts["job"]
    assert job["blocked"]["text"] == "发布已阻断，尚未发送"
    assert job["blocked"]["help"] == "库存检查未通过"
    assert job["canceled"]["text"] == "任务已取消"
    assert job["running"]["tone"] == "running"
    assert "正在运行" in job["running"]["text"]
    assert "等待 Worker" in job["pending"]["text"]
    assert job["ok"] == "发布任务已成功完成"
    assert job["failed"] == "发布任务失败"
    assert "UNKNOWN" in job["unknownText"]
    # 明确：禁止自动重发，先只读对账
    assert "不会自动重发" in job["unknownHelp"]
    assert job["none"] == "任务状态未知"


def test_js_review_and_checks(facts: dict[str, Any]) -> None:
    assert facts["review"] == 12
    checks = facts["checks"]
    assert len(checks["empty"]) == 1 and checks["empty"][0]["ok"] is False
    assert checks["mixed"][0]["ok"] is True
    assert checks["mixed"][1]["ok"] is False
    assert "库存不足" in checks["mixed"][1]["text"]


def test_js_sku_options_only_active_sku(facts: dict[str, Any]) -> None:
    sku = facts["sku"]
    assert sku["count"] == 1  # 归档款式与无 internal_sku 变体被排除
    assert sku["first"] == "Dinosaurio · azul · m"
    assert sku["labelEmpty"] == ""


def test_js_hero_versions_data_is_array_contract(facts: dict[str, Any]) -> None:
    """S7-01x2：hero-versions 的 data 是数组。requireHeroVersions 用 requireData 取 data
    并显式要求它是数组：合法数组返回数据；缺 data/对象 data/错误响应/null/原始值一律
    fail-closed（抛错且文案为固定中文加载失败信息，不含服务端动态正文）。"""
    h = facts["heroVersions"]
    assert h["isArray"] is True
    assert h["len"] == 2
    assert h["emptyArray"] == 0  # 空数组也合法（返回 [],不抛错）
    for key in ("missingData", "objectData", "errorPayload", "nullData", "primitiveData"):
        assert h[key] is True, key
    # fail-closed 固定中文（不展示服务端动态正文/异常原文/URL）
    assert "主图版本" in h["failureText"]
    assert "加载失败" in h["failureText"] and "重试" in h["failureText"]
    assert "secret" not in h["failureText"].lower()
    assert "http" not in h["failureText"]


def test_channel_js_hero_versions_array_parsed_in_both_load_paths() -> None:
    """S7-01x2：新建（onProductSelected）与继续编辑草稿（initResume）两条加载路径都必须
    经 requireHeroVersions 用 requireData 取 hero-versions 的 data 并显式要求它是数组；
    不得再对主图数组调用 requireObject（否则合法数组被误判非法而抛错，连带清空已成功载入
    的 media-workspace/SKU）。media-workspace 仍按 data 对象解析（requireObject「商品工作
    区」），SKU 选项由成功载入的 workspace 生成——主图数组合法时不得落入 catch。"""
    src = _src()
    # hero-versions：导出助手用 requireData + Array.isArray 显式要求数组
    assert "export function requireHeroVersions(payload, label" in src
    assert 'const data = requireData(payload, label);' in src
    assert "Array.isArray(data)" in src
    # 两处加载点（新建/恢复草稿）都改用 requireHeroVersions；不再 requireObject 主图数组
    assert src.count(".then((p) => requireHeroVersions(p))") == 2
    assert 'requireObject(p, "主图版本")' not in src
    # media-workspace 仍按 data 对象解析；两处路径均如此
    assert src.count('.then((p) => requireObject(p, "商品工作区"))') == 2
    assert "function requireObject(payload, label)" in src
    # fail-closed：沿用固定中文加载失败文案；SKU 由 workspace 派生，不依赖主图数组
    assert "skuOptionsOf(ws)" in src
    assert "加载失败，请刷新页面重试" in src


def test_packaging_errors_explain_next_step_without_server_text(facts: dict[str, Any]) -> None:
    assert "缩短" in facts["err"]["packTitle"]
    assert "60 字符" in facts["err"]["packTitle"]
    assert "secret" not in facts["err"]["packTitle"]
    assert "核对标题和描述" in facts["err"]["packConflict"]
    assert facts["err"]["forbiddenPack"] == facts["err"]["codeText"]


def test_paris_bff_configuration_error_has_actionable_safe_copy(facts: dict[str, Any]) -> None:
    assert facts["err"]["bffNotConfigured"] == (
        "Paris 图片上传未配置，请管理员补齐上传接口与凭证；无需更换图片"
    )
    assert "credential leaked" not in facts["err"]["bffNotConfigured"]
    assert facts["err"]["otherConfiguration"] == "服务配置异常，请稍后重试"


def test_packaging_copy_suggestions_are_advisory_only(facts: dict[str, Any]) -> None:
    suggestion = facts["packagingText"]
    assert suggestion["title"] == "建议补充： | Pack de 5 unidades"
    assert suggestion["description"] == "建议补充：Presentación: Pack de 5 unidades."
    assert suggestion["fixedDescription"].startswith("建议补充：Composición fija seleccionada:")
    assert "SKU" not in suggestion["fixedDescription"]
    assert suggestion["fixedFallback"] == "建议补充：可按销售包装核对后填写固定组合清单"
    assert suggestion["noPackage"] is True


def test_packaging_text_fields_remain_editable_and_block_before_write() -> None:
    src = _src()
    template = (Path(__file__).parents[1] / "src/commerce_ops/web/templates/listing_plan.html").read_text()
    assert 'id="plan-title-input" type="text" autocomplete="off"' in template
    assert 'id="plan-description-input" rows="6"' in template
    assert 'id="plan-title-input" type="text" autocomplete="off" maxlength=' not in template
    assert 'id="plan-description-input" rows="6" maxlength=' not in template
    assert 'addEventListener("input", () =>' in src
    ensure = src[src.index("async function ensureDraft()"):src.index("function applySavedPlanContent")]
    assert 'state.packagingCopyIssues.length' in ensure
    assert "seedPackagingTextPreview" not in src
    preview = src[src.index("function refreshPackagingTextPreview()"):src.index("function requiredAttributeIssues()")]
    assert "titleInput.value =" not in preview
    assert "descriptionInput.value =" not in preview
    assert "Array.from(titleInput.value).length" in preview
    assert "Array.from(descriptionInput.value).length" in preview
    assert "innerHTML" not in src


def test_saved_plan_canonical_text_refreshes_editor_and_review() -> None:
    src = _src()
    ensure_start = src.index("async function ensureDraft()")
    ensure_end = src.index("function applySavedPlanContent", ensure_start)
    assert "applySavedPlanContent(plan);" in src[ensure_start:ensure_end]
    helper_end = src.index("//: 确认/重提后追踪", ensure_end)
    helper = src[ensure_end:helper_end]
    assert '$("plan-title-input").value = content.title' in helper
    assert '$("plan-description-input").value = content.description' in helper
    assert "if (state.step === 4) paintStep4();" in helper


def test_new_packaging_prices_are_manual_even_when_scope_has_history(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = (Path(__file__).parents[1] / "src/commerce_ops/web/static/js/channel.js").read_text()
    function = source[source.index("  function defaultPriceFor("):source.index("  function unitsFor(")]
    script = tmp_path / "packaging-prices.cjs"
    script.write_text("const assert = require('node:assert/strict');\nconst state={accountData:{prices:[{internal_sku:'S',packaging_id:null,amount:100},{internal_sku:'S',packaging_id:'pack3',amount:250}]},packagingId:''};\n" + function + "\nassert.equal(defaultPriceFor('S'),'100'); state.packagingId='pack3'; assert.equal(defaultPriceFor('S'),''); state.packagingId='pack5'; assert.equal(defaultPriceFor('S'),'');\n")
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_paris_prefill_unique_size_preserves_official_identity(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = _src()
    functions = source[source.index("export function normalizeFactToken("):source.index("export function parisBrandPrefillDecision(")].replace("export ", "")
    functions += source[source.index("  function parisFactName("):source.index("  function parisProductFactForAttribute(")]
    script = tmp_path / "paris-size-prefill.cjs"
    script.write_text("const assert = require('node:assert/strict');\n" + functions + """
const attr={name:'Talla',allow_variations:true,domain:['size-uuid'],value_labels:[{value_id:'size-uuid',label:'Única'}]};
assert.equal(parisFactValue(attr,'one_size'),'size-uuid');
assert.equal(parisFactValue({...attr,value_labels:[{value_id:'size-uuid',label:'Talla Única'}]},'one_size'),'size-uuid');
assert.equal(parisFactValue({...attr,name:'Talla Maleta'},'one_size'),'');
assert.equal(parisFactValue({...attr,allow_variations:false},'one_size'),'');
assert.equal(parisFactValue({...attr,value_labels:[...attr.value_labels,...attr.value_labels]},'one_size'),'size-uuid');
assert.equal(parisFactValue(attr,'M'),'');
""")
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_paris_recommendation_auto_starts_once_per_new_target(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = _src()
    helper = source[source.index("  const parisAutoCategoryAttempts"):source.index("  function gotoStep(")]
    helper = source[source.index("export function publishRecoveryBlocksAutomaticAi("):source.index("export function ", source.index("export function publishRecoveryBlocksAutomaticAi(") + 1)].replace("export ", "") + helper
    script = tmp_path / "paris-auto-category.cjs"
    script.write_text("const assert = require('node:assert/strict');\n" + """
let paris=true, calls=0;
const isParisTarget=()=>paris;
const analyzeRecommendedCategory=()=>{calls++;};
const state={mode:'new',planView:null,category:null,targetAccountKey:'A',targetProductKey:'P',targetRevision:'R'};
""" + helper + """
maybeAutoRecommendParisCategory(); maybeAutoRecommendParisCategory(); assert.equal(calls,1);
state.targetRevision='R2'; maybeAutoRecommendParisCategory(); assert.equal(calls,2);
state.category={category_id:'C'}; state.targetRevision='R3'; maybeAutoRecommendParisCategory(); assert.equal(calls,2);
state.category=null; state.planView={}; maybeAutoRecommendParisCategory(); assert.equal(calls,2);
state.planView=null; paris=false; maybeAutoRecommendParisCategory(); assert.equal(calls,2);
""")
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_paris_pack_unitario_uses_current_packaging_and_official_options(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = _src()
    helpers = source[source.index("export function normalizeFactToken("):source.index("export function parisBrandPrefillDecision(")].replace("export ", "")
    helpers += source[source.index("  function parisFactName("):source.index("  function parisProductFactForAttribute(")]
    helpers += source[source.index("  function parisPackagingFactValue("):source.index("  function prefillParisProductFacts(")]
    script = tmp_path / "paris-pack-format.cjs"
    script.write_text("const assert = require('node:assert/strict'); const state={packagingId:'',packagingUnits:null};\n" + helpers + """
const attr={name:'Pack-Unitario',domain:['single-id','pack-id'],value_labels:[{value_id:'single-id',label:'Unitario'},{value_id:'pack-id',label:'Pack'}]};
assert.equal(parisPackagingFactValue(attr),'single-id');
state.packagingId='P'; state.packagingUnits=3; assert.equal(parisPackagingFactValue(attr),'pack-id');
state.packagingUnits=null; assert.equal(parisPackagingFactValue(attr),'');
state.packagingUnits=3; assert.equal(parisPackagingFactValue({...attr,name:'Cantidad de unidades'}),'');
assert.equal(parisPackagingFactValue({...attr,domain:[]}),'');
assert.equal(parisPackagingFactValue({...attr,value_labels:[...attr.value_labels,...attr.value_labels]}),'pack-id');
""")
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_media_retry_requires_server_preview_and_publish_role(facts):
    retry=facts["mediaRetry"]
    assert retry["enabled"] and retry["publisher"]
    assert not any(retry[k] for k in ("editor","pending","unknown","legacy","invalidToken"))
    assert "重试确定失败图片" in retry["label"]
    assert "旧失败记录保留" in retry["hint"]


def test_media_retry_explicit_confirmation_and_stable_intent():
    source=_src()
    section=source[source.index("async function runMediaRetry"):source.index("// 尺码表页经浏览器返回")]
    assert 'action: "retry_failed"' in section
    assert 'expected_retry_token: expectedToken' in section
    assert 'idempotency: `media-retry-${expectedToken}`' in section
    from commerce_ops.web.security.gate import _IDEMPOTENCY_RE
    assert _IDEMPOTENCY_RE.fullmatch('media-retry-' + 'a' * 64)
    assert 'text: "确认重试"' in section and 'text: "取消"' in section
    assert "ensureDraft()" not in section
    assert "fetchPlanViewOnce()" in section
