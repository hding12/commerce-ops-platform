from __future__ import annotations

import pytest

from commerce_ops.application.contracts import InvalidArgumentError
from commerce_ops.web.api.product_facts_write import _parse_command


def test_facts_write_payload_is_strict_and_requires_locale_and_target():
    base = {"expected_revision_id": "rev", "target": "product", "key": "material_visual",
            "state": "value", "value": {"value": "Algodón", "locale": "es-CL"},
            "change_reason": "Corrección"}
    command = _parse_command("p", base)
    assert command.target == "product"
    assert command.value == "Algodón"
    for invalid in ({**base, "extra": "x"}, {**base, "value": {"value": "x", "locale": "en"}},
                    {**base, "state": "missing"}, {**base, "target": "variant"}):
        with pytest.raises(InvalidArgumentError):
            _parse_command("p", invalid)


def test_style_facts_require_style_id():
    body = {"expected_revision_id": "rev", "target": "style", "key": "material_visual",
            "state": "value", "value": {"value": "Algodón", "locale": "es-CL"},
            "change_reason": "Corrección"}
    with pytest.raises(InvalidArgumentError):
        _parse_command("p", body)
