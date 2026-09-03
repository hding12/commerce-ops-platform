from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from core.inventory.models import Direction, InventoryBalance, InventoryError, Reason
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


def _product() -> dict[str, object]:
    return {
        "product_key": "p1",
        "catalog_model": {
            "schema_version": "2",
            "product_key": "p1",
            "styles": [
                {
                    "style_key": "style-a",
                    "colors": [
                        {
                            "color_key": "red",
                            "sizes": [_size("m", "red-m")],
                        }
                    ],
                },
                {
                    "style_key": "style-b",
                    "colors": [
                        {
                            "color_key": "blue",
                            "sizes": [_size("m", "blue-m")],
                        }
                    ],
                },
            ],
        },
        "catalog_structure": {
            "schema_version": "1",
            "styles": [{"style_key": "not-the-source", "variants": []}],
        },
    }


def _write_product(
    products_root: Path,
    product: dict[str, object] | None = None,
    *,
    product_key: str = "p1",
) -> Path:
    path = products_root / product_key / "product.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(product if product is not None else _product(), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return path


def _new_service(
    tmp_path: Path,
    *,
    product: dict[str, object] | None = None,
    initialize: bool = True,
    seed_balance: bool = True,
    on_hand: int = 5,
    status: str = "active",
    archived_at: str | None = None,
) -> tuple[InventoryService, InventoryRepository, Path]:
    products_root = tmp_path / "products"
    product_path = _write_product(products_root, product)
    catalog_repository = CatalogRepository(products_root)
    inventory_repository = InventoryRepository(
        db_path=tmp_path / "workspace" / "state" / "inventory" / "inventory.sqlite3"
    )
    if initialize:
        inventory_repository.initialize()
        if seed_balance:
            from core.inventory.models import InventoryBalance

            with inventory_repository.write_transaction() as connection:
                inventory_repository.insert_balance(
                    connection,
                    InventoryBalance(
                        "p1",
                        "style-a",
                        "red-m",
                        on_hand,
                        status,
                        archived_at,
                        1,
                        "2026-08-31T00:00:00Z",
                    ),
                )

    movement_ids = iter(
        f"movement-{index}" for index in range(1, 50)
    )
    timestamps = iter(
        f"2026-08-31T00:00:{index:02d}Z" for index in range(1, 50)
    )
    service = InventoryService(
        catalog_repository,
        inventory_repository,
        clock=lambda: next(timestamps),
        movement_id_factory=lambda: next(movement_ids),
    )
    return service, inventory_repository, product_path


def _adjust(
    service: InventoryService,
    **overrides: object,
):
    request: dict[str, object] = {
        "product_key": "p1",
        "style_key": "style-a",
        "variant_key": "red-m",
        "delta": 2,
        "direction": Direction.INCREASE,
        "reason": Reason.PURCHASE_RECEIPT,
        "note": None,
        "actor": "tester",
        "idempotency_key": "idem-1",
        "expected_revision": 1,
    }
    request.update(overrides)
    return service.adjust(**request)


def _assert_code(callable_object, code: str) -> None:
    with pytest.raises(InventoryError) as caught:
        callable_object()
    assert caught.value.code == code


def _install_integrity_race(
    repository: InventoryRepository,
    monkeypatch,
    winner_transform,
):
    original_insert = repository.insert_movement
    original_update = repository.update_balance_cas
    original_get = repository.get_movement_by_idempotency
    state: dict[str, object] = {
        "attempted": None,
        "winning": None,
        "seeded": False,
    }

    def fail_once(connection, movement) -> None:
        if state["attempted"] is None:
            state["attempted"] = movement
            raise sqlite3.IntegrityError("four-part idempotency UNIQUE race")
        original_insert(connection, movement)

    def read_winner(product_key, style_key, variant_key, idempotency_key):
        if not state["seeded"]:
            attempted = state["attempted"]
            assert attempted is not None
            winning = winner_transform(attempted)
            state["winning"] = winning
            assert repository.count_movements("p1") == 0
            assert repository.get_balance("p1", "style-a", "red-m").revision == 1
            with repository.write_transaction() as connection:
                original_insert(connection, winning)
                assert original_update(
                    connection,
                    InventoryBalance(
                        winning.product_key,
                        winning.style_key,
                        winning.variant_key,
                        winning.quantity_after,
                        "active",
                        None,
                        winning.revision_after,
                        winning.occurred_at,
                    ),
                    winning.revision_after - 1,
                )
            state["seeded"] = True
        return original_get(product_key, style_key, variant_key, idempotency_key)

    monkeypatch.setattr(repository, "insert_movement", fail_once)
    monkeypatch.setattr(repository, "get_movement_by_idempotency", read_winner)
    return state


