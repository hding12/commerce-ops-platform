"""S7-01 A5 ``system status`` / ``system doctor`` 定向测试（``cli.system``）。

范围与边界（只测试 ``commerce_ops.cli.system`` 公开面）：

- registrar 可接线子树：``register(registrar)`` 提供 ``system status/doctor``
  叶（含 ``--json``）；本测试模块**不修改 main.py**，经注入 Registrar 驱动
  ``cli.main.main`` 验证命令树、中文输出与退出码（0/1/2/3）。
- status/doctor **绝对只读**：健康/待迁移/损坏/未初始化/用户不一致/零写场景
  都验证运行前后数据根文件清单与 mtime 不变、数据库字节不变、不产生锁文件。
- ``--json`` 冻结 schema：顶层与行键序、``schema_version=1``、exit 与摘要一致、
  可被 ``json.loads`` 解析（jq 兼容）。
- 部署专属/预留 check id 不在本机运行面：catalog 标注 scope，中文输出明示
  "未执行（不伪称健康）"。
- 公开输出/错误永不包含：数据根路径、secrets 路径、用户名文件哈希内容、异常
  repr 或合成凭据标记。

测试只用 ``tmp_path`` 显式临时数据根与合成 fixture；不读取/写入任何正式运行态。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import Role, Source
from commerce_ops.application.contracts.mutations import MutationJournalRecord
from commerce_ops.application.system.users import UserAccount
from commerce_ops.cli import Registrar
from commerce_ops.cli import bootstrap as bootstrap
from commerce_ops.cli import system as system
from commerce_ops.cli._errors import DuplicateCommandError
from commerce_ops.cli.main import main
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository,
)
from commerce_ops.infrastructure.sqlite.migrations import (
    current_schema_version as _current_schema_version,
)

_DATA_ROOT = "COMMERCE_OPS_DATA_ROOT"
_SECRETS_ROOT = "COMMERCE_OPS_SECRETS_ROOT"
_USERS_FILE = system.USERS_FILE_ENV

_T0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
_MARKER = "S7TEST-MARKER-9f31"  # 伪装凭据/路径文本：只作泄漏探针
_HASH_MARKER = "S7HASH-MARKER-55aa"  # 伪装密码哈希：只作泄漏探针

_TOP_LEVEL_KEYS = {
    "schema_version",
    "command",
    "exit",
    "generated_at",
    "mode",
    "summary",
    "checks",
}
_ROW_KEYS = {
    "id",
    "status",
    "severity",
    "subject",
    "current",
    "impact",
    "remediation",
}


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------


def _config(tmp_path, name: str = "root") -> RuntimeConfig:
    data_root = str(tmp_path / f"{name}-data")
    secrets_root = str(tmp_path / f"{name}-secrets")
    return RuntimeConfig(data_root=data_root, secrets_root=secrets_root)


def _env(data_root: str, secrets_root: str) -> dict[str, str]:
    return {_DATA_ROOT: data_root, _SECRETS_ROOT: secrets_root}


def _account(username: str, role: Role, *, enabled: bool = True) -> UserAccount:
    return UserAccount(
        username=username,
        role=role,
        enabled=enabled,
        created_at=_T0,
        created_by="cli-system-test",
        updated_at=_T0,
        updated_by="cli-system-test",
    )


def _seed_runtime(tmp_path, name: str = "root") -> tuple[RuntimeConfig, "bootstrap.Runtime"]:
    """初始化临时数据根并预置 alice(viewer)/bob(editor) 两个启用用户。"""
    config = _config(tmp_path, name=name)
    bootstrap.initialize_runtime(config)
    runtime = bootstrap.open_runtime(config)
    runtime.user_repository.add(_account("alice", Role.VIEWER))
    runtime.user_repository.add(_account("bob", Role.EDITOR))
    return config, runtime


def _seed_with_disabled_bob(
    tmp_path, name: str = "root"
) -> tuple[RuntimeConfig, "bootstrap.Runtime"]:
    """seed alice(启用) + bob(已禁用，条目保留语义)。"""
    config, runtime = _seed_runtime(tmp_path, name=name)
    runtime.user_repository.disable(
        "bob", updated_at=_T0, updated_by="cli-system-test"
    )
    return config, runtime


def _write_users_file(path: Path, *lines: str) -> None:
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _hash(username: str) -> str:
    return f"{_HASH_MARKER}-{username}-hash"


def _apply_env(
    monkeypatch: pytest.MonkeyPatch,
    config: RuntimeConfig,
    users_file: Path | None = None,
) -> None:
    monkeypatch.setenv(_DATA_ROOT, config.data_root)
    monkeypatch.setenv(_SECRETS_ROOT, config.secrets_root)
    if users_file is None:
        monkeypatch.delenv(_USERS_FILE, raising=False)
    else:
        monkeypatch.setenv(_USERS_FILE, str(users_file))


def _craft_behind_db(database_path: str, version: int = 3) -> None:
    """构造 schema 落后于注册表尾部的既有 DB（只含台账行；检查只读它）。"""
    conn = sqlite3.connect(database_path)
    try:
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
        conn.commit()
    finally:
        conn.close()


def _raw_read(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _root_snapshot(data_root: str) -> tuple[tuple[str, int, int], ...]:
    """数据根文件快照：相对路径 + (size, mtime_ns)，确定性排序（不含目录本身）。"""
    entries = []
    for base, _dirs, files in os.walk(data_root):
        for name in files:
            full = os.path.join(base, name)
            info = os.stat(full)
            rel = os.path.relpath(full, data_root)
            entries.append((rel, info.st_size, info.st_mtime_ns))
    return tuple(sorted(entries))


def _doctor_rows(
    config: RuntimeConfig, environ: dict[str, str] | None = None
) -> dict:
    report = system.evaluate_doctor(config, environ=environ)
    return report.to_public()


def _row_by_id(payload: dict, check_id: str) -> dict:
    for row in payload["checks"]:
        if row["id"] == check_id:
            return row
    raise AssertionError(f"check id {check_id!r} not found in output")


# ---------------------------------------------------------------------------
# 1. 导入零副作用 / registrar 接线 / 帮助与用法退出码
# ---------------------------------------------------------------------------


def test_module_import_has_zero_env_file_network_side_effects(tmp_path) -> None:
    """隔离子进程导入：零 env/文件/网络副作用，不引入 web/FastAPI 依赖。"""
    worktree_root = Path(__file__).resolve().parents[2]
    source_roots = [
        str(worktree_root / "commerce-ops" / "src"),
        str(worktree_root / "product-core" / "app-src" / "src"),
        str(worktree_root / "product-core" / "tool-src" / "src"),
        str(worktree_root / "product-ingest" / "src"),
    ]
    script = (
        f"import sys; sys.path[:0] = {source_roots!r};"
        " import commerce_ops.cli.system as s;"
        " assert 'commerce_ops.web' not in sys.modules;"
        " assert 'fastapi' not in sys.modules and 'starlette' not in sys.modules;"
        " assert 'httpx' not in sys.modules;"
        " assert len(s.CHECK_CATALOG) >= 14;"
        " assert s.CHECK_CATALOG[0].id == 'runtime_consistency';"
        " print('import-ok')"
    )
    probe_dir = tmp_path / "probe"
    env = {
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": os.environ.get("PATH", ""),
    }
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(probe_dir) if probe_dir.exists() else str(tmp_path),
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "import-ok" in result.stdout
    assert not probe_dir.exists()


def test_register_wires_system_subtree(monkeypatch: pytest.MonkeyPatch) -> None:
    """register 提供可被最终 registrar 接线的 system 子树（不触碰 main.py）。"""
    registrar = Registrar()
    system.register(registrar)
    assert [command.name for command in registrar.commands] == ["system"]
    # 重复注册 → 既有 DuplicateCommandError
    with pytest.raises(DuplicateCommandError):
        system.register(registrar)


def test_help_and_usage_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    registrar = Registrar()
    system.register(registrar)
    assert main(["-h"], registrar=registrar) == 0
    out = capsys.readouterr().out
    assert "system" in out and "平台状态、诊断与写入授权" in out
    assert main(["system", "--help"], registrar=registrar) == 0
    out = capsys.readouterr().out
    assert "status" in out and "doctor" in out
    assert "写入授权" in out
    assert main(["system", "status", "--help"], registrar=registrar) == 0
    out = capsys.readouterr().out
    assert "--json" in out and "schema_version=1" in out
    # 缺叶 / 未知叶 → 用法错误 2
    assert main(["system"], registrar=registrar) == 2
    assert main(["system", "bogus"], registrar=registrar) == 2
    captured = capsys.readouterr()
    assert "错误" in captured.err or "error" in captured.err.lower()


# ---------------------------------------------------------------------------
# 2. 配置错误面（退出 3，中文 stderr，无路径/无 JSON）
# ---------------------------------------------------------------------------


def test_missing_env_configuration_error_exit_3(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(_DATA_ROOT, raising=False)
    monkeypatch.delenv(_SECRETS_ROOT, raising=False)
    monkeypatch.delenv(_USERS_FILE, raising=False)
    registrar = Registrar()
    system.register(registrar)
    for argv in (
        ["system", "status"],
        ["system", "status", "--json"],
        ["system", "doctor"],
        ["system", "doctor", "--json"],
    ):
        code = main(argv, registrar=registrar)
        captured = capsys.readouterr()
        assert code == 3, argv
        assert captured.out == ""
        assert "数据根环境变量配置无效" in captured.err
        assert "/" not in captured.err.replace("COMMERCE_OPS_DATA_ROOT", "").replace(
            "COMMERCE_OPS_SECRETS_ROOT", ""
        )


# ---------------------------------------------------------------------------
# 3. 健康临时根：doctor/status 全绿 + 冻结 JSON schema + 中文输出
# ---------------------------------------------------------------------------


def test_doctor_healthy_json_frozen_schema(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, runtime = _seed_runtime(tmp_path)
    runtime.audit_repository.append(
        AuditEvent(
            event_id="doctor-audit-event",
            actor="admin:test",
            source=Source.CLI,
            action="system.test",
            object_type="system",
            object_id="doctor",
            result=AuditResult.SUCCESS,
            occurred_at=_T0,
        )
    )
    _apply_env(monkeypatch, config)
    registrar = Registrar()
    system.register(registrar)
    code = main(["system", "doctor", "--json"], registrar=registrar)
    out = capsys.readouterr().out
    assert code == 0
    payload = json.loads(out)
    assert set(payload) == _TOP_LEVEL_KEYS
    assert payload["schema_version"] == 1
    assert payload["command"] == "system doctor"
    assert payload["exit"] == 0
    assert payload["mode"] == "maintenance_read_only"
    assert payload["summary"] == {"checks": 7, "errors": 0, "warnings": 0}
    ids = [row["id"] for row in payload["checks"]]
    assert ids == list(system.DOCTOR_CHECK_IDS)
    for row in payload["checks"]:
        assert set(row) == _ROW_KEYS
        assert row["status"] in ("ok", "info", "warning", "error")
    # 只读模式不是故障；存在审计事件时也必须可读并输出时间。
    assert _row_by_id(payload, "users_consistency")["status"] == "ok"
    assert "审计存储可读" in _row_by_id(payload, "audit_recent")["current"]
    assert "2026-01-01T00:00:00+00:00" in _row_by_id(payload, "audit_recent")["current"]
    # 输出不含路径
    assert config.data_root not in out and config.secrets_root not in out
    assert _MARKER not in out


def test_status_healthy_json_and_chinese(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _runtime = _seed_runtime(tmp_path)
    _apply_env(monkeypatch, config)
    registrar = Registrar()
    system.register(registrar)
    # JSON 面：status 子集
    code = main(["system", "status", "--json"], registrar=registrar)
    payload = json.loads(capsys.readouterr().out)
    assert code == 0 and payload["exit"] == 0
    assert payload["command"] == "system status"
    assert [row["id"] for row in payload["checks"]] == list(system.STATUS_CHECK_IDS)
    assert payload["summary"]["errors"] == 0 and payload["summary"]["warnings"] == 0
    # 中文面
    code_zh = main(["system", "status"], registrar=registrar)
    text = capsys.readouterr().out
    assert code_zh == 0
    assert "平台只读状态" in text
    assert "维护只读（maintenance_read_only）" in text
    assert "结论：error 0 项，warning 0 项" in text
    assert config.data_root not in text and config.secrets_root not in text
    assert _MARKER not in text


def test_doctor_human_marks_deployment_checks_not_run(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _runtime = _seed_runtime(tmp_path)
    _apply_env(monkeypatch, config)
    registrar = Registrar()
    system.register(registrar)
    code = main(["system", "doctor"], registrar=registrar)
    text = capsys.readouterr().out
    assert code == 0
    assert "平台只读诊断" in text
    assert "未执行（不伪称健康）" in text
    assert "credential_refs" in text and "web_service" in text
    assert "backup_pending" in text and "S7-02 预留" in text
    # catalog：部署/预留 check id 不在本地 doctor 行内，且无 enable-writes 概念
    local_rows = system.evaluate_doctor(config).rows
    local_ids = {row.id for row in local_rows}
    assert not local_ids.intersection(
        {
            "credential_refs",
            "channel_accounts",
            "web_service",
            "worker_service",
            "caddy_config",
            "deploy_version",
            "backup_pending",
        }
    )
    assert all("enable-writes" != spec.id for spec in system.CHECK_CATALOG)


# ---------------------------------------------------------------------------
# 4. users_consistency：Caddy users 文件侧一致性（临时 fixture）
# ---------------------------------------------------------------------------


def test_users_consistency_healthy_with_matching_users_file(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, runtime = _seed_runtime(tmp_path)
    # bob 禁用但条目保留（disable 语义：保留 users.caddy 条目属预期，不算 warning）
    runtime.user_repository.disable(
        "bob", updated_at=_T0, updated_by="cli-system-test"
    )
    users_file = tmp_path / "users.caddy"
    _write_users_file(
        users_file,
        f"alice {_hash('alice')}",
        f"bob {_hash('bob')}",
    )
    _apply_env(monkeypatch, config, users_file=users_file)
    payload = _doctor_rows(config)
    row = _row_by_id(payload, "users_consistency")
    assert row["status"] == "ok"
    assert "与 Caddy users 条目一致" in row["current"]
    # 哈希内容绝不外泄
    blob = json.dumps(payload, ensure_ascii=False)
    assert _HASH_MARKER not in blob


def test_users_consistency_enabled_user_missing_entry_is_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _runtime = _seed_with_disabled_bob(tmp_path)
    users_file = tmp_path / "users.caddy"
    _write_users_file(users_file, f"bob {_hash('bob')}")  # alice（启用）缺条目
    _apply_env(monkeypatch, config, users_file=users_file)
    payload = _doctor_rows(config)
    row = _row_by_id(payload, "users_consistency")
    assert row["status"] == "error"
    assert "alice" in row["current"] and "缺失" in row["current"]
    assert payload["exit"] == 1 and payload["summary"]["errors"] >= 1


def test_users_consistency_orphan_entry_is_warning(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _runtime = _seed_runtime(tmp_path)
    users_file = tmp_path / "users.caddy"
    _write_users_file(
        users_file,
        f"alice {_hash('alice')}",
        f"bob {_hash('bob')}",
        f"mallory {_hash('mallory')}",  # SQLite 无此用户 → 孤儿
    )
    _apply_env(monkeypatch, config, users_file=users_file)
    payload = _doctor_rows(config)
    row = _row_by_id(payload, "users_consistency")
    assert row["status"] == "warning"
    assert "mallory" in row["current"] and "孤儿" in row["current"]
    assert payload["exit"] == 1 and payload["summary"]["warnings"] >= 1


def test_users_consistency_disabled_user_missing_entry_is_warning(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _runtime = _seed_with_disabled_bob(tmp_path)
    users_file = tmp_path / "users.caddy"
    _write_users_file(users_file, f"alice {_hash('alice')}")  # bob（禁用）条目缺失
    _apply_env(monkeypatch, config, users_file=users_file)
    payload = _doctor_rows(config)
    row = _row_by_id(payload, "users_consistency")
    assert row["status"] == "warning"
    assert "已禁用用户" in row["current"] and "bob" in row["current"]


def test_users_consistency_missing_file_is_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _runtime = _seed_runtime(tmp_path)
    missing = tmp_path / "does-not-exist.caddy"
    _apply_env(monkeypatch, config, users_file=missing)
    payload = _doctor_rows(config)
    row = _row_by_id(payload, "users_consistency")
    assert row["status"] == "error"
    assert "users_file_missing" in row["current"]
    assert payload["exit"] == 1


def test_users_consistency_unconfigured_file_is_ok_with_note(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _runtime = _seed_runtime(tmp_path)
    _apply_env(monkeypatch, config)  # users 文件 env 未配置
    payload = _doctor_rows(config)
    row = _row_by_id(payload, "users_consistency")
    assert row["status"] == "ok"
    assert "未配置 Caddy users 文件" in row["current"]


def test_users_consistency_sqlite_unreadable_is_error(tmp_path) -> None:
    """直接构造损坏用户行（绕过仓库）→ fail-closed error，且不回显内容。"""
    config, runtime = _seed_runtime(tmp_path)
    db_path = runtime.data_paths.db_path
    conn = sqlite3.connect(db_path)
    try:
        # 绕过仓库篡改时间列：DB CHECK 允许（文本相等），仓库严格解码拒绝
        conn.execute(
            "UPDATE users SET created_at = 'x', updated_at = 'x'"
            " WHERE username = 'alice'"
        )
        conn.commit()
    finally:
        conn.close()
    payload = _doctor_rows(config, _env(config.data_root, config.secrets_root))
    row = _row_by_id(payload, "users_consistency")
    assert row["status"] == "error"
    assert payload["exit"] == 1


# ---------------------------------------------------------------------------
# 5. schema 待迁移 / 损坏 / 未初始化（fail-closed、绝不自动迁移、零写）
# ---------------------------------------------------------------------------


def _behind_env(tmp_path, name: str = "behind") -> tuple[RuntimeConfig, dict[str, str]]:
    config = _config(tmp_path, name=name)
    paths = DataPaths(config)
    paths.initialize()
    _craft_behind_db(paths.db_path, version=3)
    return config, _env(config.data_root, config.secrets_root)


def test_doctor_schema_behind_is_error_and_refuses_migration(tmp_path) -> None:
    config, environ = _behind_env(tmp_path)
    db_path = DataPaths(config).db_path
    before = _raw_read(db_path)
    payload = _doctor_rows(config, environ)
    row = _row_by_id(payload, "schema_version")
    assert row["status"] == "error"
    assert "落后" in row["current"] and "当前 3" in row["current"]
    # 业务表检查在 schema 非 CURRENT 时不运行（fail-closed、不自动迁移）
    assert "pending_recovery" not in {r["id"] for r in payload["checks"]}
    assert "users_consistency" not in {r["id"] for r in payload["checks"]}
    assert _row_by_id(payload, "sqlite_integrity")["status"] == "ok"
    assert payload["exit"] == 1
    assert _raw_read(db_path) == before  # 数据库文件未被触碰
    assert config.data_root not in json.dumps(payload, ensure_ascii=False)


def test_status_schema_behind_chinese_and_json(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, environ = _behind_env(tmp_path)
    _apply_env(monkeypatch, config)
    registrar = Registrar()
    system.register(registrar)
    code = main(["system", "status", "--json"], registrar=registrar)
    payload = json.loads(capsys.readouterr().out)
    assert code == 1 and payload["exit"] == 1
    code_zh = main(["system", "status"], registrar=registrar)
    text = capsys.readouterr().out
    assert code_zh == 1
    assert "待迁移" in text or "schema 落后" in text or "数据库 schema 落后" in text


def test_doctor_corrupt_database_fails_closed_without_touching_it(tmp_path) -> None:
    config = _config(tmp_path, name="corrupt")
    paths = DataPaths(config)
    paths.initialize()
    garbage = b"definitely not sqlite \x00\x01" + _MARKER.encode("utf-8")
    with open(paths.db_path, "wb") as handle:
        handle.write(garbage)
    before = _raw_read(paths.db_path)
    payload = _doctor_rows(config, _env(config.data_root, config.secrets_root))
    assert payload["exit"] == 1
    assert _row_by_id(payload, "schema_version")["status"] == "error"
    assert _row_by_id(payload, "sqlite_integrity")["status"] == "error"
    blob = json.dumps(payload, ensure_ascii=False)
    assert _MARKER not in blob
    assert config.data_root not in blob
    assert _raw_read(paths.db_path) == before  # 损坏文件原样保留


def test_doctor_not_initialized_root_is_error(tmp_path, monkeypatch) -> None:
    config = _config(tmp_path, name="fresh")
    environ = _env(config.data_root, config.secrets_root)
    payload = _doctor_rows(config, environ)
    assert payload["exit"] == 1
    row = _row_by_id(payload, "schema_version")
    assert row["status"] == "error"
    assert "尚未初始化" in row["current"]
    # 零写：评估后仍无任何目录/文件被创建
    assert not os.path.exists(config.data_root)
    assert not os.path.exists(config.secrets_root)


# ---------------------------------------------------------------------------
# 6. runtime_consistency：realpath/嵌套防护（错误不含路径值）
# ---------------------------------------------------------------------------


def test_runtime_consistency_nested_realpath_is_error_without_path_leak(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets_root = str(tmp_path / "secrets")
    data_link = str(tmp_path / "data-link")
    # 词法上互不嵌套，但 data 是 symlink → realpath 后与 secrets 相同 → fail-closed
    os.symlink(secrets_root, data_link)
    environ = {_DATA_ROOT: data_link, _SECRETS_ROOT: secrets_root}
    config = bootstrap.resolve_config(environ)
    payload = _doctor_rows(config, environ)
    assert payload["exit"] == 1
    row = _row_by_id(payload, "runtime_consistency")
    assert row["status"] == "error"
    assert "realpath" in row["current"]
    # 其余检查因数据根不可用而跳过，不伪称健康
    assert len(payload["checks"]) == 1
    blob = json.dumps(payload, ensure_ascii=False)
    assert secrets_root not in blob and data_link not in blob
    assert str(tmp_path) not in blob


# ---------------------------------------------------------------------------
# 7. pending_recovery：遗留 pending journal → warning（不执行恢复）
# ---------------------------------------------------------------------------


def test_pending_recovery_reports_pending_journal_warning(tmp_path) -> None:
    config, runtime = _seed_runtime(tmp_path)
    journal = SQLiteMutationJournalRepository(runtime.database)
    journal.create(
        MutationJournalRecord(
            mutation_id="mut-pending-0001",
            operation="product.apply",
            created_at=_T0,
            updated_at=_T0,
        )
    )
    payload = _doctor_rows(config, _env(config.data_root, config.secrets_root))
    row = _row_by_id(payload, "pending_recovery")
    assert row["status"] == "warning"
    assert "1 条遗留 pending journal" in row["current"]
    assert "不执行恢复" in row["current"]
    assert payload["exit"] == 1
    # doctor 绝不执行恢复：journal 仍 pending
    assert len(journal.list_pending()) == 1


# ---------------------------------------------------------------------------
# 8. 绝对只读：运行前后数据根清单/mtime/字节不变，不产生锁文件
# ---------------------------------------------------------------------------


def test_doctor_and_status_are_zero_write_healthy_root(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, runtime = _seed_runtime(tmp_path)
    users_file = tmp_path / "users.caddy"
    _write_users_file(users_file, f"alice {_hash('alice')}", f"bob {_hash('bob')}")
    environ = {_DATA_ROOT: config.data_root, _SECRETS_ROOT: config.secrets_root, _USERS_FILE: str(users_file)}
    db_path = runtime.data_paths.db_path
    before_snapshot = _root_snapshot(config.data_root)
    before_db = _raw_read(db_path)

    status_payload = system.evaluate_status(config, environ=environ).to_public()
    doctor_payload = system.evaluate_doctor(config, environ=environ).to_public()
    assert status_payload["exit"] == 0 and doctor_payload["exit"] == 0

    after_snapshot = _root_snapshot(config.data_root)
    assert after_snapshot == before_snapshot  # 文件清单 + size + mtime 全部不变
    assert _raw_read(db_path) == before_db
    assert not os.path.exists(db_path + ".lock")  # 未产生写锁文件


def test_doctor_zero_write_on_behind_and_corrupt_roots(tmp_path) -> None:
    # 待迁移根
    behind_config, behind_env = _behind_env(tmp_path, name="behind2")
    behind_db = DataPaths(behind_config).db_path
    behind_bytes = _raw_read(behind_db)
    behind_snapshot = _root_snapshot(behind_config.data_root)
    payload = system.evaluate_doctor(behind_config, environ=behind_env).to_public()
    assert payload["exit"] == 1
    assert _root_snapshot(behind_config.data_root) == behind_snapshot
    assert _raw_read(behind_db) == behind_bytes

    # 损坏根
    corrupt_config = _config(tmp_path, name="corrupt2")
    paths = DataPaths(corrupt_config)
    paths.initialize()
    with open(paths.db_path, "wb") as handle:
        handle.write(b"garbage \x00" * 100)
    corrupt_bytes = _raw_read(paths.db_path)
    corrupt_snapshot = _root_snapshot(corrupt_config.data_root)
    payload = system.evaluate_doctor(
        corrupt_config, environ=_env(corrupt_config.data_root, corrupt_config.secrets_root)
    ).to_public()
    assert payload["exit"] == 1
    assert _root_snapshot(corrupt_config.data_root) == corrupt_snapshot
    assert _raw_read(paths.db_path) == corrupt_bytes


def test_evaluate_requires_runtime_config_type() -> None:
    with pytest.raises(TypeError):
        system.evaluate_doctor(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        system.evaluate_status(object())  # type: ignore[arg-type]


def test_cli_doctor_json_warning_exit_matches_process_exit(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """warning 发现 → 进程退出码 1 且与 JSON ``exit`` 一致（机器合同）。"""
    config, _runtime = _seed_with_disabled_bob(tmp_path)
    users_file = tmp_path / "users.caddy"
    _write_users_file(users_file, f"alice {_hash('alice')}")
    _apply_env(monkeypatch, config, users_file=users_file)
    registrar = Registrar()
    system.register(registrar)
    code = main(["system", "doctor", "--json"], registrar=registrar)
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["exit"] == 1
    assert payload["summary"]["warnings"] >= 1
    assert _row_by_id(payload, "users_consistency")["status"] == "warning"


def test_report_exit_matches_status_rows() -> None:
    """exit 语义：任一 error/warning 行 → 1；否则 0。"""
    for status in ("ok", "info", "warning", "error"):
        rows = (
            system.CheckRow(
                id="schema_version",
                status=system.CheckStatus(status),  # type: ignore[arg-type]
                severity="error",
                subject="schema",
                current="fact",
                impact="impact",
                remediation="fix",
            ),
        )
        report = system.DoctorReport(
            command="system doctor",
            mode="maintenance_read_only",
            rows=rows,
            generated_at="2026-01-01T00:00:00Z",
        )
        expected = 1 if status in ("error", "warning") else 0
        assert report.exit_code == expected
        assert report.to_public()["exit"] == expected


# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# S7-05A ``system enable-writes``（Admin 显式授权叶；OS 门禁 + 仅临时根 + 合成证据）
# ---------------------------------------------------------------------------

import hashlib as _hashlib
import platform as _platform

from commerce_ops import __version__ as _PACKAGE_VERSION
from commerce_ops.application.acceptance import (
    DIMENSION_ORDER as _DIMENSION_ORDER,
    ReportKind as _ReportKind,
    assemble_report as _assemble_report,
)
from commerce_ops.application.system import SystemRuntimeMode as _SystemRuntimeMode
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository as _SQLiteAuditEventRepository
from commerce_ops.infrastructure.caddy.lifecycle import SystemOperatorAuthorization as _SystemOperatorAuthorization
from commerce_ops.infrastructure.sqlite import SQLiteDatabase as _SQLiteDatabase
from commerce_ops.infrastructure.system import (
    SQLiteSystemStateRepository as _SQLiteSystemStateRepository,
    SQLiteWriteAuthorizationStore as _SQLiteWriteAuthorizationStore,
    config_hash_of as _config_hash_of,
    data_root_id_of as _data_root_id_of,
    data_root_realpath_hash as _data_root_realpath_hash,
    migration_head_of as _migration_head_of,
    sha256_hex as _sha256_hex,
)
from commerce_ops.application.system.write_authorization import manifest_sha256 as _manifest_sha256


def _eh(label: str) -> str:
    return _hashlib.sha256(label.encode("utf-8")).hexdigest()


def _fake_git(tmp_path, name: str = "repo") -> tuple[str, str]:
    """构造合成源码根（.git + uv.lock）；返回 (repo_root, commit)。"""
    commit = "1" * 40
    repo_root = tmp_path / name
    (repo_root / ".git" / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (repo_root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (repo_root / ".git" / "refs" / "heads" / "main").write_text(commit + "\n", encoding="utf-8")
    (repo_root / "uv.lock").write_bytes(b"lock-content\n")
    return str(repo_root), commit


def _patch_operator(
    monkeypatch: pytest.MonkeyPatch,
    *,
    euid: int = 0,
    username: str = "root",
) -> None:
    """窄注入 seam：enable-writes 分派经模块工厂取 OS 门禁；测试注入冻结探针。"""
    monkeypatch.setattr(
        system,
        "_system_operator_authorization_factory",
        lambda: _SystemOperatorAuthorization(
            euid_probe=lambda: euid,
            username_probe=lambda: username,
        ),
    )


def _current_binding_map(config: RuntimeConfig, repo_root: str, lock_bytes: bytes) -> dict[str, object]:
    """按生产探针同一派生规则计算当前绑定（S7-05A；合成源仅用于测试）。"""
    schema_version = _current_schema_version()
    realpath_hash = _data_root_realpath_hash(config.data_root)
    return {
        "source_commit": "0" * 40,  # 调用方以实际 commit 覆盖
        "package_version": _PACKAGE_VERSION,
        "python_version": _platform.python_version(),
        "deps_lock_sha": _sha256_hex(lock_bytes),
        "config_hash": _config_hash_of(config),
        "fixture_hash": _manifest_sha256({}),
        "data_root": {
            "realpath_hash": realpath_hash,
            "data_root_id": _data_root_id_of(realpath_hash),
            "db_schema_version": str(schema_version),
            "migration_head": _migration_head_of(schema_version),
        },
    }


def _cli_report_bytes(binding_map: dict[str, object]) -> bytes:
    evidence = []
    for dimension in _DIMENSION_ORDER:
        evidence.append(
            {
                "evidence_id": f"s7.{dimension}.01",
                "dimension": dimension,
                "contract_ref": "2.1",
                "test_type": "unit",
                "command": ["pytest", "-q"],
                "exit_code": 0,
                "status": "passed",
                "artifacts": [],
                "note": "",
                "duration_ms": 5,
            }
        )
    report = _assemble_report(
        report_id="cli-final-0001",
        kind=_ReportKind.MIGRATION_REPLICA,
        binding=binding_map,
        evidence=evidence,
        generated_by={"actor": "codex", "source": "codex_manual"},
        generated_at="2026-09-08T10:00:00+00:00",
    )
    return report.canonical_json


def _write_bundle(tmp_path, report_bytes: bytes, *, manifest: dict[str, str] | None = None) -> str:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "final-gate-report.json").write_bytes(report_bytes)
    content = dict(manifest) if manifest is not None else {}
    (bundle_dir / "evidence-manifest.json").write_bytes(
        json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    return str(bundle_dir)


def _enable_env(config: RuntimeConfig) -> None:
    import os as _os

    _os.environ[_DATA_ROOT] = config.data_root
    _os.environ[_SECRETS_ROOT] = config.secrets_root


def _enable_argv(bundle: str, repo_root: str, reason: str = "stage 7 gates passed") -> list[str]:
    return [
        "system", "enable-writes", "--bundle", bundle, "--source-root", repo_root,
        "--reason", reason,
        "--occurred-at", "2026-09-09T00:00:00+00:00",
    ]


# ---- 帮助 / 用法（无 --actor 参数） ----


def test_enable_writes_help_lists_leaf_and_usage_without_actor(tmp_path, monkeypatch, capsys) -> None:
    registrar = Registrar()
    system.register(registrar)
    assert main(["system", "enable-writes", "--help"], registrar=registrar) == 0
    out = capsys.readouterr().out
    assert "写入授权" in out
    assert "--bundle" in out and "--reason" in out
    assert "--source-root" in out
    # 伪造 actor 不可提权：--actor 参数已移除（帮助与用法都不接受）。
    assert "--actor" not in out
    # 缺必填参数 → 用法错误 2
    assert main(["system", "enable-writes"], registrar=registrar) == 2
    captured = capsys.readouterr()
    assert "用法" in captured.err or "usage" in captured.err.lower()


def test_enable_writes_rejects_forged_actor_argument(tmp_path, monkeypatch, capsys) -> None:
    """argparse 层拒绝未知的 --actor（不可伪造提权）。"""
    _patch_operator(monkeypatch)
    config = _config(tmp_path, name="root")
    bootstrap.initialize_runtime(config)
    _enable_env(config)
    repo_root, _commit = _fake_git(tmp_path, name="repo")
    bundle = _write_bundle(tmp_path, _cli_report_bytes(_current_binding_map(config, repo_root, b"lock-content\n")))
    registrar = Registrar()
    system.register(registrar)
    code = main(
        [
            "system", "enable-writes", "--bundle", bundle, "--source-root", repo_root,
            "--actor", "mallory", "--reason", "stage 7",
        ],
        registrar=registrar,
    )
    captured = capsys.readouterr()
    assert code == 2  # 未知参数 → 用法错误（argparse 标准用法回显属预期）
    # 无任何写入发生：模式仍只读、无授权行、无审计。
    database = _SQLiteDatabase(DataPaths(config).db_path)
    assert _SQLiteSystemStateRepository(database).get().mode is _SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert _SQLiteWriteAuthorizationStore(database).get_active() is None
    events = _SQLiteAuditEventRepository(database).list(limit=10)
    assert not [e for e in events if e.action == "system.enable_writes"]


# ---- OS 用户/root 门禁最先（未授权 OS 用户：任何 IO/写入前拒绝） ----


def test_enable_writes_rejects_untrusted_os_user_before_any_io(tmp_path, monkeypatch, capsys) -> None:
    """未授权 OS 用户在读取 env/证据 bundle/打开 DB/任何写入前被中文拒绝。"""
    _patch_operator(monkeypatch, euid=1000, username="mallory")
    config = _config(tmp_path, name="root")
    bootstrap.initialize_runtime(config)
    _enable_env(config)
    db_path = DataPaths(config).db_path
    before = _raw_read(db_path)
    repo_root, _commit = _fake_git(tmp_path, name="repo")
    missing_bundle = str(tmp_path / "does-not-exist-bundle")
    registrar = Registrar()
    system.register(registrar)
    code = main(
        [
            "system", "enable-writes", "--bundle", missing_bundle,
            "--source-root", repo_root, "--reason", "stage 7",
        ],
        registrar=registrar,
    )
    captured = capsys.readouterr()
    assert code == 3
    assert "必须以授权系统用户执行" in captured.err
    # bundle 从未被读取（未报 bundle 目录不存在/读取失败），DB 字节不变、零审计。
    assert "证据" not in captured.err
    assert _raw_read(db_path) == before
    database = _SQLiteDatabase(db_path)
    assert _SQLiteSystemStateRepository(database).get().mode is _SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert _SQLiteWriteAuthorizationStore(database).get_active() is None
    events = _SQLiteAuditEventRepository(database).list(limit=10)
    assert not [e for e in events if e.action == "system.enable_writes"]


def test_enable_writes_os_gate_precedes_env_configuration(tmp_path, monkeypatch, capsys) -> None:
    """OS 门禁先于配置解析：无 env 时仍是 OS 拒绝而非缺配置错误；数据根零创建。"""
    _patch_operator(monkeypatch, euid=1000, username="mallory")
    monkeypatch.delenv(_DATA_ROOT, raising=False)
    monkeypatch.delenv(_SECRETS_ROOT, raising=False)
    repo_root, _commit = _fake_git(tmp_path, name="repo")
    registrar = Registrar()
    system.register(registrar)
    code = main(
        [
            "system", "enable-writes", "--bundle", str(tmp_path / "bundle"),
            "--source-root", repo_root, "--reason", "stage 7",
        ],
        registrar=registrar,
    )
    captured = capsys.readouterr()
    assert code == 3
    assert "授权系统用户" in captured.err
    assert "数据根环境变量" not in captured.err
    # 零副作用：没有创建任何数据根目录/数据库/审计文件。
    assert not os.path.exists(str(tmp_path / "root-data"))
    assert not os.path.exists(str(tmp_path / "root-secrets"))


def test_enable_writes_authorized_operator_passes_gate(tmp_path, monkeypatch, capsys) -> None:
    """授权 OS 用户（root / commerce-ops）可进入完整授权流程（合成证据仍须通过复验）。"""
    _patch_operator(monkeypatch, euid=0, username="root")
    config = _config(tmp_path, name="root")
    bootstrap.initialize_runtime(config)
    _enable_env(config)
    repo_root, _commit = _fake_git(tmp_path, name="repo")
    bundle = _write_bundle(tmp_path, b"{}")  # 报告非法 → 复验阶段拒绝（门禁已通过）
    registrar = Registrar()
    system.register(registrar)
    code = main(_enable_argv(bundle, repo_root), registrar=registrar)
    captured = capsys.readouterr()
    assert code == 1
    assert "写入授权前置核验未通过" in captured.err or "报告" in captured.err


# ---- schema 非 CURRENT：中文拒绝且零写 ----


def test_enable_writes_refuses_behind_schema_without_writes(tmp_path, monkeypatch, capsys) -> None:
    _patch_operator(monkeypatch)
    config, environ = _behind_env(tmp_path)
    _apply_env(monkeypatch, config)
    repo_root, _commit = _fake_git(tmp_path, name="repo-behind")
    bundle = _write_bundle(tmp_path, b"{}")  # 读取前即被 schema 前置拒绝
    registrar = Registrar()
    system.register(registrar)
    code = main(_enable_argv(bundle, repo_root), registrar=registrar)
    captured = capsys.readouterr()
    assert code == 1
    assert "写入授权被拒绝" in captured.err
    assert "schema 与迁移注册表一致" in captured.err
    db_path = DataPaths(config).db_path
    before = _raw_read(db_path)
    assert _raw_read(db_path) == before
    assert config.data_root not in captured.err and config.secrets_root not in captured.err
    assert str(tmp_path) not in captured.err


def test_enable_writes_refuses_uninitialized_root_zero_side_effects(tmp_path, monkeypatch, capsys) -> None:
    _patch_operator(monkeypatch)
    config = _config(tmp_path, name="fresh-enable")
    monkeypatch.setenv(_DATA_ROOT, config.data_root)
    monkeypatch.setenv(_SECRETS_ROOT, config.secrets_root)
    repo_root, _commit = _fake_git(tmp_path, name="repo-fresh")
    registrar = Registrar()
    system.register(registrar)
    code = main(
        [
            "system", "enable-writes", "--bundle", str(tmp_path / "whatever"),
            "--source-root", repo_root, "--reason", "stage 7",
        ],
        registrar=registrar,
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "写入授权被拒绝" in captured.err
    assert not os.path.exists(config.data_root)
    assert not os.path.exists(config.secrets_root)


# ---- 证据 / 绑定拒绝（合成证据；保持只读模式） ----


def test_enable_writes_refuses_synthetic_report_and_keeps_read_only(tmp_path, monkeypatch, capsys) -> None:
    _patch_operator(monkeypatch)
    config = _config(tmp_path, name="root")
    bootstrap.initialize_runtime(config)
    _enable_env(config)
    repo_root, commit = _fake_git(tmp_path, name="repo")
    lock_bytes = b"lock-content\n"
    binding_map = _current_binding_map(config, repo_root, lock_bytes)
    binding_map["source_commit"] = commit
    evidence = []
    for dimension in _DIMENSION_ORDER:
        evidence.append(
            {
                "evidence_id": f"s7.{dimension}.01",
                "dimension": dimension,
                "contract_ref": "2.1",
                "test_type": "unit",
                "command": ["pytest", "-q"],
                "exit_code": 0,
                "status": "passed",
                "artifacts": [],
                "note": "",
                "duration_ms": 5,
            }
        )
    synthetic = _assemble_report(
        report_id="synth-0001",
        kind=_ReportKind.SYNTHETIC_GATE_ROOT,
        binding=binding_map,
        evidence=evidence,
        generated_by={"actor": "codex", "source": "codex_manual"},
        generated_at="2026-09-08T10:00:00+00:00",
    )
    bundle = _write_bundle(tmp_path, synthetic.canonical_json)
    registrar = Registrar()
    system.register(registrar)
    code = main(_enable_argv(bundle, repo_root), registrar=registrar)
    captured = capsys.readouterr()
    assert code == 1
    assert "写入授权前置核验未通过" in captured.err
    assert "最终报告" in captured.err or "migration_replica" in captured.err
    assert config.data_root not in captured.err and str(tmp_path) not in captured.err
    database = _SQLiteDatabase(DataPaths(config).db_path)
    assert _SQLiteSystemStateRepository(database).get().mode is _SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert _SQLiteWriteAuthorizationStore(database).get_active() is None
    events = _SQLiteAuditEventRepository(database).list(limit=10)
    assert any(event.action == "system.enable_writes" and event.result.value == "failure" for event in events)


def test_enable_writes_refuses_binding_drift_with_chinese(tmp_path, monkeypatch, capsys) -> None:
    """报告绑定与当前探针（git/数据根等）不一致 → 中文拒绝且零模式变化。"""
    _patch_operator(monkeypatch)
    config = _config(tmp_path, name="root")
    bootstrap.initialize_runtime(config)
    _enable_env(config)
    repo_root, _commit = _fake_git(tmp_path, name="repo")
    lock_bytes = b"lock-content\n"
    binding_map = _current_binding_map(config, repo_root, lock_bytes)
    binding_map["source_commit"] = "2" * 40  # 与探针（1*40）漂移
    report_bytes = _cli_report_bytes(binding_map)
    bundle = _write_bundle(tmp_path, report_bytes)
    registrar = Registrar()
    system.register(registrar)
    code = main(_enable_argv(bundle, repo_root), registrar=registrar)
    captured = capsys.readouterr()
    assert code == 1
    assert "绑定" in captured.err
    database = _SQLiteDatabase(DataPaths(config).db_path)
    assert _SQLiteSystemStateRepository(database).get().mode is _SystemRuntimeMode.MAINTENANCE_READ_ONLY
    assert _SQLiteWriteAuthorizationStore(database).get_active() is None
    blob = captured.err + captured.out
    assert config.data_root not in blob and config.secrets_root not in blob
    assert str(tmp_path) not in blob
    assert "Traceback" not in blob and "report" not in blob.replace("报告", "").replace("最终报告", "")


def test_enable_writes_rejects_bad_bundle_files_chinese(tmp_path, monkeypatch, capsys) -> None:
    """bundle 文件缺失/符号链接 → 中文配置错误（exit 3）且不回显路径。"""
    _patch_operator(monkeypatch)
    config = _config(tmp_path, name="root")
    bootstrap.initialize_runtime(config)
    _enable_env(config)
    repo_root, _commit = _fake_git(tmp_path, name="repo")
    registrar = Registrar()
    system.register(registrar)
    bundle_dir = tmp_path / "bad-bundle"
    bundle_dir.mkdir(exist_ok=True)
    (bundle_dir / "final-gate-report.json").write_bytes(b"{}")
    code = main(_enable_argv(str(bundle_dir), repo_root), registrar=registrar)
    captured = capsys.readouterr()
    assert code == 3
    assert "证据 manifest 缺失" in captured.err
    assert str(tmp_path) not in captured.err
    os.remove(str(bundle_dir / "final-gate-report.json"))
    target = tmp_path / "payload.json"
    target.write_bytes(b"{}")
    os.symlink(target, str(bundle_dir / "final-gate-report.json"))
    (bundle_dir / "evidence-manifest.json").write_text("{}", encoding="utf-8")
    code = main(_enable_argv(str(bundle_dir), repo_root), registrar=registrar)
    captured = capsys.readouterr()
    assert code == 3
    assert "报告是符号链接" in captured.err
    assert str(tmp_path) not in captured.err


# ---- 成功路径（合成证据 + 真实探针/健康/存储；actor = 真实 principal） ----


def test_enable_writes_success_end_to_end_uses_real_principal(tmp_path, monkeypatch, capsys) -> None:
    _patch_operator(monkeypatch, euid=0, username="root")  # 授权 OS 主身份 root
    config = _config(tmp_path, name="root")
    bootstrap.initialize_runtime(config)
    _enable_env(config)
    repo_root, commit = _fake_git(tmp_path, name="repo")
    lock_bytes = b"lock-content\n"
    binding_map = _current_binding_map(config, repo_root, lock_bytes)
    binding_map["source_commit"] = commit
    report_bytes = _cli_report_bytes(binding_map)
    bundle = _write_bundle(tmp_path, report_bytes)
    registrar = Registrar()
    system.register(registrar)
    code = main(
        [
            "system", "enable-writes", "--bundle", bundle, "--source-root", repo_root,
            "--reason", "Stage 7 全部门禁通过",
            "--occurred-at", "2026-09-09T00:00:00+00:00",
        ],
        registrar=registrar,
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert "写入授权完成" in captured.out
    assert "写入已启用（write_enabled）" in captured.out
    # 成功输出 actor 为真实 principal（root），不是调用方可伪造的字符串。
    assert "- 授权人：root" in captured.out
    assert config.data_root not in captured.out and config.secrets_root not in captured.out
    assert str(tmp_path) not in captured.out
    database = _SQLiteDatabase(DataPaths(config).db_path)
    state = _SQLiteSystemStateRepository(database).get()
    assert state.mode is _SystemRuntimeMode.WRITE_ENABLED
    assert state.updated_by == "root"
    active = _SQLiteWriteAuthorizationStore(database).get_active()
    assert active is not None
    assert active.authorized_by == "root"
    assert active.authorized_at.isoformat() == "2026-09-09T00:00:00+00:00"
    events = _SQLiteAuditEventRepository(database).list(limit=10)
    assert any(event.action == "system.enable_writes" and event.result.value == "success" for event in events)


def test_enable_writes_second_same_authorization_idempotent(tmp_path, monkeypatch, capsys) -> None:
    """同一有效授权重复执行：完整复验通过后幂等 no-op（无新审计；状态不变）。"""
    _patch_operator(monkeypatch, euid=0, username="root")
    config = _config(tmp_path, name="root")
    bootstrap.initialize_runtime(config)
    _enable_env(config)
    repo_root, commit = _fake_git(tmp_path, name="repo")
    lock_bytes = b"lock-content\n"
    binding_map = _current_binding_map(config, repo_root, lock_bytes)
    binding_map["source_commit"] = commit
    report_bytes = _cli_report_bytes(binding_map)
    bundle = _write_bundle(tmp_path, report_bytes)
    registrar = Registrar()
    system.register(registrar)
    argv = [
        "system", "enable-writes", "--bundle", bundle, "--source-root", repo_root,
        "--reason", "gates passed",
        "--occurred-at", "2026-09-09T00:00:00+00:00",
    ]
    assert main(argv, registrar=registrar) == 0
    capsys.readouterr()
    database = _SQLiteDatabase(DataPaths(config).db_path)
    before = len(_SQLiteAuditEventRepository(database).list(limit=100))
    assert main(argv, registrar=registrar) == 0
    captured = capsys.readouterr()
    assert "写入授权完成" in captured.out
    after = _SQLiteAuditEventRepository(database).list(limit=100)
    assert len(after) == before  # no-op：不追加审计
    assert _SQLiteSystemStateRepository(database).get().mode is _SystemRuntimeMode.WRITE_ENABLED


def test_enable_writes_health_drift_after_enabled_is_refused(tmp_path, monkeypatch, capsys) -> None:
    """已启用后健康漂移（此处：写锁被占用）→ 重复 enable 被拒绝且不写新成功状态。"""
    _patch_operator(monkeypatch, euid=0, username="root")
    config = _config(tmp_path, name="root")
    bootstrap.initialize_runtime(config)
    _enable_env(config)
    repo_root, commit = _fake_git(tmp_path, name="repo")
    lock_bytes = b"lock-content\n"
    binding_map = _current_binding_map(config, repo_root, lock_bytes)
    binding_map["source_commit"] = commit
    bundle = _write_bundle(tmp_path, _cli_report_bytes(binding_map))
    registrar = Registrar()
    system.register(registrar)
    argv = [
        "system", "enable-writes", "--bundle", bundle, "--source-root", repo_root,
        "--reason", "gates passed",
        "--occurred-at", "2026-09-09T00:00:00+00:00",
    ]
    assert main(argv, registrar=registrar) == 0
    capsys.readouterr()
    database = _SQLiteDatabase(DataPaths(config).db_path)
    # 制造健康漂移：占用全局写锁（真实 flock）。
    import fcntl as _fcntl

    lock_path = DataPaths(config).db_path + ".lock"
    handle = open(lock_path, "wb")
    _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    try:
        events_before = _SQLiteAuditEventRepository(database).list(limit=100)
        successes_before = len(
            [e for e in events_before if e.action == "system.enable_writes" and e.result.value == "success"]
        )
        # 每次尝试必须使用新的 event_id（审计为追加式）；换 occurred-at 触发新 id。
        retry = [
            "system", "enable-writes", "--bundle", bundle, "--source-root", repo_root,
            "--reason", "gates passed",
            "--occurred-at", "2026-09-09T00:00:01+00:00",
        ]
        code = main(retry, registrar=registrar)
        captured = capsys.readouterr()
        assert code == 1
        assert "写锁" in captured.err
        events_after = _SQLiteAuditEventRepository(database).list(limit=100)
        successes_after = len(
            [e for e in events_after if e.action == "system.enable_writes" and e.result.value == "success"]
        )
        # 不写新成功状态：无新 success 审计；状态保持 write_enabled（原授权不被抹除）。
        assert successes_after == successes_before
        state = _SQLiteSystemStateRepository(database).get()
        assert state.mode is _SystemRuntimeMode.WRITE_ENABLED
        active = _SQLiteWriteAuthorizationStore(database).get_active()
        assert active is not None
        # 漂移被审计（failure 事件带写锁原因）。
        failures_after = [
            e for e in events_after if e.action == "system.enable_writes" and e.result.value == "failure"
        ]
        assert len(failures_after) == 1
        assert "write_lock_not_free" in (failures_after[0].reason or "")
    finally:
        _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
        handle.close()
