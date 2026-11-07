import type { JsonRecord } from "../channel-costing/channelCostingModel";
import { costingRequest, newCostingKey } from "../channel-costing/channelCostingApi";

export type PlanCostSubject = {
  kind: "plan";
  plan_id: string;
  internal_sku?: string;
  sale_key?: string;
  packaging_id?: string;
  packaging_version?: number;
};

export type PlanCostBody = {
  subject: PlanCostSubject;
  inputs: { price_clp: number; scenario: "regular" };
  idempotency_key: string;
};

export function newPlanCostingKey(): string {
  return newCostingKey();
}

export function calculatePlanCost(accountKey: string, body: PlanCostBody, key: string): Promise<JsonRecord> {
  if (!accountKey || !key || body.idempotency_key !== key) throw new Error("成本核算账号或原请求标识无效；请求未发送。");
  return costingRequest<JsonRecord>(`/api/costing/accounts/${encodeURIComponent(accountKey)}/calculations`, {
    method: "POST", body, key,
  });
}
