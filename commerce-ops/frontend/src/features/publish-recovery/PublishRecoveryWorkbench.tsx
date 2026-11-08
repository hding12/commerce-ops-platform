import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import "../publish-draft/publishPresentation.css";
import { ApiError } from "../../shared/api/client";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import { PublishSubmitSection } from "../publish-submit/PublishSubmitSection";
import { getRecoveryPreview, updatePlan } from "../publish-submit/submitApi";
import {
  getRecoveryPlan, loadParisRecoveryFamily, loadParisRecoveryPricingOptions, loadParisRecoveryProductSchema, loadParisRecoveryVariantSchema,
  searchParisRecoveryCandidates, type ParisRecoveryCandidate, type RecoveryPlanData,
} from "./recoveryApi";
import "./publishRecovery.css";

export type PublishRecoveryWorkbenchProps = { planId: string };
type WorkState = "loading" | "ready" | "error";
type PricingState = "idle" | "loading" | "ready" | "error";
type EligibleStore = { id: string; name: string; channel_id: string };
type EligiblePriceType = { id: string; name: string };
type SavedOperation = { actor: string; planId: string; key: string; body: Record<string, unknown>; candidate: ParisRecoveryCandidate; baseUpdatedAt: string };
function meta(name: string, fallback = ""): string { return document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content.trim() || fallback; }
function object(value: unknown): Record<string, unknown> { return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {}; }
function token(value: unknown): string { return typeof value === "string" ? value : ""; }
function normalizeName(value: string): string { return value.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim(); }
function storageKey(actor: string, planId: string): string { return `commerce-ops:publish-recovery-workbench:v1:${encodeURIComponent(actor)}:${encodeURIComponent(planId)}`; }
function recoverOperation(actor: string, planId: string): SavedOperation | null {
  try {
    const parsed = object(JSON.parse(sessionStorage.getItem(storageKey(actor, planId)) || "null"));
    if (parsed.actor !== actor || parsed.planId !== planId || typeof parsed.key !== "string" || !parsed.body || typeof parsed.body !== "object") return null;
    const candidate = object(parsed.candidate);
    if (typeof candidate.family_id !== "string" || typeof candidate.category_id !== "string" || typeof candidate.official_path !== "string") return null;
    return typeof parsed.baseUpdatedAt === "string" ? parsed as unknown as SavedOperation : null;
  } catch { return null; }
}
function schemaMap(schema: Array<Record<string, unknown>>): Map<string, Record<string, unknown>> {
  const result = new Map<string, Record<string, unknown>>();
  for (const item of schema) { const id = token(item.attribute_id); if (id) result.set(id, item); }
  return result;
}
function migrateValues(before: Array<Record<string, unknown>>, after: Array<Record<string, unknown>>, values: unknown): Record<string, string> {
  const oldById = schemaMap(before); const newById = schemaMap(after); const result: Record<string, string> = {};
  for (const [id, raw] of Object.entries(object(values))) {
    const old = oldById.get(id); const next = newById.get(id);
    const type = token(old?.value_type ?? old?.type);
    if (!old || !next || old.read_only === true || next.read_only === true || !type || type !== token(next.value_type ?? next.type)
      || typeof raw !== "string" || !raw.trim()) continue;
    if (Array.isArray(next.domain) && (!next.domain.every((entry: unknown) => typeof entry === "string") || !next.domain.includes(raw))) continue;
    result[id] = raw;
  }
  return result;
}
function snapshotOf(data: RecoveryPlanData): PublishDraftSnapshot {
  const plan = data.plan; const content = object(plan.content); const classification = object(content.paris_classification);
  const pricing = object(content.paris_pricing);
  const selectedStorePriceIds = [...new Set([token(pricing.store_price_id), ...(Array.isArray(pricing.additional_store_price_ids) ? pricing.additional_store_price_ids.filter((id): id is string => typeof id === "string") : [])].filter(Boolean))];
  const priceOverrides = object(pricing.price_overrides);
  const selected = Array.isArray(plan.members) ? plan.members.map((value) => {
    const member = object(value);
    return { ...member, price: String(member.price_clp ?? ""), qty: String(member.publish_quantity ?? ""), units: String(member.units_per_sale ?? "") };
  }) : [];
  return {
    version: 1, accountKey: token(plan.channel_account_key), productKey: token(plan.product_key),
    revisionId: token(plan.source_revision_id), sourceRevisionId: token(plan.source_revision_id),
    modeValue: token(plan.listing_mode), categoryId: token(content.category_id),
    category: { category_id: token(content.category_id), name: "" },
    parisClassification: classification,
    parisPricing: { storePriceId: token(pricing.store_price_id), priceTypeId: token(pricing.price_type_id), selectedStorePriceIds,
      samePrice: Object.keys(priceOverrides).length === 0, priceOverrides },
    parisDescriptionAttributeId: token(content.paris_description_attribute_id),
    categoryAttributes: object(content.attributes), attributeSources: {},
    variationAttributes: object(content.variation_attributes), variationAttributeSources: {},
    selected, title: token(content.title), description: token(content.description),
    heroVersionRefs: Array.isArray(plan.hero_version_refs) ? plan.hero_version_refs : [],
    packagingId: token(plan.packaging_id), packagingVersion: plan.packaging_version ?? null,
  } as PublishDraftSnapshot;
}
function preparePricingSelection(priorRaw: unknown, options: Awaited<ReturnType<typeof loadParisRecoveryPricingOptions>>) {
  const eligibleChannels = new Set(options.eligible_channel_ids);
  const stores = options.stores.flatMap((item) => {
    const id = token(item.id); const name = token(item.name); const channelId = token(item.channel_id);
    return id && name && channelId && eligibleChannels.has(channelId) ? [{ id, name, channel_id: channelId }] : [];
  }).filter((item, index, rows) => rows.findIndex((row) => row.id === item.id) === index);
  const priceTypes = options.price_types.flatMap((item) => {
    const id = token(item.id); const name = token(item.name);
    return id && name ? [{ id, name }] : [];
  }).filter((item, index, rows) => rows.findIndex((row) => row.id === item.id) === index);
  if (!stores.length) throw new Error("官方当前没有返回任何符合新类目资格的 Paris 站点；不能保存或提交恢复计划。");
  if (!priceTypes.length) throw new Error("官方当前未返回 Paris 价格类型；不能保存或提交恢复计划。");
  const prior = object(priorRaw);
  const priorSelection = Array.isArray(prior.selectedStorePriceIds)
    ? prior.selectedStorePriceIds.filter((id): id is string => typeof id === "string")
    : [token(prior.storePriceId ?? prior.store_price_id)].filter(Boolean).concat(Array.isArray(prior.additional_store_price_ids)
      ? prior.additional_store_price_ids.filter((id): id is string => typeof id === "string") : []);
  let selectedIds = [...new Set(priorSelection.filter((id) => stores.some((store) => store.id === id)))];
  if (!selectedIds.length) {
    const defaults = stores.filter((store) => ["paris ecommers", "easy cl ecommerce"].includes(normalizeName(store.name))).map((store) => store.id);
    selectedIds = defaults.length ? defaults : [stores[0]!.id];
  }
  const preferredParis = stores.find((store) => normalizeName(store.name) === "paris ecommers")?.id;
  const priorPrimary = token(prior.storePriceId ?? prior.store_price_id);
  const primaryId = selectedIds.includes(priorPrimary) ? priorPrimary : (preferredParis && selectedIds.includes(preferredParis) ? preferredParis : selectedIds[0]!);
  const priorType = token(prior.priceTypeId ?? prior.price_type_id);
  const priceTypeId = priceTypes.some((item) => item.id === priorType) ? priorType
    : priceTypes.find((item) => normalizeName(item.name) === "precio")?.id || priceTypes[0]!.id;
  const priorOverrides = object(prior.priceOverrides ?? prior.price_overrides);
  const priceOverrides = Object.fromEntries(Object.entries(priorOverrides).filter(([id]) => selectedIds.includes(id) && id !== primaryId));
  const changed = priorSelection.length !== selectedIds.length || priorSelection.some((id, index) => id !== selectedIds[index])
    || token(prior.storePriceId ?? prior.store_price_id) !== primaryId || priorType !== priceTypeId
    || JSON.stringify(priorOverrides) !== JSON.stringify(priceOverrides);
  return {
    stores, priceTypes, removedCount: priorSelection.filter((id) => !stores.some((store) => store.id === id)).length, changed,
    parisPricing: { ...prior, storePriceId: primaryId, priceTypeId, selectedStorePriceIds: selectedIds,
      samePrice: prior.samePrice !== false && Object.keys(priorOverrides).length === 0,
      priceOverrides,
    },
  };
}
function planPatchBody(plan: Record<string, unknown>, snapshot: PublishDraftSnapshot): Record<string, unknown> {
  const old = object(plan.content); const classification = object(snapshot.parisClassification);
  const content: Record<string, unknown> = {
    category_id: token(classification.family_id ?? snapshot.categoryId),
    title: token(snapshot.title), description: token(snapshot.description),
    attributes: object(snapshot.categoryAttributes), variation_attributes: object(snapshot.variationAttributes),
    paris_classification: { family_id: token(classification.family_id), category_id: token(classification.category_id) },
  };
  if (old.catalog_snapshot_hash !== undefined && old.catalog_snapshot_hash !== null) content.catalog_snapshot_hash = old.catalog_snapshot_hash;
  const pricing = object(snapshot.parisPricing);
  const storePriceId = token(pricing.storePriceId);
  const priceTypeId = token(pricing.priceTypeId);
  const selectedIds = Array.isArray(pricing.selectedStorePriceIds) ? [...new Set(pricing.selectedStorePriceIds.filter((id): id is string => typeof id === "string" && Boolean(id)))] : [];
  if (!storePriceId || !priceTypeId || !selectedIds.includes(storePriceId)) throw new Error("Paris 站点资格、主站与价格类型需先确认。");
  const parisPricingBody: Record<string, unknown> = { store_price_id: storePriceId, price_type_id: priceTypeId, additional_store_price_ids: selectedIds.filter((id) => id !== storePriceId) };
  if (pricing.samePrice === false) {
    const overrides = object(pricing.priceOverrides);
    const validOverrides = Object.fromEntries(Object.entries(overrides).filter(([id]) => selectedIds.includes(id) && id !== storePriceId));
    if (Object.keys(validOverrides).length) parisPricingBody.price_overrides = validOverrides;
  }
  content.paris_pricing = parisPricingBody;
  if (token(snapshot.parisDescriptionAttributeId)) content.paris_description_attribute_id = snapshot.parisDescriptionAttributeId;
  const members = Array.isArray(plan.members) ? plan.members.map((member) => {
    const source = object(member); const allowed = ["internal_sku", "variant_key", "price_clp", "publish_quantity", "units_per_sale", "seller_sku", "packaging_kind", "sale_identity", "components", "packaging_name"];
    const defaultSellerSku = token(source.sale_identity) || token(source.internal_sku);
    return Object.fromEntries(allowed.filter((key) => source[key] !== undefined
      && !(key === "seller_sku" && typeof source[key] === "string" && token(source[key]) === defaultSellerSku))
      .map((key) => [key, source[key]]));
  }) : [];
  const body: Record<string, unknown> = {
    channel_account_key: plan.channel_account_key, product_key: plan.product_key, source_revision_id: plan.source_revision_id,
    listing_mode: plan.listing_mode, members, content, hero_version_refs: Array.isArray(plan.hero_version_refs) ? plan.hero_version_refs : [],
  };
  if (typeof plan.packaging_id === "string") { body.packaging_id = plan.packaging_id; body.packaging_version = plan.packaging_version; }
  return body;
}
function newKey(): string { return crypto.randomUUID(); }

