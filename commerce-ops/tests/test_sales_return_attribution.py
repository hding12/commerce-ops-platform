import sqlite3
from types import SimpleNamespace as NS
import pytest
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository
from commerce_ops.application.sales.return_attribution import prepare, digest
from commerce_ops.application.sales.product_performance import _sales
from commerce_ops.application.contracts.errors import InvalidStateError, PermissionDeniedError
from datetime import date


def test_atomic(tmp_path):
    path = tmp_path / "test.db"
    def connect():
        return sqlite3.connect(path)
    with connect() as db:
        db.execute("create table sales_feedback(account_key,resource,attempted_at,observed_at,snapshot,failed,failure_count,primary key(account_key,resource))")
        db.executemany("insert into sales_feedback values(?,'return_links',0,'v1','[]',0,0)",[('a',),('b',)])
    events = []
    store = NS(_database=NS(connect=connect,transaction=lambda c:c),_audit=NS(append_locked=lambda c,e:events.append(e)))
    def apply(version='v1', data=1):
        return SQLiteSalesRepository.insert_return_links(store,None,NS(require_write_allowed_in_transaction=lambda *a:None),
            [('a','verified','v1','today',data),('b','verified',version,'today',2)],'audit')
    with pytest.raises(InvalidStateError):
        apply('v0')
    with connect() as db:
        assert db.execute("select count(*) from sales_feedback").fetchone()==(2,)
    assert apply() and not apply()
    with pytest.raises(InvalidStateError):
        apply(data=3)
    assert events==['audit']


def test_no_machine():
    with pytest.raises(PermissionDeniedError):
        prepare(NS(source=None),None,None,{})


def test_history_excludes_other_orders_and_sellers():
    listing=dict(account='a',item='XX',seller='A',sku='sku',official_sku='XX-1',_history=[digest(['sub','1'])])
    def rows(sub,seller,off):
        line=dict(product_sku=off,item_id='1',sku=seller,quantity=1,price_after_discounts=10)
        part=dict(status='completed',sub=sub,item_rows=[line],date_created='2026-01-01T12:00:00Z')
        order=dict(account_key='a',channel='paris',order_id='o',suborders=[part],date_created=part['date_created'])
        return list(_sales([order],[listing],date(2025,12,30),date(2026,1,2),set(),[]))
    assert not rows('other','A','XX-1')
    assert not rows('sub','B','XX-1')
    assert not rows('sub','A','XX-2')
    assert len(rows('sub','A','XX-1'))==1
