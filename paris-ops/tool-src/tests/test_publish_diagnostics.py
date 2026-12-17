from __future__ import annotations

from paris_ops.adapters.v2.adapter import ParisV2Adapter
from paris_ops.adapters.v2.errors import ParisChannelFailure
from paris_ops.adapters.v2.session import ParisSession
from paris_ops.clients.http import ApiResult


class _Public:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def search_products(self, params):
        self.calls.append(dict(params))
        return self.pages.pop(0)


def _ok(body):
    return ApiResult(success=True, status_code=200, data=body)


def test_catalog_search_checks_parent_and_variant_and_reports_pagination_complete():
    public = _Public([
        _ok({"total": 2, "offset": 0, "limit": 1, "results": [
            {"id": "p1", "sellerSku": "PARENT-1", "name": "Name", "variants": []},
        ]}),
        _ok({"total": 2, "offset": 1, "limit": 1, "results": [
            {"id": "p2", "sellerSku": "PARENT-2", "variants": [
                {"id": "v2", "sku": "market-2", "skuSeller": "TARGET-2", "statusApproval": "pending"},
                {"id": "v3", "sku": "market-3", "skuSeller": "OTHER", "statusApproval": "approved"},
            ]},
        ]}),
    ])
    result = ParisV2Adapter(ParisSession(public=public)).search_products_by_seller_sku("TARGET-2")
    assert public.calls == [{"limit": "100", "offset": "0"}, {"limit": "1", "offset": "1"}]
    assert result["query_complete"] is True
    assert result["products"] == [{
        "id": "p2", "sellerSku": "PARENT-2", "matched_parent_sku": False,
        "matched_variants": [{"id": "v2", "sku": "market-2", "skuSeller": "TARGET-2",
                              "statusApproval": "pending"}],
    }]


def test_http_400_projects_bounded_sanitized_structured_error():
    adapter = ParisV2Adapter(ParisSession(public=_Public([])))
    try:
        adapter._channel_failure(
            ApiResult(success=False, status_code=400, data={"error": [
                {"skuSeller": "TARGET-2", "type": "ValidationError", "message": "Campo inválido; Bearer abcdefghijklmnopqrstuvwxyz123456; secret=hidden https://example.test/path?q=private"},
                {"skuSeller": "UNRELATED", "type": "Other", "message": "leak this"},
            ]}),
            member_skus=("TARGET-2",),
        )
    except ParisChannelFailure as exc:
        public = exc.to_public()
    else:
        raise AssertionError("expected categorized Paris failure")
    assert public["code"] == "http_400"
    projected = public["details"]["validation_errors"][0]
    assert projected["sku_seller"] == "TARGET-2"
    assert projected["type"] == "ValidationError"
    assert "Campo inválido" in projected["message"]
    assert "hidden" not in repr(public) and "q=private" not in repr(public)
    assert "abcdefghijklmnopqrstuvwxyz123456" not in repr(public)


def test_group_configuration_field_is_marked_without_generalizing_http_400():
    adapter = ParisV2Adapter(ParisSession(public=_Public([])))
    try:
        adapter._channel_failure(
            ApiResult(success=False, status_code=400, data={"errors": {
                "product.category": "invalid category",
            }}),
            member_skus=("SKU-1",),
        )
    except ParisChannelFailure as exc:
        assert exc.details["configuration_scope"] == "paris_listing_group"
    else:
        raise AssertionError("expected categorized Paris failure")

    try:
        adapter._channel_failure(
            ApiResult(success=False, status_code=400, data={"message": "invalid title"}),
            member_skus=("SKU-1",),
        )
    except ParisChannelFailure as exc:
        assert "configuration_scope" not in exc.details
    else:
        raise AssertionError("expected categorized Paris failure")


