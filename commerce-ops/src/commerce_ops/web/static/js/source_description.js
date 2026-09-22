/* Internal source-description editor for the Product detail page. */
import {createSubmissionKey} from "/static/js/structure_editor.js";

export const SOURCE_DESCRIPTION_PATH = (key) =>
  `/api/v1/products/${encodeURIComponent(key)}/source-description`;

const KNOWN_REJECTION_REASONS = new Set([
  // Validation/input failures, permission/maintenance gates, and CAS errors
  // prove this request was rejected before a revision write.
  "change_reason", "required", "missing", "invalid_type", "too_long", "control_characters",
  "source_description_conflict", "source_description_scope_violation", "revision_conflict",
  "revision_chain_mismatch",
  "product_write_required", "maintenance_read_only", "duplicate_idempotency_key",
  "duplicate_mutation_id",
]);

export function sourceDescriptionError(payload) {
  const reason = payload?.error?.details?.reason || "";
  const messages = {
    change_reason: "请填写修改理由。",
    required: "请填写修改理由。",
    revision_conflict: "商品已被更新，已保留当前输入，请刷新后重试。",
    revision_chain_mismatch: "商品已被更新，已保留当前输入，请获取最新版本后重试。",
    source_description_conflict: "原始描述已被其他人更新，已保留当前输入，请获取最新版本后重试。",
    duplicate_mutation_id: "同一请求键对应了不同内容，请刷新后重试。",
    duplicate_idempotency_key: "操作请求键已被使用，请刷新后重试。",
    maintenance_read_only: "系统暂为只读，请联系管理员开启写入。",
    product_write_required: "当前操作未获授权，请刷新页面后重试。",
  };
  return messages[reason] || "原始描述保存失败，请保留输入并重试。";
}

async function saveSourceDescription(path, body, idempotency) {
  let response;
  try {
    response = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]')?.content || "",
      "Idempotency-Key": idempotency,
    },
    body: JSON.stringify(body),
    });
  } catch {
    const error = new Error("无法确认保存结果，请使用相同内容重试。");
    error.kind = "unknown";
    throw error;
  }
  let payload = null;
  try {
    payload = await response.json();
  } catch {
    const error = new Error("无法确认保存结果，请使用相同内容重试。");
    error.kind = "unknown";
    throw error;
  }
  if (!response.ok || payload?.error) {
    // A structured 4xx error is a known rejection: the server did not write
    // this request, so the editor may accept a new body/key.  5xx and all
    // malformed/non-structured responses remain UNKNOWN and freeze retry.
    const reason = payload?.error?.details?.reason || "";
    const known = response.status >= 400 && response.status < 500
      && payload && typeof payload === "object"
      && payload.error && typeof payload.error === "object"
      && KNOWN_REJECTION_REASONS.has(reason);
    const error = new Error(sourceDescriptionError(payload));
    error.kind = known ? "known" : "unknown";
    error.reason = reason;
    if (!known) {
      error.message = reason === "pending_recovery_required"
        ? "操作正在恢复，请使用相同内容重试。"
        : "无法确认保存结果，请使用相同内容重试。";
    }
    throw error;
  }
  const result = payload?.data;
  if (!result || typeof result.revision_id !== "string" || typeof result.replayed !== "boolean"
      || !(result.source_description === null || typeof result.source_description === "string")) {
    const error = new Error("无法确认保存结果，请使用相同内容重试。");
    error.kind = "unknown";
    throw error;
  }
  return result;
}

export function initSourceDescription() {
  const root = document.querySelector("[data-product-detail]");
  const card = root?.querySelector("[data-source-description-card]");
  if (!root || !card || document.querySelector('meta[name="app-can-write"]')?.content !== "1") return;
  const key = root.dataset.productKey;
  const edit = card.querySelector("[data-source-description-edit]");
  const editor = card.querySelector("[data-source-description-editor]");
  const input = card.querySelector("[data-source-description-input]");
  const reason = card.querySelector("[data-source-description-reason]");
  const text = card.querySelector("[data-source-description-text]");
  const status = card.querySelector("[data-source-description-status]");
  const save = card.querySelector("[data-source-description-save]");
  const cancel = card.querySelector("[data-source-description-cancel]");
  const refresh = card.querySelector("[data-source-description-refresh]");
  if (!key || !edit || !editor || !input || !reason || !text || !status || !save || !cancel || !refresh) return;
  let revisionId = card.dataset.sourceDescriptionRevision || "";
  let busy = false;
  let pending = null;
  const originalText = () => text.classList.contains("is-empty") ? "" : text.textContent || "";
  edit.addEventListener("click", () => {
    input.value = originalText(); reason.value = ""; editor.hidden = false; edit.hidden = true; input.focus();
  });
  cancel.addEventListener("click", () => {
    if (pending) {
      status.textContent = "保存结果未知；请使用相同内容重试，当前请求不会被丢弃。";
      return;
    }
    editor.hidden = true; edit.hidden = false;
  });
  refresh.addEventListener("click", async () => {
    if (pending) {
      status.textContent = "保存结果未知；请使用相同内容重试，获取新版本前不会丢弃当前请求。";
      return;
    }
    try {
      const response = await fetch(SOURCE_DESCRIPTION_PATH(key));
      const payload = await response.json();
      const result = payload?.data;
      if (!response.ok || !result || typeof result.revision_id !== "string"
          || !(result.source_description === null || typeof result.source_description === "string")) throw new Error();
      revisionId = result.revision_id; card.dataset.sourceDescriptionRevision = revisionId;
      refresh.hidden = true; status.textContent = "已获取最新版本；当前输入仍保留，请确认后重试。";
    } catch { status.textContent = "获取最新版本失败，请稍后重试；当前输入仍保留。"; }
  });
  save.addEventListener("click", async () => {
    if (busy) return;
    if (!reason.value.trim()) { status.textContent = "请填写修改理由。"; reason.focus(); return; }
    busy = true; save.disabled = true; cancel.disabled = true; refresh.hidden = true;
    input.readOnly = true; reason.readOnly = true; status.textContent = "正在保存…";
    pending ||= {body: {expected_revision_id: revisionId, source_description: input.value, change_reason: reason.value.trim()}, key: createSubmissionKey()};
    try {
      const result = await saveSourceDescription(SOURCE_DESCRIPTION_PATH(key), pending.body, pending.key);
      revisionId = result.revision_id; card.dataset.sourceDescriptionRevision = revisionId;
      text.textContent = result.source_description || "尚未保存原始描述";
      text.classList.toggle("is-empty", !result.source_description);
      status.textContent = result.replayed ? "已保存（重复请求已安全重放）" : "已保存";
      pending = null; editor.hidden = true; edit.hidden = false;
    } catch (error) {
      status.textContent = error?.message || "保存结果未知，请保留输入并重试。";
      if (error?.kind === "known") {
        // Known 4xx rejection proves this body was not written.  Discard the
        // frozen request so the next click can make a fresh key/body.  A
        // conflict additionally exposes the explicit revision refresh path.
        pending = null;
        if (error.reason === "revision_conflict" || error.reason === "revision_chain_mismatch"
            || error.reason === "source_description_conflict") {
          refresh.hidden = false;
        }
      }
    } finally {
      busy = false;
      save.disabled = false;
      const frozen = pending !== null;
      cancel.disabled = frozen;
      input.readOnly = frozen;
      reason.readOnly = frozen;
    }
  });
}

if (typeof document !== "undefined") {
  document.addEventListener("DOMContentLoaded", initSourceDescription);
}
