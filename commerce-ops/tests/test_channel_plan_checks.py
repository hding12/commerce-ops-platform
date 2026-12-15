"""S6-05F Listing Plan 确认前只读检查服务测试（fake Ports；无 IO / 无网络）。

覆盖（对应任务验收标准 + Codex 合同修正；代表性正反例，不做 fuzz）：

- 全通过：输出**恰好四行** ``PlanCheck``（``category_schema``/``prices_set``/
  ``hero_selected``/``final_preflight``，固定顺序），``checked_at`` 来自**一次**
  注入时钟读取（四行同一时间戳）；**每次 run 对匹配 Adapter 恰调用一次
  ``preflight``，其它 Adapter 方法（``get_attribute_schema``/
  ``search_categories``/``check_account`` 等）= 0**（不重复官方 API 查询）。
- 入口前置：非 DRAFT / stale / 非 ``ListingPlan`` 输入 → 稳定
  ``CommerceOpsError``，且**任何 Port 零调用**。
- ``category_schema`` 与渠道侧 ``final_preflight`` 都从**同一次** preflight 的
  ``PreflightResult.items`` 聚合：``check == "category_schema"`` 项 → 类目行；
  其余项 → 渠道行；preflight 结果缺 ``category_schema`` 项（契约违约）→
  fail-closed。
- ``prices_set``：售价缺失 / 售价与冻结 ``price_clp`` 不一致 → failed 行。
- ``hero_selected``：refs 为空直接失败（主图 Port 零调用）；覆盖缺失 / 版本整体
  不可用 → failed 行（恰调用 1 次）。
- ``final_preflight``：库存不足 / 渠道预检项失败（含 SKU / 无 SKU）→ failed 行。
- Adapter 失败接缝：**已分类失败**（携带平台 ``ChannelError`` 数据）与**不确定
  传输**（``reason`` token / ``TimeoutError``/``ConnectionError`` 族）→ failed 行
  且不重试（``preflight`` 恰 1 次）；**未知编程错误** → fail-closed 原样传播。
- 坏依赖返回 fail-closed：账号缺行/类型漂移/渠道漂移、售价身份漂移、主图结果类型
  或归属漂移、库存类型/身份漂移、preflight 类型漂移、Resolver 缺失/类型漂移、
  构造期坏依赖 → 稳定错误，值不回显。
- 消息安全：任何 failed 行 message 不包含 credential、渠道原文/异常正文或请求
  payload。

只使用显式构造的 fake Adapter / fake Port / fake 异常（同构 duck 形态）；不导入
正式运行态、secrets、workspace、渠道包或 Bridge；不调用网络；不写任何存储。
"""

from __future__ import annotations

import datetime as dt
import dataclasses
from typing import Any

import pytest

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.channel.fixed_bundle import BundleComponent
from commerce_ops.application.channel.adapter import PreflightItemResult, PreflightResult
from commerce_ops.application.channel.attempts import UncertainReason
from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind
from commerce_ops.application.channel.inventory_port import InventoryAvailability
from commerce_ops.application.channel.plan_checks import (
    CHECK_CATEGORY_SCHEMA,
    CHECK_FINAL_PREFLIGHT,
    CHECK_HERO_SELECTED,
    CHECK_PRICES_SET,
    PLAN_CHECK_ORDER,
    ChannelPlanChecksService,
    HeroCheckResult,
    _adapter_plan,
)
from commerce_ops.application.channel.plans import (
    InventoryPolicy,
    ListingContent,
    ListingMode,
    ListingPlan,
    PlanCheck,
    PlanMember,
    PlanValidation,
)
from commerce_ops.application.channel.prices import ChannelPriceRecord
from commerce_ops.application.contracts.errors import (
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)

# ---------------------------------------------------------------------------
# 时间 / DTO / 计划夹具
# ---------------------------------------------------------------------------

CATEGORY = "MLU465187"
ACCOUNT_KEY = "ml-main-01"
SCHEMA_VERSION = "mercado.publish.v1"
#: preflight item 的官方类目校验冻结 token（与 PlanCheck token 一致）。
CATEGORY_ITEM_CHECK = "category_schema"


def t(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def make_account(
    channel: Channel = Channel.MERCADO_LIBRE,
    key: str = ACCOUNT_KEY,
) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key=key,
        display_name="Tienda Principal",
        credential_ref="cred-ref-001",
        status=ChannelAccountStatus.ENABLED,
        config_profile={"listing_type_id": "gold_pro"},
        created_at=t(0),
    )


def make_member(
    sku: str,
    price: int,
    quantity: int = 1,
    units: int = 1,
) -> PlanMember:
    return PlanMember(
        internal_sku=sku,
        variant_key=f"var-{sku}",
        price_clp=price,
        publish_quantity=quantity,
        units_per_sale=units,
    )


def make_content(attributes: dict[str, str] | None = None) -> ListingContent:
    return ListingContent(
        category_id=CATEGORY,
        title="Polerón Niño Azul",
        description="Polerón de algodón",
        attributes=attributes if attributes is not None else {"COLOR": "ROJO", "SIZE": "M", "BRAND": "ACME"},
    )


def ok_preflight(
    *extra_items: PreflightItemResult,
) -> PreflightResult:
    """全通过的 preflight：官方类目校验项 +（可选）其它通过项。"""
    items = [
        PreflightItemResult(ok=True, check=CATEGORY_ITEM_CHECK),
        PreflightItemResult(ok=True, check="account_ready"),
    ]
    items.extend(extra_items)
    return PreflightResult(items=tuple(items), performed_at=t(1))


def default_plan(**overrides: Any) -> ListingPlan:
    """两 member 的 DRAFT 计划（sku-a：publish 5×2=10 件；sku-b：1 件）。"""
    kwargs: dict[str, Any] = {
        "plan_id": "plan-1",
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": ACCOUNT_KEY,
        "product_key": "prod-1",
        "source_revision_id": "rev-9",
        "listing_mode": ListingMode.ONE_LISTING_WITH_VARIATIONS,
        "members": (
            make_member("sku-a", price=10990, quantity=5, units=2),
            make_member("sku-b", price=19990),
        ),
        "content": make_content(),
        "hero_version_refs": ("hero-v1",),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
        "adapter_version": "mercado.adapter.v1",
        "rules_version": "rules.v3",
        "schema_version": SCHEMA_VERSION,
        "inventory_policy": InventoryPolicy.LEGACY_LOCAL,
        "created_by": "alice",
        "created_at": t(1),
    }
    kwargs.update(overrides)
    return ListingPlan(**kwargs)  # type: ignore[arg-type]


