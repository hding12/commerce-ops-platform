import {useEffect,useRef} from "react";
import {skuKey,type Listing} from "./model";
import type {useLiveStatus} from "./saleStatus";
export function Status({list,live,expand}:{list:Listing[];live:ReturnType<typeof useLiveStatus>;expand?:()=>void}){
  const ref=useRef<HTMLDivElement>(null);
  const identity=JSON.stringify(list.map(skuKey));
  const {source,reload,enqueue,states}=live;
  useEffect(()=>{
    const ids=new Set<string>(JSON.parse(identity));
    const load=()=>enqueue.current(source.filter(l=>ids.has(skuKey(l))));
    if(!ref.current||typeof IntersectionObserver==="undefined"){queueMicrotask(load);return;}
    const observer=new IntersectionObserver(entries=>{
      if(entries.some(e=>e.isIntersecting)){load();observer.disconnect();}
    },{rootMargin:"100px 0px"});
    observer.observe(ref.current);
    return ()=>observer.disconnect();
  },[identity,source,reload,enqueue]);
  const counts=new Map<string,number>();
  for(const l of list){
    const value=states[skuKey(l)]??"读取中";
    counts.set(value,(counts.get(value)??0)+1);
  }
  const badges=Array.from(counts,([label,count])=><span key={label} data-sale={label}>{label}{counts.size>1?" "+count:""}</span>);
  return <div className="pp-sale" ref={ref}>{expand&&list.length>1?<button onClick={expand} title="展开查看店铺和尺码">{badges}</button>:badges}</div>;
}
