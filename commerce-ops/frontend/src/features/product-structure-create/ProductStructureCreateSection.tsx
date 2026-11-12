import { TaskLink } from "../../shared/components/TaskLink";
import { useStructureDraft } from "../product-structure-page/structureDraftContext";
import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent } from "react";
import { z } from "zod";
import { ApiError, apiRequest } from "../../shared/api/client";
import {
  apiPath, createEnvelopeSchema, duplicateName, galleryEnvelopeSchema, isValidCreateBody,
  isValidPendingCreate, isValidPendingUpload, optionsEnvelopeSchema, pendingStorageKey,
  suggestionEnvelopeSchema, uploadEnvelopeSchema,
} from "./structureCreateDomain";
import type { CreateBody, FieldValue, GalleryMedia, PendingCreate, PendingUpload, StructureDimension, StructureField, StructureOptions } from "./structureCreateDomain";
import "./productStructureCreate.css";

type Kind = "style" | "variant";
type Stage = "edit" | "review";
type Suggestion = { name_es: string; variant_name_es?: string | null; explanation_zh?: string; conflict?: unknown };
type Props = { productKey: string; disabled?: boolean; refreshRevision?: string | null; onRevisionChange?: (revisionId: string) => void };
type UploadIntentState = { pending: PendingUpload | null; invalid: boolean };

const actorFromMeta = () => {
  const actor = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim();
  return actor && !["anonymous", "unknown"].includes(actor.toLowerCase()) ? actor : null;
};
const mayWrite = () => ["EDITOR", "PUBLISHER", "ADMIN"].includes(document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toUpperCase() ?? "");
const newKey = () => {
  if (!globalThis.crypto?.randomUUID) throw new Error("浏览器缺少安全随机数支持，请更新后重试。");
  return globalThis.crypto.randomUUID();
};
const readStored = <T,>(key: string, validate: (value: unknown) => value is T): { value: T | null; invalid: boolean } => {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return { value: null, invalid: false };
    const parsed: unknown = JSON.parse(raw);
    return validate(parsed) ? { value: parsed, invalid: false } : { value: null, invalid: true };
  } catch { return { value: null, invalid: true }; }
};
const errorMessage = (error: unknown) => error instanceof Error ? error.message : "请求未完成，请检查状态后重试。";
const isRevisionConflict = (error: unknown) => error instanceof ApiError && (error.code === "version_conflict" || ["revision_conflict", "revision_chain_mismatch"].includes(error.reason ?? ""));
const knownRejection = (error: unknown) => error instanceof ApiError && error.status !== undefined && error.status >= 400 && error.status < 500;
const dimensionActive = (dimension: StructureDimension) => !["unused", "not_used"].includes(dimension.usage);
const normalizedSize = (value: string | null | undefined) => {
  if (value == null) return null;
  const normalized = value.normalize("NFKC").trim().replace(/\s+/gu, " ").toLocaleLowerCase("es");
  return ["one_size", "onesize", "one size", "unica", "única", "talla unica", "talla única"].includes(normalized) ? "one_size" : value;
};
const safeFieldValue = (value: string): FieldValue => value;
const uploadHash = async (file: File) => {
  if (!globalThis.crypto?.subtle) throw new Error("浏览器无法校验图片文件，请在安全连接中重新打开页面。");
  const digest = await globalThis.crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  return [...new Uint8Array(digest)].map((value) => value.toString(16).padStart(2, "0")).join("");
};

export function ProductStructureCreateSection({ productKey, disabled = false, refreshRevision = null, onRevisionChange }: Props) {
  const actor = actorFromMeta();
  return <ProductStructureCreateContent key={`${actor ?? "missing"}:${productKey}`} productKey={productKey} actor={actor} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={onRevisionChange} />;
}

