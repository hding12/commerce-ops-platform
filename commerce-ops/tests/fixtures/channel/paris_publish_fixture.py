"""Paris 发布向导合成浏览器 fixture（仅本地临时运行态）。

启动示例（使用任务指定的临时根目录）：

    COMMERCE_OPS_DATA_ROOT=/private/tmp/paris-publish-data \\
    COMMERCE_OPS_SECRETS_ROOT=/private/tmp/paris-publish-secrets \\
    UV_CACHE_DIR=/private/tmp/paris-publish-uv-cache \\
    uv run --project commerce-ops python commerce-ops/tests/fixtures/channel/paris_publish_fixture.py --port 8897

打开 http://127.0.0.1:8897/channel/plans/new?channel_account_key=paris-account-01&product_key=calzas-rojas 。所有 Paris 类目、属性和价格
响应由本文件的 middleware 提供合成 DTO；其它业务入口仍由现有 channel browser fixture 提供。
"""

from __future__ import annotations

import asyncio
import argparse
import sys
from pathlib import Path
from typing import Any

_TEST_ROOT = Path(__file__).resolve().parents[2]
if str(_TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEST_ROOT))

from fixtures.channel import browser_fixture as channel  # noqa: E402


FAMILY_APPAREL = "paris-synthetic-apparel"
FAMILY_HOME = "paris-synthetic-home"


def _json_response(data: object, *, status_code: int = 200) -> Any:
    from starlette.responses import JSONResponse

    return JSONResponse({"data": data} if status_code < 400 else data, status_code=status_code)


