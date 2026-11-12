import { afterEach, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ProductOverview } from "./ProductOverview";
const variant = { variant_id: "v", variant_key: "V", status: "active", dimensions: { color: "azul", size: "M" }, internal_sku: "SYN-M", detail_media: [], name: "Azul" };
const workspace = { product_key: "p", product_name: "Synthetic", product_status: "active", product_type_key: "apparel", revision_id: "r", revision_number: 1, style_count: 1, variant_count: 1, active_variant_count: 1, styles: [{style_id:"s",style_key:"S",name:"Clásico",status:"active",variants:[variant]}],product_facts:{} };
afterEach(() => vi.unstubAllGlobals());
it("links exact specifications and shows missing images without claiming a shop is live", async () => {
 vi.stubGlobal("fetch",vi.fn(async(input: string) => new Response(JSON.stringify({data: String(input).endsWith("media-workspace") ? workspace : String(input).endsWith("hero-versions") ? [] : {}}), {status:String(input).endsWith("listings")?503:200})));
 render(<MemoryRouter><ProductOverview productKey="p" revision="r" /></MemoryRouter>);
 expect(await screen.findByRole("link",{name:/azul · M.*待配图/})).toHaveAttribute("href","/products/p/detail-media?variant_id=v");
 expect(screen.getByRole("link",{name:"主图 · 0/1 个规格已配置"})).toBeVisible();
 expect(await screen.findByText("店铺关联读取失败")).toBeVisible();
 expect(screen.queryByText("尚无有效店铺关联")).not.toBeInTheDocument();
});
it("does not turn a failed structural query into an empty product", async () => {
 vi.stubGlobal("fetch",vi.fn(async()=>new Response("{}",{status:503})));
 render(<MemoryRouter><ProductOverview productKey="p" revision="r" /></MemoryRouter>);
 expect(await screen.findByText("规格概况读取失败")).toBeVisible();
 expect(screen.queryByText("添加第一个颜色与尺码")).not.toBeInTheDocument();
});
