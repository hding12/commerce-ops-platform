from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import sqlite3
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from commerce_ops.application.market_trends import MarketTrends
from commerce_ops.application.market_monitor import directory, weeks_at
from commerce_ops.application.contracts import (
    Role,
    Capability,
    ExecutionContext,
    Source,
    PermissionDeniedError,
    ConflictError,
    ConfigurationError,
)
from commerce_ops.application.channel.accounts import ChannelAccountStatus, Channel
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.market_archive import MarketArchive
from commerce_ops.infrastructure.costing.mercado_gateway import (
    MercadoCostingGatewayError,
    MercadoCostingGateway,
)
from commerce_ops.web import (
    FixedUserAccessResolver,
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
    create_app,
)


@pytest.fixture()
def case(tmp_path):
    account = NS(
        channel_account_key="shop",
        channel=Channel.MERCADO_LIBRE,
        status=ChannelAccountStatus.ENABLED,
        config_profile={},
    )
    gate = Mock()
    repo = MarketArchive(
        NS(real_data_root=str(tmp_path)), SQLiteDatabase(tmp_path / "test.sqlite"), gate
    )
    clock = Mock(return_value=datetime(2026, 12, 23, 14, tzinfo=timezone.utc))
    channels = Mock()
    channels.get_account.return_value = account
    channels.list_listings_for_account.return_value = []
    channels.list_plans_for_account.return_value = []
    access = Mock()
    access.authorized_ml_account.return_value = account
    gateway = Mock()
    gateway.market_sample.return_value = (
        [dict(keyword="sol")],
        [dict(id="MLC1", name="Lámparas")],
    )
    user = Mock()
    user.resolve.return_value = Role.ADMIN
    ctx = ExecutionContext(
        "owner", Source.WEB, frozenset({Capability.ADMIN, Capability.READ})
    )
    service = MarketTrends(access, channels, gateway, repo, clock)
    access.market_trends.return_value = service
    return NS(**locals(), m=service.monitor())


def test_local_week_and_directory():
    assert (
        weeks_at(datetime(2027, 1, 4, 2, 59, tzinfo=timezone.utc))[-1] == "2026-12-28"
    )
    assert weeks_at(datetime(2027, 1, 4, 3, tzinfo=timezone.utc))[-1] == "2027-01-04"
    assert (
        directory(
            dict(
                id="MLC12",
                name="example",
                total_items_in_this_category=0,
                children_categories=[],
            ),
            "MLC12",
        )[0][-1]
        == 0
    )
    with pytest.raises(Exception):
        directory([dict(id="MLA1", name="x")], "MLC")


def test_gateway_paths_and_throttling(case):
    a = case.account
    a.credential_ref = "test"
    t = Mock()
    g = MercadoCostingGateway(NS(token_for=lambda _: "test"), t)
    for category, path in [
        ("MLC", "sites/MLC/categories"),
        ("MLC1", "categories/MLC1"),
    ]:
        t.request.side_effect = [
            NS(status=200, body_bytes=b'{"site_id":"MLC","id":1}'),
            NS(status=200, body_bytes=b"[]"),
            NS(status=429),
        ]
        with pytest.raises(MercadoCostingGatewayError) as e:
            g.market_sample(a, category)
        assert e.value.status == 429 and t.request.call_args.args[1].endswith(path)
        assert (
            t.request.call_args_list[-2]
            .args[1]
            .endswith("/trends/MLC" + ("/MLC1" if category == "MLC1" else ""))
        )
    with pytest.raises(MercadoCostingGatewayError):
        g.market_sample(a, "MLC1/../../")


def test_weekly_scope_and_replay(case):
    x = case
    assert x.m.tick(x.user) == "idle" and not x.repo.file.exists()
    args = (x.ctx, "shop", "schedule", "MLC", "", True, 0, "idempotent")
    for i in range(2):
        x.m.modify(*args)
    with pytest.raises(ConflictError):
        x.m.modify(*args[:-1], "otherkey")
    x.user.resolve.return_value = Role.VIEWER
    assert x.m.tick(x.user) == "idle"
    x.user.resolve.return_value = Role.ADMIN
    assert x.m.tick(x.user) == "ok"
    d = x.m.overview(x.ctx, "shop")
    assert d["directory"]["MLC1"]["name"] == "Lámparas"
    assert x.m.tick(x.user) == "cooldown"
    x.clock.return_value += timedelta(seconds=32)
    x.gateway.market_sample.return_value = (
        [],
        dict(id="MLC1", name="abc", total_items_in_this_category=123),
    )
    assert x.m.tick(x.user) == "ok" and x.m.tick(x.user) == "idle"
    assert x.service.read(x.ctx, "shop", "MLC1")["rows"] == []
    assert not x.gateway.trends.called
    x.m.modify(x.ctx, "shop", "star", "MLC1", "abc", True, 0, "unique-star")
    assert (
        not x.repo.settings("shop", "other")["stars"]
        and not x.repo.settings("other", "owner")["stars"]
    )
    assert x.repo.settings("shop", "owner")["stars"][0]["enabled"]
    x.clock.return_value += timedelta(hours=2)
    x.gateway.market_sample.side_effect = MercadoCostingGatewayError("unavailable", 429)
    assert x.m.collect(x.ctx, x.account, "MLC1", True)["status"] == "limited"
    assert x.m.overview(x.ctx, "shop")["history"]["MLC1"][d["weeks"][-1]]["rows"] == []
    x.clock.return_value += timedelta(seconds=90)
    assert x.m.collect(x.ctx, x.account, "MLC2", True)["status"] == "cooldown"


