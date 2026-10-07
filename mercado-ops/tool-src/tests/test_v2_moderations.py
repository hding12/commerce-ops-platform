from mercado_ops.adapters.v2.moderations import observed_moderation_values


def test_moderation_projection_is_bounded_scalar_and_removes_html() -> None:
    docs = [{
        "name": "listing_blocked",
        "id": 45,
        "date_created": "2026-10-08T10:00:00Z",
        "wordings": [
            {"type": "REASON", "value": "<b>Reason</b> one"},
            {"type": "REASON", "value": "two"},
            {"type": "REMEDY", "value": "<script>alert(1)</script>Fix"},
        ],
        "evidences": [{"section_name": "title", "text_matched": "<img src=x onerror=alert(1)>bad"}] * 8,
    }] * 8
    values = observed_moderation_values(docs)
    assert values["moderation.query_status"] == "succeeded"
    assert values["moderation.count"] == 5
    assert values["moderation.0.code"] == "listing_blocked"
    assert values["moderation.0.reason"] == "Reason one two"
    assert values["moderation.0.remedy"] == "alert(1) Fix"
    assert values["moderation.0.evidence_count"] == 5
    assert values["moderation.0.evidence.0.text"] == "bad"
    assert all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in values.values())


def test_moderation_projection_accepts_singular_evidence_and_empty_list() -> None:
    values = observed_moderation_values([{
        "evidence": {"section_name": "description", "text_matched": "matched"},
    }])
    assert values["moderation.0.evidence_count"] == 1
    assert values["moderation.0.evidence.0.section"] == "description"
    assert observed_moderation_values([])["moderation.count"] == 0


def test_malformed_nested_moderation_shapes_are_safe_and_fail_closed() -> None:
    import pytest

    with pytest.raises(ValueError):
        observed_moderation_values([None])
    with pytest.raises(ValueError):
        observed_moderation_values([{"wordings": [{"type": [], "value": "x"}]}])
