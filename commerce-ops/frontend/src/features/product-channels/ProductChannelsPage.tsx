import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ApiError, apiRequest } from "../../shared/api/client";
import { ErrorState, LoadingState } from "../../shared/components/States";
import { loadProductWorkspace, type ProductWorkspace } from "../publish-draft/publishTarget";
import {
  displayStatus, isCurrentSnapshot, packagingSummary, parseListingDetail, parseProductChannelIndex,
  remoteStatus, safeChannelUrl, safePictureUrl, snapshotValues,
  type ChannelListing, type ListingDetail, type UnknownRecord,
} from "./productChannelsDomain";
import "./productChannels.css";

export type ProductChannelsPageProps = { productKey: string };
const names: Record<string, string> = { mercado_libre: "美客多", paris: "Paris" };
const listingModes: Record<string, string> = { one_listing_with_variations: "一个 Listing · 多个渠道变体", one_listing_per_sku: "每个 SKU 单独建立 Listing" };
const lifecycle: Record<string, string> = { active: "本地已发布", stopping: "本地下架中", stopped: "本地已停用", archived: "本地已归档", external_deleted: "渠道已删除" };
const errorText = (error: unknown) => error instanceof ApiError ? error.message : "渠道状态读取失败，请核对后重试。";
const stringValue = (values: UnknownRecord, ...keys: string[]) => {
  for (const key of keys) {
    const value = values[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
};
const value = (values: UnknownRecord, ...keys: string[]) => {
  for (const key of keys) if (Object.prototype.hasOwnProperty.call(values, key)) return values[key];
  return null;
};
const fact = (label: string, raw: unknown) => <div className="pc-fact" key={label}><dt>{label}</dt><dd>{raw === null || raw === undefined || raw === "" ? "未知" : String(raw)}</dd></div>;
const fmtTime = (raw: unknown) => typeof raw === "string" && raw ? raw.replace("T", " ").replace("+00:00", " UTC") : "—";

export function ProductChannelsPage({ productKey }: ProductChannelsPageProps) {
  const [index, setIndex] = useState<ReturnType<typeof parseProductChannelIndex>>(null);
  const [selectedChannel, setSelectedChannel] = useState("");
  const [details, setDetails] = useState<Map<string, ListingDetail | null>>(new Map());
  const [detailErrors, setDetailErrors] = useState<Map<string, string>>(new Map());
  const [loading, setLoading] = useState(true);
  const [loadingDetails, setLoadingDetails] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [loadedProductKey, setLoadedProductKey] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [gallery, setGallery] = useState<{ title: string; urls: string[]; historical: boolean } | null>(null);
  const [productWorkspace, setProductWorkspace] = useState<{ productKey: string; data: ProductWorkspace | null }>({ productKey: "", data: null });
  const historyRef = useRef(new Map<string, UnknownRecord>());
  const identity = `${productKey}\u001f${refresh}`;
  const skuFacts = useMemo(() => {
    const facts = new Map<string, { label: string; active: boolean }>();
    for (const style of productWorkspace.productKey === productKey ? productWorkspace.data?.styles ?? [] : []) for (const variant of style.variants) {
      if (typeof variant.internal_sku !== "string" || !variant.internal_sku) continue;
      const dimensions = variant.dimensions ?? {};
      const color = dimensions.color;
      const size = dimensions.size;
      const otherDimensions = Object.entries(dimensions).filter(([key, item]) => key !== "color" && key !== "size" && item !== null && item !== undefined && item !== "")
        .map(([key, item]) => `${key} ${String(item)}`);
      const label = [style.name || style.style_key, `颜色 ${color === null || color === undefined || color === "" ? "未知" : String(color)}`, `尺码 ${size === null || size === undefined || size === "" ? "未知" : String(size)}`, ...otherDimensions].filter(Boolean).join(" · ");
      facts.set(variant.internal_sku, { label, active: (!style.status || style.status === "active") && (!variant.status || variant.status === "active") });
    }
    return facts;
  }, [productKey, productWorkspace]);

  const listingEndpoint = `/api/v1/channel/products/${encodeURIComponent(productKey)}/listings`;
  const loadIndex = useCallback(async (signal: AbortSignal) => {
    try {
      const payload = await apiRequest<unknown>(listingEndpoint, { signal });
      if (signal.aborted) return;
      const parsed = parseProductChannelIndex(payload, productKey);
      if (!parsed) throw new Error("服务返回的渠道关联数据格式无法识别，请刷新后核对。");
      setIndex(parsed);
      setLoadedProductKey(productKey);
      setLoadError("");
      setSelectedChannel((current) => parsed.listings.some((row) => row.channel === current) ? current : parsed.listings[0]?.channel ?? "");
      setLoading(false);
      setDetails(new Map()); setDetailErrors(new Map());
      setLoadingDetails(parsed.listings.length > 0);
    } catch (error) {
      if (signal.aborted) return;
      setLoadedProductKey(productKey); setLoading(false); setLoadError(errorText(error));
    }
  }, [listingEndpoint, productKey]);

  useEffect(() => {
    const controller = new AbortController();
    void Promise.resolve().then(() => loadIndex(controller.signal));
    return () => controller.abort();
  }, [identity, loadIndex]);

  useEffect(() => {
    let live = true;
    setProductWorkspace({ productKey, data: null });
    void loadProductWorkspace(productKey).then((data) => {
      if (live) setProductWorkspace({ productKey, data });
    }).catch(() => {
      if (live) setProductWorkspace({ productKey, data: null });
    });
    return () => { live = false; };
  }, [productKey, refresh]);

  useEffect(() => {
    if (!index || !selectedChannel || loadedProductKey !== productKey) return;
    const controller = new AbortController();
    const requestedChannel = selectedChannel;
    let live = true;
    const rows = index.listings.filter((row) => row.channel === requestedChannel);
    const nextDetails = new Map<string, ListingDetail | null>();
    const nextErrors = new Map<string, string>();
    let cursor = 0;
    const worker = async () => {
      while (cursor < rows.length) {
        const current = rows[cursor++];
        if (!current) break;
        const key = listingIdentity(current);
        try {
          const path = `/api/v1/channel/listings/${encodeURIComponent(current.channel_account_key)}/${encodeURIComponent(current.listing_key)}`;
          const payload = await apiRequest<unknown>(path, { signal: controller.signal });
          if (controller.signal.aborted) return;
          const parsed = parseListingDetail(payload, current);
          if (!parsed) throw new Error("渠道返回的 Listing 身份或快照不匹配。");
          nextDetails.set(key, parsed);
          if (parsed.query?.snapshot && typeof parsed.query.snapshot === "object") historyRef.current.set(key, parsed.query.snapshot as UnknownRecord);
        } catch (error) {
          if (controller.signal.aborted) return;
          nextErrors.set(key, errorText(error));
          const old = historyRef.current.get(key);
          nextDetails.set(key, old ? { listing: current, plan: null, submissions: [], query: { query_status: "failed", snapshot_is_stale: true, snapshot: old } } : null);
        }
      }
    };
    void Promise.all([worker(), worker(), worker()]).then(() => {
      if (!live || controller.signal.aborted) return;
      setDetails(nextDetails); setDetailErrors(nextErrors); setLoadingDetails(false);
    });
    return () => { live = false; controller.abort(); };
  }, [index, selectedChannel, loadedProductKey, productKey]);

  const channelRows = useMemo(() => index?.listings.filter((row) => row.channel === selectedChannel) ?? [], [index, selectedChannel]);
  const accountByKey = useMemo(() => new Map((index?.accounts ?? []).map((account) => [account.channel_account_key, account])), [index]);

  if ((loading && (loadedProductKey !== productKey || !index)) || loadedProductKey !== productKey) return <main id="main" tabIndex={-1} className="pc-page"><LoadingState>正在读取商品渠道关联…</LoadingState></main>;
  if (loadError && loadedProductKey === productKey && !index) return <main id="main" tabIndex={-1} className="pc-page"><ErrorState>{loadError}</ErrorState><button type="button" className="pc-button pc-primary" onClick={() => { setLoading(true); setRefresh((n) => n + 1); }}>重新读取</button></main>;

  const accountGroups = new Map<string, ChannelListing[]>();
  for (const row of channelRows) accountGroups.set(row.channel_account_key, [...(accountGroups.get(row.channel_account_key) ?? []), row]);

  return <main id="main" tabIndex={-1} className="pc-page">
    <header className="pc-header"><div><h1>店铺</h1></div><button type="button" className="pc-button" onClick={() => { setLoading(true); setLoadingDetails(false); setLoadError(""); setIndex(null); setDetails(new Map()); setRefresh((n) => n + 1); }} disabled={loading || loadingDetails}>重新读取</button></header>
    {loadError && <p className="pc-alert" role="alert">{loadError}</p>}
    {index && index.listings.length > 0 ? <>
      <nav className="pc-tabs" role="tablist" aria-label="渠道">{[...new Set(index.listings.map((row) => row.channel))].map((channel) => <button type="button" role="tab" key={channel} aria-selected={selectedChannel === channel} className={selectedChannel === channel ? "is-active" : ""} onClick={() => { if (channel === selectedChannel) return; setDetails(new Map()); setDetailErrors(new Map()); setLoadingDetails(true); setSelectedChannel(channel); }}>{names[channel] ?? channel} <span>{index.listings.filter((row) => row.channel === channel).length}</span></button>)}</nav>
      <p className="pc-query-status" role="status" aria-live="polite">{loadingDetails ? `正在查询 ${channelRows.length} 个 ${names[selectedChannel] ?? selectedChannel} Listing…` : `已完成 ${names[selectedChannel] ?? selectedChannel} 查询；失败项保留历史快照并明确标注。`}</p>
      {accountGroups.size === 0 && !loadingDetails && <div className="pc-empty">该渠道暂无关联 Listing。</div>}
      {[...accountGroups].map(([accountKey, listings]) => <section className="pc-account" key={accountKey}>
        <h2>{accountByKey.get(accountKey)?.display_name ?? accountKey}<small>{accountKey}</small></h2>
        {selectedChannel === "mercado_libre" && <Link className="pc-account-link" to={`/channel/content?channel_account_key=${encodeURIComponent(accountKey)}&product_key=${encodeURIComponent(productKey)}`}>编辑已发布标题与描述</Link>}
        {accountByKey.get(accountKey)?.status === "disabled" && <p className="pc-note">账号已停用，未发起渠道请求。</p>}
        {renderListingGroups(listings, details, detailErrors, setGallery, skuFacts)}
      </section>)}
    </> : <section className="pc-empty"><strong>该商品暂无关联渠道或 Listing。</strong><p>没有本地渠道关联记录；本页不会推断平台商品状态。</p></section>}
    {gallery && <div className="pc-lightbox" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setGallery(null); }}><section role="dialog" aria-modal="true" aria-label={gallery.title} className="pc-gallery"><header><div><strong>{gallery.title}</strong><span>{gallery.historical ? "历史图片" : "渠道返回的图片"}</span></div><button type="button" aria-label="关闭图片" onClick={() => setGallery(null)}>×</button></header><div>{gallery.urls.map((url) => <img key={url} src={url} alt="渠道商品图片" referrerPolicy="no-referrer" />)}</div></section></div>}
  </main>;
}

