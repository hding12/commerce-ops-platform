"""商品库发布摘要的真实浏览器合成 fixture；不访问正式数据或平台。"""
from __future__ import annotations
import argparse
from copy import deepcopy
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from product_channels_fixture import build_fixture, channel_fixture


def run(port: int) -> None:
    channel_fixture.validate_fixture_environment()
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
        composition.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8893)
    run(parser.parse_args().port)
