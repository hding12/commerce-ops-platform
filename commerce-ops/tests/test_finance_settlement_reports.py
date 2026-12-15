import csv,io
from types import SimpleNamespace
import pytest
from commerce_ops.infrastructure.finance.settlement_reports import MercadoSettlementReports, CONFIG, FIELDS, parse_settlement
from commerce_ops.infrastructure.finance.release_reports import ReleaseReportError
from commerce_ops.application.finance.settlement_reports import FinanceSettlementReports, SettlementJournal
from test_finance_release_reports import INTERVAL


def test_settlement_adapter_is_fixed_origin_and_does_not_accept_money_or_schedule():
    g=MercadoSettlementReports('synthetic')
    assert g.ROOT.endswith('/settlement_report')
    for method,path,payload in [('POST','/schedule',{}),('PUT','/config',{}),('GET','/../payments',None),('POST','/config',{})]:
        with pytest.raises(ReleaseReportError):g.request(method,path,payload)


@pytest.mark.parametrize('failure',[None,'owner','duplicate','schedule'])
def test_settlement_reads_list_identity_not_incompatible_task(failure):
    row={**INTERVAL,'id':11,'user_id':'123','currency_id':'CLP','status':'processed','format':'CSV','file_name':'synthetic.csv'}
    if failure=='owner':row['user_id']='456'
    calls=[]
    class Gateway:
        def request(self,method,path,*args,**kwargs):
            assert method=='GET';calls.append(path)
            if path=='/config':return {**CONFIG,'scheduled':failure=='schedule'}
            if path=='/list':return [row,row] if failure=='duplicate' else [row]
            if path=='/synthetic.csv':return b'fake'
            raise AssertionError(path)
    f=SimpleNamespace(_identity=lambda *a,**kw:None,_account_keys=lambda *a:['shop'],_accounts=SimpleNamespace(get_account=lambda a:a))
    service=FinanceSettlementReports(f,None,lambda a:(Gateway(),'123'),CONFIG)
    if failure:
        with pytest.raises(Exception):service.read(None,account_key='shop',task_ids=[11],decoder=lambda *a,**kw:[])
        assert '/synthetic.csv' not in calls
    else:assert service.read(None,account_key='shop',task_ids=[11],decoder=lambda *a,**kw:[])[0]['movements']==[]


def test_transaction_csv_keeps_negative_settlement_and_excludes_private_columns():
    record=dict.fromkeys(FIELDS,'')
    record.update(SOURCE_ID='1',TRANSACTION_TYPE='SETTLEMENT',TRANSACTION_AMOUNT='10',FEE_AMOUNT='-15',
                  SETTLEMENT_NET_AMOUNT='-5',REAL_AMOUNT='-5',SETTLEMENT_CURRENCY='CLP',TRANSACTION_CURRENCY='CLP',IS_RELEASED='true')
    def encoded(r):
        out=io.StringIO();w=csv.DictWriter(out,fieldnames=[*FIELDS,'BUYER_NAME'],delimiter=';');w.writeheader();w.writerow({**r,'BUYER_NAME':'private synthetic'});return out.getvalue().encode()
    result=parse_settlement(encoded(record))
    assert result[0]['SETTLEMENT_NET_AMOUNT']=='-5' and 'private synthetic' not in str(result)
    with pytest.raises(ReleaseReportError):parse_settlement(encoded({**record,'SETTLEMENT_CURRENCY':'USD'}))
    with pytest.raises(ReleaseReportError):parse_settlement(encoded({**record,'REAL_AMOUNT':'NaN'}))


def test_receipts_are_separate_between_report_types():
    from commerce_ops.infrastructure.sqlite.finance_report_journal import FinanceReportJournal
    journal=SettlementJournal(SimpleNamespace(key=FinanceReportJournal.key))
    assert journal.key('shop','report',INTERVAL)!=FinanceReportJournal.key('shop','report',INTERVAL)
    assert journal.key('shop','report',INTERVAL)==FinanceReportJournal.key('shop','settlement-audit:report',INTERVAL)
