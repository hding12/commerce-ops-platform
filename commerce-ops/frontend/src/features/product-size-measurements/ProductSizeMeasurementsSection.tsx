import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ApiError, apiRequest } from "../../shared/api/client";
import { ErrorState, LoadingState } from "../../shared/components/States";
import { isArchivedMeasurementRecord, parseSizeMeasurements, rebaseMeasurementRecords, resolveMeasurementConflicts, validateMeasurementRecords,
  parsePendingSizeMeasurementIntent, serializePendingSizeMeasurementIntent,
  type MeasurementConflictChoices, type MeasurementMergeConflict, type MeasurementRecord, type MeasurementValue, type SizeMeasurementsData } from "./sizeMeasurementSchema";
import "./productSizeMeasurements.css";

export type ProductSizeMeasurementsSectionProps = {
  productKey: string;
  disabled?: boolean;
  onRevisionChange?: (revision: string) => void;
  onDirtyChange?: (dirty: boolean) => void;
};

const common = [
  ["bust", "Pecho", "胸围"], ["waist", "Cintura", "腰围"], ["hip", "Cadera", "臀围"], ["shoulder", "Hombro", "肩宽"],
  ["length", "Largo", "衣长"], ["sleeve_length", "Largo de manga", "袖长"], ["inseam", "Entrepierna", "内侧裤长"],
  ["outseam", "Largo exterior", "外侧裤长"], ["chest", "Pecho", "胸宽"], ["neck", "Cuello", "领围"], ["armhole", "Sisa", "袖窿"],
  ["thigh", "Muslo", "大腿围"], ["rise", "Tiro", "裤裆"], ["hem", "Bajo", "下摆"], ["width", "Ancho", "宽度"],
];
const typeLabels: Record<MeasurementRecord["measurement_type"], string> = { body: "人体围度", garment: "衣物成品尺寸", flat: "衣物平铺尺寸" };
const newKey = () => `size-${globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`}`;
const actorKey = () => document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() ?? "";
const canWriteAsCurrentRole = () => {
  const role = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase();
  return Boolean(actorKey()) && (role === "admin" || role === "publisher" || role === "editor");
};
const reasonOf = (error: unknown) => error instanceof ApiError ? error.reason ?? "" : "";
const knownReasons = new Set(["required", "invalid_type", "invalid_records", "invalid_value", "out_of_range", "sku_not_active_for_product",
  "revision_conflict", "revision_chain_mismatch", "size_measurements_conflict", "product_write_required", "maintenance_read_only",
  "duplicate_idempotency_key", "duplicate_mutation_id", "change_reason"]);
const conflictFieldLabels: Record<string, string> = {
  size_label: "尺码名称", measurement_type: "测量类型", sku_refs: "关联 SKU", label_es: "测量名称", unit: "单位",
  minimum: "最小值", maximum: "最大值", source: "来源证据",
};
function conflictTitle(conflict: MeasurementMergeConflict): string {
  if (conflict.path === "record") return "整条记录（删除、修改或重复新增）";
  if (conflict.path.startsWith("field:")) {
    const field = conflict.path.slice("field:".length);
    return `记录字段：${conflictFieldLabels[field] ?? field}`;
  }
  if (conflict.path.startsWith("value:")) {
    const [, dimension, field] = conflict.path.split(":");
    const dimensionLabel = common.find(([key]) => key === dimension)?.[2] ?? dimension ?? "测量项";
    return field ? `${dimensionLabel}：${conflictFieldLabels[field] ?? field}` : `${dimensionLabel}（整个测量项）`;
  }
  return conflict.label;
}
function conflictValueText(exists: boolean, value: unknown): string {
  if (!exists) return "已删除或未设置";
  if (Array.isArray(value)) return value.join("、") || "空";
  if (value && typeof value === "object") {
    const measurement = value as Partial<MeasurementValue>;
    if (measurement.minimum !== undefined && measurement.maximum !== undefined) {
      return `${measurement.minimum}–${measurement.maximum} ${measurement.unit ?? ""}`.trim();
    }
    return JSON.stringify(value);
  }
  return value === undefined ? "空" : String(value);
}

type Pending = { productKey: string; key: string; body: { expected_revision_id: string; records: MeasurementRecord[]; change_reason: string }; actor: string };
const storageKeyFor = (productKey: string, actor: string) => `commerce-ops:size-measurements:pending:v1:${encodeURIComponent(productKey)}:${encodeURIComponent(actor)}`;
function persistPending(request: Pending): boolean {
  if (!request.productKey || !request.actor || !request.key || !request.body.expected_revision_id || !request.body.change_reason.trim()) return false;
  try { window.sessionStorage.setItem(storageKeyFor(request.productKey, request.actor), serializePendingSizeMeasurementIntent(request)); return true; }
  catch { return false; }
}
function clearPersistedPending(request: Pending) {
  try { window.sessionStorage.removeItem(storageKeyFor(request.productKey, request.actor)); } catch { /* keep unknown durable intent */ }
}

export function ProductSizeMeasurementsSection({ productKey, disabled = false, onRevisionChange, onDirtyChange }: ProductSizeMeasurementsSectionProps) {
  const context = `${productKey}\u001f${actorKey()}`;
  const [data, setData] = useState<SizeMeasurementsData | null>(null);
  const [drafts, setDrafts] = useState<MeasurementRecord[]>([]);
  const [status, setStatus] = useState("");
  const [loadError, setLoadError] = useState(false);
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  const [editing, setEditing] = useState(false);
  const [reason, setReason] = useState("");
  const [confirmation, setConfirmation] = useState<MeasurementRecord[] | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [busy, setBusy] = useState(false);
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const [conflicts, setConflicts] = useState<MeasurementMergeConflict[]>([]);
  const [conflictChoices, setConflictChoices] = useState<MeasurementConflictChoices>({});
  const [invalidPendingIntent, setInvalidPendingIntent] = useState(false);
  const [sessionActor, setSessionActor] = useState(actorKey);
  const contextRef = useRef(context);
  const actorRef = useRef(actorKey());
  const draftsRef = useRef(drafts);
  const baseRef = useRef<MeasurementRecord[]>([]);
  const pendingRef = useRef<Pending | null>(pending);
  const disabledRef = useRef(disabled);
  const revisionCallbackRef = useRef(onRevisionChange);
  const hasUnsavedChanges = editing && !pending && (Boolean(reason.trim()) || JSON.stringify(drafts) !== JSON.stringify(data?.records ?? []));
  useEffect(() => { onDirtyChange?.(hasUnsavedChanges); }, [hasUnsavedChanges, onDirtyChange]);
  useEffect(() => () => { onDirtyChange?.(false); }, [onDirtyChange]);
  useLayoutEffect(() => {
    contextRef.current = context;
    actorRef.current = actorKey();
    draftsRef.current = drafts;
    pendingRef.current = pending;
    disabledRef.current = disabled;
    revisionCallbackRef.current = onRevisionChange;
  }, [context, disabled, drafts, onRevisionChange, pending]);

  useEffect(() => {
    contextRef.current = context;
    actorRef.current = actorKey();
    const controller = new AbortController();
    const reset = window.setTimeout(() => {
      setData(null); setDrafts([]); setConfirmation(null); setPending(null); pendingRef.current = null;
      setBusy(false); setNeedsRefresh(false); setConflicts([]); setConflictChoices({}); setInvalidPendingIntent(false); setEditing(false);
      setLoading(true); setLoadError(false); setStatus(""); setReason(""); baseRef.current = [];
      setSessionActor(actorKey());
      const actor = actorKey();
      if (productKey && actor) {
        try {
          const rawIntent = window.sessionStorage.getItem(storageKeyFor(productKey, actor));
          if (rawIntent) {
            const restored = parsePendingSizeMeasurementIntent(rawIntent, productKey, actor);
            if (restored) {
              setPending(restored); pendingRef.current = restored;
              setDrafts(structuredClone(restored.body.records)); setReason(restored.body.change_reason);
              setStatus("检测到上次保存结果未知；原请求已恢复并冻结输入，请使用同一请求重试。");
            } else {
              setInvalidPendingIntent(true);
              setStatus("待恢复请求未通过商品、账号或内容校验，未发送。请重新读取并核对。");
            }
          }
        } catch { setInvalidPendingIntent(true); setStatus("无法读取本页签中的待恢复请求，暂不允许新的保存请求。"); }
      }
      if (!productKey) { setLoading(false); setLoadError(true); }
      if (productKey) {
        const key = context;
        void apiRequest(`/api/v1/products/${encodeURIComponent(productKey)}/size-measurements`, { signal: controller.signal })
          .then((payload) => {
            const parsed = parseSizeMeasurements(payload);
            if (!parsed) throw new Error("返回的尺码测量数据无法识别。");
            if (controller.signal.aborted || contextRef.current !== key) return;
            if (actorRef.current !== actorKey()) { setStatus("操作账号已变化，请重新读取。"); setLoadError(true); return; }
            setData(parsed);
            const rawIntent = actor ? window.sessionStorage.getItem(storageKeyFor(productKey, actor)) : null;
            const restored = rawIntent ? parsePendingSizeMeasurementIntent(rawIntent, productKey, actor) : null;
            if (!restored) setDrafts(structuredClone(parsed.records));
            baseRef.current = structuredClone(parsed.records);
            if (!restored && !rawIntent) setStatus(parsed.records.length ? `已读取 ${parsed.records.length} 条记录。` : "");
            else if (restored) { setPending(restored); pendingRef.current = restored; setDrafts(structuredClone(restored.body.records)); setReason(restored.body.change_reason); }
            setLoadError(false);
          }).catch((error: unknown) => {
            if (controller.signal.aborted || contextRef.current !== key) return;
            if (actorRef.current !== actorKey()) { setStatus("操作账号已变化，请重新读取。"); setLoadError(true); return; }
            setLoadError(true); setStatus(error instanceof Error ? error.message : "读取失败，请重试。");
          }).finally(() => { if (!controller.signal.aborted && contextRef.current === key) setLoading(false); });
      }
    }, 0);
    return () => { window.clearTimeout(reset); controller.abort(); };
  }, [context, productKey, refresh]);

  const activeOptions = useMemo(() => data?.sku_options.filter((item) => item.active) ?? [], [data]);
  const missingMeasurementOptions = useMemo(() => {
    const measuredSkuRefs = new Set(drafts.filter((record) => record.values.length > 0).flatMap((record) => record.sku_refs));
    return activeOptions.filter((option) => !measuredSkuRefs.has(option.internal_sku));
  }, [activeOptions, drafts]);
  const finalDrafts = useMemo(() => resolveMeasurementConflicts(drafts, conflicts, conflictChoices), [drafts, conflicts, conflictChoices]);
  const unresolvedConflicts = conflicts.filter((conflict) => !conflictChoices[conflict.id]);
  const hasWritePermission = canWriteAsCurrentRole();
  const canEdit = !disabled && hasWritePermission && Boolean(sessionActor) && sessionActor === actorKey() && !invalidPendingIntent
    && !loading && Boolean(data) && !busy && !pending && conflicts.length === 0;
  // An UNKNOWN request must reopen its exact frozen form after remount so the
  // operator can inspect the payload context and retry with the stored key.
  const editingView = editing || Boolean(pending);
  const updateRecord = (recordKey: string, patch: Partial<MeasurementRecord>) => {
    if (disabledRef.current || !actorRef.current || actorRef.current !== actorKey() || invalidPendingIntent) { setStatus("当前账号身份无法验证或待恢复请求异常，请重新读取后再编辑。"); return; }
    setDrafts((items) => items.map((item) => item.record_key === recordKey ? { ...item, ...patch } : item));
  };
  const addRecord = () => {
    if (disabledRef.current || !actorRef.current || actorRef.current !== actorKey() || invalidPendingIntent) { setStatus("当前账号身份无法验证或待恢复请求异常，请重新读取后再编辑。"); return; }
    setDrafts((items) => [...items, { record_key: newKey(), sku_refs: [], size_label: "", measurement_type: "body", values: [{ dimension: "bust", label_es: "Pecho", unit: "cm", minimum: "", maximum: "" }] }]);
  };
  const chooseConflict = (id: string, choice: "local" | "latest") => {
    const nextChoices = { ...conflictChoices, [id]: choice };
    if (conflicts.every((conflict) => nextChoices[conflict.id])) {
      setDrafts(resolveMeasurementConflicts(draftsRef.current, conflicts, nextChoices));
      setConflicts([]);
      setConflictChoices({});
      setStatus("并发冲突已解决；独立修改已合并，可继续编辑并核对。");
    } else setConflictChoices(nextChoices);
  };
  const loadLatest = async () => {
    if (!data || pending || busy) return;
    const key = contextRef.current, actor = actorKey();
    setLoading(true);
    try {
      const parsed = parseSizeMeasurements(await apiRequest(`/api/v1/products/${encodeURIComponent(productKey)}/size-measurements`));
      if (!parsed) throw new Error("返回的尺码测量数据无法识别。");
      if (contextRef.current !== key || actorRef.current !== actor || actorKey() !== actor) return;
      const outcome = rebaseMeasurementRecords(baseRef.current, draftsRef.current, parsed.records);
      baseRef.current = structuredClone(parsed.records); setData(parsed); setDrafts(outcome.records); setConflicts(outcome.conflicts); setConflictChoices({});
      setNeedsRefresh(false); setConfirmation(null);
      setStatus(outcome.conflicts.length ? `已获取最新版本并自动合并独立修改；有 ${outcome.conflicts.length} 项冲突待选择。` : "已获取最新版本，当前输入已合并并保留。请重新核对。");
    } catch (error) { if (contextRef.current === key) setStatus(error instanceof Error ? error.message : "获取最新版本失败；输入仍保留。"); }
    finally { if (contextRef.current === key) setLoading(false); }
  };

  const submit = async (request: Pending) => {
    const requestContext = `${request.productKey}\u001f${request.actor}`;
    const isCurrent = () => contextRef.current === requestContext && actorRef.current === request.actor && actorKey() === request.actor;
    if (!request.actor || request.productKey !== productKey || !isCurrent()) {
      if (isCurrent()) setStatus("当前账号身份无法验证，请重新读取后再操作。");
      return;
    }
    if (disabledRef.current || !canWriteAsCurrentRole()) {
      if (isCurrent()) setStatus("当前账号没有编辑商品的权限。");
      return;
    }
    if (!persistPending(request)) { if (isCurrent()) setStatus("无法安全保存待处理请求，本次未发送。请检查本页签存储后重试。"); return; }
    setBusy(true);
    try {
      const payload = await apiRequest(`/api/v1/products/${encodeURIComponent(productKey)}/size-measurements`, { method: "POST", body: request.body, idempotencyKey: request.key });
      const resultData = payload && typeof payload === "object" && "data" in payload ? (payload as { data?: unknown }).data : payload;
      const parsed = parseSizeMeasurements({ data: resultData && typeof resultData === "object"
        ? { ...(resultData as Record<string, unknown>), sku_options: data?.sku_options } : null });
      if (!parsed) throw new Error("保存结果无法确认，请刷新核对。");
      clearPersistedPending(request);
      if (!isCurrent()) return;
      setData(parsed); baseRef.current = structuredClone(parsed.records); setDrafts(structuredClone(parsed.records)); setPending(null); pendingRef.current = null;
      setConfirmation(null); setReason(""); setNeedsRefresh(false); setConflicts([]); setConflictChoices({}); setStatus("已保存。"); setEditing(false); revisionCallbackRef.current?.(parsed.revision_id);
      setInvalidPendingIntent(false);
    } catch (error) {
      if (!isCurrent()) return;
      const reasonCode = reasonOf(error);
      if (error instanceof ApiError && error.status && error.status >= 400 && error.status < 500 && knownReasons.has(reasonCode)) {
        clearPersistedPending(request);
        setPending(null); pendingRef.current = null;
        setInvalidPendingIntent(false);
        if (["revision_conflict", "revision_chain_mismatch", "size_measurements_conflict", "sku_not_active_for_product"].includes(reasonCode)) setNeedsRefresh(true);
        setStatus(error.message || "保存失败，输入仍保留。");
      } else {
        setStatus("保存结果未知；表单已冻结。请使用原请求重试，避免重复写入。");
      }
    } finally { if (isCurrent()) setBusy(false); }
  };

  const confirm = () => {
    if (pending) { if (!busy && !disabledRef.current) void submit(pending); return; }
    if (disabledRef.current || !data || loading || busy || invalidPendingIntent || !canWriteAsCurrentRole()) return;
    if (!actorKey() || actorRef.current !== actorKey()) { setStatus("当前账号身份无法验证，请重新读取后再编辑。"); return; }
    if (unresolvedConflicts.length) { setStatus("请先逐项解决并发冲突，再确认保存。"); return; }
    if (needsRefresh) { setStatus("请先获取最新版本；当前输入已保留。"); return; }
    const validation = validateMeasurementRecords(finalDrafts, reason);
    if (validation) { setStatus(validation); return; }
    if (!confirmation) { setConfirmation(structuredClone(finalDrafts)); setStatus(`请核对即将保存的 ${finalDrafts.length} 条记录，然后确认或返回编辑。`); return; }
    const request: Pending = { productKey, key: globalThis.crypto?.randomUUID?.() ?? newKey(), actor: actorKey(), body: {
      expected_revision_id: data.revision_id, records: structuredClone(confirmation), change_reason: reason.trim(),
    } };
    if (!persistPending(request)) { setStatus("无法安全保存待处理请求，本次未发送。请检查本页签存储后重试。"); return; }
    setPending(request); pendingRef.current = request; setConfirmation(null); void submit(request);
  };

  if (loading && !data) return <section className="size-measurements"><LoadingState>正在读取尺码与测量</LoadingState>{status && <p role="status">{status}</p>}</section>;
  if (loadError && !data) return <section className="size-measurements"><ErrorState>{status || "尺码与测量读取失败；当前输入未被修改。"}</ErrorState><button type="button" onClick={() => setRefresh((value) => value + 1)}>重新读取</button></section>;
  if (!data) return null;

  return <section className="size-measurements" aria-label="尺码与测量">
    <header className="size-measurements-heading"><div><h3>尺码与测量</h3><p>以商品版本 {data.revision_id} 为基准</p></div>
      {editingView && <button type="button" onClick={() => void loadLatest()} disabled={disabled || loading || busy || Boolean(pending) || conflicts.length > 0}>获取最新版本</button>}
      {canEdit && !editing && !pending && <button type="button" onClick={() => { setDrafts(structuredClone(data.records)); setReason(""); setEditing(true); }}>编辑</button>}
      {editing && !pending && <button type="button" disabled={busy} onClick={() => {
        const changed = drafts.length !== data.records.length || drafts.some((draft, index) => JSON.stringify(draft) !== JSON.stringify(data.records[index])) || Boolean(reason.trim());
        if (changed && !window.confirm("放弃尚未保存的测量修改？")) return;
        setDrafts(structuredClone(data.records)); setReason(""); setConfirmation(null); setConflicts([]); setConflictChoices({}); setNeedsRefresh(false); setEditing(false); setStatus(changed ? "已放弃未保存修改。" : "已退出编辑。");
      }}>取消编辑</button>}</header>
    {status && <p role="status" className="size-measurements-status">{status}</p>}
    {missingMeasurementOptions.length > 0 && <p role="status" className="size-measurements-alert">
      尚有 {missingMeasurementOptions.length} 个活动 SKU 缺少尺码测量：{missingMeasurementOptions.slice(0, 5).map((option) =>
        `${option.internal_sku} · ${option.style_name} · ${option.variant_key}${option.dimensions ? ` · ${option.dimensions}` : ""}`,
      ).join("；")}{missingMeasurementOptions.length > 5 ? `；另有 ${missingMeasurementOptions.length - 5} 个` : ""}。
    </p>}
    {conflicts.length > 0 && <section aria-label="并发冲突" className="size-measurements-alert">
      <h4>并发修改需要逐项确认</h4>
      {conflicts.map((conflict) => <fieldset key={conflict.id}>
        <legend>记录 {conflict.recordKey}：{conflictTitle(conflict)}</legend>
        <label><input type="radio" name={`conflict-${conflict.id}`} checked={conflictChoices[conflict.id] === "local"}
          onChange={() => chooseConflict(conflict.id, "local")} />保留当前输入：{conflictValueText(conflict.localExists, conflict.localValue)}</label>
        <label><input type="radio" name={`conflict-${conflict.id}`} checked={conflictChoices[conflict.id] === "latest"}
          onChange={() => chooseConflict(conflict.id, "latest")} />使用最新版本：{conflictValueText(conflict.latestExists, conflict.latestValue)}</label>
      </fieldset>)}
      <p role="status">{unresolvedConflicts.length ? `尚有 ${unresolvedConflicts.length} 项冲突未解决。` : "冲突已解决；草稿已应用所选版本，可继续核对。"}</p>
    </section>}
    {!editingView && data.records.length === 0 && <p>尚无尺码测量记录。</p>}
    {!editingView && data.records.length > 0 && <ul className="size-measurements-summary">{data.records.map((record) => {
      const historic = isArchivedMeasurementRecord(record, data.sku_options);
      return <li key={record.record_key}>
        <div className="size-measurements-summary-heading"><strong>{record.size_label || "未命名尺码"}</strong><span>{typeLabels[record.measurement_type]}</span>{historic && <span className="size-measurements-badge">历史 SKU，只读</span>}</div>
        {record.sku_refs.length > 0 && <small>SKU：{record.sku_refs.map((sku) => `${sku}${data.sku_options.some((option) => option.internal_sku === sku && option.active) ? "" : "（历史/未知）"}`).join("、")}</small>}
        <ul>{record.values.map((value, index) => <li key={`${record.record_key}-${index}`}><span>{value.label_es || value.dimension || "未命名测量项"}</span><strong>{value.minimum || value.maximum ? `${value.minimum || "—"}–${value.maximum || "—"}` : value.minimum || value.maximum || "未记录数值"} {value.unit}</strong></li>)}</ul>
        {record.source && <details><summary>来源证据</summary><dl>{Object.entries(record.source).map(([key, value]) => <div key={key}><dt>{key}</dt><dd>{String(value)}</dd></div>)}</dl></details>}
      </li>;
    })}</ul>}
    {editingView && <div className="size-measurements-records">
      {finalDrafts.map((record) => {
        const historic = isArchivedMeasurementRecord(record, data.sku_options);
        const editable = canEdit && !historic;
        return <article className="size-measurements-record" key={record.record_key}>
          <div className="size-measurements-record-heading"><h4>{record.size_label || "新尺码记录"}</h4>{historic && <span className="size-measurements-badge">历史 SKU，只读</span>}</div>
          {record.source && <p className="size-measurements-source">来源证据：{Object.entries(record.source).map(([key, value]) => `${key}: ${String(value)}`).join(" · ")}</p>}
          <label>关联活动 SKU（可多选）<select multiple value={record.sku_refs.filter((sku) => activeOptions.some((option) => option.internal_sku === sku))}
            disabled={!editable} onChange={(event) => {
              const selected = Array.from(event.currentTarget.selectedOptions).map((option) => option.value);
              const preserveHistoric = record.sku_refs.filter((sku) => !activeOptions.some((item) => item.internal_sku === sku));
              updateRecord(record.record_key, { sku_refs: [...preserveHistoric, ...selected] });
            }}>{activeOptions.map((option) => <option key={option.internal_sku} value={option.internal_sku}>{option.internal_sku} · {option.style_name} · {option.variant_key}{option.dimensions ? ` · ${option.dimensions}` : ""}</option>)}</select></label>
          {historic && <p className="size-measurements-hint">此记录含已归档或未知 SKU，保持只读。可复制后关联活动 SKU。</p>}
          <div className="size-measurements-fields"><label>尺码名称<input maxLength={120} value={record.size_label} disabled={!editable} onChange={(event) => updateRecord(record.record_key, { size_label: event.target.value })} /></label>
            <label>测量类型<select value={record.measurement_type} disabled={!editable} onChange={(event) => updateRecord(record.record_key, { measurement_type: event.target.value as MeasurementRecord["measurement_type"] })}>{Object.entries(typeLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select></label></div>
          <div className="size-measurements-values">{record.values.map((value, index) => <div className="size-measurements-value" key={`${record.record_key}-${index}`}>
            <label>测量项<select value={common.some(([key]) => key === value.dimension) ? value.dimension : "__custom__"} disabled={!editable} onChange={(event) => {
              const next = [...record.values]; const known = common.find(([key]) => key === event.target.value);
              next[index] = { ...value, dimension: known ? String(known[0]) : "", label_es: known ? String(known[1]) : value.label_es }; updateRecord(record.record_key, { values: next });
            }}><option value="">选择</option>{common.map(([key, es, zh]) => <option key={key} value={key}>{zh}（{es}）</option>)}<option value="__custom__">自定义/历史测量项（西语）</option></select></label>
            {(value.dimension === "" || !common.some(([key]) => key === value.dimension)) ? <label>测量名称（西语）<input maxLength={120} value={value.label_es} disabled={!editable} onChange={(event) => { const next = [...record.values]; next[index] = { ...value, label_es: event.target.value, dimension: value.dimension || event.target.value.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "").slice(0, 64) }; updateRecord(record.record_key, { values: next }); }} /></label> : <span>{value.label_es}（西语名称）</span>}
            <label>单位<select value={value.unit} disabled={!editable} onChange={(event) => { const next = [...record.values]; next[index] = { ...value, unit: event.target.value }; updateRecord(record.record_key, { values: next }); }}><option value="cm">厘米 (cm)</option><option value="mm">毫米 (mm)</option><option value="in">英寸 (in)</option></select></label>
            <label>最小值<input inputMode="decimal" value={value.minimum} disabled={!editable} onChange={(event) => { const next = [...record.values]; next[index] = { ...value, minimum: event.target.value }; updateRecord(record.record_key, { values: next }); }} /></label>
            <label>最大值<input inputMode="decimal" value={value.maximum} disabled={!editable} onChange={(event) => { const next = [...record.values]; next[index] = { ...value, maximum: event.target.value }; updateRecord(record.record_key, { values: next }); }} /></label>
            {editable && <button type="button" onClick={() => updateRecord(record.record_key, { values: record.values.filter((_, i) => i !== index) })}>移除此测量项</button>}
          </div>)}{editable && <button type="button" onClick={() => updateRecord(record.record_key, { values: [...record.values, { dimension: "", label_es: "", unit: "cm", minimum: "", maximum: "" } as MeasurementValue] })}>添加测量项</button>}</div>
          {editable && <button type="button" onClick={() => setDrafts((items) => items.filter((item) => item.record_key !== record.record_key))}>删除尺码记录</button>}
          {canEdit && historic && <button type="button" onClick={() => setDrafts((items) => [...items, { ...structuredClone(record), record_key: newKey(), sku_refs: [] }])}>复制为新活动 SKU 记录</button>}
        </article>;
      })}
    </div>}
    {editingView && !disabled && hasWritePermission && <div className="size-measurements-actions"><label>修改理由<input value={reason} maxLength={500} disabled={!canEdit || busy || Boolean(pending)} onChange={(event) => setReason(event.target.value)} /></label>
      {!confirmation ? <button type="button" disabled={!canEdit || busy || Boolean(pending) || loading} onClick={addRecord}>添加尺码记录</button> : null}
      <button type="button" disabled={disabled || loading || busy || (pending ? !sessionActor || sessionActor !== actorKey() : (!canEdit || needsRefresh || unresolvedConflicts.length > 0))} onClick={confirm}>{pending ? "重试同一保存请求" : confirmation ? "确认保存" : "确认并保存"}</button>
      {confirmation && !pending && <button type="button" disabled={busy} onClick={() => { setDrafts(structuredClone(confirmation)); setConfirmation(null); setStatus("已返回编辑；尚未保存。"); }}>返回编辑</button>}
    </div>}
  </section>;
}
