"""生产 Channel 组合的确定性薄适配层（S7-01y；只读、无 IO / 网络 / 凭证）。

定位：给「生产 Channel 组合（composition）」提供把真实只读仓库/服务绑定到平台
纯合同上的**确定性薄适配层**——不引入 Web / CLI / 网络 / 凭证读取，也不做任何
存储写。本模块四族对象各自把**组合注入的真实只读依赖**转换成带严格复核的
稳定公开面：

- ``ChannelAccountReader``：包装带 ``get_account`` 的真实账号只读 store
  （组合绑定平台账号存储窄面）。公开 ``get_account`` 与 ``account_for`` 两个
  **只读同义面**：不存在原样返回 None；返回**非 ``ChannelAccount``** 或返回
  账号的 ``channel_account_key`` 与请求键**漂移** → 稳定 ``CommerceOpsError``
  fail-closed；**不缓存、不读取凭证**。
- ``CurrentPriceReader``：包装带 ``current(channel_account_key, internal_sku)``
  的真实当前售价只读仓库（与 ``plan_checks.CurrentPricePort`` / 真实
  ``SQLiteChannelPriceRepository`` 同签名）。公开
  ``current_price(channel_account_key, internal_sku)``：None 原样返回；严格复核
  返回 ``ChannelPriceRecord`` 的 ``channel_account_key`` 与 ``internal_sku`` 与
  请求键一致（**不猜 channel**：窄面不携带账号/channel）；坏类型 / 归属漂移 →
  稳定 ``CommerceOpsError`` fail-closed。本 Reader 直接 conform
  ``plan_checks.CurrentPricePort``，可注入 ``ChannelPlanChecksService``。
- ``ChannelAdapterRegistry``：构造时把 ``Channel`` / 字符串 key 经平台
  ``parse_channel`` **规范为唯一 ``Channel``**，逐项按 ``ChannelAdapter`` Protocol
  复核；重复规范 key 或非 ``ChannelAdapter`` 对象在**构造期拒绝**（fail-closed）。
  ``adapter_for(channel)`` 只读返回注册对象，无注册返回 None；**不做动态导入、
  不访问网络**。
- ``ProductCoreHeroSelectionChecker``：包装 ``get_by_internal_sku``（SKU → 变体
  assignment）与 ``get``（hero 版本只读仓库）两个真实只读仓库，实现
  ``plan_checks.HeroSelectionPort`` 语义的 ``check_members(members,
  hero_version_refs) -> HeroCheckResult``（不缓存状态；同输入结果确定）。

纪律（本模块 docstring 即契约）：

1. **只读 / 无副作用**：所有公开面只做读并返回；构造不产生任何文件 / 环境 /
   网络 / 凭证访问；不缓存运行期数据（同一实例重复调用只是重读注入仓库）。
2. **构造期显式注入**：注入依赖（带方法）在构造期按 runtime_checkable Protocol
   复核，缺方法面 → 稳定 ``InvalidArgumentError``（不回显输入）。
3. **调用封装**：依赖抛出的既有稳定 ``CommerceOpsError`` 原样透传；其余任何
   异常（含 product-core / 运行时错误）统一转为固定稳定 ``InvalidStateError``
   （details 只含 field + reason），原异常经 ``__cause__`` 保留给受控日志——绝
   不把非稳定异常或正文泄漏给调用方。
4. **复核 fail-closed**：仓库返回坏类型 / 身份归属漂移一律抛稳定错误（不回显
   值）；``None`` 属「不存在」语义时按各自契约**原样返回 None** 或转结果。
5. **不回显**：任何公开错误消息 / details / repr 都不含账号 / SKU / 版本 /
   variant / product / 异常正文 / 凭证值——只含固定文案与稳定 field + reason。
6. **无猜测**：hero 覆盖检查按 **assignment 的 ``variant_id``** 在 hero 版本
   绑定中定位主图；**不猜测 ``variant_key == variant_id``**、不把 plan member
   的 ``variant_key`` 当作绑定键。

本模块只依赖平台纯合同层（``commerce_ops.application.channel`` /
``commerce_ops.application.media.hero`` / ``commerce_ops.application.contracts``）、
标准库与既有纯类型；**不导入任何渠道包、Repository / SQLite / Files / Web /
CLI / Worker**。测试用内存 fake，不访问网络、凭证、正式运行态。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.application.channel.accounts import (
    Channel,
    ChannelAccount,
    parse_channel,
)
from commerce_ops.application.channel.adapter import ChannelAdapter
from commerce_ops.application.channel.plan_checks import HeroCheckResult
from commerce_ops.application.channel.prices import ChannelPriceRecord
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.media.hero import (
    HeroVersion,
    HeroVersionStatus,
)

# ---------------------------------------------------------------------------
# 稳定 reason / 固定公开 message（追加须 Codex 审核；错误不回显任何输入正文）
# ---------------------------------------------------------------------------

_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_DEPENDENCY_DRIFT: Final[str] = "dependency_drift"
_REASON_DEPENDENCY_FAILURE: Final[str] = "dependency_failure"
_REASON_ACCOUNT_TYPE: Final[str] = "account_invalid_type"
_REASON_ACCOUNT_DRIFT: Final[str] = "account_identity_drift"
_REASON_PRICE_TYPE: Final[str] = "price_invalid_type"
_REASON_PRICE_DRIFT: Final[str] = "price_identity_drift"
_REASON_DUPLICATE_CHANNEL: Final[str] = "duplicate_registration"
_REASON_ADAPTER_TYPE: Final[str] = "adapter_invalid_type"
_REASON_CHANNEL_INVALID: Final[str] = "invalid_channel"
_REASON_MEMBER_INVALID: Final[str] = "invalid_member"
_REASON_REFS_INVALID: Final[str] = "invalid_hero_version_refs"
_REASON_REFS_AMBIGUOUS: Final[str] = "hero_refs_ambiguous"
_REASON_SKU_MISSING: Final[str] = "member_sku_not_found"
_REASON_SKU_DRIFT: Final[str] = "sku_identity_drift"
_REASON_VARIANT_DRIFT: Final[str] = "variant_identity_drift"
_REASON_PRODUCT_DRIFT: Final[str] = "product_identity_drift"
_REASON_HERO_TYPE: Final[str] = "hero_version_invalid_type"

_MSG_DEPENDENCY_INVALID: Final[str] = "the channel production reader requires a conforming dependency"
_MSG_DEPENDENCY_FAILURE: Final[str] = "the channel production dependency failed"
_MSG_DEPENDENCY_DRIFT: Final[str] = "the channel production dependency returned an invalid value"
_MSG_ACCOUNT_TYPE: Final[str] = "the account source returned a non-account value"
_MSG_ACCOUNT_DRIFT: Final[str] = "the account source returned an account for another identity"
_MSG_PRICE_TYPE: Final[str] = "the price source returned a non-price-record value"
_MSG_PRICE_DRIFT: Final[str] = "the price source returned a record for another identity"
_MSG_DUPLICATE_CHANNEL: Final[str] = "a channel adapter is registered more than once"
_MSG_ADAPTER_TYPE: Final[str] = "a registered value does not conform to the ChannelAdapter protocol"
_MSG_CHANNEL_INVALID: Final[str] = "a channel registry key is not a supported channel"
_MSG_MEMBER_INVALID: Final[str] = "hero coverage check members must carry an internal sku"
_MSG_REFS_INVALID: Final[str] = "hero coverage check requires a sequence of hero version refs"
_MSG_REFS_AMBIGUOUS: Final[str] = "hero version refs cannot be assigned to members"
_MSG_SKU_MISSING: Final[str] = "a member internal sku is absent from the sku source"
_MSG_SKU_DRIFT: Final[str] = "the sku assignment does not match the member internal sku"
_MSG_VARIANT_DRIFT: Final[str] = "the sku assignment variant does not match the member"
_MSG_PRODUCT_DRIFT: Final[str] = "a hero version belongs to another product"
_MSG_HERO_TYPE: Final[str] = "the hero source returned a non-hero-version value"

#: hero 版本允许作为「已批准可发布主图」的状态集合（DRAFT = 未批准，阻断）。
_APPROVED_HERO_STATUSES: Final[frozenset[HeroVersionStatus]] = frozenset(
    (HeroVersionStatus.READY, HeroVersionStatus.ARCHIVED)
)

#: 内部哨兵：区分「未读取」与「读取后为 None（版本缺失 / 未批准）」。
_UNLOADED: Final[object] = object()


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含固定 field + reason，不回显值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖返回类型/归属漂移/数据缺失；fail-closed）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)


def _call(fn: Any, *args: object, field: str) -> Any:
    """依赖调用包装：既有稳定 ``CommerceOpsError`` 原样透传。

    其余任何异常（含 product-core / 运行时错误）统一转为固定稳定
    ``InvalidStateError``（details 只含 field + reason，不回显底层异常正文），
    原异常保留为 ``__cause__`` 供受控日志；绝不把非稳定异常或其正文泄漏给调用方。
    """
    try:
        return fn(*args)
    except CommerceOpsError:
        raise
    except Exception as exc:
        raise InvalidStateError(
            _MSG_DEPENDENCY_FAILURE,
            details={"field": field, "reason": _REASON_DEPENDENCY_FAILURE},
        ) from exc


def _clean_optional_variant_key(member: Any) -> str | None:
    """取 member 可选的 ``variant_key``（非 str / 缺失 → None，跳过复核）。

    ``None`` 表示该 member 未携带 variant_key（通用 SKU 语义），此时不做
    variant_key 归属复核；PlanMember 等携带者会正常返回其字符串。
    """
    key = getattr(member, "variant_key", None)
    return key if isinstance(key, str) else None


# ---------------------------------------------------------------------------
# 注入 Port（runtime_checkable；全部只读；真实对象由 composition 提供）
# ---------------------------------------------------------------------------


@runtime_checkable
class ChannelAccountSource(Protocol):
    """账号只读 store Port（真实对象：组合提供的账号读取窄面，绑定平台账号存储）。

    不存在返回 None；返回类型/身份漂移由 ``ChannelAccountReader`` fail-closed。
    只读、不携带凭证值。
    """

    def get_account(self, channel_account_key: str) -> ChannelAccount | None:
        """按 ``channel_account_key`` 返回当前 ``ChannelAccount``（不存在 None）。"""


@runtime_checkable
class ChannelPriceSource(Protocol):
    """当前正式售价只读仓库 Port（真实对象：组合提供的售价读取窄面，签名与
    ``plan_checks.CurrentPricePort`` / ``SQLiteChannelPriceRepository.current``
    对齐：``(channel_account_key, internal_sku)`` 均为**严格字符串键**）。

    ``ChannelPriceRecord`` 粒度为 ``(channel, channel_account_key, internal_sku,
    CLP)``；本方法按 ``(channel_account_key, internal_sku)`` 返回最近一次保存的
    正式售价记录（无记录返回 None）。实现不做本地写。
    """

    def current(
        self, channel_account_key: str, internal_sku: str, packaging_id: str | None = None
    ) -> ChannelPriceRecord | None:
        """返回当前正式售价记录（无记录 None；归属漂移由 Reader 复核拒绝）。"""


@runtime_checkable
class SkuAssignmentSource(Protocol):
    """SKU → 变体 assignment 只读 store Port（真实对象：product-core SKU 索引）。

    按 ``internal_sku`` 返回该 SKU 当前归属的变体 assignment（携带 ``internal_sku``
    / ``variant_id`` / ``variant_key`` / ``product_key``）；不存在返回 None，
    坏行由实现 fail-closed。只读。
    """

    def get_by_internal_sku(self, internal_sku: str) -> Any | None:
        """返回 SKU 所属的 assignment；不存在返回 None。"""


@runtime_checkable
class HeroVersionSource(Protocol):
    """Hero 版本只读仓库 Port（真实对象 = ``HeroVersionRepository`` 读取窄面）。

    ``get`` 按 ``hero_version_id`` 返回不可变 ``HeroVersion`` 快照（含全部绑定与
    状态）；不存在返回 None，损坏行由实现 fail-closed。只使用该只读方法。
    """

    def get(self, hero_version_id: str) -> HeroVersion | None:
        """读取一个 Hero 版本的完整不可变快照；不存在返回 None。"""


# ---------------------------------------------------------------------------
# ChannelAccountReader
# ---------------------------------------------------------------------------


class ChannelAccountReader:
    """账号只读薄适配层（生产 Channel 组合；``AccountPort`` 同构实现候选）。

    包装真实账号 store 的 ``get_account``；公开 ``get_account`` 与 ``account_for``
    两个**只读同义面**（行为完全一致）。不存在原样返回 None；返回**非
    ``ChannelAccount``** 或返回账号的 ``channel_account_key`` 与请求键**漂移**
    时抛稳定 ``CommerceOpsError``（fail-closed）。不缓存、不读取凭证；每次调用
    至多读取一次注入 store。本对象无状态、只读，可安全共享。
    """

    __slots__ = ("_accounts",)

    def __init__(self, *, accounts: ChannelAccountSource) -> None:
        _require_dependency(accounts, ChannelAccountSource, "accounts")
        self._accounts = accounts

    def get_account(self, channel_account_key: str) -> ChannelAccount | None:
        """按 ``channel_account_key`` 返回账号；不存在返回 None。

        返回类型 / 身份（``channel_account_key``）漂移 → 稳定 ``CommerceOpsError``。
        """
        if not isinstance(channel_account_key, str):
            raise _invalid(
                "channel_account_key", "invalid_key",
                "channel_account_key must be a string")
        value = _call(
            self._accounts.get_account, channel_account_key, field="accounts"
        )
        if value is None:
            return None
        if not isinstance(value, ChannelAccount):
            raise _state("accounts", _REASON_ACCOUNT_TYPE, _MSG_ACCOUNT_TYPE)
        if value.channel_account_key != channel_account_key:
            raise _state(
                "accounts", _REASON_ACCOUNT_DRIFT, _MSG_ACCOUNT_DRIFT)
        return value

    def account_for(self, channel_account_key: str) -> ChannelAccount | None:
        """``get_account`` 的只读同义面（结构兼容别名；语义完全一致）。"""
        return self.get_account(channel_account_key)


# ---------------------------------------------------------------------------
# CurrentPriceReader
# ---------------------------------------------------------------------------

_MSG_CURRENT_TYPE: Final[str] = _MSG_PRICE_TYPE


class CurrentPriceReader:
    """当前正式售价只读薄适配层（生产 Channel 组合；``plan_checks.CurrentPricePort``
    同构实现候选，可直接注入 ``ChannelPlanChecksService`` 的 ``prices``）。

    与真实冻结 Port / ``SQLiteChannelPriceRepository`` 对齐：售价键为**严格字符串**
    ``channel_account_key`` + ``internal_sku``。包装真实售价仓库的
    ``current(channel_account_key, internal_sku)``；公开
    ``current_price(channel_account_key, internal_sku)``：None 原样返回；否则复核
    返回 ``ChannelPriceRecord`` 的 ``channel_account_key`` == 请求键 与
    ``internal_sku`` == 请求 SKU；坏类型 / 归属漂移 → 稳定 ``CommerceOpsError``
    fail-closed。**窄面不携带 account/channel，故不猜 channel**（只按键复核
    account key 与 SKU）。不缓存、不读取凭证；每次调用至多读取一次注入仓库。
    """

    __slots__ = ("_prices",)

    def __init__(self, *, prices: ChannelPriceSource) -> None:
        _require_dependency(prices, ChannelPriceSource, "prices")
        self._prices = prices

    def current_price(
        self, channel_account_key: str, internal_sku: str, packaging_id: str | None = None
    ) -> ChannelPriceRecord | None:
        """返回 ``(channel_account_key, internal_sku)`` 的当前正式售价记录。

        无记录返回 None；坏类型或 ``channel_account_key`` / ``internal_sku``
        归属漂移 → 稳定 ``CommerceOpsError`` fail-closed（不猜 channel）。
        """
        if not isinstance(channel_account_key, str):
            raise _invalid(
                "channel_account_key", "invalid_key",
                "channel_account_key must be a string")
        if not isinstance(internal_sku, str):
            raise _invalid(
                "internal_sku", "invalid_sku", "internal_sku must be a string")
        if packaging_id is None:
            value = _call(self._prices.current, channel_account_key, internal_sku, field="prices")
        else:
            value = _call(self._prices.current, channel_account_key, internal_sku, packaging_id, field="prices")
        if value is None:
            return None
        if not isinstance(value, ChannelPriceRecord):
            raise _state("prices", _REASON_PRICE_TYPE, _MSG_CURRENT_TYPE)
        if (
            value.channel_account_key != channel_account_key
            or value.internal_sku != internal_sku
            or value.packaging_id != packaging_id
        ):
            raise _state(
                "prices", _REASON_PRICE_DRIFT, _MSG_PRICE_DRIFT)
        return value


# ---------------------------------------------------------------------------
# ChannelAdapterRegistry
# ---------------------------------------------------------------------------


class ChannelAdapterRegistry:
    """渠道 ``ChannelAdapter`` 注册表（只读分派；生产 Channel 组合）。

    构造时把 ``Channel`` / 字符串 key 经 ``parse_channel`` **规范为唯一
    ``Channel``**，逐项复核为真实 ``ChannelAdapter`` Protocol；**同一规范 key
    重复注册**或注册了**非 ``ChannelAdapter``** 对象 → 构造期稳定拒绝
    （fail-closed）。``adapter_for(channel)`` 只读返回注册对象，无注册返回 None。
    本注册表**不做动态导入、不访问网络**，仅持有构造期注入的对象引用。
    """

    __slots__ = ("_adapters",)

    def __init__(
        self, *, adapters: Mapping[Channel | str, ChannelAdapter]
    ) -> None:
        if not isinstance(adapters, Mapping):
            raise _invalid(
                "adapters", "invalid_type",
                "channel adapters must be a mapping of channel to adapter")
        registry: dict[Channel, ChannelAdapter] = {}
        for key, adapter in adapters.items():
            channel = self._normalize_key(key)
            if not isinstance(adapter, ChannelAdapter):
                raise _invalid(
                    "adapter", _REASON_ADAPTER_TYPE, _MSG_ADAPTER_TYPE)
            if channel in registry:
                raise ConfigurationError(
                    _MSG_DUPLICATE_CHANNEL,
                    details={
                        "field": "channel",
                        "reason": _REASON_DUPLICATE_CHANNEL,
                    },
                )
            registry[channel] = adapter
        self._adapters = registry

    @staticmethod
    def _normalize_key(key: Any) -> Channel:
        """把 ``Channel`` / 字符串 key 规范为唯一 ``Channel``（拒绝未知渠道）。"""
        if isinstance(key, Channel):
            return key
        try:
            return parse_channel(key)
        except CommerceOpsError:
            raise
        except Exception as exc:  # 非稳定解析错误（不应发生）→ fail-closed 包装
            raise ConfigurationError(
                _MSG_CHANNEL_INVALID,
                details={"field": "channel", "reason": _REASON_CHANNEL_INVALID},
            ) from exc

    def adapter_for(self, channel: Channel | str) -> ChannelAdapter | None:
        """返回匹配该渠道的注册 ``ChannelAdapter``；无注册返回 None。

        未知渠道 token（超出平台支持范围）→ 稳定拒绝（fail-closed）。
        """
        normalized = self._normalize_key(channel)
        return self._adapters.get(normalized)


# ---------------------------------------------------------------------------
# ProductCoreHeroSelectionChecker
# ---------------------------------------------------------------------------


class ProductCoreHeroSelectionChecker:
    """基于 product-core SKU / Hero 仓库的主图覆盖只读检查器。

    注入两个真实只读仓库：``skus``（``get_by_internal_sku``：internal_sku → 变体
    assignment，携带 ``internal_sku``/``variant_id``/``variant_key``/
    ``product_key``）与 ``heroes``（``get``：hero_version_id → 不可变
    ``HeroVersion``）。实现 ``plan_checks.HeroSelectionPort`` 语义的
    ``check_members(members, hero_version_refs) -> HeroCheckResult``。

    语义（确定性；只读；不缓存）：

    - refs 布局：refs **恰 1 个** → 全部 member 共享该版本（单 Listing 含
      变体）；refs 数 **== members 数** → 按顺序一一对应（每 SKU 独立 Listing）；
      其它数量（含空、含 refs 数不等于 1 也非 members 数）→ 返回
      ``ok=False`` 且 ``missing_internal_skus`` 为空（无法确定归属，不猜测）。
    - 每个被使用版本必须**存在**、返回类型为真实 ``HeroVersion``、状态为
      READY/ARCHIVED（DRAFT = 未批准版本）。版本缺失 / DRAFT → 整体
      ``ok=False`` 空缺失（版本级问题，无法定位到具体 SKU）。
    - 逐 member：经 ``get_by_internal_sku`` 解析其 assignment 并复核归属
      （``assignment.internal_sku`` == member SKU；member 携带 ``variant_key``
      时还需 ``assignment.variant_key`` == member ``variant_key``；
      ``version.product_key`` == ``assignment.product_key``）；任一归属漂移 →
      稳定 ``CommerceOpsError`` fail-closed。
    - 覆盖：member 的变体以 **assignment 的 ``variant_id``** 在被用版本绑定中
      定位（**不猜测 variant_key == variant_id**）；该变体无绑定 → 该 member
      的 ``internal_sku`` 计入 ``missing_internal_skus``（对应缺绑定）。
    - 仓库坏类型 / 归属漂移 / 依赖抛非稳定异常 → 稳定 ``CommerceOpsError``
      fail-closed（不回显值）。
    """

    __slots__ = ("_skus", "_heroes", "_contexts")

    def __init__(
        self, *, skus: SkuAssignmentSource, heroes: HeroVersionSource, contexts: Any = None
    ) -> None:
        _require_dependency(skus, SkuAssignmentSource, "skus")
        _require_dependency(heroes, HeroVersionSource, "heroes")
        self._skus = skus
        self._heroes = heroes
        self._contexts = contexts

    def check_members(
        self,
        members: Sequence[Any],
        hero_version_refs: Sequence[str],
    ) -> HeroCheckResult:
        """返回每个 member 的主图覆盖检查结果（只读；``HeroCheckResult``）。"""
        if isinstance(members, (str, bytes)) or not isinstance(members, Sequence):
            raise _invalid("members", _REASON_MEMBER_INVALID, _MSG_MEMBER_INVALID)
        if isinstance(hero_version_refs, (str, bytes)) or not isinstance(
            hero_version_refs, Sequence
        ):
            raise _invalid(
                "hero_version_refs", _REASON_REFS_INVALID, _MSG_REFS_INVALID)
        member_count = len(members)
        if member_count == 0:
            # 正常 Plan 永非空；薄适配 fail-closed：不把「无 member」判为全通过。
            return HeroCheckResult(ok=False)
        refs = list(hero_version_refs)
        if len(refs) == 1:
            chosen = [refs[0]] * member_count
        elif len(refs) == member_count:
            chosen = refs
        else:
            # refs 数量无法确定 member 归属（含空 refs）：整体失败、空缺失。
            return HeroCheckResult(ok=False)

        # 先整体解析被引用版本：缺失 / DRAFT → 版本级失败（空缺失，不猜测）。
        versions: list[HeroVersion | None] = []
        cache: dict[str, Any] = {}
        for ref in chosen:
            value = cache.get(ref, _UNLOADED)
            if value is _UNLOADED:
                value = self._resolve_approved(ref)
                cache[ref] = value
            versions.append(value)
        if any(version is None for version in versions):
            return HeroCheckResult(ok=False)

        missing: list[str] = []
        assert all(version is not None for version in versions)
        for member, version in zip(members, versions):
            assert version is not None
            assignment = self._resolve_assignment(member)
            if version.product_key != assignment["product_key"]:
                raise _state(
                    "heroes", _REASON_PRODUCT_DRIFT, _MSG_PRODUCT_DRIFT)
            if version.group_bindings:
                from dataclasses import replace
                if self._contexts is None:
                    raise _state("heroes", _REASON_DEPENDENCY_DRIFT, _MSG_DEPENDENCY_DRIFT)
                context = self._contexts.get_context(version.product_key)
                if context is None or context.product_key != version.product_key:
                    raise _state("heroes", _REASON_DEPENDENCY_DRIFT, _MSG_DEPENDENCY_DRIFT)
                version = replace(version, bindings=version.resolved_bindings(context.variant_groups))
            if not _variant_has_binding(version, assignment["variant_id"]):
                missing.append(member.internal_sku)
        return HeroCheckResult(
            ok=not missing,
            missing_internal_skus=tuple(dict.fromkeys(missing)),
        )

    # ------------------------------------------------------------ 解析

    def _resolve_approved(self, hero_ref: str) -> HeroVersion | None:
        """读取并复核一个 hero 版本；缺失/DRAFT → None，坏类型 → fail-closed。

        返回 None 表示该版本「不可用为主图」（缺失或未批准），由调用方整体
        判为 ``ok=False`` 空缺失；坏返回类型 → 稳定阻断。
        """
        if not isinstance(hero_ref, str):
            raise _invalid(
                "hero_version_refs", _REASON_REFS_INVALID, _MSG_REFS_INVALID)
        value = _call(self._heroes.get, hero_ref, field="heroes")
        if value is None:
            return None
        if not isinstance(value, HeroVersion):
            raise _state("heroes", _REASON_HERO_TYPE, _MSG_HERO_TYPE)
        if value.status not in _APPROVED_HERO_STATUSES:
            return None
        return value

    def _resolve_assignment(self, member: Any) -> dict[str, str]:
        """解析并复核一个 member 的 SKU assignment（归属漂移 fail-closed）。

        返回归一 assignment（``internal_sku`` / ``variant_id`` / ``variant_key`` /
        ``product_key`` 均为 str）。仓库返回 None（SKU 不在目录）→ 稳定阻断；
        返回类型或字段违约 / SKU / variant_key 归属漂移 → 稳定阻断。
        """
        internal_sku = getattr(member, "internal_sku", None)
        if not isinstance(internal_sku, str) or not internal_sku:
            raise _invalid("members", _REASON_MEMBER_INVALID, _MSG_MEMBER_INVALID)
        value = _call(
            self._skus.get_by_internal_sku, internal_sku, field="skus"
        )
        if value is None:
            raise _state("skus", _REASON_SKU_MISSING, _MSG_SKU_MISSING)
        fields = self._assignment_fields(value, internal_sku)
        member_variant_key = _clean_optional_variant_key(member)
        if (
            member_variant_key is not None
            and fields["variant_key"] != member_variant_key
        ):
            raise _state("skus", _REASON_VARIANT_DRIFT, _MSG_VARIANT_DRIFT)
        return fields

    @staticmethod
    def _assignment_fields(value: Any, internal_sku: str) -> dict[str, str]:
        """读取并复核 assignment 字段（坏类型 / SKU 归属漂移 fail-closed）。

        四个字段都必须存在且为**非空字符串**；``internal_sku`` 必须与请求 member
        SKU 一致（SKU 归属），否则稳定阻断。任何缺失 / 空 / 非 str → 稳定阻断。
        """
        sku_id = _as_str(value, "internal_sku")
        variant_id = _as_str(value, "variant_id")
        variant_key = _as_str(value, "variant_key")
        product_key = _as_str(value, "product_key")
        if (
            sku_id is None
            or variant_id is None
            or variant_key is None
            or product_key is None
        ):
            raise _state("skus", _REASON_DEPENDENCY_DRIFT, _MSG_DEPENDENCY_DRIFT)
        if sku_id != internal_sku:
            raise _state("skus", _REASON_SKU_DRIFT, _MSG_SKU_DRIFT)
        return {
            "internal_sku": sku_id,
            "variant_id": variant_id,
            "variant_key": variant_key,
            "product_key": product_key,
        }


def _as_str(value: Any, field: str) -> str | None:
    """读取对象字段并确认其为 str（空串视为违约）。"""
    item = getattr(value, field, None)
    return item if isinstance(item, str) and item else None


def _variant_has_binding(version: HeroVersion, variant_id: str) -> bool:
    """判断 version 绑定中是否覆盖该 variant（按 ``variant_id``；缺绑定 False）。

    绑定条目类型违约 → fail-closed（依赖结构违约，稳定阻断），不静默跳过。
    """
    bindings = getattr(version, "bindings", None)
    if bindings is None:
        raise _state("heroes", _REASON_DEPENDENCY_DRIFT, _MSG_DEPENDENCY_DRIFT)
    if not isinstance(bindings, tuple):
        raise _state("heroes", _REASON_DEPENDENCY_DRIFT, _MSG_DEPENDENCY_DRIFT)
    for binding in bindings:
        bound_id = getattr(binding, "variant_id", None)
        if not isinstance(bound_id, str):
            raise _state(
                "heroes", _REASON_DEPENDENCY_DRIFT, _MSG_DEPENDENCY_DRIFT)
        if bound_id == variant_id:
            return True
    return False


__all__ = [
    "ChannelAccountReader",
    "CurrentPriceReader",
    "ChannelAdapterRegistry",
    "ProductCoreHeroSelectionChecker",
    "ChannelAccountSource",
    "ChannelPriceSource",
    "SkuAssignmentSource",
    "HeroVersionSource",
]
