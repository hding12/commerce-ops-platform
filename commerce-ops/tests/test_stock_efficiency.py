"""Measure real adapters, application and SQLite claims with synthetic transports."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from dataclasses import replace
from types import SimpleNamespace

import pytest

from commerce_ops.application.contracts import Capability
from commerce_ops.infrastructure.paris_channel_inventory_gateway import RoutedDirectStockGateway
from test_direct_channel_stock import setup, context
from test_channel_inventory_gateway import FakeTransport, listing, gateway
from test_paris_channel_inventory_gateway import setup as paris_setup


def submit(service, target, change=lambda: None):
    editor = context("editor", {Capability.READ, Capability.PRODUCT_WRITE}, "preview")
    plan = service.preview(editor, "acct-1", [target], "synthetic")
    assert plan["rows"][0]["status"] == "READY"
    change()
    publisher = context("publisher", {Capability.READ, Capability.CHANNEL_PUBLISH}, "confirm")
    result = service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"])
    assert service.confirm(publisher, "acct-1", plan["plan_id"], plan["version"])["status"] == result["status"]
    return result["rows"][0]["status"]


@pytest.mark.parametrize("case", ["ok", "changed", "membership", "sku", "disconnect", "blocked"])
def test_ml_save_one_complete_preflight(tmp_path, case):
    service, _, _ = setup(tmp_path)
    service._accounts.account = replace(service._accounts.account, credential_ref="credential-ref")
    stock = {"id":"MLCU8","user_id":123,"locations":[{"type":"selling_address","quantity":8}]}
    class Transport(FakeTransport):
        def request(self, method, url, **kwargs):
            response = super().request(method, url, **kwargs)
            if case == "blocked" and sum(c["url"].endswith("/stock") for c in self.calls) == 2:
                def denied(*args):
                    del service._write_gate.require_write_allowed
                    raise PermissionError("maintenance")
                service._write_gate.require_write_allowed = denied
            if method == "PUT":
                if case == "disconnect":
                    raise TimeoutError()
                self.item["available_quantity"] = stock["locations"][0]["quantity"] = 3
            return response
    transport = Transport(item=listing(user_product_id="MLCU8"), extra=[
        {"paging":{"total":1,"offset":0,"limit":50},"results":["MLC100"]}, *([stock] * 4)])
    service._gateway = RoutedDirectStockGateway(gateway(transport), None)
    def change():
        if case == "sku":
            transport.item["seller_custom_field"] = "CHANGED-SKU"
        if case == "changed":
            transport.item["available_quantity"] = 9
        if case == "membership":
            transport.last_search["results"] = ["MLC101"]
    status = submit(service, {"item_id":"MLC100","quantity":3,"expected_quantity":8}, change)
    assert status == {"ok":"SUCCEEDED","disconnect":"UNKNOWN","blocked":"UNKNOWN"}.get(case, "STALE")
    assert sum(c["method"] == "PUT" for c in transport.calls) == int(case in ("ok","disconnect"))
    if case == "ok":
        assert sum(c["method"] == "GET" for c in transport.calls) == 18


@pytest.mark.parametrize("changed", [False, True])
def test_paris_save_one_complete_preflight(tmp_path, changed):
    service, _, _ = setup(tmp_path)
    paris, account, public = paris_setup()
    public.product["id"] = "MKTEST0001"
    service._accounts.account = replace(account, channel_account_key="acct-1")
    service._gateway = RoutedDirectStockGateway(None, paris)
    original = public.set_stock
    def update(rows):
        public.pages[0]["skus"][0].update(quantity=0, availableStock=0)
        return original(rows)
    public.set_stock = update
    def change():
        if changed:
            public.pages[0]["skus"][0]["warehouseName"] = "Different"
    status = submit(service, {"item_id":"MKTEST0001","variation_id":"7","quantity":0,"expected_quantity":4}, change)
    assert status == ("STALE" if changed else "SUCCEEDED")
    assert len(public.writes) == int(not changed)
    assert len(public.calls) == (4 if changed else 6)


def test_read_limits_are_per_account_and_release_after_failure():
    entered = [Event() for _ in range(4)]
    release = Event()
    def read(account, i):
        entered[i].set()
        if i in (0, 1):
            assert release.wait(3)
        if i == 0:
            raise ValueError()
    router = RoutedDirectStockGateway(SimpleNamespace(read_many=read), None)
    a, b = [SimpleNamespace(channel="mercado_libre",channel_account_key=k) for k in ("a","b")]
    with ThreadPoolExecutor(4) as pool:
        first = pool.submit(router.read_many, a, 0)
        pool.submit(router.read_many, a, 1)
        assert entered[0].wait(1) and entered[1].wait(1)
        third = pool.submit(router.read_many, a, 2)
        pool.submit(router.read_many, b, 3)
        try:
            assert entered[3].wait(1) and not entered[2].is_set()
        finally:
            release.set()
        with pytest.raises(ValueError):
            first.result()
        third.result()
        assert entered[2].is_set()
