/* 商品详情页批量配置尺码：只编排既有只读媒体投影和 configure-sizes 写入口。 */
import {createSubmissionKey} from "/static/js/structure_editor.js";
import {canonicalSizeKey, groupSizeSources, hasDuplicateSizeSources, retirableSizeVariants, automaticSizeRetireVariantIds, explicitAutomaticSizeRetireVariantIds} from "/static/js/size_variant_editor.js?v=size-reconcile-20260924";

export const PRODUCT_SIZE_PENDING_PREFIX = "commerce:product-size-variants:";
const text = value => String(value ?? "").normalize("NFKC").trim();
const sizeKey = canonicalSizeKey;
const colorKey = value => text(value).toLocaleLowerCase("es");
const dataOf = payload => payload && typeof payload === "object" && payload.data !== undefined ? payload.data : payload;

function dims(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return {color:null, size:null};
  return {color:text(value.color) || null, size:text(value.size) || null};
}

/** media-workspace 的只读投影：只暴露活动款式/变体给本页。 */
export function normalizeSizeWorkspace(payload, productKey) {
  const data = dataOf(payload);
  if (!data || typeof data !== "object" || Array.isArray(data) || data.product_key !== productKey || !Array.isArray(data.styles)) return null;
  const options = [];
  for (const style of data.styles) {
    if (!style || typeof style !== "object" || (style.status && style.status !== "active") || !text(style.style_key)) continue;
    for (const raw of (Array.isArray(style.variants) ? style.variants : [])) {
      if (!raw || typeof raw !== "object" || (raw.status && raw.status !== "active") || !text(raw.variant_id)) continue;
      options.push({
        variant_id:text(raw.variant_id), variant_key:text(raw.variant_key), internal_sku:text(raw.internal_sku),
        style_id:text(style.style_id), style_key:text(style.style_key), style_name:text(style.name),
        label:text(raw.name) || text(raw.variant_key) || text(raw.variant_id), dimensions:dims(raw.dimensions),
        detail_media:(Array.isArray(raw.detail_media) ? raw.detail_media : []).filter(item => item && typeof item === "object" && text(item.sha256)).map(item => ({sha256:text(item.sha256), filename:text(item.filename) || null})),
      });
    }
  }
  const revision_id = text(data.revision_id);
  return revision_id ? {product_key:productKey, revision_id, options} : null;
}

/** 只接受同商品 READY 主图，不凭空构造 hero id。 */
export function normalizeSizeHeroes(payload, productKey) {
  const data = dataOf(payload);
  if (!Array.isArray(data)) return null;
  return data.filter(item => item && typeof item === "object" && item.product_key === productKey
    && item.status === "ready" && text(item.hero_version_id)).map(item => ({
      hero_version_id:text(item.hero_version_id), version_name:text(item.version_name) || text(item.hero_version_id), status:"ready",
      bindings:(Array.isArray(item.bindings) ? item.bindings : []).filter(binding => binding && typeof binding === "object" && text(binding.variant_id) && text(binding.sha256)).map(binding => ({variant_id:text(binding.variant_id), sha256:text(binding.sha256)})),
    }));
}

export function validateSizeResult(result) {
  const value = dataOf(result);
  if (!value || typeof value !== "object" || Array.isArray(value) || !Array.isArray(value.assignments)
    || !value.assignments.length || typeof value.revision_id !== "string" || !value.revision_id
    || typeof value.hero_version_id !== "string" || !value.hero_version_id
    || !Number.isInteger(value.created_count) || !Number.isInteger(value.reused_count) || !Number.isInteger(value.retired_count)
    || value.created_count < 0 || value.reused_count < 0 || value.retired_count < 0
    || typeof value.no_op !== "boolean" || typeof value.replayed !== "boolean"
    || value.created_count + value.reused_count !== value.assignments.length
    || new Set(value.assignments.map(item => item?.variant_id)).size !== value.assignments.length
    || value.assignments.some(item => !item || typeof item !== "object" || !text(item.variant_id) || !text(item.internal_sku))) {
    throw new Error("尺码配置结果不完整，输入已冻结，请重试原请求。");
  }
  return value;
}

