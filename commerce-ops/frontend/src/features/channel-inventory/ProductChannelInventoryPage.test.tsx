import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
const api = vi.hoisted(() => ({ workspace: vi.fn(), accounts: vi.fn(), catalog: vi.fn(), read: vi.fn(), preview: vi.fn(), confirm: vi.fn(), plans: vi.fn(), get: vi.fn(), reconcile: vi.fn() }));
vi.mock("../../shared/api/client", () => ({ apiRequest: api.workspace }));
vi.mock("./channelInventoryApi", async (importOriginal) => ({ ...(await importOriginal<typeof import("./channelInventoryApi")>()), fetchChannelAccounts: api.accounts, fetchChannelCatalog: api.catalog, fetchChannelPlans: api.plans, readChannelInventory: api.read, previewChannelInventory: api.preview, confirmChannelPlan: api.confirm, fetchChannelPlan: api.get, reconcileChannelPlan: api.reconcile, newChannelInventoryKey: () => crypto.randomUUID() }));
const heroImages=vi.hoisted(()=>new Map<string,string>());
vi.mock("./inventoryHeroes",()=>({useInventoryHeroes:()=>heroImages}));
import { ChannelInventoryError } from "./channelInventoryApi";
import { ProductChannelInventoryPage, forgetInventoryHints } from "./ProductChannelInventoryPage";
const accounts = ["a", "b", "c"].map((key, i) => ({ channel_account_key: key, display_name: `Store ${key}`, channel: i === 0 ? "mercado_libre" : "paris" }));
const variant = (sku = "SKU1", size = "M") => ({ variant_id: sku, variant_key: sku, name: size, dimensions: { color: "Blue", size }, internal_sku: sku, status: "active", detail_media: [] });
const style = (id = "s1", variants = [variant()]) => ({ style_id: id, style_key: id, name: "Classic", status: "active", variants });
const catalogRow = (account: string, item = `item-${account}`, sku = "SKU1", product = "p1") => ({ row_key: item, product_key: product, internal_sku: sku, external_listing_id: item, external_member_id: null, packaging_name: "单件", units_per_sale: 1 });
const live = (item: string, quantity = 4) => ({ item_id: item, variation_id: null, quantity, can_write: true, fingerprint: "f".repeat(64), stock_identity: `stock-${item}`, listing_status: "active", group_verified: true, affected_item_ids: [item], closed_item_ids: [] });
const plan = (status = "PREVIEW", quantity = 0) => ({ plan_id: "plan1", account_key: "a", version: 1, status, rows: [{ ...live("item-a"), status: status === "PREVIEW" ? "READY" : status, before_quantity: 4, target_quantity: quantity }] });
function renderPage() { return render(<MemoryRouter><ProductChannelInventoryPage productKey="p1" /></MemoryRouter>); }
const inputA = () => screen.findByRole("spinbutton", { name: "Blue M Store a item-a 库存" });
beforeEach(() => {
  forgetInventoryHints(); vi.resetAllMocks(); heroImages.clear(); sessionStorage.clear();
  document.head.innerHTML = '<meta name="app-actor" content="tester"><meta name="app-role" content="publisher">';
  api.accounts.mockResolvedValue(accounts);
  api.workspace.mockResolvedValue({ data: { product_key: "p1", revision_id: "r1", styles: [style()] } });
  api.catalog.mockImplementation(async (account: string) => ({ account: { channel_account_key: account }, rows: [catalogRow(account), catalogRow(account, "other", "OTHER", "p2")] }));
  api.read.mockImplementation(async (_a: string, targets: Array<{ item_id: string }>) => ({ rows: targets.map(t => live(t.item_id)) }));
  api.plans.mockResolvedValue([]); api.preview.mockResolvedValue(plan()); api.confirm.mockResolvedValue(plan("SUCCEEDED"));
});
afterEach(cleanup);
describe("product channel inventory", () => {
  it("never leaves a loading placeholder for a null listing alongside a real one", async () => {
    api.accounts.mockResolvedValue([accounts[0]]);
    api.catalog.mockResolvedValue({account: accounts[0], rows: [
      {...catalogRow("a"), external_listing_id:null, external_member_id:null}, catalogRow("a")
    ]});
    renderPage();
    expect(await inputA()).toHaveValue(4);
    expect(screen.queryByText(/正在读取|^null$/)).toBeNull();
  });
  it("shows recent quantities read-only until the channel returns on revisit", async () => {
    api.accounts.mockResolvedValue([accounts[0]]);
    const first = renderPage(); await inputA(); first.unmount();
    let finish!: () => void;
    api.read.mockImplementationOnce(() => new Promise(resolve => {
      finish = () => resolve({rows:[live("item-a",9)]});
    }));
    renderPage();
    expect(await screen.findByText("4 ·")).toBeInTheDocument();
    expect(screen.queryByRole("spinbutton")).toBeNull();
    finish();
    expect(await inputA()).toHaveValue(9);
  });
  it("discards previous quantities when the product revision changes", async () => {
    api.accounts.mockResolvedValue([accounts[0]]);
    const first = renderPage(); await inputA(); first.unmount();
    api.workspace.mockResolvedValue({data:{product_key:"p1",revision_id:"r2",styles:[style()]}});
    api.read.mockReturnValueOnce(new Promise(() => {}));
    renderPage();
    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(2));
    expect(screen.queryByText("4 ·")).toBeNull();
    expect(screen.queryByRole("spinbutton")).toBeNull();
  });
  it("aligns distinct external IDs on one SKU row, filtering other products before reads", async () => {
    renderPage(); const input = await inputA();
    const group = within(screen.getByRole("group",{name:"刊登 item-a"}));
    expect(group.queryByText("item-a")).toBeNull();
    fireEvent.click(screen.getByLabelText("显示刊登编号"));
    expect(group.getByText("item-a")).toBeVisible();
    fireEvent.click(screen.getByLabelText("显示刊登编号"));
    expect(group.queryByText("item-a")).toBeNull();
    expect(within(input.closest('.pci-row') as HTMLElement).getAllByRole('spinbutton')).toHaveLength(3);
    expect(screen.getByText('Blue')).toBeInTheDocument();
    expect(api.read).toHaveBeenCalledTimes(3);
    for (const [account, targets] of api.read.mock.calls) expect(targets).toEqual([{ item_id: `item-${account}`, variation_id: null }]);
  });
  it("Enter writes zero, blur does not write, and success waits for verified readback", async () => {
    renderPage(); const input = await inputA(); fireEvent.change(input, { target: { value: "0" } }); fireEvent.blur(input);
    expect(api.preview).not.toHaveBeenCalled();
    api.read.mockImplementation(async (_a, targets) => ({ rows: targets.map((t: {item_id: string}) => live(t.item_id, 0)) }));
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(await screen.findByText('✓ 已更新')).toBeInTheDocument();
    expect(api.confirm).toHaveBeenCalledTimes(1); expect(input).toHaveValue(0);
    expect(sessionStorage.length).toBe(0);
  });
  it("preserves typed drafts during refresh", async () => {
    renderPage(); const input = await inputA(); fireEvent.change(input, { target: { value: "7" } });
    fireEvent.click(screen.getByRole('button', {name: '↻ 刷新库存'}));
    await waitFor(() => expect(api.catalog).toHaveBeenCalledTimes(6));
    expect(input).toHaveValue(7); expect(api.confirm).not.toHaveBeenCalled();
  });
  it("keeps same-color styles distinct and shows entirely unpublished SKUs", async () => {
    api.workspace.mockResolvedValue({ data: { product_key: 'p1', revision_id: 'r1', styles: [style(), style('s2', [variant('SKU2', 'L')])] } });
    renderPage(); await inputA(); expect(screen.getAllByText('Classic')).toHaveLength(2); expect(screen.getAllByText('Blue')).toHaveLength(2);
    expect(screen.getAllByText('未发布')).toHaveLength(3);
  });
  it("shows multiple independent listings without overwriting same-SKU quantities", async () => {
    api.catalog.mockImplementation(async (a: string) => ({ account: {channel_account_key:a}, rows: [catalogRow(a), ...(a==='a'?[catalogRow(a,'extra')]:[])] }));
    renderPage(); await inputA(); expect(screen.getAllByRole('spinbutton')).toHaveLength(4);
  });
  it("folds verified shared UP and shows its affected links", async () => {
    api.catalog.mockImplementation(async (a: string) => ({ account:{channel_account_key:a}, rows:[catalogRow(a), ...(a==='a'?[catalogRow(a,'extra')]:[])] }));
    api.read.mockImplementation(async (a, targets) => ({rows:targets.map((t:{item_id:string})=> a==='a'?{...live(t.item_id),stock_identity:'same-up',affected_item_ids:['item-a','extra']}:live(t.item_id))}));
    renderPage(); await inputA(); expect(screen.getAllByRole('spinbutton')).toHaveLength(3); expect(screen.getByText('2 条刊登同步改库存')).toBeInTheDocument();
  });
  it("isolates failed catalogs, distinguishing failure from unpublished", async () => {
    api.catalog.mockImplementation(async(a:string)=>{if(a==='b')throw new Error('offline');return {account:{channel_account_key:a},rows:[catalogRow(a)]};});
    renderPage(); await inputA(); expect(screen.getByText('读取失败')).toBeInTheDocument(); expect(screen.getAllByRole('spinbutton')).toHaveLength(2);
    expect(screen.queryByText('未发布')).not.toBeInTheDocument();
  });
  it("blocks editors and unverified remote groups", async () => {
    document.querySelector('meta[name="app-role"]')!.setAttribute('content','editor');
    renderPage(); expect(await inputA()).toBeDisabled(); expect(api.confirm).not.toHaveBeenCalled();
  });
  it("retains UNKNOWN original intent across remount and never confirms twice", async () => {
    api.confirm.mockRejectedValue(new Error('network')); api.get.mockResolvedValue(plan('UNKNOWN'));
    const view=renderPage(); const input=await inputA();fireEvent.change(input,{target:{value:'0'}});fireEvent.keyDown(input,{key:'Enter'});
    await screen.findByText('同步中…'); expect(screen.queryByText('核对结果')).toBeNull(); expect(api.confirm).toHaveBeenCalledTimes(1);
    view.unmount();renderPage(); expect(await inputA()).toBeDisabled();
    expect(api.confirm).toHaveBeenCalledTimes(1); expect(sessionStorage.getItem('stock-save:["tester","p1","a","stock-item-a"]')).toContain('plan1');
  });
  it("keeps another identity editable and consumes the verified observation without rereading",async()=>{
    api.accounts.mockResolvedValue([accounts[0]]);
    api.catalog.mockResolvedValue({account:{channel_account_key:"a"},rows:[catalogRow("a"),catalogRow("a","other")]});
    api.confirm.mockResolvedValue(plan("RUNNING"));
    api.get.mockResolvedValue({...plan("SUCCEEDED"),rows:[{...plan("SUCCEEDED").rows[0],observed:live("item-a",0)}]});
    renderPage();
    const input=await inputA();
    fireEvent.change(input,{target:{value:"0"}});fireEvent.keyDown(input,{key:"Enter"});
    await screen.findByText("同步中…");
    expect(input).toBeDisabled();
    expect(screen.getByRole("spinbutton",{name:/Store a other/})).toBeEnabled();
    await screen.findByText("✓ 已更新",{}, {timeout:2500});
    expect(input).toHaveValue(0);
    expect(api.read).toHaveBeenCalledTimes(1);
    expect(api.confirm).toHaveBeenCalledTimes(1);
    expect(sessionStorage.length).toBe(0);
  });
  it("clears a definitively rejected save and restores the old value",async()=>{
    api.confirm.mockResolvedValue(plan("FAILED"));
    renderPage(); const input=await inputA();
    fireEvent.change(input,{target:{value:"0"}}); fireEvent.keyDown(input,{key:"Enter"});
    await screen.findByText(/保存失败/);
    expect(input).toBeEnabled(); expect(input).toHaveValue(4);
    expect(sessionStorage.length).toBe(0);
  });
  it("rechecks an ambiguous reply in the cell without another confirmation", async()=>{
    api.confirm.mockRejectedValue(new Error("disconnect"));
    api.get.mockRejectedValueOnce(new Error("offline")).mockResolvedValue(plan("UNKNOWN"));
    api.reconcile.mockResolvedValue(plan("SUCCEEDED"));
    renderPage();const input=await inputA();
    fireEvent.change(input,{target:{value:"0"}});fireEvent.keyDown(input,{key:"Enter"});
    await screen.findByText("暂未确认");
    expect(input).toBeDisabled();
    api.read.mockResolvedValue({rows:[live("item-a",0)]});
    fireEvent.click(screen.getByText("重新核对"));
    await screen.findByText("✓ 已更新");
    expect(api.confirm).toHaveBeenCalledTimes(1);
    expect(api.reconcile).toHaveBeenCalledTimes(1);
    expect(input).toHaveValue(0);
    expect(input).toBeEnabled();
  });
  it("rejects changed affected scope before confirmation", async () => {
    api.preview.mockResolvedValue({...plan(),rows:[{...plan().rows[0],affected_item_ids:['item-a','unexpected']}]});
    renderPage();const input=await inputA();fireEvent.change(input,{target:{value:'0'}});fireEvent.keyDown(input,{key:'Enter'});
    await screen.findByText('渠道关联范围已变化，未提交修改，请刷新核对。');expect(api.confirm).not.toHaveBeenCalled();
  });
  it("ignores late previews after unmount while retaining their original key", async () => {
    let finish:(v:unknown)=>void=()=>{};api.preview.mockImplementation(()=>new Promise(resolve=>finish=resolve));
    const view=renderPage();const input=await inputA();fireEvent.change(input,{target:{value:'0'}});fireEvent.keyDown(input,{key:'Enter'});
    await waitFor(()=>expect(api.preview).toHaveBeenCalledTimes(1));view.unmount();finish(plan());
    await Promise.resolve();expect(api.confirm).not.toHaveBeenCalled();expect(sessionStorage.getItem('stock-save:["tester","p1","a","stock-item-a"]:preview')).toBeTruthy();
  });
  it("does not expose edits for an unverified shared inventory group", async () => {
    api.read.mockImplementation(async (_a, targets) => ({ rows: targets.map((t: {item_id:string}) => ({...live(t.item_id), group_verified:false})) }));
    renderPage(); await waitFor(() => expect(screen.getAllByText("渠道关联尚未核实，暂不可修改库存")).toHaveLength(3)); expect(screen.queryByRole("spinbutton")).not.toBeInTheDocument(); expect(api.preview).not.toHaveBeenCalled();
  });
  it("rejects negative and fractional quantities without a channel request", async () => {
    renderPage(); const input=await inputA();
    for (const value of ['-1','1.5']) {
      fireEvent.change(input,{target:{value}}); fireEvent.keyDown(input,{key:'Enter'});
      expect(await screen.findByText('请输入有效的非负整数')).toBeInTheDocument();
    }
    expect(api.preview).not.toHaveBeenCalled();
  });
  it("blocks new writes behind an existing unknown account plan", async () => {
    api.plans.mockResolvedValue([plan('UNKNOWN')]);renderPage();const input=await inputA();
    fireEvent.change(input,{target:{value:'0'}});fireEvent.keyDown(input,{key:'Enter'});
    expect(await screen.findByText('此店铺有库存请求待核对，请先核对原结果。')).toBeInTheDocument();
    expect(api.preview).not.toHaveBeenCalled();expect(api.confirm).not.toHaveBeenCalled();
  });
  it("serializes repeated Enter before the first response", async () => {
    let finish:(v:unknown)=>void=()=>{};api.preview.mockImplementation(()=>new Promise(resolve=>finish=resolve));
    renderPage();const input=await inputA();fireEvent.change(input,{target:{value:'0'}});
    fireEvent.keyDown(input,{key:'Enter'});fireEvent.keyDown(input,{key:'Enter'});
    await waitFor(()=>expect(api.preview).toHaveBeenCalledTimes(1));
    api.read.mockImplementation(async (_a,targets)=>({rows:targets.map((t:{item_id:string})=>live(t.item_id,0))}));
    finish(plan());expect(await screen.findByText('✓ 已更新')).toBeInTheDocument();expect(api.confirm).toHaveBeenCalledTimes(1);
  });
  it("uses the active SKU hero and never the first detail image", async () => {
    const sha = "a".repeat(64);
    api.accounts.mockResolvedValue([accounts[0]]);
    heroImages.set(JSON.stringify(["SKU1","SKU1"]),sha);
    const mediaVariant = { ...variant(), detail_media: [{ sha256: "b".repeat(64) }] } as unknown as ReturnType<typeof variant>;
    api.workspace.mockResolvedValue({ data: { product_key: "p1", revision_id: "r1", styles: [style("s1", [mediaVariant])] } });
    api.read.mockImplementation(async (_a: string, targets: Array<{ item_id: string }>) => ({ rows: targets.map(t => ({ ...live(t.item_id), thumbnail: null })) }));
    renderPage(); await inputA();
    await waitFor(() => expect(document.querySelector(".pci-thumb img")).toHaveAttribute("src", `/api/v1/products/p1/gallery/${sha}?rendition=thumbnail`));
  });
  it("keeps same-SKU ML listings together across a batch boundary without merging them", async () => {
    api.accounts.mockResolvedValue([accounts[0]]);
    const variants = ["A", "B", "C", "D"].map(s => variant(s, s));
    api.workspace.mockResolvedValue({data:{product_key:"p1",revision_id:"r1",styles:[style("s",variants)]}});
    const rows = ["A","B","C","C","D"].map((sku,i) => catalogRow("a", "item"+i, sku));
    api.catalog.mockResolvedValue({account:accounts[0],rows});
    renderPage();
    await waitFor(() => expect(screen.getAllByRole("spinbutton")).toHaveLength(5));
    expect(api.read.mock.calls.map(([,ts]) => ts.map((t:{item_id:string}) => t.item_id)))
      .toEqual([["item0","item1"],["item2","item3","item4"]]);
  });
  it("parks distant reads, jumps ahead on scroll and drains when refreshing all", async () => {
    const variants = Array.from({length:48},(_,i)=>variant("sku"+i, String(i)));
    api.accounts.mockResolvedValue([accounts[0]]);
    api.workspace.mockResolvedValue({data:{product_key:"p1",revision_id:"r1",styles:[style("s",variants)]}});
    api.catalog.mockResolvedValue({account:accounts[0],rows:variants.map(v=>catalogRow("a",v.internal_sku,v.internal_sku))});
    let start = 0;
    const rect = vi.spyOn(HTMLElement.prototype,"getBoundingClientRect").mockImplementation(function(this:HTMLElement) {
      const y = this.dataset.sku ? (Number(this.dataset.sku.slice(3))-start)*300 : 0;
      return {top:y,bottom:y+(this.dataset.sku?250:750),height:250} as DOMRect;
    });
    try {
      renderPage();
      await waitFor(()=>expect(screen.getByRole("button",{name:"↻ 刷新库存"})).toBeEnabled());
      const before = api.read.mock.calls.length;
      expect(before).toBeLessThan(5);
      start = 40;
      fireEvent.scroll(window);
      await waitFor(()=>expect(api.read.mock.calls.slice(before).some(([,ts])=>
        ts.some((t:{item_id:string})=>t.item_id==="sku40"))).toBe(true));
      await waitFor(()=>expect(screen.getByRole("button",{name:"↻ 刷新库存"})).toBeEnabled());
      fireEvent.click(screen.getByRole("button",{name:"↻ 刷新库存"}));
      await waitFor(()=>expect(screen.getAllByRole("spinbutton")).toHaveLength(48));
    } finally { rect.mockRestore(); }
  });
  it("reads small chunks and publishes completed quantities before later chunks finish", async () => {
    api.accounts.mockResolvedValue([accounts[0]]);
    api.catalog.mockResolvedValue({ account: { channel_account_key: "a" }, rows: Array.from({ length: 9 }, (_, i) => catalogRow("a", `item-${i + 1}`)) });
    let finishSecond!: (value: { rows: ReturnType<typeof live>[] }) => void;
    api.read.mockImplementationOnce(async (_a: string, targets: Array<{ item_id: string }>) => ({ rows: targets.map(t => live(t.item_id, 50)) }))
      .mockImplementationOnce(() => new Promise(resolve => { finishSecond = resolve; }));
    renderPage();
    const first = await screen.findByRole("spinbutton", { name: "Blue M Store a item-1 库存" });
    await waitFor(() => expect(first).toHaveValue(50));
    expect(api.read.mock.calls[0]![1]).toHaveLength(8);
    expect(api.read.mock.calls[1]![1]).toHaveLength(1);
    expect(screen.queryByRole("spinbutton", { name: "Blue M Store a item-9 库存" })).not.toBeInTheDocument();
    expect(screen.getByText("正在读取")).toBeInTheDocument();
    finishSecond({ rows: [] });
    expect(await screen.findByText("渠道未返回该库存项；数量未知，可刷新重试")).toBeInTheDocument();
    expect(screen.queryByRole("spinbutton", { name: "Blue M Store a item-9 库存" })).not.toBeInTheDocument();
  });
  it("does not let an aborted product read overwrite the new product scope", async () => {
    api.accounts.mockResolvedValue([accounts[0]]);
    api.workspace.mockImplementation(async (url: string) => { const key = url.includes("/p2/") ? "p2" : "p1"; return { data: { product_key: key, revision_id: "r1", styles: [style("s1", [variant(`SKU-${key}`)])] } }; });
    api.catalog.mockImplementation(async (_account: string, _signal: AbortSignal, productKey: string) => ({
      account: { channel_account_key: "a" }, rows: [catalogRow("a", `item-${productKey}`, `SKU-${productKey}`, productKey)],
    }));
    let finishOld!: (value: { rows: ReturnType<typeof live>[] }) => void;
    api.read.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve; }))
      .mockImplementation(async (_account: string, targets: Array<{ item_id: string }>) => ({ rows: targets.map(t => live(t.item_id, 22)) }));
    const view = render(<MemoryRouter><ProductChannelInventoryPage productKey="p1" /></MemoryRouter>);
    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(1));
    view.rerender(<MemoryRouter><ProductChannelInventoryPage productKey="p2" /></MemoryRouter>);
    const current = await screen.findByRole("spinbutton", { name: "Blue M Store a item-p2 库存" });
    await waitFor(() => expect(current).toHaveValue(22));
    finishOld({ rows: [{ ...live("item-p1", 99) }] });
    await Promise.resolve();
    expect(current).toHaveValue(22);
    expect(screen.queryByRole("spinbutton", { name: "Blue M Store a item-p1 库存" })).not.toBeInTheDocument();
  });

});


