import { CatalogStock } from "./CatalogStock";
import { stockSchema, stockRank } from "./catalogStockModel";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { FormEvent, ImgHTMLAttributes, ReactNode } from "react";
import { Link, useLocation, useNavigate, useNavigationType } from "react-router-dom";
import { z } from "zod";
import { ApiError, apiRequest } from "../../shared/api/client";
import {
  categoryBelongs, categoryLabel, categoryPathIds, catalogEnvelopeSchema, classificationBody, listingDetailEnvelopeSchema, productListingsEnvelopeSchema, publicationsEnvelopeSchema, sortProducts,
  validateCategoryResult, validateClassificationResult, validateTaxonomy,
  type Category, type Product, type ProductListings, type PublicationSummary, type Taxonomy,
} from "./productsListDomain";
import { ratingText } from "../product-performance/reviewRating";
import "./productsList.css";

const CATALOG_API = "/api/v1/products/catalog";
const TAXONOMY_API = "/api/v1/catalog/classifications";
const CATEGORY_API = "/api/v1/catalog/categories";
const PENDING_KEY = "commerce-ops.catalog-classification.pending.v1";
const PAGE_SIZE = 24;
const FIRST_ROW = 5;
type Pending = { actor: string; endpoint: string; action: "classify" | "category"; bodyText: string; key: string };
type RouteState = { query: string; category: string; page: number; view: "active" | "archived" };

function readRoute(search: string): RouteState {
  const params = new URLSearchParams(search);
  const page = Number(params.get("page") || 1);
  return { query: params.get("q") || "", category: params.get("category") || "", page: Number.isInteger(page) && page > 0 ? page : 1, view: params.get("view") === "archived" ? "archived" : "active" };
}
function routeSearch(search: string, state: RouteState): string {
  const params = new URLSearchParams(search);
  for (const [key, value] of [["q", state.query], ["category", state.category], ["page", state.page > 1 ? String(state.page) : ""], ["view", state.view === "archived" ? "archived" : ""]] as const) {
    if (value) params.set(key, value); else params.delete(key);
  }
  const query = params.toString();
  return query ? `?${query}` : "";
}
function readActorKey(): string | null {
  const value = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim();
  return value && value !== "anonymous" && value !== "unknown" ? value : null;
}
function pendingKey(actor: string) { return `${PENDING_KEY}.${encodeURIComponent(actor)}.${encodeURIComponent(location.pathname)}`; }
function validatePending(value: unknown, actor: string): Pending | null {
  const schema = z.object({ actor: z.string().min(1), endpoint: z.enum([TAXONOMY_API, CATEGORY_API]), action: z.enum(["classify", "category"]), bodyText: z.string().min(1), key: z.string().min(1) }).strict();
  const parsed = schema.safeParse(value);
  if (!parsed.success || parsed.data.actor !== actor || parsed.data.action !== (parsed.data.endpoint === TAXONOMY_API ? "classify" : "category")) return null;
  try {
    const body: unknown = JSON.parse(parsed.data.bodyText);
    const bodySchema = parsed.data.action === "classify"
      ? z.object({ updates: z.array(z.object({ product_key: z.string().min(1), category_id: z.string().min(1).nullable(), expected_version: z.number().int().nonnegative() }).strict()).min(1), change_reason: z.literal("web_catalog_classification") }).strict()
      : z.object({ category_id: z.string().min(1), parent_id: z.string().min(1).nullable(), label: z.string().min(1).max(120), sort_order: z.number().int().nonnegative(), expected_taxonomy_version: z.number().int().positive() }).strict();
    if (!bodySchema.safeParse(body).success) return null;
    if (parsed.data.action === "category") {
      const categoryBody = body as { category_id: string; parent_id: string | null; label: string; sort_order: number; expected_taxonomy_version: number };
      if (!categoryBody.label.trim()) return null;
    }
    return parsed.data;
  } catch { return null; }
}
function readPendingState(actor = readActorKey()): { pending: Pending | null; invalid: boolean } {
  if (!actor) return { pending: null, invalid: false };
  try {
    const raw = sessionStorage.getItem(pendingKey(actor));
    if (!raw) return { pending: null, invalid: false };
    const pending = validatePending(JSON.parse(raw), actor);
    return pending ? { pending, invalid: false } : { pending: null, invalid: true };
  } catch { return { pending: null, invalid: true }; }
}
function savePending(pending: Pending): boolean {
  const actor = readActorKey();
  if (!actor || actor !== pending.actor || !validatePending(pending, actor)) return false;
  try { const key = pendingKey(actor); const value = JSON.stringify(pending); sessionStorage.setItem(key, value); return sessionStorage.getItem(key) === value; } catch { return false; }
}
function clearPending(actor = readActorKey()) { if (!actor) return; try { sessionStorage.removeItem(pendingKey(actor)); } catch { /* storage may be blocked */ } }
const newKey = () => crypto.randomUUID?.() ?? `catalog-${Date.now()}-${Math.random().toString(16).slice(2)}`;
const productType = (key?: string | null) => key === "alfombras" ? "地垫 / ALFOMBRA LIMPIA PIE" : key === "ai-unclassified" ? "未分类" : key ? `未知类型（${key}）` : "未分类";
const statusName: Record<string, string> = { active: "启用中", stopping: "停售中", stopped: "已停售", archived: "已归档" };
const channelName: Record<string, string> = { mercado_libre: "美客多", paris: "Paris" };
const lifecycleName: Record<string, string> = { active: "本地已发布", paused: "本地已暂停", closed: "本地已关闭", stopped: "本地已停止", archived: "本地已归档", external_deleted: "本地标记为渠道已删除", stopping: "本地下架中" };
const remoteStatusName: Record<string, string> = { active: "在线", paused: "暂停", closed: "已关闭", under_review: "审核中", inactive: "未激活", not_yet_active: "尚未激活", stopped: "已停止", deleted: "已删除" };
const titleError = (error: unknown) => error instanceof Error ? error.message : "读取失败，请稍后重试。";
function safeChannelUrl(value: unknown, channel: string): string | null {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    const allowed = channel === "mercado_libre" ? ["mercadolibre.cl", "mercadolibre.com"] : channel === "paris" ? ["paris.cl"] : [];
    return /^https?:$/.test(url.protocol) && !url.username && !url.password && allowed.some((host) => url.hostname === host || url.hostname.endsWith(`.${host}`)) ? url.href : null;
  } catch { return null; }
}
function formatTime(value: unknown): string {
  if (typeof value !== "string" || !Number.isFinite(Date.parse(value))) return "时间未知";
  return new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" }).format(new Date(value));
}
type ObservationValues = Record<string, string | number>;
function ObservationImages({ urls, channel, label }: { urls: unknown[]; channel: string; label: string }) {
  const safe = urls.flatMap((value) => {
    if (typeof value !== "string") return [];
    try {
      const url = new URL(value);
      const allowed = channel === "paris" ? url.hostname === "cl-cenco-pim-static.ecomm.cencosud.com" : channel === "mercado_libre" && (url.hostname === "mlstatic.com" || url.hostname.endsWith(".mlstatic.com"));
      return allowed && url.protocol === "https:" && !url.username && !url.password && !url.port ? [url.href] : [];
    } catch { return []; }
  });
  return <div className="pl-observation-images">{safe.map((url, index) => <img key={`${url}/${index}`} src={url} alt={`${label} ${index + 1}`} loading="lazy" referrerPolicy="no-referrer" />)}
    {!urls.length ? <p>图片未知：渠道未返回图片地址。</p> : safe.length < urls.length && <p>部分或全部图片不可用：地址未返回或未通过渠道官方域名校验。</p>}</div>;
}
function ListingObservations({ channel, values, members }: { channel: string; values: ObservationValues; members: unknown }) {
  const number = (value: unknown) => typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
  const count = (value: unknown) => Number.isInteger(value) && number(value) !== null ? Math.min(Number(value), 100) : 0;
  if (channel === "paris") {
    const stock = values.stock_query_status === "unavailable" || !["true", 1, "1"].includes(values.stock_visible ?? "") ? null : number(values.stock_units);
    return <section className="pl-observations" aria-label="Paris 渠道观测">
      <p>价格 / 币种未知：当前渠道观测接口未返回价格/币种。</p>
      <p>{stock === null ? "库存未知：渠道未返回可见库存或库存查询不可用。" : `库存汇总：${stock}（仅已返回的可见 SKU）`}</p>
      <p>库存覆盖：{number(values.stock_visible_skus) ?? "未知"} / {number(values.stock_skus) ?? "未知"} 个 SKU；不代表逐变体库存。</p>
      {values["paris.product.image_source"] === "first_variant" && <p>以下为首个变体代表图。</p>}
      <ObservationImages channel={channel} label="渠道商品图" urls={Array.from({ length: count(values["paris.product.image_count"]) }, (_, n) => values[`paris.product.image.${n}.url`])} />
      {Array.from({ length: count(values["paris.variant.count"]) }, (_, index) => {
        const prefix = `paris.variant.${index}.`, id = values[`${prefix}external_id`];
        return <div key={index} className="pl-observation-member"><p>渠道变体：{id || "身份未返回"} · 逐变体库存未知：接口未返回。</p>
          {id ? <ObservationImages channel={channel} label={`渠道变体 ${id}`} urls={Array.from({ length: count(values[`${prefix}image_count`]) }, (_, n) => values[`${prefix}image.${n}.url`])} /> : <p>图片未知：缺少外部变体身份，无法安全匹配。</p>}</div>;
      })}
    </section>;
  }
  if (channel !== "mercado_libre") return <p>当前渠道尚未提供可展示的观测字段。</p>;
  const rows = Array.isArray(members) ? members : [];
  return <section className="pl-observations" aria-label="美客多渠道观测">{!rows.length && <p>价格、可售数量和图片未知：未返回 Listing 成员身份，无法安全匹配。</p>}{rows.map((raw: unknown, index: number) => {
    const member = raw && typeof raw === "object" ? raw as Record<string, unknown> : {};
    const id = typeof member.external_variant_id === "string" && member.external_variant_id ? member.external_variant_id : null;
    const prefix = id ? `variation.${id}.` : rows.length === 1 && member.external_variant_id === null ? "" : null;
    const price = prefix === null ? null : number(values[`${prefix}price`]);
    const quantity = prefix === null ? null : number(values[`${prefix}available_quantity`]);
    const ids = prefix === null ? null : values[`${prefix}picture_ids`];
    const urls = typeof ids === "string" && ids ? ids.split(",").slice(0, 100).map((pictureId) => /^[A-Za-z0-9_-]{1,128}$/.test(pictureId) ? values[`picture.${pictureId}.url`] : undefined) : [];
    return <div className="pl-observation-member" key={index}><p>渠道变体：{id ?? "无外部变体 ID"}</p>
      <p>价格：{price ?? "未知（匹配字段未返回）"} · 币种：{values.currency_id || "未知（接口未返回）"}</p>
      <p>可售数量：{quantity ?? "未知（匹配字段未返回）"}</p>
      <ObservationImages channel={channel} label={`渠道变体 ${id ?? "单成员"}`} urls={urls} /></div>;
  })}</section>;
}

