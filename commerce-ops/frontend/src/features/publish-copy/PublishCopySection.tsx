import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import { skuOptionsOf, type ProductWorkspace, type SkuOption } from "../publish-draft/publishTarget";
import "./publishCopy.css";

const suggestionSchema = z.object({
  title: z.string().min(1), description: z.string(), source_revision_id: z.string().min(1),
  packaging_id: z.string().nullable(), packaging_version: z.number().int().nullable(),
  warnings: z.array(z.string()).optional(), baseTitle: z.string().optional(), baseDescription: z.string().optional(),
}).passthrough();
const suggestionEnvelopeSchema = z.object({ data: suggestionSchema }).passthrough();
const measurementValueSchema = z.object({
  label_es: z.string().min(1), minimum: z.string(), maximum: z.string(), unit: z.enum(["cm", "mm", "in"]),
}).passthrough();
const measurementRecordSchema = z.object({
  record_key: z.string(), sku_refs: z.array(z.string()), size_label: z.string(),
  measurement_type: z.enum(["body", "garment", "flat"]), values: z.array(measurementValueSchema),
}).passthrough();
const measurementEnvelopeSchema = z.object({ data: z.object({
  revision_id: z.string(), records: z.array(measurementRecordSchema),
  sku_options: z.array(z.object({ internal_sku: z.string(), style_name: z.string(), variant_key: z.string(),
    dimensions: z.string(), active: z.boolean() }).passthrough()).default([]),
}).passthrough() }).passthrough();
const workspaceEnvelopeSchema = z.object({ data: z.object({
  product_key: z.string().min(1), revision_id: z.string().min(1),
  styles: z.array(z.object({ status: z.string().nullable().optional(), name: z.string().nullable().optional(),
    style_key: z.string().nullable().optional(), variants: z.array(z.object({ status: z.string().nullable().optional(),
      variant_id: z.string().nullable().optional(), variant_key: z.string().nullable().optional(),
      internal_sku: z.string().nullable().optional(), dimensions: z.record(z.string(), z.unknown()).optional(),
    }).passthrough()).default([]),
  }).passthrough()).default([]),
}).passthrough() }).passthrough();
const attributeSchema = z.object({
  attribute_id: z.string().min(1), name: z.string().optional(), value_type: z.string().nullable().optional(),
  type: z.string().nullable().optional(), read_only: z.boolean().optional(), domain: z.array(z.string()).nullable().optional(),
}).passthrough();
const attributeEnvelopeSchema = z.object({ data: z.object({
  category_id: z.string(), attributes: z.array(attributeSchema),
}).passthrough() }).passthrough();

type Suggestion = z.infer<typeof suggestionSchema>;
type MeasurementRecord = z.infer<typeof measurementRecordSchema>;
type DescriptionAttribute = z.infer<typeof attributeSchema>;
type LoadState<T> = { key: string; status: "loading" | "ready" | "error" | "revision"; data: T | null; error: string };
type SnapshotMember = { internal_sku?: unknown; variant_key?: unknown; sale_identity?: unknown };
type MeasurementData = { revisionId: string; records: MeasurementRecord[]; skuOptions: SkuOption[] };
const EMPTY_DESCRIPTION_ATTRIBUTES: DescriptionAttribute[] = [];
type Context = {
  channel_account_key: string; product_key: string; source_revision_id: string; category_id: string;
  packaging_id: string | null; packaging_version: number | null; variant_keys: string[];
};

export interface PublishCopySectionProps {
  snapshot: PublishDraftSnapshot;
  onChange: (next: PublishDraftSnapshot) => void;
  channel: string;
  disabled?: boolean;
  onBusyChange?: (busy: boolean) => void;
}

const text = (value: unknown): string => typeof value === "string" ? value : "";
const object = (value: unknown): Record<string, unknown> =>
  value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
const opaque = (value: unknown): value is string => typeof value === "string"
  && value.length > 0 && value === value.trim()
  && Array.from(value).every((character) => character.charCodeAt(0) >= 32 && character.charCodeAt(0) !== 127);
const descriptionAttributeType = (attr: DescriptionAttribute): string =>
  text(attr.value_type ?? attr.type).trim().toLocaleLowerCase();
