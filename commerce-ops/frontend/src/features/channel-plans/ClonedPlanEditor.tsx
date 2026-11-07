import { useCallback, useMemo, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { usePlanResult } from "./planResultQuery";
import { ApiError, apiRequest } from "../../shared/api/client";
import { planEnvelopeSchema } from "../publish-submit/submitSchema";
import { ClonedPlanActionsSection } from "../publish-submit/ClonedPlanActionsSection";
import type { PlanResult } from "./planResultSchema";

const plansPath = "/api/v1/channel/plans";
const tokenPattern = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$/;
const positiveIntegerPattern = /^[1-9]\d*$/;

type Plan = PlanResult["plan"];
type NumberInput = { price: string; quantity: string };
type CloneIntent = { key: string; body: { clone_of_plan_id: string }; sourcePlanId: string };
type SaveIntent = { key: string; body: Record<string, unknown>; planId: string };

function actorToken(actor: string): string {
  return encodeURIComponent(actor);
}

function storageKey(operation: "clone" | "save", actor: string, target: string): string {
  return `channel-plan-${operation}:${actorToken(actor)}:${encodeURIComponent(target)}`;
}

function parseStored<T>(key: string): T | null {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return null;
    return JSON.parse(raw) as T;
  } catch {
    return null;
  }
}

function saveStored(key: string, value: unknown): boolean {
  try {
    const raw = JSON.stringify(value);
    sessionStorage.setItem(key, raw);
    return sessionStorage.getItem(key) === raw;
  } catch {
    return false;
  }
}

function removeStored(key: string): void {
  try { sessionStorage.removeItem(key); } catch { /* keep the operation blocked if storage is unavailable */ }
}

function newIdempotencyKey(): string | null {
  try {
    const key = crypto.randomUUID();
    return tokenPattern.test(key) ? key : null;
  } catch {
    return null;
  }
}

function roleMayEdit(role: string): boolean {
  return ["EDITOR", "PUBLISHER", "ADMIN"].includes(role.toUpperCase());
}

function roleMayClone(role: string): boolean {
  return ["PUBLISHER", "ADMIN"].includes(role.toUpperCase());
}

function positiveNumber(value: unknown): string {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? String(value) : "";
}

function inputsOf(plan: Plan): NumberInput[] {
  return plan.members.map((member) => ({
    price: positiveNumber(member.price_clp),
    quantity: positiveNumber(member.publish_quantity),
  }));
}

function fieldToken(value: unknown, field: string): string {
  if (typeof value !== "string" || !tokenPattern.test(value)) throw new Error(`计划中的${field}无法识别，请停止保存并复核。`);
  return value;
}

function fieldText(value: unknown, field: string): string {
  if (typeof value !== "string") throw new Error(`计划中的${field}缺失，未发送不完整更新。`);
  return value;
}

function positiveInteger(value: string, field: string): number {
  if (!positiveIntegerPattern.test(value)) throw new Error(`${field}必须是正整数。`);
  const number = Number(value);
  if (!Number.isSafeInteger(number) || number > 2147483647) throw new Error(`${field}超出允许范围。`);
  return number;
}

function record(value: unknown, field: string): Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error(`计划中的${field}无法识别，未发送不完整更新。`);
  return value as Record<string, unknown>;
}

function cleanStringRecord(value: unknown, field: string): Record<string, string> {
  const source = record(value, field);
  const output: Record<string, string> = {};
  for (const [key, item] of Object.entries(source)) {
    if (typeof item !== "string") throw new Error(`计划中的${field}包含无法识别的值，未发送不完整更新。`);
    output[key] = item;
  }
  return output;
}

function cleanVariationAttributes(value: unknown): Record<string, Record<string, string>> {
  const source = record(value, "变体属性");
  return Object.fromEntries(Object.entries(source).map(([identity, attributes]) => [
    identity, cleanStringRecord(attributes, "变体属性组合"),
  ]));
}

