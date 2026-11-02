import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import {
  previewAttributeEvidence,
  loadCategoryAttributes,
  loadParisVariantAttributes,
  readAttributeTask,
  startAttributeTask,
  type EvidenceClaim,
  type EvidencePreview,
  type CategoryAttribute,
  type ParisVariantAttribute,
} from "./publishAiApi";
import {
  actorId,
  applyAttributeResult,
  asRecord,
  contextKey,
  eligibleEvidenceIds,
  makeTaskRequest,
  manualLocks,
  type AiContext,
  type PendingSuggestion,
  taskStorageKey,
} from "./publishAiModel";
import "./publishAi.css";

export type PublishAiSectionProps = {
  snapshot: PublishDraftSnapshot;
  onChange: (next: PublishDraftSnapshot) => void;
  channel: string;
  disabled?: boolean;
  onBusyChange?: (busy: boolean) => void;
};

function runIdentityKey(context: AiContext): string {
  const { manualSignature: _manualSignature, ...identity } = context;
  return JSON.stringify(identity);
}

type StoredTask = {
  version: 1;
  context: AiContext;
  request: ReturnType<typeof makeTaskRequest>;
  requestKey: string;
  taskId: string | null;
  status: "submitting" | "unknown" | "pending" | "running" | "succeeded" | "failed" | "interrupted";
  updatedAt: number;
  deadlineAt?: string;
  result?: Record<string, unknown>;
  applied?: boolean;
  error?: string;
};
type RunTask = (stored: StoredTask, mode: "submit" | "resume") => Promise<void>;
type LoadedSchemas = { productAttributes: CategoryAttribute[]; variantAttributes: ParisVariantAttribute[] };

const POLL_DELAYS = [500, 1000, 2000, 4000, 8000, 12000] as const;
const MAX_TASK_AGE_MS = 180_000;

function currentTime(): number { return Date.now(); }
function newRequestKey(): string { return crypto.randomUUID(); }

function token(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function categoryIdentity(snapshot: PublishDraftSnapshot): { categoryId: string; parisCategoryId: string } {
  const category = asRecord(snapshot.category);
  const paris = asRecord(snapshot.parisClassification);
  return {
    categoryId: token(snapshot.categoryId) || token(snapshot.category_id)
      || token(category.category_id) || token(category.categoryId),
    parisCategoryId: token(snapshot.parisCategoryId) || token(snapshot.paris_category_id)
      || token(paris.category_id) || token(paris.categoryId),
  };
}

function heroIdentity(snapshot: PublishDraftSnapshot): string {
  const hero = asRecord(snapshot.heroRef);
  return token(snapshot.heroRef) || token(snapshot.heroVersionId) || token(snapshot.hero_version_id)
    || token(hero.hero_version_id) || token(hero.version_id);
}

function readStored(key: string, context: AiContext): StoredTask | null {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return null;
    const value = JSON.parse(raw) as { tasks?: unknown[] } & Partial<StoredTask>;
    const candidates = Array.isArray(value.tasks) ? value.tasks : [value];
    const records = candidates.filter((item): item is StoredTask => {
      const record = item as Partial<StoredTask>;
      return record.version === 1 && Boolean(record.context) && contextKey(record.context!) === contextKey(context)
        && typeof record.requestKey === "string" && Boolean(record.request) && typeof record.status === "string";
    }).map((record) => record.status === "submitting" && !record.taskId ? { ...record, status: "unknown" as const } : record);
    return records.sort((left, right) => left.updatedAt - right.updatedAt).at(-1) ?? null;
  } catch {
    return null;
  }
}

function writeStored(key: string, value: StoredTask): boolean {
  try {
    const raw = sessionStorage.getItem(key);
    const parsed = raw ? JSON.parse(raw) as { tasks?: unknown[] } & Partial<StoredTask> : null;
    const candidates = parsed && Array.isArray(parsed.tasks) ? parsed.tasks : parsed ? [parsed] : [];
    const records = candidates.filter((item): item is StoredTask => {
      const record = item as Partial<StoredTask>;
      return record.version === 1 && typeof record.requestKey === "string" && Boolean(record.request);
    }).filter((item) => item.requestKey !== value.requestKey);
    records.push(value);
    records.sort((left, right) => left.updatedAt - right.updatedAt);
    sessionStorage.setItem(key, JSON.stringify({ version: 1, tasks: records.slice(-30) }));
    return true;
  } catch { return false; }
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "AI 任务暂时无法读取，请使用原请求核对。";
}

