"""商品库发布摘要的真实浏览器合成 fixture；不访问正式数据或平台。"""
from __future__ import annotations
import argparse
import os
import tempfile
from copy import deepcopy
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from product_channels_fixture import build_fixture, channel_fixture


def build_order_fixture(port: int):
    """真实目录查询 + 合成首版时间与三级分类，用于排序/根计数浏览器验收。"""
    from product_catalog_browser_fixture import build_fixture_runtime
    channel_fixture.validate_fixture_environment()
    # 复用旧 fixture 的“环境变量必须未设置”守卫；外层已验证只能为临时根。
    root = tempfile.mkdtemp(prefix="catalog-order-browser-")
    labels = ("COMMERCE_OPS_DATA_ROOT", "COMMERCE_OPS_SECRETS_ROOT")
    prior = {label: os.environ.pop(label) for label in labels if label in os.environ}
    try:
        runtime, app = build_fixture_runtime(port=port, demo_identity=True, data_root=root)
    finally:
        os.environ.update(prior)
    conn = runtime.database.connect()
    try:
        # 仅修改本次随机临时 fixture，不是正式商品或历史数据修复。
        for key, at in (
            ("calzas-rojas", "2026-09-01T00:00:00.000000+00:00"),
            ("buzo-gris", "2026-09-02T00:00:00.000000+00:00"),
            ("polera-azul", "2026-09-03T00:00:00.000000+00:00"),
            ("zapatilla-sin-imagen", "2026-09-04T00:00:00.000000+00:00"),
        ):
            conn.execute("UPDATE product_revisions SET created_at = ? WHERE product_key = ?", (at, key))
        conn.execute("UPDATE product_revisions SET created_at = '2026-10-01T00:00:00.000000+00:00' WHERE product_key = 'calzas-rojas' AND revision_number > 1")
        for row in (
            ("fixture-root", None, "验收一级", 0),
            ("fixture-child", "fixture-root", "验收二级", 0),
            ("fixture-leaf", "fixture-child", "验收三级", 0),
        ):
            conn.execute("INSERT INTO catalog_categories VALUES (?, ?, ?, ?)", row)
        for key in ("calzas-rojas", "polera-azul", "zapatilla-sin-imagen"):
            conn.execute("INSERT INTO catalog_classifications VALUES (?, 'fixture-leaf', 'manual', 1, 0)", (key,))
        conn.commit()
    finally:
        conn.close()
    return runtime, app


def run(port: int, *, order: bool = False) -> None:
    channel_fixture.validate_fixture_environment()
    if order:
        composition, app = build_order_fixture(port)
    else:
        composition, app = build_fixture(port=port, actor="peter")
        empty = deepcopy(composition.products[channel_fixture.PRODUCT_NEGRA])
        empty["name"] = "Producto nuevo sin publicación"
        composition.products["synthetic-unpublished"] = empty
    import uvicorn
    print(f"合成商品库发布验收：http://127.0.0.1:{port}/products", flush=True)
    print("列表阶段不应出现 read_listing；点击渠道后仅应读取该渠道。", flush=True)
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")
    finally:
        close = getattr(composition, "close", None)
        if close:
            close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8893)
    parser.add_argument("--order", action="store_true")
    args = parser.parse_args()
    run(args.port, order=args.order)
