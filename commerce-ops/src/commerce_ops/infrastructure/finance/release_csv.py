"""Strict, privacy-minimal parsing of available-balance movements."""
import csv
import hashlib
import io
import json
from decimal import Decimal, InvalidOperation
from datetime import datetime
from .release_reports import ReleaseReportError

FIELDS = ('DATE','SOURCE_ID','EXTERNAL_REFERENCE','RECORD_TYPE','DESCRIPTION','NET_CREDIT_AMOUNT','NET_DEBIT_AMOUNT','GROSS_AMOUNT','MP_FEE_AMOUNT','FINANCING_FEE_AMOUNT','SHIPPING_FEE_AMOUNT','TAXES_AMOUNT','COUPON_AMOUNT')

def parse_report(raw, *, separator=';'):
    if separator not in (';',',','\t'): raise ReleaseReportError('report_separator_unknown')
    try: text=raw.decode('utf-8-sig')
    except UnicodeError: raise ReleaseReportError('report_encoding_unknown') from None
    reader=csv.DictReader(io.StringIO(text),delimiter=separator)
    if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames) or not set(FIELDS)<=set(reader.fieldnames):
        raise ReleaseReportError('report_columns_missing')
    records=[]
    for index,row in enumerate(reader):
        if index >= 100000: raise ReleaseReportError('report_row_limit')
        if None in row: raise ReleaseReportError('report_row_invalid')
        record={key:row.get(key,'') or '' for key in FIELDS}
        if not any(record.values()): continue
        # Balance summaries must not be counted as additional cash movements.
        if record['RECORD_TYPE'] in ('initial_available_balance','available_balance','total'): continue
        try:
            dt=datetime.fromisoformat(record['DATE'].replace('Z','+00:00'))
            if dt.tzinfo is None: raise ValueError()
            for key in FIELDS[5:]:
                value=Decimal(record[key] or '0')
                if not value.is_finite(): raise ValueError()
                record[key]=format(value,'f')
            if Decimal(record['NET_CREDIT_AMOUNT'])<0 or Decimal(record['NET_DEBIT_AMOUNT'])<0: raise ValueError()
        except (ValueError,InvalidOperation): raise ReleaseReportError('report_money_or_date_invalid') from None
        record['fingerprint']=hashlib.sha256(json.dumps(record,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        records.append(record)
    return records
