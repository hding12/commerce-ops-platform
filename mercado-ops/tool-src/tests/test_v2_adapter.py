"""Mercado V2 Adapter 定向测试（fake HTTP + 脱敏 fixture；无真实网络/凭证）。

覆盖：账号轻量检查、类目/属性查询、preflight（含历史失败固化规则）、
publish/update 载荷守卫与发送、sync/read listing、发布后观测差异、4xx/5xx/
超时/断线/响应丢失/解析失败映射、请求响应快照脱敏与白名单、变体图片与
member↔外部变体 ID 回填、错误公开输出不含凭证/正文，以及凭证失败边界
（provider 缺失/抛错/非法 token → 固定安全异常、零 HTTP、每次请求单次解析、
Bridge 可分类）。
"""
from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

from mercado_ops.adapters.v2 import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategorySearchResult,
    ChannelError,
    ChannelFailureKind,
    CredentialFailure,
    CredentialFailureReason,
    ListingPublishResult,
    ListingStatusResult,
    ListingUpdateResult,
    MercadoChannelAdapter,
    PreflightResult,
    SizeGridResult,
    UncertainReasonKind,
    UncertainTransportError,
    classify_failure_scope,
)
from mercado_ops.adapters.v2 import rules
from mercado_ops.adapters.v2._clean import canonical_json_bytes
from mercado_ops.adapters.v2.client import MeliClient, extract_error_cause_codes, extract_error_identifier
from mercado_ops.adapters.v2.contracts import (
    CategoryAttribute,
    ListingMemberView,
    PlanMemberView,
)
from mercado_ops.adapters.v2.errors import ErrorScope
from mercado_ops.adapters.v2.transport import HttpExchange, HttpFailure, UrllibJsonTransport
from mercado_ops.adapters.v2.sanitize import (
    BODY_REDACTION_MARKER,
    sanitize_body_bytes,
    sanitize_headers,
)


def test_http_cause_codes_are_bounded_identifier_only_and_safe() -> None:
    body = json.dumps({
        "error": "validation_error",
        "message": "Bearer secret must never be retained",
        "cause": [
            {"code": "invalid_title"},
            {"code": "invalid_title"},
            {"code": "bad value; do not echo"},
            *({"code": f"cause_{i}"} for i in range(20)),
        ],
    }).encode()
    assert extract_error_identifier(body) == "validation_error"
    assert extract_error_cause_codes(body) == tuple(["invalid_title"] + [f"cause_{i}" for i in range(7)])
    assert "Bearer" not in repr(extract_error_cause_codes(body))


def test_http_error_details_keep_only_safe_cause_codes() -> None:
    error = MercadoChannelAdapter._channel_error_from_http(
        HttpFailure(
            422,
            json.dumps({"error": "validation_error", "message": "token=secret", "cause": [{"code": "invalid_title"}]}).encode(),
        )
    )
    assert error.code == "validation_error"
    assert dict(error.details) == {"http_status": 422, "cause_codes": ["invalid_title"]}
    assert "token" not in repr(error.details)
from mercado_ops.adapters.v2.transport import (
    FakeHttpTransport,
    TransportFailure,
    TransportFailureReason,
)

FIXTURES_V2 = Path(__file__).resolve().parent / "fixtures" / "v2"

FAKE_TOKEN = "APP_USR-fake-access-token-0a1b2c3d4e5f"


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES_V2 / name).read_text(encoding="utf-8"))


def t(seconds: int = 0) -> datetime:
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return base.replace(second=base.second + seconds) if seconds else base


# ---------------------------------------------------------------------------
# 测试用 DTO 构造（结构只读面镜像：字段名与 S6-01 冻结合同一一对应）
# ---------------------------------------------------------------------------


class FakeTokenProvider:
    def __init__(self, token: str = FAKE_TOKEN) -> None:
        self._token = token

    def token_for(self, credential_ref: str) -> str:
        return self._token


@dataclass(frozen=True)
class FakeAccount:
    channel: object = "mercado_libre"
    channel_account_key: str = "ml-main-01"
    display_name: str = "Tienda Ejemplo"
    credential_ref: str = "cred-ref-001"
    status: object = "enabled"
    config_profile: Mapping[str, Any] | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class FakeMember:
    member_key: str
    product_key: str = "prod-1"
    variant_key: str | None = "rojo"
    internal_sku: str | None = "sku-1"
    seller_sku: str | None = None
    external_variant_id: str | None = None
    sale_identity: str | None = None
    packaging_kind: str = "uniform"
    components: Sequence[Any] = ()

    @property
    def sale_key(self) -> str:
        return self.sale_identity if self.packaging_kind == "fixed_bundle" else self.internal_sku


@dataclass(frozen=True)
class FakeListing:
    listing_key: str = "lis-1"
    channel: object = "mercado_libre"
    channel_account_key: str = "ml-main-01"
    listing_mode: object = "one_listing_with_variations"
    members: Sequence[FakeMember] = ()
    product_key: str = "prod-1"
    source_revision_id: str = "rev-9"
    created_from_plan_id: str = "plan-1"
    created_by: str = "alice"
    created_at: datetime = field(default_factory=lambda: t(1))
    lifecycle_status: object = "active"
    external_listing_id: str | None = None
    supersedes_listing_key: str | None = None


