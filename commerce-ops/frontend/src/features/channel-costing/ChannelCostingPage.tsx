import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import type { Account, CostIntent, CostRule, CostSubject, EstimateIntent, JsonRecord, RulesIntent } from "./channelCostingModel";
import { clp, costLines, estimateSummary, list, positiveClp, record, rowKey, safeCostImage, staleReasons, subjectFor } from "./channelCostingModel";
import { calculate, CostingApiError, fetchCostingAccounts, fetchCostingCatalog, fetchListingEstimates, fetchRules, newCostingKey, saveRules } from "./channelCostingApi";
import "./channelCosting.css";

type Props = { initialAccountKey?: string };
const intentKey = (actor: string, account: string) => `commerce-ops:costing:${encodeURIComponent(actor)}:${encodeURIComponent(account)}`;
function actorFromPage() { return typeof document === "undefined" ? "" : document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content || ""; }
function adminFromPage() { return typeof document !== "undefined" && document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase() === "admin"; }
type ParsedIntent = CostIntent | { invalid: true; accountKey: string };
function hasExactKeys(value: JsonRecord, expected: string[]) { return Object.keys(value).sort().join("|") === [...expected].sort().join("|"); }
function parseIntent(actor: string, account: string): ParsedIntent | null {
  try {
    const raw = sessionStorage.getItem(intentKey(actor, account)); if (!raw) return null;
    const value = JSON.parse(raw) as CostIntent; const body = record(value?.body); const subject = record(body.subject); const inputs = record(body.inputs);
    const validHeader = value?.version === 1 && value.actor === actor && value.accountKey === account && typeof value.key === "string" && value.key.length >= 8 && body.idempotency_key === value.key;
    const validEstimate = value.action === "estimate" && hasExactKeys(body, ["idempotency_key", "subject", "inputs"]) && hasExactKeys(subject, ["kind", "item_id", ...(subject.variation_id === undefined ? [] : ["variation_id"])]) && subject.kind === "listing" && typeof subject.item_id === "string" && /^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$/.test(subject.item_id) && ["regular", "promotion"].includes(String(inputs.scenario)) && hasExactKeys(inputs, ["scenario", ...(inputs.price_clp === undefined ? [] : ["price_clp"])]) && (inputs.price_clp === undefined || (Number.isInteger(inputs.price_clp) && Number(inputs.price_clp) >= 1 && Number(inputs.price_clp) <= 100_000_000)) && typeof value.rowKey === "string" && value.rowKey === `${subject.item_id}::${typeof subject.variation_id === "string" ? subject.variation_id : ""}`;
    const validRules = value.action === "rules" && hasExactKeys(body, ["idempotency_key", "expected_revision", "rules"]) && Array.isArray(body.rules) && Number.isInteger(body.expected_revision) && Number(body.expected_revision) >= 0 && body.rules.every((rule) => { const item = record(rule); return hasExactKeys(item, ["kind", "value", "label"]) && ["percent", "fixed_clp"].includes(String(item.kind)) && typeof item.value === "string" && typeof item.label === "string"; });
    return validHeader && (validEstimate || validRules) ? value : { invalid: true, accountKey: account };
  }
  catch { return { invalid: true, accountKey: account }; }
}
function persistIntent(intent: CostIntent) { try { sessionStorage.setItem(intentKey(intent.actor, intent.accountKey), JSON.stringify(intent)); } catch { throw new Error("无法保存原请求恢复记录；请求未发送，请检查浏览器存储设置。"); } }
function clearIntent(intent: CostIntent) { try { sessionStorage.removeItem(intentKey(intent.actor, intent.accountKey)); } catch { throw new Error("原请求记录无法清除，请刷新后核对当前状态。"); } }
function rowsFromEstimate(data: JsonRecord[]) {
  const result = new Map<string, JsonRecord>();
  for (const item of data) {
    const subject = record(item.subject); if (typeof subject.item_id !== "string") continue;
    result.set(`${subject.item_id}::${typeof subject.variation_id === "string" ? subject.variation_id : ""}::${String(item.scenario || "regular")}`, item);
  }
  return result;
}
function snapshotCard(snapshot: JsonRecord, label: string, currentRevision?: number) {
  const stale = staleReasons(snapshot);
  if (currentRevision !== undefined && Number.isInteger(snapshot.rule_revision) && snapshot.rule_revision !== currentRevision && !stale.includes("店铺规则已变化")) stale.push("店铺规则已变化");
  const lines = costLines(snapshot); const inputs = record(snapshot.inputs); const source = record(snapshot.source);
  return <article className="cc-snapshot" key={`${label}:${String(snapshot.calculation_id || snapshot.calculated_at || "snapshot")}`}>
    <header><strong>{label === "regular" ? "常规价" : "活动价"}</strong><span>{estimateSummary(snapshot)}</span></header>
    <p className="cc-price-line">售价 {clp(snapshot.price_clp)} · 规则版本 {Number.isInteger(snapshot.rule_revision) ? String(snapshot.rule_revision) : "未知"} · {typeof snapshot.calculated_at === "string" ? new Date(snapshot.calculated_at).toLocaleString("zh-CN") : "时间未知"}</p>
    {stale.length > 0 && <p className="cc-warning">结果需要刷新：{stale.join("、")}</p>}
    {lines.length > 0 && <details><summary>成本组成与来源</summary><ul>{lines.map((line, index) => <li key={`${index}:${line}`}>{line}</li>)}</ul><small>平台费用取自官方报价接口；缺少来源时保留未知，不按零计。</small></details>}
    {Object.keys(source).length > 0 && <small className="cc-muted">已绑定商品/包装成本来源；详情中的实物 SKU 与件数来自已解析计划。</small>}
    {inputs.price_clp !== undefined && typeof snapshot.scenario === "string" && <span className="cc-scenario-hidden">{String(snapshot.scenario)}</span>}
  </article>;
}
function fixedBundleParts(value: unknown) {
  return list(value).map((part) => {
    const quantity = part.quantity_per_set;
    return `${String(part.internal_sku || "SKU 未知")} × ${Number.isInteger(quantity) && Number(quantity) > 0 ? String(quantity) : "数量未知"}`;
  });
}

