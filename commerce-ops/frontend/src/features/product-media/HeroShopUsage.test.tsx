import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { HeroShopUsage } from "./HeroShopUsage";
import { useHeroShopUsage } from "./useHeroShopUsage";
import { parseProductChannelIndex } from "../product-channels/productChannelsDomain";
const accounts = [{ channel_account_key: "a", channel: "paris", display_name: "合成店铺 A", status: "active" }, { channel_account_key: "b", channel: "mercado_libre", display_name: "合成店铺 B", status: "active" }];
const listing = (key: string, account: string, state: string, refs?: string[]) => ({ listing_key: key, product_key: "p", channel: account === "a" ? "paris" : "mercado_libre", channel_account_key: account, external_listing_id: `EXT-${key}`, lifecycle_status: state, members: [], frozen_hero_version_refs: refs });
const payload = { data: { product_key: "p", accounts, visible_accounts: accounts, listings: [listing("1", "a", "active", ["h1"]), listing("2", "a", "active", ["h1"]), listing("3", "b", "stopped", ["h1"]), listing("4", "b", "stopping", ["h1"]), listing("5", "b", "active"), listing("6", "a", "active", ["h2"])] } };
afterEach(() => vi.unstubAllGlobals());
it("groups current shops once, separates history and uncertainty, and never guesses unknown images", () => {
 const index = parseProductChannelIndex(payload, "p")!;
 const { rerender } = render(<MemoryRouter><HeroShopUsage heroId="h1" usage={{ productKey: "p", index, retry: vi.fn() }} /></MemoryRouter>);
 expect(screen.getAllByText("合成店铺 A")).toHaveLength(1);
 expect(screen.getByText("历史关联 · 1")).toBeVisible();
 expect(screen.getByText("待核对的关联 · 1")).toBeVisible();
 expect(screen.getByText(/另有 1 条渠道链接/)).toBeVisible();
 expect(screen.getByRole("link", { name: "EXT-1" })).toHaveAttribute("href", "/channel/listings/a/1");
 expect(screen.queryByRole("link", { name: "EXT-6" })).not.toBeInTheDocument();
 rerender(<MemoryRouter><HeroShopUsage heroId="unused" usage={{ productKey: "p", index, retry: vi.fn() }} /></MemoryRouter>);
 expect(screen.getByText("暂无可确认的有效店铺关联")).toBeVisible();
 expect(screen.queryByText("合成店铺 A")).not.toBeInTheDocument();
});
it("rejects malformed hero references and cross-product payloads", () => {
 expect(parseProductChannelIndex({data:{...payload.data, listings:[{...payload.data.listings[0],frozen_hero_version_refs:[42]}]}},"p")).toBeNull();
 expect(parseProductChannelIndex(payload,"other")).toBeNull();
});
function Harness() { const usage = useHeroShopUsage("p", true); return <HeroShopUsage heroId="h1" usage={usage} />; }
it("does not turn failed or denied queries into zero usage and retries read-only", async () => {
 let denied = true;
 const fetchMock = vi.fn(async (_url: unknown, init?: RequestInit) => { expect(init?.method ?? "GET").toBe("GET"); return denied ? new Response(JSON.stringify({ error: { code: "forbidden" } }), {status:403}) : new Response(JSON.stringify(String(_url).endsWith("/usage") ? {data:{records:[]}} : payload)); });
 vi.stubGlobal("fetch", fetchMock);
 render(<MemoryRouter><Harness /></MemoryRouter>);
 await screen.findByText("没有查看店铺关联的权限");
 expect(screen.queryByText("暂无可确认的有效店铺关联")).not.toBeInTheDocument();
 denied = false; fireEvent.click(screen.getByRole("button",{name:"重试店铺查询"}));
 await screen.findByText("合成店铺 A");
 await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));
});
it("shows a derivative replacement separately without claiming verified live images", () => {
 const changed = {...payload.data.listings[0], media_replacements: [{hero_version_id:"paris-version", submission_id:"dmr-synthetic", status:"succeeded"}]};
 const index = parseProductChannelIndex({data:{...payload.data,listings:[changed]}}, "p")!;
 render(<MemoryRouter><HeroShopUsage heroId="paris-version" usage={{productKey:"p",index,retry:vi.fn()}} /></MemoryRouter>);
 expect(screen.getByText("图片替换记录")).toBeVisible();
 expect(screen.getByText("已提交，待核验渠道图片")).toBeVisible();
 expect(screen.getByRole("link",{name:"EXT-1"})).toBeVisible();
 expect(index.listings[0]?.frozen_hero_version_refs).toEqual(["h1"]);
 expect(parseProductChannelIndex({data:{...payload.data,listings:[{...changed,media_replacements:[{hero_version_id:42}]}]}},"p")).toBeNull();
});

it("distinguishes a frozen publication from a verified shop and a later unresolved switch",()=>{
 const index=parseProductChannelIndex({data:{...payload.data,listings:[payload.data.listings[0]]}},"p")!;
 const record={account_key:"a",listing_key:"1",hero_version_id:"h1",status:"SUCCEEDED" as const,verified_at:"2026-12-01T12:00:00Z",confirmed_at:"2026-12-01T11:00:00Z",plan_id:"p1"};
 const view=()=> <MemoryRouter><HeroShopUsage heroId="h1" usage={{productKey:"p",index,retry:vi.fn()}}/></MemoryRouter>;
 const {rerender}=render(view());
 expect(screen.getByText(/仅有发布记录/)).toBeVisible();
 index.hero_updates=[record];rerender(view());
 expect(screen.getByText(/已核验使用/)).toBeVisible();
 index.hero_updates.push({...record,plan_id:"p2",hero_version_id:"h2",status:"UNKNOWN",verified_at:null,confirmed_at:"2026-12-02T12:00:00Z"});
 rerender(view());
 expect(screen.queryByText(/已核验使用/)).toBeNull();
 expect(screen.getByText("待核对的关联 · 1")).toBeVisible();
});
