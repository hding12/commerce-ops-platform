from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from test_finance_repository import make_db, Gate
from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.finance.release_reports import FinanceReleaseReports
from commerce_ops.infrastructure.sqlite.finance_report_journal import FinanceReportJournal
from commerce_ops.infrastructure.finance.release_reports import CONFIG, MercadoReleaseReports, ReleaseReportError

NOW=datetime(2026,12,7,tzinfo=timezone.utc)
INTERVAL={'begin_date':'2026-10-01T03:00:00Z','end_date':'2026-11-01T02:59:59Z'}

def test_journal_single_send_survives_restart_and_audit_receipt(tmp_path):
    db=make_db(tmp_path);j=FinanceReportJournal(db);ctx=ExecutionContext(actor='admin',source=Source.CLI);key=j.key('shop','report',INTERVAL)
    assert j.receipt(key) is None
    assert j.claim(ctx,key,'shop','report',INTERVAL,NOW,Gate())
    assert not FinanceReportJournal(db).claim(ctx,key,'shop','report',INTERVAL,NOW,Gate())
    j.record(ctx,key,{'id':123,'status':'pending'},NOW,Gate())
    assert FinanceReportJournal(db).receipt(key)['id']==123


def test_adapter_rejects_money_and_schedule_paths_without_network():
    g=MercadoReleaseReports('synthetic')
    for method,path,body in [('POST','/schedule',{}),('PUT','/config',{}),('GET','/../payments',None),('POST','/config',{'scheduled':True})]:
        with pytest.raises(ReleaseReportError): g.request(method,path,body)


def test_preparation_requires_identity_and_never_resends_unknown(tmp_path):
    calls=[]
    class Gateway:
        def request(self,method,path,payload=None):
            calls.append((method,path))
            if method=='GET' and path=='/config':return {**CONFIG}
            if method=='GET':return []
            raise ReleaseReportError('report_response_unknown')
    finance=SimpleNamespace(_identity=lambda c,**kw:None,_account_keys=lambda c,a:[a],_accounts=SimpleNamespace(get_account=lambda a:a),_clock=lambda:NOW,_gate=Gate())
    service=FinanceReleaseReports(finance,FinanceReportJournal(make_db(tmp_path)),lambda a:(Gateway(),'123'),CONFIG)
    ctx=ExecutionContext(actor='admin',source=Source.CLI)
    with pytest.raises(ReleaseReportError):service.prepare(ctx,account_key='shop',intervals=[INTERVAL])
    with pytest.raises(Exception,match='read-only reconciliation'):service.prepare(ctx,account_key='shop',intervals=[INTERVAL])
    assert calls.count(('POST',''))==1


def test_owner_currency_and_scheduling_guard():
    with pytest.raises(Exception):FinanceReleaseReports._metadata({'user_id':2,'currency_id':'CLP'},'1')
    with pytest.raises(Exception):FinanceReleaseReports._configuration({**CONFIG,'scheduled':True})
    with pytest.raises(Exception):FinanceReleaseReports._configuration({**CONFIG,'notification_email_list':['synthetic@example.invalid']})


def test_csv_does_not_double_count_balance_and_keeps_negative_net_movements():
    import csv,io
    from commerce_ops.infrastructure.finance.release_csv import parse_report,FIELDS
    out=io.StringIO();writer=csv.DictWriter(out,fieldnames=[*FIELDS,'BUYER_NAME'],delimiter=';');writer.writeheader()
    def row(kind,credit,debit):return {**dict.fromkeys(FIELDS,''),'DATE':'2026-11-01T12:00:00-04:00','SOURCE_ID':'123','RECORD_TYPE':kind,'NET_CREDIT_AMOUNT':credit,'NET_DEBIT_AMOUNT':debit,'BUYER_NAME':'synthetic private'}
    writer.writerows([row('total','100','0'),row('release','100','0'),row('refund','0','120')])
    result=parse_report(out.getvalue().encode())
    assert len(result)==2 and result[1]['NET_DEBIT_AMOUNT']=='120'
    assert 'BUYER_NAME' not in result[0]
    assert 'synthetic private' not in str(result)


def test_cash_intervals_follow_chile_month_and_are_bounded_to_completed_days():
    from commerce_ops.application.finance.cash import report_intervals
    spans=report_intervals('2026-10',NOW)
    assert len(spans)==3
    assert spans[0]==INTERVAL
    assert spans[-1]['end_date']=='2026-12-06T02:59:59Z' # NOW is Dec 6 evening in Chile.


