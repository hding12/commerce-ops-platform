import { useCallback, useState } from "react";
import { ProductSizeConfigurationSection } from "../product-size-configuration/ProductSizeConfigurationSection";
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
    <main className="product-structure-page">
      <header className="card product-structure-page-heading">
        <p className="eyebrow">商品维护</p>
        <h1>款式、SKU 与尺码</h1>
        <p>创建、归档或配置尺码后，相关资料会按最新商品版本重新读取；未提交的输入会保留，旧预览需要重新核对。</p>
        {revision && <span role="status">最近保存版本：{revision}</span>}
      </header>
      <ProductStructureCreateSection productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={handleRevisionChange} />
      <ProductStructureManageSection productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={handleRevisionChange} />
      <ProductSizeConfigurationSection productKey={productKey} disabled={disabled} refreshRevision={refreshRevision} onRevisionChange={handleRevisionChange} />
    </main>
  );
}
