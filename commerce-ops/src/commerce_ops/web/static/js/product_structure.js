/* Formal product structure editing. Persistence is owned by the Application API. */
import {openStructureEditor, structureFetch} from "/static/js/structure_editor.js";

function mediaItems(items, base) {
  return (Array.isArray(items) ? items : []).map((item) => ({
    id: item.sha256, name: item.filename || item.original_filename || item.basename || "商品图片",
    url: `${base}/gallery/${encodeURIComponent(item.sha256)}`,
  }));
}
export async function initProductStructure() {
  const root = document.querySelector("[data-product-detail]");
  if (!root || document.querySelector('meta[name="app-can-write"]')?.content !== "1") return;
  const key = root.dataset.productKey;
  if (!key || /[\\/\s]/u.test(key)) return;
  const base = `/api/v1/products/${encodeURIComponent(key)}`;
  const status = root.querySelector("[data-structure-status]");
  let opening = false;
  const report = (message) => { if (status) {status.textContent = message; status.hidden = !message;} };
  try { await structureFetch(`${base}/structure/options`); }
  catch { report("新增功能暂时无法载入，请刷新后重试。现有商品资料仍可查看。"); return; }
  root.querySelectorAll("[data-structure-actions],[data-create-variant]").forEach((item) => {item.hidden = false;});
  async function open(kind, styleKey) {
    if (opening || document.querySelector("dialog.structure-editor")) return;
    opening = true; report("正在准备新增表单…");
    try {
      const [options, gallery] = await Promise.all([structureFetch(`${base}/structure/options`), structureFetch(`${base}/gallery`)]);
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
}
if(typeof document!=="undefined") initProductStructure();
