"""Offline multi-process and exact-account rate controls. Synthetic data only."""
# ruff: noqa: F811 -- imported pytest fixtures

from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context
from time import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from commerce_ops.application.api_usage import Task, metered
from commerce_ops.application.contracts import PermissionDeniedError
from commerce_ops.application.request_policy import priority, retry_seconds
from commerce_ops.cli.usage_composition import meter, usage_store
from commerce_ops.infrastructure.sales.mercado_reader import MercadoSalesReader
from commerce_ops.infrastructure.sqlite.api_dispatch import Dispatch
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.usage_transport import MeteredTransport
from mercado_ops.adapters.v2.adapter import MercadoChannelAdapter
from mercado_ops.adapters.v2.transport import FakeHttpTransport, HttpFailure
from test_api_usage import (
    API,
    X_AUTHENTICATED_USER,
    runtime,  # noqa: F401
    web,
)
from test_listing_monitor import listing
from test_sales_aftersales import repo  # noqa: F401
from test_sales_reader import Tokens, account, response

ROUTE = "GET /post-purchase/v2/claims/{id}/returns"
ARGS = (ROUTE, "A", "CLI", 2)
T = 1798456800


def _compete(root):
    rt = NS(
        data_paths=NS(real_data_root=root),
        database=SQLiteDatabase(root / "test.db"),
        maintenance_gate=Mock(),
    )
    return bool(Dispatch(usage_store(rt)).admit(*ARGS, 120, now=T)[0])


def test_process_leases(runtime):
    with ProcessPoolExecutor(3, mp_context=get_context("spawn")) as pool:
        assert sum(pool.map(_compete, [runtime.data_paths.real_data_root] * 6)) == 1
    ctl = Dispatch(usage_store(runtime))
    assert ctl.admit(ROUTE, "B", "网页", 1, 120, now=T + 60)[0] is None
    assert ctl.admit(*ARGS, 120, now=T + 121)[0]


def test_shared_cooldown_probe_recovery(runtime):
    ctl = Dispatch(usage_store(runtime))
    lease, _ = ctl.admit(*ARGS, 120, now=T)
    ctl.finish(*ARGS, lease, 429, 0, 420, now=T + 1)
    assert ctl.admit(*ARGS, 120, now=T + 301)[1] == 120
    assert ctl.admit("GET /items/{id}", "A", "CLI", 2, 120, now=T + 301)[0]
    probe, _ = ctl.admit(*ARGS, 120, now=T + 421)
    assert probe and not ctl.admit(*ARGS, 120, now=T + 422)[0]
    ctl.finish(*ARGS, probe, 200, 0, 0, now=T + 423)
    assert not ctl.admit(*ARGS, 120, now=T + 455)[0]
    lease, _ = ctl.admit(*ARGS, 120, now=T + 1350)
    ctl.finish(*ARGS, lease, 200, 0, 0, now=T + 1351)
    assert ctl.admit(*ARGS, 120, now=T + 1380)[0]
    assert retry_seconds("Mon, 28 Dec 2026 00:00:30 GMT", 1798416000) == 30
    assert retry_seconds("n/a", T) == 0
    assert priority("GET /shipment_labels", "", "网页") == 0


def test_exact_window_report_and_admin(runtime):
    store = usage_store(runtime)
    start = time() - 120
    store.record(
        Task("sales", "sample", "A", "CLI", "test"),
        [
            (start, ROUTE, 200, 10, ""),
            (start + 55, ROUTE, 429, 15, ""),
            (start + 60, ROUTE, 200, 20, ""),
            (start + 61, "GET /users/me", 200, 23, ""),
        ],
        True,
        0,
    )
    with web(runtime) as client:
        for actor in ("viewer", "editor", "publisher"):
            assert (
                client.get(
                    API + "?analysis=true", headers={X_AUTHENTICATED_USER: actor}
                ).status_code
                == 403
            )
        r = client.get(
            API + "?analysis=true&shop=A&span=近%207%20天",
            headers={X_AUTHENTICATED_USER: "admin"},
        )
        assert r.status_code == 200
        top = r.json()["data"]["routes"][0]
        assert (
            top["sent"],
            top["limited"],
            top["peak"],
            top["latency"],
            top["affected"],
        ) == (3, 1, 2, [15, 20, 20], 1)
        assert top["recovered"] == start + 60
    assert (
        store.report(
            span="近 7 天", status="触发 429", by="endpoint", group="GET /users/me"
        )["matched"]
        == 0
    )
    assert not store.analysis("近 7 天", "B", "")["routes"]