function listingIdentity(listing: ChannelListing) { return `${listing.channel_account_key}/${listing.listing_key}/${listing.external_listing_id ?? ""}`; }

function renderListingGroups(rows: ChannelListing[], details: Map<string, ListingDetail | null>, errors: Map<string, string>, setGallery: (value: { title: string; urls: string[]; historical: boolean } | null) => void, skuFacts: Map<string, { label: string; active: boolean }>) {
  const families = new Map<string, ChannelListing[]>(); const independent: ChannelListing[] = [];
  for (const listing of rows) {
    const family = listing.channel === "mercado_libre" ? stringValue(snapshotValues(details.get(listingIdentity(listing))?.query), "family_id") : "";
    if (family) families.set(family, [...(families.get(family) ?? []), listing]); else independent.push(listing);
  }
  const card = (row: ChannelListing) => <ListingCard key={listingIdentity(row)} listing={row} detail={details.get(listingIdentity(row)) ?? null} error={errors.get(listingIdentity(row))} setGallery={setGallery} skuFacts={skuFacts} />;
  const removed = (row: ChannelListing) => {
    if (row.lifecycle_status === "external_deleted") return true;
    const key = listingIdentity(row); const detail = details.get(key);
    if (!isCurrentSnapshot(row, detail, Boolean(errors.get(key)))) return false;
    const values = snapshotValues(detail?.query); const status = remoteStatus(values);
    return status === "deleted" || String(value(values, "sub_status") ?? "").split(",").map((part) => part.trim()).includes("deleted");
  };
  const familyNode = (family: string, members: ChannelListing[]) => {
    const active = members.filter((row) => !removed(row)); const deleted = members.filter(removed);
    return <details className="pc-family" key={family}><summary><strong>{active.length ? `商品组 · 当前 ${active.length} 条链接` : "已删除 Family 组"}</strong><span>Family ID {family}{deleted.length ? ` · 已删除 ${deleted.length}` : ""}</span></summary>{active.map(card)}{deleted.length > 0 && <details className="pc-details pc-history"><summary>此 Family 的已删除链接（{deleted.length}）</summary>{deleted.map(card)}</details>}</details>;
  };
  const activeIndependent = independent.filter((row) => !removed(row)); const deletedIndependent = independent.filter(removed);
  return <div className="pc-listings">
    {[...families].map(([family, listings]) => familyNode(family, listings))}
    {activeIndependent.map(card)}
    {deletedIndependent.length > 0 && <details className="pc-details pc-history"><summary>已删除或历史链接（{deletedIndependent.length}）</summary>{deletedIndependent.map(card)}</details>}
  </div>;
}