def test_packaging_preflight_view_includes_frozen_unit_facts_without_mutating_plan() -> None:
    plan = default_plan(
        members=(make_member("sku-a", price=10990, units=6),),
        content=make_content(attributes={"BRAND": "Generica"}),
        packaging_id="pack-6", packaging_version=2,
    )
    preview = _adapter_plan(plan)
    assert preview.content.attributes["SALE_FORMAT"] == "Pack"
    assert preview.content.attributes["UNITS_PER_PACK"] == "6"
    assert preview.content.title == plan.content.title
    assert preview.content.description == plan.content.description
    assert "SALE_FORMAT" not in plan.content.attributes
    assert plan.content.attributes == {"BRAND": "Generica"}

    conflict = default_plan(
        members=(make_member("sku-a", price=10990, units=6),),
        content=make_content(attributes={"SALE_FORMAT": "Unidad"}),
        packaging_id="pack-6", packaging_version=2,
    )
    assert _adapter_plan(conflict).content.attributes["SALE_FORMAT"] == "Pack"


def test_packaging_preflight_preserves_copy_checks_actual_title_limit_and_rejects_wrong_quantity() -> None:
    at_limit = default_plan(
        members=(make_member("sku-a", price=10990, units=6),),
        content=dataclasses.replace(make_content(), title="x" * 60),
        packaging_id="pack-6", packaging_version=2,
    )
    assert _adapter_plan(at_limit).content.title == "x" * 60

    too_long = dataclasses.replace(
        at_limit,
        content=dataclasses.replace(at_limit.content, title="x" * 61),
    )
    with pytest.raises(InvalidStateError) as title_error:
        _adapter_plan(too_long)
    assert title_error.value.details["reason"] == "packaging_title_too_long"

    single_unit = default_plan(
        members=(make_member("sku-a", price=10990, units=6),),
        content=dataclasses.replace(make_content(), description="Pack de 1 unidades"),
        packaging_id="pack-6", packaging_version=2,
    )
    with pytest.raises(InvalidStateError) as description_error:
        _adapter_plan(single_unit)
    assert description_error.value.details["reason"] == "packaging_text_conflict"


def test_fixed_bundle_checks_manual_price_frozen_media_and_each_component_inventory() -> None:
    member = PlanMember(
        internal_sku=None,
        variant_key=None,
        price_clp=27990,
        publish_quantity=2,
        units_per_sale=3,
        sale_identity="bundle-7-v4",
        components=(BundleComponent("sku-red-s", 1), BundleComponent("sku-blue-m", 2)),
        packaging_kind="fixed_bundle",
        packaging_name="Pack mixto",
        hero_sha256="a" * 64,
        detail_sha256s=("b" * 64,),
    )
    plan = default_plan(
        members=(member,), hero_version_refs=(), packaging_id="bundle-7", packaging_version=4,
    )
    harness = _Harness()
    harness.inventory_port.set("sku-red-s", 2)
    harness.inventory_port.set("sku-blue-m", 4)

    validation = harness.build().run(plan)

    assert_standard_rows(validation, (True, True, True, True))
    assert harness.price_port.calls == []  # use explicit frozen plan price
    assert harness.hero_port.calls == 0  # use package's frozen Gallery SHA refs
    assert harness.inventory_port.calls == ["sku-blue-m", "sku-red-s"]
    assert _adapter_plan(plan).content.title == plan.content.title
    assert _adapter_plan(plan).content.description == plan.content.description
    for incomplete in (dataclasses.replace(member, hero_sha256=None),
                       dataclasses.replace(member, detail_sha256s=())):
        invalid = dataclasses.replace(plan, members=(incomplete,))
        assert not _row_map(harness.build().run(invalid))[CHECK_HERO_SELECTED].ok


def test_fixed_bundle_check_blocks_when_any_component_inventory_is_short() -> None:
    member = PlanMember(
        internal_sku=None,
        variant_key=None,
        price_clp=27990,
        publish_quantity=2,
        units_per_sale=3,
        sale_identity="bundle-7-v4",
        components=(BundleComponent("sku-red-s", 1), BundleComponent("sku-blue-m", 2)),
        packaging_kind="fixed_bundle",
        packaging_name="Pack mixto",
        hero_sha256="a" * 64,
        detail_sha256s=("b" * 64,),
    )
    plan = default_plan(members=(member,), hero_version_refs=(), packaging_id="bundle-7", packaging_version=4)
    harness = _Harness()
    harness.inventory_port.set("sku-red-s", 2)
    harness.inventory_port.set("sku-blue-m", 3)

    validation = harness.build().run(plan)

    assert_standard_rows(validation, (True, True, True, False))
    assert validation.checks[-1].message == "库存不足：sku-blue-m"


def confirmed_plan() -> ListingPlan:
    """已确认计划（非 DRAFT；确认即冻结 payload + 全通过校验行）。"""
    plan = default_plan()
    plan = plan.update_draft(
        validation=_all_ok_validation(checked_at=t(2)),
        at=t(2),
    )
    from commerce_ops.application.channel.payload import freeze_payload

    return plan.confirm(
        freeze_payload({"title": "Polerón"}, payload_schema_version=SCHEMA_VERSION, frozen_at=t(3)),
        by="peter",
        at=t(4),
    )


def stale_plan() -> ListingPlan:
    return default_plan().mark_stale(reason="price_changed", at=t(2))


def _all_ok_validation(checked_at: dt.datetime) -> PlanValidation:
    validation = PlanValidation()
    for check in PLAN_CHECK_ORDER:
        validation = validation.append(PlanCheck(check=check, ok=True, checked_at=checked_at))
    return validation


def _row_map(validation: PlanValidation) -> dict[str, PlanCheck]:
    return {check.check: check for check in validation.checks}


def _classified_error(kind: ChannelFailureKind = ChannelFailureKind.AUTHENTICATION) -> Exception:
    """已分类失败的 duck 形态（与平台 Bridge 异常同构：携带 ``channel_error``）。"""
    error = ChannelError(
        kind=kind,
        message="credential rejected; do not echo bearer-token-xyz",
        code="401",
        occurred_at=t(1),
    )

    class _Classified(Exception):
        def __init__(self) -> None:
            super().__init__(error.message)
            self.channel_error = error

    return _Classified()


