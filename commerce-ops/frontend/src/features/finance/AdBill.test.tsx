import {render,screen,cleanup} from "@testing-library/react";
import {it,expect,afterEach} from "vitest";
import {AdBill} from "./ProductProfit";
afterEach(cleanup);
const natural={observed:11,campaign_days:11,aligned:11,days:31,gaps:[],items:"0",campaigns:"0"};
const base={natural,bill:null,start:null,end:null,billed:null,modeled:null,model_delta:null};
it("keeps partial zero separate from missing months",()=>{
 const {rerender}=render(<AdBill month={base}/>);
 expect(screen.getByText("无独立账单记录")).toBeVisible();
 expect(screen.getByText(/已采部分 0 CLP/)).toBeVisible();
 rerender(<AdBill month={{...base,natural:{...natural,campaign_days:0,campaigns:null}}}/>);
 expect(screen.getByText("无逐日记录")).toBeVisible();
});
it("uses actual billing and shows the previous spend day across month boundaries",()=>{
 render(<AdBill month={{...base,bill:natural,billed:"76",modeled:"75",model_delta:"1",billing_gaps:[{day:"2026-03-01",difference:"1"}]}}/>);
 expect(screen.getByText("76 CLP")).toBeVisible();
 expect(screen.getByText(/2026-02-28 投放 → 2026-03-01 计费/)).toBeVisible();
});