@dataclass(frozen=True)
class FakeContent:
    category_id: str = "MLC412051"
    title: str = "Poncho Andino Alpaca"
    description: str = "Poncho de alpaca para adultos"
    attributes: Mapping[str, str] | None = None
    catalog_snapshot_hash: str | None = None
    variation_attributes: Mapping[str, Mapping[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class FakePlanMember:
    internal_sku: str | None
    variant_key: str | None
    price_clp: int = 19990
    publish_quantity: int = 5
    units_per_sale: int = 1
    seller_sku: str | None = None
    sale_identity: str | None = None
    packaging_kind: str = "uniform"
    components: Sequence[Any] = ()

    @property
    def sale_key(self) -> str:
        return self.sale_identity if self.packaging_kind == "fixed_bundle" else self.internal_sku


@dataclass(frozen=True)
class FakePlan:
    plan_id: str = "plan-1"
    channel: object = "mercado_libre"
    channel_account_key: str = "ml-main-01"
    product_key: str = "prod-1"
    source_revision_id: str = "rev-9"
    listing_mode: object = "one_listing_with_variations"
    members: Sequence[FakePlanMember] = ()
    content: FakeContent = field(default_factory=FakeContent)
    account_config_snapshot: Mapping[str, Any] | None = None
    adapter_version: str = "mercado.adapter.v1"
    rules_version: str = "rules.v3"
    schema_version: str = "mercado.publish.v1"
    created_by: str = "alice"
    created_at: datetime = field(default_factory=lambda: t(1))
    hero_version_refs: Sequence[str] = ("hero-v1",)
    validation: object = None
    status: object = "draft"
    stale: bool = False
    stale_reasons: tuple[str, ...] = ()
    frozen_payload: Any = None
    packaging_id: str | None = None
    packaging_version: int | None = None


@dataclass(frozen=True)
class FakePayload:
    payload_bytes: bytes
    payload_schema_version: str = "mercado.publish.v1"
    frozen_at: datetime | None = None


def payload_bytes(doc: Mapping[str, Any]) -> bytes:
    return canonical_json_bytes(doc)


# ---------------------------------------------------------------------------
# 标准 fixture 数据
# ---------------------------------------------------------------------------

CATEGORY_PONCHOS = load_fixture("category-ponchos.json")
ATTRIBUTES_PONCHOS = load_fixture("attributes-ponchos.json")
SEARCH_CANDIDATES = load_fixture("search-candidates.json")
ITEM_CREATE_RESPONSE = load_fixture("item-create-response.json")
ITEM_OBSERVED = load_fixture("item-observed.json")
USERS_ME = load_fixture("users-me.json")


def default_plan(**overrides: Any) -> FakePlan:
    defaults: dict[str, Any] = {
        "content": FakeContent(
            category_id="MLC412051",
            title="Poncho Andino Alpaca",
            description="Poncho de alpaca para adultos",
            attributes={
                "BRAND": "Generica",
                "MODEL": "Poncho Alpaca",
                "GENDER": "Hombre",
                "SIZE_GRID_ID": "5682895",
            },
            variation_attributes={
                "sku-rojo": {"SIZE_GRID_ROW_ID": "5682895:1"},
                "sku-negro": {"SIZE_GRID_ROW_ID": "5682895:1"},
            },
        ),
        "members": (
            FakePlanMember(internal_sku="sku-rojo", variant_key="rojo", price_clp=19990),
            FakePlanMember(internal_sku="sku-negro", variant_key="negro", price_clp=19990),
        ),
        "account_config_snapshot": {"listing_type_id": "gold_pro"},
    }
    defaults.update(overrides)
    return FakePlan(**defaults)


def variation_listing(
    members: Sequence[FakeMember] | None = None, external_listing_id: str | None = None
) -> FakeListing:
    return FakeListing(
        members=tuple(
            members
            or (
                FakeMember(member_key="m1", variant_key="rojo", internal_sku="sku-rojo"),
                FakeMember(member_key="m2", variant_key="negro", internal_sku="sku-negro"),
            )
        ),
        external_listing_id=external_listing_id,
    )


def item_create_payload() -> dict[str, Any]:
    return {
        "category_id": "MLC412051",
        "title": "Poncho Andino Alpaca",
        "listing_type_id": "gold_pro",
        "currency_id": "CLP",
        "condition": "new",
        "available_quantity": 1,
        "pictures": [
            {"source": "https://images.example.test/rojo-1.jpg"},
            {"source": "https://images.example.test/negro-1.jpg"},
        ],
        "attributes": [
            {"id": "BRAND", "value_name": "Generica"},
            {"id": "MODEL", "value_name": "Poncho Alpaca"},
            {"id": "GENDER", "value_name": "Hombre"},
        ],
        "variations": [
            {
                "attribute_combinations": [
                    {"id": "COLOR", "value_name": "Rojo"},
                    {"id": "SIZE", "value_name": "M"},
                ],
                "price": 19990,
                "available_quantity": 5,
                "picture_ids": ["pid-rojo-1", "pid-rojo-2"],
            },
            {
                "attribute_combinations": [
                    {"id": "COLOR", "value_name": "Negro"},
                    {"id": "SIZE", "value_name": "M"},
                ],
                "price": 19990,
                "available_quantity": 5,
                "picture_ids": ["pid-negro-1", "pid-negro-2"],
            },
        ],
    }


def item_update_payload() -> dict[str, Any]:
    doc = item_create_payload()
    doc.pop("category_id")
    doc.pop("listing_type_id")
    doc["pictures"] = [
        {"id": "pid-rojo-1"},
        {"id": "pid-rojo-2"},
        {"id": "pid-negro-1"},
        {"id": "pid-negro-2"},
    ]
    return doc


def make_transport(
    responses: list[Any] | None = None, failures: list[BaseException] | None = None
) -> FakeHttpTransport:
    return FakeHttpTransport(responses=responses, failures=failures)


def make_adapter(transport: FakeHttpTransport) -> MercadoChannelAdapter:
    return MercadoChannelAdapter(
        transport=transport,
        token_provider=FakeTokenProvider(FAKE_TOKEN),
        api_base_url="https://api.mercadolibre.test",
    )


def test_mercado_category_tree_root_and_verified_branch_are_get_only() -> None:
    root_transport = make_transport(responses=[(200, {}, b'[{"id":"MLC100","name":"Ropa"}]')])
    root = make_adapter(root_transport).get_mercado_category_tree(FakeAccount())
    assert root.to_public()["children"] == [{"category_id": "MLC100", "name": "Ropa"}]
    assert len(root_transport.calls) == 1
    assert root_transport.calls[0]["method"] == "GET"
    assert root_transport.calls[0]["url"].endswith("/sites/MLC/categories")

    branch_transport = make_transport(responses=[(200, {}, json.dumps({
        "id": "MLC101", "name": "Vestidos", "path_from_root": [
            {"id": "MLC100", "name": "Ropa"}, {"id": "MLC101", "name": "Vestidos"}],
        "children_categories": [], "settings": {"listing_allowed": True},
    }).encode())])
    branch = make_adapter(branch_transport).get_mercado_category_tree(FakeAccount(), "MLC101").to_public()
    assert branch["current_category"]["is_selectable"] is True
    assert branch["current_category"]["path_from_root"][-1] == {"id": "MLC101", "name": "Vestidos"}
    assert branch_transport.calls[0]["url"].endswith("/categories/MLC101")
    assert branch_transport.calls[0]["method"] == "GET"


@pytest.mark.parametrize("category_id", ["MLC/101", "MLC 101", "MLB101", ""])
def test_mercado_category_tree_rejects_untrusted_ids_without_http(category_id: str) -> None:
    transport = make_transport(responses=[])
    with pytest.raises(Exception):
        make_adapter(transport).get_mercado_category_tree(FakeAccount(), category_id)
    assert transport.calls == []


def test_mercado_category_tree_rejects_missing_children_and_foreign_path() -> None:
    for doc in (
        {"id": "MLC101", "name": "X", "path_from_root": [{"id": "MLC101", "name": "X"}]},
        {"id": "MLC101", "name": "X", "path_from_root": [{"id": "MLB101", "name": "X"}], "children_categories": []},
    ):
        with pytest.raises(Exception):
            make_adapter(make_transport(responses=[(200, {}, json.dumps(doc).encode())])).get_mercado_category_tree(FakeAccount(), "MLC101")


# ---------------------------------------------------------------------------
# 1. 脱敏与错误分类（快照/白名单/稳定错误）
# ---------------------------------------------------------------------------


class TestSanitizeAndErrors:
    def test_header_allowlist_drops_credentials(self) -> None:
        headers = sanitize_headers(
            {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Request-Id": "req-1",
                "Authorization": f"Bearer {FAKE_TOKEN}",
                "Cookie": "session=abc",
                "X-Api-Key": "secret-key",
            }
        )
        assert set(headers) == {"content-type", "accept", "x-request-id"}
        assert FAKE_TOKEN not in json.dumps(dict(headers))
        assert "secret-key" not in json.dumps(dict(headers))

    def test_body_redaction_is_recursive_and_canonical(self) -> None:
        body = json.dumps(
            {
                "access_token": FAKE_TOKEN,
                "nested": {"client_secret": "s3cr3t", "ok_value": "keep"},
                "items": [{"authorization": "abc", "price": 19990}],
            }
        ).encode()
        snapshot = sanitize_body_bytes(body)
        assert snapshot.kind.value == "json"
        stored_text = snapshot.stored.decode()
        assert BODY_REDACTION_MARKER in stored_text
        assert FAKE_TOKEN not in stored_text
        assert "s3cr3t" not in stored_text
        assert "abc" not in stored_text
        assert "keep" in stored_text
        assert "19990" in stored_text
        # 确定性：同输入两次构造字节一致
        assert sanitize_body_bytes(body).stored == snapshot.stored
        assert snapshot.stored_sha256 is not None

    def test_body_not_saved_for_non_json(self) -> None:
        for raw in (b"\xff\xfe\x00binary", b"not json at all", b'"just a scalar"', b"null"):
            snapshot = sanitize_body_bytes(raw)
            assert snapshot.kind.value == "not_saved"
            assert snapshot.stored is None
            assert snapshot.stored_sha256 is None

    def test_sanitized_body_public_repr_has_no_payload_content(self) -> None:
        body = json.dumps({"access_token": FAKE_TOKEN}).encode()
        snapshot = sanitize_body_bytes(body)
        public = snapshot.to_public()
        assert FAKE_TOKEN not in json.dumps(public)
        assert FAKE_TOKEN not in repr(snapshot)

    def test_classify_failure_scope_exact_match(self) -> None:
        assert classify_failure_scope("sku") is ErrorScope.LOCAL
        assert classify_failure_scope("listing") is ErrorScope.LOCAL
        # 大小写/空白变体与未知值一律全局风险（fail-closed）
        assert classify_failure_scope(" LISTING") is ErrorScope.GLOBAL
        assert classify_failure_scope("Listing") is ErrorScope.GLOBAL
        assert classify_failure_scope("account") is ErrorScope.GLOBAL
        assert classify_failure_scope("unknown_kind") is ErrorScope.GLOBAL
        assert classify_failure_scope(42) is ErrorScope.GLOBAL

    def test_channel_error_rejects_sensitive_details_keys(self) -> None:
        error = ChannelError(ChannelFailureKind.AUTHENTICATION, "credential rejected")
        assert error.scope is ErrorScope.GLOBAL
        assert error.is_global
        with pytest.raises(Exception):
            ChannelError(
                ChannelFailureKind.LISTING,
                "boom",
                details={"nested": {"access_token": "value"}},
            )
        with pytest.raises(Exception):
            ChannelError(ChannelFailureKind.LISTING, "boom", details={"token": "x"})

    def test_channel_error_public_output_is_stable(self) -> None:
        error = ChannelError(
            ChannelFailureKind.LISTING,
            "channel rejected the listing request",
            code="item.rejected",
            details={"http_status": 400},
        )
        public = error.to_public()
        assert public["kind"] == "listing"
        assert public["scope"] == "local"
        assert public["code"] == "item.rejected"
        assert FAKE_TOKEN not in json.dumps(public)

    def test_uncertain_error_reason_tokens(self) -> None:
        error = UncertainTransportError(
            UncertainReasonKind.TIMEOUT, "channel request timed out; outcome unknown"
        )
        assert error.reason.value == "timeout"
        assert error.to_public()["reason"] == "timeout"


# ---------------------------------------------------------------------------
# 2. 账号轻量检查
# ---------------------------------------------------------------------------


class TestCheckAccount:
    @pytest.mark.parametrize(
        ("tags", "expected"),
        [(["user_product_seller"], "user_product"), ([], "legacy"), (None, None), ([1], None)],
    )
    def test_publishing_model_is_derived_only_from_explicit_tags(self, tags: Any, expected: str | None) -> None:
        user = dict(USERS_ME)
        if tags is not None:
            user["tags"] = tags
        transport = make_transport(responses=[(200, {"content-type": "application/json"}, user)])
        result = make_adapter(transport).check_account(FakeAccount())
        assert result.publishing_model == expected

    def test_success(self) -> None:
        transport = make_transport(responses=[(200, {"content-type": "application/json"}, USERS_ME)])
        adapter = make_adapter(transport)
        result = adapter.check_account(FakeAccount())
        assert isinstance(result, AccountCheckResult)
        assert result.ok
        assert result.authorized
        assert transport.calls[0]["url"].endswith("/users/me")
        assert transport.calls[0]["headers"]["authorization"] == f"Bearer {FAKE_TOKEN}"

    def test_disabled_locally_no_network(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        result = adapter.check_account(FakeAccount(status="disabled"))
        assert not result.ok
        assert not result.authorized
        assert transport.calls == []

    def test_unauthorized(self) -> None:
        transport = make_transport(
            responses=[(401, {}, load_fixture("meli-error-401.json"))]
        )
        adapter = make_adapter(transport)
        result = adapter.check_account(FakeAccount())
        assert not result.ok
        assert not result.authorized

    def test_server_error_is_global_channel_error(self) -> None:
        transport = make_transport(
            responses=[(500, {}, load_fixture("meli-error-500.json"))]
        )
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.check_account(FakeAccount())
        assert excinfo.value.kind is ChannelFailureKind.CHANNEL_UNAVAILABLE
        assert excinfo.value.scope is ErrorScope.GLOBAL
        assert FAKE_TOKEN not in excinfo.value.to_public()["message"]

    def test_timeout_is_uncertain(self) -> None:
        transport = make_transport(
            failures=[TransportFailure(TransportFailureReason.TIMEOUT, "timed out")]
        )
        adapter = make_adapter(transport)
        with pytest.raises(UncertainTransportError) as excinfo:
            adapter.check_account(FakeAccount())
        assert excinfo.value.reason is UncertainReasonKind.TIMEOUT

    def test_disconnect_is_uncertain(self) -> None:
        transport = make_transport(
            failures=[TransportFailure(TransportFailureReason.DISCONNECT, "reset")]
        )
        adapter = make_adapter(transport)
        with pytest.raises(UncertainTransportError) as excinfo:
            adapter.check_account(FakeAccount())
        assert excinfo.value.reason is UncertainReasonKind.DISCONNECT

    def test_missing_credential(self) -> None:
        transport = make_transport()
        adapter = MercadoChannelAdapter(
            transport=transport, api_base_url="https://api.mercadolibre.test"
        )
        result = adapter.check_account(FakeAccount())
        assert not result.ok
        assert transport.calls == []


# ---------------------------------------------------------------------------
# 3/4. 类目与属性实时查询
# ---------------------------------------------------------------------------


class TestCategoryQueries:
    def test_search_categories_keeps_only_site_candidates(self) -> None:
        transport = make_transport(responses=[
            (200, {}, SEARCH_CANDIDATES),
            (200, {}, {"id": "MLC412051", "name": "Ponchos", "path_from_root": [
                {"id": "MLC5674", "name": "Vestuario y Calzado"},
                {"id": "MLC412051", "name": "Ponchos"}]}),
            (200, {}, {"id": "MLC111111", "name": "Chaquetas oficiales", "path_from_root": [
                {"id": "MLC5674", "name": "Vestuario y Calzado"},
                {"id": "MLC111111", "name": "Chaquetas oficiales"}]}),
        ])
        adapter = make_adapter(transport)
        result = adapter.search_categories(FakeAccount(), "poncho")
        assert isinstance(result, CategorySearchResult)
        ids = [candidate.category_id for candidate in result.candidates]
        assert ids == ["MLC412051", "MLC111111"]  # MLA4084 被站点过滤
        assert result.candidates[0].path_status == "verified"
        assert result.candidates[0].path_from_root == (("MLC5674", "Vestuario y Calzado"), ("MLC412051", "Ponchos"))
        assert result.candidates[1].name == "Chaquetas oficiales"
        assert [url.split("api.mercadolibre.test", 1)[1] for url in
                (call["url"] for call in transport.calls)] == [
                    "/sites/MLC/domain_discovery/search?q=poncho&limit=8",
                    "/categories/MLC412051", "/categories/MLC111111"]
        assert result.search_term == "poncho"

    def test_search_candidates_are_deduplicated_capped_and_failed_detail_is_preserved(self) -> None:
        candidates = ([{"category_id": "MLC1", "category_name": "Same name"},
                       {"category_id": "MLC1", "category_name": "Duplicate"},
                       {"category_id": "MLC2/../users/me", "category_name": "Injected"}]
                      + [{"category_id": f"MLC{i}", "category_name": "Same name"} for i in range(2, 10)])
        details = [(500, {}, {"message": "do not expose"})]
        details.extend((200, {}, {"id": f"MLC{i}", "name": "Same name", "path_from_root": [
            {"id": f"MLC{i}", "name": "Same name"}]}) for i in range(2, 9))
        transport = make_transport(responses=[(200, {}, candidates), *details])
        result = make_adapter(transport).search_categories(FakeAccount(), "same")
        assert [candidate.category_id for candidate in result.candidates] == [f"MLC{i}" for i in range(1, 9)]
        assert len(transport.calls) == 9  # search + at most 8 unique official details
        detail_paths = [call["url"].split("api.mercadolibre.test", 1)[1] for call in transport.calls[1:]]
        assert len(set(detail_paths)) == 8
        assert all(re.fullmatch(r"/categories/MLC[0-9]+", path) for path in detail_paths)
        assert result.candidates[0].path_status == "unavailable"
        assert all(candidate.path_status == "verified" for candidate in result.candidates[1:])

    def test_same_names_keep_distinct_paths_and_mismatched_detail_is_unavailable(self) -> None:
        candidates = [{"category_id": "MLC10", "name": "Botas"}, {"category_id": "MLC20", "name": "Botas"}]
        transport = make_transport(responses=[
            (200, {}, candidates),
            (200, {}, {"id": "MLC10", "name": "Botas", "path_from_root": [
                {"id": "MLC1", "name": "Calzado"}, {"id": "MLC10", "name": "Botas"}]}),
            (200, {}, {"id": "MLC20", "name": "Botas", "path_from_root": [
                {"id": "MLC2", "name": "Deporte"}, {"id": "MLC21", "name": "Otra hoja"}]}),
        ])
        result = make_adapter(transport).search_categories(FakeAccount(), "botas")
        assert result.candidates[0].path_from_root != result.candidates[1].path_from_root
        assert result.candidates[0].path_status == "verified"
        assert result.candidates[1].path_status == "unavailable"

    def test_default_safe_transport_bounds_detail_parallelism_to_three(self) -> None:
        class ConcurrentFakeTransport(UrllibJsonTransport):
            def __init__(self) -> None:
                self.lock = threading.Lock()
                self.active = 0
                self.maximum = 0
                self.details: list[str] = []

            def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
                from urllib.parse import urlsplit
                path = urlsplit(url).path
                if path.endswith("/domain_discovery/search"):
                    body = [{"id": f"MLC{i}", "name": f"Category {i}"} for i in range(1, 9)]
                    return HttpExchange(200, {}, json.dumps(body).encode())
                category_id = path.rsplit("/", 1)[-1]
                with self.lock:
                    self.active += 1
                    self.maximum = max(self.maximum, self.active)
                    self.details.append(category_id)
                time.sleep(0.01)
                with self.lock:
                    self.active -= 1
                body = {"id": category_id, "name": f"Category {category_id[3:]}",
                        "path_from_root": [{"id": category_id, "name": f"Category {category_id[3:]}"}]}
                return HttpExchange(200, {}, json.dumps(body).encode())

        transport = ConcurrentFakeTransport()
        result = make_adapter(transport).search_categories(FakeAccount(), "category")
        assert len(result.candidates) == 8
        assert len(transport.details) == 8
        assert 1 < transport.maximum <= 3

    def test_search_categories_empty_response(self) -> None:
        transport = make_transport(responses=[(200, {}, [])])
        adapter = make_adapter(transport)
        result = adapter.search_categories(FakeAccount(), "no-such-term")
        assert result.candidates == ()

    def test_search_rate_limited_is_global(self) -> None:
        transport = make_transport(
            responses=[(429, {}, load_fixture("meli-error-429.json"))]
        )
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.search_categories(FakeAccount(), "poncho")
        assert excinfo.value.kind is ChannelFailureKind.RATE_LIMIT
        assert excinfo.value.scope is ErrorScope.GLOBAL

    def test_attribute_schema_maps_required_and_domain(self) -> None:
        transport = make_transport(responses=[(200, {}, ATTRIBUTES_PONCHOS)])
        adapter = make_adapter(transport)
        result = adapter.get_attribute_schema(FakeAccount(), "MLC412051")
        assert isinstance(result, AttributeSchemaResult)
        by_id = {attr.attribute_id: attr for attr in result.attributes}
        assert by_id["BRAND"].required
        assert by_id["SIZE"].required
        assert by_id["MODEL"].domain is None
        assert by_id["GENDER"].domain == (
            "Hombre",
            "Mujer",
            "Unisex",
            "Bebes",
            "Ninos",
            "Ninas",
        )
        assert isinstance(by_id["COLOR"], CategoryAttribute)
        assert by_id["ITEM_CONDITION"].read_only is True

    def test_attribute_schema_allow_variations_comes_from_official_tags(self) -> None:
        # 变体维度事实只来自官方 tags：allow_variations/variation_attribute 为
        # JSON true 的属性 → True；否则（含无 tags、仅 false）→ False。
        transport = make_transport(responses=[(200, {}, ATTRIBUTES_PONCHOS)])
        adapter = make_adapter(transport)
        result = adapter.get_attribute_schema(FakeAccount(), "MLC412051")
        by_id = {attr.attribute_id: attr for attr in result.attributes}
        assert by_id["COLOR"].allow_variations is True  # tags.allow_variations=true
        assert by_id["SIZE"].allow_variations is True  # tags.variation_attribute=true
        assert by_id["BRAND"].allow_variations is False  # tags.allow_variations=false
        assert by_id["GENDER"].allow_variations is False
        assert by_id["ITEM_CONDITION"].read_only is True
        # 无变体 tags 的属性不得被猜测为可作变体维度（即使其值域是官方枚举）。
        assert by_id["ITEM_CONDITION"].allow_variations is False
        assert by_id["COMPOSITION"].allow_variations is False
        # to_public 固定输出该字段（含 False）。
        public_by_id = {a["attribute_id"]: a for a in result.to_public()["attributes"]}
        assert public_by_id["SIZE"]["allow_variations"] is True
        assert public_by_id["BRAND"]["allow_variations"] is False
        assert "allow_variations" in public_by_id["ITEM_CONDITION"]

    def test_attribute_schema_category_not_found(self) -> None:
        transport = make_transport(
            responses=[
                (
                    404,
                    {},
                    {"code": "category.not_found", "message": "Category not found"},
                )
            ]
        )
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.get_attribute_schema(FakeAccount(), "MLC999999")
        assert excinfo.value.kind is ChannelFailureKind.LISTING
        assert excinfo.value.scope is ErrorScope.LOCAL
        assert excinfo.value.code == "category.not_found"

    def test_attribute_schema_off_site_rejected_before_network(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.get_attribute_schema(FakeAccount(), "MLA4084")
        assert excinfo.value.code == "category_off_site"
        assert transport.calls == []


# ---------------------------------------------------------------------------
# 5. preflight（实时官方查询 + 历史失败规则）
# ---------------------------------------------------------------------------


def _preflight_transport(
    *,
    category_response: Any = None,
    attributes_response: Any = None,
    account_response: Any = None,
) -> FakeHttpTransport:
    responses: list[Any] = []
    responses.append((200, {}, account_response if account_response is not None else USERS_ME))
    if category_response is None:
        responses.append((200, {}, CATEGORY_PONCHOS))
    elif isinstance(category_response, tuple) and len(category_response) == 3:
        responses.append(category_response)
    else:
        responses.append((200, {}, category_response))
    if attributes_response is None:
        responses.append((200, {}, ATTRIBUTES_PONCHOS))
    elif isinstance(attributes_response, tuple) and len(attributes_response) == 3:
        responses.append(attributes_response)
    else:
        responses.append((200, {}, attributes_response))
    return make_transport(responses=responses)


class TestPreflight:
    def test_happy_path(self) -> None:
        transport = _preflight_transport()
        adapter = make_adapter(transport)
        result = adapter.preflight(FakeAccount(), default_plan())
        assert isinstance(result, PreflightResult)
        assert result.ok, [(item.check, item.ok, item.message) for item in result.items]
        checks = {item.check: item for item in result.items}
        assert checks["account"].ok
        assert checks["category_official"].ok
        assert checks["size_chart_requirement"].ok
        assert checks["gtin_empty_semantics"].ok
        assert checks["listing_type"].ok

    @staticmethod
    def _packaging_plan() -> FakePlan:
        plan = default_plan(packaging_id="pack-3", packaging_version=1)
        members = tuple(replace(member, units_per_sale=3) for member in plan.members)
        attributes = dict(plan.content.attributes or {})
        attributes.update({"SALE_FORMAT": "Pack", "UNITS_PER_PACK": "3"})
        return replace(plan, members=members, content=replace(plan.content, attributes=attributes))

    @staticmethod
    def _packaging_schema(*, allowed_pack: bool = True) -> list[dict[str, Any]]:
        return [
            *ATTRIBUTES_PONCHOS,
            {
                "id": "SALE_FORMAT",
                "name": "Formato de venta",
                "value_type": "list",
                "tags": {},
                "values": ([{"id": "unit", "name": "Unidad"}, {"id": "pack", "name": "Pack"}]
                           if allowed_pack else [{"id": "unit", "name": "Unidad"}]),
            },
            {
                "id": "UNITS_PER_PACK",
                "name": "Unidades por pack",
                "value_type": "number",
                "tags": {},
                "value_min": 2,
                "value_max": 12,
            },
        ]

    def test_packaging_preflight_reports_supported_fields_from_single_schema_read(self) -> None:
        schema = self._packaging_schema()
        transport = _preflight_transport(attributes_response=schema)
        result = make_adapter(transport).preflight(FakeAccount(), self._packaging_plan())
        assert result.ok, [(item.check, item.ok, item.message) for item in result.items]
        assert any(item.check == "required_attributes" and item.ok for item in result.items)
        assert result.supported_packaging_attributes == ("SALE_FORMAT", "UNITS_PER_PACK")
        schema_calls = [call for call in transport.calls if call["url"].endswith("/categories/MLC412051/attributes")]
        assert len(schema_calls) == 1

    def test_packaging_preflight_falls_back_when_optional_fields_are_missing_or_disallowed(self) -> None:
        missing = self._packaging_schema()
        missing = [attribute for attribute in missing if attribute["id"] != "UNITS_PER_PACK"]
        missing_result = make_adapter(_preflight_transport(attributes_response=missing)).preflight(
            FakeAccount(), self._packaging_plan()
        )
        assert missing_result.ok, [(item.check, item.ok, item.message) for item in missing_result.items]
        assert missing_result.supported_packaging_attributes == ("SALE_FORMAT",)

        disallowed_result = make_adapter(
            _preflight_transport(attributes_response=self._packaging_schema(allowed_pack=False))
        ).preflight(FakeAccount(), self._packaging_plan())
        assert disallowed_result.ok, [(item.check, item.ok, item.message) for item in disallowed_result.items]
        assert disallowed_result.supported_packaging_attributes == ("UNITS_PER_PACK",)

    @pytest.mark.parametrize(
        ("field", "expected_check"),
        [
            ("SALE_FORMAT", "packaging_schema_read_only"),
            ("UNITS_PER_PACK", "packaging_schema_type_unsupported"),
        ],
    )
    def test_packaging_preflight_blocks_read_only_or_unsupported_fields(
        self, field: str, expected_check: str
    ) -> None:
        schema = self._packaging_schema()
        attribute = next(item for item in schema if item["id"] == field)
        if field == "SALE_FORMAT":
            attribute["tags"] = {"read_only": True}
        else:
            attribute["value_type"] = "list"
        result = make_adapter(_preflight_transport(attributes_response=schema)).preflight(
            FakeAccount(), self._packaging_plan()
        )
        assert result.ok, [(item.check, item.ok, item.message) for item in result.items]
        assert field not in result.supported_packaging_attributes


    def test_category_not_found_blocks_confirm(self) -> None:
        transport = _preflight_transport(
            category_response=(404, {}, {"code": "category.not_found", "message": "x"})
        )
        adapter = make_adapter(transport)
        result = adapter.preflight(FakeAccount(), default_plan())
        assert not result.ok
        category = [item for item in result.items if item.check == "category"][0]
        assert not category.ok

    def test_category_query_timeout_is_uncertain(self) -> None:
        transport = make_transport(
            responses=[(200, {}, USERS_ME)],
            failures=[TransportFailure(TransportFailureReason.TIMEOUT, "timed out")],
        )
        adapter = make_adapter(transport)
        with pytest.raises(UncertainTransportError):
            adapter.preflight(FakeAccount(), default_plan())

    def test_missing_required_attribute_fails(self) -> None:
        plan = default_plan()
        content = FakeContent(
            category_id="MLC412051",
            title="Poncho Andino Alpaca",
            description="d",
            attributes={"BRAND": "Generica", "GENDER": "Hombre", "SIZE_GRID_ID": "5682895"},
        )
        plan = FakePlan(**{**plan.__dict__, "content": content})
        transport = _preflight_transport()
        adapter = make_adapter(transport)
        result = adapter.preflight(FakeAccount(), plan)
        assert not result.ok
        assert any(item.check == "required_attribute_missing" for item in result.items)

    def test_attribute_value_out_of_domain_fails(self) -> None:
        plan = default_plan()
        content = FakeContent(
            category_id="MLC412051",
            title="Poncho Andino Alpaca",
            description="d",
            attributes={
                "BRAND": "Generica",
                "MODEL": "Poncho Alpaca",
                "GENDER": "Femenino",  # 不在官方值域
                "SIZE_GRID_ID": "5682895",
            },
        )
        plan = FakePlan(**{**plan.__dict__, "content": content})
        adapter = make_adapter(_preflight_transport())
        result = adapter.preflight(FakeAccount(), plan)
        assert not result.ok
        assert any(item.check == "attribute_value_not_in_domain" for item in result.items)

    def test_color_free_text_is_advisory_only(self) -> None:
        plan = default_plan()
        attributes = dict(plan.content.attributes)
        attributes["COLOR"] = "Estampado Gatito"  # 自由文本：官方证实只提醒
        content = FakeContent(
            category_id="MLC412051",
            title="Poncho Andino Alpaca",
            description="d",
            attributes=attributes,
            variation_attributes=plan.content.variation_attributes,
        )
        plan = FakePlan(**{**plan.__dict__, "content": content})
        adapter = make_adapter(_preflight_transport())
        result = adapter.preflight(FakeAccount(), plan)
        assert result.ok
        assert any(item.check == "attribute_free_text" for item in result.items)

    def test_fixed_attribute_conflict_fails(self) -> None:
        plan = default_plan()
        attributes = dict(plan.content.attributes)
        attributes["ITEM_CONDITION"] = "Nuevo"  # 类目固定属性：计划不得设置
        content = FakeContent(
            category_id="MLC412051",
            title="Poncho Andino Alpaca",
            description="d",
            attributes=attributes,
        )
        plan = FakePlan(**{**plan.__dict__, "content": content})
        adapter = make_adapter(_preflight_transport())
        result = adapter.preflight(FakeAccount(), plan)
        assert not result.ok
        assert any(item.check == "fixed_attribute_conflict" for item in result.items)

    def test_user_product_size_grid_row_id_is_not_fixed_attribute_conflict(self) -> None:
        plan = default_plan(
            account_config_snapshot={
                "listing_type_id": "gold_pro",
                "publishing_model": "user_product",
            },
            content=FakeContent(
                category_id="MLC412051",
                title="Poncho Andino Alpaca",
                description="d",
                attributes={
                    "BRAND": "Generica",
                    "MODEL": "Poncho Alpaca",
                    "GENDER": "Hombre",
                    "SIZE_GRID_ID": "5682895",
                },
                variation_attributes={
                    "sku-rojo": {"SIZE": "M", "SIZE_GRID_ROW_ID": "5682895:1"},
                    "sku-negro": {"SIZE": "L", "SIZE_GRID_ROW_ID": "5682895:2"},
                },
            ),
        )
        official_attributes = [
            *ATTRIBUTES_PONCHOS,
            {"id": "SIZE_GRID_ROW_ID", "tags": {"read_only": True}},
        ]
        findings = rules.check_required_attributes(plan, official_attributes)
        assert not any(
            finding.code == "fixed_attribute_conflict"
            and "SIZE_GRID_ROW_ID" in finding.message
            for finding in findings
        )

    def test_fixed_bundle_user_product_preflight_and_publish_use_sale_identity(self) -> None:
        bundle_identity = "sale-pack-red"
        components = (
            {"internal_sku": "sku-red", "quantity": 1},
            {"internal_sku": "sku-blue", "quantity": 1},
        )
        bundle_member = FakePlanMember(
            internal_sku=None,
            variant_key=None,
            price_clp=25990,
            publish_quantity=2,
            units_per_sale=2,
            sale_identity=bundle_identity,
            packaging_kind="fixed_bundle",
            components=components,
        )
        bundle_plan = default_plan(
            members=(bundle_member,),
            # Fixed bundles bind their own hero/detail media on the member;
            # the SKU-level hero-version list is intentionally empty.
            hero_version_refs=(),
            account_config_snapshot={
                "listing_type_id": "gold_pro",
                "publishing_model": "user_product",
            },
            content=FakeContent(
                category_id="MLC412051",
                title="Pack Poncho",
                description="Bundle test",
                attributes={
                    "BRAND": "Generica",
                    "MODEL": "Pack Poncho",
                    "GENDER": "Hombre",
                    "SIZE_GRID_ID": "5682895",
                },
                variation_attributes={
                    bundle_identity: {
                        "COLOR": "Rojo",
                        "SIZE": "M",
                        "SIZE_GRID_ROW_ID": "5682895:1",
                    },
                    # A physical component must never be used as the bundle's sales key.
                    "sku-red": {
                        "COLOR": "Azul", "SIZE": "NOT-A-SIZE",
                        "SIZE_GRID_ROW_ID": "999:2",
                    },
                },
            ),
        )
        account_response = {**USERS_ME, "tags": ["user_product_seller"]}
        response = {
            "id": "MLC0000000000",
            "status": "active",
            "variations": [{
                "id": "bundle-variant-1",
                "attribute_combinations": [
                    {"id": "COLOR", "value_name": "Rojo"},
                    {"id": "SIZE", "value_name": "M"},
                ],
            }],
        }
        transport = make_transport(responses=[
            (200, {}, account_response),
            (200, {}, CATEGORY_PONCHOS),
            (200, {}, [*ATTRIBUTES_PONCHOS,
                       {"id": "SIZE_GRID_ROW_ID", "tags": {"read_only": True}}]),
            (200, {}, response),
        ])
        adapter = make_adapter(transport)
        preflight = adapter.preflight(FakeAccount(), bundle_plan)
        assert preflight.ok, [(item.check, item.ok, item.message) for item in preflight.items]
        assert isinstance(bundle_member, PlanMemberView)
        assert bundle_member.sale_key == bundle_identity

        listing_member = FakeMember(
            member_key="bundle-member",
            variant_key=None,
            internal_sku=None,
            sale_identity=bundle_identity,
            packaging_kind="fixed_bundle",
            components=components,
        )
        listing = FakeListing(members=(listing_member,))
        assert isinstance(listing_member, ListingMemberView)
        payload_doc = {
            "category_id": "MLC412051",
            "title": "Pack Poncho",
            "listing_type_id": "gold_pro",
            "currency_id": "CLP",
            "condition": "new",
            "pictures": [{"source": "https://images.example.test/bundle-hero.jpg"}],
            "attributes": [
                {"id": "BRAND", "value_name": "Generica"},
                {"id": "MODEL", "value_name": "Pack Poncho"},
                {"id": "GENDER", "value_name": "Hombre"},
                {"id": "SIZE_GRID_ID", "value_name": "5682895"},
            ],
            "variations": [{
                "attribute_combinations": [
                    {"id": "COLOR", "value_name": "Rojo"},
                    {"id": "SIZE", "value_name": "M"},
                ],
                "price": 25990,
                "available_quantity": 2,
                "picture_ids": ["bundle-picture-1"],
            }],
        }
        result = adapter.publish(FakeAccount(), listing, FakePayload(payload_bytes(payload_doc)))
        assert result.external_listing_id == "MLC0000000000"
        assert result.external_variant_ids == {"bundle-member": "bundle-variant-1"}
        assert len(transport.calls) == 4
        assert transport.calls[-1]["method"] == "POST"
        sent = json.loads(transport.calls[-1]["body"])
        assert len(sent["variations"]) == 1
        assert sent["variations"][0]["price"] == 25990
        assert sent["variations"][0]["available_quantity"] == 2
        assert sent["variations"][0]["attribute_combinations"] == payload_doc["variations"][0]["attribute_combinations"]
        assert sent["pictures"] == payload_doc["pictures"]
        assert all(attribute["id"] != "SELLER_SKU" for attribute in sent["attributes"])
        assert "seller_custom_field" not in sent["variations"][0]

    def test_missing_scalar_ids_are_valid_only_for_fixed_bundle_shape(self) -> None:
        valid_bundle = FakePlanMember(
            internal_sku=None,
            variant_key=None,
            sale_identity="sale-pack-red",
            packaging_kind="fixed_bundle",
            components=(
                {"internal_sku": "sku-red", "quantity": 1},
                {"internal_sku": "sku-blue", "quantity": 1},
            ),
        )
        invalid_member = FakePlanMember(internal_sku=None, variant_key=None)
        assert isinstance(valid_bundle, PlanMemberView)
        findings = rules.check_listing_mode_composition(
            default_plan(members=(valid_bundle,)), ATTRIBUTES_PONCHOS
        )
        assert not any(item.code == "member_identity_invalid" for item in findings)
        findings = rules.check_listing_mode_composition(
            default_plan(members=(invalid_member,)), ATTRIBUTES_PONCHOS
        )
        assert any(item.code == "member_identity_invalid" and not item.ok for item in findings)

    def test_size_grid_required_domain_missing_grid_fails(self) -> None:
        plan = default_plan()
        attributes = dict(plan.content.attributes)
        del attributes["SIZE_GRID_ID"]  # MLC-PONCHOS 域强制要求 SIZE_GRID_ID
        content = FakeContent(
            category_id="MLC412051",
            title="Poncho Andino Alpaca",
            description="d",
            attributes=attributes,
        )
        plan = FakePlan(**{**plan.__dict__, "content": content})
        adapter = make_adapter(_preflight_transport())
        result = adapter.preflight(FakeAccount(), plan)
        assert not result.ok
        assert any(item.check == "size_grid_missing" for item in result.items)

    def test_gtin_empty_value_fails(self) -> None:
        plan = default_plan()
        attributes = dict(plan.content.attributes)
        attributes["GTIN"] = "   "  # 空值语义：禁止空值
        content = FakeContent(
            category_id="MLC412051",
            title="Poncho Andino Alpaca",
            description="d",
            attributes=attributes,
        )
        plan = FakePlan(**{**plan.__dict__, "content": content})
        adapter = make_adapter(_preflight_transport())
        result = adapter.preflight(FakeAccount(), plan)
        assert not result.ok
        assert any(item.check == "gtin_empty_value" for item in result.items)

    def test_listing_type_config_invalid_fails(self) -> None:
        plan = default_plan(account_config_snapshot={"listing_type_id": "not_a_type"})
        adapter = make_adapter(_preflight_transport())
        result = adapter.preflight(FakeAccount(), plan)
        assert not result.ok
        assert any(item.check == "listing_type_invalid" for item in result.items)

    def test_title_too_long_fails(self) -> None:
        content = FakeContent(
            category_id="MLC412051",
            title="Poncho Andino Alpaca con borde tejido a mano y flecos " * 2,
            description="d",
            attributes={
                "BRAND": "Generica",
                "MODEL": "Poncho Alpaca",
                "GENDER": "Hombre",
                "SIZE_GRID_ID": "5682895",
            },
        )
        plan = default_plan(content=content)
        adapter = make_adapter(_preflight_transport())
        result = adapter.preflight(FakeAccount(), plan)
        assert not result.ok
        assert any(item.check == "title_too_long" for item in result.items)

    def test_hero_version_required(self) -> None:
        plan = default_plan(hero_version_refs=())
        adapter = make_adapter(_preflight_transport())
        result = adapter.preflight(FakeAccount(), plan)
        assert not result.ok
        assert any(item.check == "hero_version_selected" for item in result.items)

    def test_empty_hero_versions_only_allowed_for_single_fixed_bundle_member(self) -> None:
        bundle_member = FakePlanMember(
            internal_sku=None,
            variant_key=None,
            price_clp=25990,
            publish_quantity=1,
            units_per_sale=2,
            sale_identity="sale-pack-red",
            packaging_kind="fixed_bundle",
            components=(
                {"internal_sku": "sku-red", "quantity": 1},
                {"internal_sku": "sku-blue", "quantity": 1},
            ),
        )
        ordinary_member = FakePlanMember(
            internal_sku="sku-green",
            variant_key="green",
            price_clp=12000,
            publish_quantity=1,
        )
        malformed_plan = default_plan(
            members=(bundle_member, ordinary_member),
            hero_version_refs=(),
        )
        adapter = make_adapter(_preflight_transport())

        result = adapter.preflight(FakeAccount(), malformed_plan)

        assert not result.ok
        assert any(item.check == "hero_version_selected" for item in result.items)

    def test_no_variation_attribute_blocks_variation_listing(self) -> None:
        # 一个没有变体属性的类目（无 allow_variations）不能做变体组合
        minimal = [
            {
                "id": "BRAND",
                "name": "Marca",
                "tags": {"required": True},
                "values": [],
            }
        ]
        transport = _preflight_transport(attributes_response=minimal)
        adapter = make_adapter(transport)
        result = adapter.preflight(FakeAccount(), default_plan())
        assert not result.ok
        assert any(item.check == "no_variation_attribute" for item in result.items)


# ---------------------------------------------------------------------------
# 6. publish（载荷守卫 fail-closed + 发送 + 错误映射）
# ---------------------------------------------------------------------------


class TestPublish:
    def test_success_backfills_external_ids(self) -> None:
        transport = make_transport(responses=[(200, {}, ITEM_CREATE_RESPONSE)])
        adapter = make_adapter(transport)
        result = adapter.publish(
            FakeAccount(), variation_listing(), FakePayload(payload_bytes(item_create_payload()))
        )
        assert isinstance(result, ListingPublishResult)
        assert result.external_listing_id == "MLC0000000000"
        assert result.platform_status == "active"
        assert result.external_variant_ids == {"m1": "9000012345", "m2": "9000012346"}
        assert transport.calls[0]["method"] == "POST"
        assert transport.calls[0]["url"].endswith("/items")

    def test_guard_rejects_warranty_without_network(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        doc = item_create_payload()
        doc["warranty"] = "Sin garantía"
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(doc)))
        assert excinfo.value.code == "warranty_forbidden"
        assert excinfo.value.scope is ErrorScope.LOCAL
        assert transport.calls == []  # 未发送任何写请求

    def test_guard_rejects_too_many_listing_pictures(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        doc = item_create_payload()
        doc["pictures"] = [{"source": f"https://images.example.test/{i}.jpg"} for i in range(13)]
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(doc)))
        assert excinfo.value.code == "pictures_too_many"

    def test_guard_rejects_variant_pictures_over_ten(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        doc = item_create_payload()
        doc["variations"][0]["picture_ids"] = [f"pid-{i}" for i in range(11)]
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(doc)))
        assert excinfo.value.code == "variant_pictures_too_many"

    def test_guard_rejects_empty_gtin_value(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        doc = item_create_payload()
        doc["attributes"].append({"id": "GTIN", "value_name": ""})
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(doc)))
        assert excinfo.value.code == "gtin_empty_value"

    def test_guard_rejects_gtin_exemption_conflict(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        doc = item_create_payload()
        doc["attributes"].append({"id": "GTIN", "value_name": "7800000000000"})
        doc["attributes"].append(
            {"id": "EMPTY_GTIN_REASON", "value_name": "El producto no tiene codigo registrado"}
        )
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(doc)))
        assert excinfo.value.code == "gtin_exemption_conflict"

    def test_guard_accepts_exemption_without_gtin(self) -> None:
        transport = make_transport(responses=[(200, {}, ITEM_CREATE_RESPONSE)])
        adapter = make_adapter(transport)
        doc = item_create_payload()
        doc["attributes"].append(
            {"id": "EMPTY_GTIN_REASON", "value_name": "El producto no tiene codigo registrado"}
        )
        result = adapter.publish(
            FakeAccount(), variation_listing(), FakePayload(payload_bytes(doc))
        )
        assert result.external_listing_id == "MLC0000000000"

    def test_guard_rejects_missing_listing_type_on_create(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        doc = item_create_payload()
        del doc["listing_type_id"]
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(doc)))
        assert excinfo.value.code == "listing_type_invalid"

    def test_guard_rejects_size_grid_row_format(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        doc = item_create_payload()
        doc["attributes"].append({"id": "SIZE_GRID_ID", "value_name": "5682895"})
        doc["variations"][0]["attributes"] = [
            {"id": "SIZE_GRID_ROW_ID", "value_name": "5682895:5682895:1"}  # 历史 F：重复 grid
        ]
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(doc)))
        assert excinfo.value.code == "size_grid_row_invalid"

    def test_guard_rejects_member_variation_count_mismatch(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        single_member_listing = FakeListing(
            members=(FakeMember(member_key="m1", variant_key="rojo", internal_sku="sku-rojo"),)
        )
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(
                FakeAccount(), single_member_listing, FakePayload(payload_bytes(item_create_payload()))
            )
        assert excinfo.value.code == "payload_member_count_mismatch"
        assert transport.calls == []

    def test_post_lost_response_is_uncertain(self) -> None:
        transport = make_transport(responses=[(200, {}, {})])  # 空对象：无 id
        adapter = make_adapter(transport)
        with pytest.raises(UncertainTransportError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(item_create_payload())))
        assert excinfo.value.reason is UncertainReasonKind.RESPONSE_LOST

    def test_post_400_is_local_with_safe_code(self) -> None:
        transport = make_transport(responses=[(400, {}, load_fixture("meli-error-400.json"))])
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(item_create_payload())))
        error = excinfo.value
        assert error.kind is ChannelFailureKind.LISTING
        assert error.scope is ErrorScope.LOCAL
        assert error.code == "item.warranty.not_updatable"
        # 错误公开输出不回显响应正文
        assert "not_updatable" in error.to_public()["code"]
        assert "Attribute warranty" not in error.message
        assert FAKE_TOKEN not in error.message

    def test_post_401_is_global_authentication(self) -> None:
        transport = make_transport(responses=[(401, {}, load_fixture("meli-error-401.json"))])
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(item_create_payload())))
        assert excinfo.value.kind is ChannelFailureKind.AUTHENTICATION
        assert excinfo.value.scope is ErrorScope.GLOBAL

    def test_post_500_is_global_channel_unavailable(self) -> None:
        transport = make_transport(responses=[(500, {}, load_fixture("meli-error-500.json"))])
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(item_create_payload())))
        assert excinfo.value.kind is ChannelFailureKind.CHANNEL_UNAVAILABLE
        assert excinfo.value.scope is ErrorScope.GLOBAL

    def test_disabled_account_blocks_write(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(
                FakeAccount(status="disabled"),
                variation_listing(),
                FakePayload(payload_bytes(item_create_payload())),
            )
        assert excinfo.value.code == "account_disabled"
        assert transport.calls == []

    def test_write_timeout_is_uncertain_not_resent(self) -> None:
        transport = make_transport(
            failures=[TransportFailure(TransportFailureReason.TIMEOUT, "timed out")]
        )
        adapter = make_adapter(transport)
        with pytest.raises(UncertainTransportError) as excinfo:
            adapter.publish(FakeAccount(), variation_listing(), FakePayload(payload_bytes(item_create_payload())))
        assert excinfo.value.reason is UncertainReasonKind.TIMEOUT
        assert len(transport.calls) == 1  # 只尝试一次，禁止自动重发


# ---------------------------------------------------------------------------
# 7. update（含更新期变体图片包含关系守卫）
# ---------------------------------------------------------------------------


class TestUpdate:
    def test_success(self) -> None:
        transport = make_transport(responses=[(200, {}, ITEM_CREATE_RESPONSE)])
        adapter = make_adapter(transport)
        result = adapter.update(
            FakeAccount(),
            variation_listing(external_listing_id="MLC0000000000"),
            FakePayload(payload_bytes(item_update_payload())),
        )
        assert isinstance(result, ListingUpdateResult)
        assert result.external_listing_id == "MLC0000000000"
        assert transport.calls[0]["method"] == "PUT"
        assert transport.calls[0]["url"].endswith("/items/MLC0000000000")

    def test_update_variation_pictures_must_be_in_item_pictures(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        doc = item_update_payload()
        # 移除顶层一张变体图片 → 更新契约要求包含关系
        doc["pictures"] = [{"id": "pid-rojo-1"}, {"id": "pid-rojo-2"}]
        with pytest.raises(ChannelError) as excinfo:
            adapter.update(
                FakeAccount(),
                variation_listing(external_listing_id="MLC0000000000"),
                FakePayload(payload_bytes(doc)),
            )
        assert excinfo.value.code == "variation_pictures_not_in_item"
        assert transport.calls == []

    def test_missing_external_id_blocks_update(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.update(
                FakeAccount(),
                variation_listing(),  # external_listing_id=None
                FakePayload(payload_bytes(item_update_payload())),
            )
        assert excinfo.value.code == "external_id_missing"
        assert transport.calls == []

    def test_update_404_is_local_listing_error(self) -> None:
        transport = make_transport(
            responses=[(404, {}, {"code": "item.not_found", "message": "x"})]
        )
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.update(
                FakeAccount(),
                variation_listing(external_listing_id="MLC0000000000"),
                FakePayload(payload_bytes(item_update_payload())),
            )
        assert excinfo.value.kind is ChannelFailureKind.LISTING
        assert excinfo.value.scope is ErrorScope.LOCAL


# ---------------------------------------------------------------------------
# 8. sync_status / read_listing（Observed Snapshot 数据来源）
# ---------------------------------------------------------------------------


class TestSyncAndRead:
    def test_sync_status_observed_values(self) -> None:
        transport = make_transport(responses=[(200, {}, ITEM_OBSERVED)])
        adapter = make_adapter(transport)
        result = adapter.sync_status(
            FakeAccount(), variation_listing(external_listing_id="MLC0000000000")
        )
        assert isinstance(result, ListingStatusResult)
        assert result.found
        assert result.external_listing_id == "MLC0000000000"
        assert result.values["status"] == "paused"
        assert result.values["sub_status"] == "paused_by_seller"
        assert result.values["price"] == 19990
        assert result.values["available_quantity"] == 1
        assert result.values["pictures_count"] == 2
        assert result.values["variations_count"] == 2

    def test_read_listing_externally_deleted_returns_not_found(self) -> None:
        transport = make_transport(
            responses=[(404, {}, {"code": "item.not_found", "message": "x"})]
        )
        adapter = make_adapter(transport)
        result = adapter.read_listing(
            FakeAccount(), variation_listing(external_listing_id="MLC0000000000")
        )
        assert not result.found
        assert result.values == {}

    def test_sync_server_error_is_global(self) -> None:
        transport = make_transport(responses=[(500, {}, load_fixture("meli-error-500.json"))])
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.sync_status(
                FakeAccount(), variation_listing(external_listing_id="MLC0000000000")
            )
        assert excinfo.value.kind is ChannelFailureKind.CHANNEL_UNAVAILABLE

    def test_sync_malformed_response_is_uncertain(self) -> None:
        transport = make_transport(responses=[(200, {}, b"\xff\xfe not json")])
        adapter = make_adapter(transport)
        with pytest.raises(UncertainTransportError) as excinfo:
            adapter.sync_status(
                FakeAccount(), variation_listing(external_listing_id="MLC0000000000")
            )
        assert excinfo.value.reason is UncertainReasonKind.MALFORMED_RESPONSE

    def test_read_listing_queries_authenticated_official_moderation_path(self) -> None:
        transport = make_transport(responses=[
            (200, {}, ITEM_OBSERVED),
            (200, {}, [{"name": "moderation_code", "id": 9, "wordings": [
                {"type": "REASON", "value": "title issue"}
            ]}]),
        ])
        result = make_adapter(transport).read_listing(
            FakeAccount(), variation_listing(external_listing_id="MLC0000000000")
        )
        assert result.values["moderation.query_status"] == "succeeded"
        assert result.values["moderation.0.reason"] == "title issue"
        assert transport.calls[1]["url"].endswith(
            "/moderations/last_moderation/MLC0000000000-ITM"
        )
        assert transport.calls[1]["headers"]["authorization"] == f"Bearer {FAKE_TOKEN}"

    def test_read_listing_empty_moderation_is_successful_no_reasons(self) -> None:
        transport = make_transport(responses=[(200, {}, ITEM_OBSERVED), (200, {}, [])])
        result = make_adapter(transport).read_listing(
            FakeAccount(), variation_listing(external_listing_id="MLC0000000000")
        )
        assert result.values["moderation.query_status"] == "succeeded"
        assert result.values["moderation.count"] == 0
        assert result.values["moderation.is_stale"] == 0
        assert not any(key.startswith("moderation.0.") for key in result.values)

    def test_unknown_moderation_programming_exception_is_not_swallowed(self, monkeypatch: Any) -> None:
        adapter = make_adapter(make_transport(responses=[(200, {}, ITEM_OBSERVED)]))

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("unexpected internal failure")

        monkeypatch.setattr(adapter._client, "get_last_moderation", boom)
        with pytest.raises(RuntimeError, match="unexpected internal failure"):
            adapter.read_listing(
                FakeAccount(), variation_listing(external_listing_id="MLC0000000000")
            )

    @pytest.mark.parametrize(
        ("response", "expected"),
        [
            ((403, {}, {"message": "private"}), "authentication"),
            ((404, {}, {"message": "private"}), "not_found"),
            ((200, {}, {"not": "a list"}), "malformed_response"),
        ],
    )
    def test_moderation_failure_does_not_discard_item_observation(
        self, response: Any, expected: str
    ) -> None:
        transport = make_transport(responses=[(200, {}, ITEM_OBSERVED), response])
        result = make_adapter(transport).read_listing(
            FakeAccount(), variation_listing(external_listing_id="MLC0000000000")
        )
        assert result.found is True and result.values["status"] == "paused"
        assert result.values["moderation.query_status"] == "failed"
        assert result.values["moderation.error_code"] == expected
        assert result.values["moderation.count"] == 0

    def test_moderation_timeout_is_independent_failure(self) -> None:
        class TimeoutOnSecondRequest(FakeHttpTransport):
            def request(self, method: str, url: str, *, headers: Mapping[str, str],
                        body_bytes: bytes | None, timeout_seconds: float | None = None) -> Any:
                if len(self.calls) == 1:
                    self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body_bytes})
                    raise TransportFailure(TransportFailureReason.TIMEOUT, "timeout")
                return super().request(method, url, headers=headers, body_bytes=body_bytes,
                                       timeout_seconds=timeout_seconds)

        transport = TimeoutOnSecondRequest(responses=[(200, {}, ITEM_OBSERVED)])
        result = make_adapter(transport).read_listing(
            FakeAccount(), variation_listing(external_listing_id="MLC0000000000")
        )
        assert result.found is True
        assert result.values["moderation.error_code"] == "timeout"


# ---------------------------------------------------------------------------
# 9. 发布后观测差异（发布后实际值核对）
# ---------------------------------------------------------------------------


class TestObservedPublication:
    def test_benign_divergences_are_data_not_failures(self) -> None:
        payload_doc = item_create_payload()
        payload_doc["attributes"].append(
            {"id": "EMPTY_GTIN_REASON", "value_name": "El producto no tiene codigo registrado"}
        )
        findings = rules.check_observed_publication(payload_doc, ITEM_OBSERVED)
        codes = {finding.code: finding for finding in findings}
        assert all(finding.ok for finding in findings)  # 发布成功；差异以数据呈现
        assert codes["observed_status"].ok
        assert "seller_package_auto_added" in codes
        assert "value_divergence" not in codes  # title 一致
        assert "gtin_not_observed" not in codes  # 未发送 GTIN → 不报差异

    def test_payload_gtin_absent_in_observed_flagged(self) -> None:
        payload_doc = item_create_payload()
        payload_doc["attributes"].append({"id": "GTIN", "value_name": "7800000000000"})
        findings = rules.check_observed_publication(payload_doc, ITEM_OBSERVED)
        assert any(finding.code == "gtin_not_observed" for finding in findings)

    def test_title_divergence_flagged(self) -> None:
        payload_doc = item_create_payload()
        payload_doc["title"] = "Otro titulo distinto"
        findings = rules.check_observed_publication(payload_doc, ITEM_OBSERVED)
        assert any(finding.code == "value_divergence" for finding in findings)

    def test_observed_values_are_scalar_only(self) -> None:
        values = rules.observed_item_values(ITEM_OBSERVED)
        for key, value in values.items():
            assert isinstance(value, (int, str))
            assert not isinstance(value, bool)


# ---------------------------------------------------------------------------
# 10. 图片计划（数量/变体图片/hero/回退 确定性规则）
# ---------------------------------------------------------------------------


class TestPicturePlan:
    def test_caps_and_hero_coverage(self) -> None:
        pictures = []
        for i in range(11):
            pictures.append(
                {"variant_key": "rojo", "sub_role": "hero" if i == 0 else "detail", "picture_id": f"p{i}"}
            )
        findings = rules.check_picture_plan(pictures)
        assert any(not finding.ok and finding.code == "variant_pictures_too_many" for finding in findings)

    def test_missing_hero_per_variant_fails(self) -> None:
        pictures = [
            {"variant_key": "rojo", "sub_role": "detail", "picture_id": "p1"},
            {"variant_key": "negro", "sub_role": "hero", "picture_id": "p2"},
        ]
        findings = rules.check_picture_plan(pictures)
        assert any(not finding.ok and finding.code == "variant_missing_hero" for finding in findings)
        assert any(
            finding.ok and finding.code == "pictures_fallback" for finding in findings
        ) or any(not finding.ok for finding in findings)

    def test_all_variant_pictures_fallback_advisory(self) -> None:
        pictures = [
            {"variant_key": "rojo", "sub_role": "hero", "picture_id": "p1"},
            {"variant_key": "negro", "sub_role": "hero", "picture_id": "p2"},
        ]
        findings = rules.check_picture_plan(pictures)
        assert all(finding.ok for finding in findings)
        assert any(finding.code == "pictures_fallback" for finding in findings)


# ---------------------------------------------------------------------------
# 11. 敏感泄漏端到端断言（token/secret 不出现在公开输出）
# ---------------------------------------------------------------------------


class TestNoLeakage:
    def _capture_error_outputs(self, exception: BaseException) -> str:
        parts = [str(exception)]
        if hasattr(exception, "message"):
            parts.append(str(exception.message))  # type: ignore[attr-defined]
        if hasattr(exception, "to_public"):
            parts.append(json.dumps(exception.to_public()))  # type: ignore[attr-defined]
        if hasattr(exception, "details"):
            parts.append(json.dumps(dict(exception.details)))  # type: ignore[attr-defined]
        return "\n".join(parts)

    def test_errors_never_echo_token(self) -> None:
        transport = make_transport(
            responses=[
                (500, {}, load_fixture("meli-error-500.json")),
                (500, {}, load_fixture("meli-error-500.json")),
            ]
        )
        adapter = make_adapter(transport)
        with pytest.raises(ChannelError) as excinfo:
            adapter.check_account(FakeAccount())
        assert FAKE_TOKEN not in self._capture_error_outputs(excinfo.value)

        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(
                FakeAccount(), variation_listing(), FakePayload(payload_bytes(item_create_payload()))
            )
        assert FAKE_TOKEN not in self._capture_error_outputs(excinfo.value)

    def test_transport_calls_carry_token_only_as_header(self) -> None:
        transport = make_transport(responses=[(200, {}, USERS_ME)])
        adapter = make_adapter(transport)
        adapter.check_account(FakeAccount())
        recorded_headers = transport.calls[0]["headers"]
        assert recorded_headers["authorization"] == f"Bearer {FAKE_TOKEN}"
        assert FAKE_TOKEN not in str(transport.calls[0]["body"])


# ---------------------------------------------------------------------------
# 12. Adapter 输入纪律（不决定组合/售价/库存/发布；只读输入对象）
# ---------------------------------------------------------------------------


class TestAdapterBoundary:
    def test_adapter_never_mutates_plan_or_payload(self) -> None:
        transport = make_transport(responses=[(200, {}, ITEM_CREATE_RESPONSE)])
        adapter = make_adapter(transport)
        plan = default_plan()
        listing = variation_listing()
        payload = FakePayload(payload_bytes(item_create_payload()))
        result = adapter.publish(FakeAccount(), listing, payload)
        assert result.external_listing_id == "MLC0000000000"
        # 输入对象没有被改写
        assert plan.content.category_id == "MLC412051"
        assert len(listing.members) == 2
        assert payload.payload_bytes == payload_bytes(item_create_payload())

    def test_wrong_channel_is_rejected(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        with pytest.raises(Exception):
            adapter.check_account(FakeAccount(channel="paris"))
        assert transport.calls == []

    def test_payload_guard_failures_are_deterministic_and_local(self) -> None:
        transport = make_transport()
        adapter = make_adapter(transport)
        doc = item_create_payload()
        doc["warranty"] = "x"
        seen_codes = []
        for _ in range(3):
            with pytest.raises(ChannelError) as excinfo:
                adapter.publish(
                    FakeAccount(), variation_listing(), FakePayload(payload_bytes(doc))
                )
            seen_codes.append(excinfo.value.code)
        assert seen_codes == ["warranty_forbidden", "warranty_forbidden", "warranty_forbidden"]
        assert transport.calls == []


# ---------------------------------------------------------------------------
# 13. CredentialFailure 边界（provider 缺失/抛错/非法 token；单次解析；零 HTTP）
# ---------------------------------------------------------------------------

# 假 secret/ref/path 哨兵（测试自造；非真实凭证）
SECRET_SENTINEL = "super-secret-value-7f3d9c"
SECRET_PATH_SENTINEL = "/srv/secrets/mercado/accounts/cred-ref-001/token"
LEAKING_PROVIDER_ERROR = RuntimeError(
    f"permission denied reading {SECRET_PATH_SENTINEL} "
    f"(secret={SECRET_SENTINEL}, ref=cred-ref-001)"
)

# 非法 token 代表性变体：非 str / 空值 / 纯空白 / 首尾空白 / 内部空白 /
# 控制字符 / header 注入 / 零宽格式符 / 超长
INVALID_TOKENS: list[Any] = [
    None,
    42,
    b"raw-token-bytes",
    "",
    "   ",
    " lead-space",
    "trail-space ",
    "inner token",
    "tab\there",
    "newline\nhere",
    "nul\x00here",
    "inject\r\nX-Evil: 1",
    "zero\u200bwidth",
    "T" * 600,
]


class StubTokenProvider:
    """可配 result/error 的计数 provider（测试自建；不读真实凭证）。"""

    def __init__(self, result: Any = FAKE_TOKEN, error: BaseException | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[str] = []

    def token_for(self, credential_ref: str) -> str:
        self.calls.append(credential_ref)
        if self._error is not None:
            raise self._error
        return self._result


def make_adapter_with(
    transport: FakeHttpTransport, provider: StubTokenProvider
) -> MercadoChannelAdapter:
    return MercadoChannelAdapter(
        transport=transport,
        token_provider=provider,
        api_base_url="https://api.mercadolibre.test",
    )


class TestCredentialFailureBoundary:
    @staticmethod
    def _error_outputs(exc: BaseException) -> str:
        parts = [str(exc), repr(exc)]
        if hasattr(exc, "message"):
            parts.append(str(exc.message))  # type: ignore[attr-defined]
        if hasattr(exc, "to_public"):
            parts.append(json.dumps(exc.to_public()))  # type: ignore[attr-defined]
        if hasattr(exc, "details"):
            parts.append(json.dumps(dict(exc.details)))  # type: ignore[attr-defined]
        return "\n".join(parts)

    # -- client 层：provider 缺失 / 抛错 / 非法 token → CredentialFailure -----

    def test_client_provider_missing_raises_credential_failure_no_http(self) -> None:
        transport = make_transport()
        client = MeliClient(
            transport=transport, api_base_url="https://api.mercadolibre.test"
        )
        with pytest.raises(CredentialFailure) as excinfo:
            client.get_current_user(credential_ref="cred-ref-001")
        assert excinfo.value.reason is CredentialFailureReason.PROVIDER_MISSING
        assert excinfo.value.message == "no credential provider is configured"
        assert transport.calls == []

    def test_client_provider_error_is_sanitized_no_http(self) -> None:
        transport = make_transport()
        provider = StubTokenProvider(error=LEAKING_PROVIDER_ERROR)
        client = MeliClient(
            transport=transport,
            token_provider=provider,
            api_base_url="https://api.mercadolibre.test",
        )
        with pytest.raises(CredentialFailure) as excinfo:
            client.post_item({}, credential_ref="cred-ref-001")
        error = excinfo.value
        assert error.reason is CredentialFailureReason.PROVIDER_ERROR
        # str/repr/message 不含底层异常携带的 secret/路径/ref/token
        output = self._error_outputs(error)
        assert SECRET_SENTINEL not in output
        assert SECRET_PATH_SENTINEL not in output
        assert "cred-ref-001" not in output
        assert FAKE_TOKEN not in output
        assert transport.calls == []  # 失败发生在 HTTP 发送之前
        assert provider.calls == ["cred-ref-001"]  # 每次认证请求只解析一次

    @pytest.mark.parametrize("bad_token", INVALID_TOKENS)
    def test_client_invalid_token_variants_raise_credential_failure(
        self, bad_token: Any
    ) -> None:
        transport = make_transport()
        provider = StubTokenProvider(result=bad_token)
        client = MeliClient(
            transport=transport,
            token_provider=provider,
            api_base_url="https://api.mercadolibre.test",
        )
        with pytest.raises(CredentialFailure) as excinfo:
            client.get_current_user(credential_ref="cred-ref-001")
        error = excinfo.value
        assert error.reason is CredentialFailureReason.INVALID_TOKEN
        assert error.message == "credential provider returned an invalid token"
        output = self._error_outputs(error)
        assert FAKE_TOKEN not in output
        assert transport.calls == []
        assert provider.calls == ["cred-ref-001"]  # 单次解析后即判定非法

    # -- check_account：CredentialFailure → authorized=false 安全结果 ----------

    def test_check_account_provider_missing_safe_result_no_http(self) -> None:
        transport = make_transport()
        adapter = MercadoChannelAdapter(
            transport=transport, api_base_url="https://api.mercadolibre.test"
        )
        result = adapter.check_account(FakeAccount())
        assert not result.ok
        assert not result.authorized
        assert result.message == "no credential provider is configured"
        assert transport.calls == []

    def test_check_account_provider_error_safe_result_no_http(self) -> None:
        transport = make_transport()
        provider = StubTokenProvider(error=LEAKING_PROVIDER_ERROR)
        adapter = make_adapter_with(transport, provider)
        result = adapter.check_account(FakeAccount())
        assert not result.ok
        assert not result.authorized
        assert result.message == "credential for the account is unavailable"
        assert SECRET_SENTINEL not in result.message
        assert SECRET_PATH_SENTINEL not in result.message
        assert transport.calls == []
        assert provider.calls == ["cred-ref-001"]  # 失败也只解析一次

    @pytest.mark.parametrize("bad_token", INVALID_TOKENS)
    def test_check_account_invalid_token_safe_result_no_http(self, bad_token: Any) -> None:
        transport = make_transport()
        adapter = make_adapter_with(transport, StubTokenProvider(result=bad_token))
        result = adapter.check_account(FakeAccount())
        assert not result.ok
        assert not result.authorized
        assert result.message == "credential for the account is unavailable"
        assert transport.calls == []

    # -- 单次解析（成功路径；check_account 不再预读 token） -------------------

    def test_check_account_resolves_token_exactly_once(self) -> None:
        transport = make_transport(responses=[(200, {}, USERS_ME)])
        provider = StubTokenProvider()
        adapter = make_adapter_with(transport, provider)
        result = adapter.check_account(FakeAccount())
        assert result.ok
        assert result.authorized
        assert provider.calls == ["cred-ref-001"]  # 不再 Adapter 预读 + client 再读
        assert len(transport.calls) == 1
        assert transport.calls[0]["headers"]["authorization"] == f"Bearer {FAKE_TOKEN}"

    def test_publish_resolves_token_exactly_once(self) -> None:
        transport = make_transport(responses=[(200, {}, ITEM_CREATE_RESPONSE)])
        provider = StubTokenProvider()
        adapter = make_adapter_with(transport, provider)
        result = adapter.publish(
            FakeAccount(), variation_listing(), FakePayload(payload_bytes(item_create_payload()))
        )
        assert result.external_listing_id == "MLC0000000000"
        assert provider.calls == ["cred-ref-001"]
        assert len(transport.calls) == 1

    def test_disabled_account_never_resolves_token(self) -> None:
        transport = make_transport()
        provider = StubTokenProvider()
        adapter = make_adapter_with(transport, provider)
        result = adapter.check_account(FakeAccount(status="disabled"))
        assert not result.authorized
        assert provider.calls == []
        assert transport.calls == []

    # -- 公开类目/属性请求：不解析 token、不发送 Authorization ---------------

    def test_public_category_queries_never_resolve_token_or_authorization(self) -> None:
        transport = make_transport(
            responses=[
                (200, {}, SEARCH_CANDIDATES),
                (200, {}, {"id": "MLC412051", "name": "Ponchos", "path_from_root": [
                    {"id": "MLC412051", "name": "Ponchos"}]}),
                (200, {}, {"id": "MLC111111", "name": "Chaquetas", "path_from_root": [
                    {"id": "MLC111111", "name": "Chaquetas"}]}),
                (200, {}, ATTRIBUTES_PONCHOS),
            ]
        )
        provider = StubTokenProvider()
        adapter = make_adapter_with(transport, provider)
        adapter.search_categories(FakeAccount(), "poncho")
        adapter.get_attribute_schema(FakeAccount(), "MLC412051")
        assert provider.calls == []
        assert transport.calls
        for call in transport.calls:
            assert "authorization" not in call["headers"]

    # -- publish/update/sync_status/read_listing：CredentialFailure →
    #    已分类 AUTHENTICATION ChannelError（Bridge 稳定映射 FAILED） ---------

    @pytest.mark.parametrize("operation", ["publish", "update", "sync_status", "read_listing"])
    def test_write_read_credential_failure_is_classified_no_http(self, operation: str) -> None:
        account = FakeAccount()
        listing = variation_listing(external_listing_id="MLC0000000000")
        transport = make_transport()
        provider = StubTokenProvider(error=LEAKING_PROVIDER_ERROR)
        adapter = make_adapter_with(transport, provider)
        with pytest.raises(ChannelError) as excinfo:
            if operation == "publish":
                adapter.publish(
                    account, listing, FakePayload(payload_bytes(item_create_payload()))
                )
            elif operation == "update":
                adapter.update(
                    account, listing, FakePayload(payload_bytes(item_update_payload()))
                )
            elif operation == "sync_status":
                adapter.sync_status(account, listing)
            else:
                adapter.read_listing(account, listing)
        error = excinfo.value
        assert error.kind is ChannelFailureKind.AUTHENTICATION
        assert error.scope is ErrorScope.GLOBAL
        assert error.to_public()["kind"] == "authentication"
        assert error.message == "credential for the account is unavailable"
        output = self._error_outputs(error)
        assert SECRET_SENTINEL not in output
        assert SECRET_PATH_SENTINEL not in output
        assert "cred-ref-001" not in output
        assert FAKE_TOKEN not in output
        assert transport.calls == []  # 零 HTTP；不自动重试
        assert provider.calls == ["cred-ref-001"]  # 每次认证请求恰好一次

    def test_credential_failure_is_not_uncertain_or_unknown(self) -> None:
        # CredentialFailure 不落入 UncertainTransportError/未知异常：publish 抛出的
        # 必须是已分类 ChannelError（scope global → Bridge FAILED）
        transport = make_transport()
        adapter = make_adapter_with(transport, StubTokenProvider(result="  "))
        with pytest.raises(ChannelError) as excinfo:
            adapter.publish(
                FakeAccount(), variation_listing(), FakePayload(payload_bytes(item_create_payload()))
            )
        assert excinfo.value.kind is ChannelFailureKind.AUTHENTICATION
        assert not isinstance(excinfo.value, UncertainTransportError)

def test_size_grid_schema_returns_real_rows_and_filters() -> None:
    category = dict(CATEGORY_PONCHOS)
    category["id"] = "MLC158467"
    category["settings"] = {"catalog_domain": "MLC-T_SHIRTS"}
    attrs = [dict(item) for item in ATTRIBUTES_PONCHOS]
    chart = {
        "id": 123456,
        "names": {"MLC": "Tabla Camisola"},
        "domain_id": "T_SHIRTS",
        "site_id": "MLC",
        "measure_type": "BODY_MEASURE",
        "attributes": [{"id": "GENDER", "values": [{"name": "Mujer"}]}],
        "rows": [{"id": "123456:1", "attributes": [
            {"id": "SIZE", "values": [{"name": "M"}]},
            {"id": "FILTRABLE_SIZE", "values": [{"name": "M"}]},
            {"id": "CHEST_CIRCUMFERENCE_FROM", "values": [{"struct": {"number": 81, "unit": "cm"}}]},
        ]}],
    }
    transport = make_transport(responses=[
        (200, {}, category), (200, {}, attrs),
        (200, {}, {"domains": [{"domain_id": "MLC-T_SHIRTS"}]}),
        (200, {}, {"id": 77}), (200, {}, {"charts": [chart]}),
    ])
    result = make_adapter(transport).get_size_grid_schema(FakeAccount(), "MLC158467", "Mujer")
    assert isinstance(result, SizeGridResult)
    assert result.enabled is True
    assert result.required is True
    assert result.grids[0].rows[0].row_id == "123456:1"
    assert result.grids[0].rows[0].measurements["CHEST_CIRCUMFERENCE_FROM"] == "81 cm"


def test_attribute_schema_preserves_custom_value_contract() -> None:
    transport = make_transport(responses=[(200, {}, [{
        "id": "MATERIAL", "value_type": "string",
        "tags": {"required": False, "allow_custom_value": True},
        "values": [{"id": "1", "name": "Algodon"}],
    }])])
    result = make_adapter(transport).get_attribute_schema(FakeAccount(), "MLC158467")
    attribute = result.attributes[0]
    assert attribute.value_type == "string"
    assert attribute.allow_custom_value is True
    assert attribute.to_public()["allow_custom_value"] is True


def test_attribute_schema_preserves_official_metadata_without_changing_domain() -> None:
    transport = make_transport(responses=[(200, {}, [{
        "id": "LENGTH", "name": "Largo", "value_type": "number_unit",
        "tags": {"allow_custom_value": True},
        "values": [{"id": "SHORT", "name": "Corto"}],
        "allowed_units": [{"id": "cm", "name": "cm"}, {"id": "mm", "name": "mm"}],
        "default_unit": "cm", "value_max_length": 24,
    }, {
        "id": "WIDTH", "name": " ", "value_type": "number_unit",
        "allowed_units": [{"name": "missing id"}], "default_unit": [], "value_max_length": True,
    }])])
    attributes = make_adapter(transport).get_attribute_schema(FakeAccount(), "MLC158467").attributes
    attribute = attributes[0]
    assert attribute.name == "Largo"
    assert attribute.domain == ("Corto",)
    assert [item.to_public() for item in attribute.value_labels] == [
        {"value_id": "SHORT", "label": "Corto"}
    ]
    assert attribute.allowed_units == ("cm", "mm")
    assert attribute.default_unit == "cm"
    assert attribute.value_max_length == 24
    public = attribute.to_public()
    assert public["domain"] == ["Corto"]
    assert public["allowed_units"] == ["cm", "mm"]
    assert public["value_max_length"] == 24
    # 坏可选字段被忽略，核心类目属性仍在结果中。
    assert attributes[1].attribute_id == "WIDTH"
    assert attributes[1].name is None
    assert attributes[1].allowed_units is None
    assert attributes[1].default_unit is None
    assert attributes[1].value_max_length is None


@pytest.mark.parametrize("wrong", [{"domain_id": "SHOES"}, {"site_id": "MLA"}])
def test_size_grid_query_rejects_other_context(wrong) -> None:
    chart = {"id": "123", "domain_id": "T_SHIRTS", "site_id": "MLC", "names": {"MLC": "Fixture"}, "rows": [], **wrong}
    transport = make_transport(responses=[
        (200, {}, {"id": "MLC158467", "settings": {"catalog_domain": "MLC-T_SHIRTS"}}),
        (200, {}, []), (200, {}, {"domains": [{"domain_id": "MLC-T_SHIRTS"}]}),
        (200, {}, {"id": 77}), (200, {}, chart),
    ])
    with pytest.raises(ChannelError) as error:
        make_adapter(transport).get_size_grid_schema(FakeAccount(), "MLC158467", grid_id="123")
    assert error.value.code == "size_grid_context_mismatch"


def test_size_grid_query_does_not_invent_missing_row_id() -> None:
    chart = {"id": "123", "domain_id": "OTHER", "site_id": "MLC", "names": {"MLC": "Fixture"},
             "rows": [{"attributes": [{"id": "SIZE", "values": [{"name": "M"}]}]}]}
    transport = make_transport(responses=[
        (200, {}, {"id": "MLC99999", "settings": {"catalog_domain": "MLC-OTHER"}}),
        (200, {}, [{"id": "SIZE", "tags": {"allow_variations": True}}]),
        (200, {}, {"domains": [{"domain_id": "MLC-OTHER"}]}),
        (200, {}, {"id": 77}), (200, {}, chart),
    ])
    result = make_adapter(transport).get_size_grid_schema(FakeAccount(), "MLC99999", grid_id="123")
    assert result.enabled is True
    assert result.required is False  # capability alone is not a requirement
    assert result.grids[0].rows == ()


def test_confirmed_category_grid_requirement_reaches_schema() -> None:
    transport = make_transport(responses=[(200, {}, [
        {"id": "SIZE_GRID_ID", "tags": {}},
        {"id": "SIZE_GRID_ROW_ID", "tags": {"read_only": True}},
    ])])
    attrs = make_adapter(transport).get_attribute_schema(FakeAccount(), "MLC158467").attributes
    assert all(attr.required for attr in attrs)
    assert attrs[1].read_only is True


def test_size_grid_rows_cover_every_member_even_when_entry_absent() -> None:
    from mercado_ops.adapters.v2 import rules
    plan = FakePlan(members=(FakePlanMember("SKU-1", "a"), FakePlanMember("SKU-2", "b")),
                    content=FakeContent(category_id="MLC158467", attributes={"SIZE_GRID_ID": "123"},
                                        variation_attributes={"SKU-1": {"SIZE_GRID_ROW_ID": "123:1"}}))
    findings = rules.check_size_chart_requirement(plan, {"id": "MLC158467"}, [{"id": "SIZE", "tags": {"allow_variations": True}}])
    assert any(not row.ok and row.code == "size_grid_row_missing" and row.internal_sku == "SKU-2" for row in findings)

@pytest.mark.parametrize("category,grid", [("MLC158467/../users", "123"), ("MLC158467", "123?x=1"), ("MLC158467", "../123")])
def test_size_grid_query_rejects_path_components_before_http(category, grid) -> None:
    transport = make_transport()
    with pytest.raises(ChannelError):
        make_adapter(transport).get_size_grid_schema(FakeAccount(), category, grid_id=grid)
    assert transport.calls == []

@pytest.mark.parametrize('attribute_id', ['SELLER_PACKAGE_WIDTH', 'SELLER_PACKAGE_LENGTH', 'SELLER_PACKAGE_HEIGHT', 'SELLER_PACKAGE_WEIGHT'])
@pytest.mark.parametrize('extra,blocked', [({}, False), ({'read_only': True}, True), ({'fixed': True}, True)])
def test_seller_package_hidden_is_not_write_protection(attribute_id, extra, blocked):
    raw = [{'id': attribute_id, 'name': attribute_id, 'value_type': 'number_unit',
            'tags': {'hidden': True, **extra}}]
    assert (attribute_id in rules.fixed_attribute_ids(raw)) is blocked
    schema = make_adapter(make_transport(responses=[(200, {}, raw)])).get_attribute_schema(FakeAccount(), 'MLC412499')
    assert schema.attributes[0].read_only is blocked
    plan = default_plan(content=FakeContent(category_id='MLC412499', title='Test', description='Test', attributes={attribute_id: '246 g' if attribute_id.endswith('WEIGHT') else '8 cm'}))
    findings = rules.check_required_attributes(plan, raw)
    assert any(f.code == 'fixed_attribute_conflict' for f in findings) is blocked

@pytest.mark.parametrize('attribute_id', ['SELLER_PACKAGE_DATA_SOURCE', 'PACKAGE_WIDTH', 'OTHER_HIDDEN'])
def test_other_hidden_attributes_remain_protected(attribute_id):
    assert rules.fixed_attribute_ids([{'id': attribute_id, 'tags': {'hidden': True}}]) == (attribute_id,)