function ListingCard({ listing, detail, error, setGallery, skuFacts }: { listing: ChannelListing; detail: ListingDetail | null; error?: string; setGallery: (value: { title: string; urls: string[]; historical: boolean } | null) => void; skuFacts: Map<string, { label: string; active: boolean }> }) {
  const values = snapshotValues(detail?.query); const current = isCurrentSnapshot(listing, detail, Boolean(error));
  const historical = Boolean(detail?.query?.snapshot_is_stale) || Boolean(error && detail?.query?.snapshot);
  const status = remoteStatus(values); const subStatuses = String(value(values, "sub_status") ?? "").split(",").map((item) => item.trim());
  const deleted = listing.lifecycle_status === "external_deleted" || (current && (status === "deleted" || subStatuses.includes("deleted")));
  const paris = listing.channel === "paris";
  const isPaused = current && (status === "paused" || subStatuses.includes("paused_by_seller"));
  const statusLabel = !listing.external_listing_id ? "尚未发布／未关联外部 ID" : deleted ? "渠道已删除" : isPaused && status !== "paused" ? "暂停（卖家暂停）" : current && status === "under_review" && subStatuses.includes("forbidden") ? "平台已停用（under_review + forbidden）" : status ? displayStatus(String(status).toLowerCase(), !current) : "渠道状态未知";
  const href = safeChannelUrl(value(values, "permalink", "url", "permalink_url"), listing.channel);
  const localSkuLabel = (sku: string) => {
    const fact = skuFacts.get(sku);
    return fact?.active && fact.label ? fact.label : "本地规格未知";
  };
  const memberLines = listing.members.map((member) => member.packaging_kind === "fixed_bundle"
    ? `${member.packaging_name || "固定组合"} · ${member.sale_identity || "组合身份未知"}`
    : [member.internal_sku, member.variant_key && member.variant_key !== member.internal_sku ? member.variant_key : ""].filter(Boolean).join(" · ") || "SKU 身份未知");
  const localSpecs = listing.members.flatMap((member) => member.packaging_kind === "fixed_bundle"
    ? (member.components ?? []).map((component) => `${component.quantity} × ${component.internal_sku} · ${localSkuLabel(component.internal_sku)}`)
    : member.internal_sku ? [`${member.internal_sku} · ${localSkuLabel(member.internal_sku)}`] : ["内部 SKU 未知 · 本地规格未知"]);
  const queryLabel = !listing.external_listing_id ? "尚未发布/未关联外部 ID，未发起渠道查询。" : error && detail?.query?.snapshot ? `实时查询失败；以下为历史快照（${fmtTime((detail.query.snapshot as UnknownRecord).observed_at)}），不代表当前渠道状态。` : error ? `实时查询失败：${error}；没有可用历史快照。` : !detail ? "没有可用渠道快照。" : current ? `实时查询成功 · ${fmtTime(detail.query?.queried_at)}` : detail.query?.snapshot ? `实时查询失败 · 以下为历史快照（${fmtTime((detail.query.snapshot as UnknownRecord).observed_at)}），不代表当前渠道状态。` : "实时查询失败 · 没有可用历史快照。";

  return <article className={`pc-listing ${deleted ? "is-deleted" : ""}`}>
    <header className="pc-listing-head"><div><p className="pc-listing-kicker">Listing {listing.external_listing_id ?? listing.listing_key}</p><h3>{memberLines.slice(0, 2).join("；") || "未关联 SKU"}</h3><p className="pc-muted">{packagingSummary(listing)} · {listingModes[String(listing.listing_mode)] ?? "Listing 结构未知"}</p><p className="pc-muted" aria-label="本地商品规格">本地商品规格：{localSpecs.join("；")}（来源：本地商品结构）</p></div><span className={`pc-badge ${current && status === "active" ? "is-active" : deleted ? "is-deleted" : historical ? "is-history" : ""}`}>{statusLabel}</span></header>
    <p className={`pc-query ${error ? "is-error" : current ? "is-current" : ""}`}>{queryLabel}</p>
    <details className="pc-details"><summary>关联信息</summary><p className="pc-local-state"><span>本地生命周期</span>{lifecycle[listing.lifecycle_status] ?? `本地状态（${listing.lifecycle_status || "未知"}）`} <span>关联来源</span>{listing.origin === "external_association" ? "人工关联（外部来源）" : listing.origin === "native_publish" ? "本地发布" : "来源未知"}</p></details>
    {typeof listing.inventory_management_status === "string" && <p className="pc-note">库存关联：{listing.inventory_management_status === "unreconciled" ? "尚未纳入本地库存管理" : listing.inventory_management_status === "managed" ? "已纳入本地库存管理" : `状态未知（${listing.inventory_management_status}）`}</p>}
    {href && <a className="pc-outbound" href={href} target="_blank" rel="noopener noreferrer">打开渠道链接</a>}
    {Object.keys(values).length > 0 && <details className="pc-details"><summary>{historical ? "查看历史渠道快照" : "查看价格、库存与图片"}</summary>{paris ? <ParisFacts values={values} historical={historical} setGallery={setGallery} /> : <MercadoFacts listing={listing} values={values} historical={historical} setGallery={setGallery} />}</details>}
    {listing.origin === "external_association" && <ExternalAssociationInfo listing={listing} detail={detail} />}
    {detail?.query?.mapping_needs_review === true && <p className="pc-alert" role="alert">远端关键资料与关联时证据不同；当前关联映射需要人工复核。此页面不会修改远端商品或本地映射。</p>}
    <details className="pc-details"><summary>关联来源与包装快照</summary><dl>{fact("来源商品 Revision", listing.source_revision_id)}{fact("来源计划", listing.created_from_plan_id)}{fact("替代 Listing", listing.supersedes_listing_key)}{listing.frozen_plan_members?.flatMap((member, index) => [fact(`冻结销售身份 ${index + 1}`, member.sale_identity ?? member.internal_sku), fact(`冻结售价 ${index + 1}`, member.price_clp === undefined ? null : `${String(member.price_clp)} CLP`), fact(`冻结发布数量 ${index + 1}`, member.publish_quantity), fact(`每套件数 ${index + 1}`, member.units_per_sale), member.packaging_kind === "fixed_bundle" ? fact(`组合组成 ${index + 1}`, Array.isArray(member.components) ? member.components.map((part) => `${String(part.quantity)} × ${String(part.internal_sku)}`).join("；") : null) : null])}</dl></details>
  </article>;
}

