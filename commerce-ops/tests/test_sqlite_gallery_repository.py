"""SQLiteProductGalleryRepository / migration 9 测试（S4-02C1
``create-product-gallery-assets``）。

覆盖（真实 tmp_path SQLite + 显式迁移；确定性小规模故障注入与线程，无 fuzz）：

- 公共面与纪律：Adapter 满足 runtime_checkable ``ProductGalleryRepository`` Port；
  未迁移库 fail-closed（``schema_not_initialized``）；参数/类型非法稳定拒绝。
- migration 9 schema：注册表尾部连续追加（1-8 不改写）；空库 0→9 全量应用且幂等；
  v8→9 只追加缺失版本并**保留既有 v8 业务行**；并发 migrate 幂等；两表列形状/
  主键/外键/trigger 注册正确；数据库 CHECK 拒绝坏 sha/非正整数/空或含控制字符
  token；关联 FK 要求全局事实存在；trigger 拒绝 UPDATE/DELETE。
- ``register``：新 SHA 先登记全局事实再登记 Product 关联（同事务）；同
  (product_key, sha256) canonical 完全一致幂等返回既有行（含跨时区同一时刻重放，
  零写入、不推进时间戳）；同身份任一事实不同 → 稳定 ``ConflictError``
  （内容事实冲突 ``media_asset_fact_conflict`` / 关联事实漂移
  ``gallery_asset_conflict``）且零变化；跨 Product 同 SHA 全局事实一致 → 复用同一
  份事实只追加关联行，不一致 → 事实冲突零写入。
- ``register_locked``（事务内登记原语，供统一媒体提交器复用；``register`` 在
  独立事务内委托同一原语）：非事务/坏连接稳定拒绝（``not_in_transaction`` /
  field=conn）；外部事务成功且原语不提交连接；显式 ROLLBACK / 外层异常 / 冲突
  中止整体零残留；同一事务内 canonical 重放幂等与跨 Product 同 SHA 复用；与已
  提交行冲突分类与独立事务语义一致；IntegrityError 防御分类（确定性探测、不解析
  SQLite 正文）与分类探测故障映射；损坏/孤儿行与关闭连接 fail-closed。
- 读取：``get``/``list`` 只读且严格解码；``list`` 固定 ``created_at``、``sha256``
  升序并返回 tuple；按 Product 隔离。
- 并发登记：不同素材全部成功；同身份同内容双线程幂等单行；同身份异事实恰好一胜
  一冲突（不 last-write-wins）。
- 损坏行防御：孤儿关联（缺失全局事实）、非 canonical 文本、坏整数、坏时间、坏
  sha/格式码 → get / list / register 一律稳定 ``ConfigurationError``
  ``corrupt_stored_record``，不静默修复或跳过。
- 故障映射与脱敏：事务中途注入失败整体回滚零残留；探测/分类探测故障映射固定
  ``storage_failure``（不吞掉、不误分类为不存在/冲突）；关闭连接同样
  ``storage_failure``；全部公开错误不回显 product_key/sha/basename/actor/时间/
  SQLite 正文/路径。

本文件只用 tmp_path SQLite 与标准库线程；不读取或写入任何正式 data root /
workspace / state / secrets / 日志 / 媒体文件。
"""

from __future__ import annotations

import datetime as dt
import json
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
)
from commerce_ops.application.media.assets import (
    ProductGalleryAsset,
    ProductGalleryRepository,
)
from commerce_ops.infrastructure.sqlite import SQLiteDatabase, get_migrations
from commerce_ops.infrastructure.sqlite import migrations as migrations_module
from commerce_ops.infrastructure.sqlite.gallery_repository import (
    SQLiteProductGalleryRepository,
)

UTC = dt.timezone.utc
PLUS8 = dt.timezone(dt.timedelta(hours=8))
T0 = dt.datetime(2026, 2, 1, 8, 0, 0, tzinfo=UTC)
T1 = T0 + dt.timedelta(seconds=1)
T2 = T0 + dt.timedelta(seconds=2)
T3 = T0 + dt.timedelta(seconds=3)
_T_ENCODED = "2026-02-01T08:00:00.000000+00:00"
_FIXED_TS = "2026-01-01T00:00:00.000000+00:00"

PRODUCT_KEY = "calzas-deportivas"
PRODUCT_OTHER = "poleras-algodon"

_V9_NAME = "create-product-gallery-assets"
_GALLERY_TABLES = {"media_asset_facts", "product_gallery_assets"}
_GALLERY_TRIGGERS = {
    "media_asset_facts_no_update",
    "media_asset_facts_no_delete",
    "product_gallery_assets_no_update",
    "product_gallery_assets_no_delete",
}


def sha_tag(seed: int) -> str:
    """可排序唯一小写 sha256（seed 0..255 → '00'..'ff' + '0'*62）。"""
    assert 0 <= seed <= 255
    return f"{seed:02x}" + "0" * 62


def asset(
    *,
    product_key: str = PRODUCT_KEY,
    sha256: str = sha_tag(1),
    basename: str = "foto-principal.jpg",
    image_format: str = "jpeg",
    width: int = 1200,
    height: int = 1600,
    byte_size: int = 4096,
    created_by: str = "alice",
    created_at: dt.datetime = T0,
) -> ProductGalleryAsset:
    return ProductGalleryAsset(
        product_key=product_key,
        sha256=sha256,
        basename=basename,
        image_format=image_format,
        width=width,
        height=height,
        byte_size=byte_size,
        created_by=created_by,
        created_at=created_at,
    )


# ================================================================ fixtures


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "gallery-repo.db")


@pytest.fixture
def database(db_path) -> SQLiteDatabase:
    database = SQLiteDatabase(db_path)
    database.migrate()
    return database


@pytest.fixture
def repo(database) -> SQLiteProductGalleryRepository:
    return SQLiteProductGalleryRepository(database)


@pytest.fixture(autouse=True)
def _era9_migrations(monkeypatch):
    """历史 migration 9 测试：显式把注册表截取到 version 9 尾部（本文件 schema/
    迁移测试验证 migration 9 时代的契约），测试结束自动恢复当前软件注册表；不依赖
    当前尾版本，也不把历史断言改成期望当前尾部。"""
    real = get_migrations()
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:9])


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


