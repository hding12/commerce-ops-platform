"""Synthetic unit and transactional tests for sales packaging configuration."""

from __future__ import annotations

import datetime as dt
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from core.v2 import ItemStatus, ProductStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.product.sales_packaging import SalesPackagingService
from commerce_ops.application.system.write_gate import WriteEnablePreconditions
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.infrastructure.sqlite import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_packaging import SQLiteSalesPackagingStore
from commerce_ops.infrastructure.sqlite.sku_repository import SQLiteSkuRegistryRepository
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, X_CSRF_TOKEN, create_app
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE

TS = "2026-10-10T00:00:00.000000+00:00"
HEX = "a" * 64


class AllowGate:
    def require_write_allowed(self, context, operation):
        return None


class DenyGate:
    def require_write_allowed(self, context, operation):
        raise PermissionDeniedError("maintenance", details={"reason": "writes_disabled"})


class BrokenAudit:
    def append_locked(self, connection, event):
        raise RuntimeError("synthetic audit failure")


class Metadata:
    def __init__(self, revision_id="rev-1"):
        self.revision_id = revision_id

    def latest(self, product_key):
        return SimpleNamespace(product_key=product_key, revision_id=self.revision_id)


class ProductReader:
    def __init__(self, products):
        self.products = products

    def get(self, product_key, revision_id):
        return self.products.get((product_key, revision_id))


class SkuAllocationReader:
    def __init__(self, products):
        self.products = products

    def get_product_allocation(self, product_key):
        product = next((item for (key, _revision), item in self.products.items() if key == product_key), None)
        if product is None:
            return None
        assignments = tuple(
            SimpleNamespace(variant_key=variant.variant_key, internal_sku=variant.variant_key)
            for style in product.styles for variant in style.variants
        )
        return SimpleNamespace(product_key=product_key, assignments=assignments)


class HeroReader:
    def __init__(self, items=()):
        self.items = tuple(items)

    def list(self, product_key):
        return tuple(item for item in self.items if item.product_key == product_key)


def _product(key="product-1", revision="rev-1", skus=("SKU-1",), *, units=1, sale_format=None):
    fields = {}
    if units is not None:
        fields["units_per_pack"] = SimpleNamespace(state=SimpleNamespace(value="value"), value=units)
    if sale_format is not None:
        fields["sale_format"] = SimpleNamespace(state=SimpleNamespace(value="value"), value=SimpleNamespace(code=sale_format))
    variants = tuple(SimpleNamespace(status=ItemStatus.ACTIVE, variant_key=sku) for sku in skus)
    style = SimpleNamespace(status=ItemStatus.ACTIVE, variants=variants)
    return SimpleNamespace(product_key=key, status=ProductStatus.ACTIVE, fields=fields, styles=(style,), revision_id=revision)


def _seed(path):
    db = SQLiteDatabase(path)
    db.migrate()
    conn = db.connect()
    try:
        with db.transaction(conn):
            for suffix, key, sku in (("1", "product-1", "SKU-1"), ("2", "product-2", "SKU-2")):
                mutation = f"mut-{suffix}"
                product_id = f"pid-{suffix}"
                conn.execute(
                    "INSERT INTO mutation_journal(mutation_id,operation,status,idempotency_key,payload_ref,created_at,updated_at,completed_at,needs_review_reason) VALUES(?,?,?,?,?,?,?,?,NULL)",
                    (mutation, "product.apply", "completed", f"idem-{suffix}", f"payload-{suffix}", TS, TS, TS),
                )
                conn.execute(
                    "INSERT INTO sku_product_allocations VALUES(?,?,?,?,?,?,?)",
                    (product_id, key, "type-1", "CHA", int(suffix), 0, TS),
                )
                conn.execute(
                    "INSERT INTO product_revisions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (f"rev-{suffix}", key, 1, None, HEX, HEX, mutation, "admin", None, None, TS),
                )
                conn.execute(
                    "INSERT INTO sku_assignments VALUES(?,?,?,?,?,?,?)",
                    (sku, product_id, f"var-{suffix}", f"vkey-{suffix}", 0, "{}", TS),
                )
    finally:
        conn.close()
    return db


