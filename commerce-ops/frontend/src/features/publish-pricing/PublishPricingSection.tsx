import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import "./publishPricing.css";

const memberSchema = z.object({
  internal_sku: z.string().nullable().optional(), sale_identity: z.string().nullable().optional(), variant_key: z.string().nullable().optional(),
  price: z.unknown().optional(), qty: z.unknown().optional(), units: z.unknown().optional(), seller_sku: z.unknown().optional(),
  packaging_kind: z.string().optional(), packaging_name: z.string().optional(), components: z.array(z.object({
    internal_sku: z.string().optional(), quantity: z.unknown().optional(),
  }).passthrough()).optional(),
}).passthrough();
const pricingOptionSchema = z.object({
  id: z.string().min(1), name: z.string().min(1), channel_id: z.string().optional(),
  channel_name: z.string().optional(), channel_url: z.string().optional(),
}).passthrough();
const pricingEnvelopeSchema = z.object({ data: z.object({
  stores: z.array(pricingOptionSchema), price_types: z.array(pricingOptionSchema), category_id: z.string(),
  eligible_channel_ids: z.array(z.string()), eligibility_source: z.enum(["category_config", "official_default_paris"]).optional(),
  retrieved_at: z.string().optional(),
}).passthrough() }).passthrough();
const accountCheckEnvelopeSchema = z.object({ data: z.object({
  account: z.object({ channel_account_key: z.string(), check: z.object({
    ok: z.boolean().optional(), publishing_model: z.enum(["legacy", "user_product"]).nullable().optional(),
  }).passthrough().nullable().optional(),
  }).passthrough(),
}).passthrough() }).passthrough();

type Member = z.infer<typeof memberSchema> & Record<string, unknown>;
type PricingOption = z.infer<typeof pricingOptionSchema>;
type PricingOptions = z.infer<typeof pricingEnvelopeSchema>["data"];
type Mode = "one_listing_with_variations" | "one_listing_per_sku";
type ParisState = "idle" | "loading" | "ready" | "error";
type SavedPlanPricing = { plan_id: string; members: Array<Record<string, unknown>> };

export interface PublishPricingSectionProps {
  snapshot: PublishDraftSnapshot;
  onChange: (next: PublishDraftSnapshot) => void;
  channel: string;
  costingState?: "unsaved" | "loading" | "ready" | "error";
  onCostingRequest?: (memberKey: string) => void;
  serverPlan?: SavedPlanPricing | null;
  disabled?: boolean;
}

const EMPTY_ROWS: Member[] = [];
const text = (value: unknown): string => typeof value === "string" ? value : typeof value === "number" ? String(value) : "";
const obj = (value: unknown): Record<string, unknown> => value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
const validToken = (value: unknown): value is string => typeof value === "string" && value.length > 0 && value === value.trim()
  && Array.from(value).every((character) => character.charCodeAt(0) >= 32 && character.charCodeAt(0) !== 127);
function parseSelectedMembers(snapshot: PublishDraftSnapshot): { members: Member[]; error: string } {
  if (!Array.isArray(snapshot.selected)) return { members: EMPTY_ROWS, error: "" };
  const members: Member[] = [];
  for (const [index, row] of snapshot.selected.entries()) {
    const parsed = memberSchema.safeParse(row);
    if (!parsed.success) return { members: EMPTY_ROWS, error: `第 ${index + 1} 个销售成员的资料无法识别。原草稿快照已保留，售价编辑与核算已停止；请回到商品选择步骤核对。` };
    members.push(parsed.data);
  }
  return { members, error: "" };
}
const selectedMembers = (snapshot: PublishDraftSnapshot): Member[] => parseSelectedMembers(snapshot).members;
const saleKey = (member: Member): string => text(member.sale_identity) || text(member.internal_sku);
const fixedBundleOf = (snapshot: PublishDraftSnapshot, members: Member[]): boolean => members.some((member) => member.packaging_kind === "fixed_bundle")
  || Boolean(text(snapshot.packagingKind) === "fixed_bundle")
  || (validToken(snapshot.packagingId ?? snapshot.packaging_id)
    && Number.isInteger(snapshot.packagingVersion ?? snapshot.packaging_version)
    && members.some((member) => member.internal_sku === null && validToken(member.sale_identity)))
  || members.some((member) => validToken(member.sale_identity) && validToken(member.internal_sku) && member.sale_identity !== member.internal_sku);
