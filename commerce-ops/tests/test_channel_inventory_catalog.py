from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.inventory.channel_catalog import ChannelInventoryCatalogService
from commerce_ops.infrastructure.sqlite.database import SQLiteDatabase
from commerce_ops.infrastructure.sqlite.sales_repository import SQLiteSalesRepository


class _Query:
    def __init__(self, accounts, listings):
        self.accounts_by_key = {account.channel_account_key: account for account in accounts}
        self.listings = listings

    def list_accounts(self, _context):
        return tuple(self.accounts_by_key.values())

    def get_account(self, _context, key):
        return self.accounts_by_key[key]

    def list_listings_for_account(self, _context, key):
        return tuple(self.listings.get(key, ()))


class _Snapshots:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def get(self, account, listing):
        self.calls.append((account, listing))
        return self.rows.get((account, listing))


class _Sales:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def accounts(self, _context):
        self.calls += 1
        return self.rows


class _SalesRepository:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def sales_by_item_variation(self, account, *, since, until):
        self.calls.append((account, since, until))
        return self.result


def _account(key):
    return SimpleNamespace(channel_account_key=key, display_name=f"Store {key}",
                           channel=SimpleNamespace(value="mercado_libre"),
                           status=SimpleNamespace(value="enabled"))


def _listing(key, account, member, *, status="active", external="MLC123"):
    return SimpleNamespace(
        listing_key=key, channel_account_key=account, product_key="p1",
        external_listing_id=external, lifecycle_status=SimpleNamespace(value=status),
        members=(member,),
    )


def _member(key="m1", *, variant="v1", sku="sku1", kind="uniform", components=()):
    return SimpleNamespace(member_key=key, external_variant_id=variant, internal_sku=sku,
                           packaging_kind=kind, packaging_name="Pack" if kind == "fixed_bundle" else None,
                           components=components)


def _service(*, sales=None, sales_result=None, snapshots=None, listings=None):
    accounts = [_account("a"), _account("b")]
    repository = _SalesRepository(sales_result or {"rows": [], "sales_as_of": None, "sales_complete": False})
    service = ChannelInventoryCatalogService(
        query=_Query(accounts, listings or {}), snapshots=_Snapshots(snapshots or {}), sales=sales,
        sales_repository=repository, clock=lambda: datetime(2026, 10, 12, tzinfo=timezone.utc),
    )
    return service, repository


def test_sales_dates_follow_chile_day_and_packaging_is_confirmed_only():
    service, repo = _service(sales=_Sales([{"channel_account_key": "a"}]),
                             listings={"a": [_listing("l1", "a", _member())]})
    service._packaging = SimpleNamespace(get_confirmed_member_packaging=lambda *args: {"units_per_sale": 3})
    result = service.catalog(ExecutionContext("editor", Source.WEB), "a")
    assert repo.calls == [("a", "2026-09-12", "2026-10-11")]
    assert result["rows"][0]["units_per_sale"] == 3
    assert result["rows"][0]["packaging_name"] == "3 件套"


def test_inventory_ignores_unassigned_rows_even_when_active():
    rows = [_listing("l1", "a", _member(), external=None),
            _listing("l2", "a", _member(), external="  "),
            _listing("l3", "a", _member())]
    service, _ = _service(listings={"a": rows})
    for key in (None, rows[0].product_key):
        result = service.catalog(ExecutionContext("editor", Source.WEB), "a", product_key=key)
        assert [r["row_key"] for r in result["rows"]] == ["l3:m1"]


def test_catalog_keeps_account_scope_and_only_uses_confirmed_listing_rows():
    listing_a = _listing("l1", "a", _member())
    listing_b = _listing("l2", "b", _member("m2", variant="v2"))
    service, _ = _service(listings={"a": [listing_a], "b": [listing_b]})
    ctx = ExecutionContext("editor", Source.WEB)

    result = service.catalog(ctx, "a")

    assert result["account"]["channel_account_key"] == "a"
    assert [row["row_key"] for row in result["rows"]] == ["l1:m1"]
    assert result["rows"][0]["external_member_id"] == "v1"
    assert result["rows"][0]["packaging_kind"] is None
    assert result["rows"][0]["units_per_sale"] is None


