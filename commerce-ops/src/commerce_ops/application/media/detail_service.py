"""``commerce_ops.application.media.detail_service``：Variant 详情图写服务（S4-02A）。

本模块把 S4-01A（``product-core`` ``core.v2.media``）冻结的**纯领域有序详情图
操作**安全接入既有 Product Revision Mutation 栈（``MutationExecutor`` +
``MutationRequest``），为后续 Web/CLI 冻结唯一可消费的命令、结果与最小注入 Port。
本服务**不复制、不重写**领域操作、Revision codec 或执行器逻辑：

- 领域操作一律委托 ``core.v2.media`` 公开函数（按 ``variant_id`` 整体有序设置、
  按索引替换、``from_index``/``to_index`` 移动、把同一列表显式应用到全部活动
  Variant）；领域 ``DomainError`` 转换为 ``application.contracts`` 稳定错误码。
- 内容编码/解码与 Revision 持久化由注入 Port 承担（组合根注入
  ``ProductCoreRevisionAdapter`` / ``MutationExecutor`` 等结构 conform 对象）；
  本服务**不导入** adapters / infrastructure / web / SQLite / Files / 锁 / 路径 /
  环境变量，**不自行获取全局锁**、不写 Repository、不读时钟。
- 维护只读门禁由**服务自身显式调用**（任何内容计算/读取之前）：内容 no-op 请求
  同样要求 ``Capability.PRODUCT_WRITE`` 且过维护写门禁，Viewer 或
  ``MAINTENANCE_READ_ONLY`` 不得绕过；实际变化提交时 ``MutationExecutor`` 会在
  锁内再次执行同一门禁与线性 Revision CAS（乐观并发），本服务不重复该锁内流程。

命令与结果（冻结）：

- ``DetailMediaCommand``：不可变严格校验输入。动作枚举 ``DetailMediaAction`` 固定
  四值：``SET_ORDERED``（按 ``variant_id`` + ``media_refs`` 整体有序设置）、
  ``REPLACE_AT``（``variant_id`` + ``index`` + 单个 ``media_ref`` 替换）、
  ``MOVE``（``variant_id`` + ``from_index``/``to_index`` 重排）、
  ``APPLY_SOURCE_TO_ALL``（只接受 ``source_variant_id``，有序列表**从源 Revision
  Product 读取**，浏览器无需提交任意媒体列表）。动作字段互斥：不属于该动作的载荷
  字段出现即 fail-closed，未知/多余形状拒绝；``media_refs``/``media_ref`` 只接受
  已校验 ``core.v2 MediaRef``。
- 命令显式携带 ``ExecutionContext``、``product_key``、``source_revision_id``、
  ``source_revision_number``（>=1）、``mutation_id``、``new_revision_id``
  （与 source 不同）与可选 ``change_reason``；幂等键只取自
  ``context.idempotency_key`` 且必须非空。
- ``DetailMediaResult`` / ``DetailMediaResultStatus``：终态结果
  （``NO_CHANGE`` / ``APPLIED`` / ``NEEDS_REVIEW``）只含动作、product_key、
  source/new revision 身份、status、replayed 与 lock_wait_seconds 等安全运行
  信息；**不含**媒体 SHA、文件名、Product 正文、路径或 Repository。

固定执行顺序（``DetailMediaService.execute``，不可调换）：

1. **锁外输入/Capability/维护门禁**：命令类型与形状（构造已校验）→
   ``Capability.PRODUCT_WRITE`` → 注入维护门禁 ``require_write_allowed``。任一
   失败在任何 Product/Blob/快照 IO 之前抛出（内容 no-op 也不例外）。
2. **只读 source Revision**：经注入 ``DetailProductLoader`` 读取命令指定的
   ``(product_key, source_revision_id)`` 的严格 ``core.v2 Product``；缺失 →
   ``NotFoundError``。**本服务不读取 latest**：相同已完成请求的重放必须仍能重建
   同一 ``MutationRequest`` 交由 ``MutationExecutor`` 返回 replayed，不得因 latest
   已前移而提前拒绝。
3. 调用 ``core.v2.media`` 纯操作得到新 Product；领域 ``DomainError`` 转换稳定错误
   （保留安全 field/reason，不回显动态值）。
4. 校验结果 ``product_key`` 不漂移，并确认结果中全部 ``MediaRef`` SHA 在注入
   ``MediaBlobRepository`` 已存在（缺失 → ``NotFoundError``，不生成任何写入）。
5. 内容无变化（结果 Product canonical JSON 与 source 相同）→ 返回显式
   ``NO_CHANGE`` 结果，**不**调用 snapshot factory / Mutation submitter，不生成
   Revision / journal / audit。
6. 经注入 ``DetailSnapshotFactory`` 以 ``new_revision_id`` 构造新快照；校验快照
   身份（product_key / revision_id）与命令一致（依赖违约 fail-closed）。
7. 构造 ``revision_number = source_revision_number + 1``、
   ``parent_revision_id = source_revision_id`` 的 ``MutationRequest``；**恰一次**
   调用注入 ``DetailMutationSubmitter``（真实对象为 ``MutationExecutor``）；
   提交方返回的终态 ``MutationResult`` 直接投影为 ``DetailMediaResult``，其稳定
   错误原样透传（不包装、不捕获异常 repr）。

安全与脱敏（与 ``application.contracts`` 错误模型一致）：

- 动态值（ID / SHA / 文件名 / product_key / variant_id / 时间 / 数值）永不进入
  ``repr`` 或公开错误；``repr`` 恒为 ``<redacted>``；错误 message 为静态文本，
  details 只含固定 ``field`` + ``reason``。
- 结果只经 ``to_public()`` 公开安全运行信息；不序列化 Product 正文/媒体引用。

依赖纪律：本模块只用 Python 标准库 + ``product-core core.v2`` 公共 API +
``application.contracts`` / ``application.mutation.contracts``；**不导入**
adapters / infrastructure / web / cli / worker / 路径 / 环境变量 / 时钟 / 锁。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Protocol, runtime_checkable

from core.v2 import (
    MediaRef,
    Product,
    media as core_media,
    product_to_json,
)
from core.v2 import errors as core_errors

from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MediaBlobRepository,
    MutationStatus,
    NotFoundError,
    PermissionDeniedError,
    RevisionSnapshot,
    ValidationFailedError,
)
from commerce_ops.application.contracts._tokens import (
    clean_free_text,
    clean_required_token,
)
from commerce_ops.application.mutation.contracts import (
    MutationRequest,
    MutationResult,
)

__all__ = [
    "DETAIL_MEDIA_OPERATION",
    "DetailMediaAction",
    "DetailMediaApplyStatus",
    "DetailMediaCommand",
    "DetailMediaResult",
    "DetailMediaService",
    "DetailProductLoader",
    "DetailSnapshotFactory",
    "DetailMutationSubmitter",
    "DetailWriteGate",
]


# ---------------------------------------------------------------------------
# 冻结常量 / 稳定 reason（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 详情图媒体写 Mutation 的固定 operation token（journal/intent/门禁共用）。
DETAIL_MEDIA_OPERATION: Final[str] = "media.detail.update"

#: 命令类型/形状非法（含未知动作、动作字段互斥违约、缺必填载荷字段）。
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
#: 动作枚举未知。
_REASON_UNKNOWN_ACTION: Final[str] = "unknown_action"
#: 载荷字段缺失（该动作要求但未提供）。
_REASON_MISSING_FIELD: Final[str] = "missing_field"
#: 不属于该动作的额外字段出现（互斥违约）。
_REASON_EXTRA_FIELD: Final[str] = "extra_field"
#: 幂等键缺失（任何 IO 前拒绝）。
_REASON_IDEMPOTENCY_KEY_MISSING: Final[str] = "idempotency_key_missing"
#: 缺少 product.write 能力（与 executor 门禁同一 reason）。
_REASON_PRODUCT_WRITE_REQUIRED: Final[str] = "product_write_required"
#: new_revision_id 与 source_revision_id 相同（自引用形状非法）。
_REASON_SAME_AS_SOURCE: Final[str] = "same_as_source"
#: 指定的 source Revision 不存在。
_REASON_SOURCE_REVISION_MISSING: Final[str] = "source_revision_missing"
#: loader 返回的 Product 身份/类型违约。
_REASON_LOADER_INVALID: Final[str] = "loader_invalid"
#: loader 返回的 Product.product_key 与命令不符。
_REASON_PRODUCT_KEY_MISMATCH: Final[str] = "product_key_mismatch"
#: 纯操作结果 Product.product_key 与命令漂移。
_REASON_PRODUCT_KEY_DRIFT: Final[str] = "product_key_drift"
#: 结果引用媒体 Blob 缺失。
_REASON_MEDIA_BLOB_MISSING: Final[str] = "media_blob_missing"
#: snapshot factory 返回类型/身份违约。
_REASON_SNAPSHOT_INVALID: Final[str] = "snapshot_invalid"
#: submitter 返回类型/身份违约。
_REASON_SUBMITTER_INVALID: Final[str] = "submitter_invalid"
#: 构造期依赖注入不满足合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: core.v2 DomainError 的 code 不在冻结映射内（防御分支）。
_REASON_DOMAIN_ERROR_UNMAPPED: Final[str] = "domain_error_unmapped"

#: APPLY_SOURCE_TO_ALL 读取的 source variant 不存在（与 core.v2.media 同款
#: frozen reason，直接复用常量避免词表漂移）。
REASON_UNKNOWN_VARIANT: Final[str] = core_media.REASON_UNKNOWN_VARIANT

#: 固定公开 message（不含任何用户输入/内容；保持稳定便于消费方匹配）。
_MSG_REQUEST_TYPE: Final[str] = "command must be a DetailMediaCommand"
_MSG_ACTION_TYPE: Final[str] = "action must be a DetailMediaAction member"
_MSG_ACTION_UNKNOWN: Final[str] = "unknown detail media action"
_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_IDEMPOTENCY_MISSING: Final[str] = \
    "an idempotency key is required for a detail media mutation"
_MSG_SAME_AS_SOURCE: Final[str] = \
    "new_revision_id must differ from source_revision_id"
_MSG_NUMBER_TYPE: Final[str] = "source_revision_number must be an integer"
_MSG_NUMBER_RANGE: Final[str] = "source_revision_number must be >= 1"
_MSG_MEDIA_REFS_REQUIRED: Final[str] = \
    "media_refs are required for set_ordered (an explicit empty tuple clears)"
_MSG_MEDIA_REFS_TYPE: Final[str] = \
    "media_refs must be an iterable of MediaRef objects"
_MSG_MEDIA_REF_TYPE: Final[str] = "media_ref must be a MediaRef object"
_MSG_INDEX_TYPE: Final[str] = "index must be a non-negative integer"
_MSG_INDEX_MISSING: Final[str] = \
    "an index is required for replace_at"
_MSG_FROM_INDEX_MISSING: Final[str] = \
    "from_index is required for move"
_MSG_TO_INDEX_MISSING: Final[str] = \
    "to_index is required for move"
_MSG_EXTRA_FIELD: Final[str] = \
    "the payload field is not allowed for this detail media action"
_MSG_CAPABILITY: Final[str] = "actor lacks the product.write capability"
_MSG_SOURCE_MISSING: Final[str] = \
    "the source revision was not found for the requested product"
_MSG_LOADER_TYPE: Final[str] = "the product loader returned an invalid value"
_MSG_KEY_MISMATCH: Final[str] = \
    "the loaded product does not match the requested product"
_MSG_KEY_DRIFT: Final[str] = \
    "the detail media operation drifted the product key"
_MSG_BLOB_MISSING: Final[str] = \
    "a referenced detail media blob is missing"
_MSG_UNKNOWN_SOURCE_VARIANT: Final[str] = "unknown source variant id"
_MSG_SNAPSHOT_TYPE: Final[str] = \
    "the snapshot factory returned an invalid value"
_MSG_SNAPSHOT_IDENTITY: Final[str] = \
    "the snapshot identity does not match the command"
_MSG_SUBMITTER_TYPE: Final[str] = \
    "the mutation submitter returned an invalid value"
_MSG_SUBMITTER_IDENTITY: Final[str] = \
    "the submitted mutation result identity does not match the command"
_MSG_SUBMITTER_STATUS: Final[str] = \
    "the mutation submitter returned an unsupported terminal status"


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _clean_non_negative_index(value: object, *, field: str) -> int:
    """必填非负 int 索引；拒绝 bool/非 int/负数，不回显输入。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, "invalid_type", _MSG_INDEX_TYPE)
    if value < 0:
        raise _invalid(field, "out_of_range", _MSG_INDEX_TYPE)
    return value


