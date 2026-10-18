/* Publication units, not job attempts, are the progress denominator. */
export function latestPublicationRows(rows) {
  const all = (Array.isArray(rows) ? rows : []).filter(row => row?.submission?.submission_id);
  const superseded = new Set(all.map(row => row.submission.resubmits_submission_id).filter(Boolean));
  const groups = new Map();
  for (const row of all) {
    const sub = row.submission;
    if (superseded.has(sub.submission_id)) continue;
    const role = row.role || (sub.payload?.payload_schema_version === "mercado.item-description.v1" ? "description" : "publish");
    const key = `${sub.channel_account_key || ""}\0${sub.listing_key || sub.submission_id}`;
    if (!groups.has(key)) groups.set(key, { key, publish: null, description: null });
    const group = groups.get(key);
    const previous = group[role];
    // A late reconciliation of an old attempt must not replace its newer child.
    const order = `${sub.created_at || ""}\0${sub.submission_id}`;
    const previousOrder = previous ? `${previous.submission.created_at || ""}\0${previous.submission.submission_id}` : "";
    if (!previous || order > previousOrder) group[role] = row;
  }
  return [...groups.values()].map(group => ({ ...group,
    name: group.publish?.saleItem || group.publish?.submission?.sale_item
      || group.description?.saleItem || "销售项",
  }));
}

export function groupedPublicationIssues(items, stateOf) {
  const groups = new Map();
  let anonymousSequence = 0;
  for (const item of items) {
    for (const role of ["publish", "description"]) {
      const row = item[role];
      const status = row && stateOf(row);
      if (!row || !["unknown", "failed"].includes(status)) continue;
      const sub = row.submission;
      const attempt = sub.latest_send_attempt || sub.latest_attempt || {};
      // Free-form diagnostics can contain item identities. Group only by stable,
      // machine-readable causes and keep every exact message on its own row.
      const token = (value) => typeof value === "string" && /^[A-Za-z][A-Za-z0-9_.-]{0,159}$/.test(value)
        ? value : "";
      const errorCode = token(attempt.error_code);
      const causeCodes = [...new Set((Array.isArray(attempt.cause_codes) ? attempt.cause_codes : [])
        .map(token).filter(Boolean))].sort();
      const validationTypes = [...new Set((Array.isArray(attempt.validation_errors) ? attempt.validation_errors : [])
        .map((error) => token(error?.type)).filter(Boolean))].sort();
      const httpStatus = Number.isInteger(attempt.http_status) && attempt.http_status >= 400 && attempt.http_status <= 599
        ? attempt.http_status : null;
      const hasStableCause = Boolean(errorCode || causeCodes.length || validationTypes.length || httpStatus);
      const actionEligibility = [sub.recovery?.can_resubmit === true, sub.recovery?.can_reconcile === true];
      const key = hasStableCause
        ? JSON.stringify([role, status, errorCode, causeCodes, validationTypes, httpStatus, actionEligibility])
        : `single:${role}:${status}:${sub.submission_id || anonymousSequence++}`;
      const reason = errorCode || causeCodes.join("、") || validationTypes.join("、")
        || (httpStatus ? `HTTP ${httpStatus}` : "请逐项查看诊断详情");
      if (!groups.has(key)) groups.set(key, { key, role, status, rows: [],
        reason,
        detailHint: !errorCode && causeCodes.length === 0 && validationTypes.length === 0 && httpStatus
          ? "同错误码，具体原因需逐项核对。" : "",
        groupedByStableCause: hasStableCause,
      });
      groups.get(key).rows.push(row);
    }
  }
  return [...groups.values()];
}
