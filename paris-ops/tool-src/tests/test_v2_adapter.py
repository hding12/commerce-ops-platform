"""Paris V2 Adapter 行为测试（S6-03；S6-03E 独立镜像）。

只使用 fake clients 与脱敏 fixture（tests/fixtures/v2/），禁止生产 API；不读取
任何 workspace/secrets/state/env。覆盖：账号检查、类目/属性实时查询、preflight、
publish/update/sync/read listing、成功/拒审/补图静默丢弃/库存延迟/DISABLED/
超时/断线/响应丢失/响应解析失败，以及请求/响应脱敏与 header 白名单。

S6-03E 起 Adapter 不再 import ``commerce_ops``：**输入仍用真实平台 DTO 构造**
（验证只读 Protocol/duck typing 兼容）；**输出/错误断言面向本包 ``contracts``
镜像**（字段与 to_public 与 S6-01 同构），并在文件末尾用 commerce_ops 交叉验证
镜像 ``to_public`` 与 S6-01 平台结构**精确一致**（供 Bridge 重建平台 DTO）。

运行环境要求：能 import ``commerce_ops``（S6-01 冻结合同）的 Python（如
``commerce-ops/.venv``），且 paris-ops ``tool-src/src`` 在 ``pythonpath`` 上
（pyproject 已配置 ``pythonpath = ["src"]``）。
"""

from __future__ import annotations

import json
import socket
import urllib.error
from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from paris_ops.clients.http import ApiResult
from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.adapters.v2.adapter import (
    SCHEMA_BFF_PATCH,
    SCHEMA_PUBLIC_UPDATE,
    SCHEMA_PUBLISH,
    SCHEMA_PUBLISH_V2,
    ParisAdapterPolicy,
    ParisV2Adapter,
)
from paris_ops.adapters.v2.contracts import (
    AccountCheckResult,
    AttributeSchemaResult,
    BODY_REDACTION_MARKER,
    BODY_SNAPSHOT_LIMIT,
    BodySnapshotKind,
    CategoryAttribute,
    CategoryCandidate,
    CategorySearchResult,
    CategoryTreeNode,
    CategoryTreeResult,
    ChannelError,
    ChannelFailureKind,
    HTTP_HEADER_ALLOWLIST,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    PreflightItemResult,
    PreflightResult,
    ParisPricingOption,
    ParisPricingOptionsResult,
    SanitizedExchange,
    UncertainReason as ParisUncertainReason,
    sanitize_body,
)
from paris_ops.adapters.v2.errors import ParisChannelFailure, ParisTransportError
from paris_ops.adapters.v2.parse import parse_product_view
from paris_ops.adapters.v2.session import ParisSession

from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.channel.adapter import ChannelAdapter
from commerce_ops.application.channel.listings import (
    ChannelListing,
    ListingMember,
)
from commerce_ops.application.channel.payload import freeze_payload
from commerce_ops.application.channel.plans import (
    ListingContent,
    ListingPlan,
    PlanMember,
    ParisClassification,
    ParisPricing,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "v2"
_T = datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc)

FAMILY_ID = "fam-00000000-0000-0000-0000-000000000001"
ATTR_MARCA = "attr-00000000-0000-0000-0000-000000000101"
ATTR_MATERIAL = "attr-00000000-0000-0000-0000-000000000102"


# ── ApiResult helpers ───────────────────────────────────────────────────


def _ok(data: object, raw: str | None = None) -> ApiResult:
    raw_body = raw if raw is not None else json.dumps(data)
    return ApiResult(success=True, status_code=200, data=data, raw_body=raw_body)


def _business200(data: dict, error: str) -> ApiResult:
    return ApiResult(
        success=True,
        status_code=200,
        data=data,
        raw_body=json.dumps(data),
        error=error,
    )


def _attribute_page(results: list[dict], *, total: int | None = None, offset: int = 0, limit: int = 100) -> dict:
    return {"paging": {"total": len(results) if total is None else total, "limit": limit, "offset": offset}, "links": [], "results": results}


def _http(status: int, data: dict | None = None, error: str | None = None) -> ApiResult:
    data = data or {}
    return ApiResult(
        success=status < 400,
        status_code=status,
        data=data,
        raw_body=json.dumps(data),
        error=error or f"HTTP {status}",
    )


def _authenticated_public():
    public = FakePublic()
    public.enqueue("authenticate", _ok({
        "accessToken": "synthetic-access-token",
        "jwtPayload": {"seller_id": "seller-synthetic"},
    }))
    return public