# ---------------------------------------------------------------------------
# 动作 / 结果状态枚举
# ---------------------------------------------------------------------------


class DetailMediaAction(StrEnum):
    """详情图写动作固定枚举（S4-02A 冻结；新增须 Codex 审核）。

    - ``SET_ORDERED``：按 ``variant_id`` 整体有序设置详情图列表（可显式清空）。
    - ``REPLACE_AT``：按 ``index`` 用单个 ``media_ref`` 替换。
    - ``MOVE``：按 ``from_index``/``to_index`` 重排。
    - ``APPLY_SOURCE_TO_ALL``：只给 ``source_variant_id``，把源 Revision 中该
      Variant 的有序列表显式应用到全部活动 Variant（不提交任意媒体列表）。
    """

    SET_ORDERED = "set_ordered"
    SET_SHARED_ORDERED = "set_shared_ordered"
    REPLACE_AT = "replace_at"
    MOVE = "move"
    APPLY_SOURCE_TO_ALL = "apply_source_to_all"


class DetailMediaApplyStatus(StrEnum):
    """一次 ``DetailMediaService.execute`` 的**终态**结果状态。

    - ``NO_CHANGE``：内容无变化；未生成 Revision / journal / audit，未调用
      snapshot factory 与 Mutation submitter。
    - ``APPLIED``：内容变化已提交（新 Revision 已生成；可能为幂等重放）。
    - ``NEEDS_REVIEW``：提交落入需要人工注意的终态（journal needs_review）。
    """

    NO_CHANGE = "no_change"
    APPLIED = "applied"
    NEEDS_REVIEW = "needs_review"