def test_adjust_increase_decrease_and_exact_zero(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path)

    increased = _adjust(service, delta=2, expected_revision=1)
    decreased = _adjust(
        service,
        delta=7,
        direction=Direction.DECREASE,
        idempotency_key="idem-2",
        expected_revision=2,
    )

    assert increased.movement.quantity_before == 5
    assert increased.movement.quantity_after == 7
    assert increased.balance.on_hand == 7
    assert decreased.movement.quantity_before == 7
    assert decreased.movement.quantity_after == 0
    assert decreased.balance.on_hand == 0
    assert repository.get_balance("p1", "style-a", "red-m").revision == 3
    assert repository.count_movements("p1") == 2


def test_positive_delta_and_invalid_request_fields(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path)
    assert _adjust(service, delta=1).movement.delta == 1

    invalid_cases = (
        ({"delta": True}, "invalid_delta"),
        ({"delta": 0}, "invalid_delta"),
        ({"delta": -1}, "invalid_delta"),
        ({"delta": 1.5}, "invalid_delta"),
        ({"direction": "sideways"}, "invalid_request"),
        ({"reason": None}, "invalid_reason"),
        ({"reason": "not-a-reason"}, "invalid_reason"),
        ({"actor": "  "}, "invalid_request"),
        ({"note": 3}, "invalid_request"),
        ({"idempotency_key": ""}, "invalid_request"),
        ({"expected_revision": True}, "invalid_request"),
        ({"expected_revision": 0}, "invalid_request"),
        ({"expected_revision": -1}, "invalid_request"),
    )
    for overrides, code in invalid_cases:
        _assert_code(lambda overrides=overrides: _adjust(service, **overrides), code)

    current = repository.get_balance("p1", "style-a", "red-m")
    assert current.on_hand == 6
    assert current.revision == 2
    assert repository.count_movements("p1") == 1


def test_negative_inventory_rolls_back_without_movement_or_revision_change(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path)
    before = repository.get_balance("p1", "style-a", "red-m")

    _assert_code(
        lambda: _adjust(
            service,
            delta=6,
            direction=Direction.DECREASE,
        ),
        "negative_inventory",
    )

    after = repository.get_balance("p1", "style-a", "red-m")
    assert after == before
    assert repository.count_movements("p1") == 0


def test_stale_revision_is_a_concurrency_conflict_without_writes(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path)
    _adjust(service)
    before = repository.get_balance("p1", "style-a", "red-m")

    _assert_code(
        lambda: _adjust(
            service,
            idempotency_key="stale",
            expected_revision=1,
        ),
        "concurrency_conflict",
    )

    assert repository.get_balance("p1", "style-a", "red-m") == before
    assert repository.count_movements("p1") == 1


def test_forced_cas_failure_rolls_back_inserted_movement(tmp_path: Path, monkeypatch) -> None:
    service, repository, _ = _new_service(tmp_path)
    monkeypatch.setattr(repository, "update_balance_cas", lambda *args: False)

    _assert_code(lambda: _adjust(service), "concurrency_conflict")
    assert repository.get_balance("p1", "style-a", "red-m").revision == 1
    assert repository.count_movements("p1") == 0


def test_exact_replay_reconstructs_original_balance_after_later_adjustment(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path)
    first = _adjust(service, note="initial")
    later = _adjust(
        service,
        delta=1,
        idempotency_key="later",
        expected_revision=2,
    )

    replay = _adjust(service, note="initial", expected_revision=1)

    assert replay.replayed is True
    assert replay.movement == first.movement
    assert replay.balance == first.balance
    assert replay.balance.on_hand == 7
    assert replay.balance.revision == 2
    assert repository.get_balance("p1", "style-a", "red-m") == later.balance
    assert repository.count_movements("p1") == 2


