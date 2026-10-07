from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from commerce_ops.application.channel.size_grid_management import SizeGridManagement
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import (
    ConfigurationError, ConflictError, IdempotencyConflictError, InvalidStateError,
    NotFoundError, PermissionDeniedError,
)
from commerce_ops.application.system import MaintenanceWriteGate
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.size_grid_management import SQLiteSizeGridManagementStore
from commerce_ops.infrastructure.system import SQLiteSystemStateAuditRepository, SQLiteSystemStateRepository
from commerce_ops.application.channel.size_grid_management import _attribute_values_match, _rows_match
from mercado_ops.adapters.v2 import ChannelError as MercadoChannelError
from mercado_ops.adapters.v2 import ChannelFailureKind as MercadoChannelFailureKind
from mercado_ops.adapters.v2 import UncertainTransportError as MercadoUncertainTransportError
from mercado_ops.adapters.v2 import UncertainReasonKind as MercadoUncertainReasonKind


@dataclass(frozen=True)
class Account:
    channel_account_key: str


class Accounts:
    def get_account(self, key: str):
        return Account(key) if key in {"acct-a", "acct-b"} else None


class AdapterFailure(Exception):
    def __init__(self, document):
        super().__init__("synthetic secret-bearing adapter message")
        self.document = document

    def to_public(self):
        return self.document


class Gate:
    def __init__(self):
        self.allowed = True
        self.calls = []
        self.transaction_calls = []

    def require_write_allowed(self, context, operation):
        self.calls.append(operation)
        if not self.allowed:
            raise PermissionDeniedError("maintenance read only", details={"reason": "maintenance_read_only"})

    def require_write_allowed_in_transaction(self, context, operation, connection):
        assert connection.in_transaction
        self.transaction_calls.append(operation)
        self.require_write_allowed(context, operation)


class FakeAdapter:
    def __init__(self, *, fail_create=False):
        self.fail_create = fail_create
        self.fail_rename_after_write = False
        self.create_calls = 0
        self.schema_calls = 0
        self.discover_calls = []
        self.grids = []

    def size_grid_schema(self, account, category_id, *, template_attributes):
        self.schema_calls += 1
        return {
            "category_id": category_id, "domain_id": "MLC-TSHIRTS", "site_id": "MLC",
            "enabled": True, "required": True, "supported": True, "unsupported_reason": None,
            "missing_template_attribute_ids": [],
            "template_attributes": [{"id": "GENDER", "name": "Género", "value_type": "list",
                                     "required": True, "read_only": False,
                                     "values": [{"id": "female", "name": "Mujer"}],
                                     "units": [], "supported_measure_types": [],
                                     "description_zh": "选择官方值"}],
            "filter_fields": [], "row_fields": [
                {"id": "SIZE", "name": "Talla", "value_type": "string", "required": True,
                 "read_only": False, "values": [], "units": [],
                 "supported_measure_types": [], "description_zh": "尺码"},
                {"id": "FILTRABLE_SIZE", "name": "Talla filtrable", "value_type": "list",
                 "required": True, "read_only": False,
                 "values": [{"id": "size-s", "name": "S"}], "units": [],
                 "supported_measure_types": [], "description_zh": "官方尺码"},
                {"id": "CHEST_FROM", "name": "Pecho", "value_type": "number_unit", "required": True,
                 "read_only": False, "values": [], "units": ["cm"],
                 "supported_measure_types": ["BODY_MEASURE"], "description_zh": "胸围"},
            ], "supported_measure_types": ["BODY_MEASURE"],
        }

    def discover_size_grids(self, account, category_id, *, grid_id=None, template_attributes=None):
        self.discover_calls.append({"grid_id": grid_id, "template_attributes": template_attributes})
        values = [grid for grid in self.grids if grid_id is None or grid["grid_id"] == grid_id]
        values = [{key: value for key, value in grid.items() if key != "category_id"} for grid in values]
        return {"category_id": category_id, "grids": values, "retrieved_at": "2026-10-06T00:00:00+00:00"}

    def preview_size_grid(self, account, category_id, *, name, template_attributes, rows, measure_type):
        payload = {
            "names": {"MLC": name}, "domain_id": "TSHIRTS", "site_id": "MLC",
            "attributes": [{"id": "GENDER", "values": [{"id": "female", "name": "Mujer", "struct": None}]}],
            "rows": [{"attributes": [
                {"id": "SIZE", "values": [{"id": "S", "name": "S", "struct": None}]},
                {"id": "FILTRABLE_SIZE", "values": [{"id": "size-s", "name": "S", "struct": None}]},
                {"id": "CHEST_FROM", "values": [{"id": "CHEST_FROM", "name": "82 cm", "struct": {"number": 82, "unit": "cm"}}]},
            ]}],
        }
        return {"valid": True, "payload": payload, "name": name, "domain_id": "MLC-TSHIRTS",
                "category_id": category_id, "seller_id": "seller-a", "site_id": "MLC",
                "measure_type": measure_type, "errors": [], "warnings": []}

    def create_size_grid(self, account, preview):
        self.create_calls += 1
        grid = {"grid_id": "grid-1", "name": "Tallas tienda", "domain_id": "TSHIRTS", "site_id": "MLC",
                "category_id": "MLC158467", "seller_id": "seller-a", "type": "SPECIFIC",
                "measure_type": "BODY_MEASURE",
                "filters": {"GENDER": [{"id": "female", "name": "Mujer", "struct": None}]},
                "rows": [{"row_id": "grid-1:1", "size": "S",
                          "filtrable_size": [{"id": "size-s", "name": "S", "struct": None}],
                          "measurements": {"CHEST_FROM": [{"id": "CHEST_FROM", "name": "82 cm",
                                                               "struct": {"number": 82, "unit": "cm"}}]}}]}
        self.grids = [grid]
        if self.fail_create:
            raise TimeoutError("synthetic lost response")
        return grid

    def rename_size_grid(self, account, grid_id, *, name):
        grid = next(grid for grid in self.grids if grid["grid_id"] == grid_id)
        grid["name"] = name
        result = {key: value for key, value in grid.items() if key != "category_id"}
        if self.fail_rename_after_write:
            self.fail_rename_after_write = False
            raise TimeoutError("synthetic lost rename response")
        return result


