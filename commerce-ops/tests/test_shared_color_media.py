from dataclasses import replace
import pytest
from core.v2 import Product, Style, Variant, VariantDims, MediaRef
from core.v2.media import set_shared_detail_media, set_variant_detail_media
from core.v2.media_identity import media_group_id
from core.v2.serialization import product_to_dict, product_from_dict
from core.v2.errors import InvalidStateError


def sample():
    return Product('p', 'synthetic-shirt', name='Polera', product_type_key='clothing', adapter_version='1', styles=(Style('s', 'DEFAULT', name='Liso', variants=(
        Variant('m', 'VM', dimensions=VariantDims(color='azul', size='M')),
        Variant('l', 'VL', dimensions=VariantDims(color='azul', size='L')),
        Variant('r', 'VR', dimensions=VariantDims(color='rojo', size='M')),
    )),))


def test_one_authoritative_list_and_new_size_inherits():
    p = sample(); style = p.styles[0]; key = media_group_id(style.style_id, style.variants[0])
    refs = (MediaRef('a' * 64, filename='synthetic.png'),)
    saved = set_shared_detail_media(p, key, refs)
    assert [v.detail_media_refs for v in saved.styles[0].variants] == [refs, refs, ()]
    encoded = product_to_dict(saved)
    assert len(encoded['styles'][0]['shared_detail_media']) == 1
    assert all(v['detail_media_refs'] == [] for v in encoded['styles'][0]['variants'])
    assert product_from_dict(encoded) == saved
    added = replace(saved.styles[0], variants=(*saved.styles[0].variants, Variant('xl', 'VXL', dimensions=VariantDims(color='azul', size='XL'))))
    assert added.variants[-1].detail_media_refs == refs
    assert p.styles[0].variants[0].detail_media_refs == ()
    with pytest.raises(InvalidStateError):
        set_variant_detail_media(saved, 'm', ())


def test_legacy_roundtrip_and_shared_order_change_are_independent():
    p = sample(); assert product_from_dict(product_to_dict(p)) == p
    assert 'shared_detail_media' not in product_to_dict(p)['styles'][0]
    key = media_group_id('s', p.styles[0].variants[0])
    refs = (MediaRef('a' * 64), MediaRef('b' * 64))
    saved = set_shared_detail_media(p, key, refs)
    changed = set_shared_detail_media(saved, key, refs[::-1])
    assert all(v.detail_media_refs == refs[::-1] for v in changed.styles[0].variants[:2])
    assert saved.styles[0].variants[0].detail_media_refs == refs
