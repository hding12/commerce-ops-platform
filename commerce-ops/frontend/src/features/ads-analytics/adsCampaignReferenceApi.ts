import { z } from "zod";
import { apiRequest } from "../../shared/api/client";

// The existing read report can preserve decimal strings. Blank/invalid values are not zero.
const amount = z.union([z.number(), z.string(), z.null()]).optional().transform((value) => {
  if (value === null || value === undefined || (typeof value === "string" && !value.trim())) return null;
  const number = Number(value);
  return Number.isFinite(number) && number >= 0 ? number : null;
});
const campaignSchema = z.object({
  id: z.string().nullable(), budget: amount, roas_target: amount, currency_id: z.string().nullable().optional(),
  health: z.object({ impression_share: amount, top_impression_share: amount, lost_impression_share_by_budget: amount, lost_impression_share_by_ad_rank: amount, acos_benchmark: amount }).optional(),
});
const envelope = z.object({ data: z.object({
  channel_account_key: z.string(), campaign_id: z.string(), date_from: z.string(), date_to: z.string(),
  observed_at: z.string(), status: z.enum(["fresh", "partial", "stale", "error"]),
  currency_id: z.string().nullable().optional(), campaigns: z.array(campaignSchema),
}) });
export type CampaignReferenceQuery = { accountKey: string; campaignId: string; dateFrom: string; dateTo: string };

export async function fetchAdsCampaignReference(query: CampaignReferenceQuery, signal?: AbortSignal) {
  const params = new URLSearchParams({ account_key: query.accountKey, campaign_id: query.campaignId, date_from: query.dateFrom, date_to: query.dateTo });
  const { data } = await apiRequest<z.infer<typeof envelope>>(`/api/ads/report?${params}`, { schema: envelope, signal });
  if (data.channel_account_key !== query.accountKey || data.campaign_id !== query.campaignId || data.date_from !== query.dateFrom || data.date_to !== query.dateTo) throw new Error("活动配置与当前范围不一致。");
  if (data.status === "error") throw new Error("活动配置暂不可用。");
  const matches = data.campaigns.filter((row) => row.id === query.campaignId);
  if (matches.length > 1) throw new Error("活动配置身份重复。");
  return { ...data, campaign: matches[0] ?? null };
}
export type AdsCampaignReferenceData = Awaited<ReturnType<typeof fetchAdsCampaignReference>>;