def _transport_error() -> Exception:
    """不确定传输失败的 duck 形态（携带平台 ``reason`` token）。"""

    class _Transport(Exception):
        def __init__(self) -> None:
            super().__init__("channel request timed out; outcome unknown")
            self.reason = UncertainReason.TIMEOUT

    return _Transport()


# ---------------------------------------------------------------------------
# Fake Ports（记录调用；行为可按测试配置）
# ---------------------------------------------------------------------------


class _FakeClock:
    def __init__(self, seconds: int = 900) -> None:
        self.seconds = seconds
        self.calls = 0

    def now(self) -> dt.datetime:
        self.calls += 1
        return t(self.seconds)


class _AccountFake:
    def __init__(self) -> None:
        self.by_key: dict[str, ChannelAccount | None] = {}
        self.bad_return: bool = False
        self.calls: list[str] = []

    def set(self, key: str, account: ChannelAccount | None) -> None:
        self.by_key[key] = account

    def get_account(self, channel_account_key: str) -> ChannelAccount | None:
        self.calls.append(channel_account_key)
        if self.bad_return:
            return object()  # type: ignore[return-value]
        return self.by_key.get(channel_account_key)


class _PriceFake:
    def __init__(self) -> None:
        self.records: dict[tuple[str, str], ChannelPriceRecord | None] = {}
        self.bad_return: bool = False
        self.calls: list[tuple[str, str]] = []

    def set(self, account_key: str, sku: str, record: ChannelPriceRecord | None) -> None:
        self.records[(account_key, sku)] = record

    def current_price(self, channel_account_key: str, internal_sku: str) -> ChannelPriceRecord | None:
        self.calls.append((channel_account_key, internal_sku))
        if self.bad_return:
            return object()  # type: ignore[return-value]
        return self.records.get((channel_account_key, internal_sku))


class _HeroFake:
    def __init__(self) -> None:
        self.result: Any = HeroCheckResult(ok=True)
        self.bad_return: bool = False
        self.calls = 0
        self.last_args: tuple[tuple[PlanMember, ...], tuple[str, ...]] | None = None

    def check_members(self, members: Any, hero_version_refs: Any) -> HeroCheckResult:
        self.calls += 1
        self.last_args = (tuple(members), tuple(hero_version_refs))
        if self.bad_return:
            return object()  # type: ignore[return-value]
        return self.result


class _InventoryFake:
    def __init__(self) -> None:
        self.units: dict[str, int] = {}
        self.bad_return: bool = False
        self.bad_identity: bool = False
        self.error: Exception | None = None
        self.calls: list[str] = []

    def set(self, sku: str, units: int) -> None:
        self.units[sku] = units

    def check_available_units(self, internal_sku: str) -> InventoryAvailability:
        self.calls.append(internal_sku)
        if self.error is not None:
            raise self.error
        if self.bad_return:
            return object()  # type: ignore[return-value]
        if self.bad_identity:
            return InventoryAvailability(
                internal_sku=f"other-{internal_sku}",
                available_base_units=self.units.get(internal_sku, 0),
                checked_at=t(1),
            )
        return InventoryAvailability(
            internal_sku=internal_sku,
            available_base_units=self.units.get(internal_sku, 0),
            checked_at=t(1),
        )


class _SkuEligibilityFake:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, frozenset[str]]] = []
        self.error: Exception | None = None

    def require_product_skus(
        self, product_key: str, source_revision_id: str, sku_set: object
    ) -> None:
        self.calls.append((product_key, source_revision_id, frozenset(sku_set)))  # type: ignore[arg-type]
        if self.error is not None:
            raise self.error


class _AdapterFake:
    """记录 8 方法面调用；只有 ``preflight`` 会被服务调用。

    stub 方法保证对象通过 ``ChannelAdapter`` runtime_checkable 结构校验（8 方法
    面）；测试断言非 preflight 方法调用数 = 0（不重复官方 API 查询）。
    """

    def __init__(self) -> None:
        self.preflight_result: Any = ok_preflight()
        self.preflight_error: Exception | None = None
        self.preflight_bad_return: bool = False
        self.preflight_calls = 0
        self.other_calls = 0  # get_attribute_schema / search_categories / check_account / …
        self.all_calls: list[str] = []
        self.preflight_args: list[tuple[str, str]] = []

    def preflight(self, account: ChannelAccount, plan: ListingPlan) -> PreflightResult:
        self.preflight_calls += 1
        self.all_calls.append("preflight")
        self.preflight_args.append((account.channel_account_key, plan.plan_id))
        if self.preflight_error is not None:
            raise self.preflight_error
        if self.preflight_bad_return:
            return object()  # type: ignore[return-value]
        return self.preflight_result

    # -- 其余方法面（结构 stub；本服务不得调用，调用即测试失败） --------------
    def _stub(self) -> Any:
        self.other_calls += 1
        self.all_calls.append("other")
        raise AssertionError("the plan checks service must not call other adapter methods")

    def check_account(self, account: ChannelAccount) -> Any:
        return self._stub()

    def search_categories(self, account: ChannelAccount, search_term: str) -> Any:
        return self._stub()

    def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> Any:
        return self._stub()

    def publish(self, account: ChannelAccount, listing: Any, payload: Any) -> Any:
        return self._stub()

    def update(self, account: ChannelAccount, listing: Any, payload: Any) -> Any:
        return self._stub()

    def sync_status(self, account: ChannelAccount, listing: Any) -> Any:
        return self._stub()

    def read_listing(self, account: ChannelAccount, listing: Any) -> Any:
        return self._stub()


class _ResolverFake:
    def __init__(self) -> None:
        self.by_channel: dict[Channel, Any] = {}
        self.calls: list[Channel] = []

    def register(self, channel: Channel, adapter: Any) -> None:
        self.by_channel[channel] = adapter

    def adapter_for(self, channel: Channel) -> Any:
        self.calls.append(channel)
        return self.by_channel.get(channel)


