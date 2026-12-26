"""S6 渠道运营统一 SQLite Repository（S6-04A，migration 13
``create-channel-account-listing-submission-storage``）。

在 migration 13 的十一张 STRICT 表之上实现 S6-01 冻结纯合同的持久化（Channel
Account / CLP 售价历史 / Listing Plan / Listing / Submission / Attempt / Job /
Observed Snapshot）。设计要点：

- **多账号、无 tenant_id**：``channel_accounts`` 以 channel_account_key 为主键且
  跨渠道唯一，同属单一内部经营主体；任何表都没有 tenant/organization 字段；真实
  secret 不入库 —— 只保存 ``credential_ref`` **不透明引用** token，config 类 JSON
  列由合同层结构拒绝敏感命名键；Observed Snapshot 的 ``values`` 由本模块在保存前
  （任何写入之前，零写入）拒绝 access_token/client_secret/password/credential/
  private_key/api_key/authorization/auth/session/cookie 等敏感命名键，读取侧对
  绕过 Repository 的篡改同样 fail-closed（不回显内容）。
- **追加式历史 / 不可覆盖**：售价记录与 Plan 快照与 Attempt 行以 trigger 拒绝
  UPDATE/DELETE —— 保存即创建新记录/新快照，绝无原地改写；Submission 的冻结
  payload bytes + sha256 与 Listing 的外部 ID / member seller_sku 由 trigger 锁定
  不可覆盖；Plan 在确认即冻结 payload/hash（之后的状态只落**新快照**，行级不可
  变，天然不可覆盖）。
- **追溯链**：Product → Revision → Plan → Member → Listing → Submission →
  Attempt 以 FK/复合外键/唯一约束/同事务保持（product_key →
  ``sku_product_allocations``、(product_key, source_revision_id) →
  ``product_revisions``、internal_sku → 不可变 ``sku_assignments``、listing →
  plan、submission → listing、attempt → submission、job → submission、外部删除后
  重新发布 = 新 listing_key + ``supersedes_listing_key`` 复合自外键，旧记录保留
  终态且外部 ID 不覆盖）。
- **Job 原子 CAS + 租约**：``claim``/``finish``/``cancel`` 各自在单个 IMMEDIATE
  事务内以乐观 CAS（存行 == previous 或 pending）完成；running 行带
  lease_owner/lease_expires_at（DB 内部列，不属于 Job DTO）；``heartbeat`` 只续租
  不改语义列；``expire_lost_leases`` 把租约过期的 running 行原子置为 unknown
  （Worker 崩溃重启后据此 fail-safe 恢复，不自动重放不确定写）；同 SKU 待发送工作
  以「同 SKU 已有未过期 running Job 即拒绝领取」稳定串行；**渠道 IO 不进数据库
  事务**（Repository 只做领取/收尾簿记，worker 在事务外执行 IO）。
- **Observed Snapshot**：只保存每 Listing 最近一次**成功**观测（单行缓存，只允许
  以更新的 observed_at 覆盖同一 Listing 行；无 delete/历史 API —— 查询失败由
  Application 层构造 ``ChannelQueryResult``，旧快照不被删除）。
- **fail-closed 读侧**：每行读出后逐字段严格解码并经冻结 DTO 构造器复核（含
  payload sha256 与内容一致、canonical JSON 往返一致、状态/枚举/时间/哈希/外键
  形状），损坏/篡改/未知值一律 ``ConfigurationError``（reason
  ``corrupt_stored_record``），不猜测、不回显值/SQL/路径。

本模块只依赖标准库 ``sqlite3``/``json``/``hashlib``/``base64`` 与已冻结
Application 合同；不读取环境变量、不读时钟（时间只来自记录 DTO 与显式参数）、
不做授权/运行模式判断、不发起任何渠道 IO。

S6-04C 在同一文件追加了 ``SQLiteChannelStore``（``ChannelStore`` Port 的统一
SQLite 实现，见文件末尾本段）：在 migration 12/13 之上把 Plan/Listing/Submission/
Job/账号/售价与 SKU 占用效果打通为一个 store；Worker 原子方法
（``claim_job``/``claim_send``/``block_before_send``/``finalize_execution``）各自在
**单个** BEGIN IMMEDIATE 事务内完成存储态 CAS 与全量写入（含占用批次），任何失败
整笔回滚、零部分占用。
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone

from core.sales_packaging import BundleComponent

from commerce_ops.application.audit import AuditEvent, AuditResult

from commerce_ops.application.channel import (
    HTTP_HEADER_ALLOWLIST,
    AttemptKind,
    AttemptOutcome,
    BodySnapshotKind,
    Channel,
    ChannelAccount,
    ChannelError,
    ChannelListing,
    ListingLifecycleStatus,
    ChannelPriceRecord,
    FrozenPayload,
    Job,
    JobStatus,
    ListingContent,
    ListingMember,
    ListingPlan,
    ListingPlanStatus,
    ObservedSnapshot,
    PlanCheck,
    PlanMember,
    PlanValidation,
    SanitizedBody,
    SanitizedExchange,
    Submission,
    SubmissionAttempt,
    SubmissionOperation,
    SubmissionStatus,
    UncertainReason,
    can_transition,
    canonical_json_bytes,
    job_can_transition,
    parse_channel,
    parse_channel_account_status,
    parse_failure_kind,
    parse_job_status,
    parse_listing_lifecycle_status,
    parse_listing_mode,
    parse_listing_plan_status,
    parse_submission_operation,
    parse_submission_status,
    parse_uncertain_reason,
    plan_can_transition,
)
from commerce_ops.application.channel.descriptions import is_description_payload
from commerce_ops.application.channel.fixed_bundle import (
    bundle_units_per_sale, components_from_public, components_to_public,
)
from commerce_ops.application.channel.exchange import parse_body_snapshot_kind
from commerce_ops.application.channel.plans import ParisClassification, ParisPricing
from commerce_ops.application.channel.services import (
    OccupancyEffectKind,
    SkuOccupancyEffect,
    JOB_TYPE_UPDATE,
    _members_for_submission_listing,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.contracts import Capability, Source
from commerce_ops.application.inventory.allocation import (
    ChannelAllocation,
    ChannelMutationOutcome,
    OccupancyChange,
    OccupancyChangeStatus,
    apply_outcome,
    reconcile_change,
    validate_release_quantity,
)

from ._time import decode_datetime, encode_datetime
from .allocation_repository import (
    SQLiteChannelAllocationRepository,
    _read_allocation_row,
    _require_schema as _require_allocation_schema,
)
from .database import SQLiteDatabase

# ---------------------------------------------------------------- 表 / 稳定错误

_CHANNEL_TABLES = (
    "channel_accounts",
    "channel_price_records",
    "listing_plans",
    "listing_plan_snapshots",
    "listing_plan_members",
    "channel_listings",
    "channel_listing_members",
    "submissions",
    "submission_attempts",
    "channel_jobs",
    "channel_observed_snapshots",
)

# Job 租约时长（秒）：claim/heartbeat 后 lease_expires_at = at + 该时长；Worker 在
# 事务外执行渠道 IO 期间必须 heartbeat 续租，崩溃后租约过期即可被恢复为 unknown。
_JOB_LEASE_SECONDS = 300

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f]")
_WHITESPACE_RE = re.compile(r"\s")


def _schema_not_initialized() -> ConfigurationError:
    return ConfigurationError(
        "database schema is not initialized; run migrate() first",
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "channel storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored channel record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _conflict(reason: str) -> ConflictError:
    return ConflictError(
        "the channel record changed since it was read",
        details={"reason": reason},
    )


def _invalid_state(reason: str) -> InvalidStateError:
    return InvalidStateError(
        "the channel record is not in a state that allows this transition",
        details={"reason": reason},
    )


def _unknown_sku_error() -> InvalidStateError:
    return InvalidStateError(
        "the internal sku is not registered",
        details={"field": "internal_sku", "reason": "unknown_internal_sku"},
    )


def _not_found(field: str, reason: str) -> InvalidStateError:
    return InvalidStateError(
        "the channel record does not exist",
        details={"field": field, "reason": reason},
    )


def _require_schema(conn: sqlite3.Connection) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    placeholders = ", ".join("?" for _ in (*_CHANNEL_TABLES, "schema_migrations"))
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        f" AND name IN ({placeholders})",
        (*_CHANNEL_TABLES, "schema_migrations"),
    ).fetchone()
    if int(row[0]) != len(_CHANNEL_TABLES) + 1:
        raise _schema_not_initialized()


_FIXED_BUNDLE_TABLES = ("fixed_bundle_plan_members", "fixed_bundle_listing_members")


def _has_fixed_bundle_schema(conn: sqlite3.Connection) -> bool:
    placeholders = ", ".join("?" for _ in _FIXED_BUNDLE_TABLES)
    count = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        f" AND name IN ({placeholders})",
        _FIXED_BUNDLE_TABLES,
    ).fetchone()
    return int(count[0]) == len(_FIXED_BUNDLE_TABLES)


def _require_fixed_bundle_schema(conn: sqlite3.Connection) -> None:
    if not _has_fixed_bundle_schema(conn):
        raise _schema_not_initialized()


def _command_receipt(conn: sqlite3.Connection, actor: str, operation: str, key: str,
                     fingerprint: str) -> sqlite3.Row | None:
    if not _HEX64_RE.fullmatch(fingerprint):
        raise _invalid_state("invalid_command_fingerprint")
    row = conn.execute(
        "SELECT request_fingerprint, result_kind, result_id, result_aux, result_seq"
        " FROM channel_command_idempotency WHERE actor = ? AND operation = ?"
        " AND idempotency_key = ?",
        (actor, operation, key),
    ).fetchone()
    if row is not None and str(row["request_fingerprint"]) != fingerprint:
        raise _conflict("idempotency_key_reused")
    return row


def _load_command_receipt_result(conn: sqlite3.Connection,
                                 row: sqlite3.Row) -> ListingPlan | ChannelPriceRecord:
    kind = str(row["result_kind"])
    if kind == "plan":
        plan_id = str(row["result_id"])
        identity = conn.execute(
            _PLAN_IDENTITY_SELECT + " WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        snapshot = conn.execute(
            _PLAN_SNAPSHOT_SELECT + " WHERE plan_id = ? AND snapshot_seq = ?",
            (plan_id, int(row["result_seq"])),
        ).fetchone()
        if identity is None or snapshot is None:
            raise _corrupt_record()
        return _decode_plan_snapshot(conn, identity, snapshot)
    if kind == "price":
        found = conn.execute(
            _PRICE_SELECT + " WHERE channel_account_key = ? AND internal_sku = ?"
            " AND price_record_seq = ?",
            (str(row["result_aux"]), str(row["result_id"]), int(row["result_seq"])),
        ).fetchone()
        if found is None:
            raise _corrupt_record()
        return _decode_price_row(found)
    raise _corrupt_record()


def _insert_command_receipt(conn: sqlite3.Connection, *, actor: str, operation: str,
                            key: str, fingerprint: str, result_kind: str,
                            result_id: str, result_aux: str, result_seq: int) -> None:
    conn.execute(
        "INSERT INTO channel_command_idempotency"
        " (actor, operation, idempotency_key, request_fingerprint, result_kind,"
        "  result_id, result_aux, result_seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (actor, operation, key, fingerprint, result_kind, result_id, result_aux, result_seq),
    )


def _require_assigned(conn: sqlite3.Connection, internal_sku: str) -> None:
    """internal_sku 必须是已注册的不可变 sku_assignments 成员（稳定错误，不靠 FK）。"""
    row = conn.execute(
        "SELECT 1 FROM sku_assignments WHERE internal_sku = ? LIMIT 1",
        (internal_sku,),
    ).fetchone()
    if row is None:
        raise _unknown_sku_error()


def _require_account(conn: sqlite3.Connection, channel_account_key: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM channel_accounts WHERE channel_account_key = ? LIMIT 1",
        (channel_account_key,),
    ).fetchone()
    if row is None:
        raise _not_found("channel_account_key", "account_not_found")


def _require_listing(conn: sqlite3.Connection, account_key: str, listing_key: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM channel_listings"
        " WHERE channel_account_key = ? AND listing_key = ? LIMIT 1",
        (account_key, listing_key),
    ).fetchone()
    if row is None:
        raise _not_found("listing_key", "listing_not_found")


def _require_product(conn: sqlite3.Connection, product_key: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM sku_product_allocations WHERE product_key = ? LIMIT 1",
        (product_key,),
    ).fetchone()
    if row is None:
        raise _not_found("product_key", "product_not_found")


def _require_revision(conn: sqlite3.Connection, product_key: str, revision_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM product_revisions WHERE product_key = ? AND revision_id = ?"
        " LIMIT 1",
        (product_key, revision_id),
    ).fetchone()
    if row is None:
        raise _not_found("source_revision_id", "revision_not_found")


def _require_plan_exists(conn: sqlite3.Connection, plan_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM listing_plans WHERE plan_id = ? LIMIT 1", (plan_id,)
    ).fetchone()
    if row is None:
        raise _not_found("plan_id", "plan_not_found")


# ---------------------------------------------------------------- 键 / 值清洗


def _clean_key(value: object, *, field: str) -> str:
    """查询/写入键：非空、无首尾空白、无内部空白、无控制字符。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a non-empty string",
            details={"field": field, "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if _CONTROL_OR_SPACE_RE.search(cleaned) is not None or _WHITESPACE_RE.search(cleaned):
        raise InvalidArgumentError(
            f"{field} must not contain whitespace or control characters",
            details={"field": field, "reason": "invalid_token"},
        )
    return cleaned


def _clean_worker(value: object) -> str:
    """Worker 身份 token：与 actor 规则一致（非空 token，允许 ``system:`` 前缀）。"""
    return _clean_key(value, field="worker_id")


def _clean_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgumentError(
            "limit must be a positive integer",
            details={"field": "limit", "reason": "invalid_type"},
        )
    if value < 1:
        raise InvalidArgumentError(
            "limit must be a positive integer",
            details={"field": "limit", "reason": "not_positive"},
        )
    return value


def _canonical_text(row: sqlite3.Row, column: str) -> str:
    """文本列：非空、无首尾空白（存储规范值；带首尾空白即篡改/损坏）。"""
    value = row[column]
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored text")
    return value


def _optional_text(row: sqlite3.Row, column: str) -> str | None:
    value = row[column]
    if value is None:
        return None
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored optional text")
    return value


def _canonical_token(row: sqlite3.Row, column: str) -> str:
    value = _canonical_text(row, column)
    if _CONTROL_OR_SPACE_RE.search(value) or _WHITESPACE_RE.search(value):
        raise ValueError("invalid stored token")
    return value


def _optional_token(row: sqlite3.Row, column: str) -> str | None:
    value = _optional_text(row, column)
    if value is not None and (_CONTROL_OR_SPACE_RE.search(value) or _WHITESPACE_RE.search(value)):
        raise ValueError("invalid stored optional token")
    return value


def _int_column(row: sqlite3.Row, column: str) -> int:
    value = row[column]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("invalid stored integer")
    return value


def _bool_column(row: sqlite3.Row, column: str) -> bool:
    value = _int_column(row, column)
    if value not in (0, 1):
        raise ValueError("invalid stored boolean")
    return value == 1


def _ts(row: sqlite3.Row, column: str) -> datetime:
    return decode_datetime(_canonical_text(row, column))


def _optional_ts(row: sqlite3.Row, column: str) -> datetime | None:
    value = _optional_text(row, column)
    if value is None:
        return None
    try:
        return decode_datetime(value)
    except ValueError:
        raise ValueError("invalid stored optional timestamp") from None


def _optional_free_text(row: sqlite3.Row, column: str) -> str | None:
    value = _optional_text(row, column)
    if value is None:
        return None
    for ch in value:
        if (ord(ch) < 0x20 and ch not in "\t\n\r") or ord(ch) == 0x7F:
            raise ValueError("invalid stored free text")
    return value


# ---------------------------------------------------------------- canonical JSON 列


def _parse_strict_json(text: object) -> object:
    """严格 JSON 解析（拒绝非有限常量与重复键）；失败抛 ValueError。"""
    if not isinstance(text, str) or not text:
        raise ValueError("invalid stored json")
    try:
        return json.loads(
            text,
            parse_constant=_raise_non_finite,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid stored json") from exc


def _raise_non_finite(value: str) -> None:
    raise ValueError(f"non-finite constant {value!r} is not allowed")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, item in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = item
    return result


def _doc_column(row: sqlite3.Row, column: str) -> object:
    """canonical JSON 文本列 → 解析为文档；非 canonical（重编码不一致）即损坏。"""
    text = _canonical_text(row, column)
    try:
        document = _parse_strict_json(text)
    except ValueError:
        raise ValueError("invalid stored json") from None
    try:
        canonical = canonical_json_bytes(document).decode("utf-8")
    except InvalidArgumentError as exc:
        raise ValueError("invalid stored json") from exc
    if canonical != text:
        raise ValueError("stored json is not canonical")
    return document


def _optional_doc_column(row: sqlite3.Row, column: str) -> object | None:
    value = row[column]
    if value is None:
        return None
    return _doc_column(row, column)


def _doc_text(document: object) -> str:
    """把 JSON 安全文档序列化为 canonical 文本（存储用）。"""
    return canonical_json_bytes(document).decode("utf-8")


def _ts_doc(value: datetime) -> str:
    return encode_datetime(value)


# ---------------------------------------------------------------- payload


def _payload_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _decode_frozen_payload(
    *,
    payload_bytes: bytes | None,
    payload_sha256: str | None,
    schema_version: str | None,
    frozen_at: datetime | None,
) -> FrozenPayload | None:
    """从行列重构 FrozenPayload：bytes 内容哈希必须与存储 sha 一致（fail-closed）。"""
    if payload_bytes is None:
        if payload_sha256 is not None or schema_version is not None or frozen_at is not None:
            raise ValueError("invalid stored frozen payload shape")
        return None
    if (
        not isinstance(payload_bytes, bytes)
        or not payload_bytes
        or payload_sha256 is None
        or schema_version is None
        or frozen_at is None
    ):
        raise ValueError("invalid stored frozen payload shape")
    if not _HEX64_RE.fullmatch(payload_sha256):
        raise ValueError("invalid stored payload sha256")
    if _payload_sha256(payload_bytes) != payload_sha256:
        raise ValueError("stored payload hash does not match its bytes")
    if not isinstance(schema_version, str) or not schema_version:
        raise ValueError("invalid stored payload schema version")
    return FrozenPayload(
        payload_bytes=bytes(payload_bytes),
        payload_schema_version=schema_version,
        frozen_at=frozen_at,
    )


# ---------------------------------------------------------------- 共享解码约定


class _DecodeFailure(Exception):
    """内部损坏信号：解码器内部把非法存储形状标记为损坏（转成稳定公开错误）。"""


def _fail() -> None:
    raise _DecodeFailure()


# ---------------------------------------------------------------- 文档形状辅助

# 敏感命名键检测器（与合同层 ``_common.SENSITIVE_KEY_PATTERNS`` 同一语义：大小写
# 无关、忽略 _/-，按子串命中 token/secret/password/credential/private_key/
# api_key/authorization/auth/access_key/session/cookie 等）。config/observed 等
# JSON 列**不得承载真实 secret**：写侧（Repository put/保存前）拒绝落库，读侧
# （解码）对绕过 Repository 的篡改 fail-closed。
_ACCOUNT_CONFIG_SENSITIVE = ("token", "secret", "password", "credential", "privatekey",
                             "apikey", "authorization", "auth", "accesskey", "session",
                             "cookie")


def _matches_sensitive_key(key: str) -> bool:
    lowered = key.lower().replace("_", "").replace("-", "")
    return any(pattern in lowered for pattern in _ACCOUNT_CONFIG_SENSITIVE)


def _ensure_no_sensitive_keys(doc: Mapping[object, object], *, field: str) -> None:
    """读侧复核：JSON 列出现敏感命名键（或非法键）即视为损坏（fail-closed）。"""
    for raw_key in doc:
        if not isinstance(raw_key, str) or _matches_sensitive_key(raw_key):
            _fail()


def _reject_sensitive_keys(doc: Mapping[object, object], *, field: str) -> None:
    """写侧门禁：保存前拒绝敏感命名键（稳定 InvalidArgumentError，不回显键值）。"""
    for raw_key in doc:
        if not isinstance(raw_key, str) or _matches_sensitive_key(raw_key):
            raise InvalidArgumentError(
                f"{field} must not carry sensitive values",
                details={"field": field, "reason": "sensitive_key"},
            )


def _doc_mapping(doc: object, *, field: str) -> dict[str, object]:
    if not isinstance(doc, Mapping):
        _fail()
    result: dict[str, object] = {}
    for raw_key, item in doc.items():
        if not isinstance(raw_key, str) or not raw_key or raw_key != raw_key.strip():
            _fail()
        result[raw_key] = item
    return result


# ===========================================================================
# Channel Account
# ===========================================================================

_ACCOUNT_SELECT = (
    "SELECT channel_account_key, channel, display_name, status, credential_ref,"
    " config_profile, created_at FROM channel_accounts"
)

_ACCOUNT_MUTABLE = ("display_name", "status", "credential_ref", "config_profile")


def _account_doc(account: ChannelAccount) -> dict[str, object]:
    return {key: item for key, item in (account.config_profile or {}).items()}


def _decode_account_row(row: sqlite3.Row) -> ChannelAccount:
    try:
        config_doc = _doc_column(row, "config_profile")
        config = _doc_mapping(config_doc, field="config_profile")
        _ensure_no_sensitive_keys(config, field="config_profile")
        return ChannelAccount(
            channel=parse_channel(_canonical_text(row, "channel")),
            channel_account_key=_canonical_token(row, "channel_account_key"),
            display_name=_canonical_text(row, "display_name"),
            credential_ref=_canonical_token(row, "credential_ref"),
            status=parse_channel_account_status(_canonical_text(row, "status")),
            config_profile=config,
            created_at=_ts(row, "created_at"),
        )
    except _DecodeFailure:
        raise _corrupt_record() from None
    except (ValueError, TypeError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


# ---------------------------------------------------------------- conn 级写辅助
# （S6-04C SQLiteChannelStore 与窄 Repository 共用；每个写函数都假定调用方已在
# 单个 BEGIN IMMEDIATE 事务内执行 —— 本模块不发隐式事务。）


def _insert_account_row(conn: sqlite3.Connection, account: ChannelAccount) -> None:
    """写入一条 Channel Account 行（身份/渠道/创建时间不可改写）。"""
    conn.execute(
        "INSERT INTO channel_accounts"
        " (channel_account_key, channel, display_name, status,"
        "  credential_ref, config_profile, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            account.channel_account_key,
            account.channel.value,
            account.display_name,
            account.status.value,
            account.credential_ref,
            _doc_text(_account_doc(account)),
            encode_datetime(account.created_at),
        ),
    )


def _update_account_row(conn: sqlite3.Connection, current: ChannelAccount) -> None:
    """受控更新账号可写字段（display_name/status/credential_ref/config_profile）。"""
    conn.execute(
        "UPDATE channel_accounts SET display_name = ?, status = ?,"
        " credential_ref = ?, config_profile = ?"
        " WHERE channel_account_key = ?",
        (
            current.display_name,
            current.status.value,
            current.credential_ref,
            _doc_text(_account_doc(current)),
            current.channel_account_key,
        ),
    )


def _assert_account_change_allowed(
    previous: ChannelAccount, current: ChannelAccount
) -> None:
    """账号受控更新校验：身份/渠道/创建时间不可改写（其余字段可更新）。"""
    changed = {
        field.name
        for field in dataclasses.fields(ChannelAccount)
        if getattr(previous, field.name) != getattr(current, field.name)
    }
    illegal = changed - set(_ACCOUNT_MUTABLE)
    if illegal:
        raise _conflict("account_identity_changed")


def _append_audit_event_locked(
    database: SQLiteDatabase, conn: sqlite3.Connection, event: AuditEvent
) -> None:
    """在同一显式事务内追加审计事件（账号 upsert 的复合写方复用）。

    惰性导入 audit Repository，避开 ``infrastructure.sqlite`` ↔
    ``infrastructure.audit`` 的模块级循环；追加原语自身不 begin/commit/rollback，
    由调用方事务整体提交或回滚（重复 event_id → ConflictError 导致整体回滚）。
    """
    from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository

    SQLiteAuditEventRepository(database).append_locked(conn, event)


def _closed_listing_release_is_proven_locked(conn: sqlite3.Connection, listing_key: str) -> bool:
    rows = conn.execute(
        "SELECT change_summary FROM audit_events WHERE action='channel.closed_listing.release.confirm'"
        " AND object_type='channel.listing' AND object_id=? AND result='success'",
        (listing_key,),
    ).fetchall()
    for row in rows:
        try:
            summary = json.loads(row["change_summary"] or "{}")
        except (ValueError, TypeError):
            continue
        if (isinstance(summary, dict) and summary.get("remote_status") == "closed"
                and summary.get("released_units", 0) > 0
                and isinstance(summary.get("remote_fingerprint"), str)):
            return True
    return False


def _closed_listing_release_state_locked(
    conn: sqlite3.Connection, channel_account_key: str, listing_key: str,
    remote_item_ids: Sequence[str] = (),
) -> dict[str, object]:
    """Strict local provenance for one native single-SKU listing release."""
    listing = _load_listing(conn, channel_account_key, listing_key)
    if listing is None:
        raise _not_found("listing_key", "listing_not_found")
    if (listing.channel is not Channel.MERCADO_LIBRE or listing.listing_mode != "one_listing_per_sku"
            or len(listing.members) != 1 or listing.external_listing_id is None):
        raise _conflict("closed_listing_release_listing_unsupported")
    member = listing.members[0]
    if member.packaging_kind != "uniform":
        raise _conflict("closed_listing_release_packaging_unsupported")
    if listing.lifecycle_status is ListingLifecycleStatus.STOPPED and _closed_listing_release_is_proven_locked(conn, listing_key):
        raise _conflict("closed_listing_already_released")
    if listing.lifecycle_status is not ListingLifecycleStatus.ACTIVE:
        raise _conflict("closed_listing_release_requires_active_listing")
    plan = _load_latest_plan_snapshot(conn, listing.created_from_plan_id)
    source_rows = conn.execute(
        _SUBMISSION_SELECT + " WHERE channel_account_key=? AND listing_key=?",
        (channel_account_key, listing_key),
    ).fetchall()
    sources = [_decode_submission_row(conn, row) for row in source_rows
               if row["operation"] == SubmissionOperation.PUBLISH.value
               and row["status"] == SubmissionStatus.SUCCEEDED.value
               and row["plan_id"] == listing.created_from_plan_id]
    if plan is None or len(sources) != 1:
        raise _conflict("closed_listing_release_source_missing")
    plan_member = next((candidate for candidate in plan.members if candidate.internal_sku == member.internal_sku), None)
    if plan_member is None or plan_member.required_base_units <= 0 or plan_member.units_per_sale != 1:
        raise _conflict("closed_listing_release_source_mismatch")
    source = sources[0]
    source_change_id, _ = _store_occupancy_change_id(source.submission_id, member.internal_sku, channel_account_key)
    source_history = conn.execute(
        "SELECT quantity_delta,confirmed_after,unknown_after,status FROM occupancy_change_history WHERE change_id=? ORDER BY rowid",
        (source_change_id,),
    ).fetchall()
    units = plan_member.required_base_units
    valid_source_history = (
        len(source_history) == 2
        and source_history[0]["status"] == "reserved"
        and _int_column(source_history[0], "quantity_delta") == units
        and _int_column(source_history[0], "confirmed_after") == 0
        and _int_column(source_history[0], "unknown_after") == units
        and source_history[1]["status"] == "succeeded"
        and _int_column(source_history[1], "quantity_delta") == units
        and _int_column(source_history[1], "confirmed_after") == units
        and _int_column(source_history[1], "unknown_after") == 0
    )
    if not valid_source_history:
        raise _conflict("closed_listing_release_publish_proof_invalid")
    allocation = conn.execute(
        "SELECT confirmed_quantity,unknown_exposure_quantity,writer_type,writer_id,writer_state"
        " FROM channel_allocations WHERE internal_sku=? AND channel_account_key=?",
        (member.internal_sku, channel_account_key),
    ).fetchone()
    if (allocation is None or _int_column(allocation, "confirmed_quantity") != plan_member.required_base_units
            or _int_column(allocation, "unknown_exposure_quantity") != 0
            or allocation["writer_type"] != "change" or allocation["writer_id"] != source_change_id
            or allocation["writer_state"] != "succeeded"):
        raise _conflict("closed_listing_release_allocation_changed")
    from commerce_ops.infrastructure.sqlite.packaging_occupancy import get_packaging_link_occupancy_locked
    link_exposure = get_packaging_link_occupancy_locked(
        conn, account_key=channel_account_key, listing_key=listing_key, member_key=member.member_key,
    )
    if link_exposure != (plan_member.required_base_units, 0):
        raise _conflict("closed_listing_release_link_occupancy_changed")
    sibling_rows = conn.execute(
        _LISTING_SELECT + " WHERE channel_account_key=? ORDER BY listing_key", (channel_account_key,)
    ).fetchall()
    siblings = [_decode_listing_row(conn, row) for row in sibling_rows]
    for sibling in siblings:
        if sibling.listing_key == listing_key or member.internal_sku not in sibling.member_skus:
            continue
        if sibling.lifecycle_status is ListingLifecycleStatus.EXTERNAL_DELETED:
            continue
        if sibling.lifecycle_status is ListingLifecycleStatus.STOPPED and _closed_listing_release_is_proven_locked(conn, sibling.listing_key):
            continue
        raise _conflict("closed_listing_release_other_listing_exists")
    relevant_siblings = [row for row in siblings if member.internal_sku in row.member_skus]
    unresolved = conn.execute(
        "SELECT 1 FROM submissions s JOIN channel_jobs j ON j.submission_id=s.submission_id"
        " LEFT JOIN channel_listing_members m ON m.channel_account_key=s.channel_account_key AND m.listing_key=s.listing_key"
        " WHERE s.channel_account_key=? AND m.internal_sku=? AND"
        " (s.status IN ('queued','sending','reconciling','unknown') OR j.status IN ('pending','running','unknown')) LIMIT 1",
        (channel_account_key, member.internal_sku),
    ).fetchone()
    if unresolved is not None:
        raise _conflict("closed_listing_release_has_inflight_job")
    if _inventory_distribution_blocks_skus(conn, (member.internal_sku,)):
        raise _conflict("closed_listing_release_has_pending_inventory_distribution")
    reallocation = conn.execute(
        "SELECT 1 FROM reallocation_plans p JOIN reallocation_plan_steps s ON s.plan_id=p.plan_id"
        " WHERE p.internal_sku=? AND s.channel_account_key=?"
        " AND p.status IN ('draft','approved','decreasing','increasing','unknown','needs_review') LIMIT 1",
        (member.internal_sku, channel_account_key),
    ).fetchone()
    if reallocation is not None:
        raise _conflict("closed_listing_release_has_pending_reallocation")
    item_ids = tuple(sorted(set(remote_item_ids)))
    if item_ids:
        placeholders = ",".join("?" for _ in item_ids)
        prior_sale = conn.execute(
            f"SELECT 1 FROM sales_inventory_order_items WHERE account_key=? AND item_id IN ({placeholders})"
            " AND source_quantity>0 LIMIT 1",
            (channel_account_key, *item_ids),
        ).fetchone()
        raw_order = conn.execute(
            "SELECT 1 FROM sales_orders o, json_each(o.item_rows_json) item"
            f" WHERE o.account_key=? AND json_extract(item.value,'$.item_id') IN ({placeholders}) LIMIT 1",
            (channel_account_key, *item_ids),
        ).fetchone()
        if prior_sale is not None or raw_order is not None:
            raise _conflict("closed_listing_release_local_sales_exist")
    payload = {
        "account": channel_account_key, "listing": listing_key,
        "external_listing_id": listing.external_listing_id, "sku": member.internal_sku,
        "seller_sku": member.effective_seller_sku, "plan_id": plan.plan_id,
        "plan_member_units": plan_member.required_base_units, "source_submission_id": source.submission_id,
        "source_change_id": source_change_id, "confirmed": _int_column(allocation, "confirmed_quantity"),
        "unknown": _int_column(allocation, "unknown_exposure_quantity"), "writer_id": allocation["writer_id"],
        "link_confirmed": link_exposure[0], "link_unknown": link_exposure[1],
        "remote_item_ids": item_ids,
        "siblings": [(row.listing_key, row.lifecycle_status.value, sorted(row.member_skus)) for row in relevant_siblings],
    }
    fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"listing": listing, "internal_sku": member.internal_sku,
            "seller_sku": member.effective_seller_sku, "release_units": plan_member.required_base_units,
            "packaging_id": plan.packaging_id,
            "fingerprint": fingerprint, "source_submission_id": source.submission_id}


class SQLiteChannelAccountRepository:
    """Channel Account 持久化（migration 13 ``channel_accounts``）。

    - 多账号、无 tenant_id；channel_account_key 全局唯一（跨渠道）。
    - 只保存 ``credential_ref`` 不透明引用；真实 secret 永不入库。
    - ``create`` 幂等（同账号同内容重放）；``save(previous, current)`` 以整记录
      乐观 CAS 做受控更新（只允许 display_name/status/credential_ref/
      config_profile 变化，身份/渠道/创建时间不可改写，行不可删除）。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def create(self, account: ChannelAccount) -> ChannelAccount:
        """创建账号；同 key 同内容重放幂等、异内容稳定冲突。"""
        if not isinstance(account, ChannelAccount):
            raise TypeError("account must be a ChannelAccount")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = conn.execute(
                    _ACCOUNT_SELECT + " WHERE channel_account_key = ?",
                    (account.channel_account_key,),
                ).fetchone()
                if row is not None:
                    stored = _decode_account_row(row)
                    if stored == account:
                        return stored
                    raise _conflict("account_content_mismatch")
                _insert_account_row(conn, account)
                inserted = conn.execute(
                    _ACCOUNT_SELECT + " WHERE channel_account_key = ?",
                    (account.channel_account_key,),
                ).fetchone()
                if inserted is None:
                    raise _corrupt_record()
                return _decode_account_row(inserted)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get(self, channel_account_key: object) -> ChannelAccount | None:
        cleaned = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _ACCOUNT_SELECT + " WHERE channel_account_key = ?", (cleaned,)
            ).fetchone()
            return _decode_account_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list(self) -> tuple[ChannelAccount, ...]:
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _ACCOUNT_SELECT + " ORDER BY channel, channel_account_key"
            ).fetchall()
            return tuple(_decode_account_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save(self, previous: ChannelAccount, current: ChannelAccount) -> ChannelAccount:
        """受控更新：身份/渠道/创建时间不可变；只允许展示名/状态/credential_ref/
        配置快照变化。存行与 ``previous`` 完全一致才允许写入（乐观 CAS）。"""
        if not isinstance(previous, ChannelAccount) or not isinstance(current, ChannelAccount):
            raise TypeError("previous and current must be ChannelAccount instances")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = conn.execute(
                    _ACCOUNT_SELECT + " WHERE channel_account_key = ?",
                    (current.channel_account_key,),
                ).fetchone()
                if row is None:
                    raise _not_found("channel_account_key", "account_not_found")
                stored = _decode_account_row(row)
                if stored != previous:
                    raise _conflict("account_state_conflict")
                if stored == current:
                    return stored
                _assert_account_change_allowed(previous, current)
                _update_account_row(conn, current)
                updated = conn.execute(
                    _ACCOUNT_SELECT + " WHERE channel_account_key = ?",
                    (current.channel_account_key,),
                ).fetchone()
                if updated is None:
                    raise _corrupt_record()
                return _decode_account_row(updated)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


# ===========================================================================
# Channel price history
# ===========================================================================

_PRICE_SELECT = (
    "SELECT channel_account_key, channel, internal_sku, price_record_seq, amount,"
    " currency, set_by, occurred_at, note, packaging_id FROM channel_price_records"
)
_PRICE_ORDER = " ORDER BY channel_account_key, internal_sku, price_record_seq"


# set_by 存储约定：None/空串 → ''；非空为身份 token。decode 时 '' 重新归一为 None
# （ChannelPriceRecord 构造器把 None/'' 都归一为 ''）。
def _price_set_by(row: sqlite3.Row) -> str:
    value = _canonical_text(row, "set_by")
    if not value:
        return ""
    if _CONTROL_OR_SPACE_RE.search(value) or _WHITESPACE_RE.search(value):
        raise ValueError("invalid stored token")
    return value


def _decode_price_row(row: sqlite3.Row) -> ChannelPriceRecord:
    try:
        set_by = _price_set_by(row)
        note = _optional_free_text(row, "note")
        return ChannelPriceRecord(
            channel=parse_channel(_canonical_text(row, "channel")),
            channel_account_key=_canonical_token(row, "channel_account_key"),
            internal_sku=_canonical_token(row, "internal_sku"),
            amount=_int_column(row, "amount"),
            currency="CLP",
            set_by=None if set_by == "" else set_by,
            occurred_at=_ts(row, "occurred_at"),
            note=note,
            packaging_id=_optional_token(row, "packaging_id"),
        )
    except _DecodeFailure:
        raise _corrupt_record() from None
    except (ValueError, TypeError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _account_channel(conn: sqlite3.Connection, account_key: str) -> Channel:
    """从账号行读取渠道 token（price/snapshot 去正规化列与账号行一致性的读侧复核）。"""
    row = conn.execute(
        "SELECT channel FROM channel_accounts WHERE channel_account_key = ? LIMIT 1",
        (account_key,),
    ).fetchone()
    if row is None:
        raise _not_found("channel_account_key", "account_not_found")
    return parse_channel(str(row[0]))


def _listing_channel(conn: sqlite3.Connection, account_key: str, listing_key: str) -> Channel:
    row = conn.execute(
        "SELECT channel FROM channel_listings"
        " WHERE channel_account_key = ? AND listing_key = ? LIMIT 1",
        (account_key, listing_key),
    ).fetchone()
    if row is None:
        raise _not_found("listing_key", "listing_not_found")
    return parse_channel(str(row[0]))


class SQLiteChannelPriceRepository:
    """CLP 售价历史（migration 13 ``channel_price_records``）。

    - 粒度 = (channel_account_key, internal_sku)；记录**追加式**不可改写。
    - ``append`` 幂等：与 (account, sku) 尾部记录逐字段一致的重放返回既有记录；
      早于尾部 ``occurred_at`` 的保存拒绝（Repository 保证时间单调）。
    - ``current`` = 该 (account, sku) 序数最大的记录（追加序即权威；缺失 = None，
      绝不返回 0）；``list`` 升序返回历史、可选 ``limit`` 返回最近 N 条。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def append(self, record: ChannelPriceRecord) -> ChannelPriceRecord:
        """追加一条售价记录；与尾部一致的重放幂等；时间回退/未知 SKU/未知账号拒绝。"""
        if not isinstance(record, ChannelPriceRecord):
            raise TypeError("record must be a ChannelPriceRecord")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                _require_account(conn, record.channel_account_key)
                _require_assigned(conn, record.internal_sku)
                if _account_channel(conn, record.channel_account_key) != record.channel:
                    raise InvalidArgumentError(
                        "price record channel does not match its account",
                        details={"field": "channel", "reason": "channel_mismatch"},
                    )
                tail = conn.execute(
                    _PRICE_SELECT
                    + " WHERE channel_account_key = ? AND internal_sku = ?"
                    + " AND packaging_id IS ?"
                    + " ORDER BY price_record_seq DESC LIMIT 1",
                    (record.channel_account_key, record.internal_sku, record.packaging_id),
                ).fetchone()
                if tail is not None:
                    tail_record = _decode_price_row(tail)
                    if tail_record == record:
                        return tail_record
                    if record.occurred_at < tail_record.occurred_at:
                        raise _invalid_state("price_history_regression")
                    next_seq = _int_column(tail, "price_record_seq") + 1
                else:
                    next_seq = 1
                global_tail = conn.execute(
                    "SELECT MAX(price_record_seq) FROM channel_price_records"
                    " WHERE channel_account_key = ? AND internal_sku = ?",
                    (record.channel_account_key, record.internal_sku),
                ).fetchone()
                next_seq = (int(global_tail[0]) if global_tail and global_tail[0] is not None else 0) + 1
                conn.execute(
                    "INSERT INTO channel_price_records"
                    " (channel_account_key, channel, internal_sku, price_record_seq,"
                    "  amount, currency, set_by, occurred_at, note, packaging_id)"
                    " VALUES (?, ?, ?, ?, ?, 'CLP', ?, ?, ?, ?)",
                    (
                        record.channel_account_key,
                        record.channel.value,
                        record.internal_sku,
                        next_seq,
                        record.amount,
                        record.set_by,
                        encode_datetime(record.occurred_at),
                        record.note,
                        record.packaging_id,
                    ),
                )
                inserted = conn.execute(
                    _PRICE_SELECT
                    + " WHERE channel_account_key = ? AND internal_sku = ?"
                    + " AND packaging_id IS ?"
                    + " AND price_record_seq = ?",
                    (record.channel_account_key, record.internal_sku, record.packaging_id, next_seq),
                ).fetchone()
                if inserted is None:
                    raise _corrupt_record()
                return _decode_price_row(inserted)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def current(
        self, channel_account_key: object, internal_sku: object, packaging_id: object = None
    ) -> ChannelPriceRecord | None:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        sku = _clean_key(internal_sku, field="internal_sku")
        package = _clean_key(packaging_id, field="packaging_id") if packaging_id is not None else None
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _PRICE_SELECT
                + " WHERE channel_account_key = ? AND internal_sku = ?"
                + " AND packaging_id IS ?"
                + " ORDER BY price_record_seq DESC LIMIT 1",
                (account_key, sku, package),
            ).fetchone()
            return _decode_price_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list(
        self,
        channel_account_key: object,
        internal_sku: object,
        *,
        limit: object | None = None,
        packaging_id: object = None,
    ) -> Sequence[ChannelPriceRecord]:
        """升序返回 (account, sku) 完整售价历史；limit 返回最近 N 条（仍升序）。"""
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        sku = _clean_key(internal_sku, field="internal_sku")
        package = _clean_key(packaging_id, field="packaging_id") if packaging_id is not None else None
        cleaned_limit: int | None = None
        if limit is not None:
            cleaned_limit = _clean_limit(limit)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            base = _PRICE_SELECT + " WHERE channel_account_key = ? AND internal_sku = ? AND packaging_id IS ?"
            if cleaned_limit is None:
                rows = conn.execute(base + _PRICE_ORDER, (account_key, sku, package)).fetchall()
            else:
                rows = conn.execute(
                    base + " ORDER BY price_record_seq DESC LIMIT ?",
                    (account_key, sku, package, cleaned_limit),
                ).fetchall()
                rows = tuple(reversed(rows))
            return tuple(_decode_price_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


# ===========================================================================
# Listing Plan（身份 + 追加式快照 + 快照成员）
# ===========================================================================

_PLAN_IDENTITY_SELECT = (
    "SELECT plan_id, channel, channel_account_key, product_key, source_revision_id,"
    " listing_mode, adapter_version, rules_version, schema_version, created_by,"
    " created_at FROM listing_plans"
)

_PLAN_SNAPSHOT_SELECT = (
    "SELECT plan_id, snapshot_seq, status, stale, stale_reasons_json, content_json,"
    " account_config_json, hero_version_refs_json, validation_json, updated_at,"
    " frozen_payload_bytes, frozen_payload_sha256, payload_schema_version,"
    " payload_frozen_at, confirmed_by, confirmed_at, canceled_reason, canceled_by,"
    " canceled_at, packaging_id, packaging_version FROM listing_plan_snapshots"
)

_PLAN_MEMBER_SELECT = (
    "SELECT plan_id, snapshot_seq, member_ordinal, internal_sku, variant_key,"
    " price_clp, publish_quantity, units_per_sale, seller_sku"
    " FROM listing_plan_members"
)

_FIXED_BUNDLE_PLAN_MEMBER_SELECT = (
    "SELECT plan_id, snapshot_seq, member_ordinal, sale_identity, product_key,"
    " internal_sku, variant_key, price_clp, publish_quantity, units_per_sale,"
    " seller_sku, packaging_id, packaging_version, packaging_name, components_json,"
    " hero_sha256, detail_sha256s_json"
    " FROM fixed_bundle_plan_members"
)


# content_json 文档键：必填五键（category_id/title/description/attributes/
# catalog_snapshot_hash）；``variation_attributes`` 为 S7-01t 新增第六键。字段属于
# 既有 canonical content_json 快照（不新增 SQL 列/migration），历史五键文档
# 读取时按空映射升级；v13-v16 既有数据可无损读取。
_CONTENT_DOC_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "category_id",
        "title",
        "description",
        "attributes",
        "catalog_snapshot_hash",
    }
)
_CONTENT_DOC_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"variation_attributes", "paris_classification", "paris_pricing", "paris_description_attribute_id", "inventory_policy"} | _CONTENT_DOC_REQUIRED_KEYS
)