def _tables(db_path: str) -> set[str]:
    conn = _raw(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def _triggers(db_path: str) -> set[str]:
    conn = _raw(db_path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        return {str(row[0]) for row in rows}
    finally:
        conn.close()


def _ledger(db_path: str) -> list[tuple[int, str, str]]:
    conn = _raw(db_path)
    try:
        rows = conn.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        ).fetchall()
        return [(int(r[0]), str(r[1]), str(r[2])) for r in rows]
    finally:
        conn.close()


def _columns(db_path: str, table: str) -> list[tuple[str, str, int, int]]:
    """(name, type, notnull, pk) 列形状清单（PRAGMA table_info）。"""
    conn = _raw(db_path)
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return [(str(r["name"]), str(r["type"]), int(r["notnull"]), int(r["pk"]))
                for r in rows]
    finally:
        conn.close()


def _foreign_keys(db_path: str, table: str) -> list[tuple[str, str, str]]:
    """(table, from, to) 外键清单（PRAGMA foreign_key_list）。"""
    conn = _raw(db_path)
    try:
        rows = conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
        return [(str(r["table"]), str(r["from"]), str(r["to"])) for r in rows]
    finally:
        conn.close()


def _insert_facts(db_path: str, *, sha256: str = sha_tag(1),
                  image_format: str = "jpeg", width: int = 1200,
                  height: int = 1600, byte_size: int = 4096,
                  created_at: str = _T_ENCODED,
                  ignore_checks: bool = False) -> None:
    conn = _raw(db_path, ignore_checks=ignore_checks)
    try:
        conn.execute(
            "INSERT INTO media_asset_facts (sha256, image_format, width, height,"
            " byte_size, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (sha256, image_format, width, height, byte_size, created_at),
        )
    finally:
        conn.close()


def _insert_assoc(db_path: str, *, product_key: str = PRODUCT_KEY,
                  sha256: str = sha_tag(1), basename: str = "foto-principal.jpg",
                  created_by: str = "alice", created_at: str = _T_ENCODED,
                  foreign_keys: bool = False,
                  ignore_checks: bool = False) -> None:
    conn = _raw(db_path, foreign_keys=foreign_keys, ignore_checks=ignore_checks)
    try:
        conn.execute(
            "INSERT INTO product_gallery_assets (product_key, sha256, basename,"
            " created_by, created_at) VALUES (?, ?, ?, ?, ?)",
            (product_key, sha256, basename, created_by, created_at),
        )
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


def _update(db_path: str, sql: str, params: tuple[object, ...] = (),
            *, ignore_checks: bool = False) -> None:
    conn = _raw(db_path, ignore_checks=ignore_checks)
    try:
        conn.execute(sql, params)
    finally:
        conn.close()


def _purge_tag_rows(db_path: str, tag: str) -> None:
    """测试专用：删除目标 sha 的关联 + 事实行（先摘除两表 append-only trigger）。"""
    conn = _raw(db_path, ignore_checks=True)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            " AND tbl_name IN ('media_asset_facts', 'product_gallery_assets')"
        ).fetchall()
        for row in rows:
            conn.execute(f"DROP TRIGGER {row['name']}")
        conn.execute(
            "DELETE FROM product_gallery_assets WHERE sha256 = ?", (tag,)
        )
        conn.execute("DELETE FROM media_asset_facts WHERE sha256 = ?", (tag,))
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


def test_adapter_conforms_to_gallery_repository_protocol(repo) -> None:
    assert isinstance(repo, ProductGalleryRepository)
    for name in ("get", "list", "register"):
        assert callable(getattr(repo, name))


def test_constructor_rejects_non_database() -> None:
    with pytest.raises(TypeError):
        SQLiteProductGalleryRepository(object())  # type: ignore[arg-type]


def test_unmigrated_database_fails_closed(db_path) -> None:
    database = SQLiteDatabase(db_path)
    repo = SQLiteProductGalleryRepository(database)
    with pytest.raises(CommerceOpsError) as exc:
        repo.get(PRODUCT_KEY, sha_tag(1))
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "schema_not_initialized"}
    with pytest.raises(CommerceOpsError) as exc:
        repo.list(PRODUCT_KEY)
    assert exc.value.details == {"reason": "schema_not_initialized"}
    with pytest.raises(CommerceOpsError) as exc:
        repo.register(asset())
    assert exc.value.details == {"reason": "schema_not_initialized"}


def test_reads_reject_invalid_keys(repo) -> None:
    for value in (None, 123, "", "   ", "bad\x00key"):
        # product_key 位置：token 级拒绝（reason 随违规形态变化）。
        with pytest.raises(InvalidArgumentError):
            repo.get(value, sha_tag(1))
        # sha256 位置：统一按严格 64 位小写 hex 拒绝。
        with pytest.raises(InvalidArgumentError) as exc:
            repo.get(PRODUCT_KEY, value)
        assert exc.value.details == {"field": "sha256",
                                     "reason": "invalid_sha256"}
        with pytest.raises(InvalidArgumentError):
            repo.list(value)
    assert repo.get(PRODUCT_KEY, sha_tag(1)) is None
    assert repo.list(PRODUCT_KEY) == ()


def test_get_rejects_malformed_sha256_keys_without_touching_storage(
    database, repo, monkeypatch,
) -> None:
    """``get`` 的 sha256 查询键必须严格 64 位小写 hex：短值/长值/大写/非 hex/
    空/非字符串 → 稳定 ``InvalidArgumentError``（field=sha256,
    reason=invalid_sha256，不回显输入）；校验在触碰存储前完成（零连接 = 零 SQL
    读取），合法键仍正常查询。"""
    calls = {"n": 0}
    real_connect = database.connect

    def counting_connect():
        calls["n"] += 1
        return real_connect()

    monkeypatch.setattr(database, "connect", counting_connect)
    repo.register(asset())  # 计数代理可用（登记 = 1 次连接）
    assert calls["n"] == 1
    calls["n"] = 0
    bad_keys = [
        "0" * 63,          # 短值
        "0" * 65,          # 长值
        "A" + "0" * 63,    # 大写
        "0" * 62 + "zz",   # 非 hex
        "g" + "0" * 63,    # 非 hex
        "",                 # 空
        "   ",              # 纯空白
        None,
        123,
    ]
    for bad in bad_keys:
        with pytest.raises(InvalidArgumentError) as exc:
            repo.get(PRODUCT_KEY, bad)  # type: ignore[arg-type]
        assert exc.value.details == {"field": "sha256",
                                     "reason": "invalid_sha256"}
        public = json.dumps(exc.value.to_public(), ensure_ascii=False)
        assert set(exc.value.to_public()) == {"code", "message", "details"}
        if isinstance(bad, str) and bad:
            assert bad not in public, f"invalid sha256 error echoed {bad!r}"
    # 非法键全部在触碰存储前被拒绝（零 SQL 读取）；合法键仍可查询。
    assert calls["n"] == 0
    assert repo.get(PRODUCT_KEY, sha_tag(1)) == asset()
    assert calls["n"] == 1


def test_register_rejects_non_asset_argument(repo, database) -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        repo.register(object())  # type: ignore[arg-type]
    assert exc.value.details == {"field": "asset", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError):
        repo.register("not-an-asset")  # type: ignore[arg-type]


# ================================================================ migration 9 schema


def test_migration_9_registry_prefix_through_9_is_contiguous_and_frozen() -> None:
    """历史版本 1–9 连续且冻结（本文件只断言历史前缀；当前尾部由
    ``test_sqlite_database`` 负责）。"""
    registered = get_migrations()
    assert len(registered) >= 9
    prefix = registered[:9]
    assert [migration.version for migration in prefix] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert prefix[8].version == 9
    assert prefix[8].name == _V9_NAME
    assert len(prefix[8].statements) == 6
    # migration 1-8 名称保持历史稳定（9 只在 8 之后追加）。
    assert prefix[0].name == "create-mutation-journal-and-product-revisions"
    assert prefix[7].name == "create-initial-hero-versions"
    rebuilt = tuple(
        type(m)(version=m.version, name=m.name, statements=m.statements)
        for m in prefix
    )
    assert [r.checksum for r in rebuilt] == [m.checksum for m in prefix]


def test_migration_9_column_shapes_pks_and_fks(db_path) -> None:
    SQLiteDatabase(db_path).migrate()
    # 全局事实：sha256 主键；事实列全部 NOT NULL。
    assert _columns(db_path, "media_asset_facts") == [
        ("sha256", "TEXT", 1, 1),
        ("image_format", "TEXT", 1, 0),
        ("width", "INTEGER", 1, 0),
        ("height", "INTEGER", 1, 0),
        ("byte_size", "INTEGER", 1, 0),
        ("created_at", "TEXT", 1, 0),
    ]
    # Product 关联：复合主键 (product_key, sha256)；不存 bytes/路径/临时 ID/角色/顺序。
    assert _columns(db_path, "product_gallery_assets") == [
        ("product_key", "TEXT", 1, 1),
        ("sha256", "TEXT", 1, 2),
        ("basename", "TEXT", 1, 0),
        ("created_by", "TEXT", 1, 0),
        ("created_at", "TEXT", 1, 0),
    ]
    assert _foreign_keys(db_path, "product_gallery_assets") == [
        ("media_asset_facts", "sha256", "sha256")
    ]
    assert _GALLERY_TRIGGERS <= _triggers(db_path)


