"""SQLiteMigrationEvidenceRepository（S2-04C3A）行为测试。

覆盖（显式临时 SQLite 数据根，migration 6 之上）：

- ``create_run`` 单事务建档 run + 全量 items；同完整 intent 重放返回已存证据且零
  重复写；相同 run_id 不同指纹/商品集合稳定冲突；中途失败整体回滚（无半 run/半
  item）；损坏/非 canonical 行 fail-closed（不猜测、不修复）；
- ``get_run`` / ``list_items`` 确定性读取（按 product_key 升序）；
- ``mark_item_completed`` / ``mark_item_needs_review``：pending → 终态、终态同内容
  重放幂等（不改 updated/completed 时间）、终态不同内容/反向转换稳定冲突；
- ``mark_run_completed``：只有全部 items completed 才可 completed；任一 item
  needs_review/pending 时拒绝且不伪造 completed；重放幂等；
- ``mark_run_needs_review``：pending → needs_review；终态重放/反向冲突；
- 故障注入：create_run 中途失败、单 item 转换失败、run 完成前置失败、SQLite 写
  失败 → 事务后不留半 run/半 item、不半写终态字段。

所有测试只使用 ``tmp_path`` / ``monkeypatch`` 与合成脱敏值；不读取正式运行态。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.migration.product_v1 import (
    MigrationEvidenceRepository,
    MigrationProductEvidence,
    MigrationRunIntent,
    MigrationRunStatus,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteMigrationEvidenceRepository,
    get_migrations,
)

# 当前注册表的完整版本序列：空库 migrate 应用完整连续注册表。由注册表派生而非
# 硬编码尾版本号，migration 追加（如未来 10）时本文件无需改动。
MIGRATION_VERSIONS = tuple(m.version for m in get_migrations())

_T0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
_T1 = _T0 + timedelta(seconds=1)
_T2 = _T0 + timedelta(seconds=2)
_T3 = _T0 + timedelta(seconds=3)

_H_A = "a" * 64
_H_B = "b" * 64
_H_C = "c" * 64
_H_D = "d" * 64
_H_E = "e" * 64
_H_F = "f" * 64
_H_1 = "1" * 64
_H_2 = "2" * 64
_H_3 = "3" * 64


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    # 显式临时数据根/secrets 根环境（测试永不接触正式运行态）。
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(tmp_path / "data-root"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets-root"))
    path = str(tmp_path / "evidence.db")
    return path


def _repo(db_path) -> SQLiteMigrationEvidenceRepository:
    database = SQLiteDatabase(db_path)
    assert database.migrate() == MIGRATION_VERSIONS
    return SQLiteMigrationEvidenceRepository(database)


def _raw(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    conn.row_factory = sqlite3.Row
    return conn


def _count(db, table: str) -> int:
    conn = db.connect()
    try:
        row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _row(db, table: str, where: str, params: tuple[object, ...] = ()) -> dict[str, object]:
    conn = db.connect()
    try:
        row = conn.execute(f"SELECT * FROM {table} WHERE {where}", params).fetchone()
    finally:
        conn.close()
    return dict(row) if row is not None else {}


def _run(**overrides: Any) -> MigrationRunIntent:
    values: dict[str, Any] = {
        "run_id": "run-0001",
        "source_inventory_sha256": _H_A,
        "source_facts_sha256": _H_B,
        "conversion_plan_sha256": _H_C,
        "product_count": 1,
        "created_at": _T0,
    }
    values.update(overrides)
    return MigrationRunIntent(**values)


def _item(**overrides: Any) -> MigrationProductEvidence:
    values: dict[str, Any] = {
        "run_id": "run-0001",
        "product_key": "cal-0001",
        "source_sha256": _H_A,
        "conversion_sha256": _H_B,
        "mutation_id": "mut-0001",
        "revision_id": "rev-0001",
        "created_at": _T0,
    }
    values.update(overrides)
    return MigrationProductEvidence(**values)


def _completed_item(**overrides: Any) -> MigrationProductEvidence:
    item = _item()
    return item.mark_completed(
        product_number=1,
        product_sha256=_H_D,
        media_manifest_sha256=_H_E,
        sku_allocation_sha256=_H_F,
        completed_at=_T1,
    )


# ---------------------------------------------------------------- create_run 建档


def test_create_run_persists_run_and_all_items_atomically(db_path) -> None:
    repo = _repo(db_path)
    run = _run(product_count=2)
    first = _item(product_key="buzo-0001", mutation_id="mut-0002", revision_id="rev-0002")
    second = _item(
        run_id="run-0001",
        product_key="cal-0001",
        mutation_id="mut-0001",
        revision_id="rev-0001",
    )
    stored_run, stored_items = repo.create_run(run, [first, second])
    assert stored_run == run
    assert stored_items == (first, second)  # 按 product_key 升序原样读回
    assert stored_run.status is MigrationRunStatus.PENDING
    assert all(item.status is MigrationRunStatus.PENDING for item in stored_items)
    assert stored_run == repo.get_run("run-0001")
    assert repo.list_items("run-0001") == (first, second)
    # 行级复核：run 一张 + 恰好 product_count 条逐商品证据，全部 pending 且无完成字段
    assert _count(repo._database, "migration_run_intents") == 1
    assert _count(repo._database, "migration_product_evidence") == 2


def test_create_run_validates_input_contract(db_path) -> None:
    repo = _repo(db_path)
    item = _item()
    with pytest.raises(InvalidArgumentError) as count_exc:
        repo.create_run(_run(product_count=2), (item,))  # items 数量 < product_count
    assert count_exc.value.details["reason"] == "count_mismatch"
    with pytest.raises(InvalidArgumentError):
        repo.create_run(_run(product_count=2), (item, item))  # 重复 product_key
    with pytest.raises(InvalidArgumentError):
        repo.create_run(_run(product_count=2), (item, _item(product_key="buzo-0001")))  # 乱序
    with pytest.raises(InvalidStateError):
        repo.create_run(
            _run(status=MigrationRunStatus.COMPLETED, updated_at=_T1, completed_at=_T1),
            (item,),
        )
    with pytest.raises(InvalidStateError):
        repo.create_run(
            _run(product_count=1),
            (
                item.mark_completed(
                    product_number=1,
                    product_sha256=_H_D,
                    media_manifest_sha256=_H_E,
                    sku_allocation_sha256=_H_F,
                    completed_at=_T1,
                ),
            ),
        )
    other_run = _run(run_id="run-9999", product_count=1)
    with pytest.raises(InvalidArgumentError):
        repo.create_run(other_run, (item,))  # item.run_id != run.run_id


def test_create_run_same_intent_replay_returns_stored_without_writes(db_path) -> None:
    repo = _repo(db_path)
    run = _run(product_count=1)
    item = _item()
    first = repo.create_run(run, [item])
    before_run_rows = _row(repo._database, "migration_run_intents", "run_id = ?", ("run-0001",))
    before_item_rows = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    replay_run, replay_items = repo.create_run(run, [item])
    assert replay_run == first[0]
    assert replay_items == first[1]
    after_run_rows = _row(repo._database, "migration_run_intents", "run_id = ?", ("run-0001",))
    after_item_rows = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    assert before_run_rows == after_run_rows  # 零重复写
    assert before_item_rows == after_item_rows
    assert _count(repo._database, "migration_run_intents") == 1
    assert _count(repo._database, "migration_product_evidence") == 1


def test_create_run_same_run_id_different_fingerprints_conflicts(db_path) -> None:
    repo = _repo(db_path)
    run = _run(product_count=1)
    repo.create_run(run, [_item()])
    with pytest.raises(ConflictError):
        repo.create_run(
            _run(source_inventory_sha256=_H_1),
            [_item(source_sha256=_H_1)],
        )
    with pytest.raises(ConflictError):
        repo.create_run(_run(created_at=_T3), [_item(created_at=_T3)])
    # 同一 run_id 对应不同商品集合（product_count/items 变化）稳定冲突
    with pytest.raises(ConflictError):
        repo.create_run(
            _run(product_count=2),
            [
                _item(product_key="buzo-0001", mutation_id="mut-2", revision_id="rev-2"),
                _item(),
            ],
        )
    # 同一 run_id 对应相同指纹但逐商品 mutation 身份漂移 → 冲突
    with pytest.raises(ConflictError):
        repo.create_run(_run(product_count=1), [_item(mutation_id="mut-9999")])
    # 原 run 未受影响
    assert repo.get_run("run-0001") == run
    assert repo.list_items("run-0001") == (_item(),)


def test_create_run_missing_or_invalid_keys(db_path) -> None:
    repo = _repo(db_path)
    assert repo.get_run("run-missing") is None
    assert repo.list_items("run-missing") == ()
    for bad in (None, "", "   ", 42):
        with pytest.raises(InvalidArgumentError):
            repo.get_run(bad)  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            repo.list_items(bad)  # type: ignore[arg-type]


def test_query_keys_reject_leading_and_trailing_whitespace_with_zero_write(db_path) -> None:
    """Repository 查询/转换键必须拒绝首尾空白（不得 strip 后接受），且零写入。"""
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    run_before = _row(repo._database, "migration_run_intents", "run_id = ?", ("run-0001",))
    item_before = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    completions = dict(
        product_number=1,
        product_sha256=_H_D,
        media_manifest_sha256=_H_E,
        sku_allocation_sha256=_H_F,
        completed_at=_T1,
    )
    for run_key in (" run-0001", "run-0001 ", "\u2003run-0001"):
        with pytest.raises(InvalidArgumentError) as exc:
            repo.get_run(run_key)
        assert exc.value.details["reason"] == "whitespace_or_control"
        with pytest.raises(InvalidArgumentError):
            repo.list_items(run_key)
        with pytest.raises(InvalidArgumentError):
            repo.mark_run_completed(run_key, completed_at=_T2)
        with pytest.raises(InvalidArgumentError):
            repo.mark_run_needs_review(run_key, reason="x", at=_T2)
        with pytest.raises(InvalidArgumentError):
            repo.mark_item_completed(run_key, "cal-0001", **completions)
        with pytest.raises(InvalidArgumentError):
            repo.mark_item_needs_review(run_key, "cal-0001", reason="x", at=_T2)
    for product_key in (" cal-0001", "cal-0001 ", "\u2003cal-0001"):
        with pytest.raises(InvalidArgumentError):
            repo.mark_item_completed("run-0001", product_key, **completions)
        with pytest.raises(InvalidArgumentError):
            repo.mark_item_needs_review("run-0001", product_key, reason="x", at=_T2)
    # 零写入：run 与逐商品证据行原样保留（仍为 pending、无完成字段）
    assert _row(repo._database, "migration_run_intents", "run_id = ?", ("run-0001",)) == run_before
    assert (
        _row(
            repo._database,
            "migration_product_evidence",
            "run_id = ? AND product_key = ?",
            ("run-0001", "cal-0001"),
        )
        == item_before
    )
    assert repo.list_items("run-0001") == (_item(),)


def test_repository_implements_port(db_path) -> None:
    repo = _repo(db_path)
    assert isinstance(repo, MigrationEvidenceRepository)


# ---------------------------------------------------------------- mark_item_*


def test_mark_item_completed_transitions_pending(db_path) -> None:
    repo = _repo(db_path)
    run = _run(product_count=1)
    repo.create_run(run, [_item()])
    completed = repo.mark_item_completed(
        "run-0001",
        "cal-0001",
        product_number=7,
        product_sha256=_H_D,
        media_manifest_sha256=_H_E,
        sku_allocation_sha256=_H_F,
        completed_at=_T1,
    )
    assert completed.status is MigrationRunStatus.COMPLETED
    assert completed.product_number == 7
    assert completed.completed_at == _T1
    assert completed.updated_at == _T1
    stored = repo.list_items("run-0001")[0]
    assert stored == completed
    row = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    assert row["status"] == "completed"
    assert row["product_number"] == 7
    assert row["completed_at"] == "2026-01-01T00:00:01.000000+00:00"


def test_mark_item_completed_terminal_replay_is_idempotent_and_content_locked(db_path) -> None:
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    args = dict(
        product_number=1,
        product_sha256=_H_D,
        media_manifest_sha256=_H_E,
        sku_allocation_sha256=_H_F,
        completed_at=_T1,
    )
    first = repo.mark_item_completed("run-0001", "cal-0001", **args)
    before = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    replay = repo.mark_item_completed("run-0001", "cal-0001", **args)
    after = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    assert replay == first
    assert before == after  # 不改 updated/completed 时间、零写入
    # 终态不同内容 / 反向转换稳定冲突
    with pytest.raises(ConflictError):
        repo.mark_item_completed(
            "run-0001",
            "cal-0001",
            product_number=2,
            product_sha256=_H_D,
            media_manifest_sha256=_H_E,
            sku_allocation_sha256=_H_F,
            completed_at=_T1,
        )
    with pytest.raises(ConflictError):
        repo.mark_item_completed(
            "run-0001",
            "cal-0001",
            product_number=1,
            product_sha256=_H_D,
            media_manifest_sha256=_H_E,
            sku_allocation_sha256=_H_F,
            completed_at=_T2,
        )
    with pytest.raises(InvalidStateError):
        repo.mark_item_needs_review("run-0001", "cal-0001", reason="late", at=_T2)
    # 缺失 run/product 稳定错误
    with pytest.raises(NotFoundError):
        repo.mark_item_completed("run-0001", "missing-product", **args)
    with pytest.raises(NotFoundError):
        repo.mark_item_completed("missing-run", "cal-0001", **args)


def test_mark_item_needs_review_and_reason_locking(db_path) -> None:
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    review = repo.mark_item_needs_review("run-0001", "cal-0001", reason="source drifted", at=_T1)
    assert review.status is MigrationRunStatus.NEEDS_REVIEW
    assert review.needs_review_reason == "source drifted"
    assert review.completed_at is None
    assert review.product_number is None  # 不伪造完成字段
    before = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    replay = repo.mark_item_needs_review("run-0001", "cal-0001", reason="source drifted", at=_T2)
    after = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    assert replay == review
    assert before == after  # 同内容重放幂等，不改 updated_at
    with pytest.raises(ConflictError):
        repo.mark_item_needs_review("run-0001", "cal-0001", reason="different reason", at=_T2)
    with pytest.raises(InvalidStateError):
        repo.mark_item_completed(
            "run-0001",
            "cal-0001",
            product_number=1,
            product_sha256=_H_D,
            media_manifest_sha256=_H_E,
            sku_allocation_sha256=_H_F,
            completed_at=_T2,
        )
    # 空/非法 reason 稳定拒绝
    with pytest.raises(InvalidArgumentError):
        repo.mark_item_needs_review("run-0001", "cal-0001", reason="   ", at=_T2)


def test_mark_item_requires_pending_run(db_path) -> None:
    """run 已终态后逐商品证据不允许再转换（fail-closed，证据不可事后改写）。"""
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    repo.mark_item_completed(
        "run-0001",
        "cal-0001",
        product_number=1,
        product_sha256=_H_D,
        media_manifest_sha256=_H_E,
        sku_allocation_sha256=_H_F,
        completed_at=_T1,
    )
    repo.mark_run_completed("run-0001", completed_at=_T2)
    with pytest.raises(InvalidStateError):
        repo.mark_item_completed(
            "run-0001",
            "cal-0001",
            product_number=1,
            product_sha256=_H_D,
            media_manifest_sha256=_H_E,
            sku_allocation_sha256=_H_F,
            completed_at=_T3,
        )


# ---------------------------------------------------------------- mark_run_*


def test_mark_run_completed_requires_all_items_completed(db_path) -> None:
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    # 尚有 pending item：不能伪造 completed
    with pytest.raises(InvalidStateError) as exc_info:
        repo.mark_run_completed("run-0001", completed_at=_T1)
    assert exc_info.value.details["reason"] == "unfinished_items"
    assert repo.get_run("run-0001").status is MigrationRunStatus.PENDING
    repo.mark_item_needs_review("run-0001", "cal-0001", reason="blocked", at=_T1)
    # 任一 item needs_review：run 只能 needs_review，completed 被拒
    with pytest.raises(InvalidStateError):
        repo.mark_run_completed("run-0001", completed_at=_T2)
    repo.mark_run_needs_review("run-0001", reason="blocked product", at=_T2)
    assert repo.get_run("run-0001").status is MigrationRunStatus.NEEDS_REVIEW


def test_mark_run_completed_success_and_idempotent_replay(db_path) -> None:
    repo = _repo(db_path)
    run = _run(product_count=2)
    repo.create_run(
        run,
        [
            _item(product_key="buzo-0001", mutation_id="mut-2", revision_id="rev-2"),
            _item(product_key="cal-0001", mutation_id="mut-1", revision_id="rev-1"),
        ],
    )
    for product_key, number in (("buzo-0001", 1), ("cal-0001", 2)):
        repo.mark_item_completed(
            "run-0001",
            product_key,
            product_number=number,
            product_sha256=_H_D,
            media_manifest_sha256=_H_E,
            sku_allocation_sha256=_H_F,
            completed_at=_T1,
        )
    completed = repo.mark_run_completed("run-0001", completed_at=_T2)
    assert completed.status is MigrationRunStatus.COMPLETED
    assert completed.completed_at == _T2
    assert repo.get_run("run-0001") == completed
    before = _row(repo._database, "migration_run_intents", "run_id = ?", ("run-0001",))
    replay = repo.mark_run_completed("run-0001", completed_at=_T2)
    after = _row(repo._database, "migration_run_intents", "run_id = ?", ("run-0001",))
    assert replay == completed
    assert before == after  # 同内容重放幂等：不改 updated/completed 时间
    # 终态不同内容 / 反向转换稳定冲突
    with pytest.raises(ConflictError):
        repo.mark_run_completed("run-0001", completed_at=_T3)
    with pytest.raises(InvalidStateError):
        repo.mark_run_needs_review("run-0001", reason="late", at=_T3)
    with pytest.raises(NotFoundError):
        repo.mark_run_completed("missing-run", completed_at=_T3)


def test_mark_run_needs_review_and_replay(db_path) -> None:
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    review = repo.mark_run_needs_review("run-0001", reason="source root drifted", at=_T1)
    assert review.status is MigrationRunStatus.NEEDS_REVIEW
    assert review.needs_review_reason == "source root drifted"
    before = _row(repo._database, "migration_run_intents", "run_id = ?", ("run-0001",))
    replay = repo.mark_run_needs_review("run-0001", reason="source root drifted", at=_T2)
    after = _row(repo._database, "migration_run_intents", "run_id = ?", ("run-0001",))
    assert replay == review
    assert before == after
    with pytest.raises(ConflictError):
        repo.mark_run_needs_review("run-0001", reason="different", at=_T2)
    with pytest.raises(InvalidStateError):
        repo.mark_run_completed("run-0001", completed_at=_T3)


# ---------------------------------------------------------------- 损坏行 fail-closed


def test_corrupt_stored_row_fails_closed_on_read(db_path) -> None:
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    repo.mark_item_completed(
        "run-0001",
        "cal-0001",
        product_number=1,
        product_sha256=_H_D,
        media_manifest_sha256=_H_E,
        sku_allocation_sha256=_H_F,
        completed_at=_T1,
    )
    # 直接篡改：拆掉 immutable trigger 后把 completed_at 写成非时间文本（形状 CHECK 允许）。
    conn = _raw(db_path)
    try:
        conn.execute("DROP TRIGGER migration_product_evidence_terminal_immutable")
        conn.execute(
            "UPDATE migration_product_evidence SET completed_at = 'not-a-time'"
            " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'"
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        repo.list_items("run-0001")
    assert exc_info.value.details["reason"] == "corrupt_stored_record"
    # run 行本身完好：get_run 仍可读取（证据行损坏只影响逐商品读取路径）
    assert repo.get_run("run-0001").status is MigrationRunStatus.PENDING


def test_evidence_needs_review_reason_tampering_fails_closed(db_path) -> None:
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    repo.mark_item_needs_review("run-0001", "cal-0001", reason="source drifted", at=_T1)
    # 直接篡改：拆掉 immutable trigger 后给 reason 追加首尾空白（DDL CHECK 允许，
    # 但非 canonical 存储文本在读取侧 fail-closed）。
    conn = _raw(db_path)
    try:
        conn.execute("DROP TRIGGER migration_product_evidence_terminal_immutable")
        conn.execute(
            "UPDATE migration_product_evidence SET needs_review_reason = ?"
            " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'",
            ("  source drifted  ",),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        repo.list_items("run-0001")
    assert exc_info.value.details["reason"] == "corrupt_stored_record"


def test_missing_evidence_rows_fail_closed_as_corrupt(db_path) -> None:
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    # 拆 trigger 后删除逐商品证据行：证据行数 != product_count => 损坏半态 fail-closed
    conn = _raw(db_path)
    try:
        conn.execute("DROP TRIGGER migration_product_evidence_no_delete")
        conn.execute(
            "DELETE FROM migration_product_evidence"
            " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'"
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc_info:
        repo.list_items("run-0001")
    assert exc_info.value.details["reason"] == "corrupt_stored_record"


def test_evidence_identity_tampering_is_rejected_at_db_layer(db_path) -> None:
    """身份/指纹列无法被篡改：即使拆掉 trigger 直接 UPDATE，DDL CHECK（无空白/
    控制字符、sha256 形状）也 fail-closed，Repository 读到的始终是 canonical 行。"""
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    conn = _raw(db_path)
    try:
        conn.execute("DROP TRIGGER migration_product_evidence_no_rewrite")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE migration_product_evidence SET product_key = ' cal-0001'"
                " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE migration_product_evidence SET product_sha256 = 'X' * 64"
                " WHERE run_id = 'run-0001' AND product_key = 'cal-0001'"
            )
    finally:
        conn.close()
    # 行原样保留且仍可正常读取
    assert repo.list_items("run-0001") == (_item(),)


def test_schema_not_initialized_fails_closed(db_path, monkeypatch) -> None:
    database = SQLiteDatabase(db_path)  # 未迁移
    repo = SQLiteMigrationEvidenceRepository(database)
    with pytest.raises(ConfigurationError) as exc_info:
        repo.create_run(_run(), [_item()])
    assert exc_info.value.details["reason"] == "schema_not_initialized"
    with pytest.raises(ConfigurationError):
        repo.get_run("run-0001")
    with pytest.raises(ConfigurationError):
        repo.list_items("run-0001")


# ---------------------------------------------------------------- 故障注入


@pytest.fixture
def fail_sql(monkeypatch):
    """在首个匹配 SQL 前缀的语句上注入 sqlite3.OperationalError（转发型连接）。"""

    class _FailingConnection:
        def __init__(self, conn: sqlite3.Connection, prefix: str) -> None:
            self._conn = conn
            self._prefix = prefix

        def __getattr__(self, name: str):
            return getattr(self._conn, name)

        def execute(self, sql, *parameters):
            if isinstance(sql, str) and sql.lstrip().startswith(self._prefix):
                raise sqlite3.OperationalError("injected write failure")
            return self._conn.execute(sql, *parameters)

    def install(database: SQLiteDatabase, prefix: str) -> None:
        real_connect = database.connect

        def failing_connect():
            return _FailingConnection(real_connect(), prefix)

        monkeypatch.setattr(database, "connect", failing_connect)

    return install


def test_create_run_mid_failure_rolls_back_everything(db_path, fail_sql, monkeypatch) -> None:
    repo = _repo(db_path)
    run = _run(product_count=2)
    items = (
        _item(product_key="buzo-0001", mutation_id="mut-2", revision_id="rev-2"),
        _item(product_key="cal-0001", mutation_id="mut-1", revision_id="rev-1"),
    )
    fail_sql(repo._database, "INSERT INTO migration_product_evidence")
    with pytest.raises(CommerceOpsError) as exc_info:
        repo.create_run(run, items)
    assert exc_info.value.code is ErrorCode.CONFIGURATION
    assert exc_info.value.details["reason"] == "storage_failure"
    # 事务后无半 run/半 item
    assert _count(repo._database, "migration_run_intents") == 0
    assert _count(repo._database, "migration_product_evidence") == 0
    monkeypatch.undo()
    # 失败后数据库未被污染：可正常建档
    stored_run, stored_items = repo.create_run(run, items)
    assert stored_run.product_count == 2
    assert len(stored_items) == 2


def test_item_transition_write_failure_keeps_pending_state(db_path, fail_sql) -> None:
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    fail_sql(repo._database, "UPDATE migration_product_evidence")
    with pytest.raises(CommerceOpsError) as exc_info:
        repo.mark_item_completed(
            "run-0001",
            "cal-0001",
            product_number=1,
            product_sha256=_H_D,
            media_manifest_sha256=_H_E,
            sku_allocation_sha256=_H_F,
            completed_at=_T1,
        )
    assert exc_info.value.details["reason"] == "storage_failure"
    row = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    # 终态字段零半写：仍为 pending、无任何完成字段
    assert row["status"] == "pending"
    assert row["completed_at"] is None
    assert row["product_number"] is None
    assert row["product_sha256"] is None


def test_run_completion_write_failure_keeps_run_pending(db_path, fail_sql) -> None:
    repo = _repo(db_path)
    repo.create_run(_run(), [_item()])
    repo.mark_item_completed(
        "run-0001",
        "cal-0001",
        product_number=1,
        product_sha256=_H_D,
        media_manifest_sha256=_H_E,
        sku_allocation_sha256=_H_F,
        completed_at=_T1,
    )
    fail_sql(repo._database, "UPDATE migration_run_intents")
    with pytest.raises(CommerceOpsError) as exc_info:
        repo.mark_run_completed("run-0001", completed_at=_T2)
    assert exc_info.value.details["reason"] == "storage_failure"
    run_row = _row(repo._database, "migration_run_intents", "run_id = ?", ("run-0001",))
    assert run_row["status"] == "pending"
    assert run_row["completed_at"] is None
    item_row = _row(
        repo._database,
        "migration_product_evidence",
        "run_id = ? AND product_key = ?",
        ("run-0001", "cal-0001"),
    )
    assert item_row["status"] == "completed"  # 已完成 item 保持完成，未受影响
