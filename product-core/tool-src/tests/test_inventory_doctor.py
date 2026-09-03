from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from core.inventory.doctor import (
    InventoryDoctor,
    InventoryDoctorIssue,
    InventoryDoctorReport,
)
from core.inventory.models import Direction, InventoryError, Reason
from core.inventory.service import InventoryService
from runtime.inventory_repository import InventoryRepository
from runtime.product_store import CatalogRepository


BALANCE_COLUMNS = (
    "product_key",
    "style_key",
    "variant_key",
    "on_hand",
    "status",
    "archived_at",
    "revision",
    "updated_at",
)
MOVEMENT_COLUMNS = (
    "movement_id",
    "product_key",
    "style_key",
    "variant_key",
    "delta",
    "direction",
    "quantity_before",
    "quantity_after",
    "reason",
    "note",
    "actor",
    "idempotency_key",
    "occurred_at",
    "revision_after",
)
FIXED_TIME = "2026-08-31T01:02:03.000004Z"


def _clock() -> datetime:
    return datetime(2026, 8, 31, 1, 2, 3, 4, tzinfo=timezone.utc)


def _product(
    product_key: str = "p1",
    *,
    styles: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    if styles is None:
        styles = [
            {
                "style_key": "style-a",
                "colors": [
                    {
                        "color_key": "red",
                        "sizes": [
                            {
                                "size_key": "m",
                                "variant_key": "red-m",
                                "axes": {"size": "m"},
                            }
                        ],
                    }
                ],
            }
        ]
    return {
        "product_key": product_key,
        "catalog_model": {
            "schema_version": "2",
            "product_key": product_key,
            "styles": styles,
        },
    }


def _malformed_product() -> dict[str, object]:
    product = _product()
    catalog_model = dict(product["catalog_model"])
    catalog_model["schema_version"] = "1"
    product["catalog_model"] = catalog_model
    return product


def _write_product(products_root: Path, product: dict[str, object]) -> Path:
    product_key = str(product["product_key"])
    product_dir = products_root / product_key
    product_dir.mkdir(parents=True, exist_ok=True)
    product_path = product_dir / "product.json"
    product_path.write_text(
        json.dumps(product, sort_keys=True) + "\n", encoding="utf-8"
    )
    return product_path


def _repositories(
    tmp_path: Path,
    product: dict[str, object] | None = None,
) -> tuple[CatalogRepository, InventoryRepository, Path]:
    products_root = tmp_path / "products"
    product_path = _write_product(products_root, _product() if product is None else product)
    inventory = InventoryRepository(
        db_path=tmp_path / "workspace" / "state" / "inventory" / "inventory.sqlite3"
    )
    return CatalogRepository(products_root), inventory, product_path


def _service(
    tmp_path: Path,
    product: dict[str, object] | None = None,
) -> tuple[InventoryService, CatalogRepository, InventoryRepository, Path]:
    catalog, inventory, product_path = _repositories(tmp_path, product)
    ids = iter(("movement-1", "movement-2", "movement-3", "movement-4"))
    service = InventoryService(
        catalog,
        inventory,
        clock=_clock,
        movement_id_factory=lambda: next(ids),
    )
    return service, catalog, inventory, product_path


def _reconciled(
    tmp_path: Path,
    product: dict[str, object] | None = None,
) -> tuple[InventoryService, CatalogRepository, InventoryRepository, Path]:
    service, catalog, inventory, product_path = _service(tmp_path, product)
    reconcile_report = service.reconcile("p1", apply=True)
    assert reconcile_report.blocking is False
    return service, catalog, inventory, product_path


def _doctor(
    catalog: CatalogRepository,
    inventory: InventoryRepository,
    clock: object = _clock,
) -> InventoryDoctorReport:
    return InventoryDoctor(catalog, inventory, clock).check("p1")  # type: ignore[arg-type]


def _codes(report: InventoryDoctorReport) -> list[str]:
    return [issue.code for issue in report.issues]


def _issue(report: InventoryDoctorReport, code: str) -> InventoryDoctorIssue:
    matches = [issue for issue in report.issues if issue.code == code]
    assert len(matches) == 1, (code, _codes(report))
    return matches[0]


def _assert_blocking(
    report: InventoryDoctorReport,
    code: str,
    identity: tuple[str | None, str | None, str | None] | None = None,
) -> InventoryDoctorIssue:
    issue = _issue(report, code)
    assert issue.severity == "blocking"
    assert issue.repair_action
    if identity is not None:
        assert issue.identity == identity
    return issue


def _assert_warning(
    report: InventoryDoctorReport,
    code: str,
    identity: tuple[str | None, str | None, str | None] | None = None,
) -> InventoryDoctorIssue:
    issue = _issue(report, code)
    assert issue.severity == "warning"
    assert issue.repair_action
    if identity is not None:
        assert issue.identity == identity
    return issue


def _raw_balance(**overrides: object) -> tuple[object, ...]:
    values: dict[str, object] = {
        "product_key": "p1",
        "style_key": "style-a",
        "variant_key": "red-m",
        "on_hand": 0,
        "status": "active",
        "archived_at": None,
        "revision": 1,
        "updated_at": FIXED_TIME,
    }
    values.update(overrides)
    return tuple(values[column] for column in BALANCE_COLUMNS)


def _raw_movement(**overrides: object) -> tuple[object, ...]:
    values: dict[str, object] = {
        "movement_id": "movement-1",
        "product_key": "p1",
        "style_key": "style-a",
        "variant_key": "red-m",
        "delta": 1,
        "direction": "increase",
        "quantity_before": 0,
        "quantity_after": 1,
        "reason": Reason.PURCHASE_RECEIPT.value,
        "note": None,
        "actor": "tester",
        "idempotency_key": "idem-1",
        "occurred_at": FIXED_TIME,
        "revision_after": 2,
    }
    values.update(overrides)
    return tuple(values[column] for column in MOVEMENT_COLUMNS)


def _constraint_free_database(
    inventory: InventoryRepository,
    *,
    balances: list[tuple[object, ...]] | None = None,
    movements: list[tuple[object, ...]] | None = None,
    user_version: int = 1,
    tables: tuple[str, ...] = ("balances", "movements"),
    balance_columns: tuple[str, ...] = BALANCE_COLUMNS,
    movement_columns: tuple[str, ...] = MOVEMENT_COLUMNS,
) -> None:
    inventory.db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(inventory.db_path) as connection:
        if "balances" in tables:
            columns = ", ".join(f'"{column}"' for column in balance_columns)
            connection.execute(f"CREATE TABLE inventory_balances ({columns})")
            if balances:
                placeholders = ", ".join("?" for _ in balance_columns)
                connection.executemany(
                    f"INSERT INTO inventory_balances VALUES ({placeholders})", balances
                )
        if "movements" in tables:
            columns = ", ".join(f'"{column}"' for column in movement_columns)
            connection.execute(f"CREATE TABLE inventory_movements ({columns})")
            if movements:
                placeholders = ", ".join("?" for _ in movement_columns)
                connection.executemany(
                    f"INSERT INTO inventory_movements VALUES ({placeholders})", movements
                )
        connection.execute(f"PRAGMA user_version = {user_version}")


def _raw_doctor(
    tmp_path: Path,
    *,
    product: dict[str, object] | None = None,
    balances: list[tuple[object, ...]] | None = None,
    movements: list[tuple[object, ...]] | None = None,
    **database_options: object,
) -> InventoryDoctorReport:
    catalog, inventory, _ = _repositories(tmp_path, product)
    _constraint_free_database(
        inventory,
        balances=balances,
        movements=movements,
        **database_options,
    )
    return _doctor(catalog, inventory)


def _adjust(
    service: InventoryService,
    *,
    delta: int,
    expected_revision: int,
    direction: Direction = Direction.INCREASE,
    reason: Reason = Reason.PURCHASE_RECEIPT,
    idempotency_key: str,
) -> None:
    service.adjust(
        "p1",
        "style-a",
        "red-m",
        delta,
        direction,
        reason,
        note=None,
        actor="tester",
        idempotency_key=idempotency_key,
        expected_revision=expected_revision,
    )


def _database_snapshot(inventory: InventoryRepository) -> tuple[str, int, int]:
    with sqlite3.connect(inventory.db_path) as connection:
        dump = "\n".join(connection.iterdump())
        balance_count = connection.execute(
            "SELECT count(*) FROM inventory_balances"
        ).fetchone()[0]
        movement_count = connection.execute(
            "SELECT count(*) FROM inventory_movements"
        ).fetchone()[0]
    return hashlib.sha256(dump.encode()).hexdigest(), balance_count, movement_count


def test_missing_database_has_no_storage_side_effects(tmp_path: Path) -> None:
    catalog, inventory, product_path = _repositories(tmp_path)

    report = _doctor(catalog, inventory)

    assert catalog.read("p1")["product_key"] == "p1"
    assert report.schema_status == "missing"
    assert report.schema_version is None
    assert report.initialized is False
    assert report.checked_at == FIXED_TIME
    assert _codes(report) == ["inventory_not_initialized"]
    _assert_blocking(report, "inventory_not_initialized", ("p1", None, None))
    assert product_path.is_file()
    assert not inventory.db_path.parent.exists()
    assert not inventory.db_path.exists()
    assert not Path(f"{inventory.db_path}-wal").exists()
    assert not Path(f"{inventory.db_path}-shm").exists()
    assert not inventory.lock_path.exists()


def test_reconcile_creates_healthy_canonical_zero_balances(tmp_path: Path) -> None:
    _, catalog, inventory, _ = _reconciled(tmp_path)

    report = _doctor(catalog, inventory)

    assert report.initialized is True
    assert report.schema_status == "valid"
    assert report.schema_version == 1
    assert report.issues == ()
    assert report.has_blocking_issues is False
    assert "库存诊断：正常" in report.to_text()


def test_two_valid_adjustments_at_same_time_are_healthy(tmp_path: Path) -> None:
    service, catalog, inventory, _ = _reconciled(tmp_path)
    _adjust(service, delta=1, expected_revision=1, idempotency_key="idem-1")
    _adjust(service, delta=1, expected_revision=2, idempotency_key="idem-2")

    report = _doctor(catalog, inventory)

    assert _codes(report) == []
    with sqlite3.connect(inventory.db_path) as connection:
        rows = connection.execute(
            "SELECT occurred_at, revision_after FROM inventory_movements "
            "ORDER BY revision_after"
        ).fetchall()
    assert rows == [(FIXED_TIME, 2), (FIXED_TIME, 3)]


def test_archive_restore_revision_gap_is_not_a_history_error(tmp_path: Path) -> None:
    service, catalog, inventory, product_path = _reconciled(tmp_path)
    _adjust(service, delta=2, expected_revision=1, idempotency_key="idem-1")
    _adjust(
        service,
        delta=2,
        expected_revision=2,
        direction=Direction.DECREASE,
        idempotency_key="idem-2",
    )

    _write_product(
        product_path.parents[1],
        _product(styles=[]),
    )
    archived = service.reconcile("p1", apply=True)
    assert archived.blocking is False
    archived_report = _doctor(catalog, inventory)
    assert _codes(archived_report) == []

    _write_product(product_path.parents[1], _product())
    restored = service.reconcile("p1", apply=True)
    assert restored.blocking is False
    restored_report = _doctor(catalog, inventory)
    assert _codes(restored_report) == []
    assert "balance_revision_behind_history" not in _codes(restored_report)


def test_lifecycle_comparisons_are_warnings(tmp_path: Path) -> None:
    missing_root = tmp_path / "missing"
    missing_root.mkdir()
    _, missing_inventory, _ = _repositories(missing_root)
    missing_inventory.initialize()
    missing_catalog = CatalogRepository(missing_root / "products")
    missing_report = _doctor(missing_catalog, missing_inventory)
    assert _codes(missing_report) == ["missing_balance"]
    _assert_warning(missing_report, "missing_balance", ("p1", "style-a", "red-m"))

    service, catalog, inventory, product_path = _reconciled(tmp_path / "archived")
    _write_product(product_path.parents[1], _product(styles=[]))
    service.reconcile("p1", apply=True)
    _write_product(product_path.parents[1], _product())
    archived_report = _doctor(catalog, inventory)
    assert _codes(archived_report) == ["canonical_balance_archived"]
    _assert_warning(
        archived_report,
        "canonical_balance_archived",
        ("p1", "style-a", "red-m"),
    )

    orphan_report = _raw_doctor(
        tmp_path / "orphan",
        product=_product(styles=[]),
        balances=[_raw_balance()],
    )
    assert _codes(orphan_report) == ["orphan_active_balance"]
    _assert_warning(orphan_report, "orphan_active_balance", ("p1", "style-a", "red-m"))


def test_archived_noncanonical_balance_and_history_are_retained(tmp_path: Path) -> None:
    service, catalog, inventory, product_path = _reconciled(tmp_path)
    _adjust(service, delta=1, expected_revision=1, idempotency_key="idem-1")
    _adjust(
        service,
        delta=1,
        expected_revision=2,
        direction=Direction.DECREASE,
        idempotency_key="idem-2",
    )
    _write_product(product_path.parents[1], _product(styles=[]))
    service.reconcile("p1", apply=True)

    report = _doctor(catalog, inventory)

    assert "orphan_active_balance" not in _codes(report)
    assert "orphan_movement_balance" not in _codes(report)
    assert _codes(report) == []
    with sqlite3.connect(inventory.db_path) as connection:
        assert connection.execute(
            "SELECT count(*) FROM inventory_movements WHERE product_key = 'p1'"
        ).fetchone()[0] == 2


@pytest.mark.parametrize(
    ("label", "product", "expected_code"),
    [
        ("missing", None, "catalog_unavailable"),
        ("malformed", _malformed_product(), "catalog_malformed"),
        ("mismatch", _product("p2"), "catalog_product_key_mismatch"),
    ],
)
def test_catalog_failures_are_stable_and_skip_canonical_comparisons(
    tmp_path: Path,
    label: str,
    product: dict[str, object] | None,
    expected_code: str,
) -> None:
    case_root = tmp_path / label
    catalog, inventory, product_path = _repositories(case_root)
    if product is None:
        product_path.unlink()
    else:
        product_path.write_text(
            json.dumps(product, sort_keys=True) + "\n", encoding="utf-8"
        )
    _constraint_free_database(inventory, balances=[_raw_balance(on_hand=-1)])

    report = _doctor(catalog, inventory)

    assert _codes(report) == [expected_code, "invalid_on_hand"]
    _assert_blocking(report, expected_code)
    _assert_blocking(report, "invalid_on_hand", ("p1", "style-a", "red-m"))
    assert not {
        "missing_balance",
        "canonical_balance_archived",
        "orphan_active_balance",
        "derived_total_mismatch",
    }.intersection(_codes(report))


def test_catalog_unavailable_still_inspects_raw_corruption(tmp_path: Path) -> None:
    catalog, inventory, product_path = _repositories(tmp_path)
    product_path.unlink()
    _constraint_free_database(inventory, balances=[_raw_balance(on_hand=-1)])

    report = _doctor(catalog, inventory)

    assert _codes(report) == ["catalog_unavailable", "invalid_on_hand"]
    _assert_blocking(report, "invalid_on_hand")


def test_product_scope_excludes_other_product_balance_and_movement_facts(
    tmp_path: Path,
) -> None:
    p1_movement = _raw_movement()
    p1_balance = _raw_balance(on_hand=1, revision=2)
    p2_balance = _raw_balance(product_key="p2", on_hand=-1)
    p2_movement = _raw_movement(
        movement_id="p2-movement",
        product_key="p2",
        delta=0,
        quantity_after=0,
        idempotency_key="p2-idem",
    )
    report = _raw_doctor(
        tmp_path,
        balances=[p1_balance, p2_balance],
        movements=[p1_movement, p2_movement],
    )

    assert _codes(report) == []
    assert "p2" not in report.to_json()


@pytest.mark.parametrize(
    ("label", "database_options", "schema_status", "expected_code"),
    [
        (
            "zero",
            {"user_version": 0, "tables": ()},
            "uninitialized",
            "inventory_not_initialized",
        ),
        (
            "future",
            {"user_version": 2},
            "unsupported",
            "schema_version_unsupported",
        ),
        (
            "missing-table",
            {"tables": ("balances",)},
            "invalid",
            "schema_missing_table",
        ),
        (
            "wrong-columns",
            {"balance_columns": ("wrong",)},
            "invalid",
            "schema_columns_mismatch",
        ),
    ],
)
def test_schema_states_have_stable_status_and_code(
    tmp_path: Path,
    label: str,
    database_options: dict[str, object],
    schema_status: str,
    expected_code: str,
) -> None:
    report = _raw_doctor(tmp_path / label, **database_options)

    assert report.schema_status == schema_status
    assert expected_code in _codes(report)
    _assert_blocking(report, expected_code)
    assert report.initialized is (schema_status == "valid")


def test_unreadable_and_non_file_database_have_stable_status(tmp_path: Path) -> None:
    unreadable_root = tmp_path / "bytes"
    catalog, inventory, _ = _repositories(unreadable_root)
    inventory.db_path.parent.mkdir(parents=True)
    inventory.db_path.write_bytes(b"not sqlite")
    unreadable_report = _doctor(catalog, inventory)
    assert unreadable_report.schema_status == "unreadable"
    assert _codes(unreadable_report) == ["schema_unreadable"]

    directory_root = tmp_path / "directory"
    directory_catalog, directory_inventory, _ = _repositories(directory_root)
    directory_inventory.db_path.parent.mkdir(parents=True, exist_ok=True)
    directory_inventory.db_path.mkdir()
    directory_report = _doctor(directory_catalog, directory_inventory)
    assert directory_report.schema_status == "unreadable"
    assert _codes(directory_report) == ["schema_unreadable"]


def test_raw_read_connection_is_query_only_and_doctor_does_not_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, catalog, inventory, _ = _reconciled(tmp_path)
    observed: list[int] = []
    original = inventory.raw_read_connection

    @contextmanager
    def observed_connection():
        with original() as connection:
            assert connection is not None
            observed.append(connection.execute("PRAGMA query_only").fetchone()[0])
            yield connection

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Doctor attempted an inventory write")

    monkeypatch.setattr(inventory, "raw_read_connection", observed_connection)
    monkeypatch.setattr(inventory, "initialize", forbidden)
    monkeypatch.setattr(inventory, "write_transaction", forbidden)

    report = _doctor(catalog, inventory)

    assert observed == [1]
    assert _codes(report) == []


@pytest.mark.parametrize(
    ("code", "overrides"),
    [
        ("invalid_balance_identity", {"variant_key": None}),
        ("invalid_on_hand", {"on_hand": -1}),
        ("invalid_balance_status", {"status": "broken"}),
        (
            "invalid_archived_at",
            {"status": "active", "archived_at": FIXED_TIME},
        ),
        ("invalid_balance_revision", {"revision": 0}),
        ("invalid_balance_updated_at", {"updated_at": "not-a-time"}),
    ],
)
def test_balance_corruption_has_one_primary_diagnostic(
    tmp_path: Path,
    code: str,
    overrides: dict[str, object],
) -> None:
    report = _raw_doctor(
        tmp_path,
        product=_malformed_product(),
        balances=[_raw_balance(**overrides)],
    )

    assert _codes(report) == ["catalog_malformed", code]
    _assert_blocking(report, code, ("p1", "style-a", None) if code == "invalid_balance_identity" else ("p1", "style-a", "red-m"))


def test_duplicate_balance_identity_is_blocking_with_stable_details(
    tmp_path: Path,
) -> None:
    report = _raw_doctor(
        tmp_path,
        product=_malformed_product(),
        balances=[_raw_balance(), _raw_balance()],
    )

    assert _codes(report) == ["catalog_malformed", "duplicate_balance_identity"]
    issue = _assert_blocking(report, "duplicate_balance_identity")
    assert issue.identity == ("p1", "style-a", "red-m")
    assert issue.details["count"] == 2


@pytest.mark.parametrize(
    ("code", "overrides"),
    [
        ("invalid_movement_identity", {"movement_id": None}),
        ("invalid_movement_delta", {"delta": 0}),
        ("invalid_movement_direction", {"direction": "sideways"}),
        ("invalid_movement_reason", {"reason": "unknown_reason"}),
        ("invalid_movement_actor", {"actor": ""}),
        ("invalid_movement_note", {"note": 123}),
        ("invalid_movement_quantity", {"quantity_before": -1}),
        ("movement_formula_mismatch", {"quantity_after": 2}),
        ("invalid_movement_revision", {"revision_after": 0}),
        ("invalid_movement_occurred_at", {"occurred_at": "not-a-time"}),
    ],
)
def test_movement_corruption_has_one_primary_diagnostic(
    tmp_path: Path,
    code: str,
    overrides: dict[str, object],
) -> None:
    balance = _raw_balance(on_hand=1, revision=2)
    report = _raw_doctor(
        tmp_path,
        product=_malformed_product(),
        balances=[balance],
        movements=[_raw_movement(**overrides)],
    )

    assert _codes(report) == ["catalog_malformed", code]
    _assert_blocking(report, code)


def test_duplicate_idempotency_key_reports_full_variant_identity(tmp_path: Path) -> None:
    movements = [
        _raw_movement(movement_id="movement-1", idempotency_key="same"),
        _raw_movement(
            movement_id="movement-2",
            idempotency_key="same",
            quantity_before=1,
            quantity_after=2,
            revision_after=3,
        ),
    ]
    report = _raw_doctor(
        tmp_path,
        product=_malformed_product(),
        balances=[_raw_balance(on_hand=2, revision=3)],
        movements=movements,
    )

    assert _codes(report) == ["catalog_malformed", "duplicate_idempotency_key"]
    _assert_blocking(report, "duplicate_idempotency_key", ("p1", "style-a", "red-m"))
    assert _issue(report, "duplicate_idempotency_key").details["idempotency_key"] == "same"


def test_orphan_movement_balance_is_blocking(tmp_path: Path) -> None:
    report = _raw_doctor(
        tmp_path,
        product=_malformed_product(),
        movements=[_raw_movement()],
    )

    assert _codes(report) == ["catalog_malformed", "orphan_movement_balance"]
    _assert_blocking(report, "orphan_movement_balance", ("p1", "style-a", "red-m"))


def test_duplicate_revision_skips_revision_dependent_comparisons(tmp_path: Path) -> None:
    movements = [
        _raw_movement(movement_id="movement-1", idempotency_key="idem-1"),
        _raw_movement(
            movement_id="movement-2",
            idempotency_key="idem-2",
            quantity_before=1,
            quantity_after=2,
        ),
    ]
    report = _raw_doctor(
        tmp_path,
        balances=[_raw_balance(on_hand=2, revision=1)],
        movements=movements,
    )

    assert _codes(report) == ["duplicate_movement_revision"]
    _assert_blocking(report, "duplicate_movement_revision")
    assert not {
        "balance_revision_behind_history",
        "movement_quantity_chain_break",
        "latest_movement_quantity_mismatch",
        "derived_total_mismatch",
    }.intersection(_codes(report))


def test_invalid_revision_skips_revision_dependent_comparisons(tmp_path: Path) -> None:
    report = _raw_doctor(
        tmp_path,
        balances=[_raw_balance(on_hand=1, revision=1)],
        movements=[_raw_movement(revision_after=0)],
    )

    assert _codes(report) == ["invalid_movement_revision"]
    _assert_blocking(report, "invalid_movement_revision")
    assert not {
        "balance_revision_behind_history",
        "movement_quantity_chain_break",
        "latest_movement_quantity_mismatch",
        "derived_total_mismatch",
    }.intersection(_codes(report))


def test_invalid_formula_skips_chain_latest_and_derived(tmp_path: Path) -> None:
    report = _raw_doctor(
        tmp_path,
        balances=[_raw_balance(on_hand=2, revision=2)],
        movements=[_raw_movement(quantity_after=2)],
    )

    assert _codes(report) == ["movement_formula_mismatch"]
    _assert_blocking(report, "movement_formula_mismatch")
    assert not {
        "movement_quantity_chain_break",
        "latest_movement_quantity_mismatch",
        "derived_total_mismatch",
    }.intersection(_codes(report))


def test_chain_break_skips_latest_quantity_and_derived(tmp_path: Path) -> None:
    movements = [
        _raw_movement(
            movement_id="movement-1",
            idempotency_key="idem-1",
            quantity_before=0,
            quantity_after=1,
            revision_after=2,
        ),
        _raw_movement(
            movement_id="movement-2",
            idempotency_key="idem-2",
            quantity_before=5,
            quantity_after=6,
            revision_after=3,
        ),
    ]
    report = _raw_doctor(
        tmp_path,
        balances=[_raw_balance(on_hand=6, revision=3)],
        movements=movements,
    )

    assert _codes(report) == ["movement_quantity_chain_break"]
    _assert_blocking(report, "movement_quantity_chain_break")
    assert "latest_movement_quantity_mismatch" not in _codes(report)
    assert "derived_total_mismatch" not in _codes(report)


def test_revision_time_reversal_is_reported_without_random_tie_breaking(
    tmp_path: Path,
) -> None:
    equal_time = _raw_doctor(
        tmp_path / "equal",
        balances=[_raw_balance(on_hand=2, revision=3)],
        movements=[
            _raw_movement(
                movement_id="movement-1",
                idempotency_key="idem-1",
                revision_after=2,
            ),
            _raw_movement(
                movement_id="movement-2",
                idempotency_key="idem-2",
                quantity_before=1,
                quantity_after=2,
                revision_after=3,
            ),
        ],
    )
    assert _codes(equal_time) == []

    reversed_time = _raw_doctor(
        tmp_path / "reversed",
        balances=[_raw_balance(on_hand=2, revision=3)],
        movements=[
            _raw_movement(
                movement_id="movement-1",
                idempotency_key="idem-1",
                occurred_at="2026-08-31T01:02:04Z",
                revision_after=2,
            ),
            _raw_movement(
                movement_id="movement-2",
                idempotency_key="idem-2",
                quantity_before=1,
                quantity_after=2,
                occurred_at="2026-08-31T01:02:03Z",
                revision_after=3,
            ),
        ],
    )
    assert _codes(reversed_time) == ["movement_revision_non_increasing"]
    assert "latest_movement_quantity_mismatch" not in _codes(reversed_time)
    assert "derived_total_mismatch" not in _codes(reversed_time)


def test_revision_gaps_are_legal_when_facts_form_a_valid_chain(tmp_path: Path) -> None:
    report = _raw_doctor(
        tmp_path,
        balances=[_raw_balance(on_hand=2, revision=7)],
        movements=[
            _raw_movement(
                movement_id="movement-1",
                idempotency_key="idem-1",
                occurred_at="2026-08-31T01:02:03Z",
                revision_after=2,
            ),
            _raw_movement(
                movement_id="movement-2",
                idempotency_key="idem-2",
                quantity_before=1,
                quantity_after=2,
                occurred_at="2026-08-31T01:02:04Z",
                revision_after=5,
            ),
        ],
    )

    assert _codes(report) == []


def test_balance_revision_behind_history_is_independent_of_quantity_truth(
    tmp_path: Path,
) -> None:
    report = _raw_doctor(
        tmp_path,
        balances=[_raw_balance(on_hand=1, revision=1)],
        movements=[_raw_movement()],
    )

    assert _codes(report) == ["balance_revision_behind_history"]
    _assert_blocking(report, "balance_revision_behind_history")


def test_latest_movement_quantity_mismatch_is_reported_when_other_facts_are_valid(
    tmp_path: Path,
) -> None:
    report = _raw_doctor(
        tmp_path,
        product=_malformed_product(),
        balances=[_raw_balance(on_hand=2, revision=2)],
        movements=[_raw_movement(quantity_after=1)],
    )

    assert _codes(report) == ["catalog_malformed", "latest_movement_quantity_mismatch"]
    _assert_blocking(report, "latest_movement_quantity_mismatch")


def test_derived_total_mismatch_uses_active_canonical_balances(tmp_path: Path) -> None:
    styles = [
        {
            "style_key": "style-a",
            "colors": [
                {
                    "color_key": "red",
                    "sizes": [
                        {
                            "size_key": "m",
                            "variant_key": "red-m",
                            "axes": {"size": "m"},
                        },
                        {
                            "size_key": "l",
                            "variant_key": "red-l",
                            "axes": {"size": "l"},
                        },
                    ],
                }
            ],
        }
    ]
    report = _raw_doctor(
        tmp_path,
        product=_product(styles=styles),
        balances=[
            _raw_balance(on_hand=2, revision=2),
            _raw_balance(
                variant_key="red-l",
                on_hand=3,
                revision=1,
            ),
        ],
        movements=[_raw_movement(delta=2, quantity_after=2)],
    )

    assert _codes(report) == ["derived_total_mismatch"]
    issue = _issue(report, "derived_total_mismatch")
    assert issue.identity == ("p1", None, None)
    assert issue.details["derived_total"] == 2
    assert issue.details["active_balance_total"] == 5


def test_existing_database_and_product_are_byte_stable_after_check(tmp_path: Path) -> None:
    _, catalog, inventory, product_path = _reconciled(tmp_path)
    before_db = _database_snapshot(inventory)
    before_product = product_path.read_bytes()
    before_hash = hashlib.sha256(before_product).hexdigest()
    before_mtime = product_path.stat().st_mtime_ns

    report = _doctor(catalog, inventory)
    assert _codes(report) == []
    del report

    after_db = _database_snapshot(inventory)
    assert after_db == before_db
    assert product_path.read_bytes() == before_product
    assert hashlib.sha256(product_path.read_bytes()).hexdigest() == before_hash
    assert product_path.stat().st_mtime_ns == before_mtime


@pytest.mark.parametrize(
    "clock",
    [
        lambda: datetime(2026, 8, 31, 1, 2, 3),
        lambda: "not-a-time",
        lambda: None,
    ],
)
def test_clock_must_be_aware_and_valid(tmp_path: Path, clock: object) -> None:
    catalog, inventory, _ = _repositories(tmp_path)

    with pytest.raises(InventoryError) as raised:
        _doctor(catalog, inventory, clock)

    assert raised.value.code == "internal_error"


def test_report_and_issue_are_frozen_with_deeply_immutable_details() -> None:
    issue = InventoryDoctorIssue(
        code="example",
        severity="blocking",
        message="example",
        details={"nested": {"values": ["a", 1]}},
        repair_action="repair",
    )
    report = InventoryDoctorReport(
        product_key="p1",
        initialized=False,
        checked_at=FIXED_TIME,
        schema_status="invalid",
        schema_version=1,
        issues=(issue,),
    )

    with pytest.raises(FrozenInstanceError):
        report.product_key = "p2"  # type: ignore[misc]
    with pytest.raises(TypeError):
        issue.details["new"] = "value"  # type: ignore[index]
    with pytest.raises(TypeError):
        issue.details["nested"]["new"] = "value"  # type: ignore[index]
    with pytest.raises(AttributeError):
        issue.details["nested"]["values"].append("b")  # type: ignore[union-attr]


def test_report_sorting_and_serialization_are_stable() -> None:
    warning = InventoryDoctorIssue(
        code="z_warning",
        severity="warning",
        message="warning",
        details={"n": 1},
        repair_action="repair",
    )
    blocking = InventoryDoctorIssue(
        code="a_blocking",
        severity="blocking",
        message="blocking",
        details={"n": 2},
        repair_action="repair",
    )
    report = InventoryDoctorReport(
        product_key="p1",
        initialized=False,
        checked_at=FIXED_TIME,
        schema_status="invalid",
        schema_version=1,
        issues=(warning, blocking),
    )

    assert [issue.code for issue in report.issues] == ["a_blocking", "z_warning"]
    first_json = report.to_json()
    assert report.to_json() == first_json
    assert json.loads(first_json) == report.to_dict()
    assert report.to_text().splitlines()[1].startswith("[blocking] a_blocking")


def test_details_redact_paths_and_nul_in_json_and_text() -> None:
    unix_secret = "/private/tmp/secret/inventory.sqlite3"
    windows_secret = r"C:\secret\inventory.sqlite3"
    issue = InventoryDoctorIssue(
        code="redaction",
        severity="blocking",
        message="safe",
        details={
            "idempotency_key": unix_secret,
            "movement_ids": {windows_secret},
            "values": [unix_secret, "safe\x00value"],
            "exception": RuntimeError(windows_secret),
        },
        repair_action="repair",
    )
    report = InventoryDoctorReport(
        product_key="p1",
        initialized=False,
        checked_at=FIXED_TIME,
        schema_status="invalid",
        schema_version=1,
        issues=(issue,),
    )

    serialized = report.to_json()
    text = report.to_text()
    assert unix_secret not in serialized
    assert windows_secret not in serialized
    assert "\x00" not in serialized
    assert unix_secret not in text
    assert windows_secret not in text
    assert "\x00" not in text
    assert "<不显示>" in serialized
    assert "<不显示>" in report.to_dict()["issues"][0]["details"]["values"]


def test_primary_corruptions_do_not_create_unexpected_cascades(tmp_path: Path) -> None:
    cases = [
        (
            "formula",
            [_raw_movement(quantity_after=2)],
            {"movement_formula_mismatch"},
        ),
        (
            "revision",
            [_raw_movement(revision_after=0)],
            {"invalid_movement_revision"},
        ),
        (
            "chain",
            [
                _raw_movement(),
                _raw_movement(
                    movement_id="movement-2",
                    idempotency_key="idem-2",
                    quantity_before=7,
                    quantity_after=8,
                    revision_after=3,
                ),
            ],
            {"movement_quantity_chain_break"},
        ),
    ]
    dependent_codes = {
        "movement_quantity_chain_break",
        "latest_movement_quantity_mismatch",
        "derived_total_mismatch",
        "balance_revision_behind_history",
    }
    for label, movements, expected in cases:
        report = _raw_doctor(
            tmp_path / label,
            balances=[_raw_balance(on_hand=1, revision=3)],
            movements=movements,
        )
        assert set(_codes(report)) == expected
        assert not dependent_codes.difference(expected).intersection(_codes(report))
