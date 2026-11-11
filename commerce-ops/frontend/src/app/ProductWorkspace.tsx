import { Component, Suspense, useEffect, useLayoutEffect, useState, type ReactNode } from "react";
import { Link, NavLink, Outlet, useLocation, useParams } from "react-router-dom";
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
const sections = [
  [["", "商品资料"], ["styles", "款式与变体"], ["sales-packaging", "销售包装"], ["inventory", "库存与分配"]],
  [["hero", "主图版本"], ["detail-media", "详情图"], ["gallery", "素材库"], ["media/diagnostics", "媒体诊断"]],
  [["channels", "渠道链接与状态"]],
];
export function ProductWorkspace() {
  const { productKey = "" } = useParams();
  return <ProductWorkspaceContent key={productKey} productKey={productKey} />;
}
function ProductWorkspaceContent({ productKey }: { productKey: string }) {
  const { pathname } = useLocation();
  const [detail, setDetail] = useState<ProductDetail | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [imageFailed, setImageFailed] = useState(false);
  const [imageAttempt, setImageAttempt] = useState(0);
  const base = `/products/${encodeURIComponent(productKey)}`;
  useEffect(() => {
    const controller = new AbortController();
    void apiRequest(`/api/v1${base}/detail`, { schema: detailEnvelope, signal: controller.signal }).then(({ data }) => {
      if (controller.signal.aborted) return;
      if (data.product_key !== productKey) throw new Error("identity mismatch");
      setDetail(data); setFailed(false); setImageFailed(false);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [base, productKey, pathname, attempt]);
  useLayoutEffect(() => {
    if (window.scrollY > 0) window.scrollTo({ top: 0, behavior: "instant" });
  }, [pathname]);
  const role = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.toUpperCase();
  return <ProductWorkspaceContext value={true}><ProductIdentityContext value={setDetail}><div className="product-workspace shell">
    <header className="pw-heading">
      <Link className="pw-back" to="/products" aria-label="返回商品列表">← 商品库</Link>
      <div className="pw-identity">
        <div className="pw-image">{detail?.thumbnail_sha256 && !imageFailed ? <img src={`/api/v1${base}/gallery/${encodeURIComponent(detail.thumbnail_sha256)}?rendition=thumbnail${imageAttempt ? `&retry=${imageAttempt}` : ""}`} alt="" onError={() => setImageFailed(true)} /> : imageFailed ? <button className="pw-image-retry" type="button" onClick={() => { setImageAttempt(n => n + 1); setImageFailed(false); }}>重新加载图片</button> : <span>{detail ? "暂无图片" : "…"}</span>}</div>
        <div className="pw-title"><strong>{detail?.name || productKey}</strong><p>{detail ? `${statusLabel(detail.status)} · ${detail.style_count} 款式 · ${detail.active_variant_count} 活动 SKU` : failed ? "商品概览暂不可用" : "正在读取商品…"}</p></div>
      </div>
      {detail?.status === "active" && !detail.merged_target && ["ADMIN", "PUBLISHER", "EDITOR"].includes(role ?? "") && <Link className="pw-publish" to={`/channel/plans/new?product_key=${encodeURIComponent(productKey)}`}>渠道发布 ↗</Link>}
      {failed && <div className="pw-read-error" role="status">商品概览读取失败<button type="button" onClick={() => setAttempt(n => n + 1)}>重试</button></div>}
    </header>
    <div className="pw-body">
      {!detail?.merged_target && <nav className="pw-navigation" aria-label="商品功能导航">{sections.map((group, i) => <div className="pw-nav-group" key={i}>{group.map(([path, label]) => <NavLink key={path} to={path ? `${base}/${path}` : base} end>{label}</NavLink>)}</div>)}</nav>}
      <div className="pw-content"><ContentBoundary key={pathname}><Suspense fallback={<main id="main" tabIndex={-1}><p role="status">正在加载内容…</p></main>}><Outlet /></Suspense></ContentBoundary></div>
    </div>
  </div></ProductIdentityContext></ProductWorkspaceContext>;
}
