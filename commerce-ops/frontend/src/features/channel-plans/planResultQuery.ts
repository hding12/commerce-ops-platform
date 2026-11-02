import { useQuery } from "@tanstack/react-query";
import { ApiError, apiRequest } from "../../shared/api/client";
import { queryKey } from "../../shared/query/queryKeys";
import { planResultSchema } from "./planResultSchema";

const ACTIVE_SUBMISSION_STATUSES = new Set(["confirmed", "queued", "sending", "reconciling"]);
const ACTIVE_JOB_STATUSES = new Set(["pending", "running"]);

export function planHasWorkInProgress(result: { progress?: { submissions: Array<{ submission: { status: string }; jobs: Array<{ status: string }> }> } } | undefined): boolean {
  return (result?.progress?.submissions ?? []).some(({ submission, jobs }) =>
    ACTIVE_SUBMISSION_STATUSES.has(submission.status) || jobs.some(({ status }) => ACTIVE_JOB_STATUSES.has(status)),
  );
}

export function usePlanResult(planId: string, actor: string) {
  return useQuery({
    queryKey: queryKey({ actor }, "channel-plan-result", planId),
    enabled: Boolean(planId),
    retry: false,
    refetchOnWindowFocus: false,
    queryFn: async ({ signal }) => {
      const response = await apiRequest(`/api/v1/channel/plans/${encodeURIComponent(planId)}`, {
        signal,
        schema: planResultSchema,
      });
      if (response.data.plan.plan_id !== planId) {
        throw new ApiError({ code: "invalid_response", message: "服务器返回的计划身份与当前请求不一致，请回旧版页面核对。" });
      }
      return response;
    },
    refetchInterval: (query) => query.state.error
      ? false
      : planHasWorkInProgress(query.state.data?.data) ? 15_000 : false,
  });
}