type LiveListing = { payload?: ReturnType<typeof listingDetailEnvelopeSchema.parse>["data"]; failed: boolean };
type DialogState = { productKey: string; channel: string; loadingList: boolean; loadingLive: boolean; error: string; model: ProductListings | null; live: Record<string, LiveListing> };

// Only a same-tab detail departure arms restoration for this history entry.
let detailReturnPosition: { key: string; url: string; actor: string | null; x: number; y: number;
  snapshot?: { products: Product[]; taxonomy: Taxonomy | null; observed: string; role: string };
} | null = null;

const metricSchema = z.object({ data: z.object({
  partial: z.boolean(), start: z.string(), end: z.string(),
  stores: z.array(z.object({key:z.string(), name:z.string(), channel:z.string()})),
  products: z.record(z.string(), z.object({
    stock:stockSchema.optional(), daily:z.array(z.number()), units:z.number(), ml:z.number(), after:z.number().nullable(), after_base:z.number().nonnegative().optional(), after_ml_only:z.boolean().optional(),
    stars:z.number().nullable(), count:z.number(), partial:z.boolean(),
    after_missing:z.array(z.string()).optional(),
    by_store:z.array(z.object({name:z.string(),platform:z.string(),units:z.number()})).optional(),
  })),
}) });
type Metrics = z.infer<typeof metricSchema>["data"];
const sorts = ["最新入库", "销量", "售后订单", "评价星级", "库存"];
function CopyKey({value}:{value:string}) {
  const [status,setStatus]=useState("");
  useEffect(()=>{
    if(!status)return;
    const timer=setTimeout(()=>setStatus(""),2000);
    return ()=>clearTimeout(timer);
  },[status]);
  async function copy(){
    try { await navigator.clipboard.writeText(value); setStatus("已复制"); }
    catch {
      const input=document.createElement("textarea");
      input.value=value;
      input.style.position="fixed";
      input.style.opacity="0";
      const previous=document.activeElement;
      document.body.append(input);
      input.select();
      try { if(!document.execCommand("copy")) throw Error(); setStatus("已复制"); }
      catch { window.prompt("请手动复制商品 key",value); }
      finally {input.remove(); if(previous instanceof HTMLElement)previous.focus();}
    }
  }
  return <button className="pl-copy" type="button" title="复制商品 key" aria-label={"复制 "+value} onClick={copy}>
    <svg width="16" height="16" fill="none" stroke="currentColor" strokeWidth="1.5" viewBox="0 0 20 20" aria-hidden="true"><rect x="6" y="6" width="11" height="12" rx="2"/><path d="M13 4V3a1 1 0 0 0-1-1H3a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h1"/></svg>
    <span role="status">{status}</span></button>;
}

// Chrome may start native lazy images more than a screen ahead. Keep lower
// rows out of the authenticated queue until they approach the viewport.
function CatalogImage({src, ...props}: ImgHTMLAttributes<HTMLImageElement>) {
  const ref = useRef<HTMLImageElement>(null);
  const [requested, setRequested] = useState(false);
  const defer = props.loading === "lazy" && !requested && typeof IntersectionObserver !== "undefined";
  useEffect(() => {
    if (!ref.current || !defer) return;
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        observer.disconnect();
        setRequested(true);
      }
    }, {rootMargin: "450px 0px"});
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [defer]);
  return <img {...props} ref={ref} src={defer ? undefined : src} />;
}

function ChannelShare({m,missing}:{m?:Metrics["products"][string];missing:string}) {
  const total=m?.units??0;
  const ml=m?.ml??0;
  const share=total?100*ml/total:0;
  const percent=(n:number)=>total?(100*n/total).toFixed(1)+"%":"—";
  const summary=!m?"暂无销量数据":!total?"所选期间无销量":
    "ML "+ml+" 件 · "+percent(ml)+"，Paris "+(total-ml)+" 件 · "+percent(total-ml);
  const tip=[summary,...(m?.by_store??[]).map(s=>
    s.platform+" · "+s.name+"   "+s.units+" 件 · "+percent(s.units))].join("\n");
  return <div className="pl-share" role="img" aria-label={tip.replaceAll("\n","，")} title={tip}>
    <span>ML {m?ml:missing}</span><span>Paris {m?total-ml:missing}</span>
    <span className="pl-share-track">{total>0&&<>
      <span style={{width:share+"%"}}/><span style={{width:(100-share)+"%"}}/>
    </>}</span>
  </div>;
}