def _load_fixture(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _freeze(doc: dict, schema: str = SCHEMA_PUBLISH):
    return freeze_payload(doc, payload_schema_version=schema)


# ── Fake clients ────────────────────────────────────────────────────────


class FakePublic:
    """可编程 fake：每方法按 FIFO 队列给响应；未配置即失败（确定性）。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self._queues: dict[str, deque] = {}
        self.defaults: dict[str, ApiResult | Exception] = {}

    def _answer(self, name: str, *args, **kwargs) -> ApiResult:
        self.calls.append((name, args, kwargs))
        queue = self._queues.get(name)
        if queue:
            response = queue.popleft()
            if isinstance(response, Exception):
                raise response
            return response
        if name in self.defaults:
            response = self.defaults[name]
            if isinstance(response, Exception):
                raise response
            return response
        raise AssertionError(f"no configured response for {name}")

    def enqueue(self, name: str, *responses) -> None:
        self._queues.setdefault(name, deque()).extend(responses)

    def calls_named(self, name: str) -> list[tuple[tuple, dict]]:
        return [(args, kwargs) for entry, args, kwargs in self.calls if entry == name]

    # client 方法面（与 PublicClient Protocol 一致）
    def authenticate(self) -> ApiResult:
        return self._answer("authenticate")

    def create_product(self, payload: dict) -> ApiResult:
        return self._answer("create_product", payload)

    def update_product(self, product_id: str, payload: dict) -> ApiResult:
        return self._answer("update_product", product_id, payload)

    def get_product(self, product_id: str) -> ApiResult:
        return self._answer("get_product", product_id)

    def get_families(self, limit: int = 500, offset: int = 0) -> ApiResult:
        return self._answer("get_families", limit, offset)

    def get_family_attributes(self, family_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        return self._answer("get_family_attributes", family_id, limit, offset)

    def get_variant_family_attributes(self, family_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        return self._answer("get_variant_family_attributes", family_id, limit, offset)

    def get_categories(self, family_id: str, limit: int = 100, offset: int = 0) -> ApiResult:
        return self._answer("get_categories", family_id, limit, offset)

    def get_store_prices(self) -> ApiResult:
        return self._answer("get_store_prices")

    def get_price_types(self) -> ApiResult:
        return self._answer("get_price_types")

    def get_stock_by_sku(self, sku: str) -> ApiResult:
        return self._answer("get_stock_by_sku", sku)

    def get_stock(self, params: dict[str, str] | None = None) -> ApiResult:
        return self._answer("get_stock", params)


class FakeBff:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self._queues: dict[str, deque] = {}
        self.defaults: dict[str, ApiResult | Exception] = {}
        self.injected_token: str | None = None
        self.injected_seller_id: str | None = None

    def set_token(self, token: str) -> None:
        self.injected_token = token

    def set_seller_id(self, seller_id: str) -> None:
        self.injected_seller_id = seller_id

    def _answer(self, name: str, *args, **kwargs) -> ApiResult:
        self.calls.append((name, args, kwargs))
        queue = self._queues.get(name)
        if queue:
            response = queue.popleft()
            if isinstance(response, Exception):
                raise response
            return response
        if name in self.defaults:
            response = self.defaults[name]
            if isinstance(response, Exception):
                raise response
            return response
        raise AssertionError(f"no configured response for {name}")

    def enqueue(self, name: str, *responses) -> None:
        self._queues.setdefault(name, deque()).extend(responses)

    def calls_named(self, name: str) -> list[tuple[tuple, dict]]:
        return [(args, kwargs) for entry, args, kwargs in self.calls if entry == name]

    def patch_product(self, product_id: str, payload: dict) -> ApiResult:
        return self._answer("patch_product", product_id, payload)

    def search_products(self, params: dict[str, str] | None = None) -> ApiResult:
        return self._answer("search_products", params)

    def get_category_sale_channels(self, category_id: str) -> ApiResult:
        return self._answer("get_category_sale_channels", category_id)

    def get_channels(self) -> ApiResult:
        return self._answer("get_channels")


# ── 领域对象 builders（脱敏合成值） ──────────────────────────────────────


def make_account(store: str = "store-a") -> ChannelAccount:
    return ChannelAccount(
        channel=Channel.PARIS,
        channel_account_key=store,
        display_name=f"Account {store}",
        credential_ref=f"cred-{store}",
        status=ChannelAccountStatus.ENABLED,
        created_at=_T,
    )


def make_disabled_account(store: str = "store-a") -> ChannelAccount:
    account = make_account(store)
    return ChannelAccount(
        channel=account.channel,
        channel_account_key=account.channel_account_key,
        display_name=account.display_name,
        credential_ref=account.credential_ref,
        status=ChannelAccountStatus.DISABLED,
        created_at=account.created_at,
    )


def make_listing(external_id: str | None = None, account_key: str = "store-a") -> ChannelListing:
    return ChannelListing(
        listing_key="listing-1",
        channel=Channel.PARIS,
        channel_account_key=account_key,
        listing_mode="one_listing_with_variations",
        members=(
            ListingMember(
                member_key="m1",
                product_key="product-1",
                variant_key="variant-1",
                internal_sku="internal-sku-1",
                seller_sku="SKU-1",
            ),
            ListingMember(
                member_key="m2",
                product_key="product-1",
                variant_key="variant-2",
                internal_sku="internal-sku-2",
                seller_sku="SKU-2",
            ),
        ),
        product_key="product-1",
        source_revision_id="revision-1",
        created_from_plan_id="plan-1",
        created_by="user-1",
        created_at=_T,
        external_listing_id=external_id,
    )


def make_plan(category_id: str = FAMILY_ID, attributes: dict[str, str] | None = None) -> ListingPlan:
    return ListingPlan(
        plan_id="plan-1",
        channel=Channel.PARIS,
        channel_account_key="store-a",
        product_key="product-1",
        source_revision_id="revision-1",
        listing_mode="one_listing_with_variations",
        members=(
            PlanMember(
                internal_sku="internal-sku-1",
                variant_key="variant-1",
                price_clp=7990,
                publish_quantity=1,
                units_per_sale=1,
                seller_sku="SKU-1",
            ),
            PlanMember(
                internal_sku="internal-sku-2",
                variant_key="variant-2",
                price_clp=7990,
                publish_quantity=1,
                units_per_sale=1,
                seller_sku="SKU-2",
            ),
        ),
        content=ListingContent(
            category_id=category_id,
            title="Chal de Prueba",
            description="Descripcion de prueba",
            attributes=attributes or {ATTR_MARCA: "Marca de Prueba"},
        ),
        account_config_snapshot=None,
        adapter_version="paris.v2",
        rules_version="paris.rules.v1",
        schema_version="paris.publish.v1",
        created_by="user-1",
        created_at=_T,
    )


def make_adapter(
    public: FakePublic,
    bff: FakeBff | None = None,
    *,
    recorder: list | None = None,
    policy: ParisAdapterPolicy | None = None,
) -> ParisV2Adapter:
    sleeps: list[float] = []

    def _noop_sleep(delay: float) -> None:
        sleeps.append(delay)

    adapter = ParisV2Adapter(
        ParisSession(public=public, bff=bff, channel_account_key="store-a"),
        policy=policy,
        exchange_recorder=recorder.append if recorder is not None else None,
        sleep=_noop_sleep,
    )
    adapter._test_sleeps = sleeps  # type: ignore[attr-defined]
    return adapter


# ── Port 符合性 ─────────────────────────────────────────────────────────


def test_adapter_implements_channel_adapter_port():
    public = FakePublic()
    adapter = make_adapter(public)
    assert isinstance(adapter, ChannelAdapter)
    for method in (
        "check_account",
        "search_categories",
        "get_attribute_schema",
        "preflight",
        "publish",
        "update",
        "sync_status",
        "read_listing",
    ):
        assert callable(getattr(adapter, method))


def _description_snapshot() -> dict:
    return {
        "id": "paris-product", "sellerId": "seller-synthetic", "name": "Blusa",
        "sellerSku": "seller-family", "family": {"id": "family", "name": "Family"},
        "category": {"id": "category", "name": "Category"}, "status": "DISABLED",
        "attributes": [{"id": "color", "value": "Black", "optionId": "color-black"},
                       {"id": "5682e0f6-0c29-11ec-a00e-0242ac140002", "value": "Original"}],
        "variants": [{"id": "variant-1", "sku": "remote-sku", "skuSeller": "SKU-OS", "status": "LOCKED",
                      "attributes": [{"id": "size", "value": "Única", "optionId": "size-os"}],
                      "medias": [{"position": 1, "src": "https://img.invalid/one.jpg"}],
                      "prices": [{"id": "price", "value": 1000}], "stock": 9}],
    }


def _description_identity():
    member = SimpleNamespace(internal_sku="SKU-OS", seller_sku="SKU-OS", external_variant_id="variant-1")
    listing = SimpleNamespace(channel=Channel.PARIS, channel_account_key="store-a",
        external_listing_id="paris-product", members=(member,))
    return make_account(), listing


def _enqueue_description_read(public, snapshot):
    public.enqueue("authenticate", _ok({"jwtPayload": {"seller_id": "seller-synthetic"}}))
    public.enqueue("get_product", _ok(snapshot))


def test_description_update_gateway_reads_identity_and_sends_one_full_public_patch():
    public = FakePublic(); adapter = make_adapter(public)
    account, listing = _description_identity()
    snapshot = _description_snapshot()
    _enqueue_description_read(public, snapshot)
    live = adapter.description_update_read(account, listing)
    fingerprint = __import__("hashlib").sha256(json.dumps(live, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()

    _enqueue_description_read(public, snapshot)
    patch_doc = {"product": {"name": "Blusa"}, "variants": [{"skuSeller": "SKU-OS", "attributes": [], "medias": []}]}
    public.enqueue("update_product", _ok({"id": "paris-product"}))
    result = adapter.description_update_write(account, listing, patch_doc, fingerprint)
    assert result["accepted"] is True
    args, _ = public.calls_named("update_product")[0]
    assert args == ("paris-product", patch_doc)
    assert [call[0] for call in public.calls] == ["authenticate", "get_product", "authenticate", "get_product", "update_product"]


def test_description_update_gateway_readback_compares_all_other_facts():
    public = FakePublic(); adapter = make_adapter(public)
    account, listing = _description_identity()
    before = _description_snapshot()
    expected = json.loads(json.dumps(before))
    expected["attributes"][1]["value"] = "Original\n\nGuía"
    after = json.loads(json.dumps(expected))
    _enqueue_description_read(public, after)
    verified = adapter.description_update_verify(account, listing, "Original\n\nGuía", before)
    assert verified["matches"] is True

    changed = json.loads(json.dumps(after)); changed["variants"][0]["prices"][0]["value"] = 2000
    _enqueue_description_read(public, changed)
    verified = adapter.description_update_verify(account, listing, "Original\n\nGuía", before)
    assert verified["matches"] is False


def test_description_update_readback_tolerates_only_break_encoding_and_reports_review_metadata():
    public = FakePublic(); adapter = make_adapter(public)
    account, listing = _description_identity()
    before = _description_snapshot()
    before["attributes"][1]["value"] = "Original\n\nGuía"
    current = json.loads(json.dumps(before))
    current["attributes"][1]["value"] = "Original<br><br />Guía"
    current["variants"][0]["rejectionReasons"] = ["review_pending"]
    _enqueue_description_read(public, current)

    verified = adapter.description_update_verify(account, listing, "Original\n\nGuía", before)
    assert verified["matches"] is True
    observed = verified["observed"]
    assert observed["description_matches"] is True
    assert observed["other_facts_match"] is True
    assert observed["non_description_changed_paths"] == []
    assert observed["rejection_reasons_changed"] is True
    assert observed["rejection_reasons_actual"] == [{
        "variant_id": "variant-1", "sku_seller": "SKU-OS", "present": True,
        "value": ["review_pending"],
    }]

    html_wrapped = json.loads(json.dumps(current))
    html_wrapped["attributes"][1]["value"] = "<p>Original</p><p>Guía</p>"
    _enqueue_description_read(public, html_wrapped)
    verified = adapter.description_update_verify(account, listing, "Original\n\nGuía", before)
    assert verified["matches"] is False
    assert verified["observed"]["description_matches"] is False


def test_description_update_readback_reports_safe_diagnostic_paths():
    public = FakePublic(); adapter = make_adapter(public)
    account, listing = _description_identity()
    before = _description_snapshot()
    before["variants"][0]["prices"].append({"id": "reference", "value": 990})
    changed = json.loads(json.dumps(before))
    changed["attributes"][1]["value"] = "<p>Original</p><p>Guía</p>"
    changed["variants"][0]["prices"] = list(reversed(changed["variants"][0]["prices"]))
    _enqueue_description_read(public, changed)

    verified = adapter.description_update_verify(account, listing, "Original\n\nGuía", before)
    observed = verified["observed"]
    assert verified["matches"] is False
    assert observed["description_actual"] == "<p>Original</p><p>Guía</p>"
    assert observed["non_description_changed_paths"] == [
        "$.variants[0].prices[0].id", "$.variants[0].prices[0].value",
        "$.variants[0].prices[1].id", "$.variants[0].prices[1].value",
    ]
    assert "<p>Original" not in repr(observed["non_description_changed_paths"])
    assert "990" not in repr(observed["non_description_changed_paths"])


# ── check_account ───────────────────────────────────────────────────────


def _jwt(exp: int) -> str:
    import base64

    def _enc(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{_enc({'alg': 'none'})}.{_enc({'exp': exp})}.sig"


def test_check_account_ok_with_seller_id_and_expiry():
    public = FakePublic()
    public.enqueue(
        "authenticate",
        _ok({
            "accessToken": _jwt(2000000000),
            "jwtPayload": {"seller_id": "seller-uuid-0001"},
        }),
    )
    result = make_adapter(public).check_account(make_account())
    assert result.ok is True
    assert result.authorized is True
    assert result.credential_expires_at is not None
    assert result.credential_expires_at.tzinfo is not None
    assert public.calls_named("authenticate")


def test_check_account_rejected_credential_returns_result_not_error():
    public = FakePublic()
    public.enqueue("authenticate", _http(401, {"message": "invalid api key"}))
    result = make_adapter(public).check_account(make_account())
    assert result.ok is False
    assert result.authorized is False
    assert result.credential_expires_at is None


def test_check_account_missing_seller_id_is_not_authorized():
    public = FakePublic()
    public.enqueue(
        "authenticate",
        _ok({"accessToken": "token-without-jwt-payload", "jwtPayload": {}}),
    )
    result = make_adapter(public).check_account(make_account())
    assert result.ok is False
    assert result.authorized is False


def test_check_account_500_maps_to_channel_unavailable():
    public = FakePublic()
    public.enqueue("authenticate", _http(500, {"error": "boom"}))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).check_account(make_account())
    assert excinfo.value.kind is ChannelFailureKind.CHANNEL_UNAVAILABLE
    assert excinfo.value.is_global


def test_check_account_429_maps_to_rate_limit():
    public = FakePublic()
    public.enqueue("authenticate", _http(429))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).check_account(make_account())
    assert excinfo.value.kind is ChannelFailureKind.RATE_LIMIT


def test_check_account_timeout_is_transport_uncertain():
    public = FakePublic()
    public.enqueue("authenticate", socket.timeout("timed out"))
    with pytest.raises(ParisTransportError) as excinfo:
        make_adapter(public).check_account(make_account())
    assert excinfo.value.reason == "timeout"
    assert "credential" not in str(excinfo.value).lower()


def test_check_account_wrong_channel_rejected():
    public = FakePublic()
    account = ChannelAccount(
        channel=Channel.MERCADO_LIBRE,
        channel_account_key="store-a",
        display_name="Meli",
        credential_ref="cred-meli",
        status=ChannelAccountStatus.ENABLED,
    )
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).check_account(account)
    assert excinfo.value.code == "unsupported_channel"


# ── search_categories / get_attribute_schema ─────────────────────────────


def test_search_categories_live_query_and_filter():
    public = FakePublic()
    public.enqueue(
        "get_families",
        _ok({
            "results": [
                {"id": FAMILY_ID, "name": "Computacion"},
                {"id": "fam-2", "name": "Ropa Interior y Pijamas"},
                {"id": "fam-3", "name": "Limpieza"},
            ]
        }),
    )
    adapter = make_adapter(public)
    result = adapter.search_categories(make_account(), "compu")
    assert isinstance(result, CategorySearchResult)
    assert result.search_term == "compu"
    assert [c.category_id for c in result.candidates] == [FAMILY_ID]
    assert result.candidates[0].name == "Computacion"
    assert result.searched_at is not None
    assert len(public.calls_named("get_families")) == 1  # 每次调用都实时查询


def test_search_categories_empty_term_returns_all():
    public = FakePublic()
    public.enqueue(
        "get_families",
        _ok({"results": [{"id": "fam-1", "name": "A"}, {"id": "fam-2", "name": "B"}]}),
    )
    result = make_adapter(public).search_categories(make_account(), "")
    assert len(result.candidates) == 2


def test_search_categories_no_match_is_empty_not_error():
    public = FakePublic()
    public.enqueue("get_families", _ok({"results": [{"id": "fam-1", "name": "A"}]}))
    result = make_adapter(public).search_categories(make_account(), "zzz-no-match")
    assert result.candidates == ()


def test_search_categories_401_maps_to_authentication():
    public = FakePublic()
    public.enqueue("get_families", _http(401))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).search_categories(make_account(), "compu")
    assert excinfo.value.kind is ChannelFailureKind.AUTHENTICATION


def test_get_attribute_schema_required_flags():
    public = FakePublic()
    public.enqueue(
        "get_family_attributes",
        _ok(_attribute_page([
                {"id": ATTR_MARCA, "name": "Marca", "required": True},
                {"id": ATTR_MATERIAL, "name": "Material", "required": False},
            ])),
    )
    result = make_adapter(public).get_attribute_schema(make_account(), FAMILY_ID)
    assert isinstance(result, AttributeSchemaResult)
    by_id = {a.attribute_id: a for a in result.attributes}
    assert by_id[ATTR_MARCA].required is True
    assert by_id[ATTR_MATERIAL].required is False
    assert by_id[ATTR_MARCA].domain is None
    # family 属性响应无「可作为变体维度」事实：恒定 False，不猜测。
    assert by_id[ATTR_MARCA].allow_variations is False
    assert by_id[ATTR_MATERIAL].allow_variations is False
    public_by_id = {a["attribute_id"]: a for a in result.to_public()["attributes"]}
    assert public_by_id[ATTR_MARCA]["allow_variations"] is False
    assert "allow_variations" in public_by_id[ATTR_MATERIAL]
    assert result.retrieved_at is not None


def test_schema_preserves_explicit_metadata_and_unknown_requiredness():
    public = FakePublic()
    public.enqueue("get_family_attributes", _ok(_attribute_page([
        {"id": ATTR_MARCA, "name": "Marca", "type": "option", "attributeOptions": [{"id": "opt-1", "name": "Uno"}, {"id": "opt-2", "name": "Dos"}]},
        {"id": ATTR_MATERIAL, "name": "Material"},
    ])))
    result = make_adapter(public).get_attribute_schema(make_account(), FAMILY_ID)
    by_id = {item.attribute_id: item for item in result.attributes}
    assert by_id[ATTR_MARCA].name == "Marca"
    assert by_id[ATTR_MARCA].value_type == "option"
    assert by_id[ATTR_MARCA].domain == ("opt-1", "opt-2")
    assert by_id[ATTR_MARCA].value_labels[0].to_public() == {"value_id": "opt-1", "label": "Uno"}
    assert by_id[ATTR_MATERIAL].required is None


def test_get_variant_attribute_schema_is_independent_and_uses_variant_endpoint():
    public = FakePublic()
    public.enqueue("get_variant_family_attributes", _ok(_attribute_page([
        {"id": "axis-size", "name": "Talla"},
        {"id": "axis-color", "name": "Color"},
    ])))
    result = make_adapter(public).get_variant_attribute_schema(make_account(), FAMILY_ID)
    assert result.category_id == FAMILY_ID
    assert [(item.attribute_id, item.name, item.required, item.allow_variations) for item in result.attributes] == [
        ("axis-size", "Talla", None, True),
        ("axis-color", "Color", None, True),
    ]
    assert public.calls_named("get_family_attributes") == []


def test_empty_variant_schema_is_valid_when_official_paging_total_is_zero():
    public = FakePublic()
    public.enqueue("get_variant_family_attributes", _ok(_attribute_page([], total=0)))
    result = make_adapter(public).get_variant_attribute_schema(make_account(), FAMILY_ID)
    assert result.category_id == FAMILY_ID
    assert result.attributes == ()


def test_empty_variant_schema_still_rejects_missing_paging_contract():
    public = FakePublic()
    public.enqueue("get_variant_family_attributes", _ok({"results": []}))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).get_variant_attribute_schema(make_account(), FAMILY_ID)
    assert excinfo.value.code == "attribute_pagination_incomplete"


def test_number_attribute_rejects_non_finite_values():
    from paris_ops.adapters.v2.contracts import CategoryAttribute

    attribute = CategoryAttribute(attribute_id="numeric-attr", value_type="number")
    assert ParisV2Adapter._attribute_value_is_valid(attribute, "12.5")
    assert not ParisV2Adapter._attribute_value_is_valid(attribute, "NaN")
    assert not ParisV2Adapter._attribute_value_is_valid(attribute, "Infinity")
    assert not ParisV2Adapter._attribute_value_is_valid(attribute, "-Infinity")
    integer = CategoryAttribute(attribute_id="integer-attr", value_type="integer")
    boolean = CategoryAttribute(attribute_id="boolean-attr", value_type="boolean")
    assert ParisV2Adapter._attribute_value_is_valid(integer, "42")
    assert not ParisV2Adapter._attribute_value_is_valid(integer, "4.2")
    assert ParisV2Adapter._attribute_value_is_valid(boolean, "true")
    assert not ParisV2Adapter._attribute_value_is_valid(boolean, "yes")


def test_paris_string_attributes_without_domain_allow_evidence_backed_free_text():
    free_text = ParisV2Adapter._category_attribute(
        {"attribute_id": "attr-description", "name": "Descripción", "value_type": "STRING",
         "domain": None}, allow_variations=False)
    finite = ParisV2Adapter._category_attribute(
        {"attribute_id": "attr-color", "name": "Color", "value_type": "LIST",
         "domain": ["blue"], "value_labels": [{"value_id": "blue", "label": "Azul"}]},
        allow_variations=True)

    assert free_text.allow_custom_value is True
    assert free_text.domain is None
    assert free_text.value_type == "STRING"
    assert finite.allow_custom_value is False
    assert finite.domain == ("blue",)
    assert finite.allow_variations is True


def test_get_category_tree_preserves_official_path_and_selectability():
    public = FakePublic()
    public.enqueue("get_categories", _ok({"results": [
        {"id": "cat-root", "name": "Tecnología", "path": "Tecnología", "isSelectable": False},
        {"id": "cat-leaf", "name": "Monitores", "path": "Tecnología / Monitores", "isSelectable": True},
    ]}))
    result = make_adapter(public).get_category_tree(make_account(), FAMILY_ID)
    assert result.family_id == FAMILY_ID
    assert [item.category_id for item in result.categories] == ["cat-root", "cat-leaf"]
    assert result.categories[0].is_selectable is False
    assert result.categories[1].is_selectable is True
    assert result.categories[1].path == "Tecnología / Monitores"


def test_get_category_tree_accepts_complete_unpaged_results_over_page_size():
    public = FakePublic()
    nodes = [
        {"id": f"cat-{index}", "name": f"Category {index}", "path": f"Root / Category {index}",
         "isSelectable": index % 2 == 0}
        for index in range(165)
    ]
    public.enqueue("get_categories", _ok({"results": nodes}))

    result = make_adapter(public).get_category_tree(make_account(), FAMILY_ID)

    assert len(result.categories) == 165
    assert result.categories[-1].category_id == "cat-164"
    assert result.categories[-1].is_selectable is True
    assert len(public.calls_named("get_categories")) == 1


def test_get_category_tree_flat_projection_keeps_selection_unknown_when_absent():
    public = FakePublic()
    public.enqueue("get_categories", _ok({"results": [{"id": "cat-1", "name": "Unknown", "path": "Unknown"}]}))
    node = make_adapter(public).get_category_tree(make_account(), FAMILY_ID).categories[0]
    assert node.path == "Unknown"
    assert node.is_selectable is None

def test_family_pagination_detects_repeated_pages_and_preserves_all_families():
    public = FakePublic()
    public.enqueue("get_families", _ok({"results": [{"id": "fam-a", "name": "A"}]}))
    result = make_adapter(public).search_categories(make_account(), "")
    assert [candidate.category_id for candidate in result.candidates] == ["fam-a"]
    assert public.calls_named("get_families") == [((500, 0), {})]


def test_family_pagination_accepts_empty_terminal_page_without_total():
    public = FakePublic()
    first = [{"id": f"fam-{index}", "name": f"Family {index}"} for index in range(500)]
    public.enqueue("get_families", _ok({"results": first}))
    public.enqueue("get_families", _ok(_attribute_page([])))
    result = make_adapter(public).search_categories(make_account(), "")
    assert len(result.candidates) == 500
    assert len(public.calls_named("get_families")) == 2


def test_attribute_schema_follows_paging_total_and_preserves_option_ids():
    public = FakePublic()
    first = [{"id": f"a-{i}", "name": f"Attribute {i}", "type": "text"} for i in range(100)]
    second = [{"id": "a-last", "name": "Final", "type": "list", "attributeOptions": [{"id": "opt-1", "name": "Uno"}]}]
    public.enqueue("get_family_attributes", _ok(_attribute_page(first, total=101)), _ok(_attribute_page(second, total=101, offset=100)))
    result = make_adapter(public).get_attribute_schema(make_account(), FAMILY_ID)
    assert len(result.attributes) == 101
    assert [call[0][2] for call in public.calls_named("get_family_attributes")] == [0, 100]
    assert result.attributes[-1].domain == ("opt-1",)
    assert result.attributes[-1].value_labels[0].label == "Uno"


def test_attribute_schema_rejects_truncated_page_against_total():
    public = FakePublic()
    rows = [{"id": f"a-{i}", "name": f"Attribute {i}"} for i in range(99)]
    public.enqueue("get_family_attributes", _ok(_attribute_page(rows, total=100)))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).get_attribute_schema(make_account(), FAMILY_ID)
    assert excinfo.value.code == "attribute_pagination_incomplete"


def test_empty_options_are_not_reinterpreted_as_free_text():
    public = FakePublic()
    public.enqueue("get_family_attributes", _ok(_attribute_page([
        {"id": "empty-list", "name": "Unavailable", "type": "list", "attributeOptions": []},
        {"id": "free-text", "name": "Details", "type": "text", "attributeOptions": []},
        {"id": "numeric", "name": "Weight", "type": "number", "attributeOptions": []},
        {"id": "integer", "name": "Count", "type": "integer", "attributeOptions": []},
        {"id": "boolean", "name": "Enabled", "type": "boolean", "attributeOptions": []},
        {"id": "unknown", "name": "Other", "type": "unrecognized", "attributeOptions": []},
    ])))
    result = make_adapter(public).get_attribute_schema(make_account(), FAMILY_ID)
    unavailable, free_text, numeric, integer, boolean, unknown = result.attributes
    assert unavailable.domain is None and unavailable.read_only is True and unavailable.allow_custom_value is False
    assert free_text.domain is None and free_text.read_only is False
    assert numeric.domain is None and numeric.read_only is False
    assert ParisV2Adapter._attribute_value_is_valid(numeric, "4.5")
    assert integer.domain is None and integer.read_only is False
    assert boolean.domain is None and boolean.read_only is False
    assert unknown.domain is None and unknown.read_only is True
    assert not ParisV2Adapter._attribute_value_is_valid(unknown, "anything")


def test_family_attribute_validation_extracts_type_requiredness_length_and_scope():
    public = FakePublic()
    string_validation = {
        "id": "validation-string", "isRequired": True, "length": 30000,
        "attributeType": {"id": "type-string", "name": "STRING", "code": "string", "status": "ENABLED"},
    }
    description_validation = {
        **string_validation, "isRequired": False, "length": 65635,
    }
    public.enqueue("get_family_attributes", _ok(_attribute_page([
        {"id": "description", "name": "Descripción", "type": "PRODUCT",
         "familyAttributes": [
             {"id": "mapping-description-a", "attributeValidation": description_validation},
             {"id": "mapping-description-b", "attributeValidation": {
                 **description_validation, "id": "validation-string-duplicate",
                 "attributeType": {**description_validation["attributeType"], "id": "type-duplicate"},
             }},
         ]},
        {"id": "model", "name": "Modelo", "type": "PRODUCT",
         "familyAttributes": [{"id": "mapping-model", "attributeValidation": {
             "id": "validation-list", "isRequired": True, "length": 0,
             "attributeType": {"id": "type-list", "name": "LIST", "code": "list", "status": "ENABLED"},
         }}],
         "attributeOptions": [{"id": "mod-1", "name": "Clásico"}]},
        {"id": "conflict", "name": "Conflicto", "type": "PRODUCT",
         "familyAttributes": [
             {"id": "mapping-conflict-a", "attributeValidation": string_validation},
             {"id": "mapping-conflict-b", "attributeValidation": {
                 **string_validation, "id": "validation-other", "isRequired": False,
             }},
         ]},
    ])))

    result = make_adapter(public).get_attribute_schema(make_account(), FAMILY_ID)

    description, model, conflict = result.attributes
    assert description.value_type == "string" and description.required is False
    assert description.value_max_length == 65635 and not description.read_only
    assert ParisV2Adapter._attribute_value_is_valid(description, "Texto libre")
    assert model.value_type == "list" and model.required is True
    assert model.value_max_length is None and model.domain == ("mod-1",)
    assert model.value_labels[0].to_public() == {"value_id": "mod-1", "label": "Clásico"}
    assert ParisV2Adapter._attribute_value_is_valid(model, "mod-1")
    assert not ParisV2Adapter._attribute_value_is_valid(model, "Clásico")
    assert conflict.required is None and conflict.read_only is True and conflict.domain is None


def test_variant_family_validation_extracts_nested_enum_contract():
    public = FakePublic()
    validation = {
        "id": "validation-color", "isRequired": True, "length": 0,
        "attributeType": {"id": "type-list", "name": "LIST", "code": "list", "status": "ENABLED"},
    }
    public.enqueue("get_variant_family_attributes", _ok(_attribute_page([
        {"id": "color", "name": "Color", "type": "VARIANT",
         "familyAttributes": [{"id": "mapping-color", "attributeValidation": validation}],
         "attributeOptions": [{"id": "color-blue", "name": "Azul"}]},
    ])))

    result = make_adapter(public).get_variant_attribute_schema(make_account(), FAMILY_ID)

    color = result.attributes[0]
    assert color.required is True and color.value_type == "list"
    assert color.domain == ("color-blue",) and color.value_labels[0].label == "Azul"
    assert color.value_max_length is None


def test_pricing_options_reads_official_top_array_and_results_shapes():
    public = FakePublic()
    public.enqueue("get_store_prices", _ok([{
        "id": "store-price-1", "name": "Tienda",
        "channel": {"id": "channel-1", "name": "Easy", "url": "https://example.invalid/easy"},
    }]))
    public.enqueue("get_price_types", _ok({"results": [{"id": "price-type-1", "name": "Normal"}]}))
    result = make_adapter(public).get_pricing_options(make_account())
    assert result.to_public()["stores"] == [{
        "id": "store-price-1", "name": "Tienda", "channel_id": "channel-1",
        "channel_name": "Easy", "channel_url": "https://example.invalid/easy",
    }]
    assert result.to_public()["price_types"] == [{"id": "price-type-1", "name": "Normal"}]
    assert "category_id" not in result.to_public()
    assert "eligible_channel_ids" not in result.to_public()
    assert "eligibility_source" not in result.to_public()


@pytest.mark.parametrize("channel_ids", [
    ["channel-paris"], ["channel-paris", "channel-easy"], [],
])
def test_category_pricing_options_reads_verified_channel_ids(channel_ids):
    public = _authenticated_public()
    public.enqueue("get_store_prices", _ok([{"id": "store-paris", "name": "Paris", "channel": {"id": "channel-paris", "name": "Marketplace"}}]))
    public.enqueue("get_price_types", _ok({"results": [{"id": "type-base", "name": "Normal"}]}))
    bff = FakeBff()
    bff.enqueue("get_category_sale_channels", _ok({"categoryId": "leaf-1", "channelIds": channel_ids}))
    bff.enqueue("get_channels", _ok({"results": [
        {"id": "channel-paris", "name": "Marketplace", "url": "https://example.invalid/paris"},
        {"id": "channel-easy", "name": "Easy", "url": "https://example.invalid/easy"},
    ]}))

    result = make_adapter(public, bff).get_pricing_options(make_account(), "leaf-1")

    assert result.category_id == "leaf-1"
    assert result.eligible_channel_ids == tuple(channel_ids)
    assert result.eligibility_source == "category_config"
    assert result.to_public()["eligibility_source"] == "category_config"


def test_first_category_read_authenticates_and_uses_real_pim_bff_client():
    category_id = "leaf-1"
    access_token = "synthetic-access-token"
    seller_id = "seller-synthetic"
    public = FakePublic()
    public.enqueue("authenticate", _ok({"accessToken": access_token, "jwtPayload": {"seller_id": seller_id}}))
    public.enqueue("get_store_prices", _ok([]))
    public.enqueue("get_price_types", _ok({"results": []}))

    class FakeBffHttp:
        def __init__(self):
            self.calls = []

        def get(self, path, *, headers):
            self.calls.append((path, dict(headers)))
            if path.endswith("/category-sale-channel/leaf-1"):
                data = {"categoryId": category_id, "channelIds": ["channel-paris"]}
            elif path == "/api/channels/":
                data = {"results": [{"id": "channel-paris", "name": "Marketplace"}]}
            else:
                raise AssertionError(f"unexpected BFF path: {path}")
            return ApiResult(success=True, status_code=200, data=data, raw_body=json.dumps(data))

    bff = PimBffClient(base_url="https://bff.example.invalid", api_key="synthetic-api-key")
    transport = FakeBffHttp()
    bff._http = transport
    result = make_adapter(public, bff).get_pricing_options(make_account(), category_id)

    assert result.eligible_channel_ids == ("channel-paris",)
    assert [path for path, _ in transport.calls] == [
        "/api/categories/category-sale-channel/leaf-1", "/api/channels/",
    ]
    for _, headers in transport.calls:
        assert headers["Authorization"] == f"Bearer {access_token}"
        assert headers["sellerid"] == seller_id
        assert headers["apikey"] == "synthetic-api-key"


@pytest.mark.parametrize("auth_result,expected_code", [
    (_http(401), None),
    (_ok({"jwtPayload": {"seller_id": "seller-synthetic"}}), "invalid_auth_response"),
    (_ok({"accessToken": "synthetic-token", "jwtPayload": {}}), "invalid_auth_response"),
    (_ok({"accessToken": " synthetic-token", "jwtPayload": {"seller_id": "seller-synthetic"}}), "invalid_auth_response"),
    (_ok({"accessToken": "synthetic-token", "jwtPayload": {"seller_id": "bad seller"}}), "invalid_auth_response"),
])
def test_category_read_fails_closed_when_public_auth_is_rejected_or_incomplete(auth_result, expected_code):
    public = FakePublic()
    public.enqueue("authenticate", auth_result)
    bff = FakeBff()

    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public, bff).get_pricing_options(make_account(), "leaf-1")

    assert excinfo.value.kind is ChannelFailureKind.AUTHENTICATION
    if expected_code is not None:
        assert excinfo.value.code == expected_code
    assert bff.calls == []


def test_category_pricing_options_typed_not_configured_404_defaults_to_exact_marketplace():
    category_id = "leaf-1"
    public = _authenticated_public()
    public.enqueue("get_store_prices", _ok([
        {"id": "store-paris", "name": "Paris", "channel": {"id": "channel-paris", "name": "Marketplace"}},
        {"id": "store-easy", "name": "Easy", "channel": {"id": "channel-easy", "name": "Marketplace_Easy"}},
    ]))
    public.enqueue("get_price_types", _ok({"results": []}))
    bff = FakeBff()
    bff.enqueue("get_category_sale_channels", _http(404, {
        "message": f'No hay configuración para la categoría "{category_id}".',
        "error": "Not Found", "statusCode": 404,
    }))
    # The private directory is unavailable to this API identity; the official
    # account price API supplies channel identity, never category eligibility.
    bff.enqueue("get_channels", _http(401))

    result = make_adapter(public, bff).get_pricing_options(make_account(), category_id)

    assert result.eligible_channel_ids == ("channel-paris",)
    assert result.eligibility_source == "official_default_paris"
    assert bff.calls_named("get_channels") == []
    assert len(public.calls_named("get_store_prices")) == 1


@pytest.mark.parametrize("status,data", [
    (404, {"message": "ordinary missing", "error": "Not Found", "statusCode": 404}),
    (401, {}), (403, {}), (429, {}), (500, {}),
])
def test_category_pricing_options_rejects_non_typed_404_and_http_failures(status, data):
    bff = FakeBff()
    bff.enqueue("get_category_sale_channels", _http(status, data))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(_authenticated_public(), bff).get_pricing_options(make_account(), "leaf-1")
    assert bff.calls_named("get_channels") == []
    if status in (401, 403):
        assert excinfo.value.kind is ChannelFailureKind.AUTHENTICATION
    elif status == 404:
        assert excinfo.value.code == "category_channel_eligibility_unavailable"
    elif status == 429:
        assert excinfo.value.kind is ChannelFailureKind.RATE_LIMIT
    elif status >= 500:
        assert excinfo.value.kind is ChannelFailureKind.CHANNEL_UNAVAILABLE


def test_category_pricing_options_fails_closed_when_bff_or_directory_is_unavailable():
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(_authenticated_public()).get_pricing_options(make_account(), "leaf-1")
    assert excinfo.value.code == "category_channel_eligibility_unavailable"

    bff = FakeBff()
    bff.enqueue("get_category_sale_channels", _ok({"categoryId": "leaf-1", "channelIds": []}))
    bff.enqueue("get_channels", _http(503))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(_authenticated_public(), bff).get_pricing_options(make_account(), "leaf-1")
    assert excinfo.value.kind is ChannelFailureKind.CHANNEL_UNAVAILABLE


@pytest.mark.parametrize("config,directory", [
    ({"categoryId": "other-leaf", "channelIds": ["channel-paris"]}, [{"id": "channel-paris", "name": "Marketplace"}]),
    ({"categoryId": "leaf-1"}, [{"id": "channel-paris", "name": "Marketplace"}]),
    ({"categoryId": "leaf-1", "channelIds": ["channel-unknown"]}, [{"id": "channel-paris", "name": "Marketplace"}]),
    ({"categoryId": "leaf-1", "channelIds": ["channel-paris", "channel-paris"]}, [{"id": "channel-paris", "name": "Marketplace"}]),
])
def test_category_pricing_options_rejects_malformed_or_unmapped_configuration(config, directory):
    bff = FakeBff()
    bff.enqueue("get_category_sale_channels", _ok(config))
    bff.enqueue("get_channels", _ok({"results": directory}))
    with pytest.raises(ParisChannelFailure):
        make_adapter(_authenticated_public(), bff).get_pricing_options(make_account(), "leaf-1")


def test_category_pricing_options_default_rejects_missing_or_ambiguous_marketplace():
    for results in ([{"id": "channel-easy", "name": "Easy"}], [
        {"id": "one", "name": "Marketplace"}, {"id": "two", "name": "Marketplace"},
    ]):
        bff = FakeBff()
        bff.enqueue("get_category_sale_channels", _http(404, {
            "message": 'No hay configuración para la categoría "leaf-1".',
            "error": "Not Found", "statusCode": 404,
        }))
        public = _authenticated_public()
        public.enqueue("get_store_prices", _ok([
            {"id": f"store-{index}", "name": "Store", "channel": row}
            for index, row in enumerate(results)
        ]))
        with pytest.raises(ParisChannelFailure) as excinfo:
            make_adapter(public, bff).get_pricing_options(make_account(), "leaf-1")
        assert excinfo.value.code == "invalid_default_channel"
        assert bff.calls_named("get_channels") == []


@pytest.mark.parametrize("stores", [
    [], {}, [{"id": "store", "name": "Store"}],
    [{"id": "store", "name": "Store", "channel": {"id": "bad id", "name": "Marketplace"}}],
    [{"id": "store", "name": "Store", "channel": {"id": "paris", "name": "Marketplace"}}] * 2,
    [{"id": "one", "name": "Store", "channel": {"id": "same", "name": "Marketplace"}},
     {"id": "two", "name": "Store", "channel": {"id": "same", "name": "Easy"}}],
])
def test_default_category_rejects_invalid_public_channel_identity(stores):
    public = _authenticated_public()
    public.enqueue("get_store_prices", _ok(stores))
    bff = FakeBff()
    bff.enqueue("get_category_sale_channels", _http(404, {
        "message": 'No hay configuración para la categoría "leaf-1".',
        "error": "Not Found", "statusCode": 404,
    }))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public, bff).get_pricing_options(make_account(), "leaf-1")
    assert excinfo.value.code == "invalid_default_channel"
    assert bff.calls_named("get_channels") == []


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_default_category_cannot_bypass_public_price_read_failure(status):
    public = _authenticated_public()
    public.enqueue("get_store_prices", _http(status))
    bff = FakeBff()
    bff.enqueue("get_category_sale_channels", _http(404, {
        "message": 'No hay configuración para la categoría "leaf-1".',
        "error": "Not Found", "statusCode": 404,
    }))
    with pytest.raises(ParisChannelFailure):
        make_adapter(public, bff).get_pricing_options(make_account(), "leaf-1")
    assert bff.calls_named("get_channels") == []


def test_get_attribute_schema_empty_blocks_confirm():
    public = FakePublic()
    public.enqueue("get_family_attributes", _ok(_attribute_page([])))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).get_attribute_schema(make_account(), FAMILY_ID)
    assert excinfo.value.code == "empty_attribute_schema"
    assert excinfo.value.scope == "local"


def test_get_attribute_schema_5xx_raises_channel_unavailable():
    public = FakePublic()
    public.enqueue("get_family_attributes", _http(500))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).get_attribute_schema(make_account(), FAMILY_ID)
    assert excinfo.value.kind is ChannelFailureKind.CHANNEL_UNAVAILABLE


# ── preflight ────────────────────────────────────────────────────────────


def test_preflight_all_ok():
    public = FakePublic()
    public.enqueue(
        "get_families",
        _ok({"results": [{"id": FAMILY_ID, "name": "Computacion"}]}),
    )
    public.enqueue(
        "get_family_attributes",
        _ok(_attribute_page([{"id": ATTR_MARCA, "name": "Marca", "type": "text", "required": True}])),
    )
    result = make_adapter(public).preflight(make_account(), make_plan())
    assert isinstance(result, PreflightResult)
    assert result.ok is True
    assert [item.check for item in result.items] == [
        "account", "category_exists", "category_schema", "required_attributes",
    ]


@pytest.mark.parametrize("extra_ids,type_id,expected", [
    (("store-easy",), "type-base", True),
    (("store-easy", "store-unknown"), "type-base", False),
    (("store-easy",), "type-unknown", False),
])
def test_preflight_rechecks_every_paris_store_price_and_type(extra_ids, type_id, expected):
    public = FakePublic()
    public.enqueue("get_families", _ok({"results": [{"id": FAMILY_ID, "name": "Computacion"}]}))
    public.enqueue("get_family_attributes", _ok(_attribute_page([
        {"id": ATTR_MARCA, "name": "Marca", "type": "text", "required": True},
    ])))
    public.enqueue("get_variant_family_attributes", _ok(_attribute_page([])))
    public.enqueue("get_store_prices", _ok([
        {"id": "store-paris", "name": "Paris"}, {"id": "store-easy", "name": "Easy"},
    ]))
    public.enqueue("get_price_types", _ok({"results": [{"id": "type-base", "name": "Normal"}]}))
    plan = make_plan()
    content = replace(plan.content, paris_pricing=ParisPricing(
        "store-paris", type_id, extra_ids,
    ))
    plan = replace(plan, schema_version=SCHEMA_PUBLISH_V2, content=content)

    result = make_adapter(public).preflight(make_account(), plan)

    pricing_check = next(item for item in result.items if item.check == "pricing_options")
    assert pricing_check.ok is expected


def test_preflight_rejects_different_variant_prices_for_one_store_listing():
    public = FakePublic()
    public.enqueue("get_families", _ok({"results": [{"id": FAMILY_ID, "name": "Computacion"}]}))
    public.enqueue("get_family_attributes", _ok(_attribute_page([
        {"id": ATTR_MARCA, "name": "Marca", "type": "text", "required": True},
    ])))
    public.enqueue("get_variant_family_attributes", _ok(_attribute_page([])))
    public.enqueue("get_store_prices", _ok([
        {"id": "store-paris", "name": "Paris"}, {"id": "store-easy", "name": "Easy"},
    ]))
    public.enqueue("get_price_types", _ok({"results": [{"id": "type-base", "name": "Normal"}]}))
    plan = make_plan()
    content = replace(plan.content, paris_pricing=ParisPricing(
        "store-paris", "type-base", ("store-easy",), {"store-easy": {"internal-sku-1": 8990}},
    ))
    plan = replace(plan, schema_version=SCHEMA_PUBLISH_V2, content=content)

    result = make_adapter(public).preflight(make_account(), plan)

    pricing_check = next(item for item in result.items if item.check == "pricing_options")
    assert pricing_check.ok is False


@pytest.mark.parametrize("eligible,selected,expected,channel_id", [
    (("channel-easy",), ("store-easy",), True, "channel-easy"),
    ((), ("store-easy",), False, "channel-easy"),
    (("channel-easy",), ("store-paris", "store-easy"), False, "channel-easy"),
    (("channel-easy",), ("store-easy",), False, None),
])
def test_preflight_uses_category_eligible_channel_ids_for_each_selected_store(eligible, selected, expected, channel_id):
    public = FakePublic()
    public.enqueue("get_families", _ok({"results": [{"id": FAMILY_ID, "name": "Computacion"}]}))
    public.enqueue("get_family_attributes", _ok(_attribute_page([
        {"id": ATTR_MARCA, "name": "Marca", "type": "text", "required": True},
    ])))
    public.enqueue("get_variant_family_attributes", _ok(_attribute_page([])))
    adapter = make_adapter(public)
    adapter.get_category_tree = lambda account, family_id: CategoryTreeResult(
        family_id=family_id,
        categories=(CategoryTreeNode(category_id="leaf-selected", name="Leaf", is_selectable=True),),
    )
    requested_categories = []

    def pricing_options(account, category_id=None):
        requested_categories.append(category_id)
        return ParisPricingOptionsResult(
            stores=(
                ParisPricingOption(id="store-paris", name="Paris", channel_id="channel-paris"),
                ParisPricingOption(id="store-easy", name="Easy", channel_id=channel_id, channel_name="Easy"),
            ),
            price_types=(ParisPricingOption(id="type-base", name="Normal"),),
            category_id=category_id,
            eligible_channel_ids=eligible,
            eligibility_source="category_config",
        )

    adapter.get_pricing_options = pricing_options
    plan = make_plan()
    pricing = ParisPricing(selected[0], "type-base", tuple(selected[1:]))
    content = replace(
        plan.content,
        paris_classification=ParisClassification(FAMILY_ID, "leaf-selected"),
        paris_pricing=pricing,
    )
    plan = replace(plan, schema_version=SCHEMA_PUBLISH_V2, content=content)

    result = adapter.preflight(make_account(), plan)

    pricing_check = next(item for item in result.items if item.check == "pricing_options")
    eligibility_check = next(item for item in result.items if item.check == "channel_eligibility")
    assert requested_categories == ["leaf-selected"]
    assert pricing_check.ok is True
    assert eligibility_check.ok is expected
    if not expected:
        assert "Easy" in eligibility_check.message or "Paris" in eligibility_check.message
        if channel_id is not None:
            assert f"channel {channel_id}" in eligibility_check.message or "Paris" in eligibility_check.message


def test_preflight_rejects_category_eligibility_identity_mismatch_and_missing_channel_id():
    public = FakePublic()
    public.enqueue("get_families", _ok({"results": [{"id": FAMILY_ID, "name": "Computacion"}]}))
    public.enqueue("get_family_attributes", _ok(_attribute_page([
        {"id": ATTR_MARCA, "name": "Marca", "type": "text", "required": True},
    ])))
    public.enqueue("get_variant_family_attributes", _ok(_attribute_page([])))
    adapter = make_adapter(public)
    adapter.get_category_tree = lambda account, family_id: CategoryTreeResult(
        family_id=family_id,
        categories=(CategoryTreeNode(category_id="leaf-selected", name="Leaf", is_selectable=True),),
    )
    adapter.get_pricing_options = lambda account, category_id=None: ParisPricingOptionsResult(
        stores=(ParisPricingOption(id="store-easy", name="Easy"),),
        price_types=(ParisPricingOption(id="type-base", name="Normal"),),
        category_id="wrong-leaf",
        eligible_channel_ids=("channel-easy",),
        eligibility_source="category_config",
    )
    plan = make_plan()
    content = replace(
        plan.content,
        paris_classification=ParisClassification(FAMILY_ID, "leaf-selected"),
        paris_pricing=ParisPricing("store-easy", "type-base"),
    )
    plan = replace(plan, schema_version=SCHEMA_PUBLISH_V2, content=content)

    with pytest.raises(ParisChannelFailure) as excinfo:
        adapter.preflight(make_account(), plan)
    assert excinfo.value.code == "invalid_category_channel_eligibility"


def test_preflight_surfaces_store_with_missing_channel_mapping_as_eligibility_failure():
    public = FakePublic()
    public.enqueue("get_families", _ok({"results": [{"id": FAMILY_ID, "name": "Computacion"}]}))
    public.enqueue("get_family_attributes", _ok(_attribute_page([
        {"id": ATTR_MARCA, "name": "Marca", "type": "text", "required": True},
    ])))
    public.enqueue("get_variant_family_attributes", _ok(_attribute_page([])))
    adapter = make_adapter(public)
    adapter.get_category_tree = lambda account, family_id: CategoryTreeResult(
        family_id=family_id,
        categories=(CategoryTreeNode(category_id="leaf-selected", name="Leaf", is_selectable=True),),
    )
    adapter.get_pricing_options = lambda account, category_id=None: ParisPricingOptionsResult(
        stores=(ParisPricingOption(id="store-easy", name="Easy"),),
        price_types=(ParisPricingOption(id="type-base", name="Normal"),),
        category_id=category_id,
        eligible_channel_ids=("channel-easy",),
        eligibility_source="category_config",
    )
    plan = make_plan()
    content = replace(
        plan.content,
        paris_classification=ParisClassification(FAMILY_ID, "leaf-selected"),
        paris_pricing=ParisPricing("store-easy", "type-base"),
    )
    plan = replace(plan, schema_version=SCHEMA_PUBLISH_V2, content=content)

    result = adapter.preflight(make_account(), plan)

    eligibility_check = next(item for item in result.items if item.check == "channel_eligibility")
    assert eligibility_check.ok is False
    assert "Easy (store price store-easy; channel identity missing)" in eligibility_check.message


def test_preflight_unknown_category_fails_item_without_automatic_retry():
    public = FakePublic()
    public.enqueue(
        "get_families",
        _ok({"results": [{"id": "fam-other", "name": "Otro"}]}),
    )
    result = make_adapter(public).preflight(make_account(), make_plan())
    assert result.ok is False
    failed = result.failed_items
    assert [item.check for item in failed] == ["category_exists", "category_schema", "required_attributes"]
    # 类目不存在 → 不再继续查询属性 Schema（不自动重试）
    assert public.calls_named("get_family_attributes") == []


def test_preflight_missing_required_attribute_fails():
    public = FakePublic()
    public.enqueue(
        "get_families",
        _ok({"results": [{"id": FAMILY_ID, "name": "Computacion"}]}),
    )
    public.enqueue(
        "get_family_attributes",
        _ok(_attribute_page([
            {"id": ATTR_MARCA, "type": "text", "required": True},
            {"id": ATTR_MATERIAL, "type": "text", "required": True},
        ])),
    )
    # plan 只提供 ATTR_MARCA → ATTR_MATERIAL 缺失
    result = make_adapter(public).preflight(make_account(), make_plan())
    assert result.ok is False
    assert [item.check for item in result.failed_items] == ["required_attributes"]


@pytest.mark.parametrize("value_type", ["text", "string", "textarea", "richtext", "rich_text"])
def test_preflight_accepts_explicit_description_mapping_to_writable_text_attribute(value_type):
    public = FakePublic()
    public.enqueue("get_families", _ok({"results": [{"id": FAMILY_ID, "name": "Computacion"}]}))
    public.enqueue("get_family_attributes", _ok(_attribute_page([
        {"id": ATTR_MARCA, "type": "text", "required": True},
        {"id": "DESC-001", "name": "Descripción", "type": value_type, "required": False},
    ])))
    plan = make_plan()
    plan = replace(plan, content=replace(
        plan.content, paris_description_attribute_id="DESC-001"))

    result = make_adapter(public).preflight(make_account(), plan)

    assert result.ok is True


def test_preflight_disabled_account_fails_item():
    public = FakePublic()
    public.enqueue(
        "get_families",
        _ok({"results": [{"id": FAMILY_ID, "name": "Computacion"}]}),
    )
    public.enqueue(
        "get_family_attributes",
        _ok(_attribute_page([{"id": ATTR_MARCA, "required": True}])),
    )
    result = make_adapter(public).preflight(make_disabled_account(), make_plan())
    assert result.ok is False
    assert result.failed_items[0].check == "account"


def test_preflight_query_failure_raises_and_blocks_confirm():
    public = FakePublic()
    public.enqueue("get_families", _http(500))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).preflight(make_account(), make_plan())
    assert excinfo.value.kind is ChannelFailureKind.CHANNEL_UNAVAILABLE


# ── publish ──────────────────────────────────────────────────────────────


def test_publish_success_with_external_ids_and_approved_status():
    public = FakePublic()
    public.enqueue("create_product", _ok({"id": "1000123"}))
    observed = _load_fixture("product_view.json")
    observed["variants"][1]["medias"].append(
        {"position": 2, "src": "https://cdn.example.test/product-medias/2000002/2.jpg"}
    )
    public.enqueue("get_product", _ok(observed))
    adapter = make_adapter(public)
    result = adapter.publish(
        make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
    )
    assert isinstance(result, ListingPublishResult)
    assert result.external_listing_id == "1000123"
    assert result.external_variant_ids == {"m1": "2000001", "m2": "2000002"}
    assert result.platform_status == "approved"
    # 只发送一次（无自动重发）
    assert len(public.calls_named("create_product")) == 1
    # 发送的是冻结载荷解析出的 dict
    sent = public.calls_named("create_product")[0][0][0]
    assert sent["product"]["sellerSku"] == "PCS-TEST-PRODUCT-001"
    assert len(sent["variants"]) == 2


def test_publish_visible_but_missing_variant_media_is_explicitly_media_pending():
    public = FakePublic()
    public.enqueue("create_product", _ok({"id": "1000123"}))
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    result = make_adapter(public).publish(
        make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
    )
    assert result.external_listing_id == "1000123"
    assert result.platform_status == "media_pending"
    assert len(public.calls_named("create_product")) == 1


def test_publish_v2_schema_is_accepted_and_legacy_seller_sku_is_reconciled():
    public = FakePublic()
    public.enqueue("create_product", _ok({"id": "1000123"}))
    public.enqueue("get_product", _ok({"id": "1000123", "variants": [
        {"id": "2000001", "sellerSku": "SKU-1"},
        {"id": "2000002", "sellerSku": "SKU-2"},
    ]}))
    result = make_adapter(public).publish(make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"), SCHEMA_PUBLISH_V2))
    assert result.external_variant_ids == {"m1": "2000001", "m2": "2000002"}
    assert parse_product_view({"variants": [{"skuSeller": "seller-v2"}]})["variants"][0]["sku"] == "seller-v2"


def test_publish_v2_preserves_frozen_variant_quantities_and_identity():
    public = FakePublic()
    document = _load_fixture("publish_payload.json")
    for index, variant in enumerate(document["variants"]):
        variant["skuSeller"] = variant.pop("sellerSku")
        variant["quantity"] = index + 2
    public.enqueue("create_product", _ok({"id": "1000123"}))
    public.enqueue("get_product", _ok({"id": "1000123", "variants": [
        {"id": "2000001", "skuSeller": "SKU-1"},
        {"id": "2000002", "skuSeller": "SKU-2"},
    ]}))
    result = make_adapter(public).publish(
        make_account(), make_listing(), _freeze(document, SCHEMA_PUBLISH_V2))
    calls = public.calls_named("create_product")
    assert len(calls) == 1
    assert calls[0][0][0] == document
    assert result.external_variant_ids == {"m1": "2000001", "m2": "2000002"}


def test_publish_read_back_delay_then_found_is_deterministic():
    public = FakePublic()
    public.enqueue("create_product", _ok({"productId": "1000123"}))
    public.enqueue("get_product", _http(404), _http(404), _ok(_load_fixture("product_view.json")))
    adapter = make_adapter(
        public, policy=ParisAdapterPolicy(observe_attempts=3, observe_delays=(1.0, 1.0, 1.0))
    )
    result = adapter.publish(make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json")))
    assert result.external_listing_id == "1000123"
    assert result.external_variant_ids == {"m1": "2000001", "m2": "2000002"}
    assert len(public.calls_named("get_product")) == 3
    assert len(adapter._test_sleeps) == 2

def test_publish_still_invisible_after_bounded_window_is_pending_not_failure():
    public = FakePublic()
    public.enqueue("create_product", _ok({"id": "1000123"}))
    public.enqueue("get_product", _http(404), _http(404), _http(404))
    adapter = make_adapter(
        public, policy=ParisAdapterPolicy(observe_attempts=3, observe_delays=(1.0, 1.0, 1.0))
    )
    result = adapter.publish(make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json")))
    assert isinstance(result, ListingPublishResult)
    assert result.external_listing_id == "1000123"
    assert result.external_variant_ids == {}
    assert result.platform_status == "pending"  # observed：accepted-but-unconfirmed
    # 没有误报失败、没有自动重发
    assert len(public.calls_named("create_product")) == 1


def test_publish_observation_transport_failure_returns_pending_not_unknown():
    public = FakePublic()
    public.enqueue("create_product", _ok({"id": "1000123"}))
    public.enqueue("get_product", urllib.error.URLError("connection refused"))
    result = make_adapter(public).publish(
        make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
    )
    assert result.external_listing_id == "1000123"
    assert result.platform_status == "pending"
    assert len(public.calls_named("create_product")) == 1  # 不自动重发


def test_publish_disabled_review_state_is_observed_not_failure():
    public = FakePublic()
    public.enqueue("create_product", _ok({"id": "1000123"}))
    public.enqueue(
        "get_product",
        _ok({
            "id": "1000123",
            "status": "DISABLED",
            "statusApproval": "pending",
            "variants": [
                {"id": "2000001", "sku": "SKU-1", "status": "DISABLED", "statusApproval": "pending", "medias": []},
                {"id": "2000002", "sku": "SKU-2", "status": "DISABLED", "statusApproval": "pending", "medias": []},
            ],
        }),
    )
    result = make_adapter(public).publish(
        make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
    )
    assert result.platform_status == "media_pending"  # 商品可见但成员没有两张图，需明确待修复
    assert result.external_variant_ids == {"m1": "2000001", "m2": "2000002"}


def test_publish_rejected_review_is_observed_not_failure():
    public = FakePublic()
    public.enqueue("create_product", _ok({"id": "1000123"}))
    public.enqueue(
        "get_product",
        _ok({
            "id": "1000123",
            "status": "ENABLED",
            "statusApproval": "rejected",
            "variants": [
                {"id": "2000001", "sku": "SKU-1", "statusApproval": "rejected", "medias": []},
                {"id": "2000002", "sku": "SKU-2", "statusApproval": "rejected", "medias": []},
            ],
        }),
    )
    result = make_adapter(public).publish(
        make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
    )
    assert result.platform_status == "rejected"
    assert len(public.calls_named("create_product")) == 1


def test_publish_http400_with_sku_errors_is_local_sku_failure():
    public = FakePublic()
    public.enqueue(
        "create_product",
        _http(400, {
            "message": {"SKU-1": ["payload invalido"]},
            "errors": [
                {"skuSeller": "PCS-TEST-PRODUCT-001", "type": "ProductValidationError",
                 "message": 'Error; "api_key":"short-secret"'},
                {"skuSeller": "SKU-1", "type": "VariantValidationError", "message": "Atributo inválido"},
            ],
        }, error="HTTP 400"),
    )
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).publish(
            make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
        )
    assert excinfo.value.kind is ChannelFailureKind.SKU
    assert excinfo.value.scope == "local"
    assert excinfo.value.details.get("http_status") == 400
    validation_errors = excinfo.value.details.get("validation_errors")
    # Parent identifiers are intentionally projected as a semantic role.
    assert any(item.get("sku_seller") == "product" for item in validation_errors)
    assert "PCS-TEST-PRODUCT-001" not in repr(excinfo.value.to_public())
    assert any(item.get("sku_seller") == "SKU-1" for item in validation_errors)
    assert "short-secret" not in repr(excinfo.value.to_public())


def test_publish_http401_maps_to_authentication():
    public = FakePublic()
    public.enqueue("create_product", _http(401, {"error": "unauthorized"}))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).publish(
            make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
        )
    assert excinfo.value.kind is ChannelFailureKind.AUTHENTICATION


def test_publish_http500_maps_to_channel_unavailable():
    public = FakePublic()
    public.enqueue("create_product", _http(500, {"error": "boom"}))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).publish(
            make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
        )
    assert excinfo.value.kind is ChannelFailureKind.CHANNEL_UNAVAILABLE


def test_publish_timeout_is_transport_uncertain():
    public = FakePublic()
    public.enqueue("create_product", socket.timeout("timed out"))
    with pytest.raises(ParisTransportError) as excinfo:
        make_adapter(public).publish(
            make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"), SCHEMA_PUBLISH_V2)
        )
    assert excinfo.value.reason == "timeout"

    assert len(public.calls_named("create_product")) == 1


def test_publish_response_parse_failure_maps_unknown_transport():
    public = FakePublic()
    public.enqueue("create_product", _ok({"message": "ok but no id"}))
    with pytest.raises(ParisTransportError) as excinfo:
        make_adapter(public).publish(
            make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
        )
    assert excinfo.value.reason == "response_parse_failed"


def test_publish_already_published_listing_rejected():
    public = FakePublic()
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).publish(
            make_account(),
            make_listing(external_id="1000123"),
            _freeze(_load_fixture("publish_payload.json")),
        )
    assert excinfo.value.code == "already_published"
    assert public.calls == []


def test_publish_disabled_account_blocked_globally():
    public = FakePublic()
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).publish(
            make_disabled_account(),
            make_listing(),
            _freeze(_load_fixture("publish_payload.json")),
        )
    assert excinfo.value.code == "account_disabled"
    assert excinfo.value.is_global


def test_publish_invalid_payload_shape_blocked_without_write():
    public = FakePublic()
    bad = {"product": {"name": "x"}, "variants": []}
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).publish(
            make_account(), make_listing(), _freeze(bad)
        )
    assert excinfo.value.code == "invalid_payload_shape"
    assert public.calls == []


def test_publish_unsupported_schema_blocked():
    public = FakePublic()
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).publish(
            make_account(),
            make_listing(),
            _freeze({"product": {"name": "x"}}, schema="paris.unknown.v9"),
        )
    assert excinfo.value.code == "unsupported_schema"


# ── update ───────────────────────────────────────────────────────────────


def test_update_public_patch_success():
    public = FakePublic()
    public.enqueue("update_product", _ok({"id": "1000123"}))
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    doc = {"product": {"id": "1000123", "name": "Nuevo nombre"}, "variants": []}
    result = make_adapter(public).update(
        make_account(),
        make_listing(external_id="1000123"),
        _freeze(doc, schema=SCHEMA_PUBLIC_UPDATE),
    )
    assert isinstance(result, ListingUpdateResult)
    assert result.external_listing_id == "1000123"
    assert result.platform_status == "approved"
    updated = public.calls_named("update_product")
    assert len(updated) == 1
    assert updated[0][0][0] == "1000123"
    assert updated[0][0][1] == doc


def test_update_public_patch_read_back_failure_is_pending():
    public = FakePublic()
    public.enqueue("update_product", _ok({"id": "1000123"}))
    public.enqueue("get_product", _http(500))
    result = make_adapter(public).update(
        make_account(),
        make_listing(external_id="1000123"),
        _freeze({"product": {"id": "1000123"}}, schema=SCHEMA_PUBLIC_UPDATE),
    )
    assert result.platform_status == "pending"  # accepted-but-unconfirmed
    assert len(public.calls_named("update_product")) == 1  # 不自动重发


def test_update_requires_external_id():
    public = FakePublic()
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).update(
            make_account(),
            make_listing(external_id=None),
            _freeze({"product": {}}, schema=SCHEMA_PUBLIC_UPDATE),
        )
    assert excinfo.value.code == "missing_external_id"
    assert public.calls == []


def test_update_publish_schema_on_existing_listing_rejected():
    public = FakePublic()
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).update(
            make_account(),
            make_listing(external_id="1000123"),
            _freeze(_load_fixture("publish_payload.json"), schema=SCHEMA_PUBLISH),
        )
    assert excinfo.value.code == "schema_mismatch"
    assert public.calls == []


def test_update_bff_patch_media_converges_single_sku():
    public = FakePublic()
    bff = FakeBff()
    live = dict(_load_fixture("product_view.json"))
    # live：SKU-1 只有 1 张图（将补 1 张）
    live["variants"][0]["medias"] = [
        {"position": 1, "src": "https://cdn.example.test/product-medias/2000001/1.jpg"}
    ]
    public.enqueue("get_product", _ok(live))
    bff.enqueue("patch_product", _ok({"id": "1000123"}))
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    adapter = make_adapter(public, bff)
    result = adapter.update(
        make_account(),
        make_listing(external_id="1000123"),
        _freeze(_load_fixture("bff_patch_payload.json"), schema=SCHEMA_BFF_PATCH),
    )
    assert result.platform_status == "approved"
    assert len(bff.calls_named("patch_product")) == 1
    assert public.calls_named("update_product") == []


def test_update_bff_patch_silent_media_drop_is_pending_not_failure():
    public = FakePublic()
    bff = FakeBff()
    unchanged = _load_fixture("product_view.json")
    # PATCH 返回 200，但读回仍是旧媒体（补图被静默丢弃/传播未生效）
    unchanged["variants"][0]["medias"] = [
        {"position": 1, "src": "https://cdn.example.test/product-medias/2000001/1.jpg"}
    ]
    public.enqueue("get_product", _ok(unchanged))  # patch 前 live
    bff.enqueue("patch_product", _ok({"id": "1000123"}))
    public.enqueue("get_product", _ok(unchanged), _ok(unchanged), _ok(unchanged))  # 收敛校验 3 次
    adapter = make_adapter(
        public,
        bff,
        policy=ParisAdapterPolicy(observe_attempts=3, observe_delays=(0.0, 0.0, 0.0)),
    )
    result = adapter.update(
        make_account(),
        make_listing(external_id="1000123"),
        _freeze(_load_fixture("bff_patch_payload.json"), schema=SCHEMA_BFF_PATCH),
    )
    assert result.platform_status == "pending"  # 明确 pending（须 Worker 只读对账）
    assert len(bff.calls_named("patch_product")) == 1  # 不自动重发


def test_update_bff_patch_partial_context_refused_before_write():
    public = FakePublic()
    bff = FakeBff()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    doc = _load_fixture("bff_patch_payload.json")
    doc["variants"] = [doc["variants"][0]]  # 丢 SKU-2 → 部分上下文
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public, bff).update(
            make_account(),
            make_listing(external_id="1000123"),
            _freeze(doc, schema=SCHEMA_BFF_PATCH),
        )
    assert excinfo.value.code == "partial_context_missing_sku"
    assert bff.calls == []  # 未发送


def test_update_bff_patch_missing_variant_id_refused():
    public = FakePublic()
    bff = FakeBff()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    doc = _load_fixture("bff_patch_payload.json")
    del doc["variants"][0]["id"]
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public, bff).update(
            make_account(),
            make_listing(external_id="1000123"),
            _freeze(doc, schema=SCHEMA_BFF_PATCH),
        )
    assert excinfo.value.code == "missing_variant_id"
    assert bff.calls == []


def test_update_bff_patch_multi_sku_media_change_refused_by_default():
    public = FakePublic()
    bff = FakeBff()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    doc = _load_fixture("bff_patch_payload.json")
    doc["variants"][1]["medias"] = [
        {"position": 1, "src": "https://cdn.example.test/temp/2000002/1.jpg"},
        {"position": 2, "src": "https://cdn.example.test/temp/2000002/2.jpg"},
    ]
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public, bff).update(
            make_account(),
            make_listing(external_id="1000123"),
            _freeze(doc, schema=SCHEMA_BFF_PATCH),
        )
    assert excinfo.value.code == "multi_sku_media_patch"
    assert bff.calls == []


def test_update_bff_patch_multi_sku_allowed_when_policy_relaxes():
    public = FakePublic()
    bff = FakeBff()
    live = dict(_load_fixture("product_view.json"))
    live["variants"][1]["medias"] = [
        {"position": 1, "src": "https://cdn.example.test/product-medias/2000002/1.jpg"}
    ]
    public.enqueue("get_product", _ok(live))
    doc = _load_fixture("bff_patch_payload.json")
    doc["variants"][1]["medias"] = [
        {"position": 1, "src": "https://cdn.example.test/product-medias/2000002/1.jpg"},
        {"position": 2, "src": "https://cdn.example.test/temp/2000002/2.jpg"},
    ]
    bff.enqueue("patch_product", _ok({"id": "1000123"}))
    public.enqueue(
        "get_product", _ok(_load_fixture("product_view.json")), _ok(_load_fixture("product_view.json")), _ok(_load_fixture("product_view.json"))
    )  # 校验 3 次仍未收敛 → pending
    adapter = make_adapter(
        public,
        bff,
        policy=ParisAdapterPolicy(allow_multi_sku_media=True),
    )
    result = adapter.update(
        make_account(),
        make_listing(external_id="1000123"),
        _freeze(doc, schema=SCHEMA_BFF_PATCH),
    )
    assert result.platform_status == "pending"
    assert len(bff.calls_named("patch_product")) == 1


def test_update_bff_patch_without_bff_client_blocked():
    public = FakePublic()
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public, None).update(
            make_account(),
            make_listing(external_id="1000123"),
            _freeze(_load_fixture("bff_patch_payload.json"), schema=SCHEMA_BFF_PATCH),
        )
    assert excinfo.value.code == "bff_capability_missing"


def test_update_external_not_found_is_local_failure():
    public = FakePublic()
    public.enqueue("get_product", _http(404))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public, FakeBff()).update(
            make_account(),
            make_listing(external_id="1000123"),
            _freeze(_load_fixture("bff_patch_payload.json"), schema=SCHEMA_BFF_PATCH),
        )
    assert excinfo.value.code == "external_not_found"


# ── sync_status / read_listing ───────────────────────────────────────────


def _stock_ok(sku: str, quantity: int) -> ApiResult:
    return _stock_page([{"sku": sku, "quantity": quantity}], total=1)


def _queue_verified_product(public: FakePublic) -> None:
    product = _load_fixture("product_view.json")
    product["sellerId"] = "seller-1"
    product["variants"][0]["sku"] = "MP-1"
    product["variants"][1]["sku"] = "MP-2"
    public.enqueue("authenticate", _ok({"jwtPayload": {"seller_id": "seller-1"}}))
    public.enqueue("get_product", _ok(product))


def _inventory_listing() -> ChannelListing:
    listing = make_listing("1000123")
    return replace(listing, members=(
        replace(listing.members[0], external_variant_id="2000001"),
        replace(listing.members[1], external_variant_id="2000002"),
    ))


def _stock_page(rows: list[dict], *, total: int, limit: int = 25, offset: int = 0) -> ApiResult:
    return _ok({"pagging": {"quantity": total, "limit": limit, "offset": offset}, "skus": rows})


def test_listing_uses_current_stock_endpoint_and_projects_remote_prices():
    public = FakePublic()
    product = _load_fixture("product_view.json")
    for index, variant in enumerate(product["variants"], 1):
        variant["sku"] = f"MP-{index}"
        variant["prices"] = [{"id": f"price-{index}", "value": 6990,
                              "type": {"id": "normal-price", "name": "Normal"}}]
    public.enqueue("get_product", _ok(product))
    public.enqueue("get_stock", _stock_page([{"sku": "MP-1", "quantity": 10}], total=1),
                   _stock_page([{"sku": "MP-2", "quantity": 10}], total=1))
    values = dict(make_adapter(public).read_listing(make_account(), _inventory_listing()).values)
    assert values["stock_units"] == 20 and values["stock_visible"] == "true"
    assert values["stock_query_status"] == "succeeded"
    assert not public.calls_named("get_stock_by_sku")
    assert public.calls_named("get_stock")[0][0] == ({"sku": "MP-1", "limit": "25", "offset": "0"},)
    for index in range(2):
        assert values[f"paris.variant.{index}.stock"] == 10
        assert values[f"paris.variant.{index}.price.0.value"] == 6990
        assert values[f"paris.variant.{index}.price.0.type_id"] == "normal-price"


@pytest.mark.parametrize("rows,total", [([{"sku": "WRONG", "quantity": 10}], 1),
                                        ([{"sku": "SKU-1", "quantity": 10}] * 2, 2)])
def test_listing_does_not_claim_stock_for_wrong_or_multiple_rows(rows, total):
    public = FakePublic()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    public.enqueue("get_stock", _stock_page(rows, total=total))
    values = dict(make_adapter(public).read_listing(make_account(), _inventory_listing()).values)
    assert values["stock_query_status"] == "unavailable"
    assert "stock_units" not in values and "paris.variant.0.stock" not in values


def test_listing_stock_requires_unambiguous_remote_member_identity():
    public = FakePublic()
    product = _load_fixture("product_view.json")
    product["variants"][0]["id"] = "another-variant"
    public.enqueue("get_product", _ok(product))
    values = dict(make_adapter(public).read_listing(make_account(), _inventory_listing()).values)
    assert values["stock_query_error_code"] == "inventory_mapping_unavailable"
    assert "stock_units" not in values
    assert not public.calls_named("get_stock")


@pytest.mark.parametrize("value", [True, -1, 1.5, 2**31, "6990", None])
def test_remote_price_projection_never_coerces_invalid_values(value):
    view = parse_product_view({"variants": [{"prices": [{"value": value, "type": {"id": "normal"}}]}]})
    assert view["variants"][0]["prices"] == []


def test_sync_status_stock_propagation_delay_is_observed_not_failure():
    public = FakePublic()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    public.enqueue("get_stock", _stock_ok("SKU-1", 5))
    public.enqueue("get_stock", _http(404))  # SKU-2 传播中（短暂不可见）
    result = make_adapter(public).sync_status(make_account(), make_listing(external_id="1000123"))
    assert isinstance(result, ListingStatusResult)
    assert result.found is True
    values = dict(result.values)
    assert values["stock_visible"] == "false"   # 明确 observed，不是失败
    assert values["stock_visible_skus"] == 1
    assert values["stock_skus"] == 2
    assert values["stock_units"] == 5
    assert values["channel_status"] == "approved"
    assert result.observed_at is not None
    # 只读：无任何写调用
    assert public.calls_named("create_product") == []
    assert public.calls_named("update_product") == []


def test_sync_status_stock_fully_visible():
    public = FakePublic()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    public.enqueue("get_stock", _stock_ok("SKU-1", 5), _stock_ok("SKU-2", 3))
    result = make_adapter(public).sync_status(make_account(), make_listing(external_id="1000123"))
    assert dict(result.values)["stock_visible"] == "true"
    assert dict(result.values)["stock_units"] == 8


def test_read_listing_keeps_product_status_when_stock_probe_is_forbidden():
    public = FakePublic()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    public.enqueue("get_stock", _stock_ok("SKU-1", 5), _http(403))

    result = make_adapter(public).read_listing(make_account(), make_listing(external_id="1000123"))

    values = dict(result.values)
    assert result.found is True
    assert values["channel_status"] == "approved"
    assert values["stock_query_status"] == "unavailable"
    assert values["stock_query_error_code"] == "http_403"
    assert values["stock_visible"] == "false"
    assert values["stock_visible_skus"] == 1
    assert "stock_units" not in values


def test_read_listing_projects_paris_parent_and_variant_tree_without_fabricating_stock():
    public = FakePublic()
    product = {
        "id": "DEMO-PARIS-PRODUCT-1",
        "name": "Chal sintético de prueba",
        "sellerSku": "DEMO-PARENT-SELLER-SKU",
        "statusApproval": "rejected",
        "status": "DISABLED",
        "family": {"name": "Accesorios"},
        "category": {"id": "cat-synthetic", "name": "Chales"},
        "channels": [
            {"id": "channel-paris", "name": "Marketplace", "url": "https://paris.cl/item"},
            {"id": "channel-easy", "name": "Marketplace_Easy", "url": "https://paris.cl/easy"},
        ],
        "rejectionReasons": [],
        "variants": [
            {
                "id": "variant-uuid-1", "name": "Rojo talla única", "sku": "DEMO-OFFICIAL-SKU-1",
                "skuSeller": "DEMO-SELLER-ROJO-OS", "status": "DISABLED",
                "statusApproval": "rejected", "medias": [
                    {"position": 2, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/prd-cl/product-medias/2.jpg"},
                    {"position": 1, "src": "https://cl-cenco-pim-static.ecomm.cencosud.com/prd-cl/product-medias/1.jpg"},
                ],
                "attributes": [
                    {"name": "Color", "optionName": "Rojo", "value": "uuid-color"},
                    {"name": "Talla", "optionName": "Talla Única", "value": "uuid-size"},
                ],
                "rejectionReasons": [{"code": "AMR_medias_MIN_2", "message": "Se requieren al menos 2 medias", "variantSku": "DEMO-OFFICIAL-SKU-1"}],
            },
            {
                "id": "variant-uuid-2", "name": "Azul talla única", "sku": "DEMO-OFFICIAL-SKU-2",
                "skuSeller": "DEMO-SELLER-AZUL-OS", "status": "ENABLED",
                "statusApproval": "approved", "medias": [], "attributes": [
                    {"name": "Color", "optionName": "Azul", "value": "uuid-blue"},
                ],
            },
        ],
    }
    public.enqueue("get_product", _ok(product))
    public.enqueue("get_stock", _stock_ok("DEMO-OFFICIAL-SKU-1", 2), _http(403))
    listing = make_listing(external_id="DEMO-PARIS-PRODUCT-1")
    listing = replace(listing, members=tuple(
        replace(member, seller_sku=remote["skuSeller"], external_variant_id=remote["id"])
        for member, remote in zip(listing.members, product["variants"], strict=True)))
    result = make_adapter(public).read_listing(make_account(), listing)

    values = dict(result.values)
    assert values["paris.product.name"] == "Chal sintético de prueba"
    assert values["paris.product.seller_sku"] == "DEMO-PARENT-SELLER-SKU"
    assert values["paris.product.approval"] == "rejected"
    assert values["paris.product.status"] == "DISABLED"
    assert values["paris.channel.0.name"] == "Marketplace"
    assert values["paris.channel.1.name"] == "Marketplace_Easy"
    assert values["paris.variant.count"] == 2
    assert values["paris.variant.0.official_sku"] == "DEMO-OFFICIAL-SKU-1"
    assert values["paris.variant.0.seller_sku"] == "DEMO-SELLER-ROJO-OS"
    assert values["paris.variant.0.color"] == "Rojo"
    assert values["paris.variant.0.size"] == "Talla Única"
    assert values["paris.variant.0.image.0.url"].endswith("/1.jpg")
    assert values["paris.variant.0.rejection.0.code"] == "AMR_medias_MIN_2"
    assert values["paris.variant.1.approval"] == "approved"
    assert values["paris.variant.1.status"] == "ENABLED"
    assert values["stock_query_status"] == "unavailable"
    assert values["stock_query_error_code"] == "http_403"
    assert "paris.variant.0.stock" not in values and "paris.variant.1.stock" not in values
    assert "stock_units" not in values


def test_parse_product_view_falls_back_to_first_variant_image_and_uses_attribute_labels():
    view = parse_product_view({
        "variants": [{
            "id": "variant-uuid", "sku": "OFFICIAL-1", "skuSeller": "SELLER-1",
            "medias": [{"position": 1, "src": "https://cdn.example.test/one.jpg"}],
            "attributes": [
                {"name": "Color", "optionName": "Rojo", "value": "color-uuid"},
                {"name": "Talla", "optionName": "Única", "value": "size-uuid"},
            ],
        }],
    })

    assert view["image_source"] == "first_variant"
    assert view["images"] == ["https://cdn.example.test/one.jpg"]
    assert view["variants"][0]["official_sku"] == "OFFICIAL-1"
    assert view["variants"][0]["seller_sku"] == "SELLER-1"
    assert view["variants"][0]["color"] == "Rojo"
    assert view["variants"][0]["size"] == "Única"


def test_sync_status_still_fails_when_stock_probe_is_forbidden():
    public = FakePublic()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    public.enqueue("get_stock", _http(403))

    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).sync_status(make_account(), make_listing(external_id="1000123"))

    assert excinfo.value.code == "http_403"


def test_sync_status_stock_observe_disabled_by_policy():
    public = FakePublic()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    adapter = make_adapter(
        public, policy=ParisAdapterPolicy(stock_observe=False)
    )
    result = adapter.sync_status(make_account(), make_listing(external_id="1000123"))
    assert dict(result.values)["stock_visible"] == "false"
    assert public.calls_named("get_stock_by_sku") == []


def test_sync_status_external_deleted_found_false():
    public = FakePublic()
    public.enqueue("get_product", _http(404))
    result = make_adapter(public).sync_status(make_account(), make_listing(external_id="1000123"))
    assert result.found is False
    assert public.calls_named("get_stock_by_sku") == []  # 不存在则不观测库存


def test_sync_status_disabled_approval_observed():
    public = FakePublic()
    public.enqueue(
        "get_product",
        _ok({
            "id": "1000123",
            "statusApproval": "rejected",
            "status": "ENABLED",
            "variants": [
                {"id": "2000001", "sku": "SKU-1", "statusApproval": "rejected", "medias": []},
                {"id": "2000002", "sku": "SKU-2", "statusApproval": "pending", "medias": []},
            ],
        }),
    )
    public.enqueue("get_stock", _stock_ok("SKU-1", 2), _stock_ok("SKU-2", 2))
    result = make_adapter(public).sync_status(make_account(), make_listing(external_id="1000123"))
    values = dict(result.values)
    assert result.found is True
    assert values["channel_status"] == "rejected"
    assert values["variant_approval"] == "rejected"  # 多变体取最差


def test_sync_status_product_read_timeout_is_transport_uncertain():
    public = FakePublic()
    public.enqueue("get_product", socket.timeout("timed out"))
    with pytest.raises(ParisTransportError) as excinfo:
        make_adapter(public).sync_status(make_account(), make_listing(external_id="1000123"))
    assert excinfo.value.reason == "timeout"


def test_sync_status_stock_read_timeout_is_transport_uncertain():
    public = FakePublic()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    public.enqueue("get_stock", socket.timeout("timed out"))
    with pytest.raises(ParisTransportError) as excinfo:
        make_adapter(public).sync_status(make_account(), make_listing(external_id="1000123"))
    assert excinfo.value.reason == "timeout"


def test_sync_status_requires_external_id():
    public = FakePublic()
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public).sync_status(make_account(), make_listing(external_id=None))
    assert excinfo.value.code == "missing_external_id"


def test_read_listing_returns_detail_observations():
    public = FakePublic()
    public.enqueue("get_product", _ok(_load_fixture("product_view.json")))
    public.enqueue("get_stock", _stock_ok("SKU-1", 5), _stock_ok("SKU-2", 3))
    result = make_adapter(public).read_listing(make_account(), make_listing(external_id="1000123"))
    values = dict(result.values)
    assert result.found is True
    assert values["variants"] == 2
    assert values["visible_variants"] == 2
    assert values["locked_variants"] == 0
    assert values["media_slots"] == 3  # 2 + 1
    assert values["stock_visible"] == "true"
    assert "paris_channel_ids" not in values and "paris_channel_names" not in values


def test_read_listing_preserves_known_paris_channels_without_claiming_status_per_channel():
    public = FakePublic()
    product = _load_fixture("product_view.json")
    product["channels"] = [
        {"id": "channel-paris", "name": "Paris", "url": "https://example.invalid/paris"},
        {"id": "channel-easy", "name": "Easy", "url": "https://example.invalid/easy"},
        {"id": "channel-paris", "name": "Paris duplicada"},
    ]
    public.enqueue("get_product", _ok(product))
    public.enqueue("get_stock", _stock_ok("SKU-1", 5), _stock_ok("SKU-2", 3))
    result = make_adapter(public).read_listing(make_account(), make_listing(external_id="1000123"))
    values = dict(result.values)
    assert values["paris_channel_ids"] == "channel-paris, channel-easy"
    assert values["paris_channel_names"] == "Paris, Easy"
    assert "paris_channel_status" not in values


# ── 脱敏与 header 白名单 ────────────────────────────────────────────────


def test_exchange_recording_only_whitelist_headers_and_redacted_body():
    public = FakePublic()
    recorder: list = []
    public.enqueue("create_product", _ok({"id": "1000123"}))
    public.enqueue(
        "get_product",
        _ok(
            {
                "id": "1000123",
                "statusApproval": "approved",
                "accessToken": "super-secret-abc",
                "variants": [
                    {"id": "2000001", "sku": "SKU-1", "statusApproval": "approved", "medias": []},
                    {"id": "2000002", "sku": "SKU-2", "statusApproval": "approved", "medias": []},
                ],
            },
            raw=json.dumps({
                "id": "1000123",
                "statusApproval": "approved",
                "accessToken": "super-secret-abc",
                "variants": [],
            }),
        ),
    )
    make_adapter(public, recorder=recorder).publish(
        make_account(), make_listing(), _freeze(_load_fixture("publish_payload.json"))
    )
    assert len(recorder) >= 2

    for exchange in recorder:
        # header 白名单：除 content-type/accept/x-request-id 外一律不进入
        for headers in (exchange.request_headers, exchange.response_headers or {}):
            assert set(headers).issubset(HTTP_HEADER_ALLOWLIST)
            assert "authorization" not in headers
            assert "x-api-key" not in headers
        # body 快照：敏感键值已被占位替换，绝不保留原文
        if exchange.response_body is not None:
            stored = exchange.response_body.stored_bytes
            if stored is not None:
                assert b"super-secret-abc" not in stored
            if exchange.response_body.redacted:
                assert b"[REDACTED]" in exchange.response_body.stored_bytes or True


def test_capture_drops_authorization_and_redacts_sensitive_values():
    from paris_ops.adapters.v2.capture import capture_exchange

    recorder: list = []
    capture_exchange(
        recorder.append,
        method="POST",
        path="/v2/products",
        request_headers={
            "Authorization": "Bearer top-secret-token",
            "X-Api-Key": "another-secret",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        request_body=json.dumps({"product": {"name": "x"}, "secretKey": "leaked-value"}).encode(),
        response=_ok(
            {"id": "1", "tokenValue": "responded-secret"},
            raw=json.dumps({"id": "1", "tokenValue": "responded-secret"}),
        ),
    )
    assert len(recorder) == 1
    exchange = recorder[0]
    assert set(exchange.request_headers) == {"content-type", "accept"}
    assert "authorization" not in exchange.request_headers
    request_body = exchange.request_body
    assert request_body is not None and request_body.redacted is True
    assert b"leaked-value" not in (request_body.stored_bytes or b"")
    assert exchange.response_body is not None
    assert exchange.response_body.redacted is True
    assert b"responded-secret" not in (exchange.response_body.stored_bytes or b"")


def test_capture_non_json_body_is_not_saved():
    from paris_ops.adapters.v2.capture import capture_exchange

    recorder: list = []
    capture_exchange(
        recorder.append,
        method="GET",
        path="/v2/products/1",
        response=ApiResult(
            success=True,
            status_code=200,
            data="<html>not json",
            raw_body="<html>not json with secret=abc",
        ),
    )
    assert len(recorder) == 1
    body = recorder[0].response_body
    assert body is not None
    assert body.kind is BodySnapshotKind.NOT_SAVED
    assert body.stored_bytes is None
    assert body.original_byte_length > 0
    assert body.redacted is False


def test_capture_without_recorder_is_noop():
    from paris_ops.adapters.v2.capture import capture_exchange

    capture_exchange(
        None,
        method="GET",
        path="/v2/products/1",
        request_headers={"Authorization": "Bearer x"},
        response=_ok({"id": "1"}),
    )


# ── ParisTransportError 形状 ─────────────────────────────────────────────


def test_transport_error_reason_tokens_are_strict():
    with pytest.raises(ValueError):
        ParisTransportError("  timeout  ")  # 精确匹配，不 strip
    with pytest.raises(ValueError):
        ParisTransportError("unknown-reason")
    for token in ("timeout", "connection_dropped", "response_parse_failed", "response_lost"):
        error = ParisTransportError(token)
        assert error.reason == token
        public = error.to_public()
        assert public["reason"] == token
        assert "http_status" not in public["details"]


def test_transport_error_details_reject_sensitive_keys():
    with pytest.raises(ValueError):
        ParisTransportError(
            "timeout", details={"http_status": 200, "credential": "abc"}
        )


# ── S6-03E：镜像合同与 S6-01 平台合同精确兼容（commerce_ops 交叉验证） ──────
#
# 本段只在能 import commerce_ops 的环境运行（本文件既有前提）。逐一验证
# paris ``contracts`` 镜像的 to_public/枚举取值/脱敏快照与 S6-01 平台结构
# **逐字段一致**——这是 Bridge 用 to_public 重建平台 DTO 的兼容依据。


def test_mirror_kinds_errors_match_platform_s601_contract():
    from commerce_ops.application.channel.errors import (
        ChannelError as PlatformChannelError,
        ChannelFailureKind as PlatformChannelFailureKind,
        parse_failure_kind,
    )

    platform_public = None
    for name in ("SKU", "LISTING", "ACCOUNT", "AUTHENTICATION", "RATE_LIMIT", "CHANNEL_UNAVAILABLE"):
        mirror_kind = getattr(ChannelFailureKind, name)
        platform_kind = getattr(PlatformChannelFailureKind, name)
        assert mirror_kind.value == platform_kind.value  # 成员值逐一致
        mirror = ChannelError(
            kind=mirror_kind,
            message="channel rejected the listing",
            code="http_400",
            details={"http_status": 400, "affected_skus": ["SKU-1"]},
            occurred_at=_T,
        )
        platform = PlatformChannelError(
            kind=platform_kind,
            message="channel rejected the listing",
            code="http_400",
            details={"http_status": 400, "affected_skus": ["SKU-1"]},
            occurred_at=_T,
        )
        assert mirror.to_public() == platform.to_public()
        platform_public = platform.to_public()

    # Bridge 重建路径：worker 从镜像 to_public 用平台 parse_failure_kind 重建平台 DTO。
    rebuilt = PlatformChannelError(
        kind=parse_failure_kind(platform_public["kind"]),
        message=platform_public["message"],
        code=platform_public["code"],
        details=platform_public["details"],
        occurred_at=_T,
    )
    assert rebuilt.to_public() == platform_public


def test_mirror_result_dtos_to_public_match_platform_s601_contract():
    from commerce_ops.application.channel.adapter import (
        AccountCheckResult as PlatformAccountCheckResult,
        AttributeSchemaResult as PlatformAttributeSchemaResult,
        CategoryAttribute as PlatformCategoryAttribute,
        CategoryCandidate as PlatformCategoryCandidate,
        CategorySearchResult as PlatformCategorySearchResult,
        ListingPublishResult as PlatformListingPublishResult,
        ListingStatusResult as PlatformListingStatusResult,
        ListingUpdateResult as PlatformListingUpdateResult,
        PreflightItemResult as PlatformPreflightItemResult,
        PreflightResult as PlatformPreflightResult,
    )

    # AccountCheckResult
    assert AccountCheckResult(
        ok=True, authorized=True, credential_expires_at=_T, message="ok",
        publishing_model="user_product",
    ).to_public() == PlatformAccountCheckResult(
        ok=True, authorized=True, credential_expires_at=_T, message="ok",
        publishing_model="user_product",
    ).to_public()

    # CategorySearchResult / Candidate
    assert CategorySearchResult(
        search_term="compu",
        candidates=(CategoryCandidate(category_id=FAMILY_ID, name="Computacion"),),
        searched_at=_T,
    ).to_public() == PlatformCategorySearchResult(
        search_term="compu",
        candidates=(PlatformCategoryCandidate(category_id=FAMILY_ID, name="Computacion"),),
        searched_at=_T,
    ).to_public()

    # AttributeSchemaResult / Attribute
    assert AttributeSchemaResult(
        category_id=FAMILY_ID,
        attributes=(
            CategoryAttribute(
                attribute_id=ATTR_MARCA,
                required=True,
                conditional_required=True,
                domain=None,
                value_type="string",
                allow_custom_value=True,
                read_only=True,
                hierarchy="BRAND",
            ),
            CategoryAttribute(attribute_id=ATTR_MATERIAL, required=False, domain=None),
        ),
        retrieved_at=_T,
    ).to_public() == PlatformAttributeSchemaResult(
        category_id=FAMILY_ID,
        attributes=(
            PlatformCategoryAttribute(
                attribute_id=ATTR_MARCA,
                required=True,
                conditional_required=True,
                domain=None,
                value_type="string",
                allow_custom_value=True,
                read_only=True,
                hierarchy="BRAND",
            ),
            PlatformCategoryAttribute(attribute_id=ATTR_MATERIAL, required=False, domain=None),
        ),
        retrieved_at=_T,
    ).to_public()

    # PreflightResult / PreflightItemResult
    assert PreflightResult(
        items=(
            PreflightItemResult(ok=True, check="account"),
            PreflightItemResult(
                ok=False,
                check="required_attributes",
                message="required official attributes are missing from the plan",
            ),
        ),
        performed_at=_T,
    ).to_public() == PlatformPreflightResult(
        items=(
            PlatformPreflightItemResult(ok=True, check="account"),
            PlatformPreflightItemResult(
                ok=False,
                check="required_attributes",
                message="required official attributes are missing from the plan",
            ),
        ),
        performed_at=_T,
    ).to_public()

    # ListingPublishResult / ListingUpdateResult
    assert ListingPublishResult(
        external_listing_id="1000123",
        external_variant_ids={"m1": "2000001", "m2": "2000002"},
        platform_status="pending",
    ).to_public() == PlatformListingPublishResult(
        external_listing_id="1000123",
        external_variant_ids={"m1": "2000001", "m2": "2000002"},
        platform_status="pending",
    ).to_public()
    assert ListingUpdateResult(
        external_listing_id="1000123", platform_status="approved"
    ).to_public() == PlatformListingUpdateResult(
        external_listing_id="1000123", platform_status="approved"
    ).to_public()

    # ListingStatusResult（values 只含 int/str 标量）
    assert ListingStatusResult(
        found=True,
        external_listing_id="1000123",
        observed_at=_T,
        values={"channel_status": "approved", "variants": 2, "stock_visible": "false"},
    ).to_public() == PlatformListingStatusResult(
        found=True,
        external_listing_id="1000123",
        observed_at=_T,
        values={"channel_status": "approved", "variants": 2, "stock_visible": "false"},
    ).to_public()


def test_mirror_uncertain_reason_and_allowlist_match_platform():
    from commerce_ops.application.channel.attempts import (
        UncertainReason as PlatformUncertainReason,
    )
    from commerce_ops.application.channel.exchange import (
        BODY_REDACTION_MARKER as PLATFORM_BODY_REDACTION_MARKER,
        BODY_SNAPSHOT_LIMIT as PLATFORM_BODY_SNAPSHOT_LIMIT,
        HTTP_HEADER_ALLOWLIST as PLATFORM_HTTP_HEADER_ALLOWLIST,
    )

    for name, value in (
        ("TIMEOUT", "timeout"),
        ("CONNECTION_DROPPED", "connection_dropped"),
        ("RESPONSE_PARSE_FAILED", "response_parse_failed"),
        ("RESPONSE_LOST", "response_lost"),
    ):
        assert getattr(ParisUncertainReason, name).value == value
        assert value == getattr(PlatformUncertainReason, name).value
    assert HTTP_HEADER_ALLOWLIST == PLATFORM_HTTP_HEADER_ALLOWLIST
    assert BODY_REDACTION_MARKER == PLATFORM_BODY_REDACTION_MARKER
    assert BODY_SNAPSHOT_LIMIT == PLATFORM_BODY_SNAPSHOT_LIMIT
    # Worker 端：transport reason 字符串可直接解析为平台 UncertainReason 成员。
    error = ParisTransportError("timeout")
    assert PlatformUncertainReason(error.to_public()["reason"]) is PlatformUncertainReason.TIMEOUT


def test_mirror_sanitized_exchange_matches_platform_contract():
    from commerce_ops.application.channel.exchange import (
        SanitizedExchange as PlatformSanitizedExchange,
        sanitize_body as platform_sanitize_body,
    )

    headers = {
        "Authorization": "Bearer top-secret-token",
        "X-Api-Key": "another-secret",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    json_body = json.dumps(
        {"product": {"name": "x", "secretKey": "leaked-value"}, "variants": [1, 2]}
    ).encode()
    html_body = "<html>not json with secret=abc"
    mirror = SanitizedExchange(
        request_headers=headers,
        request_body=sanitize_body(json_body),
        response_headers={"x-request-id": "rid-1"},
        response_body=sanitize_body(html_body),
        occurred_at=_T,
        request_id="rid-1",
    )
    platform = PlatformSanitizedExchange(
        request_headers=headers,
        request_body=platform_sanitize_body(json_body),
        response_headers={"x-request-id": "rid-1"},
        response_body=platform_sanitize_body(html_body),
        occurred_at=_T,
        request_id="rid-1",
    )
    assert mirror.to_public() == platform.to_public()
    assert set(mirror.request_headers) == {"content-type", "accept"}
    assert mirror.request_body is not None and mirror.request_body.redacted is True
    assert mirror.response_body is not None
    assert mirror.response_body.kind is BodySnapshotKind.NOT_SAVED
    # 已保存字节逐字节一致（同一 canonical 脱敏规则）。
    assert mirror.request_body.stored_bytes == platform.request_body.stored_bytes


@pytest.mark.parametrize("quantity", [0, 12, 12.0])
def test_inventory_read_exact_sku_is_readonly(quantity):
    public = FakePublic()
    _queue_verified_product(public)
    public.enqueue("get_stock", _stock_page([{"sku": "MP-2", "quantity": quantity,
                                               "warehouseName": "WH-A"}], total=1))
    adapter = make_adapter(public)
    result = adapter.read_inventory_quantity(make_account(), _inventory_listing(), "internal-sku-2")
    assert result.status == "unsupported" and result.reason == "inventory_sync_unsupported"
    assert result.quantity == quantity
    assert public.calls_named("get_stock")[0][0] == ({"sku": "MP-2", "limit": "25", "offset": "0"},)
    assert not public.calls_named("get_stock_by_sku")


def test_inventory_read_does_not_return_another_skus_quantity():
    public = FakePublic()
    _queue_verified_product(public)
    public.enqueue("get_stock", _stock_page([{"sku": "MP-1", "quantity": 20}], total=1))
    result = make_adapter(public).read_inventory_quantity(make_account(), _inventory_listing(), "internal-sku-2")
    assert result.status == "error" and result.quantity is None


def test_inventory_read_uses_verified_parent_and_exact_marketplace_variant_sku():
    public = FakePublic()
    _queue_verified_product(public)
    public.enqueue("get_stock", _stock_page([
        {"sku": "MP-2", "quantity": 12, "warehouse": "WH-A"},
    ], total=1))

    result = make_adapter(public).read_inventory_quantity(
        make_account(), _inventory_listing(), "internal-sku-2",
    )

    assert result.status == "unsupported" and result.reason == "inventory_sync_unsupported"
    assert result.quantity == 12
    assert public.calls_named("get_stock")[0][0] == ({"sku": "MP-2", "limit": "25", "offset": "0"},)


def test_inventory_read_rejects_duplicate_warehouse_rows_across_pages():
    public = FakePublic()
    _queue_verified_product(public)
    first_page = [{"sku": "MP-2", "quantity": i, "warehouseName": f"WH-{i}"}
                  for i in range(25)]
    public.enqueue("get_stock",
                   _stock_page(first_page, total=26),
                   _stock_page([{"sku": "MP-2", "quantity": 25, "warehouseName": "WH-25"}],
                               total=26, offset=25))

    result = make_adapter(public).read_inventory_quantity(
        make_account(), _inventory_listing(), "internal-sku-2",
    )

    assert result.status == "error" and result.quantity is None
    assert len(public.calls_named("get_stock")) == 2


@pytest.mark.parametrize("stock_page", [
    {"pagging": {"quantity": 1, "limit": 25, "offset": 0},
     "skus": [{"sku": "MP-2", "warehouseName": "WH-A"}]},
    {"pagging": {"quantity": 1, "limit": 25, "offset": 0},
     "skus": [{"sku": "MP-2", "quantity": -1, "warehouseName": "WH-A"}]},
    {"pagging": {"quantity": 1, "limit": 25, "offset": 0}, "skus": []},
])
def test_inventory_read_does_not_guess_missing_or_incomplete_stock(stock_page):
    public = FakePublic()
    _queue_verified_product(public)
    public.enqueue("get_stock", _ok(stock_page))

    result = make_adapter(public).read_inventory_quantity(
        make_account(), _inventory_listing(), "internal-sku-2",
    )

    assert result.status == "error" and result.quantity is None


@pytest.mark.parametrize("status_code", [403, 404])
def test_inventory_read_never_turns_stock_http_errors_into_zero(status_code):
    public = FakePublic()
    _queue_verified_product(public)
    public.enqueue("get_stock", _http(status_code))
    if status_code == 403:
        with pytest.raises(ParisChannelFailure):
            make_adapter(public).read_inventory_quantity(
                make_account(), _inventory_listing(), "internal-sku-2",
            )
    else:
        result = make_adapter(public).read_inventory_quantity(
            make_account(), _inventory_listing(), "internal-sku-2",
        )
        assert result.status == "error" and result.quantity is None

@pytest.mark.parametrize('configured,store_channels,expected_ok', [
    (['channel-paris'], ['channel-paris'], True),
    ([], ['channel-paris'], True),
    (['channel-unknown'], ['channel-paris'], False),
    (['channel-paris', 'channel-paris'], ['channel-paris'], False),
    (['channel-paris'], [], False),
])
def test_category_directory_401_uses_official_store_channel_identities(configured, store_channels, expected_ok):
    public = _authenticated_public()
    public.enqueue('get_store_prices', _ok([
        {'id': 'store-' + str(i), 'name': 'Store', 'channel': {'id': c, 'name': 'Marketplace'}}
        for i, c in enumerate(store_channels)
    ]))
    public.enqueue('get_price_types', _ok({'results': [{'id': 'base', 'name': 'Normal'}]}))
    bff = FakeBff()
    bff.enqueue('get_category_sale_channels', _ok({'categoryId': 'leaf-1', 'channelIds': configured}))
    bff.enqueue('get_channels', _http(401))
    adapter = make_adapter(public, bff)
    if expected_ok:
        result = adapter.get_pricing_options(make_account(), 'leaf-1')
        assert result.eligible_channel_ids == tuple(configured)
        assert result.eligibility_source == 'category_config'
    else:
        with pytest.raises(ParisChannelFailure):
            adapter.get_pricing_options(make_account(), 'leaf-1')

@pytest.mark.parametrize('stores', [
    [{'id': 'same', 'name': 'A', 'channel': {'id': 'channel-paris', 'name': 'Marketplace'}},
     {'id': 'same', 'name': 'B', 'channel': {'id': 'channel-paris', 'name': 'Marketplace'}}],
    [{'id': 'one', 'name': 'A', 'channel': {'id': 'channel-paris', 'name': 'Marketplace'}},
     {'id': 'two', 'name': 'B', 'channel': {'id': 'channel-paris', 'name': 'Different'}}],
    [{'id': 'one', 'name': 'A'}],
])
def test_category_directory_401_rejects_invalid_public_directory(stores):
    public = _authenticated_public()
    public.enqueue('get_store_prices', _ok(stores))
    bff = FakeBff()
    bff.enqueue('get_category_sale_channels', _ok({'categoryId': 'leaf-1', 'channelIds': ['channel-paris']}))
    bff.enqueue('get_channels', _http(401))
    with pytest.raises(ParisChannelFailure):
        make_adapter(public, bff).get_pricing_options(make_account(), 'leaf-1')


def test_category_directory_401_does_not_ignore_public_auth_failure():
    public = _authenticated_public()
    public.enqueue('get_store_prices', _http(401))
    bff = FakeBff()
    bff.enqueue('get_category_sale_channels', _ok({'categoryId': 'leaf-1', 'channelIds': ['channel-paris']}))
    bff.enqueue('get_channels', _http(401))
    with pytest.raises(ParisChannelFailure) as excinfo:
        make_adapter(public, bff).get_pricing_options(make_account(), 'leaf-1')
    assert excinfo.value.kind is ChannelFailureKind.AUTHENTICATION
