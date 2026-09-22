/* Formal product structure editing. Persistence is owned by the Application API. */
import {createSubmissionKey, openStructureEditor, structureFetch} from "/static/js/structure_editor.js";

function mediaItems(items, base) {
  return (Array.isArray(items) ? items : []).map((item) => ({
    id: item.sha256, name: item.filename || item.original_filename || item.basename || "商品图片",
    url: `${base}/gallery/${encodeURIComponent(item.sha256)}`,
  }));
}

function archiveErrorMessage(payload) {
  const reason = payload?.error?.details?.reason || "";
  const messages = {
    change_reason: "请填写归档理由。",
    required: "请填写归档理由。",
    last_active_variant: "至少保留一个活动变体，无法移除最后一个。",
    inventory_not_zero: "该变体仍有库存，请先处理库存后再移除。",
    channel_allocation_active: "该变体仍有渠道占用，请先解除占用后再移除。",
    channel_listing_active: "该变体仍有活动渠道刊登，请先停止刊登后再移除。",
    channel_plan_active: "该变体仍有关联渠道计划，请先完成或取消计划后再移除。",
    channel_submission_active: "该变体仍有进行中的渠道提交，请等待完成后再移除。",
    channel_job_active: "该变体仍有进行中的渠道任务，请等待完成后再移除。",
    variant_missing: "找不到这个变体，商品资料可能已经更新。",
    variant_inactive: "这个变体已经归档，请刷新商品资料。",
    revision_conflict: "商品已被更新。已保留本次操作，请刷新后重新确认。",
    revision_chain_mismatch: "商品已被更新。已保留本次操作，请刷新后重新确认。",
    duplicate_mutation_id: "同一请求键已对应另一份归档内容，请保留原操作并刷新商品后重试。",
    duplicate_idempotency_key: "操作请求键已被使用，请刷新商品后重试。",
    idempotency_conflict: "操作请求键已被使用，请刷新商品后重试。",
    maintenance_read_only: "系统暂为只读，请联系管理员开启写入。",
    product_write_required: "当前操作未获授权，请确认登录权限或刷新页面后重试。",
  };
  return messages[reason] || "移除变体未完成，操作理由已保留，请检查后重试。";
}

async function archiveFetch(path, body, idempotency) {
  const headers = {
    "Content-Type": "application/json",
    "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]')?.content || "",
    "Idempotency-Key": idempotency,
  };
  let response;
  try {
    response = await fetch(path, {method: "POST", headers, body: JSON.stringify(body)});
  } catch {
    throw new Error("无法连接服务，操作理由已保留，请检查网络后重试。");
  }
  let payload;
  try { payload = await response.json(); } catch { payload = null; }
  if (!response.ok || payload?.error) throw new Error(archiveErrorMessage(payload));
  const result = payload?.data;
  if (!result || typeof result !== "object" || typeof result.revision_id !== "string"
      || typeof result.variant_id !== "string" || result.status !== "archived"
      || typeof result.replayed !== "boolean") {
    throw new Error("归档结果未知，操作理由已保留，请重试。");
  }
  return result;
}

