import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, RouterProvider, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("./App", () => ({
  App: function RouterProbe() {
    const location = useLocation();
    return <main>
      <output aria-label="当前路由">{location.pathname}|{location.search}|{location.hash}</output>
      <Link to="/info?section=media#diagnostics">打开诊断</Link>
    </main>;
  },
}));

import { createReactAppRouter } from "./main";

let router: ReturnType<typeof createReactAppRouter> | null = null;

afterEach(() => {
  router?.dispose();
  router = null;
  window.history.replaceState(null, "", "/");
});

describe("React Router data-router host", () => {
  it("preserves basename deep links, query/hash, internal navigation, and browser back", async () => {
    window.history.replaceState(null, "", "/preview/react/products/p-media/hero?revision=7#binding");
    router = createReactAppRouter("/preview/react");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);

    expect(await screen.findByLabelText("当前路由")).toHaveTextContent("/products/p-media/hero|?revision=7|#binding");
    const diagnostics = screen.getByRole("link", { name: "打开诊断" });
    expect(diagnostics).toHaveAttribute("href", "/preview/react/info?section=media#diagnostics");
    fireEvent.click(diagnostics);
    expect(await screen.findByLabelText("当前路由")).toHaveTextContent("/info|?section=media|#diagnostics");

    await act(async () => { await router?.navigate(-1); });
    await waitFor(() => expect(screen.getByLabelText("当前路由")).toHaveTextContent("/products/p-media/hero|?revision=7|#binding"));
  });
});
