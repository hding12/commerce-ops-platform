import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import { ApiError } from "../../shared/api/client";
import {
  confirmPlan, createPlan, getPlan, getRecoveryPreview, getSubmitDraft,
  linkDraft, loadSubmitAccountModel, loadSubmitPackaging, preparePlanMedia, retryFailedPlanMedia, updatePlan,
} from "./submitApi";
import {
  buildPlanDraftBody, clearIntent, intentStorageKey, loadIntent, mediaReadiness,
  newSubmitKey, roleCanEdit, roleCanPublish, saveIntent, type StoredIntent,
} from "./submitModel";
import type { PublishPlan } from "./submitSchema";
import { PlanCostingSection } from "./PlanCostingSection";
import "./publishSubmit.css";

export type PublishSubmitSectionProps = {
  snapshot: PublishDraftSnapshot;
  draftId: string;
  draftVersion: number;
  role: string;
  channel: string;
  planId?: string;
  onChange: (next: PublishDraftSnapshot) => void;
  onPersist: (nextSnapshot: PublishDraftSnapshot) => Promise<{ version: number }>;
  onLinked?: (planId: string) => void;
  onPlanState?: (planId: string, state: "idle" | "loading" | "ready" | "error", plan: PublishPlan | null) => void;
  requestedCostingMember?: { key: string; requestId: number } | null;
  onEditAttributes?: (attributeIds?: string[]) => void;
  onBusyChange?: (busy: boolean) => void;
  onWriteLockChange?: (locked: boolean) => void;
  disabled?: boolean;
};

type ServerPlan = PublishPlan;
type ActionName = "save-plan" | "link-draft" | "prepare-media" | "retry-media" | "confirm-plan";
type RecoveryCheck = "loading" | "ready" | "not-recovery" | "error";
const LONG_DIFF_TEXT_LIMIT = 160;
const RECOVERY_DIFF_FIELD_LABELS: Record<string, string> = {
  active: "启用状态",
  category_id: "类目 ID",
  channel_account_key: "渠道账号键",
  components: "组合组成",
  currency: "币种",
  description: "描述",
  family_id: "商品族 ID",
  hero_version_id: "主图版本 ID",
  hero_version_ref: "主图版本引用",
  internal_sku: "内部 SKU",
  listing_key: "渠道 Listing 键",
  members: "销售成员",
  note: "备注",
  price: "售价",
  price_clp: "售价（CLP）",
  publish_quantity: "发布数量",
  product_key: "商品键",
  qty: "数量",
  quantity: "数量",
  sale_identity: "销售身份",
  seller_sku: "卖家 SKU",
  title: "标题",
  units_per_sale: "每套件数",
  variant_key: "款式/规格键",
  variation_id: "变体 ID",
};

function recoveryDiffFieldLabel(field: string): string {
  return RECOVERY_DIFF_FIELD_LABELS[field] || field;
}

function RecoveryDiffValue({ value }: { value: unknown }): ReactNode {
  if (value === undefined) return <span className="publish-submit__diff-empty">（未提供）</span>;
  if (value === null) return <span className="publish-submit__diff-empty">空值（null）</span>;
  if (typeof value === "string") {
    if (!value.length) return <span className="publish-submit__diff-empty">空字符串</span>;
    if (value.length <= LONG_DIFF_TEXT_LIMIT) return <span>{value}</span>;
    return <details className="publish-submit__diff-expandable"><summary>展开长文本（{value.length} 字符）</summary><pre>{value}</pre></details>;
  }
  if (typeof value === "number") return <span>{String(value)}</span>;
  if (typeof value === "boolean") return <span>{value ? "是（true）" : "否（false）"}</span>;
  if (Array.isArray(value)) {
    if (!value.length) return <span className="publish-submit__diff-empty">空列表</span>;
    return <ol className="publish-submit__diff-array">{value.map((item, index) => <li key={index}><span className="publish-submit__diff-index">第 {index + 1} 项</span><div><RecoveryDiffValue value={item} /></div></li>)}</ol>;
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>);
    if (!entries.length) return <span className="publish-submit__diff-empty">空对象</span>;
    return <dl className="publish-submit__diff-object">{entries.map(([field, fieldValue]) => <div key={field}><dt>{recoveryDiffFieldLabel(field)}</dt><dd><RecoveryDiffValue value={fieldValue} /></dd></div>)}</dl>;
  }
  return <span>{String(value)}</span>;
}

