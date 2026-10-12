import test from "node:test";
import assert from "node:assert/strict";

globalThis.document = { querySelector: () => null };
const { createSubmissionKey, catalogIsComplete } = await import("../src/commerce_ops/web/static/js/promotions.js");

test("catalog completion follows the final page and rejects any page error", () => {
  assert.equal(catalogIsComplete(true, false), true);
  assert.equal(catalogIsComplete(false, false), false);
  assert.equal(catalogIsComplete(true, true), false);
});

test("submission keys use UUID v4 secure random fallback without randomUUID", () => {
  const original = globalThis.crypto;
  Object.defineProperty(globalThis, "crypto", { configurable: true, value: {
    getRandomValues(bytes) { bytes.fill(0); return bytes; },
  } });
  try {
    assert.match(createSubmissionKey(), /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-8[0-9a-f]{3}-[0-9a-f]{12}$/);
  } finally {
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: original });
  }
});

test("submission key creation fails when secure random values are unavailable", () => {
  const original = globalThis.crypto;
  Object.defineProperty(globalThis, "crypto", { configurable: true, value: {} });
  try {
    assert.throws(createSubmissionKey, /安全随机数/);
  } finally {
    Object.defineProperty(globalThis, "crypto", { configurable: true, value: original });
  }
});
