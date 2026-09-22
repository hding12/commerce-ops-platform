"""source_description 的真实临时 Runtime 集成验收。

测试只使用 support fixture 生成的合成商品、合成媒体和显式临时数据根；不读取
正式运行态、secrets、日志或真实媒体，也不调用生产 API。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.v2 import product_from_json
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.mutation.recovery_service import MutationRecoveryStatus
from commerce_ops.application.product.source_description import (
    SourceDescriptionCommand,
)
from commerce_ops.application.system.write_gate import WriteEnablePreconditions
from commerce_ops.cli.source_description_composition import (
    build_source_description_service,
)

from support.product_catalog_browser_fixture import build_fixture_runtime


UTC = timezone.utc
PRODUCT_KEY = "calzas-rojas"
INITIAL_REVISION = "rev-calzas-2"
MIXED_TEXT = "中文 descripción\nsegunda línea"


def _editor(*, key: str, request_id: str = "request-1", actor: str = "bob") -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=Source.WEB,
        capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}),
        request_id=request_id,
        idempotency_key=key,
    )


def _viewer(*, key: str) -> ExecutionContext:
    return ExecutionContext(
        actor="alice",
        source=Source.WEB,
        capabilities=frozenset({Capability.READ}),
        request_id="viewer-request",
        idempotency_key=key,
    )


def _admin() -> ExecutionContext:
    return ExecutionContext(
        actor="dana",
        source=Source.CLI,
        capabilities=frozenset(Capability),
    )


def _enable_writes(runtime) -> None:
    runtime.maintenance_gate.enable_writes(
        _admin(),
        reason="integration test enables writes",
        event_id="evt-source-description-enable",
        occurred_at=datetime(2026, 9, 22, 8, 0, tzinfo=UTC),
        preconditions=WriteEnablePreconditions(
            migration_complete=True,
            migration_report_sha256="ab" * 32,
            schema_current=True,
            data_root_verified=True,
            write_lock_verified=True,
        ),
    )


def _runtime(tmp_path: Path, monkeypatch, *, enable_writes: bool = True):
    # The fixture intentionally requires these names to be absent while it builds its
    # own temporary root. Publish only the fixture-owned roots after construction.
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    fixture_root = tmp_path / "source-description-fixture"
    runtime, app = build_fixture_runtime(data_root=str(fixture_root))
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(fixture_root / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(fixture_root / "secrets"))
    if enable_writes:
        _enable_writes(runtime)
    return runtime, app, build_source_description_service(runtime)


def _scalar(runtime, sql: str, params: tuple[object, ...] = ()) -> object:
    connection = runtime.database.connect()
    try:
        row = connection.execute(sql, params).fetchone()
        return None if row is None else row[0]
    finally:
        connection.close()


def _source_command(*, expected_revision_id: str, value: str | None, reason: str = "edit"):
    return SourceDescriptionCommand(
        product_key=PRODUCT_KEY,
        expected_revision_id=expected_revision_id,
        source_description=value,
        change_reason=reason,
    )


def _api_headers(app, *, actor: str, idem: str) -> dict[str, str]:
    return {
        "X-Authenticated-User": actor,
        "Origin": "http://testserver",
        "X-CSRF-Token": app.state.csrf.issue(actor=actor, host="testserver"),
        "Idempotency-Key": idem,
    }


def test_service_and_api_get_update_create_immutable_revision(tmp_path, monkeypatch) -> None:
    runtime, app, service = _runtime(tmp_path, monkeypatch)
    before = service.get(PRODUCT_KEY, _editor(key="read-before"))
    assert before.revision_id == INITIAL_REVISION
    assert before.source_description is None
    initial_snapshot = runtime.revision_files.get(PRODUCT_KEY, before.revision_id)
    assert initial_snapshot is not None
    initial_product = product_from_json(initial_snapshot.product_json.decode("utf-8"))
    assert initial_product.source_description is None

    command = _source_command(expected_revision_id=before.revision_id, value=MIXED_TEXT)
    result = service.update(command, _editor(key="service-update"))
    assert result.mutation.replayed is False
    assert result.source_description == MIXED_TEXT
    assert result.mutation.revision_id != before.revision_id
    first_snapshot = runtime.revision_files.get(PRODUCT_KEY, result.mutation.revision_id)
    assert first_snapshot is not None
    first_product = product_from_json(first_snapshot.product_json.decode("utf-8"))
    assert first_product.source_description == MIXED_TEXT
    # 旧 Revision 仍保存原值，首次编辑 Revision 才保存新值。
    assert product_from_json(initial_snapshot.product_json.decode("utf-8")).source_description is None
    assert runtime.revision_metadata_repository.latest(PRODUCT_KEY).revision_number == 3
    assert service.get(PRODUCT_KEY, _editor(key="read-after")).source_description == MIXED_TEXT

    # 通过真实 FastAPI router 再读一次并写出下一条 Revision，验证 API 组合面使用同一
    # service/Runtime，而不是字符串或 mock 断言。
    api = TestClient(app)
    path = f"/api/v1/products/{PRODUCT_KEY}/source-description"
    response = api.get(path, headers={"X-Authenticated-User": "bob"})
    assert response.status_code == 200
    assert response.json()["data"]["source_description"] == MIXED_TEXT
    current_revision = response.json()["data"]["revision_id"]
    viewer_get = api.get(path, headers={"X-Authenticated-User": "alice"})
    assert viewer_get.status_code == 200
    assert viewer_get.json()["data"]["source_description"] == MIXED_TEXT
    viewer_post = api.post(
        path,
        headers=_api_headers(app, actor="alice", idem="api-viewer-write"),
        json={
            "expected_revision_id": current_revision,
            "source_description": "viewer must fail",
            "change_reason": "viewer edit",
        },
    )
    assert viewer_post.status_code == 403
    next_value = "segunda revisión 中文"
    response = api.post(
        path,
        headers=_api_headers(app, actor="bob", idem="api-source-update"),
        json={
            "expected_revision_id": current_revision,
            "source_description": next_value,
            "change_reason": "api edit",
        },
    )
    assert response.status_code == 200
    assert response.json()["data"]["source_description"] == next_value
    assert runtime.revision_metadata_repository.latest(PRODUCT_KEY).revision_number == 4


def test_same_idempotency_key_replays_and_other_actor_is_rejected(tmp_path, monkeypatch) -> None:
    runtime, _, service = _runtime(tmp_path, monkeypatch)
    command = _source_command(expected_revision_id=INITIAL_REVISION, value=MIXED_TEXT)
    first = service.update(command, _editor(key="same-key", request_id="request-1"))
    replay = service.update(command, _editor(key="same-key", request_id="request-2"))
    assert first.mutation.replayed is False
    assert replay.mutation.replayed is True
    assert replay.mutation.revision_id == first.mutation.revision_id
    assert _scalar(runtime, "SELECT COUNT(*) FROM product_revisions WHERE product_key = ?", (PRODUCT_KEY,)) == 3

    for changed in (
        _source_command(expected_revision_id=INITIAL_REVISION, value="different body"),
        SourceDescriptionCommand(
            product_key=PRODUCT_KEY,
            expected_revision_id=INITIAL_REVISION,
            source_description=MIXED_TEXT,
            change_reason="different reason",
        ),
    ):
        with pytest.raises(CommerceOpsError) as body:
            service.update(changed, _editor(key="same-key", request_id="body-change"))
        assert body.value.details["reason"] == "duplicate_mutation_id"

    with pytest.raises(CommerceOpsError) as caught:
        service.update(command, _editor(key="same-key", request_id="request-3", actor="alice"))
    assert caught.value.details["reason"] == "duplicate_mutation_id"
    assert _scalar(runtime, "SELECT COUNT(*) FROM product_revisions WHERE product_key = ?", (PRODUCT_KEY,)) == 3


def test_stale_viewer_and_maintenance_reject_without_side_effect(tmp_path, monkeypatch) -> None:
    runtime, _, service = _runtime(tmp_path, monkeypatch)
    command = _source_command(expected_revision_id=INITIAL_REVISION, value=MIXED_TEXT)
    service.update(command, _editor(key="baseline"))
    latest = runtime.revision_metadata_repository.latest(PRODUCT_KEY)
    assert latest.revision_number == 3
    revision_count = _scalar(runtime, "SELECT COUNT(*) FROM product_revisions WHERE product_key = ?", (PRODUCT_KEY,))

    with pytest.raises(CommerceOpsError) as stale:
        service.update(command, _editor(key="stale-retry"))
    assert stale.value.details["reason"] == "revision_chain_mismatch"
    assert runtime.revision_metadata_repository.latest(PRODUCT_KEY) == latest
    assert _scalar(runtime, "SELECT COUNT(*) FROM product_revisions WHERE product_key = ?", (PRODUCT_KEY,)) == revision_count

    with pytest.raises(CommerceOpsError) as viewer:
        service.update(
            _source_command(expected_revision_id=latest.revision_id, value="viewer must fail"),
            _viewer(key="viewer-write"),
        )
    assert viewer.value.details["reason"] == "product_write_required"
    assert runtime.revision_metadata_repository.latest(PRODUCT_KEY) == latest

    read_only_runtime, _, read_only_service = _runtime(
        tmp_path / "maintenance", monkeypatch, enable_writes=False
    )
    before = read_only_runtime.revision_metadata_repository.latest(PRODUCT_KEY)
    with pytest.raises(CommerceOpsError) as maintenance:
        read_only_service.update(
            _source_command(expected_revision_id=INITIAL_REVISION, value="maintenance must fail"),
            _editor(key="maintenance-write"),
        )
    assert maintenance.value.details["reason"] == "maintenance_read_only"
    assert read_only_runtime.revision_metadata_repository.latest(PRODUCT_KEY) == before
    assert _scalar(read_only_runtime, "SELECT COUNT(*) FROM product_revisions WHERE product_key = ?", (PRODUCT_KEY,)) == 2


def test_real_pending_journal_recovery_completes_source_revision(tmp_path, monkeypatch) -> None:
    runtime, _, service = _runtime(tmp_path, monkeypatch)
    command = _source_command(expected_revision_id=INITIAL_REVISION, value="recovered 中文")
    original_finalize = runtime.mutation_unit_of_work.finalize_success
    state = {"armed": True}

    def fail_once(*args, **kwargs):
        if state["armed"]:
            state["armed"] = False
            raise CommerceOpsError("injected finalize failure", details={"reason": "injected_finalize"})
        return original_finalize(*args, **kwargs)

    monkeypatch.setattr(runtime.mutation_unit_of_work, "finalize_success", fail_once)
    with pytest.raises(CommerceOpsError) as failed:
        service.update(command, _editor(key="recovery-key"))
    assert failed.value.details["reason"] == "injected_finalize"
    mutation_id = _scalar(
        runtime,
        "SELECT mutation_id FROM mutation_journal WHERE status = 'pending'",
    )
    assert isinstance(mutation_id, str)
    assert runtime.revision_metadata_repository.latest(PRODUCT_KEY).revision_id == INITIAL_REVISION

    recovered = runtime.recovery_service.recover_one(mutation_id)
    assert recovered.status is MutationRecoveryStatus.COMPLETED
    assert _scalar(
        runtime,
        "SELECT COUNT(*) FROM mutation_journal WHERE mutation_id = ? AND status = 'completed'",
        (mutation_id,),
    ) == 1
    assert runtime.revision_metadata_repository.latest(PRODUCT_KEY).revision_number == 3
    assert service.get(PRODUCT_KEY, _editor(key="read-recovered")).source_description == "recovered 中文"

    replay = service.update(command, _editor(key="recovery-key", request_id="after-recovery"))
    assert replay.mutation.replayed is True
    assert _scalar(
        runtime,
        "SELECT COUNT(*) FROM audit_events WHERE object_type = 'mutation'",
    ) == 1


def test_intake_apply_clears_input_but_first_snapshot_keeps_mixed_source_text(
    tmp_path,
) -> None:
    # 复用已有真实 Intake Apply 栈、review seed 和 Mutation recovery fixture，避免把
    # Intake 编译/清理语义复制到 source_description 测试中。
    from test_intake_apply_integration import _Stack, _command, seed_review

    stack = _Stack(tmp_path)
    session = seed_review(stack)
    from commerce_ops.application.intake import IntakeSessionStatus

    result = stack.service().execute(_command(session))
    assert result.status.value == "applied"
    stored = stack.sessions.get(session.session_id)
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is None
    snapshot = stack.files.get("calzas-rojas", "rev-9001")
    assert snapshot is not None
    product = product_from_json(snapshot.product_json.decode("utf-8"))
    assert product.source_description == "input 原文 es-CL\nsegunda línea"
