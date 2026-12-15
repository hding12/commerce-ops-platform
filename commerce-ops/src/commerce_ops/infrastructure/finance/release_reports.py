"""Fixed-origin, bounded Mercado Pago release-report adapter. Never moves money."""
from __future__ import annotations
import json
import re
from datetime import datetime
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPRedirectHandler

COLUMNS = ('DATE', 'SOURCE_ID', 'EXTERNAL_REFERENCE', 'RECORD_TYPE', 'DESCRIPTION',
           'NET_CREDIT_AMOUNT', 'NET_DEBIT_AMOUNT', 'GROSS_AMOUNT', 'MP_FEE_AMOUNT',
           'FINANCING_FEE_AMOUNT', 'SHIPPING_FEE_AMOUNT', 'TAXES_AMOUNT', 'COUPON_AMOUNT')
CONFIG = {'file_name_prefix': 'commerce-ops-release', 'notification_email_list': [],
          'columns': [{'key': key} for key in COLUMNS], 'separator': ';',
          'frequency': {'hour': 0, 'value': 1, 'type': 'monthly'},
          'display_timezone': 'GMT-04', 'scheduled': False, 'execute_after_withdrawal': False,
          'include_withdrawal_at_end': False}
ROOT = 'https://api.mercadopago.com/v1/account/release_report'

class ReleaseReportError(Exception):
    def __init__(self, code, status=None):
        self.code, self.http_status = code, status
        super().__init__(code)

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs): return None

class MercadoReleaseReports:
    ROOT = ROOT
    CONFIG = CONFIG
    def __init__(self, token): self._token = token
    def request(self, method, suffix='', payload=None, *, params=None):
        permitted = (method == 'GET' and (suffix in ('/config', '/list', '/search') or re.fullmatch(r'/task/[0-9]{1,30}', suffix) or re.fullmatch(r'/[A-Za-z0-9_.-]{1,250}', suffix))) or (method == 'POST' and suffix in ('', '/config'))
        if not permitted or '..' in suffix or (method == 'GET' and payload is not None):
            raise ReleaseReportError('report_request_not_allowed')
        if method == 'POST' and ((suffix == '/config' and payload != self.CONFIG) or (not suffix and (not isinstance(payload, dict) or set(payload) != {'begin_date','end_date'}))):
            raise ReleaseReportError('report_payload_not_allowed')
        query = ''
        if suffix == '/search':
            if method != 'GET' or not isinstance(params, dict) or set(params) != {'begin_date', 'end_date'}:
                raise ReleaseReportError('report_request_not_allowed')
            try:
                dates = [datetime.fromisoformat(params[k].replace('Z', '+00:00')) for k in ('begin_date','end_date')]
                if any(d.tzinfo is None for d in dates) or not 0 < (dates[1]-dates[0]).total_seconds() <= 32*86400:
                    raise ValueError()
            except (ValueError, TypeError, AttributeError):
                raise ReleaseReportError('report_request_not_allowed') from None
            query = '?' + urlencode({**params, 'limit': 500})
        elif params is not None:
            raise ReleaseReportError('report_request_not_allowed')
        headers = {'Authorization': 'Bearer '+self._token, 'Accept': 'application/json'}
        body = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(payload, separators=(',',':')).encode()
        try:
            with build_opener(NoRedirect()).open(Request(self.ROOT+suffix+query, data=body, headers=headers, method=method), timeout=45) as response:
                raw = response.read(16*1024*1024+1)
                if len(raw) > 16*1024*1024: raise ReleaseReportError('report_response_too_large')
                if method == 'POST' and response.status not in (200,201,202):
                    raise ReleaseReportError('report_generation_not_accepted', response.status)
                if suffix not in ('','/config','/list','/search') and not suffix.startswith('/task/'): return raw
                try: return json.loads(raw)
                except (ValueError, UnicodeError): raise ReleaseReportError('report_response_invalid') from None
        except HTTPError as exc:
            raise ReleaseReportError('report_http_'+str(exc.code), exc.code) from None
        except (URLError, TimeoutError, OSError):
            raise ReleaseReportError('report_response_unknown') from None
