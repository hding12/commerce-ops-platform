from __future__ import annotations

from commerce_ops.application.contracts.errors import ConflictError, PermissionDeniedError
from commerce_ops.application.channel.size_grid_management import SizeGridManagement

from test_size_grid_management_service import FakeAdapter, create_draft, setup


def _prepared_publish(service, context):
    draft = create_draft(service, context)
    preview = service.preview(context("preview-key"), draft["draft_id"], expected_version=1)["preview"]
    return draft, preview


def test_publish_claim_rejects_draft_changed_after_prevalidation(tmp_path):
    database, store, _gate, adapter, service, context = setup(tmp_path)
    draft, preview = _prepared_publish(service, context)
    claim = store.claim_operation
    claim_ids = []

    def change_before_claim(claim_context, **kwargs):
        claim_ids.append(kwargs["operation_id"])
        store.patch_draft(context("racing-edit"), draft["draft_id"], expected_version=1,
                          changes={"name": "Edited during publish"})
        return claim(claim_context, **kwargs)

    store.claim_operation = change_before_claim
    try:
        try:
            service.publish(context("publish-race"), draft["draft_id"], expected_version=1,
                            preview_id=preview["preview_id"])
        except ConflictError as exc:
            assert exc.details.get("reason") == "preview_or_draft_changed"
        else:
            raise AssertionError("claim must reject a draft changed after publish prevalidation")
    finally:
        store.claim_operation = claim

    assert len(claim_ids) == 1
    assert adapter.create_calls == 0
    assert service.get_draft(context("read-draft"), draft["draft_id"])["version"] == 2
    connection = database.connect()
    try:
        assert connection.execute("SELECT COUNT(*) FROM size_grid_operations").fetchone()[0] == 0
    finally:
        connection.close()


def test_publish_claim_rechecks_maintenance_mode_after_prevalidation(tmp_path):
    _database, store, gate, adapter, service, context = setup(tmp_path)
    draft, preview = _prepared_publish(service, context)
    claim = store.claim_operation

    def enable_maintenance(claim_context, **kwargs):
        gate.allowed = False
        return claim(claim_context, **kwargs)

    store.claim_operation = enable_maintenance
    try:
        try:
            service.publish(context("maintenance-race"), draft["draft_id"], expected_version=1,
                            preview_id=preview["preview_id"])
        except PermissionDeniedError as exc:
            assert exc.details.get("reason") == "maintenance_read_only"
        else:
            raise AssertionError("claim must recheck maintenance mode inside its transaction")
    finally:
        store.claim_operation = claim

    assert adapter.create_calls == 0
    assert store.list_managed("acct-a", "MLC158467") == []


def test_publish_schema_drift_blocks_outbound_create(tmp_path):
    _database, _store, _gate, adapter, service, context = setup(tmp_path)
    draft, preview = _prepared_publish(service, context)
    original_schema = adapter.size_grid_schema

    def changed_schema(account, category_id, *, template_attributes):
        schema = original_schema(account, category_id, template_attributes=template_attributes)
        schema["row_fields"][-1]["description_zh"] = "官方schema已更新"
        return schema

    adapter.size_grid_schema = changed_schema
    try:
        try:
            service.publish(context("schema-drift"), draft["draft_id"], expected_version=1,
                            preview_id=preview["preview_id"])
        except ConflictError as exc:
            assert exc.details.get("reason") == "schema_changed"
        else:
            raise AssertionError("schema drift must invalidate a saved preview")
    finally:
        adapter.size_grid_schema = original_schema

    assert adapter.create_calls == 0


def test_reconcile_same_name_with_different_measurements_or_filters_stays_unknown(tmp_path):
    _database, _store, _gate, adapter, service, context = setup(tmp_path, adapter=FakeAdapter(fail_create=True))
    draft, preview = _prepared_publish(service, context)
    operation = service.publish(context("publish-ambiguous"), draft["draft_id"], expected_version=1,
                                preview_id=preview["preview_id"])
    assert operation["status"] == "unknown"
    assert adapter.create_calls == 1

    observed = adapter.grids[0]
    observed["filters"] = {"GENDER": [{"id": "male", "name": "Hombre", "struct": None}]}
    observed["rows"][0]["measurements"]["CHEST_FROM"][0]["struct"]["number"] = 99
    reconciled = service.reconcile(context("reconcile-mismatch"), operation["operation_id"],
                                   expected_version=operation["version"])

    assert reconciled["status"] == "unknown"
    assert reconciled["error"]["code"] == "reconcile_inconclusive"
    assert adapter.create_calls == 1


class _ProcessInterrupted(BaseException):
    pass


def test_crash_after_durable_claim_can_be_reconciled_without_reposting(tmp_path):
    _database, store, _gate, adapter, service, context = setup(tmp_path)
    draft, preview = _prepared_publish(service, context)
    claim = store.claim_operation
    claim_ids = []

    def interrupt_after_claim(claim_context, **kwargs):
        result = claim(claim_context, **kwargs)
        claim_ids.append(kwargs["operation_id"])
        raise _ProcessInterrupted("synthetic process interruption after commit")

    store.claim_operation = interrupt_after_claim
    try:
        try:
            service.publish(context("publish-crash"), draft["draft_id"], expected_version=1,
                            preview_id=preview["preview_id"])
        except _ProcessInterrupted:
            pass
        else:
            raise AssertionError("synthetic crash should interrupt after the durable claim")
    finally:
        store.claim_operation = claim

    assert len(claim_ids) == 1
    pending = service.get_operation(context("read-pending"), claim_ids[0])
    assert pending["status"] == "pending" and pending["version"] == 1
    assert adapter.create_calls == 0

    replay = service.publish(context("publish-crash"), draft["draft_id"], expected_version=1,
                             preview_id=preview["preview_id"])
    assert replay["operation_id"] == claim_ids[0] and replay["status"] == "pending"
    assert adapter.create_calls == 0

    checked = service.reconcile(context("reconcile-after-crash"), claim_ids[0],
                                expected_version=pending["version"])
    assert checked["status"] == "unknown"
    assert checked["version"] == 2
    assert adapter.create_calls == 0