# ---------------------------------------------------------------------------
# 最小注入 Port（runtime_checkable；组合根注入结构 conform 的真实对象）
# ---------------------------------------------------------------------------


@runtime_checkable
class DetailProductLoader(Protocol):
    """source Revision → 严格 ``core.v2 Product`` 的只读 loader Port。

    方法签名与 ``ProductCoreRevisionAdapter.get`` 对齐，组合根可直接注入适配器
    （先经 ``RevisionSnapshotRepository`` 读取快照，再由 product-core decoder
    严格 decode；损坏 fail-closed）。本服务只读取命令指定的 source Revision，
    **不读取 latest**。
    """

    def get(self, product_key: str, revision_id: str) -> Product | None:
        """读取指定 Revision 的严格 Product；不存在返回 None。"""


@runtime_checkable
class DetailSnapshotFactory(Protocol):
    """``core.v2 Product`` → 新 ``RevisionSnapshot`` 的工厂 Port。

    方法签名与 ``ProductCoreRevisionAdapter.make_snapshot(product,
    revision_id)`` 对齐（canonical product.json / media-manifest 由 product-core
    codec 派生，哈希由内容计算）。``product_key`` 必须来自 Product；``revision_id``
    由调用方显式提供。
    """

    def make_snapshot(self, product: Product, revision_id: str) -> RevisionSnapshot:
        """构造携带给定 ``revision_id`` 的完整 Revision 快照。"""


@runtime_checkable
class DetailMutationSubmitter(Protocol):
    """Mutation 提交器最小消费面（真实对象为 ``MutationExecutor.execute``）。

    服务不复制执行器内核：锁、锁内 Capability/门禁、幂等重放、线性 Revision CAS、
    Files 两阶段与 UoW 全部由提交器承担；服务只负责在内容确实变化时**恰一次**
    调用并投影其终态结果。提交器抛出的稳定错误原样透传。
    """

    def execute(self, request: MutationRequest) -> MutationResult:
        """执行一次已校验的 ``MutationRequest``；返回终态 ``MutationResult``。"""


@runtime_checkable
class DetailWriteGate(Protocol):
    """维护只读门禁的等价 Port（真实对象 ``MaintenanceWriteGate``）。

    服务在**任何内容读取/计算之前**实时调用 ``require_write_allowed``；维护只读
    模式下非 allowlist 操作抛稳定 ``PermissionDeniedError``（no-op 请求同样被
    拦截）。提交器（executor）会在锁内再次执行同一门禁。
    """

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        """判定当前持久运行模式是否允许该写操作；不允许抛稳定错误。"""


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise InvalidArgumentError(
            f"detail media service requires a {field} dependency",
            details={"field": field, "reason": _REASON_DEPENDENCY_INVALID},
        )


