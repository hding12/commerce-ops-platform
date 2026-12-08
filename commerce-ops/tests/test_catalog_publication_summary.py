from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.channel_repository import SQLiteChannelStore


def test_summary_reader_returns_bounded_projection_on_empty_database(tmp_path):
    db=SQLiteDatabase(tmp_path/"summary.sqlite")
    db.migrate()
    rows=SQLiteChannelStore(db).catalog_publication_summary_rows()
    assert rows=={"accounts":[],"plans":[],"listings":[],"submissions":[],"associations":[]}
    assert all("payload_bytes" not in row and "content_json" not in row for values in rows.values() for row in values)


def test_summary_query_does_not_select_frozen_or_submission_payloads():
    import inspect
    source=inspect.getsource(SQLiteChannelStore.catalog_publication_summary_rows)
    assert "payload_bytes" not in source and "content_json" not in source
    assert "mapping_json" not in source
    assert "external_listing_associations" in source


def test_application_summary_counts_pending_unknown_and_association_only_published():
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.application.contracts import Capability,ExecutionContext,Source
    class Store:
        def catalog_publication_summary_rows(self):
            return {"accounts":[{"channel_account_key":"a","channel":"mercado_libre","display_name":"A"}],
              "plans":[{"plan_id":"p","channel_account_key":"a","product_key":"pending","channel":"mercado_libre","status":"confirmed"},
                       {"plan_id":"u","channel_account_key":"a","product_key":"unknown","channel":"mercado_libre","status":"confirmed"}],
              "listings":[],"submissions":[{"channel_account_key":"a","channel":"mercado_libre","listing_key":"missing","plan_id":"u","status":"unknown"}],
              "associations":[{"channel_account_key":"a","channel":"mercado_libre","product_key":"linked","external_listing_id":"EXT"}]}
    svc=object.__new__(ChannelQueryService); svc._store=Store()
    ctx=ExecutionContext(actor="viewer",source=Source.WEB,capabilities=[Capability.READ])
    result=svc.catalog_publication_summary(ctx)["products"]
    assert result["linked"]["state"]=="published" and result["linked"]["channels"][0]["accounts"][0]["channel_account_key"]=="a"
    assert result["pending"]["state"]=="unpublished" and result["pending"]["pending_count"]==1
    assert result["unknown"]["state"]=="uncertain" and result["unknown"]["pending_count"]==0


def test_real_sqlite_association_is_published_through_catalog_handler(tmp_path):
    import json
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.application.contracts import Capability,ExecutionContext,Source
    from commerce_ops.web.api.channel import _execute_catalog_publications
    db=SQLiteDatabase(tmp_path/"association.sqlite"); db.migrate(); stamp="2026-12-08T00:00:00.000000+00:00"; c=db.connect()
    try:
        with c:
            c.execute("INSERT INTO mutation_journal(mutation_id,operation,status,idempotency_key,payload_ref,created_at,updated_at,completed_at,needs_review_reason) VALUES('m','product.apply','completed','ik',NULL,?,?,?,NULL)",(stamp,stamp,stamp))
            c.execute("INSERT INTO sku_product_allocations VALUES('pid','product-linked','type','CHA',1,0,?)",(stamp,))
            c.execute("INSERT INTO product_revisions VALUES('rev','product-linked',1,NULL,?,?, 'm','admin',NULL,NULL,?)",('a'*64,'b'*64,stamp))
            c.execute("INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) VALUES('acct','mercado_libre','Cuenta','enabled','fake','{}',?)",(stamp,))
            c.execute("INSERT INTO external_listing_associations(association_id,channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at) VALUES('assoc','acct','EXT','product-linked','rev','[]','{}',?,'admin',?)",('c'*64,stamp))
    finally:c.close()
    response=_execute_catalog_publications(ChannelQueryService(store=SQLiteChannelStore(db)),ctx=ExecutionContext(actor="viewer",source=Source.WEB,capabilities=[Capability.READ]))
    data=json.loads(response.body)["data"]
    assert data["products"]["product-linked"]=={"state":"published","pending_count":0,"channels":[{"channel":"mercado_libre","accounts":[{"channel_account_key":"acct","display_name":"Cuenta"}]}]}


