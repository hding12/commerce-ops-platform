"""Synthetic Runtime and Web API integration tests for size measurement facts."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts import PermissionDeniedError
from commerce_ops.application.contracts.errors import CommerceOpsError
from commerce_ops.application.product.size_measurements import SizeMeasurementsCommand
from commerce_ops.application.system.write_gate import WriteEnablePreconditions
from support.product_catalog_browser_fixture import build_fixture_runtime


UTC = timezone.utc
PRODUCT_KEY = "calzas-rojas"


def _editor(*, key: str, request_id: str = "measurements-request") -> ExecutionContext:
    return ExecutionContext(
        actor="bob",
        source=Source.WEB,
        capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}),
        request_id=request_id,
        idempotency_key=key,
    )


def _admin() -> ExecutionContext:
    return ExecutionContext(actor="dana", source=Source.CLI, capabilities=frozenset(Capability))


def _enable_writes(runtime) -> None:
    runtime.maintenance_gate.enable_writes(
        _admin(),
        reason="synthetic size measurements integration test",
        event_id="evt-size-measurements-enable",
        occurred_at=datetime(2026, 9, 22, 8, 0, tzinfo=UTC),
        preconditions=WriteEnablePreconditions(
            migration_complete=True,
            migration_report_sha256="ab" * 32,
            schema_current=True,
            data_root_verified=True,
            write_lock_verified=True,
        ),
    )


def _runtime(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    root = tmp_path / "size-measurements-fixture"
    runtime, app = build_fixture_runtime(data_root=str(root))
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(root / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(root / "secrets"))
    _enable_writes(runtime)
    return runtime, app, app.state.size_measurements


def _headers(app, *, actor: str, key: str) -> dict[str, str]:
    return {
        "X-Authenticated-User": actor,
        "Origin": "http://testserver",
        "X-CSRF-Token": app.state.csrf.issue(actor=actor, host="testserver"),
        "Idempotency-Key": key,
    }


def _count_revisions(runtime) -> int:
    connection = runtime.database.connect()
    try:
        return int(connection.execute(
            "SELECT COUNT(*) FROM product_revisions WHERE product_key = ?", (PRODUCT_KEY,),
        ).fetchone()[0])
    finally:
        connection.close()


def _count_mutation_audits(runtime) -> int:
    connection = runtime.database.connect()
    try:
        return int(connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE object_type = 'mutation'",
        ).fetchone()[0])
    finally:
        connection.close()


def _record(sku: str) -> dict[str, object]:
    return {
        "record_key": "chest-s",
        "sku_refs": [sku],
        "size_label": "S",
        "measurement_type": "garment",
        "values": [{
            "dimension": "chest",
            "label_es": "Contorno de pecho",
            "unit": "cm",
            "minimum": "48",
            "maximum": "50",
        }],
    }


def test_api_reads_safe_sku_options_saves_revision_and_replays_idempotently(tmp_path, monkeypatch):
    runtime, app, service = _runtime(tmp_path, monkeypatch)
    api = TestClient(app)
    path = f"/api/v1/products/{PRODUCT_KEY}/size-measurements"
    before = api.get(path, headers={"X-Authenticated-User": "bob"})
    assert before.status_code == 200
    initial = before.json()["data"]
    assert initial["records"] == []
    assert initial["revision_id"] == "rev-calzas-2"
    active_options = [item for item in initial["sku_options"] if item["active"]]
    assert active_options
    chosen_sku = active_options[0]["internal_sku"]
    assert set(active_options[0]) == {"internal_sku", "style_name", "variant_key", "dimensions", "active"}

    payload = {
        "expected_revision_id": initial["revision_id"],
        "records": [{
            **_record(chosen_sku),
            "source": {
                "channel": "mercado_libre", "grid_id": "grid-123", "row_id": "12345:1",
                "original_size_label": "Talla S", "imported_at": "2026-10-17T12:30:00-03:00",
            },
        }],
        "change_reason": "补充经用户确认的成衣测量值",
    }
    count_before = _count_revisions(runtime)
    audits_before = _count_mutation_audits(runtime)
    response = api.post(path, headers=_headers(app, actor="bob", key="measurements-save"), json=payload)
    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert result["records"] == payload["records"]
    assert result["revision_id"] != initial["revision_id"]
    assert result["replayed"] is False
    assert _count_revisions(runtime) == count_before + 1
    assert _count_mutation_audits(runtime) == audits_before + 1
    saved_snapshot = runtime.revision_files.get(PRODUCT_KEY, result["revision_id"])
    assert saved_snapshot is not None
    from core.v2 import product_from_json
    saved_product = product_from_json(saved_snapshot.product_json.decode("utf-8"))
    assert saved_product.size_measurements
    assert service.get(PRODUCT_KEY, _editor(key="read-after")).to_public()["records"] == payload["records"]

    # Reuse the exact API identity/body: role-resolved capabilities remain the
    # same while request_id is refreshed by middleware and normalized by service.
    replay = api.post(path, headers=_headers(app, actor="bob", key="measurements-save"), json=payload)
    assert replay.status_code == 200
    assert replay.json()["data"]["replayed"] is True
    assert replay.json()["data"]["revision_id"] == result["revision_id"]
    assert _count_revisions(runtime) == count_before + 1
    assert _count_mutation_audits(runtime) == audits_before + 1
    with pytest.raises(CommerceOpsError):
        service.update(
            SizeMeasurementsCommand(
                product_key=PRODUCT_KEY,
                expected_revision_id=initial["revision_id"],
                records=[{**_record(chosen_sku), "values": [{
                    "dimension": "chest", "label_es": "Contorno de pecho", "unit": "cm",
                    "minimum": "48", "maximum": "51",
                }]}],
                change_reason=payload["change_reason"],
            ),
            _editor(key="measurements-save"),
        )
    assert _count_revisions(runtime) == count_before + 1


def test_permissions_unknown_sku_conflict_and_strict_payload_have_no_side_effect(tmp_path, monkeypatch):
    runtime, app, _service = _runtime(tmp_path, monkeypatch)
    api = TestClient(app)
    path = f"/api/v1/products/{PRODUCT_KEY}/size-measurements"
    initial = api.get(path, headers={"X-Authenticated-User": "bob"}).json()["data"]
    viewer_get = api.get(path, headers={"X-Authenticated-User": "alice"})
    assert viewer_get.status_code == 200
    count_before = _count_revisions(runtime)

    viewer = api.post(
        path,
        headers=_headers(app, actor="alice", key="measurements-viewer"),
        json={"expected_revision_id": initial["revision_id"], "records": [], "change_reason": "viewer"},
    )
    assert viewer.status_code == 403

    other_product_options = [
        item for item in _service.get("zapatilla-sin-imagen", _editor(key="other-product-read")).sku_options
        if item["active"]
    ]
    unknown_sku = other_product_options[0]["internal_sku"]
    unknown = api.post(
        path,
        headers=_headers(app, actor="bob", key="measurements-unknown"),
        json={"expected_revision_id": initial["revision_id"], "records": [_record(unknown_sku)], "change_reason": "test"},
    )
    assert unknown.status_code == 400
    assert unknown.json()["error"]["details"]["reason"] == "sku_not_active_for_product"
    assert unknown_sku not in unknown.text

    tampered = api.post(
        path,
        headers=_headers(app, actor="bob", key="measurements-extra"),
        json={"expected_revision_id": initial["revision_id"], "records": [], "change_reason": "test", "source_description": "forbidden"},
    )
    assert tampered.status_code == 400
    assert tampered.json()["error"]["details"]["reason"] == "unknown_field"
    assert _count_revisions(runtime) == count_before


def test_product_write_without_read_is_denied(tmp_path, monkeypatch):
    _runtime_obj, _app, service = _runtime(tmp_path, monkeypatch)
    context = ExecutionContext(
        actor="bob", source=Source.WEB,
        capabilities=frozenset({Capability.PRODUCT_WRITE}),
        request_id="write-without-read", idempotency_key="write-without-read",
    )
    revision_id = service.get(PRODUCT_KEY, _editor(key="read-first")).revision_id
    command = SizeMeasurementsCommand(
        product_key=PRODUCT_KEY, expected_revision_id=revision_id,
        records=[], change_reason="test",
    )
    with pytest.raises(PermissionDeniedError):
        service.update(command, context)


def test_maintenance_gate_and_stale_revision_reject_without_writes(tmp_path, monkeypatch):
    # A second synthetic Runtime keeps the write gate in its default read-only mode.
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    root = tmp_path / "size-measurements-readonly-fixture"
    runtime, app = build_fixture_runtime(data_root=str(root))
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(root / "data"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(root / "secrets"))
    service = app.state.size_measurements
    initial = service.get(PRODUCT_KEY, _editor(key="initial-read")).revision_id
    command = SizeMeasurementsCommand(
        product_key=PRODUCT_KEY, expected_revision_id=initial, records=[], change_reason="test",
    )
    with pytest.raises(CommerceOpsError):
        service.update(command, _editor(key="readonly-write"))
    assert _count_revisions(runtime) == 2

    _enable_writes(runtime)
    # Create one legitimate Revision, then prove the old view cannot overwrite it.
    options = [item for item in service.get(PRODUCT_KEY, _editor(key="sku-read")).sku_options if item["active"]]
    service.update(
        SizeMeasurementsCommand(
            product_key=PRODUCT_KEY, expected_revision_id=initial,
            records=[_record(options[0]["internal_sku"])], change_reason="update",
        ),
        _editor(key="first-update"),
    )
    with pytest.raises(CommerceOpsError):
        service.update(command, _editor(key="stale-update"))
    assert _count_revisions(runtime) == 3
