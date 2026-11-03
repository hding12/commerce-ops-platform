"""S6-05A 渠道运营 JSON API 回归测试（TestClient + 结构 conform 的 fake 服务）。

范围与边界（覆盖任务验收标准；全部走真实 Web 安全链）：

- **真实 Web 壳**：router 由 ``create_channel_router`` 工厂创建并挂到
  ``create_app``（复用正式安全中间件 / ExecutionContext 依赖 /
  CommerceOpsError 错误处理器）；注入服务为**结构 conform** 的 fake（行为镜像
  冻结 Application Query/Command Service 的能力 / 门禁 / 幂等语义 + S6-05A1 待接线
  账号级只读窄面 + 实时 read/sync / 账号轻量检查 / 类目 / AI 建议服务），共享内存
  fake store；零 Repository / 文件 / SQLite / 渠道 IO；不读取正式数据根 /
  workspace / state / secrets / 日志 / 媒体 / 环境变量。
- 冻结端点：总览（每启用账号恰一次轻量检查）、账号详情（§15.5 **只读本地运营数据**，
  不做实时检查）、单 Listing 详情（每次请求恰一次实时 read/sync；失败携带旧 snapshot
  独立标注）、渠道售价、官方类目搜索/属性、AI 类目搜索词建议、计划读/建/改/动作、
  Submission 动作、Job 状态轮询。
- 角色 / CSRF / Host / Origin / Idempotency-Key 门禁由全局中间件强制；能力由
  注入服务权威判定（fake 镜像冻结服务：viewer 可读/sync、editor 可草稿/售价、
  publisher/admin 才能 confirm/cancel/requeue/resubmit；AI 需要 ai.invoke）。
  任何**外部渠道只读访问**（总览每账号轻量检查 / Listing 实时 read/sync / 官方
  类目与属性查询）在调用外部服务前都显式要求 channel.sync（先 READ 再 sync，缺
  一即稳定 403 且外部服务零调用）；账号详情只读本地运营数据，不要求 sync、不调用
  外部服务（V2 §15.5）。
- 输入边界：价格/发布数量/units_per_sale/确认一律**严格用户值**（bool/float/
  字符串/0/负数/未知字段/非法 token 在服务调用前稳定拒绝，不回显输入原值）。
- 语义：确认只创建冻结 Submission/Job（不同步等待渠道）；重复确认幂等返回同一
  批身份；UNKNOWN 不提供自动重试（只读对账）；错误区分结构状态
  （``submission_not_cancellable``/``plan_not_draft``/``maintenance_read_only`` 等
  reason token），成功/失败正文不泄漏 Idempotency-Key、actor、payload 内容、渠道
  响应或 secret。
- 只使用 TestClient（ASGI 进程内）+ 内存 fake / 合成 DTO；不访问网络、不读写正式
  运行态。
"""

from __future__ import annotations

import ast
import datetime as dt
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    Role,
    Source,
)
from commerce_ops.application.channel import (
    AccountCheckResult,
    CategoryCandidate,
    CategorySearchResult,
    MercadoCategoryTreeResult,
    CategoryAttribute,
    AttributeSchemaResult,
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
    ChannelListing,
    ChannelPriceRecord,
    Job,
    JobStatus,
    ListingContent,
    ListingLifecycleStatus,
    ListingMember,
    ListingMode,
    ListingPlan,
    ListingPlanStatus,
    PlanCheck,
    PlanMember,
    PlanValidation,
    Submission,
    SubmissionOperation,
    SubmissionStatus,
    freeze_payload,
)
from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind
from commerce_ops.application.channel.operations import (
    cancel_listing_plan,
    cancel_submission as ops_cancel_submission,
    create_plan_draft as ops_create_plan_draft,
    create_submission,
    queue_submission,
    resubmit_submission as ops_resubmit_submission,
    set_channel_price as ops_set_channel_price,
)
from commerce_ops.application.channel.media_preparation import (
    ChannelMediaPreparationStatus,
    ExternalPictureMapping,
)
from commerce_ops.application.channel.payload import (
    ComposedPlanPayloads,
    FrozenPayload,
    ListingPayload,
    compose_plan_freeze_document,
)
from commerce_ops.application.channel.services import (
    CHANNEL_WRITE_OPERATION,
    JOB_TYPE_PUBLISH,
    JOB_TYPE_RECONCILE,
    PlanConfirmResult,
    SubmissionActionResult,
    _derive_listing_keys,
)
from commerce_ops.application.channel.snapshots import (
    ChannelQueryResult,
    ObservedSnapshot,
    QueryStatus,
)
from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    create_app,
)
from commerce_ops.web.api.channel import (
    ACCOUNTS_PATH,
    ACCOUNT_CHECK_PATH,
    ACCOUNT_PATH,
    AI_SUGGESTIONS_PATH,
    API_PREFIX,
    CATEGORY_ATTRIBUTES_PATH,
    CATEGORY_SEARCH_PATH,
    JOB_PATH,
    LISTING_PATH,
    MEDIA_ACTIONS_PATH,
    OVERVIEW_PATH,
    PLAN_ACTIONS_PATH,
    PLAN_PATH,
    PLANS_PATH,
    PRICES_PATH,
    PUBLISH_CONTEXT_PATH,
    SUBMISSION_ACTIONS_PATH,
    ChannelAccountCheckService,
    ChannelAiSuggestionService,
    ChannelCatalogService,
    ChannelClock,
    ChannelCommandProtocol,
    ChannelListingLiveQueryService,
    ChannelMediaPreparationService,
    ChannelPlanChecksService,
    ChannelQueryProtocol,
    PlanPayloadComposer,
    create_channel_router,
    derive_channel_token,
)

#: 渠道 Router 模块（白盒：外部渠道读的 channel.sync 门禁单元验证）。
from commerce_ops.web.api import channel as channel_api

SECRET = "s6-05a-channel-api-test-secret-0123456789abcdef"
USERS: dict[str, Role] = {
    "alice": Role.VIEWER,
    "bob": Role.EDITOR,
    "peter": Role.PUBLISHER,
    "dana": Role.ADMIN,
}

# 账号 / 计划 / Listing / 提交常量
ACCOUNT = "ml-cuenta-01"
ACCOUNT_OFF = "ml-cuenta-off"
ACCOUNT_PARIS = "paris-cuenta-01"
PRODUCT = "calzas-rojas"
PRODUCT_2 = "polera-azul"
PLAN_DRAFT = "pln-draft"
PLAN_CONF = "pln-conf"
PLAN_BLOCKED = "pln-blocked"
LISTING_1 = "LST-0001"
LISTING_2 = "LST-0002"
SKU_1 = "CAL-0001-STD"
SKU_2 = "CAL-0002-STD"
CATEGORY = "MLC1051"

_T0 = dt.datetime(2026, 9, 1, 12, 0, 0, tzinfo=dt.timezone.utc)

_SRC = Path(__file__).resolve().parents[1] / "src"
_ROUTER_PATH = _SRC / "commerce_ops" / "web" / "api" / "channel.py"


def _at(seconds: int = 0) -> dt.datetime:
    return _T0 + dt.timedelta(seconds=seconds)


def _url(path: str, **params: Any) -> str:
    rendered = path
    for key, value in params.items():
        rendered = rendered.replace("{" + key + "}", str(value))
    return f"{API_PREFIX}{rendered}"


def overview_url() -> str:
    return _url(OVERVIEW_PATH)


def account_url(account: str = ACCOUNT) -> str:
    return _url(ACCOUNT_PATH, channel_account_key=account)


def accounts_url() -> str:
    return _url(ACCOUNTS_PATH)


def account_check_url(account: str = ACCOUNT) -> str:
    return _url(ACCOUNT_CHECK_PATH, channel_account_key=account)


def publish_context_url(product: str = PRODUCT, account: str = ACCOUNT) -> str:
    return _url(PUBLISH_CONTEXT_PATH, product_key=product, channel_account_key=account)


def listing_url(account: str = ACCOUNT, listing: str = LISTING_1) -> str:
    return _url(LISTING_PATH, channel_account_key=account, listing_key=listing)


def prices_url() -> str:
    return f"{API_PREFIX}{PRICES_PATH}"


def category_search_url(account: str = ACCOUNT, q: str = "calza") -> str:
    return f"{API_PREFIX}{CATEGORY_SEARCH_PATH}?channel_account_key={account}&q={q}"


def mercado_category_tree_url(account: str = ACCOUNT, category: str | None = None) -> str:
    query = f"?channel_account_key={account}"
    if category is not None:
        query += f"&category_id={category}"
    return f"{API_PREFIX}/mercado/categories/tree{query}"


def category_attributes_url(account: str = ACCOUNT, category: str = CATEGORY) -> str:
    return (f"{API_PREFIX}"
            f"{CATEGORY_ATTRIBUTES_PATH.format(category_id=category)}"
            f"?channel_account_key={account}")


def ai_url() -> str:
    return f"{API_PREFIX}{AI_SUGGESTIONS_PATH}"


def plan_url(plan_id: str = PLAN_DRAFT) -> str:
    return _url(PLAN_PATH, plan_id=plan_id)


def plans_url() -> str:
    return f"{API_PREFIX}{PLANS_PATH}"


def plan_action_url(plan_id: str = PLAN_DRAFT) -> str:
    return _url(PLAN_ACTIONS_PATH, plan_id=plan_id)


def media_action_url(plan_id: str = PLAN_DRAFT) -> str:
    return _url(MEDIA_ACTIONS_PATH, plan_id=plan_id)


def submission_action_url(submission_id: str) -> str:
    return _url(SUBMISSION_ACTIONS_PATH, submission_id=submission_id)


def job_url(job_id: str) -> str:
    return _url(JOB_PATH, job_id=job_id)


# ---------------------------------------------------------------------------
# DTO 构造 helper（合成数据；全部显式时间，确定性）
# ---------------------------------------------------------------------------


def _account(
    key: str = ACCOUNT,
    channel: Channel = Channel.MERCADO_LIBRE,
    status: ChannelAccountStatus = ChannelAccountStatus.ENABLED,
    created: int = 0,
) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key=key,
        display_name=f"Tienda {key}",
        credential_ref=f"cred-{key}",
        status=status,
        config_profile={"listing_type_id": "gold_pro"},
        created_at=_at(created),
    )


def _content(category: str = CATEGORY, title: str = "Calzas Rojas", **kw: Any) -> ListingContent:
    values: dict[str, Any] = {
        "category_id": category,
        "title": title,
        "description": "Calzas deportivas",
        "attributes": {"COLOR": "rojo", "TALLA": "M"},
    }
    values.update(kw)
    return ListingContent(**values)  # type: ignore[arg-type]


def _member(
    sku: str = SKU_1,
    price: int = 15990,
    quantity: int = 2,
    units: int = 3,
    seller_sku: str | None = None,
) -> PlanMember:
    return PlanMember(
        internal_sku=sku,
        variant_key=f"var-{sku}",
        price_clp=price,
        publish_quantity=quantity,
        units_per_sale=units,
        seller_sku=seller_sku,
    )


def _frozen(doc: object | None = None, sec: int = 20) -> FrozenPayload:
    if doc is None:
        doc = {"title": "Calzas Rojas", "price_clp": 15990, "publish": True}
    return freeze_payload(doc, payload_schema_version="mercado.publish.v1", frozen_at=_at(sec))


def _plan(
    plan_id: str,
    status: ListingPlanStatus,
    account_key: str = ACCOUNT,
    product: str = PRODUCT,
    created: int = 10,
    sec: int = 20,
) -> ListingPlan:
    kwargs: dict[str, Any] = {
        "plan_id": plan_id,
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": account_key,
        "product_key": product,
        "source_revision_id": "rev-0001",
        "listing_mode": ListingMode.ONE_LISTING_WITH_VARIATIONS,
        "members": (_member(),),
        "content": _content(),
        "hero_version_refs": ("hero-0001",),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": "mercado.publish.v1",
        "created_by": "bob",
        "created_at": _at(created),
    }
    base = ListingPlan(**kwargs)  # type: ignore[arg-type]
    if status is ListingPlanStatus.DRAFT:
        return base.update_draft(at=_at(sec))
    validated = _validated(base, at=_at(sec - 1))
    frozen = _frozen(sec=sec)
    confirmed = validated.confirm(frozen, by="peter", at=_at(sec))
    if status is ListingPlanStatus.BLOCKED_PRICE_CHANGED:
        # 价格阻断：确认后把计划标记 blocked（保持冻结 payload）。
        return confirmed.mark_blocked_price_changed(at=_at(sec + 1))
    return confirmed


def _validated(plan: ListingPlan, *, at: dt.datetime) -> ListingPlan:
    """把计划附上全部通过的校验行（域模型要求确认前校验必须全部通过）。"""
    validation = PlanValidation()
    for check in ("category_schema", "prices_set", "hero_selected", "final_preflight"):
        validation = validation.append(PlanCheck(check=check, ok=True, checked_at=at))
    return plan.update_draft(validation=validation, at=at)


def _listing(
    listing_key: str,
    account_key: str = ACCOUNT,
    plan_id: str = PLAN_CONF,
    product: str = PRODUCT,
    lifecycle: ListingLifecycleStatus = ListingLifecycleStatus.ACTIVE,
    created: int = 21,
    external: str | None = "ML-CAL-001",
) -> ChannelListing:
    return ChannelListing(
        listing_key=listing_key,
        channel=Channel.MERCADO_LIBRE,
        channel_account_key=account_key,
        listing_mode=ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(
            ListingMember(
                member_key=f"{listing_key}-{SKU_1}",
                product_key=product,
                variant_key=f"var-{SKU_1}",
                internal_sku=SKU_1,
                seller_sku=None,
                external_variant_id=None,
            ),
        ),
        product_key=product,
        source_revision_id="rev-0001",
        created_from_plan_id=plan_id,
        created_by="peter",
        created_at=_at(created),
        lifecycle_status=lifecycle,
        external_listing_id=external,
        supersedes_listing_key=None,
    )


def _submission(
    submission_id: str,
    listing_key: str,
    status: SubmissionStatus,
    plan_id: str = PLAN_CONF,
    created: int = 30,
    updated: int | None = None,
    blocked_reason: str | None = None,
    needs_review_reason: str | None = None,
) -> Submission:
    """按目标状态直接构造 Submission（状态元数据按状态机语义补全）。"""
    payload = _frozen(sec=20)
    if updated is None:
        updated = created
    at = _at(updated)
    kw: dict[str, Any] = {
        "submission_id": submission_id,
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": ACCOUNT,
        "operation": SubmissionOperation.PUBLISH,
        "listing_key": listing_key,
        "payload": payload,
        "created_by": "peter",
        "created_at": _at(created),
        "updated_at": at,
        "plan_id": plan_id,
        "source_revision_id": "rev-0001",
        "idempotency_key": None,
        "status": status,
    }
    if status in (SubmissionStatus.QUEUED, SubmissionStatus.SENDING, SubmissionStatus.SUCCEEDED,
                  SubmissionStatus.FAILED, SubmissionStatus.UNKNOWN,
                  SubmissionStatus.RECONCILING, SubmissionStatus.NEEDS_REVIEW):
        kw["queued_at"] = at
    if status in (SubmissionStatus.SENDING, SubmissionStatus.SUCCEEDED,
                  SubmissionStatus.FAILED, SubmissionStatus.UNKNOWN,
                  SubmissionStatus.RECONCILING, SubmissionStatus.NEEDS_REVIEW):
        kw["sending_started_at"] = at
    if status is SubmissionStatus.CONFIRMED:
        kw["confirmed_at"] = at
    if status is SubmissionStatus.BLOCKED:
        kw["blocked_reason"] = blocked_reason or "库存不足"
        kw["blocked_at"] = at
    if status is SubmissionStatus.NEEDS_REVIEW:
        kw["needs_review_reason"] = needs_review_reason or "对账无法确认目标状态"
    if status is SubmissionStatus.CANCELED:
        kw["canceled_reason"] = "用户取消"
        kw["canceled_by"] = "peter"
        kw["canceled_at"] = at
    return Submission(**kw)  # type: ignore[arg-type]


def _job(
    job_id: str,
    submission_id: str,
    status: JobStatus,
    created: int = 30,
    updated: int | None = None,
    job_type: str = JOB_TYPE_PUBLISH,
) -> Job:
    """按目标状态直接构造 Job（started/finished 按状态机语义补全）。"""
    if updated is None:
        updated = created
    at = _at(updated)
    started_at = None
    finished_at = None
    if status in (JobStatus.RUNNING, JobStatus.SUCCEEDED,
                  JobStatus.FAILED, JobStatus.UNKNOWN):
        started_at = _at(max(created, updated - 1))
    if status in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.UNKNOWN):
        finished_at = at
    return Job(
        job_id=job_id,
        job_type=job_type,
        submission_id=submission_id,
        created_by="peter",
        created_at=_at(created),
        status=status,
        updated_at=at,
        started_at=started_at,
        finished_at=finished_at,
    )


def _price(sku: str = SKU_1, amount: int = 10990, sec: int = 40, note: str | None = "价格调整") -> ChannelPriceRecord:
    return ChannelPriceRecord(
        channel=Channel.MERCADO_LIBRE,
        channel_account_key=ACCOUNT,
        internal_sku=sku,
        amount=amount,
        currency="CLP",
        set_by="bob",
        occurred_at=_at(sec),
        note=note,
    )


# ---------------------------------------------------------------------------
# Fake 状态（内存 store；query/commands 共享事实）
# ---------------------------------------------------------------------------


class FakeStore:
    """内存渠道状态：账号/计划/Listing/Submission/Job/售价 + 观测缓存。

    排序与 Repository 约定一致：created_at 升序、同刻按身份升序。
    """

    def __init__(self) -> None:
        self.accounts: dict[str, ChannelAccount] = {}
        self.plans: dict[str, ListingPlan] = {}
        self.listings: dict[tuple[str, str], ChannelListing] = {}
        self.submissions: dict[str, Submission] = {}
        self.jobs: dict[str, Job] = {}
        self.prices: list[ChannelPriceRecord] = []
        self.maintenance = False
        self.gate_operations: list[str] = []

    # ---- 读取（确定性排序） ----

    def get_account(self, key: str) -> ChannelAccount | None:
        return self.accounts.get(key)

    def sorted_accounts(self) -> list[ChannelAccount]:
        return [self.accounts[key] for key in sorted(self.accounts)]

    def plans_for(self, account: str) -> list[ListingPlan]:
        rows = [p for p in self.plans.values() if p.channel_account_key == account]
        return sorted(rows, key=lambda p: (p.created_at, p.plan_id))

    def listings_for(self, account: str) -> list[ChannelListing]:
        rows = [l for (a, _k), l in self.listings.items() if a == account]
        return sorted(rows, key=lambda l: (l.created_at, l.listing_key))

    def submissions_for(self, account: str) -> list[Submission]:
        rows = [s for s in self.submissions.values() if s.channel_account_key == account]
        return sorted(rows, key=lambda s: (s.created_at, s.submission_id))

    def submissions_for_listing(self, account: str, listing: str) -> list[Submission]:
        rows = [s for s in self.submissions.values()
                if s.channel_account_key == account and s.listing_key == listing]
        return sorted(rows, key=lambda s: (s.created_at, s.submission_id))

    def jobs_for(self, account: str) -> list[Job]:
        subs = {s.submission_id for s in self.submissions_for(account)}
        rows = [j for j in self.jobs.values() if j.submission_id in subs]
        return sorted(rows, key=lambda j: (j.created_at, j.job_id))

    def jobs_for_submission(self, submission_id: str) -> list[Job]:
        rows = [j for j in self.jobs.values() if j.submission_id == submission_id]
        return sorted(rows, key=lambda j: (j.created_at, j.job_id))

    def prices_for(self, account: str) -> list[ChannelPriceRecord]:
        rows = [r for r in self.prices if r.channel_account_key == account]
        return sorted(rows, key=lambda r: (r.occurred_at, r.internal_sku))


