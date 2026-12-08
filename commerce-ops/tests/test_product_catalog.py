"""商品目录入库时间批量投影与页面排序。"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
from commerce_ops.application.contracts import Capability, ExecutionContext, InvalidStateError, PermissionDeniedError, Source
from commerce_ops.application.product.catalog import ProductCatalogQueryService
from commerce_ops.infrastructure.sqlite import SQLiteProductCatalogRepository
from commerce_ops.infrastructure.sqlite.repositories import encode_datetime
from commerce_ops.web.pages.products import _order_catalog_items

from test_product_catalog_web import (
    _RevisionSeeder,
    _product,
    _read_context,
    _seeded_runtime,
)


def _set_revision_time(runtime, product_key: str, revision_number: int, value: dt.datetime) -> None:
    conn = runtime.database.connect()
    try:
        conn.execute(
            "UPDATE product_revisions SET created_at = ? WHERE product_key = ? AND revision_number = ?",
            (encode_datetime(value), product_key, revision_number),
        )
        conn.commit()
    finally:
        conn.close()


def test_initial_revision_time_is_batched_and_ignores_later_revision(tmp_path: Path) -> None:
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    first = dt.datetime(2026, 1, 1, 10, tzinfo=dt.timezone.utc)
    same_instant_other_zone = dt.datetime(2026, 1, 1, 12, tzinfo=dt.timezone(dt.timedelta(hours=2)))
    later = dt.datetime(2026, 1, 3, 10, tzinfo=dt.timezone.utc)
    seeder.seed(_product("cal-a", "Inicial A"), revision_id="rev-a1", revision_number=1, mutation_id="mut-a1")
    seeder.seed(_product("cal-a", "Revisado A"), revision_id="rev-a2", revision_number=2, mutation_id="mut-a2", parent_revision_id="rev-a1")
    seeder.seed(_product("cal-b", "Inicial B"), revision_id="rev-b1", revision_number=1, mutation_id="mut-b1")
    seeder.seed(_product("cal-c", "Inicial C"), revision_id="rev-c1", revision_number=1, mutation_id="mut-c1")
    _set_revision_time(runtime, "cal-a", 1, first)
    _set_revision_time(runtime, "cal-a", 2, later)
    _set_revision_time(runtime, "cal-b", 1, same_instant_other_zone)
    _set_revision_time(runtime, "cal-c", 1, later)

    timestamps = SQLiteProductCatalogRepository(runtime.database).list_initial_revision_created_at()
    assert timestamps == {"cal-a": first, "cal-b": same_instant_other_zone, "cal-c": later}

    listing = runtime.product_catalog_query.list_products(_read_context())
    by_key = {item.product_key: item.to_public() for item in listing.items}
    assert by_key["cal-a"]["intake_created_at"] == "2026-01-01T10:00:00+00:00"
    assert by_key["cal-b"]["intake_created_at"] == "2026-01-01T10:00:00+00:00"
    assert by_key["cal-c"]["intake_created_at"] == "2026-01-03T10:00:00+00:00"
    # Application JSON 序列仍按 product_key 排列；仅页面之后负责按时间展示。
    assert [item.product_key for item in listing.items] == ["cal-a", "cal-b", "cal-c"]


def test_hero_batch_reader_matches_single_product_reads(tmp_path: Path) -> None:
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    for key in ("hero-a", "hero-b"):
        seeder.seed(_product(key, key), revision_id=f"{key}-r1", revision_number=1, mutation_id=f"{key}-m1")
    repo = runtime.hero_versions
    keys = ("hero-a", "hero-b")
    batch = repo.list_for_products(keys)
    assert tuple(batch) == keys
    assert batch == {key: repo.list(key) for key in keys}


def test_classification_projection_is_fresh_and_skips_hero_reader(tmp_path: Path) -> None:
    runtime = _seeded_runtime(tmp_path)
    seeder = _RevisionSeeder(runtime)
    seeder.seed(_product("classify-fresh", "Old name"), revision_id="fresh-r1", revision_number=1, mutation_id="fresh-m1")
    seeder.seed(_product("classify-fresh", "Newest name"), revision_id="fresh-r2", revision_number=2, mutation_id="fresh-m2", parent_revision_id="fresh-r1")

    class HeroSpy:
        def list(self, product_key):
            raise AssertionError("classification projection must not read Hero versions")

    query = ProductCatalogQueryService(metadata=runtime.revision_metadata_repository,
        catalog=runtime.product_catalog_repository, products=ProductCoreRevisionAdapter(runtime.revision_files),
        hero_versions=HeroSpy())
    result = query.list_classification_products(_read_context())
    assert result == (type(result[0])("classify-fresh", "Newest name", "calzado-deportivo"),)


def test_classification_identity_listing_is_authoritative_and_fails_closed(tmp_path: Path) -> None:
    runtime = _seeded_runtime(tmp_path)
    _RevisionSeeder(runtime).seed(_product("identity", "Current"), revision_id="identity-r1", revision_number=1, mutation_id="identity-m1")
    query = runtime.product_catalog_query
    identities = query.list_classification_identities(_read_context())
    assert [(item.product_key, item.revision_id) for item in identities] == [("identity", "identity-r1")]
    assert query.get_classification_product(identities[0], _read_context()).name == "Current"

    class BadCatalog:
        def __init__(self, rows): self.rows, self.calls = rows, 0
        def list_active_revisions(self): self.calls += 1; return self.rows
    for rows in ((object(),), (identities[0], identities[0])):
        bad = BadCatalog(rows)
        query._catalog = bad
        with pytest.raises(InvalidStateError): query.list_classification_identities(_read_context())
        assert bad.calls == 1

    denied_catalog = BadCatalog(())
    query._catalog = denied_catalog
    denied = ExecutionContext(actor="viewer", source=Source.WEB, capabilities=frozenset())
    with pytest.raises(PermissionDeniedError): query.list_classification_identities(denied)
    assert denied_catalog.calls == 0


def test_legacy_catalog_without_optional_batch_port_keeps_missing_time(tmp_path: Path) -> None:
    runtime = _seeded_runtime(tmp_path)
    _RevisionSeeder(runtime).seed(
        _product("legacy-item", "Producto anterior"),
        revision_id="legacy-r1", revision_number=1, mutation_id="legacy-m1",
    )

    class LegacyCatalog:
        def list_active_revisions(self):
            return runtime.product_catalog_repository.list_active_revisions()

    query = ProductCatalogQueryService(
        metadata=runtime.revision_metadata_repository,
        catalog=LegacyCatalog(),
        products=ProductCoreRevisionAdapter(runtime.revision_files),
    )
    item = query.list_products(_read_context()).items[0]
    assert item.intake_created_at is None
    assert item.to_public()["intake_created_at"] is None


def test_optional_batch_port_rejects_naive_datetime(tmp_path: Path) -> None:
    runtime = _seeded_runtime(tmp_path)
    _RevisionSeeder(runtime).seed(
        _product("naive-item", "Fecha inválida"),
        revision_id="naive-r1", revision_number=1, mutation_id="naive-m1",
    )

    class NaiveCatalog:
        def list_active_revisions(self):
            return runtime.product_catalog_repository.list_active_revisions()

        def list_initial_revision_created_at(self):
            return {"naive-item": dt.datetime(2026, 1, 1)}

    query = ProductCatalogQueryService(
        metadata=runtime.revision_metadata_repository,
        catalog=NaiveCatalog(),
        products=ProductCoreRevisionAdapter(runtime.revision_files),
    )
    with pytest.raises(InvalidStateError):
        query.list_products(_read_context())


def test_page_order_is_utc_descending_with_stable_ties_and_missing_last() -> None:
    items = [
        {"product_key": "cal-z", "intake_created_at": "2026-01-01T12:00:00+02:00"},
        {"product_key": "cal-missing", "intake_created_at": None},
        {"product_key": "cal-new", "intake_created_at": "2026-01-02T00:00:00Z"},
        {"product_key": "cal-a", "intake_created_at": "2026-01-01T10:00:00+00:00"},
    ]
    assert [item["product_key"] for item in _order_catalog_items(items)] == [
        "cal-new", "cal-a", "cal-z", "cal-missing",
    ]
