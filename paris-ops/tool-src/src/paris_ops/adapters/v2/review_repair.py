"""已有 Paris 链接复审的窄只读预览与确定性指纹。"""
from __future__ import annotations
import hashlib
import json
import ipaddress
import socket
import urllib.request
import warnings
from copy import deepcopy
from io import BytesIO
from urllib.parse import urlsplit


_TRUSTED_MEDIA_HOST = 'cl-cenco-pim-static.ecomm.cencosud.com'
_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_MAX_IMAGE_PIXELS = 24_000_000


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_cdn_image(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme != 'https' or parts.hostname != _TRUSTED_MEDIA_HOST
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443) or not parts.path or parts.fragment):
            raise ValueError('untrusted image URL')
        addresses = {item[4][0] for item in socket.getaddrinfo(_TRUSTED_MEDIA_HOST, 443, type=socket.SOCK_STREAM)}
        if not addresses:
            raise ValueError('untrusted image endpoint')
        for value in addresses:
            ip = ipaddress.ip_address(value)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                raise ValueError('untrusted image endpoint')
        opener = urllib.request.build_opener(_NoRedirect())
        response = opener.open(urllib.request.Request(url, headers={'Accept':'image/*'}, method='GET'), timeout=10)
        with response:
            if getattr(response, 'status', 0) != 200:
                raise ValueError('image readback failed')
            length = response.headers.get('Content-Length')
            if length is not None and int(length) > _MAX_IMAGE_BYTES:
                raise ValueError('image too large')
            data = response.read(_MAX_IMAGE_BYTES + 1)
        if not data or len(data) > _MAX_IMAGE_BYTES:
            raise ValueError('image too large')
        return data
    except Exception:
        raise ValueError('image readback inconclusive') from None


def _image_pixels(data):
    from PIL import Image, ImageFile
    # Do not mutate Pillow's process-global decoder policy. If another caller
    # enabled truncated-image recovery, fail closed for this security boundary.
    if ImageFile.LOAD_TRUNCATED_IMAGES:
        raise ValueError('permissive image decoder is enabled')
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(BytesIO(data)) as image:
            if image.width <= 0 or image.height <= 0 or image.width * image.height > _MAX_IMAGE_PIXELS:
                raise ValueError('image dimensions unsafe')
            image.load()
            return image.size, image.convert('RGBA').tobytes()


def _temporary_media_url(result):
    if not isinstance(getattr(result, 'ok', None), bool) or not result.ok:
        return None
    status = getattr(result, 'status_code', None)
    if not isinstance(status, int) or not (0 < status < 400):
        return None
    data = getattr(result, 'data', None)
    if isinstance(data, dict):
        data = data.get('results', data.get('medias', data.get('urls')))
    if isinstance(data, dict):
        data = [data]
    values = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                values.append(item)
            elif isinstance(item, dict):
                values.extend(item[key] for key in ('url','src','mediaUrl') if isinstance(item.get(key), str))
    elif isinstance(data, str):
        values = [data]
    if len(values) != 1:
        return None
    try:
        parts = urlsplit(values[0])
        if (parts.scheme != 'https' or not parts.hostname or parts.username is not None
                or parts.password is not None or not parts.path or parts.fragment
                or (parts.port is not None and parts.port != 443)):
            return None
    except (TypeError, ValueError):
        return None
    return values[0]


def _ordered_medias(value):
    if not isinstance(value, list) or any(not isinstance(item, dict) or not isinstance(item.get('position'), int) or isinstance(item.get('position'), bool) for item in value):
        raise ValueError('invalid media list')
    ordered = sorted(value, key=lambda item: item['position'])
    if [item['position'] for item in ordered] != list(range(1, len(ordered) + 1)):
        raise ValueError('invalid media positions')
    return ordered