def test_fresh_migrate_0_to_9_applies_and_is_idempotent(db_path) -> None:
    database = SQLiteDatabase(db_path)
    assert database.schema_version() == 0
    assert database.migrate() == (1, 2, 3, 4, 5, 6, 7, 8, 9)
    assert database.schema_version() == 9
    assert _GALLERY_TABLES <= _tables(db_path)
    assert _GALLERY_TRIGGERS <= _triggers(db_path)
    assert database.migrate() == ()
    assert len(_ledger(db_path)) == 9
    assert database.schema_version() == 9


def test_v8_ledger_upgrades_to_v9_preserving_existing_rows(
    db_path, monkeypatch,
) -> None:
    """旧软件（只认识 version 1-8）迁移到 v8 并写入业务行后，升级版软件只追加
    version 9，既有 v8 数据原样保留，1-8 名称/checksum 不改写。"""
    real = get_migrations()
    assert real[-1].version == 9
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:8])
    database = SQLiteDatabase(db_path)
    assert database.migrate() == (1, 2, 3, 4, 5, 6, 7, 8)
    assert database.schema_version() == 8
    assert not (_GALLERY_TABLES & _tables(db_path))
    # 在 v8 领域表写入业务行（audit_events 无外键，代表既有 v8 数据）。
    conn = _raw(db_path)
    try:
        conn.execute(
            "INSERT INTO audit_events (event_id, actor, source, action,"
            " object_type, object_id, result, occurred_at)"
            " VALUES (?, ?, 'web', ?, ?, ?, 'success', ?)",
            ("evt-preserve-1", "alice", "gallery.probe", "product", "p-1",
             _FIXED_TS),
        )
    finally:
        conn.close()
    ledger_v8 = _ledger(db_path)
    monkeypatch.setattr(migrations_module, "MIGRATIONS", real[:9])
    assert database.migrate() == (9,)
    assert database.schema_version() == 9
    assert _GALLERY_TABLES <= _tables(db_path)
    # 既有 v8 业务行保留；台账 1-8 行未被改写。
    assert _count(db_path, "audit_events", "event_id = ?",
                  ("evt-preserve-1",)) == 1
    ledger = _ledger(db_path)
    assert [row[0] for row in ledger] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert ledger[:8] == ledger_v8
    for index, migration in enumerate(real[:8]):
        assert ledger[index][1] == migration.name
        assert ledger[index][2] == migration.checksum
    assert ledger[8][1] == real[8].name
    assert ledger[8][2] == real[8].checksum
    # v9 重跑幂等。
    assert database.migrate() == ()
    assert len(_ledger(db_path)) == 9
    # 升级后的库可正常使用 Gallery Repository。
    repository = SQLiteProductGalleryRepository(database)
    item = asset()
    assert repository.register(item) == item
    assert repository.get(PRODUCT_KEY, sha_tag(1)) == item


