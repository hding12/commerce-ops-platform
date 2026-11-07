import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError } from "../../shared/api/client";
import { getRecoveryPlan, getRecoveryUnits, postRecoveryDraft, postSubmissionAction, type RecoveryPlanData, type RecoveryUnitsData } from "./recoveryApi";
import { causeOf, recoveryActions, recoveryStorageKey, type PendingRecoveryIntent } from "./recoveryModel";
import "./publishRecovery.css";

export type PublishRecoverySectionProps = { planId: string; initialPlan?: RecoveryPlanData; onChanged?: () => void };
type LoadState = "loading" | "ready" | "error";
type Group = { key: string; label: string; rows: Array<Record<string, unknown>>; category: boolean };

function meta(name: string, fallback = ""): string { return document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content.trim() || fallback; }
function row(value: unknown): Record<string, unknown> { return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {}; }
function intentKey(actor: string, planId: string, action: string, targetId: string): string { return recoveryStorageKey(actor, planId, action, targetId); }
function loadIntent(key: string): PendingRecoveryIntent | null {
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(key) || "null");
    const item = row(value);
    return typeof item.actor === "string" && typeof item.planId === "string" && typeof item.action === "string"
      && typeof item.targetId === "string" && typeof item.key === "string" && item.body && typeof item.body === "object"
      ? item as PendingRecoveryIntent : null;
  } catch { return null; }
}
function saveIntent(storageKey: string, intent: PendingRecoveryIntent): void {
  try { sessionStorage.setItem(storageKey, JSON.stringify(intent)); }
  catch { throw new Error("无法在此浏览器保存恢复请求；为避免结果未知后重复操作，未发送请求。"); }
}
function removeIntent(storageKey: string): void { try { sessionStorage.removeItem(storageKey); } catch { /* Storage may be unavailable after a completed response. */ } }
function actionLabel(action: string): string { return action === "reconcile" ? "发起只读对账" : action === "resubmit" ? "重新提交（生成新记录）" : "重新检查并执行"; }
function groupsFrom(data: RecoveryPlanData | null): Group[] {
  const latest = new Map<string, Record<string, unknown>>();
  for (const entry of data?.progress?.submissions ?? []) {
    const submission = row(entry.submission);
    const role = row(submission.payload).payload_schema_version === "mercado.item-description.v1" ? "description" : "publish";
    const identity = `${String(submission.channel_account_key || "")}\u0000${String(submission.listing_key || submission.submission_id)}\u0000${role}`;
    const previous = latest.get(identity);
    const order = `${String(submission.created_at || "")}\u0000${String(submission.submission_id || "")}`;
    const previousOrder = previous ? `${String(previous.created_at || "")}\u0000${String(previous.submission_id || "")}` : "";
    if (!previous || order > previousOrder) latest.set(identity, submission);
  }
  const groups = new Map<string, Group>();
  for (const submission of latest.values()) {
    const status = typeof submission.status === "string" ? submission.status : "unknown";
    if (!new Set(["failed", "unknown"]).has(status)) continue;
    const cause = causeOf(submission);
    const attempt = row(submission.latest_send_attempt || submission.latest_attempt);
    const token = (value: unknown) => typeof value === "string" && /^[A-Za-z][A-Za-z0-9_.-]{0,159}$/.test(value) ? value : "";
    const errorCode = token(attempt.error_code);
    const causeCodes = [...new Set((Array.isArray(attempt.cause_codes) ? attempt.cause_codes : []).map(token).filter(Boolean))].sort();
    const validations = [...new Set((Array.isArray(attempt.validation_errors) ? attempt.validation_errors : [])
      .map((item) => token(row(item).type)).filter(Boolean))].sort();
    const http = Number.isInteger(attempt.http_status) && Number(attempt.http_status) >= 400 && Number(attempt.http_status) <= 599 ? attempt.http_status : null;
    const payload = row(submission.payload);
    const taskRole = payload.payload_schema_version === "mercado.item-description.v1" ? "description" : "publish";
    const recovery = row(submission.recovery);
    const hasStableCause = Boolean(errorCode || causeCodes.length || validations.length || http);
    const key = hasStableCause
      ? JSON.stringify([taskRole, status, errorCode, causeCodes, validations, http, recovery.can_resubmit === true, recovery.can_reconcile === true])
      : `single:${taskRole}:${status}:${String(submission.submission_id || "")}`;
    const group = groups.get(key) ?? { key, label: hasStableCause ? errorCode || causeCodes.join("、") || validations.join("、") || `HTTP ${http}` : cause.label, rows: [], category: cause.historicalCategoryRejection };
    group.rows.push(submission); groups.set(key, group);
  }
  return [...groups.values()];
}