const descriptionAttributeName = (attr: DescriptionAttribute): string =>
  text(attr.name).normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLocaleLowerCase().trim();

function parisDescriptionCandidates(attributes: DescriptionAttribute[]): DescriptionAttribute[] {
  return attributes.filter((attr) => ["text", "string", "textarea", "richtext", "rich_text"].includes(descriptionAttributeType(attr))
    && attr.read_only !== true && attr.domain == null);
}

function preferredDescriptionAttribute(candidates: DescriptionAttribute[]): string {
  const named = candidates.filter((attr) => /^descripcion(?: (?:larga(?: emocional)?|emocional|corta))?$/.test(descriptionAttributeName(attr)));
  const long = named.filter((attr) => /^descripcion larga(?: emocional)?$/.test(descriptionAttributeName(attr)));
  const short = named.filter((attr) => /^descripcion corta$/.test(descriptionAttributeName(attr)));
  if (long.length === 1) return long[0]?.attribute_id ?? "";
  if (short.length === 1) return short[0]?.attribute_id ?? "";
  return named.length === 1 ? named[0]?.attribute_id ?? "" : "";
}

function targetContext(snapshot: PublishDraftSnapshot): Context | null {
  const account = text(snapshot.accountKey);
  const product = text(snapshot.productKey);
  const revision = text(snapshot.revisionId);
  const category = text(object(snapshot.category).category_id);
  if (![account, product, revision, category].every(opaque)) return null;
  const packageId = text(snapshot.packagingId) || null;
  const rawPackageVersion = snapshot.packagingVersion;
  const packageVersion = Number.isInteger(rawPackageVersion) ? Number(rawPackageVersion) : null;
  if ((packageId === null) !== (packageVersion === null)) return null;
  const members = Array.isArray(snapshot.selected) ? snapshot.selected as SnapshotMember[] : [];
  const fixedIdentity = packageId && packageVersion !== null ? `${packageId}-v${packageVersion}` : "";
  const fixedBundle = Boolean(fixedIdentity && members.some((member) => member.internal_sku === null
    && member.sale_identity === fixedIdentity));
  const variantKeys = fixedBundle ? [] : [...new Set(members.map((member) => member.variant_key).filter(opaque))];
  return { channel_account_key: account, product_key: product, source_revision_id: revision, category_id: category,
    packaging_id: packageId, packaging_version: packageVersion, variant_keys: variantKeys };
}

function contextKey(context: Context | null): string {
  return context ? JSON.stringify([context.channel_account_key, context.product_key, context.source_revision_id,
    context.category_id, context.packaging_id, context.packaging_version, [...context.variant_keys].sort()]) : "";
}

const ONE_SIZE_ALIASES = new Set(["one_size", "onesize", "one size", "unica", "única", "talla unica", "talla única"]);

function canonicalSizeLabel(value: string): string {
  const display = value.trim().replace(/^Talla\s+/iu, "").normalize("NFKC").replace(/\s+/gu, " ");
  const key = display.toLocaleLowerCase("es");
  return ONE_SIZE_ALIASES.has(key) || /^one[-_ ]?size$/u.test(key) ? "única" : display;
}

function isOneSize(value: unknown): boolean {
  if (typeof value !== "string") return false;
  const key = value.trim().normalize("NFKC").replace(/\s+/gu, " ").toLocaleLowerCase("es");
  return ONE_SIZE_ALIASES.has(key) || /^one[-_ ]?size$/u.test(key);
}