const positiveIntegerError = (value: string): string => {
  if (!value) return "请填写正整数。";
  if (value !== value.trim()) return "输入不能包含首尾空格。";
  if (!/^\d+$/.test(value)) return "只接受正整数（不含小数）。";
  if (!Number.isSafeInteger(Number(value)) || Number(value) < 1) return "数值必须是安全范围内的正整数。";
  return "";
};
export function pricingFieldErrors(snapshot: PublishDraftSnapshot): Record<string, string> {
  const parsed = parseSelectedMembers(snapshot);
  if (parsed.error) return { selection: parsed.error };
  const members = parsed.members;
  const fixedBundle = fixedBundleOf(snapshot, members);
  const packageMode = Boolean(text(snapshot.packagingId ?? snapshot.packaging_id)) || fixedBundle;
  const errors: Record<string, string> = {};
  for (const member of members) {
    const key = saleKey(member);
    for (const field of ["price", "qty", ...(!packageMode ? ["units"] : [])] as const) {
      const error = positiveIntegerError(text(member[field]));
      if (error) errors[`${key}:${field}`] = error;
    }
  }
  return errors;
}
export function validatePricingSnapshot(snapshot: PublishDraftSnapshot): string[] {
  return Object.entries(pricingFieldErrors(snapshot)).map(([key, error]) => key === "selection" ? error : `${key.split(":").slice(0, -1).join(":")}：${key.endsWith(":price") ? "售价" : key.endsWith(":qty") ? "数量" : "每件组数"}${error}`);
}
const parisKind = (name: string): string => name.normalize("NFD").replace(/[\u0300-\u036f]/g, "")
  .toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
const storeKind = (store: PricingOption): string => {
  const name = parisKind(store.name);
  return name === "paris ecommers" ? "paris" : name === "easy cl ecommerce" ? "easy" : "";
};
function parisDefaultStores(stores: PricingOption[]): string[] {
  return ["paris", "easy"].map((kind) => stores.find((store) => storeKind(store) === kind)?.id).filter((id): id is string => Boolean(id));
}
function parisStoreSelection(stores: PricingOption[], eligible: string[], prior: Record<string, unknown>): { ids: string[]; primary: string } {
  const allowed = new Set(eligible);
  const priorIds = Array.isArray(prior.selectedStorePriceIds) ? [...new Set(prior.selectedStorePriceIds.filter((id): id is string => typeof id === "string" && allowed.has(id)))] : [];
  if (!priorIds.length && typeof prior.storePriceId === "string" && allowed.has(prior.storePriceId)) priorIds.push(prior.storePriceId);
  const ids = priorIds.length ? priorIds : prior.siteSelectionInitialized === true ? [] : parisDefaultStores(stores.filter((store) => allowed.has(store.id)));
  const primary = typeof prior.storePriceId === "string" && ids.includes(prior.storePriceId)
    ? prior.storePriceId : parisDefaultStores(stores.filter((store) => ids.includes(store.id)))[0] || ids[0] || "";
  return { ids, primary };
}
function parisPriceOverrides(value: unknown, storeIds: string[], primaryStoreId: string, members: Member[]): Record<string, unknown> {
  const additionalStoreIds = new Set(storeIds.filter((storeId) => storeId !== primaryStoreId));
  const saleKeys = new Set(members.map(saleKey));
  const normalized: Record<string, unknown> = {};
  for (const [storeId, pricesValue] of Object.entries(obj(value))) {
    if (!additionalStoreIds.has(storeId)) continue;
    const prices = Object.fromEntries(Object.entries(obj(pricesValue)).filter(([key]) => saleKeys.has(key)));
    if (Object.keys(prices).length) normalized[storeId] = prices;
  }
  return normalized;
}
function eligibleParisStores(data: PricingOptions, categoryId: string): { stores: PricingOption[]; eligible: string[] } {
  if (data.category_id !== categoryId) throw new Error("站点资格响应与当前 Paris 具体类目不匹配。请重新读取。");
  const channels = new Set(data.eligible_channel_ids);
  const stores = data.stores.filter((store) => validToken(store.id) && store.name.trim());
  return { stores, eligible: stores.filter((store) => store.channel_id && channels.has(store.channel_id)).map((store) => store.id) };
}