function MercadoFacts({ listing, values, historical, setGallery }: { listing: ChannelListing; values: UnknownRecord; historical: boolean; setGallery: (value: { title: string; urls: string[]; historical: boolean } | null) => void }) {
  const sub = String(value(values, "sub_status") ?? "").split(",").map((part) => part.trim()).filter(Boolean);
  const reasons = moderationReasons(values);
  return <>
    {listing.members.length === 0 && <dl className="pc-facts">{fact("价格", withCurrency(value(values, "price", "price_cl"), value(values, "currency_id", "currency")))}{fact("可售", value(values, "available_quantity", "available_units", "quantity"))}{fact("已售", value(values, "sold_quantity"))}</dl>}
    {sub.length > 0 && <p className="pc-note">平台状态细项：{sub.map((token) => subLabels[token] ? `${subLabels[token]}（${token}）` : `未知（${token}）`).join("，")}</p>}
    {reasons && <section className="pc-moderation"><h4>平台审核信息</h4>{reasons.status}<p>{reasons.rows.length ? "官方审核原因（原文）" : "本次未返回具体审核原因；这不表示商品已通过审核。"}</p>{reasons.rows.map((row, i) => <article key={i}><strong>{row.code || "平台原因"}</strong><p>官方原因原文：{row.reason || "平台未返回原因正文"}</p>{row.remedy && <p>官方办法：{row.remedy}</p>}{row.evidence.length > 0 && <details><summary>查看平台命中位置</summary><ul>{row.evidence.map((item, j) => <li key={j}>{item.section ? `${item.section}：` : "命中内容："}{item.text}</li>)}</ul></details>}</article>)}</section>}
    {listing.members.length > 1 && <details className="pc-details"><summary>Listing 公共图片</summary><PictureStrip values={values} idsValue="picture_ids" countValue="pictures_count" channel="mercado_libre" title="Listing 公共图片" historical={historical} setGallery={setGallery} /></details>}
    <div className="pc-variants">{listing.members.map((member) => <section className="pc-variant" key={member.member_key}><h4>{member.internal_sku ?? "SKU 未知"}<small>{member.variant_key ?? "变体信息未知"}{member.external_variant_id ? ` · 外部变体 ${member.external_variant_id}` : ""}</small></h4>{member.external_variant_id ? <dl className="pc-facts">{fact("价格", withCurrency(value(values, `variation.${member.external_variant_id}.price`), value(values, `variation.${member.external_variant_id}.currency_id`) ?? value(values, "currency_id", "currency")))}{fact("可售", value(values, `variation.${member.external_variant_id}.available_quantity`, `variation.${member.external_variant_id}.available_units`, `variation.${member.external_variant_id}.quantity`))}{fact("已售", value(values, `variation.${member.external_variant_id}.sold_quantity`))}{fact("渠道 SKU", value(values, `variation.${member.external_variant_id}.seller_sku`))}</dl> : listing.members.length === 1 ? <dl className="pc-facts">{fact("价格", withCurrency(value(values, "price", "price_cl"), value(values, "currency_id", "currency")))}{fact("可售", value(values, "available_quantity", "available_units", "quantity"))}{fact("已售", value(values, "sold_quantity"))}{fact("渠道 SKU", member.seller_sku)}</dl> : <p className="pc-note">此变体没有外部变体 ID，价格和库存不能按该成员确认。</p>}<PictureStrip values={values} idsValue={member.external_variant_id ? `variation.${member.external_variant_id}.picture_ids` : "picture_ids"} countValue={member.external_variant_id ? `variation.${member.external_variant_id}.pictures_count` : "pictures_count"} channel="mercado_libre" title={`${member.variant_key || member.internal_sku || "商品"} 图片`} historical={historical} setGallery={setGallery} /></section>)}</div>
    <details className="pc-details"><summary>更多平台信息</summary><dl className="pc-facts">{fact("平台状态", remoteStatus(values))}{fact("sub_status", sub.join(", "))}{fact("UP ID", value(values, "user_product_id"))}{fact("Family ID", value(values, "family_id"))}{fact("Catalog Product ID", value(values, "catalog_product_id"))}{fact("标签", value(values, "tags"))}</dl></details>
  </>;
}

