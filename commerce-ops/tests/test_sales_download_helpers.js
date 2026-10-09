const assert = require("node:assert/strict");
const { makeIdempotencyKey, scheduleObjectUrlRelease } = require("../src/commerce_ops/web/static/js/sales.js");

const originalCrypto = globalThis.crypto;
try {
  Object.defineProperty(globalThis, "crypto", {
    configurable: true,
    value: {
      getRandomValues(bytes) {
        bytes.forEach((_, index) => { bytes[index] = index + 1; });
        return bytes;
      },
    },
  });
  assert.equal(makeIdempotencyKey(), "sales-label-01020304-0506-4708-890a-0b0c0d0e0f10");

  Object.defineProperty(globalThis, "crypto", {
    configurable: true,
    value: { randomUUID: () => "native-random-uuid" },
  });
  assert.equal(makeIdempotencyKey(), "sales-label-native-random-uuid");
} finally {
  Object.defineProperty(globalThis, "crypto", { configurable: true, value: originalCrypto });
}

const originalSetTimeout = globalThis.setTimeout;
const originalUrl = globalThis.URL;
let scheduled;
let revoked = null;
try {
  globalThis.setTimeout = (callback, delay) => { scheduled = { callback, delay }; };
  globalThis.URL = { revokeObjectURL: (value) => { revoked = value; } };
  scheduleObjectUrlRelease("blob:test-pdf");
  assert.equal(revoked, null);
  assert.equal(scheduled.delay, 1000);
  scheduled.callback();
  assert.equal(revoked, "blob:test-pdf");
} finally {
  globalThis.setTimeout = originalSetTimeout;
  globalThis.URL = originalUrl;
}
