"""Regression checks for event-loop isolation and bounded shipment hydration."""
import asyncio
import threading

import httpx

from test_channel_inventory_api import api
from test_sales_workbench_integration import SQLiteDatabase, SQLiteSalesWorkbenchRepository
from commerce_ops.web.security.gate import SecurityGate


def test_gate_runs_outside_event_loop(api, monkeypatch):
    app, _ = api
    seen = []
    inspect = SecurityGate.inspect

    def watch(self, scope):
        seen.append(threading.get_ident())
        return inspect(self, scope)

    monkeypatch.setattr(SecurityGate, "inspect", watch)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("testclient", 1)),
                                     base_url="http://testserver") as client:
            r = await client.get("/api/v1/channel/inventory/accounts", headers={"X-Authenticated-User": "dana"})
            assert r.status_code == 200
            assert seen and threading.get_ident() not in seen

    asyncio.run(check())


def test_shipment_hydration_is_page_bounded(tmp_path, monkeypatch):
    db = SQLiteDatabase(tmp_path / "pages.db")
    db.migrate()
    from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelAccountRepository
    from commerce_ops.application.channel.accounts import ChannelAccount, Channel
    SQLiteChannelAccountRepository(db).create(ChannelAccount(Channel.MERCADO_LIBRE,"ml-one","Synthetic","invalid-ref"))
    conn = db.connect()
    try:
        with db.transaction(conn):
            for i in range(1, 8):
                stamp = f"2026-01-0{i}T14:00:00+00:00"
                conn.execute("INSERT INTO sales_shipments(account_key,shipment_id,status,substatus,logistic_type,mode,tracking_number,tracking_method,date_created,sla_status,history_json,fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                             ("ml-one",str(i),"ready_to_ship","ready_to_print","self_service","me2","track","meli",stamp,"unknown","[]",stamp))
                conn.execute("INSERT INTO sales_orders(account_key,order_id,status,date_created,total_amount,paid_amount,currency_id,shipment_id,item_rows_json,payments_json,fetched_at,warnings_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                             ("ml-one",str(i),"paid",stamp,"25","25","CLP",str(i),"[]","[]",stamp,"[]"))
    finally:
        conn.close()
    repo = SQLiteSalesWorkbenchRepository(db)
    hydrate = repo._sales_repository._hydrate_shipments
    seen = []
    def track(self, conn, rows):
        seen.extend(row["shipment_id"] for row in rows)
        return hydrate(conn, rows)
    monkeypatch.setattr(type(repo._sales_repository), "_hydrate_shipments", track)
    rows = repo.query([dict(channel_account_key="ml-one",channel="mercado_libre",display_name="test")],
                      view="shipments", page=3, page_size=2)
    assert rows["total"] == 7
    assert [r["shipment_id"] for r in rows["items"]] == ["3", "2"]
    assert seen == ["3", "2"]
    SQLiteChannelAccountRepository(db).create(ChannelAccount(Channel.PARIS, "pa-one", "Synthetic", "invalid-ref"))
    conn = db.connect()
    try:
        conn.execute("""INSERT INTO paris_sales_suborders(account_key,origin_order_number,suborder_number,
                     remote_suborder_id,status_mapping,created_at,items_json,fetched_at)
                     VALUES('pa-one','P','4','R','unverified','2026-01-04T20:00:00+00:00','[]','2026-01-05')""")
    finally:
        conn.close()
    accounts = [dict(channel_account_key="ml-one", channel="mercado_libre", display_name="ML"),
                dict(channel_account_key="pa-one", channel="paris", display_name="Paris")]
    seen.clear()
    page = repo.query(accounts, view="shipments", page=2, page_size=2)
    assert page["total"] == 8 and seen == ["5"]
    assert [item["channel"] for item in page["items"]] == ["mercado_libre", "paris"]
    assert all("_order_time" not in item for item in page["items"])
    assert repo.query(accounts, view="shipments", page=3, page_size=2)["items"][0]["shipment_id"] == "4"


def test_slow_log_uses_route_name_only(api, monkeypatch, caplog):
    from fastapi.testclient import TestClient
    import importlib
    module = importlib.import_module("commerce_ops.web.app")
    clock = iter([1.0, 1.125, 1.25, 2.5])
    monkeypatch.setattr(module, "monotonic", lambda: next(clock))
    app, _ = api
    r = TestClient(app).get("/api/v1/channel/inventory/accounts/private-shop/catalog?product_key=private-product",
                            headers={"X-Authenticated-User": "dana"})
    assert r.status_code == 200
    assert "identity_queue_ms=125 identity_work_ms=125" in caplog.text
    assert "route=channel_inventory_catalog status=200 identity_ms=250 elapsed_ms=1500" in caplog.text
    assert all(value not in caplog.text for value in ("private-shop", "private-product", "dana"))


def test_identity_rejection_does_not_queue_behind_busy_channel_workers(api):
    from anyio import to_thread
    app, _ = api

    async def check():
        limiter = to_thread.current_default_thread_limiter()
        previous = limiter.total_tokens
        try:
            limiter.total_tokens = 1
            async with limiter, httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("testclient", 1)),
                base_url="http://testserver",
            ) as client:
                result = await asyncio.wait_for(client.get("/api/v1/channel/inventory/accounts"), 1)
                assert result.status_code in (401, 403)
        finally:
            limiter.total_tokens = previous

    asyncio.run(check())
