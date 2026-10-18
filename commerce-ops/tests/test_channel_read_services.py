"""S6-05D ChannelReadServices 定向测试（先写后实现；只使用 fake Bridge + fake Store）。

覆盖（对应任务验收标准）：

- **严格注册/分派**：channel→Bridge 注册表（token 字符串或 ``Channel`` 均归一）；
  构造期拒绝重复注册、key 与 Bridge 固定渠道漂移、非 Bridge 值、缺 Port 的
  SnapshotStore；请求 channel 未注册 / account-listing 身份漂移 fail-closed，
  零 Adapter / 零 Store 访问；repr/public 错误不含 credential_ref 与 config 内容。
- **账号轻量检查**：每次恰调用一次 ``adapter.check_account``；已分类失败与传输
  失败归一为 ``ok=False`` 的安全 ``AccountCheckResult``（不抛异常、不自动重试）；
  未知编程异常与坏返回类型原样传播（fail-closed）。
- **类目搜索 / 属性 schema**：每次恰调用一次对应 Adapter 方法；返回平台冻结
  DTO；已分类失败/传输失败转换为稳定安全 ``CommerceOpsError``（固定文案 + 稳定
  field/reason，不回显渠道正文/secret）；未知异常原样传播；结果从不接触
  SnapshotStore（不缓存为实时）。
- **单 Listing 实时读取**：每次恰调用一次 ``adapter.read_listing``；成功构造
  ObservedSnapshot 并经 ``SnapshotStore.put`` 恰一次保存后返回 succeeded/current，
  快照身份与请求严格一致；失败（已分类/传输/渠道确认目标不存在）读取
  ``SnapshotStore.get`` 至多一次并返回 failed + 安全 ChannelError + stale 历史或
  None——绝不伪装实时、不自动重试。
- **fail-closed 守卫**：Listing 无外部 ID、Adapter 外部 ID 漂移、观测值敏感命名
  （含大小写/分隔变体）→ 稳定拒绝且零写入/零读取历史；坏返回类型与未知异常传播。
- **Port 结构兼容**：``SnapshotStore`` runtime_checkable；结构 conform 的
  put/get 实现 isinstance 通过，缺方法/任意对象不通过。

只使用显式构造的 fake；不导入渠道包、不访问网络、不读写正式运行态/secrets。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from commerce_ops.adapters.channel import ChannelAdapterBridge, ChannelReadServices, SnapshotStore
from commerce_ops.application.channel.accounts import Channel, ChannelAccount
from commerce_ops.application.channel.adapter import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategorySearchResult,
)
from commerce_ops.application.channel.listings import ChannelListing, ListingMember
from commerce_ops.application.channel.snapshots import ChannelQueryResult, ObservedSnapshot, QueryStatus
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.web.api.channel import (
    ChannelAccountCheckService,
    ChannelCatalogService,
    ChannelListingLiveQueryService,
)

_AWARE = datetime(2026, 9, 7, 12, 0, 0, tzinfo=timezone.utc)
_TS = _AWARE.isoformat()
_QUERY_AT = datetime(2026, 9, 7, 13, 0, 0, tzinfo=timezone.utc)


def t(seconds: int = 0) -> datetime:
    base = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    return base + timedelta(seconds=seconds)


def make_account(
    channel: Channel = Channel.MERCADO_LIBRE,
    key: str = "ml-main-01",
    **overrides: object,
) -> ChannelAccount:
    defaults: dict[str, object] = {
        "channel": channel,
        "channel_account_key": key,
        "display_name": "Tienda Principal",
        "credential_ref": "cred-ref-001",
        "config_profile": {"listing_type_id": "gold_pro"},
        "created_at": t(0),
    }
    defaults.update(overrides)
    return ChannelAccount(**defaults)  # type: ignore[arg-type]


def make_listing(
    channel: Channel = Channel.MERCADO_LIBRE,
    *,
    account_key: str = "ml-main-01",
    listing_key: str = "L-1",
    external_listing_id: str | None = "EXT-1",
    created_sec: int = 10,
) -> ChannelListing:
    return ChannelListing(
        listing_key=listing_key,
        channel=channel,
        channel_account_key=account_key,
        listing_mode="one_listing_with_variations",
        members=(
            ListingMember(
                member_key="m-1",
                product_key="prod-1",
                variant_key="var-1",
                internal_sku="sku-1",
            ),
        ),
        product_key="prod-1",
        source_revision_id="rev-1",
        created_from_plan_id="plan-1",
        created_by="alice",
        created_at=t(created_sec),
        external_listing_id=external_listing_id,
    )


# ---------------------------------------------------------------------------
# fake 渠道结果 / 异常 / Adapter（同 test_channel_adapter_bridges 形状）
# ---------------------------------------------------------------------------


class ChannelResult:
    """一个带 ``to_public()`` 的镜像-like 结果。"""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = doc

    def to_public(self) -> dict[str, Any]:
        return dict(self._doc)


class FakeClassifiedError(Exception):
    """fake 已分类失败（同渠道包 ChannelError 公开结构）。"""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = doc
        super().__init__("opaque channel failure body")

    def to_public(self) -> dict[str, Any]:
        return dict(self._doc)


class FakeTransportError(Exception):
    """fake 不确定传输失败（同渠道包传输异常结构）。"""

    def __init__(self, doc: dict[str, Any]) -> None:
        self._doc = doc
        super().__init__("opaque transport body")

    def to_public(self) -> dict[str, Any]:
        return dict(self._doc)


def _read_docs() -> dict[str, dict[str, Any]]:
    return {
        "check_account": {
            "ok": True,
            "authorized": True,
            "credential_expires_at": _TS,
            "message": "credential is valid",
        },
        "search_categories": {
            "search_term": "zapatos",
            "candidates": [{"category_id": "MLC1144", "name": "Zapatos"}],
            "searched_at": _TS,
        },
        "get_attribute_schema": {
            "category_id": "MLC1144",
            "attributes": [{"attribute_id": "BRAND", "required": True, "domain": None}],
            "retrieved_at": _TS,
        },
        "read_listing": {
            "found": True,
            "external_listing_id": "EXT-1",
            "observed_at": _TS,
            "values": {"channel_status": "active", "price_clp": 10990, "available_units": 3},
        },
    }


class FakeReadAdapter:
    """8 方法面齐全的 fake Adapter（写方法不存在语义，只读方法返回镜像 doc）。"""

    def __init__(self, docs: dict[str, dict[str, Any]] | None = None) -> None:
        self._docs = docs if docs is not None else _read_docs()
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def _ok(self, name: str, args: tuple[Any, ...]) -> ChannelResult:
        self.calls.append((name, args))
        return ChannelResult(self._docs[name])

    def _raise(self, name: str, args: tuple[Any, ...], error: BaseException) -> None:
        """记录一次已尝试的渠道调用后再抛（真实 Adapter 也是先尝试后失败）。"""
        self.calls.append((name, args))
        raise error

    def check_account(self, account: ChannelAccount) -> ChannelResult:
        return self._ok("check_account", (account,))

    def search_categories(self, account: ChannelAccount, search_term: str) -> ChannelResult:
        return self._ok("search_categories", (account, search_term))

    def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> ChannelResult:
        return self._ok("get_attribute_schema", (account, category_id))

    def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
        return self._ok("read_listing", (account, listing))

    def preflight(self, account: ChannelAccount, plan: object) -> ChannelResult:
        raise NotImplementedError("write-path methods are not part of the read services")

    def publish(self, account: ChannelAccount, listing: object, payload: object) -> ChannelResult:
        raise NotImplementedError("write-path methods are not part of the read services")

    def update(self, account: ChannelAccount, listing: object, payload: object) -> ChannelResult:
        raise NotImplementedError("write-path methods are not part of the read services")

    def sync_status(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
        raise NotImplementedError("write-path methods are not part of the read services")


class FakeSnapshotStore:
    """内存版 SnapshotStore（结构 conform：put/get；记录调用次数与入参）。"""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], ObservedSnapshot] = {}
        self.put_calls: list[ObservedSnapshot] = []
        self.get_calls: list[tuple[str, str]] = []

    def put(self, snapshot: ObservedSnapshot) -> ObservedSnapshot:
        self.put_calls.append(snapshot)
        self.rows[(snapshot.channel_account_key, snapshot.listing_key)] = snapshot
        return snapshot

    def get(self, channel_account_key: str, listing_key: str) -> ObservedSnapshot | None:
        self.get_calls.append((channel_account_key, listing_key))
        return self.rows.get((channel_account_key, listing_key))


def make_bridge(
    adapter: FakeReadAdapter,
    channel: Channel | str = Channel.MERCADO_LIBRE,
) -> ChannelAdapterBridge:
    return ChannelAdapterBridge(
        adapter=adapter,
        channel=channel,
        failure_types=(FakeClassifiedError,),
        transport_types=(FakeTransportError,),
    )


def make_service(
    adapters: dict[Channel | str, ChannelAdapterBridge] | None = None,
    store: FakeSnapshotStore | None = None,
    *,
    now: Any = None,
) -> ChannelReadServices:
    if adapters is None:
        adapters = {
            Channel.MERCADO_LIBRE: make_bridge(FakeReadAdapter(), Channel.MERCADO_LIBRE),
            Channel.PARIS: make_bridge(FakeReadAdapter(), Channel.PARIS),
        }
    return ChannelReadServices(
        adapters=adapters,  # type: ignore[arg-type]
        snapshot_store=store if store is not None else FakeSnapshotStore(),
        now=now if now is not None else lambda: _QUERY_AT,
    )


def _classified(kind: str, message: str = "channel rejected the request") -> FakeClassifiedError:
    return FakeClassifiedError(
        {"kind": kind, "message": message, "occurred_at": _TS}
    )


# ---------------------------------------------------------------------------
# 1. 注册/分派：Mercado/Paris、token 归一、构造期 fail-closed
# ---------------------------------------------------------------------------


def test_registry_accepts_channel_and_token_keys_and_dispatches_both() -> None:
    ml_adapter = FakeReadAdapter()
    paris_adapter = FakeReadAdapter()
    service = ChannelReadServices(
        adapters={
            Channel.MERCADO_LIBRE: make_bridge(ml_adapter, Channel.MERCADO_LIBRE),
            "paris": make_bridge(paris_adapter, Channel.PARIS),
        },
        snapshot_store=FakeSnapshotStore(),
        now=lambda: _QUERY_AT,
    )
    ml = make_account()
    pa = make_account(channel=Channel.PARIS, key="par-01")
    result_ml = service.check_account(ml)
    result_paris = service.check_account(pa)
    assert isinstance(result_ml, AccountCheckResult) and result_ml.ok is True
    assert isinstance(result_paris, AccountCheckResult) and result_paris.ok is True
    # 各自恰调用一次且命中对应 Adapter（平台对象原样透传）。
    assert [name for name, _ in ml_adapter.calls] == ["check_account"]
    assert [name for name, _ in paris_adapter.calls] == ["check_account"]
    assert ml_adapter.calls[0][1][0] is ml
    assert paris_adapter.calls[0][1][0] is pa


def test_unregistered_channel_account_fails_closed_without_calls() -> None:
    adapter = FakeReadAdapter()
    service = ChannelReadServices(
        adapters={Channel.MERCADO_LIBRE: make_bridge(adapter, Channel.MERCADO_LIBRE)},
        snapshot_store=FakeSnapshotStore(),
    )
    with pytest.raises(ConfigurationError) as excinfo:
        service.check_account(make_account(channel=Channel.PARIS, key="par-01"))
    assert excinfo.value.details == {"field": "channel", "reason": "not_registered"}
    assert adapter.calls == []
    # repr/public 错误不含 credential_ref 或 config 内容。
    for text in (str(excinfo.value), repr(excinfo.value), str(excinfo.value.to_public())):
        assert "cred-ref-001" not in text
        assert "gold_pro" not in text


@pytest.mark.parametrize(
    "bad_registry",
    [
        {"walmart": make_bridge(FakeReadAdapter(), Channel.MERCADO_LIBRE)},
        {"mercado_libre ": make_bridge(FakeReadAdapter(), Channel.MERCADO_LIBRE)},
        {7: make_bridge(FakeReadAdapter(), Channel.MERCADO_LIBRE)},  # type: ignore[dict-item]
    ],
)
def test_unknown_registration_key_rejected_at_construction(bad_registry: object) -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        ChannelReadServices(adapters=bad_registry, snapshot_store=FakeSnapshotStore())  # type: ignore[arg-type]
    assert excinfo.value.details["reason"] in ("unsupported_channel", "invalid_type")


def test_registration_key_drift_from_bridge_channel_rejected() -> None:
    drift = {Channel.PARIS: make_bridge(FakeReadAdapter(), Channel.MERCADO_LIBRE)}
    with pytest.raises(ConfigurationError) as excinfo:
        ChannelReadServices(adapters=drift, snapshot_store=FakeSnapshotStore())  # type: ignore[arg-type]
    assert excinfo.value.details == {"field": "adapter", "reason": "channel_mismatch"}


def test_duplicate_registration_rejected() -> None:
    bridge = make_bridge(FakeReadAdapter(), Channel.MERCADO_LIBRE)

    class _DuplicateMapping(Mapping[Channel | str, ChannelAdapterBridge]):
        """同一归一渠道以不同 key 形式出现两次（普通 dict 会因 StrEnum==str 去重）。"""

        def __getitem__(self, key: Channel | str) -> ChannelAdapterBridge:
            return bridge

        def __iter__(self):
            return iter(("mercado_libre", Channel.MERCADO_LIBRE))

        def __len__(self) -> int:
            return 2

    with pytest.raises(ConfigurationError) as excinfo:
        ChannelReadServices(adapters=_DuplicateMapping(), snapshot_store=FakeSnapshotStore())
    assert excinfo.value.details == {"field": "channel", "reason": "duplicate_registration"}


def test_non_bridge_adapter_value_and_bad_store_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as excinfo:
        ChannelReadServices(
            adapters={Channel.MERCADO_LIBRE: object()},  # type: ignore[dict-item]
            snapshot_store=FakeSnapshotStore(),
        )
    assert excinfo.value.details == {"field": "adapter", "reason": "invalid_type"}

    with pytest.raises(InvalidArgumentError) as excinfo2:
        ChannelReadServices(
            adapters={Channel.MERCADO_LIBRE: make_bridge(FakeReadAdapter())},
            snapshot_store=object(),  # type: ignore[arg-type]
        )
    assert excinfo2.value.details == {"field": "snapshot_store", "reason": "missing_method"}


# ---------------------------------------------------------------------------
# 2. 账号轻量检查：恰一次调用；已分类/传输失败 → ok=False；未知传播
# ---------------------------------------------------------------------------


def test_check_account_success_single_call_frozen_result() -> None:
    adapter = FakeReadAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    account = make_account()
    result = service.check_account(account)
    assert type(result) is AccountCheckResult
    assert result.ok is True and result.authorized is True
    assert result.credential_expires_at == _AWARE
    assert [name for name, _ in adapter.calls] == ["check_account"]
    assert adapter.calls[0][1] == (account,)


@pytest.mark.parametrize(
    ("kind", "authorized", "expected_text"),
    [
        # 只有 authentication 类失败才宣称未授权；其余保持 authorized=True。
        ("authentication", False, "not authorized"),
        ("account", True, "is not usable"),
        ("rate_limit", True, "rate limiting"),
        ("channel_unavailable", True, "is unavailable"),
    ],
)
def test_check_account_classified_failure_is_safe_ok_false(
    kind: str, authorized: bool, expected_text: str
) -> None:
    class FailingAdapter(FakeReadAdapter):
        def check_account(self, account: ChannelAccount) -> ChannelResult:
            self._raise("check_account", (account,), _classified(kind))


    adapter = FailingAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    result = service.check_account(make_account())
    assert type(result) is AccountCheckResult
    assert result.ok is False
    assert result.authorized is authorized
    assert result.credential_expires_at is None
    assert expected_text in result.message
    # 安全公开面：不携带 opaque 渠道正文 / credential_ref / config 内容。
    for text in (str(result), repr(result)):
        assert "opaque" not in text
        assert "cred-ref-001" not in text
        assert "gold_pro" not in text
    # 恰一次、不自动重试。
    assert [name for name, _ in adapter.calls] == ["check_account"]


def test_check_account_transport_failure_keeps_authorized_true() -> None:
    class TransportAdapter(FakeReadAdapter):
        def check_account(self, account: ChannelAccount) -> ChannelResult:
            self._raise(
                "check_account",
                (account,),
                FakeTransportError({"reason": "timeout", "occurred_at": _TS}),
            )


    adapter = TransportAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    result = service.check_account(make_account())
    assert type(result) is AccountCheckResult
    assert result.ok is False
    assert result.authorized is True  # 传输失败不错误宣称未授权
    assert "could not be reached" in result.message
    assert [name for name, _ in adapter.calls] == ["check_account"]


def test_check_account_unknown_exception_propagates_untouched() -> None:
    boom = RuntimeError("programming boom")

    class BoomAdapter(FakeReadAdapter):
        def check_account(self, account: ChannelAccount) -> ChannelResult:
            raise boom

    service = make_service({Channel.MERCADO_LIBRE: make_bridge(BoomAdapter())})
    with pytest.raises(RuntimeError) as excinfo:
        service.check_account(make_account())
    assert excinfo.value is boom


def test_check_account_bad_return_type_propagates() -> None:
    class BadAdapter(FakeReadAdapter):
        def check_account(self, account: ChannelAccount) -> int:
            return 42  # 无 to_public()

    service = make_service({Channel.MERCADO_LIBRE: make_bridge(BadAdapter())})
    with pytest.raises(TypeError):
        service.check_account(make_account())


# ---------------------------------------------------------------------------
# 3. 类目搜索 / 属性 schema：冻结 DTO、恰一次、失败 → 稳定 CommerceOpsError
# ---------------------------------------------------------------------------


def test_search_categories_success_frozen_dto_single_call() -> None:
    adapter = FakeReadAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    account = make_account()
    result = service.search_categories(account, "zapatos")
    assert type(result) is CategorySearchResult
    assert result.candidates[0].category_id == "MLC1144"
    assert result.searched_at.tzinfo is not None
    assert adapter.calls == [("search_categories", (account, "zapatos"))]


def test_get_attribute_schema_success_frozen_dto_single_call() -> None:
    adapter = FakeReadAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    account = make_account()
    result = service.get_attribute_schema(account, "MLC1144")
    assert type(result) is AttributeSchemaResult
    assert result.category_id == "MLC1144"
    assert adapter.calls == [("get_attribute_schema", (account, "MLC1144"))]


@pytest.mark.parametrize(
    ("kind", "error_type", "details"),
    [
        ("authentication", ConfigurationError, {"field": "channel", "reason": "credential_unavailable"}),
        ("account", ConfigurationError, {"field": "channel", "reason": "credential_unavailable"}),
        ("rate_limit", InvalidStateError, {"field": "channel", "reason": "rate_limited"}),
        ("channel_unavailable", InvalidStateError, {"field": "channel", "reason": "channel_unavailable"}),
    ],
)
def test_search_classified_failure_becomes_stable_commerce_ops_error(
    kind: str, error_type: type[object], details: dict[str, str]
) -> None:
    class FailingAdapter(FakeReadAdapter):
        def search_categories(self, account: ChannelAccount, search_term: str) -> ChannelResult:
            self._raise("search_categories", (account, search_term), _classified(kind))


    adapter = FailingAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    with pytest.raises(error_type) as excinfo:  # type: ignore[arg-type]
        service.search_categories(make_account(), "zapatos")
    assert excinfo.value.details == details
    for text in (str(excinfo.value), repr(excinfo.value), str(excinfo.value.to_public())):
        assert "opaque" not in text
        assert "cred-ref-001" not in text
        assert "gold_pro" not in text
    # 恰一次、不重试；结果不缓存为实时（零 Store 访问）。
    assert [name for name, _ in adapter.calls] == ["search_categories"]


def test_schema_classified_failure_becomes_stable_error_single_call() -> None:
    class FailingAdapter(FakeReadAdapter):
        def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> ChannelResult:
            self._raise(
                "get_attribute_schema", (account, category_id), _classified("channel_unavailable")
            )


    adapter = FailingAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    with pytest.raises(InvalidStateError) as excinfo:
        service.get_attribute_schema(make_account(), "MLC1144")
    assert excinfo.value.details == {"field": "channel", "reason": "channel_unavailable"}
    assert adapter.calls == [("get_attribute_schema", (make_account(), "MLC1144"))]


def test_catalog_transport_failure_becomes_stable_error_single_call() -> None:
    class TransportAdapter(FakeReadAdapter):
        def search_categories(self, account: ChannelAccount, search_term: str) -> ChannelResult:
            self._raise(
                "search_categories",
                (account, search_term),
                FakeTransportError({"reason": "disconnect", "occurred_at": _TS}),
            )


    adapter = TransportAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    with pytest.raises(InvalidStateError) as excinfo:
        service.search_categories(make_account(), "zapatos")
    assert excinfo.value.details == {"field": "channel", "reason": "channel_unavailable"}
    assert "could not be reached" in str(excinfo.value)
    assert adapter.calls == [("search_categories", (make_account(), "zapatos"))]


def test_catalog_failures_never_touch_snapshot_store() -> None:
    """类目查询失败/成功都不读不写快照缓存（不缓存为实时）。"""
    store = FakeSnapshotStore()

    class FailingAdapter(FakeReadAdapter):
        def search_categories(self, account: ChannelAccount, search_term: str) -> ChannelResult:
            raise _classified("channel_unavailable")

    class BoomAdapter(FakeReadAdapter):
        def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> ChannelResult:
            raise RuntimeError("boom")

    service = make_service({Channel.MERCADO_LIBRE: make_bridge(FailingAdapter())}, store=store)
    with pytest.raises(InvalidStateError):
        service.search_categories(make_account(), "x")
    assert store.put_calls == [] and store.get_calls == []

    service2 = make_service({Channel.MERCADO_LIBRE: make_bridge(BoomAdapter())}, store=store)
    with pytest.raises(RuntimeError):
        service2.get_attribute_schema(make_account(), "MLC1144")
    assert store.put_calls == [] and store.get_calls == []


def test_catalog_unknown_exception_propagates_untouched() -> None:
    boom = RuntimeError("catalog boom")

    class BoomAdapter(FakeReadAdapter):
        def search_categories(self, account: ChannelAccount, search_term: str) -> ChannelResult:
            raise boom

    service = make_service({Channel.MERCADO_LIBRE: make_bridge(BoomAdapter())})
    with pytest.raises(RuntimeError) as excinfo:
        service.search_categories(make_account(), "zapatos")
    assert excinfo.value is boom


def test_catalog_bad_return_type_propagates() -> None:
    class BadAdapter(FakeReadAdapter):
        def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> int:
            return 7

    service = make_service({Channel.MERCADO_LIBRE: make_bridge(BadAdapter())})
    with pytest.raises(TypeError):
        service.get_attribute_schema(make_account(), "MLC1144")


# ---------------------------------------------------------------------------
# 4. read_listing 成功：恰一次调用、快照保存、身份一致、succeeded/current
# ---------------------------------------------------------------------------


def test_read_listing_success_saves_snapshot_once_and_returns_current() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    account = make_account()
    listing = make_listing(external_listing_id="EXT-1")
    result = service.read_listing(account, listing)
    assert type(result) is ChannelQueryResult
    assert result.query_status is QueryStatus.SUCCEEDED
    assert result.is_current is True and result.snapshot_is_stale is False
    assert result.failure is None
    # 快照身份与请求严格一致（不读 adapter 的外部 ID / 账号字段来构造身份）。
    snapshot = result.snapshot
    assert snapshot is not None
    assert snapshot.listing_key == listing.listing_key
    assert snapshot.channel_account_key == account.channel_account_key
    assert snapshot.channel is Channel.MERCADO_LIBRE
    assert snapshot.external_listing_id == "EXT-1"
    assert snapshot.observed_at == _AWARE
    assert snapshot.values == {"channel_status": "active", "price_clp": 10990, "available_units": 3}
    # put 恰一次且为同一对象；失败路径从不触发。
    assert store.put_calls == [snapshot]
    assert store.get_calls == []
    # adapter 恰一次。
    assert [name for name, _ in adapter.calls] == ["read_listing"]
    assert adapter.calls[0][1] == (account, listing)


def test_read_listing_second_read_refreshes_cache() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    account = make_account()
    listing = make_listing(external_listing_id="EXT-1")
    first = service.read_listing(account, listing)
    second = service.read_listing(account, listing)
    assert first.snapshot is not None and second.snapshot is not None
    assert store.rows == {(account.channel_account_key, listing.listing_key): second.snapshot}
    assert store.put_calls == [first.snapshot, second.snapshot]
    assert store.get_calls == []
    assert len(adapter.calls) == 2


def test_moderation_failure_keeps_only_identity_checked_history_and_success_clears_it() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    account = make_account()
    listing = make_listing(external_listing_id="EXT-1")
    docs = adapter._docs["read_listing"]
    docs["values"].update({
        "moderation.query_status": "succeeded",
        "moderation.observed_at": "2026-10-08T01:00:00+00:00",
        "moderation.is_stale": 0,
        "moderation.count": 1,
        "moderation.0.reason": "prior reason",
    })
    original = service.read_listing(account, listing).snapshot
    assert original is not None

    def clear_moderation_values() -> None:
        for key in tuple(docs["values"]):
            if key.startswith("moderation."):
                docs["values"].pop(key)

    # The next response contains no moderation history; only SnapshotStore has it.
    clear_moderation_values()
    docs["values"].update({
        "price_clp": 12000,
        "moderation.query_status": "failed",
        "moderation.error_code": "timeout",
        "moderation.queried_at": "2026-10-08T02:00:00+00:00",
        "moderation.is_stale": 0,
        "moderation.count": 0,
    })
    failed_once = service.read_listing(account, listing).snapshot
    assert failed_once is not None
    assert failed_once.values["price_clp"] == 12000
    assert failed_once.values["moderation.query_status"] == "failed"
    assert failed_once.values["moderation.error_code"] == "timeout"
    assert failed_once.values["moderation.queried_at"] == "2026-10-08T02:00:00+00:00"
    assert failed_once.values["moderation.is_stale"] == 1
    assert failed_once.values["moderation.observed_at"] == "2026-10-08T01:00:00+00:00"
    assert failed_once.values["moderation.0.reason"] == "prior reason"

    clear_moderation_values()
    docs["values"].update({
        "moderation.query_status": "failed",
        "moderation.error_code": "timeout",
        "moderation.queried_at": "2026-10-08T03:00:00+00:00",
        "moderation.is_stale": 0,
        "moderation.count": 0,
    })
    failed_twice = service.read_listing(account, listing).snapshot
    assert failed_twice is not None
    assert failed_twice.values["moderation.observed_at"] == "2026-10-08T01:00:00+00:00"
    assert failed_twice.values["moderation.0.reason"] == "prior reason"
    assert failed_twice.values["moderation.queried_at"] == "2026-10-08T03:00:00+00:00"

    clear_moderation_values()
    docs["values"].update({
        "moderation.query_status": "succeeded",
        "moderation.observed_at": "2026-10-08T04:00:00+00:00",
        "moderation.is_stale": 0,
        "moderation.count": 0,
    })
    empty_success = service.read_listing(account, listing).snapshot
    assert empty_success is not None
    assert empty_success.values["moderation.count"] == 0
    assert empty_success.values["moderation.is_stale"] == 0
    assert "moderation.0.reason" not in empty_success.values


@pytest.mark.parametrize(
    "identity_override",
    [
        {"listing_key": "other-listing"},
        {"channel_account_key": "other-account"},
        {"channel": Channel.PARIS},
        {"external_listing_id": "other-id"},
        {"external_listing_id": None},
    ],
    ids=["listing", "account", "channel", "external-id", "null-external-id"],
)
def test_moderation_history_requires_exact_identity(identity_override: dict[str, object]) -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    identity: dict[str, object] = {
        "listing_key": "L-1",
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": "ml-main-01",
        "external_listing_id": "EXT-1",
    }
    identity.update(identity_override)
    history = ObservedSnapshot(
        listing_key=identity["listing_key"],  # type: ignore[arg-type]
        channel=identity["channel"],  # type: ignore[arg-type]
        channel_account_key=identity["channel_account_key"],  # type: ignore[arg-type]
        observed_at=_AWARE,
        external_listing_id=identity["external_listing_id"],  # type: ignore[arg-type]
        values={"moderation.query_status": "succeeded", "moderation.observed_at": _TS,
                "moderation.count": 1, "moderation.0.reason": "do not leak"},
    )
    store.rows[("ml-main-01", "L-1")] = history
    adapter._docs["read_listing"]["values"].update({
        "moderation.query_status": "failed", "moderation.error_code": "timeout",
        "moderation.queried_at": _TS, "moderation.count": 0, "moderation.is_stale": 0,
    })
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    with pytest.raises(ConfigurationError):
        service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))


def test_moderation_failure_without_prior_history_does_not_invent_stale_data() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    adapter._docs["read_listing"]["values"].update({
        "moderation.query_status": "failed",
        "moderation.error_code": "timeout",
        "moderation.queried_at": _TS,
        "moderation.count": 0,
        "moderation.is_stale": 0,
    })
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    result = service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert result.query_status is QueryStatus.SUCCEEDED
    assert result.snapshot is not None and result.snapshot_is_stale is False
    assert result.snapshot.values["moderation.query_status"] == "failed"
    assert result.snapshot.values["moderation.count"] == 0
    assert result.snapshot.values["moderation.is_stale"] == 0
    assert "moderation.observed_at" not in result.snapshot.values
    assert not any(key.startswith("moderation.0.") for key in result.snapshot.values)


def test_read_listing_paris_dispatch_single_call_and_put() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service({Channel.PARIS: make_bridge(adapter, Channel.PARIS)}, store=store)
    account = make_account(channel=Channel.PARIS, key="par-01")
    listing = make_listing(
        channel=Channel.PARIS, account_key="par-01", listing_key="L-P", external_listing_id="paris-1"
    )
    docs = adapter._docs["read_listing"]
    docs["external_listing_id"] = "paris-1"
    result = service.read_listing(account, listing)
    assert result.query_status is QueryStatus.SUCCEEDED and result.is_current
    assert result.snapshot is not None
    assert result.snapshot.channel is Channel.PARIS
    assert result.snapshot.channel_account_key == "par-01"
    assert result.snapshot.listing_key == "L-P"
    assert result.snapshot.external_listing_id == "paris-1"
    assert adapter.calls == [("read_listing", (account, listing))]
    assert store.put_calls == [result.snapshot] and store.get_calls == []


def test_search_dispatch_uses_account_channel_adapter() -> None:
    paris_adapter = FakeReadAdapter()
    service = make_service({Channel.PARIS: make_bridge(paris_adapter, Channel.PARIS)})
    account = make_account(channel=Channel.PARIS, key="par-01")
    result = service.search_categories(account, "zapatos")
    assert type(result) is CategorySearchResult
    assert paris_adapter.calls == [("search_categories", (account, "zapatos"))]


# ---------------------------------------------------------------------------
# 5. read_listing 失败：failed + 安全 ChannelError + stale 历史或 None
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    ["authentication", "rate_limit", "channel_unavailable", "account"],
)
def test_read_listing_classified_failure_returns_failed_with_stale_history(
    kind: str,
) -> None:
    class FailingAdapter(FakeReadAdapter):
        def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
            self._raise("read_listing", (account, listing), _classified(kind, message="channel rejected the read"))


    adapter = FailingAdapter()
    store = FakeSnapshotStore()
    # 历史成功快照（更早时间）。
    history = ObservedSnapshot(
        listing_key="L-1",
        channel=Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        observed_at=t(100),
        external_listing_id="EXT-1",
        values={"channel_status": "active", "price_clp": 10990},
    )
    store.rows[("ml-main-01", "L-1")] = history
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    account = make_account()
    listing = make_listing(external_listing_id="EXT-1")
    result = service.read_listing(account, listing)
    assert result.query_status is QueryStatus.FAILED
    assert result.is_current is False and result.snapshot_is_stale is True
    assert result.snapshot is history  # 历史快照，绝不伪装实时
    assert result.failure is not None
    assert result.failure.kind.value == kind  # type: ignore[attr-defined]
    assert result.failure.message == "channel rejected the read"
    # get 恰一次、put 零次；adapter 恰一次（无自动重试）。
    assert store.get_calls == [("ml-main-01", "L-1")]
    assert store.put_calls == []
    assert [name for name, _ in adapter.calls] == ["read_listing"]


def test_read_listing_classified_failure_without_history_snapshot_none() -> None:
    class FailingAdapter(FakeReadAdapter):
        def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
            self._raise("read_listing", (account, listing), _classified("authentication"))


    adapter = FailingAdapter()
    store = FakeSnapshotStore()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    result = service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert result.query_status is QueryStatus.FAILED
    assert result.snapshot is None and result.snapshot_is_stale is False
    assert result.failure is not None and result.failure.kind.value == "authentication"  # type: ignore[attr-defined]
    assert store.get_calls == [("ml-main-01", "L-1")]
    assert store.put_calls == []


def test_read_listing_transport_failure_returns_failed_channel_unavailable() -> None:
    class TransportAdapter(FakeReadAdapter):
        def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
            self._raise(
                "read_listing",
                (account, listing),
                FakeTransportError({"reason": "response_lost", "occurred_at": _TS}),
            )


    adapter = TransportAdapter()
    store = FakeSnapshotStore()
    history = ObservedSnapshot(
        listing_key="L-1",
        channel=Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        observed_at=t(100),
        external_listing_id="EXT-1",
        values={"channel_status": "active"},
    )
    store.rows[("ml-main-01", "L-1")] = history
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    result = service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert result.query_status is QueryStatus.FAILED
    assert result.snapshot_is_stale is True and result.snapshot is history
    assert result.failure is not None
    assert result.failure.kind.value == "channel_unavailable"  # type: ignore[attr-defined]
    assert result.failure.code is None
    assert "outcome is unknown" in result.failure.message or "could not be read" in result.failure.message
    assert "opaque" not in str(result.to_public())
    assert store.get_calls == [("ml-main-01", "L-1")]
    assert [name for name, _ in adapter.calls] == ["read_listing"]


def test_read_listing_channel_says_not_found_returns_failed_with_history() -> None:
    """渠道确认目标不存在：failed + 安全错误 + 历史快照；不写入负观测。"""
    docs = _read_docs()
    docs["read_listing"] = {
        "found": False,
        "external_listing_id": "EXT-1",
        "observed_at": _TS,
        "values": {},
    }
    adapter = FakeReadAdapter(docs)
    store = FakeSnapshotStore()
    history = ObservedSnapshot(
        listing_key="L-1",
        channel=Channel.MERCADO_LIBRE,
        channel_account_key="ml-main-01",
        observed_at=t(100),
        external_listing_id="EXT-1",
        values={"channel_status": "active"},
    )
    store.rows[("ml-main-01", "L-1")] = history
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    result = service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert result.query_status is QueryStatus.FAILED
    assert result.snapshot_is_stale is True and result.snapshot is history
    assert result.failure is not None
    assert result.failure.kind.value == "listing"  # type: ignore[attr-defined]
    assert "not found" in result.failure.message
    assert store.get_calls == [("ml-main-01", "L-1")]
    assert store.put_calls == []
    assert [name for name, _ in adapter.calls] == ["read_listing"]


def test_read_listing_unknown_exception_propagates_without_store_access() -> None:
    boom = RuntimeError("read boom")

    class BoomAdapter(FakeReadAdapter):
        def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
            raise boom

    store = FakeSnapshotStore()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(BoomAdapter())}, store=store)
    with pytest.raises(RuntimeError) as excinfo:
        service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert excinfo.value is boom
    assert store.put_calls == [] and store.get_calls == []


def test_read_listing_bad_return_type_propagates_without_store_access() -> None:
    class BadAdapter(FakeReadAdapter):
        def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> str:
            return "not a listing result"

    store = FakeSnapshotStore()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(BadAdapter())}, store=store)
    with pytest.raises(TypeError):
        service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert store.put_calls == [] and store.get_calls == []


# ---------------------------------------------------------------------------
# 6. read_listing fail-closed 守卫：身份漂移 / 缺外部 ID / 结果违约
# ---------------------------------------------------------------------------


def test_read_listing_unregistered_channel_fails_closed_zero_calls() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service({Channel.PARIS: make_bridge(adapter, Channel.PARIS)}, store=store)
    with pytest.raises(ConfigurationError) as excinfo:
        service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert excinfo.value.details == {"field": "channel", "reason": "not_registered"}
    assert adapter.calls == []
    assert store.put_calls == [] and store.get_calls == []


def test_read_listing_account_listing_channel_drift_rejected() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service(
        {Channel.MERCADO_LIBRE: make_bridge(adapter, Channel.MERCADO_LIBRE)}, store=store
    )
    account = make_account(channel=Channel.MERCADO_LIBRE)
    listing = make_listing(
        channel=Channel.PARIS, account_key="ml-main-01", external_listing_id="EXT-1"
    )
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.read_listing(account, listing)
    assert excinfo.value.details == {"field": "listing", "reason": "channel_mismatch"}
    assert adapter.calls == [] and store.put_calls == [] and store.get_calls == []


def test_read_listing_account_key_drift_rejected() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service(
        {Channel.MERCADO_LIBRE: make_bridge(adapter, Channel.MERCADO_LIBRE)}, store=store
    )
    account = make_account(key="ml-main-01")
    listing = make_listing(
        account_key="other-account", listing_key="L-1", external_listing_id="EXT-1"
    )
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.read_listing(account, listing)
    assert excinfo.value.details == {"field": "listing", "reason": "account_mismatch"}
    assert adapter.calls == [] and store.put_calls == [] and store.get_calls == []


def test_read_listing_without_external_id_fails_closed_before_adapter() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service(
        {Channel.MERCADO_LIBRE: make_bridge(adapter, Channel.MERCADO_LIBRE)}, store=store
    )
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.read_listing(
            make_account(), make_listing(external_listing_id=None)
        )
    assert excinfo.value.details == {"field": "external_listing_id", "reason": "missing"}
    assert adapter.calls == [] and store.put_calls == [] and store.get_calls == []


def test_read_listing_external_id_drift_rejected_no_store_access() -> None:
    """Adapter 返回的外部 ID 与请求身份不一致：漂移拒绝（不保存、不伪装实时）。"""
    docs = _read_docs()
    docs["read_listing"] = {
        "found": True,
        "external_listing_id": "EXT-OTHER",
        "observed_at": _TS,
        "values": {"channel_status": "active"},
    }
    adapter = FakeReadAdapter(docs)
    store = FakeSnapshotStore()
    service = make_service(
        {Channel.MERCADO_LIBRE: make_bridge(adapter, Channel.MERCADO_LIBRE)}, store=store
    )
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert excinfo.value.details == {"field": "external_listing_id", "reason": "drift"}
    # Adapter 被调用一次（读取已发生），但零保存、零历史读取。
    assert [name for name, _ in adapter.calls] == ["read_listing"]
    assert store.put_calls == [] and store.get_calls == []


@pytest.mark.parametrize(
    "sensitive_key",
    ["access_token", "AccessToken", "client-secret", "password", "credential", "api_key", "auth"],
)
def test_read_listing_sensitive_value_keys_rejected_zero_write(sensitive_key: str) -> None:
    docs = _read_docs()
    docs["read_listing"] = {
        "found": True,
        "external_listing_id": "EXT-1",
        "observed_at": _TS,
        "values": {"channel_status": "active", sensitive_key: "dGVzdC1zZWNyZXQ="},
    }
    adapter = FakeReadAdapter(docs)
    store = FakeSnapshotStore()
    service = make_service(
        {Channel.MERCADO_LIBRE: make_bridge(adapter, Channel.MERCADO_LIBRE)}, store=store
    )
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert excinfo.value.details == {"field": "values", "reason": "sensitive_key"}
    assert store.put_calls == [] and store.get_calls == []
    assert "dGVzdC1zZWNyZXQ=" not in str(excinfo.value)


def test_read_listing_benign_value_keys_are_written() -> None:
    docs = _read_docs()
    docs["read_listing"] = {
        "found": True,
        "external_listing_id": "EXT-1",
        "observed_at": _TS,
        "values": {"channel_status": "active", "available_units": 3, "sellers_notes": "ok"},
    }
    adapter = FakeReadAdapter(docs)
    store = FakeSnapshotStore()
    service = make_service(
        {Channel.MERCADO_LIBRE: make_bridge(adapter, Channel.MERCADO_LIBRE)}, store=store
    )
    result = service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert result.query_status is QueryStatus.SUCCEEDED
    assert result.snapshot is not None
    assert result.snapshot.values == {
        "channel_status": "active",
        "available_units": 3,
        "sellers_notes": "ok",
    }
    assert store.put_calls == [result.snapshot]


# ---------------------------------------------------------------------------
# 7. SnapshotStore runtime_checkable Port 结构兼容
# ---------------------------------------------------------------------------


def test_snapshot_store_runtime_checkable_conformance() -> None:
    class RealLikeRepo:
        """真实 SQLiteObservedSnapshotRepository 的结构同构最小实现。"""

        def put(self, snapshot: ObservedSnapshot) -> ObservedSnapshot:
            return snapshot

        def get(self, channel_account_key: str, listing_key: str) -> ObservedSnapshot | None:
            return None

    class MissingGet:
        def put(self, snapshot: ObservedSnapshot) -> ObservedSnapshot:
            return snapshot

    assert isinstance(RealLikeRepo(), SnapshotStore)
    assert isinstance(FakeSnapshotStore(), SnapshotStore)
    assert not isinstance(MissingGet(), SnapshotStore)
    assert not isinstance(object(), SnapshotStore)


def test_snapshot_store_runtime_checkable_via_isinstance_on_service_store() -> None:
    store = FakeSnapshotStore()
    service = make_service(store=store)
    # 注入的 Store 满足模块声明的 Port（isinstance 断言在 import 后直接可查）。
    assert isinstance(service._snapshot_store, SnapshotStore)  # noqa: SLF001


# ---------------------------------------------------------------------------
# 8. failed 路径：历史快照严格核验（漂移 / 坏类型 fail-closed，不返回 stale）
# ---------------------------------------------------------------------------


def _failing_read_service(store: FakeSnapshotStore, kind: str = "authentication") -> ChannelReadServices:
    class FailingAdapter(FakeReadAdapter):
        def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
            self._raise("read_listing", (account, listing), _classified(kind))

    return make_service({Channel.MERCADO_LIBRE: make_bridge(FailingAdapter())}, store=store)


def _snapshot(**overrides: object) -> ObservedSnapshot:
    defaults: dict[str, object] = {
        "listing_key": "L-1",
        "channel": Channel.MERCADO_LIBRE,
        "channel_account_key": "ml-main-01",
        "observed_at": t(100),
        "external_listing_id": "EXT-1",
        "values": {"channel_status": "active"},
    }
    defaults.update(overrides)
    return ObservedSnapshot(**defaults)  # type: ignore[arg-type]


def test_failed_read_stale_bad_type_fails_closed_no_stale_returned() -> None:
    store = FakeSnapshotStore()
    store.rows[("ml-main-01", "L-1")] = "not-a-snapshot"  # type: ignore[assignment]
    service = _failing_read_service(store)
    with pytest.raises(ConfigurationError) as excinfo:
        service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert excinfo.value.details == {"field": "snapshot", "reason": "invalid_type"}
    assert store.get_calls == [("ml-main-01", "L-1")] and store.put_calls == []


@pytest.mark.parametrize(
    "drift_overrides",
    [
        {"listing_key": "L-OTHER"},
        {"channel_account_key": "other-account"},
        {"channel": Channel.PARIS},
        {"external_listing_id": "EXT-OTHER"},
    ],
)
def test_failed_read_stale_identity_drift_fails_closed_no_stale_returned(
    drift_overrides: dict[str, object],
) -> None:
    store = FakeSnapshotStore()
    store.rows[("ml-main-01", "L-1")] = _snapshot(**drift_overrides)
    service = _failing_read_service(store)
    with pytest.raises(ConfigurationError) as excinfo:
        service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert excinfo.value.details == {"field": "snapshot", "reason": "drift"}
    assert "not-a-snapshot" not in str(excinfo.value)
    assert store.get_calls == [("ml-main-01", "L-1")] and store.put_calls == []


def test_failed_read_stale_identity_valid_returns_stale() -> None:
    """核验通过的历史快照正常作为 stale 返回（external id 缺失时容忍）。"""
    store = FakeSnapshotStore()
    valid = _snapshot()
    store.rows[("ml-main-01", "L-1")] = valid
    service = _failing_read_service(store)
    result = service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert result.query_status is QueryStatus.FAILED
    assert result.snapshot is valid and result.snapshot_is_stale is True
    assert store.get_calls == [("ml-main-01", "L-1")]


def test_failed_read_stale_missing_external_id_is_tolerated() -> None:
    """external_listing_id 不存在（None）的历史快照身份仍由 listing/channel/account
    键严格约束；external id 只在存在时必须与请求一致。"""
    store = FakeSnapshotStore()
    no_ext = _snapshot(external_listing_id=None)
    store.rows[("ml-main-01", "L-1")] = no_ext
    service = _failing_read_service(store)
    result = service.read_listing(make_account(), make_listing(external_listing_id="EXT-1"))
    assert result.query_status is QueryStatus.FAILED
    assert result.snapshot is no_ext and result.snapshot_is_stale is True
    assert store.get_calls == [("ml-main-01", "L-1")]


# ---------------------------------------------------------------------------
# 9. web.api.channel 三个只读 Protocol 结构兼容（isinstance 集成 + 别名面）
# ---------------------------------------------------------------------------


def test_service_structurally_matches_web_read_protocols() -> None:
    service = make_service()
    assert isinstance(service, ChannelAccountCheckService)
    assert isinstance(service, ChannelCatalogService)
    assert isinstance(service, ChannelListingLiveQueryService)
    assert not isinstance(object(), ChannelAccountCheckService)
    assert not isinstance(object(), ChannelCatalogService)
    assert not isinstance(object(), ChannelListingLiveQueryService)


def test_check_alias_matches_protocol_surface_single_call() -> None:
    adapter = FakeReadAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    account = make_account()
    result = service.check(account)
    assert type(result) is AccountCheckResult
    assert result.ok is True and result.authorized is True
    assert [name for name, _ in adapter.calls] == ["check_account"]
    assert adapter.calls[0][1] == (account,)


def test_check_alias_classified_failure_authorized_semantics() -> None:
    class AuthFailAdapter(FakeReadAdapter):
        def check_account(self, account: ChannelAccount) -> ChannelResult:
            self._raise("check_account", (account,), _classified("authentication"))

    adapter = AuthFailAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    result = service.check(make_account())
    assert result.ok is False and result.authorized is False
    assert [name for name, _ in adapter.calls] == ["check_account"]


def test_attribute_schema_alias_single_call_frozen_dto() -> None:
    adapter = FakeReadAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    account = make_account()
    result = service.attribute_schema(account, "MLC1144")
    assert type(result) is AttributeSchemaResult
    assert result.category_id == "MLC1144"
    assert adapter.calls == [("get_attribute_schema", (account, "MLC1144"))]


def test_attribute_schema_alias_classified_failure_single_call() -> None:
    class FailingAdapter(FakeReadAdapter):
        def get_attribute_schema(self, account: ChannelAccount, category_id: str) -> ChannelResult:
            self._raise(
                "get_attribute_schema", (account, category_id), _classified("channel_unavailable")
            )

    adapter = FailingAdapter()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)})
    with pytest.raises(InvalidStateError) as excinfo:
        service.attribute_schema(make_account(), "MLC1144")
    assert excinfo.value.details == {"field": "channel", "reason": "channel_unavailable"}
    assert adapter.calls == [("get_attribute_schema", (make_account(), "MLC1144"))]


def test_query_alias_success_saves_snapshot_once() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    account = make_account()
    listing = make_listing(external_listing_id="EXT-1")
    result = service.query(account, listing)
    assert type(result) is ChannelQueryResult
    assert result.query_status is QueryStatus.SUCCEEDED and result.is_current
    assert result.snapshot is not None
    assert store.put_calls == [result.snapshot] and store.get_calls == []
    assert adapter.calls == [("read_listing", (account, listing))]


def test_query_alias_failure_returns_validated_stale_once() -> None:
    class FailingAdapter(FakeReadAdapter):
        def read_listing(self, account: ChannelAccount, listing: ChannelListing) -> ChannelResult:
            self._raise("read_listing", (account, listing), _classified("rate_limit"))

    adapter = FailingAdapter()
    store = FakeSnapshotStore()
    history = _snapshot()
    store.rows[("ml-main-01", "L-1")] = history
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    result = service.query(make_account(), make_listing(external_listing_id="EXT-1"))
    assert result.query_status is QueryStatus.FAILED
    assert result.snapshot is history and result.snapshot_is_stale is True
    assert result.failure is not None and result.failure.kind.value == "rate_limit"  # type: ignore[attr-defined]
    assert store.get_calls == [("ml-main-01", "L-1")] and store.put_calls == []
    assert [name for name, _ in adapter.calls] == ["read_listing"]


def test_query_alias_still_enforces_request_identity_guards() -> None:
    adapter = FakeReadAdapter()
    store = FakeSnapshotStore()
    service = make_service({Channel.MERCADO_LIBRE: make_bridge(adapter)}, store=store)
    listing = make_listing(
        channel=Channel.PARIS, account_key="ml-main-01", external_listing_id="EXT-1"
    )
    with pytest.raises(InvalidArgumentError) as excinfo:
        service.query(make_account(), listing)
    assert excinfo.value.details == {"field": "listing", "reason": "channel_mismatch"}
    assert adapter.calls == [] and store.put_calls == [] and store.get_calls == []


class FakeParisCatalogAdapter(FakeReadAdapter):
    def get_category_tree(self, account, family_id):
        return self._ok("get_category_tree", (account, family_id))

    def get_variant_attribute_schema(self, account, family_id):
        return self._ok("get_variant_attribute_schema", (account, family_id))

    def get_pricing_options(self, account, category_id=None):
        args = (account,) if category_id is None else (account, category_id)
        return self._ok("get_pricing_options", args)


def paris_catalog_fixture():
    docs = _read_docs()
    docs.update({
        "get_category_tree": {"family_id": "family-test", "categories": [
            {"category_id": "category-test", "name": "Alfombras", "path": "Hogar > Alfombras",
             "is_selectable": True}], "retrieved_at": _TS},
        "get_variant_attribute_schema": {"category_id": "family-test", "attributes": [], "retrieved_at": _TS},
        "get_pricing_options": {"stores": [{"id": "store-test", "name": "Paris", "channel_id": "channel-test",
            "channel_name": "Easy", "channel_url": "https://example.invalid/easy"}],
            "price_types": [{"id": "price-test", "name": "Normal"}], "retrieved_at": _TS},
    })
    adapter = FakeParisCatalogAdapter(docs)
    service = make_service({Channel.PARIS: make_bridge(adapter, Channel.PARIS)})
    return service, adapter, docs


@pytest.mark.parametrize("method", ["category_tree", "variant_attribute_schema", "pricing_options"])
def test_paris_catalog_reads_use_account_and_never_write(method):
    service, adapter, _ = paris_catalog_fixture()
    account = make_account(Channel.PARIS, "paris-test")
    args = (account,) if method == "pricing_options" else (account, "family-test")
    result = getattr(service, method)(*args)
    assert result.retrieved_at == _AWARE
    if method == "pricing_options":
        assert result.stores[0].to_public() == {
            "id": "store-test", "name": "Paris", "channel_id": "channel-test",
            "channel_name": "Easy", "channel_url": "https://example.invalid/easy",
        }
    assert len(adapter.calls) == 1
    assert adapter.calls[0][1] == args


def test_paris_pricing_category_read_requires_matching_category_and_explicit_eligibility():
    service, adapter, docs = paris_catalog_fixture()
    account = make_account(Channel.PARIS, "paris-test")
    category_id = "leaf-test"
    docs["get_pricing_options"].update({
        "category_id": category_id,
        "eligible_channel_ids": ["channel-test"],
        "eligibility_source": "category_config",
    })

    result = service.pricing_options(account, category_id)

    assert result.category_id == category_id
    assert result.eligible_channel_ids == ("channel-test",)
    assert adapter.calls[0][1] == (account, category_id)
    assert result.to_public()["eligible_channel_ids"] == ["channel-test"]
    assert result.eligibility_source == "category_config"
    assert result.to_public()["eligibility_source"] == "category_config"

    docs["get_pricing_options"]["category_id"] = "different-leaf"
    with pytest.raises(InvalidStateError):
        service.pricing_options(account, category_id)


def test_paris_pricing_category_read_missing_eligibility_fails_closed():
    service, adapter, docs = paris_catalog_fixture()
    with pytest.raises(InvalidStateError):
        service.pricing_options(make_account(Channel.PARIS, "paris-test"), "leaf-test")
    assert len(adapter.calls) == 1


@pytest.mark.parametrize("method", ["category_tree", "variant_attribute_schema", "pricing_options"])
def test_paris_catalog_rejects_other_channel_before_adapter(method):
    service, adapter, _ = paris_catalog_fixture()
    args = (make_account(),) if method == "pricing_options" else (make_account(), "family-test")
    with pytest.raises(ConfigurationError):
        getattr(service, method)(*args)
    assert adapter.calls == []


@pytest.mark.parametrize("method,remote,field", [
    ("category_tree", "get_category_tree", "family_id"),
    ("variant_attribute_schema", "get_variant_attribute_schema", "category_id"),
])
def test_paris_catalog_rejects_family_drift(method, remote, field):
    service, adapter, docs = paris_catalog_fixture()
    docs[remote][field] = "wrong-family"
    with pytest.raises(InvalidStateError):
        getattr(service, method)(make_account(Channel.PARIS, "paris-test"), "family-test")
    assert len(adapter.calls) == 1


@pytest.mark.parametrize("operation", ["categories", "variant_attributes", "pricing"])
def test_paris_catalog_api_uses_shared_gates_and_real_read_service(operation):
    from types import SimpleNamespace
    import json
    from commerce_ops.application.contracts import Capability, ExecutionContext, Source
    from commerce_ops.application.contracts.errors import PermissionDeniedError
    from commerce_ops.web.api.channel import _execute_paris_catalog_read, _execute_paris_pricing_options
    service, adapter, _ = paris_catalog_fixture()
    account = make_account(Channel.PARIS, "paris-test")
    queries = []
    def get_account(ctx, key):
        queries.append(key)
        return account
    query = SimpleNamespace(get_account=get_account)
    def run(ctx, catalog=service):
        kwargs = dict(channel_account_key="paris-test", ctx=ctx)
        if operation == "pricing":
            return _execute_paris_pricing_options(query, catalog, **kwargs)
        return _execute_paris_catalog_read(query, catalog, family_id="family-test", operation=operation, **kwargs)
    with pytest.raises(PermissionDeniedError):
        run(ExecutionContext(actor="viewer", source=Source.WEB, capabilities=frozenset({Capability.READ})))
    assert not queries and not adapter.calls
    ctx = ExecutionContext(actor="viewer", source=Source.WEB,
                           capabilities=frozenset({Capability.READ, Capability.CHANNEL_SYNC}))
    response = run(ctx)
    assert response.status_code == 200
    assert "data" in json.loads(response.body)
    with pytest.raises(ConfigurationError) as caught:
        run(ctx, SimpleNamespace())
    assert caught.value.details["reason"] == "unsupported"
    account = make_account()
    with pytest.raises(InvalidArgumentError):
        run(ctx)


def test_paris_pricing_api_passes_optional_category_and_rejects_identity_drift():
    import json
    from types import SimpleNamespace
    from commerce_ops.application.contracts import Capability, ExecutionContext, Source
    from commerce_ops.application.contracts.errors import NotFoundError
    from commerce_ops.web.api.channel import _execute_paris_pricing_options

    account = make_account(Channel.PARIS, "paris-test")
    calls = []
    query = SimpleNamespace(get_account=lambda ctx, key: account)

    class Catalog:
        def __init__(self, result_category="leaf-test", eligible=("channel-test",)):
            self.result_category = result_category
            self.eligible = eligible

        def pricing_options(self, account_arg, category_arg):
            calls.append((account_arg, category_arg))
            return SimpleNamespace(
                category_id=self.result_category,
                eligible_channel_ids=self.eligible,
                eligibility_source="category_config",
                to_public=lambda: {"category_id": self.result_category,
                                  "eligible_channel_ids": list(self.eligible),
                                  "eligibility_source": "category_config"},
            )

    ctx = ExecutionContext(actor="viewer", source=Source.WEB,
                           capabilities=frozenset({Capability.READ, Capability.CHANNEL_SYNC}))
    response = _execute_paris_pricing_options(
        query, Catalog(), channel_account_key="paris-test", category_id="leaf-test", ctx=ctx,
    )
    assert json.loads(response.body)["data"]["eligible_channel_ids"] == ["channel-test"]
    assert json.loads(response.body)["data"]["eligibility_source"] == "category_config"
    assert calls == [(account, "leaf-test")]
    with pytest.raises(NotFoundError):
        _execute_paris_pricing_options(
            query, Catalog(), channel_account_key="paris-test", category_id="leaf-test?x=1", ctx=ctx,
        )
