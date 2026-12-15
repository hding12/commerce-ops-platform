import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ProductCostPage } from "./ProductCostPage";

const api = vi.hoisted(() => ({ fetchInventoryWorkspace: vi.fn(), fetchChannelSnapshot: vi.fn(), postInventoryAction: vi.fn(), structure: vi.fn() }));
vi.mock("./inventoryApi", async () => ({ ...await vi.importActual<typeof import("./inventoryApi")>("./inventoryApi"), ...api }));
vi.mock("../../shared/api/client", () => ({ apiRequest: api.structure }));
const workspace = { product_key: "prod-1", revision_id: "r1", capabilities: { record_cost: true }, skus: [
  { internal_sku: "SKU-1", status: "active", variant_label: "Black · M", cost_current: { amount: 100, currency: "CLP" }, cost_history: [{amount:90,reason:"初次采购",created_by:"A",receipt_reference:"R1"}] },
  { internal_sku: "SKU-2", status: "active", variant_label: "Blue · M", cost_current: null, cost_history: [] },
] };
const identity = (role = "editor") => {
  document.head.innerHTML = '<meta name="app-role" content="'+role+'"><meta name="app-actor" content="operator"/>';
};
const page = () => render(<ProductCostPage productKey="prod-1" />);
const click = (name:string) => fireEvent.click(screen.getByRole("button",{name}));
const enter = (label:string,value:string) => fireEvent.change(screen.getByLabelText(label),{target:{value}});
const key = "commerce-ops:inventory:operator:prod-1:batch";
const unknown = () => api.postInventoryAction.mockRejectedValueOnce(Object.assign(new Error("连接中断"),{unknown:true}));
async function prepare() {
  await screen.findByText("Black · M");
  click("修改 Black · M"); enter("采购单价","1250"); click("其他"); enter("原因","采购");
  click("核对变更");
  expect(screen.getByRole("dialog")).toHaveTextContent("确认采购成本");
}
describe("ProductCostPage", () => {
  beforeEach(() => {
    vi.resetAllMocks(); sessionStorage.clear(); identity();
    api.fetchInventoryWorkspace.mockResolvedValue(workspace);
    api.structure.mockResolvedValue({data:{revision_id:"r1",product_key:"prod-1",styles:[]}});
    api.postInventoryAction.mockImplementation((_,req)=>Promise.resolve({internal_sku:req.body.internal_sku}));
  });

  it("edits in place, shows the old and new price before writing and allows corrections",async()=>{
    page(); await prepare();
    const dlg = within(screen.getByRole("dialog"));
    expect(dlg.getByText("100")).toBeVisible();
    expect(dlg.getByText("1.250")).toBeVisible();
    expect(api.postInventoryAction).not.toHaveBeenCalled();
    click("返回修改");
    expect(screen.getByLabelText("采购单价")).toHaveValue("1250");
    expect(sessionStorage.getItem(key)).toBeNull();
    click("核对变更"); click("确认保存");
    await waitFor(()=>expect(api.postInventoryAction).toHaveBeenCalledTimes(1));
    expect(api.postInventoryAction.mock.calls[0]![1]).toMatchObject({body:{action:"record_cost",internal_sku:"SKU-1",amount:1250,reason:"采购",currency:"CLP",set_as_current:true}});
    expect(api.fetchChannelSnapshot).not.toHaveBeenCalled();
    expect(screen.queryByText(/入库|出库|盘点|分配/)).toBeNull();
  });

  it("opens history on demand and only fills missing active costs",async()=>{
    api.fetchInventoryWorkspace.mockResolvedValue({...workspace,skus:[...workspace.skus,{internal_sku:"old",status:"archived"}]});
    page(); await screen.findByText("Black · M");
    expect(screen.queryByText("初次采购")).toBeNull();
    expect(screen.queryByLabelText("原因")).toBeNull();
    fireEvent.click(screen.getByText("Black · M"));
    expect(screen.getByText("初次采购")).toBeVisible();
    expect(screen.getByText(/R1/)).toBeVisible();
    click("补齐 1 项");
    expect(screen.getByRole("dialog")).toHaveTextContent("Blue · M");
    enter("采购单价","800"); click("首次录入"); click("核对变更"); click("确认保存");
    await waitFor(()=>expect(api.postInventoryAction).toHaveBeenCalledTimes(1));
    expect(api.postInventoryAction.mock.calls[0]![1].body.internal_sku).toBe("SKU-2");
  });

  it("keeps each SKU amount, reason, receipt and history-only option in a sequential batch",async()=>{
    page(); await screen.findByText("Black · M"); click("批量设置");
    click("分别填写"); enter("SKU-1 采购成本","220"); enter("SKU-2 采购成本","260");
    click("其他"); enter("原因","采购单"); fireEvent.click(screen.getByText("更多选项"));
    enter("凭证编号","abc"); fireEvent.click(screen.getByLabelText("仅记入历史，不改当前单价"));
    click("核对变更"); click("确认保存");
    await waitFor(()=>expect(api.postInventoryAction).toHaveBeenCalledTimes(2));
    const calls = api.postInventoryAction.mock.calls.map(c=>c[1]);
    expect(calls[0].key).not.toBe(calls[1].key);
    expect(calls.map(c=>c.body.amount)).toEqual([220,260]);
    for(const c of calls) expect(c.body).toMatchObject({action:"record_cost",receipt_reference:"abc",set_as_current:false,reason:"采购单"});
  });

  it("preserves original request and key for unknown results and requires a successful refresh",async()=>{
    unknown(); const first=page(); await prepare(); click("确认保存");
    await screen.findByText("结果未知");
    const saved=JSON.parse(sessionStorage.getItem(key)!);
    first.unmount(); page(); await screen.findByText("结果未知");
    api.fetchInventoryWorkspace.mockRejectedValueOnce(new Error("刷新失败"));
    click("刷新成本核对"); await screen.findByText(/刷新失败/);
    expect(screen.getByRole("button",{name:"恢复未完成项"})).toBeDisabled();
    click("刷新成本核对");
    await waitFor(()=>expect(screen.getByRole("button",{name:"恢复未完成项"})).toBeEnabled());
    click("恢复未完成项");
    await waitFor(()=>expect(api.postInventoryAction).toHaveBeenCalledTimes(2));
    const retry=api.postInventoryAction.mock.calls[1]![1];
    expect(retry.key).toBe(saved.items[0].key);
    expect(JSON.stringify(retry.body)).toBe(saved.items[0].bodyText);
  });

  it("keeps history accessible but does not offer writes to a viewer",async()=>{
    identity("viewer"); page(); fireEvent.click(await screen.findByText("Black · M"));
    expect(screen.getByText("初次采购")).toBeVisible();
    expect(screen.queryByRole("button",{name:/设置|修改|^录入 |补齐/})).toBeNull();
    expect(api.postInventoryAction).not.toHaveBeenCalled();
  });
  it("groups by style and colour, splits prices and preserves the exact targets of each edit",async()=>{
    const skus=["M","L","XL","XXL","S"].map((size,i)=>({
      internal_sku:"C-"+i,variant_label:"Azul · "+size,status:"active",
      cost_current:i===3?null:{amount:i===2?900:800,currency:"CLP"}
    }));
    api.fetchInventoryWorkspace.mockResolvedValue({...workspace,skus});
    const variants=skus.map(s=>({internal_sku:s.internal_sku,dimensions:{color:"Azul",size:s.variant_label.split(" · ")[1]}}));
    api.structure.mockResolvedValue({data:{revision_id:"r1",product_key:"prod-1",styles:[
      {name:"Sport",style_id:"a",variants:variants.slice(0,4)},
      {name:"Light",style_id:"b",variants:variants.slice(4)}
    ]}});
    page(); await screen.findByText("Sport · Azul");
    expect(screen.getAllByRole("article")).toHaveLength(2);
    expect(screen.getByRole("button",{name:"修改 Sport · Azul · XL"})).toBeVisible();
    expect(screen.getByRole("button",{name:"录入 Sport · Azul · XXL"})).toBeVisible();
    click("仅修改 Azul · M");
    expect(screen.getByRole("dialog")).toHaveTextContent("Azul · M");
    click("取消");
    click("修改 Sport · Azul · M / L");
    enter("采购单价","1200"); click("采购价变动"); click("核对变更");
    expect(sessionStorage.getItem(key)).toBeNull();
    click("确认保存");
    await waitFor(()=>expect(api.postInventoryAction).toHaveBeenCalledTimes(2));
    expect(api.postInventoryAction.mock.calls.map(c=>c[1].body.internal_sku)).toEqual(["C-0","C-1"]);
  });

  it("keeps individual SKU rows on a revision mismatch and confines writes to search results",async()=>{
    api.structure.mockResolvedValue({data:{revision_id:"r2",product_key:"prod-1",styles:[
      {style_id:"old",name:"Old",variants:workspace.skus.map(s=>({internal_sku:s.internal_sku,dimensions:{color:"Azul",size:"M"}}))}
    ]}});
    page(); await screen.findByText("Black · M");
    expect(screen.getAllByRole("article")).toHaveLength(2);
    enter("搜索款色、尺码或 SKU","sku-1");
    expect(screen.queryByText("Blue · M")).toBeNull();
    expect(screen.queryByText("补齐 1 项")).toBeNull();
    click("设置筛选项（1）");
    enter("采购单价","0"); click("修正录入"); click("核对变更");
    expect(screen.getByRole("alert")).toHaveTextContent("不能小于");
    expect(api.postInventoryAction).not.toHaveBeenCalled();
    enter("采购单价","1234"); click("核对变更"); click("确认保存");
    await screen.findByText("已保存 1 个规格的采购成本");
    expect(api.postInventoryAction).toHaveBeenCalledTimes(1);
    expect(api.postInventoryAction.mock.calls[0]![1].body.internal_sku).toBe("SKU-1");
  });

  it("resumes only the uncertain row of a partial batch and reuses its key",async()=>{
    api.postInventoryAction.mockResolvedValueOnce({internal_sku:"SKU-1"});
    unknown(); page(); await screen.findByText("Black · M"); click("批量设置");
    enter("采购单价","1350"); click("采购价变动"); click("核对变更"); click("确认保存");
    await screen.findByText("结果未知");
    click("关闭"); click("继续核对"); click("刷新成本核对");
    await waitFor(()=>expect(screen.getByRole("button",{name:"恢复未完成项"})).toBeEnabled());
    click("恢复未完成项");
    await waitFor(()=>expect(api.postInventoryAction).toHaveBeenCalledTimes(3));
    const calls=api.postInventoryAction.mock.calls.map(c=>c[1]);
    expect(calls.map(v=>v.body.internal_sku)).toEqual(["SKU-1","SKU-2","SKU-2"]);
    expect(calls[2]).toEqual(calls[1]);
    await waitFor(()=>expect(sessionStorage.getItem(key)).toBeNull());
  });

  it("preserves legacy non-cost drafts and blocks writes",async()=>{
    const raw=JSON.stringify({version:1,productKey:"prod-1",actor:"operator",items:[{
      key:"k",status:"pending",bodyText:JSON.stringify({action:"receive",internal_sku:"SKU-1",expected_balance_revision:1})
    }]});
    sessionStorage.setItem(key,raw);
    page(); await screen.findByText("Black · M");
    expect(screen.getByRole("alert")).toHaveTextContent("暂停写入");
    expect(screen.queryByText("批量设置")).toBeNull();
    expect(api.postInventoryAction).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(key)).toEqual(raw);
  });
});