export function ChannelCostingPage({ initialAccountKey }: Props) {
  const actor = useMemo(() => actorFromPage(), []); const canAdmin = useMemo(() => adminFromPage(), []);
  const [accounts, setAccounts] = useState<Account[]>([]); const [accountKey, setAccountKey] = useState(initialAccountKey || "");
  const [catalog, setCatalog] = useState<JsonRecord[]>([]); const [estimates, setEstimates] = useState<Map<string, JsonRecord>>(new Map());
  const [loadedAccount, setLoadedAccount] = useState(""); const [rulesAccount, setRulesAccount] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set()); const [priceInputs, setPriceInputs] = useState<Record<string, string>>({});
  const [scenario, setScenario] = useState<"regular" | "promotion">("regular"); const [manualItemId, setManualItemId] = useState(""); const [manualPrice, setManualPrice] = useState(""); const [manualSnapshot, setManualSnapshot] = useState<JsonRecord | null>(null);
  const [rules, setRules] = useState<CostRule[]>([]); const [revision, setRevision] = useState(0); const [rulesDirty, setRulesDirty] = useState(false);
  const [refreshEpoch, setRefreshEpoch] = useState(0); const [dataReady, setDataReady] = useState(false);
  const [intentState, setIntent] = useState<ParsedIntent | null>(null); const [busy, setBusy] = useState(false); const [status, setStatus] = useState("请选择账号载入已关联商品。"); const [progress, setProgress] = useState(""); const [error, setError] = useState("");
  const generation = useRef(0); const busyRef = useRef(false);
  useEffect(() => { busyRef.current = busy; }, [busy]);
  const intent = intentState && "accountKey" in intentState && intentState.accountKey === accountKey ? intentState : actor && accountKey ? parseIntent(actor, accountKey) : null;
  const visibleCatalog = useMemo(() => loadedAccount === accountKey ? catalog : [], [loadedAccount, accountKey, catalog]);
  const visibleEstimates = loadedAccount === accountKey ? estimates : new Map<string, JsonRecord>();

  useEffect(() => {
    const controller = new AbortController();
    void fetchCostingAccounts(controller.signal).then((result) => {
      if (controller.signal.aborted) return;
      setAccounts(result);
      if (initialAccountKey && result.some((item) => item.account_key === initialAccountKey)) setAccountKey(initialAccountKey);
      else if (!accountKey && result.length === 1) setAccountKey(result[0]!.account_key);
      if (!result.length) setStatus("当前没有可访问的渠道账号。");
    }).catch((cause) => { if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : "账号载入失败。"); });
    return () => controller.abort();
    // Initial route selection is read only once; later account changes are user-driven.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const sequence = ++generation.current; const controller = new AbortController();
    if (!accountKey) return () => controller.abort();
    const recovered = actor ? parseIntent(actor, accountKey) : null;
    void (async () => {
      try {
        const catalogPromise = fetchCostingCatalog(accountKey, controller.signal);
        const rulesPromise = canAdmin ? fetchRules(accountKey, controller.signal) : Promise.resolve(null);
        const [rows, rulesData] = await Promise.all([catalogPromise, rulesPromise]);
        if (controller.signal.aborted || sequence !== generation.current) return;
        setCatalog(rows); setEstimates(new Map()); setLoadedAccount(accountKey);
        if (rulesData) { setRevision(Number.isInteger(rulesData.revision) ? Number(rulesData.revision) : 0); setRules(list(rulesData.rules).map((item) => ({ kind: item.kind === "fixed_clp" ? "fixed_clp" : "percent", value: String(item.value ?? ""), label: String(item.label ?? "") }))); setRulesAccount(accountKey); }
        if (recovered) setStatus("发现尚未核对的原请求；使用恢复按钮可用原键与原内容安全核对。新操作保持锁定。");
        else setStatus(`${rows.length} 个精确关联销售项已载入；既有成本结果正在读取。`);
        const ids = [...new Set(rows.map((row) => String(row.external_listing_id)))];
        const latest = await fetchListingEstimates(accountKey, ids, controller.signal);
        if (controller.signal.aborted || sequence !== generation.current) return;
        setEstimates(rowsFromEstimate(latest)); setDataReady(true); setError(""); setStatus(`${rows.length} 个精确关联销售项已载入${latest.length ? `，显示 ${latest.length} 条最近核算结果` : "，尚无历史核算结果"}。`);
      } catch (cause) { if (!controller.signal.aborted && sequence === generation.current) { setDataReady(false); setError(cause instanceof Error ? cause.message : "载入失败，请重试。"); setStatus("部分数据未载入；已显示的旧快照只读，可刷新重试。"); } }
    })();
    return () => controller.abort();
  }, [accountKey, actor, canAdmin, refreshEpoch]);

  const lockedByUnknown = !!intent; const writesLocked = lockedByUnknown || !dataReady;
  const subjectForIntent = (value: CostIntent): CostSubject | null => value.action === "estimate" && record(value.body).subject ? record(value.body).subject as CostSubject : null;
  const updateEstimate = (snapshot: JsonRecord, key: string) => setEstimates((current) => new Map(current).set(key, snapshot));
  const runEstimate = async (row: JsonRecord, priceOverride?: number, useScenario = scenario, replay?: EstimateIntent) => {
    if (busyRef.current || (writesLocked && !replay) || !actor || !accountKey) return false;
    const subject = replay ? record(replay.body).subject as CostSubject : subjectFor(row); if (!subject) { setError("该目录行缺少完整渠道身份，无法核算。"); return false; }
    const price = replay ? null : priceOverride ?? positiveClp(row.current_price ?? row.price_clp ?? record(row.channel_inventory).current_price ?? record(row.channel_inventory).price_clp ?? record(row.channel_inventory).price);
    let body: JsonRecord; let request: EstimateIntent;
    const requestGeneration = generation.current;
    try {
      body = replay?.body || { subject, inputs: { scenario: useScenario, ...(price ? { price_clp: price } : {}) }, idempotency_key: replay?.key || newCostingKey() };
      request = replay || { version: 1, actor, accountKey, action: "estimate", key: String(body.idempotency_key), body, rowKey: rowKey(row) };
      if (!replay) persistIntent(request); setIntent(request); setBusy(true); busyRef.current = true; setError(""); setStatus(`正在核算 ${String(row.external_listing_id)}；平台费用通过官方查询读取…`);
    }
    catch (cause) { setError(cause instanceof Error ? cause.message : "无法保存恢复记录；未发送请求。"); return; }
    try {
      const snapshot = await calculate(accountKey, body as { subject: CostSubject; inputs: { scenario: "regular" | "promotion"; price_clp?: number }; idempotency_key: string }, request.key);
      if (generation.current !== requestGeneration) return false;
      updateEstimate(snapshot, `${subject.item_id}::${subject.variation_id || ""}::${String(snapshot.scenario || useScenario)}`);
      clearIntent(request); setIntent(null); setStatus(`${String(row.external_listing_id)} 核算完成。`);
      return true;
    } catch (cause) {
      if (cause instanceof CostingApiError && !cause.unknown) { try { clearIntent(request); setIntent(null); } catch { setError("请求失败但无法清除本地恢复记录；请刷新核对后再继续。"); } }
      setError(cause instanceof Error ? cause.message : "核算结果未知；保留原请求供安全恢复。");
      if (cause instanceof CostingApiError && cause.unknown) setIntent(request);
      setStatus(cause instanceof CostingApiError && cause.unknown ? "核算结果未知；请用同一请求标识恢复，不会创建新的核算请求。" : "核算未成功；可修正输入后重新核算。");
      return false;
    } finally { setBusy(false); busyRef.current = false; }
  };

  const saveRuleSet = async (replay?: RulesIntent) => {
    if (busyRef.current || (writesLocked && !replay) || !canAdmin || !actor || !accountKey) return;
    let body: JsonRecord;
    try { body = replay?.body || { rules, expected_revision: revision, idempotency_key: newCostingKey() }; }
    catch (cause) { setError(cause instanceof Error ? cause.message : "无法生成安全请求标识；未保存规则。"); return; }
    const values = list(body.rules).map((item) => ({ kind: item.kind === "fixed_clp" ? "fixed_clp" as const : "percent" as const, value: String(item.value ?? "").trim(), label: String(item.label ?? "").trim() }));
    const normalizedLabels = values.map((rule) => rule.label.toLocaleLowerCase());
    if (!replay && (values.length > 50 || values.some((rule) => {
      if (!rule.label || rule.label.length > 80 || rule.value.length > 40 || !/^(?:\d+(?:\.\d+)?|\.\d+)$/.test(rule.value)) return true;
      const numeric = Number(rule.value);
      return rule.kind === "percent" ? numeric > 100 : !Number.isInteger(numeric);
    }) || new Set(normalizedLabels).size !== normalizedLabels.length)) { setError("规则名称须唯一；百分比为 0–100，固定 CLP 必须为整数；最多 50 条。"); return; }
    const normalizedBody = replay ? body : { rules: values, expected_revision: revision, idempotency_key: String(body.idempotency_key) };
    let request: RulesIntent;
    const requestGeneration = generation.current;
    try { request = replay || { version: 1, actor, accountKey, action: "rules", key: String(normalizedBody.idempotency_key), body: normalizedBody }; if (!replay) persistIntent(request); setIntent(request); setBusy(true); busyRef.current = true; setError(""); setStatus(`正在保存店铺规则版本 ${revision}…`); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "无法保存原请求记录；未发送规则更新。"); return; }
    try {
      const saved = await saveRules(accountKey, request.body as { rules: CostRule[]; expected_revision: number; idempotency_key: string }, request.key);
      if (generation.current !== requestGeneration) return;
      setRevision(Number.isInteger(saved.revision) ? Number(saved.revision) : revision + 1); setRulesDirty(false); clearIntent(request); setIntent(null); setStatus(`店铺规则已保存，当前版本 ${String(saved.revision ?? revision + 1)}。`);
    } catch (cause) {
      if (cause instanceof CostingApiError && !cause.unknown) { try { clearIntent(request); setIntent(null); } catch { setError("规则请求失败但无法清除恢复记录；请刷新核对。"); } }
      setError(cause instanceof Error ? cause.message : "规则保存结果未知；请核对或恢复原请求。"); setStatus(cause instanceof CostingApiError && cause.unknown ? "保存结果未知；仅可用同一版本、内容和请求标识恢复。" : "规则未确认保存；读取当前版本后再调整。");
      return false;
    } finally { setBusy(false); busyRef.current = false; }
  };

  const calculateManual = async () => {
    const itemId = manualItemId.trim(); const rawPrice = manualPrice;
    if (!accountKey || !actor || busyRef.current || writesLocked) return;
    if (!/^MLC[0-9]{1,30}$/.test(itemId)) { setError("请输入准确的 Mercado Libre Item ID（MLC 后接数字）。"); return; }
    const price = rawPrice ? positiveClp(rawPrice) : null;
    if (rawPrice && (!price || price > 100_000_000)) { setError("售价须为 1 至 100,000,000 的 CLP 正整数。"); return; }
    const subject: CostSubject = { kind: "listing", item_id: itemId };
    const manualRow = { external_listing_id: itemId };
    const requestGeneration = generation.current;
    let request: EstimateIntent;
    try {
      const body = { subject, inputs: { scenario, ...(price ? { price_clp: price } : {}) }, idempotency_key: newCostingKey() };
      request = { version: 1, actor, accountKey, action: "estimate", key: body.idempotency_key, body, rowKey: rowKey(manualRow) };
      persistIntent(request); setIntent(request); setBusy(true); busyRef.current = true; setError(""); setStatus("正在验证账号归属并核算…");
    } catch (cause) { setError(cause instanceof Error ? cause.message : "无法保存安全恢复记录；请求未发送。"); return; }
    try {
      const snapshot = await calculate(accountKey, request.body as { subject: CostSubject; inputs: { scenario: "regular" | "promotion"; price_clp?: number }; idempotency_key: string }, request.key);
      if (generation.current !== requestGeneration) return;
      setManualSnapshot(snapshot); clearIntent(request); setIntent(null); setStatus(`Item ${itemId}：${estimateSummary(snapshot)}。`);
    } catch (cause) {
      if (cause instanceof CostingApiError && !cause.unknown) { try { clearIntent(request); setIntent(null); } catch { setError("手动核算失败但恢复记录无法清除，请刷新核对。"); } }
      else setIntent(request);
      setError(cause instanceof Error ? cause.message : "手动核算结果未知；保留原请求供恢复。");
    } finally { setBusy(false); busyRef.current = false; }
  };

  const replayOriginal = async () => {
    if (!intent || "invalid" in intent || busyRef.current || !actor || intent.actor !== actor || intent.accountKey !== accountKey) return;
    if (intent.action === "estimate") {
      const row = catalog.find((item) => rowKey(item) === intent.rowKey);
      if (row) await runEstimate(row, undefined, scenario, intent);
      else {
        try { setBusy(true); busyRef.current = true; const subject = subjectForIntent(intent); if (!subject) throw new Error("恢复请求缺少商品身份。"); const requestGeneration = generation.current; const snapshot = await calculate(intent.accountKey, intent.body as { subject: CostSubject; inputs: { scenario: "regular" | "promotion"; price_clcp?: number }; idempotency_key: string }, intent.key); if (generation.current !== requestGeneration) return; if (catalog.some((item) => rowKey(item) === intent.rowKey)) updateEstimate(snapshot, `${subject.item_id}::${subject.variation_id || ""}::${String(snapshot.scenario || "regular")}`); else setManualSnapshot(snapshot); clearIntent(intent); setIntent(null); setStatus("已用原请求恢复历史核算结果。"); }
        catch (cause) { if (cause instanceof CostingApiError && !cause.unknown) { try { clearIntent(intent); setIntent(null); } catch { /* Keep local intent fail-closed. */ } } setError(cause instanceof Error ? cause.message : "原核算结果仍未知。"); }
        finally { setBusy(false); busyRef.current = false; }
      }
    } else await saveRuleSet(intent);
  };
  const refreshPage = () => { if (!busy) { setDataReady(false); setRefreshEpoch((value) => value + 1); } };
  const selectedRows = useMemo(() => visibleCatalog.filter((row) => selected.has(rowKey(row))), [visibleCatalog, selected]);
  const estimateBatch = async () => {
    if (!selectedRows.length || busy || writesLocked) return;
    let complete = 0; const failed: string[] = []; let stoppedUnknown = false;
    for (let index = 0; index < selectedRows.length; index += 1) {
      const row = selectedRows[index]!; setProgress(`正在处理 ${index + 1}/${selectedRows.length}：${String(row.external_listing_id)}`);
      const succeeded = await runEstimate(row, undefined, "regular");
      if (succeeded) complete += 1;
      else {
        failed.push(String(row.external_listing_id));
        const pending = actor ? parseIntent(actor, accountKey) : null;
        if (pending) { stoppedUnknown = true; break; }
      }
    }
    setProgress(stoppedUnknown ? `已停止在结果待核对的项目；${failed.join("、")} 之后的项目未启动。` : failed.length ? `已完成 ${complete}/${selectedRows.length} 项；失败 ${failed.join("、")}，可单独重试。` : `已完成 ${complete}/${selectedRows.length} 个所选项目。`); setSelected(new Set());
  };

  return <main id="main" tabIndex={-1} className="channel-costing-page" aria-busy={busy}>
    <nav className="cc-crumb" aria-label="面包屑"><Link to="/">工作台</Link><span>/</span><Link to="/channel">渠道运营</Link><span>/</span><span aria-current="page">成本核算</span></nav>
    <header className="cc-heading"><div><h1>已发布商品成本核算</h1><p>由你明确发起核算。缺少采购成本或平台费用时保留已知金额并标记不完整，不按零计算。</p></div><label>渠道账号<select value={accountKey} onChange={(event) => { if (rulesDirty && !window.confirm("切换账号会放弃尚未保存的本地规则编辑。是否继续？")) return; generation.current += 1; setSelected(new Set()); setRulesDirty(false); setDataReady(false); setLoadedAccount(""); setRulesAccount(""); setAccountKey(event.target.value); }} disabled={busy}><option value="">选择账号…</option>{accounts.map((item) => <option key={item.account_key} value={item.account_key}>{item.label} · Mercado Libre</option>)}</select></label></header>
    <aside className="cc-scope-note"><strong>成本核算仅供经营参考</strong><span>销售佣金与物流费由服务端读取官方报价；包装实物成本按绑定 SKU 与件数展开。这里不会改变售价、库存或刊登。</span></aside>
    {error && <p className="cc-alert" role="alert">{error}</p>}
    {!dataReady && accountKey && <p className="cc-warning" role="status">正在读取当前账号目录与最近核算。读取失败或未完成前，写入操作保持关闭。</p>}
    <div className="cc-status" role="status" aria-live="polite"><span>{status}</span><button type="button" onClick={refreshPage} disabled={busy || !accountKey}>刷新已发布商品</button></div>
    {intent && <section className="cc-recovery" aria-label="未决原请求恢复"><div><strong>{"invalid" in intent ? "原请求恢复记录无法验证" : "有一个成本请求结果待核对"}</strong><p>{"invalid" in intent ? "已停止新的核算和规则写入；请刷新当前规则与历史核算，只读核对，不会猜测或重新创建请求。" : "页面刷新后恢复了原请求。继续操作会使用原来的完整内容与请求标识，不会创建新请求。"}</p></div>{!("invalid" in intent) && <button type="button" onClick={() => void replayOriginal()} disabled={busy || intent.actor !== actor || intent.accountKey !== accountKey}>恢复原请求</button>}</section>}
    <section className="cc-toolbar" aria-label="核算批量操作"><span>已选 {selected.size} 项</span><label>默认售价场景<select value={scenario} onChange={(event) => setScenario(event.target.value as "regular" | "promotion")} disabled={busy}><option value="regular">常规价</option><option value="promotion">活动价</option></select></label><button type="button" onClick={() => void estimateBatch()} disabled={busy || writesLocked || !selectedRows.length}>为所选商品重新核算</button><span className="cc-muted">批量按商品逐项执行，部分失败会保留已完成结果。</span>{progress && <span role="status">{progress}</span>}</section>
    <section className="cc-manual" aria-label="手动商品核算"><div><h2>按 Item ID 核算</h2><p>只在服务端能验证该商品属于所选账号时继续。</p></div><label>Item ID<input value={manualItemId} onChange={(event) => setManualItemId(event.target.value)} maxLength={128} placeholder="例如 MLC123456" disabled={busy || writesLocked} /></label><label>售价（CLP，可留空用渠道当前价）<input value={manualPrice} onChange={(event) => setManualPrice(event.target.value)} inputMode="numeric" type="number" min="1" max="100000000" step="1" disabled={busy || writesLocked} /></label><button type="button" disabled={busy || writesLocked} onClick={() => void calculateManual()}>计算此商品</button>{manualSnapshot && snapshotCard(manualSnapshot, String(manualSnapshot.scenario || scenario))}</section>
    {canAdmin && accountKey && <section className="cc-rules" aria-label="店铺自定义核算规则"><header><div><p className="cc-kicker">管理员 · 当前账号</p><h2>成本核算规则</h2><p>百分比按当前售价计算，固定金额按每个销售单位计；平台费用仍单独依据官方报价，不自动加税率。</p></div><span>revision {rulesAccount === accountKey ? revision : "读取中"}</span></header>{rulesAccount !== accountKey ? <p className="cc-muted">正在读取当前账号规则…</p> : <>{rules.length === 0 && <p className="cc-muted">尚无自定义规则。</p>}{rules.map((rule, index) => <div className="cc-rule" key={`${index}:${rule.label}`}><label>规则名称<input value={rule.label} maxLength={80} onChange={(event) => { setRules((current) => current.map((item, i) => i === index ? { ...item, label: event.target.value } : item)); setRulesDirty(true); }} disabled={busy || writesLocked} /></label><label>规则类型<select value={rule.kind} onChange={(event) => { setRules((current) => current.map((item, i) => i === index ? { ...item, kind: event.target.value as CostRule["kind"] } : item)); setRulesDirty(true); }} disabled={busy || writesLocked}><option value="percent">售价百分比</option><option value="fixed_clp">固定 CLP / 销售单位</option></select></label><label>规则值<input inputMode="decimal" value={rule.value} maxLength={40} onChange={(event) => { setRules((current) => current.map((item, i) => i === index ? { ...item, value: event.target.value } : item)); setRulesDirty(true); }} disabled={busy || writesLocked} /></label><button type="button" onClick={() => { setRules((current) => current.filter((_, i) => i !== index)); setRulesDirty(true); }} disabled={busy || writesLocked}>移除</button></div>)}<div className="cc-rule-actions"><button type="button" onClick={() => { if (rules.length < 50) { setRules((current) => [...current, { label: "", kind: "percent", value: "" }]); setRulesDirty(true); } }} disabled={busy || writesLocked || rules.length >= 50}>添加规则</button><button type="button" onClick={() => void saveRuleSet()} disabled={busy || writesLocked || !rulesDirty}>保存规则</button><small>仅 Admin 可保存；后端按 expected_revision 校验并审计。</small></div></>}</section>}
    <div className="cc-table-wrap" tabIndex={0} aria-label="已关联商品成本表，可横向滚动"><table className="cc-table"><thead><tr><th><input type="checkbox" aria-label="选择全部已载入商品" checked={!!visibleCatalog.length && selected.size === visibleCatalog.length} disabled={busy || writesLocked || !visibleCatalog.length} onChange={(event) => setSelected(event.target.checked ? new Set(visibleCatalog.map(rowKey)) : new Set())} /></th><th>已关联商品</th><th>售价 / 场景</th><th>最近成本核算</th><th>操作</th></tr></thead><tbody>{!accountKey ? <tr><td colSpan={5}>请选择账号。</td></tr> : visibleCatalog.length === 0 ? <tr><td colSpan={5}>当前账号暂无已关联商品，或目录尚未载入。</td></tr> : visibleCatalog.map((row) => { const key = rowKey(row); const subject = subjectFor(row); const listing = String(row.external_listing_id || ""); const variation = row.external_member_id == null ? "" : String(row.external_member_id); const savedRegular = visibleEstimates.get(`${listing}::${variation}::regular`); const savedPromotion = visibleEstimates.get(`${listing}::${variation}::promotion`); const price = positiveClp(row.current_price ?? row.price_clp ?? record(row.channel_inventory).current_price ?? record(row.channel_inventory).price_clp ?? record(row.channel_inventory).price); const bundleLines = row.packaging_kind === "fixed_bundle" ? fixedBundleParts(row.bundle_components) : []; const image = safeCostImage(row.thumbnail || record(row.channel_inventory).thumbnail, window.location.origin); return <tr key={key}><td><input type="checkbox" aria-label={`选择 ${String(row.title || row.label || listing)}`} checked={selected.has(key)} disabled={busy || writesLocked || !subject} onChange={(event) => setSelected((current) => { const next = new Set(current); if (event.target.checked) next.add(key); else next.delete(key); return next; })} /></td><td><div className="cc-product">{image ? <img src={image} alt="" loading="lazy" /> : <span className="cc-thumb">ML</span>}<div><strong>{String(row.title || record(row.channel_inventory).title || row.label || row.internal_sku || "已关联商品")}</strong><small>{listing}{variation ? ` · ${variation}` : ""}{row.internal_sku ? ` · ${String(row.internal_sku)}` : ""}</small>{typeof row.packaging_name === "string" && <small>销售包装：{row.packaging_name} · {String(row.units_per_sale ?? "未知")} 件/套</small>}{row.packaging_kind === "fixed_bundle" && <details><summary>固定组合成分（{bundleLines.length}）</summary><ul>{bundleLines.map((line) => <li key={line}>{line}</li>)}</ul></details>}</div></div></td><td><strong>{price ? clp(price) : "售价需核对"}</strong><small>场景：{savedRegular ? "常规价已核算" : "常规价未知"} · {savedPromotion ? "活动价已核算" : "活动价未知"}</small><input aria-label={`覆盖核算售价：${listing}`} type="number" min="1" max="100000000" step="1" placeholder="仅本次核算的售价" value={priceInputs[key] || ""} onChange={(event) => setPriceInputs((current) => ({ ...current, [key]: event.target.value }))} disabled={busy || writesLocked} /></td><td>{savedRegular && snapshotCard(savedRegular, "regular", rulesAccount === accountKey ? revision : undefined)}{savedPromotion && snapshotCard(savedPromotion, "promotion", rulesAccount === accountKey ? revision : undefined)}{!savedRegular && !savedPromotion && <span className="cc-muted">尚无核算记录</span>}</td><td><button type="button" disabled={busy || writesLocked || !subject} onClick={() => { const raw = priceInputs[key]; const override = raw ? positiveClp(raw) : undefined; if (raw && (!override || override > 100000000)) { setError("本次核算售价须为 1 至 100,000,000 CLP 正整数。"); return; } void runEstimate(row, override || undefined); }}>重新核算</button></td></tr>; })}</tbody></table></div>
  </main>;
}