# ---------------------------------------------------------------------------
# 命令 / 结果 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False, repr=False)
class DetailMediaCommand:
    """一次详情图写命令（不可变；构造即校验，fail-closed）。

    公共身份：``action`` / ``context``（幂等键取自 ``context.idempotency_key``
    且必须非空）/ ``product_key`` / ``source_revision_id`` /
    ``source_revision_number``（>= 1）/ ``mutation_id`` / ``new_revision_id``
    （必须与 source 不同）；``change_reason`` 可选。

    动作载荷（互斥；不属于该动作的字段出现即 ``InvalidArgumentError``）：

    - ``SET_ORDERED``：``variant_id`` + ``media_refs``（显式有序序列；空元组 =
      清空；只接受 ``core.v2 MediaRef``，顺序与重复项逐字保留）。
    - ``REPLACE_AT``：``variant_id`` + ``index``（非负 int）+ ``media_ref``。
    - ``MOVE``：``variant_id`` + ``from_index``/``to_index``（非负 int）。
    - ``APPLY_SOURCE_TO_ALL``：只接受 ``source_variant_id``；媒体列表在服务内从
      source Revision Product 读取。

    构造即执行全部形状/类型/身份校验；语义门禁（capability / 门禁 / Revision
    存在 / 媒体 Blob 存在 / 内容是否变化）在服务流程内执行。本命令不包含媒体
    bytes、路径、Revision 正文或 Repository。``repr`` 恒为 ``<redacted>``。
    """

    action: DetailMediaAction
    context: ExecutionContext
    product_key: str
    source_revision_id: str
    source_revision_number: int
    mutation_id: str
    new_revision_id: str
    media_group_id: str | None = None
    variant_id: str | None = None
    source_variant_id: str | None = None
    media_refs: tuple[MediaRef, ...] = ()
    media_ref: MediaRef | None = None
    index: int | None = None
    from_index: int | None = None
    to_index: int | None = None
    change_reason: str | None = None

    def __init__(
        self,
        *,
        action: object,
        context: object,
        product_key: object,
        source_revision_id: object,
        source_revision_number: object,
        mutation_id: object,
        new_revision_id: object,
        media_group_id: object = None,
        variant_id: object = None,
        source_variant_id: object = None,
        media_refs: object = None,
        media_ref: object = None,
        index: object = None,
        from_index: object = None,
        to_index: object = None,
        change_reason: object = None,
    ) -> None:
        # -- 身份与类型 ------------------------------------------------------
        if isinstance(action, DetailMediaAction):
            parsed_action = action
        elif isinstance(action, str):
            try:
                parsed_action = DetailMediaAction(action)
            except ValueError:
                raise _invalid("action", _REASON_UNKNOWN_ACTION,
                               _MSG_ACTION_UNKNOWN) from None
        else:
            raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_TYPE)
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if context.idempotency_key is None:
            raise _invalid("idempotency_key", _REASON_IDEMPOTENCY_KEY_MISSING,
                           _MSG_IDEMPOTENCY_MISSING)
        cleaned_product_key = clean_required_token(product_key, field="product_key")
        cleaned_source_revision = clean_required_token(
            source_revision_id, field="source_revision_id")
        cleaned_mutation_id = clean_required_token(mutation_id, field="mutation_id")
        cleaned_new_revision = clean_required_token(
            new_revision_id, field="new_revision_id")
        if cleaned_new_revision == cleaned_source_revision:
            raise _invalid("new_revision_id", _REASON_SAME_AS_SOURCE,
                           _MSG_SAME_AS_SOURCE)
        if isinstance(source_revision_number, bool) \
                or not isinstance(source_revision_number, int):
            raise _invalid("source_revision_number", "invalid_type",
                           _MSG_NUMBER_TYPE)
        if source_revision_number < 1:
            raise _invalid("source_revision_number", "out_of_range",
                           _MSG_NUMBER_RANGE)
        cleaned_change_reason = clean_free_text(
            change_reason, field="change_reason")

        # -- 动作载荷（互斥形状校验，fail-closed） ---------------------------
        cleaned_media_group_id = None
        if parsed_action is DetailMediaAction.SET_SHARED_ORDERED:
            cleaned_media_group_id = clean_required_token(media_group_id, field="media_group_id")
            if variant_id is not None:
                raise _invalid("variant_id", _REASON_EXTRA_FIELD, _MSG_EXTRA_FIELD)
        elif media_group_id is not None:
            raise _invalid("media_group_id", _REASON_EXTRA_FIELD, _MSG_EXTRA_FIELD)
        cleaned_variant_id: str | None = None
        cleaned_source_variant_id: str | None = None
        cleaned_media_refs: tuple[MediaRef, ...] = ()
        cleaned_media_ref: MediaRef | None = None
        cleaned_index: int | None = None
        cleaned_from_index: int | None = None
        cleaned_to_index: int | None = None

        def _clean_variant(value: object) -> str:
            return clean_required_token(value, field="variant_id")

        def _clean_source_variant(value: object) -> str:
            return clean_required_token(value, field="source_variant_id")

        # 各动作载荷的原始取值（用于互斥形状检查：media_refs 的“未提供”以 None
        # 表达，其余可选字段以 None 表达未提供）。
        payload_values = {
            "variant_id": variant_id,
            "source_variant_id": source_variant_id,
            "media_refs": media_refs,
            "media_ref": media_ref,
            "index": index,
            "from_index": from_index,
            "to_index": to_index,
        }

        def _reject_extras(extra_fields: tuple[str, ...]) -> None:
            """不属于该动作的字段出现即 fail-closed（互斥形状违约）。"""
            for field_name in extra_fields:
                if payload_values[field_name] is not None:
                    raise _invalid(field_name, _REASON_EXTRA_FIELD,
                                   _MSG_EXTRA_FIELD)

        if parsed_action in (DetailMediaAction.SET_ORDERED, DetailMediaAction.SET_SHARED_ORDERED):
            if parsed_action is DetailMediaAction.SET_ORDERED:
                cleaned_variant_id = _clean_variant(variant_id)
            if media_refs is None:
                raise _invalid("media_refs", _REASON_MISSING_FIELD,
                               _MSG_MEDIA_REFS_REQUIRED)
            if isinstance(media_refs, (str, bytes)) \
                    or not isinstance(media_refs, (list, tuple)):
                raise _invalid("media_refs", "invalid_type", _MSG_MEDIA_REFS_TYPE)
            refs: list[MediaRef] = []
            for item in media_refs:
                if not isinstance(item, MediaRef):
                    raise _invalid("media_refs", "invalid_type",
                                   _MSG_MEDIA_REFS_TYPE)
                refs.append(item)
            cleaned_media_refs = tuple(refs)
            _reject_extras(("source_variant_id", "media_ref", "index",
                            "from_index", "to_index"))
        elif parsed_action is DetailMediaAction.REPLACE_AT:
            cleaned_variant_id = _clean_variant(variant_id)
            if not isinstance(media_ref, MediaRef):
                raise _invalid("media_ref", "invalid_type", _MSG_MEDIA_REF_TYPE)
            if index is None:
                raise _invalid("index", _REASON_MISSING_FIELD, _MSG_INDEX_MISSING)
            cleaned_media_ref = media_ref
            cleaned_index = _clean_non_negative_index(index, field="index")
            _reject_extras(("source_variant_id", "media_refs", "from_index",
                            "to_index"))
        elif parsed_action is DetailMediaAction.MOVE:
            cleaned_variant_id = _clean_variant(variant_id)
            if from_index is None:
                raise _invalid("from_index", _REASON_MISSING_FIELD,
                               _MSG_FROM_INDEX_MISSING)
            if to_index is None:
                raise _invalid("to_index", _REASON_MISSING_FIELD,
                               _MSG_TO_INDEX_MISSING)
            cleaned_from_index = _clean_non_negative_index(
                from_index, field="from_index")
            cleaned_to_index = _clean_non_negative_index(
                to_index, field="to_index")
            _reject_extras(("source_variant_id", "media_refs", "media_ref",
                            "index"))
        elif parsed_action is DetailMediaAction.APPLY_SOURCE_TO_ALL:
            cleaned_source_variant_id = _clean_source_variant(source_variant_id)
            _reject_extras(("variant_id", "media_refs", "media_ref", "index",
                            "from_index", "to_index"))
        else:  # pragma: no cover - 枚举已穷尽；防御分支
            raise _invalid("action", _REASON_UNKNOWN_ACTION, _MSG_ACTION_UNKNOWN)

        object.__setattr__(self, "action", parsed_action)
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "product_key", cleaned_product_key)
        object.__setattr__(self, "source_revision_id", cleaned_source_revision)
        object.__setattr__(self, "source_revision_number", source_revision_number)
        object.__setattr__(self, "mutation_id", cleaned_mutation_id)
        object.__setattr__(self, "new_revision_id", cleaned_new_revision)
        object.__setattr__(self, "media_group_id", cleaned_media_group_id)
        object.__setattr__(self, "variant_id", cleaned_variant_id)
        object.__setattr__(self, "source_variant_id", cleaned_source_variant_id)
        object.__setattr__(self, "media_refs", cleaned_media_refs)
        object.__setattr__(self, "media_ref", cleaned_media_ref)
        object.__setattr__(self, "index", cleaned_index)
        object.__setattr__(self, "from_index", cleaned_from_index)
        object.__setattr__(self, "to_index", cleaned_to_index)
        object.__setattr__(self, "change_reason", cleaned_change_reason)

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class DetailMediaResult:
    """一次 ``DetailMediaService.execute`` 的**终态**结果（不可变；构造即校验）。

    - 公共身份：``status`` / ``action`` / ``product_key`` /
      ``source_revision_id`` / ``source_revision_number``。
    - ``NO_CHANGE``：不携带 mutation/revision 身份（``mutation_id`` /
      ``revision_id`` 为 None），``replayed`` 为 False、``lock_wait_seconds``
      为 0.0。
    - ``APPLIED`` / ``NEEDS_REVIEW``：携带 ``mutation_id`` 与新 ``revision_id``，
      ``replayed`` 与 ``lock_wait_seconds`` 来自提交器（幂等重放 / 锁等待运行
      信息）。

    结果只含安全运行信息；不含媒体 SHA、文件名、Product 正文、路径或
    Repository。``repr`` 恒为 ``<redacted>``；公开投影走 ``to_public()``。
    """

    status: DetailMediaApplyStatus
    action: DetailMediaAction
    product_key: str
    source_revision_id: str
    source_revision_number: int
    mutation_id: str | None = None
    revision_id: str | None = None
    replayed: bool = False
    lock_wait_seconds: float = 0.0

    def __init__(
        self,
        *,
        status: object,
        action: object,
        product_key: object,
        source_revision_id: object,
        source_revision_number: object,
        mutation_id: object = None,
        revision_id: object = None,
        replayed: object = False,
        lock_wait_seconds: object = 0.0,
    ) -> None:
        if isinstance(status, DetailMediaApplyStatus):
            cleaned_status = status
        elif isinstance(status, str):
            try:
                cleaned_status = DetailMediaApplyStatus(status)
            except ValueError:
                raise _invalid("status", _REASON_REQUEST_INVALID,
                               "unknown detail media result status") from None
        else:
            raise _invalid("status", _REASON_REQUEST_INVALID,
                           "status must be a DetailMediaApplyStatus member")
        if isinstance(action, DetailMediaAction):
            parsed_action = action
        else:
            raise _invalid("action", _REASON_REQUEST_INVALID,
                           "action must be a DetailMediaAction member")
        if not isinstance(replayed, bool):
            raise _invalid("replayed", "invalid_type",
                           "replayed must be a boolean")
        lock_wait = _normalize_lock_wait_seconds(lock_wait_seconds)
        cleaned_product_key = clean_required_token(
            product_key, field="product_key")
        cleaned_source_revision = clean_required_token(
            source_revision_id, field="source_revision_id")
        if isinstance(source_revision_number, bool) \
                or not isinstance(source_revision_number, int) \
                or source_revision_number < 1:
            raise _invalid("source_revision_number", "invalid_type",
                           _MSG_NUMBER_TYPE)
        if cleaned_status is DetailMediaApplyStatus.NO_CHANGE:
            if mutation_id is not None or revision_id is not None:
                raise _invalid("revision_id", _REASON_REQUEST_INVALID,
                               "a no-change result must not carry revision "
                               "identity")
            if replayed:
                raise _invalid("replayed", _REASON_REQUEST_INVALID,
                               "a no-change result is never a replay")
            if lock_wait != 0.0:
                raise _invalid("lock_wait_seconds", _REASON_REQUEST_INVALID,
                               "a no-change result has no lock wait")
            cleaned_mutation_id: str | None = None
            cleaned_revision_id: str | None = None
            cleaned_replayed = False
            cleaned_lock_wait = 0.0
        else:
            if mutation_id is None or revision_id is None:
                raise _invalid("revision_id", _REASON_REQUEST_INVALID,
                               "an applied result must carry mutation and "
                               "revision identity")
            cleaned_mutation_id = clean_required_token(
                mutation_id, field="mutation_id")
            cleaned_revision_id = clean_required_token(
                revision_id, field="revision_id")
            cleaned_replayed = replayed
            cleaned_lock_wait = lock_wait
        object.__setattr__(self, "status", cleaned_status)
        object.__setattr__(self, "action", parsed_action)
        object.__setattr__(self, "product_key", cleaned_product_key)
        object.__setattr__(self, "source_revision_id", cleaned_source_revision)
        object.__setattr__(self, "source_revision_number", source_revision_number)
        object.__setattr__(self, "mutation_id", cleaned_mutation_id)
        object.__setattr__(self, "revision_id", cleaned_revision_id)
        object.__setattr__(self, "replayed", cleaned_replayed)
        object.__setattr__(self, "lock_wait_seconds", cleaned_lock_wait)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        """入口可安全消费的公开投影（全部字段为 JSON 安全标量）。

        只含动作、product_key、source/new revision 身份、status、replayed 与
        lock_wait_seconds 等运行信息；**不含**媒体 SHA、文件名、Product 正文、
        路径或 Repository。NO_CHANGE 时 mutation/revision 身份为 None。
        """
        return {
            "status": self.status.value,
            "action": self.action.value,
            "product_key": self.product_key,
            "source_revision_id": self.source_revision_id,
            "source_revision_number": self.source_revision_number,
            "mutation_id": self.mutation_id,
            "revision_id": self.revision_id,
            "replayed": self.replayed,
            "lock_wait_seconds": self.lock_wait_seconds,
        }


