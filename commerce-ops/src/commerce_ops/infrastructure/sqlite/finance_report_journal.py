"""Append-only external-report request receipts using the existing audited store.

Deterministic intent events are the durable single-send claim. No network call
occurs in a transaction; an intent without receipt remains UNKNOWN forever
until an independently verified remote report/config is found.
"""
import hashlib
import json
import uuid
from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.infrastructure.audit.sqlite_repository import SQLiteAuditEventRepository

class FinanceReportJournal:
    def __init__(self, database):
        self._database = database
        self._audit = SQLiteAuditEventRepository(database)
    @staticmethod
    def key(account, kind, payload):
        return hashlib.sha256(json.dumps([account,kind,payload],sort_keys=True,separators=(',',':')).encode()).hexdigest()
    @staticmethod
    def event_id(key, phase):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, 'commerce-ops:finance-report:'+key+':'+phase))
    def receipt(self, key):
        event = self._audit.get(self.event_id(key,'receipt'))
        return event.change_summary if event else None
    def claim(self, context, key, account, kind, payload, now, gate):
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate.require_write_allowed_in_transaction(context,'finance.sync',conn)
                eid = self.event_id(key,'intent')
                if conn.execute('SELECT 1 FROM audit_events WHERE event_id=?',(eid,)).fetchone(): return False
                self._audit.append_locked(conn,AuditEvent(eid,context.actor,context.source,'finance.report.intent','finance.report',key,AuditResult.SUCCESS,
                    change_summary={'account_key':account,'kind':kind,'request':payload},occurred_at=now))
                return True
        finally: conn.close()
    def record(self, context, key, result, now, gate):
        conn = self._database.connect()
        try:
            with self._database.transaction(conn):
                gate.require_write_allowed_in_transaction(context,'finance.sync',conn)
                if not conn.execute('SELECT 1 FROM audit_events WHERE event_id=?',(self.event_id(key,'intent'),)).fetchone(): raise ValueError('report_intent_missing')
                self._audit.append_locked(conn,AuditEvent(self.event_id(key,'receipt'),context.actor,context.source,'finance.report.receipt','finance.report',key,AuditResult.SUCCESS,change_summary=result,occurred_at=now))
        finally: conn.close()
