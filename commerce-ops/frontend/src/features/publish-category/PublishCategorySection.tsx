import { useEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { ApiError, apiRequest } from "../../shared/api/client";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import "./publishCategory.css";
import { MercadoCategoryBrowser } from "./MercadoCategoryBrowser";

const id = z.string().min(1);
const pathNode = z.object({ id: z.string().optional(), name: z.string() }).passthrough();
const candidateSchema = z.object({
  category_id: id, name: z.string().optional(), family_id: id.optional(), family_name: z.string().optional(),
  category_name: z.string().optional(), official_path: z.string().optional(), path_status: z.string().optional(),
  path: z.string().optional(), path_from_root: z.array(pathNode).optional(), source_search_terms: z.array(z.string()).optional(),
  is_selectable: z.boolean().optional(),
}).passthrough();
const attributeSchema = z.object({
  attribute_id: id, allow_variations: z.boolean().optional(), read_only: z.boolean().optional(),
  required: z.boolean().nullable().optional(), hierarchy: z.string().nullable().optional(), name: z.string().optional(),
  value_type: z.string().nullable().optional(), domain: z.array(z.string()).nullable().optional(),
}).passthrough();
const recommendationSchema = z.object({
  recommended_category_id: id.nullable().optional(), recommended_family_id: id.nullable().optional(),
  reason: z.string().optional(), uncertainties: z.array(z.string()).optional(),
}).passthrough();
const searchResultSchema = z.object({ search_term: z.string(), candidates: z.array(candidateSchema), searched_at: z.string() }).passthrough();
const recommendationResultSchema = z.object({
  source_revision_id: id, candidates: z.array(candidateSchema), recommendation: recommendationSchema,
}).passthrough();
const parisTreeSchema = z.object({ family_id: id, categories: z.array(candidateSchema), retrieved_at: z.string() }).passthrough();
const pricingOptionSchema = z.object({ id, name: z.string(), channel_id: z.string().optional(), channel_name: z.string().optional(), channel_url: z.string().optional() }).passthrough();
const pricingResultSchema = z.object({
  stores: z.array(pricingOptionSchema), price_types: z.array(pricingOptionSchema), retrieved_at: z.string(),
  category_id: id.optional(), eligible_channel_ids: z.array(id).optional(),
  eligibility_source: z.enum(["category_config", "official_default_paris"]).optional(),
}).passthrough();
const accountCheckSchema = z.object({
  account: z.object({ channel_account_key: id,
    check: z.object({ publishing_model: z.enum(["legacy", "user_product"]).nullable() }).passthrough(),
  }).passthrough(),
}).passthrough();

type Candidate = z.infer<typeof candidateSchema>;
type Attribute = z.infer<typeof attributeSchema>;
type Recommendation = z.infer<typeof recommendationSchema>;
type CategoryValue = { category_id: string; name: string };
type ParisValue = { category_id: string; name: string; path: string };
type Pricing = z.infer<typeof pricingResultSchema>;
type Store = { id: string; name: string; channel_id?: string };
type PendingSelection = {
  family: CategoryValue; leaf?: ParisValue; attrs: Attribute[]; variantAttrs: Attribute[]; pricing?: Pricing;
  candidate: Candidate; publishingModel?: "legacy" | "user_product"; approvedFingerprint?: string;
};
type CategoryPatch = Partial<Pick<PublishDraftSnapshot,
  "category" | "parisClassification" | "categoryAttributes" | "attributeSources" | "variationAttributes"
  | "variationAttributeSources" | "variationDims" | "parisDescriptionAttributeId" | "parisPricing">>;

export interface PublishCategorySectionProps {
  snapshot: PublishDraftSnapshot;
  onChange: (next: PublishDraftSnapshot) => void;
  channel: string;
  disabled?: boolean;
}

const SEARCH_LIMIT = 120;
const RECOMMENDATION_BATCH_SIZE = 12;
const token = (value: unknown): string => typeof value === "string" ? value : "";
const record = (value: unknown): Record<string, unknown> =>
  value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
const array = <T,>(value: unknown): T[] => Array.isArray(value) ? value as T[] : [];
const opaque = (value: unknown): value is string => typeof value === "string" && value.trim().length > 0;

async function requestData<T extends z.ZodTypeAny>(path: string, schema: T, options: Parameters<typeof apiRequest>[1] = {}): Promise<z.infer<T>> {
  const response = await apiRequest<unknown>(path, { ...options, schema: z.unknown() });
  const payload = z.object({ data: z.unknown() }).passthrough().parse(response);
  return schema.parse(payload.data);
}
function categorySearchPath(account: string, q: string) {
  return `/api/v1/channel/categories/search?channel_account_key=${encodeURIComponent(account)}&q=${encodeURIComponent(q)}`;
}
function categoryAttributesPath(account: string, category: string) {
  return `/api/v1/channel/categories/${encodeURIComponent(category)}/attributes?channel_account_key=${encodeURIComponent(account)}`;
}
function parisTreePath(account: string, family: string) {
  return `/api/v1/channel/paris/families/${encodeURIComponent(family)}/categories?channel_account_key=${encodeURIComponent(account)}`;
}
function parisVariantPath(account: string, family: string) {
  return `/api/v1/channel/paris/families/${encodeURIComponent(family)}/variant-attributes?channel_account_key=${encodeURIComponent(account)}`;
}
function pricingPath(account: string, category: string) {
  return `/api/v1/channel/paris/pricing-options?channel_account_key=${encodeURIComponent(account)}&category_id=${encodeURIComponent(category)}`;
}
function accountCheckPath(account: string) { return `/api/v1/channel/accounts/${encodeURIComponent(account)}/check`; }
function recommendationPath() { return "/api/v1/channel/ai/category-recommendation"; }
function candidatePath(candidate: Candidate, paris: boolean) {
  if (paris) return candidate.official_path || candidate.path || candidate.category_name || candidate.category_id;
  if (candidate.path_status === "verified" && candidate.path_from_root?.length) {
    return candidate.path_from_root.map((part) => part.name).filter(Boolean).join(" › ");
  }
  return "类目路径暂未取得，请核对后选择";
}
function currentCategory(snapshot: PublishDraftSnapshot): CategoryValue | null {
  const value = record(snapshot.category);
  return opaque(value.category_id) ? { category_id: token(value.category_id), name: token(value.name) } : null;
}
function currentParis(snapshot: PublishDraftSnapshot): ParisValue | null {
  const value = record(snapshot.parisClassification);
  return opaque(value.category_id) ? {
    category_id: token(value.category_id), name: token(value.name), path: token(value.path),
  } : null;
}

function variationAllowed(attr: Attribute, paris: boolean, userProduct: boolean): boolean {
  if (attr.read_only === true) return false;
  if (paris) return attr.allow_variations !== false;
  return userProduct
    ? ["CHILD_PK", "CHILD_DEPENDENT", "ITEM"].includes(attr.hierarchy || "")
      || (!attr.hierarchy && attr.allow_variations === true)
    : attr.allow_variations === true;
}

function compatiblePatch(snapshot: PublishDraftSnapshot, family: CategoryValue, leaf: ParisValue | undefined,
  attrs: Attribute[], variantAttrs: Attribute[], paris: boolean, userProduct: boolean): CategoryPatch {
  const categoryIds = new Set(attrs.filter((attr) => !(userProduct && variationAllowed(attr, false, true)))
    .map((attr) => attr.attribute_id));
  const variationSchema = paris ? variantAttrs : attrs;
  const knownVariationIds = new Set(variationSchema.map((attr) => attr.attribute_id));
  const variationIds = new Set(variationSchema
    .filter((attr) => variationAllowed(attr, paris, userProduct)).map((attr) => attr.attribute_id));
  const keepMap = (value: unknown, allowed: Set<string>, keepUnknown = false) => Object.fromEntries(
    Object.entries(record(value)).filter(([key]) => allowed.has(key) || (keepUnknown && !knownVariationIds.has(key))),
  );
  const keepNested = (value: unknown) => Object.fromEntries(Object.entries(record(value)).map(([sku, fields]) => [
    sku, keepMap(fields, variationIds, true),
  ]));
  const oldDims = array<unknown>(snapshot.variationDims).filter(opaque);
  // Unknown legacy dimensions are retained for explicit review; known disallowed dimensions are removed.
  const requiredParisDims = paris ? variationSchema.filter((attr) => attr.required === true && variationAllowed(attr, true, false)).map((attr) => attr.attribute_id) : [];
  const dimensions = [...new Set([...oldDims.filter((id) => variationIds.has(id) || !knownVariationIds.has(id)), ...requiredParisDims])];
  return {
    category: family,
    parisClassification: leaf ?? null,
    categoryAttributes: keepMap(snapshot.categoryAttributes, categoryIds),
    attributeSources: keepMap(snapshot.attributeSources, categoryIds),
    variationAttributes: keepNested(snapshot.variationAttributes),
    variationAttributeSources: keepNested(snapshot.variationAttributeSources),
    variationDims: dimensions,
    parisDescriptionAttributeId: paris && opaque(snapshot.parisDescriptionAttributeId)
      && attrs.some((attr) => attr.attribute_id === snapshot.parisDescriptionAttributeId && attr.read_only !== true
        && ["text", "string", "textarea", "richtext", "rich_text"].includes((attr.value_type || "").toLowerCase())
        && attr.domain == null) ? snapshot.parisDescriptionAttributeId : "",
  };
}

function mergeCandidates(results: Array<{ candidates: Candidate[] }>, paris: boolean): Candidate[] {
  const byKey = new Map<string, Candidate>();
  for (const result of results) for (const candidate of result.candidates) {
    const key = paris ? `${candidate.family_id || ""}\u0000${candidate.category_id}` : candidate.category_id;
    const previous = byKey.get(key);
    if (!previous) { byKey.set(key, { ...candidate, source_search_terms: [...new Set(candidate.source_search_terms || [])] }); continue; }
    previous.source_search_terms = [...new Set([...(previous.source_search_terms || []), ...(candidate.source_search_terms || [])])];
  }
  return [...byKey.values()].slice(0, SEARCH_LIMIT);
}

function normalizePrice(pricing: Pricing, categoryId: string, prior: Record<string, unknown>) {
  if (pricing.category_id !== categoryId || !pricing.eligible_channel_ids) throw new Error("站点资格与当前 Paris 具体类目不匹配。");
  const channels = new Set(pricing.eligible_channel_ids);
  const stores: Store[] = pricing.stores.filter((store) => store.channel_id && channels.has(store.channel_id))
    .map(({ id: storeId, name, channel_id }) => ({ id: storeId, name, channel_id }));
  const eligible = stores.map((store) => store.id);
  const priorIds = array<string>(prior.selectedStorePriceIds).filter((storeId) => eligible.includes(storeId));
  if (!priorIds.length && eligible.includes(token(prior.storePriceId))) priorIds.push(token(prior.storePriceId));
  const normalizeName = (value: string) => value.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  const defaults = stores.filter((store) => ["paris ecommers", "easy cl ecommerce"].includes(normalizeName(store.name))).map((store) => store.id);
  const initialized = prior.siteSelectionInitialized === true;
  const selectedStorePriceIds = priorIds.length ? priorIds : initialized ? [] : defaults;
  const priceTypes = pricing.price_types;
  const priorTypeId = token(prior.priceTypeId);
  const priceTypeId = priceTypes.some((row) => row.id === priorTypeId) ? priorTypeId
    : priceTypes.find((row) => normalizeName(row.name) === "precio")?.id || "";
  return {
    stores, eligible,
    patch: {
      ...prior, selectedStorePriceIds,
      storePriceId: selectedStorePriceIds.includes(token(prior.storePriceId)) ? prior.storePriceId : selectedStorePriceIds[0] || "",
      priceTypeId, siteSelectionInitialized: true,
      samePrice: typeof prior.samePrice === "boolean" ? prior.samePrice : true,
    },
  };
}

function CategorySection({ snapshot, onChange, channel, disabled = false }: PublishCategorySectionProps) {
  const paris = channel === "paris";
  const account = token(snapshot.accountKey);
  const product = token(snapshot.productKey);
  const revision = token(snapshot.revisionId);
  const contextKey = `${channel}\u0000${account}\u0000${product}\u0000${revision}`;
  const requestSeq = useRef(0);
  const pricingSeq = useRef(0);
  const pricingLoadedKey = useRef("");
  const abortRef = useRef<AbortController | null>(null);
  const pricingAbortRef = useRef<AbortController | null>(null);
  const latestSnapshotRef = useRef(snapshot);
  const disabledRef = useRef(disabled);
  const [query, setQuery] = useState(token(snapshot.title).slice(0, 200));
  const [extraTerms, setExtraTerms] = useState("");
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [searchedAt, setSearchedAt] = useState("");
  const [recommendation, setRecommendation] = useState<Recommendation | null>(null);
  const [recommendedCandidate, setRecommendedCandidate] = useState<Candidate | null>(null);
  const [status, setStatus] = useState("");
  const [familyQuery, setFamilyQuery] = useState("");
  const [tree, setTree] = useState<Candidate[]>([]);
  const [treeStatus, setTreeStatus] = useState<"idle" | "loading" | "error" | "ready">("idle");
  const [treeError, setTreeError] = useState("");
  const [pending, setPending] = useState<Candidate | null>(null);
  const [pendingLeaf, setPendingLeaf] = useState<Candidate | null>(null);
  const [applying, setApplying] = useState(false);
  const [selected, setSelected] = useState<Candidate | null>(null);
  const [pendingSelection, setPendingSelection] = useState<PendingSelection | null>(null);
  const [pricingStores, setPricingStores] = useState<Store[]>([]);
  const [eligibleStoreIds, setEligibleStoreIds] = useState<string[]>([]);
  const [pricingCategoryFor, setPricingCategoryFor] = useState("");
  const [pricingStatus, setPricingStatus] = useState("");
  const [pricingError, setPricingError] = useState("");
  const [priceTypes, setPriceTypes] = useState<Pricing["price_types"]>([]);

  useEffect(() => { latestSnapshotRef.current = snapshot; }, [snapshot]);
  useEffect(() => { disabledRef.current = disabled; }, [disabled]);
  useEffect(() => () => { abortRef.current?.abort(); pricingAbortRef.current?.abort(); }, []);
  const commit = (patch: CategoryPatch) => {
    if (disabledRef.current) return;
    const next = { ...latestSnapshotRef.current, ...patch } as PublishDraftSnapshot;
    latestSnapshotRef.current = next;
    onChange(next);
  };

  const selectedFamily = currentCategory(snapshot);
  const selectedLeaf = currentParis(snapshot);
  const pricingCurrent = Boolean(selectedLeaf && pricingCategoryFor === selectedLeaf.category_id);
  const families = useMemo(() => {
    const byId = new Map<string, Candidate>();
    for (const candidate of candidates) {
      // Paris recommendations identify selectable leaves by the family + leaf pair.
      const key = paris ? `${candidate.family_id || candidate.category_id}\u0000${candidate.category_id}` : candidate.category_id;
      if (opaque(candidate.category_id) && !byId.has(key)) byId.set(key, candidate);
    }
    return [...byId.values()];
  }, [candidates, paris]);
  const filteredFamilies = useMemo(() => families.filter((item) =>
    `${item.family_name || item.name || item.category_id}`.toLocaleLowerCase().includes(familyQuery.trim().toLocaleLowerCase())), [families, familyQuery]);

  const stillCurrent = (seq: number, context: string) => seq === requestSeq.current && context === contextKey && !abortRef.current?.signal.aborted;
  const beginRequest = () => {
    abortRef.current?.abort();
    const controller = new AbortController(); abortRef.current = controller;
    return { controller, seq: ++requestSeq.current, context: contextKey };
  };
  const search = async () => {
    if (disabled || !account || !query.trim()) { setError(!account ? "请先选择渠道账号。" : "请输入类目搜索词。"); return; }
    const request = beginRequest(); setLoading(true); setError(""); setStatus(""); setCandidates([]); setRecommendation(null); setRecommendedCandidate(null);
    try {
      const data = await requestData(categorySearchPath(account, query.trim()), searchResultSchema, { signal: request.controller.signal });
      if (!stillCurrent(request.seq, request.context)) return;
      setCandidates(data.candidates.filter((item) => opaque(item.category_id)).slice(0, SEARCH_LIMIT));
      setSearchedAt(data.searched_at);
      setStatus(data.candidates.length ? "官方候选已读取，请核对完整路径后选择。" : "没有匹配的官方类目，请调整搜索词。");
    } catch (e) {
      if (!request.controller.signal.aborted && stillCurrent(request.seq, request.context)) setError(e instanceof Error ? e.message : "类目查询失败，请稍后重试。");
    } finally { if (stillCurrent(request.seq, request.context)) setLoading(false); }
  };

  const recommend = async () => {
    if (disabled || !account || !product || !revision) { setError("需要账号、商品和当前资料版本才能推荐类目。"); return; }
    const terms = [...new Set([query.trim(), ...extraTerms.split(/\r?\n/).map((item) => item.trim())].filter(Boolean))];
    if (!terms.length || terms.some((item) => item.length > 200)) { setError("请填写搜索词，每个不超过 200 字。"); return; }
    const batches = Array.from({ length: Math.ceil(terms.length / RECOMMENDATION_BATCH_SIZE) }, (_, index) => terms.slice(index * RECOMMENDATION_BATCH_SIZE, (index + 1) * RECOMMENDATION_BATCH_SIZE));
    const request = beginRequest(); setLoading(true); setError(""); setStatus(`正在按当前商品版本分析 ${batches.length} 批关键词…`);
    setCandidates([]); setRecommendation(null); setRecommendedCandidate(null);
    try {
      const results: Array<{ terms: string[]; data?: z.infer<typeof recommendationResultSchema>; error?: unknown }> = [];
      for (const batch of batches) {
        if (!stillCurrent(request.seq, request.context)) return;
        try {
          const data = await requestData(recommendationPath(), recommendationResultSchema, {
            method: "POST", signal: request.controller.signal, idempotencyKey: crypto.randomUUID(),
            body: { channel_account_key: account, product_key: product, source_revision_id: revision, search_terms: batch },
          });
          if (data.source_revision_id !== revision) throw new Error("商品资料版本已变化，推荐结果未应用；请刷新后重新查询。");
          const rec = data.recommendation;
          if (paris && ((rec.recommended_family_id == null) !== (rec.recommended_category_id == null)
            || (rec.recommended_family_id != null && !data.candidates.some((row) => row.family_id === rec.recommended_family_id && row.category_id === rec.recommended_category_id)))) {
            throw new Error("Paris 推荐没有同时返回家族与具体类目，请手动核对官方候选。");
          }
          results.push({ terms: batch, data });
        } catch (batchError) {
          if (!stillCurrent(request.seq, request.context)) return;
          results.push({ terms: batch, error: batchError });
          if (batchError instanceof ApiError && ["unauthorized", "forbidden", "invalid_state"].includes(batchError.code)) break;
        }
      }
      if (!stillCurrent(request.seq, request.context)) return;
      const succeeded = results.filter((row): row is { terms: string[]; data: z.infer<typeof recommendationResultSchema> } => Boolean(row.data));
      const drift = results.find((row) => row.error instanceof ApiError
        && (row.error.reason === "revision_drift" || row.error.code === "invalid_state"));
      if (drift) throw drift.error;
      if (!succeeded.length) throw results.find((row) => row.error)?.error || new Error("类目推荐暂不可用。");
      const mergedCandidates = mergeCandidates(succeeded.map((row) => row.data), paris);
      const recommendations = succeeded.map((row) => row.data.recommendation);
      const first = recommendations[0]!;
      const agree = results.length === batches.length && results.every((row) => Boolean(row.data))
        && recommendations.every((row) => row.recommended_category_id === first.recommended_category_id
          && (!paris || row.recommended_family_id === first.recommended_family_id));
      const rec: Recommendation = { ...first, reason: [...new Set(recommendations.map((item) => item.reason).filter(Boolean))].join("；") };
      const match = agree && first.recommended_category_id ? mergedCandidates.find((candidate) => paris
        ? candidate.family_id === first.recommended_family_id && candidate.category_id === first.recommended_category_id
        : candidate.category_id === first.recommended_category_id) ?? null : null;
      setCandidates(mergedCandidates); setRecommendation(rec); setRecommendedCandidate(match);
      const failed = results.filter((row) => !row.data).length;
      setStatus(failed ? `已成功 ${succeeded.length} / ${batches.length} 批；部分结果不可用，请手动核对官方候选。`
        : !agree ? `已汇总 ${batches.length} 批关键词，但推荐不一致；请核对候选并自行选择。`
          : match ? `已按 ${batches.length} 批关键词取得一致推荐；推荐仅供参考，请明确确认。` : rec.reason || "所有批次均未取得可靠推荐，请人工核对候选。");
    } catch (e) {
      if (!request.controller.signal.aborted && stillCurrent(request.seq, request.context)) {
        setCandidates([]); setRecommendation(null); setRecommendedCandidate(null);
        setStatus("本次推荐未取得可用候选；当前已确认类目保持不变，可重试或手动搜索。");
        setError(e instanceof ApiError && e.code === "invalid_state"
          ? "商品资料版本或当前状态已变化，未应用推荐。请刷新资料后重新分析。" : e instanceof Error ? e.message : "类目推荐暂不可用。");
      }
    } finally { if (stillCurrent(request.seq, request.context)) setLoading(false); }
  };

  const loadPricing = (categoryId: string, signal: AbortSignal) =>
    requestData(pricingPath(account, categoryId), pricingResultSchema, { signal });

  useEffect(() => {
    if (!paris || !selectedLeaf || !account) { pricingAbortRef.current?.abort(); return; }
    const loadedKey = `${account}\u0000${selectedLeaf.category_id}`;
    if (pricingLoadedKey.current === loadedKey) return;
    const controller = new AbortController(); pricingAbortRef.current?.abort(); pricingAbortRef.current = controller;
    const seq = ++pricingSeq.current; const categoryId = selectedLeaf.category_id; const context = contextKey;
    void loadPricing(categoryId, controller.signal).then((data) => {
      if (seq !== pricingSeq.current || context !== contextKey || controller.signal.aborted
        || currentParis(latestSnapshotRef.current)?.category_id !== categoryId) return;
      const result = { ...normalizePrice(data, categoryId, record(latestSnapshotRef.current.parisPricing)), priceTypes: data.price_types };
      setPricingStores(result.stores); setEligibleStoreIds(result.eligible); setPriceTypes(result.priceTypes); setPricingError("");
      setPricingCategoryFor(categoryId);
      setPricingStatus(result.eligible.length ? `已核对 ${result.eligible.length} 个可发布站点。` : "当前具体类目没有可发布站点。");
      if (!disabledRef.current && JSON.stringify(record(latestSnapshotRef.current).parisPricing) !== JSON.stringify(result.patch)) {
        commit({ parisPricing: result.patch });
        pricingLoadedKey.current = loadedKey;
      }
    }).catch((e: unknown) => {
      if (seq === pricingSeq.current && !controller.signal.aborted) { setPricingCategoryFor(categoryId); setPricingStatus(""); setPricingError(e instanceof Error ? e.message : "Paris 站点资格读取失败。"); }
    });
    return () => controller.abort();
  // A selected leaf change is the only eligibility key; snapshot edits do not restart the request.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [paris, account, selectedLeaf?.category_id, contextKey, disabled]);

  const loadParisTree = async (family: Candidate, seq: number, context: string, signal: AbortSignal) => {
    const familyId = family.family_id || family.category_id;
    const data = await requestData(parisTreePath(account, familyId), parisTreeSchema, { signal });
    if (!stillCurrent(seq, context)) return [];
    if (data.family_id !== familyId) throw new Error("Paris 官方类目树与所选家族不匹配。");
    const leaves = data.categories.filter((item) => item.is_selectable === true && opaque(item.category_id));
    setTree(leaves); setTreeStatus("ready"); return leaves;
  };

  const categoryInputFingerprint = (value: PublishDraftSnapshot) => JSON.stringify({
    categoryAttributes: value.categoryAttributes, attributeSources: value.attributeSources,
    variationAttributes: value.variationAttributes, variationAttributeSources: value.variationAttributeSources,
    variationDims: value.variationDims,
  });
  const selectionPatchFor = (selection: PendingSelection, base: PublishDraftSnapshot): CategoryPatch => {
    const patch = compatiblePatch(base, selection.family, selection.leaf, selection.attrs, selection.variantAttrs,
      paris, selection.publishingModel === "user_product");
    if (paris && selection.leaf) {
      patch.parisPricing = selection.pricing
        ? normalizePrice(selection.pricing, selection.leaf.category_id, record(base.parisPricing)).patch
        : { ...record(base.parisPricing), selectedStorePriceIds: [], storePriceId: "", siteSelectionInitialized: false };
    }
    return patch;
  };
  const attributeValueCount = (value: PublishDraftSnapshot) => Object.keys(record(value.categoryAttributes)).length
    + Object.values(record(value.variationAttributes)).reduce<number>((sum, fields) => sum + Object.keys(record(fields)).length, 0);
  const applySelectionIntent = (selection: PendingSelection) => {
    if (disabledRef.current) return;
    const base = latestSnapshotRef.current;
    const fingerprint = categoryInputFingerprint(base);
    const patch = selectionPatchFor(selection, base);
    const next = { ...base, ...patch } as PublishDraftSnapshot;
    const removesValues = attributeValueCount(next) < attributeValueCount(base);
    if (selection.approvedFingerprint !== undefined && selection.approvedFingerprint !== fingerprint) {
      setPendingSelection({ ...selection, approvedFingerprint: fingerprint });
      setStatus("等待确认期间属性填写发生变化，已按最新草稿重新核对；请再次确认移除不兼容键。");
      return;
    }
    if (removesValues && selection.approvedFingerprint === undefined) {
      setPendingSelection({ ...selection, approvedFingerprint: fingerprint });
      setStatus(`新官方 Schema 中有 ${attributeValueCount(base) - attributeValueCount(next)} 个已知不兼容属性键；未知旧键会保留待核对。`);
      return;
    }
    commit(patch); setSelected(selection.candidate); setPendingSelection(null); setPending(null); setPendingLeaf(null);
    setStatus("类目已写入草稿。保留字段仍需按新官方 Schema 复核，保存只更新草稿。");
  };

  const finishSelection = async (candidate: Candidate, leaf: Candidate | undefined, request: ReturnType<typeof beginRequest>, leaves: Candidate[]) => {
    const familyId = paris ? candidate.family_id || candidate.category_id : candidate.category_id;
    if (!opaque(familyId)) throw new Error("官方类目标识无效。");
    const schema = await requestData(categoryAttributesPath(account, familyId), z.object({ category_id: id, attributes: z.array(attributeSchema) }).passthrough(), { signal: request.controller.signal });
    if (!stillCurrent(request.seq, request.context) || schema.category_id !== familyId) throw new Error("官方属性 Schema 与所选类目不匹配。");
    let variantAttrs: Attribute[] = [];
    if (paris) {
      if (!leaf || !leaves.some((item) => item.category_id === leaf.category_id && item.is_selectable === true)) throw new Error("请先从所选家族的官方可发布具体类目中选择一项。");
      const variant = await requestData(parisVariantPath(account, familyId), z.object({ category_id: id, attributes: z.array(attributeSchema) }).passthrough(), { signal: request.controller.signal });
      if (!stillCurrent(request.seq, request.context) || variant.category_id !== familyId) throw new Error("Paris 变体属性 Schema 与所选家族不匹配。");
      variantAttrs = variant.attributes;
    }
    let publishingModel: "legacy" | "user_product" | undefined;
    if (!paris) {
      const checked = await requestData(accountCheckPath(account), accountCheckSchema, { signal: request.controller.signal });
      if (!stillCurrent(request.seq, request.context) || checked.account.channel_account_key !== account
        || !checked.account.check.publishing_model) throw new Error("渠道账号发布模式尚未确认，未迁移已有变体属性；请重新检查账号后重试。");
      publishingModel = checked.account.check.publishing_model;
    }
    let pricingData: Pricing | undefined;
    if (paris && leaf) {
      setPricingStatus("正在核对当前 Paris 具体类目的站点资格…"); setPricingError("");
      try {
        pricingData = await loadPricing(leaf.category_id, request.controller.signal);
        if (!stillCurrent(request.seq, request.context)) return;
        const pricing = { ...normalizePrice(pricingData, leaf.category_id, record(latestSnapshotRef.current.parisPricing)), priceTypes: pricingData.price_types };
        setPricingStores(pricing.stores); setEligibleStoreIds(pricing.eligible); setPriceTypes(pricing.priceTypes);
        setPricingCategoryFor(leaf.category_id); pricingLoadedKey.current = `${account}\u0000${leaf.category_id}`;
        setPricingStatus(pricing.eligible.length ? `已核对 ${pricing.eligible.length} 个可发布站点。` : "当前具体类目没有可发布站点。");
      } catch (e) {
        if (request.controller.signal.aborted || !stillCurrent(request.seq, request.context)) return;
        setPricingStatus(""); setPricingError(e instanceof Error ? e.message : "Paris 站点资格读取失败。");
      }
    }
    if (!stillCurrent(request.seq, request.context)) return;
    const familyValue = { category_id: familyId, name: candidate.family_name || candidate.name || familyId };
    const leafValue = paris && leaf ? { category_id: leaf.category_id, name: leaf.name || leaf.category_name || leaf.category_id, path: leaf.path || leaf.official_path || leaf.name || "" } : undefined;
    const intent: PendingSelection = { family: familyValue, leaf: leafValue, attrs: schema.attributes, variantAttrs,
      pricing: pricingData, candidate, publishingModel };
    if (disabledRef.current) { setStatus("草稿当前为只读状态，类目查询结果未写入。"); return; }
    applySelectionIntent(intent);
  };

  const choose = async (candidate: Candidate, leaf?: Candidate) => {
    if (disabled || applying) return;
    const oldFamily = currentCategory(latestSnapshotRef.current)?.category_id;
    const familyId = paris ? candidate.family_id || candidate.category_id : candidate.category_id;
    const changed = oldFamily !== familyId || (paris && currentParis(latestSnapshotRef.current)?.category_id !== leaf?.category_id);
    if (!changed && !(paris && !leaf)) { setStatus("该官方类目已在当前草稿中。"); return; }
    setPending(candidate); setPendingLeaf(leaf ?? null);
    const request = beginRequest(); setApplying(true);
    try {
      if (paris) {
        setTreeStatus("loading"); setTreeError("");
        const leaves = await loadParisTree(candidate, request.seq, request.context, request.controller.signal);
        if (!stillCurrent(request.seq, request.context)) return;
        if (leaf && !leaves.some((item) => item.category_id === leaf.category_id)) throw new Error("推荐具体类目未能在当前 Paris 官方家族中复核。");
        if (leaf) await finishSelection(candidate, leaf, request, leaves);
        else setStatus("已读取家族的可发布类目，请选择具体类目后确认。");
      } else await finishSelection(candidate, undefined, request, []);
    } catch (e) {
      if (!request.controller.signal.aborted && stillCurrent(request.seq, request.context)) {
        if (paris) { setTreeStatus("error"); setTreeError(e instanceof Error ? e.message : "Paris 类目树读取失败。"); }
        else setError(e instanceof Error ? e.message : "类目应用失败。");
      }
    } finally { if (stillCurrent(request.seq, request.context)) setApplying(false); }
  };

  const selectedLabel = paris
    ? selectedFamily ? `${selectedFamily.name || selectedFamily.category_id}${selectedLeaf ? ` · ${selectedLeaf.path || selectedLeaf.name}` : " · 尚未选择具体类目"}` : "尚未选择类目"
    : selectedFamily ? `${selectedFamily.name || selectedFamily.category_id} · ${selectedFamily.category_id}` : "尚未选择类目";

  return <section className="publish-category card" aria-labelledby="publish-category-title">
    <header><div><p className="plan-eyebrow">发布内容</p><h2 id="publish-category-title">官方类目</h2></div><span className="badge badge-neutral">建议需人工确认</span></header>
    <p className="publish-category-note">搜索和推荐只提供官方候选及参考理由。类目选择会更新本地草稿，渠道是否允许发布仍由服务端检查。</p>
    <p className="publish-category-selected" aria-live="polite"><strong>当前选择</strong><span>{selectedLabel}</span></p>
    {(channel === "mercado" || channel === "mercado_libre") && <MercadoCategoryBrowser key={`${account}\u0000${product}\u0000${revision}`} account={account} disabled={disabled || loading || applying} onChoose={(candidate) => { void choose(candidate); }} />}
    <div className="publish-category-search">
      <label>商品关键词<input value={query} maxLength={200} disabled={disabled} onChange={(event) => { requestSeq.current += 1; abortRef.current?.abort(); setLoading(false); setQuery(event.target.value); }} /></label>
      <button type="button" disabled={disabled || loading} onClick={() => void search()}>搜索官方候选</button>
      <button className="button-primary" type="button" disabled={disabled || loading || !product || !revision} onClick={() => void recommend()}>分析推荐类目</button>
    </div>
    <label className="publish-category-terms">补充搜索词（每行一个）<textarea rows={2} maxLength={4096} value={extraTerms} disabled={disabled || loading} onChange={(event) => setExtraTerms(event.target.value)} /></label>
    {loading && <p role="status" className="publish-category-state">正在读取官方类目或按当前 Revision 分析推荐…</p>}
    {status && <p role="status" className="publish-category-state">{status}</p>}
    {error && <p role="alert" className="publish-category-error">{error}</p>}
    {pendingSelection && <div role="alert" className="publish-category-error">
      <p>新官方 Schema 中已知不兼容的属性键将移除；确认时会按最新草稿重新过滤，期间新增或修改的属性需再次核对。</p>
      <button type="button" disabled={disabled} onClick={() => applySelectionIntent(pendingSelection)}>应用并移除不兼容属性</button>
      <button type="button" disabled={disabled} onClick={() => setPendingSelection(null)}>保留当前类目</button>
    </div>}
    {recommendation && <div className="publish-category-recommendation">
      <h3>推荐结果</h3><p>{recommendation.reason || "推荐理由暂不可用，请按官方路径核对。"}</p>
      {recommendedCandidate ? <><p className="publish-category-path">{paris ? `${recommendedCandidate.family_name || "Paris 家族"} · ${candidatePath(recommendedCandidate, true)}` : candidatePath(recommendedCandidate, false)}</p>
        <button type="button" disabled={disabled || loading || applying} onClick={() => void choose(recommendedCandidate, paris ? recommendedCandidate : undefined)}>{paris ? "复核并采用家族与具体类目" : "确认使用此类目"}</button></>
        : <p className="publish-category-state">没有一致且可核对的官方候选，请手动搜索并选择。</p>}
      {recommendation.uncertainties && recommendation.uncertainties.length > 0 && <ul aria-label="推荐待核实事项">{recommendation.uncertainties.slice(0, 8).map((item) => <li key={item}>{item}</li>)}</ul>}
    </div>}
    {families.length > 0 && <div className="publish-category-options" role="group" aria-label={paris ? "官方商品家族候选" : "官方类目候选"}>
      {searchedAt && <p className="publish-category-state">官方查询时间：{searchedAt}</p>}
      {paris && <label>筛选家族<input type="search" value={familyQuery} onChange={(event) => setFamilyQuery(event.target.value)} /></label>}
      <ul>{filteredFamilies.map((candidate) => {
        const familyId = paris ? candidate.family_id || candidate.category_id : candidate.category_id;
        const key = paris ? `${familyId}\u0000${candidate.category_id}` : familyId;
        const isRecommended = candidate === recommendedCandidate;
        return <li key={key}><button type="button" disabled={disabled || loading || applying} aria-pressed={selectedFamily?.category_id === familyId && (!paris || selectedLeaf?.category_id === candidate.category_id)} onClick={() => void choose(candidate, paris && candidate.family_id ? candidate : undefined)}>
          <strong>{paris ? `${candidate.family_name || candidate.name || familyId} · ${candidate.category_name || candidate.name || candidate.category_id}` : candidate.name || familyId}</strong><span>{candidatePath(candidate, paris)}</span>{isRecommended && <em>AI 建议 · 待确认</em>}
          {candidate.source_search_terms?.length ? <small>来源关键词：{candidate.source_search_terms.slice(0, 12).join("、")}</small> : null}
        </button></li>;
      })}</ul>
    </div>}
    {paris && pending && <div className="publish-category-paris" aria-label="Paris 家族与具体类目">
      <h3>Paris 商品家族与具体类目</h3><p>{pending.family_name || pending.name || pending.category_id}</p>
      {treeStatus === "loading" && <p role="status">正在读取此家族的官方具体类目…</p>}
      {treeError && <p role="alert" className="publish-category-error">{treeError}</p>}
      {treeStatus === "ready" && tree.length === 0 && <p className="publish-category-state">此家族当前没有可发布的具体类目。</p>}
      {treeStatus === "ready" && tree.length > 0 && <label>具体类目<select value={pendingLeaf?.category_id || ""} disabled={disabled || applying} onChange={(event) => setPendingLeaf(tree.find((item) => item.category_id === event.target.value) || null)}><option value="">选择可发布具体类目</option>{tree.map((leaf) => <option value={leaf.category_id} key={leaf.category_id}>{leaf.path || leaf.name || leaf.category_id}</option>)}</select></label>}
      {treeStatus === "ready" && <button type="button" disabled={disabled || applying || !pendingLeaf} onClick={() => { if (!pendingLeaf) return; const request = beginRequest(); setApplying(true); void finishSelection(pending, pendingLeaf, request, tree).catch((e: unknown) => { if (stillCurrent(request.seq, request.context)) setError(e instanceof Error ? e.message : "类目应用失败。"); }).finally(() => { if (stillCurrent(request.seq, request.context)) setApplying(false); }); }}>确认家族与具体类目</button>}
      {treeStatus === "error" && <button type="button" disabled={disabled || applying} onClick={() => void choose(pending, pendingLeaf || undefined)}>重试读取官方类目</button>}
    </div>}
    {paris && selectedLeaf && <div className="publish-category-paris" aria-label="Paris 站点资格">
      <h3>可发布站点</h3>{pricingCurrent && pricingStatus ? <p role="status">{pricingStatus}</p> : !pricingCurrent || (!pricingError && eligibleStoreIds.length === 0) ? <p role="status">正在核对当前 Paris 具体类目的站点资格…</p> : null}{pricingCurrent && pricingError && <><p role="alert" className="publish-category-error">{pricingError}</p><button type="button" disabled={disabled} onClick={() => { const categoryId = selectedLeaf.category_id; const controller = new AbortController(); pricingAbortRef.current?.abort(); pricingAbortRef.current = controller; const seq = ++pricingSeq.current; setPricingError(""); setPricingStatus("正在重试读取站点资格…"); void loadPricing(categoryId, controller.signal).then((data) => { if (seq !== pricingSeq.current || controller.signal.aborted || currentParis(latestSnapshotRef.current)?.category_id !== categoryId) return; const result = { ...normalizePrice(data, categoryId, record(latestSnapshotRef.current.parisPricing)), priceTypes: data.price_types }; pricingLoadedKey.current = `${account}\u0000${categoryId}`; setPricingCategoryFor(categoryId); setPricingStores(result.stores); setEligibleStoreIds(result.eligible); setPriceTypes(result.priceTypes); setPricingStatus(`已核对 ${result.eligible.length} 个可发布站点。`); commit({ parisPricing: result.patch }); }).catch((e: unknown) => { if (seq === pricingSeq.current && !controller.signal.aborted) { setPricingCategoryFor(categoryId); setPricingStatus(""); setPricingError(e instanceof Error ? e.message : "Paris 站点资格读取失败。"); } }); }}>重试站点资格</button></>}
      {pricingCurrent && eligibleStoreIds.length > 0 && <>
        <ul>{pricingStores.filter((store) => eligibleStoreIds.includes(store.id)).map((store) => {
          const pricing = record(snapshot.parisPricing); const selectedIds = array<string>(pricing.selectedStorePriceIds); const checked = selectedIds.includes(store.id);
          return <li key={store.id}><label><input type="checkbox" checked={checked} disabled={disabled} onChange={(event) => { const nextIds = event.target.checked ? [...new Set([...selectedIds, store.id])] : selectedIds.filter((item) => item !== store.id); commit({ parisPricing: { ...pricing, selectedStorePriceIds: nextIds, storePriceId: nextIds.includes(token(pricing.storePriceId)) ? pricing.storePriceId : nextIds[0] || "", siteSelectionInitialized: true } }); }} />{store.name}</label></li>;
        })}</ul>
        <label>价格类型<select value={token(record(snapshot.parisPricing).priceTypeId)} disabled={disabled} onChange={(event) => commit({ parisPricing: { ...record(snapshot.parisPricing), priceTypeId: event.target.value } })}><option value="">选择价格类型</option>{priceTypes.map((item) => <option value={item.id} key={item.id}>{item.name}</option>)}</select></label>
        <label><input type="checkbox" checked={record(snapshot.parisPricing).samePrice !== false} disabled={disabled || array<string>(record(snapshot.parisPricing).selectedStorePriceIds).length < 2} onChange={(event) => commit({ parisPricing: { ...record(snapshot.parisPricing), samePrice: event.target.checked } })} />各站点使用相同售价</label>
      </>}
    </div>}
    {selected && <p className="publish-category-state">已确认选择：{paris ? `${selected.family_name || selected.name} · ${currentParis(snapshot)?.path}` : selected.name || selected.category_id}</p>}
  </section>;
}

export function PublishCategorySection(props: PublishCategorySectionProps) {
  const identity = `${props.channel}\u0000${token(props.snapshot.accountKey)}\u0000${token(props.snapshot.productKey)}\u0000${token(props.snapshot.revisionId)}`;
  return <CategorySection key={identity} {...props} />;
}
