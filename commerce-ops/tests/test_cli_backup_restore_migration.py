"""S7-02e 离线维护 CLI 叶测试（``cli/backup`` + ``cli/restore`` + ``cli/migration``）。

覆盖（接受准则逐项；只使用 ``tmp_path`` 合成根与注入 fake/真实既有栈）：

- 接线面：三个叶模块的 ``configure`` 可注册进统一 Registrar，经 ``main`` 分派
  返回冻结退出码；stdout 只有单行 canonical JSON；受控错误同样单行错误 JSON，
  绝不泄漏路径/正文/traceback。
- backup：create 成功 / 幂等 ``idempotent_noop`` / 冲突 / 依赖未接线 /
  occurred_at 非法与 naive / 相对路径拒绝；verify 成功与损坏拒绝（monkeypatch
  ``verify_backup`` 边界）。
- restore：restored / already_restored / 参数转发（显式 secrets_root 与缺省
  evidence_dir）／受控失败映射。
- migration：真实 dry-run（映射文件 round-trip）确定性字节一致与 blocked；
  映射文件各种拒绝（缺失/符号链接/重复键/未知顶层键/schema 版本/相对路径）；
  apply 依赖未接线与注入 fake executor 成功/幂等；report 非 clean（注入 pair
  结果）退出 1；以及**真实栈**端到端：apply completed→already_migrated（同
  run_id 零新增语义经 CLI 面）、verify verified、双目标 report clean。
- 不接触正式 workspace/secrets/state/.env；不读取正式数据；不执行生产写。

真实栈与合成旧商品 fixture 复用同目录既有测试模块
（``test_product_v1_migration_apply_service``），与 ``test_unified_migration``
同模式；全部基座先解析 realpath（macOS /tmp 为系统符号链接）。
"""

from __future__ import annotations

import functools
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidStateError,
)
from commerce_ops.cli import Command, Registrar
from commerce_ops.cli.main import main

import commerce_ops.cli.backup as backup_cli
import commerce_ops.cli.migration as migration_cli
import commerce_ops.cli.restore as restore_cli

# 真实栈与合成旧商品 fixture（与 ``test_unified_migration`` 同模式）。
from test_product_v1_migration_apply_service import Stack, _make_stack

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_CONFIGURATION = 3

_HEX64 = "a" * 64


def _real(tmp_path: Path) -> Path:
    return Path(os.path.realpath(tmp_path))


# ---------------------------------------------------------------------------
# 注册助手（registrar 接线面 = Command + partial(deps)）
# ---------------------------------------------------------------------------


def _backup_registrar(*, create_service: Any = None) -> Registrar:
    registrar = Registrar()
    registrar.register(
        Command(
            name=backup_cli.NAME,
            help=backup_cli.HELP,
            handler=functools.partial(backup_cli.dispatch, create_service=create_service),
            configure=backup_cli.configure,
        )
    )
    return registrar


def _restore_registrar(*, restore_service: Any = None) -> Registrar:
    registrar = Registrar()
    registrar.register(
        Command(
            name=restore_cli.NAME,
            help=restore_cli.HELP,
            handler=functools.partial(restore_cli.dispatch, restore_service=restore_service),
            configure=restore_cli.configure,
        )
    )
    return registrar


def _migration_registrar(*, executor_factory: Any = None) -> Registrar:
    registrar = Registrar()
    registrar.register(
        Command(
            name=migration_cli.NAME,
            help=migration_cli.HELP,
            handler=functools.partial(migration_cli.dispatch, executor_factory=executor_factory),
            configure=migration_cli.configure,
        )
    )
    return registrar


def _stdout_json(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line]
    assert len(lines) == 1, f"stdout 必须只有一行 JSON，实际 {len(lines)} 行"
    payload = json.loads(lines[0])
    assert isinstance(payload, dict)
    return payload


def _assert_no_leak(capsys: pytest.CaptureFixture[str], *markers: str) -> None:
    captured = capsys.readouterr()
    blob = captured.out + captured.err
    for marker in markers:
        assert marker not in blob, f"输出泄漏了敏感标记 {marker!r}"
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# backup create / verify
# ---------------------------------------------------------------------------


@dataclass
class FakeCreateResult:
    status: str
    backup_id: str
    backup_dir: str
    manifest_sha256: str
    verify_report_sha256: str | None = None


class FakeBackupCreateService:
    """记录调用并可按剧本返回/抛错的最小 create 服务（满足调用面即可）。"""

    def __init__(self, results: list[FakeCreateResult] | None = None,
                 failure: BaseException | None = None) -> None:
        self.results = list(results or [])
        self.failure = failure
        self.calls: list[dict[str, Any]] = []

    def create(self, context: object, **kwargs: Any) -> FakeCreateResult:
        self.calls.append({"context": context, **kwargs})
        if self.failure is not None:
            raise self.failure
        if self.results:
            return self.results.pop(0)
        return FakeCreateResult(
            status="created",
            backup_id=str(kwargs["backup_id"]),
            backup_dir=str(Path(kwargs["backup_dir"]) / kwargs["backup_id"]),
            manifest_sha256=_HEX64,
            verify_report_sha256=_HEX64,
        )