def test_concurrent_migrate_is_idempotent_and_both_succeed(db_path) -> None:
    """两个并发 migrate() 都成功，且只有一个返回新应用版本。"""
    database_a = SQLiteDatabase(db_path)
    database_b = SQLiteDatabase(db_path)
    results: list[object] = []
    errors: list[Exception] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def run(database: SQLiteDatabase) -> None:
        try:
            barrier.wait(timeout=10)
            newly = database.migrate()
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(newly)

    threads = [
        threading.Thread(target=run, args=(database_a,)),
        threading.Thread(target=run, args=(database_b,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert sorted(results) == [(), (1, 2, 3, 4, 5, 6, 7, 8, 9)]
    assert len(_ledger(db_path)) == 9
    assert database_a.schema_version() == 9
    assert SQLiteDatabase(db_path).migrate() == ()


def test_gallery_tables_reject_illegal_rows_via_checks(db_path) -> None:
    """数据库 CHECK 防御：坏 sha（大写/长度错/非 hex）、非正整数/非整型尺寸、
    空或含控制字符的 token 一律被 SQLite 拒绝。"""
    SQLiteDatabase(db_path).migrate()
    bad_facts = [
        dict(sha256="A" + "0" * 63),
        dict(sha256="0" * 63),
        dict(sha256="0" * 65),
        dict(sha256="0" * 62 + "zz"),
        dict(sha256="", ),
        dict(width=0),
        dict(width=-1),
        dict(height=0),
        dict(byte_size=0),
        dict(width=1.5),  # 浮点不是 integer（'800' 文本会被 INTEGER affinity 归一）
        dict(width="abc"),
        dict(image_format=""),
        dict(image_format="jpeg\nx"),
    ]
    for overrides in bad_facts:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_facts(db_path, **overrides)
    bad_assoc = [
        dict(product_key=""),
        dict(product_key="has space"),
        dict(product_key="ctl\x01key"),  # 控制字符（NUL 不在 DB 层 1..31 范围）
        dict(basename=""),
        dict(basename="a\x01b"),
        dict(created_by=""),
        dict(created_by="x\x1fy"),
        dict(sha256="A" + "0" * 63),
    ]
    _insert_facts(db_path, sha256=sha_tag(1))
    for overrides in bad_assoc:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_assoc(db_path, **overrides)
    # 合法行仍可写入。
    _insert_assoc(db_path)
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 1


def test_gallery_association_fk_requires_global_facts(db_path) -> None:
    """product_gallery_assets.sha256 外键引用 media_asset_facts：缺失全局事实的
    关联行（孤儿行）在 FK 开启时被拒绝。"""
    SQLiteDatabase(db_path).migrate()
    with pytest.raises(sqlite3.IntegrityError):
        _insert_assoc(db_path, foreign_keys=True)
    # 先建全局事实后关联可写。
    _insert_facts(db_path)
    _insert_assoc(db_path, foreign_keys=True)
    assert _count(db_path, "product_gallery_assets") == 1


def test_gallery_tables_reject_update_and_delete_via_triggers(
    database, repo, db_path,
) -> None:
    """两表只增不改：UPDATE/DELETE 一律被 append-only trigger 拒绝。"""
    repo.register(asset())
    conn = _raw(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE media_asset_facts SET width = 999")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM media_asset_facts")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE product_gallery_assets SET created_by = 'bob'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM product_gallery_assets")
    finally:
        conn.close()
    # 行原样保留。
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 1
    assert repo.get(PRODUCT_KEY, sha_tag(1)) == asset()


# ================================================================ register / 读取


def test_register_new_asset_persists_facts_then_association(
    database, repo, db_path,
) -> None:
    item = asset()
    returned = repo.register(item)
    assert returned == item
    assert returned.created_at.tzinfo is UTC
    fetched = repo.get(PRODUCT_KEY, sha_tag(1))
    assert fetched == item
    assert fetched is not None
    assert fetched.basename == "foto-principal.jpg"
    assert repo.list(PRODUCT_KEY) == (item,)
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 1


def test_register_is_idempotent_for_canonical_replay(
    database, repo, db_path,
) -> None:
    """同 (product_key, sha256) canonical 完全一致 → 幂等返回既有行：零写入、
    不推进时间戳。跨时区同一时刻（规范化后全等）同样视为一致。"""
    item = asset(created_at=T0)
    first = repo.register(item)
    second = repo.register(asset())  # 同一 DTO
    assert second == first == item
    # 同一时刻的 +8 时区输入 → 构造即规范化 UTC → canonical 全等 → 幂等。
    plus8_instant = dt.datetime(2026, 2, 1, 16, 0, 0, tzinfo=PLUS8)
    assert plus8_instant.astimezone(UTC) == T0
    third = repo.register(asset(created_at=plus8_instant))
    assert third == item
    # 零写入：两表仍各一行，时间未被推进。
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 1
    rows = _raw(db_path).execute(
        "SELECT created_at FROM product_gallery_assets"
    ).fetchall()
    assert str(rows[0]["created_at"]) == _T_ENCODED
    assert repo.list(PRODUCT_KEY) == (item,)


def test_register_stored_values_are_canonical(
    database, repo, db_path,
) -> None:
    repo.register(asset(basename="  foto principal.jpg  ",
                        created_by=" alice ",
                        created_at=dt.datetime(2026, 2, 1, 16, 0, 0,
                                               tzinfo=PLUS8)))
    row = _raw(db_path).execute(
        "SELECT product_key, sha256, basename, created_by, created_at"
        " FROM product_gallery_assets"
    ).fetchone()
    # DTO 构造已剥离首尾空白并规范化 UTC；存储即为 canonical 值。
    assert row["basename"] == "foto principal.jpg"
    assert row["created_by"] == "alice"
    assert row["created_at"] == _T_ENCODED
    facts = _raw(db_path).execute(
        "SELECT image_format, width, height, byte_size, created_at"
        " FROM media_asset_facts"
    ).fetchone()
    assert facts["image_format"] == "jpeg"
    assert facts["created_at"] == _T_ENCODED


def test_list_orders_by_created_at_then_sha256_and_isolates_products(
    database, repo,
) -> None:
    # sha 标签：tag1='01…'，tag2='02…'，tag3='03…'（文本升序 = sha 升序）。
    by_sha = {
        1: asset(sha256=sha_tag(1), basename="a.jpg", created_at=T1),
        2: asset(sha256=sha_tag(2), basename="b.jpg", created_at=T0),
        3: asset(sha256=sha_tag(3), basename="c.jpg", created_at=T0),
        4: asset(sha256=sha_tag(0), basename="d.jpg", created_at=T2),
    }
    for tag in (1, 2, 3, 4):
        repo.register(by_sha[tag])
    # 另一 Product 只登记一条，验证隔离。
    other = asset(product_key=PRODUCT_OTHER, sha256=sha_tag(0),
                  created_at=T0)
    repo.register(other)
    listing = repo.list(PRODUCT_KEY)
    assert isinstance(listing, tuple)
    assert [item.sha256 for item in listing] == [
        sha_tag(2),  # T0
        sha_tag(3),  # T0，同 created_at → sha 升序（02 后是 03）
        sha_tag(1),  # T1
        sha_tag(0),  # T2
    ]
    assert [item.basename for item in listing] == [
        "b.jpg", "c.jpg", "a.jpg", "d.jpg",
    ]
    assert repo.list(PRODUCT_OTHER) == (other,)


# ================================================================ 冲突与跨 Product 复用


def test_same_product_content_fact_conflict_is_zero_change(
    database, repo, db_path,
) -> None:
    item = asset(width=1200)
    repo.register(item)
    conflict = asset(width=900)  # 同身份但全局内容事实不同
    with pytest.raises(ConflictError) as exc:
        repo.register(conflict)
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details == {"reason": "media_asset_fact_conflict"}
    _assert_no_echo(exc.value, PRODUCT_KEY, sha_tag(1), "foto-principal.jpg",
                    "alice", "1200", "900")
    # 零变化：两表行数不变，读取仍返回原素材。
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 1
    assert repo.get(PRODUCT_KEY, sha_tag(1)) == item
    assert repo.list(PRODUCT_KEY) == (item,)


def test_same_product_association_fact_conflicts_are_zero_change(
    database, repo, db_path,
) -> None:
    item = asset()
    repo.register(item)
    for overrides in (
        {"basename": "otro-nombre.jpg"},
        {"created_by": "bob"},
        {"created_at": T1},
    ):
        with pytest.raises(ConflictError) as exc:
            repo.register(asset(**overrides))
        assert exc.value.code is ErrorCode.CONFLICT
        assert exc.value.details == {"reason": "gallery_asset_conflict"}
        _assert_no_echo(exc.value, PRODUCT_KEY, sha_tag(1),
                        "otro-nombre.jpg", "bob", "2026-02-01T08:00:01")
        assert _count(db_path, "media_asset_facts") == 1
        assert _count(db_path, "product_gallery_assets") == 1
        assert repo.get(PRODUCT_KEY, sha_tag(1)) == item


def test_cross_product_same_sha_reuses_single_facts_row(
    database, repo, db_path,
) -> None:
    first = asset(product_key=PRODUCT_KEY, sha256=sha_tag(1),
                  basename="foto-a.jpg", created_by="alice")
    second = asset(product_key=PRODUCT_OTHER, sha256=sha_tag(1),
                   basename="foto-b.jpg", created_by="bob", created_at=T1)
    assert repo.register(first) == first
    returned = repo.register(second)
    assert returned == second
    # 同一 SHA 跨 Product 复用一份全局事实；两个 Product 各一条关联。
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 2
    assert repo.get(PRODUCT_KEY, sha_tag(1)) == first
    assert repo.get(PRODUCT_OTHER, sha_tag(1)) == second
    assert repo.list(PRODUCT_KEY) == (first,)
    assert repo.list(PRODUCT_OTHER) == (second,)
    # 复用不推进全局事实时间（事实创建时间保持首个登记时间）。
    facts = _raw(db_path).execute(
        "SELECT created_at FROM media_asset_facts"
    ).fetchone()
    assert str(facts["created_at"]) == _T_ENCODED


def test_cross_product_same_sha_content_fact_conflict_is_zero_change(
    database, repo, db_path,
) -> None:
    first = asset(product_key=PRODUCT_KEY, sha256=sha_tag(5), width=1200)
    repo.register(first)
    conflicting = asset(product_key=PRODUCT_OTHER, sha256=sha_tag(5),
                        width=900)
    with pytest.raises(ConflictError) as exc:
        repo.register(conflicting)
    assert exc.value.details == {"reason": "media_asset_fact_conflict"}
    _assert_no_echo(exc.value, PRODUCT_OTHER, sha_tag(5), "900")
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 1
    assert repo.list(PRODUCT_OTHER) == ()
    assert repo.get(PRODUCT_KEY, sha_tag(5)) == first


def test_get_then_register_replay_is_idempotent(database, repo) -> None:
    item = asset(created_at=T1)
    repo.register(item)
    fetched = repo.get(PRODUCT_KEY, sha_tag(1))
    assert fetched == item
    # 以读回对象重放 → canonical 全等 → 幂等成功。
    assert repo.register(fetched) == fetched
    assert repo.list(PRODUCT_KEY) == (item,)


# ================================================================ 并发登记


def test_concurrent_register_distinct_assets_all_succeed(
    database, repo,
) -> None:
    """同 Product 并发登记不同素材：全部成功，无冲突（事实/关联逐条独立）。"""
    start = threading.Barrier(5)
    errors: list[Exception] = []
    lock = threading.Lock()
    results: list[object] = []

    def worker(tag: int) -> None:
        try:
            start.wait()
            item = asset(sha256=sha_tag(tag), basename=f"foto-{tag}.jpg",
                         created_at=dt.datetime(2026, 2, 1, 8, 0, tag,
                                                tzinfo=UTC))
            result = repo.register(item)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)
            return
        with lock:
            results.append(result)

    threads = [threading.Thread(target=worker, args=(tag,))
               for tag in range(4)]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    assert len(results) == 4
    assert len(repo.list(PRODUCT_KEY)) == 4
    assert _count(database.path, "product_gallery_assets") == 4


def test_concurrent_register_identical_asset_is_idempotent_single_row(
    database, repo,
) -> None:
    """同身份同内容并发登记：两个调用都成功（一个写入、一个幂等重放），只落一行。"""
    item = asset()
    start = threading.Barrier(3)
    outcomes: list[Exception | None] = [None, None]

    def worker(index: int) -> None:
        try:
            start.wait()
            result = repo.register(item)
            assert result == item
            outcomes[index] = None
        except Exception as exc:  # noqa: BLE001
            outcomes[index] = exc

    thread_a = threading.Thread(target=worker, args=(0,))
    thread_b = threading.Thread(target=worker, args=(1,))
    thread_a.start()
    thread_b.start()
    start.wait()
    thread_a.join()
    thread_b.join()
    assert outcomes == [None, None]
    assert _count(database.path, "media_asset_facts") == 1
    assert _count(database.path, "product_gallery_assets") == 1
    assert repo.get(PRODUCT_KEY, sha_tag(1)) == item


def test_concurrent_register_same_identity_conflicting_facts_one_wins(
    database, repo,
) -> None:
    """同身份异内容事实并发登记：恰一个成功，另一个稳定 ConflictError
    （绝不 last-write-wins），最终恰好一行。"""
    start = threading.Barrier(3)
    outcomes: list[Exception | None] = [None, None]

    def worker(index: int, width: int) -> None:
        try:
            start.wait()
            repo.register(asset(width=width))
            outcomes[index] = None
        except Exception as exc:  # noqa: BLE001
            outcomes[index] = exc

    thread_a = threading.Thread(target=worker, args=(0, 1200))
    thread_b = threading.Thread(target=worker, args=(1, 900))
    thread_a.start()
    thread_b.start()
    start.wait()
    thread_a.join()
    thread_b.join()
    successes = [outcome for outcome in outcomes if outcome is None]
    failures = [outcome for outcome in outcomes if outcome is not None]
    assert len(successes) == 1
    assert len(failures) == 1
    assert isinstance(failures[0], ConflictError)
    assert failures[0].details == {"reason": "media_asset_fact_conflict"}
    assert _count(database.path, "media_asset_facts") == 1
    assert _count(database.path, "product_gallery_assets") == 1


# ================================================================ 损坏行 / 孤儿行


def test_orphan_association_missing_global_facts_fails_closed(
    database, repo, db_path,
) -> None:
    """关联行缺失全局事实（孤儿行，FK 被外部绕过）→ get/list/register 一律
    fail-closed corrupt_stored_record，不静默当不存在、不写入。"""
    _insert_assoc(db_path)  # 无对应 media_asset_facts 行
    with pytest.raises(CommerceOpsError) as exc:
        repo.get(PRODUCT_KEY, sha_tag(1))
    _assert_corrupt(exc.value)
    with pytest.raises(CommerceOpsError) as exc:
        repo.list(PRODUCT_KEY)
    _assert_corrupt(exc.value)
    # register 探测到既有（孤儿）关联 → corrupt，零写入。
    with pytest.raises(CommerceOpsError) as exc:
        repo.register(asset())
    _assert_corrupt(exc.value)
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 1
    # 同孤儿 sha 下另一 Product 首次登记（无关联、无事实）不受影响。
    fresh = asset(product_key=PRODUCT_OTHER, sha256=sha_tag(2))
    assert repo.register(fresh) == fresh
    assert repo.get(PRODUCT_OTHER, sha_tag(2)) == fresh


def test_corrupt_association_rows_fail_closed_on_get_and_list(
    database, repo, db_path,
) -> None:
    """关联行字段漂移（非 canonical 文本/坏时间/空 actor）→ corrupt_stored_record。"""
    # 同 Product 一条合法 + 一条损坏关联 → 整个 list fail-closed（不静默跳过）。
    _insert_facts(db_path)  # sha_tag(1)
    _insert_assoc(db_path)
    _drop_table_triggers(db_path, "product_gallery_assets")
    _update(db_path,
            "UPDATE product_gallery_assets SET basename = ?"
            " WHERE sha256 = ?",
            ("  leading-space.jpg", sha_tag(1)))
    _insert_facts(db_path, sha256=sha_tag(2))
    _insert_assoc(db_path, sha256=sha_tag(2), basename="ok.jpg")
    with pytest.raises(CommerceOpsError) as exc:
        repo.list(PRODUCT_KEY)
    _assert_corrupt(exc.value)

    corruptions = [
        ("basename", "  leading-space.jpg", False),   # 首尾空白（非 canonical）
        ("basename", "bad\x00name.jpg", True),        # 控制字符（绕过 CHECK）
        ("created_at", "2026-02-01T08:00:00", False),  # 非定宽 UTC（naive）
        ("created_at", "not-a-time", False),
        ("created_by", "", True),                      # 空 token（绕过 CHECK）
        ("created_by", "x\x01y", True),                # 控制字符（绕过 CHECK）
        ("created_by", "  ", False),                   # 纯空白 token（非 canonical）
    ]
    for column, value, need_bypass in corruptions:
        # 每条损坏独立重建素材对。
        tag = sha_tag(9)
        _insert_facts(db_path, sha256=tag)
        _insert_assoc(db_path, sha256=tag, basename="ok.jpg")
        _drop_table_triggers(db_path, "product_gallery_assets")
        _update(
            db_path,
            "UPDATE product_gallery_assets SET"
            f" {column} = ? WHERE sha256 = ?",
            (value, tag),
            ignore_checks=need_bypass,
        )
        with pytest.raises(CommerceOpsError) as exc:
            repo.get(PRODUCT_KEY, tag)
        _assert_corrupt(exc.value)
        # 清理该条损坏行，保证下一条在干净状态上注入。
        _purge_tag_rows(db_path, tag)


def test_corrupt_facts_rows_fail_closed_on_get_and_list(
    database, repo, db_path,
) -> None:
    """全局事实字段漂移（坏整数/坏格式码/坏 sha/坏时间）→ corrupt_stored_record。"""
    corruptions = [
        ("image_format", "JPEG", False),           # 大写（绕过形状规则）
        ("width", "abc", True),                    # 非整型文本
        ("width", 0, True),                         # 非正整数
        ("height", -5, True),
        ("byte_size", 1.5, True),                   # 浮点
        ("created_at", "2026-02-01 08:00:00", False),  # 非定宽 UTC
    ]
    for column, value, need_bypass in corruptions:
        tag = sha_tag(9)
        _insert_facts(db_path, sha256=tag, width=1200, height=1600)
        _insert_assoc(db_path, sha256=tag)
        _drop_table_triggers(db_path, "media_asset_facts")
        _update(
            db_path,
            "UPDATE media_asset_facts SET" f" {column} = ? WHERE sha256 = ?",
            (value, tag),
            ignore_checks=need_bypass,
        )
        with pytest.raises(CommerceOpsError) as exc:
            repo.get(PRODUCT_KEY, tag)
        _assert_corrupt(exc.value)
        _purge_tag_rows(db_path, tag)
    # 大写 sha 的关联/事实（绕过 CHECK）：``get`` 的查询键现经严格 64 位小写 hex
    # 校验（大写直接 InvalidArgumentError，见公共面测试），因此该篡改行只能经
    # ``list`` 整 Product 解码暴露——关联行 sha 为大写而全局事实为小写，事实查找
    # 缺失 → corrupt（不静默当不存在、不静默跳过）。
    _insert_facts(db_path, sha256="a" + "0" * 63)
    _insert_assoc(db_path, sha256="A" + "0" * 63, ignore_checks=True)
    with pytest.raises(CommerceOpsError) as exc:
        repo.list(PRODUCT_KEY)
    _assert_corrupt(exc.value)


def test_register_detects_corrupt_existing_row_without_writes(
    database, repo, db_path,
) -> None:
    """register 命中既有损坏行（此处为被外部改坏的关联时间）→ corrupt 且零写入。"""
    item = asset()
    repo.register(item)
    _drop_table_triggers(db_path, "product_gallery_assets")
    _update(db_path,
            "UPDATE product_gallery_assets SET created_at = ?"
            " WHERE sha256 = ?",
            ("not-a-time", sha_tag(1)))
    with pytest.raises(CommerceOpsError) as exc:
        repo.register(item)
    _assert_corrupt(exc.value)
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 1


def test_corrupt_row_errors_never_echo_row_values(
    database, repo, db_path,
) -> None:
    _insert_facts(db_path, width=1200, height=1600)
    _insert_assoc(db_path, basename="secreto-interno.jpg", created_by="bob")
    _drop_table_triggers(db_path, "product_gallery_assets")
    _update(db_path,
            "UPDATE product_gallery_assets SET basename = ?"
            " WHERE sha256 = ?",
            ("\x00evil-name.jpg", sha_tag(1)), ignore_checks=True)
    with pytest.raises(CommerceOpsError) as exc:
        repo.get(PRODUCT_KEY, sha_tag(1))
    _assert_corrupt(exc.value)
    _assert_no_echo(exc.value, PRODUCT_KEY, sha_tag(1), "\x00evil-name.jpg",
                    "secreto-interno.jpg", "bob", "alice", _T_ENCODED)


# ================================================================ 故障映射与脱敏


def test_mid_transaction_failure_rolls_back_whole_register(
    database, repo, db_path, monkeypatch,
) -> None:
    """全局事实插入后/或关联插入时注入失败 → 整个 IMMEDIATE 事务回滚零残留。"""
    # 事实行插入失败：两表都零行。
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "INSERT INTO media_asset_facts")
    with pytest.raises(CommerceOpsError) as exc:
        repo.register(asset())
    assert isinstance(exc.value, ConfigurationError)
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0
    # 关联行插入失败（事实行已在本事务写入）→ 事实行也整体回滚。
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "INSERT INTO product_gallery_assets")
    with pytest.raises(CommerceOpsError) as exc:
        repo.register(asset(sha256=sha_tag(2)))
    assert exc.value.details == {"reason": "storage_failure"}
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0
    # 故障解除后可正常登记。
    assert repo.register(asset(sha256=sha_tag(2))) == asset(sha256=sha_tag(2))
    assert _count(db_path, "media_asset_facts") == 1


