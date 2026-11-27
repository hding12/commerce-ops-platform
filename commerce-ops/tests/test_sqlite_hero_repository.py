"""SQLiteHeroVersionRepository 测试（S4-01c，migration 8 hero 表之上）。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模故障注入与线程，无 fuzz）：

- 公共面与纪律：``HeroVersionRepository`` 为 runtime_checkable Port，SQLite
  Adapter 满足该 Protocol 并经 ``infrastructure.sqlite`` 公共面导出；Port 模块
  AST 导入审计（无 sqlite3/os/pathlib/io/环境变量）。
- 探测故障传播：create_draft / save 的存在性探测与 IntegrityError 后分类探测的
  sqlite3 故障**向外传播**并映射为固定 ``ConfigurationError``（
  ``storage_failure``，不回显底层正文），绝不把真实存储故障误分类为
  不存在/冲突。
- 确定性读取：``get`` / 按 product_key 的 ``list``；绑定按领域 canonical
  variant_id 顺序返回（不受物理行序/``sort_order`` 漂移影响）；``list`` 固定
  ``created_at``、``hero_version_id`` 升序；按 Product 隔离。
- ``create_draft``：要求 DRAFT + 显式且已存在的 ``source_mutation_id``，版本行与
  全部绑定**同一事务**写入（注入失败整体回滚、零残留）；同 ID/同内容重放、同
  Product 名称（不区分大小写、跨状态）、来源 mutation 重复一律稳定 ConflictError
  （不伪装新建成功）；来源缺失稳定 NotFoundError；非 DRAFT / 非法 source token
  稳定拒绝。
- CAS ``save(previous, current)``：数据库快照与 previous 逐字段一致才写入；DRAFT
  内容更新（改名 + 绑定整体替换 + 时间推进）单事务原子；DRAFT->READY（空绑定
  拒绝）；READY->ARCHIVED 终态不改名/改绑定；非法状态组合、时间倒退、身份/创建
  审计漂移稳定拒绝；改名撞名、旧快照、并发竞态稳定 ConflictError（不
  last-write-wins），缺失 NotFoundError；注入失败整体回滚保留旧内容。
- CAS ``delete_draft``：与 previous 精确一致的 DRAFT 同一事务**先删绑定再删版本
  行**；READY/ARCHIVED、旧快照、不存在、错误参数一律 fail-closed；注入失败回滚
  零删除。
- Stage 3 初始 Apply 形态 READY 行（sort_order=0）可严格读取并可克隆为新 DRAFT。
- 损坏行防御：坏状态、坏时间、name_key 漂移、违反 V2 10.3 的版本名、非法
  sha / sort_order / 绑定时间、终态零绑定、重复绑定行 → get / list / save /
  delete_draft 一律稳定 ConfigurationError ``corrupt_stored_record``，不静默修复。
- 公开错误不回显动态值（名称 / ID / mutation ID / SHA / variant_id / 时间 / 路径）。
- S4-02F3 显式事务内原语（``create_draft_locked`` / ``save_locked`` /
  ``delete_draft_locked``）：连接门禁分类稳定（真连接非事务 →
  requires_transaction；无 sqlite3 语义/伪 in_transaction 无 callable execute 的
  （伪）连接 → InvalidArgumentError conn/invalid_type；已关闭连接读取故障 →
  storage_failure，均零 SQL/零写入、不泄漏底层 AttributeError）；独立 create 只写
  ``source_hero_mutation_id``（``source_mutation_id`` 恒 NULL）并在同事务内确认
  来源 ``media_mutations`` 行满足 migration 10 来源约束（存在、同商品、同
  object、hero mutate create_draft/clone_draft completed）；来源缺失 →
  NotFoundError，错商品/错 object/错 action/错 operation/非 completed → 稳定
  冲突，来源重复占用 → 稳定冲突；原语自身不 commit/rollback，外层回滚零残留；
  save/delete 在外部事务内复用完整 CAS / 状态转换 / 绑定替换 / DRAFT 删除规则
  （旧快照/缺失/终态/撞名 fail-closed）；两类来源 XOR 严格读回（含读侧
  provenance 损坏 fail-closed）；既有 public API 回归不受影响。

本文件只用 tmp_path SQLite 与标准库线程；不读取或写入任何正式 data root /
workspace / state / secrets / 日志 / 媒体文件。
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    MutationJournalRecord,
    MutationStatus,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
)
from commerce_ops.application.media import HeroVersion, HeroVersionStatus
from commerce_ops.application.media.hero import (
    _REASON_EDIT_REQUIRES_DRAFT,
    _REASON_INVALID_TIMELINE,
    _REASON_RENAME_REQUIRES_DRAFT,
)
from commerce_ops.application.media.repository import HeroVersionRepository
from commerce_ops.application.mutation import MutationIntent
from commerce_ops.application.product.hero import (
    HeroVersionBinding,
    derive_hero_version_name_key,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteHeroVersionRepository,
    SQLiteMutationUnitOfWork,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_PORT_PATH = _SRC / "commerce_ops" / "application" / "media" / "repository.py"

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 2, 1, 8, 0, 0, tzinfo=UTC)
T1 = T0 + dt.timedelta(seconds=1)
T2 = T0 + dt.timedelta(seconds=2)
T3 = T0 + dt.timedelta(seconds=3)
_T_ENCODED = "2026-02-01T08:00:00.000000+00:00"

PRODUCT_KEY = "calzas-deportivas"
PRODUCT_OTHER = "poleras-algodon"


def sha(tag: int) -> str:
    """唯一小写 sha256 标签（tag 0..9 → '0X' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def binding(variant_id: str, tag: int = 1) -> HeroVersionBinding:
    return HeroVersionBinding(variant_id=variant_id, sha256=sha(tag))


def draft(
    *,
    hero_version_id: str = "hero-9001",
    product_key: str = PRODUCT_KEY,
    version_name: str = "首版主图",
    bindings: tuple[HeroVersionBinding, ...] = (),
    created_by: str = "alice",
    created_at: dt.datetime = T0,
    status: HeroVersionStatus = HeroVersionStatus.DRAFT,
    updated_at: dt.datetime | None = None,
) -> HeroVersion:
    return HeroVersion(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,
        bindings=bindings,
        created_by=created_by,
        created_at=created_at,
        status=status,
        updated_at=updated_at,
    )


def _ready(draft_version: HeroVersion, *, active_variants: list[str],
           at: dt.datetime = T1) -> HeroVersion:
    """把 DRAFT 走领域 promote 规范路径转 READY。"""
    return draft_version.promote(active_variant_ids=active_variants, at=at)


# ================================================================ Mutation 种子


def _context(**overrides: object) -> ExecutionContext:
    defaults: dict[str, object] = {
        "actor": "alice",
        "source": Source.WEB,
        "capabilities": [Capability.READ, Capability.PRODUCT_WRITE],
        "request_id": "req-hero-0001",
        "idempotency_key": "idem-hero-0001",
        "triggered_by": None,
    }
    defaults.update(overrides)
    return ExecutionContext(**defaults)  # type: ignore[arg-type]


def _intent(mutation_id: str, **overrides: object) -> MutationIntent:
    defaults: dict[str, object] = {
        "mutation_id": mutation_id,
        "operation": "media.hero.create",
        "context": _context(idempotency_key=f"idem-{mutation_id}"),
        "product_key": PRODUCT_KEY,
        "revision_id": f"rev-{mutation_id}",
        "revision_number": 1,
        "parent_revision_id": None,
        "product_sha256": sha(1),
        "media_manifest_sha256": sha(2),
        "change_reason": "hero draft repository fixture",
        "restored_from_revision_id": None,
    }
    defaults.update(overrides)
    return MutationIntent(**defaults)  # type: ignore[arg-type]


def _journal(mutation_id: str, **overrides: object) -> MutationJournalRecord:
    created_at = overrides.get("created_at", T0)
    defaults: dict[str, object] = {
        "mutation_id": mutation_id,
        "operation": "media.hero.create",
        "status": MutationStatus.PENDING,
        "idempotency_key": f"idem-{mutation_id}",
        "payload_ref": f"stage-{mutation_id}",
        "created_at": created_at,
        "updated_at": overrides.get("updated_at", created_at),
        "completed_at": None,
        "needs_review_reason": None,
    }
    defaults.update(overrides)
    return MutationJournalRecord(**defaults)  # type: ignore[arg-type]


def _artifact(mutation_id: str) -> StagedRevisionArtifact:
    return StagedRevisionArtifact(
        payload_ref=f"stage-{mutation_id}",
        product_key=PRODUCT_KEY,
        revision_id=f"rev-{mutation_id}",
        product_sha256=sha(1),
        media_manifest_sha256=sha(2),
    )


def _seed_mutation(database: SQLiteDatabase, mutation_id: str) -> None:
    """用真实 UoW API 预置一条 pending（mutation_journal + immutable
    mutation_intents），作为 create_draft 的合成 MutationIntent 来源。"""
    uow = SQLiteMutationUnitOfWork(database)
    uow.create_pending(_intent(mutation_id), _journal(mutation_id),
                       _artifact(mutation_id))


# ================================================================ fixtures


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "hero-repo.db")


@pytest.fixture
def database(db_path) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    return database


@pytest.fixture
def repo(database) -> SQLiteHeroVersionRepository:
    return SQLiteHeroVersionRepository(database)


# ---------------------------------------------------------------- 原始 SQL 辅助


