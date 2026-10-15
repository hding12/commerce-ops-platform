"""属性辅助 UI 合成 fixture（复用渠道浏览器 fixture；仅供真实浏览器验收）。

启动（文案响应为固定 fake；不调用模型，不保存文案）：

    uv run --project commerce-ops python \\
        commerce-ops/tests/fixtures/channel/attribute_assist_fixture.py --port 8886

该服务只监听回环，业务底座使用 browser_fixture 的真实临时 SQLite 和合成商品。
中间件为类目 Schema、证据预览及属性建议返回固定合成响应；AI 建议明确为 fake，
不调用 Provider，不写入商品或渠道发布状态。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

_TESTS_ROOT = Path(__file__).resolve().parents[2]
if str(_TESTS_ROOT) not in sys.path:
    sys.path.insert(0, str(_TESTS_ROOT))

from fixtures.channel import browser_fixture as base  # noqa: E402


CATEGORY_ID = base.CATEGORY_ML
ATTRIBUTE_SCHEMA = [
    {
        "attribute_id": "MATERIAL", "name": "Material", "required": False,
        "hierarchy": "ITEM", "allow_variations": False,
        "value_type": "string", "allow_custom_value": True,
        "domain": ["Algodón", "Poliéster"],
    },
    {
        "attribute_id": "PATTERN_NAME", "name": "Patrón", "required": False,
        "hierarchy": "CHILD_PK", "allow_variations": False,
        "value_type": "string", "allow_custom_value": True,
        "domain": ["Rayas", "Lunares"],
    },
    {
        "attribute_id": "LENGTH", "name": "Largo", "required": False,
        "hierarchy": "CHILD_DEPENDENT", "allow_variations": False,
        "value_type": "number_unit", "allow_custom_value": True,
        "domain": None, "allowed_units": ["cm"], "default_unit": "cm", "value_max_length": 32,
    },
    {
        "attribute_id": "WIDTH", "name": "Ancho", "required": False,
        "hierarchy": "CHILD_DEPENDENT", "allow_variations": False,
        "value_type": "number_unit", "allow_custom_value": True,
        "domain": None, "allowed_units": ["cm"], "default_unit": "cm", "value_max_length": 32,
    },
    {
        "attribute_id": "COLOR", "name": "Color", "required": True,
        "hierarchy": "CHILD_PK", "allow_variations": False,
        "value_type": "string", "allow_custom_value": True,
        "domain": ["Rojo", "Azul", "Negro"],
    },
    {
        "attribute_id": "SIZE", "name": "Talla", "required": True,
        "hierarchy": "CHILD_DEPENDENT", "allow_variations": False,
        "value_type": "enum", "allow_custom_value": False,
        "domain": ["S", "M", "L"],
    },
    {
        "attribute_id": "SALE_FORMAT", "name": "Formato de venta", "required": False,
        "hierarchy": "CHILD_PK", "allow_variations": False,
        "value_type": "string", "allow_custom_value": False, "domain": ["Pack", "Unidad"],
    },
    {
        "attribute_id": "UNITS_PER_PACK", "name": "Unidades por pack", "required": False,
        "hierarchy": "CHILD_PK", "allow_variations": False,
        "value_type": "number_unit", "allow_custom_value": True,
        "domain": None, "allowed_units": [], "default_unit": None, "value_max_length": 8,
    },
]


def build_app(*, port: int = 8886, actor: str = "peter",
              copy_mode: str = "success", price_mode: str = "success") -> tuple[Any, base.ChannelFixtureComposition]:
    """构建回环浏览器 App；返回 composition 供调用方关闭临时 SQLite。"""
    base.validate_fixture_environment()
    composition = base.build_fixture_composition()
    app = base.build_fixture_app(
        composition,
        allowed_hosts={
            "127.0.0.1", "::1", "localhost", f"127.0.0.1:{port}",
            f"[::1]:{port}", f"localhost:{port}", "testserver",
        },
    )

    @app.middleware("http")
    async def synthetic_attribute_responses(request: Request, call_next):
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/channel/prices" and price_mode == "failure":
            return JSONResponse({"error": {"code": "fixture_price_save_failed",
                "message": "Fixture fake price save failure; no channel or inventory write was made."}}, status_code=503)
        if request.method == "GET" and path.startswith("/api/v1/products/") and path.endswith("/sales-packagings"):
            return JSONResponse({"data": {"items": [{
                "packaging_id": "fixture-pack-12", "version": 1, "active": True,
                "kind": "uniform", "units_per_sale": 12,
                "internal_skus": [base.SKU_STD, base.SKU_ROJ], "hero_version_id": "",
            }]}})
        if request.method == "GET" and path.endswith(f"/categories/{CATEGORY_ID}/attributes"):
            return JSONResponse({"data": {
                "category_id": CATEGORY_ID,
                "retrieved_at": composition.clock.now().isoformat(),
                "attributes": ATTRIBUTE_SCHEMA,
            }})
        if request.method == "POST" and path == "/api/v1/channel/ai/attribute-evidence-preview":
            payload = await request.json()
            return JSONResponse({"data": {
                "mode": "text",
                "source_revision_id": payload.get("source_revision_id", ""),
                "evidence_preview_id": "fixture-attribute-preview",
                "claims": [], "excluded_count": 0,
            }})
        if request.method == "POST" and path == "/api/v1/channel/ai/optional-attributes":
            return JSONResponse({"data": {
                "attributes": {"SALE_FORMAT": "Unidad", "LENGTH": "55 cm", "WIDTH": "35 cm"},
                "variant_attributes": {
                    "STD": {"PATTERN_NAME": "Rayas", "COLOR": "Rojo rayas"},
                    "ROJ": {"PATTERN_NAME": "Lunares", "COLOR": "Rojo lunares"},
                },
                "unfilled_attributes": {}, "unfilled_variant_attributes": {},
                "review_required_attributes": ["LENGTH", "WIDTH"],
                "review_required_variant_attributes": {"STD": ["PATTERN_NAME"], "ROJ": ["PATTERN_NAME"]},
                "prompt_revision": "fake-attribute-assist-v1",
                "fixture_notice": "合成 fake AI 响应；未调用模型服务。",
            }})
        if request.method == "POST" and path == "/api/v1/channel/ai/listing-copy":
            payload = await request.json()
            if copy_mode == "failure":
                return JSONResponse({"error": {"code": "fixture_unavailable",
                    "message": "Fixture fake listing-copy failure; no provider was called."}}, status_code=503)
            return JSONResponse({"data": {
                "title": "Calzas deportivas de prueba por SKU",
                "description": "Descripción sintética para verificar la propuesta editable; no describe datos reales.",
                "source_revision_id": payload.get("source_revision_id", ""),
                "packaging_id": payload.get("packaging_id"),
                "packaging_version": payload.get("packaging_version"),
                "warnings": ["Fixture: respuesta AI sintética; no llama al proveedor ni guarda cambios."],
            }})
        return await call_next(request)

    return base.demo_identity_app(app, actor=actor), composition


def run(*, host: str = "127.0.0.1", port: int = 8886, actor: str = "peter",
        copy_mode: str = "success", price_mode: str = "success") -> None:
    host = base.validate_loopback_host(host)
    app, composition = build_app(port=port, actor=actor, copy_mode=copy_mode, price_mode=price_mode)
    import uvicorn

    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    finally:
        composition.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="属性辅助浏览器合成 fixture（仅回环）")
    parser.add_argument("--host", default="127.0.0.1", choices=sorted(base.LOOPBACK_HOSTS))
    parser.add_argument("--port", type=int, default=8886)
    parser.add_argument("--actor", default="peter", choices=sorted(base.DEMO_USERS))
    parser.add_argument("--copy-mode", default="success", choices=("success", "failure"),
                        help="listing-copy 固定合成响应模式；success/failure 均为 fake")
    parser.add_argument("--price-mode", default="success", choices=("success", "failure"),
                        help="渠道售价保存合成响应模式；failure 为 fake 503，不触发真实写入")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    run(host=args.host, port=args.port, actor=args.actor, copy_mode=args.copy_mode,
        price_mode=args.price_mode)
