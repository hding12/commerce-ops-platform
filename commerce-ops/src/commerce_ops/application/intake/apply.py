"""``commerce_ops.application.intake.apply``：Intake 首次入库组合应用服务（S3-03D）。

本模块把已冻结 S3-03A（Review 状态机）/ S3-03B（``IntakeSessionRepository``）/
S3-03C（纯编译器 ``compile_intake_apply``）与既有 Mutation/Product Apply 栈
（``ProductApplyExecutor`` + ``MutationRecoveryService.recover_one`` + 统一
``MediaBlobRepository``）连接成**单一可恢复的 ``IntakeApplyService``**
（plans/2026-09-05-v2-s3-03-proposal-review-apply-contract.md §7.2/§7.3）。
本模块不实现 Web/CLI/Worker，也不复制第二套提交内核：锁、维护只读门禁、
Revision/Files/SKU/Audit 与重放语义全部由既有执行器与定向 recovery 承担。

公开面（冻结）：

- ``IntakeApplyCommand``：不可变严格校验输入（``session_id`` /
  ``expected_version`` / ``mutation_id`` / ``ExecutionContext`` /
  ``IntakeIdentityPlan`` / ``MediaFact`` 集合 / ``warnings_confirmed`` /
  可选 ``change_reason``）；幂等键只取自 ``context.idempotency_key``。
- ``IntakeApplyResult`` / ``IntakeApplyResultStatus``：结果只含
  ``session_id`` / ``status``（``applied`` / ``needs_review``）/
  ``product_key`` / ``revision_id`` / ``hero_version_id`` /
  ``mutation_id`` / ``cleanup_warning``；不含正文、路径、媒体 bytes 或模型
  raw text（``repr`` 恒为 ``<redacted>``）。
- ``IntakeTemporaryStorage``：最小临时区 Port（``read_media`` /
  ``cleanup_session``）。
- ``compute_intake_apply_plan_sha256(PreparedIntakeApply)``：canonical 计划哈希。
- ``IntakeApplyService``：服务调用入口 ``execute(command)``。

固定流程（§7.2/§7.3，顺序不可调换）：

- **前置门禁（任何 Session IO 之前）**：capability ``PRODUCT_WRITE``、幂等键
  缺失、明显非法输入（命令类型/字段形状）与既有维护只读门禁（同一
  ``MutationWriteGate`` 语义、operation ``product.apply``）——Viewer 与维护
  只读不得把 Session 推进为 APPLYING。
- **首次 REVIEW 路径**：读取并核对 ``expected_version`` → 纯 compile →
  按 Proposal 遍历顺序去重收集已绑定媒体并从临时区**各读取一次**，以实际
  bytes 重算 SHA-256 与 ``MediaFact.sha256`` **严格核对**（任一缺失/类型违约/
  哈希不符都在 CAS/Blob/Product **零写入**时失败）→ 计算 canonical 计划哈希 →
  ``begin_apply`` 并以读到的原版本执行一次 CAS（同一次 CAS 冻结
  product/revision/hero 计划身份 + 计划哈希 + mutation/幂等恢复身份）→ 只把
  已校验并缓存的采用媒体 bytes 幂等 ``put`` 到统一 ``MediaBlobRepository``
  （返回哈希必须与事实一致）→ 调用既有 ``ProductApplyExecutor``。CAS 冲突
  （并发同请求）只允许重读并接受同计划身份的 APPLYING/APPLIED。
- **APPLYING 重试**：先核对 mutation/idempotency 与已保存
  product/revision/hero 身份（错误身份在**不调用原 allocator** 时拒绝）；用
  已保存 ``product_key`` 的**只读固定 allocator** 与不可变 REVIEW 投影重建
  同一计划（纯 compiler 继续只接受 REVIEW；投影不持久化、不改状态机）；重建
  哈希必须逐字节等于检查点，漂移在任何新 Blob/Product 写入前冲突；随后重复
  媒体验证/幂等 put。executor 若报告 ``pending_recovery_required``（journal
  pending），只允许调用既有 ``MutationRecoveryService.recover_one`` 后再让
  **同一 executor** 做严格重放，不得自行判断持久证据或伪造完成结果。
- **APPLIED 重放**：只核对 capability、mutation/idempotency 与持久身份，然后
  重试文本/命名空间清理并返回原正式身份；**不重新编译、不读/写媒体 Blob、
  不执行 Product Apply、不分配新身份**。
- **终态与清理**：只有 Product result 为 COMPLETED 才把同一 Session CAS 为
  APPLIED（并发 CAS 只接受同 mutation/计划身份 —— **含 ``apply_plan_sha256``**
  —— 的 APPLIED，不覆盖并发状态）；Product result 为 NEEDS_REVIEW、恢复失败、
  检查点漂移、错误身份或未知异常均保留 APPLYING 与全部临时资料。APPLIED 后先
  单独 CAS 清空 ``input_text``（成功）再 best-effort ``cleanup_session`` 整个
  Intake 临时命名空间；**纯清理阶段（durable APPLIED 已确认后）的任何失败——
  时钟、状态机构造、文本 CAS 冲突、存储/重读异常——都不把结果变成失败**：统一
  返回原已确认 APPLIED 身份 + ``cleanup_warning=True``，且未确认文本清空成功前
  不删除临时资料，再次调用（APPLIED 重放）可完成清理。文本 CAS 竞争时只接受经
  完整身份核对（session/mutation/idempotency/product/revision/hero/plan hash
  全部一致）且已清空的持久 APPLIED；不一致时不得清理、不得覆盖、不得返回对方
  身份。begin CAS 竞争落到已核验的同计划 APPLIED 时直接进入清理收尾（不再执行
  Blob/executor/mark_applied）。APPLIED 重放先核对 capability、
  mutation/idempotency 与 identity_plan 的正式 revision/hero 身份（不一致在
  任何清理前拒绝）。

依赖纪律（与 compile/review/既有执行器一致）：本模块只用 Python 标准库 + 已
冻结 ``application.contracts`` / ``application.product`` /
``application.mutation`` Port/服务 + 同包 ``contracts`` / ``codec`` /
``review`` / ``compile`` public API；**不导入** infrastructure / adapters /
product-ingest / web / worker / SQLite / 渠道实现，不读取或写入数据根、环境
变量、路径或媒体字节（媒体内容只经注入 Port 传递，不进公开错误与结果）。
稳定 reason token（追加须 Codex 审核）；错误 details 一律不回显正文/路径/bytes/
raw text/repr。
"""

from __future__ import annotations

import dataclasses
from dataclasses import replace
import hashlib
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ConflictError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    MediaBlobRepository,
    MutationStatus,
    NotFoundError,
    PermissionDeniedError,
    RevisionSnapshot,
)
from commerce_ops.application.contracts._tokens import clean_free_text
from commerce_ops.application.mutation.contracts import MutationIntent
from commerce_ops.application.mutation.recovery_service import (
    MutationRecoveryItemResult,
)
from commerce_ops.application.product.apply import (
    PRODUCT_APPLY_OPERATION,
    ProductApplyRequest,
    ProductApplyResult,
    encode_sku_allocation_request,
)
from commerce_ops.application.product.gallery import GalleryAssetFact
from commerce_ops.application.product.hero import (
    InitialHeroVersionIntent,
    encode_initial_hero_version_intent,
)

