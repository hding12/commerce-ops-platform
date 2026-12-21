from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest
from commerce_ops.application.product import operating_data as op
from commerce_ops.application.system.product_access import ProductReadContext, READ_V2
from commerce_ops.application.contracts import ExecutionContext, Capability, Source, PermissionDeniedError
from commerce_ops.application.contracts.errors import InvalidArgumentError, ConflictError
from commerce_ops.application.sales.service import SalesService
from commerce_ops.application.finance.service import FinanceService
from commerce_ops.application.ads.permissions import require_ads_access


def run(*sections, period="2026-01", finance=None, sku="sku", rev="r1"):
    item = dict(product=dict(product_key="abc"), revision_id="r1",
                styles=[dict(variants=[dict(internal_sku="sku")])])
    ctx = ExecutionContext("machine:grant:mg_test", Source.WEB, frozenset({Capability.READ}))
    record = NS(amount=123, currency=NS(value="CLP"), created_at=datetime.now(timezone.utc),
                receipt_reference="private")
    inv = NS(inventory_query=NS(get_product_inventory=lambda *args: [
        NS(internal_sku=sku, balance=NS(on_hand=3), cost_current=record, cost_history=[record])]))
    source = NS(get=lambda *args: NS(product_key="abc", revision_id=rev, source_description="source"))
    accounts = [NS(channel_account_key=k, status=NS(value="disabled" if k=="off" else "enabled"),
                   channel=NS(value="mercado_libre")) for k in ("a", "b", "off")]

    def prices(ctx, account):
        assert account == "a" and not ctx.has_capability(Capability.PRODUCT_WRITE)
        for key, amount in [("sku", 1), ("sku", 2), ("other", 99)]:
            yield NS(channel_account_key=account, channel=accounts[0].channel, internal_sku=key,
                     packaging_id=None, to_public=lambda: dict(amount=amount, internal_sku=key, note="private"))

    channels = NS(query=NS(list_accounts=lambda ctx: accounts, list_prices_for_account=prices),
                  external_listing_associations=None)
    service = op.OperatingData(source, inv, channels, None, object(), object(), finance)
    return service.enrich(dict(items=[item]), ctx, owner="owner", admin_owner=False,
                          scopes=frozenset({READ_V2, *sections}), period=period)["items"][0]


def test_independent_sections_and_revision():
    assert "business" not in run()
    assert run("product.stock.read")["business"] == {"stock":{"sku":{"on_hand":3}}}
    b = run("product.cost.read")["business"]
    assert set(b)=={"cost"} and b["cost"]["sku"]["current"]["amount"]==123 and "private" not in str(b)
    with pytest.raises(ConflictError):
        run("product.cost.read", sku="wrong")
    with pytest.raises(ConflictError):
        run(rev="wrong")
    with pytest.raises(InvalidArgumentError):
        run("product.price.read")
    b = run("product.price.read", "product.shop:a", "product.shop:off")["business"]
    assert b["accounts"] == ["a"] and b["prices"] == [{"amount":2,"internal_sku":"sku"}]
    assert run("product.price.read", "product.shop:off")["business"]["unavailable"] == "no_enabled_shop"


def test_profit_and_metrics_redaction(monkeypatch):
    def profit(ctx, period):
        assert ctx.accounts == {"a"} and period=="2026-01"
        return dict(complete=False, products=[dict(product="abc", operating=None, orders=["private"]),
                                              dict(product="other", operating=999)])

    def report(ctx, *args, **kwargs):
        assert ctx.actor=="machine:grant:mg_test"
        return dict(warnings=[], rows=[dict(account="a", units=2, revenue=400, orders=["private"],
                                           cancelled=0, after=True, buyer="private")],
                    ads=[dict(account="a",spend=22)], traffic=[dict(account="a",visits=34)])

    monkeypatch.setattr(op,"report",report)
    for scope, key in (("sales","sales"),("metrics","traffic"),("ads","ads"),("profit","profit")):
        b=run("product."+scope+".read","product.shop:a",finance=NS(product_profit=profit))["business"]
        assert set(b)&{"sales","traffic","ads","profit"}=={key}
        assert "private" not in str(b) and "999" not in str(b)
        if key=="profit":
            assert b[key]["summary"]["operating"] is None and not b[key]["complete"]
        if key=="sales":
            assert b[key]["units"]==2 and b[key]["order_count"]==1


def test_machine_actor_kept_and_scope_cannot_write():
    ctx = ProductReadContext("machine:grant:mg_test", Source.WEB, frozenset({Capability.READ}),
                             accounts=frozenset({"a"}), owner="owner",
                             sections=frozenset({"product.profit.read"}))
    svc = NS(_authorize=None)
    SalesService._require_identity(svc,ctx,"read","a")
    FinanceService._identity(ctx)
    grants=NS(can_access=lambda actor,key: actor=="owner" and key=="a")
    require_ads_access(ctx,"a",grants=grants,action="read")
    for action,account in (("read","b"),("sync","a"),("export","a")):
        with pytest.raises(PermissionDeniedError):
            SalesService._require_identity(svc,ctx,action,account)
    with pytest.raises(PermissionDeniedError):
        FinanceService._identity(ctx,sync=True)
    for action,key in (("draft","a"),("execute","a"),("read","b")):
        with pytest.raises(PermissionDeniedError):
            require_ads_access(ctx,key,grants=grants,action=action)
