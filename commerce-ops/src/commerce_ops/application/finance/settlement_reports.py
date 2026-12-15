"""Transaction-report identity differs from release-report task identity."""
from .release_reports import FinanceReleaseReports
from commerce_ops.application.contracts import InvalidStateError, InvalidArgumentError


class SettlementJournal:
    def __init__(self, inner):self.inner=inner
    def key(self,account,kind,payload):return self.inner.key(account,'settlement-audit:'+kind,payload)
    def receipt(self,key):return self.inner.receipt(key)
    def claim(self,ctx,key,account,kind,payload,now,gate):
        return self.inner.claim(ctx,key,account,'settlement-audit:'+kind,payload,now,gate)
    def record(self,*args):return self.inner.record(*args)


class FinanceSettlementReports(FinanceReleaseReports):
    @staticmethod
    def _configuration(row):
        if (not isinstance(row,dict) or row.get('scheduled') is not False or row.get('notification_email_list')
            or row.get('execute_after_withdrawal') is True or (row.get('frequency',{}).get('format') not in (None,'CSV'))):
            raise InvalidStateError('Existing transaction report configuration needs review')
        return {'scheduled':False,'display_timezone':row.get('display_timezone'),'separator':row.get('separator'),
                'columns':[c.get('key') for c in row.get('columns',[]) if isinstance(c,dict)]}

    def read(self,context,*,account_key,task_ids,decoder=None):
        f=self._finance;f._identity(context,sync=True);f._account_keys(context,account_key)
        if not 1<=len(task_ids)<=12 or any(not str(t).isdigit() for t in task_ids):raise InvalidArgumentError('Invalid report identities')
        gateway,seller=self._factory(f._accounts.get_account(account_key))
        config=self._configuration(gateway.request('GET','/config'))
        listed=gateway.request('GET','/list')
        if not isinstance(listed,list):raise InvalidStateError('Invalid transaction report list')
        output=[]
        for tid in task_ids:
            matches=[r for r in listed if isinstance(r,dict) and str(r.get('id'))==str(tid)]
            if len(matches)!=1:raise InvalidStateError('Transaction report identity is not unique')
            meta=self._metadata(matches[0],seller)
            if meta['format']!='CSV':raise InvalidStateError('Report format not supported')
            row={'metadata':meta}
            if meta['status']=='processed' and meta['file_name'] and decoder:
                row['movements']=decoder(gateway.request('GET','/'+meta['file_name']),separator=config['separator'])
            output.append(row)
        return output
