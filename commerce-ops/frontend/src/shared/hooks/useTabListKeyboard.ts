import { useCallback, type KeyboardEvent } from "react";

export function useTabListKeyboard<T extends string>(values: readonly T[], selected: T, onSelect: (value: T) => void) {
  const onKeyDown = useCallback((event: KeyboardEvent<HTMLElement>) => {
    if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
    const target = event.target instanceof HTMLElement ? event.target.closest<HTMLElement>("[role=tab][data-tab-value]") : null;
    if (!target) return;
    event.preventDefault();
    const index = values.indexOf(target.dataset.tabValue as T);
    if (index < 0) return;
    const next = event.key === "Home" ? 0 : event.key === "End" ? values.length - 1 : (index + (["ArrowRight", "ArrowDown"].includes(event.key) ? 1 : -1) + values.length) % values.length;
    const value = values[next];
    if (!value) return;
    const tabList = event.currentTarget;
    onSelect(value);
    requestAnimationFrame(() => tabList.querySelector<HTMLElement>(`[role=tab][data-tab-value="${CSS.escape(value)}"]`)?.focus());
  }, [onSelect, values]);
  return { onKeyDown, tabIndex: (value: T) => selected === value ? 0 : -1 };
}