function actorId(): string {
  return document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() || "";
}
function opaqueToken(value: unknown): value is string {
  return typeof value === "string" && /^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$/.test(value);
}
function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}
function errorText(error: unknown): string {
  if (error instanceof ApiError) {
    const details = [
      typeof error.status === "number" ? `HTTP ${error.status}` : "",
      error.code ? `错误码 ${error.code}` : "",
      error.reason ? `原因 ${error.reason}` : "",
      error.field ? `字段 ${error.field}` : "",
      error.requestId ? `请求 ID ${error.requestId}` : "",
    ].filter(Boolean);
    const message = error.reason === "recovery_member_set_drift" || error.code === "recovery_member_set_drift"
      ? "恢复草稿的成员资料与来源不一致，暂不能确认；请核对并保留原 SKU、售价、数量和包装。"
      : "请求未完成";
    return `${message}${details.length ? `（${details.join("；")}）` : ""}若请求结果未知，请先核对服务器状态，不要重复提交。`;
  }
  return error instanceof Error ? error.message : "请求未完成，请核对当前状态。";
}
function isChecksFailed(error: unknown): error is ApiError {
  return error instanceof ApiError && error.status === 409
    && error.code === "invalid_state" && error.reason === "checks_failed";
}
function failedChecks(value: unknown): boolean {
  return Array.isArray(value) && value.some((item) => record(item).ok === false);
}
function checksFailedText(error: ApiError): string {
  const details = [
    typeof error.status === "number" ? `HTTP ${error.status}` : "",
    error.code ? `错误码 ${error.code}` : "",
    error.reason ? `原因 ${error.reason}` : "",
    error.requestId ? `请求 ID ${error.requestId}` : "",
  ].filter(Boolean);
  return `确认未提交：服务器确认计划仍为草稿，且发布校验未通过。请核对下方失败项、修正后再明确确认。${details.length ? `（${details.join("；")}）` : ""}`;
}
function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    draft: "草稿", confirmed: "已确认", queued: "排队中", sending: "提交中",
    succeeded: "已完成", failed: "失败", unknown: "结果待核对", canceled: "已取消",
  };
  return labels[status] ?? `状态：${status}`;
}
function bodyFingerprint(body: unknown): string { return JSON.stringify(body); }
function recoveryReviewToken(planId: string, preview: Record<string, unknown> | null): string {
  return bodyFingerprint({ planId, fingerprint: preview?.source_fingerprint, differences: preview?.differences });
}
function actionKey(actor: string, draftId: string, planId: string, action: ActionName): string {
  return intentStorageKey(actor, draftId, planId, action);
}
function storedAction(actor: string, draftId: string, planId: string): ActionName | "" {
  const actions: ActionName[] = planId
    ? ["confirm-plan", "retry-media", "prepare-media"]
    : ["link-draft", "save-plan"];
  return actions.find((action) => loadIntent(actionKey(actor, draftId, action === "link-draft" || action === "save-plan" ? "new" : planId, action))) || "";
}
function intentIdentity(actor: string, draftId: string, planId: string, action: ActionName | ""): string {
  const scopePlan = action === "save-plan" || action === "link-draft" ? "draft" : planId;
  return `${actor}\u0000${draftId}\u0000${scopePlan}`;
}
async function derivedPlanId(actor: string, idempotencyKey: string): Promise<string> {
  const source = `channel.plan\0${actor.trim()}\0${idempotencyKey.trim()}`;
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(source));
  const hex = [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  return `channel.plan-${hex.slice(0, 48)}`;
}

function summaryText(value: unknown): string {
  return typeof value === "string" && value.trim() ? value : typeof value === "number" && Number.isFinite(value) ? String(value) : "未知";
}

function ConfirmationSummary({ plan, snapshot, waiting }: { plan: ServerPlan | null; snapshot: PublishDraftSnapshot; waiting: boolean }) {
  // Once a plan exists, do not fill missing plan facts with potentially newer draft values.
  const source = plan ? record(plan) : waiting ? {} : record(snapshot);
  const members = plan ? plan.members : waiting ? [] : Array.isArray(snapshot.selected) ? snapshot.selected : [];
  const pricing = plan ? record(plan.content.paris_pricing) : record(source.parisPricing ?? source.paris_pricing);
  const primary = pricing.store_price_id ?? pricing.storePriceId;
  const selected = plan ? [primary, ...(Array.isArray(pricing.additional_store_price_ids) ? pricing.additional_store_price_ids : [])]
    : pricing.selectedStorePriceIds ?? pricing.selected_store_price_ids ?? [primary];
  const sites = Array.isArray(selected) ? [...new Set(selected.filter((id): id is string => typeof id === "string" && Boolean(id.trim())))] : [];
  const overrides = record(pricing.price_overrides ?? pricing.priceOverrides);
  const packagingId = source.packaging_id ?? source.packagingId;
  const packagingVersion = source.packaging_version ?? source.packagingVersion;
  return <section aria-label="发布确认摘要" className="publish-submit__card publish-submit__summary">
    <h3>发布确认摘要</h3>
    <p>{plan ? "以下为已保存计划内容。" : waiting ? "正在读取已关联计划，暂不使用草稿值代替。" : "以下为当前草稿，确认提交前以保存后的计划为准。"}</p>
    <dl>
      <dt>账号</dt><dd>{summaryText(plan ? source.channel_account_key : source.accountKey)}</dd>
      <dt>所选站点</dt><dd>{sites.length ? sites.map((id) => `${id}${id === primary ? "（主站价目 ID）" : "（站点价目 ID）"}`).join("；") : "未知 / 未选择（当前内容未提供站点）"}</dd>
      <dt>销售包装</dt><dd>{summaryText(packagingId) !== "未知" ? `${summaryText(packagingId)} · 版本 ${summaryText(packagingVersion)}` : waiting ? "未知" : "未选择销售包装"}</dd>
    </dl>
    {members.length ? <table><caption>销售项售价与数量</caption><thead><tr>
      <th scope="col">销售身份 / SKU</th><th scope="col">变体</th><th scope="col">包装名称</th><th scope="col">售价（CLP）</th><th scope="col">发布数量 / 销售套数</th><th scope="col">每套实物件数</th>
    </tr></thead><tbody>{members.map((raw, index) => {
      const member = record(raw);
      const identity = member.sale_identity ?? member.internal_sku;
      const price = plan ? member.price_clp : member.price_clp ?? member.price;
      const quantity = plan ? member.publish_quantity : member.publish_quantity ?? member.qty;
      const units = plan ? member.units_per_sale : member.units_per_sale ?? member.units;
      return <tr key={index}><th scope="row">{summaryText(identity)}</th><td>{summaryText(member.variant_key)}</td>
        <td>{summaryText(member.packaging_name)}</td><td>{summaryText(price)}
          {sites.filter((id) => id !== primary).map((id) => {
            const override = record(overrides[id])[typeof identity === "string" ? identity : ""];
            const useOverride = plan || pricing.samePrice === false;
            return <div key={id}>{id}：{summaryText(useOverride && override !== undefined ? override : price)} CLP{!useOverride || override === undefined ? "（沿用主站）" : ""}</div>;
          })}</td><td>{summaryText(quantity)}</td><td>{summaryText(units)}</td></tr>;
    })}</tbody></table> : <p>销售项：未知 / 未选择</p>}
  </section>;
}