def _content_doc(content: ListingContent, inventory_policy: object = "legacy_local") -> dict[str, object]:
    """ListingContent → content_json 文档；缺省可选字段不改变旧文档形状。"""
    document: dict[str, object] = {
        "category_id": content.category_id,
        "title": content.title,
        "description": content.description,
        "attributes": dict(content.attributes),
        "catalog_snapshot_hash": content.catalog_snapshot_hash,
        "variation_attributes": {
            sku: dict(per_sku)
            for sku, per_sku in content.variation_attributes.items()
        },
    }
    policy = getattr(inventory_policy, "value", inventory_policy)
    if policy != "legacy_local":
        document["inventory_policy"] = policy
    if content.paris_classification is not None:
        document["paris_classification"] = content.paris_classification.to_public()
    if content.paris_pricing is not None:
        document["paris_pricing"] = content.paris_pricing.to_public()
    if content.paris_description_attribute_id is not None:
        document["paris_description_attribute_id"] = content.paris_description_attribute_id
    return document


def _decode_content_doc(doc: object) -> ListingContent:
    """严格解码 content_json（canonical 文本已由 ``_doc_column`` 复核）。

    - 接受历史五键、含 ``variation_attributes`` 的文档，以及可选
      ``paris_classification`` / ``paris_pricing``；缺省扩展不改写旧快照。未知键 / 缺必填键 / 坏形状
      一律损坏（fail-closed，不静默丢值）。
    - 嵌套结构只透传 JSON 安全标量：SKU/attribute id 与值 token 语义（空白/控制
      字符/重复归一身份/值类型）与成员 SKU 引用一致性交由 ``ListingContent`` /
      ``ListingPlan`` 构造器复核（失败 → corrupt_stored_record）。
    """
    mapping = _doc_mapping(doc, field="content")
    if not isinstance(mapping, dict):
        _fail()
    if not _CONTENT_DOC_REQUIRED_KEYS.issubset(mapping) or (
        set(mapping) - _CONTENT_DOC_ALLOWED_KEYS
    ):
        _fail()
    if "inventory_policy" in mapping and mapping["inventory_policy"] not in ("legacy_local", "channel_direct"):
        _fail()
    for key in ("category_id", "title", "description"):
        if not isinstance(mapping[key], str):
            _fail()
    if not isinstance(mapping["attributes"], Mapping):
        _fail()
    attributes: dict[str, object] = {}
    for raw_key, item in mapping["attributes"].items():
        if not isinstance(raw_key, str) or not isinstance(item, str):
            _fail()
        attributes[raw_key] = item
    catalog_hash = mapping["catalog_snapshot_hash"]
    if catalog_hash is not None and not isinstance(catalog_hash, str):
        _fail()
    variation_doc = mapping.get("variation_attributes")
    variation_attributes: dict[str, dict[str, str]] = {}
    if variation_doc is not None:
        if not isinstance(variation_doc, Mapping):
            _fail()
        for raw_sku, per_sku in variation_doc.items():
            if not isinstance(raw_sku, str) or not raw_sku or raw_sku != raw_sku.strip():
                _fail()
            if not isinstance(per_sku, Mapping):
                _fail()
            per_sku_doc: dict[str, str] = {}
            for raw_attribute_id, item in per_sku.items():
                if (
                    not isinstance(raw_attribute_id, str)
                    or not raw_attribute_id
                    or raw_attribute_id != raw_attribute_id.strip()
                    or not isinstance(item, str)
                ):
                    _fail()
                per_sku_doc[raw_attribute_id] = item
            variation_attributes[raw_sku] = per_sku_doc
    paris_classification = None
    if "paris_classification" in mapping:
        classification_doc = mapping["paris_classification"]
        if not isinstance(classification_doc, Mapping) or set(classification_doc) != {
            "family_id", "category_id"
        }:
            _fail()
        if not all(isinstance(classification_doc[key], str) for key in ("family_id", "category_id")):
            _fail()
        paris_classification = ParisClassification(
            family_id=classification_doc["family_id"],
            category_id=classification_doc["category_id"],
        )
    paris_pricing = None
    if "paris_pricing" in mapping:
        pricing_doc = mapping["paris_pricing"]
        required_pricing_keys = {"store_price_id", "price_type_id"}
        allowed_pricing_keys = required_pricing_keys | {"additional_store_price_ids", "price_overrides"}
        if (not isinstance(pricing_doc, Mapping)
                or not required_pricing_keys.issubset(pricing_doc)
                or set(pricing_doc) - allowed_pricing_keys):
            _fail()
        if not all(isinstance(pricing_doc[key], str) for key in ("store_price_id", "price_type_id")):
            _fail()
        additional_ids = pricing_doc.get("additional_store_price_ids", [])
        overrides = pricing_doc.get("price_overrides", {})
        if (not isinstance(additional_ids, list) or not all(isinstance(item, str) for item in additional_ids)
                or not isinstance(overrides, Mapping)):
            _fail()
        paris_pricing = ParisPricing(
            store_price_id=pricing_doc["store_price_id"],
            price_type_id=pricing_doc["price_type_id"],
            additional_store_price_ids=tuple(additional_ids),
            price_overrides=overrides,
        )
    paris_description_attribute_id = mapping.get("paris_description_attribute_id")
    if paris_description_attribute_id is not None and not isinstance(paris_description_attribute_id, str):
        _fail()
    return ListingContent(
        category_id=mapping["category_id"],
        title=mapping["title"],
        description=mapping["description"],
        attributes=attributes,
        catalog_snapshot_hash=catalog_hash,
        variation_attributes=variation_attributes,
        paris_classification=paris_classification,
        paris_pricing=paris_pricing,
        paris_description_attribute_id=paris_description_attribute_id,
    )


def _validation_doc(validation: PlanValidation) -> list[dict[str, object]]:
    return [
        {
            "check": check.check,
            "ok": check.ok,
            "checked_at": _ts_doc(check.checked_at),
            "message": check.message,
            "supported_packaging_attributes": list(check.supported_packaging_attributes),
        }
        for check in validation.checks
    ]


def _decode_validation_doc(doc: object) -> PlanValidation:
    if not isinstance(doc, list):
        _fail()
    checks: list[PlanCheck] = []
    for item in doc:
        if not isinstance(item, Mapping):
            _fail()
        if item.get("check") is None or item.get("ok") is None:
            _fail()
        message = item.get("message")
        if message is not None and not isinstance(message, str):
            _fail()
        checked_at_raw = item.get("checked_at")
        if not isinstance(checked_at_raw, str):
            _fail()
        try:
            checked_at = decode_datetime(checked_at_raw)
        except ValueError:
            _fail()
        checks.append(
            PlanCheck(
                check=item["check"],
                ok=item["ok"],
                checked_at=checked_at,
                message=message,
                supported_packaging_attributes=tuple(
                    item.get("supported_packaging_attributes") or ()
                ),
            )
        )
    return PlanValidation(checks=tuple(checks))


def _string_list_doc(values: Sequence[str]) -> list[str]:
    return list(values)


def _decode_string_list_doc(doc: object, *, field: str) -> tuple[str, ...]:
    if not isinstance(doc, list):
        _fail()
    result: list[str] = []
    for item in doc:
        if not isinstance(item, str) or not item or item != item.strip():
            _fail()
        result.append(item)
    return tuple(result)


def _decode_plan_member_row(row: sqlite3.Row) -> PlanMember:
    return PlanMember(
        internal_sku=_canonical_token(row, "internal_sku"),
        variant_key=_canonical_token(row, "variant_key"),
        price_clp=_int_column(row, "price_clp"),
        publish_quantity=_int_column(row, "publish_quantity"),
        units_per_sale=_int_column(row, "units_per_sale"),
        seller_sku=_optional_token(row, "seller_sku"),
    )


def _load_plan_members(
    conn: sqlite3.Connection, plan_id: str, snapshot_seq: int, product_key: str
) -> tuple[PlanMember, ...]:
    scalar_rows = conn.execute(
        _PLAN_MEMBER_SELECT
        + " WHERE plan_id = ? AND snapshot_seq = ? ORDER BY member_ordinal",
        (plan_id, snapshot_seq),
    ).fetchall()
    bundle_rows = (
        conn.execute(
            _FIXED_BUNDLE_PLAN_MEMBER_SELECT
            + " WHERE plan_id = ? AND snapshot_seq = ? ORDER BY member_ordinal",
            (plan_id, snapshot_seq),
        ).fetchall()
        if _has_fixed_bundle_schema(conn) else ()
    )
    if scalar_rows and bundle_rows:
        raise _corrupt_record()
    if bundle_rows:
        if len(bundle_rows) != 1 or _int_column(bundle_rows[0], "member_ordinal") != 1:
            raise _corrupt_record()
        row = bundle_rows[0]
        if _canonical_token(row, "product_key") != product_key:
            raise _corrupt_record()
        components_doc = _doc_column(row, "components_json")
        if not isinstance(components_doc, list):
            raise _corrupt_record()
        try:
            components = components_from_public(components_doc)
        except (ValueError, TypeError, InvalidArgumentError):
            raise _corrupt_record() from None
        normalized_doc = components_to_public(components)
        if normalized_doc != components_doc:
            raise _corrupt_record()
        try:
            _require_bundle_components_product(conn, product_key, components)
        except ConflictError:
            raise _corrupt_record() from None
        try:
            member = PlanMember(
                internal_sku=_optional_token(row, "internal_sku"),
                variant_key=_optional_token(row, "variant_key"),
                price_clp=_int_column(row, "price_clp"),
                publish_quantity=_int_column(row, "publish_quantity"),
                units_per_sale=_int_column(row, "units_per_sale"),
                seller_sku=_optional_token(row, "seller_sku"),
                sale_identity=_canonical_token(row, "sale_identity"),
                components=components,
                packaging_kind="fixed_bundle",
                packaging_name=_canonical_text(row, "packaging_name"),
                hero_sha256=_optional_text(row, "hero_sha256"),
                detail_sha256s=tuple(_decode_string_list_doc(
                    _doc_column(row, "detail_sha256s_json"), field="detail_sha256s"
                )),
            )
        except (ValueError, TypeError, InvalidArgumentError):
            raise _corrupt_record() from None
        config = conn.execute(
            "SELECT product_key, name, components_json, units_per_sale, hero_sha256, detail_sha256s_json"
            " FROM fixed_bundle_versions WHERE bundle_id = ? AND version = ?",
            (_canonical_token(row, "packaging_id"), _int_column(row, "packaging_version")),
        ).fetchone()
        if config is None:
            raise _corrupt_record()
        try:
            config_components = components_from_public(_parse_strict_json(config["components_json"]))
            config_details = _parse_strict_json(config["detail_sha256s_json"])
            if not isinstance(config_details, list):
                raise ValueError("invalid detail refs")
        except (ValueError, TypeError, InvalidArgumentError):
            raise _corrupt_record() from None
        if (
            str(config["product_key"]) != product_key
            or str(config["name"]) != member.packaging_name
            or config_components != components
            or int(config["units_per_sale"]) != member.units_per_sale
            or config["hero_sha256"] != member.hero_sha256
            or config_details != list(member.detail_sha256s)
        ):
            raise _corrupt_record()
        _require_bundle_media_product(
            conn, product_key, member.hero_sha256, member.detail_sha256s, corrupt=True
        )
        return (member,)

    members: list[PlanMember] = []
    seen: set[str] = set()
    ordinals: list[int] = []
    for row in scalar_rows:
        member = _decode_plan_member_row(row)
        if member.internal_sku in seen:
            raise _corrupt_record()
        seen.add(member.internal_sku)
        ordinals.append(_int_column(row, "member_ordinal"))
        members.append(member)
    if ordinals != list(range(1, len(ordinals) + 1)):
        raise _corrupt_record()
    return tuple(members)


def _require_bundle_components_product(
    conn: sqlite3.Connection, product_key: str, components: Sequence[BundleComponent]
) -> None:
    for component in components:
        row = conn.execute(
            "SELECT 1 FROM sku_assignments s"
            " JOIN sku_product_allocations p ON p.product_id = s.product_id"
            " WHERE s.internal_sku = ? AND p.product_key = ? LIMIT 1",
            (component.internal_sku, product_key),
        ).fetchone()
        if row is None:
            raise _conflict("bundle_component_product_mismatch")


def _require_bundle_media_product(
    conn: sqlite3.Connection,
    product_key: str,
    hero_sha256: str | None,
    detail_sha256s: Sequence[str],
    *,
    corrupt: bool = False,
) -> None:
    for digest in ([hero_sha256] if hero_sha256 is not None else []) + list(detail_sha256s):
        row = conn.execute(
            "SELECT 1 FROM product_gallery_assets g"
            " JOIN media_asset_facts f ON f.sha256 = g.sha256"
            " WHERE g.product_key = ? AND g.sha256 = ? LIMIT 1",
            (product_key, digest),
        ).fetchone()
        if row is None:
            if corrupt:
                raise _corrupt_record()
            raise _conflict("fixed_bundle_media_product_mismatch")