def test_product_family_category_diagnostic_keeps_only_exact_request_ids():
    family_id = "12345678-1234-4234-8234-123456789abc"
    category_id = "abcdefab-1234-4234-8234-abcdefabcdef"
    adapter = ParisV2Adapter(ParisSession(public=_Public([])))
    try:
        adapter._channel_failure(
            ApiResult(success=False, status_code=400, data={"message": {
                "product": f"Invalid familyId {family_id} and category {category_id}; secret=hidden",
            }}),
            diagnostic_skus=("PARENT-1",),
            group_configuration_ids=(family_id, category_id),
        )
    except ParisChannelFailure as exc:
        public = exc.to_public()
    else:
        raise AssertionError("expected categorized Paris failure")
    assert public["details"]["configuration_scope"] == "paris_listing_group"
    projected = public["details"]["validation_errors"][0]
    assert projected["sku_seller"] == "product"
    assert family_id in projected["message"] and category_id in projected["message"]
    assert "hidden" not in repr(public)

    try:
        adapter._channel_failure(
            ApiResult(success=False, status_code=400, data={"message": {
                "product": "Invalid familyId 99999999-9999-4999-8999-999999999999 and category other-category",
            }}),
            diagnostic_skus=("PARENT-1",),
            group_configuration_ids=(family_id, category_id),
        )
    except ParisChannelFailure as exc:
        public = exc.to_public()
    else:
        raise AssertionError("expected categorized Paris failure")
    assert "configuration_scope" not in public["details"]
    assert "99999999-9999-4999-8999-999999999999" not in repr(public)


def test_paris_spanish_category_unavailable_for_family_marks_group_configuration():
    family_id = "12345678-1234-4234-8234-123456789abc"
    category_id = "abcdefab-1234-4234-8234-abcdefabcdef"
    adapter = ParisV2Adapter(ParisSession(public=_Public([])))
    try:
        adapter._channel_failure(
            ApiResult(success=False, status_code=400, data={"message": {
                "product": (
                    f'La categoría "{category_id}" no está disponible para la familia '
                    f'"{family_id}". Verifique que exista en category_family.'
                ),
            }}),
            diagnostic_skus=("PARENT-1",),
            group_configuration_ids=(family_id, category_id),
        )
    except ParisChannelFailure as exc:
        public = exc.to_public()
    else:
        raise AssertionError("expected categorized Paris failure")
    assert public["details"]["configuration_scope"] == "paris_listing_group"
    projected = public["details"]["validation_errors"][0]
    assert projected["sku_seller"] == "product"
    assert family_id in projected["message"] and category_id in projected["message"]


def test_sku_keyed_configuration_wording_does_not_mark_group_failure():
    adapter = ParisV2Adapter(ParisSession(public=_Public([])))
    try:
        adapter._channel_failure(
            ApiResult(success=False, status_code=400, data={"error": [
                {"skuSeller": "SKU-1", "type": "product", "field": "category",
                 "message": "Invalid familyId family-1 and category category-1"},
            ]}),
            member_skus=("SKU-1",),
            group_configuration_ids=("family-1", "category-1"),
        )
    except ParisChannelFailure as exc:
        assert "configuration_scope" not in exc.details
    else:
        raise AssertionError("expected categorized Paris failure")


def test_batch_scan_reuses_pages_and_only_returns_exact_matches():
    public = _Public([_ok({"total": 1, "offset": 0, "limit": 100, "results": [
        {"id": "p", "sellerSku": "parent", "variants": [
            {"skuSeller": "one"}, {"skuSeller": "one-other"}, {"skuSeller": "two"}]},
    ]})])
    found = ParisV2Adapter(ParisSession(public=public)).search_products_by_seller_skus(
        ("parent", "one", "two", "missing"))
    assert len(public.calls) == 1
    assert found["parent"]["products"][0]["matched_parent_sku"]
    for sku in ("one", "two"):
        assert found[sku]["products"][0]["matched_variants"] == [{"skuSeller": sku}]
    assert found["missing"]["query_complete"] and not found["missing"]["products"]


def test_duplicate_page_or_incomplete_page_never_proves_coverage():
    row = {"id": "p", "sellerSku": "P", "variants": []}
    for tail in ([row], [], [{"id": "p2"}]):
        public = _Public([_ok({"total": 2, "limit": 1, "offset": i, "results": rows})
                          for i, rows in enumerate(([row], tail))])
        result = ParisV2Adapter(ParisSession(public=public)).search_products_by_seller_sku("P")
        assert not result["query_complete"]
        assert len(result["products"]) == 1
