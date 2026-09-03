"""确定性恢复决策（S1-04A，V2 设计 4.1 / 6.2）。

S1-04A 只冻结**纯恢复决策合同**：本模块无 IO、无锁、无执行器、无时钟、无路径知识。
崩溃恢复的「读取持久事实」由后续 S1-04D 恢复服务完成；本模块只对一次性收集到的
事实做确定性分类。

- ``RecoveryFacts``：一次恢复扫描的持久证据 —— journal 记录、暂存 artifact、
  权威 Revision 快照、Revision 元数据（复用 S1-01 / S1-01b 已校验冻结 DTO，
  缺失为 None）。只表达「存在性与身份/哈希」事实，不执行任何 IO；构造拒绝
  路径 / Repository / 任意对象。
- ``RecoveryAction``：可证明的有限恢复动作（``resume_commit`` /
  ``mark_completed`` / ``mark_needs_review``）。
- ``RecoveryDecision``：决策结果 = 动作 + 稳定、非敏感的 reason code。
- ``decide_recovery(facts)``：无副作用纯函数。只有 product / revision / mutation /
  payload / hash 证据**全部一致**时才允许 ``resume_commit`` 或 ``mark_completed``；
  缺失关键证据、身份冲突、哈希冲突或未知组合一律 ``mark_needs_review``。
  相同输入恒得相同决策（不读时钟、不依赖调用次数）。

决策前提：``facts.journal`` 必须存在且为 PENDING（恢复服务只扫描 pending；非
pending 输入视为调用越界，抛 ``InvalidStateError``）。

稳定 reason code（追加须 Codex 审核）：

- ``resume_commit``：``ready_to_commit``（仅暂存存在，尚无权威产物）、
  ``metadata_pending``（权威内容已一致，Revision 元数据尚未落库）。
- ``mark_completed``：``durable_complete``（staged/authority/metadata 全部一致，
  mutation 关联成立，只差 journal 标记）。
- ``mark_needs_review``：``missing_payload_ref``、``staged_missing``、
  ``payload_ref_mismatch``、``authority_identity_mismatch``、
  ``metadata_identity_mismatch``、``authority_hash_conflict``、
  ``metadata_hash_conflict``、``mutation_mismatch``、``authority_missing``。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from ..contracts import (
    InvalidArgumentError,
    InvalidStateError,
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    RevisionSnapshot,
    StagedRevisionArtifact,
)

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

    由恢复服务（S1-04D）在**无锁只读**下收集：journal = 该 pending 记录，
    staged = ``get_staged(journal.payload_ref)``，authority = 按 staged 身份
    ``get(product_key, revision_id)``，metadata = 按 staged 身份读取的
    Revision 元数据。任何缺失以 None 表达；本 DTO 不执行 IO。
    """

    journal: MutationJournalRecord | None = None
    staged: StagedRevisionArtifact | None = None
    authority: RevisionSnapshot | None = None
    metadata: RevisionMetadata | None = None

    def __post_init__(self) -> None:
        expected = (
            ("journal", MutationJournalRecord),
            ("staged", StagedRevisionArtifact),
            ("authority", RevisionSnapshot),
            ("metadata", RevisionMetadata),
        )
        for field, expected_type in expected:
            value = getattr(self, field)
            if value is not None and not isinstance(value, expected_type):
                raise InvalidArgumentError(
                    f"{field} must be a validated {expected_type.__name__} or None",
                    details={"field": field, "reason": "invalid_type"},
                )

    def __repr__(self) -> str:
        # 只表达存在性；authority 携带内容字节，绝不进入 repr（避免内容泄漏）。
        present = []
        for field, expected_type in (
            ("journal", MutationJournalRecord),
            ("staged", StagedRevisionArtifact),
            ("authority", RevisionSnapshot),
            ("metadata", RevisionMetadata),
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

    证据链：journal.payload_ref → staged（payload 身份）→ staged 的
    (product_key, revision_id) → authority / metadata（product/revision 身份）。
    staged 内容哈希是「本次 Mutation 的目标内容」；authority/metadata 必须与它
    一致才允许继续或完成；metadata.mutation_id 必须等于 journal.mutation_id 才
    允许认定「该修订由本 Mutation 产生」。

    判定顺序固定（确定性）：journal 缺失/非 pending 抛错 → 缺 payload_ref →
    缺 staged → payload_ref 不一致 → authority/metadata 身份不一致 → 哈希冲突 →
    mutation 冲突 → 组合分派（见模块 docstring 真值语义）。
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
    staged = facts.staged
    if staged is None:
        # payload 证据缺失：无法把 journal 映射到目标 (product_key, revision_id)，
        # 无法证明 authority/metadata 属于本 Mutation —— fail-closed。
        return _review("staged_missing")
    if staged.payload_ref != journal.payload_ref:
        return _review("payload_ref_mismatch")

    authority = facts.authority
    if authority is not None and (
        authority.product_key != staged.product_key or authority.revision_id != staged.revision_id
    ):
        return _review("authority_identity_mismatch")
    metadata = facts.metadata
    if metadata is not None and (
        metadata.product_key != staged.product_key or metadata.revision_id != staged.revision_id
    ):
        return _review("metadata_identity_mismatch")

    if authority is not None and (
        authority.product_sha256 != staged.product_sha256
        or authority.media_manifest_sha256 != staged.media_manifest_sha256
    ):
        # 权威侧已有同 key 但内容不同的 Revision —— 绝不覆盖。
        return _review("authority_hash_conflict")
    if metadata is not None:
        if (
            metadata.product_sha256 != staged.product_sha256
            or metadata.media_manifest_sha256 != staged.media_manifest_sha256
        ):
            return _review("metadata_hash_conflict")
        if metadata.mutation_id != journal.mutation_id:
            return _review("mutation_mismatch")

    if metadata is not None and authority is None:
        # 元数据声称已提交但权威内容缺失：正常执行顺序（先 promote 文件后写
        # 元数据）不会产生该状态 —— 不变量被破坏，交人工复核。
        return _review("authority_missing")

    if authority is None:
        # staged 存在、权威侧尚无任何产物：可安全 resume（promote + 元数据 +
        # journal 完成）。metadata 必为 None（上方已拦截 metadata-without-authority）。
        return _resume("ready_to_commit")
    if metadata is None:
        # 权威内容已一致、元数据尚未落库：resume 幂等补齐元数据后完成。
        return _resume("metadata_pending")
    # staged + authority + metadata 全部存在且一致、mutation 关联成立：
    # 只差把 pending journal 标记为 completed，不再写任何正式数据。
    return _completed()