describe("unavailable channel inventory reasons", () => {
  it.each([
    ["pending", "paused", null, "待审核，暂不可修改库存"],
    ["rejected", "paused", "Imagen inválida", "审核未通过：Imagen inválida"],
    ["rejected", "paused", null, "审核未通过：平台未提供拒审原因"],
    ["approved", "paused", null, "已暂停"],
    [null, "closed", null, "无在售刊登"],
    [null, "unknown", null, "渠道状态尚未确认，暂不可修改库存"],
  ])("shows %s reason instead of an unavailable quantity", async (approval, status, rejection, message) => {
    api.read.mockImplementation(async (_a, targets) => ({rows: targets.map((t: {item_id: string}) => ({
      ...live(t.item_id, 50), can_write: false, approval_status: approval,
      listing_status: status, rejection_reason: rejection,
    }))}));
    renderPage();
    if (message === "已暂停") {
      await waitFor(() => expect(screen.getAllByText("已停用")).toHaveLength(2));
      expect(screen.getAllByText("已暂停")).toHaveLength(1);
    } else {
      await waitFor(() => expect(screen.getAllByText(message)).toHaveLength(3));
    }
    expect(screen.queryByRole("spinbutton")).not.toBeInTheDocument();
    expect(api.preview).not.toHaveBeenCalled();
  });
});


