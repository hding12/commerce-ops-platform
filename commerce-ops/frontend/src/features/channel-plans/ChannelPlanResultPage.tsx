import { useEffect, useRef, useState } from "react";
import { z } from "zod";
import { Link, useParams } from "react-router-dom";
import { ApiError, apiRequest } from "../../shared/api/client";
import type { PlanResult, PlanSubmissionGroup } from "./planResultSchema";
import { usePlanResult } from "./planResultQuery";
import { ChannelRecoverySection } from "../channel-recovery/ChannelRecoverySection";

const planStatusLabels: Record<string, string> = {
  draft: "草稿",
  confirmed: "已确认",
  blocked_price_changed: "因价格变化而阻断",
  partially_canceled: "部分取消",
  canceled: "已取消",
};

const submissionStatusLabels: Record<string, string> = {
  draft: "草稿",
  confirmed: "已确认，等待处理",
  queued: "排队中",
  blocked: "已阻断",
  sending: "发送中",
  succeeded: "任务已成功处理",
  failed: "失败/阻断",
  unknown: "结果待核对",
  reconciling: "正在核对",
  needs_review: "需要人工核对",
  canceled: "已取消",
};
const jobStatusLabels: Record<string, string> = {
  pending: "后台任务排队中", running: "后台任务执行中", succeeded: "后台任务已完成",
  failed: "后台任务失败", unknown: "后台任务结果未知", canceled: "后台任务已取消",
};

const activeCreateStatuses = new Set(["confirmed", "queued", "sending", "reconciling"]);
const failedStatuses = new Set(["failed", "blocked"]);
const reviewStatuses = new Set(["unknown", "needs_review"]);
const descriptionSchema = "mercado.item-description.v1";

function readableStatus(status: string, labels: Record<string, string>): string {
  return labels[status] ?? `未知状态（${status}）`;
}

function formatTime(value: string | undefined): string {
  if (!value) return "时间未提供";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "时间无法识别";
  return new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "medium" }).format(parsed);
}

function actorFromMeta(): string {
  return document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() || "anonymous";
}

function pendingCloneStorageKey(actor: string, planId: string): string {
  return `commerce-ops:channel-plan-clone:${encodeURIComponent(actor)}:${encodeURIComponent(planId)}`;
}

function readPendingCloneKey(storageKey: string): string | null {
  try { return sessionStorage.getItem(storageKey); } catch { return null; }
}

function storePendingCloneKey(storageKey: string, key: string): boolean {
  try { sessionStorage.setItem(storageKey, key); return true; } catch { return false; }
}

function clearPendingCloneKey(storageKey: string): void {
  try { sessionStorage.removeItem(storageKey); } catch { /* Idempotency remains safe if cleanup is unavailable. */ }
}

function isDescriptionTask(group: PlanSubmissionGroup): boolean {
  return group.submission.payload.payload_schema_version === descriptionSchema;
}

function saleItemLabel(plan: PlanResult["plan"], group: PlanSubmissionGroup): { label: string; variantKey?: string } {
  const submission = group.submission;
  const saleItem = submission.sale_item?.trim();
  const member = plan.members.find((candidate) => [candidate.sale_identity, candidate.seller_sku, candidate.internal_sku, candidate.variant_key]
    .some((identity) => identity === saleItem)) || plan.members.find((candidate) => [candidate.sale_identity, candidate.seller_sku, candidate.internal_sku]
    .some((identity) => identity === submission.listing_key));
  return {
    label: saleItem || member?.sale_identity || member?.internal_sku || member?.seller_sku || submission.listing_key,
    variantKey: member?.variant_key || undefined,
  };
}

function isCreateGroup(group: PlanSubmissionGroup): boolean {
  return group.submission.operation === "publish" && !isDescriptionTask(group);
}

function needsReconcile(group: PlanSubmissionGroup): boolean {
  return reviewStatuses.has(group.submission.status) || group.submission.recovery?.can_reconcile === true;
}

function statusLabel(group: PlanSubmissionGroup): string {
  if (group.submission.status === "failed" && needsReconcile(group)) return "失败记录仍需核对";
  return readableStatus(group.submission.status, submissionStatusLabels);
}

