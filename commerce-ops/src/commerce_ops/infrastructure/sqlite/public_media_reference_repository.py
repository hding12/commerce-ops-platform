"""Atomic, append-only public-reference evidence and plan/media CAS."""
from __future__ import annotations

import json
import sqlite3
from commerce_ops.application.channel.public_media_reference import ExistingPublicMediaReference, media_binding, fingerprint
from commerce_ops.application.channel.media_preparation_service import _plan_fingerprint
from commerce_ops.application.channel.paris_public_media import OPERATION
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import ConflictError, ConfigurationError
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from ._time import encode_datetime, decode_datetime
from .channel_media_repository import _latest_row, _decode_row
from .channel_repository import _PLAN_IDENTITY_SELECT, _PLAN_SNAPSHOT_SELECT, _decode_plan_snapshot


def _plan(conn, pid):
    identity = conn.execute(_PLAN_IDENTITY_SELECT + ' WHERE plan_id=?', (pid,)).fetchone()
    snapshot = conn.execute(_PLAN_SNAPSHOT_SELECT + ' WHERE plan_id=? ORDER BY snapshot_seq DESC LIMIT 1', (pid,)).fetchone()
    return _decode_plan_snapshot(conn, identity, snapshot) if identity is not None and snapshot is not None else None


def _current_upload(conn, account, sha):
    row = _latest_row(conn, account, sha)
    return _decode_row(row).to_public() if row is not None else None


def validate_repair_evidence(conn, envelope, published):
    """The append-only repair claim rechecks source/target evidence in its transaction."""
    doc = envelope.get('evidence', {})
    target, source = _plan(conn, published.plan_id), _plan(conn, doc.get('source_plan_id'))
    if (target is None or source is None or target.status.value != 'confirmed' or target.stale
            or _plan_fingerprint(target) != doc.get('target_plan_fingerprint')
            or _plan_fingerprint(source) != doc.get('source_plan_fingerprint')
            or envelope.get('publish_submission_id') != published.submission_id):
        raise ConflictError('the repair plan evidence changed')
    previous = conn.execute('SELECT reference_id,evidence_json FROM channel_public_media_references WHERE plan_id=? AND binding_hash=? ORDER BY rowid DESC LIMIT 1', (target.plan_id, media_binding(target))).fetchone()
    if previous is None or previous['reference_id'] != doc.get('previous_reference_id'):
        raise ConflictError('the original image reference changed')
    original = json.loads(previous['evidence_json'])['rows']
    rows = doc.get('rows', [])
    if {(r['media_id'], r['sha256']) for r in original} != {(r['media_id'], r['sha256']) for r in rows}:
        raise ConflictError('the original image selection changed')
    for key in (target.channel_account_key, source.channel_account_key):
        account = conn.execute('SELECT status FROM channel_accounts WHERE channel_account_key=?', (key,)).fetchone()
        if account is None or account['status'] != 'enabled':
            raise ConflictError('a bound account was disabled')
    for row in rows:
        linked = conn.execute('SELECT external_listing_id,created_from_plan_id FROM channel_listings WHERE channel_account_key=? AND listing_key=?', (source.channel_account_key, row['source_listing_key'])).fetchone()
        if (linked is None or linked['external_listing_id'] != row['source_external_listing_id']
                or linked['created_from_plan_id'] != source.plan_id
                or _current_upload(conn, source.channel_account_key, row['sha256']) != row['source_upload']
                or _current_upload(conn, target.channel_account_key, row['sha256']) != row['target_upload']):
            raise ConflictError('the repair media provenance changed')


def validate_recovery_claim(conn, submission, published):
    """A separately approved recovery is bound to one immutable unresolved attempt."""
    from .channel_repository import _load_submission
    doc = json.loads(submission.payload.payload_bytes)
    meta = doc.get('recovery', {})
    if meta.get('accept_uncertain_outcome') is not True or not isinstance(meta.get('approval_reason'), str) or not meta['approval_reason'].strip():
        raise ConflictError('explicit recovery approval is missing')
    prior = _load_submission(conn, meta.get('previous_submission_id'))
    from commerce_ops.application.channel.paris_public_media_repair import validate_recovery_source
    if (validate_recovery_source(prior) != submission.payload.payload_schema_version
            or meta.get('schema') != submission.payload.payload_schema_version
            or prior.resubmits_submission_id != published.submission_id
            or prior.listing_key != submission.listing_key or prior.channel_account_key != submission.channel_account_key
            or prior.payload.payload_sha256 != meta.get('previous_payload_sha256')
            or prior.status.value not in ('failed', 'unknown', 'needs_review')
            or fingerprint(prior.to_public()) != meta.get('previous_state_fingerprint')
            or len([a for a in prior.attempts if a.kind.value == 'send']) != 1):
        raise ConflictError('the unresolved attempt binding changed')
    jobs = conn.execute('SELECT status FROM channel_jobs WHERE submission_id=?', (prior.submission_id,)).fetchall()
    if not jobs or any(row['status'] in ('pending', 'running') for row in jobs):
        raise ConflictError('the previous attempt has an active job')
    return prior.submission_id


