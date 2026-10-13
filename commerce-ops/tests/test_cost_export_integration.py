import csv
import io
from datetime import datetime, timezone
from commerce_ops.application.ads.snapshot_service import AdsSnapshotService
from test_ads_read_service import Accounts, _account, _context, _service, _data, Grants


class Costs:
    calls=[]
    def listing_estimates(self, ctx, account, ids):
        self.calls.append((account,ids))
        return [{'subject':{'item_id':'MLC123','variation_id':'9'},'scenario':'regular','calculation_id':'c1',
                 'price_clp':5000,'calculated_at':'2026-10-08T12:00:00+00:00','rule_revision':2,
                 'fees':{'listing':{'amount':750}},'custom_fees':[],
                 'cost':{'components':[]},'totals':{'total_clp':2500},'staleness':{'status':'stale'}}]


def test_csv_adds_estimate_without_replacing_ad_cost():
    service=_service(response=_data(items=[{'id':'MLC123','metrics':{'cost':50}}]))
    service._costing=Costs()
    result=service.export_csv(_context(),'ml-one',date_from='2026-10-01',date_to='2026-10-08',campaign_id='1',kind='items')
    row=list(csv.DictReader(io.StringIO(result)))[0]
    assert row['metrics.cost']=='50'
    assert row['estimated_total_cost_clp']=='2500'
    assert row['estimated_cost_status']=='stale'
    assert 'not_historical' in row['estimated_cost_basis']
    assert '"variation_id":"9"' in row['estimated_cost_details']


def test_json_item_estimates_keep_period_metrics_unmodified():
    class Exporter:
        def collect(self,account,**kwargs):
            return {'ad_state_observations':[{'item_id':'MLC123','metrics':{'cost':50}}]}
    service=AdsSnapshotService(accounts=Accounts(_account()),grants=Grants([('viewer','ml-one')]),exporter=Exporter(),
        clock=lambda:datetime(2026,10,8,12,tzinfo=timezone.utc),costing_service=Costs())
    result=service.collect(_context(),'ml-one',date_from='2026-10-01',date_to='2026-10-08',on_progress=lambda _:None,cancelled=lambda:False)
    row=result['ad_state_observations'][0]
    assert row['metrics']['cost']==50
    assert row['cost_estimates'][0]['totals']['total_clp']==2500
    assert 'not_historical' in result['cost_estimate_basis']
