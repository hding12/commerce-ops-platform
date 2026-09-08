"""S7-01y 生产 Channel 组合薄适配层测试（合成内存 fake；零 IO / 网络 / 凭证）。

覆盖（对应任务验收标准 + 边界；代表性正反例，不做 fuzz）：

- 导入纪律与构造依赖校验：四个对象构造期按 runtime_checkable Protocol 复核注入
  依赖，缺方法面 → 稳定 ``InvalidArgumentError``；模块/包可无副作用导入。
- ``ChannelAccountReader``：``get_account`` 与 ``account_for`` 为只读同义面；
  不存在返回 None；返回非 ``ChannelAccount`` 或 ``channel_account_key`` 身份漂移
  → fail-closed 稳定错误；依赖抛非稳定异常 → 稳定 ``InvalidStateError``（不回显）。
- ``CurrentPriceReader``：签名与真实冻结 Port / ``SQLiteChannelPriceRepository``
  对齐（``current_price(channel_account_key, internal_sku)`` 严格字符串键，经
  ``prices.current(channel_account_key, internal_sku)`` 调用，不传 account 对象）；
  None 原样返回；严格复核返回 ``ChannelPriceRecord`` 的 channel_account_key /
  internal_sku 与请求键一致（不猜 channel）；坏类型 / 归属漂移 → fail-closed。
  另断言 conform ``plan_checks.CurrentPricePort`` 且可直接注入
  ``ChannelPlanChecksService``（组合测试）。
- ``ChannelAdapterRegistry``：``Channel``/字符串 key 规范为唯一 ``Channel``，逐项
  复核真实 ``ChannelAdapter`` Protocol；``adapter_for`` 只读返回、无注册 None、
  未知渠道 None/拒绝、重复规范 key 或错误 adapter 构造期拒绝；不动态导入/网络。
- ``ProductCoreHeroSelectionChecker``：1 个共享 ref / 与 members 等长一一对应 ref；
  每 member 以 SKU assignment 的 ``variant_id`` 检查 READY/ARCHIVED HeroVersion
  绑定，复核 assignment 的 SKU/variant_key/product_key 与 HeroVersion.product_key
  归属；缺绑定 → ok=False + 对应 missing_internal_skus；版本缺失 / DRAFT / ref 数
  量无效 → ok=False 空缺失；**空 members 一律 ok=False（绝不虚判全通过）**；仓库
  坏类型 / SKU/variant/product 漂移 / 依赖非稳定异常 → fail-closed（不猜测
  variant_key == variant_id）。

全部使用内存 fake 与显式构造的平台 DTO；不导入 / 不读取正式运行态、workspace、
secrets、state、日志、.env、凭证；不访问网络；只提交 allowlist 文件。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from collections.abc import Iterable, Iterator, Mapping

import pytest

from commerce_ops.adapters.channel import (
    ChannelAccountReader,
    ChannelAdapterRegistry,
    CurrentPriceReader,
    ProductCoreHeroSelectionChecker,
)
from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    ChannelAccountStatus,
)
from commerce_ops.application.channel.plan_checks import HeroCheckResult
from commerce_ops.application.channel.prices import ChannelPriceRecord
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.product.hero import HeroVersionBinding

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)

ACCOUNT_KEY = "ml-main-01"
CATALOG_SKU_1 = "SKU-A"
CATALOG_SKU_2 = "SKU-B"
PRODUCT = "poleron-nino-azul"
VARIANT_1 = "var-a"
VARIANT_2 = "var-b"


def _sha(tag: int) -> str:
    """唯一小写 64 位 hex（media 绑定 sha256 约束）。"""
    return f"{tag:02x}" + "0" * 62


# ---------------------------------------------------------------------------
# 平台 DTO 夹具
# ---------------------------------------------------------------------------


def account(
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
        created_at=T0,
    )


def price_record(
    *,
    channel: Channel = Channel.MERCADO_LIBRE,
    account_key: str = ACCOUNT_KEY,
    internal_sku: str = CATALOG_SKU_1,
    amount: int = 7990,
) -> ChannelPriceRecord:
    return ChannelPriceRecord(
        channel=channel,
        channel_account_key=account_key,
        internal_sku=internal_sku,
        amount=amount,
        set_by="system",
    )


def binding(variant_id: str, tag: int = 1) -> HeroVersionBinding:
    return HeroVersionBinding(variant_id=variant_id, sha256=_sha(tag))


def version(
    *,
    version_id: str,
    product_key: str = PRODUCT,
    status: HeroVersionStatus = HeroVersionStatus.READY,
    bindings: tuple[HeroVersionBinding, ...] = (),
) -> HeroVersion:
    return HeroVersion(
        hero_version_id=version_id,
        product_key=product_key,
        version_name="主图版",
        created_by="alice",
        created_at=T0,
        status=status,
        bindings=bindings,
    )


@dataclass
class Member:
    """轻量 plan member（含 internal_sku 与 variant_key；可选缺 variant_key）。"""

    internal_sku: str
    variant_key: str | None = None


class Assignment:
    """SKU → 变体 assignment（product-core SKU 索引返回行的合成形态）。"""

    def __init__(
        self,
        *,
        internal_sku: str,
        variant_id: str,
        variant_key: str,
        product_key: str = PRODUCT,
    ) -> None:
        self.internal_sku = internal_sku
        self.variant_id = variant_id
        self.variant_key = variant_key
        self.product_key = product_key


# ---------------------------------------------------------------------------
# ChannelAdapter Protocol 全方法 fake（isinstance 需全部 8 个方法存在）
# ---------------------------------------------------------------------------


class FakeChannelAdapter:
    """conform ``ChannelAdapter`` 的合成 Adapter（8 个方法全存在，均不实现）。"""

    def check_account(self, account: Any) -> Any:
        raise NotImplementedError

    def search_categories(self, account: Any, search_term: str) -> Any:
        raise NotImplementedError

    def get_attribute_schema(self, account: Any, category_id: str) -> Any:
        raise NotImplementedError

    def preflight(self, account: Any, plan: Any) -> Any:
        raise NotImplementedError

    def publish(self, account: Any, plan: Any) -> Any:
        raise NotImplementedError

    def read_listing(self, account: Any, listing: Any) -> Any:
        raise NotImplementedError

    def sync_status(self, account: Any, listing: Any) -> Any:
        raise NotImplementedError

    def update(self, account: Any, listing: Any, payload: Any) -> Any:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# 内存 fake 依赖
# ---------------------------------------------------------------------------


class FakeAccountStore:
    """conform ``ChannelAccountSource``：按 key 返回（可配置漂移/异常/None）。"""

    def __init__(self, rows: dict[str, ChannelAccount | None] | None = None) -> None:
        self.rows: dict[str, ChannelAccount | None] = dict(rows or {})
        self.calls: list[str] = []

    def get_account(self, channel_account_key: str) -> ChannelAccount | None:
        self.calls.append(channel_account_key)
        if self.rows.get(channel_account_key) is _FAIL:
            raise RuntimeError("boom")
        return self.rows.get(channel_account_key)


class FakePriceStore:
    """conform ``ChannelPriceSource``：按 (channel_account_key, sku) 返回可配置
    记录（与真实冻结 Port / ``SQLiteChannelPriceRepository`` 精确同签名）。"""

    def __init__(self, fn: Any) -> None:
        self.fn = fn
        self.calls: list[tuple[str, str]] = []

    def current(self, channel_account_key: str, internal_sku: str) -> Any:
        self.calls.append((channel_account_key, internal_sku))
        return self.fn(channel_account_key, internal_sku)


class FakeHeroStore:
    """conform ``HeroVersionSource``：get(version_id) → HeroVersion|None/异常。"""

    def __init__(self, rows: dict[str, Any]) -> None:
        self.rows = dict(rows)
        self.calls: list[str] = []

    def get(self, hero_version_id: str) -> Any:
        self.calls.append(hero_version_id)
        value = self.rows.get(hero_version_id)
        if value is _FAIL:
            raise RuntimeError("boom")
        return value


class FakeSkuStore:
    """conform ``SkuAssignmentSource``：get_by_internal_sku → assignment|None。"""

    def __init__(self, rows: dict[str, Any]) -> None:
        self.rows = dict(rows)
        self.calls: list[str] = []

    def get_by_internal_sku(self, internal_sku: str) -> Any:
        self.calls.append(internal_sku)
        value = self.rows.get(internal_sku)
        if value is _FAIL:
            raise RuntimeError("boom")
        return value


_FAIL = object()


# ===================================================================
# ChannelAccountReader
# ===================================================================


class TestChannelAccountReader:
    def _reader(self, store: FakeAccountStore) -> ChannelAccountReader:
        return ChannelAccountReader(accounts=store)

    def test_get_account_and_account_for_are_synonyms_and_happy(self) -> None:
        acc = account()
        store = FakeAccountStore({ACCOUNT_KEY: acc})
        reader = self._reader(store)
        assert reader.get_account(ACCOUNT_KEY) is acc
        assert reader.account_for(ACCOUNT_KEY) is acc
        assert store.calls == [ACCOUNT_KEY, ACCOUNT_KEY]
        # 每次调用都重读注入 store，不缓存。
        assert reader.get_account(ACCOUNT_KEY) is acc
        assert len(store.calls) == 3

    def test_missing_returns_none_as_is(self) -> None:
        store = FakeAccountStore({})
        reader = self._reader(store)
        assert reader.get_account("nope") is None
        assert reader.account_for("nope") is None

    def test_non_channel_account_fail_closed(self) -> None:
        store = FakeAccountStore({ACCOUNT_KEY: "not-an-account"})  # type: ignore[dict-item]
        reader = self._reader(store)
        with pytest.raises(InvalidStateError) as exc:
            reader.get_account(ACCOUNT_KEY)
        assert exc.value.details == {"field": "accounts", "reason": "account_invalid_type"}
        assert "boom" not in str(exc.value) and "not-an-account" not in str(exc.value)

    def test_identity_drift_fail_closed(self) -> None:
        # store 返回的账号 key 与请求键不一致（身份漂移）。
        other = account(key="other-account")
        store = FakeAccountStore({ACCOUNT_KEY: other})
        reader = self._reader(store)
        with pytest.raises(InvalidStateError) as exc:
            reader.get_account(ACCOUNT_KEY)
        assert exc.value.details == {"field": "accounts", "reason": "account_identity_drift"}

    def test_invalid_key_argument(self) -> None:
        store = FakeAccountStore({})
        reader = self._reader(store)
        with pytest.raises(InvalidArgumentError):
            reader.get_account(123)  # type: ignore[arg-type]

    def test_missing_method_dependency_rejected(self) -> None:
        with pytest.raises(InvalidArgumentError):
            ChannelAccountReader(accounts=object())  # type: ignore[arg-type]

    def test_dependency_non_stable_exception_wrapped_fail_closed(self) -> None:
        store = FakeAccountStore({ACCOUNT_KEY: _FAIL})
        reader = self._reader(store)
        with pytest.raises(InvalidStateError) as exc:
            reader.get_account(ACCOUNT_KEY)
        assert exc.value.details == {"field": "accounts", "reason": "dependency_failure"}
        assert "boom" not in str(exc.value)


# ===================================================================
# CurrentPriceReader
# ===================================================================


class TestCurrentPriceReader:
    def _reader(self, fn: Any) -> CurrentPriceReader:
        return CurrentPriceReader(prices=FakePriceStore(fn))

    def test_happy_returns_matching_record_and_passes_string_keys(self) -> None:
        rec = price_record()
        store = FakePriceStore(lambda k, s: rec)
        reader = CurrentPriceReader(prices=store)
        # 键严格为字符串 channel_account_key + internal_sku（不传 account 对象）。
        assert reader.current_price(ACCOUNT_KEY, CATALOG_SKU_1) is rec
        assert store.calls == [(ACCOUNT_KEY, CATALOG_SKU_1)]
        # 复核只按键：返回记录的 channel_account_key / internal_sku 必须匹配。
        assert reader.current_price(ACCOUNT_KEY, CATALOG_SKU_1) is rec

    def test_none_returned_as_is(self) -> None:
        reader = self._reader(lambda k, s: None)
        assert reader.current_price(ACCOUNT_KEY, CATALOG_SKU_1) is None

    def test_non_price_record_fail_closed(self) -> None:
        reader = self._reader(lambda k, s: "junk")
        with pytest.raises(InvalidStateError) as exc:
            reader.current_price(ACCOUNT_KEY, CATALOG_SKU_1)
        assert exc.value.details == {"field": "prices", "reason": "price_invalid_type"}

    def test_price_sku_drift_fail_closed(self) -> None:
        rec = price_record(internal_sku="OTHER-SKU")
        reader = self._reader(lambda k, s: rec)
        with pytest.raises(InvalidStateError) as exc:
            reader.current_price(ACCOUNT_KEY, CATALOG_SKU_1)
        assert exc.value.details == {"field": "prices", "reason": "price_identity_drift"}

    def test_price_account_key_drift_fail_closed(self) -> None:
        rec = price_record(account_key="another-account")
        reader = self._reader(lambda k, s: rec)
        with pytest.raises(InvalidStateError) as exc:
            reader.current_price(ACCOUNT_KEY, CATALOG_SKU_1)
        assert exc.value.details == {"field": "prices", "reason": "price_identity_drift"}

    def test_invalid_key_or_sku_argument(self) -> None:
        reader = self._reader(lambda k, s: None)
        with pytest.raises(InvalidArgumentError):
            reader.current_price(123, CATALOG_SKU_1)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            reader.current_price(ACCOUNT_KEY, 42)  # type: ignore[arg-type]

    def test_missing_method_dependency_rejected(self) -> None:
        with pytest.raises(InvalidArgumentError):
            CurrentPriceReader(prices=object())  # type: ignore[arg-type]

    def test_conforms_current_price_port_and_injects_into_plan_checks(self) -> None:
        # CurrentPriceReader 结构兼容 plan_checks.CurrentPricePort，可直接作为
        # ChannelPlanChecksService 的 prices 依赖（构造校验通过即证明可注入）。
        from commerce_ops.application.channel.plan_checks import (
            ChannelPlanChecksService,
            CurrentPricePort,
        )

        reader = CurrentPriceReader(prices=FakePriceStore(lambda k, s: price_record()))
        assert isinstance(reader, CurrentPricePort)

        class _AccountPortStub:
            def get_account(self, channel_account_key: str) -> Any:
                return None

        class _HeroPortStub:
            def check_members(self, members: Any, hero_version_refs: Any) -> HeroCheckResult:
                return HeroCheckResult(ok=True)

        class _InventoryPortStub:
            def check_available_units(self, internal_sku: str) -> Any:
                return None

        class _ResolverStub:
            def adapter_for(self, channel: Any) -> Any:
                return None

        service = ChannelPlanChecksService(
            accounts=_AccountPortStub(),
            prices=reader,
            heroes=_HeroPortStub(),
            inventory=_InventoryPortStub(),
            resolver=_ResolverStub(),
        )
        assert service is not None


# ===================================================================
# ChannelAdapterRegistry
# ===================================================================


class DupAdapterMap(Mapping[Any, Any]):
    """保留两个归一后同渠道 key 的自定义 Mapping（dict 字面量会把等价键折叠）。"""

    def __init__(self, pairs: Iterable[tuple[Any, Any]]) -> None:
        self._pairs = list(pairs)

    def __iter__(self) -> Iterator[Any]:
        return iter(k for k, _ in self._pairs)

    def __len__(self) -> int:
        return len(self._pairs)

    def __getitem__(self, key: Any) -> Any:
        for k, v in self._pairs:
            if k is key:
                return v
        raise KeyError(key)

    def items(self) -> Iterable[tuple[Any, Any]]:
        return iter(self._pairs)


class TestChannelAdapterRegistry:
    def test_adapter_for_registered_and_unregistered(self) -> None:
        adapter = FakeChannelAdapter()
        registry = ChannelAdapterRegistry(
            adapters={Channel.MERCADO_LIBRE: adapter}
        )
        assert registry.adapter_for(Channel.MERCADO_LIBRE) is adapter
        assert registry.adapter_for("mercado_libre") is adapter
        # 无注册渠道（平台合法但未注册）→ None。
        assert registry.adapter_for(Channel.PARIS) is None

    def test_string_key_normalized(self) -> None:
        adapter = FakeChannelAdapter()
        registry = ChannelAdapterRegistry(adapters={"mercado_libre": adapter})
        assert registry.adapter_for(Channel.MERCADO_LIBRE) is adapter

    def test_duplicate_normalized_key_rejected(self) -> None:
        a = FakeChannelAdapter()
        b = FakeChannelAdapter()
        # 两个不同字面 key 经规范都映射到同一 Channel → 构造期拒绝（dict 会
        # 把 str 与等价 StrEnum 键折叠掉，故用保留重复键的自定义 Mapping）。
        adapters: DupAdapterMap = DupAdapterMap(
            [("mercado_libre", a), (Channel.MERCADO_LIBRE, b)]
        )
        with pytest.raises(ConfigurationError) as exc:
            ChannelAdapterRegistry(adapters=adapters)
        assert exc.value.details == {
            "field": "channel",
            "reason": "duplicate_registration",
        }

    def test_wrong_adapter_type_rejected(self) -> None:
        with pytest.raises(InvalidArgumentError) as exc:
            ChannelAdapterRegistry(adapters={"mercado_libre": "not-an-adapter"})
        assert exc.value.details["reason"] == "adapter_invalid_type"

    def test_unknown_channel_key_rejected(self) -> None:
        # 平台不支持渠道 token → 构造期稳定拒绝。
        with pytest.raises(InvalidArgumentError):
            ChannelAdapterRegistry(adapters={"bogus_channel": FakeChannelAdapter()})

    def test_unknown_channel_query_rejected(self) -> None:
        registry = ChannelAdapterRegistry(adapters={"mercado_libre": FakeChannelAdapter()})
        with pytest.raises(InvalidArgumentError):
            registry.adapter_for("bogus_channel")

    def test_non_mapping_rejected(self) -> None:
        with pytest.raises(InvalidArgumentError):
            ChannelAdapterRegistry(adapters=[("mercado_libre", FakeChannelAdapter())])  # type: ignore[arg-type]


# ===================================================================
# ProductCoreHeroSelectionChecker
# ===================================================================


def _checker(
    sku_store: FakeSkuStore, hero_store: FakeHeroStore
) -> ProductCoreHeroSelectionChecker:
    return ProductCoreHeroSelectionChecker(skus=sku_store, heroes=hero_store)


def _assignment_a() -> Assignment:
    return Assignment(
        internal_sku=CATALOG_SKU_1,
        variant_id=VARIANT_1,
        variant_key=f"{PRODUCT}/{VARIANT_1}",
        product_key=PRODUCT,
    )


def _assignment_b() -> Assignment:
    return Assignment(
        internal_sku=CATALOG_SKU_2,
        variant_id=VARIANT_2,
        variant_key=f"{PRODUCT}/{VARIANT_2}",
        product_key=PRODUCT,
    )


class TestProductCoreHeroSelectionChecker:
    def test_shared_single_ref_covers_all_members(self) -> None:
        hero = version(
            version_id="h1",
            bindings=(binding(VARIANT_1, 1), binding(VARIANT_2, 2)),
        )
        checker = _checker(
            FakeSkuStore(
                {
                    CATALOG_SKU_1: _assignment_a(),
                    CATALOG_SKU_2: _assignment_b(),
                }
            ),
            FakeHeroStore({"h1": hero}),
        )
        members = [
            Member(CATALOG_SKU_1, _assignment_a().variant_key),
            Member(CATALOG_SKU_2, _assignment_b().variant_key),
        ]
        result = checker.check_members(members, ["h1"])
        assert isinstance(result, HeroCheckResult)
        assert result.ok is True
        assert result.missing_internal_skus == ()

    def test_one_to_one_refs_per_member(self) -> None:
        h1 = version(version_id="h1", bindings=(binding(VARIANT_1, 1),))
        h2 = version(version_id="h2", bindings=(binding(VARIANT_2, 2),))
        checker = _checker(
            FakeSkuStore(
                {CATALOG_SKU_1: _assignment_a(), CATALOG_SKU_2: _assignment_b()}
            ),
            FakeHeroStore({"h1": h1, "h2": h2}),
        )
        members = [
            Member(CATALOG_SKU_1, _assignment_a().variant_key),
            Member(CATALOG_SKU_2, _assignment_b().variant_key),
        ]
        result = checker.check_members(members, ["h1", "h2"])
        assert result.ok is True
        assert result.missing_internal_skus == ()

    def test_archived_version_is_usable(self) -> None:
        hero = version(
            version_id="h-a",
            status=HeroVersionStatus.ARCHIVED,
            bindings=(binding(VARIANT_1, 1),),
        )
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: _assignment_a()}), FakeHeroStore({"h-a": hero})
        )
        result = checker.check_members([Member(CATALOG_SKU_1)], ["h-a"])
        assert result.ok is True

    def test_missing_binding_returns_missing_sku(self) -> None:
        hero = version(version_id="h1", bindings=(binding(VARIANT_2, 2),))
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: _assignment_a()}), FakeHeroStore({"h1": hero})
        )
        result = checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert result.ok is False
        assert result.missing_internal_skus == (CATALOG_SKU_1,)

    def test_draft_version_ok_false_empty_missing(self) -> None:
        hero = version(
            version_id="h1",
            status=HeroVersionStatus.DRAFT,
            bindings=(binding(VARIANT_1, 1),),
        )
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: _assignment_a()}), FakeHeroStore({"h1": hero})
        )
        result = checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert result.ok is False
        assert result.missing_internal_skus == ()

    def test_missing_version_ok_false_empty_missing(self) -> None:
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: _assignment_a()}), FakeHeroStore({})
        )
        result = checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert result.ok is False
        assert result.missing_internal_skus == ()

    def test_invalid_ref_count_ok_false_empty_missing(self) -> None:
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: _assignment_a(), CATALOG_SKU_2: _assignment_b()}),
            FakeHeroStore({}),
        )
        members = [
            Member(CATALOG_SKU_1),
            Member(CATALOG_SKU_2),
        ]
        # 空 refs / 数量非 1 也非 members 数 → 无法确定归属。
        for refs in ([], ["h1", "h2", "h3"]):
            result = checker.check_members(members, refs)
            assert result.ok is False
            assert result.missing_internal_skus == ()

    def test_empty_members_never_ok(self) -> None:
        # 正常 Plan 永非空；薄适配 fail-closed：空 members（无论 refs 数量）
        # 一律 ok=False 空缺失，绝不把「无 member」判为全通过。
        checker = _checker(FakeSkuStore({}), FakeHeroStore({}))
        for refs in ([], ["h1"]):
            result = checker.check_members([], refs)
            assert result.ok is False
            assert result.missing_internal_skus == ()

    def test_variant_less_member_skips_variant_key_ownership(self) -> None:
        # member 只携带 internal_sku（无 variant_key）时跳过 variant_key 复核。
        hero = version(version_id="h1", bindings=(binding(VARIANT_1, 1),))
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: _assignment_a()}), FakeHeroStore({"h1": hero})
        )
        result = checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert result.ok is True

    # -- 归属漂移 / 仓库坏类型 → fail-closed ---------------------------------

    def test_sku_ownership_drift_fail_closed(self) -> None:
        hero = version(version_id="h1", bindings=(binding(VARIANT_1, 1),))
        wrong = Assignment(
            internal_sku="WRONG-SKU",
            variant_id=VARIANT_1,
            variant_key=f"{PRODUCT}/{VARIANT_1}",
            product_key=PRODUCT,
        )
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: wrong}), FakeHeroStore({"h1": hero})
        )
        with pytest.raises(InvalidStateError) as exc:
            checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert exc.value.details == {"field": "skus", "reason": "sku_identity_drift"}

    def test_variant_ownership_drift_fail_closed(self) -> None:
        hero = version(version_id="h1", bindings=(binding(VARIANT_1, 1),))
        # assignment.variant_key 与 member.variant_key 不一致 → variant 漂移。
        wrong = Assignment(
            internal_sku=CATALOG_SKU_1,
            variant_id=VARIANT_1,
            variant_key="another-product/var-zz",
            product_key=PRODUCT,
        )
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: wrong}), FakeHeroStore({"h1": hero})
        )
        with pytest.raises(InvalidStateError) as exc:
            checker.check_members([Member(CATALOG_SKU_1, f"{PRODUCT}/{VARIANT_1}")], ["h1"])
        assert exc.value.details == {"field": "skus", "reason": "variant_identity_drift"}

    def test_product_ownership_drift_fail_closed(self) -> None:
        hero = version(
            version_id="h1",
            product_key="OTHER-PRODUCT",
            bindings=(binding(VARIANT_1, 1),),
        )
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: _assignment_a()}), FakeHeroStore({"h1": hero})
        )
        with pytest.raises(InvalidStateError) as exc:
            checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert exc.value.details == {"field": "heroes", "reason": "product_identity_drift"}

    def test_member_sku_not_found_in_source_fail_closed(self) -> None:
        hero = version(version_id="h1", bindings=(binding(VARIANT_1, 1),))
        checker = _checker(FakeSkuStore({}), FakeHeroStore({"h1": hero}))
        with pytest.raises(InvalidStateError) as exc:
            checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert exc.value.details == {"field": "skus", "reason": "member_sku_not_found"}

    def test_bad_hero_type_fail_closed(self) -> None:
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: _assignment_a()}),
            FakeHeroStore({"h1": "not-hero-version"}),
        )
        with pytest.raises(InvalidStateError) as exc:
            checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert exc.value.details == {"field": "heroes", "reason": "hero_version_invalid_type"}

    def test_bad_assignment_shape_fail_closed(self) -> None:
        hero = version(version_id="h1", bindings=(binding(VARIANT_1, 1),))
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: "junk-assignment"}),
            FakeHeroStore({"h1": hero}),
        )
        with pytest.raises(InvalidStateError) as exc:
            checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert exc.value.details == {"field": "skus", "reason": "dependency_drift"}

    def test_dependency_non_stable_exception_wrapped(self) -> None:
        hero = version(version_id="h1", bindings=(binding(VARIANT_1, 1),))
        hero_store = FakeHeroStore({"h1": hero})
        sku_store = FakeSkuStore({CATALOG_SKU_1: _FAIL})
        checker = _checker(sku_store, hero_store)
        with pytest.raises(InvalidStateError) as exc:
            checker.check_members([Member(CATALOG_SKU_1)], ["h1"])
        assert exc.value.details == {"field": "skus", "reason": "dependency_failure"}
        assert "boom" not in str(exc.value)

    def test_missing_method_dependency_rejected(self) -> None:
        with pytest.raises(InvalidArgumentError):
            ProductCoreHeroSelectionChecker(
                skus=object(), heroes=FakeHeroStore({})  # type: ignore[arg-type]
            )

    def test_invalid_members_type(self) -> None:
        hero = version(version_id="h1", bindings=(binding(VARIANT_1, 1),))
        checker = _checker(
            FakeSkuStore({CATALOG_SKU_1: _assignment_a()}), FakeHeroStore({"h1": hero})
        )
        with pytest.raises(InvalidArgumentError):
            checker.check_members("SKU-A", ["h1"])  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            checker.check_members([Member(CATALOG_SKU_1)], "h1")  # type: ignore[arg-type]

    def test_protocol_conformance(self) -> None:
        # ProductCoreHeroSelectionChecker 结构兼容 plan_checks.HeroSelectionPort。
        checker = _checker(FakeSkuStore({}), FakeHeroStore({}))
        from commerce_ops.application.channel.plan_checks import HeroSelectionPort

        assert isinstance(checker, HeroSelectionPort)
