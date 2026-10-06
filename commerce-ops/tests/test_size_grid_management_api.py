from __future__ import annotations

import pytest
from pydantic import ValidationError

from commerce_ops.web.api.size_grids import (
    _SizeGridDraftPatchBody,
    _SizeGridManagedEnabledBody,
    _SizeGridVersionBody,
    _validate_draft_json,
)


def test_api_bodies_reject_bool_as_version_and_string_as_enabled():
    with pytest.raises(ValidationError):
        _SizeGridVersionBody(expected_version=True)
    with pytest.raises(ValidationError):
        _SizeGridVersionBody(expected_version="1")
    with pytest.raises(ValidationError):
        _SizeGridManagedEnabledBody(channel_account_key="acct", expected_version=1, enabled="false")
    with pytest.raises(ValidationError):
        _SizeGridVersionBody(expected_version=1, unused="forbidden")
    with pytest.raises(ValidationError):
        _SizeGridDraftPatchBody(expected_version=1, name=None)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_draft_json_rejects_non_finite_numbers(value):
    with pytest.raises(ValueError):
        _validate_draft_json({"GENDER": "female"}, [{"CHEST_FROM": value}])


def test_draft_json_rejects_excessive_depth_and_size():
    nested = "leaf"
    for _ in range(14):
        nested = [nested]
    with pytest.raises(ValueError, match="nesting"):
        _validate_draft_json({"GENDER": nested}, [{"SIZE": "S"}])
    with pytest.raises(ValueError, match="too large"):
        _validate_draft_json({"GENDER": "female"}, [{"SIZE": "S", "text": "x" * 512_001}])
