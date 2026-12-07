import { z } from "zod";

const money = z.string().nullable();
export const categorySchema = z.object({ key: z.string(), label: z.string(), amount: money, known_amount: z.string(), share_pct: z.number().nullable() });
export const issueSchema = z.object({ code: z.string(), message: z.string(), count: z.number() });
export const billingPeriodSchema = z.object({ account_key: z.string(), month: z.string(), document_type: z.enum(["BILL", "CREDIT_NOTE"]), date_from: z.string().nullable(), date_to: z.string().nullable(), key: z.string().nullable() });
export const overviewSchema = z.object({
  period: z.string(), mode: z.enum(["month", "year"]), currency: z.literal("CLP"), status: z.enum(["empty", "partial", "ready"]),
  last_synced_at: z.string().nullable(), basis_label: z.string(), totals: z.object({ income: money, expenses: money, surplus: money, margin_pct: z.number().nullable(), known_income: z.string(), known_expenses: z.string() }),
  income: z.array(categorySchema), expenses: z.array(categorySchema), months: z.array(z.object({ period: z.string(), status: z.string(), income: money, expenses: money, surplus: money, margin_pct: z.number().nullable() })),
  quality: z.object({ order_count: z.number(), issues: z.array(issueSchema) }), cancel_loss: money,
  billing_periods: z.array(billingPeriodSchema).optional().default([]),
});
export const entrySchema = z.object({ entry_id: z.string(), account_key: z.string(), order_id: z.string().nullable(), product_title: z.string(), status: z.string(), occurred_at: z.string().nullable(), amount: money, contribution: money, category: z.string(), description: z.string() });
export const pageSchema = z.object({ items: z.array(entrySchema), total: z.number(), page: z.number(), page_size: z.number() });
export const orderDetailSchema = z.object({ order_id: z.string(), account_key: z.string(), occurred_at: z.string().nullable(), status: z.string(), items: z.array(z.object({ product_key: z.string().nullable(), internal_sku: z.string().nullable(), title: z.string(), quantity: z.number(), units_per_sale: z.number().nullable(), cost_amount: money })), income: z.array(categorySchema), expenses: z.array(categorySchema), contribution: money, evidence: z.array(z.object({ label: z.string(), reference: z.string(), amount: money })), issues: z.array(issueSchema) });
export const accountSchema = z.object({ account_key: z.string(), display_name: z.string(), channel: z.literal("mercado_libre"), can_sync: z.boolean() });
export const jobSchema = z.object({ job_id: z.string(), period: z.string(), account_keys: z.array(z.string()), status: z.enum(["queued", "running", "succeeded", "partial", "failed", "interrupted"]), completed_months: z.number(), total_months: z.number(), last_error_code: z.string().nullable(), created_at: z.string(), updated_at: z.string(), replayed: z.boolean().optional() });
export const envelope = <T,>(data: z.ZodType<T>) => z.object({ data });
export type Overview = z.infer<typeof overviewSchema>;
export type Entry = z.infer<typeof entrySchema>;
export type OrderDetail = z.infer<typeof orderDetailSchema>;
export type Account = z.infer<typeof accountSchema>;
export type Job = z.infer<typeof jobSchema>;
