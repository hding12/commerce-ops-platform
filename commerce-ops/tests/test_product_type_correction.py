from dataclasses import replace
from types import SimpleNamespace
import pytest
from core.v2 import Product, Style, Variant, MediaRef, SkuRef, SkuBasis
from commerce_ops.cli.intake_settings import load_intake_product_types
from commerce_ops.application.product.type_correction import (
    corrected_product, ProductTypeCorrectionService, TypeCorrectionPrecondition)
from commerce_ops.application.contracts import ExecutionContext, Source, Capability, ConflictError, InvalidStateError
from commerce_ops.adapters.product_core.revision_adapter import ProductCoreRevisionAdapter
from commerce_ops.infrastructure.files import RevisionFileRepository
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.paths import DataPaths


def test_compatible_type_correction_preserves_product_and_rejects_real_schema_change(tmp_path):
    registry = load_intake_product_types()
    original = Product('product-1', 'test-mat', 'Alfombra', product_type_key='ai-unclassified',
                       adapter_version='0.1.0', styles=[Style('style-1', 'DEFAULT', name='Base', variants=[Variant('variant-1', 'DEFAULT', sku=SkuRef('GNR-0001-DFT-NA-NA', SkuBasis('DEFAULT')), detail_media_refs=[MediaRef(sha256='a'*64, filename='mat.png')])])])
    updated = corrected_product(original, registry, 'alfombras', '0.1.0')
    assert replace(updated, product_type_key=original.product_type_key) == original
    with pytest.raises(InvalidStateError):
        corrected_product(updated, registry, 'cojin', '0.1.0')
    version = registry.versions('leggings')[-1]
    with pytest.raises(InvalidStateError, match='rebuilding'):
        corrected_product(original, registry, 'leggings', version)


def test_correction_request_and_locked_precondition_reject_content_and_revision_drift(tmp_path):
    registry = load_intake_product_types()
    original = Product('product-1', 'test-mat', 'Alfombra', product_type_key='ai-unclassified',
                       adapter_version='0.1.0', styles=[Style('style-1', 'DEFAULT', name='Base', variants=[Variant('variant-1', 'DEFAULT', sku=SkuRef('GNR-0001-DFT-NA-NA', SkuBasis('DEFAULT')), detail_media_refs=[MediaRef(sha256='a'*64, filename='mat.png')])])])
    paths = DataPaths(RuntimeConfig(data_root=str(tmp_path/'data'), secrets_root=str(tmp_path/'secrets')))
    paths.initialize()
    adapter = ProductCoreRevisionAdapter(RevisionFileRepository(paths))
    latest = SimpleNamespace(product_key='test-mat', revision_id='old-rev', revision_number=1)
    metadata = SimpleNamespace(latest=lambda key: latest)
    products = SimpleNamespace(get=lambda key, rev: original)
    service = ProductTypeCorrectionService(metadata=metadata, products=products, registry=registry,
                                           snapshots=adapter, executor=None)
    ctx = ExecutionContext(actor='tester', source=Source.CLI,
                           capabilities=frozenset({Capability.PRODUCT_WRITE}))
    req = service.prepare(ctx, product_key='test-mat', expected_revision_id='old-rev',
                          target_key='alfombras', target_version='0.1.0', reason='分类修正')
    checker = TypeCorrectionPrecondition(products=products, registry=registry, snapshots=adapter)
    checker.check(req, latest)
    with pytest.raises(ConflictError):
        checker.check(req, SimpleNamespace(product_key='test-mat', revision_id='newer', revision_number=2))
    edited = replace(corrected_product(original, registry, 'alfombras', '0.1.0'), name='Changed')
    with pytest.raises(InvalidStateError, match='preserve'):
        checker.check(replace(req, snapshot=adapter.make_snapshot(edited, req.snapshot.revision_id)), latest)
