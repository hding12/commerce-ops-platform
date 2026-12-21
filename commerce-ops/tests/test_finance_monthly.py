from types import SimpleNamespace
from commerce_ops.application.finance.monthly import extract, project, payment_debits
from test_finance_web_api import client_for
from test_finance_cost_refresh import service, payload


def example():
    return extract(dict(period=dict(key="2026-11-01", date_from="2026-10-30", date_to="2026-11-29", expiration_date="2026-12-04"),
        bill_includes=dict(total_amount="103.5", total_perception=0),
        payment_collected=dict(total_payment=-60, operation_discount=-40, total_credit_note="-3.5",
                               total_collected="-103.5", total_debt=0)), "2026-11", "2026-12-05")


def test_monthly():
    line=dict(DESCRIPTION="payment", RECORD_TYPE="release", DATE="2026-12-05T01:20:00Z",
              NET_DEBIT_AMOUNT="60.00", NET_CREDIT_AMOUNT="0", SOURCE_ID="omit")
    debits=payment_debits([dict(movements=[line,dict(line,DESCRIPTION="refund")])])
    assert debits==[dict(date="2026-12-04",amount="60.00")]
    def view(**kw):
        return project("shop-a","2026-11",dict(monthly_bill=dict(example(),**kw)))
    assert view()["match"]=="unavailable"
    assert view(debits=debits)["match"]=="amount_date"
    assert view(debits=debits*2)["match"]=="ambiguous"
    assert view(debits=[])["match"]=="unmatched"
    assert view()["state"]=="settled" and view()["due"]=="60.0"
    assert view(total_payment=-50,total_collected="-93.5",total_debt=10)["state"]=="open"
    assert view(total_collected=-1)["state"]=="mismatch"
    assert view(total_payment=None)["state"]=="incomplete"
    assert project("a","2026-11",{})["state"]=="missing"


def test_bill_refresh_uses_local_admin_only_and_replays():
    from test_finance_cost_refresh import service, payload
    svc, store, upstream = service({("shop-a", "2026-11"): payload()})
    svc._accounts = SimpleNamespace(get_account=lambda key:key)
    upstream.fetch_monthly_bill = lambda key,month:example()
    store.replace_monthly_bill_snapshot = store.replace_local_cost_snapshot
    body = {"period": "2026-11", "idempotency_key": "local-refresh-test"}
    for actor in ("editor", "admin"):
        client, app = client_for(svc, actor)
        headers = {"X-CSRF-Token": app.state.csrf.issue(actor=actor, host="testserver"),
                   "Idempotency-Key": body["idempotency_key"]}
        with client:
            url = "/api/v1/finance/refresh-bill"
            assert client.post(url, json=body).status_code == 403
            response = client.post(url, json=body, headers=headers)
            if actor == "editor":
                assert response.status_code == 403 and not store.updated
            else:
                assert response.status_code == 202
                assert client.post(url, json=body, headers=headers).json()["data"]["replayed"]
    assert len(store.updated) == 1 and not upstream.calls
    assert store.updated[0] == dict(payload(),monthly_bill=example())


def test_bill_only_preserves_order_snapshot(tmp_path):
    import pytest
    from test_finance_cost_refresh import _repository_env, NOW
    from commerce_ops.application.contracts import InvalidArgumentError, ConflictError
    _,repo,gate,ctx=_repository_env(tmp_path)
    common=dict(context=ctx,now=NOW,write_gate=gate)
    job=repo.create_job(**common,account_keys=["acct"],period="2026-11",months=["2026-11"],idempotency_key="monthly-bill:test")
    common.update(job_id=job["job_id"])
    assert repo.claim_job(**common)
    common.update(account_key="acct",month="2026-11")
    original=dict(payload(),account_key="acct")
    repo.save_month(**common,payload=original)
    repo.save_month(**common,payload=dict(original,complete=False))
    before=repo.load_months(["acct"],["2026-11"])[0]
    updated=dict(original,monthly_bill=example())
    for field in ("orders","cost_facts","fetched_at"):
        with pytest.raises(InvalidArgumentError):
            repo.replace_monthly_bill_snapshot(**common,expected_payload=original,payload={**updated,field:None})
    repo.replace_monthly_bill_snapshot(**common,expected_payload=original,payload=updated)
    assert repo.load_months(["acct"],["2026-11"])[0]==dict(before,payload=updated)
    with pytest.raises(ConflictError):
        repo.replace_monthly_bill_snapshot(**common,expected_payload=original,payload=updated)


def test_estimate_net_fees_and_missing():
    from commerce_ops.application.finance.monthly import estimate
    data = [dict(account_key="a",month="m",payload=dict(complete=True,document_summaries={"BILL":{}},
        charges=[dict(sub_type="CESM",amount="5"),dict(sub_type="BESM",amount="-5")]))]
    cash=dict(complete=True,net="90",known_goods_cost="30",known_original_goods_cost="40",
              return_original_goods_cost="10",cost_coverage=dict(total=2,known=1,return_pending=1,missing=0,unlinked=0))
    def compute():
        return estimate(data,{("a","m")},cash,"100","70")
    result=compute()
    assert (result["low"],result["high"],result["shop"],result["break_even"])==("-20","-10","0","60")
    cash["complete"]=False
    assert compute() is None
    cash["complete"]=True
    cash["cost_coverage"]["missing"]=1
    assert compute() is None


def test_tax_documents_are_scoped_balanced_and_minimized():
    from commerce_ops.infrastructure.finance.fiscal import collect
    import pytest
    class Reader:
        owner="42"
        def _get(self,run,path,params=None,binary=False):
            if not binary:
                k=params["document_type"]
                return dict(total=1,results=[dict(id=k,site_id="MLC",user_id=self.owner,currency_id="CLP",
                    document_type=k,amount=119 if k=="BILL" else 12,files=[dict(file_id=k)])])
            code,n,t=("39",100,19) if path.endswith("BILL") else ("61",10,2)
            return f'<DTE xmlns="urn:test"><Encabezado><IdDoc><TipoDTE>{code}</TipoDTE></IdDoc><Totales><MntNeto>{n}</MntNeto><IVA>{t}</IVA><MntTotal>{n+t}</MntTotal></Totales></Encabezado></DTE>'.encode()
    r=Reader()
    def run():
        return collect(r,{},"42","2026-10",dict(BILL=dict(total=119),CREDIT_NOTE=dict(total=-12)))
    assert run()==dict(net="90",iva="17",gross="107",exempt="0",billed="19",credited="2")
    r.owner="43"
    with pytest.raises(ValueError):run()
