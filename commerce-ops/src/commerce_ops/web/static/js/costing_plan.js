import { COSTING_API, costingIdempotencyKey, costingRequest, renderCostingSnapshot } from "./costing.js";

const page = document.querySelector("#listing-plan[data-channel-page='plan']");
if (page) {
  const priceInputs = new WeakSet();
  let busy = false;
  const livePlanId = () => {
    const urlMatch = /^\/channel\/plans\/([^/]+)\/?$/.exec(window.location.pathname);
    const pathId = urlMatch ? decodeURIComponent(urlMatch[1]) : "";
    return pathId && pathId !== "new" ? pathId : String(page.dataset.planId || "");
  };
  function attach(input) {
    if (priceInputs.has(input)) return;
    priceInputs.add(input);
    const cell = input.closest("td"); const row = input.closest("tr");
    if (!cell || !row) return;
    const helper = document.createElement("div"); helper.className = "costing-plan-helper";
    const button = document.createElement("button"); button.type = "button"; button.className = "button button-ghost"; button.textContent = "核算此售价";
    const output = document.createElement("span"); output.className = "live-status"; output.setAttribute("role", "status"); output.setAttribute("aria-live", "polite");
    helper.append(button, document.createTextNode(" "), output); cell.append(helper);
    input.addEventListener("input", () => { output.textContent = "售价已变化，请重新核算"; output.className = "live-status costing-warning"; });
    button.addEventListener("click", async () => {
      if (busy) return;
      const planId = livePlanId();
      if (!planId) { output.textContent = "请先保存草稿，再使用成本核算。"; output.className = "live-status costing-warning"; return; }
      const accountKey = document.querySelector("#plan-account-select")?.value || page.dataset.preselectAccount || "";
      if (!accountKey) { output.textContent = "请先选择渠道账号。"; return; }
      const rawPrice = input.value;
      if (!/^\d+$/.test(rawPrice) || Number(rawPrice) < 1 || Number(rawPrice) > 100000000) { output.textContent = "请输入有效的 CLP 正整数售价。"; input.focus(); return; }
      const saleKey = row.dataset.sku || "";
      const isFixedBundle = row.cells[0]?.textContent?.includes("固定组合");
      const subject = { kind: "plan", plan_id: planId, ...(isFixedBundle ? { sale_key: saleKey } : { internal_sku: saleKey }) };
      busy = true; button.disabled = true; input.disabled = true; output.textContent = "正在核算，请等待…";
      try {
        const snapshot = await costingRequest(COSTING_API.calculations(accountKey), { method: "POST", body: { subject, inputs: { price_clp: Number(rawPrice), scenario: "regular" }, idempotency_key: costingIdempotencyKey() } });
        renderCostingSnapshot(output, snapshot);
      } catch (error) { output.textContent = `暂不能核算：${error.message || "来源数据未知"}`; output.className = "live-status costing-warning"; }
      finally { busy = false; button.disabled = false; input.disabled = false; }
    });
  }
  const scan = () => page.querySelectorAll("#plan-step3-members input[data-field='price']").forEach(attach);
  const observer = new MutationObserver(scan); observer.observe(page, { childList: true, subtree: true }); scan();
}
