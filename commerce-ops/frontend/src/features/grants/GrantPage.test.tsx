import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import GrantPage from "./GrantPage";

afterEach(() => vi.unstubAllGlobals());

it("新授权只展示统一商品查询，历史授权仍保留原权限名称", async () => {
  Object.assign(HTMLDialogElement.prototype, {
    showModal(this: HTMLDialogElement) { this.open = true; },
    close(this: HTMLDialogElement) { this.open = false; },
  });
  const options = [
    ["product.read", "查看商品"], ["catalog.read", "查询商品目录"],
    ["product.structure.read", "查看结构"], ["product.facts.read", "查看商品资料"],
    ["product.packaging.read", "查看包装"],
  ].map(([scope, label]) => ({ scope, label, level: 0 }));
  const data = {
    owners: [{ name: "viewer", level: 0 }],
    groups: [{ label: "商品", options: [...options, { scope: "product.source.read", label: "查看内部备注", level: 3 }] }],
    grants: [{ grant_id: "old", owner: "viewer", name: "历史应用", scopes: ["catalog.read"], expires: 1, revoked: null }],
  };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ data })));
  render(<GrantPage />);
  expect(await screen.findByText("查询商品目录")).toBeVisible();
  fireEvent.click(screen.getByText("新建授权"));
  const dialog = within(screen.getByRole("dialog"));
  fireEvent.change(dialog.getByLabelText("所属用户"), { target: { value: "viewer" } });
  fireEvent.click(dialog.getByText("商品"));
  expect(dialog.getAllByRole("checkbox")).toHaveLength(1);
  fireEvent.click(dialog.getByLabelText("查看商品"));
  expect(dialog.getByText("创建授权")).toBeEnabled();
});

it("新版商品读取包含来源，店铺数据需显式选择账号，切换用户清空权限", async () => {
  Object.assign(HTMLDialogElement.prototype, {
    showModal(this: HTMLDialogElement) { this.open = true; },
    close(this: HTMLDialogElement) { this.open = false; },
  });
  const option = (scope: string, label: string, level = 0) => ({ scope, label, level });
  const data = {
    owners: [{ name: "viewer", level: 0 }, { name: "editor", level: 1 }],
    groups: [
      { label: "商品", options: [option("product.read.v2", "查看商品（含来源备注）"),
        option("product.source.read", "查看内部备注"), option("product.read", "旧版查询")] },
      { label: "商品经营", options: [option("product.stock.read", "库存"), option("product.profit.read", "利润", 1)] },
      { label: "授权店铺", options: [option("product.shop:test", "测试店铺")] },
    ], grants: [],
  };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ data })));
  render(<GrantPage />);
  await screen.findByText("暂无应用授权");
  fireEvent.click(screen.getByText("新建授权"));
  const dialog = within(screen.getByRole("dialog"));
  const change = (value: string) => fireEvent.change(dialog.getByLabelText("所属用户"), { target: { value } });
  change("editor");
  fireEvent.click(dialog.getByLabelText("查看商品（含来源备注）"));
  expect(dialog.queryByText("查看内部备注")).toBeNull();
  expect(dialog.queryByText("旧版查询")).toBeNull();
  fireEvent.click(dialog.getByLabelText("利润"));
  expect(dialog.getByText("创建授权")).toBeDisabled();
  fireEvent.click(dialog.getByLabelText("测试店铺"));
  expect(dialog.getByText("创建授权")).toBeEnabled();
  change("viewer");
  expect(dialog.getByText("创建授权")).toBeDisabled();
  fireEvent.click(dialog.getByLabelText("查看商品（含来源备注）"));
  expect(dialog.queryByText("利润")).toBeNull();
  fireEvent.click(dialog.getByLabelText("库存"));
  expect(dialog.getByText("创建授权")).toBeEnabled();
});
