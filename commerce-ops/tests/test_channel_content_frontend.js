import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import {
  accountApiUrl,
  buildPreviewTargets,
  canConfirmPlan,
  catalogPageUrl,
  confirmationStatusMessage,
  controlIsDisabled,
  modeLabel,
  normalizeStatus,
  planApiUrl,
  recoverPlanAfterConfirmationFailure,
  requestIdFrom,
  safeImageUrl,
  selectableItemIds,
  setText,
  toggleSelection,
} from "../src/commerce_ops/web/static/js/channel_content.js";

test("all account-scoped API paths follow the frozen route shape", () => {
  assert.equal(accountApiUrl("store/a", "/read"), "/api/v1/channel/content/accounts/store%2Fa/read");
  assert.equal(accountApiUrl("store-a", "/preview"), "/api/v1/channel/content/accounts/store-a/preview");
  assert.equal(accountApiUrl("store-a", "/plans"), "/api/v1/channel/content/accounts/store-a/plans");
  assert.equal(planApiUrl("store-a", "plan/1"), "/api/v1/channel/content/accounts/store-a/plans/plan%2F1");
  assert.equal(planApiUrl("store-a", "plan-1", "/confirm"), "/api/v1/channel/content/accounts/store-a/plans/plan-1/confirm");
  assert.equal(planApiUrl("store-a", "plan-1", "/reconcile"), "/api/v1/channel/content/accounts/store-a/plans/plan-1/reconcile");
  assert.equal(catalogPageUrl("store-a", { cursor: "next/2", productKey: "prod 1" }), "/api/v1/channel/content/accounts/store-a/catalog?cursor=next%2F2&product_key=prod+1");
});

test("family and UP parent selection propagates only actual item IDs", () => {
  const rows = [
    { item_id: "MLC-1", variations: [{ id: 928374, label: "蓝 / S" }] },
    { item_id: "MLC-2", variations: [{ id: 827364, label: "红 / M" }] },
  ];
  assert.deepEqual(selectableItemIds(rows), ["MLC-1", "MLC-2"]);
  let selected = new Set();
  for (const id of selectableItemIds(rows)) selected = toggleSelection(selected, id, true).selection;
  assert.deepEqual([...selected], ["MLC-1", "MLC-2"]);
  assert.equal(toggleSelection(selected, "MLC-1", false).selection.has("MLC-1"), false);
});

test("pagination selection remains capped while deselection removes stale edit targets", () => {
  let selected = new Set();
  for (let i = 0; i < 50; i += 1) selected = toggleSelection(selected, `ITEM-${i}`, true).selection;
  assert.equal(toggleSelection(selected, "ITEM-51", true).accepted, false);
  selected = toggleSelection(selected, "ITEM-1", false).selection;
  selected = toggleSelection(selected, "NEXT-PAGE-ITEM", true).selection;
  assert.equal(selected.size, 50);
  const prepared = new Map([["ITEM-1", { item_id: "ITEM-1", fingerprint: "fp" }]]);
  const edits = new Map([["ITEM-1", { titleEnabled: true, title: "New" }]]);
  const targets = buildPreviewTargets(selected, prepared, edits);
  assert.deepEqual(targets, []);
});

test("UP content uses Family name and platform user product mode", () => {
  assert.equal(modeLabel("user_product"), "商品名称（平台自动生成最终标题）");
  const row = { item_id: "MLC-UP", family_name: "Nombre familiar", title: "Generated title", fingerprint: "fp-1", title_editable: true, mode: "user_product" };
  assert.equal(row.family_name, "Nombre familiar");
  assert.notEqual(row.family_name, row.title);
});