def _raw(db_path: str, *, foreign_keys: bool = False,
         ignore_checks: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.row_factory = sqlite3.Row
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    if ignore_checks:
        conn.execute("PRAGMA ignore_check_constraints = ON")
    return conn


def _count(db_path: str, table: str,
           where: str | None = None, params: tuple[object, ...] = ()) -> int:
    sql = f"SELECT count(*) AS n FROM {table}"
    if where is not None:
        sql += f" WHERE {where}"
    conn = _raw(db_path)
    try:
        return int(conn.execute(sql, params).fetchone()["n"])
    finally:
        conn.close()


def _select(db_path: str, sql: str,
            params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = _raw(db_path)
    try:
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _drop_table_triggers(db_path: str, table: str) -> None:
    """测试专用：删除目标表全部 trigger（装配漂移/损坏态用）。"""
    conn = _raw(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            " AND tbl_name = ?",
            (table,),
        ).fetchall()
        for row in rows:
            conn.execute(f"DROP TRIGGER {row['name']}")
    finally:
        conn.close()


def _install_oneshot_sql_failure(monkeypatch, database: SQLiteDatabase,
                                 prefix: str) -> None:
    """连接级 one-shot SQL 故障代理：首个以 ``prefix`` 开头的语句抛 sqlite3 错误
    （之后全部透明转发），用于在真实 SQLite 事务**内部**注入边界失败。"""
    real_connect = database.connect
    state = {"armed": True}

    class _ProxyConnection:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def __getattr__(self, name: str):
            return getattr(self._conn, name)

        def execute(self, sql: object, *parameters: object):
            if state["armed"] and isinstance(sql, str) and sql.lstrip().startswith(prefix):
                state["armed"] = False
                raise sqlite3.OperationalError("injected mid-transaction failure")
            return self._conn.execute(sql, *parameters)

    def failing_connect():
        return _ProxyConnection(real_connect())

    monkeypatch.setattr(database, "connect", failing_connect)


def _assert_no_echo(error: CommerceOpsError, *values: object) -> None:
    """公开错误不回显给定动态输入值（非字符串/空串天然不可能被 echo）。"""
    public = json.dumps(error.to_public(), ensure_ascii=False)
    for value in values:
        if isinstance(value, str) and value:
            assert value not in public, f"public error echoed dynamic value {value!r}"


def _assert_corrupt(error: CommerceOpsError) -> None:
    assert isinstance(error, ConfigurationError)
    assert error.code is ErrorCode.CONFIGURATION
    assert error.details == {"reason": "corrupt_stored_record"}


# ================================================================ 公共面与纪律


def test_port_is_runtime_checkable_and_adapter_conforms(repo) -> None:
    assert isinstance(repo, HeroVersionRepository)
    import commerce_ops.infrastructure.sqlite as sqlite_pkg

    assert "SQLiteHeroVersionRepository" in sqlite_pkg.__all__
    assert sqlite_pkg.SQLiteHeroVersionRepository is SQLiteHeroVersionRepository


def test_port_module_imports_only_stdlib_and_domain_symbols() -> None:
    """AST 导入审计：Port 模块不得导入 sqlite3/os/pathlib/io/环境变量等。"""
    tree = ast.parse(_PORT_PATH.read_text(encoding="utf-8"),
                     filename=str(_PORT_PATH))
    resolved: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            resolved.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                resolved.append(node.module or "")
    forbidden = ("sqlite", "os", "pathlib", "io", "socket", "http", "urllib",
                 "subprocess", "requests", "environ")
    for name in resolved:
        lowered = name.lower()
        assert not lowered.startswith(forbidden), f"forbidden import: {name}"
        if name.startswith("commerce_ops"):
            assert name in {
                "commerce_ops.application.contracts",
                "commerce_ops.application.media.hero",
            }, f"unexpected import: {name}"


def test_unmigrated_database_fails_closed(db_path) -> None:
    database = SQLiteDatabase(db_path)
    repo = SQLiteHeroVersionRepository(database)
    with pytest.raises(CommerceOpsError) as exc:
        repo.get("hero-9001")
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "schema_not_initialized"}
    with pytest.raises(CommerceOpsError) as exc:
        repo.list(PRODUCT_KEY)
    assert exc.value.details == {"reason": "schema_not_initialized"}


def test_reads_reject_invalid_keys(repo) -> None:
    for value in (None, 123, "", "   ", "bad\x00key"):
        with pytest.raises(InvalidArgumentError):
            repo.get(value)
        with pytest.raises(InvalidArgumentError):
            repo.list(value)
    assert repo.list(PRODUCT_KEY) == ()
    assert repo.get("no-such-version") is None


# ================================================================ create_draft


def test_create_draft_partial_empty_binding_round_trips(
    database, repo, db_path,
) -> None:
    _seed_mutation(database, "mut-create-1")
    version = draft()
    created = repo.create_draft(version, source_mutation_id="mut-create-1")
    assert created == version
    fetched = repo.get(version.hero_version_id)
    assert fetched == version
    assert fetched is not None
    assert fetched.status is HeroVersionStatus.DRAFT
    assert fetched.bindings == ()
    assert fetched.created_at == T0
    assert fetched.updated_at == T0
    assert fetched.name_key == derive_hero_version_name_key(version.version_name)
    assert repo.list(PRODUCT_KEY) == (version,)
    assert _count(db_path, "hero_versions",
                  "hero_version_id = ?", (version.hero_version_id,)) == 1
    assert _count(db_path, "hero_version_bindings",
                  "hero_version_id = ?", (version.hero_version_id,)) == 0


def test_batch_list_reads_populated_versions_with_one_connection(database, repo, monkeypatch) -> None:
    _seed_mutation(database, "mut-batch-1")
    version = draft(hero_version_id="hero-batch-1", bindings=(binding("v-batch", 1),))
    repo.create_draft(version, source_mutation_id="mut-batch-1")
    original = database.connect
    calls = 0
    def connect_once():
        nonlocal calls
        calls += 1
        return original()
    monkeypatch.setattr(database, "connect", connect_once)
    batch = repo.list_for_products((PRODUCT_KEY, "missing-product"))
    assert calls == 1
    assert batch[PRODUCT_KEY] == repo.list(PRODUCT_KEY)
    assert batch[PRODUCT_KEY] == (version,)
    assert batch["missing-product"] == ()


def test_create_draft_persists_version_and_bindings_in_one_row_set(
    database, repo, db_path,
) -> None:
    _seed_mutation(database, "mut-create-2")
    version = draft(
        hero_version_id="hero-9002",
        version_name="Campaña2026",
        bindings=(binding("v-2", 2), binding("v-1", 1)),
    )
    repo.create_draft(version, source_mutation_id="mut-create-2")
    fetched = repo.get("hero-9002")
    assert fetched == version
    # 绑定按领域 canonical variant_id 升序持久化（sort_order = canonical 下标）。
    rows = _select(
        db_path,
        "SELECT variant_id, sort_order, media_sha256 FROM hero_version_bindings"
        " WHERE hero_version_id = ? ORDER BY variant_id",
        ("hero-9002",),
    )
    assert [str(r["variant_id"]) for r in rows] == ["v-1", "v-2"]
    assert [int(r["sort_order"]) for r in rows] == [0, 1]
    assert [str(r["media_sha256"]) for r in rows] == [sha(1), sha(2)]
    for row in _select(db_path,
                       "SELECT created_at FROM hero_version_bindings"
                       " WHERE hero_version_id = ?", ("hero-9002",)):
        assert str(row["created_at"]) == _T_ENCODED


def test_create_draft_rejects_non_draft_status(database, repo, db_path) -> None:
    _seed_mutation(database, "mut-create-3")
    version = draft(status=HeroVersionStatus.READY, bindings=(binding("v-1"),))
    with pytest.raises(InvalidStateError) as exc:
        repo.create_draft(version, source_mutation_id="mut-create-3")
    assert exc.value.details == {"field": "status",
                                 "reason": "create_requires_draft"}
    _assert_no_echo(exc.value, version.hero_version_id, version.version_name)
    assert _count(db_path, "hero_versions") == 0


def test_create_draft_requires_existing_source_mutation(
    database, repo, db_path,
) -> None:
    _seed_mutation(database, "mut-exists")
    with pytest.raises(NotFoundError) as exc:
        repo.create_draft(draft(), source_mutation_id="mut-missing-0001")
    assert exc.value.code is ErrorCode.NOT_FOUND
    assert exc.value.details == {"reason": "source_mutation_not_found"}
    _assert_no_echo(exc.value, "mut-missing-0001")
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0


def test_create_draft_rejects_invalid_source_mutation_token(
    database, repo,
) -> None:
    for value in (None, 7, "", "   ", "bad\x01token"):
        with pytest.raises(InvalidArgumentError):
            repo.create_draft(draft(), source_mutation_id=value)
    assert repo.list(PRODUCT_KEY) == ()


def test_create_draft_duplicate_id_and_same_content_replay_conflict(
    database, repo, db_path,
) -> None:
    _seed_mutation(database, "mut-create-5")
    version = draft(version_name="版本Uno", bindings=(binding("v-1", 1),))
    repo.create_draft(version, source_mutation_id="mut-create-5")
    # 同内容重放不得伪装为新建成功：稳定 duplicate_hero_version_id 冲突。
    with pytest.raises(ConflictError) as exc:
        repo.create_draft(version, source_mutation_id="mut-create-5")
    assert exc.value.details == {"reason": "duplicate_hero_version_id"}
    _assert_no_echo(exc.value, version.hero_version_id, version.version_name,
                    sha(1))
    assert _count(db_path, "hero_versions") == 1
    assert repo.get("hero-9001") == version


def test_create_draft_name_is_case_insensitively_unique_across_statuses(
    database, repo,
) -> None:
    _seed_mutation(database, "mut-name-1")
    _seed_mutation(database, "mut-name-2")
    first = draft(hero_version_id="hero-n1", version_name="HeroV1",
                  bindings=(binding("v-1", 1), binding("v-2", 2)))
    repo.create_draft(first, source_mutation_id="mut-name-1")
    second = draft(hero_version_id="hero-n2", version_name="herov1")
    with pytest.raises(ConflictError) as exc:
        repo.create_draft(second, source_mutation_id="mut-name-2")
    assert exc.value.details == {"reason": "duplicate_hero_version_name"}
    _assert_no_echo(exc.value, "herov1", "HeroV1")
    # promote 后名称仍占用（跨 DRAFT/READY 状态唯一）。
    ready = _ready(first, active_variants=["v-1", "v-2"])
    repo.save(first, ready)
    with pytest.raises(ConflictError) as exc:
        repo.create_draft(second, source_mutation_id="mut-name-2")
    assert exc.value.details == {"reason": "duplicate_hero_version_name"}


def test_create_draft_name_unique_only_within_one_product(
    database, repo,
) -> None:
    _seed_mutation(database, "mut-p1")
    _seed_mutation(database, "mut-p2")
    first = draft(hero_version_id="hero-p1", product_key=PRODUCT_KEY,
                  version_name="HeroV1")
    repo.create_draft(first, source_mutation_id="mut-p1")
    other = draft(hero_version_id="hero-p2", product_key=PRODUCT_OTHER,
                  version_name="herov1")
    repo.create_draft(other, source_mutation_id="mut-p2")
    assert repo.list(PRODUCT_OTHER) == (other,)


def test_create_draft_source_mutation_is_unique(database, repo) -> None:
    _seed_mutation(database, "mut-src")
    first = draft(hero_version_id="hero-s1", version_name="版本Uno")
    repo.create_draft(first, source_mutation_id="mut-src")
    second = draft(hero_version_id="hero-s2", version_name="版本Dos")
    with pytest.raises(ConflictError) as exc:
        repo.create_draft(second, source_mutation_id="mut-src")
    assert exc.value.details == {"reason": "source_mutation_already_used"}
    _assert_no_echo(exc.value, "mut-src", "hero-s2", "版本Dos")
    assert repo.get("hero-s2") is None


def test_create_draft_injected_failure_rolls_back_whole_transaction(
    database, repo, db_path, monkeypatch,
) -> None:
    _seed_mutation(database, "mut-rollback")
    version = draft(bindings=(binding("v-1", 1), binding("v-2", 2)))
    # 版本行插入成功后在绑定插入处注入失败：版本行也必须整体回滚。
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "INSERT INTO hero_version_bindings")
    with pytest.raises(CommerceOpsError) as exc:
        repo.create_draft(version, source_mutation_id="mut-rollback")
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0
    assert repo.get("hero-9001") is None


def test_create_draft_probe_storage_failure_maps_to_storage_failure(
    database, repo, db_path, monkeypatch,
) -> None:
    """探测查询本身的 sqlite3 故障（如 authorizer 拒绝读 mutation_intents）必须
    映射为固定 storage_failure，不得吞掉后误报 source_mutation_not_found。"""
    _seed_mutation(database, "mut-probe-ok")
    version = draft(bindings=(binding("v-1", 1),))
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "SELECT 1 FROM mutation_intents")
    with pytest.raises(CommerceOpsError) as exc:
        repo.create_draft(version, source_mutation_id="mut-probe-ok")
    assert isinstance(exc.value, ConfigurationError)
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    _assert_no_echo(exc.value, "injected", "not authorized",
                    version.hero_version_id, "mut-probe-ok")
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0


def test_create_draft_classification_probe_failure_maps_to_storage_failure(
    database, repo, db_path, monkeypatch,
) -> None:
    """IntegrityError 回滚后的分类探测同样不得吞掉查询故障：注入 INSERT 冲突后
    再让分类探测 SELECT 失败 → 固定 storage_failure（不误报不存在/冲突）。"""
    _seed_mutation(database, "mut-cls-ok")
    real_connect = database.connect
    state = {"phase": 1}

    class _ProxyConnection:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def __getattr__(self, name: str):
            return getattr(self._conn, name)

        def execute(self, sql: object, *parameters: object):
            text = sql if isinstance(sql, str) else ""
            if state["phase"] == 1 and text.lstrip().startswith(
                "INSERT INTO hero_versions"
            ):
                state["phase"] = 2
                raise sqlite3.IntegrityError("UNIQUE constraint failed (injected)")
            if state["phase"] == 2 and text.lstrip().startswith(
                "SELECT 1 FROM mutation_intents"
            ):
                state["phase"] = 3
                raise sqlite3.OperationalError("not authorized (injected)")
            return self._conn.execute(sql, *parameters)

    def failing_connect():
        return _ProxyConnection(real_connect())

    monkeypatch.setattr(database, "connect", failing_connect)
    version = draft(bindings=(binding("v-1", 1),))
    with pytest.raises(CommerceOpsError) as exc:
        repo.create_draft(version, source_mutation_id="mut-cls-ok")
    assert isinstance(exc.value, ConfigurationError)
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    _assert_no_echo(exc.value, "injected", "UNIQUE", "not authorized",
                    version.hero_version_id, "mut-cls-ok")
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0