def build_app(*, port: int = 8897, pricing_mode: str = "both", pricing_delay_seconds: float = 1.0) -> Any:
    composition = channel.build_fixture_composition()
    app = channel.build_fixture_app(
        composition,
        allowed_hosts={"127.0.0.1", "localhost", f"127.0.0.1:{port}", f"localhost:{port}", "testserver"},
        demo_identity=False,
        demo_actor="peter",
    )

    @app.middleware("http")
    async def paris_contract_fixture(request: Any, call_next: Any) -> Any:
        path = request.url.path
        query = request.query_params
        if query.get("channel_account_key") != channel.ACCOUNT_PARIS:
            return await call_next(request)
        if path == "/api/v1/channel/categories/search":
            from paris_ops.adapters.v2.parse import family_candidates
            families = {"results": [
                {"id": FAMILY_APPAREL, "name": "Ropa deportiva"},
                {"id": FAMILY_HOME, "name": "Accesorios para el hogar"},
                {"id": "synthetic-rugs", "name": "Alfombras"},
                {"id": "synthetic-grass", "name": "Alfombras y Pastos Sintéticos M2"},
            ]}
            return _json_response({"candidates": [
                {"category_id": key, "name": name}
                for key, name in family_candidates(families, query.get("q", ""))
            ], "searched_at": "2026-10-15T00:00:00Z"})
        if path == f"/api/v1/channel/families/{FAMILY_APPAREL}/categories" \
                or path == f"/api/v1/channel/paris/families/{FAMILY_APPAREL}/categories":
            return _json_response({"family_id": FAMILY_APPAREL, "retrieved_at": "2026-10-15T00:00:00Z",
                "categories": [
                    {"category_id": "paris-class-women-activewear", "name": "Calzas deportivas",
                     "path": "Mujer > Ropa deportiva > Calzas", "is_selectable": True},
                    {"category_id": "paris-class-women-tops", "name": "Poleras deportivas",
                     "path": "Mujer > Ropa deportiva > Poleras", "is_selectable": True},
                    {"category_id": "paris-class-women-root", "name": "Ropa deportiva",
                     "path": "Mujer > Ropa deportiva", "is_selectable": False},
                ]})
        if path == f"/api/v1/channel/paris/families/{FAMILY_APPAREL}/variant-attributes":
            return _json_response({"category_id": FAMILY_APPAREL, "retrieved_at": "2026-10-15T00:00:00Z",
                "attributes": [
                    {"attribute_id": "COLOR_FAMILY", "name": "Color", "value_type": "enum",
                     "required": True, "allow_variations": True, "domain": ["RED", "BLUE"],
                     "value_labels": [{"value_id": "RED", "label": "Rojo"}, {"value_id": "BLUE", "label": "Azul"}]},
                    {"attribute_id": "TALLA", "name": "Talla", "value_type": "text",
                     "required": None, "allow_variations": True, "domain": None, "value_labels": []},
                ]})
        if path == f"/api/v1/channel/categories/{FAMILY_APPAREL}/attributes":
            return _json_response({"category_id": FAMILY_APPAREL, "attributes": [
                {"attribute_id": "DESCRIPTION_TEXT", "name": "Descripción", "value_type": "text",
                 "required": None, "allow_variations": False, "domain": None, "value_labels": []},
                {"attribute_id": "MATERIAL", "name": "Material", "value_type": "enum",
                 "required": None, "allow_variations": False, "domain": ["COTTON", "POLYESTER"],
                 "value_labels": [{"value_id": "COTTON", "label": "Algodón"},
                                   {"value_id": "POLYESTER", "label": "Poliéster"}]},
            ]})
        if path == "/api/v1/channel/paris/pricing-options":
            category_id = query.get("category_id", "")
            if not category_id:
                return _json_response({"error": {"code": "invalid_argument",
                    "message": "category_id is required by the synthetic fixture"}}, status_code=400)
            if pricing_mode == "failure":
                return _json_response({"error": {"code": "fixture_pricing_unavailable",
                    "message": "Synthetic category eligibility read failure"}}, status_code=503)
            if pricing_mode == "delayed":
                await asyncio.sleep(max(0, pricing_delay_seconds))
            stores = [
                {"id": "synthetic-paris-store-price", "name": "Paris Ecommers",
                 "channel_id": "synthetic-paris-channel"},
                {"id": "synthetic-easy-store-price", "name": "Easy CL Ecommerce",
                 "channel_id": "synthetic-easy-channel"},
            ]
            price_types = [
                {"id": "synthetic-retail-price", "name": "Precio venta demo"},
                {"id": "synthetic-offer-price", "name": "Precio oferta demo"},
            ]
            eligible_channels = {
                "paris-only": ["synthetic-paris-channel"],
                "easy-only": ["synthetic-easy-channel"],
                "both": ["synthetic-paris-channel", "synthetic-easy-channel"],
                "multiple": ["synthetic-paris-channel", "synthetic-easy-channel"],
                "single": ["synthetic-paris-channel"],
                "delayed": ["synthetic-paris-channel", "synthetic-easy-channel"],
            }.get(pricing_mode)
            if pricing_mode in {"both", "multiple", "delayed"} \
                    and category_id == "paris-class-women-tops":
                eligible_channels = ["synthetic-paris-channel"]
            if eligible_channels is None:
                return _json_response({"error": {"code": "invalid_argument",
                    "message": "Unsupported synthetic pricing mode"}}, status_code=400)
            return _json_response({"stores": stores, "price_types": price_types,
                "category_id": category_id, "eligible_channel_ids": eligible_channels,
                "eligibility_source": "official_default_paris" if category_id == "paris-class-women-tops" else "category_config",
                "retrieved_at": "2026-10-18T00:00:00Z"})
        return await call_next(request)

    return channel.demo_identity_app(app, actor="peter")


def main() -> None:
    parser = argparse.ArgumentParser(description="合成 Paris 发布向导浏览器 fixture（回环监听）")
    parser.add_argument("--host", choices=("127.0.0.1", "::1", "localhost"), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8897)
    parser.add_argument("--pricing-mode", choices=("both", "paris-only", "easy-only", "failure", "delayed", "single", "multiple"), default="both")
    args = parser.parse_args()
    channel.validate_fixture_environment()
    host = channel.validate_loopback_host(args.host)
    import uvicorn

    uvicorn.run(build_app(port=args.port, pricing_mode=args.pricing_mode), host=host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
