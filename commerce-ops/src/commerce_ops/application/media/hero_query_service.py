"""``commerce_ops.application.media.hero_query_service``：Hero 版本只读查询服务（S4-02B3）。

把 S4-01b/01c 的 Hero 版本纯领域（``application.media.hero`` →
``HeroVersion``）与存储 Port（``application.media.repository`` →
``HeroVersionRepository``）接到**渠道无关、只读、安全稳定投影**的查询服务：

- ``HeroQueryService.list(product_key, context)``：按 Product 列出全部 Hero 版本
  （DRAFT/READY/ARCHIVED）的安全投影；先要求 ``Capability.READ`` 并确认 Product
  存在（**任何 Repository 读取之前**），再经注入 ``HeroVersionRepository.list``
  读取并逐项核验类型与 ``product_key``（任一漂移/坏返回类型 fail-closed），保持
  Repository 的稳定顺序透传。
- ``HeroQueryService.get(product_key, hero_version_id, context)``：**只**读取调用
  方指定版本并核验归属；缺失或属于其它 Product 一律返回稳定 ``NotFoundError``
  （reason ``hero_version_not_found``），**不泄露**其它 Product 是否拥有该版本。
- 公开投影走不可变 ``HeroVersionView`` / ``HeroBindingView``（``to_public()``）：
  只含版本 identity/name/status、创建/更新时间、创建者与按稳定顺序排列的
  ``variant_id`` + ``sha256`` 绑定；**不含**媒体 bytes、路径、Repository、
  ``source_mutation_id``、异常、platform/current/default 语义或 ``name_key``。

只读纪律（本服务**不提供任何写方法**）：

- 不读时钟、不生成 ID / 时间 / ``created_by``；不读取 latest Product Revision
  正文、不构造 Revision、不判断哪个版本是"当前版本"、不提供激活/切换/设默认
  语义（V2 10.3：领域无 current/default 状态）。
- Product 存在性经注入的**最小只读 Port**（``ProductExistenceQuery``）判断，不
  直接触碰 Product 数据；查询走注入 ``HeroVersionRepository`` 的 ``get``/``list``
  两个只读方法，**绝不调用** ``create_draft``/``save``/``delete_draft``。
- 构造期校验全部依赖（runtime_checkable Protocol）；动态值/输入值**永不进入**
  ``repr`` 或公开错误（错误 details 只含固定 field/reason，message 为静态文本），
  DTO ``repr`` 恒为 ``<redacted>``。

依赖纪律：本模块只导入 Python 标准库 + ``application.contracts`` +
``application.media.hero``（``HeroVersion``）+ ``application.media.repository``
（``HeroVersionRepository``）+ ``application.product.hero``（``HeroVersionBinding``）；
**不导入** infrastructure / adapters / web / cli / worker / sqlite / files /
路径 / 环境变量 / 网络库。

本模块实现与导出属 S4-02B3；``application.media.__init__`` 的导出接线由 Codex
审核后在正式树完成（本任务不修改）。
"""

from __future__ import annotations

from dataclasses import replace

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    to_iso8601,
)
from commerce_ops.application.contracts._tokens import clean_required_token
from commerce_ops.application.media.hero import (
    HeroVersion,
    HeroVersionStatus,
)
from commerce_ops.application.media.repository import HeroVersionRepository
from commerce_ops.application.product.hero import HeroVersionBinding

__all__ = [
    "HeroBindingView",
    "HeroQueryService",
    "HeroVersionView",
    "ProductExistenceQuery",
]


