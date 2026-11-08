import { useCallback, useId, useLayoutEffect, useRef, type KeyboardEvent } from "react";

export function useTabListKeyboard<T extends string>(values: readonly T[], selected: T, onSelect: (value: T) => void, keepPendingFocus = false) {
  const tabListId = useId();
  const pendingFocus = useRef<{ value: T; origin: HTMLElement } | null>(null);

  const onKeyDown = useCallback((event: KeyboardEvent<HTMLElement>) => {
    if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
    const tabList = event.currentTarget;
    const target = event.target instanceof HTMLElement ? event.target.closest<HTMLElement>("[role=tab][data-tab-value]") : null;
    if (!target || target.closest("[role=tablist]") !== tabList) return;
    event.preventDefault();
    const index = values.indexOf(target.dataset.tabValue as T);
    if (index < 0) return;
    const next = event.key === "Home" ? 0 : event.key === "End" ? values.length - 1 : (index + (["ArrowRight", "ArrowDown"].includes(event.key) ? 1 : -1) + values.length) % values.length;
    const value = values[next];
    if (!value) return;
    pendingFocus.current = { value, origin: target };
    onSelect(value);
  }, [onSelect, values]);

  useLayoutEffect(() => {
    const pending = pendingFocus.current;
    if (!pending) return;
    const active = document.activeElement;
    if (active !== pending.origin && active !== document.body) {
      pendingFocus.current = null;
      return;
    }
    if (selected !== pending.value) {
      if (!keepPendingFocus) pendingFocus.current = null;
      return;
    }
    const tabList = document.getElementById(tabListId);
    const nextTab = tabList && [...tabList.querySelectorAll<HTMLElement>("[role=tab][data-tab-value]")].find((tab) => tab.dataset.tabValue === pending.value);
    if (nextTab) {
      pendingFocus.current = null;
      nextTab.focus();
    } else if (!keepPendingFocus) {
      pendingFocus.current = null;
    }
  });

  return { onKeyDown, tabListId, tabIndex: (value: T) => selected === value ? 0 : -1 };
}