class _Harness:
    """默认全通过的装配；测试按需覆写各 fake 的行为再 ``build()``。"""

    def __init__(self) -> None:
        self.clock = _FakeClock()
        self.account_port = _AccountFake()
        self.price_port = _PriceFake()
        self.hero_port = _HeroFake()
        self.inventory_port = _InventoryFake()
        self.sku_eligibility_port = _SkuEligibilityFake()
        self.adapter = _AdapterFake()
        self.resolver = _ResolverFake()
        self.resolver.register(Channel.MERCADO_LIBRE, self.adapter)
        self.resolver.register(Channel.PARIS, self.adapter)
        self.account_port.set(ACCOUNT_KEY, make_account())
        for sku, price in (("sku-a", 10990), ("sku-b", 19990)):
            self.price_port.set(
                ACCOUNT_KEY,
                sku,
                ChannelPriceRecord(
                    channel=Channel.MERCADO_LIBRE,
                    channel_account_key=ACCOUNT_KEY,
                    internal_sku=sku,
                    amount=price,
                    set_by="bob",
                    occurred_at=t(1),
                ),
            )
        self.inventory_port.set("sku-a", 10)  # required_base_units = 5 × 2 = 10
        self.inventory_port.set("sku-b", 1)

    def build(self) -> ChannelPlanChecksService:
        return ChannelPlanChecksService(
            accounts=self.account_port,
            prices=self.price_port,
            heroes=self.hero_port,
            inventory=self.inventory_port,
            sku_eligibility=self.sku_eligibility_port,
            resolver=self.resolver,
            clock=self.clock,
        )


def assert_standard_rows(validation: PlanValidation, expected_oks: tuple[bool, bool, bool, bool]) -> None:
    """校验输出恰为四行、固定顺序与预期通过/失败标志。"""
    rows = validation.checks
    assert [row.check for row in rows] == list(PLAN_CHECK_ORDER)
    assert len(rows) == 4
    assert [row.ok for row in rows] == list(expected_oks)


# ---------------------------------------------------------------------------
# 全通过 / 确定性与调用次数（preflight=1、其它 Adapter 方法=0）
# ---------------------------------------------------------------------------


def test_run_all_pass_four_checks_single_clock_read_and_exact_call_counts() -> None:
    h = _Harness()
    service = h.build()
    plan = default_plan()

    validation = service.run(plan)

    assert_standard_rows(validation, (True, True, True, True))
    assert all(row.message is None for row in validation.checks)
    # checked_at 来自一次注入时钟读取（四行同一时间戳）。
    assert h.clock.calls == 1
    timestamps = {row.checked_at for row in validation.checks}
    assert timestamps == {t(900)}
    # 调用面恰一次：账号/解析各 1、preflight 恰 1；售价/库存每 member 1、主图 1。
    assert h.account_port.calls == [ACCOUNT_KEY]
    assert h.resolver.calls == [Channel.MERCADO_LIBRE]
    assert h.adapter.preflight_calls == 1
    assert h.adapter.other_calls == 0  # 其它 Adapter 方法 = 0（不重复官方 API 查询）
    assert h.adapter.all_calls == ["preflight"]
    assert h.adapter.preflight_args == [(ACCOUNT_KEY, "plan-1")]
    assert h.price_port.calls == [(ACCOUNT_KEY, "sku-a"), (ACCOUNT_KEY, "sku-b")]
    assert h.inventory_port.calls == ["sku-a", "sku-b"]
    assert h.hero_port.calls == 1


def test_run_is_deterministic_across_repeated_calls() -> None:
    h = _Harness()
    service = h.build()
    plan = default_plan()
    first = service.run(plan)
    second = service.run(plan)
    assert first == second
    assert h.adapter.preflight_calls == 2
    assert h.adapter.other_calls == 0


def test_channel_direct_checks_product_skus_without_reading_local_balance() -> None:
    harness = _Harness()
    plan = default_plan(inventory_policy=InventoryPolicy.CHANNEL_DIRECT)

    validation = harness.build().run(plan)

    assert_standard_rows(validation, (True, True, True, True))
    assert harness.sku_eligibility_port.calls == [
        ("prod-1", "rev-9", frozenset({"sku-a", "sku-b"}))
    ]
    assert harness.inventory_port.calls == []
    assert harness.adapter.preflight_calls == 1


def test_channel_direct_unknown_or_drifted_sku_fails_before_channel_preflight() -> None:
    harness = _Harness()
    harness.sku_eligibility_port.error = InvalidStateError(
        "product sku identity drift", details={"reason": "product_sku_mismatch"}
    )
    plan = default_plan(inventory_policy=InventoryPolicy.CHANNEL_DIRECT)

    with pytest.raises(InvalidStateError):
        harness.build().run(plan)

    assert harness.sku_eligibility_port.calls == [
        ("prod-1", "rev-9", frozenset({"sku-a", "sku-b"}))
    ]
    assert harness.inventory_port.calls == []
    assert harness.adapter.preflight_calls == 0


def test_run_rejects_non_plan_input_before_any_port_call() -> None:
    h = _Harness()
    service = h.build()
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.run("not-a-plan")  # type: ignore[arg-type]
    assert excinfo.value.details["field"] == "plan"
    _assert_no_calls(h)


def test_run_rejects_confirmed_plan_without_any_port_call() -> None:
    h = _Harness()
    service = h.build()
    with pytest.raises(InvalidStateError) as excinfo:
        service.run(confirmed_plan())
    assert excinfo.value.details == {"field": "status", "reason": "plan_not_draft"}
    _assert_no_calls(h)


def test_run_rejects_stale_draft_without_any_port_call() -> None:
    h = _Harness()
    service = h.build()
    with pytest.raises(InvalidStateError) as excinfo:
        service.run(stale_plan())
    assert excinfo.value.details == {"field": "stale", "reason": "plan_stale"}
    _assert_no_calls(h)


def _assert_no_calls(h: _Harness) -> None:
    assert h.account_port.calls == []
    assert h.price_port.calls == []
    assert h.hero_port.calls == 0
    assert h.inventory_port.calls == []
    assert h.resolver.calls == []
    assert h.adapter.preflight_calls == 0
    assert h.adapter.other_calls == 0
    assert h.clock.calls == 0


# ---------------------------------------------------------------------------
# category_schema（从同一次 preflight items 聚合）
# ---------------------------------------------------------------------------


def test_category_item_failure_generic_message_when_no_sku() -> None:
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(
            PreflightItemResult(ok=False, check=CATEGORY_ITEM_CHECK, internal_sku=None),
            PreflightItemResult(ok=True, check="account_ready"),
        ),
        performed_at=t(2),
    )
    validation = h.build().run(default_plan())
    rows = _row_map(validation)
    assert_standard_rows(validation, (False, True, True, True))
    row = rows[CHECK_CATEGORY_SCHEMA]
    assert "官方类目或必填属性校验未通过，请重新确认类目与属性" in (row.message or "")
    assert h.adapter.preflight_calls == 1
    assert h.adapter.other_calls == 0