from .codec import canonical_object_text
from .compile import (
    IntakeCompileRequest,
    IntakeIdentityPlan,
    MediaFact,
    PreparedIntakeApply,
    ProductKeyAllocator,
    ProductTypeResolver,
    SnapshotFactory,
    compile_intake_apply,
)
from .contracts import (
    IntakeSession,
    IntakeSessionRepository,
    IntakeSessionStatus,
    ProposalDraft,
    _clean_kebab,
    _clean_non_negative_int,
    _clean_opaque,
)
from .review import begin_apply, clear_input_text, mark_applied

__all__ = [
    "IntakeApplyResultStatus",
    "IntakeApplyCommand",
    "IntakeApplyResult",
    "IntakeTemporaryStorage",
    "IntakeApplyService",
    "compute_intake_apply_plan_sha256",
]

# ---------------------------------------------------------------------------
# 稳定 reason（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 命令类型/形状非法
_REASON_REQUEST_INVALID = "request_invalid"
#: 缺少 product.write 能力（与 executor 门禁同一 reason）
_REASON_PRODUCT_WRITE_REQUIRED = "product_write_required"
#: 幂等键缺失（任何 IO 前拒绝）
_REASON_IDEMPOTENCY_KEY_MISSING = "idempotency_key_missing"
#: 依赖注入不满足契约
_REASON_DEPENDENCY_INVALID = "dependency_invalid"
#: Session 不存在
_REASON_SESSION_NOT_FOUND = "session_not_found"
#: 乐观版本漂移（调用方 expected_version 与当前存储版本不一致）
_REASON_VERSION_MISMATCH = "version_mismatch"
#: 该状态不允许 Apply（DRAFT / AI_RUNNING / NEEDS_REGENERATION / ABANDONED）
_REASON_APPLY_NOT_ALLOWED = "apply_not_allowed"
#: 重试身份不一致（mutation / idempotency / product / revision / hero）
_REASON_APPLY_IDENTITY_MISMATCH = "apply_identity_mismatch"
#: 重建计划哈希与 APPLYING 检查点漂移
_REASON_APPLY_PLAN_DRIFT = "apply_plan_drift"
#: 并发 CAS 后存储终态不是同身份 APPLIED（不覆盖并发状态）
_REASON_APPLIED_CONFLICT = "applied_conflict"
#: 临时媒体缺失
_REASON_MEDIA_MISSING = "media_missing"
#: 临时媒体实际 bytes SHA-256 与 MediaFact 不符
_REASON_MEDIA_HASH_MISMATCH = "media_hash_mismatch"
#: 临时媒体类型违约（read_media 未返回 bytes）
_REASON_MEDIA_INVALID_TYPE = "media_invalid_type"
#: Blob Repository put 返回哈希与 MediaFact 不符（存储违约）
_REASON_MEDIA_BLOB_HASH_MISMATCH = "media_blob_hash_mismatch"
#: Blob Repository put 抛未知异常（存储违约）
_REASON_MEDIA_BLOB_FAILURE = "media_blob_failure"
#: 时钟 fail-closed（详见各 reason）
_REASON_CLOCK_FAILURE = "clock_failure"
_REASON_CLOCK_INVALID_TYPE = "clock_invalid_type"
_REASON_CLOCK_NAIVE = "clock_naive"
_REASON_CLOCK_TIMELINE = "clock_timeline_invalid"

#: executor 报告 journal pending 的稳定 reason（与
#: ``application.mutation.executor`` / ``application.product.apply`` 冻结值一致，
#: 服务据此转入定向 recovery；有意本地固定，不依赖跨模块私有导入）。
_PENDING_RECOVERY_REASON = "pending_recovery_required"

#: apply 计划哈希的 canonical schema 标识（格式/输入面变更须 Codex 审核换版）。
_PLAN_SCHEMA = "intake.apply.plan.v1"

def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field+reason）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


# ---------------------------------------------------------------------------
# 结果状态与 DTO
# ---------------------------------------------------------------------------


class IntakeApplyResultStatus(StrEnum):
    """一次 ``IntakeApplyService.execute`` 的**终态**结果。

    - ``APPLIED``：Session 已原子记录 APPLIED（正式商品/Revision/SKU/Hero 已
      durable；可能带 ``cleanup_warning``）。
    - ``NEEDS_REVIEW``：Product Apply 落入需要人工注意的终态（journal
      needs_review）；Session **保持 APPLYING**、临时资料完整保留，不执行
      文本/命名空间清理。
    """

    APPLIED = "applied"
    NEEDS_REVIEW = "needs_review"


