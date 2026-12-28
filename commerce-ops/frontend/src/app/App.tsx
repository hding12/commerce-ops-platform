import { Component, lazy, Suspense, useEffect, useState, type ReactNode } from "react";
import { Link, Route, Routes, useLocation, useNavigate, useParams } from "react-router-dom";
import { ErrorState, LoadingState } from "../shared/components/States";

import { ProductWorkspace } from "./ProductWorkspace";
import { WorkspaceNavigation, canManageGrants, canViewApiUsage } from "./WorkspaceNavigation";
import { WorkspaceHome } from "./WorkspaceHome";

const ChannelPlanResultPage = lazy(() => import("../features/channel-plans/ChannelPlanResultPage").then((module) => ({ default: module.ChannelPlanResultPage })));
const ProductProfilePage = lazy(() => import("../features/product-profile/ProductProfilePage").then((module) => ({ default: module.ProductProfilePage })));
const ProductSizeMeasurementsSection = lazy(() => import("../features/product-size-measurements/ProductSizeMeasurementsSection").then((module) => ({ default: module.ProductSizeMeasurementsSection })));
import { ProductsListPage } from "../features/products-list/ProductsListPage";
const PublishDraftPage = lazy(() => import("../features/publish-draft/PublishDraftPage").then((module) => ({ default: module.PublishDraftPage })));

const ApiUsagePage = lazy(() => import("../features/api-usage/ApiUsagePage"));
const GrantPage = lazy(() => import("../features/grants/GrantPage"));
const FinancePage = lazy(() => import("../features/finance/FinancePage").then((module) => ({ default: module.FinancePage })));

const Market = lazy(() => import("../features/market/Market"));
const AdsAnalyticsPage = lazy(() => import("../features/ads-analytics/AdsAnalyticsPage").then((module) => ({ default: module.AdsAnalyticsPage })));

const SalesPackagingPage = lazy(() => import("../features/sales-packaging/SalesPackagingPage").then((module) => ({ default: module.SalesPackagingPage })));

const ProductMediaPage = lazy(() => import("../features/product-media/ProductMediaPage").then((module) => ({ default: module.ProductMediaPage })));

const ProductChannelInventoryPage = lazy(() => import("../features/channel-inventory/ProductChannelInventoryPage").then((module) => ({ default: module.ProductChannelInventoryPage })));
const ProductCostPage = lazy(() => import("../features/product-inventory/ProductCostPage").then((module) => ({ default: module.ProductCostPage })));
const ReviewsPage = lazy(() => import("../features/product-performance/ReviewsPage"));
const ProductPerformancePage = lazy(() => import("../features/product-performance/ProductPerformancePage"));

const ChannelCostingPage = lazy(() => import("../features/channel-costing/ChannelCostingPage").then((module) => ({ default: module.ChannelCostingPage })));
const ChannelInventoryPage = lazy(() => import("../features/channel-inventory/ChannelInventoryPage").then((module) => ({ default: module.ChannelInventoryPage })));

const PublishRecoveryWorkbench = lazy(() => import("../features/publish-recovery/PublishRecoveryWorkbench").then((module) => ({ default: module.PublishRecoveryWorkbench })));
function PublishRecoveryRoute() { const { planId = "" } = useParams(); return <PublishRecoveryWorkbench key={planId} planId={planId} />; }
const ProductChannelsPage = lazy(() => import("../features/product-channels/ProductChannelsPage").then((module) => ({ default: module.ProductChannelsPage })));
function ProductChannelsRoute() { const { productKey = "" } = useParams(); return <ProductChannelsPage key={productKey} productKey={productKey} />; }
const SalesPage = lazy(() => import("../features/sales/SalesPage").then((module) => ({ default: module.SalesPage })));
const IntakePage = lazy(() => import("../features/intake/IntakePage").then((module) => ({ default: module.IntakePage })));
const IntakeSessionPage = lazy(() => import("../features/intake/IntakePage").then((module) => ({ default: module.IntakeSessionPage })));
function IntakeSessionRoute() { const { sessionId = "" } = useParams(); return <IntakeSessionPage sessionId={sessionId} />; }