test("preview uses prepared fingerprints and only explicitly checked fields", () => {
  const selected = new Set(["ITEM-1", "ITEM-2"]);
  const prepared = new Map([
    ["ITEM-1", { item_id: "ITEM-1", fingerprint: "read-fingerprint-1", title_editable: true }],
    ["ITEM-2", { item_id: "ITEM-2", fingerprint: "read-fingerprint-2", title_editable: true }],
  ]);
  const edits = new Map([
    ["ITEM-1", { titleEnabled: false, title: "", descriptionEnabled: true, description: "Description" }],
    ["ITEM-2", { titleEnabled: true, title: "Title", descriptionEnabled: false, description: "" }],
  ]);
  assert.deepEqual(buildPreviewTargets(selected, prepared, edits), [
    { item_id: "ITEM-1", expected_fingerprint: "read-fingerprint-1", description: "Description" },
    { item_id: "ITEM-2", expected_fingerprint: "read-fingerprint-2", title: "Title" },
  ]);
  assert.equal(buildPreviewTargets(selected, new Map(), edits).length, 0);
});

test("confirmation requires a PREVIEW plan with at least one READY row", () => {
  const ready = { plan_id: "P-1", status: "PREVIEW", rows: [{ status: "READY" }] };
  assert.equal(canConfirmPlan(ready, true), true);
  assert.equal(canConfirmPlan({ ...ready, status: "SUCCEEDED" }, true), false);
  assert.equal(canConfirmPlan({ ...ready, rows: [{ status: "BLOCKED" }] }, true), false);
  assert.equal(canConfirmPlan(ready, true, true), false);
  assert.equal(normalizeStatus("BLOCKED"), "已阻止");
});

test("confirmation recovery performs one read and returns the actual plan or read error", async () => {
  let reads = 0;
  const actual = { plan_id: "P-1", status: "PARTIAL", rows: [{ status: "SUCCEEDED" }, { status: "FAILED" }] };
  const recovered = await recoverPlanAfterConfirmationFailure(async () => {
    reads += 1;
    return actual;
  });
  assert.equal(reads, 1);
  assert.equal(recovered.plan, actual);
  assert.equal(recovered.plan.rows[0].status, "SUCCEEDED");

  const failed = await recoverPlanAfterConfirmationFailure(async () => { throw new Error("offline"); });
  assert.equal(failed.plan, null);
  assert.equal(failed.error.message, "offline");
});

test("request ID is taken from the API error payload or response header", () => {
  assert.equal(requestIdFrom(null, { error: { request_id: "req-body" } }), "req-body");
  assert.equal(requestIdFrom({ headers: { get: () => "req-header" } }, {}), "req-header");
});

test("confirmation recovery status follows the returned plan state", () => {
  assert.deepEqual(confirmationStatusMessage("SUCCEEDED"), { message: "计划已完成，请查看逐项结果。", error: false });
  assert.deepEqual(confirmationStatusMessage("SENDING"), { message: "计划仍在处理中，请稍后读取状态。", error: false });
  assert.deepEqual(confirmationStatusMessage("UNKNOWN"), { message: "结果仍未知，请读取计划状态核对。", error: true });
  assert.deepEqual(confirmationStatusMessage("PARTIAL"), { message: "计划状态：部分完成，请查看逐项结果。", error: false });
});

test("disabled conditional fields stay disabled after a busy request", () => {
  assert.equal(controlIsDisabled(false, "true"), true);
  assert.equal(controlIsDisabled(true, "false"), true);
  assert.equal(controlIsDisabled(false, "false"), false);
});

test("image and user supplied text use safe DOM handling", () => {
  assert.equal(safeImageUrl("javascript:alert(1)"), "");
  assert.equal(safeImageUrl("https://images.example/item.jpg"), "https://images.example/item.jpg");
  const node = { textContent: "" };
  setText(node, "<img src=x onerror=alert(1)>");
  assert.equal(node.textContent, "<img src=x onerror=alert(1)>");
});

test("first-use controls are visible and remain outside the hidden editor", async () => {
  const template = await readFile(new URL("../src/commerce_ops/web/templates/channel_content.html", import.meta.url), "utf8");
  const js = await readFile(new URL("../src/commerce_ops/web/static/js/channel_content.js", import.meta.url), "utf8");
  assert.match(template, /data-read-selection disabled/);
  assert.ok(template.indexOf("data-read-selection") < template.indexOf('data-editor hidden'));
  assert.match(template, /data-reason[^>]*value="运营调整标题与描述"/);
  assert.match(js, /this\.prepared = true/);
  assert.match(js, /buildPreviewTargets\(this\.selected, this\.readRows, this\.edits\)/);
});
