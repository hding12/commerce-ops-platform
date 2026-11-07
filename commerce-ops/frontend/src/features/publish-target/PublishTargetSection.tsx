import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { z } from "zod";
import { apiRequest } from "../../shared/api/client";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import { skuOptionsOf, skuLabelText, type SkuOption } from "../publish-draft/publishTarget";
import { parseHeroes, parsePackagings, parseWorkspace, type HeroVersion, type PackagingItem, type TargetData, type Workspace } from "./targetSchema";
import { publishTargetIssues } from "./targetDomain";
import "./publishTarget.css";

const memberSchema = z.object({
  internal_sku: z.string().nullable().optional(),
  sale_identity: z.string().optional(),
  variant_key: z.string().nullable().optional(),
  variant_id: z.string().nullable().optional(),
  price: z.union([z.string(), z.number()]).optional(),
  qty: z.union([z.string(), z.number()]).optional(),
  units: z.union([z.string(), z.number()]).optional(),
}).passthrough();
type SelectedMember = z.infer<typeof memberSchema>;
export type SelectionCache = Map<string, Map<string, SelectedMember>>;

type Props = {
  snapshot: PublishDraftSnapshot;
  onChange: (next: PublishDraftSnapshot) => void;
  onStalenessChange?: (state: "checking" | "current" | "stale" | "error", key: string) => void;
  validationKey?: string;
  channel: string;
  draftId?: string;
  selectionCache?: SelectionCache;
  disabled?: boolean;
};

const own = (value: object, key: string) => Object.prototype.hasOwnProperty.call(value, key);
const text = (value: unknown) => typeof value === "string" ? value : typeof value === "number" ? String(value) : "";
const record = (value: unknown): Record<string, unknown> => value && typeof value === "object" && !Array.isArray(value)
  ? value as Record<string, unknown> : {};
const selectedMembers = (snapshot: PublishDraftSnapshot): SelectedMember[] => Array.isArray(snapshot.selected)
  ? snapshot.selected.map((member) => memberSchema.safeParse(member)).filter((row) => row.success).map((row) => row.data)
  : [];

function contextKey(snapshot: PublishDraftSnapshot, channel: string): string {
  return JSON.stringify([channel, text(snapshot.accountKey), text(snapshot.productKey), text(snapshot.revisionId)]);
}

function selectionScope(snapshot: PublishDraftSnapshot, channel: string, draftId: string): string {
  return JSON.stringify([draftId, contextKey(snapshot, channel)]);
}

function selectionMemberKey(snapshot: PublishDraftSnapshot, internalSku: string): string {
  return JSON.stringify([text(snapshot.packagingId), snapshot.packagingVersion ?? null, internalSku]);
}

function packageKey(item: PackagingItem): string {
  return `${item.packaging_id}\u001f${item.version}`;
}

function saleKey(packagingId: string, version: number): string {
  return `${packagingId}-v${version}`;
}

function currentPackaging(snapshot: PublishDraftSnapshot, data: TargetData): PackagingItem | null {
  const id = text(snapshot.packagingId);
  if (!id) return null;
  const version = snapshot.packagingVersion;
  if (typeof version !== "number") return null;
  return data.packagings.find((item) => item.packaging_id === id && item.version === version) ?? null;
}

function selectedOptions(workspace: Workspace, packaging: PackagingItem | null): SkuOption[] {
  const options = skuOptionsOf(workspace);
  if (!packaging || packaging.kind === "fixed_bundle") return packaging?.kind === "fixed_bundle" ? [] : options;
  const allowed = new Set(packaging.internal_skus);
  return options.filter((option) => allowed.has(option.internal_sku));
}

function defaultHero(channel: string, selected: SelectedMember[], options: SkuOption[], heroes: HeroVersion[]): string {
  const requiredIds = options.filter((option) => selected.some((member) => member.internal_sku === option.internal_sku))
    .map((option) => option.variant_id).filter((id): id is string => Boolean(id));
  const ready = heroes.filter((hero) => hero.status === "ready");
  const covers = ready.filter((hero) => requiredIds.length > 0
    && requiredIds.every((id) => hero.bindings.some((binding) => binding.variant_id === id)))
    .sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
  const hint = channel === "paris" ? "paris" : channel === "mercado_libre" ? "ml" : "";
  return (hint ? covers.find((hero) => `${hero.hero_version_id} ${hero.version_name || ""}`.toLowerCase().includes(hint)) : null)
    ?.hero_version_id || covers[0]?.hero_version_id || "";
}