def _normalize_lock_wait_seconds(value: object) -> float:
    """锁等待秒数：int/float 数值、有限且非负 → float（超大 int 稳定拒绝）。

    规则与 ``mutation.contracts`` 一致（有意本地复制，避免跨子模块私有依赖）。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidArgumentError(
            "lock_wait_seconds must be a number",
            details={"field": "lock_wait_seconds", "reason": "invalid_type"},
        )
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArgumentError(
                "lock_wait_seconds must be finite",
                details={"field": "lock_wait_seconds", "reason": "non_finite"},
            )
        if value < 0:
            raise InvalidArgumentError(
                "lock_wait_seconds must be non-negative",
                details={"field": "lock_wait_seconds", "reason": "negative"},
            )
        return value
    if value < 0:
        raise InvalidArgumentError(
            "lock_wait_seconds must be non-negative",
            details={"field": "lock_wait_seconds", "reason": "negative"},
        )
    try:
        return float(value)
    except OverflowError:
        raise InvalidArgumentError(
            "lock_wait_seconds is out of representable range",
            details={"field": "lock_wait_seconds", "reason": "out_of_range"},
        ) from None


# ---------------------------------------------------------------------------
# 领域错误转换
# ---------------------------------------------------------------------------


def _translate_domain_error(exc: core_errors.DomainError) -> Any:
    """core.v2 ``DomainError`` → ``application.contracts`` 稳定错误。

    按冻结 ``core_errors.ErrorCode`` 一一映射到对应 CommerceOpsError 子类；
    保留安全 ``field``/``reason``（core 固定词表，不回显动态值）；message 沿用
    core 固定公开文本。未知 code 落到 ``InvalidStateError``（防御分支，reason
    ``domain_error_unmapped``），绝不捕获/回显异常 repr。
    """
    code = exc.code
    details = dict(exc.details)
    if exc.field:
        details.setdefault("field", exc.field)
    if code is core_errors.ErrorCode.INVALID_ARGUMENT:
        error_type: type[Any] = InvalidArgumentError
    elif code is core_errors.ErrorCode.INVALID_STATE:
        error_type = InvalidStateError
    elif code is core_errors.ErrorCode.CONFLICT:
        error_type = ConflictError
    elif code is core_errors.ErrorCode.VALIDATION_FAILED:
        error_type = ValidationFailedError
    else:
        details.setdefault("reason", _REASON_DOMAIN_ERROR_UNMAPPED)
        return InvalidStateError(
            "the detail media domain operation failed",
            details=details,
        )
    return error_type(exc.message, details=details)


# ---------------------------------------------------------------------------
# DetailMediaService
# ---------------------------------------------------------------------------


class DetailMediaService:
    """Variant 详情图写服务（固定流程见模块 docstring）。

    依赖全部为最小注入 Port：

    - ``loader``：``DetailProductLoader``（source Revision → 严格 Product）。
    - ``snapshot_factory``：``DetailSnapshotFactory``（Product → RevisionSnapshot）。
    - ``media_blobs``：``MediaBlobRepository``（内容寻址媒体存在性）。
    - ``submitter``：``DetailMutationSubmitter``（Mutation 提交器，
      真实对象 ``MutationExecutor``）。
    - ``maintenance_gate``：``DetailWriteGate``（维护只读门禁等价 Port，
      真实对象 ``application.system.MaintenanceWriteGate``）。

    本服务不导入任何基础设施实现，不读取环境变量/路径/时钟，不获取全局锁，
    不写 Repository；不复制既有执行器的锁内流程。
    """

    __slots__ = (
        "_loader",
        "_snapshot_factory",
        "_media_blobs",
        "_submitter",
        "_maintenance_gate",
    )

    def __init__(
        self,
        *,
        loader: DetailProductLoader,
        snapshot_factory: DetailSnapshotFactory,
        media_blobs: MediaBlobRepository,
        submitter: DetailMutationSubmitter,
        maintenance_gate: DetailWriteGate,
    ) -> None:
        _require_dependency(loader, DetailProductLoader, "loader")
        _require_dependency(snapshot_factory, DetailSnapshotFactory,
                            "snapshot_factory")
        _require_dependency(media_blobs, MediaBlobRepository, "media_blobs")
        _require_dependency(submitter, DetailMutationSubmitter, "submitter")
        _require_dependency(maintenance_gate, DetailWriteGate,
                            "maintenance_gate")
        self._loader = loader
        self._snapshot_factory = snapshot_factory
        self._media_blobs = media_blobs
        self._submitter = submitter
        self._maintenance_gate = maintenance_gate

    # ------------------------------------------------------------ execute

    def execute(self, command: DetailMediaCommand) -> DetailMediaResult:
        """执行一次详情图写命令（固定顺序见模块 docstring）。

        capability、维护写门禁在**任何 Product/Blob/快照 IO 前**判定（no-op 内容
        也不例外）；随后读取 source Revision、调用 core.v2 纯操作、核对
        product_key 与媒体 Blob 存在性；内容无变化返回 ``NO_CHANGE``（零写入），
        否则构造快照与 ``MutationRequest`` 并**恰一次**提交。
        """
        if not isinstance(command, DetailMediaCommand):
            raise _invalid("command", _REASON_REQUEST_INVALID, _MSG_REQUEST_TYPE)
        self._require_product_write(command.context)
        self._maintenance_gate.require_write_allowed(
            command.context, DETAIL_MEDIA_OPERATION)
        source = self._load_source(command)
        result = self._apply_operation(source, command)
        if result.product_key != command.product_key:
            raise InvalidStateError(
                _MSG_KEY_DRIFT,
                details={"field": "product_key",
                         "reason": _REASON_PRODUCT_KEY_DRIFT},
            )
        self._require_blobs_present(result)
        if _same_product_content(source, result):
            return self._no_change_result(command)
        snapshot = self._make_snapshot(result, command)
        request = self._build_request(command, snapshot)
        submitted = self._submitter.execute(request)
        return self._project_result(command, submitted)

    # ------------------------------------------------------------ 校验

    @staticmethod
    def _require_product_write(context: ExecutionContext) -> None:
        """固定要求 Capability.PRODUCT_WRITE（V2 5.2 后端授权唯一判定基础）。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                _MSG_CAPABILITY,
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    def _load_source(self, command: DetailMediaCommand) -> Product:
        """经注入 loader 读取命令指定的 source Revision 严格 Product。"""
        try:
            loaded = self._loader.get(
                command.product_key, command.source_revision_id)
        except core_errors.DomainError as exc:
            raise _translate_domain_error(exc) from None
        if loaded is None:
            raise NotFoundError(
                _MSG_SOURCE_MISSING,
                details={"field": "source_revision_id",
                         "reason": _REASON_SOURCE_REVISION_MISSING},
            )
        if not isinstance(loaded, Product):
            raise InvalidStateError(
                _MSG_LOADER_TYPE,
                details={"field": "source_revision_id",
                         "reason": _REASON_LOADER_INVALID},
            )
        if loaded.product_key != command.product_key:
            raise InvalidStateError(
                _MSG_KEY_MISMATCH,
                details={"field": "product_key",
                         "reason": _REASON_PRODUCT_KEY_MISMATCH},
            )
        return loaded

    # ------------------------------------------------------------ 领域操作

    def _apply_operation(
        self, product: Product, command: DetailMediaCommand,
    ) -> Product:
        """调用 ``core.v2.media`` 纯操作（返回新 Product；DomainError 已转换）。"""
        action = command.action
        try:
            if action is DetailMediaAction.SET_SHARED_ORDERED:
                return core_media.set_shared_detail_media(product, command.media_group_id, command.media_refs)
            if action is DetailMediaAction.SET_ORDERED:
                return core_media.set_variant_detail_media(
                    product, command.variant_id, command.media_refs)
            if action is DetailMediaAction.REPLACE_AT:
                return core_media.replace_detail_media_at(
                    product, command.variant_id, command.index,
                    command.media_ref)
            if action is DetailMediaAction.MOVE:
                return core_media.move_variant_detail_media(
                    product, command.variant_id, command.from_index,
                    command.to_index)
            if action is DetailMediaAction.APPLY_SOURCE_TO_ALL:
                refs = _source_variant_media(product, command.source_variant_id)
                return core_media.apply_detail_media_to_active_variants(
                    product, refs)
        except core_errors.DomainError as exc:
            raise _translate_domain_error(exc) from None
        raise InvalidStateError(
            _MSG_ACTION_UNKNOWN,
            details={"field": "action", "reason": _REASON_UNKNOWN_ACTION},
        )

    # ------------------------------------------------------------ 校验/结果

    def _require_blobs_present(self, product: Product) -> None:
        """确认结果 Product 引用的全部 MediaRef SHA 已在媒体 Blob 存储存在。

        遍历结果全部 Style/Variant 的详情图引用（归档内容同样校验，因为结果
        快照仍引用它们）；缺失任一 → ``NotFoundError``，零写入 fail-closed。
        """
        seen: dict[str, None] = {}
        for style in product.styles:
            for variant in style.variants:
                for ref in variant.detail_media_refs:
                    seen.setdefault(ref.sha256, None)
        for sha256 in seen:
            if not self._media_blobs.contains(sha256):
                raise NotFoundError(
                    _MSG_BLOB_MISSING,
                    details={"reason": _REASON_MEDIA_BLOB_MISSING},
                )

    def _make_snapshot(
        self, product: Product, command: DetailMediaCommand,
    ) -> RevisionSnapshot:
        """经注入 snapshot factory 以 ``new_revision_id`` 构造新快照。"""
        try:
            snapshot = self._snapshot_factory.make_snapshot(
                product, command.new_revision_id)
        except core_errors.DomainError as exc:
            raise _translate_domain_error(exc) from None
        if not isinstance(snapshot, RevisionSnapshot):
            raise InvalidStateError(
                _MSG_SNAPSHOT_TYPE,
                details={"reason": _REASON_SNAPSHOT_INVALID},
            )
        if snapshot.product_key != command.product_key \
                or snapshot.revision_id != command.new_revision_id:
            raise InvalidStateError(
                _MSG_SNAPSHOT_IDENTITY,
                details={"reason": _REASON_SNAPSHOT_INVALID},
            )
        return snapshot

    def _build_request(
        self, command: DetailMediaCommand, snapshot: RevisionSnapshot,
    ) -> MutationRequest:
        """构造 ``revision_number = source + 1``、parent = source 的 MutationRequest。

        ``MutationRequest`` 构造即校验跨字段不变量（Revision 链 / 自引用 /
        token 形状）；幂等身份只取自 ``command.context``。
        """
        return MutationRequest(
            mutation_id=command.mutation_id,
            operation=DETAIL_MEDIA_OPERATION,
            context=command.context,
            snapshot=snapshot,
            revision_number=command.source_revision_number + 1,
            parent_revision_id=command.source_revision_id,
            change_reason=command.change_reason,
            restored_from_revision_id=None,
        )

    def _project_result(
        self, command: DetailMediaCommand, submitted: object,
    ) -> DetailMediaResult:
        """提交器终态结果 → ``DetailMediaResult``（身份核对 fail-closed）。"""
        if not isinstance(submitted, MutationResult):
            raise InvalidStateError(
                _MSG_SUBMITTER_TYPE,
                details={"reason": _REASON_SUBMITTER_INVALID},
            )
        if submitted.mutation_id != command.mutation_id \
                or submitted.product_key != command.product_key \
                or submitted.revision_id != command.new_revision_id:
            raise InvalidStateError(
                _MSG_SUBMITTER_IDENTITY,
                details={"reason": _REASON_SUBMITTER_INVALID},
            )
        if submitted.status is MutationStatus.COMPLETED:
            status = DetailMediaApplyStatus.APPLIED
        elif submitted.status is MutationStatus.NEEDS_REVIEW:
            status = DetailMediaApplyStatus.NEEDS_REVIEW
        else:
            raise InvalidStateError(
                _MSG_SUBMITTER_STATUS,
                details={"reason": _REASON_SUBMITTER_INVALID},
            )
        return DetailMediaResult(
            status=status,
            action=command.action,
            product_key=command.product_key,
            source_revision_id=command.source_revision_id,
            source_revision_number=command.source_revision_number,
            mutation_id=submitted.mutation_id,
            revision_id=submitted.revision_id,
            replayed=submitted.replayed,
            lock_wait_seconds=submitted.lock_wait_seconds,
        )

    def _no_change_result(self, command: DetailMediaCommand) -> DetailMediaResult:
        """内容无变化：显式 ``NO_CHANGE`` 结果（不调用 factory / submitter）。"""
        return DetailMediaResult(
            status=DetailMediaApplyStatus.NO_CHANGE,
            action=command.action,
            product_key=command.product_key,
            source_revision_id=command.source_revision_id,
            source_revision_number=command.source_revision_number,
        )


