import { z } from "zod";
import { apiRequest } from "../../shared/api/client";

const amount = z.number().finite().nonnegative().nullable().optional();
const estimateSchema = z.object({
  calculation_id: z.string(), account_key: z.string(),
  subject: z.object({ item_id: z.string(), variation_id: z.string().nullable().optional() }),
  scenario: z.string(), price_clp: z.number().finite().positive(), calculated_at: z.string(), rule_revision: z.number(),
  totals: z.object({ total_clp: amount, known_subtotal_clp: amount, gross_profit_clp: z.number().finite().nullable().optional() }),
  cost: z.object({ total_clp: amount }).optional(),
  fees: z.object({ listing: z.object({ amount }), shipping: z.object({ amount }) }).optional(),
  custom_fees: z.array(z.object({ label: z.string(), amount_clp: amount })).optional(),
  staleness: z.object({ status: z.string(), reasons: z.array(z.string()).optional() }),
});
const envelope = z.object({ data: z.array(estimateSchema) });
export type AdsCostEstimate = z.infer<typeof estimateSchema>;

export async function fetchAdsCostReference(accountKey: string, itemId: string, signal?: AbortSignal): Promise<AdsCostEstimate[]> {
  const result = await apiRequest<z.infer<typeof envelope>>(`/api/costing/accounts/${encodeURIComponent(accountKey)}/listing-estimates`, {
    method: "POST", body: { item_ids: [itemId] }, schema: envelope, signal,
  });
  if (result.data.some((row) => row.account_key !== accountKey || row.subject.item_id !== itemId)) throw new Error("成本预估与当前商品不一致，请重新读取。");
  return result.data;
}

export function costReferenceValues(row: AdsCostEstimate) {
  const total = row.totals.total_clp ?? null;
  const gross = total === null ? null : row.price_clp - total;
  const reason = total === null ? "成本未齐" : row.staleness.status !== "fresh" ? "预估需重算" : gross === null || gross <= 0 ? "扣广告前毛利不为正" : null;
  return { total, gross, reason, breakEven: reason === null && gross !== null ? row.price_clp / gross : null };
}