function openArchiveDialog({variantId, variantLabel, expectedRevisionId, base, report}) {
  if (document.querySelector("dialog.structure-editor")) return;
  const dialog = document.createElement("dialog");
  dialog.className = "structure-editor";
  dialog.setAttribute("aria-labelledby", "archive-variant-title");
  const form = document.createElement("form");
  form.noValidate = true;
  const header = document.createElement("header");
  header.className = "structure-editor-head";
  const title = document.createElement("h2");
  title.id = "archive-variant-title";
  title.textContent = "移除变体";
  const close = document.createElement("button");
  close.type = "button"; close.className = "button button-ghost"; close.textContent = "关闭";
  header.append(title, close);
  const content = document.createElement("div");
  content.className = "structure-editor-body";
  const note = document.createElement("p");
  note.className = "structure-notice";
  note.textContent = `将归档“${variantLabel || variantId}”。归档会移出活动结构，但保留历史 SKU、库存、媒体和渠道记录。`;
  const label = document.createElement("label");
  label.className = "structure-field";
  const labelText = document.createElement("span"); labelText.textContent = "操作理由（必填）";
  const reason = document.createElement("textarea");
  reason.required = true; reason.maxLength = 2000; reason.rows = 3;
  reason.setAttribute("aria-label", "操作理由（必填）");
  label.append(labelText, reason);
  const error = document.createElement("p");
  error.className = "alert alert-error"; error.hidden = true; error.setAttribute("role", "alert");
  content.append(note, label, error);
  const footer = document.createElement("footer");
  footer.className = "structure-editor-foot";
  const cancel = document.createElement("button");
  cancel.type = "button"; cancel.className = "button button-secondary"; cancel.textContent = "取消";
  const submit = document.createElement("button");
  submit.type = "submit"; submit.className = "button button-primary"; submit.textContent = "确认移除";
  footer.append(cancel, submit);
  form.append(header, content, footer); dialog.append(form); document.body.append(dialog);
  let busy = false;
  const idempotency = createSubmissionKey();
  let body = null;
  function finish() { dialog.close(); dialog.remove(); report("已归档变体，正在更新商品资料…"); window.location.reload(); }
  function closeDialog() { if (!busy) { dialog.close(); dialog.remove(); } }
  close.addEventListener("click", closeDialog); cancel.addEventListener("click", closeDialog);
  dialog.addEventListener("cancel", (event) => { event.preventDefault(); closeDialog(); });
  form.addEventListener("submit", async (event) => {
    event.preventDefault(); if (busy) return;
    const value = reason.value.trim();
    if (!value) { error.textContent = "请填写归档理由。"; error.hidden = false; reason.focus(); return; }
    body ||= {expected_revision_id: expectedRevisionId, variant_id: variantId, change_reason: value};
    reason.readOnly = true;
    busy = true; error.hidden = true; submit.disabled = true; cancel.disabled = true; close.disabled = true; submit.textContent = "正在移除…";
    try { await archiveFetch(`${base}/structure/archive-variant`, body, idempotency); finish(); }
    catch (err) { error.textContent = err.message || "移除变体未完成，操作理由已保留，请重试。"; error.hidden = false; busy = false; submit.disabled = false; cancel.disabled = false; close.disabled = false; submit.textContent = "重试移除"; }
  });
  dialog.showModal(); reason.focus();
}