const ChannelOverviewPage = lazy(() => import("../features/channel-management/ChannelManagementPages").then(m => ({ default: m.ChannelOverviewPage })));
const ChannelAccountPage = lazy(() => import("../features/channel-management/ChannelManagementPages").then(m => ({ default: m.ChannelAccountPage })));
const ChannelListingPage = lazy(() => import("../features/channel-management/ChannelManagementPages").then(m => ({ default: m.ChannelListingPage })));
const SizeGridsPage = lazy(() => import("../features/size-grids").then(m => ({ default: m.SizeGridsPage })));
const PublishedContentPage = lazy(() => import("../features/published-content").then(m => ({ default: m.PublishedContentPage })));
function ChannelAccountRoute() { const { channelAccountKey = "" } = useParams(); return <ChannelAccountPage key={channelAccountKey} channelAccountKey={channelAccountKey} />; }
function ChannelListingRoute() { const { channelAccountKey = "", listingKey = "" } = useParams(); return <ChannelListingPage key={`${channelAccountKey}:${listingKey}`} channelAccountKey={channelAccountKey} listingKey={listingKey} />; }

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

function PreviewInfo() {
  const location = useLocation();
  return (
    <main className="shell main" id="main" tabIndex={-1}>
      <section className="card">
        <h1>应用信息</h1>
        <p>当前应用构建信息与路由状态。</p>
        <p>构建版本：<code>{document.querySelector<HTMLMetaElement>('meta[name="app-build"]')?.content.trim() || "未提供"}</code></p>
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
        <h1>页面不存在</h1>
        <Link to="/">返回首页</Link>
      </section>
    </main>
  );
}

function ProductProfileRoute() {
  const { productKey = "" } = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const [revision, setRevision] = useState<string>();
  const [measurementDirty, setMeasurementDirty] = useState(false);
  useEffect(() => {
    if (!productKey) return;
    if (location.hash === "#detail-styles") {
      navigate({ pathname: `/products/${encodeURIComponent(productKey)}/styles`, search: location.search }, { replace: true });
    } else if (location.hash === "#detail-channels") {
      navigate({ pathname: `/products/${encodeURIComponent(productKey)}/channels`, search: location.search }, { replace: true });
    }
  }, [location.hash, location.search, navigate, productKey]);
  return <ProductProfilePage key={productKey} productKey={productKey} externalRevision={revision} externalDirty={measurementDirty} measurementsSlot={(disabled) => <Suspense fallback={<section className="profile-slot" aria-label="尺码与测量"><p role="status">正在加载尺码与测量…</p></section>}><ProductSizeMeasurementsSection productKey={productKey} disabled={disabled} onRevisionChange={setRevision} onDirtyChange={setMeasurementDirty} /></Suspense>} />;
}

function ProductMediaRoute({ view }: { view: "gallery" | "hero" | "detail" }) {
  const { productKey = "" } = useParams();
  return <ProductMediaPage key={`${productKey}:${view}`} productKey={productKey} view={view} />;
}

function ProductMediaDiagnosticsRoute() {
  const { productKey = "" } = useParams();
  return <ProductMediaPage key={`${productKey}:diagnostics`} productKey={productKey} view="diagnostics" />;
}

function ProductInventoryRoute() {
  const { productKey = "" } = useParams();
  return <ProductChannelInventoryPage key={productKey} productKey={productKey} />;
}

function ProductCostRoute() {
  const { productKey = "" } = useParams();
  return <ProductCostPage key={productKey} productKey={productKey} />;
}

function SalesPackagingRoute() {
  const { productKey = "" } = useParams();
  return <SalesPackagingPage key={productKey} productKey={productKey} />;
}

