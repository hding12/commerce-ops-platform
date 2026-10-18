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
  for (const item of items) {
    for (const role of ["publish", "description"]) {
      const row = item[role];
      if (!row || !["unknown", "failed"].includes(stateOf(row))) continue;
      const sub = row.submission;
      const attempt = sub.latest_send_attempt || sub.latest_attempt || {};
      // Group only exact stable diagnostics. Do not infer safe retries from HTTP status.
      const details = (attempt.validation_errors || []).map(error => ({
        type: error.type || "", message: error.message || "",
      }));
      const key = JSON.stringify([role, stateOf(row), sub.blocked_reason || "",
        attempt.error_code || "", attempt.cause_codes || [], details]);
      if (!groups.has(key)) groups.set(key, { key, role, status: stateOf(row), rows: [],
        reason: sub.blocked_reason || (details[0]?.message) || attempt.error_code || "请查看诊断详情",
      });
      groups.get(key).rows.push(row);
    }
  }
  return [...groups.values()];
}