export async function initProductStructure() {
  const root = document.querySelector("[data-product-detail]");
  if (!root || document.querySelector('meta[name="app-can-write"]')?.content !== "1") return;
  const key = root.dataset.productKey;
  if (!key || /[\\/\s]/u.test(key)) return;
  const base = `/api/v1/products/${encodeURIComponent(key)}`;
  const status = root.querySelector("[data-structure-status]");
  let opening = false;
  let revisionId = "";
  const report = (message) => { if (status) {status.textContent = message; status.hidden = !message;} };
  try { const initialOptions = await structureFetch(`${base}/structure/options`); revisionId = initialOptions.revision_id || ""; }
  catch { report("新增功能暂时无法载入，请刷新后重试。现有商品资料仍可查看。"); return; }
  root.querySelectorAll("[data-structure-actions],[data-create-variant],[data-archive-variant]").forEach((item) => {item.hidden = false;});
  async function open(kind, styleKey) {
    if (opening || document.querySelector("dialog.structure-editor")) return;
    opening = true; report("正在准备新增表单…");
    try {
      const [options, gallery] = await Promise.all([structureFetch(`${base}/structure/options`), structureFetch(`${base}/gallery`)]);
      revisionId = options.revision_id || revisionId;
      const styles = (options.styles || []).map((style) => ({id: style.style_id, key:style.style_key, name:style.name, status:style.status, variantNames:(style.variants || []).map((v) => v.name || v.variant_key)}));
      const selectedStyle = styles.find((style) => style.key === styleKey) || styles.find((style) => style.status !== "archived");
      if (kind === "variant" && !selectedStyle) throw new Error("请先新增一个款式。");
      const media = mediaItems(gallery, base);
      const dimensions = (options.dimensions || []).filter((dim) => !["unused","not_used"].includes(dim.usage)).map((dim) => ({
        key:dim.key, label:dim.label || (dim.key === "color" ? "颜色（西语）" : "尺码"), required:dim.required || dim.usage === "required", options:dim.options || [],
        hint:dim.key === "size" ? "填写真实尺码；只有确为均码时才填写 Talla única。" : "用于区分实际变体，不会因为改名而改变旧 SKU。",
      }));
      report("");
      openStructureEditor({kind, styles, styleId:selectedStyle?.id,
        withInitialVariant:kind === "style", requireMedia:true, primaryRoleLabel:"参考图", mediaHint:"所选图片用于新变体详情图。创建后，请在主图页面补齐新变体的主图。", media, dimensions, fields:(options.fields || []).filter(field=>kind === "style" || field.scope !== "style"),
        note:"保存将新增一个 SKU，初始库存为 0。已有 SKU、库存和渠道记录保持不变；发布前需补齐覆盖新变体的主图版本。",
        onSuggest:(values)=>structureFetch(`${base}/name-suggestions`, {method:"POST",body:{kind,style_id:kind === "variant" ? values.style_id : undefined,media_sha256:values.media_ids.slice(0,4),expected_revision_id:options.revision_id}}),
        onUpload:async(files)=>{
          const results=[]; let failed=0;
          for(const file of files){ const form=new FormData();form.append("file",file,file.name);
            try { const result=await structureFetch(`${base}/gallery`, {method:"POST",body:form});results.push(result); }
            catch { failed++; }
          }
          const refreshed=mediaItems(await structureFetch(`${base}/gallery`),base);
          const known=new Set(media.map((item)=>item.id)); const added=refreshed.filter((item)=>!known.has(item.id));
          media.splice(0,media.length,...refreshed);

          if(!added.length) throw new Error("没有新增图片，请检查格式与尺寸，或选择图库已有图片。");
          return {items:added,warning:failed ? `${failed} 张图片未能上传，已上传的图片可继续使用。` : ""};
        },
        onSubmit:(values,idempotency)=>structureFetch(`${base}/structure`,{method:"POST",idempotency,body:{
          expected_revision_id:options.revision_id,kind,style_id:kind === "variant" ? values.style_id : undefined,
          name_es:values.name_es,variant_name_es:kind === "style" ? values.variant_name : undefined,
          dimensions:Object.fromEntries(Object.entries(values.dimensions).map(([key,value])=>[key,value.trim() || null])),fields:values.fields,media_sha256:values.media_ids,
        }}),
        onClose:(result)=>{if(result){report("创建成功，正在更新商品资料…");window.location.reload();}},
      });
    } catch(err){report(err.message || "无法准备新增表单，请稍后重试。");}
    finally{opening=false;}
  }
  root.querySelectorAll("[data-create-style]").forEach((button)=>button.addEventListener("click",()=>open("style")));
  root.querySelectorAll("[data-create-variant]").forEach((button)=>button.addEventListener("click",()=>open("variant",button.dataset.styleKey)));
  root.querySelectorAll("[data-archive-variant]").forEach((button)=>button.addEventListener("click",()=>{
    const row = button.closest(".variant-row");
    const variantKey = row?.dataset.variantKey || button.dataset.variantId;
    const name = row?.querySelector(".variant-name")?.textContent?.trim();
    const label = name ? `${name}（${variantKey}）` : variantKey;
    openArchiveDialog({variantId:button.dataset.variantId,variantLabel:label,expectedRevisionId:revisionId,base,report});
  }));
}
if(typeof document!=="undefined") initProductStructure();