class SQLitePublicMediaReferenceRepository:
    def __init__(self, database, *, clock=utc_now):
        self.db, self.clock = database, clock
        self.audit = SQLiteAuditEventRepository(database)

    def replay(self, actor, key, plan_id, expected, source_plan_id):
        conn = self.db.connect()
        try:
            row = conn.execute('SELECT reference_id,preview_fingerprint,evidence_json FROM channel_public_media_references WHERE actor=? AND idempotency_key=? AND plan_id=?', (actor, key, plan_id)).fetchone()
            if row is None:
                return None
            if row['preview_fingerprint'] != expected or json.loads(row['evidence_json'])['source_plan_id'] != source_plan_id:
                raise ConflictError('the idempotency key belongs to another reference request')
            return row['reference_id']
        finally:
            conn.close()

    def latest_id(self, plan):
        conn = self.db.connect()
        try:
            row = conn.execute('SELECT reference_id FROM channel_public_media_references WHERE plan_id=? AND binding_hash=? ORDER BY rowid DESC LIMIT 1', (plan.plan_id, media_binding(plan))).fetchone()
            return row['reference_id'] if row else None
        finally:
            conn.close()

    def find(self, plan):
        if plan.channel.value != 'paris':
            return {}
        conn = self.db.connect()
        try:
            row = conn.execute('SELECT * FROM channel_public_media_references WHERE plan_id=? AND binding_hash=? ORDER BY rowid DESC LIMIT 1', (plan.plan_id, media_binding(plan))).fetchone()
            if row is None or (plan.status.value == 'draft' and decode_datetime(row['expires_at']) <= self.clock()):
                return {}
            doc = json.loads(row['evidence_json'])
            if fingerprint(doc) != row['preview_fingerprint'] or doc['source_kind'] != 'existing_public_reference':
                raise ConfigurationError('stored public reference evidence is invalid')
            refs = {}
            for item in doc['rows']:
                ref = ExistingPublicMediaReference(
                    plan_id=doc['target_plan_id'], channel_account_key=doc['target_account_key'],
                    source_revision_id=doc['source_revision_id'], binding_hash=doc['binding_hash'],
                    media_id=item['media_id'], sha256=item['sha256'], public_url=item['public_url'],
                )
                ref.require_binding(plan)
                if ref.sha256 in refs:
                    raise ConfigurationError('stored public references contain duplicate content')
                refs[ref.sha256] = ref
            return refs
        finally:
            conn.close()

    def save(self, *, ctx, reference_id, preview, event, expires_at, write_gate):
        doc = preview['evidence']
        if fingerprint(doc) != preview['fingerprint']:
            raise ConflictError('the public reference preview fingerprint changed')
        conn = self.db.connect()
        try:
            with self.db.transaction(conn):
                write_gate.require_write_allowed_in_transaction(ctx, OPERATION, conn)
                previous = conn.execute('SELECT reference_id,preview_fingerprint FROM channel_public_media_references WHERE actor=? AND idempotency_key=? AND plan_id=?', (ctx.actor, ctx.idempotency_key, doc['target_plan_id'])).fetchone()
                if previous is not None:
                    if previous['preview_fingerprint'] != preview['fingerprint']:
                        raise ConflictError('the idempotency key belongs to another reference request')
                    return False
                target = _plan(conn, doc['target_plan_id'])
                source = _plan(conn, doc['source_plan_id'])
                if (target is None or source is None or target.status.value != 'draft' or target.stale
                        or _plan_fingerprint(target) != doc['target_plan_fingerprint']
                        or _plan_fingerprint(source) != doc['source_plan_fingerprint']):
                    raise ConflictError('a bound plan changed before public references were saved')
                latest = conn.execute('SELECT reference_id FROM channel_public_media_references WHERE plan_id=? AND binding_hash=? ORDER BY rowid DESC LIMIT 1', (target.plan_id, media_binding(target))).fetchone()
                if (latest['reference_id'] if latest else None) != doc['previous_reference_id']:
                    raise ConflictError('the public media selection changed after preview')
                for account_key in (target.channel_account_key, source.channel_account_key):
                    account = conn.execute('SELECT status FROM channel_accounts WHERE channel_account_key=?', (account_key,)).fetchone()
                    if account is None or account['status'] != 'enabled':
                        raise ConflictError('a bound channel account was disabled')
                for item in doc['rows']:
                    linked = conn.execute('SELECT external_listing_id,created_from_plan_id FROM channel_listings WHERE channel_account_key=? AND listing_key=?', (source.channel_account_key, item['source_listing_key'])).fetchone()
                    if (linked is None or linked['external_listing_id'] != item['source_external_listing_id']
                            or linked['created_from_plan_id'] != source.plan_id):
                        raise ConflictError('the local source listing binding changed')
                    actual = _current_upload(conn, target.channel_account_key, item['sha256'])
                    if actual != item['target_upload'] or (actual and actual['status'] in ('pending','unknown')):
                        raise ConflictError('target media changed or has an uncertain upload')
                    source_upload = _current_upload(conn, source.channel_account_key, item['sha256'])
                    if source_upload != item['source_upload'] or not source_upload or source_upload['status'] != 'ready':
                        raise ConflictError('the source upload evidence changed')
                conn.execute('INSERT INTO channel_public_media_references (reference_id,plan_id,actor,idempotency_key,preview_fingerprint,binding_hash,evidence_json,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?)', (
                    reference_id, target.plan_id, ctx.actor, ctx.idempotency_key, preview['fingerprint'],
                    doc['binding_hash'], json.dumps(doc, sort_keys=True, ensure_ascii=False),
                    encode_datetime(event.occurred_at), encode_datetime(expires_at),
                ))
                self.audit.append_locked(conn, event)
                return True
        except sqlite3.Error as exc:
            raise ConfigurationError('public media reference storage is unavailable') from exc
        finally:
            conn.close()