export function PublishRecoverySection({ planId, initialPlan, onChanged }: PublishRecoverySectionProps) {
  const navigate = useNavigate();
  const actor = useMemo(() => meta("app-actor"), []);
  const role = useMemo(() => meta("app-role", "viewer").toLowerCase(), []);
  const [planState, setPlanState] = useState<LoadState>("loading");
  const [plan, setPlan] = useState<RecoveryPlanData | null>(null);
  const [unitsState, setUnitsState] = useState<LoadState>("loading");
  const [units, setUnits] = useState<RecoveryUnitsData | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState<{ storageKey: string; intent: PendingRecoveryIntent } | null>(null);
  const active = useRef(true);
  const lock = useRef(false);
  const controllerRef = useRef<AbortController | null>(null);
  const groups = groupsFrom(plan);
  const isParis = String(plan?.plan.channel || "").toLowerCase() === "paris";
  const compactRows = initialPlan ? groups.flatMap((group) => group.rows.flatMap((submission) => {
    const actions = recoveryActions(String(submission.status || "unknown"), row(submission.recovery), role);
    return actions.map((action) => ({ submission, action }));
  })) : [];
  const refresh = useCallback(async (signal?: AbortSignal, currentPlan?: RecoveryPlanData) => {
    let planResult = currentPlan;
    if (!planResult) {
      try { planResult = await getRecoveryPlan(planId, signal); }
      catch (cause) {
        if (!active.current || signal?.aborted) return;
        setPlanState("error"); setError(cause instanceof Error ? cause.message : "读取发布进度失败。");
        return;
      }
    }
    if (!active.current || signal?.aborted) return;
    setPlan(planResult); setPlanState("ready");
    if (String(planResult.plan.channel || "").toLowerCase() !== "paris") {
      setUnits(null); setUnitsState("ready"); return;
    }
    try {
      const unitResult = await getRecoveryUnits(planId, signal);
      if (!active.current || signal?.aborted) return;
      setUnits(unitResult); setUnitsState("ready");
      const eligibleIds = unitResult.units.filter((unit) => unit.eligible && !unit.associated_recovery_plan_id).map((unit) => unit.source_submission_id);
      setSelected((previous) => previous.size ? new Set([...previous].filter((id) => eligibleIds.includes(id))) : new Set(eligibleIds));
    } catch (cause) {
      if (!active.current || signal?.aborted) return;
      setUnitsState("error"); setError(cause instanceof Error ? cause.message : "读取恢复资格失败。");
    }
  }, [planId]);

  useEffect(() => {
    active.current = true;
    const controller = new AbortController(); controllerRef.current = controller;
    void Promise.resolve().then(() => {
      if (!active.current || controller.signal.aborted) return;
      setPlanState(initialPlan ? "ready" : "loading"); setUnitsState("loading"); setError(""); setPlan(initialPlan ?? null); setUnits(null); setSelected(new Set());
      void refresh(controller.signal, initialPlan);
    });
    return () => { active.current = false; controller.abort(); controllerRef.current = null; };
  }, [initialPlan, planId, refresh]);

  useEffect(() => {
    void Promise.resolve().then(() => {
      if (!actor || actor === "anonymous" || !planId) { setPending(null); return; }
      const candidates = ["create-recovery", "reconcile", "resubmit", "requeue"];
      const found = candidates.map((action) => loadIntent(intentKey(actor, planId, action, ""))).find(Boolean);
      setPending(found ? { storageKey: intentKey(actor, planId, found.action, ""), intent: found } : null);
    });
  }, [actor, planId]);

  const perform = async (action: string, targetId: string, body: Record<string, unknown>, replay?: { key: string; storageKey: string }) => {
    if (!actor || actor === "anonymous") { setError("无法确认当前操作人；已停止恢复写入。"); return; }
    if (lock.current || (pending && !replay)) return;
    const storageKey = replay?.storageKey || intentKey(actor, planId, action, "");
    const intent: PendingRecoveryIntent = { actor, planId, action, targetId, body, key: replay?.key || crypto.randomUUID() };
    if (!replay) {
      try { saveIntent(storageKey, intent); setPending({ storageKey, intent }); }
      catch (cause) { setError(cause instanceof Error ? cause.message : "恢复请求不能安全保存。"); return; }
    }
    lock.current = true; setBusy(true); setError("");
    try {
      if (intent.action === "create-recovery") {
        const result = await postRecoveryDraft(intent.planId, Array.isArray(intent.body.submission_ids) ? intent.body.submission_ids.filter((id): id is string => typeof id === "string") : [], intent.key);
        removeIntent(storageKey); setPending(null);
        const newPlanId = result.plan.plan_id;
        if (typeof newPlanId !== "string" || !newPlanId) throw new Error("恢复草稿已返回，但计划身份无法识别；请从计划列表核对。");
        navigate(`/channel/plans/${encodeURIComponent(newPlanId)}/recovery`);
      } else {
        await postSubmissionAction(intent.targetId, intent.action as "reconcile" | "resubmit" | "requeue", intent.key);
        removeIntent(storageKey); setPending(null);
        await refresh(); onChanged?.();
      }
    } catch (cause) {
      if (cause instanceof ApiError && cause.status !== undefined && cause.status >= 400 && cause.status < 500) {
        removeIntent(storageKey); setPending(null);
      } else setPending({ storageKey, intent });
      setError(cause instanceof Error ? cause.message : "请求结果待核对。使用原请求恢复，不要另建请求。");
    } finally { lock.current = false; if (active.current) setBusy(false); }
  };

  if (!groups.length && !(isParis && unitsState === "ready" && units?.units.length) && !pending) return <section className="publish-recovery" aria-label="发布恢复">{planState === "loading" || unitsState === "loading" ? <p role="status">正在读取发布进度与恢复资格…</p> : planState === "error" || unitsState === "error" ? <><p role="alert">{error || "恢复信息读取失败。"}</p><button type="button" onClick={() => void refresh()}>重试只读核对</button></> : null}</section>;
  if (initialPlan && !isParis && !compactRows.length && !pending) return null;

  const createDisabled = !actor || actor === "anonymous" || role === "viewer" || !["admin", "publisher"].includes(role)
    || busy || Boolean(pending) || unitsState !== "ready" || !selected.size;
  return <section className="publish-recovery" aria-label="发布恢复">
    <header className="publish-recovery__header"><div><h2>发布恢复</h2><p>{initialPlan ? "仅显示服务端明确允许的恢复操作；未知结果只允许只读对账。" : "失败原因按稳定诊断归组。未知结果只允许只读对账；只有服务端明确给出资格时才显示重新提交。"}</p></div><button type="button" disabled={busy} onClick={() => void refresh()}>刷新状态</button></header>
    {error && <p className="publish-recovery__error" role="alert">{error}</p>}
    {pending && <div className="publish-recovery__pending" role="status"><p>上次操作结果待核对。只使用同一请求体和幂等键恢复，不会创建新请求。</p><button type="button" disabled={busy || (pending.intent.action === "create-recovery" ? !["admin", "publisher"].includes(role) : pending.intent.action !== "reconcile" && !["admin", "publisher"].includes(role))} onClick={() => void perform(pending.intent.action, pending.intent.targetId, pending.intent.body, { key: pending.intent.key, storageKey: pending.storageKey })}>核对原请求</button></div>}
    {isParis && <div className="publish-recovery__category"><h3>修改类目并恢复</h3><p>按服务端资格逐销售项选择；恢复草稿保留所选商品资料，不会重发来源中已成功的销售项。历史类目拒绝会在失败原因中标记。</p>
      {unitsState === "loading" && <p role="status">正在读取恢复资格…</p>}{unitsState === "error" && <div role="alert"><p>{error || "恢复资格读取失败。"}</p><button type="button" disabled={busy} onClick={() => void refresh()}>重试只读核对</button></div>}
      {unitsState === "ready" && units?.units.filter((unit) => unit.eligible && !unit.associated_recovery_plan_id).map((unit) => <label className="publish-recovery__unit" key={unit.source_submission_id}><input type="checkbox" checked={selected.has(unit.source_submission_id)} disabled={busy || Boolean(pending) || !["admin", "publisher"].includes(role)} onChange={(event) => setSelected((previous) => { const next = new Set(previous); if (event.currentTarget.checked) next.add(unit.source_submission_id); else next.delete(unit.source_submission_id); return next; })}/><span><strong>{unit.listing_key}</strong><small>{unit.internal_skus.length ? `${unit.internal_skus.length} 个 SKU：${unit.internal_skus.join("、")}` : "SKU 信息未返回"} · {unit.unknown ? "结果未知，需管理员人工核对并接受重复风险" : unit.status}</small></span></label>)}
      {unitsState === "ready" && units?.active_recovery_plan_id && <Link to={`/channel/plans/${encodeURIComponent(units.active_recovery_plan_id)}/recovery`}>继续已有恢复草稿</Link>}
      {unitsState === "ready" && !units?.units.some((unit) => unit.eligible && !unit.associated_recovery_plan_id) && !units?.active_recovery_plan_id && <p>当前没有可恢复的销售项。</p>}
      {unitsState === "ready" && <button type="button" className="publish-recovery__primary" disabled={createDisabled} onClick={() => void perform("create-recovery", "", { submission_ids: units?.units.filter((unit) => selected.has(unit.source_submission_id) && unit.eligible && !unit.associated_recovery_plan_id).map((unit) => unit.source_submission_id) || [] })}>创建所选恢复草稿（{selected.size}）</button>}
      {!["admin", "publisher"].includes(role) && <p>当前角色可查看恢复资格；创建恢复草稿需发布者或管理员。</p>}
    </div>}
    {planState === "loading" ? <p role="status">正在读取提交结果…</p> : planState === "error" ? <button type="button" disabled={busy} onClick={() => void refresh()}>重试读取提交结果</button> : initialPlan
      ? compactRows.length > 0 && <div className="publish-recovery__groups"><h3>可用恢复操作</h3>{compactRows.map(({ submission, action }) => <article className="publish-recovery__submission" key={`${String(submission.submission_id)}:${action}`}><div><strong>{String(submission.sale_item || submission.listing_key || "销售项")}</strong><small>{String(submission.status || "状态未知")} · {String(submission.submission_id || "")}</small></div><button type="button" disabled={busy || Boolean(pending) || !actor || actor === "anonymous"} onClick={() => void perform(action, String(submission.submission_id), {})}>{actionLabel(action)}</button></article>)}</div>
      : groups.length > 0 && <div className="publish-recovery__groups"><h3>需要处理的问题</h3>{groups.map((group) => <article className="publish-recovery__group" key={group.key}><h4>{group.label}<span>{group.rows.length} 项</span></h4>{group.category && <p className="publish-recovery__history">历史类目拒绝 · 修改类目后可从上方选择符合资格的销售项恢复</p>}{group.rows.map((submission) => { const actions = recoveryActions(String(submission.status || "unknown"), row(submission.recovery), role); const attempt = row(submission.latest_send_attempt || submission.latest_attempt); const accountKey = typeof submission.channel_account_key === "string" ? submission.channel_account_key : ""; const listingKey = typeof submission.listing_key === "string" ? submission.listing_key : ""; return <div className="publish-recovery__submission" key={String(submission.submission_id)}><div><strong>{String(submission.sale_item || listingKey || "销售项")}</strong><small>{String(submission.status || "状态未知")} · {String(submission.submission_id || "")}</small>{typeof attempt.validation_message === "string" && <small>{attempt.validation_message}</small>}{typeof attempt.error_code === "string" && <small>错误代码：{attempt.error_code}</small>}{accountKey && listingKey && <Link to={`/channel/listings/${encodeURIComponent(accountKey)}/${encodeURIComponent(listingKey)}`}>查看来源 Listing</Link>}</div>{actions.map((action) => <button type="button" key={action} disabled={busy || Boolean(pending) || !actor || actor === "anonymous"} onClick={() => void perform(action, String(submission.submission_id), {})}>{actionLabel(action)}</button>)}{submission.status === "unknown" && <p>结果未知，禁止重新提交；请先发起只读对账。</p>}</div>; })}</article>)}</div>}
  </section>;
}