def reconcile(adapter, account, listing, envelope):
    """Read-only reconciliation for a claimed refresh attempt; never uploads or PATCHes."""
    repair = envelope.get('repair') if isinstance(envelope, dict) else None
    expected = envelope.get('document') if isinstance(envelope, dict) else None
    refs = repair.get('source_media') if isinstance(repair, dict) else None
    source = getattr(adapter, '_review_media_blob_source', None)
    if (not isinstance(refs, list) or source is None or not isinstance(expected, dict)
            or repair.get('refresh_media') is not True
            or repair.get('source_channel_account_key') != getattr(account, 'channel_account_key', None)
            or not isinstance(repair.get('source_plan_id'), str)
            or not isinstance(repair.get('source_revision_id'), str)):
        return {'outcome':'unresolved','media_verified':False}
    positions = list(range(1, len(refs) + 1))
    if len(refs) < 2 or len(refs) > 10 or any(
            not isinstance(ref, dict) or ref.get('position') != position
            for position, ref in zip(positions, refs, strict=False)):
        return {'outcome':'unresolved','media_verified':False}
    current = snapshot(adapter, account, listing, None)
    actual = current['frozen_document']['document']
    # Compare full BFF context while excluding only the replaced media URLs.
    expected_facts = deepcopy(expected)
    actual_facts = deepcopy(actual)
    if len(expected_facts.get('variants', [])) != 1 or len(actual_facts.get('variants', [])) != 1:
        return {'outcome':'unresolved','media_verified':False,
                'approval':current.get('approval'),'fingerprint':current.get('fingerprint')}
    # Paris transitions DISABLED -> LOCKED while review is pending. This is an
    # observed lifecycle outcome, not a price, inventory or content edit.
    expected_facts['variants'][0].pop('status', None)
    actual_facts['variants'][0].pop('status', None)
    # The frozen source media selection, rather than the legacy remote media
    # list, defines the expected positions after refresh.
    expected_facts['variants'][0]['medias'] = positions
    try:
        actual_facts['variants'][0]['medias'] = [m['position'] for m in _ordered_medias(actual_facts['variants'][0].get('medias', []))]
    except ValueError:
        return {'outcome':'unresolved','media_verified':False,
                'approval':current.get('approval'),'fingerprint':current.get('fingerprint')}
    if expected_facts != actual_facts or len(actual.get('variants', [])) != 1:
        return {'outcome':'unresolved','media_verified':False,
                'approval':current.get('approval'),'fingerprint':current.get('fingerprint')}
    public_variants = current['document'].get('variants', [])
    if len(public_variants) != 1 or len(public_variants[0].get('medias', [])) != len(refs):
        return {'outcome':'unresolved','media_verified':False,
                'approval':current.get('approval'),'fingerprint':current.get('fingerprint')}
    try:
        for ref, media in zip(refs, _ordered_medias(public_variants[0]['medias']), strict=True):
            if (not isinstance(ref, dict) or ref.get('variant_id') != actual['variants'][0].get('id')
                    or not isinstance(ref.get('media_id'), str) or ref.get('media_id') != ref.get('sha256')):
                raise ValueError('source reference mismatch')
            blob = source.read(media_id=ref['media_id'], sha256=ref['sha256'])
            if (blob is None or getattr(blob, 'media_id', None) != ref['media_id']
                    or getattr(blob, 'sha256', None) != ref['sha256']
                    or not isinstance(getattr(blob, 'data', None), bytes)
                    or hashlib.sha256(blob.data).hexdigest() != ref['sha256']):
                raise ValueError('source blob mismatch')
            if _image_pixels(blob.data) != _image_pixels(_fetch_cdn_image(media.get('src'))):
                raise ValueError('media pixels differ')
    except Exception:
        return {'outcome':'unresolved','media_verified':False,
                'approval':current.get('approval'),'fingerprint':current.get('fingerprint')}
    approval = current.get('approval')
    outcome = 'confirmed' if approval in {'pending','approved'} else 'unresolved'
    return {'outcome':outcome,'media_verified':True,'approval':approval,
            'fingerprint':current.get('fingerprint'),
            'external_listing_id':listing.external_listing_id}