function patchBodyOf(plan: Plan, inputs: NumberInput[]): Record<string, unknown> {
  if (inputs.length !== plan.members.length) throw new Error("计划成员已变化，请刷新后重新核对。 ");
  const members = plan.members.map((member, index) => {
    const row: Record<string, unknown> = {
      price_clp: positiveInteger(inputs[index]!.price, "售价"),
      publish_quantity: positiveInteger(inputs[index]!.quantity, "发布数量"),
      units_per_sale: positiveInteger(positiveNumber(member.units_per_sale), "每次销售单位数"),
    };
    const packagingKind = member.packaging_kind;
    if (packagingKind === "fixed_bundle") {
      if (!Array.isArray(member.components) || member.components.length === 0) throw new Error("固定组合成员缺少组成明细，未发送更新。");
      row.internal_sku = null;
      row.variant_key = null;
      row.packaging_kind = "fixed_bundle";
      row.sale_identity = fieldToken(member.sale_identity, "固定组合销售身份");
      row.packaging_name = fieldText(member.packaging_name, "固定组合名称");
      row.components = member.components.map((component) => {
        const item = record(component, "固定组合组成");
        return {
          internal_sku: fieldToken(item.internal_sku, "组成 SKU"),
          quantity: positiveInteger(positiveNumber(item.quantity), "组成数量"),
        };
      });
      if (typeof member.seller_sku === "string" && member.seller_sku !== member.sale_identity) row.seller_sku = fieldToken(member.seller_sku, "销售 SKU");
    } else {
      row.internal_sku = fieldToken(member.internal_sku, "内部 SKU");
      row.variant_key = fieldToken(member.variant_key, "规格键");
      if (typeof member.seller_sku === "string" && member.seller_sku !== member.internal_sku) row.seller_sku = fieldToken(member.seller_sku, "销售 SKU");
    }
    return row;
  });

  const content = record(plan.content, "发布内容");
  const outputContent: Record<string, unknown> = {
    category_id: fieldToken(content.category_id, "渠道类目"),
    title: fieldText(content.title, "标题"),
    description: fieldText(content.description, "描述"),
    attributes: cleanStringRecord(content.attributes, "商品属性"),
    variation_attributes: content.variation_attributes == null ? {} : cleanVariationAttributes(content.variation_attributes),
  };
  if (content.catalog_snapshot_hash !== undefined && content.catalog_snapshot_hash !== null) {
    outputContent.catalog_snapshot_hash = fieldText(content.catalog_snapshot_hash, "类目快照");
  }
  if (content.paris_classification !== undefined && content.paris_classification !== null) {
    const classification = record(content.paris_classification, "Paris 分类");
    outputContent.paris_classification = {
      family_id: fieldToken(classification.family_id, "Paris 家族"),
      category_id: fieldToken(classification.category_id, "Paris 类目"),
    };
  }
  if (content.paris_pricing !== undefined && content.paris_pricing !== null) {
    const pricing = record(content.paris_pricing, "Paris 定价");
    const outputPricing: Record<string, unknown> = {
      store_price_id: fieldToken(pricing.store_price_id, "Paris 店铺价目"),
      price_type_id: fieldToken(pricing.price_type_id, "Paris 价格类型"),
      additional_store_price_ids: Array.isArray(pricing.additional_store_price_ids)
        ? pricing.additional_store_price_ids.map((id) => fieldToken(id, "Paris 附加站点")) : [],
    };
    if (pricing.price_overrides !== undefined && pricing.price_overrides !== null) outputPricing.price_overrides = record(pricing.price_overrides, "Paris 站点价格");
    outputContent.paris_pricing = outputPricing;
  }
  if (content.paris_description_attribute_id !== undefined && content.paris_description_attribute_id !== null) {
    outputContent.paris_description_attribute_id = fieldToken(content.paris_description_attribute_id, "Paris 描述属性");
  }

  if (!Array.isArray(plan.hero_version_refs)) throw new Error("计划中的主图版本无法识别，未发送不完整更新。");
  if (plan.listing_mode !== "one_listing_with_variations" && plan.listing_mode !== "one_listing_per_sku") {
    throw new Error("计划中的刊登模式无法识别，未发送不完整更新。");
  }
  if (plan.packaging_id != null && (typeof plan.packaging_id !== "string"
      || typeof plan.packaging_version !== "number" || !Number.isInteger(plan.packaging_version) || plan.packaging_version < 1)) {
    throw new Error("销售包装身份或版本无法核对，未发送不完整更新。");
  }
  const packageFieldsPresent = Object.prototype.hasOwnProperty.call(plan, "packaging_id")
    || Object.prototype.hasOwnProperty.call(plan, "packaging_version");
  if (packageFieldsPresent && ((plan.packaging_id == null) !== (plan.packaging_version == null))) {
    throw new Error("销售包装身份与版本不成对，未发送不完整更新。");
  }
  const body: Record<string, unknown> = {
    channel_account_key: fieldToken(plan.channel_account_key, "店铺账号"),
    product_key: fieldToken(plan.product_key, "商品键"),
    source_revision_id: fieldToken(plan.source_revision_id, "来源修订"),
    listing_mode: plan.listing_mode,
    members,
    content: outputContent,
    hero_version_refs: plan.hero_version_refs.map((id) => fieldToken(id, "主图版本")),
  };
  if (packageFieldsPresent) {
    body.packaging_id = typeof plan.packaging_id === "string" ? fieldToken(plan.packaging_id, "销售包装") : null;
    body.packaging_version = typeof plan.packaging_version === "number" ? plan.packaging_version : null;
  }
  return body;
}

