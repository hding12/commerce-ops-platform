import { Component, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Link, Outlet, useLocation, useParams } from "react-router-dom";
import { apiRequest } from "../shared/api/client";
import { ProductWorkspaceContext, ProductIdentityContext } from "../shared/components/productWorkspaceContext";
import { detailEnvelope, statusLabel, type ProductDetail } from "../features/product-profile/productProfileDomain";
import "./productWorkspace.css";

class ContentBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <main id="main" tabIndex={-1}><h1>内容暂时无法加载</h1><p role="alert">请重新加载，或选择其他商品功能。</p><button onClick={() => window.location.reload()}>重新加载</button></main> : this.props.children;
  }
}
const sections = [["", "商品概况"], ["styles", "颜色与尺码"], ["hero", "图片"], ["sales-packaging", "销售方式"], ["inventory", "库存"], ["cost", "成本"], ["performance", "表现"], ["reviews", "评价"], ["channels", "店铺"]];
const imageSections = [["hero", "主图版本"], ["detail-media", "详情图"], ["gallery", "素材库"], ["media/diagnostics", "缺图检查"]];
export function ProductWorkspace() {
  const { productKey = "" } = useParams();
  return <ProductWorkspaceContent key={productKey} productKey={productKey} />;
}
function ProductWorkspaceContent({ productKey }: { productKey: string }) {
  const { pathname } = useLocation();
  const navigation = useRef<HTMLElement>(null);
  const imageNavigation = useRef<HTMLElement>(null);
  const [detail, setDetail] = useState<ProductDetail | null>(null);
  const [detailStatus, setDetailStatus] = useState<"pending" | "ready" | "error">("pending");
  const [imageFailed, setImageFailed] = useState(false);
  const [imageAttempt, setImageAttempt] = useState(0);
  const detailSequence = useRef(0);
  const detailController = useRef<AbortController | null>(null);
  const base = `/products/${encodeURIComponent(productKey)}`;
  const publishIdentity = useCallback((next: ProductDetail | null) => {
    if (!next || next.product_key !== productKey) return;
    detailController.current?.abort();
    detailSequence.current += 1;
    setDetail(next);
    setDetailStatus("ready");
    setImageFailed(false);
  }, [productKey]);
  const refreshIdentity = useCallback(async () => {
    detailController.current?.abort();
    const controller = new AbortController();
    detailController.current = controller;
    const sequence = ++detailSequence.current;
    setDetailStatus("pending");
    try {
      const { data } = await apiRequest(`/api/v1${base}/detail`, { schema: detailEnvelope, signal: controller.signal });
      if (controller.signal.aborted || sequence !== detailSequence.current) return false;
      if (data.product_key !== productKey) throw new Error("identity mismatch");
      setDetail(data); setDetailStatus("ready"); setImageFailed(false);
      return true;
    } catch {
      if (controller.signal.aborted || sequence !== detailSequence.current) return false;
      setDetail(null); setDetailStatus("error");
      return false;
    }
  }, [base, productKey]);
  useEffect(() => {
    void refreshIdentity();
    return () => { detailController.current?.abort(); detailSequence.current += 1; };
  }, [refreshIdentity]);
  const previousPath = useRef(pathname);
  useEffect(() => {
    const returnedToOverview = previousPath.current !== base && pathname === base;
    previousPath.current = pathname;
    if (returnedToOverview) void refreshIdentity();
  }, [base, pathname, refreshIdentity]);
  useLayoutEffect(() => {
    if (window.scrollY > 0) window.scrollTo({ top: 0, behavior: "instant" });
  }, [pathname]);
  const currentPath = pathname.slice(base.length).replace(/^\//, "");
  const inImages = imageSections.some(([path]) => path === currentPath);
  useLayoutEffect(() => {
    const revealCurrent = () => {
      for (const ref of [navigation, imageNavigation]) {
        const nav = ref.current;
        const active = nav?.querySelector<HTMLElement>('[aria-current="page"]');
        if (nav && active && nav.scrollWidth > nav.clientWidth) {
          const left = active.getBoundingClientRect().left - nav.getBoundingClientRect().left;
          nav.scrollLeft += left - (nav.clientWidth - active.offsetWidth) / 2;
        }
      }
    };
    revealCurrent();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(revealCurrent);
    if (navigation.current) observer.observe(navigation.current);
    if (imageNavigation.current) observer.observe(imageNavigation.current);
    return () => observer.disconnect();
  }, [pathname]);
  useEffect(() => {
    const title = [...sections, ...imageSections].find(([path]) => path === currentPath)?.[1] ?? "商品";
    document.title = `${title} · ${detail?.name || productKey} · 商品运营平台`;
  }, [currentPath, detail?.name, productKey]);
  const role = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.toUpperCase();
  return <ProductWorkspaceContext value={true}><ProductIdentityContext value={{ detail, status: detailStatus, setDetail: publishIdentity, refresh: refreshIdentity }}><div className="product-workspace shell">
    <header className="pw-heading">
      <Link className="pw-back" to="/products" aria-label="返回商品列表">← 商品库</Link>
      <div className="pw-identity">
        <div className="pw-image">{detail?.thumbnail_sha256 && !imageFailed ? <img src={`/api/v1${base}/gallery/${encodeURIComponent(detail.thumbnail_sha256)}?rendition=thumbnail${imageAttempt ? `&retry=${imageAttempt}` : ""}`} alt="" onError={() => setImageFailed(true)} /> : imageFailed ? <button className="pw-image-retry" type="button" onClick={() => { setImageAttempt(n => n + 1); setImageFailed(false); }}>重新加载图片</button> : <span>{detail ? "暂无图片" : "…"}</span>}</div>
        <div className="pw-title"><strong>{detail?.name || productKey}</strong><p>{detail ? `${statusLabel(detail.status)} · ${detail.style_count} 款式 · ${detail.active_variant_count} 个规格` : detailStatus === "error" ? "商品概览暂不可用" : "正在读取商品…"}</p></div>
      </div>
      {detail?.status === "active" && !detail.merged_target && ["ADMIN", "PUBLISHER", "EDITOR"].includes(role ?? "") && <Link className="pw-publish" to={`/channel/plans/new?product_key=${encodeURIComponent(productKey)}`}>渠道发布 ↗</Link>}
      {detailStatus === "error" && <div className="pw-read-error" role="status">商品概览读取失败<button type="button" onClick={() => void refreshIdentity()}>重试</button></div>}
    </header>
    <div className="pw-body">
      {!detail?.merged_target && <nav ref={navigation} className="pw-navigation" aria-label="商品功能导航">{sections.map(([path, label]) => <Link key={path} onPointerEnter={path==="inventory"&&currentPath!=="inventory"?()=>void import("../features/channel-inventory/ProductChannelInventoryPage").then(m=>m.prepareInventory(productKey)).catch(()=>{}):undefined} to={path ? `${base}/${path}` : base} aria-current={(path === "hero" ? inImages : currentPath === path) ? "page" : undefined}>{label}</Link>)}</nav>}
      <div className="pw-content">{inImages && <nav ref={imageNavigation} className="pw-image-navigation" aria-label="商品图片导航">{imageSections.map(([path, label]) => <Link key={path} to={`${base}/${path}`} aria-current={currentPath === path ? "page" : undefined}>{label}</Link>)}</nav>}<ContentBoundary key={pathname}><Suspense fallback={<main id="main" tabIndex={-1}><p role="status">正在加载内容…</p></main>}><Outlet /></Suspense></ContentBoundary></div>
    </div>
  </div></ProductIdentityContext></ProductWorkspaceContext>;
}
