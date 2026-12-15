import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { FinanceCashSummary } from "./FinanceCashSummary";
import { FinanceOrderDetail } from "./FinanceOrderDetail";
import type { OrderDetail, Overview } from "./financeTypes";

const cash: NonNullable<Overview["cash"]> = { complete:true,as_of:null,credits:"15000",debits:"0",net:"15000",
  goods_cost:null,known_goods_cost:"2400",contribution:null,known_contribution:"6600",contribution_orders:1,
  known_original_goods_cost:"3600",return_original_goods_cost:"1200",matched_orders:4,unassigned_movements:0,ambiguous_movements:0,
  cost_coverage:{total:4,known:1,unlinked:1,missing:1,return_pending:1},operating_surplus:null,
  operating_surplus_blockers:["cost_incomplete","common_expenses_unreconciled"] };

describe("cash cost completeness", () => {
  it("shows confirmed subsets and expands the exact reasons without suggesting full profit", () => {
    render(<FinanceCashSummary cash={cash} />);
    expect(screen.getByText(/CLP\s*2\.400/)).toBeInTheDocument();
    expect(screen.getByText(/CLP\s*6\.600/)).toBeInTheDocument();
    expect(screen.getByText("仅 1 单，不是全部订单盈余")).toBeInTheDocument();
    expect(screen.getByText("待成本与公共费用核对")).toBeInTheDocument();
    fireEvent.click(screen.getByText("还有 3 单成本待核对"));
    expect(screen.getByText("1 单需关联内部 SKU")).toBeVisible();
    expect(screen.getByText("1 单需补充有效的历史成本")).toBeVisible();
    expect(screen.getByText(/退款订单已有原始成本 CLP\s*1\.200/)).toBeVisible();
  });

  it("does not present an empty confirmed subset as zero profit", () => {
    render(<FinanceCashSummary cash={{...cash,complete:false,net:null,contribution_orders:0,known_contribution:"0",operating_surplus_blockers:["cash_incomplete","common_expenses_unreconciled"]}} />);
    expect(screen.getByText("待核对成本与流水")).toBeInTheDocument();
    expect(screen.getByText("待资金与公共费用核对")).toBeInTheDocument();
    expect(screen.queryByText(/已确认 CLP\s*0$/)).not.toBeInTheDocument();
  });

  it("keeps a refunded order's original cost visible without assuming stock recovery", () => {
    const order: OrderDetail={order_id:"synthetic-order",account_key:"a",occurred_at:null,status:"cancelled",
      items:[{product_key:"synthetic",internal_sku:"SYNTHETIC",title:"合成商品",quantity:1,units_per_sale:1,cost_amount:null,
        original_cost_amount:"1200",recovery_amount:null,cost_state:"return_pending"}],income:[],expenses:[],contribution:null,evidence:[],issues:[],
      cost_breakdown:{original_cost:"1200",known_original_cost:"1200",recovery_amount:null,recovery_pending:true,net_cost:null}};
    render(<MemoryRouter><FinanceOrderDetail detail={order} onClose={()=>{}} /></MemoryRouter>);
    const section=screen.getByRole("region",{name:"退款商品成本核对"});
    expect(section).toHaveTextContent(/原始商品成本CLP\s*1\.200/);
    expect(within(section).getByText("待确认")).toBeInTheDocument();
    expect(screen.getByText("待核对成本与流水")).toBeInTheDocument();
  });
});
