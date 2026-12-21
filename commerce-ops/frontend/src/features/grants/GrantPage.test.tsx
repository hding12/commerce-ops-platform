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
