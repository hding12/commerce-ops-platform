import {useEffect, useRef, useState} from "react";

export type HeroJob = {
  file: File;
  heroId: string;
  group: string;
  variants: string[];
  optimize: boolean;
};
export type Transfer = {
  heroId: string;
  stage: "排队中" | "准备中" | "上传中" | "正在绑定" | "核对中" | "已上传并绑定。" | "失败";
  preview?: File;
  size: number;
  percent?: number;
  sha?: string;
  error?: string;
};

export function LocalThumb({file, alt}: {file: File; alt: string}) {
  const image = useRef<HTMLImageElement>(null);
  useEffect(() => {
    if (!image.current || !URL.createObjectURL) return;
    const url = URL.createObjectURL(file);
    image.current.src = url;
    return () => URL.revokeObjectURL(url);
  }, [file]);
  return <img ref={image} alt={alt} loading="lazy" />;
}

export function HeroTransfer({transfer, cancel}: {transfer: Transfer; cancel: () => void}) {
  const {stage, percent, preview, size, error} = transfer;
  const [seconds, setSeconds] = useState(0);
  const working = stage === "上传中" || stage === "正在绑定" || stage === "核对中";
  useEffect(() => {
    if (!working) return;
    const start = Date.now();
    const timer = setInterval(() => setSeconds(Math.floor((Date.now() - start) / 1000)), 1000);
    return () => clearInterval(timer);
  }, [working]);
  const sent = stage === "上传中" ? percent : undefined;
  return <div className="pm-transfer" role={error ? "alert" : "status"}>
    <span>{error ?? (sent === 100 ? "等待服务器确认" : stage)}</span>
    {sent !== undefined && sent < 100 && <strong>{sent}%</strong>}
    {working && seconds > 0 && <small>{seconds} 秒</small>}
    {preview && stage !== "排队中" && stage !== "准备中" && <small>
      {preview.size < size && <>{Math.ceil(size / 1024)} → </>}{Math.ceil(preview.size / 1024)} KB
    </small>}
    {stage === "排队中" && <button type="button" onClick={cancel}>取消排队</button>}
    {working && <progress aria-label="主图处理进度" max={100} value={sent === 100 ? undefined : sent}/>}
  </div>;
}
