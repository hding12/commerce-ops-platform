"""Fixed-origin transaction reports; no payment, transfer or schedule writes."""
import csv
import io
import hashlib
import json
from decimal import Decimal, InvalidOperation
from datetime import datetime
from .release_reports import MercadoReleaseReports, ReleaseReportError

FIELDS=('SOURCE_ID','EXTERNAL_REFERENCE','TRANSACTION_TYPE','TRANSACTION_AMOUNT','TRANSACTION_CURRENCY',
        'TRANSACTION_DATE','FEE_AMOUNT','SETTLEMENT_NET_AMOUNT','SETTLEMENT_CURRENCY','SETTLEMENT_DATE',
        'REAL_AMOUNT','ORDER_ID','SHIPPING_ID','PACK_ID','MONEY_RELEASE_DATE','IS_RELEASED')
CONFIG={'file_name_prefix':'commerce-ops-settlement-audit','notification_email_list':[],
        'columns':[{'key':k} for k in FIELDS],'separator':';','frequency':{'hour':0,'value':1,'type':'monthly'},
        'display_timezone':'GMT-04','scheduled':False,'execute_after_withdrawal':False,'include_withdrawal_at_end':False}


class MercadoSettlementReports(MercadoReleaseReports):
    ROOT='https://api.mercadopago.com/v1/account/settlement_report'
    CONFIG=CONFIG


def parse_settlement(raw, *, separator=';'):
    if separator not in (';',',','\t'):raise ReleaseReportError('report_separator_unknown')
    try:text=raw.decode('utf-8-sig')
    except UnicodeError:raise ReleaseReportError('report_encoding_unknown') from None
    reader=csv.DictReader(io.StringIO(text),delimiter=separator)
    if not reader.fieldnames or len(set(reader.fieldnames))!=len(reader.fieldnames) or not set(FIELDS)<=set(reader.fieldnames):
        raise ReleaseReportError('report_columns_missing')
    result=[]
    for index,row in enumerate(reader):
        if index>=100000 or None in row:raise ReleaseReportError('report_row_invalid')
        record={k:row.get(k) or '' for k in FIELDS}
        if not any(record.values()):continue
        if record['SETTLEMENT_CURRENCY']!='CLP' or record['TRANSACTION_CURRENCY']!='CLP':
            raise ReleaseReportError('report_currency_mismatch')
        if record['IS_RELEASED'] not in ('true','false'):raise ReleaseReportError('report_release_unknown')
        try:
            for key in ('TRANSACTION_AMOUNT','FEE_AMOUNT','SETTLEMENT_NET_AMOUNT','REAL_AMOUNT'):
                value=Decimal(record[key])
                if not value.is_finite():raise ValueError()
                record[key]=str(value)
            for key in ('TRANSACTION_DATE','SETTLEMENT_DATE','MONEY_RELEASE_DATE'):
                if record[key] and datetime.fromisoformat(record[key].replace('Z','+00:00')).tzinfo is None:raise ValueError()
        except (ValueError,InvalidOperation):raise ReleaseReportError('report_money_or_date_invalid') from None
        record['fingerprint']=hashlib.sha256(json.dumps(record,sort_keys=True).encode()).hexdigest()
        result.append(record)
    return result
