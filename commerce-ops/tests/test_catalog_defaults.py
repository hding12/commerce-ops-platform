"""S7 商品库主图封面选择的确定性回归测试。"""

from __future__ import annotations

import datetime as dt

from core.v2 import ItemStatus, Variant, VariantDims

from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
from commerce_ops.application.media.hero import HeroVersion, HeroVersionStatus
from commerce_ops.application.product.catalog import ProductCatalogQueryService
from commerce_ops.application.product.hero import HeroVersionBinding

from test_product_catalog_web import (
    _RevisionSeeder, _SHA_A, _SHA_B, _SHA_C, _default_style, _product,
    _read_context, _seeded_runtime,
)

UTC = dt.timezone.utc


class _HeroCatalogRepo:
    def __init__(self, versions: list[HeroVersion]) -> None:
        self.versions = tuple(versions)

    def list(self, product_key: str):
        return self.versions


def _hero(product_key: str, version_id: str, name: str, *, sha: str,
          updated_at: dt.datetime, status: HeroVersionStatus = HeroVersionStatus.READY,
          variant_id: str = "v-first", created_at: dt.datetime | None = None,
          bindings: tuple[HeroVersionBinding, ...] | None = None) -> HeroVersion:
    return HeroVersion(
        hero_version_id=version_id, product_key=product_key, version_name=name,
        created_by="test", created_at=created_at or updated_at - dt.timedelta(days=1),
        updated_at=updated_at, status=status,
        bindings=bindings or (HeroVersionBinding(variant_id=variant_id, sha256=sha),),
    )


def test_catalog_thumbnail_uses_latest_ready_updated_at_and_first_active_variant(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    product = _product(
        "hero-defaults-1", "Producto con portada",
        styles=[_default_style(variants=[
            Variant("v-1", "NEGRO-42", dimensions=VariantDims(color="negro", size="42")),
            Variant("v-2", "ROJO-42", dimensions=VariantDims(color="rojo", size="42")),
            Variant("v-archived", "ARCHIVED", status=ItemStatus.ARCHIVED,
                    dimensions=VariantDims(color="archived", size="42")),
        ])],
    )
    seeder.seed(product, revision_id="rev-hero-defaults", revision_number=1,
                mutation_id="mut-hero-defaults")
    versions = [
        _hero("hero-defaults-1", "hero-old", "版本旧", sha=_SHA_A,
              created_at=dt.datetime(2026, 1, 2, tzinfo=UTC),
              updated_at=dt.datetime(2026, 1, 4, tzinfo=UTC),
              bindings=(HeroVersionBinding("v-2", _SHA_A),
                        HeroVersionBinding("v-1", _SHA_B),
                        HeroVersionBinding("v-archived", _SHA_C))),
        _hero("hero-defaults-1", "hero-new", "版本最新", sha=_SHA_B,
              created_at=dt.datetime(2026, 1, 1, tzinfo=UTC),
              updated_at=dt.datetime(2026, 1, 5, tzinfo=UTC),
              bindings=(HeroVersionBinding("v-2", _SHA_A),
                        HeroVersionBinding("v-1", _SHA_B),
                        HeroVersionBinding("v-archived", _SHA_C))),
        _hero("hero-defaults-1", "hero-archived", "版本归档", sha=_SHA_C,
              updated_at=dt.datetime(2026, 1, 6, tzinfo=UTC),
              status=HeroVersionStatus.ARCHIVED, variant_id="v-1"),
        _hero("hero-defaults-1", "hero-draft", "版本草稿", sha=_SHA_A,
              updated_at=dt.datetime(2026, 1, 5, tzinfo=UTC),
              status=HeroVersionStatus.DRAFT, variant_id="v-1"),
    ]
    service = ProductCatalogQueryService(
        metadata=runtime.revision_metadata_repository,
        catalog=runtime.product_catalog_repository,
        products=ProductCoreRevisionAdapter(runtime.revision_files),
        hero_versions=_HeroCatalogRepo(versions),
    )
    item = service.list_products(_read_context()).items[0]
    assert item.thumbnail_sha256 == _SHA_B
    assert item.thumbnail_hero_version_name == "版本最新"


def test_catalog_thumbnail_has_no_detail_fallback_when_ready_hero_is_missing(tmp_path) -> None:
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(_product("hero-defaults-2", "Solo detalle"), revision_id="rev-hero-2",
                revision_number=1, mutation_id="mut-hero-2")
    service = ProductCatalogQueryService(
        metadata=runtime.revision_metadata_repository,
        catalog=runtime.product_catalog_repository,
        products=ProductCoreRevisionAdapter(runtime.revision_files),
        hero_versions=_HeroCatalogRepo([]),
    )
    item = service.list_products(_read_context()).items[0]
    assert item.thumbnail_sha256 is None
    assert item.thumbnail_hero_version_name is None
