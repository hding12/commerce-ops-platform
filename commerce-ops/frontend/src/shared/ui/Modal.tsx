import { useEffect, useRef } from "react";
import type { ReactNode } from "react";

/** Native modal supplies focus containment, inert background and Escape handling. */
export function Modal({ children, label, className, onClose }: {
  children: ReactNode; label: string; className?: string; onClose: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = ref.current;
    const trigger = document.activeElement;
    node?.showModal();
    return () => {
      node?.close();
      // WebKit may keep the background inert until the removed dialog is painted.
      requestAnimationFrame(() => {
        if (trigger instanceof HTMLElement && trigger.isConnected && !document.querySelector("dialog[open]")) trigger.focus({ preventScroll: true });
      });
    };
  }, []);
  return <dialog ref={ref} className={className} aria-label={label} onCancel={(event) => { event.preventDefault(); onClose(); }}>
    {children}
  </dialog>;
}