def test_catalog_projects_bound_listing_sku_product_and_packaging():
    source_member = _member(sku="source-sku")
    source_member.packaging_name = "单件"
    listing = _listing("listing-source", "a", source_member)
    service, _ = _service(listings={"a": [listing]})
    service._packaging = SimpleNamespace(get_confirmed_member_packaging=lambda *_args: {
        "product_key": "target-product", "variant_key": "target-variant",
        "internal_sku": "target-sku", "packaging_id": "pack-5", "packaging_version": 2,
        "plan_id": "source-plan", "snapshot_seq": 1, "units_per_sale": 5,
        "binding_version_id": "binding-version-1",
    })

    row = service.catalog(ExecutionContext("editor", Source.WEB), "a")["rows"][0]

    assert row["product_key"] == "target-product"
    assert row["internal_sku"] == "target-sku"
    assert row["units_per_sale"] == 5
    assert row["packaging_name"] == "5 件套"
    assert row["binding_version_id"] == "binding-version-1"


def test_catalog_sales_are_account_authorized_and_incomplete_is_unknown():
    listing = _listing("l1", "a", _member())
    denied, denied_repo = _service(listings={"a": [listing]})
    denied_result = denied.catalog(ExecutionContext("viewer", Source.WEB), "a")
    assert denied_result["rows"][0]["sold_quantity_30d"] is None
    assert denied_repo.calls == []

    repo_result = {"rows": [{"item_id": "MLC123", "variation_id": "v1", "sold_quantity": 4}],
                   "sales_as_of": "2026-10-12T00:00:00Z", "sales_complete": False}
    allowed, _ = _service(sales=_Sales([{"channel_account_key": "a", "coverage": {"status": "complete"}}]),
                          sales_result=repo_result, listings={"a": [listing]})
    row = allowed.catalog(ExecutionContext("editor", Source.WEB), "a")["rows"][0]
    assert row["sold_quantity_30d"] is None
    assert row["sales_as_of"] == "2026-10-12T00:00:00Z"
    assert row["sales_complete"] is False


def test_catalog_maps_variant_snapshot_and_keeps_deleted_listing():
    listing = _listing("l1", "a", _member(), status="external_deleted")
    snapshot = SimpleNamespace(values={
        "family_id": "family-1", "title": "Top", "channel_status": "paused",
        "variation.v1.label": "Azul M", "variation.v1.thumbnail_url": "https://img.example/v1.jpg",
    })
    service, _ = _service(snapshots={("a", "l1"): snapshot}, listings={"a": [listing]})
    row = service.catalog(ExecutionContext("editor", Source.WEB), "a")["rows"][0]
    assert row["family_id"] == "family-1"
    assert row["label"] == "Azul M"
    assert row["thumbnail"] == "https://img.example/v1.jpg"
    assert row["lifecycle_status"] == "external_deleted"


def test_fixed_bundle_rows_keep_confirmed_components_and_count_sales_as_sets():
    components = (SimpleNamespace(internal_sku="sku1", quantity=2),
                  SimpleNamespace(internal_sku="sku2", quantity=1))
    listing = _listing("l1", "a", _member(kind="fixed_bundle", components=components))
    service, _ = _service(
        sales=_Sales([{"channel_account_key": "a", "coverage": {}}]),
        sales_result={"rows": [{"item_id": "MLC123", "variation_id": "v1", "sold_quantity": 3}],
                      "sales_as_of": "asof", "sales_complete": True},
        listings={"a": [listing]},
    )
    row = service.catalog(ExecutionContext("editor", Source.WEB), "a")["rows"][0]
    assert row["sold_quantity_30d"] == 3
    assert row["units_per_sale"] == 3
    assert row["target_kind"] == "fixed_bundle"
    assert row["bundle_components"] == [
        {"internal_sku": "sku1", "quantity_per_set": 2},
        {"internal_sku": "sku2", "quantity_per_set": 1},
    ]


