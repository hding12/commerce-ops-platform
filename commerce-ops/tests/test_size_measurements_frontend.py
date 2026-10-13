from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


WEB_ROOT = Path(__file__).resolve().parents[1] / "src" / "commerce_ops" / "web"
JS = WEB_ROOT / "static" / "js" / "size_measurements.js"
TEMPLATE = WEB_ROOT / "templates" / "product_detail.html"


def _node_module(tmp_path: Path) -> Path:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the frontend helper contract")
    # The source imports a browser-only absolute module. Remove that import for
    # the pure exported helper test and provide the deterministic key helper.
    source = JS.read_text(encoding="utf-8")
    source = source.replace('import {createSubmissionKey} from "/static/js/structure_editor.js";',
                            'const createSubmissionKey = () => "test-key";')
    source = source.replace('if (typeof document !== "undefined") initSizeMeasurements();', "")
    path = tmp_path / "size_measurements.mjs"
    path.write_text(source, encoding="utf-8")
    return path


def test_helpers_validate_records_and_sku_count(tmp_path: Path) -> None:
    module = _node_module(tmp_path)
    driver = tmp_path / "test.mjs"
    driver.write_text(
        f'''import assert from "node:assert/strict";
import * as m from "{module.as_uri()}";
const value = {{dimension:"bust", label_es:"Pecho", unit:"cm", minimum:"70.0", maximum:"72"}};
const record = {{record_key:"size-s", sku_refs:["CAL-0001-AZO-UNI"], size_label:"S", measurement_type:"body", values:[value]}};
const options = [{{internal_sku:"CAL-0001-AZO-UNI", style_name:"Base", variant_key:"AZO-S", dimensions:"azul · s", active:true}}];
const data = {{revision_id:"r1", records:[record], sku_options:options}};
assert.equal(m.SIZE_MEASUREMENTS_PATH("product key"), "/api/v1/products/product%20key/size-measurements");
assert.deepEqual(m.normalizeSizeMeasurements(data).records, [record]);
assert.equal(m.normalizeSizeMeasurements({{...data, records:"bad"}}), null);
assert.equal(m.validateMeasurementRecords([record], "reason"), null);
assert.match(m.validateMeasurementRecords([{{...record, sku_refs:[]}}], "reason"), /缺少 SKU/);
assert.match(m.validateMeasurementRecords([{{...record, size_label:" "}}], "reason"), /缺少尺码/);
assert.match(m.validateMeasurementRecords([{{...record, values:[]}}], "reason"), /至少需要一项测量/);
assert.match(m.validateMeasurementRecords([{{...record, values:[{{...value, minimum:"0"}}]}}], "reason"), /正数/);
assert.match(m.validateMeasurementRecords([{{...record, values:[{{...value, minimum:"73", maximum:"72"}}]}}], "reason"), /最大值/);
assert.equal(m.validateMeasurementRecords([{{...record, values:[{{...value, minimum:"100000000000000000", maximum:"100000000000000001"}}]}}], "reason"), null);
assert.match(m.validateMeasurementRecords([{{...record, values:[{{...value, minimum:"100000000000000001", maximum:"100000000000000000"}}]}}], "reason"), /最大值/);
assert.match(m.validateMeasurementRecords([{{...record, sku_refs:Array(65).fill("CAL-0001-AZO-UNI")}}], "reason"), /拆分为多条记录/);
const base = [record];
const edited = {{...record, size_label:"S-local"}};
const localNew = {{...record, record_key:"local-new", size_label:"M"}};
const remoteEdit = {{...record, size_label:"S-remote"}};
const remoteNew = {{...record, record_key:"remote-new", size_label:"L"}};
const rebased = m.rebaseMeasurementRecords(base, [edited, localNew], [remoteEdit, remoteNew]);
assert.equal(rebased.conflicts, 1);
assert.deepEqual(rebased.records.map((item) => item.record_key), ["size-s", "remote-new", "local-new"]);
assert.equal(rebased.records[0].size_label, "S-local");
assert.equal(m.rebaseMeasurementRecords(base, [], []).records.length, 0);
const restored = m.rebaseMeasurementRecords(base, [edited], []);
assert.equal(restored.conflicts, 1);
assert.equal(restored.records[0].size_label, "S-local");
''',
        encoding="utf-8",
    )
    node = shutil.which("node")
    assert node is not None
    result = subprocess.run([node, str(driver)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_template_and_submission_recovery_contract() -> None:
    source = JS.read_text(encoding="utf-8")
    template = TEMPLATE.read_text(encoding="utf-8")
    assert 'data-size-measurements-card' in template
    assert 'size_measurements.js?v=20261014-measurements' in template
    assert all(label in template for label in ("人体围度", "衣物成品尺寸", "衣物平铺尺寸"))
    assert 'X-CSRF-Token' in source and 'Idempotency-Key' in source
    assert 'pending ||= {body:' in source
    assert 'fetch(path' in source and 'window.location' not in source
    assert '无法确认保存结果' in source and 'revision_conflict' in source