def test_save_rename_probe_storage_failure_maps_to_storage_failure(
    database, repo, db_path, monkeypatch,
) -> None:
    """save 改名探测查询故障 → 固定 storage_failure，存储零变化。"""
    _seed_mutation(database, "mut-save-probe-1")
    _seed_mutation(database, "mut-save-probe-2")
    first = draft(hero_version_id="hero-probe-1", version_name="NombreUno")
    repo.create_draft(first, source_mutation_id="mut-save-probe-1")
    second = draft(hero_version_id="hero-probe-2", version_name="NombreDos",
                   bindings=(binding("v-1", 1),))
    repo.create_draft(second, source_mutation_id="mut-save-probe-2")
    _install_oneshot_sql_failure(
        monkeypatch, database,
        "SELECT 1 FROM hero_versions WHERE product_key",
    )
    with pytest.raises(CommerceOpsError) as exc:
        repo.save(second, second.rename("NombreTres", at=T1))
    assert isinstance(exc.value, ConfigurationError)
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    _assert_no_echo(exc.value, "injected", "NombreTres", "hero-probe-2")
    assert repo.get("hero-probe-1") == first
    assert repo.get("hero-probe-2") == second


# ================================================================ save


def test_save_draft_content_update_replaces_bindings_and_name_atomically(
    database, repo, db_path,
) -> None:
    _seed_mutation(database, "mut-save-1")
    original = draft(bindings=(binding("v-1", 1), binding("v-2", 2)))
    repo.create_draft(original, source_mutation_id="mut-save-1")
    edited = original.rename("NuevoNombre", at=T1)
    edited = edited.set_binding(binding("v-3", 3), at=T1)
    edited = edited.remove_binding("v-2", at=T1)
    saved = repo.save(original, edited)
    assert saved == edited
    fetched = repo.get("hero-9001")
    assert fetched == edited
    assert [b.variant_id for b in fetched.bindings] == ["v-1", "v-3"]
    assert fetched.updated_at == T1
    rows = _select(db_path,
                   "SELECT variant_id, sort_order FROM hero_version_bindings"
                   " WHERE hero_version_id = ? ORDER BY variant_id",
                   ("hero-9001",))
    assert [(str(r["variant_id"]), int(r["sort_order"])) for r in rows] == [
        ("v-1", 0), ("v-3", 1),
    ]


def test_save_draft_noop_is_idempotent_and_writes_nothing(
    database, repo, db_path,
) -> None:
    _seed_mutation(database, "mut-save-2")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-save-2")
    assert repo.save(original, original) == original
    fetched = repo.get("hero-9001")
    assert fetched == original
    assert fetched.updated_at == T0
    binding_rows = _select(
        db_path, "SELECT created_at FROM hero_version_bindings"
        " WHERE hero_version_id = ?", ("hero-9001",))
    assert [str(r["created_at"]) for r in binding_rows] == [_T_ENCODED]


def test_save_stale_previous_conflicts_and_leaves_storage_unchanged(
    database, repo,
) -> None:
    _seed_mutation(database, "mut-save-3")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-save-3")
    first_edit = original.rename("PrimerNombre", at=T1)
    repo.save(original, first_edit)
    # 用最初（旧）快照再保存 → 稳定冲突，不 last-write-wins。
    stale_edit = original.rename("SegundoNombre", at=T2)
    with pytest.raises(ConflictError) as exc:
        repo.save(original, stale_edit)
    assert exc.value.details == {"reason": "hero_version_changed"}
    fetched = repo.get("hero-9001")
    assert fetched == first_edit
    assert fetched.version_name == "PrimerNombre"


def test_save_missing_version_is_not_found(database, repo) -> None:
    _seed_mutation(database, "mut-save-4")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-save-4")
    repo.delete_draft(original)
    edited = original.rename("DespuesDeBorrar", at=T1)
    with pytest.raises(NotFoundError) as exc:
        repo.save(original, edited)
    assert exc.value.code is ErrorCode.NOT_FOUND
    assert exc.value.details == {"reason": "hero_version_not_found"}


def test_save_promotes_draft_to_ready_and_reads_back(database, repo) -> None:
    _seed_mutation(database, "mut-promote-1")
    original = draft(bindings=(binding("v-1", 1), binding("v-2", 2)))
    repo.create_draft(original, source_mutation_id="mut-promote-1")
    ready = _ready(original, active_variants=["v-1", "v-2"])
    repo.save(original, ready)
    fetched = repo.get("hero-9001")
    assert fetched == ready
    assert fetched.status is HeroVersionStatus.READY
    assert fetched.updated_at == T1
    assert [b.variant_id for b in fetched.bindings] == ["v-1", "v-2"]


def test_save_promote_may_carry_draft_content_changes_in_one_save(
    database, repo,
) -> None:
    _seed_mutation(database, "mut-promote-2")
    original = draft(bindings=(binding("v-1", 1), binding("v-2", 2)))
    repo.create_draft(original, source_mutation_id="mut-promote-2")
    renamed = original.rename("NombreFormal", at=T1)
    ready = _ready(renamed, active_variants=["v-1", "v-2"], at=T1)
    repo.save(original, ready)
    fetched = repo.get("hero-9001")
    assert fetched == ready
    assert fetched.status is HeroVersionStatus.READY
    assert fetched.version_name == "NombreFormal"


def test_save_rejects_promoting_a_version_without_bindings(
    database, repo, db_path,
) -> None:
    _seed_mutation(database, "mut-promote-3")
    original = draft()
    repo.create_draft(original, source_mutation_id="mut-promote-3")
    empty_ready = HeroVersion(
        hero_version_id=original.hero_version_id,
        product_key=original.product_key,
        version_name=original.version_name,
        created_by=original.created_by,
        created_at=original.created_at,
        status=HeroVersionStatus.READY,
        bindings=(),
        updated_at=T1,
    )
    with pytest.raises(InvalidStateError) as exc:
        repo.save(original, empty_ready)
    assert exc.value.details == {"field": "bindings", "reason": "empty_bindings"}
    fetched = repo.get("hero-9001")
    assert fetched == original
    assert fetched.status is HeroVersionStatus.DRAFT


def test_save_archives_ready_preserving_name_and_bindings(
    database, repo,
) -> None:
    _seed_mutation(database, "mut-arch-1")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-arch-1")
    ready = _ready(original, active_variants=["v-1"])
    repo.save(original, ready)
    archived = ready.archive(at=T2)
    repo.save(ready, archived)
    fetched = repo.get("hero-9001")
    assert fetched == archived
    assert fetched.status is HeroVersionStatus.ARCHIVED
    assert fetched.version_name == original.version_name
    assert fetched.bindings == original.bindings
    assert fetched.updated_at == T2


def test_save_rejects_illegal_status_transitions(database, repo) -> None:
    _seed_mutation(database, "mut-illegal-1")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-illegal-1")
    ready = _ready(original, active_variants=["v-1"])
    repo.save(original, ready)
    archived = ready.archive(at=T2)
    repo.save(ready, archived)

    def snapshot(status: HeroVersionStatus, *,
                 updated_at: dt.datetime = T3,
                 name: str | None = None,
                 bindings_: tuple[HeroVersionBinding, ...] | None = None,
                 version_id: str | None = None) -> HeroVersion:
        return HeroVersion(
            hero_version_id=(version_id if version_id is not None
                             else archived.hero_version_id),
            product_key=archived.product_key,
            version_name=(name if name is not None else archived.version_name),
            created_by=archived.created_by,
            created_at=archived.created_at,
            status=status,
            bindings=(archived.bindings if bindings_ is None else bindings_),
            updated_at=updated_at,
        )

    cases: list[tuple[HeroVersion, HeroVersion]] = [
        # READY -> READY（含 no-op 触碰）非法。
        (ready, snapshot(HeroVersionStatus.READY)),
        # DRAFT -> ARCHIVED 非法（跳级）。
        (original, snapshot(HeroVersionStatus.ARCHIVED,
                            version_id=original.hero_version_id,
                            name=original.version_name)),
        # ARCHIVED 终态无任何后继：-> DRAFT / READY / ARCHIVED 均非法。
        (archived, snapshot(HeroVersionStatus.DRAFT)),
        (archived, snapshot(HeroVersionStatus.READY)),
        (archived, snapshot(HeroVersionStatus.ARCHIVED)),
    ]
    for previous, current in cases:
        with pytest.raises(InvalidStateError) as exc:
            repo.save(previous, current)
        assert exc.value.details == {"field": "status",
                                     "reason": "illegal_status_transition"}
    # 存储状态未被任何非法 save 改动。
    assert repo.get("hero-9001") == archived


def test_save_archive_cannot_rename_or_rebind_terminal_content(
    database, repo,
) -> None:
    _seed_mutation(database, "mut-arch-2")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-arch-2")
    ready = _ready(original, active_variants=["v-1"])
    repo.save(original, ready)
    renamed_archived = HeroVersion(
        hero_version_id=ready.hero_version_id,
        product_key=ready.product_key,
        version_name="NombreRenombrado",
        created_by=ready.created_by,
        created_at=ready.created_at,
        status=HeroVersionStatus.ARCHIVED,
        bindings=ready.bindings,
        updated_at=T2,
    )
    with pytest.raises(InvalidStateError) as exc:
        repo.save(ready, renamed_archived)
    assert exc.value.details == {"field": "version_name",
                                 "reason": _REASON_RENAME_REQUIRES_DRAFT}
    rebound_archived = HeroVersion(
        hero_version_id=ready.hero_version_id,
        product_key=ready.product_key,
        version_name=ready.version_name,
        created_by=ready.created_by,
        created_at=ready.created_at,
        status=HeroVersionStatus.ARCHIVED,
        bindings=(binding("v-9", 9),),
        updated_at=T2,
    )
    with pytest.raises(InvalidStateError) as exc:
        repo.save(ready, rebound_archived)
    assert exc.value.details == {"field": "bindings",
                                 "reason": _REASON_EDIT_REQUIRES_DRAFT}
    assert repo.get("hero-9001") == ready


def test_save_rejects_updated_at_moving_backwards(database, repo) -> None:
    _seed_mutation(database, "mut-time-1")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-time-1")
    edited = original.rename("Adelante", at=T1)
    repo.save(original, edited)
    # 手工构造时间倒退的 current（updated_at 回到创建时刻，早于 edited.updated_at）。
    regressed = HeroVersion(
        hero_version_id=original.hero_version_id,
        product_key=original.product_key,
        version_name="HaciaAtras",
        created_by=original.created_by,
        created_at=original.created_at,
        status=HeroVersionStatus.DRAFT,
        bindings=original.bindings,
        updated_at=T0,
    )
    with pytest.raises(InvalidStateError) as exc:
        repo.save(edited, regressed)
    assert exc.value.details == {"field": "updated_at",
                                 "reason": _REASON_INVALID_TIMELINE}
    assert repo.get("hero-9001") == edited


