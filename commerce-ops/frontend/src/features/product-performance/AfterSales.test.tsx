import {renderToStaticMarkup} from "react-dom/server";
import {it,expect} from "vitest";
import {AfterSales} from "./AfterSales";
import type {Data} from "./model";

const day="2026-12-01";
const line:Data["rows"][number]={day,account:"demo",sku:"sku",item:"one",platform:"paris",orders:["a"],units:1,
  revenue:100,cancelled:0,after_order:"a",after:true,returned:null,return_partial:true,
  after_events:[{partial:false,logistics:["requested"]}]};
function render(mixed=false){
  const rows:Data["rows"]=[line,{...line,item:"two"}];
  if(mixed)rows.push({...rows[0]!,account:"demo2",platform:"ml",after_order:"b",returned:1,
    return_partial:false,after_events:[{partial:false,logistics:["delivered"]}]});
  const data={listings:rows,rows,traffic:[],warnings:[],ads:[]};
  return renderToStaticMarkup(<AfterSales data={data} scope={rows} days={[day]} expanded/>);
}
it("Paris 按订单去重并列出关联行数，隐藏未采集的原因与物流指标",()=>{
  const html=render();
  expect(html).toContain("统计订单 1 单");
  expect(html).toContain("申请涉及商品行<b>2</b>");
  expect(html).not.toContain("<th>原因</th>");
  expect(html).not.toContain("实际退货率");
});
it("混合渠道的签收与寄出只除以 ML 订单",()=>{
  const html=render(true);
  expect(html).toContain("统计订单 2 单");
  expect(html).toContain("ML 实际退货率<b>100.00%</b>");
  expect(html).toContain("ML 退货进度 · 已退回 1 单");
});