function initialSnapshot(snapshot: PublishDraftSnapshot, data: TargetData, channel: string): PublishDraftSnapshot {
  if (text(snapshot.revisionId) && snapshot.revisionId !== data.workspace.revision_id) return snapshot;
  const packaging = currentPackaging(snapshot, data);
  const hasSelection = own(snapshot, "selected");
  let selected = selectedMembers(snapshot);
  if (!hasSelection) {
    if (packaging?.kind === "fixed_bundle") {
      selected = [{ internal_sku: null, sale_identity: saleKey(packaging.packaging_id, packaging.version),
        variant_key: null, price: "", qty: "1", units: String(packaging.units_per_sale) }];
    } else {
      selected = selectedOptions(data.workspace, packaging).map((option) => ({
        internal_sku: option.internal_sku, sale_identity: option.internal_sku,
        variant_id: option.variant_id, variant_key: option.variant_key,
        price: "", qty: "1", units: String(packaging?.units_per_sale || 1),
      }));
    }
  }
  const next: PublishDraftSnapshot = {
    ...snapshot,
    revisionId: text(snapshot.revisionId) || data.workspace.revision_id,
    selected: selected as unknown as PublishDraftSnapshot["selected"],
  };
  if (!own(snapshot, "heroRef")) {
    next.heroRef = packaging?.kind === "fixed_bundle" ? ""
      : packaging?.kind === "uniform" ? packaging.hero_version_id || ""
        : defaultHero(channel, selected, skuOptionsOf(data.workspace), data.heroes);
  }
  return next;
}