function ParisFacts({ values, historical, setGallery }: { values: UnknownRecord; historical: boolean; setGallery: (value: { title: string; urls: string[]; historical: boolean } | null) => void }) {
  const count = safeCount(values["paris.variant.count"]);
  const shown = Math.min(count, 100);
  const approval = stringValue(values, "paris.product.approval"); const state = stringValue(values, "paris.product.status");
  const reasons = parisReasons(values, "paris.product") ?? (approval.toLowerCase() === "rejected" ? [] : null);
  const channels = Array.from({ length: Math.min(safeCount(values["paris.channel.count"]), 20) }, (_, i) => stringValue(values, `paris.channel.${i}.name`)).filter(Boolean).map((item) => item === "Marketplace" ? "Paris" : item === "Marketplace_Easy" ? "Easy" : item);
  const imageSource = stringValue(values, "paris.product.image_source");
  return <><section className="pc-paris-product"><h4>Paris 商品 · {channels.length ? [...new Set(channels)].join(" · ") : "渠道未知"}</h4><dl className="pc-facts">{fact("商品 ID", value(values, "paris.product.external_id"))}{fact("商品名称", value(values, "paris.product.name"))}{fact("Seller SKU", value(values, "paris.product.seller_sku"))}{fact("审批", approval ? displayStatus(approval.toLowerCase(), historical) : null)}{fact("状态", state ? displayStatus(state.toLowerCase(), historical) : null)}{fact("Family", value(values, "paris.product.family_name"))}{fact("类目", value(values, "paris.product.category_name"))}{fact("库存查询", value(values, "stock_query_status"))}</dl>{imageSource && <p className="pc-note">商品图来源：{imageSource === "first_variant" ? "首个变体代表图" : imageSource}</p>}<PictureStrip values={values} prefix="paris.product.image" countValue="paris.product.image_count" channel="paris" title="Paris 商品图片" historical={historical} setGallery={setGallery} />{reasons && <ReasonBlock title="商品拒因" status={historical ? "历史拒因" : "官方拒因"} rows={reasons} />}</section>
    {count > 0 ? <section className="pc-paris-variants"><h4>Paris 变体 {count > shown ? `（展示前 ${shown} 项，共 ${count} 项）` : `（${shown} 项）`}</h4>{Array.from({ length: shown }, (_, i) => { const prefix = `paris.variant.${i}`; const approvalState = stringValue(values, `${prefix}.approval`); const vReasons = parisReasons(values, prefix) ?? (approvalState.toLowerCase() === "rejected" ? [] : null); return <article className="pc-variant" key={i}><h5>{stringValue(values, `${prefix}.name`) || `变体 ${i + 1}`}<small>{[stringValue(values, `${prefix}.color`) && `颜色 ${stringValue(values, `${prefix}.color`)}`, stringValue(values, `${prefix}.size`) && `尺码 ${stringValue(values, `${prefix}.size`)}`].filter(Boolean).join(" · ") || "颜色／尺码未知"}</small></h5><dl className="pc-facts">{fact("Cencosud SKU", value(values, `${prefix}.official_sku`))}{fact("Seller SKU", value(values, `${prefix}.seller_sku`))}{fact("库存", Number.isSafeInteger(values[`${prefix}.stock`]) ? `${String(values[`${prefix}.stock`])} 件` : values.stock_query_status === "unavailable" ? "查询受限 · 未知" : null)}{fact("审批", value(values, `${prefix}.approval`) ? displayStatus(String(values[`${prefix}.approval`]).toLowerCase(), historical) : null)}{fact("状态", value(values, `${prefix}.status`) ? displayStatus(String(values[`${prefix}.status`]).toLowerCase(), historical) : null)}</dl><PictureStrip values={values} prefix={`${prefix}.image`} countValue={`${prefix}.image_count`} channel="paris" title={`Paris 变体 ${i + 1} 图片`} historical={historical} setGallery={setGallery} />{vReasons && <ReasonBlock title="变体拒因" status={historical ? "历史拒因" : "官方拒因"} rows={vReasons} />}</article>; })}</section> : <p className="pc-note">查询快照没有提供 Paris 变体详情。</p>}
  </>;
}