def test_register_probe_storage_failure_maps_to_storage_failure(
    database, repo, db_path, monkeypatch,
) -> None:
    """register 探测查询（关联存在性）的 sqlite3 故障 → 固定 storage_failure，
    不吞掉、不误分类为冲突/不存在，零写入。"""
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "SELECT product_key, sha256")
    with pytest.raises(CommerceOpsError) as exc:
        repo.register(asset())
    assert isinstance(exc.value, ConfigurationError)
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    _assert_no_echo(exc.value, "injected", PRODUCT_KEY, sha_tag(1),
                    "foto-principal.jpg", "alice")
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0


def test_register_classification_probe_failure_maps_to_storage_failure(
    database, repo, db_path, monkeypatch,
) -> None:
    """IntegrityError 回滚后的分类探测故障同样不得吞掉：注入 INSERT 冲突后再让
    分类探测 SELECT 失败 → 固定 storage_failure（不误报冲突/不存在）。"""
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
                "INSERT INTO media_asset_facts"
            ):
                state["phase"] = 2
                raise sqlite3.IntegrityError("UNIQUE constraint failed (injected)")
            if state["phase"] == 2 and text.lstrip().startswith(
                "SELECT product_key, sha256"
            ):
                state["phase"] = 3
                raise sqlite3.OperationalError("not authorized (injected)")
            return self._conn.execute(sql, *parameters)

    def failing_connect():
        return _ProxyConnection(real_connect())

    monkeypatch.setattr(database, "connect", failing_connect)
    with pytest.raises(CommerceOpsError) as exc:
        repo.register(asset())
    assert isinstance(exc.value, ConfigurationError)
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}
    _assert_no_echo(exc.value, "injected", "UNIQUE", "not authorized",
                    PRODUCT_KEY, sha_tag(1))
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0