it("stops denied account batches and displays the concrete reason without blocking other shops", async () => {
  api.catalog.mockImplementation(async (a: string) => ({ account: { channel_account_key: a }, rows: a === "a" ? Array.from({length: 20}, (_, i) => catalogRow(a, `item-${i}`)) : [catalogRow(a)] }));
  api.read.mockImplementation(async (a, targets) => {
    if (a === "a") throw new ChannelInventoryError("页面安全凭证校验失败，请刷新页面；未修改渠道库存。", {status: 403, reason: "csrf_invalid"});
    return {rows: targets.map((t: {item_id: string}) => live(t.item_id))};
  });
  renderPage();
  await waitFor(() => expect(screen.getAllByRole("spinbutton")).toHaveLength(2));
  expect(api.read.mock.calls.filter(c => c[0] === "a")).toHaveLength(1);
  expect(screen.getAllByText(/页面安全凭证校验失败/).length).toBeGreaterThan(0);
  expect(api.confirm).not.toHaveBeenCalled();
});

describe("inventory recovery and progressive reads", () => {
  const storage = "commerce-ops:channel-inventory:tester:a:confirm";
  beforeEach(() => sessionStorage.setItem(storage, JSON.stringify({ version: 1, actor: "tester", accountKey: "a", kind: "confirm", key: "original", body: { expected_version: 1 }, planId: "plan1" })));
  it("retires a completed request without waiting for another account or sending writes", async () => {
    api.get.mockResolvedValue(plan("SUCCEEDED"));
    api.catalog.mockImplementation(async (a: string) => a === "b" ? new Promise(() => {}) : { account: {channel_account_key:a}, rows:[catalogRow(a)] });
    renderPage();
    expect(await inputA()).toBeEnabled();
    expect(sessionStorage.getItem(storage)).toBeNull();
    expect(api.confirm).not.toHaveBeenCalled();
    expect(api.reconcile).not.toHaveBeenCalled();
  });
  it("retains foreign targets, unresolved plans and mismatched identities", async () => {
    api.get.mockResolvedValue({...plan("SUCCEEDED"), rows:[...plan("SUCCEEDED").rows, live("other")]});
    renderPage();
    expect(await inputA()).toBeDisabled();
    fireEvent.click(screen.getByText("核对结果"));
    await screen.findByText(/原请求不完全属于/);
    expect(sessionStorage.getItem(storage)).toBeTruthy();
    expect(api.reconcile).not.toHaveBeenCalled();
  });
  it("groups Paris sizes by parent and limits parallel reads to two", async () => {
    sessionStorage.clear();
    api.accounts.mockResolvedValue([accounts[1]]);
    api.catalog.mockResolvedValue({account:{channel_account_key:"b"},rows:[1,2,3,1,2,3].map((n,i)=>({...catalogRow("b","parent"+n),external_member_id:String(i)}))});
    let finish!: () => void;
    const delay = new Promise<void>(resolve=>{finish=resolve;});
    api.read.mockImplementation(async()=>{await delay;return {rows:[]};});
    renderPage();
    await waitFor(()=>expect(api.read).toHaveBeenCalledTimes(2));
    finish();
    await waitFor(()=>expect(api.read).toHaveBeenCalledTimes(3));
    for (const [,batch] of api.read.mock.calls) {
      expect(batch).toHaveLength(2);
      expect(batch[0].item_id).toEqual(batch[1].item_id);
    }
  });
});

