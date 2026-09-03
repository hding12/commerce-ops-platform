"""Mutation 完成态 Audit 恢复证据桥（S1-04C0，V2 设计 4.1 / 6.2 / 18.4）。

S1-04C0 冻结**完成态确定性 Audit 构造**：一次 Mutation 只有在权威 Revision、
Revision 元数据与对应的完成 Audit 事件全部落库后才是 durable。本模块提供从
``MutationIntent`` + pending ``MutationJournalRecord`` 确定性重建该完成 Audit 的
纯函数 ``build_completion_audit_event``；执行器（S1-04C）与恢复服务（S1-04D）
共用同一构造规则，保证「重放构造的事件」与「正式追加的事件」逐字节一致。

确定性规则（无 IO、无时钟、无路径/Repository 知识）：

- 事件身份（``event_id``）：由 ``mutation_id`` 与固定 purpose 经 SHA-256 稳定
  派生（``evt-`` + 小写 64 位十六进制），**不直接拼接动态标识**；同一
  mutation 恒得同一事件 ID，不同 mutation 不可能因字符串拼接产生歧义。
- 身份/来源：``actor`` / ``source`` / ``request_id`` / ``triggered_by`` 全部来自
  ``intent.context``（复用 ``AuditEvent.from_context``，worker 身份形状由 Audit
  合同校验）。
- 动作与对象：``action`` = ``intent.operation``；``object_type`` 固定
  ``mutation``；``object_id`` = ``intent.mutation_id``。
- 结果与时间：``result`` 固定 ``success``；``reason`` 为 None；``occurred_at``
  **固定等于 ``journal.created_at``**（不读取时钟；pending journal 的创建时间是
  恢复可重建的确定性时间锚）。
- 变更摘要（``change_summary``）：只含 product/revision 身份、revision_number
  与内容哈希等**非敏感确定性字段**（product_key / revision_id /
  revision_number / parent_revision_id / product_sha256 /
  media_manifest_sha256 / restored_from_revision_id），不包含内容字节、路径、
  token、请求体或任意自由文本。
- ``repr`` 安全性由 ``AuditEvent`` 合同保证（静态 ``<redacted>``，不泄漏动态值）。

调用前提（构造即校验，越界调用抛错，不回显输入值）：

- ``intent`` 必须是已校验的 ``MutationIntent``，``journal`` 必须是
  ``MutationJournalRecord``（否则 ``InvalidArgumentError``）；
- ``journal.status`` 必须为 ``PENDING``（否则 ``InvalidStateError``）—— 完成
  Audit 只在 journal 仍 pending、尚未标记 completed 时（重放/恢复）构造；
- ``mutation_id`` / ``operation`` / ``idempotency_key`` 在 intent 与 journal 间
  必须一致（否则 ``InvalidArgumentError``），保证重建事件归属于同一 pending
  记录。

依赖纪律：只用 Python 标准库与既有 ``application.contracts`` / 本包
``contracts`` / S1-05A ``application.audit`` 纯合同 DTO；**不导入**
infrastructure / SQLite / Files 实现 / Web / CLI / Worker / 渠道代码；不读取或
写入任何数据根、state、secrets 或媒体。
"""

from __future__ import annotations

import hashlib

from ..contracts import (
    InvalidArgumentError,
    InvalidStateError,
    MutationJournalRecord,
    MutationStatus,
)
from ..audit import AuditEvent, AuditResult
from .contracts import MutationIntent

# 固定 purpose：完成审计事件 ID 的派生域（机器 token；追加/修改须 Codex 审核）。
_COMPLETION_AUDIT_PURPOSE = "mutation.completion.audit.v1"
_EVENT_ID_PREFIX = "evt-"


def _completion_event_id(mutation_id: str) -> str:
    """由 mutation_id 与固定 purpose 经 SHA-256 稳定派生的完成审计事件 ID。

    不直接拼接动态标识：把 mutation_id 作为 sha256 输入的一部分，输出固定
    ``evt-`` 前缀 + 小写 64 位十六进制摘要；同一 mutation 恒得同一事件 ID。

    编码规则：固定 purpose + NUL + mutation_id 按 **UTF-8** 编码后哈希。
    ``clean_required_token`` 允许合法 Unicode（如中文）mutation_id，ASCII 编码
    会对非 ASCII 输入抛裸 ``UnicodeEncodeError``；UTF-8 对纯 ASCII 输入与 ASCII
    编码逐字节相同（因此既有 ASCII ID 的派生结果不变），对非 ASCII 输入稳定
    确定性派生、绝不抛编码异常。
    """
    digest = hashlib.sha256(
        f"{_COMPLETION_AUDIT_PURPOSE}\0{mutation_id}".encode("utf-8")
    ).hexdigest()
    return f"{_EVENT_ID_PREFIX}{digest}"


def _completion_change_summary(intent: MutationIntent) -> dict[str, object]:
    """完成审计的确定性变更摘要（只含非敏感确定性字段，顺序固定）。

    覆盖 product/revision 身份、revision_number、Revision 链与内容哈希；不含
    内容字节、路径、token、请求体或任意自由文本。
    """
    return {
        "product_key": intent.product_key,
        "revision_id": intent.revision_id,
        "revision_number": intent.revision_number,
        "parent_revision_id": intent.parent_revision_id,
        "product_sha256": intent.product_sha256,
        "media_manifest_sha256": intent.media_manifest_sha256,
        "restored_from_revision_id": intent.restored_from_revision_id,
    }


def build_completion_audit_event(
    intent: MutationIntent, journal: MutationJournalRecord
) -> AuditEvent:
    """确定性构造一次 Mutation 的完成 Audit 事件（纯函数，无 IO、不读时钟）。

    事件的全部字段（event_id / 身份 / 来源 / action / object / 结果 / 时间 /
    摘要）都由已校验的 intent + pending journal 派生，与执行器正式追加的事件
    完全一致，供 S1-04D 恢复时核对「权威内容 + 元数据 + 审计」三者齐备且一致。

    调用前提见模块 docstring；违反前提抛稳定错误（不回显输入值）。
    """
    if not isinstance(intent, MutationIntent):
        raise InvalidArgumentError(
            "intent must be a validated MutationIntent",
            details={"field": "intent", "reason": "invalid_type"},
        )
    if not isinstance(journal, MutationJournalRecord):
        raise InvalidArgumentError(
            "journal must be a MutationJournalRecord",
            details={"field": "journal", "reason": "invalid_type"},
        )
    if journal.status is not MutationStatus.PENDING:
        raise InvalidStateError(
            "completion audit events are only derived from pending journals",
            details={"field": "journal.status", "reason": "not_pending"},
        )
    if intent.mutation_id != journal.mutation_id:
        raise InvalidArgumentError(
            "intent and journal must reference the same mutation",
            details={"field": "mutation_id", "reason": "mismatch"},
        )
    if intent.operation != journal.operation:
        raise InvalidArgumentError(
            "intent and journal must reference the same operation",
            details={"field": "operation", "reason": "mismatch"},
        )
    if intent.context.idempotency_key != journal.idempotency_key:
        raise InvalidArgumentError(
            "intent and journal must share the same idempotency key",
            details={"field": "idempotency_key", "reason": "mismatch"},
        )
    return AuditEvent.from_context(
        intent.context,
        event_id=_completion_event_id(intent.mutation_id),
        action=intent.operation,
        object_type="mutation",
        object_id=intent.mutation_id,
        result=AuditResult.SUCCESS,
        change_summary=_completion_change_summary(intent),
        reason=None,
        occurred_at=journal.created_at,
    )
