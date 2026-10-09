"""组合、身份隔离及同步锁的合成验收。"""
from argparse import Namespace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role, ConfigurationError
from commerce_ops.application.system.machine_identity import validate_scopes
from commerce_ops.cli.sales import dispatch, sync_lock
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.web import create_app, FixedUserAccessResolver, X_AUTHENTICATED_USER
from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE


class Service:
    def __init__(self):
        self.calls = []

    def accounts(self, ctx):
        self.calls.append(ctx)
        return []

    def orders(self, ctx, key, **filters):
        self.calls.append(ctx)
        return {"items": [], "total": 0}

    shipments = orders

    def detail(self, ctx, key, order_id):
        self.calls.append(ctx)
        return {"order": {"order_id": order_id}}

    def export_csv(self, ctx, key, **filters):
        self.calls.append(ctx)
        return "order_id\n123\n"

    def aftersales(self, ctx, key, **filters):
        self.calls.append(ctx)
        return {"items": [], "total": 0}

    def labels(self, ctx, key, ids):
        raise AssertionError("machine must never request labels")


class Identity:
    def __init__(self, scopes, credential_id="mc_syntheticcredential123"):
        self.scopes, self.credential_id = frozenset(scopes), credential_id

    def authenticate(self, token):
        return SimpleNamespace(actor="machine:reusable-name", role=Role.EDITOR,
                               scopes=self.scopes, credential_id=self.credential_id)


def client(service, identity):
    app = create_app(resolve_user_role=FixedUserAccessResolver({"editor": Role.EDITOR}),
                     csrf_secret="synthetic-sales-csrf-01234567890123456789",
                     trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver", MACHINE_HOST},
                     sales_services=service, machine_identity=identity)
    return TestClient(app, headers={"host": MACHINE_HOST, TRANSPORT_HEADER: TRANSPORT_VALUE,
                                    "authorization": "Bearer synthetic-token-for-sales-tests-00000000"})


def test_machine_sales_mounts_with_exact_contract_and_credential_identity():
    service = Service()
    with client(service, Identity({"sales.read"})) as c:
        response = c.get("/machine/v1/sales/orders", params={"account_key": "synthetic-shop"})
        assert response.status_code == 200, response.text
        assert service.calls[-1].actor == "machine:mc_syntheticcredential123"
        assert c.get("/machine/v1/sales/export", params={"account_key": "synthetic-shop"}).status_code == 403
        assert c.get("/machine/v1/sales/export", params={"account_key": "synthetic-shop", "kind": "aftersales"}).status_code == 403
        assert c.get("/machine/v1/sales/aftersales", params={"account_key": "synthetic-shop"}).status_code == 403
        assert c.post("/machine/v1/sales/labels", json={"account_key": "synthetic-shop", "shipment_ids": ["123"]}).status_code in (403, 404)


def test_legacy_machine_scope_and_missing_credential_id_fail_closed():
    service = Service()
    with client(service, Identity({"catalog.read"})) as c:
        assert c.get("/machine/v1/sales/accounts").status_code == 403
    with client(service, Identity({"sales.read"}, None)) as c:
        assert c.get("/machine/v1/sales/accounts").status_code == 403
    assert not service.calls
    with pytest.raises(Exception):
        validate_scopes({"sales.read"}, Role.VIEWER)
    assert validate_scopes({"sales.export"}, Role.EDITOR) == frozenset({"sales.export"})


def test_sync_lock_is_exclusive_and_releases(tmp_path):
    paths = DataPaths(RuntimeConfig(str(tmp_path / "data"), str(tmp_path / "secrets")))
    paths.initialize()
    with sync_lock(paths):
        with pytest.raises(ConfigurationError):
            with sync_lock(paths):
                pytest.fail("second lock acquired")
    with sync_lock(paths):
        pass


def test_sync_lock_rejects_symlink(tmp_path):
    paths = DataPaths(RuntimeConfig(str(tmp_path / "data"), str(tmp_path / "secrets")))
    paths.initialize()
    target = tmp_path / "synthetic-file"
    target.write_text("unchanged")
    from pathlib import Path
    (Path(paths.require_ready("db")) / "sales-sync.lock").symlink_to(target)
    with pytest.raises(OSError):
        with sync_lock(paths):
            pytest.fail("symlink accepted")
    assert target.read_text() == "unchanged"


class Operator:
    def require_system_operator(self):
        pass

    def principal_username(self):
        return "synthetic-operator"


def test_cli_sync_continues_other_accounts_without_leaking_failure(tmp_path, capsys):
    paths = DataPaths(RuntimeConfig(str(tmp_path / "data"), str(tmp_path / "secrets")))
    paths.initialize()

    class SyncService:
        def accounts(self, ctx):
            return [{"channel_account_key": "bad"}, {"channel_account_key": "good"}]

        def sync_account(self, ctx, key):
            if key == "bad":
                raise RuntimeError("synthetic-private-error-body")
            return {"status": "complete"}

    result = dispatch(Namespace(sales_action="sync", account_key=None),
                      service=SyncService(), authorization=Operator(), data_paths=paths)
    output = capsys.readouterr().out
    assert result == 1
    assert "synthetic-private-error-body" not in output
    import json
    assert json.loads(output)["accounts"] == [
        {"account_key": "bad", "status": "failed", "reason": "sync_failed"},
        {"account_key": "good", "status": "complete"},
    ]


def test_sales_timer_templates_render_with_existing_deployment_contract():
    from pathlib import Path
    from commerce_ops.cli.deploy_assets import DeployRoots, render_unit_template, unit_render_values
    root = Path(__file__).resolve().parents[2]
    text = (root / "deploy/commerce-ops/units/commerce-ops-sales-sync.service").read_text()
    rendered = render_unit_template(text, unit_render_values(roots=DeployRoots.production()))
    assert "__" not in rendered
    assert "User=commerce-ops" in rendered and "sales sync --include-history --reconcile-inventory" in rendered
    timer = (root / "deploy/commerce-ops/units/commerce-ops-sales-sync.timer").read_text()
    assert "OnUnitActiveSec=5min" in timer


def test_export_only_scope_has_csv_but_not_order_reads():
    service = Service()
    with client(service, Identity({"sales.export"})) as c:
        response = c.get("/machine/v1/sales/export", params={"account_key": "synthetic-shop"})
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/csv")
        assert "no-store" in response.headers["cache-control"]
        assert service.calls[-1].actor == "machine:mc_syntheticcredential123"
        assert c.get("/machine/v1/sales/orders", params={"account_key": "synthetic-shop"}).status_code == 403
