import { z } from "zod";
const amount = z.number().int().nonnegative();
const step = z.object({
  name: z.string(),
  endpoint: z.string(),
  count: amount,
  ms: amount,
  code: z.number().nullable(),
  retry: z.boolean(),
  reason: z.string(),
});
const task = z.object({
  id: z.string(),
  module: z.string(),
  action: z.string(),
  shop: z.string(),
  source: z.string(),
  actor: z.string(),
  date: z.string(),
  parent: z.string(),
  time: z.string(),
  steps: z.array(step),
  state: z.string(),
  note: z.string(),
});
export const usageSchema = z.object({
  data: z.object({
    shops: z.array(z.string()),
    sources: z.array(z.string()),
    rangeLabel: z.string(),
    lost: amount,
    sent: amount,
    count: amount,
    cached: amount,
    issueCount: amount,
    retries: amount,
    limited: amount,
    ranked: z.array(z.tuple([z.string(), amount])),
    periods: z.array(z.object({ label: z.string(), n: amount, hits: amount })),
    matched: amount,
    rows: z.array(task),
  }),
});
type Step = z.infer<typeof step>;
export type Task = z.infer<typeof task>;
export const format = (n: number) => n.toLocaleString("en-US");
export function total(steps: Step[], pick: (s: Step) => boolean = () => true) {
  return steps.reduce((sum, s) => sum + (pick(s) ? s.count : 0), 0);
}
export const limited = (s: Step) => s.code === 429;
export const retried = (s: Step) => s.retry;
export type Dimension = "module" | "actor" | "endpoint" | "shop" | "action";
