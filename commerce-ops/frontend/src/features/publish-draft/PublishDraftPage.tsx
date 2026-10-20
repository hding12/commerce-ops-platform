import { useEffect, useMemo, useState } from "react";
import type { MouseEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { usePublishDraft } from "./usePublishDraft";
import { PublishCategorySection } from "../publish-category/PublishCategorySection";
import { PublishAiSection } from "../publish-ai/PublishAiSection";
import { PublishAttributesSection } from "../publish-attributes/PublishAttributesSection";
import type { PublishDraftSnapshot } from "./draftSchema";
import { loadProductWorkspace, loadPublishAccounts, skuLabelText, skuOptionsOf, type ProductWorkspace, type PublishAccount, type SkuOption } from "./publishTarget";

const stepLabels = ["发布目标", "发布内容", "售价与库存", "检查并继续"];
type SearchTarget = { draftId: string; productKey: string; accountKey: string; createKey: string };

function readSearch(search: string): SearchTarget {
  const params = new URLSearchParams(search);
  return {
    draftId: params.get("draft_id")?.trim() ?? "",
    productKey: params.get("product_key")?.trim() ?? "",
    accountKey: params.get("channel_account_key")?.trim() ?? "",
    createKey: params.get("draft_key")?.trim() ?? "",
  };
}

function token(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function actorRole(): string {
  return document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim() || "未知";
}

function initialSnapshot(accountKey: string, productKey: string, workspace: ProductWorkspace, options: SkuOption[]): PublishDraftSnapshot {
  return {
    version: 1,
    accountKey,
    productKey,
    revisionId: workspace.revision_id ?? "",
    step: 1,
    title: workspace.product_name ?? "",
    description: "",
    selected: options.map((option) => ({
      internal_sku: option.internal_sku,
      sale_identity: option.internal_sku,
      ...(option.variant_id ? { variant_id: option.variant_id } : {}),
      ...(option.variant_key ? { variant_key: option.variant_key } : {}),
      price: "",
      qty: "",
      units: "1",
    })),
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === "object" && !Array.isArray(value));
}

export function PublishDraftPage() {
  const location = useLocation();
  const navigate = useNavigate();
  const target = useMemo(() => readSearch(location.search), [location.search]);
  const role = useMemo(() => actorRole(), []);
  const hook = usePublishDraft({
    draftId: target.draftId || undefined,
    expectedIdentity: {
      ...(target.accountKey ? { accountKey: target.accountKey } : {}),
      ...(target.productKey ? { productKey: target.productKey } : {}),
    },
  });
  const [accounts, setAccounts] = useState<PublishAccount[]>([]);
  const [accountsReady, setAccountsReady] = useState(false);
  const [accountLoadError, setAccountLoadError] = useState("");
  const [workspace, setWorkspace] = useState<ProductWorkspace | null>(null);
  const [targetError, setTargetError] = useState("");
  const [selectedAccount, setSelectedAccount] = useState(target.accountKey);
  const [displayedStep, setDisplayedStep] = useState<number | null>(null);
  const [legacyLeaving, setLegacyLeaving] = useState(false);
  const [batchValue, setBatchValue] = useState("");
  const [aiBusy, setAiBusy] = useState(false);
  const [reconcileFeedback, setReconcileFeedback] = useState("");

  useEffect(() => {
    if (target.draftId) return;
    if (!target.createKey) {
      const key = crypto.randomUUID();
      const params = new URLSearchParams(location.search);
      params.set("draft_key", key);
      navigate({ pathname: location.pathname, search: `?${params.toString()}` }, { replace: true });
    }
  }, [location.pathname, location.search, navigate, target.createKey, target.draftId]);

  useEffect(() => {
    let active = true;
    loadPublishAccounts().then((loadedAccounts) => {
      if (!active) return;
      setAccounts(loadedAccounts);
      setAccountsReady(true);
    }).catch(() => {
      if (active) setAccountLoadError("渠道账号资料读取失败，请刷新后重试；已保存草稿保持不变。");
    });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (target.draftId || !target.productKey) return;
    const controller = new AbortController();
    loadProductWorkspace(target.productKey)
      .then((loadedWorkspace) => {
        if (controller.signal.aborted) return;
        setWorkspace(loadedWorkspace);
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        setTargetError(error instanceof Error ? error.message : "目标商品资料无法读取，未创建草稿。");
      })
      ;
    return () => controller.abort();
  }, [target.draftId, target.productKey]);

  useEffect(() => {
    if (target.draftId || selectedAccount === target.accountKey) return;
    const params = new URLSearchParams(location.search);
    if (selectedAccount) params.set("channel_account_key", selectedAccount);
    else params.delete("channel_account_key");
    if (target.accountKey && target.createKey) params.set("draft_key", crypto.randomUUID());
    navigate({ pathname: location.pathname, search: `?${params.toString()}` }, { replace: true });
  }, [location.pathname, location.search, navigate, selectedAccount, target.accountKey, target.createKey, target.draftId]);

  const preparedSnapshot = useMemo(() => workspace && !target.draftId
    ? initialSnapshot(selectedAccount, target.productKey, workspace, skuOptionsOf(workspace))
    : null, [selectedAccount, target.draftId, target.productKey, workspace]);
  const snapshot = hook.snapshot ?? preparedSnapshot;
  const selected = Array.isArray(snapshot?.selected) ? snapshot.selected.filter(isRecord) : [];
  const draftId = hook.draft?.draft_id || target.draftId;
  const draftStatus = token(hook.draft?.status);
  const planId = token(hook.draft?.plan_id);
  const linked = draftStatus === "linked" || Boolean(planId);
  const ownerReadOnly = Boolean(hook.draft && hook.draft.editable === false);
  const nonSingle = Boolean(token(snapshot?.packagingId ?? snapshot?.packaging_id)
    || selected.some((member) => token(member.sale_identity) && token(member.internal_sku)
      && member.sale_identity !== member.internal_sku));
  const metaCanWrite = ["admin", "publisher", "editor"].includes(role.toLowerCase());
  const canEdit = hook.draft ? hook.canEdit && metaCanWrite : metaCanWrite;
  const readOnly = !canEdit || ownerReadOnly || linked || nonSingle;
  const currentStep = displayedStep ?? Math.max(1, Math.min(4, Number.isInteger(snapshot?.step) ? Number(snapshot?.step) : 1));
  const accountsEnabled = accounts.filter((account) => account.status === "enabled");
  const accountInfo = accounts.find((account) => account.channel_account_key === (snapshot?.accountKey || selectedAccount));
  const targetLoading = !target.draftId && Boolean(target.productKey) && !workspace && !targetError;
  const accountTargetError = !target.draftId && accountsReady && Boolean(target.accountKey)
    && !accountsEnabled.some((account) => account.channel_account_key === target.accountKey)
    ? "指定的渠道账号不存在或未启用。请返回旧版计划页核对。"
    : "";
  const error = targetError || accountTargetError || accountLoadError || hook.error || "";

  useEffect(() => {
    if (!hook.hasUnsavedChanges) return;
    const beforeUnload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    window.addEventListener("beforeunload", beforeUnload);
    return () => window.removeEventListener("beforeunload", beforeUnload);
  }, [hook.hasUnsavedChanges]);

  useEffect(() => {
    if (!draftId || target.draftId === draftId) return;
    const params = new URLSearchParams(location.search);
    params.delete("draft_key");
    params.set("draft_id", draftId);
    navigate({ pathname: location.pathname, search: `?${params.toString()}` }, { replace: true });
  }, [draftId, location.pathname, location.search, navigate, target.draftId]);

  const updateSnapshot = (patch: Partial<PublishDraftSnapshot>) => {
    if (!snapshot || !hook.draft) return;
    hook.setSnapshot({ ...snapshot, ...patch });
  };
  const persist = async (nextSnapshot?: PublishDraftSnapshot) => {
    if (hook.pendingOperation?.status === "ambiguous" || !snapshot) return null;
    try {
      if (draftId) return await hook.saveDraft(nextSnapshot);
      else {
        const initial = preparedSnapshot;
        if (!selectedAccount || !target.productKey || !workspace || !initial) throw new Error("请先完成商品和账号读取，再创建草稿。");
        return await hook.createDraft(initial, target.createKey);
      }
    } catch {
      return null;
    }
  };

  const moveStep = async (step: number) => {
    if (readOnly || hook.saving || !snapshot || !draftId) return;
    setDisplayedStep(currentStep);
    const saved = await persist({ ...snapshot, step });
    if (!saved) return;
    setDisplayedStep(step);
  };

  const reconcilePending = async () => {
    setReconcileFeedback("");
    const result = await hook.reconcilePendingSave();
    if (result === "applied") {
      if (snapshot && Number.isInteger(snapshot.step)) setDisplayedStep(Number(snapshot.step));
      setReconcileFeedback("已核对：服务器草稿快照包含这次保存内容。");
    } else if (result === "not-applied") {
      setReconcileFeedback("当前读取未看到这次保存，原请求仍待核对，可使用原请求恢复。");
    } else if (result === "unresolved") {
      setReconcileFeedback("仍无法确定这次保存的结果；请继续核对，或使用原请求恢复。");
    }
  };

  const retryPending = async () => {
    setReconcileFeedback("");
    const saved = await hook.retryPendingSave();
    if (saved && Number.isInteger(saved.snapshot.step)) setDisplayedStep(Number(saved.snapshot.step));
  };

  const createAndContinue = async () => {
    if (hook.saving || hook.pendingOperation || draftId) return;
    await persist();
  };

  const leaveToLegacy = async () => {
    if (legacyLeaving || hook.pendingOperation || (!draftId && !workspace)) return;
    setLegacyLeaving(true);
    let savedDraft = hook.draft;
    if (hook.hasUnsavedChanges || !draftId) {
      savedDraft = await persist() || null;
      if (!savedDraft) { setLegacyLeaving(false); return; }
    }
    const id = savedDraft?.draft_id || draftId;
    const linkedPlanId = savedDraft?.plan_id || planId;
    const url = new URL(id && linked && linkedPlanId
      ? `/channel/plans/${encodeURIComponent(linkedPlanId)}`
      : "/channel/plans/new", window.location.origin);
    if (id) url.searchParams.set("draft_id", id);
    else if (target.createKey) url.searchParams.set("draft_key", target.createKey);
    if (snapshot?.productKey) url.searchParams.set("product_key", token(snapshot.productKey));
    if (snapshot?.accountKey) url.searchParams.set("channel_account_key", token(snapshot.accountKey));
    window.location.assign(`${url.pathname}${url.search}`);
  };

  const updateMember = (key: string, field: "price" | "qty", value: string) => {
    if (!snapshot) return;
    updateSnapshot({ selected: selected.map((member) => (member.sale_identity || member.internal_sku) === key
      ? { ...member, [field]: value } : member) } as Partial<PublishDraftSnapshot>);
  };

  const setAllMembers = (checked: boolean) => {
    if (!workspace || !snapshot) return;
    const options = skuOptionsOf(workspace);
    const bySku = new Map(selected.map((member) => [token(member.internal_sku), member]));
    updateSnapshot({ selected: checked ? options.map((option) => bySku.get(option.internal_sku) ?? {
      internal_sku: option.internal_sku, sale_identity: option.internal_sku,
      ...(option.variant_id ? { variant_id: option.variant_id } : {}),
      ...(option.variant_key ? { variant_key: option.variant_key } : {}),
      price: "", qty: "", units: "1",
    }) : [] } as Partial<PublishDraftSnapshot>);
  };

  const applyBatch = () => {
    if (!snapshot) return;
    updateSnapshot({ selected: selected.map((member) => ({ ...member, ...(batchValue.trim() ? { qty: batchValue.trim() } : {}) })) } as Partial<PublishDraftSnapshot>);
  };

  const returnHome = (event: MouseEvent<HTMLAnchorElement>) => {
    if (!hook.hasUnsavedChanges) return;
    event.preventDefault();
    if (window.confirm("草稿有未保存更改，确定离开并丢弃本次更改吗？")) navigate("/");
  };

  return (
    <main className="shell main publish-draft-page" id="main" tabIndex={-1}>
      <div className="draft-toolbar">
        <Link to="/" onClick={returnHome}>返回预览首页</Link>
        <span className="badge badge-neutral">当前角色：{role} · 写入能力以服务端判定为准</span>
      </div>
      <header className="draft-page-head">
        <p className="plan-eyebrow">渠道 · Listing Plan</p>
        <h1>{linked ? "已关联计划草稿" : "发布计划草稿"}</h1>
        <p>此页用于恢复和整理已有草稿。保存只写入本地草稿资料，不会确认或发布到渠道。</p>
      </header>

      {hook.loading && <section className="card" role="status">正在读取草稿与身份…</section>}
      {targetLoading && <section className="card" role="status">正在读取账号与商品工作区…</section>}
      {error && <section className="draft-alert draft-alert-error" role="alert"><strong>{hook.draft ? "草稿操作未完成" : "无法继续编辑"}</strong><span>{error}</span><p>请核对草稿身份和服务端状态；结果不确定时使用上方只读核对或显式恢复操作。</p></section>}
      {hook.pendingOperation?.status === "ambiguous" && <section className="draft-alert draft-alert-warning" role="alert">
        <strong>草稿写入结果待核对</strong><span>{hook.pendingOperation.message}</span>
        <div className="draft-action-row">
          {hook.pendingOperation.kind === "save" && draftId && <button type="button" disabled={hook.saving} onClick={() => void reconcilePending()}>只读核对结果</button>}
          <button type="button" disabled={hook.saving} onClick={() => void retryPending()}>使用原请求恢复</button>
        </div>
      </section>}
      {reconcileFeedback && <p className="plan-muted" role="status" aria-live="polite">{reconcileFeedback}</p>}
      {hook.draft && snapshot && <section className="draft-identity card" aria-label="草稿身份">
        <span>{accountInfo?.channel || "渠道"} · {token(hook.draft.account_key || snapshot.accountKey)}</span>
        <span>商品 {token(hook.draft.product_key || snapshot.productKey)}</span>
        <code>{draftId || "草稿 ID 尚未返回"}</code>
        {ownerReadOnly && <strong>其他用户创建 · 只读</strong>}
        {linked && <strong>已关联计划 · 只读</strong>}
      </section>}
      {nonSingle && <section className="draft-alert draft-alert-warning" role="status"><strong>此草稿包含组合销售身份</strong><span>本页仅展示原快照摘要。请从旧版计划页继续编辑，避免把组合按单件 SKU 处理。</span></section>}
      {!target.draftId && !target.productKey && <section className="draft-alert draft-alert-warning" role="alert"><strong>新建草稿需要指定商品</strong><span>请从商品详情或旧版计划页选择商品后进入此页面。未指定商品时不会建立草稿。</span></section>}
      {(linked || ownerReadOnly) && <section className="draft-alert draft-alert-warning" role="status">
        <strong>{linked ? "草稿已关联到计划" : "此草稿由其他用户创建"}</strong>
        <span>{linked ? "此页面保持只读；返回旧版计划页查看关联记录。" : "你可以查看保存的快照，写入仍由服务端权限控制。"}</span>
        <div><button type="button" disabled={legacyLeaving || !draftId} onClick={() => void leaveToLegacy()}>{linked ? "打开旧版关联计划" : "在旧版计划页查看"}</button></div>
      </section>}

      {!targetError && (!hook.error || Boolean(hook.draft)) && !hook.loading && snapshot && (target.draftId ? Boolean(hook.draft) : Boolean(workspace)) && <>
        <nav className="draft-stepper" aria-label="草稿编辑步骤">
          {stepLabels.map((label, index) => {
            const step = index + 1;
            return <button type="button" key={step} className={currentStep === step ? "draft-step draft-step-active" : "draft-step"}
              aria-current={currentStep === step ? "step" : undefined} disabled={readOnly || aiBusy || hook.saving || !draftId}
              onClick={() => void moveStep(step)}><span>{step}</span>{label}</button>;
          })}
        </nav>

        {currentStep === 1 && <section className="card draft-panel" aria-labelledby="draft-target-title">
          <div className="draft-panel-heading"><div><p className="plan-eyebrow">第 1 步 / 4</p><h2 id="draft-target-title">发布目标与 SKU</h2></div><span className="draft-count">{selected.length} 项已选</span></div>
          {target.draftId ? <dl className="plan-meta-grid"><div><dt>渠道账号</dt><dd>{token(snapshot.accountKey)}</dd></div><div><dt>商品</dt><dd>{token(snapshot.productKey)}</dd></div><div><dt>来源 Revision</dt><dd>{token(snapshot.revisionId) || "未记录"}</dd></div></dl> : <>
            <dl className="plan-meta-grid"><div><dt>商品</dt><dd>{target.productKey}</dd></div><div><dt>来源 Revision</dt><dd>{workspace?.revision_id || "工作区未提供"}</dd></div></dl>
            <label className="draft-field"><span>渠道账号</span><select value={selectedAccount} disabled={readOnly || aiBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={(event) => { setTargetError(""); setSelectedAccount(event.target.value); }}>
              <option value="">选择已启用账号</option>{accountsEnabled.map((account) => <option key={account.channel_account_key} value={account.channel_account_key}>{account.display_name} · {account.channel}</option>)}
            </select></label>
          </>}
          <div className="draft-list-heading"><h3>商品 SKU</h3>{!target.draftId && workspace && <label className="draft-check"><input type="checkbox" disabled={!draftId || readOnly} checked={Boolean(selected.length === skuOptionsOf(workspace).length && selected.length)} onChange={(event) => setAllMembers(event.target.checked)} />全选可发布 SKU</label>}</div>
          {target.draftId && <p className="plan-muted">已保存的 SKU 在此只作摘要；本页不重新载入商品工作区修改 SKU，请沿用旧版计划页调整。</p>}
          {!selected.length && <p className="plan-muted">当前没有选中的 SKU。</p>}
          <ul className="draft-sku-list">{workspace ? skuOptionsOf(workspace).map((option) => {
            const key = option.internal_sku;
            const member = selected.find((item) => item.internal_sku === key);
            return <li key={key}><label className="draft-check"><input type="checkbox" checked={Boolean(member)} disabled={readOnly || !draftId} onChange={() => {
              const next = member ? selected.filter((item) => item.internal_sku !== key) : [...selected, {
                internal_sku: key, sale_identity: key, variant_id: option.variant_id, variant_key: option.variant_key, price: "", qty: "", units: "1",
              }];
              updateSnapshot({ selected: next } as Partial<PublishDraftSnapshot>);
            }} /><strong>{skuLabelText(option)}</strong></label><span>{key}{!draftId && " · 创建后可调整"}</span></li>;
          }) : selected.map((member, index) => <li key={token(member.sale_identity || member.internal_sku) || index}><strong>{token(member.sale_identity || member.internal_sku) || "销售项"}</strong><span>{token(member.internal_sku) || "组合成员"}{nonSingle && " · 组合内容只读"}</span></li>)}</ul>
        </section>}

        {currentStep === 2 && <section className="card draft-panel" aria-labelledby="draft-content-title">
          <div className="draft-panel-heading"><div><p className="plan-eyebrow">第 2 步 / 4</p><h2 id="draft-content-title">类目、属性与文案</h2></div></div>
          <p className="plan-muted">核对渠道属性与文案。修改保存在当前草稿，尚未提交渠道。</p>
          {accountInfo && <PublishCategorySection snapshot={snapshot} channel={accountInfo.channel} disabled={readOnly || aiBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot} />}
          {accountInfo && <PublishAiSection snapshot={snapshot} channel={accountInfo.channel} disabled={readOnly || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot} onBusyChange={setAiBusy} />}
          {accountInfo && <PublishAttributesSection snapshot={snapshot} channel={accountInfo.channel} disabled={readOnly || aiBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot} />}
          <label className="draft-field"><span>标题</span><input value={token(snapshot.title)} disabled={readOnly || aiBusy} maxLength={256} onChange={(event) => updateSnapshot({ title: event.target.value })} /></label>
          <label className="draft-field"><span>描述</span><textarea value={token(snapshot.description)} disabled={readOnly || aiBusy} rows={8} maxLength={20000} onChange={(event) => updateSnapshot({ description: event.target.value })} /></label>
        </section>}

        {currentStep === 3 && <section className="card draft-panel" aria-labelledby="draft-pricing-title">
          <div className="draft-panel-heading"><div><p className="plan-eyebrow">第 3 步 / 4</p><h2 id="draft-pricing-title">售价与数量</h2></div></div>
          <p className="plan-muted">按当前快照逐项修改售价与数量。保存仅更新草稿，不会变更渠道库存或售价。</p>
          {!readOnly && <div className="draft-batch-row"><label className="draft-field"><span>批量设置数量</span><input inputMode="numeric" value={batchValue} onChange={(event) => setBatchValue(event.target.value)} /></label><button type="button" onClick={applyBatch}>应用到已选项</button></div>}
          <div className="draft-table-scroll"><table className="draft-member-table"><thead><tr><th scope="col">SKU / 销售项</th><th scope="col">售价</th><th scope="col">数量</th></tr></thead><tbody>{selected.map((member, index) => {
            const key = token(member.sale_identity || member.internal_sku);
            return <tr key={key || index}><th scope="row"><strong>{key || "销售项"}</strong><small>{token(member.internal_sku)}</small></th><td><input type="number" min="1" step="1" aria-label={`${key} 售价`} inputMode="numeric" value={token(member.price)} disabled={readOnly || aiBusy} onChange={(event) => updateMember(key, "price", event.target.value)} /></td><td><input type="number" min="1" step="1" aria-label={`${key} 数量`} inputMode="numeric" value={token(member.qty)} disabled={readOnly || aiBusy} onChange={(event) => updateMember(key, "qty", event.target.value)} /></td></tr>;
          })}</tbody></table></div>
        </section>}

        {currentStep === 4 && <section className="card draft-panel" aria-labelledby="draft-review-title">
          <div className="draft-panel-heading"><div><p className="plan-eyebrow">第 4 步 / 4</p><h2 id="draft-review-title">草稿摘要与后续处理</h2></div></div>
          <dl className="plan-meta-grid"><div><dt>标题</dt><dd>{token(snapshot.title) || "尚未填写"}</dd></div><div><dt>已选 SKU / 销售项</dt><dd>{selected.length}</dd></div><div><dt>来源 Revision</dt><dd>{token(snapshot.revisionId) || "未记录"}</dd></div><div><dt>渠道账号</dt><dd>{token(snapshot.accountKey) || selectedAccount || "未选择"}</dd></div></dl>
          {!linked && !ownerReadOnly && <section className="draft-next-step"><h3>其他计划功能</h3><p>类目选择、AI 辅助、完整发布校验与确认仍在旧版计划页办理。本页面不会确认或发送渠道请求。</p><button type="button" disabled={legacyLeaving || (!draftId && !workspace) || Boolean(hook.pendingOperation)} onClick={() => void leaveToLegacy()}>{legacyLeaving ? "正在保存并打开旧版…" : "保存并在旧版计划页继续"}</button></section>}
        </section>}

        <div className="draft-footer-actions">
          <span role="status" aria-live="polite">{hook.saving ? "正在保存草稿…" : hook.hasUnsavedChanges ? "有未保存更改" : draftId ? "草稿已保存" : "尚未创建草稿"}</span>
          <div>{currentStep > 1 && <button type="button" disabled={readOnly || aiBusy || hook.saving} onClick={() => void moveStep(currentStep - 1)}>上一步</button>}
            {!draftId && currentStep === 1 && <button className="button-primary" type="button" disabled={!metaCanWrite || hook.saving || Boolean(hook.pendingOperation) || !accountsReady || !accountInfo || !workspace?.revision_id} onClick={() => void createAndContinue()}>{hook.saving ? "正在创建…" : "创建草稿并开始编辑"}</button>}
            {draftId && currentStep < 4 && <button className="button-primary" type="button" disabled={readOnly || aiBusy || hook.saving || Boolean(hook.pendingOperation)} onClick={() => void moveStep(currentStep + 1)}>{hook.saving ? "正在保存…" : "保存并继续"}</button>}
            {draftId && currentStep === 4 && <button className="button-primary" type="button" disabled={readOnly || aiBusy || hook.saving || Boolean(hook.pendingOperation)} onClick={() => void persist()}>{hook.saving ? "正在保存…" : "保存草稿"}</button>}
          </div>
        </div>
      </>}
    </main>
  );
}