const subLabels: Record<string, string> = { out_of_stock: "缺货", paused_by_seller: "卖家暂停", waiting_for_patch: "待修改", forbidden: "平台已停用", held: "平台审核中", picture_download_pending: "等待下载图片", picture_downloading_pending: "等待图片下载", pending_documentation: "待补充材料" };
function withCurrency(amount: unknown, currency: unknown) { return amount === null || amount === undefined ? null : `${String(amount)}${currency ? ` ${String(currency)}` : ""}`; }
function safeCount(raw: unknown) { return Number.isSafeInteger(raw) && Number(raw) >= 0 ? Number(raw) : 0; }
function moderationReasons(values: UnknownRecord) {
  if (!Object.prototype.hasOwnProperty.call(values, "moderation.query_status")) return null;
  const queryStatus = values["moderation.query_status"]; const count = Math.min(safeCount(values["moderation.count"]), 5);
  const rows = Array.from({ length: count }, (_, index) => { const prefix = `moderation.${index}`; const evidenceCount = Math.min(safeCount(values[`${prefix}.evidence_count`]), 5); return { code: stringValue(values, `${prefix}.code`), reason: stringValue(values, `${prefix}.reason`), remedy: stringValue(values, `${prefix}.remedy`), evidence: Array.from({ length: evidenceCount }, (_, i) => ({ section: stringValue(values, `${prefix}.evidence.${i}.section`), text: stringValue(values, `${prefix}.evidence.${i}.text`) })) }; }).filter((row) => row.code || row.reason || row.remedy || row.evidence.length);
  return { status: queryStatus === "failed" ? `审核原因查询失败${values["moderation.error_code"] ? `（${String(values["moderation.error_code"])}）` : ""}。${count ? "以下原因可能是历史记录。" : "暂时无法取得官方原因。"}` : queryStatus === "succeeded" ? "官方审核原因" : "审核信息状态未知。", rows };
}
function parisReasons(values: UnknownRecord, prefix: string) {
  const count = Math.min(safeCount(values[`${prefix}.rejection_count`]), 20); if (!count) return null;
  return Array.from({ length: count }, (_, index) => ({ code: stringValue(values, `${prefix}.rejection.${index}.code`), reason: stringValue(values, `${prefix}.rejection.${index}.message`), remedy: "", evidence: [] })).filter((row) => row.code || row.reason);
}
function ExternalAssociationInfo({ listing, detail }: { listing: ChannelListing; detail: ListingDetail | null }) {
  const mappings = listing.members;
  return <section className="pc-moderation"><h4>人工关联来源</h4><p>此记录来自已有渠道商品的人工关联，不是本系统的发布记录；本地库存管理状态未接管。</p><dl className="pc-facts">{fact("关联时远端指纹", listing.remote_fingerprint)}{fact("关联时间", fmtTime(listing.created_at))}{fact("关联操作者", listing.created_by)}{fact("实时关联状态", detail?.query?.query_status === "succeeded" ? detail.query?.mapping_needs_review ? "远端资料变化，映射待复核" : "远端资料与关联证据一致" : "实时核对未知")}</dl>{mappings.length > 0 && <ul>{mappings.map((row, index) => { const mapping = row && typeof row === "object" ? row as UnknownRecord : {}; return <li key={index}>{String(mapping.external_variation_id ?? "单件外部商品")} → {String(mapping.internal_sku ?? "内部 SKU 未知")}{mapping.variant_key ? `（${String(mapping.variant_key)}）` : ""}</li>; })}</ul>}</section>;
}
function ReasonBlock({ title, status, rows }: { title: string; status: string; rows: Array<{ code: string; reason: string; remedy: string; evidence: Array<{ section: string; text: string }> }> }) { return <section className="pc-moderation"><h4>{title}</h4><p>{status}</p>{rows.length ? rows.map((row, index) => <article key={index}><strong>{row.code || "拒因"}</strong><p>官方原因原文：{row.reason || "平台未返回原因正文"}</p>{row.remedy && <p>官方办法：{row.remedy}</p>}</article>) : <p>官方未返回拒绝原因。</p>}</section>; }

