import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { MouseEvent } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { usePublishDraft } from "./usePublishDraft";
import { PublishTargetSection, type SelectionCache } from "../publish-target/PublishTargetSection";
import { PublishPricingSection, pricingFieldErrors } from "../publish-pricing/PublishPricingSection";
import { PublishCopySection } from "../publish-copy/PublishCopySection";
import { PublishCategorySection } from "../publish-category/PublishCategorySection";
import { PublishAiSection } from "../publish-ai/PublishAiSection";
import { PublishAttributesSection } from "../publish-attributes/PublishAttributesSection";
import { PublishSubmitSection } from "../publish-submit/PublishSubmitSection";
import { PublishSizeConfigurationSection } from "./PublishSizeConfigurationSection";
import type { PublishPlan } from "../publish-submit/submitSchema";
import type { PublishDraftSnapshot } from "./draftSchema";
import { loadProductWorkspace, loadPublishAccounts, skuLabelText, skuOptionsOf, type ProductWorkspace, type PublishAccount, type SkuOption } from "./publishTarget";

const stepLabels = ["发布目标", "发布内容", "售价与库存", "检查并继续"];
type SearchTarget = { draftId: string; productKey: string; accountKey: string; createKey: string };
type CostingPlanState = { draftId: string; planId: string; state: "idle" | "loading" | "ready" | "error"; plan: PublishPlan | null };
type CostingMemberRequest = { draftId: string; key: string; requestId: number };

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
  const [attributeFocusIds, setAttributeFocusIds] = useState<string[] | undefined>();
  const attributesPanelRef = useRef<HTMLDivElement>(null);
  const [aiBusy, setAiBusy] = useState(false);
  const [copyBusy, setCopyBusy] = useState(false);
  const [submitBusy, setSubmitBusy] = useState(false);
  const [reconcileFeedback, setReconcileFeedback] = useState("");
  const [pricingStepError, setPricingStepError] = useState("");
  const [targetValidation, setTargetValidation] = useState<{ key: string; status: "checking" | "current" | "stale" | "error" }>({ key: "", status: "checking" });
  const [attributeValidation, setAttributeValidation] = useState<{ key: string; status: "checking" | "ready" | "error" | "unknown" }>({ key: "", status: "checking" });
  const [costingPlanState, setCostingPlanState] = useState<CostingPlanState | null>(null);
  const [requestedCostingMember, setRequestedCostingMember] = useState<CostingMemberRequest | null>(null);
  const [costingGuideMemberKey, setCostingGuideMemberKey] = useState("");
  const costingRequestId = useRef(0);
  const selectionCache = useRef<SelectionCache>(new Map());
  const handleTargetValidation = useCallback((status: "checking" | "current" | "stale" | "error", key: string) => {
    setTargetValidation((current) => current.key === key && current.status === status ? current : { key, status });
  }, []);
  const handleAttributeValidation = useCallback((status: "checking" | "ready" | "error" | "unknown", key: string) => {
    setAttributeValidation((current) => current.key === key && current.status === status ? current : { key, status });
  }, []);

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
  const metaCanWrite = ["admin", "publisher", "editor"].includes(role.toLowerCase());
  const canEdit = hook.draft ? hook.canEdit && metaCanWrite : metaCanWrite;
  const readOnly = !canEdit || ownerReadOnly || linked;
  const currentStep = linked ? (displayedStep === 3 ? 3 : 4) : displayedStep ?? Math.max(1, Math.min(4, Number.isInteger(snapshot?.step) ? Number(snapshot?.step) : 1));
  const activeCostingPlanState = costingPlanState?.draftId === draftId && costingPlanState.planId === planId ? costingPlanState : null;
  const costingPlan = activeCostingPlanState?.state === "ready" ? activeCostingPlanState.plan : null;
  const costingState = !linked ? "unsaved" : activeCostingPlanState?.state === "error" ? "error"
    : costingPlan ? "ready" : "loading";
  const activeCostingRequest = requestedCostingMember?.draftId === draftId
    ? { key: requestedCostingMember.key, requestId: requestedCostingMember.requestId } : null;
  const accountsEnabled = accounts.filter((account) => account.status === "enabled");
  const accountInfo = accounts.find((account) => account.channel_account_key === (snapshot?.accountKey || selectedAccount));
  const targetValidationKey = snapshot && accountInfo
    ? JSON.stringify([accountInfo.channel, token(snapshot.accountKey), token(snapshot.productKey), token(snapshot.revisionId),
      token(snapshot.packagingId), snapshot.packagingVersion ?? null,
      selected.map((member) => [token(member.internal_sku), token(member.sale_identity)]).sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)))]) : "";
  const categoryId = token(isRecord(snapshot?.category) ? snapshot.category.category_id : "");
  const orderedEntries = (value: unknown) => isRecord(value)
    ? Object.entries(value).sort(([left], [right]) => left.localeCompare(right)) : [];
  const attributeValidationKey = snapshot && accountInfo
    ? JSON.stringify([accountInfo.channel.toLowerCase(), token(snapshot.accountKey), token(snapshot.productKey), token(snapshot.revisionId), categoryId,
      Array.isArray(snapshot.variationDims) ? [...snapshot.variationDims].sort() : [],
      selected.map((member) => [token(member.internal_sku), token(member.sale_identity), token(member.variant_key), token(member.variant_id)])
        .sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b))),
      orderedEntries(snapshot.categoryAttributes),
      orderedEntries(snapshot.variationAttributes).map(([member, values]) => [member, orderedEntries(values)]),
    ]) : "";
  const targetStatus = targetValidation.key === targetValidationKey ? targetValidation.status : "checking";
  const attributeStatus = attributeValidation.key === attributeValidationKey ? attributeValidation.status : "checking";
  const staleTarget = Boolean(draftId && snapshot && !linked && targetStatus !== "current");
  const staleAttributes = Boolean(draftId && snapshot && !linked && (categoryId ? attributeStatus !== "ready" : currentStep >= 2));
  const targetLoading = !target.draftId && Boolean(target.productKey) && !workspace && !targetError;
  const accountTargetError = !target.draftId && accountsReady && Boolean(target.accountKey)
    && !accountsEnabled.some((account) => account.channel_account_key === target.accountKey)
    ? "指定的渠道账号不存在或未启用。请返回商品渠道入口核对。"
    : "";
  const error = targetError || accountTargetError || accountLoadError || hook.error || "";

  useEffect(() => {
    if (currentStep !== 2 || displayedStep !== 2 || attributeFocusIds === undefined) return;
    const panel = attributesPanelRef.current;
    if (!panel) return;
    const candidates = [...panel.querySelectorAll<HTMLElement>("[data-publish-attribute]")];
    const matches = attributeFocusIds.length ? candidates.filter((node) => attributeFocusIds.includes(node.dataset.publishAttribute ?? "")) : [];
    (matches[0] ?? panel).focus();
  }, [attributeFocusIds, currentStep, displayedStep]);

  useEffect(() => {
    if (!hook.hasUnsavedChanges && !submitBusy) return;
    const beforeUnload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    window.addEventListener("beforeunload", beforeUnload);
    return () => window.removeEventListener("beforeunload", beforeUnload);
  }, [hook.hasUnsavedChanges, submitBusy]);

  useEffect(() => {
    if (!draftId || target.draftId === draftId) return;
    const params = new URLSearchParams(location.search);
    params.delete("draft_key");
    params.set("draft_id", draftId);
    navigate({ pathname: location.pathname, search: `?${params.toString()}` }, { replace: true });
  }, [draftId, location.pathname, location.search, navigate, target.draftId]);

  const persist = async (nextSnapshot?: PublishDraftSnapshot) => {
    if (submitBusy || hook.pendingOperation?.status === "ambiguous" || !snapshot) return null;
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

  const persistSubmitIntent = async (nextSnapshot: PublishDraftSnapshot): Promise<{ version: number }> => {
    const saved = await hook.saveDraft(nextSnapshot);
    if (!saved) throw new Error(hook.error || "草稿内容未能确认保存；已停止发布计划写入。请先核对草稿状态。");
    return { version: saved.version };
  };

  const handleSubmitLinked = (linkedPlanId: string) => {
    if (!draftId || !linkedPlanId) return;
    setDisplayedStep(4);
    setCostingGuideMemberKey("");
    void hook.loadDraft(draftId);
  };

  const handlePlanState = useCallback((observedPlanId: string, state: CostingPlanState["state"], plan: PublishPlan | null) => {
    setCostingPlanState({ draftId: draftId || "", planId: observedPlanId, state, plan });
  }, [draftId]);

  const requestCostingForMember = (memberKey: string) => {
    if (!memberKey) return;
    const requestId = ++costingRequestId.current;
    setRequestedCostingMember({ draftId: draftId || "", key: memberKey, requestId });
    if (linked) setCostingGuideMemberKey("");
    else setCostingGuideMemberKey(memberKey);
    setDisplayedStep(4);
  };

  const moveStep = async (step: number) => {
    if (linked) {
      if (step === 3 || step === 4) setDisplayedStep(step);
      return;
    }
    if (readOnly || staleTarget || (staleAttributes && !(currentStep === 1 && step === 2)) || hook.saving || submitBusy || !snapshot || !draftId) return;
    if (step === 4 && Object.keys(pricingFieldErrors(snapshot)).length > 0) {
      setPricingStepError("请先修正售价与库存中的正整数错误。");
      setDisplayedStep(3);
      return;
    }
    setPricingStepError("");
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

  const returnHome = (event: MouseEvent<HTMLAnchorElement>) => {
    if (submitBusy) { event.preventDefault(); return; }
    if (!hook.hasUnsavedChanges) return;
    event.preventDefault();
    if (window.confirm("草稿有未保存更改，确定离开并丢弃本次更改吗？")) navigate("/");
  };

  return (
    <main className="shell main publish-draft-page" id="main" tabIndex={-1}>
      <div className="draft-toolbar">
        <Link to="/" onClick={returnHome}>返回首页</Link>
        <span className="badge badge-neutral">当前角色：{role} · 写入能力以服务端判定为准</span>
      </div>
      <header className="draft-page-head">
        <p className="plan-eyebrow">渠道 · Listing Plan</p>
        <h1>{linked ? "已关联计划草稿" : "发布计划草稿"}</h1>
        <p>依次核对商品、内容与售价，最后准备渠道图片并明确确认发布。保存草稿不会触发渠道发布。</p>
      </header>

      {hook.loading && <section className="card" role="status">正在读取草稿与身份…</section>}
      {targetLoading && <section className="card" role="status">正在读取账号与商品工作区…</section>}
      {error && <section className="draft-alert draft-alert-error" role="alert"><strong>{hook.draft ? "草稿操作未完成" : "无法继续编辑"}</strong><span>{error}</span><p>请核对草稿身份和服务端状态；结果不确定时使用上方只读核对或显式恢复操作。</p></section>}
      {(staleTarget || staleAttributes) && <section className="draft-alert draft-alert-warning" role="alert">
        <strong>{targetStatus === "error" || attributeStatus === "error" ? "资料核验失败，已暂停继续" : targetStatus === "checking" || attributeStatus === "checking" ? "正在核验发布资料" : "商品或发布属性资料已变化"}</strong>
        <span>{targetStatus === "error" || attributeStatus === "error"
          ? "当前资料读取失败。请重试读取；不能确认全部目标和属性前不会保存并继续或提交。"
          : targetStatus === "checking" || attributeStatus === "checking"
            ? "正在核对商品 Revision、包装、活动 SKU 与当前渠道属性 schema；如草稿尚无类目，可进入属性步骤选择类目。"
            : "请回到目标和属性步骤处理差异；售价、数量和主图需重新确认，手工文案及有效属性会保留。"}</span>
        {targetStatus !== "current" && <button type="button" onClick={() => setDisplayedStep(1)}>前往目标复核</button>}
        {staleAttributes && <button type="button" onClick={() => setDisplayedStep(2)}>前往属性复核</button>}
      </section>}
      {hook.pendingOperation?.status === "ambiguous" && <section className="draft-alert draft-alert-warning" role="alert">
        <strong>草稿写入结果待核对</strong><span>{hook.pendingOperation.message}</span>
        <div className="draft-action-row">
          {hook.pendingOperation.kind === "save" && draftId && <button type="button" disabled={hook.saving || submitBusy} onClick={() => void reconcilePending()}>只读核对结果</button>}
          <button type="button" disabled={hook.saving || submitBusy} onClick={() => void retryPending()}>使用原请求恢复</button>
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
      {!target.draftId && !target.productKey && <section className="draft-alert draft-alert-warning" role="alert"><strong>新建草稿需要指定商品</strong><span>请从商品资料页选择商品后进入此页面。未指定商品时不会建立草稿。</span></section>}
      {(linked || ownerReadOnly) && <section className="draft-alert draft-alert-warning" role="status">
        <strong>{linked ? "草稿已关联到计划" : "此草稿由其他用户创建"}</strong>
        <span>{linked ? "草稿内容保持只读；可在下方准备图片、确认提交或查看发布进度。" : "你可以查看保存的快照，写入仍由服务端权限控制。"}</span>
      </section>}

      {!targetError && (!hook.error || Boolean(hook.draft)) && !hook.loading && snapshot && (target.draftId ? Boolean(hook.draft) : Boolean(workspace)) && <>
        <nav className="draft-stepper" aria-label="草稿编辑步骤">
          {stepLabels.map((label, index) => {
            const step = index + 1;
            const stepDisabled = linked ? (step < 3 || step > 4 || submitBusy)
              : readOnly || staleTarget || staleAttributes || aiBusy || copyBusy || submitBusy || hook.saving || !draftId;
            return <button type="button" key={step} className={currentStep === step ? "draft-step draft-step-active" : "draft-step"}
              aria-current={currentStep === step ? "step" : undefined} disabled={stepDisabled}
              onClick={() => void moveStep(step)}><span>{step}</span>{label}</button>;
          })}
        </nav>

        {currentStep === 1 && !draftId && <section className="card draft-panel" aria-labelledby="draft-target-title">
          <div className="draft-panel-heading"><div><p className="plan-eyebrow">第 1 步 / 4</p><h2 id="draft-target-title">发布目标与 SKU</h2></div><span className="draft-count">{selected.length} 项已选</span></div>
          {target.draftId ? <dl className="plan-meta-grid"><div><dt>渠道账号</dt><dd>{token(snapshot.accountKey)}</dd></div><div><dt>商品</dt><dd>{token(snapshot.productKey)}</dd></div><div><dt>来源 Revision</dt><dd>{token(snapshot.revisionId) || "未记录"}</dd></div></dl> : <>
            <dl className="plan-meta-grid"><div><dt>商品</dt><dd>{target.productKey}</dd></div><div><dt>来源 Revision</dt><dd>{workspace?.revision_id || "工作区未提供"}</dd></div></dl>
            <label className="draft-field"><span>渠道账号</span><select value={selectedAccount} disabled={readOnly || aiBusy || copyBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={(event) => { setTargetError(""); setSelectedAccount(event.target.value); }}>
              <option value="">选择已启用账号</option>{accountsEnabled.map((account) => <option key={account.channel_account_key} value={account.channel_account_key}>{account.display_name} · {account.channel}</option>)}
            </select></label>
          </>}
          <p className="plan-muted">创建草稿后可选择销售包装、SKU 与主图。默认选中当前活动规格。</p>
          <ul className="draft-sku-list">{workspace && skuOptionsOf(workspace).map((option) => <li key={option.internal_sku}><strong>{skuLabelText(option)}</strong><span>{option.internal_sku}</span></li>)}</ul>
        </section>}

        {draftId && accountInfo && <div hidden={currentStep !== 1}>
          <PublishTargetSection snapshot={snapshot} channel={accountInfo.channel} draftId={draftId} selectionCache={selectionCache.current}
            validationKey={targetValidationKey} onStalenessChange={handleTargetValidation}
            disabled={readOnly || aiBusy || copyBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot} />
          <PublishSizeConfigurationSection key={`${snapshot.accountKey}:${snapshot.productKey}`} snapshot={snapshot}
            disabled={readOnly || aiBusy || copyBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot} />
        </div>}

        {draftId && accountInfo && <div ref={attributesPanelRef} tabIndex={-1} aria-label="渠道商品属性" hidden={currentStep !== 2}>
          <PublishAttributesSection snapshot={snapshot} channel={accountInfo.channel}
            disabled={readOnly || copyBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot}
            validationKey={attributeValidationKey} onValidationChange={handleAttributeValidation} />
        </div>}

        {currentStep === 2 && <section className="card draft-panel" aria-labelledby="draft-content-title">
          <div className="draft-panel-heading"><div><p className="plan-eyebrow">第 2 步 / 4</p><h2 id="draft-content-title">类目、属性与文案</h2></div></div>
          <p className="plan-muted">核对渠道属性与文案。修改保存在当前草稿，尚未提交渠道。</p>
          {accountInfo && <PublishCategorySection snapshot={snapshot} channel={accountInfo.channel} disabled={readOnly || aiBusy || copyBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot} />}
          {accountInfo && <PublishAiSection snapshot={snapshot} channel={accountInfo.channel} disabled={readOnly || copyBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot} onBusyChange={setAiBusy} />}
          {accountInfo ? <PublishCopySection snapshot={snapshot} channel={accountInfo.channel} disabled={readOnly || aiBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot} onBusyChange={setCopyBusy} /> : <p role="status">正在读取文案所需的渠道信息…</p>}
        </section>}

        {currentStep === 3 && accountInfo && <>{pricingStepError && Object.keys(pricingFieldErrors(snapshot)).length > 0 && <p role="alert">{pricingStepError}</p>}<PublishPricingSection snapshot={snapshot} channel={accountInfo.channel}
          costingState={costingState} onCostingRequest={requestCostingForMember} serverPlan={linked ? costingPlan : null}
          disabled={readOnly || aiBusy || copyBusy || hook.saving || Boolean(hook.pendingOperation)} onChange={hook.setSnapshot} /> </>}

        {(currentStep === 4 || linked) && <section className="card draft-panel" aria-labelledby="draft-review-title" hidden={currentStep !== 4}>
          <div className="draft-panel-heading"><div><p className="plan-eyebrow">第 4 步 / 4</p><h2 id="draft-review-title">草稿摘要与后续处理</h2></div></div>
          {costingGuideMemberKey && !linked && <section className="draft-alert draft-alert-warning" role="status">
            <strong>核算需要已保存并关联的发布计划</strong>
            <span>已选中 {costingGuideMemberKey.replace(/^(sku|sale):/, "")}。请先明确保存计划并关联草稿；保存成功后，成本核算会按服务端计划中的对应成员打开。当前不会发送成本请求。</span>
          </section>}
          <dl className="plan-meta-grid"><div><dt>标题</dt><dd>{token(snapshot.title) || "尚未填写"}</dd></div><div><dt>已选 SKU / 销售项</dt><dd>{selected.length}</dd></div><div><dt>来源 Revision</dt><dd>{token(snapshot.revisionId) || "未记录"}</dd></div><div><dt>渠道账号</dt><dd>{token(snapshot.accountKey) || selectedAccount || "未选择"}</dd></div></dl>
          {draftId && accountInfo && snapshot && <PublishSubmitSection snapshot={snapshot} draftId={draftId}
            draftVersion={hook.draft?.version ?? snapshot.version ?? 0} role={role} channel={accountInfo.channel}
            {...(planId ? { planId } : {})} onChange={hook.setSnapshot} onPersist={persistSubmitIntent}
            onEditAttributes={(ids) => {
              if (submitBusy || hook.saving || hook.pendingOperation) return;
              setAttributeFocusIds(ids ?? []);
              setDisplayedStep(2);
            }} onLinked={handleSubmitLinked} onBusyChange={setSubmitBusy} onPlanState={handlePlanState}
            requestedCostingMember={activeCostingRequest}
            disabled={ownerReadOnly || (!linked && !canEdit) || staleTarget || staleAttributes || Boolean(hook.pendingOperation)} />}
          {linked && planId && <p className="draft-next-step"><Link to={`/channel/plans/${encodeURIComponent(planId)}`} onClick={(event) => { if (submitBusy) event.preventDefault(); }}>打开只读发布进度与结果</Link></p>}
        </section>}

        <div className="draft-footer-actions">
          <span role="status" aria-live="polite">{hook.saving ? "正在保存草稿…" : hook.hasUnsavedChanges ? "有未保存更改" : draftId ? "草稿已保存" : "尚未创建草稿"}</span>
          <div>{currentStep > 1 && <button type="button" disabled={readOnly || staleTarget || staleAttributes || aiBusy || copyBusy || submitBusy || hook.saving} onClick={() => void moveStep(currentStep - 1)}>上一步</button>}
            {!draftId && currentStep === 1 && <button className="button-primary" type="button" disabled={!metaCanWrite || hook.saving || Boolean(hook.pendingOperation) || !accountsReady || !accountInfo || !workspace?.revision_id} onClick={() => void createAndContinue()}>{hook.saving ? "正在创建…" : "创建草稿并开始编辑"}</button>}
            {draftId && currentStep < 4 && <button className="button-primary" type="button" disabled={readOnly || staleTarget || (staleAttributes && !(currentStep === 1)) || aiBusy || copyBusy || submitBusy || hook.saving || Boolean(hook.pendingOperation)} onClick={() => void moveStep(currentStep + 1)}>{hook.saving ? "正在保存…" : "保存并继续"}</button>}
            {draftId && currentStep === 4 && !linked && <button className="button-primary" type="button" disabled={readOnly || staleTarget || staleAttributes || aiBusy || copyBusy || submitBusy || hook.saving || Boolean(hook.pendingOperation)} onClick={() => void persist()}>{hook.saving ? "正在保存…" : "保存草稿"}</button>}
          </div>
        </div>
      </>}
    </main>
  );
}