class TestBackupCreateCli:
    def test_create_success_single_line_json_no_paths(self, tmp_path: Path, capsys) -> None:
        base = _real(tmp_path)
        service = FakeBackupCreateService()
        code = main(
            [
                "backup", "create",
                "--backup-dir", str(base / "backups"),
                "--backup-id", "bck-cli-001",
                "--occurred-at", "2026-09-08T02:00:00.000000+00:00",
            ],
            registrar=_backup_registrar(create_service=service),
        )
        assert code == EXIT_OK
        payload = _stdout_json(capsys)
        assert payload["schema_version"] == 1
        assert payload["kind"] == "commerce-ops-backup-create"
        assert payload["status"] == "created"
        assert payload["backup_id"] == "bck-cli-001"
        assert payload["manifest_sha256"] == _HEX64
        assert payload["verify_report_sha256"] == _HEX64
        # 成功负载不含任何路径。
        assert str(base) not in json.dumps(payload)
        # 调用面：显式路径/标识原样透传；occurred_at 归一为 aware UTC。
        call = service.calls[0]
        assert call["backup_dir"] == os.path.normpath(str(base / "backups"))
        assert call["backup_id"] == "bck-cli-001"
        assert call["occurred_at"].tzinfo is not None
        assert str(call["occurred_at"]).endswith("+00:00")
        assert call["event_id"] and " " not in call["event_id"]

    def test_create_idempotent_noop_is_success(self, capsys) -> None:
        service = FakeBackupCreateService(results=[FakeCreateResult(
            status="idempotent_noop", backup_id="bck-cli-reuse",
            backup_dir="/srv/backups/bck-cli-reuse", manifest_sha256=_HEX64,
            verify_report_sha256=_HEX64)])
        code = main(
            ["backup", "create", "--backup-dir", "/srv/backups",
             "--backup-id", "bck-cli-reuse"],
            registrar=_backup_registrar(create_service=service),
        )
        assert code == EXIT_OK
        assert _stdout_json(capsys)["status"] == "idempotent_noop"

    def test_create_controlled_business_error_maps_to_exit_1(self, capsys) -> None:
        service = FakeBackupCreateService(
            failure=ConflictError("备份已存在，绝不覆盖", details={"reason": "backup_exists"})
        )
        code = main(
            ["backup", "create", "--backup-dir", "/srv/backups",
             "--backup-id", "bck-conflict"],
            registrar=_backup_registrar(create_service=service),
        )
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["code"] == ErrorCode.CONFLICT.value
        assert payload["reason"] == "backup_exists"
        assert "备份已存在" in payload["message"]
        assert "/srv" not in json.dumps(payload)

    def test_create_config_error_maps_to_exit_3(self, capsys) -> None:
        service = FakeBackupCreateService(
            failure=ConfigurationError("配置错误：恢复点不可用",
                                       details={"reason": "recovery_required"})
        )
        code = main(
            ["backup", "create", "--backup-dir", "/srv/backups",
             "--backup-id", "bck-cfg"],
            registrar=_backup_registrar(create_service=service),
        )
        assert code == EXIT_CONFIGURATION
        payload = _stdout_json(capsys)
        assert payload["code"] == "configuration_error"

    def test_create_relative_backup_dir_rejected(self, capsys) -> None:
        code = main(
            ["backup", "create", "--backup-dir", "relative/backups",
             "--backup-id", "bck-rel"],
            registrar=_backup_registrar(create_service=FakeBackupCreateService()),
        )
        assert code == EXIT_CONFIGURATION
        payload = _stdout_json(capsys)
        assert payload["reason"] == "not_absolute"
        assert "relative/backups" not in json.dumps(payload)

    def test_create_naive_occurred_at_rejected(self, capsys) -> None:
        code = main(
            ["backup", "create", "--backup-dir", "/srv/backups",
             "--backup-id", "bck-naive",
             "--occurred-at", "2026-09-08T02:00:00"],
            registrar=_backup_registrar(create_service=FakeBackupCreateService()),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "naive_occurred_at"

    def test_create_invalid_occurred_at_rejected(self, capsys) -> None:
        code = main(
            ["backup", "create", "--backup-dir", "/srv/backups",
             "--backup-id", "bck-bad", "--occurred-at", "not-a-time"],
            registrar=_backup_registrar(create_service=FakeBackupCreateService()),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "invalid_occurred_at"

    def test_create_dependency_missing_is_configuration(self, capsys) -> None:
        code = main(
            ["backup", "create", "--backup-dir", "/srv/backups",
             "--backup-id", "bck-nowire"],
            registrar=_backup_registrar(create_service=None),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "dependency_unavailable"

    def test_create_unknown_exception_safe_surface(self, tmp_path: Path, capsys) -> None:
        marker = str(_real(tmp_path) / "secret-file")
        service = FakeBackupCreateService(failure=RuntimeError(f"泄漏 {marker}"))
        code = main(
            ["backup", "create", "--backup-dir", "/srv/backups",
             "--backup-id", "bck-boom"],
            registrar=_backup_registrar(create_service=service),
        )
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["code"] == "internal_error"
        assert payload["reason"] == "internal_error"
        assert "泄漏" not in json.dumps(payload)
        assert marker not in json.dumps(payload)
        _assert_no_leak(capsys, marker, "Traceback")

    def test_usage_missing_required_argument_is_exit_2(self, capsys) -> None:
        code = main(
            ["backup", "create", "--backup-dir", "/srv/backups"],
            registrar=_backup_registrar(create_service=FakeBackupCreateService()),
        )
        assert code == EXIT_USAGE
        captured = capsys.readouterr()
        assert captured.out == ""


class TestBackupVerifyCli:
    @dataclass
    class _Report:
        backup_id: str
        manifest_sha256: str
        files_expected: int
        files_checked: int
        files_bytes: int
        references_revisions: int
        references_blobs: int

        @property
        def canonical_bytes(self) -> bytes:
            return json.dumps(
                {"backup_id": self.backup_id, "status": "verified"},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")

    def test_verify_success(self, tmp_path: Path, capsys, monkeypatch) -> None:
        base = _real(tmp_path)
        from commerce_ops.application import backup as backup_pkg

        report = self._Report(
            backup_id="bck-verify-001", manifest_sha256=_HEX64,
            files_expected=8, files_checked=8, files_bytes=4096,
            references_revisions=2, references_blobs=2,
        )
        monkeypatch.setattr(backup_pkg, "verify_backup", lambda _root: report)
        code = main(
            ["backup", "verify", "--backup-root", str(base / "backups" / "bck-verify-001")],
            registrar=_backup_registrar(),
        )
        assert code == EXIT_OK
        payload = _stdout_json(capsys)
        assert payload["kind"] == "commerce-ops-backup-verify"
        assert payload["status"] == "verified"
        assert payload["backup_id"] == "bck-verify-001"
        assert payload["files"]["expected"] == 8
        assert payload["references"]["revisions"] == 2
        assert str(base) not in json.dumps(payload)

    def test_verify_corrupt_backup_maps_exit_1(self, capsys, monkeypatch) -> None:
        from commerce_ops.application import backup as backup_pkg

        def boom(_root: str) -> None:
            raise InvalidStateError("备份已损坏", details={"reason": "corrupt_backup"})

        monkeypatch.setattr(backup_pkg, "verify_backup", boom)
        code = main(
            ["backup", "verify", "--backup-root", "/srv/backups/bck-tampered"],
            registrar=_backup_registrar(),
        )
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["code"] == ErrorCode.INVALID_STATE.value
        assert payload["reason"] == "corrupt_backup"
        assert "/srv" not in json.dumps(payload)

    def test_verify_relative_root_rejected(self, capsys) -> None:
        code = main(
            ["backup", "verify", "--backup-root", "relative/backups/b"],
            registrar=_backup_registrar(),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "not_absolute"


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------


@dataclass
class FakeRestoreReport:
    files_expected: int = 8
    files_checked: int = 8
    files_bytes: int = 4096
    references_revisions: int = 2
    references_blobs: int = 2


@dataclass
class FakeRestoreResult:
    status: str
    backup_id: str
    manifest_sha256: str
    restore_report_sha256: str
    target_data_root: str
    report: FakeRestoreReport = field(default_factory=FakeRestoreReport)


class FakeRestoreService:
    def __init__(self, status: str = "restored", failure: BaseException | None = None) -> None:
        self._status = status
        self.failure = failure
        self.calls: list[dict[str, Any]] = []

    def restore(self, context: object, **kwargs: Any) -> FakeRestoreResult:
        self.calls.append({"context": context, **kwargs})
        if self.failure is not None:
            raise self.failure
        return FakeRestoreResult(
            status=self._status,
            backup_id="bck-restore-001",
            manifest_sha256=_HEX64,
            restore_report_sha256=_HEX64,
            target_data_root=str(kwargs["target_data_root"]),
        )


class TestRestoreCli:
    def test_restore_success_forwards_explicit_paths(self, tmp_path: Path, capsys) -> None:
        base = _real(tmp_path)
        backup_root = base / "backups" / "bck-restore-001"
        target = base / "targets" / "fresh-root"
        secrets = base / "secrets-root"
        service = FakeRestoreService(status="restored")
        code = main(
            [
                "restore",
                "--backup-root", str(backup_root),
                "--target-data-root", str(target),
                "--secrets-root", str(secrets),
                "--occurred-at", "2026-09-08T02:00:00.000000+00:00",
            ],
            registrar=_restore_registrar(restore_service=service),
        )
        assert code == EXIT_OK
        payload = _stdout_json(capsys)
        assert payload["kind"] == "commerce-ops-restore"
        assert payload["status"] == "restored"
        assert payload["backup_id"] == "bck-restore-001"
        assert payload["restore_report_sha256"] == _HEX64
        assert payload["files"]["expected"] == 8
        assert str(base) not in json.dumps(payload)
        call = service.calls[0]
        assert call["backup_root"] == os.path.normpath(str(backup_root))
        assert call["target_data_root"] == os.path.normpath(str(target))
        assert call["secrets_root"] == os.path.normpath(str(secrets))
        assert call["evidence_dir"] is None
        assert call["occurred_at"].tzinfo is not None

    def test_restore_already_restored_is_success(self, capsys) -> None:
        service = FakeRestoreService(status="already_restored")
        code = main(
            ["restore", "--backup-root", "/srv/backups/b", "--target-data-root", "/srv/new-root"],
            registrar=_restore_registrar(restore_service=service),
        )
        assert code == EXIT_OK
        assert _stdout_json(capsys)["status"] == "already_restored"

    def test_restore_controlled_error_maps_exit_1(self, capsys) -> None:
        service = FakeRestoreService(
            failure=InvalidStateError("目标已存在非空内容", details={"reason": "target_not_empty"})
        )
        code = main(
            ["restore", "--backup-root", "/srv/backups/b", "--target-data-root", "/srv/used-root"],
            registrar=_restore_registrar(restore_service=service),
        )
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["reason"] == "target_not_empty"
        assert "/srv" not in json.dumps(payload)

    def test_restore_config_error_maps_exit_3(self, capsys) -> None:
        service = FakeRestoreService(
            failure=ConfigurationError("配置错误：恢复目标父目录不合法",
                                       details={"reason": "invalid_target"})
        )
        code = main(
            ["restore", "--backup-root", "/srv/backups/b", "--target-data-root", "/srv/new"],
            registrar=_restore_registrar(restore_service=service),
        )
        assert code == EXIT_CONFIGURATION

    def test_restore_dependency_missing_and_relative_target(self, tmp_path: Path, capsys) -> None:
        # 相对目标根 → 配置错误 3（不接触服务）。
        code = main(
            ["restore", "--backup-root", "/srv/backups/b", "--target-data-root", "relative"],
            registrar=_restore_registrar(restore_service=FakeRestoreService()),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "not_absolute"
        # 依赖未接线 → 配置错误 3。
        code = main(
            ["restore", "--backup-root", "/srv/backups/b", "--target-data-root", "/srv/new"],
            registrar=_restore_registrar(restore_service=None),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "dependency_unavailable"

    def test_restore_unknown_exception_safe_surface(self, capsys) -> None:
        service = FakeRestoreService(failure=RuntimeError("boom /tmp/leak-path"))
        code = main(
            ["restore", "--backup-root", "/srv/backups/b", "--target-data-root", "/srv/new"],
            registrar=_restore_registrar(restore_service=service),
        )
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["code"] == "internal_error"
        blob = json.dumps(payload) + capsys.readouterr().err
        assert "/tmp/leak-path" not in blob
        assert "Traceback" not in blob


# ---------------------------------------------------------------------------
# migration：映射加载 / dry-run（真实只读编排 + 映射 round-trip）
# ---------------------------------------------------------------------------


def _mapping_bytes() -> bytes:
    """由既有冻结 fixture 构造真实 MappingDocument 的 canonical 映射 JSON。"""
    from commerce_ops.application.migration.unified import MappingDocument
    from test_product_v1_migration_apply_service import conversion_config

    mapping = MappingDocument(**conversion_config())
    return json.dumps(mapping.to_jsonable(), ensure_ascii=False, sort_keys=True).encode("utf-8")


def _write_synthetic_source(base: Path) -> Path:
    from test_product_v1_migration_apply_service import write_two_products

    source = base / "source-products"
    source.mkdir(parents=True, exist_ok=True)
    write_two_products(source)
    return source


def _write_mapping(base: Path, content: bytes = _mapping_bytes()) -> Path:
    mapping_path = base / "mapping.json"
    mapping_path.write_bytes(content)
    return mapping_path


def _dry_run_argv(source: Path, hint: Path, mapping_path: Path) -> list[str]:
    return [
        "migration", "dry-run",
        "--source-products-root", str(source),
        "--target-data-root", str(hint),
        "--mapping-file", str(mapping_path),
    ]


class TestMigrationMappingFile:
    def test_mapping_file_missing_and_relative(self, capsys) -> None:
        code = main(
            ["migration", "dry-run", "--source-products-root", "/srv/src",
             "--target-data-root", "/srv/hint", "--mapping-file", "/srv/no-such-map.json"],
            registrar=_migration_registrar(),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "mapping_file_missing"
        code = main(
            ["migration", "dry-run", "--source-products-root", "/srv/src",
             "--target-data-root", "/srv/hint", "--mapping-file", "relative/map.json"],
            registrar=_migration_registrar(),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "not_absolute"

    def test_mapping_file_symlink_rejected(self, tmp_path: Path, capsys) -> None:
        base = _real(tmp_path)
        target = base / "real-map.json"
        target.write_text('{"schema_version": 1}')
        link = base / "map-link.json"
        os.symlink(target, link)
        code = main(
            ["migration", "dry-run", "--source-products-root", "/srv/src",
             "--target-data-root", "/srv/hint", "--mapping-file", str(link)],
            registrar=_migration_registrar(),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "mapping_file_symlink"

    def test_mapping_json_content_rejections(self, tmp_path: Path, capsys) -> None:
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        hint = base / "hint"

        def run(content: str, expected_reason: str) -> None:
            mapping_path = base / "case.json"
            mapping_path.write_text(content, encoding="utf-8")
            code = main(_dry_run_argv(source, hint, mapping_path),
                        registrar=_migration_registrar())
            assert code == EXIT_CONFIGURATION, content
            assert _stdout_json(capsys)["reason"] == expected_reason, content

        run('{"schema_version": 2}', "mapping_schema_unsupported")
        run('{"schema_version": 1, "extra_key": []}', "mapping_top_level_unknown")
        run('{"schema_version": 1, "product_type_mappings": [{"nope": 1}]}',
            "mapping_config_unknown_key")
        # 任意层级重复键。
        dup = '{"schema_version": 1, "field_rules": [{"legacy_key": "a", "legacy_key": "b"}]}'
        run(dup, "mapping_duplicate_key")
        # 非有限数字。
        run('{"schema_version": 1, "name_localized_key": NaN}', "mapping_non_finite")
        # 非 JSON。
        run("not json at all", "mapping_invalid_json")
        # 非 UTF-8。
        bad = base / "case.json"
        bad.write_bytes(b'{"schema_version": 1, "name_localized_key": "\xff\xfe"}')
        code = main(_dry_run_argv(source, hint, bad), registrar=_migration_registrar())
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "mapping_invalid_utf8"


class TestMigrationDryRunReal:
    def test_dry_run_ready_deterministic_bytes_and_zero_write(
        self, tmp_path: Path, capsys
    ) -> None:
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        source_before = sorted(
            (os.path.relpath(p, source), Path(p).read_bytes())
            for p in source.rglob("*")
            if p.is_file()
        )
        mapping_path = _write_mapping(base)
        argv = _dry_run_argv(source, base / "hint", mapping_path)
        first = main(argv, registrar=_migration_registrar())
        assert first == EXIT_OK
        out_first = capsys.readouterr().out
        payload_first = json.loads(out_first)
        assert payload_first["kind"] == "commerce-ops-migration-dry-run"
        assert payload_first["status"] == "ready"
        assert payload_first["product_count"] == 2
        assert payload_first["ready_count"] == 2
        assert payload_first["report_sha256"]
        assert str(base) not in out_first
        # 重复执行字节一致；目标从未创建；源树零写。
        second = main(argv, registrar=_migration_registrar())
        assert second == EXIT_OK
        out_second = capsys.readouterr().out
        assert out_second == out_first
        assert not (base / "hint").exists()
        source_after = sorted(
            (os.path.relpath(p, source), Path(p).read_bytes())
            for p in source.rglob("*")
            if p.is_file()
        )
        assert source_after == source_before

    def test_dry_run_blocked_when_mapping_without_media_metadata(
        self, tmp_path: Path, capsys
    ) -> None:
        from commerce_ops.application.migration.unified import MappingDocument
        from test_product_v1_migration_apply_service import conversion_config

        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping = MappingDocument(**conversion_config(media_metadata=()))
        mapping_path = _write_mapping(
            base,
            json.dumps(mapping.to_jsonable(), ensure_ascii=False, sort_keys=True).encode("utf-8"),
        )
        code = main(_dry_run_argv(source, base / "hint", mapping_path),
                    registrar=_migration_registrar())
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["status"] == "blocked"
        assert payload["blocked_count"] >= 1
        # 输出仍是单行 canonical（错误结果也走 JSON，路径不泄漏）。
        assert str(base) not in json.dumps(payload)

    def test_dry_run_heterogeneous_media_ready_and_out_of_tree_fails_closed(
        self, tmp_path: Path, capsys
    ) -> None:
        """S7-04 媒体作用域：两个商品互不相同媒体 SHA、同一整树 MappingDocument
        时 dry-run ready（另一商品 metadata 不误判）；映射声明源树不存在的媒体时
        整体 fail-closed（不静默吞掉）。"""
        from commerce_ops.application.migration.product_v1.conversion import (
            MediaMetadataFact,
        )
        from commerce_ops.application.migration.unified import MappingDocument
        from test_product_v1_migration_apply_service import (
            _sha256,
            conversion_config,
            write_two_products,
        )

        base = _real(tmp_path)
        source = base / "source-products"
        source.mkdir(parents=True, exist_ok=True)
        write_two_products(source)
        # chal-azul-002 媒体字节不同 → 与 chal-azul-001 的 SHA 互不相交。
        pdir = source / "chal-azul-002"
        for rel in ("media/raw/a1.png", "media/raw/a2.png", "media/raw/a3.png"):
            (pdir / rel).write_bytes(b"z" + (pdir / rel).read_bytes())

        def facts() -> tuple[MediaMetadataFact, ...]:
            out: list[MediaMetadataFact] = []
            for key in ("chal-azul-001", "chal-azul-002"):
                qdir = source / key
                for rel in ("media/raw/a1.png", "media/raw/a2.png", "media/raw/a3.png"):
                    out.append(
                        MediaMetadataFact(
                            sha256=_sha256((qdir / rel).read_bytes()),
                            image_format="png",
                            width=1200,
                            height=1600,
                        )
                    )
            return tuple(out)

        tree_mapping = MappingDocument(**conversion_config(media_metadata=facts()))
        mapping_path = _write_mapping(
            base,
            json.dumps(
                tree_mapping.to_jsonable(), ensure_ascii=False, sort_keys=True
            ).encode("utf-8"),
        )
        code = main(_dry_run_argv(source, base / "hint", mapping_path),
                    registrar=_migration_registrar())
        assert code == EXIT_OK
        payload = _stdout_json(capsys)
        assert payload["status"] == "ready"
        assert payload["ready_count"] == 2
        assert "media_evidence_unknown_file" not in json.dumps(payload)

        # 同一整树映射 + 一个源树中不存在的媒体声明 → 编排入口整体 fail-closed。
        stray = MediaMetadataFact(
            sha256=_sha256(b"stray-cli-media-not-in-tree"),
            image_format="png",
            width=1,
            height=1,
        )
        stray_mapping = MappingDocument(
            **conversion_config(media_metadata=facts() + (stray,))
        )
        stray_path = _write_mapping(
            base,
            json.dumps(
                stray_mapping.to_jsonable(), ensure_ascii=False, sort_keys=True
            ).encode("utf-8"),
        )
        code = main(_dry_run_argv(source, base / "hint", stray_path),
                    registrar=_migration_registrar())
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["code"] == "invalid_argument"
        assert payload["reason"] == "media_metadata_out_of_tree"
        assert str(base) not in json.dumps(payload)
        assert "source-products" not in json.dumps(payload)

    def test_dry_run_heterogeneous_attribute_rules_ready_and_out_of_tree_fails_closed(
        self, tmp_path: Path, capsys
    ) -> None:
        """S7-04 属性规则作用域：两个商品属性键集合互不相同、同一整树 MappingDocument
        时 dry-run ready（另一商品规则不造成 attribute_value_missing）；映射声明源树
        任一商品都没有的属性规则时整体 fail-closed（field 与 supplementary 同语义）。"""
        from commerce_ops.application.migration.product_v1.conversion import (
            LegacySupplementaryRule,
        )
        from commerce_ops.application.migration.unified import MappingDocument
        from test_product_v1_migration_apply_service import (
            _rule,
            conversion_config,
            write_two_products,
        )

        base = _real(tmp_path)
        source = base / "source-products"
        source.mkdir(parents=True, exist_ok=True)
        write_two_products(source)
        # chal-azul-002 的属性键集合与 chal-azul-001 互不相交（tejido→main_material
        # field + cuello supplementary）；两商品媒体字节相同（并集即每个商品自身）。
        pdir = source / "chal-azul-002"
        doc = json.loads((pdir / "product.json").read_bytes())
        doc["attributes"] = {
            "tejido": {"value": "lana de alpaca", "raw_value": "alpaca"},
            "cuello": {"value": "redondo", "raw_value": "redondo"},
        }
        (pdir / "product.json").write_bytes(
            json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")
        )
        base_config = conversion_config()

        def tree_mapping() -> MappingDocument:
            return MappingDocument(
                product_type_mappings=base_config["product_type_mappings"],
                status_mappings=base_config["status_mappings"],
                dimension_mappings=base_config["dimension_mappings"],
                style_code_mappings=base_config["style_code_mappings"],
                field_rules=base_config["field_rules"]
                + (_rule("tejido", "main_material"),),
                supplementary_rules=(
                    LegacySupplementaryRule(
                        legacy_key="cuello",
                        key="cuello",
                        name_es="Cuello",
                        value_unwrap=True,
                    ),
                ),
                media_metadata=base_config["media_metadata"],
            )

        mapping_path = _write_mapping(
            base,
            json.dumps(
                tree_mapping().to_jsonable(), ensure_ascii=False, sort_keys=True
            ).encode("utf-8"),
        )
        code = main(_dry_run_argv(source, base / "hint", mapping_path),
                    registrar=_migration_registrar())
        assert code == EXIT_OK
        payload = _stdout_json(capsys)
        assert payload["status"] == "ready"
        assert payload["ready_count"] == 2
        assert "attribute_value_missing" not in json.dumps(payload)

        # 同一整树映射 + 一个源树中不存在的 field 规则 → 编排入口整体 fail-closed。
        stray_field = MappingDocument(
            product_type_mappings=base_config["product_type_mappings"],
            status_mappings=base_config["status_mappings"],
            dimension_mappings=base_config["dimension_mappings"],
            style_code_mappings=base_config["style_code_mappings"],
            field_rules=base_config["field_rules"]
            + (_rule("tejido", "main_material"),)
            + (_rule("estampado", "main_material"),),
            supplementary_rules=tree_mapping().supplementary_rules,
            media_metadata=base_config["media_metadata"],
        )
        stray_path = _write_mapping(
            base,
            json.dumps(
                stray_field.to_jsonable(), ensure_ascii=False, sort_keys=True
            ).encode("utf-8"),
        )
        code = main(_dry_run_argv(source, base / "hint", stray_path),
                    registrar=_migration_registrar())
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["code"] == "invalid_argument"
        assert payload["reason"] == "attribute_rule_out_of_tree"
        assert str(base) not in json.dumps(payload)
        assert "source-products" not in json.dumps(payload)

        # 同一语义对 supplementary 规则（映射文件 round-trip 后仍整体 fail-closed）。
        stray_supp = MappingDocument(
            product_type_mappings=base_config["product_type_mappings"],
            status_mappings=base_config["status_mappings"],
            dimension_mappings=base_config["dimension_mappings"],
            style_code_mappings=base_config["style_code_mappings"],
            field_rules=tree_mapping().field_rules,
            supplementary_rules=tree_mapping().supplementary_rules
            + (
                LegacySupplementaryRule(
                    legacy_key="marca", key="marca", name_es="Marca", value_unwrap=True
                ),
            ),
            media_metadata=base_config["media_metadata"],
        )
        stray_supp_path = _write_mapping(
            base,
            json.dumps(
                stray_supp.to_jsonable(), ensure_ascii=False, sort_keys=True
            ).encode("utf-8"),
        )
        code = main(_dry_run_argv(source, base / "hint", stray_supp_path),
                    registrar=_migration_registrar())
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["code"] == "invalid_argument"
        assert payload["reason"] == "attribute_rule_out_of_tree"
        assert str(base) not in json.dumps(payload)
        assert "source-products" not in json.dumps(payload)


# ---------------------------------------------------------------------------
# migration：apply / verify / report
# ---------------------------------------------------------------------------


@dataclass
class FakeApplyResult:
    status: str
    run_id: str
    product_count: int
    completed_products: int


class FakeExecutor:
    def __init__(self, data_root: str, results: list[FakeApplyResult]) -> None:
        self._root = os.path.realpath(data_root)
        self.results = list(results)
        self.requests: list[object] = []

    @property
    def data_root(self) -> str:
        return self._root

    def execute(self, request: object) -> FakeApplyResult:
        self.requests.append(request)
        if self.results:
            return self.results.pop(0)
        return FakeApplyResult(
            status="completed", run_id="run-fake-1", product_count=2, completed_products=2
        )


class TestMigrationApplyCli:
    def test_apply_dependency_missing(self, capsys) -> None:
        code = main(
            ["migration", "apply", "--source-products-root", "/srv/src",
             "--target-data-root", "/srv/new", "--mapping-file", "/srv/map.json"],
            registrar=_migration_registrar(executor_factory=None),
        )
        assert code == EXIT_CONFIGURATION
        assert _stdout_json(capsys)["reason"] == "dependency_unavailable"

    def test_apply_completed_and_idempotent_replay(
        self, tmp_path: Path, capsys
    ) -> None:
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        target = base / "apply-target"
        executor = FakeExecutor(str(target), [
            FakeApplyResult("completed", "run-cli-1", 2, 2),
            FakeApplyResult("already_migrated", "run-cli-1", 2, 2),
        ])
        factory = lambda root: executor  # noqa: E731

        argv = ["migration", "apply", "--source-products-root", str(source),
                "--target-data-root", str(target), "--mapping-file", str(mapping_path)]
        assert main(argv, registrar=_migration_registrar(executor_factory=factory)) == EXIT_OK
        payload = _stdout_json(capsys)
        assert payload["kind"] == "commerce-ops-migration-apply"
        assert payload["status"] == "completed"
        assert payload["run_id"] == "run-cli-1"
        assert payload["product_count"] == 2
        assert payload["facts_sha256"]
        assert str(base) not in json.dumps(payload)
        # 同目标重放 → already_migrated，仍为成功（零新增语义在应用层）。
        assert main(argv, registrar=_migration_registrar(executor_factory=factory)) == EXIT_OK
        assert _stdout_json(capsys)["status"] == "already_migrated"

    def test_apply_target_mismatch_fails_closed(self, tmp_path: Path, capsys) -> None:
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        # 工厂返回绑定其它根的执行器 → 叶层 realpath 复核 target_mismatch 阻断。
        executor = FakeExecutor(str(base / "other-root"), [])
        factory = lambda _root: executor  # noqa: E731
        code = main(
            ["migration", "apply", "--source-products-root", str(source),
             "--target-data-root", str(base / "apply-target"),
             "--mapping-file", str(mapping_path)],
            registrar=_migration_registrar(executor_factory=factory),
        )
        assert code == EXIT_CONFIGURATION
        payload = _stdout_json(capsys)
        assert payload["reason"] == "target_mismatch"
        assert str(base) not in json.dumps(payload)

    def test_report_not_clean_maps_exit_1(self, tmp_path: Path, capsys, monkeypatch) -> None:
        from commerce_ops.application.migration import unified as unified_pkg

        base = _real(tmp_path)
        mapping_path = _write_mapping(base, b'{"schema_version": 1}')
        source = base / "source-products"
        source.mkdir(parents=True)

        class _Difference:
            code = "field_drift"
            table = "sku_counters"

        compare = type("Compare", (), {
            "identical": False,
            "differences": (_Difference(),),
        })()
        report_payload = {
            "run_ids": ["run-a", "run-b"],
            "counts": {"products": 2},
            "targets": {
                "T1": {"business_snapshot_sha256": _HEX64},
                "T2": {"business_snapshot_sha256": _HEX64},
            },
        }
        report = type("Report", (), {
            "is_clean": False,
            "sha256": _HEX64,
            "payload": report_payload,
        })()
        pair = type("Pair", (), {"compare": compare, "report": report})()

        def fake_pair(**kwargs: object) -> object:
            return pair

        monkeypatch.setattr(unified_pkg, "migrate_pair", fake_pair)
        factory = lambda root: FakeExecutor(str(root), [])  # noqa: E731
        code = main(
            ["migration", "report", "--source-products-root", str(source),
             "--mapping-file", str(mapping_path),
             "--target-a", str(base / "t1"), "--target-b", str(base / "t2")],
            registrar=_migration_registrar(executor_factory=factory),
        )
        assert code == EXIT_ERROR
        payload = _stdout_json(capsys)
        assert payload["kind"] == "commerce-ops-migration-report"
        assert payload["status"] == "not_clean"
        assert payload["identical"] is False
        assert payload["difference_count"] == 1
        assert payload["differences"] == [{"code": "field_drift", "table": "sku_counters"}]
        assert payload["report_sha256"] == _HEX64


# ---------------------------------------------------------------------------
# migration：真实栈端到端（CLI 面 + 既有真实 SQLite/Files/guard 栈）
# ---------------------------------------------------------------------------


class _RealExecutor:
    """绑定单一真实栈的 ApplyTargetExecutor（与 test_unified_migration 同模式）。"""

    def __init__(self, stack: Stack) -> None:
        self._stack = stack

    @property
    def data_root(self) -> str:
        return self._stack.paths.real_data_root

    def execute(self, request: object) -> object:
        return self._stack.service().execute(request)


def _real_factory(stack: Stack):
    executor = _RealExecutor(stack)
    return lambda root: executor


class TestMigrationRealStackCli:
    def test_apply_then_verify_via_cli(self, tmp_path: Path, capsys) -> None:
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        stack = _make_stack(base / "t1")
        target = stack.paths.real_data_root
        factory = _real_factory(stack)

        argv = ["migration", "apply", "--source-products-root", str(source),
                "--target-data-root", target, "--mapping-file", str(mapping_path)]
        assert main(argv, registrar=_migration_registrar(executor_factory=factory)) == EXIT_OK
        first = _stdout_json(capsys)
        assert first["status"] == "completed"
        assert first["run_id"]
        assert first["completed_products"] == 2

        # 同目标重放：already_migrated、同 run_id（幂等；零新增语义在应用层保证）。
        assert main(argv, registrar=_migration_registrar(executor_factory=factory)) == EXIT_OK
        replay = _stdout_json(capsys)
        assert replay["status"] == "already_migrated"
        assert replay["run_id"] == first["run_id"]

        # 真实 verify：对端归因（§6.2 语义）下目标 T1 只读校验通过。
        stack_b = _make_stack(base / "t2")
        argv_b = ["migration", "apply", "--source-products-root", str(source),
                  "--target-data-root", stack_b.paths.real_data_root,
                  "--mapping-file", str(mapping_path)]
        assert main(argv_b, registrar=_migration_registrar(executor_factory=_real_factory(stack_b))) == EXIT_OK
        capsys.readouterr()  # 丢弃 apply-b 的单行 JSON
        code = main(
            ["migration", "verify", "--target-data-root", target,
             "--peer-target", stack_b.paths.real_data_root],
            registrar=_migration_registrar(),
        )
        assert code == EXIT_OK
        verified = _stdout_json(capsys)
        assert verified["kind"] == "commerce-ops-migration-verify"
        assert verified["status"] == "verified"
        assert verified["run_id"] == first["run_id"]
        assert verified["counts"]["products"] == 2

    def test_report_pair_clean_via_cli(self, tmp_path: Path, capsys) -> None:
        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        stack_a = _make_stack(base / "t1")
        stack_b = _make_stack(base / "t2")
        executors = {
            stack_a.paths.real_data_root: _RealExecutor(stack_a),
            stack_b.paths.real_data_root: _RealExecutor(stack_b),
        }
        factory = lambda root: executors[os.path.realpath(root)]  # noqa: E731

        code = main(
            ["migration", "report", "--source-products-root", str(source),
             "--mapping-file", str(mapping_path),
             "--target-a", stack_a.paths.real_data_root,
             "--target-b", stack_b.paths.real_data_root],
            registrar=_migration_registrar(executor_factory=factory),
        )
        assert code == EXIT_OK
        payload = _stdout_json(capsys)
        assert payload["kind"] == "commerce-ops-migration-report"
        assert payload["status"] == "clean"
        assert payload["identical"] is True
        assert payload["difference_count"] == 0
        assert payload["report_sha256"]
        assert payload["counts"]["products"] == 2
        assert payload["business_snapshot_sha256"]["T1"] == payload["business_snapshot_sha256"]["T2"]
        assert str(base) not in json.dumps(payload)

    def test_apply_heterogeneous_attributes_and_media_completes(
        self, tmp_path: Path, capsys
    ) -> None:
        """S7-04c 真实 apply 作用域（CLI 面 + 真实栈执行器）：两商品属性键集合互
        不相交 + 媒体字节互不相同、同一整树 MappingDocument（字段规则/补充事实/媒体
        元数据均只声明源树内存在项）→ 真实 completed（非 fake executor、非 dry-run），
        重放 already_migrated 同 run_id。"""
        from commerce_ops.application.migration.unified import MappingDocument
        from test_product_v1_migration_apply_service import (
            heterogeneous_mapping_config,
            _write_heterogeneous_products,
        )

        base = _real(tmp_path)
        source = base / "source-products"
        source.mkdir(parents=True, exist_ok=True)
        _write_heterogeneous_products(source)
        mapping = MappingDocument(**heterogeneous_mapping_config(source))
        mapping_path = _write_mapping(
            base,
            json.dumps(
                mapping.to_jsonable(), ensure_ascii=False, sort_keys=True
            ).encode("utf-8"),
        )
        stack = _make_stack(base / "t1")
        target = stack.paths.real_data_root
        factory = _real_factory(stack)
        argv = ["migration", "apply", "--source-products-root", str(source),
                "--target-data-root", target, "--mapping-file", str(mapping_path)]
        assert main(argv, registrar=_migration_registrar(executor_factory=factory)) == EXIT_OK
        first = _stdout_json(capsys)
        assert first["status"] == "completed"
        assert first["run_id"]
        assert first["product_count"] == 2
        assert first["completed_products"] == 2
        assert str(base) not in json.dumps(first)
        # 同目标重放：already_migrated、同 run_id（幂等；零新增语义在应用层）。
        assert main(argv, registrar=_migration_registrar(executor_factory=factory)) == EXIT_OK
        replay = _stdout_json(capsys)
        assert replay["status"] == "already_migrated"
        assert replay["run_id"] == first["run_id"]

# ---------------------------------------------------------------------------
# S7-04f：默认生产组合（maintenance_composition）真实 apply 写入 Gallery seed
# ---------------------------------------------------------------------------


def _gallery_projections(db_path: str) -> tuple[list[tuple], list[tuple]]:
    import sqlite3

    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        facts = [
            tuple(row)
            for row in conn.execute(
                "SELECT sha256, image_format, width, height, byte_size"
                " FROM media_asset_facts ORDER BY sha256"
            )
        ]
        associations = [
            tuple(row)
            for row in conn.execute(
                "SELECT product_key, sha256, basename, image_format, width, height,"
                " byte_size, created_by FROM product_gallery_assets AS g"
                " JOIN media_asset_facts AS f USING (sha256)"
                " ORDER BY product_key, sha256"
            )
        ]
    finally:
        conn.close()
    return facts, associations


class TestMigrationGallerySeedCli:
    def test_default_composition_seeds_gallery_identically_across_targets(
        self, tmp_path: Path, capsys
    ) -> None:
        """默认生产组合：两个独立目标真实 apply 后每个源媒体 SHA 均有全局
        media_asset_facts + 对应 product_gallery_assets，两目标 Gallery 行投影
        （时间列外）一致（确定性）。"""
        from commerce_ops.cli.maintenance_composition import (
            default_migration_executor_factory,
        )

        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        projections: list[tuple[list[tuple], list[tuple]]] = []
        for target in (base / "gallery-t1", base / "gallery-t2"):
            argv = [
                "migration", "apply",
                "--source-products-root", str(source),
                "--target-data-root", str(target),
                "--mapping-file", str(mapping_path),
            ]
            assert main(
                argv,
                registrar=_migration_registrar(
                    executor_factory=default_migration_executor_factory()
                ),
            ) == EXIT_OK
            payload = _stdout_json(capsys)
            assert payload["status"] == "completed"
            assert payload["completed_products"] == 2
            assert str(base) not in json.dumps(payload)
            db_path = os.path.join(str(target), "db", "commerce-ops.sqlite3")
            facts, associations = _gallery_projections(db_path)
            assert len(facts) == 3 and len(associations) == 6
            projections.append((facts, associations))
        assert projections[0] == projections[1]


    def test_default_composition_replays_seeded_completed_target_zero_write(
        self, tmp_path: Path, capsys
    ) -> None:
        """S7-04i：默认生产组合（maintenance_composition 注入 Gallery →
        gallery_seed_required=True）对已 full-seed 的 completed 目标二次 apply
        必须幂等 already_migrated（同 run_id），Gallery 行/DB 均零新增。"""
        from commerce_ops.cli.maintenance_composition import (
            default_migration_executor_factory,
        )

        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        target = base / "gallery-replay-t1"
        argv = [
            "migration", "apply",
            "--source-products-root", str(source),
            "--target-data-root", str(target),
            "--mapping-file", str(mapping_path),
        ]
        assert main(
            argv,
            registrar=_migration_registrar(
                executor_factory=default_migration_executor_factory()
            ),
        ) == EXIT_OK
        first = _stdout_json(capsys)
        assert first["status"] == "completed"
        assert first["completed_products"] == 2
        db_path = os.path.join(str(target), "db", "commerce-ops.sqlite3")
        facts_before, associations_before = _gallery_projections(db_path)
        assert len(facts_before) == 3 and len(associations_before) == 6
        # 同目标重放：already_migrated、同 run_id，Gallery 行投影不变（零写）。
        assert main(
            argv,
            registrar=_migration_registrar(
                executor_factory=default_migration_executor_factory()
            ),
        ) == EXIT_OK
        replay = _stdout_json(capsys)
        assert replay["status"] == "already_migrated"
        assert replay["run_id"] == first["run_id"]
        assert _gallery_projections(db_path) == (facts_before, associations_before)


# ---------------------------------------------------------------------------
# S7-04k：默认生产组合（maintenance_composition）初始主图 seed
# ---------------------------------------------------------------------------


def _hero_projections(db_path: str) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """Hero 三表投影（时间列外；跨目标确定性比较）。"""
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(db_path, autocommit=True)
    try:
        intents = [
            tuple(row)
            for row in conn.execute(
                "SELECT mutation_id, hero_intent_json"
                " FROM product_initial_hero_intents ORDER BY mutation_id"
            )
        ]
        versions = [
            tuple(row)
            for row in conn.execute(
                "SELECT hero_version_id, product_key, version_name, name_key,"
                " source_mutation_id, status, created_by"
                " FROM hero_versions ORDER BY hero_version_id"
            )
        ]
        bindings = [
            tuple(row)
            for row in conn.execute(
                "SELECT hero_version_id, variant_id, sort_order, media_sha256"
                " FROM hero_version_bindings ORDER BY hero_version_id, variant_id"
            )
        ]
    finally:
        conn.close()
    return intents, versions, bindings


class TestMigrationHeroSeedCli:
    def test_default_composition_seeds_one_inicial_ready_version_per_product(
        self, tmp_path: Path, capsys
    ) -> None:
        """默认生产组合（maintenance_composition 显式 ``hero_seed_required=True``）：
        每个迁移商品产生且只产生一个名称为 ``Inicial`` 的 READY Hero Version +
        每活动 Variant 一条绑定；两个独立目标投影（时间列外）完全一致；重放
        already_migrated（同 run_id），Hero 三表行零新增。"""
        from commerce_ops.cli.maintenance_composition import (
            default_migration_executor_factory,
        )

        base = _real(tmp_path)
        source = _write_synthetic_source(base)
        mapping_path = _write_mapping(base)
        projections: list[tuple[list[tuple], list[tuple], list[tuple]]] = []
        for target in (base / "hero-t1", base / "hero-t2"):
            argv = [
                "migration", "apply",
                "--source-products-root", str(source),
                "--target-data-root", str(target),
                "--mapping-file", str(mapping_path),
            ]
            assert main(
                argv,
                registrar=_migration_registrar(
                    executor_factory=default_migration_executor_factory()
                ),
            ) == EXIT_OK
            payload = _stdout_json(capsys)
            assert payload["status"] == "completed"
            assert payload["completed_products"] == 2
            db_path = os.path.join(str(target), "db", "commerce-ops.sqlite3")
            intents, versions, bindings = _hero_projections(db_path)
            # 2 商品 → 2 intent + 2 READY 'Inicial' 版本；每版本至少一条绑定。
            assert len(intents) == 2 and len(versions) == 2
            assert all(version[5] == "ready" for version in versions)
            assert all(version[2] == "Inicial" for version in versions)
            assert all(version[3] == "inicial" for version in versions)
            assert len({version[0] for version in versions}) == 2
            assert len(bindings) == 4  # 每商品 2 活动 Variant 恰一条
            projections.append((intents, versions, bindings))
            # 重放：already_migrated 同 run_id（guard MATCHING_RUN 验证 Hero 三表）。
            assert main(
                argv,
                registrar=_migration_registrar(
                    executor_factory=default_migration_executor_factory()
                ),
            ) == EXIT_OK
            replay = _stdout_json(capsys)
            assert replay["status"] == "already_migrated"
            assert replay["run_id"] == payload["run_id"]
            assert _hero_projections(db_path) == projections[-1]
        assert projections[0] == projections[1]
