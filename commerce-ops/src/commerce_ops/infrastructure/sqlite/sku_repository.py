"""SQLiteSkuRegistryRepository 实现（S2-02C）。

实现 S2-02A ``application.product.SkuRegistryPort``（``allocate_batch`` 与三个严格
只读查询），在 migration 4 ``create-sku-registry`` 冻结的三张表之上落地：

- 首次分配在一个 ``SQLiteDatabase.transaction``（``BEGIN IMMEDIATE``）内完成：
  检查 product_id/product_key 未分配 → 原子递增对应 product_type_key 计数器（先读
  后写，行缺失则 INSERT 起始序号 1）→ 逐 Variant 只经 S2-02A ``build_internal_sku``
  生成 internal_sku（不解析 SKU、不静默修正）→ INSERT Product allocation 与全部
  Variant assignment；任一步失败（含批内重复 internal_sku、已有 Product、key/id
  冲突、数据库唯一约束冲突）整体回滚，计数器也不留空号。
- 构造依赖注入：``SQLiteDatabase`` + 显式 timezone-aware clock callable + 无参数
  fail-closed ``write_guard`` callable。**每次 ``allocate_batch`` 先调用
  ``write_guard`` 恰好一次**：被拒时原异常原样传播，不调用 clock、不打开写事务、
  数据库零变化；通过后 clock 恰好调用一次，同一 Product 的全部 assignment 共享该
  ``assigned_at``（同一 Product 的全部 Variant 亦共享同一 product_number）。
  Repository 不读环境变量、不自行读取系统状态（真实门禁由上层注入）。
- 读取（``get_by_internal_sku`` / ``get_by_variant(product_key, variant_key)`` /
  ``get_product_allocation``）为**无写事务**的只读查询；不存在返回 None。internal_sku
  一律按不透明键精确查找，不解析。从数据库重建 DTO 时任何损坏/篡改行 fail-closed
  为稳定 ``ConfigurationError``（reason ``corrupt_stored_record``），不回显行值；
  存储层 sqlite3 故障映射为稳定 ``ConfigurationError``（reason ``storage_failure``），
  原始异常只保留为 ``__cause__``。
- ``basis_json`` 以**稳定紧凑键排序 JSON**（``json.dumps(..., sort_keys=True,
  separators=(",", ":"))``）保存完整 ``SkuGenerationBasis``；读取做严格解码（拒绝
  重复键/非有限常量/非规范空白/非规范键集/乱序），再经 DTO 构造器双重校验。

不提供 update/delete/reuse/parse；不修改 migration 4、SQLiteDatabase、Mutation UoW、
全局写锁或 Application 合同。本仓库的 standalone 事务为基础设施能力；最终
Product/Revision/SKU/Journal/Audit 同事务组合留给后续 UoW 集成任务。

本模块只用标准库 ``sqlite3``/``json`` 与既有 Application DTO / Protocol。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
)
from commerce_ops.application.product import (
    SkuAllocationRequest,
    SkuAllocationResult,
    SkuAssignment,
    SkuGenerationBasis,
    build_internal_sku,
)

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

# ---------------------------------------------------------------- 表名 / 稳定错误

_SKU_TABLES = ("sku_counters", "sku_product_allocations", "sku_assignments")

_BASIS_FIELDS = ("style_key", "color", "size", "style_code", "color_code", "size_code")

# 读行文本列（identity token / 时间 / basis 均要求规范文本，无首尾空白、非空）。
_ASSIGNMENT_TEXT_COLUMNS = (
    "internal_sku",
    "product_id",
    "variant_id",
    "variant_key",
    "basis_json",
    "assigned_at",
    "product_key",
    "product_type_key",
    "category_code",
)


def _schema_not_initialized() -> CommerceOpsError:
    return CommerceOpsError(
        "database schema is not initialized; run migrate() first",
        code=ErrorCode.CONFIGURATION,
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    return ConfigurationError(
        "sku registry storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    return ConfigurationError(
        "a stored sku registry record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _clock_configuration_error(reason: str) -> ConfigurationError:
    return ConfigurationError(
        "the sku registry clock is not usable",
        details={"reason": reason},
    )


def _require_schema(conn: sqlite3.Connection) -> None:
    """写/读前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    placeholders = ", ".join("?" for _ in (*_SKU_TABLES, "schema_migrations"))
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        f" AND name IN ({placeholders})",
        (*_SKU_TABLES, "schema_migrations"),
    ).fetchone()
    if int(row[0]) != len(_SKU_TABLES) + 1:
        raise _schema_not_initialized()


