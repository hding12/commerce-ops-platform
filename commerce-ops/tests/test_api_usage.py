"""Temporary synthetic ledger only. No live credentials, runtime or channel traffic."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from commerce_ops.application.api_usage import ApiUsageService, metered, usage_map
from commerce_ops.application.contracts import (
    Capability,
    ConfigurationError,
    ExecutionContext,
    PermissionDeniedError,
    Role,
    Source,
)
from commerce_ops.application.costing.contracts import CostingGatewayError
from commerce_ops.cli.usage_composition import meter, usage_store
from commerce_ops.infrastructure.costing.mercado_gateway import MercadoCostingGateway
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.web import X_AUTHENTICATED_USER, FixedUserAccessResolver, create_app
from fastapi.testclient import TestClient
from test_market_monitor import case  # noqa: F401 - shared pytest fixture

API = "/api/v1/admin/api-usage"
USER = ExecutionContext("synthetic-operator", Source.WEB, frozenset({Capability.ADMIN}))


@pytest.fixture()
def runtime(tmp_path):
    return NS(
        data_paths=NS(real_data_root=tmp_path),
        database=SQLiteDatabase(tmp_path / "test.db"),
        maintenance_gate=Mock(),
    )


def web(runtime):
    return TestClient(
        create_app(
            resolve_user_role=FixedUserAccessResolver({r.value: r for r in Role}),
            csrf_secret="synthetic-fixture-usage-not-real-123456",
            trusted_proxy_hosts={"testclient"},
            allowed_hosts={"testserver"},
            api_usage_service=ApiUsageService(usage_store(runtime)),
        )
    )


@pytest.mark.parametrize("release", ["legacy", "react"])
def test_access(runtime, monkeypatch, release):
    monkeypatch.setattr("commerce_ops.web.app.UI_RELEASE_TYPE", release)
    store = usage_store(runtime)
    with web(runtime) as client:
        for role in ["viewer", "publisher", "editor"]:
            for url in [API, "/preview/react/settings/api-usage"] + (
                ["/settings/api-usage"] if release == "react" else []
            ):
                assert (
                    client.get(url, headers={X_AUTHENTICATED_USER: role}).status_code
                    == 403
                )
        assert client.get(API).status_code in (401, 403)
        assert client.get(
            API,
            headers={X_AUTHENTICATED_USER: "admin", "authorization": "Bearer invalid"},
        ).status_code in (401, 403)
        h = {X_AUTHENTICATED_USER: "admin"}
        response = client.get(API, headers=h)
        assert response.status_code == 200 and response.json()["data"]["sent"] == 0
        assert response.headers["Cache-Control"] == "no-store"
        assert client.get(API + "?by=invalid", headers=h).status_code == 400
        assert client.get(API + "?page=-1", headers=h).status_code == 400
    assert not store.folder.exists()
    with pytest.raises(PermissionDeniedError):
        ApiUsageService(store).report(
            ExecutionContext("machine:test", Source.WEB, USER.capabilities)
        )


def test_market_no_public_and_cache(runtime, case):  # noqa: F811
    case.account.credential_ref = "synthetic"
    store = usage_store(runtime)
    case.repo.usage = store
    delegate = Mock()
    delegate.request.side_effect = [
        NS(status=200, body_bytes=b'{"site_id":"MLC","id":1}'),
        NS(status=404, body_bytes=b'{"message":"Not found public trends."}'),
    ]
    case.service.gateway = MercadoCostingGateway(
        NS(token_for=lambda _: "synthetic"), meter(runtime, delegate, "成本测算")
    )
    assert case.m.collect(USER, case.account, "MLC1")["status"] == "no_public"
    with pytest.raises(CostingGatewayError):
        case.service.read(USER, "shop", "MLC1")
    data = store.report(status="暂无公开榜单")
    assert delegate.request.call_count == 2
    assert data["count"] == data["sent"] == data["matched"] == 2
    assert data["cached"] == 1 and data["issueCount"] == 0
    assert data["ranked"] == [["市场趋势", 2]]
    assert store.report(status="缓存命中")["rows"][0]["steps"][0]["count"] == 0
    assert store.report(by="endpoint", group="GET /trends/MLC/{id}")["matched"] == 1
    assert not store.file.stat().st_mode & 0o077


def test_retry_redaction_and_write_unknown(runtime):
    delegate = Mock()
    transport = meter(runtime, delegate, "刊登")
    delegate.request.side_effect = [
        NS(status=429),
        NS(status=204),
        TimeoutError("private-test"),
    ]

    @metered("刊登", "预检")
    def check(context, account_key):
        for _ in range(2):
            transport.request(
                "POST",
                "https://api.mercadolibre.com/items/validate?token=private-test",
                headers={"Authorization": "private-test"},
                body_bytes=b"private-test",
            )

    check(USER, "shop")
    with pytest.raises(TimeoutError, match="private-test"):
        transport.request("PUT", "https://api.mercadolibre.com/items/private-test")
    store = usage_store(runtime)
    data = store.report()
    assert data["sent"] == 3 and data["count"] == 2
    assert data["limited"] == data["retries"] == data["issueCount"] == 1
    assert data["rows"][0]["state"] == "待对账"
    assert data["rows"][1]["state"] == "重试成功"
    assert store.report(status="需关注")["matched"] == 1
    assert store.report(status="有重试", q="validate")["matched"] == 1
    assert store.report(status="触发 429", source="网页", shop="shop")["matched"] == 1
    assert sum(x["n"] for x in data["periods"]) == 3
    assert (
        b"private-test" not in store.file.read_bytes()
        and b"synthetic-operator" not in store.file.read_bytes()
    )
    with closing(sqlite3.connect(store.file)) as db:
        assert db.execute(
            "SELECT grain,sum(sent),sum(retries),sum(limited) FROM rollup GROUP BY grain ORDER BY 1"
        ).fetchall() == [("day", 3, 1, 1), ("hour", 3, 1, 1)]
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_maintenance_and_unsafe_path(runtime, tmp_path):
    transport = meter(runtime, Mock(), "测试")
    transport.delegate.request.return_value = NS(status=200)
    runtime.maintenance_gate.require_write_allowed_in_transaction.side_effect = (
        PermissionDeniedError("blocked")
    )
    assert transport.request("GET", "/unknown/private-test").status == 200
    store = usage_store(runtime)
    assert not store.folder.exists()
    runtime.maintenance_gate.require_write_allowed_in_transaction.side_effect = None
    transport.request("GET", "/unknown/private-test")
    assert store.report()["lost"] == 1
    assert store.report()["rows"][0]["steps"][0]["endpoint"] == "GET unknown_route"
    target = tmp_path / "test-only"
    target.mkdir()
    (target / store.folder.name).symlink_to(store.folder, target_is_directory=True)
    runtime.data_paths.real_data_root = target
    with pytest.raises(ConfigurationError):
        usage_store(runtime).report()
    assert (
        meter(runtime, transport.delegate, "测试").request("GET", "/items").status
        == 200
    )
    assert store.report()["sent"] == 1


def test_batches_concurrent_read_and_pagination(runtime):
    delegate = Mock()
    delegate.request.return_value = NS(status=200)
    transport = meter(runtime, delegate, "测试")

    @metered("销售", "同步")
    def run(ctx, account_key):
        with ThreadPoolExecutor(3) as pool:
            list(
                usage_map(
                    pool,
                    lambda i: transport.request("GET", f"/orders/search?offset={i}"),
                    range(129),
                )
            )

    run(USER, "sample")
    for _ in range(9):
        transport.request("GET", "/users/me")
    report = usage_store(runtime).report
    assert report()["sent"] == 138 and report()["count"] == 10
    assert len(report(page=2)["rows"]) == 2
    assert report(span="近 7 天", q="search")["rows"][0]["steps"][0]["count"] == 129
    assert report(shop="sample")["retries"] == 0
    period = next(p["label"] for p in report(shop="sample")["periods"] if p["n"])
    assert report(period=period, group="销售")["matched"] == 1
    assert report(span="昨天")["sent"] == 0


def test_retention_and_idempotent_replay(runtime):
    from time import time

    from commerce_ops.application.api_usage import Task

    store = usage_store(runtime)
    now = time()
    for age in [0, 16, 101, 500]:
        ts = now - age * 86400
        task = Task("市场趋势", "周榜", "shop", "网页", "用户 1", started=ts)
        events = [(ts, "GET /users/me", 200, 1, "")]
        for _ in range(2):
            store.record(task, events, True, 0)
    with closing(sqlite3.connect(store.file)) as db:
        assert db.execute("SELECT count(*) FROM attempt").fetchone()[0] == 4
        db.execute("UPDATE housekeeping SET last=0")
        db.commit()
    store.record(
        Task("市场趋势", "周榜", "shop", "网页", "用户 1", cached=1), [], True, 0
    )
    with closing(sqlite3.connect(store.file)) as db:
        assert db.execute("SELECT count(*) FROM attempt").fetchone()[0] == 1
        assert (
            db.execute("SELECT sum(sent) FROM rollup WHERE grain='hour'").fetchone()[0]
            == 2
        )
        assert (
            db.execute("SELECT sum(sent) FROM rollup WHERE grain='day'").fetchone()[0]
            == 3
        )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_no_public_404_does_not_hide_other_failures(runtime):
    transport = meter(runtime, Mock(), "市场趋势")
    transport.delegate.request.return_value = NS(status=404)
    transport.request("GET", "/trends/MLC/MLC123")
    assert usage_store(runtime).report(status="需关注")["matched"] == 1


def test_sales_adapter_and_machine_task_are_counted_once(runtime):
    from mercado_ops.adapters.v2.transport import FakeHttpTransport
    from test_sales_reader import MercadoSalesReader, Tokens, account, response

    fake = FakeHttpTransport(
        responses=[
            response({"id": 7}),
            response({"paging": {"total": 0, "offset": 0}, "results": []}),
        ]
    )
    reader = MercadoSalesReader(Tokens(), meter(runtime, fake, "销售与售后"))

    @metered("销售与售后", "订单查询")
    def orders(context, account_key):
        return reader.fetch_orders(
            account(), date_from="2026-10-01T00:00:00Z", date_to="2026-10-08T00:00:00Z"
        )

    ctx = ExecutionContext("machine:synthetic-only", Source.WEB)
    assert orders(ctx, "synthetic-shop")["orders"] == []
    data = usage_store(runtime).report(source="机器授权", by="endpoint")
    assert data["sent"] == len(fake.calls) == 2
    assert data["count"] == 1 and data["retries"] == 0
    assert data["ranked"] == [["GET /orders/search", 1], ["GET /users/me", 1]]
    assert "synthetic-only" not in str(data)