def _service(db, products=None, *, gate=None, audit=None, heroes=()):
    products = products or {("product-1", "rev-1"): _product(), ("product-2", "rev-2"): _product("product-2", "rev-2", ("SKU-2",))}
    return SalesPackagingService(
        store=SQLiteSalesPackagingStore(db, audit),
        metadata=Metadata(),
        products=ProductReader(products),
        sku_allocations=SkuAllocationReader(products),
        hero_versions=HeroReader(heroes),
        write_lock=threading.RLock(),
        write_gate=gate or AllowGate(),
        clock=lambda: dt.datetime(2026, 10, 10, tzinfo=dt.timezone.utc),
    )


def _context(role=Role.EDITOR, idem="idem-package"):
    return ExecutionContext("editor", Source.WEB, capabilities_for_role(role), idempotency_key=idem)


def _save(service, context, **overrides):
    values = {
        "packaging_id": None,
        "units_per_sale": 3,
        "internal_skus": ["SKU-1"],
        "hero_version_id": None,
        "expected_version": 0,
        "expected_product_revision_id": "rev-1",
        "base_unit_confirmed": False,
        "context": context,
    }
    values.update(overrides)
    return service.save("product-1", **values)


def test_domain_units_reject_bool_float_and_out_of_range():
    from core.sales_packaging import validate_units_per_sale
    for value in (True, 1.5, "3", 1, 2_147_483_648):
        with pytest.raises(ValueError):
            validate_units_per_sale(value)
    assert validate_units_per_sale(2) == 2


def test_machine_scopes_are_narrow_and_old_roles_do_not_gain_write():
    assert "product.packaging.read" in validate_scopes(["product.packaging.read"], Role.VIEWER)
    with pytest.raises(Exception):
        validate_scopes(["product.packaging.write"], Role.VIEWER)
    assert "product.packaging.write" in validate_scopes(["product.packaging.write"], Role.EDITOR)


def test_unknown_basis_requires_confirmation_and_records_revision_evidence(tmp_path):
    db = _seed(tmp_path / "packaging.sqlite")
    products = {("product-1", "rev-1"): _product(units=None)}
    service = _service(db, products)
    with pytest.raises(InvalidStateError, match="confirm"):
        _save(service, _context())
    response = _save(service, _context(idem="confirmed"), base_unit_confirmed=True)
    package = response["packaging"]
    assert package["unit_basis_revision_id"] == "rev-1"
    assert package["basis_evidence"]["source"] == "user_confirmation"
    assert package["basis_evidence"]["actor"] == "editor"
    assert service.list("product-1", _context(Role.VIEWER))["unit_basis_confirmation_required"] is True


def test_explicit_multi_unit_basis_cannot_be_overridden_by_confirmation(tmp_path):
    db = _seed(tmp_path / "packaging.sqlite")
    service = _service(db, {("product-1", "rev-1"): _product(units=3)})
    with pytest.raises(InvalidStateError, match="conflicts"):
        _save(service, _context(), base_unit_confirmed=True)


def test_explicit_pack_format_blocks_confirmation_even_when_unit_count_missing(tmp_path):
    db = _seed(tmp_path / "packaging.sqlite")
    service = _service(db, {("product-1", "rev-1"): _product(units=None, sale_format="pack")})
    with pytest.raises(InvalidStateError, match="conflicts"):
        _save(service, _context(), base_unit_confirmed=True)


def test_save_list_idempotency_unique_units_cas_and_disable_history(tmp_path):
    db = _seed(tmp_path / "packaging.sqlite")
    service = _service(db)
    first = _save(service, _context())
    assert first["replayed"] is False
    listed = service.list("product-1", _context(Role.VIEWER))
    package = listed["items"][0]
    assert package["version"] == 1 and package["active"] is True
    replay = _save(service, _context())
    assert replay["replayed"] is True
    with pytest.raises(ConflictError, match="unit count"):
        _save(service, _context(idem="other-create"))
    with pytest.raises(ConflictError, match="changed"):
        _save(service, _context(idem="cas"), packaging_id=package["packaging_id"], expected_version=9)
    disabled = service.set_active("product-1", package["packaging_id"], active=False, expected_version=1, expected_product_revision_id="rev-1", context=_context(idem="disable"))
    assert disabled["packaging"]["active"] is False
    rows = db.connect()
    try:
        assert rows.execute("SELECT COUNT(*) FROM sales_packaging_versions WHERE packaging_id=?", (package["packaging_id"],)).fetchone()[0] == 2
        assert rows.execute("SELECT COUNT(*) FROM audit_events WHERE action='product.packaging.set_active'").fetchone()[0] == 1
    finally:
        rows.close()