export function PublishSubmitSection(props: PublishSubmitSectionProps) {
  const { snapshot, draftId, draftVersion, role, channel, planId: linkedPlanId, onChange, onPersist, onLinked, onPlanState, requestedCostingMember, onEditAttributes, onBusyChange, onWriteLockChange, disabled } = props;
  const actor = useMemo(() => actorId(), []);
  const actorReady = Boolean(actor && actor !== "anonymous");
  const [plan, setPlan] = useState<ServerPlan | null>(null);
  const [media, setMedia] = useState<Record<string, unknown> | null>(null);
  const [recovery, setRecovery] = useState<Record<string, unknown> | null>(null);
  const [recoveryCheckRecord, setRecoveryCheckRecord] = useState<{ planId: string; status: RecoveryCheck } | null>(null);
  const [recoveryRetry, setRecoveryRetry] = useState(0);
  const [recoveryReviewedKey, setRecoveryReviewedKey] = useState("");
  const [recoveryReason, setRecoveryReason] = useState("");
  const [manualNotFound, setManualNotFound] = useState(false);
  const [duplicateRiskAcknowledged, setDuplicateRiskAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const active = useRef(true);
  const operationLock = useRef(false);
  const versionRef = useRef(draftVersion);
  const snapshotRef = useRef(snapshot);
  const planId = plan?.plan_id || linkedPlanId || "";
  const [unknownIntent, setUnknownIntent] = useState<{ identity: string; action: ActionName | "" }>(() => {
    const action = storedAction(actor, draftId, linkedPlanId || "");
    return { identity: intentIdentity(actor, draftId, linkedPlanId || "", action), action };
  });
  const unknownAction = unknownIntent.identity === intentIdentity(actor, draftId, planId, unknownIntent.action) ? unknownIntent.action : "";
  const planStatus = plan?.status;
  const editable = actorReady && roleCanEdit(role) && !disabled && !linkedPlanId;
  const canPublish = actorReady && roleCanPublish(role) && !disabled;
  const parsedReadiness = mediaReadiness(media);
  const ready = parsedReadiness && record(media).plan_id === planId ? parsedReadiness : null;
  const canPrepareMedia = !ready?.ready && (media === null || Boolean(ready && ready.failed === 0 && ready.pending === 0 && ready.unknown === 0));
  const canRetryFailedMedia = Boolean(ready && ready.failed > 0 && ready.retryableFailed > 0 && ready.unknown === 0
    && ready.pending === 0 && /^[0-9a-f]{64}$/.test(ready.retryToken));
  const isParis = (plan?.channel || channel).toLowerCase().includes("paris");
  const recoveryCheck: RecoveryCheck = !isParis ? "not-recovery"
    : recoveryCheckRecord?.planId === planId ? recoveryCheckRecord.status : "loading";
  const needsRecovery = recoveryCheck === "ready" && Boolean(recovery && recovery.source_plan_id);
  const recoveryFingerprint = typeof recovery?.source_fingerprint === "string" ? recovery.source_fingerprint : "";
  const recoveryUnsafe = recovery?.source_changed_since_draft === true;
  const canConfirmRecovery = !isParis || recoveryCheck === "not-recovery" || (recoveryCheck === "ready" && (!needsRecovery || (!recoveryUnsafe && recoveryReviewedKey === recoveryReviewToken(planId, recovery)
    && Boolean(recoveryFingerprint) && Boolean(recoveryReason.trim())
    && (recovery?.attestation_required !== true || (role.trim().toLowerCase() === "admin" && manualNotFound && duplicateRiskAcknowledged)))));

  useEffect(() => { active.current = true; return () => { active.current = false; }; }, []);
  useLayoutEffect(() => { versionRef.current = draftVersion; snapshotRef.current = snapshot; }, [draftVersion, snapshot]);
  useLayoutEffect(() => {
    onWriteLockChange?.(busy || Boolean(unknownAction) || Boolean(planId && !plan) || Boolean(planStatus && planStatus !== "draft"));
  }, [busy, unknownAction, planId, plan, planStatus, onWriteLockChange]);

  const setActionBusy = useCallback((value: boolean) => {
    operationLock.current = value;
    setBusy(value);
    onBusyChange?.(value);
  }, [onBusyChange]);

  useEffect(() => {
    const pending = storedAction(actor, draftId, planId);
    if (!pending) return;
    let cancelled = false;
    const timer = window.setTimeout(() => { if (!cancelled) setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, pending), action: pending }); }, 0);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [actor, draftId, planId]);

  const acceptPlanData = useCallback((data: Record<string, unknown>) => {
    const nextPlan = record(data.plan) as ServerPlan;
    if (!nextPlan.plan_id) {
      setPlan(null);
      setMedia(null);
      onPlanState?.(linkedPlanId || "", "error", null);
      return;
    }
    if ((linkedPlanId && nextPlan.plan_id !== linkedPlanId)
        || nextPlan.channel_account_key !== snapshot.accountKey || nextPlan.product_key !== snapshot.productKey
        || nextPlan.source_revision_id !== String(snapshot.revisionId ?? snapshot.sourceRevisionId ?? snapshot.source_revision_id ?? "")
        || nextPlan.channel.trim().toLowerCase() !== channel.trim().toLowerCase()) {
      setPlan(null);
      setMedia(null);
      setError("发布计划与当前草稿的账号、商品、Revision 或渠道不匹配；已停止处理。");
      onPlanState?.(linkedPlanId || nextPlan.plan_id, "error", null);
      return;
    }
    setPlan(nextPlan);
    setMedia(data.media_preparation && typeof data.media_preparation === "object" ? record(data.media_preparation) : null);
    onPlanState?.(nextPlan.plan_id, "ready", nextPlan);
    if (nextPlan.status !== "draft") setNotice(`发布计划${statusLabel(nextPlan.status)}，当前只读。`);
  }, [snapshot.accountKey, snapshot.productKey, snapshot.revisionId, snapshot.sourceRevisionId, snapshot.source_revision_id, channel, linkedPlanId, onPlanState]);

  const refreshPlan = useCallback(async (id: string, signal?: AbortSignal) => {
    const data = await getPlan(id, signal);
    if (active.current && !signal?.aborted) acceptPlanData(data as Record<string, unknown>);
    return data;
  }, [acceptPlanData]);

  useEffect(() => {
    if (!linkedPlanId) {
      onPlanState?.("", "idle", null);
      void Promise.resolve().then(() => { if (active.current) { setPlan(null); setMedia(null); setRecovery(null); } });
      return;
    }
    onPlanState?.(linkedPlanId, "loading", null);
    const controller = new AbortController();
    void getPlan(linkedPlanId, controller.signal).then((data) => {
      if (active.current && !controller.signal.aborted) acceptPlanData(data as Record<string, unknown>);
    }).catch((cause: unknown) => {
      if (active.current && !controller.signal.aborted) {
        setError(errorText(cause));
        onPlanState?.(linkedPlanId, "error", null);
      }
    });
    return () => controller.abort();
  }, [linkedPlanId, acceptPlanData, onPlanState]);

  const persistSnapshotIntent = useCallback(async (action: ActionName, body: Record<string, unknown>, key: string) => {
    const nextSnapshot = structuredClone(snapshot);
    // Request recovery belongs to actor-bound session storage; it is not a
    // field in the server draft snapshot contract.
    delete nextSnapshot.publishSubmitIntent;
    if (!saveIntent(actionKey(actor, draftId, linkedPlanId || "new", action), {
      action, key, body, planId: linkedPlanId || "", status: "pending",
    })) throw new Error("浏览器无法保存本次请求的恢复信息；请检查存储空间后重试。");
    onChange(nextSnapshot);
    const result = await onPersist(nextSnapshot);
    if (!result || !Number.isSafeInteger(result.version) || result.version < 0) {
      throw new Error("发布计划尚未保存到草稿；已停止发送计划请求。请先恢复草稿保存状态。");
    }
    versionRef.current = result.version;
    return result.version;
  }, [snapshot, actor, draftId, linkedPlanId, onChange, onPersist]);

  const runPlanSave = useCallback(async (replay?: StoredIntent) => {
    if (!actorReady || !roleCanEdit(role) || disabled || (unknownAction && !replay) || (operationLock.current && !replay)) return;
    setError(""); setNotice(""); setActionBusy(true); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" });
    const originalSnapshot = JSON.stringify(snapshot);
    let savedPlanId = plan?.plan_id || "";
    let linking = false;
    let planRequestSent = false;
    let pendingStorageKey = "";
    try {
      let buildContext: Parameters<typeof buildPlanDraftBody>[1] = { channel };
      if (!replay) {
        let publishingModel: "legacy" | "user_product" | undefined;
        if (channel === "mercado_libre") publishingModel = await loadSubmitAccountModel(snapshot.accountKey);
        const packagingId = String(snapshot.packagingId ?? snapshot.packaging_id ?? "").trim();
        const rawPackagingVersion = snapshot.packagingVersion ?? snapshot.packaging_version;
        if (packagingId) {
          if (!Number.isInteger(rawPackagingVersion)) throw new Error("已选包装缺少有效版本，请重新读取包装。");
          const read = await loadSubmitPackaging(snapshot.productKey, packagingId, Number(rawPackagingVersion));
          buildContext = { channel, publishingModel, packaging: read.item, packagingRevisionId: read.revisionId };
        } else buildContext = { channel, publishingModel };
        if (JSON.stringify(snapshotRef.current) !== originalSnapshot) throw new Error("草稿在保存前发生变化；未写入计划。请完成当前编辑后再次保存。");
      }
      const body = replay?.body ?? buildPlanDraftBody(snapshot, buildContext);
      const key = replay?.key ?? newSubmitKey("save-plan");
      const expectedPlanId = savedPlanId || await derivedPlanId(actor, key);
      if (!replay) {
        const persistedBody = { ...body, _plan_id_for_recovery: expectedPlanId };
        await persistSnapshotIntent("save-plan", persistedBody, key);
        pendingStorageKey = actionKey(actor, draftId, linkedPlanId || "new", "save-plan");
      }
      let alreadyCreated: ServerPlan | null = null;
      if (replay && !savedPlanId) {
        try {
          const current = await getPlan(replay.planId || expectedPlanId);
          const existing = record(current.plan) as ServerPlan;
          if (existing.plan_id) { setPlan(existing); savedPlanId = existing.plan_id; alreadyCreated = existing; }
        } catch (cause) {
          if (!(cause instanceof ApiError && cause.status === 404)) throw cause;
        }
      }
      const cleanBody = Object.fromEntries(Object.entries(body).filter(([key]) => key !== "_plan_id_for_recovery"));
      planRequestSent = !alreadyCreated;
      const data = alreadyCreated ? { plan: alreadyCreated } : savedPlanId
        ? await updatePlan(savedPlanId, cleanBody, key)
        : await createPlan(cleanBody, key);
      const saved = record(data.plan) as ServerPlan;
      if (!saved.plan_id) throw new Error("服务返回的计划身份无法识别，请刷新核对。");
      if (saved.channel_account_key !== snapshot.accountKey || saved.product_key !== snapshot.productKey
          || saved.source_revision_id !== String(snapshot.revisionId ?? snapshot.sourceRevisionId ?? snapshot.source_revision_id ?? "")
          || saved.channel.trim().toLowerCase() !== channel.trim().toLowerCase()) {
        throw new Error("服务返回的计划与当前草稿身份不匹配，已停止关联。");
      }
      setPlan(saved); savedPlanId = saved.plan_id;
      clearIntent(actionKey(actor, draftId, linkedPlanId || "new", "save-plan"));
      if (!linkedPlanId) {
        const linkBody = { expected_version: versionRef.current, plan_id: savedPlanId };
        const linkKey = newSubmitKey("link-draft");
        const linkIntent: StoredIntent = { action: "link-draft", key: linkKey, body: linkBody, planId: savedPlanId, status: "pending" };
        const storageKey = actionKey(actor, draftId, "new", "link-draft");
        if (!saveIntent(storageKey, linkIntent)) throw new Error("发布计划已保存，但浏览器无法保存关联恢复信息；请刷新草稿核对后再继续。");
        linking = true;
        const linked = await linkDraft({ draftId, expectedVersion: versionRef.current, planId: savedPlanId, idempotencyKey: linkKey });
        if (linked.plan_id !== savedPlanId || linked.draft_id !== draftId) throw new Error("草稿关联响应与当前计划不一致，请刷新核对。");
        clearIntent(storageKey);
        onLinked?.(savedPlanId);
        setNotice("计划已保存并关联到草稿。媒体准备需要单独确认。 ");
      } else setNotice("计划草稿已保存。");
      try { await refreshPlan(savedPlanId); } catch { /* The saved response remains authoritative for this turn. */ }
    } catch (cause) {
      setError(errorText(cause));
      const unknown = linking ? "link-draft" : planRequestSent ? "save-plan" : "";
      setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, unknown), action: unknown });
      if (!planRequestSent && !linking && pendingStorageKey) clearIntent(pendingStorageKey);
      if (savedPlanId) {
        try { await refreshPlan(savedPlanId); setNotice("已读取计划状态；若请求仍未完成，只能使用原请求恢复。"); } catch { /* preserve original error */ }
      }
    } finally { setActionBusy(false); }
  }, [plan, snapshot, channel, actorReady, role, disabled, unknownAction, operationLock, setActionBusy, persistSnapshotIntent, linkedPlanId, actor, draftId, onLinked, refreshPlan, planId]);

  const runMediaPrepare = useCallback(async (replay?: StoredIntent) => {
    if (!planId || !actorReady || !roleCanPublish(role) || disabled || (unknownAction && !replay) || (operationLock.current && !replay)) return;
    setError(""); setActionBusy(true); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" });
    const key = replay?.key ?? newSubmitKey("prepare-media");
    const body = replay?.body ?? { action: "prepare" };
    const storageKey = actionKey(actor, draftId, planId, "prepare-media");
    const intent: StoredIntent = replay ?? { action: "prepare-media", key, body, planId, status: "pending" };
    if (!replay && !saveIntent(storageKey, intent)) { setActionBusy(false); setError("浏览器无法保存媒体请求的恢复信息；未发送请求。"); return; }
    try {
      const result = await preparePlanMedia(planId, key);
      setMedia(record(result)); clearIntent(storageKey); setNotice("媒体准备已完成。请检查准备状态后再确认发布。");
    } catch (cause) {
      setError(errorText(cause)); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, "prepare-media"), action: "prepare-media" });
      try { await refreshPlan(planId); setNotice("已刷新服务器状态。媒体写入结果未知时不会自动重复准备。"); } catch { /* state remains unknown */ }
      if (replay) saveIntent(storageKey, { ...intent, status: "unknown" });
    } finally { setActionBusy(false); }
  }, [planId, actorReady, role, disabled, unknownAction, operationLock, actor, draftId, refreshPlan, setActionBusy]);

  const runMediaRetry = useCallback(async (replay?: StoredIntent) => {
    if (!planId || !actorReady || !roleCanPublish(role) || disabled || (unknownAction && !replay) || (operationLock.current && !replay)) return;
    const current = mediaReadiness(media);
    const retryToken = typeof replay?.body.expected_retry_token === "string" ? replay.body.expected_retry_token : current?.retryToken || "";
    if (!/^[0-9a-f]{64}$/.test(retryToken)) { setError("媒体重试凭据缺失或格式无效；未发送重试请求。"); return; }
    setError(""); setActionBusy(true); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" });
    const key = replay?.key ?? newSubmitKey("retry-media");
    const body = replay?.body ?? { action: "retry_failed", expected_retry_token: retryToken };
    const storageKey = actionKey(actor, draftId, planId, "retry-media");
    const intent: StoredIntent = replay ?? { action: "retry-media", key, body, planId, status: "pending" };
    if (!replay && !saveIntent(storageKey, intent)) { setActionBusy(false); setError("浏览器无法保存媒体重试恢复信息；未发送请求。"); return; }
    try {
      const result = await retryFailedPlanMedia(planId, retryToken, key);
      setMedia(record(result)); clearIntent(storageKey); setNotice("失败媒体已按当前恢复凭据重试；请再次检查完整状态。");
    } catch (cause) {
      setError(errorText(cause)); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, "retry-media"), action: "retry-media" });
      try { await refreshPlan(planId); } catch { /* state remains unknown */ }
      saveIntent(storageKey, { ...intent, status: "unknown" });
    } finally { setActionBusy(false); }
  }, [planId, media, actorReady, role, disabled, unknownAction, operationLock, actor, draftId, refreshPlan, setActionBusy]);

  useEffect(() => {
    if (!planId || !isParis) return;
    const controller = new AbortController();
    void getRecoveryPreview(planId, controller.signal).then((value) => {
      if (controller.signal.aborted || !active.current) return;
      const preview = value as Record<string, unknown>;
      if (typeof preview.source_plan_id !== "string" || typeof preview.source_fingerprint !== "string") {
        setRecoveryCheckRecord({ planId, status: "error" });
        setError("Paris 恢复资格响应不完整；确认已禁用，请重新核对。");
        return;
      }
      setRecovery(preview);
      setRecoveryCheckRecord({ planId, status: "ready" });
      setRecoveryReviewedKey("");
      setError("");
    }).catch((cause: unknown) => {
      if (controller.signal.aborted || !active.current) return;
      if (cause instanceof ApiError && cause.reason === "not_recovery_plan") {
        setRecoveryCheckRecord({ planId, status: "not-recovery" });
        setError("");
      } else {
        setRecoveryCheckRecord({ planId, status: "error" });
        setError(errorText(cause));
      }
    });
    return () => controller.abort();
  }, [planId, isParis, recoveryRetry]);

  const runConfirm = useCallback(async (replay?: StoredIntent) => {
    if (!planId || !actorReady || !canPublish || !canConfirmRecovery || (unknownAction && !replay)
        || (operationLock.current && !replay)) return;
    setError(""); setActionBusy(true); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" });
    const body = replay?.body ?? {
      action: "confirm",
      ...(needsRecovery ? { recovery_confirmation: {
        expected_source_fingerprint: recoveryFingerprint,
        manual_not_found: manualNotFound,
        duplicate_risk_acknowledged: duplicateRiskAcknowledged,
        reason: recoveryReason.trim(),
      } } : {}),
    };
    const key = replay?.key ?? newSubmitKey("confirm-plan");
    const storageKey = actionKey(actor, draftId, planId, "confirm-plan");
    const intent: StoredIntent = replay ?? { action: "confirm-plan", key, body, planId, status: "pending" };
    if (!replay && !saveIntent(storageKey, intent)) { setActionBusy(false); setError("浏览器无法保存确认请求的恢复信息；未发送请求。"); return; }
    let confirmRequestSent = false;
    try {
      if (needsRecovery) {
        const fresh = await getRecoveryPreview(planId) as Record<string, unknown>;
        if (fresh.source_changed_since_draft === true || recoveryReviewToken(planId, fresh) !== recoveryReviewToken(planId, recovery)) {
          setRecovery(fresh); setError("恢复来源指纹已变化。请重新查看预览并确认后再提交。"); return;
        }
      }
      confirmRequestSent = true;
      await confirmPlan(planId, body, key);
      clearIntent(storageKey);
      const latest = await refreshPlan(planId);
      const latestPlan = record(latest.plan) as ServerPlan;
      setNotice(`确认请求已接受，计划${statusLabel(latestPlan.status)}。`);
    } catch (cause) {
      const isKnownChecksFailure = confirmRequestSent && isChecksFailed(cause);
      if (isKnownChecksFailure) {
        try {
          const latest = await refreshPlan(planId);
          const current = record(latest.plan) as ServerPlan;
          const identityMatches = current.plan_id === planId
            && current.channel.trim().toLowerCase() === channel.trim().toLowerCase()
            && current.channel_account_key === snapshot.accountKey
            && current.product_key === snapshot.productKey
            && current.source_revision_id === String(snapshot.revisionId ?? snapshot.sourceRevisionId ?? snapshot.source_revision_id ?? "");
          if (identityMatches && current.status === "draft" && failedChecks(current.validation)) {
            clearIntent(storageKey);
            setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" });
            setError(checksFailedText(cause));
            setNotice("服务器已明确拒绝本次确认，未创建发布任务。草稿可修正后再次确认。");
            return;
          }
        } catch { /* a failed read cannot prove a terminal validation rejection */ }
      }
      setError(errorText(cause)); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, "confirm-plan"), action: "confirm-plan" });
      if (isKnownChecksFailure) {
        // The precise rejection did not prove the result if the read-back was
        // missing, mismatched, non-draft, or lacked a failed check.
        saveIntent(storageKey, { ...intent, status: "unknown" });
      } else {
        try {
          const latest = await refreshPlan(planId);
          const current = record(latest.plan) as ServerPlan;
          if (current.status !== "draft") { setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" }); setNotice(`已从服务器读取：计划${statusLabel(current.status)}，不会重复确认。`); clearIntent(storageKey); }
          else saveIntent(storageKey, { ...intent, status: "unknown" });
        } catch { saveIntent(storageKey, { ...intent, status: "unknown" }); }
      }
    } finally { setActionBusy(false); }
  }, [planId, actorReady, canPublish, canConfirmRecovery, unknownAction, operationLock, needsRecovery, recoveryFingerprint, recovery, manualNotFound, duplicateRiskAcknowledged, recoveryReason, actor, draftId, refreshPlan, setActionBusy, channel, snapshot.accountKey, snapshot.productKey, snapshot.revisionId, snapshot.sourceRevisionId, snapshot.source_revision_id]);

  const recoverIntent = useCallback(async (action: ActionName) => {
    if (operationLock.current || !actorReady || (disabled && (!plan || plan.status === "draft"))
        || ((action === "save-plan" || action === "link-draft") ? !roleCanEdit(role) : !roleCanPublish(role))) return;
    setActionBusy(true);
    try {
    if (disabled && plan && plan.status !== "draft" && planId && action !== "save-plan" && action !== "link-draft") {
      const current = await refreshPlan(planId);
      const currentPlan = record(current.plan) as ServerPlan;
      if (currentPlan.status !== "draft") {
        clearIntent(actionKey(actor, draftId, planId, action));
        setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" });
        setNotice(`当前计划${statusLabel(currentPlan.status)}；已完成只读核对，不会重新发送请求。`);
      } else {
        setNotice("已只读核对服务器状态；当前计划仍为草稿，但工作台条件未就绪，原请求保留且未重新发送。");
      }
      return;
    }
    if (action === "save-plan") {
      const pending = loadIntent(actionKey(actor, draftId, linkedPlanId || "new", action));
      if (!pending) { setError("没有可恢复的原请求记录。请刷新草稿核对。"); return; }
      if (linkedPlanId) {
        try { await refreshPlan(linkedPlanId); setNotice("已读取计划状态；原请求仍待核对。"); }
        catch (cause) { setError(errorText(cause)); }
        return;
      }
      await runPlanSave(pending);
    } else if (action === "prepare-media") {
      let currentReady = false;
      if (planId) {
        try {
          const current = await refreshPlan(planId);
          currentReady = mediaReadiness(current.media_preparation)?.ready === true;
        } catch (cause) { setError(errorText(cause)); return; }
      }
      if (currentReady) {
        clearIntent(actionKey(actor, draftId, planId, action)); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" });
        setNotice("服务器已确认媒体准备就绪；未重复发送准备请求。"); return;
      }
      const pending = loadIntent(actionKey(actor, draftId, planId, action));
      if (pending && planId) await runMediaPrepare(pending);
    } else if (action === "retry-media") {
      if (planId) {
        try {
          const current = await refreshPlan(planId);
          const status = mediaReadiness(current.media_preparation);
          const pending = loadIntent(actionKey(actor, draftId, planId, action));
          if (status?.ready) { clearIntent(actionKey(actor, draftId, planId, action)); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" }); setNotice("服务器已确认媒体就绪；未重复重试。"); return; }
          if (!status || status.pending > 0 || status.unknown > 0 || status.retryToken !== pending?.body.expected_retry_token) {
            setError("媒体状态或重试凭据已变化；未重复发送重试请求。"); return;
          }
        } catch (cause) { setError(errorText(cause)); return; }
      }
      const pending = loadIntent(actionKey(actor, draftId, planId, action));
      if (pending && planId) await runMediaRetry(pending);
    } else if (action === "confirm-plan" && planId) {
      try {
        const current = await refreshPlan(planId);
        const currentPlan = record(current.plan) as ServerPlan;
        if (currentPlan.status !== "draft") { setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" }); setNotice(`当前计划${statusLabel(currentPlan.status)}；不会再次发送确认。`); return; }
        const pending = loadIntent(actionKey(actor, draftId, planId, action));
        if (pending) await runConfirm(pending);
      } catch (cause) { setError(errorText(cause)); }
    } else if (action === "link-draft") {
      try {
        const pending = loadIntent(actionKey(actor, draftId, "new", action));
        if (!pending || !pending.planId || pending.planId !== String(pending.body.plan_id ?? "")
            || typeof pending.body.expected_version !== "number" || !Number.isSafeInteger(pending.body.expected_version)) {
          setError("关联恢复信息不完整；已停止发送。请刷新草稿核对。"); return;
        }
        const expectedPlan = await refreshPlan(pending.planId);
        const expectedPlanRecord = record(expectedPlan.plan) as ServerPlan;
        if (expectedPlanRecord.plan_id !== pending.planId || expectedPlanRecord.status !== "draft"
            || expectedPlanRecord.channel_account_key !== snapshot.accountKey || expectedPlanRecord.product_key !== snapshot.productKey
            || expectedPlanRecord.source_revision_id !== String(snapshot.revisionId ?? snapshot.sourceRevisionId ?? snapshot.source_revision_id ?? "")
            || expectedPlanRecord.channel.trim().toLowerCase() !== channel.trim().toLowerCase()) {
          setError("关联计划身份或状态与草稿不匹配；已停止恢复。"); return;
        }
        const draft = await getSubmitDraft(draftId);
        if (draft.plan_id) {
          if (pending && draft.plan_id !== pending.planId) { setError("草稿已关联到其他计划，身份不匹配；已停止恢复。"); return; }
          clearIntent(actionKey(actor, draftId, "new", action));
          onLinked?.(draft.plan_id); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" }); setNotice("已读取到草稿关联计划。"); return;
        }
        const expectedVersion = Number(pending.body.expected_version);
        if (draft.version !== expectedVersion) {
          setError("草稿版本已变化；关联请求的 CAS 条件失效，未重新发送。请刷新草稿后核对。");
          return;
        }
        const linked = await linkDraft({ draftId, expectedVersion, planId: pending.planId, idempotencyKey: pending.key });
        if (linked.draft_id !== draftId || linked.plan_id !== pending.planId) {
          setError("关联响应与原请求不一致；已停止恢复，请刷新草稿核对。"); return;
        }
        clearIntent(actionKey(actor, draftId, "new", action)); setUnknownIntent({ identity: intentIdentity(actor, draftId, planId, ""), action: "" }); onLinked?.(pending.planId);
      } catch (cause) { setError(errorText(cause)); }
    }
    } finally { setActionBusy(false); }
  }, [operationLock, actorReady, disabled, role, plan, setActionBusy, actor, draftId, linkedPlanId, planId, refreshPlan, runPlanSave, runMediaPrepare, runMediaRetry, runConfirm, onLinked, snapshot.accountKey, snapshot.productKey, snapshot.revisionId, snapshot.sourceRevisionId, snapshot.source_revision_id, channel]);

  const prepare = () => void runMediaPrepare();
  const confirm = () => void runConfirm();
  const parisDescriptionMissingField = isParis && typeof snapshot.description === "string"
    && Boolean(snapshot.description.trim()) && !opaqueToken(snapshot.parisDescriptionAttributeId);
  const canSave = editable && !busy && !unknownAction && !parisDescriptionMissingField && (!plan || plan.status === "draft");
  const mediaText = ready ? `共 ${ready.total} 项 · 缺失 ${ready.missing} · 准备中 ${ready.pending} · 失败 ${ready.failed} · 未知 ${ready.unknown}` : "尚无媒体准备记录";
  const diffs = Array.isArray(recovery?.differences) ? recovery!.differences as Record<string, unknown>[] : [];

  return (
    <section className="publish-submit" aria-labelledby="publish-submit-title">
      <header className="publish-submit__header">
        <div><p className="publish-submit__eyebrow">发布前检查</p><h2 id="publish-submit-title">保存与提交</h2></div>
        {plan && <span className={`publish-submit__status publish-submit__status--${plan.status}`}>{statusLabel(plan.status)}</span>}
      </header>
      <p className="publish-submit__intro">先保存发布计划并关联当前草稿，再单独准备渠道图片；只有准备状态完整后才能确认提交。</p>
      {error && <p className="publish-submit__alert" role="alert">{error}</p>}
      {Array.isArray(plan?.validation) && plan.validation.length > 0 && <section aria-label="服务端发布校验">
        <h3>服务端发布校验</h3>
        <ul>{plan.validation.map((check, index) => <li key={String(check.check ?? index)}>
          {check.ok === true ? "通过" : "未通过"} · {String(check.check ?? "校验项")}
          {typeof check.message === "string" && check.message && <p>{check.message}</p>}
          {check.ok !== true && check.check === "category_schema" && onEditAttributes && <button type="button" disabled={busy || Boolean(unknownAction)} onClick={() => {
            const message = typeof check.message === "string" ? check.message : "";
            const prefix = "缺少官方必填属性：";
            const idsText = message.startsWith(prefix) ? (message.slice(prefix.length).split(/[（(；;]/, 1)[0] ?? "") : "";
            const ids = idsText.split(/[,，、]+/).map((id) => id.trim()).filter(Boolean);
            const exactIds = ids.length > 0 && ids.every((id) => /^[A-Z0-9_]+$/.test(id)) ? ids : undefined;
            onEditAttributes(exactIds);
          }}>返回第 2 步检查商品属性</button>}
        </li>)}</ul>
      </section>}
      {!actorReady && <p className="publish-submit__alert" role="alert">无法核对当前操作身份；发布写入已禁用，请刷新登录状态后重试。</p>}
      {notice && <p className="publish-submit__notice" role="status">{notice}</p>}
      {plan && <div className="publish-submit__card"><div><strong>发布计划</strong><span>{plan.plan_id}</span></div><div><strong>渠道</strong><span>{plan.channel}</span></div><div><strong>商品</strong><span>{plan.product_key}</span></div></div>}
      <ConfirmationSummary plan={plan} snapshot={snapshot} waiting={Boolean(linkedPlanId && !plan)} />
      {!plan && parisDescriptionMissingField && <p className="publish-submit__alert" role="alert">Paris 商品描述尚未映射到当前官方可写文本字段；请返回“发布内容”选择字段。若当前类目没有可写字段，请调整类目或清空描述后再保存计划。</p>}
      <PlanCostingSection plan={plan} channel={plan?.channel || channel} draftId={draftId}
        requestedMember={requestedCostingMember} disabled={busy} />
      {!plan && <div className="publish-submit__actions"><button type="button" className="publish-submit__primary" disabled={!canSave} onClick={() => void runPlanSave()}>{busy ? "处理中…" : "保存计划并关联草稿"}</button></div>}
      {plan && <>
        <div className="publish-submit__card publish-submit__media"><div><strong>图片准备状态</strong><span>{mediaText}</span></div>
          {ready?.ready ? <span className="publish-submit__ready">已就绪</span> : <span className="publish-submit__pending">未就绪</span>}
        </div>
        {plan.status === "draft" && <div className="publish-submit__actions">
          {canPrepareMedia && <button type="button" disabled={busy || Boolean(unknownAction) || !canPublish || !planId} onClick={prepare}>明确准备渠道图片</button>}
          {canRetryFailedMedia && <button type="button" disabled={busy || Boolean(unknownAction) || !canPublish || !planId} onClick={() => void runMediaRetry()}>明确重试失败图片</button>}
          {!canPrepareMedia && !canRetryFailedMedia && !ready?.ready && <span className="publish-submit__pending">媒体存在待核对或不可自动重试状态</span>}
          <button type="button" className="publish-submit__primary" disabled={busy || Boolean(unknownAction) || !canPublish || !ready?.ready || !canConfirmRecovery} onClick={confirm}>确认并提交发布任务</button>
        </div>}
      </>}
      {unknownAction && <div className="publish-submit__recovery" role="group" aria-label="恢复未确认的请求">
        <p>上次请求结果需要核对。先核对服务器状态；若原请求尚未完成，仅使用原请求键和正文恢复，不另建请求。</p>
        <button type="button" disabled={busy || !actorReady || (disabled && (!plan || plan.status === "draft")) || ((unknownAction === "save-plan" || unknownAction === "link-draft") ? !roleCanEdit(role) : !roleCanPublish(role))} onClick={() => void recoverIntent(unknownAction)}>核对原请求</button>
      </div>}
      {needsRecovery && <div className="publish-submit__recovery-preview">
        <h3>Paris 恢复发布核对</h3>
        {recoveryUnsafe ? <p className="publish-submit__alert">来源指纹已变化，当前不能确认。</p> : <>
          <p>来源计划：<code>{String(recovery?.source_plan_id || "")}</code>。所选失败或未知记录：{Array.isArray(recovery?.source_submission_ids) ? recovery!.source_submission_ids.length : 0} 项。</p>
          {diffs.length > 0 && <ul className="publish-submit__diff-list">{diffs.map((item, index) => <li className="publish-submit__diff-item" key={`${String(item.field)}-${index}`}>
            <strong>{String(item.label || recoveryDiffFieldLabel(String(item.field ?? "未命名字段")))}</strong>
            <div className="publish-submit__diff-values"><div><span>之前</span><RecoveryDiffValue value={item.before} /></div><div><span>之后</span><RecoveryDiffValue value={item.after} /></div></div>
          </li>)}</ul>}
          <label className="publish-submit__check"><input type="checkbox" checked={recoveryReviewedKey === recoveryReviewToken(planId, recovery)} onChange={(event) => setRecoveryReviewedKey(event.currentTarget.checked ? recoveryReviewToken(planId, recovery) : "")} />我已核对恢复来源、计划差异与渠道现状</label>
          {recovery?.attestation_required === true && role.trim().toLowerCase() === "admin" && <>
            <label className="publish-submit__check"><input type="checkbox" checked={manualNotFound} onChange={(event) => setManualNotFound(event.currentTarget.checked)} />我已人工确认渠道上未存在重复商品</label>
            <label className="publish-submit__check"><input type="checkbox" checked={duplicateRiskAcknowledged} onChange={(event) => setDuplicateRiskAcknowledged(event.currentTarget.checked)} />我理解并接受未知记录可能带来的重复风险</label>
          </>}
          <label className="publish-submit__field">核对说明<input value={recoveryReason} maxLength={500} onChange={(event) => setRecoveryReason(event.currentTarget.value)} placeholder="说明如何核对了渠道现状" /></label>
        </>}
      </div>}
      {isParis && planId && recoveryCheck === "loading" && <p className="publish-submit__pending" role="status">正在核对 Paris 恢复发布资格；核对完成前不能确认。</p>}
      {isParis && recoveryCheck === "error" && <div className="publish-submit__recovery" role="group" aria-label="重试恢复资格核对">
        <p className="publish-submit__alert">Paris 恢复资格暂时无法核对；确认已禁用。</p>
        <button type="button" disabled={busy || Boolean(unknownAction)} onClick={() => { setError(""); setRecoveryRetry((value) => value + 1); }}>只读重试资格核对</button>
      </div>}
    </section>
  );
}
