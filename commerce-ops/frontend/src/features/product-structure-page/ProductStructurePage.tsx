import { useBlocker } from "react-router-dom";
import { useProductWorkspace } from "../../shared/components/productWorkspaceContext";
import { StructureDraftContext, StructureSourceContext } from "./structureDraftContext";
import { useCallback, useEffect, useRef, useState } from "react";
import { ProductSizeConfigurationSection } from "../product-size-configuration/ProductSizeConfigurationSection";
import { ProductBackLink } from "../../shared/components/ProductBackLink";
import "./productStructurePage.css";
import { ProductStructureCreateSection } from "../product-structure-create/ProductStructureCreateSection";
import { ProductStructureManageSection } from "../product-structure-manage/ProductStructureManageSection";

export type ProductStructurePageProps = {
  productKey: string;
  disabled?: boolean;
};

/** Coordinates Revision refreshes while leaving each section mounted with its local draft intact. */
export function ProductStructurePage({ productKey, disabled = false }: ProductStructurePageProps) {
  const actor = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() || "missing-actor";
  return <ProductStructurePageContent key={JSON.stringify([actor, productKey])} productKey={productKey} disabled={disabled} />;
}

function ProductStructurePageContent({ productKey, disabled }: ProductStructurePageProps) {
  const embedded = useProductWorkspace();
  const [drafts, setDrafts] = useState<Record<string, boolean>>({});
  const reportDraft = useCallback((key: string, dirty: boolean) => setDrafts(rows => rows[key] === dirty ? rows : { ...rows, [key]: dirty }), []);
  const [sourceSelection, setSourceSelection] = useState<{ variantId: string; version: number }>();
  const selectSource = useCallback((variantId: string) => setSourceSelection(old => ({ variantId, version: (old?.version ?? 0) + 1 })), []);
  const [revision, setRevision] = useState<string | null>(null);
  const [refreshSequence, setRefreshSequence] = useState(0);
  const refreshRevision = revision === null ? null : `${refreshSequence}:${revision}`;
  const handleRevisionChange = useCallback((nextRevision: string) => {
    setRevision(nextRevision);
    setRefreshSequence((current) => current + 1);
  }, []);

  return (
    <StructureDraftContext value={reportDraft}><main id="main" tabIndex={-1} className="product-structure-page">
      {embedded && <StructureLeaveGuard dirty={Object.values(drafts).some(Boolean)} />}
      <ProductBackLink productKey={productKey} />
      <header className="product-structure-page-heading">
        <h1>颜色与尺码</h1>
        {revision && <span role="status">已保存</span>}
      </header>
      <StructureSourceContext value={selectSource}><ProductStructureManageSection productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={handleRevisionChange} /></StructureSourceContext>
      <details id="structure-create" className="structure-task" open={drafts["product-structure-create"] || undefined}><summary>添加颜色或款式</summary><ProductStructureCreateSection productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={handleRevisionChange} /></details>
      <details id="structure-sizes" className="structure-task" open={drafts["product-size-configuration"] || undefined}><summary>为已有颜色添加尺码</summary><ProductSizeConfigurationSection sourceSelection={sourceSelection} productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={handleRevisionChange} /></details>
    </main></StructureDraftContext>
  );
}

function StructureLeaveGuard({ dirty }: { dirty: boolean }) {
  const blocker = useBlocker(({ currentLocation, nextLocation }) => dirty && currentLocation.pathname !== nextLocation.pathname);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (blocker.state === "blocked") dialog.current?.showModal();
    else dialog.current?.close();
  }, [blocker.state]);
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
  return <dialog ref={dialog} className="structure-leave-dialog" aria-labelledby="structure-leave-title" onCancel={event => { event.preventDefault(); if (blocker.state === "blocked") blocker.reset(); }}>
    <h2 id="structure-leave-title">离开款式与变体？</h2><p>尚未保存的输入会丢失。已经发送的请求不会取消或自动重发。</p>
    <div><button type="button" autoFocus onClick={() => { if (blocker.state === "blocked") blocker.reset(); }}>继续编辑</button><button type="button" onClick={() => { if (blocker.state === "blocked") blocker.proceed(); }}>离开此页</button></div>
  </dialog>;
}
