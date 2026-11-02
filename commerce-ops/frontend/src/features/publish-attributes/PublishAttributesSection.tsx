import { useEffect, useId, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import {
  attributeDisplayName,
  attributeSchemaResponse,
  hasUnavailableParisEnumDomain,
  isEditableDimension,
  valueLabel,
  type ChannelAttribute,
} from "./attributeSchema";
import "./publishAttributes.css";

const selectedMemberSchema = z.object({
  internal_sku: z.string().nullable().optional(),
  sale_identity: z.string().optional(),
  variant_key: z.string().nullable().optional(),
  variant_id: z.string().nullable().optional(),
}).passthrough();
const accountCheckResponse = z.object({
  data: z.object({
    account: z.object({
      check: z.object({
        ok: z.boolean(),
        publishing_model: z.enum(["legacy", "user_product"]).nullable().optional(),
      }).passthrough().nullable(),
    }).passthrough(),
  }).passthrough(),
}).passthrough();

type LoadState = "idle" | "loading" | "ready" | "error";
type Props = {
  snapshot: PublishDraftSnapshot;
  onChange: (next: PublishDraftSnapshot) => void;
  channel: string;
  disabled?: boolean;
  onValidationChange?: (status: "checking" | "ready" | "error" | "unknown", key: string) => void;
  validationKey?: string;
};

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function stringMap(value: unknown): Record<string, string> {
  return Object.fromEntries(Object.entries(record(value)).filter(([, item]) => typeof item === "string")) as Record<string, string>;
}

function arrayOfStrings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : [];
}

function memberIdentity(member: z.infer<typeof selectedMemberSchema>, index: number): string {
  return member.sale_identity || member.internal_sku || member.variant_key || member.variant_id || `SKU-${index + 1}`;
}

function requirementLabel(attribute: ChannelAttribute): string {
  if (attribute.required === true) return "必填";
  if (attribute.conditional_required === true) return "条件必填";
  return attribute.required === false ? "可选" : "必填规则未说明";
}

function unfilledLabel(attribute: ChannelAttribute): string {
  if (attribute.required === true) return "必填项尚未填写";
  if (attribute.conditional_required === true) return "条件必填项尚未填写";
  return attribute.required === false ? "可选，尚未填写" : "渠道未说明必填规则，请核对";
}

function missingRequiredReason(source: string | undefined): string {
  if (source === "manual") return "当前草稿记录为人工修改且值为空，请核对后填写。";
  if (source) return "当前草稿已有来源记录，但属性值为空，请核对来源后填写。";
  return "资料不足：当前草稿尚无该属性的值和来源记录，请核对商品资料后人工填写。";
}

function sourceName(source: string | undefined, hasValue = false): string {
  const labels: Record<string, string> = {
    manual: "人工修改",
    product: "来源：商品资料",
    product_style: "来源：款式资料",
    default_brand: "来源：默认品牌",
    published_listing: "来源：已发布商品",
    ai: "来源：辅助建议，待人工确认",
    paris_policy_default: "来源：渠道规则默认值",
  };
  return source ? labels[source] ?? `来源：${source}` : hasValue ? "来源待复核" : "尚无来源记录";
}

function savedValue(snapshot: PublishDraftSnapshot, field: "categoryAttributes" | "variationAttributes", id: string, memberId?: string): string {
  if (field === "categoryAttributes") return text(record(snapshot.categoryAttributes)[id]);
  return text(record(record(snapshot.variationAttributes)[memberId ?? ""])[id]);
}

function updateProductValue(snapshot: PublishDraftSnapshot, onChange: Props["onChange"], id: string, value: string) {
  const values = { ...stringMap(snapshot.categoryAttributes) };
  const sources = { ...stringMap(snapshot.attributeSources), [id]: "manual" };
  if (value.length) values[id] = value;
  else delete values[id];
  onChange({ ...snapshot, categoryAttributes: values, attributeSources: sources });
}

