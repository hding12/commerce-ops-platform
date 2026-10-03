"""商品工作台真路径导航与旧锚点兼容合同。"""

from __future__ import annotations

import shutil
import subprocess
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "src/commerce_ops/web"


@pytest.mark.parametrize(
    ("hash", "expected"),
    [
        ("#detail-styles", "/products/cal-0001/styles?from=legacy"),
        ("#detail-channels", "/products/cal-0001/channels?from=legacy"),
        ("#other", None),
    ],
)
def test_legacy_product_hashes_replace_to_independent_routes(
    tmp_path: Path, hash: str, expected: str | None
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    source = (ROOT / "static/js/product_navigation.js").read_text()
    module_path = tmp_path / "product_navigation.mjs"
    module_path.write_text(source)
    (tmp_path / "driver.mjs").write_text(
        "import assert from 'node:assert/strict';\n"
        "let destination = null; const listeners={};\n"
        "globalThis.document={querySelector:()=>({})};\n"
        "globalThis.window = {location:{pathname:'/products/cal-0001', hash:"
        + json.dumps(hash)
        + ", search:'?from=legacy', replace(value){destination=value;}},addEventListener(type,fn){listeners[type]=fn;}};\n"
        "await import('./product_navigation.mjs');\n"
        "assert.equal(destination, "
        + json.dumps(expected)
        + ");\n"
    )
    result = subprocess.run([node, str(tmp_path / "driver.mjs")], capture_output=True, text=True)
    assert result.returncode == 0, f"旧锚点导航合同失败：\n{result.stdout}\n{result.stderr}"


def test_legacy_compatibility_is_scoped_to_product_base_route() -> None:
    source = (ROOT / "static/js/product_navigation.js").read_text()
    assert "^\\/products\\/[^/]+$" in source
    assert "location.replace" in source


def test_hashchange_after_product_page_load_redirects_with_replace(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    (tmp_path / "product_navigation.mjs").write_text(
        (ROOT / "static/js/product_navigation.js").read_text()
    )
    (tmp_path / "driver.mjs").write_text(
        "import assert from 'node:assert/strict';\n"
        "const listeners={}; let destination=null;\n"
        "globalThis.document={querySelector:()=>({})};\n"
        "globalThis.window={location:{pathname:'/products/cal-0001',hash:'',search:'',"
        "replace(value){destination=value;}},addEventListener(type,fn){listeners[type]=fn;}};\n"
        "await import('./product_navigation.mjs');\n"
        "window.location.hash='#detail-styles'; listeners.hashchange();\n"
        "assert.equal(destination,'/products/cal-0001/styles');\n"
    )
    result = subprocess.run([node, str(tmp_path / "driver.mjs")], capture_output=True, text=True)
    assert result.returncode == 0, f"同文档旧锚点跳转失败：\n{result.stdout}\n{result.stderr}"
