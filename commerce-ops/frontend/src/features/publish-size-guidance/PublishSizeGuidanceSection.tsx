import { useEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import "./publishSizeGuidance.css";

const measurementSchema = z.object({
  data: z.object({ revision_id: z.string(), records: z.array(z.object({ record_key: z.string(), sku_refs: z.array(z.string()), size_label: z.string(), measurement_type: z.enum(["body", "garment", "flat"]), values: z.array(z.object({ dimension: z.string(), label_es: z.string(), unit: z.string(), minimum: z.string(), maximum: z.string() }).passthrough()) }).passthrough()), sku_options: z.array(z.object({ internal_sku: z.string(), style_name: z.string(), variant_key: z.string(), dimensions: z.string(), active: z.boolean() }).passthrough()) }).passthrough(),
}).passthrough();
const schemaEnvelope = z.object({ schema: z.object({ category_id: z.string(), supported: z.boolean().optional(), enabled: z.boolean().optional(), supported_measure_types: z.array(z.string()).optional(), missing_template_attribute_ids: z.array(z.string()).optional(), template_attributes: z.array(z.object({ id: z.string(), name: z.string().optional(), required: z.boolean().optional(), value_type: z.string().optional(), values: z.array(z.object({ id: z.string().optional(), name: z.string().optional(), value: z.string().optional() }).passthrough()).optional() }).passthrough()).optional(), row_fields: z.array(z.object({ id: z.string(), name: z.string().optional(), required: z.boolean().optional() }).passthrough()).optional(), schema_fingerprint: z.string().min(1) }).passthrough() }).passthrough();
const suggestionEnvelope = z.object({ data: z.object({ product_key: z.string(), revision_id: z.string(), category_id: z.string(), schema_fingerprint: z.string().optional(), supported: z.boolean().optional(), candidate_fields: z.array(z.record(z.string(), z.unknown())).optional(), candidate_template_fields: z.array(z.record(z.string(), z.unknown())).optional(), suggested_rows: z.array(z.object({ internal_sku: z.string(), size_label: z.string(), values: z.record(z.string(), z.unknown()) }).passthrough()), missing: z.array(z.object({ internal_sku: z.string(), field_id: z.string(), reason: z.string() }).passthrough()), assumptions: z.array(z.record(z.string(), z.unknown())).optional(), sources: z.array(z.record(z.string(), z.unknown())).optional(), suggested_measure_type: z.string().nullable().optional() }).passthrough() }).passthrough();
type Schema = z.infer<typeof schemaEnvelope>["schema"];
type Row = z.infer<typeof suggestionEnvelope>["data"]["suggested_rows"][number];
const typeLabels: Record<string, string> = { body: "人体测量", garment: "衣物测量", flat: "平铺测量" };

export function PublishSizeGuidanceSection({ snapshot, channel, disabled }: { snapshot: PublishDraftSnapshot; channel: string; disabled: boolean }) {
  const product = typeof snapshot.productKey === "string" ? snapshot.productKey : "";
  const account = typeof snapshot.accountKey === "string" ? snapshot.accountKey : "";
  const revision = typeof snapshot.revisionId === "string" ? snapshot.revisionId : "";
  const categoryRecord = snapshot.category && typeof snapshot.category === "object" ? snapshot.category as Record<string, unknown> : {};
  const category = typeof categoryRecord.category_id === "string" ? categoryRecord.category_id : typeof snapshot.categoryId === "string" ? snapshot.categoryId : "";
  const identity = JSON.stringify([channel.toLowerCase(), account, product, revision, category]);
  const [measurements, setMeasurements] = useState<z.infer<typeof measurementSchema>["data"] | null>(null);
  const [schema, setSchema] = useState<Schema | null>(null);
  const [template, setTemplate] = useState<Record<string, unknown>>({});
  const [confirmedMeasureType, setConfirmedMeasureType] = useState("");
  const [rows, setRows] = useState<Row[]>([]);
  const [missing, setMissing] = useState<Array<{ internal_sku: string; field_id: string; reason: string }>>([]);
  const [sources, setSources] = useState<Array<Record<string, unknown>>>([]);
  const [assumptions, setAssumptions] = useState<Array<Record<string, unknown>>>([]);
  const [candidateFields, setCandidateFields] = useState<Array<Record<string, unknown>>>([]);
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [schemaLoading, setSchemaLoading] = useState(false);
  const [measurementsLoading, setMeasurementsLoading] = useState(false);
  const seq = useRef(0);
  const candidateRowsByContext = useRef(new Map<string, Row[]>());
  const controller = useRef<AbortController | null>(null);
  const activeSkus = useMemo(() => measurements?.sku_options.filter((sku) => sku.active).map((sku) => sku.internal_sku) ?? [], [measurements]);
  const applicableTypes = useMemo(() => [...new Set((measurements?.records ?? []).filter((record) => record.sku_refs.some((sku) => activeSkus.includes(sku))).map((record) => record.measurement_type))], [measurements, activeSkus]);
  useEffect(() => {
    const id = ++seq.current; const abort = new AbortController(); controller.current?.abort(); controller.current = abort;
    setMeasurements(null); setSchema(null); setRows([]); setMissing([]); setSources([]); setAssumptions([]); setCandidateFields([]); setTemplate({}); setConfirmedMeasureType(""); candidateRowsByContext.current.clear(); setStatus(""); setBusy(false); setSchemaLoading(false); setMeasurementsLoading(false);
    if (channel.toLowerCase() !== "mercado_libre" || !account || !product || !revision || !category) return () => abort.abort();
    setMeasurementsLoading(true);
    void apiRequest(`/api/v1/products/${encodeURIComponent(product)}/size-measurements`, { signal: abort.signal })
      .then((raw) => { const parsed = measurementSchema.safeParse(raw); if (!parsed.success || id !== seq.current) throw new Error("商品测量响应格式无效。"); if (parsed.data.data.revision_id !== revision) throw new Error("测量资料 Revision 与当前草稿不一致，请刷新商品资料后重试。"); setMeasurements(parsed.data.data); })
      .catch((error: unknown) => { if (!abort.signal.aborted && id === seq.current) setStatus(error instanceof Error ? error.message : "无法读取商品测量资料。"); })
      .finally(() => { if (!abort.signal.aborted && id === seq.current) setMeasurementsLoading(false); });
    return () => abort.abort();
  }, [identity, account, product, revision, category, channel]);
  useEffect(() => {
    if (!measurements || !account || !category) return;
    const id = ++seq.current; const abort = new AbortController(); controller.current?.abort(); controller.current = abort;
    const query = new URLSearchParams({ channel_account_key: account, category_id: category, template_attributes: JSON.stringify(template) });
    setSchemaLoading(true); setSchema(null);
    void apiRequest(`/api/v1/channel/size-grids/schema?${query}`, { signal: abort.signal })
      .then((raw) => { const parsed = schemaEnvelope.safeParse(raw); if (!parsed.success) throw new Error("官方字段响应格式无效。"); if (id !== seq.current) return; if (parsed.data.schema.category_id !== category) throw new Error("官方字段类目与当前草稿不一致。"); setSchema(parsed.data.schema); })
      .catch((error: unknown) => { if (!abort.signal.aborted && id === seq.current) setStatus(error instanceof Error ? error.message : "无法读取官方尺码表字段。"); })
      .finally(() => { if (!abort.signal.aborted && id === seq.current) setSchemaLoading(false); });
    return () => abort.abort();
  }, [measurements, account, category, template]);
  const updateTemplate = (field: string, value: unknown) => {
    const currentKey = `${identity}|${JSON.stringify(template)}`;
    const nextTemplate = { ...template, [field]: value };
    const nextKey = `${identity}|${JSON.stringify(nextTemplate)}`;
    if (rows.length) candidateRowsByContext.current.set(currentKey, structuredClone(rows));
    setRows(structuredClone(candidateRowsByContext.current.get(nextKey) ?? []));
    controller.current?.abort(); setBusy(false); setSchema(null); setSchemaLoading(true); setMissing([]); setSources([]); setAssumptions([]); setCandidateFields([]); setTemplate(nextTemplate);
  };
  const suggest = async () => {
    if (activeSkus.length > 64) { setStatus("活动 SKU 超过接口上限 64；请调整商品范围后再生成，未截断 SKU。"); return; }
    if (!activeSkus.length || !schema || !schema.supported || schema.enabled === false || (schema.missing_template_attribute_ids?.length ?? 0) > 0) { setStatus("请先完成官方模板条件并确认当前类目支持尺码表。"); return; }
    if (applicableTypes.length > 1) { setStatus("当前活动 SKU 的已保存测量类型不一致；现有建议服务无法混合处理。请在商品尺码与测量资料中核对适用范围后重试。"); return; }
    const id = ++seq.current; const abort = new AbortController(); controller.current?.abort(); controller.current = abort;
    setBusy(true); setStatus("");
    try {
      const raw = await apiRequest("/api/v1/channel/size-grid-guidance/suggest", { method: "POST", signal: abort.signal, idempotencyKey: crypto.randomUUID(), body: { channel_account_key: account, product_key: product, expected_revision_id: revision, category_id: category, template_attributes: template, selected_skus: activeSkus, approved_evidence_ids: [], ...(confirmedMeasureType ? { confirmed_measure_type: confirmedMeasureType } : {}) } });
      const parsed = suggestionEnvelope.safeParse(raw); if (!parsed.success) throw new Error("建议响应格式无效。");
      const data = parsed.data.data;
      if (id !== seq.current) return;
      if (data.product_key !== product || data.revision_id !== revision || data.category_id !== category || data.schema_fingerprint !== schema.schema_fingerprint) throw new Error("建议与当前商品、Revision、类目或官方字段版本不一致，已丢弃结果。");
      const expected = [...activeSkus].sort(); const actual = data.suggested_rows.map((row) => row.internal_sku).sort();
      if (new Set(actual).size !== actual.length || JSON.stringify(actual) !== JSON.stringify(expected)) throw new Error("建议结果的 SKU 范围与当前活动 SKU 不一致，已丢弃结果。");
      const key = `${identity}|${JSON.stringify(template)}`;
      const edited = candidateRowsByContext.current.get(key);
      setRows(structuredClone(edited ?? data.suggested_rows)); setMissing(data.missing); setSources(data.sources ?? []); setAssumptions(data.assumptions ?? []); setCandidateFields(data.candidate_fields ?? []); setStatus(data.supported === false ? "已显示可用建议；部分字段或类目不支持自动建议，请逐项核对。" : "建议已生成，仅供核对；尚未保存商品或创建尺码表。");
    } catch (error) { if (!abort.signal.aborted && id === seq.current) setStatus(error instanceof Error ? error.message : "尺码建议读取失败。"); }
    finally { if (!abort.signal.aborted && id === seq.current) setBusy(false); }
  };
  const updateRow = (index: number, change: Partial<Row>) => setRows((current) => {
    const next = current.map((row, i) => i === index ? { ...row, ...change } : row);
    candidateRowsByContext.current.set(`${identity}|${JSON.stringify(template)}`, structuredClone(next));
    return next;
  });
  const reasonText = (reason: string) => ({ measurement_not_found: "没有找到适用的已保存测量", range_requires_user_choice: "测量为范围，需要人工选择具体值", template_selection_required: "需要先选择官方模板条件", unsupported_measure_type: "测量类型不受当前官方字段支持", source_not_numeric: "来源内容未能安全解析为数值", required_value_missing: "必填字段没有可用数据", measurement_type_requires_user_choice: "该字段需要确认测量类型", measurement_type_not_supported_by_field: "官方字段不支持此测量类型", choose_measure_type: "测量类型需要核对；当前服务不能合并不同类型", no_confirmed_source: "没有可确认的来源事实" } as Record<string, string>)[reason] ?? `${reason.replaceAll("_", " ")}（${reason}）`;
  const evidenceLabel = (item: Record<string, unknown>) => {
    const field = String(item.field_id ?? item.field ?? "");
    const fieldName = String(candidateFields.find((candidate) => candidate.field_id === field || candidate.id === field)?.label ?? candidateFields.find((candidate) => candidate.field_id === field || candidate.id === field)?.name ?? field);
    const source = String(item.source ?? "").replaceAll("_", " ");
    const reason = typeof item.reason === "string" ? reasonText(item.reason) : "";
    return [item.internal_sku ? `SKU ${item.internal_sku}` : "商品级", fieldName || "事实", source, item.measurement_type ? typeLabels[String(item.measurement_type)] ?? item.measurement_type : "", item.unit ? String(item.unit) : "", item.record_key ? `记录 ${item.record_key}` : "", item.value ? `值 ${item.value}` : "", reason].filter(Boolean).join(" · ");
  };
  if (channel.toLowerCase() !== "mercado_libre") return null;
  return <section className="publish-size-guidance" aria-label="商品测量与尺码表建议">
    <header><div><p className="plan-eyebrow">商品事实 · Revision {revision || "未知"}</p><h3>尺码测量与表格建议</h3></div><button type="button" disabled={disabled || busy || !schema} onClick={() => void suggest()}>{busy ? "正在生成…" : "生成尺码建议"}</button></header>
    <p className="plan-muted">只读取已保存测量与官方字段。建议需要人工核对，不会保存商品或创建尺码表。</p>
    {measurementsLoading && <p role="status">正在读取此商品 Revision 的尺码测量…</p>}{schemaLoading && <p role="status">正在读取当前类目的官方模板字段…</p>}{status && <p role="status">{status}</p>}
    {measurements && <div className="publish-size-guidance__facts"><h4>已保存测量事实（{measurements.records.length} 条）</h4>{measurements.records.length ? measurements.records.map((record) => <article key={record.record_key}><strong>{record.size_label} · {typeLabels[record.measurement_type]}</strong><span>适用 SKU：{record.sku_refs.join("、") || "未指定"}</span><ul>{record.values.map((value) => <li key={value.dimension}>{value.label_es}：{value.minimum === value.maximum ? value.minimum : `${value.minimum}–${value.maximum}`} {value.unit}</li>)}</ul></article>) : <p>当前商品 Revision 没有已保存的尺码测量。</p>}</div>}
    {schema && <div className="publish-size-guidance__template"><h4>官方模板条件</h4>{(schema.template_attributes ?? []).map((field) => <label key={field.id}>{field.name || field.id}{field.required ? " · 必填" : ""}{field.values?.length ? <select value={String(template[field.id] ?? "")} disabled={disabled || busy} onChange={(event) => updateTemplate(field.id, event.target.value)}><option value="">请选择</option>{field.values.map((option, index) => { const value = option.id ?? option.value ?? option.name ?? String(index); return <option key={value} value={value}>{option.name ?? option.value ?? value}</option>; })}</select> : <input value={String(template[field.id] ?? "")} disabled={disabled || busy} onChange={(event) => updateTemplate(field.id, event.target.value)} />}</label>)}{applicableTypes.length === 1 && (schema.supported_measure_types?.length ?? 0) > 0 && <label>确认测量类型<select value={confirmedMeasureType} disabled={disabled || busy} onChange={(event) => { seq.current += 1; controller.current?.abort(); setBusy(false); setRows([]); setMissing([]); setSources([]); setAssumptions([]); setConfirmedMeasureType(event.target.value); }}><option value="">请选择测量类型</option>{schema.supported_measure_types?.map((type) => <option key={type} value={type}>{type === "BODY_MEASURE" ? "人体测量" : type === "CLOTHING_MEASURE" ? "衣物平铺测量" : type}</option>)}</select></label>}{applicableTypes.length > 1 && <p role="status">适用测量类型不一致，现有服务不支持混合建议。</p>}</div>}
    {rows.length > 0 && <div className="publish-size-guidance__results"><h4>建议预览 · {rows.length} 个 SKU</h4>{rows.map((row, index) => <article key={row.internal_sku}><h5>{row.internal_sku}</h5><label>尺码<input aria-label={`${row.internal_sku} 尺码`} value={row.size_label} disabled={disabled} onChange={(event) => updateRow(index, { size_label: event.target.value })} /></label>{Object.entries(row.values).map(([field, value]) => <label key={field}>{candidateFields.find((candidate) => candidate.field_id === field || candidate.id === field)?.label as string ?? candidateFields.find((candidate) => candidate.field_id === field || candidate.id === field)?.name as string ?? field}<input aria-label={`${row.internal_sku} ${field}`} value={String(value)} disabled={disabled} onChange={(event) => updateRow(index, { values: { ...row.values, [field]: event.target.value } })} /></label>)}{candidateFields.filter((field) => field.required && !((field.field_id as string ?? field.id as string) in row.values)).map((field) => { const id = String(field.field_id ?? field.id); return <label key={id}>{String(field.label ?? field.name ?? id)} · 必填<input aria-label={`${row.internal_sku} ${id}`} value="" disabled={disabled} onChange={(event) => updateRow(index, { values: { ...row.values, [id]: event.target.value } })} /></label>; })}</article>)}</div>}
    {missing.length > 0 && <div className="publish-size-guidance__missing"><h4>缺项与原因（{missing.length}）</h4><ul>{missing.map((item, index) => <li key={`${item.internal_sku}-${item.field_id}-${index}`}><strong>{item.internal_sku} · {candidateFields.find((field) => field.field_id === item.field_id || field.id === item.field_id)?.label as string ?? candidateFields.find((field) => field.field_id === item.field_id || field.id === item.field_id)?.name as string ?? item.field_id}</strong>：{reasonText(item.reason)}</li>)}</ul></div>}
    {(sources.length > 0 || assumptions.length > 0) && <div className="publish-size-guidance__evidence"><h4>建议依据与待核对假设</h4>{sources.length > 0 && <ul>{sources.map((source, index) => <li key={index}>{evidenceLabel(source)}</li>)}</ul>}{assumptions.length > 0 && <ul>{assumptions.map((assumption, index) => <li key={index}>{evidenceLabel(assumption)}</li>)}</ul>}</div>}
  </section>;
}