async function loadSchemas(input: { accountKey: string; categoryId: string; paris: boolean; signal: AbortSignal }): Promise<LoadedSchemas> {
  const productSchemaPromise = loadCategoryAttributes({ accountKey: input.accountKey, categoryId: input.categoryId, signal: input.signal });
  const variantSchemaPromise = input.paris
    ? loadParisVariantAttributes({ accountKey: input.accountKey, familyId: input.categoryId, signal: input.signal })
    : Promise.resolve(null);
  const [product, variant] = await Promise.all([productSchemaPromise, variantSchemaPromise]);
  if (product.categoryId !== input.categoryId || (variant && variant.familyId !== input.categoryId)) {
    throw new Error("官方属性 Schema 与当前类目不匹配，未显示证据或提交任务。");
  }
  return {
    productAttributes: product.attributes,
    variantAttributes: variant?.attributes ?? product.attributes.filter((attribute) => attribute.allow_variations !== false),
  };
}

function taskStatusText(status: StoredTask["status"]): string {
  switch (status) {
    case "submitting": return "正在提交请求…";
    case "unknown": return "请求结果未知；只能用原请求核对，不能新建请求绕过。";
    case "pending": return "任务已排队…";
    case "running": return "正在分析…";
    case "succeeded": return "分析完成，建议已并入草稿；请复核待确认项。";
    case "failed": return "分析失败；可以重新开始一次新的分析。";
    case "interrupted": return "任务已中断；旧请求保留，可手动重新分析。";
  }
}

function variantKeyLabel(key: string, attributeId: string): string {
  const prefix = key.startsWith("unfilled:variant:") ? "unfilled:variant:" : key.startsWith("variant:") ? "variant:" : "";
  return prefix ? `${key.slice(prefix.length, -(attributeId.length + 1))} · ` : "";
}