def test_cross_product_member_and_hero_references_are_rejected(tmp_path):
    db = _seed(tmp_path / "packaging.sqlite")
    service = _service(db, heroes=[SimpleNamespace(product_key="product-2", hero_version_id="hero-2")])
    with pytest.raises(InvalidArgumentError, match="active SKUs"):
        _save(service, _context(), internal_skus=["SKU-2"])
    with pytest.raises(InvalidArgumentError, match="hero version"):
        _save(service, _context(), hero_version_id="hero-2")


def test_maintenance_and_role_denials_and_audit_failure_are_atomic(tmp_path):
    db = _seed(tmp_path / "packaging.sqlite")
    service = _service(db, gate=DenyGate())
    with pytest.raises(PermissionDeniedError):
        _save(service, _context())
    service = _service(db)
    with pytest.raises(PermissionDeniedError):
        _save(service, _context(Role.VIEWER))
    service = _service(db, audit=BrokenAudit())
    with pytest.raises(RuntimeError, match="synthetic audit"):
        _save(service, _context())
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM sales_packaging_identities").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sales_packaging_idempotency").fetchone()[0] == 0
    finally:
        conn.close()


def test_write_gate_is_rechecked_under_global_lock(tmp_path):
    db = _seed(tmp_path / "packaging.sqlite")

    class ChangesToReadonly:
        def __init__(self):
            self.calls = 0

        def require_write_allowed(self, context, operation):
            self.calls += 1
            if self.calls == 2:
                raise PermissionDeniedError("maintenance", details={"reason": "writes_disabled"})

    gate = ChangesToReadonly()
    service = _service(db, gate=gate)
    with pytest.raises(PermissionDeniedError):
        _save(service, _context())
    conn = db.connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM sales_packaging_identities").fetchone()[0] == 0
    finally:
        conn.close()


def test_http_save_list_csrf_and_viewer_write_denial(tmp_path):
    db = _seed(tmp_path / "packaging.sqlite")
    service = _service(db)
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"editor": Role.EDITOR, "viewer": Role.VIEWER}),
        csrf_secret="synthetic-sales-packaging-csrf-secret",
        trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver"},
        sales_packaging=service,
    )
    with TestClient(app) as client:
        path = "/api/v1/products/product-1/sales-packagings"
        payload = {
            "units_per_sale": 3, "internal_skus": ["SKU-1"], "hero_version_id": None,
            "expected_version": 0, "expected_product_revision_id": "rev-1",
        }
        no_csrf = client.put(path, headers={X_AUTHENTICATED_USER: "editor", "Idempotency-Key": "no-csrf"}, json=payload)
        assert no_csrf.status_code == 403
        assert no_csrf.json()["error"]["details"]["reason"] == "csrf_missing"

        csrf = app.state.csrf.issue(actor="editor", host="testserver")
        saved = client.put(path, headers={
            X_AUTHENTICATED_USER: "editor", X_CSRF_TOKEN: csrf,
            "Origin": "http://testserver", "Idempotency-Key": "http-save-1",
        }, json=payload)
        assert saved.status_code == 200, saved.text
        listed = client.get(path, headers={X_AUTHENTICATED_USER: "viewer"})
        assert listed.status_code == 200, listed.text
        assert listed.json()["data"]["items"][0]["units_per_sale"] == 3

        viewer_csrf = app.state.csrf.issue(actor="viewer", host="testserver")
        denied = client.put(path, headers={
            X_AUTHENTICATED_USER: "viewer", X_CSRF_TOKEN: viewer_csrf,
            "Origin": "http://testserver", "Idempotency-Key": "viewer-save-1",
        }, json={**payload, "expected_version": 1, "units_per_sale": None, "packaging_id": saved.json()["data"]["packaging"]["packaging_id"]})
        assert denied.status_code == 403
        assert denied.json()["error"]["details"]["reason"] == "insufficient_capability"


