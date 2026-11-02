"""S01 React 商品详情与渠道发布合成验收 fixture。

基于正式 ``create_app``、渠道 Application/SQLite/fake Adapter 装配；只播种合成
商品与假账号，不调用外部平台。以 ``--static-dir`` 提供待验收 React 构建。
"""
from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path
from typing import Any

from fastapi.responses import Response
from PIL import Image, ImageDraw

_TEST_ROOT = Path(__file__).resolve().parents[1]
if str(_TEST_ROOT) not in sys.path:
    sys.path.insert(0, str(_TEST_ROOT))
_SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
if str(_SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(_SRC_ROOT))

from fixtures.channel import browser_fixture as channel  # noqa: E402

PRODUCT_KEY = channel.PRODUCT_ROJAS
REVISION_ID = channel.REVISION_ROJAS
SKU_MATRIX = {
    channel.SKU_STD: ("ROJO-S", "rojo", "S"),
    channel.SKU_ROJ: ("ROJO-M", "rojo", "M"),
    channel.SKU_RECOVERY: ("AZUL-S", "azul", "S"),
    channel.SKU_RECOVERY_QUEUED: ("AZUL-M", "azul", "M"),
}
ACCOUNTS = (channel.ACCOUNT_ML, channel.ACCOUNT_ML_MULTI)
PUBLISH_PATH = f"/channel/plans/new?channel_account_key={ACCOUNTS[0]}&product_key={PRODUCT_KEY}"


class _Measurements:
    def __init__(self, products: dict[str, Any]) -> None:
        self.products = products

    def get(self, product_key: str, context: Any) -> dict[str, Any]:
        channel._require_read(context)
        if product_key != PRODUCT_KEY:
            raise channel.NotFoundError("synthetic product missing", details={"reason": "not_found"})
        return {
            "revision_id": REVISION_ID,
            "records": [
                {"record_key": f"flat-{sku}", "sku_refs": [sku], "size_label": size,
                 "measurement_type": "flat",
                 "values": [
                     {"dimension": "waist", "label_es": "Cintura", "unit": "cm",
                      "minimum": "31" if size == "S" else "34", "maximum": "31" if size == "S" else "34"},
                     {"dimension": "length", "label_es": "Largo", "unit": "cm", "minimum": "88", "maximum": "88"},
                 ]}
                for sku, (variant, _color, size) in SKU_MATRIX.items()
            ],
            "sku_options": [
                {"internal_sku": sku, "variant_key": variant, "style_name": "Calzas deportivas",
                 "dimensions": f"{color} / {size}", "active": True}
                for sku, (variant, color, size) in SKU_MATRIX.items()
            ],
        }

    def update(self, command: Any, context: Any) -> None:
        raise channel.PermissionDeniedError("fixture is read only", details={"reason": "fixture_read_only"})


class _ProfileReads:
    """合成只读 profile 投影；所有写调用均拒绝，不模拟业务 mutation。"""
    def get(self, product_key: object, context: Any) -> dict[str, Any]:
        channel._require_read(context)
        if str(product_key) != PRODUCT_KEY:
            raise channel.NotFoundError("synthetic product missing", details={"reason": "not_found"})
        return {"product_key": PRODUCT_KEY, "revision_id": REVISION_ID, "status": "active",
                "name": "Calzas deportivas de compresión para entrenamiento",
                "description": "Calzas deportivas para entrenamiento.",
                "editable_fields": ["description"], "actions": ["edit", "archive", "restore", "resume"], "blockers": []}

    def update(self, *_args: Any, **_kwargs: Any) -> None:
        raise channel.PermissionDeniedError("fixture is read only", details={"reason": "fixture_read_only"})

    def list_notes(self, product_key: object, context: Any) -> dict[str, Any]:
        channel._require_read(context)
        if str(product_key) != PRODUCT_KEY:
            raise channel.NotFoundError("synthetic product missing", details={"reason": "not_found"})
        return {"product_key": PRODUCT_KEY, "items": []}

    def update_note(self, **_kwargs: Any) -> None:
        raise channel.PermissionDeniedError("fixture is read only", details={"reason": "fixture_read_only"})

    def get_source(self, product_key: str, context: Any) -> dict[str, Any]:
        channel._require_read(context)
        if product_key != PRODUCT_KEY:
            raise channel.NotFoundError("synthetic product missing", details={"reason": "not_found"})
        return {"revision_id": REVISION_ID, "source_description": "Descripción original sintética para uso interno."}


class _SalesPackagingReads:
    """单件商品的只读包装投影；空 items 是单件默认语义。"""
    def list(self, product_key: object, context: Any) -> dict[str, Any]:
        channel._require_read(context)
        if str(product_key) != PRODUCT_KEY:
            raise channel.NotFoundError("synthetic product missing", details={"reason": "not_found"})
        return {
            "product_key": PRODUCT_KEY,
            "current_product_revision_id": REVISION_ID,
            "items": [],
            "unit_basis_blocked_reason": None,
            "unit_basis_confirmation_required": False,
            "can_write": False,
        }

    def save(self, *_args: Any, **_kwargs: Any) -> None:
        raise channel.PermissionDeniedError("fixture is read only", details={"reason": "fixture_read_only"})

    def set_active(self, *_args: Any, **_kwargs: Any) -> None:
        raise channel.PermissionDeniedError("fixture is read only", details={"reason": "fixture_read_only"})


