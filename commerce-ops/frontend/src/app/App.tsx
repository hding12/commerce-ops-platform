import { Component, lazy, Suspense, useState, type ReactNode } from "react";
import { Link, Route, Routes, useLocation, useParams } from "react-router-dom";
import { EmptyState, ErrorState, LoadingState } from "../shared/components/States";

const ChannelPlanResultPage = lazy(() => import("../features/channel-plans/ChannelPlanResultPage").then((module) => ({ default: module.ChannelPlanResultPage })));
const ProductProfilePage = lazy(() => import("../features/product-profile/ProductProfilePage").then((module) => ({ default: module.ProductProfilePage })));
const ProductSizeMeasurementsSection = lazy(() => import("../features/product-size-measurements/ProductSizeMeasurementsSection").then((module) => ({ default: module.ProductSizeMeasurementsSection })));
const ProductsListPage = lazy(() => import("../features/products-list/ProductsListPage").then((module) => ({ default: module.ProductsListPage })));
const PublishDraftPage = lazy(() => import("../features/publish-draft/PublishDraftPage").then((module) => ({ default: module.PublishDraftPage })));

const ProductStructureCreateSection = lazy(() => import("../features/product-structure-create/ProductStructureCreateSection").then((module) => ({ default: module.ProductStructureCreateSection })));
const ProductStructureManageSection = lazy(() => import("../features/product-structure-manage/ProductStructureManageSection").then((module) => ({ default: module.ProductStructureManageSection })));
const ProductSizeConfigurationSection = lazy(() => import("../features/product-size-configuration/ProductSizeConfigurationSection").then((module) => ({ default: module.ProductSizeConfigurationSection })));
const AdsAnalyticsPage = lazy(() => import("../features/ads-analytics/AdsAnalyticsPage").then((module) => ({ default: module.AdsAnalyticsPage })));

const SalesPackagingPage = lazy(() => import("../features/sales-packaging/SalesPackagingPage").then((module) => ({ default: module.SalesPackagingPage })));

const ProductMediaPage = lazy(() => import("../features/product-media/ProductMediaPage").then((module) => ({ default: module.ProductMediaPage })));

const ProductInventoryPage = lazy(() => import("../features/product-inventory/ProductInventoryPage").then((module) => ({ default: module.ProductInventoryPage })));

class RouteChunkErrorBoundary extends Component<{ children: ReactNode }, { hasError: boolean }> {
  state = { hasError: false };

  static getDerivedStateFromError() {
    return { hasError: true };
  }

  render() {
    if (this.state.hasError) {
      return (
        <main className="shell main" id="main" tabIndex={-1}>
          <section className="card" aria-labelledby="route-load-error-title">
            <h1 id="route-load-error-title">页面资源暂时无法加载</h1>
            <ErrorState>请检查网络连接后重新加载页面。</ErrorState>
            <button type="button" onClick={() => window.location.reload()}>重新加载页面</button>
          </section>
        </main>
      );
    }
    return this.props.children;
  }
}

function PreviewHome() {
  const actor = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim();
  const role = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim();
  const build = document.querySelector<HTMLMetaElement>('meta[name="app-build"]')?.content.trim();

  return (
    <main className="shell main" id="main" tabIndex={-1}>
      <header className="page-head">
        <span className="status status-preview">开发预览</span>
        <h1>React 前端工程基础</h1>
        <p>迁移中的功能预览；业务操作沿用服务端权限、确认和审计。请仅在隔离测试环境验收。</p>
      </header>
      <section className="card status-card" aria-labelledby="runtime-title">
        <h2 className="h-card" id="runtime-title">当前运行状态</h2>
        <dl className="runtime-list">
          <div><dt>页面来源</dt><dd>{window.location.pathname.startsWith("/preview/react") ? "FastAPI 同源工程预览" : "独立 Vite 开发入口"}</dd></div>
          <div><dt>构建标识</dt><dd>{build || "开发环境未提供"}</dd></div>
          <div><dt>请求范围</dt><dd>已迁移页面调用现有业务接口；生产环境尚未切换</dd></div>
          <div><dt>服务端身份</dt><dd>{actor || "开发环境未提供"}</dd></div>
          <div><dt>角色</dt><dd>{role || "开发环境未提供"}</dd></div>
        </dl>
      </section>
      <nav aria-label="工程预览导航"><Link to="/info">预览信息页</Link></nav>
      <section className="card" aria-label="状态组件预览">
        <h2 className="h-card">基础状态组件</h2>
        <LoadingState>示例加载中</LoadingState>
        <ErrorState>示例错误提示；不会自动重试。</ErrorState>
        <EmptyState>示例空状态</EmptyState>
      </section>
      <p className="muted preview-note">打开 <code>/preview/react/channel/plans/&lt;计划 ID&gt;</code> 查看只读结果；需要处理失败时请回到旧版计划页。</p>
    </main>
  );
}

