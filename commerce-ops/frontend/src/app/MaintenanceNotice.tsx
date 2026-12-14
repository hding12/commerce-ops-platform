import { useEffect, useState } from "react";

export function MaintenanceNotice() {
  const [elapsed, setElapsed] = useState<number | null>(null);
  useEffect(() => {
    if (location.protocol !== "https:") return;
    let start: number | null = null;
    let timer: number | undefined;
    let tick: number | undefined;
    let pending = false;
    let disposed = false;
    async function check() {
      if (pending || disposed || document.hidden) return;
      pending = true;
      window.clearTimeout(timer);
      try {
        const response = await fetch("/_ops/maintenance", {
          cache: "no-store", credentials: "omit", redirect: "error", signal: AbortSignal.timeout(4000),
        });
        if (disposed) return;
        if (response.status === 204) {
          start = null;
          window.clearInterval(tick);
          setElapsed(null);
        } else if (response.ok) {
          const data = await response.json();
          const now = Date.parse(response.headers.get("Date") ?? "");
          if (disposed || !Number.isSafeInteger(data?.start) || !Number.isFinite(now)) return;
          start = performance.now() - Math.max(0, now - data.start * 1000);
          const update = () => {
            if (start !== null) setElapsed(Math.floor((performance.now() - start) / 1000));
          };
          window.clearInterval(tick);
          update();
          tick = window.setInterval(update, 1000);
        }
      } catch {
        // Losing connectivity does not prove maintenance has ended.
      } finally {
        pending = false;
        if (!disposed) timer = window.setTimeout(check, start === null ? 15000 : 5000);
      }
    }
    timer = window.setTimeout(check, 1500);
    document.addEventListener("visibilitychange", check);
    return () => {
      disposed = true;
      window.clearTimeout(timer);
      window.clearInterval(tick);
      document.removeEventListener("visibilitychange", check);
    };
  }, []);
  if (elapsed === null) return null;
  const duration = [Math.floor(elapsed / 60), elapsed % 60].map(n => String(n).padStart(2, "0")).join(":");
  return <aside style={{position:"fixed", bottom:16, left:"50%", transform:"translateX(-50%)",
    zIndex:10000, background:"#113d42", color:"white", padding:"10px 18px", borderRadius:8,
    pointerEvents:"none", width:"max-content", maxWidth:"90vw", fontVariantNumeric:"tabular-nums"}}>
    <span role="status">系统维护中，请暂缓提交</span> · <span role="timer">{duration}</span>
  </aside>;
}
