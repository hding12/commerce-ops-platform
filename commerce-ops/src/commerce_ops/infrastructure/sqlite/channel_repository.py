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

from commerce_ops.application.channel import (
    HTTP_HEADER_ALLOWLIST,
    AttemptKind,
    AttemptOutcome,
    BodySnapshotKind,
    Channel,
    ChannelAccount,
    ChannelError,
    ChannelListing,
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
from commerce_ops.application.channel.exchange import parse_body_snapshot_kind
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    InvalidArgumentError,
    InvalidStateError,
)

from ._time import decode_datetime, encode_datetime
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
                changed = {
                    field.name for field in dataclasses.fields(ChannelAccount)
                    if getattr(previous, field.name) != getattr(current, field.name)
                }
                illegal = changed - set(_ACCOUNT_MUTABLE)
                if illegal:
                    raise _conflict("account_identity_changed")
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
    " currency, set_by, occurred_at, note FROM channel_price_records"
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
                    + " ORDER BY price_record_seq DESC LIMIT 1",
                    (record.channel_account_key, record.internal_sku),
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
                conn.execute(
                    "INSERT INTO channel_price_records"
                    " (channel_account_key, channel, internal_sku, price_record_seq,"
                    "  amount, currency, set_by, occurred_at, note)"
                    " VALUES (?, ?, ?, ?, ?, 'CLP', ?, ?, ?)",
                    (
                        record.channel_account_key,
                        record.channel.value,
                        record.internal_sku,
                        next_seq,
                        record.amount,
                        record.set_by,
                        encode_datetime(record.occurred_at),
                        record.note,
                    ),
                )
                inserted = conn.execute(
                    _PRICE_SELECT
                    + " WHERE channel_account_key = ? AND internal_sku = ?"
                    + " AND price_record_seq = ?",
                    (record.channel_account_key, record.internal_sku, next_seq),
                ).fetchone()
                if inserted is None:
                    raise _corrupt_record()
                return _decode_price_row(inserted)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def current(
        self, channel_account_key: object, internal_sku: object
    ) -> ChannelPriceRecord | None:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        sku = _clean_key(internal_sku, field="internal_sku")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _PRICE_SELECT
                + " WHERE channel_account_key = ? AND internal_sku = ?"
                + " ORDER BY price_record_seq DESC LIMIT 1",
                (account_key, sku),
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
    ) -> Sequence[ChannelPriceRecord]:
        """升序返回 (account, sku) 完整售价历史；limit 返回最近 N 条（仍升序）。"""
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        sku = _clean_key(internal_sku, field="internal_sku")
        cleaned_limit: int | None = None
        if limit is not None:
            cleaned_limit = _clean_limit(limit)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            base = _PRICE_SELECT + " WHERE channel_account_key = ? AND internal_sku = ?"
            if cleaned_limit is None:
                rows = conn.execute(base + _PRICE_ORDER, (account_key, sku)).fetchall()
            else:
                rows = conn.execute(
                    base + " ORDER BY price_record_seq DESC LIMIT ?",
                    (account_key, sku, cleaned_limit),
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
    " canceled_at FROM listing_plan_snapshots"
)

_PLAN_MEMBER_SELECT = (
    "SELECT plan_id, snapshot_seq, member_ordinal, internal_sku, variant_key,"
    " price_clp, publish_quantity, units_per_sale, seller_sku"
    " FROM listing_plan_members"
)


def _content_doc(content: ListingContent) -> dict[str, object]:
    return {
        "category_id": content.category_id,
        "title": content.title,
        "description": content.description,
        "attributes": dict(content.attributes),
        "catalog_snapshot_hash": content.catalog_snapshot_hash,
    }


def _decode_content_doc(doc: object) -> ListingContent:
    mapping = _doc_mapping(doc, field="content")
    if not isinstance(mapping, dict):
        _fail()
    for key in ("category_id", "title", "description"):
        if key not in mapping or not isinstance(mapping[key], str):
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
    return ListingContent(
        category_id=mapping["category_id"],
        title=mapping["title"],
        description=mapping["description"],
        attributes=attributes,
        catalog_snapshot_hash=catalog_hash,
    )


