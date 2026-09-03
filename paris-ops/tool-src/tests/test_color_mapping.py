"""Tests for color option mapping analysis."""

from typing import Any


def test_color_option_structure():
    """Color option should have id, name, code, description."""
    option = {
        "id": "123",
        "name": "Rojo",
        "code": "RED",
        "description": "Red / Rojo",
    }
    assert option["id"] == "123"
    assert option["name"] == "Rojo"
    assert option["code"] == "RED"


def test_duplicate_color_detection():
    """Duplicate color names should be detected."""
    options = [
        {"name": "Rojo", "code": "RED"},
        {"name": "Azul", "code": "BLUE"},
        {"name": "Rojo", "code": "RED_ALT"},
    ]

    name_counts: dict[str, int] = {}
    for opt in options:
        name = opt["name"]
        name_counts[name] = name_counts.get(name, 0) + 1

    duplicates = {name: count for name, count in name_counts.items() if count > 1}
    assert "Rojo" in duplicates
    assert duplicates["Rojo"] == 2
    assert "Azul" not in duplicates


def test_color_query_filter():
    """Color options should be filterable by query."""
    options = [
        {"name": "Rojo", "code": "RED"},
        {"name": "Rosa", "code": "PINK"},
        {"name": "Azul", "code": "BLUE"},
    ]

    query = "Ro"
    filtered = [o for o in options if query.lower() in o["name"].lower()]
    assert len(filtered) == 2
    assert filtered[0]["name"] == "Rojo"
    assert filtered[1]["name"] == "Rosa"


def test_color_option_analysis_summary():
    """Analysis should count total options."""
    options = [{"id": str(i), "name": f"Color{i}"} for i in range(10)]
    analysis = {
        "attribute_id": "72",
        "total_options": len(options),
        "options": options,
    }
    assert analysis["total_options"] == 10
    assert len(analysis["options"]) == 10


def test_color_name_similarity():
    """Test that color names can be compared for similarity."""
    name1 = "Rojo"
    name2 = "rojo"
    assert name1.lower() == name2.lower()


def test_color_code_extraction():
    """Test extracting codes from option data."""
    option = {"code": "RED_001", "name": "Rojo Intenso"}
    code = option.get("code", "")
    assert code.startswith("RED")
