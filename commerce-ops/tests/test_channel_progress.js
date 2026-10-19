import test from "node:test";
import assert from "node:assert/strict";
import { groupedPublicationIssues, latestPublicationRows, recoveryErrorText } from "../src/commerce_ops/web/static/js/channel_progress.js";

const row = (id, { status = "failed", message = "", errorCode = "category_invalid", canResubmit = false,
  canReconcile = false, createdAt = "2026-01-01T00:00:00Z", resubmits = null } = {}) => ({
  role: "publish",
  saleItem: `Item ${id}`,
  submission: {
    submission_id: id, listing_key: `listing-${id}`, channel_account_key: "account-1", created_at: createdAt,
    resubmits_submission_id: resubmits, status,
    recovery: { can_resubmit: canResubmit, can_reconcile: canReconcile },
    latest_send_attempt: {
      error_code: errorCode,
      validation_errors: message ? [{ type: "category", message }] : [],
    },
  },
});

test("latest progress counts a resubmission child once per listing", () => {
  const rows = latestPublicationRows([
    { ...row("old"), submission: { ...row("old").submission, status: "failed" } },
    { ...row("new", { status: "queued", createdAt: "2026-01-02T00:00:00Z", resubmits: "old" }) },
  ]);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].publish.submission.submission_id, "new");
});

test("same safe cause groups items while retaining each exact row", () => {
  const issues = groupedPublicationIssues([
    { publish: row("one", { message: "SKU-ONE has an invalid category" }) },
    { publish: row("two", { message: "SKU-TWO has an invalid category" }) },
  ], (item) => item.submission.status);
  assert.equal(issues.length, 1);
  assert.equal(issues[0].rows.length, 2);
  assert.equal(issues[0].groupedByStableCause, true);
});

test("state and server recovery eligibility stay distinct in grouped causes", () => {
  const issues = groupedPublicationIssues([
    { publish: row("failed", { status: "failed", canResubmit: true }) },
    { publish: row("blocked", { status: "unknown", canReconcile: true }) },
    { publish: row("no-retry", { status: "failed", canResubmit: false }) },
  ], (item) => item.submission.status);
  assert.equal(issues.length, 3);
});

test("free-form messages without stable cause codes are never merged", () => {
  const first = row("one", { errorCode: "", message: "same-looking explanation" });
  const second = row("two", { errorCode: "", message: "same-looking explanation" });
  first.submission.latest_send_attempt.validation_errors = [{ message: "same-looking explanation" }];
  second.submission.latest_send_attempt.validation_errors = [{ message: "same-looking explanation" }];
  const issues = groupedPublicationIssues([
    { publish: first },
    { publish: second },
  ], (item) => item.submission.status);
  assert.equal(issues.length, 2);
  assert.ok(issues.every((issue) => issue.groupedByStableCause === false));
});

test("recovery errors distinguish write gate and request checks from permissions", () => {
  assert.match(recoveryErrorText({code:"forbidden",reason:"maintenance_read_only"}), /维护只读/);
  assert.match(recoveryErrorText({code:"forbidden",reason:"origin_mismatch"}), /来源地址/);
  assert.match(recoveryErrorText({code:"forbidden",reason:"publish_required"}), /缺少/);
  assert.doesNotMatch(recoveryErrorText({code:"forbidden",reason:"unexpected"}), /无权读取/);
  assert.equal(recoveryErrorText({reason:"csrf_refreshed",message:"请再次点击"}), "请再次点击");
});
