import { useEffect, useState } from "react";
import {
  confirmListingDescriptionBackfill, newChannelManagementKey, previewListingDescriptionBackfill,
} from "./channelManagementApi";
import type { RecordValue } from "./channelManagementApi";
import { asRecord, asRows, roleCanPublish, text } from "./channelManagementModel";
import { beginChannelIntent, clearChannelIntent, pendingChannelIntents } from "./channelManagementIntents";
import type { ChannelIntent } from "./channelManagementIntents";

type Props = {
  channelAccountKey: string;
  listingKey: string;
  channel: unknown;
  externalListingId: unknown;
  plan: RecordValue;
  submissions: RecordValue[];
  onRefresh: () => Promise<RecordValue | null>;
};
type BackfillPreview = RecordValue & {
  publish_submission_id: string;
  plan_id: string;
  channel_account_key: string;
  listing_key: string;
  external_listing_id: string;
  plain_text: string;
  description_sha256: string;
  sequence: number;
};
const DESCRIPTION_SCHEMA = "mercado.item-description.v1";
const HASH = /^[a-f0-9]{64}$/i;
function meta(name: string) { return typeof document === "undefined" ? "" : document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content || ""; }
function succeededParent(submissions: RecordValue[], listingKey: string, accountKey: string): RecordValue | null {
  const candidates = submissions.map((group) => asRecord(group.submission)).filter((sub) =>
    sub.operation === "publish" && sub.status === "succeeded" && sub.listing_key === listingKey
    && sub.channel_account_key === accountKey && typeof sub.submission_id === "string"
    && asRecord(sub.payload).payload_schema_version !== DESCRIPTION_SCHEMA);
  candidates.sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
  return candidates[0] || null;
}
function descriptionSteps(submissions: RecordValue[], parentId: string): RecordValue[] {
  return submissions.map((group) => asRecord(group.submission)).filter((sub) =>
    typeof sub.submission_id === "string" && sub.submission_id.startsWith(`${parentId}.description`)
    && asRecord(sub.payload).payload_schema_version === DESCRIPTION_SCHEMA);
}
function newest(rows: RecordValue[]): RecordValue | null {
  return [...rows].sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || ""))
    || String(b.submission_id).localeCompare(String(a.submission_id)))[0] || null;
}
function createdAfterIntent(row: RecordValue | null, intent: ChannelIntent): boolean {
  const createdAt = typeof row?.created_at === "string" ? Date.parse(row.created_at) : Number.NaN;
  return Number.isFinite(createdAt) && createdAt >= intent.createdAt;
}
function backfillIntent(actor: string, accountKey: string, listingKey: string, parentId: string): ChannelIntent | null {
  return pendingChannelIntents(actor).find((intent) => intent.scope === `description-backfill:${accountKey}:${listingKey}:${parentId}`) || null;
}
function readPreview(value: RecordValue, accountKey: string, listingKey: string, parentId: string, externalId: string): BackfillPreview {
  if (value.publish_submission_id !== parentId || value.channel_account_key !== accountKey || value.listing_key !== listingKey
    || value.external_listing_id !== externalId || typeof value.plain_text !== "string" || !HASH.test(String(value.description_sha256 || ""))
    || typeof value.plan_id !== "string" || !Number.isSafeInteger(value.sequence)) {
    throw new Error("描述预览与当前 Listing、账号或成功发布来源不匹配；未确认补写。");
  }
  return value as BackfillPreview;
}

