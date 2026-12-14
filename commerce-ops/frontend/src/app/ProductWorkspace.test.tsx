import { lazy, StrictMode } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { ProductWorkspace } from "./ProductWorkspace";
import { ProductBackLink } from "../shared/components/ProductBackLink";
import { ProductProfilePage } from "../features/product-profile/ProductProfilePage";
const detail = { product_key: "p", name: "合成商品", product_type_key: "apparel", status: "active", revision_id: "r1", revision_number: 1, style_count: 2, variant_count: 3, active_variant_count: 3, thumbnail_sha256: null, merged_target: null };
afterEach(() => { vi.unstubAllGlobals(); document.head.innerHTML=""; });
it("keeps identity and navigation mounted while a child loads, deep-links and goes back", async () => {
 vi.stubGlobal("fetch",vi.fn(async()=>new Response(JSON.stringify({data:detail}))));
 let resolve!: (value: { default: () => React.JSX.Element }) => void;
 const Styles = lazy(() => new Promise<{default:()=>React.JSX.Element}>(done => {resolve=done;}));
 const router = createMemoryRouter([{path:"/products/:productKey",element:<ProductWorkspace/>,children:[{index:true,element:<main>资料内容</main>},{path:"styles",element:<Styles/>},{path:"hero",element:<main>主图内容</main>}]}],{initialEntries:["/products/p"]});
 render(<RouterProvider router={router}/>);
 await screen.findByText("合成商品");
 const fetchMock = vi.mocked(fetch);
 expect(fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/detail"))).toHaveLength(1);
 const navigation = screen.getByRole("navigation",{name:"商品功能导航"});
 fireEvent.click(screen.getByRole("link",{name:"颜色与尺码"}));
 await screen.findByText("正在加载内容…");
 expect(fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/detail"))).toHaveLength(1);
 expect(screen.getByRole("navigation",{name:"商品功能导航"})).toBe(navigation);
 expect(screen.getByRole("link",{name:"颜色与尺码"})).toHaveAttribute("aria-current","page");
 resolve({default:()=> <main><ProductBackLink productKey="p"/>款式内容</main>});
 await screen.findByText("款式内容");
 expect(screen.queryByRole("link",{name:"返回商品资料"})).not.toBeInTheDocument();
 fireEvent.click(screen.getByRole("link",{name:"图片"}));await screen.findByText("主图内容");
 await router.navigate(-1);await screen.findByText("款式内容");
 expect(screen.getByRole("navigation",{name:"商品功能导航"})).toBe(navigation);
 await router.navigate("/products/p");
 await screen.findByText("资料内容");
 await waitFor(() => expect(fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/detail"))).toHaveLength(2));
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

it("keeps the initial deep-link request alive across navigation and StrictMode remounts", async () => {
 let resolve!: (response: Response) => void;
 const fetchMock = vi.fn(() => new Promise<Response>((done) => { resolve = done; }));
 vi.stubGlobal("fetch", fetchMock);
 const router = createMemoryRouter([{path:"/products/:productKey",element:<ProductWorkspace/>,children:[{path:"hero",element:<main>图片内容</main>},{index:true,element:<main>资料内容</main>}]}],{initialEntries:["/products/p/hero"]});
 render(<StrictMode><RouterProvider router={router}/></StrictMode>);
 await screen.findByText("图片内容");
 expect(fetchMock.mock.calls.length).toBeGreaterThanOrEqual(1);
 await router.navigate("/products/p");
 resolve(new Response(JSON.stringify({data:detail}), {status:200}));
 await screen.findByText(/合成商品/);
 expect(screen.queryByText("商品概览暂不可用")).not.toBeInTheDocument();
});

it("allows a deep-link identity failure to retry", async () => {
 const fetchMock = vi.fn().mockResolvedValueOnce(new Response("{}",{status:503})).mockResolvedValueOnce(new Response(JSON.stringify({data:detail}),{status:200}));
 vi.stubGlobal("fetch",fetchMock);
 const router=createMemoryRouter([{path:"/products/:productKey",element:<ProductWorkspace/>,children:[{path:"hero",element:<main>主图内容</main>}]}],{initialEntries:["/products/p/hero"]});
 render(<RouterProvider router={router}/>);
 await screen.findByText("商品概览读取失败");
 fireEvent.click(screen.getByRole("button",{name:"重试"}));
 await screen.findByText("合成商品");
 expect(fetchMock).toHaveBeenCalledTimes(2);
});

it("clears a parent identity error after the profile successfully refreshes", async () => {
 document.head.innerHTML='<meta name="app-actor" content="alice"><meta name="app-role" content="EDITOR">';
 let detailCalls=0;
 const fetchMock=vi.fn(async(input:RequestInfo|URL)=>{
  const url=String(input);
  if(url.endsWith("/detail")){detailCalls+=1;return detailCalls===1?new Response("{}",{status:503}):new Response(JSON.stringify({data:detail}),{status:200});}
  if(url.endsWith("/management")) return new Response(JSON.stringify({data:{product_key:"p",revision_id:"r1",status:"active",name:"合成商品",description:"Formal",editable_fields:["description"],actions:["edit","archive"],blockers:[]}}),{status:200});
  if(url.endsWith("/source-description")) return new Response(JSON.stringify({data:{revision_id:"r1",source_description:""}}),{status:200});
  if(url.endsWith("/intake-notes")) return new Response(JSON.stringify({data:{product_key:"p",items:[]}}),{status:200});
  return new Response("{}",{status:404});
 });
 vi.stubGlobal("fetch",fetchMock);
 const router=createMemoryRouter([{path:"/products/:productKey",element:<ProductWorkspace/>,children:[{index:true,element:<ProductProfilePage productKey="p"/>}]}],{initialEntries:["/products/p"]});
 render(<RouterProvider router={router}/>);
 await screen.findByText("商品概览读取失败");
 fireEvent.click(screen.getByRole("button",{name:"重新读取"}));
 expect(await screen.findByText("Formal")).toBeVisible();
 await waitFor(()=>expect(screen.queryByText("商品资料暂不可用，请重新读取。")).not.toBeInTheDocument());
});

it("selects cost independently of inventory on direct entry",async()=>{
 vi.stubGlobal("fetch",vi.fn(async()=>new Response(JSON.stringify({data:detail}))));
 const router = createMemoryRouter([{path:"/products/:productKey",element:<ProductWorkspace/>,children:[{path:"cost",element:<main>采购成本</main>}]}],{initialEntries:["/products/p/cost"]});
 render(<RouterProvider router={router}/>);
 await screen.findByText("合成商品");
 expect(screen.getByRole("link",{name:"成本"})).toHaveAttribute("aria-current","page");
 expect(screen.getByRole("link",{name:"库存"})).not.toHaveAttribute("aria-current");
});
