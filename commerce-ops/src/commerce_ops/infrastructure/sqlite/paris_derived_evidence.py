"""Transactional validation for the two narrowly scoped Paris repair claims."""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlsplit

from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError
from .channel_repository import _load_latest_plan_snapshot


_SHA = re.compile(r"^[0-9a-f]{64}$")


def _conflict(reason: str) -> None:
    raise ConflictError(reason)


def _plan_binding(conn, plan_id, source):
    plan = _load_latest_plan_snapshot(conn, plan_id)
    if (plan is None or plan.channel.value != "paris" or plan.status.value != "confirmed"
            or plan.stale or plan.plan_id != source.plan_id
            or plan.channel_account_key != source.channel_account_key
            or plan.source_revision_id != source.source_revision_id):
        _conflict("paris_repair_plan_binding_changed")
    return plan


def _enabled_account(conn, account_key):
    row = conn.execute("SELECT status,channel FROM channel_accounts WHERE channel_account_key=?", (account_key,)).fetchone()
    if row is None or row["status"] != "enabled" or row["channel"] != "paris":
        _conflict("paris_repair_account_disabled_or_changed")


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def validate_derived_media_claim(conn, envelope, source, listing):
    if not isinstance(envelope, dict):
        raise InvalidStateError("paris_derived_media_payload_invalid")
    rows = envelope.get("rows")
    if (not isinstance(rows, list) or not 2 <= len(rows) <= 10
            or envelope.get("profile") not in ("paris-outpaint-v1", "paris-outpaint-v2", "paris-background-v1", "paris-background-v2")
            or not isinstance(envelope.get("expected_remote_fingerprint"), str)
            or not _SHA.fullmatch(envelope["expected_remote_fingerprint"])):
        raise InvalidStateError("paris_derived_media_rows_invalid")
    plan = _plan_binding(conn, source.plan_id, source)
    _enabled_account(conn, source.channel_account_key)
    if (envelope.get("publish_submission_id") != source.submission_id
            or envelope.get("external_listing_id") != listing.external_listing_id
            or envelope.get("source_revision_id") != source.source_revision_id
            or envelope.get("product_key") != plan.product_key
            or envelope.get("source_hero_version_id") not in plan.hero_version_refs):
        _conflict("paris_derived_media_source_binding_changed")
    if len(listing.members) != 1:
        _conflict("paris_derived_media_requires_single_sku")
    plan_members = [m for m in plan.members if m.internal_sku == listing.members[0].internal_sku]
    if len(plan_members) != 1:
        _conflict("paris_derived_media_sku_binding_changed")
    sid, origin = envelope.get("submission_id"), envelope.get("delivery_origin")
    if not isinstance(sid, str) or not re.fullmatch(r"dmr-[0-9a-f]{24}", sid) or not isinstance(origin, str):
        _conflict("paris_derived_media_delivery_invalid")
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.port not in (None,443) or parsed.path or parsed.query or parsed.fragment):
        _conflict("paris_derived_media_delivery_invalid")
    if envelope.get("preview_fingerprint") != _fingerprint({k:v for k,v in envelope.items() if k != "preview_fingerprint"}):
        _conflict("paris_derived_media_preview_changed")
    bound = {m.internal_sku: m for m in listing.members}
    variant_ids = {}
    for sku, member in bound.items():
        assignment = conn.execute(
            "SELECT a.variant_id,a.variant_key,p.product_key FROM sku_assignments a"
            " JOIN sku_product_allocations p ON p.product_id=a.product_id WHERE a.internal_sku=?",
            (sku,),
        ).fetchone()
        if (assignment is None or assignment['product_key'] != plan.product_key
                or assignment['variant_key'] != member.variant_key):
            _conflict('paris_derived_media_sku_binding_changed')
        variant_ids[sku] = assignment['variant_id']
    source_hero = envelope.get("source_hero_version_id")
    hero_id = envelope.get("hero_version_id")
    hero_rows = conn.execute(
        "SELECT hv.hero_version_id,hv.product_key,hv.status,'variant' AS binding_kind,"
        "hvb.variant_id,NULL AS media_group_id,hvb.media_sha256 FROM hero_versions hv "
        "JOIN hero_version_bindings hvb USING(hero_version_id) WHERE hv.hero_version_id IN (?,?) "
        "UNION ALL SELECT hv.hero_version_id,hv.product_key,hv.status,'group' AS binding_kind,"
        "NULL AS variant_id,hcb.media_group_id,hcb.media_sha256 FROM hero_versions hv "
        "JOIN hero_color_media_bindings hcb USING(hero_version_id) WHERE hv.hero_version_id IN (?,?) "
        "ORDER BY hero_version_id,binding_kind,variant_id,media_group_id",
        (source_hero, hero_id, source_hero, hero_id),
    ).fetchall()
    heroes = {}
    for r in hero_rows:
        heroes.setdefault(r["hero_version_id"], []).append(r)
    if (not source_hero or not hero_id or source_hero == hero_id
            or any(r["product_key"] != plan.product_key for rs in heroes.values() for r in rs)
            or not heroes.get(source_hero) or not heroes.get(hero_id)
            or any(r["status"] not in ("ready", "archived") for r in heroes[source_hero])
            or any(r["status"] != "ready" for r in heroes[hero_id])):
        _conflict("paris_derived_media_hero_binding_changed")
    source_bindings = {r["variant_id"]: r["media_sha256"] for r in heroes[source_hero] if r['binding_kind']=='variant'}
    derived_bindings = {r["variant_id"]: r["media_sha256"] for r in heroes[hero_id] if r['binding_kind']=='variant'}
    source_groups = {r["media_group_id"]: r["media_sha256"] for r in heroes[source_hero] if r['binding_kind']=='group'}
    derived_groups = {r["media_group_id"]: r["media_sha256"] for r in heroes[hero_id] if r['binding_kind']=='group'}
    positions = set()
    source_hashes, target_hashes, hero_roles = set(), set(), []
    if len({r.get("internal_sku") for r in rows if isinstance(r, dict)}) != 1:
        raise InvalidStateError("paris_derived_media_requires_single_sku")
    for row in rows:
        if not isinstance(row, dict):
            raise InvalidStateError("paris_derived_media_row_invalid")
        src, target = row.get("source_sha256"), row.get("sha256")
        sku, pos = row.get("internal_sku"), row.get("position")
        if (not isinstance(src, str) or not _SHA.fullmatch(src) or not isinstance(target, str)
                or not _SHA.fullmatch(target) or target == src or sku not in bound
                or type(pos) is not int or pos < 1 or pos in positions
                or row.get("basename") not in (None, f"{envelope['profile']}-{src}.png")):
            raise InvalidStateError("paris_derived_media_evidence_invalid")
        positions.add(pos)
        source_hashes.add(src); target_hashes.add(target)
        if row.get("role") not in ("hero", "detail"):
            raise InvalidStateError("paris_derived_media_role_invalid")
        if row["role"] == "hero":
            hero_roles.append(row)
        src_gallery = conn.execute(
            "SELECT maf.width,maf.height FROM product_gallery_assets pga JOIN media_asset_facts maf USING(sha256)"
            " WHERE pga.product_key=? AND pga.sha256=?", (plan.product_key, src)
        ).fetchone()
        gallery = conn.execute(
            "SELECT pga.basename,maf.image_format,maf.width,maf.height FROM product_gallery_assets pga"
            " JOIN media_asset_facts maf USING(sha256) WHERE pga.product_key=? AND pga.sha256=?",
            (plan.product_key, target),
        ).fetchone()
        small_source_profile = envelope['profile'] in ('paris-outpaint-v2','paris-background-v2')
        min_source_width = 800 if small_source_profile else 1000
        output_width = max(1000,src_gallery['width']) if src_gallery and small_source_profile else (src_gallery['width'] if src_gallery else 0)
        expected_output = ((output_width,(output_width*7+4)//5) if small_source_profile
                           else (src_gallery['width'],(src_gallery['width']*7+4)//5) if src_gallery else None)
        if (src_gallery is None or gallery is None or src_gallery['width'] < min_source_width
                or src_gallery['width'] != src_gallery['height']
                or (gallery['basename'],gallery['image_format'],gallery['width'],gallery['height']) !=
                   (f"{envelope['profile']}-{src}.png",'png',*expected_output)
                or type(row.get('width')) is not int or type(row.get('height')) is not int
                or (row['width'],row['height']) != (gallery['width'],gallery['height'])):
            _conflict("paris_derived_media_gallery_facts_changed")
        foreground = row.get('foreground_preservation')
        if foreground is not None:
            from commerce_ops.application.channel.paris_foreground import validate_foreground
            try:
                if envelope['profile'] not in ('paris-background-v1','paris-background-v2') or row.get('source_crop') is not None:
                    raise ValueError
                validate_foreground(foreground,src_gallery['width'],src_gallery['height'],target,profile=envelope['profile'])
            except (ValueError,TypeError,KeyError):
                _conflict('paris_foreground_evidence_invalid')
        if envelope['profile'] == 'paris-background-v1' and row['role'] == 'hero' and foreground is None:
            _conflict('paris_foreground_evidence_missing')
        if envelope['profile'] == 'paris-background-v2' and foreground is None:
            _conflict('paris_foreground_evidence_missing')
        crop = row.get('source_crop')
        if crop is not None and (not isinstance(crop, dict) or set(crop) != {'retain_height','reason'}
                or crop.get('reason') != 'remove_bottom_promotional_strip'
                or type(crop.get('retain_height')) is not int
                or not src_gallery['height']//2 <= crop['retain_height'] < src_gallery['height']):
            _conflict('paris_derived_media_crop_evidence_invalid')
        proof_group = row.get('source_media_group_id')
        # Group-only claims need a unique stored group AND the exact SKU's
        # immutable original publish hero. Never infer ownership from any group.
        source_hero_matches = False
        if proof_group is not None:
            try:
                from commerce_ops.application.channel.public_media_reference import PUBLIC_PUBLISH_PATH
                original = json.loads(source.payload.payload_bytes)
                matches = [v for v in original['variants'] if v.get('skuSeller') == bound[sku].effective_seller_sku]
                medias = [m for m in matches[0]['medias'] if m.get('position') == 1] if len(matches) == 1 else []
                url = urlsplit(medias[0]['src']) if len(medias) == 1 else None
                source_hero_matches = bool(url and url.scheme == 'https' and not url.query and not url.fragment
                    and re.fullmatch(PUBLIC_PUBLISH_PATH, url.path)
                    and url.path.rsplit('/',1)[-1].split('.')[0] == src)
            except (KeyError, TypeError, ValueError, IndexError):
                source_hero_matches = False
        # A clone of a legacy variant-bound Hero is stored by the current
        # shared-colour mutation as group bindings. Validate each side against
        # its actual representation; keep the frozen SKU image and uniqueness
        # proof when either side uses a group.
        source_matches = (source_bindings.get(variant_ids[sku]) == src
                          or [g for g,h in source_groups.items() if h == src] == [proof_group])
        target_matches = (derived_bindings.get(variant_ids[sku]) == target
                          or [g for g,h in derived_groups.items() if h == target] == [proof_group])
        group_matches = (isinstance(proof_group,str) and source_hero_matches
                         and source_matches and target_matches)
        direct_matches = (source_bindings.get(variant_ids[sku]) == src and derived_bindings.get(variant_ids[sku]) == target)
        if proof_group is not None and not group_matches and not direct_matches:
            _conflict('paris_derived_media_source_group_binding_changed')
        if row.get("role") == "hero" and derived_bindings.get(variant_ids[sku]) != target and not group_matches:
            _conflict("paris_derived_media_hero_binding_changed")
        if row.get("role") == "hero" and source_bindings.get(variant_ids[sku]) != src and not group_matches:
            _conflict("paris_derived_media_source_hero_binding_changed")
        if row.get("public_url") != f"{envelope.get('delivery_origin','').rstrip('/')}/public/channel-media/{envelope.get('submission_id')}/{target}.png":
            _conflict("paris_derived_media_delivery_binding_changed")
    if (positions != set(range(1, len(rows) + 1)) or len(source_hashes) != len(rows)
            or len(target_hashes) != len(rows) or len(hero_roles) != 1):
        raise InvalidStateError("paris_derived_media_positions_or_roles_invalid")
    if hero_roles[0]["position"] != 1:
        _conflict("paris_derived_media_hero_not_first")
    doc, base = envelope.get("document"), envelope.get("base_document")
    if (not isinstance(doc, dict) or not isinstance(base, dict) or set(doc) != {"product","variants"}
            or set(base) != set(doc) or not isinstance(doc["variants"], list) or len(doc["variants"]) != 1
            or not isinstance(base["variants"], list) or len(base["variants"]) != 1):
        _conflict("paris_derived_media_document_shape_changed")
    expected_media=[{"position":r["position"], "src":r["public_url"], "name":r["sha256"]+".png"} for r in rows]
    expected_doc=json.loads(json.dumps(base))
    expected_doc["variants"][0]["medias"] = expected_media
    member=listing.members[0]
    if (expected_doc != doc or doc["variants"][0].get("skuSeller") != member.effective_seller_sku
            or doc["variants"][0].get("status") not in ("ENABLED","DISABLED")):
        _conflict("paris_derived_media_nonmedia_fields_changed")


def validate_derived_recovery_claim(submission, previous):
    """Exactly one explicit accepted-media or preflight-conflict recovery."""
    try:
        new=json.loads(submission.payload.payload_bytes)
        old=json.loads(previous.payload.payload_bytes)
        def protected(rows):
            if (new.get('recovery') or {}).get('kind') == 'background_revision':
                return [{k:row[k] for k in ('source_sha256','internal_sku','role','position')} for row in rows]
            return [{k:v for k,v in row.items() if k != 'public_url'} for row in rows]
        from commerce_ops.application.channel.paris_derived_media import eligible_media_recovery
        recovery = new.get('recovery', {})
        preflight = recovery.get('kind') == 'preflight_conflict'
        expected = {'submission_id':previous.submission_id, 'payload_sha256':previous.payload.payload_sha256}
        if preflight:
            expected['kind'] = 'preflight_conflict'
        if recovery.get('kind') == 'background_revision':
            if new.get('profile') != 'paris-background-v1' or old.get('profile') != 'paris-outpaint-v1' or previous.status.value != 'succeeded':
                raise ValueError('invalid background revision source')
            expected['kind'] = 'background_revision'
        manual = recovery.get('kind') == 'manual_attested'
        if manual:
            from commerce_ops.application.channel.paris_media_manual_recovery import manual_recovery_reference
            expected = manual_recovery_reference(previous, reason=recovery.get('reason'),
                accept_delayed_effects=recovery.get('accept_delayed_effects'))
        valid = ((manual or eligible_media_recovery(previous, preflight_conflict=preflight))
            and previous.payload.payload_schema_version == 'paris.derived_media_replace.v1'
            and (manual or not old.get('recovery'))
            and recovery == expected
            and previous.resubmits_submission_id == submission.resubmits_submission_id
            and previous.plan_id == submission.plan_id
            and previous.source_revision_id == submission.source_revision_id
            and previous.channel_account_key == submission.channel_account_key
            and previous.listing_key == submission.listing_key
            and protected(old['rows']) == protected(new['rows']))
    except (AttributeError, KeyError, TypeError, ValueError, InvalidStateError):
        valid=False
    if not valid:
        _conflict('paris_derived_recovery_binding_invalid')


def validate_manual_media_history(submission, prior):
    new = json.loads(submission.payload.payload_bytes)
    recovery = new.get('recovery') or {}
    candidates = [p for p in prior if p.submission_id == recovery.get('submission_id')]
    if len(candidates) != 1 or len(prior) not in (1, 2):
        _conflict('paris_manual_media_history_changed')
    previous = candidates[0]
    validate_derived_recovery_claim(submission, previous)
    ancestor_ref = json.loads(previous.payload.payload_bytes).get('recovery')
    others = [p for p in prior if p.submission_id != previous.submission_id]
    if ancestor_ref:
        if len(others) != 1 or others[0].submission_id != ancestor_ref.get('submission_id'):
            _conflict('paris_manual_media_ancestor_changed')
        validate_derived_recovery_claim(previous, others[0])
    elif others:
        _conflict('paris_manual_media_unexpected_history')
    return previous.submission_id


def validate_stock_claim(conn, envelope, source, listing):
    if not isinstance(envelope, dict) or envelope.get("publish_submission_id") != source.submission_id:
        raise InvalidStateError("paris_stock_repair_payload_invalid")
    plan = _plan_binding(conn, source.plan_id, source)
    _enabled_account(conn, source.channel_account_key)
    if envelope.get("external_listing_id") != listing.external_listing_id:
        _conflict("paris_stock_repair_listing_identity_changed")
    planned={m.internal_sku:m.publish_quantity for m in plan.members}
    members={m.internal_sku:m for m in listing.members}
    if not planned or len(planned)!=len(plan.members) or len(members)!=len(listing.members) or not members or not set(members).issubset(planned):
        _conflict("paris_stock_repair_members_changed")
    rows, snapshot=envelope.get("rows"), envelope.get("base_snapshot")
    if (not isinstance(rows,list) or not rows or not isinstance(snapshot,dict)
            or snapshot.get("external_listing_id")!=listing.external_listing_id
            or not isinstance(snapshot.get("rows"),list)):
        raise InvalidStateError("paris_stock_repair_rows_invalid")
    remote={}; marketplace=set()
    for row in snapshot["rows"]:
        if not isinstance(row,dict):
            _conflict("paris_stock_repair_snapshot_invalid")
        sku, mk=row.get("internal_sku"),row.get("marketplace_sku")
        if (sku not in members or sku in remote or not isinstance(mk,str) or not mk or mk in marketplace
                or row.get("external_variant_id")!=members[sku].external_variant_id
                or row.get("seller_sku")!=members[sku].effective_seller_sku
                or type(row.get("quantity")) is not int or row["quantity"]<0):
            _conflict("paris_stock_repair_snapshot_invalid")
        remote[sku]=row;marketplace.add(mk)
    if set(remote)!=set(members):
        _conflict("paris_stock_repair_snapshot_members_changed")
    remote_fp=_fingerprint({"external_listing_id":listing.external_listing_id,
        "rows":sorted(snapshot["rows"],key=lambda r:r["marketplace_sku"])})
    if (snapshot.get("fingerprint")!=remote_fp or envelope.get("expected_remote_fingerprint")!=remote_fp
            or envelope.get("preview_fingerprint")!=_fingerprint({k:v for k,v in envelope.items() if k!='preview_fingerprint'})):
        _conflict("paris_stock_repair_fingerprint_changed")
    seen=set()
    for row in rows:
        if not isinstance(row,dict):
            _conflict("paris_stock_repair_rows_invalid")
        sku=row.get("internal_sku");target=row.get("target_quantity")
        if (sku not in remote or sku in seen or type(target) is not int or not 0<target<=2**31-1
                or target!=planned[sku] or type(row.get("current_quantity")) is not int or row['current_quantity']!=0
                or remote[sku]['quantity']!=0
                or {k:v for k,v in row.items() if k not in ('current_quantity','target_quantity')}!=remote[sku]):
            _conflict("paris_stock_repair_quantity_or_identity_changed")
        seen.add(sku)
    if seen!={sku for sku,row in remote.items() if row['quantity']==0}:
        _conflict("paris_stock_repair_zero_subset_changed")


def validate_completed_publish_recovery(conn, source):
    """Only the attested ancestor may remain unresolved during this media-only update."""
    from .channel_repository import _load_submission, _load_job
    from commerce_ops.application.channel.manual_publish_retry import completed_manual_retry_parent
    from types import SimpleNamespace
    store = SimpleNamespace(get_submission=lambda sid: _load_submission(conn, sid),
        list_jobs_for_submission=lambda sid: tuple(_load_job(conn, row['job_id']) for row in
            conn.execute('SELECT job_id FROM channel_jobs WHERE submission_id=?', (sid,))))
    parent = completed_manual_retry_parent(store, source)
    event = conn.execute('SELECT actor,source,action,object_id,result,change_summary FROM audit_events WHERE event_id=?',
                         ('audit-'+source.submission_id,)).fetchone()
    try:
        facts = json.loads(event['change_summary'])
        valid = (event['actor'] == source.created_by and event['source'] == 'cli'
            and event['action'] == 'channel.manual_publish_retry.confirm'
            and event['object_id'] == source.listing_key and event['result'] == 'success'
            and facts['source_submission_id'] == parent.submission_id
            and facts['new_submission_id'] == source.submission_id
            and facts['payload_sha256'] == source.payload.payload_sha256
            and facts['manual_not_found_attested'] is True
            and facts['duplicate_publish_risk_acknowledged'] is True)
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        _conflict('paris_derived_media_completed_recovery_audit_missing')
    return parent.submission_id