function PreviewInfo() {
  const location = useLocation();
  return (
    <main className="shell main" id="main" tabIndex={-1}>
      <section className="card">
        <h1>工程预览信息</h1>
        <p>这是 React 同源路由预览，用于验证导航、深链和刷新；不提供业务操作。</p>
        <p>当前路由：<code>{location.pathname}</code></p>
        <div className="preview-actions">
          <Link to="/">返回首页</Link>
          <button type="button" onClick={() => window.location.reload()}>刷新此路由</button>
        </div>
      </section>
    </main>
  );
}

function NotFound() {
  return (
    <main className="shell main" id="main" tabIndex={-1}>
      <section className="card">
        <h1>开发预览路由不存在</h1>
        <Link to="/">返回预览首页</Link>
      </section>
    </main>
  );
}

function ProductProfileRoute() {
  const { productKey = "" } = useParams();
  const [revision, setRevision] = useState<string>();
  return <ProductProfilePage key={productKey} productKey={productKey} externalRevision={revision} measurementsSlot={<ProductSizeMeasurementsSection productKey={productKey} onRevisionChange={setRevision} />} />;
}

function ProductMediaRoute({ view }: { view: "gallery" | "hero" | "detail" }) {
  const { productKey = "" } = useParams();
  return <ProductMediaPage key={`${productKey}:${view}`} productKey={productKey} view={view} />;
}

function ProductInventoryRoute() {
  const { productKey = "" } = useParams();
  return <ProductInventoryPage key={productKey} productKey={productKey} />;
}

function SalesPackagingRoute() {
  const { productKey = "" } = useParams();
  return <SalesPackagingPage key={productKey} productKey={productKey} />;
}

function ProductStructureRoute() {
  const { productKey = "" } = useParams();
  return <main className="shell main" id="main" tabIndex={-1}>
    <Link to={`/products/${encodeURIComponent(productKey)}`}>返回商品资料</Link>
    <h1>款式与变体</h1>
    <ProductStructureManageSection key={`manage:${productKey}`} productKey={productKey} />
    <ProductStructureCreateSection key={`create:${productKey}`} productKey={productKey} />
    <ProductSizeConfigurationSection key={`sizes:${productKey}`} productKey={productKey} />
  </main>;
}

export function App() {
  const location = useLocation();
  const params = new URLSearchParams(location.search);
  // Reset local editor controls when navigating to another draft/target.
  const draftScope = JSON.stringify([params.get("draft_id"), params.get("product_key"), params.get("channel_account_key")]);
  return (
    <>
      <a className="skip-link" href="#main">跳到主内容</a>
      <header className="site-header">
        <div className="shell header-content">
          <span className="brand">商品运营平台</span>
          <span className="badge badge-neutral">React 开发预览</span>
        </div>
      </header>
      <RouteChunkErrorBoundary>
        <Suspense fallback={<main className="shell main" id="main" tabIndex={-1}><LoadingState>正在加载页面…</LoadingState></main>}>
          <Routes>
            <Route path="/" element={<PreviewHome />} />
            <Route path="/info" element={<PreviewInfo />} />
            <Route path="/products" element={<ProductsListPage />} />
            <Route path="/products/:productKey/styles" element={<ProductStructureRoute />} />
            <Route path="/products/:productKey/sales-packaging" element={<SalesPackagingRoute />} />
            <Route path="/products/:productKey/gallery" element={<ProductMediaRoute view="gallery" />} />
            <Route path="/products/:productKey/hero" element={<ProductMediaRoute view="hero" />} />
            <Route path="/products/:productKey/detail-media" element={<ProductMediaRoute view="detail" />} />
            <Route path="/products/:productKey/inventory" element={<ProductInventoryRoute />} />
            <Route path="/ads" element={<AdsAnalyticsPage />} />
            <Route path="/products/:productKey" element={<ProductProfileRoute />} />
            <Route path="/channel/plans/new" element={<PublishDraftPage key={draftScope} />} />
            <Route path="/channel/plans/:planId" element={<ChannelPlanResultPage />} />
            <Route path="*" element={<NotFound />} />
          </Routes>
        </Suspense>
      </RouteChunkErrorBoundary>
      <footer className="site-footer"><div className="shell">Commerce Ops Platform · 开发预览</div></footer>
    </>
  );
}