@dataclass(frozen=True, slots=True, init=False, repr=False)
class IntakeApplyCommand:
    """一次 Intake Apply 命令（不可变；构造即校验，fail-closed）。

    只承载调度输入：``session_id``（不透明 token）、``expected_version``
    （调用方读取到的乐观版本，非负整数）、``mutation_id``（正式
    mutation_id）、``context``（``ExecutionContext``，幂等键只取自
    ``context.idempotency_key`` 且**必须存在**）、``identity_plan``（显式正式
    身份/代码映射，S3-03C）、``media_facts``（脱敏媒体事实表；media_id 唯一）、
    ``warnings_confirmed``（Proposal 存在 warnings 时须 True）与可选
    ``change_reason``（进 Revision metadata）。

    构造即校验类型与形状；语义门禁（capability/幂等/状态/版本/媒体内容/哈希）
    在服务流程内执行。本命令不包含媒体 bytes、路径、正文或模型 raw text。
    """

    session_id: str
    expected_version: int
    mutation_id: str
    context: ExecutionContext
    identity_plan: IntakeIdentityPlan
    media_facts: tuple[MediaFact, ...]
    warnings_confirmed: bool
    change_reason: str | None = None

    def __init__(
        self,
        *,
        session_id: object,
        expected_version: object,
        mutation_id: object,
        context: object,
        identity_plan: object,
        media_facts: object,
        warnings_confirmed: object,
        change_reason: object = None,
    ) -> None:
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID,
                           "context must be an ExecutionContext")
        if not isinstance(identity_plan, IntakeIdentityPlan):
            raise _invalid("identity_plan", _REASON_REQUEST_INVALID,
                           "identity_plan must be an IntakeIdentityPlan")
        if isinstance(media_facts, (str, bytes)) \
                or not isinstance(media_facts, (list, tuple)):
            raise _invalid("media_facts", _REASON_REQUEST_INVALID,
                           "media_facts must be an iterable of MediaFact")
        cleaned_facts = tuple(media_facts)
        seen_ids: set[str] = set()
        for index, item in enumerate(cleaned_facts):
            if not isinstance(item, MediaFact):
                raise _invalid(f"media_facts[{index}]", _REASON_REQUEST_INVALID,
                               "media_facts must contain only MediaFact values")
            if item.media_id in seen_ids:
                raise _invalid("media_facts", _REASON_REQUEST_INVALID,
                               "media_facts must not repeat a media id")
            seen_ids.add(item.media_id)
        if type(warnings_confirmed) is not bool:
            raise _invalid("warnings_confirmed", _REASON_REQUEST_INVALID,
                           "warnings_confirmed must be a boolean")
        object.__setattr__(
            self, "session_id",
            _clean_opaque(session_id, field="session_id"))
        object.__setattr__(
            self, "expected_version",
            _clean_non_negative_int(expected_version, field="expected_version"))
        object.__setattr__(
            self, "mutation_id", _clean_opaque(mutation_id, field="mutation_id"))
        object.__setattr__(self, "context", context)
        object.__setattr__(self, "identity_plan", identity_plan)
        object.__setattr__(self, "media_facts", cleaned_facts)
        object.__setattr__(self, "warnings_confirmed", warnings_confirmed)
        object.__setattr__(
            self, "change_reason",
            clean_free_text(change_reason, field="change_reason"))

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, init=False, repr=False)
class IntakeApplyResult:
    """一次 ``IntakeApplyService.execute`` 的**终态**结果（不可变；构造即校验）。

    结果身份（``product_key`` / ``revision_id`` / ``hero_version_id`` /
    ``mutation_id``）取自被受理 Session 的冻结 Apply 计划身份；不含正文、
    路径、媒体 bytes 或模型 raw text。``cleanup_warning`` 只允许
    ``status == applied`` 携带（文本/命名空间清理失败时置 True；不回滚正式
    结果；再次调用 APPLIED 重放可完成清理）。
    """

    session_id: str
    status: IntakeApplyResultStatus
    product_key: str
    revision_id: str
    hero_version_id: str
    mutation_id: str
    cleanup_warning: bool = False

    def __init__(
        self,
        *,
        session_id: object,
        status: object,
        product_key: object,
        revision_id: object,
        hero_version_id: object,
        mutation_id: object,
        cleanup_warning: object = False,
    ) -> None:
        if not isinstance(status, IntakeApplyResultStatus):
            try:
                cleaned_status = IntakeApplyResultStatus(status)
            except (TypeError, ValueError):
                raise _invalid("status", _REASON_REQUEST_INVALID,
                               "status must be an IntakeApplyResultStatus member") from None
        else:
            cleaned_status = status
        if type(cleanup_warning) is not bool:
            raise _invalid("cleanup_warning", _REASON_REQUEST_INVALID,
                           "cleanup_warning must be a boolean")
        if cleaned_status is not IntakeApplyResultStatus.APPLIED and cleanup_warning:
            raise _invalid("cleanup_warning", _REASON_REQUEST_INVALID,
                           "cleanup warnings are only valid after an applied result")
        object.__setattr__(
            self, "session_id",
            _clean_opaque(session_id, field="session_id"))
        object.__setattr__(self, "status", cleaned_status)
        object.__setattr__(
            self, "product_key", _clean_kebab(product_key, field="product_key"))
        object.__setattr__(
            self, "revision_id", _clean_opaque(revision_id, field="revision_id"))
        object.__setattr__(
            self, "hero_version_id",
            _clean_opaque(hero_version_id, field="hero_version_id"))
        object.__setattr__(
            self, "mutation_id", _clean_opaque(mutation_id, field="mutation_id"))
        object.__setattr__(self, "cleanup_warning", cleanup_warning)

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# 最小临时区 Port（S3-03D；无实现；错误不得回显路径/文件名/bytes/正文）
# ---------------------------------------------------------------------------


@runtime_checkable
class IntakeTemporaryStorage(Protocol):
    """Intake 临时区最小 Port（S3-03D 只冻结本两个方法，无 infrastructure 实现）。

    - ``read_media(session_id, media_id)``：读取一条临时媒体 bytes；不存在返回
      None；任何失败抛稳定 ``CommerceOpsError``（或由编排包装为稳定错误）。
    - ``cleanup_session(session_id)``：best-effort 幂等清理**整个 Intake 临时
      命名空间**；失败抛错由编排记为 ``cleanup_warning``，不回滚正式结果。
    """

    def read_media(self, session_id: str, media_id: str) -> bytes | None:
        """读取临时媒体 bytes；不存在返回 None。"""
        ...

    def cleanup_session(self, session_id: str) -> None:
        """best-effort 幂等清理整个 Session 临时命名空间。"""
        ...


# ---------------------------------------------------------------------------
# 依赖最小 Port（结构 conform；组合根注入真实对象、测试注入 fake）
# ---------------------------------------------------------------------------


@runtime_checkable
class IntakeProductApplyExecutor(Protocol):
    """既有 ``ProductApplyExecutor.execute`` 的最小消费面（服务不复制内核）。"""

    def execute(self, request: ProductApplyRequest) -> ProductApplyResult:
        """执行一次已校验 Product 首次 Apply；返回终态 ProductApplyResult。"""
        ...


@runtime_checkable
class IntakeRecoveryService(Protocol):
    """既有 ``MutationRecoveryService.recover_one`` 的最小消费面。"""

    def recover_one(self, mutation_id: str) -> MutationRecoveryItemResult:
        """对单条 journal 做与 recover_pending 一致的确定性恢复。"""
        ...


@runtime_checkable
class IntakeClock(Protocol):
    """显式时钟（服务不读系统时钟；aware UTC；fail-closed 语义见服务内部）。"""

    def now(self) -> datetime:
        """返回当前 timezone-aware datetime。"""
        ...


# ---------------------------------------------------------------------------
# canonical Apply 计划哈希
# ---------------------------------------------------------------------------


def _context_document(context: ExecutionContext) -> dict[str, Any]:
    """ExecutionContext 全部确定性字段 → JSON-safe canonical 文档。

    capabilities 以稳定字符串值排序列表表达（frozenset 不保序，杜绝 Python
    集合顺序进入哈希面）。不含任何临时值。
    """
    return {
        "actor": context.actor,
        "source": context.source.value,
        "request_id": context.request_id,
        "idempotency_key": context.idempotency_key,
        "triggered_by": context.triggered_by,
        "capabilities": sorted(item.value for item in context.capabilities),
    }


def _intent_document(intent: MutationIntent) -> dict[str, Any]:
    """MutationIntent 全部确定性字段 → JSON-safe canonical 文档。

    以 dataclass 字段迭代保证**完整覆盖**（新增字段自动纳入，杜绝手写清单漏
    项）；``context`` 字段展开为 ``_context_document``。不含时钟、媒体 bytes、
    临时路径、原始自然语言与清理引用。
    """
    document: dict[str, Any] = {}
    for field in dataclasses.fields(MutationIntent):
        value = getattr(intent, field.name)
        if field.name == "context":
            document[field.name] = _context_document(value)
        else:
            document[field.name] = value
    return document