function failureDescriptor(group: PlanSubmissionGroup): { key: string; label: string } {
  const attempt = group.submission.latest_attempt;
  const validation = attempt?.validation_errors?.find((error) => error.message || error.type);
  if (validation) {
    const label = [validation.type, validation.message].filter(Boolean).join("：");
    return { key: `validation:${validation.type || ""}:${validation.message || ""}`, label };
  }
  const code = attempt?.cause_codes?.[0] || (attempt?.error_code && !/^http_\d+$/i.test(attempt.error_code) ? attempt.error_code : undefined);
  if (code) return { key: `code:${code}`, label: attempt?.validation_message || code };
  if (attempt?.validation_message) return { key: `message:${attempt.validation_message}`, label: attempt.validation_message };
  return {
    key: `status:${group.submission.status}`,
    label: readableStatus(group.submission.status, submissionStatusLabels),
  };
}

function groupFailures(groups: PlanSubmissionGroup[]) {
  const byCause = new Map<string, { label: string; groups: PlanSubmissionGroup[] }>();
  for (const group of groups.filter(({ submission }) =>
    failedStatuses.has(submission.status) || reviewStatuses.has(submission.status))) {
    const descriptor = failureDescriptor(group);
    const existing = byCause.get(descriptor.key);
    if (existing) existing.groups.push(group);
    else byCause.set(descriptor.key, { label: descriptor.label, groups: [group] });
  }
  return [...byCause.entries()].map(([key, value]) => ({ key, ...value }));
}

function attemptTime(group: PlanSubmissionGroup): string | undefined {
  const attempt = group.submission.latest_attempt;
  return attempt?.finished_at || attempt?.started_at || undefined;
}

function DiagnosticDetails({ group }: { group: PlanSubmissionGroup }) {
  const { latest_attempt: attempt, attempt_count: attemptCount } = group.submission;
  return (
    <details className="plan-diagnostic">
      <summary>执行诊断与最近尝试</summary>
      <dl className="plan-diagnostic-list">
        <div><dt>最近尝试</dt><dd>{attempt ? `第 ${attempt.sequence} 次 · ${attempt.kind} · ${attempt.outcome}` : "暂无执行尝试"}</dd></div>
        <div><dt>尝试次数</dt><dd>{attemptCount}</dd></div>
        {attempt?.error_code && <div><dt>错误代码</dt><dd><code>{attempt.error_code}</code></dd></div>}
        {attempt?.http_status && <div><dt>HTTP 状态</dt><dd>{attempt.http_status}</dd></div>}
        {attempt?.validation_message && <div><dt>安全校验说明</dt><dd>{attempt.validation_message}</dd></div>}
        {!!attempt?.validation_errors?.length && <div><dt>渠道校验错误</dt><dd><ul>{attempt.validation_errors.map((error, index) => <li key={`${error.type || "error"}-${index}`}>{[error.type, error.sku_seller, error.message].filter(Boolean).join("：")}</li>)}</ul></dd></div>}
        {!!attempt?.cause_codes?.length && <div><dt>原因代码</dt><dd>{attempt.cause_codes.map((code) => <code key={code}>{code}</code>)}</dd></div>}
        {!!attempt?.validation_fields?.length && <div><dt>相关字段</dt><dd>{attempt.validation_fields.map((field) => <code key={field}>{field}</code>)}</dd></div>}
        {attempt && <div><dt>最近尝试时间</dt><dd>{formatTime(attemptTime(group))}</dd></div>}
        {group.submission.scheduler_reason && <div><dt>排程说明</dt><dd>{group.submission.scheduler_reason}</dd></div>}
        <div><dt>关联任务</dt><dd>{group.jobs.length ? group.jobs.map((job) => `${job.job_id}：${readableStatus(job.status, jobStatusLabels)}`).join("；") : "暂无后台任务记录"}</dd></div>
      </dl>
    </details>
  );
}