# ---------------------------------------------------------------------------
# 稳定 reason / 静态 message（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 命令/context/依赖/返回在构造期或调用期形状违约。
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
#: 缺少 read 能力（查询唯一授权基础）。
_REASON_READ_REQUIRED: Final[str] = "read_required"
#: 注入依赖在构造期不满足合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: Product 不存在。
_REASON_PRODUCT_MISSING: Final[str] = "product_missing"
#: ProductExistenceQuery 返回类型违约（fail-closed）。
_REASON_PRODUCT_QUERY_INVALID: Final[str] = "product_query_invalid"
#: Repository 返回类型/元素类型/product_key 漂移（fail-closed）。
_REASON_REPOSITORY_INVALID: Final[str] = "hero_repository_invalid"
#: get 指定版本缺失或属于其它 Product（稳定 not_found，不泄露其它 Product）。
_REASON_VERSION_NOT_FOUND: Final[str] = "hero_version_not_found"
#: 投影值非法（identity/sha/status/时间 等形状违约）。
_REASON_VIEW_INVALID: Final[str] = "view_invalid"

#: sha256：64 位小写十六进制（与统一内容寻址 MediaBlob 引用一致）。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

#: 固定公开 message（不含任何用户输入/内容；保持稳定便于消费方匹配）。
_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_READ_CAPABILITY: Final[str] = "actor lacks the read capability"
_MSG_PRODUCT_MISSING: Final[str] = "the requested product does not exist"
_MSG_PRODUCT_QUERY_TYPE: Final[str] = \
    "the product existence query returned an invalid value"
_MSG_REPOSITORY_LIST_TYPE: Final[str] = \
    "the hero version repository returned an invalid listing"
_MSG_REPOSITORY_GET_TYPE: Final[str] = \
    "the hero version repository returned an invalid version value"
_MSG_REPOSITORY_IDENTITY_DRIFT: Final[str] = \
    "the hero version repository returned a different version than requested"
_MSG_REPOSITORY_PRODUCT_DRIFT: Final[str] = \
    "the hero version repository returned a version bound to a different " \
    "product"