function guideFor(records: MeasurementRecord[], skuOptions: SkuOption[], sourceRevision: string, revision: string, snapshot: PublishDraftSnapshot): string {
  if (sourceRevision !== revision) return "";
  if (!revision || !Array.isArray(snapshot.selected) || !Array.isArray(skuOptions)) return "";
  const selected = new Set((snapshot.selected as SnapshotMember[]).map((member) => member.internal_sku).filter(opaque));
  const activeOptions = new Map(skuOptions.map((option) => [option.internal_sku, option]));
  const facts = new Map<string, { size: string; kind: string; row: string; variants: Set<string> }>();
  const typeNames: Record<MeasurementRecord["measurement_type"], string> = {
    body: "Medidas corporales", garment: "Medidas de la prenda", flat: "Medidas en plano",
  };
  for (const record of records) {
    if (!record.size_label.trim()) continue;
    const matched = record.sku_refs.filter((sku) => selected.has(sku) && activeOptions.has(sku));
    if (!matched.length) continue;
    const valueRows = record.values.filter((value) => value.label_es.trim()).map((value) =>
      `${value.label_es.trim()}: ${value.minimum === value.maximum ? value.minimum : `${value.minimum}–${value.maximum}`} ${value.unit}`);
    const row = valueRows.join("; ");
    const sizeByOption = new Map<string, SkuOption[]>();
    for (const sku of matched) {
      const option = activeOptions.get(sku);
      if (!option) continue;
      const localOneSize = Object.entries(option.dimensions).some(([name, value]) =>
        /^(size|talla)$/iu.test(name) && isOneSize(value));
      const size = localOneSize ? "única" : canonicalSizeLabel(record.size_label);
      const group = sizeByOption.get(size) ?? [];
      group.push(option);
      sizeByOption.set(size, group);
    }
    for (const [size, options] of sizeByOption) {
      const key = `${size}\u0000${record.measurement_type}\u0000${row}`;
      const variants = new Set(facts.get(key)?.variants ?? []);
      for (const option of options) {
        const dimensions = Object.entries(option.dimensions).filter(([name, value]) =>
          !/^(size|talla)$/iu.test(name) && value != null && String(value).trim()).map(([, value]) => String(value).trim());
        const styleName = text(option.style_name).trim();
        const variant = [styleName, ...dimensions].filter(Boolean).join(" / ");
        if (variant) variants.add(variant);
      }
      facts.set(key, { size, kind: typeNames[record.measurement_type], row, variants });
    }
  }
  if (!facts.size) return "";
  const rowsPerSizeType = new Map<string, number>();
  for (const fact of facts.values()) {
    const key = `${fact.size}\u0000${fact.kind}`;
    rowsPerSizeType.set(key, (rowsPerSizeType.get(key) ?? 0) + 1);
  }
  const rows = [...facts.values()].map((fact) => {
    const multiple = (rowsPerSizeType.get(`${fact.size}\u0000${fact.kind}`) ?? 0) > 1;
    const variant = multiple ? ` (${fact.variants.size ? [...fact.variants].sort().join(", ") : "Variante por confirmar"})` : "";
    return `Talla ${fact.size}${variant}${fact.row ? ` — ${fact.kind}: ${fact.row}` : ""}`;
  })
    .sort((left, right) => left.localeCompare(right, "es"));
  return `---\nGuía de tallas\n${rows.join("\n")}`;
}

function descriptionBase(description: string, guide: string): string {
  const value = description.trimEnd();
  if (!guide) return value;
  if (value === guide) return "";
  return value.endsWith(`\n\n${guide}`) ? value.slice(0, -(guide.length + 2)).trimEnd() : value;
}

function appendGuide(description: string, guide: string): string {
  const base = descriptionBase(description, guide);
  return guide ? `${base}${base ? "\n\n" : ""}${guide}` : base;
}

function suggestionFromSnapshot(value: unknown, context: string): Suggestion | null {
  const parsed = suggestionSchema.safeParse(value);
  if (!parsed.success || parsed.data.context !== context) return null;
  return parsed.data;
}

function measurementsPath(product: string): string {
  return `/api/v1/products/${encodeURIComponent(product)}/size-measurements`;
}
function attributesPath(account: string, category: string): string {
  return `/api/v1/channel/categories/${encodeURIComponent(category)}/attributes?channel_account_key=${encodeURIComponent(account)}`;
}

