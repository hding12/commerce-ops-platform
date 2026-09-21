/* Explicit size expansion preview. Product writes are owned by the caller. */
export function parseSizes(text) {
  const values = String(text || "").split(/[,，;；\n]+/u).map(value => value.normalize("NFKC").trim()).filter(Boolean);
  if (!values.length) throw new Error("请填写至少一个真实尺码，例如 S, M。");
  if (values.some(value => value.length > 80)) throw new Error("单个尺码最多 80 个字符。");
  const keys = values.map(value => value.toLocaleLowerCase("es"));
  if (new Set(keys).size !== keys.length) throw new Error("尺码不能重复，请合并重复项。");
  return values;
}
function node(tag, text, cls) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (cls) item.className = cls;
  return item;
}
export function openSizeVariantEditor({sources, previousPlan, inventoryUrl, initialSizes = [], resumePending = false, submit, onComplete}) {
  if (document.querySelector("dialog.size-variant-editor")) return;
  const focus = document.activeElement;
  const dialog = node("dialog", null, "size-variant-editor");
  dialog.setAttribute("aria-labelledby", "size-variant-title");
  const title = node("h2", "批量生成尺码 SKU"); title.id = "size-variant-title";
  const intro = node("p", `已选择 ${sources.length} 个变体。为每个变体生成下列尺码，沿用对应款式、颜色与图片。`, "muted");
  const label = node("label", "尺码（以逗号或换行分隔）");
  const input = node("textarea"); input.rows = 2; input.placeholder = "例如：S, M"; input.maxLength = 1600; input.value = initialSizes.join(", "); input.disabled = resumePending; label.append(input);
  const preview = node("div", null, "size-variant-preview");
  const note = node("p", "原 SKU 和历史记录保留。新 SKU 初始库存为 0，请登记真实库存后填写发布数量；尺码表行仍需逐个匹配。", "muted");
  if (resumePending) note.append(node("span", " 有一次尚未完成的生成，请继续完成原请求，避免重复创建。"));
  if (previousPlan) note.append(node("span", " 本次将建立新发布草稿，原计划保留。"));
  if (inventoryUrl) {
    const link = node("a", " 打开库存与成本"); link.href = inventoryUrl; link.target = "_blank"; link.rel = "noopener"; note.append(link);
  }
  const error = node("p", "", "size-variant-error"); error.setAttribute("role", "alert");
  const actions = node("div", null, "size-variant-actions");
  const cancel = node("button", "取消", "button button-ghost"); cancel.type = "button";
  const confirm = node("button", "生成并选择 SKU", "button button-primary"); confirm.type = "button";
  actions.append(cancel, confirm); dialog.append(title, intro, label, preview, note, error, actions);
  let busy = false, pendingBody = null, completed = null, requestLocked = resumePending;
  function render() {
    error.textContent = ""; preview.replaceChildren();
    try {
      const sizes = parseSizes(input.value), count = sources.length * sizes.length;
      if (!sources.length || count > 200) throw new Error("一次最多生成 200 个 SKU，请减少变体或尺码。");
      preview.append(node("strong", `${sources.length} 个变体 × ${sizes.length} 个尺码 = ${count} 个发布 SKU`));
      const list = node("ul");
      for (const source of sources.slice(0, 8)) list.append(node("li", `${source.label} → ${sizes.join(" / ")}`));
      if (sources.length > 8) list.append(node("li", `另有 ${sources.length - 8} 个变体`));
      preview.append(list); confirm.disabled = false;
    } catch (err) { error.textContent = err.message; confirm.disabled = true; }
  }
  input.addEventListener("input", () => { pendingBody = null; render(); });
  cancel.addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", event => { if (busy) event.preventDefault(); });
  dialog.addEventListener("close", () => { dialog.remove(); focus?.focus(); });
  confirm.addEventListener("click", async () => {
    if (busy) return;
    busy = true; input.disabled = cancel.disabled = confirm.disabled = true; error.textContent = "";
    confirm.textContent = completed ? "正在载入新 SKU…" : "正在生成 SKU…";
    try {
      pendingBody ||= {source_variant_ids:sources.map(source => source.variant_id), sizes:parseSizes(input.value)};
      completed ||= await submit(pendingBody);
      await onComplete(completed);
      dialog.close();
    } catch (err) {
      requestLocked = !!err.keepRequest;
      error.textContent = (err && err.message) || "生成未完成，输入已保留。请检查后重试。";
    } finally {
      busy = false; cancel.disabled = false; input.disabled = !!completed || requestLocked;
      confirm.disabled = false; confirm.textContent = completed ? "重新载入已生成 SKU" : "生成并选择 SKU";
    }
  });
  document.body.append(dialog); dialog.showModal(); render(); input.focus();
}