def test_save_rejects_identity_or_creation_audit_drift(database, repo) -> None:
    _seed_mutation(database, "mut-id-1")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-id-1")
    drifts = [
        dict(hero_version_id="hero-otra-id"),
        dict(product_key=PRODUCT_OTHER),
        dict(created_by="otro-actor"),
        dict(created_at=T2),
    ]
    for drift in drifts:
        updated_at = T1 if "created_at" not in drift else None
        current = draft(
            hero_version_id=drift.get("hero_version_id",
                                      original.hero_version_id),
            product_key=drift.get("product_key", original.product_key),
            version_name=original.version_name,
            created_by=drift.get("created_by", original.created_by),
            created_at=drift.get("created_at", original.created_at),
            bindings=original.bindings,
            updated_at=updated_at,
        )
        with pytest.raises(InvalidArgumentError):
            repo.save(original, current)
    assert repo.get("hero-9001") == original


def test_save_rename_into_occupied_name_conflicts(database, repo) -> None:
    _seed_mutation(database, "mut-occ-1")
    _seed_mutation(database, "mut-occ-2")
    first = draft(hero_version_id="hero-occ-1", version_name="NombreOcupado")
    repo.create_draft(first, source_mutation_id="mut-occ-1")
    second = draft(hero_version_id="hero-occ-2", version_name="NombreLibre",
                   bindings=(binding("v-1", 1),))
    repo.create_draft(second, source_mutation_id="mut-occ-2")
    # 把第二个 DRAFT 改名成第一个的名字（大小写不同）→ 冲突，存储零变化。
    with pytest.raises(ConflictError) as exc:
        repo.save(second, second.rename("nombreocupado", at=T1))
    assert exc.value.details == {"reason": "duplicate_hero_version_name"}
    assert repo.get("hero-occ-2") == second
    assert repo.get("hero-occ-1") == first


def test_save_injected_failure_rolls_back_keeping_old_content(
    database, repo, db_path, monkeypatch,
) -> None:
    _seed_mutation(database, "mut-save-rb")
    original = draft(bindings=(binding("v-1", 1), binding("v-2", 2)))
    repo.create_draft(original, source_mutation_id="mut-save-rb")
    edited = original.rename("NombreNuevo", at=T1)
    edited = edited.set_binding(binding("v-3", 3), at=T1)
    # 绑定 DELETE 成功后、重建 INSERT 处注入失败：名称/绑定/时间全部回滚。
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "INSERT INTO hero_version_bindings")
    with pytest.raises(CommerceOpsError) as exc:
        repo.save(original, edited)
    assert exc.value.details == {"reason": "storage_failure"}
    fetched = repo.get("hero-9001")
    assert fetched == original
    assert [b.variant_id for b in fetched.bindings] == ["v-1", "v-2"]
    assert fetched.version_name == original.version_name


def test_save_concurrent_cas_exactly_one_writer_wins(database, repo) -> None:
    """两个线程从同一 DRAFT 快照并发改名：恰一个成功、一个稳定 ConflictError，
    终态 = 胜者内容（不 last-write-wins）。"""
    _seed_mutation(database, "mut-race")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-race")
    start = threading.Barrier(3)  # 两个 save 同时被放行（主线程 + 两个 worker）
    outcomes: list[Exception | None] = [None, None]
    winner_names: list[str] = []

    def worker(index: int, name: str, at: dt.datetime) -> None:
        try:
            start.wait()
            repo.save(original, original.rename(name, at=at))
            outcomes[index] = None
            winner_names.append(name)
        except Exception as exc:  # noqa: BLE001 - 线程内收集断言
            outcomes[index] = exc

    thread_a = threading.Thread(target=worker, args=(0, "NombreA", T1))
    thread_b = threading.Thread(target=worker, args=(1, "NombreB", T2))
    thread_a.start()
    thread_b.start()
    start.wait()  # 放行两个 save 竞争
    thread_a.join()
    thread_b.join()
    successes = [outcome for outcome in outcomes if outcome is None]
    failures = [outcome for outcome in outcomes if outcome is not None]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], ConflictError)
    assert failures[0].details == {"reason": "hero_version_changed"}
    assert len(winner_names) == 1
    fetched = repo.get("hero-9001")
    assert fetched.version_name == winner_names[0]
    assert fetched.updated_at in (T1, T2)


# ================================================================ delete_draft


def test_delete_draft_removes_bindings_then_version(database, repo,
                                                     db_path) -> None:
    _seed_mutation(database, "mut-del-1")
    original = draft(bindings=(binding("v-1", 1), binding("v-2", 2)))
    repo.create_draft(original, source_mutation_id="mut-del-1")
    assert repo.delete_draft(original) is None
    assert repo.get("hero-9001") is None
    assert repo.list(PRODUCT_KEY) == ()
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0


def test_delete_draft_stale_or_promoted_previous_conflicts(
    database, repo,
) -> None:
    _seed_mutation(database, "mut-del-2")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-del-2")
    ready = _ready(original, active_variants=["v-1"])
    repo.save(original, ready)
    # 已被 promote：旧 DRAFT 快照删除 → fail-closed conflict，行保留。
    with pytest.raises(ConflictError) as exc:
        repo.delete_draft(original)
    assert exc.value.details == {"reason": "hero_version_changed"}
    assert repo.get("hero-9001") == ready


def test_delete_draft_edited_previous_conflicts(database, repo) -> None:
    _seed_mutation(database, "mut-del-2b")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-del-2b")
    edited = original.rename("NuevoBorrador", at=T1)
    repo.save(original, edited)
    with pytest.raises(ConflictError) as exc:
        repo.delete_draft(original)
    assert exc.value.details == {"reason": "hero_version_changed"}
    assert repo.get("hero-9001") == edited


def test_delete_draft_twice_or_missing_is_not_found(database, repo) -> None:
    _seed_mutation(database, "mut-del-3")
    original = draft()
    repo.create_draft(original, source_mutation_id="mut-del-3")
    repo.delete_draft(original)
    with pytest.raises(NotFoundError) as exc:
        repo.delete_draft(original)
    assert exc.value.code is ErrorCode.NOT_FOUND
    assert exc.value.details == {"reason": "hero_version_not_found"}
    never = draft(hero_version_id="hero-del-nil")
    with pytest.raises(NotFoundError):
        repo.delete_draft(never)


def test_delete_draft_rejects_terminal_previous(database, repo) -> None:
    _seed_mutation(database, "mut-del-4")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-del-4")
    ready = _ready(original, active_variants=["v-1"])
    repo.save(original, ready)
    with pytest.raises(InvalidStateError) as exc:
        repo.delete_draft(ready)
    assert exc.value.details == {"field": "status",
                                 "reason": "delete_requires_draft"}
    assert repo.get("hero-9001") == ready


def test_delete_draft_rejects_non_hero_version_argument(database, repo) -> None:
    _seed_mutation(database, "mut-del-6")
    original = draft()
    repo.create_draft(original, source_mutation_id="mut-del-6")
    with pytest.raises(InvalidArgumentError):
        repo.delete_draft("hero-9001")  # type: ignore[arg-type]
    assert repo.get("hero-9001") == original


def test_delete_draft_injected_failure_rolls_back_zero_deletion(
    database, repo, db_path, monkeypatch,
) -> None:
    _seed_mutation(database, "mut-del-5")
    original = draft(bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-del-5")
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "DELETE FROM hero_version_bindings")
    with pytest.raises(CommerceOpsError) as exc:
        repo.delete_draft(original)
    assert exc.value.details == {"reason": "storage_failure"}
    assert repo.get("hero-9001") == original
    assert _count(db_path, "hero_version_bindings",
                  "hero_version_id = ?", ("hero-9001",)) == 1


# ================================================================ 顺序与读取


def test_list_is_ordered_by_created_at_then_hero_version_id(
    database, repo,
) -> None:
    for index, (version_id, version_name, created_at) in enumerate([
        ("hero-list-b", "版本Beta", T1),
        ("hero-list-a", "版本Alpha", T1),
        ("hero-list-d", "版本Delta", T2),
        ("hero-list-c", "版本Gamma", T3),
    ], start=1):
        _seed_mutation(database, f"mut-list-{index}")
        repo.create_draft(draft(
            hero_version_id=version_id,
            version_name=version_name,
            created_at=created_at,
            bindings=(binding(f"v-{index}"),),
        ), source_mutation_id=f"mut-list-{index}")
    assert [v.hero_version_id for v in repo.list(PRODUCT_KEY)] == [
        "hero-list-a", "hero-list-b", "hero-list-d", "hero-list-c",
    ]
    assert repo.list(PRODUCT_OTHER) == ()


def test_get_returns_bindings_in_canonical_variant_order(
    database, repo, db_path,
) -> None:
    _seed_mutation(database, "mut-order")
    version = draft(bindings=(binding("v-b", 2), binding("v-a", 1),
                              binding("v-c", 3)))
    repo.create_draft(version, source_mutation_id="mut-order")
    # 物理行序/物理 sort_order 被外部搅乱（DRAFT 期重建）后读取仍 canonical。
    conn = _raw(db_path)
    try:
        conn.execute("DELETE FROM hero_version_bindings WHERE hero_version_id = ?",
                     ("hero-9001",))
        for sort_order, (variant_id, media_sha) in (
            (5, ("v-c", sha(3))), (7, ("v-a", sha(1))), (9, ("v-b", sha(2))),
        ):
            conn.execute(
                "INSERT INTO hero_version_bindings (hero_version_id, variant_id,"
                " sort_order, media_sha256, created_at) VALUES (?, ?, ?, ?, ?)",
                ("hero-9001", variant_id, sort_order, media_sha,
                 "2026-02-01T09:00:00.000000+00:00"),
            )
    finally:
        conn.close()
    fetched = repo.get("hero-9001")
    assert [b.variant_id for b in fetched.bindings] == ["v-a", "v-b", "v-c"]


def test_reads_round_trip_stage3_style_ready_row(database, repo,
                                                  db_path) -> None:
    """初始 Apply 形态（DRAFT + sort_order=0 绑定 + 同事务转 READY）可被读取。"""
    _seed_mutation(database, "mut-apply-1")
    conn = _raw(db_path, foreign_keys=True)
    try:
        conn.execute(
            "INSERT INTO hero_versions (hero_version_id, product_key,"
            " version_name, name_key, source_mutation_id, status, created_by,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'draft', ?, ?, ?)",
            ("hero-apply-1", PRODUCT_KEY, "首版主图",
             derive_hero_version_name_key("首版主图"), "mut-apply-1", "alice",
             _T_ENCODED, _T_ENCODED),
        )
        for variant_id, media_sha in (("v-b", sha(2)), ("v-a", sha(1))):
            conn.execute(
                "INSERT INTO hero_version_bindings (hero_version_id, variant_id,"
                " sort_order, media_sha256, created_at) VALUES (?, ?, 0, ?, ?)",
                ("hero-apply-1", variant_id, media_sha, _T_ENCODED),
            )
        conn.execute(
            "UPDATE hero_versions SET status = 'ready'"
            " WHERE hero_version_id = ?",
            ("hero-apply-1",),
        )
    finally:
        conn.close()
    fetched = repo.get("hero-apply-1")
    assert fetched is not None
    assert fetched.status is HeroVersionStatus.READY
    assert fetched.version_name == "首版主图"
    assert [b.variant_id for b in fetched.bindings] == ["v-a", "v-b"]
    # READY 可显式克隆为新 DRAFT（领域层），再经 Repository 新建（新 mutation）。
    _seed_mutation(database, "mut-clone-1")
    clone = fetched.clone(
        new_hero_version_id="hero-clone-1",
        new_version_name="首版主图2",
        new_created_by="bob",
        new_created_at=T1,
    )
    repo.create_draft(clone, source_mutation_id="mut-clone-1")
    assert repo.get("hero-clone-1") == clone


# ================================================================ 损坏行防御


