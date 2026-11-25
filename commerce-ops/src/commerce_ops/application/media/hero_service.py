"""``commerce_ops.application.media.hero_service``：Hero 主图版本 Application 写服务（S4-02B）。

本模块把 S4-01B（``application.media.hero``）冻结的 **纯内存主图版本状态机**与
S4-01C ``HeroVersionRepository`` Port 语义安全接到 **独立于 Product Revision 的
Application Mutation 栈**，为后续 Web/CLI 冻结唯一可消费的命令、结果与原子提交
Port。**本服务不生成任何 Product Revision**，不走 Product Revision 的
``MutationExecutor`` / ``MutationRequest``（V2 6.3 只约束商品 Revision 内容，
主图版本是独立版本行）；也不调用 Repository 写方法、不伪造 ``mutation_intents``。

命令与结果（冻结）：

- ``HeroMutationAction`` 固定八动作：``CREATE_DRAFT``（新建空 DRAFT）、
  ``CLONE_DRAFT``（克隆 READY/ARCHIVED → 新 DRAFT）、``RENAME_DRAFT``、
  ``SET_BINDING``、``REMOVE_BINDING``、``PROMOTE``（DRAFT → READY）、
  ``ARCHIVE``（READY → ARCHIVED）、``DELETE_DRAFT``（只删 DRAFT）。命令不可变，
  每个动作只允许自身载荷字段，其余字段出现即 fail-closed；显式携带
  ``ExecutionContext``（非空 Idempotency-Key）、``mutation_id``、``product_key``、
  目标/来源 version identity 与动作载荷。
- ``HeroMutationRequest``：不可变原子写入 DTO —— ``mutation_id`` / ``operation``
  / ``action`` / ``context`` / ``previous``（可空）/ ``current``（可空）/
  ``source_version_id``（仅 clone）/ ``request_fingerprint``（服务从命令预计算
  的规范指纹，同一值已用于预检探测）。以 ``previous/current`` 形状精确表达
  **create / save / delete** 三种写入（对应 Repository Port ``create_draft`` /
  CAS ``save`` / CAS ``delete_draft``）。不含 Product Revision、路径、bytes、
  Repository 或异常对象。
- ``HeroMutationReplayRequest``：**幂等预检**最小探测 DTO（不含任何带时间快照
  或内容正文）：``mutation_id`` / ``operation`` / ``action`` / ``context`` /
  ``product_key`` / ``hero_version_id`` / ``request_fingerprint``。服务在每次
  门禁后的 execute 中**恰一次**交提交器 ``resolve_replay`` 判定该请求此前是否
  已产生终态。
- ``HeroMutationSubmitter``：runtime_checkable 原子提交 Port（真实对象将由后续
  Infrastructure 层实现，负责 SQLite 事务、幂等、CAS 与审计）：``resolve_replay``
  （幂等预检；命中返回既有终态结果，未命中返回 None）+ ``execute``（提交完整
  ``HeroMutationRequest``）；服务在内容确有变化时**恰一次**调用 ``execute``，
  NO_CHANGE 时零调用，预检命中时对版本/Product context/Blob/clock/execute
  全部零调用。

固定执行顺序（不可调换；服务**在任何读取前**检查 Capability 与维护写门禁，
内容 no-op 同样必须先过门禁）：

1. 命令类型检查 → ``Capability.PRODUCT_WRITE`` → 注入维护门禁
   ``require_write_allowed(context, HERO_MUTATION_OPERATION)``。
2. 从命令派生**规范请求指纹**（只含用户动作语义：action / product_key /
   hero_version_id 与该动作允许的 version_name / source_version_id /
   binding variant+sha / variant_id；**不含** request_id、actor、capabilities、
   idempotency key、mutation_id、系统时间、previous/current 快照或任何运行态）
   → 构造 ``HeroMutationReplayRequest`` 交 ``submitter.resolve_replay`` **恰一次**
   **幂等预检**：命中（返回既有终态结果）→ 核验返回类型 / mutation/product /
   version 身份 / 终态 / ``replayed=true`` 后直接投影返回（不读取版本、Product
   context、Blob、时钟，也不调用 ``execute``）；未命中（None）→ 进入步骤 3。
3. 按动作经注入只读 Port 读取 **命令指定**的版本快照（不存在 → ``NotFoundError``；
   属其他商品 → 稳定错误；版本读取是 CAS 的 ``previous`` 输入，服务从不读取
   “current/default” 主图版本）。
4. 显式时钟只读一次（``created_at``/``updated_at``/``at``），纯领域方法负责全部
   状态机校验（改名/绑定需 DRAFT、promote 需 DRAFT+覆盖、archive 需 READY、
   clone 需 READY/ARCHIVED —— 服务**绝不复制**这些规则，领域抛错直接透传）。
5. SET_BINDING 经注入 Product context 查询确认商品存在、版本属于该商品、
   绑定的 variant 当前有效活动，并经注入 ``MediaBlobRepository`` 确认 SHA 已存
   blob；PROMOTE 从 Product context 读取**完整当前活动 variant 集合**后调用
   ``HeroVersion.promote``。SET_BINDING 的上下文/Blob 核验发生在任何内容
   no-op 判定**之前**（同 SHA 的重复绑定也必须先通过核验才可能返回
   NO_CHANGE）。ARCHIVE/DELETE 不隐式下架渠道、不删除 Blob。
6. 内容比较（改名同名 / 绑定同 variant+sha / 移除未绑定 variant，且 SET_BINDING
   已先通过上述上下文/Blob 核验）→ 显式 ``NO_CHANGE``（零提交）。
7. 内容变化 → 重建同一形状的 ``HeroMutationRequest``（携带同一已计算指纹）交
   提交器恰一次；提交结果投影只含安全身份（``mutation_id``/``product_key``/
   ``hero_version_id``）、action、状态与 ``replayed``，**不含** SHA/文件名/
   绑定正文。

指纹派生与提交器都不会从带时间快照反推语义，也不猜测指纹：指纹唯一权威来源
是步骤 2 从命令的稳定紧凑键排序 JSON + SHA-256 派生的小写 64 位十六进制；探测
与后续请求必须携带同一已计算值。

错误使用既有 ``CommerceOpsError`` 稳定码；错误 message 为静态文本，details 只含
固定 ``field``/``reason``，**不回显**版本名 / actor / variant_id / SHA / 身份 /
时间 / mutation_id 正文。``repr`` 恒为 ``<redacted>``。

依赖纪律：本模块只用 Python 标准库 + ``application.contracts`` +
``application.media.hero`` + ``application.product.hero`` 只读合同；**不导入**
adapters / infrastructure / web / cli / worker / SQLite / 路径 / 环境变量 /
``core.v2`` / ``application.mutation`` / ``application.system``，也不扩展
``application.media.__all__`` 冻结面（新符号只在本模块导出）。
"""

from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType
from commerce_ops.application.media.hero import HeroGroupBinding

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MediaBlobRepository,
    MutationStatus,
    NotFoundError,
    PermissionDeniedError,
)
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.product.hero import HeroVersionBinding

# ---------------------------------------------------------------------------
# 冻结常量 / 稳定 reason（新增须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: Hero 主图版本 Application Mutation 的固定 operation token
#: （journal/intent/维护门禁共用家族 token；动作细节由 action 表达）。
HERO_MUTATION_OPERATION: Final[str] = "media.hero.mutate"