function apiError(payload, fallback) {
  const reason = payload?.error?.details?.reason || "";
  const messages = {
    inventory_not_zero:"旧 SKU 仍有库存，请先在库存页面核对和处理，再配置尺码。",
    channel_allocation_active:"旧 SKU 仍有渠道分配或未知占用，请先完成对账再配置尺码。",
    channel_listing_active:"旧 SKU 仍关联在线商品或下架任务，请先处理渠道关联。",
    channel_plan_active:"旧 SKU 仍有关联的已确认发布计划，请先处理该计划。",
    channel_submission_active:"旧 SKU 仍有未完成的渠道提交，请先完成对账。",
    archived_identity:"目标尺码组合已有历史 SKU，请先核对历史记录，不能重复创建。",
    duplicate_identity:"这些款式、颜色和尺码已有 SKU，请关闭此对话框，直接选择已有行后再配置；不要新建重复 SKU。",
    ambiguous_identity:"目标尺码组合已有多个同义 SKU，请关闭此对话框，在 SKU 列表中点击“本次使用此 SKU”明确选择已有行。",
    hero_coverage_missing:"所选主图版本没有覆盖来源变体，请选择其它 READY 主图或先补齐主图。",
    detail_media_missing:"来源变体缺少详情图，请先补充详情图后再添加尺码。",
    hero_coverage_incomplete:"尺码 SKU 已保存，主图尚未准备完成。请重试继续同一次操作。",
    revision_chain_mismatch:"商品已更新，请刷新页面后重新选择来源变体。",
    revision_conflict:"商品已更新，请刷新页面后重新选择来源变体。",
  };
  const error = new Error(messages[reason] || fallback); error.code = payload?.error?.code || ""; error.reason = reason; return error;
}

async function productFetch(path, {method="GET", body, idempotency}={}) {
  const headers = {Accept:"application/json"};
  if (method !== "GET") {
    headers["X-CSRF-Token"] = document.querySelector('meta[name="csrf-token"]')?.content || "";
    headers["Content-Type"] = "application/json"; headers["Idempotency-Key"] = idempotency || createSubmissionKey();
  }
  let response;
  try { response = await fetch(path, {method, headers, body:body === undefined ? undefined : JSON.stringify(body)}); }
  catch { const error = new Error("无法连接服务，输入已冻结，请检查网络后重试。"); error.keepRequest = true; throw error; }
  let payload = null; try { payload = await response.json(); } catch { /* fail closed */ }
  if (!response.ok || payload?.error) {
    const error = apiError(payload, "尺码配置未完成，输入已保留，请重试。");
    error.keepRequest = !safeRejection(response.status, error.reason); throw error;
  }
  if (!payload || typeof payload !== "object" || payload.data === undefined) {
    const error = new Error("服务返回了空结果，输入已冻结，请重试原请求。"); error.keepRequest = true; throw error;
  }
  return payload.data;
}

function node(tag, value, cls) { const item = document.createElement(tag); if (value != null) item.textContent = value; if (cls) item.className = cls; return item; }