class FailingSchemaAdapter(FakeAdapter):
    def __init__(self, failure):
        super().__init__()
        self.failure = failure

    def size_grid_schema(self, account, category_id, *, template_attributes):
        raise self.failure


class UncertainCreateAdapter(FakeAdapter):
    def create_size_grid(self, account, preview):
        self.create_calls += 1
        raise MercadoUncertainTransportError(
            MercadoUncertainReasonKind.TIMEOUT,
            "synthetic response lost",
            method="POST",
            endpoint="catalog/charts",
        )


class OwnerRejectingAdapter(FakeAdapter):
    def discover_size_grids(self, account, category_id, *, grid_id=None, template_attributes=None):
        self.discover_calls.append({"grid_id": grid_id, "template_attributes": template_attributes})
        raise MercadoChannelError(
            MercadoChannelFailureKind.LISTING,
            "size grid ownership could not be verified",
            code="size_grid_owner_mismatch",
        )


class RejectedCreateAdapter(FakeAdapter):
    def create_size_grid(self, account, preview):
        self.create_calls += 1
        raise MercadoChannelError(
            MercadoChannelFailureKind.LISTING,
            "safe adapter rejection",
            code="size_grid_rejected",
            details={"http_status": 422},
        )


def setup(tmp_path, *, role=Role.PUBLISHER, adapter=None):
    database = SQLiteDatabase(tmp_path / "size-grid.sqlite")
    database.migrate()
    gate = Gate()
    store = SQLiteSizeGridManagementStore(database, gate)
    adapter = adapter or FakeAdapter()
    service = SizeGridManagement(adapter, store, Accounts(), gate,
                                 id_factory=iter([f"id-{i}" for i in range(1, 40)]).__next__)
    caps = capabilities_for_role(role)
    def context(key, *, actor="user:test"):
        return ExecutionContext(actor=actor, source=Source.WEB, capabilities=caps, idempotency_key=key)
    return database, store, gate, adapter, service, context


def create_draft(service, context):
    return service.create_draft(context("draft-key"), account_key="acct-a", category_id="MLC158467",
        name="Tallas tienda", template_attributes={"GENDER": "female"},
        rows=[{"SIZE": "S", "FILTRABLE_SIZE": ["size-s"], "CHEST_FROM": {"value": 82, "unit": "cm"}}],
        measure_type="BODY_MEASURE")


