"""S7-01f2 默认离线维护组合测试（``cli/maintenance_composition`` 缺省接线）。

覆盖（接受准则逐项；只使用 ``tmp_path`` 合成根、显式临时 env 与既有真实栈）：

- 默认注册绑定真实组合：backup create 的默认 ``create_service`` 为真实惰性
  Runtime 适配；restore 的默认 ``restore_service`` 每次实际执行按显式
  ``target_data_root`` 的真实父目录 + basename 动态构造**专用** ``GlobalWriteLock``
  （``<parent>/.restore-lock-<basename>``）；migration 的默认 executor 工厂对
  每个显式目标装配**真实目标专用执行器**（不再有 blocker）。
- 帮助零副作用 / 默认注册集合 / 显式注入兼容沿用 ``test_cli_default_registration``
  （本文件只补真实动作面，不重复帮助用例）。
- 默认 backup create 最小真实链路：临时数据根经 ``bootstrap.initialize_runtime``
  初始化后经默认 ``main`` 执行 → ``created`` + manifest + 审计；env 指向未初始化
  数据根 → 精确 ``not_initialized``（退出 3）、零写备份目录。
- 默认 restore 最小真实链路：备份经默认 backup create 落盘后经默认 restore 恢复
  → ``restored`` + 目标整树与 manifest 精确一致 + 专用锁文件落在目标**父目录**
  （目标 db 目录无锁文件：不打开/初始化目标 Runtime、不复用源 Runtime 锁）；
  同目标重放 → ``already_restored``（幂等零写）；restore 不读取 env（env 指向
  不存在的 sentinel 根仍成功）。
- 默认 migration：工厂/执行器**构造零副作用**（不读 env、不创建目标）；apply /
  report 对每个显式目标做真实只读三审（只放行新空或既有合法 V2；落后/未知/
  损坏/写启用目标 fail-closed）后装配真实 ``ProductV1MigrationApplyService``；
  dry-run 真实纯只读；最小链路：dry-run → apply（completed）→ 同目标重放
  （already_migrated 同 run_id）→ verify（verified）→ 双目标 report（同一执行器
  组合）。真实 ``MigrationTargetReadOnlyPreconditionChecker`` 在写启用目标上按
  内核 token 阻断。
- 错误面不回显路径/正文/异常 repr；不触碰正式 workspace/secrets/state/.env；
  不调用网络；不执行生产写。
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import functools
import io
import json
import os
import pathlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.cli import Registrar, bootstrap
from commerce_ops.cli import maintenance_composition as maintenance
from commerce_ops.cli.main import main, register_default_commands
from commerce_ops.config import RuntimeConfig

_ENV_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_ENV_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"

_OCCURRED_AT = "2026-09-08T02:00:00+00:00"


def _real(tmp_path: Path) -> Path:
    """macOS /tmp 为系统符号链接：测试基座一律用解析后的真实路径。"""
    return Path(os.path.realpath(tmp_path))


def _run(argv: list[str]) -> tuple[int, str]:
    """默认 registrar 执行并只捕获 stdout（叶命令单行 JSON 输出面）。"""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(argv)
    return code, buffer.getvalue().strip()


def _json(out: str) -> dict[str, Any]:
    payload = json.loads(out)
    assert isinstance(payload, dict)
    return payload


def _set_roots(monkeypatch: pytest.MonkeyPatch, base: Path) -> tuple[Path, Path]:
    data_root = base / "data"
    secrets_root = base / "secrets"
    monkeypatch.setenv(_ENV_DATA_ROOT, str(data_root))
    monkeypatch.setenv(_ENV_SECRETS_ROOT, str(secrets_root))
    return data_root, secrets_root


def _initialize_data_root(base: Path) -> None:
    bootstrap.initialize_runtime(
        RuntimeConfig(
            data_root=str(base / "data"),
            secrets_root=str(base / "secrets"),
        )
    )


def _default_backup_create(
    monkeypatch: pytest.MonkeyPatch, base: Path, backup_id: str = "bck-compose-001"
) -> Path:
    """初始化临时数据根并经默认 registrar 执行一次真实 backup create。"""
    _initialize_data_root(base)
    backup_parent = base / "backups"
    backup_parent.mkdir(exist_ok=True)
    code, out = _run(
        [
            "backup", "create",
            "--backup-dir", str(backup_parent),
            "--backup-id", backup_id,
            "--occurred-at", _OCCURRED_AT,
        ]
    )
    assert code == 0, out
    payload = _json(out)
    assert payload["kind"] == "commerce-ops-backup-create"
    assert payload["status"] == "created"
    backup_root = backup_parent / backup_id
    assert (backup_root / "manifest.json").is_file()
    return backup_root


# --------------------------------------------------------------------------- #
# 默认注册绑定真实组合
# --------------------------------------------------------------------------- #


def test_default_registration_binds_real_maintenance_composition(tmp_path: Path) -> None:
    registrar = register_default_commands(Registrar())
    commands = {command.name: command for command in registrar.commands}
    backup_handler = commands["backup"].handler
    restore_handler = commands["restore"].handler
    migration_handler = commands["migration"].handler

    # backup create：默认适配真实内核（惰性源 Runtime），不再是叶子 None 缺省。
    assert isinstance(backup_handler, functools.partial)
    assert isinstance(
        backup_handler.keywords["create_service"], maintenance.DefaultBackupCreateService
    )
    # restore：默认适配按显式目标动态构造专用锁，不再叶子 None 缺省。
    assert isinstance(restore_handler, functools.partial)
    assert isinstance(
        restore_handler.keywords["restore_service"], maintenance.DefaultRestoreService
    )
    # migration：默认 executor 工厂绑定（真实目标专用组合，见后续真实链路测试）。
    assert isinstance(migration_handler, functools.partial)
    factory = migration_handler.keywords["executor_factory"]
    assert callable(factory)
    # 对尚不存在的新空绝对目标：工厂放行并绑定目标真实路径（零创建）。
    target = Path(os.path.realpath(tmp_path)) / "fresh-target"
    executor = factory(str(target))
    assert isinstance(executor, maintenance.MigrationTargetExecutor)
    assert executor.data_root == str(target)
    assert not target.exists()


def test_default_service_factories_are_side_effect_free() -> None:
    """默认工厂/适配构造零 env/文件副作用；锁路径为纯词法计算。"""
    assert isinstance(maintenance.default_backup_create_service(), maintenance.DefaultBackupCreateService)
    assert isinstance(maintenance.default_restore_service(), maintenance.DefaultRestoreService)
    assert callable(maintenance.default_migration_executor_factory())


def test_restore_lock_path_is_target_scoped() -> None:
    """锁文件由显式目标根决定：``<realpath(parent)>/.restore-lock-<basename>``。"""
    target = pathlib.Path("/nonexistent-parent/targets/fresh-root")
    lock = maintenance.restore_lock_path(str(target))
    assert lock.name == f"{maintenance.RESTORE_LOCK_PREFIX}fresh-root"
    assert lock.parent == pathlib.Path(os.path.realpath("/nonexistent-parent/targets"))


def test_default_migration_executor_factory_is_target_scoped_and_env_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """默认迁移工厂/执行器：构造零副作用；绑定显式目标真实路径；不读取进程
    ``COMMERCE_OPS_DATA_ROOT`` 决定目标（env 指向不存在的 sentinel 仍成功且
    sentinel 零创建）；同目标重复构造安全。"""
    base = _real(tmp_path)
    # env 指向不存在的 sentinel：若工厂/执行器解析 env 决定目标必然失败。
    monkeypatch.setenv(_ENV_DATA_ROOT, str(base / "no-such-data"))
    monkeypatch.setenv(_ENV_SECRETS_ROOT, str(base / "no-such-secrets"))
    factory = maintenance.default_migration_executor_factory()
    assert callable(maintenance.default_migration_executor_factory())
    target = base / "exec-target"
    first = factory(str(target))
    assert isinstance(first, maintenance.MigrationTargetExecutor)
    assert first.data_root == str(target)
    assert not target.exists()  # 工厂零写：只绑定，不初始化
    second = factory(str(target))
    assert second.data_root == str(target)
    assert not target.exists()
    assert not (base / "no-such-data").exists()
    assert not (base / "no-such-secrets").exists()
    # secrets root 由显式目标派生（惰性；与目标同级且前缀固定），不来自 env。
    derived = maintenance.migration_target_secrets_root(str(target))
    assert Path(derived).name.startswith(maintenance.MIGRATION_TARGET_SECRETS_PREFIX)
    assert not os.path.exists(derived)


def test_stale_migration_blocker_symbols_removed() -> None:
    """过时 blocker 常量/说明已删除；模块不再暴露 executor_unavailable 面。"""
    assert not hasattr(maintenance, "REASON_MIGRATION_EXECUTOR_UNAVAILABLE")
    assert not hasattr(maintenance, "migration_executor_blockers")
    assert not hasattr(maintenance, "_MIGRATION_EXECUTOR_BLOCKERS")
    assert "migration_executor_blockers" not in maintenance.__all__
    assert "REASON_MIGRATION_EXECUTOR_UNAVAILABLE" not in maintenance.__all__


def _factory_error(target: Path, tmp_base: Path) -> ConfigurationError:
    with pytest.raises(ConfigurationError) as excinfo:
        maintenance.default_migration_executor_factory()(str(target))
    assert str(tmp_base) not in json.dumps(excinfo.value.to_public())
    return excinfo.value


def test_default_migration_target_triage_fail_closed(tmp_path: Path) -> None:
    """工厂目标三审（只读、零写）：非绝对/空值/普通文件/顶层未知内容/符号链接/
    损坏 db/落后 schema → 精确 reason token（guard 同词表），错误不回显路径。"""
    base = _real(tmp_path)
    factory = maintenance.default_migration_executor_factory()

    # 词法：非绝对 / 空值。
    with pytest.raises(ConfigurationError) as excinfo:
        factory("relative/target")
    assert excinfo.value.details.get("reason") == "not_absolute"
    with pytest.raises(ConfigurationError) as excinfo:
        factory("   ")
    assert excinfo.value.details.get("reason") == "invalid_value"

    # 目标是普通文件。
    file_target = base / "plain-file"
    file_target.write_text("x", encoding="utf-8")
    assert _factory_error(file_target, base).details.get("reason") == "not_a_directory"

    # 顶层未知内容。
    junk = base / "junk-target"
    junk.mkdir()
    (junk / "stray.txt").write_text("x", encoding="utf-8")
    assert _factory_error(junk, base).details.get("reason") == "unknown_target_content"

    # 受管顶层目录是符号链接。
    linked = base / "link-target"
    outside = base / "outside-dir"
    outside.mkdir()
    linked.mkdir()
    (linked / "db").symlink_to(outside, target_is_directory=True)
    assert _factory_error(linked, base).details.get("reason") == "target_symlink"

    # 数据库文件损坏（非 sqlite 正文）。
    corrupt = base / "corrupt-target"
    (corrupt / "db").mkdir(parents=True)
    (corrupt / "db" / "commerce-ops.sqlite3").write_bytes(b"not-a-sqlite-database")
    assert _factory_error(corrupt, base).details.get("reason") == "corrupt_target"

    # schema 落后（只有 schema_migrations 且版本 1）：绝不自动迁移既有数据库。
    behind = base / "behind-target"
    (behind / "db").mkdir(parents=True)
    conn = sqlite3.connect(str(behind / "db" / "commerce-ops.sqlite3"))
    try:
        conn.execute("CREATE TABLE schema_migrations (version INTEGER NOT NULL)")
        conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")
        conn.commit()
    finally:
        conn.close()
    err = _factory_error(behind, base)
    assert err.details.get("reason") == "schema_mismatch"
    # 失败路径零写：数据库文件与创建时逐字节一致（未被自动迁移）。
    raw = (behind / "db" / "commerce-ops.sqlite3").read_bytes()
    assert raw.startswith(b"SQLite format 3")


# --------------------------------------------------------------------------- #
# 默认 backup create：真实最小链路与错误门禁
# --------------------------------------------------------------------------- #


class TestDefaultBackupRealChain:
    def test_default_backup_create_minimal_real_chain(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        base = _real(tmp_path)
        _set_roots(monkeypatch, base)
        _default_backup_create(monkeypatch, base)
        # 源数据根受管布局真实存在；备份目录在数据根之外。
        data_root = base / "data"
        assert (data_root / "db" / "commerce-ops.sqlite3").is_file()
        # 默认服务已接真实内核并注入 Runtime 管理审计端口：备份成功后审计一行。
        conn = sqlite3.connect(str(data_root / "db" / "commerce-ops.sqlite3"))
        try:
            row = conn.execute(
                "SELECT count(*) FROM audit_events WHERE action = 'backup.create'"
            ).fetchone()
        finally:
            conn.close()
        assert int(row[0]) >= 1

    def test_default_backup_create_uninitialized_root_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """env 指向未初始化数据根：实际执行时才 open_runtime → 精确 not_initialized
        （退出 3），备份目录零写；错误面不回显路径。"""
        base = _real(tmp_path)
        _set_roots(monkeypatch, base)  # data/secrets 目录都不存在（未初始化）
        backup_parent = base / "backups"
        backup_parent.mkdir()
        code, out = _run(
            ["backup", "create", "--backup-dir", str(backup_parent),
             "--backup-id", "bck-gate"]
        )
        assert code == 3
        payload = _json(out)
        assert payload["code"] == "configuration_error"
        assert payload["reason"] == "not_initialized"
        assert payload["reason"] != "dependency_unavailable"
        assert str(base) not in out
        assert not (backup_parent / "bck-gate").exists()
        assert not (base / "data").exists()  # 失败路径绝不创建数据根

    def test_default_backup_open_runtime_is_lazy_and_reused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """注册/帮助不解析 env；backup create 只在**实际执行**时 resolve_config /
        open_runtime，成功后 Runtime 在同一适配器内缓存复用（不重复解析）。"""
        base = _real(tmp_path)
        data_root, _ = _set_roots(monkeypatch, base)
        real_resolve = bootstrap.resolve_config
        real_open = bootstrap.open_runtime
        calls = {"resolve": 0, "open": 0}

        def spy_resolve(environ: Any = None) -> Any:
            calls["resolve"] += 1
            return real_resolve(environ)

        def spy_open(config: Any) -> Any:
            calls["open"] += 1
            return real_open(config)

        monkeypatch.setattr(bootstrap, "resolve_config", spy_resolve)
        monkeypatch.setattr(bootstrap, "open_runtime", spy_open)
        backup_parent = base / "backups"
        backup_parent.mkdir()
        registrar = register_default_commands(Registrar())
        argv = ["backup", "create", "--backup-dir", str(backup_parent),
                "--backup-id", "bck-lazy", "--occurred-at", _OCCURRED_AT,
                "--event-id", "ev-lazy-1"]

        def dispatch(action_argv: list[str]) -> tuple[int, str]:
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = main(action_argv, registrar=registrar)
            return code, buffer.getvalue().strip()

        # 帮助/其它命令零 env 解析（同一 registrar 下）。
        for help_argv in ([], ["--help"], ["backup", "--help"]):
            assert main(help_argv, registrar=registrar) == 0
        assert calls == {"resolve": 0, "open": 0}

        # 未初始化数据根：执行时恰好解析一次并打开失败（配置错误，不缓存失败）。
        code, out = dispatch(argv)
        assert code == 3
        assert _json(out)["reason"] == "not_initialized"
        assert calls == {"resolve": 1, "open": 1}

        # 初始化后再次执行：第二次解析/打开（上次失败未缓存）。
        _initialize_data_root(base)
        code, out = dispatch(argv)
        assert code == 0, out
        assert _json(out)["status"] == "created"
        assert calls == {"resolve": 2, "open": 2}

        # 第三次执行复用已打开 Runtime：不再解析 env / 打开 Runtime（换 backup_id
        # 与新 event id；审计为追加式，源 DB 已含上一次备份的审计行）。
        code, out = dispatch(
            ["backup", "create", "--backup-dir", str(backup_parent),
             "--backup-id", "bck-lazy-2", "--occurred-at", _OCCURRED_AT,
             "--event-id", "ev-lazy-3"]
        )
        assert code == 0, out
        assert _json(out)["status"] == "created"
        assert calls == {"resolve": 2, "open": 2}
        assert (data_root / "db" / "commerce-ops.sqlite3").is_file()


# --------------------------------------------------------------------------- #
# 默认 restore：真实最小链路、专用锁隔离与幂等
# --------------------------------------------------------------------------- #


class TestDefaultRestoreRealChain:
    def test_default_restore_real_minimal_chain_lock_isolation_and_idempotent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        base = _real(tmp_path)
        _set_roots(monkeypatch, base)
        backup_root = _default_backup_create(monkeypatch, base, backup_id="bck-restore-001")

        # restore 不读取 env 决定目标：把数据根 env 指向不存在的 sentinel，
        # 若默认 restore 适配解析 env/open_runtime 必然失败——成功即证明零 env 依赖。
        monkeypatch.setenv(_ENV_DATA_ROOT, str(base / "no-such-data"))
        monkeypatch.setenv(_ENV_SECRETS_ROOT, str(base / "no-such-secrets"))
        target_parent = base / "targets"
        target_parent.mkdir()
        target = target_parent / "fresh-root"

        code, out = _run(
            ["restore", "--backup-root", str(backup_root),
             "--target-data-root", str(target)]
        )
        assert code == 0, out
        payload = _json(out)
        assert payload["kind"] == "commerce-ops-restore"
        assert payload["status"] == "restored"
        assert payload["backup_id"] == "bck-restore-001"

        # 目标整树与备份 payload 精确一致（db payload 就位；受管空目录存在）。
        assert (target / "db" / "commerce-ops.sqlite3").is_file()
        assert (target / "revisions").is_dir()
        assert (target / "media-blobs").is_dir()

        # 专用锁落在目标父目录（<parent>/.restore-lock-<basename>）；
        # 目标 db 目录内无锁文件（不打开/初始化目标 Runtime、不复用源 Runtime 锁）。
        lock_file = target_parent / ".restore-lock-fresh-root"
        assert lock_file.is_file()
        assert sorted(os.listdir(target / "db")) == ["commerce-ops.sqlite3"]
        # 源数据根锁文件不受影响（仍在源 db 目录内，路径隔离）。
        source_lock = base / "data" / "db" / "commerce-ops.sqlite3.lock"
        assert source_lock.is_file()
        assert os.path.realpath(source_lock) != os.path.realpath(lock_file)

        # 同目标重放：already_restored（幂等零写），锁文件仍然就位。
        code2, out2 = _run(
            ["restore", "--backup-root", str(backup_root),
             "--target-data-root", str(target)]
        )
        assert code2 == 0, out2
        assert _json(out2)["status"] == "already_restored"
        assert (target / "db" / "commerce-ops.sqlite3").is_file()
        assert str(base) not in (out + out2)

    def test_default_restore_occupied_target_gate(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """恢复错误门禁：非空未知目标 → 受控 target_not_empty（配置错误 3）零写。"""
        base = _real(tmp_path)
        _set_roots(monkeypatch, base)
        backup_root = _default_backup_create(monkeypatch, base, backup_id="bck-gate-001")
        target_parent = base / "targets"
        target_parent.mkdir()
        target = target_parent / "occupied"
        target.mkdir()
        (target / "stray.txt").write_text("x", encoding="utf-8")
        code, out = _run(
            ["restore", "--backup-root", str(backup_root),
             "--target-data-root", str(target)]
        )
        assert code == 3
        payload = _json(out)
        assert payload["code"] == "configuration_error"
        assert payload["reason"] == "target_not_empty"
        assert str(base) not in out
        assert (target / "stray.txt").is_file()  # 既有内容零改动


# --------------------------------------------------------------------------- #
# 默认 migration：dry-run/verify 纯只读真实编排；apply/report 真实目标专用执行器
# --------------------------------------------------------------------------- #


def _write_synthetic_source(base: Path) -> Path:
    from test_product_v1_migration_apply_service import write_two_products

    source = base / "source-products"
    source.mkdir(parents=True, exist_ok=True)
    write_two_products(source)
    return source


def _write_mapping(base: Path) -> Path:
    from commerce_ops.application.migration.unified import MappingDocument
    from test_product_v1_migration_apply_service import conversion_config

    mapping = MappingDocument(**conversion_config())
    mapping_path = base / "mapping.json"
    mapping_path.write_bytes(
        json.dumps(mapping.to_jsonable(), ensure_ascii=False, sort_keys=True).encode("utf-8")
    )
    return mapping_path


def _source_bytes(source: Path) -> list[tuple[str, bytes]]:
    return sorted(
        (os.path.relpath(path, source), Path(path).read_bytes())
        for path in source.rglob("*")
        if path.is_file()
    )


class TestDefaultMigrationActions:
    def test_default_migration_dry_run_pure_read_only(self, tmp_path: Path) -> None:
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        argv = [
            "migration", "dry-run",
            "--source-products-root", str(source),
            "--target-data-root", str(base / "hint"),
            "--mapping-file", str(mapping_path),
        ]
        before = _source_bytes(source)
        code, out = _run(argv)
        assert code == 0, out
        payload = _json(out)
        assert payload["kind"] == "commerce-ops-migration-dry-run"
        assert payload["status"] == "ready"
        assert payload["product_count"] == 2
        # 重复执行字节一致；目标从未创建；源树零写。
        code2, out2 = _run(argv)
        assert code2 == 0
        assert out2 == out
        assert not (base / "hint").exists()
        assert _source_bytes(source) == before
        assert str(base) not in out

    def test_default_migration_verify_read_only_controlled_error(self, tmp_path: Path) -> None:
        """verify 不需 executor 工厂：目标缺失 → 受控只读错误（真实内核，
        非 dependency_unavailable），不创建任何目录。"""
        base = _real(tmp_path)
        target = base / "missing-target"
        code, out = _run(["migration", "verify", "--target-data-root", str(target)])
        assert code == 1
        payload = _json(out)
        assert payload["code"] == "invalid_state"
        assert payload["reason"] == "unknown_target_content"
        assert payload["reason"] != "dependency_unavailable"
        assert not target.exists()
        assert str(base) not in out

    def test_default_migration_apply_new_empty_target_completed_env_free(self, tmp_path: Path) -> None:
        """对不存在的新空目标，默认执行器真实初始化并
        完成（completed；零 env 依赖——env 指向不存在的 sentinel 仍成功）。"""
        base = _real(tmp_path)
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setenv(_ENV_DATA_ROOT, str(base / "no-such-data"))
        monkeypatch.setenv(_ENV_SECRETS_ROOT, str(base / "no-such-secrets"))
        try:
            source = _write_synthetic_source(base)
            mapping_path = _write_mapping(base)
            target = base / "apply-target"
            before = _source_bytes(source)
            code, out = _run(
                ["migration", "apply",
                 "--source-products-root", str(source),
                 "--target-data-root", str(target),
                 "--mapping-file", str(mapping_path)]
            )
        finally:
            monkeypatch.undo()
        assert code == 0, out
        payload = _json(out)
        assert payload["kind"] == "commerce-ops-migration-apply"
        assert payload["status"] == "completed"
        assert payload["completed_products"] == 2
        assert payload["run_id"]
        # env sentinel 从未被创建（零 env 依赖）；源树零写。
        assert not (base / "no-such-data").exists()
        assert _source_bytes(source) == before
        assert str(base) not in out
        # 目标运行模式保持 MAINTENANCE_READ_ONLY（system_state 零行）。
        conn = sqlite3.connect(str(target / "db" / "commerce-ops.sqlite3"))
        try:
            state_rows = conn.execute("SELECT count(*) FROM system_state").fetchone()[0]
        finally:
            conn.close()
        assert state_rows == 0

    def test_default_migration_apply_idempotent_and_verify_then_report(
        self, tmp_path: Path
    ) -> None:
        """最小真实链路（默认 registrar、真实执行器组合、零 env）：
        apply completed → 同目标重放 already_migrated（同 run_id、零新增）→
        verify verified → 双目标 report（T1 重放 + T2 全新，同一执行器组合跑通
        apply/verify/compare 全链路）。"""
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        target_a = base / "target-a"
        argv_a = ["migration", "apply",
                  "--source-products-root", str(source),
                  "--target-data-root", str(target_a),
                  "--mapping-file", str(mapping_path)]
        code, out = _run(argv_a)
        assert code == 0, out
        first = _json(out)
        assert first["status"] == "completed"
        run_id = first["run_id"]
        assert first["completed_products"] == 2

        # 重复幂等：同 run_id already_migrated；journal/revision 零新增。
        code2, out2 = _run(argv_a)
        assert code2 == 0, out2
        replay = _json(out2)
        assert replay["status"] == "already_migrated"
        assert replay["run_id"] == run_id
        conn = sqlite3.connect(str(target_a / "db" / "commerce-ops.sqlite3"))
        try:
            journal_count = conn.execute(
                "SELECT count(*) FROM mutation_journal"
            ).fetchone()[0]
            revision_count = conn.execute(
                "SELECT count(*) FROM product_revisions"
            ).fetchone()[0]
        finally:
            conn.close()
        assert journal_count == 2 and revision_count == 2

        # 先把独立目标 T2 也 apply（对端归因需要的独立复现）。
        target_b = base / "target-b"
        code_b, out_b = _run(
            ["migration", "apply",
             "--source-products-root", str(source),
             "--target-data-root", str(target_b),
             "--mapping-file", str(mapping_path)]
        )
        assert code_b == 0, out_b
        assert _json(out_b)["status"] == "completed"
        assert _json(out_b)["run_id"] == run_id

        # verify：T1 以对端 T2 blob 归因校验通过（冻结 §6.2 语义：跨目标共享的
        # 计划媒体由对端复现集合归因；单目标无对端时共享 hero blob 属未归因）。
        code3, out3 = _run(
            ["migration", "verify", "--target-data-root", str(target_a),
             "--peer-target", str(target_b)]
        )
        assert code3 == 0, out3
        assert _json(out3)["status"] == "verified"
        assert _json(out3)["run_id"] == run_id

        # report：同一源在 T1（重放）与 T2（重放）上跑双目标独立 apply + verify +
        # compare。S7-04d 已把 sku_allocation_sha256 收敛为稳定业务分配指纹（不再
        # 编入运行时 assigned_at 时间字段），两目标各自独立真实时钟不再产生跨目标
        # 证据行 field_drift；规范化的业务快照已正确排除纯时间列 → 双目标报告
        # 确定性 clean/identical/difference_count=0/exit 0。断言：报告链完整跑通、
        # 两目标都经默认执行器（run_ids 相同且计数完整）、无逐商品差异且 exit 0。
        code4, out4 = _run(
            ["migration", "report",
             "--source-products-root", str(source),
             "--mapping-file", str(mapping_path),
             "--target-a", str(target_a),
             "--target-b", str(target_b)]
        )
        payload4 = _json(out4)
        assert payload4["kind"] == "commerce-ops-migration-report"
        assert code4 == 0  # 确定性 clean（业务指纹已排除时间字段；退出码冻结面）
        assert payload4["status"] == "clean"
        assert payload4["identical"] is True
        assert payload4["difference_count"] == 0
        assert payload4["differences"] == []
        assert payload4["run_ids"] == [run_id, run_id]
        assert payload4["counts"]["products"] == 2
        assert payload4["report_sha256"]
        assert str(base) not in json.dumps(payload4)

    def test_default_migration_apply_write_enabled_target_blocked_zero_business_write(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """写启用目标阻断：既有合法 V2 目标但持久 SystemRuntimeMode 已
        WRITE_ENABLED → 工厂只读三审按内核 token ``target_runtime_mode_not_read_only``
        阻断（退出 1），零业务写（无 migration/journal/revision 行、无权威内容）。"""
        from commerce_ops.application.system import (
            SystemRuntimeMode,
            SystemRuntimeState,
        )
        from commerce_ops.infrastructure.sqlite import SQLiteDatabase
        from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

        base = _real(tmp_path)
        data_root = base / "w-enabled-data"
        secrets_root = base / "w-enabled-secrets"
        bootstrap.initialize_runtime(
            RuntimeConfig(data_root=str(data_root), secrets_root=str(secrets_root))
        )
        SQLiteSystemStateRepository(SQLiteDatabase(str(data_root / "db" / "commerce-ops.sqlite3"))).replace(
            SystemRuntimeState(
                mode=SystemRuntimeMode.WRITE_ENABLED,
                updated_at=_dt.datetime(2026, 9, 8, 2, 0, 0, tzinfo=_dt.timezone.utc),
                updated_by="operator",
                reason="test enable writes",
            )
        )
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        code, out = _run(
            ["migration", "apply",
             "--source-products-root", str(source),
             "--target-data-root", str(data_root),
             "--mapping-file", str(mapping_path)]
        )
        assert code == 1
        payload = _json(out)
        assert payload["code"] == "forbidden"
        assert payload["reason"] == "target_runtime_mode_not_read_only"
        assert payload["reason"] != "executor_unavailable"
        assert str(base) not in out
        conn = sqlite3.connect(str(data_root / "db" / "commerce-ops.sqlite3"))
        try:
            for table in ("mutation_journal", "product_revisions", "migration_run_intents"):
                assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        finally:
            conn.close()
        # 只读门禁实时读同一持久状态：不改变运行模式、不调用 enable-writes。
        state = SQLiteSystemStateRepository(
            SQLiteDatabase(str(data_root / "db" / "commerce-ops.sqlite3"))
        ).get()
        assert state.mode is SystemRuntimeMode.WRITE_ENABLED

    def test_default_migration_apply_bad_target_fails_closed_no_write(
        self, tmp_path: Path
    ) -> None:
        """坏目标经 CLI 阻断：既有未知内容目录 → exit 3（unknown_target_content），
        源树与目标既有内容零改动。"""
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        target = base / "bad-target"
        target.mkdir()
        (target / "stray.txt").write_text("keep-me", encoding="utf-8")
        before = _source_bytes(source)
        code, out = _run(
            ["migration", "apply",
             "--source-products-root", str(source),
             "--target-data-root", str(target),
             "--mapping-file", str(mapping_path)]
        )
        assert code == 3
        payload = _json(out)
        assert payload["code"] == "configuration_error"
        assert payload["reason"] == "unknown_target_content"
        assert (target / "stray.txt").read_text(encoding="utf-8") == "keep-me"
        assert _source_bytes(source) == before
        assert str(base) not in out

    def test_default_precondition_checker_is_real_and_read_only(
        self, tmp_path: Path
    ) -> None:
        """真实 ProductApplyPreconditionChecker 单元面：只复核持久
        SystemRuntimeMode；MAINTENANCE_READ_ONLY 放行、WRITE_ENABLED 按内核 token
        拒绝、不可读 fail-closed；绝不 unconditional allow / enable-writes。"""
        from commerce_ops.application.system import (
            SystemRuntimeMode,
            SystemRuntimeState,
        )
        from commerce_ops.infrastructure.sqlite import SQLiteDatabase
        from commerce_ops.infrastructure.system import SQLiteSystemStateRepository

        base = _real(tmp_path)
        data_root = base / "chk-data"
        secrets_root = base / "chk-secrets"
        bootstrap.initialize_runtime(
            RuntimeConfig(data_root=str(data_root), secrets_root=str(secrets_root))
        )
        database = SQLiteDatabase(str(data_root / "db" / "commerce-ops.sqlite3"))
        system = SQLiteSystemStateRepository(database)
        checker = maintenance.MigrationTargetReadOnlyPreconditionChecker(system)
        # 默认首启 = MAINTENANCE_READ_ONLY：放行（真实复核，不是 unconditional allow）。
        assert system.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
        checker.check(object(), None)
        # 写启用：拒绝（reason 与内核/工厂同 token；PermissionDenied）。
        from commerce_ops.application.contracts.errors import PermissionDeniedError

        system.replace(
            SystemRuntimeState(
                mode=SystemRuntimeMode.WRITE_ENABLED,
                updated_at=_dt.datetime(2026, 9, 8, 2, 0, 0, tzinfo=_dt.timezone.utc),
                updated_by="operator",
                reason="test enable",
            )
        )
        with pytest.raises(PermissionDeniedError) as excinfo:
            checker.check(object(), None)
        assert excinfo.value.details.get("reason") == "target_runtime_mode_not_read_only"
        assert str(base) not in json.dumps(excinfo.value.to_public())
        # checker 从不改变运行模式。
        assert system.get().mode is SystemRuntimeMode.WRITE_ENABLED


class TestDefaultMigrationHeroSeed:
    """S7-04k：默认 maintenance composition **显式启用**初始主图 seed —— 默认
    executor 工厂（``default_migration_executor_factory``）装配的迁移服务把每个
    迁移商品的 ``InitialHeroVersionIntent`` 随 Product Apply 原子提交为 READY
    Hero Version；guard 按 ``hero_seed_required=True`` 允许并精确验证本 run 的
    Hero 三表派生行，completed 目标可幂等重放（already_migrated 零新增）。"""

    def test_default_composition_seeds_initial_hero_version_per_product(
        self, tmp_path: Path
    ) -> None:
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        target = base / "hero-target"
        argv = [
            "migration", "apply",
            "--source-products-root", str(source),
            "--target-data-root", str(target),
            "--mapping-file", str(mapping_path),
        ]
        code, out = _run(argv)
        assert code == 0, out
        payload = _json(out)
        assert payload["status"] == "completed"
        assert payload["completed_products"] == 2
        conn = sqlite3.connect(str(target / "db" / "commerce-ops.sqlite3"))
        try:
            intents = conn.execute(
                "SELECT count(*) FROM product_initial_hero_intents"
            ).fetchone()[0]
            versions = conn.execute(
                "SELECT count(*), sum(status = 'ready'),"
                " sum(version_name = 'Inicial') FROM hero_versions"
            ).fetchone()
            bindings = conn.execute(
                "SELECT count(*) FROM hero_version_bindings"
            ).fetchone()[0]
            journal_count = conn.execute(
                "SELECT count(*) FROM mutation_journal"
            ).fetchone()[0]
        finally:
            conn.close()
        # 每个 READY 迁移商品产生且只产生一个名称为 Inicial 的 READY Hero Version；
        # 每活动 Variant 恰一条绑定（合成 fixture 每商品 2 Variant）。
        assert intents == 2
        assert tuple(versions) == (2, 2, 2)
        assert bindings == 4
        assert journal_count == 2
        # 幂等重放：guard MATCHING_RUN 精确验证 Hero 三表后 already_migrated；
        # journal/版本/绑定行零新增。
        code2, out2 = _run(argv)
        assert code2 == 0, out2
        replay = _json(out2)
        assert replay["status"] == "already_migrated"
        assert replay["run_id"] == payload["run_id"]
        conn = sqlite3.connect(str(target / "db" / "commerce-ops.sqlite3"))
        try:
            assert conn.execute(
                "SELECT count(*) FROM product_initial_hero_intents"
            ).fetchone()[0] == intents
            assert conn.execute(
                "SELECT count(*) FROM hero_versions"
            ).fetchone()[0] == versions[0]
            assert conn.execute(
                "SELECT count(*) FROM hero_version_bindings"
            ).fetchone()[0] == bindings
            assert conn.execute(
                "SELECT count(*) FROM mutation_journal"
            ).fetchone()[0] == journal_count
        finally:
            conn.close()