def fingerprint(document):
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def snapshot(adapter, account, listing, source_payload):
    adapter._guard_identity(account, listing)
    adapter._require_account_enabled(account)
    from .adapter import _raise_channel
    from .contracts import ChannelFailureKind
    def reject(code, details=None):
        raise _raise_channel(kind=ChannelFailureKind.LISTING, message='Paris review snapshot is unavailable', code=code, details=details)
    bff = adapter.session.bff
    if bff is None:
        reject('bff_capability_missing')
    auth = adapter._call(lambda: adapter._public().authenticate(), method='POST', path='/v1/auth/apiKey')
    adapter._channel_failure(auth, member_skus=adapter._member_skus(listing))
    data = auth.data if isinstance(auth.data, dict) else {}
    token = data.get('accessToken')
    seller = (data.get('jwtPayload') or {}).get('seller_id')
    if not isinstance(token, str) or not token.strip() or not isinstance(seller, str) or not seller.strip():
        reject('review_auth_shape_invalid')
    bff.set_token(token)
    bff.set_seller_id(seller)
    external_id = listing.external_listing_id
    if not isinstance(external_id, str) or not external_id:
        reject('missing_external_id')
    result = adapter._call(lambda: adapter._public().get_product(external_id), method='GET', path=f'/v2/products/{external_id}')
    adapter._channel_failure(result, member_skus=adapter._member_skus(listing))
    current = result.data
    if not isinstance(current, dict) or current.get('id') != external_id or current.get('sellerId') != seller:
        reject('review_remote_identity_mismatch')
    seller_sku = current.get('sellerSku')
    if not isinstance(seller_sku, str) or not seller_sku:
        reject('review_seller_sku_missing')
    search = adapter._call(lambda: bff.search_products({'sellerId':seller, 'search':seller_sku, 'limit':'20', 'offset':'0'}), method='GET', path='/api/products/search')
    adapter._channel_failure(search, member_skus=adapter._member_skus(listing))
    body = search.data if isinstance(search.data, dict) else {}
    rows = body.get('results', [])
    if rows == []:
        search = adapter._call(lambda: bff.search_products({'sellerId':seller, 'search':external_id, 'limit':'20', 'offset':'0'}), method='GET', path='/api/products/search')
        adapter._channel_failure(search, member_skus=adapter._member_skus(listing))
        body = search.data if isinstance(search.data, dict) else {}
        rows = body.get('results', [])
    if rows == []:
        search = adapter._call(lambda: bff.search_products({'sellerId':seller, 'statusApproval':current.get('statusApproval'), 'sort':'-createdAt', 'limit':'20', 'offset':'0'}), method='GET', path='/api/products/search')
        adapter._channel_failure(search, member_skus=adapter._member_skus(listing))
        body = search.data if isinstance(search.data, dict) else {}
        rows = body.get('results', [])
    matches = [v for v in rows if isinstance(v, dict) and v.get('id') == external_id] if isinstance(rows, list) else []
    if len(matches) != 1:
        reject('review_bff_identity_unresolved', {'root_keys':list(body), 'result_type':type(rows).__name__, 'result_count':len(rows) if isinstance(rows,list) else 0, 'first_keys':list(rows[0]) if isinstance(rows,list) and rows and isinstance(rows[0],dict) else []})
    row = matches[0]
    if row.get('sellerId') != seller or row.get('sellerSku') != seller_sku:
        reject('review_bff_identity_mismatch')
    document = build_document(row, current, reject)
    remote_fingerprint = fingerprint({'public':current, 'bff_context':document})
    desired = deepcopy(document)
    for entries in desired['product']['publish'].values():
        for entry in entries:
            entry['publish'] = True
            entry['allowEvent'] = True
    return {'document':current, 'fingerprint':remote_fingerprint, 'status':current.get('status'),
            'approval':current.get('statusApproval'),
            'rejection_reasons':[r for v in current.get('variants',[]) for r in (v.get('rejectionReasons') or [])],
            'repair_supported':True,
            'bff_diagnostic':{'matched':True, 'variant_count':len(document['variants'])},
            'frozen_document':{'repair':{'expected_remote_fingerprint':remote_fingerprint,
                'pre_status':current.get('status'), 'pre_approval':current.get('statusApproval')},
                'document':desired}}


