import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { z } from "zod";
import { ApiError, apiRequest } from "../../shared/api/client";
import "./channelRecovery.css";

const unitSchema = z.object({
  source_submission_id: z.string(), listing_key: z.string(), internal_skus: z.array(z.string()).optional(),
  status: z.string(), eligible: z.boolean(), reason: z.string().nullable().optional(), unknown: z.boolean().optional(),
  associated_recovery_plan_id: z.string().nullable().optional(),
}).passthrough();
const unitsSchema = z.object({ data: z.object({ source_plan_id: z.string(), units: z.array(unitSchema), active_recovery_plan_id: z.string().nullable().optional() }).passthrough() }).passthrough();
const createdSchema = z.object({ data: z.object({ plan: z.object({ plan_id: z.string().min(1), status: z.literal("draft"), channel_account_key: z.string(), product_key: z.string() }).passthrough() }).passthrough() }).passthrough();
const previewSchema = z.object({ data: z.record(z.string(), z.unknown()) }).passthrough();

type RecoveryUnit = z.infer<typeof unitSchema>;
const statusNames: Record<string, string> = { succeeded: "已成功", failed: "失败", blocked: "已阻断", queued: "排队中", sending: "发送中", reconciling: "核对中", unknown: "结果待核对", needs_review: "需要人工核对", canceled: "已取消" };
const reasonNames: Record<string, string> = {
  not_source_publish: "来源不是商品发布计划",
  listing_bound_or_mismatched: "远端商品已绑定或身份不匹配",
  job_running: "关联后台任务仍在运行",
  submission_in_flight: "发布项仍在处理中",
  already_succeeded: "来源项已成功",
  status_not_recoverable: "当前发布状态不支持恢复",
  already_associated: "已关联恢复草稿",
  succeeded: "来源项已成功",
  sending: "正在发送",
  reconciling: "正在核对",
  already_published: "已有远端商品",
  queued: "排队项当前不可恢复",
};
const safeReason = (reason?: string | null) => reason ? reasonNames[reason] ?? reason : "后端未提供原因";
const terminalOrActive = new Set(["succeeded", "sending", "reconciling"]);
const isEligible = (unit: RecoveryUnit) => unit.eligible && !unit.associated_recovery_plan_id && !terminalOrActive.has(unit.status);
function displayDifferenceValue(value: unknown): string {
  if (value === null || value === undefined || value === "") return "（空）";
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") return String(value);
  try { return JSON.stringify(value, null, 2) ?? "（空）"; } catch { return "（差异值无法展示）"; }
}

function storageKey(actor: string, source: string) { return `commerce-ops:paris-recovery:${encodeURIComponent(actor)}:${encodeURIComponent(source)}`; }
function readIntent(key: string): { key: string; ids: string[] } | null {
  try { const raw = sessionStorage.getItem(key); if (!raw) return null; const parsed = JSON.parse(raw) as { key?: unknown; ids?: unknown }; return typeof parsed.key === "string" && Array.isArray(parsed.ids) && parsed.ids.every((id) => typeof id === "string") ? { key: parsed.key, ids: parsed.ids } : null; } catch { return null; }
}
function writeIntent(key: string, value: { key: string; ids: string[] }) { try { sessionStorage.setItem(key, JSON.stringify(value)); return true; } catch { return false; } }
function clearKey(key: string) { try { sessionStorage.removeItem(key); } catch { /* keep the original request key if cleanup fails */ } }