function TaskTable({ plan, groups, label }: { plan: PlanResult["plan"]; groups: PlanSubmissionGroup[]; label: string }) {
  if (!groups.length) return <p className="plan-muted">{label}：暂无记录。</p>;
  return (
    <div className="plan-table-scroll" role="region" aria-label={label} tabIndex={0}>
      <table className="plan-task-table">
        <thead><tr><th scope="col">SKU / 销售项</th><th scope="col">阶段</th><th scope="col">最近结果</th><th scope="col">更新时间</th></tr></thead>
        <tbody>{groups.map((group) => {
          const submission = group.submission;
          const identity = saleItemLabel(plan, group);
          return (
            <tr key={submission.submission_id}>
              <th scope="row">
                <span className="plan-sale-identity">{identity.label}</span>
                {identity.variantKey && <small>款式/规格键：{identity.variantKey}</small>}
                {identity.label === submission.listing_key && <small>Listing Key</small>}
                <small>{submission.listing_key}</small>
              </th>
              <td><span className={`plan-status plan-status-${submission.status}`}>{statusLabel(group)}</span>{group.jobs.some(({ status }) => status === "pending" || status === "running") && <small>{group.jobs.filter(({ status }) => status === "pending" || status === "running").map(({ status }) => readableStatus(status, jobStatusLabels)).join("、")}</small>}</td>
              <td>
                {submission.status === "succeeded"
                  ? (isCreateGroup(group) ? "远端创建成功；审核状态尚未查询" : isDescriptionTask(group) ? "描述更新请求已成功处理" : "渠道任务已成功处理")
                  : submission.latest_attempt?.validation_message || submission.latest_attempt?.validation_errors?.map((error) => error.message || error.type).filter(Boolean).join("；") || submission.latest_attempt?.cause_codes?.[0] || submission.latest_attempt?.error_code || "尚无最近结果说明"}
                <DiagnosticDetails group={group} />
              </td>
              <td>{formatTime(attemptTime(group) || submission.updated_at || submission.created_at)}</td>
            </tr>
          );
        })}</tbody>
      </table>
    </div>
  );
}

function FailureGroups({ groups, plan }: { groups: PlanSubmissionGroup[]; plan: PlanResult["plan"] }) {
  const failures = groupFailures(groups);
  if (!failures.length) return <p className="plan-muted">当前没有失败或待核对的发布任务。</p>;
  return (
    <div className="plan-failure-groups">
      {failures.map((failure) => (
        <details className="plan-failure-group" key={failure.key}>
          <summary><span>{failure.label}</span><strong>{failure.groups.length} 项</strong></summary>
          <ul>{failure.groups.map((group) => (
            <li key={group.submission.submission_id}>
              <span>{saleItemLabel(plan, group).label}</span>
              <span>{statusLabel(group)}{needsReconcile(group) && " · 需核对"}</span>
            </li>
          ))}</ul>
        </details>
      ))}
    </div>
  );
}