# ---------------------------------------------------------------------------
# 纯内存助手（无 IO）
# ---------------------------------------------------------------------------


def _source_variant_media(
    product: Product, source_variant_id: str,
) -> tuple[MediaRef, ...]:
    """从 Product 读取 ``source_variant_id`` 的显式有序详情图列表。

    未知 variant_id → ``InvalidArgumentError``（reason 与 ``core.v2.media``
    冻结词表一致 ``unknown_variant``），不回显 id 正文。列表逐字保留（顺序、
    重复项、空列表均原样作为“应用到全部活动 Variant”的输入）。
    """
    for style in product.styles:
        for variant in style.variants:
            if variant.variant_id == source_variant_id:
                return variant.detail_media_refs
    raise InvalidArgumentError(
        _MSG_UNKNOWN_SOURCE_VARIANT,
        details={"field": "source_variant_id",
                 "reason": REASON_UNKNOWN_VARIANT},
    )


def _same_product_content(left: Product, right: Product) -> bool:
    """内容等价判定：canonical Product JSON 完全一致。

    以内容寻址 Revision 的“内容”定义为依据（product.json 是媒体角色/顺序的
    权威；media-manifest 是 product 内容的确定性派生）：两份 canonical JSON
    一致 ⇔ 内容无变化 ⇔ 不生成 Revision / journal / audit。不使用 ``repr`` /
    Python ``hash``。
    """
    return product_to_json(left) == product_to_json(right)
