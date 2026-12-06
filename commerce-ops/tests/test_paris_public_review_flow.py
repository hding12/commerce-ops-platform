"""Public review repair through real Application/SQLite/Worker; legacy history retained."""
import json
from datetime import datetime, timezone
from dataclasses import replace
import pytest
import commerce_ops.application.channel as ch
from commerce_ops.application.channel.paris_review_repair import ParisPublicReviewRepairService, PUBLIC_REVIEW_REPAIR_SCHEMA
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError
from commerce_ops.worker import ChannelWorker
from test_paris_review_repair_sqlite import _prepare, _admin, _confirm, Gate, Gateway
from test_channel_store_sqlite import AdapterHarness, SqliteAvailabilityPort, _MonotonicClock

@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('COMMERCE_OPS_DATA_ROOT', str(tmp_path/'data'))
    monkeypatch.setenv('COMMERCE_OPS_SECRETS_ROOT', str(tmp_path/'secrets'))

class PublicGateway:
    def public_review_repair_snapshot(self, account, listing, source):
        value = Gateway().review_repair_snapshot(account, listing, source)
        value['frozen_document']['external_listing_id'] = listing.external_listing_id
        doc = value['frozen_document']['document']
        doc['product'] = {'name':'Synthetic', 'sellerSku':'parent', 'familyId':'fam', 'category':'cat','attributes':[]}
        doc['variants'] = [{'skuSeller':m.effective_seller_sku or m.seller_sku or m.internal_sku,
            'status':'DISABLED','attributes':[], 'medias':[{'position':1,'src':'https://cdn.example/one.jpg'}, {'position':2,'src':'https://cdn.example/two.jpg'}]} for m in listing.members]
        return value

    def review_repair_snapshot(self, *args):
        raise AssertionError('New path must never call BFF')

def setup(tmp_path):
    db, store, old, audit, source, listing = _prepare(tmp_path)
    service=ParisPublicReviewRepairService(store=store,gateway=PublicGateway(),write_gate=Gate(),audit_repository=audit)
    return db,store,old,service,audit,source,listing

def worker(db,store,adapter):
    return ChannelWorker(store=store, adapters={ch.Channel.PARIS:adapter}, availability=SqliteAvailabilityPort(db),write_gate=Gate(),clock=lambda: datetime.now(timezone.utc))

def test_public_preview_claim_replay_and_success_receipt_not_approval(tmp_path):
    db,store,old,service,audit,source,listing=setup(tmp_path)
    p=service.preview(_admin(),publish_submission_id=source.submission_id)
    assert p['transport']=='public' and p['approval_observed']=='rejected'
    assert 'bff_diagnostic' not in p
    result=_confirm(service,source)
    sid=result['submission']['submission_id']
    sub=store.get_submission(sid)
    assert sub.payload.payload_schema_version==PUBLIC_REVIEW_REPAIR_SCHEMA
    assert _confirm(service,source)['replayed']
    a=AdapterHarness(on_update=ch.ListingUpdateResult(external_listing_id=listing.external_listing_id, platform_status='update_accepted'))
    w=worker(db,store,a)
    assert w.run_once()
    sub=store.get_submission(sid)
    assert sub.status is ch.SubmissionStatus.SUCCEEDED
    assert 'approval_not_confirmed' in sub.attempts[-1].note
    assert not w.run_once()
    assert len([x for x in a.calls if x[0]=='update'])==1
    with pytest.raises(ConflictError): _confirm(service,source,key='second')
    with pytest.raises(ConflictError): _confirm(old,source)
    assert len(audit.list(limit=20))==1

@pytest.mark.parametrize('first', ['old','new'])
def test_cross_transport_claim_is_atomic_even_bypassing_application_history_read(tmp_path, first, monkeypatch):
    db,store,old,service,audit,source,listing=setup(tmp_path)
    one,two=(old,service) if first=='old' else (service,old)
    _confirm(one,source)
    monkeypatch.setattr(type(store), "list_submissions_for_listing", lambda *args: ())
    with pytest.raises(ConflictError): _confirm(two,source,key="second")
    assert len(audit.list(limit=20))==1

