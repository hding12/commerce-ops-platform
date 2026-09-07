"""V2 一致备份内核合同（S7-02 backup core，C0/B1/B2-verify 共享层）。

角色与边界：

- 本模块冻结**机器文件合同**与不可变 DTO：``manifest.json``（schema_version 1）、
  逐文件锚定 DTO（``BackupFileEntry`` / ``BackupDatabaseInfo`` / ``LedgerEntry`` /
  ``BackupManifest``）、稳定 reason token 与 canonical JSON/哈希规则。只用 Python
  标准库 + 已冻结 ``application.contracts`` / ``application.system`` / ``paths.py``
  的**纯常量与字符串校验**（不导入任何存储实现、不触碰文件系统、不读环境变量）。
- 备份只消费**调用方显式传入**的依赖与显式路径，不读 ``COMMERCE_OPS_*`` 环境变量。
- 所有机器文件（manifest / verify-report）使用同一 canonical 规则（§8.1）：
  UTF-8/ASCII 字节、键递归排序、紧凑分隔符、``allow_nan=False``；sha256 统一
  小写 64 位十六进制。verify-report 正文**不含**每次执行易变的字段（时间/耗时/
  随机 id），可重复执行字节一致。
- manifest 是备份的机器真值（锚定 payload），``manifest.sha256`` 是其自校验锚点；
  ``verify-report.json`` 不进入 manifest.files（可重算等价性证明，避免循环）。
- 错误纪律与既有层一致：公开 message 稳定、details 为 JSON 安全标量；**公开面永不
  携带路径值、正文、哈希对应内容或输入回显**。

本模块不实现备份/校验流程（见 ``service.py`` / ``verify.py``）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Any

from commerce_ops.application.contracts.errors import InvalidArgumentError
from commerce_ops.application.system import SystemRuntimeMode
from commerce_ops.infrastructure.paths import (
    DB_RELATIVE,
    MEDIA_BLOBS_RELATIVE,
    REVISIONS_RELATIVE,
    validate_single_component,
)

# ---------------------------------------------------------------------------
# 冻结机器常量（C0）
# ---------------------------------------------------------------------------

#: manifest / verify-report schema 版本（只能向前追加；未知更高版本 fail-closed）。
MANIFEST_SCHEMA_VERSION: int = 1
VERIFY_REPORT_SCHEMA_VERSION: int = 1

KIND_BACKUP: str = "commerce-ops-backup"
KIND_VERIFY_REPORT: str = "commerce-ops-verify-report"

#: 正式备份目录内允许的锚定文件名（payload 布局见下）。
MANIFEST_FILENAME: str = "manifest.json"
MANIFEST_SHA256_FILENAME: str = "manifest.sha256"
VERIFY_REPORT_FILENAME: str = "verify-report.json"

#: db 目录内允许条目（数据根 db 目录额外容忍全局写锁文件；正式备份只含 db 文件）。
DB_FILENAME: str = "commerce-ops.sqlite3"
DB_LOCK_FILENAME: str = "commerce-ops.sqlite3.lock"

#: SQLite 侧车（WAL/-shm/热 rollback journal）：源数据根出现任一 → 拒绝备份。
DB_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")

#: 权威 Revision 目录内两个文档文件名（与 revision_repository 布局一致）。
PRODUCT_DOC_FILENAME: str = "product.json"
MEDIA_MANIFEST_DOC_FILENAME: str = "media-manifest.json"
REVISION_DOC_FILENAMES: frozenset[str] = frozenset(
    {PRODUCT_DOC_FILENAME, MEDIA_MANIFEST_DOC_FILENAME}
)

#: 数据根顶层受管目录（与 DataPaths 布局一致；staging 为非权威暂存，备份排除）。
SOURCE_MANAGED_DIRS: frozenset[str] = frozenset(
    {"db", "revisions", "media-blobs", "staging"}
)

#: manifest.files 条目类型（frozen；新增须 Codex 审核）。
FILE_KIND_DB: str = "db"
FILE_KIND_REVISION_DOC: str = "revision-doc"
FILE_KIND_MEDIA_BLOB: str = "media-blob"
FILE_KINDS: frozenset[str] = frozenset(
    {FILE_KIND_DB, FILE_KIND_REVISION_DOC, FILE_KIND_MEDIA_BLOB}
)

#: 排除说明（机器 manifest 固定元数据；与备份范围一致）。
EXCLUSIONS: tuple[str, ...] = ("staging", "secrets", "logs")

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_BLOB_NAME_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

# ---------------------------------------------------------------------------
# 稳定 reason token（S7-02 §7.3 冻结；新增须 Codex 审核）
# ---------------------------------------------------------------------------

# 备份前置/写屏障
REASON_IN_FLIGHT_WORK = "in_flight_work"
REASON_RECOVERY_REQUIRED = "recovery_required"
REASON_SOURCE_DRIFT = "source_drift"
REASON_DB_SIDECAR_PRESENT = "db_sidecar_present"
REASON_UNKNOWN_SOURCE_CONTENT = "unknown_source_content"
REASON_BACKUP_BLOCKED = "backup_blocked"
REASON_BACKUP_EXISTS = "backup_exists"
REASON_CORRUPT_BACKUP = "corrupt_backup"
# 校验/DB（§4.4）
REASON_INTEGRITY_FAILURE = "integrity_failure"
REASON_FOREIGN_KEY_VIOLATION = "foreign_key_violation"
REASON_SCHEMA_MISMATCH = "schema_mismatch"
REASON_SCHEMA_CHECKSUM_DRIFT = "schema_checksum_drift"
REASON_MANIFEST_MISMATCH = "manifest_mismatch"
REASON_MISSING_BLOB = "missing_blob"
REASON_REFERENCE_MISSING = "reference_missing"
REASON_UNVERIFIED = "unverified"
# 存储/授权（复用既有层稳定 token）
REASON_STORAGE_FAILURE = "storage_failure"
REASON_CLI_SOURCE_REQUIRED = "cli_source_required"
REASON_ADMIN_CAPABILITY_REQUIRED = "admin_capability_required"

# ---------------------------------------------------------------------------
# canonical JSON 与哈希（§8.1；与 product_v1 canonical_json_bytes 同算法）
# ---------------------------------------------------------------------------

_CANONICAL_KWARGS: dict[str, Any] = {
    # ensure_ascii=True：任意 str 都确定性编码为 ASCII（canonical 永不崩溃）。
    "ensure_ascii": True,
    # allow_nan=False：NaN/Infinity 非法；确定性序列化必须拒绝而非输出。
    "allow_nan": False,
    "sort_keys": True,
    "separators": (",", ":"),
}


def canonical_json_bytes(payload: object) -> bytes:
    """把给定 JSON 安全结构转成确定性字节（紧凑、键排序、ASCII、无尾随换行）。"""
    return json.dumps(payload, **_CANONICAL_KWARGS).encode("ascii")


def sha256_hex(content: bytes) -> str:
    """对给定字节内容计算小写 SHA-256（确定性）。"""
    return hashlib.sha256(content).hexdigest()


def decode_machine_json_object(content: bytes) -> dict[str, Any]:
    """严格解析机器 JSON object（拒绝非 UTF-8/坏 JSON/重复键/非有限常量/非 object）。

    失败抛 ``InvalidArgumentError``（reason 稳定，不含正文）。manifest /
    verify-report / media-manifest 的机器解析统一走本函数。
    """
    if not isinstance(content, bytes) or not content:
        raise InvalidArgumentError(
            "a machine document must be non-empty bytes",
            details={"field": "document", "reason": "invalid_type"},
        )

    class _StrictError(Exception):
        pass

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidArgumentError(
            "a machine document must be UTF-8 encoded",
            details={"field": "document", "reason": "invalid_utf8"},
        ) from exc

    def reject_constant(_: str) -> Any:
        raise _StrictError("non_finite_number")

    def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise _StrictError("duplicate_key")
            result[key] = value
        return result

    try:
        parsed = json.loads(
            text, parse_constant=reject_constant, object_pairs_hook=unique_keys
        )
    except _StrictError as exc:
        if exc.args[0] == "duplicate_key":
            reason = "duplicate_key"
            message = "a machine document must not contain duplicate keys"
        else:
            reason = "non_finite_number"
            message = "a machine document must not contain non-finite numbers"
        raise InvalidArgumentError(message, details={"reason": reason}) from None
    except json.JSONDecodeError as exc:
        raise InvalidArgumentError(
            "a machine document must contain a valid JSON document",
            details={"reason": "invalid_json"},
        ) from exc
    if not isinstance(parsed, dict):
        raise InvalidArgumentError(
            "a machine document must decode to a JSON object",
            details={"reason": "not_json_object"},
        )
    return parsed


# ---------------------------------------------------------------------------
# 输入清洗（安全、不回显值）
# ---------------------------------------------------------------------------


def _has_control(value: str) -> bool:
    return _CONTROL_RE.search(value) is not None


def clean_backup_id(value: object) -> str:
    """backup_id：不透明 token（``^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$``）。

    拒绝空白/控制字符/路径分隔符/点段形态；``.``/``..``/空串天然拒绝；不能作为
    目录名产生路径逃逸。公开错误不回显输入值。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "backup_id must be a string",
            details={"field": "backup_id", "reason": "invalid_type"},
        )
    if not value:
        raise InvalidArgumentError(
            "backup_id must not be empty",
            details={"field": "backup_id", "reason": "empty"},
        )
    if _CONTROL_RE.search(value) is not None or re.search(r"\s", value) is not None:
        raise InvalidArgumentError(
            "backup_id must not contain whitespace or control characters",
            details={"field": "backup_id", "reason": "invalid_token"},
        )
    if re.fullmatch(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$", value) is None:
        raise InvalidArgumentError(
            "backup_id must be an opaque token without path separators, colons or whitespace",
            details={"field": "backup_id", "reason": "invalid_token"},
        )
    return value


def clean_event_id(value: object) -> str:
    """审计 event_id：非空、无控制字符/内部空白（与 write_gate 同规则）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "event_id must be a string",
            details={"field": "event_id", "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            "event_id must not be empty",
            details={"field": "event_id", "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None or re.search(r"\s", cleaned) is not None:
        raise InvalidArgumentError(
            "event_id must not contain whitespace or control characters",
            details={"field": "event_id", "reason": "invalid_token"},
        )
    return cleaned


def _clean_iso_time(value: object, *, field: str) -> str:
    """非空、无控制字符的文本（时间字段用；格式由调用方确保）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if _has_control(stripped) or "\n" in stripped or "\r" in stripped:
        raise InvalidArgumentError(
            f"{field} must not contain control characters",
            details={"field": field, "reason": "control_characters"},
        )
    return stripped


def _clean_source_root(value: object, *, field: str) -> str:
    """数据根/备份根的词法清洗：字符串、非空、无控制字符、绝对路径、normpath。

    仅 manifest.source_data_root 的调用方侧清洗使用（服务入口的备份目录清洗在
    service 内部实现，公开面不重复导出）。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if _has_control(stripped):
        raise InvalidArgumentError(
            f"{field} must not contain control characters",
            details={"field": field, "reason": "control_characters"},
        )
    if not os.path.isabs(stripped):
        raise InvalidArgumentError(
            f"{field} must be an absolute path",
            details={"field": field, "reason": "not_absolute"},
        )
    return os.path.normpath(stripped)


def _normalize_size(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidArgumentError(
            f"{field} must be a non-negative integer",
            details={"field": field, "reason": "invalid_size"},
        )
    return value


def _normalize_sha256(value: object, *, field: str) -> str:
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    lowered = value.lower()
    if _SHA256_RE.fullmatch(lowered) is None:
        raise InvalidArgumentError(
            f"{field} must be a 64-character lowercase hex sha256",
            details={"field": field, "reason": "invalid_sha256"},
        )
    return lowered


def _clean_kind(value: object) -> str:
    if not isinstance(value, str) or value not in FILE_KINDS:
        raise InvalidArgumentError(
            "invalid file kind",
            details={"field": "kind", "reason": "invalid_kind"},
        )
    return value


# ---------------------------------------------------------------------------
# 不可变 DTO（C0）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    """schema_migrations 台账单条（version/name/checksum；与软件注册表同构）。"""

    version: int
    name: str
    checksum: str

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise InvalidArgumentError(
                "ledger version must be a positive integer",
                details={"field": "version", "reason": "invalid_version"},
            )
        if not isinstance(self.name, str) or not self.name.strip() or _has_control(self.name):
            raise InvalidArgumentError(
                "ledger name must be a non-empty string without control characters",
                details={"field": "name", "reason": "invalid_name"},
            )
        checksum = _normalize_sha256(self.checksum, field="checksum")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "checksum", checksum)

    def to_jsonable(self) -> dict[str, object]:
        return {"version": self.version, "name": self.name, "checksum": self.checksum}

    @classmethod
    def from_jsonable(cls, value: object) -> "LedgerEntry":
        if not isinstance(value, dict) or set(value) != {"version", "name", "checksum"}:
            raise InvalidArgumentError(
                "a ledger entry must carry exactly version/name/checksum",
                details={"reason": "malformed_ledger_entry"},
            )
        version = value["version"]
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise InvalidArgumentError(
                "ledger version must be a positive integer",
                details={"field": "version", "reason": "invalid_version"},
            )
        if not isinstance(value["name"], str) or not isinstance(value["checksum"], str):
            raise InvalidArgumentError(
                "ledger fields must be strings",
                details={"reason": "invalid_ledger_type"},
            )
        return cls(version=version, name=value["name"], checksum=value["checksum"])


@dataclass(frozen=True, slots=True)
class BackupFileEntry:
    """manifest.files 单条：受管 payload 文件的 relpath/size/sha256/kind。"""

    relpath: str
    size: int
    sha256: str
    kind: str

    def __post_init__(self) -> None:
        relpath, kind, _ = _validate_file_entry(
            relpath=self.relpath, size=self.size, sha256=self.sha256, kind=self.kind
        )
        object.__setattr__(self, "relpath", relpath)
        object.__setattr__(self, "size", _normalize_size(self.size, field="size"))
        object.__setattr__(self, "sha256", _normalize_sha256(self.sha256, field="sha256"))
        object.__setattr__(self, "kind", kind)

    def to_jsonable(self) -> dict[str, object]:
        return {
            "relpath": self.relpath,
            "size": self.size,
            "sha256": self.sha256,
            "kind": self.kind,
        }

    @classmethod
    def from_jsonable(cls, value: object) -> "BackupFileEntry":
        if not isinstance(value, dict) or set(value) != {"relpath", "size", "sha256", "kind"}:
            raise InvalidArgumentError(
                "a manifest file entry must carry exactly relpath/size/sha256/kind",
                details={"reason": "malformed_file_entry"},
            )
        relpath, kind, _ = _validate_file_entry(
            relpath=value["relpath"],
            size=value["size"],
            sha256=value["sha256"],
            kind=value["kind"],
        )
        return cls(relpath=relpath, size=value["size"], sha256=value["sha256"], kind=kind)

    @property
    def directory_key(self) -> str | None:
        """revision-doc 条目的 ``revisions/<pk>/<rid>`` 目录键（其它条目 None）。"""
        if self.kind != FILE_KIND_REVISION_DOC:
            return None
        return os.path.dirname(self.relpath)


def _validate_file_entry(
    *, relpath: object, size: object, sha256: object, kind: object
) -> tuple[str, str, int]:
    """统一校验 relpath/kind 一致性（relpath 必须是受管权威布局内的条目）。"""
    normalized_kind = _clean_kind(kind)
    if not isinstance(relpath, str) or not relpath:
        raise InvalidArgumentError(
            "a manifest file relpath must be a non-empty string",
            details={"field": "relpath", "reason": "invalid_type"},
        )
    if relpath != os.path.normpath(relpath) or relpath.startswith("/") or relpath.startswith("../"):
        raise InvalidArgumentError(
            "a manifest file relpath must be a normalized relative path",
            details={"field": "relpath", "reason": "invalid_relpath"},
        )
    normalized_size = _normalize_size(size, field="size")
    normalized_sha256 = _normalize_sha256(sha256, field="sha256")
    parts = relpath.split("/")
    if normalized_kind == FILE_KIND_DB:
        if relpath != DB_RELATIVE:
            raise InvalidArgumentError(
                "a db file entry must use the managed database relpath",
                details={"field": "relpath", "reason": "invalid_relpath"},
            )
    elif normalized_kind == FILE_KIND_REVISION_DOC:
        if len(parts) != 4 or parts[0] != REVISIONS_RELATIVE:
            raise InvalidArgumentError(
                "a revision document entry must live under revisions/",
                details={"field": "relpath", "reason": "invalid_relpath"},
            )
        validate_single_component(parts[1], field="product_key")
        validate_single_component(parts[2], field="revision_id")
        if parts[3] not in REVISION_DOC_FILENAMES:
            raise InvalidArgumentError(
                "an unknown revision document name is not allowed",
                details={"field": "relpath", "reason": "invalid_relpath"},
            )
    elif normalized_kind == FILE_KIND_MEDIA_BLOB:
        if (
            len(parts) != 2
            or parts[0] != MEDIA_BLOBS_RELATIVE
            or _BLOB_NAME_RE.fullmatch(parts[1]) is None
        ):
            raise InvalidArgumentError(
                "a media blob entry must be media-blobs/<sha256>",
                details={"field": "relpath", "reason": "invalid_relpath"},
            )
        # 内容寻址不变量：blob 文件名（= manifest relpath 的 basename）必须是其
        # 内容哈希；manifest 记录的内容哈希与名字不一致即非法（fail-closed）。
        if parts[1] != normalized_sha256:
            raise InvalidArgumentError(
                "a media blob file name must equal its content sha256",
                details={"field": "relpath", "reason": "invalid_blob_name"},
            )
    else:  # pragma: no cover - _clean_kind 已拒绝
        raise InvalidArgumentError(
            "invalid file kind",
            details={"field": "kind", "reason": "invalid_kind"},
        )
    return relpath, normalized_kind, normalized_size


def _normalize_mode(value: object) -> str:
    if isinstance(value, SystemRuntimeMode):
        return value.value
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid source runtime mode",
            details={"field": "source_runtime_mode", "reason": "invalid_mode"},
        )
    try:
        return SystemRuntimeMode(value.strip()).value
    except ValueError as exc:
        raise InvalidArgumentError(
            "invalid source runtime mode",
            details={"field": "source_runtime_mode", "reason": "invalid_mode"},
        ) from exc


@dataclass(frozen=True, slots=True)
class BackupDatabaseInfo:
    """manifest.database：db payload 的元数据与台账摘要。"""

    relpath: str
    size: int
    sha256: str
    schema_version: int
    ledger: tuple[LedgerEntry, ...]

    def __post_init__(self) -> None:
        if self.relpath != DB_RELATIVE:
            raise InvalidArgumentError(
                "the database payload must use the managed database relpath",
                details={"field": "relpath", "reason": "invalid_relpath"},
            )
        object.__setattr__(self, "size", _normalize_size(self.size, field="size"))
        object.__setattr__(self, "sha256", _normalize_sha256(self.sha256, field="sha256"))
        if isinstance(self.schema_version, bool) or not isinstance(self.schema_version, int):
            raise InvalidArgumentError(
                "schema_version must be an integer",
                details={"field": "schema_version", "reason": "invalid_version"},
            )
        if not isinstance(self.ledger, tuple) or not self.ledger:
            raise InvalidArgumentError(
                "database ledger must not be empty",
                details={"field": "ledger", "reason": "invalid_ledger"},
            )
        _validate_ledger(self.ledger, self.schema_version)

    def to_jsonable(self) -> dict[str, object]:
        return {
            "relpath": self.relpath,
            "size": self.size,
            "sha256": self.sha256,
            "schema_version": self.schema_version,
            "ledger": [entry.to_jsonable() for entry in self.ledger],
        }

    @classmethod
    def from_jsonable(cls, value: object) -> "BackupDatabaseInfo":
        if not isinstance(value, dict) or set(value) != {
            "relpath",
            "size",
            "sha256",
            "schema_version",
            "ledger",
        }:
            raise InvalidArgumentError(
                "a database info object must carry exactly relpath/size/sha256/schema_version/ledger",
                details={"reason": "malformed_database_info"},
            )
        if not isinstance(value["ledger"], list):
            raise InvalidArgumentError(
                "database ledger must be an array",
                details={"field": "ledger", "reason": "invalid_ledger"},
            )
        schema_version = value["schema_version"]
        if isinstance(schema_version, bool) or not isinstance(schema_version, int):
            raise InvalidArgumentError(
                "schema_version must be an integer",
                details={"field": "schema_version", "reason": "invalid_version"},
            )
        ledger = tuple(LedgerEntry.from_jsonable(entry) for entry in value["ledger"])
        _validate_ledger(ledger, schema_version)
        return cls(
            relpath=value["relpath"],
            size=value["size"],
            sha256=value["sha256"],
            schema_version=schema_version,
            ledger=ledger,
        )


def _validate_ledger(ledger: tuple[LedgerEntry, ...], schema_version: int) -> None:
    versions = [entry.version for entry in ledger]
    if len(set(versions)) != len(versions):
        raise InvalidArgumentError(
            "database ledger versions must be unique",
            details={"field": "ledger", "reason": "duplicate_version"},
        )
    if versions != sorted(versions):
        raise InvalidArgumentError(
            "database ledger versions must be sorted ascending",
            details={"field": "ledger", "reason": "unsorted_ledger"},
        )
    if schema_version < 1 or schema_version != versions[-1]:
        raise InvalidArgumentError(
            "schema_version must equal the highest ledger version",
            details={"field": "schema_version", "reason": "invalid_version"},
        )


_MANIFEST_KEYS = frozenset(
    {
        "schema_version",
        "kind",
        "backup_id",
        "created_at",
        "source_data_root",
        "source_runtime_mode",
        "database",
        "files",
        "counts",
        "exclusions",
    }
)


@dataclass(frozen=True, slots=True)
class BackupManifest:
    """备份机器 manifest（schema_version 1；不可变；字段冻结于 §8.2）。

    - ``files`` 只锚定 payload（db + revisions + media-blobs），**不含**
      ``verify-report.json``（其完整性由可重算等价性证明保证，无循环）。
    - ``canonical_bytes`` 是 manifest 的自校验字节（``manifest.sha256`` 即其哈希）；
      对重复内容比较用 ``equivalence_bytes``（剔除运行观测字段 ``created_at``）。
    """

    schema_version: int
    kind: str
    backup_id: str
    created_at: str
    source_data_root: str
    source_runtime_mode: str
    database: BackupDatabaseInfo
    files: tuple[BackupFileEntry, ...]
    exclusions: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.schema_version != MANIFEST_SCHEMA_VERSION:
            raise InvalidArgumentError(
                "unsupported manifest schema_version",
                details={"reason": "unsupported_schema_version"},
            )
        if self.kind != KIND_BACKUP:
            raise InvalidArgumentError(
                "invalid manifest kind",
                details={"reason": "invalid_kind"},
            )
        object.__setattr__(self, "backup_id", clean_backup_id(self.backup_id))
        object.__setattr__(
            self, "created_at", _clean_iso_time(self.created_at, field="created_at")
        )
        object.__setattr__(
            self,
            "source_data_root",
            _clean_source_root(self.source_data_root, field="source_data_root"),
        )
        object.__setattr__(
            self,
            "source_runtime_mode",
            _normalize_mode(self.source_runtime_mode),
        )
        if not isinstance(self.database, BackupDatabaseInfo):
            raise InvalidArgumentError(
                "manifest database must be a BackupDatabaseInfo",
                details={"reason": "invalid_database"},
            )
        if not isinstance(self.files, tuple) or not self.files:
            raise InvalidArgumentError(
                "manifest files must be a non-empty tuple",
                details={"reason": "invalid_files"},
            )
        if not isinstance(self.exclusions, tuple) or list(self.exclusions) != list(EXCLUSIONS):
            raise InvalidArgumentError(
                "manifest exclusions must equal the frozen exclusion list",
                details={"reason": "invalid_exclusions"},
            )
        _validate_manifest_files(self.files, self.database)

    # ------------------------------------------------------------ 序列化

    def to_jsonable(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "kind": self.kind,
            "backup_id": self.backup_id,
            "created_at": self.created_at,
            "source_data_root": self.source_data_root,
            "source_runtime_mode": self.source_runtime_mode,
            "database": self.database.to_jsonable(),
            "files": [entry.to_jsonable() for entry in self.files],
            "counts": self.counts_jsonable(),
            "exclusions": list(self.exclusions),
        }

    def counts_jsonable(self) -> dict[str, int]:
        revisions = len({entry.directory_key for entry in self.files if entry.directory_key is not None})
        media_blobs = sum(1 for entry in self.files if entry.kind == FILE_KIND_MEDIA_BLOB)
        return {"files": len(self.files), "revisions": revisions, "media_blobs": media_blobs}

    @property
    def canonical_bytes(self) -> bytes:
        """manifest 的 canonical 字节（manifest.sha256 的哈希对象）。"""
        return canonical_json_bytes(self.to_jsonable())

    @property
    def sha256(self) -> str:
        """``manifest.sha256`` 的锚定值：manifest canonical 字节的 SHA-256。"""
        return sha256_hex(self.canonical_bytes)

    def equivalence_bytes(self) -> bytes:
        """内容等价字节：去掉每次运行都会变化的 ``created_at`` 后的 canonical 字节。

        幂等判定（§4.3）用：同 backup_id 已存在的备份只有当其 payload/元数据
        与本次将生成的完全一致（仅 created_at 允许不同）时才是幂等 no-op。
        """
        payload = dict(self.to_jsonable())
        payload.pop("created_at", None)
        return canonical_json_bytes(payload)

    # ------------------------------------------------------------ 解析

    @classmethod
    def parse_bytes(cls, content: bytes) -> "BackupManifest":
        """严格解析 manifest 字节（canonical 之外的形态同样接受，只要字段合法）。"""
        data = decode_machine_json_object(content)
        return cls.from_jsonable(data)

    @classmethod
    def from_jsonable(cls, data: object) -> "BackupManifest":
        if not isinstance(data, dict) or set(data) != _MANIFEST_KEYS:
            raise InvalidArgumentError(
                "manifest must carry exactly the frozen field set",
                details={"reason": "malformed_manifest"},
            )
        schema_version = data["schema_version"]
        if isinstance(schema_version, bool) or not isinstance(schema_version, int):
            raise InvalidArgumentError(
                "manifest schema_version must be an integer",
                details={"reason": "invalid_schema_version"},
            )
        if not isinstance(data["files"], list):
            raise InvalidArgumentError(
                "manifest files must be an array",
                details={"reason": "invalid_files"},
            )
        files = tuple(BackupFileEntry.from_jsonable(entry) for entry in data["files"])
        database = BackupDatabaseInfo.from_jsonable(data["database"])
        _validate_manifest_files(files, database)
        exclusions_value = data["exclusions"]
        if not isinstance(exclusions_value, list) or any(
            not isinstance(item, str) for item in exclusions_value
        ):
            raise InvalidArgumentError(
                "manifest exclusions must be an array of strings",
                details={"reason": "invalid_exclusions"},
            )
        counts_value = data["counts"]
        if not isinstance(counts_value, dict) or set(counts_value) != {"files", "revisions", "media_blobs"}:
            raise InvalidArgumentError(
                "manifest counts must carry exactly files/revisions/media_blobs",
                details={"reason": "malformed_counts"},
            )
        expected = cls(
            schema_version=schema_version,
            kind=data["kind"],
            backup_id=data["backup_id"],
            created_at=data["created_at"],
            source_data_root=data["source_data_root"],
            source_runtime_mode=data["source_runtime_mode"],
            database=database,
            files=files,
            exclusions=tuple(exclusions_value),
        )
        counts = expected.counts_jsonable()
        if (
            counts_value["files"] != counts["files"]
            or counts_value["revisions"] != counts["revisions"]
            or counts_value["media_blobs"] != counts["media_blobs"]
        ):
            raise InvalidArgumentError(
                "manifest counts must match the file entries",
                details={"reason": "invalid_counts"},
            )
        return expected


def _validate_manifest_files(
    files: tuple[BackupFileEntry, ...], database: BackupDatabaseInfo
) -> None:
    """manifest.files 结构校验：含且仅含一个匹配 database 的 db 条目；relpath 唯一。"""
    relpaths = [entry.relpath for entry in files]
    if len(set(relpaths)) != len(relpaths):
        raise InvalidArgumentError(
            "manifest file relpaths must be unique",
            details={"reason": "duplicate_relpath"},
        )
    db_entries = [entry for entry in files if entry.kind == FILE_KIND_DB]
    if len(db_entries) != 1:
        raise InvalidArgumentError(
            "manifest files must include exactly one db payload entry",
            details={"reason": "invalid_db_entry"},
        )
    db_entry = db_entries[0]
    if (
        db_entry.relpath != database.relpath
        or db_entry.size != database.size
        or db_entry.sha256 != database.sha256
    ):
        raise InvalidArgumentError(
            "manifest database info must match its db file entry",
            details={"reason": "inconsistent_database"},
        )


# ---------------------------------------------------------------------------
# 公开面
# ---------------------------------------------------------------------------

__all__ = [
    "MANIFEST_SCHEMA_VERSION",
    "VERIFY_REPORT_SCHEMA_VERSION",
    "KIND_BACKUP",
    "KIND_VERIFY_REPORT",
    "MANIFEST_FILENAME",
    "MANIFEST_SHA256_FILENAME",
    "VERIFY_REPORT_FILENAME",
    "DB_FILENAME",
    "DB_LOCK_FILENAME",
    "DB_SIDECAR_SUFFIXES",
    "PRODUCT_DOC_FILENAME",
    "MEDIA_MANIFEST_DOC_FILENAME",
    "REVISION_DOC_FILENAMES",
    "SOURCE_MANAGED_DIRS",
    "FILE_KIND_DB",
    "FILE_KIND_REVISION_DOC",
    "FILE_KIND_MEDIA_BLOB",
    "FILE_KINDS",
    "EXCLUSIONS",
    "REASON_IN_FLIGHT_WORK",
    "REASON_RECOVERY_REQUIRED",
    "REASON_SOURCE_DRIFT",
    "REASON_DB_SIDECAR_PRESENT",
    "REASON_UNKNOWN_SOURCE_CONTENT",
    "REASON_BACKUP_BLOCKED",
    "REASON_BACKUP_EXISTS",
    "REASON_CORRUPT_BACKUP",
    "REASON_INTEGRITY_FAILURE",
    "REASON_FOREIGN_KEY_VIOLATION",
    "REASON_SCHEMA_MISMATCH",
    "REASON_SCHEMA_CHECKSUM_DRIFT",
    "REASON_MANIFEST_MISMATCH",
    "REASON_MISSING_BLOB",
    "REASON_REFERENCE_MISSING",
    "REASON_UNVERIFIED",
    "REASON_STORAGE_FAILURE",
    "REASON_CLI_SOURCE_REQUIRED",
    "REASON_ADMIN_CAPABILITY_REQUIRED",
    "canonical_json_bytes",
    "decode_machine_json_object",
    "sha256_hex",
    "clean_backup_id",
    "clean_event_id",
    "LedgerEntry",
    "BackupFileEntry",
    "BackupDatabaseInfo",
    "BackupManifest",
]
