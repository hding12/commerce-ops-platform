"""销售包装真实浏览器验收入口；只创建新的临时数据根与合成商品。

启动：uv run --project commerce-ops python commerce-ops/tests/support/sales_packaging_browser_fixture.py --port 8896
不读取正式商品、凭证、图片，不向渠道发送请求。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone

from product_catalog_browser_fixture import build_fixture_runtime, validate_fixture_environment
from commerce_ops.application.system import SystemRuntimeState


def build(port: int = 8896, actor: str = "bob"):
    validate_fixture_environment()
    runtime, app = build_fixture_runtime(port=port, actor=actor, demo_identity=True)
    # 仅为刚创建的合成 fixture 播种写状态；正式服务仍执行全部生产门禁。
    runtime.system_state_repository.replace(SystemRuntimeState(
        mode="write_enabled", updated_at=datetime.now(timezone.utc),
        updated_by="fixture", reason="synthetic packaging browser acceptance",
    ))
    return runtime, app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8896)
    parser.add_argument("--actor", choices=("alice", "bob", "dana"), default="bob")
    args = parser.parse_args()
    runtime, app = build(args.port, args.actor)
    import uvicorn
    print(f"合成商品与真实包装API验收：http://127.0.0.1:{args.port}/products/calzas-rojas")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
