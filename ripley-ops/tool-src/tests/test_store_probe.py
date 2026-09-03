from __future__ import annotations

from dataclasses import dataclass

from ripley_ops.clients.seller_api import ApiResponse
from ripley_ops.core.store_probe import run_store_probe


@dataclass
class FakeClient:
    responses: dict[str, ApiResponse]

    def get_json(self, path: str) -> ApiResponse:
        return self.responses[path]


def _response(status_code: int, data: dict) -> ApiResponse:
    return ApiResponse(status_code=status_code, headers={}, raw_text="{}", data=data)


def test_store_probe_builds_summary_from_live_shape() -> None:
    client = FakeClient(
        responses={
            "/api/version": _response(200, {"version": "3.1285"}),
            "/api/account": _response(
                200,
                {
                    "shop_id": 16683,
                    "shop_name": "IMPORTADORA Y EXPORTADORA LONGSEE SPA",
                    "shop_state": "SUSPENDED",
                    "suspension_type": "PENDING_APPROVAL",
                },
            ),
            "/api/platform/configuration": _response(
                200,
                {
                    "features": {
                        "catalog": {
                            "allow_shop_contribution_to_all_channels": True,
                            "product_import_only_on_leaf": True,
                            "product_acceptance_by_channel": False,
                            "product_data_validation_by_channel": False,
                        },
                        "multi_currency": True,
                        "operator_csv_delimiter": "SEMICOLON",
                        "offer_prices_decimals": "2",
                    }
                },
            ),
            "/api/hierarchies?shop_id=16683": _response(
                200,
                {"hierarchies": [{"code": "R000000000000", "label": "NUEVO ÁRBOL"}]},
            ),
            "/api/products/attributes?shop_id=16683&with_roles=true": _response(
                200,
                {
                    "attributes": [
                        {"code": "categorias", "roles": [{"type": "CATEGORY"}]},
                        {
                            "code": "sku_seller",
                            "validations": "MAX_LENGTH|30,MIN_LENGTH|3,REGEXP|^[a-zA-Z0-9_./#-]*$",
                        },
                    ]
                },
            ),
            "/api/values_lists?shop_id=16683": _response(
                200,
                {
                    "values_lists": [
                        {"code": "4dx"},
                        {"code": "abatible"},
                        {"code": "absorcion_agua"},
                    ]
                },
            ),
            "/api/products/imports?shop_id=16683": _response(
                200,
                {"product_import_trackings": [], "total_count": 0},
            ),
            "/api/offers?shop_id=16683": _response(200, {"offers": [], "total_count": 0}),
            "/api/offers/imports?shop_id=16683": _response(
                200,
                {"data": [], "next_page_token": None, "previous_page_token": None},
            ),
            "/api/locales?shop_id=16683": _response(
                200,
                {
                    "locales": [
                        {"code": "en_US"},
                        {"code": "es_CL", "platform_default": True},
                    ]
                },
            ),
        }
    )
    env = {
        "RIPLEY_API_BASE_URL": "https://ripley-prod.mirakl.net",
        "RIPLEY_API_KEY": "test-key",
        "RIPLEY_SHOP_ID": "16683",
        "RIPLEY_SHOP_LABEL": "IMPORTADORA Y EXPORTADORA LONGSEE SPA",
    }

    summary, captures = run_store_probe(store_key="ripley-cl", env=env, client=client)

    assert summary["shop_id"] == 16683
    assert summary["shop_label"] == "IMPORTADORA Y EXPORTADORA LONGSEE SPA"
    assert summary["results"]["hierarchies"]["status_code"] == 200
    assert summary["results"]["products_attributes"]["sku_seller_validation"].startswith("MAX_LENGTH|30")
    assert summary["results"]["values_lists"]["first_codes"] == ["4dx", "abatible", "absorcion_agua"]
    assert captures["offers"].status_code == 200
    assert any("Product import should target leaf categories only." == item for item in summary["conclusions"])


def test_store_probe_falls_back_to_account_shop_id_when_env_placeholder() -> None:
    client = FakeClient(
        responses={
            "/api/version": _response(200, {"version": "3.1285"}),
            "/api/account": _response(
                200,
                {"shop_id": 16683, "shop_name": "Longsee", "shop_state": "SUSPENDED", "suspension_type": "PENDING_APPROVAL"},
            ),
            "/api/platform/configuration": _response(200, {"features": {"catalog": {}}}),
            "/api/hierarchies?shop_id=16683": _response(200, {"hierarchies": []}),
            "/api/products/attributes?shop_id=16683&with_roles=true": _response(200, {"attributes": []}),
            "/api/values_lists?shop_id=16683": _response(200, {"values_lists": []}),
            "/api/products/imports?shop_id=16683": _response(200, {"product_import_trackings": [], "total_count": 0}),
            "/api/offers?shop_id=16683": _response(200, {"offers": [], "total_count": 0}),
            "/api/offers/imports?shop_id=16683": _response(200, {"data": []}),
            "/api/locales?shop_id=16683": _response(200, {"locales": []}),
        }
    )
    env = {
        "RIPLEY_API_BASE_URL": "https://ripley-prod.mirakl.net",
        "RIPLEY_API_KEY": "test-key",
        "RIPLEY_SHOP_ID": "pending_support_confirmation",
        "RIPLEY_SHOP_LABEL": "replace_with_shop_label",
    }

    summary, _ = run_store_probe(store_key="ripley-cl", env=env, client=client)
    assert summary["shop_id"] == 16683
    assert summary["shop_label"] == "Longsee"