def _image_bytes() -> bytes:
    image = Image.new("RGB", (640, 640), "#b42335")
    draw = ImageDraw.Draw(image)
    draw.rectangle((150, 80, 490, 570), fill="#263d82")
    draw.text((24, 24), "SYNTHETIC PRODUCT IMAGE", fill="white")
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def build_fixture(*, static_dir: str | Path, port: int = 8892, actor: str = "peter") -> tuple[Any, Any]:
    channel.validate_fixture_environment()
    static_root = Path(static_dir)
    frontend_root = static_root.resolve(strict=True)
    if not (frontend_root / "manifest.json").is_file():
        raise ValueError("--static-dir must be the Vite static/frontend directory containing manifest.json")
    # Point the existing manifest resolver and /static mount at the caller's isolated
    # build. Keep the production React preview shell, auth middleware and API routes.
    from commerce_ops.web import app as web_app_module
    from commerce_ops.web import frontend_assets
    from commerce_ops.web import pages
    web_app_module.STATIC_DIR = frontend_root.parent
    frontend_assets.STATIC_DIR = frontend_root.parent
    pages.STATIC_DIR = frontend_root.parent
    composition = channel.build_fixture_composition()
    product = composition.products[PRODUCT_KEY]
    product.update({
        "name": "Calzas deportivas de compresión para entrenamiento",
        "type_key": "calzas-deportivas",
        "revision_number": 1,
        "skus": tuple(SKU_MATRIX),
        "variants": {sku: (variant, {"color": color, "size": size})
                      for sku, (variant, color, size) in SKU_MATRIX.items()},
        "facts": {"descripcion_factual": "Calzas deportivas de compresión para entrenamiento.\nTejido elástico de poliéster con cintura alta.",
                  "modelo": "CA-SPORT-26", "material": "Poliéster", "material_visual": "Tejido acanalado"},
    })
    # Product detail, channel catalog, plan validation and publication all resolve
    # the same active Revision and the same four active SKU identities.
    composition.product_catalog = channel.FixtureProductCatalogQuery(composition.products)
    composition.media_workspace_query = channel.FixtureMediaWorkspaceQuery(composition.products)
    app = channel.create_app(
        resolve_user_role=channel.FixedUserAccessResolver(channel.DEMO_USERS),
        csrf_secret=channel.FIXTURE_CSRF_SECRET,
        trusted_proxy_hosts={"testclient", "127.0.0.1", "::1"},
        allowed_hosts={"127.0.0.1", "::1", "localhost", f"127.0.0.1:{port}", f"[::1]:{port}", f"localhost:{port}", "testserver"},
        channel_services=composition.channel_bundle(),
        product_catalog=composition.product_catalog,
        media_services=composition.media_bundle(),
        sales_packaging=_SalesPackagingReads(),
        size_measurements=_Measurements(composition.products),
        source_description=type("SourceDescriptionFixture", (), {
            "get": lambda _self, key, ctx: _ProfileReads().get_source(key, ctx),
            "update": lambda _self, *_args, **_kwargs: _ProfileReads().update(),
        })(),
        product_management=_ProfileReads(),
        intake_notes=_ProfileReads(),
    )
    app.state.react_fixture = {"composition": composition, "product_key": PRODUCT_KEY, "revision_id": REVISION_ID}

    async def image_endpoint() -> Response:
        return Response(_image_bytes(), media_type="image/png", headers={"Cache-Control": "no-store"})

    app.add_api_route("/fixture-assets/calzas-rojas.png", image_endpoint, methods=["GET"], include_in_schema=False)
    return composition, channel.demo_identity_app(app, actor=actor)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--static-dir", required=True)
    parser.add_argument("--host", choices=sorted(channel.LOOPBACK_HOSTS), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8892)
    parser.add_argument("--actor", choices=sorted(channel.DEMO_USERS), default="peter")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    host = channel.validate_loopback_host(args.host)
    composition, app = build_fixture(static_dir=args.static_dir, port=args.port, actor=args.actor)
    print(f"S01 synthetic React fixture ready: http://{host}:{args.port}/preview/react/products/{PRODUCT_KEY}")
    print(f"P01 channel publish: http://{host}:{args.port}{PUBLISH_PATH}")
    print(f"Product key={PRODUCT_KEY}; revision={REVISION_ID}; active SKUs={','.join(SKU_MATRIX)}")
    import uvicorn
    try:
        uvicorn.run(app, host=host, port=args.port, log_level="info")
    finally:
        composition.close()


if __name__ == "__main__":
    main()
