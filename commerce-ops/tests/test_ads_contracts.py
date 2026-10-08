from __future__ import annotations

from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest

from commerce_ops.application.ads.contracts import (
    AdsCampaignSettings,
    AdsOperationStatus,
    AdsSelection,
    assert_transition,
    canonical_selection_fingerprint,
)
from commerce_ops.application.contracts import InvalidArgumentError, InvalidStateError


def settings(**overrides: object) -> AdsCampaignSettings:
    values: dict[str, object] = {
        "name": "  Winter campaign  ",
        "budget": Decimal("1200.50"),
        "roas_target": Decimal("4.5"),
        "strategy": "PROFITABILITY",
        "currency_id": "CLP",
    }
    values.update(overrides)
    return AdsCampaignSettings(**values)  # type: ignore[arg-type]


def selection(
    *,
    item_ids: tuple[str, ...] = ("MLC-2", "MLC-1"),
    external_id: str = "group-1",
    observed_fingerprint: str = "snapshot-1",
    eligibility: str = "eligible",
) -> AdsSelection:
    return AdsSelection(
        ad_group_type="FAMILY",
        external_id=external_id,
        item_ids=item_ids,
        eligibility=eligibility,
        observed_fingerprint=observed_fingerprint,
        ad_group_id="ad-group-1",
    )


def test_settings_normalize_and_public_money_uses_decimal_strings() -> None:
    value = settings()
    assert value.name == "Winter campaign"
    assert value.to_public() == {
        "name": "Winter campaign",
        "budget": "1200.50",
        "roas_target": "4.5",
        "strategy": "PROFITABILITY",
        "currency_id": "CLP",
    }
    with pytest.raises(FrozenInstanceError):
        value.name = "changed"  # type: ignore[misc]


@pytest.mark.parametrize("budget", [True, 1.0, 0, Decimal("NaN"), Decimal("Infinity"), Decimal("-1")])
def test_settings_reject_invalid_budget_types_and_values(budget: object) -> None:
    with pytest.raises(InvalidArgumentError):
        settings(budget=budget)


@pytest.mark.parametrize("roas", [True, 1.0, Decimal("0.99"), Decimal("35.01"), Decimal("NaN")])
def test_settings_reject_invalid_roas_types_and_range(roas: object) -> None:
    with pytest.raises(InvalidArgumentError):
        settings(roas_target=roas)


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "   "},
        {"name": "x" * 201},
        {"strategy": "AUTOMATIC"},
        {"currency_id": "clp"},
        {"currency_id": "CL"},
    ],
)
def test_settings_reject_invalid_text_contracts(changes: dict[str, object]) -> None:
    with pytest.raises(InvalidArgumentError):
        settings(**changes)


@pytest.mark.parametrize("ad_group_type", ["ITEM", "FAMILY", "CATALOG"])
def test_selection_accepts_supported_group_types(ad_group_type: str) -> None:
    value = AdsSelection(
        ad_group_type=ad_group_type,
        external_id="group-1",
        item_ids=("item-1",),
        eligibility="eligible",
        observed_fingerprint="snapshot-1",
    )
    assert value.product_key is None


@pytest.mark.parametrize("item_ids", [(), ("item-1", "item-1")])
def test_selection_rejects_empty_or_duplicate_items(item_ids: tuple[str, ...]) -> None:
    with pytest.raises(InvalidArgumentError):
        selection(item_ids=item_ids)


def test_selection_fingerprint_ignores_member_and_group_order() -> None:
    first = selection(item_ids=("MLC-2", "MLC-1"))
    second = selection(item_ids=("MLC-1", "MLC-2"))
    assert canonical_selection_fingerprint((first,)) == canonical_selection_fingerprint((second,))


def test_selection_fingerprint_ignores_group_order() -> None:
    first = selection(external_id="group-a", item_ids=("MLC-1",))
    second = selection(external_id="group-b", item_ids=("MLC-2",))
    assert canonical_selection_fingerprint((first, second)) == canonical_selection_fingerprint((second, first))


def test_selection_fingerprint_changes_when_members_drift() -> None:
    before = selection(item_ids=("MLC-1", "MLC-2"))
    after = selection(item_ids=("MLC-1", "MLC-3"))
    assert canonical_selection_fingerprint((before,)) != canonical_selection_fingerprint((after,))


@pytest.mark.parametrize(
    "selections",
    [
        (),
        (selection(), selection()),
        (selection(item_ids=("same-item",)), selection(external_id="group-2", item_ids=("same-item",))),
        (selection(eligibility="unknown"),),
        (selection(eligibility="ineligible"),),
    ],
)
def test_selection_fingerprint_rejects_ambiguous_or_unconfirmable_groups(
    selections: tuple[AdsSelection, ...],
) -> None:
    with pytest.raises(InvalidArgumentError):
        canonical_selection_fingerprint(selections)


def test_operation_transitions_require_readback_and_never_requeue_unknown() -> None:
    assert_transition(AdsOperationStatus.DRAFT, AdsOperationStatus.QUEUED)
    assert_transition(AdsOperationStatus.QUEUED, AdsOperationStatus.RUNNING)
    assert_transition(AdsOperationStatus.RUNNING, AdsOperationStatus.UNKNOWN)
    assert_transition(AdsOperationStatus.RUNNING, AdsOperationStatus.FAILED)
    assert_transition(AdsOperationStatus.RUNNING, AdsOperationStatus.PARTIAL)
    with pytest.raises(InvalidStateError):
        assert_transition(AdsOperationStatus.RUNNING, AdsOperationStatus.SUCCEEDED)
    assert_transition(
        AdsOperationStatus.RUNNING,
        AdsOperationStatus.SUCCEEDED,
        readback_confirmed=True,
    )
    assert_transition(
        AdsOperationStatus.UNKNOWN,
        AdsOperationStatus.SUCCEEDED,
        readback_confirmed=True,
    )
    for target in (AdsOperationStatus.QUEUED, AdsOperationStatus.RUNNING):
        with pytest.raises(InvalidStateError):
            assert_transition(AdsOperationStatus.UNKNOWN, target)
    with pytest.raises(InvalidStateError):
        assert_transition(AdsOperationStatus.PARTIAL, AdsOperationStatus.QUEUED)