@pytest.mark.parametrize('change',['sku','identity','metadata'])
def test_transaction_rejects_tampered_binding(tmp_path,change,monkeypatch):
    db,store,old,service,audit,source,listing=setup(tmp_path)
    original=store.create_paris_review_repair_step
    def mutate(self,sub,job,event,context,gate):
        doc=json.loads(sub.payload.payload_bytes)
        if change=='sku': doc['document']['variants'][0]['skuSeller']='other'
        elif change=='identity': doc['external_listing_id']='other'
        else: doc['repair']['publish_submission_id']='other'
        sub=replace(sub,payload=ch.freeze_payload(doc,payload_schema_version=PUBLIC_REVIEW_REPAIR_SCHEMA,frozen_at=sub.payload.frozen_at))
        return original(sub,job,event,context,gate)
    monkeypatch.setattr(type(store), "create_paris_review_repair_step", mutate)
    with pytest.raises(ConflictError): _confirm(service,source)
    assert not audit.list(limit=20)

def test_stale_and_refresh_refuse_before_claim(tmp_path):
    db,store,old,service,audit,source,listing=setup(tmp_path)
    with pytest.raises(InvalidArgumentError): service.preview(_admin(),publish_submission_id=source.submission_id,refresh_media=True)
    with pytest.raises(ConflictError): service.confirm(_admin(),publish_submission_id=source.submission_id,expected_remote_fingerprint='b'*64,reason='test')
    assert not audit.list(limit=20)

def test_timeout_is_unknown_and_never_resent(tmp_path):
    db,store,old,service,audit,source,listing=setup(tmp_path)
    result=_confirm(service,source)
    a=AdapterHarness(on_update=TimeoutError('synthetic timeout'))
    w=worker(db,store,a)
    assert w.run_once()
    sub=store.get_submission(result['submission']['submission_id'])
    assert sub.status is ch.SubmissionStatus.UNKNOWN
    assert not w.run_once()
    assert len([x for x in a.calls if x[0]=='update'])==1


def test_real_cli_runtime_selects_public_service(tmp_path):
    from commerce_ops.config import RuntimeConfig
    from commerce_ops.cli.bootstrap import initialize_runtime
    from commerce_ops.cli.channel_accounts import build_default_context
    config=RuntimeConfig(data_root=str(tmp_path/'runtime'), secrets_root=str(tmp_path/'credentials'))
    initialize_runtime(config)
    context=build_default_context(config=config)
    assert isinstance(context.review_repairs, ParisPublicReviewRepairService)
    assert callable(context.review_repairs._gateway.public_review_repair_snapshot)
    assert callable(context.review_repairs._gateway.public_review_repair_reconcile)

@pytest.mark.parametrize('approval', ['pending','rejected'])
def test_timeout_reconcile_requires_advanced_approval_never_repeats_patch(tmp_path, approval):
    from commerce_ops.application.channel.services import ChannelCommandService
    db,store,old,service,audit,source,listing=setup(tmp_path)
    result=_confirm(service,source)
    class Adapter(AdapterHarness):
        def public_review_repair_reconcile(self,account,listing,payload):
            self.calls.append(('public_reconcile',account.channel_account_key,listing.listing_key,payload))
            return {'outcome':'confirmed' if approval=='pending' else 'unresolved',
                'approval':approval,'content_verified':True,'external_listing_id':listing.external_listing_id}
        def review_repair_snapshot(self,*args):
            raise AssertionError('BFF forbidden')
    a=Adapter(on_update=TimeoutError('synthetic timeout'))
    w=worker(db,store,a)
    assert w.run_once()
    sid=result['submission']['submission_id']
    ChannelCommandService(store=store,write_gate=Gate()).reconcile_submission(_admin(),submission_id=sid)
    assert w.run_once()
    actual=store.get_submission(sid)
    assert actual.status is (ch.SubmissionStatus.SUCCEEDED if approval=='pending' else ch.SubmissionStatus.NEEDS_REVIEW)
    assert len([x for x in a.calls if x[0]=='update'])==1
    assert len([x for x in a.calls if x[0]=='public_reconcile'])==1
