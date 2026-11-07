import { useLayoutEffect, useRef, useState } from "react";
import { ProductSizeConfigurationSection, type SizeConfigurationCompletion } from "../product-size-configuration/ProductSizeConfigurationSection";
import type { PublishDraftSnapshot } from "./draftSchema";

export type PublishSizeConfigurationSectionProps = {
  snapshot: PublishDraftSnapshot;
  onChange: (next: PublishDraftSnapshot) => void;
  disabled?: boolean;
};

function actorKey(): string {
  return document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() ?? "";
}

function isFixedBundleMember(value: unknown): boolean {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const member = value as Record<string, unknown>;
  return member.packaging_kind === "fixed_bundle"
    || (member.internal_sku === null && member.variant_key === null
      && typeof member.sale_identity === "string" && Boolean(member.sale_identity.trim()));
}

export function PublishSizeConfigurationSection({ snapshot, onChange, disabled = false }: PublishSizeConfigurationSectionProps) {
  const productKey = typeof snapshot.productKey === "string" ? snapshot.productKey : "";
  const actor = actorKey();
  const context = JSON.stringify([productKey, typeof snapshot.accountKey === "string" ? snapshot.accountKey : "", actor]);
  const detailsRef = useRef<HTMLDetailsElement>(null);
  const detailsOpenRef = useRef(false);
  const snapshotRef = useRef(snapshot);
  const contextRef = useRef(context);
  const changeRef = useRef(onChange);
  const activeContextRef = useRef(true);
  const [status, setStatus] = useState("");
  const hasPackaging = Boolean(snapshot.packagingId ?? snapshot.packaging_id);
  const isFixedBundle = Array.isArray(snapshot.selected) && snapshot.selected.some(isFixedBundleMember);

  useLayoutEffect(() => {
    snapshotRef.current = snapshot;
    contextRef.current = context;
    changeRef.current = onChange;
  }, [context, onChange, snapshot]);

  useLayoutEffect(() => {
    activeContextRef.current = true;
    return () => { activeContextRef.current = false; };
  }, [context]);

  if (!productKey) return null;

  const applyConfiguration = ({ result, request, workspace }: SizeConfigurationCompletion) => {
    if (!activeContextRef.current || contextRef.current !== context || actorKey() !== actor || disabled) return;
    const latest = snapshotRef.current;
    if (latest.productKey !== productKey || latest.revisionId !== request.body.expected_revision_id || latest.revisionId === result.revision_id) return;
    if (!detailsOpenRef.current) {
      setStatus("商品结构配置已在退出期间完成，但草稿未自动更新。请重新读取当前草稿与商品版本后再继续，避免使用旧的 SKU 选择。");
      return;
    }
    const selectedRows = Array.isArray(latest.selected) ? latest.selected.filter((member): member is Record<string, unknown> =>
      Boolean(member && typeof member === "object" && !Array.isArray(member))) : [];
    const fixedBundle = selectedRows.some(isFixedBundleMember);
    if (Boolean(latest.packagingId ?? latest.packaging_id) || fixedBundle) {
      changeRef.current({ ...latest, revisionId: result.revision_id, heroRef: result.hero_version_id });
      setStatus(fixedBundle
        ? "商品结构已更新并同步版本。当前草稿使用固定组合，未自动改动组合销售身份或成员，请在发布目标与包装配置中核对。"
        : "商品结构已更新并同步版本。当前草稿使用销售包装，未自动改动包装销售身份或成员，请在发布目标与包装配置中核对。");
      return;
    }

    const optionById = new Map(workspace.options.map((option) => [option.variant_id, option]));
    const isActiveSelection = (member: Record<string, unknown>) => {
      const sku = typeof member.internal_sku === "string" ? member.internal_sku : "";
      if (!sku) return false;
      if (typeof member.variant_id === "string" && member.variant_id) {
        return workspace.options.some((option) => option.variant_id === member.variant_id && option.internal_sku === sku);
      }
      return workspace.options.filter((option) => option.internal_sku === sku).length === 1;
    };
    const activeRows = selectedRows.filter(isActiveSelection);
    const removedCount = selectedRows.length - activeRows.length;
    const sourceSelection = new Map<string, Record<string, unknown>>();
    for (const sourceId of request.body.source_variant_ids) {
      const sourceOption = request.sources.find((source) => source.variant_id === sourceId);
      const sourceRow = sourceOption && selectedRows.find((member) => member.internal_sku === sourceOption.internal_sku
        && (member.variant_id === sourceId || member.variant_id == null));
      if (sourceRow) sourceSelection.set(sourceId, sourceRow);
    }
    const configuredRows = result.assignments.flatMap((assignment) => {
      const option = optionById.get(assignment.variant_id);
      if (!option || option.internal_sku !== assignment.internal_sku) return [];
      const existing = activeRows.find((member) => member.internal_sku === option.internal_sku
        && member.sale_identity === option.internal_sku
        && (member.variant_id === option.variant_id || member.variant_id == null));
      if (existing) return [{ ...existing, internal_sku: option.internal_sku, sale_identity: option.internal_sku,
        variant_id: option.variant_id, variant_key: option.variant_key }];
      const source = sourceSelection.get(assignment.source_variant_id);
      return [{ internal_sku: option.internal_sku, sale_identity: option.internal_sku, variant_id: option.variant_id,
        variant_key: option.variant_key, price: typeof source?.price === "string" ? source.price : "", qty: "",
        units: typeof source?.units === "string" && source.units ? source.units : "1" }];
    });
    const configuredIdentities = new Set(configuredRows.map((member) => `${String(member.variant_id)}\u001f${String(member.internal_sku)}`));
    const configuredByIdentity = new Map(configuredRows.map((member) => [`${String(member.variant_id)}\u001f${String(member.internal_sku)}`, member]));
    const activeIdentities = new Set(activeRows.map((member) => `${String(member.variant_id)}\u001f${String(member.internal_sku)}`));
    const mergedRows = [...activeRows.map((member) => {
      const identity = `${String(member.variant_id)}\u001f${String(member.internal_sku)}`;
      return configuredIdentities.has(identity) ? configuredByIdentity.get(identity)! : member;
    }), ...configuredRows.filter((member) => !activeIdentities.has(`${String(member.variant_id)}\u001f${String(member.internal_sku)}`))];
    const addedCount = configuredRows.filter((member) => !activeRows.some((prior) => prior.internal_sku === member.internal_sku
      && prior.sale_identity === member.sale_identity)).length;
    changeRef.current({ ...latest, revisionId: result.revision_id, heroRef: result.hero_version_id, selected: mergedRows });
    setStatus(`${removedCount ? `已移除 ${removedCount} 个已归档或不再活动的 SKU，其余活动选择已保留。` : "其余活动 SKU 选择已保留。"} ${addedCount
      ? `已将 ${addedCount} 个新 SKU 加入当前发布选择。价格只沿用明确来源 SKU 的手工价格，数量留空；请补数量并核对新 SKU 的渠道属性、主图和包装。`
      : "当前发布选择中的手工价格和数量已保留，请核对主图与渠道属性。"}`);
  };

  return <section className="card draft-panel publish-size-configuration" aria-labelledby="publish-size-configuration-heading">
    <div className="draft-panel-heading">
      <div><p className="plan-eyebrow">商品结构</p><h3 id="publish-size-configuration-heading">扩展商品尺码</h3></div>
      <span className="draft-count">商品版本 {typeof snapshot.revisionId === "string" ? snapshot.revisionId : "待读取"}</span>
    </div>
    <p className="plan-muted">按活动款式与颜色新增商品 SKU。此处配置商品结构，不是 Paris 或 Mercado Libre 的渠道尺码表。</p>
    {status && <p role="status" className="draft-alert draft-alert-warning">{status}</p>}
    {hasPackaging || isFixedBundle ? <p className="draft-alert draft-alert-warning">{isFixedBundle
      ? "当前草稿使用固定组合。扩展尺码不会自动改写组合销售身份，请先在包装与发布目标中完成适用调整。"
      : "当前草稿选择了销售包装。尺码配置可能影响包装成员，请先在包装与发布目标中核对后再配置。"}</p> : <details ref={detailsRef} className="publish-size-configuration-details"
      onToggle={(event) => { detailsOpenRef.current = event.currentTarget.open; }}>
      <summary onClick={(event) => { detailsOpenRef.current = !event.currentTarget.parentElement?.hasAttribute("open"); }}>配置商品尺码</summary>
      <p className="plan-muted">先预览新增、复用和归档数量，再明确确认保存。退出本区只会收起面板；取消尚未提交的预览不会写入商品。已确认并提交的保存会继续处理，关闭面板不会撤销。</p>
      <ProductSizeConfigurationSection
        productKey={productKey}
        disabled={disabled}
        refreshRevision={typeof snapshot.revisionId === "string" ? snapshot.revisionId : null}
        onConfigured={applyConfiguration}
      />
      <button type="button" className="button-ghost" onClick={() => { detailsOpenRef.current = false; detailsRef.current?.removeAttribute("open"); }}>
        退出尺码配置
      </button>
    </details>}
  </section>;
}