function CardMetrics({m,path,store,days,loading}:{days:number;m?:Metrics["products"][string];path:string;store:string;loading:boolean}) {
  const max=Math.max(1,...(m?.daily??[]));
  const missing=loading?"…":"—";
  const afterPath=path+"?view=returns&days="+days+(store?"&store="+encodeURIComponent(store):"");
  const gap=!!m?.after_missing?.length;
  const mark=gap&&m?.after!=null?"*":"";
  const label=m?.after_ml_only?"ML ":"";
  const rate=m?.after!=null&&m.after_base?(100*m.after/m.after_base).toFixed(2)+"%"+mark:missing;
  const afterNote=(gap?m?.after_missing?.join("、")+" 数据不完整。":"")+
    (m?.after_ml_only?"仅统计 ML。":"")+(m?.after_base?"已记录售后单 ÷ "+m.after_base+" 单，按店铺和订单去重。":"暂无可计算的订单。");
  return <div className="pl-figures" aria-busy={loading}>
    <Link to={path+"/performance"}><span>销量 <b>{m?m.units.toLocaleString():missing}</b></span>
      {m&&<svg width="42%" height="22" viewBox="0 0 100 26" preserveAspectRatio="none" role="img" aria-label="每日销量"><title>{m.daily.join(" · ")}</title>
      <polyline fill="none" stroke="#007764" strokeWidth="1.5" vectorEffect="non-scaling-stroke" points={m.daily.map((v,i)=>[i*100/Math.max(1,m.daily.length-1),24-v*22/max].join(",")).join(" ")}/></svg>}</Link>
    {!store&&<ChannelShare m={m} missing={missing}/>}
    <Link to={path+"/reviews"} title={m?.partial?"评分总数尚未核实，查看评价详情":"ML 历史评分"}>
      <span>ML 评价</span><strong>{m?ratingText(m.stars,m.count,m.partial):missing}</strong></Link>
    <Link to={afterPath} title={afterNote}><span>{label}售后订单</span>
      <strong>{m?.after==null?missing:m.after+" 单"}{mark}</strong></Link>
    <Link to={afterPath} title={afterNote}><span>{label}售后率</span>
      <strong>{rate}</strong></Link>
  </div>;
}