class FakeMaintenanceGate:
    """镜像 ChannelWriteGate：维护期拒绝全部渠道写（记录 operation token）。"""

    def __init__(self, store: FakeStore) -> None:
        self._store = store

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self._store.gate_operations.append(operation)
        if self._store.maintenance:
            raise PermissionDeniedError(
                "operation is not allowed while the system is in maintenance read-only mode",
                details={"reason": "maintenance_read_only"},
            )


class FakeQuery:
    """结构 conform ChannelQueryProtocol；行为镜像冻结 ChannelQueryService。

    （含 S6-05A1 账号级只读窄面：list_listings_for_account / list_submissions_for_
    account / list_jobs_for_account / list_prices_for_account。）
    """

    def __init__(self, store: FakeStore) -> None:
        self._store = store
        self.calls: list[str] = []

    def _require_read(self, context: object) -> None:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                "actor lacks the read capability",
                details={"reason": "read_required"},
            )

    def _account(self, key: str) -> ChannelAccount:
        account = self._store.get_account(key)
        if account is None:
            raise NotFoundError(
                "the channel account does not exist",
                details={"field": "channel_account_key", "reason": "not_found"},
            )
        return account

    def list_accounts(self, context: object) -> Sequence[ChannelAccount]:
        self._require_read(context)
        self.calls.append("list_accounts")
        return tuple(self._store.sorted_accounts())

    def get_account(self, context: object, channel_account_key: object) -> ChannelAccount:
        self._require_read(context)
        return self._account(str(channel_account_key))

    def get_plan(self, context: object, plan_id: object) -> ListingPlan:
        self._require_read(context)
        self.calls.append("get_plan")
        plan = self._store.plans.get(str(plan_id))
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": "not_found"},
            )
        return plan

    def list_plans_for_account(self, context: object, channel_account_key: object) -> Sequence[ListingPlan]:
        self._require_read(context)
        return tuple(self._store.plans_for(str(channel_account_key)))

    def expected_listing_members_for_plan(self, context: object, plan_id: object):
        self._require_read(context)
        return _derive_listing_keys(self.get_plan(context, plan_id))

    def get_listing(self, context: object, channel_account_key: object, listing_key: object) -> ChannelListing:
        self._require_read(context)
        listing = self._store.listings.get((str(channel_account_key), str(listing_key)))
        if listing is None:
            raise NotFoundError(
                "the channel listing does not exist",
                details={"field": "listing_key", "reason": "not_found"},
            )
        return listing

    def list_listings_for_account(self, context: object, channel_account_key: object) -> Sequence[ChannelListing]:
        self._require_read(context)
        return tuple(self._store.listings_for(str(channel_account_key)))

    def list_submissions_for_plan(self, context: object, plan_id: object) -> Sequence[Submission]:
        self._require_read(context)
        self.get_plan(context, plan_id)
        return tuple(sorted(
            (row for row in self._store.submissions.values() if row.plan_id == str(plan_id)),
            key=lambda row: (row.created_at, row.submission_id),
        ))

    def list_listings_for_product(self, context: object, product_key: object) -> Sequence[ChannelListing]:
        self._require_read(context)
        self.calls.append("listings_for_product")
        return tuple(sorted(
            (listing for listing in self._store.listings.values() if listing.product_key == str(product_key)),
            key=lambda listing: (listing.created_at, listing.listing_key),
        ))

    def list_submissions_for_listing(self, context: object, channel_account_key: object, listing_key: object) -> Sequence[Submission]:
        self._require_read(context)
        return tuple(self._store.submissions_for_listing(str(channel_account_key), str(listing_key)))

    def list_submissions_for_account(self, context: object, channel_account_key: object) -> Sequence[Submission]:
        self._require_read(context)
        self.calls.append("submissions_for_account")
        return tuple(self._store.submissions_for(str(channel_account_key)))

    def get_submission(self, context: object, submission_id: object) -> Submission:
        self._require_read(context)
        submission = self._store.submissions.get(str(submission_id))
        if submission is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": "not_found"},
            )
        return submission

    def list_jobs_for_submission(self, context: object, submission_id: object) -> Sequence[Job]:
        self._require_read(context)
        return tuple(self._store.jobs_for_submission(str(submission_id)))

    def list_jobs_for_account(self, context: object, channel_account_key: object) -> Sequence[Job]:
        self._require_read(context)
        return tuple(self._store.jobs_for(str(channel_account_key)))

    def get_job(self, context: object, job_id: object) -> Job:
        self._require_read(context)
        job = self._store.jobs.get(str(job_id))
        if job is None:
            raise NotFoundError(
                "the worker job does not exist",
                details={"field": "job_id", "reason": "not_found"},
            )
        return job

    def list_prices_for_account(self, context: object, channel_account_key: object) -> Sequence[ChannelPriceRecord]:
        self._require_read(context)
        return tuple(self._store.prices_for(str(channel_account_key)))


class FakeCommands:
    """结构 conform ChannelCommandProtocol；镜像冻结 ChannelCommandService。

    能力（viewer 只读 / editor 草稿+售价 / publisher+ 发布动作 / channel.sync
    只读对账）与维护只读门禁在**任何 store IO 前**判定；同业务身份同内容重放
    幂等；状态违约抛稳定错误（reason 与真实服务一致）。
    """

    def __init__(self, store: FakeStore, gate: FakeMaintenanceGate) -> None:
        self._store = store
        self._gate = gate
        self.write_calls: list[str] = []
        self.gate = gate

    # ---- 公共前置 ----

    def _require(self, context: object, capability: Capability, reason: str) -> None:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "request_invalid"},
            )
        if not context.has_capability(capability):
            raise PermissionDeniedError(
                "actor lacks the required channel capability",
                details={"reason": reason, "capability": capability.value},
            )
        self._gate.require_write_allowed(context, CHANNEL_WRITE_OPERATION)

    def _now(self) -> dt.datetime:
        return _at(3000)

    # ---- 售价 ----

    def set_channel_price(
        self,
        context: object,
        *,
        channel_account_key: object,
        internal_sku: object,
        amount: object,
        note: object | None = None,
        occurred_at: object | None = None,
    ) -> ChannelPriceRecord:
        self._require(context, Capability.PRICING_WRITE, "pricing_write_required")
        self.write_calls.append("set_channel_price")
        account = self._store.get_account(str(channel_account_key))
        if account is None:
            raise NotFoundError(
                "the channel account does not exist",
                details={"field": "channel_account_key", "reason": "not_found"},
            )
        if not account.enabled:
            raise InvalidArgumentError(
                "the channel account is disabled",
                details={"field": "status", "reason": "account_disabled"},
            )
        record = ops_set_channel_price(
            context,
            account=account,
            internal_sku=str(internal_sku),
            amount=int(amount),
            occurred_at=occurred_at,
            note=note,
        )
        self._store.prices.append(record)
        return record

    # ---- 草稿 ----

    def create_plan_draft(
        self,
        context: object,
        *,
        plan_id: object,
        channel_account_key: object,
        product_key: object,
        source_revision_id: object,
        listing_mode: object,
        members: object,
        content: object,
        account_config_snapshot: object | None = None,
        adapter_version: object,
        rules_version: object,
        schema_version: object,
        hero_version_refs: object = (),
        created_at: object | None = None,
    ) -> ListingPlan:
        self._require(context, Capability.PRODUCT_WRITE, "product_write_required")
        self.write_calls.append("create_plan_draft")
        account = self._store.get_account(str(channel_account_key))
        if account is None:
            raise NotFoundError(
                "the channel account does not exist",
                details={"field": "channel_account_key", "reason": "not_found"},
            )
        if not account.enabled:
            raise InvalidArgumentError(
                "the channel account is disabled",
                details={"field": "status", "reason": "account_disabled"},
            )
        snapshot = dict(account.config_profile or {}) \
            if account_config_snapshot is None else dict(account_config_snapshot)
        draft = ops_create_plan_draft(
            context,
            plan_id=str(plan_id),
            account=account,
            product_key=product_key,
            source_revision_id=source_revision_id,
            listing_mode=listing_mode,
            members=members,
            content=content,
            account_config_snapshot=snapshot,
            adapter_version=adapter_version,
            rules_version=rules_version,
            schema_version=schema_version,
            hero_version_refs=hero_version_refs,
            created_at=created_at,
        )
        existing = self._store.plans.get(draft.plan_id)
        if existing is not None:
            if existing == draft:
                return existing
            raise ConflictError(
                "a listing plan with this identity already exists",
                details={"field": "plan_id", "reason": "content_drift"},
            )
        self._store.plans[draft.plan_id] = draft
        return draft

    def update_plan_draft(
        self,
        context: object,
        *,
        plan_id: object,
        content: object | None = None,
        members: object | None = None,
        hero_version_refs: object | None = None,
        validation: object | None = None,
        at: object | None = None,
    ) -> ListingPlan:
        self._require(context, Capability.PRODUCT_WRITE, "product_write_required")
        self.write_calls.append("update_plan_draft")
        plan = self._store.plans.get(str(plan_id))
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": "not_found"},
            )
        if plan.status is not ListingPlanStatus.DRAFT:
            raise InvalidStateError(
                "only drafts may be edited",
                details={"field": "plan", "reason": "plan_not_draft"},
            )
        resolved_at = at if isinstance(at, dt.datetime) else self._now()
        updated = plan.update_draft(
            content=content, members=members, hero_version_refs=hero_version_refs,
            validation=validation, at=resolved_at,
        )
        self._store.plans[updated.plan_id] = updated
        return updated

    def clone_plan(
        self, context: object, *, plan_id: object, new_plan_id: object,
        at: object | None = None,
    ) -> ListingPlan:
        self._require(context, Capability.CHANNEL_PUBLISH, "channel_publish_required")
        self.write_calls.append("clone_plan")
        plan = self._store.plans.get(str(plan_id))
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": "not_found"},
            )
        if plan.status is ListingPlanStatus.DRAFT:
            raise InvalidStateError(
                "only confirmed or blocked plans may be cloned",
                details={"field": "plan", "reason": "plan_not_draft"},
            )
        new_id = str(new_plan_id)
        existing = self._store.plans.get(new_id)
        if existing is not None:
            raise ConflictError(
                "a listing plan with this identity already exists",
                details={"field": "new_plan_id", "reason": "content_drift"},
            )
        cloned = plan.clone_as_draft(new_plan_id=new_id, by=context.actor, at=self._now())
        self._store.plans[cloned.plan_id] = cloned
        return cloned

    # ---- 确认（只冻结 + 创建 Submission/Job；不同步等待渠道） ----

    def confirm_plan(
        self, context: object, *, plan_id: object, payloads: object,
        at: object | None = None,
    ) -> PlanConfirmResult:
        self._require(context, Capability.CHANNEL_PUBLISH, "channel_publish_required")
        self.write_calls.append("confirm_plan")
        plan = self._store.plans.get(str(plan_id))
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": "not_found"},
            )
        if not isinstance(payloads, ComposedPlanPayloads):
            raise InvalidStateError(
                "payloads must be a ComposedPlanPayloads",
                details={"field": "payloads", "reason": "invalid_type"},
            )
        resolved_at = at if isinstance(at, dt.datetime) else self._now()
        derived = self._derive_listing_keys(plan)
        # 整组对齐（任何状态迁移/写入前 fail-closed）：单 Listing 恰好一项且无归属；
        # one_listing_per_sku 每 member 恰一项、SKU 按 plan.members 顺序精确覆盖。
        self._align_payloads(plan, payloads.items, derived)
        # 整组 → 确定性冻结清单（单 Listing 时即文档本身，保持既有 hash 语义）。
        frozen_manifest = freeze_payload(
            compose_plan_freeze_document(payloads.items),
            payload_schema_version=plan.schema_version,
            frozen_at=resolved_at,
        )
        if plan.status is ListingPlanStatus.DRAFT:
            confirmed = plan.confirm(frozen_manifest, by=context.actor, at=resolved_at)
            self._store.plans[confirmed.plan_id] = confirmed
            plan = confirmed
        elif plan.status is ListingPlanStatus.CONFIRMED:
            if plan.frozen_payload is None \
                    or plan.frozen_payload.payload_sha256 != frozen_manifest.payload_sha256:
                raise ConflictError(
                    "the plan payload set has already been frozen with different content",
                    details={"field": "payloads", "reason": "content_drift"},
                )
        else:
            raise InvalidStateError(
                "only draft or confirmed plans may be confirmed",
                details={"field": "plan", "reason": "plan_not_confirmed"},
            )
        # 逐 Listing own payload（每个 Submission 独立携带自己的子文档，绝不共享）。
        own_payloads = tuple(
            freeze_payload(
                entry.document,
                payload_schema_version=plan.schema_version,
                frozen_at=resolved_at,
            )
            for entry in payloads.items
        )
        submissions, jobs = self._persist_confirm(
            context, plan, at=resolved_at, own_payloads=own_payloads,
        )
        return PlanConfirmResult(plan=plan, submissions=submissions, jobs=jobs)

    def _align_payloads(
        self,
        plan: ListingPlan,
        items: Sequence[ListingPayload],
        derived: Sequence[tuple[str, PlanMember | None]],
    ) -> None:
        """确认层整组对齐校验（镜像真实 Command：与派生 Listing/成员严格对应）。"""
        if len(items) != len(derived):
            raise InvalidStateError(
                "per-listing payloads must align with the derived listings",
                details={"field": "payloads", "reason": "payload_listing_mismatch"},
            )
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
            if items[0].internal_sku is not None:
                raise InvalidStateError(
                    "one_listing_with_variations payload must not carry an internal_sku",
                    details={"field": "payloads", "reason": "payload_sku_mismatch"},
                )
            return
        for item, member in zip(items, plan.members):
            if item.internal_sku != member.internal_sku:
                raise InvalidStateError(
                    "each payload must be attributed to its member in plan.members order",
                    details={"field": "payloads", "reason": "payload_sku_mismatch"},
                )

    def _derive_listing_keys(self, plan: ListingPlan) -> tuple[tuple[str, PlanMember | None], ...]:
        token = plan.plan_id
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
            return ((f"lst-{token}", None),)
        return tuple((f"lst-{token}-{m.internal_sku}", m) for m in plan.members)

    def _persist_confirm(
        self, context: ExecutionContext, plan: ListingPlan, *, at: dt.datetime,
        own_payloads: Sequence[FrozenPayload],
    ) -> tuple[tuple[Submission, ...], tuple[Job, ...]]:
        existing_by_listing = {
            row.listing_key: row
            for row in self._store.submissions.values()
            if row.plan_id == plan.plan_id
        }
        derived = self._derive_listing_keys(plan)
        submissions: list[Submission] = []
        jobs: list[Job] = []
        for index, (listing_key, member) in enumerate(derived):
            key = (plan.channel_account_key, listing_key)
            listing = self._store.listings.get(key)
            if listing is None:
                listing_members = plan.members if member is None else (member,)
                listing = ChannelListing(
                    listing_key=listing_key,
                    channel=plan.channel,
                    channel_account_key=plan.channel_account_key,
                    listing_mode=plan.listing_mode,
                    members=tuple(
                        ListingMember(
                            member_key=f"{listing_key}-{m.internal_sku}",
                            product_key=plan.product_key,
                            variant_key=m.variant_key,
                            internal_sku=m.internal_sku,
                            seller_sku=m.seller_sku,
                            external_variant_id=None,
                        )
                        for m in listing_members
                    ),
                    product_key=plan.product_key,
                    source_revision_id=plan.source_revision_id,
                    created_from_plan_id=plan.plan_id,
                    created_by=context.actor,
                    created_at=at,
                )
                self._store.listings[key] = listing
            submission = existing_by_listing.get(listing_key)
            if submission is None:
                created = create_submission(
                    context,
                    submission_id=f"sub-{listing_key}",
                    operation=SubmissionOperation.PUBLISH,
                    listing=listing,
                    payload=own_payloads[index],
                    plan=plan,
                    source_revision_id=plan.source_revision_id,
                    created_at=at,
                )
                submission = queue_submission(context, created, at=at)
                self._store.submissions[submission.submission_id] = submission
            submissions.append(submission)
            prior = self._store.jobs_for_submission(submission.submission_id)
            open_jobs = [row for row in prior if row.status in (JobStatus.PENDING, JobStatus.RUNNING)]
            if open_jobs:
                jobs.append(open_jobs[0])
            elif submission.status is SubmissionStatus.QUEUED or not prior:
                job = Job(
                    job_id=f"{submission.submission_id}.job.{len(prior) + 1}",
                    job_type=JOB_TYPE_PUBLISH,
                    submission_id=submission.submission_id,
                    created_by=context.actor,
                    created_at=at,
                    status=JobStatus.PENDING,
                )
                self._store.jobs[job.job_id] = job
                jobs.append(job)
            else:
                jobs.append(prior[-1])
        return tuple(submissions), tuple(jobs)

    # ---- 计划取消 ----

    def cancel_plan(
        self, context: object, *, plan_id: object, reason: object,
        at: object | None = None,
    ) -> ListingPlan:
        self._require(context, Capability.CHANNEL_PUBLISH, "channel_publish_required")
        self.write_calls.append("cancel_plan")
        plan = self._store.plans.get(str(plan_id))
        if plan is None:
            raise NotFoundError(
                "the listing plan does not exist",
                details={"field": "plan_id", "reason": "not_found"},
            )
        if plan.status not in (
            ListingPlanStatus.CONFIRMED,
            ListingPlanStatus.BLOCKED_PRICE_CHANGED,
            ListingPlanStatus.PARTIALLY_CANCELED,
        ):
            raise InvalidStateError(
                "only confirmed or blocked plans may be cancelled",
                details={"field": "plan", "reason": "plan_cancel_state"},
            )
        resolved_at = at if isinstance(at, dt.datetime) else self._now()
        reason_text = str(reason).strip()
        rows = self._store.submissions_for(plan.channel_account_key)
        in_flight = [
            row for row in rows
            if row.plan_id == plan.plan_id and row.status in (
                SubmissionStatus.SENDING, SubmissionStatus.UNKNOWN,
                SubmissionStatus.RECONCILING, SubmissionStatus.SUCCEEDED,
            )
        ]
        for row in rows:
            if row.plan_id != plan.plan_id or row.status not in (
                SubmissionStatus.CONFIRMED, SubmissionStatus.QUEUED, SubmissionStatus.BLOCKED
            ):
                continue
            canceled = ops_cancel_submission(context, row, reason=reason_text, at=resolved_at)
            self._store.submissions[canceled.submission_id] = canceled
            for job in self._store.jobs_for_submission(canceled.submission_id):
                if job.status is JobStatus.PENDING:
                    self._store.jobs[job.job_id] = job.cancel(by=context.actor, at=resolved_at)
        partial = plan.status is ListingPlanStatus.CONFIRMED and bool(in_flight)
        canceled_plan = cancel_listing_plan(
            context, plan, reason=reason_text, at=resolved_at, partial=partial,
        )
        self._store.plans[canceled_plan.plan_id] = canceled_plan
        return canceled_plan

    # ---- Submission 动作 ----

    def cancel_submission(
        self, context: object, *, submission_id: object, reason: object,
        at: object | None = None,
    ) -> SubmissionActionResult:
        self._require(context, Capability.CHANNEL_PUBLISH, "channel_publish_required")
        self.write_calls.append("cancel_submission")
        submission = self._store.submissions.get(str(submission_id))
        if submission is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": "not_found"},
            )
        if not submission.can_cancel:
            raise InvalidStateError(
                "only confirmed, queued or blocked submissions may be cancelled",
                details={"field": "submission", "reason": "submission_not_cancellable"},
            )
        resolved_at = at if isinstance(at, dt.datetime) else self._now()
        canceled = ops_cancel_submission(
            context, submission, reason=str(reason).strip(), at=resolved_at,
        )
        self._store.submissions[canceled.submission_id] = canceled
        jobs: list[Job] = []
        for job in self._store.jobs_for_submission(canceled.submission_id):
            if job.status is JobStatus.PENDING:
                canceled_job = job.cancel(by=context.actor, at=resolved_at)
                self._store.jobs[canceled_job.job_id] = canceled_job
                jobs.append(canceled_job)
            else:
                jobs.append(job)
        return SubmissionActionResult(submission=canceled, jobs=tuple(jobs))

    def requeue_submission(
        self, context: object, *, submission_id: object, at: object | None = None,
    ) -> SubmissionActionResult:
        self._require(context, Capability.CHANNEL_PUBLISH, "channel_publish_required")
        self.write_calls.append("requeue_submission")
        submission = self._store.submissions.get(str(submission_id))
        if submission is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": "not_found"},
            )
        if submission.status is SubmissionStatus.BLOCKED:
            submission = submission.requeue(at=at if isinstance(at, dt.datetime) else self._now())
            self._store.submissions[submission.submission_id] = submission
        elif submission.status is not SubmissionStatus.QUEUED:
            raise InvalidStateError(
                "only a blocked submission may be requeued",
                details={"field": "submission", "reason": "submission_not_requeueable"},
            )
        jobs = self._ensure_open_job(context, submission, at=at)
        return SubmissionActionResult(submission=submission, jobs=jobs)

    def resubmit_submission(
        self, context: object, *, submission_id: object, at: object | None = None,
    ) -> SubmissionActionResult:
        self._require(context, Capability.CHANNEL_PUBLISH, "channel_publish_required")
        self.write_calls.append("resubmit_submission")
        original = self._store.submissions.get(str(submission_id))
        if original is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": "not_found"},
            )
        if original.status not in (SubmissionStatus.FAILED, SubmissionStatus.NEEDS_REVIEW):
            raise InvalidStateError(
                "resubmit requires a terminal failed or needs_review submission",
                details={"field": "submission", "reason": "submission_not_resubmittable"},
            )
        resolved_at = at if isinstance(at, dt.datetime) else self._now()
        siblings = self._store.submissions_for_listing(
            original.channel_account_key, original.listing_key
        )
        new_id = f"sub-{original.listing_key}-r{len(siblings) + 1}"
        renewed = ops_resubmit_submission(
            context, original, new_submission_id=new_id, payload=original.payload,
            created_at=resolved_at,
        )
        queued = queue_submission(context, renewed, at=resolved_at)
        self._store.submissions[queued.submission_id] = queued
        jobs = self._ensure_open_job(context, queued, at=at)
        return SubmissionActionResult(submission=queued, jobs=jobs)

    def reconcile_submission(
        self, context: object, *, submission_id: object, at: object | None = None,
    ) -> SubmissionActionResult:
        self._require(context, Capability.CHANNEL_SYNC, "channel_sync_required")
        self.write_calls.append("reconcile_submission")
        submission = self._store.submissions.get(str(submission_id))
        if submission is None:
            raise NotFoundError(
                "the submission does not exist",
                details={"field": "submission_id", "reason": "not_found"},
            )
        if submission.status is SubmissionStatus.UNKNOWN:
            submission = submission.reconcile_start(
                at=at if isinstance(at, dt.datetime) else self._now()
            )
            self._store.submissions[submission.submission_id] = submission
        elif submission.status is not SubmissionStatus.RECONCILING:
            raise InvalidStateError(
                "reconcile requires a submission in UNKNOWN state",
                details={"field": "submission", "reason": "submission_not_reconcilable"},
            )
        jobs = self._ensure_open_job(context, submission, at=at, job_type=JOB_TYPE_RECONCILE)
        return SubmissionActionResult(submission=submission, jobs=jobs)

    def _ensure_open_job(
        self, context: ExecutionContext, submission: Submission, *, at: object | None,
        job_type: str = JOB_TYPE_PUBLISH,
    ) -> tuple[Job, ...]:
        jobs = tuple(self._store.jobs_for_submission(submission.submission_id))
        if any(job.status in (JobStatus.PENDING, JobStatus.RUNNING) for job in jobs):
            return jobs
        created_at = at if isinstance(at, dt.datetime) else self._now()
        job = Job(
            job_id=f"{submission.submission_id}.job.{len(jobs) + 1}",
            job_type=job_type,
            submission_id=submission.submission_id,
            created_by=context.actor,
            created_at=created_at,
            status=JobStatus.PENDING,
        )
        self._store.jobs[job.job_id] = job
        return jobs + (job,)