export function PublishAiSection({ snapshot, onChange, channel, disabled = false, onBusyChange }: PublishAiSectionProps) {
  const identity = useMemo(() => {
    const { categoryId, parisCategoryId } = categoryIdentity(snapshot);
    const context: AiContext = {
      actor: actorId(),
      channel,
      accountKey: token(snapshot.accountKey),
      productKey: token(snapshot.productKey),
      revisionId: token(snapshot.revisionId) || token(snapshot.sourceRevisionId) || token(snapshot.source_revision_id),
      categoryId,
      parisCategoryId: channel.toLowerCase() === "paris" ? parisCategoryId : "",
      heroVersionId: heroIdentity(snapshot),
      selectedSkuSignature: JSON.stringify((Array.isArray(snapshot.selected) ? snapshot.selected : [])
        .map(asRecord)
        .map((member) => ({
          internal_sku: token(member.internal_sku),
          variant_key: token(member.variant_key),
          sale_identity: token(member.sale_identity),
        }))
        .sort((left, right) => left.internal_sku.localeCompare(right.internal_sku)
          || left.variant_key.localeCompare(right.variant_key)
          || left.sale_identity.localeCompare(right.sale_identity))),
      manualSignature: JSON.stringify(manualLocks(snapshot)),
    };
    return { context, key: taskStorageKey(context), complete: Boolean(context.actor && context.accountKey
      && context.productKey && context.revisionId && context.categoryId) };
  }, [channel, snapshot]);
  const contextId = contextKey(identity.context);
  const identityRef = useRef(identity);
  const snapshotRef = useRef(snapshot);
  const onChangeRef = useRef(onChange);
  const generationRef = useRef(0);
  const activeControllerRef = useRef<AbortController | null>(null);
  const runTaskRef = useRef<RunTask>(() => Promise.resolve());
  const appliedTaskRef = useRef("");
  const resumedTaskRef = useRef("");
  const [previewState, setPreviewState] = useState<{ contextId: string; value: EvidencePreview } | null>(null);
  const [selectedEvidence, setSelectedEvidence] = useState<Record<string, boolean>>({});
  const [previewBusy, setPreviewBusy] = useState(false);
  const [categorySchema, setCategorySchema] = useState<{ contextId: string; value: LoadedSchemas } | null>(null);
  const [task, setTask] = useState<StoredTask | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [pending, setPending] = useState<PendingSuggestion[]>([]);
  const [lastAppliedCount, setLastAppliedCount] = useState(0);
  const currentTask = task && runIdentityKey(task.context) === runIdentityKey(identity.context) ? task : null;

  const setBusyState = useCallback((next: boolean) => {
    setBusy(next);
    onBusyChange?.(next);
  }, [onBusyChange]);

  useEffect(() => {
    identityRef.current = identity;
    snapshotRef.current = snapshot;
    onChangeRef.current = onChange;
  }, [identity, onChange, snapshot]);

  // This effect synchronizes this context's external sessionStorage recovery record into local UI state.
  /* eslint-disable react-hooks/set-state-in-effect */
  useEffect(() => {
    const generation = ++generationRef.current;
    activeControllerRef.current?.abort();
    activeControllerRef.current = null;
    setPreviewState(null);
    setSelectedEvidence({});
    setPreviewBusy(false);
    setBusyState(false);
    setError("");
    setPending([]);
    appliedTaskRef.current = "";
    resumedTaskRef.current = "";
    const latestIdentity = identityRef.current;
    const stored = latestIdentity.complete ? readStored(latestIdentity.key, latestIdentity.context) : null;
    setTask(stored);
    return () => {
      if (generationRef.current === generation) generationRef.current += 1;
      activeControllerRef.current?.abort();
      activeControllerRef.current = null;
    };
  }, [runIdentityKey(identity.context), identity.complete, setBusyState]);
  /* eslint-enable react-hooks/set-state-in-effect */

  const current = useCallback((generation: number, expectedContext: string, signal?: AbortSignal) =>
    generationRef.current === generation && runIdentityKey(identity.context) === expectedContext && !signal?.aborted && !disabled,
  [disabled, identity.context]);

  const loadEvidence = async () => {
    if (disabled || !identity.complete || previewBusy || busy) return;
    const generation = generationRef.current;
    const expectedContext = runIdentityKey(identity.context);
    const controller = new AbortController();
    activeControllerRef.current = controller;
    setPreviewBusy(true);
    setError("");
    try {
      const [loaded, loadedSchemas] = await Promise.all([previewAttributeEvidence({
        accountKey: identity.context.accountKey,
        productKey: identity.context.productKey,
        revisionId: identity.context.revisionId,
        categoryId: identity.context.categoryId,
        heroVersionId: identity.context.heroVersionId,
        signal: controller.signal,
      }), loadSchemas({ accountKey: identity.context.accountKey, categoryId: identity.context.categoryId,
        paris: identity.context.channel.toLowerCase() === "paris", signal: controller.signal })]);
      if (!current(generation, expectedContext, controller.signal)) return;
      if (loaded.source_revision_id !== identity.context.revisionId) {
        setError("证据预览对应的商品版本已变化，请刷新草稿后重试。");
        return;
      }
      if (loaded.hero_version_id && loaded.hero_version_id !== identity.context.heroVersionId) {
        setError("证据预览对应的主图版本已变化，请重新读取商品资料。");
        return;
      }
      setPreviewState({ contextId, value: loaded });
      setCategorySchema({ contextId, value: loadedSchemas });
      setSelectedEvidence({});
    } catch (caught) {
      if (!controller.signal.aborted && current(generation, expectedContext, controller.signal)) setError(errorMessage(caught));
    } finally {
      if (activeControllerRef.current === controller) activeControllerRef.current = null;
      if (current(generation, expectedContext, controller.signal)) setPreviewBusy(false);
    }
  };

  const persistTask = useCallback((next: StoredTask) => {
    const persisted = writeStored(taskStorageKey(next.context), next);
    setTask(next);
    return persisted;
  }, []);

  const runTask: RunTask = async (stored, mode) => {
    const generation = generationRef.current;
    const expectedContext = runIdentityKey(stored.context);
    const controller = new AbortController();
    activeControllerRef.current = controller;
    setBusyState(true);
    setError("");
    let next = stored;
    try {
      let loadedSchemas = categorySchema?.contextId === contextKey(stored.context) ? categorySchema.value : null;
      if (!loadedSchemas) {
        const response = await loadSchemas({ accountKey: next.context.accountKey,
          categoryId: next.context.categoryId, paris: next.context.channel.toLowerCase() === "paris", signal: controller.signal });
        if (!current(generation, expectedContext, controller.signal)) return;
        loadedSchemas = response;
        setCategorySchema({ contextId: expectedContext, value: loadedSchemas });
      }
      if (mode === "submit") {
        next = { ...stored, status: "submitting", updatedAt: currentTime(), taskId: null };
        persistTask(next);
        const created = await startAttributeTask({ request: next.request, requestKey: next.requestKey, signal: controller.signal });
        if (!current(generation, expectedContext, controller.signal)) return;
        if (created.source_revision_id !== next.context.revisionId
          || (created.hero_version_id ?? "") !== next.context.heroVersionId) {
          next = { ...next, status: "unknown", updatedAt: currentTime(), error: "任务上下文不匹配，已停止自动应用。" };
          persistTask(next);
          return;
        }
        next = { ...next, taskId: created.task_id, status: created.status, updatedAt: currentTime(), deadlineAt: created.deadline_at };
        persistTask(next);
        if (created.result && created.status === "succeeded") next = { ...next, result: created.result };
      } else if (!next.taskId) {
        next = { ...next, status: "unknown", updatedAt: currentTime() };
        persistTask(next);
        const created = await startAttributeTask({ request: next.request, requestKey: next.requestKey, signal: controller.signal });
        if (!current(generation, expectedContext, controller.signal)) return;
        if (created.source_revision_id !== next.context.revisionId
          || (created.hero_version_id ?? "") !== next.context.heroVersionId) {
          next = { ...next, status: "unknown", updatedAt: currentTime(), error: "任务上下文不匹配，已停止自动应用。" };
          persistTask(next);
          return;
        }
        next = { ...next, taskId: created.task_id, status: created.status, updatedAt: currentTime(), deadlineAt: created.deadline_at };
        persistTask(next);
        if (created.result && created.status === "succeeded") next = { ...next, result: created.result };
      }

      if (next.status === "succeeded" && next.result) {
        applyCompleted(next, generation, expectedContext, controller.signal, loadedSchemas);
        return;
      }
      if (["failed", "interrupted"].includes(next.status)) return;
      const taskId = next.taskId;
      if (!taskId) return;

      const started = currentTime();
      for (let pollIndex = 0; pollIndex < 20; pollIndex += 1) {
        const localRemaining = MAX_TASK_AGE_MS - (currentTime() - started);
        if (localRemaining <= 0) {
          next = { ...next, status: "unknown", updatedAt: currentTime(), error: "本轮等待已达 180 秒上限；任务仍保留，请稍后核对原任务。" };
          persistTask(next);
          return;
        }
        const deadline = next.deadlineAt ? Date.parse(next.deadlineAt) : Number.NaN;
        const serviceRemaining = Number.isFinite(deadline) ? deadline - currentTime() : Number.POSITIVE_INFINITY;
        const backoff = POLL_DELAYS[Math.min(pollIndex, POLL_DELAYS.length - 1)]!;
        const waitMs = Math.max(0, Math.min(backoff, localRemaining, serviceRemaining));
        if (waitMs > 0) await new Promise<void>((resolve) => window.setTimeout(resolve, waitMs));
        if (!current(generation, expectedContext, controller.signal)) return;
        const status = await readAttributeTask({ taskId, accountKey: next.context.accountKey, signal: controller.signal });
        if (!current(generation, expectedContext, controller.signal)) return;
        if (status.task_id !== taskId || status.source_revision_id !== next.context.revisionId
          || (status.hero_version_id ?? "") !== next.context.heroVersionId) {
          next = { ...next, status: "unknown", updatedAt: currentTime(), error: "任务上下文不匹配，已停止自动应用。" };
          persistTask(next);
          return;
        }
        next = { ...next, status: status.status, updatedAt: currentTime(), deadlineAt: status.deadline_at ?? next.deadlineAt,
          ...(status.result ? { result: status.result } : {}), ...(status.error?.reason ? { error: status.error.reason } : {}) };
        persistTask(next);
        if (status.status === "succeeded" && status.result) {
          applyCompleted(next, generation, expectedContext, controller.signal, loadedSchemas);
          return;
        }
        if (status.status === "failed" || status.status === "interrupted") return;
        if (Number.isFinite(deadline) && currentTime() >= deadline) {
          next = { ...next, status: "unknown", updatedAt: currentTime(), error: "已到服务截止时间，任务仍保留；请再次核对原请求以确认终态。" };
          persistTask(next);
          return;
        }
      }
      next = { ...next, status: "unknown", updatedAt: currentTime(), error: "本轮最多查询 20 次；任务仍保留，请稍后核对原任务。" };
      persistTask(next);
    } catch (caught) {
      if (!controller.signal.aborted && current(generation, expectedContext, controller.signal)) {
        next = { ...next, status: "unknown", updatedAt: currentTime(), error: errorMessage(caught) };
        persistTask(next);
        setError("请求状态未知。请使用同一原请求核对；系统不会生成新 key 自动重发。");
      }
    } finally {
      if (activeControllerRef.current === controller) activeControllerRef.current = null;
      if (current(generation, expectedContext, controller.signal)) setBusyState(false);
    }
  };

  const applyCompleted = (completed: StoredTask, generation: number, expectedContext: string,
    signal: AbortSignal, schema: LoadedSchemas) => {
    if (!current(generation, expectedContext, signal) || !completed.result || appliedTaskRef.current === completed.requestKey) return;
    if (completed.context.revisionId !== identity.context.revisionId || completed.context.heroVersionId !== identity.context.heroVersionId) {
      const stale = { ...completed, status: "unknown" as const, updatedAt: currentTime(), error: "草稿版本与任务不一致，未应用结果。" };
      persistTask(stale);
      setError(stale.error ?? "草稿版本与任务不一致，未应用结果。");
      return;
    }
    appliedTaskRef.current = completed.requestKey;
    const merged = applyAttributeResult(snapshotRef.current, completed.result, schema);
    onChangeRef.current({
      ...merged.snapshot,
      aiTaskIds: { ...asRecord(snapshotRef.current.aiTaskIds), optional_attributes: completed.taskId },
    });
    setPending(merged.pending);
    setLastAppliedCount(merged.applied);
    const done = { ...completed, applied: true, updatedAt: currentTime() };
    if (!writeStored(taskStorageKey(done.context), done)) setError("结果已回填到当前草稿，但浏览器无法保存恢复凭据；请立即保存草稿。");
    setTask(done);
  };

  const startNewTask = async () => {
    if (disabled || busy || !identity.complete || !preview?.evidence_preview_id
      || categorySchema?.contextId !== contextId) return;
    if (currentTask && !["failed", "interrupted", "succeeded"].includes(currentTask.status)) return;
    const approvedEvidenceIds = eligibleEvidenceIds(preview.claims as EvidenceClaim[], selectedEvidence);
    const request = makeTaskRequest({
      snapshot: snapshotRef.current,
      accountKey: identity.context.accountKey,
      productKey: identity.context.productKey,
      revisionId: identity.context.revisionId,
      categoryId: identity.context.categoryId,
      ...(identity.context.parisCategoryId ? { parisCategoryId: identity.context.parisCategoryId } : {}),
      heroVersionId: identity.context.heroVersionId,
      previewId: preview.evidence_preview_id,
      approvedEvidenceIds,
    });
    const record: StoredTask = {
      version: 1, context: identity.context, request,
      requestKey: newRequestKey(), taskId: null, status: "submitting", updatedAt: currentTime(),
    };
    if (!writeStored(identity.key, record)) {
      setError("当前浏览器会话存储不可用；为保证任务可恢复，未提交 AI 请求。");
      return;
    }
    setTask(record);
    await runTask(record, "submit");
  };

  const recoverOriginal = async () => {
    if (!currentTask || busy || disabled || currentTask.status !== "unknown") return;
    await runTask(currentTask, "resume");
  };

  useEffect(() => { runTaskRef.current = runTask; });

  const stopWaiting = () => {
    activeControllerRef.current?.abort();
    activeControllerRef.current = null;
    if (currentTask) {
      const uncertain: StoredTask = { ...currentTask, status: "unknown", updatedAt: currentTime(),
        error: "已停止当前等待；远端任务可能仍在运行，请核对原请求。" };
      persistTask(uncertain);
    }
    setBusyState(false);
  };

  useEffect(() => {
    if (disabled || activeControllerRef.current || !task || contextKey(task.context) !== contextId
      || !task.taskId || !["pending", "running", "succeeded"].includes(task.status)) return;
    const resumeKey = `${contextId}:${task.taskId}`;
    if (resumedTaskRef.current === resumeKey) return;
    resumedTaskRef.current = resumeKey;
    void runTaskRef.current(task, "resume");
  }, [contextId, disabled, task, task?.taskId, task?.status]);

  useEffect(() => {
    if (!disabled || !activeControllerRef.current) return;
    activeControllerRef.current.abort();
    activeControllerRef.current = null;
    generationRef.current += 1;
    if (currentTask && !["succeeded", "failed", "interrupted"].includes(currentTask.status)) {
      const uncertain: StoredTask = { ...currentTask, status: "unknown", updatedAt: currentTime(),
        error: "页面进入只读状态；任务保留，请恢复写权限后核对原请求。" };
      // This state update records an aborted network outcome so it can only be reconciled by request key.
      // eslint-disable-next-line react-hooks/set-state-in-effect
      persistTask(uncertain);
    }
    setBusyState(false);
  }, [currentTask, disabled, persistTask, setBusyState]);

  const preview = previewState?.contextId === contextId ? previewState.value : null;
  const availableClaims = preview?.claims ?? [];
  const taskCanRun = Boolean(identity.complete && preview?.evidence_preview_id && categorySchema?.contextId === contextId && !busy && !disabled
    && (!currentTask || ["failed", "interrupted", "succeeded"].includes(currentTask.status)));
  const contextProblem = !identity.context.actor ? "缺少操作人身份，不能隔离恢复记录。"
    : !identity.context.accountKey ? "缺少渠道账号身份。"
    : !identity.context.productKey ? "缺少商品身份。"
      : !identity.context.revisionId ? "缺少商品版本，不能安全生成或恢复建议。"
        : !identity.context.categoryId ? "缺少渠道类目，不能请求属性建议。" : "";

  return (
    <section className="publish-ai" aria-labelledby="publish-ai-title" aria-busy={busy || previewBusy}>
      <header className="publish-ai__header">
        <div><p className="publish-ai__eyebrow">商品属性辅助</p><h3 id="publish-ai-title">AI 属性建议</h3></div>
        <span className="publish-ai__scope">仅分析当前商品版本</span>
      </header>
      <p className="publish-ai__intro">先查看可用证据，再逐条选择允许用于本次属性建议的内容。原始来源描述不会发送。</p>
      {contextProblem && <p className="publish-ai__notice" role="status">{contextProblem}</p>}
      {preview && <div className="publish-ai__preview" aria-live="polite">
        <div className="publish-ai__preview-head"><strong>证据预览</strong><span>版本 {preview.source_revision_id} · {preview.mode === "bound_vision" ? "绑定主图与商品资料" : preview.mode === "text" ? "商品资料" : "仅本地资料"}</span></div>
        {availableClaims.length ? <ul className="publish-ai__claims">
          {availableClaims.map((claim) => <li key={claim.evidence_id}>
            <label><input type="checkbox" checked={Boolean(selectedEvidence[claim.evidence_id])} disabled={disabled || busy}
              onChange={(event) => setSelectedEvidence((currentSelection) => ({ ...currentSelection, [claim.evidence_id]: event.target.checked }))} />
              <span><strong>{claim.attribute_id}</strong><span>{claim.value}</span></span>
            </label>
          </li>)}
        </ul> : <p className="publish-ai__empty">没有需要单独授权的来源证据。提交时仍只发送所选证据 ID，不发送原文。</p>}
        {preview.excluded_count > 0 && <p className="publish-ai__muted">另有 {preview.excluded_count} 项证据未纳入候选。</p>}
        {preview.visual_reason && <p className="publish-ai__muted">图片分析状态：{preview.visual_status || preview.visual_reason}</p>}
      </div>}
      {currentTask && <div className={`publish-ai__task publish-ai__task--${currentTask.status}`} role="status">
        <span>{taskStatusText(currentTask.status)}</span>
        {currentTask.error && <span className="publish-ai__muted">{currentTask.error}</span>}
        {currentTask.taskId && <span className="publish-ai__muted">任务 {currentTask.taskId}</span>}
        {currentTask.status === "unknown" && <button type="button" className="publish-ai__text-button" disabled={disabled || busy} onClick={recoverOriginal}>核对原请求</button>}
        {busy && <button type="button" className="publish-ai__text-button" onClick={stopWaiting}>停止等待</button>}
      </div>}
      {error && <p className="publish-ai__error" role="alert">{error}</p>}
      {currentTask?.status === "succeeded" && <p className="publish-ai__success" role="status">本次应用 {lastAppliedCount} 项；所有建议仍可编辑。</p>}
      {pending.length > 0 && <div className="publish-ai__pending" aria-label="待复核建议">
        <strong>待核对建议（已保留，不会静默丢弃）</strong>
        <ul>{pending.map((item) => <li key={item.key}><button type="button" onClick={(event) => {
          const prefix = item.key.startsWith("unfilled:variant:") ? "unfilled:variant:" : item.key.startsWith("variant:") ? "variant:" : "";
          const variantKey = prefix ? item.key.slice(prefix.length, -(item.attributeId.length + 1)) : "";
          const selected = Array.isArray(snapshot.selected) ? snapshot.selected : [];
          const candidates = prefix ? selected.filter((raw) => {
            const member = raw as Record<string, unknown>;
            return typeof member.internal_sku === "string" && (member.variant_key === variantKey || member.internal_sku === variantKey);
          }) as Array<Record<string, unknown>> : [];
          if (prefix && candidates.length !== 1) return;
          const member = candidates[0];
          const scope = event.currentTarget.closest("main") ?? document;
          const matches = [...scope.querySelectorAll<HTMLElement>("[data-publish-attribute]")].filter((node) => {
            if (node.dataset.publishAttribute !== item.attributeId) return false;
            if (!prefix) return node.dataset.publishVariant === "" && !node.dataset.publishMember;
            return node.dataset.publishMember !== undefined
              ? node.dataset.publishMember === member?.internal_sku
              : Boolean(member?.variant_key) && node.dataset.publishVariant === member?.variant_key;
          });
          if (matches.length !== 1) return;
          const control = matches[0]!.querySelector<HTMLElement>('input:not([type="hidden"]):not(:disabled), select:not(:disabled), textarea:not(:disabled), button:not(:disabled)');
          if (!control || control.closest("[hidden]")) return;
          control.scrollIntoView({ block: "center", behavior: "smooth" });
          control.focus({ preventScroll: true });
        }}>{variantKeyLabel(item.key, item.attributeId)}{item.attributeId}: {item.value || "（无可用值）"}</button><small>{item.reason}</small></li>)}</ul>
      </div>}
      <footer className="publish-ai__actions">
        <button type="button" className="publish-ai__secondary" disabled={disabled || busy || previewBusy || !identity.complete} onClick={loadEvidence}>
          {previewBusy ? "读取证据中…" : preview ? "重新读取证据" : "查看可用证据"}
        </button>
        <button type="button" className="publish-ai__primary" disabled={!taskCanRun} onClick={startNewTask}>
          {busy ? "AI 正在处理…" : currentTask && ["failed", "interrupted", "succeeded"].includes(currentTask.status) ? "重新分析" : "提交属性建议"}
        </button>
      </footer>
    </section>
  );
}
