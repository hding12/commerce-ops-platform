import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ApiError } from "../../shared/api/client";
import { createPublishDraft, getPublishDraft, savePublishDraft } from "./draftApi";
import {
  cloneDraftSnapshot,
  publishDraftSnapshotSchema,
  sameDraftSnapshot,
  type PublishDraft,
  type PublishDraftSnapshot,
} from "./draftSchema";

export interface PublishDraftIdentity {
  accountKey?: string;
  productKey?: string;
}

export interface UsePublishDraftOptions {
  /** A draft is fetched only when the caller supplies its explicit ID. */
  draftId?: string;
  /** URL preselection may contain only one identity field; each supplied field is checked. */
  expectedIdentity?: PublishDraftIdentity;
}

export interface PendingDraftOperation {
  kind: "create" | "save";
  status: "ambiguous";
  message: string;
}

type PendingOperation =
  | { kind: "create"; key: string; snapshot: PublishDraftSnapshot; target: Required<PublishDraftIdentity> }
  | { kind: "save"; key: string; draftId: string; expectedVersion: number; snapshot: PublishDraftSnapshot; target: Required<PublishDraftIdentity> };

export interface UsePublishDraftResult {
  snapshot: PublishDraftSnapshot | null;
  setSnapshot: (snapshot: PublishDraftSnapshot) => void;
  draft: PublishDraft | null;
  loading: boolean;
  saving: boolean;
  error: string | null;
  canEdit: boolean;
  hasUnsavedChanges: boolean;
  pendingOperation: PendingDraftOperation | null;
  loadDraft: (draftId: string) => Promise<PublishDraft | null>;
  createDraft: (initialSnapshot: PublishDraftSnapshot, createKey: string) => Promise<PublishDraft | null>;
  saveDraft: (nextSnapshot?: PublishDraftSnapshot) => Promise<PublishDraft | null>;
  retryPendingSave: () => Promise<PublishDraft | null>;
  reconcilePendingSave: () => Promise<"applied" | "not-applied" | "unresolved" | null>;
}

type InternalPendingOperation = PendingOperation & { ambiguous: boolean };

function identityOfSnapshot(snapshot: PublishDraftSnapshot): Required<PublishDraftIdentity> {
  return { accountKey: snapshot.accountKey, productKey: snapshot.productKey };
}

function assertExpectedIdentity(draft: PublishDraft, expected?: PublishDraftIdentity): void {
  if ((expected?.accountKey !== undefined && expected.accountKey !== draft.account_key)
      || (expected?.productKey !== undefined && expected.productKey !== draft.product_key)
      || draft.snapshot.accountKey !== draft.account_key
      || draft.snapshot.productKey !== draft.product_key) {
    throw new Error("草稿与当前链接中的商品或店铺不匹配，已停止加载。");
  }
}

function assertDraftId(draft: PublishDraft, expectedDraftId: string): void {
  if (draft.draft_id !== expectedDraftId) throw new Error("服务器返回了其他草稿，已停止处理。");
}

function safeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.reason?.startsWith("csrf_")) return error.message;
    if (error.code === "unauthorized") {
      return "登录状态无法验证。当前输入仍保留在本页，请先复制未保存内容，再刷新页面重新登录后手动保存；本次请求已被拒绝，不会自动重试。";
    }
    if (error.code === "conflict" && error.reason === "draft_version_mismatch") {
      return "草稿已被其他操作更新。当前编辑内容已保留，请重新读取并核对后再保存。";
    }
    if (error.code === "idempotency_conflict" || error.reason === "idempotency_conflict") {
      return "请求键已用于不同内容。当前输入已保留，请先读取草稿状态并核对。";
    }
    if (error.code === "maintenance_read_only" || error.reason === "maintenance_read_only"
        || error.reason === "maintenance_mode") {
      return "系统处于只读维护状态，草稿无法保存；当前编辑内容已保留。";
    }
    if (error.code === "forbidden" || error.code === "unauthorized") {
      return "当前账号没有读取或修改此草稿的权限。";
    }
    return error.message;
  }
  return error instanceof Error ? error.message : "草稿操作未完成，请核对状态后再继续。";
}

function mayHaveReachedServer(error: unknown): boolean {
  if (!(error instanceof ApiError)) return true;
  if (error.code === "conflict" || error.code === "idempotency_conflict"
      || error.code === "forbidden" || error.code === "unauthorized"
      || error.code === "invalid_argument" || error.code === "not_found") return false;
  return error.status === undefined || error.status >= 500 || error.code === "invalid_response";
}