function PictureStrip({ values, idsValue, countValue, prefix, channel, title, historical, setGallery }: { values: UnknownRecord; idsValue?: string; countValue: string; prefix?: string; channel: string; title: string; historical: boolean; setGallery: (value: { title: string; urls: string[]; historical: boolean } | null) => void }) {
  const ids = prefix ? Array.from({ length: Math.min(safeCount(values[countValue]), 20) }, (_, index) => `${prefix}.${index}.url`)
    .map((key) => values[key]).filter((item) => typeof item === "string") as string[]
    : String(values[idsValue ?? ""] ?? "").split(",").map((id) => id.trim()).filter(Boolean).slice(0, 20).map((id) => values[`picture.${id}.url`]).filter((item) => typeof item === "string") as string[];
  const urls = ids.map((item) => safePictureUrl(item, channel)).filter((item): item is string => Boolean(item));
  const count = prefix ? safeCount(values[countValue]) : safeCount(values[countValue]);
  return <section className="pc-pictures" aria-label={title}><h5>{title} · {count ? `${count} 张${historical ? " · 历史" : ""}` : "平台未返回可用图片"}</h5>{urls.length > 0 ? <button type="button" className="pc-picture-preview" onClick={() => setGallery({ title, urls, historical })} aria-label={`查看 ${title}`}><img src={urls[0]} alt="" loading="lazy" referrerPolicy="no-referrer" />查看 {urls.length} 张图片</button> : <span className="pc-note">{count > 0 ? "图片地址未返回或不在可信域名内。" : "未返回可用图片。"}</span>}</section>;
}