def build_document(row, current, reject):
    """Copy all existing write-context fields; never infer identities or omit variants."""
    product = {key:deepcopy(row.get(key)) for key in ('id','name','sellerSku','attributes','publish','schPublish')}
    product['familyId'] = (row.get('family') or {}).get('id')
    product['category'] = (row.get('category') or {}).get('id')
    if any(not isinstance(product[k],str) or not product[k] for k in ('id','name','sellerSku','familyId','category')):
        reject('review_product_context_missing')
    if not isinstance(product['attributes'],list) or not isinstance(product['schPublish'],dict):
        reject('review_product_context_missing')
    variants = row.get('variants')
    if not isinstance(variants,list) or not variants:
        reject('review_variant_context_missing')
    ids = [v.get('id') for v in variants if isinstance(v,dict)]
    public_variants = current.get('variants',[])
    if len(ids)!=len(variants) or any(not isinstance(v,str) or not v for v in ids) or len(set(ids))!=len(ids) or set(ids)!={v.get('id') for v in public_variants}:
        reject('review_variant_identity_mismatch')
    result=[]
    for v in variants:
        item={k:deepcopy(v.get(k)) for k in ('id','sku','skuSeller','attributes','prices','medias','status')}
        if any(not isinstance(item[k],str) or not item[k] for k in ('id','sku','skuSeller','status')) or any(not isinstance(item[k],list) for k in ('attributes','prices','medias')):
            reject('review_variant_context_missing')
        if len(item['medias'])>10 or any(not isinstance(m,dict) or not isinstance(m.get('src'),str) or not m['src'].startswith('https://') or not isinstance(m.get('position'),int) for m in item['medias']):
            reject('review_media_context_invalid')
        peer=next(p for p in public_variants if p['id']==item['id'])
        try:
            bff_medias = _ordered_medias(item['medias'])
            public_medias = _ordered_medias(peer.get('medias',[]))
        except ValueError:
            reject('review_media_context_invalid')
        if [(m['position'],m['src']) for m in bff_medias] != [(m['position'],m.get('src')) for m in public_medias]:
            reject('review_media_views_disagree')
        result.append(item)
    publish=product['publish']
    if not isinstance(publish,dict) or not publish:
        reject('review_publish_context_missing')
    skus={v['sku'] for v in result}
    for entries in publish.values():
        if not isinstance(entries,list) or not entries or any(not isinstance(e,dict) or e.get('variantSku') not in skus or not isinstance(e.get('publish'),bool) or not isinstance(e.get('allowEvent'),bool) for e in entries):
            reject('review_publish_context_invalid')
    return {'product':product,'variants':result}