def _assemble_corrupt_cases(database: SQLiteDatabase, repo, db_path: str,
                            case: str) -> None:
    """装配单个损坏行变体（每种用独立 version/source mutation 隔离）。"""
    _seed_mutation(database, f"mut-corrupt-{case}")
    version_id = f"hero-bad-{case}"
    repo.create_draft(
        draft(hero_version_id=version_id, version_name=f"版本{case}",
              bindings=(binding("v-1", 1),)),
        source_mutation_id=f"mut-corrupt-{case}",
    )
    if case == "status":  # 坏状态文本（绕过 CHECK 与状态 trigger）。
        _drop_table_triggers(db_path, "hero_versions")
        conn = _raw(db_path, ignore_checks=True)
        conn.execute("UPDATE hero_versions SET status = 'weird'"
                     " WHERE hero_version_id = ?", (version_id,))
        conn.close()
    elif case == "namekey":  # name_key 与版本名 casefold 漂移。
        conn = _raw(db_path)
        conn.execute("UPDATE hero_versions SET name_key = 'drifted-key'"
                     " WHERE hero_version_id = ?", (version_id,))
        conn.close()
    elif case == "name":  # 版本名违反 V2 10.3（'!'）但数据库层合法。
        conn = _raw(db_path)
        conn.execute("UPDATE hero_versions SET version_name = 'Nombre!Raro'"
                     " WHERE hero_version_id = ?", (version_id,))
        conn.close()
    elif case == "time":  # 坏时间（updated_at 文本序仍 >= created_at）。
        conn = _raw(db_path)
        conn.execute("UPDATE hero_versions SET updated_at = 'z-not-a-time'"
                     " WHERE hero_version_id = ?", (version_id,))
        conn.close()
    elif case == "sha":  # 非法绑定 sha（大写；绕过绑定 CHECK）。
        _replace_binding_row(db_path, version_id, ignore_checks=True,
                             media_sha256="Z" * 64)
    elif case == "sortorder":  # 非法 sort_order（负数；绕过 CHECK）。
        _replace_binding_row(db_path, version_id, ignore_checks=True,
                             sort_order=-1)
    elif case == "bindingtime":  # 非法绑定时间文本（无 CHECK；解码严格拒绝）。
        _replace_binding_row(db_path, version_id, created_at="nonsense-time")
    elif case == "nobindings":  # 终态 READY 零绑定。
        conn = _raw(db_path)
        conn.execute("DELETE FROM hero_version_bindings WHERE hero_version_id = ?",
                     (version_id,))
        conn.execute("UPDATE hero_versions SET status = 'ready'"
                     " WHERE hero_version_id = ?", (version_id,))
        conn.close()


def _replace_binding_row(db_path: str, hero_version_id: str, *,
                         ignore_checks: bool = False,
                         media_sha256: str | None = None,
                         sort_order: int | None = None,
                         created_at: str | None = None) -> None:
    conn = _raw(db_path, ignore_checks=ignore_checks)
    try:
        conn.execute("DELETE FROM hero_version_bindings WHERE hero_version_id = ?",
                     (hero_version_id,))
        conn.execute(
            "INSERT INTO hero_version_bindings (hero_version_id, variant_id,"
            " sort_order, media_sha256, created_at) VALUES (?, ?, ?, ?, ?)",
            (hero_version_id, "v-1",
             sort_order if sort_order is not None else 0,
             media_sha256 if media_sha256 is not None else sha(1),
             created_at if created_at is not None else _T_ENCODED),
        )
    finally:
        conn.close()


def test_corrupt_stored_rows_fail_closed_on_get_and_list(
    database, repo, db_path,
) -> None:
    for case in ("status", "namekey", "name", "time", "sha", "sortorder",
                 "bindingtime", "nobindings"):
        _assemble_corrupt_cases(database, repo, db_path, case)
        version_id = f"hero-bad-{case}"
        with pytest.raises(ConfigurationError) as exc:
            repo.get(version_id)
        _assert_corrupt(exc.value)
        with pytest.raises(ConfigurationError) as exc:
            repo.list(PRODUCT_KEY)
        _assert_corrupt(exc.value)


def test_corrupt_stored_rows_fail_closed_on_cas_writes(
    database, repo, db_path,
) -> None:
    for case in ("status", "time", "nobindings"):
        _assemble_corrupt_cases(database, repo, db_path, case)
        version_id = f"hero-bad-{case}"
        ghost = draft(hero_version_id=version_id, version_name="Fantasma")
        with pytest.raises(ConfigurationError) as exc:
            repo.save(ghost, ghost.rename("Fantasma2", at=T1))
        _assert_corrupt(exc.value)
        with pytest.raises(ConfigurationError) as exc:
            repo.delete_draft(ghost)
        _assert_corrupt(exc.value)
        # 损坏行未被静默修复或删除。
        assert _count(db_path, "hero_versions",
                      "hero_version_id = ?", (version_id,)) == 1


def test_corrupt_duplicate_binding_rows_fail_closed(database, repo,
                                                     db_path) -> None:
    """PK 被破坏后同一 Variant 出现重复绑定行 → decode fail-closed。"""
    _seed_mutation(database, "mut-dup-binding")
    base = draft(hero_version_id="hero-dup", version_name="版本Dup",
                 bindings=(binding("v-1", 1),))
    repo.create_draft(base, source_mutation_id="mut-dup-binding")
    conn = _raw(db_path, foreign_keys=False)
    try:
        conn.execute("DROP TABLE hero_version_bindings")
        conn.execute(
            "CREATE TABLE hero_version_bindings ("
            " hero_version_id TEXT NOT NULL,"
            " variant_id TEXT NOT NULL,"
            " sort_order INTEGER NOT NULL CHECK (typeof(sort_order) = 'integer')"
            " CHECK (sort_order >= 0),"
            " media_sha256 TEXT NOT NULL"
            " CHECK (length(media_sha256) = 64 AND media_sha256 NOT GLOB"
            " '*[^0-9a-f]*'),"
            " created_at TEXT NOT NULL)"
        )
        for media_sha in (sha(1), sha(2)):
            conn.execute(
                "INSERT INTO hero_version_bindings (hero_version_id, variant_id,"
                " sort_order, media_sha256, created_at) VALUES (?, ?, 0, ?, ?)",
                ("hero-dup", "v-1", media_sha, _T_ENCODED),
            )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("hero-dup")
    _assert_corrupt(exc.value)
    assert exc.value.__cause__ is not None


def test_corrupt_row_errors_never_echo_row_values(database, repo,
                                                  db_path) -> None:
    _seed_mutation(database, "mut-corrupt-echo")
    version = draft(hero_version_id="hero-echo", version_name="版本Echo",
                    bindings=(binding("v-1", 1),))
    repo.create_draft(version, source_mutation_id="mut-corrupt-echo")
    _drop_table_triggers(db_path, "hero_versions")
    conn = _raw(db_path, ignore_checks=True)
    conn.execute("UPDATE hero_versions SET status = 'broken'"
                 " WHERE hero_version_id = ?", ("hero-echo",))
    conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("hero-echo")
    _assert_corrupt(exc.value)
    _assert_no_echo(exc.value, "hero-echo", "版本Echo", sha(1), "v-1",
                    "hero-repo.db", "broken")


