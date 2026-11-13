import { useEffect, useState } from "react";
import { Modal } from "../../shared/ui/Modal";
import { formatMetric } from "./adsAnalyticsModel";
import { fetchAdsCampaignReference } from "./adsCampaignReferenceApi";
import type { AdsCampaignReferenceData, CampaignReferenceQuery } from "./adsCampaignReferenceApi";

type Props = CampaignReferenceQuery & { campaignName: string; actualRoas: number | null; version?: number | null; onClose: () => void };
const healthFields = [
  ["impression_share", "曝光份额"], ["top_impression_share", "顶部曝光份额"],
  ["lost_impression_share_by_budget", "预算损失曝光份额"], ["lost_impression_share_by_ad_rank", "排名损失曝光份额"], ["acos_benchmark", "ACOS 基准"],
] as const;
const observationTime = (value: string) => {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "时间未知" : `${date.toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" })}（北京时间）`;
};

export function AdsCampaignReference(props: Props) {
  return <CampaignReferenceSession key={JSON.stringify([props.accountKey, props.campaignId, props.dateFrom, props.dateTo])} {...props} />;
}

function CampaignReferenceSession({ accountKey, campaignId, dateFrom, dateTo, campaignName, actualRoas, version, onClose }: Props) {
  const [data, setData] = useState<AdsCampaignReferenceData | null>(null);
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void fetchAdsCampaignReference({ accountKey, campaignId, dateFrom, dateTo }, controller.signal).then((value) => {
      if (!controller.signal.aborted) setData(value);
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [accountKey, campaignId, dateFrom, dateTo, attempt]);
  const campaign = data?.campaign;
  return <Modal className="ads-dialog" label="预算与目标" onClose={onClose}>
    <header><h2>预算与目标</h2><button type="button" className="ads-icon-button" aria-label="关闭预算与目标" onClick={onClose}>×</button></header>
    <p className="ads-cost-identity">{campaignName} · {campaignId}</p>
    {error ? <div role="alert"><p>活动配置暂时无法读取，请检查连接、账号权限及日期范围后重试。</p><button type="button" className="ads-button" onClick={() => { setError(false); setAttempt((value) => value + 1); }}>重试读取配置</button></div>
      : !data ? <p role="status">正在读取活动配置…</p>
      : <>
        {data.status !== "fresh" && <p className="ads-inline-warning" role="status">{data.status === "stale" ? "读取失败，显示上次完整快照。" : "部分数据未能读取，缺失字段不代表零。"}</p>}
        <p className="ads-subtle">配置读取于 {observationTime(data.observed_at)}</p>
        {!campaign ? <p>未返回此活动的预算与目标。</p> : <>
          <dl className="ads-cost-values"><div><dt>日均预算</dt><dd>{formatMetric(campaign.budget, "spend", campaign.currency_id || data.currency_id || "币种未知")}</dd></div><div><dt>目标 ROAS</dt><dd>{formatMetric(campaign.roas_target, "roas")}</dd></div></dl>
          <p className="ads-subtle">日均预算不是单日消费硬上限；此配置不代表所选区间的历史目标。</p>
        </>}
        <section className="ads-cost-estimate"><h3>所选区间表现</h3><p className="ads-subtle">{dateFrom} 至 {dateTo} · 数据版本 {version ?? "未知"}</p><dl className="ads-cost-values"><div><dt>实际 ROAS</dt><dd>{formatMetric(actualRoas, "roas")}</dd></div></dl></section>
        {campaign && <details className="ads-campaign-health"><summary>平台健康指标</summary><p className="ads-subtle">{dateFrom} 至 {dateTo} · 本次报表返回的原值，不换算百分比或推断健康评级。</p><dl className="ads-cost-values">{healthFields.map(([field, label]) => <div key={field}><dt>{label}</dt><dd>{campaign.health?.[field] ?? "—"}</dd></div>)}</dl></details>}
      </>}
    <footer><button type="button" className="ads-button" onClick={onClose}>返回广告分析</button></footer>
  </Modal>;
}