#: 命令类型/形状非法（含未知动作、动作载荷互斥违约、缺必填载荷字段）。
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
#: 动作枚举未知。
_REASON_UNKNOWN_ACTION: Final[str] = "unknown_action"
#: 载荷字段缺失（该动作要求但未提供）。
_REASON_MISSING_FIELD: Final[str] = "missing_field"
#: 不属于该动作的额外字段出现（互斥违约）。
_REASON_EXTRA_FIELD: Final[str] = "extra_field"
#: 幂等键缺失（任何 IO 前拒绝）。
_REASON_IDEMPOTENCY_KEY_MISSING: Final[str] = "idempotency_key_missing"
#: request.operation 必须等于冻结常数 HERO_MUTATION_OPERATION。
_REASON_OPERATION_MISMATCH: Final[str] = "operation_mismatch"
#: create 请求的 current 非 DRAFT（只允许新建 DRAFT 行）。
_REASON_CREATE_REQUIRES_DRAFT: Final[str] = "create_requires_draft"
#: delete 请求的 previous 非 DRAFT（只允许删除 DRAFT 行）。
_REASON_DELETE_REQUIRES_DRAFT: Final[str] = "delete_requires_draft"
#: 缺少 product.write 能力。
_REASON_PRODUCT_WRITE_REQUIRED: Final[str] = "product_write_required"
#: CLONE_DRAFT 的新版本 id 等于来源 id（自引用形状非法）。
_REASON_SAME_AS_SOURCE: Final[str] = "same_as_source"
#: 指定版本（目标/来源）不存在。
_REASON_VERSION_MISSING: Final[str] = "version_missing"
#: reader 返回类型/身份违约（非 HeroVersion|None、id 漂移）。
_REASON_READER_INVALID: Final[str] = "reader_invalid"
#: 加载版本属另一商品（命令 product_key 与版本 product_key 不一致）。
_REASON_PRODUCT_KEY_MISMATCH: Final[str] = "product_key_mismatch"
#: Product context 查询无结果（商品不存在）。
_REASON_PRODUCT_MISSING: Final[str] = "product_missing"
#: Product context 返回类型/商品身份违约（非 DTO 或 product_key 不一致）。
_REASON_CONTEXT_INVALID: Final[str] = "context_invalid"
#: SET_BINDING 目标 variant 未知（不在商品已知 variant 集合内）。
_REASON_UNKNOWN_VARIANT: Final[str] = "unknown_variant"
#: SET_BINDING 目标 variant 已知但当前非活动。
_REASON_VARIANT_INACTIVE: Final[str] = "variant_inactive"
#: 引用的 MediaBlob 缺失。
_REASON_MEDIA_BLOB_MISSING: Final[str] = "media_blob_missing"
#: submitter 返回类型/身份/终态违约。
_REASON_SUBMITTER_INVALID: Final[str] = "submitter_invalid"
#: 构造期依赖注入不满足合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: 显式时钟调用抛错 / 返回非 datetime / 返回 naive。
_REASON_CLOCK_FAILURE: Final[str] = "clock_failure"
_REASON_CLOCK_INVALID_TYPE: Final[str] = "clock_invalid_type"
_REASON_CLOCK_NAIVE: Final[str] = "clock_naive"
#: request_fingerprint 形状非法（非小写 64 位十六进制）。
_REASON_FINGERPRINT_INVALID: Final[str] = "invalid_fingerprint"

#: 固定公开 message（不含任何用户输入/内容；保持稳定便于消费方匹配）。
_MSG_REQUEST_TYPE: Final[str] = "command must be a HeroMutationCommand"
_MSG_ACTION_TYPE: Final[str] = "action must be a HeroMutationAction member"
_MSG_ACTION_UNKNOWN: Final[str] = "unknown hero mutation action"
_MSG_EXECUTION_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_IDEMPOTENCY_MISSING: Final[str] = \
    "an idempotency key is required for a hero mutation"
_MSG_OPERATION_MISMATCH: Final[str] = \
    "operation must equal the frozen hero mutation operation token"
_MSG_NAME_REQUIRED: Final[str] = \
    "version_name is required for this hero mutation action"
_MSG_NAME_TYPE: Final[str] = "version_name must be a string"
_MSG_SOURCE_REQUIRED: Final[str] = \
    "source_version_id is required for cloning a hero version"
_MSG_SAME_AS_SOURCE: Final[str] = \
    "the new hero version id must differ from the source version id"
_MSG_BINDING_REQUIRED: Final[str] = \
    "binding is required for set_binding"
_MSG_BINDING_TYPE: Final[str] = "binding must be a HeroVersionBinding"
_MSG_VARIANT_REQUIRED: Final[str] = \
    "variant_id is required for remove_binding"
_MSG_EXTRA_FIELD: Final[str] = \
    "the payload field is not allowed for this hero mutation action"
_MSG_CAPABILITY: Final[str] = "actor lacks the product.write capability"
_MSG_VERSION_MISSING: Final[str] = \
    "the hero version was not found for the requested product"
_MSG_READER_TYPE: Final[str] = "the version reader returned an invalid value"
_MSG_PRODUCT_MISMATCH: Final[str] = \
    "the loaded hero version does not belong to the requested product"
_MSG_PRODUCT_MISSING: Final[str] = \
    "the product context was not found for the requested product"
_MSG_CONTEXT_TYPE: Final[str] = \
    "the product context query returned an invalid value"
_MSG_CONTEXT_PRODUCT_MISMATCH: Final[str] = \
    "the product context does not match the requested product"
_MSG_UNKNOWN_VARIANT: Final[str] = \
    "the binding variant is not a variant of the product"
_MSG_VARIANT_INACTIVE: Final[str] = \
    "the binding variant is not currently active in the product"
_MSG_BLOB_MISSING: Final[str] = "a referenced media blob is missing"
_MSG_SUBMITTER_TYPE: Final[str] = \
    "the mutation submitter returned an invalid value"
_MSG_SUBMITTER_IDENTITY: Final[str] = \
    "the submitted mutation result identity does not match the command"
_MSG_SUBMITTER_STATUS: Final[str] = \
    "the mutation submitter returned an unsupported terminal status"
_MSG_SUBMITTER_REPLAY: Final[str] = \
    "a resolved replay result must carry replayed=true"
_MSG_FINGERPRINT_FORMAT: Final[str] = \
    "request fingerprint must be 64 lowercase hex characters"
_MSG_DELETE_NOT_DRAFT: Final[str] = \
    "only draft hero versions can be deleted"

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

#: 规范请求指纹格式：严格小写 64 位十六进制（与统一媒体账本 request_fingerprint
#: DDL 约束一致；不接受大写/非 hex/长度漂移输入）。
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# 动作 / 结果状态枚举
# ---------------------------------------------------------------------------


class HeroMutationAction(StrEnum):
    """Hero 主图版本 Application Mutation 动作（S4-02B 冻结；新增须 Codex 审核）。

    机器值稳定（小写 snake）；与 Repository Port 写方法形状对应：
    create（``CREATE_DRAFT`` / ``CLONE_DRAFT``）、save（改名/绑定/promote/
    archive，CAS）、delete（``DELETE_DRAFT``，CAS）。
    """

    CREATE_DRAFT = "create_draft"
    CLONE_DRAFT = "clone_draft"
    RENAME_DRAFT = "rename_draft"
    SET_BINDING = "set_binding"
    SET_GROUP_BINDING = "set_group_binding"
    REMOVE_GROUP_BINDING = "remove_group_binding"
    REMOVE_BINDING = "remove_binding"
    PROMOTE = "promote"
    ARCHIVE = "archive"
    DELETE_DRAFT = "delete_draft"


class HeroMutationApplyStatus(StrEnum):
    """一次 Hero Mutation 的**终态**结果状态。

    - ``NO_CHANGE``：内容无变化（同名改名 / 同 SHA 绑定 / 移除未绑定 variant）；
      已过门禁但未调用原子提交 Port。
    - ``APPLIED``：写入已提交（可能为幂等重放，见 ``replayed``）。
    - ``NEEDS_REVIEW``：提交落入需人工注意的终态（journal needs_review）。
    """

    NO_CHANGE = "no_change"
    APPLIED = "applied"
    NEEDS_REVIEW = "needs_review"


# ---------------------------------------------------------------------------
# 最小注入 Port（runtime_checkable；组合根注入结构 conform 的真实对象）
# ---------------------------------------------------------------------------


@runtime_checkable
class HeroVersionReader(Protocol):
    """按 ``hero_version_id`` 读取完整版本快照的只读 Port。

    与 ``HeroVersionRepository.get`` 对齐；真实对象为 S4-01c
    ``SQLiteHeroVersionRepository``（结构 conform）。服务只用它读取**命令指定**
    的版本（目标或克隆来源），不读取 current/default、不调用任何写方法。
    """

    def get(self, hero_version_id: str) -> HeroVersion | None:
        """读取完整不可变快照；不存在返回 None。"""


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroProductContext:
    """当前商品活动上下文的只读投影（构造即校验；S4-02B 冻结）。

    由注入的 Product context 查询返回（未来组合根适配 product-core 当前商品
    状态构造本 DTO）：``product_key`` + 该商品**全部已知 variant id**（含非活动）
    + 当前**有效活动**子集（``active ⊆ variant_ids`` 构造即校验）。服务只在
    SET_BINDING / PROMOTE 读取它；DTO 字段不回显任何值（``repr`` 脱敏）。
    """

    product_key: str
    variant_ids: frozenset[str]
    active_variant_ids: frozenset[str]
    variant_groups: dict[str, str]

    def __init__(
        self,
        *,
        product_key: object,
        variant_ids: object,
        active_variant_ids: object,
        variant_groups: dict[str, str] | None = None,
    ) -> None:
        cleaned_product = _clean_identity(product_key, "product_key")
        known = _clean_identity_set(variant_ids, "variant_ids")
        active = _clean_identity_set(active_variant_ids, "active_variant_ids")
        if not active.issubset(known):
            raise InvalidArgumentError(
                "the active variant ids must be a subset of the product "
                "variant ids",
                details={"field": "active_variant_ids",
                         "reason": _REASON_CONTEXT_INVALID},
            )
        object.__setattr__(self, "product_key", cleaned_product)
        object.__setattr__(self, "variant_ids", known)
        groups = dict(variant_groups or {})
        if set(groups) - known or any(not isinstance(v, str) or re.fullmatch(r"mg-[a-f0-9]{64}", v) is None for v in groups.values()):
            raise _invalid("variant_groups", "invalid_type", "invalid media group mapping")
        object.__setattr__(self, "variant_groups", MappingProxyType(groups))
        object.__setattr__(self, "active_variant_ids", active)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def is_active(self, variant_id: str) -> bool:
        """该 variant 是否属于商品且当前有效活动。"""
        return variant_id in self.active_variant_ids

    def is_known(self, variant_id: str) -> bool:
        """该 variant 是否属于商品的已知 variant 集合（含非活动）。"""
        return variant_id in self.variant_ids


