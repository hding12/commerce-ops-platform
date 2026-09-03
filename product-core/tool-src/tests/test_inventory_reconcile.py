from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from core.inventory.models import (
    Direction,
    InventoryBalance,
    InventoryError,
    InventoryMovement,
    Reason,
)
from core.inventory.service import InventoryService
from runtime.inventory_repository import InventoryRepository
from runtime.product_store import CatalogRepository


def _size(size_key: str, variant_key: str) -> dict[str, object]:
    return {
        "size_key": size_key,
        "size_label": size_key.upper(),
        "variant_key": variant_key,
        "axes": {"size": size_key},
    }


def _product(
    style_variants: list[tuple[str, list[tuple[str, str]]]] | None = None,
) -> dict[str, object]:
    if style_variants is None:
        style_variants = [
            ("style-a", [("red-m", "red")]),
            ("style-b", [("blue-m", "blue")]),
        ]
    styles = []
    for style_key, variants in style_variants:
        styles.append(
            {
                "style_key": style_key,
                "colors": [
                    {
                        "color_key": color_key,
                        "sizes": [_size("m", variant_key)],
                    }
                    for variant_key, color_key in variants
                ],
            }
        )
    return {
        "product_key": "p1",
        "catalog_model": {
            "schema_version": "2",
            "product_key": "p1",
            "styles": styles,
        },
        "catalog_structure": {
            "schema_version": "1",
            "styles": [{"style_key": "wrong-source", "variants": []}],
        },
    }


def _write_product(products_root: Path, product: dict[str, object]) -> Path:
    path = products_root / "p1" / "product.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(product, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _balance(
    style_key: str,
    variant_key: str,
    on_hand: int = 0,
    *,
    status: str = "active",
    archived_at: str | None = None,
    revision: int = 1,
    updated_at: str = "2026-08-30T00:00:00.000000Z",
) -> InventoryBalance:
    return InventoryBalance(
        "p1",
        style_key,
        variant_key,
        on_hand,
        status,
        archived_at,
        revision,
        updated_at,
    )


def _movement(
    movement_id: str = "movement-1",
    *,
    style_key: str = "style-a",
    variant_key: str = "red-m",
    before: int = 4,
    after: int = 5,
    revision_after: int = 2,
) -> InventoryMovement:
    return InventoryMovement(
        movement_id,
        "p1",
        style_key,
        variant_key,
        1,
        Direction.INCREASE,
        Reason.PURCHASE_RECEIPT,
        before,
        after,
        None,
        "seed",
        f"idem-{movement_id}",
        "2026-08-30T00:00:00.000000Z",
        revision_after,
    )


def _make_service(
    tmp_path: Path,
    *,
    product: dict[str, object] | None = None,
    initialize: bool = True,
    balances: list[InventoryBalance] | None = None,
    movements: list[InventoryMovement] | None = None,
    clock_value: str = "2026-08-31T08:30:00+08:00",
) -> tuple[InventoryService, InventoryRepository, Path]:
    product_path = _write_product(tmp_path / "products", product or _product())
    catalog = CatalogRepository(tmp_path / "products")
    repository = InventoryRepository(
        db_path=tmp_path / "workspace" / "state" / "inventory" / "inventory.sqlite3"
    )
    if initialize:
        repository.initialize()
        if balances or movements:
            with repository.write_transaction() as connection:
                for balance in balances or []:
                    repository.insert_balance(connection, balance)
                for movement in movements or []:
                    repository.insert_movement(connection, movement)
    ids = iter(f"reconcile-movement-{index}" for index in range(1, 20))
    service = InventoryService(
        catalog,
        repository,
        clock=lambda: clock_value,
        movement_id_factory=lambda: next(ids),
    )
    return service, repository, product_path


def _action_tuples(report):
    return [
        (action.kind, action.product_key, action.style_key, action.variant_key, action.on_hand)
        for action in report.actions
    ]


def _assert_code(callable_object, code: str) -> None:
    with pytest.raises(InventoryError) as caught:
        callable_object()
    assert caught.value.code == code


def test_dry_run_creates_plan_without_creating_missing_database_storage(tmp_path: Path) -> None:
    service, repository, product_path = _make_service(tmp_path, initialize=False)
    before = product_path.read_bytes()

    report = service.reconcile("p1")

    assert _action_tuples(report) == [
        ("create", "p1", "style-a", "red-m", 0),
        ("create", "p1", "style-b", "blue-m", 0),
    ]
    assert report.blocking is False
    assert not repository.db_path.parent.exists()
    assert not repository.db_path.exists()
    assert not repository.lock_path.exists()
    assert product_path.read_bytes() == before