def test_cash_linking_never_subtracts_embedded_fees_twice_or_guesses_shared_payment():
    from commerce_ops.application.finance.cash import reconcile_cash,summarize_cash
    orders=[{'order_id':'o1','payment_ids':['p1']},{'order_id':'o2','payment_ids':['shared']},{'order_id':'o3','payment_ids':['shared']}]
    movements=[{'SOURCE_ID':'p1','EXTERNAL_REFERENCE':'','NET_CREDIT_AMOUNT':'80','NET_DEBIT_AMOUNT':'0','MP_FEE_AMOUNT':'-20'},
               {'SOURCE_ID':'p1','EXTERNAL_REFERENCE':'','NET_CREDIT_AMOUNT':'0','NET_DEBIT_AMOUNT':'100','MP_FEE_AMOUNT':'0'},
               {'SOURCE_ID':'shared','EXTERNAL_REFERENCE':'','NET_CREDIT_AMOUNT':'20','NET_DEBIT_AMOUNT':'0','MP_FEE_AMOUNT':'0'}]
    cash=reconcile_cash(orders,[{'metadata':{'id':1,'end_date':'2026-12-07T00:00:00Z'},'movements':movements}])
    assert cash['ambiguous_movements']==1
    assert len(cash['orders']['o1'])==2
    total=summarize_cash([{'account_key':'a','month':'2026-10','payload':{'cash':cash}}],['a'],['2026-10'])
    assert total['net'] is None # Shared payment remains unresolved.
    assert total['known_net']=='-20' # Not -40: embedded commission is not deducted twice.


def test_cash_collector_waits_on_same_task_without_recreating():
    from commerce_ops.application.finance.cash import FinanceCashCollector
    calls=[];clock=[0]
    class Reports:
        def prepare(self,*args,**kwargs):calls.append('prepare');return {'reports':[{'id':1}]}
        def read(self,*args,**kwargs):
            calls.append('read')
            result={'metadata':{'id':1,'status':'data-ready','end_date':'2026-12-06T02:59:59Z'}}
            if clock[0]>=30:result['movements']=[]
            return [result]
    source=FinanceCashCollector(Reports(),None,lambda:NOW,wait_seconds=60,sleeper=lambda n:clock.__setitem__(0,clock[0]+n),timer=lambda:clock[0])
    result=source.collect(None,account_key='a',month='2026-10',orders=[])
    assert result['complete'] is True
    assert calls==['prepare','read','read']

@pytest.mark.parametrize('failure',[None,'owner','range','ambiguous','incomplete'])
def test_read_resolves_generated_file_separately_from_pending_task(failure):
    calls=[]
    task={**INTERVAL,'id':11,'user_id':123,'currency_id':'CLP','status':'data-ready','format':'CSV'}
    report={**task,'id':22,'status':'enabled','file_name':'synthetic.csv'}
    if failure=='owner':report['user_id']=456
    if failure=='range':report['end_date']='2026-11-02T02:59:59Z'
    class Gateway:
        def request(self,method,path,payload=None,**kw):
            calls.append((method,path))
            assert method=='GET'
            if path=='/config':return CONFIG
            if path=='/task/11':return task
            if path=='/search':
                assert kw['params']==INTERVAL
                rows=[report,report] if failure=='ambiguous' else [report]
                return {'paging':{'total':5 if failure=='incomplete' else len(rows),'offset':0},'results':rows}
            if path=='/synthetic.csv':return b'synthetic csv'
            raise AssertionError(path)
    finance=SimpleNamespace(_identity=lambda c,**kw:None,_account_keys=lambda c,a:[a],_accounts=SimpleNamespace(get_account=lambda a:a))
    service=FinanceReleaseReports(finance,None,lambda a:(Gateway(),'123'),CONFIG)
    if failure:
        with pytest.raises(Exception):service.read(None,account_key='shop',task_ids=[11],decoder=lambda *a,**k:[])
        assert ('GET','/synthetic.csv') not in calls
    else:
        result=service.read(None,account_key='shop',task_ids=[11],decoder=lambda *a,**k:[])
        assert result[0]['metadata']['status']=='data-ready'
        assert result[0]['metadata']['report_id']==22
        assert 'movements' in result[0]


def test_report_search_is_bounded_before_network():
    gateway=MercadoReleaseReports('synthetic')
    for params in [None,{}, {'begin_date':'bad','end_date':'bad'}, {**INTERVAL,'account_id':'other'}]:
        with pytest.raises(ReleaseReportError):gateway.request('GET','/search',params=params)


def test_cash_is_not_complete_when_released_order_has_no_movement():
    from commerce_ops.application.finance.cash import reconcile_cash
    orders=[{'order_id':'o1','payment_ids':['p1'],'gross_amount':'10','release':{'status':'released'}},
            {'order_id':'o2','payment_ids':['p2'],'gross_amount':'10','release':{'status':'pending'}}]
    result=reconcile_cash(orders,[{'metadata':{'id':1,'end_date':'2026-12-07T00:00:00Z'},'movements':[]}])
    assert result['complete'] is False
    assert result['missing_cash_order_ids']==['o1']