const ProductStructurePage = lazy(() => import("../features/product-structure-page/ProductStructurePage").then((module) => ({ default: module.ProductStructurePage })));
const PromotionsPage = lazy(() => import("../features/promotions/PromotionsPage").then((module) => ({ default: module.PromotionsPage })));
function ProductStructureRoute() {
  const { productKey = "" } = useParams();
  return <ProductStructurePage key={productKey} productKey={productKey} />;
}

export function App() {
  const location = useLocation();
  const params = new URLSearchParams(location.search);
  // Reset local editor controls when navigating to another draft/target.
  const draftScope = JSON.stringify([params.get("draft_id"), params.get("product_key"), params.get("channel_account_key")]);
  return (
    <>
      <a className="skip-link" href="#main">跳到主内容</a>
      <WorkspaceNavigation />
      <RouteChunkErrorBoundary>
        <Suspense fallback={<main className="shell main" id="main" tabIndex={-1}><LoadingState>正在加载页面…</LoadingState></main>}>
          <Routes>
            <Route path="/" element={<WorkspaceHome />} />
            <Route path="/info" element={<PreviewInfo />} />
            <Route path="/products" element={<ProductsListPage />} />
            <Route path="/products/:productKey" element={<ProductWorkspace />}>
              <Route index element={<ProductProfileRoute />} />
              <Route path="styles" element={<ProductStructureRoute />} />
              <Route path="sales-packaging" element={<SalesPackagingRoute />} />
              <Route path="gallery" element={<ProductMediaRoute view="gallery" />} />
              <Route path="media/diagnostics" element={<ProductMediaDiagnosticsRoute />} />
              <Route path="hero" element={<ProductMediaRoute view="hero" />} />
              <Route path="detail-media" element={<ProductMediaRoute view="detail" />} />
              <Route path="inventory" element={<ProductInventoryRoute />} />
              <Route path="cost" element={<ProductCostRoute />} />
              <Route path="reviews" element={<ReviewsPage />} />
              <Route path="performance" element={<ProductPerformancePage />} />
              <Route path="channels" element={<ProductChannelsRoute />} />
            </Route>
            <Route path="/channel" element={<ChannelOverviewPage />} />
            <Route path="/channel/accounts/:channelAccountKey" element={<ChannelAccountRoute />} />
            <Route path="/channel/listings/:channelAccountKey/:listingKey" element={<ChannelListingRoute />} />
            <Route path="/channel/size-grids" element={<SizeGridsPage />} />
            <Route path="/channel/size-grids/new" element={<SizeGridsPage />} />
            <Route path="/channel/content" element={<PublishedContentPage />} />
            <Route path="/channel/costing" element={<ChannelCostingPage />} />
            <Route path="/channel/inventory" element={<ChannelInventoryPage />} />
            <Route path="/channel/plans/:planId/recovery" element={<PublishRecoveryRoute />} />
            <Route path="/intake" element={<IntakePage />} />
            <Route path="/intake/:sessionId" element={<IntakeSessionRoute />} />
            <Route path="/sales" element={<SalesPage />} />
            <Route path="/sales/orders" element={<SalesPage view="orders" />} />
            <Route path="/sales/aftersales" element={<SalesPage view="aftersales" />} />
            <Route path="/promotions" element={<PromotionsPage />} />
            <Route path="/market" element={<Market />} />
            <Route path="/ads" element={<AdsAnalyticsPage />} />
            {canViewApiUsage() && <Route path="/settings/api-usage" element={<ApiUsagePage />} />}
            {canManageGrants() && <Route path="/settings/authorizations" element={<GrantPage />} />}
            <Route path="/finance" element={<FinancePage />} />
            <Route path="/channel/plans/new" element={<PublishDraftPage key={draftScope} />} />
            <Route path="/channel/plans/:planId" element={<ChannelPlanResultPage />} />
            <Route path="*" element={<NotFound />} />
          </Routes>
        </Suspense>
      </RouteChunkErrorBoundary>
      <footer className="site-footer"><div className="shell">Commerce Ops Platform · {document.querySelector<HTMLMetaElement>('meta[name="app-build"]')?.content.trim() || "本地构建"}</div></footer>
    </>
  );
}