def test_catalog_sorts_complete_sales_descending():
    listings = [_listing("l1", "a", _member()), _listing("l2", "a", _member("m2", variant="v2"))]
    service, _ = _service(
        sales=_Sales([{"channel_account_key": "a", "coverage": {}}]),
        sales_result={"rows": [{"item_id": "MLC123", "variation_id": "v1", "sold_quantity": 2}],
                      "sales_as_of": "asof", "sales_complete": True},
        listings={"a": listings},
    )
    rows = service.catalog(ExecutionContext("editor", Source.WEB), "a")["rows"]
    assert [(row["row_key"], row["sold_quantity_30d"]) for row in rows] == [
        ("l1:m1", 2), ("l2:m2", 0),
    ]


def test_product_filtered_catalog_skips_sales_and_unmatched_snapshots():
    target = _listing("target-listing", "a", _member())
    other = _listing("other-listing", "a", _member("m2", variant="v2"))
    other.product_key = "p2"
    service, repo = _service(sales=_Sales([{"channel_account_key": "a", "coverage": {}}]),
                             listings={"a": [target, other]})
    sales = service._sales

    result = service.catalog(ExecutionContext("editor", Source.WEB), "a", product_key="p1")

    assert [row["listing_key"] for row in result["rows"]] == ["target-listing"]
    assert service._snapshots.calls == [("a", "target-listing")]
    assert repo.calls == []
    assert sales.calls == 0
    assert result["sales_complete"] is False
    assert result["sales_as_of"] is None
    assert result["sales_coverage"] is None
    assert result["rows"][0]["sold_quantity_30d"] is None


def test_unfiltered_catalog_preserves_full_account_snapshot_and_sales_behavior():
    target = _listing("target-listing", "a", _member())
    other = _listing("other-listing", "a", _member("m2", variant="v2"))
    other.product_key = "p2"
    service, repo = _service(sales=_Sales([{"channel_account_key": "a", "coverage": {}}]),
                             listings={"a": [target, other]})

    result = service.catalog(ExecutionContext("editor", Source.WEB), "a")

    assert {row["listing_key"] for row in result["rows"]} == {"target-listing", "other-listing"}
    assert service._snapshots.calls == [("a", "target-listing"), ("a", "other-listing")]
    assert len(repo.calls) == 1


def test_sqlite_sales_aggregation_dedupes_orders_variations_and_excludes_cancelled(tmp_path: Path):
    database = SQLiteDatabase(str(tmp_path / "sales.db"))
    conn = database.connect()
    try:
        conn.executescript("""
            CREATE TABLE sales_orders(account_key TEXT, order_id TEXT, status TEXT, date_created TEXT,
                                      item_rows_json TEXT, PRIMARY KEY(account_key,order_id));
            CREATE TABLE sales_sync_state(account_key TEXT, status TEXT, coverage_start TEXT,
                                          coverage_end TEXT, last_success_at TEXT);
        """)
        rows = [
            ("a", "o1", "paid", "2026-10-01T12:00:00Z", [{"item_id": "MLC1", "variation_id": "v1", "quantity": 2}]),
            ("a", "o2", "paid", "2026-10-02T12:00:00Z", [{"item_id": "MLC1", "variation_id": "v1", "quantity": 3},
                                                             {"item_id": "MLC1", "variation_id": "v2", "quantity": 1}]),
            ("a", "o3", "cancelled", "2026-10-03T12:00:00Z", [{"item_id": "MLC1", "variation_id": "v1", "quantity": 99}]),
            ("b", "o4", "paid", "2026-10-03T12:00:00Z", [{"item_id": "MLC1", "variation_id": "v1", "quantity": 50}]),
        ]
        conn.executemany("INSERT INTO sales_orders VALUES(?,?,?,?,?)",
                         [(a, oid, status, created, json.dumps(items)) for a, oid, status, created, items in rows])
        conn.execute("INSERT INTO sales_sync_state VALUES(?,?,?,?,?)",
                     ("a", "complete", "2026-09-13", "2026-10-12", "2026-10-12T00:00:00Z"))
    finally:
        conn.close()

    result = SQLiteSalesRepository(database).sales_by_item_variation("a", since="2026-09-13", until="2026-10-12")
    assert result["sales_complete"] is True
    assert result["sales_as_of"] == "2026-10-12T00:00:00Z"
    assert result["rows"] == [
        {"item_id": "MLC1", "variation_id": "v1", "sold_quantity": 5},
        {"item_id": "MLC1", "variation_id": "v2", "sold_quantity": 1},
    ]