def test_category_item_failure_message_may_point_at_internal_sku() -> None:
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(
            PreflightItemResult(
                ok=False, check=CATEGORY_ITEM_CHECK, internal_sku="sku-a",
            ),
        ),
        performed_at=t(2),
    )
    validation = h.build().run(default_plan())
    row = _row_map(validation)[CHECK_CATEGORY_SCHEMA]
    assert row.ok is False
    message = row.message or ""
    assert "官方类目或必填属性校验未通过" in message and "sku-a" in message
    # 渠道返回的 item.message 正文不回显。
    assert "bearer-token-xyz" not in message


def test_category_item_known_details_are_specific_and_grouped_safely() -> None:
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(
            PreflightItemResult(
                ok=False, check=CATEGORY_ITEM_CHECK, internal_sku="sku-a",
                message="required_attribute_missing:MATERIAL",
            ),
            PreflightItemResult(
                ok=False, check=CATEGORY_ITEM_CHECK, internal_sku="sku-b",
                message="attribute_value_not_in_domain:SIZE",
            ),
        ),
        performed_at=t(2),
    )
    row = _row_map(h.build().run(default_plan()))[CHECK_CATEGORY_SCHEMA]
    assert "缺少官方必填属性：MATERIAL" in (row.message or "")
    assert "属性值不符合官方允许范围：SIZE" in (row.message or "")
    assert "sku-a" in (row.message or "") and "sku-b" in (row.message or "")


def test_category_item_unrecognized_detail_uses_generic_without_leaking_text() -> None:
    h = _Harness()
    secret = "required attribute MATERIAL has no value; bearer-token-xyz"
    h.adapter.preflight_result = PreflightResult(
        items=(PreflightItemResult(
            ok=False, check=CATEGORY_ITEM_CHECK, internal_sku=None, message=secret,
        ),),
        performed_at=t(2),
    )
    row = _row_map(h.build().run(default_plan()))[CHECK_CATEGORY_SCHEMA]
    assert row.message == "官方类目或必填属性校验未通过，请重新确认类目与属性"
    assert secret not in (row.message or "")
    assert "bearer-token-xyz" not in (row.message or "")


def test_category_item_known_detail_mentions_other_failures_without_claiming_completeness() -> None:
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(
            PreflightItemResult(ok=False, check=CATEGORY_ITEM_CHECK, message="required_attribute_missing:MATERIAL"),
            PreflightItemResult(ok=False, check=CATEGORY_ITEM_CHECK, message="opaque channel detail"),
        ),
        performed_at=t(2),
    )
    message = (_row_map(h.build().run(default_plan()))[CHECK_CATEGORY_SCHEMA].message or "")
    assert "缺少官方必填属性：MATERIAL" in message
    assert "另有其他官方类目校验失败" in message


def test_preflight_missing_category_schema_item_is_contract_drift() -> None:
    """preflight 结果必须含 ``category_schema`` 项（官方类目/属性实时校验结论）。"""
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(PreflightItemResult(ok=True, check="account_ready"),),
        performed_at=t(2),
    )
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "adapter", "reason": "dependency_drift"}


def test_paris_channel_eligibility_failure_uses_safe_specific_plan_check_message() -> None:
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(
            PreflightItemResult(ok=True, check=CATEGORY_ITEM_CHECK),
            PreflightItemResult(
                ok=False, check="channel_eligibility",
                message="Paris category 123 denied store easy; bearer-token-xyz",
            ),
        ),
        performed_at=t(2),
    )

    row = _row_map(h.build().run(default_plan()))[CHECK_FINAL_PREFLIGHT]

    assert row.ok is False
    assert row.message == "所选发布站点不适用于当前 Paris 具体类目，请返回售价步骤重新读取站点资格并调整选择。"
    assert "bearer-token-xyz" not in (row.message or "")
    assert h.adapter.preflight_calls == 1


# ---------------------------------------------------------------------------
# prices_set
# ---------------------------------------------------------------------------


def test_prices_missing_or_changed_fail() -> None:
    h = _Harness()
    # sku-a：无售价记录；sku-b：售价从冻结的 19990 变为 20990。
    h.price_port.set(ACCOUNT_KEY, "sku-a", None)
    h.price_port.set(
        ACCOUNT_KEY,
        "sku-b",
        ChannelPriceRecord(
            channel=Channel.MERCADO_LIBRE,
            channel_account_key=ACCOUNT_KEY,
            internal_sku="sku-b",
            amount=20990,
            set_by="bob",
            occurred_at=t(2),
        ),
    )
    validation = h.build().run(default_plan())
    rows = _row_map(validation)
    row = rows[CHECK_PRICES_SET]
    assert row.ok is False
    message = row.message or ""
    assert "尚未设置本地渠道售价" in message and "sku-a" in message
    assert "售价与计划不一致" in message and "sku-b" in message
    # 售价检查每 member 恰一次；preflight 仍恰执行一次。
    assert h.price_port.calls == [(ACCOUNT_KEY, "sku-a"), (ACCOUNT_KEY, "sku-b")]
    assert h.hero_port.calls == 1
    assert h.adapter.preflight_calls == 1
    assert h.adapter.other_calls == 0


def test_prices_record_identity_drift_is_fail_closed() -> None:
    h = _Harness()
    h.price_port.set(
        ACCOUNT_KEY,
        "sku-a",
        ChannelPriceRecord(
            channel=Channel.MERCADO_LIBRE,
            channel_account_key="other-account",
            internal_sku="sku-a",
            amount=10990,
            set_by="bob",
            occurred_at=t(1),
        ),
    )
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "prices", "reason": "price_identity_mismatch"}


# ---------------------------------------------------------------------------
# hero_selected
# ---------------------------------------------------------------------------


def test_hero_empty_refs_fails_without_hero_port_call() -> None:
    h = _Harness()
    validation = h.build().run(default_plan(hero_version_refs=()))
    rows = _row_map(validation)
    row = rows[CHECK_HERO_SELECTED]
    assert row.ok is False
    assert "尚未选择主图版本" in (row.message or "")
    assert h.hero_port.calls == 0  # refs 为空不调用主图 Port
    assert h.adapter.preflight_calls == 1


def test_hero_coverage_missing_fails_with_member_skus() -> None:
    h = _Harness()
    h.hero_port.result = HeroCheckResult(ok=False, missing_internal_skus=("sku-b",))
    validation = h.build().run(default_plan())
    rows = _row_map(validation)
    row = rows[CHECK_HERO_SELECTED]
    assert row.ok is False
    message = row.message or ""
    assert "缺少可用主图" in message and "sku-b" in message
    assert h.hero_port.calls == 1
    assert h.hero_port.last_args is not None
    assert tuple(member.internal_sku for member in h.hero_port.last_args[0]) == ("sku-a", "sku-b")
    assert h.hero_port.last_args[1] == ("hero-v1",)