function updateVariantValue(snapshot: PublishDraftSnapshot, onChange: Props["onChange"], memberId: string, id: string, value: string) {
  const values = Object.fromEntries(Object.entries(record(snapshot.variationAttributes)).map(([key, row]) => [key, stringMap(row)]));
  const sources = Object.fromEntries(Object.entries(record(snapshot.variationAttributeSources)).map(([key, row]) => [key, stringMap(row)]));
  const row = { ...stringMap(values[memberId]) };
  const sourceRow = { ...stringMap(sources[memberId]), [id]: "manual" };
  if (value.length) row[id] = value;
  else delete row[id];
  values[memberId] = row;
  sources[memberId] = sourceRow;
  onChange({ ...snapshot, variationAttributes: values, variationAttributeSources: sources });
}

function transferProductValueToVariants(snapshot: PublishDraftSnapshot, id: string, memberIds: string[]) {
  if (!memberIds.length) return snapshot;
  const productValues = stringMap(snapshot.categoryAttributes);
  const productSources = stringMap(snapshot.attributeSources);
  const hasValue = Object.prototype.hasOwnProperty.call(productValues, id);
  const hasSource = Object.prototype.hasOwnProperty.call(productSources, id);
  if (!hasValue && !hasSource) return snapshot;
  const values = Object.fromEntries(Object.entries(record(snapshot.variationAttributes)).map(([key, row]) => [key, stringMap(row)]));
  const sources = Object.fromEntries(Object.entries(record(snapshot.variationAttributeSources)).map(([key, row]) => [key, stringMap(row)]));
  for (const memberId of memberIds) {
    const row = { ...stringMap(values[memberId]) };
    const sourceRow = { ...stringMap(sources[memberId]) };
    const occupied = Object.prototype.hasOwnProperty.call(row, id) || Object.prototype.hasOwnProperty.call(sourceRow, id);
    if (!occupied) {
      if (hasValue) row[id] = productValues[id] ?? "";
      if (hasSource) sourceRow[id] = productSources[id] ?? "";
    }
    if (Object.keys(row).length) values[memberId] = row;
    else delete values[memberId];
    if (Object.keys(sourceRow).length) sources[memberId] = sourceRow;
    else delete sources[memberId];
  }
  const nextProductValues = { ...productValues };
  const nextProductSources = { ...productSources };
  delete nextProductValues[id];
  delete nextProductSources[id];
  return { ...snapshot, categoryAttributes: nextProductValues, attributeSources: nextProductSources,
    variationAttributes: values, variationAttributeSources: sources };
}

function canTransferProductValueToVariants(snapshot: PublishDraftSnapshot, id: string, memberIds: string[]): boolean {
  const productValues = stringMap(snapshot.categoryAttributes);
  const productSources = stringMap(snapshot.attributeSources);
  if (!Object.prototype.hasOwnProperty.call(productValues, id) && !Object.prototype.hasOwnProperty.call(productSources, id)) return true;
  const shared = productValues[id] ?? "";
  const existing = record(snapshot.variationAttributes);
  const existingSources = record(snapshot.variationAttributeSources);
  return memberIds.every((memberId) => {
    const row = stringMap(existing[memberId]);
    const sourceRow = stringMap(existingSources[memberId]);
    const current = row[id] ?? "";
    const currentSource = sourceRow[id];
    if (currentSource === "manual" || currentSource === "published_listing") return current === shared;
    return !current || current === shared;
  });
}

