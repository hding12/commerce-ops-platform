"""Finance's real router/auth middleware with synthetic application ports."""
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Role
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app
from test_finance_service import make_service

SECRET = "synthetic-finance-web-csrf-secret-0123456789"


def client_for(service, user="admin"):
    app = create_app(resolve_user_role=FixedUserAccessResolver({"admin": Role.ADMIN, "editor": Role.EDITOR, "viewer": Role.VIEWER}),
                     csrf_secret=SECRET, trusted_proxy_hosts={"testclient", "127.0.0.1"}, allowed_hosts={"testserver"},
                     finance_service=service)
    return TestClient(app, headers={X_AUTHENTICATED_USER: user}), app


def test_finance_routes_are_local_and_do_not_sync_on_page_or_get():
    service, store, upstream, _ = make_service()
    client, app = client_for(service)
    with client:
        for path in ("accounts", "overview?period=2026-11", "entries?period=2026-11&category=goods", "sync/latest?period=2026-11", "orders?period=2026-11&release_status=pending"):
            response = client.get("/api/v1/finance/" + path)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "private, no-store"
        assert app.state.finance_pages_enabled is True
    assert upstream.calls == [] and store.writes == 0


def test_manual_post_requires_csrf_and_matching_idempotency_and_runs_once():
    service, store, upstream, _ = make_service()
    client, app = client_for(service)
    body = {"period": "2026-11", "idempotency_key": "synthetic-web-once"}
    headers = {"X-CSRF-Token": app.state.csrf.issue(actor="admin", host="testserver"), "Idempotency-Key": body["idempotency_key"]}
    with client:
        assert client.post("/api/v1/finance/sync", json=body).status_code == 403
        mismatch = client.post("/api/v1/finance/sync", json={**body, "idempotency_key": "different"}, headers=headers)
        assert mismatch.status_code == 400
        response = client.post("/api/v1/finance/sync", json=body, headers=headers)
        assert response.status_code == 202
        job_id = response.json()["data"]["job_id"]
        status = client.get("/api/v1/finance/sync/" + job_id).json()["data"]
        assert status["status"] == "succeeded"
        assert client.get("/api/v1/finance/sync/latest?period=2026-11").json()["data"]["job_id"] == job_id
        replay = client.post("/api/v1/finance/sync", json=body, headers=headers).json()["data"]
        assert replay["replayed"] is True
        assert client.get("/api/v1/finance/overview?period=2026-11").json()["data"]["status"] == "ready"
    assert upstream.calls == [("shop-a", "2026-11")]


def test_viewer_read_editor_sync_and_ungranted_account_are_denied():
    service, store, upstream, _ = make_service()
    viewer, _ = client_for(service, "viewer")
    with viewer:
        assert viewer.get("/api/v1/finance/overview?period=2026-11").status_code == 403
        assert viewer.get("/api/v1/finance/orders?period=2026-11").status_code == 403
    editor, app = client_for(service, "editor")
    headers = {"X-CSRF-Token": app.state.csrf.issue(actor="editor", host="testserver"), "Idempotency-Key": "editor-denied"}
    with editor:
        assert editor.get("/api/v1/finance/overview?period=2026-11").status_code == 200
        assert editor.get("/api/v1/finance/overview?period=2026-11&account_key=other").status_code == 404
        assert editor.get("/api/v1/finance/orders?period=2026-11&account_key=other").status_code == 404
        assert editor.get("/api/v1/finance/orders?period=2026-11&release_status=invalid").status_code == 400
        assert editor.post("/api/v1/finance/sync", headers=headers, json={"period": "2026-11", "idempotency_key": "editor-denied"}).status_code == 403
    assert upstream.calls == [] and store.writes == 0


def test_finance_capability_is_optional_and_no_machine_route_is_added():
    service, _, _, _ = make_service()
    client, app = client_for(service)
    assert not any("machine" in getattr(route, "path", "") and "finance" in getattr(route, "path", "") for route in app.routes)
    empty = create_app(resolve_user_role=FixedUserAccessResolver({"admin": Role.ADMIN}), csrf_secret=SECRET,
                       trusted_proxy_hosts={"testclient"}, allowed_hosts={"testserver"})
    assert empty.state.finance_pages_enabled is False
    assert not any(getattr(route, "path", "").startswith("/api/v1/finance") for route in empty.routes)


def test_cost_refresh_uses_local_admin_only_and_replays():
    from test_finance_cost_refresh import service, payload
    svc, store, upstream = service({("shop-a", "2026-11"): payload()})
    body = {"period": "2026-11", "idempotency_key": "local-refresh-test"}
    for actor in ("editor", "admin"):
        client, app = client_for(svc, actor)
        headers = {"X-CSRF-Token": app.state.csrf.issue(actor=actor, host="testserver"),
                   "Idempotency-Key": body["idempotency_key"]}
        with client:
            url = "/api/v1/finance/refresh-costs"
            assert client.post(url, json=body).status_code == 403
            response = client.post(url, json=body, headers=headers)
            if actor == "editor":
                assert response.status_code == 403 and not store.updated
            else:
                assert response.status_code == 200
                assert client.post(url, json=body, headers=headers).json()["data"]["replayed"]
    assert len(store.updated) == 1 and not upstream.calls
