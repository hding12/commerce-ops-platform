"""尺码批量入口的输入边界；真实数量/持久化由结构服务与浏览器覆盖。"""
import base64
import shutil
import subprocess
from pathlib import Path

import pytest


def test_size_input_keeps_sizes_and_rejects_duplicates():
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    source = Path(__file__).parents[1] / "src/commerce_ops/web/static/js/size_variant_editor.js"
    url = "data:text/javascript;base64," + base64.b64encode(source.read_bytes()).decode()
    script = f'''import {{parseSizes}} from "{url}";
import assert from "node:assert/strict";
assert.deepEqual(parseSizes("S，M\\nL"), ["S", "M", "L"]);
assert.equal(8 * parseSizes("S, M").length, 16);
for (const value of ["", "S, s", "Ｍ,M", "x".repeat(81)]) assert.throws(() => parseSizes(value));
'''
    result = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