@pytest.mark.parametrize(
    ("document", "error_type", "reason", "http_status"),
    [
        ({"kind": "authentication", "message": "ignored", "details": {"http_status": 401}}, ConfigurationError, "credential_unavailable", 401),
        ({"kind": "authentication", "message": "ignored", "details": {"http_status": 403}}, ConfigurationError, "credential_unavailable", 403),
        ({"kind": "rate_limit", "message": "ignored", "details": {"http_status": 429}}, InvalidStateError, "rate_limited", 429),
        ({"reason": "timeout", "message": "ignored"}, InvalidStateError, "channel_unavailable", None),
    ],
)
def test_adapter_failures_become_safe_platform_errors(tmp_path, document, error_type, reason, http_status):
    adapter = FailingSchemaAdapter(AdapterFailure(document))
    _, _, _, _, service, context = setup(tmp_path, adapter=adapter)

    with pytest.raises(error_type) as caught:
        service.schema(context("schema-key"), "acct-a", "MLC158467")

    assert caught.value.details["reason"] == reason
    if http_status is not None:
        assert caught.value.details["http_status"] == http_status
    if reason == "credential_unavailable":
        assert str(caught.value) == "无法使用渠道授权，请检查店铺连接后重试"
    assert "synthetic secret-bearing" not in str(caught.value)
    assert "message" not in caught.value.details


def test_real_mercado_channel_error_is_converted_at_application_boundary(tmp_path):
    failure = MercadoChannelError(
        MercadoChannelFailureKind.AUTHENTICATION,
        "safe adapter message",
        code="credential_rejected",
        details={"http_status": 401},
    )
    _, _, _, _, service, context = setup(tmp_path, adapter=FailingSchemaAdapter(failure))

    with pytest.raises(ConfigurationError) as caught:
        service.schema(context("actual-channel-error"), "acct-a", "MLC158467")

    assert caught.value.details["http_status"] == 401
    assert caught.value.details["reason"] == "credential_unavailable"
    assert "safe adapter message" not in str(caught.value)


def test_draft_preview_are_cas_idempotent_and_audited_in_same_database(tmp_path):
    database, store, _gate, _adapter, service, context = setup(tmp_path)
    draft = create_draft(service, context)
    replay = create_draft(service, context)
    assert draft["draft_id"] == replay["draft_id"] and draft["version"] == 1
    preview_result = service.preview(context("preview-key"), draft["draft_id"], expected_version=1)
    assert preview_result["preview"]["valid"] is True
    assert preview_result["draft"]["version"] == 1
    replay_preview = service.preview(context("preview-key"), draft["draft_id"], expected_version=1)
    assert replay_preview["preview"]["preview_id"] == preview_result["preview"]["preview_id"]
    with pytest.raises(ConflictError):
        service.patch_draft(context("patch-key"), draft["draft_id"], expected_version=7, changes={"name": "new"})
    updated = service.patch_draft(context("patch-key"), draft["draft_id"], expected_version=1, changes={"name": "Nuevo"})
    assert updated["version"] == 2 and updated["preview"] is None
    conn = database.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM audit_events WHERE action LIKE 'size_grid.%'").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM size_grid_local_idempotency").fetchone()[0] == 3
    finally:
        conn.close()


def test_publish_claim_is_one_shot_and_reconcile_requires_complete_account_scoped_match(tmp_path):
    _, store, _, adapter, service, context = setup(tmp_path, adapter=FakeAdapter(fail_create=True))
    draft = create_draft(service, context)
    preview = service.preview(context("preview-key"), draft["draft_id"], expected_version=1)["preview"]
    operation = service.publish(context("publish-key"), draft["draft_id"], expected_version=1,
                                preview_id=preview["preview_id"])
    assert operation["status"] == "unknown" and adapter.create_calls == 1
    replay = service.publish(context("publish-key"), draft["draft_id"], expected_version=1,
                             preview_id=preview["preview_id"])
    assert replay["operation_id"] == operation["operation_id"] and adapter.create_calls == 1
    with pytest.raises(ConflictError):
        service.publish(context("different-key"), draft["draft_id"], expected_version=1,
                        preview_id=preview["preview_id"])
    reconciled = service.reconcile(context("reconcile-key"), operation["operation_id"],
                                   expected_version=operation["version"])
    assert reconciled["status"] == "succeeded", reconciled.get("error")


def test_converted_transport_failure_stays_unknown_and_is_not_retried(tmp_path):
    adapter = UncertainCreateAdapter()
    _, _, _, _, service, context = setup(tmp_path, adapter=adapter)
    draft = create_draft(service, context)
    preview = service.preview(context("preview-key"), draft["draft_id"], expected_version=1)["preview"]

    operation = service.publish(context("publish-key"), draft["draft_id"], expected_version=1,
                                preview_id=preview["preview_id"])
    replay = service.publish(context("publish-key"), draft["draft_id"], expected_version=1,
                             preview_id=preview["preview_id"])

    assert operation["status"] == "unknown"
    assert replay["operation_id"] == operation["operation_id"]
    assert adapter.create_calls == 1


