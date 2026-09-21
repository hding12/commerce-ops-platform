"""新建结构面板纯函数边界；完整操作另以真实 Chrome 验收。"""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_structure_names_and_safe_errors(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable")
    source = Path(__file__).parents[1] / "src/commerce_ops/web/static/js/structure_editor.js"
    module = tmp_path / "editor.mjs"
    module.write_text(source.read_text())
    script = tmp_path / "check.mjs"
    script.write_text('''import assert from 'node:assert/strict';
import {normalizedName, duplicateName, structureError} from './editor.mjs';
assert.equal(normalizedName('  ＲＯＪＯ  claro '), 'rojo claro');
assert(duplicateName('CAFÉ', ['café']));
assert(!duplicateName('cafe', ['café']));
assert(duplicateName('Straße', ['STRASSE']));
assert(!duplicateName('', ['']));
assert(structureError({error:{details:{reason:'duplicate_variant_name'}}}).includes('同名变体'));
assert(!structureError({error:{message:'secret-server-body',details:{reason:'private-path'}}}).includes('secret-server-body'));
assert(structureError({error:{details:{reason:'provider_http_429'}}}).includes('HTTP 429'));
''')
    result = subprocess.run([node, str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
