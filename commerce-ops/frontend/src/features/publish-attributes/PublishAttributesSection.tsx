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
  internal_sku: z.string().optional(),
  sale_identity: z.string().optional(),
  variant_key: z.string().optional(),
  variant_id: z.string().optional(),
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

function valueControl({
  attribute, channel, value, disabled, label, idScope, onValue,
}: {
  attribute: ChannelAttribute; channel: string; value: string; disabled: boolean; label: string; idScope: string; onValue: (next: string) => void;
}) {
  const domain = attribute.domain ?? undefined;
  const paris = channel.toLowerCase() === "paris";
  if (hasUnavailableParisEnumDomain(attribute, channel)) {
    return <div className="publish-attributes__unavailable-enum">
      <input aria-label={label} value={value} readOnly aria-readonly="true" />
      <small role="note">官方候选未提供，暂不可选择；原值保留待核对。</small>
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

export function PublishAttributesSection({ snapshot, onChange, channel, disabled = false }: Props) {
  const accountKey = text(snapshot.accountKey);
  const productKey = text(snapshot.productKey);
  const category = record(snapshot.category);
  const categoryId = text(category.category_id);
  const paris = channel.toLowerCase() === "paris";
  const instanceId = useId();
  const members = useMemo(() => {
    const raw = Array.isArray(snapshot.selected) ? snapshot.selected : [];
    return raw.map((item) => selectedMemberSchema.parse(item)).map((member, index) => ({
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
  const [retryCount, setRetryCount] = useState(0);
  const requestSequence = useRef(0);
  const snapshotRef = useRef(snapshot);
  const onChangeRef = useRef(onChange);
  const categoryValueCache = useRef<{ context: string; values: Record<string, { value?: string; source?: string }> }>({ context: "", values: {} });
  const revisionId = text(snapshot.revisionId);
  const contextKey = `${channel.toLowerCase()}|${accountKey}|${productKey}|${revisionId}|${categoryId}`;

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
        const currentValues = stringMap(current.categoryAttributes);
        const currentSources = stringMap(current.attributeSources);
        const cache = categoryValueCache.current.context === contextKey ? categoryValueCache.current : { context: contextKey, values: {} };
        for (const id of initializedDimensions) {
          if (Object.prototype.hasOwnProperty.call(currentValues, id)) {
            cache.values[id] = { value: currentValues[id], source: currentSources[id] };
            delete currentValues[id];
            delete currentSources[id];
          }
        }
        categoryValueCache.current = cache;
        const dimsChanged = !hasStoredDimensions || initializedDimensions.length !== storedDimensionIds.length
          || initializedDimensions.some((id) => !storedDimensionIds.includes(id));
        const attributesChanged = Object.keys(currentValues).length !== Object.keys(record(current.categoryAttributes)).length
          || Object.keys(currentSources).length !== Object.keys(record(current.attributeSources)).length;
        if (dimsChanged || attributesChanged) {
          onChangeRef.current({ ...current, variationDims: initializedDimensions, categoryAttributes: currentValues, attributeSources: currentSources });
        }
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || requestSequence.current !== requestId) return;
        setLoadedFor(contextKey);
        setLoadError(error instanceof Error ? error.message : "渠道属性暂时无法读取。");
        setLoadState("error");
      });
    return () => controller.abort();
  }, [accountKey, categoryId, channel, contextKey, paris, retryCount]);

  const storedDimensions = Array.isArray(snapshot.variationDims)
    ? snapshot.variationDims.filter((item): item is string => typeof item === "string") : [];
  const dimensions = (paris ? variantSchema : productSchema).filter((attribute) => isEditableDimension(attribute, channel, publishingModel ?? undefined));
  const activeDimensions = storedDimensions;
  const allProductIds = new Set(productSchema.map((attribute) => attribute.attribute_id));
  const productUnknown = Object.entries(stringMap(snapshot.categoryAttributes)).filter(([id]) => !allProductIds.has(id));
  const allVariantIds = new Set(dimensions.map((attribute) => attribute.attribute_id));
  const allStoredVariantValues = Object.entries(record(snapshot.variationAttributes)).flatMap(([memberId, row]) =>
    Object.entries(stringMap(row)).filter(([id]) => !allVariantIds.has(id)).map(([id, value]) => ({ memberId, id, value })));

  const toggleDimension = (id: string, checked: boolean) => {
    const next = checked ? [...new Set([...activeDimensions, id])] : activeDimensions.filter((value) => value !== id);
    const attributes = stringMap(snapshot.categoryAttributes);
    const sources = stringMap(snapshot.attributeSources);
    const cache = categoryValueCache.current.context === contextKey ? categoryValueCache.current : { context: contextKey, values: {} };
    const cachedValues = { ...cache.values };
    if (checked) {
      if (Object.prototype.hasOwnProperty.call(attributes, id) || Object.prototype.hasOwnProperty.call(sources, id)) {
        cachedValues[id] = { value: attributes[id], source: sources[id] };
      }
      delete attributes[id];
      delete sources[id];
    } else {
      const cached = cachedValues[id];
      if (cached?.value !== undefined) attributes[id] = cached.value;
      if (cached?.source !== undefined) sources[id] = cached.source;
      delete cachedValues[id];
    }
    categoryValueCache.current = { context: contextKey, values: cachedValues };
    onChange({ ...snapshot, variationDims: next, categoryAttributes: attributes, attributeSources: sources });
  };
  const visibleLoadState: LoadState = !accountKey || !categoryId ? "idle"
    : loadedFor === contextKey ? loadState : "loading";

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
      {productUnknown.length > 0 && <UnknownValues title="商品级原值" rows={productUnknown.map(([id, value]) => [id, value])} />}
      {dimensions.length > 0 && <fieldset className="publish-attributes__dimensions" disabled={disabled}>
        <legend>SKU 变体维度</legend>
        <p>勾选后按每个已选 SKU 编辑；取消勾选会暂时收起输入，原值仍保留在草稿中。</p>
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
              return <td key={attribute.attribute_id}>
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
      {allStoredVariantValues.length > 0 && <UnknownValues title="SKU 级原值" rows={allStoredVariantValues.map((item) => [`${item.memberId} · ${item.id}`, item.value])} />}
    </>}
  </section>;
}

function AttributeGroup({ title, instanceId, attributes, channel, values, sources, reviewRequired, disabled, onValue }: {
  instanceId: string;
  title: string; attributes: ChannelAttribute[]; channel: string; values: Record<string, string>; sources: Record<string, string>;
  reviewRequired: string[];
  disabled: boolean; onValue: (id: string, value: string) => void;
}) {
  return <section className="publish-attributes__group" aria-label={title}>
    <h4>{title}</h4>
    {attributes.length === 0 && <p className="publish-attributes__state">当前类目没有可编辑的商品级属性。</p>}
    <div className="publish-attributes__fields">{attributes.map((attribute) => {
      const value = values[attribute.attribute_id] ?? "";
      const label = attributeDisplayName(attribute);
      return <div className="publish-attributes__field" key={attribute.attribute_id}>
        <label><span>{label}</span><em>{requirementLabel(attribute)}</em>
          {valueControl({ attribute, channel, value, disabled: disabled || attribute.read_only === true, label,
            idScope: `${instanceId}-product-${attribute.attribute_id}`, onValue: (next) => onValue(attribute.attribute_id, next) })}
        </label>
        <small className="publish-attributes__source">{sourceName(sources[attribute.attribute_id], Boolean(value))}</small>
        {reviewRequired.includes(attribute.attribute_id)
          && <small className="publish-attributes__missing">建议值待人工核对</small>}
        {!value && <small className={attribute.required === true || attribute.conditional_required === true ? "publish-attributes__missing" : "publish-attributes__optional"}>{unfilledLabel(attribute)}</small>}
      </div>;
    })}</div>
  </section>;
}

function UnknownValues({ title, rows }: { title: string; rows: Array<[string, string]> }) {
  return <section className="publish-attributes__unknown" aria-label={title}>
    <h4>{title} · 原值待核对</h4>
    <ul>{rows.map(([id, value]) => <li key={id}><code>{id}</code><span>{value}</span><strong>原值待核对</strong></li>)}</ul>
  </section>;
}