export function PublishCopySection({ snapshot, onChange, channel, disabled = false, onBusyChange }: PublishCopySectionProps) {
  const snapshotRef = useRef(snapshot);
  const disabledRef = useRef(disabled);
  const changeRef = useRef(onChange);
  const busyCallbackRef = useRef(onBusyChange);
  const requestSeq = useRef(0);
  const measurementSeq = useRef(0);
  const attributeSeq = useRef(0);
  const editSeq = useRef(0);
  const lastGuideRef = useRef("");
  const [busy, setBusy] = useState(false);
  const [suggestion, setSuggestion] = useState<Suggestion | null>(null);
  const [copyState, setCopyState] = useState("");
  const [copyError, setCopyError] = useState("");
  const [measurementLoad, setMeasurementLoad] = useState<LoadState<MeasurementData> | null>(null);
  const [attributeLoad, setAttributeLoad] = useState<LoadState<DescriptionAttribute[]> | null>(null);
  const context = targetContext(snapshot);
  const targetKey = contextKey(context);
  const paris = channel === "paris";
  const categoryId = text(object(snapshot.category).category_id);
  const measurementKey = JSON.stringify([paris ? channel : "", text(snapshot.accountKey), text(snapshot.productKey), text(snapshot.revisionId)]);
  const currentMeasurementLoad = measurementLoad?.key === measurementKey ? measurementLoad : null;
  const measurementStatus = !paris || !opaque(text(snapshot.productKey)) || !opaque(text(snapshot.revisionId))
    ? "idle" : currentMeasurementLoad?.status ?? "loading";
  const measurementError = currentMeasurementLoad?.error ?? "";
  const measurements = measurementStatus === "ready" ? currentMeasurementLoad?.data ?? null : null;
  const attributeKey = JSON.stringify([paris ? channel : "", text(snapshot.accountKey), text(object(snapshot.category).category_id)]);
  const currentAttributeLoad = attributeLoad?.key === attributeKey ? attributeLoad : null;
  const attributeStatus = !paris || !opaque(text(snapshot.accountKey)) || !opaque(text(object(snapshot.category).category_id))
    ? "idle" : currentAttributeLoad?.status ?? "loading";
  const attributeError = currentAttributeLoad?.error ?? "";
  const descriptionAttributes = attributeStatus === "ready" ? currentAttributeLoad?.data ?? EMPTY_DESCRIPTION_ATTRIBUTES : EMPTY_DESCRIPTION_ATTRIBUTES;
  const guide = useMemo(() => paris && measurements
    ? guideFor(measurements.records, measurements.skuOptions, measurements.revisionId, text(snapshot.revisionId), snapshot) : "",
  [measurements, paris, snapshot]);
  const descriptionCandidates = useMemo(() => parisDescriptionCandidates(descriptionAttributes), [descriptionAttributes]);
  const selectedDescriptionAttr = text(snapshot.parisDescriptionAttributeId);
  const title = text(snapshot.title);
  const description = text(snapshot.description);
  const titleLimit = paris ? 200 : 60;
  useLayoutEffect(() => {
    snapshotRef.current = snapshot;
    disabledRef.current = disabled;
    changeRef.current = onChange;
    busyCallbackRef.current = onBusyChange;
  }, [disabled, onBusyChange, onChange, snapshot]);

  const updateSnapshot = useCallback((patch: Partial<PublishDraftSnapshot>) => {
    if (disabledRef.current) return false;
    const next = { ...snapshotRef.current, ...patch } as PublishDraftSnapshot;
    snapshotRef.current = next;
    changeRef.current(next);
    return true;
  }, []);

  const publishBusy = useCallback((next: boolean) => {
    setBusy(next);
    busyCallbackRef.current?.(next);
  }, []);

  const fetchMeasurements = useCallback((account: string, product: string, revision: string, request: number, signal?: AbortSignal) => {
    const key = JSON.stringify(["paris", account, product, revision]);
    void Promise.all([
      apiRequest<z.infer<typeof measurementEnvelopeSchema>>(measurementsPath(product), { signal, schema: measurementEnvelopeSchema }),
      apiRequest<z.infer<typeof workspaceEnvelopeSchema>>(`/api/v1/products/${encodeURIComponent(product)}/media-workspace`, {
        signal, schema: workspaceEnvelopeSchema,
      }),
    ]).then(([result, workspaceResult]) => {
      if (signal?.aborted || measurementSeq.current !== request
          || snapshotRef.current.accountKey !== account || snapshotRef.current.productKey !== product
          || snapshotRef.current.revisionId !== revision) return;
      if (result.data.revision_id !== revision || workspaceResult.data.revision_id !== revision) {
        const observedRevision = result.data.revision_id !== revision ? result.data.revision_id : workspaceResult.data.revision_id;
        setMeasurementLoad({ key, status: "revision", data: null,
          error: `商品尺码或 SKU 事实来自 Revision ${observedRevision}，当前为 ${revision}；未追加旧数据。请刷新商品资料后核对。` });
        return;
      }
      if (workspaceResult.data.product_key !== product) throw new Error("SKU 工作区返回的商品身份与当前目标不一致。");
      const workspace = workspaceResult.data as ProductWorkspace;
      const workspaceOptions = skuOptionsOf(workspace);
      const measurementActive = new Set(result.data.sku_options.filter((option) => option.active).map((option) => option.internal_sku));
      const skuOptions = workspaceOptions.filter((option) => measurementActive.has(option.internal_sku));
      setMeasurementLoad({ key, status: "ready", data: { revisionId: result.data.revision_id,
        records: result.data.records, skuOptions }, error: "" });
    }).catch((error: unknown) => {
      if (signal?.aborted || measurementSeq.current !== request || snapshotRef.current.accountKey !== account
          || snapshotRef.current.productKey !== product || snapshotRef.current.revisionId !== revision) return;
      setMeasurementLoad({ key, status: "error", data: null,
        error: error instanceof Error ? error.message : "商品尺码测量读取失败；描述保持原样，可重试。" });
    });
  }, []);

  const fetchDescriptionAttributes = useCallback((account: string, category: string, request: number, signal?: AbortSignal) => {
    const key = JSON.stringify(["paris", account, category]);
    void apiRequest<z.infer<typeof attributeEnvelopeSchema>>(attributesPath(account, category), {
      signal, schema: attributeEnvelopeSchema,
    }).then((result) => {
      if (signal?.aborted || attributeSeq.current !== request
          || object(snapshotRef.current.category).category_id !== category || snapshotRef.current.accountKey !== account) return;
      if (result.data.category_id !== category) throw new Error("官方描述字段与当前类目不匹配；请重试。");
      setAttributeLoad({ key, status: "ready", data: result.data.attributes, error: "" });
      const candidates = parisDescriptionCandidates(result.data.attributes);
      const currentId = text(snapshotRef.current.parisDescriptionAttributeId);
      if (!currentId) {
        updateSnapshot({ parisDescriptionAttributeId: preferredDescriptionAttribute(candidates) } as Partial<PublishDraftSnapshot>);
      }
    }).catch((error: unknown) => {
      if (signal?.aborted || attributeSeq.current !== request) return;
      setAttributeLoad({ key, status: "error", data: null,
        error: error instanceof Error ? error.message : "Paris 官方描述字段读取失败。" });
    });
  }, [updateSnapshot]);

  useEffect(() => {
    const request = ++measurementSeq.current;
    if (!paris || !opaque(text(snapshot.accountKey)) || !opaque(text(snapshot.productKey)) || !opaque(text(snapshot.revisionId))) return () => { measurementSeq.current += 1; };
    const controller = new AbortController();
    const account = text(snapshot.accountKey);
    const sourceRevision = text(snapshot.revisionId);
    const product = text(snapshot.productKey);
    fetchMeasurements(account, product, sourceRevision, request, controller.signal);
    return () => { controller.abort(); measurementSeq.current += 1; };
  }, [fetchMeasurements, paris, snapshot.accountKey, snapshot.productKey, snapshot.revisionId]);

  const retryMeasurements = useCallback(() => {
    const request = ++measurementSeq.current;
    const account = text(snapshotRef.current.accountKey);
    const product = text(snapshotRef.current.productKey);
    const revision = text(snapshotRef.current.revisionId);
    if (!paris || !opaque(account) || !opaque(product) || !opaque(revision)) return;
    setMeasurementLoad({ key: JSON.stringify(["paris", account, product, revision]), status: "loading", data: null, error: "" });
    fetchMeasurements(account, product, revision, request);
  }, [fetchMeasurements, paris]);

  useEffect(() => {
    const category = categoryId;
    const account = text(snapshot.accountKey);
    if (!paris || !opaque(category) || !opaque(account)) return () => { attributeSeq.current += 1; };
    const request = ++attributeSeq.current;
    const controller = new AbortController();
    fetchDescriptionAttributes(account, category, request, controller.signal);
    return () => { controller.abort(); attributeSeq.current += 1; };
  }, [categoryId, fetchDescriptionAttributes, paris, snapshot.accountKey]);

  useEffect(() => {
    if (!paris || attributeStatus !== "ready" || disabled) return;
    const candidates = parisDescriptionCandidates(descriptionAttributes);
    const selectedId = text(snapshotRef.current.parisDescriptionAttributeId);
    if (!selectedId) {
      updateSnapshot({ parisDescriptionAttributeId: preferredDescriptionAttribute(candidates) } as Partial<PublishDraftSnapshot>);
    }
  }, [attributeStatus, descriptionAttributes, disabled, paris, updateSnapshot]);

  useEffect(() => {
    if (!paris || measurementStatus !== "ready" || disabled
        || measurements?.revisionId !== text(snapshot.revisionId)) return;
    const previous = lastGuideRef.current;
    const base = descriptionBase(text(snapshotRef.current.description), previous || guide);
    const nextDescription = appendGuide(base, guide);
    lastGuideRef.current = guide;
    if (nextDescription !== snapshotRef.current.description) updateSnapshot({ description: nextDescription });
  }, [disabled, guide, measurementStatus, measurements?.revisionId, paris, snapshot.description, snapshot.revisionId, updateSnapshot]);

  const visibleSuggestion = suggestion?.context === targetKey
    ? suggestion : suggestionFromSnapshot(snapshot.listingCopySuggestion, targetKey);
  const savedSuggestionContext = text(object(snapshot.listingCopySuggestion).context);
  const suggestionStale = Boolean((savedSuggestionContext && savedSuggestionContext !== targetKey)
    || (suggestion?.context && suggestion.context !== targetKey));

  const requestSuggestion = async () => {
    if (disabledRef.current || busy || !context) return;
    const request = ++requestSeq.current;
    const requestedContext = contextKey(context);
    const requestedTitle = text(snapshotRef.current.title);
    const requestedDescription = text(snapshotRef.current.description);
    const requestedEdit = editSeq.current;
    setCopyError("");
    setCopyState("正在根据商品事实、类目和所选 SKU 生成建议…");
    setSuggestion(null);
    updateSnapshot({ listingCopySuggestion: null } as Partial<PublishDraftSnapshot>);
    publishBusy(true);
    try {
      const result = await apiRequest<z.infer<typeof suggestionEnvelopeSchema>>("/api/v1/channel/ai/listing-copy", {
        method: "POST", idempotencyKey: crypto.randomUUID(),
        body: context, schema: suggestionEnvelopeSchema,
      });
      if (request !== requestSeq.current) return;
      const currentContext = contextKey(targetContext(snapshotRef.current));
      if (currentContext !== requestedContext || editSeq.current !== requestedEdit
          || text(snapshotRef.current.title) !== requestedTitle
          || text(snapshotRef.current.description) !== requestedDescription) {
        setCopyState("商品、包装、类目、SKU 或文案已变化；迟到建议已丢弃，现有内容保留。可重新生成。");
        return;
      }
      const value = result.data;
      if (value.source_revision_id !== context.source_revision_id
          || (value.packaging_id ?? null) !== context.packaging_id
          || (value.packaging_version ?? null) !== context.packaging_version) {
        throw new Error("AI 文案响应与当前商品或包装不匹配；现有内容已保留。");
      }
      const next: Suggestion = {
        title: value.title, description: value.description, source_revision_id: value.source_revision_id,
        packaging_id: value.packaging_id, packaging_version: value.packaging_version,
        warnings: value.warnings?.slice(0, 8).map((warning) => warning.slice(0, 500)),
        context: requestedContext, editVersion: requestedEdit, baseTitle: requestedTitle, baseDescription: requestedDescription,
      };
      setSuggestion(next);
      updateSnapshot({ listingCopySuggestion: next } as Partial<PublishDraftSnapshot>);
      setCopyState("AI 建议已生成；请核对后明确采纳，不会自动替换现有文案。");
    } catch (error) {
      if (request !== requestSeq.current) return;
      setCopyError(error instanceof Error ? error.message : "文案建议失败；当前文案已保留，可重试。");
      setCopyState("");
    } finally {
      if (request === requestSeq.current) publishBusy(false);
    }
  };

  const acceptSuggestion = () => {
    if (!visibleSuggestion || disabledRef.current) return;
    const current = snapshotRef.current;
    const currentKey = contextKey(targetContext(current));
    if (currentKey !== visibleSuggestion.context
        || text(current.title) !== (visibleSuggestion.baseTitle ?? title)
        || text(current.description) !== (visibleSuggestion.baseDescription ?? description)) {
      setSuggestion(null);
      setCopyState("商品、包装、类目、SKU 或文案已变化；旧建议未应用，当前内容保留。请重新生成。");
      updateSnapshot({ listingCopySuggestion: null } as Partial<PublishDraftSnapshot>);
      return;
    }
    const nextDescription = paris && measurementStatus === "ready"
      ? appendGuide(visibleSuggestion.description, guide) : visibleSuggestion.description;
    editSeq.current += 1;
    updateSnapshot({ title: visibleSuggestion.title, description: nextDescription,
      listingCopySuggestion: null } as Partial<PublishDraftSnapshot>);
    setSuggestion(null);
    setCopyState("AI 文案已采纳为草稿；请继续核对后保存。");
  };

  const updateText = (field: "title" | "description", value: string) => {
    editSeq.current += 1;
    requestSeq.current += 1;
    setSuggestion(null);
    setCopyError("");
    setCopyState(busy ? "文案已人工修改；旧建议将不会覆盖当前输入。" : "");
    publishBusy(false);
    updateSnapshot({ [field]: value, listingCopySuggestion: null } as Partial<PublishDraftSnapshot>);
  };

  const retryAttributes = () => {
    const request = ++attributeSeq.current;
    const account = text(snapshotRef.current.accountKey);
    const category = text(object(snapshotRef.current.category).category_id);
    if (!paris || !opaque(account) || !opaque(category)) return;
    setAttributeLoad({ key: JSON.stringify(["paris", account, category]), status: "loading", data: null, error: "" });
    fetchDescriptionAttributes(account, category, request);
  };

  return <section className="publish-copy" aria-labelledby="publish-copy-heading">
    <div className="publish-copy-heading"><div><p className="plan-eyebrow">发布内容</p><h3 id="publish-copy-heading">标题与描述</h3></div>
      <span className="publish-copy-channel">{paris ? "Paris" : "Mercado Libre"}</span></div>
    <label className="draft-field"><span>标题（es-CL）</span><input value={title} maxLength={500} disabled={disabled}
      aria-describedby="publish-copy-title-count" onChange={(event) => updateText("title", event.target.value)} /></label>
    <p id="publish-copy-title-count" className={title.length > titleLimit ? "publish-copy-limit" : "publish-copy-muted"}>
      {title.length} 字符{title.length > titleLimit ? `；当前频道常用上限 ${titleLimit}，请核对` : ` / ${titleLimit} 字符参考`}
    </p>
    <label className="draft-field"><span>描述（es-CL）</span><textarea value={description} maxLength={20000} rows={8} disabled={disabled}
      aria-describedby="publish-copy-description-count" onChange={(event) => updateText("description", event.target.value)} /></label>
    <p id="publish-copy-description-count" className="publish-copy-muted">{description.length} / 20,000 字符</p>

    {paris && <section className="publish-copy-subsection" aria-labelledby="publish-copy-paris-heading">
      <div><h4 id="publish-copy-paris-heading">Paris 描述字段</h4>
        <p className="publish-copy-muted">按当前官方类目读取可写文本属性；无法唯一匹配时请人工选择。</p></div>
      {attributeStatus === "loading" && <p role="status">正在读取 Paris 官方描述字段…</p>}
      {attributeStatus === "error" && <div className="publish-copy-alert" role="alert"><span>{attributeError}</span>
        <button type="button" disabled={disabled} onClick={retryAttributes}>重新读取</button></div>}
      {attributeStatus === "ready" && <>
        <label className="draft-field"><span>官方文本属性</span><select value={selectedDescriptionAttr} disabled={disabled || !descriptionCandidates.length}
          onChange={(event) => updateSnapshot({ parisDescriptionAttributeId: event.target.value } as Partial<PublishDraftSnapshot>)}>
          <option value="">选择官方文本属性…</option>
          {descriptionCandidates.map((attr) => <option key={attr.attribute_id} value={attr.attribute_id}>{text(attr.name) || attr.attribute_id}</option>)}
          {selectedDescriptionAttr && !descriptionCandidates.some((attr) => attr.attribute_id === selectedDescriptionAttr)
            && <option value={selectedDescriptionAttr}>已保存的字段当前不可用 · 请重新选择</option>}
        </select></label>
        <p className={descriptionCandidates.some((attr) => attr.attribute_id === selectedDescriptionAttr) ? "publish-copy-muted" : "publish-copy-alert"} role="status">
          {!descriptionCandidates.length ? "官方 schema 未提供可写的自由文本属性；描述暂不能映射到 Paris 字段。"
            : descriptionCandidates.some((attr) => attr.attribute_id === selectedDescriptionAttr)
              ? `描述将映射到官方字段“${text(descriptionCandidates.find((attr) => attr.attribute_id === selectedDescriptionAttr)?.name) || selectedDescriptionAttr}”。`
              : "请确认一个可写的官方文本属性。"}
        </p>
      </>}
    </section>}

    {paris && <section className="publish-copy-subsection" aria-labelledby="publish-copy-measurement-heading">
      <div><h4 id="publish-copy-measurement-heading">已确认的尺码与测量</h4>
        <p className="publish-copy-muted">仅显示与当前 Revision、已选 SKU 和真实尺码名称相符的商品事实；不推算缺失尺寸。</p></div>
      {measurementStatus === "loading" && <p role="status">正在读取商品尺码测量…</p>}
      {(measurementStatus === "error" || measurementStatus === "revision") && <div className="publish-copy-alert" role="alert"><span>{measurementError}</span>
        {measurementStatus === "error" && <button type="button" disabled={disabled} onClick={retryMeasurements}>重新读取</button>}</div>}
      {measurementStatus === "ready" && <>
        {guide ? <pre className="publish-copy-guide">{guide}</pre> : <p className="publish-copy-muted">当前没有与已选 SKU 匹配的有效测量记录，描述不追加尺码尾段。</p>}
        <p className="publish-copy-muted">尾段会随描述保存；重复打开不会重复追加。</p>
      </>}
    </section>}

    <section className="publish-copy-ai" aria-label="AI 文案辅助" aria-busy={busy}>
      <div><h4>AI 文案建议</h4><p className="publish-copy-muted">仅使用当前商品 Revision、类目、包装与已选 SKU。结果先预览，不会自动替换输入。</p></div>
      <button type="button" className="button-primary" disabled={disabled || busy || !context} onClick={() => void requestSuggestion()}>
        {busy ? "正在生成…" : copyError ? "重试文案建议" : "生成文案建议"}
      </button>
      {busy && <p role="status" aria-live="polite">正在根据当前商品上下文生成建议；标题和描述仍可编辑，人工修改会使迟到结果失效。</p>}
      {copyError && <p className="publish-copy-alert" role="alert">{copyError}</p>}
      {(copyState || suggestionStale) && !busy && <p className="publish-copy-muted" role="status" aria-live="polite">
        {suggestionStale ? "商品、包装、类目或 SKU 已变化；旧建议未应用，当前文案保留。请重新生成。" : copyState}
      </p>}
      {visibleSuggestion && <div className="publish-copy-preview">
        <p className="publish-copy-preview-label">建议标题</p><p className="publish-copy-preview-text">{visibleSuggestion.title}</p>
        <p className="publish-copy-preview-label">建议描述</p><pre className="publish-copy-preview-text">{visibleSuggestion.description}</pre>
        {visibleSuggestion.warnings?.length ? <div><strong>需要人工核对</strong><ul>{visibleSuggestion.warnings.map((warning, index) => <li key={`${index}-${warning}`}>{warning}</li>)}</ul></div> : null}
        <div className="draft-action-row"><button type="button" className="button-primary" disabled={disabled} onClick={acceptSuggestion}>采纳 AI 草稿</button>
          <button type="button" disabled={disabled} onClick={() => {
            setSuggestion(null); setCopyState("已保留当前文案。");
            updateSnapshot({ listingCopySuggestion: null } as Partial<PublishDraftSnapshot>);
          }}>保留当前文案</button></div>
      </div>}
    </section>
  </section>;
}