# ---------------------------------------------------------------- 查询键清洗


def _clean_identity_token(value: object, *, field: str) -> str:
    """产品/Variant 查询身份：非空字符串，拒绝控制字符（与既有 Repository 约定一致）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a non-empty string",
            details={"field": field, "reason": "invalid_type"},
        )
    stripped = value.strip()
    if not stripped:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        raise InvalidArgumentError(
            f"{field} must not contain control characters",
            details={"field": field, "reason": "control_characters"},
        )
    return stripped


def _clean_sku_key(value: object) -> str:
    """internal_sku 查询键：不透明键，拒绝空白与控制字符（键字符集不含空白）。"""
    cleaned = _clean_identity_token(value, field="internal_sku")
    if any(ch.isspace() for ch in cleaned):
        raise InvalidArgumentError(
            "internal_sku must not contain whitespace",
            details={"field": "internal_sku", "reason": "whitespace"},
        )
    return cleaned


# ---------------------------------------------------------------- basis_json


def _encode_basis(basis: SkuGenerationBasis) -> str:
    """稳定紧凑键排序 JSON（与读取侧规范校验同一编码，ASCII 转义确定性）。"""
    return json.dumps(asdict(basis), sort_keys=True, separators=(",", ":"))


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in stored basis")
        result[key] = value
    return result


def _reject_json_nonfinite(value: str) -> None:
    raise ValueError("non-finite constant in stored basis")


def _decode_basis(text: object) -> SkuGenerationBasis:
    """严格解码存储的 basis_json；任何非规范形态抛 ValueError/InvalidArgumentError
    （调用方统一转换为 fail-closed 的 ConfigurationError）。

    覆盖：JSON 形状（必须为 object）、重复键、非有限常量、键集/值语义（DTO 构造器
    二次校验）与规范紧凑键排序编码（一次 ``_encode_basis`` 再编码比较）。
    """
    if not isinstance(text, str) or not text or text != text.strip():
        raise ValueError("non-canonical stored basis text")
    try:
        parsed = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_nonfinite,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid stored basis json") from exc
    if not isinstance(parsed, dict):
        raise ValueError("stored basis must be a json object")
    try:
        basis = SkuGenerationBasis(
            style_key=parsed.get("style_key"),
            color=parsed.get("color"),
            size=parsed.get("size"),
            style_code=parsed.get("style_code"),
            color_code=parsed.get("color_code"),
            size_code=parsed.get("size_code"),
        )
    except InvalidArgumentError as exc:
        raise ValueError("stored basis violates sku generation semantics") from exc
    if _encode_basis(basis) != text:
        raise ValueError("non-canonical stored basis encoding")
    return basis


# ---------------------------------------------------------------- 行 <-> DTO


def _require_text_column(row: sqlite3.Row, column: str) -> str:
    """文本列：非空、无首尾空白（存储规范值；带首尾空白即篡改/损坏）。"""
    value = row[column]
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("invalid stored text")
    return value


def _require_int_column(row: sqlite3.Row, column: str) -> int:
    """整数列：真 int（拒绝 bool/浮点/文本），调用方再校验范围语义。"""
    value = row[column]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("invalid stored integer")
    return value


def _legacy_bool(value: int) -> bool:
    if value not in (0, 1):
        raise ValueError("invalid stored legacy marker")
    return value == 1


def _decode_assignment_row(row: sqlite3.Row) -> SkuAssignment:
    """把 sku_assignments ⋈ sku_product_allocations 行严格解码回 SkuAssignment。

    内容损坏/篡改（含 internal_sku 与 basis/编号派生不一致）fail-closed：抛稳定
    ConfigurationError（reason ``corrupt_stored_record``），不猜测、不静默归一化，
    公开输出不回显行值。
    """
    try:
        for column in _ASSIGNMENT_TEXT_COLUMNS:
            _require_text_column(row, column)
        product_number = _require_int_column(row, "product_number")
        if product_number < 1:
            raise ValueError("invalid stored product_number")
        variant_legacy = _legacy_bool(
            _require_int_column(row, "variant_legacy_key")
        )
        product_legacy = _legacy_bool(
            _require_int_column(row, "product_legacy_key")
        )
        basis = _decode_basis(row["basis_json"])
        assigned_at = decode_datetime(_require_text_column(row, "assigned_at"))
        return SkuAssignment(
            internal_sku=_require_text_column(row, "internal_sku"),
            product_id=_require_text_column(row, "product_id"),
            product_key=_require_text_column(row, "product_key"),
            product_type_key=_require_text_column(row, "product_type_key"),
            variant_id=_require_text_column(row, "variant_id"),
            variant_key=_require_text_column(row, "variant_key"),
            category_code=_require_text_column(row, "category_code"),
            product_number=product_number,
            basis=basis,
            product_legacy_key=product_legacy,
            variant_legacy_key=variant_legacy,
            assigned_at=assigned_at,
        )
    except (TypeError, ValueError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


def _decode_allocation(rows: list[sqlite3.Row]) -> SkuAllocationResult:
    """把同 Product 的整批 assignment 行解码为 SkuAllocationResult。

    行数必须非空（Product allocation 存在但零 assignment 属损坏半态）；Product 级
    交叉校验由 ``SkuAllocationResult`` 构造器完成，任何不一致/损坏行 fail-closed。
    """
    if not rows:
        raise _corrupt_record()
    try:
        assignments = tuple(_decode_assignment_row(row) for row in rows)
        first = assignments[0]
        return SkuAllocationResult(
            product_id=first.product_id,
            product_key=first.product_key,
            product_type_key=first.product_type_key,
            category_code=first.category_code,
            product_number=first.product_number,
            product_legacy_key=first.product_legacy_key,
            assignments=assignments,
            _allow_mixed_assigned_at=True,
        )
    except ConfigurationError:
        raise
    except (TypeError, ValueError, InvalidArgumentError) as exc:
        raise _corrupt_record() from exc


# 读取 SELECT：assignment ⋈ allocation（LEFT JOIN 便于探测孤儿 assignment）。
_READ_SELECT = (
    "SELECT a.internal_sku, a.product_id, a.variant_id, a.variant_key,"
    " a.variant_legacy_key, a.basis_json, a.created_at AS assigned_at,"
    " p.product_key, p.product_type_key, p.category_code, p.product_number,"
    " p.legacy_key AS product_legacy_key"
    " FROM sku_assignments AS a"
    " LEFT JOIN sku_product_allocations AS p ON p.product_id = a.product_id"
)


# ---------------------------------------------------------------- Repository

# ----------------------------------------------------------------
# 同连接/同事务可复用 SKU 分配内部函数（S2-04C2）
#
# 本组函数假定调用方已持有 **BEGIN IMMEDIATE** 事务（``SQLiteDatabase.transaction``
# 已进入且尚未提交/回滚）并已校验 sku 表 schema；把「未分配检查 → 品类计数器原子
# 递增 → 生成 SKU → 插入 Product allocation 与全部 Variant assignment」收敛为可在
# SQLiteSkuRegistryRepository（standalone）与 SQLiteMutationUnitOfWork
# （finalize_product_success / resume_success）之间复用的实现，保证两者在同一
# 连接/同一事务内分配行为逐字节一致。
# ----------------------------------------------------------------


def require_not_allocated_on_connection(
    conn: sqlite3.Connection, request: SkuAllocationRequest
) -> None:
    """首次 Apply 语义：product_key 与 product_id 均必须未分配（同连接探测）。"""
    row = conn.execute(
        "SELECT 1 FROM sku_product_allocations WHERE product_key = ? OR product_id = ?"
        " LIMIT 1",
        (request.product_key, request.product_id),
    ).fetchone()
    if row is not None:
        raise ConflictError(
            "this product is already allocated",
            details={"reason": "product_already_allocated"},
        )


def reserve_product_number_on_connection(
    conn: sqlite3.Connection, product_type_key: str, encoded_ts: str
) -> int:
    """品类计数器原子递增并返回新的 product_number（行缺失起始于 1）。

    读写都在调用方 BEGIN IMMEDIATE 事务内（写锁自事务开始即持有），因此两个并发
    同品类分配在数据库层串行化，各自读到已提交的最新计数、无空号。计数器行损坏
    （非整数/负数，理论不可达）fail-closed 为 ConfigurationError。
    """
    row = conn.execute(
        "SELECT last_product_number FROM sku_counters WHERE product_type_key = ?",
        (product_type_key,),
    ).fetchone()
    if row is None:
        number = 1
        conn.execute(
            "INSERT INTO sku_counters (product_type_key, last_product_number, updated_at)"
            " VALUES (?, ?, ?)",
            (product_type_key, number, encoded_ts),
        )
        return number
    last = row["last_product_number"]
    if isinstance(last, bool) or not isinstance(last, int) or last < 0:
        raise _corrupt_record()
    number = last + 1
    conn.execute(
        "UPDATE sku_counters SET last_product_number = ?, updated_at = ?"
        " WHERE product_type_key = ?",
        (number, encoded_ts, product_type_key),
    )
    return number


def insert_allocation_on_connection(
    conn: sqlite3.Connection,
    request: SkuAllocationRequest,
    product_number: int,
    encoded_ts: str,
) -> None:
    conn.execute(
        "INSERT INTO sku_product_allocations (product_id, product_key, product_type_key,"
        " category_code, product_number, legacy_key, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            request.product_id,
            request.product_key,
            request.product_type_key,
            request.category_code,
            product_number,
            1 if request.product_legacy_key else 0,
            encoded_ts,
        ),
    )


def insert_assignment_on_connection(
    conn: sqlite3.Connection, assignment: SkuAssignment, encoded_ts: str
) -> None:
    conn.execute(
        "INSERT INTO sku_assignments (internal_sku, product_id, variant_id, variant_key,"
        " variant_legacy_key, basis_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            assignment.internal_sku,
            assignment.product_id,
            assignment.variant_id,
            assignment.variant_key,
            1 if assignment.variant_legacy_key else 0,
            _encode_basis(assignment.basis),
            encoded_ts,
        ),
    )


def allocate_batch_in_transaction(
    conn: sqlite3.Connection,
    request: SkuAllocationRequest,
    assigned_at: datetime,
) -> SkuAllocationResult:
    """在调用方已持有的 BEGIN IMMEDIATE 事务内完成一次首次分配并返回结果。

    顺序固定：未分配检查 → 品类计数器原子递增（``reserve_product_number_on_connection``）
    → 逐 Variant 经 ``build_internal_sku`` 生成 internal_sku（不解析 SKU）→ 批内
    重复 internal_sku 拒绝 → 插入 Product allocation 与全部 Variant assignment。
    任一步失败整体回滚（含计数器，不留空号）；已分配 / 批内重复等语义冲突抛不回显
    输入/SQL/路径的 ``ConflictError``。``assigned_at`` 为显式 timezone-aware
    datetime（同一 Product 全部 assignment 共享，并写入 allocation/assignment 行）。
    """
    encoded_ts = encode_datetime(assigned_at)
    require_not_allocated_on_connection(conn, request)
    product_number = reserve_product_number_on_connection(
        conn, request.product_type_key, encoded_ts
    )
    skus = tuple(
        build_internal_sku(request.category_code, product_number, variant.basis)
        for variant in request.variants
    )
    if len(set(skus)) != len(skus):
        raise ConflictError(
            "two variants of one product resolve to the same internal sku",
            details={"reason": "duplicate_internal_sku"},
        )
    assignments = tuple(
        SkuAssignment(
            internal_sku=sku,
            product_id=request.product_id,
            product_key=request.product_key,
            product_type_key=request.product_type_key,
            variant_id=variant.variant_id,
            variant_key=variant.variant_key,
            category_code=request.category_code,
            product_number=product_number,
            basis=variant.basis,
            product_legacy_key=request.product_legacy_key,
            variant_legacy_key=variant.variant_legacy_key,
            assigned_at=assigned_at,
        )
        for sku, variant in zip(skus, request.variants)
    )
    result = SkuAllocationResult(
        product_id=request.product_id,
        product_key=request.product_key,
        product_type_key=request.product_type_key,
        category_code=request.category_code,
        product_number=product_number,
        product_legacy_key=request.product_legacy_key,
        assignments=assignments,
    )
    insert_allocation_on_connection(conn, request, product_number, encoded_ts)
    for assignment in assignments:
        insert_assignment_on_connection(conn, assignment, encoded_ts)
    return result


def expected_internal_skus_on_connection(
    conn: sqlite3.Connection, request: SkuAllocationRequest
) -> tuple[str, ...]:
    """事务已回滚后确定性重建本次分配**会尝试写入**的 internal_sku 集合。

    IntegrityError 分类需要知道哪些 internal_sku 参与了失败写入；由于计数器随事务
    回滚，``last_product_number + 1``（行缺失起始 1）即本次尝试分配的编号，据此
    重建 expected SKU 只读探测集（不写数据库）。只在冲突分类路径调用。
    """
    row = conn.execute(
        "SELECT last_product_number FROM sku_counters WHERE product_type_key = ?",
        (request.product_type_key,),
    ).fetchone()
    if row is None or not isinstance(row["last_product_number"], int) or isinstance(
        row["last_product_number"], bool
    ) or int(row["last_product_number"]) < 0:
        number = 1
    else:
        number = int(row["last_product_number"]) + 1
    return tuple(
        build_internal_sku(request.category_code, number, variant.basis)
        for variant in request.variants
    )


def fetch_allocation_on_connection(
    conn: sqlite3.Connection, product_key: str
) -> SkuAllocationResult | None:
    """同连接读取某 Product 的整批分配（恢复冲突判定 / 幂等核对用只读）。

    与 ``get_product_allocation`` 语义一致（行序 = 插入序）；Product allocation 存在
    但零 assignment（损坏半态）或损坏行 fail-closed。
    """
    allocation = conn.execute(
        "SELECT 1 FROM sku_product_allocations WHERE product_key = ? LIMIT 1",
        (product_key,),
    ).fetchone()
    if allocation is None:
        return None
    rows = conn.execute(
        _READ_SELECT + " WHERE p.product_key = ? ORDER BY a.rowid", (product_key,)
    ).fetchall()
    return _decode_allocation(list(rows))


def allocate_additions_in_transaction(
    conn: sqlite3.Connection,
    request: SkuAllocationRequest,
    assigned_at: datetime,
) -> SkuAllocationResult:
    """追加 Variant；保留既有 Product allocation 与 product_number。

    该路径故意不调用 ``allocate_batch_in_transaction``：结构 mutation 只能向
    已有 Product 追加 SKU，不能重建首批分配，也不能推进品类计数器。
    """
    encoded_ts = encode_datetime(assigned_at)
    row = conn.execute(
        "SELECT product_id, product_key, product_type_key, category_code, product_number,"
        "legacy_key FROM sku_product_allocations WHERE product_key = ?",
        (request.product_key,),
    ).fetchone()
    if row is None:
        raise ConflictError(
            "the product has no existing sku allocation",
            details={"reason": "product_allocation_missing"},
        )
    if tuple(row[k] for k in ("product_id", "product_key", "product_type_key", "category_code")) != (
        request.product_id, request.product_key, request.product_type_key, request.category_code
        ):
        raise ConflictError(
            "the product sku allocation does not match the mutation",
            details={"reason": "product_allocation_mismatch"},
        )
    if row["legacy_key"] not in (0, 1):
        raise _corrupt_record()
    if bool(row["legacy_key"]) != request.product_legacy_key:
        raise ConflictError(
            "the product sku allocation legacy marker does not match the mutation",
            details={"reason": "product_allocation_mismatch"},
        )
    product_number = row["product_number"]
    if isinstance(product_number, bool) or not isinstance(product_number, int) or product_number < 1:
        raise _corrupt_record()
    existing = conn.execute(
        "SELECT variant_id, variant_key, internal_sku FROM sku_assignments WHERE product_id = ?",
        (request.product_id,),
    ).fetchall()
    existing_ids = {item["variant_id"] for item in existing}
    existing_keys = {item["variant_key"] for item in existing}
    skus = tuple(build_internal_sku(request.category_code, product_number, item.basis) for item in request.variants)
    if len(set(skus)) != len(skus):
        raise ConflictError("two variants resolve to the same internal sku", details={"reason": "duplicate_internal_sku"})
    if any(item.variant_id in existing_ids or item.variant_key in existing_keys for item in request.variants):
        raise ConflictError("a variant is already allocated", details={"reason": "variant_already_allocated"})
    conflicting = conn.execute(
        "SELECT 1 FROM sku_assignments WHERE internal_sku IN (%s) LIMIT 1"
        % ",".join("?" for _ in skus), skus,
    ).fetchone()
    if conflicting is not None:
        raise ConflictError("an internal sku is already allocated", details={"reason": "duplicate_internal_sku"})
    assignments = tuple(
        SkuAssignment(
            internal_sku=sku, product_id=request.product_id, product_key=request.product_key,
            product_type_key=request.product_type_key, variant_id=item.variant_id,
            variant_key=item.variant_key, category_code=request.category_code,
            product_number=product_number, basis=item.basis,
            product_legacy_key=request.product_legacy_key,
            variant_legacy_key=item.variant_legacy_key, assigned_at=assigned_at,
        ) for sku, item in zip(skus, request.variants)
    )
    for assignment in assignments:
        insert_assignment_on_connection(conn, assignment, encoded_ts)
    return SkuAllocationResult(
        product_id=request.product_id, product_key=request.product_key,
        product_type_key=request.product_type_key, category_code=request.category_code,
        product_number=product_number, product_legacy_key=bool(row["legacy_key"]),
        assignments=assignments, _allow_mixed_assigned_at=True,
    )


class SQLiteSkuRegistryRepository:
    """``SkuRegistryPort`` 的 SQLite 实现（S2-02C）。

    依赖注入：``database``（``SQLiteDatabase``）、``clock``（无参 callable，返回
    timezone-aware datetime；分配批次的 ``assigned_at``）与 ``write_guard``
    （无参 fail-closed callable，写门禁）。三者皆由调用方显式提供；本类不读环境
    变量、不自行读取系统状态。写路径每次先调用 ``write_guard`` 恰好一次，通过后
    ``clock`` 恰好一次，随后在单个 ``SQLiteDatabase.transaction``（BEGIN IMMEDIATE）
    内完成首次分配；读路径为无写事务的只读查询。
    """

    def __init__(
        self,
        database: SQLiteDatabase,
        *,
        clock: Callable[[], datetime],
        write_guard: Callable[[], None],
    ) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        if not callable(clock):
            raise TypeError("clock must be a callable returning a timezone-aware datetime")
        if not callable(write_guard):
            raise TypeError("write_guard must be a callable")
        self._database = database
        self._clock = clock
        self._write_guard = write_guard

    # ------------------------------------------------------------ allocate_batch

    def allocate_batch(self, request: SkuAllocationRequest) -> SkuAllocationResult:
        """为一个 Product 的首次 Apply 批量分配全部活动 Variant（一个 batch）。

        顺序固定：先调用注入的 ``write_guard``（恰好一次；被拒则原异常原样传播，
        不读时钟、不开事务、数据库零变化）→ 请求类型校验 → ``clock``（恰好一次，
        全部 assignment 共享同一 ``assigned_at``）→ 单个 BEGIN IMMEDIATE 事务内
        「未分配检查 → 品类计数器原子递增 → 生成 SKU → 插入 allocation 与全部
        assignment」。冲突（已有 Product / product key/id 冲突 / 批内或全局重复
        internal_sku / 数据库唯一约束）统一抛不回显输入/SQL/路径的 ``ConflictError``；
        其他 sqlite3 存储故障映射为稳定 ``ConfigurationError``（``__cause__`` 保留
        原异常）。计数器与 allocation/assignment 任一步失败整体回滚、不留空号。
        """
        # 1) 写门禁：每次 allocate_batch 先调用 write_guard 恰好一次。
        self._write_guard()
        if not isinstance(request, SkuAllocationRequest):
            raise InvalidArgumentError(
                "request must be a validated SkuAllocationRequest",
                details={"field": "request", "reason": "invalid_type"},
            )
        # 2) 显式时钟：门禁通过后恰好调用一次。
        assigned_at = self._read_clock()
        conn: sqlite3.Connection | None = None
        try:
            conn = self._database.connect()
            _require_schema(conn)
            # 3) 单个 BEGIN IMMEDIATE 事务：任一步失败整体回滚（含计数器）。
            with self._database.transaction(conn):
                result = allocate_batch_in_transaction(conn, request, assigned_at)
            return result
        except sqlite3.IntegrityError as exc:
            # 事务已回滚：确定性重建本次分配会尝试写入的 SKU 集用于冲突分类。
            skus = expected_internal_skus_on_connection(conn, request)
            raise self._classify_allocate_conflict(conn, request, skus) from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            if conn is not None:
                conn.close()

    def _read_clock(self) -> datetime:
        """显式时钟读取：非 datetime / naive / 抛错一律 fail-closed（稳定错误）。"""
        try:
            value = self._clock()
        except Exception as exc:
            raise _clock_configuration_error("clock_failure") from exc
        if not isinstance(value, datetime):
            raise _clock_configuration_error("clock_invalid_type")
        if value.tzinfo is None or value.utcoffset() is None:
            raise _clock_configuration_error("clock_naive")
        return value

    def _classify_allocate_conflict(
        self,
        conn: sqlite3.Connection | None,
        request: SkuAllocationRequest,
        skus: tuple[str, ...],
    ) -> ConflictError:
        """事务已回滚后按存在性探测稳定分类（不解析 SQLite 错误文本）。

        探测顺序固定（确定性）：Product allocation（product_key/id）→ 批内任一
        internal_sku 已存在 → 兜底存储冲突。探测读取失败一律按不存在处理（fallback
        conflict，仍为稳定 ConflictError）。
        """
        if conn is not None:
            if self._exists(conn, "sku_product_allocations", "product_key", request.product_key) or self._exists(
                conn, "sku_product_allocations", "product_id", request.product_id
            ):
                return ConflictError(
                    "this product is already allocated",
                    details={"reason": "product_already_allocated"},
                )
            for internal_sku in skus:
                if self._exists(conn, "sku_assignments", "internal_sku", internal_sku):
                    return ConflictError(
                        "an assignment with this internal sku already exists",
                        details={"reason": "duplicate_internal_sku"},
                    )
        return ConflictError(
            "sku allocation conflicted with existing storage state",
            details={"reason": "sku_allocation_conflict"},
        )

    @staticmethod
    def _exists(conn: sqlite3.Connection, table: str, column: str, value: str) -> bool:
        try:
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1", (value,)
            ).fetchone()
            return row is not None
        except sqlite3.Error:
            return False

    # ------------------------------------------------------------ 只读查询

    def get_by_internal_sku(self, internal_sku: object) -> SkuAssignment | None:
        """按不透明 internal_sku 精确取回已分配记录；不存在返回 None（只读查询）。"""
        cleaned = _clean_sku_key(internal_sku)
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _READ_SELECT + " WHERE a.internal_sku = ?", (cleaned,)
            ).fetchone()
            if row is None:
                return None
            self._require_joined_allocation(row)
            return _decode_assignment_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_by_variant(self, product_key: object, variant_key: object) -> SkuAssignment | None:
        """按 product_key + variant_key 取回已分配记录；不存在返回 None（只读查询）。

        variant_key 只在 Product 内唯一，因此读取必须同时给出 Product 身份。
        """
        cleaned_product = _clean_identity_token(product_key, field="product_key")
        cleaned_variant = _clean_identity_token(variant_key, field="variant_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _READ_SELECT + " WHERE p.product_key = ? AND a.variant_key = ?",
                (cleaned_product, cleaned_variant),
            ).fetchone()
            if row is None:
                return None
            self._require_joined_allocation(row)
            return _decode_assignment_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_product_allocation(self, product_key: object) -> SkuAllocationResult | None:
        """取回某 Product 的整批分配；尚未分配时返回 None（只读查询）。

        与 ``allocate_batch`` 返回相同的整批结果形状（行序 = 插入序 = 请求
        variant 序）。Product allocation 存在但零 assignment（损坏半态）fail-closed。
        """
        cleaned = _clean_identity_token(product_key, field="product_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            allocation = conn.execute(
                "SELECT 1 FROM sku_product_allocations WHERE product_key = ? LIMIT 1",
                (cleaned,),
            ).fetchone()
            if allocation is None:
                return None
            rows = conn.execute(
                _READ_SELECT + " WHERE p.product_key = ? ORDER BY a.rowid", (cleaned,)
            ).fetchall()
            return _decode_allocation(list(rows))
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    @staticmethod
    def _require_joined_allocation(row: sqlite3.Row) -> None:
        """孤儿 assignment（LEFT JOIN 未命中 allocation）fail-closed。"""
        if row["product_key"] is None:
            raise _corrupt_record()