// Only known pre-mutation rejections may release a frozen request.
export function safeRejection(status, reason) {
  return status >= 400 && status < 500 && new Set([
    "inventory_not_zero", "channel_allocation_active", "channel_listing_active", "channel_plan_active",
    "channel_submission_active", "archived_identity", "duplicate_identity", "ambiguous_identity", "duplicate_variant_name",
    "hero_coverage_missing", "detail_media_missing", "revision_chain_mismatch", "revision_conflict",
    "variant_missing", "variant_inactive", "maintenance_read_only", "too_many", "invalid_value",
  ]).has(reason);
}
export function parseProductSizes(value) {
  const sizes = text(value).split(/[,，;；、\n]+/u).map(chunk => chunk.trim()).filter(Boolean)
    .flatMap(chunk => canonicalSizeKey(chunk) === "one_size" ? [chunk] : chunk.split(/\s+/u).filter(Boolean));
  if (!sizes.length) throw new Error("请填写尺码，例如 S M L XL 2XL。");
  if (sizes.some(size => size.length > 80) || sizes.length > 200) throw new Error("尺码过多或名称过长。");
  if (new Set(sizes.map(sizeKey)).size !== sizes.length) throw new Error("尺码不能重复，请合并重复项。");
  return sizes;
}
export function sizePreview(options, sources, sizes, retireIds = []) {
  if (!sources.length) throw new Error("请至少选择一组款式与颜色。");
  if (hasDuplicateSizeSources(sources)) throw new Error("同一款式与颜色已选择多个等价尺码 SKU，请二选一后再继续。");
  if (sources.length * sizes.length > 200) throw new Error("一次最多生成 200 个目标 SKU。");
  const candidates = retirableSizeVariants({sources, existingOptions:options, sizes});
  const eligible = new Set(candidates.map(x => x.variant_id));
  const optional = retireIds.filter(id => eligible.has(id));
  const auto = automaticSizeRetireVariantIds({sources, existingOptions:options, sizes});
  const retired = new Set([...auto, ...optional]).size;
  let reused = 0;
  for (const source of sources) for (const size of sizes) {
    if (options.some(x => x.style_key === source.style_key && colorKey(x.dimensions.color) === colorKey(source.dimensions.color)
      && sizeKey(x.dimensions.size) === sizeKey(size))) reused++;
  }
  const target = sources.length * sizes.length, created = target - reused;
  return {target, reused, created, retired, final:options.length + created - retired, candidates,
    retireIds:[...new Set([...optional, ...explicitAutomaticSizeRetireVariantIds({sources, automaticVariantIds:auto})])]};
}
function pendingValue(storageKey) {
  const raw = sessionStorage.getItem(storageKey); if (!raw) return null;
  const value = JSON.parse(raw);
  if (!value?.key || !value.body?.expected_revision_id || !value.body?.hero_version_id
    || !Array.isArray(value.body.sizes) || !Array.isArray(value.body.source_variant_ids)
    || !Array.isArray(value.sources) || !Array.isArray(value.options)) throw new Error("保存的重试记录无效，请保留当前页面并联系管理员核对，勿重复创建。");
  return value;
}
export async function initProductSizeEditor() {
  const root = document.querySelector("[data-product-detail]"), trigger = document.querySelector("[data-configure-product-sizes]");
  if (!root || !trigger || document.querySelector('meta[name="app-can-write"]')?.content !== "1") return;
  const key = root.dataset.productKey, base = `/api/v1/products/${encodeURIComponent(key)}`;
  const storageKey = PRODUCT_SIZE_PENDING_PREFIX + key;
  const status = document.querySelector("[data-product-size-status]");
  const report = value => {status.textContent = value; status.hidden = !value;};
  trigger.disabled = false;
  try { if (pendingValue(storageKey)) trigger.textContent = "继续未完成的尺码配置"; } catch (error) {report(error.message);}
  trigger.addEventListener("click", async () => {
    if (document.querySelector("dialog.structure-editor")) return;
    trigger.disabled = true; report("正在载入颜色与尺码…");
    try {
      let pending = pendingValue(storageKey);
      const [raw, rawHeroes] = await Promise.all([productFetch(base + "/media-workspace"), productFetch(base + "/hero-versions")]);
      const workspace = normalizeSizeWorkspace(raw, key), heroes = normalizeSizeHeroes(rawHeroes, key);
      if (!workspace || !heroes) throw new Error("商品资料返回不完整，请刷新后重试。");
      if (!heroes.length && !pending) throw new Error("尚无可用主图版本，请先在管理图片中完成主图，再添加尺码。");
      const options = pending?.options || workspace.options;
      // Pick a source with detail media and READY hero coverage within each group.
      const covered = new Set(heroes.flatMap(h => h.bindings.map(b => b.variant_id)));
      const ranked = [...options].sort((a,b) => Number(!!b.detail_media.length && covered.has(b.variant_id)) - Number(!!a.detail_media.length && covered.has(a.variant_id)));
      const groups = pending?.sources || groupSizeSources(ranked);
      if (!groups.length) throw new Error("没有可添加尺码的活动变体。");
      const dialog = node("dialog", null, "structure-editor"); dialog.setAttribute("aria-labelledby", "bulk-size-title");
      const form = node("form"), head = node("header", null, "structure-editor-head"), title = node("h2", "批量配置尺码"); title.id = "bulk-size-title";
      head.append(title); const content = node("div", null, "structure-editor-body"), fields = node("div", null, "structure-fields"), summary = node("div", null, "structure-fields");
      const scope = node("fieldset"), legend = node("legend", "应用到款式与颜色（默认全选）"); scope.append(legend);
      const checks = groups.map(source => {
        const label = node("label"), check = node("input"); check.type = "checkbox"; check.checked = true;
        const size = text(source.dimensions?.size);
        const sku = text(source.internal_sku || source.variant_id);
        label.append(check, ` ${source.style_name || source.style_key} · ${source.dimensions.color || "未设置颜色"}${size ? ` · ${size}` : ""}${sku ? ` · ${sku}` : ""}`); scope.append(label, node("br")); return {source,check};
      });
      const label = node("label", "尺码（逗号、空格或换行分隔）", "structure-field"), input = node("textarea"); input.rows=3; input.maxLength=1600;
      const defaultSizes = [], seenSizes = new Set();
      for (const option of options) {
        const value = text(option.dimensions?.size), key = canonicalSizeKey(value);
        if (value && key && !seenSizes.has(key)) { seenSizes.add(key); defaultSizes.push(value); }
      }
      input.value = (pending?.body.sizes || defaultSizes).join(", "); input.placeholder="S M L XL 2XL";label.append(input);
      const heroLabel = node("label", "沿用主图版本", "structure-field"), select = node("select");
      if (heroes.length > 1 && !pending) { const empty = node("option", "请选择主图版本");empty.value="";select.append(empty); }
      for (const hero of heroes) {const option=node("option",hero.version_name);option.value=hero.hero_version_id;select.append(option);}
      if (pending) {const option=node("option","原请求的主图版本");option.value=pending.body.hero_version_id;select.append(option);select.value=option.value;}
      heroLabel.append(select); const media=node("a","管理图片与主图版本");media.href=`/products/${encodeURIComponent(key)}/media`;media.target="_blank";media.rel="noopener";
      fields.append(scope,label,heroLabel,media);
      const preview=node("div");preview.setAttribute("aria-live","polite");
      const retireBox=node("fieldset");retireBox.append(node("legend","归档其他旧尺码（可选，默认保留）"));
      const retireRows=node("div");retireBox.append(retireRows);
      const notice=node("p","已有组合复用，库存、成本和渠道分配不变；新 SKU 库存为 0，沿用对应颜色图片。无尺码的来源记录会被替代并归档；有库存或渠道占用时会阻止归档。", "structure-notice");
      summary.append(preview,retireBox,notice);content.append(fields,summary);
      const error=node("p","","alert alert-error");error.setAttribute("role","alert");error.hidden=true;
      const foot=node("footer",null,"structure-editor-foot"), cancel=node("button","取消","button button-ghost"), save=node("button","确认配置","button button-primary");cancel.type=save.type="button";
      foot.append(cancel,save);form.append(head,content,error,foot);dialog.append(form);
      let busy=false, chosen=new Set(pending?.body.retire_variant_ids || []);
      const sources=()=>checks.filter(x=>x.check.checked).map(x=>x.source);
      function lock() { for(const el of form.querySelectorAll("input,textarea,select")) el.disabled=busy||!!pending;cancel.disabled=busy;save.disabled=busy; }
      function render() {
        error.hidden=true;preview.replaceChildren();retireRows.replaceChildren();
        try {
          const sizes=parseProductSizes(input.value), selected=sources();
          const p=sizePreview(options,selected,sizes,[...chosen]);
          preview.append(node("strong",`${selected.length} 组款式与颜色 × ${sizes.length} 个尺码 = ${p.target} 个目标 SKU`),node("p",`复用 ${p.reused} 个，新增 ${p.created} 个，归档 ${p.retired} 个；最终活动 SKU ${p.final} 个。`));
          for (const candidate of p.candidates) {const row=node("label"),box=node("input");box.type="checkbox";box.checked=chosen.has(candidate.variant_id);box.disabled=!!pending;box.addEventListener("change",()=>{box.checked?chosen.add(candidate.variant_id):chosen.delete(candidate.variant_id);render();});row.append(box,` ${candidate.style_name||candidate.style_key} · ${candidate.dimensions.color||"未设置颜色"} · ${candidate.dimensions.size}`);retireRows.append(row,node("br"));}
          retireBox.hidden=!p.candidates.length;
          if (!select.value) throw new Error("请选择沿用的主图版本。");
          if (!pending) {
            const hero=heroes.find(h=>h.hero_version_id===select.value),bindings=new Set(hero?.bindings.map(b=>b.variant_id));
            if (selected.some(x=>!bindings.has(x.variant_id)||!x.detail_media.length)) throw new Error("所选颜色缺少详情图或未被该主图版本覆盖，请先管理图片或选择其他主图版本。");
          }
          save.disabled=false;
        }catch(e){error.textContent=e.message;error.hidden=false;save.disabled=true;}
        if(pending){save.textContent="重试原请求";notice.textContent="有一次尚未确认完成的配置，输入已冻结。请重试原请求，系统不会重复创建 SKU。";}
      }
      for(const el of [input,select,...checks.map(x=>x.check)]) el.addEventListener(el===input?"input":"change",render);
      cancel.addEventListener("click",()=>dialog.close());form.addEventListener("submit",e=>e.preventDefault());
      dialog.addEventListener("cancel",e=>{if(busy)e.preventDefault();});dialog.addEventListener("close",()=>{dialog.remove();trigger.focus();});
      save.addEventListener("click",async()=>{
        if(busy)return;busy=true;lock();error.hidden=true;save.textContent="正在保存…";
        try {
          if (!pending) {
            const sizes=parseProductSizes(input.value), selected=sources(), p=sizePreview(options,selected,sizes,[...chosen]);
            const frozen={key:createSubmissionKey(),sources:selected,options,body:{expected_revision_id:workspace.revision_id,source_variant_ids:selected.map(x=>x.variant_id),sizes,hero_version_id:select.value,source_colors:{},retire_variant_ids:p.retireIds}};
            sessionStorage.setItem(storageKey,JSON.stringify(frozen));pending=frozen;
          }
          const result=validateSizeResult(await productFetch(base+"/structure/configure-sizes",{method:"POST",body:pending.body,idempotency:pending.key}));
          if(result.assignments.length !== pending.body.source_variant_ids.length * pending.body.sizes.length
            || result.assignments.some(a=>!pending.body.source_variant_ids.includes(a.source_variant_id)
              || !pending.body.sizes.some(s=>sizeKey(s)===sizeKey(a.size)))) throw new Error("返回的尺码组合不完整，请重试原请求核验。");
          const current=normalizeSizeWorkspace(await productFetch(base+"/media-workspace"),key);
          if(!current || result.assignments.some(a=>!current.options.some(v=>v.variant_id===a.variant_id && v.internal_sku===a.internal_sku))) throw new Error("保存结果尚未完整载入，请重试原请求核验。");
          sessionStorage.removeItem(storageKey);pending=null;report(`配置完成：新增 ${result.created_count} 个，复用 ${result.reused_count} 个。`);dialog.close();window.location.reload();
        }catch(e){
          if(e.keepRequest===false){sessionStorage.removeItem(storageKey);pending=null;}
          error.textContent=e.message||"保存未完成，请重试。";error.hidden=false;
        }finally{busy=false;lock();save.textContent=pending?"重试原请求":"确认配置";trigger.textContent=pending?"继续未完成的尺码配置":"批量配置尺码";}
      });
      document.body.append(dialog);dialog.showModal();lock();render();input.focus();report("");
    }catch(e){report(e.message||"无法打开尺码配置，请刷新后重试。");}finally{trigger.disabled=false;}
  });
}
if(typeof document!=="undefined") initProductSizeEditor();
