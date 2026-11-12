import { useEffect, useId, useRef, useState } from "react";
import { useBlocker } from "react-router-dom";
import "./unsavedChanges.css";
import { useModalFocus } from "./useModalFocus";

/** Protect both route transitions and page-local actions that replace a draft. */
export function useUnsavedChanges({ dirty, busy = false, uncertain = false, title }: {
  dirty: boolean; busy?: boolean; uncertain?: boolean; title: string;
}) {
  const [pendingAction, setPendingAction] = useState<(() => void) | null>(null);
  const blocker = useBlocker(({ currentLocation, nextLocation }) =>
    (dirty || busy) && currentLocation.pathname !== nextLocation.pathname);
  const ref = useRef<HTMLDialogElement>(null);
  const stayRef = useRef<HTMLButtonElement>(null);
  const id = useId();
  const open = Boolean(pendingAction) || blocker.state === "blocked";
  const stay = () => {
    setPendingAction(null);
    if (blocker.state === "blocked") blocker.reset();
  };
  useModalFocus(open, ref, stay);
  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (!open) { dialog.close(); return; }
    dialog.showModal(); stayRef.current?.focus();
    return () => { dialog.close(); };
  }, [open]);
  useEffect(() => {
    if (!dirty && !busy) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty, busy]);
  const proceed = () => {
    setPendingAction(null);
    if (blocker.state === "blocked") blocker.proceed();
    else pendingAction?.();
  };
  return {
    confirmDiscard: (action: () => void) => {
      if (dirty || busy) setPendingAction(() => action);
      else action();
    },
    dialog: <dialog ref={ref} className="unsaved-changes-dialog" aria-labelledby={`${id}-title`} aria-describedby={`${id}-description`}
      onCancel={event => { event.preventDefault(); stay(); }}>
      <h2 id={`${id}-title`}>{busy || uncertain ? "操作结果尚未确认" : title}</h2>
      <p id={`${id}-description`}>{busy || uncertain
        ? "已发送的请求不会取消或自动重发。继续后，未保存的输入将丢失；请返回核对操作结果。"
        : "已填写的内容尚未保存。放弃后，这些修改将丢失。"}</p>
      <div><button ref={stayRef} type="button" onClick={stay}>继续编辑</button>
        <button type="button" onClick={proceed}>{busy || uncertain ? "继续并稍后核对" : "放弃修改"}</button></div>
    </dialog>,
  };
}