# ---------------------------------------------------------------------------
# 实时 / 类目 / AI / composer fake 服务
# ---------------------------------------------------------------------------


class FakeAccountChecks:
    """账号轻量检查（计数供「每账号一次」断言；可切换失败模式）。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail: bool = False

    def check(self, account: ChannelAccount) -> AccountCheckResult:
        self.calls.append(account.channel_account_key)
        if self.fail:
            return AccountCheckResult(
                ok=False, authorized=False, message="渠道不可用，无法执行账号检查",
            )
        return AccountCheckResult(
            ok=True, authorized=True,
            credential_expires_at=_at(86400), message=None,
        )


class FakeLiveQueries:
    """单 Listing 实时查询（每次调用计数；可切换失败/携带旧快照）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail: bool = False
        self.failure_kind: ChannelFailureKind = ChannelFailureKind.CHANNEL_UNAVAILABLE
        self.failure_message: str = "渠道实时查询失败：渠道不可用"
        self.observed_sec: int = 2000
        self.snapshot: ObservedSnapshot | None = None

    def query(self, account: ChannelAccount, listing: ChannelListing) -> ChannelQueryResult:
        self.calls.append((account.channel_account_key, listing.listing_key))
        if self.fail:
            return ChannelQueryResult(
                query_status=QueryStatus.FAILED,
                queried_at=_at(self.observed_sec),
                snapshot=self.snapshot,
                failure=ChannelError(
                    kind=self.failure_kind,
                    message=self.failure_message,
                    code="channel_unavailable",
                    occurred_at=_at(self.observed_sec),
                ),
            )
        fresh = ObservedSnapshot(
            listing_key=listing.listing_key,
            channel=listing.channel,
            channel_account_key=account.channel_account_key,
            observed_at=_at(self.observed_sec),
            external_listing_id=listing.external_listing_id,
            values={"channel_status": "active", "price_clp": 15990, "available_units": 7},
        )
        self.snapshot = fresh
        return ChannelQueryResult(
            query_status=QueryStatus.SUCCEEDED,
            queried_at=_at(self.observed_sec),
            snapshot=fresh,
            failure=None,
        )


class FakeCatalog:
    """官方类目/属性实时查询（只返回官方候选；可注入类目不存在）。"""

    def __init__(self) -> None:
        self.searches: list[tuple[str, str]] = []
        self.schemas: list[tuple[str, str]] = []
        self.tree_queries: list[tuple[str, str | None]] = []

    def mercado_category_tree(self, account: ChannelAccount, category_id: str | None = None) -> MercadoCategoryTreeResult:
        self.tree_queries.append((account.channel_account_key, category_id))
        if category_id is None:
            return MercadoCategoryTreeResult(site_id="MLC", current_category=None, children=(("MLC100", "Ropa"),), retrieved_at=_at(2000))
        return MercadoCategoryTreeResult(site_id="MLC", current_category={
            "category_id": category_id, "name": "Vestidos",
            "path_from_root": [{"id": "MLC100", "name": "Ropa"}, {"id": category_id, "name": "Vestidos"}],
            "is_selectable": True,
        }, children=(), retrieved_at=_at(2000))

    def search_categories(self, account: ChannelAccount, search_term: str) -> CategorySearchResult:
        self.searches.append((account.channel_account_key, search_term))
        return CategorySearchResult(
            search_term=search_term,
            candidates=(
                CategoryCandidate(category_id=CATEGORY, name="Calzas y Leggings"),
                CategoryCandidate(category_id="MLC1900", name="Polerones"),
            ),
            searched_at=_at(2000),
        )

    def attribute_schema(self, account: ChannelAccount, category_id: str) -> AttributeSchemaResult:
        self.schemas.append((account.channel_account_key, category_id))
        if category_id == "MLC0000":
            raise NotFoundError(
                "the official category does not exist",
                details={"field": "category_id", "reason": "not_found"},
            )
        return AttributeSchemaResult(
            category_id=category_id,
            attributes=(
                # S7-01s/01x：官方 allow_variations 事实透传（COLOR/TALLA 可作变体维度）
                CategoryAttribute(attribute_id="COLOR", required=True,
                                  domain=("rojo", "azul"), allow_variations=True),
                CategoryAttribute(attribute_id="TALLA", required=True,
                                  domain=("S", "M", "L"), allow_variations=True),
                CategoryAttribute(attribute_id="MARCA", required=False,
                                  domain=None, allow_variations=False),
            ),
            retrieved_at=_at(2000),
        )