export function ListingContentMaintenance({ channelAccountKey, listingKey, channel, externalListingId, plan, submissions, onRefresh }: Props) {
  const actorId = meta("app-actor");
  const canPublish = roleCanPublish(meta("app-role"));
  const itemId = typeof externalListingId === "string" && externalListingId ? externalListingId : "";
  const sourcePlanText = typeof asRecord(plan.content).description === "string" ? String(asRecord(plan.content).description).trim() : "";
  const parent = succeededParent(submissions, listingKey, channelAccountKey);
  const parentId = typeof parent?.submission_id === "string" ? parent.submission_id : "";
  const steps = parentId ? descriptionSteps(submissions, parentId) : [];
  const latest = newest(steps);
  const latestStatus = String(latest?.status || "").toLowerCase();
  const expected = Boolean(itemId) && (sourcePlanText !== "" || steps.length > 0);
  const scope = `description-backfill:${channelAccountKey}:${listingKey}:${parentId}`;
  const [preview, setPreview] = useState<BackfillPreview | null>(null);
  const [pendingIntent, setPendingIntent] = useState<ChannelIntent | null>(null);
  const [reviewed, setReviewed] = useState(false);
  const [completed, setCompleted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [error, setError] = useState("");
  const refreshIntent = () => {
    if (!actorId || !parentId) { setPendingIntent(null); return; }
    try { setPendingIntent(backfillIntent(actorId, channelAccountKey, listingKey, parentId)); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "无法读取补写恢复记录。"); }
  };
  /* eslint-disable react-hooks/set-state-in-effect */
  useEffect(() => {
    if (!actorId || !parentId) { setPendingIntent(null); return; }
    try { setPendingIntent(backfillIntent(actorId, channelAccountKey, listingKey, parentId)); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "无法读取补写恢复记录。"); }
  }, [actorId, channelAccountKey, listingKey, parentId]);
  /* eslint-enable react-hooks/set-state-in-effect */

  const readPreviewFor = async (sourceId: string) => {
    const result = await previewListingDescriptionBackfill(sourceId);
    return readPreview(result, channelAccountKey, listingKey, sourceId, itemId);
  };
  const startPreview = async () => {
    if (!canPublish || !actorId || !parentId || !itemId || busy || pendingIntent) return;
    setBusy(true); setError(""); setStatus("正在读取成功发布来源的描述补写预览…");
    try { const next = await readPreviewFor(parentId); setPreview(next); setReviewed(false); setStatus(`已读取目标 Item ${next.external_listing_id} 的描述预览（版本 ${next.sequence}）。`); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "描述预览读取失败；未发送补写。"); setStatus(""); }
    finally { setBusy(false); }
  };
  const confirm = async (existing?: ChannelIntent) => {
    if (!canPublish || !actorId || !preview || !parentId || busy || (existing && !reviewed)) return;
    const body: RecordValue = { expected_description_sha256: preview.description_sha256 };
    let intent: ChannelIntent;
    try {
      intent = existing || beginChannelIntent(actorId, scope, "description-backfill", body, newChannelManagementKey);
      if (JSON.stringify(intent.body) !== JSON.stringify(body)) throw new Error("恢复请求摘要与本次预览不同；禁止替换原请求。");
    } catch (cause) { setError(cause instanceof Error ? cause.message : "无法保存补写原请求；未发送。"); return; }
    setBusy(true); setError(""); setStatus("正在确认独立描述补写任务…");
    try {
      const result = await confirmListingDescriptionBackfill(parentId, preview.description_sha256, intent.key);
      if (!asRecord(result.submission).submission_id || !asRecord(result.job).job_id) throw new Error("补写响应缺少提交或任务身份；保留原请求供核对。");
      clearChannelIntent(intent); setPendingIntent(null); setPreview(null); setReviewed(false);
      setCompleted(true);
      setStatus(`描述补写任务已创建：${text(asRecord(result.submission).submission_id)} · ${text(asRecord(result.job).job_id)}。商品与 Listing 不会重复发布。`);
      await onRefresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "补写请求结果待核对；不会生成新请求标识。");
      setStatus("原补写请求已留存。先核对 Listing 与任务；只允许按同一请求标识恢复。");
      refreshIntent();
    } finally { setBusy(false); }
  };
  const reviewPending = async () => {
    if (!pendingIntent || busy || !parentId || !itemId) return;
    setBusy(true); setError(""); setReviewed(false); setStatus("正在读取 Listing 任务和原成功发布来源…");
    try {
      const fresh = await onRefresh();
      if (!fresh) throw new Error("Listing 读取失败；原请求仍保留。");
      const freshListing = asRecord(fresh.listing);
      if (freshListing.channel_account_key !== channelAccountKey || freshListing.listing_key !== listingKey
        || freshListing.external_listing_id !== itemId) throw new Error("Listing 身份已变化；原请求仅保留，不可恢复。");
      const freshSubs = asRows(fresh.submissions);
      const matchingParent = succeededParent(freshSubs, listingKey, channelAccountKey);
      if (!matchingParent || matchingParent.submission_id !== parentId) throw new Error("成功发布来源已变化；需人工核对，未恢复原请求。");
      const completed = newest(descriptionSteps(freshSubs, parentId));
      if (createdAfterIntent(completed, pendingIntent)) {
        clearChannelIntent(pendingIntent); setPendingIntent(null); setPreview(null);
        setCompleted(true);
        setStatus(`已在 Listing 记录中找到本次描述补写任务 ${text(completed?.submission_id)}（${text(completed?.status)}）；没有重发。`);
        return;
      }
      const currentPreview = await readPreviewFor(parentId);
      if (currentPreview.description_sha256 !== pendingIntent.body.expected_description_sha256) {
        throw new Error("当前描述摘要与原请求不同；为避免覆盖变化，禁止恢复补写。");
      }
      setPreview(currentPreview); setReviewed(true); setStatus("Listing 与原预览摘要已核对。只有明确点击下方按钮才会按原 key/body 恢复。");
    } catch (cause) { setError(cause instanceof Error ? cause.message : "核对失败；原请求仍保留。"); }
    finally { setBusy(false); refreshIntent(); }
  };

  if (channel !== "mercado_libre" || !expected) return null;
  const canStart = canPublish && !!actorId && !!parentId && !!itemId && !busy && !pendingIntent
    && !completed && (!latest || ["failed", "canceled"].includes(latestStatus));
  return <section id="listing-description-state" className="cm-card cm-content-maintenance" aria-busy={busy}>
    <h2>已发布描述补写</h2>
    <p className="cm-muted">从本 Listing 对应的成功发布来源读取描述预览；确认后只创建独立描述补写提交，不重新发布商品。</p>
    <p>外部 Item ID：<code>{itemId || "未回填"}</code> · 当前描述步骤：{latest ? <><code>{text(latest.submission_id)}</code> · {text(latest.status)}</> : "尚无"}</p>
    {latestStatus === "unknown" || latestStatus === "needs_review" || latestStatus === "reconciling"
      ? <p className="cm-notice">补写结果未知或待复核；请查看下方提交与任务，只读核对，不会再次发送。</p>
      : latestStatus === "succeeded" ? <p className="cm-muted">最近描述补写已成功。</p> : null}
    {canStart && <button type="button" onClick={() => void startPreview()}>预览并补齐描述</button>}
    {!canPublish && <p className="cm-muted">当前角色可查看记录；只有 Publisher/Admin 可确认描述补写。</p>}
    {preview && <article className="cm-content-plan"><h3>补写前预览</h3><p>来源提交 <code>{preview.publish_submission_id}</code> · 计划 <code>{preview.plan_id}</code> · 第 {preview.sequence} 次描述版本</p><p>目标 Item：<code>{preview.external_listing_id}</code></p><pre className="cm-listing-description-preview">{preview.plain_text}</pre><p>确认仅提交此摘要对应的描述，不修改商品或 Listing 身份。</p>
      {reviewed ? <button type="button" onClick={() => void confirm(pendingIntent || undefined)} disabled={busy || !canPublish}>按原请求标识恢复补写</button>
        : <button type="button" onClick={() => void confirm()} disabled={busy || !canPublish}>确认补齐描述</button>}
    </article>}
    {pendingIntent && <article className="cm-notice"><p>存在待核对的原补写请求（{new Date(pendingIntent.createdAt).toLocaleString("zh-CN")}）。先核对 Listing/任务，不会自动重发。</p><button type="button" onClick={() => void reviewPending()} disabled={busy}>核对 Listing 与原预览</button></article>}
    {status && <p role="status" className="cm-notice">{status}</p>}{error && <p role="alert" className="cm-failure">{error}</p>}
  </section>;
}
