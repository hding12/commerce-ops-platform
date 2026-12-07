"""Explicit Admin-only report preparation; no schedule, payments or email writes."""
from datetime import datetime
from collections.abc import Mapping
from commerce_ops.application.contracts import InvalidArgumentError, InvalidStateError

class FinanceReleaseReports:
    def __init__(self, finance, journal, gateway_factory, config):
        self._finance, self._journal = finance, journal
        self._factory, self._config = gateway_factory, config

    def prepare(self, context, *, account_key, intervals, initialize=False):
        f = self._finance
        f._identity(context,sync=True)
        f._account_keys(context,account_key)
        if not isinstance(intervals,list) or not 1 <= len(intervals) <= 12:
            raise InvalidArgumentError('Invalid report intervals')
        for interval in intervals:
            if set(interval) != {'begin_date','end_date'}: raise InvalidArgumentError('Invalid report interval')
            begin,end = (datetime.fromisoformat(interval[k].replace('Z','+00:00')) for k in ('begin_date','end_date'))
            if begin.tzinfo is None or end.tzinfo is None or not 0 < (end-begin).total_seconds() <= 32*86400 or end > f._clock():
                raise InvalidArgumentError('Invalid report dates')
        account = f._accounts.get_account(account_key)
        # Factory validates the authenticated ML seller and configured site before MP access.
        gateway, seller = self._factory(account)
        def send(kind,payload):
            key = self._journal.key(account_key,kind,payload)
            receipt = self._journal.receipt(key)
            if receipt: return receipt
            if not self._journal.claim(context,key,account_key,kind,payload,f._clock(),f._gate):
                raise InvalidStateError('Report request awaits read-only reconciliation',details={'reason':'report_request_unknown'})
            result = gateway.request('POST','/config' if kind=='config' else '',payload)
            projected = self._metadata(result,seller) if kind=='report' else self._configuration(result)
            if kind=='report' and any(not self._same_date(projected[k],payload[k]) for k in ('begin_date','end_date')):
                raise InvalidStateError('Report date range differs from request')
            self._journal.record(context,key,projected,f._clock(),f._gate)
            return projected
        try: config = self._configuration(gateway.request('GET','/config'))
        except Exception as exc:
            if getattr(exc,'http_status',None)!=404 or not initialize: raise
            config = send('config', self._config)
            config = self._configuration(gateway.request('GET','/config'))
        reports = gateway.request('GET','/list')
        if not isinstance(reports,list): raise InvalidStateError('Invalid report list')
        output=[]
        for interval in intervals:
            # Creation receipts contain task IDs; /list may contain generated report IDs.
            receipt=self._journal.receipt(self._journal.key(account_key,'report',interval))
            if receipt:
                if not str(receipt.get('id','')).isdigit() or receipt.get('currency_id')!='CLP' or any(not self._same_date(receipt.get(k),interval[k]) for k in ('begin_date','end_date')):
                    raise InvalidStateError('Invalid saved report task identity')
                output.append(receipt)
                continue
            matches=[r for r in reports if isinstance(r,Mapping) and self._same_date(r.get('begin_date'),interval['begin_date']) and self._same_date(r.get('end_date'),interval['end_date'])]
            if matches:
                if len(matches)!=1: raise InvalidStateError('Ambiguous report range')
                projected=self._metadata(matches[0],seller)
                if projected['status']=='enabled':projected['resource_type']='report'
                output.append(projected)
            else: output.append(send('report',interval))
        return {'config':config,'reports':output}

    @staticmethod
    def _metadata(row,seller):
        if not isinstance(row,Mapping) or str(row.get('user_id',row.get('account_id',''))) != str(seller) or row.get('currency_id')!='CLP' or row.get('is_test') is True:
            raise InvalidStateError('Report owner or currency mismatch')
        return {k:row.get(k) for k in ('id','report_id','begin_date','end_date','status','file_name','format','currency_id')}
    @staticmethod
    def _configuration(row):
        if not isinstance(row,Mapping) or row.get('scheduled') is not False or row.get('execute_after_withdrawal') is not False or row.get('notification_email_list'):
            raise InvalidStateError('Existing report configuration needs review')
        return {'scheduled':False,'execute_after_withdrawal':False,'display_timezone':row.get('display_timezone'),'separator':row.get('separator'),
                'columns':[c.get('key') for c in row.get('columns',[]) if isinstance(c,Mapping)]}

    @staticmethod
    def _same_date(a,b):
        try: return datetime.fromisoformat(a.replace('Z','+00:00')) == datetime.fromisoformat(b.replace('Z','+00:00'))
        except (ValueError,AttributeError): return False

    def read(self, context, *, account_key, task_ids, decoder=None):
        f=self._finance
        f._identity(context,sync=True)
        f._account_keys(context,account_key)
        if not isinstance(task_ids,list) or not 1<=len(task_ids)<=12 or any(not str(t).isdigit() for t in task_ids):
            raise InvalidArgumentError('Invalid report task identifiers')
        gateway,seller=self._factory(f._accounts.get_account(account_key))
        config=self._configuration(gateway.request('GET','/config'))
        output=[]
        for task_id in task_ids:
            metadata=self._metadata(gateway.request('GET','/task/'+str(task_id)),seller)
            if str(metadata['id'])!=str(task_id): raise InvalidStateError('Report task identity mismatch')
            if metadata['format']!='CSV': raise InvalidStateError('Report format not supported')
            ready = metadata['status']=='processed' and bool(metadata['file_name'])
            if not ready:
                found = gateway.request('GET','/search',params={k:metadata[k] for k in ('begin_date','end_date')})
                if not isinstance(found,Mapping) or not isinstance(found.get('results'),list):
                    raise InvalidStateError('Invalid report search')
                paging=found.get('paging',{})
                if paging.get('total') != len(found['results']) or paging.get('offset',0) != 0:
                    raise InvalidStateError('Incomplete report search')
                matches=[]
                for candidate in found['results']:
                    checked=self._metadata(candidate,seller)
                    if not str(checked['id']).isdigit(): raise InvalidStateError('Invalid report identity')
                    if any(not self._same_date(checked[k],metadata[k]) for k in ('begin_date','end_date')):
                        raise InvalidStateError('Report search date mismatch')
                    if checked['format']!='CSV': raise InvalidStateError('Report format not supported')
                    if metadata['report_id'] is not None and str(checked['id'])!=str(metadata['report_id']):
                        continue
                    if checked['status']=='enabled' and checked['file_name']: matches.append(checked)
                if len(matches)>1: raise InvalidStateError('Ambiguous report range')
                if matches:
                    metadata={**metadata,'report_id':matches[0]['id'],'file_name':matches[0]['file_name'],
                              'report_status':matches[0]['status']}
                    ready=True
            row={'metadata':metadata}
            if ready and decoder:
                row['movements']=decoder(gateway.request('GET','/'+metadata['file_name']),separator=config['separator'])
            output.append(row)
        return output

    def read_generated(self, context, *, account_key, report, decoder):
        f=self._finance
        f._identity(context,sync=True);f._account_keys(context,account_key)
        gateway,seller=self._factory(f._accounts.get_account(account_key))
        config=self._configuration(gateway.request('GET','/config'))
        found=gateway.request('GET','/search',params={k:report[k] for k in ('begin_date','end_date')})
        if not isinstance(found,Mapping) or not isinstance(found.get('results'),list):raise InvalidStateError('Invalid report search')
        paging=found.get('paging',{})
        if paging.get('total')!=len(found['results']) or paging.get('offset',0)!=0:raise InvalidStateError('Incomplete report search')
        matches=[]
        for candidate in found['results']:
            row=self._metadata(candidate,seller)
            if any(not self._same_date(row[k],report[k]) for k in ('begin_date','end_date')):raise InvalidStateError('Report date mismatch')
            if str(row['id'])==str(report['id']):matches.append(row)
        if len(matches)!=1:raise InvalidStateError('Report identity is not unique')
        row=matches[0]
        if row['status']!='enabled' or row['format']!='CSV' or not row['file_name']:raise InvalidStateError('Report is not available')
        return {'metadata':{**row,'resource_type':'report'},'movements':decoder(gateway.request('GET','/'+row['file_name']),separator=config['separator'])}
