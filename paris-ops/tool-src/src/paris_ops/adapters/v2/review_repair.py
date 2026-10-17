"""已有 Paris 链接复审的窄只读预览与确定性指纹。"""
from __future__ import annotations
import hashlib
import json
from copy import deepcopy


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
        if len(item['medias'])<2 or any(not isinstance(m,dict) or not isinstance(m.get('src'),str) or not m['src'].startswith('https://') or not isinstance(m.get('position'),int) for m in item['medias']):
            reject('review_media_context_invalid')
        peer=next(p for p in public_variants if p['id']==item['id'])
        if [(m['position'],m['src']) for m in item['medias']] != [(m.get('position'),m.get('src')) for m in peer.get('medias',[])]:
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
    body=envelope['document']
    if body != fresh['frozen_document']['document']:
        reject('review_frozen_document_mismatch')
    external_id=listing.external_listing_id
    result=adapter._call(lambda:adapter.session.bff.patch_product(external_id,body),
        method='PATCH',path=f'/api/products/{external_id}',request_headers={'content-type':'application/json'},
        request_body=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode())
    adapter._channel_failure(result,member_skus=adapter._member_skus(listing))
    # The request has been sent. Any inconclusive read is UNKNOWN, never safe to resend.
    try:
        read=adapter._call(lambda:adapter._public().get_product(external_id),method='GET',path=f'/v2/products/{external_id}')
        adapter._channel_failure(read,member_skus=adapter._member_skus(listing))
        observed=read.data
        expected={v['id']:[(m['position'],m['src']) for m in v['medias']] for v in body['variants']}
        actual={v['id']:[(m['position'],m['src']) for m in v['medias']] for v in observed['variants']}
        if observed.get('id')!=external_id or expected!=actual or preserved_facts(observed)!=preserved_facts(fresh['document']) or observed.get('statusApproval') not in {'pending','approved'}:
            raise ValueError('unconfirmed')
        return ListingUpdateResult(external_listing_id=external_id,platform_status=observed['statusApproval'])
    except Exception as exc:
        raise ParisTransportError('response_parse_failed',code='review_result_unconfirmed') from None


def preserved_facts(document):
    """Public readback projection excluding only review/lifecycle/media processing fields."""
    return {**{k:document.get(k) for k in ('id','name','sellerId','sellerSku','family','category','channels','attributes')},
        'variants':sorted([{k:v.get(k) for k in ('id','sku','skuSeller','attributes','prices','stock','stockQuantity','quantity')}
                           for v in document.get('variants',[])],key=lambda v:v['id'])}
