"""S6-03D ChannelAdapter Bridge 定向测试（先写后实现；只使用 fake 渠道 Adapter）。

覆盖（对应任务验收标准）：

- 通用 ``ChannelAdapterBridge`` 实现平台 ``ChannelAdapter`` 冻结 Port 的 **8 个
  方法面**；平台 ``ChannelAccount``/``ListingPlan``/``ChannelListing``/
  ``FrozenPayload`` **只读透传**给渠道 Adapter（同对象引用、payload 字节不被
  重编译）；Bridge 不读取 Repository、不做本地 IO。
- 成功结果一律重建为 ``commerce_ops.application.channel`` 冻结 DTO（镜像 DTO
  不泄漏）；时间/枚举/Mapping 按平台构造器**再次校验**（坏 shape 数据在平台侧
  被拒，fail-closed 不回显内容）。
- 已分类失败（局部 sku/listing、全局 account/authentication/rate_limit/
  channel_unavailable）→ 平台 ``ChannelError`` 数据（kind/code/safe
  details/scope 语义保留），以 ``ChannelBridgeError`` 抛出且不携带原异常正文。
- 不确定传输（timeout/disconnect/response_lost/malformed_response 及平台 token
  直通）→ ``ChannelBridgeTransportError``（平台 ``UncertainReason``），**永不**
  误报为 FAILED。
- 敏感 details 递归拒绝（平台构造器，reason ``sensitive_key``）、未知 kind /
  未知 reason / 未知渠道 fail-closed、未注册异常与编程错误**原样传播**不被吞掉。
- Mercado/Paris 接线子模块（若渠道包可导入）用**真实渠道异常类型**验证同一
  Bridge 基础规则；渠道包缺失时相应用例自动跳过（测试不访问网络/真实凭证）。

只使用显式构造的 fake Adapter / fake 结果 / fake 异常；不导入正式运行态、
secrets、workspace 或任何凭证；不调用网络。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from commerce_ops.adapters.channel.bridge import (
    ChannelAdapterBridge,
    ChannelBridgeError,
    ChannelBridgeTransportError,
)
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.channel.adapter import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategoryAttribute,
    CategoryAttributeValueLabel,
    CategoryCandidate,
    CategorySearchResult,
    CategoryTreeResult,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    PreflightItemResult,
    PreflightResult,
)
from commerce_ops.application.channel.attempts import UncertainReason
from commerce_ops.application.channel.descriptions import (
    DescriptionStatusResult,
    DescriptionWriteResult,
)
from commerce_ops.application.channel.errors import ChannelError, ChannelFailureKind, ErrorScope
from commerce_ops.application.channel.listings import ChannelListing, ListingMember
from commerce_ops.application.channel.payload import FrozenPayload, freeze_payload
from commerce_ops.application.channel.plans import (
    ListingContent,
    ListingMode,
    ListingPlan,
    PlanMember,
)
from commerce_ops.application.contracts.errors import InvalidArgumentError

_AWARE = datetime(2026, 9, 7, 12, 0, 0, tzinfo=timezone.utc)
_TS = _AWARE.isoformat()

_PORT_METHODS = (
    "check_account",
    "search_categories",
    "get_attribute_schema",
    "preflight",
    "publish",
    "update",
    "sync_status",
    "read_listing",
)


# ---------------------------------------------------------------------------
# 平台输入构造 helpers（只读透传对象）
# ---------------------------------------------------------------------------


def make_account(channel: Channel = Channel.MERCADO_LIBRE) -> ChannelAccount:
    return ChannelAccount(
        channel=channel,
        channel_account_key="seller_001",
        display_name="Tienda Demo",
        credential_ref="cred_ref_001",
        config_profile={"listing_type_id": "gold_pro", "warranty": "seller"},
        created_at=_AWARE,
    )


def make_plan(channel: Channel = Channel.MERCADO_LIBRE) -> ListingPlan:
    return ListingPlan(
        plan_id="plan_001",
        channel=channel,
        channel_account_key="seller_001",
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
            category_id="MLC1144",
            title="Zapatillas Demo",
            description="Descripción de prueba",
            attributes={"BRAND": "Demo"},
        ),
        account_config_snapshot={"listing_type_id": "gold_pro"},
        adapter_version="mercado.adapter.v1",
        rules_version="mercado.rules.v1",
        schema_version="mercado.publish.v1",
        created_by="admin",
        created_at=_AWARE,
        hero_version_refs=("hero_v1",),
    )


def make_listing(
    channel: Channel = Channel.MERCADO_LIBRE,
    *,
    external_listing_id: str | None = None,
) -> ChannelListing:
    return ChannelListing(
        listing_key="listing_001",
        channel=channel,
        channel_account_key="seller_001",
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
        created_from_plan_id="plan_001",
        created_by="admin",
        created_at=_AWARE,
        lifecycle_status="active",
        external_listing_id=external_listing_id,
    )


def make_payload() -> FrozenPayload:
    return freeze_payload(
        {
            "title": "Zapatillas Demo",
            "variations": [{"attribute_combinations": [], "price": 19990}],
        },
        payload_schema_version="mercado.publish.v1",
        frozen_at=_AWARE,
    )


# ---------------------------------------------------------------------------
# fake 渠道结果 / 异常（与渠道包镜像公开结构同构，构造不经渠道包校验，
# 以便验证平台构造器确实「再次校验」）
# ---------------------------------------------------------------------------


class ChannelResult:
    """一个带 ``to_public()`` 的镜像-like 结果（公开结构形状同渠道包 DTO）。"""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = doc

    def to_public(self) -> dict[str, Any]:
        return dict(self._doc)


class FakeClassifiedError(Exception):
    """fake 已分类失败异常（同 ``mercado ChannelError`` / paris 包装的结构）。"""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = doc
        super().__init__("opaque channel failure body")

    def to_public(self) -> dict[str, Any]:
        return dict(self._doc)


class FakeTransportError(Exception):
    """fake 不确定传输异常（同渠道包传输异常的结构）。"""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = doc
        super().__init__("opaque transport body")

    def to_public(self) -> dict[str, Any]:
        return dict(self._doc)


def _success_docs() -> dict[str, dict[str, Any]]:
    """每方法的镜像-like 成功公开结构（形状 = 平台 DTO ``to_public()``）。"""
    return {
        "check_account": {
            "ok": True,
            "authorized": True,
            "credential_expires_at": _TS,
            "message": "credential is valid",
            "publishing_model": None,
        },
        "search_categories": {
            "search_term": "zapatos",
            "candidates": [{"category_id": "MLC1144", "name": "Zapatos", "path_status": "unavailable"}],
            "searched_at": _TS,
        },
        "get_category_tree": {
            "family_id": "family-1",
            "categories": [{"category_id": "leaf-1", "name": "Leaf", "parent_category_id": "parent-1",
                            "path_from_root": [{"id": "parent-1", "name": "Parent"}, {"id": "leaf-1", "name": "Leaf"}],
                            "is_leaf": True}],
            "retrieved_at": _TS,
        },
        "get_attribute_schema": {
            "category_id": "MLC1144",
            "attributes": [
                {"attribute_id": "BRAND", "required": True,
                 "conditional_required": False, "allow_variations": False,
                 "read_only": False, "value_type": None,
                 "allow_custom_value": False, "domain": ["A", "B"]}
            ],
            "retrieved_at": _TS,
        },
        "preflight": {
            "ok": True,
            "items": [
                {"ok": True, "check": "category", "internal_sku": None, "message": "category ok"},
                {
                    "ok": True,
                    "check": "prices_set",
                    "internal_sku": "sku_001",
                    "message": "price set",
                },
            ],
            "performed_at": _TS,
            "supported_packaging_attributes": [],
        },
        "publish": {
            "external_listing_id": "ML1234567890",
            "external_variant_ids": {"member_001": "VAR-001"},
            "platform_status": "active",
        },
        "update": {
            "external_listing_id": "ML1234567890",
            "platform_status": "active",
        },
        "sync_status": {
            "found": True,
            "external_listing_id": "ML1234567890",
            "observed_at": _TS,
            "values": {"status": "active", "available_quantity": 3},
        },
        "read_listing": {
            "found": True,
            "external_listing_id": "ML1234567890",
            "observed_at": _TS,
            "values": {"status": "active"},
        },
    }


class FakeOkAdapter:
    """全部 8 方法返回镜像-like 成功结果，并记录收到的入参（验证只读透传）。"""

    def __init__(self, docs: dict[str, dict[str, Any]] | None = None) -> None:
        self._docs = docs if docs is not None else _success_docs()
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _ok(self, name: str, args: tuple[Any, ...]) -> ChannelResult:
        self.calls.append((name, args))
        return ChannelResult(self._docs[name])

    def check_account(self, account: ChannelAccount) -> ChannelResult:
        return self._ok("check_account", (account,))

    def search_categories(self, account: ChannelAccount, search_term: str) -> ChannelResult:
        return self._ok("search_categories", (account, search_term))

    def get_category_tree(self, account: ChannelAccount, family_id: str) -> ChannelResult:
        return self._ok("get_category_tree", (account, family_id))

    def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> ChannelResult:
        return self._ok("get_attribute_schema", (account, category_id))

    def get_variant_attribute_schema(self, account: ChannelAccount, family_id: str) -> ChannelResult:
        return self._ok("get_variant_attribute_schema", (account, family_id))

    def preflight(self, account: ChannelAccount, plan: ListingPlan) -> ChannelResult:
        return self._ok("preflight", (account, plan))

    def publish(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> ChannelResult:
        return self._ok("publish", (account, listing, payload))

    def update(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> ChannelResult:
        return self._ok("update", (account, listing, payload))

    def sync_status(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
        return self._ok("sync_status", (account, listing))

    def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
        return self._ok("read_listing", (account, listing))


# ---------------------------------------------------------------------------
# 成功路径：8 方法面 + DTO 类型 + 只读透传
# ---------------------------------------------------------------------------


def test_eight_port_methods_return_rebuilt_platform_dtos() -> None:
    adapter = FakeOkAdapter()
    bridge = ChannelAdapterBridge(adapter=adapter, channel=Channel.MERCADO_LIBRE)
    account = make_account()
    plan = make_plan()
    listing = make_listing(external_listing_id="ML1234567890")
    payload = make_payload()
    expected_docs = _success_docs()

    cases: list[tuple[Any, tuple[Any, ...], type[Any], str]] = [
        (bridge.check_account, (account,), AccountCheckResult, "check_account"),
        (bridge.search_categories, (account, "zapatos"), CategorySearchResult, "search_categories"),
        (
            bridge.get_attribute_schema,
            (account, "MLC1144"),
            AttributeSchemaResult,
            "get_attribute_schema",
        ),
        (bridge.preflight, (account, plan), PreflightResult, "preflight"),
        (bridge.publish, (account, listing, payload), ListingPublishResult, "publish"),
        (bridge.update, (account, listing, payload), ListingUpdateResult, "update"),
        (bridge.sync_status, (account, listing), ListingStatusResult, "sync_status"),
        (bridge.read_listing, (account, listing), ListingStatusResult, "read_listing"),
    ]
    for method, args, platform_type, name in cases:
        result = method(*args)
        assert type(result) is platform_type, name
        # 镜像 DTO 不泄漏：结果必须是平台包类型（module 以 commerce_ops 开头）。
        assert result.__class__.__module__.startswith("commerce_ops."), name
        # 公开结构 = 渠道公开结构（时间经 ISO 往返、Mapping 顺序无关）。
        assert result.to_public() == expected_docs[name], name

    # 成功结果带平台派生语义：preflight.ok / scope 等属性可读。
    preflight = bridge.preflight(account, plan)
    assert preflight.ok is True
    assert preflight.failed_items == ()
    nested = bridge.get_attribute_schema(account, "MLC1144")
    assert isinstance(nested.attributes[0], CategoryAttribute)
    searched = bridge.search_categories(account, "zapatos")
    assert isinstance(searched.candidates[0], CategoryCandidate)
    assert searched.searched_at.tzinfo is not None


def test_category_path_crosses_bridge_and_legacy_candidate_defaults_unavailable() -> None:
    docs = _success_docs()
    docs["search_categories"] = {
        "search_term": "zapatos",
        "candidates": [
            {"category_id": "MLC1144", "name": "Zapatos", "path_status": "unavailable"},
            {"category_id": "MLC777", "name": "Botas", "path_status": "verified",
             "path_from_root": [{"id": "MLC1", "name": "Moda"}, {"id": "MLC777", "name": "Botas"}]},
        ],
        "searched_at": _TS,
    }
    bridge = ChannelAdapterBridge(adapter=FakeOkAdapter(docs), channel=Channel.MERCADO_LIBRE)
    result = bridge.search_categories(make_account(), "zapatos")
    assert result.candidates[0].path_status == "unavailable"
    assert result.candidates[0].path_from_root is None
    assert result.candidates[1].path_status == "verified"
    assert result.candidates[1].path_from_root == (("MLC1", "Moda"), ("MLC777", "Botas"))
    assert result.to_public()["candidates"][1]["path_from_root"] == [
        {"id": "MLC1", "name": "Moda"}, {"id": "MLC777", "name": "Botas"}]


def test_inputs_passed_through_read_only_never_recompiled() -> None:
    adapter = FakeOkAdapter()
    bridge = ChannelAdapterBridge(adapter=adapter, channel=Channel.PARIS)
    account = make_account(channel=Channel.PARIS)
    plan = make_plan(channel=Channel.PARIS)
    listing = make_listing(channel=Channel.PARIS, external_listing_id="paris-1")
    payload = make_payload()

    bridge.check_account(account)
    bridge.search_categories(account, "zapatos")
    bridge.get_attribute_schema(account, "MLC1144")
    bridge.preflight(account, plan)
    bridge.publish(account, listing, payload)
    bridge.update(account, listing, payload)
    bridge.sync_status(account, listing)
    bridge.read_listing(account, listing)

    seen: dict[str, tuple[Any, ...]] = {}
    for name, args in adapter.calls:
        seen[name] = args
    # 同一不可变对象实例原样透传（无复制、无重编译、无 Repository 读取）。
    assert seen["check_account"][0] is account
    assert seen["publish"][0] is account
    assert seen["publish"][1] is listing
    assert seen["publish"][2] is payload
    assert seen["update"][2] is payload
    assert seen["preflight"][1] is plan
    assert seen["sync_status"][1] is listing
    assert seen["read_listing"][1] is listing
    # 冻结 payload 不被重新编译（字节与哈希原样到达渠道 Adapter）。
    assert seen["publish"][2].payload_bytes == payload.payload_bytes


def test_schema_attribute_allow_variations_preserved_per_item() -> None:
    # Bridge 逐项保留 allow_variations（true/false 都穿透，不被默认为 False 吞掉）。
    docs = _success_docs()
    docs["get_attribute_schema"]["attributes"] = [
        {
            "attribute_id": "SIZE",
            "required": True,
            "conditional_required": False,
            "allow_variations": True,
            "read_only": False,
            "value_type": None,
            "allow_custom_value": False,
            "domain": ["M", "L"],
        },
        {
            "attribute_id": "BRAND",
            "required": True,
            "conditional_required": False,
            "allow_variations": False,
            "read_only": False,
            "value_type": None,
            "allow_custom_value": False,
            "domain": ["A", "B"],
        },
    ]
    bridge = ChannelAdapterBridge(adapter=FakeOkAdapter(docs), channel=Channel.MERCADO_LIBRE)
    result = bridge.get_attribute_schema(make_account(), "MLC1144")
    assert isinstance(result, AttributeSchemaResult)
    assert result.to_public() == {
        "category_id": "MLC1144",
        "attributes": [
            {
                "attribute_id": "SIZE",
                "required": True,
                "conditional_required": False,
                "allow_variations": True,
                "read_only": False,
                "value_type": None,
                "allow_custom_value": False,
                "domain": ["M", "L"],
            },
            {
                "attribute_id": "BRAND",
                "required": True,
                "conditional_required": False,
                "allow_variations": False,
                "read_only": False,
                "value_type": None,
                "allow_custom_value": False,
                "domain": ["A", "B"],
            },
        ],
        "retrieved_at": _TS,
    }
    by_id = {attribute.attribute_id: attribute for attribute in result.attributes}
    assert by_id["SIZE"].allow_variations is True
    assert by_id["BRAND"].allow_variations is False


def test_schema_attribute_old_channel_doc_without_field_defaults_false() -> None:
    # 旧渠道结果（无 allow_variations 键）向后兼容：平台公开 JSON 固定输出 False。
    docs = _success_docs()
    docs["get_attribute_schema"]["attributes"] = [
        {"attribute_id": "MARCA", "required": True, "domain": ["A"]}
    ]
    bridge = ChannelAdapterBridge(adapter=FakeOkAdapter(docs), channel=Channel.PARIS)
    result = bridge.get_attribute_schema(make_account(channel=Channel.PARIS), "fam-1")
    assert result.attributes[0].allow_variations is False
    assert result.to_public()["attributes"][0]["allow_variations"] is False
    assert result.to_public()["attributes"][0]["required"] is True
    assert result.to_public()["attributes"][0]["domain"] == ["A"]


@pytest.mark.parametrize("bad_value", ["yes", "true", 1, 0, None, [], {}])
def test_schema_attribute_bad_allow_variations_fails_closed(bad_value: object) -> None:
    # 坏渠道 DTO：allow_variations 显式给出但非 bool → fail-closed 拒绝，不静默回落 False。
    docs = _success_docs()
    docs["get_attribute_schema"]["attributes"] = [
        {
            "attribute_id": "SIZE",
            "required": True,
            "allow_variations": bad_value,  # type: ignore[dict-item]
            "domain": ["M", "L"],
        }
    ]
    bridge = ChannelAdapterBridge(adapter=FakeOkAdapter(docs), channel=Channel.MERCADO_LIBRE)
    with pytest.raises(InvalidArgumentError):
        bridge.get_attribute_schema(make_account(), "MLC1144")


def test_mercado_allow_variations_reaches_platform_public_json() -> None:
    # 端到端（真实 Mercado Adapter + fake 官方属性响应）：官方 tags 中的变体维度
    # 事实经 Bridge 重建后出现在平台公开 JSON（true 穿透；无事实属性保持 False）。
    mercado_v2 = pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from mercado_ops.adapters.v2.transport import FakeHttpTransport

    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge

    official_attributes = [
        {
            "id": "BRAND",
            "name": "Marca",
            "value_type": "list",
            "tags": {"required": True, "allow_variations": False, "read_only": False},
            "values": [{"id": "5891", "name": "Generica"}],
        },
        {
            "id": "COLOR",
            "name": "Color",
            "value_type": "list",
            "tags": {"required": False, "allow_variations": True, "variation_attribute": True},
            "values": [{"id": "51993", "name": "Rojo"}],
        },
        {
            "id": "SIZE",
            "name": "Talla",
            "value_type": "list",
            "tags": {"required": True, "allow_variations": True, "variation_attribute": True},
            "values": [{"id": "44939", "name": "M"}, {"id": "44941", "name": "L"}],
        },
        {
            "id": "ITEM_CONDITION",
            "name": "Condicion del item",
            "value_type": "list",
            "tags": {"required": True, "read_only": True, "fixed": True},
            "values": [{"id": "2230284", "name": "Nuevo"}],
        },
        {
            "id": "LENGTH", "name": "Largo", "value_type": "number_unit",
            "tags": {"required": False, "allow_custom_value": True},
            "values": [{"id": "SHORT", "name": "Corto"}],
            "allowed_units": [{"id": "cm", "name": "cm"}, {"id": "mm", "name": "mm"}],
            "default_unit": "cm", "value_max_length": 24,
        },
    ]
    adapter = mercado_v2.MercadoChannelAdapter(
        transport=FakeHttpTransport(responses=[(200, {}, official_attributes)]),
        api_base_url="https://api.mercadolibre.test",
        site_id="MLC",
    )
    bridge = MercadoChannelAdapterBridge(adapter=adapter)
    result = bridge.get_attribute_schema(make_account(), "MLC1144")
    assert isinstance(result, AttributeSchemaResult)
    public = result.to_public()
    assert public["category_id"] == "MLC1144"
    by_id = {attribute["attribute_id"]: attribute for attribute in public["attributes"]}
    assert by_id["COLOR"]["allow_variations"] is True
    assert by_id["SIZE"]["allow_variations"] is True
    assert by_id["BRAND"]["allow_variations"] is False
    assert by_id["ITEM_CONDITION"]["allow_variations"] is False
    assert by_id["SIZE"]["required"] is True
    assert by_id["COLOR"]["domain"] == ["Rojo"]
    assert by_id["LENGTH"]["name"] == "Largo"
    assert by_id["LENGTH"]["domain"] == ["Corto"]
    assert by_id["LENGTH"]["value_labels"] == [{"value_id": "SHORT", "label": "Corto"}]
    assert by_id["LENGTH"]["allowed_units"] == ["cm", "mm"]
    assert by_id["LENGTH"]["default_unit"] == "cm"
    assert by_id["LENGTH"]["value_max_length"] == 24


# ---------------------------------------------------------------------------
# 已分类失败：局部/全局 → 平台 ChannelError 数据（不携带原异常正文）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind_token", "expected_scope"),
    [
        ("sku", ErrorScope.LOCAL),
        ("listing", ErrorScope.LOCAL),
        ("account", ErrorScope.GLOBAL),
        ("authentication", ErrorScope.GLOBAL),
        ("rate_limit", ErrorScope.GLOBAL),
        ("channel_unavailable", ErrorScope.GLOBAL),
    ],
)
def test_classified_failures_map_to_platform_channel_error(
    kind_token: str, expected_scope: ErrorScope
) -> None:
    class FailingAdapter(FakeOkAdapter):
        def publish(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ChannelResult:
            raise FakeClassifiedError(
                {
                    "kind": kind_token,
                    "scope": expected_scope.value,
                    "code": "vendor_code_9",
                    "message": "channel rejected the listing request",
                    "details": {"http_status": 400, "attempt": 1},
                    "occurred_at": _TS,
                }
            )

    bridge = ChannelAdapterBridge(
        adapter=FailingAdapter(),
        channel=Channel.MERCADO_LIBRE,
        failure_types=(FakeClassifiedError,),
        transport_types=(FakeTransportError,),
    )
    with pytest.raises(ChannelBridgeError) as excinfo:
        bridge.publish(make_account(), make_listing(), make_payload())
    err = excinfo.value
    assert isinstance(err, ChannelBridgeError)
    assert not isinstance(err, ChannelBridgeTransportError)
    assert isinstance(err.channel_error, ChannelError)
    assert err.channel_error.kind is ChannelFailureKind(kind_token)
    assert err.channel_error.scope is expected_scope
    assert err.channel_error.code == "vendor_code_9"
    assert err.channel_error.details == {"http_status": 400, "attempt": 1}
    assert err.channel_error.message == "channel rejected the listing request"
    # 不携带原异常正文（opaque body 永不进入公开面）。
    assert "opaque" not in str(err)
    assert "opaque" not in repr(err)
    assert "opaque" not in str(err.to_public())
    assert err.to_public()["kind"] == kind_token
    assert err.to_public()["scope"] == expected_scope.value


def test_classified_error_rejects_sensitive_details_fail_closed() -> None:
    class FailingAdapter(FakeOkAdapter):
        def publish(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ChannelResult:
            raise FakeClassifiedError(
                {
                    "kind": "rate_limit",
                    "scope": "global",
                    "code": "429",
                    "message": "channel rate limit reached",
                    "details": {"access_token": "super-secret-value"},
                    "occurred_at": _TS,
                }
            )

    bridge = ChannelAdapterBridge(
        adapter=FailingAdapter(),
        channel=Channel.MERCADO_LIBRE,
        failure_types=(FakeClassifiedError,),
    )
    with pytest.raises(InvalidArgumentError) as excinfo:
        bridge.publish(make_account(), make_listing(), make_payload())
    assert excinfo.value.details == {"field": "details", "reason": "sensitive_key"}
    assert "super-secret-value" not in str(excinfo.value)


def test_classified_error_unknown_kind_fails_closed() -> None:
    class FailingAdapter(FakeOkAdapter):
        def sync_status(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
            raise FakeClassifiedError(
                {
                    "kind": "mystery_kind",
                    "scope": "global",
                    "code": "x",
                    "message": "mystery",
                    "occurred_at": _TS,
                }
            )

    bridge = ChannelAdapterBridge(
        adapter=FailingAdapter(),
        channel=Channel.MERCADO_LIBRE,
        failure_types=(FakeClassifiedError,),
    )
    with pytest.raises(InvalidArgumentError) as excinfo:
        bridge.sync_status(make_account(), make_listing())
    assert excinfo.value.details == {"field": "kind", "reason": "unknown_kind"}


# ---------------------------------------------------------------------------
# 不确定传输：timeout/disconnect/response_lost/malformed_response → UNKNOWN
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_reason", "expected_reason"),
    [
        ("timeout", UncertainReason.TIMEOUT),
        ("disconnect", UncertainReason.CONNECTION_DROPPED),
        ("response_lost", UncertainReason.RESPONSE_LOST),
        ("malformed_response", UncertainReason.RESPONSE_PARSE_FAILED),
        # 平台 token 直通（Paris 渠道形状）。
        ("connection_dropped", UncertainReason.CONNECTION_DROPPED),
        ("response_parse_failed", UncertainReason.RESPONSE_PARSE_FAILED),
    ],
)
def test_transport_failures_map_to_uncertain_reason(
    raw_reason: str, expected_reason: UncertainReason
) -> None:
    class TransportAdapter(FakeOkAdapter):
        def update(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ChannelResult:
            raise FakeTransportError(
                {
                    "reason": raw_reason,
                    "message": "opaque transport detail",
                    "occurred_at": _TS,
                }
            )

    bridge = ChannelAdapterBridge(
        adapter=TransportAdapter(),
        channel=Channel.MERCADO_LIBRE,
        failure_types=(FakeClassifiedError,),
        transport_types=(FakeTransportError,),
    )
    with pytest.raises(ChannelBridgeTransportError) as excinfo:
        bridge.update(make_account(), make_listing(), make_payload())
    err = excinfo.value
    assert isinstance(err, ChannelBridgeTransportError)
    assert not isinstance(err, ChannelBridgeError)  # 不确定写绝不误报 FAILED
    assert err.reason is expected_reason
    assert err.reason in (
        UncertainReason.TIMEOUT,
        UncertainReason.CONNECTION_DROPPED,
        UncertainReason.RESPONSE_PARSE_FAILED,
        UncertainReason.RESPONSE_LOST,
    )
    # 固定安全文案；原异常正文/渠道 token 值不回显。
    assert err.message
    assert "opaque" not in err.message
    assert err.to_public() == {"reason": expected_reason.value, "message": err.message}


def test_transport_error_unknown_reason_fails_closed() -> None:
    class TransportAdapter(FakeOkAdapter):
        def update(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ChannelResult:
            raise FakeTransportError({"reason": "mystery_reason", "occurred_at": _TS})

    bridge = ChannelAdapterBridge(
        adapter=TransportAdapter(),
        channel=Channel.MERCADO_LIBRE,
        transport_types=(FakeTransportError,),
    )
    with pytest.raises(InvalidArgumentError):
        bridge.update(make_account(), make_listing(), make_payload())


# ---------------------------------------------------------------------------
# fail-closed：未知异常不吞、编程错误原样传播
# ---------------------------------------------------------------------------


def test_unregistered_unknown_exception_propagates_untouched() -> None:
    boom = RuntimeError("programming boom")

    class BoomAdapter(FakeOkAdapter):
        def check_account(self, account: ChannelAccount) -> ChannelResult:
            raise boom

    # 未注册任何异常类型（也含注册另一类型但抛出未知异常）→ 原样传播。
    bridge = ChannelAdapterBridge(adapter=BoomAdapter(), channel=Channel.MERCADO_LIBRE)
    with pytest.raises(RuntimeError) as excinfo:
        bridge.check_account(make_account())
    assert excinfo.value is boom

    registered = ChannelAdapterBridge(
        adapter=BoomAdapter(),
        channel=Channel.MERCADO_LIBRE,
        failure_types=(FakeClassifiedError,),
    )
    with pytest.raises(RuntimeError) as excinfo2:
        registered.check_account(make_account())
    assert excinfo2.value is boom


def test_unregistered_classified_like_exception_is_not_guessed() -> None:
    class SneakyAdapter(FakeOkAdapter):
        def publish(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ChannelResult:
            # 形状与渠道失败一致但**未注册**：不得猜测为已分类失败。
            raise FakeClassifiedError(
                {"kind": "listing", "message": "unregistered", "occurred_at": _TS}
            )

    bridge = ChannelAdapterBridge(adapter=SneakyAdapter(), channel=Channel.MERCADO_LIBRE)
    with pytest.raises(FakeClassifiedError):
        bridge.publish(make_account(), make_listing(), make_payload())


# ---------------------------------------------------------------------------
# 平台构造器「再次校验」：坏 shape 数据在平台侧拒绝（不回显内容）
# ---------------------------------------------------------------------------


def test_result_timestamp_must_be_iso8601() -> None:
    docs = _success_docs()
    docs["sync_status"]["observed_at"] = "not-a-date"
    bridge = ChannelAdapterBridge(adapter=FakeOkAdapter(docs), channel=Channel.MERCADO_LIBRE)
    with pytest.raises(InvalidArgumentError):
        bridge.sync_status(make_account(), make_listing())


def test_status_values_reject_bool_via_platform_builder() -> None:
    docs = _success_docs()
    docs["read_listing"]["values"] = {"active": True}  # 平台只允许 int/str 观测值
    bridge = ChannelAdapterBridge(adapter=FakeOkAdapter(docs), channel=Channel.MERCADO_LIBRE)
    with pytest.raises(InvalidArgumentError):
        bridge.read_listing(make_account(), make_listing())


def test_attribute_domain_items_revalidated_by_platform_builder() -> None:
    docs = _success_docs()
    docs["get_attribute_schema"]["attributes"] = [
        {"attribute_id": "BRAND", "required": True, "domain": ["  padded  "]}
    ]
    bridge = ChannelAdapterBridge(adapter=FakeOkAdapter(docs), channel=Channel.MERCADO_LIBRE)
    with pytest.raises(InvalidArgumentError):
        bridge.get_attribute_schema(make_account(), "MLC1144")


def test_malformed_result_shape_raises_and_is_not_silent() -> None:
    class NoPublicAdapter(FakeOkAdapter):
        def check_account(self, account: ChannelAccount) -> int:
            return 42  # 无 to_public()

    bridge = ChannelAdapterBridge(adapter=NoPublicAdapter(), channel=Channel.MERCADO_LIBRE)
    with pytest.raises(TypeError):
        bridge.check_account(make_account())

    class BadPublicAdapter(FakeOkAdapter):
        def check_account(self, account: ChannelAccount) -> ChannelResult:
            result = ChannelResult({"ok": True})
            result.to_public = lambda: 7  # type: ignore[method-assign]  # to_public 非 Mapping
            return result

    bad = ChannelAdapterBridge(adapter=BadPublicAdapter(), channel=Channel.MERCADO_LIBRE)
    with pytest.raises(TypeError):
        bad.check_account(make_account())


# ---------------------------------------------------------------------------
# 构造期门禁：未知渠道 / 缺方法面
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_channel", ["amazon", "mercado_libre ", "MERCADO_LIBRE", 7, None])
def test_unsupported_channel_rejected_at_construction(bad_channel: object) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        ChannelAdapterBridge(adapter=FakeOkAdapter(), channel=bad_channel)  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] in ("unsupported_channel", "invalid_type")


def test_supported_channel_tokens_accepted() -> None:
    bridge_ml = ChannelAdapterBridge(adapter=FakeOkAdapter(), channel="mercado_libre")
    bridge_paris = ChannelAdapterBridge(adapter=FakeOkAdapter(), channel=Channel.PARIS)
    assert bridge_ml.channel is Channel.MERCADO_LIBRE
    assert bridge_paris.channel is Channel.PARIS


def test_missing_port_method_rejected_at_construction() -> None:
    adapter_7 = FakeOkAdapter()
    adapter_7.publish = None  # type: ignore[method-assign]  # 遮蔽类方法 → 缺方法面
    with pytest.raises(InvalidArgumentError) as excinfo:
        ChannelAdapterBridge(adapter=adapter_7, channel=Channel.MERCADO_LIBRE)
    assert excinfo.value.details == {"field": "adapter", "reason": "missing_method"}

    with pytest.raises(InvalidArgumentError):
        ChannelAdapterBridge(adapter=None, channel=Channel.MERCADO_LIBRE)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Mercado/Paris 接线子模块：真实渠道异常类型（渠道包可导入时执行）
# ---------------------------------------------------------------------------


def test_mercado_wiring_maps_real_exception_types() -> None:
    mercado_v2 = pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge

    class MercadoFailingAdapter(FakeOkAdapter):
        def publish(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ChannelResult:
            raise mercado_v2.ChannelError(
                mercado_v2.ChannelFailureKind.RATE_LIMIT,
                "channel rate limit reached",
                code="429",
                details={"http_status": 429},
            )

    bridge = MercadoChannelAdapterBridge(adapter=MercadoFailingAdapter())
    assert bridge.channel is Channel.MERCADO_LIBRE
    with pytest.raises(ChannelBridgeError) as excinfo:
        bridge.publish(make_account(), make_listing(), make_payload())
    err = excinfo.value
    assert isinstance(err.channel_error, ChannelError)
    assert err.channel_error.kind is ChannelFailureKind.RATE_LIMIT
    assert err.channel_error.scope is ErrorScope.GLOBAL
    assert err.channel_error.code == "429"

    class MercadoTransportAdapter(FakeOkAdapter):
        def update(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ChannelResult:
            raise mercado_v2.UncertainTransportError(
                mercado_v2.UncertainReasonKind.TIMEOUT,
                "channel request timed out; outcome unknown",
                method="PUT",
                endpoint="items/{id}",
            )

    bridge_t = MercadoChannelAdapterBridge(adapter=MercadoTransportAdapter())
    with pytest.raises(ChannelBridgeTransportError) as excinfo_t:
        bridge_t.update(make_account(), make_listing(), make_payload())
    assert excinfo_t.value.reason is UncertainReason.TIMEOUT


def test_paris_wiring_maps_real_exception_types() -> None:
    pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
    from paris_ops.adapters.v2.contracts import (
        ChannelError as ParisChannelError,
        ChannelFailureKind as ParisChannelFailureKind,
    )
    from paris_ops.adapters.v2.errors import (
        ParisChannelFailure,
        ParisTransportError,
    )

    from commerce_ops.adapters.channel.paris import ParisV2AdapterBridge

    class ParisFailingAdapter(FakeOkAdapter):
        def publish(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ChannelResult:
            raise ParisChannelFailure(
                ParisChannelError(
                    kind=ParisChannelFailureKind.AUTHENTICATION,
                    message="channel rejected the credentials",
                    code="http_401",
                    details={"http_status": 401},
                )
            )

    bridge = ParisV2AdapterBridge(adapter=ParisFailingAdapter())
    assert bridge.channel is Channel.PARIS
    with pytest.raises(ChannelBridgeError) as excinfo:
        bridge.publish(
            make_account(channel=Channel.PARIS),
            make_listing(channel=Channel.PARIS),
            make_payload(),
        )
    err = excinfo.value
    assert isinstance(err.channel_error, ChannelError)
    assert err.channel_error.kind is ChannelFailureKind.AUTHENTICATION
    assert err.channel_error.scope is ErrorScope.GLOBAL

    class ParisTransportAdapter(FakeOkAdapter):
        def update(
            self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
        ) -> ChannelResult:
            raise ParisTransportError("response_lost")

    bridge_t = ParisV2AdapterBridge(adapter=ParisTransportAdapter())
    with pytest.raises(ChannelBridgeTransportError) as excinfo_t:
        bridge_t.update(
            make_account(channel=Channel.PARIS),
            make_listing(channel=Channel.PARIS),
            make_payload(),
        )
    assert excinfo_t.value.reason is UncertainReason.RESPONSE_LOST


def test_wiring_submodules_pin_their_channel_tokens() -> None:
    pytest.importorskip("mercado_ops.adapters.v2", reason="mercado-ops not installed")
    pytest.importorskip("paris_ops.adapters.v2", reason="paris-ops not installed")
    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
    from commerce_ops.adapters.channel.paris import ParisV2AdapterBridge

    fake = FakeOkAdapter()
    assert MercadoChannelAdapterBridge(adapter=fake).channel is Channel.MERCADO_LIBRE
    assert ParisV2AdapterBridge(adapter=fake).channel is Channel.PARIS

    # 平台 8 方法面成功重建仍适用（同一基础规则；Mercado 结果用镜像 doc 形状）。
    bridge = MercadoChannelAdapterBridge(adapter=FakeOkAdapter())
    result = bridge.check_account(make_account())
    assert isinstance(result, AccountCheckResult)


@pytest.mark.parametrize('check,ok', [
    ('category_official', True), ('category_not_found', False),
    ('required_attributes', True), ('required_attribute_missing', False),
    ('attribute_schema', False), ('attribute_value_not_in_domain', False),
])
def test_mercado_preflight_normalizes_category_contract(check, ok):
    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
    docs = _success_docs()
    docs['preflight'] = {'items': [
        {'check': check, 'ok': ok, 'message': 'synthetic check', 'internal_sku': None},
        {'check': 'listing_type', 'ok': False, 'message': 'synthetic failure', 'internal_sku': None},
    ], 'performed_at': _TS}
    adapter = FakeOkAdapter(docs)
    result = MercadoChannelAdapterBridge(adapter=adapter).preflight(make_account(), make_plan())
    assert result.items[0].check == 'category_schema'
    assert result.items[0].ok is ok
    assert result.items[0].message == 'synthetic check'
    assert result.items[1].check == 'listing_type'
    assert result.items[1].ok is False
    assert len(adapter.calls) == 1


@pytest.mark.parametrize(
    ("check", "raw", "safe"),
    [
        ("required_attribute_missing", "required attribute MATERIAL has no value in the plan", "required_attribute_missing:MATERIAL"),
        ("fixed_attribute_conflict", "attribute FIXED_COLOR is fixed by the category and must not be set", "fixed_attribute_conflict:FIXED_COLOR"),
        ("attribute_value_not_in_domain", "attribute SIZE value is not in the official value list", "attribute_value_not_in_domain:SIZE"),
    ],
)
def test_mercado_preflight_normalizes_known_category_detail_without_raw_text(check, raw, safe):
    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
    docs = _success_docs()
    docs['preflight'] = {'items': [
        {'check': check, 'ok': False, 'message': raw, 'internal_sku': None},
    ], 'performed_at': _TS}
    result = MercadoChannelAdapterBridge(adapter=FakeOkAdapter(docs)).preflight(make_account(), make_plan())
    assert result.items[0].message == safe
    assert raw not in result.items[0].message


def test_real_mercado_preflight_reaches_platform_category_check():
    from mercado_ops.adapters.v2 import MercadoChannelAdapter
    from mercado_ops.adapters.v2.transport import FakeHttpTransport
    from commerce_ops.adapters.channel.mercado import MercadoChannelAdapterBridge
    from commerce_ops.application.channel.plan_checks import ChannelPlanChecksService
    adapter = MercadoChannelAdapter(transport=FakeHttpTransport(responses=[
        (200, {}, {'id': 'MLC1144', 'name': 'Demo'}),
        (200, {}, [{'id': 'MATERIAL', 'name': 'Material', 'tags': {'required': True}}]),
    ]), api_base_url='https://api.mercadolibre.test')
    result = MercadoChannelAdapterBridge(adapter=adapter).preflight(make_account(), make_plan())
    service = object.__new__(ChannelPlanChecksService)
    row = service._build_category_schema_row(make_plan(), result, _AWARE)
    assert row.check == 'category_schema'
    assert row.ok is False  # 缺必填属性依然阻断，不伪装为通过或依赖错误。


def test_schema_read_only_true_survives_bridge() -> None:
    docs = _success_docs()
    docs['get_attribute_schema']['attributes'][0]['read_only'] = True
    bridge = ChannelAdapterBridge(adapter=FakeOkAdapter(docs), channel=Channel.MERCADO_LIBRE)
    result = bridge.get_attribute_schema(make_account(), 'MLC1144')
    assert result.attributes[0].read_only is True
    assert result.to_public()['attributes'][0]['read_only'] is True


# ---------------------------------------------------------------------------
# 描述独立写步骤透传（2026-09-14 紧急修复）
# ---------------------------------------------------------------------------


class DescriptionOkAdapter(FakeOkAdapter):
    """在 8 方法面之上再提供描述读写方法面（可选 Port；能力探测用）。"""

    def __init__(self) -> None:
        super().__init__()
        self.description_calls: list[tuple[str, tuple[Any, ...]]] = []

    def write_description(
        self, account: ChannelAccount, listing: ChannelListing, payload: FrozenPayload
    ) -> ChannelResult:
        self.description_calls.append(("write_description", (account, listing, payload)))
        return ChannelResult(
            {
                "external_listing_id": "ML1234567890",
                "plain_text": "Texto",
                "changed": True,
                "observed_at": _TS,
            }
        )

    def read_description(
        self, account: ChannelAccount, listing: ChannelListing
    ) -> ChannelResult:
        self.description_calls.append(("read_description", (account, listing)))
        return ChannelResult(
            {
                "found": True,
                "external_listing_id": "ML1234567890",
                "plain_text": "Texto",
                "observed_at": _TS,
            }
        )


def test_description_port_is_optional_and_capability_is_forwarded() -> None:
    plain = FakeOkAdapter()
    optional = DescriptionOkAdapter()
    plain_bridge = ChannelAdapterBridge(adapter=plain, channel=Channel.MERCADO_LIBRE)
    optional_bridge = ChannelAdapterBridge(adapter=optional, channel=Channel.MERCADO_LIBRE)
    # 能力探测：未声明的渠道不生成描述步骤；声明后转发为 True。
    assert plain_bridge.supports_description is False
    assert optional_bridge.supports_description is True
    # 不支持时调用 fail-closed（清晰配置错误，不静默假装成功）。
    with pytest.raises(InvalidArgumentError):
        plain_bridge.write_description(make_account(), make_listing(), make_payload())
    with pytest.raises(InvalidArgumentError):
        plain_bridge.read_description(make_account(), make_listing())


def test_description_results_are_rebuilt_as_platform_dtos() -> None:
    adapter = DescriptionOkAdapter()
    bridge = ChannelAdapterBridge(adapter=adapter, channel=Channel.MERCADO_LIBRE)
    account = make_account()
    listing = make_listing(external_listing_id="ML1234567890")
    payload = make_payload()
    written = bridge.write_description(account, listing, payload)
    assert isinstance(written, DescriptionWriteResult)
    assert written.changed is True and written.plain_text == "Texto"
    read = bridge.read_description(account, listing)
    assert isinstance(read, DescriptionStatusResult)
    assert read.found is True and read.plain_text == "Texto"
    # 入参只读透传（同对象引用；payload 字节不被重编译）。
    name, args = adapter.description_calls[0]
    assert name == "write_description"
    assert args[2] is payload and args[1] is listing and args[0] is account


def test_paris_inventory_bridge_reconstructs_platform_dto():
    from datetime import datetime, timezone
    from paris_ops.adapters.v2.contracts import InventoryChannelRead as ParisRead
    from commerce_ops.application.channel.inventory_adapter import InventoryChannelRead
    from commerce_ops.adapters.channel.paris import ParisV2AdapterBridge
    observed = ParisRead("unsupported", 10, "item-1", None, datetime.now(timezone.utc),
                         "inventory_sync_unsupported")
    adapter = FakeOkAdapter()
    adapter.read_inventory_quantity = lambda *args: observed
    bridge = ParisV2AdapterBridge(adapter=adapter)
    result = bridge.read_inventory_quantity(None, None, "sku-1")
    assert isinstance(result, InventoryChannelRead)
    for field in ("status", "quantity", "external_listing_id", "external_member_id", "observed_at", "reason"):
        assert getattr(result, field) == getattr(observed, field)