def test_outbox_order_and_recovery(runtime, monkeypatch):
    from commerce_ops.application.contracts import ConfigurationError

    store = usage_store(runtime)
    task = Task("sales", "test", "A", "CLI", "actor")
    events = [(time(), ROUTE, 200, 10, "")]
    with monkeypatch.context() as mp:
        mp.setattr(store, "_record", Mock(side_effect=ConfigurationError("fixture")))
        store.record(task, events, False, 0)
        store.record(task, events, False, 0)
        assert store.analysis("今天", "", "")["pending"] == 1
    task.batch = 1
    store.record(task, events, True, 0)
    assert store.analysis("今天", "", "")["pending"] == 0
    assert store.report(span="近 7 天")["sent"] == 2


def test_local_delay_never_sends_or_counts_as_remote(runtime):
    store = usage_store(runtime)
    fake = FakeHttpTransport(responses=[response({}, 429), response({})])
    t = MeteredTransport(fake, store, "销售", Dispatch(store))
    for i in range(2):
        with pytest.raises(HttpFailure) as exc:
            t.request(
                "GET",
                "https://api.mercadolibre.com/post-purchase/v2/claims/100/returns",
                headers={},
                body_bytes=None,
            )
        assert bool(getattr(exc.value, "local_deferred", False)) == bool(i)
    row = store.analysis("近 7 天", "", "")["routes"][0]
    assert row["limited"] == row["blocked"] == row["sent"] == len(fake.calls) == 1
    runtime.maintenance_gate.require_write_allowed_in_transaction.side_effect = (
        PermissionDeniedError("denied")
    )
    with pytest.raises(PermissionDeniedError):
        t.request(
            "PUT",
            "https://api.mercadolibre.com/items/MLC123",
            headers={},
            body_bytes=b"{}",
        )
    assert len(fake.calls) == 1


def test_batch_member_validation():
    body = {
        "id": "MLC1",
        "site_id": "MLC",
        "seller_id": 7,
        "status": "active",
        "available_quantity": 4,
        "sub_status": [],
        "variations": [],
    }
    docs = [
        {"code": 200, "body": body},
        {"code": 200, "body": dict(body, id="MLC2", seller_id=77)},
        {"code": 404, "body": {}},
        {"code": 200, "body": dict(body, id="MLC4", status="under_review")},
    ]
    fake = FakeHttpTransport(
        responses=[response({"id": 7, "site_id": "MLC"}), response(docs)]
    )
    adapter = MercadoChannelAdapter(transport=fake, token_provider=Tokens())
    rows = adapter.read_stock_batch(account(), [listing(str(i)) for i in range(1, 5)])
    assert list(rows) == ["MLC1"] and rows["MLC1"].values["available_quantity"] == 4
    assert (
        len(fake.calls) == 2
        and "items/bulk?ids=MLC1,MLC2,MLC3,MLC4" in fake.calls[-1]["url"]
    )


def test_task_memo_rotation():
    tokens = Mock()
    tokens.token_for.side_effect = ["first", "first", "second", "second"]
    fake = FakeHttpTransport(
        responses=[response({"id": 1}), response({"id": 2}), response({"id": 2})]
    )
    reader = MercadoSalesReader(tokens, fake)

    @metered("销售与售后", "销售增量同步")
    def check(account, n):
        return [reader._seller(reader._run(account)) for _ in range(n)]

    assert check(account(), 3) == ["1", "1", "2"]
    assert check(account(), 1) == ["2"]
    assert len(fake.calls) == 3


def test_batch_workflow_restart_backfill(tmp_path):
    from commerce_ops.application.channel.listing_monitor import ListingMonitor
    from test_listing_monitor import account as shop
    from test_listing_monitor import now
    from test_stock_refresh import queue

    q = queue(tmp_path)
    rows = [listing(str(i)) for i in range(1, 23)]
    query = NS(
        list_accounts=lambda ctx: [shop],
        list_listings_for_account=lambda ctx, key: rows,
    )
    past = now - timedelta(days=2)
    snaps = {
        r.listing_key: NS(
            **vars(r),
            observed_at=past,
            values={
                "status": "active",
                "moderation.query_status": "succeeded",
                "moderation.observed_at": past.isoformat(),
            },
        )
        for r in rows
    }
    live = Mock()
    live.stock_batch.side_effect = lambda shop, items: {
        r.external_listing_id for r in items[1:]
    }
    live.query.return_value = NS(is_current=True, snapshot=NS(values={}))

    def tick(t):
        return ListingMonitor(
            query, NS(get_many=lambda *_: snaps), live, lambda: t, q
        ).tick()

    assert tick(now) == "observed"
    assert len(live.stock_batch.call_args.args[1]) == 20
    assert not q.pending(now)
    t = now + timedelta(seconds=61)
    assert set(q.pending(t)) == {("shop", "MLC1")}
    assert tick(t) == "observed"
    live.query.assert_called_once_with(shop, rows[0])
    assert not q.pending(t)