def _decode_plan_snapshot(
    conn: sqlite3.Connection, identity: sqlite3.Row, snapshot: sqlite3.Row
) -> ListingPlan:
    """把 listing_plans 身份行 + listing_plan_snapshots 快照行解码为 ListingPlan。"""
    try:
        status = parse_listing_plan_status(_canonical_text(snapshot, "status"))
        payload = _decode_frozen_payload(
            payload_bytes=snapshot["frozen_payload_bytes"],
            payload_sha256=_optional_text(snapshot, "frozen_payload_sha256"),
            schema_version=_optional_text(snapshot, "payload_schema_version"),
            frozen_at=_optional_ts(snapshot, "payload_frozen_at"),
        )
        stale_reasons = _decode_string_list_doc(
            _doc_column(snapshot, "stale_reasons_json"), field="stale_reasons"
        )
        hero_refs = _decode_string_list_doc(
            _doc_column(snapshot, "hero_version_refs_json"), field="hero_version_refs"
        )
        plan_id = _canonical_token(identity, "plan_id")
        snapshot_seq = _int_column(snapshot, "snapshot_seq")
        product_key = _canonical_token(identity, "product_key")
        members = _load_plan_members(conn, plan_id, snapshot_seq, product_key)
        packaging_id = _optional_token(snapshot, "packaging_id")
        packaging_version = (
            _int_column(snapshot, "packaging_version")
            if snapshot["packaging_version"] is not None else None
        )
        if not members:
            raise _corrupt_record()
        if members[0].packaging_kind == "fixed_bundle":
            bundle_row = conn.execute(
                "SELECT packaging_id, packaging_version FROM fixed_bundle_plan_members"
                " WHERE plan_id = ? AND snapshot_seq = ?",
                (plan_id, snapshot_seq),
            ).fetchone()
            if (
                bundle_row is None
                or _canonical_token(bundle_row, "packaging_id") != packaging_id
                or _int_column(bundle_row, "packaging_version") != packaging_version
            ):
                raise _corrupt_record()
        content_doc = _doc_mapping(_doc_column(snapshot, "content_json"), field="content")
        inventory_policy = content_doc.get("inventory_policy", "legacy_local")
        return ListingPlan(
            plan_id=plan_id,
            channel=parse_channel(_canonical_text(identity, "channel")),
            channel_account_key=_canonical_token(identity, "channel_account_key"),
            product_key=_canonical_token(identity, "product_key"),
            source_revision_id=_canonical_token(identity, "source_revision_id"),
            listing_mode=parse_listing_mode(_canonical_text(identity, "listing_mode")),
            members=members,
            content=_decode_content_doc(_doc_column(snapshot, "content_json")),
            account_config_snapshot=_doc_mapping(
                _doc_column(snapshot, "account_config_json"), field="account_config_snapshot"
            ),
            adapter_version=_canonical_token(identity, "adapter_version"),
            rules_version=_canonical_token(identity, "rules_version"),
            schema_version=_canonical_token(identity, "schema_version"),
            created_by=_canonical_token(identity, "created_by"),
            created_at=_ts(identity, "created_at"),
            hero_version_refs=hero_refs,
            validation=_decode_validation_doc(_doc_column(snapshot, "validation_json")),
            status=status,
            stale=_bool_column(snapshot, "stale"),
            stale_reasons=stale_reasons,
            updated_at=_ts(snapshot, "updated_at"),
            confirmed_by=_optional_token(snapshot, "confirmed_by"),
            confirmed_at=_optional_ts(snapshot, "confirmed_at"),
            frozen_payload=payload,
            canceled_reason=_optional_free_text(snapshot, "canceled_reason"),
            canceled_by=_optional_token(snapshot, "canceled_by"),
            canceled_at=_optional_ts(snapshot, "canceled_at"),
            packaging_id=packaging_id,
            packaging_version=packaging_version,
            inventory_policy=inventory_policy,
        )
    except _DecodeFailure:
        raise _corrupt_record() from None
    except (ValueError, TypeError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _load_latest_plan_snapshot(
    conn: sqlite3.Connection, plan_id: str
) -> ListingPlan | None:
    identity = conn.execute(
        _PLAN_IDENTITY_SELECT + " WHERE plan_id = ?", (plan_id,)
    ).fetchone()
    if identity is None:
        return None
    snapshot = conn.execute(
        _PLAN_SNAPSHOT_SELECT
        + " WHERE plan_id = ? ORDER BY snapshot_seq DESC LIMIT 1",
        (plan_id,),
    ).fetchone()
    if snapshot is None:
        raise _corrupt_record()
    return _decode_plan_snapshot(conn, identity, snapshot)


# Plan 身份字段：任何保存都不可改写。
_PLAN_IDENTITY_FIELDS = (
    "plan_id",
    "channel",
    "channel_account_key",
    "product_key",
    "source_revision_id",
    "listing_mode",
    "adapter_version",
    "rules_version",
    "schema_version",
    "created_by",
    "created_at",
)

# draft 内可编辑字段；其余任何字段在 draft 间也不允许变化。
_PLAN_DRAFT_FIELDS = frozenset(
    {
        "members",
        "content",
        "hero_version_refs",
        "validation",
        "packaging_id",
        "packaging_version",
        "stale",
        "stale_reasons",
        "updated_at",
    }
)

# 进入确认（draft → confirmed）允许新增的字段。
_PLAN_CONFIRM_FIELDS = frozenset(
    {"status", "updated_at", "frozen_payload", "confirmed_by", "confirmed_at"}
)

# 取消类迁移允许的字段（canceled/partially_canceled；blocked 只动 status/updated_at）。
_PLAN_CANCEL_FIELDS = frozenset(
    {"status", "updated_at", "canceled_reason", "canceled_by", "canceled_at"}
)


def _validate_fixed_bundle_plan_member(
    conn: sqlite3.Connection, plan: ListingPlan, member: PlanMember
) -> None:
    if plan.packaging_id is None or plan.packaging_version is None:
        raise _invalid_state("fixed_bundle_packaging_identity_missing")
    row = conn.execute(
        "SELECT product_key, name, components_json, units_per_sale, hero_sha256, detail_sha256s_json"
        " FROM fixed_bundle_versions WHERE bundle_id = ? AND version = ?",
        (plan.packaging_id, plan.packaging_version),
    ).fetchone()
    if row is None:
        raise _not_found("packaging_id", "fixed_bundle_version_not_found")
    try:
        configured = components_from_public(_parse_strict_json(row["components_json"]))
    except (ValueError, TypeError, InvalidArgumentError):
        raise _corrupt_record() from None
    if (
        str(row["product_key"]) != plan.product_key
        or str(row["name"]) != member.packaging_name
        or configured != member.components
        or int(row["units_per_sale"]) != member.units_per_sale
        or row["hero_sha256"] != member.hero_sha256
        or _parse_strict_json(row["detail_sha256s_json"]) != list(member.detail_sha256s)
    ):
        raise _conflict("fixed_bundle_plan_snapshot_mismatch")
    _require_bundle_components_product(conn, plan.product_key, member.components)
    _require_bundle_media_product(
        conn, plan.product_key, member.hero_sha256, member.detail_sha256s
    )


class SQLiteListingPlanRepository:
    """Listing Plan 持久化：身份行 + **追加式不可变快照** + 每快照成员行。

    - ``create`` 只接受计划首个快照（幂等重放）；快照一经写入不可改写 —— 草稿编辑
      /确认/取消都落**新快照**，确认后 payload/hash 没有覆盖入口。
    - ``save(previous, current)`` 乐观 CAS：存行最新快照 == previous 才允许追加
      current；身份字段恒定；draft 间只允许草稿内容变化；状态迁移必须命中冻结
      ``plan_can_transition`` 且非 draft 后 payload/内容逐字段保持。
    - ``get`` 返回最新快照；``history`` 升序返回全部快照；``delete_draft`` 只允许
      物理删除**全部快照仍为 draft** 且未被引用（子表/外键/触发器兜底）的计划。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def create(self, plan: ListingPlan) -> ListingPlan:
        if not isinstance(plan, ListingPlan):
            raise TypeError("plan must be a ListingPlan")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                identity = conn.execute(
                    _PLAN_IDENTITY_SELECT + " WHERE plan_id = ?", (plan.plan_id,)
                ).fetchone()
                if identity is not None:
                    existing = _load_latest_plan_snapshot(conn, plan.plan_id)
                    if existing is not None and existing == plan:
                        return existing
                    raise _conflict("plan_id_already_exists")
                self._insert_plan(conn, plan)
                loaded = _load_latest_plan_snapshot(conn, plan.plan_id)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _insert_plan(self, conn: sqlite3.Connection, plan: ListingPlan) -> None:
        """身份行 + 首个快照 + 快照成员同一事务写入（快照 seq = 1）。"""
        _require_account(conn, plan.channel_account_key)
        _require_product(conn, plan.product_key)
        _require_revision(conn, plan.product_key, plan.source_revision_id)
        for member in plan.members:
            if member.packaging_kind == "fixed_bundle":
                _require_fixed_bundle_schema(conn)
                _validate_fixed_bundle_plan_member(conn, plan, member)
            else:
                _require_assigned(conn, member.internal_sku)
        if plan.status is not ListingPlanStatus.DRAFT:
            raise _invalid_state("plan_first_snapshot_not_draft")
        conn.execute(
            "INSERT INTO listing_plans"
            " (plan_id, channel, channel_account_key, product_key,"
            "  source_revision_id, listing_mode, adapter_version, rules_version,"
            "  schema_version, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                plan.plan_id,
                plan.channel.value,
                plan.channel_account_key,
                plan.product_key,
                plan.source_revision_id,
                plan.listing_mode.value,
                plan.adapter_version,
                plan.rules_version,
                plan.schema_version,
                plan.created_by,
                encode_datetime(plan.created_at),
            ),
        )
        self._insert_snapshot(conn, plan, snapshot_seq=1)

    def _insert_snapshot(
        self, conn: sqlite3.Connection, plan: ListingPlan, *, snapshot_seq: int
    ) -> None:
        for member in plan.members:
            if member.packaging_kind == "fixed_bundle":
                _require_fixed_bundle_schema(conn)
                _validate_fixed_bundle_plan_member(conn, plan, member)
        payload = plan.frozen_payload
        conn.execute(
            "INSERT INTO listing_plan_snapshots"
            " (plan_id, snapshot_seq, status, stale, stale_reasons_json,"
            "  content_json, account_config_json, hero_version_refs_json,"
            "  validation_json, updated_at, frozen_payload_bytes,"
            "  frozen_payload_sha256, payload_schema_version, payload_frozen_at,"
            "  confirmed_by, confirmed_at, canceled_reason, canceled_by, canceled_at,"
            "  packaging_id, packaging_version)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                plan.plan_id,
                snapshot_seq,
                plan.status.value,
                1 if plan.stale else 0,
                _doc_text(_string_list_doc(plan.stale_reasons)),
                _doc_text(_content_doc(plan.content, plan.inventory_policy)),
                _doc_text(
                    {key: item for key, item in (plan.account_config_snapshot or {}).items()}
                ),
                _doc_text(_string_list_doc(plan.hero_version_refs)),
                _doc_text(_validation_doc(plan.validation)),
                encode_datetime(plan.updated_at),
                payload.payload_bytes if payload is not None else None,
                payload.payload_sha256 if payload is not None else None,
                payload.payload_schema_version if payload is not None else None,
                encode_datetime(payload.frozen_at) if payload is not None else None,
                plan.confirmed_by,
                encode_datetime(plan.confirmed_at) if plan.confirmed_at is not None else None,
                plan.canceled_reason,
                plan.canceled_by,
                encode_datetime(plan.canceled_at) if plan.canceled_at is not None else None,
                plan.packaging_id,
                plan.packaging_version,
            ),
        )
        for ordinal, member in enumerate(plan.members, start=1):
            if member.packaging_kind == "fixed_bundle":
                if plan.packaging_id is None or plan.packaging_version is None:
                    raise _invalid_state("fixed_bundle_packaging_identity_missing")
                conn.execute(
                    "INSERT INTO fixed_bundle_plan_members"
                    " (plan_id, snapshot_seq, member_ordinal, sale_identity, product_key,"
                    "  internal_sku, variant_key, price_clp, publish_quantity, units_per_sale,"
                    "  seller_sku, packaging_id, packaging_version, packaging_name, components_json,"
                    "  hero_sha256, detail_sha256s_json)"
                    " VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        plan.plan_id, snapshot_seq, ordinal, member.sale_identity, plan.product_key,
                        member.price_clp, member.publish_quantity, member.units_per_sale,
                        member.seller_sku, plan.packaging_id, plan.packaging_version,
                        member.packaging_name, _doc_text(components_to_public(member.components)),
                        member.hero_sha256, _doc_text(list(member.detail_sha256s)),
                    ),
                )
            else:
                conn.execute(
                    "INSERT INTO listing_plan_members"
                    " (plan_id, snapshot_seq, member_ordinal, internal_sku, variant_key,"
                    "  price_clp, publish_quantity, units_per_sale, seller_sku)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        plan.plan_id,
                        snapshot_seq,
                        ordinal,
                        member.internal_sku,
                        member.variant_key,
                        member.price_clp,
                        member.publish_quantity,
                        member.units_per_sale,
                        member.seller_sku,
                    ),
                )

    def save(self, previous: ListingPlan, current: ListingPlan) -> ListingPlan:
        """乐观 CAS 追加新快照：存行最新快照 == previous；只接受合法变化。"""
        if not isinstance(previous, ListingPlan) or not isinstance(current, ListingPlan):
            raise TypeError("previous and current must be ListingPlan instances")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_latest_plan_snapshot(conn, current.plan_id)
                if stored is None:
                    raise _not_found("plan_id", "plan_not_found")
                if stored != previous:
                    raise _conflict("plan_state_conflict")
                if stored == current:
                    return stored
                self._assert_plan_mutation_allowed(previous, current)
                max_seq_row = conn.execute(
                    "SELECT MAX(snapshot_seq) FROM listing_plan_snapshots WHERE plan_id = ?",
                    (current.plan_id,),
                ).fetchone()
                next_seq = int(max_seq_row[0]) + 1
                self._insert_snapshot(conn, current, snapshot_seq=next_seq)
                loaded = _load_latest_plan_snapshot(conn, current.plan_id)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _assert_plan_mutation_allowed(previous: ListingPlan, current: ListingPlan) -> None:
        changed = {
            field.name
            for field in dataclasses.fields(ListingPlan)
            if getattr(previous, field.name) != getattr(current, field.name)
        }
        illegal_identity = changed & set(_PLAN_IDENTITY_FIELDS)
        if illegal_identity:
            raise _conflict("plan_identity_changed")
        if previous.status == current.status:
            if previous.status is ListingPlanStatus.DRAFT:
                illegal = changed - _PLAN_DRAFT_FIELDS
                if illegal:
                    raise _conflict("plan_draft_change_not_allowed")
            else:
                # 终态/已确认状态：同状态只允许 updated_at 变化（编辑被冻结）。
                if changed - {"updated_at"}:
                    raise _conflict("plan_frozen_after_confirm")
            return
        # 状态迁移：必须是冻结迁移；内容/配置/校验/成员冻结；payload 不得变化。
        if not plan_can_transition(previous.status, current.status):
            raise _invalid_state("illegal_plan_transition")
        if previous.frozen_payload is not None:
            if current.frozen_payload != previous.frozen_payload:
                raise _conflict("plan_payload_changed")
        if previous.status is ListingPlanStatus.DRAFT:
            # draft → confirmed：只允许确认元数据出现；草稿内容保持不变。
            if current.status is not ListingPlanStatus.CONFIRMED:
                raise _invalid_state("illegal_plan_transition")
            illegal = changed - _PLAN_CONFIRM_FIELDS
            if illegal:
                raise _conflict("plan_content_changed_on_confirm")
        elif current.status in (
            ListingPlanStatus.CANCELED,
            ListingPlanStatus.PARTIALLY_CANCELED,
        ):
            illegal = changed - _PLAN_CANCEL_FIELDS
            if illegal:
                raise _conflict("plan_content_changed_on_cancel")
        else:  # confirmed → blocked_price_changed
            if current.status is not ListingPlanStatus.BLOCKED_PRICE_CHANGED:
                raise _invalid_state("illegal_plan_transition")
            if changed - {"status", "updated_at"}:
                raise _conflict("plan_content_changed_on_block")

    def get(self, plan_id: object) -> ListingPlan | None:
        cleaned = _clean_key(plan_id, field="plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            return _load_latest_plan_snapshot(conn, cleaned)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def history(self, plan_id: object) -> Sequence[ListingPlan]:
        """升序返回该计划的全部不可变快照（审计/回放）。"""
        cleaned = _clean_key(plan_id, field="plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            identity = conn.execute(
                _PLAN_IDENTITY_SELECT + " WHERE plan_id = ?", (cleaned,)
            ).fetchone()
            if identity is None:
                return ()
            rows = conn.execute(
                _PLAN_SNAPSHOT_SELECT
                + " WHERE plan_id = ? ORDER BY snapshot_seq",
                (cleaned,),
            ).fetchall()
            return tuple(_decode_plan_snapshot(conn, identity, row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_latest(
        self,
        *,
        channel_account_key: object | None = None,
        product_key: object | None = None,
    ) -> Sequence[ListingPlan]:
        """返回每个计划的最新快照；按 created_at 降序、plan_id 降序（最新在前）。"""
        account_key = (
            _clean_key(channel_account_key, field="channel_account_key")
            if channel_account_key is not None
            else None
        )
        product = _clean_key(product_key, field="product_key") if product_key is not None else None
        conn = self._database.connect()
        try:
            _require_schema(conn)
            params: list[object] = []
            where = []
            if account_key is not None:
                where.append("p.channel_account_key = ?")
                params.append(account_key)
            if product is not None:
                where.append("p.product_key = ?")
                params.append(product)
            where_sql = (" WHERE " + " AND ".join(where)) if where else ""
            rows = conn.execute(
                "SELECT p.plan_id FROM listing_plans AS p" + where_sql
                + " ORDER BY p.created_at DESC, p.plan_id DESC",
                params,
            ).fetchall()
            result: list[ListingPlan] = []
            for row in rows:
                plan = _load_latest_plan_snapshot(conn, str(row[0]))
                if plan is not None:
                    result.append(plan)
            return tuple(result)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def delete_draft(self, plan_id: object) -> None:
        """物理删除纯 DRAFT 计划（全部快照为 draft 且无引用；非 draft fail-closed）。"""
        cleaned = _clean_key(plan_id, field="plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                snapshots = conn.execute(
                    "SELECT status FROM listing_plan_snapshots WHERE plan_id = ?",
                    (cleaned,),
                ).fetchall()
                if not snapshots:
                    raise _not_found("plan_id", "plan_not_found")
                if any(str(row[0]) != "draft" for row in snapshots):
                    raise _invalid_state("plan_not_draft")
                conn.execute(
                    "DELETE FROM listing_plan_members WHERE plan_id = ?", (cleaned,)
                )
                if _has_fixed_bundle_schema(conn):
                    conn.execute(
                        "DELETE FROM fixed_bundle_plan_members WHERE plan_id = ?", (cleaned,)
                    )
                conn.execute(
                    "DELETE FROM listing_plan_snapshots WHERE plan_id = ?", (cleaned,)
                )
                conn.execute("DELETE FROM listing_plans WHERE plan_id = ?", (cleaned,))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


# ===========================================================================
# Channel Listing（身份 + 不可变成员；外部 ID 回填一次）
# ===========================================================================

_LISTING_SELECT = (
    "SELECT channel_account_key, listing_key, channel, listing_mode, product_key,"
    " source_revision_id, created_from_plan_id, created_by, created_at,"
    " lifecycle_status, external_listing_id, supersedes_listing_key"
    " FROM channel_listings"
)

_LISTING_ALIASED_SELECT = (
    "SELECT c.channel_account_key, c.listing_key, c.channel, c.listing_mode,"
    " c.product_key, c.source_revision_id, c.created_from_plan_id, c.created_by,"
    " c.created_at, c.lifecycle_status, c.external_listing_id,"
    " c.supersedes_listing_key FROM channel_listings AS c"
)

_LISTING_MEMBER_SELECT = (
    "SELECT channel_account_key, listing_key, member_key, product_key, variant_key,"
    " internal_sku, seller_sku, external_variant_id FROM channel_listing_members"
)

_FIXED_BUNDLE_LISTING_MEMBER_SELECT = (
    "SELECT channel_account_key, listing_key, member_key, product_key, internal_sku,"
    " variant_key, sale_identity, seller_sku, external_variant_id, packaging_id,"
    " packaging_version, packaging_name, components_json, source_plan_id,"
    " source_snapshot_seq, mapping_fingerprint FROM fixed_bundle_listing_members"
)




class _ListingMembers:
    """Listing member 行解码 + 与 DTO 成员的受控差异校验。"""

    @staticmethod
    def decode(rows: Sequence[sqlite3.Row]) -> tuple[ListingMember, ...]:
        members: list[ListingMember] = []
        for row in rows:
            try:
                members.append(
                    ListingMember(
                        member_key=_canonical_token(row, "member_key"),
                        product_key=_canonical_token(row, "product_key"),
                        variant_key=_canonical_token(row, "variant_key"),
                        internal_sku=_canonical_token(row, "internal_sku"),
                        seller_sku=_optional_token(row, "seller_sku"),
                        external_variant_id=_optional_token(row, "external_variant_id"),
                    )
                )
            except _DecodeFailure:
                raise _corrupt_record() from None
            except (ValueError, TypeError, InvalidArgumentError) as exc:
                raise _corrupt_record() from exc
        return tuple(members)




def _listing_batches(conn, account_key, rows):
    """Bound parameters, keep the original listing and member order and schema checks."""
    has_bundles = _has_fixed_bundle_schema(conn)
    for start in range(0, len(rows), 250):
        page = rows[start:start + 250]
        ids = [row["listing_key"] for row in page]
        suffix = (" WHERE channel_account_key = ? AND listing_key IN ("
                  + ",".join("?" for _ in ids) + ") ORDER BY listing_key, member_key")
        grouped = {key: ([], []) for key in ids}
        for index, query in enumerate((_LISTING_MEMBER_SELECT, _FIXED_BUNDLE_LISTING_MEMBER_SELECT)):
            if index == 1 and not has_bundles:
                continue
            for member in conn.execute(query + suffix, (account_key, *ids)):
                grouped[member["listing_key"]][index].append(member)
        for row in page:
            yield row, grouped[row["listing_key"]]


def _decode_listing_row(conn: sqlite3.Connection, row: sqlite3.Row, member_rows=None) -> ChannelListing:
    try:
        account_key = _canonical_token(row, "channel_account_key")
        listing_key = _canonical_token(row, "listing_key")
        if member_rows is None:
            _, member_rows = next(_listing_batches(conn, account_key, [row]))
        scalar_rows, bundle_rows = member_rows
        if scalar_rows and bundle_rows:
            raise _corrupt_record()
        members = (
            _ListingMembers.decode(scalar_rows)
            if scalar_rows else _decode_fixed_bundle_listing_members(conn, bundle_rows, row)
        )
        return ChannelListing(
            listing_key=listing_key,
            channel=parse_channel(_canonical_text(row, "channel")),
            channel_account_key=account_key,
            listing_mode=parse_listing_mode(_canonical_text(row, "listing_mode")),
            members=members,
            product_key=_canonical_token(row, "product_key"),
            source_revision_id=_canonical_token(row, "source_revision_id"),
            created_from_plan_id=_canonical_token(row, "created_from_plan_id"),
            created_by=_canonical_token(row, "created_by"),
            created_at=_ts(row, "created_at"),
            lifecycle_status=parse_listing_lifecycle_status(
                _canonical_text(row, "lifecycle_status")
            ),
            external_listing_id=_optional_token(row, "external_listing_id"),
            supersedes_listing_key=_optional_token(row, "supersedes_listing_key"),
        )
    except _DecodeFailure:
        raise _corrupt_record() from None
    except (ValueError, TypeError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


def _bundle_mapping_document(
    *, product_key: str, listing_key: str, member_key: str, sale_identity: str,
    packaging_id: str, packaging_version: int, packaging_name: str,
    components: Sequence[BundleComponent], plan_id: str, snapshot_seq: int,
    hero_sha256: str | None, detail_sha256s: Sequence[str],
) -> dict[str, object]:
    return {
        "product_key": product_key,
        "listing_key": listing_key,
        "member_key": member_key,
        "sale_identity": sale_identity,
        "packaging_id": packaging_id,
        "packaging_version": packaging_version,
        "packaging_name": packaging_name,
        "components": components_to_public(components),
        "hero_sha256": hero_sha256,
        "detail_sha256s": list(detail_sha256s),
        "plan_id": plan_id,
        "snapshot_seq": snapshot_seq,
    }


def _bundle_mapping_fingerprint(**values: object) -> str:
    return hashlib.sha256(canonical_json_bytes(values)).hexdigest()


def _decode_fixed_bundle_listing_members(
    conn: sqlite3.Connection, rows: Sequence[sqlite3.Row], listing_row: sqlite3.Row
) -> tuple[ListingMember, ...]:
    members: list[ListingMember] = []
    for row in rows:
        try:
            account_key = _canonical_token(row, "channel_account_key")
            listing_key = _canonical_token(row, "listing_key")
            member_key = _canonical_token(row, "member_key")
            product_key = _canonical_token(row, "product_key")
            sale_identity = _canonical_token(row, "sale_identity")
            packaging_id = _canonical_token(row, "packaging_id")
            packaging_version = _int_column(row, "packaging_version")
            packaging_name = _canonical_text(row, "packaging_name")
            plan_id = _canonical_token(row, "source_plan_id")
            snapshot_seq = _int_column(row, "source_snapshot_seq")
            if (
                account_key != _canonical_token(listing_row, "channel_account_key")
                or listing_key != _canonical_token(listing_row, "listing_key")
                or product_key != _canonical_token(listing_row, "product_key")
                or plan_id != _canonical_token(listing_row, "created_from_plan_id")
            ):
                raise _corrupt_record()
            components_doc = _doc_column(row, "components_json")
            if not isinstance(components_doc, list):
                raise _corrupt_record()
            components = components_from_public(components_doc)
            if components_to_public(components) != components_doc:
                raise _corrupt_record()
            _require_bundle_components_product(conn, product_key, components)
            identity = conn.execute(
                _PLAN_IDENTITY_SELECT + " WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            snapshot = conn.execute(
                _PLAN_SNAPSHOT_SELECT
                + " WHERE plan_id = ? AND snapshot_seq = ? AND status = 'confirmed'",
                (plan_id, snapshot_seq),
            ).fetchone()
            if identity is None or snapshot is None:
                raise _corrupt_record()
            if _canonical_token(identity, "product_key") != product_key:
                raise _corrupt_record()
            plan_members = _load_plan_members(conn, plan_id, snapshot_seq, product_key)
            if len(plan_members) != 1 or plan_members[0].packaging_kind != "fixed_bundle":
                raise _corrupt_record()
            plan_member = plan_members[0]
            if (
                _optional_token(snapshot, "packaging_id") != packaging_id
                or snapshot["packaging_version"] != packaging_version
                or plan_member.sale_identity != sale_identity
                or plan_member.components != components
                or plan_member.packaging_name != packaging_name
                or plan_member.seller_sku != _optional_token(row, "seller_sku")
            ):
                raise _corrupt_record()
            _require_bundle_media_product(
                conn, product_key, plan_member.hero_sha256, plan_member.detail_sha256s,
                corrupt=True,
            )
            mapping = _bundle_mapping_document(
                product_key=product_key, listing_key=listing_key, member_key=member_key,
                sale_identity=sale_identity, packaging_id=packaging_id,
                packaging_version=packaging_version, packaging_name=packaging_name,
                components=components, plan_id=plan_id, snapshot_seq=snapshot_seq,
                hero_sha256=plan_member.hero_sha256,
                detail_sha256s=plan_member.detail_sha256s,
            )
            if _canonical_token(row, "mapping_fingerprint") != _bundle_mapping_fingerprint(**mapping):
                raise _corrupt_record()
            members.append(ListingMember(
                member_key=member_key,
                product_key=product_key,
                variant_key=_optional_token(row, "variant_key"),
                internal_sku=_optional_token(row, "internal_sku"),
                seller_sku=_optional_token(row, "seller_sku"),
                external_variant_id=_optional_token(row, "external_variant_id"),
                sale_identity=sale_identity,
                components=components,
                packaging_kind="fixed_bundle",
                packaging_name=packaging_name,
            ))
        except _DecodeFailure:
            raise
        except (ValueError, TypeError, InvalidArgumentError, ConflictError, InvalidStateError) as exc:
            raise _corrupt_record() from exc
    if len(members) > 1:
        raise _corrupt_record()
    return tuple(members)


def _load_listing(
    conn: sqlite3.Connection, account_key: str, listing_key: str
) -> ChannelListing | None:
    row = conn.execute(
        _LISTING_SELECT
        + " WHERE channel_account_key = ? AND listing_key = ?",
        (account_key, listing_key),
    ).fetchone()
    if row is None:
        return None
    return _decode_listing_row(conn, row)


def _confirmed_bundle_source(
    conn: sqlite3.Connection, listing: ChannelListing, member: ListingMember
) -> tuple[int, str, int, str, str | None, tuple[str, ...]]:
    identity = conn.execute(
        _PLAN_IDENTITY_SELECT + " WHERE plan_id = ?", (listing.created_from_plan_id,)
    ).fetchone()
    if identity is None:
        raise _not_found("plan_id", "plan_not_found")
    if (
        _canonical_token(identity, "product_key") != listing.product_key
        or _canonical_token(identity, "channel_account_key") != listing.channel_account_key
        or _canonical_text(identity, "channel") != listing.channel.value
        or _canonical_text(identity, "listing_mode") != listing.listing_mode.value
        or _canonical_token(identity, "source_revision_id") != listing.source_revision_id
    ):
        raise _conflict("fixed_bundle_listing_plan_binding_mismatch")
    rows = conn.execute(
        _PLAN_SNAPSHOT_SELECT
        + " WHERE plan_id = ? AND status = 'confirmed' ORDER BY snapshot_seq",
        (listing.created_from_plan_id,),
    ).fetchall()
    if len(rows) != 1:
        raise _invalid_state("confirmed_plan_snapshot_ambiguous")
    snapshot = rows[0]
    seq = _int_column(snapshot, "snapshot_seq")
    package_id = _optional_token(snapshot, "packaging_id")
    package_version = (
        _int_column(snapshot, "packaging_version")
        if snapshot["packaging_version"] is not None else None
    )
    if package_id is None or package_version is None:
        raise _conflict("fixed_bundle_plan_packaging_missing")
    plan_members = _load_plan_members(
        conn, listing.created_from_plan_id, seq, listing.product_key
    )
    if len(plan_members) != 1 or plan_members[0].packaging_kind != "fixed_bundle":
        raise _conflict("fixed_bundle_plan_member_missing")
    plan_member = plan_members[0]
    if (
        plan_member.sale_identity != member.sale_identity
        or plan_member.components != member.components
        or plan_member.packaging_name != member.packaging_name
        or plan_member.seller_sku != member.seller_sku
    ):
        raise _conflict("fixed_bundle_listing_member_mismatch")
    _require_bundle_components_product(conn, listing.product_key, member.components)
    _require_bundle_media_product(
        conn, listing.product_key, plan_member.hero_sha256, plan_member.detail_sha256s
    )
    return (
        seq, package_id, package_version,
        _doc_text(components_to_public(member.components)),
        plan_member.hero_sha256, plan_member.detail_sha256s,
    )


# ---------------------------------------------------------------- conn 级写辅助
# （S6-04C SQLiteChannelStore 与窄 Repository 共用；调用方必须在单个事务内。）


def _insert_listing_row(conn: sqlite3.Connection, listing: ChannelListing) -> None:
    """写入 Listing 身份行 + member 行（外部 ID 恒为 NULL；FK 追踪在同一事务保持）。"""
    _require_account(conn, listing.channel_account_key)
    _require_plan_exists(conn, listing.created_from_plan_id)
    _require_product(conn, listing.product_key)
    _require_revision(conn, listing.product_key, listing.source_revision_id)
    bundle_source: dict[str, tuple[int, str, int, str, str | None, tuple[str, ...]]] = {}
    for member in listing.members:
        if member.packaging_kind == "fixed_bundle":
            _require_fixed_bundle_schema(conn)
            if member.external_variant_id is not None:
                raise _invalid_state("listing_external_variant_id_on_create")
            bundle_source[member.member_key] = _confirmed_bundle_source(conn, listing, member)
        else:
            _require_assigned(conn, member.internal_sku)
    if listing.external_listing_id is not None:
        raise _invalid_state("listing_external_id_on_create")
    conn.execute(
        "INSERT INTO channel_listings"
        " (channel_account_key, listing_key, channel, listing_mode,"
        "  product_key, source_revision_id, created_from_plan_id,"
        "  created_by, created_at, lifecycle_status, external_listing_id,"
        "  supersedes_listing_key)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
        (
            listing.channel_account_key,
            listing.listing_key,
            listing.channel.value,
            listing.listing_mode,
            listing.product_key,
            listing.source_revision_id,
            listing.created_from_plan_id,
            listing.created_by,
            encode_datetime(listing.created_at),
            listing.lifecycle_status.value,
            listing.supersedes_listing_key,
        ),
    )
    for member in listing.members:
        if member.packaging_kind == "fixed_bundle":
            (snapshot_seq, packaging_id, packaging_version, components_json,
             hero_sha256, detail_sha256s) = bundle_source[member.member_key]
            mapping = _bundle_mapping_document(
                product_key=member.product_key,
                listing_key=listing.listing_key,
                member_key=member.member_key,
                sale_identity=member.sale_identity,
                packaging_id=packaging_id,
                packaging_version=packaging_version,
                packaging_name=member.packaging_name,
                components=member.components,
                plan_id=listing.created_from_plan_id,
                snapshot_seq=snapshot_seq,
                hero_sha256=hero_sha256,
                detail_sha256s=detail_sha256s,
            )
            conn.execute(
                "INSERT INTO fixed_bundle_listing_members"
                " (channel_account_key, listing_key, member_key, product_key, internal_sku,"
                "  variant_key, sale_identity, seller_sku, external_variant_id, packaging_id,"
                "  packaging_version, packaging_name, components_json, source_plan_id,"
                "  source_snapshot_seq, mapping_fingerprint)"
                " VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)",
                (
                    listing.channel_account_key, listing.listing_key, member.member_key,
                    member.product_key, member.sale_identity, member.seller_sku,
                    packaging_id, packaging_version, member.packaging_name, components_json,
                    listing.created_from_plan_id, snapshot_seq,
                    _bundle_mapping_fingerprint(**mapping),
                ),
            )
        else:
            conn.execute(
                "INSERT INTO channel_listing_members"
                " (channel_account_key, listing_key, member_key, product_key,"
                "  variant_key, internal_sku, seller_sku, external_variant_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    listing.channel_account_key,
                    listing.listing_key,
                    member.member_key,
                    member.product_key,
                    member.variant_key,
                    member.internal_sku,
                    member.seller_sku,
                ),
            )


def _update_listing_row(
    conn: sqlite3.Connection, previous: ChannelListing, current: ChannelListing
) -> None:
    """受控更新 Listing：lifecycle + external_listing_id 回填 + member 外部 ID 回填。"""
    conn.execute(
        "UPDATE channel_listings SET lifecycle_status = ?,"
        " external_listing_id = ? WHERE channel_account_key = ?"
        " AND listing_key = ?",
        (
            current.lifecycle_status.value,
            current.external_listing_id,
            current.channel_account_key,
            current.listing_key,
        ),
    )
    previous_by_key = {m.member_key: m for m in previous.members}
    for member in current.members:
        old = previous_by_key[member.member_key]
        if old.external_variant_id == member.external_variant_id:
            continue
        table = (
            "fixed_bundle_listing_members"
            if member.packaging_kind == "fixed_bundle"
            else "channel_listing_members"
        )
        conn.execute(
            f"UPDATE {table} SET external_variant_id = ?"
            " WHERE channel_account_key = ? AND listing_key = ?"
            " AND member_key = ?",
            (
                member.external_variant_id,
                current.channel_account_key,
                current.listing_key,
                member.member_key,
            ),
        )


def resolve_confirmed_bundle_mapping(
    conn: sqlite3.Connection,
    channel_account_key: object,
    external_listing_id: object,
    external_variant_id: object | None,
    *, binding_resolver: object | None = None, as_of: datetime | None = None,
) -> Mapping[str, object] | None:
    """Resolve one confirmed bundle mapping using the caller's open transaction."""
    account_key = _clean_key(channel_account_key, field="channel_account_key")
    external_listing = _clean_key(external_listing_id, field="external_listing_id")
    external_variant = (
        _clean_key(external_variant_id, field="external_variant_id")
        if external_variant_id is not None else None
    )
    _require_schema(conn)
    _require_fixed_bundle_schema(conn)
    rows = conn.execute(
        _LISTING_SELECT
        + " WHERE channel_account_key = ? AND external_listing_id = ?"
        + " ORDER BY listing_key",
        (account_key, external_listing),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise _conflict("external_listing_identity_ambiguous")
    listing = _decode_listing_row(conn, rows[0])
    if len(listing.members) != 1:
        return None
    member = listing.members[0]
    if binding_resolver is not None and as_of is not None:
        resolver = getattr(binding_resolver, "resolve_member", None)
        if not callable(resolver):
            raise _conflict("listing_binding_unavailable")
        batch = resolver(account_key, listing.listing_key, member.member_key, as_of=as_of)
        if batch is not None and getattr(batch, "target_kind", None) == "fixed_bundle":
            if (getattr(batch, "source_product_key", None) != member.product_key
                    or getattr(batch, "source_internal_sku", None) != member.internal_sku
                    or getattr(batch, "source_variant_key", None) != member.variant_key):
                raise _conflict("listing_binding_source_mismatch")
            bundle_id = getattr(batch, "target_packaging_id", None)
            bundle_version = getattr(batch, "target_packaging_version", None)
            version = conn.execute(
                """SELECT v.name,v.components_json,v.units_per_sale,v.hero_sha256,v.detail_sha256s_json
                   FROM fixed_bundle_versions v JOIN fixed_bundle_identities i USING(bundle_id)
                   WHERE v.bundle_id=? AND v.version=? AND v.product_key=? AND v.active=1
                     """,
                (bundle_id, bundle_version, getattr(batch, "target_product_key", None)),
            ).fetchone()
            if version is None:
                raise _conflict("listing_binding_bundle_version_missing")
            try:
                components = components_to_public(components_from_public(json.loads(str(version["components_json"]))))
                details = json.loads(str(version["detail_sha256s_json"]))
            except (TypeError, ValueError) as exc:
                raise _conflict("listing_binding_bundle_invalid") from exc
            if (bundle_units_per_sale(components_from_public(components)) != int(version["units_per_sale"])
                    or {row["internal_sku"]: row["quantity"] for row in components} != dict(batch.components)):
                raise _conflict("listing_binding_bundle_mismatch")
            return {
                "channel_account_key": account_key, "external_listing_id": external_listing,
                "external_variant_id": member.external_variant_id,
                "sale_identity": f"fixed_bundle:{bundle_id}:{bundle_version}",
                "packaging_id": str(bundle_id), "packaging_version": int(bundle_version),
                "packaging_name": str(version["name"]), "components": components,
                "hero_sha256": version["hero_sha256"], "detail_sha256s": details,
                "listing_key": listing.listing_key, "member_key": member.member_key,
                "plan_id": batch.source_plan_id, "snapshot_seq": batch.source_snapshot_seq,
                "mapping_fingerprint": batch.remote_fingerprint,
                "product_key": batch.target_product_key, "seller_sku": member.effective_seller_sku,
                "batch_binding_version_id": batch.binding_version_id,
                "batch_binding_effective_at": batch.effective_at.isoformat(),
            }
    if member.packaging_kind != "fixed_bundle":
        return None
    stored = conn.execute(
        _FIXED_BUNDLE_LISTING_MEMBER_SELECT
        + " WHERE channel_account_key = ? AND listing_key = ? AND member_key = ?",
        (account_key, listing.listing_key, member.member_key),
    ).fetchone()
    if stored is None:
        raise _corrupt_record()
    if external_variant is None:
        if member.external_variant_id is not None:
            raise _conflict("external_variant_identity_required")
    elif member.external_variant_id != external_variant:
        raise _conflict("external_variant_identity_mismatch")
    source_plan_id = _canonical_token(stored, "source_plan_id")
    source_snapshot_seq = _int_column(stored, "source_snapshot_seq")
    source_members = _load_plan_members(
        conn, source_plan_id, source_snapshot_seq, member.product_key
    )
    if len(source_members) != 1 or source_members[0].packaging_kind != "fixed_bundle":
        raise _corrupt_record()
    source_member = source_members[0]
    return {
        "channel_account_key": account_key,
        "external_listing_id": external_listing,
        "external_variant_id": member.external_variant_id,
        "sale_identity": member.sale_identity,
        "packaging_id": _canonical_token(stored, "packaging_id"),
        "packaging_version": _int_column(stored, "packaging_version"),
        "packaging_name": member.packaging_name,
        "components": components_to_public(member.components),
        "hero_sha256": source_member.hero_sha256,
        "detail_sha256s": list(source_member.detail_sha256s),
        "listing_key": listing.listing_key,
        "member_key": member.member_key,
        "plan_id": source_plan_id,
        "snapshot_seq": source_snapshot_seq,
        "mapping_fingerprint": _canonical_token(stored, "mapping_fingerprint"),
        "product_key": member.product_key,
        "seller_sku": member.effective_seller_sku,
    }


class SQLiteChannelListingRepository:
    """Channel Listing / Member 持久化（migration 13）。

    - ``create``：身份 + 成员同一事务；幂等重放。
    - ``save(previous, current)`` 乐观 CAS：identity/来源/supersedes/成员集合不可
      改写；只允许 lifecycle_status 变化与 external_listing_id / member
      external_variant_id 的 **NULL → 值一次** 回填（DB trigger 同样兜底）。
    - 外部删除后重新发布 = 新 ``listing_key`` + ``supersedes_listing_key`` 引用旧
      行；旧记录保留（终态/外部 ID 不覆盖）。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def create(self, listing: ChannelListing) -> ChannelListing:
        if not isinstance(listing, ChannelListing):
            raise TypeError("listing must be a ChannelListing")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = _load_listing(conn, listing.channel_account_key, listing.listing_key)
                if existing is not None:
                    if existing == listing:
                        return existing
                    raise _conflict("listing_key_already_exists")
                _insert_listing_row(conn, listing)
                loaded = _load_listing(conn, listing.channel_account_key, listing.listing_key)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save(self, previous: ChannelListing, current: ChannelListing) -> ChannelListing:
        if not isinstance(previous, ChannelListing) or not isinstance(current, ChannelListing):
            raise TypeError("previous and current must be ChannelListing instances")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_listing(conn, current.channel_account_key, current.listing_key)
                if stored is None:
                    raise _not_found("listing_key", "listing_not_found")
                if stored != previous:
                    raise _conflict("listing_state_conflict")
                if stored == current:
                    return stored
                self._assert_listing_change_allowed(previous, current)
                _update_listing_row(conn, previous, current)
                loaded = _load_listing(conn, current.channel_account_key, current.listing_key)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _assert_listing_change_allowed(previous: ChannelListing, current: ChannelListing) -> None:
        changed = {
            field.name
            for field in dataclasses.fields(ChannelListing)
            if getattr(previous, field.name) != getattr(current, field.name)
        }
        illegal = changed - {"lifecycle_status", "external_listing_id", "members"}
        if illegal:
            raise _conflict("listing_identity_changed")
        if previous.external_listing_id is not None and "external_listing_id" in changed:
            raise _conflict("listing_external_id_not_rewritable")
        if previous.external_listing_id is None and current.external_listing_id is None:
            if "members" in changed:
                raise _conflict("listing_members_changed")
            return
        if "members" in changed:
            previous_by_key = {m.member_key: m for m in previous.members}
            current_by_key = {m.member_key: m for m in current.members}
            if set(previous_by_key) != set(current_by_key):
                raise _conflict("listing_members_changed")
            for key, old in previous_by_key.items():
                new = current_by_key[key]
                if new == old:
                    continue
                old_dict = dataclasses.asdict(old)
                new_dict = dataclasses.asdict(new)
                if old_dict == new_dict:
                    continue
                differing = {
                    name for name in old_dict
                    if old_dict[name] != new_dict[name]
                }
                if differing != {"external_variant_id"}:
                    raise _conflict("listing_member_identity_changed")
                if old.external_variant_id is not None:
                    raise _conflict("listing_member_external_id_not_rewritable")
                if new.external_variant_id is None:
                    raise _conflict("listing_member_external_id_not_rewritable")

    def get(self, channel_account_key: object, listing_key: object) -> ChannelListing | None:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        cleaned = _clean_key(listing_key, field="listing_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            return _load_listing(conn, account_key, cleaned)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_confirmed_bundle_mapping(
        self,
        channel_account_key: object,
        external_listing_id: object,
        external_variant_id: object | None,
        *, binding_resolver: object | None = None, as_of: datetime | None = None,
    ) -> Mapping[str, object] | None:
        """Resolve only a uniquely confirmed fixed-bundle remote listing identity."""
        conn = self._database.connect()
        try:
            return resolve_confirmed_bundle_mapping(
                conn, channel_account_key, external_listing_id, external_variant_id,
                binding_resolver=binding_resolver, as_of=as_of,
            )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_by_account(self, channel_account_key: object, *, product_key: str | None = None) -> Sequence[ChannelListing]:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            conn.execute("BEGIN")
            rows = conn.execute(
                _LISTING_SELECT
                + " WHERE channel_account_key = ?"
                + (" AND product_key = ?" if product_key is not None else "")
                + " ORDER BY created_at, listing_key",
                (account_key, _clean_key(product_key, field="product_key")) if product_key is not None else (account_key,),
            ).fetchall()
            return tuple(_decode_listing_row(conn, row, members)
                         for row, members in _listing_batches(conn, account_key, rows))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_by_sku(self, internal_sku: object) -> Sequence[ChannelListing]:
        sku = _clean_key(internal_sku, field="internal_sku")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _LISTING_ALIASED_SELECT
                + " JOIN channel_listing_members AS m"
                "   ON m.channel_account_key = c.channel_account_key"
                "  AND m.listing_key = c.listing_key"
                " WHERE m.internal_sku = ?"
                " ORDER BY c.created_at, c.listing_key",
                (sku,),
            ).fetchall()
            return tuple(_decode_listing_row(conn, row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


# ===========================================================================
# Submission + Attempt（冻结 payload / 状态机 CAS / 追加式 Attempt）
# ===========================================================================

_SUBMISSION_SELECT = (
    "SELECT submission_id, channel, channel_account_key, operation, listing_key,"
    " plan_id, source_revision_id, payload_bytes, payload_sha256, payload_schema,"
    " payload_frozen_at, idempotency_key, resubmits_submission_id, created_by,"
    " created_at, status, updated_at, confirmed_at, queued_at, sending_started_at,"
    " blocked_reason, blocked_at, needs_review_reason, canceled_reason, canceled_by,"
    " canceled_at FROM submissions"
)

_ATTEMPT_SELECT = (
    "SELECT attempt_id, submission_id, sequence, kind, outcome, started_at,"
    " finished_at, exchange_json, error_json, uncertain_reason, note"
    " FROM submission_attempts"
)

# Submission 恒不可变字段（payload/来源/身份；trigger 同样锁定）。
_SUBMISSION_IMMUTABLE = frozenset(
    {
        "submission_id",
        "channel",
        "channel_account_key",
        "operation",
        "listing_key",
        "plan_id",
        "source_revision_id",
        "payload",
        "idempotency_key",
        "resubmits_submission_id",
        "created_by",
        "created_at",
    }
)

# 状态迁移可携带的元数据/时间字段（其余任何字段变化一律冲突）。
_SUBMISSION_STATE_FIELDS = frozenset(
    {
        "status",
        "updated_at",
        "attempts",
        "confirmed_at",
        "queued_at",
        "sending_started_at",
        "blocked_reason",
        "blocked_at",
        "needs_review_reason",
        "canceled_reason",
        "canceled_by",
        "canceled_at",
    }
)


def _body_doc(body: SanitizedBody | None) -> object | None:
    if body is None:
        return None
    stored = body.stored_bytes
    return {
        "original_byte_length": body.original_byte_length,
        "kind": body.kind.value,
        "redacted": body.redacted,
        "stored_byte_length": len(stored) if stored is not None else None,
        "stored_bytes_b64": base64.b64encode(stored).decode("ascii") if stored is not None else None,
    }


def _decode_body_doc(doc: object, *, field: str) -> SanitizedBody | None:
    if doc is None:
        return None
    if not isinstance(doc, Mapping):
        _fail()
    original = doc.get("original_byte_length")
    kind_raw = doc.get("kind")
    redacted = doc.get("redacted")
    encoded = doc.get("stored_bytes_b64")
    stored_length = doc.get("stored_byte_length")
    if (
        isinstance(original, bool)
        or not isinstance(original, int)
        or original < 0
        or not isinstance(kind_raw, str)
        or not isinstance(redacted, bool)
    ):
        _fail()
    try:
        kind = parse_body_snapshot_kind(kind_raw)
    except InvalidArgumentError:
        _fail()
    stored: bytes | None = None
    if encoded is None:
        if stored_length is not None:
            _fail()
    else:
        if not isinstance(encoded, str) or stored_length != _expected_stored_length(encoded):
            _fail()
        try:
            stored = base64.b64decode(encoded, validate=True)
        except ValueError:
            _fail()
        if len(stored) != stored_length:
            _fail()
    if kind is BodySnapshotKind.JSON and stored is None:
        _fail()
    if kind is BodySnapshotKind.NOT_SAVED and (stored is not None or redacted):
        _fail()
    try:
        return SanitizedBody(
            original_byte_length=original,
            kind=kind,
            redacted=redacted,
            stored_bytes=stored,
        )
    except InvalidArgumentError:
        _fail()


def _expected_stored_length(encoded: str) -> int:
    try:
        return len(base64.b64decode(encoded, validate=True))
    except ValueError:
        _fail()


def _headers_doc(headers: Mapping[str, str]) -> dict[str, str]:
    return dict(headers)


def _decode_headers_doc(doc: object, *, field: str) -> Mapping[str, str]:
    if not isinstance(doc, Mapping):
        _fail()
    result: dict[str, str] = {}
    for raw_key, item in doc.items():
        if not isinstance(raw_key, str) or raw_key not in HTTP_HEADER_ALLOWLIST:
            _fail()
        if not isinstance(item, str):
            _fail()
        result[raw_key] = item
    return result


def _exchange_doc(exchange: SanitizedExchange) -> dict[str, object]:
    return {
        "request_headers": _headers_doc(exchange.request_headers),
        "request_body": _body_doc(exchange.request_body),
        "response_headers": _headers_doc(exchange.response_headers or {}),
        "response_body": _body_doc(exchange.response_body),
        "occurred_at": _ts_doc(exchange.occurred_at),
        "request_id": exchange.request_id,
    }


def _decode_exchange_doc(doc: object, *, field: str) -> SanitizedExchange:
    if not isinstance(doc, Mapping):
        _fail()
    occurred_raw = doc.get("occurred_at")
    request_id = doc.get("request_id")
    if not isinstance(occurred_raw, str):
        _fail()
    if request_id is not None and not isinstance(request_id, str):
        _fail()
    try:
        return SanitizedExchange(
            request_headers=_decode_headers_doc(doc.get("request_headers"), field=field),
            request_body=_decode_body_doc(doc.get("request_body"), field=field),
            response_headers=_decode_headers_doc(doc.get("response_headers"), field=field),
            response_body=_decode_body_doc(doc.get("response_body"), field=field),
            occurred_at=decode_datetime(occurred_raw),
            request_id=request_id,
        )
    except _DecodeFailure:
        raise
    except (ValueError, TypeError, InvalidArgumentError) as exc:
        raise _DecodeFailure() from exc


def _error_doc(error: ChannelError) -> dict[str, object]:
    return {
        "kind": error.kind.value,
        "code": error.code,
        "message": error.message,
        "details": dict(error.details),
        "occurred_at": _ts_doc(error.occurred_at),
        "no_remote_side_effect": error.no_remote_side_effect,
    }


def _decode_error_doc(doc: object | None, *, field: str) -> ChannelError | None:
    if doc is None:
        return None
    if not isinstance(doc, Mapping):
        _fail()
    kind_raw = doc.get("kind")
    code = doc.get("code")
    message = doc.get("message")
    details = doc.get("details")
    occurred_raw = doc.get("occurred_at")
    if not isinstance(kind_raw, str) or not isinstance(message, str):
        _fail()
    if code is not None and not isinstance(code, str):
        _fail()
    if not isinstance(details, Mapping) or not isinstance(occurred_raw, str):
        _fail()
    try:
        parse_failure_kind(kind_raw)
        return ChannelError(
            kind=kind_raw,
            message=message,
            code=code,
            details=dict(details),
            occurred_at=decode_datetime(occurred_raw),
            no_remote_side_effect=doc.get("no_remote_side_effect", False),
        )
    except _DecodeFailure:
        raise
    except (ValueError, TypeError, InvalidArgumentError) as exc:
        raise _DecodeFailure() from exc


def _decode_attempt_row(row: sqlite3.Row) -> SubmissionAttempt:
    try:
        exchange_doc = _doc_column(row, "exchange_json")
        error_doc = _optional_doc_column(row, "error_json")
        error = _decode_error_doc(error_doc, field="error")
        uncertain_raw = _optional_text(row, "uncertain_reason")
        uncertain: UncertainReason | None = None
        if uncertain_raw is not None:
            uncertain = parse_uncertain_reason(uncertain_raw)
        return SubmissionAttempt(
            attempt_id=_canonical_token(row, "attempt_id"),
            submission_id=_canonical_token(row, "submission_id"),
            sequence=_int_column(row, "sequence"),
            kind=AttemptKind(_canonical_text(row, "kind")),
            outcome=AttemptOutcome(_canonical_text(row, "outcome")),
            started_at=_ts(row, "started_at"),
            finished_at=_ts(row, "finished_at"),
            exchange=_decode_exchange_doc(exchange_doc, field="exchange"),
            error=error,
            uncertain_reason=uncertain,
            note=_optional_free_text(row, "note"),
        )
    except _DecodeFailure:
        raise _corrupt_record() from None
    except (ValueError, TypeError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


def _load_attempts(conn: sqlite3.Connection, submission_id: str) -> tuple[SubmissionAttempt, ...]:
    rows = conn.execute(
        _ATTEMPT_SELECT + " WHERE submission_id = ? ORDER BY sequence",
        (submission_id,),
    ).fetchall()
    return tuple(_decode_attempt_row(row) for row in rows)




def _decode_submission_row(conn: sqlite3.Connection, row: sqlite3.Row) -> Submission:
    try:
        payload = _decode_frozen_payload(
            payload_bytes=row["payload_bytes"],
            payload_sha256=_canonical_text(row, "payload_sha256"),
            schema_version=_canonical_text(row, "payload_schema"),
            frozen_at=_ts(row, "payload_frozen_at"),
        )
        if payload is None:
            raise ValueError("invalid stored submission payload")
        submission_id = _canonical_token(row, "submission_id")
        attempts = _load_attempts(conn, submission_id)
        return Submission(
            submission_id=submission_id,
            channel=parse_channel(_canonical_text(row, "channel")),
            channel_account_key=_canonical_token(row, "channel_account_key"),
            operation=parse_submission_operation(_canonical_text(row, "operation")),
            listing_key=_canonical_token(row, "listing_key"),
            payload=payload,
            created_by=_canonical_token(row, "created_by"),
            created_at=_ts(row, "created_at"),
            status=parse_submission_status(_canonical_text(row, "status")),
            plan_id=_optional_token(row, "plan_id"),
            source_revision_id=_optional_token(row, "source_revision_id"),
            idempotency_key=_optional_token(row, "idempotency_key"),
            resubmits_submission_id=_optional_token(row, "resubmits_submission_id"),
            attempts=attempts,
            updated_at=_ts(row, "updated_at"),
            confirmed_at=_optional_ts(row, "confirmed_at"),
            queued_at=_optional_ts(row, "queued_at"),
            sending_started_at=_optional_ts(row, "sending_started_at"),
            blocked_reason=_optional_free_text(row, "blocked_reason"),
            blocked_at=_optional_ts(row, "blocked_at"),
            needs_review_reason=_optional_free_text(row, "needs_review_reason"),
            canceled_reason=_optional_free_text(row, "canceled_reason"),
            canceled_by=_optional_token(row, "canceled_by"),
            canceled_at=_optional_ts(row, "canceled_at"),
        )
    except _DecodeFailure:
        raise _corrupt_record() from None
    except (ValueError, TypeError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _load_submission(conn: sqlite3.Connection, submission_id: str) -> Submission | None:
    row = conn.execute(
        _SUBMISSION_SELECT + " WHERE submission_id = ?", (submission_id,)
    ).fetchone()
    if row is None:
        return None
    return _decode_submission_row(conn, row)


def _load_submissions_for_plan(conn: sqlite3.Connection, plan_id: str) -> tuple[Submission, ...]:
    rows = conn.execute(
        _SUBMISSION_SELECT + " WHERE plan_id = ? ORDER BY created_at, submission_id", (plan_id,),
    ).fetchall()
    return tuple(_decode_submission_row(conn, row) for row in rows)


def _load_listings_for_plan(conn: sqlite3.Connection, plan_id: str) -> tuple[ChannelListing, ...]:
    rows = conn.execute(
        _LISTING_SELECT + " WHERE created_from_plan_id = ? ORDER BY created_at, listing_key", (plan_id,),
    ).fetchall()
    return tuple(_decode_listing_row(conn, row) for row in rows)


def _decode_publish_recovery(row: sqlite3.Row) -> Mapping[str, Any]:
    try:
        source_ids = json.loads(_canonical_text(row, "source_submission_ids_json"))
        fingerprint = _canonical_text(row, "source_fingerprint")
        if (not isinstance(source_ids, list) or not source_ids
                or any(not isinstance(item, str) or not item for item in source_ids)
                or len(set(source_ids)) != len(source_ids)
                or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)):
            raise _DecodeFailure
        confirmation_doc = row["confirmation_json"]
        confirmation = None if confirmation_doc is None else json.loads(str(confirmation_doc))
        if confirmation is not None and not isinstance(confirmation, dict):
            raise _DecodeFailure
        return {
            "recovery_plan_id": _canonical_token(row, "recovery_plan_id"),
            "source_plan_id": _canonical_token(row, "source_plan_id"),
            "source_submission_ids": tuple(source_ids),
            "source_fingerprint": fingerprint,
            "owner_actor": _canonical_token(row, "owner_actor"),
            "idempotency_key": _canonical_token(row, "idempotency_key"),
            "created_at": _ts(row, "created_at"),
            "confirmation": confirmation,
            "confirmed_at": _optional_ts(row, "confirmed_at"),
        }
    except (_DecodeFailure, ValueError, TypeError, InvalidArgumentError, InvalidStateError):
        raise _corrupt_record() from None


def _insert_submission_row(conn: sqlite3.Connection, submission: Submission) -> None:
    payload = submission.payload
    conn.execute(
        "INSERT INTO submissions"
        " (submission_id, channel, channel_account_key, operation, listing_key,"
        "  plan_id, source_revision_id, payload_bytes, payload_sha256, payload_schema,"
        "  payload_frozen_at, idempotency_key, resubmits_submission_id, created_by,"
        "  created_at, status, updated_at, confirmed_at, queued_at, sending_started_at,"
        "  blocked_reason, blocked_at, needs_review_reason, canceled_reason,"
        "  canceled_by, canceled_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
        "  ?, ?, ?, ?, ?)",
        (
            submission.submission_id,
            submission.channel.value,
            submission.channel_account_key,
            submission.operation.value,
            submission.listing_key,
            submission.plan_id,
            submission.source_revision_id,
            payload.payload_bytes,
            payload.payload_sha256,
            payload.payload_schema_version,
            encode_datetime(payload.frozen_at),
            submission.idempotency_key,
            submission.resubmits_submission_id,
            submission.created_by,
            encode_datetime(submission.created_at),
            submission.status.value,
            encode_datetime(submission.updated_at),
            encode_datetime(submission.confirmed_at) if submission.confirmed_at else None,
            encode_datetime(submission.queued_at) if submission.queued_at else None,
            encode_datetime(submission.sending_started_at)
            if submission.sending_started_at
            else None,
            submission.blocked_reason,
            encode_datetime(submission.blocked_at) if submission.blocked_at else None,
            submission.needs_review_reason,
            submission.canceled_reason,
            submission.canceled_by,
            encode_datetime(submission.canceled_at) if submission.canceled_at else None,
        ),
    )


def _insert_attempt_row(conn: sqlite3.Connection, attempt: SubmissionAttempt) -> None:
    conn.execute(
        "INSERT INTO submission_attempts"
        " (attempt_id, submission_id, sequence, kind, outcome, started_at,"
        "  finished_at, exchange_json, error_json, uncertain_reason, note)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            attempt.attempt_id,
            attempt.submission_id,
            attempt.sequence,
            attempt.kind.value,
            attempt.outcome.value,
            encode_datetime(attempt.started_at),
            encode_datetime(attempt.finished_at),
            _doc_text(_exchange_doc(attempt.exchange)),
            _doc_text(_error_doc(attempt.error)) if attempt.error is not None else None,
            attempt.uncertain_reason.value if attempt.uncertain_reason is not None else None,
            attempt.note,
        ),
    )


class SQLiteSubmissionRepository:
    """Submission / Attempt 持久化（migration 13）。

    - ``create`` 只接受 DRAFT 首次落库（幂等重放）；``save(previous, current)``
      乐观 CAS：身份/来源/**冻结 payload**（bytes+sha+schema+frozen_at）不可改写，
      状态迁移必须命中冻结 ``can_transition``，Attempt 只允许追加（前缀保持、
      attempt_id/序列唯一），非法/篡改/回退 fail-closed。
    - ``delete_draft`` 只允许物理删除 DRAFT（且无 Attempt）；其余状态保留审计。
    - Attempt 行/审计快照追加式：exchange 只保存脱敏结构与白名单 header（读取侧
      复核：非白名单 header / 非 canonical JSON 一律视为损坏）。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def create(self, submission: Submission) -> Submission:
        if not isinstance(submission, Submission):
            raise TypeError("submission must be a Submission")
        if submission.status is not SubmissionStatus.DRAFT:
            raise _invalid_state("submission_first_snapshot_not_draft")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = _load_submission(conn, submission.submission_id)
                if existing is not None:
                    if existing == submission:
                        return existing
                    raise _conflict("submission_id_already_exists")
                _require_listing(conn, submission.channel_account_key, submission.listing_key)
                if submission.plan_id is not None:
                    _require_plan_exists(conn, submission.plan_id)
                if submission.source_revision_id is not None:
                    revision = conn.execute(
                        "SELECT 1 FROM product_revisions WHERE revision_id = ? LIMIT 1",
                        (submission.source_revision_id,),
                    ).fetchone()
                    if revision is None:
                        raise _not_found("source_revision_id", "revision_not_found")
                if not submission.payload.payload_bytes:
                    raise _invalid_state("invalid_submission_payload")
                _insert_submission_row(conn, submission)
                loaded = _load_submission(conn, submission.submission_id)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save(self, previous: Submission, current: Submission) -> Submission:
        if not isinstance(previous, Submission) or not isinstance(current, Submission):
            raise TypeError("previous and current must be Submission instances")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_submission(conn, current.submission_id)
                if stored is None:
                    raise _not_found("submission_id", "submission_not_found")
                if stored != previous:
                    raise _conflict("submission_state_conflict")
                if stored == current:
                    return stored
                self._assert_submission_change_allowed(previous, current)
                self._update_submission_state(conn, current)
                loaded = _load_submission(conn, current.submission_id)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _assert_submission_change_allowed(previous: Submission, current: Submission) -> None:
        changed = {
            field.name
            for field in dataclasses.fields(Submission)
            if getattr(previous, field.name) != getattr(current, field.name)
        }
        illegal = changed & _SUBMISSION_IMMUTABLE
        if illegal:
            raise _conflict("submission_identity_or_payload_changed")
        if previous.status == current.status:
            if "attempts" in changed:
                raise _invalid_state("attempts_require_status_transition")
            if changed - {"updated_at"}:
                raise _conflict("submission_frozen_metadata_change")
            return
        if not can_transition(previous.status, current.status):
            raise _invalid_state("illegal_submission_transition")
        if (previous.status is SubmissionStatus.NEEDS_REVIEW
                and current.status is SubmissionStatus.RECONCILING
                and not previous.is_interrupted_reconcile()):
            raise _invalid_state("not_interrupted_reconcile")
        unsupported = changed - _SUBMISSION_STATE_FIELDS
        if unsupported:
            raise _conflict("submission_unsupported_change")
        # attempts 只允许在既有 attempts 之后继续追加（前缀保持）。
        previous_attempts = previous.attempts
        current_attempts = current.attempts
        if len(current_attempts) < len(previous_attempts):
            raise _conflict("submission_attempts_shrunk")
        for index, old in enumerate(previous_attempts):
            if index >= len(current_attempts) or current_attempts[index] != old:
                raise _conflict("submission_attempts_shrunk")
        new_attempts = current_attempts[len(previous_attempts):]
        seen_ids: set[str] = set()
        for attempt in new_attempts:
            if attempt.attempt_id in seen_ids:
                raise _conflict("duplicate_attempt_id")
            seen_ids.add(attempt.attempt_id)

    @staticmethod
    def _update_submission_state(
        conn: sqlite3.Connection, current: Submission
    ) -> None:
        conn.execute(
            "UPDATE submissions SET status = ?, updated_at = ?, confirmed_at = ?,"
            " queued_at = ?, sending_started_at = ?, blocked_reason = ?,"
            " blocked_at = ?, needs_review_reason = ?, canceled_reason = ?,"
            " canceled_by = ?, canceled_at = ? WHERE submission_id = ?",
            (
                current.status.value,
                encode_datetime(current.updated_at),
                encode_datetime(current.confirmed_at) if current.confirmed_at else None,
                encode_datetime(current.queued_at) if current.queued_at else None,
                encode_datetime(current.sending_started_at)
                if current.sending_started_at
                else None,
                current.blocked_reason,
                encode_datetime(current.blocked_at) if current.blocked_at else None,
                current.needs_review_reason,
                current.canceled_reason,
                current.canceled_by,
                encode_datetime(current.canceled_at) if current.canceled_at else None,
                current.submission_id,
            ),
        )
        already = {
            str(row[0])
            for row in conn.execute(
                "SELECT attempt_id FROM submission_attempts WHERE submission_id = ?",
                (current.submission_id,),
            ).fetchall()
        }
        for attempt in current.attempts:
            if attempt.attempt_id in already:
                continue
            _insert_attempt_row(conn, attempt)

    def get(self, submission_id: object) -> Submission | None:
        cleaned = _clean_key(submission_id, field="submission_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            return _load_submission(conn, cleaned)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_by_listing(
        self, channel_account_key: object, listing_key: object
    ) -> Sequence[Submission]:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        cleaned = _clean_key(listing_key, field="listing_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _SUBMISSION_SELECT
                + " WHERE channel_account_key = ? AND listing_key = ?"
                + " ORDER BY created_at, submission_id",
                (account_key, cleaned),
            ).fetchall()
            return tuple(_decode_submission_row(conn, row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_queued(
        self, *, limit: object | None = None
    ) -> Sequence[Submission]:
        """待发送 Submission（status=queued）：按 queued_at / submission_id 升序。"""
        cleaned_limit: int | None = None
        if limit is not None:
            cleaned_limit = _clean_limit(limit)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            sql = (
                _SUBMISSION_SELECT
                + " WHERE status = 'queued'"
                + " ORDER BY queued_at, created_at, submission_id"
            )
            if cleaned_limit is None:
                rows = conn.execute(sql).fetchall()
            else:
                rows = conn.execute(sql + " LIMIT ?", (cleaned_limit,)).fetchall()
            return tuple(_decode_submission_row(conn, row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def delete_draft(self, submission_id: object) -> None:
        """物理删除 DRAFT Submission（无 Attempt；DB trigger 拒绝非 draft）。"""
        cleaned = _clean_key(submission_id, field="submission_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_submission(conn, cleaned)
                if stored is None:
                    raise _not_found("submission_id", "submission_not_found")
                if stored.status is not SubmissionStatus.DRAFT:
                    raise _invalid_state("submission_not_draft")
                if stored.attempts:
                    raise _invalid_state("submission_has_attempts")
                conn.execute(
                    "DELETE FROM submissions WHERE submission_id = ?", (cleaned,)
                )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


# ===========================================================================
# Channel Job（原子 CAS 领取 / 收尾 / 取消 / 租约过期恢复；DB 内部租约列）
# ===========================================================================

_JOB_SELECT = (
    "SELECT job_id, job_type, submission_id, created_by, created_at, status,"
    " updated_at, started_at, finished_at, note, lease_owner, lease_expires_at"
    " FROM channel_jobs"
)

# Job DTO 中状态收尾允许变化的字段（其余恒定不变；started_at 领取后不改）。
_JOB_FINISH_MUTABLE = frozenset({"status", "updated_at", "finished_at", "note"})

# 租约时长（固定秒数；纯常量，不读时钟）。
_JOB_LEASE_DELTA = timedelta(seconds=_JOB_LEASE_SECONDS)


def _decode_job_row(row: sqlite3.Row) -> Job:
    try:
        return Job(
            job_id=_canonical_token(row, "job_id"),
            job_type=_canonical_token(row, "job_type"),
            submission_id=_canonical_token(row, "submission_id"),
            created_by=_canonical_token(row, "created_by"),
            created_at=_ts(row, "created_at"),
            status=parse_job_status(_canonical_text(row, "status")),
            updated_at=_ts(row, "updated_at"),
            started_at=_optional_ts(row, "started_at"),
            finished_at=_optional_ts(row, "finished_at"),
            note=_optional_free_text(row, "note"),
        )
    except _DecodeFailure:
        raise _corrupt_record() from None
    except (ValueError, TypeError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


def _load_job(conn: sqlite3.Connection, job_id: str) -> Job | None:
    row = conn.execute(_JOB_SELECT + " WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    return _decode_job_row(row)


# ---------------------------------------------------------------- conn 级写辅助
# （S6-04C SQLiteChannelStore 与窄 Repository 共用；调用方必须在单个事务内。
# lease 列是 DB 内部列：running 行必须有 lease，终态行释放租约。）


def _insert_job_row(conn: sqlite3.Connection, job: Job) -> None:
    """写入一条 PENDING Job 行（status/started/finished/lease 由后续 CAS 迁移）。"""
    if _inventory_distribution_blocks_skus(conn, _job_submission_skus(conn, job.submission_id)):
        raise _conflict("inventory_distribution_pending_for_sku")
    conn.execute(
        "INSERT INTO channel_jobs"
        " (job_id, job_type, submission_id, created_by, created_at,"
        "  status, updated_at, started_at, finished_at, note,"
        "  lease_owner, lease_expires_at)"
        " VALUES (?, ?, ?, ?, ?, 'pending', ?, NULL, NULL, NULL,"
        "  NULL, NULL)",
        (
            job.job_id,
            job.job_type,
            job.submission_id,
            job.created_by,
            encode_datetime(job.created_at),
            encode_datetime(job.updated_at),
        ),
    )


def _job_lease_owner(job_type: str) -> str:
    """Job 领取租约 owner token（与 Worker ``system:<job_type>`` 角色约定一致）。"""
    return f"system:{job_type}"


def _insert_description_step_locked(
    conn: sqlite3.Connection, submission: Submission, job: Job
) -> bool:
    """幂等植入**独立描述步骤**行（Submission + Job，单事务内；2026-09-14 修复）。

    - 同身份同内容重放 → 幂等 no-op（返回 False）；内容漂移 → ``ConflictError``；
    - 新插入 → 校验目标 Listing/来源 Plan 存在后写两行（返回 True）。
    只写描述步骤记录：**不**产生占用、不修改 Listing/价格/图片。
    """
    existing = _load_submission(conn, submission.submission_id)
    if existing is not None:
        if existing != submission:
            raise _conflict("description_step_drift")
        stored_job = _load_job(conn, job.job_id)
        if stored_job is None or stored_job != job:
            raise _conflict("description_step_drift")
        return False
    if conn.execute(
        "SELECT 1 FROM channel_jobs WHERE job_id = ? LIMIT 1", (job.job_id,)
    ).fetchone() is not None:
        raise _conflict("description_step_drift")
    _require_listing(conn, submission.channel_account_key, submission.listing_key)
    if submission.plan_id is not None:
        _require_plan_exists(conn, submission.plan_id)
    _insert_submission_row(conn, submission)
    _insert_job_row(conn, job)
    return True


def _write_job_claim_locked(
    conn: sqlite3.Connection, job: Job, *, claimed_at: datetime
) -> None:
    """原子 CAS 领取：pending → running（写 started_at/updated_at + 租约列）。

    以 ``status = 'pending'`` 作为行级乐观锁：rowcount != 1 时调用方抛稳定冲突。
    """
    conn.execute(
        "UPDATE channel_jobs SET status = 'running', started_at = ?,"
        " updated_at = ?, lease_owner = ?, lease_expires_at = ?"
        " WHERE job_id = ? AND status = 'pending'",
        (
            encode_datetime(claimed_at),
            encode_datetime(job.updated_at),
            _job_lease_owner(job.job_type),
            encode_datetime(claimed_at + _JOB_LEASE_DELTA),
            job.job_id,
        ),
    )


def _write_job_terminal_locked(conn: sqlite3.Connection, job: Job) -> None:
    """把 Job 行写为终态（status/updated_at/finished_at/note；释放租约）。"""
    conn.execute(
        "UPDATE channel_jobs SET status = ?, updated_at = ?,"
        " finished_at = ?, note = ?, lease_owner = NULL,"
        " lease_expires_at = NULL WHERE job_id = ?",
        (
            job.status.value,
            encode_datetime(job.updated_at),
            encode_datetime(job.finished_at) if job.finished_at is not None else None,
            job.note,
            job.job_id,
        ),
    )


# Job 语义列中终态/领取允许变化的字段（其余恒定；started_at 领取后不改）。
_JOB_TRANSITION_MUTABLE = frozenset(
    {"status", "updated_at", "started_at", "finished_at", "note"}
)


def _assert_job_change_allowed(previous: Job, current: Job) -> None:
    """冻结 Job 迁移 + 字段变化校验（身份/来源/created 不可改写）。"""
    if not job_can_transition(previous.status, current.status):
        raise _invalid_state("illegal_job_transition")
    changed = {
        field.name
        for field in dataclasses.fields(Job)
        if getattr(previous, field.name) != getattr(current, field.name)
    }
    illegal = changed - _JOB_TRANSITION_MUTABLE
    if illegal:
        raise _conflict("job_identity_changed")
    if previous.status is JobStatus.PENDING and current.status is JobStatus.RUNNING:
        if "started_at" not in changed and current.started_at is None:
            raise _invalid_state("job_claim_requires_started_at")
        return
    if "started_at" in changed:
        raise _conflict("job_started_at_frozen_after_claim")
    if current.status not in (
        JobStatus.SUCCEEDED,
        JobStatus.FAILED,
        JobStatus.UNKNOWN,
        JobStatus.CANCELED,
    ):
        raise _invalid_state("job_transition_not_terminal")


def _job_submission_skus(conn: sqlite3.Connection, submission_id: str) -> list[str]:
    """Job 所执行 Submission 的目标 Listing 成员 SKU 列表（同 SKU 串行依据）。"""
    rows = conn.execute(
        "SELECT m.internal_sku FROM channel_listing_members AS m"
        " JOIN submissions AS s ON s.channel_account_key = m.channel_account_key"
        "  AND s.listing_key = m.listing_key"
        " WHERE s.submission_id = ? ORDER BY m.internal_sku",
        (submission_id,),
    ).fetchall()
    return [str(row[0]) for row in rows]


class SQLiteChannelJobRepository:
    """Worker Job 持久化（migration 13 ``channel_jobs``）。

    - ``create`` 只接受 PENDING（幂等重放）；``list_ready`` 确定性返回 pending。
    - ``claim(job_id, worker_id, claimed_at)``：单个 IMMEDIATE 事务内原子 CAS
      pending → running（设置租约 lease_owner/lease_expires_at）；同 SKU 已有
      **未过期** running Job 时返回 None（稳定串行，不把渠道 IO 放进事务）。
    - ``finish(previous, current, worker_id)``：running → 终态 CAS（校验租约
      owner、冻结 ``job_can_transition``、语义列除 status/updated_at/finished_at/
      note 外恒定）并释放租约；``cancel`` 只允许 pending → canceled。
    - ``heartbeat`` 只续租（不改任何 Job DTO 语义列）；``expire_lost_leases``
      把租约过期的 running 行原子恢复为 unknown（Worker 崩溃/重启 fail-safe）。
    - 渠道 IO 执行期间 Worker 持有租约在事务外工作，DB 只记录领取/收尾/心跳。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def create(self, job: Job) -> Job:
        if not isinstance(job, Job):
            raise TypeError("job must be a Job")
        if job.status is not JobStatus.PENDING:
            raise _invalid_state("job_must_be_created_pending")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = _load_job(conn, job.job_id)
                if existing is not None:
                    if existing == job:
                        return existing
                    raise _conflict("job_id_already_exists")
                if conn.execute(
                    "SELECT 1 FROM submissions WHERE submission_id = ? LIMIT 1",
                    (job.submission_id,),
                ).fetchone() is None:
                    raise _not_found("submission_id", "submission_not_found")
                _insert_job_row(conn, job)
                loaded = _load_job(conn, job.job_id)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_ready(self, *, limit: object | None = None) -> Sequence[Job]:
        """待领取 Job（pending）：created_at / job_id 升序（确定性队列）。"""
        cleaned_limit: int | None = None
        if limit is not None:
            cleaned_limit = _clean_limit(limit)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            sql = _JOB_SELECT + " WHERE status = 'pending'" \
                + " ORDER BY created_at, job_id"
            if cleaned_limit is None:
                rows = conn.execute(sql).fetchall()
            else:
                rows = conn.execute(sql + " LIMIT ?", (cleaned_limit,)).fetchall()
            return tuple(_decode_job_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def claim(
        self,
        job_id: object,
        *,
        worker_id: object,
        claimed_at: datetime,
    ) -> Job | None:
        """原子领取一个 pending Job。

        - Job 必须仍为 pending 且其 Submission 处于可执行状态（queued/unknown）；
        - 同 SKU 存在其他**未过期** running Job 时返回 None（保持稳定串行）；
        - 成功则置 running、记录 worker/租约并返回新 Job；否则返回 None（不抛错，
          调用方按队列纪律选下一个候选）。
        """
        cleaned = _clean_key(job_id, field="job_id")
        worker = _clean_worker(worker_id)
        claimed = _ensure_aware(claimed_at, field="claimed_at")
        expires = encode_datetime(claimed + _JOB_LEASE_DELTA)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = conn.execute(
                    _JOB_SELECT + " WHERE job_id = ?", (cleaned,)
                ).fetchone()
                if row is None:
                    return None
                if str(row["status"]) != "pending":
                    return None
                submission_id = str(row["submission_id"])
                viability = conn.execute(
                    "SELECT status FROM submissions WHERE submission_id = ?",
                    (submission_id,),
                ).fetchone()
                if viability is None or str(viability[0]) not in ("queued", "unknown"):
                    return None
                skus = _job_submission_skus(conn, submission_id)
                if skus:
                    placeholders = ", ".join("?" for _ in skus)
                    blocker = conn.execute(
                        "SELECT 1 FROM channel_jobs AS b"
                        " JOIN submissions AS s ON s.submission_id = b.submission_id"
                        " JOIN channel_listing_members AS m"
                        "   ON m.channel_account_key = s.channel_account_key"
                        "  AND m.listing_key = s.listing_key"
                        f" WHERE b.status = 'running' AND b.job_id <> ?"
                        f" AND b.lease_expires_at > ? AND m.internal_sku IN ({placeholders})"
                        " LIMIT 1",
                        (cleaned, encode_datetime(claimed), *skus),
                    ).fetchone()
                    if blocker is not None:
                        return None
                conn.execute(
                    "UPDATE channel_jobs SET status = 'running', started_at = ?,"
                    " updated_at = ?, lease_owner = ?, lease_expires_at = ?"
                    " WHERE job_id = ? AND status = 'pending'",
                    (encode_datetime(claimed), encode_datetime(claimed), worker,
                     expires, cleaned),
                )
                loaded = _load_job(conn, cleaned)
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def heartbeat(
        self, job_id: object, *, worker_id: object, at: datetime
    ) -> Job:
        """Worker 在事务外执行 IO 期间续租：只延长 lease_expires_at（不动语义列）。"""
        cleaned = _clean_key(job_id, field="job_id")
        worker = _clean_worker(worker_id)
        at_aware = _ensure_aware(at, field="at")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = conn.execute(
                    "SELECT lease_owner, status FROM channel_jobs WHERE job_id = ?",
                    (cleaned,),
                ).fetchone()
                if row is None:
                    raise _not_found("job_id", "job_not_found")
                if str(row["status"]) != "running" or row["lease_owner"] != worker:
                    raise _conflict("job_lease_lost")
                conn.execute(
                    "UPDATE channel_jobs SET lease_expires_at = ? WHERE job_id = ?",
                    (encode_datetime(at_aware + _JOB_LEASE_DELTA), cleaned),
                )
                loaded = _load_job(conn, cleaned)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def finish(
        self, previous: Job, current: Job, *, worker_id: object
    ) -> Job:
        """running → 终态原子收尾（校验租约 owner 与冻结迁移；失败稳定冲突）。"""
        if not isinstance(previous, Job) or not isinstance(current, Job):
            raise TypeError("previous and current must be Job instances")
        worker = _clean_worker(worker_id)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_job(conn, current.job_id)
                if stored is None:
                    raise _not_found("job_id", "job_not_found")
                if stored != previous:
                    raise _conflict("job_state_conflict")
                lease_owner = conn.execute(
                    "SELECT lease_owner FROM channel_jobs WHERE job_id = ?",
                    (current.job_id,),
                ).fetchone()
                owner = None if lease_owner is None else lease_owner[0]
                self._assert_finish_allowed(stored, current, owner=owner, worker=worker)
                conn.execute(
                    "UPDATE channel_jobs SET status = ?, updated_at = ?,"
                    " finished_at = ?, note = ?, lease_owner = NULL,"
                    " lease_expires_at = NULL WHERE job_id = ?",
                    (
                        current.status.value,
                        encode_datetime(current.updated_at),
                        encode_datetime(current.finished_at)
                        if current.finished_at is not None
                        else None,
                        current.note,
                        current.job_id,
                    ),
                )
                loaded = _load_job(conn, current.job_id)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _assert_finish_allowed(
        stored: Job, current: Job, *, owner: object, worker: str
    ) -> None:
        if stored.status is not JobStatus.RUNNING:
            raise _conflict("job_not_running")
        if owner is None or str(owner) != worker:
            raise _conflict("job_lease_lost")
        if not job_can_transition(stored.status, current.status):
            raise _invalid_state("illegal_job_transition")
        changed = {
            field.name
            for field in dataclasses.fields(Job)
            if getattr(stored, field.name) != getattr(current, field.name)
        }
        illegal = changed - _JOB_FINISH_MUTABLE
        if illegal:
            raise _conflict("job_identity_changed")
        if current.status not in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.UNKNOWN):
            raise _invalid_state("illegal_job_transition")

    def cancel(self, previous: Job, current: Job) -> Job:
        """pending → canceled（只允许入队 Job 取消；非法迁移 fail-closed）。"""
        if not isinstance(previous, Job) or not isinstance(current, Job):
            raise TypeError("previous and current must be Job instances")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_job(conn, current.job_id)
                if stored is None:
                    raise _not_found("job_id", "job_not_found")
                if stored != previous:
                    raise _conflict("job_state_conflict")
                if not job_can_transition(stored.status, current.status):
                    raise _invalid_state("illegal_job_transition")
                if stored.status is not JobStatus.PENDING:
                    raise _invalid_state("illegal_job_transition")
                changed = {
                    field.name
                    for field in dataclasses.fields(Job)
                    if getattr(stored, field.name) != getattr(current, field.name)
                }
                illegal = changed - _JOB_FINISH_MUTABLE
                if illegal:
                    raise _conflict("job_identity_changed")
                conn.execute(
                    "UPDATE channel_jobs SET status = ?, updated_at = ?,"
                    " finished_at = ?, note = ? WHERE job_id = ?",
                    (
                        current.status.value,
                        encode_datetime(current.updated_at),
                        encode_datetime(current.finished_at)
                        if current.finished_at is not None
                        else None,
                        current.note,
                        current.job_id,
                    ),
                )
                loaded = _load_job(conn, current.job_id)
                if loaded is None:
                    raise _corrupt_record()
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def expire_lost_leases(self, *, at: datetime) -> Sequence[Job]:
        """把租约已过期的 running Job 原子恢复为 unknown（不自动重放不确定写）。

        返回受影响 Job（unknown + finished_at=at）；调用方（Worker 启动/恢复）据此
        与其 Submission 的 fail-safe 决策衔接。
        """
        at_aware = _ensure_aware(at, field="at")
        encoded = encode_datetime(at_aware)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                rows = conn.execute(
                    "SELECT job_id FROM channel_jobs"
                    " WHERE status = 'running' AND lease_expires_at IS NOT NULL"
                    " AND lease_expires_at <= ?",
                    (encoded,),
                ).fetchall()
                job_ids = [str(row[0]) for row in rows]
                if job_ids:
                    conn.execute(
                        "UPDATE channel_jobs SET status = 'unknown', finished_at = ?,"
                        " updated_at = ?, lease_owner = NULL, lease_expires_at = NULL"
                        " WHERE status = 'running' AND lease_expires_at IS NOT NULL"
                        " AND lease_expires_at <= ?",
                        (encoded, encoded, encoded),
                    )
                result: list[Job] = []
                for job_id in job_ids:
                    job = _load_job(conn, job_id)
                    if job is None:
                        raise _corrupt_record()
                    result.append(job)
                return tuple(result)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get(self, job_id: object) -> Job | None:
        cleaned = _clean_key(job_id, field="job_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            return _load_job(conn, cleaned)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


# ===========================================================================
# Observed Snapshot（每 Listing 最近一次成功观测缓存）
# ===========================================================================

_SNAPSHOT_SELECT = (
    "SELECT channel_account_key, listing_key, channel, external_listing_id,"
    " observed_at, values_json FROM channel_observed_snapshots"
)


def _snapshot_values_doc(snapshot: ObservedSnapshot) -> dict[str, object]:
    return {key: item for key, item in (snapshot.values or {}).items()}


def _decode_snapshot_row(row: sqlite3.Row, *, checked_keys: set[str] | None = None) -> ObservedSnapshot:
    try:
        values_doc = _doc_column(row, "values_json")
        values = _doc_mapping(values_doc, field="values")
        if checked_keys is None:
            _ensure_no_sensitive_keys(values, field="values")
        else:
            # Only reuse exact field-name checks within this batch, never values.
            for key in values:
                if key not in checked_keys:
                    if _matches_sensitive_key(key):
                        _fail()
                    checked_keys.add(key)
        for item in values.values():
            if isinstance(item, bool) or not isinstance(item, (int, str)):
                raise ValueError("invalid stored observed value")
        return ObservedSnapshot(
            listing_key=_canonical_token(row, "listing_key"),
            channel=parse_channel(_canonical_text(row, "channel")),
            channel_account_key=_canonical_token(row, "channel_account_key"),
            observed_at=_ts(row, "observed_at"),
            external_listing_id=_optional_token(row, "external_listing_id"),
            values=values,
        )
    except _DecodeFailure:
        raise _corrupt_record() from None
    except (ValueError, TypeError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


class SQLiteObservedSnapshotRepository:
    """Observed Snapshot 缓存（migration 13 ``channel_observed_snapshots``）。

    - 每个 Listing 至多一行**最近一次成功观测**；``put`` 只允许以更晚的
      ``observed_at`` 覆盖同一 Listing（更早/同刻异内容拒绝，同刻同内容幂等）。
    - 查询失败不删除旧快照：本类**没有** delete/历史 API；Application 层读取后自行
      构造 ``ChannelQueryResult``（旧快照可作 stale 展示，从不伪装实时）。
    - 行不可删除（trigger），缓存语义：旧的最近成功记录保留直至被更新成功观测替换。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    def put(self, snapshot: ObservedSnapshot) -> ObservedSnapshot:
        """保存一次成功观测（只允许以更晚的 observed_at 覆盖同一 Listing）。

        写侧门禁：``values`` 出现敏感命名键（access_token/client_secret/…）在
        **任何数据库写入前**拒绝（InvalidArgumentError ``sensitive_key``，零写入）；
        合法观测键（channel_status/price_clp/available_units…）不受影响。
        """
        if not isinstance(snapshot, ObservedSnapshot):
            raise TypeError("snapshot must be an ObservedSnapshot")
        _reject_sensitive_keys(dict(snapshot.values or {}), field="values")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                _require_listing(conn, snapshot.channel_account_key, snapshot.listing_key)
                listing_channel = _listing_channel(
                    conn, snapshot.channel_account_key, snapshot.listing_key
                )
                if listing_channel != snapshot.channel:
                    raise InvalidArgumentError(
                        "snapshot channel does not match its listing",
                        details={"field": "channel", "reason": "channel_mismatch"},
                    )
                row = conn.execute(
                    _SNAPSHOT_SELECT
                    + " WHERE channel_account_key = ? AND listing_key = ?",
                    (snapshot.channel_account_key, snapshot.listing_key),
                ).fetchone()
                if row is not None:
                    stored = _decode_snapshot_row(row)
                    if stored.observed_at > snapshot.observed_at:
                        raise _invalid_state("stale_snapshot_write")
                    if stored.observed_at == snapshot.observed_at:
                        if stored == snapshot:
                            return stored
                        raise _conflict("snapshot_content_mismatch")
                    conn.execute(
                        "UPDATE channel_observed_snapshots SET external_listing_id = ?,"
                        " observed_at = ?, values_json = ?"
                        " WHERE channel_account_key = ? AND listing_key = ?",
                        (
                            snapshot.external_listing_id,
                            encode_datetime(snapshot.observed_at),
                            _doc_text(_snapshot_values_doc(snapshot)),
                            snapshot.channel_account_key,
                            snapshot.listing_key,
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO channel_observed_snapshots"
                        " (channel_account_key, listing_key, channel,"
                        "  external_listing_id, observed_at, values_json)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            snapshot.channel_account_key,
                            snapshot.listing_key,
                            snapshot.channel.value,
                            snapshot.external_listing_id,
                            encode_datetime(snapshot.observed_at),
                            _doc_text(_snapshot_values_doc(snapshot)),
                        ),
                    )
                loaded = conn.execute(
                    _SNAPSHOT_SELECT
                    + " WHERE channel_account_key = ? AND listing_key = ?",
                    (snapshot.channel_account_key, snapshot.listing_key),
                ).fetchone()
                if loaded is None:
                    raise _corrupt_record()
                return _decode_snapshot_row(loaded)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get(self, channel_account_key: object, listing_key: object) -> ObservedSnapshot | None:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        cleaned = _clean_key(listing_key, field="listing_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _SNAPSHOT_SELECT
                + " WHERE channel_account_key = ? AND listing_key = ?",
                (account_key, cleaned),
            ).fetchone()
            return _decode_snapshot_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


    def get_many(self, channel_account_key: str, listing_keys):
        account = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            conn.execute("BEGIN")
            result = dict.fromkeys(_clean_key(key, field="listing_key") for key in listing_keys)
            checked_keys: set[str] = set()
            if result:
                rows = conn.execute(
                    _SNAPSHOT_SELECT + " WHERE channel_account_key=? AND listing_key IN "
                    "(SELECT value FROM json_each(?))",
                    (account, json.dumps(list(result))),
                )
                for row in rows:
                    result[row["listing_key"]] = _decode_snapshot_row(row, checked_keys=checked_keys)
            return result
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()


def _ensure_aware(value: datetime, *, field: str) -> datetime:
    """把显式时间参数归一为 tz-aware UTC 值（naive 属编程错误，抛稳定错误）。"""
    if not isinstance(value, datetime):
        raise InvalidArgumentError(
            f"{field} must be a datetime",
            details={"field": field, "reason": "invalid_type"},
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise InvalidArgumentError(
            f"{field} must be timezone-aware",
            details={"field": field, "reason": "naive_datetime"},
        )
    return value.astimezone(timezone.utc)


# ===========================================================================
# SQLiteChannelStore（S6-04C：ChannelStore Application Port 的统一 SQLite 实现）
# ===========================================================================
#
# 在 migration 12（channel_allocations/occupancy_change_history）与 migration 13
# （channel_accounts/…/channel_jobs）之上实现 ``application.channel.services``
# 冻结的 ``ChannelStore`` Port（services/worker 唯一消费的 Repository 面）：
#
# - **读取顺序确定性 / 身份唯一不可覆盖**：全部 ``list_*`` 按 Port docstring 的
#   created_at 升序、同刻身份升序；读取与简单写方法复用窄 Repository（本模块其余
#   类）或在同一只读语句内执行，语义与 Port docstring 逐条一致。
# - **单方法原子**：每个写方法都在单个 ``SQLiteDatabase.transaction``（BEGIN
#   IMMEDIATE）内完成「读取存行 → 幂等/漂移/CAS 复核 → 落库」；同身份同内容重放
#   幂等（零写入），内容/状态漂移抛稳定 ``ConflictError``（reason 固定）。
# - **Worker 原子方法 = 同一事务**：``claim_job`` / ``claim_send`` /
#   ``block_before_send`` / ``finalize_execution`` 各自把涉及的 Job / Submission /
#   Listing / Plan 行与完整 ``occupancy_effects`` 占用批次放进**同一个** BEGIN
#   IMMEDIATE 事务，以存储态（Job PENDING/RUNNING、Submission QUEUED/SENDING/
#   RECONCILING）做乐观 CAS；任何失败（含任一条 SKU 的容量/暴露量复核）整笔回滚、
#   零部分写入——绝不用多个各自提交的窄 Repository 调用伪装原子性。
# - **占用写唯一入口 = finalize 的 effect 批次**：每批效果在事务内按
#   ``(submission_id, internal_sku, channel_account_key)`` 做**域隔离 SHA-256**
#   确定性派生 ``OccupancyChange.change_id``（``occ-`` + 64 位十六进制，固定有界；
#   operation_id 同理有界），并复用 migration 12 的 conn 级
#   ``_commit_change_locked``（同键同指纹重放幂等、漂移冲突、效果复核 +
#   confirmed+unknown ≤ on_hand 乐观 CAS）；CONFIRM / MARK_UNKNOWN 走
#   ``apply_outcome``，CONFIRM_UNKNOWN 走 ``reconcile_change``（要求该 change 既有
#   unknown ≥ base_units；成功后沿同一 change 历史推进到 SUCCEEDED，重复终结不
#   重复占用）。禁止自动释放/补偿写。
# - **effects 与持久状态严格绑定（任何实体写前，含精确重放）**：finalize 先按
#   冻结语义从存行 Submission + 持久 Plan 推导期望批次（SEND 成功=全部 member
#   CONFIRM；SEND unknown=全部 member MARK_UNKNOWN；对账成功=全部 member
#   CONFIRM_UNKNOWN；失败/NEEDS_REVIEW/非 publish=空），与调用方
#   ``occupancy_effects`` 全序比较——省略/多 SKU/少项/数量/kind/顺序/账号漂移
#   一律稳定 ``ConflictError``（reason ``occupancy_effects_drift``）、零写入；不
#   信任可选 ``plan`` 参数代替持久 Plan。
# - **失败注入测试缝**：``finalize_execution`` 内的占用批次经
#   ``_apply_occupancy_effects_locked`` 应用；测试可子类化覆写该叶方法在事务中途
#   抛错，验证整笔回滚。
#
# 本类不读取环境变量、不读时钟（时间全部来自 DTO / 显式参数）、不做授权或运行
# 模式判断、不发起任何渠道 IO；所有键一律当不透明 token，不当路径解析。


def _store_changed_fields(previous: object, current: object) -> set[str]:
    """两个同型 frozen DTO 之间发生变化的字段名集合。"""
    return {
        field.name
        for field in dataclasses.fields(previous)
        if getattr(previous, field.name) != getattr(current, field.name)
    }


def _store_anchor(expected: object | None, stored: object) -> None:
    """乐观 CAS 锚点：``expected`` 非 None 且与存行状态不一致 → 稳定陈旧写冲突。"""
    if expected is not None and stored is not expected:
        raise _conflict("stale_write")


def _store_occupancy_change_id(
    submission_id: str, internal_sku: str, channel_account_key: str
) -> tuple[str, str]:
    """确定性派生占用 change 身份：(change_id, operation_id)。

    同一 ``(submission_id, internal_sku, channel_account_key)`` 永远映射到同一
    占用 change —— UNKNOWN 后的 reconcile（CONFIRM_UNKNOWN）沿**同一历史**推进
    到 SUCCEEDED，崩溃/重放重复终结不会建立第二条占用链。

    **有界性（Codex 验收）**：三个输入 token 均为域合法身份、长度不受业务约束，
    直接拼接会让派生 ID 随输入无界增长。因此身份改为对域隔离、换行定界、无歧义
    的输入文本做 SHA-256：``change_id`` 固定为 ``occ-`` + 64 位小写十六进制（68
    字符）、``operation_id`` 固定为 ``submission:`` + 64 位小写十六进制（75
    字符）——与输入长度无关，重复输入重放得到逐字节相同 ID。token 由领域层保证
    不含换行/空白/控制字符，因此该编码无歧义、确定性、可逆追溯（审计仍能按
    submission/SKU/account 重建同一身份）。
    """
    digest = hashlib.sha256(
        f"channel-store-occupancy\nsubmission={submission_id}\n"
        f"sku={internal_sku}\naccount={channel_account_key}\n".encode("utf-8")
    ).hexdigest()
    return f"occ-{digest}", f"submission:{digest}"


def _legacy_unknown_transition_is_proven_locked(
    conn: sqlite3.Connection, submission: Submission, effect: SkuOccupancyEffect
) -> bool:
    """Recognize an exact pre-schema-36 UNKNOWN→SUCCEEDED transition without attribution.

    Old occupancy rows are account/SKU aggregates. Only the same immutable event id,
    matching UNKNOWN and SUCCEEDED history snapshots, and the current aggregate writer
    together prove that this transition was already applied. We deliberately leave the
    link ledger absent instead of assigning those historical units to a listing.
    """
    if (
        submission.status is not SubmissionStatus.SUCCEEDED
        or not submission.attempts
        or submission.attempts[-1].kind is not AttemptKind.RECONCILE
        or submission.attempts[-1].outcome is not AttemptOutcome.SUCCEEDED
        or not any(
            attempt.kind is AttemptKind.SEND and attempt.outcome is AttemptOutcome.UNKNOWN
            for attempt in submission.attempts[:-1]
        )
    ):
        return False
    change_id, _ = _store_occupancy_change_id(
        submission.submission_id, effect.internal_sku, effect.channel_account_key
    )
    rows = conn.execute(
        "SELECT status, internal_sku, channel_account_key, quantity_delta, confirmed_after, unknown_after"
        " FROM occupancy_change_history WHERE change_id = ? AND status IN ('unknown','succeeded')",
        (change_id,),
    ).fetchall()
    by_status = {str(row["status"]): row for row in rows}
    unknown = by_status.get("unknown")
    succeeded = by_status.get("succeeded")
    if unknown is None or succeeded is None:
        return False
    if any(
        str(row["internal_sku"]) != effect.internal_sku
        or str(row["channel_account_key"]) != effect.channel_account_key
        or _int_column(row, "quantity_delta") != effect.base_units
        for row in (unknown, succeeded)
    ):
        return False
    before_confirmed = _int_column(unknown, "confirmed_after")
    before_unknown = _int_column(unknown, "unknown_after")
    after_confirmed = _int_column(succeeded, "confirmed_after")
    after_unknown = _int_column(succeeded, "unknown_after")
    if (
        before_unknown < effect.base_units
        or after_confirmed != before_confirmed + effect.base_units
        or after_unknown != before_unknown - effect.base_units
    ):
        return False
    allocation = conn.execute(
        "SELECT confirmed_quantity, unknown_exposure_quantity, writer_type, writer_id, writer_state"
        " FROM channel_allocations WHERE internal_sku = ? AND channel_account_key = ?",
        (effect.internal_sku, effect.channel_account_key),
    ).fetchone()
    return bool(
        allocation is not None
        and _int_column(allocation, "confirmed_quantity") == after_confirmed
        and _int_column(allocation, "unknown_exposure_quantity") == after_unknown
        and str(allocation["writer_type"]) == "change"
        and str(allocation["writer_id"]) == change_id
        and str(allocation["writer_state"]) == "succeeded"
    )


def _legacy_forbidden_delete_release_is_proven_locked(
    conn: sqlite3.Connection,
    submission: Submission,
    effect: SkuOccupancyEffect,
    listing: ChannelListing,
    source_plan: ListingPlan,
    source_member: PlanMember,
) -> bool:
    """Allow a fully evidenced legacy aggregate release, keeping it unattributed."""
    if (
        submission.status is not SubmissionStatus.SUCCEEDED
        or submission.payload.payload_schema_version != "mercado.forbidden-delete.v1"
        or source_member.required_base_units != effect.base_units
    ):
        return False
    rows = conn.execute(
        _SUBMISSION_SELECT + " WHERE channel_account_key = ? AND listing_key = ?",
        (listing.channel_account_key, listing.listing_key),
    ).fetchall()
    sources = [
        _decode_submission_row(conn, row)
        for row in rows
        if row["operation"] == SubmissionOperation.PUBLISH.value
        and row["status"] == SubmissionStatus.SUCCEEDED.value
        and row["plan_id"] == source_plan.plan_id
    ]
    if len(sources) != 1:
        return False
    source = sources[0]
    source_change_id, _ = _store_occupancy_change_id(
        source.submission_id, effect.internal_sku, effect.channel_account_key
    )
    source_history = conn.execute(
        "SELECT internal_sku,channel_account_key,quantity_delta,confirmed_after,unknown_after"
        " FROM occupancy_change_history WHERE change_id = ? AND status = 'succeeded'",
        (source_change_id,),
    ).fetchone()
    if (
        source_history is None
        or str(source_history["internal_sku"]) != effect.internal_sku
        or str(source_history["channel_account_key"]) != effect.channel_account_key
        or _int_column(source_history, "quantity_delta") != effect.base_units
        or _int_column(source_history, "confirmed_after") != effect.base_units
        or _int_column(source_history, "unknown_after") != 0
    ):
        return False
    digest = hashlib.sha256(
        f"channel-store-forbidden-delete\nsubmission={submission.submission_id}\n"
        f"sku={effect.internal_sku}\naccount={effect.channel_account_key}".encode("utf-8")
    ).hexdigest()
    release_id = f"occ-{digest}"
    release_history = conn.execute(
        "SELECT internal_sku,channel_account_key,quantity_delta,confirmed_after,unknown_after"
        " FROM occupancy_change_history WHERE change_id = ? AND status = 'succeeded'",
        (release_id,),
    ).fetchone()
    allocation = conn.execute(
        "SELECT confirmed_quantity,unknown_exposure_quantity,writer_type,writer_id,writer_state"
        " FROM channel_allocations WHERE internal_sku = ? AND channel_account_key = ?",
        (effect.internal_sku, effect.channel_account_key),
    ).fetchone()
    return bool(
        release_history is not None
        and str(release_history["internal_sku"]) == effect.internal_sku
        and str(release_history["channel_account_key"]) == effect.channel_account_key
        and _int_column(release_history, "quantity_delta") == -effect.base_units
        and _int_column(release_history, "confirmed_after") == 0
        and _int_column(release_history, "unknown_after") == 0
        and allocation is not None
        and _int_column(allocation, "confirmed_quantity") == 0
        and _int_column(allocation, "unknown_exposure_quantity") == 0
        and str(allocation["writer_type"]) == "change"
        and str(allocation["writer_id"]) == release_id
        and str(allocation["writer_state"]) == "succeeded"
    )


def _store_occupancy_result_locked(
    conn: sqlite3.Connection,
    *,
    change_id: str,
    operation_id: str,
    internal_sku: str,
    channel_account_key: str,
    delta: int,
    kind: OccupancyEffectKind,
) -> tuple[OccupancyChange, ChannelAllocation]:
    """按 S6 效果语义用冻结纯函数推导占用 change 与结果行（值域错误直接上抛）。

    - ``CONFIRM``：目标 SUCCEEDED（``apply_outcome`` confirmed：confirmed += d；
      若该 change 此前已是 UNKNOWN 只能经 reconcile 转入，见下）。
    - ``MARK_UNKNOWN``：目标 UNKNOWN（``apply_outcome`` unknown：unknown += d，
      安全占用，禁止自动释放）。
    - ``CONFIRM_UNKNOWN``：目标 SUCCEEDED，只允许 **reconcile** 语义
      （``reconcile_change`` confirmed：unknown -= d、confirmed += d，要求既有
      unknown ≥ d，否则 ``InvalidStateError`` reason ``exposure_mismatch``）。
    """
    prior_status: OccupancyChangeStatus | None = None
    rows = conn.execute(
        "SELECT status FROM occupancy_change_history WHERE change_id = ?"
        " ORDER BY rowid",
        (change_id,),
    ).fetchall()
    if rows:
        try:
            prior_status = OccupancyChangeStatus.parse(_canonical_text(rows[-1], "status"))
        except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
            raise _corrupt_record() from exc
    # 目标状态先定（CONFIRM/CONFIRM_UNKNOWN → SUCCEEDED；MARK_UNKNOWN → UNKNOWN）。
    target_status = (
        OccupancyChangeStatus.RESERVED
        if kind is OccupancyEffectKind.RESERVE
        else OccupancyChangeStatus.UNKNOWN
        if kind is OccupancyEffectKind.MARK_UNKNOWN
        else OccupancyChangeStatus.RELEASED_NO_SIDE_EFFECT
        if kind is OccupancyEffectKind.RELEASE_NO_SIDE_EFFECT
        else OccupancyChangeStatus.SUCCEEDED
    )

    def _change(status: OccupancyChangeStatus) -> OccupancyChange:
        return OccupancyChange(
            change_id=change_id,
            operation_id=operation_id,
            internal_sku=internal_sku,
            channel_account_key=channel_account_key,
            quantity_delta=delta,
            status=status,
        )

    # 同键同状态已提交（精确重放）：结果行直接取自该历史快照 —— 指纹因此与首次
    # 提交逐字节一致（no-op，不重复占用）；内容漂移留给 ``_commit_change_locked``
    # 以同键不同指纹拒绝。
    snapshot = conn.execute(
        "SELECT confirmed_after, unknown_after FROM occupancy_change_history"
        " WHERE change_id = ? AND status = ?",
        (change_id, target_status.value),
    ).fetchone()
    if snapshot is not None:
        try:
            after_confirmed = _int_column(snapshot, "confirmed_after")
            after_unknown = _int_column(snapshot, "unknown_after")
        except (TypeError, ValueError) as exc:
            raise _corrupt_record() from exc
        return (
            _change(target_status),
            ChannelAllocation(
                internal_sku=internal_sku,
                channel_account_key=channel_account_key,
                confirmed_quantity=after_confirmed,
                unknown_exposure_quantity=after_unknown,
            ),
        )
    base = _read_allocation_row(conn, internal_sku, channel_account_key)
    base_row = (
        base
        if base is not None
        else ChannelAllocation(
            internal_sku=internal_sku,
            channel_account_key=channel_account_key,
            confirmed_quantity=0,
            unknown_exposure_quantity=0,
        )
    )

    if kind is OccupancyEffectKind.RESERVE:
        _, resulting = apply_outcome(
            _change(OccupancyChangeStatus.QUEUED),
            base_row,
            ChannelMutationOutcome.UNKNOWN,
        )
        return _change(OccupancyChangeStatus.RESERVED), resulting
    if kind is OccupancyEffectKind.MARK_UNKNOWN:
        if prior_status is OccupancyChangeStatus.RESERVED:
            return _change(OccupancyChangeStatus.UNKNOWN), base_row
        _, resulting = apply_outcome(
            _change(OccupancyChangeStatus.QUEUED), base_row, ChannelMutationOutcome.UNKNOWN
        )
        return _change(OccupancyChangeStatus.UNKNOWN), resulting
    if kind is OccupancyEffectKind.RELEASE_NO_SIDE_EFFECT:
        if prior_status is not OccupancyChangeStatus.RESERVED or base_row.unknown_exposure_quantity < delta:
            raise _invalid_state("release_no_side_effect_requires_reservation")
        return _change(OccupancyChangeStatus.RELEASED_NO_SIDE_EFFECT), ChannelAllocation(
            internal_sku=internal_sku,
            channel_account_key=channel_account_key,
            confirmed_quantity=base_row.confirmed_quantity,
            unknown_exposure_quantity=base_row.unknown_exposure_quantity-delta,
        )
    if kind is OccupancyEffectKind.CONFIRM_UNKNOWN:
        if prior_status is not OccupancyChangeStatus.UNKNOWN:
            raise _invalid_state("confirm_unknown_requires_unknown")
        _, resulting = reconcile_change(
            _change(OccupancyChangeStatus.UNKNOWN),
            base_row,
            ChannelMutationOutcome.CONFIRMED,
        )
        return _change(OccupancyChangeStatus.SUCCEEDED), resulting
    if prior_status in (OccupancyChangeStatus.UNKNOWN, OccupancyChangeStatus.RESERVED):
        # 该 submission 的占用此前已 UNKNOWN（数据漂移）：只能经 reconcile 转确认。
        _, resulting = reconcile_change(
            _change(OccupancyChangeStatus.UNKNOWN),
            base_row,
            ChannelMutationOutcome.CONFIRMED,
        )
    else:
        _, resulting = apply_outcome(
            _change(OccupancyChangeStatus.QUEUED),
            base_row,
            ChannelMutationOutcome.CONFIRMED,
        )
    return _change(OccupancyChangeStatus.SUCCEEDED), resulting


def _direct_replacement(conn, original, replacement, member, source):
    """直管刊登从未建立本地占用。发现混用或任何占用证据都停止替换。"""
    if original.inventory_policy.value != "channel_direct":
        return False
    sku, account = member.internal_sku, original.channel_account_key
    change, _ = _store_occupancy_change_id(source.submission_id, sku, account)
    if (replacement.inventory_policy.value != "channel_direct"
            or len(original.members) != 1 or len(replacement.members) != 1
            or original.members != replacement.members or member.components
            or original.source_revision_id != replacement.source_revision_id
            or original.content.category_id == replacement.content.category_id
            or _read_allocation_row(conn, sku, account) is not None
            or conn.execute("SELECT 1 FROM occupancy_change_history WHERE change_id=?", (change,)).fetchone()):
        raise _conflict("replacement_direct_binding_mismatch")
    return True


def _store_expected_occupancy_effects_locked(
    conn: sqlite3.Connection, submission: Submission
) -> tuple[SkuOccupancyEffect, ...]:
    """按冻结语义推导 finalize 的 Submission 终态**必须**携带的占用批次。

    规则只读**持久化**状态（存行 Submission + 按其 ``plan_id`` 取持久 Plan 最新
    快照；不使用调用方可选 ``plan`` 参数），与 ``commerce_ops.worker`` 的冻结行为
    逐条一致（``build_occupancy_effects`` 是 worker 侧唯一解释处）：

    - operation 非 PUBLISH（update/stop…）：任何终态都不带占用 → ``()``；
    - operation PUBLISH 但缺 ``plan_id`` → fail-closed（``publish_submission_requires_plan``）；
    - SEND 成功（status SUCCEEDED 且最后 Attempt.kind == SEND）→ 恰为当前
      Submission 所属 Listing 成员的 ``CONFIRM``；
    - SEND 不确定（status UNKNOWN）→ 恰为当前 Listing 成员的 ``MARK_UNKNOWN``；
    - 只读对账成功（status SUCCEEDED 且最后 Attempt.kind == RECONCILE）→ 恰为
      当前 Listing 成员的 ``CONFIRM_UNKNOWN``；
    - 明确失败 / NEEDS_REVIEW / 其它终态 → ``()``（失败不改变占用、不自动释放）。

    逐条精确：账号 = ``Submission.channel_account_key``；``base_units`` = 持久
    Listing 归属由持久 Listing 成员与确定性计划派生绑定校验；账号 =
    ``Submission.channel_account_key``；``base_units`` = 对应持久 Plan member 的
    ``required_base_units``（拒绝实时/漂移数量）；顺序 = Plan member 顺序（去重由
    Plan 快照 ``UNIQUE (plan_id, snapshot_seq, internal_sku)`` 保证，重复/缺失/多
    SKU/错 kind 都会与期望元组不等而漂移冲突）。
    """
    if submission.payload.payload_schema_version == "mercado.forbidden-delete.v1":
        if (submission.operation is not SubmissionOperation.UPDATE or submission.plan_id is None
                or submission.payload.payload_bytes != b'{"deleted":"true"}'):
            raise _invalid_state("forbidden_delete_submission_invalid")
        if submission.status not in (SubmissionStatus.SUCCEEDED,):
            return ()
        if not submission.attempts or submission.attempts[-1].kind not in (
            AttemptKind.SEND, AttemptKind.RECONCILE
        ):
            raise _invalid_state("forbidden_delete_success_requires_evidence")
        replacement_plan = _load_latest_plan_snapshot(conn, submission.plan_id)
        old_listing = _load_listing(conn, submission.channel_account_key, submission.listing_key)
        if replacement_plan is None or old_listing is None:
            raise _invalid_state("forbidden_delete_binding_invalid")
        original_plan = _load_latest_plan_snapshot(conn, old_listing.created_from_plan_id)
        if (replacement_plan.status not in (ListingPlanStatus.DRAFT, ListingPlanStatus.CONFIRMED)
                or replacement_plan.listing_mode.value != "one_listing_per_sku"
                or replacement_plan.channel is not old_listing.channel
                or replacement_plan.channel_account_key != old_listing.channel_account_key
                or replacement_plan.product_key != old_listing.product_key
                or original_plan is None):
            raise _invalid_state("forbidden_delete_binding_invalid")
        source_rows = conn.execute(
            _SUBMISSION_SELECT + " WHERE channel_account_key = ? AND listing_key = ?"
            " ORDER BY created_at, submission_id",
            (old_listing.channel_account_key, old_listing.listing_key),
        ).fetchall()
        sources = tuple(_decode_submission_row(conn, row) for row in source_rows)
        source_list = [item for item in sources if item.operation is SubmissionOperation.PUBLISH
                       and item.status is SubmissionStatus.SUCCEEDED
                       and item.plan_id == old_listing.created_from_plan_id]
        completed_descriptions = tuple(
            item for item in sources if item.submission_id != submission.submission_id
            and item not in source_list and is_description_payload(item.payload)
            and item.status is SubmissionStatus.SUCCEEDED and item.attempts
            and item.attempts[-1].outcome is AttemptOutcome.SUCCEEDED
        )
        if len(source_list) != 1 or len(sources) != 2 + len(completed_descriptions):
            raise _invalid_state("forbidden_delete_source_submission_invalid")
        for description in completed_descriptions:
            jobs = conn.execute(
                "SELECT status FROM channel_jobs WHERE submission_id = ?",
                (description.submission_id,),
            ).fetchall()
            if not jobs or any(str(row["status"]) != JobStatus.SUCCEEDED.value for row in jobs):
                raise _invalid_state("forbidden_delete_description_step_unsettled")
        source = source_list[0]
        source_jobs = conn.execute(
            "SELECT status FROM channel_jobs WHERE submission_id = ?",
            (source.submission_id,),
        ).fetchall()
        if (not source.attempts or source.attempts[-1].kind is not AttemptKind.SEND
                or source.attempts[-1].outcome is not AttemptOutcome.SUCCEEDED
                or not source_jobs
                or any(str(row["status"]) != JobStatus.SUCCEEDED.value for row in source_jobs)):
            raise _invalid_state("forbidden_delete_source_not_settled")
        member = old_listing.members[0] if len(old_listing.members) == 1 else None
        if member is None:
            raise _invalid_state("forbidden_delete_listing_not_per_sku")
        replacement_member = next((row for row in replacement_plan.members
                                   if row.internal_sku == member.internal_sku), None)
        original_member = next((row for row in original_plan.members
                                if row.internal_sku == member.internal_sku), None)
        if (replacement_member is None or original_member is None
                or replacement_member.required_base_units != original_member.required_base_units):
            raise _invalid_state("forbidden_delete_quantity_mismatch")
        if _direct_replacement(conn, original_plan, replacement_plan, member, source):
            return ()
        return (SkuOccupancyEffect(
            internal_sku=member.internal_sku,
            channel_account_key=old_listing.channel_account_key,
            base_units=original_member.required_base_units,
            kind=OccupancyEffectKind.RELEASE_CONFIRMED_DELETE,
        ),)
    if submission.operation is not SubmissionOperation.PUBLISH:
        return ()
    if submission.plan_id is None:
        raise _invalid_state("publish_submission_requires_plan")
    plan = _load_latest_plan_snapshot(conn, submission.plan_id)
    if plan is None:
        raise _not_found("plan_id", "plan_not_found")
    listing = _load_listing(
        conn, submission.channel_account_key, submission.listing_key
    )
    if listing is None:
        raise _not_found("listing_key", "listing_not_found")
    members = _members_for_submission_listing(plan, submission, listing)
    if members is None:
        raise _invalid_state("submission_listing_binding")
    if plan.inventory_policy.value == "channel_direct":
        return ()
    by_sku: dict[str, int] = {}
    for member in members:
        for internal_sku, quantity in member.required_inventory().items():
            by_sku[internal_sku] = by_sku.get(internal_sku, 0) + quantity
    status = submission.status
    attempts = submission.attempts
    if status is SubmissionStatus.SUCCEEDED:
        if not attempts:
            raise _invalid_state("succeeded_submission_requires_attempt")
        last_kind = attempts[-1].kind
        if last_kind is AttemptKind.SEND:
            kind = OccupancyEffectKind.CONFIRM
        elif last_kind is AttemptKind.RECONCILE:
            kind = OccupancyEffectKind.CONFIRM_UNKNOWN
        else:
            raise _invalid_state("unsupported_attempt_kind")
    elif status is SubmissionStatus.UNKNOWN:
        kind = OccupancyEffectKind.MARK_UNKNOWN
    elif status is SubmissionStatus.FAILED:
        prior_reservation = False
        for internal_sku in by_sku:
            change_id, _operation_id = _store_occupancy_change_id(
                submission.submission_id, internal_sku, submission.channel_account_key
            )
            if conn.execute(
                "SELECT 1 FROM occupancy_change_history WHERE change_id=? AND status='reserved' LIMIT 1",
                (change_id,),
            ).fetchone() is not None:
                prior_reservation = True
                break
        if not prior_reservation:
            return ()
        last_error = attempts[-1].error if attempts else None
        kind = (
            OccupancyEffectKind.RELEASE_NO_SIDE_EFFECT
            if last_error is not None and last_error.no_remote_side_effect
            else OccupancyEffectKind.MARK_UNKNOWN
        )
    else:
        return ()
    return tuple(
        SkuOccupancyEffect(
            internal_sku=internal_sku,
            channel_account_key=submission.channel_account_key,
            base_units=quantity,
            kind=kind,
        )
        for internal_sku, quantity in sorted(by_sku.items())
    )


def _store_job_claim_same_sku_blocked(
    conn: sqlite3.Connection, job_id: str, claimed_at: datetime
) -> bool:
    """同 SKU 串行：另一 RUNNING 且租约未过期的 Job 引用同一 SKU → 拒绝领取。"""
    skus = _job_submission_skus(conn, _load_job(conn, job_id).submission_id) \
        if _load_job(conn, job_id) is not None else []
    if not skus:
        return False
    placeholders = ", ".join("?" for _ in skus)
    blocker = conn.execute(
        "SELECT 1 FROM channel_jobs AS b"
        " JOIN submissions AS s ON s.submission_id = b.submission_id"
        " JOIN channel_listing_members AS m"
        "   ON m.channel_account_key = s.channel_account_key"
        "  AND m.listing_key = s.listing_key"
        f" WHERE b.status = 'running' AND b.job_id <> ?"
        f" AND b.lease_expires_at > ? AND m.internal_sku IN ({placeholders})"
        " LIMIT 1",
        (job_id, encode_datetime(claimed_at), *skus),
    ).fetchone()
    return blocker is not None


def _inventory_distribution_blocks_skus(
    conn: sqlite3.Connection, skus: Sequence[str]
) -> bool:
    """Channel publisher and inventory worker share a per-SKU pending lock."""
    wanted = set(skus)
    if not wanted:
        return False
    rows = conn.execute(
        "SELECT document_json FROM inventory_distributions "
        "WHERE status IN ('QUEUED','RUNNING','UNKNOWN')"
    ).fetchall()
    for row in rows:
        try:
            document = json.loads(row[0])
            for item in document.get("items", ()):
                if (item.get("internal_sku") in wanted and
                        item.get("status") in ("QUEUED", "RUNNING", "UNKNOWN")):
                    return True
        except (TypeError, ValueError):
            # Corrupt persisted work must fail closed against another writer.
            return True
    return False


class SQLiteChannelStore:
    """``ChannelStore`` Port（S6-04B services/worker 依赖）的 SQLite 实现。

    构造只接受 ``SQLiteDatabase``。语义逐条对应 ``ChannelStore`` docstring（读取
    确定性排序 / 身份唯一 / 单方法原子与幂等重放 / 期望状态乐观 CAS / Worker
    原子方法与占用批次的**同一事务**原子性）；普通读写复用本模块窄 Repository 与
    conn 级辅助，Worker 原子方法各自独占一个 BEGIN IMMEDIATE 事务，详见本段
    模块 docstring。
    """

    __slots__ = (
        "_database",
        "_accounts",
        "_prices",
        "_plans",
        "_listings",
        "_submissions",
        "_jobs",
        "_snapshots",
        "_allocations",
        "_binding_resolver",
        "_binding_clock",
    )

    def __init__(self, database: SQLiteDatabase, *, binding_resolver: object | None = None,
                 binding_clock: object | None = None) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        if binding_resolver is not None and not callable(getattr(binding_resolver, "resolve_member", None)):
            raise TypeError("binding_resolver must expose resolve_member")
        if binding_clock is not None and not callable(binding_clock):
            raise TypeError("binding_clock must be callable")
        self._database = database
        self._accounts = SQLiteChannelAccountRepository(database)
        self._prices = SQLiteChannelPriceRepository(database)
        self._plans = SQLiteListingPlanRepository(database)
        self._listings = SQLiteChannelListingRepository(database)
        self._submissions = SQLiteSubmissionRepository(database)
        self._jobs = SQLiteChannelJobRepository(database)
        self._snapshots = SQLiteObservedSnapshotRepository(database)
        self._allocations = SQLiteChannelAllocationRepository(database)
        self._binding_resolver = binding_resolver
        self._binding_clock = binding_clock or (lambda: datetime.now(timezone.utc))

    def _resolve_listing_binding(self, account: str, listing: str, member: str,
                                 *, as_of: datetime | None = None, _conn=None):
        resolver = self._binding_resolver
        if resolver is None:
            return None
        as_of = self._binding_clock() if as_of is None else as_of
        if not isinstance(as_of, datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
            raise _invalid_state("binding_clock_invalid")
        try:
            if _conn is not None and getattr(resolver, "_database", None) is self._database:
                resolve = getattr(resolver, "resolve_member_in_transaction", None)
                if callable(resolve):
                    return resolve(_conn, account, listing, member, as_of=as_of)
            return resolver.resolve_member(account, listing, member, as_of=as_of)
        except Exception:
            raise _invalid_state("listing_binding_unavailable") from None

    @property
    def listing_binding_resolver(self) -> object | None:
        """Read-only listing binding resolver shared by Application compositions."""
        return self._binding_resolver

    # ------------------------------------------------------------------ 账号/读

    def list_accounts(self) -> Sequence[ChannelAccount]:
        """全部渠道账号（channel 升序、同渠道 account_key 升序）。"""
        return self._accounts.list()

    def get_account(self, channel_account_key: str) -> ChannelAccount | None:
        return self._accounts.get(channel_account_key)

    # ------------------------------------------------------------------ Plan

    def get_plan(self, plan_id: str) -> ListingPlan | None:
        return self._plans.get(plan_id)

    def _read_command_replay(self, actor: str, operation: str, key: str,
                             fingerprint: str, expected: str) -> object | None:
        actor_key = _clean_key(actor, field="actor")
        idem_key = _clean_key(key, field="idempotency_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = _command_receipt(conn, actor_key, operation, idem_key, fingerprint)
            if row is None:
                return None
            if str(row["result_kind"]) != expected:
                raise _corrupt_record()
            return _load_command_receipt_result(conn, row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_plan_command_replay(self, actor: str, operation: str, key: str,
                                fingerprint: str) -> ListingPlan | None:
        if operation not in ("plan.create", "plan.update", "plan.clone"):
            raise _invalid_state("invalid_command_operation")
        result = self._read_command_replay(actor, operation, key, fingerprint, "plan")
        if result is not None and not isinstance(result, ListingPlan):
            raise _corrupt_record()
        return result

    def get_price_command_replay(self, actor: str, operation: str, key: str,
                                fingerprint: str) -> ChannelPriceRecord | None:
        if operation != "price.set":
            raise _invalid_state("invalid_command_operation")
        result = self._read_command_replay(actor, operation, key, fingerprint, "price")
        if result is not None and not isinstance(result, ChannelPriceRecord):
            raise _corrupt_record()
        return result

    def create_plan_command(self, plan: ListingPlan, actor: str, operation: str,
                            key: str, fingerprint: str, *,
                            size_grid_guard: object | None = None) -> ListingPlan:
        if operation not in ("plan.create", "plan.clone"):
            raise _invalid_state("invalid_command_operation")
        actor_key = _clean_key(actor, field="actor")
        idem_key = _clean_key(key, field="idempotency_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                receipt = _command_receipt(conn, actor_key, operation, idem_key, fingerprint)
                if receipt is not None:
                    result = _load_command_receipt_result(conn, receipt)
                    if not isinstance(result, ListingPlan):
                        raise _corrupt_record()
                    return result
                existing = _load_latest_plan_snapshot(conn, plan.plan_id)
                if existing is not None:
                    if existing == plan:
                        sequence = conn.execute(
                            "SELECT MAX(snapshot_seq) FROM listing_plan_snapshots"
                            " WHERE plan_id = ?", (plan.plan_id,),
                        ).fetchone()
                        _insert_command_receipt(
                            conn, actor=actor_key, operation=operation, key=idem_key,
                            fingerprint=fingerprint, result_kind="plan",
                            result_id=plan.plan_id, result_aux="-", result_seq=int(sequence[0]),
                        )
                        return existing
                    raise _conflict("plan_id_already_exists")
                if size_grid_guard is not None:
                    if not callable(size_grid_guard):
                        raise TypeError("size_grid_guard must be callable")
                    size_grid_guard(conn)
                self._plans._insert_plan(conn, plan)
                identity = conn.execute(
                    "SELECT MAX(snapshot_seq) FROM listing_plan_snapshots WHERE plan_id = ?",
                    (plan.plan_id,),
                ).fetchone()
                seq = int(identity[0])
                loaded = _load_latest_plan_snapshot(conn, plan.plan_id)
                if loaded is None:
                    raise _corrupt_record()
                _insert_command_receipt(
                    conn, actor=actor_key, operation=operation, key=idem_key,
                    fingerprint=fingerprint, result_kind="plan", result_id=plan.plan_id,
                    result_aux="-", result_seq=seq,
                )
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def update_plan_command(self, previous: ListingPlan, current: ListingPlan,
                            actor: str, operation: str, key: str,
                            fingerprint: str, *,
                            size_grid_guard: object | None = None) -> ListingPlan:
        if operation != "plan.update":
            raise _invalid_state("invalid_command_operation")
        actor_key = _clean_key(actor, field="actor")
        idem_key = _clean_key(key, field="idempotency_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                receipt = _command_receipt(conn, actor_key, operation, idem_key, fingerprint)
                if receipt is not None:
                    result = _load_command_receipt_result(conn, receipt)
                    if not isinstance(result, ListingPlan):
                        raise _corrupt_record()
                    return result
                stored = _load_latest_plan_snapshot(conn, current.plan_id)
                if stored is None:
                    raise _not_found("plan_id", "plan_not_found")
                if stored != previous:
                    raise _conflict("plan_state_conflict")
                if stored.status is not ListingPlanStatus.DRAFT:
                    raise _invalid_state("plan_not_draft")
                self._plans._assert_plan_mutation_allowed(stored, current)
                if size_grid_guard is not None:
                    if not callable(size_grid_guard):
                        raise TypeError("size_grid_guard must be callable")
                    size_grid_guard(conn)
                row = conn.execute(
                    "SELECT MAX(snapshot_seq) FROM listing_plan_snapshots WHERE plan_id = ?",
                    (current.plan_id,),
                ).fetchone()
                seq = int(row[0]) + 1
                self._plans._insert_snapshot(conn, current, snapshot_seq=seq)
                loaded = _load_latest_plan_snapshot(conn, current.plan_id)
                if loaded is None:
                    raise _corrupt_record()
                _insert_command_receipt(
                    conn, actor=actor_key, operation=operation, key=idem_key,
                    fingerprint=fingerprint, result_kind="plan", result_id=current.plan_id,
                    result_aux="-", result_seq=seq,
                )
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def append_price_command(self, record: ChannelPriceRecord, actor: str,
                             operation: str, key: str,
                             fingerprint: str) -> ChannelPriceRecord:
        if operation != "price.set":
            raise _invalid_state("invalid_command_operation")
        actor_key = _clean_key(actor, field="actor")
        idem_key = _clean_key(key, field="idempotency_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                receipt = _command_receipt(conn, actor_key, operation, idem_key, fingerprint)
                if receipt is not None:
                    result = _load_command_receipt_result(conn, receipt)
                    if not isinstance(result, ChannelPriceRecord):
                        raise _corrupt_record()
                    return result
                _require_account(conn, record.channel_account_key)
                _require_assigned(conn, record.internal_sku)
                if _account_channel(conn, record.channel_account_key) != record.channel:
                    raise _invalid_state("price_channel_mismatch")
                tail = conn.execute(
                    _PRICE_SELECT + " WHERE channel_account_key = ? AND internal_sku = ?"
                    " AND packaging_id IS ?"
                    " ORDER BY price_record_seq DESC LIMIT 1",
                    (record.channel_account_key, record.internal_sku, record.packaging_id),
                ).fetchone()
                all_tail = conn.execute(
                    "SELECT MAX(price_record_seq) FROM channel_price_records"
                    " WHERE channel_account_key = ? AND internal_sku = ?",
                    (record.channel_account_key, record.internal_sku),
                ).fetchone()
                seq = (int(all_tail[0]) if all_tail and all_tail[0] is not None else 0) + 1
                if tail is not None and record.occurred_at < _decode_price_row(tail).occurred_at:
                    raise _invalid_state("price_history_regression")
                conn.execute(
                    "INSERT INTO channel_price_records"
                    " (channel_account_key, channel, internal_sku, price_record_seq,"
                    " amount, currency, set_by, occurred_at, note, packaging_id)"
                    " VALUES (?, ?, ?, ?, ?, 'CLP', ?, ?, ?, ?)",
                    (record.channel_account_key, record.channel.value, record.internal_sku,
                     seq, record.amount, record.set_by, encode_datetime(record.occurred_at),
                     record.note, record.packaging_id),
                )
                persisted = conn.execute(
                    _PRICE_SELECT + " WHERE channel_account_key = ? AND internal_sku = ?"
                    " AND price_record_seq = ?",
                    (record.channel_account_key, record.internal_sku, seq),
                ).fetchone()
                if persisted is None:
                    raise _corrupt_record()
                loaded = _decode_price_row(persisted)
                _insert_command_receipt(
                    conn, actor=actor_key, operation=operation, key=idem_key,
                    fingerprint=fingerprint, result_kind="price", result_id=record.internal_sku,
                    result_aux=record.channel_account_key, result_seq=seq,
                )
                return loaded
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_plans_for_account(self, channel_account_key: str) -> Sequence[ListingPlan]:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _PLAN_IDENTITY_SELECT
                + " WHERE channel_account_key = ? ORDER BY created_at, plan_id",
                (account_key,),
            ).fetchall()
            result: list[ListingPlan] = []
            for row in rows:
                plan = _load_latest_plan_snapshot(conn, str(row["plan_id"]))
                if plan is None:
                    raise _corrupt_record()
                result.append(plan)
            return tuple(result)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------------ Listing

    def get_listing(
        self, channel_account_key: str, listing_key: str
    ) -> ChannelListing | None:
        return self._listings.get(channel_account_key, listing_key)

    def is_closed_listing_release_proven(self, channel_account_key: object, listing_key: object) -> bool:
        account = _clean_key(channel_account_key, field="channel_account_key")
        key = _clean_key(listing_key, field="listing_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                listing = _load_listing(conn, account, key)
                return bool(listing is not None and listing.lifecycle_status is ListingLifecycleStatus.STOPPED
                            and _closed_listing_release_is_proven_locked(conn, key))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def inspect_closed_listing_release(self, channel_account_key: object, listing_key: object,
                                       remote_item_ids: Sequence[str] = ()) -> dict[str, object]:
        """Return a stable local proof snapshot for a strict closed-listing release."""
        account = _clean_key(channel_account_key, field="channel_account_key")
        key = _clean_key(listing_key, field="listing_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                return _closed_listing_release_state_locked(conn, account, key, remote_item_ids)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_closed_listing_release_receipt(self, event_id: object, request_fingerprint: object) -> dict[str, object] | None:
        event = _clean_key(event_id, field="event_id")
        fingerprint = _clean_key(request_fingerprint, field="request_fingerprint")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = conn.execute("SELECT action,object_id,change_summary,result FROM audit_events WHERE event_id=?", (event,)).fetchone()
                if row is None:
                    return None
                try:
                    summary = json.loads(row["change_summary"] or "{}")
                except (ValueError, TypeError):
                    raise _conflict("closed_listing_release_receipt_corrupt") from None
                if (row["action"] != "channel.closed_listing.release.confirm" or row["result"] != "success"
                        or not isinstance(summary, dict) or summary.get("request_fingerprint") != fingerprint):
                    raise _conflict("closed_listing_release_idempotency_drift")
                return {"listing_key": row["object_id"], "released_units": summary.get("released_units"),
                        "status": "released", "replayed": True}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def confirm_closed_listing_release(
        self, *, context: object, channel_account_key: object, listing_key: object,
        expected_fingerprint: str, release_units: int, remote_item_ids: Sequence[str], event_id: str, audit_event: AuditEvent,
        write_gate: object,
    ) -> dict[str, object]:
        """CAS and release confirmed allocation atomically, preserving on-hand inventory."""
        account = _clean_key(channel_account_key, field="channel_account_key")
        key = _clean_key(listing_key, field="listing_key")
        if (not isinstance(expected_fingerprint, str) or not expected_fingerprint
                or type(release_units) is not int or release_units <= 0
                or not isinstance(audit_event, AuditEvent)
                or not callable(getattr(write_gate, "require_write_allowed_in_transaction", None))):
            raise _invalid_state("closed_listing_release_request_invalid")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                prior = conn.execute("SELECT action,object_id,change_summary FROM audit_events WHERE event_id=?", (event_id,)).fetchone()
                if prior is not None:
                    try:
                        prior_summary = json.loads(prior["change_summary"] or "{}")
                    except (ValueError, TypeError):
                        raise _conflict("closed_listing_release_receipt_corrupt") from None
                    if (prior["action"] != "channel.closed_listing.release.confirm"
                            or prior["object_id"] != key or prior_summary != audit_event.change_summary):
                        raise _conflict("closed_listing_release_idempotency_drift")
                    return {"listing_key": key, "released_units": release_units, "status": "released", "replayed": True}
                write_gate.require_write_allowed_in_transaction(context, "channel.closed_listing.release", conn)
                state = _closed_listing_release_state_locked(conn, account, key, remote_item_ids)
                if state["fingerprint"] != expected_fingerprint or state["release_units"] != release_units:
                    raise _conflict("closed_listing_release_snapshot_stale")
                listing = state["listing"]
                if not isinstance(listing, ChannelListing):
                    raise _invalid_state("closed_listing_release_listing_invalid")
                stopped = dataclasses.replace(listing, lifecycle_status=ListingLifecycleStatus.STOPPED)
                _update_listing_row(conn, listing, stopped)
                sku = str(state["internal_sku"])
                base = _read_allocation_row(conn, sku, account)
                if base is None:
                    raise _conflict("closed_listing_release_allocation_missing")
                validate_release_quantity(base, release_units)
                change_id = "closed-release-" + hashlib.sha256(event_id.encode()).hexdigest()
                change, resulting = _store_occupancy_result_locked(
                    conn, change_id=change_id, operation_id=change_id,
                    internal_sku=sku, channel_account_key=account,
                    delta=-release_units, kind=OccupancyEffectKind.CONFIRM,
                )
                self._allocations._commit_change_locked(conn, change, resulting)
                source = _load_submission(conn, str(state["source_submission_id"]))
                if source is None:
                    raise _conflict("closed_listing_release_source_missing")
                from commerce_ops.infrastructure.sqlite.packaging_occupancy import (
                    apply_packaging_occupancy_effect_locked,
                    get_packaging_link_occupancy_locked,
                )
                link_member = next((row for row in listing.members if row.internal_sku == sku), None)
                plan_identity = conn.execute(_PLAN_IDENTITY_SELECT + " WHERE plan_id=?", (listing.created_from_plan_id,)).fetchone()
                confirmed_snapshots = conn.execute(
                    _PLAN_SNAPSHOT_SELECT + " WHERE plan_id=? AND status='confirmed' ORDER BY snapshot_seq",
                    (listing.created_from_plan_id,),
                ).fetchall()
                link_exposure = (get_packaging_link_occupancy_locked(
                    conn, account_key=account, listing_key=key, member_key=link_member.member_key,
                ) if link_member is not None else None)
                if (link_member is None or plan_identity is None or len(confirmed_snapshots) != 1
                        or link_exposure != (release_units, 0)):
                    raise _conflict("closed_listing_release_link_occupancy_changed")
                digest = hashlib.sha256(event_id.encode("utf-8")).hexdigest()
                apply_packaging_occupancy_effect_locked(
                    conn, effect_id=f"link-occ-closed-release-{digest}",
                    account_key=account, listing_key=key, member_key=link_member.member_key,
                    internal_sku=sku, packaging_id=str(state["packaging_id"]) if state["packaging_id"] is not None else None,
                    plan_id=listing.created_from_plan_id,
                    snapshot_seq=_int_column(confirmed_snapshots[0], "snapshot_seq"),
                    units_per_sale=1, effect_kind="RELEASE_CONFIRMED", base_units=release_units,
                    occurred_at=audit_event.occurred_at,
                )
                _append_audit_event_locked(self._database, conn, audit_event)
                return {"listing_key": key, "released_units": release_units, "status": "released", "replayed": False}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_confirmed_bundle_mapping(
        self, channel_account_key: str, external_listing_id: str,
        external_variant_id: str | None,
    ) -> Mapping[str, object] | None:
        """Resolve a confirmed immutable bundle mapping by remote listing identity."""
        return self._listings.get_confirmed_bundle_mapping(
            channel_account_key, external_listing_id, external_variant_id,
            binding_resolver=self._binding_resolver,
            as_of=self._binding_clock() if self._binding_resolver is not None else None,
        )

    def get_confirmed_member_packaging(self, channel_account_key: str, listing_key: str,
                                       member_key: str, *, as_of: datetime | None = None):
        return self._get_confirmed_member_packaging(channel_account_key, listing_key, member_key, as_of=as_of)

    def get_confirmed_member_packaging_many(self, channel_account_key: str, members):
        from commerce_ops.application.contracts.errors import CommerceOpsError
        conn = self._database.connect()
        try:
            _require_schema(conn)
            conn.execute("BEGIN")
            cache, result = {}, {}
            as_of = self._binding_clock()
            members = tuple(members)
            ids = list(dict.fromkeys(key for key, _ in members if isinstance(key, str)))
            if len(ids) > 1:
                for start in range(0, len(ids), 250):
                    page = ids[start:start + 250]
                    rows = conn.execute(
                        _LISTING_SELECT + " WHERE channel_account_key = ? AND listing_key IN ("
                        + ",".join("?" for _ in page) + ")", (channel_account_key, *page)
                    ).fetchall()
                    for row, grouped in _listing_batches(conn, channel_account_key, rows):
                        try:
                            cache[("listing", row["listing_key"])] = _decode_listing_row(conn, row, grouped)
                        except CommerceOpsError:
                            # Retain the individual read's fail-closed handling.
                            continue
            for listing_key, member_key in members:
                try:
                    result[(listing_key, member_key)] = self._get_confirmed_member_packaging(
                        channel_account_key, listing_key, member_key, as_of=as_of, _conn=conn, _cache=cache)
                except CommerceOpsError:
                    # Same fail-closed display semantics as the per-member catalog.
                    result[(listing_key, member_key)] = None
            return result
        finally:
            conn.close()

    def _get_confirmed_member_packaging(
        self, channel_account_key: str, listing_key: str, member_key: str,
        *, as_of: datetime | None = None, _conn=None, _cache=None,
    ) -> Mapping[str, object] | None:
        """Resolve a member's immutable confirmed plan facts; never infer from current package state."""
        account = _clean_key(channel_account_key, field="channel_account_key")
        listing_id = _clean_key(listing_key, field="listing_key")
        member_id = _clean_key(member_key, field="member_key")
        conn = _conn if _conn is not None else self._database.connect()
        try:
            if _conn is None:
                _require_schema(conn)
            # This cache belongs to one account, one read transaction only.
            listing_key_cache = ("listing", listing_id)
            listing = _cache.get(listing_key_cache) if _cache is not None else None
            if listing is None:
                listing = _load_listing(conn, account, listing_id)
                if listing is not None and _cache is not None:
                    _cache[listing_key_cache] = listing
            if listing is None:
                return None
            members = [row for row in listing.members if row.member_key == member_id]
            if len(members) != 1:
                return None
            cache_key = ("confirmed", listing.created_from_plan_id)
            cached = _cache.get(cache_key) if _cache is not None else None
            if cached is None:
                identity = conn.execute(
                    _PLAN_IDENTITY_SELECT + " WHERE plan_id = ?",
                    (listing.created_from_plan_id,),
                ).fetchone()
                if identity is None:
                    raise _corrupt_record()
                snapshots = conn.execute(
                    _PLAN_SNAPSHOT_SELECT
                    + " WHERE plan_id = ? AND status = 'confirmed' ORDER BY snapshot_seq",
                    (listing.created_from_plan_id,),
                ).fetchall()
                if len(snapshots) != 1:
                    raise _invalid_state("confirmed_plan_snapshot_ambiguous")
                confirmed = _decode_plan_snapshot(conn, identity, snapshots[0])
                snapshot_seq = _int_column(snapshots[0], "snapshot_seq")
                if _cache is not None:
                    _cache[cache_key] = (confirmed, snapshot_seq)
            else:
                confirmed, snapshot_seq = cached
            plan_members = [row for row in confirmed.members if row.internal_sku == members[0].internal_sku]
            if len(plan_members) != 1 or confirmed.channel_account_key != account:
                raise _invalid_state("confirmed_member_identity_mismatch")
            member = plan_members[0]
            if member.effective_seller_sku != members[0].effective_seller_sku:
                raise _invalid_state("confirmed_member_identity_mismatch")
            source = {
                "product_key": listing.product_key,
                "variant_key": members[0].variant_key,
                "internal_sku": member.internal_sku,
                "packaging_id": confirmed.packaging_id,
                "packaging_version": confirmed.packaging_version,
                "plan_id": confirmed.plan_id,
                "snapshot_seq": snapshot_seq,
                "units_per_sale": member.units_per_sale,
            }
            binding = self._resolve_listing_binding(account, listing_id, member_id, as_of=as_of, _conn=_conn)
            if binding is None:
                return source
            if (getattr(binding, "channel_account_key", None) != account
                    or getattr(binding, "listing_key", None) != listing_id
                    or getattr(binding, "member_key", None) != member_id
                    or getattr(binding, "source_product_key", None) != listing.product_key
                    or getattr(binding, "source_internal_sku", None) != member.internal_sku
                    or getattr(binding, "source_variant_key", None) != members[0].variant_key
                    or getattr(binding, "source_plan_id", None) != confirmed.plan_id
                    or getattr(binding, "source_snapshot_seq", None) != source["snapshot_seq"]
                    or getattr(binding, "source_units_per_sale", None) != member.units_per_sale):
                raise _invalid_state("listing_binding_source_mismatch")
            effective_at = getattr(binding, "effective_at", None)
            target_units = getattr(binding, "target_units_per_sale", None)
            target_package_version = getattr(binding, "target_packaging_version", None)
            target_package = getattr(binding, "target_packaging_id", None)
            target_sku = getattr(binding, "target_internal_sku", None)
            target_variant = getattr(binding, "target_variant_key", None)
            binding_id = getattr(binding, "binding_version_id", None)
            target_kind = getattr(binding, "target_kind", "uniform")
            components = getattr(binding, "components", ())
            batch_binding = hasattr(binding, "target_kind")
            target_identity_valid = (
                target_kind == "fixed_bundle" and target_sku is None and target_variant is None
                and bool(components)
            ) or (
                target_kind in {"single", "uniform"}
                and isinstance(target_sku, str) and bool(target_sku)
                and isinstance(target_variant, str) and bool(target_variant)
            )
            if (not isinstance(effective_at, datetime) or effective_at.tzinfo is None
                    or effective_at.utcoffset() is None
                    or isinstance(target_units, bool) or not isinstance(target_units, int) or target_units < 1
                    or (target_kind != "single" and
                        (isinstance(target_package_version, bool) or not isinstance(target_package_version, int)
                         or target_package_version < 1))
                    or (target_package is not None and not isinstance(target_package, str))
                    or not target_identity_valid
                    or not isinstance(binding_id, str) or not binding_id):
                raise _invalid_state("listing_binding_invalid")
            return {
                **source,
                "product_key": binding.target_product_key,
                "variant_key": target_variant,
                "origin_product_key": listing.product_key,
                "origin_variant_key": members[0].variant_key,
                "internal_sku": target_sku,
                "packaging_id": target_package,
                "packaging_version": target_package_version,
                "units_per_sale": target_units,
                "binding_version_id": (None if batch_binding else binding_id),
                "binding_effective_at": (None if batch_binding else encode_datetime(effective_at)),
                "batch_binding_version_id": (binding_id if batch_binding else None),
                "batch_binding_effective_at": (encode_datetime(effective_at) if batch_binding else None),
                "target_kind": target_kind,
                "components": tuple(components),
            }
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            if _conn is None:
                conn.close()

    def get_link_occupancy(
        self, channel_account_key: str, listing_key: str, member_key: str,
    ) -> Mapping[str, object] | None:
        """Read per-link base-unit detail; None means unattributed/unknown, never zero."""
        account = _clean_key(channel_account_key, field="channel_account_key")
        listing_id = _clean_key(listing_key, field="listing_key")
        member_id = _clean_key(member_key, field="member_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            binding_as_of = (
                self._binding_clock() if self._binding_resolver is not None else None
            )
            binding = self._resolve_listing_binding(
                account, listing_id, member_id, as_of=binding_as_of,
            )
            if binding is not None:
                # The binding helper combines the exact cutover baseline with
                # append-only effects for this binding version. Do not fall back
                # to the legacy occupancy row when a binding exists: that would
                # attribute the source product's hold to the wrong SKU.
                from commerce_ops.infrastructure.sqlite.existing_listing_binding import (
                    get_effective_link_occupancy,
                )

                if getattr(binding, "target_kind", None) == "fixed_bundle":
                    raise _invalid_state("fixed_bundle_component_occupancy_required")
                target_sku = getattr(binding, "target_internal_sku", None)

                effective = get_effective_link_occupancy(
                    conn, account, listing_id, member_id,
                    as_of=binding_as_of, internal_sku=target_sku if hasattr(binding, "target_kind") else None,
                )
                if effective is None:
                    raise _invalid_state("listing_binding_occupancy_missing")
                binding_id = getattr(binding, "binding_version_id", None)
                effective_at = getattr(binding, "effective_at", None)
                if (effective.get("binding_version_id") != binding_id
                        or not isinstance(binding_id, str) or not binding_id
                        or not isinstance(effective_at, datetime)
                        or effective_at.tzinfo is None or effective_at.utcoffset() is None):
                    raise _invalid_state("listing_binding_occupancy_mismatch")
                target_package = getattr(binding, "target_packaging_id", None)
                target_units = getattr(binding, "target_units_per_sale", None)
                confirmed_units = effective.get("confirmed_base_units")
                unknown_units = effective.get("unknown_base_units")
                if (effective.get("internal_sku") != target_sku
                        or (effective.get("target_kind") == "fixed_bundle")
                        or (hasattr(binding, "target_kind")
                            and effective.get("quantity_per_sale") != target_units)
                        or (not hasattr(binding, "target_kind")
                            and (effective.get("packaging_id") != target_package
                                 or effective.get("units_per_sale") != target_units))
                        or effective.get("plan_id") != getattr(binding, "source_plan_id", None)
                        or effective.get("snapshot_seq") != getattr(binding, "source_snapshot_seq", None)
                        or isinstance(confirmed_units, bool)
                        or not isinstance(confirmed_units, int) or confirmed_units < 0
                        or isinstance(unknown_units, bool)
                        or not isinstance(unknown_units, int) or unknown_units < 0):
                    raise _invalid_state("listing_binding_occupancy_mismatch")
                # Resolve source identity from the immutable confirmed plan. This
                # also checks that the binding still matches the exact source
                # listing/member facts before exposing its occupancy projection.
                packaging = self.get_confirmed_member_packaging(
                    account, listing_id, member_id, as_of=binding_as_of,
                )
                packaging_binding_id = (packaging.get("batch_binding_version_id")
                                        if packaging is not None and hasattr(binding, "target_kind")
                                        else packaging.get("binding_version_id") if packaging is not None else None)
                if packaging is None or packaging_binding_id != binding_id:
                    raise _invalid_state("listing_binding_occupancy_mismatch")
                return {
                    **effective,
                    "origin_product_key": packaging["origin_product_key"],
                    "origin_variant_key": packaging["origin_variant_key"],
                    "binding_effective_at": encode_datetime(effective_at),
                }
            row = conn.execute(
                "SELECT internal_sku, packaging_id, plan_id, snapshot_seq, units_per_sale,"
                " confirmed_base_units, unknown_base_units FROM channel_link_occupancy"
                " WHERE channel_account_key = ? AND listing_key = ? AND member_key = ?",
                (account, listing_id, member_id),
            ).fetchone()
            if row is None:
                return None
            return {
                "internal_sku": str(row["internal_sku"]),
                "packaging_id": _optional_token(row, "packaging_id"),
                "plan_id": str(row["plan_id"]),
                "snapshot_seq": _int_column(row, "snapshot_seq"),
                "units_per_sale": _int_column(row, "units_per_sale"),
                "confirmed_base_units": _int_column(row, "confirmed_base_units"),
                "unknown_base_units": _int_column(row, "unknown_base_units"),
            }
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_fixed_bundle_link_occupancy(
        self, channel_account_key: str, listing_key: str, member_key: str,
        internal_sku: str,
    ) -> Mapping[str, object] | None:
        """Read one exact fixed-bundle component attribution; never infer missing rows."""
        account = _clean_key(channel_account_key, field="channel_account_key")
        listing_id = _clean_key(listing_key, field="listing_key")
        member_id = _clean_key(member_key, field="member_key")
        sku = _clean_key(internal_sku, field="internal_sku")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            binding_as_of = self._binding_clock() if self._binding_resolver is not None else None
            binding = self._resolve_listing_binding(account, listing_id, member_id, as_of=binding_as_of)
            if binding is not None and getattr(binding, "target_kind", None) == "fixed_bundle":
                component_quantity = dict(getattr(binding, "components", ())).get(sku)
                if component_quantity is None:
                    return None
                from commerce_ops.infrastructure.sqlite.existing_listing_binding import get_effective_link_occupancy
                effective = get_effective_link_occupancy(
                    conn, account, listing_id, member_id, as_of=binding_as_of, internal_sku=sku,
                )
                if effective is None or effective.get("binding_version_id") != getattr(binding, "binding_version_id", None):
                    raise _invalid_state("listing_binding_occupancy_missing")
                return {
                    "channel_account_key": account, "listing_key": listing_id,
                    "member_key": member_id, "internal_sku": sku,
                    "sale_identity": f"fixed_bundle:{binding.target_packaging_id}:{binding.target_packaging_version}",
                    "plan_id": binding.source_plan_id,
                    "snapshot_seq": binding.source_snapshot_seq,
                    "component_quantity": component_quantity,
                    "base_units": effective["confirmed_base_units"],
                    "state": "unknown" if effective["unknown_base_units"] else "confirmed",
                    "binding_version_id": binding.binding_version_id,
                    "unknown_base_units": effective["unknown_base_units"],
                }
            row = conn.execute(
                "SELECT sale_identity,plan_id,snapshot_seq,component_quantity,base_units,state "
                "FROM fixed_bundle_channel_occupancy WHERE channel_account_key=? AND listing_key=? "
                "AND member_key=? AND internal_sku=?",
                (account, listing_id, member_id, sku),
            ).fetchone()
            if row is None:
                return None
            state = _canonical_text(row, "state")
            base_units = _int_column(row, "base_units")
            return {
                "channel_account_key": account,
                "listing_key": listing_id,
                "member_key": member_id,
                "internal_sku": sku,
                "sale_identity": _canonical_text(row, "sale_identity"),
                "plan_id": _canonical_text(row, "plan_id"),
                "snapshot_seq": _int_column(row, "snapshot_seq"),
                "component_quantity": _int_column(row, "component_quantity"),
                "confirmed_base_units": base_units if state == "confirmed" else 0,
                "unknown_base_units": base_units if state in ("reserved", "unknown") else 0,
            }
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_listings_for_account(
        self, channel_account_key: str
    ) -> Sequence[ChannelListing]:
        return self._listings.list_by_account(channel_account_key)

    def list_listings_for_account_product(self, channel_account_key: str, product_key: str) -> Sequence[ChannelListing]:
        return self._listings.list_by_account(channel_account_key, product_key=product_key)

    def list_external_listing_associations_for_product(self, product_key: str) -> Sequence[dict[str, Any]]:
        """Read association provenance separately; never decode it as ChannelListing."""
        from commerce_ops.infrastructure.sqlite.external_listing_association import SQLiteExternalListingAssociationRepository
        return SQLiteExternalListingAssociationRepository(self._database).list_for_product(product_key)

    def get_external_listing_association(self, channel_account_key: str,
                                        association_id: str) -> dict[str, Any] | None:
        from commerce_ops.infrastructure.sqlite.external_listing_association import SQLiteExternalListingAssociationRepository
        return SQLiteExternalListingAssociationRepository(self._database).get(
            channel_account_key=channel_account_key, association_id=association_id,
        )

    def list_listings_for_plan(self, plan_id: str) -> Sequence[ChannelListing]:
        cleaned = _clean_key(plan_id, field="plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _LISTING_SELECT
                + " WHERE created_from_plan_id = ?"
                + " ORDER BY created_at, listing_key",
                (cleaned,),
            ).fetchall()
            return tuple(_decode_listing_row(conn, row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _replacement_state_locked(
        self, conn: sqlite3.Connection, plan_id: str, listing_keys: tuple[str, ...]
    ) -> dict[str, object]:
        """Read and validate a complete replacement set under the caller's DB snapshot."""
        plan = _load_latest_plan_snapshot(conn, plan_id)
        if plan is None:
            raise _not_found("plan_id", "plan_not_found")
        if plan.status is not ListingPlanStatus.DRAFT or plan.listing_mode.value != "one_listing_per_sku":
            raise _conflict("replacement_plan_not_draft_per_sku")
        if len(listing_keys) != len(plan.members) or not listing_keys or len(listing_keys) > 10:
            raise _conflict("replacement_listing_set_mismatch")
        quantities: dict[str, int] = {}
        targets: list[tuple[str, str]] = []
        warnings: list[str] = []
        source_snapshots: dict[str, object] = {}
        for listing_key in listing_keys:
            old = _load_listing(conn, plan.channel_account_key, listing_key)
            if old is None:
                raise _not_found("listing_key", "listing_not_found")
            if (old.channel is not plan.channel or old.product_key != plan.product_key
                    or old.lifecycle_status is not ListingLifecycleStatus.ACTIVE
                    or old.listing_mode != "one_listing_per_sku" or len(old.members) != 1
                    or old.external_listing_id is None):
                raise _conflict("replacement_source_listing_mismatch")
            old_member = old.members[0]
            member = next((m for m in plan.members if m.internal_sku == old_member.internal_sku), None)
            if member is None or member.variant_key != old_member.variant_key:
                raise _conflict("replacement_sku_membership_mismatch")
            if old_member.internal_sku in quantities:
                raise _conflict("replacement_sku_duplicate")
            rows = conn.execute(
                _SUBMISSION_SELECT + " WHERE channel_account_key = ? AND listing_key = ?"
                " ORDER BY created_at, submission_id", (old.channel_account_key, old.listing_key)
            ).fetchall()
            submissions = tuple(_decode_submission_row(conn, row) for row in rows)
            published = [s for s in submissions if s.operation is SubmissionOperation.PUBLISH
                         and s.status is SubmissionStatus.SUCCEEDED and s.plan_id == old.created_from_plan_id]
            completed_descriptions = tuple(
                item for item in submissions if item not in published
                and is_description_payload(item.payload)
                and item.status is SubmissionStatus.SUCCEEDED and item.attempts
                and item.attempts[-1].outcome is AttemptOutcome.SUCCEEDED
            )
            if len(published) != 1 or len(submissions) != 1 + len(completed_descriptions):
                raise _conflict("replacement_submission_history_mismatch")
            for description in completed_descriptions:
                jobs = conn.execute(
                    "SELECT status FROM channel_jobs WHERE submission_id = ?",
                    (description.submission_id,),
                ).fetchall()
                if not jobs or any(str(row["status"]) != JobStatus.SUCCEEDED.value for row in jobs):
                    raise _conflict("replacement_description_step_unsettled")
            source = published[0]
            source_plan = _load_latest_plan_snapshot(conn, source.plan_id or "")
            if (source_plan is None or source_plan.product_key != plan.product_key
                    or source_plan.channel_account_key != plan.channel_account_key
                    or source_plan.listing_mode.value != "one_listing_per_sku"):
                raise _conflict("replacement_source_plan_mismatch")
            source_member = next((m for m in source_plan.members if m.internal_sku == old_member.internal_sku), None)
            if source_member is None or source_member.required_base_units != member.required_base_units:
                raise _conflict("replacement_quantity_mismatch")
            change_id, _ = _store_occupancy_change_id(source.submission_id, old_member.internal_sku,
                                                      old.channel_account_key)
            hist = conn.execute(
                "SELECT status, quantity_delta FROM occupancy_change_history WHERE change_id = ?"
                " ORDER BY rowid DESC LIMIT 1", (change_id,)
            ).fetchone()
            allocation = _read_allocation_row(conn, old_member.internal_sku, old.channel_account_key)
            writer = conn.execute(
                "SELECT writer_type, writer_id, writer_state FROM channel_allocations"
                " WHERE internal_sku = ? AND channel_account_key = ?",
                (old_member.internal_sku, old.channel_account_key),
            ).fetchone()
            source_jobs = conn.execute(
                "SELECT status FROM channel_jobs WHERE submission_id = ? ORDER BY created_at, job_id",
                (source.submission_id,),
            ).fetchall()
            direct = _direct_replacement(conn, source_plan, plan, old_member, source)
            if not direct and (hist is None or str(hist["status"]) != "succeeded"
                    or int(hist["quantity_delta"]) != member.required_base_units
                    or allocation is None or allocation.confirmed_quantity != member.required_base_units
                    or allocation.unknown_exposure_quantity != 0 or writer is None
                    or str(writer["writer_type"]) != "change" or str(writer["writer_id"]) != change_id
                    or str(writer["writer_state"]) != "succeeded"):
                raise _conflict("replacement_occupancy_source_mismatch")
            if (not source_jobs
                    or any(str(job["status"]) != JobStatus.SUCCEEDED.value for job in source_jobs)
                    or not source.attempts or source.attempts[-1].kind is not AttemptKind.SEND
                    or source.attempts[-1].outcome is not AttemptOutcome.SUCCEEDED):
                raise _conflict("replacement_occupancy_source_mismatch")
            source_snapshots[old_member.internal_sku] = {
                "submission_id": source.submission_id,
                "payload_sha256": source.payload.payload_sha256,
                "attempt": source.attempts[-1].to_public(),
                "jobs": [str(job["status"]) for job in source_jobs],
                "change_id": None if direct else change_id,
                "allocation": None if direct else {
                    "confirmed": allocation.confirmed_quantity,
                    "unknown": allocation.unknown_exposure_quantity,
                    "writer_type": str(writer["writer_type"]),
                    "writer_id": str(writer["writer_id"]),
                    "writer_state": str(writer["writer_state"]),
                    "change_status": str(hist["status"]),
                    "quantity_delta": int(hist["quantity_delta"]),
                },
            }
            siblings = conn.execute(
                _LISTING_SELECT + " WHERE channel_account_key = ? ORDER BY created_at, listing_key",
                (old.channel_account_key,),
            ).fetchall()
            for sibling_row in siblings:
                sibling = _decode_listing_row(conn, sibling_row)
                if (sibling.listing_key != old.listing_key
                        and sibling.lifecycle_status is not ListingLifecycleStatus.EXTERNAL_DELETED
                        and old_member.internal_sku in sibling.member_skus):
                    raise _conflict("replacement_has_other_active_listing")
            quantities[old_member.internal_sku] = member.required_base_units
            targets.append((old.channel_account_key, old.external_listing_id))
        if set(quantities) != {member.internal_sku for member in plan.members}:
            raise _conflict("replacement_listing_set_mismatch")
        return {"plan": plan.to_public(), "sku_quantities": quantities,
                "authorized_targets": targets, "source_snapshots": source_snapshots,
                "warnings": warnings}

    def preview_replacement_state(self, plan_id: str, listing_keys: tuple[str, ...]) -> Mapping[str, object]:
        cleaned_plan = _clean_key(plan_id, field="plan_id")
        keys = tuple(_clean_key(key, field="listing_key") for key in listing_keys)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_allocation_schema(conn)
            with self._database.transaction(conn):
                return self._replacement_state_locked(conn, cleaned_plan, keys)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def validate_replacement_delete_before_send(self, plan_id: str, listing_key: str) -> None:
        """Recheck one prepared delete against live source and allocation state before IO."""
        plan_id = _clean_key(plan_id, field="plan_id")
        listing_key = _clean_key(listing_key, field="listing_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_allocation_schema(conn)
            with self._database.transaction(conn):
                new_plan = _load_latest_plan_snapshot(conn, plan_id)
                # The account is found only through the immutable plan; never infer it
                # from listing_key or accept a caller-supplied account identity.
                if new_plan is None:
                    raise _not_found("plan_id", "plan_not_found")
                old = _load_listing(conn, new_plan.channel_account_key, listing_key)
                if (old is None or new_plan.status is not ListingPlanStatus.DRAFT
                        or new_plan.listing_mode.value != "one_listing_per_sku"
                        or old.lifecycle_status is not ListingLifecycleStatus.ACTIVE
                        or old.external_listing_id is None or len(old.members) != 1
                        or old.channel is not new_plan.channel
                        or old.channel_account_key != new_plan.channel_account_key
                        or old.product_key != new_plan.product_key):
                    raise _conflict("replacement_delete_binding_changed")
                old_member = old.members[0]
                replacement_member = next((m for m in new_plan.members
                                           if m.internal_sku == old_member.internal_sku), None)
                original_plan = _load_latest_plan_snapshot(conn, old.created_from_plan_id)
                if (replacement_member is None or original_plan is None
                        or original_plan.listing_mode.value != "one_listing_per_sku"):
                    raise _conflict("replacement_delete_binding_changed")
                source_member = next((m for m in original_plan.members
                                      if m.internal_sku == old_member.internal_sku), None)
                if (source_member is None
                        or source_member.required_base_units != replacement_member.required_base_units):
                    raise _conflict("replacement_delete_quantity_changed")
                rows = conn.execute(
                    _SUBMISSION_SELECT + " WHERE channel_account_key = ? AND listing_key = ?"
                    " ORDER BY created_at, submission_id", (old.channel_account_key, listing_key)
                ).fetchall()
                submissions = tuple(_decode_submission_row(conn, row) for row in rows)
                source = [s for s in submissions if s.operation is SubmissionOperation.PUBLISH
                          and s.status is SubmissionStatus.SUCCEEDED
                          and s.plan_id == old.created_from_plan_id]
                deletes = [s for s in submissions if s.payload.payload_schema_version == "mercado.forbidden-delete.v1"
                           and s.plan_id == plan_id and s.listing_key == listing_key]
                descriptions = [s for s in submissions if is_description_payload(s.payload)
                                and s.status is SubmissionStatus.SUCCEEDED and s.attempts
                                and s.attempts[-1].outcome is AttemptOutcome.SUCCEEDED]
                if len(source) != 1 or len(deletes) != 1 or len(submissions) != 2 + len(descriptions):
                    raise _conflict("replacement_delete_history_changed")
                source_submission = source[0]
                source_jobs = conn.execute(
                    "SELECT status FROM channel_jobs WHERE submission_id = ?",
                    (source_submission.submission_id,),
                ).fetchall()
                if (not source_submission.attempts
                        or source_submission.attempts[-1].kind is not AttemptKind.SEND
                        or source_submission.attempts[-1].outcome is not AttemptOutcome.SUCCEEDED
                        or not source_jobs
                        or any(str(row["status"]) != JobStatus.SUCCEEDED.value for row in source_jobs)):
                    raise _conflict("replacement_delete_source_unsettled")
                source_change_id, _ = _store_occupancy_change_id(
                    source_submission.submission_id, old_member.internal_sku, old.channel_account_key
                )
                allocation = _read_allocation_row(conn, old_member.internal_sku, old.channel_account_key)
                writer = conn.execute(
                    "SELECT writer_type, writer_id, writer_state FROM channel_allocations"
                    " WHERE internal_sku = ? AND channel_account_key = ?",
                    (old_member.internal_sku, old.channel_account_key),
                ).fetchone()
                direct = _direct_replacement(conn, original_plan, new_plan, old_member, source_submission)
                if not direct and (allocation is None
                        or allocation.confirmed_quantity != source_member.required_base_units
                        or allocation.unknown_exposure_quantity != 0 or writer is None
                        or str(writer["writer_type"]) != "change"
                        or str(writer["writer_id"]) != source_change_id
                        or str(writer["writer_state"]) != "succeeded"):
                    raise _conflict("replacement_delete_occupancy_changed")
                sibling_rows = conn.execute(
                    _LISTING_SELECT + " WHERE channel_account_key = ? ORDER BY created_at, listing_key",
                    (old.channel_account_key,),
                ).fetchall()
                if any(
                    item.listing_key != old.listing_key
                    and item.lifecycle_status is not ListingLifecycleStatus.EXTERNAL_DELETED
                    and old_member.internal_sku in item.member_skus
                    for item in (_decode_listing_row(conn, row) for row in sibling_rows)
                ):
                    raise _conflict("replacement_delete_other_listing_active")
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_replacement_replay(
        self, *, plan_id: str, listing_keys: tuple[str, ...], fingerprint: str,
        audit_event_id: str,
    ) -> Mapping[str, object] | None:
        """Return exact prepared jobs when the same fingerprint/audit identity is replayed."""
        cleaned_plan = _clean_key(plan_id, field="plan_id")
        keys = tuple(_clean_key(key, field="listing_key") for key in listing_keys)
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            return None
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                audit = conn.execute(
                    "SELECT 1 FROM audit_events WHERE event_id = ? LIMIT 1", (audit_event_id,)
                ).fetchone()
                if audit is None:
                    return None
                submissions: list[dict[str, str]] = []
                jobs: list[dict[str, str]] = []
                targets: list[tuple[str, str]] = []
                for key in keys:
                    digest = hashlib.sha256(
                        f"forbidden-replacement\n{cleaned_plan}\n{key}\n{fingerprint}".encode()
                    ).hexdigest()
                    submission_id = f"forbidden-delete-{digest}"
                    job_id = f"forbidden-delete-job-{digest}"
                    existing = _load_submission(conn, submission_id)
                    existing_job = _load_job(conn, job_id)
                    if (existing is None or existing_job is None or existing.plan_id != cleaned_plan
                            or existing.listing_key != key
                            or existing.payload.payload_schema_version != "mercado.forbidden-delete.v1"
                            or existing.payload.payload_bytes != b'{"deleted":"true"}'):
                        return None
                    old = _load_listing(conn, existing.channel_account_key, key)
                    if old is None or old.external_listing_id is None:
                        return None
                    submissions.append({"submission_id": submission_id, "listing_key": key,
                                        "status": existing.status.value})
                    jobs.append({"job_id": job_id, "job_type": existing_job.job_type,
                                 "status": existing_job.status.value})
                    targets.append((old.channel_account_key, old.external_listing_id))
                return {"plan_id": cleaned_plan, "submissions": submissions,
                        "jobs": jobs, "authorized_targets": targets}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def prepare_replacement(
        self, *, plan_id: str, listing_keys: tuple[str, ...], fingerprint: str,
        actor: str, reason: str, audit_event: AuditEvent,
    ) -> Mapping[str, object]:
        """Atomically create dedicated forbidden-delete UPDATE jobs and audit event."""
        from commerce_ops.application.channel.payload import freeze_payload

        cleaned_plan = _clean_key(plan_id, field="plan_id")
        actor_key = _clean_key(actor, field="actor")
        keys = tuple(_clean_key(key, field="listing_key") for key in listing_keys)
        if not isinstance(audit_event, AuditEvent):
            raise TypeError("audit_event must be an AuditEvent")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_allocation_schema(conn)
            with self._database.transaction(conn):
                state = self._replacement_state_locked(conn, cleaned_plan, keys)
                canonical = json.dumps({"plan_id": cleaned_plan, "previous_listing_keys": keys,
                                        "state": state}, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":"), default=str).encode("utf-8")
                actual = hashlib.sha256(canonical).hexdigest()
                if actual != fingerprint:
                    raise _conflict("content_drift")
                plan = _load_latest_plan_snapshot(conn, cleaned_plan)
                if plan is None:
                    raise _not_found("plan_id", "plan_not_found")
                submissions: list[dict[str, str]] = []
                jobs: list[dict[str, str]] = []
                created_any = False
                for key in keys:
                    old = _load_listing(conn, plan.channel_account_key, key)
                    if old is None:
                        raise _not_found("listing_key", "listing_not_found")
                    digest = hashlib.sha256(
                        f"forbidden-replacement\n{cleaned_plan}\n{key}\n{actual}".encode()
                    ).hexdigest()
                    submission_id = f"forbidden-delete-{digest}"
                    job_id = f"forbidden-delete-job-{digest}"
                    existing = _load_submission(conn, submission_id)
                    existing_job = _load_job(conn, job_id)
                    if existing is not None or existing_job is not None:
                        if (existing is None or existing_job is None or existing.listing_key != key
                                or existing.plan_id != cleaned_plan
                                or existing.payload.payload_schema_version != "mercado.forbidden-delete.v1"):
                            raise _conflict("replacement_identity_drift")
                        submissions.append({"submission_id": submission_id, "listing_key": key,
                                            "status": existing.status.value})
                        jobs.append({"job_id": job_id, "job_type": JOB_TYPE_UPDATE,
                                     "status": existing_job.status.value})
                        continue
                    now = audit_event.occurred_at
                    payload = freeze_payload({"deleted": "true"},
                                              payload_schema_version="mercado.forbidden-delete.v1",
                                              frozen_at=now)
                    submission = Submission(
                        submission_id=submission_id, channel=old.channel,
                        channel_account_key=old.channel_account_key,
                        operation=SubmissionOperation.UPDATE, listing_key=key,
                        payload=payload, created_by=actor_key, created_at=now,
                        status=SubmissionStatus.QUEUED, plan_id=cleaned_plan,
                        source_revision_id=plan.source_revision_id,
                        idempotency_key=f"replacement:{digest}", queued_at=now,
                    )
                    job = Job(job_id=job_id, job_type=JOB_TYPE_UPDATE,
                              submission_id=submission_id, created_by=actor_key,
                              created_at=now, status=JobStatus.PENDING)
                    _require_listing(conn, submission.channel_account_key, submission.listing_key)
                    _insert_submission_row(conn, submission)
                    _insert_job_row(conn, job)
                    created_any = True
                    submissions.append({"submission_id": submission_id, "listing_key": key,
                                        "status": submission.status.value})
                    jobs.append({"job_id": job_id, "job_type": job.job_type, "status": job.status.value})
                if created_any:
                    _append_audit_event_locked(self._database, conn, audit_event)
                return {"plan_id": cleaned_plan, "submissions": submissions, "jobs": jobs}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------------ Submission

    def get_submission(self, submission_id: str) -> Submission | None:
        return self._submissions.get(submission_id)

    def list_submissions_for_account(
        self, channel_account_key: str
    ) -> Sequence[Submission]:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _SUBMISSION_SELECT
                + " WHERE channel_account_key = ?"
                + " ORDER BY created_at, submission_id",
                (account_key,),
            ).fetchall()
            return tuple(_decode_submission_row(conn, row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_submissions_for_plan(self, plan_id: str) -> Sequence[Submission]:
        cleaned = _clean_key(plan_id, field="plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _SUBMISSION_SELECT
                + " WHERE plan_id = ? ORDER BY created_at, submission_id",
                (cleaned,),
            ).fetchall()
            return tuple(_decode_submission_row(conn, row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_submissions_for_listing(
        self, channel_account_key: str, listing_key: str
    ) -> Sequence[Submission]:
        return self._submissions.list_by_listing(channel_account_key, listing_key)

    # ------------------------------------------------------------------ Job

    def list_jobs_for_submission(self, submission_id: str) -> Sequence[Job]:
        cleaned = _clean_key(submission_id, field="submission_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _JOB_SELECT
                + " WHERE submission_id = ? ORDER BY created_at, job_id",
                (cleaned,),
            ).fetchall()
            return tuple(_decode_job_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def has_pending_job_for_sku(self, internal_sku: str) -> bool:
        """只读探测是否有会触及 SKU 的未决 publisher job。"""
        sku = _clean_key(internal_sku, field="internal_sku")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            return conn.execute(
                "SELECT 1 FROM channel_jobs j "
                "JOIN submissions s ON s.submission_id=j.submission_id "
                "JOIN channel_listing_members m ON m.channel_account_key=s.channel_account_key "
                "AND m.listing_key=s.listing_key "
                "WHERE m.internal_sku=? AND j.status IN ('pending','running','unknown') LIMIT 1",
                (sku,),
            ).fetchone() is not None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_jobs_for_account(self, channel_account_key: str) -> Sequence[Job]:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                "SELECT j.job_id, j.job_type, j.submission_id, j.created_by,"
                " j.created_at, j.status, j.updated_at, j.started_at,"
                " j.finished_at, j.note, j.lease_owner, j.lease_expires_at"
                " FROM channel_jobs AS j"
                " JOIN submissions AS s ON s.submission_id = j.submission_id"
                " WHERE s.channel_account_key = ?"
                " ORDER BY j.created_at, j.job_id",
                (account_key,),
            ).fetchall()
            return tuple(_decode_job_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_job(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def list_price_records(
        self, channel_account_key: str, internal_sku: str, packaging_id: str | None = None
    ) -> Sequence[ChannelPriceRecord]:
        return self._prices.list(channel_account_key, internal_sku, packaging_id=packaging_id)

    def list_prices_for_account(
        self, channel_account_key: str
    ) -> Sequence[ChannelPriceRecord]:
        """该账号的全部售价记录（occurred_at 升序、同刻 internal_sku 升序、同
        (账号, SKU) 按 price_record_seq 升序，稳定排序；追加式历史不改写）。"""
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _PRICE_SELECT
                + " WHERE channel_account_key = ?"
                + " ORDER BY occurred_at, internal_sku, price_record_seq",
                (account_key,),
            ).fetchall()
            return tuple(_decode_price_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def next_pending_job(self) -> Job | None:
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _JOB_SELECT
                + " WHERE status = 'pending' ORDER BY created_at, job_id LIMIT 1"
            ).fetchone()
            return _decode_job_row(row) if row is not None else None
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_pending_jobs(self) -> Sequence[Job]:
        """Return pending jobs in the same stable order used by the serial worker."""
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _JOB_SELECT
                + " WHERE status = 'pending' ORDER BY created_at, job_id"
            ).fetchall()
            return tuple(_decode_job_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_running_jobs(self) -> Sequence[Job]:
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _JOB_SELECT
                + " WHERE status = 'running' ORDER BY created_at, job_id"
            ).fetchall()
            return tuple(_decode_job_row(row) for row in rows)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------------ 简单实体写

    def save_account(self, account: ChannelAccount) -> None:
        """创建/更新账号（同 key 同内容幂等；身份漂移稳定冲突；受控字段可更新）。"""
        if not isinstance(account, ChannelAccount):
            raise TypeError("account must be a ChannelAccount")
        stored = self._accounts.get(account.channel_account_key)
        if stored is None:
            self._accounts.create(account)
            return
        if stored == account:
            return
        self._accounts.save(stored, account)

    def upsert_account_with_audit(
        self,
        previous: ChannelAccount | None,
        current: ChannelAccount,
        event: AuditEvent,
    ) -> tuple[ChannelAccount, bool]:
        """账号 upsert 与审计事件在**同一 SQLite 事务**内全有或全无提交。

        与 ``save_account`` 的受控 upsert 语义一致（同 key 同内容幂等、身份/渠道/
        创建时间不可改写），但把账号行写入与审计追加放进**同一个**
        ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）：审计追加失败（如重复
        ``event_id``）整体回滚，账号行零变化，杜绝「配置已改但审计/调用失败」的
        半状态。``previous`` 为调用方读取到的当前行（None = 期望不存在）并作乐观
        CAS 锚点（跨进程创建/更新竞争稳定 ``ConflictError``）；返回
        ``(持久化账号, created)``。无内容变化（stored == current）时不写库、
        不追加审计。

        只由账号写服务调用；不在已冻结 ``ChannelStore`` Port 内（增量兼容面）。
        """
        if not isinstance(current, ChannelAccount):
            raise TypeError("current must be a ChannelAccount")
        if previous is not None and not isinstance(previous, ChannelAccount):
            raise TypeError("previous must be a ChannelAccount or None")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                row = conn.execute(
                    _ACCOUNT_SELECT + " WHERE channel_account_key = ?",
                    (current.channel_account_key,),
                ).fetchone()
                stored = _decode_account_row(row) if row is not None else None
                if stored != previous:
                    raise _conflict("account_state_conflict")
                if stored is None:
                    _insert_account_row(conn, current)
                    created = True
                elif stored == current:
                    # 幂等 no-op：不写库、不追加审计（重复无变化不落事件）。
                    return stored, False
                else:
                    _assert_account_change_allowed(previous, current)
                    _update_account_row(conn, current)
                    created = False
                persisted_row = conn.execute(
                    _ACCOUNT_SELECT + " WHERE channel_account_key = ?",
                    (current.channel_account_key,),
                ).fetchone()
                if persisted_row is None:
                    raise _corrupt_record()
                persisted = _decode_account_row(persisted_row)
                _append_audit_event_locked(self._database, conn, event)
                return persisted, created
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_plan(
        self, plan: ListingPlan, *, expected_status: ListingPlanStatus | None = None,
        size_grid_guard: object | None = None,
    ) -> None:
        """创建/更新 Plan（新计划必须 DRAFT 首快照；存量行按期望状态乐观 CAS）。"""
        if not isinstance(plan, ListingPlan):
            raise TypeError("plan must be a ListingPlan")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_latest_plan_snapshot(conn, plan.plan_id)
                if stored is None:
                    if size_grid_guard is not None:
                        if not callable(size_grid_guard):
                            raise TypeError("size_grid_guard must be callable")
                        size_grid_guard(conn)
                    self._plans._insert_plan(conn, plan)
                    return
                if stored == plan:
                    return
                _store_anchor(expected_status, stored.status)
                self._plans._assert_plan_mutation_allowed(stored, plan)
                if size_grid_guard is not None:
                    if not callable(size_grid_guard):
                        raise TypeError("size_grid_guard must be callable")
                    size_grid_guard(conn)
                max_seq = conn.execute(
                    "SELECT MAX(snapshot_seq) FROM listing_plan_snapshots"
                    " WHERE plan_id = ?",
                    (plan.plan_id,),
                ).fetchone()
                next_seq = int(max_seq[0]) + 1
                self._plans._insert_snapshot(conn, plan, snapshot_seq=next_seq)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def delete_draft_plan(self, plan_id: str) -> None:
        """删除 DRAFT 计划（幂等：不存在视为已删除；非 draft fail-closed）。"""
        cleaned = _clean_key(plan_id, field="plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                snapshots = conn.execute(
                    "SELECT status FROM listing_plan_snapshots WHERE plan_id = ?",
                    (cleaned,),
                ).fetchall()
                if not snapshots:
                    return
                if any(str(row[0]) != "draft" for row in snapshots):
                    raise _invalid_state("plan_not_draft")
                conn.execute(
                    "DELETE FROM listing_plan_members WHERE plan_id = ?", (cleaned,)
                )
                if _has_fixed_bundle_schema(conn):
                    conn.execute(
                        "DELETE FROM fixed_bundle_plan_members WHERE plan_id = ?", (cleaned,)
                    )
                conn.execute(
                    "DELETE FROM listing_plan_snapshots WHERE plan_id = ?", (cleaned,)
                )
                conn.execute("DELETE FROM listing_plans WHERE plan_id = ?", (cleaned,))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_listing(self, listing: ChannelListing) -> None:
        """创建/更新 Listing（同内容幂等；外部 ID 回填规则由领域层先校验）。"""
        if not isinstance(listing, ChannelListing):
            raise TypeError("listing must be a ChannelListing")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_listing(
                    conn, listing.channel_account_key, listing.listing_key
                )
                if stored is None:
                    _insert_listing_row(conn, listing)
                    return
                if stored == listing:
                    return
                self._listings._assert_listing_change_allowed(stored, listing)
                _update_listing_row(conn, stored, listing)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_submission(
        self, submission: Submission, *, expected_status: SubmissionStatus | None = None
    ) -> None:
        """创建/更新 Submission（Attempt 追加式；expected_status 为乐观 CAS）。

        新行接受任何领域合法状态（服务在首个快照即 QUEUED 时直接写入），FK 追溯
        与冻结 payload 形状在事务内复核；存量行走冻结状态机校验 + 状态字段更新。
        """
        if not isinstance(submission, Submission):
            raise TypeError("submission must be a Submission")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_submission(conn, submission.submission_id)
                if stored is None:
                    _require_listing(
                        conn, submission.channel_account_key, submission.listing_key
                    )
                    if submission.plan_id is not None:
                        _require_plan_exists(conn, submission.plan_id)
                    if submission.source_revision_id is not None:
                        revision = conn.execute(
                            "SELECT 1 FROM product_revisions WHERE revision_id = ?"
                            " LIMIT 1",
                            (submission.source_revision_id,),
                        ).fetchone()
                        if revision is None:
                            raise _not_found(
                                "source_revision_id", "revision_not_found"
                            )
                    if not submission.payload.payload_bytes:
                        raise _invalid_state("invalid_submission_payload")
                    _insert_submission_row(conn, submission)
                    return
                if stored == submission:
                    return
                _store_anchor(expected_status, stored.status)
                self._submissions._assert_submission_change_allowed(stored, submission)
                SQLiteSubmissionRepository._update_submission_state(conn, submission)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def append_price_record(self, record: ChannelPriceRecord) -> None:
        """追加一条售价记录（与尾部逐字节一致的重放幂等；时间回退拒绝）。"""
        self._prices.append(record)

    def create_job(self, job: Job) -> None:
        """创建 PENDING Job（同 job_id 幂等；同一 Submission 已有开放 Job 拒绝）。"""
        if not isinstance(job, Job):
            raise TypeError("job must be a Job")
        if job.status is not JobStatus.PENDING:
            raise _invalid_state("job_must_be_created_pending")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = _load_job(conn, job.job_id)
                if existing is not None:
                    if existing == job:
                        return
                    raise _conflict("job_id_already_exists")
                open_row = conn.execute(
                    "SELECT 1 FROM channel_jobs WHERE submission_id = ?"
                    " AND status IN ('pending', 'running') AND job_id <> ? LIMIT 1",
                    (job.submission_id, job.job_id),
                ).fetchone()
                if open_row is not None:
                    raise _conflict("duplicate_open_job")
                if conn.execute(
                    "SELECT 1 FROM submissions WHERE submission_id = ? LIMIT 1",
                    (job.submission_id,),
                ).fetchone() is None:
                    raise _not_found("submission_id", "submission_not_found")
                _insert_job_row(conn, job)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def save_job(self, job: Job, *, expected_status: JobStatus | None = None) -> None:
        """更新 Job（expected_status 乐观 CAS；冻结迁移 + 字段恒定校验）。"""
        if not isinstance(job, Job):
            raise TypeError("job must be a Job")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_job(conn, job.job_id)
                if stored is None:
                    raise _not_found("job_id", "job_not_found")
                if stored == job:
                    return
                _store_anchor(expected_status, stored.status)
                _assert_job_change_allowed(stored, job)
                if job.status is JobStatus.RUNNING:
                    if job.started_at is None:
                        raise _invalid_state("job_running_requires_started_at")
                    cursor = conn.execute(
                        "UPDATE channel_jobs SET status = 'running',"
                        " started_at = ?, updated_at = ?, lease_owner = ?,"
                        " lease_expires_at = ? WHERE job_id = ?"
                        " AND status = 'pending'",
                        (
                            encode_datetime(job.started_at),
                            encode_datetime(job.updated_at),
                            _job_lease_owner(job.job_type),
                            encode_datetime(job.started_at + _JOB_LEASE_DELTA),
                            job.job_id,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise _conflict("stale_write")
                    return
                _write_job_terminal_locked(conn, job)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    # ------------------------------------------------------------------ Worker 原子方法

    def claim_job(self, job: Job) -> None:
        """原子领取 reconcile Job：当前 Job PENDING → RUNNING（CAS；冲突拒绝）。

        领取只推进 Job 行；对应 Submission 必须已处于 RECONCILING（Worker 对账
        流程在 ``reconcile_submission`` 时先行迁移），与 Job 行同一事务复核。
        """
        if not isinstance(job, Job):
            raise TypeError("job must be a Job")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored = _load_job(conn, job.job_id)
                if stored is None:
                    raise _not_found("job_id", "job_not_found")
                if stored.status is not JobStatus.PENDING:
                    raise _conflict("job_not_pending")
                if job.status is not JobStatus.RUNNING:
                    raise _invalid_state("job_claim_target_must_be_running")
                _assert_job_change_allowed(stored, job)
                if job.started_at is None:
                    raise _invalid_state("job_running_requires_started_at")
                submission = _load_submission(conn, job.submission_id)
                if submission is None:
                    raise _not_found("submission_id", "submission_not_found")
                if submission.status is not SubmissionStatus.RECONCILING:
                    raise _conflict("submission_not_reconciling")
                if _store_job_claim_same_sku_blocked(conn, job.job_id, job.started_at):
                    raise _conflict("sku_busy")
                cursor = conn.execute(
                    "UPDATE channel_jobs SET status = 'running', started_at = ?,"
                    " updated_at = ?, lease_owner = ?, lease_expires_at = ?"
                    " WHERE job_id = ? AND status = 'pending'",
                    (
                        encode_datetime(job.started_at),
                        encode_datetime(job.updated_at),
                        _job_lease_owner(job.job_type),
                        encode_datetime(job.started_at + _JOB_LEASE_DELTA),
                        job.job_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise _conflict("stale_write")
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def claim_send(self, job: Job, submission: Submission) -> None:
        """原子领取并标记发送：Job PENDING→RUNNING 且 Submission QUEUED→SENDING
        在**同一事务**持久化（任一当前状态不匹配 → ConflictError；同 SKU 已有未
        过期 running Job 时拒绝，稳定串行）。"""
        if not isinstance(job, Job) or not isinstance(submission, Submission):
            raise TypeError("job and submission must be Job/Submission instances")
        if job.submission_id != submission.submission_id:
            raise _invalid_state("claim_send_submission_mismatch")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_allocation_schema(conn)
            with self._database.transaction(conn):
                stored_job = _load_job(conn, job.job_id)
                if stored_job is None:
                    raise _not_found("job_id", "job_not_found")
                if stored_job.status is not JobStatus.PENDING:
                    raise _conflict("job_not_pending")
                if job.status is not JobStatus.RUNNING:
                    raise _invalid_state("job_claim_target_must_be_running")
                _assert_job_change_allowed(stored_job, job)
                if job.started_at is None:
                    raise _invalid_state("job_running_requires_started_at")
                stored_sub = _load_submission(conn, submission.submission_id)
                if stored_sub is None:
                    raise _not_found("submission_id", "submission_not_found")
                if stored_sub.status is not SubmissionStatus.QUEUED:
                    raise _conflict("submission_not_queued")
                if submission.status is not SubmissionStatus.SENDING:
                    raise _invalid_state("claim_send_target_must_be_sending")
                self._submissions._assert_submission_change_allowed(
                    stored_sub, submission
                )
                if _store_job_claim_same_sku_blocked(conn, job.job_id, job.started_at):
                    raise _conflict("sku_busy")
                if stored_sub.operation is SubmissionOperation.PUBLISH:
                    if stored_sub.plan_id is None:
                        raise _invalid_state("publish_submission_requires_plan")
                    stored_plan = _load_latest_plan_snapshot(conn, stored_sub.plan_id)
                    stored_listing = _load_listing(
                        conn, stored_sub.channel_account_key, stored_sub.listing_key
                    )
                    if stored_plan is None or stored_listing is None:
                        raise _invalid_state("send_reservation_binding_missing")
                    members = _members_for_submission_listing(stored_plan, stored_sub, stored_listing)
                    if members is None:
                        raise _invalid_state("send_reservation_binding_invalid")
                    # Direct plans keep identity/CAS checks but never reserve local stock.
                    if stored_plan.inventory_policy.value != "channel_direct":
                        by_sku: dict[str, int] = {}
                        for member in members:
                            for internal_sku, quantity in member.required_inventory().items():
                                by_sku[internal_sku] = by_sku.get(internal_sku, 0) + quantity
                        reservation_effects = tuple(
                            SkuOccupancyEffect(
                                internal_sku=internal_sku,
                                channel_account_key=stored_sub.channel_account_key,
                                base_units=quantity,
                                kind=OccupancyEffectKind.RESERVE,
                            )
                            for internal_sku, quantity in sorted(by_sku.items())
                        )
                        self._apply_occupancy_effects_locked(conn, stored_sub, reservation_effects)
                cursor = conn.execute(
                    "UPDATE channel_jobs SET status = 'running', started_at = ?,"
                    " updated_at = ?, lease_owner = ?, lease_expires_at = ?"
                    " WHERE job_id = ? AND status = 'pending'",
                    (
                        encode_datetime(job.started_at),
                        encode_datetime(job.updated_at),
                        _job_lease_owner(job.job_type),
                        encode_datetime(job.started_at + _JOB_LEASE_DELTA),
                        job.job_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise _conflict("stale_write")
                SQLiteSubmissionRepository._update_submission_state(conn, submission)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def block_before_send(
        self,
        job: Job,
        submission: Submission,
        plan: ListingPlan | None = None,
    ) -> None:
        """发送前门禁失败落库：Submission → BLOCKED、其 PENDING Job → CANCELED
        （可选 plan 变化）在同一事务持久化。CAS：Job 必须 PENDING、Submission 必须
        QUEUED/CONFIRMED、plan（如提供）必须仍 CONFIRMED。"""
        if not isinstance(job, Job) or not isinstance(submission, Submission):
            raise TypeError("job and submission must be Job/Submission instances")
        if plan is not None and not isinstance(plan, ListingPlan):
            raise TypeError("plan must be a ListingPlan or None")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                stored_job = _load_job(conn, job.job_id)
                if stored_job is None:
                    raise _not_found("job_id", "job_not_found")
                if stored_job.status is not JobStatus.PENDING:
                    raise _conflict("job_not_pending")
                if job.status is not JobStatus.CANCELED:
                    raise _invalid_state("block_requires_canceled_job")
                _assert_job_change_allowed(stored_job, job)
                stored_sub = _load_submission(conn, submission.submission_id)
                if stored_sub is None:
                    raise _not_found("submission_id", "submission_not_found")
                if stored_sub.status not in (
                    SubmissionStatus.QUEUED,
                    SubmissionStatus.CONFIRMED,
                ):
                    raise _conflict("submission_not_unsent")
                if submission.status is not SubmissionStatus.BLOCKED:
                    raise _invalid_state("block_requires_blocked_submission")
                self._submissions._assert_submission_change_allowed(
                    stored_sub, submission
                )
                if plan is not None:
                    stored_plan = _load_latest_plan_snapshot(conn, plan.plan_id)
                    if stored_plan is None:
                        raise _not_found("plan_id", "plan_not_found")
                    if stored_plan.status is not ListingPlanStatus.CONFIRMED:
                        raise _conflict("stale_write")
                    if stored_plan != plan:
                        self._plans._assert_plan_mutation_allowed(stored_plan, plan)
                        max_seq = conn.execute(
                            "SELECT MAX(snapshot_seq) FROM listing_plan_snapshots"
                            " WHERE plan_id = ?",
                            (plan.plan_id,),
                        ).fetchone()
                        next_seq = int(max_seq[0]) + 1
                        self._plans._insert_snapshot(
                            conn, plan, snapshot_seq=next_seq
                        )
                _write_job_terminal_locked(conn, job)
                SQLiteSubmissionRepository._update_submission_state(conn, submission)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def finalize_execution(
        self,
        submission: Submission,
        job: Job,
        *,
        plan: ListingPlan | None = None,
        listing: ChannelListing | None = None,
        occupancy_effects: Sequence[SkuOccupancyEffect] = (),
        description_submission: Submission | None = None,
        description_job: Job | None = None,
    ) -> None:
        """执行终态**原子落库**（finalize 唯一入口；占用写唯一入口）。

        Submission/Job 终态（含追加 Attempt）与可选的 plan/listing 变化以及
        ``occupancy_effects`` 占用批次在**同一事务内全有或全无**提交；CAS：
        当前 Job 必须 RUNNING、当前 Submission 必须 SENDING/RECONCILING。任一 SKU
        的容量/暴露量复核失败（或事务中途任何错误）→ 整笔回滚、零部分占用。

        **effects 前置绑定（任何实体写之前，含精确重放）**：调用方
        ``occupancy_effects`` 必须与持久 Submission + 持久 Plan 严格一致——SEND
        成功＝全部 Plan member CONFIRM、SEND unknown＝全部 member MARK_UNKNOWN、
        对账成功＝全部 member CONFIRM_UNKNOWN、失败/NEEDS_REVIEW/非 publish＝空；
        账号/SKU/``base_units``/顺序/去重逐条相等，省略/多 SKU/数量/kind 漂移 →
        稳定 ``ConflictError``（reason ``occupancy_effects_drift``），不信任可选
        ``plan`` 参数（期望值只读存行 Submission 及其持久 Plan）。

        精确同内容重放幂等（存行相等跳过重写；占用同键同指纹重放不重复写）；
        占用 change 身份由 (submission_id, SKU, account) 域隔离 SHA-256 确定性
        派生，固定有界、重放逐字节相同。
        """
        if not isinstance(submission, Submission) or not isinstance(job, Job):
            raise TypeError("submission and job must be Submission/Job instances")
        if plan is not None and not isinstance(plan, ListingPlan):
            raise TypeError("plan must be a ListingPlan or None")
        if listing is not None and not isinstance(listing, ChannelListing):
            raise TypeError("listing must be a ChannelListing or None")
        if isinstance(occupancy_effects, (str, bytes, bytearray)) or not isinstance(
            occupancy_effects, Sequence
        ):
            raise TypeError("occupancy_effects must be a sequence")
        effects = tuple(occupancy_effects)
        for effect in effects:
            if not isinstance(effect, SkuOccupancyEffect):
                raise TypeError(
                    "occupancy_effects must contain SkuOccupancyEffect"
                )
        if (description_submission is None) != (description_job is None):
            raise TypeError("description_submission and description_job must be provided together")
        if description_submission is not None and not isinstance(
            description_submission, Submission
        ):
            raise TypeError("description_submission must be a Submission")
        if description_job is not None and not isinstance(description_job, Job):
            raise TypeError("description_job must be a Job")
        if job.submission_id != submission.submission_id:
            raise _invalid_state("finalize_submission_mismatch")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            _require_allocation_schema(conn)
            with self._database.transaction(conn):
                self._finalize_execution_locked(
                    conn,
                    submission,
                    job,
                    plan=plan,
                    listing=listing,
                    effects=effects,
                )
                if description_submission is not None and description_job is not None:
                    self._insert_description_step_non_fatal_locked(
                        conn, description_submission, description_job
                    )
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def _insert_description_step_non_fatal_locked(
        self,
        conn: sqlite3.Connection,
        submission: Submission,
        job: Job,
    ) -> None:
        """在 finalize 事务内植入描述步骤；失败**只回滚描述步骤**（不丢 item 创建）。

        保存点隔离：插入失败（约束/漂移/存储）→ 回滚到保存点并继续提交 item 创建、
        外部 ID 与占用；描述步骤缺失由显式补齐入口（CLI/服务）恢复。
        """
        conn.execute("SAVEPOINT description_step")
        try:
            _insert_description_step_locked(conn, submission, job)
        except Exception:  # noqa: BLE001 —— 绝不影响 item 创建落库
            conn.execute("ROLLBACK TO SAVEPOINT description_step")
        finally:
            conn.execute("RELEASE SAVEPOINT description_step")

    def create_description_step(self, submission: Submission, job: Job) -> None:
        """原子创建显式补齐的独立描述步骤（Submission + Job 同事务，幂等重放）。

        只写描述步骤记录：**不**产生占用、不修改 Listing/价格/图片、不调用渠道。
        """
        if not isinstance(submission, Submission) or not isinstance(job, Job):
            raise TypeError("submission and job must be Submission/Job instances")
        if job.submission_id != submission.submission_id:
            raise _invalid_state("description_step_submission_mismatch")
        if job.status is not JobStatus.PENDING:
            raise _invalid_state("description_step_job_must_be_pending")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                _insert_description_step_locked(conn, submission, job)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def create_paris_review_repair_step(
        self, submission: Submission, job: Job, audit_event: object,
        context: object, write_gate: object,
    ) -> bool:
        if submission.payload.payload_schema_version not in ("paris.review_resubmit.v1", "paris.public_review_resubmit.v1"):
            raise _invalid_state("unsupported_review_repair")
        return self._create_paris_repair_step(submission, job, audit_event, context, write_gate,
                                             schema=submission.payload.payload_schema_version)

    def create_paris_public_media_repair_step(self, submission, job, audit_event, context, write_gate):
        return self._create_paris_repair_step(submission, job, audit_event, context, write_gate,
                                             schema="paris.public_media_repair.v1")

    def create_paris_public_media_recovery_step(self, submission, job, audit_event, context, write_gate):
        if submission.payload.payload_schema_version not in ("paris.public_media_recovery.v1", "paris.public_media_validation_recovery.v1"):
            raise _invalid_state("unsupported_media_recovery")
        return self._create_paris_repair_step(submission, job, audit_event, context, write_gate,
                                             schema=submission.payload.payload_schema_version)

    def create_paris_derived_media_step(self, submission, job, audit_event, context, write_gate):
        return self._create_paris_repair_step(submission, job, audit_event, context, write_gate,
                                             schema="paris.derived_media_replace.v1")

    def create_paris_stock_repair_step(self, submission, job, audit_event, context, write_gate):
        return self._create_paris_repair_step(submission, job, audit_event, context, write_gate,
                                             schema="paris.stock_repair.v1")

    def _create_paris_repair_step(self, submission, job, audit_event, context, write_gate, *, schema):
        """Atomically claim one Paris review repair using existing append-only tables.

        The unique submission row is the durable one-shot claim. It is linked to a
        successful publish, and the audit append shares the same SQLite transaction.
        """
        from commerce_ops.application.audit import AuditEvent
        from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository

        if (not isinstance(submission, Submission) or not isinstance(job, Job)
                or not isinstance(audit_event, AuditEvent)):
            raise TypeError("submission, job and audit event are required")
        if (submission.channel is not Channel.PARIS
                or submission.operation is not SubmissionOperation.UPDATE
                or submission.payload.payload_schema_version != schema
                or submission.status is not SubmissionStatus.QUEUED
                or submission.resubmits_submission_id is None
                or job.submission_id != submission.submission_id
                or job.status is not JobStatus.PENDING):
            raise _invalid_state("paris_review_repair_shape_invalid")
        if schema in ("paris.derived_media_replace.v1", "paris.stock_repair.v1", "paris.public_review_resubmit.v1"):
            from commerce_ops.application.channel.paris_review_repair import _require_admin_cli
            _require_admin_cli(context)
            if (submission.created_by != context.actor or submission.idempotency_key != context.idempotency_key
                    or audit_event.actor != context.actor or job.created_by != context.actor
                    or job.job_type != "channel.update"):
                raise _conflict("paris_repair_actor_or_claim_changed")
        if not callable(getattr(write_gate, "require_write_allowed_in_transaction", None)):
            raise _invalid_state("paris_review_repair_write_gate_invalid")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(
                    context, "channel.publish", conn
                )
                existing = _load_submission(conn, submission.submission_id)
                if existing is not None:
                    stored_job = _load_job(conn, job.job_id)
                    audit_exists = conn.execute(
                        "SELECT 1 FROM audit_events WHERE event_id = ?",
                        (audit_event.event_id,),
                    ).fetchone()
                    if existing != submission or stored_job != job or audit_exists is None:
                        raise _conflict("paris_review_repair_idempotency_drift")
                    return False
                source = _load_submission(conn, submission.resubmits_submission_id)
                if (source is None or source.channel is not Channel.PARIS
                        or source.operation is not SubmissionOperation.PUBLISH
                        or source.status is not SubmissionStatus.SUCCEEDED
                        or source.channel_account_key != submission.channel_account_key
                        or source.listing_key != submission.listing_key
                        or source.plan_id != submission.plan_id
                        or source.source_revision_id != submission.source_revision_id):
                    raise _conflict("paris_review_repair_source_changed")
                source_jobs = conn.execute(
                    "SELECT job_id,status FROM channel_jobs WHERE submission_id = ? ORDER BY job_id",
                    (source.submission_id,),
                ).fetchall()
                source_jobs_complete = bool(source_jobs) and all(row['status'] == JobStatus.SUCCEEDED.value for row in source_jobs)
                if schema in ('paris.derived_media_replace.v1', 'paris.review_resubmit.v1',
                              'paris.public_review_resubmit.v1') and source.resubmits_submission_id is not None:
                    from commerce_ops.application.channel.manual_publish_retry import completed_manual_retry_jobs
                    source_jobs_complete = completed_manual_retry_jobs(tuple(_load_job(conn,row['job_id']) for row in source_jobs))
                if not source_jobs_complete:
                    raise _conflict("paris_review_repair_source_jobs_changed")
                prior = conn.execute(
                    "SELECT submission_id FROM submissions WHERE channel_account_key = ?"
                    " AND listing_key = ? AND payload_schema = ?",
                    (submission.channel_account_key, submission.listing_key,
                     schema),
                ).fetchall()
                if schema in ("paris.review_resubmit.v1", "paris.public_review_resubmit.v1"):
                    prior = conn.execute(
                        "SELECT submission_id FROM submissions WHERE channel_account_key=? AND listing_key=? AND payload_schema IN (?, ?)",
                        (submission.channel_account_key, submission.listing_key, "paris.review_resubmit.v1", "paris.public_review_resubmit.v1"),
                    ).fetchall()
                manual_prior = source.submission_id
                recovery = (json.loads(submission.payload.payload_bytes).get('recovery') or {}) if schema == 'paris.derived_media_replace.v1' else {}
                if prior:
                    from .paris_derived_evidence import validate_derived_recovery_claim, validate_manual_media_history
                    if schema != 'paris.derived_media_replace.v1':
                        raise _conflict("paris_review_repair_already_claimed")
                    if recovery.get('kind') == 'manual_attested':
                        history = [_load_submission(conn, p['submission_id']) for p in prior]
                        manual_prior = validate_manual_media_history(submission, history)
                        for item in history:
                            jobs = conn.execute("SELECT job_type,status FROM channel_jobs WHERE submission_id = ?", (item.submission_id,)).fetchall()
                            expected_jobs = [('channel.update', item.status.value)]
                            if item.status is SubmissionStatus.NEEDS_REVIEW:
                                # validate_manual_media_history already checked the exact
                                # SEND/UNKNOWN then RECONCILE/UNKNOWN attempt history.
                                expected_jobs = [('channel.reconcile', 'unknown'), ('channel.update', 'unknown')]
                            if sorted((row['job_type'], row['status']) for row in jobs) != expected_jobs:
                                raise _conflict('paris_manual_media_history_jobs_changed')
                    else:
                        if len(prior) != 1:
                            raise _conflict("paris_review_repair_already_claimed")
                        previous = _load_submission(conn, prior[0]['submission_id'])
                        validate_derived_recovery_claim(submission, previous)
                        if recovery.get('kind') == 'preflight_conflict':
                            previous_jobs = conn.execute(
                                "SELECT job_type,status FROM channel_jobs WHERE submission_id = ?",
                                (previous.submission_id,),
                            ).fetchall()
                            if (len(previous_jobs) != 1 or previous_jobs[0]['job_type'] != 'channel.update'
                                    or previous_jobs[0]['status'] != JobStatus.FAILED.value):
                                raise _conflict('paris_derived_recovery_preflight_jobs_changed')
                elif recovery:
                    raise _conflict('paris_derived_recovery_source_missing')
                approved_prior = source.submission_id
                if schema in ('paris.derived_media_replace.v1', 'paris.review_resubmit.v1',
                              'paris.public_review_resubmit.v1') and source.resubmits_submission_id is not None:
                    from .paris_derived_evidence import validate_completed_publish_recovery
                    approved_prior = validate_completed_publish_recovery(conn, source)
                if schema in ('paris.public_media_recovery.v1', 'paris.public_media_validation_recovery.v1'):
                    from .public_media_reference_repository import validate_recovery_claim
                    approved_prior = validate_recovery_claim(conn, submission, source)
                unsettled = conn.execute(
                    "SELECT submission_id FROM submissions WHERE channel_account_key = ?"
                    " AND listing_key = ? AND submission_id NOT IN (?, ?, ?)"
                    " AND status IN (?, ?, ?, ?, ?) LIMIT 1",
                    (submission.channel_account_key, submission.listing_key,
                     source.submission_id, approved_prior, manual_prior, SubmissionStatus.QUEUED.value,
                     SubmissionStatus.SENDING.value, SubmissionStatus.UNKNOWN.value,
                     SubmissionStatus.RECONCILING.value, SubmissionStatus.NEEDS_REVIEW.value),
                ).fetchone()
                if unsettled is not None:
                    raise _conflict("paris_review_repair_listing_has_unsettled_submission")
                bound_listing = _load_listing(
                    conn, submission.channel_account_key, submission.listing_key
                )
                if (bound_listing is None or bound_listing.channel is not Channel.PARIS
                        or bound_listing.external_listing_id is None
                        or bound_listing.created_from_plan_id != source.plan_id
                        or bound_listing.source_revision_id != source.source_revision_id):
                    raise _conflict("paris_review_repair_listing_binding_changed")
                try:
                    frozen_envelope = json.loads(submission.payload.payload_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise _invalid_state("paris_review_repair_payload_invalid") from exc
                frozen_product = (
                    frozen_envelope.get("document", {}).get("product")
                    if isinstance(frozen_envelope, dict)
                    and isinstance(frozen_envelope.get("document"), dict) else None
                )
                if schema in ("paris.public_media_repair.v1", "paris.public_media_recovery.v1", "paris.public_media_validation_recovery.v1"):
                    from .public_media_reference_repository import validate_repair_evidence
                    validate_repair_evidence(conn, frozen_envelope, source)
                    frozen_product = {"id": frozen_envelope.get("external_listing_id")}
                if schema in ("paris.derived_media_replace.v1", "paris.stock_repair.v1"):
                    from .paris_derived_evidence import validate_derived_media_claim, validate_stock_claim
                    if schema == "paris.derived_media_replace.v1":
                        validate_derived_media_claim(conn, frozen_envelope, source, bound_listing)
                    else:
                        validate_stock_claim(conn, frozen_envelope, source, bound_listing)
                    frozen_product = {"id": frozen_envelope.get("external_listing_id")}
                if schema == "paris.public_review_resubmit.v1":
                    repair = frozen_envelope.get("repair", {})
                    variants = frozen_envelope.get("document", {}).get("variants")
                    expected_skus = {m.effective_seller_sku or m.seller_sku or m.internal_sku for m in bound_listing.members}
                    if (not isinstance(variants, list) or len(variants) != len(expected_skus)
                            or {v.get("skuSeller") for v in variants if isinstance(v, dict)} != expected_skus
                            or repair.get("publish_submission_id") != source.submission_id
                            or repair.get("pre_approval") != "rejected"
                            or repair.get("refresh_media")
                            or not isinstance(repair.get("expected_remote_fingerprint"), str)
                            or len(repair["expected_remote_fingerprint"]) != 64):
                        raise _conflict("paris_public_review_binding_changed")
                    frozen_product = {"id": frozen_envelope.get("external_listing_id")}
                if (not isinstance(frozen_product, dict)
                        or frozen_product.get("id") != bound_listing.external_listing_id):
                    raise _conflict("paris_review_repair_remote_identity_mismatch")
                _insert_submission_row(conn, submission)
                _insert_job_row(conn, job)
                SQLiteAuditEventRepository(self._database).append_locked(conn, audit_event)
                return True
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_publish_recovery(self, recovery_plan_id: str) -> Mapping[str, Any] | None:
        """Return the immutable source association for a recovery plan."""
        cleaned = _clean_key(recovery_plan_id, field="recovery_plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                "SELECT * FROM channel_publish_recoveries WHERE recovery_plan_id = ?",
                (cleaned,),
            ).fetchone()
            if row is None:
                return None
            result = dict(_decode_publish_recovery(row))
            plan = _load_latest_plan_snapshot(conn, str(row["recovery_plan_id"]))
            result["status"] = plan.status.value if plan is not None else "missing"
            return result
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def find_publish_recovery_idempotent(
        self, *, owner_actor: str, idempotency_key: str,
        source_plan_id: str, source_submission_ids: Sequence[str],
    ) -> str | None:
        """Resolve an idempotent replay before mutable source eligibility checks."""
        actor = _clean_key(owner_actor, field="owner_actor")
        key = _clean_key(idempotency_key, field="idempotency_key")
        source = _clean_key(source_plan_id, field="source_plan_id")
        ids = tuple(_clean_key(item, field="source_submission_id") for item in source_submission_ids)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                "SELECT recovery_plan_id, source_plan_id, source_submission_ids_json"
                " FROM channel_publish_recoveries WHERE owner_actor = ? AND idempotency_key = ?",
                (actor, key),
            ).fetchone()
            if row is None:
                return None
            if (row["source_plan_id"] != source
                    or tuple(json.loads(row["source_submission_ids_json"])) != ids):
                raise _conflict("publish_recovery_idempotency_drift")
            return str(row["recovery_plan_id"])
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def list_publish_recoveries_for_source(self, source_plan_id: str) -> Sequence[Mapping[str, Any]]:
        cleaned = _clean_key(source_plan_id, field="source_plan_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                "SELECT * FROM channel_publish_recoveries WHERE source_plan_id = ?"
                " ORDER BY created_at, recovery_plan_id", (cleaned,),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(_decode_publish_recovery(row))
                plan = _load_latest_plan_snapshot(conn, str(row["recovery_plan_id"]))
                item["status"] = plan.status.value if plan is not None else "missing"
                result.append(item)
            return tuple(result)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def create_publish_recovery(
        self, *, plan: ListingPlan, source_plan_id: str,
        source_submission_ids: Sequence[str], source_fingerprint: str,
        context: object, idempotency_key: str, audit_event: object,
        write_gate: object,
    ) -> bool:
        """Atomically cancel selected unsent units, persist child draft, link, and audit."""
        from commerce_ops.application.audit import AuditEvent
        from commerce_ops.application.channel.paris_publish_recovery import _fingerprint
        from commerce_ops.application.channel.jobs import JobStatus
        from commerce_ops.application.channel.submissions import SubmissionStatus
        from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository

        if not isinstance(plan, ListingPlan) or not isinstance(audit_event, AuditEvent):
            raise TypeError("plan and audit event are required")
        if (plan.channel is not Channel.PARIS or plan.status is not ListingPlanStatus.DRAFT
                or not source_submission_ids or not re.fullmatch(r"[0-9a-f]{64}", source_fingerprint)):
            raise _invalid_state("publish_recovery_shape_invalid")
        if not callable(getattr(write_gate, "require_write_allowed_in_transaction", None)):
            raise _invalid_state("publish_recovery_write_gate_invalid")
        actor = _clean_key(getattr(context, "actor", None), field="actor")
        key = _clean_key(idempotency_key, field="idempotency_key")
        source_key = _clean_key(source_plan_id, field="source_plan_id")
        ids = tuple(_clean_key(item, field="source_submission_id") for item in source_submission_ids)
        if len(set(ids)) != len(ids):
            raise _invalid_state("publish_recovery_duplicate_source")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.publish", conn)
                replay = conn.execute(
                    "SELECT recovery_plan_id FROM channel_publish_recoveries"
                    " WHERE owner_actor = ? AND idempotency_key = ?", (actor, key),
                ).fetchone()
                if replay is not None:
                    existing_plan_id = str(replay["recovery_plan_id"])
                    metadata = conn.execute(
                        "SELECT source_plan_id, source_submission_ids_json, source_fingerprint"
                        " FROM channel_publish_recoveries WHERE recovery_plan_id = ?",
                        (existing_plan_id,),
                    ).fetchone()
                    if (metadata is None or metadata["source_plan_id"] != source_key
                            or tuple(json.loads(metadata["source_submission_ids_json"])) != ids):
                        raise _conflict("publish_recovery_idempotency_drift")
                    return False
                source = _load_latest_plan_snapshot(conn, source_key)
                if source is None or source.channel is not Channel.PARIS:
                    raise _not_found("source_plan_id", "plan_not_found")
                if (plan.plan_id == source_key or plan.product_key != source.product_key
                        or plan.channel_account_key != source.channel_account_key
                        or plan.source_revision_id != source.source_revision_id):
                    raise _conflict("publish_recovery_source_binding_changed")
                source_rows = tuple(_load_submissions_for_plan(conn, source_key))
                source_listings = tuple(_load_listings_for_plan(conn, source_key))
                if _fingerprint(source, source_rows, source_listings, ids) != source_fingerprint:
                    raise _conflict("publish_recovery_source_changed")
                # A source unit can be recovered only once; durable associations remain
                # reserved after the child leaves DRAFT so later retries use a new lineage.
                for rec in conn.execute(
                    "SELECT recovery_plan_id FROM channel_publish_recoveries WHERE source_plan_id = ?",
                    (source_key,),
                ).fetchall():
                    prior_row = conn.execute(
                        "SELECT source_submission_ids_json FROM channel_publish_recoveries"
                        " WHERE recovery_plan_id = ?", (str(rec["recovery_plan_id"]),),
                    ).fetchone()
                    prior_ids = set(json.loads(prior_row["source_submission_ids_json"])) if prior_row else set()
                    if prior_ids.intersection(ids):
                        raise _conflict("publish_recovery_source_already_associated")
                    prior = _load_latest_plan_snapshot(conn, str(rec["recovery_plan_id"]))
                    if prior is not None and prior.status is ListingPlanStatus.DRAFT:
                        raise _conflict("publish_recovery_active_child_exists")
                latest_by_listing: dict[str, Submission] = {}
                for prior_row in source_rows:
                    if prior_row.payload.payload_schema_version != "paris.publish.v2":
                        continue
                    current = latest_by_listing.get(prior_row.listing_key)
                    if current is None or (prior_row.created_at, prior_row.submission_id) > (current.created_at, current.submission_id):
                        latest_by_listing[prior_row.listing_key] = prior_row
                selected_rows = []
                for submission_id in ids:
                    row = _load_submission(conn, submission_id)
                    if (row is None or row.plan_id != source_key or row.channel is not Channel.PARIS
                            or row.operation is not SubmissionOperation.PUBLISH
                            or latest_by_listing.get(row.listing_key) != row):
                        raise _conflict("publish_recovery_source_unit_changed")
                    listing = _load_listing(conn, row.channel_account_key, row.listing_key)
                    if (listing is None or listing.created_from_plan_id != source_key
                            or listing.external_listing_id is not None):
                        raise _conflict("publish_recovery_source_listing_bound")
                    jobs = conn.execute(
                        "SELECT * FROM channel_jobs WHERE submission_id = ? ORDER BY created_at, job_id",
                        (submission_id,),
                    ).fetchall()
                    job_values = tuple(_decode_job_row(item) for item in jobs)
                    if any(job.status is JobStatus.RUNNING for job in job_values):
                        raise _conflict("publish_recovery_source_job_running")
                    if row.status in (SubmissionStatus.SENDING, SubmissionStatus.RECONCILING,
                                      SubmissionStatus.SUCCEEDED, SubmissionStatus.CANCELED):
                        raise _conflict("publish_recovery_source_status_changed")
                    selected_rows.append((row, listing, job_values))
                now = audit_event.occurred_at
                changed: list[str] = []
                for row, _listing, job_values in selected_rows:
                    for job in job_values:
                        if job.status is JobStatus.PENDING:
                            canceled_job = job.cancel(by=actor, at=now)
                            cursor = conn.execute(
                                "UPDATE channel_jobs SET status = ?, updated_at = ?, finished_at = ?, note = ?"
                                " WHERE job_id = ? AND status = ?",
                                (canceled_job.status.value, encode_datetime(canceled_job.updated_at),
                                 encode_datetime(canceled_job.finished_at), canceled_job.note,
                                 job.job_id, JobStatus.PENDING.value),
                            )
                            if cursor.rowcount != 1:
                                raise _conflict("publish_recovery_source_job_raced")
                    if row.status in (SubmissionStatus.QUEUED, SubmissionStatus.BLOCKED,
                                      SubmissionStatus.CONFIRMED):
                        canceled = row.cancel(reason="category_recovery", by=actor, at=now)
                        SQLiteSubmissionRepository._update_submission_state(conn, canceled)
                        changed.append(row.submission_id)
                # Capture the post-cancellation source evidence that confirm must CAS against.
                source_rows_after = tuple(_load_submissions_for_plan(conn, source_key))
                source_listings_after = tuple(_load_listings_for_plan(conn, source_key))
                post_cancel_fingerprint = _fingerprint(source, source_rows_after, source_listings_after, ids)
                self._plans._insert_plan(conn, plan)
                conn.execute(
                    "INSERT INTO channel_publish_recoveries(recovery_plan_id, source_plan_id,"
                    " source_submission_ids_json, source_fingerprint, owner_actor, idempotency_key, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (plan.plan_id, source_key, json.dumps(ids, separators=(",", ":"),
                                                        ensure_ascii=False),
                     post_cancel_fingerprint, actor, key, encode_datetime(now)),
                )
                SQLiteAuditEventRepository(self._database).append_locked(conn, audit_event)
                return True
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def confirm_publish_recovery(
        self, *, previous_plan: ListingPlan, confirmed_plan: ListingPlan,
        listings: Sequence[ChannelListing], submissions: Sequence[Submission],
        jobs: Sequence[Job], recovery_confirmation: Mapping[str, Any],
        audit_event: object, context: object, write_gate: object,
    ) -> None:
        """CAS and persist a recovery publish bundle, linkage, and audit atomically."""
        from commerce_ops.application.audit import AuditEvent
        from commerce_ops.application.channel.paris_publish_recovery import _fingerprint, _needs_attestation, _source_binding_matches
        from commerce_ops.infrastructure.audit.sqlite_repository import SQLiteAuditEventRepository

        if (not isinstance(previous_plan, ListingPlan) or not isinstance(confirmed_plan, ListingPlan)
                or not isinstance(audit_event, AuditEvent)):
            raise TypeError("plans and audit event are required")
        listings, submissions, jobs = tuple(listings), tuple(submissions), tuple(jobs)
        if (previous_plan.channel is not Channel.PARIS or previous_plan.status is not ListingPlanStatus.DRAFT
                or confirmed_plan.status is not ListingPlanStatus.CONFIRMED
                or previous_plan.plan_id != confirmed_plan.plan_id
                or len(listings) != len(submissions) or len(submissions) != len(jobs)
                or not isinstance(recovery_confirmation, Mapping)):
            raise _invalid_state("publish_recovery_confirmation_shape_invalid")
        if not callable(getattr(write_gate, "require_write_allowed_in_transaction", None)):
            raise _invalid_state("publish_recovery_write_gate_invalid")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                write_gate.require_write_allowed_in_transaction(context, "channel.publish", conn)
                association = conn.execute(
                    "SELECT * FROM channel_publish_recoveries WHERE recovery_plan_id = ?",
                    (confirmed_plan.plan_id,),
                ).fetchone()
                stored = _load_latest_plan_snapshot(conn, confirmed_plan.plan_id)
                if association is None or stored != previous_plan:
                    raise _conflict("publish_recovery_plan_state_changed")
                source_id = str(association["source_plan_id"])
                selected_ids = tuple(json.loads(association["source_submission_ids_json"]))
                source = _load_latest_plan_snapshot(conn, source_id)
                source_rows = tuple(_load_submissions_for_plan(conn, source_id))
                source_listings = tuple(_load_listings_for_plan(conn, source_id))
                if (source is None
                        or not _source_binding_matches(source, source_rows, source_listings, selected_ids,
                                                       str(association["source_fingerprint"]), context=context)
                        or recovery_confirmation.get("expected_source_fingerprint")
                        != _fingerprint(source, source_rows, source_listings, selected_ids)):
                    raise _conflict("publish_recovery_source_changed")
                selected = [_load_submission(conn, item) for item in selected_ids]
                if any(row is None for row in selected):
                    raise _conflict("publish_recovery_source_unit_changed")
                from commerce_ops.application.channel.services import ChannelCommandService, _derive_listing_keys
                source_derived = _derive_listing_keys(source)
                valid_source_keys = {key for key, _member in source_derived}
                if any(row.channel is not source.channel
                       or row.channel_account_key != source.channel_account_key
                       or row.source_revision_id != source.source_revision_id
                       or row.listing_key not in valid_source_keys
                       for row in selected):
                    raise _conflict("publish_recovery_source_binding_changed")
                latest_by_listing: dict[str, Submission] = {}
                for row in source_rows:
                    if row.payload.payload_schema_version != "paris.publish.v2":
                        continue
                    prior = latest_by_listing.get(row.listing_key)
                    if prior is None or (row.created_at, row.submission_id) > (prior.created_at, prior.submission_id):
                        latest_by_listing[row.listing_key] = row
                for row in selected:
                    if latest_by_listing.get(row.listing_key) != row:
                        raise _conflict("publish_recovery_source_unit_changed")
                    source_listing = _load_listing(conn, row.channel_account_key, row.listing_key)
                    if (source_listing is None or source_listing.external_listing_id is not None
                            or source_listing.created_from_plan_id != source_id
                            or source_listing.channel is not source.channel
                            or source_listing.channel_account_key != source.channel_account_key
                            or source_listing.product_key != source.product_key
                            or source_listing.source_revision_id != source.source_revision_id
                            or source_listing.listing_mode != source.listing_mode.value):
                        raise _conflict("publish_recovery_source_listing_bound")
                    if row.status not in (SubmissionStatus.FAILED, SubmissionStatus.UNKNOWN,
                                          SubmissionStatus.NEEDS_REVIEW, SubmissionStatus.CANCELED):
                        raise _conflict("publish_recovery_source_status_changed")
                    if row.status is SubmissionStatus.CANCELED and row.canceled_reason != "category_recovery":
                        raise _conflict("publish_recovery_source_status_changed")
                    active_job = conn.execute(
                        "SELECT 1 FROM channel_jobs WHERE submission_id = ? AND status IN (?, ?) LIMIT 1",
                        (row.submission_id, JobStatus.PENDING.value, JobStatus.RUNNING.value),
                    ).fetchone()
                    if active_job is not None:
                        raise _conflict("publish_recovery_source_job_active")
                unknown = [row for row in selected if _needs_attestation(row)]
                if unknown and (recovery_confirmation.get("manual_not_found") is not True
                                or recovery_confirmation.get("duplicate_risk_acknowledged") is not True
                                or not isinstance(recovery_confirmation.get("reason"), str)
                                or not recovery_confirmation["reason"].strip()
                                or not bool(getattr(context, "has_capability", lambda _: False)(Capability.ADMIN))):
                    raise _conflict("publish_recovery_attestation_required")
                if tuple(confirmed_plan.hero_version_refs) != tuple(previous_plan.hero_version_refs):
                    raise _conflict("publish_recovery_media_drift")
                derived_child = _derive_listing_keys(confirmed_plan)
                source_derived = _derive_listing_keys(source)
                selected_source_keys = {row.listing_key for row in selected}
                expected_members: dict[str, Any] = {}
                for listing_key, member in source_derived:
                    if listing_key not in selected_source_keys:
                        continue
                    for source_member in source.members if member is None else (member,):
                        expected_members[source_member.sale_key] = source_member
                child_members = {member.sale_key: member for member in confirmed_plan.members}
                if (set(child_members) != set(expected_members)
                        or any(not ChannelCommandService._recovery_member_preserved(
                            expected_members[key], child_members[key]) for key in expected_members)):
                    raise _conflict("publish_recovery_child_member_set_changed")
                if len(derived_child) != len(listings):
                    raise _conflict("publish_recovery_child_listing_count_changed")
                self._plans._assert_plan_mutation_allowed(previous_plan, confirmed_plan)
                seq_row = conn.execute(
                    "SELECT MAX(snapshot_seq) FROM listing_plan_snapshots WHERE plan_id = ?",
                    (confirmed_plan.plan_id,),
                ).fetchone()
                self._plans._insert_snapshot(conn, confirmed_plan, snapshot_seq=int(seq_row[0]) + 1)
                for (derived_key, derived_member), listing, submission, job in zip(
                    derived_child, listings, submissions, jobs, strict=True
                ):
                    if (submission.plan_id != confirmed_plan.plan_id
                            or submission.resubmits_submission_id not in selected_ids
                            or submission.listing_key != listing.listing_key
                            or listing.listing_key != derived_key
                            or listing.channel is not confirmed_plan.channel
                            or listing.channel_account_key != confirmed_plan.channel_account_key
                            or listing.product_key != confirmed_plan.product_key
                            or listing.source_revision_id != confirmed_plan.source_revision_id
                            or listing.created_from_plan_id != confirmed_plan.plan_id
                            or listing.listing_mode != confirmed_plan.listing_mode.value
                            or job.submission_id != submission.submission_id
                            or job.status is not JobStatus.PENDING
                            or submission.status is not SubmissionStatus.QUEUED):
                        raise _conflict("publish_recovery_child_binding_changed")
                    _insert_listing_row(conn, listing)
                    _insert_submission_row(conn, submission)
                    _insert_job_row(conn, job)
                conn.execute(
                    "UPDATE channel_publish_recoveries SET confirmation_json = ?, confirmed_at = ?"
                    " WHERE recovery_plan_id = ? AND confirmed_at IS NULL",
                    (_doc_text({**dict(recovery_confirmation),
                                "unknown_submission_ids": [row.submission_id for row in unknown]}),
                     encode_datetime(confirmed_plan.confirmed_at),
                     confirmed_plan.plan_id),
                )
                SQLiteAuditEventRepository(self._database).append_locked(conn, audit_event)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def create_manual_publish_retry_step(
        self, source: Submission, submission: Submission, job: Job,
        audit_event: object, context: object, write_gate: object,
    ) -> bool:
        """Atomically claim one Admin-attested Mercado Libre or Paris recovery."""
        from commerce_ops.application.audit import AuditEvent
        from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository

        if (not isinstance(source, Submission) or not isinstance(submission, Submission)
                or not isinstance(job, Job) or not isinstance(audit_event, AuditEvent)):
            raise TypeError("source, submission, job and audit event are required")
        if source.channel is Channel.MERCADO_LIBRE:
            eligible_source_status = source.status is SubmissionStatus.NEEDS_REVIEW
            expected_schema = "mercado.publish.v1"
        elif source.channel is Channel.PARIS:
            eligible_source_status = source.status in {
                SubmissionStatus.FAILED, SubmissionStatus.NEEDS_REVIEW,
            }
            expected_schema = "paris.publish.v2"
        else:
            eligible_source_status = False
            expected_schema = ""
        if (source.operation is not SubmissionOperation.PUBLISH
                or source.resubmits_submission_id is not None
                or not eligible_source_status
                or source.payload.payload_schema_version != expected_schema
                or submission.channel is not source.channel
                or submission.operation is not SubmissionOperation.PUBLISH
                or submission.status is not SubmissionStatus.QUEUED
                or submission.payload.payload_bytes != source.payload.payload_bytes
                or submission.resubmits_submission_id != source.submission_id
                or submission.channel_account_key != source.channel_account_key
                or submission.listing_key != source.listing_key
                or submission.plan_id != source.plan_id
                or submission.source_revision_id != source.source_revision_id
                or job.job_type != "channel.publish"
                or job.submission_id != submission.submission_id
                or job.status is not JobStatus.PENDING):
            raise _invalid_state("manual_publish_retry_shape_invalid")
        if not callable(getattr(write_gate, "require_write_allowed_in_transaction", None)):
            raise _invalid_state("manual_publish_retry_write_gate_invalid")

        conn = self._database.connect()
        try:
            _require_schema(conn)
            with self._database.transaction(conn):
                existing = _load_submission(conn, submission.submission_id)
                if existing is not None:
                    stored_job = _load_job(conn, job.job_id)
                    audit_exists = conn.execute(
                        "SELECT 1 FROM audit_events WHERE event_id = ?",
                        (audit_event.event_id,),
                    ).fetchone()
                    if (existing.resubmits_submission_id != source.submission_id
                            or existing.created_by != submission.created_by
                            or existing.idempotency_key != submission.idempotency_key
                            or existing.payload.payload_bytes != source.payload.payload_bytes
                            or stored_job is None or audit_exists is None):
                        raise _conflict("manual_publish_retry_idempotency_drift")
                    return False

                current_source = _load_submission(conn, source.submission_id)
                if current_source != source:
                    raise _conflict("manual_publish_retry_source_changed")
                latest_send = next((attempt for attempt in reversed(source.attempts)
                                    if attempt.kind is AttemptKind.SEND), None)
                ambiguous_send = latest_send is not None and (
                    latest_send.outcome is AttemptOutcome.UNKNOWN
                    or (latest_send.outcome is AttemptOutcome.FAILED
                        and (latest_send.error is None
                             or not latest_send.error.no_remote_side_effect))
                )
                if not ambiguous_send:
                    raise _conflict("manual_publish_retry_source_no_longer_ambiguous")
                if conn.execute(
                    "SELECT 1 FROM submissions WHERE resubmits_submission_id = ? LIMIT 1",
                    (source.submission_id,),
                ).fetchone() is not None:
                    raise _conflict("manual_publish_retry_already_claimed")
                listing = _load_listing(conn, source.channel_account_key, source.listing_key)
                if (listing is None or listing.channel is not source.channel
                        or listing.external_listing_id is not None
                        or listing.created_from_plan_id != source.plan_id
                        or listing.source_revision_id != source.source_revision_id):
                    raise _conflict("manual_publish_retry_listing_binding_changed")
                active_source_job = conn.execute(
                    "SELECT 1 FROM channel_jobs WHERE submission_id = ?"
                    " AND status IN (?, ?) LIMIT 1",
                    (source.submission_id, JobStatus.PENDING.value, JobStatus.RUNNING.value),
                ).fetchone()
                if active_source_job is not None:
                    raise _conflict("manual_publish_retry_source_job_active")
                competing = conn.execute(
                    "SELECT submission_id FROM submissions WHERE channel_account_key = ?"
                    " AND listing_key = ? AND submission_id <> ?"
                    " AND status NOT IN (?, ?) LIMIT 1",
                    (source.channel_account_key, source.listing_key, source.submission_id,
                     SubmissionStatus.FAILED.value, SubmissionStatus.CANCELED.value),
                ).fetchone()
                if competing is not None:
                    raise _conflict("manual_publish_retry_listing_has_competing_submission")

                write_gate.require_write_allowed_in_transaction(
                    context, "channel.publish", conn
                )
                _insert_submission_row(conn, submission)
                _insert_job_row(conn, job)
                SQLiteAuditEventRepository(self._database).append_locked(conn, audit_event)
                return True
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _append_confirmed_forbidden_delete_audit_locked(
        database: SQLiteDatabase,
        conn: sqlite3.Connection,
        submission: Submission,
        job: Job,
        listing: ChannelListing | None,
        effects: tuple[SkuOccupancyEffect, ...],
    ) -> None:
        """Audit a confirmed external delete in the same transaction as release."""
        if submission.payload.payload_schema_version != "mercado.forbidden-delete.v1":
            return
        if (submission.status is not SubmissionStatus.SUCCEEDED or listing is None
                or listing.lifecycle_status is not ListingLifecycleStatus.EXTERNAL_DELETED
                or len(effects) > 1
                or (effects and effects[0].kind is not OccupancyEffectKind.RELEASE_CONFIRMED_DELETE)
                or not submission.attempts):
            return
        attempt = submission.attempts[-1]
        if attempt.outcome is not AttemptOutcome.SUCCEEDED:
            raise _invalid_state("forbidden_delete_audit_requires_success_evidence")
        event_id = "channel-replacement-delete-" + hashlib.sha256(
            f"{submission.submission_id}\n{attempt.attempt_id}".encode("utf-8")
        ).hexdigest()
        event = AuditEvent(
            event_id=event_id,
            actor=f"system:{JOB_TYPE_UPDATE}",
            source=Source.WORKER,
            action="channel.replacement.delete.confirm",
            object_type="channel.listing",
            object_id=listing.listing_key,
            result=AuditResult.SUCCESS,
            triggered_by=job.created_by,
            change_summary={
                "submission_id": submission.submission_id,
                "listing_key": listing.listing_key,
                "external_listing_id": listing.external_listing_id,
                "internal_sku": listing.members[0].internal_sku,
                "released_units": effects[0].base_units if effects else 0,
            },
            reason="external listing deletion confirmed",
            occurred_at=attempt.finished_at,
        )
        exists = conn.execute(
            "SELECT 1 FROM audit_events WHERE event_id = ? LIMIT 1", (event_id,)
        ).fetchone()
        if exists is None:
            _append_audit_event_locked(database, conn, event)

    def _finalize_execution_locked(
        self,
        conn: sqlite3.Connection,
        submission: Submission,
        job: Job,
        *,
        plan: ListingPlan | None,
        listing: ChannelListing | None,
        effects: tuple[SkuOccupancyEffect, ...],
    ) -> None:
        """finalize 的单事务核心（详见 public 方法 docstring）。

        - **占用批次前置校验（任何实体写之前，含精确重放分支）**：调用方
          ``occupancy_effects`` 必须与持久 Submission + 其持久 Plan 严格绑定
          （账号/SKU/``base_units``/kind/顺序/去重逐条相等，期望由冻结语义从
          持久状态推导，不信任可选 ``plan`` 参数）；省略、多 SKU、少项、数量
          漂移或错误 kind → 稳定 ``ConflictError``（零写入）。
        - 精确同内容重放（存行 Job/Submission 与传入终态逐字段一致）→ 只复核
          plan/listing（如提供）仍与存行一致并重放占用批次（同键同指纹幂等），
          零实体写入、成功返回；
        - 否则乐观 CAS：当前 Job 必须 RUNNING、当前 Submission 必须
          SENDING/RECONCILING；状态或内容漂移 → 稳定 ``ConflictError``。
        """
        stored_job = _load_job(conn, job.job_id)
        if stored_job is None:
            raise _not_found("job_id", "job_not_found")
        stored_sub = _load_submission(conn, submission.submission_id)
        if stored_sub is None:
            raise _not_found("submission_id", "submission_not_found")
        # 占用批次前置校验（任何实体写之前；精确重放同样执行）。期望批次从持久
        # Submission/Plan 推导，与调用方 effects 全序比较；漂移 → 稳定冲突、零
        # 写入（堵住“同终态携带空/不同 SKU/数量/kind → 漏占用或额外占用”）。
        expected_effects = _store_expected_occupancy_effects_locked(conn, submission)
        if tuple(effects) != expected_effects:
            raise _conflict("occupancy_effects_drift")
        if (submission.payload.payload_schema_version == "mercado.forbidden-delete.v1"
                and submission.status is SubmissionStatus.SUCCEEDED):
            if (listing is None or listing.listing_key != submission.listing_key
                    or listing.channel_account_key != submission.channel_account_key
                    or listing.lifecycle_status is not ListingLifecycleStatus.EXTERNAL_DELETED):
                raise _conflict("forbidden_delete_listing_transition_required")
        exact_replay = stored_job == job and stored_sub == submission
        if exact_replay:
            if plan is not None:
                stored_plan = _load_latest_plan_snapshot(conn, plan.plan_id)
                if stored_plan is None:
                    raise _not_found("plan_id", "plan_not_found")
                if stored_plan != plan:
                    raise _conflict("content_drift")
            if listing is not None:
                stored_listing = _load_listing(
                    conn, listing.channel_account_key, listing.listing_key
                )
                if stored_listing is None:
                    raise _not_found("listing_key", "listing_not_found")
                if stored_listing != listing:
                    raise _conflict("content_drift")
            # 占用批次以相同 (change_id, status) 同指纹重放 → 幂等 no-op；漂移冲突。
            self._apply_occupancy_effects_locked(conn, submission, effects)
            self._append_confirmed_forbidden_delete_audit_locked(
                self._database, conn, submission, job, listing, effects
            )
            return
        if stored_job.status is not JobStatus.RUNNING:
            raise _conflict("job_not_running")
        if stored_sub.status not in (
            SubmissionStatus.SENDING,
            SubmissionStatus.RECONCILING,
        ):
            raise _conflict("submission_not_executing")
        _assert_job_change_allowed(stored_job, job)
        self._submissions._assert_submission_change_allowed(stored_sub, submission)
        if plan is not None:
            stored_plan = _load_latest_plan_snapshot(conn, plan.plan_id)
            if stored_plan is None:
                raise _not_found("plan_id", "plan_not_found")
            if stored_plan != plan:
                self._plans._assert_plan_mutation_allowed(stored_plan, plan)
                max_seq = conn.execute(
                    "SELECT MAX(snapshot_seq) FROM listing_plan_snapshots"
                    " WHERE plan_id = ?",
                    (plan.plan_id,),
                ).fetchone()
                next_seq = int(max_seq[0]) + 1
                self._plans._insert_snapshot(conn, plan, snapshot_seq=next_seq)
        if listing is not None:
            stored_listing = _load_listing(
                conn, listing.channel_account_key, listing.listing_key
            )
            if stored_listing is None:
                raise _not_found("listing_key", "listing_not_found")
            if stored_listing != listing:
                self._listings._assert_listing_change_allowed(stored_listing, listing)
                _update_listing_row(conn, stored_listing, listing)
        _write_job_terminal_locked(conn, job)
        SQLiteSubmissionRepository._update_submission_state(conn, submission)
        # 占用批次：全量效果经 migration 12 conn 级 CAS 提交（任何失败回滚本事务
        # 内已写入的实体行，零部分占用）。测试经此叶方法注入事务中途失败。
        self._apply_occupancy_effects_locked(conn, submission, effects)
        self._append_confirmed_forbidden_delete_audit_locked(
            self._database, conn, submission, job, listing, effects
        )

    def _apply_occupancy_effects_locked(
        self,
        conn: sqlite3.Connection,
        submission: Submission,
        effects: tuple[SkuOccupancyEffect, ...],
    ) -> None:
        """在 finalize 事务内按顺序提交整批占用效果（占用写唯一入口）。"""
        for effect in effects:
            _require_assigned(conn, effect.internal_sku)
            _require_account(conn, effect.channel_account_key)
            if effect.kind is OccupancyEffectKind.RELEASE_CONFIRMED_DELETE:
                if (submission.payload.payload_schema_version != "mercado.forbidden-delete.v1"
                        or submission.status is not SubmissionStatus.SUCCEEDED
                        or submission.operation is not SubmissionOperation.UPDATE):
                    raise _conflict("forbidden_delete_release_binding_invalid")
                digest = hashlib.sha256(
                    f"channel-store-forbidden-delete\nsubmission={submission.submission_id}\n"
                    f"sku={effect.internal_sku}\naccount={effect.channel_account_key}".encode("utf-8")
                ).hexdigest()
                change_id = f"occ-{digest}"
                operation_id = f"forbidden-delete:{digest}"
                prior_release = conn.execute(
                    "SELECT status FROM occupancy_change_history WHERE change_id = ?"
                    " AND status = 'succeeded' LIMIT 1", (change_id,),
                ).fetchone()
                if prior_release is None:
                    base = _read_allocation_row(conn, effect.internal_sku,
                                                effect.channel_account_key)
                    old_listing = _load_listing(
                        conn, submission.channel_account_key, submission.listing_key
                    )
                    if base is None or old_listing is None:
                        raise _invalid_state("forbidden_delete_allocation_missing")
                    source_plan = _load_latest_plan_snapshot(conn, old_listing.created_from_plan_id)
                    source_rows = conn.execute(
                        _SUBMISSION_SELECT + " WHERE channel_account_key = ? AND listing_key = ?",
                        (old_listing.channel_account_key, old_listing.listing_key),
                    ).fetchall()
                    source_submissions = tuple(_decode_submission_row(conn, row) for row in source_rows)
                    source = next((row for row in source_submissions
                                   if row.operation is SubmissionOperation.PUBLISH
                                   and row.status is SubmissionStatus.SUCCEEDED
                                   and row.plan_id == old_listing.created_from_plan_id), None)
                    if source is None or source_plan is None:
                        raise _invalid_state("forbidden_delete_allocation_source_missing")
                    source_change_id, _ = _store_occupancy_change_id(
                        source.submission_id, effect.internal_sku, effect.channel_account_key
                    )
                    writer = conn.execute(
                        "SELECT writer_type, writer_id, writer_state FROM channel_allocations"
                        " WHERE internal_sku = ? AND channel_account_key = ?",
                        (effect.internal_sku, effect.channel_account_key),
                    ).fetchone()
                    source_member = next((member for member in source_plan.members
                                          if member.internal_sku == effect.internal_sku), None)
                    if (source_member is None
                            or source_member.required_base_units != effect.base_units
                            or base.confirmed_quantity != effect.base_units
                            or base.unknown_exposure_quantity != 0 or writer is None
                            or str(writer["writer_type"]) != "change"
                            or str(writer["writer_id"]) != source_change_id
                            or str(writer["writer_state"]) != "succeeded"):
                        raise _conflict("forbidden_delete_allocation_changed")
                    validate_release_quantity(base, effect.base_units)
                change, resulting = _store_occupancy_result_locked(
                    conn, change_id=change_id, operation_id=operation_id,
                    internal_sku=effect.internal_sku,
                    channel_account_key=effect.channel_account_key,
                    delta=-effect.base_units, kind=OccupancyEffectKind.CONFIRM,
                )
                self._allocations._commit_change_locked(conn, change, resulting)
                self._apply_link_occupancy_effect_locked(conn, submission, effect)
                continue
            change_id, operation_id = _store_occupancy_change_id(
                submission.submission_id,
                effect.internal_sku,
                effect.channel_account_key,
            )
            change, resulting = _store_occupancy_result_locked(
                conn,
                change_id=change_id,
                operation_id=operation_id,
                internal_sku=effect.internal_sku,
                channel_account_key=effect.channel_account_key,
                delta=effect.base_units,
                kind=effect.kind,
            )
            self._allocations._commit_change_locked(conn, change, resulting)
            self._apply_link_occupancy_effect_locked(conn, submission, effect)

    @staticmethod
    def _apply_link_occupancy_effect_locked(
        conn: sqlite3.Connection,
        submission: Submission,
        effect: SkuOccupancyEffect,
    ) -> None:
        """Persist per-listing-member occupancy alongside the account/SKU aggregate."""
        from commerce_ops.infrastructure.sqlite.packaging_occupancy import (
            apply_packaging_occupancy_effect_locked,
            get_packaging_link_occupancy_locked,
        )

        listing = _load_listing(conn, effect.channel_account_key, submission.listing_key)
        if listing is None or listing.created_from_plan_id is None:
            raise _invalid_state("confirmed_member_source_missing")
        bundle_rows = conn.execute(
            "SELECT 1 FROM fixed_bundle_listing_members WHERE channel_account_key=? AND listing_key=? LIMIT 1",
            (effect.channel_account_key, submission.listing_key),
        ).fetchone()
        if bundle_rows is not None:
            from commerce_ops.infrastructure.sqlite.fixed_bundle_occupancy import (
                apply_fixed_bundle_occupancy_effect_locked,
                inventory_components_for_listing,
            )

            identity = conn.execute(
                _PLAN_IDENTITY_SELECT + " WHERE plan_id = ?",
                (listing.created_from_plan_id,),
            ).fetchone()
            snapshots = conn.execute(
                _PLAN_SNAPSHOT_SELECT
                + " WHERE plan_id = ? AND status = 'confirmed' ORDER BY snapshot_seq",
                (listing.created_from_plan_id,),
            ).fetchall()
            if identity is None or len(snapshots) != 1:
                raise _invalid_state("confirmed_plan_snapshot_ambiguous")
            source_plan = _decode_plan_snapshot(conn, identity, snapshots[0])
            components = tuple(
                row for row in inventory_components_for_listing(source_plan, listing)
                if row.internal_sku == effect.internal_sku and row.is_fixed_bundle
            )
            if not components:
                raise _invalid_state("fixed_bundle_component_identity_mismatch")
            ledger_exists = conn.execute(
                "SELECT 1 FROM fixed_bundle_channel_occupancy WHERE channel_account_key=? AND listing_key=? AND internal_sku=? LIMIT 1",
                (effect.channel_account_key, listing.listing_key, effect.internal_sku),
            ).fetchone()
            if ledger_exists is None and effect.kind is not OccupancyEffectKind.RESERVE:
                # Preserve pre-schema-39 historical occupancy without inventing
                # component attribution during recovery/replay.
                return
            event_kind = {
                OccupancyEffectKind.RESERVE: "reserve",
                OccupancyEffectKind.CONFIRM: "confirm",
                OccupancyEffectKind.CONFIRM_UNKNOWN: "confirm_unknown",
                OccupancyEffectKind.MARK_UNKNOWN: "mark_unknown",
                OccupancyEffectKind.RELEASE_NO_SIDE_EFFECT: "release_no_side_effect",
            }.get(effect.kind)
            if event_kind is None:
                return
            for component in components:
                digest = hashlib.sha256(
                    f"fixed-bundle-channel-occupancy\\nsubmission={submission.submission_id}\\n"
                    f"member={component.member_key}\\nsku={component.internal_sku}\\neffect={event_kind}".encode("utf-8")
                ).hexdigest()
                apply_fixed_bundle_occupancy_effect_locked(
                    conn,
                    effect_id=f"bundle-occ-{digest}",
                    submission_id=submission.submission_id,
                    account_key=effect.channel_account_key,
                    listing_key=listing.listing_key,
                    plan_id=source_plan.plan_id,
                    snapshot_seq=_int_column(snapshots[0], "snapshot_seq"),
                    component=component,
                    effect_kind=event_kind,
                    occurred_at=submission.updated_at,
                )
            return
        listing_members = [
            row for row in listing.members if row.internal_sku == effect.internal_sku
        ]
        if len(listing_members) != 1:
            raise _invalid_state("confirmed_member_identity_mismatch")
        identity = conn.execute(
            _PLAN_IDENTITY_SELECT + " WHERE plan_id = ?",
            (listing.created_from_plan_id,),
        ).fetchone()
        snapshots = conn.execute(
            _PLAN_SNAPSHOT_SELECT
            + " WHERE plan_id = ? AND status = 'confirmed' ORDER BY snapshot_seq",
            (listing.created_from_plan_id,),
        ).fetchall()
        if identity is None or len(snapshots) != 1:
            raise _invalid_state("confirmed_plan_snapshot_ambiguous")
        source_plan = _decode_plan_snapshot(conn, identity, snapshots[0])
        source_members = [
            row for row in source_plan.members if row.internal_sku == effect.internal_sku
        ]
        if (
            len(source_members) != 1
            or source_plan.channel_account_key != effect.channel_account_key
            or source_members[0].effective_seller_sku
            != listing_members[0].effective_seller_sku
            or source_members[0].required_base_units != effect.base_units
        ):
            raise _invalid_state("confirmed_member_identity_mismatch")
        # Schema 36 is additive. A deployment may contain old UNKNOWN or confirmed
        # allocations whose exact source is still in occupancy_change_history but
        # which have no per-link row. Preserve those proven aggregate transitions
        # without inventing a link attribution. Future operations that need to
        # release such unattributed exposure remain blocked by the normal guard.
        link_occupancy = get_packaging_link_occupancy_locked(
            conn,
            account_key=effect.channel_account_key,
            listing_key=listing.listing_key,
            member_key=listing_members[0].member_key,
        )
        if link_occupancy is None and effect.kind is OccupancyEffectKind.CONFIRM_UNKNOWN:
            if _legacy_unknown_transition_is_proven_locked(conn, submission, effect):
                return
        if link_occupancy is None and effect.kind is OccupancyEffectKind.RELEASE_CONFIRMED_DELETE:
            if _legacy_forbidden_delete_release_is_proven_locked(
                conn, submission, effect, listing, source_plan, source_members[0]
            ):
                return
        digest = hashlib.sha256(
            f"channel-link-occupancy\nsubmission={submission.submission_id}\n"
            f"account={effect.channel_account_key}\nlisting={listing.listing_key}\n"
            f"member={listing_members[0].member_key}\nsku={effect.internal_sku}\n".encode("utf-8")
        ).hexdigest()
        kind = (
            "RELEASE_CONFIRMED"
            if effect.kind is OccupancyEffectKind.RELEASE_CONFIRMED_DELETE
            else "RELEASE_UNKNOWN"
            if effect.kind is OccupancyEffectKind.RELEASE_NO_SIDE_EFFECT
            else "RESERVE_UNKNOWN"
            if effect.kind is OccupancyEffectKind.RESERVE
            else effect.kind.name
        )
        apply_packaging_occupancy_effect_locked(
            conn,
            effect_id=f"link-occ-{digest}",
            account_key=effect.channel_account_key,
            listing_key=listing.listing_key,
            member_key=listing_members[0].member_key,
            internal_sku=effect.internal_sku,
            packaging_id=source_plan.packaging_id,
            plan_id=source_plan.plan_id,
            snapshot_seq=_int_column(snapshots[0], "snapshot_seq"),
            units_per_sale=source_members[0].units_per_sale,
            effect_kind=kind,
            base_units=effect.base_units,
            occurred_at=submission.updated_at,
        )

    def catalog_publication_summary_rows(self):
        """Read only publication summary fields; never decode frozen payload JSON."""
        conn=self._database.connect()
        try:
            _require_schema(conn)
            accounts=[dict(r) for r in conn.execute("SELECT channel_account_key,channel,display_name FROM channel_accounts ORDER BY channel,channel_account_key")]
            plans=[dict(r) for r in conn.execute("SELECT p.plan_id,p.channel_account_key,p.product_key,p.channel,s.status FROM listing_plans p LEFT JOIN listing_plan_snapshots s ON s.plan_id=p.plan_id AND s.snapshot_seq=(SELECT MAX(x.snapshot_seq) FROM listing_plan_snapshots x WHERE x.plan_id=p.plan_id) ORDER BY p.plan_id")]
            listings=[dict(r) for r in conn.execute("SELECT channel_account_key,listing_key,channel,product_key,created_from_plan_id,external_listing_id FROM channel_listings")]
            submissions=[dict(r) for r in conn.execute("SELECT channel_account_key,channel,listing_key,plan_id,status FROM submissions")]
            associations=[dict(r) for r in conn.execute("SELECT a.channel_account_key,c.channel,a.product_key,a.external_listing_id FROM external_listing_associations a JOIN channel_accounts c USING(channel_account_key)")]
            return {"accounts":accounts,"plans":plans,"listings":listings,"submissions":submissions,"associations":associations}
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally: conn.close()
