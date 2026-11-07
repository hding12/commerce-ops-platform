import { useCallback, useEffect, useLayoutEffect, useState } from "react";
import { ApiError } from "../../shared/api/client";
import { clearIntent, intentStorageKey, loadIntent, mediaReadiness, newSubmitKey, roleCanPublish, saveIntent, type StoredIntent } from "./submitModel";
import { confirmPlan, getPlan, getRecoveryPreview, preparePlanMedia, retryFailedPlanMedia } from "./submitApi";
import type { PublishPlan } from "./submitSchema";
import "./publishSubmit.css";

type Action = "prepare-media" | "retry-media" | "confirm-plan";
type RecoveryState = "loading" | "ready" | "not-recovery" | "error";

export type ClonedPlanActionsSectionProps = {
  planId: string;
  channel: string;
  accountKey: string;
  productKey: string;
  revisionId: string;
  actor: string;
  role: string;
  canStart: boolean;
  onProcessingChange?: (identity: string, locked: boolean) => void;
};

function pendingAction(actor: string, planId: string): Action | "" {
  return (["confirm-plan", "retry-media", "prepare-media"] as const).find((action) => {
    const value = loadIntent(intentStorageKey(actor, `clone:${planId}`, planId, action));
    return value?.action === action && value.planId === planId;
  }) || "";
}

function label(status: string): string {
  const values: Record<string, string> = { draft: "草稿", confirmed: "已确认", queued: "排队中", sending: "提交中", succeeded: "已完成", failed: "失败", unknown: "结果待核对", canceled: "已取消" };
  return values[status] || `状态：${status}`;
}

function readinessForPlan(value: unknown, planId: string) {
  const parsed = mediaReadiness(value);
  const planRef = value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>).plan_id : undefined;
  return parsed && planRef === planId ? parsed : null;
}

function apiErrorText(error: unknown): string {
  if (error instanceof ApiError) {
    const parts = [error.code, error.reason, error.requestId ? `请求 ID ${error.requestId}` : ""].filter(Boolean);
    return `请求未完成${parts.length ? `（${parts.join(" · ")}）` : ""}。结果未知时请先核对服务器状态。`;
  }
  return error instanceof Error ? error.message : "请求未完成；请核对服务器状态。";
}
function isChecksFailed(error: unknown): error is ApiError {
  return error instanceof ApiError && error.status === 409
    && error.code === "invalid_state" && error.reason === "checks_failed";
}
function failedChecks(value: unknown): boolean {
  return Array.isArray(value) && value.some((item) =>
    item !== null && typeof item === "object" && !Array.isArray(item)
      && (item as Record<string, unknown>).ok === false,
  );
}
function checksFailedText(error: ApiError): string {
  const parts = [error.status ? `HTTP ${error.status}` : "", error.code, error.reason,
    error.requestId ? `请求 ID ${error.requestId}` : ""].filter(Boolean);
  return `确认未提交：服务器确认克隆计划仍为草稿，且发布校验未通过。请核对下方失败项、修正后再明确确认。${parts.length ? `（${parts.join(" · ")}）` : ""}`;
}