@runtime_checkable
class HeroProductContextQuery(Protocol):
    """当前商品活动上下文的只读查询 Port（组合根注入）。

    服务只在 SET_BINDING（确认商品存在、variant 当前有效活动）与 PROMOTE
    （读取完整当前活动 variant 集合）读取；返回 ``None`` = 商品不存在。
    """

    def get_context(self, product_key: str) -> HeroProductContext | None:
        """读取指定商品的当前活动上下文；商品不存在返回 None。"""


@runtime_checkable
class HeroMutationSubmitter(Protocol):
    """Hero 版本原子提交 Port（真实对象由后续 Infrastructure 层实现）。

    提交器负责 SQLite 事务、幂等（journal）、CAS 与审计。服务在门禁后**恰一次**
    调用 ``resolve_replay`` 做幂等预检：命中返回该请求此前已产生的既有终态结果
    （``replayed=True``，供服务直接投影返回），未命中返回 None；随后只在内容
    确有变化时**恰一次**调用 ``execute`` 提交完整请求。提交器抛出的稳定错误
    （冲突/幂等冲突等）原样透传，不在此包装或泄漏 repr。
    """

    def resolve_replay(
        self, probe: "HeroMutationReplayRequest",
    ) -> "HeroSubmitResult | None":
        """幂等预检：该请求此前是否已产生终态；命中返回既有结果，否则 None。"""

    def execute(self, request: "HeroMutationRequest") -> "HeroSubmitResult":
        """执行一次已校验的 ``HeroMutationRequest``；返回终态提交结果。"""


@runtime_checkable
class HeroMutationClock(Protocol):
    """显式时钟 Port（服务不读系统时钟/浏览器时间）。

    ``now()`` 必须返回 timezone-aware ``datetime``；返回非 datetime、naive 或
    抛错均 fail-closed（见 ``_clock_now``）。
    """

    def now(self) -> datetime:
        """返回当前 timezone-aware datetime。"""


@runtime_checkable
class HeroWriteGate(Protocol):
    """维护只读门禁等价 Port（真实对象 ``application.system.MaintenanceWriteGate``）。

    服务在任何读取/内容计算之前调用 ``require_write_allowed(context,
    HERO_MUTATION_OPERATION)``；维护只读模式下非 allowlist 操作抛稳定
    ``PermissionDeniedError``（内容 no-op 同样被拦截）。
    """

    def require_write_allowed(self, context: ExecutionContext,
                              operation: str) -> None:
        """判定当前持久运行模式是否允许该写操作；不允许抛稳定错误。"""


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise InvalidArgumentError(
            f"hero mutation service requires a {field} dependency",
            details={"field": field, "reason": _REASON_DEPENDENCY_INVALID},
        )