export function PublishPricingSection({ snapshot, onChange, channel, costingState = "unsaved", onCostingRequest, serverPlan = null, disabled = false }: PublishPricingSectionProps) {
  const snapshotRef = useRef(snapshot);
  const disabledRef = useRef(disabled);
  const onChangeRef = useRef(onChange);
  const pricingSeq = useRef(0);
  const checkSeq = useRef(0);
  const [bulkPrice, setBulkPrice] = useState("");
  const [bulkQty, setBulkQty] = useState("");
  const [bulkError, setBulkError] = useState("");
  const [pricingLoad, setPricingLoad] = useState<{ key: string; status: Exclude<ParisState, "idle">; data: PricingOptions | null; error: string } | null>(null);
  const [accountModeLoad, setAccountModeLoad] = useState<{ accountKey: string; status: "ready" | "error"; model: "legacy" | "user_product" | null; error: string } | null>(null);
  const selectedResult = useMemo(() => parseSelectedMembers(snapshot), [snapshot]);
  const members = selectedResult.members;
  const invalidSelectionError = selectedResult.error;
  const fieldErrors = useMemo(() => pricingFieldErrors(snapshot), [snapshot]);
  const editDisabled = disabled || Boolean(invalidSelectionError);
  const fixedBundle = fixedBundleOf(snapshot, members);
  const packageMode = Boolean(text(snapshot.packagingId ?? snapshot.packaging_id)) || fixedBundle;
  const paris = channel === "paris";
  const accountKey = text(snapshot.accountKey);
  const parisLeaf = text(obj(snapshot.parisClassification).category_id);
  const pricingLoadKey = JSON.stringify([channel, accountKey, parisLeaf]);
  const currentPricingLoad = pricingLoad?.key === pricingLoadKey ? pricingLoad : null;
  const pricingState: ParisState = !paris || !validToken(accountKey) || !validToken(parisLeaf) ? "idle" : currentPricingLoad?.status ?? "loading";
  const pricingData = currentPricingLoad?.status === "ready" ? currentPricingLoad.data : null;
  const pricingError = currentPricingLoad?.error ?? "";
  const currentModeLoad = accountModeLoad?.accountKey === accountKey ? accountModeLoad : null;
  const modelState: "loading" | "ready" | "error" = channel !== "mercado_libre" || !validToken(accountKey)
    ? "ready" : currentModeLoad?.status ?? "loading";
  const publishingModel = currentModeLoad?.model ?? null;
  const modelError = currentModeLoad?.error ?? "";
  const parisState = obj(snapshot.parisPricing);
  const eligibleData = useMemo(() => paris && pricingData && parisLeaf
    ? eligibleParisStores(pricingData, parisLeaf) : null, [paris, parisLeaf, pricingData]);
  const eligibleStoreIds = eligibleData?.eligible ?? [];
  const eligibleStores = eligibleData?.stores.filter((store) => eligibleStoreIds.includes(store.id)) ?? [];
  const selectedSiteIds = Array.isArray(parisState.selectedStorePriceIds)
    ? parisState.selectedStorePriceIds.filter((id): id is string => typeof id === "string")
    : text(parisState.storePriceId) ? [text(parisState.storePriceId)] : [];
  const primaryStoreId = text(parisState.storePriceId);
  const samePrice = parisState.samePrice !== false;
  const activeMode = useMemo((): Mode => {
    if (fixedBundle || (channel === "mercado_libre" && publishingModel === "user_product")) return "one_listing_per_sku";
    return snapshot.modeValue === "one_listing_per_sku" ? "one_listing_per_sku" : "one_listing_with_variations";
  }, [channel, fixedBundle, publishingModel, snapshot.modeValue]);

  useLayoutEffect(() => {
    snapshotRef.current = snapshot;
    disabledRef.current = editDisabled;
    onChangeRef.current = onChange;
  }, [editDisabled, onChange, snapshot]);

  const commit = useCallback((patch: Record<string, unknown>) => {
    const latest = snapshotRef.current;
    if (disabledRef.current || parseSelectedMembers(latest).error) return false;
    const next = { ...latest, ...patch } as PublishDraftSnapshot;
    snapshotRef.current = next;
    onChangeRef.current(next);
    return true;
  }, []);

  const commitMembers = useCallback((update: (members: Member[]) => Member[]) => {
    if (disabledRef.current) return;
    const latest = selectedMembers(snapshotRef.current);
    commit({ selected: update(latest) });
  }, [commit]);

  const loadPricingOptions = useCallback(async (categoryId: string, signal?: AbortSignal) => {
    const seq = ++pricingSeq.current;
    try {
      const result = await apiRequest<z.infer<typeof pricingEnvelopeSchema>>(
        `/api/v1/channel/paris/pricing-options?channel_account_key=${encodeURIComponent(accountKey)}&category_id=${encodeURIComponent(categoryId)}`,
        { signal, schema: pricingEnvelopeSchema });
      if (signal?.aborted || seq !== pricingSeq.current || text(snapshotRef.current.accountKey) !== accountKey
          || text(obj(snapshotRef.current.parisClassification).category_id) !== categoryId) return;
      const data = result.data;
      const eligibility = eligibleParisStores(data, categoryId);
      setPricingLoad({ key: JSON.stringify([channel, accountKey, categoryId]), status: "ready", data, error: "" });
      if (disabledRef.current) return;
      const latestPricing = obj(snapshotRef.current.parisPricing);
      const selection = parisStoreSelection(eligibility.stores, eligibility.eligible, latestPricing);
      const normalizedTypeId = data.price_types.some((row) => row.id === text(latestPricing.priceTypeId))
        ? text(latestPricing.priceTypeId) : data.price_types.find((row) => parisKind(row.name) === "precio")?.id || "";
      commit({ parisPricing: { ...latestPricing, selectedStorePriceIds: selection.ids, storePriceId: selection.primary,
        priceTypeId: normalizedTypeId, siteSelectionInitialized: true,
        samePrice: typeof latestPricing.samePrice === "boolean" ? latestPricing.samePrice : true } });
    } catch (error) {
      if (signal?.aborted || seq !== pricingSeq.current) return;
      setPricingLoad({ key: JSON.stringify([channel, accountKey, categoryId]), status: "error", data: null,
        error: error instanceof Error ? error.message : "Paris 站点资格读取失败。可重试，现有价格保持不变。" });
    }
  }, [accountKey, channel, commit]);

  useEffect(() => {
    const seq = ++checkSeq.current;
    if (channel !== "mercado_libre" || !validToken(accountKey)) return;
    const controller = new AbortController();
    void apiRequest<z.infer<typeof accountCheckEnvelopeSchema>>(
      `/api/v1/channel/accounts/${encodeURIComponent(accountKey)}/check`, { signal: controller.signal, schema: accountCheckEnvelopeSchema })
      .then((result) => {
        if (controller.signal.aborted || seq !== checkSeq.current || result.data.account.channel_account_key !== accountKey
            || text(snapshotRef.current.accountKey) !== accountKey) return;
        const check = result.data.account.check;
        if (check?.ok !== true || !check.publishing_model) throw new Error("账号检查未确认 legacy 或 User Product 发布模式。");
        setAccountModeLoad({ accountKey, status: "ready", model: check.publishing_model, error: "" });
      }).catch((error: unknown) => {
        if (controller.signal.aborted || seq !== checkSeq.current) return;
        setAccountModeLoad({ accountKey, status: "error", model: null, error: error instanceof Error ? error.message : "渠道账号发布模式无法确认。" });
      });
    return () => { controller.abort(); checkSeq.current += 1; };
  }, [accountKey, channel]);

  useEffect(() => {
    pricingSeq.current += 1;
    if (!paris || !validToken(accountKey) || !validToken(parisLeaf)) return () => { pricingSeq.current += 1; };
    const controller = new AbortController();
    void Promise.resolve().then(() => {
      if (!controller.signal.aborted) return loadPricingOptions(parisLeaf, controller.signal);
      return undefined;
    });
    return () => { controller.abort(); pricingSeq.current += 1; };
  }, [accountKey, loadPricingOptions, paris, parisLeaf]);

  useEffect(() => {
    if (editDisabled) return;
    const hasMode = snapshot.modeValue === "one_listing_with_variations" || snapshot.modeValue === "one_listing_per_sku";
    const forcedPerSku = fixedBundle || (channel === "mercado_libre" && modelState === "ready" && publishingModel === "user_product");
    if (forcedPerSku) {
      if (snapshot.modeValue !== "one_listing_per_sku") commit({ modeValue: "one_listing_per_sku" });
      return;
    }
    // Do not normalize an unknown saved value. For Mercado Libre, wait for the
    // account check before persisting the legacy default.
    if (hasMode || (snapshot.modeValue != null && snapshot.modeValue !== "")) return;
    if (channel === "mercado_libre" && modelState !== "ready") return;
    if ((channel === "mercado_libre" || paris) && validToken(accountKey)) {
      commit({ modeValue: "one_listing_with_variations" });
    }
  }, [accountKey, channel, commit, editDisabled, fixedBundle, modelState, paris, publishingModel, snapshot.modeValue]);

  useEffect(() => {
    if (!paris || pricingState !== "ready" || !eligibleData || editDisabled) return;
    const prior = obj(snapshotRef.current.parisPricing);
    const selection = parisStoreSelection(eligibleData.stores, eligibleData.eligible, prior);
    const samePrice = selection.ids.length < 2 ? true : typeof prior.samePrice === "boolean" ? prior.samePrice : true;
    const priceOverrides = parisPriceOverrides(prior.priceOverrides, selection.ids, selection.primary, members);
    const typeId = pricingData?.price_types.some((row) => row.id === text(prior.priceTypeId))
      ? text(prior.priceTypeId) : pricingData?.price_types.find((row) => parisKind(row.name) === "precio")?.id || "";
    const currentIds = Array.isArray(prior.selectedStorePriceIds) ? prior.selectedStorePriceIds : [];
    if (JSON.stringify(currentIds) !== JSON.stringify(selection.ids) || text(prior.storePriceId) !== selection.primary
        || text(prior.priceTypeId) !== typeId || prior.siteSelectionInitialized !== true
        || prior.samePrice !== samePrice || JSON.stringify(obj(prior.priceOverrides)) !== JSON.stringify(priceOverrides)) {
      commit({ parisPricing: { ...prior, selectedStorePriceIds: selection.ids, storePriceId: selection.primary,
        priceTypeId: typeId, siteSelectionInitialized: true, samePrice, priceOverrides } });
    }
  }, [commit, editDisabled, eligibleData, members, paris, pricingData, pricingState]);

  const chooseMode = (mode: Mode) => {
    if (disabledRef.current || fixedBundle || (channel === "mercado_libre" && publishingModel === "user_product")) return;
    const latest = snapshotRef.current;
    const previous = latest.modeValue === "one_listing_per_sku" ? "one_listing_per_sku" : "one_listing_with_variations";
    if (previous === mode) return;
    const patch: Record<string, unknown> = { modeValue: mode };
    if (mode === "one_listing_per_sku" && channel !== "paris" && publishingModel !== "user_product") {
      patch.variationDims = [];
      patch.variationAttributes = {};
      patch.variationAttributeSources = {};
    }
    commit(patch);
  };

  const updateMember = (key: string, field: "price" | "qty" | "units", value: string) => {
    commitMembers((rows) => rows.map((row) => saleKey(row) === key ? { ...row, [field]: value } : row));
  };

  const applyBulk = () => {
    const priceError = bulkPrice ? positiveIntegerError(bulkPrice) : "";
    const qtyError = bulkQty ? positiveIntegerError(bulkQty) : "";
    if (!bulkPrice && !bulkQty) { setBulkError("先填写要批量应用的售价或数量。"); return; }
    if (priceError || qtyError) { setBulkError([priceError && `批量售价：${priceError}`, qtyError && `批量数量：${qtyError}`].filter(Boolean).join(" ")); return; }
    setBulkError("");
    commitMembers((rows) => rows.map((row) => ({ ...row,
      ...(bulkPrice ? { price: bulkPrice } : {}), ...(bulkQty ? { qty: bulkQty } : {}) })));
  };

  const updateOverride = (storeId: string, key: string, value: string) => {
    const prior = obj(snapshotRef.current.parisPricing);
    const allOverrides = { ...obj(prior.priceOverrides) };
    const storeOverrides = { ...obj(allOverrides[storeId]) };
    if (value === "") delete storeOverrides[key]; else storeOverrides[key] = value;
    if (Object.keys(storeOverrides).length) allOverrides[storeId] = storeOverrides; else delete allOverrides[storeId];
    commit({ parisPricing: { ...prior, priceOverrides: allOverrides } });
  };

  const changePrimaryStore = (nextStoreId: string) => {
    const prior = obj(snapshotRef.current.parisPricing);
    const previousId = text(prior.storePriceId);
    const overrides = { ...obj(prior.priceOverrides) };
    const nextMembers = selectedMembers(snapshotRef.current);
    if (prior.samePrice === false && previousId && nextStoreId !== previousId) {
      overrides[previousId] = { ...obj(overrides[previousId]), ...Object.fromEntries(nextMembers.map((member) => [saleKey(member), text(member.price)])) };
      const promoted = obj(overrides[nextStoreId]);
      for (const row of nextMembers) if (Object.hasOwn(promoted, saleKey(row))) row.price = text(promoted[saleKey(row)]);
      delete overrides[nextStoreId];
    }
    commit({ selected: nextMembers, parisPricing: { ...prior, storePriceId: nextStoreId, priceOverrides: overrides } });
  };

  const selectSite = (storeId: string, checked: boolean) => {
    const prior = obj(snapshotRef.current.parisPricing);
    const allowed = new Set(eligibleStoreIds);
    if (!allowed.has(storeId)) return;
    const latestSelected = Array.isArray(prior.selectedStorePriceIds)
      ? prior.selectedStorePriceIds.filter((id): id is string => typeof id === "string") : [];
    let ids = latestSelected.filter((id) => allowed.has(id));
    if (checked) ids = [...new Set([...ids, storeId])];
    else {
      ids = ids.filter((id) => id !== storeId);
      if (!ids.length) return;
    }
    let primary = text(prior.storePriceId);
    if (!ids.includes(primary)) primary = ["paris", "easy"].map((kind) => ids.find((id) => storeKind(eligibleStores.find((store) => store.id === id) || pricingOptionSchema.parse({ id, name: id })) === kind)).find(Boolean) || ids[0] || "";
    if (primary !== text(prior.storePriceId)) {
      const pricing = { ...prior, selectedStorePriceIds: ids };
      commit({ parisPricing: pricing });
      changePrimaryStore(primary);
    } else commit({ parisPricing: { ...prior, selectedStorePriceIds: ids } });
  };

  const parisPriceError = useMemo(() => {
    if (!paris || activeMode !== "one_listing_with_variations") return "";
    const values = members.map((member) => text(member.price)).filter(Boolean);
    return values.length > 1 && values.some((value) => value !== values[0]) ? "Paris 同一 Listing 中的全部变体必须使用相同售价。" : "";
  }, [activeMode, members, paris]);

  const modeLocked = fixedBundle || (channel === "mercado_libre" && publishingModel === "user_product");
  const needsModeCheck = channel === "mercado_libre" && modelState !== "ready";
  const modeSummary = (() => {
    if (fixedBundle) return "发布摘要：1 个固定组合销售成员；组合组件不会拆成多个 Listing。";
    if (channel === "mercado_libre" && modelState !== "ready") return "发布摘要：账号发布模式待确认。";
    if (channel === "mercado_libre" && publishingModel === "user_product") {
      return `发布摘要：同一商品系列 · 变体平铺；${members.length} 个所选 SKU 作为系列变体。`;
    }
    if (snapshot.modeValue != null && snapshot.modeValue !== ""
        && snapshot.modeValue !== "one_listing_with_variations" && snapshot.modeValue !== "one_listing_per_sku") {
      return "发布摘要：保存的发布方式待核对，未按未知方式推算。";
    }
    if (!members.length) return "发布摘要：尚未选择销售项。";
    if (activeMode === "one_listing_per_sku") return `发布摘要：${members.length} 个独立 Listing，每个所选 SKU 单独发布。`;
    return `发布摘要：1 个 Listing，包含 ${members.length} 个所选 SKU。`;
  })();
  const additionalEligibleStores = eligibleStores.filter((store) => selectedSiteIds.includes(store.id) && store.id !== primaryStoreId);
  const packageUnits = text(snapshot.packagingUnits) || text(members[0]?.units) || "1";
  const totalFor = (member: Member): string => {
    const quantity = Number(text(member.qty));
    const units = Number(packageMode ? packageUnits : text(member.units));
    const total = quantity * units;
    return Number.isSafeInteger(quantity) && quantity > 0 && Number.isSafeInteger(units) && units > 0 && Number.isSafeInteger(total) ? String(total) : "—";
  };

  return <section className="publish-pricing" aria-labelledby="publish-pricing-heading">
    <div className="publish-pricing-heading"><div><p className="plan-eyebrow">售价与库存</p><h3 id="publish-pricing-heading">售价、数量与刊登方式</h3></div><span className="publish-pricing-channel">{paris ? "Paris" : "Mercado Libre"}</span></div>
    <p className="publish-pricing-note">修改只更新当前草稿快照；不会写入渠道售价或库存。批量设置只作用于下方已选销售项。</p>
    {invalidSelectionError && <p className="publish-pricing-alert" role="alert">{invalidSelectionError}</p>}

    <fieldset className="publish-pricing-modes">
      <legend>组合方式</legend>
      <label><input type="radio" name="publish-listing-mode" checked={activeMode === "one_listing_with_variations"} disabled={editDisabled || modeLocked || needsModeCheck} onChange={() => chooseMode("one_listing_with_variations")} />一个 Listing 含全部所选变体</label>
      <label><input type="radio" name="publish-listing-mode" checked={activeMode === "one_listing_per_sku"} disabled={editDisabled || modeLocked || needsModeCheck} onChange={() => chooseMode("one_listing_per_sku")} />{channel === "mercado_libre" && publishingModel === "user_product" ? "同一商品系列 · 变体平铺" : "每个 SKU 独立 Listing"}</label>
      <p className="publish-pricing-muted" role="status">{modeSummary}</p>
      {fixedBundle && <p className="publish-pricing-muted" role="status">固定组合按一个独立销售成员发布，此方式已锁定。</p>}
      {channel === "mercado_libre" && modelState === "loading" && <p role="status">正在检查账号发布模式…</p>}
      {channel === "mercado_libre" && modelState === "error" && <p className="publish-pricing-alert" role="alert">{modelError} 刊登方式未自动变更。</p>}
      {channel === "mercado_libre" && publishingModel === "user_product" && !fixedBundle && <p className="publish-pricing-muted" role="status">账号已确认使用 User Product；所选 SKU 属于同一商品系列，按平铺变体提交。</p>}
    </fieldset>

    {!editDisabled && members.length > 0 && !fixedBundle && <div className="publish-pricing-bulk">
      <label>批量售价（CLP）<input inputMode="numeric" value={bulkPrice} onChange={(event) => setBulkPrice(event.target.value)} /></label>
      <label>{packageMode ? "批量销售套数 Q" : "批量发布数量"}<input inputMode="numeric" value={bulkQty} onChange={(event) => setBulkQty(event.target.value)} /></label>
      <button type="button" onClick={applyBulk}>应用到已选项</button>
      {bulkError && <p role="alert" className="publish-pricing-alert">{bulkError}</p>}
    </div>}

    <div className="publish-pricing-table-wrap"><table className="publish-pricing-table"><thead><tr>
      <th scope="col">SKU / 销售项</th><th scope="col">{costingState === "unsaved" ? "售价（CLP）" : "已保存计划售价（CLP）"}</th><th scope="col">{packageMode ? "销售套数 Q" : "发布数量"}</th>
      <th scope="col">每套实物件数 N</th><th scope="col">实物占用 Q × N</th>
    </tr></thead><tbody>{members.map((member, index) => {
      const key = saleKey(member) || `row-${index}`;
      const internalSku = text(member.internal_sku);
      const saleIdentity = text(member.sale_identity);
      const costingMemberKey = !internalSku && saleIdentity ? `sale:${saleIdentity}` : internalSku ? `sku:${internalSku}` : "";
      const linked = costingState !== "unsaved";
      const savedPlanMembers = serverPlan?.members ?? [];
      const matchingPlanMembers = internalSku
        ? savedPlanMembers.filter((saved) => text(saved.internal_sku) === internalSku)
        : saleIdentity ? savedPlanMembers.filter((saved) => !text(saved.internal_sku) && text(saved.sale_identity) === saleIdentity) : [];
      const savedPlanMember = matchingPlanMembers.length === 1 ? matchingPlanMembers[0] : null;
      const savedPlanPrice = savedPlanMember ? text(savedPlanMember.price_clp) : "";
      const meliCostingSupported = channel.trim().toLowerCase() === "mercado_libre";
      const units = packageMode ? packageUnits : text(member.units) || "1";
      return <tr key={`${key}-${index}`}>
        <th scope="row"><strong>{key}</strong><small>{text(member.packaging_name) || text(member.internal_sku) || "固定组合"}</small>
          {text(member.seller_sku) && <small>Seller SKU：{text(member.seller_sku)}</small>}
          {Array.isArray(member.components) && <small>{member.components.map((component) => `${text(component.internal_sku)} × ${text(component.quantity)}`).join("；")}</small>}
        </th>
        <td><label className="publish-pricing-cell-label">{paris && !samePrice && primaryStoreId ? `${eligibleStores.find((store) => store.id === primaryStoreId)?.name || "主站"} 售价` : linked ? "已保存售价" : "售价"}
          {linked && !serverPlan ? <span role="status">计划售价尚未读取</span>
            : linked && !savedPlanMember ? <span role="alert">无法唯一匹配计划成员</span>
              : <input type="text" inputMode="numeric" value={linked ? savedPlanPrice || "未设置" : text(member.price)} disabled={editDisabled || linked} aria-label={`${key} 售价`} aria-invalid={Boolean(fieldErrors[`${key}:price`])} onChange={(event) => updateMember(key, "price", event.target.value)} />}</label>
          {fieldErrors[`${key}:price`] && <small role="alert" className="publish-pricing-alert">{fieldErrors[`${key}:price`]}</small>}
          {onCostingRequest && costingMemberKey && meliCostingSupported && <div className="publish-pricing-costing">
            <button type="button" className="button button-ghost" aria-label={`核算此售价 ${key}`}
              disabled={costingState === "loading" || costingState === "error" || (linked && (!serverPlan || !savedPlanMember || !savedPlanPrice))}
              onClick={() => onCostingRequest(costingMemberKey)}>核算此售价</button>
            {costingState === "unsaved" && <small>先保存并关联发布计划，再按此销售身份核算。</small>}
            {costingState === "loading" && <small role="status">正在读取已保存计划…</small>}
            {costingState === "error" && <small role="alert">暂无法确认已保存计划，核算入口已关闭。</small>}
            {linked && serverPlan && !savedPlanMember && <small role="alert">未找到唯一对应的已保存计划成员，无法按该行核算。</small>}
            {linked && serverPlan && savedPlanMember && !savedPlanPrice && <small role="alert">已保存计划未返回此成员的售价，无法核算。</small>}
          </div>}
          {onCostingRequest && costingMemberKey && !meliCostingSupported && <small role="status">当前渠道暂不支持此成本核算入口。</small>}
        </td>
        <td><label className="publish-pricing-cell-label">{packageMode ? "销售套数 Q" : "发布数量"}<input type="text" inputMode="numeric" value={text(member.qty)} disabled={editDisabled} aria-label={`${key} 数量`} aria-invalid={Boolean(fieldErrors[`${key}:qty`])} onChange={(event) => updateMember(key, "qty", event.target.value)} /></label>
          {fieldErrors[`${key}:qty`] && <small role="alert" className="publish-pricing-alert">{fieldErrors[`${key}:qty`]}</small>}
        </td>
        <td>{packageMode ? <span>{units}（固定）</span> : <label className="publish-pricing-cell-label">每件组数<input type="text" inputMode="numeric" value={text(member.units)} disabled={editDisabled} aria-label={`${key} 每件组数`} aria-invalid={Boolean(fieldErrors[`${key}:units`])} onChange={(event) => updateMember(key, "units", event.target.value)} /></label>}
          {!packageMode && fieldErrors[`${key}:units`] && <small role="alert" className="publish-pricing-alert">{fieldErrors[`${key}:units`]}</small>}
        </td><td>{totalFor(member)}</td>
      </tr>;
    })}{!members.length && <tr><td colSpan={5} className="publish-pricing-muted">{invalidSelectionError ? "销售成员资料有误，未丢弃原快照；当前操作已阻止。" : "请先选择至少一个销售项。"}</td></tr>}</tbody></table></div>

    {paris && <section className="publish-pricing-paris" aria-label="Paris 站点价格">
      <div><h4>Paris 可发布站点与价格</h4><p className="publish-pricing-muted">站点资格按当前具体类目读取；仅将选择保存在草稿中。</p></div>
      {pricingState === "loading" && <p role="status">正在确认当前具体类目的站点资格…</p>}
      {pricingState === "error" && <div role="alert" className="publish-pricing-alert"><span>{pricingError}</span><button type="button" disabled={editDisabled} onClick={() => { setPricingLoad({ key: pricingLoadKey, status: "loading", data: null, error: "" }); void loadPricingOptions(parisLeaf); }}>重新读取</button></div>}
      {pricingState === "idle" && <p role="status">请先确认 Paris 具体类目，再读取站点资格。</p>}
      {pricingState === "ready" && eligibleData && <>
        <ul className="publish-pricing-sites">{eligibleData.stores.map((store) => {
          const isEligible = eligibleStoreIds.includes(store.id);
          return <li key={store.id}><label><input type="checkbox" checked={selectedSiteIds.includes(store.id)} disabled={editDisabled || !isEligible} onChange={(event) => selectSite(store.id, event.target.checked)} />{store.name}{!isEligible && " · 当前类目不可发布"}</label></li>;
        })}</ul>
        {!eligibleStoreIds.length && <p className="publish-pricing-alert" role="status">当前 Paris 具体类目没有可发布站点。</p>}
        <div className="publish-pricing-controls">
          <label>主站价目<select value={primaryStoreId} disabled={editDisabled || selectedSiteIds.length < 2} onChange={(event) => changePrimaryStore(event.target.value)}><option value="">选择主站价目</option>{eligibleStores.filter((store) => selectedSiteIds.includes(store.id)).map((store) => <option key={store.id} value={store.id}>{store.name}</option>)}</select></label>
          <label>价格类型<select value={text(parisState.priceTypeId)} disabled={editDisabled || !eligibleData} onChange={(event) => commit({ parisPricing: { ...obj(snapshotRef.current.parisPricing), priceTypeId: event.target.value } })}><option value="">选择官方价格类型</option>{pricingData?.price_types.map((option) => <option key={option.id} value={option.id}>{option.name}</option>)}</select></label>
          <label className="publish-pricing-toggle"><input type="checkbox" checked={samePrice} disabled={editDisabled || selectedSiteIds.length < 2} onChange={(event) => commit({ parisPricing: { ...obj(snapshotRef.current.parisPricing), samePrice: event.target.checked } })} />各站点使用相同售价</label>
        </div>
        {!samePrice && primaryStoreId && additionalEligibleStores.length > 0 && <div className="publish-pricing-overrides"><h5>附加站点售价</h5>{additionalEligibleStores.map((store) => <fieldset key={store.id}>
          <legend>{store.name}（留空时沿用主站价格）</legend>{members.map((member, index) => { const key = saleKey(member) || `row-${index}`; const value = text(obj(obj(parisState.priceOverrides)[store.id])[key]); const error = value ? positiveIntegerError(value) : ""; return <label key={`${store.id}-${key}`}>{key}<input type="text" inputMode="numeric" value={value} placeholder={text(member.price)} disabled={editDisabled} aria-label={`${store.name} · ${key} 售价（CLP）`} aria-invalid={Boolean(error)} onChange={(event) => updateOverride(store.id, key, event.target.value)} />{error && <small role="alert" className="publish-pricing-alert">{error}</small>}</label>; })}
        </fieldset>)}</div>}
      </>}
      {parisPriceError && <p className="publish-pricing-alert" role="alert">{parisPriceError}</p>}
    </section>}
  </section>;
}
