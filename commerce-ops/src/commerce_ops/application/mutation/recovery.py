"""确定性恢复决策（S1-04A + S1-04C0，V2 设计 4.1 / 6.2）。

S1-04A 冻结**纯恢复决策合同**，S1-04C0 追加**完成态 Audit 恢复证据**：本模块无
IO、无锁、无执行器、无时钟、无路径知识。崩溃恢复的「读取持久事实」由后续 S1-04D
恢复服务完成；本模块只对一次性收集到的事实做确定性分类。

- ``RecoveryFacts``：一次恢复扫描的持久证据 —— journal 记录、**MutationIntent**
  （与 pending journal 一并持久化的确定性意图快照）、暂存 artifact、权威 Revision
  快照、Revision 元数据，以及**完成 Audit 事件**（S1-04C0；复用 S1-01 / S1-01b
  已校验冻结 DTO、本包 ``MutationIntent`` 与 S1-05A ``AuditEvent``，缺失为 None）。
  只表达「存在性与身份/哈希/关联」事实，不执行任何 IO；构造拒绝路径 /
  Repository / 任意对象。
- ``RecoveryAction``：可证明的有限恢复动作（``resume_commit`` /
  ``mark_completed`` / ``mark_needs_review``）。
- ``RecoveryDecision``：决策结果 = 动作 + 稳定、非敏感的 reason code。
- ``decide_recovery(facts)``：无副作用纯函数。

**为什么需要 intent**：``StagedRevisionArtifact`` 只携带 payload_ref / 身份 / 哈希，
不携带 revision_number、parent、actor/source/request_id、change_reason、
restored_from；没有 intent，``resume_commit``（重跑 promote + 写 Revision 元数据 +
审计）无法确定性重建 ``RevisionMetadata`` / 完成 Audit。因此只有 **journal ↔
intent ↔ staged ↔ authority / metadata ↔ audit** 的 mutation / operation /
idempotency / 身份 / hash / 元数据内容字段 / 完成审计事件全部一致时才允许
``resume_commit`` 或 ``mark_completed``；缺 intent 或任一证据缺失 / 冲突 / 未知
组合一律 ``mark_needs_review``。相同输入恒得相同决策（不读时钟、不依赖调用次数）。

**完成态边界（S1-04C0 冻结）**：一次 Mutation 只有权威 Revision、Revision 元数据
与完成 Audit 事件三者齐备且逐字段一致才算 durable；``metadata`` 完整但完成
Audit 缺失时只能 ``resume_commit/audit_pending``（恢复服务依
``build_completion_audit_event`` 补齐审计后完成），**绝不直接
``mark_completed``**。完成 Audit 出现在 authority/metadata 之前（审计早到）或与
intent/journal 确定性重建不一致均属冲突证据，只能 ``mark_needs_review``。完成
Audit 的确定性重建规则见 ``.audit.build_completion_audit_event``（本包 S1-04C0）。

**恢复时间锚（冻结规则）**：``MutationIntent`` 不保存 ``created_at`` —— pending
``MutationJournalRecord.created_at`` 是恢复可重建的 revision 创建时间；存在
metadata 时要求 ``RevisionMetadata.created_at == journal.created_at``（后续执行器
落 Revision 元数据时必须使用 journal 的创建时间），完成 Audit 的 ``occurred_at``
同样固定等于 ``journal.created_at``。intent + journal 合起来才覆盖恢复重建
RevisionMetadata / Audit 所需的全部确定性信息（含时间）。

决策前提：``facts.journal`` 必须存在且为 PENDING（恢复服务只扫描 pending；非
pending 输入视为调用越界，抛 ``InvalidStateError``）。

稳定 reason code（追加须 Codex 审核）：

- ``resume_commit``：``ready_to_commit``（intent/staged 就绪，尚无权威产物）、
  ``metadata_pending``（权威内容已一致，Revision 元数据尚未落库）、
  ``audit_pending``（authority/metadata 已一致，完成 Audit 尚未落库）。
- ``mark_completed``：``durable_complete``（intent/staged/authority/metadata/audit
  全部一致，mutation 关联成立，只差 journal 标记）。
- ``mark_needs_review``：``intent_missing``、``missing_payload_ref``、
  ``mutation_mismatch``（journal↔intent mutation_id 不一致）、
  ``operation_mismatch``（journal↔intent operation 不一致）、
  ``idempotency_mismatch``（journal↔intent 幂等键不一致）、``staged_missing``、
  ``payload_ref_mismatch``、``staged_identity_mismatch``（暂存身份与 intent 不一致）、
  ``staged_hash_conflict``（暂存哈希与 intent 不一致）、
  ``authority_identity_mismatch``、``metadata_identity_mismatch``、
  ``authority_hash_conflict``、``metadata_hash_conflict``、
  ``metadata_mutation_mismatch``（元数据 mutation_id 与 intent/journal 不一致）、
  ``metadata_revision_mismatch``（元数据 revision_number 与 intent 不一致）、
  ``metadata_parent_mismatch``（元数据 parent_revision_id 与 intent 不一致）、
  ``metadata_actor_mismatch``（元数据 changed_by 与 intent.context.actor 不一致）、
  ``metadata_reason_mismatch``（元数据 change_reason 与 intent 不一致）、
  ``metadata_restore_mismatch``（元数据 restored_from_revision_id 与 intent 不一致）、
  ``metadata_created_at_mismatch``（元数据 created_at 与 journal.created_at 不一致）、
  ``authority_missing``（元数据存在但权威内容缺失）、
  ``audit_without_authority``（完成 Audit 出现在权威内容之前）、
  ``audit_without_metadata``（完成 Audit 出现在 Revision 元数据之前）、
  ``audit_event_id_mismatch``（审计 event_id 与确定性派生不一致）、
  ``audit_identity_mismatch``（审计 actor/request_id/triggered_by 与
  intent.context 不一致）、``audit_source_mismatch``（审计 source 与
  intent.context 不一致）、``audit_action_mismatch``（审计 action 与
  intent.operation 不一致）、``audit_object_mismatch``（审计
  object_type/object_id 与固定 mutation 身份不一致）、
  ``audit_result_mismatch``（审计 result/reason 不是完成态）、
  ``audit_time_mismatch``（审计 occurred_at 与 journal.created_at 不一致）、
  ``audit_summary_mismatch``（审计变更摘要与确定性重建不一致）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from ..audit import AuditEvent
from ..contracts import (
    InvalidArgumentError,
    InvalidStateError,
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    RevisionSnapshot,
    StagedRevisionArtifact,
)
from .audit import build_completion_audit_event
from .contracts import MutationIntent

# reason code 机器 token：小写字母开头，仅含 [a-z0-9_]，总长 <= 64。
_REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class RecoveryAction(StrEnum):
    """可证明的有限恢复动作（冻结三值；新增须 Codex 审核）。"""

    RESUME_COMMIT = "resume_commit"
    MARK_COMPLETED = "mark_completed"
    MARK_NEEDS_REVIEW = "mark_needs_review"


@dataclass(frozen=True, slots=True)
class RecoveryFacts:
    """一次恢复扫描的持久证据（不可变；成员均为已校验冻结 DTO 或 None）。

    由恢复服务（S1-04D）在**无锁只读**下收集：journal = 该 pending 记录；
    intent = 与该 journal 一并持久化的确定性意图快照；staged =
    ``get_staged(journal.payload_ref)``；authority = 按 intent/staged 身份
    ``get(product_key, revision_id)``；metadata = 按同一身份读取的 Revision
    元数据。任何缺失以 None 表达；本 DTO 不执行 IO。
    """

    journal: MutationJournalRecord | None = None
    intent: MutationIntent | None = None
    staged: StagedRevisionArtifact | None = None
    authority: RevisionSnapshot | None = None
    metadata: RevisionMetadata | None = None
    audit: AuditEvent | None = None

    def __post_init__(self) -> None:
        expected = (
            ("journal", MutationJournalRecord),
            ("intent", MutationIntent),
            ("staged", StagedRevisionArtifact),
            ("authority", RevisionSnapshot),
            ("metadata", RevisionMetadata),
            ("audit", AuditEvent),
        )
        for field, expected_type in expected:
            value = getattr(self, field)
            if value is not None and not isinstance(value, expected_type):
                raise InvalidArgumentError(
                    f"{field} must be a validated {expected_type.__name__} or None",
                    details={"field": field, "reason": "invalid_type"},
                )

    def __repr__(self) -> str:
        # 只表达存在性；authority 携带内容字节，audit 携带摘要，绝不进入 repr
        # （避免内容/身份泄漏）。
        present = []
        for field, expected_type in (
            ("journal", MutationJournalRecord),
            ("intent", MutationIntent),
            ("staged", StagedRevisionArtifact),
            ("authority", RevisionSnapshot),
            ("metadata", RevisionMetadata),
            ("audit", AuditEvent),
        ):
            value = getattr(self, field)
            present.append(f"{field}=<{expected_type.__name__}>" if value is not None else f"{field}=None")
        return f"RecoveryFacts({', '.join(present)})"


@dataclass(frozen=True, slots=True)
class RecoveryDecision:
    """恢复决策：有限动作 + 稳定非敏感 reason code（不可变）。"""

    action: RecoveryAction
    reason_code: str

    def __post_init__(self) -> None:
        if not isinstance(self.action, RecoveryAction):
            raise InvalidArgumentError(
                "action must be a RecoveryAction member",
                details={"field": "action", "reason": "invalid_action"},
            )
        if not isinstance(self.reason_code, str) or _REASON_CODE_RE.fullmatch(self.reason_code) is None:
            raise InvalidArgumentError(
                "reason_code must be a stable lowercase machine token",
                details={"field": "reason_code", "reason": "invalid_reason_code"},
            )


def _review(reason_code: str) -> RecoveryDecision:
    return RecoveryDecision(action=RecoveryAction.MARK_NEEDS_REVIEW, reason_code=reason_code)


def _resume(reason_code: str) -> RecoveryDecision:
    return RecoveryDecision(action=RecoveryAction.RESUME_COMMIT, reason_code=reason_code)


def _completed() -> RecoveryDecision:
    return RecoveryDecision(action=RecoveryAction.MARK_COMPLETED, reason_code="durable_complete")


def decide_recovery(facts: RecoveryFacts) -> RecoveryDecision:
    """对一组持久事实做确定性恢复决策（纯函数；无 IO、无副作用）。

    证据链：journal → intent（mutation/operation/idempotency 一致）→ intent →
    staged（payload 身份 + product/revision 身份 + 内容哈希一致）→ staged/intent →
    authority / metadata（product/revision 身份 + 哈希 + mutation / revision_number /
    parent / actor / reason / restore / created_at 逐项一致）→ 完成 Audit 证据
    （S1-04C0：存在性 + 与确定性重建逐字段一致）。intent 是恢复时重建
    RevisionMetadata / Audit 的唯一确定性来源：intent 缺失时即使其余证据看似完整
    也无法安全 resume 或 complete；metadata 的任意字段与 intent/journal 冲突同样只
    能 mark_needs_review，不得标记 durable_complete。

    完成态边界（S1-04C0 冻结）：authority/metadata 一致但**完成 Audit 缺失**只能
    ``resume_commit/audit_pending``，绝不直接 durable_complete；完成 Audit 出现在
    authority/metadata 之前（审计早到）或与 ``build_completion_audit_event`` 确定性
    重建不一致均只能 mark_needs_review。

    恢复时间锚（冻结规则）：metadata.created_at 与完成 Audit 的 occurred_at 都必须
    等于 journal.created_at；执行器以 pending journal 的创建时间作为恢复可重建的
    revision 创建时间。

    判定顺序固定（确定性）：journal 缺失/非 pending 抛错 → 缺 payload_ref →
    缺 intent → journal↔intent（mutation/operation/idempotency）→ 缺 staged →
    payload_ref 不一致 → staged↔intent（身份、哈希）→ authority/metadata 身份与
    哈希 → metadata 逐字段核对（mutation / revision_number / parent / actor /
    reason / restore / created_at）→ metadata 无 authority → 完成审计证据核对
    （无 authority / 无 metadata → event_id / 身份 / source / action / object /
    result / time / summary 逐字段）→ 组合分派（见模块 docstring）。
    """
    journal = facts.journal
    if journal is None:
        raise InvalidArgumentError(
            "recovery facts must include the pending journal record",
            details={"field": "journal", "reason": "missing"},
        )
    if journal.status is not MutationStatus.PENDING:
        raise InvalidStateError(
            "recovery decisions only apply to pending journals",
            details={"field": "journal.status", "reason": "not_pending"},
        )
    if journal.payload_ref is None:
        return _review("missing_payload_ref")
    intent = facts.intent
    if intent is None:
        # 缺 intent：无法确定性重建 RevisionMetadata / Audit，resume 不安全。
        return _review("intent_missing")
    if intent.mutation_id != journal.mutation_id:
        return _review("mutation_mismatch")
    if intent.operation != journal.operation:
        return _review("operation_mismatch")
    if intent.context.idempotency_key != journal.idempotency_key:
        return _review("idempotency_mismatch")

    staged = facts.staged
    if staged is None:
        # payload 证据缺失：无法证明 stage 曾为本 journal 落盘，fail-closed。
        return _review("staged_missing")
    if staged.payload_ref != journal.payload_ref:
        return _review("payload_ref_mismatch")
    if staged.product_key != intent.product_key or staged.revision_id != intent.revision_id:
        return _review("staged_identity_mismatch")
    if (
        staged.product_sha256 != intent.product_sha256
        or staged.media_manifest_sha256 != intent.media_manifest_sha256
    ):
        return _review("staged_hash_conflict")

    authority = facts.authority
    if authority is not None and (
        authority.product_key != intent.product_key or authority.revision_id != intent.revision_id
    ):
        return _review("authority_identity_mismatch")
    metadata = facts.metadata
    if metadata is not None and (
        metadata.product_key != intent.product_key or metadata.revision_id != intent.revision_id
    ):
        return _review("metadata_identity_mismatch")

    if authority is not None and (
        authority.product_sha256 != intent.product_sha256
        or authority.media_manifest_sha256 != intent.media_manifest_sha256
    ):
        # 权威侧已有同 key 但内容不同的 Revision —— 绝不覆盖。
        return _review("authority_hash_conflict")
    if metadata is not None:
        if (
            metadata.product_sha256 != intent.product_sha256
            or metadata.media_manifest_sha256 != intent.media_manifest_sha256
        ):
            return _review("metadata_hash_conflict")
        if metadata.mutation_id != intent.mutation_id:
            return _review("metadata_mutation_mismatch")
        if metadata.revision_number != intent.revision_number:
            return _review("metadata_revision_mismatch")
        if metadata.parent_revision_id != intent.parent_revision_id:
            return _review("metadata_parent_mismatch")
        if metadata.changed_by != intent.context.actor:
            return _review("metadata_actor_mismatch")
        if metadata.change_reason != intent.change_reason:
            return _review("metadata_reason_mismatch")
        if metadata.restored_from_revision_id != intent.restored_from_revision_id:
            return _review("metadata_restore_mismatch")
        if metadata.created_at != journal.created_at:
            # 恢复时间锚：Revision 创建时间必须等于 pending journal 的创建时间。
            return _review("metadata_created_at_mismatch")

    if metadata is not None and authority is None:
        # 元数据声称已提交但权威内容缺失：正常执行顺序（先 promote 文件后写
        # 元数据）不会产生该状态 —— 不变量被破坏，交人工复核。
        return _review("authority_missing")

    audit = facts.audit
    if audit is not None:
        # 完成审计是证据链最后一个落库产物：正常顺序 promote → metadata → audit，
        # 因此审计不可能先于权威内容 / Revision 元数据存在（早到即冲突）。
        if authority is None:
            return _review("audit_without_authority")
        if metadata is None:
            return _review("audit_without_metadata")
        # authority/metadata/audit 齐备：审计必须与 intent+journal 的确定性重建
        # 逐字段一致才 durable；任一字段时间/身份冲突都只能 needs_review。
        expected = build_completion_audit_event(intent, journal)
        if audit.event_id != expected.event_id:
            return _review("audit_event_id_mismatch")
        if (
            audit.actor != expected.actor
            or audit.request_id != expected.request_id
            or audit.triggered_by != expected.triggered_by
        ):
            return _review("audit_identity_mismatch")
        if audit.source != expected.source:
            return _review("audit_source_mismatch")
        if audit.action != expected.action:
            return _review("audit_action_mismatch")
        if audit.object_type != expected.object_type or audit.object_id != expected.object_id:
            return _review("audit_object_mismatch")
        if audit.result != expected.result or audit.reason != expected.reason:
            return _review("audit_result_mismatch")
        if audit.occurred_at != expected.occurred_at:
            return _review("audit_time_mismatch")
        if audit.change_summary != expected.change_summary:
            return _review("audit_summary_mismatch")
        # intent/staged/authority/metadata/audit 全部存在且一致、mutation 关联成立：
        # 只差把 pending journal 标记为 completed，不再写任何正式数据。
        return _completed()

    if authority is None:
        # intent/staged 就绪、权威侧尚无任何产物：可安全 resume（promote + 依
        # intent 重建元数据与审计 + journal 完成）。metadata 必为 None（上方已拦截
        # metadata-without-authority）。
        return _resume("ready_to_commit")
    if metadata is None:
        # 权威内容已一致、元数据尚未落库：resume 依 intent 幂等补齐元数据后完成。
        return _resume("metadata_pending")
    # authority/metadata 已一致但完成审计缺失：只能 resume 依 intent 补齐审计后
    # 完成（resume_commit/audit_pending），绝不直接 mark_completed。
    return _resume("audit_pending")