# ---------------------------------------------------------------------------
# 清洗助手（本地实现，避免引入 contracts._tokens 私有符号）
# ---------------------------------------------------------------------------


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason）。"""
    return InvalidArgumentError(message, details={"field": field,
                                                   "reason": reason})


def _invalid_state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（details 只含 field + reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _clean_identity(value: object, field: str) -> str:
    """身份/token 字段：非空、无控制字符（不 strip、不 normalize、不回显）。"""
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type",
                       f"{field} must be an identity token")
    if not value.strip():
        raise _invalid(field, "empty",
                       f"{field} must not be empty")
    if _CONTROL_RE.search(value) is not None:
        raise _invalid(field, "control_characters",
                       f"{field} must not contain control characters")
    return value


def _clean_operation_token(value: object) -> str:
    """operation token：必须严格等于冻结常数 ``HERO_MUTATION_OPERATION``。

    先做身份 token 清洗（非空/无控制字符），再与常数精确比较；任何其他合法
    形状的 token（如 ``media.detail.update``）同样拒绝（``operation_mismatch``），
    details 只含固定 field/reason，不回显输入正文。
    """
    token = _clean_identity(value, "operation")
    if token != HERO_MUTATION_OPERATION:
        raise _invalid("operation", _REASON_OPERATION_MISMATCH,
                       _MSG_OPERATION_MISMATCH)
    return token


def _clean_fingerprint(value: object) -> str:
    """规范请求指纹：严格小写 64 位十六进制（不回显输入正文）。"""
    if not isinstance(value, str) or _FINGERPRINT_RE.fullmatch(value) is None:
        raise _invalid("request_fingerprint", _REASON_FINGERPRINT_INVALID,
                       _MSG_FINGERPRINT_FORMAT)
    return value


def _clean_identity_set(value: object, field: str) -> frozenset[str]:
    """身份 token 集合：非字符串集合或含非法 token 一律稳定拒绝。"""
    if isinstance(value, (str, bytes)) \
            or not isinstance(value, (frozenset, set, list, tuple)):
        raise _invalid(field, "invalid_type",
                       f"{field} must be a non-string set of identity tokens")
    cleaned = frozenset(_clean_identity(item, field) for item in value)
    return cleaned


# ---------------------------------------------------------------------------
# 命令 / 请求 / 结果 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroMutationCommand:
    """一次 Hero 主图版本写命令（不可变；构造即校验，fail-closed）。

    公共身份：``action`` / ``context``（幂等键取自 ``context.idempotency_key``
    且必须非空）/ ``mutation_id`` / ``product_key`` / ``hero_version_id``
    （编辑/删除目标版本身份；CREATE_DRAFT/CLONE_DRAFT = 新建版本身份）。

    动作载荷（互斥；不属于该动作的字段出现即 ``InvalidArgumentError``）：

    - ``CREATE_DRAFT``：``version_name``（新 DRAFT 名称）。
    - ``CLONE_DRAFT``：``source_version_id``（来源 READY/ARCHIVED 版本）+ 新
      ``version_name``（与来源身份不同）。
    - ``RENAME_DRAFT``：``version_name``（新名称）。
    - ``SET_BINDING``：``binding``（已校验 ``HeroVersionBinding``）。
    - ``REMOVE_BINDING``：``variant_id``。
    - ``PROMOTE`` / ``ARCHIVE`` / ``DELETE_DRAFT``：无载荷。

    构造即执行全部形状/类型/身份校验；语义门禁（capability / 维护门禁 / 版本
    存在 / Product context / Blob / 内容 no-op）在服务流程内执行。本命令不含
    时间（created/updated 一律由注入时钟提供）、媒体 bytes、路径或 Repository。
    ``repr`` 恒为 ``<redacted>``。
    """

    action: HeroMutationAction
    context: ExecutionContext
    product_key: str
    hero_version_id: str
    mutation_id: str
    version_name: str | None = None
    source_version_id: str | None = None
    variant_id: str | None = None
    binding: HeroVersionBinding | None = None
    media_group_id: str | None = None
    group_sha256: str | None = None

    def __init__(
        self,
        *,
        action: object,
        context: object,
        product_key: object,
        hero_version_id: object,
        mutation_id: object,
        version_name: object = None,
        source_version_id: object = None,
        variant_id: object = None,
        binding: object = None,
        media_group_id: object = None,
        group_sha256: object = None,
    ) -> None:
        if isinstance(action, HeroMutationAction):
            parsed_action = action
        elif isinstance(action, str):
            try:
                parsed_action = HeroMutationAction(action)
            except ValueError:
                raise _invalid("action", _REASON_UNKNOWN_ACTION,
                               _MSG_ACTION_UNKNOWN) from None
        else:
            raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_TYPE)
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID,
                           _MSG_EXECUTION_CONTEXT_TYPE)
        if context.idempotency_key is None:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING,
                           _MSG_IDEMPOTENCY_MISSING)
        cleaned_product = _clean_identity(product_key, "product_key")
        cleaned_version = _clean_identity(hero_version_id, "hero_version_id")
        cleaned_mutation = _clean_identity(mutation_id, "mutation_id")

        cleaned_name: str | None = None
        cleaned_source: str | None = None
        cleaned_variant: str | None = None
        cleaned_binding: HeroVersionBinding | None = None

        payload: dict[str, object] = {
            "version_name": version_name,
            "source_version_id": source_version_id,
            "variant_id": variant_id,
            "binding": binding,
            "media_group_id": media_group_id,
            "group_sha256": group_sha256,
        }

        def _present(field_name: str) -> bool:
            return payload[field_name] is not None

        def _reject_extra(allowed: set[str]) -> None:
            for name, value in payload.items():
                if name not in allowed and value is not None:
                    raise _invalid(name, _REASON_EXTRA_FIELD, _MSG_EXTRA_FIELD)

        cleaned_group = None
        cleaned_group_sha = None
        if parsed_action in (HeroMutationAction.SET_GROUP_BINDING, HeroMutationAction.REMOVE_GROUP_BINDING):
            if parsed_action is HeroMutationAction.SET_GROUP_BINDING and group_sha256 is None:
                raise _invalid("group_sha256", "missing_required", "shared hero image is required")
            checked = HeroGroupBinding(media_group_id, group_sha256 if parsed_action is HeroMutationAction.SET_GROUP_BINDING else "0" * 64)
            cleaned_group = checked.media_group_id
            if parsed_action is HeroMutationAction.SET_GROUP_BINDING:
                cleaned_group_sha = checked.sha256
                _reject_extra({"media_group_id", "group_sha256"})
            else:
                _reject_extra({"media_group_id"})
        elif parsed_action is HeroMutationAction.CREATE_DRAFT:
            if not _present("version_name"):
                raise _invalid("version_name", _REASON_MISSING_FIELD,
                               _MSG_NAME_REQUIRED)
            cleaned_name = _require_name(version_name)
            _reject_extra({"version_name"})
        elif parsed_action is HeroMutationAction.CLONE_DRAFT:
            if not _present("version_name"):
                raise _invalid("version_name", _REASON_MISSING_FIELD,
                               _MSG_NAME_REQUIRED)
            if not _present("source_version_id"):
                raise _invalid("source_version_id", _REASON_MISSING_FIELD,
                               _MSG_SOURCE_REQUIRED)
            cleaned_name = _require_name(version_name)
            cleaned_source = _clean_identity(source_version_id,
                                             "source_version_id")
            if cleaned_source == cleaned_version:
                raise _invalid("source_version_id", _REASON_SAME_AS_SOURCE,
                               _MSG_SAME_AS_SOURCE)
            _reject_extra({"version_name", "source_version_id"})
        elif parsed_action is HeroMutationAction.RENAME_DRAFT:
            if not _present("version_name"):
                raise _invalid("version_name", _REASON_MISSING_FIELD,
                               _MSG_NAME_REQUIRED)
            cleaned_name = _require_name(version_name)
            _reject_extra({"version_name"})
        elif parsed_action is HeroMutationAction.SET_BINDING:
            if not _present("binding"):
                raise _invalid("binding", _REASON_MISSING_FIELD,
                               _MSG_BINDING_REQUIRED)
            if not isinstance(binding, HeroVersionBinding):
                raise _invalid("binding", "invalid_type", _MSG_BINDING_TYPE)
            cleaned_binding = binding
            _reject_extra({"binding"})
        elif parsed_action is HeroMutationAction.REMOVE_BINDING:
            if not _present("variant_id"):
                raise _invalid("variant_id", _REASON_MISSING_FIELD,
                               _MSG_VARIANT_REQUIRED)
            cleaned_variant = _clean_identity(variant_id, "variant_id")
            _reject_extra({"variant_id"})
        elif parsed_action in (HeroMutationAction.PROMOTE,
                               HeroMutationAction.ARCHIVE,
                               HeroMutationAction.DELETE_DRAFT):
            _reject_extra(set())
        else:  # pragma: no cover - 枚举已穷尽；防御分支
            raise _invalid("action", _REASON_UNKNOWN_ACTION,
                           _MSG_ACTION_UNKNOWN)

        object.__setattr__(self, "action", parsed_action)
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "product_key", cleaned_product)
        object.__setattr__(self, "hero_version_id", cleaned_version)
        object.__setattr__(self, "mutation_id", cleaned_mutation)
        object.__setattr__(self, "version_name", cleaned_name)
        object.__setattr__(self, "source_version_id", cleaned_source)
        object.__setattr__(self, "variant_id", cleaned_variant)
        object.__setattr__(self, "binding", cleaned_binding)
        object.__setattr__(self, "media_group_id", cleaned_group)
        object.__setattr__(self, "group_sha256", cleaned_group_sha)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _require_name(value: object) -> str:
    """版本名载荷：必须是字符串（内容规则由领域方法在调用时校验，不复制）。"""
    if not isinstance(value, str):
        raise _invalid("version_name", "invalid_type", _MSG_NAME_TYPE)
    return value


def _require_payload(value: object, field: str, reason: str,
                     message: str) -> object:
    """命令已按动作构造校验；防御分支保证 -O 下仍 fail-closed。"""
    if value is None:
        raise _invalid(field, reason, message)
    return value


def _require_name_value(command: HeroMutationCommand) -> str:
    """取已校验的 version_name（构造已保证；防御分支 fail-closed）。"""
    value = _require_payload(command.version_name, "version_name",
                             _REASON_MISSING_FIELD, _MSG_NAME_REQUIRED)
    return _require_name(value)


def _require_source_id(command: HeroMutationCommand) -> str:
    """取已校验的 source_version_id（CLONE 构造已保证；防御分支 fail-closed）。"""
    value = _require_payload(command.source_version_id, "source_version_id",
                             _REASON_MISSING_FIELD, _MSG_SOURCE_REQUIRED)
    return _clean_identity(value, "source_version_id")


def _require_binding(command: HeroMutationCommand) -> HeroVersionBinding:
    """取已校验的 binding（SET_BINDING 构造已保证；防御分支 fail-closed）。"""
    value = _require_payload(command.binding, "binding",
                             _REASON_MISSING_FIELD, _MSG_BINDING_REQUIRED)
    if not isinstance(value, HeroVersionBinding):
        raise _invalid("binding", "invalid_type", _MSG_BINDING_TYPE)
    return value


def _require_variant_id(command: HeroMutationCommand) -> str:
    """取已校验的 variant_id（REMOVE_BINDING 构造已保证；防御分支 fail-closed）。"""
    value = _require_payload(command.variant_id, "variant_id",
                             _REASON_MISSING_FIELD, _MSG_VARIANT_REQUIRED)
    return _clean_identity(value, "variant_id")


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroMutationRequest:
    """Hero 版本原子写入请求（不可变；构造即校验，fail-closed）。

    精确表达三种原子写入（与 Repository Port 对应）：

    - **create**（``CREATE_DRAFT`` / ``CLONE_DRAFT``）：``previous=None``，
      ``current`` 为新 DRAFT；``source_version_id`` 仅 ``CLONE_DRAFT`` 携带。
    - **save**（``RENAME_DRAFT``/``SET_BINDING``/``REMOVE_BINDING``/
      ``PROMOTE``/``ARCHIVE``）：``previous`` = CAS 前完整快照，``current`` =
      领域方法产出的新快照；两者 hero_version_id/product_key/创建审计一致，
      updated_at 单调不减。
    - **delete**（``DELETE_DRAFT``）：``previous`` = 待删 DRAFT 完整快照，
      ``current=None``。

    只携带纯领域值与身份 token；**不含** Product Revision、文件路径、bytes、
    Repository 实例或异常对象。``repr`` 恒为 ``<redacted>``。

    独立约束（构造即校验）：

    - ``context.idempotency_key`` 必须非空（幂等重放/journal 依据，提交器与
      Web 层共用同一键语义）；
    - ``operation`` 必须**严格等于** ``HERO_MUTATION_OPERATION``（不只校验
      token 形状）——任何其它合法 token 一律 ``InvalidArgumentError``
      （``operation_mismatch``，不回显输入正文）；
    - ``request_fingerprint`` 必填且严格为小写 64 位十六进制（shape 校验；
      语义一致性由服务保证——探测与请求必须携带同一已计算指纹，提交器不猜测、
      不从带时间快照反推）。
    """

    mutation_id: str
    operation: str
    action: HeroMutationAction
    context: ExecutionContext
    previous: HeroVersion | None
    current: HeroVersion | None
    source_version_id: str | None
    request_fingerprint: str

    def __init__(
        self,
        *,
        mutation_id: object,
        operation: object,
        action: object,
        context: object,
        previous: object,
        current: object,
        source_version_id: object = None,
        request_fingerprint: object,
    ) -> None:
        cleaned_mutation = _clean_identity(mutation_id, "mutation_id")
        cleaned_operation = _clean_operation_token(operation)
        if not isinstance(action, HeroMutationAction):
            raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_TYPE)
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID,
                           _MSG_EXECUTION_CONTEXT_TYPE)
        if context.idempotency_key is None:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING,
                           _MSG_IDEMPOTENCY_MISSING)
        cleaned_previous = _require_version(previous, "previous")
        cleaned_current = _require_version(current, "current")
        cleaned_source = (
            _clean_identity(source_version_id, "source_version_id")
            if source_version_id is not None else None
        )
        if action in (HeroMutationAction.CREATE_DRAFT,
                      HeroMutationAction.CLONE_DRAFT):
            _require_create_shape(action, cleaned_previous, cleaned_current,
                                  cleaned_source)
        elif action in (HeroMutationAction.RENAME_DRAFT,
                        HeroMutationAction.SET_BINDING,
                        HeroMutationAction.SET_GROUP_BINDING,
                        HeroMutationAction.REMOVE_GROUP_BINDING,
                        HeroMutationAction.REMOVE_BINDING,
                        HeroMutationAction.PROMOTE,
                        HeroMutationAction.ARCHIVE):
            _require_save_shape(action, cleaned_previous, cleaned_current,
                                cleaned_source)
        elif action is HeroMutationAction.DELETE_DRAFT:
            _require_delete_shape(action, cleaned_previous, cleaned_current,
                                  cleaned_source)
        else:  # pragma: no cover - 枚举已穷尽；防御分支
            raise _invalid("action", _REASON_UNKNOWN_ACTION,
                           _MSG_ACTION_UNKNOWN)
        object.__setattr__(self, "mutation_id", cleaned_mutation)
        object.__setattr__(self, "operation", cleaned_operation)
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "previous", cleaned_previous)
        object.__setattr__(self, "current", cleaned_current)
        object.__setattr__(self, "source_version_id", cleaned_source)
        object.__setattr__(self, "request_fingerprint",
                           _clean_fingerprint(request_fingerprint))

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _require_version(value: object, field: str) -> HeroVersion | None:
    """previous/current 必须是 HeroVersion 实例或 None（不回显输入正文）。"""
    if value is None:
        return None
    if not isinstance(value, HeroVersion):
        raise _invalid(field, "invalid_type",
                       f"{field} must be a HeroVersion value")
    return value


def _require_create_shape(
    action: HeroMutationAction,
    previous: HeroVersion | None,
    current: HeroVersion | None,
    source: str | None,
) -> None:
    """create 形状：previous=None、current 为 DRAFT；source 仅 CLONE 且不同。"""
    if previous is not None:
        raise _invalid("previous", _REASON_REQUEST_INVALID,
                       "a create request must not carry a previous snapshot")
    if current is None:
        raise _invalid("current", _REASON_MISSING_FIELD,
                       "a create request requires the new version")
    if current.status is not HeroVersionStatus.DRAFT:
        raise _invalid_state(
            "current", _REASON_CREATE_REQUIRES_DRAFT,
            "a created hero version must be a DRAFT")
    if action is HeroMutationAction.CLONE_DRAFT:
        if source is None:
            raise _invalid("source_version_id", _REASON_MISSING_FIELD,
                           _MSG_SOURCE_REQUIRED)
        if source == current.hero_version_id:
            raise _invalid("source_version_id", _REASON_SAME_AS_SOURCE,
                           _MSG_SAME_AS_SOURCE)
    elif source is not None:
        raise _invalid("source_version_id", _REASON_EXTRA_FIELD,
                       "source_version_id is only allowed for clone requests")


def _require_save_shape(
    action: HeroMutationAction,
    previous: HeroVersion | None,
    current: HeroVersion | None,
    source: str | None,
) -> None:
    """save 形状：previous/current 齐备、身份/创建审计一致、updated 单调。"""
    if previous is None or current is None:
        raise _invalid("previous", _REASON_MISSING_FIELD,
                       "a save request requires previous and current snapshots")
    if source is not None:
        raise _invalid("source_version_id", _REASON_EXTRA_FIELD,
                       "source_version_id is only allowed for clone requests")
    if previous.hero_version_id != current.hero_version_id:
        raise _invalid_state("hero_version_id", _REASON_REQUEST_INVALID,
                             "a save request must keep the hero version "
                             "identity unchanged")
    if previous.product_key != current.product_key:
        raise _invalid_state("product_key", _REASON_REQUEST_INVALID,
                             "a save request must keep the product unchanged")
    if previous.created_by != current.created_by \
            or previous.created_at != current.created_at:
        raise _invalid_state("current", _REASON_REQUEST_INVALID,
                             "a save request must keep the creation audit "
                             "unchanged")
    if current.updated_at is not None and previous.updated_at is not None \
            and current.updated_at < previous.updated_at:
        raise _invalid_state("current", _REASON_REQUEST_INVALID,
                             "a save request must not move the version "
                             "timeline backwards")


def _require_delete_shape(
    action: HeroMutationAction,
    previous: HeroVersion | None,
    current: HeroVersion | None,
    source: str | None,
) -> None:
    """delete 形状：previous = 待删 DRAFT 完整快照，current=None。"""
    if previous is None:
        raise _invalid("previous", _REASON_MISSING_FIELD,
                       "a delete request requires the draft snapshot")
    if current is not None:
        raise _invalid("current", _REASON_EXTRA_FIELD,
                       "a delete request must not carry a current snapshot")
    if source is not None:
        raise _invalid("source_version_id", _REASON_EXTRA_FIELD,
                       "source_version_id is only allowed for clone requests")
    if previous.status is not HeroVersionStatus.DRAFT:
        raise _invalid_state("previous", _REASON_DELETE_REQUIRES_DRAFT,
                             _MSG_DELETE_NOT_DRAFT)


# ---------------------------------------------------------------------------
# 规范请求指纹 / 幂等预检探测
# ---------------------------------------------------------------------------


def _derive_request_fingerprint(command: HeroMutationCommand) -> str:
    """从命令派生**规范请求指纹**（纯函数；稳定紧凑键排序 JSON + SHA-256）。

    只含用户动作语义（action / product_key / hero_version_id 与该动作允许的
    载荷）；**不含** request_id、actor、capabilities、idempotency key、
    mutation_id、系统时间、previous/current 快照或其它运行态。动作载荷：

    - ``version_name``：CREATE_DRAFT / CLONE_DRAFT / RENAME_DRAFT。
    - ``source_version_id``：仅 CLONE_DRAFT。
    - ``binding``（只取 ``variant_id`` + ``sha256``）：仅 SET_BINDING。
    - ``variant_id``：仅 REMOVE_BINDING。
    - PROMOTE / ARCHIVE / DELETE_DRAFT：无载荷。

    编码稳定：``json.dumps`` 键排序 + 紧凑分隔符 + ASCII 转义（非 ASCII 名以
    ``\\uXXXX`` 转义序列稳定编码），UTF-8 字节 SHA-256 小写 64 hex。任何输入
    在命令构造期已清洗/校验，本函数不抛错、不回显。
    """
    action = command.action
    semantic: dict[str, object] = {
        "action": action.value,
        "product_key": command.product_key,
        "hero_version_id": command.hero_version_id,
    }
    if action in (HeroMutationAction.CREATE_DRAFT,
                  HeroMutationAction.CLONE_DRAFT,
                  HeroMutationAction.RENAME_DRAFT):
        semantic["version_name"] = command.version_name
    if action is HeroMutationAction.CLONE_DRAFT:
        semantic["source_version_id"] = command.source_version_id
    elif action in (HeroMutationAction.SET_GROUP_BINDING, HeroMutationAction.REMOVE_GROUP_BINDING):
        semantic["media_group_id"] = command.media_group_id
        if action is HeroMutationAction.SET_GROUP_BINDING:
            semantic["sha256"] = command.group_sha256
    elif action is HeroMutationAction.SET_BINDING:
        bound = _require_binding(command)
        semantic["binding"] = {
            "variant_id": bound.variant_id,
            "sha256": bound.sha256,
        }
    elif action is HeroMutationAction.REMOVE_BINDING:
        semantic["variant_id"] = command.variant_id
    canonical = json.dumps(semantic, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroMutationReplayRequest:
    """Hero 版本**幂等预检**探测（最小；不可变；构造即校验，fail-closed）。

    由服务在每次 execute 的门禁后构造，恰一次交提交器 ``resolve_replay``，判定
    同一语义请求此前是否已产生终态。字段：``mutation_id`` / ``operation`` /
    ``action`` / ``context``（幂等键/actor 等身份取自其中，必须非空）/
    ``product_key`` / ``hero_version_id`` / ``request_fingerprint``。

    **不含**任何带时间快照（previous/current）、内容正文、SHA、版本名、绑定正文
    或其它运行态；指纹由服务从命令派生并传入，提交器不猜测、不从快照反推。
    ``repr`` 恒为 ``<redacted>``。
    """

    mutation_id: str
    operation: str
    action: HeroMutationAction
    context: ExecutionContext
    product_key: str
    hero_version_id: str
    request_fingerprint: str

    def __init__(
        self,
        *,
        mutation_id: object,
        operation: object,
        action: object,
        context: object,
        product_key: object,
        hero_version_id: object,
        request_fingerprint: object,
    ) -> None:
        cleaned_mutation = _clean_identity(mutation_id, "mutation_id")
        cleaned_operation = _clean_operation_token(operation)
        if not isinstance(action, HeroMutationAction):
            raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_TYPE)
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID,
                           _MSG_EXECUTION_CONTEXT_TYPE)
        if context.idempotency_key is None:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING,
                           _MSG_IDEMPOTENCY_MISSING)
        cleaned_product = _clean_identity(product_key, "product_key")
        cleaned_version = _clean_identity(hero_version_id, "hero_version_id")
        cleaned_fingerprint = _clean_fingerprint(request_fingerprint)
        object.__setattr__(self, "mutation_id", cleaned_mutation)
        object.__setattr__(self, "operation", cleaned_operation)
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "product_key", cleaned_product)
        object.__setattr__(self, "hero_version_id", cleaned_version)
        object.__setattr__(self, "request_fingerprint", cleaned_fingerprint)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _replay_probe(command: HeroMutationCommand,
                  request_fingerprint: str) -> HeroMutationReplayRequest:
    """构造与命令同一身份的预检探测（指纹为 execute 已计算值）。"""
    return HeroMutationReplayRequest(
        mutation_id=command.mutation_id,
        operation=HERO_MUTATION_OPERATION,
        action=command.action,
        context=command.context,
        product_key=command.product_key,
        hero_version_id=command.hero_version_id,
        request_fingerprint=request_fingerprint,
    )


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroSubmitResult:
    """Hero 原子提交的**终态**结果（不可变；构造即校验）。

    - ``mutation_id`` / ``product_key`` / ``hero_version_id``：提交身份
      （受影响的版本身份：create = 新 DRAFT；save/delete = 目标版本）。
    - ``status``：只允许终态（``completed`` / ``needs_review``）；
      ``pending`` 拒绝（终态结果契约）。
    - ``replayed``：是否幂等重放（相同请求此前已产生终态，本次未重复写入）。

    不含内容/SHA/绑定正文；``repr`` 恒为 ``<redacted>``。真实对象由未来
    Infrastructure 提交器构造返回；本模块导出供其 import。
    """

    mutation_id: str
    product_key: str
    hero_version_id: str
    status: MutationStatus
    replayed: bool

    def __init__(
        self,
        *,
        mutation_id: object,
        product_key: object,
        hero_version_id: object,
        status: object,
        replayed: object,
    ) -> None:
        cleaned_mutation = _clean_identity(mutation_id, "mutation_id")
        cleaned_product = _clean_identity(product_key, "product_key")
        cleaned_version = _clean_identity(hero_version_id, "hero_version_id")
        if not isinstance(status, MutationStatus):
            raise _invalid("status", "invalid_status",
                           "status must be a MutationStatus member")
        if status is MutationStatus.PENDING:
            raise _invalid_state("status", _REASON_REQUEST_INVALID,
                                 "a submit result must be terminal")
        if not isinstance(replayed, bool):
            raise _invalid("replayed", "invalid_type",
                           "replayed must be a boolean")
        object.__setattr__(self, "mutation_id", cleaned_mutation)
        object.__setattr__(self, "product_key", cleaned_product)
        object.__setattr__(self, "hero_version_id", cleaned_version)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "replayed", replayed)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class HeroMutationResult:
    """一次 Hero Mutation 的**终态**结果（不可变；构造即校验）。

    - 公共身份：``status`` / ``action`` / ``product_key`` /
      ``hero_version_id``。
    - ``NO_CHANGE``：不携带 mutation 身份（``mutation_id`` 为 None），
      ``replayed`` 为 False。
    - ``APPLIED`` / ``NEEDS_REVIEW``：携带 ``mutation_id``，``replayed`` 来自
      提交器（幂等重放标记）。

    结果只含安全身份/action/状态/``replayed``；不含 SHA、文件名、绑定正文、
    路径或 Repository。公开投影走 ``to_public()``；``repr`` 恒为
    ``<redacted>``。
    """

    status: HeroMutationApplyStatus
    action: HeroMutationAction
    product_key: str
    hero_version_id: str
    mutation_id: str | None = None
    replayed: bool = False

    def __init__(
        self,
        *,
        status: object,
        action: object,
        product_key: object,
        hero_version_id: object,
        mutation_id: object = None,
        replayed: object = False,
    ) -> None:
        if isinstance(status, HeroMutationApplyStatus):
            cleaned_status = status
        elif isinstance(status, str):
            try:
                cleaned_status = HeroMutationApplyStatus(status)
            except ValueError:
                raise _invalid("status", _REASON_REQUEST_INVALID,
                               "unknown hero mutation result status") from None
        else:
            raise _invalid("status", _REASON_REQUEST_INVALID,
                           "status must be a HeroMutationApplyStatus member")
        if not isinstance(action, HeroMutationAction):
            raise _invalid("action", _REASON_REQUEST_INVALID,
                           "action must be a HeroMutationAction member")
        if not isinstance(replayed, bool):
            raise _invalid("replayed", "invalid_type",
                           "replayed must be a boolean")
        cleaned_product = _clean_identity(product_key, "product_key")
        cleaned_version = _clean_identity(hero_version_id, "hero_version_id")
        if cleaned_status is HeroMutationApplyStatus.NO_CHANGE:
            if mutation_id is not None:
                raise _invalid("mutation_id", _REASON_REQUEST_INVALID,
                               "a no-change result must not carry mutation "
                               "identity")
            if replayed:
                raise _invalid("replayed", _REASON_REQUEST_INVALID,
                               "a no-change result is never a replay")
            cleaned_mutation_id: str | None = None
            cleaned_replayed = False
        else:
            if mutation_id is None:
                raise _invalid("mutation_id", _REASON_REQUEST_INVALID,
                               "an applied result must carry mutation "
                               "identity")
            cleaned_mutation_id = _clean_identity(mutation_id, "mutation_id")
            cleaned_replayed = replayed
        object.__setattr__(self, "status", cleaned_status)
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "product_key", cleaned_product)
        object.__setattr__(self, "hero_version_id", cleaned_version)
        object.__setattr__(self, "mutation_id", cleaned_mutation_id)
        object.__setattr__(self, "replayed", cleaned_replayed)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（全部字段为 JSON 安全标量）。

        只含状态、action、product_key、版本身份、mutation 身份与 replayed；
        **不含** SHA、文件名、绑定正文、路径或 Repository。
        """
        return {
            "status": self.status.value,
            "action": self.action.value,
            "product_key": self.product_key,
            "hero_version_id": self.hero_version_id,
            "mutation_id": self.mutation_id,
            "replayed": self.replayed,
        }


