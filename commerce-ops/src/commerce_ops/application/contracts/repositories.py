"""Repository Port 合同（S1-01）。

只定义 ``typing.Protocol`` 与 DTO 签名（V2 2.2：入口不得直接操作 Repository，
但 Repository 接口由本层冻结），**不含任何实现**：

- 无 SQLite / 文件 IO / shell / 渠道调用。
- S1-02（SQLite Repository）实现本文件两个 Port；S1-04（Mutation 执行器）消费它们。
- 方法语义（排序、冲突、错误）在 docstring 中冻结；具体存储细节由实现阶段负责。

错误约定（由实现抛出的应用异常，码见 ``errors.py``）：

- 主键/唯一约束冲突抛 ``ConflictError`` 或 ``IdempotencyConflictError``。
- 记录不存在但要求存在时抛 ``NotFoundError``。
- 状态不允许的迁移抛 ``InvalidStateError``。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol, runtime_checkable

from .mutations import MutationJournalRecord
from .revisions import RevisionMetadata


@runtime_checkable
class MutationJournalRepository(Protocol):
    """Mutation Journal 存储 Port（供 S1-02 实现、S1-04 消费）。"""

    def create(self, record: MutationJournalRecord) -> MutationJournalRecord:
        """持久化一条 PENDING journal 记录并返回存储结果。

        同 ``mutation_id`` 已存在抛 ``ConflictError``；``idempotency_key`` 已被
        **不同** mutation_id 占用抛 ``IdempotencyConflictError``。
        """
        ...

    def get(self, mutation_id: str) -> MutationJournalRecord | None:
        """按 mutation_id 读取记录；不存在返回 None。"""
        ...

    def get_by_idempotency_key(self, idempotency_key: str) -> MutationJournalRecord | None:
        """按幂等键读取记录（重复请求判定用）；不存在返回 None。"""
        ...

    def list_pending(self) -> Sequence[MutationJournalRecord]:
        """列出全部 PENDING 记录，按 created_at 升序（启动恢复按序处理）。"""
        ...

    def mark_completed(self, mutation_id: str, *, completed_at: datetime) -> MutationJournalRecord:
        """把 PENDING 记录迁移为 COMPLETED 并返回新记录；缺失/非 PENDING 抛错。"""
        ...

    def mark_needs_review(self, mutation_id: str, *, reason: str, at: datetime) -> MutationJournalRecord:
        """把 PENDING 记录迁移为 NEEDS_REVIEW 并返回新记录；缺失/非 PENDING 抛错。"""
        ...


@runtime_checkable
class RevisionMetadataRepository(Protocol):
    """Revision 元数据存储 Port（对应 SQLite ``product_revisions`` 行）。"""

    def create(self, metadata: RevisionMetadata) -> None:
        """写入一条 Revision 元数据；同 ``revision_id`` 已存在抛 ``ConflictError``。"""
        ...

    def get(self, revision_id: str) -> RevisionMetadata | None:
        """按 revision_id 读取；不存在返回 None。"""
        ...

    def latest(self, product_key: str) -> RevisionMetadata | None:
        """返回指定商品 revision_number 最大的元数据；无修订返回 None。"""
        ...

    def list_for_product(
        self, product_key: str, *, limit: int | None = None
    ) -> Sequence[RevisionMetadata]:
        """列出指定商品全部修订元数据，按 revision_number 降序（最新在前）。"""
        ...