describe("daily stock operations",()=>{
  it("unlocks after a preview disconnect without confirming",async()=>{
    api.preview.mockRejectedValue(new Error("预览断网"));
    renderPage();const input=await inputA();
    fireEvent.change(input,{target:{value:"0"}}); fireEvent.keyDown(input,{key:"Enter"});
    await screen.findByText("预览断网");
    expect(input).toBeEnabled(); expect(sessionStorage.length).toBe(0); expect(api.confirm).not.toHaveBeenCalled();
  });
  it("lets another verified identity through while protecting an unknown one",async()=>{
    api.plans.mockResolvedValue([{...plan("UNKNOWN"),rows:[{stock_identity:"elsewhere",status:"UNKNOWN"}]}]);
    renderPage();const input=await inputA();
    fireEvent.change(input,{target:{value:"0"}});
    fireEvent.keyDown(input,{key:"Enter"});
    await waitFor(()=>expect(api.confirm).toHaveBeenCalledTimes(1));
  });
  it("updates just the selected store with normal readback",async()=>{
    renderPage();await inputA();
    fireEvent.click(screen.getByLabelText("选择 Blue M"));
    fireEvent.change(screen.getByLabelText("批量店铺"),{target:{value:"a"}});
    fireEvent.change(screen.getByLabelText("批量目标库存"),{target:{value:"0"}});
    api.read.mockResolvedValue({rows:[live("item-a",0)]});
    fireEvent.click(screen.getByText("批量更新"));
    await screen.findByText("✓ 已更新");
    expect(api.confirm).toHaveBeenCalledTimes(1);expect(api.confirm.mock.calls[0]![0]).toBe("a");
    expect(await inputA()).toHaveValue(0);
  });
  it("refreshes one store without changing the other inputs",async()=>{
    renderPage(); await inputA(); api.read.mockClear();
    fireEvent.click(screen.getByLabelText("刷新 Store b"));
    await waitFor(()=>expect(api.read).toHaveBeenCalledTimes(1));
    expect(api.read.mock.calls[0]![0]).toBe("b");
    expect(await inputA()).toBeEnabled();
  });
});