function restoreUniformVariantValueToProduct(snapshot: PublishDraftSnapshot, id: string, memberIds: string[], allowProductLevel: boolean) {
  if (!allowProductLevel) return snapshot;
  if (!memberIds.length) return snapshot;
  const values = Object.fromEntries(Object.entries(record(snapshot.variationAttributes)).map(([key, row]) => [key, stringMap(row)]));
  const sources = Object.fromEntries(Object.entries(record(snapshot.variationAttributeSources)).map(([key, row]) => [key, stringMap(row)]));
  const signatures = memberIds.map((memberId) => {
    const row = stringMap(values[memberId]);
    const sourceRow = stringMap(sources[memberId]);
    return { hasValue: Object.prototype.hasOwnProperty.call(row, id), value: row[id] ?? "",
      hasSource: Object.prototype.hasOwnProperty.call(sourceRow, id), source: sourceRow[id] ?? "" };
  });
  const first = signatures[0];
  if (!first) return snapshot;
  if (!signatures.every((item) => item.hasValue === first.hasValue && item.value === first.value
    && item.hasSource === first.hasSource && item.source === first.source)
    || (!first.hasValue && !first.hasSource)) return snapshot;

  const nextValues = { ...values };
  const nextSources = { ...sources };
  for (const memberId of memberIds) {
    const row = { ...stringMap(nextValues[memberId]) };
    const sourceRow = { ...stringMap(nextSources[memberId]) };
    delete row[id];
    delete sourceRow[id];
    if (Object.keys(row).length) nextValues[memberId] = row;
    else delete nextValues[memberId];
    if (Object.keys(sourceRow).length) nextSources[memberId] = sourceRow;
    else delete nextSources[memberId];
  }
  const productValues = stringMap(snapshot.categoryAttributes);
  const productSources = stringMap(snapshot.attributeSources);
  if (first.hasValue) productValues[id] = first.value;
  else delete productValues[id];
  if (first.hasSource) productSources[id] = first.source;
  else delete productSources[id];
  return { ...snapshot, categoryAttributes: productValues, attributeSources: productSources,
    variationAttributes: nextValues, variationAttributeSources: nextSources };
}

function parseNumberUnit(value: string, allowedUnits: string[], defaultUnit?: string | null): { amount: string; unit: string } | null {
  const fallbackUnit = defaultUnit && allowedUnits.includes(defaultUnit) ? defaultUnit : allowedUnits[0] ?? "";
  if (!value.trim()) return { amount: "", unit: fallbackUnit };
  const match = value.trim().match(/^(-?(?:\d+(?:\.\d*)?|\.\d+))(?:\s*(.*))?$/);
  if (!match) return null;
  const savedUnit = (match[2] ?? "").trim();
  const unit = savedUnit && allowedUnits.includes(savedUnit) ? savedUnit : fallbackUnit;
  if (savedUnit && !allowedUnits.includes(savedUnit)) return null;
  return { amount: match[1] ?? "", unit };
}

function valueControl({
  attribute, channel, value, disabled, label, idScope, onValue,
}: {
  attribute: ChannelAttribute; channel: string; value: string; disabled: boolean; label: string; idScope: string; onValue: (next: string) => void;
}) {
  const domain = attribute.domain ?? undefined;
  const paris = channel.toLowerCase() === "paris";
  const valueType = (attribute.value_type ?? "").toLowerCase();
  if (valueType === "multi_select") {
    return <div className="publish-attributes__unsupported">
      <input aria-label={label} value={value} readOnly aria-readonly="true" />
      <small role="note">当前属性格式 multi_select 暂不支持编辑；原值保留待核对。</small>
    </div>;
  }
  if (hasUnavailableParisEnumDomain(attribute, channel)) {
    return <div className="publish-attributes__unavailable-enum">
      <input aria-label={label} value={value} readOnly aria-readonly="true" />
      <small role="note">官方候选未提供，暂不可选择；原值保留待核对。</small>
    </div>;
  }
  if (valueType === "number_unit" && attribute.allowed_units?.length) {
    const parsed = parseNumberUnit(value, attribute.allowed_units, attribute.default_unit);
    if (!parsed) {
      return <div className="publish-attributes__unavailable-enum">
        <input aria-label={label} value={value} readOnly aria-readonly="true" />
        <small role="note">原值与官方数值/单位格式不匹配；原值保留待核对。</small>
      </div>;
    }
    const update = (amount: string, unit: string) => onValue(amount ? `${amount} ${unit}` : "");
    return <div className="publish-attributes__number-unit">
      <input aria-label={`${label} 数值`} type="number" step="any" disabled={disabled} value={parsed.amount}
        onChange={(event) => update(event.target.value, parsed.unit)} />
      <select aria-label={`${label} 单位`} disabled={disabled} value={parsed.unit}
        onChange={(event) => update(parsed.amount, event.target.value)}>
        {attribute.allowed_units.map((unit) => <option key={unit} value={unit}>{unit}</option>)}
      </select>
    </div>;
  }
  if (domain?.length && (paris || !attribute.allow_custom_value)) {
    const retainedOption = value && !domain.includes(value)
      ? <option key="saved-unknown" value={value}>原值待核对 · {value}</option> : null;
    return <select aria-label={label} disabled={disabled} value={value} onChange={(event) => onValue(event.target.value)}>
      <option value="">请选择官方值</option>
      {retainedOption}
      {domain.map((id) => <option key={id} value={id}>{valueLabel(attribute, id)}</option>)}
    </select>;
  }
  const listId = domain?.length ? `attribute-options-${idScope.replace(/[^a-zA-Z0-9_-]/g, "-")}` : undefined;
  return <>
    <input aria-label={label} disabled={disabled} value={value} maxLength={attribute.value_max_length ?? 500}
      list={listId} onChange={(event) => onValue(event.target.value)} />
    {listId && <datalist id={listId}>{domain?.map((id) => <option key={id} value={id}>{valueLabel(attribute, id)}</option>)}</datalist>}
  </>;
}

