import { z } from "zod";
import { skuOptionsOf } from "../publish-draft/publishTarget";
import type { PublishDraftSnapshot } from "../publish-draft/draftSchema";
import type { TargetData } from "./targetSchema";

const memberSchema = z.object({
  internal_sku: z.string().nullable().optional(),
  sale_identity: z.string().optional(),
  variant_id: z.string().nullable().optional(),
}).passthrough();
const SHA256 = /^[0-9a-f]{64}$/;
const text = (value: unknown) => typeof value === "string" ? value : typeof value === "number" ? String(value) : "";
const selectedMembers = (snapshot: PublishDraftSnapshot) => Array.isArray(snapshot.selected)
  ? snapshot.selected.map((member) => memberSchema.safeParse(member)).filter((row) => row.success).map((row) => row.data)
  : [];
const saleKey = (packagingId: string, version: number) => `${packagingId}-v${version}`;

function currentPackaging(snapshot: PublishDraftSnapshot, data: TargetData) {
  const id = text(snapshot.packagingId);
  if (!id) return null;
  const version = snapshot.packagingVersion;
  return data.packagings.find((item) => item.packaging_id === id
    && (typeof version !== "number" || item.version === version)) ?? null;
}

export function publishTargetIssues(snapshot: PublishDraftSnapshot, data: TargetData | null): string[] {
  if (!data) return ["商品、包装和主图资料尚未完成读取。"];
  if (text(snapshot.revisionId) && snapshot.revisionId !== data.workspace.revision_id) {
    return [`当前商品资料已更新到 Revision ${data.workspace.revision_id}；草稿仍引用 ${text(snapshot.revisionId)}。内容已保留，请核对后再继续。`];
  }
  if (data.packagingRevisionId && data.packagingRevisionId !== data.workspace.revision_id) {
    return [`销售包装读取对应 Revision ${data.packagingRevisionId}，商品工作区为 ${data.workspace.revision_id}。原快照保留，请重新读取后再选择包装。`];
  }
  const members = selectedMembers(snapshot);
  if (!members.length) return ["请至少选择一个 SKU 或固定组合。"];
  const packagingId = text(snapshot.packagingId);
  const packaging = currentPackaging(snapshot, data);
  if (packagingId && !packaging) return ["已保存的销售包装当前不可用或版本已变化，原值已保留；请重新读取并核对。"];
  if (packaging?.kind === "fixed_bundle") {
    if (members.length !== 1 || members[0]?.sale_identity !== saleKey(packaging.packaging_id, packaging.version)
        || members[0]?.internal_sku) return ["固定组合销售身份与当前包装版本不一致，请重新选择包装。"];
    if (text(members[0]?.units) !== String(packaging.units_per_sale)) return ["固定组合件数与所选包装版本不一致，请重新读取包装。"];
    const activeSkus = new Set(skuOptionsOf(data.workspace).map((option) => option.internal_sku));
    if (packaging.internal_skus.some((sku) => !activeSkus.has(sku))) return ["固定组合引用的 SKU 已不在当前活动商品资料中；包装内容已保留，请先核对。"];
    const media = [packaging.hero_sha256, ...packaging.detail_sha256s];
    if (packaging.publish_readiness?.ready !== true || !SHA256.test(packaging.hero_sha256 || "")
        || packaging.detail_sha256s.length < 1 || media.some((sha) => !sha || !SHA256.test(sha))
        || new Set(media).size !== media.length) return ["固定组合图片尚未就绪：需有一张有效主图和至少一张不同的详情图。"];
    return [];
  }
  if (packaging?.kind === "uniform") {
    const allowed = new Set(packaging.internal_skus);
    if (members.some((member) => !member.internal_sku || !allowed.has(member.internal_sku))) {
      return ["所选 SKU 不完全属于当前均匀包装配置；请重新选择成员。"];
    }
    if (members.some((member) => text(member.units) !== String(packaging.units_per_sale))) {
      return ["成员每套件数与所选均匀包装版本不一致，请重新选择包装。"];
    }
  }
  const heroRef = text(snapshot.heroRef);
  const hero = data.heroes.find((item) => item.hero_version_id === heroRef && item.status === "ready");
  const optionBySku = new Map(skuOptionsOf(data.workspace).map((option) => [option.internal_sku, option]));
  const selectedIds = members.map((member) => member.variant_id
    || optionBySku.get(text(member.internal_sku))?.variant_id || "").filter(Boolean);
  if (!heroRef || !hero) return [heroRef ? "保存的主图版本当前不可用或未就绪，原值已保留；请重新选择。" : "请选择一个就绪主图版本。"];
  if (selectedIds.length !== members.length || !selectedIds.every((id) => hero.bindings.some((binding) => binding.variant_id === id))) {
    return ["所选主图没有覆盖全部已选 SKU；请更换主图，或调整 SKU 范围。"];
  }
  if (packaging?.kind === "uniform" && packaging.hero_version_id !== heroRef) {
    return ["均匀包装绑定的主图不可替换；请重新读取包装配置并核对版本。"];
  }
  return [];
}
