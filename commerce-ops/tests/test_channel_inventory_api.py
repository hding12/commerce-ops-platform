"""新店铺库存入口使用现有 Web 安全边界，不扩大机器凭证。"""
import pytest
from dataclasses import replace
from fastapi.testclient import TestClient
from commerce_ops.web.api import InventoryApiServices
from commerce_ops.web.app import create_app
from commerce_ops.web.security import FixedUserAccessResolver
from commerce_ops.application.contracts import Role
from test_inventory_api import make_harness, SECRET, USERS
from test_machine_channel_api import _Identity


class Service:
    def __init__(self):
        self.calls = []

    def accounts(self, ctx):
        return {"accounts": []}

    def catalog(self, ctx, account_key, *, product_key=None):
        self.calls.append(("catalog", account_key, product_key))
        return {"rows": []}

    def read(self, ctx, account_key, targets):
        self.calls.append(("read", account_key, targets))
        return {"rows": []}

    def preview(self, ctx, account_key, targets, reason):
        self.calls.append(("preview", account_key, targets, reason))
        return {"plan_id": "synthetic", "status": "PREVIEW"}

    def confirm(self, ctx, account_key, plan_id, expected_version):
        self.calls.append(("confirm", expected_version))
        return {"status": "SUCCEEDED"}

    def get(self, ctx, account_key, plan_id):
        return {"plan_id": plan_id}

    def list(self, ctx, account_key):
        return []

    def reconcile(self, ctx, account_key, plan_id):
        return {"status": "UNKNOWN"}


@pytest.fixture
def api():
    h = make_harness()
    service = Service()
    bundle = InventoryApiServices(h.queries, h.commands, h.alloc_query,
                                 h.alloc_commands, h.media_query, h.clock,
                                 channel_stock_catalog=service, channel_stock=service)
    app = create_app(resolve_user_role=FixedUserAccessResolver({**USERS, "dana": Role.ADMIN}),
                     csrf_secret=SECRET, trusted_proxy_hosts={"testclient"},
                     allowed_hosts={"testserver", "machine.internal"}, inventory_services=bundle,
                     machine_identity=_Identity(Role.PUBLISHER, frozenset({"inventory.read", "inventory.sync", "channel.read", "channel.sync"})))
    return app, service


def headers(app):
    return {"X-Authenticated-User": "dana", "Origin": "http://testserver",
            "X-CSRF-Token": app.state.csrf.issue(actor="dana", host="testserver"),
            "Idempotency-Key": "synthetic-stock"}


ROOT = "/api/v1/channel/inventory/accounts/account-1"


@pytest.mark.parametrize("bad", [-1, True, "10", 1.5, 2147483648])
def test_invalid_quantities_do_not_reach_application(api, bad):
    app, service = api
    response = TestClient(app).post(ROOT + "/preview", headers=headers(app), json={
        "reason": "盘点店铺库存", "targets": [{"item_id": "MLC123", "variation_id": None,
            "quantity": bad, "expected_quantity": 10}]})
    assert response.status_code in (400, 422)
    assert not service.calls


def test_read_and_history_shapes(api):
    app, service = api
    client = TestClient(app)
    response = client.post(ROOT + "/read", headers=headers(app), json={"targets": [{"item_id": "MLC123"}]})
    assert response.status_code == 200
    assert service.calls == [("read", "account-1", [{"item_id": "MLC123", "variation_id": None}])]
    assert client.get(ROOT + "/plans", headers=headers(app)).json() == {"data": {"plans": []}}


def test_web_catalog_accepts_optional_product_filter(api):
    app, service = api
    response = TestClient(app).get(ROOT + "/catalog", headers=headers(app), params={"product_key": "product-1"})
    assert response.status_code == 200
    assert service.calls == [("catalog", "account-1", "product-1")]


def test_extra_write_fields_and_csrf_fail_closed(api):
    app, service = api
    client = TestClient(app)
    response = client.post(ROOT + "/plans/synthetic/confirm", headers=headers(app),
                           json={"expected_version": 1, "quantity": 999})
    assert response.status_code in (400, 422)
    response = client.post(ROOT + "/plans/synthetic/confirm",
                           headers={"X-Authenticated-User": "dana", "Origin": "http://testserver"},
                           json={"expected_version": 1})
    assert response.status_code == 403
    assert not service.calls