def _validation_doc(validation: PlanValidation) -> list[dict[str, object]]:
    return [
        {
            "check": check.check,
            "ok": check.ok,
            "checked_at": _ts_doc(check.checked_at),
            "message": check.message,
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
    conn: sqlite3.Connection, plan_id: str, snapshot_seq: int
) -> tuple[PlanMember, ...]:
    rows = conn.execute(
        _PLAN_MEMBER_SELECT
        + " WHERE plan_id = ? AND snapshot_seq = ? ORDER BY member_ordinal",
        (plan_id, snapshot_seq),
    ).fetchall()
    members: list[PlanMember] = []
    seen: set[str] = set()
    for row in rows:
        member = _decode_plan_member_row(row)
        if member.internal_sku in seen:
            raise _corrupt_record()
        seen.add(member.internal_sku)
        members.append(member)
    return tuple(members)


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
        return ListingPlan(
            plan_id=plan_id,
            channel=parse_channel(_canonical_text(identity, "channel")),
            channel_account_key=_canonical_token(identity, "channel_account_key"),
            product_key=_canonical_token(identity, "product_key"),
            source_revision_id=_canonical_token(identity, "source_revision_id"),
            listing_mode=parse_listing_mode(_canonical_text(identity, "listing_mode")),
            members=_load_plan_members(conn, plan_id, snapshot_seq),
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
        payload = plan.frozen_payload
        conn.execute(
            "INSERT INTO listing_plan_snapshots"
            " (plan_id, snapshot_seq, status, stale, stale_reasons_json,"
            "  content_json, account_config_json, hero_version_refs_json,"
            "  validation_json, updated_at, frozen_payload_bytes,"
            "  frozen_payload_sha256, payload_schema_version, payload_frozen_at,"
            "  confirmed_by, confirmed_at, canceled_reason, canceled_by, canceled_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                plan.plan_id,
                snapshot_seq,
                plan.status.value,
                1 if plan.stale else 0,
                _doc_text(_string_list_doc(plan.stale_reasons)),
                _doc_text(_content_doc(plan.content)),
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
            ),
        )
        for ordinal, member in enumerate(plan.members, start=1):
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




def _decode_listing_row(conn: sqlite3.Connection, row: sqlite3.Row) -> ChannelListing:
    try:
        account_key = _canonical_token(row, "channel_account_key")
        listing_key = _canonical_token(row, "listing_key")
        member_rows = conn.execute(
            _LISTING_MEMBER_SELECT
            + " WHERE channel_account_key = ? AND listing_key = ?"
            + " ORDER BY member_key",
            (account_key, listing_key),
        ).fetchall()
        members = _ListingMembers.decode(member_rows)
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
                _require_account(conn, listing.channel_account_key)
                _require_plan_exists(conn, listing.created_from_plan_id)
                _require_product(conn, listing.product_key)
                _require_revision(conn, listing.product_key, listing.source_revision_id)
                for member in listing.members:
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
                    conn.execute(
                        "UPDATE channel_listing_members SET external_variant_id = ?"
                        " WHERE channel_account_key = ? AND listing_key = ?"
                        " AND member_key = ?",
                        (
                            member.external_variant_id,
                            current.channel_account_key,
                            current.listing_key,
                            member.member_key,
                        ),
                    )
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

    def list_by_account(self, channel_account_key: object) -> Sequence[ChannelListing]:
        account_key = _clean_key(channel_account_key, field="channel_account_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            rows = conn.execute(
                _LISTING_SELECT
                + " WHERE channel_account_key = ? ORDER BY created_at, listing_key",
                (account_key,),
            ).fetchall()
            return tuple(_decode_listing_row(conn, row) for row in rows)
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


def _decode_snapshot_row(row: sqlite3.Row) -> ObservedSnapshot:
    try:
        values_doc = _doc_column(row, "values_json")
        values = _doc_mapping(values_doc, field="values")
        _ensure_no_sensitive_keys(values, field="values")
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