it("selects M and L together while excluding S and shows pack quantities",async()=>{
  api.accounts.mockResolvedValue([accounts[0]]);
  api.workspace.mockResolvedValue({data:{product_key:"p1",revision_id:"r1",styles:[style("s",[variant("S1","M"),variant("S2","L"),variant("S3","S")])]}});
  api.catalog.mockResolvedValue({account:{channel_account_key:"a"},rows:["S1","S2","S3"].map(s=>({...catalogRow("a",s,s),units_per_sale:3,packaging_name:"三件装"}))});
  renderPage();await screen.findAllByText("套 · 12件");
  fireEvent.click(screen.getByText("全部尺码",{selector:"summary"}));
  fireEvent.click(screen.getByLabelText("筛选 M"));fireEvent.click(screen.getByLabelText("筛选 L"));
  fireEvent.click(screen.getByLabelText("选择当前筛选结果"));
  expect(screen.getAllByRole("spinbutton")).toHaveLength(2);
  expect(screen.queryByLabelText("选择 Blue S")).not.toBeInTheDocument();
  expect(screen.getByText(/已选 2 个规格/)).toBeInTheDocument();
  expect(api.confirm).not.toHaveBeenCalled();
});

it("reads displayed sizes first even when the channel catalog is reversed",async()=>{
  const variants=Array.from({length:12},(_,i)=>({...variant("sku"+i,String(i)),dimensions:{color:"color"+i,size:String(i)},detail_media:[{sha256:String(i).padStart(64,"0")}]}));
  variants.forEach(v=>heroImages.set(JSON.stringify([v.internal_sku,v.variant_id]),"a".repeat(64)));
  api.workspace.mockResolvedValue({data:{product_key:"p1",revision_id:"r1",styles:[{...style(),variants}]}});
  api.accounts.mockResolvedValue([accounts[0]]);
  api.catalog.mockResolvedValue({account:{channel_account_key:"a"},rows:variants.map((v,i)=>catalogRow("a","item"+i,v.internal_sku)).reverse()});
  renderPage();
  await waitFor(()=>expect(api.read).toHaveBeenCalledTimes(3));
  expect(api.read.mock.calls[0]![1].map((t:{item_id:string})=>t.item_id)).toEqual(["item0","item1","item2"]);
  const images=document.querySelectorAll(".pci-thumb img");
  expect(images[0]).toHaveAttribute("fetchpriority","high");
  expect(images[2]).toHaveAttribute("loading","eager");
});

