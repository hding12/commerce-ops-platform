import { useCallback, useEffect, useId, useRef, type KeyboardEvent } from "react";

export function useTabListKeyboard<T extends string>(values: readonly T[], selected: T, onSelect: (value: T) => void) {
  const tabListId = useId();
  const focusObserver = useRef<MutationObserver | null>(null);
  useEffect(() => () => focusObserver.current?.disconnect(), []);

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
    focusObserver.current?.disconnect();
    focusObserver.current = null;
    onSelect(value);
    const focusSelected = () => {
      const currentTabList = document.getElementById(tabListId);
      const nextTab = currentTabList && [...currentTabList.querySelectorAll<HTMLElement>("[role=tab][data-tab-value]")].find((tab) => tab.dataset.tabValue === value);
      if (!nextTab) return false;
      nextTab.focus();
      return true;
    };
    requestAnimationFrame(() => {
      if (focusSelected()) return;
      const observer = new MutationObserver(() => {
        if (document.activeElement !== document.body || focusSelected()) {
          observer.disconnect();
          if (focusObserver.current === observer) focusObserver.current = null;
        }
      });
      focusObserver.current = observer;
      observer.observe(document.body, { childList: true, subtree: true });
      if (focusSelected()) {
        observer.disconnect();
        focusObserver.current = null;
      }
    });
  }, [onSelect, tabListId, values]);
  return { onKeyDown, tabListId, tabIndex: (value: T) => selected === value ? 0 : -1 };
}