def test_closed_connection_maps_to_storage_failure(
    database, repo, monkeypatch,
) -> None:
    """连接已被关闭 → sqlite3 故障统一映射固定 storage_failure。"""
    real_connect = database.connect

    def closed_connect():
        conn = real_connect()
        conn.close()
        return conn

    monkeypatch.setattr(database, "connect", closed_connect)
    for call in (
        lambda: repo.get(PRODUCT_KEY, sha_tag(1)),
        lambda: repo.list(PRODUCT_KEY),
        lambda: repo.register(asset()),
    ):
        with pytest.raises(CommerceOpsError) as exc:
            call()
        assert isinstance(exc.value, ConfigurationError)
        assert exc.value.code is ErrorCode.CONFIGURATION
        assert exc.value.details == {"reason": "storage_failure"}


def test_conflict_errors_never_echo_dynamic_values(database, repo) -> None:
    item = asset(created_by="内部账号-alice", basename="素材-秘密-1.jpg")
    repo.register(item)
    for overrides in (
        {"width": 900},
        {"basename": "素材-秘密-2.jpg"},
        {"created_by": "内部账号-bob"},
    ):
        with pytest.raises(ConflictError) as exc:
            repo.register(asset(**overrides))
        public = json.dumps(exc.value.to_public(), ensure_ascii=False)
        for leaked in (PRODUCT_KEY, sha_tag(1), "foto-principal.jpg",
                       "内部账号-alice", "内部账号-bob", "素材-秘密-1.jpg",
                       "素材-秘密-2.jpg", "alice", _T_ENCODED):
            assert leaked not in public, f"conflict echoed {leaked!r}"
        assert exc.value.code is ErrorCode.CONFLICT
        assert set(exc.value.details) == {"reason"}


def test_storage_and_corrupt_errors_never_echo_paths_or_sqlite_text(
    database, repo, db_path, monkeypatch,
) -> None:
    secret_basename = "confidencial-内部.jpg"
    item = asset(basename=secret_basename)
    repo.register(item)
    # corrupt 错误不回显行值/SQLite 正文。
    _drop_table_triggers(db_path, "product_gallery_assets")
    _update(db_path,
            "UPDATE product_gallery_assets SET created_by = ?"
            " WHERE sha256 = ?",
            ("\x02", sha_tag(1)), ignore_checks=True)
    with pytest.raises(CommerceOpsError) as exc:
        repo.get(PRODUCT_KEY, sha_tag(1))
    _assert_no_echo(exc.value, secret_basename, PRODUCT_KEY, sha_tag(1),
                    "alice", db_path, "sqlite", "UPDATE", "no such table",
                    "UNIQUE")
    # storage 错误不回显路径/SQLite 正文/动态值。
    _install_oneshot_sql_failure(monkeypatch, database,
                                 "INSERT INTO product_gallery_assets")
    with pytest.raises(CommerceOpsError) as exc:
        repo.register(asset(sha256=sha_tag(3)))
    _assert_no_echo(exc.value, secret_basename, PRODUCT_KEY, sha_tag(3),
                    db_path, "injected", "OperationalError", "sqlite3",
                    "no such table", "UNIQUE")


