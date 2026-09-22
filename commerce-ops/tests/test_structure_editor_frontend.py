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


def test_structure_keys_work_without_secure_context_uuid(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable")
    source = Path(__file__).parents[1] / "src/commerce_ops/web/static/js/structure_editor.js"
    (tmp_path / "editor.mjs").write_text(source.read_text())
    script = tmp_path / "http-check.mjs"
    script.write_text('''import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';
import {createSubmissionKey,structureFetch} from './editor.mjs';
Object.defineProperty(globalThis,'crypto',{value:{getRandomValues:a=>webcrypto.getRandomValues(a)},configurable:true});
const first=createSubmissionKey(), second=createSubmissionKey();
assert.match(first,/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
assert.notEqual(first,second);
globalThis.document={querySelector:()=>({content:'fake-csrf'})};
let headers=[];
globalThis.fetch=async(p,opts)=>{headers.push(opts.headers);return {ok:true,json:async()=>({data:{ok:true}})}};
await structureFetch('/fixture',{method:'POST',body:{}});
await structureFetch('/fixture',{method:'POST',body:{},idempotency:first});
assert.match(headers[0]['Idempotency-Key'],/^[0-9a-f-]{36}$/);
assert.equal(headers[1]['Idempotency-Key'],first);
''')
    result = subprocess.run([node, str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_variant_archive_ui_freezes_retry_payload_and_validates_result():
    source = (Path(__file__).parents[1] / "src/commerce_ops/web/static/js/product_structure.js").read_text()
    assert "/structure/archive-variant" in source
    assert '"Idempotency-Key": idempotency' in source
    assert "body ||= {expected_revision_id: expectedRevisionId" in source
    assert "reason.readOnly = true" in source
    assert 'result.status !== "archived"' in source
    assert "归档结果未知，操作理由已保留，请重试。" in source
    assert "duplicate_idempotency_key" in source
    template = (Path(__file__).parents[1] / "src/commerce_ops/web/templates/product_detail.html").read_text()
    assert "product_structure.js?v=variant-archive-20260922" in template
