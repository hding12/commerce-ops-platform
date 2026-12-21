from dataclasses import replace
from types import SimpleNamespace
import pytest
from test_finance_cost_refresh import service, context, payload
from commerce_ops.application.finance.pack_fees import refresh_pack_fees
from commerce_ops.application.contracts import Source, InvalidStateError, PermissionDeniedError

@pytest.mark.parametrize("mode", ["ok","conflict","empty","foreign","failed"])
def test_fee_refresh(mode):
    old = dict(complete=True, orders={"o":[]})
    fee = dict(order_ids=["o"], detail_id="fee", amount="7")
    if mode=="conflict":
        old["supplemental_fees"]=[dict(fee, amount="8")]
    svc,store,_=service({("shop-a","2026-11"):dict(payload(),cash=old)})
    store.replace_cash_snapshot=store.replace_local_cost_snapshot
    def read(ctx,account,cash,charges):
        if mode=="failed":
            raise ValueError()
        cash["orders"]={}
        cash["supplemental_fees"]=[] if mode=="empty" else [dict(fee,order_ids=["x"])] if mode=="foreign" else [fee]
    svc._cash_source=SimpleNamespace(supplement_fees=read)
    ctx=replace(context(),source=Source.CLI,idempotency_key="pack-fees-2026-11-v1")
    def run(c=ctx):
        return refresh_pack_fees(svc,c,"shop-a","2026-11")
    with pytest.raises(PermissionDeniedError):
        run(context())
    if mode=="ok":
        assert run()["status"]=="succeeded"
        assert run()["replayed"]
        assert len(store.updated)==1
        assert store.updated[0]["cash"]==dict(old,supplemental_fees=[fee])
    else:
        with pytest.raises(InvalidStateError):
            run()
        assert not store.updated
