export type PendingRecoveryIntent = { actor: string; planId: string; action: string; targetId: string; body: Record<string, unknown>; key: string };

export function recoveryStorageKey(actor: string, planId: string, action: string, targetId = ""): string {
  return `commerce-ops:publish-recovery-action:v1:${encodeURIComponent(actor)}:${encodeURIComponent(planId)}:${action}:${encodeURIComponent(targetId)}`;
}

export function recoveryActions(status: string, recovery: Record<string, unknown> | undefined, role: string): Array<"reconcile" | "resubmit" | "requeue"> {
  const normalized = role.trim().toLowerCase();
  const canPublish = normalized === "publisher" || normalized === "admin";
  const canSync = ["viewer", "editor", "publisher", "admin"].includes(normalized);
  if (status === "failed") return [
    ...(canPublish && recovery?.can_resubmit === true ? ["resubmit" as const] : []),
    ...(canSync && recovery?.can_reconcile === true ? ["reconcile" as const] : []),
  ];
  if (status === "needs_review") return canPublish && recovery?.can_resubmit === true ? ["resubmit"] : [];
  if (status === "unknown") return canSync ? ["reconcile"] : [];
  if (status === "blocked") return canPublish ? ["requeue"] : [];
  return [];
}

export function causeOf(submission: Record<string, unknown>): { key: string; label: string; historicalCategoryRejection: boolean } {
  const attemptValue = submission.latest_send_attempt || submission.latest_attempt;
  const attempt = attemptValue && typeof attemptValue === "object" ? attemptValue as Record<string, unknown> : {};
  const errors = Array.isArray(attempt.validation_errors) ? attempt.validation_errors : [];
  const firstError = errors.find((row) => row && typeof row === "object") as Record<string, unknown> | undefined;
  const code = Array.isArray(attempt.cause_codes) && typeof attempt.cause_codes[0] === "string"
    ? attempt.cause_codes[0] : typeof attempt.error_code === "string" ? attempt.error_code : "";
  const message = typeof firstError?.message === "string" ? firstError.message
    : typeof attempt.validation_message === "string" ? attempt.validation_message : "";
  const type = typeof firstError?.type === "string" ? firstError.type : code;
  const category = /categor|category|family|类目/i.test(`${type} ${code} ${message}`);
  return { key: [type, code, message].filter(Boolean).join("|") || String(submission.status || "unknown"),
    label: message || code || String(submission.status || "需要核对"), historicalCategoryRejection: category };
}