export function PublishAttributesSection({ snapshot, onChange, channel, disabled = false, onValidationChange, validationKey }: Props) {
  const accountKey = text(snapshot.accountKey);
  const productKey = text(snapshot.productKey);
  const category = record(snapshot.category);
  const categoryId = text(category.category_id);
  const paris = channel.toLowerCase() === "paris";
  const instanceId = useId();
  const members = useMemo(() => {
    const raw = Array.isArray(snapshot.selected) ? snapshot.selected : [];
    return raw.map((item) => selectedMemberSchema.parse(item)).filter((member) => member.internal_sku !== null).map((member, index) => ({
      id: memberIdentity(member, index),
      label: member.internal_sku || memberIdentity(member, index),
      variationKey: member.internal_sku || member.sale_identity || member.variant_key || member.variant_id || `SKU-${index + 1}`,
      variantKey: member.variant_key || "",
    }));
  }, [snapshot.selected]);
  const [productSchema, setProductSchema] = useState<ChannelAttribute[]>([]);
  const [variantSchema, setVariantSchema] = useState<ChannelAttribute[]>([]);
  const [loadState, setLoadState] = useState<LoadState>("idle");
  const [loadError, setLoadError] = useState("");
  const [loadedFor, setLoadedFor] = useState("");
  const [publishingModel, setPublishingModel] = useState<"legacy" | "user_product" | null>(null);
  const [dimensionError, setDimensionError] = useState("");
  const [retryCount, setRetryCount] = useState(0);
  const requestSequence = useRef(0);
  const snapshotRef = useRef(snapshot);
  const onChangeRef = useRef(onChange);
  const revisionId = text(snapshot.revisionId);
  const contextKey = `${channel.toLowerCase()}|${accountKey}|${productKey}|${revisionId}|${categoryId}`;
  const storedDimensions = useMemo(() => Array.isArray(snapshot.variationDims)
    ? snapshot.variationDims.filter((item): item is string => typeof item === "string") : [], [snapshot.variationDims]);

  useEffect(() => {
    snapshotRef.current = snapshot;
    onChangeRef.current = onChange;
  });

  useEffect(() => {
    const requestId = ++requestSequence.current;
    const controller = new AbortController();
    if (!accountKey || !categoryId) {
      return () => controller.abort();
    }
    const query = `channel_account_key=${encodeURIComponent(accountKey)}`;
    const categoryPath = `/api/v1/channel/categories/${encodeURIComponent(categoryId)}/attributes?${query}`;
    const variantPath = `/api/v1/channel/paris/families/${encodeURIComponent(categoryId)}/variant-attributes?${query}`;
    const fetchSchema = (path: string) => apiRequest(path, { schema: attributeSchemaResponse, signal: controller.signal });
    const isMercado = ["mercado", "mercado_libre", "meli"].includes(channel.toLowerCase());
    const accountPath = `/api/v1/channel/accounts/${encodeURIComponent(accountKey)}/check`;
    const checkPromise = isMercado
      ? apiRequest(accountPath, { schema: accountCheckResponse, signal: controller.signal })
      : Promise.resolve(null);
    void Promise.all([fetchSchema(categoryPath), paris ? fetchSchema(variantPath) : Promise.resolve(null), checkPromise])
      .then(([productResult, variantResult, checkResult]) => {
        if (controller.signal.aborted || requestSequence.current !== requestId) return;
        if (productResult.data.category_id !== categoryId || (variantResult && variantResult.data.category_id !== categoryId)) {
          throw new Error("渠道属性与当前类目不匹配，请重新读取。");
        }
        const model = checkResult?.data.account.check?.ok === true
          ? checkResult.data.account.check.publishing_model ?? null : null;
        if (isMercado && model === null) throw new Error("账号检查未确认 legacy 或 User Product 发布模式，请重新读取账号检查。");
        setPublishingModel(model);
        setProductSchema(productResult.data.attributes);
        setVariantSchema(variantResult?.data.attributes ?? []);
        setLoadedFor(contextKey);
        setLoadState("ready");
        const current = snapshotRef.current;
        const schemaDimensions = (paris ? (variantResult?.data.attributes ?? []) : productResult.data.attributes)
          .filter((attribute) => isEditableDimension(attribute, channel, model ?? undefined));
        const hasStoredDimensions = Array.isArray(current.variationDims);
        const storedDimensionIds = Array.isArray(current.variationDims)
          ? current.variationDims.filter((item): item is string => typeof item === "string") : [];
        let initializedDimensions = hasStoredDimensions ? storedDimensionIds.filter((item) =>
          schemaDimensions.some((attribute) => attribute.attribute_id === item))
          : schemaDimensions.map((attribute) => attribute.attribute_id);
        if (paris && hasStoredDimensions) {
          initializedDimensions = [...new Set([...initializedDimensions, ...schemaDimensions.filter((attribute) => attribute.required === true).map((attribute) => attribute.attribute_id)])];
        }
        const currentMembers = Array.isArray(current.selected) ? current.selected.flatMap((item) => {
          const parsed = selectedMemberSchema.safeParse(item);
          const member = parsed.success && parsed.data.internal_sku !== null ? parsed.data : null;
          const key = member?.internal_sku || member?.sale_identity || member?.variant_key || member?.variant_id;
          return key ? [key] : [];
        }) : [];
        initializedDimensions = initializedDimensions.filter((id) => canTransferProductValueToVariants(current, id, currentMembers));
        const dimsChanged = !hasStoredDimensions || initializedDimensions.length !== storedDimensionIds.length
          || initializedDimensions.some((id) => !storedDimensionIds.includes(id));
        if (dimsChanged && !disabled) {
          onChangeRef.current({ ...current, variationDims: initializedDimensions });
        }
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || requestSequence.current !== requestId) return;
        setLoadedFor(contextKey);
        setLoadError(error instanceof Error ? error.message : "渠道属性暂时无法读取。");
        setLoadState("error");
      });
    return () => controller.abort();
  }, [accountKey, categoryId, channel, contextKey, disabled, paris, retryCount]);

  useEffect(() => {
    if (disabled || loadState !== "ready" || loadedFor !== contextKey || members.length === 0) return;
    let next = snapshot;
    const memberIds = members.map((member) => member.variationKey);
    for (const id of storedDimensions) next = transferProductValueToVariants(next, id, memberIds);
    if (next !== snapshot) onChange(next);
  }, [contextKey, disabled, loadState, loadedFor, members, onChange, snapshot, storedDimensions]);

  const dimensions = (paris ? variantSchema : productSchema).filter((attribute) => isEditableDimension(attribute, channel, publishingModel ?? undefined));
  const activeDimensions = storedDimensions;
  const isUnavailableSavedValue = (attribute: ChannelAttribute | undefined, value: string) => !attribute
    || (Boolean(value) && (hasUnavailableParisEnumDomain(attribute, channel)
      || Boolean(attribute.domain?.length && (paris || attribute.allow_custom_value !== true) && !attribute.domain.includes(value))));
  const productUnknown = Object.entries(stringMap(snapshot.categoryAttributes)).filter(([id, value]) =>
    isUnavailableSavedValue(productSchema.find((attribute) => attribute.attribute_id === id), value));
  const allStoredVariantValues = Object.entries(record(snapshot.variationAttributes)).flatMap(([memberId, row]) =>
    Object.entries(stringMap(row)).filter(([id, value]) =>
      isUnavailableSavedValue(dimensions.find((attribute) => attribute.attribute_id === id), value))
      .map(([id, value]) => ({ memberId, id, value })));

  const toggleDimension = (id: string, checked: boolean) => {
    setDimensionError("");
    const next = checked ? [...new Set([...activeDimensions, id])] : activeDimensions.filter((value) => value !== id);
    const dimensionSnapshot = { ...snapshot, variationDims: next };
    const memberIds = members.map((member) => member.variationKey);
    if (checked && !canTransferProductValueToVariants(dimensionSnapshot, id, memberIds)) {
      setDimensionError(`${id} 有冲突的人工或已发布 SKU 值；请先核对原值，再选择按 SKU 填写。`);
      return;
    }
    const changed = checked
      ? transferProductValueToVariants(dimensionSnapshot, id, memberIds)
      : restoreUniformVariantValueToProduct(dimensionSnapshot, id, memberIds,
        productSchema.some((attribute) => attribute.attribute_id === id && attribute.read_only !== true));
    onChange(changed);
  };
  const visibleLoadState: LoadState = !accountKey || !categoryId ? "idle"
    : loadedFor === contextKey ? loadState : "loading";
  const validationStatus = visibleLoadState === "error" ? "error"
    : visibleLoadState !== "ready" ? "checking"
      : productUnknown.length || allStoredVariantValues.length ? "unknown" : "ready";
  useEffect(() => { onValidationChange?.(validationStatus, validationKey ?? contextKey); }, [contextKey, onValidationChange, validationKey, validationStatus]);

  const removeProductUnknown = (id: string) => {
    const values = { ...stringMap(snapshot.categoryAttributes) };
    const sources = { ...stringMap(snapshot.attributeSources) };
    delete values[id]; delete sources[id];
    onChange({ ...snapshot, categoryAttributes: values, attributeSources: sources });
  };
  const removeVariantUnknown = (memberId: string, id: string) => {
    const values = Object.fromEntries(Object.entries(record(snapshot.variationAttributes)).map(([key, row]) => [key, stringMap(row)]));
    const sources = Object.fromEntries(Object.entries(record(snapshot.variationAttributeSources)).map(([key, row]) => [key, stringMap(row)]));
    const row = { ...stringMap(values[memberId]) }; const sourceRow = { ...stringMap(sources[memberId]) };
    delete row[id]; delete sourceRow[id];
    if (Object.keys(row).length) values[memberId] = row; else delete values[memberId];
    if (Object.keys(sourceRow).length) sources[memberId] = sourceRow; else delete sources[memberId];
    onChange({ ...snapshot, variationAttributes: values, variationAttributeSources: sources });
  };

  return <section className="publish-attributes" aria-labelledby="publish-attributes-title">
    <div className="publish-attributes__heading">
      <div><p className="plan-eyebrow">发布内容</p><h3 id="publish-attributes-title">渠道商品属性</h3></div>
      <span className="badge badge-neutral">{channel}</span>
    </div>
    <p className="publish-attributes__intro">官方必填项与可选项分开展示。保存的官方值会保留其 ID；缺少当前候选项时标记待核对。</p>
    {visibleLoadState === "idle" && <p className="publish-attributes__state">先选择渠道类目后读取官方属性。</p>}
    {visibleLoadState === "loading" && <p className="publish-attributes__state" role="status">正在读取当前类目的官方属性…</p>}
    {visibleLoadState === "error" && <div className="publish-attributes__error" role="alert"><span>{loadError}</span>
      <button type="button" disabled={disabled} onClick={() => { setLoadedFor(""); setRetryCount((count) => count + 1); }}>重新读取属性</button></div>}
    {visibleLoadState === "ready" && <>
      <AttributeGroup title="商品级属性" instanceId={instanceId} attributes={productSchema.filter((attribute) => !activeDimensions.includes(attribute.attribute_id))} channel={channel} values={stringMap(snapshot.categoryAttributes)}
        sources={stringMap(snapshot.attributeSources)} reviewRequired={arrayOfStrings(snapshot.reviewRequiredAttributes)} disabled={disabled}
        onValue={(id, value) => updateProductValue(snapshot, onChange, id, value)} />
      {productUnknown.length > 0 && <UnknownValues title="商品级原值" rows={productUnknown.map(([id, value]) => [id, value])}
        onResolve={(index) => { const item = productUnknown[index]; if (item) removeProductUnknown(item[0]); }} disabled={disabled} />}
      {dimensions.length > 0 && <fieldset className="publish-attributes__dimensions" disabled={disabled}>
        <legend>SKU 变体维度</legend>
        <p>勾选后按每个已选 SKU 编辑；取消勾选会暂时收起输入，原值仍保留在草稿中。</p>
        {dimensionError && <p className="publish-attributes__missing" role="alert">{dimensionError}</p>}
        <div className="publish-attributes__checks">{dimensions.map((attribute) => <label key={attribute.attribute_id}>
          <input type="checkbox" checked={activeDimensions.includes(attribute.attribute_id)} disabled={disabled || (paris && attribute.required === true)}
            onChange={(event) => toggleDimension(attribute.attribute_id, event.target.checked)} />
          <span>{attributeDisplayName(attribute)}</span><small>{requirementLabel(attribute)}</small>
        </label>)}</div>
      </fieldset>}
      {activeDimensions.length > 0 && <div className="publish-attributes__sku-table">
        {members.length === 0 && <p className="publish-attributes__state">当前草稿没有已选 SKU，变体属性值将按已选商品 SKU 展示。</p>}
        <div className="publish-attributes__table-scroll"><table><thead><tr><th scope="col">SKU</th>{dimensions.filter((item) => activeDimensions.includes(item.attribute_id)).map((attribute) => <th key={attribute.attribute_id} scope="col">{attributeDisplayName(attribute)} · {requirementLabel(attribute)}</th>)}</tr></thead>
          <tbody>{members.map((member) => <tr key={member.id}><th scope="row"><strong>{member.label}</strong><small>{member.variationKey}</small></th>
            {dimensions.filter((item) => activeDimensions.includes(item.attribute_id)).map((attribute) => {
              const value = savedValue(snapshot, "variationAttributes", attribute.attribute_id, member.variationKey);
              const source = text(record(record(snapshot.variationAttributeSources)[member.variationKey])[attribute.attribute_id]);
              const label = `${member.label} · ${attributeDisplayName(attribute)}`;
              return <td key={attribute.attribute_id} tabIndex={-1} aria-label={`${label} 属性`} data-publish-attribute={attribute.attribute_id} data-publish-variant={member.variantKey} data-publish-member={member.variationKey}>
                {valueControl({ attribute, channel, value, disabled: disabled || attribute.read_only === true, label,
                  idScope: `${instanceId}-sku-${member.id}-${member.variationKey}-${attribute.attribute_id}`,
                  onValue: (next) => updateVariantValue(snapshot, onChange, member.variationKey, attribute.attribute_id, next) })}
                <small className="publish-attributes__source">{sourceName(source, Boolean(value))}</small>
                {(arrayOfStrings(record(snapshot.reviewRequiredVariantAttributes)[member.variantKey])
                  .includes(attribute.attribute_id)
                  || arrayOfStrings(record(snapshot.reviewRequiredVariantAttributes)[member.variationKey]).includes(attribute.attribute_id))
                  && <small className="publish-attributes__missing">建议值待人工核对</small>}
                {!value && <small className={attribute.required === true || attribute.conditional_required === true ? "publish-attributes__missing" : "publish-attributes__optional"}>{unfilledLabel(attribute)}</small>}
              </td>;
            })}</tr>)}
          </tbody></table></div>
      </div>}
      {allStoredVariantValues.length > 0 && <UnknownValues title="SKU 级原值" rows={allStoredVariantValues.map((item) => [`${item.memberId} · ${item.id}`, item.value])}
        onResolve={(row) => { const item = allStoredVariantValues[row]; if (item) removeVariantUnknown(item.memberId, item.id); }} disabled={disabled} />}
    </>}
  </section>;
}

