import { lazy } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { ProductWorkspace } from "./ProductWorkspace";
import { ProductBackLink } from "../shared/components/ProductBackLink";
const detail = { product_key: "p", name: "合成商品", product_type_key: "apparel", status: "active", revision_id: "r1", revision_number: 1, style_count: 2, variant_count: 3, active_variant_count: 3, thumbnail_sha256: null, merged_target: null };
afterEach(() => { vi.unstubAllGlobals(); document.head.innerHTML=""; });
it("keeps identity and navigation mounted while a child loads, deep-links and goes back", async () => {
 vi.stubGlobal("fetch",vi.fn(async()=>new Response(JSON.stringify({data:detail}))));
 let resolve!: (value: { default: () => React.JSX.Element }) => void;
 const Styles = lazy(() => new Promise<{default:()=>React.JSX.Element}>(done => {resolve=done;}));
 const router = createMemoryRouter([{path:"/products/:productKey",element:<ProductWorkspace/>,children:[{index:true,element:<main>资料内容</main>},{path:"styles",element:<Styles/>},{path:"hero",element:<main>主图内容</main>}]}],{initialEntries:["/products/p"]});
 render(<RouterProvider router={router}/>);
 await screen.findByText("合成商品");
 const navigation = screen.getByRole("navigation",{name:"商品功能导航"});
 fireEvent.click(screen.getByRole("link",{name:"款式与变体"}));
 await screen.findByText("正在加载内容…");
 expect(screen.getByRole("navigation",{name:"商品功能导航"})).toBe(navigation);
 expect(screen.getByRole("link",{name:"款式与变体"})).toHaveAttribute("aria-current","page");
 resolve({default:()=> <main><ProductBackLink productKey="p"/>款式内容</main>});
 await screen.findByText("款式内容");
 expect(screen.queryByRole("link",{name:"返回商品资料"})).not.toBeInTheDocument();
 fireEvent.click(screen.getByRole("link",{name:"主图版本"}));await screen.findByText("主图内容");
 await router.navigate(-1);await screen.findByText("款式内容");
 expect(screen.getByRole("navigation",{name:"商品功能导航"})).toBe(navigation);
});
it("keeps child content usable on overview failure and never shows publishing for Viewer",async()=>{
 document.head.innerHTML='<meta name="app-role" content="VIEWER">';
 vi.stubGlobal("fetch",vi.fn(async()=>new Response("{}",{status:503})));
 const router=createMemoryRouter([{path:"/products/:productKey",element:<ProductWorkspace/>,children:[{path:"hero",element:<main>主图内容</main>}]}],{initialEntries:["/products/p/hero"]});
 render(<RouterProvider router={router}/>);
 await screen.findByText("商品概览读取失败");
 expect(screen.getByText("主图内容")).toBeVisible();
 expect(screen.queryByRole("link",{name:/渠道发布/})).not.toBeInTheDocument();
});

it("offers a real image retry without replacing the product workspace",async()=>{
 vi.stubGlobal("fetch",vi.fn(async()=>new Response(JSON.stringify({data:{...detail,thumbnail_sha256:"a".repeat(64)}}))));
 const router=createMemoryRouter([{path:"/products/:productKey",element:<ProductWorkspace/>,children:[{index:true,element:<main>资料内容</main>}]}],{initialEntries:["/products/p"]});
 render(<RouterProvider router={router}/>);
 await screen.findByText("合成商品");
 const first=document.querySelector(".pw-image img")!;
 fireEvent.error(first);
 fireEvent.click(screen.getByRole("button",{name:"重新加载图片"}));
 expect(document.querySelector(".pw-image img")).toHaveAttribute("src",expect.stringContaining("retry=1"));
 expect(screen.getByRole("navigation",{name:"商品功能导航"})).toBeVisible();
});
