"""原始描述编辑器行为测试（Node DOM/fetch fake，不依赖源码字符串断言）。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def test_source_description_freezes_unknown_retry_and_refreshes_conflict(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable")
    source = Path(__file__).parents[1] / "src/commerce_ops/web/static/js/source_description.js"
    (tmp_path / "source_description.mjs").write_text(source.read_text(), encoding="utf-8")
    (tmp_path / "structure_stub.mjs").write_text(
        "let n = 0; export function createSubmissionKey() { return `key-${++n}`; }\n",
        encoding="utf-8",
    )
    (tmp_path / "loader.mjs").write_text(
        """
import {fileURLToPath, pathToFileURL} from 'node:url';
export async function resolve(specifier, context, nextResolve) {
  if (specifier === '/static/js/structure_editor.js') {
    return {url: pathToFileURL(fileURLToPath(new URL('./structure_stub.mjs', import.meta.url))).href,
            shortCircuit: true};
  }
  return nextResolve(specifier, context, nextResolve);
}
""",
        encoding="utf-8",
    )
    (tmp_path / "behavior.mjs").write_text(
        r'''
import assert from 'node:assert/strict';

class ClassList {
  constructor() { this.values = new Set(); }
  contains(name) { return this.values.has(name); }
  toggle(name, enabled) { if (enabled) this.values.add(name); else this.values.delete(name); }
}
class Node {
  constructor() { this.hidden = false; this.disabled = false; this.readOnly = false;
    this.value = ''; this.textContent = ''; this.dataset = {}; this.classList = new ClassList(); this.listeners = {}; }
  focus() {}
  addEventListener(name, callback) { this.listeners[name] = callback; }
  dispatch(name) { return this.listeners[name]?.({}); }
  querySelector(selector) { return this.children?.[selector] ?? null; }
}
const root = new Node(); root.dataset.productKey = 'product-1';
const card = new Node(); card.dataset.sourceDescriptionRevision = 'revision-1';
const edit = new Node(), editor = new Node(), input = new Node(), reason = new Node();
const text = new Node(), status = new Node(), save = new Node(), cancel = new Node(), refresh = new Node();
text.textContent = '原始描述';
card.children = {
  '[data-source-description-edit]': edit,
  '[data-source-description-editor]': editor,
  '[data-source-description-input]': input,
  '[data-source-description-reason]': reason,
  '[data-source-description-text]': text,
  '[data-source-description-status]': status,
  '[data-source-description-save]': save,
  '[data-source-description-cancel]': cancel,
  '[data-source-description-refresh]': refresh,
};
root.children = {'[data-source-description-card]': card};
const csrf = {content: 'csrf'};
globalThis.document = {
  querySelector(selector) {
    if (selector === '[data-product-detail]') return root;
    if (selector === 'meta[name="app-can-write"]') return {content: '1'};
    if (selector === 'meta[name="csrf-token"]') return csrf;
    return null;
  },
  addEventListener(name, callback) { if (name === 'DOMContentLoaded') callback(); },
};
let resolveFetch;
const calls = [];
globalThis.fetch = (path, options = {}) => {
  calls.push({path, options});
  return new Promise(resolve => { resolveFetch = resolve; });
};
await import('./source_description.mjs');
const response = (status, body, validJson = true) => ({
  status, ok: status >= 200 && status < 300,
  json: async () => { if (!validJson) throw new Error('invalid json'); return body; },
});
const tick = () => new Promise(resolve => setImmediate(resolve));

await edit.dispatch('click');
input.value = '用户原始文本\nsegunda línea'; reason.value = '首次修订';
const firstSave = save.dispatch('click');
assert.equal(input.readOnly, true);
// Even if a DOM script changes the field while the request is pending, the
// frozen request body/key remain authoritative for an UNKNOWN retry.
input.value = '用户误改值';
resolveFetch(response(503, {error: {details: {reason: 'server_down'}}}));
await firstSave; await tick();
assert.equal(input.readOnly, true);
assert.equal(cancel.disabled, true);
assert.equal(status.textContent, '无法确认保存结果，请使用相同内容重试。');
assert.equal(JSON.parse(calls[0].options.body).source_description, '用户原始文本\nsegunda línea');
assert.equal(calls[0].options.headers['Idempotency-Key'], 'key-1');

const unknownRetry = save.dispatch('click');
resolveFetch(response(409, {error: {details: {reason: 'pending_recovery_required'}}}));
await unknownRetry; await tick();
assert.equal(input.readOnly, true);
assert.equal(cancel.disabled, true);
assert.equal(status.textContent, '操作正在恢复，请使用相同内容重试。');
assert.equal(calls[1].options.headers['Idempotency-Key'], 'key-1');

const recoveryRetry = save.dispatch('click');
resolveFetch(response(409, {error: {details: {reason: 'revision_chain_mismatch'}}}));
await recoveryRetry; await tick();
assert.equal(input.readOnly, false);
assert.equal(refresh.hidden, false);
assert.equal(input.value, '用户误改值');

const getLatest = refresh.dispatch('click');
resolveFetch(response(200, {data: {revision_id: 'revision-2', source_description: 'server text'}}));
await getLatest; await tick();
assert.equal(card.dataset.sourceDescriptionRevision, 'revision-2');
assert.equal(input.value, '用户误改值');

reason.value = '冲突后重试';
const conflictRetry = save.dispatch('click');
assert.equal(input.readOnly, true);
assert.equal(calls[4].options.headers['Idempotency-Key'], 'key-2');
const retryBody = JSON.parse(calls[4].options.body);
assert.equal(retryBody.expected_revision_id, 'revision-2');
assert.equal(retryBody.source_description, '用户误改值');
resolveFetch(response(200, {data: {revision_id: 'revision-3', source_description: 'server canonical', replayed: false}}));
await conflictRetry; await tick();
assert.equal(card.dataset.sourceDescriptionRevision, 'revision-3');
assert.equal(text.textContent, 'server canonical');
assert.equal(editor.hidden, true);

// Invalid JSON is UNKNOWN and keeps the same frozen key/body until retry.
await edit.dispatch('click');
input.value = '第三次内容'; reason.value = '未知结果';
const invalidJson = save.dispatch('click');
resolveFetch(response(400, null, false));
await invalidJson; await tick();
assert.equal(input.readOnly, true);
assert.equal(status.textContent, '无法确认保存结果，请使用相同内容重试。');
const frozenKey = calls[5].options.headers['Idempotency-Key'];
const invalidJsonRetry = save.dispatch('click');
resolveFetch(response(200, {data: {revision_id: 'revision-4', source_description: '第三次内容', replayed: false}}));
await invalidJsonRetry; await tick();
assert.equal(calls[6].options.headers['Idempotency-Key'], frozenKey);
assert.equal(card.dataset.sourceDescriptionRevision, 'revision-4');
''',
        encoding="utf-8",
    )
    result = subprocess.run(
        [node, "--experimental-loader", str(tmp_path / "loader.mjs"), str(tmp_path / "behavior.mjs")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