function AttributeGroup({ title, instanceId, attributes, channel, values, sources, reviewRequired, disabled, onValue }: {
  instanceId: string;
  title: string; attributes: ChannelAttribute[]; channel: string; values: Record<string, string>; sources: Record<string, string>;
  reviewRequired: string[];
  disabled: boolean; onValue: (id: string, value: string) => void;
}) {
  const missingRequired = attributes.filter((attribute) => attribute.required === true && !values[attribute.attribute_id]);
  return <section className="publish-attributes__group" aria-label={title}>
    <h4>{title}</h4>
    {missingRequired.length > 0 && <section aria-label="必填属性待复核">
      <h5>必填属性待复核</h5>
      <ul>{missingRequired.map((attribute) => <li key={attribute.attribute_id}>
        <strong>{attributeDisplayName(attribute)}：</strong>{missingRequiredReason(sources[attribute.attribute_id])}
      </li>)}</ul>
    </section>}
    {attributes.length === 0 && <p className="publish-attributes__state">当前类目没有可编辑的商品级属性。</p>}
    <div className="publish-attributes__fields">{attributes.map((attribute) => {
      const value = values[attribute.attribute_id] ?? "";
      const label = attributeDisplayName(attribute);
      return <div className="publish-attributes__field" key={attribute.attribute_id} tabIndex={-1} aria-label={`${label} 属性`} data-publish-attribute={attribute.attribute_id} data-publish-variant="">
        <label><span>{label}</span><em>{requirementLabel(attribute)}</em>
          {valueControl({ attribute, channel, value, disabled: disabled || attribute.read_only === true, label,
            idScope: `${instanceId}-product-${attribute.attribute_id}`, onValue: (next) => onValue(attribute.attribute_id, next) })}
        </label>
        <small className="publish-attributes__source">{sourceName(sources[attribute.attribute_id], Boolean(value))}</small>
        {reviewRequired.includes(attribute.attribute_id)
          && <small className="publish-attributes__missing">建议值待人工核对</small>}
        {!value && <small className={attribute.required === true || attribute.conditional_required === true ? "publish-attributes__missing" : "publish-attributes__optional"}>{unfilledLabel(attribute)}</small>}
        {!value && attribute.required === true && <small className="publish-attributes__missing">{missingRequiredReason(sources[attribute.attribute_id])}</small>}
      </div>;
    })}</div>
  </section>;
}

function UnknownValues({ title, rows, onResolve, disabled = false }: { title: string; rows: Array<[string, string]>; onResolve: (index: number) => void; disabled?: boolean }) {
  return <section className="publish-attributes__unknown" aria-label={title}>
    <h4>{title} · 原值待核对</h4>
    <ul>{rows.map(([id, value], index) => <li key={id}><code>{id}</code><span>{value}</span><strong>原值待核对</strong>
      <button type="button" disabled={disabled} onClick={() => onResolve(index)}>确认移除当前无法核验的旧值</button></li>)}</ul>
  </section>;
}
