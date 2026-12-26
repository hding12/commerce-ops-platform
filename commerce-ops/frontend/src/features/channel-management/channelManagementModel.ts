import type { RecordValue } from "./channelManagementApi";

export const asRecord = (value: unknown): RecordValue => value && typeof value === "object" && !Array.isArray(value) ? value as RecordValue : {};
export const asRows = (value: unknown): RecordValue[] => Array.isArray(value) ? value.filter((item): item is RecordValue => !!item && typeof item === "object" && !Array.isArray(item)) : [];
export const text = (value: unknown, fallback = "—") => typeof value === "string" && value.trim() ? value : fallback;
const normalizedRole = (value: unknown) => typeof value === "string" ? value.trim().toLowerCase() : "";
export const roleCanWrite = (value: unknown) => ["editor", "publisher", "admin"].includes(normalizedRole(value));
export const roleCanPublish = (value: unknown) => ["publisher", "admin"].includes(normalizedRole(value));
export const dateText = (value: unknown) => {
  if (typeof value !== "string" || !value) return "时间未知";
  const date = new Date(value); return Number.isNaN(date.getTime()) ? "时间未知" : date.toLocaleString("zh-CN");
};
export const channelLabel = (value: unknown) => ({ mercado_libre: "Mercado Libre", paris: "Paris" }[String(value)] || text(value));
export const accountStatusLabel = (value: unknown) => ({ enabled: "启用", disabled: "停用" }[String(value)] || "状态未知");
export const listingModeLabel = (value: unknown) => ({ single: "单品", uniform: "统一变体", fixed_bundle: "固定组合", variation: "变体" }[String(value)] || text(value));
export const stateLabel = (value: unknown) => ({
  enabled: "已启用", disabled: "已停用", draft: "草稿", confirmed: "已确认", blocked_price_changed: "售价已变化 · 需新草稿",
  canceled: "已取消", partially_canceled: "部分取消", active: "活动中", stopping: "下架处理中", succeeded: "成功",
  queued: "排队中", sending: "发送中", reconciling: "对账中", blocked: "阻断", unknown: "结果未知", failed: "失败",
  needs_review: "需要人工复核", pending: "等待中", running: "运行中", completed: "完成", canceled_job: "已取消",
}[String(value)] || text(value, "状态未知"));
export const stateTone = (value: unknown) => {
  if (["succeeded", "active", "enabled", "confirmed"].includes(String(value))) return "good";
  if (["blocked", "unknown", "needs_review", "stopping", "blocked_price_changed"].includes(String(value))) return "warn";
  if (["failed"].includes(String(value))) return "bad";
  return "neutral";
};
export function accountCheck(checkValue: unknown) {
  const check = asRecord(checkValue);
  if (Object.keys(check).length === 0) return { label: "无检查记录", tone: "neutral", expires: "" };
  if (check.ok === true && check.authorized !== false) return { label: "凭证授权正常", tone: "good", expires: text(check.credential_expires_at, "") };
  if (check.ok === true) return { label: "未授权（凭证无效）", tone: "warn", expires: text(check.credential_expires_at, "") };
  return { label: "轻量授权检查失败", tone: "bad", expires: text(check.credential_expires_at, "") };
}
export function submissionActions(statusValue: unknown, role: string, recoveryValue: unknown) {
  const status = String(statusValue || ""); const recovery = asRecord(recoveryValue);
  const publisher = role === "publisher" || role === "admin";
  const actions: Array<{ action: string; label: string; reason?: boolean }> = [];
  if (["confirmed", "queued"].includes(status) && publisher) actions.push({ action: "cancel", label: "取消", reason: true });
  if (status === "blocked" && publisher) actions.push({ action: "requeue", label: "重新检查并执行" }, { action: "cancel", label: "取消", reason: true });
  if (["failed", "needs_review"].includes(status) && publisher && recovery.can_resubmit === true) actions.push({ action: "resubmit", label: "重新提交（生成新记录）" });
  if (status === "failed" && recovery.can_reconcile === true) actions.push({ action: "reconcile", label: "发起只读对账" });
  if (status === "unknown") actions.push({ action: "reconcile", label: "发起只读对账" });
  return actions;
}
export function accountStats(data: RecordValue) {
  const plans = asRows(data.plans), listings = asRows(data.listings), submissions = asRows(data.submissions), jobs = asRows(data.jobs);
  return {
    drafts: plans.filter((item) => item.status === "draft").length,
    confirmed: plans.filter((item) => item.status === "confirmed").length,
    active: listings.filter((item) => item.lifecycle_status === "active" && (!item.observation || (asRecord(item.observation).status === "active" && !asRecord(item.observation).stale))).length,
    pending: submissions.filter((item) => ["queued", "blocked", "sending", "unknown", "reconciling", "needs_review", "failed"].includes(String(item.status))).length + listings.filter((item) => item.lifecycle_status === "stopping").length,
    jobs: jobs.filter((item) => ["pending", "running"].includes(String(item.status))).length,
  };
}
export function snapshotEntries(snapshotValue: unknown) {
  const values = asRecord(asRecord(snapshotValue).values);
  return Object.entries(values).filter(([key]) => !key.startsWith("moderation."));
}
export function moderationRows(snapshotValue: unknown) {
  const values = asRecord(asRecord(snapshotValue).values);
  const count = Number.isInteger(values["moderation.count"]) ? Math.max(0, Math.min(5, Number(values["moderation.count"]))) : 0;
  return Array.from({ length: count }, (_, index) => ({
    code: values[`moderation.${index}.code`], reason: values[`moderation.${index}.reason`],
    remedy: values[`moderation.${index}.remedy`], evidenceCount: values[`moderation.${index}.evidence_count`],
  })).filter((row) => row.code || row.reason || row.remedy || row.evidenceCount);
}
export function pendingDescription(status: unknown) {
  return ({
    queued: "等待后台执行；发布者可在领取前取消。", blocked: "发送前门禁未通过；核对阻断原因后再由发布者重新检查。",
    sending: "渠道请求执行中。", unknown: "结果未知，禁止自动重发；先发起只读对账。", reconciling: "只读对账执行中。",
    needs_review: "对账仍无法确认状态，需人工核对渠道后台。", failed: "执行失败；按服务端恢复资格显示允许动作。",
  } as Record<string, string>)[String(status)] || "需关注的本地状态。";
}
export function attemptDiagnostics(attemptValue: unknown) {
  const attempt = asRecord(attemptValue); const result: string[] = [];
  if (Number.isInteger(attempt.http_status) && Number(attempt.http_status) >= 100 && Number(attempt.http_status) <= 599) result.push(`HTTP ${attempt.http_status}`);
  for (const [label, value] of [["开始", attempt.started_at], ["结束", attempt.finished_at]] as const) {
    if (typeof value === "string" && Number.isFinite(Date.parse(value))) result.push(`${label} ${dateText(value)}`);
  }
  const codes = [attempt.error_code, ...(Array.isArray(attempt.cause_codes) ? attempt.cause_codes.slice(0, 8) : [])]
    .filter((value): value is string => typeof value === "string" && /^[A-Za-z0-9_.-]{1,160}$/.test(value));
  if (codes.length) result.push(`错误代码 ${codes.join("、")}`);
  if (typeof attempt.uncertain_reason === "string" && attempt.uncertain_reason.length <= 200) result.push(`待确认原因 ${attempt.uncertain_reason}`);
  if (typeof attempt.validation_message === "string" && attempt.validation_message.trim()) result.push(`渠道校验：${attempt.validation_message.trim().slice(0, 240)}`);
  const fields = [...new Set((Array.isArray(attempt.validation_fields) ? attempt.validation_fields : []).filter((field): field is string => typeof field === "string" && Boolean(field.trim())).map((field) => field.trim().slice(0, 80)))].slice(0, 8);
  if (fields.length) result.push(`校验字段：${fields.join("、")}`.slice(0, 240));
  for (const row of Array.isArray(attempt.validation_errors) ? attempt.validation_errors.slice(0, 8) : []) {
    const error = asRecord(row); const parts = [error.sku_seller, error.type, error.message].filter((part): part is string => typeof part === "string" && !!part.trim()).map((part) => part.trim().slice(0, 160));
    if (parts.length) result.push(`字段校验：${parts.join(" · ")}`.slice(0, 240));
  }
  return result.slice(0, 10);
}