def test_no_canonical_variants_has_empty_dry_run_without_database_creation(tmp_path: Path) -> None:
    service, repository, _ = _make_service(
        tmp_path,
        product=_product([]),
        initialize=False,
    )

    report = service.reconcile("p1")

    assert report.actions == ()
    assert not repository.db_path.parent.exists()
    assert not repository.lock_path.exists()


def test_reconcile_classifies_create_archive_block_restore_and_history(tmp_path: Path) -> None:
    product = _product(
        [
            ("style-a", [("red-m", "red")]),
            ("style-b", [("blue-m", "blue")]),
        ]
    )
    balances = [
        _balance("style-a", "red-m", 5),
        _balance("style-old", "old-zero", 0),
        _balance("style-old", "old-nonzero", 3),
        _balance(
            "style-b",
            "blue-m",
            7,
            status="archived",
            archived_at="2026-08-29T00:00:00.000000Z",
            revision=4,
        ),
        _balance(
            "style-history",
            "gone",
            0,
            status="archived",
            archived_at="2026-08-29T00:00:00.000000Z",
            revision=6,
        ),
    ]
    service, repository, _ = _make_service(tmp_path, product=product, balances=balances)

    report = service.reconcile("p1")

    assert _action_tuples(report) == [
        ("restore", "p1", "style-b", "blue-m", 7),
        ("archive", "p1", "style-old", "old-zero", 0),
        ("block_nonzero", "p1", "style-old", "old-nonzero", 3),
    ]
    assert report.blocking is True
    assert repository.list_balances("p1", include_archived=True) == sorted(
        balances,
        key=lambda balance: (balance.style_key, balance.variant_key),
    )


def test_same_variant_key_under_different_styles_is_distinct(tmp_path: Path) -> None:
    product = _product(
        [
            ("style-a", [("shared", "red")]),
            ("style-b", [("shared", "blue")]),
        ]
    )
    service, _, _ = _make_service(
        tmp_path,
        product=product,
        balances=[_balance("style-a", "shared", 0)],
    )

    report = service.reconcile("p1")

    assert _action_tuples(report) == [("create", "p1", "style-b", "shared", 0)]


def test_dry_run_order_is_stable_and_apply_block_is_zero_write(tmp_path: Path) -> None:
    balances = [
        _balance("style-a", "red-m", 5),
        _balance("style-old", "zero", 0),
        _balance("style-old", "nonzero", 2),
    ]
    movement = _movement()
    service, repository, _ = _make_service(
        tmp_path,
        balances=balances,
        movements=[movement],
    )
    before_balances = repository.list_balances("p1", include_archived=True)
    before_movements = repository.list_movements("p1")

    first = service.reconcile("p1")
    second = service.reconcile("p1", apply=False)
    applied = service.reconcile("p1", apply=True)

    assert _action_tuples(first) == _action_tuples(second) == _action_tuples(applied)
    assert applied.blocking is True
    assert repository.list_balances("p1", include_archived=True) == before_balances
    assert repository.list_movements("p1") == before_movements


def test_apply_lifecycle_preserves_history_increments_revision_and_is_idempotent(
    tmp_path: Path,
) -> None:
    product = _product(
        [
            ("style-a", [("red-m", "red"), ("green-m", "green")]),
            ("style-b", [("blue-m", "blue")]),
        ]
    )
    archived_canonical = _balance(
        "style-b",
        "blue-m",
        7,
        status="archived",
        archived_at="2026-08-29T00:00:00.000000Z",
        revision=4,
    )
    orphan = _balance("style-old", "gone", 0, revision=3)
    history = _movement()
    service, repository, product_path = _make_service(
        tmp_path,
        product=product,
        balances=[_balance("style-a", "red-m", 5, revision=2), archived_canonical, orphan],
        movements=[history],
    )
    before_bytes = product_path.read_bytes()
    before_hash = hashlib.sha256(before_bytes).hexdigest()
    before_mtime = product_path.stat().st_mtime_ns

    report = service.reconcile("p1", apply=True)

    assert report.blocking is False
    assert _action_tuples(report) == [
        ("create", "p1", "style-a", "green-m", 0),
        ("restore", "p1", "style-b", "blue-m", 7),
        ("archive", "p1", "style-old", "gone", 0),
    ]
    assert repository.get_balance("p1", "style-a", "green-m") == _balance(
        "style-a",
        "green-m",
        0,
        revision=1,
        updated_at="2026-08-31T00:30:00.000000Z",
    )
    assert repository.get_balance("p1", "style-b", "blue-m") == _balance(
        "style-b",
        "blue-m",
        7,
        revision=5,
        updated_at="2026-08-31T00:30:00.000000Z",
    )
    archived = repository.get_balance("p1", "style-old", "gone")
    assert archived.status == "archived"
    assert archived.revision == 4
    assert archived.archived_at == "2026-08-31T00:30:00.000000Z"
    assert archived.updated_at == archived.archived_at
    assert repository.list_movements("p1") == [history]
    assert service.reconcile("p1").actions == ()
    assert product_path.read_bytes() == before_bytes
    assert hashlib.sha256(product_path.read_bytes()).hexdigest() == before_hash
    assert product_path.stat().st_mtime_ns == before_mtime