def test_integrity_race_re_reads_winner_after_rollback_and_replays(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service, repository, _ = _new_service(tmp_path)
    state = _install_integrity_race(repository, monkeypatch, lambda movement: movement)

    result = _adjust(service, note="  normalized  ", actor="  tester  ")

    winning = state["winning"]
    assert state["seeded"] is True
    assert result.replayed is True
    assert result.movement == winning
    assert result.balance.on_hand == winning.quantity_after
    assert result.balance.revision == winning.revision_after
    assert result.balance.updated_at == winning.occurred_at
    assert repository.count_movements("p1") == 1


def test_integrity_race_re_reads_different_winner_as_idempotency_conflict(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service, repository, _ = _new_service(tmp_path)
    state = _install_integrity_race(
        repository,
        monkeypatch,
        lambda movement: replace(movement, actor="different-winner"),
    )

    with pytest.raises(InventoryError) as caught:
        _adjust(service)

    assert caught.value.code == "idempotency_conflict"
    assert state["seeded"] is True
    assert repository.count_movements("p1") == 1
    assert repository.get_balance("p1", "style-a", "red-m").revision == 2


def test_unrelated_integrity_error_maps_without_winning_movement_or_mutation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service, repository, _ = _new_service(tmp_path)
    before = repository.get_balance("p1", "style-a", "red-m")

    def fail_with_unrelated_integrity_error(connection, movement) -> None:
        raise sqlite3.IntegrityError(
            "UNIQUE constraint failed: inventory_movements.movement_id"
        )

    monkeypatch.setattr(repository, "insert_movement", fail_with_unrelated_integrity_error)
    with pytest.raises(InventoryError) as caught:
        _adjust(service)

    assert caught.value.code == "inventory_integrity_error"
    assert repository.get_balance("p1", "style-a", "red-m") == before
    assert repository.count_movements("p1") == 0


@pytest.mark.parametrize(
    ("clock_value", "expected"),
    [
        (
            "2026-08-31T08:30:00+08:00",
            "2026-08-31T00:30:00.000000Z",
        ),
        (
            datetime(2026, 8, 31, 0, 30, 0, 123456, tzinfo=timezone.utc),
            "2026-08-31T00:30:00.123456Z",
        ),
    ],
)
def test_clock_timestamp_is_normalized_to_utc_z(
    tmp_path: Path,
    clock_value,
    expected: str,
) -> None:
    service, repository, _ = _new_service(tmp_path)
    service.clock = lambda clock_value=clock_value: clock_value

    result = _adjust(service)

    assert result.movement.occurred_at == expected
    assert result.balance.updated_at == expected
    assert repository.get_balance("p1", "style-a", "red-m").updated_at == expected


@pytest.mark.parametrize(
    "clock_value",
    [
        "not-an-iso-timestamp",
        "2026-02-31T00:00:00Z",
        "2026-08-31T00:00:00",
        datetime(2026, 8, 31, 0, 0, 0),
    ],
)
def test_malformed_or_naive_clock_rolls_back_without_mutation(
    tmp_path: Path,
    clock_value,
) -> None:
    service, repository, _ = _new_service(tmp_path)
    before = repository.get_balance("p1", "style-a", "red-m")
    service.clock = lambda clock_value=clock_value: clock_value

    _assert_code(lambda: _adjust(service), "internal_error")

    assert repository.get_balance("p1", "style-a", "red-m") == before
    assert repository.count_movements("p1") == 0


@pytest.mark.parametrize(
    "overrides",
    [
        {"delta": 3},
        {"direction": Direction.DECREASE},
        {"reason": Reason.DAMAGE},
        {"note": "changed"},
        {"actor": "different"},
        {"expected_revision": 2},
    ],
)
def test_same_variant_idempotency_key_with_any_request_difference_conflicts(
    tmp_path: Path,
    overrides: dict[str, object],
) -> None:
    service, repository, _ = _new_service(tmp_path)
    _adjust(service, note=None)
    before = repository.get_balance("p1", "style-a", "red-m")

    _assert_code(lambda: _adjust(service, **overrides), "idempotency_conflict")

    assert repository.get_balance("p1", "style-a", "red-m") == before
    assert repository.count_movements("p1") == 1


def test_normalized_note_actor_and_idempotency_fields_replay(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path)
    first = _adjust(
        service,
        note="  note  ",
        actor="  tester  ",
        idempotency_key="  idem-1  ",
    )
    replay = _adjust(
        service,
        note="note",
        actor="tester",
        idempotency_key="idem-1",
    )

    assert replay.replayed is True
    assert first.movement.note == "note"
    assert first.movement.actor == "tester"
    assert repository.count_movements("p1") == 1


def test_same_idempotency_key_is_independent_across_variants(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path)
    from core.inventory.models import InventoryBalance

    with repository.write_transaction() as connection:
        repository.insert_balance(
            connection,
            InventoryBalance(
                "p1", "style-b", "blue-m", 4, "active", None, 1, "t"
            ),
        )

    first = _adjust(service, idempotency_key="shared")
    second = _adjust(
        service,
        style_key="style-b",
        variant_key="blue-m",
        idempotency_key="shared",
    )
    assert first.replayed is False
    assert second.replayed is False
    assert repository.count_movements("p1") == 2


def test_missing_product_is_stable_unknown_product_without_filesystem_details(
    tmp_path: Path,
) -> None:
    service, _, _ = _new_service(tmp_path)

    with pytest.raises(InventoryError) as caught:
        _adjust(service, product_key="missing-product")
    assert caught.value.code == "unknown_product"
    assert "product.json" not in str(caught.value)
    assert str(tmp_path) not in str(caught.value)


def test_unknown_canonical_variant_is_rejected(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path)

    _assert_code(
        lambda: _adjust(service, variant_key="not-in-catalog"),
        "unknown_variant",
    )
    assert repository.count_movements("p1") == 0


def test_missing_database_and_balance_are_not_auto_created(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path, initialize=False)
    _assert_code(lambda: _adjust(service), "inventory_not_initialized")
    assert not repository.db_path.parent.exists()
    assert not repository.db_path.exists()
    assert not repository.lock_path.exists()

    service, repository, _ = _new_service(tmp_path / "no-balance", seed_balance=False)
    _assert_code(lambda: _adjust(service), "inventory_not_initialized")
    assert repository.count_movements("p1") == 0


def test_archived_balance_cannot_be_adjusted(tmp_path: Path) -> None:
    service, repository, _ = _new_service(
        tmp_path,
        status="archived",
        archived_at="2026-08-31T00:00:00Z",
    )

    _assert_code(lambda: _adjust(service), "inventory_not_initialized")
    assert repository.get_balance("p1", "style-a", "red-m").revision == 1
    assert repository.count_movements("p1") == 0


def test_malformed_catalog_is_rejected_before_any_inventory_write(tmp_path: Path) -> None:
    malformed = _product()
    malformed["catalog_model"] = {"schema_version": "1", "styles": []}
    service, repository, _ = _new_service(tmp_path, product=malformed)

    _assert_code(lambda: _adjust(service), "invalid_request")
    assert repository.count_movements("p1") == 0
    assert repository.get_balance("p1", "style-a", "red-m").revision == 1


def test_catalog_structure_is_not_an_inventory_source(tmp_path: Path) -> None:
    service, repository, _ = _new_service(tmp_path)

    result = _adjust(service)

    assert result.movement.variant_key == "red-m"
    assert repository.get_balance("p1", "style-a", "red-m").on_hand == 7


def test_product_json_hash_and_mtime_are_unchanged(tmp_path: Path) -> None:
    service, _, product_path = _new_service(tmp_path)
    before_bytes = product_path.read_bytes()
    before_hash = hashlib.sha256(before_bytes).hexdigest()
    before_mtime_ns = product_path.stat().st_mtime_ns

    _adjust(service)

    assert product_path.read_bytes() == before_bytes
    assert hashlib.sha256(product_path.read_bytes()).hexdigest() == before_hash
    assert product_path.stat().st_mtime_ns == before_mtime_ns
