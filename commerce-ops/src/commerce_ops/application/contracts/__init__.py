"""``commerce_ops.application.contracts`` 公共稳定面（S1-01）。

只从本模块导入合同符号；子模块内部细节（如 ``_tokens``）不属公共面。
本层只用 Python 标准库；新增导出须 Codex 审核。
"""

from __future__ import annotations

from .capabilities import (
    Capability,
    ROLE_CAPABILITIES,
    ROLE_ORDER,
    ROLE_RANK,
    Role,
    capabilities_for_role,
    is_at_least,
    parse_capabilities,
    parse_capability,
    parse_role,
    role_rank,
)
from .context import ExecutionContext, Source
from .dto import as_public, ensure_aware_datetime, to_iso8601, utc_now
from .errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    FieldIssue,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    UnauthenticatedError,
    ValidationFailedError,
)
from .files import (
    MediaBlobRepository,
    RevisionSnapshot,
    RevisionSnapshotRepository,
    StagedRevisionArtifact,
)
from .mutations import MutationJournalRecord, MutationStatus
from .repositories import MutationJournalRepository, RevisionMetadataRepository
from .revisions import RevisionMetadata

__all__ = [
    # capabilities
    "Capability",
    "Role",
    "ROLE_ORDER",
    "ROLE_RANK",
    "ROLE_CAPABILITIES",
    "capabilities_for_role",
    "parse_role",
    "parse_capability",
    "parse_capabilities",
    "role_rank",
    "is_at_least",
    # context
    "Source",
    "ExecutionContext",
    # dto
    "utc_now",
    "ensure_aware_datetime",
    "to_iso8601",
    "as_public",
    # errors
    "ErrorCode",
    "CommerceOpsError",
    "InvalidArgumentError",
    "UnauthenticatedError",
    "PermissionDeniedError",
    "NotFoundError",
    "ConflictError",
    "InvalidStateError",
    "ValidationFailedError",
    "FieldIssue",
    "IdempotencyConflictError",
    "ConfigurationError",
    # mutations
    "MutationStatus",
    "MutationJournalRecord",
    # files（S1-01b：文件侧 Port）
    "RevisionSnapshot",
    "StagedRevisionArtifact",
    "RevisionSnapshotRepository",
    "MediaBlobRepository",
    # repositories
    "MutationJournalRepository",
    "RevisionMetadataRepository",
    # revisions
    "RevisionMetadata",
]