function CloneBlockedPlan({ plan, disabled }: { plan: PlanResult["plan"]; disabled: boolean }) {
  const inFlight = useRef(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const storageKey = pendingCloneStorageKey(actorFromMeta(), plan.plan_id);
  const [key, setKey] = useState<string | null>(() => readPendingCloneKey(storageKey));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(() => key
    ? "此前的克隆请求结果待核对；再次操作会复用同一请求键，不会新建另一份草稿。"
    : null);
  const [newPlanId, setNewPlanId] = useState<string | null>(null);
  const [uncertain, setUncertain] = useState(Boolean(key));
  const role = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase();
  const capability = document.querySelector<HTMLMetaElement>('meta[name="app-can-publish"]')?.content;
  const allowed = ["publisher", "admin"].includes(role ?? "") && (capability === undefined || capability === "1");
  if (plan.status !== "blocked_price_changed") return null;

  const editHref = (id: string) => `/channel/plans/${encodeURIComponent(id)}?clone_of_plan_id=${encodeURIComponent(plan.plan_id)}`;

  async function clone() {
    if (!allowed || disabled || inFlight.current || newPlanId) return;
    const idempotencyKey = key ?? crypto.randomUUID();
    if (!storePendingCloneKey(storageKey, idempotencyKey)) {
      setKey(null);
      setError("浏览器无法保存克隆请求状态，本次未发送。请检查浏览器会话存储后重试。");
      return;
    }
    setKey(idempotencyKey);
    inFlight.current = true;
    setBusy(true);
    setError(null);
    try {
      const response = await apiRequest("/api/v1/channel/plans", {
        method: "POST", body: { clone_of_plan_id: plan.plan_id }, idempotencyKey,
        schema: z.object({ data: z.object({ plan: z.object({
          plan_id: z.string().trim().min(1), status: z.literal("draft"),
          product_key: z.literal(plan.product_key), channel_account_key: z.literal(plan.channel_account_key),
        }) }) }),
      });
      const id = response.data.plan.plan_id;
      if (id === plan.plan_id) throw new Error("invalid clone identity");
      if (!mounted.current) return;
      clearPendingCloneKey(storageKey);
      setKey(null);
      setUncertain(false);
      setNewPlanId(id);
      window.location.assign(editHref(id));
    } catch (cause) {
      const ambiguous = !(cause instanceof ApiError) || cause.status === undefined || cause.status >= 500 || cause.code === "invalid_response";
      setUncertain(ambiguous);
      if (!ambiguous) {
        clearPendingCloneKey(storageKey);
        setKey(null);
      }
      setError(ambiguous ? "克隆结果尚未确认，请先在计划列表核对，勿再次创建。来源计划保持不变。" : cause.message);
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  return <section className="card" aria-label="价格阻断处理">
    <h2 className="h-card">克隆价格阻断计划</h2>
    <p>原计划保持冻结，不会重试或发布。新草稿会沿用原计划成员、售价和数量；请逐项核对当前值，必要时修改后再确认。</p>
    <p>来源计划：<code>{plan.plan_id}</code></p>
    {allowed ? <button type="button" disabled={disabled || busy || Boolean(newPlanId)} onClick={() => void clone()}>{busy ? "正在克隆…" : uncertain ? "用同一请求核对克隆结果" : "克隆为新草稿并编辑"}</button> : <p>仅 Publisher 或 Admin 可克隆此计划。</p>}
    {error && <p role="alert">{error}</p>}
    {newPlanId && <p role="status">已从 {plan.plan_id} 创建新草稿。<a href={editHref(newPlanId)}>打开新草稿并编辑</a></p>}
  </section>;
}

function ResultContent({ result }: { result: PlanResult }) {
  const { plan } = result;
  const groups = result.progress?.submissions ?? [];
  const createGroups = groups.filter(isCreateGroup);
  const descriptionGroups = groups.filter(isDescriptionTask);
  const otherGroups = groups.filter((group) => !isCreateGroup(group) && !isDescriptionTask(group));
  const succeeded = createGroups.filter(({ submission }) => submission.status === "succeeded").length;
  const failed = createGroups.filter(({ submission }) => failedStatuses.has(submission.status) && !submission.recovery?.can_reconcile).length;
  const review = createGroups.filter(needsReconcile).length;
  const active = createGroups.filter(({ submission, jobs }) =>
    activeCreateStatuses.has(submission.status) || jobs.some(({ status }) => ["pending", "running"].includes(status)),
  ).length;
  const unknown = createGroups.filter(({ submission }) =>
    ![...activeCreateStatuses, ...failedStatuses, ...reviewStatuses, "succeeded", "canceled", "draft"].includes(submission.status),
  ).length;

  return (
    <>
      <section className="card plan-overview" aria-labelledby="plan-title">
        <div className="plan-heading-row">
          <div>
            <p className="plan-eyebrow">只读发布结果</p>
            <h1 id="plan-title">{plan.content.title}</h1>
          </div>
          <span className="plan-status">{readableStatus(plan.status, planStatusLabels)}</span>
        </div>
        <dl className="plan-meta-grid">
          <div><dt>店铺账号</dt><dd>{plan.channel_account_key}</dd></div>
          <div><dt>商品键</dt><dd>{plan.product_key}</dd></div>
          <div><dt>渠道</dt><dd>{plan.channel}</dd></div>
          <div><dt>计划 ID</dt><dd><code>{plan.plan_id}</code></dd></div>
          <div><dt>计划更新时间</dt><dd>{formatTime(plan.updated_at)}</dd></div>
          <div><dt>计划 SKU / 销售项</dt><dd>{plan.members.length}</dd></div>
        </dl>
      </section>

      <section className="card" aria-labelledby="progress-title">
        <h2 className="h-card" id="progress-title">发布创建进度</h2>
        <p className="plan-progress-note">“远端创建成功”只表示渠道接受了创建请求；本页没有查询审核状态，也不代表已上架。</p>
        <div className="plan-progress-stats" aria-live="polite">
          <div><strong>{createGroups.length}</strong><span>发布任务</span></div>
          <div><strong>{succeeded}</strong><span>远端创建成功</span></div>
          <div><strong>{failed}</strong><span>失败/阻断</span></div>
          <div><strong>{review}</strong><span>待核对</span></div>
          <div><strong>{active}</strong><span>处理中</span></div>
        </div>
        {unknown > 0 && <p className="plan-unknown-note">另有 {unknown} 项返回了本页面不认识的状态，已按未知状态显示，未计为成功。</p>}
        <p className="plan-muted">后台更新时间以每行记录为准；浏览器会在任务仍处理中时每 15 秒只读刷新。</p>
      </section>

      <section className="card" aria-labelledby="failure-title">
        <h2 className="h-card" id="failure-title">共同失败原因与待核对项</h2>
        <FailureGroups groups={createGroups} plan={plan} />
      </section>

      <section className="card" aria-labelledby="tasks-title">
        <h2 className="h-card" id="tasks-title">逐项发布任务</h2>
        <TaskTable plan={plan} groups={createGroups} label="逐项发布任务" />
      </section>

      {descriptionGroups.length > 0 && <section className="card" aria-labelledby="description-title">
        <h2 className="h-card" id="description-title">描述补写任务（独立流程）</h2>
        <p className="plan-muted">描述补写与商品创建分开记录；其失败不计入发布创建失败。</p>
        <TaskTable plan={plan} groups={descriptionGroups} label="描述补写任务" />
      </section>}

      {otherGroups.length > 0 && <section className="card" aria-labelledby="other-title">
        <h2 className="h-card" id="other-title">其他渠道任务</h2>
        <TaskTable plan={plan} groups={otherGroups} label="其他渠道任务" />
      </section>}
    </>
  );
}

export function ChannelPlanResultPage() {
  const { planId = "" } = useParams();
  const query = usePlanResult(planId, actorFromMeta());
  const authFailure = query.error instanceof ApiError && (
    ["unauthorized", "forbidden"].includes(query.error.code) || query.error.status === 401 || query.error.status === 403
  );
  const result = authFailure ? undefined : query.data?.data;
  const legacyHref = `/channel/plans/${encodeURIComponent(planId)}`;
  const queryMessage = query.error instanceof Error ? query.error.message : "计划暂时无法读取，请回到旧版计划页核对。";

  return (
    <main className="shell main plan-preview-page" id="main" tabIndex={-1}>
      <div className="plan-page-toolbar">
        <Link to="/">返回预览首页</Link>
        <div>
          {result && <Link to={`/channel/accounts/${encodeURIComponent(result.plan.channel_account_key)}`}>返回该账号任务</Link>}
          <a className="plan-legacy-link" href={legacyHref}>返回旧版同计划页面</a>
          <button type="button" onClick={() => void query.refetch()} disabled={query.isFetching}>
            {query.isFetching ? "正在刷新…" : "手动刷新状态"}
          </button>
        </div>
      </div>
      {query.isPending && <section className="card" role="status">正在读取计划结果…</section>}
      {query.isError && !result && <section className="card"><h1>计划结果暂时无法读取</h1><p role="alert">{queryMessage}</p><p>此页面只读，不会自动重试；可手动刷新或返回旧版计划页处理。</p></section>}
      {query.isError && result && <section className="plan-stale-notice" role="alert">
        状态暂未更新。以下是最近一次成功读取的历史结果；查询失败后已停止自动轮询，请手动刷新核对。
        <span>最近成功读取：{formatTime(new Date(query.dataUpdatedAt).toISOString())}</span>
      </section>}
      {result && <><ResultContent result={result} />{result.plan.channel === "paris" && <ChannelRecoverySection planId={result.plan.plan_id} accountKey={result.plan.channel_account_key} productKey={result.plan.product_key} disabled={query.isError || query.isFetching} />}<CloneBlockedPlan key={`${actorFromMeta()}:${planId}`} plan={result.plan} disabled={query.isError || query.isFetching} /></>}
      {query.isFetching && result && <p className="plan-refreshing" role="status">正在只读更新计划状态…</p>}
      <p className="plan-footer-note">本页可将价格阻断计划克隆为新草稿，不会发布或重试原计划。其他失败任务请使用旧版同计划页面处理。</p>
    </main>
  );
}
