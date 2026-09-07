"""V2 一致备份内核（S7-02 backup core：manifest/DTO 合同、确定性校验、备份服务）。

本包只实现备份内核（C0/B1 + verify 只读校验），**不实现** restore / 统一迁移 /
CLI（后续波次）。所有实现只消费显式注入的依赖与显式路径，不读取环境变量、
不触碰正式运行态/secrets/媒体，不改变任何冻结模块。
"""

from __future__ import annotations

from .contracts import (
    EXCLUSIONS,
    FILE_KIND_DB,
    FILE_KIND_MEDIA_BLOB,
    FILE_KIND_REVISION_DOC,
    MANIFEST_FILENAME,
    MANIFEST_SCHEMA_VERSION,
    MANIFEST_SHA256_FILENAME,
    VERIFY_REPORT_FILENAME,
    VERIFY_REPORT_SCHEMA_VERSION,
    BackupDatabaseInfo,
    BackupFileEntry,
    BackupManifest,
    LedgerEntry,
    clean_backup_id,
    decode_machine_json_object,
    sha256_hex,
)
from .service import BackupCreateResult, BackupCreateService
from .verify import (
    BackupVerifyReport,
    check_database_three,
    compute_backup_verify_report,
    inspect_database_file,
    require_ledger_matches_software,
    verify_backup,
)

__all__ = [
    # contracts
    "MANIFEST_SCHEMA_VERSION",
    "VERIFY_REPORT_SCHEMA_VERSION",
    "MANIFEST_FILENAME",
    "MANIFEST_SHA256_FILENAME",
    "VERIFY_REPORT_FILENAME",
    "EXCLUSIONS",
    "FILE_KIND_DB",
    "FILE_KIND_REVISION_DOC",
    "FILE_KIND_MEDIA_BLOB",
    "LedgerEntry",
    "BackupFileEntry",
    "BackupDatabaseInfo",
    "BackupManifest",
    "clean_backup_id",
    "decode_machine_json_object",
    "sha256_hex",
    # verify
    "BackupVerifyReport",
    "inspect_database_file",
    "require_ledger_matches_software",
    "check_database_three",
    "compute_backup_verify_report",
    "verify_backup",
    # service
    "BackupCreateService",
    "BackupCreateResult",
]