_MSG_VERSION_MISSING: Final[str] = \
    "the requested product has no hero version with that identifier"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _state(reason: str, message: str, *, field: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖返回类型/归属违约；details 只含固定 field+reason）。"""
    return InvalidStateError(
        message, details={"field": field, "reason": reason})


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       f"hero query service requires a {field} dependency")


def _require_sha256(value: object, field: str = "sha256") -> str:
    """sha256：小写 64 位十六进制（稳定拒绝，不回显输入值）。"""
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise _invalid(field, _REASON_VIEW_INVALID,
                       "hero binding sha256 must be 64 lowercase hex characters")
    return value


def _require_aware_utc(value: object, field: str) -> datetime:
    """timezone-aware datetime → UTC；naive/非 datetime/空 稳定拒绝。"""
    if not isinstance(value, datetime):
        raise _invalid(field, _REASON_VIEW_INVALID,
                       f"{field} must be a timezone-aware datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise _invalid(field, _REASON_VIEW_INVALID,
                       f"{field} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# 最小注入 Port（runtime_checkable；组合根注入结构 conform 的真实对象）
# ---------------------------------------------------------------------------


@runtime_checkable
class ProductExistenceQuery(Protocol):
    """Product 存在性的**最小只读查询** Port。

    只回答「指定 product_key 的 Product 是否已存在」（组合根注入真实产品数据
    只读查询；本服务**不读取 latest Product Revision 正文、不生成 Revision**）。
    查询参数必须是已清洗 product_key；实现不存在返回 False。
    """

    def exists(self, product_key: str) -> bool:
        """确认指定 product_key 的 Product 存在；未知返回 False。"""


# ---------------------------------------------------------------------------
# 不可变公开投影 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroBindingView:
    """Hero 版本绑定（Variant + 内容寻址 sha256）的安全**公开投影**。

    不可变；构造即校验：``variant_id`` 为非空身份 token、``sha256`` 为小写
    64 位十六进制（与 ``HeroVersionBinding`` 同一引用语义）。**不含** 媒体 bytes、
    路径、Repository 或异常。``repr`` 恒为 ``<redacted>``；公开投影走
    ``to_public()``。稳定顺序由上层（``HeroVersionView`` 绑定顺序）保证，本对象
    不排序。
    """

    variant_id: str
    sha256: str

    def __init__(
        self,
        *,
        variant_id: object,
        sha256: object,
    ) -> None:
        object.__setattr__(
            self, "variant_id",
            clean_required_token(variant_id, field="variant_id"))
        object.__setattr__(self, "sha256", _require_sha256(sha256))

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（全部字段为 JSON 安全标量）。"""
        return {
            "variant_id": self.variant_id,
            "sha256": self.sha256,
        }

    @classmethod
    def from_binding(cls, binding: HeroVersionBinding) -> "HeroBindingView":
        """从已校验领域绑定构造公开投影（字段一一复制）。"""
        return cls(variant_id=binding.variant_id, sha256=binding.sha256)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroVersionView:
    """Hero 版本的安全**公开投影**（不可变；构造即校验）。

    展示所需字段：版本 identity（``product_key`` + ``hero_version_id``）、
    ``version_name``、三值 ``status``、UTC ``created_at``/``updated_at``、
    ``created_by`` 与按稳定顺序（领域 canonical ``variant_id`` 升序）排列的
    ``HeroBindingView`` 绑定。**不含** 媒体 bytes、路径、Repository、
    ``source_mutation_id``、异常、``name_key``、platform/current/default 语义。
    ``repr`` 恒为 ``<redacted>``；公开投影走 ``to_public()``。
    """

    hero_version_id: str
    product_key: str
    version_name: str
    status: HeroVersionStatus
    created_by: str
    created_at: datetime
    updated_at: datetime
    bindings: tuple[HeroBindingView, ...] = field(default=())

    def __init__(
        self,
        *,
        hero_version_id: object,
        product_key: object,
        version_name: object,
        status: object,
        created_by: object,
        created_at: object,
        updated_at: object,
        bindings: object = (),
    ) -> None:
        object.__setattr__(
            self, "hero_version_id",
            clean_required_token(hero_version_id, field="hero_version_id"))
        object.__setattr__(
            self, "product_key",
            clean_required_token(product_key, field="product_key"))
        version_name = clean_required_token(version_name, field="version_name")
        object.__setattr__(self, "version_name", version_name)
        if not isinstance(status, HeroVersionStatus):
            raise _invalid("status", _REASON_VIEW_INVALID,
                           "hero version status must be a HeroVersionStatus "
                           "member")
        object.__setattr__(self, "status", status)
        object.__setattr__(
            self, "created_by",
            clean_required_token(created_by, field="created_by"))
        created_at = _require_aware_utc(created_at, "created_at")
        updated_at = _require_aware_utc(updated_at, "updated_at")
        if updated_at < created_at:
            raise _invalid("updated_at", _REASON_VIEW_INVALID,
                           "hero version updated_at must not be earlier than "
                           "created_at")
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)
        if not isinstance(bindings, (list, tuple)):
            raise _invalid("bindings", _REASON_VIEW_INVALID,
                           "hero version bindings must be a sequence of "
                           "HeroBindingView values")
        for index, item in enumerate(bindings):
            if not isinstance(item, HeroBindingView):
                raise _invalid(
                    f"bindings[{index}]", _REASON_VIEW_INVALID,
                    "hero version bindings must be a sequence of "
                    "HeroBindingView values")
        object.__setattr__(self, "bindings", tuple(bindings))

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（全部字段为 JSON 安全标量）。"""
        return {
            "hero_version_id": self.hero_version_id,
            "product_key": self.product_key,
            "version_name": self.version_name,
            "status": self.status.value,
            "created_by": self.created_by,
            "created_at": to_iso8601(self.created_at),
            "updated_at": to_iso8601(self.updated_at),
            "bindings": [binding.to_public()
                         for binding in self.bindings],
        }

    @classmethod
    def from_hero(cls, version: HeroVersion) -> "HeroVersionView":
        """从已校验领域快照构造公开投影（字段一一复制，剔除 name_key 等）。

        绑定顺序保留领域 canonical ``variant_id`` 升序（稳定、确定）。"""
        return cls(
            hero_version_id=version.hero_version_id,
            product_key=version.product_key,
            version_name=version.version_name,
            status=version.status,
            created_by=version.created_by,
            created_at=version.created_at,
            updated_at=version.updated_at,
            bindings=tuple(
                HeroBindingView.from_binding(binding)
                for binding in version.bindings),
        )


# ---------------------------------------------------------------------------
# HeroQueryService（list / get 只读查询）
# ---------------------------------------------------------------------------


class HeroQueryService:
    """Hero 版本**只读**查询服务（渠道无关；安全稳定投影）。

    依赖全部为最小注入 Port：

    - ``repository``：``HeroVersionRepository``（既有存储 Port；只调用其
      ``get``/``list`` 两个只读方法，绝不调用任何写方法）。
    - ``existence``：``ProductExistenceQuery``（Product 存在性只读查询）。

    ``list``/``get`` 都**先**要求 ``Capability.READ`` 并确认 Product 存在，再访问
    Repository；存储返回逐项核验：

    - ``list`` 保持 Repository 的稳定顺序并**逐项核验类型与 ``product_key``**
      （任一元素坏类型或 ``product_key`` 漂移 → 固定 ``InvalidStateError``/
      ``hero_repository_invalid``，fail-closed，防止跨商品列表泄露）。
    - ``get`` **只读取调用方指定版本**并核验归属：缺失（``None``）或返回快照
      属于其它 Product 一律返回稳定 ``NotFoundError``（reason
      ``hero_version_not_found``），**不泄露**其它 Product 是否拥有该版本；
      Repository 返回**非 None 且非 ``HeroVersion``** 属返回类型违约 →
      固定 ``InvalidStateError``/``hero_repository_invalid``（fail-closed）。

    查询不调用维护写门禁、不写任何存储；本服务**无写方法**。
    """

    __slots__ = ("_repository", "_existence")

    def __init__(
        self,
        *,
        repository: HeroVersionRepository,
        existence: ProductExistenceQuery,
    ) -> None:
        _require_dependency(repository, HeroVersionRepository, "repository")
        _require_dependency(existence, ProductExistenceQuery, "existence")
        self._repository = repository
        self._existence = existence

    # ------------------------------------------------------------ list

    def list(
        self, product_key: object, context: object,
    ) -> tuple[HeroVersionView, ...]:
        """列出指定 Product 的全部 Hero 版本（安全公开投影，顺序透传存储）。

        先要求 ``Capability.READ`` 并确认 Product 存在（任何 Repository 读取
        之前），再经 ``HeroVersionRepository.list`` 读取并逐项核验类型与
        ``product_key``；返回按存储稳定顺序逐项投影的不可变 tuple（空 tuple =
        该 Product 尚无版本）。"""
        key = clean_required_token(product_key, field="product_key")
        self._require_read(context)
        self._require_product_exists(key)
        versions = self._list_versions(key)
        return tuple(self._view(version)
                     for version in versions)

    # ------------------------------------------------------------ get

    def get(
        self, product_key: object, hero_version_id: object, context: object,
    ) -> HeroVersionView:
        """按 ``(product_key, hero_version_id)`` 受控读取**该 Product** 的一个版本。

        先要求 ``Capability.READ`` 并确认 Product 存在（任何 Repository 读取
        之前）；随后**只**经 ``HeroVersionRepository.get`` 读取调用方指定版本并
        核验归属——缺失（``None``）或返回快照属于其它 Product 一律返回稳定
        ``NotFoundError``（reason ``hero_version_not_found``），**不泄露**其它
        Product 是否拥有该版本；返回**非 None 且非 ``HeroVersion``**（坏返回
        类型）→ 固定 ``InvalidStateError``/``hero_repository_invalid``（fail-closed）。
        """
        key = clean_required_token(product_key, field="product_key")
        version_id = clean_required_token(
            hero_version_id, field="hero_version_id")
        self._require_read(context)
        self._require_product_exists(key)
        version = self._repository.get(version_id)
        if version is None:
            raise NotFoundError(
                _MSG_VERSION_MISSING,
                details={"field": "hero_version_id",
                         "reason": _REASON_VERSION_NOT_FOUND},
            )
        if not isinstance(version, HeroVersion):
            raise _state(_REASON_REPOSITORY_INVALID, _MSG_REPOSITORY_GET_TYPE,
                         field="repository")
        if version.hero_version_id != version_id:
            # 只读取调用方指定版本：Repository 返回了不同版本 → 固定 fail-closed。
            raise _state(_REASON_REPOSITORY_INVALID,
                         _MSG_REPOSITORY_IDENTITY_DRIFT, field="repository")
        if version.product_key != key:
            # 只读调用方指定版本：该 Product 不拥有此版本 → 稳定 not_found，
            # 不泄露其它 Product 是否拥有该版本。
            raise NotFoundError(
                _MSG_VERSION_MISSING,
                details={"field": "hero_version_id",
                         "reason": _REASON_VERSION_NOT_FOUND},
            )
        return self._view(version)

    def _view(self, version: HeroVersion) -> HeroVersionView:
        if version.group_bindings:
            get_context = getattr(self._existence, "get_context", None)
            context = get_context(version.product_key) if callable(get_context) else None
            if context is None:
                raise _state(_REASON_PRODUCT_QUERY_INVALID, _MSG_PRODUCT_QUERY_TYPE, field="existence")
            version = replace(version, bindings=version.resolved_bindings(context.variant_groups))
        return HeroVersionView.from_hero(version)

    # ------------------------------------------------------------ 校验

    @staticmethod
    def _require_read(context: object) -> ExecutionContext:
        """固定要求 Capability.READ（查询的唯一授权基础）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                _MSG_READ_CAPABILITY,
                details={"reason": _REASON_READ_REQUIRED},
            )
        return context

    def _require_product_exists(self, product_key: str) -> None:
        """经注入 ProductExistenceQuery 确认 product 存在（缺失 fail-closed）。"""
        found = self._existence.exists(product_key)
        if not isinstance(found, bool):
            raise _state(_REASON_PRODUCT_QUERY_INVALID, _MSG_PRODUCT_QUERY_TYPE,
                         field="existence")
        if not found:
            raise NotFoundError(
                _MSG_PRODUCT_MISSING,
                details={"field": "product_key",
                         "reason": _REASON_PRODUCT_MISSING},
            )

    def _list_versions(self, product_key: str) -> tuple[HeroVersion, ...]:
        """调用 Repository list；序列/元素类型/product_key 归属违约 fail-closed。

        每个元素必须是 ``HeroVersion`` 且 ``product_key`` 与请求一致（任一漂移
        抛固定 ``InvalidStateError``/``hero_repository_invalid``），防止跨商品
        列表泄露；返回顺序 = Repository 稳定顺序。"""
        listing = self._repository.list(product_key)
        if isinstance(listing, (str, bytes)) \
                or not isinstance(listing, Sequence):
            raise _state(_REASON_REPOSITORY_INVALID, _MSG_REPOSITORY_LIST_TYPE,
                         field="repository")
        items = tuple(listing)
        for item in items:
            if not isinstance(item, HeroVersion):
                raise _state(_REASON_REPOSITORY_INVALID,
                             _MSG_REPOSITORY_LIST_TYPE, field="repository")
            if item.product_key != product_key:
                raise _state(_REASON_REPOSITORY_INVALID,
                             _MSG_REPOSITORY_PRODUCT_DRIFT, field="repository")
        return items