def test_full_app_catalog_publications_request_uses_sqlite_fastpath(tmp_path):
    from test_channel_api import _Harness, make_store
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.application.contracts import Capability,ExecutionContext,Source
    from commerce_ops.web.api.channel import API_PREFIX,CATALOG_PUBLICATIONS_PATH
    db=SQLiteDatabase(tmp_path/"app.sqlite"); db.migrate(); stamp="2026-12-08T00:00:00.000000+00:00"; c=db.connect()
    try:
        with c:
            c.execute("INSERT INTO mutation_journal(mutation_id,operation,status,idempotency_key,payload_ref,created_at,updated_at,completed_at,needs_review_reason) VALUES('m','product.apply','completed','ik',NULL,?,?,?,NULL)",(stamp,stamp,stamp))
            c.execute("INSERT INTO sku_product_allocations VALUES('pid','product-linked','type','CHA',1,0,?)",(stamp,))
            c.execute("INSERT INTO product_revisions VALUES('rev','product-linked',1,NULL,?,?, 'm','admin',NULL,NULL,?)",('a'*64,'b'*64,stamp))
            c.execute("INSERT INTO channel_accounts(channel_account_key,channel,display_name,status,credential_ref,config_profile,created_at) VALUES('acct','mercado_libre','Cuenta','enabled','fake','{}',?)",(stamp,))
            c.execute("INSERT INTO external_listing_associations(association_id,channel_account_key,external_listing_id,product_key,source_revision_id,mapping_json,evidence_json,remote_fingerprint,created_by,created_at) VALUES('assoc','acct','EXT','product-linked','rev','[]','{}',?,'admin',?)",('c'*64,stamp))
    finally:c.close()
    harness=_Harness(make_store())
    local=ChannelQueryService(store=SQLiteChannelStore(db))
    harness.queries.catalog_publication_summary=local.catalog_publication_summary
    response=harness.client("alice").get(API_PREFIX+CATALOG_PUBLICATIONS_PATH,headers={"Origin":"http://testserver"})
    assert response.status_code==200
    product=response.json()["data"]["products"]["product-linked"]
    assert product["state"]=="published" and product["channels"][0]["accounts"][0]["channel_account_key"]=="acct"


def test_native_rows_match_legacy_summary_including_disabled_account(tmp_path):
    import json
    from test_channel_sqlite_repository import seed_graph, validated_plan, make_payload, make_listing, make_submission, make_account, t
    from commerce_ops.infrastructure.sqlite import SQLiteListingPlanRepository, SQLiteChannelListingRepository, SQLiteSubmissionRepository, SQLiteChannelAccountRepository
    from commerce_ops.application.channel import ChannelAccountStatus
    from commerce_ops.application.channel.services import ChannelQueryService
    from commerce_ops.application.contracts import Capability, ExecutionContext, Source
    from commerce_ops.web.api.channel import _execute_catalog_publications
    path=str(tmp_path/'native.sqlite');seed_graph(path);db=SQLiteDatabase(path)
    plans=SQLiteListingPlanRepository(db)
    plans.create(validated_plan('draft'))
    confirmed=validated_plan('published');plans.create(confirmed)
    plans.save(confirmed,confirmed.confirm(make_payload(),by='alice',at=t(8)))
    from dataclasses import replace
    listing=make_listing(plan_id='published');listing_repo=SQLiteChannelListingRepository(db)
    listing_repo.create(listing)
    listing_repo.save(listing,replace(listing,external_listing_id='EXT-1'))
    SQLiteSubmissionRepository(db).create(make_submission(plan_id='published'))
    SQLiteChannelAccountRepository(db).create(make_account(key='disabled',status=ChannelAccountStatus.DISABLED))
    plans.create(validated_plan('other-account',channel_account_key='disabled'))
    query=ChannelQueryService(store=SQLiteChannelStore(db))
    class LegacyQuery:
        def __getattr__(self,name):
            if name=='catalog_publication_summary':raise AttributeError(name)
            return getattr(query,name)
    ctx=ExecutionContext(actor='viewer',source=Source.WEB,capabilities=[Capability.READ])
    fast=json.loads(_execute_catalog_publications(query,ctx=ctx).body)
    legacy=json.loads(_execute_catalog_publications(LegacyQuery(),ctx=ctx).body)
    assert fast==legacy
    assert fast['data']['products']['pkey-1']['pending_count']==2


def test_bad_summary_relationships_fail_closed():
    import pytest
    from copy import deepcopy
    from commerce_ops.application.channel.catalog_publications import summarize_publications
    from commerce_ops.application.contracts import InvalidStateError
    base={'accounts':[{'channel_account_key':'a','channel':'mercado_libre','display_name':'A'}], 'plans':[], 'listings':[], 'submissions':[], 'associations':[]}
    orphan=deepcopy(base);orphan['submissions']=[{'channel_account_key':'a','channel':'mercado_libre','listing_key':'missing','plan_id':None,'status':'unknown'}]
    duplicate=deepcopy(base);duplicate['accounts']*=2
    mismatch=deepcopy(base);mismatch['associations']=[{'channel_account_key':'a','channel':'paris','product_key':'p','external_listing_id':'EXT'}]
    for case in (orphan,duplicate,mismatch):
        with pytest.raises(InvalidStateError):summarize_publications(case)