def update(adapter, account, listing, envelope):
    from .adapter import _raise_channel
    from .contracts import ChannelFailureKind, ListingUpdateResult
    from .errors import ParisTransportError
    def reject(code):
        raise _raise_channel(kind=ChannelFailureKind.LISTING, message='Paris review repair preflight failed', code=code)
    if not isinstance(envelope.get('repair'),dict) or not isinstance(envelope.get('document'),dict):
        reject('review_envelope_invalid')
    fresh=snapshot(adapter,account,listing,None)
    if fresh['approval']!='rejected' or fresh['fingerprint']!=envelope['repair'].get('expected_remote_fingerprint'):
        reject('review_remote_changed')
    # Exact comparison disallows price/stock/content changes injected into the envelope.
    body=deepcopy(envelope['document'])
    if body != fresh['frozen_document']['document']:
        reject('review_frozen_document_mismatch')
    external_id=listing.external_listing_id
    refresh = envelope['repair'].get('refresh_media') is True
    source_bytes = []
    if not refresh and any(len(v.get('medias', ())) < 2 for v in body.get('variants', [])):
        reject('review_media_context_invalid')
    if refresh:
        blob_source = getattr(adapter, '_review_media_blob_source', None)
        refs = envelope['repair'].get('source_media')
        if blob_source is None or not callable(getattr(blob_source, 'read', None)):
            reject('review_media_source_missing')
        if not isinstance(refs, list) or not 2 <= len(refs) <= 10 or len(body['variants']) != 1:
            reject('review_source_media_invalid')
        variant = body['variants'][0]
        variant_id = variant.get('id')
        members = getattr(listing, 'members', ())
        member_skus = [getattr(member, 'internal_sku', None) for member in members]
        if len(members) != 1 or len(member_skus) != 1 or not isinstance(member_skus[0], str):
            reject('review_source_sku_invalid')
        if (envelope['repair'].get('source_channel_account_key') != getattr(account, 'channel_account_key', None)
                or not isinstance(envelope['repair'].get('source_plan_id'), str)
                or not isinstance(envelope['repair'].get('source_revision_id'), str)):
            reject('review_source_binding_mismatch')
        for position, ref in enumerate(refs, start=1):
            if (not isinstance(ref, dict) or ref.get('variant_id') != variant_id
                    or ref.get('variant_sku') != member_skus[0] or ref.get('position') != position
                    or not isinstance(ref.get('media_id'), str)
                    or not isinstance(ref.get('sha256'), str)
                    or ref['media_id'] != ref['sha256']):
                reject('review_source_media_mismatch')
        prepared_blobs = []
        for ref in refs:
            try:
                blob = blob_source.read(media_id=ref['media_id'], sha256=ref['sha256'])
                if (blob is None or getattr(blob, 'media_id', None) != ref['media_id']
                        or getattr(blob, 'sha256', None) != ref['sha256']
                        or not isinstance(getattr(blob, 'data', None), bytes)
                        or hashlib.sha256(blob.data).hexdigest() != ref['sha256']):
                    reject('review_source_media_unavailable')
                mime = getattr(blob, 'mime_type', None)
                suffix = {'image/jpeg':'jpg','image/png':'png','image/webp':'webp'}.get(mime)
                if suffix is None:
                    reject('review_source_media_invalid')
                _image_pixels(blob.data)
                prepared_blobs.append((ref, blob.data, suffix))
            except Exception:
                reject('review_source_media_unavailable')
        urls = []
        for ref, image_data, suffix in prepared_blobs:
            try:
                source_bytes.append(image_data)
                uploaded = adapter._call(
                    lambda: adapter.session.bff.upload_temp_media(image_data, f"{ref['sha256']}.{suffix}"),
                    method='POST', path='/api/medias/upload-temp',
                )
                url = _temporary_media_url(uploaded)
                if url is None:
                    raise ParisTransportError('response_parse_failed',code='review_media_upload_unconfirmed')
                urls.append(url)
            except Exception:
                # Once upload has been attempted, even a first-call timeout or
                # nominal rejection may have created a remote object. Never retry.
                raise ParisTransportError('response_parse_failed',code='review_media_upload_unconfirmed') from None
        try:
            after_upload = snapshot(adapter, account, listing, None)
            if (after_upload.get('approval') != 'rejected'
                    or after_upload.get('fingerprint') != envelope['repair'].get('expected_remote_fingerprint')):
                raise ValueError('remote listing changed')
        except Exception:
            raise ParisTransportError('response_parse_failed',code='review_prepatch_unconfirmed') from None
        variant['medias'] = [{'position': i, 'src': url} for i, url in enumerate(urls, start=1)]
    try:
        result=adapter._call(lambda:adapter.session.bff.patch_product(external_id,body),
            method='PATCH',path=f'/api/products/{external_id}',request_headers={'content-type':'application/json'},
            request_body=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode())
        adapter._channel_failure(result,member_skus=adapter._member_skus(listing))
    except Exception:
        if refresh:
            raise ParisTransportError('response_parse_failed',code='review_patch_unconfirmed') from None
        raise
    # The request has been sent. Any inconclusive read is UNKNOWN, never safe to resend.
    try:
        read=adapter._call(lambda:adapter._public().get_product(external_id),method='GET',path=f'/v2/products/{external_id}')
        adapter._channel_failure(read,member_skus=adapter._member_skus(listing))
        observed=read.data
        expected={v['id']:[(m['position'],m['src']) for m in v['medias']] for v in body['variants']}
        actual={v['id']:[(m['position'],m['src']) for m in _ordered_medias(v['medias'])] for v in observed['variants']}
        media_ok = expected == actual
        if refresh:
            remote_variants = {v.get('id'): v for v in observed.get('variants', []) if isinstance(v, dict)}
            remote_medias = _ordered_medias(remote_variants.get(body['variants'][0]['id'], {}).get('medias', []))
            media_ok = len(remote_medias) == len(source_bytes)
            if media_ok:
                for source, media in zip(source_bytes, remote_medias, strict=True):
                    url = media.get('src') if isinstance(media, dict) else None
                    try:
                        if not isinstance(url, str) or _image_pixels(source) != _image_pixels(_fetch_cdn_image(url)):
                            media_ok = False
                            break
                    except Exception:
                        media_ok = False
                        break
        if observed.get('id')!=external_id or not media_ok or preserved_facts(observed)!=preserved_facts(fresh['document']) or observed.get('statusApproval') not in {'pending','approved'}:
            raise ValueError('unconfirmed')
        return ListingUpdateResult(external_listing_id=external_id,platform_status=observed['statusApproval'])
    except Exception as exc:
        raise ParisTransportError('response_parse_failed',code='review_result_unconfirmed') from None


def preserved_facts(document):
    """Public readback projection excluding only review/lifecycle/media processing fields."""
    return {**{k:document.get(k) for k in ('id','name','sellerId','sellerSku','family','category','channels','attributes')},
        'variants':sorted([{k:v.get(k) for k in ('id','sku','skuSeller','attributes','prices','stock','stockQuantity','quantity')}
                           for v in document.get('variants',[])],key=lambda v:v['id'])}