def compute_intake_apply_plan_sha256(prepared: object) -> str:
    """计算 ``PreparedIntakeApply`` 的 canonical 计划哈希（64 位小写十六进制）。

    使用带 schema 标识（``intake.apply.plan.v1``）的 canonical JSON：覆盖
    Revision snapshot 两项内容哈希（``product_sha256`` /
    ``media_manifest_sha256``）、**完整 SKU canonical intent**
    （``encode_sku_allocation_request``）、**完整 Hero canonical intent**
    （``encode_initial_hero_version_intent``），以及 **Mutation intent 与
    ExecutionContext 的全部确定性字段**（``apply_request.to_intent()`` 经
    dataclass 字段迭代 + context 展开）。

    确定性纪律：**复用既有 canonical codecs**（SKU/Hero canonical 文本与
    intake ``canonical_object_text``），不使用 ``repr`` 或 Python ``hash``；
    不包含媒体 bytes、临时路径、原始自然语言、清理引用或时钟。同一计划在首次
    REVIEW 受理与 APPLYING 重建时必须逐字节相等。
    """
    if not isinstance(prepared, PreparedIntakeApply):
        raise _invalid("prepared", _REASON_REQUEST_INVALID,
                       "prepared must be a PreparedIntakeApply")
    snapshot: RevisionSnapshot = prepared.apply_request.snapshot
    sku_request = prepared.apply_request.sku_request
    hero_intent: InitialHeroVersionIntent = prepared.hero_version_intent
    intent: MutationIntent = prepared.apply_request.to_intent()
    document = {
        "schema": _PLAN_SCHEMA,
        # Revision snapshot 两项内容哈希（内容寻址；不携带正文 bytes）
        "product_sha256": snapshot.product_sha256,
        "media_manifest_sha256": snapshot.media_manifest_sha256,
        # 完整 canonical intent（复用既有 codec 文本；字符串嵌套由
        # canonical_object_text 稳定转义）
        "sku_intent": encode_sku_allocation_request(sku_request),
        "hero_intent": encode_initial_hero_version_intent(hero_intent),
        "mutation": _intent_document(intent),
    }
    canonical_text = canonical_object_text(document)
    return hashlib.sha256(canonical_text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 只读固定 allocator / REVIEW 投影 / 媒体顺序
# ---------------------------------------------------------------------------


class _FixedProductKeyAllocator:
    """APPLYING 重试专用**只读固定** allocator：恒返回已冻结 ``product_key``。

    崩溃重试不得再次运行可产生不同后缀的原 allocator（§7.3）；本 allocator 不
    读任何外部状态，错误身份/计划漂移由服务在 compile 后按检查点拒绝。
    """

    __slots__ = ("_product_key",)

    def __init__(self, product_key: str) -> None:
        self._product_key = product_key

    def resolve(self, candidate: str) -> str:
        return self._product_key


def _review_projection(session: IntakeSession) -> IntakeSession:
    """构造**仅供编译**的不可变 REVIEW 投影（不持久化、不改状态机）。

    APPLYING Session 携带 Apply 计划身份与恢复身份（只允许 APPLYING/APPLIED），
    纯 compiler 只接受 REVIEW；投影在同一 Proposal/审计上以 REVIEW 状态重建并
    **丢弃**检查点/恢复身份字段，供 ``compile_intake_apply`` 确定性重建同一
    计划。编译器不因此获得任何持久化语义。
    """
    if session.proposal is None:
        raise InvalidStateError(
            "an applying session must carry its proposal",
            details={"reason": _REASON_APPLY_NOT_ALLOWED},
        )
    return IntakeSession(
        session_id=session.session_id,
        created_by=session.created_by,
        input_manifest_json=session.input_manifest_json,
        status=IntakeSessionStatus.REVIEW,
        version=session.version,
        proposal=session.proposal,
        source_revision_id=session.source_revision_id,
        ai_run_id=None,
        resume_status=None,
        ai_run_audit=session.ai_run_audit,
        proposal_ai_run_audit=session.proposal_ai_run_audit,
        input_text=session.input_text,
        created_at=session.created_at,
        updated_at=session.updated_at,
    )


def _bound_media_ids(proposal: ProposalDraft) -> tuple[str, ...]:
    """按 Proposal 遍历顺序去重收集全部**已绑定**媒体 ID（hero + detail）。

    与 S3-03C ``compile._build_cleanup_refs`` 相同的遍历顺序（Style → Variant →
    hero → detail）；只含已采用（bound）媒体，不含 unused。顺序固定，媒体在
    后续读取/幂等 put 阶段按此顺序各处理一次。
    """
    collected: list[str] = []
    seen: set[str] = set()
    for style in proposal.styles:
        for variant in style.variants:
            for media_id in (*variant.hero_media_ids,
                             *variant.detail_media_ids):
                if media_id not in seen:
                    seen.add(media_id)
                    collected.append(media_id)
    return tuple(collected)


@dataclass(frozen=True, slots=True, repr=False)
class _VerifiedMedia:
    """已预检的采用媒体（不可变）：Proposal 顺序去重 ids + 内容 bytes + 事实表。

    预检成功后由同一对象承载缓存内容与事实，后续幂等 put 只消费本对象，不
    再触碰临时区。``repr`` 恒为 ``<redacted>``（不含 bytes/路径）。
    """

    ids: tuple[str, ...]
    content: dict[str, bytes]
    facts: dict[str, MediaFact]

    def __init__(
        self,
        *,
        ids: object,
        content: object,
        facts: object,
    ) -> None:
        if not isinstance(ids, tuple) or not isinstance(content, dict) \
                or not isinstance(facts, dict):
            raise _invalid("media", _REASON_REQUEST_INVALID,
                           "verified media inputs are invalid")
        for media_id in ids:
            if not isinstance(media_id, str) \
                    or media_id not in content or media_id not in facts:
                raise _invalid("media", _REASON_REQUEST_INVALID,
                               "verified media inputs are inconsistent")
        object.__setattr__(self, "ids", ids)
        object.__setattr__(self, "content", dict(content))
        object.__setattr__(self, "facts", dict(facts))

    def __repr__(self) -> str:
        return _redacted_repr(self)


# ---------------------------------------------------------------------------
# IntakeApplyService
# ---------------------------------------------------------------------------


class IntakeApplyService:
    """Intake 首次入库组合应用服务（固定流程见模块 docstring）。

    依赖全部为 Application Port/服务实例：

    - ``sessions``：``IntakeSessionRepository``。
    - ``executor``：既有 ``ProductApplyExecutor``（或同构 fake）。
    - ``recovery``：既有 ``MutationRecoveryService``（或同构 fake）。
    - ``media_blobs``：统一 ``MediaBlobRepository``。
    - ``temporary_storage``：``IntakeTemporaryStorage``。
    - ``product_types`` / ``product_keys`` / ``snapshot_factory``：S3-03C 注入
      Port（Product Type / product key allocator / Revision 快照工厂）。
    - ``maintenance_gate``：维护只读门禁等价 Port（operation
      ``product.apply``），真实对象为 ``application.system.MaintenanceWriteGate``。
    - ``clock``：显式时钟（aware UTC）。

    本服务**不导入**任何基础设施实现，不读取环境变量与路径；不复制既有
    执行器/恢复算法的锁、门禁、pending/finalize 语义。
    """

    __slots__ = (
        "_sessions",
        "_executor",
        "_recovery",
        "_media_blobs",
        "_temporary_storage",
        "_product_types",
        "_product_keys",
        "_snapshot_factory",
        "_maintenance_gate",
        "_clock",
    )

    def __init__(
        self,
        *,
        sessions: IntakeSessionRepository,
        executor: IntakeProductApplyExecutor,
        recovery: IntakeRecoveryService,
        media_blobs: MediaBlobRepository,
        temporary_storage: IntakeTemporaryStorage,
        product_types: ProductTypeResolver,
        product_keys: ProductKeyAllocator,
        snapshot_factory: SnapshotFactory,
        maintenance_gate: Any,
        clock: IntakeClock,
    ) -> None:
        _require_dependency(sessions, IntakeSessionRepository, "sessions")
        _require_dependency(executor, IntakeProductApplyExecutor, "executor")
        _require_dependency(recovery, IntakeRecoveryService, "recovery")
        _require_dependency(media_blobs, MediaBlobRepository, "media_blobs")
        _require_dependency(
            temporary_storage, IntakeTemporaryStorage, "temporary_storage")
        _require_dependency(product_types, ProductTypeResolver, "product_types")
        _require_dependency(product_keys, ProductKeyAllocator, "product_keys")
        _require_dependency(snapshot_factory, SnapshotFactory, "snapshot_factory")
        _require_dependency(maintenance_gate, _WriteGatePort, "maintenance_gate")
        _require_dependency(clock, IntakeClock, "clock")
        self._sessions = sessions
        self._executor = executor
        self._recovery = recovery
        self._media_blobs = media_blobs
        self._temporary_storage = temporary_storage
        self._product_types = product_types
        self._product_keys = product_keys
        self._snapshot_factory = snapshot_factory
        self._maintenance_gate = maintenance_gate
        self._clock = clock

    # ------------------------------------------------------------ execute

    def execute(self, command: IntakeApplyCommand) -> IntakeApplyResult:
        """执行一次 Intake Apply（首次 / APPLYING 重试 / APPLIED 重放）。

        capability、幂等键、明显非法输入与维护只读门禁在**任何 Session IO 前**
        判定；随后按 Session 状态分派（REVIEW / APPLYING / APPLIED）。返回
        终态 ``IntakeApplyResult``；阻断/冲突/漂移抛稳定 commerce-ops 错误，
        保留 APPLYING 与全部临时资料（APPLIED 重放失败只可能留下
        ``cleanup_warning``，正式结果不回滚）。
        """
        if not isinstance(command, IntakeApplyCommand):
            raise _invalid("command", _REASON_REQUEST_INVALID,
                           "command must be an IntakeApplyCommand")
        self._require_product_write(command.context)
        self._require_idempotency_key(command.context)
        self._maintenance_gate.require_write_allowed(
            command.context, PRODUCT_APPLY_OPERATION)
        session = self._sessions.get(command.session_id)
        if session is None:
            raise NotFoundError(
                "no intake session found for the requested session_id",
                details={"field": "session_id",
                         "reason": _REASON_SESSION_NOT_FOUND},
            )
        if session.status is IntakeSessionStatus.REVIEW:
            self._require_version(session, command.expected_version)
            return self._apply_from_review(command, session)
        if session.status is IntakeSessionStatus.APPLYING:
            self._require_version(session, command.expected_version)
            return self._apply_applying_retry(command, session)
        if session.status is IntakeSessionStatus.APPLIED:
            return self._replay_applied(command, session)
        raise InvalidStateError(
            "this session state does not allow an intake apply",
            details={"reason": _REASON_APPLY_NOT_ALLOWED},
        )

    # ------------------------------------------------------------ REVIEW

    def _apply_from_review(
        self, command: IntakeApplyCommand, session: IntakeSession,
    ) -> IntakeApplyResult:
        """首次 REVIEW 路径（§7.3 固定顺序；媒体预检失败零写入）。"""
        prepared = self._compile(command, session)
        media = self._read_and_verify_media(command, session)
        plan_sha = compute_intake_apply_plan_sha256(prepared)
        at = self._clocked_time(at_least=session.updated_at)
        applying = begin_apply(
            session,
            mutation_id=command.mutation_id,
            idempotency_key=command.context.idempotency_key,
            product_key=prepared.product_key,
            revision_id=prepared.revision_id,
            hero_version_id=prepared.hero_version_id,
            apply_plan_sha256=plan_sha,
            at=at,
        )
        try:
            self._sessions.save(applying, expected_version=session.version)
        except ConflictError:
            # 并发同请求 CAS：只允许重读并接受同一计划身份的 APPLYING / APPLIED，
            # 不覆盖并发状态。
            adopted = self._adopt_checkpoint_after_conflict(
                command, prepared, plan_sha)
            if adopted.status is IntakeSessionStatus.APPLIED:
                # 并发写者已把**同计划** Session 落为 APPLIED：不再执行 Blob /
                # executor / mark_applied，直接进入 APPLIED 清理收尾。
                return self._applied_cleanup_phase(adopted)
            applying = adopted
        return self._complete_apply(prepared, media, applying, plan_sha)

    def _adopt_checkpoint_after_conflict(
        self,
        command: IntakeApplyCommand,
        prepared: PreparedIntakeApply,
        plan_sha: str,
    ) -> IntakeSession:
        """begin CAS 竞争失败后重读并接受同身份检查点（APPLYING）或终态（APPLIED）。

        返回 APPLYING 会话（供共同提交流程继续）或已核验的 APPLIED 会话（调用方
        直接进入清理收尾）。存储侧必须已以**同一** mutation/计划身份推进（含
        ``apply_plan_sha256``）；否则原样抛回冲突，绝不覆盖并发状态。
        """
        stored = self._sessions.get(command.session_id)
        if stored is None:
            raise NotFoundError(
                "the intake session vanished during the apply",
                details={"field": "session_id",
                         "reason": _REASON_SESSION_NOT_FOUND},
            )
        if stored.status is IntakeSessionStatus.APPLYING:
            self._require_matching_checkpoint(
                stored, prepared, plan_sha,
                mutation_id=command.mutation_id,
                idempotency_key=command.context.idempotency_key)
            return stored
        if stored.status is IntakeSessionStatus.APPLIED:
            self._require_applied_identity(
                stored,
                mutation_id=command.mutation_id,
                idempotency_key=command.context.idempotency_key,
                product_key=prepared.product_key,
                revision_id=prepared.revision_id,
                hero_version_id=prepared.hero_version_id,
                apply_plan_sha256=plan_sha)
            # 已由并发方完成终态；本调用只做 APPLIED 清理收尾。
            return stored
        raise ConflictError(
            "the intake session moved to a conflicting state during the apply",
            details={"reason": _REASON_APPLIED_CONFLICT},
        )

    # ------------------------------------------------------------ APPLYING

    def _apply_applying_retry(
        self, command: IntakeApplyCommand, session: IntakeSession,
    ) -> IntakeApplyResult:
        """APPLYING 崩溃重试（§7.2/§7.3）。

        先用持久身份核对 mutation/idempotency 与已保存 product/revision/hero
        身份（错误身份在任何正式写入前拒绝，**不调用原 allocator**）；随后用
        固定 allocator + 不可变 REVIEW 投影重建同一计划并逐字节核对检查点哈希。
        """
        self._require_retry_identity(command, session)
        # 正式计划身份（revision/hero）必须在调用原 allocator / 编译前与检查点一致。
        self._require_formal_plan_identity(command, session)
        projection = _review_projection(session)
        fixed_keys = _FixedProductKeyAllocator(session.product_key)
        prepared = self._compile(command, projection, product_keys=fixed_keys)
        if prepared.mutation_id != session.mutation_id \
                or prepared.product_key != session.product_key \
                or prepared.revision_id != session.revision_id \
                or prepared.hero_version_id != session.hero_version_id:
            raise ConflictError(
                "the rebuilt apply plan identity must equal the checkpoint",
                details={"reason": _REASON_APPLY_IDENTITY_MISMATCH},
            )
        plan_sha = compute_intake_apply_plan_sha256(prepared)
        if plan_sha != session.apply_plan_sha256:
            raise ConflictError(
                "the rebuilt apply plan hash drifted from the checkpoint",
                details={"reason": _REASON_APPLY_PLAN_DRIFT},
            )
        media = self._read_and_verify_media(command, session)
        return self._complete_apply(prepared, media, session, plan_sha)

    def _require_retry_identity(
        self, command: IntakeApplyCommand, session: IntakeSession,
    ) -> None:
        """APPLYING/APPLIED 重试的 mutation/idempotency 身份核对（fail-closed）。"""
        if command.mutation_id != session.mutation_id \
                or command.context.idempotency_key != session.apply_idempotency_key:
            raise ConflictError(
                "the apply retry must reuse the frozen mutation and "
                "idempotency identity",
                details={"reason": _REASON_APPLY_IDENTITY_MISMATCH},
            )

    @staticmethod
    def _require_formal_plan_identity(
        command: IntakeApplyCommand, session: IntakeSession,
    ) -> None:
        """重试/重放命令的 identity_plan 正式身份（revision/hero）必须等于持久
        冻结计划身份；不一致在任何写入/清理前拒绝（APPLIED 重放同样适用）。"""
        if command.identity_plan.revision_id != session.revision_id \
                or command.identity_plan.hero_version_id != session.hero_version_id:
            raise ConflictError(
                "the apply retry must reuse the frozen plan identity",
                details={"field": "identity_plan",
                         "reason": _REASON_APPLY_IDENTITY_MISMATCH},
            )

    # ------------------------------------------------------------ 共同完成

    def _complete_apply(
        self,
        prepared: PreparedIntakeApply,
        media: _VerifiedMedia,
        applying: IntakeSession,
        plan_sha: str,
    ) -> IntakeApplyResult:
        """APPLYING 之后共同流程：幂等 put 媒体 → executor（含定向 recovery）→
        按结果 CAS APPLIED + 清理。

        ``applying`` 为已持久化的 APPLYING 会话（REVIEW 路径为本进程 CAS 的
        结果或并发 CAS 竞争后的重读；APPLYING 路径为本次读到的会话）。
        """
        self._put_verified_media(media)
        request = self._with_gallery_facts(prepared.apply_request, media)
        result = self._run_product_apply(request)
        if result.status is not MutationStatus.COMPLETED:
            # NEEDS_REVIEW（重放/恢复后）：保留 APPLYING 与全部临时资料。
            return self._needs_review_result(applying)
        if result.product_key != prepared.product_key \
                or result.revision_id != prepared.revision_id:
            raise InvalidStateError(
                "the product apply result identity must equal the plan identity",
                details={"reason": _REASON_APPLY_IDENTITY_MISMATCH},
            )
        applied = self._mark_applied(applying, prepared, plan_sha)
        return self._applied_cleanup_phase(applied)

    # ------------------------------------------------------------ executor

    @staticmethod
    def _with_gallery_facts(
        request: ProductApplyRequest, media: _VerifiedMedia,
    ) -> ProductApplyRequest:
        hero = request.initial_hero_version_intent
        if hero is None:
            return request
        facts: list[GalleryAssetFact] = []
        seen: set[str] = set()
        for media_id in media.ids:
            fact = media.facts[media_id]
            if fact.sha256 in seen:
                continue
            if fact.image_format is None or fact.width is None or fact.height is None:
                raise InvalidStateError(
                    "a bound media fact is incomplete",
                    details={"reason": "media_fact_incomplete"},
                )
            facts.append(GalleryAssetFact(
                sha256=fact.sha256,
                basename=fact.filename,
                image_format=fact.image_format,
                width=fact.width,
                height=fact.height,
                byte_size=len(media.content[media_id]),
            ))
            seen.add(fact.sha256)
        return replace(
            request,
            initial_hero_version_intent=replace(hero, gallery_assets=tuple(facts)),
        )

    def _run_product_apply(
        self, request: ProductApplyRequest,
    ) -> ProductApplyResult:
        """调用既有 ProductApplyExecutor；pending_recovery_required 时只允许经
        既有 ``recover_one`` 后再让**同一 executor** 严格重放。"""
        try:
            return self._executor.execute(request)
        except InvalidStateError as exc:
            if exc.details.get("reason") != _PENDING_RECOVERY_REASON:
                raise
        # journal pending：定向 recovery（只调用既有 recover_one），随后严格重放。
        self._recovery.recover_one(request.mutation_id)
        return self._executor.execute(request)

    # ------------------------------------------------------------ 终态与清理

    def _mark_applied(
        self,
        applying: IntakeSession,
        prepared: PreparedIntakeApply,
        plan_sha: str,
    ) -> IntakeSession:
        """Product COMPLETED 后把同一 Session CAS 为 APPLIED。

        CAS 竞争只接受同 mutation/计划身份的持久 APPLIED（重读后收尾清理），
        不覆盖并发状态。``plan_sha`` 用于防御核对（mark_applied 内部已核对
        product/revision 身份，与检查点一致）。
        """
        at = self._clocked_time(at_least=applying.updated_at)
        applied = mark_applied(
            applying,
            product_key=prepared.product_key,
            revision_id=prepared.revision_id,
            at=at,
        )
        if applying.apply_plan_sha256 != plan_sha:
            raise ConflictError(
                "the apply plan hash drifted from the checkpoint",
                details={"reason": _REASON_APPLY_PLAN_DRIFT},
            )
        try:
            self._sessions.save(applied, expected_version=applying.version)
        except ConflictError:
            stored = self._sessions.get(prepared.session_id)
            if stored is None:
                raise NotFoundError(
                    "the intake session vanished during the apply",
                    details={"field": "session_id",
                             "reason": _REASON_SESSION_NOT_FOUND},
                )
            if stored.status is not IntakeSessionStatus.APPLIED:
                raise ConflictError(
                    "the intake session moved to a conflicting state; "
                    "not overwriting it",
                    details={"reason": _REASON_APPLIED_CONFLICT},
                )
            self._require_applied_identity(
                stored,
                mutation_id=prepared.mutation_id,
                idempotency_key=prepared.apply_request.context.idempotency_key,
                product_key=prepared.product_key,
                revision_id=prepared.revision_id,
                hero_version_id=prepared.hero_version_id,
                apply_plan_sha256=plan_sha)
            return stored
        return applied

    def _applied_cleanup_phase(self, applied: IntakeSession) -> IntakeApplyResult:
        """APPLIED 后收尾：先单独 CAS 清空 input_text（成功）再 best-effort
        ``cleanup_session`` 整个 Intake 临时命名空间。

        纯清理阶段（durable APPLIED 已确认后）的任何失败——时钟、状态机构造、
        文本 CAS 冲突、存储/重读异常——**不把结果变成失败**：统一返回原已确认
        APPLIED 身份 + ``cleanup_warning=True``，且未确认文本清空成功前**不删除**
        临时资料；后续重放（APPLIED 重试）可再次清理。文本 CAS 竞争时只接受经
        完整身份核对（session/mutation/idempotency/product/revision/hero/plan
        hash 全部一致）且已清空的持久 APPLIED；不一致时不得清理、不得覆盖、
        不得返回对方身份。
        """
        if applied.status is not IntakeSessionStatus.APPLIED:
            raise InvalidStateError(
                "the cleanup phase requires an APPLIED session",
                details={"reason": _REASON_APPLY_NOT_ALLOWED},
            )
        session = applied
        if session.input_text is not None:
            try:
                at = self._clocked_time(at_least=session.updated_at)
                cleared = clear_input_text(session, at=at)
                self._sessions.save(cleared, expected_version=session.version)
            except ConflictError:
                # 文本 CAS 竞争：只接受同完整身份且已清空的持久 APPLIED。
                stored = self._reread_after_clear_conflict(session)
                if stored is None:
                    return self._finalize_result(session, cleanup_warning=True)
                session = stored
            except Exception:
                # 时钟/状态机/存储异常：durable APPLIED 不因纯清理失败变失败。
                return self._finalize_result(session, cleanup_warning=True)
            else:
                session = cleared
        return self._finalize_result(
            session, self._cleanup_namespace(session.session_id))

    def _reread_after_clear_conflict(
        self, original: IntakeSession,
    ) -> IntakeSession | None:
        """文本 CAS 冲突后的安全重读：只接受与 ``original`` 完整身份一致
        （含 plan hash）且已清空的持久 APPLIED；否则返回 None（不清理、不覆盖、
        不返回对方身份）。"""
        try:
            stored = self._sessions.get(original.session_id)
        except Exception:
            return None
        if stored is None \
                or stored.status is not IntakeSessionStatus.APPLIED \
                or not self._same_applied_identity(stored, original) \
                or stored.input_text is not None:
            return None
        return stored

    def _finalize_result(
        self, applied: IntakeSession, cleanup_warning: bool,
    ) -> IntakeApplyResult:
        """由持久 APPLIED 会话冻结身份构造结果（不携带正文/路径/bytes）。"""
        if applied.status is not IntakeSessionStatus.APPLIED \
                or applied.product_key is None or applied.revision_id is None \
                or applied.hero_version_id is None or applied.mutation_id is None:
            raise InvalidStateError(
                "an applied session must carry its frozen apply identity",
                details={"reason": _REASON_APPLY_NOT_ALLOWED},
            )
        return IntakeApplyResult(
            session_id=applied.session_id,
            status=IntakeApplyResultStatus.APPLIED,
            product_key=applied.product_key,
            revision_id=applied.revision_id,
            hero_version_id=applied.hero_version_id,
            mutation_id=applied.mutation_id,
            cleanup_warning=cleanup_warning,
        )

    def _cleanup_namespace(self, session_id: str) -> bool:
        """best-effort 清理整个 Session 临时命名空间；失败返回 warning（不抛）。"""
        try:
            self._temporary_storage.cleanup_session(session_id)
        except Exception:
            return True
        return False

    def _needs_review_result(self, applying: IntakeSession) -> IntakeApplyResult:
        """Product Apply 落入 needs_review：Session 保持 APPLYING，返回
        needs_review 结果（冻结身份 + ``cleanup_warning=False``）。"""
        if applying.status is not IntakeSessionStatus.APPLYING \
                or applying.product_key is None or applying.revision_id is None \
                or applying.hero_version_id is None or applying.mutation_id is None:
            raise InvalidStateError(
                "an applying session must carry its frozen apply identity",
                details={"reason": _REASON_APPLY_NOT_ALLOWED},
            )
        return IntakeApplyResult(
            session_id=applying.session_id,
            status=IntakeApplyResultStatus.NEEDS_REVIEW,
            product_key=applying.product_key,
            revision_id=applying.revision_id,
            hero_version_id=applying.hero_version_id,
            mutation_id=applying.mutation_id,
            cleanup_warning=False,
        )

    # ------------------------------------------------------------ APPLIED

    def _replay_applied(
        self, command: IntakeApplyCommand, session: IntakeSession,
    ) -> IntakeApplyResult:
        """APPLIED 幂等重放（§7.2/§7.3）。

        只核对 capability（已前置）、mutation/idempotency 与持久正式身份
        （revision/hero；经 identity_plan 显式携带）然后重试文本/命名空间清理并
        返回原正式身份。**不重新编译、不读/写媒体 Blob、不执行 Product Apply、
        不分配新身份**（本路径不接触 compile/executor/allocator/blob）；错误
        正式身份在任何清理前拒绝。
        """
        self._require_retry_identity(command, session)
        self._require_formal_plan_identity(command, session)
        return self._applied_cleanup_phase(session)

    # ------------------------------------------------------------ 共享门禁

    def _require_product_write(self, context: ExecutionContext) -> None:
        """capability PRODUCT_WRITE 在 Session IO 前判定（Viewer 不得 APPLYING）。"""
        if not context.has_capability(Capability.PRODUCT_WRITE):
            raise PermissionDeniedError(
                "actor lacks the product.write capability",
                details={"reason": _REASON_PRODUCT_WRITE_REQUIRED},
            )

    @staticmethod
    def _require_idempotency_key(context: ExecutionContext) -> None:
        """幂等键缺失/非法在任何 IO 前拒绝（幂等键只取自 ExecutionContext）。"""
        if context.idempotency_key is None:
            raise InvalidArgumentError(
                "an intake apply requires an explicit idempotency key",
                details={"field": "idempotency_key",
                         "reason": _REASON_IDEMPOTENCY_KEY_MISSING},
            )

    @staticmethod
    def _require_version(session: IntakeSession, expected_version: int) -> None:
        """REVIEW/APPLYING 路径读取即核对 expected_version（漂移即冲突）。"""
        if session.version != expected_version:
            raise ConflictError(
                "the intake session version drifted from the expected version",
                details={"reason": _REASON_VERSION_MISMATCH},
            )

    def _require_matching_checkpoint(
        self,
        stored: IntakeSession,
        prepared: PreparedIntakeApply,
        plan_sha: str,
        *,
        mutation_id: str,
        idempotency_key: str,
    ) -> None:
        """并发 APPLYING 检查点必须与本计划完全一致（fail-closed，不覆盖）。"""
        if stored.mutation_id != mutation_id \
                or stored.apply_idempotency_key != idempotency_key \
                or stored.product_key != prepared.product_key \
                or stored.revision_id != prepared.revision_id \
                or stored.hero_version_id != prepared.hero_version_id \
                or stored.apply_plan_sha256 != plan_sha:
            raise ConflictError(
                "the persisted applying checkpoint conflicts with this plan",
                details={"reason": _REASON_APPLIED_CONFLICT},
            )

    @staticmethod
    def _require_applied_identity(
        stored: IntakeSession,
        *,
        mutation_id: str,
        idempotency_key: str,
        product_key: str,
        revision_id: str,
        hero_version_id: str,
        apply_plan_sha256: str,
    ) -> None:
        """并发 CAS 后只接受同一 mutation/计划身份（含 ``apply_plan_sha256``）的
        持久 APPLIED（不得覆盖并发状态、不得对另一计划清理/返回其身份）。"""
        if not IntakeApplyService._same_applied_identity_fields(
            stored,
            mutation_id=mutation_id,
            idempotency_key=idempotency_key,
            product_key=product_key,
            revision_id=revision_id,
            hero_version_id=hero_version_id,
            apply_plan_sha256=apply_plan_sha256,
        ):
            raise ConflictError(
                "the persisted applied identity conflicts with this plan",
                details={"reason": _REASON_APPLIED_CONFLICT},
            )

    @staticmethod
    def _same_applied_identity(stored: IntakeSession, original: IntakeSession) -> bool:
        """两个 APPLIED 会话是否携带同一完整冻结身份（含 plan hash）。"""
        if stored.status is not IntakeSessionStatus.APPLIED \
                or original.status is not IntakeSessionStatus.APPLIED:
            return False
        return IntakeApplyService._same_applied_identity_fields(
            stored,
            mutation_id=original.mutation_id or "",
            idempotency_key=original.apply_idempotency_key or "",
            product_key=original.product_key or "",
            revision_id=original.revision_id or "",
            hero_version_id=original.hero_version_id or "",
            apply_plan_sha256=original.apply_plan_sha256 or "",
        ) and stored.session_id == original.session_id

    @staticmethod
    def _same_applied_identity_fields(
        stored: IntakeSession,
        *,
        mutation_id: str,
        idempotency_key: str,
        product_key: str,
        revision_id: str,
        hero_version_id: str,
        apply_plan_sha256: str,
    ) -> bool:
        return (
            stored.mutation_id == mutation_id
            and stored.apply_idempotency_key == idempotency_key
            and stored.product_key == product_key
            and stored.revision_id == revision_id
            and stored.hero_version_id == hero_version_id
            and stored.apply_plan_sha256 == apply_plan_sha256
        )

    # ------------------------------------------------------------ 编译 / 媒体

    def _compile(
        self,
        command: IntakeApplyCommand,
        session: IntakeSession,
        *,
        product_keys: ProductKeyAllocator | None = None,
    ) -> PreparedIntakeApply:
        """纯 compile（首次用原 allocator；APPLYING 重试用固定 allocator）。"""
        request = IntakeCompileRequest(
            session=session,
            mutation_id=command.mutation_id,
            context=command.context,
            identity_plan=command.identity_plan,
            media_facts=command.media_facts,
            warnings_confirmed=command.warnings_confirmed,
            change_reason=command.change_reason,
        )
        return compile_intake_apply(
            request=request,
            product_types=self._product_types,
            product_keys=product_keys
            if product_keys is not None else self._product_keys,
            snapshot_factory=self._snapshot_factory,
        )

    def _read_and_verify_media(
        self,
        command: IntakeApplyCommand,
        session: IntakeSession,
    ) -> _VerifiedMedia:
        """预检全部已采用媒体：按 Proposal 顺序去重、从临时区**各读取一次**，
        以实际 bytes 重算 SHA-256 并与 ``MediaFact.sha256`` 严格核对。

        任一缺失/类型违约/哈希不符都在 CAS/Blob/Product 零写入时抛稳定错误
        （REVIEW 路径此时尚未 CAS；APPLYING 路径保留 APPLYING 供重试）。
        """
        proposal = session.proposal
        if proposal is None:
            raise InvalidStateError(
                "an applyable session must carry its proposal",
                details={"reason": _REASON_APPLY_NOT_ALLOWED},
            )
        facts: dict[str, MediaFact] = {
            fact.media_id: fact for fact in command.media_facts}
        content: dict[str, bytes] = {}
        # compile 已保证每个绑定媒体 id 都能在事实表唯一解析；此处按顺序读取。
        ids = _bound_media_ids(proposal)
        for media_id in ids:
            blob = self._read_media(session.session_id, media_id)
            fact = facts[media_id]
            computed = hashlib.sha256(blob).hexdigest()
            if computed != fact.sha256:
                raise InvalidStateError(
                    "the temporary media content does not match its declared "
                    "sha256",
                    details={"field": media_id,
                             "reason": _REASON_MEDIA_HASH_MISMATCH},
                )
            content[media_id] = blob
        return _VerifiedMedia(ids=ids, content=content, facts=facts)

    def _read_media(self, session_id: str, media_id: str) -> bytes:
        """临时区单次读取 + 类型违约 fail-closed（不回显路径/文件名/bytes）。"""
        try:
            blob = self._temporary_storage.read_media(session_id, media_id)
        except Exception as exc:
            if isinstance(exc, (InvalidArgumentError, NotFoundError,
                                InvalidStateError, ConfigurationError,
                                ConflictError)):
                raise
            raise ConfigurationError(
                "the temporary media read failed",
                details={"reason": _REASON_MEDIA_INVALID_TYPE},
            ) from exc
        if blob is None:
            raise InvalidStateError(
                "a bound temporary media is missing",
                details={"reason": _REASON_MEDIA_MISSING},
            )
        if not isinstance(blob, bytes):
            raise ConfigurationError(
                "the temporary media storage returned a non-bytes value",
                details={"reason": _REASON_MEDIA_INVALID_TYPE},
            )
        return blob

    def _put_verified_media(self, media: _VerifiedMedia) -> None:
        """只把已预检并缓存的采用媒体按 Proposal 顺序幂等 put 到统一 Blob
        Repository；返回哈希必须与事实一致（存储违约保留 APPLYING 供重试）。"""
        for media_id in media.ids:
            blob = media.content[media_id]
            fact = media.facts[media_id]
            stored_sha = self._blob_put(blob)
            if stored_sha != fact.sha256:
                raise ConfigurationError(
                    "the media blob repository returned a hash that conflicts "
                    "with the media fact",
                    details={"reason": _REASON_MEDIA_BLOB_HASH_MISMATCH},
                )

    def _blob_put(self, blob: bytes) -> str:
        """幂等 put 到统一 Blob Repository（内容寻址）；返回计算哈希。"""
        try:
            stored_sha = self._media_blobs.put(blob)
        except Exception as exc:
            if isinstance(exc, (InvalidArgumentError, NotFoundError,
                                InvalidStateError, ConfigurationError,
                                ConflictError)):
                raise
            raise ConfigurationError(
                "the media blob write failed",
                details={"reason": _REASON_MEDIA_BLOB_FAILURE},
            ) from exc
        if not isinstance(stored_sha, str):
            raise ConfigurationError(
                "the media blob repository must return a sha256 string",
                details={"reason": _REASON_MEDIA_BLOB_HASH_MISMATCH},
            )
        return stored_sha

    def _clocked_time(self, *, at_least: datetime | None = None) -> datetime:
        """显式时钟读取 + 校验：aware；不早于 ``at_least``（会话时间线单调）。

        非 datetime / naive / 早于会话 updated_at / 抛错一律转稳定
        ``ConfigurationError``（绝不伪造 transition 时间）。
        """
        try:
            value = self._clock.now()
        except Exception as exc:
            raise ConfigurationError(
                "the intake apply clock failed",
                details={"reason": _REASON_CLOCK_FAILURE},
            ) from exc
        if not isinstance(value, datetime):
            raise ConfigurationError(
                "the intake apply clock must return a datetime",
                details={"reason": _REASON_CLOCK_INVALID_TYPE},
            )
        if value.tzinfo is None or value.utcoffset() is None:
            raise ConfigurationError(
                "the intake apply clock must return a timezone-aware datetime",
                details={"reason": _REASON_CLOCK_NAIVE},
            )
        if at_least is not None and value < at_least:
            raise ConfigurationError(
                "the intake apply clock must not move backwards across "
                "session transitions",
                details={"reason": _REASON_CLOCK_TIMELINE},
            )
        return value


# ---------------------------------------------------------------------------
# 模块级辅助
# ---------------------------------------------------------------------------


def _require_dependency(value: object, protocol: type, field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID,
                       f"the service requires a {field} dependency")


@runtime_checkable
class _WriteGatePort(Protocol):
    """维护只读门禁最小消费面（与既有 ``MutationWriteGate`` 结构等价）。"""

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        """判定当前持久运行模式是否允许该写操作；不允许抛稳定错误。"""
        ...