it("numbers each style/color once and keeps the original number through search and folding", async()=>{
  const red={...variant("R"),dimensions:{color:"Red",size:"S"}};
  api.workspace.mockResolvedValue({data:{product_key:"p1",revision_id:"r1",styles:[style("s",[variant(),variant("B","L"),red])]}});
  renderPage(); await inputA();
  expect(screen.getByText("2 款")).toBeInTheDocument();
  expect(screen.getByText("01")).toBeInTheDocument();
  fireEvent.change(screen.getByRole("searchbox"),{target:{value:"Red"}});
  expect(screen.queryByText("01")).toBeNull();
  expect(screen.getByText("02")).toBeInTheDocument();
  const fold=screen.getByRole("button",{name:"Red"});
  fireEvent.click(fold);expect(fold).toHaveAttribute("aria-expanded","false");
  fireEvent.click(fold);expect(fold).toHaveAttribute("aria-expanded","true");
});

it.each([["a",2],["b",3]] as const)("keeps large %s inventories moving when the first batch stalls",async(account,lanes)=>{
  const variants=Array.from({length:16},(_,i)=>variant("sku"+i,String(i)));
  api.accounts.mockResolvedValue(accounts.filter(a=>a.channel_account_key===account));
  api.workspace.mockResolvedValue({data:{product_key:"p1",revision_id:"r1",styles:[style("s",variants)]}});
  api.catalog.mockResolvedValue({account:{channel_account_key:account},rows:variants.map((v,i)=>catalogRow(account,"item"+i,v.internal_sku))});
  let release!:()=>void;
  const waiting=new Promise<void>(resolve=>{release=resolve;});
  api.read.mockImplementation(async(_,targets)=>{await waiting;return {rows:targets.map((t:{item_id:string})=>live(t.item_id))};});
  renderPage();await waitFor(()=>expect(api.read).toHaveBeenCalledTimes(lanes));
  release();
  await waitFor(()=>expect(screen.getAllByRole("spinbutton")).toHaveLength(16));
  expect(api.read.mock.calls.flatMap(call=>call[1])).toHaveLength(16);
});