# ---------------------------------------------------------------------------
# 内容等价（纯内存；忽略时间/身份，只比较持久化内容）
# ---------------------------------------------------------------------------


def _same_version_content(left: HeroVersion, right: HeroVersion) -> bool:
    """两份快照的**内容**是否一致（no-op 判定）。

    比较 ``status`` / ``version_name`` / ``bindings``；忽略 created_by /
    created_at / updated_at（编辑尝试会把 updated_at 前移，但不构成内容变化）。
    ``bindings`` 已按 canonical（variant_id 升序）存储，tuple 直接可比较。
    """
    if left.status is not right.status:
        return False
    if left.version_name != right.version_name:
        return False
    return (left.bindings, left.group_bindings) == (right.bindings, right.group_bindings)


# ---------------------------------------------------------------------------
# HeroMutationService
# ---------------------------------------------------------------------------


class HeroMutationService:
    """Hero 主图版本写服务（固定流程见模块 docstring）。

    依赖全部为最小注入 Port：

    - ``versions``：``HeroVersionReader``（命令指定版本快照只读）。
    - ``product_contexts``：``HeroProductContextQuery``（当前商品活动上下文）。
    - ``media_blobs``：``MediaBlobRepository``（MediaBlob 存在性，只读 contains）。
    - ``submitter``：``HeroMutationSubmitter``（原子提交 Port，真实对象为后续
      Infrastructure 层实现）：门禁后恰一次 ``resolve_replay`` 幂等预检，未命中
      才在内容变化时恰一次 ``execute``。
    - ``maintenance_gate``：``HeroWriteGate``（维护只读门禁等价 Port）。
    - ``clock``：``HeroMutationClock``（created_at/updated_at/at 时间源）。

    本服务不导入任何基础设施实现，不读取环境变量/路径，不获取全局锁，不调用
    Repository 写方法，不生成 Product Revision；不复制 HeroVersion 状态机规则
    （全部由注入读取的版本经纯领域方法校验）。
    """

    __slots__ = (
        "_versions",
        "_product_contexts",
        "_media_blobs",
        "_submitter",
        "_maintenance_gate",
        "_clock",
    )

    def __init__(
        self,
        *,
        versions: HeroVersionReader,
        product_contexts: HeroProductContextQuery,
        media_blobs: MediaBlobRepository,
        submitter: HeroMutationSubmitter,
        maintenance_gate: HeroWriteGate,
        clock: HeroMutationClock,
    ) -> None:
        _require_dependency(versions, HeroVersionReader, "versions")
        _require_dependency(product_contexts, HeroProductContextQuery,
                            "product_contexts")
        _require_dependency(media_blobs, MediaBlobRepository, "media_blobs")
        _require_dependency(submitter, HeroMutationSubmitter, "submitter")
        _require_dependency(maintenance_gate, HeroWriteGate,
                            "maintenance_gate")
        _require_dependency(clock, HeroMutationClock, "clock")
        self._versions = versions
        self._product_contexts = product_contexts
        self._media_blobs = media_blobs
        self._submitter = submitter
        self._maintenance_gate = maintenance_gate
        self._clock = clock

    # ------------------------------------------------------------ execute

    def execute(self, command: HeroMutationCommand) -> HeroMutationResult:
        """执行一次 Hero 版本写命令（固定顺序见模块 docstring）。

        Capability 与维护写门禁在**任何读取前**判定（内容 no-op 也不例外）；门禁
        后从命令派生规范请求指纹并构造探测，经 ``submitter.resolve_replay``
        **恰一次**幂等预检：命中（既有终态）→ 核验后直接投影返回；未命中才按
        动作读取命令指定版本、经注入时钟与纯领域方法派生候选，SET/PROMOTE 读取
        Product context 与 MediaBlob 存在性；内容无变化返回 ``NO_CHANGE``
        （零 execute），否则构建携带同一指纹的 ``HeroMutationRequest`` 并**恰一次**
        提交，结果投影只含安全身份/action/状态/replayed。
        """
        if not isinstance(command, HeroMutationCommand):
            raise _invalid("command", _REASON_REQUEST_INVALID,
                           _MSG_REQUEST_TYPE)
        self._require_product_write(command.context)
        self._maintenance_gate.require_write_allowed(
            command.context, HERO_MUTATION_OPERATION)
        request_fingerprint = _derive_request_fingerprint(command)
        resolved = self._submitter.resolve_replay(
            _replay_probe(command, request_fingerprint))
        if resolved is not None:
            return self._project(command, resolved, replay=True)
        action = command.action
        if action is HeroMutationAction.CREATE_DRAFT:
            return self._execute_create_draft(command, request_fingerprint)
        if action is HeroMutationAction.CLONE_DRAFT:
            return self._execute_clone_draft(command, request_fingerprint)
        if action is HeroMutationAction.RENAME_DRAFT:
            return self._execute_rename(command, request_fingerprint)
        if action in (HeroMutationAction.SET_GROUP_BINDING, HeroMutationAction.REMOVE_GROUP_BINDING):
            return self._execute_group_binding(command, request_fingerprint)
        if action is HeroMutationAction.SET_BINDING:
            return self._execute_set_binding(command, request_fingerprint)
        if action is HeroMutationAction.REMOVE_BINDING:
            return self._execute_remove_binding(command, request_fingerprint)
        if action is HeroMutationAction.PROMOTE:
            return self._execute_promote(command, request_fingerprint)
        if action is HeroMutationAction.ARCHIVE:
            return self._execute_archive(command, request_fingerprint)
        if action is HeroMutationAction.DELETE_DRAFT:
            return self._execute_delete(command, request_fingerprint)
        raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)

    # ------------------------------------------------------------ 门禁

    @staticmethod
    def _require_product_write(context: ExecutionContext) -> None:
        """固定要求 Capability.PRODUCT_WRITE（V2 5.2 后端授权唯一判定基础）。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                _MSG_CAPABILITY,
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    # ------------------------------------------------------------ 时钟

    def _clock_now(self) -> datetime:
        """显式时钟读取：非 datetime / naive / 抛错一律 fail-closed。"""
        try:
            value = self._clock.now()
        except Exception as exc:
            raise ConfigurationError(
                "the hero mutation clock failed",
                details={"reason": _REASON_CLOCK_FAILURE},
            ) from exc
        if not isinstance(value, datetime):
            raise ConfigurationError(
                "the hero mutation clock must return a datetime",
                details={"reason": _REASON_CLOCK_INVALID_TYPE},
            )
        if value.tzinfo is None or value.utcoffset() is None:
            raise ConfigurationError(
                "the hero mutation clock must return a timezone-aware "
                "datetime",
                details={"reason": _REASON_CLOCK_NAIVE},
            )
        return value

    # ------------------------------------------------------------ 版本读取

    def _load_version(self, command: HeroMutationCommand,
                      hero_version_id: str) -> HeroVersion:
        """读取命令指定版本的完整快照（fail-closed 身份核验）。

        只读命令指定的 ``hero_version_id``（目标版本 / 克隆来源），**不读取**
        current/default；读取是 CAS 的 ``previous`` 输入，由提交器负责 CAS。
        注入 Port 自身的稳定错误原样传播（不包装、不泄漏 repr）。
        """
        loaded = self._versions.get(hero_version_id)
        if loaded is None:
            raise NotFoundError(
                _MSG_VERSION_MISSING,
                details={"field": "hero_version_id",
                         "reason": _REASON_VERSION_MISSING},
            )
        if not isinstance(loaded, HeroVersion):
            raise _invalid_state("hero_version_id", _REASON_READER_INVALID,
                                 _MSG_READER_TYPE)
        if loaded.hero_version_id != hero_version_id:
            raise _invalid_state("hero_version_id", _REASON_READER_INVALID,
                                 _MSG_READER_TYPE)
        if loaded.product_key != command.product_key:
            raise _invalid_state("product_key", _REASON_PRODUCT_KEY_MISMATCH,
                                 _MSG_PRODUCT_MISMATCH)
        return loaded

    # ------------------------------------------------------------ 提交与投影

    def _project(self, command: HeroMutationCommand,
                 submitted: HeroSubmitResult, *,
                 replay: bool) -> HeroMutationResult:
        """把提交器返回的终态结果投影为安全结果（fail-closed 核验）。

        核验返回类型、mutation/product/version 身份与终态；``replay=True``
        （resolve_replay 命中路径）额外要求 ``replayed=True`` —— 预检返回的必须
        是既有重放终态，不允许未标记重放的结果从预检路径漏出。
        """
        if not isinstance(submitted, HeroSubmitResult):
            raise _invalid_state("submitter", _REASON_SUBMITTER_INVALID,
                                 _MSG_SUBMITTER_TYPE)
        if submitted.mutation_id != command.mutation_id \
                or submitted.product_key != command.product_key \
                or submitted.hero_version_id != command.hero_version_id:
            raise _invalid_state("submitter", _REASON_SUBMITTER_INVALID,
                                 _MSG_SUBMITTER_IDENTITY)
        if submitted.status is MutationStatus.COMPLETED:
            status = HeroMutationApplyStatus.APPLIED
        elif submitted.status is MutationStatus.NEEDS_REVIEW:
            status = HeroMutationApplyStatus.NEEDS_REVIEW
        else:
            raise _invalid_state("submitter", _REASON_SUBMITTER_INVALID,
                                 _MSG_SUBMITTER_STATUS)
        if replay and not submitted.replayed:
            raise _invalid_state("submitter", _REASON_SUBMITTER_INVALID,
                                 _MSG_SUBMITTER_REPLAY)
        return HeroMutationResult(
            status=status,
            action=command.action,
            product_key=command.product_key,
            hero_version_id=command.hero_version_id,
            mutation_id=submitted.mutation_id,
            replayed=submitted.replayed,
        )

    def _submit(self, command: HeroMutationCommand,
                request: HeroMutationRequest) -> HeroMutationResult:
        """恰一次调用提交器并把终态结果投影为安全结果（身份核验 fail-closed）。"""
        submitted = self._submitter.execute(request)
        return self._project(command, submitted, replay=False)

    def _no_change(self, command: HeroMutationCommand) -> HeroMutationResult:
        """内容无变化：显式 NO_CHANGE（不调用提交器）。"""
        return HeroMutationResult(
            status=HeroMutationApplyStatus.NO_CHANGE,
            action=command.action,
            product_key=command.product_key,
            hero_version_id=command.hero_version_id,
        )

    # ------------------------------------------------------------ 各动作

    def _execute_create_draft(
        self, command: HeroMutationCommand, request_fingerprint: str,
    ) -> HeroMutationResult:
        """CREATE_DRAFT：以调用方给定 ID/名称生成空 DRAFT（时间来自注入时钟）。"""
        now = self._clock_now()
        version = HeroVersion(
            hero_version_id=command.hero_version_id,
            product_key=command.product_key,
            version_name=_require_name_value(command),
            created_by=command.context.actor,
            created_at=now,
            status=HeroVersionStatus.DRAFT,
            bindings=(),
        )
        request = HeroMutationRequest(
            mutation_id=command.mutation_id,
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.CREATE_DRAFT,
            context=command.context,
            previous=None,
            current=version,
            source_version_id=None,
            request_fingerprint=request_fingerprint,
        )
        return self._submit(command, request)

    def _execute_clone_draft(
        self, command: HeroMutationCommand, request_fingerprint: str,
    ) -> HeroMutationResult:
        """CLONE_DRAFT：读取来源 READY/ARCHIVED 快照并克隆为新 DRAFT。

        状态合法性（只克隆 READY/ARCHIVED）由领域 ``HeroVersion.clone`` 校验，
        服务不复制该规则；来源缺失/错商品在读取时 fail-closed。
        """
        source_version_id = _require_source_id(command)
        source = self._load_version(command, source_version_id)
        now = self._clock_now()
        cloned = source.clone(
            new_hero_version_id=command.hero_version_id,
            new_version_name=_require_name_value(command),
            new_created_by=command.context.actor,
            new_created_at=now,
        )
        request = HeroMutationRequest(
            mutation_id=command.mutation_id,
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.CLONE_DRAFT,
            context=command.context,
            previous=None,
            current=cloned,
            source_version_id=source_version_id,
            request_fingerprint=request_fingerprint,
        )
        return self._submit(command, request)

    def _execute_rename(
        self, command: HeroMutationCommand, request_fingerprint: str,
    ) -> HeroMutationResult:
        """RENAME_DRAFT：读目标快照 → 领域改名 → no-op 判定 → save 提交。"""
        target = self._load_version(command, command.hero_version_id)
        now = self._clock_now()
        renamed = target.rename(_require_name_value(command), at=now)
        if _same_version_content(target, renamed):
            return self._no_change(command)
        return self._submit(command, self._save_request(command, target,
                                                        renamed,
                                                        request_fingerprint))

    def _execute_group_binding(self, command: HeroMutationCommand, request_fingerprint: str) -> HeroMutationResult:
        target = self._load_version(command, command.hero_version_id)
        context = self._require_product_context(command)
        members = frozenset(v for v in context.active_variant_ids if context.variant_groups.get(v) == command.media_group_id)
        if not members:
            raise NotFoundError("unknown active media group", details={"reason": "unknown_media_group"})
        if command.group_sha256 is not None and not self._media_blobs.contains(command.group_sha256):
            raise NotFoundError(_MSG_BLOB_MISSING, details={"reason": _REASON_MEDIA_BLOB_MISSING})
        bound = target.set_group_binding(command.media_group_id, command.group_sha256, members, at=self._clock_now())
        if _same_version_content(target, bound):
            return self._no_change(command)
        return self._submit(command, self._save_request(command, target, bound, request_fingerprint))

    def _execute_set_binding(
        self, command: HeroMutationCommand, request_fingerprint: str,
    ) -> HeroMutationResult:
        """SET_BINDING：读目标 → 领域绑定 → **Product context/Blob 核验** →
        内容 no-op 判定 → save 提交。

        Product context（商品存在、版本属于该商品、variant 已知且当前有效
        活动）与 MediaBlob 存在性在**任何内容 no-op 判定之前**执行：即使候选
        与现有绑定内容相同（同 SHA），也必须先通过这些核验，否则 fail-closed；
        全部通过且内容确实未变化才返回 ``NO_CHANGE``（零提交）。
        """
        target = self._load_version(command, command.hero_version_id)
        now = self._clock_now()
        binding = _require_binding(command)
        bound = target.set_binding(binding, at=now)
        context = self._require_product_context(command)
        if context.variant_groups.get(binding.variant_id) in {item.media_group_id for item in target.group_bindings}:
            raise _invalid_state("binding", "shared_media_required", "edit the shared colour image")
        if not context.is_known(binding.variant_id):
            raise NotFoundError(
                _MSG_UNKNOWN_VARIANT,
                details={"field": "binding",
                         "reason": _REASON_UNKNOWN_VARIANT},
            )
        if not context.is_active(binding.variant_id):
            raise _invalid_state("binding", _REASON_VARIANT_INACTIVE,
                                 _MSG_VARIANT_INACTIVE)
        if not self._media_blobs.contains(binding.sha256):
            raise NotFoundError(
                _MSG_BLOB_MISSING,
                details={"reason": _REASON_MEDIA_BLOB_MISSING},
            )
        if _same_version_content(target, bound):
            return self._no_change(command)
        return self._submit(command, self._save_request(command, target,
                                                        bound,
                                                        request_fingerprint))

    def _execute_remove_binding(
        self, command: HeroMutationCommand, request_fingerprint: str,
    ) -> HeroMutationResult:
        """REMOVE_BINDING：读目标 → 领域解绑 → no-op 判定 → save 提交。

        移除未绑定的 variant 由领域返回自身（内容不变）→ ``NO_CHANGE``。
        """
        target = self._load_version(command, command.hero_version_id)
        now = self._clock_now()
        if target.group_bindings:
            context = self._require_product_context(command)
            if context.variant_groups.get(command.variant_id) in {item.media_group_id for item in target.group_bindings}:
                raise _invalid_state("binding", "shared_media_required", "edit the shared colour image")
        unbound = target.remove_binding(_require_variant_id(command), at=now)
        if _same_version_content(target, unbound):
            return self._no_change(command)
        return self._submit(command, self._save_request(command, target,
                                                        unbound,
                                                        request_fingerprint))

    def _execute_promote(
        self, command: HeroMutationCommand, request_fingerprint: str,
    ) -> HeroMutationResult:
        """PROMOTE：读目标 → Product context（完整活动 variant 集合）→ 领域
        promote（DRAFT/覆盖校验全部由领域负责）→ save 提交。"""
        target = self._load_version(command, command.hero_version_id)
        context = self._require_product_context(command)
        now = self._clock_now()
        active_ids = tuple(sorted(context.active_variant_ids))
        resolved = replace(target, bindings=target.resolved_bindings(context.variant_groups))
        promoted = resolved.promote(active_variant_ids=active_ids, at=now)
        promoted = replace(promoted, bindings=target.bindings)
        return self._submit(command, self._save_request(command, target,
                                                        promoted,
                                                        request_fingerprint))

    def _execute_archive(
        self, command: HeroMutationCommand, request_fingerprint: str,
    ) -> HeroMutationResult:
        """ARCHIVE：读目标 → 领域 archive（只 READY 可归档）→ save 提交。

        归档是整理状态：不删除绑定、不隐式下架渠道、不删除 Blob。
        """
        target = self._load_version(command, command.hero_version_id)
        now = self._clock_now()
        archived = target.archive(at=now)
        return self._submit(command, self._save_request(command, target,
                                                        archived,
                                                        request_fingerprint))

    def _execute_delete(
        self, command: HeroMutationCommand, request_fingerprint: str,
    ) -> HeroMutationResult:
        """DELETE_DRAFT：读目标 DRAFT 快照 → delete 原子写入（CAS 删除）。

        只删除 DRAFT（Repository Port ``delete_draft`` 语义）；删除不隐式下架
        渠道、不删除 Blob。非 DRAFT 目标由请求形状校验 fail-closed。
        """
        target = self._load_version(command, command.hero_version_id)
        request = HeroMutationRequest(
            mutation_id=command.mutation_id,
            operation=HERO_MUTATION_OPERATION,
            action=HeroMutationAction.DELETE_DRAFT,
            context=command.context,
            previous=target,
            current=None,
            source_version_id=None,
            request_fingerprint=request_fingerprint,
        )
        return self._submit(command, request)

    # ------------------------------------------------------------ 助手

    def _save_request(
        self,
        command: HeroMutationCommand,
        previous: HeroVersion,
        current: HeroVersion,
        request_fingerprint: str,
    ) -> HeroMutationRequest:
        """构造 save 形状的原子写入请求（previous/current 为 CAS 输入）。"""
        return HeroMutationRequest(
            mutation_id=command.mutation_id,
            operation=HERO_MUTATION_OPERATION,
            action=command.action,
            context=command.context,
            previous=previous,
            current=current,
            source_version_id=None,
            request_fingerprint=request_fingerprint,
        )

    def _require_product_context(
        self, command: HeroMutationCommand,
    ) -> HeroProductContext:
        """读取并核验当前商品活动上下文（None = 商品缺失；身份违约 fail-closed）。"""
        result = self._product_contexts.get_context(command.product_key)
        if result is None:
            raise NotFoundError(
                _MSG_PRODUCT_MISSING,
                details={"field": "product_key",
                         "reason": _REASON_PRODUCT_MISSING},
            )
        if not isinstance(result, HeroProductContext):
            raise _invalid_state("product_contexts", _REASON_CONTEXT_INVALID,
                                 _MSG_CONTEXT_TYPE)
        if result.product_key != command.product_key:
            raise _invalid_state("product_key", _REASON_CONTEXT_INVALID,
                                 _MSG_CONTEXT_PRODUCT_MISMATCH)
        return result


__all__ = [
    "HERO_MUTATION_OPERATION",
    "HeroMutationAction",
    "HeroMutationApplyStatus",
    "HeroMutationCommand",
    "HeroMutationRequest",
    "HeroMutationReplayRequest",
    "HeroSubmitResult",
    "HeroMutationResult",
    "HeroMutationService",
    "HeroVersionReader",
    "HeroProductContext",
    "HeroProductContextQuery",
    "HeroMutationClock",
    "HeroMutationSubmitter",
    "HeroWriteGate",
]