function ProductStructureCreateContent({ productKey, actor, disabled, refreshRevision, onRevisionChange }: Props & { actor: string | null }) {
  const [options, setOptions] = useState<StructureOptions | null>(null);
  const [media, setMedia] = useState<GalleryMedia[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [kind, setKind] = useState<Kind | null>(null);
  const [stage, setStage] = useState<Stage>("edit");
  const [styleId, setStyleId] = useState("");
  const [name, setName] = useState("");
  const [initialVariantName, setInitialVariantName] = useState("");
  const [dimensionValues, setDimensionValues] = useState<Record<string, string>>({});
  const [fieldValues, setFieldValues] = useState<Record<string, FieldValue>>({});
  const [selectedMedia, setSelectedMedia] = useState<string[]>([]);
  const [suggestion, setSuggestion] = useState<Suggestion | null>(null);
  const [suggestionBusy, setSuggestionBusy] = useState(false);
  const [suggestionNote, setSuggestionNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [uploadBusy, setUploadBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [createdVariant, setCreatedVariant] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(() => actor ? readStored(pendingStorageKey(actor, productKey, "create"), (value): value is PendingCreate => isValidPendingCreate(value, actor, productKey)) : { value: null, invalid: false });
  const [uploadIntent, setUploadIntent] = useState<UploadIntentState>(() => {
    if (!actor) return { pending: null, invalid: false };
    const stored = readStored(pendingStorageKey(actor, productKey, "upload"), (value): value is PendingUpload => isValidPendingUpload(value, actor, productKey));
    return { pending: stored.value, invalid: stored.invalid };
  });
  useStructureDraft("product-structure-create", Boolean(kind && (name || initialVariantName || Object.values(dimensionValues).some(Boolean) || Object.keys(fieldValues).length || selectedMedia.length)) || busy || uploadBusy || Boolean(pending.value || pending.invalid || uploadIntent.pending || uploadIntent.invalid));
  const sequence = useRef(0);
  const suggestionSequence = useRef(0);
  const previousRefreshRevision = useRef(refreshRevision);
  const uploadLock = useRef(false);
  const disabledRef = useRef(disabled);
  const canWrite = Boolean(actor && mayWrite() && !disabled && !busy && !pending.value && !pending.invalid && !uploadIntent.pending && !uploadIntent.invalid);
  const canEdit = Boolean(actor && mayWrite() && !disabled && !busy && !pending.value && !pending.invalid);
  const canStart = Boolean(actor && mayWrite() && !disabled && !busy && !pending.value && !pending.invalid && !uploadIntent.invalid);
  const activeStyles = useMemo(() => options?.styles.filter((item) => item.status !== "archived") ?? [], [options]);
  const applicableDimensions = useMemo(() => options?.dimensions.filter(dimensionActive) ?? [], [options]);
  const applicableFields = useMemo(() => options?.fields.filter((field) => field.scope !== "product" && (kind === "style" || field.scope !== "style")) ?? [], [kind, options]);
  const selectedStyle = activeStyles.find((style) => style.style_id === styleId);
  const existingNames = kind === "style" ? options?.styles.map((style) => style.name) ?? [] : selectedStyle?.variants.map((variant) => variant.name || variant.variant_key) ?? [];
  const duplicate = duplicateName(name, existingNames);
  const duplicateIdentity = kind === "variant" && Boolean(selectedStyle?.variants.some((variant) => variant.status !== "archived"
    && variant.color === (dimensionValues.color?.trim() || null)
    && normalizedSize(variant.size) === normalizedSize(dimensionValues.size?.trim() || null)));

  const load = useCallback(async (signal?: AbortSignal) => {
    const current = ++sequence.current;
    setLoading(true); setLoadError("");
    const [optionsResult, mediaResult] = await Promise.allSettled([
      apiRequest(apiPath(productKey, "structure/options"), { signal, schema: optionsEnvelopeSchema }),
      apiRequest(apiPath(productKey, "gallery"), { signal, schema: galleryEnvelopeSchema }),
    ]);
    if (signal?.aborted || current !== sequence.current) return;
    if (optionsResult.status === "fulfilled") {
      setOptions(optionsResult.value.data);
      setStyleId((value) => value && optionsResult.value.data.styles.some((item) => item.style_id === value && item.status !== "archived") ? value : optionsResult.value.data.styles.find((item) => item.status !== "archived")?.style_id ?? "");
    } else { setOptions(null); setLoadError(errorMessage(optionsResult.reason)); }
    if (mediaResult.status === "fulfilled") setMedia(mediaResult.value.data);
    else if (optionsResult.status === "fulfilled") setLoadError((currentError) => currentError || `图库暂时无法读取：${errorMessage(mediaResult.reason)}`);
    setLoading(false);
  }, [productKey]);

  useEffect(() => {
    disabledRef.current = disabled;
  }, [disabled]);

  useEffect(() => {
    const controller = new AbortController();
    // This effect synchronizes component state with the mounted product's API snapshot.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load(controller.signal);
    return () => { controller.abort(); sequence.current += 1; suggestionSequence.current += 1; };
  }, [load, refreshRevision]);

  useEffect(() => {
    if (previousRefreshRevision.current === refreshRevision) return;
    previousRefreshRevision.current = refreshRevision;
    if (!refreshRevision || pending.value || pending.invalid) return;
    // Keep the editor values, but invalidate any review or AI suggestion based on an older Revision.
    suggestionSequence.current += 1;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setSuggestion(null); setSuggestionBusy(false); setStage("edit");
    setSuggestionNote("商品版本已更新，当前输入已保留；请重新预览后确认新增。");
  }, [pending.invalid, pending.value, refreshRevision]);

  const openEditor = (nextKind: Kind) => {
    suggestionSequence.current += 1;
    setKind(nextKind); setStage("edit"); setName(""); setInitialVariantName(""); setDimensionValues({}); setFieldValues({});
    setSelectedMedia([]); setSuggestion(null); setSuggestionNote(""); setError(""); setNotice("");
    if (nextKind === "variant") setStyleId(activeStyles[0]?.style_id ?? "");
  };
  const closeEditor = () => {
    if (busy || uploadBusy) return;
    suggestionSequence.current += 1;
    setKind(null); setStage("edit"); setSuggestion(null); setError(""); setNotice("");
  };
  const requestSuggestion = async () => {
    if (!kind || !options || !selectedMedia.length || !actor || disabledRef.current) return;
    const sequenceId = ++suggestionSequence.current;
    setSuggestionBusy(true); setSuggestionNote("正在生成建议；你可以继续手动编辑名称。");
    const nameWhenStarted = name;
    const variantNameWhenStarted = initialVariantName;
    const body: Record<string, unknown> = { kind, media_sha256: selectedMedia.slice(0, 4), expected_revision_id: options.revision_id };
    if (kind === "variant") body.style_id = styleId;
    try {
      const result = await apiRequest(apiPath(productKey, "name-suggestions"), { method: "POST", body, idempotencyKey: newKey(), schema: suggestionEnvelopeSchema });
      if (sequenceId !== suggestionSequence.current || disabledRef.current) return;
      setSuggestion(result.data);
      const editedName = name !== nameWhenStarted || (kind === "style" && initialVariantName !== variantNameWhenStarted);
      setSuggestionNote(editedName ? "建议已返回，期间的手动输入保持不变。请单独选择是否采纳。" : result.data.explanation_zh || "建议已生成，请预览并明确选择是否采纳。");
    } catch (cause) {
      if (sequenceId === suggestionSequence.current) setSuggestionNote(`建议未能生成，手动填写仍可继续：${errorMessage(cause)}`);
    } finally { if (sequenceId === suggestionSequence.current) setSuggestionBusy(false); }
  };
  const applySuggestion = (field: "name" | "variant") => {
    if (!suggestion || disabledRef.current) return;
    if (field === "name") setName(suggestion.name_es);
    else if (suggestion.variant_name_es) setInitialVariantName(suggestion.variant_name_es);
    setSuggestionNote("已采纳所选建议；保存前仍可修改。");
  };
  const toggleMedia = (sha256: string) => {
    suggestionSequence.current += 1; setSuggestion(null); setSuggestionBusy(false);
    setSelectedMedia((current) => current.includes(sha256) ? current.filter((item) => item !== sha256) : [...current, sha256]);
  };

  const uploadFiles = async (files: FileList | File[]) => {
    if (!actor || uploadLock.current || disabledRef.current || pending.value || pending.invalid || uploadIntent.invalid || !files.length) return;
    uploadLock.current = true; setUploadBusy(true); setError(""); setNotice("");
    try {
      for (const file of Array.from(files)) {
        if (!/^image\/(jpeg|png|webp)$/i.test(file.type) || file.size <= 0 || file.size > 20 * 1024 * 1024) {
          setNotice(`${file.name} 未上传：仅接受非空且不超过 20 MiB 的 JPEG、PNG 或 WebP。`); continue;
        }
        const digest = await uploadHash(file);
        const existing = uploadIntent.pending;
        const matching = existing && existing.sha256 === digest && existing.filename === file.name && existing.size === file.size && existing.lastModified === file.lastModified;
        if (uploadIntent.invalid || (existing && !matching)) {
          setError("存在未核对的图片上传请求。请先重新选择原文件恢复同一请求；不能用新图片替换原幂等操作。"); break;
        }
        const intent: PendingUpload = matching ? existing : {
          actor, productKey, endpoint: apiPath(productKey, "gallery"), key: newKey(), filename: file.name,
          size: file.size, lastModified: file.lastModified, sha256: digest,
        };
        if (!matching) {
          try { sessionStorage.setItem(pendingStorageKey(actor, productKey, "upload"), JSON.stringify(intent)); }
          catch { setError("浏览器无法保存图片上传请求，未上传。请检查会话存储后重试。"); break; }
          setUploadIntent({ pending: intent, invalid: false });
        }
        const form = new FormData(); form.append("file", file, file.name);
        let response: Response;
        try {
          response = await fetch(intent.endpoint, { method: "POST", credentials: "same-origin", redirect: "error", headers: {
            Accept: "application/json", "X-CSRF-Token": document.querySelector<HTMLMetaElement>('meta[name="csrf-token"]')?.content ?? "", "Idempotency-Key": intent.key,
          }, body: form });
        } catch {
          setError(`${file.name} 上传结果未知。原文件及幂等请求已保留；重新选择同一文件后可恢复。`); break;
        }
        let payload: unknown;
        try { payload = await response.json(); } catch { payload = undefined; }
        if (response.url && new URL(response.url).origin !== window.location.origin) {
          setError(`${file.name} 上传响应跨站，结果未知；原请求已保留。`); break;
        }
        if (!response.ok) {
          if (response.status >= 400 && response.status < 500) {
            sessionStorage.removeItem(pendingStorageKey(actor, productKey, "upload")); setUploadIntent({ pending: null, invalid: false });
            setError(`${file.name} 上传未完成：${describeApiFailure(payload)} 可检查文件后重新选择。`);
          } else setError(`${file.name} 上传结果未知。原文件及幂等请求已保留；重新选择同一文件后可恢复。`);
          break;
        }
        const parsed = uploadEnvelopeSchema.safeParse(payload);
        if (!parsed.success) { setError(`${file.name} 上传返回无法识别，结果未知；原请求已保留。`); break; }
        sessionStorage.removeItem(pendingStorageKey(actor, productKey, "upload")); setUploadIntent({ pending: null, invalid: false });
        suggestionSequence.current += 1; setSuggestion(null); setSuggestionBusy(false);
        setMedia((current) => current.some((item) => item.sha256 === parsed.data.data.sha256) ? current : [...current, parsed.data.data]);
        setSelectedMedia((current) => current.includes(parsed.data.data.sha256) ? current : [...current, parsed.data.data.sha256]);
        setNotice(`${file.name} 已加入图库并选中；图片上传成功不等于结构创建成功。`);
      }
    } catch (cause) { setError(errorMessage(cause)); }
    finally { uploadLock.current = false; setUploadBusy(false); }
  };

  const buildBody = (): CreateBody | null => {
    if (!kind || !options) return null;
    const name_es = name.trim().replace(/\s+/gu, " ");
    const fields: Record<string, FieldValue> = {};
    for (const field of applicableFields) {
      const value = fieldValues[field.key];
      if (value !== undefined && value !== "" && !(Array.isArray(value) && value.length === 0)) fields[field.key] = value;
    }
    const body: CreateBody = {
      expected_revision_id: options.revision_id, kind, name_es,
      dimensions: Object.fromEntries(applicableDimensions.map((dimension) => [dimension.key, dimensionValues[dimension.key]?.trim() || null])),
      fields, media_sha256: selectedMedia,
    };
    if (kind === "style") body.variant_name_es = initialVariantName.trim().replace(/\s+/gu, " ");
    else body.style_id = styleId;
    return body;
  };
  const validate = (body: CreateBody | null) => {
    if (!body) return "请先选择新增类型并读取商品选项。";
    if (!body.name_es) return kind === "style" ? "请填写款式名称（西语）。" : "请填写规格名称（西语）。";
    if (duplicate) return "该商品或款式已有同名项目；归档项请先恢复使用。";
    if (kind === "style" && !body.variant_name_es?.trim()) return "请填写首个规格名称（西语）。";
    if (kind === "variant" && !activeStyles.some((item) => item.style_id === styleId)) return "请选择一个仍在使用的款式。";
    if (kind === "variant" && duplicateIdentity) return "相同款式、颜色和尺码的活动变体已存在；请改用已有变体，避免重复身份或 SKU。";
    if (selectedMedia.length === 0) return "请至少选择一张图片作为新变体详情图。";
    for (const spec of applicableDimensions) if (spec.required && !dimensionValues[spec.key]?.trim()) return `请填写必填维度：${spec.key}。`;
    for (const spec of applicableFields) {
      const value = fieldValues[spec.key];
      if (spec.required && (value === undefined || value === "" || Array.isArray(value) && value.length === 0)) return `请填写必填字段：${spec.label}。`;
      if (value !== undefined && value !== "" && ["measurement", "duration"].includes(spec.type)) {
        const input = typeof value === "object" && !Array.isArray(value) ? value : null;
        if (!input?.amount?.trim() || !input.unit?.trim()) return `请填写完整的${spec.label}数值和单位。`;
      }
      if (value !== undefined && value !== "" && spec.type === "range") {
        const input = typeof value === "object" && !Array.isArray(value) ? value : null;
        if (!input?.minimum?.trim() || !input.maximum?.trim() || !input.unit?.trim()) return `请填写完整的${spec.label}最小值、最大值和单位。`;
      }
      if (typeof value === "string" && spec.type === "integer" && value && !/^-?\d+$/.test(value)) return `${spec.label}必须是整数。`;
    }
    return "";
  };
  const preview = () => {
    const body = buildBody(); const problem = validate(body);
    if (problem) { setError(problem); return; }
    setError(""); setStage("review");
  };
  const pendingIsCurrent = (value: unknown): value is PendingCreate => actor !== null && isValidPendingCreate(value, actor, productKey);
  const submitPending = async (intent: PendingCreate) => {
    if (!actor || disabledRef.current || !mayWrite() || busy || !pendingIsCurrent(intent)) return;
    setBusy(true); setError(""); setNotice("正在发送已冻结的新增请求…"); setPending({ value: intent, invalid: false });
    try {
      const response = await apiRequest(intent.endpoint, { method: "POST", body: intent.body, idempotencyKey: intent.key, schema: createEnvelopeSchema });
      sessionStorage.removeItem(pendingStorageKey(actor, productKey, "create")); setPending({ value: null, invalid: false });
      setCreatedVariant(response.data.variant_id); setNotice("规格已新增，可继续配置主图或添加尺码。"); setKind(null); setStage("edit");
      await load();
      onRevisionChange?.(response.data.revision_id);
    } catch (cause) {
      if (knownRejection(cause)) {
        sessionStorage.removeItem(pendingStorageKey(actor, productKey, "create")); setPending({ value: null, invalid: false });
        if (isRevisionConflict(cause)) {
          setStage("edit");
          setError("商品 Revision 已变化，原请求没有按新版本自动重发。正在读取新版本；你的字段和图片选择会保留，请重新预览后确认。");
          await load();
        } else setError(`${friendlyMutationError(cause)} 输入和媒体选择仍保留。`);
      } else {
        setPending({ value: intent, invalid: false });
        setError("请求结果未知。已冻结原始字段、Revision、媒体引用与幂等键；请重试原请求，不要建立另一份新增请求。");
      }
    } finally { setBusy(false); }
  };
  const confirmCreate = () => {
    if (!actor || !canWrite) return;
    const body = buildBody(); const problem = validate(body);
    if (problem || !body || !isValidCreateBody(body)) { setError(problem || "新增内容格式无法验证，未发送。"); return; }
    const intent: PendingCreate = { actor, productKey, endpoint: apiPath(productKey, "structure"), key: newKey(), body };
    try { sessionStorage.setItem(pendingStorageKey(actor, productKey, "create"), JSON.stringify(intent)); }
    catch { setError("浏览器无法保存原始请求，未发送。请检查会话存储后重试。"); return; }
    setPending({ value: intent, invalid: false }); void submitPending(intent);
  };

  const updateFieldValue = (field: StructureField, event: ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
    const target = event.target;
    let next: FieldValue;
    if (field.type === "boolean") next = target.value === "" ? "" : target.value === "true";
    else if (field.type === "multi_enum" && target instanceof HTMLSelectElement) next = Array.from(target.selectedOptions, (option) => option.value);
    else next = safeFieldValue(target.value);
    setFieldValues((current) => {
      const nextValues = { ...current };
      if (field.type === "boolean" && next === "") delete nextValues[field.key];
      else nextValues[field.key] = next;
      return nextValues;
    });
  };
  const fieldControl = (field: StructureField) => {
    const value = fieldValues[field.key];
    const common = { disabled: !canWrite || busy || uploadBusy, onChange: (event: ChangeEvent<HTMLInputElement | HTMLSelectElement>) => updateFieldValue(field, event), "aria-label": field.label };
    if (["enum", "multi_enum", "boolean"].includes(field.type)) return <select {...common} multiple={field.type === "multi_enum"} value={field.type === "multi_enum" ? Array.isArray(value) ? value : [] : field.type === "boolean" ? value === true ? "true" : value === false ? "false" : "" : typeof value === "string" ? value : ""}>
      {field.type !== "multi_enum" && <option value="">请选择</option>}{field.type === "boolean" ? <><option value="true">是</option><option value="false">否</option></> : field.options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
    </select>;
    if (["measurement", "duration", "range"].includes(field.type)) {
      const objectValue = value && typeof value === "object" && !Array.isArray(value) ? value : { unit: field.unit ?? field.units[0] ?? "" };
      const setPart = (key: "amount" | "minimum" | "maximum" | "unit", part: string) => {
        setFieldValues((current) => {
          const before = current[field.key] && typeof current[field.key] === "object" && !Array.isArray(current[field.key]) ? current[field.key] as Exclude<FieldValue, string | boolean | string[]> : objectValue;
          return { ...current, [field.key]: { ...before, [key]: part } };
        });
      };
      return <span className="psc-measure-inputs">{field.type === "range" ? <><input type="number" step="any" aria-label={`${field.label}最小值`} disabled={!canWrite || busy || uploadBusy} value={objectValue.minimum ?? ""} onChange={(event) => setPart("minimum", event.target.value)} /><input type="number" step="any" aria-label={`${field.label}最大值`} disabled={!canWrite || busy || uploadBusy} value={objectValue.maximum ?? ""} onChange={(event) => setPart("maximum", event.target.value)} /></> : <input type="number" step="any" aria-label={field.label} disabled={!canWrite || busy || uploadBusy} value={objectValue.amount ?? ""} onChange={(event) => setPart("amount", event.target.value)} />}<select aria-label={`${field.label}单位`} disabled={!canWrite || busy || uploadBusy} value={objectValue.unit ?? ""} onChange={(event) => setPart("unit", event.target.value)}>{field.units.map((unit) => <option key={unit} value={unit}>{unit}</option>)}</select></span>;
    }
    const inputType = field.type === "integer" ? "number" : "text";
    return <input {...common} type={inputType} step={field.type === "integer" ? "1" : undefined} value={typeof value === "string" ? value : ""} />;
  };

  if (!actor) return <section className="card psc-card"><h2>添加颜色或款式</h2><p className="psc-note">无法验证当前操作者身份，新增入口保持只读。</p></section>;
  return <section className="card psc-card" aria-busy={loading || busy || uploadBusy}>
    <header className="psc-head"><div><h2>添加颜色或款式</h2><p>按当前商品类型填写字段，系统会为新增变体分配独立 SKU。</p></div><span className="psc-revision">{options ? `Revision ${options.revision_id}` : loading ? "正在读取…" : "未读取"}</span></header>
    {loadError && <div className="psc-alert psc-alert-error" role="alert"><span>{loadError}</span><button type="button" disabled={loading} onClick={() => void load()}>重新读取</button></div>}
    {pending.invalid && <div className="psc-alert psc-alert-error" role="alert"><span>发现无法验证的新增请求记录。为避免重复分配 SKU，暂不允许建立新请求；请保留此会话并联系管理员核对。</span></div>}
    {pending.value && <div className="psc-alert psc-alert-warning" role="status"><div><strong>新增请求结果待核对</strong><p>已保存操作者、商品、Revision、全部字段、图片引用和原幂等键。重试只发送这份冻结请求。</p></div><button type="button" disabled={disabled || busy || !mayWrite()} onClick={() => void submitPending(pending.value!)}>重试原新增请求</button></div>}
    {uploadIntent.invalid && <div className="psc-alert psc-alert-error" role="alert">发现无法验证的图片上传记录。请核对会话后再上传。</div>}
    {uploadIntent.pending && <div className="psc-alert psc-alert-warning" role="status"><div><strong>图片上传结果待核对</strong><p>重新选择同一原文件后，组件会校验 SHA-256 并沿用原幂等键。</p></div><span>{uploadIntent.pending.filename}</span></div>}
    {!loading && options && <div className="psc-entry-actions"><span></span><div><button type="button" disabled={!canStart} onClick={() => openEditor("style")}>添加新款式</button><button type="button" className="psc-primary" disabled={!canStart || !activeStyles.length} onClick={() => openEditor("variant")}>添加颜色 / 规格</button></div></div>}
    {notice && <p className="psc-status" role="status">{notice}</p>}{createdVariant && <div className="psc-next"><TaskLink href={`/products/${encodeURIComponent(productKey)}/hero?variant_id=${encodeURIComponent(createdVariant)}`}>为新规格配置主图 →</TaskLink><TaskLink href="#structure-sizes" onClick={() => { const panel = document.getElementById("structure-sizes"); if (panel instanceof HTMLDetailsElement) panel.open = true; }}>继续添加尺码 →</TaskLink></div>}
    {kind && <div className="psc-editor">
      <div className="psc-steps" aria-label="新增流程"><span className={stage === "edit" ? "is-current" : "is-done"}>1 · 填写与选图</span><span className={stage === "review" ? "is-current" : ""}>2 · 核对并确认</span></div>
      {stage === "edit" ? <>
        {kind === "variant" && <label className="psc-field"><span>所属款式 *</span><select value={styleId} disabled={!canWrite} onChange={(event) => { setStyleId(event.target.value); setSuggestion(null); }}><option value="">请选择仍在使用的款式</option>{activeStyles.map((style) => <option key={style.style_id} value={style.style_id}>{style.name}</option>)}</select></label>}
        <label className="psc-field"><span>{kind === "style" ? "款式名称（西语） *" : "规格名称（西语） *"}</span><input aria-label={kind === "style" ? "款式名称（西语） *" : "规格名称（西语） *"} maxLength={120} autoComplete="off" value={name} disabled={!canWrite} onChange={(event) => setName(event.target.value)} aria-invalid={duplicate} /><small>{duplicate ? "同名项目已存在；归档项目应恢复使用。" : "名称可手动输入，也可先查看建议再决定是否采纳。"}</small></label>
        {kind === "style" && <label className="psc-field"><span>首个规格名称（西语） *</span><input aria-label="首个规格名称（西语） *" maxLength={120} autoComplete="off" value={initialVariantName} disabled={!canWrite} onChange={(event) => setInitialVariantName(event.target.value)} /><small>新款式和首个变体会在同一次结构请求中创建。</small></label>}
        <section className="psc-media"><header><div><h3>选择参考图片</h3><p>至少选一张；所选图片用于新变体详情图，后续需在主图页面配置主图。</p></div><label className="psc-upload">{uploadBusy ? "正在上传…" : uploadIntent.pending ? "选择原图片以恢复上传" : "上传图片"}<input type="file" accept="image/jpeg,image/png,image/webp" multiple disabled={!canEdit || uploadBusy || uploadIntent.invalid} onChange={(event) => { if (event.target.files) void uploadFiles(event.target.files); event.target.value = ""; }} /></label></header>
          {media.length ? <div className="psc-media-grid">{media.map((item) => {
            const selectedIndex = selectedMedia.indexOf(item.sha256);
            return <button key={item.sha256} type="button" className={`psc-media-tile${selectedIndex >= 0 ? " is-selected" : ""}`} aria-pressed={selectedIndex >= 0} disabled={!canWrite || uploadBusy} onClick={() => toggleMedia(item.sha256)}><img loading="lazy" src={`${apiPath(productKey, "gallery")}/${encodeURIComponent(item.sha256)}`} alt={item.basename} /><span>{selectedIndex < 0 ? item.basename : `${selectedIndex === 0 ? "首图" : `详情图 ${selectedIndex + 1}`} · ${item.basename}`}</span></button>;
          })}</div> : <p className="psc-empty">素材库暂无图片，请先上传商品图片。</p>}
          <p className="psc-count">已选 {selectedMedia.length} 张。图片加入图库后仍须单独确认创建结构。</p>
        </section>
        <div className="psc-form-grid">
          {applicableDimensions.map((dimension) => <label className="psc-field" key={dimension.key}><span>{dimension.key === "color" ? "颜色" : dimension.key === "size" ? "尺码" : dimension.key}{dimension.required ? " *" : ""}</span><input aria-label={`${dimension.key === "color" ? "颜色" : dimension.key === "size" ? "尺码" : dimension.key}${dimension.required ? " *" : ""}`} list={`psc-options-${dimension.key}`} value={dimensionValues[dimension.key] ?? ""} disabled={!canWrite} onChange={(event) => setDimensionValues((current) => ({ ...current, [dimension.key]: event.target.value }))} /><datalist id={`psc-options-${dimension.key}`}>{dimension.options.map((value) => <option key={value} value={value} />)}</datalist><small>{dimension.required ? "该维度为商品类型要求的必填项。" : "参考现有值；输入新值会创建新的身份维度。"}</small></label>)}
          {applicableFields.map((field) => <label className="psc-field" key={field.key}><span>{field.label}{field.required ? " *" : ""}</span>{fieldControl(field)}<small>{field.hint || `范围：${field.scope}；类型：${field.type}`}</small></label>)}
        </div>
        <div className="psc-action-row"><button type="button" disabled={!canWrite || !selectedMedia.length || suggestionBusy} onClick={() => void requestSuggestion()}>{suggestionBusy ? "正在生成建议…" : "根据图片推荐名称"}</button><span aria-live="polite">{suggestionNote || "建议只预览，不会自动覆盖输入或创建结构。"}</span></div>
        {suggestion && <aside className="psc-suggestion"><strong>名称建议预览</strong><p>{kind === "style" ? `款式：${suggestion.name_es}` : `变体：${suggestion.name_es}`}</p>{kind === "style" && suggestion.variant_name_es && <p>首个变体：{suggestion.variant_name_es}</p>}{suggestion.explanation_zh && <p>{suggestion.explanation_zh}</p>}{suggestion.conflict != null && <p className="psc-conflict">建议接口返回冲突信息，请人工核对后再决定是否采纳。</p>}<div><button type="button" disabled={!canWrite} onClick={() => applySuggestion("name")}>采纳{kind === "style" ? "款式" : "变体"}名称</button>{kind === "style" && suggestion.variant_name_es && <button type="button" disabled={!canWrite} onClick={() => applySuggestion("variant")}>采纳首个变体名称</button>}</div></aside>}
        {error && <p className="psc-inline-error" role="alert">{error}</p>}
        <footer className="psc-footer"><button type="button" disabled={busy || uploadBusy} onClick={closeEditor}>取消</button><button type="button" className="psc-primary" disabled={!canWrite || uploadBusy} onClick={preview}>预览本次新增内容</button></footer>
      </> : <>
        <h3 className="psc-review-title">确认新增内容</h3><p className="psc-warning">确认后将新增结构并分配新 SKU，初始库存为 0。已有 SKU、库存、媒体引用和渠道记录不会被替换。</p>
        <dl className="psc-review-list"><div><dt>新增类型</dt><dd>{kind === "style" ? "款式和首个变体" : "已有款式下的变体"}</dd></div>{kind === "variant" && <div><dt>所属款式</dt><dd>{selectedStyle?.name}</dd></div>}<div><dt>{kind === "style" ? "款式名称" : "变体名称"}</dt><dd>{name.trim()}</dd></div>{kind === "style" && <div><dt>首个变体</dt><dd>{initialVariantName.trim()}</dd></div>}{applicableDimensions.map((item) => <div key={item.key}><dt>{item.key === "color" ? "颜色" : item.key === "size" ? "尺码" : item.key}</dt><dd>{dimensionValues[item.key]?.trim() || "未填写"}</dd></div>)}{applicableFields.map((item) => <div key={item.key}><dt>{item.label}</dt><dd>{formatFieldValue(fieldValues[item.key])}</dd></div>)}<div><dt>已选图片</dt><dd>{selectedMedia.map((id) => media.find((item) => item.sha256 === id)?.basename ?? id).join("、")}</dd></div><div><dt>Revision</dt><dd><code>{options?.revision_id}</code></dd></div></dl>
        {error && <p className="psc-inline-error" role="alert">{error}</p>}
        <footer className="psc-footer"><button type="button" disabled={busy} onClick={() => { setError(""); setStage("edit"); }}>返回修改</button><button type="button" className="psc-primary" disabled={!canWrite || busy || uploadBusy} onClick={confirmCreate}>{busy ? "正在新增…" : "确认新增并分配 SKU"}</button></footer>
      </>}
    </div>}
    {options && options.styles.length > 0 && <details className="psc-existing"><summary>查看已有款式</summary><ul>{options.styles.map((style) => <li key={style.style_id}><span>{style.name}{style.status === "archived" ? "（已归档）" : ""}</span><small>{style.variants.length} 个变体 · {style.variants.map((variant) => variant.name || variant.variant_key).join("、") || "暂无变体"}</small></li>)}</ul></details>}
  </section>;
}

function describeApiFailure(payload: unknown): string {
  const schema = z.object({ error: z.object({ code: z.string().optional(), details: z.record(z.string(), z.unknown()).optional() }).passthrough() }).passthrough();
  const parsed = schema.safeParse(payload);
  const reason = parsed.success ? parsed.data.error.details?.reason : undefined;
  if (reason === "media_invalid" || reason === "unsupported_image") return "图片格式或尺寸未通过校验。";
  if (reason === "maintenance_read_only") return "系统暂为只读。";
  return "服务拒绝了该文件。";
}
function friendlyMutationError(error: unknown): string {
  if (error instanceof ApiError) {
    const messages: Record<string, string> = {
      duplicate_style_name: "该商品已有同名款式，请修改名称。",
      duplicate_variant_name: "所属款式已有同名变体，请修改名称。",
      duplicate_identity: "该款式已有相同颜色和尺码的变体，请使用已有变体。",
      multiple_styles_not_allowed: "此商品类型不支持新增款式，请在已有款式中新增变体。",
      media_reference_missing: "图片已不属于当前商品图库，请重新读取图库并选择图片。",
      maintenance_read_only: "系统暂为只读，管理员开启写入前不能保存。",
    };
    return messages[error.reason ?? ""] ?? error.message;
  }
  return errorMessage(error);
}
function formatFieldValue(value: FieldValue | undefined): string {
  if (value === undefined || value === "" || Array.isArray(value) && value.length === 0) return "未填写";
  if (typeof value === "boolean") return value ? "是" : "否";
  if (Array.isArray(value)) return value.join("、");
  if (typeof value === "object") return [value.minimum && `${value.minimum}–${value.maximum ?? ""}`, value.amount, value.unit].filter(Boolean).join(" ");
  return value;
}
