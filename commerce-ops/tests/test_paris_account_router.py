"""S7-01m ParisAccountRouter 定向测试（先写后实现；只使用 fake resolver/session/
adapter 与平台 DTO；不访问真实网络、正式数据或凭证）。

覆盖（对应任务验收标准）：

- 完整 ``ChannelAdapter`` 八方法面；每次方法只按该次 ``ChannelAccount`` 的
  ``credential_ref`` 与**非敏感** ``config_profile`` 解析 ``public_base_url``/
  可选 ``bff_base_url``，并经既有 ``build_paris_session`` + ``ParisV2Adapter`` +
  ``ParisV2AdapterBridge`` 执行（成功结果 / 已分类失败 / 不确定传输由既有 Bridge
  归一，本测试不复制任何 DTO/错误转换规则）。
- 拒绝非 Paris、禁用账号、缺 ``credential_ref``、缺/非法 HTTPS
  ``public_base_url``、配置出现敏感键、账号归属漂移；错误不回显 ref/URL/账号名/
  config 内容/底层异常正文（reject 路径零 session/adapter/resolver 活动）。
- 不同 Paris 账号连续调用分别解析各自凭证并构造各自 session，不缓存/串用 key；
  同一账号连续调用同样每次新建（无 memoize）。构造 router 零凭证 IO/零网络。
- 真实巴黎组合（importorskip paris-ops）：默认 ``session_builder`` =
  ``build_paris_session`` 按次解析真实凭证并构造真实 ``ParisSession``（零网络），
  adapter 构造 seam 直接经既有 ``ParisV2Adapter(session=...)`` 生效；Bridge 对
  fake adapter 抛出的**真实渠道异常类型**仍归一为平台错误/不确定语义。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from commerce_ops.adapters.channel.bridge import (
    ChannelBridgeError,
    ChannelBridgeTransportError,
)
from commerce_ops.adapters.channel.paris_account_router import ParisAccountRouter
from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.channel.adapter import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategorySearchResult,
    CategoryTreeNode,
    CategoryTreeResult,
    ParisPricingOption,
    ParisPricingOptionsResult,
    ChannelAdapter,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    PreflightItemResult,
    PreflightResult,
)
from commerce_ops.application.channel.attempts import UncertainReason
from commerce_ops.application.channel.errors import ChannelFailureKind, ErrorScope
from commerce_ops.application.channel.listings import ChannelListing, ListingMember
from commerce_ops.application.channel.payload import FrozenPayload, freeze_payload
from commerce_ops.application.channel.plans import (
    ListingContent,
    ListingMode,
    ListingPlan,
    PlanMember,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.infrastructure.credentials import ParisCredential

_AWARE = datetime(2026, 9, 8, 9, 30, 0, tzinfo=timezone.utc)

# 测试自建合成值（非真实凭证/端点）
FAKE_KEY_A = "pk-test-paris-router-a-0001"
FAKE_KEY_B = "pk-test-paris-router-b-0002"
FAKE_PIM_A = "pk-test-paris-router-pim-a-0003"
PUBLIC_A = "https://api.paris.example.test/v2"
PUBLIC_B = "https://api.paris-two.example.test/v3"
BFF_A = "https://bff.paris.example.test/api"

PROFILE_A = {"public_base_url": PUBLIC_A, "bff_base_url": BFF_A}
PROFILE_B = {"public_base_url": PUBLIC_B}
PROFILE_A_EXTRA = {
    "public_base_url": PUBLIC_A,
    "bff_base_url": BFF_A,
    "warranty_days": 30,
    "free_shipping": True,
    "default_note": "config de prueba",
}


# ---------------------------------------------------------------------------
# helpers：平台输入 + fake resolver/session/adapter
# ---------------------------------------------------------------------------


def make_account(
    *,
    channel: Channel = Channel.PARIS,
    account_key: str = "seller_a",
    display_name: str = "Tienda Paris A",
    ref: str = "pa_a",
    status: ChannelAccountStatus = ChannelAccountStatus.ENABLED,
    profile: dict[str, Any] | None = None,
) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key=account_key,
        display_name=display_name,
        credential_ref=ref,
        status=status,
        config_profile=PROFILE_A if profile is None else profile,
        created_at=_AWARE,
    )


def duck_account(**overrides: Any) -> SimpleNamespace:
    """鸭子账号（绕过 ChannelAccount 构造校验；用于门禁防御纵深分支）。"""
    values: dict[str, Any] = {
        "channel": Channel.PARIS,
        "status": ChannelAccountStatus.ENABLED,
        "credential_ref": "pa_a",
        "channel_account_key": "seller_a",
        "config_profile": dict(PROFILE_A),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def make_plan(
    *,
    channel: Channel = Channel.PARIS,
    account_key: str = "seller_a",
) -> ListingPlan:
    return ListingPlan(
        plan_id="paris_plan_001",
        channel=channel,
        channel_account_key=account_key,
        product_key="prod_001",
        source_revision_id="rev_001",
        listing_mode=ListingMode.ONE_LISTING_WITH_VARIATIONS,
        members=(
            PlanMember(
                internal_sku="sku_001",
                variant_key="variant_001",
                price_clp=19990,
                publish_quantity=1,
                units_per_sale=1,
            ),
        ),
        content=ListingContent(
            category_id="cat-1001",
            title="Producto de Prueba",
            description="Descripción sintética de prueba",
            attributes={"brand": "Marca Demo"},
        ),
        account_config_snapshot={"public_base_url": PUBLIC_A},
        adapter_version="paris.adapter.v1",
        rules_version="paris.rules.v1",
        schema_version="paris.publish.v1",
        created_by="admin",
        created_at=_AWARE,
        hero_version_refs=("hero_v1",),
    )


def make_listing(
    *,
    channel: Channel = Channel.PARIS,
    account_key: str = "seller_a",
    external_listing_id: str | None = None,
) -> ChannelListing:
    return ChannelListing(
        listing_key="paris_listing_001",
        channel=channel,
        channel_account_key=account_key,
        listing_mode="one_listing_with_variations",
        members=(
            ListingMember(
                member_key="member_001",
                product_key="prod_001",
                variant_key="variant_001",
                internal_sku="sku_001",
                external_variant_id=None,
            ),
        ),
        product_key="prod_001",
        source_revision_id="rev_001",
        created_from_plan_id="paris_plan_001",
        created_by="admin",
        created_at=_AWARE,
        lifecycle_status="active",
        external_listing_id=external_listing_id,
    )


def make_payload() -> FrozenPayload:
    return freeze_payload(
        {
            "product": {
                "name": "Producto de Prueba",
                "familyId": "cat-1001",
                "attributes": [{"id": "brand", "value": "Marca Demo"}],
            },
            "variants": [{"sellerSku": "sku_001", "medias": []}],
            "prices": [{"value": 19990, "type": "base", "storePrice": ""}],
        },
        payload_schema_version="paris.publish.v1",
        frozen_at=_AWARE,
    )


class CountingParisResolver:
    """内存 fake resolver：按 ref 返回合成 ParisCredential 并记录调用。"""

    def __init__(self, documents: dict[str, ParisCredential] | None = None) -> None:
        self.documents: dict[str, ParisCredential] = dict(documents or {})
        self.calls: list[str] = []

    def paris_credentials_for(self, credential_ref: str) -> ParisCredential:
        self.calls.append(credential_ref)
        credential = self.documents.get(credential_ref)
        if credential is None:
            raise ConfigurationError(
                "the credential is not available",
                details={"field": "credential_ref", "reason": "missing"},
            )
        return credential


class FakeSession:
    """fake ParisSession：记录构造值；repr 不含任何 secret。"""

    def __init__(
        self,
        *,
        credential_ref: str,
        public_base_url: str,
        bff_base_url: str | None,
    ) -> None:
        self.credential_ref = credential_ref
        self.public_base_url = public_base_url
        self.bff_base_url = bff_base_url

    def __repr__(self) -> str:
        return "FakeSession()"


class SessionBuilderRecorder:
    """fake session_builder：每次调用构造新 FakeSession 并记录 kwargs。"""

    def __init__(self) -> None:
        self.kwargs: list[dict[str, Any]] = []
        self.sessions: list[FakeSession] = []

    def __call__(
        self,
        *,
        resolver: object,
        credential_ref: str,
        public_base_url: str,
        bff_base_url: str | None = None,
    ) -> FakeSession:
        self.kwargs.append(
            {
                "resolver": resolver,
                "credential_ref": credential_ref,
                "public_base_url": public_base_url,
                "bff_base_url": bff_base_url,
            }
        )
        session = FakeSession(
            credential_ref=credential_ref,
            public_base_url=public_base_url,
            bff_base_url=bff_base_url,
        )
        self.sessions.append(session)
        return session


class RecordingParisAdapter:
    """fake Paris v2 Adapter（实现八方法面；记录调用并返回平台 DTO 成功值）。

    返回平台 DTO（带 ``to_public()``）让真实 Bridge 走同一条成功重建路径，本测试
    不复制任何渠道 DTO/错误转换规则。
    """

    def __init__(self, session: object) -> None:
        self.session = session
        self.calls: list[tuple[Any, ...]] = []

    def _record(self, method: str, account: object, *rest: Any) -> None:
        self.calls.append((method, account) + tuple(rest))

    def check_account(self, account: ChannelAccount) -> AccountCheckResult:
        self._record("check_account", account)
        return AccountCheckResult(ok=True, authorized=True, message="credential is valid")

    def search_categories(self, account: ChannelAccount, search_term: str) -> CategorySearchResult:
        self._record("search_categories", account, search_term)
        return CategorySearchResult(search_term=search_term, candidates=())

    def get_category_tree(self, account: ChannelAccount, family_id: str) -> CategoryTreeResult:
        self._record("get_category_tree", account, family_id)
        return CategoryTreeResult(family_id=family_id, categories=(
            CategoryTreeNode(category_id="leaf-1", name="Leaf", path="Parent / Leaf", is_selectable=True),
        ))

    def get_attribute_schema(
        self, account: ChannelAccount, category_id: str
    ) -> AttributeSchemaResult:
        self._record("get_attribute_schema", account, category_id)
        return AttributeSchemaResult(category_id=category_id, attributes=())

    def get_variant_attribute_schema(self, account: ChannelAccount, family_id: str) -> AttributeSchemaResult:
        self._record("get_variant_attribute_schema", account, family_id)
        return AttributeSchemaResult(category_id=family_id, attributes=())

    def get_pricing_options(self, account: ChannelAccount) -> ParisPricingOptionsResult:
        self._record("get_pricing_options", account)
        return ParisPricingOptionsResult(stores=(ParisPricingOption(id="store-1", name="Store"),), price_types=())

    def preflight(self, account: ChannelAccount, plan: ListingPlan) -> PreflightResult:
        self._record("preflight", account, plan)
        return PreflightResult(items=(PreflightItemResult(ok=True, check="category"),))

    def publish(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> ListingPublishResult:
        self._record("publish", account, listing, payload)
        return ListingPublishResult(
            external_listing_id="PL-0001", external_variant_ids={"member_001": "PV-0001"}
        )

    def update(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> ListingUpdateResult:
        self._record("update", account, listing, payload)
        return ListingUpdateResult(external_listing_id="PL-0001", platform_status="active")

    def sync_status(self, account: ChannelAccount, listing: ChannelListing) -> ListingStatusResult:
        self._record("sync_status", account, listing)
        return ListingStatusResult(found=True, external_listing_id="PL-0001", values={})

    def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ListingStatusResult:
        self._record("read_listing", account, listing)
        return ListingStatusResult(found=True, external_listing_id="PL-0001", values={})


class AdapterBuilderRecorder:
    """fake adapter_builder：记录收到的 session 并为每个 session 建新 adapter。"""

    def __init__(self) -> None:
        self.sessions: list[object] = []
        self.adapters: list[RecordingParisAdapter] = []

    def __call__(self, session: object) -> RecordingParisAdapter:
        self.sessions.append(session)
        adapter = RecordingParisAdapter(session)
        self.adapters.append(adapter)
        return adapter


def make_router(
    *,
    resolver: CountingParisResolver | None = None,
    session_builder: SessionBuilderRecorder | None = None,
    adapter_builder: AdapterBuilderRecorder | None = None,
) -> tuple[ParisAccountRouter, CountingParisResolver, SessionBuilderRecorder, AdapterBuilderRecorder]:
    resolver = resolver if resolver is not None else CountingParisResolver()
    session_builder = session_builder if session_builder is not None else SessionBuilderRecorder()
    adapter_builder = adapter_builder if adapter_builder is not None else AdapterBuilderRecorder()
    router = ParisAccountRouter(
        resolver=resolver,
        session_builder=session_builder,
        adapter_builder=adapter_builder,
    )
    return router, resolver, session_builder, adapter_builder


def _public(error: BaseException) -> str:
    parts = [str(error), repr(error)]
    if hasattr(error, "to_public"):
        parts.append(json.dumps(error.to_public(), sort_keys=True))
    parts.append(json.dumps(dict(getattr(error, "details", {}) or {}), sort_keys=True))
    return "\n".join(parts)


def _reason(error: BaseException) -> str:
    return str(dict(getattr(error, "details", {})).get("reason"))


# ---------------------------------------------------------------------------
# 1. 八方法面路由 + 构造零 IO + 每次独立构造
# ---------------------------------------------------------------------------


def test_router_implements_full_channel_adapter_port() -> None:
    router, _, _, _ = make_router()
    assert isinstance(router, ChannelAdapter)


def test_router_dispatches_all_eight_methods_per_call_with_independent_build() -> None:
    router, _, session_rec, adapter_rec = make_router()
    account = make_account()
    plan = make_plan(account_key="seller_a")
    listing = make_listing(account_key="seller_a")
    payload = make_payload()

    assert isinstance(router.check_account(account), AccountCheckResult)
    assert isinstance(router.search_categories(account, "zapatos"), CategorySearchResult)
    assert isinstance(router.get_attribute_schema(account, "cat-1001"), AttributeSchemaResult)
    tree = router.get_category_tree(account, "family-1001")
    assert isinstance(tree, CategoryTreeResult)
    assert tree.categories[0].category_id == "leaf-1"
    assert isinstance(router.get_variant_attribute_schema(account, "family-1001"), AttributeSchemaResult)
    assert isinstance(router.get_pricing_options(account), ParisPricingOptionsResult)
    assert isinstance(router.preflight(account, plan), PreflightResult)
    publish_result = router.publish(account, listing, payload)
    assert isinstance(publish_result, ListingPublishResult)
    assert publish_result.external_listing_id == "PL-0001"
    update_result = router.update(account, listing, payload)
    assert isinstance(update_result, ListingUpdateResult)
    sync_result = router.sync_status(account, listing)
    assert isinstance(sync_result, ListingStatusResult)
    read_result = router.read_listing(account, listing)
    assert isinstance(read_result, ListingStatusResult)

    # 每次方法调用 = 一次独立 session 构造 + 一次独立 adapter 构造（无缓存）。
    assert len(session_rec.sessions) == 11
    assert len(adapter_rec.adapters) == 11
    assert len({id(s) for s in session_rec.sessions}) == 11
    # 每次构造使用同一账号的 credential_ref 与 config_profile 端点。
    for kwargs in session_rec.kwargs:
        assert kwargs["credential_ref"] == "pa_a"
        assert kwargs["public_base_url"] == PUBLIC_A
        assert kwargs["bff_base_url"] == BFF_A

    # 平台输入对象被原样透传给该次 adapter（每次调用新建 adapter，无缓存）。
    methods = [adapter.calls[0][0] for adapter in adapter_rec.adapters]
    assert methods == [
        "check_account",
        "search_categories",
        "get_attribute_schema",
        "get_category_tree",
        "get_variant_attribute_schema",
        "get_pricing_options",
        "preflight",
        "publish",
        "update",
        "sync_status",
        "read_listing",
    ]
    assert adapter_rec.adapters[0].calls[0][1] is account
    assert adapter_rec.adapters[6].calls[0][1] is account
    assert adapter_rec.adapters[6].calls[0][2] is plan
    assert adapter_rec.adapters[7].calls[0][2] is listing
    assert adapter_rec.adapters[7].calls[0][3] is payload
    assert adapter_rec.adapters[10].calls[0][1] is account


def test_resolver_failure_propagates_before_any_adapter_build() -> None:
    """真实默认 session_builder 按次解析：凭证缺失在构造 adapter 前稳定失败。"""

    class MissingResolver:
        def paris_credentials_for(self, credential_ref: str) -> ParisCredential:
            raise ConfigurationError(
                "the credential is not available",
                details={"field": "credential_ref", "reason": "missing"},
            )

    adapter_rec = AdapterBuilderRecorder()
    router = ParisAccountRouter(resolver=MissingResolver(), adapter_builder=adapter_rec)
    account = make_account(ref="pa_missing")
    with pytest.raises(ConfigurationError) as exc:
        router.check_account(account)
    assert _reason(exc.value) == "missing"
    # 错误不回显 ref / URL / 账号名。
    text = _public(exc.value)
    assert "pa_missing" not in text and PUBLIC_A not in text and "seller_a" not in text
    assert adapter_rec.sessions == []


def test_stored_pim_key_without_bff_endpoint_fails_closed_per_call() -> None:
    """凭证含 pim_bff_api_key 但账号 config 未声明 bff_base_url → 逐次调用
    fail-closed（既有 build_paris_session 语义），不静默弃用已存 key。"""
    pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
    resolver = CountingParisResolver(
        {"pa_a": _paris_credential(FAKE_KEY_A, pim_key=FAKE_PIM_A)}
    )
    adapter_rec = AdapterBuilderRecorder()
    router = ParisAccountRouter(resolver=resolver, adapter_builder=adapter_rec)
    account = make_account(ref="pa_a", profile=PROFILE_B)  # config 无 bff_base_url
    with pytest.raises(ConfigurationError) as exc:
        router.check_account(account)
    assert exc.value.details["field"] == "bff_base_url"
    assert _reason(exc.value) == "missing"
    assert "pa_a" not in _public(exc.value) and FAKE_PIM_A not in _public(exc.value)
    assert resolver.calls == ["pa_a"]  # 恰好一次解析
    assert adapter_rec.sessions == []


def test_router_construction_is_zero_io_and_methods_trigger_resolution() -> None:
    router, resolver, session_rec, adapter_rec = make_router()
    # 构造零凭证 IO/零网络：resolver/session/adapter 全部零活动。
    assert resolver.calls == []
    assert session_rec.kwargs == []
    assert adapter_rec.sessions == []
    assert "pa_a" not in repr(router) and PUBLIC_A not in repr(router)

    router.check_account(make_account())
    assert resolver.calls == []  # fake session builder 不解析；解析发生在真实 builder
    assert len(session_rec.kwargs) == 1
    assert len(adapter_rec.sessions) == 1


def test_distinct_accounts_resolve_and_build_separately_no_reuse() -> None:
    router, _, session_rec, adapter_rec = make_router()
    account_a = make_account(account_key="seller_a", ref="pa_a", profile=PROFILE_A)
    account_b = make_account(
        account_key="seller_b",
        display_name="Tienda Paris B",
        ref="pa_b",
        profile=PROFILE_B,
    )

    router.check_account(account_a)
    router.check_account(account_b)
    router.check_account(account_a)

    # 每次调用都分别构造 session；账号 B 无 bff 端点 → bff_base_url=None。
    assert len(session_rec.sessions) == 3
    assert [k["credential_ref"] for k in session_rec.kwargs] == ["pa_a", "pa_b", "pa_a"]
    assert [k["public_base_url"] for k in session_rec.kwargs] == [PUBLIC_A, PUBLIC_B, PUBLIC_A]
    assert [k["bff_base_url"] for k in session_rec.kwargs] == [BFF_A, None, BFF_A]
    # 同一账号重复调用也不复用/串用 session 与 adapter。
    assert session_rec.sessions[0] is not session_rec.sessions[2]
    assert len({id(s) for s in session_rec.sessions}) == 3
    assert len(adapter_rec.adapters) == 3
    # 每次调用把该次账号原样传给对应 adapter。
    assert adapter_rec.adapters[0].calls[0][1] is account_a
    assert adapter_rec.adapters[1].calls[0][1] is account_b
    assert adapter_rec.adapters[2].calls[0][1] is account_a


def test_config_profile_tolerates_extra_non_sensitive_keys() -> None:
    router, _, session_rec, _ = make_router()
    account = make_account(profile=PROFILE_A_EXTRA)
    result = router.check_account(account)
    assert result.ok is True
    # 只读取 public_base_url/bff_base_url 两个端点键；额外发布默认键不影响。
    assert session_rec.kwargs[0]["public_base_url"] == PUBLIC_A
    assert session_rec.kwargs[0]["bff_base_url"] == BFF_A


# ---------------------------------------------------------------------------
# 2. 账号/配置/端点门禁（reject 路径零 IO、错误不回显）
# ---------------------------------------------------------------------------


def test_rejects_non_paris_account_before_any_build() -> None:
    router, resolver, session_rec, adapter_rec = make_router()
    account = make_account(
        channel=Channel.MERCADO_LIBRE,
        account_key="seller_ml",
        display_name="Tienda Mercado",
        ref="ml_ref",
    )
    with pytest.raises(ConfigurationError) as exc:
        router.check_account(account)
    assert _reason(exc.value) == "not_paris"
    text = _public(exc.value)
    for secret_value in ("seller_ml", "Tienda Mercado", "ml_ref", PUBLIC_A, BFF_A):
        assert secret_value not in text
    assert resolver.calls == [] and session_rec.kwargs == [] and adapter_rec.sessions == []


def test_rejects_disabled_account_before_any_build() -> None:
    router, resolver, session_rec, adapter_rec = make_router()
    account = make_account(status=ChannelAccountStatus.DISABLED)
    with pytest.raises(InvalidStateError) as exc:
        router.check_account(account)
    assert _reason(exc.value) == "disabled"
    assert "seller_a" not in _public(exc.value)
    assert resolver.calls == [] and session_rec.kwargs == [] and adapter_rec.sessions == []


def test_rejects_missing_credential_ref() -> None:
    router, _, session_rec, adapter_rec = make_router()
    account = duck_account(credential_ref="")
    with pytest.raises(ConfigurationError) as exc:
        router.check_account(account)
    assert _reason(exc.value) == "missing"
    assert session_rec.kwargs == [] and adapter_rec.sessions == []


def test_rejects_missing_public_base_url() -> None:
    router, _, session_rec, adapter_rec = make_router()
    for profile in ({}, {"bff_base_url": BFF_A}):
        account = make_account(profile=profile)
        with pytest.raises(ConfigurationError) as exc:
            router.check_account(account)
        assert exc.value.details["field"] == "public_base_url"
        assert _reason(exc.value) == "missing"
    assert session_rec.kwargs == [] and adapter_rec.sessions == []


@pytest.mark.parametrize(
    "bad_url, expected_reason",
    [
        ("http://api.paris.example.test/v2", "not_https"),
        ("ftp://api.paris.example.test/v2", "not_https"),
        ("api.paris.example.test/v2", "not_https"),
        ("https://", "invalid_value"),
        ("https://user:pass@api.paris.example.test/v2", "invalid_value"),
        ("https://api.paris.example.test/v2#fragment", "invalid_value"),
        ("https://api.paris.example.test/v2?campaign=summer", "invalid_value"),
        ("https://api.paris.example.test/v2?x=1&y=2", "invalid_value"),
    ],
)
def test_rejects_invalid_or_non_https_public_base_url(bad_url: str, expected_reason: str) -> None:
    router, resolver, session_rec, adapter_rec = make_router()
    account = make_account(profile={"public_base_url": bad_url})
    with pytest.raises(ConfigurationError) as exc:
        router.check_account(account)
    assert exc.value.details["field"] == "public_base_url"
    assert _reason(exc.value) == expected_reason
    # 错误不回显 URL 值；reject 路径零 session/零 adapter/零 resolver。
    assert bad_url not in _public(exc.value)
    assert session_rec.kwargs == [] and adapter_rec.sessions == [] and resolver.calls == []


@pytest.mark.parametrize(
    "bad_value",
    ["", "   https://api.paris.example.test/v2", True, 123, ["https://api.paris.example.test"]],
)
def test_rejects_endpoint_values_unusable_even_through_duck_accounts(bad_value: object) -> None:
    # 空串/纯空白/非字符串等形态连 ChannelAccount 自身构造都会拒绝或清洗；
    # router 对这些形态仍必须 fail-closed（鸭子账号绕过构造器清洗的防御纵深）。
    router, _, session_rec, adapter_rec = make_router()
    account = duck_account(config_profile={"public_base_url": bad_value})
    with pytest.raises(ConfigurationError) as exc:
        router.check_account(account)
    assert exc.value.details["field"] == "public_base_url"
    assert _reason(exc.value) == "invalid_value"
    assert session_rec.kwargs == [] and adapter_rec.sessions == []


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://bff.paris.example.test",
        "not-a-url",
        "https://",
        "https://bff.paris.example.test/api?store=1",
        "https://bff.paris.example.test/api?v=2026&lang=es",
    ],
)
def test_rejects_invalid_bff_base_url_when_provided(bad_url: str) -> None:
    router, resolver, session_rec, adapter_rec = make_router()
    account = make_account(profile={"public_base_url": PUBLIC_A, "bff_base_url": bad_url})
    with pytest.raises(ConfigurationError) as exc:
        router.check_account(account)
    assert exc.value.details["field"] == "bff_base_url"
    assert bad_url not in _public(exc.value)
    # reject 路径零 session/零 adapter/零 resolver（带 query 也须零 IO）。
    assert session_rec.kwargs == [] and adapter_rec.sessions == [] and resolver.calls == []


def test_duck_account_without_bff_key_resolves_without_bff() -> None:
    router, _, session_rec, _ = make_router()
    account = duck_account(config_profile=dict(PROFILE_B))
    assert router.check_account(account).ok is True
    assert session_rec.kwargs[0]["public_base_url"] == PUBLIC_B
    assert session_rec.kwargs[0]["bff_base_url"] is None


def test_rejects_sensitive_config_keys() -> None:
    router, _, session_rec, adapter_rec = make_router()
    account = duck_account(
        config_profile={"public_base_url": PUBLIC_A, "api_secret_token": "should-not-leak"}
    )
    with pytest.raises(ConfigurationError) as exc:
        router.check_account(account)
    assert exc.value.details["field"] == "config_profile"
    assert _reason(exc.value) == "sensitive_key"
    text = _public(exc.value)
    assert "should-not-leak" not in text and PUBLIC_A not in text
    assert session_rec.kwargs == [] and adapter_rec.sessions == []


def test_rejects_non_mapping_config_profile() -> None:
    router, _, session_rec, adapter_rec = make_router()
    account = duck_account(config_profile=["https://api.paris.example.test"])
    with pytest.raises(ConfigurationError) as exc:
        router.check_account(account)
    assert exc.value.details["field"] == "config_profile"
    assert _reason(exc.value) == "invalid_type"
    assert session_rec.kwargs == [] and adapter_rec.sessions == []


def test_rejects_malformed_account_channel_and_status_tokens() -> None:
    router, _, session_rec, adapter_rec = make_router()
    for account, expected_reason in (
        (duck_account(channel="unknown_channel"), "unsupported_channel"),
        (duck_account(channel=123), "invalid_type"),
        (duck_account(status="paused"), "invalid_status"),
    ):
        with pytest.raises(InvalidArgumentError) as exc:
            router.check_account(account)
        assert _reason(exc.value) == expected_reason
    assert session_rec.kwargs == [] and adapter_rec.sessions == []


# ---------------------------------------------------------------------------
# 3. 账号归属漂移门禁（reject 路径零 IO）
# ---------------------------------------------------------------------------


def test_rejects_listing_account_drift() -> None:
    router, resolver, session_rec, adapter_rec = make_router()
    account = make_account(account_key="seller_a", ref="pa_a")
    foreign_listing = make_listing(account_key="seller_b")
    with pytest.raises(InvalidArgumentError) as exc:
        router.sync_status(account, foreign_listing)
    assert exc.value.details["field"] == "listing"
    assert _reason(exc.value) == "account_mismatch"
    assert "seller_b" not in _public(exc.value) and "seller_a" not in _public(exc.value)
    assert resolver.calls == [] and session_rec.kwargs == [] and adapter_rec.sessions == []


def test_rejects_listing_channel_drift() -> None:
    router, _, session_rec, adapter_rec = make_router()
    account = make_account(account_key="seller_a")
    cross_channel_listing = make_listing(channel=Channel.MERCADO_LIBRE, account_key="seller_a")
    with pytest.raises(InvalidArgumentError) as exc:
        router.read_listing(account, cross_channel_listing)
    assert exc.value.details["field"] == "listing"
    assert _reason(exc.value) == "channel_mismatch"
    assert session_rec.kwargs == [] and adapter_rec.sessions == []


def test_rejects_plan_account_drift() -> None:
    router, _, session_rec, adapter_rec = make_router()
    account = make_account(account_key="seller_a", ref="pa_a")
    foreign_plan = make_plan(account_key="seller_b")
    with pytest.raises(InvalidArgumentError) as exc:
        router.preflight(account, foreign_plan)
    assert exc.value.details["field"] == "plan"
    assert _reason(exc.value) == "account_mismatch"
    assert session_rec.kwargs == [] and adapter_rec.sessions == []


def test_ownership_checked_for_all_writable_and_status_methods() -> None:
    router, _, session_rec, _ = make_router()
    account = make_account(account_key="seller_a")
    foreign_listing = make_listing(account_key="seller_other")
    payload = make_payload()
    for method in ("publish", "update"):
        with pytest.raises(InvalidArgumentError) as exc:
            getattr(router, method)(account, foreign_listing, payload)
        assert _reason(exc.value) == "account_mismatch"
    for method in ("sync_status", "read_listing"):
        with pytest.raises(InvalidArgumentError) as exc:
            getattr(router, method)(account, foreign_listing)
        assert _reason(exc.value) == "account_mismatch"
    assert session_rec.kwargs == []


# ---------------------------------------------------------------------------
# 4. 归一委派：成功/已分类失败/不确定传输全部由既有 Bridge 处理
# ---------------------------------------------------------------------------


def test_classified_failure_is_normalized_by_existing_bridge() -> None:
    pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
    from paris_ops.adapters.v2.contracts import (
        ChannelError as ParisChannelError,
        ChannelFailureKind as ParisChannelFailureKind,
    )
    from paris_ops.adapters.v2.errors import ParisChannelFailure

    class FailingAdapter(RecordingParisAdapter):
        def publish(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ListingPublishResult:
            self._record("publish", account, listing, payload)
            raise ParisChannelFailure(
                ParisChannelError(
                    kind=ParisChannelFailureKind.AUTHENTICATION,
                    message="channel rejected the credentials",
                    code="http_401",
                    details={"http_status": 401},
                )
            )

    class FailingAdapterBuilder:
        def __init__(self) -> None:
            self.sessions: list[object] = []
            self.adapters: list[FailingAdapter] = []

        def __call__(self, session: object) -> FailingAdapter:
            self.sessions.append(session)
            adapter = FailingAdapter(session)
            self.adapters.append(adapter)
            return adapter

    resolver = CountingParisResolver()
    session_rec = SessionBuilderRecorder()
    adapter_rec = FailingAdapterBuilder()
    router = ParisAccountRouter(resolver=resolver, session_builder=session_rec, adapter_builder=adapter_rec)
    account = make_account()
    with pytest.raises(ChannelBridgeError) as exc:
        router.publish(account, make_listing(account_key="seller_a"), make_payload())
    err = exc.value
    assert err.channel_error.kind is ChannelFailureKind.AUTHENTICATION
    assert err.channel_error.scope is ErrorScope.GLOBAL
    assert err.channel_error.code == "http_401"
    assert "pa_a" not in _public(err) and PUBLIC_A not in _public(err)
    assert len(adapter_rec.sessions) == 1


def test_uncertain_transport_keeps_unknown_semantics_via_bridge() -> None:
    pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
    from paris_ops.adapters.v2.errors import ParisTransportError

    class TransportAdapter(RecordingParisAdapter):
        def update(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ListingUpdateResult:
            self._record("update", account, listing, payload)
            raise ParisTransportError("response_lost")

    resolver = CountingParisResolver()
    router = ParisAccountRouter(
        resolver=resolver,
        session_builder=SessionBuilderRecorder(),
        adapter_builder=lambda session: TransportAdapter(session),
    )
    account = make_account()
    with pytest.raises(ChannelBridgeTransportError) as exc:
        router.update(account, make_listing(account_key="seller_a"), make_payload())
    assert exc.value.reason is UncertainReason.RESPONSE_LOST
    assert exc.value.to_public()["reason"] == "response_lost"


def test_unregistered_exceptions_propagate_raw_not_swallowed() -> None:
    class BoomAdapter(RecordingParisAdapter):
        def read_listing(
            self, account: ChannelAccount, listing: ChannelListing
        ) -> ListingStatusResult:
            self._record("read_listing", account, listing)
            raise RuntimeError("opaque programming error body")

    router = ParisAccountRouter(
        resolver=CountingParisResolver(),
        session_builder=SessionBuilderRecorder(),
        adapter_builder=lambda session: BoomAdapter(session),
    )
    with pytest.raises(RuntimeError) as exc:
        router.read_listing(make_account(), make_listing(account_key="seller_a"))
    assert "opaque programming error body" in str(exc.value)


# ---------------------------------------------------------------------------
# 5. 真实巴黎组合（importorskip paris-ops；默认 session_builder =
#    build_paris_session；adapter seam = 既有 ParisV2Adapter(session=...)）
# ---------------------------------------------------------------------------


def _paris_credential(public_key: str, pim_key: str | None = None) -> ParisCredential:
    return ParisCredential(public_api_key=public_key, pim_bff_api_key=pim_key)


def test_default_session_builder_resolves_each_account_and_builds_independent_session() -> None:
    pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
    resolver = CountingParisResolver(
        {
            "pa_a": _paris_credential(FAKE_KEY_A, pim_key=FAKE_PIM_A),
            "pa_b": _paris_credential(FAKE_KEY_B),
        }
    )
    adapter_rec = AdapterBuilderRecorder()
    # session_builder 缺省 → 既有 build_paris_session（真实 ParisSession，零网络）。
    router = ParisAccountRouter(resolver=resolver, adapter_builder=adapter_rec)

    account_a = make_account(account_key="seller_a", ref="pa_a", profile=PROFILE_A)
    account_b = make_account(account_key="seller_b", ref="pa_b", profile=PROFILE_B)
    assert router.check_account(account_a).ok is True
    assert router.check_account(account_b).ok is True
    assert router.check_account(account_a).ok is True
    # 账号 C：config 声明 bff_base_url 但凭证未存 pim key → BFF 能力缺失
    # （session.bff=None；不猜测、不构造 client）。
    resolver.documents["pa_c"] = _paris_credential(FAKE_KEY_A)
    account_c = make_account(account_key="seller_c", ref="pa_c", profile=PROFILE_A)
    assert router.check_account(account_c).ok is True

    # 每次调用各自解析各自凭证；同一 ref 重复调用不缓存/不串用 key。
    assert resolver.calls == ["pa_a", "pa_b", "pa_a", "pa_c"]
    sessions = adapter_rec.sessions
    assert len(sessions) == 4
    assert sessions[0] is not sessions[1] and sessions[0] is not sessions[2]
    # 各 session 的 public client 使用各自解析出的 key 与端点。
    assert sessions[0].public.api_key == FAKE_KEY_A
    assert sessions[1].public.api_key == FAKE_KEY_B
    assert sessions[2].public.api_key == FAKE_KEY_A
    assert sessions[0].public.base_url == PUBLIC_A
    assert sessions[1].public.base_url == PUBLIC_B
    # 同一账号的两次调用是两个独立 session/client（绝不复用对象）。
    assert sessions[0].public is not sessions[2].public
    # bff 能力：账号 A 声明 bff 且凭证含 pim key → session.bff 装配；
    # 账号 B 未声明 bff（config 无 bff_base_url）→ session.bff=None；
    # 账号 C 声明 bff 但凭证无 pim key → BFF 能力缺失 bff=None。
    assert sessions[0].bff is not None and sessions[0].bff.base_url == BFF_A
    assert sessions[0].bff.pim_apikey == FAKE_PIM_A
    assert sessions[1].bff is None
    assert sessions[3].bff is None and sessions[3].public.api_key == FAKE_KEY_A
    # 任何公开输出/对象不带出 secret。
    assert FAKE_KEY_A not in repr(sessions[0]) and FAKE_PIM_A not in repr(sessions[0])


def test_default_adapter_builder_constructs_existing_paris_v2_adapter() -> None:
    pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
    from paris_ops.adapters.v2 import ParisV2Adapter

    from commerce_ops.adapters.channel.paris_account_router import default_adapter_builder

    resolver = CountingParisResolver({"pa_a": _paris_credential(FAKE_KEY_A)})
    # 全部缺省：默认 session_builder + 默认 adapter_builder（既有 ParisV2Adapter）。
    router = ParisAccountRouter(resolver=resolver)
    session = router._session_builder(
        resolver=resolver,
        credential_ref="pa_a",
        public_base_url=PUBLIC_A,
        bff_base_url=None,
    )
    adapter = default_adapter_builder(session)
    assert isinstance(adapter, ParisV2Adapter)


# ---------------------------------------------------------------------------
# 6. 构造期装配错误
# ---------------------------------------------------------------------------


def test_router_rejects_bad_injection_shapes() -> None:
    with pytest.raises(TypeError):
        ParisAccountRouter(resolver=object())
    with pytest.raises(TypeError):
        ParisAccountRouter(resolver=CountingParisResolver(), session_builder="not-callable")
    with pytest.raises(TypeError):
        ParisAccountRouter(resolver=CountingParisResolver(), adapter_builder=123)