def test_save_identity_mismatch_errors_do_not_echo(database, repo) -> None:
    _seed_mutation(database, "mut-echo-id")
    original = draft(hero_version_id="hero-echo2", version_name="版本Echo2",
                     bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-echo-id")
    other_product = draft(hero_version_id="hero-echo2",
                          product_key=PRODUCT_OTHER,
                          version_name=original.version_name,
                          bindings=original.bindings)
    with pytest.raises(InvalidArgumentError) as exc:
        repo.save(original, other_product)
    _assert_no_echo(exc.value, PRODUCT_OTHER, original.product_key,
                    original.version_name, "hero-echo2")


# ================================================================ 状态机整体流


def test_full_lifecycle_create_edit_promote_archive_clone_delete(
    database, repo,
) -> None:
    """完整生命周期：DRAFT(空) → 编辑 → READY → ARCHIVED → 克隆新 DRAFT →
    克隆编辑 → 删除；终态行不可删除（InvalidStateError/冲突）。"""
    _seed_mutation(database, "mut-life-1")
    empty = draft(hero_version_id="hero-life", version_name="版本Life")
    repo.create_draft(empty, source_mutation_id="mut-life-1")
    partial = empty.set_binding(binding("v-1", 1), at=T1)
    repo.save(empty, partial)
    complete = partial.set_binding(binding("v-2", 2), at=T2)
    repo.save(partial, complete)
    ready = _ready(complete, active_variants=["v-1", "v-2"], at=T2)
    repo.save(complete, ready)
    archived = ready.archive(at=T3)
    repo.save(ready, archived)
    assert repo.get("hero-life").status is HeroVersionStatus.ARCHIVED
    # 终态不可删除：ARCHIVED previous 直接拒绝；旧 DRAFT 快照 → 冲突。
    with pytest.raises(InvalidStateError):
        repo.delete_draft(archived)
    with pytest.raises(ConflictError):
        repo.delete_draft(complete)
    # READY/ARCHIVED 显式克隆为新 DRAFT（新 mutation 来源，复用绑定不复制 Blob）。
    _seed_mutation(database, "mut-life-2")
    clone = archived.clone(
        new_hero_version_id="hero-life-2",
        new_version_name="版本Life2",
        new_created_by="bob",
        new_created_at=T3,
    )
    repo.create_draft(clone, source_mutation_id="mut-life-2")
    assert repo.get("hero-life-2").bindings == archived.bindings
    edited = clone.rename("版本Life3", at=T3)
    repo.save(clone, edited)
    repo.delete_draft(edited)
    assert repo.get("hero-life-2") is None
    assert repo.get("hero-life").status is HeroVersionStatus.ARCHIVED


# ================================================================ 独立媒体来源种子


_FINGERPRINT = "ab" * 32  # 64 位小写十六进制（media_mutations CHECK）。


def _seed_hero_source_mutation(db_path: str, mutation_id: str, *,
                               product_key: str = PRODUCT_KEY,
                               object_id: str, action: str = "create_draft",
                               operation: str = "media.hero.mutate",
                               status: str = "completed",
                               needs_review_reason: str | None = None,
                               idempotency_key: str | None = None) -> str:
    """直接写入一条 media_mutations 台账行（completed create_draft 默认；独立
    Hero mutation 来源种子），返回 mutation_id。"""
    reason = needs_review_reason
    if status == "needs_review" and reason is None:
        reason = "policy-hold"
    conn = _raw(db_path, foreign_keys=True)
    try:
        conn.execute(
            "INSERT INTO media_mutations (mutation_id, operation, action,"
            " idempotency_key, request_fingerprint, actor, source, request_id,"
            " triggered_by, product_key, object_id, status, needs_review_reason,"
            " occurred_at) VALUES (?, ?, ?, ?, ?, 'alice', 'web', ?, NULL, ?,"
            " ?, ?, ?, ?)",
            (mutation_id, operation, action,
             idempotency_key if idempotency_key is not None
             else f"idem-{mutation_id}",
             _FINGERPRINT, f"req-{mutation_id}", product_key, object_id,
             status, reason, _T_ENCODED),
        )
    finally:
        conn.close()
    return mutation_id


def _locked_create(database: SQLiteDatabase, repo,
                   version: HeroVersion, source_hero_mutation_id: str) -> None:
    """在显式事务内 create_draft_locked 并正常提交（模拟媒体提交器外层事务）。"""
    conn = database.connect()
    try:
        with database.transaction(conn):
            repo.create_draft_locked(conn, version,
                                     source_hero_mutation_id=source_hero_mutation_id)
    finally:
        conn.close()


def _source_columns(db_path: str, hero_version_id: str) -> tuple[object, object]:
    row = _select(db_path,
                  "SELECT source_mutation_id, source_hero_mutation_id"
                  " FROM hero_versions WHERE hero_version_id = ?",
                  (hero_version_id,))
    assert len(row) == 1
    return (row[0]["source_mutation_id"], row[0]["source_hero_mutation_id"])


# ================================================================ 事务门禁


def test_locked_writes_reject_connections_without_active_transaction(
    database, repo, db_path,
) -> None:
    """真连接未处于显式事务 → InvalidStateError requires_transaction；无 sqlite3
    事务语义的任意对象 → InvalidArgumentError conn/invalid_type（原语自身不
    begin/commit；也不允许在 autocommit 连接上裸写）。"""
    _seed_hero_source_mutation(db_path, "mm-txn-1", object_id="hero-txn")
    version = draft(hero_version_id="hero-txn")
    conn = database.connect()
    try:
        assert not conn.in_transaction
        with pytest.raises(InvalidStateError) as exc:
            repo.create_draft_locked(conn, version,
                                     source_hero_mutation_id="mm-txn-1")
        assert exc.value.details == {"reason": "requires_transaction"}
        _assert_no_echo(exc.value, "hero-txn", "mm-txn-1")
        with pytest.raises(InvalidStateError) as exc:
            repo.save_locked(conn, version, version)
        assert exc.value.details == {"reason": "requires_transaction"}
        with pytest.raises(InvalidStateError) as exc:
            repo.delete_draft_locked(conn, version)
        assert exc.value.details == {"reason": "requires_transaction"}
    finally:
        conn.close()
    # 非连接对象（无 sqlite3 事务语义）→ 稳定 InvalidArgumentError，不泄漏
    # AttributeError。
    with pytest.raises(InvalidArgumentError) as exc:
        repo.save_locked(object(), version, version)  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.details == {"field": "conn", "reason": "invalid_type"}
    _assert_no_echo(exc.value, "hero-txn", "mm-txn-1")
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0


class _FakeInTransactionConnection:
    """伪造 ``in_transaction=True`` 但**无 callable ``execute``** 的假连接（坏连接
    稳定拒绝测试用：必须被门禁拒绝而非在首次 SQL 泄漏原始 AttributeError）。"""

    @property
    def in_transaction(self) -> bool:
        return True


def test_locked_writes_reject_fake_in_transaction_conn_without_execute(
    database, repo, db_path,
) -> None:
    """伪造 in_transaction=True 但无 callable execute → 三个原语全部稳定
    InvalidArgumentError（field=conn, reason=invalid_type，零 SQL/零写入），不泄漏
    原始 AttributeError；真实连接（含透明代理路径）不受影响。"""
    _seed_hero_source_mutation(db_path, "mm-fake-1", object_id="hero-fake")
    version = draft(hero_version_id="hero-fake")
    fake = _FakeInTransactionConnection()
    calls = (
        lambda: repo.create_draft_locked(
            fake, version, source_hero_mutation_id="mm-fake-1"),
        lambda: repo.save_locked(fake, version, version),
        lambda: repo.delete_draft_locked(fake, version),
    )
    for call in calls:
        with pytest.raises(InvalidArgumentError) as exc:
            call()  # type: ignore[misc,arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
        assert exc.value.details == {"field": "conn", "reason": "invalid_type"}
        _assert_no_echo(exc.value, "hero-fake", "mm-fake-1", "hero-repo.db")
    # 拒绝发生在任何 SQL 之前：库中零残留（假连接从未被用于执行）。
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0
    assert _count(db_path, "media_mutations", "mutation_id = ?",
                  ("mm-fake-1",)) == 1
    # 真实连接不受影响（透明代理仍可登记并读回）。
    conn = database.connect()
    try:
        with database.transaction(conn):
            repo.create_draft_locked(conn, version,
                                     source_hero_mutation_id="mm-fake-1")
    finally:
        conn.close()
    assert repo.get("hero-fake") == version
    assert _source_columns(db_path, "hero-fake") == (None, "mm-fake-1")


def test_locked_writes_map_closed_connection_probe_to_storage_failure(
    database, repo, db_path,
) -> None:
    """真连接已关闭：读取事务状态抛 sqlite3 故障 → 固定 storage_failure（不回显
    底层正文、零写入），不误报为 requires_transaction/invalid_type。"""
    _seed_hero_source_mutation(db_path, "mm-closed-1", object_id="hero-closed")
    version = draft(hero_version_id="hero-closed")
    conn = database.connect()
    conn.close()
    calls = (
        lambda: repo.create_draft_locked(
            conn, version, source_hero_mutation_id="mm-closed-1"),
        lambda: repo.save_locked(conn, version, version),
        lambda: repo.delete_draft_locked(conn, version),
    )
    for call in calls:
        with pytest.raises(CommerceOpsError) as exc:
            call()
        assert isinstance(exc.value, ConfigurationError)
        assert exc.value.code is ErrorCode.CONFIGURATION
        assert exc.value.details == {"reason": "storage_failure"}
        _assert_no_echo(exc.value, "closed", "Cannot operate on a closed")
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0
    assert _count(db_path, "media_mutations", "mutation_id = ?",
                  ("mm-closed-1",)) == 1


def test_locked_create_leaves_commit_decision_to_caller(
    database, repo, db_path,
) -> None:
    """create_draft_locked 不 commit/rollback：调用方手工 BEGIN 后写入不可见，
    ROLLBACK 整体丢弃；COMMIT 后严格读回。"""
    _seed_hero_source_mutation(db_path, "mm-commit-1", object_id="hero-c1")
    version = draft(hero_version_id="hero-c1",
                    bindings=(binding("v-1", 1), binding("v-2", 2)))
    conn = database.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        repo.create_draft_locked(conn, version,
                                 source_hero_mutation_id="mm-commit-1")
        assert conn.in_transaction  # 原语没有擅自提交。
        assert repo.get("hero-c1") is None  # 其他连接看不到未提交写入。
        conn.execute("ROLLBACK")
    finally:
        conn.close()
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0
    # 正向：调用方 COMMIT 后写入可见。
    conn = database.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        repo.create_draft_locked(conn, version,
                                 source_hero_mutation_id="mm-commit-1")
        conn.execute("COMMIT")
    finally:
        conn.close()
    assert repo.get("hero-c1") == version
    assert _source_columns(db_path, "hero-c1") == (None, "mm-commit-1")


def test_locked_multi_step_composition_rolls_back_together(
    database, repo, db_path,
) -> None:
    """模拟媒体提交器同事务多步组合：create_draft_locked 成功后后续一步稳定冲突
    → 外层整体回滚，先写内容零残留。"""
    _seed_hero_source_mutation(db_path, "mm-comp-1", object_id="hero-comp-1")
    _seed_hero_source_mutation(db_path, "mm-comp-2", object_id="hero-comp-2")
    first = draft(hero_version_id="hero-comp-1", version_name="版本A")
    second = draft(hero_version_id="hero-comp-2", version_name="版本B")
    conn = database.connect()
    try:
        with pytest.raises(ConflictError) as exc:
            with database.transaction(conn):
                repo.create_draft_locked(conn, first,
                                         source_hero_mutation_id="mm-comp-1")
                repo.create_draft_locked(conn, second,
                                         source_hero_mutation_id="mm-comp-2")
                # 先成功推进 first，随后用旧 first 快照做 CAS → 稳定冲突。
                repo.save_locked(conn, first, first.rename("版本A2", at=T1))
                repo.save_locked(conn, first, first.rename("版本A3", at=T2))
    finally:
        conn.close()
    assert exc.value.details == {"reason": "hero_version_changed"}
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0


# ================================================================ create_draft_locked


def test_create_draft_locked_writes_draft_and_bindings_with_hero_source(
    database, repo, db_path,
) -> None:
    """独立 Hero mutation 新建 DRAFT + 绑定：只写 source_hero_mutation_id
    （source_mutation_id 恒 NULL），版本行/绑定同事务，严格读回。"""
    _seed_hero_source_mutation(db_path, "mm-lk-1", object_id="hero-lk-1")
    version = draft(hero_version_id="hero-lk-1",
                    version_name="CampañaHero",
                    bindings=(binding("v-2", 2), binding("v-1", 1)))
    _locked_create(database, repo, version, "mm-lk-1")
    fetched = repo.get("hero-lk-1")
    assert fetched == version
    assert fetched is not None
    assert fetched.status is HeroVersionStatus.DRAFT
    assert [b.variant_id for b in fetched.bindings] == ["v-1", "v-2"]
    assert repo.list(PRODUCT_KEY) == (version,)
    # XOR 严格读回：hero 来源列写入、Product Apply 来源列 NULL。
    assert _source_columns(db_path, "hero-lk-1") == (None, "mm-lk-1")
    rows = _select(db_path,
                   "SELECT variant_id, sort_order FROM hero_version_bindings"
                   " WHERE hero_version_id = ? ORDER BY variant_id",
                   ("hero-lk-1",))
    assert [(str(r["variant_id"]), int(r["sort_order"])) for r in rows] == [
        ("v-1", 0), ("v-2", 1),
    ]


def test_create_draft_locked_accepts_clone_draft_source(database, repo) -> None:
    """migration 10 允许 clone_draft 来源（台账 object = 克隆新版本 id）。"""
    db_path = str(database.path)
    _seed_hero_source_mutation(db_path, "mm-clone-src", action="clone_draft",
                               object_id="hero-clone-lk")
    clone = draft(hero_version_id="hero-clone-lk",
                  version_name="克隆版本", bindings=(binding("v-1", 1),))
    _locked_create(database, repo, clone, "mm-clone-src")
    assert repo.get("hero-clone-lk") == clone
    assert _source_columns(db_path, "hero-clone-lk") == (None, "mm-clone-src")


def test_create_draft_locked_input_rejections(database, repo, db_path) -> None:
    """非 DRAFT、非 HeroVersion、非法 source token 稳定拒绝（与 Product Apply
    create_draft 同规则，不回显输入正文）。"""
    _seed_hero_source_mutation(db_path, "mm-in-1", object_id="hero-in")
    ready = draft(status=HeroVersionStatus.READY, bindings=(binding("v-1"),))
    conn = database.connect()
    try:
        with database.transaction(conn):
            with pytest.raises(InvalidStateError) as exc:
                repo.create_draft_locked(conn, ready,
                                         source_hero_mutation_id="mm-in-1")
            assert exc.value.details == {"field": "status",
                                         "reason": "create_requires_draft"}
            with pytest.raises(InvalidArgumentError):
                repo.create_draft_locked(conn, "hero-in",  # type: ignore[arg-type]
                                         source_hero_mutation_id="mm-in-1")
            for bad in (None, 7, "", "   ", "bad\x01token"):
                with pytest.raises(InvalidArgumentError):
                    repo.create_draft_locked(conn, draft(hero_version_id="hero-in"),
                                             source_hero_mutation_id=bad)
    finally:
        conn.close()
    assert _count(db_path, "hero_versions") == 0


def test_create_draft_locked_missing_source_is_not_found(database, repo) -> None:
    """来源台账行不存在 → NotFoundError（不伪装不存在为冲突）。"""
    version = draft(hero_version_id="hero-lost")
    conn = database.connect()
    try:
        with pytest.raises(NotFoundError) as exc:
            with database.transaction(conn):
                repo.create_draft_locked(conn, version,
                                         source_hero_mutation_id="mm-lost-1")
    finally:
        conn.close()
    assert exc.value.code is ErrorCode.NOT_FOUND
    assert exc.value.details == {"reason": "source_mutation_not_found"}
    _assert_no_echo(exc.value, "mm-lost-1", "hero-lost")
    assert repo.get("hero-lost") is None


def test_create_draft_locked_forged_sources_mismatch_conflicts(
    database, repo, db_path,
) -> None:
    """来源行存在但违反 migration 10 来源约束（错商品/错 object/错 action/错
    operation/非 completed）→ 稳定 ConflictError hero_source_mutation_mismatch，
    零残留、不回显值。"""
    cases = [
        # (种子覆盖, 版本覆盖)
        ({"product_key": PRODUCT_OTHER},
         {"product_key": PRODUCT_KEY, "hero_version_id": "hero-forge-1"}),
        ({"object_id": "hero-other"},
         {"hero_version_id": "hero-forge-2"}),
        ({"action": "promote"},
         {"hero_version_id": "hero-forge-3"}),
        ({"operation": "media.gallery.register", "action": "register"},
         {"hero_version_id": "hero-forge-4"}),
        ({"status": "needs_review"},
         {"hero_version_id": "hero-forge-5"}),
    ]
    for index, (seed_overrides, version_overrides) in enumerate(cases, start=1):
        mutation_id = f"mm-forge-{index}"
        seed_overrides = dict(seed_overrides)
        object_id = str(seed_overrides.pop("object_id",
                                          f"hero-forge-{index}"))
        _seed_hero_source_mutation(db_path, mutation_id,
                                   object_id=object_id, **seed_overrides)
        version = draft(hero_version_id=str(version_overrides["hero_version_id"]),
                        product_key=str(version_overrides.get("product_key",
                                                              PRODUCT_KEY)))
        conn = database.connect()
        try:
            with pytest.raises(ConflictError) as exc:
                with database.transaction(conn):
                    repo.create_draft_locked(
                        conn, version,
                        source_hero_mutation_id=mutation_id,
                    )
        finally:
            conn.close()
        assert exc.value.details == {
            "reason": "hero_source_mutation_mismatch",
        }
        _assert_no_echo(exc.value, mutation_id, version.hero_version_id,
                        version.product_key)
        assert repo.get(version.hero_version_id) is None
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0


def test_create_draft_locked_source_already_used_conflicts(
    database, repo, db_path,
) -> None:
    """同一 media mutation 已产出另一版本时重复使用 → 稳定
    source_mutation_already_used（与 Product Apply 来源占用同一 reason）。"""
    _seed_hero_source_mutation(db_path, "mm-used-1", object_id="hero-used-1")
    first = draft(hero_version_id="hero-used-1", version_name="版本Uno")
    _locked_create(database, repo, first, "mm-used-1")
    second = draft(hero_version_id="hero-used-2", version_name="版本Dos")
    conn = database.connect()
    try:
        with pytest.raises(ConflictError) as exc:
            with database.transaction(conn):
                repo.create_draft_locked(conn, second,
                                         source_hero_mutation_id="mm-used-1")
    finally:
        conn.close()
    assert exc.value.details == {"reason": "source_mutation_already_used"}
    _assert_no_echo(exc.value, "mm-used-1", "hero-used-2", "版本Dos")
    assert repo.get("hero-used-2") is None
    assert repo.get("hero-used-1") == first
    # 台账行保持存在且未被改写（append-only）。
    assert _count(db_path, "media_mutations",
                  "mutation_id = ?", ("mm-used-1",)) == 1


def test_create_draft_locked_id_and_name_conflicts_stable(
    database, repo, db_path,
) -> None:
    """版本 ID 重放 / 同商品名称（casefold）冲突沿用既有稳定 reason。"""
    _seed_hero_source_mutation(db_path, "mm-dup-1", object_id="hero-dup-1")
    first = draft(hero_version_id="hero-dup-1", version_name="HeroV1",
                  bindings=(binding("v-1", 1),))
    _locked_create(database, repo, first, "mm-dup-1")
    # 同 ID 重放（同内容）不得伪装新建成功 → duplicate_hero_version_id。
    with pytest.raises(ConflictError) as exc:
        _locked_create(database, repo, first, "mm-dup-1")
    assert exc.value.details == {"reason": "duplicate_hero_version_id"}
    # 同商品名称（不同 casefold）被另一来源占用 → duplicate_hero_version_name。
    _seed_hero_source_mutation(db_path, "mm-dup-2", object_id="hero-dup-2")
    second = draft(hero_version_id="hero-dup-2", version_name="herov1")
    with pytest.raises(ConflictError) as exc:
        _locked_create(database, repo, second, "mm-dup-2")
    assert exc.value.details == {"reason": "duplicate_hero_version_name"}
    assert _count(db_path, "hero_versions") == 1
    assert repo.get("hero-dup-1") == first


def test_create_draft_locked_probe_storage_failure_maps_to_storage_failure(
    database, repo, db_path, monkeypatch,
) -> None:
    """来源探测查询本身的 sqlite3 故障 → 固定 storage_failure，不吞掉后误报
    不存在/冲突/身份约束。"""
    _seed_hero_source_mutation(db_path, "mm-probe-1", object_id="hero-probe-1")
    version = draft(hero_version_id="hero-probe-1")
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "SELECT 1 FROM media_mutations")
    conn = database.connect()
    try:
        with pytest.raises(CommerceOpsError) as exc:
            with database.transaction(conn):
                repo.create_draft_locked(conn, version,
                                         source_hero_mutation_id="mm-probe-1")
    finally:
        conn.close()
    assert isinstance(exc.value, ConfigurationError)
    assert exc.value.details == {"reason": "storage_failure"}
    _assert_no_echo(exc.value, "injected", "not authorized",
                    "hero-probe-1", "mm-probe-1")
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0