it("keeps active and paused IDs with their own controls in separate listing rows",async()=>{
  api.accounts.mockResolvedValue([accounts[0]]);
  api.catalog.mockResolvedValue({account:{channel_account_key:"a"},rows:[catalogRow("a","MLC123"),catalogRow("a","MLC456")]});
  api.read.mockResolvedValue({rows:[live("MLC123",59),{...live("MLC456",10),can_write:false,listing_status:"paused"}]});
  renderPage();
  const active=await screen.findByRole("group",{name:"刊登 MLC123"});
  await waitFor(()=>expect(within(active).getByRole("spinbutton")).toHaveValue(59));
  expect(screen.getByText("已暂停 · 1 条").closest("details")).not.toHaveAttribute("open");
  fireEvent.click(screen.getByText("已暂停 · 1 条"));
  const paused=screen.getByRole("group",{name:"刊登 MLC456"});
  expect(within(paused).queryByRole("spinbutton")).toBeNull();
  expect(within(paused).getByText("已暂停")).toBeInTheDocument();
});

it("distinguishes a closed historical link from a second saleable listing", async()=>{
  api.accounts.mockResolvedValue([accounts[0]]);
  api.read.mockResolvedValue({rows:[{...live("item-a",0),listing_status:"paused",
    affected_item_ids:["item-a","old"],closed_item_ids:["old"]}]});
  renderPage();
  fireEvent.click(await screen.findByText("已暂停 · 1 条"));
  expect(await inputA()).toHaveValue(0);
  expect(screen.queryByText(/同步改库存/)).toBeNull();
  fireEvent.click(screen.getByText("已关闭的关联刊登"));
  expect(screen.getByText(/old 已关闭/)).toBeInTheDocument();
});