export function PublishTargetSection({ snapshot, onChange, onStalenessChange, validationKey, channel, draftId = "", selectionCache, disabled = false }: Props) {
  const snapshotRef = useRef(snapshot);
  const callbackRef = useRef(onChange);
  const disabledRef = useRef(disabled);
  const localCacheRef = useRef<SelectionCache>(new Map());
  const cache = selectionCache ?? localCacheRef.current;
  const initializedRef = useRef("");
  const productKey = text(snapshot.productKey);
  const requestKey = contextKey(snapshot, channel);
  const cacheScope = selectionScope(snapshot, channel, draftId);
  const [data, setData] = useState<TargetData | null>(null);
  const [loadError, setLoadError] = useState<{ key: string; message: string } | null>(null);
  const [reload, setReload] = useState(0);
  const [pendingPackaging, setPendingPackaging] = useState<{ key: string; value: string } | null>(null);
  const [confirmTargetReview, setConfirmTargetReview] = useState(false);

  useLayoutEffect(() => {
    snapshotRef.current = snapshot;
    callbackRef.current = onChange;
    disabledRef.current = disabled;
  }, [disabled, onChange, snapshot]);

  useEffect(() => {
    if (text(snapshot.productKey)) {
      const scopedCache = cache.get(cacheScope) ?? new Map<string, SelectedMember>();
      cache.set(cacheScope, scopedCache);
      for (const member of selectedMembers(snapshot)) {
        if (member.internal_sku) scopedCache.set(selectionMemberKey(snapshot, member.internal_sku), member);
      }
    }
  }, [cache, cacheScope, snapshot]);

  useEffect(() => {
    if (!productKey) return;
    const controller = new AbortController();
    const key = requestKey;
    const base = `/api/v1/products/${encodeURIComponent(productKey)}`;
    Promise.all([
      apiRequest(`${base}/media-workspace`, { signal: controller.signal }).then(parseWorkspace),
      apiRequest(`${base}/sales-packagings`, { signal: controller.signal }).then((value) => parsePackagings(value, productKey)),
      apiRequest(`${base}/hero-versions`, { signal: controller.signal }).then((value) => parseHeroes(value, productKey)),
    ]).then(([workspace, packagingRead, heroes]) => {
      if (controller.signal.aborted || contextKey(snapshotRef.current, channel) !== key) return;
      if (workspace.product_key !== productKey) throw new Error("商品工作区返回的商品身份与当前目标不一致。");
      const loaded: TargetData = { key, workspace, packagings: packagingRead.items,
        packagingRevisionId: packagingRead.currentRevisionId, heroes };
      setData(loaded);
      setLoadError(null);
    }).catch((error: unknown) => {
      if (controller.signal.aborted || contextKey(snapshotRef.current, channel) !== key) return;
      setLoadError({ key, message: error instanceof Error ? error.message : "发布目标读取失败；草稿快照已保留。" });
    });
    return () => controller.abort();
  }, [channel, productKey, reload, requestKey]);

  const currentData = data?.key === requestKey ? data : null;
  const revisionDrift = Boolean(currentData && text(snapshot.revisionId)
    && snapshot.revisionId !== currentData.workspace.revision_id);
  const packagingRevisionDrift = Boolean(currentData?.packagingRevisionId
    && currentData.packagingRevisionId !== currentData.workspace.revision_id);

  useEffect(() => {
    if (!currentData || disabled || disabledRef.current || revisionDrift || packagingRevisionDrift
        || initializedRef.current === requestKey) return;
    const next = initialSnapshot(snapshotRef.current, currentData, channel);
    initializedRef.current = requestKey;
    if (JSON.stringify(next) !== JSON.stringify(snapshotRef.current)) {
      snapshotRef.current = next;
      callbackRef.current(next);
    }
  }, [channel, currentData, disabled, packagingRevisionDrift, requestKey, revisionDrift]);

  const members = selectedMembers(snapshot);
  const packaging = currentData ? currentPackaging(snapshot, currentData) : null;
  const options = currentData ? selectedOptions(currentData.workspace, packaging) : [];
  const optionBySku = useMemo(() => new Map((currentData ? skuOptionsOf(currentData.workspace) : [])
    .map((option) => [option.internal_sku, option])), [currentData]);
  const availablePackaging = useMemo(() => currentData?.packagings ?? [], [currentData]);
  const issues = publishTargetIssues(snapshot, currentData);
  const currentHero = text(snapshot.heroRef);
  const eligiblePackageSkuSet = useMemo(() => new Set(currentData
    ? skuOptionsOf(currentData.workspace).map((option) => option.internal_sku) : []), [currentData]);
  const isReadOnly = disabled || !currentData || revisionDrift || packagingRevisionDrift;

  const emit = (patch: Record<string, unknown>) => {
    if (disabledRef.current || !currentData) return;
    const latest = snapshotRef.current;
    if (contextKey(latest, channel) !== currentData.key
        || (text(latest.revisionId) && latest.revisionId !== currentData.workspace.revision_id)
        || (currentData.packagingRevisionId && currentData.packagingRevisionId !== currentData.workspace.revision_id)) return;
    const next = { ...latest, ...patch } as PublishDraftSnapshot;
    snapshotRef.current = next;
    callbackRef.current(next);
  };

  const toggleSku = (option: SkuOption, checked: boolean) => {
    const latest = snapshotRef.current;
    const current = selectedMembers(latest);
    if (packaging?.kind === "fixed_bundle") return;
    if (checked) {
      const cached = cache.get(cacheScope)?.get(selectionMemberKey(latest, option.internal_sku));
      const restored = cached ? { ...cached, internal_sku: option.internal_sku, sale_identity: option.internal_sku,
        variant_id: option.variant_id, variant_key: option.variant_key,
        units: String(packaging?.units_per_sale || 1) } : {
        internal_sku: option.internal_sku, sale_identity: option.internal_sku, variant_id: option.variant_id,
        variant_key: option.variant_key, price: "", qty: "1", units: String(packaging?.units_per_sale || 1),
      };
      emit({ selected: [...current.filter((member) => member.internal_sku !== option.internal_sku), restored] });
      return;
    }
    const removed = current.find((member) => member.internal_sku === option.internal_sku);
    if (removed) {
      const scopedCache = cache.get(cacheScope) ?? new Map<string, SelectedMember>();
      scopedCache.set(selectionMemberKey(latest, option.internal_sku), removed);
      cache.set(cacheScope, scopedCache);
    }
    emit({ selected: current.filter((member) => member.internal_sku !== option.internal_sku) });
  };

  const selectPackaging = (value: string, confirmed = false) => {
    if (isReadOnly || disabledRef.current) return;
    const nextPackage = availablePackaging.find((item) => packageKey(item) === value) ?? null;
    if (value && !nextPackage) return;
    const nextId = nextPackage?.packaging_id || "";
    const nextVersion = nextPackage?.version ?? null;
    if (nextId === text(snapshotRef.current.packagingId)
        && (nextPackage ? nextVersion === snapshotRef.current.packagingVersion : snapshotRef.current.packagingVersion == null)) return;
    const memberSet = nextPackage?.kind === "uniform" ? new Set(nextPackage.internal_skus)
      : nextPackage?.kind === "fixed_bundle" ? new Set(nextPackage.internal_skus) : null;
    if (nextPackage && [...(memberSet ?? [])].some((sku) => !eligiblePackageSkuSet.has(sku))) return;
    if (!confirmed) {
      setPendingPackaging({ key: requestKey, value });
      return;
    }
    setPendingPackaging(null);
    cache.get(cacheScope)?.clear();
    const nextSelected: SelectedMember[] = nextPackage?.kind === "fixed_bundle" ? [{
      internal_sku: null,
      sale_identity: saleKey(nextPackage.packaging_id, nextPackage.version),
      variant_key: null,
      price: "", qty: "1", units: String(nextPackage.units_per_sale),
    }] : selectedOptions(currentData!.workspace, nextPackage).map((option) => ({
      internal_sku: option.internal_sku, sale_identity: option.internal_sku,
      variant_id: option.variant_id, variant_key: option.variant_key,
      price: "", qty: "1", units: String(nextPackage?.units_per_sale || 1),
    }));
    const next: Record<string, unknown> = {
      packagingId: nextId,
      packagingVersion: nextVersion,
      selected: nextSelected,
      heroRef: nextPackage?.kind === "uniform" ? nextPackage.hero_version_id || ""
        : nextPackage?.kind === "fixed_bundle" ? ""
          : defaultHero(channel, nextSelected, skuOptionsOf(currentData!.workspace), currentData!.heroes),
    };
    if (nextPackage?.kind === "fixed_bundle") {
      next.modeValue = "one_listing_per_sku";
      next.variationDims = [];
      next.variationAttributes = {};
      next.variationAttributeSources = {};
      const attributes = { ...record(snapshotRef.current.categoryAttributes) };
      const sources = { ...record(snapshotRef.current.attributeSources) };
      if (sources.SIZE_GRID_ID === "published_listing") {
        delete attributes.SIZE_GRID_ID;
        delete sources.SIZE_GRID_ID;
        next.categoryAttributes = attributes;
        next.attributeSources = sources;
      }
    }
    emit(next);
  };

  const chooseHero = (heroId: string) => {
    emit({ heroRef: heroId });
  };

  const effectiveLoadError = !productKey ? "缺少商品身份，无法读取发布目标。"
    : loadError?.key === requestKey ? loadError.message : "";
  const loading = Boolean(productKey && !currentData && !effectiveLoadError);
  const savedPackagingMissing = Boolean(text(snapshot.packagingId) && !packaging && currentData);
  const selectedPackageValue = savedPackagingMissing ? "saved-unavailable" : packaging ? packageKey(packaging) : "";
  const selectedSkuSet = new Set(members.map((member) => text(member.internal_sku)).filter(Boolean));
  const coverableHeroes = currentData?.heroes.filter((hero) => hero.status === "ready") ?? [];
  const missingSkus = packaging && packaging.kind === "uniform"
    ? packaging.internal_skus.filter((sku) => !eligiblePackageSkuSet.has(sku))
    : packaging?.kind === "fixed_bundle" ? packaging.internal_skus.filter((sku) => !eligiblePackageSkuSet.has(sku)) : [];
  const unavailableMembers = members.filter((member) => member.internal_sku && !eligiblePackageSkuSet.has(member.internal_sku));
  const staleTarget = Boolean(currentData && (revisionDrift || packagingRevisionDrift || unavailableMembers.length
    || (text(snapshot.packagingId) && !packaging)));
  const targetStatus = effectiveLoadError ? "error" : !currentData ? "checking" : staleTarget ? "stale" : "current";
  useEffect(() => { onStalenessChange?.(targetStatus, validationKey ?? requestKey); }, [onStalenessChange, requestKey, targetStatus, validationKey]);

  const nextPackagingForReview = text(snapshot.packagingId)
    ? currentData?.packagings.filter((item) => item.packaging_id === text(snapshot.packagingId))
      .sort((left, right) => right.version - left.version)[0] ?? null
    : null;
  const activeSkuSet = new Set(currentData ? skuOptionsOf(currentData.workspace).map((option) => option.internal_sku) : []);
  const packageSkuSet = nextPackagingForReview && nextPackagingForReview.kind !== "fixed_bundle"
    ? new Set(nextPackagingForReview.internal_skus) : null;
  const retainedReviewSkus = members.filter((member) => member.internal_sku && activeSkuSet.has(member.internal_sku)
    && (!packageSkuSet || packageSkuSet.has(member.internal_sku))).map((member) => member.internal_sku as string);
  const retainedReviewSkuSet = new Set(retainedReviewSkus);
  const removedReviewSkus = members.map((member) => member.internal_sku).filter((sku): sku is string => typeof sku === "string" && sku.length > 0 && !retainedReviewSkuSet.has(sku));
  const oldPackageLabel = text(snapshot.packagingId)
    ? `${text(snapshot.packagingId)} · v${text(snapshot.packagingVersion) || "未知版本"}` : "单件销售";
  const currentPackageLabel = nextPackagingForReview
    ? `${nextPackagingForReview.packaging_id} · v${nextPackagingForReview.version}`
    : text(snapshot.packagingId) ? "目录中不存在，将改为单件销售" : "单件销售";

  const reviewCurrentData = () => {
    if (!currentData || disabledRef.current || packagingRevisionDrift) return;
    const currentUnits = nextPackagingForReview?.kind === "uniform" ? nextPackagingForReview.units_per_sale : 1;
    const retained = members.filter((member) => member.internal_sku && retainedReviewSkuSet.has(member.internal_sku))
      .map((member) => ({ ...member, price: "", qty: "", units: String(currentUnits) }));
    const next = { ...snapshot, revisionId: currentData.workspace.revision_id,
      ...(nextPackagingForReview ? { packagingId: nextPackagingForReview.packaging_id, packagingVersion: nextPackagingForReview.version }
        : { packagingId: "", packagingVersion: null }),
      selected: (nextPackagingForReview?.kind === "fixed_bundle" ? [{ internal_sku: null,
        sale_identity: saleKey(nextPackagingForReview.packaging_id, nextPackagingForReview.version), variant_key: null,
        price: "", qty: "", units: String(nextPackagingForReview.units_per_sale) }] : retained) as PublishDraftSnapshot["selected"],
      heroRef: "" } as PublishDraftSnapshot;
    snapshotRef.current = next;
    callbackRef.current(next);
    setConfirmTargetReview(false);
    setReload((value) => value + 1);
  };

  return <section className="publish-target" aria-labelledby="publish-target-heading">
    <div className="publish-target__heading">
      <div><p className="publish-target__eyebrow">第 1 步 · 发布目标</p><h2 id="publish-target-heading">商品、销售方式与主图</h2></div>
      <span className="publish-target__count">{members.length} 项已选</span>
    </div>
    <p className="publish-target__intro">账号和商品身份由上一步锁定。此处只读取本地商品资料与销售包装，不会创建计划或发送渠道请求。</p>
    <dl className="publish-target__identity">
      <div><dt>渠道账号</dt><dd>{text(snapshot.accountKey) || "未选择"}</dd></div>
      <div><dt>商品</dt><dd>{text(snapshot.productKey) || "未选择"}</dd></div>
      <div><dt>草稿 Revision</dt><dd>{text(snapshot.revisionId) || "读取后记录"}</dd></div>
      <div><dt>当前资料 Revision</dt><dd>{currentData?.workspace.revision_id || (loading ? "读取中…" : "未读取")}</dd></div>
    </dl>

    {loading && <p className="publish-target__state" role="status">正在读取商品 SKU、销售包装和主图版本…</p>}
    {effectiveLoadError && <div className="publish-target__error" role="alert"><span>{effectiveLoadError}</span>
      {productKey && <button type="button" disabled={disabled} onClick={() => { setLoadError(null); setReload((value) => value + 1); }}>重新读取</button>}</div>}
    {revisionDrift && <p className="publish-target__error" role="alert">草稿基于 Revision {text(snapshot.revisionId)}，当前商品为 {currentData?.workspace.revision_id}。原快照保留；此处不会自动更新 Revision 或成员。</p>}
    {packagingRevisionDrift && <p className="publish-target__error" role="alert">销售包装目录与商品工作区读取时的 Revision 不一致。包装内容保留且暂不可编辑，请重新读取。</p>}
    {staleTarget && <div className="publish-target__error" role="alert"><strong>草稿目标资料已变化，暂停后续提交。</strong>
      <span>核对当前 Revision、销售包装版本和活动 SKU 后，按当前资料重新确认目标；售价、数量和主图会清空，标题、描述及手工属性保留。</span>
      <button type="button" disabled={disabled || !currentData || packagingRevisionDrift} onClick={() => setConfirmTargetReview(true)}>按当前资料重新复核</button></div>}
    {confirmTargetReview && currentData && <div role="alertdialog" aria-labelledby="target-review-title" aria-describedby="target-review-details" className="publish-target__warning">
      <h3 id="target-review-title">确认按当前商品资料重建草稿目标</h3>
      <div id="target-review-details"><p>Product Revision：{text(snapshot.revisionId) || "未知"} → {currentData.workspace.revision_id}</p>
        <p>销售包装：{oldPackageLabel} → {currentPackageLabel}</p>
        <p>保留 SKU：{retainedReviewSkus.length ? retainedReviewSkus.join("、") : "无"}</p>
        <p>移除 SKU：{removedReviewSkus.length ? removedReviewSkus.join("、") : "无"}</p>
        <p>确认后清空所有保留项的售价、数量及主图；手工标题、描述和有效属性保留。</p></div>
      <button type="button" onClick={() => setConfirmTargetReview(false)}>取消</button>{" "}
      <button type="button" disabled={disabled} onClick={reviewCurrentData}>确认并重建目标</button></div>}

    {currentData && <>
      <fieldset className="publish-target__packaging" disabled={isReadOnly}>
        <legend>销售方式</legend>
        <label htmlFor="publish-target-packaging">每个计划选择一种销售方式</label>
        <select id="publish-target-packaging" value={selectedPackageValue}
          onChange={(event) => selectPackaging(event.target.value)}>
          <option value="">单件销售 · 逐个内部 SKU</option>
          {availablePackaging.map((item) => <option key={packageKey(item)} value={packageKey(item)} disabled={item.kind !== "fixed_bundle" && item.internal_skus.some((sku) => !eligiblePackageSkuSet.has(sku)) || item.kind === "fixed_bundle" && item.internal_skus.some((sku) => !eligiblePackageSkuSet.has(sku))}>
            {item.kind === "fixed_bundle" ? `${item.name} · 固定组合 · ${item.units_per_sale} 件`
              : `${item.units_per_sale} 件装 · ${item.internal_skus.length} 个规格`}
          </option>)}
          {savedPackagingMissing && <option value="saved-unavailable" disabled>{text(snapshot.packagingId)} · 原包装待核对</option>}
        </select>
        {pendingPackaging?.key === requestKey && <div role="alertdialog" aria-labelledby="packaging-confirm-title" aria-describedby="packaging-confirm-body" className="publish-target__warning">
          <h3 id="packaging-confirm-title">确认更换销售方式</h3>
          <p id="packaging-confirm-body">商品和渠道账号会保留。更换后将重建销售成员、重置售价与数量，并重新选择主图；固定组合还会清除 SKU 变体属性。请确认后重新核对价格。</p>
          <button type="button" onClick={() => setPendingPackaging(null)}>保留当前方式</button>{" "}
          <button type="button" onClick={() => selectPackaging(pendingPackaging.value, true)}>确认更换</button>
        </div>}
        {savedPackagingMissing && <small className="publish-target__warning">已保存包装 ID / 版本暂不在当前目录中，未替换。请选择一个有效方式以继续。</small>}
        {packaging && <p className="publish-target__package-note">{packaging.kind === "fixed_bundle"
          ? `固定组合版本 v${packaging.version} · ${packaging.components.map((component) => `${component.quantity} × ${component.internal_sku}`).join("；")}`
          : `${packaging.units_per_sale} 件均匀包装 · ${packaging.internal_skus.length} 个适用 SKU · 版本 v${packaging.version}`}</p>}
        {missingSkus.length > 0 && <p className="publish-target__warning">包装引用的 SKU 当前不可用：{missingSkus.join("、")}。原值保留，请核对资料版本。</p>}
      </fieldset>

      {packaging?.kind !== "fixed_bundle" && <fieldset className="publish-target__skus" disabled={isReadOnly || Boolean(packaging && missingSkus.length)}>
        <legend>可发布 SKU</legend>
        <p>新建目标默认选择当前活动 SKU；草稿恢复按已保存成员显示。取消后在本次编辑中重新勾选可恢复原价格和数量。</p>
        {options.length === 0 && <span className="publish-target__warning">当前销售方式没有可用的活动 SKU。</span>}
        <ul>{options.map((option) => <li key={option.internal_sku}>
          <label><input type="checkbox" aria-label={`${option.internal_sku} · ${skuLabelText(option)}`} checked={selectedSkuSet.has(option.internal_sku)}
            onChange={(event) => toggleSku(option, event.target.checked)} />
            <strong>{skuLabelText(option)}</strong></label><code>{option.internal_sku}</code>
        </li>)}</ul>
        {members.filter((member) => !member.internal_sku || !optionBySku.has(member.internal_sku)
          || (packaging?.kind === "uniform" && !packaging.internal_skus.includes(member.internal_sku))).map((member, index) => {
          const key = member.sale_identity || member.internal_sku || `unknown-${index}`;
          const outsidePackage = Boolean(member.internal_sku && packaging?.kind === "uniform"
            && !packaging.internal_skus.includes(member.internal_sku));
          return <div className="publish-target__unknown-sku" key={key}>
            <span><strong>{text(key)}</strong> · {outsidePackage ? "SKU 不在当前包装范围" : "原 SKU 不在当前活动工作区"}；保留草稿值</span>
            {!isReadOnly && <button type="button" onClick={() => emit({ selected: selectedMembers(snapshotRef.current)
              .filter((item) => (item.sale_identity || item.internal_sku) !== key) })}>移除此成员</button>}
          </div>;
        })}
      </fieldset>}

      {packaging?.kind === "fixed_bundle" && <section className="publish-target__bundle" aria-label="固定组合成员">
        <div><span className="publish-target__badge">固定组合 · v{packaging.version}</span><h3>{packaging.name}</h3>
          <p>一个独立销售成员 · {packaging.units_per_sale} 件 · 图片来自组合配置</p></div>
        <ul>{packaging.components.map((component) => <li key={component.internal_sku}>
          <span>{component.internal_sku}</span><strong>× {component.quantity}</strong>
        </li>)}</ul>
        <code className="publish-target__sale-identity">{saleKey(packaging.packaging_id, packaging.version)}</code>
      </section>}

      <fieldset className="publish-target__hero" disabled={isReadOnly || packaging?.kind === "fixed_bundle" || packaging?.kind === "uniform"}>
        <legend>主图版本</legend>
        {packaging?.kind === "fixed_bundle" ? <>
          <p>固定组合使用包装配置中的主图和详情图，不选择单件 Hero 版本。</p>
          <p className={packaging.publish_readiness?.ready ? "publish-target__ready" : "publish-target__warning"}>
            {packaging.publish_readiness?.ready ? "组合图片已就绪" : "组合图片待补齐或复核"}
          </p>
        </> : packaging?.kind === "uniform" ? <>
          <label htmlFor="publish-target-hero">由销售包装绑定</label>
          <select id="publish-target-hero" value={packaging.hero_version_id || ""} disabled>
            <option value={packaging.hero_version_id || ""}>{packaging.hero_version_id || "包装未绑定主图"}</option>
          </select>
          <p>此包装的 Hero 身份固定，不会用其他图片版本替换。</p>
        </> : <>
          <label htmlFor="publish-target-hero">选择覆盖所有已选 SKU 的 READY 版本</label>
          <select id="publish-target-hero" value={currentHero} onChange={(event) => chooseHero(event.target.value)}>
            <option value="">选择主图版本…</option>
            {coverableHeroes.map((hero) => <option key={hero.hero_version_id} value={hero.hero_version_id}>
              {hero.version_name ? `${hero.version_name}（${hero.hero_version_id}）` : hero.hero_version_id}
            </option>)}
            {currentHero && !coverableHeroes.some((hero) => hero.hero_version_id === currentHero)
              && <option value={currentHero}>{currentHero} · 原值待核对</option>}
          </select>
          <p>{coverableHeroes.length ? "当前主图必须覆盖所有已选 SKU。" : "没有就绪的主图版本。"}</p>
        </>}
      </fieldset>

      {issues.length > 0 && <ul className="publish-target__issues" aria-label="目标核对结果">
        {issues.map((issue) => <li key={issue}>{issue}</li>)}
      </ul>}
      {issues.length === 0 && <p className="publish-target__ready" role="status">发布目标、成员身份与主图条件已通过本地核对。</p>}
    </>}
  </section>;
}