def test_gate_symlink_and_backup(case, tmp_path):
    x = case
    x.gate.require_write_allowed_in_transaction.side_effect = PermissionDeniedError(
        "read only"
    )
    with pytest.raises(PermissionDeniedError):
        x.m.collect(x.ctx, x.account, "MLC")
    assert not x.repo.file.exists() and not x.gateway.market_sample.called
    x.gate.require_write_allowed_in_transaction.side_effect = None
    for _ in range(2):
        assert x.m.collect(x.ctx, x.account, "MLC", True)["status"] == "ok"
        x.clock.return_value += timedelta(hours=2)
    with (
        sqlite3.connect(x.repo.file) as src,
        sqlite3.connect(tmp_path / "backup") as dest,
    ):
        src.backup(dest)
        assert dest.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert dest.execute("SELECT COUNT(*) FROM observation").fetchone() == (1,)
        assert dest.execute("SELECT COUNT(*) FROM attempt").fetchone() == (2,)
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / ".market-v1").symlink_to(
        x.repo.folder, target_is_directory=True
    )
    unsafe = MarketArchive(
        NS(real_data_root=str(tmp_path / "other")), x.repo.database, x.gate
    )
    with pytest.raises(ConfigurationError):
        unsafe.schedules()


def test_web_guard(case):
    x = case
    app = create_app(
        resolve_user_role=FixedUserAccessResolver(
            {"viewer": Role.VIEWER, "admin": Role.ADMIN}
        ),
        csrf_secret="synthetic-test-01234567890123456789",
        trusted_proxy_hosts={"testclient", "127.0.0.1"},
        allowed_hosts={"testserver"},
        costing_service=x.access,
    )
    client = TestClient(app, headers={X_AUTHENTICATED_USER: "viewer"})
    path = "/api/market/monitor?account=shop"
    data = dict(action="star", category="MLC1", word="luz", revision=0, enabled=True)
    assert client.post(path, json=data).status_code in (400, 403)

    def headers(actor):
        return {
            X_AUTHENTICATED_USER: actor,
            X_CSRF_TOKEN: app.state.csrf.issue(actor=actor, host="testserver"),
            X_IDEMPOTENCY_KEY: "market-test-action-key",
            "Origin": "http://testserver",
        }

    assert client.post(path, headers=headers("viewer"), json=data).status_code == 200
    assert (
        client.get("/api/market/overview?account=shop").json()["stars"][0]["word"]
        == "luz"
    )
    assert (
        client.post(
            path, headers=headers("viewer"), json={**data, "action": "refresh"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            path, headers=headers("admin"), json={**data, "action": "schedule"}
        ).status_code
        == 200
    )
    x.access.authorized_ml_account.side_effect = PermissionDeniedError("denied")
    assert client.get("/api/market/overview?account=other").status_code == 403
    assert client.post(path, headers=headers("admin"), json=data).status_code == 403


@pytest.mark.parametrize("raises", [True, False])
def test_no_public_shared_until_next_chile_week(case, raises):
    from mercado_ops.adapters.v2.transport import HttpFailure
    from commerce_ops.application.costing.contracts import CostingGatewayError
    x = case
    x.account.credential_ref = "test"
    transport = Mock()
    x.service.gateway = MercadoCostingGateway(NS(token_for=lambda _: "test"), transport)
    body = b'{"message":"Not found public trends.","status":404}'
    transport.request.side_effect = [
        NS(status=200, body_bytes=b'{"site_id":"MLC","id":1}'),
        HttpFailure(404, body) if raises else NS(status=404, body_bytes=body),
    ]
    assert x.m.collect(x.ctx, x.account, "MLC1")["status"] == "no_public"
    assert x.m.overview(x.ctx, "shop")["last"]["MLC1"]["status"] == "no_public"
    x.clock.return_value += timedelta(days=1)
    assert x.m.modify(x.ctx, "shop", "refresh", "MLC1", "", False, 0, "manual")["status"] == "cached"
    with pytest.raises(CostingGatewayError, match="no_public_trends"):
        x.service.read(x.ctx, "shop", "MLC1")
    assert transport.request.call_count == 2
    now = int(x.clock().timestamp())
    assert x.repo.due("other", ["MLC1"], "2026-12-21", now) is None
    assert x.repo.due("shop", ["MLC1"], "2026-12-28", now + 604800) == "MLC1"


@pytest.mark.parametrize(("status", "expected"), [(404, "missing"), (429, "limited"), (403, "auth"), (503, "failed")])
def test_transport_failure_not_public_absence(case, status, expected):
    from mercado_ops.adapters.v2.transport import HttpFailure
    case.account.credential_ref = "test"
    transport = Mock()
    case.service.gateway = MercadoCostingGateway(NS(token_for=lambda _: "test"), transport)
    transport.request.side_effect = [
        NS(status=200, body_bytes=b'{"site_id":"MLC","id":1}'),
        HttpFailure(status, b'{"message":"other error"}'),
    ]
    assert case.m.collect(case.ctx, case.account, "MLC1")["status"] == expected
