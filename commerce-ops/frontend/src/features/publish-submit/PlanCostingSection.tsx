import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { JsonRecord } from "../channel-costing/channelCostingModel";
import { clp, costLines, estimateSummary, positiveClp, staleReasons } from "../channel-costing/channelCostingModel";
import { CostingApiError, fetchCostingAccounts } from "../channel-costing/channelCostingApi";
import type { PublishPlan } from "./submitSchema";
import { calculatePlanCost, newPlanCostingKey, type PlanCostBody, type PlanCostSubject } from "./planCostingApi";

type PlanMember = Record<string, unknown>;
type MemberOption = { key: string; label: string; subject: PlanCostSubject; price: unknown; identityLabel: string };
type StoredPlanCostIntent = {
  version: 1; actor: string; draftId: string; planId: string; accountKey: string;
  memberKey: string; memberLabel: string; key: string; body: PlanCostBody; status: "pending" | "unknown";
};
type StoredState = { identity: string; value: StoredPlanCostIntent | "invalid" | "unavailable" | null };
type EstimateState = { planScope: string; scope: string; price: string; snapshot: JsonRecord };

const storagePrefix = "commerce-ops:publish-plan-costing";
const MAX_PRICE_CLP = 100_000_000;

function actorId(): string {
  return typeof document === "undefined" ? "" : document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() || "";
}
function storageKey(actor: string, draftId: string, planId: string, accountKey: string): string {
  return `${storagePrefix}:${encodeURIComponent(actor)}:${encodeURIComponent(draftId)}:${encodeURIComponent(planId)}:${encodeURIComponent(accountKey)}`;
}
function scopeIdentity(actor: string, draftId: string, planId: string, accountKey: string): string {
  return `${actor}\u0000${draftId}\u0000${planId}\u0000${accountKey}`;
}
function memberPriceScope(identity: string, option: MemberOption | undefined): string {
  return `${identity}\u0000${option?.key || ""}\u0000${String(option?.price ?? "")}\u0000${option?.subject.packaging_id || ""}:${option?.subject.packaging_version || ""}`;
}
function readIntent(key: string, identity: string): StoredPlanCostIntent | "invalid" | "unavailable" | null {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return null;
    const value = JSON.parse(raw) as Partial<StoredPlanCostIntent>;
    const body = value.body as PlanCostBody | undefined;
    const subject = body?.subject;
    if (value.version !== 1 || !value.actor || !value.draftId || !value.planId || !value.accountKey
      || !value.memberKey || !value.key || value.key !== body?.idempotency_key
      || !subject || subject.kind !== "plan" || subject.plan_id !== value.planId
      || !body.inputs || body.inputs.scenario !== "regular" || !Number.isInteger(body.inputs.price_clp)
      || Number(body.inputs.price_clp) < 1 || Number(body.inputs.price_clp) > MAX_PRICE_CLP
      || !(value.status === "pending" || value.status === "unknown")) return "invalid";
    const expected = scopeIdentity(value.actor, value.draftId, value.planId, value.accountKey);
    return expected === identity ? value as StoredPlanCostIntent : "invalid";
  } catch {
    try { return sessionStorage.getItem(key) === null ? null : "invalid"; }
    catch { return "unavailable"; }
  }
}
function saveIntent(key: string, intent: StoredPlanCostIntent): void {
  try { sessionStorage.setItem(key, JSON.stringify(intent)); }
  catch { throw new Error("无法保存成本请求恢复记录；请求未发送，请检查浏览器存储设置。"); }
}
function clearIntent(key: string): void {
  try { sessionStorage.removeItem(key); }
  catch { throw new Error("原成本请求恢复记录无法清除；请刷新并核对原请求。"); }
}
function isMeli(channel: string): boolean {
  return channel.trim().toLowerCase() === "mercado_libre";
}
function text(value: unknown): string { return typeof value === "string" ? value.trim() : ""; }
function positiveVersion(value: unknown): number | null {
  return Number.isInteger(value) && Number(value) > 0 ? Number(value) : null;
}
function memberOptions(plan: PublishPlan | null): MemberOption[] {
  if (!plan) return [];
  const planRow = plan as Record<string, unknown>;
  const packagingId = text(planRow.packaging_id);
  const packagingVersion = positiveVersion(planRow.packaging_version);
  const rows = Array.isArray(plan.members) ? plan.members : [];
  const options: MemberOption[] = [];
  for (const raw of rows) {
    const member = raw as PlanMember;
    const internalSku = text(member.internal_sku);
    const saleIdentity = text(member.sale_identity);
    const fixedBundle = !internalSku && Boolean(saleIdentity);
    const identity = fixedBundle ? saleIdentity : internalSku;
    if (!identity) continue;
    const memberPackagingId = text(member.packaging_id) || packagingId;
    const memberPackagingVersion = positiveVersion(member.packaging_version) ?? packagingVersion;
    const hasPartialPackaging = Boolean(memberPackagingId) !== Boolean(memberPackagingVersion);
    const subject: PlanCostSubject = {
      kind: "plan", plan_id: hasPartialPackaging ? "" : plan.plan_id,
      ...(fixedBundle ? { sale_key: saleIdentity } : { internal_sku: internalSku }),
      ...(!hasPartialPackaging && memberPackagingId && memberPackagingVersion
        ? { packaging_id: memberPackagingId, packaging_version: memberPackagingVersion } : {}),
    };
    const key = `${fixedBundle ? "sale" : "sku"}:${identity}`;
    const variant = text(member.variant_key);
    const packageName = text(member.packaging_name) || text(planRow.packaging_name);
    const label = fixedBundle
      ? `${packageName ? `${packageName} · ` : "固定组合 · "}${saleIdentity}`
      : `${internalSku}${variant ? ` · ${variant}` : ""}`;
    options.push({ key, label, subject, price: member.price_clp, identityLabel: fixedBundle ? `销售身份 ${saleIdentity}` : `SKU ${internalSku}` });
  }
  const counts = new Map<string, number>();
  for (const option of options) counts.set(option.key, (counts.get(option.key) ?? 0) + 1);
  return options.map((option) => counts.get(option.key)! > 1 ? { ...option, key: `${option.key}:ambiguous`, subject: { ...option.subject, plan_id: "" } } : option);
}
function subjectMatchesMember(subject: PlanCostSubject, option: MemberOption, plan: PublishPlan): boolean {
  return subject.plan_id === plan.plan_id && subject.kind === "plan"
    && (option.subject.sale_key ? subject.sale_key === option.subject.sale_key && !subject.internal_sku
      : subject.internal_sku === option.subject.internal_sku && !subject.sale_key)
    && subject.packaging_id === option.subject.packaging_id
    && subject.packaging_version === option.subject.packaging_version;
}
function safeError(error: unknown): string {
  if (error instanceof CostingApiError) {
    if (error.unknown) return "成本核算结果未知；保留了原请求，请使用原请求恢复，不要新建核算。";
    return error.code ? `成本核算未完成（${error.code}${error.status ? `，HTTP ${error.status}` : ""}）。` : error.message;
  }
  return error instanceof Error ? error.message : "成本核算结果未知；保留原请求供恢复。";
}

