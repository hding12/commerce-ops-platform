"""Tests for category_info.py — pure functions only."""
from mercado_ops.core.category_info import _categorize_attributes


class TestCategorizeAttributes:
    def test_required_and_variation(self):
        """BRAND is required, COLOR supports variations."""
        attrs = [
            {"id": "BRAND", "name": "Marca", "tags": {"required": True}},
            {"id": "COLOR", "name": "Color", "tags": {"allow_variations": True}},
            {"id": "MODEL", "name": "Modelo", "tags": {}},
        ]
        result = _categorize_attributes(attrs)
        assert any(a["id"] == "BRAND" for a in result["required"])
        assert any(a["id"] == "COLOR" for a in result["variation"])
        # MODEL is neither required nor variation
        assert not any(a["id"] == "MODEL" for a in result["required"])
        assert not any(a["id"] == "MODEL" for a in result["variation"])

    def test_read_only_goes_to_non_modifiable(self):
        """read_only or non_modifiable tags → non_modifiable list."""
        attrs = [
            {"id": "IS_EMERGING_BRAND", "name": "Es marca emergente", "tags": {"read_only": True}},
            {"id": "WITH_VIRTUAL_TRY_ON", "name": "Con probador virtual", "tags": {"non_modifiable": True}},
        ]
        result = _categorize_attributes(attrs)
        assert any(a["id"] == "IS_EMERGING_BRAND" for a in result["non_modifiable"])
        assert any(a["id"] == "WITH_VIRTUAL_TRY_ON" for a in result["non_modifiable"])

    def test_untagged_attr_is_optional(self):
        """No tags → goes to optional, not required/variation/non_modifiable."""
        attrs = [
            {"id": "COMPOSITION", "name": "Composición", "tags": {}},
        ]
        result = _categorize_attributes(attrs)
        assert any(a["id"] == "COMPOSITION" for a in result["optional"])
        assert not any(a["id"] == "COMPOSITION" for a in result["required"])
        assert not any(a["id"] == "COMPOSITION" for a in result["variation"])
        assert not any(a["id"] == "COMPOSITION" for a in result["non_modifiable"])