def test_local_deferral_resumes_without_account_penalty(repo):
    from test_sales_aftersales import (
        _case_summary,
        _context,
        _sales_service,
        _UnusedGateway,
    )

    _, store = repo
    now = datetime(2026, 10, 10, tzinfo=UTC)
    calls = []

    class Gateway(_UnusedGateway):
        def search_aftersales(self, account, *, offset, limit, deadline=None):
            return {
                "items": [_case_summary("91")],
                "paging": {"total": 1, "offset": offset},
                "complete": True,
            }

        def get_aftersales_detail(self, account, claim_id):
            calls.append("detail")
            snap = {
                "account_key": "acct-1",
                "resource_kind": "claim_detail",
                "resource_id": claim_id,
                "payload": {"id": claim_id},
                "source": "claim_detail",
                "complete": True,
            }
            return {
                "claim_id": claim_id,
                "fields": {"title": "test"},
                "snapshot": snap,
                "complete": True,
            }

        def fetch_aftersales_returns(self, account, claim_id):
            calls.append("returns")
            if len(calls) == 2:
                exc = RuntimeError()
                exc.code = "local_quota_deferred"
                raise exc
            return {"returns": [], "snapshots": [], "complete": True}

    service = _sales_service(store, gateway=Gateway(), clock=lambda: now)

    def step():
        return service.sync_aftersales_account(_context(), "acct-1")

    interrupted = step()
    assert (
        interrupted["next_offset"] == 0
        and interrupted["last_error_code"] == "local_quota_deferred"
    )
    assert step()["status"] == "complete"
    assert calls == ["detail", "returns", "returns"]


def test_write_throttled_never_replayed(runtime):
    transport = FakeHttpTransport(responses=[response({}, 429), response({})])
    store = usage_store(runtime)
    t = MeteredTransport(transport, store, "刊登", Dispatch(store))
    for _ in range(2):
        with pytest.raises(HttpFailure):
            t.request(
                "POST",
                "https://api.mercadolibre.com/items",
                headers={},
                body_bytes=b"{}",
            )
    assert len(transport.calls) == 1
    assert store.analysis("近 7 天", "", "")["routes"][0]["sent"] == 1


def test_batch_bridge_contract():
    from commerce_ops.adapters.channel.bridge import ChannelAdapterBridge
    from test_listing_monitor import account as shop

    body = {
        "id": "MLC1",
        "site_id": "MLC",
        "seller_id": 7,
        "status": "active",
        "available_quantity": 4,
        "sub_status": [],
        "variations": [],
    }
    fake = FakeHttpTransport(
        responses=[
            response({"id": 7, "site_id": "MLC"}),
            response([{"code": 200, "body": body}]),
        ]
    )
    adapter = MercadoChannelAdapter(transport=fake, token_provider=Tokens())
    bridge = ChannelAdapterBridge(adapter=adapter, channel=shop.channel)
    result = bridge.read_stock_batch(account(), [listing("1"), listing("2")])
    assert (
        list(result) == ["MLC1"]
        and result["MLC1"].values["moderation.query_status"] == "skipped"
    )


def test_report_uses_stable_ties_across_pages(runtime):
    store = usage_store(runtime)
    instant = time() - 4
    task = Task("sample", "example", "A", "CLI", "test")
    for i in range(17):
        task.batch = i
        store.record(task, [(instant, ROUTE, 200, 5, "")] * 128, i == 16, 0)
    row = store.analysis("近 7 天", "A", "CLI")["routes"][0]
    assert row["peak"] == row["sent"] == 2176


def test_production_composition_and_priority_headroom(runtime):
    from commerce_ops.infrastructure.sales import MercadoSalesTransport

    for raw in (None, MercadoSalesTransport()):
        live = meter(runtime, raw, "测试")
        assert isinstance(live.dispatch, Dispatch)
        assert meter(runtime, live, "测试") is live
        assert not live.dispatch.file.exists()
    ctl = live.dispatch
    for n in range(12):
        assert ctl.admit(f"GET /group{n}", "A", "CLI", 3, 120, now=T)[0]
    assert not ctl.admit("GET /items", "A", "CLI", 3, 120, now=T)[0]
    assert ctl.admit("GET /shipment_labels", "A", "CLI", 0, 120, now=T)[0]