def test_hero_invalid_selection_generic_failure() -> None:
    h = _Harness()
    h.hero_port.result = HeroCheckResult(ok=False)  # 已选版本整体不可用、无法定位 SKU
    validation = h.build().run(default_plan())
    row = _row_map(validation)[CHECK_HERO_SELECTED]
    assert row.ok is False
    assert "已选主图版本不可用" in (row.message or "")
    assert h.hero_port.calls == 1


# ---------------------------------------------------------------------------
# final_preflight（库存不足 / 渠道预检项局部失败）
# ---------------------------------------------------------------------------


def test_final_preflight_inventory_insufficient_fails_and_preflight_still_runs_once() -> None:
    h = _Harness()
    h.inventory_port.set("sku-a", 9)  # required_base_units = 10 → 不足
    validation = h.build().run(default_plan())
    rows = _row_map(validation)
    row = rows[CHECK_FINAL_PREFLIGHT]
    assert row.ok is False
    message = row.message or ""
    assert "库存不足" in message and "sku-a" in message
    assert h.inventory_port.calls == ["sku-a", "sku-b"]
    assert h.adapter.preflight_calls == 1  # 库存不足不增加/重试 preflight


def test_final_preflight_channel_item_failure_with_sku() -> None:
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(
            PreflightItemResult(ok=True, check=CATEGORY_ITEM_CHECK),
            PreflightItemResult(
                ok=False, check="stock_level", internal_sku="sku-a", message="insufficient stock"
            ),
        ),
        performed_at=t(2),
    )
    validation = h.build().run(default_plan())
    rows = _row_map(validation)
    row = rows[CHECK_FINAL_PREFLIGHT]
    assert row.ok is False
    message = row.message or ""
    assert "渠道预检未通过" in message and "sku-a" in message
    assert "insufficient stock" not in message  # 渠道返回正文不回显
    assert h.adapter.preflight_calls == 1


def test_final_preflight_channel_item_failure_without_sku_is_generic() -> None:
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(
            PreflightItemResult(ok=True, check=CATEGORY_ITEM_CHECK),
            PreflightItemResult(ok=False, check="mode_rule", internal_sku=None),
        ),
        performed_at=t(2),
    )
    validation = h.build().run(default_plan())
    row = _row_map(validation)[CHECK_FINAL_PREFLIGHT]
    assert row.ok is False
    assert "渠道预检未通过，请检查计划内容后重试" in (row.message or "")


def test_final_preflight_category_and_channel_failures_split_across_rows() -> None:
    """类目项失败只失败 category_schema；渠道项失败只失败 final_preflight。"""
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(
            PreflightItemResult(ok=False, check=CATEGORY_ITEM_CHECK, internal_sku=None),
            PreflightItemResult(
                ok=False, check="quantity_rule", internal_sku="sku-b"
            ),
        ),
        performed_at=t(2),
    )
    validation = h.build().run(default_plan())
    assert_standard_rows(validation, (False, True, True, False))
    category_message = _row_map(validation)[CHECK_CATEGORY_SCHEMA].message or ""
    final_message = _row_map(validation)[CHECK_FINAL_PREFLIGHT].message or ""
    assert "sku-b" not in category_message  # 渠道项不混入类目行
    assert "sku-b" in final_message


# ---------------------------------------------------------------------------
# Adapter 失败接缝：已分类 / 不确定传输 → failed 行不重试；未知错误 fail-closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("error", [_classified_error(), _transport_error()])
def test_preflight_classified_and_transport_failures_map_to_safe_rows(error: Exception) -> None:
    """已分类（局部/全局）与不确定传输失败：两渠道行 failed、不重试、不泄漏。"""
    h = _Harness()
    h.adapter.preflight_error = error
    validation = h.build().run(default_plan())
    assert_standard_rows(validation, (False, True, True, False))
    category_message = _row_map(validation)[CHECK_CATEGORY_SCHEMA].message or ""
    final_message = _row_map(validation)[CHECK_FINAL_PREFLIGHT].message or ""
    assert "官方类目校验暂不可用" in category_message
    assert "渠道预检暂不可用" in final_message
    assert "bearer-token-xyz" not in category_message
    assert "bearer-token-xyz" not in final_message
    assert h.adapter.preflight_calls == 1  # 失败不重试
    assert h.adapter.other_calls == 0


@pytest.mark.parametrize("error", [TimeoutError("timed out"), ConnectionError("connection lost")])
def test_preflight_builtin_transport_failures_map_to_safe_rows(error: Exception) -> None:
    h = _Harness()
    h.adapter.preflight_error = error
    validation = h.build().run(default_plan())
    assert_standard_rows(validation, (False, True, True, False))
    assert "渠道预检暂不可用" in (_row_map(validation)[CHECK_FINAL_PREFLIGHT].message or "")
    assert h.adapter.preflight_calls == 1


def test_preflight_global_classified_failure_kind_variants() -> None:
    """全局失败（鉴权/限流/账号/渠道不可用）与局部 kind 都属已分类失败。"""
    for kind in (
        ChannelFailureKind.AUTHENTICATION,
        ChannelFailureKind.RATE_LIMIT,
        ChannelFailureKind.ACCOUNT,
        ChannelFailureKind.CHANNEL_UNAVAILABLE,
        ChannelFailureKind.SKU,
    ):
        h = _Harness()
        h.adapter.preflight_error = _classified_error(kind)
        validation = h.build().run(default_plan())
        assert [row.ok for row in validation.checks] == [False, True, True, False]
        assert h.adapter.preflight_calls == 1


@pytest.mark.parametrize("error", [RuntimeError("boom"), ValueError("bad value"), KeyError("missing")])
def test_preflight_unknown_programming_error_propagates_fail_closed(error: Exception) -> None:
    """未知编程错误 → 原样传播（不吞、不伪装成 failed 行）。"""
    h = _Harness()
    h.adapter.preflight_error = error
    with pytest.raises(type(error)):
        h.build().run(default_plan())
    assert h.adapter.preflight_calls == 1  # 调用过一次后失败，绝不重试