export function ProductsListPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const navigationType = useNavigationType();
  const route = useMemo(() => readRoute(location.search), [location.search]);
  const [expandedCategories, setExpandedCategories] = useState<Set<string>>(() => new Set());
  const actorKey = readActorKey();
  const role = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content ?? "";
  // One navigation entry, memory only. Never restore write permissions or store data.
  const [initial] = useState(() => {
    const saved = detailReturnPosition;
    if (!actorKey || navigationType !== "POP" || saved?.actor !== actorKey ||
        saved.key !== location.key || saved.url !== location.pathname + location.search ||
        saved.snapshot?.role !== role) return;
    const age = Date.now() - Date.parse(saved.snapshot.observed);
    if (age >= 0 && age < 120_000) return saved.snapshot;
  });
  const [products, setProducts] = useState<Product[]>(initial?.products ?? []);
  const [taxonomy, setTaxonomy] = useState<Taxonomy | null>(initial?.taxonomy ?? null);
  const [publications, setPublications] = useState<Record<string, PublicationSummary>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [catalogObservedAt, setCatalogObservedAt] = useState(initial?.observed ?? "");
  const [taxonomyError, setTaxonomyError] = useState("");
  const [taxonomyLoaded, setTaxonomyLoaded] = useState(Boolean(initial?.taxonomy));
  const [publicationError, setPublicationError] = useState("");
  const [publicationLoaded, setPublicationLoaded] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [targetCategory, setTargetCategory] = useState("");
  const [status, setStatus] = useState("");
  const [pending, setPending] = useState<Pending | null>(() => readPendingState().pending);
  const [pendingInvalid, setPendingInvalid] = useState(() => readPendingState().invalid);
  const [pendingCollapsed, setPendingCollapsed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [editorOpen, setEditorOpen] = useState(false);
  const [editingId, setEditingId] = useState("");
  const [categoryLabelValue, setCategoryLabelValue] = useState("");
  const [categoryParent, setCategoryParent] = useState("");
  const [categoryOrder, setCategoryOrder] = useState("0");
  const [imageFailures, setImageFailures] = useState<Record<string, number>>({});
  const rememberDetailPosition = (event: React.MouseEvent<HTMLAnchorElement>) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    detailReturnPosition = { key: location.key, url: location.pathname + location.search, actor: actorKey, x: window.scrollX, y: window.scrollY,
      snapshot: actorKey && !loading && !error ? { products, observed: catalogObservedAt, role,
        taxonomy: taxonomy && {...taxonomy, can_write:false, can_manage:false} } : undefined };
  };
  const [dialog, setDialog] = useState<DialogState | null>(null);
  const dialogElement = useRef<HTMLDialogElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const triggerElement = useRef<HTMLElement | null>(null);
  const dialogSequence = useRef(0);
  const associationController = useRef<AbortController | null>(null);
  const loadSequence = useRef(0);
  const liveController = useRef<AbortController | null>(null);
  const historyByListing = useRef(new Map<string, { observed_at: string; values: Record<string, string | number> }>());

  const load = useCallback(async (signal?: AbortSignal, preserveCatalogOnError = false) => {
    const sequence = ++loadSequence.current;
    const current = () => !signal?.aborted && sequence === loadSequence.current;
    const taxonomyPromise = apiRequest(TAXONOMY_API, { signal, schema: z.object({ data: z.unknown() }).passthrough() })
      .then((value) => { if (!current()) return; try { setTaxonomy(validateTaxonomy(value)); setTaxonomyError(""); } catch (cause) { setTaxonomy(null); setTaxonomyError(titleError(cause)); } setTaxonomyLoaded(true); }, (reason: unknown) => { if (!current()) return; setTaxonomy(null); setTaxonomyError(titleError(reason)); setTaxonomyLoaded(true); });
    const publicationPromise = apiRequest("/api/v1/channel/catalog-publications", { signal, schema: publicationsEnvelopeSchema })
      .then((value) => { if (!current()) return; setPublications(value.data.products); setPublicationError(""); setPublicationLoaded(true); }, (reason: unknown) => { if (!current()) return; setPublications({}); setPublicationError(titleError(reason)); setPublicationLoaded(false); });
    const catalogResult = await Promise.allSettled([
      apiRequest(CATALOG_API, { signal, schema: z.object({ data: z.object({ items: z.array(z.unknown()) }).passthrough() }).passthrough() }),
    ]).then(([result]) => result);
    if (signal?.aborted || sequence !== loadSequence.current) return;
    if (catalogResult.status === "fulfilled") {
      try {
        const envelope = catalogEnvelopeSchema.parse(catalogResult.value);
        setProducts(sortProducts(envelope.data.items));
        setCatalogObservedAt(new Date().toISOString());
        setError("");
      } catch (cause) { setError(titleError(cause)); if (!preserveCatalogOnError) { setProducts([]); setCatalogObservedAt(""); } }
    } else { setError(titleError(catalogResult.reason)); if (!preserveCatalogOnError) { setProducts([]); setCatalogObservedAt(""); } }
    setLoading(false);
    await Promise.allSettled([taxonomyPromise, publicationPromise]);
  }, []);
  // Initial read synchronizes this view with the mounted route's APIs.
  // eslint-disable-next-line react-hooks/set-state-in-effect
  useEffect(() => { const controller = new AbortController(); void load(controller.signal); return () => controller.abort(); }, [load]);
  // Router location is authoritative for Link clicks and browser back/forward.
  // eslint-disable-next-line react-hooks/set-state-in-effect
  useEffect(() => { setSelected([]); }, [location.key]);
  useEffect(() => () => { associationController.current?.abort(); liveController.current?.abort(); }, []);

  const activeProducts = useMemo(() => products.filter((product) => (product.status === "archived") === (route.view === "archived")), [products, route.view]);
  const itemByKey = useMemo(() => new Map((taxonomy?.items ?? []).map((item) => [item.product_key, item])), [taxonomy]);
  const [order,setOrder] = useState(1);
  const [descending,setDescending] = useState(true);
  const [days,setDays] = useState(30);
  const [store,setStore] = useState("");
  const [result,setResult] = useState<{url:string; data?:Metrics; denied?:boolean}>();
  const [retry,setRetry] = useState(0);
  const metricsUrl = "/api/v1/sales/workbench/catalog-metrics?days="+days+(store?"&store="+encodeURIComponent(store):"");
  const metrics = result?.url===metricsUrl ? result.data : undefined;
  const metricsEnabled = route.view!=="archived" && document.querySelector('meta[name="app-sales-enabled"]')?.getAttribute("content")==="1" && document.querySelector('meta[name="app-role"]')?.getAttribute("content")?.toLowerCase()!=="viewer";
  const visible = metricsEnabled && products.length > 0;
  useEffect(()=>{
    if (!metricsEnabled) return;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => {
      controller.abort();
      setResult({url:metricsUrl});
    }, 15000);
    apiRequest(metricsUrl,{schema:metricSchema, signal:controller.signal}).then(v=>{
      if(!controller.signal.aborted) setResult({url:metricsUrl,data:v.data});
    },e=>{if(!controller.signal.aborted)setResult({url:metricsUrl,denied:e instanceof ApiError && e.status===403});}).finally(()=>window.clearTimeout(timeout));
    return ()=>{window.clearTimeout(timeout);controller.abort();};
  },[metricsEnabled,metricsUrl,retry]);
  const parisOnly = metrics?.stores.find(s=>s.key===store)?.channel==="paris";

  const shown = useMemo(() => {
    const needle = route.query.trim().toLocaleLowerCase();
    const filtered = activeProducts.filter((product) => (!needle || `${product.product_key} ${product.name}`.toLocaleLowerCase().includes(needle))
      && (!route.category || (taxonomy ? categoryBelongs(itemByKey.get(product.product_key), route.category) : false)));
    if (!visible || !order || !metrics) return !visible || order || descending ? filtered : filtered.reverse();
    const value = (p:Product) => {
      const m = metrics.products[p.product_key];
      return m ? [null,m.units,m.after,m.stars,stockRank(m.stock)][order] : null;
    };
    return filtered.sort((a,b)=>{
      const l=value(a), r=value(b);
      if(l==null||r==null) return Number(l==null)-Number(r==null);
      return (descending?r-l:l-r) || (order===3?(metrics.products[b.product_key]?.count??0)-(metrics.products[a.product_key]?.count??0):0);
    });
  }, [activeProducts, itemByKey, route.category, route.query, taxonomy, metrics,order,descending,visible]);
  const shortage=shown.some(p=>stockRank(metrics?.products[p.product_key]?.stock)===0);
  const pageCount = Math.max(1, Math.ceil(shown.length / PAGE_SIZE));
  const currentPage = Math.min(route.page, pageCount);
  const pageStart = (currentPage - 1) * PAGE_SIZE;
  const grid = useRef<HTMLDivElement>(null);
  // Browser-local milestones only. No URLs, actor names or product identifiers.
  const waitingForSort = visible && order !== 0 && result?.url !== metricsUrl;
  const hasCards = !waitingForSort && shown.length > 0;
  useLayoutEffect(() => {
    const saved = detailReturnPosition;
    if (!saved) return;
    if (navigationType !== "POP" || saved.key !== location.key || saved.url !== location.pathname + location.search || saved.actor !== actorKey) {
      detailReturnPosition = null;
      return;
    }
    if (waitingForSort || (loading && !initial) || error) return;
    window.scrollTo({ left: saved.x, top: saved.y, behavior: "instant" });
    detailReturnPosition = null;
  }, [navigationType, location.key, location.pathname, location.search, actorKey, loading, error, initial, waitingForSort]);


  useLayoutEffect(() => {
    if (!performance.mark || !performance.clearMarks) return;
    for (const name of ["start", "cards", "images", "image-error", "metrics"]) {
      performance.clearMarks("catalog:" + name);
    }
    performance.mark("catalog:start");
  }, [location.key]);
  useLayoutEffect(() => {
    if (!hasCards || !grid.current || !performance.mark) return;
    performance.mark("catalog:cards");
    const cards = Array.from(grid.current.querySelectorAll<HTMLElement>(".pl-card")).slice(0, FIRST_ROW);
    const images = cards.filter(card => card.offsetTop === cards[0]?.offsetTop)
      .flatMap(card => Array.from(card.querySelectorAll<HTMLImageElement>(".pl-cover img")));
    let active = true;
    if (images.length && images.every(image => typeof image.decode === "function")) {
      void Promise.allSettled(images.map(image => image.decode())).then(results => {
        if (active) performance.mark(results.every(r => r.status === "fulfilled") ? "catalog:images" : "catalog:image-error");
      });
    }
    return () => { active = false; };
  }, [hasCards, location.key]);
  useLayoutEffect(() => {
    if (metrics && visible) performance.mark?.("catalog:metrics");
  }, [metrics, visible, location.key]);
  const pageTurn = useRef(false);
  const [prefetchFor, setPrefetchFor] = useState("");
  const [prefetchFailures, setPrefetchFailures] = useState<Set<string>>(() => new Set());
  const saveData = (navigator as Navigator & { connection?: { saveData?: boolean } }).connection?.saveData;
  useEffect(() => {
    if (saveData || currentPage >= pageCount || loading || error) return;
    const timer = window.setTimeout(() => setPrefetchFor(location.key), 400);
    return () => window.clearTimeout(timer);
  }, [currentPage, pageCount, location.key, loading, error, saveData]);
  // The gallery sends no-store. Keep the actual keyed image mounted across page turns.
  const lookahead = !saveData && prefetchFor === location.key ? FIRST_ROW : 0;
  const pageProducts = waitingForSort ? [] : shown.slice(pageStart, pageStart + PAGE_SIZE + lookahead);
  const visibleCount = Math.min(PAGE_SIZE, pageProducts.length);
  if (!waitingForSort && !saveData && pageStart > 0) {
    // Retain the previous first row when paging forward, including its decoded images.
    pageProducts.push(...shown.slice(pageStart - PAGE_SIZE, pageStart - PAGE_SIZE + FIRST_ROW));
  }
  useLayoutEffect(() => {
    if (pageTurn.current && !waitingForSort) {
      pageTurn.current = false;
      grid.current?.scrollIntoView?.({ block: "start", behavior: "instant" });
    }
  }, [currentPage, waitingForSort]);
  const writeLocked = loading || !actorKey || Boolean(pending) || pendingInvalid || busy;
  const counts = useMemo(() => {
    const result = new Map<string, number>();
    for (const category of taxonomy?.categories ?? []) result.set(category.category_id, activeProducts.filter((product) => itemByKey.get(product.product_key)?.category_path.includes(category.category_id)).length);
    return result;
  }, [activeProducts, itemByKey, taxonomy]);

  const setRouteValue = (patch: Partial<RouteState>, replace = false) => {
    pageTurn.current = patch.page !== undefined && !("query" in patch || "category" in patch || "view" in patch) && patch.page !== currentPage;
    const next = { ...route, ...patch };
    navigate({ pathname: location.pathname, search: routeSearch(location.search, next), hash: location.hash }, { replace });
    setSelected([]);
  };
  const treeChildren = useMemo(() => {
    const map = new Map<string | null, Category[]>();
    for (const node of [...(taxonomy?.categories ?? [])].sort((a, b) => a.sort_order - b.sort_order || a.label.localeCompare(b.label))) {
      const children = map.get(node.parent_id) ?? []; children.push(node); map.set(node.parent_id, children);
    }
    return map;
  }, [taxonomy]);
  const selectedPath = useMemo(() => route.category && route.category !== "__unclassified__"
    ? categoryPathIds(route.category, taxonomy?.categories ?? []) : [], [route.category, taxonomy?.categories]);
  const [previousPath, setPreviousPath] = useState(selectedPath);
  if (previousPath !== selectedPath) {
    setPreviousPath(selectedPath);
    if (selectedPath.some(id => !expandedCategories.has(id))) {
      setExpandedCategories(new Set([...expandedCategories, ...selectedPath]));
    }
  }
  const flatCategories = useMemo(() => { const out: Category[] = []; const visit = (parent: string | null) => { for (const row of treeChildren.get(parent) ?? []) { out.push(row); visit(row.category_id); } }; visit(null); return out; }, [treeChildren]);

  const submitFrozen = async (request: Pending, classificationUpdates?: ReturnType<typeof classificationBody>["updates"]) => {
    if (busy) return;
    if (!readActorKey() || request.actor !== readActorKey()) { setStatus("当前身份缺失或已变化，无法安全重试此分类请求。请刷新并确认恢复记录。"); return; }
    if (!savePending(request)) { setStatus("浏览器无法保留安全重试记录，请允许本地存储后再保存。"); return; }
    setPending(request); setPendingInvalid(false); setPendingCollapsed(false); setBusy(true); setStatus("正在保存…");
    try {
      const body = JSON.parse(request.bodyText) as Record<string, unknown>;
      const result = await apiRequest(request.endpoint, { method: "POST", body, idempotencyKey: request.key, schema: z.object({ data: z.unknown() }).passthrough() });
      if (request.endpoint === TAXONOMY_API) {
        const updates = classificationUpdates ?? (body.updates as ReturnType<typeof classificationBody>["updates"]);
        const data = validateClassificationResult(result, updates);
        setTaxonomy((old) => old ? { ...old, items: old.items.map((item) => data.items.find((row) => row.product_key === item.product_key) ?? item) } : old);
        setSelected([]); setStatus(data.replayed ? "分类请求已安全重放。" : "商品分类已保存。");
      } else {
        const categoryId = String(body.category_id);
        const data = validateCategoryResult(result, categoryId, Number(body.expected_taxonomy_version));
        setTaxonomy((old) => old ? { ...old, taxonomy_version: data.taxonomy_version, categories: data.categories } : old);
        setEditorOpen(false); setStatus(data.replayed ? "类目请求已安全重放。" : "类目已保存。");
      }
      clearPending(request.actor); setPending(null); setPendingInvalid(false); setPendingCollapsed(false);
    } catch (cause) {
      const error = cause instanceof ApiError ? cause : null;
      const classification = error?.status === 409 || error?.status === 412;
      const rejected = error?.status !== undefined && error.status >= 400 && error.status < 500 && !classification;
      if (classification || rejected) { clearPending(request.actor); setPending(null); setPendingInvalid(false); setPendingCollapsed(false); setStatus(classification ? "数据版本已变化，正在刷新。请重新选择后保存。" : titleError(cause)); if (classification) await load(); }
      else { setStatus("请求结果未知，原请求与幂等键已保留；请用原请求重试，不能新建另一项写入。"); }
    } finally { setBusy(false); }
  };
  const applyClassification = () => {
    if (!readActorKey()) { setStatus("当前身份不可用，无法安全保存分类。"); return; }
    if (!taxonomy?.can_write || !taxonomy.items.length || !selected.length || !targetCategory || pending || pendingInvalid) { setStatus("请确认分类服务可用、选中商品和目标类目；未决或损坏的恢复记录需先处理。"); return; }
    const body = classificationBody(taxonomy.items, targetCategory, selected);
    void submitFrozen({ actor: readActorKey()!, endpoint: TAXONOMY_API, action: "classify", bodyText: JSON.stringify(body), key: newKey() }, body.updates);
  };
  const saveCategory = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!readActorKey()) { setStatus("当前身份不可用，无法安全保存类目。"); return; }
    if (!taxonomy?.can_manage || pending || pendingInvalid || busy) { setStatus("当前不能编辑类目，请刷新权限与分类状态后重试。"); return; }
    const label = categoryLabelValue.trim(); const order = Number(categoryOrder);
    if (!label || label.length > 120 || !Number.isSafeInteger(order) || order < 0) { setStatus("名称须为 1–120 个字符，排序须为非负整数。"); return; }
    const body = { category_id: editingId || `custom-${newKey()}`, parent_id: categoryParent || null, label, sort_order: order, expected_taxonomy_version: taxonomy.taxonomy_version };
    void submitFrozen({ actor: readActorKey()!, endpoint: CATEGORY_API, action: "category", bodyText: JSON.stringify(body), key: newKey() });
  };
  const retryPending = () => { const current = readPendingState(); if (current.invalid) { setPendingInvalid(true); setPending(null); setStatus("当前身份的恢复记录格式无效，不能安全重试或创建新的分类写入。"); return; } if (current.pending) void submitFrozen(current.pending); };

  const fetchLiveListings = async (model: ProductListings, channel: string, sequence: number) => {
    liveController.current?.abort();
    const controller = new AbortController(); liveController.current = controller;
    const rows = model.listings.filter((listing) => listing.channel === channel && listing.external_listing_id);
    setDialog((old) => old && old.productKey === model.product_key ? { ...old, channel, loadingLive: rows.length > 0, live: {} } : old);
    if (!rows.length) return;
    let cursor = 0;
    const results: Record<string, LiveListing> = {};
    const worker = async () => {
      while (cursor < rows.length) {
        const listing = rows[cursor++];
        if (!listing) continue;
        const cacheKey = `${listing.channel_account_key}/${listing.listing_key}/${listing.external_listing_id}`;
        try {
          const response = await apiRequest(`/api/v1/channel/listings/${encodeURIComponent(listing.channel_account_key)}/${encodeURIComponent(listing.listing_key)}`, { signal: controller.signal, schema: listingDetailEnvelopeSchema });
          const data = response.data;
          if (data.listing.listing_key !== listing.listing_key || data.listing.channel !== listing.channel || data.listing.channel_account_key !== listing.channel_account_key || data.listing.product_key !== model.product_key || data.listing.external_listing_id !== listing.external_listing_id) throw new Error("渠道详情响应与当前 Listing 身份不匹配。");
          if (data.query?.query_status === "succeeded" && !data.query.snapshot) throw new Error("成功的渠道查询缺少当前观测快照。");
          const snapshot = data.query?.snapshot;
          if (snapshot && (snapshot.listing_key !== listing.listing_key || snapshot.channel !== listing.channel || snapshot.channel_account_key !== listing.channel_account_key || snapshot.external_listing_id !== listing.external_listing_id)) throw new Error("渠道观测快照与当前 Listing 身份不匹配。");
          if (snapshot) historyByListing.current.set(cacheKey, { observed_at: snapshot.observed_at, values: snapshot.values });
          results[`${listing.channel_account_key}/${listing.listing_key}`] = { payload: data, failed: false };
        } catch {
          if (controller.signal.aborted) return;
          const old = historyByListing.current.get(cacheKey);
          results[`${listing.channel_account_key}/${listing.listing_key}`] = { failed: true, ...(old ? { payload: {
            listing: { listing_key: listing.listing_key, channel: listing.channel, channel_account_key: listing.channel_account_key, product_key: model.product_key, external_listing_id: listing.external_listing_id },
            query: { query_status: "failed", queried_at: new Date().toISOString(), snapshot_is_stale: true, snapshot: { ...old, listing_key: listing.listing_key, channel: listing.channel, channel_account_key: listing.channel_account_key, external_listing_id: listing.external_listing_id } },
          } } : {}) };
        }
      }
    };
    await Promise.all([worker(), worker(), worker()]);
    if (controller.signal.aborted || dialogSequence.current !== sequence) return;
    setDialog((old) => old && old.productKey === model.product_key && old.channel === channel ? { ...old, loadingLive: false, live: results } : old);
  };

  const loadProductListings = async (productKey: string, channel: string, sequence: number) => {
    associationController.current?.abort();
    const controller = new AbortController(); associationController.current = controller;
    setDialog({ productKey, channel, loadingList: true, loadingLive: false, error: "", model: null, live: {} });
    try {
      const response = await apiRequest(`/api/v1/channel/products/${encodeURIComponent(productKey)}/listings`, { signal: controller.signal, schema: productListingsEnvelopeSchema });
      if (controller.signal.aborted || dialogSequence.current !== sequence) return;
      const model = response.data;
      if (model.product_key !== productKey || model.listings.some((listing) => listing.product_key !== productKey)) throw new Error("商品渠道关联响应与当前商品不匹配。");
      const available = new Set(model.listings.map((listing) => listing.channel));
      const summaryChannels = publications[productKey]?.channels.map((channel) => channel.channel) ?? [];
      const channels = summaryChannels.filter((key) => available.has(key));
      if (!channels.includes(channel)) {
        setDialog({ productKey, channel, loadingList: false, loadingLive: false, error: "该渠道当前没有可查询的外部商品记录。", model, live: {} });
        return;
      }
      setDialog({ productKey, channel, loadingList: false, loadingLive: false, error: "", model, live: {} });
      await fetchLiveListings(model, channel, sequence);
    } catch {
      if (controller.signal.aborted || dialogSequence.current !== sequence) return;
      setDialog((old) => old?.productKey === productKey ? { ...old, loadingList: false, error: "无法读取商品关联信息。请稍后重试或打开商品渠道详情。" } : old);
    }
  };

  const openPublication = (productKey: string, channel: string, trigger: HTMLElement) => {
    associationController.current?.abort(); liveController.current?.abort();
    triggerElement.current = trigger;
    const sequence = ++dialogSequence.current;
    setDialog({ productKey, channel, loadingList: true, loadingLive: false, error: "正在读取商品关联信息…", model: null, live: {} });
    const element = dialogElement.current;
    if (element && !element.open) element.showModal();
    closeButton.current?.focus();
    void loadProductListings(productKey, channel, sequence);
  };

  const closePublication = () => {
    dialogSequence.current += 1; associationController.current?.abort(); liveController.current?.abort();
    const element = dialogElement.current;
    if (element?.open) element.close();
    setDialog(null);
    triggerElement.current?.focus(); triggerElement.current = null;
  };

  const renderTree = (parent: string | null, depth = 0): ReactNode => (treeChildren.get(parent) ?? []).map((node) => {
    const childCategories = treeChildren.get(node.category_id) ?? [];
    const expanded = expandedCategories.has(node.category_id);
    const childListId = `pl-tree-children-${encodeURIComponent(node.category_id)}`;
    return <li key={node.category_id}>
      <div className="pl-tree-row">
        <button type="button" className={`pl-tree-select${route.category === node.category_id ? " is-active" : ""}`} style={{ paddingInlineStart: `${8 + depth * 12}px` }} aria-current={route.category === node.category_id ? "page" : undefined} onClick={() => setRouteValue({ category: node.category_id, page: 1 })}><span>{node.label}</span><span className="pl-tree-count">{counts.get(node.category_id) ?? 0}</span></button>
        {childCategories.length > 0 && <button type="button" className="pl-tree-toggle" aria-controls={childListId} aria-expanded={expanded} aria-label={`${expanded ? "收起" : "展开"}${node.label}子类`} onClick={() => setExpandedCategories((current) => { const next = new Set(current); if (next.has(node.category_id)) next.delete(node.category_id); else next.add(node.category_id); return next; })}>{expanded ? "▾" : "▸"}</button>}
      </div>{childCategories.length > 0 && <ul id={childListId} className="pl-tree-children" hidden={!expanded}>{renderTree(node.category_id, depth + 1)}</ul>}
    </li>;
  });

  return <main id="main" tabIndex={-1} className="products-list-page">
    <header className="pl-header"><div><h1>{route.view === "archived" ? "历史商品" : "商品库"}</h1></div><Link className="pl-button pl-quiet" to={route.view === "archived" ? "/products" : "/products?view=archived"}>{route.view === "archived" ? "返回商品库" : "历史商品"}</Link></header>
    <section className="pl-tools" aria-label="商品搜索与分类操作">
      <label htmlFor="pl-search">搜索商品</label><input id="pl-search" type="search" value={route.query} placeholder="按名称或商品 key 搜索" onChange={(event) => setRouteValue({ query: event.currentTarget.value, page: 1 }, true)} />
      <span className="pl-count" role="status" aria-live="polite">{route.category && !taxonomyLoaded ? "正在读取分类筛选结果…" : `${shown.length} / ${activeProducts.length} 件商品`}</span>
      <button className="pl-button pl-quiet" type="button" disabled={loading} onClick={() => { setLoading(true); setError(""); setRetry(v=>v+1); void load(undefined, true); }}>{loading && products.length > 0 ? "正在刷新…" : "刷新商品列表"}</button>
      {taxonomy?.can_write && selected.length > 0 && <div className="pl-bulk"><strong>{selected.length} 件商品已选</strong><label htmlFor="pl-target">批量归类</label><select id="pl-target" value={targetCategory} onChange={(event) => setTargetCategory(event.target.value)}><option value="">选择类目</option><option value="__unclassified__">明确标记为待分类</option>{flatCategories.map((category) => <option key={category.category_id} value={category.category_id}>{categoryLabel(category.category_id, taxonomy.categories)}</option>)}</select><button className="pl-button pl-primary" disabled={writeLocked} onClick={applyClassification}>应用</button><button className="pl-button pl-quiet" onClick={() => setSelected([])}>清空选择</button></div>}
      {taxonomy?.can_write && !actorKey && <p className="pl-error" role="alert">当前页面缺少可信身份标识，分类写入已停用。</p>}
      {taxonomy?.can_manage && actorKey && <button className="pl-button pl-quiet" disabled={writeLocked} onClick={() => { setEditingId(""); setCategoryLabelValue(""); setCategoryParent(""); setCategoryOrder("0"); setEditorOpen(true); }}>管理类目</button>}
      {status && <p className="pl-status" role="status" aria-live="polite">{status}</p>}
      {pendingInvalid && <div className="pl-pending" role="alert"><p>当前身份的分类恢复记录格式无效，已阻止新的写入，不能安全重试该请求。</p></div>}
      {pending && <div className="pl-pending" role="status">{pendingCollapsed ? <p>分类请求尚未核对，新的分类写入已锁定。</p> : <p>上次写入结果未知。只能使用原请求和幂等键重试；收起提示不等于取消请求。</p>}<button className="pl-button pl-secondary" disabled={busy || pending.actor !== readActorKey()} onClick={retryPending}>用原请求重试</button>{pendingCollapsed ? <button className="pl-button pl-quiet" onClick={() => setPendingCollapsed(false)}>展开提示</button> : <button className="pl-button pl-quiet" onClick={() => { setPendingCollapsed(true); setStatus("未决请求仍保留，当前不能发起新的分类写操作。"); }}>收起提示</button>}</div>}
    </section>
    <div className="pl-layout">
      <aside className="pl-taxonomy" aria-label="商品分类"><div className="pl-taxonomy-head"><h2>商品分类</h2><button type="button" onClick={() => setRouteValue({ category: "", page: 1 })}>全部 <span>{activeProducts.length}</span></button></div>
        {taxonomyError ? <p className="pl-error" role="alert">分类服务暂不可用：{taxonomyError}</p> : !taxonomyLoaded ? <p className="pl-loading" role="status">正在读取分类…</p> : <>
          <ul className="pl-tree"><li><button className={`pl-tree-select${route.category === "__unclassified__" ? " is-active" : ""}`} aria-current={route.category === "__unclassified__" ? "page" : undefined} onClick={() => setRouteValue({ category: "__unclassified__", page: 1 })}><span>待分类</span><span className="pl-tree-count">{activeProducts.filter((product) => categoryBelongs(itemByKey.get(product.product_key), "__unclassified__")).length}</span></button></li>{renderTree(null)}</ul>
          {!taxonomy?.can_write && <p className="pl-muted">当前身份可查看分类；归类操作不可用。</p>}
        </>}
      </aside>
      <section className="pl-results" aria-label="商品列表">

        {loading && !initial && <p role="status" className="pl-loading">{products.length > 0 ? "正在刷新商品…" : "正在读取商品…"}</p>}
        {error && <div className="pl-error" role="alert"><p>商品目录读取失败：{error}{catalogObservedAt ? ` 上次成功读取：${formatTime(catalogObservedAt)}；当前仍显示该次结果。` : ""}</p><button className="pl-button pl-secondary" onClick={() => { setLoading(true); setError(""); void load(undefined, products.length > 0); }}>重新读取</button></div>}
        {!loading && !error && products.length === 0 && <section className="pl-empty"><h2>暂无商品</h2><p>请联系有商品入库权限的成员添加商品；如果你预期已有商品，请联系管理员核对当前账号范围。</p></section>}
        {!loading && !error && route.category && !taxonomyLoaded && <p className="pl-loading" role="status">正在读取分类，稍后显示筛选结果…</p>}
        {!loading && !error && products.length > 0 && shown.length === 0 && (!route.category || (taxonomyLoaded && Boolean(taxonomy) && !taxonomyError)) && <section className="pl-empty"><h2>没有匹配商品</h2><p>调整搜索词或分类条件后再试。</p></section>}
        {visible && !result?.denied && <div className="pl-order">
          {sorts.map((label,i)=><button type="button" key={label} className={i===4&&shortage?"pl-stock-alarm":undefined} title={i===4?(shortage?"存在缺货商品，点击优先查看":"按在售库存从少到多排列"):undefined} disabled={i>0&&(!metrics||(i>=3&&parisOnly))} aria-pressed={order===i} onClick={()=>{
            setDescending(i!==4&&(i!==order||!descending)); setOrder(i); setRouteValue({page:1});
          }}>{i===0&&order===0&&!descending?"最早入库":label}{order===i?(descending?" ↓":" ↑"):""}</button>)}
          <select aria-label="经营店铺" value={store} disabled={!metrics} onChange={e=>{
            setStore(e.target.value); if(order>=3&&metrics?.stores.find(s=>s.key===e.target.value)?.channel==="paris"){setOrder(0);setDescending(true);}setRouteValue({page:1});
          }}><option value="">全部店铺</option>{result?.data?.stores.map(s=><option key={s.key} value={s.key}>{s.name}</option>)}</select>
          <select aria-label="统计周期" value={days} onChange={e=>{setDays(Number(e.target.value));setRouteValue({page:1});}}><option value="7">近 7 天</option><option value="30">近 30 天</option></select>
          {metrics?<details><summary>{metrics.partial?"部分数据不完整 · ":""}统计口径</summary><p>{metrics.start} 至 {metrics.end}，按智利下单日统计已同步成交。售后率按有售后的订单数除以可统计订单数，同一店铺同一订单只计一次。缺少 Paris 数据时仅列 ML。* 表示数据不完整，— 表示暂无可靠数值。星级优先用 ML 官方汇总，共享评价去重，同分按评价数降序。缺失值排最后。</p></details>:result?.url===metricsUrl?<button onClick={()=>{setResult(undefined);setRetry(v=>v+1);}}>{order ? "暂按入库时间显示，重试读取经营数据" : "重试读取经营数据"}</button>:<span role="status">{waitingForSort ? `正在按${sorts[order]}排序…` : "正在汇总…"}</span>}
        </div>}

        <div className="pl-grid" ref={grid}>{pageProducts.map((product, index) => {
          const preview = index >= visibleCount;
          if (preview && (!product.thumbnail_sha256 || prefetchFailures.has(product.product_key))) return null;
          const classification = itemByKey.get(product.product_key);
          const cardData = metrics?.products[product.product_key];
          const publication = publications[product.product_key];
          const imageUrl = product.thumbnail_sha256 ? `/api/v1/products/${encodeURIComponent(product.product_key)}/gallery/${encodeURIComponent(product.thumbnail_sha256)}?rendition=thumbnail${imageFailures[product.product_key] ? `&retry=${imageFailures[product.product_key]}` : ""}` : "";
          return <article className={preview ? undefined : "pl-card"} hidden={preview} key={product.product_key}>
            {!preview && taxonomy?.can_write && <label className="pl-select"><input type="checkbox" checked={selected.includes(product.product_key)} disabled={!actorKey || !taxonomy || !classification || busy || Boolean(pending) || pendingInvalid} onChange={(event) => setSelected((old) => event.target.checked ? [...old, product.product_key] : old.filter((key) => key !== product.product_key))} /><span>选择商品</span></label>}
            <Link className="pl-cover" onClick={rememberDetailPosition} to={`/products/${encodeURIComponent(product.product_key)}`} aria-label={`打开商品：${product.name}`}>
              {imageUrl && imageFailures[product.product_key] !== -1 ? <CatalogImage src={imageUrl} alt={product.name} width={240} height={240} loading={!preview && index >= FIRST_ROW * (saveData ? 1 : 2) ? "lazy" : "eager"} fetchPriority={index < FIRST_ROW ? "high" : index >= FIRST_ROW * 2 || preview ? "low" : "auto"} decoding="async"
                onError={() => {
                  if (preview) setPrefetchFailures(old => new Set(old).add(product.product_key));
                  else setImageFailures(old => ({ ...old, [product.product_key]: -1 }));
                }} /> : <span className={imageUrl ? "pl-cover-failure" : "pl-cover-empty"} role="img" aria-label={imageUrl ? "图片加载失败" : "无可用缩略图"}>{imageUrl ? <>图片加载失败 <button type="button" onClick={(event) => { event.preventDefault(); event.stopPropagation(); setImageFailures((old) => ({ ...old, [product.product_key]: Date.now() })); }}>手动重试</button></> : "无图"}</span>}
            </Link>
            {!preview && <div className="pl-card-body">
              <div className="pl-identity"><h2 aria-label={product.name}><Link className="pl-key" title={product.product_key} onClick={rememberDetailPosition} to={`/products/${encodeURIComponent(product.product_key)}`}>{product.product_key}</Link></h2><CopyKey value={product.product_key}/></div>
              {visible&&!result?.denied&&<CardMetrics days={days} m={cardData} store={store} loading={result?.url!==metricsUrl} path={"/products/"+encodeURIComponent(product.product_key)}/>}
              {!!cardData?.stock?.length&&metrics&&<CatalogStock product={product} imageUrl={imageFailures[product.product_key] === -1 ? "" : imageUrl} rows={cardData.stock} stores={metrics.stores}/>}
              <div className="pl-brief" title={[classification ? categoryLabel(classification.category_id, taxonomy?.categories ?? []) : productType(product.product_type_key),statusName[product.status],formatTime(product.intake_created_at),"历史 SKU "+(product.variant_count-product.active_variant_count)].join(" · ")}><span>{product.style_count} 款 · {product.active_variant_count} SKU</span>{visible&&!result?.denied&&<Link to={"/products/"+encodeURIComponent(product.product_key)+"/inventory"}>库存</Link>}</div>

              <section className="pl-publication" aria-label="发布状态"><p>{publication ? publication.state === "published" ? "已发布" : publication.state === "uncertain" ? "发布结果待核实" : publication.pending_count ? `尚未发布 · 待发布 ${publication.pending_count}` : "尚未发布" : publicationError ? "发布信息暂不可用" : publicationLoaded ? "尚未发布" : "正在读取发布信息…"}</p>
                {publication?.channels.map((channel) => { return <button key={channel.channel} type="button" className="pl-publication-channel" title={channel.accounts.map((account) => `${account.display_name}（${account.channel_account_key}）`).join("、")} aria-label={`查看${channelName[channel.channel] ?? channel.channel}发布信息`} onClick={(event) => openPublication(product.product_key, channel.channel, event.currentTarget)}> {channel.channel==="mercado_libre"?"ML":channelName[channel.channel]??channel.channel} {channel.accounts.length}</button>; })}</section>
            </div>}
          </article>;
        })}</div>
        {shown.length > PAGE_SIZE && <nav className="pl-pagination" aria-label="商品列表分页"><button className="pl-button pl-quiet" disabled={currentPage <= 1} onClick={() => setRouteValue({ page: currentPage - 1 })}>上一页</button><span>第 {currentPage} / {pageCount} 页</span><button className="pl-button pl-quiet" disabled={currentPage >= pageCount} onClick={() => setRouteValue({ page: currentPage + 1 })}>下一页</button></nav>}
      </section>
    </div>
    <dialog className="pl-publication-dialog" ref={dialogElement} aria-labelledby="pl-dialog-title" onCancel={(event) => { event.preventDefault(); closePublication(); }} onClose={() => { if (dialog) closePublication(); }}>
      {dialog && <>
        <div className="pl-dialog-head"><div><p className="pl-kicker">渠道发布信息</p><h2 id="pl-dialog-title">{channelName[dialog.channel] ?? dialog.channel}</h2></div><button ref={closeButton} className="pl-button pl-quiet" aria-label="关闭发布信息" onClick={closePublication}>关闭</button></div>
        {dialog.model && <nav className="pl-dialog-tabs" aria-label="已发布渠道">{(publications[dialog.productKey]?.channels ?? []).filter((channel) => dialog.model?.listings.some((listing) => listing.channel === channel.channel)).map((channel) => <button key={channel.channel} type="button" aria-pressed={dialog.channel === channel.channel} onClick={() => { if (!dialog.model || dialog.channel === channel.channel) return; const sequence = ++dialogSequence.current; setDialog((old) => old ? { ...old, channel: channel.channel, loadingLive: true, live: {}, error: "" } : old); void fetchLiveListings(dialog.model, channel.channel, sequence); }}>{channelName[channel.channel] ?? channel.channel}</button>)}</nav>}
        <p className="pl-dialog-status" role="status" aria-live="polite">{dialog.loadingList ? "正在读取商品关联信息…" : dialog.error || (dialog.loadingLive ? `正在查询${channelName[dialog.channel] ?? dialog.channel}关联记录…` : dialog.model ? `已完成${channelName[dialog.channel] ?? dialog.channel}查询；失败与历史快照均有标注。` : "")}</p>
        {dialog.error && !dialog.model && <button className="pl-button pl-secondary" onClick={() => { const sequence = ++dialogSequence.current; void loadProductListings(dialog.productKey, dialog.channel, sequence); }}>重新读取</button>}
        {dialog.model && <div className="pl-dialog-results">{dialog.model.listings.filter((listing) => listing.channel === dialog.channel).map((listing) => {
          const identity = `${listing.channel_account_key}/${listing.listing_key}`;
          const result = dialog.live[identity];
          const account = dialog.model?.accounts.find((entry) => entry.channel_account_key === listing.channel_account_key);
          const query = result?.payload?.query;
          const snapshot = query?.snapshot;
          const values = snapshot?.values ?? {};
          const remoteStatus = values.status ?? values.channel_status ?? values.item_status;
          const permalink = safeChannelUrl(values.permalink ?? values.url ?? values.permalink_url, listing.channel);
          return <article className="pl-listing" key={identity}><div className="pl-listing-head"><h3>{listing.external_listing_id || "本地 Listing"}</h3><span className="pl-badge">{listing.external_listing_id ? lifecycleName[listing.lifecycle_status] ?? "本地已发布" : "尚无外部 ID"}</span></div>
            {account && <p className="pl-muted">{account.display_name}（{account.channel_account_key}）</p>}
            {!listing.external_listing_id ? <p>尚未关联外部 ID，未发起渠道查询。</p>
              : result?.failed && !snapshot ? <p className="pl-live-note">无法读取实时信息，且没有可用历史快照。请确认渠道只读同步权限。</p>
                : snapshot ? <><p className={query?.query_status === "succeeded" ? "pl-live-current" : "pl-live-stale"}>{query?.query_status === "succeeded" ? `实时读取成功 · ${formatTime(query.queried_at)}` : `实时读取失败；以下为历史快照（${formatTime(snapshot.observed_at)}），不代表当前状态。`}</p>
                  {remoteStatus !== undefined && remoteStatus !== null && remoteStatus !== "" && <p>{query?.query_status === "succeeded" ? "渠道状态" : "历史渠道状态"}：{remoteStatusName[String(remoteStatus)] ?? String(remoteStatus)}</p>}
                  <ListingObservations channel={listing.channel} values={values} members={result?.payload?.listing.members ?? listing.members} />
                  {query?.query_status === "succeeded" && permalink && <a className="pl-official-link" href={permalink} target="_blank" rel="noopener noreferrer">打开渠道商品</a>}
                </> : result?.failed ? <p className="pl-live-note">实时读取失败，没有可用历史快照。</p> : <p className="pl-muted">{dialog.loadingLive ? "正在查询…" : "等待查询结果…"}</p>}
          </article>;
        })}{!dialog.model.listings.some((listing) => listing.channel === dialog.channel) && <p>该渠道没有关联的本地 Listing。</p>}</div>}
        <Link className="pl-button pl-quiet pl-dialog-detail" to={`/products/${encodeURIComponent(dialog.productKey)}/channels`}>打开商品渠道详情</Link>
      </>}
    </dialog>
    {editorOpen && taxonomy && <div className="pl-modal-backdrop" role="presentation"><section className="pl-editor" role="dialog" aria-modal="true" aria-labelledby="pl-editor-title"><div className="pl-editor-head"><h2 id="pl-editor-title">{editingId ? "编辑类目" : "新建类目"}</h2><button className="pl-button pl-quiet" onClick={() => setEditorOpen(false)}>关闭</button></div><p className="pl-muted">类目仅用于商品库导航，树深度最多三级；上级只能选择前两级，编辑时不能选择自身或其后代。</p><form onSubmit={saveCategory}><label>操作<select value={editingId} onChange={(event) => { const id = event.target.value; const node = taxonomy.categories.find((item) => item.category_id === id); setEditingId(id); setCategoryLabelValue(node?.label ?? ""); setCategoryParent(node?.parent_id ?? ""); setCategoryOrder(String(node?.sort_order ?? 0)); }}><option value="">新建类目</option>{flatCategories.map((category) => <option key={category.category_id} value={category.category_id}>{categoryLabel(category.category_id, taxonomy.categories)}</option>)}</select></label><label>名称<input required maxLength={120} value={categoryLabelValue} onChange={(event) => setCategoryLabelValue(event.target.value)} /></label><label>上级类目<select value={categoryParent} onChange={(event) => setCategoryParent(event.target.value)}><option value="">顶级类目</option>{flatCategories.filter((category) => categoryPathIds(category.category_id, taxonomy.categories).length < 3 && category.category_id !== editingId && !categoryPathIds(category.category_id, taxonomy.categories).includes(editingId)).map((category) => <option key={category.category_id} value={category.category_id}>{categoryLabel(category.category_id, taxonomy.categories)}</option>)}</select></label><label>排序<input type="number" min="0" step="1" value={categoryOrder} onChange={(event) => setCategoryOrder(event.target.value)} /></label><div className="pl-editor-actions"><button className="pl-button pl-primary" disabled={writeLocked}>保存类目</button><button type="button" className="pl-button pl-quiet" onClick={() => setEditorOpen(false)}>取消</button></div></form></section></div>}
  </main>;
}

export default ProductsListPage;