def test_old_machine_inventory_scope_does_not_register_new_write(api):
    app, _ = api
    names = {op.name for op in app.state.machine_operations}
    assert not any("direct_stock" in name or "channel_inventory" in name for name in names)
    stock_catalog = next(op for op in app.state.machine_operations if op.name == "channel.stock_catalog")
    assert stock_catalog.allowed_query_fields == ()


@pytest.mark.parametrize("resolved,delays", [(True, [2]), (False, [2,5,10,20,40])])
def test_async_web_confirm_returns_claim_and_only_rechecks_unknown(api, monkeypatch, resolved, delays):
    from commerce_ops.web.api import channel_inventory as module
    from types import SimpleNamespace
    app, service = api
    waited = []

    async def sleep(delay):
        waited.append(delay)

    def run(ctx, account, plan_id, row_id):
        service.calls.append(("execute", account, plan_id, row_id))
        return {"status":"UNKNOWN"}

    def submit(ctx, account, plan_id, expected_version, *, enqueue):
        enqueue(run, ctx, account, plan_id, "row")
        return {"status":"RUNNING"}

    def check(ctx, account, plan_id):
        service.calls.append(("read", account, plan_id))
        return {"status":"SUCCEEDED" if resolved else "UNKNOWN"}

    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(service, "confirm", submit)
    monkeypatch.setattr(service, "reconcile", check)
    response = TestClient(app).post(ROOT + "/plans/synthetic/confirm",
        headers={**headers(app), "Prefer":"respond-async"}, json={"expected_version":1})
    assert response.json() == {"data":{"status":"RUNNING"}}
    assert waited == delays
    assert service.calls == [("execute","account-1","synthetic","row")] + [("read","account-1","synthetic")]*len(delays)


def test_stock_read_diagnostic_counts_without_row_data(api, caplog):
    app, service = api
    service.read = lambda *args: {"rows": [
        {"item_id": "MLC123", "quantity": None, "http_status": 429},
        {"item_id": "MLC456", "quantity": 0, "http_status": None},
    ]}
    result = TestClient(app).post(ROOT + "/read", headers=headers(app),
        json={"targets": [{"item_id": "MLC123"}, {"item_id": "MLC456"}]})
    assert result.status_code == 200
    logs = [r.getMessage() for r in caplog.records if r.name == "commerce_ops.inventory_read"]
    assert len(logs) == 1 and "rows=2 unknown=1 limited=1" in logs[0]
    assert "MLC123" not in logs[0] and "account-1" not in logs[0]


def test_stock_storage_failure_remains_an_error_and_is_classified(api, caplog):
    from commerce_ops.application.contracts import ConfigurationError
    app, service = api

    def fail(*args):
        raise ConfigurationError("synthetic failure", details={"reason": "storage_failure"})

    service.read = fail
    result = TestClient(app).post(ROOT + "/read", headers=headers(app),
        json={"targets": [{"item_id": "MLC123"}]})
    assert result.status_code == 500
    assert "inventory_read_failed storage=True" in caplog.text


@pytest.mark.parametrize("action", ["keep_paused", "resume"])
def test_explicit_pause_action_web_contract(api, action):
    app, service = api
    client = TestClient(app)
    def capture(*args, paused_action):
        service.calls.append(paused_action)
        return {"status": "synthetic"}
    service.preview = service.confirm = capture
    body = {"reason": "测试", "paused_action": action, "targets": [
        {"item_id": "MLC123", "quantity": 10, "expected_quantity": 10}]}
    assert client.post(ROOT + "/preview", headers=headers(app), json=body).status_code == 200
    url = ROOT + "/plans/synthetic/confirm"
    confirm = {"expected_version": 1, "paused_action": action}
    assert client.post(url, headers=headers(app), json=confirm).status_code == 200
    assert client.post(url, headers=headers(app), json={**confirm, "paused_action": "other"}).status_code in (400, 422)
    assert client.post(url, headers={k:v for k,v in headers(app).items() if k != "X-CSRF-Token"},
                       json=confirm).status_code == 403
    assert service.calls == [action, action]
