import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { AdsDateRange } from "./AdsDateRange";

describe("Ads date range interaction", () => {
  beforeEach(() => {
    HTMLDialogElement.prototype.showModal = function () { this.setAttribute("open", ""); };
    HTMLDialogElement.prototype.close = function () { this.removeAttribute("open"); };
  });
  afterEach(cleanup);
  it("submits the visible native input values even when a change event was not emitted", () => {
    const apply = vi.fn();
    render(<AdsDateRange from="2026-10-01" to="2026-10-14" latest="2026-11-12" onApply={apply} onClose={vi.fn()} />);
    (screen.getByLabelText("开始日期") as HTMLInputElement).value = "2026-10-02";
    fireEvent.click(screen.getByRole("button", { name: "应用日期" }));
    expect(apply).toHaveBeenCalledExactlyOnceWith("2026-10-02", "2026-10-14");
  });
  it.each([[7, "2026-11-06"], [14, "2026-10-30"], [30, "2026-10-14"]])("applies the %s-day shortcut as one complete site-date range", (days, first) => {
    const apply = vi.fn();
    render(<AdsDateRange from="2026-10-01" to="2026-10-14" latest="2026-11-12" onApply={apply} onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: `近 ${days} 天` }));
    expect(apply).toHaveBeenCalledExactlyOnceWith(first, "2026-11-12");
  });
  it("keeps an invalid range editable without committing and cancels without applying", () => {
    const apply = vi.fn(); const close = vi.fn();
    render(<AdsDateRange from="2026-10-01" to="2026-10-14" latest="2026-11-12" onApply={apply} onClose={close} />);
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "2026-10-20" } });
    fireEvent.click(screen.getByRole("button", { name: "应用日期" }));
    expect(screen.getByRole("alert")).toHaveTextContent("开始日期不能晚于结束日期");
    expect(screen.getByLabelText("开始日期")).toHaveValue("2026-10-20");
    expect(apply).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(close).toHaveBeenCalledOnce();
    expect(apply).not.toHaveBeenCalled();
  });
  it("rejects a range longer than 90 days", () => {
    const apply = vi.fn();
    render(<AdsDateRange from="2026-01-01" to="2026-10-14" latest="2026-11-12" onApply={apply} onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "应用日期" }));
    expect(screen.getByRole("alert")).toHaveTextContent("日期范围最多 90 天");
    expect(apply).not.toHaveBeenCalled();
  });
  it("uses consistent inline errors for empty and future dates", () => {
    const apply = vi.fn();
    render(<AdsDateRange from="2026-10-01" to="2026-10-14" latest="2026-11-12" onApply={apply} onClose={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "应用日期" }));
    expect(screen.getByRole("alert")).toHaveTextContent("请填写完整日期");
    fireEvent.change(screen.getByLabelText("开始日期"), { target: { value: "2026-10-01" } });
    fireEvent.change(screen.getByLabelText("结束日期"), { target: { value: "2026-11-14" } });
    fireEvent.click(screen.getByRole("button", { name: "应用日期" }));
    expect(screen.getByRole("alert")).toHaveTextContent("截至昨日的完整站点日期");
    expect(apply).not.toHaveBeenCalled();
  });

});
