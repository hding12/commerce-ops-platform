import { z } from "zod";

const money = z.string().nullable();
export const categorySchema = z.object({
  key: z.string(),
  label: z.string(),
  amount: money,
  known_amount: z.string(),
  share_pct: z.number().nullable(),
});
export const issueSchema = z.object({
  code: z.string(),
  message: z.string(),
  count: z.number(),
});
export const billingPeriodSchema = z.object({
  account_key: z.string(),
  month: z.string(),
  document_type: z.enum(["BILL", "CREDIT_NOTE"]),
  date_from: z.string().nullable(),
  date_to: z.string().nullable(),
  key: z.string().nullable(),
});
export const releaseStatusSchema = z.enum([
  "released",
  "pending",
  "partial",
  "not_applicable",
  "unknown",
]);
export const releaseSchema = z.object({
  status: releaseStatusSchema,
  checked_at: z.string().nullable(),
  payments: z.array(
    z.object({
      payment_id: z.string().nullable(),
      status: z.string().nullable(),
      released_at: z.string().nullable(),
    }),
  ),
});
export const releaseProgressSchema = z.object({
  total: z.number(),
  released: z.number(),
  pending: z.number(),
  partial: z.number(),
  not_applicable: z.number(),
  unknown: z.number(),
  percent: z.number(),
  checked_at: z.string().nullable(),
});
export const releaseOrderSchema = z.object({
  verified: z.boolean().optional(),
  cash_net: money.optional(),
  lines: z
    .array(
      z.object({
        product_key: money,
        internal_sku: money,
        quantity: z.number(),
        units_per_sale: z.number().nullable(),
        cost_state: z.string(),
        original_cost_amount: money,
      }),
    )
    .optional(),
  order_id: z.string(),
  account_key: z.string(),
  occurred_at: z.string().nullable(),
  product_title: z.string(),
  status: z.string(),
  release_status: releaseStatusSchema,
  release_checked_at: z.string().nullable(),
  gross_amount: money,
  refund_amount: money,
  cost_amount: money,
  contribution: money,
});
export const releaseOrderPageSchema = z.object({
  items: z.array(releaseOrderSchema),
  total: z.number(),
  page: z.number(),
  page_size: z.number(),
});
export type ReleaseFilter = "all" | z.infer<typeof releaseStatusSchema>;
export const overviewSchema = z.object({
  estimate: z
    .object({
      sales: z.string(),
      net: z.string(),
      goods: z.string(),
      exposure: z.string(),
      contribution: z.string(),
      ads: z.string(),
      fee: z.string(),
      discount: z.string(),
      shop: z.string(),
      low: z.string(),
      high: z.string(),
      margin_low: money,
      margin_high: money,
      ads_pct: money,
      goods_pct: money,
      break_even: z.string(),
      pending: z.number(),
    })
    .nullish(),
  monthly_bills: z
    .array(
      z.object({
        account_key: z.string(),
        month: z.string(),
        tax: z
          .object({
            net: z.string(),
            iva: z.string(),
            exempt: z.string(),
            gross: z.string(),
            billed: z.string(),
            credited: z.string(),
          })
          .nullish(),
        state: z.enum(["missing", "incomplete", "mismatch", "settled", "open"]),
        match: z.enum([
          "unavailable",
          "not_needed",
          "amount_date",
          "ambiguous",
          "unmatched",
        ]),
        date_from: money,
        date_to: money,
        expiration_date: money,
        checked_at: money,
        payment_date: money,
        total_amount: money,
        total_perception: money,
        operation_discount: money,
        total_credit_note: money,
        total_payment: money,
        total_collected: money,
        total_debt: money,
        difference: money,
        due: money,
        ledger_amount: money,
      }),
    )
    .optional(),
  period: z.string(),
  mode: z.enum(["month", "year"]),
  currency: z.literal("CLP"),
  status: z.enum(["empty", "partial", "ready"]),
  last_synced_at: z.string().nullable(),
  basis_label: z.string(),
  totals: z.object({
    income: money,
    expenses: money,
    surplus: money,
    margin_pct: z.number().nullable(),
    known_income: z.string(),
    known_expenses: z.string(),
  }),
  income: z.array(categorySchema),
  expenses: z.array(categorySchema),
  months: z.array(
    z.object({
      period: z.string(),
      status: z.string(),
      income: money,
      expenses: money,
      surplus: money,
      margin_pct: z.number().nullable(),
    }),
  ),
  quality: z.object({ order_count: z.number(), issues: z.array(issueSchema) }),
  cancel_loss: money,
  cash: z
    .object({
      complete: z.boolean(),
      as_of: z.string().nullable(),
      credits: money,
      debits: money,
      net: money,
      known_net: z.string().optional(),
      goods_cost: money,
      known_goods_cost: z.string(),
      contribution: money,
      matched_orders: z.number(),
      unassigned_movements: z.number(),
      ambiguous_movements: z.number(),
      cost_coverage: z
        .object({
          total: z.number(),
          known: z.number(),
          unlinked: z.number(),
          missing: z.number(),
          return_pending: z.number(),
        })
        .optional(),
      known_original_goods_cost: z.string().optional(),
      return_original_goods_cost: z.string().optional(),
      known_contribution: z.string().optional(),
      contribution_orders: z.number().optional(),
      operating_surplus: money.optional(),
      operating_surplus_blockers: z.array(z.string()).optional(),
    })
    .nullable()
    .optional(),
  business: z
    .object({
      verified: z.number(),
      sales: money,
      cash: money,
      cost: money,
      contribution: money,
      days: z.array(
        z.object({
          date: z.string(),
          orders: z.number(),
          verified: z.number(),
          sales: money,
        }),
      ),
    })
    .optional(),
  release_progress: releaseProgressSchema.optional(),
  billing_periods: z.array(billingPeriodSchema).optional().default([]),
});
export const entrySchema = z.object({
  entry_id: z.string(),
  account_key: z.string(),
  order_id: z.string().nullable(),
  product_title: z.string(),
  status: z.string(),
  occurred_at: z.string().nullable(),
  amount: money,
  contribution: money,
  category: z.string(),
  description: z.string(),
});
export const pageSchema = z.object({
  items: z.array(entrySchema),
  total: z.number(),
  page: z.number(),
  page_size: z.number(),
});
export const orderDetailSchema = z.object({
  cash: z
    .object({
      complete: z.boolean(),
      as_of: z.string().nullable(),
      group: z
        .object({ order_count: z.number(), net: z.string() })
        .nullable()
        .optional(),
      movements: z.array(
        z.object({
          date: z.string(),
          payment_id: z.string(),
          kind: z.string(),
          description: z.string(),
          credit: z.string(),
          debit: z.string(),
          commission: z.string(),
          shipping: z.string(),
        }),
      ),
    })
    .nullable()
    .optional(),
  release: releaseSchema.optional(),
  order_id: z.string(),
  account_key: z.string(),
  occurred_at: z.string().nullable(),
  status: z.string(),
  items: z.array(
    z.object({
      product_key: z.string().nullable(),
      internal_sku: z.string().nullable(),
      title: z.string(),
      quantity: z.number(),
      units_per_sale: z.number().nullable(),
      cost_amount: money,
      original_cost_amount: money.optional(),
      recovery_amount: money.optional(),
      cost_state: z
        .enum(["known", "unlinked", "missing", "return_pending"])
        .optional(),
    }),
  ),
  cost_breakdown: z
    .object({
      original_cost: money,
      known_original_cost: z.string(),
      recovery_amount: money,
      recovery_pending: z.boolean(),
      net_cost: money,
    })
    .optional(),
  income: z.array(categorySchema),
  expenses: z.array(categorySchema),
  contribution: money,
  evidence: z.array(
    z.object({ label: z.string(), reference: z.string(), amount: money }),
  ),
  issues: z.array(issueSchema),
});
export const accountSchema = z.object({
  account_key: z.string(),
  display_name: z.string(),
  channel: z.literal("mercado_libre"),
  can_sync: z.boolean(),
});
export const jobSchema = z.object({
  job_id: z.string(),
  period: z.string(),
  account_keys: z.array(z.string()),
  status: z.enum([
    "queued",
    "running",
    "succeeded",
    "partial",
    "failed",
    "interrupted",
  ]),
  completed_months: z.number(),
  total_months: z.number(),
  last_error_code: z.string().nullable(),
  created_at: z.string(),
  updated_at: z.string(),
  replayed: z.boolean().optional(),
});
export const envelope = <T>(data: z.ZodType<T>) => z.object({ data });
export type Overview = z.infer<typeof overviewSchema>;
export type Entry = z.infer<typeof entrySchema>;
export type OrderDetail = z.infer<typeof orderDetailSchema>;
export type Account = z.infer<typeof accountSchema>;
export type Job = z.infer<typeof jobSchema>;

export const sections = [
  "经营总览",
  "商品利润",
  "订单明细",
  "资金与账单",
  "待核对",
] as const;
export type Section = (typeof sections)[number];

export const releaseLabels = {
  all: "全部订单",
  released: "已释放",
  pending: "待释放",
  partial: "部分释放",
  not_applicable: "无需释放",
  unknown: "待核实",
};
