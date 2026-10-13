from __future__ import annotations

import importlib.util
import re
from pathlib import Path
import sys

from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app
from commerce_ops.web.pages import channel as channel_pages


ROOT = Path(__file__).resolve().parents[1]
JS = ROOT / "src/commerce_ops/web/static/js/channel_inventory.js"
TEMPLATE = ROOT / "src/commerce_ops/web/templates/channel_inventory.html"


def _client(role: Role) -> TestClient:
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"user": role}),
        csrf_secret="channel-inventory-test-secret-0123456789abcdef",
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
    )
    app.include_router(channel_pages.router)
    return TestClient(app, headers={X_AUTHENTICATED_USER: "user"})


def test_channel_inventory_page_shell_and_role_capabilities() -> None:
    with _client(Role.EDITOR) as client:
        response = client.get("/channel/inventory")
    assert response.status_code == 200
    html = response.text
    for value in (
        'data-channel-page="inventory"', 'id="ci-account"', 'id="ci-rows"',
        "近 30 日销量", "仅修改店铺库存，本地库存不变", "每个销售项目的目标数量",
        'name="app-can-write" content="1"',
    ):
        assert value in html
    assert "app-can-publish" in html
    assert 'src="/static/js/channel_inventory.js' in html
    assert 'href="/static/css/channel_inventory.css?v=channel-stock-tree-v4"' in html
    assert 'channel-stock-tree-v4' in html
    assert "商品 / 渠道链接" in html


def test_viewer_cannot_edit_and_publisher_can_confirm() -> None:
    with _client(Role.VIEWER) as client:
        viewer = client.get("/channel/inventory").text
    with _client(Role.PUBLISHER) as client:
        publisher = client.get("/channel/inventory").text
    assert 'name="app-can-write" content=""' in viewer
    assert 'name="app-can-publish" content=""' in viewer
    assert 'name="app-can-publish" content="1"' in publisher


def test_frontend_uses_only_controlled_channel_inventory_endpoints() -> None:
    source = JS.read_text(encoding="utf-8")
    template = TEMPLATE.read_text(encoding="utf-8")
    assert "/api/v1/products/" not in source.replace('startsWith("/api/v1/products/")', "")
    assert "/inventory/distributions" not in source
    assert "innerHTML" not in source
    assert "crypto.randomUUID" not in source
    assert "Idempotency-Key" in source and "X-CSRF-Token" in source
    assert 'id="ci-reconcile-plan"' in template
    assert 'id="ci-confirm"' in template


def test_browser_fixture_is_synthetic_and_covers_requested_states() -> None:
    fixture_path = ROOT / "tests/fixtures/inventory/channel_stock_browser_fixture.py"
    spec = importlib.util.spec_from_file_location("channel_stock_browser_fixture_test", fixture_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    app = module.build_app(port=8894, actor="peter")
    with TestClient(app, client=("127.0.0.1", 50123)) as client:
        page = client.get("/channel/inventory")
        assert page.status_code == 200
        token = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text)
        assert token
        accounts = client.get("/api/v1/channel/inventory/accounts").json()["data"]["accounts"]
        assert len(accounts) == 1
        account = accounts[0]["channel_account_key"]
        catalog = client.get(f"/api/v1/channel/inventory/accounts/{account}/catalog").json()["data"]["rows"]
        assert len(catalog) >= 20
        assert any(row["family_id"] for row in catalog)
        assert any(row["target_kind"] == "fixed_bundle" for row in catalog)
        assert any(row["listing_status"] == "deleted" for row in catalog)
        assert any(row["listing_status"] == "paused" for row in catalog)
        headers = {"X-CSRF-Token": token.group(1), "Idempotency-Key": "synthetic-read-01"}
        targets = [{"item_id": row["external_listing_id"], "variation_id": row["external_member_id"]}
                   for row in catalog]
        read = client.post(f"/api/v1/channel/inventory/accounts/{account}/read",
                           json={"targets": targets}, headers=headers)
        assert read.status_code == 200
        quantities = [row["quantity"] for row in read.json()["data"]["rows"]]
        assert 0 in quantities and 5 in quantities and None in quantities