def test_create_draft_locked_injected_binding_failure_rolls_back_all(
    database, repo, db_path, monkeypatch,
) -> None:
    """版本行插入成功后在绑定重建处注入失败：同事务整体回滚零残留。"""
    _seed_hero_source_mutation(db_path, "mm-rb-1", object_id="hero-rb-1")
    version = draft(hero_version_id="hero-rb-1",
                    bindings=(binding("v-1", 1), binding("v-2", 2)))
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "INSERT INTO hero_version_bindings")
    conn = database.connect()
    try:
        with pytest.raises(CommerceOpsError) as exc:
            with database.transaction(conn):
                repo.create_draft_locked(conn, version,
                                         source_hero_mutation_id="mm-rb-1")
    finally:
        conn.close()
    assert exc.value.details == {"reason": "storage_failure"}
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0


def test_hero_sourced_row_fails_closed_when_media_source_disappears(
    database, repo, db_path,
) -> None:
    """读侧 provenance：hero 来源行无法回溯到同商品/同版本的 completed
    create/clone 台账 → get/list 一律 corrupt_stored_record（不改动 schema/台账）。"""
    _seed_hero_source_mutation(db_path, "mm-prov-1", object_id="hero-prov-1")
    version = draft(hero_version_id="hero-prov-1", version_name="版本Prov")
    _locked_create(database, repo, version, "mm-prov-1")
    assert repo.get("hero-prov-1") == version  # 正例：provenance 满足。
    # 破坏性装配：移除 media_mutations append-only trigger 后删除来源行。
    _drop_table_triggers(db_path, "media_mutations")
    conn = _raw(db_path)  # 默认 foreign_keys=OFF：可删除被 hero 行引用的台账行。
    try:
        conn.execute("DELETE FROM media_mutations WHERE mutation_id = ?",
                     ("mm-prov-1",))
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("hero-prov-1")
    _assert_corrupt(exc.value)
    with pytest.raises(ConfigurationError) as exc:
        repo.list_for_products((PRODUCT_KEY,))
    _assert_corrupt(exc.value)
    with pytest.raises(ConfigurationError) as exc:
        repo.list(PRODUCT_KEY)
    _assert_corrupt(exc.value)


# ================================================================ save_locked


def test_save_locked_cas_content_update_promote_archive(
    database, repo,
) -> None:
    """外部事务内 save_locked 复用完整 CAS：DRAFT 改名+绑定、DRAFT->READY、
    READY->ARCHIVED 全链路可用且严格读回。"""
    db_path = str(database.path)
    _seed_hero_source_mutation(db_path, "mm-sv-1", object_id="hero-sv-1")
    original = draft(hero_version_id="hero-sv-1",
                     bindings=(binding("v-1", 1), binding("v-2", 2)))
    _locked_create(database, repo, original, "mm-sv-1")
    edited = original.rename("NuevoHero", at=T1)
    edited = edited.set_binding(binding("v-3", 3), at=T1)
    edited = edited.remove_binding("v-2", at=T1)
    conn = database.connect()
    try:
        with database.transaction(conn):
            assert repo.save_locked(conn, original, edited) == edited
    finally:
        conn.close()
    assert repo.get("hero-sv-1") == edited
    ready = _ready(edited, active_variants=["v-1", "v-3"])
    conn = database.connect()
    try:
        with database.transaction(conn):
            repo.save_locked(conn, edited, ready)
    finally:
        conn.close()
    assert repo.get("hero-sv-1").status is HeroVersionStatus.READY
    archived = ready.archive(at=T2)
    conn = database.connect()
    try:
        with database.transaction(conn):
            repo.save_locked(conn, ready, archived)
    finally:
        conn.close()
    assert repo.get("hero-sv-1") == archived
    # 全程来源列不被改写（XOR 保持）。
    assert _source_columns(db_path, "hero-sv-1") == (None, "mm-sv-1")


def test_save_locked_stale_missing_and_name_conflict_fail_closed(
    database, repo,
) -> None:
    """save_locked 与 standalone save 同合同：旧快照 / 缺失 / 撞名全部 fail-closed。"""
    db_path = str(database.path)
    _seed_hero_source_mutation(db_path, "mm-sv2-1", object_id="hero-sv2-1")
    original = draft(hero_version_id="hero-sv2-1", version_name="版本Uno",
                     bindings=(binding("v-1", 1),))
    _locked_create(database, repo, original, "mm-sv2-1")
    _seed_hero_source_mutation(db_path, "mm-sv2-2", object_id="hero-sv2-2")
    other = draft(hero_version_id="hero-sv2-2", version_name="版本Ocupado",
                  bindings=(binding("v-1", 1),))
    _locked_create(database, repo, other, "mm-sv2-2")
    # 已编辑 → 旧快照 save：稳定冲突，不 last-write-wins。
    edited = original.rename("Primero", at=T1)
    conn = database.connect()
    try:
        with database.transaction(conn):
            repo.save_locked(conn, original, edited)
    finally:
        conn.close()
    stale = original.rename("Segundo", at=T2)
    with pytest.raises(ConflictError) as exc:
        _save_via_context(database, repo, original, stale)
    assert exc.value.details == {"reason": "hero_version_changed"}
    assert repo.get("hero-sv2-1") == edited
    # 改名撞名 → duplicate_hero_version_name。
    with pytest.raises(ConflictError) as exc:
        _save_via_context(database, repo, other,
                          other.rename("primero", at=T1))
    assert exc.value.details == {"reason": "duplicate_hero_version_name"}
    # 缺失 → NotFoundError。
    ghost = draft(hero_version_id="hero-sv2-nil", version_name="Fantasma")
    with pytest.raises(NotFoundError) as exc:
        _save_via_context(database, repo, ghost, ghost.rename("Fantasma2", at=T1))
    assert exc.value.details == {"reason": "hero_version_not_found"}
    assert repo.get("hero-sv2-2") == other


def _save_via_context(database: SQLiteDatabase, repo, previous: HeroVersion,
                      current: HeroVersion) -> None:
    conn = database.connect()
    try:
        with database.transaction(conn):
            repo.save_locked(conn, previous, current)
    finally:
        conn.close()