export function ClonedPlanActionsSection(props: ClonedPlanActionsSectionProps) {
  const { planId, channel, accountKey, productKey, revisionId, actor, role, canStart, onProcessingChange } = props;
  const identity = JSON.stringify([actor, planId, channel.toLowerCase(), accountKey, productKey, revisionId]);
  const actorReady = Boolean(actor && actor !== "anonymous");
  const keyOf = useCallback((action: Action) => intentStorageKey(actor, `clone:${planId}`, planId, action), [actor, planId]);
  const [plan, setPlan] = useState<PublishPlan | null>(null);
  const [media, setMedia] = useState<Record<string, unknown> | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [recoveryState, setRecoveryState] = useState<RecoveryState>(channel.toLowerCase().includes("paris") ? "loading" : "not-recovery");
  const [pending, setPending] = useState<Action | "">(() => actorReady ? pendingAction(actor, planId) : "");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const canPublish = actorReady && roleCanPublish(role);
  const readiness = readinessForPlan(media, planId);
  const unknownAction = pending && loadIntent(keyOf(pending))?.planId === planId ? pending : "";
  const processingLock = loading || busy || Boolean(unknownAction) || (!loading && !plan)
    || Boolean(plan && plan.status !== "draft");

  useLayoutEffect(() => { onProcessingChange?.(identity, processingLock); }, [identity, processingLock, onProcessingChange]);

  const readPlan = useCallback(async () => {
    const result = await getPlan(planId);
    const current = result.plan;
    if (current.plan_id !== planId || current.channel.toLowerCase() !== channel.toLowerCase()
        || current.channel_account_key !== accountKey || current.product_key !== productKey
        || current.source_revision_id !== revisionId) {
      throw new Error("克隆计划与已核对的渠道、账号、商品或来源版本不匹配；已停止处理。");
    }
    setPlan(current);
    setMedia(result.media_preparation && typeof result.media_preparation === "object" ? result.media_preparation as Record<string, unknown> : null);
    return { current, media: result.media_preparation && typeof result.media_preparation === "object" ? result.media_preparation as Record<string, unknown> : null };
  }, [planId, channel, accountKey, productKey, revisionId]);

  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    void getPlan(planId, controller.signal).then(async (result) => {
      const current = result.plan;
      if (current.plan_id !== planId || current.channel.toLowerCase() !== channel.toLowerCase()
          || current.channel_account_key !== accountKey || current.product_key !== productKey
          || current.source_revision_id !== revisionId) throw new Error("克隆计划与已核对的渠道、账号、商品或来源版本不匹配；已停止处理。");
      if (!active) return;
      setPlan(current);
      setMedia(result.media_preparation && typeof result.media_preparation === "object" ? result.media_preparation as Record<string, unknown> : null);
      setLoading(false);
    }).catch((cause: unknown) => {
      if (!active || controller.signal.aborted) return;
      setPlan(null);
      setError(apiErrorText(cause));
      setLoading(false);
    });
    return () => { active = false; controller.abort(); };
  }, [planId, channel, accountKey, productKey, revisionId]);

  useEffect(() => {
    if (!planId || !plan || plan.plan_id !== planId || !channel.toLowerCase().includes("paris")) return;
    let active = true;
    const controller = new AbortController();
    void getRecoveryPreview(planId, controller.signal).then((value) => {
      if (!active) return;
      if (typeof value.source_plan_id === "string" && value.source_plan_id) {
        setRecoveryState("error");
        setError("该克隆计划返回了恢复来源资格；专用克隆确认目前不能复用恢复确认流程，已安全禁用确认。");
      } else setRecoveryState("ready");
    }).catch((cause: unknown) => {
      if (!active || controller.signal.aborted) return;
      if (cause instanceof ApiError && cause.reason === "not_recovery_plan") setRecoveryState("not-recovery");
      else { setRecoveryState("error"); setError(apiErrorText(cause)); }
    });
    return () => { active = false; controller.abort(); };
  }, [planId, channel, plan]);

  const persist = useCallback((action: Action, body: Record<string, unknown>, key: string): StoredIntent | null => {
    const intent: StoredIntent = { action, body, key, planId, status: "pending" };
    if (!saveIntent(keyOf(action), intent)) {
      setError("浏览器无法保存原请求恢复记录；未发送操作。请检查当前标签页存储后重试。");
      return null;
    }
    setPending(action);
    return intent;
  }, [planId, keyOf]);

  const refresh = useCallback(async () => {
    const value = await readPlan();
    return { current: value.current, readiness: readinessForPlan(value.media, planId) };
  }, [readPlan, planId]);

  const prepare = useCallback(async (intent?: StoredIntent) => {
    if (!canPublish || !plan || plan.status !== "draft" || (!canStart && !intent) || (busy && !intent) || (unknownAction && !intent)) return;
    setBusy(true); setError(""); setNotice("");
    const key = intent?.key ?? newSubmitKey("prepare-media");
    const stored = intent ?? persist("prepare-media", { action: "prepare" }, key);
    if (!stored) { setBusy(false); return; }
    try {
      const result = await preparePlanMedia(planId, key);
      if (result.plan_id !== planId || typeof result.overall_ready !== "boolean") throw new Error("媒体准备响应与当前计划不匹配；原请求保留待核对。");
      setMedia(result);
      clearIntent(keyOf("prepare-media")); setPending(""); setNotice("媒体准备结果已读取；请检查状态后再确认提交。");
    } catch (cause) {
      setError(apiErrorText(cause));
      saveIntent(keyOf("prepare-media"), { ...stored, status: "unknown" }); setPending("prepare-media");
      try { await refresh(); setNotice("已读取服务器计划和媒体状态；结果未知时只可恢复原请求。"); } catch { /* retain original intent */ }
    } finally { setBusy(false); }
  }, [canPublish, plan, canStart, busy, unknownAction, planId, persist, keyOf, refresh]);

  const retryFailed = useCallback(async (intent?: StoredIntent) => {
    const current = readinessForPlan(media, planId);
    const retryToken = typeof intent?.body.expected_retry_token === "string" ? intent.body.expected_retry_token : current?.retryToken || "";
    if (!canPublish || !plan || plan.status !== "draft" || (!canStart && !intent) || (busy && !intent) || (unknownAction && !intent)
        || !current || current.pending || current.unknown || current.retryableFailed < 1 || !/^[0-9a-f]{64}$/.test(retryToken)) return;
    setBusy(true); setError(""); setNotice("");
    const key = intent?.key ?? newSubmitKey("retry-media");
    const stored = intent ?? persist("retry-media", { action: "retry_failed", expected_retry_token: retryToken }, key);
    if (!stored) { setBusy(false); return; }
    try {
      const result = await retryFailedPlanMedia(planId, retryToken, key);
      if (result.plan_id !== planId || typeof result.overall_ready !== "boolean") throw new Error("媒体重试响应与当前计划不匹配；原请求保留待核对。");
      setMedia(result);
      clearIntent(keyOf("retry-media")); setPending(""); setNotice("失败媒体已按当前服务器凭据重试；请再次检查完整状态。");
    } catch (cause) {
      setError(apiErrorText(cause)); saveIntent(keyOf("retry-media"), { ...stored, status: "unknown" }); setPending("retry-media");
      try { await refresh(); } catch { /* retain original intent */ }
    } finally { setBusy(false); }
  }, [media, canPublish, plan, canStart, busy, unknownAction, planId, persist, keyOf, refresh]);

  const confirm = useCallback(async (intent?: StoredIntent) => {
    if (!canPublish || !plan || plan.status !== "draft" || !readiness?.ready || recoveryState === "loading" || recoveryState === "error"
        || (channel.toLowerCase().includes("paris") && recoveryState !== "ready" && recoveryState !== "not-recovery")
        || (!canStart && !intent) || (busy && !intent) || (unknownAction && !intent)) return;
    setBusy(true); setError(""); setNotice("");
    const body = intent?.body ?? { action: "confirm" };
    if (body.action !== "confirm" || Object.keys(body).some((key) => key !== "action")) {
      setBusy(false); setError("原确认请求正文无法核对；未发送请求。"); return;
    }
    const key = intent?.key ?? newSubmitKey("confirm-plan");
    const stored = intent ?? persist("confirm-plan", body, key);
    if (!stored) { setBusy(false); return; }
    try {
      await confirmPlan(planId, body, key);
      clearIntent(keyOf("confirm-plan")); setPending("");
      const latest = await refresh();
      setNotice(`确认请求已接受，计划${label(latest.current.status)}。`);
    } catch (cause) {
      const isKnownChecksFailure = isChecksFailed(cause);
      if (isKnownChecksFailure) {
        try {
          const latest = await refresh();
          if (latest.current.plan_id === planId && latest.current.status === "draft"
              && failedChecks(latest.current.validation)) {
            clearIntent(keyOf("confirm-plan"));
            setPending("");
            setError(checksFailedText(cause));
            setNotice("服务器已明确拒绝本次确认，未创建发布任务。克隆草稿可修正后再次确认。");
            return;
          }
        } catch { /* a failed read cannot prove a terminal validation rejection */ }
      }
      setError(apiErrorText(cause)); saveIntent(keyOf("confirm-plan"), { ...stored, status: "unknown" }); setPending("confirm-plan");
      if (!isKnownChecksFailure) {
        try {
          const latest = await refresh();
          if (latest.current.status !== "draft") {
            clearIntent(keyOf("confirm-plan")); setPending(""); setNotice(`已从服务器核对：计划${label(latest.current.status)}；不会再次确认。`);
          }
        } catch { /* preserve the original request for explicit recovery */ }
      }
    } finally { setBusy(false); }
  }, [canPublish, plan, readiness, recoveryState, channel, canStart, busy, unknownAction, planId, persist, keyOf, refresh]);

  const recover = useCallback(async () => {
    if (!unknownAction || busy || !actorReady || !canPublish) return;
    const intent = loadIntent(keyOf(unknownAction));
    if (!intent || intent.action !== unknownAction || intent.planId !== planId) { setError("找不到与当前克隆计划匹配的原请求；已停止恢复。"); return; }
    setBusy(true); setError("");
    try {
      const current = await refresh();
      if (unknownAction === "confirm-plan") {
        if (current.current.status !== "draft") {
          clearIntent(keyOf(unknownAction)); setPending(""); setNotice(`服务器显示计划${label(current.current.status)}；未重复确认。`); return;
        }
        if (!current.readiness?.ready) { setError("确认前媒体尚未就绪；未重放原确认请求。"); return; }
        if (channel.toLowerCase().includes("paris") && recoveryState === "error") { setError("恢复资格核对失败；未重放原确认请求。"); return; }
        await confirm(intent);
      } else if (unknownAction === "prepare-media") {
        if (current.readiness?.ready) {
          clearIntent(keyOf(unknownAction)); setPending(""); setNotice("服务器已确认媒体就绪；未重复准备。"); return;
        }
        // The exact key/body makes replay safe after the read; readiness is checked first
        // so an already-completed preparation is never repeated.
        await prepare(intent);
      } else {
        if (current.readiness?.ready) { clearIntent(keyOf(unknownAction)); setPending(""); setNotice("服务器已确认媒体就绪；未重复重试。"); return; }
        if (!current.readiness || current.readiness.pending || current.readiness.unknown || !/^[0-9a-f]{64}$/.test(String(intent.body.expected_retry_token || ""))
            || current.readiness.retryToken !== intent.body.expected_retry_token || current.readiness.retryableFailed < 1) {
          setError("媒体状态或原重试凭据已变化；未重放请求。"); return;
        }
        await retryFailed(intent);
      }
    } catch (cause) { setError(apiErrorText(cause)); }
    finally { setBusy(false); }
  }, [unknownAction, busy, actorReady, canPublish, keyOf, planId, refresh, channel, recoveryState, confirm, prepare, retryFailed]);

  const actionsAllowed = Boolean(plan && plan.status === "draft" && canStart && canPublish && !busy && !unknownAction);
  const mediaText = readiness ? `共 ${readiness.total} 项 · 缺失 ${readiness.missing} · 准备中 ${readiness.pending} · 失败 ${readiness.failed} · 未知 ${readiness.unknown}` : "尚无可核对的媒体准备状态";

  return <section className="publish-submit" aria-labelledby={`clone-actions-${planId}`}>
    <header className="publish-submit__header"><div><p className="publish-submit__eyebrow">克隆草稿后续</p><h2 id={`clone-actions-${planId}`}>图片准备与确认提交</h2></div>{plan && <span className={`publish-submit__status publish-submit__status--${plan.status}`}>{label(plan.status)}</span>}</header>
    <p className="publish-submit__intro">只对当前克隆计划操作。图片准备与发布确认均为单独的明确动作；源计划保持不变。</p>
    {loading && <p role="status">正在核对克隆计划与媒体状态…</p>}
    {!actorReady && <p role="alert">当前操作身份无法核对；写入已禁用。</p>}
    {error && <p className="publish-submit__alert" role="alert">{error}</p>}
    {notice && <p className="publish-submit__notice" role="status">{notice}</p>}
    {plan && <><div className="publish-submit__card"><div><strong>计划</strong><span>{plan.plan_id}</span></div><div><strong>渠道</strong><span>{plan.channel}</span></div><div><strong>账号</strong><span>{plan.channel_account_key}</span></div><div><strong>商品</strong><span>{plan.product_key}</span></div></div>
      {Array.isArray(plan.validation) && plan.validation.length > 0 && <section aria-label="服务端发布校验">
        <h3>服务端发布校验</h3>
        <ul>{plan.validation.map((check, index) => <li key={String(check.check ?? index)}>
          {check.ok === true ? "通过" : "未通过"} · {String(check.check ?? "校验项")}
          {typeof check.message === "string" && check.message && <p>{check.message}</p>}
        </li>)}</ul>
      </section>}
      <div className="publish-submit__card publish-submit__media"><div><strong>图片准备状态</strong><span>{mediaText}</span></div>{readiness?.ready ? <span className="publish-submit__ready">已就绪</span> : <span className="publish-submit__pending">未就绪</span>}</div>
      {plan.status === "draft" && <div className="publish-submit__actions">
        {(!readiness?.ready && (!readiness || (!readiness.failed && !readiness.pending && !readiness.unknown))) && <button type="button" disabled={!actionsAllowed} onClick={() => void prepare()}>明确准备渠道图片</button>}
        {Boolean(readiness?.retryableFailed && readiness.retryableFailed > 0 && !readiness.pending && !readiness.unknown && /^[0-9a-f]{64}$/.test(readiness.retryToken)) && <button type="button" disabled={!actionsAllowed} onClick={() => void retryFailed()}>明确重试失败图片</button>}
        {!canStart && !unknownAction && <span className="publish-submit__pending">请先逐项核对售价与发布数量，并保存克隆草稿。</span>}
        <button type="button" className="publish-submit__primary" disabled={!actionsAllowed || !readiness?.ready || recoveryState === "loading" || recoveryState === "error"} onClick={() => void confirm()}>确认并提交发布任务</button>
      </div>}
    </>}
    {unknownAction && <div className="publish-submit__recovery" role="group" aria-label="恢复未确认的克隆计划请求"><p>原请求结果待核对；先读取服务器状态，只有状态与原请求正文匹配时才用原请求键恢复，不创建新请求。</p>
      <button type="button" disabled={busy || !actorReady || !canPublish} onClick={() => void recover()}>核对原请求</button></div>}
    {!loading && plan && plan.status !== "draft" && <p className="publish-submit__pending">该计划当前只读，可在计划结果页查看执行进度。</p>}
  </section>;
}