def test_explicit_channel_rejection_stays_failed_with_no_retry(tmp_path):
    adapter = RejectedCreateAdapter()
    _, _, _, _, service, context = setup(tmp_path, adapter=adapter)
    draft = create_draft(service, context)
    preview = service.preview(context("preview-key"), draft["draft_id"], expected_version=1)["preview"]

    operation = service.publish(context("publish-key"), draft["draft_id"], expected_version=1,
                                preview_id=preview["preview_id"])
    replay = service.publish(context("publish-key"), draft["draft_id"], expected_version=1,
                             preview_id=preview["preview_id"])

    assert operation["status"] == "failed"
    assert replay["operation_id"] == operation["operation_id"]
    assert adapter.create_calls == 1


def test_operation_idempotency_is_bound_to_actor_and_draft_and_replay_skips_remote_schema(tmp_path):
    _db, _store, _gate, adapter, service, context = setup(tmp_path, adapter=FakeAdapter())
    first = create_draft(service, context)
    preview = service.preview(context("preview-one"), first["draft_id"], expected_version=1)["preview"]
    result = service.publish(context("shared-publish"), first["draft_id"], expected_version=1,
                             preview_id=preview["preview_id"])
    assert result["status"] == "succeeded"
    calls = adapter.schema_calls
    replay = service.publish(context("shared-publish"), first["draft_id"], expected_version=1,
                             preview_id=preview["preview_id"])
    assert replay["operation_id"] == result["operation_id"]
    assert adapter.schema_calls == calls

    second = service.create_draft(context("draft-two"), account_key="acct-b", category_id="MLC158467",
        name="Tallas tienda", template_attributes={"GENDER": "female"},
        rows=[{"SIZE": "S", "FILTRABLE_SIZE": ["size-s"], "CHEST_FROM": {"value": 82, "unit": "cm"}}],
        measure_type="BODY_MEASURE")
    second_preview = service.preview(context("preview-two"), second["draft_id"], expected_version=1)["preview"]
    with pytest.raises(IdempotencyConflictError):
        service.publish(context("shared-publish"), second["draft_id"], expected_version=1,
                        preview_id=second_preview["preview_id"])


def test_publish_rejects_maintenance_before_claim_and_cross_account_missing(tmp_path):
    _db, store, gate, adapter, service, context = setup(tmp_path)
    draft = create_draft(service, context)
    preview = service.preview(context("preview-key"), draft["draft_id"], expected_version=1)["preview"]
    gate.allowed = False
    with pytest.raises(PermissionDeniedError):
        service.publish(context("publish-key"), draft["draft_id"], expected_version=1,
                        preview_id=preview["preview_id"])
    assert adapter.create_calls == 0
    assert store.list_managed("acct-b", "MLC158467") == []
    with pytest.raises(NotFoundError):
        service.get_grid(context("read-key"), "unknown-account", "MLC158467", "grid-1")

def test_same_idempotency_key_with_different_local_request_conflicts(tmp_path):
    _db, _store, _gate, _adapter, service, context = setup(tmp_path)
    create_draft(service, context)
    with pytest.raises(IdempotencyConflictError):
        service.create_draft(context("draft-key"), account_key="acct-a", category_id="MLC158467",
            name="Different", template_attributes={"GENDER": "female"}, rows=[{"SIZE": "M"}],
            measure_type="BODY_MEASURE")


def test_transactional_gate_uses_locked_state_and_fails_closed(tmp_path):
    database = SQLiteDatabase(tmp_path / "gate.sqlite")
    database.migrate()
    state_repository = SQLiteSystemStateRepository(database)
    gate = MaintenanceWriteGate(
        system_state_repository=state_repository,
        state_audit_repository=SQLiteSystemStateAuditRepository(database),
        audit_repository=SQLiteAuditEventRepository(database),
    )
    actor = ExecutionContext(actor="admin:test", source=Source.CLI,
                             capabilities=capabilities_for_role(Role.ADMIN))

    conn = database.connect()
    try:
        with database.transaction(conn):
            with pytest.raises(PermissionDeniedError):
                gate.require_write_allowed_in_transaction(actor, "size_grid.publish", conn)
    finally:
        conn.close()

    # Corrupt/unknown persisted modes fail closed through both entry points.
    conn = database.connect()
    try:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        with database.transaction(conn):
            conn.execute("INSERT INTO system_state(id, mode) VALUES (1, 'unknown-mode')")
    finally:
        conn.close()
    conn = database.connect()
    try:
        with database.transaction(conn):
            with pytest.raises(ConfigurationError):
                gate.require_write_allowed_in_transaction(actor, "size_grid.publish", conn)
    finally:
        conn.close()
    with pytest.raises(ConfigurationError):
        gate.require_write_allowed(actor, "size_grid.publish")