def test_archived_reappearance_is_reported_until_explicit_apply(tmp_path: Path) -> None:
    product = _product([("style-a", [("red-m", "red")])])
    archived = _balance(
        "style-a",
        "red-m",
        2,
        status="archived",
        archived_at="2026-08-29T00:00:00.000000Z",
        revision=3,
    )
    service, repository, _ = _make_service(tmp_path, product=product, balances=[archived])

    dry_run = service.reconcile("p1")
    assert _action_tuples(dry_run) == [("restore", "p1", "style-a", "red-m", 2)]
    assert repository.get_balance("p1", "style-a", "red-m") == archived

    service.reconcile("p1", apply=True)
    assert repository.get_balance("p1", "style-a", "red-m").status == "active"
    assert service.reconcile("p1").actions == ()


def test_apply_failure_rolls_back_all_lifecycle_changes(tmp_path: Path, monkeypatch) -> None:
    product = _product(
        [
            ("style-a", [("red-m", "red"), ("green-m", "green")]),
        ]
    )
    balances = [_balance("style-a", "red-m", 5), _balance("style-old", "gone", 0)]
    service, repository, _ = _make_service(tmp_path, product=product, balances=balances)
    before_balances = repository.list_balances("p1", include_archived=True)
    before_movements = repository.list_movements("p1")
    original_update = repository.update_balance_cas

    def fail_update(connection, balance, expected_revision):
        if balance.status == "archived":
            return False
        return original_update(connection, balance, expected_revision)

    monkeypatch.setattr(repository, "update_balance_cas", fail_update)
    _assert_code(lambda: service.reconcile("p1", apply=True), "concurrency_conflict")

    assert repository.list_balances("p1", include_archived=True) == before_balances
    assert repository.list_movements("p1") == before_movements


def test_apply_initializes_missing_database_only_when_explicit(tmp_path: Path) -> None:
    service, repository, _ = _make_service(tmp_path, initialize=False)

    report = service.reconcile("p1", apply=True)

    assert report.blocking is False
    assert repository.is_initialized()
    assert [balance.variant_key for balance in repository.list_balances("p1")] == [
        "red-m",
        "blue-m",
    ]


def test_reconcile_validates_product_unknown_product_malformed_catalog_and_apply_type(
    tmp_path: Path,
) -> None:
    service, _, _ = _make_service(tmp_path)
    _assert_code(lambda: service.reconcile("missing"), "unknown_product")
    _assert_code(lambda: service.reconcile("p1", apply=1), "invalid_request")

    malformed = _product()
    malformed["catalog_model"] = {"schema_version": "1", "styles": []}
    malformed_service, repository, _ = _make_service(
        tmp_path / "malformed",
        product=malformed,
    )
    _assert_code(lambda: malformed_service.reconcile("p1"), "invalid_request")
    assert repository.list_balances("p1") == []


def test_apply_uses_only_current_canonical_active_balances_for_total(tmp_path: Path) -> None:
    product = _product(
        [
            ("style-a", [("red-m", "red")]),
            ("style-b", [("blue-m", "blue")]),
        ]
    )
    service, _, _ = _make_service(
        tmp_path,
        product=product,
        balances=[
            _balance("style-a", "red-m", 4),
            _balance("style-b", "blue-m", 9, status="archived", archived_at="t"),
            _balance("style-old", "orphan", 100),
            _balance(
                "style-history",
                "archived-orphan",
                200,
                status="archived",
                archived_at="t",
            ),
        ],
    )

    assert service.get_canonical_total("p1") == 4