function apiKey(): string {
  const token = typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
    ? crypto.randomUUID().replaceAll("-", "")
    : `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`;
  return `publish_draft_${token}`;
}

function parseSnapshot(value: PublishDraftSnapshot): PublishDraftSnapshot {
  const parsed = publishDraftSnapshotSchema.safeParse(value);
  if (!parsed.success) throw new Error("草稿格式无效，版本 1、店铺和商品身份必须完整。");
  return cloneDraftSnapshot(parsed.data as PublishDraftSnapshot);
}

export function usePublishDraft({ draftId, expectedIdentity }: UsePublishDraftOptions = {}): UsePublishDraftResult {
  const [snapshot, setSnapshotState] = useState<PublishDraftSnapshot | null>(null);
  const [draft, setDraft] = useState<PublishDraft | null>(null);
  const [draftScopeId, setDraftScopeId] = useState<string | null>(draftId ?? null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [errorState, setErrorState] = useState<{ scope: string; message: string } | null>(null);
  const [pendingState, setPendingState] = useState<{ scope: string; operation: PendingDraftOperation } | null>(null);
  const scopeKey = JSON.stringify({ draftId: draftId ?? null, accountKey: expectedIdentity?.accountKey ?? null, productKey: expectedIdentity?.productKey ?? null });
  const error = errorState?.scope === scopeKey ? errorState.message : null;
  const pendingOperation = pendingState?.scope === scopeKey ? pendingState.operation : null;
  const setError = useCallback((message: string | null): void => {
    setErrorState(message === null ? null : { scope: scopeKey, message });
  }, [scopeKey]);
  const setPendingOperation = useCallback((operation: PendingDraftOperation | null): void => {
    setPendingState(operation === null ? null : { scope: scopeKey, operation });
  }, [scopeKey]);
  const pendingRef = useRef<InternalPendingOperation | null>(null);
  const generationRef = useRef(0);
  const activeDraftIdRef = useRef(draftId);
  const busyRef = useRef(false);
  const editRevisionRef = useRef(0);
  const expectedRef = useRef(expectedIdentity);
  const draftRef = useRef(draft);
  const snapshotRef = useRef(snapshot);
  useLayoutEffect(() => {
    expectedRef.current = expectedIdentity;
    draftRef.current = draft;
    snapshotRef.current = snapshot;
  }, [expectedIdentity, draft, snapshot]);
  const currentDraft = draft && draftScopeId === (draftId ?? null)
      && (expectedIdentity?.accountKey === undefined || expectedIdentity.accountKey === draft.account_key)
      && (expectedIdentity?.productKey === undefined || expectedIdentity.productKey === draft.product_key)
    ? draft : null;
  const currentSnapshot = currentDraft ? snapshot : null;

  const loadDraft = useCallback(async (requestedDraftId: string): Promise<PublishDraft | null> => {
    if (!requestedDraftId) {
      setError("缺少草稿编号，未自动创建草稿。");
      return null;
    }
    const currentDraft = draftRef.current;
    const currentSnapshot = snapshotRef.current;
    if (currentDraft?.draft_id === requestedDraftId && currentSnapshot && !sameDraftSnapshot(currentSnapshot, currentDraft.snapshot)) {
      setError("本地存在未保存编辑，已保留；先保存或切换到其他草稿后再读取。");
      return null;
    }
    const generation = ++generationRef.current;
    activeDraftIdRef.current = requestedDraftId;
    setLoading(true);
    setError(null);
    try {
      const loaded = await getPublishDraft(requestedDraftId);
      assertDraftId(loaded, requestedDraftId);
      assertExpectedIdentity(loaded, expectedRef.current);
      if (generation !== generationRef.current || activeDraftIdRef.current !== requestedDraftId) return null;
      setDraft(loaded);
      setDraftScopeId(requestedDraftId);
      setSnapshotState(cloneDraftSnapshot(loaded.snapshot));
      editRevisionRef.current += 1;
      pendingRef.current = null;
      setPendingOperation(null);
      return loaded;
    } catch (caught) {
      if (generation === generationRef.current && activeDraftIdRef.current === requestedDraftId) {
        setError(safeError(caught));
      }
      return null;
    } finally {
      if (generation === generationRef.current) setLoading(false);
    }
  }, [setError, setPendingOperation]);

  useEffect(() => {
    activeDraftIdRef.current = draftId;
    const generation = ++generationRef.current;
    pendingRef.current = null;
    editRevisionRef.current += 1;
    const loadTimer = window.setTimeout(() => {
      if (generation !== generationRef.current) return;
      setError(null);
      setPendingOperation(null);
      setLoading(false);
      if (draftId) void loadDraft(draftId);
    }, 0);
    return () => {
      window.clearTimeout(loadTimer);
      generationRef.current += 1;
    };
  }, [draftId, expectedIdentity?.accountKey, expectedIdentity?.productKey, loadDraft, setError, setPendingOperation]);

  const setSnapshot = useCallback((next: PublishDraftSnapshot) => {
    if (!currentDraft || !currentDraft.editable || currentDraft.status !== "draft") return;
    const parsed = parseSnapshot(next);
    if (parsed.accountKey !== currentDraft.account_key || parsed.productKey !== currentDraft.product_key) {
      setError("店铺和商品身份不可在草稿中修改。");
      return;
    }
    setSnapshotState(parsed);
    editRevisionRef.current += 1;
    setError(null);
  }, [currentDraft, setError]);

  const createDraft = useCallback(async (
    initialSnapshot: PublishDraftSnapshot,
    createKey: string,
  ): Promise<PublishDraft | null> => {
    if (busyRef.current || currentDraft || draftId) return null;
    if (pendingRef.current) {
      setError("已有创建或保存结果待核对。请先使用相同请求键和内容重试，不能发起新建。");
      return null;
    }
    if (!createKey || createKey.length > 128 || !/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(createKey)) return null;
    const fixedSnapshot = parseSnapshot(initialSnapshot);
    const target = identityOfSnapshot(fixedSnapshot);
    if ((expectedRef.current?.accountKey && expectedRef.current.accountKey !== target.accountKey)
        || (expectedRef.current?.productKey && expectedRef.current.productKey !== target.productKey)) {
      setError("初始草稿与当前选择的商品或店铺不匹配。");
      return null;
    }
    const operation: InternalPendingOperation = { kind: "create", key: createKey, snapshot: fixedSnapshot, target, ambiguous: false };
    const generation = generationRef.current;
    busyRef.current = true;
    setSaving(true);
    setError(null);
    try {
      const created = await createPublishDraft({ ...target, snapshot: fixedSnapshot, idempotencyKey: createKey });
      assertExpectedIdentity(created, target);
      if (generation !== generationRef.current) return null;
      setDraft(created);
      setDraftScopeId(null);
      setSnapshotState(cloneDraftSnapshot(created.snapshot));
      editRevisionRef.current += 1;
      pendingRef.current = null;
      setPendingOperation(null);
      return created;
    } catch (caught) {
      if (generation !== generationRef.current) return null;
      if (mayHaveReachedServer(caught)) {
        operation.ambiguous = true;
        pendingRef.current = operation;
        setPendingOperation({ kind: "create", status: "ambiguous", message: "创建结果未知。请使用同一创建键和初始内容显式重试；不会自动再次创建。" });
      }
      setError(safeError(caught));
      return null;
    } finally {
      busyRef.current = false;
      setSaving(false);
    }
  }, [currentDraft, draftId, setError, setPendingOperation]);

  async function saveDraft(nextSnapshot?: PublishDraftSnapshot): Promise<PublishDraft | null> {
    if (busyRef.current || !currentDraft || !currentSnapshot || !currentDraft.editable || currentDraft.status !== "draft" || pendingRef.current) return null;
    let operationSnapshot = currentSnapshot;
    if (nextSnapshot) {
      operationSnapshot = parseSnapshot(nextSnapshot);
      if (operationSnapshot.accountKey !== currentDraft.account_key || operationSnapshot.productKey !== currentDraft.product_key) {
        setError("店铺和商品身份不可在草稿中修改。");
        return null;
      }
      setSnapshotState(operationSnapshot);
      editRevisionRef.current += 1;
    }
    if (sameDraftSnapshot(operationSnapshot, currentDraft.snapshot)) return currentDraft;
    const operation: InternalPendingOperation = {
      kind: "save",
      key: apiKey(),
      draftId: currentDraft.draft_id,
      expectedVersion: currentDraft.version,
      snapshot: cloneDraftSnapshot(operationSnapshot),
      target: { accountKey: currentDraft.account_key, productKey: currentDraft.product_key },
      ambiguous: false,
    };
    return executeSave(operation);
  }

  async function executeSave(operation: Extract<InternalPendingOperation, { kind: "save" }>): Promise<PublishDraft | null> {
    busyRef.current = true;
    setSaving(true);
    setError(null);
    const generation = generationRef.current;
    try {
      const saved = await savePublishDraft({
        draftId: operation.draftId,
        expectedVersion: operation.expectedVersion,
        snapshot: cloneDraftSnapshot(operation.snapshot),
        idempotencyKey: operation.key,
      });
      assertDraftId(saved, operation.draftId);
      assertExpectedIdentity(saved, operation.target);
      if (generation !== generationRef.current || activeDraftIdRef.current !== operation.draftId) return null;
      setDraft(saved);
      setDraftScopeId(operation.draftId);
      if (snapshotRef.current && sameDraftSnapshot(snapshotRef.current, operation.snapshot)) {
        setSnapshotState(cloneDraftSnapshot(saved.snapshot));
      }
      pendingRef.current = null;
      setPendingOperation(null);
      return saved;
    } catch (caught) {
      if (generation !== generationRef.current) return null;
      if (mayHaveReachedServer(caught)) {
        operation.ambiguous = true;
        pendingRef.current = operation;
        setPendingOperation({ kind: "save", status: "ambiguous", message: "保存结果未知。可读取服务器状态，或用同一请求键和内容显式重试。" });
      } else {
        pendingRef.current = null;
        setPendingOperation(null);
      }
      setError(safeError(caught));
      return null;
    } finally {
      busyRef.current = false;
      setSaving(false);
    }
  }

  async function retryPendingSave(): Promise<PublishDraft | null> {
    const operation = pendingRef.current;
    if (busyRef.current || !operation?.ambiguous) return null;
    if (operation.kind === "save") return executeSave(operation);
    const generation = generationRef.current;
    busyRef.current = true;
    setSaving(true);
    setError(null);
    try {
      const created = await createPublishDraft({ ...operation.target, snapshot: cloneDraftSnapshot(operation.snapshot), idempotencyKey: operation.key });
      assertExpectedIdentity(created, operation.target);
      if (generation !== generationRef.current) return null;
      setDraft(created);
      setDraftScopeId(null);
      setSnapshotState(cloneDraftSnapshot(created.snapshot));
      editRevisionRef.current += 1;
      pendingRef.current = null;
      setPendingOperation(null);
      return created;
    } catch (caught) {
      if (generation !== generationRef.current) return null;
      setError(safeError(caught));
      return null;
    } finally {
      busyRef.current = false;
      setSaving(false);
    }
  }

  async function reconcilePendingSave(): Promise<"applied" | "not-applied" | "unresolved" | null> {
    const operation = pendingRef.current;
    if (busyRef.current || !operation?.ambiguous || operation.kind !== "save") return null;
    const generation = generationRef.current;
    busyRef.current = true;
    try {
      const current = await getPublishDraft(operation.draftId);
      assertDraftId(current, operation.draftId);
      assertExpectedIdentity(current, operation.target);
      if (generation !== generationRef.current || activeDraftIdRef.current !== operation.draftId) return "unresolved";
      setDraft(current);
      setDraftScopeId(operation.draftId);
      if (current.version === operation.expectedVersion + 1 && sameDraftSnapshot(current.snapshot, operation.snapshot)) {
        pendingRef.current = null;
        setPendingOperation(null);
        setError(null);
        if (snapshotRef.current && sameDraftSnapshot(snapshotRef.current, operation.snapshot)) {
          setSnapshotState(cloneDraftSnapshot(current.snapshot));
        }
        return "applied";
      }
      if (current.version === operation.expectedVersion) return "not-applied";
      return "unresolved";
    } catch (caught) {
      if (generation === generationRef.current) setError(safeError(caught));
      return "unresolved";
    } finally {
      busyRef.current = false;
    }
  }

  const canEdit = Boolean(currentDraft?.editable && currentDraft.status === "draft");
  const hasUnsavedChanges = useMemo(() => Boolean(currentSnapshot && currentDraft && !sameDraftSnapshot(currentSnapshot, currentDraft.snapshot)), [currentSnapshot, currentDraft]);

  return {
    snapshot: currentSnapshot,
    setSnapshot,
    draft: currentDraft,
    loading,
    saving,
    error,
    canEdit,
    hasUnsavedChanges,
    pendingOperation,
    loadDraft,
    createDraft,
    saveDraft,
    retryPendingSave,
    reconcilePendingSave,
  };
}