def test_preflight_inventory_and_channel_failures_combine_in_message() -> None:
    h = _Harness()
    h.inventory_port.set("sku-a", 0)
    h.adapter.preflight_error = _classified_error(ChannelFailureKind.RATE_LIMIT)
    validation = h.build().run(default_plan())
    row = _row_map(validation)[CHECK_FINAL_PREFLIGHT]
    assert row.ok is False
    message = row.message or ""
    assert "库存不足" in message and "sku-a" in message
    assert "渠道预检暂不可用" in message


# ---------------------------------------------------------------------------
# 坏依赖返回（类型/归属漂移 fail-closed；账号缺行/渠道漂移）
# ---------------------------------------------------------------------------


def test_missing_account_raises_not_found() -> None:
    h = _Harness()
    h.account_port.set(ACCOUNT_KEY, None)
    with pytest.raises(NotFoundError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "channel_account_key", "reason": "account_not_found"}
    assert h.adapter.preflight_calls == 0


def test_account_channel_mismatch_is_fail_closed() -> None:
    h = _Harness()
    h.account_port.set(ACCOUNT_KEY, make_account(channel=Channel.PARIS))
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "channel", "reason": "account_channel_mismatch"}


def test_account_source_bad_return_is_fail_closed() -> None:
    h = _Harness()
    h.account_port.bad_return = True
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "accounts", "reason": "dependency_drift"}


def test_price_source_bad_return_is_fail_closed() -> None:
    h = _Harness()
    h.price_port.bad_return = True
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "prices", "reason": "dependency_drift"}


def test_hero_source_bad_return_is_fail_closed() -> None:
    h = _Harness()
    h.hero_port.bad_return = True
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "heroes", "reason": "dependency_drift"}


def test_hero_result_unknown_sku_is_fail_closed() -> None:
    h = _Harness()
    h.hero_port.result = HeroCheckResult(ok=False, missing_internal_skus=("ghost-sku",))
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "heroes", "reason": "dependency_drift"}


def test_hero_result_ok_with_missing_is_contradictory_and_fail_closed() -> None:
    h = _Harness()
    h.hero_port.result = HeroCheckResult(ok=True, missing_internal_skus=("sku-a",))
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "heroes", "reason": "dependency_drift"}


def test_inventory_bad_return_is_fail_closed() -> None:
    h = _Harness()
    h.inventory_port.bad_return = True
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "inventory", "reason": "dependency_drift"}


def test_inventory_identity_mismatch_is_fail_closed() -> None:
    h = _Harness()
    h.inventory_port.bad_identity = True
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "inventory", "reason": "dependency_drift"}


def test_inventory_source_error_propagates_fail_closed() -> None:
    """库存 Port 对未知 SKU/来源不可用按冻结合同抛稳定错误 → 原样传播。"""
    h = _Harness()
    h.inventory_port.error = NotFoundError(
        "the inventory source has no record", details={"field": "internal_sku", "reason": "not_found"}
    )
    with pytest.raises(NotFoundError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details["reason"] == "not_found"


def test_preflight_bad_return_is_fail_closed() -> None:
    h = _Harness()
    h.adapter.preflight_bad_return = True
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "adapter", "reason": "dependency_drift"}


def test_missing_adapter_for_channel_is_fail_closed() -> None:
    h = _Harness()
    h.resolver.register(Channel.MERCADO_LIBRE, None)
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "resolver", "reason": "adapter_missing"}
    assert h.adapter.preflight_calls == 0
    assert h.adapter.other_calls == 0


def test_adapter_resolver_bad_return_is_fail_closed() -> None:
    h = _Harness()
    h.resolver.register(Channel.MERCADO_LIBRE, object())
    with pytest.raises(InvalidStateError) as excinfo:
        h.build().run(default_plan())
    assert excinfo.value.details == {"field": "resolver", "reason": "dependency_drift"}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("accounts", object()),
        ("prices", object()),
        ("heroes", object()),
        ("inventory", object()),
        ("resolver", object()),
        ("clock", object()),
    ],
)
def test_constructor_rejects_non_conforming_dependencies(field: str, value: object) -> None:
    h = _Harness()
    kwargs: dict[str, Any] = dict(
        accounts=h.account_port,
        prices=h.price_port,
        heroes=h.hero_port,
        inventory=h.inventory_port,
        resolver=h.resolver,
        clock=h.clock,
    )
    kwargs[field] = value
    with pytest.raises(InvalidArgumentError) as excinfo:
        ChannelPlanChecksService(**kwargs)  # type: ignore[arg-type]
    assert excinfo.value.details == {"field": field, "reason": "dependency_invalid"}


def test_clock_is_optional_and_read_exactly_once() -> None:
    h = _Harness()
    service = ChannelPlanChecksService(
        accounts=h.account_port,
        prices=h.price_port,
        heroes=h.hero_port,
        inventory=h.inventory_port,
        resolver=h.resolver,
    )
    validation = service.run(default_plan())
    assert_standard_rows(validation, (True, True, True, True))
    assert len({row.checked_at for row in validation.checks}) == 1


# ---------------------------------------------------------------------------
# 消息安全 / 输出不变量
# ---------------------------------------------------------------------------


def test_failed_messages_never_contain_credentials_channel_text_or_payload() -> None:
    """全失败场景：任何 message 不含 credential、渠道异常正文或请求 payload。"""
    h = _Harness()
    h.hero_port.result = HeroCheckResult(ok=False, missing_internal_skus=("sku-b",))
    h.inventory_port.set("sku-a", 0)
    h.adapter.preflight_error = _classified_error(ChannelFailureKind.AUTHENTICATION)
    validation = h.build().run(default_plan())
    plan = default_plan()
    for row in validation.checks:
        message = row.message or ""
        assert "bearer-token-xyz" not in message
        assert "cred-ref-001" not in message  # 账号凭证引用不回显
        assert plan.content.title not in message  # 请求 payload 内容不回显
    # category 与 final 因 preflight 失败 failed；prices/hero 不受影响按各自状态判定。
    assert [row.ok for row in validation.checks] == [False, True, False, False]


# ---------------------------------------------------------------------------
# MODEL 内部元数据与 Adapter preflight：不注入、不绕过、不泄漏
# ---------------------------------------------------------------------------