# ================================================================ register_locked


class _ProxyConnection:
    """连接级 SQL 故障代理：透明转发真实 sqlite3.Connection，可按前缀注入
    一次性 sqlite3 错误（register_locked 事务内故障注入用；透明代理仍通过
    连接门禁的 ``in_transaction`` duck-typing）。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __getattr__(self, name: str):
        return getattr(self._conn, name)

    def execute(self, sql: object, *parameters: object):
        return self._conn.execute(sql, *parameters)


def test_register_locked_rejects_non_transaction_connection(database, db_path) -> None:
    """非事务调用稳定拒绝：conn 未处于显式事务 → InvalidStateError
    （reason=not_in_transaction），不隐式开事务、零写入。"""
    repo = SQLiteProductGalleryRepository(database)
    conn = database.connect()
    try:
        assert conn.in_transaction is False
        with pytest.raises(InvalidStateError) as exc:
            repo.register_locked(conn, asset())
        assert exc.value.code is ErrorCode.INVALID_STATE
        assert exc.value.details == {"reason": "not_in_transaction"}
        _assert_no_echo(exc.value, PRODUCT_KEY, sha_tag(1), "foto-principal.jpg")
        # 拒绝发生在任何 SQL 写之前，也不隐式开启事务。
        assert conn.in_transaction is False
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0


def test_register_locked_rejects_invalid_connection_and_asset(
    database, repo, db_path,
) -> None:
    """连接/素材类型非法稳定拒绝：不暴露 sqlite3 事务语义的连接 → InvalidArgumentError
    （field=conn, invalid_type）；合法事务连接 + 非素材 → 与 register 同值
    InvalidArgumentError（field=asset, invalid_type），零写入。"""
    with pytest.raises(InvalidArgumentError) as exc:
        repo.register_locked(object(), asset())  # type: ignore[arg-type]
    assert exc.value.details == {"field": "conn", "reason": "invalid_type"}
    conn = database.connect()
    try:
        with database.transaction(conn):
            with pytest.raises(InvalidArgumentError) as exc:
                repo.register_locked(conn, object())  # type: ignore[arg-type]
            assert exc.value.details == {"field": "asset", "reason": "invalid_type"}
            # 非法素材不触碰任何业务表。
            assert conn.execute(
                "SELECT count(*) FROM product_gallery_assets").fetchone()[0] == 0
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0


class _FakeInTransactionConnection:
    """伪造 ``in_transaction=True`` 但无 callable ``execute`` 的假连接（坏连接
    稳定拒绝测试用：必须被门禁拒绝而非泄漏原始 AttributeError）。"""

    @property
    def in_transaction(self) -> bool:
        return True


def test_register_locked_rejects_fake_in_transaction_conn_without_execute(
    database, repo, db_path,
) -> None:
    """伪造 in_transaction=True 但无 callable execute → 稳定 InvalidArgumentError
    （field=conn, invalid_type，零 SQL/零写入），不泄漏原始 AttributeError。"""
    fake = _FakeInTransactionConnection()
    with pytest.raises(InvalidArgumentError) as exc:
        repo.register_locked(fake, asset())  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.details == {"field": "conn", "reason": "invalid_type"}
    _assert_no_echo(exc.value, PRODUCT_KEY, sha_tag(1), "foto-principal.jpg")
    # 拒绝发生在任何 SQL 之前：库中零行（假连接从未被用于执行）。
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0
    # 真实连接不受影响（透明代理仍可登记）。
    conn = database.connect()
    try:
        with database.transaction(conn):
            assert repo.register_locked(conn, asset()) == asset()
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 1


def test_register_locked_external_transaction_success_and_does_not_commit(
    database, repo, db_path,
) -> None:
    """外部事务成功：原语只登记调用方事务内的未提交行——返回规范化素材后事务仍
    活动（in_transaction=True）、外部读取仍为零行；调用方 COMMIT 后才落库。"""
    item = asset()
    conn = database.connect()
    try:
        with database.transaction(conn):
            returned = repo.register_locked(conn, item)
            assert returned == item
            assert conn.in_transaction is True        # 原语未提交连接
            # 未提交行对外部连接不可见（原语没有隐式 COMMIT）。
            assert _count(db_path, "media_asset_facts") == 0
            assert _count(db_path, "product_gallery_assets") == 0
        assert conn.in_transaction is False           # 调用方事务已 COMMIT
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 1
    assert repo.get(PRODUCT_KEY, sha_tag(1)) == item


def test_register_locked_external_rollback_and_outer_exception_leave_zero_residue(
    database, repo, db_path,
) -> None:
    """原语不提交连接：调用方显式 ROLLBACK，或成功登记后外层抛异常 → 整事务
    回滚零残留。"""
    # 场景 1：调用方显式 ROLLBACK 丢弃原语登记。
    conn = database.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        assert repo.register_locked(conn, asset()) == asset()
        conn.execute("ROLLBACK")
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0
    # 场景 2：原语成功后外层（提交器）抛普通异常 → with 整体回滚。
    conn = database.connect()
    try:
        with pytest.raises(RuntimeError, match="outer failure"):
            with database.transaction(conn):
                repo.register_locked(conn, asset(sha256=sha_tag(2)))
                raise RuntimeError("outer failure")
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0


def test_register_locked_conflict_aborts_whole_external_transaction(
    database, repo, db_path,
) -> None:
    """事务内先成功登记、随后同身份内容冲突 → 稳定 ConflictError
    （media_asset_fact_conflict）且**整事务**（含先前成功登记）回滚零残留。"""
    conn = database.connect()
    try:
        with pytest.raises(ConflictError) as exc:
            with database.transaction(conn):
                repo.register_locked(conn, asset())
                repo.register_locked(conn, asset(width=900))
        assert exc.value.code is ErrorCode.CONFLICT
        assert exc.value.details == {"reason": "media_asset_fact_conflict"}
        _assert_no_echo(exc.value, PRODUCT_KEY, sha_tag(1), "900", "1200")
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0


def test_register_locked_single_transaction_idempotent_and_cross_product_reuse(
    database, repo, db_path,
) -> None:
    """同一外部事务内多次登记：canonical 重放幂等返回既有行（单关联行）；跨
    Product 同 SHA 内容一致 → 复用同一份全局事实只追加关联行；复用不推进时间。"""
    conn = database.connect()
    try:
        with database.transaction(conn):
            first = repo.register_locked(conn, asset())
            assert first == asset()
            replay = repo.register_locked(conn, asset())   # canonical 重放
            assert replay == first == asset()
            other = repo.register_locked(
                conn,
                asset(product_key=PRODUCT_OTHER, sha256=sha_tag(1),
                      basename="foto-b.jpg", created_by="bob", created_at=T1),
            )
            assert other.basename == "foto-b.jpg"
            assert other.created_by == "bob"
            assert conn.in_transaction is True
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 1
    assert _count(db_path, "product_gallery_assets") == 2
    assert repo.get(PRODUCT_KEY, sha_tag(1)) == asset()
    other_row = repo.get(PRODUCT_OTHER, sha_tag(1))
    assert other_row is not None
    assert (other_row.basename, other_row.created_by) == ("foto-b.jpg", "bob")
    facts = _raw(db_path).execute(
        "SELECT created_at FROM media_asset_facts").fetchone()
    assert str(facts["created_at"]) == _T_ENCODED


def test_register_locked_conflicts_with_committed_rows_are_zero_change(
    database, repo, db_path,
) -> None:
    """与已提交行冲突（同/跨 Product）→ 稳定 ConflictError 且原因与独立 register
    语义一致；冲突事务整体回滚，基线零变化。"""
    item = asset()
    repo.register(item)
    conn = database.connect()
    try:
        # 同身份内容事实漂移。
        with pytest.raises(ConflictError) as exc:
            with database.transaction(conn):
                repo.register_locked(conn, asset(width=900))
        assert exc.value.details == {"reason": "media_asset_fact_conflict"}
        # 同身份关联事实漂移（basename / created_by / created_at）。
        for overrides in (
            {"basename": "otro-nombre.jpg"},
            {"created_by": "bob"},
            {"created_at": T1},
        ):
            with pytest.raises(ConflictError) as exc:
                with database.transaction(conn):
                    repo.register_locked(conn, asset(**overrides))
            assert exc.value.details == {"reason": "gallery_asset_conflict"}
            _assert_no_echo(exc.value, PRODUCT_KEY, sha_tag(1),
                            "otro-nombre.jpg", "bob")
        # 跨 Product 同 SHA 内容事实不一致 → 事实冲突（关联不存在也不追加）。
        repo.register(asset(product_key=PRODUCT_OTHER, sha256=sha_tag(5),
                            width=1200, basename="foto-5.jpg"))
        with pytest.raises(ConflictError) as exc:
            with database.transaction(conn):
                repo.register_locked(
                    conn,
                    asset(product_key=PRODUCT_KEY, sha256=sha_tag(5), width=900))
        assert exc.value.details == {"reason": "media_asset_fact_conflict"}
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 2
    assert _count(db_path, "product_gallery_assets") == 2
    assert repo.get(PRODUCT_KEY, sha_tag(1)) == item
    # 幂等重放（读回既有行）在外部事务内仍成功、零写入。
    conn = database.connect()
    try:
        with database.transaction(conn):
            replayed = repo.register_locked(conn, item)
            assert replayed == item
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 2
    assert _count(db_path, "product_gallery_assets") == 2


def test_register_locked_integrity_error_defensive_classification(
    database, repo, db_path,
) -> None:
    """IntegrityError 防御路径在外部事务内确定性分类（不解析 SQLite 正文）：
    归因冲突 → ConflictError 整体回滚；分类探测故障 → storage_failure。"""
    # 场景 1：注入事实行唯一约束冲突（空库）→ 兜底冲突分类，零残留。
    conn = database.connect()
    state = {"armed": True}

    def failing_execute(sql: object, *parameters: object):
        text = sql if isinstance(sql, str) else ""
        if state["armed"] and text.lstrip().startswith(
            "INSERT INTO media_asset_facts"
        ):
            state["armed"] = False
            raise sqlite3.IntegrityError("UNIQUE constraint failed (injected)")
        return conn.execute(sql, *parameters)

    proxy = _ProxyConnection(conn)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(proxy, "execute", failing_execute)
    try:
        with pytest.raises(ConflictError) as exc:
            with database.transaction(proxy):
                repo.register_locked(proxy, asset())
        assert exc.value.code is ErrorCode.CONFLICT
        assert exc.value.details == {"reason": "gallery_register_conflict"}
        assert isinstance(exc.value.__cause__, sqlite3.IntegrityError)
        _assert_no_echo(exc.value, PRODUCT_KEY, sha_tag(1),
                        "UNIQUE constraint failed (injected)")
    finally:
        monkeypatch.undo()
        conn.close()
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0


def test_register_locked_classification_probe_failure_maps_to_storage_failure(
    database, repo, db_path,
) -> None:
    """IntegrityError 后的分类探测再失败 → 固定 storage_failure（不吞掉、不误报
    冲突/不存在），整事务回滚零残留。"""
    conn = database.connect()
    state = {"phase": 1}

    def failing_execute(sql: object, *parameters: object):
        text = sql if isinstance(sql, str) else ""
        if state["phase"] == 1 and text.lstrip().startswith(
            "INSERT INTO media_asset_facts"
        ):
            state["phase"] = 2
            raise sqlite3.IntegrityError("UNIQUE constraint failed (injected)")
        if state["phase"] == 2 and text.lstrip().startswith(
            "SELECT product_key, sha256"
        ):
            state["phase"] = 3
            raise sqlite3.OperationalError("probe unavailable (injected)")
        return conn.execute(sql, *parameters)

    proxy = _ProxyConnection(conn)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(proxy, "execute", failing_execute)
    try:
        with pytest.raises(CommerceOpsError) as exc:
            with database.transaction(proxy):
                repo.register_locked(proxy, asset())
        assert isinstance(exc.value, ConfigurationError)
        assert exc.value.code is ErrorCode.CONFIGURATION
        assert exc.value.details == {"reason": "storage_failure"}
        _assert_no_echo(exc.value, PRODUCT_KEY, sha_tag(1), "injected",
                        "UNIQUE", "probe unavailable")
    finally:
        monkeypatch.undo()
        conn.close()
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 0


def test_register_locked_corrupt_rows_and_closed_connection_fail_closed(
    database, repo, db_path,
) -> None:
    """事务内命中损坏/孤儿既有行 → corrupt_stored_record 零写入；关闭连接 →
    storage_failure。"""
    # 孤儿关联（缺失全局事实）。
    _insert_assoc(db_path)
    conn = database.connect()
    try:
        with pytest.raises(CommerceOpsError) as exc:
            with database.transaction(conn):
                repo.register_locked(conn, asset())
        _assert_corrupt(exc.value)
    finally:
        conn.close()
    assert _count(db_path, "media_asset_facts") == 0
    assert _count(db_path, "product_gallery_assets") == 1
    # 事实被外部改坏（非定宽时间）→ 幂等重放也 corrupt。
    _purge_tag_rows(db_path, sha_tag(1))
    item = asset()
    repo.register(item)
    _drop_table_triggers(db_path, "product_gallery_assets")
    _update(db_path,
            "UPDATE product_gallery_assets SET created_at = ?"
            " WHERE sha256 = ?", ("not-a-time", sha_tag(1)))
    conn = database.connect()
    try:
        with pytest.raises(CommerceOpsError) as exc:
            with database.transaction(conn):
                repo.register_locked(conn, item)
        _assert_corrupt(exc.value)
    finally:
        conn.close()
    assert _count(db_path, "product_gallery_assets") == 1
    # 已关闭连接：读取事务状态遇 sqlite3 故障 → storage_failure。
    conn = database.connect()
    conn.close()
    with pytest.raises(CommerceOpsError) as exc:
        repo.register_locked(conn, asset())
    assert isinstance(exc.value, ConfigurationError)
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "storage_failure"}


def test_register_delegates_to_shared_locked_primitive(
    database, repo, monkeypatch,
) -> None:
    """register 是 register_locked 的独立事务包装：恰好委托一次同一原语，调用时
    连接处于显式事务；不保留第二套登记逻辑。"""
    calls: list[tuple[object, ProductGalleryAsset, bool]] = []
    original = repo.register_locked

    def recording(conn: object, item: ProductGalleryAsset) -> ProductGalleryAsset:
        calls.append((conn, item, conn.in_transaction))  # type: ignore[attr-defined]
        return original(conn, item)  # type: ignore[arg-type]

    monkeypatch.setattr(repo, "register_locked", recording)
    item = asset()
    assert repo.register(item) == item
    assert len(calls) == 1
    conn, seen, in_transaction = calls[0]
    assert seen == item
    # 委托发生在 register 自己开启的独立 BEGIN IMMEDIATE 事务内。
    assert in_transaction is True
    assert repo.get(PRODUCT_KEY, sha_tag(1)) == item
    assert _count(database.path, "media_asset_facts") == 1
    assert _count(database.path, "product_gallery_assets") == 1