it("keeps sold-out stock visible and explains the two pause reasons", async()=>{
  api.accounts.mockResolvedValue([accounts[0]]);
  api.catalog.mockResolvedValue({account:{channel_account_key:"a"},rows:[catalogRow("a"),catalogRow("a","second")]});
  api.read.mockResolvedValue({rows:[
    {...live("item-a",0), listing_status:"paused",pause_reason:"out_of_stock"},
    {...live("second",9), listing_status:"paused",pause_reason:"paused_by_seller",can_write:false}
  ]});
  renderPage();
  expect(await inputA()).toHaveValue(0);
  fireEvent.mouseEnter(screen.getByLabelText("缺货说明"));
  expect(screen.getByRole("tooltip")).toHaveTextContent("自动恢复销售");
  fireEvent.keyDown(document,{key:"Escape"});
  expect(screen.queryByRole("tooltip")).toBeNull();
  fireEvent.focus(screen.getByLabelText("手动暂停说明"));
  expect(screen.getByRole("tooltip")).toHaveTextContent("不会自动开售");
  fireEvent.click(screen.getByText("手动暂停 · 1 条"));
  expect(within(screen.getByRole("group",{name:"刊登 second"})).getByLabelText("只读库存 9")).toHaveTextContent("9");
  expect(within(screen.getByRole("group",{name:"刊登 item-a"})).getByRole("spinbutton")).toHaveValue(0);
  expect(screen.queryByText("恢复销售")).toBeNull();
});

it.each(["resume","keep_paused"])("binds %s to its preview and confirmation",async action=>{
  api.accounts.mockResolvedValue([accounts[0]]);
  const initial=action==="resume"?9:0;
  const paused={...live("item-a",initial),listing_status:"paused",pause_reason:"paused_by_seller",can_write:false,can_manage_paused:true};
  api.read.mockResolvedValue({rows:[paused]});
  const quantity=action==="resume"?9:15;
  const row={...paused,before_quantity:initial,target_quantity:quantity,paused_action:action,status:"READY"};
  api.preview.mockResolvedValue({...plan(),rows:[row]});
  api.confirm.mockResolvedValue({...plan("SUCCEEDED"),rows:[{...row,status:"SUCCEEDED",observed:action==="resume"?live("item-a",9):{...paused,quantity}}]});
  renderPage();
  fireEvent.click(await screen.findByText("手动暂停 · 1 条"));
  if(action==="keep_paused"){
    expect(screen.queryByText("恢复销售")).toBeNull();
    expect(screen.getByText("缺货")).toBeVisible();
    expect(screen.getByRole("button",{name:"缺货 1"})).toBeVisible();
    fireEvent.change(await inputA(),{target:{value:"15"}});
    expect(screen.getByText("补货后仍暂停")).toBeVisible();
  }
  fireEvent.click(screen.getByText(action==="resume"?"恢复销售":"只改库存"));
  expect(await screen.findByText(action==="resume"?"已恢复销售":"库存已更新，仍暂停")).toBeInTheDocument();
  expect(api.preview.mock.calls[0]![1].paused_action).toBe(action);
  expect(api.confirm.mock.calls[0]![5]).toBe(action);
});

it("distinguishes Paris zero stock from disabled and unapproved listings", async () => {
  api.accounts.mockResolvedValue([accounts[1]]);
  const ids = ["empty","disabled","review","locked"];
  api.catalog.mockResolvedValue({account:{channel_account_key:"b"},rows:ids.map(id=>catalogRow("b",id))});
  api.read.mockResolvedValue({rows:ids.map(id=>({...live(id,0),
    listing_status:id==="disabled"?"paused":"active",can_write:id!=="disabled",
    approval_status:id==="review"?"pending":"approved",variant_status:id==="locked"?"LOCKED":"ENABLED"}))});
  renderPage();
  fireEvent.mouseEnter(await screen.findByLabelText("缺货说明"));
  expect(screen.getByRole("tooltip")).toHaveTextContent("Paris");
  expect(screen.getByRole("tooltip")).not.toHaveTextContent("自动恢复");
  fireEvent.click(screen.getByText("已停用 · 1 条"));
  expect(screen.getByText("待审核，暂不可修改库存")).toBeVisible();
  expect(screen.getByText(/渠道已锁定/)).toBeVisible();
  expect(screen.getAllByRole("spinbutton")).toHaveLength(1);
  expect(screen.getByRole("spinbutton")).toHaveValue(0);
});

it("keeps multiple stocks distinguishable when listing numbers are compact", async () => {
  const ids=["MLC1111111442","MLC2222222882"];
  api.accounts.mockResolvedValue([accounts[0]]);
  api.catalog.mockResolvedValue({account:{channel_account_key:"a"},rows:ids.map(id=>catalogRow("a",id))});
  api.read.mockResolvedValue({rows:ids.map((id,i)=>live(id,10+i))});
  renderPage();
  const number = await screen.findByText("…1442");
  expect(within(number.closest('[role="group"]') as HTMLElement).getByRole("spinbutton")).toHaveValue(10);
  expect(screen.getByText("…2882")).toBeVisible();
});
