import { useCallback, useState } from "react";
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
  const [revision, setRevision] = useState<string | null>(null);
  const [refreshSequence, setRefreshSequence] = useState(0);
  const refreshRevision = revision === null ? null : `${refreshSequence}:${revision}`;
  const handleRevisionChange = useCallback((nextRevision: string) => {
    setRevision(nextRevision);
    setRefreshSequence((current) => current + 1);
  }, []);

  return (
    <main id="main" tabIndex={-1} className="product-structure-page">
      <ProductBackLink productKey={productKey} />
      <header className="product-structure-page-heading">
        <h1>款式、SKU 与尺码</h1>
        {revision && <span role="status">最近保存版本：{revision}</span>}
      </header>
      <ProductStructureCreateSection productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={handleRevisionChange} />
      <ProductStructureManageSection productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={handleRevisionChange} />
      <ProductSizeConfigurationSection productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={handleRevisionChange} />
    </main>
  );
}