export type PlanCostingSectionProps = {
  plan: PublishPlan | null;
  channel: string;
  draftId: string;
  requestedMember?: { key: string; requestId: number } | null;
  disabled?: boolean;
};

export function PlanCostingSection({ plan, channel, draftId, requestedMember = null, disabled = false }: PlanCostingSectionProps) {
  const actor = useMemo(() => actorId(), []);
  const planId = plan?.plan_id || "";
  const accountKey = plan?.channel_account_key || "";
  const identity = scopeIdentity(actor, draftId, planId, accountKey);
  const key = storageKey(actor, draftId, planId, accountKey);
  const options = useMemo(() => memberOptions(plan), [plan]);
  const [selectedChoice, setSelectedChoice] = useState<{ identity: string; key: string } | null>(null);
  const [priceDraft, setPriceDraft] = useState<{ scope: string; value: string } | null>(null);
  const [capability, setCapability] = useState<{ identity: string; state: "loading" | "available" | "unavailable" | "error" }>({ identity: "", state: "loading" });
  const [stored, setStored] = useState<StoredState>({ identity: "", value: null });
  const [estimate, setEstimate] = useState<EstimateState | null>(null);
  const [busyRequest, setBusyRequest] = useState<{ identity: string; generation: number } | null>(null);
  const [errorState, setErrorState] = useState<{ identity: string; value: string }>({ identity: "", value: "" });
  const [noticeState, setNoticeState] = useState<{ identity: string; value: string }>({ identity: "", value: "" });
  const operationLock = useRef<{ identity: string; generation: number } | null>(null);
  const committedIdentity = useRef(identity);
  const requestGeneration = useRef(0);
  const handledRequestId = useRef(0);
  useLayoutEffect(() => {
    if (committedIdentity.current !== identity) {
      committedIdentity.current = identity;
      requestGeneration.current += 1;
    }
  }, [identity]);
  const selectedKey = selectedChoice?.identity === identity ? selectedChoice.key : "";
  const activeOption = options.find((option) => option.key === selectedKey) || options[0];
  const basePriceKey = memberPriceScope(identity, activeOption);
  const defaultPrice = positiveClp(activeOption?.price) ? String(activeOption?.price) : "";
  const priceInput = priceDraft?.scope === basePriceKey ? priceDraft.value : defaultPrice;
  const contextPrice = positiveClp(priceInput);
  const estimateScope = activeOption && plan ? `${basePriceKey}\u0000${activeOption.subject.sale_key || activeOption.subject.internal_sku}\u0000${contextPrice ?? "invalid"}` : "";
  const currentStored = stored.identity === identity ? stored.value : null;
  const storedReady = stored.identity === identity;
  const eligibleChannel = Boolean(plan && isMeli(plan.channel || channel));
  const currentCapability = !eligibleChannel ? "unavailable" : capability.identity === identity ? capability.state : "loading";
  const busy = busyRequest?.identity === identity;
  const selectedIntent = currentStored && typeof currentStored === "object" ? currentStored : null;
  const estimateCurrent = Boolean(estimate && estimate.planScope === identity && estimate.scope === estimateScope && estimate.price === priceInput && estimateScope);
  const visibleEstimate = estimate?.planScope === identity ? estimate : null;
  const currentError = errorState.identity === identity ? errorState.value : "";
  const requestedMemberConflictsWithIntent = Boolean(requestedMember && currentStored && typeof currentStored === "object"
    && currentStored.memberKey !== requestedMember.key);
  const currentNotice = requestedMemberConflictsWithIntent
    ? "已有成本请求待核对；已保留原销售项与请求，先恢复原请求后再切换。"
    : noticeState.identity === identity ? noticeState.value : "";
  const invalidMemberIdentity = Boolean(activeOption && plan && activeOption.subject.plan_id !== plan.plan_id);
  const priceValue = contextPrice && contextPrice <= MAX_PRICE_CLP ? contextPrice : null;

  useEffect(() => {
    if (!planId || !accountKey || !actor || actor === "anonymous" || !isMeli(plan?.channel || channel)) return;
    let active = true;
    const controller = new AbortController();
    void fetchCostingAccounts(controller.signal).then((accounts) => {
      if (active && committedIdentity.current === identity) setCapability({ identity, state: accounts.some((item) => item.account_key === accountKey) ? "available" : "unavailable" });
    }).catch(() => { if (active && committedIdentity.current === identity) setCapability({ identity, state: "error" }); });
    return () => { active = false; controller.abort(); };
  }, [identity, planId, accountKey, actor, plan?.channel, channel]);

  useEffect(() => {
    let active = true;
    queueMicrotask(() => {
      if (!active || committedIdentity.current !== identity) return;
      if (!planId || !accountKey || !actor || actor === "anonymous") { setStored({ identity, value: null }); return; }
      const value = readIntent(key, identity);
      if (value && typeof value === "object") {
        const matchingOption = options.find((option) => option.key === value.memberKey
          && subjectMatchesMember(value.body.subject, option, plan!));
        if (!matchingOption) { setStored({ identity, value: "invalid" }); return; }
        setStored({ identity, value });
        setSelectedChoice({ identity, key: matchingOption.key });
        setPriceDraft({ scope: memberPriceScope(identity, matchingOption), value: String(value.body.inputs.price_clp) });
      } else setStored({ identity, value });
    });
    return () => { active = false; };
  }, [identity, key, planId, accountKey, actor, options, plan]);

  useEffect(() => {
    if (!requestedMember || requestedMember.requestId <= handledRequestId.current || !plan || !storedReady) return;
    if (busy) return;
    let active = true;
    handledRequestId.current = requestedMember.requestId;
    if (currentStored && typeof currentStored === "object") return () => { active = false; };
    if (currentStored !== null) return () => { active = false; };
    const option = options.find((item) => item.key === requestedMember.key);
    if (!option || option.subject.plan_id !== plan.plan_id) {
      queueMicrotask(() => {
        if (active && committedIdentity.current === identity && handledRequestId.current === requestedMember.requestId) {
          setErrorState({ identity, value: "所选售价行无法与当前已保存计划的唯一销售成员匹配；未发送成本请求。" });
        }
      });
      return () => { active = false; };
    }
    queueMicrotask(() => {
      if (!active || committedIdentity.current !== identity || handledRequestId.current !== requestedMember.requestId) return;
      setSelectedChoice({ identity, key: option.key });
      setPriceDraft(null);
      setErrorState({ identity, value: "" });
      setNoticeState({ identity, value: "已按已保存计划选中该销售项。请核对售价后再手动点击核算。" });
    });
    return () => { active = false; };
  }, [requestedMember, plan, storedReady, busy, currentStored, identity, options]);

  const perform = async (intent: StoredPlanCostIntent, replay: boolean) => {
    const startedGeneration = requestGeneration.current;
    if (!plan || disabled || currentCapability !== "available" || busy
      || (operationLock.current?.identity === identity && operationLock.current.generation === startedGeneration)
      || committedIdentity.current !== identity || !actor || actor === "anonymous") return;
    operationLock.current = { identity, generation: startedGeneration };
    if (!replay) {
      if (!storedReady || currentStored !== null) { operationLock.current = null; return; }
      try { saveIntent(key, intent); }
      catch (cause) {
        operationLock.current = null;
        if (committedIdentity.current === identity && requestGeneration.current === startedGeneration) {
          setErrorState({ identity, value: cause instanceof Error ? cause.message : "无法保存安全恢复记录；请求未发送。" });
        }
        return;
      }
      setStored({ identity, value: intent });
    }
    setBusyRequest({ identity, generation: startedGeneration });
    if (committedIdentity.current === identity && requestGeneration.current === startedGeneration) {
      setErrorState({ identity, value: "" });
      setNoticeState({ identity, value: replay ? "正在使用原请求键与正文恢复核算…" : "正在核验计划来源并读取报价…" });
    }
    try {
      const snapshot = await calculatePlanCost(accountKey, intent.body, intent.key);
      clearIntent(key);
      if (committedIdentity.current === identity && requestGeneration.current === startedGeneration) {
        setStored({ identity, value: null });
        setEstimate({ planScope: identity, scope: estimateScope, price: String(intent.body.inputs.price_clp), snapshot });
        setNoticeState({ identity, value: replay ? "原核算请求已恢复；这是原请求的结果。" : "核算完成。估算为本地快照，不会修改发布计划。发布售价变化后需重新核算。" });
      }
    } catch (cause) {
      const unknown = !(cause instanceof CostingApiError) || cause.unknown;
      if (!unknown) {
        try {
          clearIntent(key);
          if (committedIdentity.current === identity && requestGeneration.current === startedGeneration) setStored({ identity, value: null });
        } catch {
          if (committedIdentity.current === identity && requestGeneration.current === startedGeneration) setErrorState({ identity, value: "请求失败且恢复记录无法清除；请刷新并核对原请求。" });
        }
      } else {
        const pending = { ...intent, status: "unknown" as const };
        try { saveIntent(key, pending); } catch { /* Pre-send record remains the recovery source. */ }
        if (committedIdentity.current === identity && requestGeneration.current === startedGeneration) setStored({ identity, value: pending });
      }
      if (committedIdentity.current === identity && requestGeneration.current === startedGeneration) setErrorState({ identity, value: safeError(cause) });
    } finally {
      if (operationLock.current?.identity === identity && operationLock.current.generation === startedGeneration) operationLock.current = null;
      setBusyRequest((current) => current?.identity === identity && current.generation === startedGeneration ? null : current);
    }
  };

  const calculate = () => {
    if (!plan || !activeOption || !priceValue || priceValue > MAX_PRICE_CLP || !storedReady || currentStored !== null || disabled) return;
    if (invalidMemberIdentity) { setErrorState({ identity, value: "计划成员销售身份重复，或包装 ID/版本不完整；已停止核算。" }); return; }
    if (activeOption.subject.plan_id !== plan.plan_id) { setErrorState({ identity, value: "计划成员身份不完整，已停止核算。" }); return; }
    let requestKey: string;
    try { requestKey = newPlanCostingKey(); }
    catch (cause) { setErrorState({ identity, value: cause instanceof Error ? cause.message : "无法生成安全请求标识；请求未发送。" }); return; }
    const body: PlanCostBody = {
      subject: activeOption.subject,
      inputs: { price_clp: priceValue, scenario: "regular" },
      idempotency_key: requestKey,
    };
    const intent: StoredPlanCostIntent = {
      version: 1, actor, draftId, planId, accountKey,
      memberKey: activeOption.key, memberLabel: activeOption.label,
      key: requestKey, body, status: "pending",
    };
    void perform(intent, false);
  };

  const recover = () => {
    if (!selectedIntent || !plan || disabled || busy || selectedIntent.actor !== actor || selectedIntent.draftId !== draftId
      || selectedIntent.planId !== planId || selectedIntent.accountKey !== accountKey
      || !activeOption || !subjectMatchesMember(selectedIntent.body.subject, activeOption, plan)) {
      setErrorState({ identity, value: "原核算请求与当前计划成员不匹配；没有重发，请刷新并核对当前计划。" }); return;
    }
    void perform(selectedIntent, true);
  };

  if (!plan) return <section aria-label="计划售价核算">
    <h3>核算此售价</h3><p>请先保存计划并关联草稿，再按已保存的 SKU 或固定组合身份核算。</p>
  </section>;

  return <section aria-label="计划售价核算">
    <h3>核算此售价</h3>
    <p>按保存的计划来源核算常规售价。结果是本地成本快照，不修改发布计划或渠道；售价变化后原估算失效。</p>
    {currentCapability === "loading" && <p role="status">正在核对此账号是否开放成本核算…</p>}
    {currentCapability === "error" && <p role="alert">账号核算权限暂时无法核对，核算已关闭；可刷新本页面后重试。</p>}
    {currentCapability === "unavailable" && <p role="status">当前渠道或账号未开放成本核算；不会发送请求。</p>}
    {options.length === 0 && <p role="status">计划没有可核对的 SKU 或固定组合身份。</p>}
    {options.length > 0 && <>
      <label>销售成员
        <select value={selectedKey || options[0]!.key} disabled={busy || Boolean(selectedIntent) || disabled} onChange={(event) => {
          const option = options.find((item) => item.key === event.currentTarget.value); if (!option) return;
          setSelectedChoice({ identity, key: option.key }); setPriceDraft(null); setErrorState({ identity, value: "" }); setNoticeState({ identity, value: "" });
        }}>
          {options.map((option) => <option key={option.key} value={option.key}>{option.label}{option.subject.plan_id ? "" : " · 身份重复"}</option>)}
        </select>
      </label>
      {activeOption && <p>核算身份：{activeOption.identityLabel}{activeOption.subject.sale_key ? "（固定组合独立销售身份）" : ""}</p>}
      {invalidMemberIdentity && <p role="status">销售身份重复或包装 ID/版本不完整，暂不能核算。</p>}
      <label>本次核算售价（CLP）
        <input type="number" min="1" max={MAX_PRICE_CLP} step="1" inputMode="numeric" value={priceInput}
          disabled={busy || Boolean(selectedIntent) || disabled}
          onChange={(event) => { setPriceDraft({ scope: basePriceKey, value: event.currentTarget.value }); setErrorState({ identity, value: "" }); setNoticeState({ identity, value: "售价已变化，请重新核算。旧估算已失效。" }); }} />
      </label>
      {priceValue ? <p>当前核算售价：{clp(priceValue)}。仅用于估算，不写回计划。</p> : <p role="alert">售价必须为 1 至 {MAX_PRICE_CLP.toLocaleString("es-CL")} CLP 正整数。</p>}
      {currentError && <p role="alert">{currentError}</p>}
      {currentNotice && <p role="status">{currentNotice}</p>}
      {currentStored === "invalid" && <div role="alert"><strong>原核算恢复记录无法验证。</strong><p>为避免丢失或错用原请求，本计划的新核算已关闭。请刷新后核对。</p></div>}
      {currentStored === "unavailable" && <p role="alert">浏览器存储暂不可用；已停止核算请求。</p>}
      {selectedIntent && <div role="group" aria-label="恢复未确认的成本请求">
        <p>计划 {selectedIntent.planId} 的 {selectedIntent.memberLabel} 核算结果待核对。恢复会使用原请求键和完整正文，不创建新请求。</p>
        <button type="button" disabled={busy || disabled || currentCapability !== "available"} onClick={recover}>恢复原核算请求</button>
      </div>}
      <button type="button" disabled={busy || !storedReady || Boolean(selectedIntent) || currentStored === "invalid" || currentStored === "unavailable" || currentCapability !== "available" || !activeOption || invalidMemberIdentity || !priceValue || priceValue > MAX_PRICE_CLP || disabled}
        onClick={calculate}>{busy ? "核算中…" : "核算此售价"}</button>
      {visibleEstimate && <section aria-label="核算结果">
        {estimateCurrent ? <h4>当前价格估算</h4> : <h4>之前的估算已失效</h4>}
        {!estimateCurrent && <p role="status">成员身份或售价已变化；以下数值仅供查看，不能视为当前价格估算。</p>}
        <p>核算售价：{clp(visibleEstimate.snapshot.price_clp ?? visibleEstimate.price)}</p>
        <p>{estimateSummary(visibleEstimate.snapshot)}</p>
        <p>来源：已保存发布计划；报价与成本缺项按服务端结果显示，不按零补齐。</p>
        {costLines(visibleEstimate.snapshot).length > 0 ? <ul>{costLines(visibleEstimate.snapshot).map((line, index) => <li key={`${index}:${line}`}>{line}</li>)}</ul> : <p>成本明细未知或未返回。</p>}
        {staleReasons(visibleEstimate.snapshot).map((reason) => <p key={reason} role="status">估算来源提示：{reason}。</p>)}
        {typeof visibleEstimate.snapshot.calculated_at === "string" && <small>核算时间：{visibleEstimate.snapshot.calculated_at}</small>}
      </section>}
    </>}
  </section>;
}
