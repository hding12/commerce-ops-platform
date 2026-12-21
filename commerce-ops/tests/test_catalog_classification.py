from types import SimpleNamespace

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, IdempotencyConflictError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.product.catalog import CatalogClassificationProduct
from commerce_ops.application.product.catalog_classification import CatalogClassificationService
from commerce_ops.infrastructure.sqlite.catalog_classification import SQLiteCatalogClassificationStore
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase


class Gate:
    def __init__(self): self.calls = 0
    def require_write_allowed(self, context, operation): self.calls += 1


class DenyGate(Gate):
    def require_write_allowed(self, context, operation):
        self.calls += 1
        raise PermissionDeniedError("maintenance", details={"reason": "maintenance_read_only"})


class FlipGate(Gate):
    def require_write_allowed(self, context, operation):
        self.calls += 1
        if self.calls == 2:
            raise PermissionDeniedError("maintenance", details={"reason": "maintenance_read_only"})


class Lock:
    def __enter__(self): return self
    def __exit__(self, *args): return False


class Products:
    def list_products(self, context):
        return SimpleNamespace(items=(SimpleNamespace(product_key="p1", name="Mat"),))


def _service(tmp_path, gate=None):
    db = SQLiteDatabase(tmp_path / "catalog.db")
    db.migrate()
    return CatalogClassificationService(store=SQLiteCatalogClassificationStore(db), gate=gate or Gate(), write_lock=Lock(), product_catalog=Products())


def test_service_projection_and_manual_null(tmp_path):
    service = _service(tmp_path)
    read = ExecutionContext(actor="viewer", source=Source.WEB, capabilities=frozenset({Capability.READ}))
    read_data = service.list_classifications(read)
    assert read_data
    assert read_data["items"][0]["classification_version"] == 0
    editor = ExecutionContext(actor="editor", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}), idempotency_key="assign-1")
    result = service.apply_classifications(updates=[{"product_key": "p1", "category_id": None, "expected_version": 0}], change_reason="manual review", context=editor)
    assert result["items"][0]["classification_source"] == "manual"
    assert result["items"][0]["needs_refinement"] is True


def test_classification_read_uses_minimal_product_projection(tmp_path):
    service = _service(tmp_path)
    calls = {"minimal": 0, "full": 0}
    def minimal(context):
        calls["minimal"] += 1
        return (CatalogClassificationProduct("p1", "Mat", None),)
    def full(context):
        calls["full"] += 1
        raise AssertionError("full catalog projection must not be used")
    service._products.list_classification_products = minimal
    service._products.list_products = full
    context = ExecutionContext(actor="viewer", source=Source.WEB, capabilities=frozenset({Capability.READ}))
    assert service.list_classifications(context)["items"][0]["product_key"] == "p1"
    assert calls == {"minimal": 1, "full": 0}


def test_assigned_products_skip_revision_body_and_unassigned_reads_current_identity(tmp_path):
    service = _service(tmp_path)
    class Assigned:
        def to_public(self):
            return {"product_key": "p1", "category_id": "cat", "category_path": ["cat"], "classification_source": "manual", "classification_version": 1, "needs_refinement": False}
    class Store:
        def snapshot(self, keys=()):
            return 3, (), {"p1": Assigned()}
    service._store = Store()
    identity = SimpleNamespace(product_key="p1", revision_id="r1")
    calls = []
    service._products = SimpleNamespace(
        list_classification_identities=lambda context: (identity,),
        get_classification_product=lambda metadata, context: calls.append(metadata),
    )
    context = ExecutionContext(actor="viewer", source=Source.WEB, capabilities=frozenset({Capability.READ}))
    assert service.list_classifications(context)["items"][0]["classification_source"] == "manual"
    assert calls == []

    class Store2:
        def snapshot(self, keys=()): return 3, (), {}
    service._store = Store2()
    service._products.get_classification_product = lambda metadata, context: (calls.append(metadata) or CatalogClassificationProduct("p1", "Mat", None))
    service.list_classifications(context)
    assert calls == [identity]


def test_classification_rejects_mismatched_projection_and_refreshes_each_read(tmp_path):
    service = _service(tmp_path)
    class Store:
        def snapshot(self, keys=()): return 1, (), {}
    service._store = Store()
    calls = []
    context = ExecutionContext(actor="viewer", source=Source.WEB, capabilities=frozenset({Capability.READ}))
    service._products = SimpleNamespace(
        list_classification_identities=lambda ctx: (SimpleNamespace(product_key="p1", revision_id=f"r{len(calls)+1}"),),
        get_classification_product=lambda metadata, ctx: (calls.append(metadata) or CatalogClassificationProduct("wrong", "Mat", None)),
    )
    for _ in range(2):
        try: service.list_classifications(context)
        except InvalidStateError: pass
        else: raise AssertionError("mismatched projection identity was accepted")
    assert [item.revision_id for item in calls] == ["r1", "r2"]


