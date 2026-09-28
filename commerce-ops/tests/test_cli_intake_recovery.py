"""受控失败 Intake 终止 CLI 的授权顺序、连接和安全输出测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from commerce_ops.application.contracts import Capability, Source
from commerce_ops.application.contracts.errors import (
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.intake import IntakeSessionStatus
from commerce_ops.cli import Registrar
from commerce_ops.cli import system
from commerce_ops.cli._errors import ExitCode


class _DeniedAuthorization:
    def require_system_operator(self) -> None:
        raise PermissionDeniedError(
            "system operator required", details={"reason": "os_user_denied"}
        )

    def principal_username(self) -> str:
        raise AssertionError("principal must not be read after a denied gate")


class _AuthorizedAuthorization:
    def require_system_operator(self) -> None:
        return None

    def principal_username(self) -> str:
        return "root"


class _Runtime:
    def __init__(self) -> None:
        self.facts = SimpleNamespace(schema_status=system.bootstrap.SchemaStatus.CURRENT)
        self.database = object()
        self.data_paths = object()
        self.maintenance_gate = object()
        self.lock = object()


def _namespace(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "session_id": "source-1",
        "expected_version": 7,
        "reason": "人工确认失败 Apply，建立返审记录",
        "json": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _result() -> SimpleNamespace:
    return SimpleNamespace(
        child_session=SimpleNamespace(
            session_id="recovery-child-1",
            status=IntakeSessionStatus.REVIEW,
            version=0,
            recovery_of_session_id="source-1",
        ),
        created=True,
    )


def test_resolve_failed_intake_checks_os_gate_before_config_or_db(monkeypatch, capsys) -> None:
    reads: list[str] = []
    monkeypatch.setattr(system, "_system_operator_authorization_factory", _DeniedAuthorization)

    def forbidden_config(_: object) -> object:
        reads.append("config")
        raise AssertionError("configuration must not be read before OS authorization")

    monkeypatch.setattr(system.bootstrap, "resolve_config", forbidden_config)
    monkeypatch.setattr(system.bootstrap, "open_runtime", lambda _: reads.append("runtime"))

    code = system._run_resolve_failed_intake(_namespace())

    assert code == int(ExitCode.CONFIGURATION)
    assert reads == []
    assert "授权系统用户" in capsys.readouterr().err


def test_resolve_failed_intake_passes_cli_admin_context_and_safe_json(monkeypatch, capsys) -> None:
    runtime = _Runtime()
    captured: dict[str, object] = {}

    class _Service:
        def resolve_failed_apply(self, **kwargs: object) -> object:
            captured.update(kwargs)
            return _result()

    monkeypatch.setattr(system, "_system_operator_authorization_factory", _AuthorizedAuthorization)
    monkeypatch.setattr(system.bootstrap, "resolve_config", lambda _: "config")
    monkeypatch.setattr(system.bootstrap, "inspect_runtime", lambda _: runtime.facts)
    monkeypatch.setattr(system.bootstrap, "open_runtime", lambda _: runtime)
    monkeypatch.setattr(system, "_build_failed_apply_review_service", lambda actual: _Service())

    code = system._run_resolve_failed_intake(_namespace(json=True))

    assert code == int(ExitCode.OK)
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {
        "session_id",
        "status",
        "version",
        "created",
        "source_session_id",
        "review_url",
    }
    assert payload == {
        "session_id": "recovery-child-1",
        "status": "review",
        "version": 0,
        "created": True,
        "source_session_id": "source-1",
        "review_url": "/intake/recovery-child-1",
    }
    context = captured["context"]
    assert context.actor == "root"
    assert context.source is Source.CLI
    assert context.has_capability(Capability.PRODUCT_WRITE)
    assert captured["source_session_id"] == "source-1"
    assert captured["expected_source_version"] == 7
    assert captured["reason"] == "人工确认失败 Apply，建立返审记录"


def test_resolve_failed_intake_maps_controlled_failure_without_raw_details(
    monkeypatch, capsys
) -> None:
    runtime = _Runtime()

    class _Service:
        def resolve_failed_apply(self, **_: object) -> object:
            raise InvalidStateError(
                "source is not in a resolvable state",
                details={"reason": "source_not_applying", "path": "/private/secret"},
            )

    monkeypatch.setattr(system, "_system_operator_authorization_factory", _AuthorizedAuthorization)
    monkeypatch.setattr(system.bootstrap, "resolve_config", lambda _: "config")
    monkeypatch.setattr(system.bootstrap, "inspect_runtime", lambda _: runtime.facts)
    monkeypatch.setattr(system.bootstrap, "open_runtime", lambda _: runtime)
    monkeypatch.setattr(system, "_build_failed_apply_review_service", lambda actual: _Service())

    code = system._run_resolve_failed_intake(_namespace())

    error = capsys.readouterr().err
    assert code == int(ExitCode.ERROR)
    assert "当前不处于待处置状态" in error
    assert "/private/secret" not in error
    assert "source is not" not in error


def test_resolve_failed_intake_rejects_non_current_schema_before_service(monkeypatch, capsys) -> None:
    runtime = _Runtime()
    runtime.facts = SimpleNamespace(schema_status=system.bootstrap.SchemaStatus.BEHIND)
    built = []
    monkeypatch.setattr(system, "_system_operator_authorization_factory", _AuthorizedAuthorization)
    monkeypatch.setattr(system.bootstrap, "resolve_config", lambda _: "config")
    monkeypatch.setattr(system.bootstrap, "inspect_runtime", lambda _: runtime.facts)
    monkeypatch.setattr(system, "_build_failed_apply_review_service", lambda _: built.append(True))

    code = system._run_resolve_failed_intake(_namespace())

    assert code == int(ExitCode.ERROR)
    assert built == []
    assert "schema 落后" in capsys.readouterr().err


def test_failed_apply_service_builder_uses_narrow_production_dependencies(monkeypatch) -> None:
    from commerce_ops.application.intake import recovery_review
    from commerce_ops.infrastructure import intake as intake_infra
    from commerce_ops.infrastructure import sqlite as sqlite_infra
    from commerce_ops.infrastructure.sqlite import intake_recovery

    captured: dict[str, object] = {}

    class _Sessions:
        def __init__(self, database: object) -> None:
            captured["sessions_database"] = database

    class _Commit:
        def __init__(self, database: object) -> None:
            captured["commit_database"] = database

    class _Media:
        def __init__(self, paths: object) -> None:
            captured["media_paths"] = paths

    class _Service:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(sqlite_infra, "SQLiteIntakeSessionRepository", _Sessions)
    monkeypatch.setattr(intake_recovery, "SQLiteIntakeRecoveryRepository", _Commit)
    monkeypatch.setattr(intake_infra, "IntakeUploadAdapter", _Media)
    monkeypatch.setattr(recovery_review, "IntakeFailedApplyReviewService", _Service)

    runtime = _Runtime()
    service = system._build_failed_apply_review_service(runtime)

    assert isinstance(service, _Service)
    assert captured["sessions_database"] is runtime.database
    assert captured["commit_database"] is runtime.database
    assert captured["media_paths"] is runtime.data_paths
    assert captured["maintenance_gate"] is runtime.maintenance_gate
    assert captured["write_lock"] is runtime.lock


def test_resolve_failed_intake_parser_has_no_actor_override() -> None:
    registrar = Registrar()
    system.register(registrar)
    parser = registrar.build_parser()

    namespace = parser.parse_args(
        [
            "system",
            "resolve-failed-intake",
            "--session-id",
            "source-1",
            "--expected-version",
            "7",
            "--reason",
            "manual recovery",
            "--json",
        ]
    )
    assert namespace.session_id == "source-1"
    assert namespace.expected_version == 7
    assert namespace.json is True

    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "system",
                "resolve-failed-intake",
                "--session-id",
                "source-1",
                "--expected-version",
                "7",
                "--reason",
                "manual recovery",
                "--actor",
                "attacker",
            ]
        )