def test_viewer_can_read_schema_and_search_without_draft_rights(tmp_path):
    _database, _store, _gate, _adapter, service, _context = setup(tmp_path, role=Role.VIEWER)
    viewer = ExecutionContext(actor="viewer:test", source=Source.WEB,
                              capabilities=capabilities_for_role(Role.VIEWER))
    assert service.schema(viewer, "acct-a", "MLC158467")["supported"] is True
    assert service.discover(viewer, "acct-a", "MLC158467")["grids"] == []
    with pytest.raises(PermissionDeniedError):
        service.create_draft(viewer, account_key="acct-a", category_id="MLC158467",
            name="Denied", template_attributes={"GENDER": "female"}, rows=[{"SIZE": "S"}],
            measure_type="BODY_MEASURE")


def test_reconcile_matching_ignores_official_value_order_and_display_normalization():
    expected = [{"size": "S", "filtrable_size": [{"id": "official-s", "name": "S"}],
                 "measurements": {"CHEST_FROM": [{"id": "CHEST_FROM", "name": "82 cm",
                    "struct": {"number": 82, "unit": "cm"}}]}}]
    observed = [{"size": "M", "filtrable_size": [{"id": "official-m", "name": "M", "struct": None}],
                 "measurements": {"CHEST_FROM": [{"id": "CHEST_FROM", "name": "82.0 centimetros",
                    "struct": {"number": 82.0, "unit": "cm"}}]}},
                {"size": "S", "filtrable_size": [{"name": "Small", "id": "official-s", "struct": None}],
                 "measurements": {"CHEST_FROM": [{"id": "CHEST_FROM", "name": "82,00 cm",
                    "struct": {"number": 82.0, "unit": "cm"}}]}}]
    expected_two = [expected[0], {"size": "M", "filtrable_size": [{"id": "official-m", "name": "M"}],
                    "measurements": {"CHEST_FROM": [{"id": "CHEST_FROM", "struct": {"number": 82, "unit": "cm"}}]}}]
    assert _rows_match(expected_two, observed)
    assert _attribute_values_match({"GENDER": [{"id": "female", "name": "Mujer"}]},
                                   {"GENDER": [{"name": "Mujer", "id": "female", "struct": None}]})


def test_import_and_repeated_rename_use_the_same_category_aware_fingerprint(tmp_path):
    adapter = FakeAdapter()
    adapter.grids = [{"grid_id": "grid-1", "name": "Original", "domain_id": "TSHIRTS", "site_id": "MLC",
        "category_id": "MLC158467", "seller_id": "seller-a", "type": "SPECIFIC", "measure_type": "BODY_MEASURE",
        "filters": {"GENDER": [{"id": "female", "name": "Mujer", "struct": None}]},
        "rows": [{"row_id": "grid-1:1", "size": "S", "filtrable_size": [{"id": "size-s", "name": "S", "struct": None}],
                  "measurements": {"CHEST_FROM": [{"id": "CHEST_FROM", "name": "82 cm",
                     "struct": {"number": 82, "unit": "cm"}}]}}]}]
    _db, store, _gate, _adapter, service, context = setup(tmp_path, adapter=adapter)
    managed = service.import_managed(context("import"), "acct-a", "MLC158467", "grid-1")
    assert adapter.discover_calls[0] == {"grid_id": "grid-1", "template_attributes": {}}
    remote = service.get_grid(context("remote-1"), "acct-a", "MLC158467", "grid-1")
    assert remote["remote_fingerprint"] == managed["remote_fingerprint"]
    adapter.fail_rename_after_write = True
    first = service.rename(context("rename-one"), "acct-a", "MLC158467", "grid-1",
        new_name="Primer nombre", expected_remote_fingerprint=remote["remote_fingerprint"])
    assert first["status"] == "unknown"
    reconciled = service.reconcile(context("reconcile-one"), first["operation_id"], expected_version=first["version"])
    assert reconciled["status"] == "succeeded"
    replay = service.rename(context("rename-one"), "acct-a", "MLC158467", "grid-1",
        new_name="Primer nombre", expected_remote_fingerprint=remote["remote_fingerprint"])
    assert replay["operation_id"] == reconciled["operation_id"]
    after_first = service.get_grid(context("remote-2"), "acct-a", "MLC158467", "grid-1")
    assert after_first["remote_fingerprint"] == store.get_managed("acct-a", "grid-1")["remote_fingerprint"]
    second = service.rename(context("rename-two"), "acct-a", "MLC158467", "grid-1",
        new_name="Segundo nombre", expected_remote_fingerprint=after_first["remote_fingerprint"])
    assert second["status"] == "succeeded"
    after_second = service.get_grid(context("remote-3"), "acct-a", "MLC158467", "grid-1")
    assert after_second["name"] == "Segundo nombre"
    assert after_second["remote_fingerprint"] == store.get_managed("acct-a", "grid-1")["remote_fingerprint"]


