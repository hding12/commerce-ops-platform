"""Exact, seller-verified, read-only Mercado Pago payment evidence."""
import json
from urllib.request import Request, build_opener
from urllib.error import HTTPError, URLError
from .release_reports import NoRedirect, ReleaseReportError


def read_payment(token, payment_id, seller, timeout, *, opener=None):
    if not isinstance(payment_id,str) or not payment_id.isascii() or not payment_id.isdigit() or len(payment_id)>30:
        raise ReleaseReportError('invalid_payment_identity')
    request=Request('https://api.mercadopago.com/v1/payments/'+payment_id,
                    headers={'Authorization':'Bearer '+token,'Accept':'application/json'},method='GET')
    try:
        with (opener or build_opener(NoRedirect())).open(request,timeout=min(30,timeout)) as response:
            raw=response.read(1000001)
            if response.status!=200 or len(raw)>1000000:raise ReleaseReportError('invalid_payment_response')
            row=json.loads(raw)
    except HTTPError as exc:raise ReleaseReportError('payment_http_'+str(exc.code),exc.code) from None
    except (URLError,TimeoutError,OSError):raise ReleaseReportError('payment_read_unavailable') from None
    except (ValueError,UnicodeError):raise ReleaseReportError('invalid_payment_response') from None
    if (not isinstance(row,dict) or str(row.get('id'))!=payment_id
            or str(row.get('collector_id'))!=str(seller) or row.get('currency_id')!='CLP'):
        raise ReleaseReportError('payment_owner_mismatch')
    return {key:row.get(key) for key in ('id','status','money_release_status','money_release_date')}
