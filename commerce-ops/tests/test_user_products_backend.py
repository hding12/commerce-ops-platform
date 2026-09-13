from __future__ import annotations

import pytest

from commerce_ops.application.channel.adapter import AccountCheckResult, CategoryAttribute


@pytest.mark.parametrize("model", [None, "legacy", "user_product"])
def test_account_check_publishing_model_contract(model: str | None) -> None:
    result = AccountCheckResult(ok=True, publishing_model=model)
    assert result.to_public()["publishing_model"] == model


def test_account_check_rejects_unknown_publishing_model() -> None:
    with pytest.raises(Exception):
        AccountCheckResult(ok=True, publishing_model="guess")  # type: ignore[arg-type]


def test_category_hierarchy_is_optional_and_preserved() -> None:
    attribute = CategoryAttribute(attribute_id="COLOR", hierarchy=("CHILD_PK",))
    assert attribute.to_public()["hierarchy"] == ["CHILD_PK"]
    assert "hierarchy" not in CategoryAttribute(attribute_id="BRAND").to_public()
