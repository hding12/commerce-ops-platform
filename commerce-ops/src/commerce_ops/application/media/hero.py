"""``commerce_ops.application.media.hero``：V2 主图版本纯 Application 领域状态机（S4-01b）。

本模块建立 V2 10.3 主图版本（Hero Version）的**纯内存领域合同**：不可变
``HeroVersion`` 快照（``DRAFT / READY / ARCHIVED`` 三值状态机）与显式状态迁移。
它**复用** Stage 3（``application.product.hero``，S3-03D1a 冻结）的公开校验/派生，
不复制、不改写任何 Stage 3 规则：

- ``HeroVersionBinding``（``variant_id`` + 64 位小写 sha256，内容寻址引用）——
  本模块不重定义，直接导入并使用其构造校验；
- ``require_hero_version_name``（V2 10.3 版本名规则）与
  ``derive_hero_version_name_key``（Unicode ``casefold()``）——``HeroVersion``
  构造即调用同一权威实现；``name_key`` 在快照内**自动派生且永不漂移**。

状态机语义（与 SQLite ``hero_versions`` 冻结触发器/CHECK 一致，机器值
``draft/ready/archived``）：

- ``DRAFT``：创建时即 DRAFT；**允许不完整**（bindings 可为任意子集，含空集）；
  可改名、可设置/移除每 Variant 单条绑定；只能经 ``promote`` 转 READY。
- ``READY``：由 ``promote`` 产出。调用方必须显式提供**活动 variant_id 集合**
  （**不得为空**：有效 Product 至少有一个有效活动 Variant，空集合不能产生
  READY），且版本绑定必须与该集合**恰好全量覆盖**（不多不少、无重复）。READY
  后不可原地改名、改绑定或回退；READY 只能 ``archive``。
- ``ARCHIVED``：由 ``archive`` 产出；仅"整理状态"，**不是渠道禁用**——归档
  **不删除绑定**、不表示渠道下架；已确认计划仍可引用（警示），不同 Channel
  Account 可继续测试。ARCHIVED 不可改名/改绑定/回退。

本领域**不存在** active/current/default 状态，也不提供激活、切换、设默认或回退
函数。版本名在单 Product 内不区分大小写唯一、归档后名称保留等由**后续
Repository**（数据库 ``(product_key, name_key)`` 唯一约束）负责；本纯领域不做任何
外部集合扫描。

新增 Variant 后旧 READY 版本对"新计划资格"的兼容性由显式覆盖检查派生
（``covers_variant`` / ``coverage_gap`` 只读派生），**不修改历史版本**。

边界与纪律：

- 只做纯内存转换：不实现 SQL/文件 IO/网络/Web/CLI/渠道/时钟/随机 ID。``version_id``、
  ``product_key``、``created_by`` 与全部时间戳都**由调用方显式提供**，本模块不生成、
  不临时发明。只用 Python 标准库 + ``application.contracts`` +
  ``application.product.hero``；不导入 infrastructure / adapters / cli / web。
- 对象不可变（frozen dataclass）；状态迁移/编辑返回**新实例**，原实例不变。
- 时间只接受 timezone-aware datetime 并在快照内规范化为 UTC（``+00:00``）；
  ``updated_at`` 沿快照生命周期单调不减。
- bindings 顺序**确定且 variant_id 唯一**：本模块以 ``variant_id`` 字典序作为
  canonical 顺序（等价内容无论以何种顺序构造/编辑都得到相同快照）；Product 遍历
  显示顺序属 Repository/UoW 结合 Product 上下文时的映射职责，不在本纯领域猜测。
- 动态值永不进入 ``repr``/公开错误：``repr`` 恒为 ``<redacted>``；错误 message 为
  静态文本，details 只含固定 ``field`` + ``reason``，**不回显**版本名、actor、
  ``variant_id``、SHA 正文、版本 ID 或时间正文。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum

from commerce_ops.application.contracts import (
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.product.hero import (
    HeroVersionBinding,
    derive_hero_version_name_key,
    require_hero_version_name,
)

# ---------------------------------------------------------------------------
# 稳定 details.reason 常量（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 非 DRAFT 版本不可改名
_REASON_RENAME_REQUIRES_DRAFT = "rename_requires_draft"
#: 非 DRAFT 版本不可设置/移除绑定
_REASON_EDIT_REQUIRES_DRAFT = "edit_requires_draft"
#: 非 DRAFT 版本不可 promote
_REASON_PROMOTE_REQUIRES_DRAFT = "promote_requires_draft"
#: 只有 READY 可归档
_REASON_ARCHIVE_REQUIRES_READY = "archive_requires_ready"
#: 只有 READY/ARCHIVED 可克隆
_REASON_CLONE_REQUIRES_TERMINAL = "clone_requires_ready_or_archived"
#: promote 时活动 Variant 缺绑定（覆盖不足）
_REASON_MISSING_BINDING = "missing_binding"
#: promote 时版本含活动集合之外的绑定（多余绑定）
_REASON_EXTRA_BINDING = "extra_binding"
#: bindings 或 active_variants 内 variant_id 重复
_REASON_DUPLICATE_VARIANT = "duplicate_variant"
#: promote 要求有效 Product 至少一个活动 Variant：活动集不得为空（只读覆盖派生
#: coverage_gap 不做该语义限制）
_REASON_EMPTY_ACTIVE_VARIANTS = "empty_active_variants"
#: 时间缺失 / 类型错 / naive
_REASON_INVALID_DATETIME = "invalid_datetime"
#: 时间倒退（updated_at < created_at，或迁移时刻早于当前 updated_at）
_REASON_INVALID_TIMELINE = "invalid_timeline"
#: 状态非 HeroVersionStatus 成员
_REASON_INVALID_STATUS = "invalid_status"

#: 控制字符（任意 C0 + DEL）。
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _invalid_state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（details 只含 field+reason，不回显输入值）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _require_identity(value: object, field: str) -> str:
    """身份/token 字段：非空、无控制字符（原样保留，不 strip、不 normalize）。

    与 ``application.product.hero`` 同一语义：只拒绝非字符串、空/纯空白与控制
    字符；合法值原样返回。``details`` 只含固定 field/reason，不回显输入值。
    """
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string")
    if not value.strip():
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _CONTROL_RE.search(value) is not None:
        raise _invalid(field, "control_characters",
                       f"{field} must not contain control characters")
    return value


def _require_utc(value: object, *, field: str, message: str) -> datetime:
    """timezone-aware datetime → 规范化为 UTC；naive/非 datetime 稳定拒绝。"""
    if not isinstance(value, datetime):
        raise _invalid(field, _REASON_INVALID_DATETIME, message)
    if value.tzinfo is None or value.utcoffset() is None:
        raise _invalid(field, _REASON_INVALID_DATETIME, message)
    return value.astimezone(timezone.utc)


def _canonical_bindings(value: object,
                        message: str) -> tuple[HeroVersionBinding, ...]:
    """校验 bindings 形状并把等价内容规范化为确定顺序。

    - 只接受 ``list``/``tuple``（拒绝字符串/集合等非确定形状）；
    - 元素必须都是已校验 ``HeroVersionBinding``；
    - ``variant_id`` 必须唯一（重复 → ``duplicate_variant``）；
    - 顺序确定为 ``variant_id`` 升序（canonical 顺序；Product 遍历显示顺序由
      Repository/UoW 结合 Product 上下文映射，不在此猜测）。
    """
    if not isinstance(value, (list, tuple)):
        raise _invalid("bindings", "invalid_type", message)
    seen: set[str] = set()
    cleaned: list[HeroVersionBinding] = []
    for index, item in enumerate(value):
        if not isinstance(item, HeroVersionBinding):
            raise _invalid(f"bindings[{index}]", "invalid_type", message)
        if item.variant_id in seen:
            raise _invalid("bindings", _REASON_DUPLICATE_VARIANT, message)
        seen.add(item.variant_id)
        cleaned.append(item)
    cleaned.sort(key=lambda binding: binding.variant_id)
    return tuple(cleaned)


def _validate_active_variants(value: object) -> tuple[str, ...]:
    """校验调用方显式提供的活动 variant_id 集合 → 去重后升序 tuple。

    拒绝非字符串集合（``invalid_type``）、任一非法身份 token（与身份规则同源：
    ``invalid_type``/``empty``/``control_characters``）与重复项
    （``duplicate_variant``）。返回升序 tuple 以保证后续比较/输出确定。
    """
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple,
                                                                 set, frozenset)):
        raise _invalid("active_variants", "invalid_type",
                       "active variants must be a non-string collection")
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in value:
        token = _require_identity(item, "active_variants")
        if token in seen:
            raise _invalid("active_variants", _REASON_DUPLICATE_VARIANT,
                           "active variants must not repeat a variant")
        seen.add(token)
        cleaned.append(token)
    cleaned.sort()
    return tuple(cleaned)


# ---------------------------------------------------------------------------
# HeroVersionStatus
# ---------------------------------------------------------------------------


class HeroVersionStatus(StrEnum):
    """主图版本状态（V2 10.3 三值状态机；机器值对齐 ``hero_versions.status``）。

    只允许 ``DRAFT -> READY -> ARCHIVED`` 单向推进（``promote``/``archive``）；
    不存在 active/current/default 状态。
    """

    DRAFT = "draft"
    READY = "ready"
    ARCHIVED = "archived"


# ---------------------------------------------------------------------------
# HeroVersion（不可变快照 + 显式状态迁移）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class HeroGroupBinding:
    media_group_id: str
    sha256: str | None

    def __post_init__(self):
        if not isinstance(self.media_group_id, str) or re.fullmatch(r"mg-[a-f0-9]{64}", self.media_group_id) is None:
            raise _invalid("media_group_id", "invalid_type", "invalid media group identity")
        if self.sha256 is not None and (not isinstance(self.sha256, str) or re.fullmatch(r"[a-f0-9]{64}", self.sha256) is None):
            raise _invalid("sha256", "invalid_type", "invalid media hash")

    def __repr__(self):
        return "<HeroGroupBinding redacted>"


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class HeroVersion:
    """主图版本的不可变快照（V2 10.3 数据合同 + S4-01b 三值状态机）。

    - ``hero_version_id`` / ``product_key``：版本身份（自包含；product_key 标识
      所属 Product；本领域不生成身份）。
    - ``version_name`` / ``name_key``：用户自定义版本名 + 应用层 Unicode
      ``casefold()`` 派生（复用 ``application.product.hero`` 权威校验/派生；
      ``name_key`` 构造时自动派生，值与名称永不漂移）。
    - ``status``：``HeroVersionStatus`` 三值之一。直接构造默认 ``DRAFT``；
      ``READY``/``ARCHIVED`` 的**规范来源是 ``promote``/``archive`` 迁移**。
    - ``bindings``：canonical 顺序（``variant_id`` 升序）且 ``variant_id`` 唯一；
      每个元素为已校验 ``HeroVersionBinding``（内容寻址引用；同一原始媒体可被
      多个版本/ Variant 复用，Blob 不因绑定而复制）。
    - ``created_by`` / ``created_at`` / ``updated_at``：创建者与显式时刻（一律
      timezone-aware 并规范化为 UTC；``updated_at >= created_at``）。

    不可变：所有编辑/迁移（``rename``/``set_binding``/``remove_binding``/
    ``promote``/``archive``/``clone``）都返回**新实例**，原快照不变。本模块不读
    时钟、不生成 ID；时间与身份由调用方显式提供。``repr`` 恒为 ``<redacted>``；
    失败抛稳定错误（details 只含 field/reason，不回显输入值）。
    """

    #: 派生（不可覆盖、不可作为构造参数）：version_name 的 Unicode casefold。
    name_key: str = field(init=False)
    hero_version_id: str
    product_key: str
    version_name: str
    created_by: str
    created_at: datetime
    status: HeroVersionStatus = HeroVersionStatus.DRAFT
    bindings: tuple[HeroVersionBinding, ...] = ()
    group_bindings: tuple[HeroGroupBinding, ...] = ()
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        _require_identity(self.hero_version_id, "hero_version_id")
        _require_identity(self.product_key, "product_key")
        # 版本名规则（V2 10.3）与 name_key 派生直接复用 application.product.hero。
        require_hero_version_name(self.version_name)
        object.__setattr__(
            self, "name_key",
            derive_hero_version_name_key(self.version_name),
        )
        if not isinstance(self.status, HeroVersionStatus):
            raise _invalid("status", _REASON_INVALID_STATUS,
                           "hero version status must be a HeroVersionStatus "
                           "member")
        object.__setattr__(
            self, "bindings",
            _canonical_bindings(
                self.bindings,
                "hero version bindings must be a sequence of "
                "HeroVersionBinding values with unique variant_ids",
            ),
        )
        if not isinstance(self.group_bindings, (tuple, list)) or any(not isinstance(item, HeroGroupBinding) for item in self.group_bindings):
            raise _invalid("group_bindings", "invalid_type", "invalid shared hero bindings")
        if len({item.media_group_id for item in self.group_bindings}) != len(self.group_bindings):
            raise _invalid("group_bindings", "duplicate_group", "duplicate shared hero binding")
        object.__setattr__(self, "group_bindings", tuple(sorted(self.group_bindings, key=lambda item: item.media_group_id)))
        _require_identity(self.created_by, "created_by")
        created_at = _require_utc(
            self.created_at, field="created_at",
            message="hero version created_at must be timezone-aware",
        )
        updated_at = (
            created_at
            if self.updated_at is None
            else _require_utc(self.updated_at, field="updated_at",
                              message="hero version updated_at must be "
                                      "timezone-aware")
        )
        if updated_at < created_at:
            raise _invalid("updated_at", _REASON_INVALID_TIMELINE,
                           "hero version updated_at must not be earlier than "
                           "created_at")
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "updated_at", updated_at)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    # ------------------------------------------------------------ 只读派生

    @property
    def bound_variant_ids(self) -> frozenset[str]:
        """本版本已绑定的 Variant id 集合（只读；归档后仍保留绑定）。"""
        return frozenset(binding.variant_id for binding in self.bindings)

    @property
    def is_terminal(self) -> bool:
        """``READY``/``ARCHIVED`` 为终态（不可原地改名/改绑定）。"""
        return self.status is not HeroVersionStatus.DRAFT

    def covers_variant(self, variant_id: object) -> bool:
        """该 Variant 是否在本版本有一条主图绑定（V2 10.4 缩略图资格派生）。

        只读派生，不修改本版本；非法 variant_id 稳定拒绝（不回显输入值）。
        """
        token = _require_identity(variant_id, "variant_id")
        return token in self.bound_variant_ids

    def coverage_gap(self, active_variant_ids: object) -> tuple[str, ...]:
        """活动 Variant 中本版本**缺失绑定**的 id（升序；空 = 全量覆盖）。

        显式覆盖检查的只读派生（新增 Variant 后旧 READY 的兼容性由此判断），
        **不修改历史版本**。只报告"活动但未绑定"的缺口（结果为空 = 全量覆盖）：
        历史/非活动 Variant 上保留的多余绑定不参与（归档不删除绑定）。输入集合
        形状、身份 token、无重复按 ``promote`` 同一规则校验；错误不回显输入正文。
        本只读派生不产生 READY，故不做空集语义限制：空活动集返回空缺口。
        """
        active = _validate_active_variants(active_variant_ids)
        bound = self.bound_variant_ids
        return tuple(sorted(variant for variant in active
                            if variant not in bound))

    # ------------------------------------------------------------ DRAFT 编辑

    def rename(self, new_version_name: object, *,
               at: object) -> "HeroVersion":
        """DRAFT 改名（V2 10.3：READY 后不可改名，改动 = 克隆新版本）。

        返回同身份/同绑定的新 DRAFT；``name_key`` 重新派生。非 DRAFT 抛
        ``InvalidStateError``（``rename_requires_draft``）。时间不得倒退。
        """
        if self.status is not HeroVersionStatus.DRAFT:
            raise _invalid_state("hero_version", _REASON_RENAME_REQUIRES_DRAFT,
                                 "only draft hero versions can be renamed")
        require_hero_version_name(new_version_name)
        at = self._require_at(at)
        return replace(self, version_name=new_version_name, updated_at=at)

    def set_binding(self, binding: object, *, at: object) -> "HeroVersion":
        """DRAFT 期设置/替换该 Variant 的**单条**主图绑定。

        已绑定 Variant = 替换 sha256 引用；未绑定 = 新增。每 Variant 至多一条
        绑定由唯一性保证（重复设置只是替换，不会产生重复行）。绑定必须为已校验
        ``HeroVersionBinding``（复用 Stage 3 构造校验）。非 DRAFT 抛
        ``InvalidStateError``（``edit_requires_draft``）。返回新 DRAFT。
        """
        if self.status is not HeroVersionStatus.DRAFT:
            raise _invalid_state("hero_version", _REASON_EDIT_REQUIRES_DRAFT,
                                 "hero bindings can only be edited on a draft "
                                 "hero version")
        if not isinstance(binding, HeroVersionBinding):
            raise _invalid("binding", "invalid_type",
                           "binding must be a HeroVersionBinding")
        at = self._require_at(at)
        by_variant = {item.variant_id: item for item in self.bindings}
        by_variant[binding.variant_id] = binding
        return replace(self, bindings=tuple(by_variant.values()), updated_at=at)

    def set_group_binding(self, group_id: str, sha256: str | None, member_ids: frozenset[str], *, at: object) -> "HeroVersion":
        if self.status is not HeroVersionStatus.DRAFT:
            raise _invalid_state("hero_version", _REASON_EDIT_REQUIRES_DRAFT, "shared hero edits require a draft")
        # Remove obsolete legacy ownership for this colour; one group owns the image.
        kept = tuple(item for item in self.bindings if item.variant_id not in member_ids)
        groups = {item.media_group_id: item for item in self.group_bindings}
        # An empty group retains shared ownership; legacy SKU writes stay blocked.
        groups[group_id] = HeroGroupBinding(group_id, sha256)
        return replace(self, bindings=kept, group_bindings=tuple(groups.values()), updated_at=self._require_at(at))

    def resolved_bindings(self, variant_groups: dict[str, str]) -> tuple[HeroVersionBinding, ...]:
        groups = {item.media_group_id: item.sha256 for item in self.group_bindings}
        result = {item.variant_id: item for item in self.bindings}
        for variant_id, group_id in variant_groups.items():
            if group_id in groups:
                result.pop(variant_id, None)
                if groups[group_id] is not None:
                    result[variant_id] = HeroVersionBinding(variant_id=variant_id, sha256=groups[group_id])
        return tuple(result[key] for key in sorted(result))

    def remove_binding(self, variant_id: object, *,
                       at: object) -> "HeroVersion":
        """DRAFT 期移除该 Variant 的主图绑定（每 Variant 单条，移除即解除）。

        未绑定的 Variant 为无操作（返回自身；与 SQLite ``DELETE`` 无匹配行语义
        一致，幂等）。非 DRAFT 抛 ``InvalidStateError``
        （``edit_requires_draft``）。返回新 DRAFT。
        """
        if self.status is not HeroVersionStatus.DRAFT:
            raise _invalid_state("hero_version", _REASON_EDIT_REQUIRES_DRAFT,
                                 "hero bindings can only be edited on a draft "
                                 "hero version")
        token = _require_identity(variant_id, "variant_id")
        at = self._require_at(at)
        kept = tuple(item for item in self.bindings
                     if item.variant_id != token)
        if len(kept) == len(self.bindings):
            return self
        return replace(self, bindings=kept, updated_at=at)

    # ------------------------------------------------------------ 状态迁移

    def promote(self, active_variant_ids: object, *,
                at: object) -> "HeroVersion":
        """``DRAFT -> READY``：要求版本绑定与活动 Variant 集合**恰好全量覆盖**。

        调用方必须显式提供当前活动 variant_id 集合（**不得为空**：有效 Product
        至少有一个有效活动 Variant，空集合不能产生 READY；空集以稳定
        ``empty_active_variants`` 拒绝）；以下任一情况抛
        ``InvalidStateError``：活动 Variant 缺绑定（``missing_binding``）、版本
        含活动集合之外的绑定（``extra_binding``）。输入形状/空集/身份/重复问题
        抛 ``InvalidArgumentError``（``invalid_type``/``empty_active_variants``/
        ``empty``/``control_characters``/``duplicate_variant``）。非 DRAFT 抛
        ``InvalidStateError``（``promote_requires_draft``）。覆盖校验不修改
        历史：失败时原 DRAFT 不变；成功后返回 READY 新实例（绑定不变）。
        """
        if self.status is not HeroVersionStatus.DRAFT:
            raise _invalid_state("hero_version", _REASON_PROMOTE_REQUIRES_DRAFT,
                                 "only draft hero versions can be promoted")
        at = self._require_at(at)
        active = _validate_active_variants(active_variant_ids)
        if not active:
            # 有效 Product 至少有一个活动 Variant：空集合不能产生 READY。
            raise _invalid("active_variants", _REASON_EMPTY_ACTIVE_VARIANTS,
                           "active variants must not be empty: a valid "
                           "product has at least one active variant")
        active_set = frozenset(active)
        bound = self.bound_variant_ids
        if active_set - bound:
            raise _invalid_state("active_variants", _REASON_MISSING_BINDING,
                                 "every active variant must have exactly one "
                                 "hero binding before promotion")
        if bound - active_set:
            raise _invalid_state("active_variants", _REASON_EXTRA_BINDING,
                                 "a draft hero version must not bind variants "
                                 "outside the active set")
        return replace(self, status=HeroVersionStatus.READY, updated_at=at)

    def archive(self, *, at: object) -> "HeroVersion":
        """``READY -> ARCHIVED``：归档是整理状态而非渠道禁用。

        READY 唯一后继迁移；归档**不删除绑定**、不表示渠道下架。非 READY（DRAFT
        或已 ARCHIVED）抛 ``InvalidStateError``（``archive_requires_ready``）；
        不存在取消归档/回退 READY 的函数。返回 ARCHIVED 新实例。
        """
        if self.status is not HeroVersionStatus.READY:
            raise _invalid_state("hero_version", _REASON_ARCHIVE_REQUIRES_READY,
                                 "only ready hero versions can be archived")
        at = self._require_at(at)
        return replace(self, status=HeroVersionStatus.ARCHIVED, updated_at=at)

    def clone(self, *, new_hero_version_id: object,
              new_version_name: object, new_created_by: object,
              new_created_at: object) -> "HeroVersion":
        """READY/ARCHIVED 显式克隆为**新 DRAFT**（改动 = 克隆新版本）。

        新 DRAFT 使用调用方提供的新 ``hero_version_id``、版本名、创建者与创建
        时间；``product_key`` 不变；**复用原绑定**（同一 ``HeroVersionBinding``
        引用 = 内容寻址复用，**不复制媒体 Blob**）。克隆出的 DRAFT 可继续编辑并
        重新 promote。DRAFT 克隆抛 ``InvalidStateError``
        （``clone_requires_ready_or_archived``，DRAFT 直接编辑即可，无需克隆）。
        原快照不变。
        """
        if self.status not in (HeroVersionStatus.READY,
                               HeroVersionStatus.ARCHIVED):
            raise _invalid_state(
                "hero_version", _REASON_CLONE_REQUIRES_TERMINAL,
                "only ready or archived hero versions can be cloned")
        _require_identity(new_hero_version_id, "new_hero_version_id")
        require_hero_version_name(new_version_name)
        _require_identity(new_created_by, "new_created_by")
        new_created_at = _require_utc(
            new_created_at, field="new_created_at",
            message="cloned hero version created_at must be timezone-aware",
        )
        return HeroVersion(
            hero_version_id=new_hero_version_id,
            product_key=self.product_key,
            version_name=new_version_name,
            created_by=new_created_by,
            created_at=new_created_at,
            status=HeroVersionStatus.DRAFT,
            bindings=self.bindings,
            group_bindings=self.group_bindings,
            updated_at=new_created_at,
        )

    # ------------------------------------------------------------ 内部工具

    def _require_at(self, value: object) -> datetime:
        """迁移时刻：timezone-aware 且不早于当前 ``updated_at``（时间不回退）。"""
        at = _require_utc(value, field="at",
                          message="hero version transition time must be "
                                  "timezone-aware")
        if at < self.updated_at:
            raise _invalid_state("at", _REASON_INVALID_TIMELINE,
                                 "hero version time must not move backwards")
        return at


__all__ = [
    "HeroVersion",
    "HeroVersionStatus",
]