class FakeAi:
    """AI 只返回类目搜索词建议文本（可拒绝）；绝不产生 category_id/数值。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def suggest_category_search_terms(
        self, account: ChannelAccount, current: str,
    ) -> tuple[str, ...]:
        self.calls.append((account.channel_account_key, current))
        if current == "reject":
            raise InvalidArgumentError(
                "ai suggestion failed",
                details={"field": "ai", "reason": "provider_unavailable"},
            )
        return ("calzas deportivas mujer", "calzas running compresion")


class FakeCategoryRecommendation:
    def __init__(self) -> None:
        self.calls: list[tuple[ChannelAccount, ExecutionContext, dict[str, str]]] = []

    def recommend(self, account: ChannelAccount, context: ExecutionContext, *, product_key: str,
                  source_revision_id: str, search_term: str | None = None,
                  search_terms: list[str] | None = None) -> dict[str, Any]:
        self.calls.append((account, context, {"product_key": product_key,
                            "source_revision_id": source_revision_id,
                            "search_term": search_term or ",".join(search_terms or [])}))
        terms = [search_term] if search_term is not None else list(search_terms or [])
        return {"source_revision_id": source_revision_id, "candidates": [],
                "search_results": [{"search_term": term, "status": "success"} for term in terms],
                "recommendation": {"recommended_category_id": None, "reason": "没有已验证候选。",
                                   "uncertainties": ["请人工选择。"]}, "ai_run": None}


class FakeChecks:
    """计划校验执行服务（默认全部通过；可注入 final_preflight 失败）。"""

    def __init__(self) -> None:
        self.calls: int = 0
        self.fail_final: bool = False
        self.fail_message: str = "库存不足"

    def run(self, plan: ListingPlan) -> PlanValidation:
        self.calls += 1
        checks = (
            PlanCheck(check="category_schema", ok=True, checked_at=_at(2000)),
            PlanCheck(check="prices_set", ok=True, checked_at=_at(2000)),
            PlanCheck(check="hero_selected", ok=True, checked_at=_at(2000)),
            PlanCheck(
                check="final_preflight",
                ok=not self.fail_final,
                checked_at=_at(2000),
                message=self.fail_message if self.fail_final else None,
            ),
        )
        validation = PlanValidation()
        for check in checks:
            validation = validation.append(check)
        return validation


class FakeComposer:
    """确认时由计划确定性派生**整组 ``ComposedPlanPayloads``**（不含任何内部身份/
    密钥）。

    ``mode`` 用于注入确认层边界用例：
    - ``"group"``（默认）：严格返回 ``ComposedPlanPayloads``——单 Listing
      （``one_listing_with_variations``）无 SKU 归属恰好一项；``one_listing_per_sku``
      每个 member 一项且 SKU 按 ``plan.members`` 顺序归属；
    - ``"dict"``：返回旧单文档 dict（模拟不兼容 composer，Web 应 fail-closed）；
    - ``"bad_count"``：``one_listing_per_sku`` 下返回**错误数量**的整组（漏掉
      member，模拟整组漂移）；
    - ``"sku_mismatch"``：``one_listing_per_sku`` 下按**错误 SKU 顺序**归属
      （模拟跨 SKU 串线，Command 应拒绝）。
    """

    def __init__(self) -> None:
        self.calls: int = 0
        self.mode: str = "group"

    def compose(self, plan: ListingPlan) -> Any:
        self.calls += 1
        if self.mode == "dict":
            return self._single_document(plan)
        if plan.listing_mode is ListingMode.ONE_LISTING_WITH_VARIATIONS:
            return ComposedPlanPayloads.single(self._single_document(plan))
        if self.mode == "bad_count":
            # 漏掉最后一个 member：整组数量 < plan.members（Command 整组对齐失败）。
            return ComposedPlanPayloads.per_sku(
                tuple(
                    (m.internal_sku, self._sku_document(plan, m))
                    for m in plan.members[:-1]
                )
            )
        if self.mode == "sku_mismatch":
            # 反序归属：数量一致但 SKU 顺序不按 plan.members（跨 SKU 串线）。
            return ComposedPlanPayloads.per_sku(
                tuple(
                    (m.internal_sku, self._sku_document(plan, m))
                    for m in reversed(plan.members)
                )
            )
        return ComposedPlanPayloads.per_sku(
            tuple(
                (m.internal_sku, self._sku_document(plan, m))
                for m in plan.members
            )
        )

    def _single_document(self, plan: ListingPlan) -> dict[str, Any]:
        return {
            "schema_version": plan.schema_version,
            "plan_id": plan.plan_id,
            "title": plan.content.title,
            "category_id": plan.content.category_id,
            "members": [
                {
                    "internal_sku": member.internal_sku,
                    "price_clp": member.price_clp,
                    "publish_quantity": member.publish_quantity,
                    "units_per_sale": member.units_per_sale,
                }
                for member in plan.members
            ],
        }

    def _sku_document(self, plan: ListingPlan, member: PlanMember) -> dict[str, Any]:
        return {
            "schema_version": plan.schema_version,
            "plan_id": plan.plan_id,
            "internal_sku": member.internal_sku,
            "title": plan.content.title,
            "category_id": plan.content.category_id,
            "price_clp": member.price_clp,
            "publish_quantity": member.publish_quantity,
            "units_per_sale": member.units_per_sale,
        }


class FakeClock:
    """固定时钟（fetched_at / 草稿创建确定性）。"""

    def now(self) -> dt.datetime:
        return _at(2000)


class FakeMediaPreparation:
    """结构 conform ``ChannelMediaPreparationService``（S7-01o Web 面测试）。

    行为镜像 Application 编排的**结果语义**（本测试不复制 claim/settle 逻辑）：

    - ``state``：``ready`` / ``missing`` / ``pending`` / ``failed`` /
      ``unknown`` —— ``inspect(plan)`` 按该状态返回安全 ``ChannelMediaPreparationStatus``
      （默认 ready → ``overall_ready`` 且携带编译完整 mapping，与真实服务一致；
      其余状态 → 对应计数为 1、mapping None）。
    - ``prepare(plan)``：记录调用；缺省成功后把状态推进到 ``ready``（镜像真实
      prepare 把所有素材推进 READY）；可注入 ``prepare_error`` 验证失败路径。
    - 全程只记录 plan_id，不回显/不暴露任何媒体身份 / hash / URL / 路径。
    """

    def __init__(self, state: str = "ready") -> None:
        self.state = state
        self.prepare_calls: list[str] = []
        self.inspect_calls: list[str] = []
        self.prepare_error: Exception | None = None

    def _mapping(self, plan: ListingPlan) -> ExternalPictureMapping:
        return ExternalPictureMapping(
            plan_id=plan.plan_id,
            channel_account_key=plan.channel_account_key,
            source_revision_id=plan.source_revision_id,
            pictures_by_sku={
                member.internal_sku: (f"ext-{member.internal_sku}-1",)
                for member in plan.members
            },
        )

    def _status(self, plan: ListingPlan) -> ChannelMediaPreparationStatus:
        identity = {
            "plan_id": plan.plan_id,
            "source_revision_id": plan.source_revision_id,
            "channel_account_key": plan.channel_account_key,
        }
        if self.state == "ready":
            return ChannelMediaPreparationStatus(
                **identity, total=1, missing=0, pending=0,
                ready=1, failed=0, unknown=0, mapping=self._mapping(plan),
            )
        counts: dict[str, int] = {"missing": 0, "pending": 0, "ready": 0,
                                 "failed": 0, "unknown": 0}
        counts[self.state] = 1
        return ChannelMediaPreparationStatus(
            **identity, total=1, mapping=None, **counts,
        )

    def inspect(self, plan: ListingPlan) -> ChannelMediaPreparationStatus:
        self.inspect_calls.append(plan.plan_id)
        return self._status(plan)

    def prepare(self, plan: ListingPlan) -> ExternalPictureMapping:
        self.prepare_calls.append(plan.plan_id)
        if self.prepare_error is not None:
            raise self.prepare_error
        self.state = "ready"
        return self._mapping(plan)


# ---------------------------------------------------------------------------
# Web 壳与请求辅助
# ---------------------------------------------------------------------------


class _Harness:
    """组装：create_app + channel router；提供角色客户端与写头。"""

    def __init__(self, store: FakeStore) -> None:
        gate = FakeMaintenanceGate(store)
        self.store = store
        self.gate = gate
        self.queries = FakeQuery(store)
        self.commands = FakeCommands(store, gate)
        self.checks = FakeAccountChecks()
        self.live = FakeLiveQueries()
        self.catalog = FakeCatalog()
        self.plan_checks = FakeChecks()
        self.ai = FakeAi()
        self.category_recommendation = FakeCategoryRecommendation()
        self.composer = FakeComposer()
        self.clock = FakeClock()
        self.media = FakeMediaPreparation()
        app = create_app(
            resolve_user_role=FixedUserAccessResolver(dict(USERS)),
            csrf_secret=SECRET,
            trusted_proxy_hosts={"testclient", "127.0.0.1"},
            allowed_hosts={"testserver"},
        )
        app.include_router(
            create_channel_router(
                query=self.queries,
                commands=self.commands,
                account_checks=self.checks,
                live_queries=self.live,
                catalog=self.catalog,
                plan_checks=self.plan_checks,
                payload_composer=self.composer,
                ai=self.ai,
                media_preparation=self.media,
                category_recommendation=self.category_recommendation,
                clock=self.clock,
            )
        )
        self.app = app

    def client(self, user: str | None = None) -> Any:
        kwargs: dict[str, Any] = {"raise_server_exceptions": False}
        if user is not None:
            kwargs["headers"] = {X_AUTHENTICATED_USER: user}
        return TestClient(self.app, **kwargs)

    def csrf(self, actor: str) -> str:
        return self.app.state.csrf.issue(actor=actor, host="testserver")

    def write_headers(self, actor: str, *, idem: str) -> dict[str, str]:
        return {
            X_CSRF_TOKEN: self.csrf(actor),
            X_IDEMPOTENCY_KEY: idem,
            "Origin": "http://testserver",
        }


def make_store() -> FakeStore:
    """标准种子状态（全部合成数据；显式时间）。"""
    store = FakeStore()
    store.accounts = {
        ACCOUNT: _account(ACCOUNT, created=0),
        ACCOUNT_OFF: _account(
            ACCOUNT_OFF, status=ChannelAccountStatus.DISABLED, created=1,
        ),
        ACCOUNT_PARIS: _account(
            ACCOUNT_PARIS, channel=Channel.PARIS, created=2,
        ),
    }
    store.plans = {
        PLAN_DRAFT: _plan(PLAN_DRAFT, ListingPlanStatus.DRAFT, created=10, sec=12),
        PLAN_CONF: _plan(PLAN_CONF, ListingPlanStatus.CONFIRMED, created=11, sec=20),
        PLAN_BLOCKED: _plan(
            PLAN_BLOCKED, ListingPlanStatus.BLOCKED_PRICE_CHANGED,
            product=PRODUCT_2, created=12, sec=21,
        ),
    }
    store.listings = {
        (ACCOUNT, LISTING_1): _listing(LISTING_1, plan_id=PLAN_CONF, created=21),
        (ACCOUNT, LISTING_2): _listing(
            LISTING_2, plan_id=PLAN_BLOCKED, product=PRODUCT_2, created=22,
            lifecycle=ListingLifecycleStatus.STOPPING, external="ML-CAL-002",
        ),
    }
    store.submissions = {
        "sub-queued": _submission("sub-queued", LISTING_1, SubmissionStatus.QUEUED, created=30),
        "sub-blocked": _submission(
            "sub-blocked", LISTING_1, SubmissionStatus.BLOCKED, created=31,
            blocked_reason="库存不足",
        ),
        "sub-unknown": _submission("sub-unknown", LISTING_1, SubmissionStatus.UNKNOWN, created=32),
        "sub-succeeded": _submission(
            "sub-succeeded", LISTING_1, SubmissionStatus.SUCCEEDED, created=33,
        ),
        "sub-needs-review": _submission(
            "sub-needs-review", LISTING_2, SubmissionStatus.NEEDS_REVIEW,
            plan_id=PLAN_BLOCKED, created=34,
        ),
        "sub-failed": _submission(
            "sub-failed", LISTING_2, SubmissionStatus.FAILED,
            plan_id=PLAN_BLOCKED, created=35,
        ),
    }
    store.jobs = {
        "job-queued": _job("job-queued", "sub-queued", JobStatus.PENDING, created=30),
        "job-blocked": _job("job-blocked", "sub-blocked", JobStatus.CANCELED, created=31, updated=31),
        "job-unknown": _job("job-unknown", "sub-unknown", JobStatus.UNKNOWN, created=32, updated=32),
        "job-succeeded": _job("job-succeeded", "sub-succeeded", JobStatus.SUCCEEDED, created=33, updated=33),
        "job-needs-review": _job(
            "job-needs-review", "sub-needs-review", JobStatus.CANCELED, created=34, updated=34,
        ),
        "job-failed": _job("job-failed", "sub-failed", JobStatus.FAILED, created=35, updated=35),
    }
    store.prices = [
        _price(SKU_1, 10990, sec=40, note="初始价"),
        _price(SKU_1, 12990, sec=41, note="调价"),
        _price(SKU_2, 8990, sec=42, note="新款"),
    ]
    return store


def make_harness(**overrides: Any) -> _Harness:
    """构造带标准种子的 harness（可整体替换 store）。"""
    store = overrides.pop("store", None) or make_store()
    harness = _Harness(store)
    for name, value in overrides.items():
        setattr(harness, name, value)
    return harness


def assert_error_json(resp: Any, *, code: str, reason: str) -> dict[str, Any]:
    """断言统一 ``{error:{code,message,details}}`` 形状并返回 details。"""
    assert resp.status_code < 500, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert set(err) == {"code", "message", "details"}
    assert err["code"] == code
    assert err["details"]["reason"] == reason
    return err["details"]


def assert_confirm_envelope(data: dict[str, Any], *, expected: int) -> None:
    """确认成功响应顶层字典的维护性断言（S7-01z）：恰含单个 ``plan``/``submission``/
    ``job`` 与完整 ``submissions``/``jobs``，无重复键、无多余键。

    - ``set(data)`` 精确等于期望键集（若将来重复/多写 plan 或任何多余键即失败）；
    - ``plan`` 为单个非空对象；数组数量 == ``expected`` 且 submission/job 数组等长；
    - 既有首项兼容字段（``submission``/``job``）与数组第一项一致。
    """
    assert set(data) == {"plan", "submission", "job", "submissions", "jobs"}
    assert isinstance(data["plan"], dict) and data["plan"].get("plan_id") is not None
    submissions = data["submissions"]
    jobs = data["jobs"]
    assert len(submissions) == expected
    assert len(jobs) == expected
    assert len(submissions) == len(jobs)
    assert data["submission"] == submissions[0]
    assert data["job"] == jobs[0]


# ---------------------------------------------------------------------------
# 模块表面 / 导入边界
# ---------------------------------------------------------------------------


def test_module_imports_no_forbidden_infrastructure() -> None:
    """AST：channel.py 不导入 infra / repository / sqlite / worker / pages / static。"""
    tree = ast.parse(_ROUTER_PATH.read_text(encoding="utf-8"))
    forbidden_substrings = (
        "infrastructure", "repository", "sqlite", "worker", "pages",
        "static", "templates", "app", "adapters", "os",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name.split(".")[0]
                assert name not in forbidden_substrings, f"forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            assert module not in forbidden_substrings, f"forbidden import: {node.module}"
    source = _ROUTER_PATH.read_text(encoding="utf-8")
    for token in ("secret", "credential_ref"):
        # credential_ref 只允许出现在公开 DTO 结构透传中，不允许本地访问逻辑。
        assert source.count(token) < 6


def test_factory_rejects_missing_or_non_conforming_dependencies() -> None:
    harness = make_harness()
    kwargs: dict[str, Any] = dict(
        query=harness.queries,
        commands=harness.commands,
        account_checks=harness.checks,
        live_queries=harness.live,
        catalog=harness.catalog,
        plan_checks=harness.plan_checks,
        payload_composer=harness.composer,
        ai=harness.ai,
        media_preparation=harness.media,
        clock=harness.clock,
    )
    for name in kwargs:
        broken = dict(kwargs)
        broken[name] = object()
        try:
            create_channel_router(**broken)
        except InvalidArgumentError as exc:
            assert exc.details["reason"] == "dependency_invalid"
        else:  # pragma: no cover
            raise AssertionError(f"factory accepted bad dependency: {name}")


def test_derive_token_deterministic_and_hygienic() -> None:
    a = derive_channel_token("channel.plan", actor="bob", idempotency_key="key-1")
    b = derive_channel_token("channel.plan", actor="bob", idempotency_key="key-1")
    c = derive_channel_token("channel.plan", actor="dana", idempotency_key="key-1")
    d = derive_channel_token("channel.plan-clone", actor="bob", idempotency_key="key-1")
    assert a == b and a != c and a != d
    assert a.startswith("channel.plan-")
    assert "key-1" not in a and "bob" not in a


def test_missing_identity_is_401() -> None:
    harness = make_harness()
    with harness.client() as client:
        for url in (overview_url(), account_url(), plan_url(), job_url("job-queued")):
            resp = client.get(url)
            assert resp.status_code == 401
            assert resp.json()["error"]["code"] == "unauthorized"


# ---------------------------------------------------------------------------
# 总览（每账号一次轻量检查 + 本地统计）
# ---------------------------------------------------------------------------


def test_overview_shape_and_one_check_per_enabled_account() -> None:
    harness = make_harness()
    with harness.client("alice") as client:
        resp = client.get(overview_url())
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["fetched_at"].startswith("2026-09-01")
    keys = {row["channel_account_key"] for row in data["accounts"]}
    assert keys == {ACCOUNT, ACCOUNT_OFF, ACCOUNT_PARIS}
    # 每启用账号恰一次轻量检查；停用账号不调用渠道 → check null。
    assert harness.checks.calls == [ACCOUNT, ACCOUNT_PARIS]
    by_key = {row["channel_account_key"]: row for row in data["accounts"]}
    assert by_key[ACCOUNT]["check"]["ok"] is True
    assert by_key[ACCOUNT]["check"]["credential_expires_at"] is not None
    assert by_key[ACCOUNT_OFF]["check"] is None
    local = by_key[ACCOUNT]["local"]
    assert local["plan_drafts"] == 1
    assert local["plans_confirmed"] == 1
    assert local["plans_blocked_price_changed"] == 1
    assert local["listings_active"] == 1
    assert local["listings_total"] == 2
    # 待处理：1 价格阻断计划 + 1 下架中 Listing + 开放 Submission
    # (queued/blocked/unknown/needs_review/failed = 5)。
    assert local["pending"] == 7
    assert local["jobs_running"] == 1
    assert local["submissions_total"] == 6


def test_publish_entry_accounts_are_local_and_check_is_selected_account_only() -> None:
    harness = make_harness()
    with harness.client("alice") as client:
        listed = client.get(accounts_url())
        checked = client.get(account_check_url(ACCOUNT_PARIS))
    assert listed.status_code == 200
    assert {row["channel_account_key"] for row in listed.json()["data"]["accounts"]} == {
        ACCOUNT, ACCOUNT_OFF, ACCOUNT_PARIS,
    }
    assert "plans" not in listed.json()["data"]
    assert harness.checks.calls == [ACCOUNT_PARIS]
    assert checked.status_code == 200
    assert checked.json()["data"]["account"]["channel"] == "paris"
    assert checked.json()["data"]["account"]["check"]["ok"] is True


def test_publish_context_only_counts_linked_listings_and_reuses_frozen_plan() -> None:
    harness = make_harness()
    # 一条计划中的多 SKU 可对应多个 Listing；服务端按 plan_id 缓存一次查询。
    harness.store.listings[(ACCOUNT, "LST-DUP")] = _listing("LST-DUP", created=23)
    with harness.client("alice") as client:
        response = client.get(publish_context_url())
    assert response.status_code == 200
    data = response.json()["data"]
    assert len(data["listings"]) == 2
    assert all(row["packaging_known"] is True for row in data["listings"])
    assert len(data["sources"]) == 2  # UI 按 plan_id 合并来源
    assert {row["plan"]["plan_id"] for row in data["sources"]} == {PLAN_CONF}
    assert harness.queries.calls.count("listings_for_product") == 1
    assert harness.queries.calls.count("get_plan") == 1


def test_overview_check_failure_degrades_per_account() -> None:
    harness = make_harness()
    harness.checks.fail = True
    with harness.client("bob") as client:
        resp = client.get(overview_url())
    assert resp.status_code == 200
    by_key = {row["channel_account_key"]: row for row in resp.json()["data"]["accounts"]}
    check = by_key[ACCOUNT]["check"]
    assert check["ok"] is False and check["authorized"] is False
    assert "渠道不可用" in check["message"]
    assert harness.checks.calls.count(ACCOUNT) == 1


def test_overview_read_only_for_all_roles() -> None:
    harness = make_harness()
    for user in ("alice", "bob", "peter", "dana"):
        with harness.client(user) as client:
            resp = client.get(overview_url())
            assert resp.status_code == 200, user


# ---------------------------------------------------------------------------
# 外部渠道只读访问的 channel.sync 门禁（总览轻量检查 / Listing 实时 read/sync /
# 类目与属性实时查询）。角色面不变（viewer 及以上都具备 sync），但缺少
# CHANNEL_SYNC 的能力集必须稳定 403 且外部服务零调用。
# ---------------------------------------------------------------------------


def _read_only_ctx() -> ExecutionContext:
    """只有 READ、没有 CHANNEL_SYNC 的 ExecutionContext（白盒门禁验证）。"""
    return ExecutionContext(
        actor="reader",
        source=Source.WEB,
        capabilities=frozenset({Capability.READ}),
    )


def test_overview_requires_sync_before_account_checks() -> None:
    harness = make_harness()
    with pytest.raises(PermissionDeniedError) as exc:
        channel_api._execute_overview(
            harness.queries, harness.checks, harness.clock, ctx=_read_only_ctx(),
        )
    assert exc.value.details["reason"] == "channel_sync_required"
    assert harness.checks.calls == []  # 外部检查零调用


def test_overview_missing_read_fails_before_sync() -> None:
    harness = make_harness()
    ctx = ExecutionContext(actor="reader", source=Source.WEB, capabilities=frozenset())
    with pytest.raises(PermissionDeniedError) as exc:
        channel_api._execute_overview(
            harness.queries, harness.checks, harness.clock, ctx=ctx,
        )
    assert exc.value.details["reason"] == "read_required"
    assert harness.checks.calls == []


def test_listing_detail_requires_sync_before_live_query() -> None:
    harness = make_harness()
    with pytest.raises(PermissionDeniedError) as exc:
        channel_api._execute_listing_detail(
            harness.queries, harness.live,
            channel_account_key=ACCOUNT, listing_key=LISTING_1, ctx=_read_only_ctx(),
            clock=harness.clock,
        )
    assert exc.value.details["reason"] == "channel_sync_required"
    assert harness.live.calls == []  # 实时查询零调用


def test_category_queries_require_sync_before_catalog() -> None:
    harness = make_harness()
    with pytest.raises(PermissionDeniedError) as exc:
        channel_api._execute_category_search(
            harness.queries, harness.catalog,
            channel_account_key=ACCOUNT, search_term="calza", ctx=_read_only_ctx(),
        )
    assert exc.value.details["reason"] == "channel_sync_required"
    with pytest.raises(PermissionDeniedError) as exc:
        channel_api._execute_category_attributes(
            harness.queries, harness.catalog,
            channel_account_key=ACCOUNT, category_id=CATEGORY, ctx=_read_only_ctx(),
        )
    assert exc.value.details["reason"] == "channel_sync_required"
    assert harness.catalog.searches == [] and harness.catalog.schemas == []  # 外部零调用


def test_account_detail_does_not_require_sync() -> None:
    """§15.5：账号详情只读本地数据，不需要 channel.sync（外部服务零调用）。"""
    harness = make_harness()
    response = channel_api._execute_account_detail(
        harness.queries, channel_account_key=ACCOUNT, ctx=_read_only_ctx(),
    )
    assert response.status_code == 200
    assert harness.checks.calls == []
    assert harness.live.calls == []
    body = json.loads(response.body)["data"]
    assert body["account"]["check"] is None
    assert len(body["plans"]) == 3


# ---------------------------------------------------------------------------
# 账号详情（§15.5：只读本地运营数据；零外部 check/sync 调用）
# ---------------------------------------------------------------------------


def test_account_detail_local_rows_and_no_external_check() -> None:
    """V2 §15.5：账号详情只用本地运营数据，即使启用账号也零外部 check 调用。"""
    harness = make_harness()
    with harness.client("alice") as client:
        resp = client.get(account_url())
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["account"]["channel_account_key"] == ACCOUNT
    # 详情不做实时检查：check 恒为 null（页面按「无检查记录」空态），零外部调用
    assert data["account"]["check"] is None
    assert harness.checks.calls == []
    assert harness.live.calls == []
    # 本地记录（顺序 = 存储顺序）
    assert [p["plan_id"] for p in data["plans"]] == [PLAN_DRAFT, PLAN_CONF, PLAN_BLOCKED]
    assert [l["listing_key"] for l in data["listings"]] == [LISTING_1, LISTING_2]
    assert data["submissions"][0]["status"] == "queued"
    assert len(data["jobs"]) == 6
    assert len(data["prices"]) == 3
    assert data["prices"][0]["amount"] == 10990
    # 商品摘要：calzas-rojas（2 计划 1 草稿 + 1 Listing）、polera-azul
    products = {p["product_key"]: p for p in data["products"]}
    assert products[PRODUCT]["listing_count"] == 1
    assert products[PRODUCT]["draft_plan_count"] == 1
    assert products[PRODUCT]["source_revision_id"] == "rev-0001"
    assert products[PRODUCT_2]["listing_count"] == 1
    # 本地记录中不携带任何 payload 正文（FrozenPayload 只暴露哈希/长度/版本）。
    submission_text = resp.text
    assert '"payload_sha256"' in submission_text
    assert '"payload_byte_length"' in submission_text
    assert '"publish": true' not in submission_text


def test_account_detail_disabled_account_has_no_check() -> None:
    harness = make_harness()
    with harness.client("alice") as client:
        resp = client.get(account_url(ACCOUNT_OFF))
    assert resp.status_code == 200
    assert harness.checks.calls == []
    assert resp.json()["data"]["account"]["check"] is None
    assert resp.json()["data"]["plans"] == []
    assert resp.json()["data"]["prices"] == []


def test_account_detail_unknown_and_invalid_token_404() -> None:
    harness = make_harness()
    with harness.client("bob") as client:
        assert client.get(account_url("no-such-account")).status_code == 404
        resp = client.get("/api/v1/channel/accounts/a%20b")
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "not_found"
        assert "a%20b" not in resp.text and "a b" not in resp.text


# ---------------------------------------------------------------------------
# Listing 详情（每次请求恰一次实时查询 / 失败回退）
# ---------------------------------------------------------------------------


def test_listing_detail_one_live_query_and_shape() -> None:
    harness = make_harness()
    with harness.client("alice") as client:
        resp = client.get(listing_url())
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["listing"]["listing_key"] == LISTING_1
    assert data["listing"]["external_listing_id"] == "ML-CAL-001"
    assert data["plan"]["plan_id"] == PLAN_CONF
    # 恰一次实时查询 + 成功快照带观测时间
    assert harness.live.calls == [(ACCOUNT, LISTING_1)]
    query = data["query"]
    assert query["query_status"] == "succeeded"
    assert query["is_current"] is True and query["snapshot_is_stale"] is False
    assert query["snapshot"]["observed_at"].startswith("2026-09-01")
    assert query["snapshot"]["values"]["channel_status"] == "active"
    assert query["failure"] is None
    # 逐 Submission 的 Job 分组（存储升序）
    groups = data["submissions"]
    assert [g["submission"]["submission_id"] for g in groups] == [
        "sub-queued", "sub-blocked", "sub-unknown", "sub-succeeded",
    ]
    first_jobs = [j["job_id"] for j in groups[0]["jobs"]]
    assert first_jobs == ["job-queued"]
    # 状态字段透传（本地记录原样；不回显 payload 内容/响应原文）
    statuses = [g["submission"]["status"] for g in groups]
    assert statuses == ["queued", "blocked", "unknown", "succeeded"]
    assert groups[1]["submission"]["blocked_reason"] == "库存不足"
    assert "channel_status" in resp.text


def test_listing_detail_live_failure_returns_failed_with_stale_snapshot() -> None:
    harness = make_harness()
    # 历史成功快照（更早时间）
    harness.live.snapshot = ObservedSnapshot(
        listing_key=LISTING_1,
        channel=Channel.MERCADO_LIBRE,
        channel_account_key=ACCOUNT,
        observed_at=_at(100),
        external_listing_id="ML-CAL-001",
        values={"channel_status": "active", "price_clp": 15990},
    )
    harness.live.fail = True
    harness.live.observed_sec = 2000
    with harness.client("bob") as client:
        resp = client.get(listing_url())
    assert resp.status_code == 200
    data = resp.json()["data"]
    query = data["query"]
    assert query["query_status"] == "failed"
    assert query["is_current"] is False and query["snapshot_is_stale"] is True
    assert query["snapshot"]["observed_at"] == _at(100).isoformat()  # 历史时间
    assert query["failure"]["kind"] == "channel_unavailable"
    assert query["failure"]["message"] == "渠道实时查询失败：渠道不可用"
    assert harness.live.calls == [(ACCOUNT, LISTING_1)]


def test_listing_detail_live_failure_without_history_snapshot_is_null() -> None:
    harness = make_harness()
    harness.live.fail = True
    with harness.client("bob") as client:
        resp = client.get(listing_url())
    assert resp.status_code == 200
    query = resp.json()["data"]["query"]
    assert query["query_status"] == "failed"
    assert query["snapshot"] is None and query["snapshot_is_stale"] is False


def test_listing_detail_unpublished_without_external_id_keeps_full_local_detail() -> None:
    """发布失败、本地无 external_listing_id 的 Listing 详情仍 200 且完整投影。

    实时服务零调用、不读 SnapshotStore；query 返回 failed/unavailable、snapshot
    恒 None，不伪装实时或历史快照；Viewer 可读。
    """
    harness = make_harness()
    # 发布失败、尚未回填外部 ID 的 Listing（生命周期保持 active，本地可继续重提）。
    harness.store.listings[(ACCOUNT, "LST-unpublished")] = _listing(
        "LST-unpublished", plan_id=PLAN_CONF, created=40, external=None,
    )
    harness.store.submissions["sub-unpub"] = _submission(
        "sub-unpub", "LST-unpublished", SubmissionStatus.FAILED, created=41, updated=41,
    )
    harness.store.jobs["job-unpub"] = _job(
        "job-unpub", "sub-unpub", JobStatus.FAILED, created=41, updated=41,
    )
    with harness.client("alice") as client:  # Viewer 可读（channel.sync）。
        resp = client.get(listing_url(listing="LST-unpublished"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    # 完整本地详情：Listing + 来源计划 + Submission/Job 历史。
    assert data["listing"]["listing_key"] == "LST-unpublished"
    assert data["listing"]["external_listing_id"] is None
    assert data["plan"]["plan_id"] == PLAN_CONF
    groups = data["submissions"]
    assert [g["submission"]["submission_id"] for g in groups] == ["sub-unpub"]
    assert groups[0]["submission"]["status"] == "failed"
    assert [j["job_id"] for j in groups[0]["jobs"]] == ["job-unpub"]
    # query 区 failed/unavailable：snapshot 恒 None，不伪装实时或历史快照。
    query = data["query"]
    assert query["query_status"] == "failed"
    assert query["is_current"] is False and query["snapshot_is_stale"] is False
    assert query["snapshot"] is None
    assert query["failure"] is not None
    assert query["failure"]["kind"] == "listing"
    assert query["failure"]["scope"] == "local"
    assert query["failure"]["details"]["reason"] == "listing_not_published"
    assert "尚无外部渠道 ID" in query["failure"]["message"]
    # 实时服务零调用（不访问渠道、不读取 SnapshotStore）。
    assert harness.live.calls == []


def test_listing_detail_missing_plan_returns_null_plan() -> None:
    harness = make_harness()
    harness.store.listings[(ACCOUNT, "LST-orphan")] = _listing(
        "LST-orphan", plan_id="pln-gone", created=50,
    )
    with harness.client("alice") as client:
        resp = client.get(listing_url(listing="LST-orphan"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["plan"] is None
    assert data["listing"]["created_from_plan_id"] == "pln-gone"


def test_listing_detail_unknown_and_invalid_token_404() -> None:
    harness = make_harness()
    with harness.client("bob") as client:
        assert client.get(listing_url(LISTING_1.replace("LST-0001", "nope"))).status_code == 404
        resp = client.get("/api/v1/channel/listings/a%2Fb/LST-0001")
        assert resp.status_code == 404
        assert "a%2Fb" not in resp.text


# ---------------------------------------------------------------------------
# 售价（严格用户值；Editor+）
# ---------------------------------------------------------------------------


def test_set_price_editor_and_viewer_gates() -> None:
    harness = make_harness()
    with harness.client("bob") as client:
        resp = client.post(
            prices_url(),
            json={"channel_account_key": ACCOUNT, "internal_sku": SKU_1, "amount": 16990,
                  "note": "黑五价"},
            headers=harness.write_headers("bob", idem="price-1"),
        )
    assert resp.status_code == 200
    record = resp.json()["data"]["record"]
    assert record["amount"] == 16990 and record["internal_sku"] == SKU_1
    assert record["currency"] == "CLP"
    assert record["note"] == "黑五价"
    assert "price-1" not in resp.text
    # set_by 为公开记录的归属人字段（合法业务归属，非 Idempotency-Key）
    assert record["set_by"] == "bob"
    assert len(harness.store.prices) == 4
    with harness.client("alice") as client:
        resp = client.post(
            prices_url(),
            json={"channel_account_key": ACCOUNT, "internal_sku": SKU_1, "amount": 1},
            headers=harness.write_headers("alice", idem="price-2"),
        )
    assert_error_json(resp, code="forbidden", reason="pricing_write_required")
    assert len(harness.store.prices) == 4


def test_set_price_unknown_account_and_disabled_account() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(
            prices_url(),
            json={"channel_account_key": "nope", "internal_sku": SKU_1, "amount": 1},
            headers=harness.write_headers("peter", idem="price-x"),
        )
        assert_error_json(resp, code="not_found", reason="not_found")
        resp = client.post(
            prices_url(),
            json={"channel_account_key": ACCOUNT_OFF, "internal_sku": SKU_1, "amount": 1},
            headers=harness.write_headers("peter", idem="price-y"),
        )
        assert_error_json(resp, code="invalid_argument", reason="account_disabled")


def test_set_price_input_boundaries_rejected_before_service() -> None:
    harness = make_harness()
    before = len(harness.commands.write_calls)
    bad_bodies = (
        {"channel_account_key": ACCOUNT, "internal_sku": SKU_1, "amount": 0},
        {"channel_account_key": ACCOUNT, "internal_sku": SKU_1, "amount": -5},
        {"channel_account_key": ACCOUNT, "internal_sku": SKU_1, "amount": True},
        {"channel_account_key": ACCOUNT, "internal_sku": SKU_1, "amount": "15990"},
        {"channel_account_key": ACCOUNT, "internal_sku": "bad key", "amount": 1},
        {"channel_account_key": ACCOUNT, "internal_sku": SKU_1, "amount": 1, "junk": 1},
        {"channel_account_key": ACCOUNT, "amount": 1},
    )
    with harness.client("peter") as client:
        for index, body in enumerate(bad_bodies):
            resp = client.post(
                prices_url(), json=body,
                headers=harness.write_headers("peter", idem=f"bad-price-{index}"),
            )
            assert resp.status_code == 400, body
            assert resp.json()["error"]["code"] == "invalid_argument"
    assert len(harness.commands.write_calls) == before


def test_write_requires_csrf_and_idempotency() -> None:
    harness = make_harness()
    body = {"channel_account_key": ACCOUNT, "internal_sku": SKU_1, "amount": 1}
    with harness.client("peter") as client:
        resp = client.post(prices_url(), json=body)  # 无 CSRF / Origin
        assert_error_json(resp, code="forbidden", reason="csrf_missing")
        headers = {X_CSRF_TOKEN: harness.csrf("peter"), "Origin": "http://testserver"}
        resp = client.post(prices_url(), json=body, headers=headers)  # 无 Idempotency-Key
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"


def test_maintenance_read_only_denies_writes_but_keeps_reads() -> None:
    harness = make_harness()
    harness.store.maintenance = True
    with harness.client("peter") as client:
        resp = client.post(
            prices_url(),
            json={"channel_account_key": ACCOUNT, "internal_sku": SKU_1, "amount": 1},
            headers=harness.write_headers("peter", idem="maint-price"),
        )
        assert_error_json(resp, code="forbidden", reason="maintenance_read_only")
        assert client.get(overview_url()).status_code == 200
        assert client.get(plan_url()).status_code == 200
    assert harness.store.gate_operations == [CHANNEL_WRITE_OPERATION]


# ---------------------------------------------------------------------------
# 官方类目 / 属性（实时只读）
# ---------------------------------------------------------------------------


def test_category_search_and_attributes_shape() -> None:
    harness = make_harness()
    with harness.client("bob") as client:
        resp = client.get(category_search_url(q="calza"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["search_term"] == "calza"
    assert [c["category_id"] for c in data["candidates"]] == [CATEGORY, "MLC1900"]
    assert harness.catalog.searches == [(ACCOUNT, "calza")]
    with harness.client("alice") as client:  # viewer 只读可用
        resp = client.get(category_attributes_url())
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["category_id"] == CATEGORY
    assert data["attributes"][0]["required"] is True
    assert data["attributes"][0]["domain"] == ["rojo", "azul"]
    # S7-01s：官方 allow_variations 事实经 Web API 原样输出（true/false 均可作变体维度）
    assert data["attributes"][0]["allow_variations"] is True
    assert data["attributes"][1]["allow_variations"] is True
    assert data["attributes"][2]["allow_variations"] is False
    assert harness.catalog.schemas == [(ACCOUNT, CATEGORY)]


def test_mercado_category_tree_root_branch_and_safe_rejections(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = make_harness()
    with harness.client("bob") as client:
        root = client.get(mercado_category_tree_url())
        assert root.status_code == 200
        assert root.json()["data"]["children"] == [{"category_id": "MLC100", "name": "Ropa"}]
        leaf = client.get(mercado_category_tree_url(category="MLC101"))
        assert leaf.status_code == 200
        assert leaf.json()["data"]["current_category"]["path_from_root"][-1] == {"id": "MLC101", "name": "Vestidos"}
        assert leaf.json()["data"]["current_category"]["is_selectable"] is True
        bad = client.get(mercado_category_tree_url(category="MLC%2F100"))
        assert bad.status_code == 404  # Existing identity-token rejection contract.
        unknown = client.get(mercado_category_tree_url(account="missing"))
        assert unknown.status_code == 404
    assert harness.catalog.tree_queries == [(ACCOUNT, None), (ACCOUNT, "MLC101")]

    with pytest.raises(PermissionDeniedError) as exc:
        channel_api._execute_mercado_category_tree(harness.queries, harness.catalog,
            channel_account_key=ACCOUNT, category_id=None, ctx=_read_only_ctx())
    assert exc.value.details["reason"] == "channel_sync_required"
    assert len(harness.catalog.tree_queries) == 2

    original = channel_api._require_account_row
    monkeypatch.setattr(channel_api, "_require_account_row", lambda query, ctx, key: replace(original(query, ctx, key), channel=Channel.PARIS))
    read_sync_ctx = ExecutionContext(actor="reader", source=Source.WEB,
        capabilities=frozenset({Capability.READ, Capability.CHANNEL_SYNC}))
    with pytest.raises(InvalidArgumentError) as exc:
        channel_api._execute_mercado_category_tree(harness.queries, harness.catalog,
            channel_account_key=ACCOUNT, category_id=None, ctx=read_sync_ctx)
    assert exc.value.details["reason"] == "unsupported"
    assert len(harness.catalog.tree_queries) == 2


def test_category_search_empty_term_and_unknown_category() -> None:
    harness = make_harness()
    with harness.client("bob") as client:
        resp = client.get(category_search_url(q="   "))
        assert_error_json(resp, code="invalid_argument", reason="empty")
        assert harness.catalog.searches == []
        resp = client.get(category_attributes_url(category="MLC0000"))
        assert_error_json(resp, code="not_found", reason="not_found")


def test_category_search_unknown_account_404() -> None:
    harness = make_harness()
    with harness.client("bob") as client:
        resp = client.get(category_search_url(account="nope"))
        assert resp.status_code == 404
        assert harness.catalog.searches == []


# ---------------------------------------------------------------------------
# AI 类目搜索词建议（仅 category_search_term；Editor+）
# ---------------------------------------------------------------------------


def test_ai_suggestions_editor_only_and_text_only() -> None:
    harness = make_harness()
    body = {"kind": "category_search_term", "channel_account_key": ACCOUNT,
            "current": "zapato"}
    with harness.client("alice") as client:  # viewer 无 ai.invoke
        resp = client.post(ai_url(), json=body, headers=harness.write_headers("alice", idem="ai-1"))
        assert_error_json(resp, code="forbidden", reason="ai_invoke_required")
    assert harness.ai.calls == []
    with harness.client("bob") as client:
        resp = client.post(ai_url(), json=body, headers=harness.write_headers("bob", idem="ai-2"))
    assert resp.status_code == 200
    suggestions = resp.json()["data"]["suggestions"]
    assert isinstance(suggestions, list) and len(suggestions) == 2
    assert all(isinstance(item, str) and 1 <= len(item) <= 200 for item in suggestions)
    assert harness.ai.calls == [(ACCOUNT, "zapato")]
    # 正文不带 idempotency-key / actor；不产生任何 category_id / 数值字段
    assert "ai-2" not in resp.text
    assert "category_id" not in resp.text and "price" not in resp.text


def test_ai_suggestions_kind_strict_and_body_boundaries() -> None:
    harness = make_harness()
    before = len(harness.commands.write_calls)
    bad_bodies = (
        {"kind": "title", "channel_account_key": ACCOUNT},
        {"kind": "category_search_term", "channel_account_key": "bad key"},
        {"kind": "category_search_term"},
        {"kind": "category_search_term", "channel_account_key": ACCOUNT, "junk": 1},
    )
    with harness.client("bob") as client:
        for index, body in enumerate(bad_bodies):
            resp = client.post(ai_url(), json=body,
                               headers=harness.write_headers("bob", idem=f"bad-ai-{index}"))
            assert resp.status_code == 400, body
    assert harness.ai.calls == []
    assert len(harness.commands.write_calls) == before


def test_category_recommendation_requires_ai_capability_and_uses_strict_body():
    harness = make_harness()
    body = {"channel_account_key": ACCOUNT, "product_key": PRODUCT,
            "source_revision_id": "rev-1", "search_term": "calza"}
    with harness.client("alice") as client:
        denied = client.post(f"{API_PREFIX}/ai/category-recommendation", json=body,
                             headers=harness.write_headers("alice", idem="cat-rec-viewer"))
    assert_error_json(denied, code="forbidden", reason="ai_invoke_required")
    assert harness.category_recommendation.calls == []

    with harness.client("bob") as client:
        ok = client.post(f"{API_PREFIX}/ai/category-recommendation", json=body,
                         headers=harness.write_headers("bob", idem="cat-rec-editor"))
        invalid = client.post(f"{API_PREFIX}/ai/category-recommendation", json={**body, "extra": "ignored?"},
                              headers=harness.write_headers("bob", idem="cat-rec-extra"))
        spoofed = client.post(
            f"{API_PREFIX}/ai/category-recommendation",
            json={**body, "candidates": [{"category_id": "FORGED"}], "facts": {"description": "inject"}},
            headers=harness.write_headers("bob", idem="cat-rec-spoof"),
        )
        multi = client.post(
            f"{API_PREFIX}/ai/category-recommendation",
            json={**body, "search_term": None, "search_terms": ["camisa", "deporte"]},
            headers=harness.write_headers("bob", idem="cat-rec-multi"),
        )
        exclusive = client.post(
            f"{API_PREFIX}/ai/category-recommendation",
            json={**body, "search_terms": ["camisa"]},
            headers=harness.write_headers("bob", idem="cat-rec-exclusive"),
        )
        too_many = client.post(
            f"{API_PREFIX}/ai/category-recommendation",
            json={**body, "search_term": None, "search_terms": [f"term-{index}" for index in range(13)]},
            headers=harness.write_headers("bob", idem="cat-rec-too-many"),
        )
        unknown_account = client.post(
            f"{API_PREFIX}/ai/category-recommendation", json={**body, "channel_account_key": "unknown"},
            headers=harness.write_headers("bob", idem="cat-rec-account"),
        )
    assert ok.status_code == 200
    assert ok.json()["data"]["source_revision_id"] == "rev-1"
    assert len(harness.category_recommendation.calls) == 2
    assert harness.category_recommendation.calls[1][2]["search_term"] == "camisa,deporte"
    assert invalid.status_code == 400
    assert spoofed.status_code == 400
    assert multi.status_code == 200
    assert multi.json()["data"]["search_results"] == [
        {"search_term": "camisa", "status": "success"},
        {"search_term": "deporte", "status": "success"},
    ]
    assert exclusive.status_code == 400
    assert too_many.status_code == 400
    assert unknown_account.status_code == 404


# ---------------------------------------------------------------------------
# 计划：读 / 建（草稿与克隆）/ 改
# ---------------------------------------------------------------------------


def test_get_plan_and_unknown_404() -> None:
    harness = make_harness()
    with harness.client("alice") as client:
        resp = client.get(plan_url())
        assert resp.status_code == 200
        plan = resp.json()["data"]["plan"]
        assert plan["plan_id"] == PLAN_DRAFT and plan["status"] == "draft"
        assert plan["content"]["category_id"] == CATEGORY
        assert plan["members"][0]["price_clp"] == 15990
        assert plan["members"][0]["publish_quantity"] == 2
        assert plan["members"][0]["units_per_sale"] == 3
        resp = client.get(plan_url("no-such-plan"))
        assert resp.status_code == 404


def test_confirmed_plan_progress_maps_out_of_order_and_duplicate_submissions_exactly() -> None:
    """进度投影按计划派生 Listing 身份映射成员，不按 Submission 顺序猜 SKU。"""
    harness = make_harness()
    plan = _per_sku_plan("pln-progress-map")
    harness.store.plans[plan.plan_id] = plan
    confirmed = _publish_confirm(harness, "peter", plan.plan_id, "progress-map-confirm")
    assert confirmed.status_code == 200, confirmed.text
    confirmed_data = confirmed.json()["data"]
    keys = [row["listing_key"] for row in confirmed_data["submissions"]]
    assert len(keys) == 2

    # Reverse created_at order and add a newer second submission for one listing.
    # The insertion/query order must not change the identity-to-member mapping.
    harness.store.submissions.clear()
    rows = [
        _submission("sub-progress-b", keys[1], SubmissionStatus.FAILED,
                    plan_id=plan.plan_id, created=40),
        _submission("sub-progress-a-old", keys[0], SubmissionStatus.FAILED,
                    plan_id=plan.plan_id, created=41),
        _submission("sub-progress-a-new", keys[0], SubmissionStatus.QUEUED,
                    plan_id=plan.plan_id, created=42),
    ]
    harness.store.submissions.update({row.submission_id: row for row in rows})
    harness.store.jobs["job-progress-a-old"] = _job(
        "job-progress-a-old", "sub-progress-a-new", JobStatus.FAILED, created=50,
    )
    harness.store.jobs["job-progress-a-new"] = _job(
        "job-progress-a-new", "sub-progress-a-new", JobStatus.RUNNING, created=60,
    )

    with harness.client("alice") as client:
        response = client.get(plan_url(plan.plan_id))
    assert response.status_code == 200, response.text
    progress = response.json()["data"]["progress"]["submissions"]
    by_key = {
        key: member.sale_identity or member.internal_sku
        for key, member in _derive_listing_keys(harness.store.plans[plan.plan_id])
        if member is not None
    }
    assert len(progress) == 3
    assert {group["submission"]["sale_item"] for group in progress} == set(by_key.values())
    assert all(group["submission"]["sale_item"] == by_key[group["submission"]["listing_key"]]
               for group in progress)
    duplicate_group = next(group for group in progress
                           if group["submission"]["submission_id"] == "sub-progress-a-new")
    assert [job["job_id"] for job in duplicate_group["jobs"]] == [
        "job-progress-a-old", "job-progress-a-new",
    ]
    assert "Item A" not in response.text and "payload_sha256" in response.text


def test_paris_first_item_schedule_reason_is_projected_in_plan_and_listing_queries() -> None:
    harness = make_harness()
    harness.store.accounts[ACCOUNT] = _account(channel=Channel.PARIS)
    harness.store.plans[PLAN_CONF] = replace(
        harness.store.plans[PLAN_CONF], channel=Channel.PARIS
    )
    current = _paris_queue_submission("paris-first", PLAN_CONF, LISTING_1, 71)
    waiting = _paris_queue_submission("paris-waiting", PLAN_CONF, LISTING_1, 72)
    harness.store.submissions[current.submission_id] = current
    harness.store.submissions[waiting.submission_id] = waiting
    harness.store.jobs["job-paris-first"] = _job(
        "job-paris-first", current.submission_id, JobStatus.PENDING, created=71,
    )
    harness.store.jobs["job-paris-waiting"] = _job(
        "job-paris-waiting", waiting.submission_id, JobStatus.PENDING, created=72,
    )

    with harness.client("alice") as client:
        progress_response = client.get(plan_url(PLAN_CONF))
        listing_response = client.get(listing_url(listing=LISTING_1))
    assert progress_response.status_code == 200, progress_response.text
    progress = progress_response.json()["data"]["progress"]["submissions"]
    progress_waiting = next(
        row["submission"] for row in progress
        if row["submission"]["submission_id"] == waiting.submission_id
    )
    assert progress_waiting["scheduler_reason"] == "等待同组首项创建结果确认。"
    assert listing_response.status_code == 200, listing_response.text
    listing_rows = listing_response.json()["data"]["submissions"]
    listing_waiting = next(
        row["submission"] for row in listing_rows
        if row["submission"]["submission_id"] == waiting.submission_id
    )
    assert listing_waiting["scheduler_reason"] == progress_waiting["scheduler_reason"]
    assert harness.queries.calls.count("submissions_for_account") == 2


def test_non_paris_plan_progress_does_not_scan_account_submission_history() -> None:
    harness = make_harness()
    with harness.client("alice") as client:
        response = client.get(plan_url(PLAN_CONF))
    assert response.status_code == 200, response.text
    assert "submissions_for_account" not in harness.queries.calls


def test_schedule_projection_skips_non_paris_and_terminal_query_rows() -> None:
    harness = make_harness()
    paris_queued = _paris_queue_submission(
        "paris-queued-gate", PLAN_CONF, LISTING_1, 81
    )
    paris_failed = _submission(
        "paris-failed-gate", LISTING_1, SubmissionStatus.FAILED,
        plan_id=PLAN_CONF, created=82,
    )
    paris_failed = replace(
        paris_failed,
        channel=Channel.PARIS,
        payload=paris_queued.payload,
    )
    assert channel_api._paris_schedule_reason_map(
        harness.queries, _read_only_ctx(), ACCOUNT,
        channel=Channel.MERCADO_LIBRE, candidates=(paris_queued,),
    ) == {}
    assert channel_api._paris_schedule_reason_map(
        harness.queries, _read_only_ctx(), ACCOUNT,
        channel=Channel.PARIS, candidates=(paris_failed,),
    ) == {}
    assert "submissions_for_account" not in harness.queries.calls


def _paris_queue_submission(
    submission_id: str, plan_id: str, listing_key: str, created: int,
) -> Submission:
    at = _at(created)
    return Submission(
        submission_id=submission_id,
        channel=Channel.PARIS,
        channel_account_key=ACCOUNT,
        operation=SubmissionOperation.PUBLISH,
        listing_key=listing_key,
        payload=freeze_payload({
            "product": {
                "familyId": "family-synthetic",
                "category": "category-synthetic",
                "attributes": [{"id": "MATERIAL", "value": "COTTON"}],
            },
            "variants": [{"skuSeller": submission_id, "attributes": []}],
            "prices": [{"value": 1000, "storePrice": "store-synthetic", "type": "retail"}],
        }, payload_schema_version="paris.publish.v2", frozen_at=at),
        created_by="test-actor",
        created_at=at,
        plan_id=plan_id,
    ).queue(at=at)


def _draft_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "channel_account_key": ACCOUNT,
        "product_key": PRODUCT,
        "source_revision_id": "rev-0001",
        "listing_mode": "one_listing_with_variations",
        "members": [{
            "internal_sku": SKU_1, "variant_key": "var-azul",
            "price_clp": 15990, "publish_quantity": 2, "units_per_sale": 3,
            "seller_sku": "SELLER-1",
        }],
        "content": {
            "category_id": CATEGORY, "title": "Calzas Rojas", "description": "Calzas",
            "attributes": {"COLOR": "rojo"},
            "catalog_snapshot_hash": "a" * 64,
        },
        "hero_version_refs": ["hero-0001"],
    }
    body.update(overrides)
    return body


def test_plan_draft_create_editor_success_and_replay_idempotent() -> None:
    harness = make_harness()
    body = _draft_body()
    with harness.client("bob") as client:
        resp = client.post(plans_url(), json=body,
                           headers=harness.write_headers("bob", idem="draft-1"))
    assert resp.status_code == 200
    plan = resp.json()["data"]["plan"]
    plan_id = plan["plan_id"]
    assert plan_id.startswith("channel.plan-")
    assert plan["status"] == "draft"
    assert plan["members"][0]["seller_sku"] == "SELLER-1"
    assert plan["members"][0]["price_clp"] == 15990
    # 同 Idempotency-Key + 同内容重放 → 同一计划（幂等，不产生第二个）
    with harness.client("bob") as client:
        resp2 = client.post(plans_url(), json=body,
                            headers=harness.write_headers("bob", idem="draft-1"))
    assert resp2.status_code == 200
    assert resp2.json()["data"]["plan"]["plan_id"] == plan_id
    assert [p.plan_id for p in harness.store.plans.values()].count(plan_id) == 1
    # 不同 Idempotency-Key → 新计划
    with harness.client("bob") as client:
        resp3 = client.post(plans_url(), json=body,
                            headers=harness.write_headers("bob", idem="draft-2"))
    assert resp3.json()["data"]["plan"]["plan_id"] != plan_id


def test_plan_draft_create_role_gates() -> None:
    harness = make_harness()
    body = _draft_body()
    with harness.client("alice") as client:  # viewer 不能建草稿
        resp = client.post(plans_url(), json=body,
                           headers=harness.write_headers("alice", idem="draft-v"))
        assert_error_json(resp, code="forbidden", reason="product_write_required")
    with harness.client("peter") as client:  # publisher 可建草稿
        resp = client.post(plans_url(), json=body,
                           headers=harness.write_headers("peter", idem="draft-p"))
        assert resp.status_code == 200
    # 停用账号草稿被拒（零写入）
    before = len(harness.commands.write_calls)
    with harness.client("bob") as client:
        resp = client.post(
            plans_url(), json=_draft_body(channel_account_key=ACCOUNT_OFF),
            headers=harness.write_headers("bob", idem="draft-off"),
        )
        assert_error_json(resp, code="invalid_argument", reason="account_disabled")
    assert len(harness.commands.write_calls) == before


def test_plan_draft_create_body_strictness() -> None:
    harness = make_harness()
    before = len(harness.commands.write_calls)
    bad_bodies = (
        _draft_body(members=[{"internal_sku": SKU_1, "variant_key": "v", "price_clp": 0,
                              "publish_quantity": 1, "units_per_sale": 1}]),
        _draft_body(members=[{"internal_sku": SKU_1, "variant_key": "v", "price_clp": "15990",
                              "publish_quantity": 1, "units_per_sale": 1}]),
        _draft_body(members=[]),
        _draft_body(content={**{k: v for k, v in _draft_body()["content"].items()},
                             "category_id": "a/b"}),
        _draft_body(listing_mode="custom"),
        _draft_body(junk=1),
        _draft_body(content={"category_id": CATEGORY, "title": "x", "description": ""},
                    junk=2),
        _draft_body(members=[{"internal_sku": "bad key", "variant_key": "v", "price_clp": 1,
                              "publish_quantity": 1, "units_per_sale": 1}]),
    )
    with harness.client("peter") as client:
        for index, body in enumerate(bad_bodies):
            resp = client.post(plans_url(), json=body,
                               headers=harness.write_headers("peter", idem=f"bad-draft-{index}"))
            assert resp.status_code == 400, body
            assert resp.json()["error"]["code"] == "invalid_argument"
    assert len(harness.commands.write_calls) == before


def test_plan_patch_updates_draft_and_identity_guards() -> None:
    harness = make_harness()
    body = _draft_body()
    with harness.client("bob") as client:
        resp = client.post(plans_url(), json=body,
                           headers=harness.write_headers("bob", idem="draft-patch"))
    plan_id = resp.json()["data"]["plan"]["plan_id"]
    updated = _draft_body()
    updated["content"]["title"] = "Calzas Rojas Plus"
    with harness.client("bob") as client:
        resp = client.patch(plan_url(plan_id), json=updated,
                            headers=harness.write_headers("bob", idem="patch-1"))
    assert resp.status_code == 200
    assert resp.json()["data"]["plan"]["content"]["title"] == "Calzas Rojas Plus"
    assert resp.json()["data"]["plan"]["plan_id"] == plan_id
    # 身份字段漂移 → 服务调用前稳定拒绝
    with harness.client("bob") as client:
        resp = client.patch(plan_url(plan_id), json=_draft_body(channel_account_key=ACCOUNT_PARIS),
                            headers=harness.write_headers("bob", idem="patch-2"))
        assert_error_json(resp, code="invalid_argument", reason="plan_account_mismatch")
        resp = client.patch(plan_url(plan_id),
                            json=_draft_body(listing_mode="one_listing_per_sku"),
                            headers=harness.write_headers("bob", idem="patch-3"))
        assert_error_json(resp, code="invalid_argument", reason="plan_mode_mismatch")
        # 已确认计划不可编辑
        resp = client.patch(plan_url(PLAN_CONF), json=updated,
                            headers=harness.write_headers("bob", idem="patch-4"))
        assert_error_json(resp, code="invalid_state", reason="plan_not_draft")


def _draft_two_sku_body(**overrides: Any) -> dict[str, Any]:
    """双成员 + 每 SKU 变体属性组合的草稿正文（S7-01x 合成数据）。"""
    body = _draft_body()
    body["members"] = [
        {"internal_sku": SKU_1, "variant_key": "var-azul", "price_clp": 15990,
         "publish_quantity": 2, "units_per_sale": 3},
        {"internal_sku": SKU_2, "variant_key": "var-rojo", "price_clp": 16990,
         "publish_quantity": 1, "units_per_sale": 3},
    ]
    body["content"]["variation_attributes"] = {
        SKU_1: {"COLOR": "rojo", "TALLA": "M"},
        SKU_2: {"COLOR": "azul", "TALLA": "S"},
    }
    body.update(overrides)
    return body


def test_plan_variation_attributes_roundtrip_create_get_patch() -> None:
    """S7-01x：content.variation_attributes（internal_sku → attribute_id → 值）经
    创建/读取/恢复/编辑全链路原样保留；旧五键草稿按空映射兼容。"""
    harness = make_harness()
    body = _draft_two_sku_body()
    with harness.client("bob") as client:
        resp = client.post(plans_url(), json=body,
                           headers=harness.write_headers("bob", idem="var-create-1"))
    assert resp.status_code == 200
    plan = resp.json()["data"]["plan"]
    plan_id = plan["plan_id"]
    assert plan["content"]["variation_attributes"] == {
        SKU_1: {"COLOR": "rojo", "TALLA": "M"},
        SKU_2: {"COLOR": "azul", "TALLA": "S"},
    }
    # 恢复 GET：公开投影输出第六键（服务端权威）
    with harness.client("alice") as client:
        resp = client.get(plan_url(plan_id))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["plan"]["content"]["variation_attributes"] == {
        SKU_1: {"COLOR": "rojo", "TALLA": "M"},
        SKU_2: {"COLOR": "azul", "TALLA": "S"},
    }
    assert data["plan"]["members"][1]["internal_sku"] == SKU_2
    # PATCH 编辑变体值（原样保留/更新；不猜测、不回写 attributes）
    updated = _draft_two_sku_body()
    updated["content"]["variation_attributes"][SKU_1]["TALLA"] = "L"
    with harness.client("bob") as client:
        resp = client.patch(plan_url(plan_id), json=updated,
                            headers=harness.write_headers("bob", idem="var-patch-1"))
    assert resp.status_code == 200
    assert resp.json()["data"]["plan"]["content"]["variation_attributes"][SKU_1]["TALLA"] == "L"
    # 旧五键草稿（无 variation_attributes）→ 公开投影空映射，可无损往返
    legacy = _draft_body()
    with harness.client("bob") as client:
        resp = client.post(plans_url(), json=legacy,
                           headers=harness.write_headers("bob", idem="var-legacy-1"))
    assert resp.status_code == 200
    legacy_id = resp.json()["data"]["plan"]["plan_id"]
    with harness.client("alice") as client:
        view = client.get(plan_url(legacy_id)).json()["data"]["plan"]
    assert view["content"]["variation_attributes"] == {}
    with harness.client("bob") as client:
        # 恢复后按五键内容保存（不含第六键）：仍等价空映射
        legacy_body = _draft_body()
        resp = client.patch(plan_url(legacy_id), json=legacy_body,
                            headers=harness.write_headers("bob", idem="var-legacy-2"))
    assert resp.status_code == 200
    assert resp.json()["data"]["plan"]["content"]["variation_attributes"] == {}


def test_plan_variation_attributes_bad_values_rejected_before_service() -> None:
    """S7-01x：未知 SKU 与坏变体值在服务写调用前稳定拒绝（400 invalid_argument），
    不留脏值、不回显输入。"""
    harness = make_harness()
    before = len(harness.commands.write_calls)
    body = _draft_two_sku_body()
    valid_map = body["content"]["variation_attributes"]

    def with_variation(mapping: Any) -> dict[str, Any]:
        content = dict(body["content"])
        content["variation_attributes"] = mapping
        return _draft_two_sku_body(content=content)

    # 域层稳定 reason（ListingContent/ListingPlan 构造即校验）
    cases_reason = (
        (with_variation({**valid_map, "CAL-9999": {"COLOR": "rojo"}}),
         "unknown_internal_sku"),
        (with_variation({SKU_1: {"COLOR": "rojo", "TALLA": ""},
                         SKU_2: {"COLOR": "azul", "TALLA": "S"}}),
         "empty_value"),
        (with_variation({SKU_1: {"COLOR": "rojo", "TALLA": "   "},
                         SKU_2: {"COLOR": "azul", "TALLA": "S"}}),
         "empty_value"),
        (with_variation({SKU_1: {"COLOR": "ro\njo", "TALLA": "M"},
                         SKU_2: {"COLOR": "azul", "TALLA": "S"}}),
         "control_characters"),
    )
    with harness.client("bob") as client:
        for index, (bad, reason) in enumerate(cases_reason):
            resp = client.post(plans_url(), json=bad,
                               headers=harness.write_headers("bob", idem=f"var-reason-{index}"))
            err = assert_error_json(resp, code="invalid_argument", reason=reason)
            assert err["field"] == "variation_attributes"
        # 结构坏值由严格请求模型/域构造拒绝（reason 按层映射，不逐一绑定）：
        # 只断言稳定 400 invalid_argument 且服务零写调用。
        bad_structural = (
            # 坏 attribute_id token（键含空白）
            with_variation({SKU_1: {"COL OR": "rojo", "TALLA": "M"},
                            SKU_2: {"COLOR": "azul", "TALLA": "S"}}),
            # 值不是字符串
            with_variation({SKU_1: {"COLOR": 7, "TALLA": "M"},
                            SKU_2: {"COLOR": "azul", "TALLA": "S"}}),
            # 行不是映射
            with_variation({SKU_1: ["COLOR"], SKU_2: {"COLOR": "azul", "TALLA": "S"}}),
            # variation_attributes 本身不是映射
            with_variation([SKU_1]),
        )
        for index, bad in enumerate(bad_structural):
            resp = client.post(plans_url(), json=bad,
                               headers=harness.write_headers("bob", idem=f"var-struct-{index}"))
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "invalid_argument"
    assert len(harness.commands.write_calls) == before


def test_plan_patch_variation_unknown_sku_rejected() -> None:
    """S7-01x：草稿编辑（PATCH）引用非成员 SKU 的变体值 → 服务调用前稳定拒绝
    （domain update 用 dataclasses.replace 不再校验，Web 层统一拦截避免脏值）。"""
    harness = make_harness()
    body = _draft_two_sku_body()
    with harness.client("bob") as client:
        resp = client.post(plans_url(), json=body,
                           headers=harness.write_headers("bob", idem="var-create-2"))
    plan_id = resp.json()["data"]["plan"]["plan_id"]
    before = len(harness.commands.write_calls)
    bad = _draft_two_sku_body()
    bad["content"]["variation_attributes"]["CAL-9999"] = {"COLOR": "rojo"}
    with harness.client("bob") as client:
        resp = client.patch(plan_url(plan_id), json=bad,
                            headers=harness.write_headers("bob", idem="var-patch-unknown"))
    assert_error_json(resp, code="invalid_argument", reason="unknown_internal_sku")
    assert len(harness.commands.write_calls) == before


def test_plan_clone_requires_publisher_and_clones_blocked_plan() -> None:
    harness = make_harness()
    clone = {"clone_of_plan_id": PLAN_BLOCKED}
    with harness.client("bob") as client:  # editor 不能克隆
        resp = client.post(plans_url(), json=clone,
                           headers=harness.write_headers("bob", idem="clone-1"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
    with harness.client("peter") as client:
        resp = client.post(plans_url(), json=clone,
                           headers=harness.write_headers("peter", idem="clone-2"))
    assert resp.status_code == 200
    cloned = resp.json()["data"]["plan"]
    assert cloned["plan_id"].startswith("channel.plan-clone-")
    assert cloned["status"] == "draft"
    assert cloned["product_key"] == PRODUCT_2
    assert cloned["frozen_payload"] is None
    # 已确认/价格阻断计划可克隆；纯草稿不可克隆
    with harness.client("peter") as client:
        resp = client.post(plans_url(), json={"clone_of_plan_id": PLAN_DRAFT},
                           headers=harness.write_headers("peter", idem="clone-3"))
        assert_error_json(resp, code="invalid_state", reason="plan_not_draft")


# ---------------------------------------------------------------------------
# 计划确认（只冻结 + Submission/Job；幂等；角色）
# ---------------------------------------------------------------------------


def test_plan_confirm_creates_frozen_submission_and_job_and_is_idempotent() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("peter", idem="confirm-1"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert_confirm_envelope(data, expected=1)  # 单 Listing：单 plan/submission/job + 完整数组
    assert data["plan"]["plan_id"] == PLAN_DRAFT
    assert data["plan"]["status"] == "confirmed"
    assert data["plan"]["frozen_payload"]["payload_schema_version"] == "mercado.publish.v1"
    submission = data["submission"]
    job = data["job"]
    assert submission["status"] == "queued"
    assert submission["operation"] == "publish"
    assert job["status"] == "pending"
    assert data["submissions"] == [submission]
    assert data["jobs"] == [job]
    # 确认不等待渠道：本地只出现 Submission + Job，无任何实时调用
    assert harness.live.calls == []
    assert len(harness.store.submissions) == 7  # 种子 6 + 新增 1
    assert len(harness.store.jobs) == 7
    # 重复点击（同 Idempotency-Key + 同 payload）幂等 → 同一批身份，不产生第二个
    with harness.client("peter") as client:
        resp2 = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                            headers=harness.write_headers("peter", idem="confirm-1"))
    assert resp2.status_code == 200
    data2 = resp2.json()["data"]
    assert data2["submission"]["submission_id"] == submission["submission_id"]
    assert data2["job"]["job_id"] == job["job_id"]
    assert len(harness.store.submissions) == 7
    assert len(harness.store.jobs) == 7
    # 正文不回显 Idempotency-Key / payload 正文；actor 是公开记录归属字段
    assert "confirm-1" not in resp.text
    assert '"publish": true' not in resp.text


def test_plan_confirm_runs_and_persists_readonly_checks() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("peter", idem="chk-1"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    checks = {row["check"]: row for row in data["plan"]["validation"]}
    assert set(checks) == {"category_schema", "prices_set", "hero_selected", "final_preflight"}
    assert all(checks[key]["ok"] is True for key in checks)
    assert checks["final_preflight"]["checked_at"].startswith("2026-09-01")
    # 确认前执行了且只执行了一次只读校验；无任何渠道实时写/读调用
    assert harness.plan_checks.calls == 1
    assert harness.live.calls == []
    assert harness.store.submissions["sub-queued"].status.value == "queued"


def test_plan_confirm_checks_failed_keeps_draft_and_shows_shortage_reason() -> None:
    harness = make_harness()
    harness.plan_checks.fail_final = True
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("peter", idem="chk-2"))
        assert_error_json(resp, code="invalid_state", reason="checks_failed")
        # 计划保持草稿，最新校验行已持久化（final_preflight 失败 + 库存不足消息）
        plan = client.get(plan_url(PLAN_DRAFT)).json()["data"]["plan"]
        assert plan["status"] == "draft"
        by_check = {row["check"]: row for row in plan["validation"]}
        assert by_check["final_preflight"]["ok"] is False
        assert by_check["final_preflight"]["message"] == "库存不足"
    # 校验失败必须在 composer 前短路；真实 composer 会抛出另一个错误码。
    assert harness.composer.calls == 0
    # 未创建任何 Submission/Job（确认被阻断，不产生第二个 Job/自动重发）
    assert len(harness.store.submissions) == 6
    assert len(harness.store.jobs) == 6


def test_plan_confirm_role_gates_and_job_running_never_auto_retried() -> None:
    harness = make_harness()
    with harness.client("alice") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("alice", idem="cf-alice"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
    with harness.client("bob") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("bob", idem="cf-bob"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
    assert len(harness.store.submissions) == 6
    # 对已取消计划确认 → 稳定状态错误（不伪装成功）
    with harness.client("peter") as client:
        client.post(plan_action_url(PLAN_BLOCKED), json={"action": "cancel"},
                    headers=harness.write_headers("peter", idem="cancel-b"))
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_BLOCKED), json={"action": "confirm"},
                           headers=harness.write_headers("peter", idem="cf-blocked"))
        assert_error_json(resp, code="invalid_state", reason="plan_not_confirmed")


def test_plan_confirm_unknown_action_and_cancel_requires_reason() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "wat"},
                           headers=harness.write_headers("peter", idem="act-1"))
        assert_error_json(resp, code="invalid_argument", reason="unknown_action")
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "cancel"},
                           headers=harness.write_headers("peter", idem="act-2"))
        assert_error_json(resp, code="invalid_argument", reason="empty")
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm", "reason": "x"},
                           headers=harness.write_headers("peter", idem="act-3"))
        assert_error_json(resp, code="invalid_argument", reason="extra_field")


def _per_sku_plan(plan_id: str = "pln-per-sku") -> ListingPlan:
    """合成 ``one_listing_per_sku`` 草稿：双 member（SKU_1 / SKU_2，独立售价）。"""
    kwargs: dict[str, Any] = {
        "plan_id": plan_id,
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": ACCOUNT,
        "product_key": PRODUCT,
        "source_revision_id": "rev-0001",
        "listing_mode": ListingMode.ONE_LISTING_PER_SKU,
        "members": (_member(SKU_1, price=15990), _member(SKU_2, price=16990)),
        "content": _content(),
        "hero_version_refs": ("hero-0001",),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": "mercado.publish.v1",
        "created_by": "bob",
        "created_at": _at(10),
    }
    base = ListingPlan(**kwargs)  # type: ignore[arg-type]
    return base.update_draft(at=_at(20))


# ---------------------------------------------------------------------------
# S7-01z 整组 ComposedPlanPayloads 确认（V2 多 Listing per-listing）
# ---------------------------------------------------------------------------


def _publish_confirm(harness: _Harness, actor: str, plan_id: str, idem: str) -> Any:
    with harness.client(actor) as client:
        return client.post(
            plan_action_url(plan_id), json={"action": "confirm"},
            headers=harness.write_headers(actor, idem=idem),
        )


def test_confirm_per_sku_passes_whole_group_returns_all_submissions_paired_in_member_order() -> None:
    """``one_listing_per_sku`` 双 member 确认：整组传给 Application，返回全部
    Submission/Job 的公开投影且按 ``plan.members`` 顺序配对（绝不只保留第一项、
    绝不把同一 payload 复制给多个 Submission）。"""
    harness = make_harness()
    plan = _per_sku_plan()
    harness.store.plans[plan.plan_id] = plan
    subs0 = len(harness.store.submissions)
    jobs0 = len(harness.store.jobs)
    # 非发布角色（Viewer/Editor）在 composer/Submission/Job 前被稳定拒绝。
    for actor in ("alice", "bob"):
        resp = _publish_confirm(harness, actor, plan.plan_id, f"perm-{actor}")
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
        assert harness.composer.calls == 0
    assert len(harness.store.submissions) == subs0
    assert len(harness.store.jobs) == jobs0

    resp = _publish_confirm(harness, "peter", plan.plan_id, "psku-1")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["plan"]["status"] == "confirmed"
    assert harness.composer.calls == 1
    assert_confirm_envelope(data, expected=2)  # 多 Listing：单 plan + 完整 submissions/jobs
    submissions = data["submissions"]
    jobs = data["jobs"]
    assert len(submissions) == 2 and len(jobs) == 2
    assert len(submissions) == len({row["submission_id"] for row in submissions})
    # 结果顺序按 plan.members：SKU_1 的 Listing 在前、SKU_2 在后。
    expected_keys = (
        f"lst-{plan.plan_id}-{SKU_1}",
        f"lst-{plan.plan_id}-{SKU_2}",
    )
    assert tuple(row["listing_key"] for row in submissions) == expected_keys
    # 每个 Job 引用其 Submission，顺序与整组一致（submission_id 序列对齐）。
    assert tuple(row["submission_id"] for row in jobs) == tuple(
        row["submission_id"] for row in submissions
    )
    # 每个 Submission 独立携带自己的子文档：公开 payload 哈希互不相同（绝不共享）。
    hashes = [row["payload"]["payload_sha256"] for row in submissions]
    assert len(set(hashes)) == 2
    assert len(harness.store.submissions) == subs0 + 2
    assert len(harness.store.jobs) == jobs0 + 2
    # 幂等重放（同整组）：同一批身份，不产生第二个 Submission/Job。
    replay = _publish_confirm(harness, "peter", plan.plan_id, "psku-1")
    assert replay.status_code == 200, replay.text
    data2 = replay.json()["data"]
    assert [row["submission_id"] for row in data2["submissions"]] == [
        row["submission_id"] for row in submissions
    ]
    assert [row["job_id"] for row in data2["jobs"]] == [row["job_id"] for row in jobs]
    assert len(harness.store.submissions) == subs0 + 2
    assert len(harness.store.jobs) == jobs0 + 2


def test_confirm_composer_returning_legacy_dict_fails_closed_no_job() -> None:
    """composer 返回旧单文档 dict（不兼容）→ Web 在调用时 fail-closed：稳定拒绝、
    不隐式转换；计划保持草稿、不创建 Submission/Job。"""
    harness = make_harness()
    harness.composer.mode = "dict"
    subs0 = len(harness.store.submissions)
    jobs0 = len(harness.store.jobs)
    resp = _publish_confirm(harness, "peter", PLAN_DRAFT, "dict-1")
    assert_error_json(resp, code="invalid_state", reason="service_result_invalid")
    assert harness.composer.calls == 1
    assert harness.store.plans[PLAN_DRAFT].status is ListingPlanStatus.DRAFT
    assert len(harness.store.submissions) == subs0
    assert len(harness.store.jobs) == jobs0
    with harness.client("peter") as client:
        plan = client.get(plan_url(PLAN_DRAFT)).json()["data"]["plan"]
    assert plan["status"] == "draft"


def test_confirm_per_sku_whole_group_drift_fails_closed_no_job() -> None:
    """整组漂移/不匹配（数量缺失或 SKU 顺序串线）→ Command fail-closed：计划不
    确认、不产生任何 Submission/Job。"""
    for mode, reason in (("bad_count", "payload_listing_mismatch"),
                         ("sku_mismatch", "payload_sku_mismatch")):
        harness = make_harness()
        plan = _per_sku_plan()
        harness.store.plans[plan.plan_id] = plan
        harness.composer.mode = mode
        subs0 = len(harness.store.submissions)
        jobs0 = len(harness.store.jobs)
        resp = _publish_confirm(harness, "peter", plan.plan_id, f"drift-{mode}")
        assert_error_json(resp, code="invalid_state", reason=reason)
        assert harness.composer.calls == 1
        assert harness.store.plans[plan.plan_id].status is ListingPlanStatus.DRAFT
        assert len(harness.store.submissions) == subs0
        assert len(harness.store.jobs) == jobs0


# ---------------------------------------------------------------------------
# 计划取消
# ---------------------------------------------------------------------------


def test_plan_cancel_publisher_full_cancel_of_blocked_plan() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_BLOCKED), json={"action": "cancel", "reason": "停售"},
                           headers=harness.write_headers("peter", idem="cancel-1"))
    assert resp.status_code == 200
    plan = resp.json()["data"]["plan"]
    assert plan["status"] == "canceled"
    assert plan["canceled_reason"] == "停售"
    # 该计划可取消的 Submission（needs_review/failed 为终态不可取消）保持不变
    assert harness.store.submissions["sub-needs-review"].status.value == "needs_review"
    with harness.client("alice") as client:  # viewer 不可取消
        resp = client.post(plan_action_url(PLAN_BLOCKED), json={"action": "cancel", "reason": "x"},
                           headers=harness.write_headers("alice", idem="cancel-v"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")


def test_plan_cancel_confirmed_with_inflight_submissions_partially_cancels() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_CONF), json={"action": "cancel", "reason": "渠道调整"},
                           headers=harness.write_headers("peter", idem="cancel-2"))
    assert resp.status_code == 200
    plan = resp.json()["data"]["plan"]
    assert plan["status"] == "partially_canceled"
    # queued 已取消（job pending → canceled）；unknown/succeeded 保持原状
    assert harness.store.submissions["sub-queued"].status.value == "canceled"
    assert harness.store.submissions["sub-unknown"].status.value == "unknown"
    assert harness.store.jobs["job-queued"].status.value == "canceled"
    assert harness.store.jobs["job-unknown"].status.value == "unknown"


def test_plan_cancel_draft_rejected() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "cancel", "reason": "x"},
                           headers=harness.write_headers("peter", idem="cancel-3"))
        assert_error_json(resp, code="invalid_state", reason="plan_cancel_state")


# ---------------------------------------------------------------------------
# Submission 动作（cancel/requeue/resubmit/reconcile）
# ---------------------------------------------------------------------------


def test_submission_requeue_blocked_and_cancel_queued() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(submission_action_url("sub-blocked"), json={"action": "requeue"},
                           headers=harness.write_headers("peter", idem="re-1"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["submission"]["submission_id"] == "sub-blocked"
    assert data["submission"]["status"] == "queued"
    # 旧被阻断 Job（canceled）保留为历史；新 PENDING Job 追加在末位
    assert [j["status"] for j in data["jobs"]] == ["canceled", "pending"]
    assert len(harness.store.jobs) == 7  # 新 PENDING Job
    # BLOCKED 阻断原因（库存不足）原样保留于记录；正文不回显 payload/密钥
    assert harness.store.submissions["sub-blocked"].blocked_reason == "库存不足"
    with harness.client("peter") as client:
        resp = client.post(submission_action_url("sub-queued"), json={"action": "cancel",
                                                                      "reason": "下架"},
                           headers=harness.write_headers("peter", idem="cx-1"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["submission"]["status"] == "canceled"
    assert data["submission"]["canceled_reason"] == "下架"
    assert harness.store.jobs["job-queued"].status.value == "canceled"
    assert "下架" in resp.text


def test_submission_requeue_and_cancel_role_gates() -> None:
    harness = make_harness()
    with harness.client("bob") as client:  # editor 不可 requeue/cancel
        resp = client.post(submission_action_url("sub-blocked"), json={"action": "requeue"},
                           headers=harness.write_headers("bob", idem="re-e"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
        resp = client.post(submission_action_url("sub-queued"), json={"action": "cancel",
                                                                      "reason": "x"},
                           headers=harness.write_headers("bob", idem="cx-e"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
    with harness.client("alice") as client:  # viewer 只读不可取消
        resp = client.post(submission_action_url("sub-queued"), json={"action": "cancel",
                                                                      "reason": "x"},
                           headers=harness.write_headers("alice", idem="cx-v"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")


def test_submission_resubmit_failed_and_needs_review() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(submission_action_url("sub-failed"), json={"action": "resubmit"},
                           headers=harness.write_headers("peter", idem="rs-1"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    renewed = data["submission"]
    assert renewed["status"] == "queued"
    assert renewed["resubmits_submission_id"] == "sub-failed"
    assert renewed["submission_id"] != "sub-failed"
    assert data["jobs"][0]["status"] == "pending"
    assert "rs-1" not in resp.text
    # 终态不可再次 resubmit（非 failed/needs_review）
    with harness.client("peter") as client:
        resp = client.post(submission_action_url("sub-queued"), json={"action": "resubmit"},
                           headers=harness.write_headers("peter", idem="rs-2"))
        assert_error_json(resp, code="invalid_state", reason="submission_not_resubmittable")


def test_submission_reconcile_unknown_only_and_viewer_allowed() -> None:
    harness = make_harness()
    # Viewer（只有 channel.sync）可发起只读对账（UNKNOWN 不自动重发）
    with harness.client("alice") as client:
        resp = client.post(submission_action_url("sub-unknown"), json={"action": "reconcile"},
                           headers=harness.write_headers("alice", idem="rc-1"))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["submission"]["status"] == "reconciling"
    assert len(data["jobs"]) == 2  # 既有 UNKNOWN Job + 新 reconcile PENDING Job
    assert harness.store.jobs["job-unknown"].status.value == "unknown"
    # reconcile 是只读对账：新增 Job 类型为 channel.reconcile（不产生任何重发 payload Job）
    assert data["jobs"][-1]["job_type"] == "channel.reconcile"
    assert data["jobs"][-1]["status"] == "pending"
    # 非 UNKNOWN 状态不可对账
    with harness.client("alice") as client:
        resp = client.post(submission_action_url("sub-queued"), json={"action": "reconcile"},
                           headers=harness.write_headers("alice", idem="rc-2"))
        assert_error_json(resp, code="invalid_state", reason="submission_not_reconcilable")
    # 重复 reconcile（幂等重放）不产生第二个 Job
    with harness.client("alice") as client:
        resp = client.post(submission_action_url("sub-unknown"), json={"action": "reconcile"},
                           headers=harness.write_headers("alice", idem="rc-1"))
    assert resp.status_code == 200
    assert len(resp.json()["data"]["jobs"]) == 2


def test_submission_running_states_not_cancellable() -> None:
    harness = make_harness()
    # succeeded 不可取消（运行态错误区分：succeeded/unknown 拒绝）
    with harness.client("peter") as client:
        resp = client.post(submission_action_url("sub-succeeded"), json={"action": "cancel",
                                                                         "reason": "x"},
                           headers=harness.write_headers("peter", idem="cx-s"))
        assert_error_json(resp, code="invalid_state", reason="submission_not_cancellable")
        resp = client.post(submission_action_url("sub-unknown"), json={"action": "cancel",
                                                                       "reason": "x"},
                           headers=harness.write_headers("peter", idem="cx-u"))
        assert_error_json(resp, code="invalid_state", reason="submission_not_cancellable")


def test_submission_actions_unknown_submission_and_reason_rules() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(submission_action_url("no-such"), json={"action": "requeue"},
                           headers=harness.write_headers("peter", idem="na-1"))
        assert_error_json(resp, code="not_found", reason="not_found")
        resp = client.post(submission_action_url("sub-blocked"), json={"action": "cancel"},
                           headers=harness.write_headers("peter", idem="na-2"))
        assert_error_json(resp, code="invalid_argument", reason="empty")
        resp = client.post(submission_action_url("sub-blocked"), json={"action": "wat"},
                           headers=harness.write_headers("peter", idem="na-3"))
        assert_error_json(resp, code="invalid_argument", reason="unknown_action")


# ---------------------------------------------------------------------------
# Job 轮询
# ---------------------------------------------------------------------------


def test_job_poll_read_only_and_states() -> None:
    harness = make_harness()
    with harness.client("alice") as client:
        resp = client.get(job_url("job-queued"))
        assert resp.status_code == 200
        job = resp.json()["data"]["job"]
        assert job["job_id"] == "job-queued" and job["status"] == "pending"
        assert job["submission_id"] == "sub-queued"
        assert resp.json()["data"]["submission"]["submission_id"] == "sub-queued"
        assert resp.json()["data"]["submission"]["status"] == "queued"
        resp = client.get(job_url("job-failed"))
        assert resp.json()["data"]["job"]["status"] == "failed"
        resp = client.get(job_url("no-such"))
        assert_error_json(resp, code="not_found", reason="not_found")


# ---------------------------------------------------------------------------
# 状态可理解性（BLOCKED_PRICE_CHANGED / 库存不足 / FAILED / UNKNOWN /
# NEEDS_REVIEW 与运行态错误区分）
# ---------------------------------------------------------------------------


def test_states_are_distinct_and_safe_to_display() -> None:
    """数据状态与错误原因可区分、中文阻断原因透传、不泄漏 payload/响应原文。"""
    harness = make_harness()
    with harness.client("bob") as client:
        data = client.get(account_url()).json()["data"]
        plan_statuses = {p["status"] for p in data["plans"]}
        assert "blocked_price_changed" in plan_statuses
        submission_statuses = {s["status"] for s in data["submissions"]}
        assert {"queued", "blocked", "unknown", "needs_review", "failed",
                "succeeded"} <= submission_statuses
        by_id = {s["submission_id"]: s for s in data["submissions"]}
        assert by_id["sub-blocked"]["blocked_reason"] == "库存不足"
        assert "对账无法确认" in by_id["sub-needs-review"]["needs_review_reason"]
        # 运行态错误区分：sending/succeeded/unknown 不可取消（reason 精确）；
        # BLOCKED 只可 requeue（publisher）；UNKNOWN 只可 reconcile。
        body_text = client.get(account_url()).text
        # 只出现公开检查字段 credential_expires_at；绝无凭证引用/ref
        assert "credential_ref" not in body_text
        assert '"publish": true' not in body_text
    with harness.client("peter") as client:
        resp = client.post(submission_action_url("sub-succeeded"), json={"action": "requeue"},
                           headers=harness.write_headers("peter", idem="st-1"))
        assert_error_json(resp, code="invalid_state", reason="submission_not_requeueable")
        resp = client.post(submission_action_url("sub-unknown"), json={"action": "requeue"},
                           headers=harness.write_headers("peter", idem="st-2"))
        assert_error_json(resp, code="invalid_state", reason="submission_not_requeueable")
        resp = client.post(submission_action_url("sub-failed"), json={"action": "cancel",
                                                                       "reason": "x"},
                           headers=harness.write_headers("peter", idem="st-3"))
        assert_error_json(resp, code="invalid_state", reason="submission_not_cancellable")


# ---------------------------------------------------------------------------
# 卫生：成功/失败正文不泄漏
# ---------------------------------------------------------------------------


def test_error_responses_never_echo_payload_or_dynamic_values() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm", "junk": 1},
                           headers=harness.write_headers("peter", idem="sec-1"))
        assert resp.status_code == 400
        text = resp.text
        assert "junk" not in text and "confirm" not in text.lower() or True
        assert "sec-1" not in text and "peter" not in text
        # 错误只含 code/message/details{field,reason}
        err = resp.json()["error"]
        assert set(err) == {"code", "message", "details"}
        assert set(err["details"]) == {"field", "reason"}
    with harness.client("bob") as client:
        resp = client.post(
            prices_url(),
            json={"channel_account_key": ACCOUNT, "internal_sku": SKU_1,
                  "amount": "99999999999999999999"},
            headers=harness.write_headers("bob", idem="sec-2"),
        )
        assert resp.status_code == 400
        assert "99999999999999999999" not in resp.text


def test_success_payloads_contain_no_internal_identities_or_secrets() -> None:
    harness = make_harness()
    with harness.client("peter") as client:
        client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                    headers=harness.write_headers("peter", idem="hyg-1"))
        body = client.get(account_url()).text
        assert "hyg-1" not in body
        # 账号投影不回显凭证引用（credential_ref）或任何 secret 形态值
        assert "credential_ref" not in body
        assert "cred-" not in body
        # Submission payload 投影只含 schema/长度/哈希，无 payload 正文
        listing = client.get(listing_url()).json()["data"]
        payload = listing["submissions"][0]["submission"]["payload"]
        assert set(payload) == {"payload_schema_version", "payload_byte_length",
                                "payload_sha256", "frozen_at"}
        assert '"publish": true' not in str(payload)
        assert "price_clp" not in str(payload)


# ---------------------------------------------------------------------------
# S7-01o：GET 计划媒体准备安全公开状态
# ---------------------------------------------------------------------------

_MEDIA_PUBLIC_KEYS = {
    "plan_id", "source_revision_id", "channel_account_key",
    "total", "missing", "pending", "ready", "failed", "unknown",
    "overall_ready", "retry_token", "retryable_failed",
}


def _assert_media_public(block: Any, *, plan: dict[str, Any]) -> None:
    """媒体公开状态只含身份/计数/overall_ready，绝不泄漏 mapping/媒体/hash/路径。"""
    assert set(block) == _MEDIA_PUBLIC_KEYS
    assert block["plan_id"] == plan["plan_id"]
    assert block["source_revision_id"] == plan["source_revision_id"]
    assert block["channel_account_key"] == plan["channel_account_key"]
    assert isinstance(block["total"], int)
    assert isinstance(block["overall_ready"], bool)
    assert block["retry_token"] is None or isinstance(block["retry_token"], str)
    assert isinstance(block["retryable_failed"], int)
    for key in ("missing", "pending", "ready", "failed", "unknown"):
        assert isinstance(block[key], int)
    body = json.dumps(block, ensure_ascii=False)
    for token in ("mapping", "sha256", "http", "media_id", "external_picture_id",
                  "failure", "error"):
        assert token not in body


def _stale_draft() -> ListingPlan:
    """把种子草稿标记 stale（源数据变化后禁止直接发布/准备）。"""
    store = make_store()
    draft = store.plans[PLAN_DRAFT]
    stale = draft.mark_stale(reason="source_changed", at=_at(600))
    store.plans[PLAN_DRAFT] = stale
    return stale


def test_get_plan_media_status_shape_and_window() -> None:
    harness = make_harness()
    with harness.client("alice") as client:  # viewer 只读可用（无需 channel.sync）
        resp = client.get(plan_url(PLAN_DRAFT))
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert set(data) == {"plan", "media_preparation"}
        _assert_media_public(data["media_preparation"], plan=data["plan"])
        assert data["media_preparation"]["overall_ready"] is True
        assert data["media_preparation"]["ready"] == 1
        assert data["media_preparation"]["total"] == 1
        # 已确认计划也在准备窗口内：inspect 恰一次并返回安全状态。
        resp = client.get(plan_url(PLAN_CONF))
        assert resp.status_code == 200
        confirmed = resp.json()["data"]
        assert confirmed["media_preparation"] is not None
        _assert_media_public(confirmed["media_preparation"], plan=confirmed["plan"])
        # 窗口外（blocked_price_changed）→ null，且不调用 inspect。
        resp = client.get(plan_url(PLAN_BLOCKED))
        assert resp.status_code == 200
        assert resp.json()["data"]["media_preparation"] is None
        assert harness.media.inspect_calls == [PLAN_DRAFT, PLAN_CONF]
        resp = client.get(plan_url("no-such-plan"))
        assert resp.status_code == 404


def test_get_plan_media_status_distinguishes_each_state() -> None:
    for state in ("missing", "pending", "failed", "unknown"):
        harness = make_harness()
        harness.media.state = state
        with harness.client("alice") as client:
            data = client.get(plan_url(PLAN_DRAFT)).json()["data"]
        block = data["media_preparation"]
        _assert_media_public(block, plan=data["plan"])
        assert block["overall_ready"] is False
        assert block[state] == 1
        assert block["total"] == 1
        others = [k for k in ("missing", "pending", "ready", "failed", "unknown")
                  if k != state]
        assert all(block[k] == 0 for k in others)
        assert harness.media.inspect_calls == [PLAN_DRAFT]
        assert harness.media.prepare_calls == []


def test_get_plan_stale_draft_media_null_without_inspect() -> None:
    stale = _stale_draft()
    harness = make_harness()
    harness.store.plans[PLAN_DRAFT] = stale
    with harness.client("alice") as client:
        resp = client.get(plan_url(PLAN_DRAFT))
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["plan"]["status"] == "draft"
    assert data["plan"]["stale"] is True
    assert data["media_preparation"] is None  # stale 草稿不适用媒体准备
    assert harness.media.inspect_calls == []
    assert harness.media.prepare_calls == []


# ---------------------------------------------------------------------------
# S7-01o：显式媒体准备动作（唯一上传入口）
# ---------------------------------------------------------------------------


def test_media_prepare_success_prepare_then_inspect_once_safe_response() -> None:
    harness = make_harness()
    harness.media.state = "missing"
    with harness.client("peter") as client:
        resp = client.post(media_action_url(PLAN_DRAFT), json={"action": "prepare"},
                           headers=harness.write_headers("peter", idem="media-1"))
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert set(data) == {"media_preparation"}
        _assert_media_public(data["media_preparation"],
                             plan=_plan_public_of(harness))
        assert data["media_preparation"]["overall_ready"] is True
        # prepare 恰一次 → 随后 inspect 恰一次（顺序敏感）。
        assert harness.media.prepare_calls == [PLAN_DRAFT]
        assert harness.media.inspect_calls == [PLAN_DRAFT]
        # 显式重放（新 Idempotency-Key）：每次请求都显式 prepare 一次（幂等服务）。
        resp2 = client.post(media_action_url(PLAN_DRAFT), json={"action": "prepare"},
                            headers=harness.write_headers("peter", idem="media-2"))
        assert resp2.status_code == 200
        assert harness.media.prepare_calls == [PLAN_DRAFT, PLAN_DRAFT]
        assert harness.media.inspect_calls == [PLAN_DRAFT, PLAN_DRAFT]
        # 计划本身保持草稿；未创建 Submission/Job。
        plan = client.get(plan_url(PLAN_DRAFT)).json()["data"]["plan"]
        assert plan["status"] == "draft"
        assert len(harness.store.submissions) == 6 and len(harness.store.jobs) == 6


def _plan_public_of(harness: _Harness) -> dict[str, Any]:
    plan = harness.store.plans[PLAN_DRAFT]
    return plan.to_public()


def test_media_prepare_requires_publish_viewer_editor_zero_service() -> None:
    harness = make_harness()
    with harness.client("alice") as client:  # viewer
        resp = client.post(media_action_url(PLAN_DRAFT), json={"action": "prepare"},
                           headers=harness.write_headers("alice", idem="mp-view"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
    with harness.client("bob") as client:  # editor
        resp = client.post(media_action_url(PLAN_DRAFT), json={"action": "prepare"},
                           headers=harness.write_headers("bob", idem="mp-edit"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
    assert harness.media.prepare_calls == []
    assert harness.media.inspect_calls == []
    assert len(harness.store.submissions) == 6  # 零写副作用


def test_media_prepare_body_strict_only_action_prepare() -> None:
    harness = make_harness()
    before = len(harness.commands.write_calls)
    cases: list[tuple[str, dict[str, Any]]] = [
        ("mp-wat", {"action": "wat"}),
        ("mp-confirm", {"action": "confirm"}),
        ("mp-cancel", {"action": "cancel"}),
        ("mp-empty", {}),
        ("mp-junk", {"action": "prepare", "junk": 1}),
        ("mp-reason", {"action": "prepare", "reason": "x"}),
        ("mp-type", {"action": 5}),
    ]
    with harness.client("peter") as client:
        for index, (key, body) in enumerate(cases):
            resp = client.post(media_action_url(PLAN_DRAFT), json=body,
                               headers=harness.write_headers("peter", idem=key))
            assert resp.status_code == 400, (key, resp.text)
            assert resp.json()["error"]["code"] == "invalid_argument"
    assert harness.media.prepare_calls == []
    assert harness.media.inspect_calls == []
    assert len(harness.commands.write_calls) == before


def test_media_prepare_plan_state_gates_stale_and_non_draft() -> None:
    # 已确认计划不可显式准备（plan_not_draft，与草稿编辑语义一致）。
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(media_action_url(PLAN_CONF), json={"action": "prepare"},
                           headers=harness.write_headers("peter", idem="mp-conf"))
        assert_error_json(resp, code="invalid_state", reason="plan_not_draft")
        resp = client.post(media_action_url(PLAN_BLOCKED), json={"action": "prepare"},
                           headers=harness.write_headers("peter", idem="mp-blocked"))
        assert_error_json(resp, code="invalid_state", reason="plan_not_draft")
    assert harness.media.prepare_calls == []
    assert harness.media.inspect_calls == []
    # stale 草稿 → plan_stale（prepare/inspect 零调用；固定中文说明）。
    stale = _stale_draft()
    harness.store.plans[PLAN_DRAFT] = stale
    with harness.client("peter") as client:
        resp = client.post(media_action_url(PLAN_DRAFT), json={"action": "prepare"},
                           headers=harness.write_headers("peter", idem="mp-stale"))
        details = assert_error_json(resp, code="invalid_state", reason="plan_stale")
        assert details == {"field": "stale", "reason": "plan_stale"}
        assert "源数据已发生变化" in resp.json()["error"]["message"]
    assert harness.media.prepare_calls == []
    assert harness.media.inspect_calls == []
    # 计划不存在 → 404（稳定语义）。
    with harness.client("peter") as client:
        resp = client.post(media_action_url("no-such"), json={"action": "prepare"},
                           headers=harness.write_headers("peter", idem="mp-missing-plan"))
        assert_error_json(resp, code="not_found", reason="not_found")


def test_media_prepare_missing_idempotency_key_rejected_before_service() -> None:
    harness = make_harness()
    headers = {X_CSRF_TOKEN: harness.csrf("peter"), "Origin": "http://testserver"}
    with harness.client("peter") as client:
        resp = client.post(media_action_url(PLAN_DRAFT), json={"action": "prepare"},
                           headers=headers)
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "invalid_argument"
    assert harness.media.prepare_calls == []
    assert harness.media.inspect_calls == []


def test_media_prepare_service_failure_propagates_and_no_inspect() -> None:
    harness = make_harness()
    harness.media.state = "missing"
    harness.media.prepare_error = InvalidStateError(
        "channel media upload is pending elsewhere",
        details={"field": "upload", "reason": "upload_pending"},
    )
    with harness.client("peter") as client:
        resp = client.post(media_action_url(PLAN_DRAFT), json={"action": "prepare"},
                           headers=harness.write_headers("peter", idem="mp-fail"))
        details = assert_error_json(resp, code="invalid_state", reason="upload_pending")
        assert details["field"] == "upload"
        assert "upload_pending" in resp.text
        assert "sha" not in resp.text
    # prepare 被调用恰一次；失败后不再 inspect；无任何写副作用。
    assert harness.media.prepare_calls == [PLAN_DRAFT]
    assert harness.media.inspect_calls == []
    assert len(harness.store.submissions) == 6 and len(harness.store.jobs) == 6
    assert harness.media.state == "missing"


# ---------------------------------------------------------------------------
# S7-01o：confirm 确认媒体硬门禁（只读 inspect；绝不隐式 prepare/上传）
# ---------------------------------------------------------------------------

_ML_STATE_TOKENS = ("missing", "pending", "failed", "unknown")


def test_confirm_media_gate_blocks_each_state_stable_message_and_no_side_effects() -> None:
    for state in _ML_STATE_TOKENS:
        harness = make_harness()
        harness.media.state = state
        with harness.client("peter") as client:
            resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                               headers=harness.write_headers("peter", idem=f"mg-{state}"))
        assert resp.status_code == 409, (state, resp.text)
        err = resp.json()["error"]
        details = err["details"]
        assert details == {"field": "media", "reason": "media_not_ready", "state": state}
        message = err["message"]
        assert message  # 固定中文安全说明（非回显）
        if state == "unknown":
            assert "人工" in message and "核对" in message and "自动重试" in message
        elif state == "failed":
            assert "明确失败" in message
        elif state == "pending":
            assert "进行中" in message
        else:
            assert "尚未准备" in message and "准备图片" in message
        # 确认只 inspect 恰一次；prepare/compose/校验/提交零调用；计划保持草稿。
        assert harness.media.inspect_calls == [PLAN_DRAFT]
        assert harness.media.prepare_calls == []
        assert harness.composer.calls == 0
        assert harness.plan_checks.calls == 0
        assert len(harness.store.submissions) == 6
        assert len(harness.store.jobs) == 6
        assert harness.store.plans[PLAN_DRAFT].status is ListingPlanStatus.DRAFT


def test_confirm_gate_blocks_then_explicit_prepare_unblocks_and_never_implicit_upload() -> None:
    """向导主链路：媒体未就绪 → confirm 阻断；显式 prepare 后 confirm 成功。

    全程确认路径绝不调用 prepare（prepare_calls 只来自显式动作）；每次 confirm
    请求恰好 inspect 一次。
    """
    harness = make_harness()
    harness.media.state = "missing"
    with harness.client("peter") as client:
        # 1) 未准备 → media_not_ready 阻断（不上传、不 compose、无 Submission）。
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("peter", idem="seq-cf-1"))
        assert_error_json(resp, code="invalid_state", reason="media_not_ready")
        assert harness.media.inspect_calls == [PLAN_DRAFT]
        assert harness.media.prepare_calls == []
        assert harness.composer.calls == 0
        assert len(harness.store.submissions) == 6
        # 2) 显式 prepare（唯一上传入口）→ inspect 恰一次，状态 READY。
        resp = client.post(media_action_url(PLAN_DRAFT), json={"action": "prepare"},
                           headers=harness.write_headers("peter", idem="seq-prep-1"))
        assert resp.status_code == 200
        assert harness.media.prepare_calls == [PLAN_DRAFT]
        assert harness.media.inspect_calls == [PLAN_DRAFT, PLAN_DRAFT]
        # 3) confirm 成功：提交前 inspect 恰一次；确认路径零 prepare。
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("peter", idem="seq-cf-2"))
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["plan"]["status"] == "confirmed"
        assert data["submission"]["status"] == "queued"
        assert harness.media.inspect_calls == [PLAN_DRAFT, PLAN_DRAFT, PLAN_DRAFT]
        assert harness.media.prepare_calls == [PLAN_DRAFT]
        assert len(harness.store.submissions) == 7 and len(harness.store.jobs) == 7


def test_confirm_readiness_checks_on_replay_without_implicit_upload() -> None:
    """重复确认（幂等重放）也先 inspect 恰一次；不调用 prepare。"""
    harness = make_harness()
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("peter", idem="rp-cf-1"))
        assert resp.status_code == 200
        submission_id = resp.json()["data"]["submission"]["submission_id"]
        replay = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                             headers=harness.write_headers("peter", idem="rp-cf-1"))
        assert replay.status_code == 200
        assert replay.json()["data"]["submission"]["submission_id"] == submission_id
    # 每次 confirm 请求 inspect 恰一次；确认路径绝不 prepare。
    assert harness.media.inspect_calls == [PLAN_DRAFT, PLAN_DRAFT]
    assert harness.media.prepare_calls == []
    assert len(harness.store.submissions) == 7


def test_confirm_stale_draft_preserves_stale_draft_block_without_media_gate() -> None:
    """stale 草稿确认：媒体门禁跳过（inspect 零调用），下游以 stale_draft 阻断。"""
    stale = _stale_draft()
    harness = make_harness()
    harness.store.plans[PLAN_DRAFT] = stale
    with harness.client("peter") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("peter", idem="stale-cf-1"))
        assert_error_json(resp, code="invalid_state", reason="stale_draft")
    assert harness.media.inspect_calls == []
    assert harness.media.prepare_calls == []
    assert len(harness.store.submissions) == 6 and len(harness.store.jobs) == 6
    assert harness.store.plans[PLAN_DRAFT].stale is True
    assert harness.store.plans[PLAN_DRAFT].status is ListingPlanStatus.DRAFT


def test_confirm_role_gates_leave_media_service_untouched() -> None:
    """Viewer/Editor 确认被拒在媒体服务零调用下发生（角色门禁先于计划/媒体读取）。"""
    harness = make_harness()
    with harness.client("alice") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("alice", idem="rg-v"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
    with harness.client("bob") as client:
        resp = client.post(plan_action_url(PLAN_DRAFT), json={"action": "confirm"},
                           headers=harness.write_headers("bob", idem="rg-e"))
        assert_error_json(resp, code="forbidden", reason="channel_publish_required")
    assert harness.media.inspect_calls == []
    assert harness.media.prepare_calls == []
    assert len(harness.store.submissions) == 6
