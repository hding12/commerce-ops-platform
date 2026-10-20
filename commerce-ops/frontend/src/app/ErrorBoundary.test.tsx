import { fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { ErrorBoundary } from "./ErrorBoundary";

function BrokenPreview(): ReactNode { throw new Error("diagnostic detail"); }

describe("ErrorBoundary", () => {
  it("shows a safe recovery action without exposing diagnostics or replaying requests", () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    const reload = vi.fn();
    render(<ErrorBoundary reload={reload}><BrokenPreview /></ErrorBoundary>);
    expect(screen.getByRole("alert")).toHaveTextContent("页面暂时无法显示");
    expect(screen.getByText(/不会自动重放请求/)).toBeInTheDocument();
    expect(screen.queryByText("diagnostic detail")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重新加载页面" }));
    expect(reload).toHaveBeenCalledOnce();
  });
});