class _RequiresModelAdapter(_AdapterFake):
    """模拟官方 Adapter preflight 要求 item 级 MODEL 的形态，并记录其看到的计划。

    真实 Mercado Adapter 的必填属性校验位于渠道包（只读边界外）；本 fake 以
    ``MODEL in plan.content.attributes`` 表示“必填属性校验”，用于锁定：
    Web/组合层**不得**为通过校验而注入占位 MODEL（计划真实内容是什么就看到什么）。
    """

    def __init__(self) -> None:
        super().__init__()
        self.seen_plans: list[ListingPlan] = []

    def preflight(self, account: ChannelAccount, plan: ListingPlan) -> PreflightResult:
        self.preflight_calls += 1
        self.all_calls.append("preflight")
        self.preflight_args.append((account.channel_account_key, plan.plan_id))
        self.seen_plans.append(plan)
        model_ok = "MODEL" in plan.content.attributes
        return PreflightResult(
            items=(
                PreflightItemResult(ok=model_ok, check=CATEGORY_ITEM_CHECK),
                PreflightItemResult(ok=True, check="account_ready"),
            ),
            performed_at=t(1),
        )


def _requiring_harness(
    *, channel: Channel = Channel.MERCADO_LIBRE
) -> _Harness:
    h = _Harness()
    adapter = _RequiresModelAdapter()
    h.adapter = adapter  # type: ignore[assignment]
    h.resolver.register(Channel.MERCADO_LIBRE, adapter)
    h.resolver.register(Channel.PARIS, adapter)
    if channel is Channel.PARIS:
        h.account_port.set(ACCOUNT_KEY, make_account(Channel.PARIS, ACCOUNT_KEY))
    return h


def _seen_plan(h: _Harness) -> ListingPlan:
    return h.adapter.seen_plans[-1]  # type: ignore[attr-defined]


def test_counterexample_missing_model_would_fail_adapter_preflight() -> None:
    """反例：要求 MODEL 的 Adapter 直接看到未填 MODEL 的原始计划 → 校验失败。"""
    h = _requiring_harness()
    plan = default_plan(content=make_content({"COLOR": "ROJO", "BRAND": "ACME"}))
    raw = h.adapter.preflight(make_account(), plan)
    assert raw.ok is False
    assert raw.failed_items[0].check == CATEGORY_ITEM_CHECK
    assert "MODEL" not in plan.content.attributes


def test_missing_model_is_not_bypassed_for_adapter_preflight() -> None:
    """禁止占位绕过：未填 MODEL 时校验照实失败，且 Adapter 看到的计划与持久化一致。"""
    h = _requiring_harness()
    plan = default_plan(content=make_content({"COLOR": "ROJO", "BRAND": "ACME"}))
    validation = h.build().run(plan)
    rows = _row_map(validation)
    assert rows[CHECK_CATEGORY_SCHEMA].ok is False  # 不注入 product_key 占位
    assert rows[CHECK_CATEGORY_SCHEMA].message
    seen = _seen_plan(h)
    assert "MODEL" not in seen.content.attributes
    assert dict(seen.content.attributes) == dict(plan.content.attributes)
    assert "MODEL" not in plan.content.attributes  # 原计划不被修改


def test_merged_actual_model_value_reaches_adapter_preflight() -> None:
    """合并 Listing 的真实最终值（前端写入的商品编码）原样到达校验并通过。"""
    h = _requiring_harness()
    plan = default_plan(content=make_content({"BRAND": "ACME", "MODEL": "prod-1"}))
    validation = h.build().run(plan)
    assert _row_map(validation)[CHECK_CATEGORY_SCHEMA].ok is True
    assert _seen_plan(h).content.attributes["MODEL"] == "prod-1"


def test_manual_model_is_forwarded_unchanged_to_adapter_preflight() -> None:
    h = _requiring_harness()
    plan = default_plan(
        content=make_content({"BRAND": "ACME", "MODEL": "Poncho Andino"})
    )
    validation = h.build().run(plan)
    assert _row_map(validation)[CHECK_CATEGORY_SCHEMA].ok is True
    assert _seen_plan(h).content.attributes["MODEL"] == "Poncho Andino"


def test_internal_model_mode_is_stripped_before_adapter_preflight() -> None:
    """内部 MODEL_MODE 元数据绝不进入 Adapter 输入；显式清空保持缺失。"""
    h = _requiring_harness()
    plan = default_plan(
        content=make_content({"BRAND": "ACME", "MODEL_MODE": "none"})
    )
    validation = h.build().run(plan)
    rows = _row_map(validation)
    assert rows[CHECK_CATEGORY_SCHEMA].ok is False
    seen = _seen_plan(h)
    assert "MODEL_MODE" not in seen.content.attributes
    assert "MODEL" not in seen.content.attributes
    # 持久化计划保留内部元数据（不在校验视图里被抹除）。
    assert plan.content.attributes["MODEL_MODE"] == "none"


def test_paris_attributes_are_not_injected_or_rewritten_for_preflight() -> None:
    """Paris 官方字段保持不变：不注入 MODEL、不补占位；仅剥离内部元数据。"""
    h = _requiring_harness(channel=Channel.PARIS)
    # Paris 渠道的本地售价记录（同一金额），避免渠道身份不匹配。
    for sku, price in (("sku-a", 10990), ("sku-b", 19990)):
        h.price_port.set(
            ACCOUNT_KEY,
            sku,
            ChannelPriceRecord(
                channel=Channel.PARIS,
                channel_account_key=ACCOUNT_KEY,
                internal_sku=sku,
                amount=price,
                set_by="bob",
                occurred_at=t(1),
            ),
        )
    plan = default_plan(
        channel=Channel.PARIS,
        content=make_content({"attr-a": "Marca de Prueba", "MODEL_MODE": "auto"}),
    )
    h.build().run(plan)
    seen = _seen_plan(h)
    assert dict(seen.content.attributes) == {"attr-a": "Marca de Prueba"}
    assert "MODEL" not in seen.content.attributes


@pytest.mark.parametrize("check, expected", [
    ("size_grid_row_missing", "请选择整套适用尺码"),
    ("size_grid_row_invalid", "尺码表行不属于当前尺码表"),
    ("hero_version_selected", "请检查销售包装主图"),
])
def test_final_preflight_known_reasons_are_actionable_without_raw_response(check, expected):
    h = _Harness()
    h.adapter.preflight_result = PreflightResult(
        items=(PreflightItemResult(ok=True, check=CATEGORY_ITEM_CHECK),
               PreflightItemResult(ok=False, check=check, message="private upstream diagnostic")),
        performed_at=t(2),
    )
    row = _row_map(h.build().run(default_plan()))[CHECK_FINAL_PREFLIGHT]
    assert not row.ok
    assert expected in row.message
    assert "private upstream diagnostic" not in row.message