def test_import_managed_rejects_adapter_owner_mismatch_without_writing(tmp_path):
    adapter = OwnerRejectingAdapter()
    _db, store, _gate, _adapter, service, context = setup(tmp_path, adapter=adapter)

    with pytest.raises(InvalidStateError):
        service.import_managed(context("foreign-import"), "acct-a", "MLC158467", "grid-foreign")

    assert adapter.discover_calls == [{"grid_id": "grid-foreign", "template_attributes": {}}]
    assert store.list_managed("acct-a", "MLC158467") == []


def test_import_managed_rejects_standard_chart_without_writing(tmp_path):
    adapter = FakeAdapter()
    adapter.grids = [{"grid_id": "grid-standard", "name": "Official", "domain_id": "TSHIRTS",
        "site_id": "MLC", "category_id": "MLC158467", "seller_id": "seller-a", "type": "STANDARD",
        "measure_type": None, "filters": {}, "rows": []}]
    _db, store, _gate, _adapter, service, context = setup(tmp_path, adapter=adapter)

    with pytest.raises(ConflictError) as caught:
        service.import_managed(context("standard-import"), "acct-a", "MLC158467", "grid-standard")

    assert caught.value.details["reason"] == "grid_not_manageable"
    assert adapter.discover_calls == [{"grid_id": "grid-standard", "template_attributes": {}}]
    assert store.list_managed("acct-a", "MLC158467") == []


def test_detail_related_plans_are_read_only_local_and_explicitly_incomplete(tmp_path):
    class Plans:
        calls = 0
        def list_plans_for_account(self, context, account_key):
            self.calls += 1
            return (
                SimpleNamespace(plan_id="plan-a", channel_account_key="acct-a", product_key="product-a",
                    content=SimpleNamespace(category_id="MLC158467", title="Camisa", description="secret",
                        attributes={"SIZE_GRID_ID": "grid-1"}), status=SimpleNamespace(value="draft")),
                SimpleNamespace(plan_id="plan-b", channel_account_key="acct-a", product_key="product-b",
                    content=SimpleNamespace(category_id="MLC158467", title="Otra", attributes={"SIZE_GRID_ID": "other"}),
                    status=SimpleNamespace(value="draft")),
            )
    plans = Plans()
    adapter = FakeAdapter()
    adapter.grids = [{"grid_id": "grid-1", "name": "Tallas", "domain_id": "TSHIRTS", "site_id": "MLC",
        "category_id": "MLC158467", "seller_id": "seller-a", "type": "SPECIFIC", "measure_type": "BODY_MEASURE",
        "filters": {}, "rows": []}]
    database = SQLiteDatabase(tmp_path / "related.sqlite")
    database.migrate()
    gate = Gate()
    store = SQLiteSizeGridManagementStore(database, gate)
    service = SizeGridManagement(adapter, store, Accounts(), gate, related_products=plans)
    viewer = ExecutionContext(actor="viewer:test", source=Source.WEB,
                              capabilities=capabilities_for_role(Role.VIEWER))
    grid = service.get_grid(viewer, "acct-a", "MLC158467", "grid-1", include_related_products=True)
    assert plans.calls == 1
    assert grid["related_products"] == {"items": [{"plan_id": "plan-a", "product_key": "product-a",
        "title": "Camisa", "status": "draft"}], "count": 1, "truncated": False,
        "completeness": "known_local_plan_references_only"}
    assert "description" not in grid["related_products"]["items"][0]
