"""SQLiteSkuRegistryRepository（S2-02C）测试。

覆盖：首次分配（默认/命名 Style、可选颜色尺码、STD）在单个 BEGIN IMMEDIATE
事务内完成（Product allocation + 计数器递增 + 全部 Variant assignment，共享
product_number 与同一 assigned_at）；basis_json 稳定紧凑键排序 JSON 保存完整
SkuGenerationBasis；internal_sku 只经 build_internal_sku 生成；读取重开持久化；
write_guard 每次恰好一次、拒绝时不调用 clock 且数据库零变化；clock 恰好一次且
全部 assignment 共享同一 assigned_at；批内重复 internal_sku / 同 Product 重复 /
Product key/id 冲突 / 中途插入失败 → 整体回滚且计数器不留空号；自然扩位；两个
线程同品类分配不同连续号、同 Product 并发仅一方成功；损坏存储行 fail-closed 为
ConfigurationError 且不回显行值；查询键形态校验；公开面不含
update/delete/reuse/parse。

本测试只用 tmp_path / sqlite3 / threading 标准库；不做海量随机或 fuzz，不读取或
创建任何正式数据根、state、secrets 或媒体。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import threading

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.product import (
    SkuAllocationRequest,
    SkuAssignment,
    SkuGenerationBasis,
    SkuRegistryPort,
    SkuVariantRequest,
    build_internal_sku,
)
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, SQLiteSkuRegistryRepository

CATEGORY = "CAL"
PRODUCT_TYPE_KEY = "CALZADO-CALCETIN"
PRODUCT_ID = "p-cal-0001"
PRODUCT_KEY = "cal-0001"
TS = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
TS_DB = "2026-01-01T12:00:00.000000+00:00"

# 期望的确定性紧凑键排序 basis_json（json.dumps(sort_keys=True, separators=(",", ":"))）
_BASIS_JSON_ROJ_42 = (
    '{"color":"rojo","color_code":"ROJ","size":"talla 42","size_code":"42",'
    '"style_code":null,"style_key":"default"}'
)
_BASIS_JSON_DEP_40 = (
    '{"color":"rojo","color_code":"ROJ","size":"talla 40","size_code":"40",'
    '"style_code":"DEP","style_key":"deportivo"}'
)
_BASIS_JSON_STD = (
    '{"color":null,"color_code":null,"size":null,"size_code":null,'
    '"style_code":null,"style_key":"default"}'
)


def _basis(**overrides: object) -> SkuGenerationBasis:
    defaults: dict[str, object] = {
        "style_key": "default",
        "color": "rojo",
        "size": "talla 42",
        "style_code": None,
        "color_code": "ROJ",
        "size_code": "42",
    }
    defaults.update(overrides)
    return SkuGenerationBasis(**defaults)  # type: ignore[arg-type]


def _variant(**overrides: object) -> SkuVariantRequest:
    defaults: dict[str, object] = {
        "variant_id": "v-1",
        "variant_key": "NEGRO-42",
        "basis": _basis(),
        "variant_legacy_key": False,
    }
    defaults.update(overrides)
    return SkuVariantRequest(**defaults)  # type: ignore[arg-type]


def _request(**overrides: object) -> SkuAllocationRequest:
    defaults: dict[str, object] = {
        "product_id": PRODUCT_ID,
        "product_key": PRODUCT_KEY,
        "product_type_key": PRODUCT_TYPE_KEY,
        "category_code": CATEGORY,
        "variants": [_variant()],
        "product_legacy_key": False,
    }
    defaults.update(overrides)
    return SkuAllocationRequest(**defaults)  # type: ignore[arg-type]


class _Guard:
    """记录调用次数的 write_guard；可选在给定次数后抛错。"""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1
        if self.error is not None:
            raise self.error


class _Clock:
    """记录调用次数的 clock；可选推进 / 抛错 / 返回 naive。"""

    def __init__(
        self,
        value: dt.datetime = TS,
        *,
        naive: bool = False,
        error: Exception | None = None,
    ) -> None:
        self.value = value
        self.naive = naive
        self.error = error
        self.calls = 0

    def __call__(self) -> dt.datetime:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.naive:
            return self.value.replace(tzinfo=None)
        return self.value


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "sku.db")


def _migrated(database: SQLiteDatabase) -> None:
    database.migrate()


def _repo(database: SQLiteDatabase, clock: _Clock | None = None, guard: _Guard | None = None) -> SQLiteSkuRegistryRepository:
    return SQLiteSkuRegistryRepository(
        database,
        clock=clock if clock is not None else _Clock(),
        write_guard=guard if guard is not None else _Guard(),
    )


def _select(db_path: str, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _count(db_path: str, table: str) -> int:
    return len(_select(db_path, f"SELECT 1 FROM {table}"))


# =================================================== 结构 / Port


def test_repository_satisfies_sku_registry_port_without_mutation_surface(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    assert isinstance(repo, SkuRegistryPort)
    for forbidden in ("update", "delete", "reuse", "parse"):
        assert not hasattr(repo, forbidden)


def test_constructor_rejects_wrong_dependency_types(db_path) -> None:
    with pytest.raises(TypeError):
        SQLiteSkuRegistryRepository(  # type: ignore[arg-type]
            object(), clock=_Clock(), write_guard=_Guard()
        )
    database = SQLiteDatabase(db_path)
    with pytest.raises(TypeError):
        SQLiteSkuRegistryRepository(database, clock=object(), write_guard=_Guard())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        SQLiteSkuRegistryRepository(database, clock=_Clock(), write_guard=object())  # type: ignore[arg-type]


def test_unmigrated_database_fails_closed(db_path) -> None:
    database = SQLiteDatabase(db_path)
    repo = _repo(database)
    with pytest.raises(CommerceOpsError) as exc_info:
        repo.allocate_batch(_request())
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details == {"reason": "schema_not_initialized"}


# =================================================== 首次分配


def test_first_allocation_default_named_styles_and_optional_dimensions(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    guard, clock = _Guard(), _Clock()
    repo = _repo(database, clock=clock, guard=guard)
    variants = [
        _variant(variant_id="v-std", variant_key="STD", basis=_basis(color=None, color_code=None, size=None, size_code=None)),
        _variant(variant_id="v-negro", variant_key="NEGRO-42", basis=_basis()),
        _variant(variant_id="v-dep", variant_key="DEP-ROJ-40", basis=_basis(style_key="deportivo", style_code="DEP", size="talla 40", size_code="40")),
    ]
    result = repo.allocate_batch(
        _request(variants=variants, product_legacy_key=True)
    )
    assert guard.calls == 1
    assert clock.calls == 1
    assert result.product_id == PRODUCT_ID
    assert result.product_key == PRODUCT_KEY
    assert result.product_number == 1
    assert result.product_legacy_key is True
    assert len(result.assignments) == 3
    assert {assignment.product_number for assignment in result.assignments} == {1}
    assert {assignment.assigned_at for assignment in result.assignments} == {TS}
    generated = {assignment.variant_key: assignment.internal_sku for assignment in result.assignments}
    assert generated == {
        "STD": "CAL-0001-STD",
        "NEGRO-42": "CAL-0001-ROJ-42",
        "DEP-ROJ-40": "CAL-0001-DEP-ROJ-40",
    }
    # 计数器与 allocation / assignment 行全部落库
    assert _select(db_path, "SELECT product_type_key, last_product_number, updated_at FROM sku_counters")[0][:] == (
        PRODUCT_TYPE_KEY,
        1,
        TS_DB,
    )
    allocation = _select(
        db_path,
        "SELECT product_id, product_key, product_type_key, category_code, product_number,"
        " legacy_key, created_at FROM sku_product_allocations",
    )
    assert len(allocation) == 1
    assert allocation[0][:] == (
        PRODUCT_ID,
        PRODUCT_KEY,
        PRODUCT_TYPE_KEY,
        CATEGORY,
        1,
        1,
        TS_DB,
    )
    stored_basis = {
        str(row["variant_key"]): str(row["basis_json"])
        for row in _select(db_path, "SELECT variant_key, basis_json FROM sku_assignments")
    }
    assert stored_basis == {
        "STD": _BASIS_JSON_STD,
        "NEGRO-42": _BASIS_JSON_ROJ_42,
        "DEP-ROJ-40": _BASIS_JSON_DEP_40,
    }
    for row in _select(db_path, "SELECT internal_sku, product_id, variant_legacy_key, created_at FROM sku_assignments"):
        assert row["product_id"] == PRODUCT_ID
        assert row["variant_legacy_key"] == 0
        assert row["created_at"] == TS_DB


def test_assignment_rows_persist_and_survive_reopen(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    first = _repo(database)
    result = first.allocate_batch(
        _request(
            variants=[
                _variant(variant_id="v-1", variant_key="NEGRO-42"),
                _variant(variant_id="v-2", variant_key="DEP-40", basis=_basis(style_key="deportivo", style_code="DEP", size="talla 40", size_code="40"), variant_legacy_key=True),
            ],
            product_legacy_key=True,
        )
    )
    # 重新打开数据库与 Repository：读取与分配结果逐字段一致
    reopened = SQLiteSkuRegistryRepository(
        SQLiteDatabase(db_path),
        clock=_Clock(),
        write_guard=_Guard(),
    )
    assert reopened.get_product_allocation(PRODUCT_KEY) == result
    for assignment in result.assignments:
        assert reopened.get_by_internal_sku(assignment.internal_sku) == assignment
        assert (
            reopened.get_by_variant(PRODUCT_KEY, assignment.variant_key) == assignment
        )
    assert reopened.get_by_internal_sku("CAL-9999-STD") is None
    assert reopened.get_by_variant(PRODUCT_KEY, "NO-SUCH") is None
    assert reopened.get_product_allocation("no-such-product") is None
    assert _count(db_path, "sku_counters") == 1
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 2


def test_get_by_variant_is_scoped_to_product_key(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    repo.allocate_batch(_request())
    other = repo.allocate_batch(
        _request(
            product_id="p-pol-0001",
            product_key="pol-0001",
            product_type_key="POLERAS-ALGODON",
            category_code="POL",
            variants=[
                _variant(variant_id="w-1", variant_key="NEGRO-42"),
                _variant(variant_id="w-2", variant_key="NEGRO-40", basis=_basis(size="talla 40", size_code="40")),
            ],
        )
    )
    # 相同 variant_key 出现在两个 Product 下：读取必须按 product 定位
    own = next(
        assignment
        for assignment in other.assignments
        if assignment.variant_key == "NEGRO-42"
    )
    assert repo.get_by_variant(PRODUCT_KEY, "NEGRO-42") is not None
    assert repo.get_by_variant(PRODUCT_KEY, "NEGRO-42").internal_sku == "CAL-0001-ROJ-42"  # type: ignore[union-attr]
    assert repo.get_by_variant("pol-0001", "NEGRO-42") == own
    assert own.internal_sku == "POL-0001-ROJ-42"


def test_unicode_basis_facts_round_trip(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    fact_color = "Negro mate über"
    fact_size = "Talla única"
    repo.allocate_batch(
        _request(
            variants=[
                _variant(
                    variant_id="v-1",
                    variant_key="UNICO",
                    basis=_basis(color=fact_color, size=fact_size),
                )
            ]
        )
    )
    assignment = repo.get_by_internal_sku("CAL-0001-ROJ-42")
    assert assignment is not None
    assert assignment.basis.color == fact_color
    assert assignment.basis.size == fact_size
    assert assignment.basis.color_code == "ROJ"
    # 事实值永不进入 SKU
    assert "über" not in assignment.internal_sku


# =================================================== 门禁 / 时钟


def test_write_guard_rejection_skips_clock_and_database(db_path) -> None:
    denied = InvalidStateError("writes are disabled", details={"reason": "maintenance_read_only"})
    guard = _Guard(error=denied)
    clock = _Clock()
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database, clock=clock, guard=guard)
    with pytest.raises(InvalidStateError) as exc_info:
        repo.allocate_batch(_request())
    assert exc_info.value is denied  # 原异常原样传播，不被改写
    assert guard.calls == 1
    assert clock.calls == 0
    assert _count(db_path, "sku_counters") == 0
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "sku_assignments") == 0


def test_write_guard_permission_denied_propagates_unchanged(db_path) -> None:
    denied = PermissionDeniedError(
        "operation is not allowed in maintenance read-only mode",
        details={"reason": "maintenance_read_only"},
    )
    database = SQLiteDatabase(db_path)
    repo = _repo(database, guard=_Guard(error=denied))
    with pytest.raises(PermissionDeniedError) as exc_info:
        repo.allocate_batch(_request())
    assert exc_info.value is denied
    assert not os.path.exists(db_path)  # 未打开写连接：文件都不创建


def test_write_guard_and_clock_called_exactly_once_per_allocation(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    guard, clock = _Guard(), _Clock()
    repo = _repo(database, clock=clock, guard=guard)
    repo.allocate_batch(_request())
    repo.allocate_batch(_request(product_id="p-2", product_key="cal-0002"))
    assert guard.calls == 2
    assert clock.calls == 2


def test_clock_failure_fails_closed_before_any_write(db_path) -> None:
    database = SQLiteDatabase(db_path)
    repo = _repo(database, clock=_Clock(error=RuntimeError("boom")), guard=_Guard())
    with pytest.raises(ConfigurationError) as exc_info:
        repo.allocate_batch(_request())
    assert exc_info.value.details == {"reason": "clock_failure"}
    assert not os.path.exists(db_path)


def test_naive_clock_fails_closed(db_path) -> None:
    database = SQLiteDatabase(db_path)
    repo = _repo(database, clock=_Clock(naive=True), guard=_Guard())
    with pytest.raises(ConfigurationError) as exc_info:
        repo.allocate_batch(_request())
    assert exc_info.value.details == {"reason": "clock_naive"}
    assert not os.path.exists(db_path)


def test_invalid_request_type_rejected_without_clock_or_writes(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    guard, clock = _Guard(), _Clock()
    repo = _repo(database, clock=clock, guard=guard)
    with pytest.raises(InvalidArgumentError) as exc_info:
        repo.allocate_batch("not a request")  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "request", "reason": "invalid_type"}
    assert guard.calls == 1
    assert clock.calls == 0
    assert _count(db_path, "sku_counters") == 0


def test_non_utc_aware_clock_shares_instant_across_assignments_and_reads(db_path) -> None:
    local = dt.datetime(2026, 1, 1, 14, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=2)))
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database, clock=_Clock(local))
    result = repo.allocate_batch(_request())
    assert {assignment.assigned_at for assignment in result.assignments} == {local}
    assert repo.get_product_allocation(PRODUCT_KEY) == result
    stored = _select(db_path, "SELECT created_at FROM sku_assignments")[0][0]
    assert stored == TS_DB  # 存储统一归一化为 UTC 定宽文本


# =================================================== 冲突 / 回滚


def test_batch_duplicate_internal_sku_rolls_back_entire_batch(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    duplicate_basis = _basis()
    with pytest.raises(ConflictError) as exc_info:
        repo.allocate_batch(
            _request(
                variants=[
                    _variant(variant_id="v-1", variant_key="A", basis=duplicate_basis),
                    _variant(variant_id="v-2", variant_key="B", basis=duplicate_basis),
                ]
            )
        )
    assert exc_info.value.code is ErrorCode.CONFLICT
    assert exc_info.value.details == {"reason": "duplicate_internal_sku"}
    assert str(exc_info.value) == "two variants of one product resolve to the same internal sku"
    # 整批回滚：计数器也没有空号
    assert _count(db_path, "sku_counters") == 0
    assert _count(db_path, "sku_product_allocations") == 0
    assert _count(db_path, "sku_assignments") == 0


def test_second_allocation_of_same_product_conflicts_without_counter_gap(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    repo.allocate_batch(_request())
    with pytest.raises(ConflictError) as exc_info:
        repo.allocate_batch(_request())
    assert exc_info.value.details == {"reason": "product_already_allocated"}
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 1
    counter = _select(db_path, "SELECT last_product_number FROM sku_counters")[0][0]
    assert counter == 1


def test_product_key_and_product_id_conflicts(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    repo.allocate_batch(_request())
    # 相同 product_key、不同 product_id
    with pytest.raises(ConflictError) as exc_info:
        repo.allocate_batch(_request(product_id="p-otro"))
    assert exc_info.value.details == {"reason": "product_already_allocated"}
    # 相同 product_id、不同 product_key
    with pytest.raises(ConflictError) as exc_info:
        repo.allocate_batch(_request(product_key="cal-otro"))
    assert exc_info.value.details == {"reason": "product_already_allocated"}
    assert _count(db_path, "sku_product_allocations") == 1


def test_failure_mid_batch_rolls_back_counter_and_partial_rows(db_path) -> None:
    """第二个产品在 assignment 插入阶段撞全局 internal_sku → 整批回滚、计数器不留空号。"""
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    repo.allocate_batch(_request())  # CAL-0001-ROJ-42 占用 counter=1
    # 手工为 CAL-0001 补一条 internal_sku == CAL-0002-ROJ-42 的 assignment（绕过仓库，
    # 模拟外部/迁移写入的既有注册表），使 CAL-0002 的分配在中途撞唯一键。
    basis = _basis()
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.execute(
            "INSERT INTO sku_assignments (internal_sku, product_id, variant_id, variant_key,"
            " variant_legacy_key, basis_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "CAL-0002-ROJ-42",
                PRODUCT_ID,
                "seed-v",
                "SEED",
                0,
                json.dumps(
                    {
                        "style_key": "default",
                        "color": "rojo",
                        "size": "talla 42",
                        "style_code": None,
                        "color_code": "ROJ",
                        "size_code": "42",
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                TS_DB,
            ),
        )
    finally:
        conn.close()
    with pytest.raises(ConflictError) as exc_info:
        repo.allocate_batch(_request(product_id="p-cal-0002", product_key="cal-0002"))
    assert exc_info.value.details == {"reason": "duplicate_internal_sku"}
    # 整批回滚：CAL-0002 无 allocation/assignment 残留，计数器回到 1（不留空号）
    rows = _select(db_path, "SELECT product_key FROM sku_product_allocations")
    assert [str(row[0]) for row in rows] == ["cal-0001"]
    counter = _select(db_path, "SELECT last_product_number FROM sku_counters")[0][0]
    assert counter == 1
    assert _count(db_path, "sku_assignments") == 2  # cal-0001 原有 + 手工种子


# =================================================== 计数器 / 扩位


def test_counter_natural_expansion_beyond_four_digits(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.execute(
            "INSERT INTO sku_counters (product_type_key, last_product_number, updated_at)"
            " VALUES (?, 9999, ?)",
            (PRODUCT_TYPE_KEY, TS_DB),
        )
    finally:
        conn.close()
    repo = _repo(database)
    result = repo.allocate_batch(_request())
    assert result.product_number == 10000
    assert result.assignments[0].internal_sku == "CAL-10000-ROJ-42"
    counter = _select(db_path, "SELECT last_product_number FROM sku_counters")[0][0]
    assert counter == 10000


def test_distinct_product_types_have_independent_counters(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    repo.allocate_batch(_request())
    other = repo.allocate_batch(
        _request(
            product_id="p-pol-0001",
            product_key="pol-0001",
            product_type_key="POLERAS-ALGODON",
            category_code="POL",
        )
    )
    assert other.product_number == 1
    assert other.assignments[0].internal_sku == "POL-0001-ROJ-42"
    numbers = {
        str(row["product_type_key"]): int(row["last_product_number"])
        for row in _select(db_path, "SELECT product_type_key, last_product_number FROM sku_counters")
    }
    assert numbers == {PRODUCT_TYPE_KEY: 1, "POLERAS-ALGODON": 1}


# =================================================== 并发


def test_two_threads_same_type_allocate_consecutive_numbers(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    barrier = threading.Barrier(2)
    outcomes: list[SkuAssignment | Exception] = []

    def worker(product_id: str, product_key: str) -> None:
        try:
            repo = SQLiteSkuRegistryRepository(
                SQLiteDatabase(db_path), clock=_Clock(), write_guard=_Guard()
            )
            barrier.wait(timeout=10)
            result = repo.allocate_batch(_request(product_id=product_id, product_key=product_key))
            outcomes.append(result.assignments[0])
        except Exception as exc:  # noqa: BLE001 - 收集到主线程统一断言
            outcomes.append(exc)

    threads = [
        threading.Thread(target=worker, args=("p-a", "cal-a")),
        threading.Thread(target=worker, args=("p-b", "cal-b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert [isinstance(item, SkuAssignment) for item in outcomes] == [True, True]
    numbers = sorted(item.product_number for item in outcomes if isinstance(item, SkuAssignment))
    assert numbers == [1, 2]  # 连续号、无空号
    counter = _select(db_path, "SELECT last_product_number FROM sku_counters")[0][0]
    assert counter == 2
    assert _count(db_path, "sku_product_allocations") == 2
    assert _count(db_path, "sku_assignments") == 2


def test_two_threads_same_product_only_one_wins(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    barrier = threading.Barrier(2)
    outcomes: list[object] = []

    def worker() -> None:
        try:
            repo = SQLiteSkuRegistryRepository(
                SQLiteDatabase(db_path), clock=_Clock(), write_guard=_Guard()
            )
            barrier.wait(timeout=10)
            outcomes.append(repo.allocate_batch(_request()))
        except Exception as exc:  # noqa: BLE001
            outcomes.append(exc)

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    winners = [item for item in outcomes if item is not None and not isinstance(item, Exception)]
    losers = [item for item in outcomes if isinstance(item, Exception)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert isinstance(losers[0], ConflictError)
    assert losers[0].details == {"reason": "product_already_allocated"}  # type: ignore[union-attr]
    # 数据库只有一方成功，计数器不因失败方产生空号
    assert _count(db_path, "sku_product_allocations") == 1
    assert _count(db_path, "sku_assignments") == 1
    counter = _select(db_path, "SELECT last_product_number FROM sku_counters")[0][0]
    assert counter == 1


# =================================================== 损坏行 fail-closed


def _insert_corrupt_assignment(db_path: str, *, internal_sku: str, basis_json: str) -> None:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        conn.execute(
            "INSERT INTO sku_assignments (internal_sku, product_id, variant_id, variant_key,"
            " variant_legacy_key, basis_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (internal_sku, PRODUCT_ID, "tamper-v", "TAMPER", 0, basis_json, TS_DB),
        )
    finally:
        conn.close()


def test_corrupt_assignment_row_fails_closed_without_echoing_values(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    repo.allocate_batch(_request())
    # 合法 JSON、满足 DB 约束，但 internal_sku 与 basis 派生结果不一致（篡改/损坏行）
    _insert_corrupt_assignment(
        db_path,
        internal_sku="CAL-0009-ROJ-42",
        basis_json=_BASIS_JSON_ROJ_42,
    )
    with pytest.raises(ConfigurationError) as exc_info:
        repo.get_by_internal_sku("CAL-0009-ROJ-42")
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}
    public = exc_info.value.to_public()
    assert "CAL-0009" not in public["message"]
    assert "CAL-0009" not in json.dumps(public)
    # 该商品整批读取同样 fail-closed（不静默跳过损坏行）
    with pytest.raises(ConfigurationError):
        repo.get_product_allocation(PRODUCT_KEY)
    with pytest.raises(ConfigurationError):
        repo.get_by_variant(PRODUCT_KEY, "TAMPER")


def test_corrupt_basis_json_semantics_fails_closed(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    repo.allocate_batch(_request())
    # JSON 本身合法但语义破损：命名 Style 缺 style_code（DTO 拒绝、无法重建 basis）
    _insert_corrupt_assignment(
        db_path,
        internal_sku="CAL-0001-DEP",
        basis_json=(
            '{"color":null,"color_code":null,"size":null,"size_code":null,'
            '"style_key":"deportivo"}'
        ),
    )
    with pytest.raises(ConfigurationError) as exc_info:
        repo.get_by_internal_sku("CAL-0001-DEP")
    assert exc_info.value.details == {"reason": "corrupt_stored_record"}


# =================================================== 查询键校验


def test_query_keys_are_validated(db_path) -> None:
    database = SQLiteDatabase(db_path)
    _migrated(database)
    repo = _repo(database)
    repo.allocate_batch(_request())
    for method, args in (
        (repo.get_by_internal_sku, ("",)),
        (repo.get_by_internal_sku, (None,)),
        (repo.get_by_internal_sku, ("CAL 0001-STD",)),
        (repo.get_by_internal_sku, ("CAL-0001-\nROJ-42",)),
        (repo.get_by_internal_sku, ("CAL-0001-\x00STD",)),
        (repo.get_by_variant, ("", "NEGRO-42")),
        (repo.get_by_variant, (PRODUCT_KEY, "")),
        (repo.get_by_variant, (PRODUCT_KEY, None)),
        (repo.get_product_allocation, ("",)),
        (repo.get_product_allocation, (None,)),
    ):
        with pytest.raises(InvalidArgumentError):
            method(*args)  # type: ignore[operator]
    # 带首尾空白的合法键被清洗后正常查询（与既有 Repository 的 token 清洗约定一致）
    assert repo.get_by_internal_sku("  CAL-0001-ROJ-42  ") is not None
    assert repo.get_by_variant("  cal-0001  ", "  NEGRO-42  ") is not None
    assert repo.get_product_allocation("  cal-0001  ") is not None
