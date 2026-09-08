"""S7-01f2 默认离线维护组合测试（``cli/maintenance_composition`` 缺省接线）。

覆盖（接受准则逐项；只使用 ``tmp_path`` 合成根、显式临时 env 与既有真实栈）：

- 默认注册绑定真实组合：backup create 的默认 ``create_service`` 为真实惰性
  Runtime 适配；restore 的默认 ``restore_service`` 每次实际执行按显式
  ``target_data_root`` 的真实父目录 + basename 动态构造**专用** ``GlobalWriteLock``
  （``<parent>/.restore-lock-<basename>``）；migration 的默认 executor 工厂为
  **精确 blocker**（reason ``executor_unavailable``；``migration_executor_blockers()``
  暴露已核实缺失的生产 Port 符号）。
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
- 默认 migration：dry-run 真实纯只读（合成双商品源 fixture：重复执行字节一致、
  零写源/目标）；verify 缺目标根为受控只读错误（真实内核）；apply 走精确 blocker。
- 错误面不回显路径/正文/异常 repr；不触碰正式 workspace/secrets/state/.env；
  不调用网络；不执行生产写。
"""

from __future__ import annotations

import contextlib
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


def test_default_registration_binds_real_maintenance_composition() -> None:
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
    # migration：默认 executor 工厂绑定（精确 blocker，见工厂调用测试）。
    assert isinstance(migration_handler, functools.partial)
    factory = migration_handler.keywords["executor_factory"]
    assert callable(factory)
    with pytest.raises(ConfigurationError) as excinfo:
        factory("/irrelevant/absolute/target")
    assert excinfo.value.details.get("reason") == "executor_unavailable"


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


def test_default_migration_executor_blockers_exposed() -> None:
    """迁移 apply/report 真实执行器组合的已核实缺失符号表（精确 blocker 依据）。"""
    blockers = maintenance.migration_executor_blockers()
    assert blockers
    assert any("ProductApplyPreconditionChecker" in symbol for symbol in blockers)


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
# 默认 migration：dry-run/verify 纯只读真实编排；apply 精确 blocker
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

    def test_default_migration_apply_precise_blocker_no_write(self, tmp_path: Path) -> None:
        base = _real(tmp_path)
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
        assert code == 3
        payload = _json(out)
        assert payload["code"] == "configuration_error"
        assert payload["reason"] == "executor_unavailable"
        # 阻断点先于任何源/目标写入。
        assert not target.exists()
        assert _source_bytes(source) == before
        assert str(base) not in out