export function ChannelRecoverySection({ planId, accountKey, productKey, disabled }: { planId: string; accountKey: string; productKey: string; disabled: boolean }) {
  const actor = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() || "anonymous";
  const role = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase();
  const publishCapability = document.querySelector<HTMLMetaElement>('meta[name="app-can-publish"]')?.content;
  const allowed = ["admin", "publisher"].includes(role ?? "") && publishCapability !== "0";
  const [units, setUnits] = useState<RecoveryUnit[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [newId, setNewId] = useState<string | null>(null);
  const [preview, setPreview] = useState<{ planId: string; data: Record<string, unknown> } | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshVersion, setRefreshVersion] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [eligibilityReadFailed, setEligibilityReadFailed] = useState(false);
  const inFlight = useRef(false);
  const mounted = useRef(true);
  const requestStorageKey = storageKey(actor, planId);
  const [requestState, setRequestState] = useState(() => {
    const savedIntent = readIntent(requestStorageKey);
    return { intent: savedIntent, key: savedIntent?.key ?? null };
  });
  const { intent, key: requestKey } = requestState;
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => {
    let live = true;
    apiRequest(`/api/v1/channel/plans/${encodeURIComponent(planId)}/recovery`, { schema: unitsSchema })
      .then(({ data }) => {
        if (!live) return;
        if (data.source_plan_id !== planId) {
          setUnits([]); setSelected([]); setError("恢复资格响应的来源计划身份不匹配，已停止操作。"); setEligibilityReadFailed(true); return;
        }
        setUnits(data.units);
        setActiveId(data.active_recovery_plan_id ?? null);
        const available = data.units.filter(isEligible).map((unit) => unit.source_submission_id);
        setSelected(intent ? intent.ids.filter((id) => available.includes(id)) : available);
        setError(""); setEligibilityReadFailed(false);
      }).catch((cause: unknown) => { if (live) { setError(cause instanceof Error ? cause.message : "恢复资格读取失败。"); setEligibilityReadFailed(true); } })
      .finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [planId, refreshVersion, intent]);
  useEffect(() => {
    const previewId = newId ?? activeId;
    if (!previewId) return;
    let live = true;
    apiRequest(`/api/v1/channel/plans/${encodeURIComponent(previewId)}/recovery-preview`, { schema: previewSchema })
      .then(({ data }) => { if (live) setPreview({ planId: previewId, data }); })
      .catch((cause: unknown) => { if (live) setError(cause instanceof Error ? cause.message : "恢复差异读取失败。继续前请重新读取。"); });
    return () => { live = false; };
  }, [newId, activeId]);

  async function createDraft() {
    if (disabled || !allowed || !selected.length || busy || inFlight.current || activeId || newId) return;
    const idempotencyKey = requestKey ?? crypto.randomUUID();
    const nextIntent = { key: idempotencyKey, ids: selected };
    if (!writeIntent(requestStorageKey, nextIntent)) { setError("浏览器无法保存请求状态；未发送创建请求。"); return; }
    setRequestState((current) => ({ ...current, key: idempotencyKey }));
    inFlight.current = true; setBusy(true); setError("");
    try {
      const response = await apiRequest(`/api/v1/channel/plans/${encodeURIComponent(planId)}/recovery`, {
        method: "POST", body: { submission_ids: selected }, idempotencyKey, schema: createdSchema,
      });
      if (response.data.plan.channel_account_key !== accountKey || response.data.plan.product_key !== productKey || response.data.plan.plan_id === planId) throw new Error("恢复草稿身份与来源计划不匹配。");
      if (!mounted.current) return;
      setNewId(response.data.plan.plan_id); setActiveId(response.data.plan.plan_id); clearKey(requestStorageKey); setRequestState({ intent: null, key: null });
    } catch (cause) {
      const ambiguous = !(cause instanceof ApiError) || cause.status === undefined || cause.status >= 500 || cause.code === "invalid_response";
      if (!mounted.current) return;
      if (ambiguous) {
        setError("创建结果待核对。请使用同一请求键和原选择恢复结果，不要更换请求后重发。");
      } else {
        clearKey(requestStorageKey);
        setRequestState({ intent: null, key: null });
        setSelected([]);
        setUnits([]);
        setError(cause instanceof Error ? cause.message : "恢复草稿创建失败。");
        setRefreshVersion((version) => version + 1);
      }
    } finally { inFlight.current = false; if (mounted.current) setBusy(false); }
  }

  const previewId = newId ?? activeId;
  const previewData = preview?.planId === previewId ? preview.data : null;
  const stale = previewData?.source_changed_since_draft === true;
  const differences = Array.isArray(previewData?.differences) ? previewData.differences as Array<Record<string, unknown>> : [];
  const activeHref = (id: string) => `/channel/plans/${encodeURIComponent(id)}`;
  const legacyHref = (id: string) => `/channel/plans/${encodeURIComponent(id)}`;
  return <section className="card channel-recovery" aria-labelledby="recovery-title">
    <h2 className="h-card" id="recovery-title">Paris 发布恢复</h2>
    <p>此操作只准备本地恢复草稿，不会确认发布或调用渠道。编辑后请前往最终确认流程；来源原因说明及 UNKNOWN 风险确认仍由后端在最终确认时校验。</p>
    {loading && <p role="status">正在读取恢复资格…</p>}
    {!loading && error && <p role="alert">{error}</p>}
    {!loading && eligibilityReadFailed && <button type="button" onClick={() => { setError(""); setLoading(true); setRefreshVersion((version) => version + 1); }}>重新读取恢复资格</button>}
    {activeId && <p role="status">已有在途恢复草稿：<Link to={activeHref(activeId)}>查看 React 结果</Link> · <a href={legacyHref(activeId)}>打开旧版编辑/确认页</a></p>}
    {!loading && units.length > 0 && <ul className="recovery-units">{units.map((unit) => {
      const selectable = isEligible(unit) && !disabled && !activeId && !newId && !requestKey;
      return <li key={unit.source_submission_id}>
        <label><input type="checkbox" checked={selected.includes(unit.source_submission_id)} disabled={!selectable} onChange={(event) => setSelected((items) => event.target.checked ? [...items, unit.source_submission_id] : items.filter((id) => id !== unit.source_submission_id))} />
          <span><strong>{unit.listing_key}</strong>{unit.internal_skus?.length ? ` · ${unit.internal_skus.join("、")}` : ""}</span></label>
        <span>{statusNames[unit.status] ?? unit.status} · {isEligible(unit) ? "可恢复" : safeReason(unit.reason)}{unit.unknown ? " · UNKNOWN，最终确认需按后端要求核对" : ""}</span>
        {unit.associated_recovery_plan_id && <Link to={activeHref(unit.associated_recovery_plan_id)}>打开关联恢复草稿</Link>}
      </li>;
    })}</ul>}
    {!loading && !units.length && !error && <p>来源计划没有可列出的恢复单位。</p>}
    {allowed && <button type="button" disabled={disabled || loading || busy || !selected.length || Boolean(activeId || newId)} onClick={() => void createDraft()}>{busy ? "正在准备本地草稿…" : requestKey ? "用同一请求键核对创建结果" : "创建恢复草稿"}</button>}
    {!allowed && <p>当前角色不能准备恢复草稿。</p>}
    {(newId || activeId) && <div className="recovery-preview" aria-live="polite"><h3>恢复草稿差异</h3>
      {previewData ? <>
        {stale && <p role="alert">来源计划在草稿创建后已变化；请勿继续，重新读取来源并核对。</p>}
        {!stale && <p>来源快照仍匹配。以下仅为本地草稿差异，尚未确认发布。</p>}
        {differences.length ? <dl>{differences.map((diff, index) => <div key={`${String(diff.field ?? index)}-${index}`}><dt>{String(diff.label ?? diff.field ?? "字段")}</dt><dd><span className="recovery-value-label">原值</span><pre>{displayDifferenceValue(diff.before)}</pre><span className="recovery-value-label">新值</span><pre>{displayDifferenceValue(diff.after)}</pre></dd></div>)}</dl> : <p>预览未返回字段差异。</p>}
      </> : <p role="status">正在读取服务端差异预览…</p>}
      {stale || !previewData ? <span aria-disabled="true">查看 React 结果页</span> : <Link to={activeHref(newId ?? activeId!)}>查看 React 结果页</Link>}{" · "}
      {stale || !previewData ? <span aria-disabled="true">继续编辑并前往最终确认</span> : <a href={legacyHref(newId ?? activeId!)}>继续编辑并前往最终确认</a>}
    </div>}
  </section>;
}