def test_classification_read_permission_precedes_catalog_io(tmp_path):
    service = _service(tmp_path)
    calls = []
    service._products = SimpleNamespace(list_classification_identities=lambda context: calls.append("io"))
    denied = ExecutionContext(actor="viewer", source=Source.WEB, capabilities=frozenset())
    try: service.list_classifications(denied)
    except PermissionDeniedError: pass
    else: raise AssertionError("read without capability unexpectedly succeeded")
    assert calls == []


def test_viewer_cannot_write_and_admin_can_manage_only(tmp_path):
    service = _service(tmp_path)
    viewer = ExecutionContext(actor="viewer", source=Source.WEB, capabilities=frozenset({Capability.READ}), idempotency_key="v1")
    try:
        service.apply_classifications(updates=[{"product_key": "p1", "category_id": "floor-mats", "expected_version": 0}], change_reason="x", context=viewer)
    except PermissionDeniedError:
        pass
    else:
        raise AssertionError("viewer write unexpectedly succeeded")
    editor = ExecutionContext(actor="editor", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}), idempotency_key="c1")
    try:
        service.update_category(category_id="new", parent_id="clothing", label="New", sort_order=1, expected_taxonomy_version=1, context=editor)
    except PermissionDeniedError:
        pass
    else:
        raise AssertionError("editor category management unexpectedly succeeded")


def test_gate_is_checked_before_idempotent_replay(tmp_path):
    service = _service(tmp_path, DenyGate())
    editor = ExecutionContext(actor="editor", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}), idempotency_key="same")
    try:
        service.apply_classifications(updates=[{"product_key": "p1", "category_id": None, "expected_version": 0}], change_reason="x", context=editor)
    except PermissionDeniedError as exc:
        assert exc.details["reason"] == "maintenance_read_only"
    else:
        raise AssertionError("maintenance write unexpectedly succeeded")


def test_gate_is_checked_again_inside_lock(tmp_path):
    gate = FlipGate()
    service = _service(tmp_path, gate)
    editor = ExecutionContext(actor="editor", source=Source.WEB, capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE}), idempotency_key="inside-lock")
    try:
        service.apply_classifications(updates=[{"product_key": "p1", "category_id": None, "expected_version": 0}], change_reason="x", context=editor)
    except PermissionDeniedError:
        assert gate.calls == 2
    else:
        raise AssertionError("lock recheck unexpectedly allowed a gated write")


def test_idempotency_fingerprint_is_bound_to_actor(tmp_path):
    service = _service(tmp_path)
    capabilities = frozenset({Capability.READ, Capability.PRODUCT_WRITE})
    first = ExecutionContext(actor="editor-a", source=Source.WEB, capabilities=capabilities, idempotency_key="actor-bound")
    second = ExecutionContext(actor="editor-b", source=Source.WEB, capabilities=capabilities, idempotency_key="actor-bound")
    payload = [{"product_key": "p1", "category_id": None, "expected_version": 0}]
    service.apply_classifications(updates=payload, change_reason="x", context=first)
    try:
        service.apply_classifications(updates=payload, change_reason="x", context=second)
    except IdempotencyConflictError:
        pass
    else:
        raise AssertionError("cross-actor idempotency replay unexpectedly succeeded")


def test_manual_category_tracks_new_children_without_reassigning(tmp_path):
    service = _service(tmp_path)

    def ctx(key):
        return ExecutionContext(actor="admin", source=Source.WEB, idempotency_key=key,
                                capabilities=frozenset({Capability.READ, Capability.PRODUCT_WRITE, Capability.ADMIN}))

    def assign(category, version):
        return service.apply_classifications(
            updates=[dict(product_key="p1", category_id=category, expected_version=version)],
            change_reason="test", context=ctx(f"assign-{version}"))["items"][0]

    version = service.list_classifications(ctx("read"))["taxonomy_version"]
    service.update_category(category_id="test-belts", parent_id=None, label="腰带", sort_order=1,
                            expected_taxonomy_version=version, context=ctx("root"))
    before = assign("test-belts", 0)
    assert before["needs_refinement"] is False
    service.update_category(category_id="test-belts-men", parent_id="test-belts", label="男士腰带",
                            sort_order=1, expected_taxonomy_version=version + 1, context=ctx("child"))
    assert service.list_classifications(ctx("read"))["items"][0] == {**before, "needs_refinement": True}
    assert assign("test-belts", 1)["needs_refinement"] is True
    assert assign("test-belts-men", 2)["needs_refinement"] is False
