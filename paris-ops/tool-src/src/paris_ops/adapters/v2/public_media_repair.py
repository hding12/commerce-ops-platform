"""Single public PATCH of an existing single-SKU listing's exact source image set."""
import hashlib
import json
import re
from urllib.parse import urlsplit


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':')).encode()).hexdigest()


def snapshot(adapter, account, listing):
    current = adapter.description_update_read(account, listing)
    variants = current.get('variants')
    if len(listing.members) != 1 or not isinstance(variants, list) or len(variants) != 1:
        raise ValueError('public media repair requires one exact remote variant')
    medias = variants[0].get('medias', [])
    if not isinstance(medias, list):
        raise ValueError('invalid remote images')
    return {'external_listing_id': listing.external_listing_id, 'fingerprint': digest(current),
            'media_count': len(medias)}


def validate(envelope, listing):
    doc = envelope.get('document', {})
    rows = envelope.get('evidence', {}).get('rows', [])
    if (envelope.get('external_listing_id') != listing.external_listing_id
            or len(listing.members) != 1 or set(doc) != {'variants'}
            or not isinstance(rows, list) or not 2 <= len(rows) <= 10
            or not isinstance(doc['variants'], list) or len(doc['variants']) != 1
            or not re.fullmatch(r'[0-9a-f]{64}', str(envelope.get('expected_remote_fingerprint', '')))):
        raise ValueError('invalid public media repair binding')
    variant = doc['variants'][0]
    sku = getattr(listing.members[0], 'effective_seller_sku', None) or listing.members[0].seller_sku or listing.members[0].internal_sku
    if set(variant) != {'skuSeller', 'medias'} or variant['skuSeller'] != sku:
        raise ValueError('image repair cannot change other fields')
    expected = []
    for position, row in enumerate(rows, 1):
        url = row['public_url']; parts = urlsplit(url)
        picture_id = row['source_picture_id']
        if (parts.scheme != 'https' or parts.netloc != 'http2.mlstatic.com'
                or parts.query or parts.fragment
                or not re.fullmatch(r'/D_[A-Za-z0-9_-]+\.(?:jpg|jpeg|png)', parts.path)
                or f'_{picture_id}-' not in parts.path
                or row['internal_sku'] != listing.members[0].internal_sku):
            raise ValueError('invalid official compatible image source')
        expected.append({'position': position, 'src': url, 'name': parts.path.rsplit('/', 1)[-1]})
    if variant['medias'] != expected:
        raise ValueError('repair media differs from frozen provenance')
    return doc


def update(adapter, account, listing, envelope):
    from .adapter import _raise_channel
    from .contracts import ChannelFailureKind, ListingUpdateResult
    try:
        doc = validate(envelope, listing)
        before = snapshot(adapter, account, listing)
        if before['fingerprint'] != envelope['expected_remote_fingerprint']:
            raise ValueError('the remote product changed after repair confirmation')
    except (ValueError, KeyError, TypeError):
        raise _raise_channel(kind=ChannelFailureKind.LISTING,
            message='Public media repair binding or remote state changed', code='media_repair_conflict') from None
    external_id = listing.external_listing_id
    result = adapter._call(lambda: adapter._public().update_product(external_id, doc),
        method='PATCH', path=f'/v2/products/{external_id}',
        request_headers={'content-type': 'application/json'},
        request_body=json.dumps(doc, ensure_ascii=False, separators=(',', ':')).encode())
    adapter._channel_failure(result, member_skus=adapter._member_skus(listing), not_found_allowed=False)
    # Acceptance is not image verification; readback is separate and never sends a second PATCH.
    return ListingUpdateResult(external_listing_id=external_id, platform_status='media_pending')