def test_catalog_includes_external_associations_without_synthetic_publications():
    service, _ = _service(listings={"a": [_listing("native", "a", _member(variant=None))]})
    calls = []
    def external(account, *, product_key=None):
        calls.append((account, product_key))
        return [{"channel_account_key": account, "product_key": "p1", "listing_key": "external:one",
                 "external_listing_id": "MLC456", "lifecycle_status": "active",
                 "evidence": {"observed_values": {"family_id": "123", "channel_status": "paused"}},
                 "members": [{"member_key": "single", "external_variant_id": None, "internal_sku": "sku1"}]}]
    service._associations = SimpleNamespace(list_for_account=external)
    rows = service.catalog(ExecutionContext("editor", Source.WEB), "a", product_key="p1")["rows"]
    assert calls == [("a", "p1")]
    assert len(rows) == 2  # same SKU does not mean same listing or same stock
    linked = next(r for r in rows if r.get("origin") == "external_association")
    assert linked["family_id"] == "123"
    assert linked["listing_status"] == "paused"
    assert linked["units_per_sale"] is None


def test_catalog_deduplicates_exact_external_identity_and_rejects_mapping_conflict():
    import pytest
    from commerce_ops.application.contracts.errors import InvalidArgumentError
    service, _ = _service(listings={"a": [_listing("native", "a", _member(variant=None))]})
    member = {"member_key": "single", "external_variant_id": None, "internal_sku": "sku1"}
    service._associations = SimpleNamespace(list_for_account=lambda *a, **kw: [{
        "channel_account_key": "a", "product_key": "p1", "listing_key": "external:one",
        "external_listing_id": "MLC123", "lifecycle_status": "active", "members": [member]}])
    assert len(service.catalog(ExecutionContext("editor", Source.WEB), "a")["rows"]) == 1
    member["internal_sku"] = "different"
    with pytest.raises(InvalidArgumentError) as error:
        service.catalog(ExecutionContext("editor", Source.WEB), "a")
    assert error.value.details["reason"] == "listing_mapping_conflict"


def test_merged_catalog_reads_only_current_account_and_effective_members():
    for channel, version_field in (("mercado_libre", "batch_binding_version_id"),
                                   ("paris", "binding_version_id")):
        old = _listing("old", "a", _member())
        old.members += (_member("sibling", sku="other"),)
        native = _listing("new", "a", _member("native"), external="new-id")
        native.product_key = "merged"
        service, _ = _service(listings={"a": [old, native]})
        query = service._query
        query.accounts_by_key["a"].channel.value = channel
        query.effective_listing_bindings = lambda ctx, product: [
            dict(channel_account_key=account, origin_product_key=origin, target_product_key="merged",
                 listing_key="old", member_key="m1", binding_version_id="v1", target_internal_sku="merged-sku")
            for account, origin in (("a", "p1"), ("b", "foreign"))
        ] if product == "merged" else []
        calls = []

        def scoped(ctx, account, product):
            calls.append((account, product))
            return [row for row in query.listings[account] if row.product_key == product]

        query.list_listings_for_account_product = scoped
        service._packaging = SimpleNamespace(get_confirmed_member_packaging=lambda account, listing, member:
            dict(product_key="merged", internal_sku="merged-sku", units_per_sale=1,
                 **{version_field: "v1"}) if member == "m1" else None)
        ctx = ExecutionContext("editor", Source.WEB)
        rows = service.catalog(ctx, "a", product_key="merged")["rows"]
        assert sorted(row["internal_sku"] for row in rows) == ["merged-sku", "sku1"]
        assert sorted(calls) == [("a", "merged"), ("a", "p1")]
        assert [row["member_key"] for row in service.catalog(ctx, "a", product_key="p1")["rows"]] == ["sibling"]