export function PublishRecoveryWorkbench({ planId }: PublishRecoveryWorkbenchProps) {
  const actor = useMemo(() => meta("app-actor"), []);
  const role = useMemo(() => meta("app-role", "viewer").toLowerCase(), []);
  const [status, setStatus] = useState<WorkState>("loading");
  const [planData, setPlanData] = useState<RecoveryPlanData | null>(null);
  const [snapshot, setSnapshot] = useState<PublishDraftSnapshot | null>(null);
  const [preview, setPreview] = useState<Record<string, unknown> | null>(null);
  const [searchTerm, setSearchTerm] = useState("");
  const [candidateRows, setCandidateRows] = useState<ParisRecoveryCandidate[]>([]);
  const [recommendationText, setRecommendationText] = useState("");
  const [searching, setSearching] = useState(false);
  const [candidate, setCandidate] = useState<ParisRecoveryCandidate | null>(null);
  const [pricingState, setPricingState] = useState<PricingState>("idle");
  const [eligibleStores, setEligibleStores] = useState<EligibleStore[]>([]);
  const [eligiblePriceTypes, setEligiblePriceTypes] = useState<EligiblePriceType[]>([]);
  const [pricingError, setPricingError] = useState("");
  const [pricingDirty, setPricingDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [submitWriteLocked, setSubmitWriteLocked] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState<SavedOperation | null>(null);
  const active = useRef(true); const lock = useRef(false); const searchSequence = useRef(0); const controllerRef = useRef<AbortController | null>(null);
  const plan = planData?.plan;
  const planContent = object(plan?.content);
  const history = Array.isArray(preview?.category_rejection_history) ? preview!.category_rejection_history.map(object) : [];
  const editable = Boolean(actor && actor !== "anonymous" && ["publisher", "admin"].includes(role) && plan?.status === "draft");
  const selectedPricing = object(snapshot?.parisPricing);
  const selectedStoreIds = Array.isArray(selectedPricing.selectedStorePriceIds) ? selectedPricing.selectedStorePriceIds.filter((id): id is string => typeof id === "string") : [];
  const pricingEligibilityReady = pricingState === "ready" && eligibleStores.length > 0 && eligiblePriceTypes.length > 0
    && selectedStoreIds.length > 0 && selectedStoreIds.includes(token(selectedPricing.storePriceId))
    && selectedStoreIds.every((id) => eligibleStores.some((store) => store.id === id))
    && eligiblePriceTypes.some((item) => item.id === token(selectedPricing.priceTypeId));
  const pricingReady = pricingEligibilityReady && !pricingDirty;
  const parentWritesBlocked = !editable || saving || Boolean(pending) || submitWriteLocked;

  const load = useCallback(async (signal?: AbortSignal) => {
    setStatus("loading"); setError("");
    try {
      const result = await getRecoveryPlan(planId, signal);
      if (!active.current || signal?.aborted) return;
      setPlanData(result); setSnapshot(snapshotOf(result));
      if (String(result.plan.channel || "").toLowerCase() !== "paris") throw new Error("改类目保留资料恢复仅适用于 Paris 恢复草稿。");
      const recoveryPreview = await getRecoveryPreview(planId, signal) as Record<string, unknown>;
      if (!active.current || signal?.aborted) return;
      if (recoveryPreview.source_changed_since_draft === true) throw new Error("来源提交状态已变化；请返回来源计划刷新恢复资格后再继续。");
      setPreview(recoveryPreview);
      const differences = Array.isArray(recoveryPreview.differences) ? recoveryPreview.differences.map(object) : [];
      const categoryWasChanged = differences.some((item) => token(item.field).startsWith("paris_classification.") || item.field === "category_id");
      const classification = object(object(result.plan.content).paris_classification);
      const familyId = token(classification.family_id); const categoryId = token(classification.category_id);
      if (categoryWasChanged && familyId && categoryId) {
        const familyTree = await loadParisRecoveryFamily(token(result.plan.channel_account_key), familyId, signal);
        const leaf = familyTree.find((item) => item.category_id === categoryId && item.is_selectable === true);
        if (!leaf) throw new Error("已保存的恢复类目不再是官方可发布叶子类目；请重新选择候选。");
        const savedCandidate = { family_id: familyId, family_name: token(classification.family_name) || familyId,
          category_id: categoryId, category_name: token(classification.name) || leaf.name || categoryId,
          official_path: leaf.path || token(classification.path) || categoryId };
        setCandidate(savedCandidate);
        setPricingState("loading"); setPricingError("");
        try {
          const options = await loadParisRecoveryPricingOptions(token(result.plan.channel_account_key), categoryId, signal);
          const pricing = preparePricingSelection(snapshotOf(result).parisPricing, options);
          if (!active.current || signal?.aborted) return;
          setEligibleStores(pricing.stores); setEligiblePriceTypes(pricing.priceTypes); setPricingState("ready");
          setSnapshot({ ...snapshotOf(result), parisPricing: pricing.parisPricing });
          setPricingDirty(pricing.changed);
          if (pricing.removedCount) setNotice(`已重新读取当前类目资格，并移除 ${pricing.removedCount} 个现已不合格的已保存站点；请核对主站与价格类型并重新保存。`);
        } catch (cause) {
          if (!active.current || signal?.aborted) return;
          setPricingState("error"); setPricingError(cause instanceof Error ? cause.message : "Paris 站点资格未知。");
        }
      } else {
        setCandidate(null); setPricingState("idle"); setPricingDirty(false);
      }
      if (active.current && !signal?.aborted) setStatus("ready");
    } catch (cause) {
      if (!active.current || signal?.aborted) return;
      setStatus("error"); setError(cause instanceof Error ? cause.message : "恢复计划读取失败。");
    }
  }, [planId]);

  useEffect(() => {
    active.current = true; const controller = new AbortController(); controllerRef.current = controller;
    void Promise.resolve().then(() => { if (active.current && !controller.signal.aborted) void load(controller.signal); });
    return () => { active.current = false; controller.abort(); controllerRef.current = null; };
  }, [load]);
  useEffect(() => {
    void Promise.resolve().then(() => setPending(actor && actor !== "anonymous" ? recoverOperation(actor, planId) : null));
  }, [actor, planId]);

  const search = async () => {
    if (!plan || searching || !editable || submitWriteLocked || !searchTerm.trim()) return;
    const sequence = ++searchSequence.current;
    setSearching(true); setError(""); setCandidate(null);
    try {
      const result = await searchParisRecoveryCandidates({ accountKey: token(plan.channel_account_key), productKey: token(plan.product_key), revisionId: token(plan.source_revision_id), searchTerm: searchTerm.trim(), key: newKey() });
      if (!active.current || sequence !== searchSequence.current) return;
      setCandidateRows(result.candidates);
      setRecommendationText(token(result.recommendation.reason));
    } catch (cause) { if (active.current && sequence === searchSequence.current) setError(cause instanceof Error ? cause.message : "候选读取失败；没有修改计划。"); }
    finally { if (active.current && sequence === searchSequence.current) setSearching(false); }
  };

  const selectCandidate = async (choice: ParisRecoveryCandidate) => {
    if (!plan || !editable || saving || pending || submitWriteLocked || lock.current) return;
    searchSequence.current += 1; lock.current = true;
    setSaving(true); setError(""); setNotice(""); setCandidate(null);
    const signal = controllerRef.current?.signal;
    try {
      const accountKey = token(plan.channel_account_key);
      const tree = await loadParisRecoveryFamily(accountKey, choice.family_id, signal);
      const leaf = tree.find((item) => item.category_id === choice.category_id && item.is_selectable === true);
      if (!leaf) throw new Error("该候选不在所选家族的可发布官方类目中，已停止保存。");
      const currentClassification = object(object(plan.content).paris_classification);
      const oldFamilyId = token(currentClassification.family_id ?? object(plan.content).category_id);
      const oldLeafId = token(currentClassification.category_id);
      setPricingState("loading"); setPricingError(""); setEligibleStores([]); setEligiblePriceTypes([]);
      const [oldProductSchema, oldVariantSchema, newProductSchema, newVariantSchema, priceOptions] = await Promise.all([
        oldLeafId ? loadParisRecoveryProductSchema(accountKey, oldLeafId, signal) : Promise.resolve([]),
        oldFamilyId ? loadParisRecoveryVariantSchema(accountKey, oldFamilyId, signal) : Promise.resolve([]),
        loadParisRecoveryProductSchema(accountKey, choice.category_id, signal),
        loadParisRecoveryVariantSchema(accountKey, choice.family_id, signal),
        loadParisRecoveryPricingOptions(accountKey, choice.category_id, signal),
      ]);
      const pricing = preparePricingSelection(snapshot!.parisPricing, priceOptions);
      const next = structuredClone(snapshot!);
      next.categoryId = choice.family_id; next.category = { category_id: choice.family_id, name: choice.family_name || "" };
      next.parisClassification = { family_id: choice.family_id, category_id: choice.category_id, name: leaf.name || choice.category_name || "", path: leaf.path || choice.official_path };
      next.categoryAttributes = migrateValues(oldProductSchema, newProductSchema, next.categoryAttributes);
      const migratedVariants: Record<string, Record<string, string>> = {};
      for (const [saleKey, values] of Object.entries(object(next.variationAttributes))) {
        const migrated = migrateValues(oldVariantSchema, newVariantSchema, values);
        if (Object.keys(migrated).length) migratedVariants[saleKey] = migrated;
      }
      next.variationAttributes = migratedVariants;
      next.parisPricing = pricing.parisPricing;
      const oldDescriptionId = token(object(plan.content).paris_description_attribute_id);
      const oldDescription = oldProductSchema.find((item) => item.attribute_id === oldDescriptionId);
      const newDescription = newProductSchema.find((item) => item.attribute_id === oldDescriptionId);
      const textTypes = new Set(["text", "string", "textarea", "richtext", "rich_text"]);
      const descriptionType = token(newDescription?.value_type ?? newDescription?.type).toLowerCase();
      next.parisDescriptionAttributeId = oldDescription && newDescription && newDescription.read_only !== true
        && textTypes.has(descriptionType) && newDescription.domain == null ? oldDescriptionId : "";
      setCandidate(choice); setSnapshot(next); setEligibleStores(pricing.stores); setEligiblePriceTypes(pricing.priceTypes); setPricingState("ready"); setPricingDirty(true);
      setNotice(`候选与新类目站点资格已复核：只保留官方当前允许的站点${pricing.removedCount ? `，已移除 ${pricing.removedCount} 个不符合资格的旧站点` : ""}；标题、描述、成员、价格、图片与兼容属性已保留。核对主站和价格类型后显式保存。`);
    } catch (cause) { setPricingState("error"); setPricingError(cause instanceof Error ? cause.message : "Paris 站点资格核验失败。"); setError(cause instanceof Error ? cause.message : "类目候选核验失败；当前计划未修改。"); }
    finally { lock.current = false; if (active.current) setSaving(false); }
  };

  const saveCategory = async (replay?: SavedOperation) => {
    if (!plan || !snapshot || !editable || submitWriteLocked || lock.current || (pending && !replay)) return;
    const key = replay?.key || newKey();
    const chosen = replay?.candidate || candidate;
    if (!chosen) { setError("请先选择并核验一个完整家族与具体类目候选。"); return; }
    if (!pricingEligibilityReady) { setError("新类目的 Paris 站点资格尚未确认或主站/价格类型无效；不能保存或提交。"); return; }
    const body = replay?.body || planPatchBody(plan, snapshot);
    const intent: SavedOperation = replay || { actor, planId, key, body, candidate: chosen, baseUpdatedAt: token(plan.updated_at) };
    const localKey = storageKey(actor, planId);
    try { if (!replay) sessionStorage.setItem(localKey, JSON.stringify(intent)); }
    catch { setError("无法保存本次类目更新的恢复信息；未发送请求。"); return; }
    lock.current = true; setSaving(true); setError(""); setNotice("");
    try {
      const updated = await updatePlan(planId, body, key);
      const nextPlan = object(updated.plan);
      if (nextPlan.plan_id !== planId || nextPlan.status !== "draft" || object(nextPlan.content).category_id !== chosen.family_id
        || object(object(nextPlan.content).paris_classification).category_id !== chosen.category_id) {
        throw new Error("保存响应与所选恢复类目或当前计划不匹配；请只读刷新核对。");
      }
      sessionStorage.removeItem(localKey); setPending(null); setPlanData({ ...planData!, plan: nextPlan } as RecoveryPlanData);
      const nextData = { ...planData!, plan: nextPlan } as RecoveryPlanData;
      setSnapshot(snapshotOf(nextData)); setCandidate(chosen); setPricingDirty(false); setNotice("恢复类目、兼容资料和当前站点资格已保存。继续检查媒体、来源差异与恢复确认，再明确提交。");
      try {
        const nextPreview = await getRecoveryPreview(planId) as Record<string, unknown>;
        if (!active.current) return;
        setPreview(nextPreview);
        if (nextPreview.source_changed_since_draft === true) setError("来源指纹已变化；恢复提交暂停，请重新读取来源资格。");
      } catch (cause) {
        if (active.current) setError(cause instanceof Error ? `恢复草稿已保存，但来源差异读取失败：${cause.message}` : "恢复草稿已保存，但来源差异读取失败；提交保持受限。刷新后只读核对。");
      }
    } catch (cause) {
      if (cause instanceof ApiError && cause.status !== undefined && cause.status >= 400 && cause.status < 500) {
        try { sessionStorage.removeItem(localKey); } catch { /* keep visible error */ }
        setPending(null);
      } else setPending(intent);
      setError(cause instanceof Error ? cause.message : "更新结果待核对。使用原请求恢复，不要另建更新。");
    } finally { lock.current = false; if (active.current) setSaving(false); }
  };

  const recoverSave = async () => {
    if (!pending || !editable || lock.current) return;
    lock.current = true;
    setSaving(true); setError("");
    try {
      const current = await getRecoveryPlan(planId);
      const currentPlan = current.plan;
      const wanted = object(pending.body.content);
      const currentContent = object(currentPlan.content);
      const classification = object(currentContent.paris_classification);
      if (currentPlan.status !== "draft") { setError("计划已离开草稿状态；不会重新发送保存请求，请刷新核对结果。"); return; }
      if (currentContent.category_id === wanted.category_id && classification.category_id === object(wanted.paris_classification).category_id
        && JSON.stringify(currentContent.attributes || {}) === JSON.stringify(wanted.attributes || {})
        && JSON.stringify(currentContent.variation_attributes || {}) === JSON.stringify(wanted.variation_attributes || {})
        && currentContent.title === wanted.title && currentContent.description === wanted.description) {
        sessionStorage.removeItem(storageKey(actor, planId)); setPending(null); setPlanData(current); setSnapshot(snapshotOf(current)); setCandidate(pending.candidate); setNotice("服务端已保存该原请求，未重复应用修改。"); return;
      }
      const baselinePlan = planData?.plan;
      if (currentPlan.updated_at !== pending.baseUpdatedAt || currentContent.category_id !== token(object(baselinePlan?.content).category_id)
        || classification.category_id !== token(object(object(baselinePlan?.content).paris_classification).category_id)) {
        setError("服务器上的草稿已发生不同修改；为避免覆盖，请刷新核对后人工处理。"); return;
      }
      lock.current = false;
      await saveCategory(pending);
    } catch (cause) { setError(cause instanceof Error ? cause.message : "只读核对失败；原请求仍保留。"); }
    finally { lock.current = false; if (active.current) setSaving(false); }
  };

  const onPersist = async (next: PublishDraftSnapshot): Promise<{ version: number }> => {
    void next;
    throw new Error("恢复工作台必须先显式保存类目；发布组件不会代替类目保存。");
  };

  const changeSelectedSites = (storeId: string, checked: boolean) => {
    if (!snapshot || submitWriteLocked || !pricingEligibilityReady) return;
    const nextIds = checked ? [...new Set([...selectedStoreIds, storeId])] : selectedStoreIds.filter((id) => id !== storeId);
    if (!nextIds.length) return;
    const currentPrimary = token(selectedPricing.storePriceId);
    const primary = nextIds.includes(currentPrimary) ? currentPrimary : nextIds[0]!;
    setSnapshot({ ...snapshot, parisPricing: {
      ...selectedPricing, selectedStorePriceIds: nextIds, storePriceId: primary,
      priceOverrides: Object.fromEntries(Object.entries(object(selectedPricing.priceOverrides)).filter(([id]) => nextIds.includes(id) && id !== primary)),
    } }); setPricingDirty(true);
  };
  const changePrimarySite = (storeId: string) => {
    if (!snapshot || submitWriteLocked || !pricingEligibilityReady || !selectedStoreIds.includes(storeId)) return;
    setSnapshot({ ...snapshot, parisPricing: { ...selectedPricing, storePriceId: storeId,
      priceOverrides: Object.fromEntries(Object.entries(object(selectedPricing.priceOverrides)).filter(([id]) => selectedStoreIds.includes(id) && id !== storeId)),
    } }); setPricingDirty(true);
  };
  const changePriceType = (priceTypeId: string) => {
    if (!snapshot || submitWriteLocked || !pricingEligibilityReady || !eligiblePriceTypes.some((item) => item.id === priceTypeId)) return;
    setSnapshot({ ...snapshot, parisPricing: { ...selectedPricing, priceTypeId } }); setPricingDirty(true);
  };
  const refreshPricing = async () => {
    if (!plan || !candidate || !editable || saving || submitWriteLocked || lock.current) return;
    lock.current = true; setSaving(true); setPricingState("loading"); setPricingError(""); setError("");
    try {
      const options = await loadParisRecoveryPricingOptions(token(plan.channel_account_key), candidate.category_id, controllerRef.current?.signal);
      const pricing = preparePricingSelection(snapshot?.parisPricing, options);
      if (!active.current) return;
      setEligibleStores(pricing.stores); setEligiblePriceTypes(pricing.priceTypes); setSnapshot({ ...snapshot!, parisPricing: pricing.parisPricing });
      setPricingState("ready"); setPricingDirty(pricing.changed);
      setNotice(`已重新读取官方资格${pricing.removedCount ? `，移除 ${pricing.removedCount} 个不合格站点` : ""}。请核对站点、主站和价格类型。`);
    } catch (cause) {
      if (active.current) { setPricingState("error"); setPricingError(cause instanceof Error ? cause.message : "Paris 站点资格未知。"); }
    } finally { lock.current = false; if (active.current) setSaving(false); }
  };

  return <main id="main" tabIndex={-1} className="publish-recovery-workbench">
    <header><h1>保留资料并重新提交</h1><p>恢复计划：<code>{planId}</code>。来源指纹变化、状态异常或恢复资格读取失败时，发布确认会保持禁用。</p>
      {status === "ready" && plan && <nav aria-label="恢复计划导航">
        {token(preview?.source_plan_id) && <Link to={`/channel/plans/${encodeURIComponent(token(preview?.source_plan_id))}`}>查看来源计划</Link>}
        <Link className="publish-recovery__primary" to={`/channel/plans/${encodeURIComponent(planId)}`}>查看发布进度</Link>
      </nav>}
    </header>
    {status === "loading" && <p role="status">正在读取恢复草稿与来源差异…</p>}
    {status === "error" && <div role="alert"><p>{error}</p><button type="button" disabled={saving} onClick={() => void load()}>重试只读核对</button></div>}
    {status === "ready" && plan && snapshot && <>
      <section className="publish-recovery__category" aria-label="选择类目候选"><h2>1. 选择完整家族与具体类目</h2>
        <p>每个候选同时包含官方商品家族和可发布叶子类目。旧类目拒绝历史会标记在候选旁；选择不会自动保存或提交渠道。</p>
        <form onSubmit={(event) => { event.preventDefault(); void search(); }} className="publish-recovery__search"><label>官方候选搜索词<input value={searchTerm} maxLength={200} disabled={parentWritesBlocked} onChange={(event) => setSearchTerm(event.currentTarget.value)} placeholder="输入商品名称或类目关键词" /></label><button type="submit" disabled={parentWritesBlocked || searching || !searchTerm.trim()}>{searching ? "正在查询官方候选…" : "查询官方完整候选"}</button></form>
        {recommendationText && <p>{recommendationText}</p>}
        {candidateRows.map((item) => { const rejected = history.filter((entry) => entry.channel_account_key === plan.channel_account_key && entry.product_key === plan.product_key && entry.family_id === item.family_id && entry.category_id === item.category_id); const isSelected = candidate?.family_id === item.family_id && candidate.category_id === item.category_id; return <article key={`${item.family_id}:${item.category_id}`} className={`publish-recovery__candidate${rejected.length ? " is-rejected" : ""}`}><div><strong>{item.family_name || item.family_id} · {item.category_name || item.category_id}</strong><p>{item.official_path}</p>{rejected.length > 0 && <p className="publish-recovery__history">此账号此商品曾因该类目被拒 {rejected.length} 次；候选仍可选，最终以官方校验和用户核对为准。</p>}{isSelected && <span>当前选择</span>}</div><button type="button" disabled={parentWritesBlocked || isSelected} onClick={() => void selectCandidate(item)}>{isSelected ? "已选择" : "选择家族与具体类目"}</button></article>; })}
      </section>
      {error && <p role="alert" className="publish-recovery__error">{error}</p>}{notice && <p role="status" className="publish-recovery__notice">{notice}</p>}
      {pending && <div className="publish-recovery__pending" role="status"><p>类目更新结果待核对。系统会读取草稿；若仍未保存，恢复操作使用原请求正文和幂等键。</p><button type="button" disabled={saving || !editable} onClick={() => void recoverSave()}>核对并恢复原类目更新</button></div>}
      {candidate && <section className="publish-recovery__review"><h2>2. 复核保留内容并保存恢复草稿</h2><p>目标：{candidate.family_name || candidate.family_id} · {candidate.category_name || candidate.category_id}</p><dl><div><dt>标题与描述</dt><dd>保留</dd></div><div><dt>销售成员、售价与数量</dt><dd>{Array.isArray(plan.members) ? plan.members.length : 0} 项，保留</dd></div><div><dt>图片版本引用</dt><dd>{Array.isArray(plan.hero_version_refs) ? plan.hero_version_refs.length : 0} 项，保留</dd></div><div><dt>新类目兼容属性</dt><dd>{Object.keys(object(snapshot.categoryAttributes)).length} 个商品属性 · {Object.values(object(snapshot.variationAttributes)).reduce<number>((count, values) => count + Object.keys(object(values)).length, 0)} 个变体属性</dd></div></dl><button type="button" className="publish-recovery__primary" disabled={parentWritesBlocked || !pricingEligibilityReady} onClick={() => void saveCategory()}>{saving ? "正在保存…" : "保存类目与兼容资料"}</button></section>}
      {candidate && <section className="publish-recovery__pricing" aria-label="Paris 类目站点资格"><h2>Paris 站点资格与售价规则</h2>
        {pricingState === "loading" && <p role="status">正在读取所选具体类目的官方站点资格和价格类型…</p>}
        {pricingState === "error" && <><p role="alert">{pricingError || "官方站点资格未知；恢复保存和提交已暂停。"}</p><button type="button" disabled={parentWritesBlocked} onClick={() => void refreshPricing()}>重新读取当前类目站点资格</button></>}
        {pricingState === "ready" && eligibleStores.length === 0 && <p role="alert">官方当前没有符合所选类目资格的站点；恢复保存和提交已暂停。</p>}
        {pricingEligibilityReady && <>
          <p>站点列表按新类目的官方资格过滤。至少选择一个站点，并在所选站点中指定主站；旧资格失效时不会沿用 Easy。</p>
          <fieldset><legend>可用站点（可多选）</legend>{eligibleStores.map((store) => <label key={store.id} className="publish-recovery__site"><input type="checkbox" checked={selectedStoreIds.includes(store.id)} disabled={parentWritesBlocked} onChange={(event) => changeSelectedSites(store.id, event.currentTarget.checked)} /><span>{store.name}</span><span className="publish-recovery__site-primary"><input type="radio" name="recovery-primary-store" aria-label={`将 ${store.name} 设为主站`} checked={token(selectedPricing.storePriceId) === store.id} disabled={parentWritesBlocked || !selectedStoreIds.includes(store.id)} onChange={() => changePrimarySite(store.id)} />主站</span></label>)}</fieldset>
          <label className="publish-recovery__price-type">价格类型<select value={token(selectedPricing.priceTypeId)} disabled={parentWritesBlocked} onChange={(event) => changePriceType(event.currentTarget.value)}>{eligiblePriceTypes.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
        </>}
      </section>}
      {candidate && planContent.category_id === candidate.family_id && object(planContent.paris_classification).category_id === candidate.category_id && <section className="publish-recovery__submit"><h2>3. 准备并确认恢复发布</h2><PublishSubmitSection snapshot={snapshot} draftId={`recovery:${planId}`} draftVersion={0} role={role} channel="paris" planId={planId} onChange={setSnapshot} onPersist={onPersist} onWriteLockChange={setSubmitWriteLocked} disabled={!editable || Boolean(pending) || saving || !pricingReady} /></section>}
    </>}
  </main>;
}
