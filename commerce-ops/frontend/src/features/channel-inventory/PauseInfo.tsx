import { useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";

export function PauseInfo({manual = false, paris = false}: {manual?: boolean; paris?: boolean}) {
  const id = useId();
  const button = useRef<HTMLButtonElement>(null);
  const [point, setPoint] = useState<{left: number; top: number} | null>(null);
  const label = manual ? "手动暂停" : "缺货";
  const show = () => {
    const rect = button.current?.getBoundingClientRect();
    if (!rect) return;
    const width = Math.min(268, window.innerWidth - 24);
    const left = Math.max(12, Math.min(rect.left - width / 2, window.innerWidth - width - 12));
    setPoint({left, top: rect.bottom + 6});
  };
  const hide = () => setPoint(null);
  useEffect(() => {
    if (!point) return;
    const dismiss = (e: PointerEvent) => { if (!button.current?.contains(e.target as Node)) hide(); };
    const escape = (e: KeyboardEvent) => { if (e.key === "Escape") hide(); };
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("keydown", escape);
    window.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    return () => {
      document.removeEventListener("pointerdown", dismiss);
      document.removeEventListener("keydown", escape);
      window.removeEventListener("scroll", hide, true);
      window.removeEventListener("resize", hide);
    };
  }, [point]);
  return <>
    <button type="button" className="pci-info" aria-label={label+"说明"} ref={button}
      aria-describedby={point ? id : undefined} onMouseEnter={show} onMouseLeave={hide}
      onFocus={show} onBlur={hide} onClick={show}>ⓘ</button>
    {point && createPortal(<div id={id} role="tooltip" className="pci-tooltip"
      style={point.top + 120 > window.innerHeight ? {left:point.left,bottom:window.innerHeight-point.top+36} : point}>
      {paris ? "Paris 已启用这条刊登。当前规格库存为 0，需要补货。其他规格的库存独立计算。"
        : manual ? "卖家已暂停销售。即使还有库存或补了货，也不会自动开售。有库存后，点「恢复销售」才能重新开售。"
        : "库存为 0，美客多已自动暂停销售。把库存改为大于 0 的数量并保存，就会自动恢复销售。"}
    </div>, document.body)}
  </>;
}