function cloneOriginStorageKey(actor: string, targetPlanId: string): string {
  return `channel-plan-clone-origin:${actorToken(actor)}:${encodeURIComponent(targetPlanId)}`;
}

function priceReviewStorageKey(actor: string, targetPlanId: string): string {
  return `channel-plan-clone-price-review:${actorToken(actor)}:${encodeURIComponent(targetPlanId)}`;
}

function priceReviewSignature(plan: Plan): string {
  return JSON.stringify(inputsOf(plan).map((item) => [item.price, item.quantity]));
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return `${error.message}（${error.code}${error.status ? ` · HTTP ${error.status}` : ""}）`;
  return "请求结果暂不确定；请使用原请求恢复，不要另建克隆或新保存请求。";
}

type ClonedPlanEditorProps = { plan: Plan; actor: string; role: string };

export function ClonedPlanEditor(props: ClonedPlanEditorProps) {
  const { plan, actor } = props;
  const contextKey = JSON.stringify([actor, plan.plan_id, plan.channel, plan.channel_account_key, plan.product_key, plan.source_revision_id]);
  return <ClonedPlanEditorState key={contextKey} {...props} />;
}

function ClonedPlanEditorState({ plan, actor, role }: ClonedPlanEditorProps) {
  const [searchParams] = useSearchParams();
  const sourceQuery = searchParams.get("clone_from") || "";
  const origin = useMemo(() => {
    if (!actor || actor === "anonymous" || !sourceQuery) return null;
    const stored = parseStored<{ sourcePlanId?: string; targetPlanId?: string; actor?: string }>(cloneOriginStorageKey(actor, plan.plan_id));
    return stored?.actor === actor && stored.targetPlanId === plan.plan_id && stored.sourcePlanId === sourceQuery ? stored : null;
  }, [actor, plan.plan_id, sourceQuery]);
  const sourceQueryResult = usePlanResult(origin?.sourcePlanId ?? "", actor);
  const sourcePlan = sourceQueryResult.data?.data.plan;
  const sourceVerified = Boolean(origin && !sourceQueryResult.isFetching && !sourceQueryResult.isError
    && sourcePlan?.plan_id === origin.sourcePlanId
    && sourcePlan?.status === "blocked_price_changed"
    && sourcePlan?.channel === plan.channel
    && sourcePlan?.channel_account_key === plan.channel_account_key
    && sourcePlan?.product_key === plan.product_key
    && sourcePlan?.source_revision_id === plan.source_revision_id);
  const inputsAtLoad = useMemo(() => inputsOf(plan), [plan]);
  const [inputs, setInputs] = useState(inputsAtLoad);
  const [reviewed, setReviewed] = useState(false);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [reviewedSignature, setReviewedSignature] = useState(() => {
    try { return { actor, signature: sessionStorage.getItem(priceReviewStorageKey(actor, plan.plan_id)) || "" }; } catch { return { actor, signature: "" }; }
  });
  const [serverPriceSignature, setServerPriceSignature] = useState(() => priceReviewSignature(plan));
  const saveStorage = storageKey("save", actor, plan.plan_id);
  const [pendingSave, setPendingSave] = useState<SaveIntent | null>(() => parseStored<SaveIntent>(saveStorage));
  const [actionsLock, setActionsLock] = useState<{ identity: string; locked: boolean }>({ identity: "", locked: true });
  const actionsIdentity = JSON.stringify([actor, plan.plan_id, plan.channel.toLowerCase(), plan.channel_account_key, plan.product_key, plan.source_revision_id]);
  const onActionsProcessingChange = useCallback((identity: string, isLocked: boolean) => {
    if (identity !== actionsIdentity) return;
    setActionsLock((current) => current.identity === identity && current.locked === isLocked ? current : { identity, locked: isLocked });
  }, [actionsIdentity]);
  const isEditable = actor !== "anonymous" && roleMayEdit(role) && Boolean(origin);
  const fixedBundle = plan.members.some((member) => member.packaging_kind === "fixed_bundle");
  const inputsValid = inputs.length === plan.members.length && inputs.every((item) =>
    positiveIntegerPattern.test(item.price) && Number(item.price) <= 2147483647
      && positiveIntegerPattern.test(item.quantity) && Number(item.quantity) <= 2147483647,
  );
  const childActionsLocked = actionsLock.identity === actionsIdentity && actionsLock.locked;
  const locked = busy || Boolean(pendingSave) || childActionsLocked;
  const currentInputSignature = JSON.stringify(inputs.map((item) => [item.price, item.quantity]));
  const inputsDirty = currentInputSignature !== serverPriceSignature;

  async function persist(body: Record<string, unknown>, intent: SaveIntent) {
    if (busy) return;
    if (!saveStored(saveStorage, intent)) {
      setNotice("浏览器无法保存原请求记录，未发送保存。请启用当前标签页存储后再试。");
      return;
    }
    setPendingSave(intent);
    setBusy(true);
    setNotice("正在保存克隆草稿…");
    try {
      const result = await apiRequest(`${plansPath}/${encodeURIComponent(plan.plan_id)}`, {
        method: "PATCH", body, idempotencyKey: intent.key, schema: planEnvelopeSchema,
      });
      if (result.data.plan.plan_id !== plan.plan_id || result.data.plan.status !== "draft") {
        throw new Error("保存响应与当前草稿不匹配；请求保留待核对。");
      }
      removeStored(saveStorage);
      setPendingSave(null);
      const savedPlan = result.data.plan as unknown as Plan;
      setInputs(inputsOf(savedPlan));
      const signature = priceReviewSignature(savedPlan);
      setServerPriceSignature(signature);
      let reviewMarkerSaved = false;
      try {
        sessionStorage.setItem(priceReviewStorageKey(actor, plan.plan_id), signature);
        setReviewedSignature({ actor, signature });
        reviewMarkerSaved = true;
      } catch {
        setReviewedSignature({ actor, signature: "" });
      }
      setReviewed(false);
      setNotice(reviewMarkerSaved
        ? "新草稿已保存。原价格阻断计划保持不变；接下来可单独准备图片并确认提交。"
        : "新草稿已保存，但浏览器未能记住售价核对凭据；请检查标签页存储后重新核对并保存，图片和确认操作仍保持禁用。");
    } catch (error) {
      setNotice(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    if (!isEditable || locked || !reviewed) return;
    try {
      const body = patchBodyOf(plan, inputs);
      const key = newIdempotencyKey();
      if (!key) { setNotice("无法生成本次保存键，未发送保存。请刷新后重试。"); return; }
      await persist(body, { key, body, planId: plan.plan_id });
    } catch (error) {
      setNotice(error instanceof Error ? error.message : "草稿资料无法安全保存。");
    }
  }

  async function recoverSave() {
    if (!pendingSave || pendingSave.planId !== plan.plan_id || !isEditable || busy) return;
    await persist(pendingSave.body, pendingSave);
  }

  return (
    <section className="card" aria-labelledby="clone-editor-title">
      <div className="plan-heading-row">
        <div><p className="plan-eyebrow">价格阻断计划的克隆草稿</p><h1 id="clone-editor-title">编辑克隆计划草稿</h1></div>
        <span className="plan-status">草稿</span>
      </div>
      <dl className="plan-meta-grid">
        <div><dt>店铺账号</dt><dd>{plan.channel_account_key}</dd></div>
        <div><dt>商品键</dt><dd>{plan.product_key}</dd></div>
        <div><dt>渠道</dt><dd>{plan.channel}</dd></div>
        <div><dt>计划 ID</dt><dd><code>{plan.plan_id}</code></dd></div>
        <div><dt>商品标题</dt><dd>{String(plan.content.title || "（未填写）")}</dd></div>
        <div><dt>成员数</dt><dd>{plan.members.length}</dd></div>
      </dl>
      {sourceVerified && origin && <p className="plan-muted">来源计划：<Link to={`/channel/plans/${encodeURIComponent(origin.sourcePlanId!)}`}>{origin.sourcePlanId}</Link> · 来源与当前账号、商品已核对。</p>}
      {origin && sourceQueryResult.isPending && <p className="plan-muted" role="status">正在读取克隆来源并核对身份。</p>}
      {origin && sourceQueryResult.isError && <p className="plan-muted" role="status">克隆来源暂不可读取；来源链接未验证。</p>}
      {origin && !sourceQueryResult.isPending && !sourceQueryResult.isError && !sourceVerified && <p className="plan-muted" role="status">来源计划与当前草稿身份不匹配；来源链接未验证。</p>}
      {!origin && <p className="plan-muted">来源计划尚未核实；不会根据 URL 参数推定来源关系。</p>}
      <p>克隆会保留服务器返回的计划资料。请逐项复核新售价和发布数量后再保存；系统不会把原数值视为已确认。</p>
      {fixedBundle && <p role="note">这是固定组合。组成、每次销售单位数与包装身份为只读，只有售价和发布数量可编辑。</p>}
      <p className="plan-muted">先逐项核对售价与发布数量并保存；图片准备和确认提交会在下方作为独立操作。</p>
      {actor === "anonymous" && <p role="alert">当前身份无法验证，草稿保持只读。</p>}
      {actor !== "anonymous" && !roleMayEdit(role) && <p role="alert">当前身份不能编辑此计划草稿。</p>}
      {actor !== "anonymous" && roleMayEdit(role) && !origin && <p role="alert">没有已完成克隆操作的来源记录；不会将此普通草稿误显示为克隆草稿。</p>}
      <div className="plan-table-scroll" role="region" aria-label="克隆草稿成员售价与数量" tabIndex={0}>
        <table className="plan-task-table">
          <thead><tr><th scope="col">成员</th><th scope="col">售价（CLP）</th><th scope="col">发布数量</th><th scope="col">每次销售单位</th></tr></thead>
          <tbody>{plan.members.map((member, index) => {
            const label = member.packaging_kind === "fixed_bundle"
              ? member.sale_identity || member.seller_sku || `组合 ${index + 1}`
              : member.internal_sku || member.variant_key || member.seller_sku || `成员 ${index + 1}`;
            return <tr key={`${label}-${index}`}>
              <th scope="row"><span className="plan-sale-identity">{label}</span>{member.packaging_kind === "fixed_bundle" && <small>固定组合 · {Array.isArray(member.components) ? member.components.map((part) => `${String((part as Record<string, unknown>).internal_sku)} × ${String((part as Record<string, unknown>).quantity)}`).join("、") : "组成待核对"}</small>}</th>
              <td><label><span className="visually-hidden">{label} 售价（CLP）</span><input aria-label={`${label} 售价（CLP）`} type="number" min="1" max="2147483647" step="1" value={inputs[index]?.price ?? ""} disabled={!isEditable || locked} onChange={(event) => { setInputs((current) => current.map((row, rowIndex) => rowIndex === index ? { ...row, price: event.target.value } : row)); setReviewed(false); }} /></label></td>
              <td><label><span className="visually-hidden">{label} 发布数量</span><input aria-label={`${label} 发布数量`} type="number" min="1" max="2147483647" step="1" value={inputs[index]?.quantity ?? ""} disabled={!isEditable || locked} onChange={(event) => { setInputs((current) => current.map((row, rowIndex) => rowIndex === index ? { ...row, quantity: event.target.value } : row)); setReviewed(false); }} /></label></td>
              <td>{positiveNumber(member.units_per_sale) || "无法识别"}</td>
            </tr>;
          })}</tbody>
        </table>
      </div>
      <label><input type="checkbox" checked={reviewed} disabled={!isEditable || locked || !inputsValid} onChange={(event) => setReviewed(event.target.checked)} /> 我已核对上述每位成员的新售价与发布数量。</label>
      {pendingSave && <div className="plan-stale-notice" role="alert"><strong>保存结果待核对。</strong>本次草稿更新已保留原请求正文与键；只可按原请求恢复，不要另建保存。</div>}
      {notice && <p role="status">{notice}</p>}
      <div className="plan-page-toolbar">
        {pendingSave
          ? <button type="button" disabled={!isEditable || busy} onClick={() => void recoverSave()}>{busy ? "正在按原请求核对…" : "用原请求恢复保存"}</button>
          : <button type="button" className="button-primary" disabled={!isEditable || locked || !reviewed || !inputsValid} onClick={() => void save()}>{busy ? "正在保存…" : "保存克隆草稿"}</button>}
        {sourceVerified && origin && <Link to={`/channel/plans/${encodeURIComponent(origin.sourcePlanId!)}`}>返回原计划结果</Link>}
      </div>
      {origin && <ClonedPlanActionsSection key={actionsIdentity} planId={plan.plan_id} channel={plan.channel}
        accountKey={plan.channel_account_key} productKey={plan.product_key} revisionId={plan.source_revision_id || ""}
        actor={actor} role={role}
        canStart={reviewedSignature.actor === actor && reviewedSignature.signature === serverPriceSignature && !inputsDirty && !locked}
        onProcessingChange={onActionsProcessingChange} />}
    </section>
  );
}

export function PriceBlockedCloneAction({ plan, actor, role }: { plan: Plan; actor: string; role: string }) {
  const navigate = useNavigate();
  const intentStorage = storageKey("clone", actor, plan.plan_id);
  const [pending, setPending] = useState<CloneIntent | null>(() => parseStored<CloneIntent>(intentStorage));
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const allowed = actor !== "anonymous" && roleMayClone(role) && plan.status === "blocked_price_changed";

  async function submit(intent: CloneIntent) {
    if (!allowed || busy || intent.sourcePlanId !== plan.plan_id || intent.body.clone_of_plan_id !== plan.plan_id || !tokenPattern.test(intent.key)) return;
    setBusy(true);
    setPending(intent);
    setNotice("正在克隆为新草稿…");
    try {
      const result = await apiRequest(plansPath, { method: "POST", body: intent.body, idempotencyKey: intent.key, schema: planEnvelopeSchema });
      const clone = result.data.plan;
      if (clone.plan_id === plan.plan_id || clone.status !== "draft") throw new Error("服务端没有返回新的草稿计划；原请求保留待核对。");
      const origin = { actor, sourcePlanId: plan.plan_id, targetPlanId: clone.plan_id };
      if (!saveStored(cloneOriginStorageKey(actor, clone.plan_id), origin)) throw new Error("新草稿已返回，但浏览器未能保存来源关联；原请求保留待核对。");
      removeStored(intentStorage);
      setPending(null);
      navigate(`/channel/plans/${encodeURIComponent(clone.plan_id)}?clone_from=${encodeURIComponent(plan.plan_id)}`);
    } catch (error) {
      setNotice(errorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  function clone() {
    if (!allowed || busy || pending) return;
    const key = newIdempotencyKey();
    if (!key) { setNotice("无法生成克隆请求键，未发送请求。请刷新后重试。"); return; }
    const intent: CloneIntent = { key, body: { clone_of_plan_id: plan.plan_id }, sourcePlanId: plan.plan_id };
    if (!saveStored(intentStorage, intent)) { setNotice("浏览器无法保存克隆请求记录，未发送克隆。请启用当前标签页存储后再试。"); return; }
    void submit(intent);
  }

  if (!allowed) return null;
  return (
    <section className="card" aria-label="价格阻断计划克隆">
      <p>价格阻断：该计划不会执行或被改写。克隆会创建独立草稿；新售价与发布数量须逐项复核。</p>
      {pending
        ? <div><p role="alert">克隆结果待核对；只能使用原计划身份、正文和请求键恢复。</p><button type="button" disabled={busy} onClick={() => void submit(pending)}>{busy ? "正在恢复…" : "用原请求恢复克隆"}</button></div>
        : <button type="button" className="button-primary" disabled={busy} onClick={clone}>{busy ? "正在克隆…" : "克隆为新草稿并编辑"}</button>}
      {notice && <p role="status">{notice}</p>}
    </section>
  );
}
