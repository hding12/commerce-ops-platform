import type { ReactNode } from "react";

export function LoadingState({ children = "正在加载…" }: { children?: ReactNode }) {
  return <p role="status" aria-live="polite">{children}</p>;
}

export function ErrorState({ children = "暂时无法完成请求，请核对状态后再继续。" }: { children?: ReactNode }) {
  return <p className="state-error" role="alert">{children}</p>;
}

export function EmptyState({ children = "暂无内容。" }: { children?: ReactNode }) {
  return <p className="state-empty">{children}</p>;
}