def test_save_locked_does_not_relax_input_contract(database, repo) -> None:
    """save_locked 沿用完整输入校验：身份/创建审计漂移、时间倒退、非法状态组合、
    终态冻结与空 READY 一律稳定拒绝。"""
    db_path = str(database.path)
    _seed_hero_source_mutation(db_path, "mm-in2-1", object_id="hero-in2-1")
    original = draft(hero_version_id="hero-in2-1",
                     bindings=(binding("v-1", 1), binding("v-2", 2)))
    _locked_create(database, repo, original, "mm-in2-1")
    ready = _ready(original, active_variants=["v-1", "v-2"])
    _save_via_context(database, repo, original, ready)

    drifted = draft(hero_version_id="hero-in2-1", product_key=PRODUCT_OTHER,
                    version_name=original.version_name,
                    bindings=original.bindings)
    with pytest.raises(InvalidArgumentError):
        _save_via_context(database, repo, ready, drifted)
    regressed = HeroVersion(
        hero_version_id=ready.hero_version_id,
        product_key=ready.product_key,
        version_name="Atras",
        created_by=ready.created_by,
        created_at=ready.created_at,
        status=HeroVersionStatus.READY,
        bindings=ready.bindings,
        updated_at=T0,
    )
    with pytest.raises(InvalidStateError):
        _save_via_context(database, repo, ready, regressed)
    # 终态改名/改绑定冻结（READY -> ARCHIVED 不得改名或改绑定）。
    rebound = HeroVersion(
        hero_version_id=ready.hero_version_id,
        product_key=ready.product_key,
        version_name=ready.version_name,
        created_by=ready.created_by,
        created_at=ready.created_at,
        status=HeroVersionStatus.ARCHIVED,
        bindings=(binding("v-9", 9),),
        updated_at=T2,
    )
    renamed_archived = HeroVersion(
        hero_version_id=ready.hero_version_id,
        product_key=ready.product_key,
        version_name="改名",
        created_by=ready.created_by,
        created_at=ready.created_at,
        status=HeroVersionStatus.ARCHIVED,
        bindings=ready.bindings,
        updated_at=T2,
    )
    with pytest.raises(InvalidStateError):
        _save_via_context(database, repo, ready, rebound)
    with pytest.raises(InvalidStateError):
        _save_via_context(database, repo, ready, renamed_archived)
    assert repo.get("hero-in2-1") == ready


# ================================================================ delete_draft_locked


def test_delete_draft_locked_removes_hero_sourced_draft(database, repo) -> None:
    """外部事务内 delete_draft_locked：与 previous 精确一致的 DRAFT 先删绑定再删
    版本行；台账来源行保留（append-only）。"""
    db_path = str(database.path)
    _seed_hero_source_mutation(db_path, "mm-del-1", object_id="hero-del-1")
    original = draft(hero_version_id="hero-del-1",
                     bindings=(binding("v-1", 1), binding("v-2", 2)))
    _locked_create(database, repo, original, "mm-del-1")
    conn = database.connect()
    try:
        with database.transaction(conn):
            assert repo.delete_draft_locked(conn, original) is None
    finally:
        conn.close()
    assert repo.get("hero-del-1") is None
    assert repo.list(PRODUCT_KEY) == ()
    assert _count(db_path, "hero_versions") == 0
    assert _count(db_path, "hero_version_bindings") == 0
    assert _count(db_path, "media_mutations", "mutation_id = ?",
                  ("mm-del-1",)) == 1


def test_delete_draft_locked_stale_terminal_missing_fail_closed(
    database, repo,
) -> None:
    """旧快照 → 冲突；READY previous → InvalidStateError；缺失 → NotFoundError。"""
    db_path = str(database.path)
    _seed_hero_source_mutation(db_path, "mm-del2-1", object_id="hero-del2-1")
    original = draft(hero_version_id="hero-del2-1",
                     bindings=(binding("v-1", 1),))
    _locked_create(database, repo, original, "mm-del2-1")
    ready = _ready(original, active_variants=["v-1"])
    _save_via_context(database, repo, original, ready)
    # 已被 promote：旧 DRAFT 快照删除 → 冲突。
    with pytest.raises(ConflictError) as exc:
        _delete_via_context(database, repo, original)
    assert exc.value.details == {"reason": "hero_version_changed"}
    # READY 快照直接删除 → InvalidStateError。
    with pytest.raises(InvalidStateError) as exc:
        _delete_via_context(database, repo, ready)
    assert exc.value.details == {"field": "status",
                                 "reason": "delete_requires_draft"}
    # 不存在 → NotFoundError。
    ghost = draft(hero_version_id="hero-del2-nil", version_name="Fantasma")
    with pytest.raises(NotFoundError) as exc:
        _delete_via_context(database, repo, ghost)
    assert exc.value.details == {"reason": "hero_version_not_found"}
    assert repo.get("hero-del2-1") == ready


def _delete_via_context(database: SQLiteDatabase, repo,
                       previous: HeroVersion) -> None:
    conn = database.connect()
    try:
        with database.transaction(conn):
            repo.delete_draft_locked(conn, previous)
    finally:
        conn.close()


def test_delete_draft_locked_injected_failure_rolls_back_zero_deletion(
    database, repo, monkeypatch,
) -> None:
    """删除路径中途注入失败：同事务回滚，版本行/绑定零删除。"""
    db_path = str(database.path)
    _seed_hero_source_mutation(db_path, "mm-del3-1", object_id="hero-del3-1")
    original = draft(hero_version_id="hero-del3-1",
                     bindings=(binding("v-1", 1),))
    _locked_create(database, repo, original, "mm-del3-1")
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "DELETE FROM hero_version_bindings")
    conn = database.connect()
    try:
        with pytest.raises(CommerceOpsError) as exc:
            with database.transaction(conn):
                repo.delete_draft_locked(conn, original)
    finally:
        conn.close()
    assert exc.value.details == {"reason": "storage_failure"}
    assert repo.get("hero-del3-1") == original
    assert _count(db_path, "hero_version_bindings",
                  "hero_version_id = ?", ("hero-del3-1",)) == 1


# ================================================================ 两类来源 XOR 与 public 兼容


def test_public_api_works_on_hero_sourced_rows_and_keeps_xor(database, repo) -> None:
    """独立 Hero 来源行与 Product Apply 来源行共存；public save/delete_draft 在
    hero 来源行上语义一致且来源列永不被改写。"""
    db_path = str(database.path)
    _seed_mutation(database, "mut-xor-apply")  # Product Apply 来源（mutation_intents）。
    applied = draft(hero_version_id="hero-xor-a", version_name="版本Apply",
                    bindings=(binding("v-1", 1),))
    repo.create_draft(applied, source_mutation_id="mut-xor-apply")
    assert _source_columns(db_path, "hero-xor-a") == ("mut-xor-apply", None)
    _seed_hero_source_mutation(db_path, "mm-xor-hero", object_id="hero-xor-h")
    hero_sourced = draft(hero_version_id="hero-xor-h", version_name="版本Hero",
                         bindings=(binding("v-2", 2),))
    _locked_create(database, repo, hero_sourced, "mm-xor-hero")
    assert _source_columns(db_path, "hero-xor-h") == (None, "mm-xor-hero")
    # 读回两行都严格解码（各自来源都满足 provenance 约束）。
    assert repo.get("hero-xor-a") == applied
    assert repo.get("hero-xor-h") == hero_sourced
    # public save/delete 在 hero 来源行上与 Product Apply 行语义一致。
    ready = _ready(hero_sourced, active_variants=["v-2"])
    repo.save(hero_sourced, ready)
    assert repo.get("hero-xor-h").status is HeroVersionStatus.READY
    assert _source_columns(db_path, "hero-xor-h") == (None, "mm-xor-hero")
    with pytest.raises(ConflictError):
        repo.delete_draft(hero_sourced)  # 旧 DRAFT 快照已被 promote → 冲突。
    assert repo.get("hero-xor-h").status is HeroVersionStatus.READY
    # public create_draft 产物仍只写 Product Apply 来源列（XOR 反向不漂移）。
    _seed_mutation(database, "mut-xor-apply2")
    applied2 = draft(hero_version_id="hero-xor-b", version_name="版本Apply2")
    repo.create_draft(applied2, source_mutation_id="mut-xor-apply2")
    assert _source_columns(db_path, "hero-xor-b") == ("mut-xor-apply2", None)


def test_list_mixes_both_sources_with_stable_order(database, repo) -> None:
    """同商品下 Product Apply 与独立 Hero 来源行可并列 list（created_at, id 排序）。"""
    db_path = str(database.path)
    _seed_mutation(database, "mut-mix-1")
    applied = draft(hero_version_id="hero-mix-a", version_name="版本Apply")
    repo.create_draft(applied, source_mutation_id="mut-mix-1")
    _seed_hero_source_mutation(db_path, "mm-mix-2", object_id="hero-mix-b")
    hero_sourced = draft(hero_version_id="hero-mix-b", version_name="版本Hero")
    _locked_create(database, repo, hero_sourced, "mm-mix-2")
    assert [v.hero_version_id for v in repo.list(PRODUCT_KEY)] == [
        "hero-mix-a", "hero-mix-b",
    ]


def test_public_save_delete_regression_on_product_apply_rows(database, repo) -> None:
    """回归锁定：public save/delete_draft 委托 locked 原语后，Product Apply 来源
    行的既有行为（CAS/撞名/promote/删除）逐项不变。"""
    _seed_mutation(database, "mut-reg-1")
    original = draft(hero_version_id="hero-reg-1", version_name="版本Reg",
                     bindings=(binding("v-1", 1),))
    repo.create_draft(original, source_mutation_id="mut-reg-1")
    edited = original.rename("版本Reg2", at=T1)
    assert repo.save(original, edited) == edited
    assert repo.get("hero-reg-1") == edited
    stale = edited.rename("版本Reg3", at=T2)
    with pytest.raises(ConflictError):
        repo.save(original, stale)
    assert repo.get("hero-reg-1") == edited
    assert repo.delete_draft(edited) is None
    assert repo.get("hero-reg-1") is None


def test_shared_binding_persists_once_and_ready_is_immutable(database, repo, db_path):
    from dataclasses import replace
    _seed_mutation(database, "mut-shared-create")
    original = draft()
    repo.create_draft(original, source_mutation_id="mut-shared-create")
    key = "mg-" + "a" * 64
    shared = original.set_group_binding(key, sha(1), {"v1", "v2"}, at=T1)
    repo.save(previous=original, current=shared)
    assert repo.get(original.hero_version_id) == shared
    assert _count(db_path, "hero_color_media_bindings") == 1
    assert _count(db_path, "hero_version_bindings") == 0
    ready = replace(shared, status=HeroVersionStatus.READY, updated_at=T2)
    repo.save(previous=shared, current=ready)
    assert repo.get(original.hero_version_id) == ready
    assert repo.list_for_products((PRODUCT_KEY,))[PRODUCT_KEY] == repo.list(PRODUCT_KEY)
    assert repo.list_for_products((PRODUCT_KEY,))[PRODUCT_KEY] == (ready,)
    with _raw(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM hero_color_media_bindings")
    assert repo.get(original.hero_version_id) == ready


def test_upgrade_shared_media_preserves_populated_legacy_hero(tmp_path, monkeypatch):
    from commerce_ops.infrastructure.sqlite import migrations
    registry = migrations.get_migrations()
    database = SQLiteDatabase(str(tmp_path / "upgrade.sqlite3"))
    with monkeypatch.context() as patch:
        patch.setattr(migrations, "get_migrations", lambda: registry[:-1])
        database.migrate()
    _seed_mutation(database, "legacy-hero-source")
    with database.connect() as conn:
        conn.execute("INSERT INTO hero_versions (hero_version_id,product_key,version_name,name_key,status,created_at,updated_at,created_by,source_mutation_id) VALUES (?,?,?,?,?,?,?,?,?)",
            ("legacy-hero",PRODUCT_KEY,"Legacy","legacy","draft",_T_ENCODED,_T_ENCODED,"alice","legacy-hero-source"))
        conn.execute("INSERT INTO hero_version_bindings (hero_version_id,variant_id,sort_order,media_sha256,created_at) VALUES (?,?,?,?,?)", ("legacy-hero","v1",0,sha(1),_T_ENCODED))
    assert database.migrate() == (55,)
    version = SQLiteHeroVersionRepository(database).get("legacy-hero")
    assert version.bindings == (binding("v1", 1),)
    assert version.group_bindings == ()
    with database.connect() as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
