import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createBrowserRouter, RouterProvider } from "react-router-dom";
import { App } from "./App";
import { MaintenanceNotice } from "./MaintenanceNotice";
import { ErrorBoundary } from "./ErrorBoundary";
import "../shared/styles/theme.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: { retry: false, refetchOnWindowFocus: false },
    mutations: { retry: false },
  },
});

const injectedBase = document.querySelector<HTMLMetaElement>('meta[name="app-base"]')?.content.trim();
const basename = injectedBase === "/preview/react" ? injectedBase : "/";
export function createReactAppRouter(routerBasename: string = basename) {
  return createBrowserRouter([
    { path: "*", element: <ErrorBoundary><App /></ErrorBoundary> },
  ], { basename: routerBasename });
}
const rootElement = document.getElementById("root");

if (rootElement) {
  const router = createReactAppRouter();
  ReactDOM.createRoot(rootElement).render(
    <React.StrictMode>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
        <MaintenanceNotice />
      </QueryClientProvider>
    </React.StrictMode>,
  );
}