def test_machine_packaging_read_and_write_scopes_are_enforced_on_real_routes(tmp_path):
    db = _seed(tmp_path / "packaging.sqlite")
    service = _service(db)

    class Identity:
        role = Role.EDITOR
        scopes = frozenset({"product.packaging.read"})

        def authenticate(self, token):
            return SimpleNamespace(actor="machine:packaging-test", role=self.role, scopes=self.scopes)

    identity = Identity()
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"editor": Role.EDITOR}),
        csrf_secret="synthetic-sales-packaging-csrf-secret",
        trusted_proxy_hosts={"testclient"}, allowed_hosts={MACHINE_HOST},
        sales_packaging=service, machine_identity=identity,
    )
    headers = {
        "Host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
        "Authorization": "Bearer synthetic-machine-token-0123456789abcdef",
    }
    with TestClient(app) as client:
        path = "/machine/v1/products/product-1/sales-packagings"
        read = client.get(path, headers=headers)
        assert read.status_code == 200, read.text
        denied_write = client.put(path, headers={**headers, "Idempotency-Key": "machine-denied-1"}, json={
            "units_per_sale": 3, "internal_skus": ["SKU-1"], "hero_version_id": None,
            "expected_version": 0, "expected_product_revision_id": "rev-1",
        })
        assert denied_write.status_code == 403
        assert denied_write.json()["error"]["details"]["reason"] == "machine_scope_denied"

        identity.scopes = frozenset({"product.packaging.write"})
        missing_idempotency = client.put(path, headers=headers, json={
            "units_per_sale": 3, "internal_skus": ["SKU-1"], "hero_version_id": None,
            "expected_version": 0, "expected_product_revision_id": "rev-1",
        })
        assert missing_idempotency.status_code == 400
        assert missing_idempotency.json()["error"]["details"]["reason"] == "invalid_idempotency_key"
        write = client.put(path, headers={**headers, "Idempotency-Key": "machine-write-1"}, json={
            "units_per_sale": 3, "internal_skus": ["SKU-1"], "hero_version_id": None,
            "expected_version": 0, "expected_product_revision_id": "rev-1",
        })
        assert write.status_code == 200, write.text
        denied_read = client.get(path, headers=headers)
        assert denied_read.status_code == 403
        assert denied_read.json()["error"]["details"]["reason"] == "machine_scope_denied"


def test_real_runtime_fixture_packaging_api_accepts_allocated_active_skus(tmp_path, monkeypatch):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    from support.product_catalog_browser_fixture import build_fixture_runtime

    runtime, app = build_fixture_runtime(data_root=str(tmp_path / "real-runtime-fixture"))
    runtime.maintenance_gate.enable_writes(
        ExecutionContext("dana", Source.CLI, frozenset(Capability)),
        reason="synthetic packaging integration test",
        event_id="evt-packaging-fixture-enable",
        occurred_at=dt.datetime(2026, 10, 10, tzinfo=dt.timezone.utc),
        preconditions=WriteEnablePreconditions(
            migration_complete=True, migration_report_sha256="cd" * 32,
            schema_current=True, data_root_verified=True, write_lock_verified=True,
        ),
    )
    allocations = SQLiteSkuRegistryRepository(
        runtime.database, clock=lambda: dt.datetime(2026, 10, 10, tzinfo=dt.timezone.utc),
        write_guard=lambda: (_ for _ in ()).throw(InvalidStateError("read only")),
    ).get_product_allocation("calzas-rojas")
    assert allocations is not None
    skus = [item.internal_sku for item in allocations.assignments]
    assert len(skus) == 3
    csrf = app.state.csrf.issue(actor="bob", host="testserver")
    with TestClient(app, headers={X_AUTHENTICATED_USER: "bob"}) as client:
        path = "/api/v1/products/calzas-rojas/sales-packagings"
        response = client.put(path, headers={
            X_CSRF_TOKEN: csrf, "Origin": "http://testserver", "Idempotency-Key": "real-fixture-packaging",
        }, json={
            "units_per_sale": 3, "internal_skus": skus, "hero_version_id": None,
            "expected_version": 0, "expected_product_revision_id": "rev-calzas-2",
            "base_unit_confirmed": True,
        })
        assert response.status_code == 200, response.text
        listed = client.get(path)
    assert listed.status_code == 200, listed.text
    item = listed.json()["data"]["items"][0]
    assert item["internal_skus"] == sorted(skus)
    assert item["unit_basis_revision_id"] == "rev-calzas-2"
    assert item["basis_evidence"]["source"] == "user_confirmation"