def test_meter_lock_contention_and_isolated_restore(runtime, tmp_path):
    import sqlite3
    from contextlib import closing

    store = usage_store(runtime)
    ctl = Dispatch(store)
    events = [(time(), ROUTE, 200, 8, "")]
    store.record(Task("sales", "first", "A", "CLI", "tester"), events, True, 0)
    pending = Task("sales", "second", "A", "CLI", "tester")
    pending.memo["identity"] = "fixture-not-for-storage"
    with closing(sqlite3.connect(store.file)) as locker:
        locker.execute("BEGIN IMMEDIATE")
        store.record(pending, events, True, 0)
        assert store.analysis("近 7 天", "", "")["pending"] == 1
    with ctl._open() as control:
        assert (
            "fixture-not-for-storage"
            not in control.execute("SELECT data FROM backlog").fetchone()[0]
        )
        assert control.execute("SELECT kind FROM faults").fetchone()[0] == "SQLITE_BUSY"
    store.record(Task("sales", "third", "A", "CLI", "tester"), events, True, 0)
    assert store.analysis("近 7 天", "", "")["pending"] == 0
    assert store.report(span="近 7 天")["sent"] == 3
    for file in (store.file, ctl.file):
        assert file.stat().st_mode & 0o777 == 0o600
        with (
            closing(sqlite3.connect(file)) as db,
            closing(sqlite3.connect(tmp_path / ("restored-" + file.name))) as restored,
        ):
            db.backup(restored)
            assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert restored.execute("PRAGMA foreign_key_check").fetchall() == []
            if file == store.file:
                assert (
                    restored.execute("SELECT count(*) FROM attempt").fetchone()[0] == 3
                )


@pytest.mark.parametrize(
    ("status", "sub", "age", "changed", "due"),
    [
        ("shipped", None, 12, False, False),
        ("shipped", None, 31, False, True),
        ("shipped", "exception", 12, False, True),
        ("in_transit", None, 12, True, True),
        ("handling", None, 12, False, True),
        ("delivered", None, 31, True, False),
    ],
)
def test_shipment_refresh_pacing(repo, status, sub, age, changed, due):
    from commerce_ops.infrastructure.sqlite.sales_repository import encode_datetime
    from test_sales_aftersales import _context, _Gate, _order

    _, store = repo
    now = datetime(2026, 10, 10, tzinfo=UTC)
    at = now - timedelta(minutes=age)
    order = _order("acct-1", "o1", "paid")
    order["shipment_id"] = "ship"
    store.upsert_orders(
        "acct-1",
        [order],
        now if changed else at,
        context=_context(),
        write_gate=_Gate(),
    )
    store.upsert_shipment(
        "acct-1",
        {
            "account_key": "acct-1",
            "shipment_id": "ship",
            "status": status,
            "substatus": sub,
            "date_created": "2026-10-09T10:00:00Z",
            "history": [],
        },
        at,
        context=_context(),
        write_gate=_Gate(),
    )
    cutoff = encode_datetime(now - timedelta(minutes=5))
    assert (
        bool(store.list_shipments_to_refresh("acct-1", limit=2, stale_before=cutoff))
        == due
    )
    assert store.shipment_refresh_remaining("acct-1", cutoff) == due


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", "MLC2"),
        ("site_id", "MLA"),
        ("seller_id", 8),
        ("available_quantity", True),
    ],
)
def test_singleton_checks_same_identity_as_batch(field, value):
    doc = {
        "id": "MLC1",
        "site_id": "MLC",
        "seller_id": 7,
        "status": "active",
        "sub_status": [],
        "variations": [],
        "available_quantity": 3,
    }
    doc[field] = value
    fake = FakeHttpTransport(
        responses=[response({"id": 7, "site_id": "MLC"}), response(doc)]
    )
    adapter = MercadoChannelAdapter(transport=fake, token_provider=Tokens())
    assert adapter.read_stock_batch(account(), [listing("1")]) == {}


def test_busy_feedback_preserves_429_cooldown(runtime, monkeypatch):
    from commerce_ops.application.contracts import ConfigurationError

    ctl = Dispatch(usage_store(runtime))
    lease, _ = ctl.admit(*ARGS, 120, now=T)
    busy = ConfigurationError("busy")
    busy.failure_kind = "SQLITE_BUSY"
    update = ctl._finish
    feedback = Mock(side_effect=[busy, busy, None])
    monkeypatch.setattr(ctl, "_finish", lambda *a, **kw: feedback() or update(*a, **kw))
    ctl.finish(*ARGS, lease, 429, 0, 420, now=T + 1)
    assert feedback.call_count == 3
    assert ctl.admit(*ARGS, 120, now=T + 301)[1] == 120


@pytest.mark.parametrize("kind,count", [("SQLITE_LOCKED", 3), ("SQLITE_CORRUPT", 1)])
def test_feedback_stops_on_error(runtime, monkeypatch, kind, count):
    from commerce_ops.application.contracts import ConfigurationError

    ctl = Dispatch(usage_store(runtime))
    failure = ConfigurationError("test")
    failure.failure_kind = kind
    update = Mock(side_effect=failure)
    monkeypatch.setattr(ctl, "_finish", update)
    with pytest.raises(ConfigurationError):
        ctl.finish(*ARGS, "lease", 429, 0, 420)
    assert update.call_count == count
