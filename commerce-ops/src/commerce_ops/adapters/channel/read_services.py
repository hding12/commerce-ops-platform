"""渠道只读服务（S6-05D；基于 S6-03D 已归一 ChannelAdapter Bridge）。

定位：在 ``ChannelAdapterBridge``（已归一、异常分类完毕的平台 Adapter 面）之上
提供三族**只读**运营能力，供账号总览 / 官方类目查询 / 单 Listing 实时详情等
入口复用：

- ``check_account``：账号轻量检查。渠道已分类失败与不确定传输失败**归一为
  ``ok=False`` 的安全 ``AccountCheckResult``**（不抛异常、不自动重试）：只有
  ``authentication`` 类失败才置 ``authorized=False``（明确未授权）；
  ``account``/``rate_limit``/``channel_unavailable``/传输失败保持
  ``authorized=True``（不错误宣称未授权，仅表示本次检查未通过）；未知编程
  异常与坏返回类型**原样传播**（fail-closed，不吞）。``check(account)`` 为 web
  ``ChannelAccountCheckService`` 结构兼容别名（内部调用 ``check_account``）。
- ``search_categories`` / ``get_attribute_schema``：官方类目查询。每次调用恰执行
  一次对应 Adapter 方法并返回平台冻结 DTO；已分类失败/传输失败转换为**稳定安全
  ``CommerceOpsError``**（固定文案 + 稳定 field/reason），未知异常原样传播；
  结果**从不缓存为实时**（不接触 SnapshotStore）。``attribute_schema(account,
  category_id)`` 为 web ``ChannelCatalogService`` 结构兼容入口（内部调用
  ``get_attribute_schema``）。
- ``read_listing``：单 Listing 实时读取。每次调用恰执行一次 ``adapter.read_listing``；
  成功构造 ``ObservedSnapshot`` 并经注入的 ``SnapshotStore.put`` 保存后返回
  succeeded/current；失败（已分类 / 传输 / 渠道确认目标不存在）读取
  ``SnapshotStore.get`` **至多一次**，并对历史快照严格核验：类型必须是平台
  ``ObservedSnapshot``；``listing_key``/``channel_account_key``/``channel`` 与请求
  一致；``external_listing_id`` 若存在也必须与请求 Listing 一致——漂移或坏类型
  fail-closed（抛稳定错误，**不返回 stale**）；核验通过才返回 failed + 安全
  ``ChannelError`` + stale 历史或 None——绝不伪装实时、不自动重试。
  ``query(account, listing)`` 为 web ``ChannelListingLiveQueryService`` 结构兼容
  别名（内部调用 ``read_listing``）。

边界与纪律（本模块 docstring 即契约）：

1. **注册/分派**：构造时注入 ``channel → ChannelAdapterBridge`` 注册表；key 经平台
   ``parse_channel`` 精确归一，同一渠道重复注册或 key 与 Bridge 固定渠道不一致
   **构造期拒绝**。每次调用按请求身份的 channel 分派，账号 channel 未注册 /
   请求内部 channel 漂移 **fail-closed 拒绝（零 Adapter 调用、零 Store 访问）**。
2. **身份严格一致**：成功观测快照的 ``listing_key``/``channel_account_key``/
   ``channel``/``external_listing_id`` 与请求身份一致；账号与 Listing 的 channel /
   account key 漂移、Listing 尚无外部 ID、Adapter 返回的外部 ID 与请求身份漂移，
   均拒绝（不保存、不伪装实时、不读取历史）。
3. **失败归一不回显**：本模块产生的任何公开错误（消息、details、str、repr）都不
   包含 credential_ref、config_profile 内容、渠道原文或请求原值——只含固定文案与
   稳定 field/reason token。已分类渠道失败携带的平台 ``ChannelError`` 数据本身已
   由平台构造器脱敏，原样透传。
4. **只读**：本模块只调用 Bridge 的 4 个只读方法面，不发布/不更新/不同步写、
   不访问 Repository / secrets / 文件；``SnapshotStore`` 是**本模块声明的
   runtime_checkable 最小 Port**（``put(snapshot)`` / ``get(account_key,
   listing_key)``），真实 ``SQLiteObservedSnapshotRepository`` 结构兼容。
5. **无重试**：任何路径都只做一次渠道调用、一次成功写入或至多一次历史读取，
   绝不自动重试、绝不把 stale 历史伪装成 current。

本模块只依赖平台纯合同层（``commerce_ops.application.channel`` 只读导入）、
``adapters.channel.bridge`` 与标准库；不导入任何渠道包。测试用同接口 fake
Bridge 与 fake SnapshotStore，不访问网络与真实凭证。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.channel.accounts import Channel, ChannelAccount, parse_channel
from commerce_ops.application.channel.adapter import (
    AccountCheckResult,
    AttributeSchemaResult,
    CategorySearchResult,
    CategoryTreeResult,
    MercadoCategoryTreeResult,
    ParisPricingOptionsResult,
    ListingStatusResult,
    SizeGridResult,
)
from commerce_ops.application.channel.errors import ChannelError
from commerce_ops.application.channel.listings import ChannelListing
from commerce_ops.application.channel.snapshots import (
    ChannelQueryResult,
    ObservedSnapshot,
    QueryStatus,
)
from commerce_ops.application.contracts import utc_now
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)

from .bridge import (
    ChannelAdapterBridge,
    ChannelBridgeError,
    ChannelBridgeTransportError,
)

# ---------------------------------------------------------------------------
# 固定安全文案（本模块自有；不回显渠道原文 / 请求内容 / 凭证值）
# ---------------------------------------------------------------------------

_CHECK_FAILED = "channel account check failed; the account is not usable right now"
_CHECK_TRANSPORT = "channel account check failed; the channel could not be reached"
_CHECK_NOT_AUTHORIZED = "channel account check failed; the account is not authorized"
_CHECK_RATE_LIMITED = "channel account check failed; the channel is rate limiting requests"
_CHECK_UNAVAILABLE = "channel account check failed; the channel is unavailable"

_CATALOG_CREDENTIAL = "the official channel data could not be queried: credentials are not usable"
_CATALOG_RATE_LIMITED = "the official channel data could not be queried: the channel is rate limiting requests"
_CATALOG_UNAVAILABLE = "the official channel data could not be queried: the channel is unavailable"
_CATALOG_TRANSPORT = "the official channel data could not be queried: the channel could not be reached"

_READ_TRANSPORT = "the listing could not be read from the channel; its current state is unknown"
_READ_NOT_FOUND = "the listing was not found on the channel"

#: 已分类 kind token → (authorized, 固定文案)：只有 authentication 类才宣称未授权；
#: 其余失败保持 authorized=True（ok=False 只表示本次检查未通过，不错误否定授权）。
_CHECK_OUTCOMES: Mapping[str, tuple[bool, str]] = {
    "authentication": (False, _CHECK_NOT_AUTHORIZED),
    "account": (True, _CHECK_FAILED),
    "rate_limit": (True, _CHECK_RATE_LIMITED),
    "channel_unavailable": (True, _CHECK_UNAVAILABLE),
}

# ---------------------------------------------------------------------------
# SnapshotStore Port（本模块声明的最小只读缓存面）
# ---------------------------------------------------------------------------


@runtime_checkable
class SnapshotStore(Protocol):
    """最近成功 Observed Snapshot 的读写 Port（S6-05D）。

    实现（真实 ``SQLiteObservedSnapshotRepository`` 或测试 fake）负责按
    ``(channel_account_key, listing_key)`` 保存/读取最近成功观测；本服务只按
    Port 使用：成功读取后 ``put`` 恰一次、失败读取后 ``get`` 至多一次。
    """

    def put(self, snapshot: ObservedSnapshot) -> ObservedSnapshot | None:
        """保存一次成功观测快照；仅接受比既有记录更新的观测（stale 拒绝）。"""
        ...

    def get(self, channel_account_key: str, listing_key: str) -> ObservedSnapshot | None:
        """返回该 (account, listing) 最近成功快照；从未成功过返回 None。"""
        ...


def _kind_token(kind: object) -> str:
    """取平台 ``ChannelFailureKind`` 的稳定 token（成员或字符串均接受）。"""
    if isinstance(kind, str):
        return kind
    value = getattr(kind, "value", None)
    if isinstance(value, str):
        return value
    raise TypeError("channel failure kind must carry a stable token")


# ---------------------------------------------------------------------------
# 值键敏感守卫（与 Repository 语义一致：命名敏感的观测值一律拒绝）
# ---------------------------------------------------------------------------

#: 归一（小写、去非字母数字）后的敏感命名子串；任一命中即拒绝。
_SENSITIVE_VALUE_TERMS: tuple[str, ...] = (
    "accesstoken",
    "clientsecret",
    "password",
    "credential",
    "privatekey",
    "apikey",
    "authorization",
    "auth",
    "session",
    "cookie",
    "secret",
)


def _reject_sensitive_value_keys(values: Mapping[str, Any]) -> None:
    """拒绝命名敏感的观测值键（零写入、fail-closed，不回显键名/值）。"""
    for key in values:
        if not isinstance(key, str):
            raise InvalidArgumentError(
                "observed values must use string keys",
                details={"field": "values", "reason": "invalid_key_type"},
            )
        normalized = "".join(ch for ch in key.lower() if ch.isalnum())
        if any(term in normalized for term in _SENSITIVE_VALUE_TERMS):
            raise InvalidArgumentError(
                "observed values must not use sensitive field names",
                details={"field": "values", "reason": "sensitive_key"},
            )


# ---------------------------------------------------------------------------
# ChannelReadServices
# ---------------------------------------------------------------------------


class ChannelReadServices:
    """渠道只读服务（S6-05D；strict 注册/分派 + 归一化失败语义）。

    构造参数：

    - ``adapters``：``channel → ChannelAdapterBridge`` 注册表（key 可为平台
      ``Channel`` 或 token 字符串）。key 经 ``parse_channel`` 精确归一；同一渠道
      重复注册、key 与该 Bridge 固定渠道不一致，**构造期 fail-closed 拒绝**。
    - ``snapshot_store``：``SnapshotStore`` 实现（成功观测 put / 失败历史 get）。
    - ``now``：可注入时钟（返回 tz-aware datetime）；默认 ``utc_now``。

    调用语义（详见模块 docstring）：账号检查失败归一为 ``ok=False`` 的
    ``AccountCheckResult``；类目查询失败抛稳定 ``CommerceOpsError``；单 Listing
    实时读取返回 ``ChannelQueryResult``（succeeded/current 或 failed + stale/None）。
    未注册渠道 / 身份漂移 / 敏感观测值 / 坏返回一律 fail-closed；未知编程异常
    **原样传播**；任何路径都不自动重试。
    """

    def __init__(
        self,
        *,
        adapters: Mapping[Channel | str, ChannelAdapterBridge],
        snapshot_store: SnapshotStore,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        registry: dict[Channel, ChannelAdapterBridge] = {}
        if not isinstance(adapters, Mapping):
            raise InvalidArgumentError(
                "channel adapters must be a mapping of channel to adapter bridge",
                details={"field": "adapters", "reason": "invalid_type"},
            )
        for key, bridge in adapters.items():
            channel = parse_channel(key)
            if not isinstance(bridge, ChannelAdapterBridge):
                raise InvalidArgumentError(
                    "registered channel adapter must be a ChannelAdapterBridge",
                    details={"field": "adapter", "reason": "invalid_type"},
                )
            if bridge.channel is not channel:
                raise ConfigurationError(
                    "registered adapter channel does not match its registration key",
                    details={"field": "adapter", "reason": "channel_mismatch"},
                )
            if channel in registry:
                raise ConfigurationError(
                    "a channel adapter is registered more than once",
                    details={"field": "channel", "reason": "duplicate_registration"},
                )
            registry[channel] = bridge
        if not callable(getattr(snapshot_store, "put", None)) or not callable(
            getattr(snapshot_store, "get", None)
        ):
            raise InvalidArgumentError(
                "snapshot_store must expose put(snapshot) and get(account_key, listing_key)",
                details={"field": "snapshot_store", "reason": "missing_method"},
            )
        self._adapters = registry
        self._snapshot_store = snapshot_store
        self._clock = now if now is not None else utc_now

    # -- 分派与身份 ---------------------------------------------------------

    def _bridge_for(self, channel: Channel) -> ChannelAdapterBridge:
        """按请求 channel 分派；未注册 fail-closed（零 Adapter 调用）。"""
        bridge = self._adapters.get(channel)
        if bridge is None:
            raise ConfigurationError(
                "no channel adapter is registered for this account channel",
                details={"field": "channel", "reason": "not_registered"},
            )
        return bridge

    @staticmethod
    def _require_same_identity(account: ChannelAccount, listing: ChannelListing) -> None:
        """请求内部身份一致门禁（漂移 fail-closed；零 Adapter / Store 访问）。"""
        if listing.channel is not account.channel:
            raise InvalidArgumentError(
                "the listing channel does not match the account channel",
                details={"field": "listing", "reason": "channel_mismatch"},
            )
        if listing.channel_account_key != account.channel_account_key:
            raise InvalidArgumentError(
                "the listing does not belong to the account",
                details={"field": "listing", "reason": "account_mismatch"},
            )

    # -- 账号轻量检查 -------------------------------------------------------

    def check_account(self, account: ChannelAccount) -> AccountCheckResult:
        """轻量检查账号可用性：每次恰调用一次 ``adapter.check_account``。

        已分类失败/传输失败归一为 ``ok=False`` 的安全 ``AccountCheckResult``
        （不抛异常、不自动重试）：只有 ``authentication`` 类失败才置
        ``authorized=False``，其余失败保持 ``authorized=True``；其余异常原样传播。
        """
        bridge = self._bridge_for(account.channel)
        try:
            return bridge.check_account(account)
        except ChannelBridgeError as exc:
            token = _kind_token(exc.channel_error.kind)
            authorized, message = _CHECK_OUTCOMES.get(token, (True, _CHECK_FAILED))
            return AccountCheckResult(ok=False, authorized=authorized, message=message)
        except ChannelBridgeTransportError:
            return AccountCheckResult(ok=False, authorized=True, message=_CHECK_TRANSPORT)

    def check(self, account: ChannelAccount) -> AccountCheckResult:
        """web ``ChannelAccountCheckService`` 结构兼容入口；语义与 ``check_account`` 相同。"""
        return self.check_account(account)

    # -- 官方类目查询（成功返回冻结 DTO；失败抛稳定 CommerceOpsError） ------

    def public_picture_variants(self, account, listing, picture_id):
        self._require_same_identity(account, listing)
        return self._bridge_for(account.channel).public_picture_variants(account, listing, picture_id)

    def paris_stock_repair_snapshot(self, account, listing):
        return self._bridge_for(account.channel).paris_stock_repair_snapshot(account, listing)

    def public_media_repair_snapshot(self, account, listing):
        self._require_same_identity(account, listing)
        return self._bridge_for(account.channel).public_media_repair_snapshot(account, listing)

    def search_categories(
        self, account: ChannelAccount, search_term: str
    ) -> CategorySearchResult:
        """官方类目搜索：每次恰调用一次 ``adapter.search_categories``。

        已分类失败/传输失败转换为稳定 ``CommerceOpsError``；未知异常原样传播；
        结果不缓存为实时（不接触 SnapshotStore）。
        """
        bridge = self._bridge_for(account.channel)
        try:
            return bridge.search_categories(account, search_term)
        except ChannelBridgeError as exc:
            raise _catalog_error(exc.channel_error) from exc
        except ChannelBridgeTransportError as exc:
            raise _catalog_transport_error() from exc

    def mercado_category_tree(self, account: ChannelAccount, category_id: str | None = None) -> MercadoCategoryTreeResult:
        if account.channel is not Channel.MERCADO_LIBRE:
            raise ConfigurationError("the selected channel does not expose Mercado categories", details={"field": "channel", "reason": "unsupported"})
        bridge = self._bridge_for(account.channel)
        try:
            return bridge.get_mercado_category_tree(account, category_id)
        except ChannelBridgeError as exc:
            raise _catalog_error(exc.channel_error) from exc
        except ChannelBridgeTransportError as exc:
            raise _catalog_transport_error() from exc

    def get_attribute_schema(
        self, account: ChannelAccount, category_id: str
    ) -> AttributeSchemaResult:
        """官方类目属性 schema：每次恰调用一次 ``adapter.get_attribute_schema``。

        已分类失败/传输失败转换为稳定 ``CommerceOpsError``；未知异常原样传播；
        结果不缓存为实时（不接触 SnapshotStore）。
        """
        bridge = self._bridge_for(account.channel)
        try:
            return bridge.get_attribute_schema(account, category_id)
        except ChannelBridgeError as exc:
            raise _catalog_error(exc.channel_error) from exc
        except ChannelBridgeTransportError as exc:
            raise _catalog_transport_error() from exc

    def attribute_schema(
        self, account: ChannelAccount, category_id: str
    ) -> AttributeSchemaResult:
        """web ``ChannelCatalogService`` 结构兼容入口；语义与 ``get_attribute_schema``
        相同（每次恰调用一次 Adapter，失败转稳定 ``CommerceOpsError``）。"""
        return self.get_attribute_schema(account, category_id)

    def pricing_options(self, account: ChannelAccount, category_id: str | None = None) -> ParisPricingOptionsResult:
        """按账号读取官方价格类型和店铺价格标识。"""
        if category_id is None:
            result = self._paris_catalog_read(account, None, "get_pricing_options")
        else:
            result = self._paris_catalog_read(account, None, "get_pricing_options", category_id)
        if not isinstance(result, ParisPricingOptionsResult):
            raise InvalidStateError(
                "channel pricing query returned an invalid result",
                details={"field": "paris_pricing", "reason": "invalid_result"},
            )
        if category_id is not None and (
            result.category_id != category_id or result.eligible_channel_ids is None
        ):
            raise InvalidStateError(
                "channel category eligibility could not be verified",
                details={"field": "eligible_channel_ids", "reason": "invalid_result"},
            )
        return result

    def category_tree(
        self, account: ChannelAccount, family_id: str
    ) -> CategoryTreeResult:
        """读取 Paris 家族下的真实类目树；不回退为家族 ID。"""
        result = self._paris_catalog_read(account, family_id, "get_category_tree")
        if not isinstance(result, CategoryTreeResult) or result.family_id != family_id:
            raise InvalidStateError(
                "channel category tree returned an invalid result",
                details={"field": "family_id", "reason": "invalid_result"},
            )
        return result

    def variant_attribute_schema(
        self, account: ChannelAccount, family_id: str
    ) -> AttributeSchemaResult:
        """变体属性与商品属性分开读取，保留平台作用域。"""
        result = self._paris_catalog_read(account, family_id, "get_variant_attribute_schema")
        if not isinstance(result, AttributeSchemaResult) or result.category_id != family_id:
            raise InvalidStateError(
                "channel variant schema returned an invalid result",
                details={"field": "family_id", "reason": "invalid_result"},
            )
        return result

    def _paris_catalog_read(self, account: ChannelAccount, family_id: str | None, method_name: str, *args: object):
        if account.channel is not Channel.PARIS:
            raise ConfigurationError(
                "the selected channel does not expose Paris classification",
                details={"field": "channel", "reason": "unsupported"},
            )
        method = getattr(self._bridge_for(account.channel), method_name, None)
        if not callable(method):
            raise ConfigurationError(
                "the selected channel does not expose this classification query",
                details={"field": "category", "reason": "unsupported"},
            )
        try:
            if family_id is None:
                return method(account, *args)
            return method(account, family_id, *args)
        except ChannelBridgeError as exc:
            raise _catalog_error(exc.channel_error) from exc
        except ChannelBridgeTransportError as exc:
            raise _catalog_transport_error() from exc

    def size_grid_schema(
        self, account: ChannelAccount, category_id: str, gender: str | None = None, grid_id: str | None = None
    ) -> SizeGridResult:
        """类目尺码表与真实行查询；旧渠道未提供能力时稳定配置失败。"""
        bridge = self._bridge_for(account.channel)
        method = getattr(bridge, "get_size_grid_schema", None)
        if not callable(method):
            raise ConfigurationError(
                "the selected channel does not expose size grid queries",
                details={"field": "size_grid", "reason": "unsupported"},
            )
        try:
            result = method(account, category_id, gender, grid_id)
        except ChannelBridgeError as exc:
            raise _catalog_error(exc.channel_error) from exc
        except ChannelBridgeTransportError as exc:
            raise _catalog_transport_error() from exc
        if not isinstance(result, SizeGridResult):
            raise InvalidStateError(
                "channel size grid query returned an invalid result",
                details={"field": "size_grid", "reason": "invalid_result"},
            )
        return result

    def get_size_grid(
        self, account: ChannelAccount, category_id: str, gender: str | None = None, grid_id: str | None = None
    ) -> SizeGridResult:
        return self.size_grid_schema(account, category_id, gender, grid_id)

    # -- 单 Listing 实时读取（成功保存快照；失败显式返回历史/None） ---------

    def read_listing(
        self, account: ChannelAccount, listing: ChannelListing
    ) -> ChannelQueryResult:
        """实时读取单个 Listing：每次恰调用一次 ``adapter.read_listing``。

        - 成功（found 且外部 ID 与请求身份一致）：构造 ``ObservedSnapshot`` 并经
          ``SnapshotStore.put`` 保存一次，返回 succeeded/current。
        - 失败（已分类 / 传输 / 渠道确认目标不存在）：读取 ``SnapshotStore.get``
          至多一次，返回 failed + 安全 ``ChannelError`` + stale 历史或 None。
        - 请求身份漂移 / Listing 无外部 ID / 外部 ID 漂移 / 敏感观测值 /
          坏返回类型：fail-closed（不保存、不读取历史、不伪装实时）。
        """
        bridge = self._bridge_for(account.channel)
        self._require_same_identity(account, listing)
        if not listing.external_listing_id:
            raise InvalidArgumentError(
                "the listing has no external id yet; a live channel read is not possible",
                details={"field": "external_listing_id", "reason": "missing"},
            )
        queried_at = self._clock()
        try:
            result = bridge.read_listing(account, listing)
        except ChannelBridgeError as exc:
            return self._failed_result(
                exc.channel_error, queried_at=queried_at, account=account, listing=listing
            )
        except ChannelBridgeTransportError:
            return self._failed_result(
                self._synthetic_read_error(_READ_TRANSPORT, "channel_unavailable", queried_at),
                queried_at=queried_at,
                account=account,
                listing=listing,
            )
        return self._succeeded_result(result, queried_at, account, listing)

    def stock_batch(self, account, rows):
        for row in rows:
            self._require_same_identity(account, row)
        bridge = self._bridge_for(account.channel)
        queried_at = self._clock()
        try:
            found = bridge.read_stock_batch(account, rows)
        except ChannelBridgeError as exc:
            return None if exc.channel_error.kind == "rate_limit" else set()
        except ChannelBridgeTransportError:
            return set()
        done = set()
        for row in rows:
            result = found.get(row.external_listing_id)
            if (
                result
                and self._succeeded_result(result, queried_at, account, row).is_current
            ):
                done.add(row.external_listing_id)
        return done

    def query(self, account: ChannelAccount, listing: ChannelListing) -> ChannelQueryResult:
        """web ``ChannelListingLiveQueryService`` 结构兼容入口；语义与 ``read_listing``
        相同（成功保存快照 / 失败返回核验后的 stale 历史或 None）。"""
        return self.read_listing(account, listing)

    def _succeeded_result(
        self,
        result: ListingStatusResult,
        queried_at: datetime,
        account: ChannelAccount,
        listing: ChannelListing,
    ) -> ChannelQueryResult:
        """把成功的实时读取构造为快照并保存一次；身份/内容违约 fail-closed。"""
        if result.found is not True:
            return self._failed_result(
                self._synthetic_read_error(_READ_NOT_FOUND, "listing", queried_at),
                queried_at=queried_at,
                account=account,
                listing=listing,
            )
        if result.external_listing_id != listing.external_listing_id:
            # Adapter 返回的外部 ID 与请求身份漂移：拒绝保存、拒绝伪装实时。
            raise InvalidArgumentError(
                "the channel read result does not match the requested listing identity",
                details={"field": "external_listing_id", "reason": "drift"},
            )
        values = dict(result.values)
        _reject_sensitive_value_keys(values)
        if values.get("moderation.query_status") in ("failed","skipped"):
            previous = self._snapshot_store.get(
                account.channel_account_key, listing.listing_key
            )
            if previous is not None:
                if not isinstance(previous, ObservedSnapshot):
                    raise ConfigurationError(
                        "stored snapshot store returned a non-snapshot value",
                        details={"field": "snapshot", "reason": "invalid_type"},
                    )
                if (
                    previous.listing_key != listing.listing_key
                    or previous.channel_account_key != account.channel_account_key
                    or previous.channel != listing.channel
                    or previous.external_listing_id != listing.external_listing_id
                ):
                    raise ConfigurationError(
                        "stored snapshot identity does not match the requested listing",
                        details={"field": "snapshot", "reason": "drift"},
                    )
                old_values = previous.values
                if values.get("moderation.query_status") == "skipped":
                    values.update(
                        {
                            k: v
                            for k, v in old_values.items()
                            if k.startswith("moderation.")
                        }
                    )
                    values["moderation.is_stale"] = 1
                old_status = old_values.get("moderation.query_status")
                retained = old_values.get("moderation.is_stale") == 1
                has_observation = isinstance(old_values.get("moderation.observed_at"), str)
                if has_observation and (old_status == "succeeded" or retained):
                    for key, value in old_values.items():
                        if key.startswith("moderation.") and key not in {
                            "moderation.query_status",
                            "moderation.error_code",
                            "moderation.queried_at",
                            "moderation.is_stale",
                        }:
                            values[key] = value
                    values["moderation.is_stale"] = 1
        snapshot = ObservedSnapshot(
            listing_key=listing.listing_key,
            channel=listing.channel,
            channel_account_key=account.channel_account_key,
            observed_at=result.observed_at,
            external_listing_id=listing.external_listing_id,
            values=values,
        )
        # 成功观测恰保存一次；Store 自身违约（stale/冲突/损坏）原样传播。
        self._snapshot_store.put(snapshot)
        return ChannelQueryResult(
            query_status=QueryStatus.SUCCEEDED,
            queried_at=queried_at,
            snapshot=snapshot,
            failure=None,
        )

    def _failed_result(
        self,
        failure: ChannelError,
        *,
        queried_at: datetime,
        account: ChannelAccount,
        listing: ChannelListing,
    ) -> ChannelQueryResult:
        """失败读取历史快照**至多一次**；对历史快照严格核验后返回 failed + stale
        或 None（绝不伪装实时、不返回漂移/坏类型历史）。

        核验：类型必须是平台 ``ObservedSnapshot``；``listing_key`` /
        ``channel_account_key`` / ``channel`` 必须与请求一致；
        ``external_listing_id`` 若存在必须与请求 Listing 一致。漂移或坏类型
        fail-closed（抛稳定 ``ConfigurationError``，不返回 stale）。
        """
        stale = self._snapshot_store.get(account.channel_account_key, listing.listing_key)
        if stale is not None:
            if not isinstance(stale, ObservedSnapshot):
                raise ConfigurationError(
                    "stored snapshot store returned a non-snapshot value",
                    details={"field": "snapshot", "reason": "invalid_type"},
                )
            if (
                stale.listing_key != listing.listing_key
                or stale.channel_account_key != account.channel_account_key
                or stale.channel != listing.channel
            ):
                raise ConfigurationError(
                    "stored snapshot identity does not match the requested listing",
                    details={"field": "snapshot", "reason": "drift"},
                )
            if (
                stale.external_listing_id is not None
                and stale.external_listing_id != listing.external_listing_id
            ):
                raise ConfigurationError(
                    "stored snapshot external listing id does not match the request",
                    details={"field": "snapshot", "reason": "drift"},
                )
        return ChannelQueryResult(
            query_status=QueryStatus.FAILED,
            queried_at=queried_at,
            snapshot=stale,
            failure=failure,
        )

    @staticmethod
    def _synthetic_read_error(message: str, kind_token: str, occurred_at: datetime) -> ChannelError:
        """构造服务自有的安全 ``ChannelError``（固定文案；不回显请求内容）。"""
        return ChannelError(
            kind=kind_token,
            message=message,
            code=None,
            details=None,
            occurred_at=occurred_at,
        )


# ---------------------------------------------------------------------------
# 类目查询失败 → 稳定 CommerceOpsError（固定文案 + 稳定 field/reason）
# ---------------------------------------------------------------------------


def _catalog_error(channel_error: ChannelError) -> CommerceOpsError:
    """把已分类渠道失败转换为稳定安全 ``CommerceOpsError``（不回显渠道正文）。

    kind token 只决定固定文案与稳定 reason：凭证/账号类 → ``ConfigurationError``
    （credentials not usable）；限流/渠道不可用等其余 → ``InvalidStateError``。
    """
    token = _kind_token(channel_error.kind)
    if token in ("authentication", "account"):
        return ConfigurationError(
            _CATALOG_CREDENTIAL,
            details={"field": "channel", "reason": "credential_unavailable"},
        )
    if token == "rate_limit":
        return InvalidStateError(
            _CATALOG_RATE_LIMITED,
            details={"field": "channel", "reason": "rate_limited"},
        )
    return InvalidStateError(
        _CATALOG_UNAVAILABLE,
        details={"field": "channel", "reason": "channel_unavailable"},
    )


def _catalog_transport_error() -> CommerceOpsError:
    """不确定传输失败 → 稳定 ``InvalidStateError``（只读查询不误报实时结果）。"""
    return InvalidStateError(
        _CATALOG_TRANSPORT,
        details={"field": "channel", "reason": "channel_unavailable"},
    )
