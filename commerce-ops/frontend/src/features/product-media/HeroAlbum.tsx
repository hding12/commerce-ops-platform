import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { matchesStyle, styleShopRecords, type Album, type AlbumRow, type Photo } from "./heroAlbumModel";
import type { HeroVersion } from "./productMediaDomain";
import type { useHeroShopUsage } from "./useHeroShopUsage";
import "./heroAlbum.css";

type Usage = ReturnType<typeof useHeroShopUsage>;
type Props = {
  album: Album;
  version?: HeroVersion;
  imageUrl: (sha: string) => string;
  onVersion: (id: string) => void;
  onClone?: (source: HeroVersion, variantId: string) => void;
  usage: Usage;
};

const batchName = (i: number) => i === 0 ? "首批" : "第 " + (i+1) + " 批";
function Search({value, onChange}: {value:string; onChange:(s:string)=>void}) {
  return <label className="ha-search">
    <svg aria-hidden="true" width="17" height="17" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.7"><circle cx="8" cy="8" r="5.8"/><path d="m12.3 12.3 5.3 5.3"/></svg>
    <input type="search" value={value} onChange={e=>onChange(e.target.value)} aria-label="搜索款式、颜色或 SKU" placeholder="款式、颜色或 SKU" />
  </label>;
}

function Picture({src, alt, lazy}: {src:string; alt:string; lazy?:boolean}) {
  const [failed, setFailed] = useState("");
  return src === failed ? <span className="ha-failed">图片读取失败</span>
    : <img src={src} alt={alt} loading={lazy?"lazy":"eager"} decoding="async" onError={()=>setFailed(src)} />;
}

function ShopRecords({row,photo,usage}: {row:AlbumRow; photo?:Photo; usage:Usage}) {
  if (usage.error) return <p role="status">{usage.error} <button type="button" onClick={usage.retry}>重试店铺查询</button></p>;
  if (!usage.index) return <p role="status">正在读取店铺记录…</p>;
  const shops = styleShopRecords(row, photo, usage.index);
  if (!shops.some(shop => shop.records.length)) return <p>没有匹配到此款的店铺记录</p>;
  return <div className="ha-shops">{shops.map(({account,records}) => {
    const labels = [...new Set(records.map(record => record.label))];
    const name = account.display_name || account.channel_account_key;
    if (!records.length) return <p key={account.channel_account_key}>{name} · 暂无匹配记录</p>;
    return <details key={account.channel_account_key}>
      <summary><b>{name}</b><small>{records.length} 条</small>
        <span data-same={records.every(r=>r.same)}>{labels.length === 1 ? labels[0] : "记录不一致"}</span>
      </summary>
      {records.map(({listing,label,version,verifiedAt})=><div key={listing.listing_key}>
        <Link to={"/channel/listings/"+encodeURIComponent(account.channel_account_key)+"/"+encodeURIComponent(listing.listing_key)}>{listing.external_listing_id || "查看刊登"}</Link>
        <span>{[version?.version_name, label, verifiedAt && new Date(verifiedAt).toLocaleString("zh-CN")].filter(Boolean).join(" · ")}</span>
      </div>)}
    </details>;
  })}</div>;
}

function StyleDetails({row, photo, imageUrl, onVersion, onClone, usage, album}: Props & {row:AlbumRow; photo?:Photo}) {
  const [selectedHash,setSelectedHash] = useState<string>();
  const hash = selectedHash ?? photo?.hashes[0];
  const newestFirst = row.photos.slice().reverse();
  const images = [...new Set(newestFirst.flatMap(p=>p.hashes))];
  const viewed = hash && !photo?.hashes.includes(hash)
    ? newestFirst.find(p=>p.hashes.includes(hash)) : photo;
  const editable = viewed?.version ?? album.latest;
  return <div className="ha-detail">
    <div className="ha-photo">
      {hash ? <Picture src={imageUrl(hash)} alt={row.title}/> : <span>尚无定稿主图</span>}
      {images.length>1 && <div className="ha-history">{images.map((sha,i)=>
        <button type="button" key={sha} aria-pressed={sha===hash} onClick={()=>setSelectedHash(sha)} aria-label={"查看图片 "+(i+1)}>
          <Picture src={imageUrl(sha)+"?rendition=thumbnail"} alt=""/>
        </button>)}</div>}
    </div>
    <div className="ha-facts">
      <h2 id="ha-style-title">{row.title}</h2>
      {row.members.length === 1 ? <code>{row.variant.internal_sku || row.variant.variant_key}</code>
        : <details><summary>{row.members.length} 个尺码 · 查看 SKU</summary>
          {row.members.map(({variant},i)=><div key={variant.variant_id}>{variant.dimensions.size} · {variant.internal_sku || variant.variant_key}
            {viewed && (viewed.bySize[i] ? viewed.bySize[i]===hash ? " · 同图" : " · 其他图" : " · 未配图")}</div>)}</details>}
      {!!row.photos.length && <><h3>收录版本</h3>
        {newestFirst.map(p=><button className="ha-source" type="button" key={p.version.hero_version_id}
          onClick={()=>onVersion(p.version.hero_version_id)}>
          <span>{p.version.version_name}</span><small>{hash && p.hashes.includes(hash) ? p === viewed ? "当前查看" : "同图" : "其他图"} ›</small>
        </button>)}</>}
      <h3>店铺记录{viewed && <small>与「{viewed.version.version_name}」比较</small>}</h3>
      <ShopRecords row={row} photo={viewed} usage={usage}/>
      {editable && onClone && <button type="button" className="pm-primary ha-edit" onClick={()=>onClone(editable,row.variant.variant_id)}>
        {viewed ? "复制为草稿并改图" : "沿用最新定稿并补图"}
      </button>}
    </div>
  </div>;
}

function StyleDialog({rows, selected, onSelect, ...props}: Props & {
  rows: {row:AlbumRow; photo?:Photo}[]; selected:number; onSelect:(id:string | null)=>void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(()=>{
    const element = dialog.current!;
    if (element.showModal) element.showModal();
    else element.open = true;
    return ()=>element.close?.();
  },[]);
  const {row,photo}=rows[selected]!;
  function move(i:number) {
    const target=rows[i];
    if (target) {
      onSelect(target.row.id);
      if (dialog.current) dialog.current.scrollTop=0;
    }
  }
  return <dialog ref={dialog} className="ha-dialog" aria-labelledby="ha-style-title"
    onCancel={e=>{e.preventDefault();onSelect(null);}}
    onClick={e=>{if(e.target===e.currentTarget) onSelect(null);}}
    onKeyDown={e=>{if(e.key==="ArrowLeft")move(selected-1); if(e.key==="ArrowRight")move(selected+1);}}>
    <header><strong aria-live="polite">款式 {row.number}</strong>
      <button type="button" disabled={selected===0} onClick={()=>move(selected-1)} aria-label="上一款">‹</button>
      <span>{selected+1} / {rows.length}</span>
      <button type="button" disabled={selected+1===rows.length} onClick={()=>move(selected+1)} aria-label="下一款">›</button>
      <button type="button" aria-label="关闭款式详情" onClick={()=>onSelect(null)}>×</button>
    </header>
    <StyleDetails key={row.id} row={row} photo={photo} {...props}
      onVersion={id=>{onSelect(null);props.onVersion(id);}}
      onClone={props.onClone ? (source,id)=>{onSelect(null);props.onClone?.(source,id);} : undefined}/>
  </dialog>;
}

export function HeroAlbum(props: Props) {
  const {album,version,imageUrl,onVersion} = props;
  const [query,setQuery] = useState("");
  const [filter,setFilter] = useState("");
  const [selected,setSelected] = useState<string|null>(null);
  const sections = version
    ? (album.summaries.get(version.hero_version_id)?.counts ?? []).map(([label])=>({
        key:label,label,source:null,
        rows:album.rows.flatMap(row => {
          const photo=row.photos.find(p=>p.version===version && p.change===label);
          return photo ? [{row,photo}] : [];
        }),
      }))
    : [...album.batches, null].map((source,i)=>({
        key:source?.hero_version_id ?? "unbound", label:source?batchName(i):"尚无定稿", source,
        rows:album.rows.filter(row=>(row.photos[0]?.version ?? null)===source).map(row=>({row,photo:row.photos.at(-1)})),
      })).filter(section=>section.rows.length);
  const chosen = sections.some(s=>s.key===filter) ? filter : "";
  const visible = sections.filter(s=>!chosen || s.key===chosen).map(s=>({
    ...s,rows:s.rows.filter(({row})=>matchesStyle(row,query)),
  })).filter(s=>s.rows.length);
  const rows = visible.flatMap(s=>s.rows);
  const index = rows.findIndex(item=>item.row.id===selected);
  const total = sections.reduce((n,s)=>n+s.rows.length,0);
  return <section className="ha-board" aria-label="款式主图">
    <div className="ha-tools">
      <div className="ha-filters" role="group" aria-label={version?"与此前定稿比较":"按款式首次收录分批"}>
        <button type="button" aria-pressed={!chosen} onClick={()=>setFilter("")}>全部 <b>{total}</b></button>
        {sections.length>1 && sections.map(s=><button type="button" key={s.key} aria-pressed={chosen===s.key} onClick={()=>setFilter(s.key)}>{s.label} <b>{s.rows.length}</b></button>)}
      </div>
      <Search value={query} onChange={setQuery}/>
    </div>
    {!total ? <p className="pm-empty">暂无可展示的款式</p> : !rows.length && <p className="pm-empty" role="status">没有匹配的款式 <button type="button" onClick={()=>{setQuery("");setFilter("");}}>清除筛选</button></p>}
    {visible.map(section=><section key={section.key} className="ha-section">
      <header><h3>{section.label} <small>{section.rows.length} 款</small></h3>
        {section.source && <button type="button" onClick={()=>onVersion(section.source!.hero_version_id)}>
          <time dateTime={section.source.updated_at}>首次收录 · {new Date(section.source.updated_at).toLocaleDateString("zh-CN")}</time>
          <span>{section.source.version_name} ›</span>
        </button>}
      </header>
      <div className="ha-grid">{section.rows.map(({row,photo})=>{
        const warning = !photo ? "" : photo.hashes.length>1 ? "尺码图不同" :
          photo.bySize.includes(undefined) ? "部分缺图" : !version && photo.version!==album.latest ? "仅旧版收录" :
          !version && row.photos.some(p=>p.change==="换图") ? "换过图" : "";
        return <button key={row.id} type="button" className="ha-tile" aria-label={"查看主图 "+row.number+" "+row.title+" "+warning}
          title={row.title} onClick={()=>setSelected(row.id)}>
          <span className="ha-frame">{photo ? <Picture src={imageUrl(photo.hashes[0]!)+"?rendition=thumbnail"} alt="" lazy/> : "暂无定稿主图"}
            {warning && <small>{warning}</small>}
          </span>
          <span className="ha-label"><b>{row.number}</b><span>{row.title}</span></span>
        </button>;
      })}</div>
    </section>)}
    {index>=0 && <StyleDialog {...props} rows={rows} selected={index} onSelect={setSelected}/>}
  </section>;
}

export function DraftStyles({album, version, target, clearTarget, children}: {
  album:Album; version:HeroVersion; target:string | null; clearTarget:()=>void; children:(row:AlbumRow)=>ReactNode;
}) {
  const [query,setQuery] = useState("");
  const [missing,setMissing] = useState(false);
  const ids = new Set(version.bindings.map(binding=>binding.variant_id));
  const unbound = album.rows.filter(row=>row.members.some(m=>!ids.has(m.variant.variant_id)));
  const focused = target && album.rows.find(row=>row.members.some(m=>m.variant.variant_id===target));
  const visible = focused ? [focused] : (missing?unbound:album.rows).filter(row=>matchesStyle(row,query));
  return <>
    {focused ? <div className="ha-focus"><strong>编辑款式 {focused.number}</strong><button type="button" onClick={clearTarget}>显示全部款式</button></div> : <div className="ha-tools">
      <div className="ha-filters">
        <button type="button" aria-pressed={!missing} onClick={()=>setMissing(false)}>全部 {album.rows.length}</button>
        <button type="button" aria-pressed={missing} onClick={()=>setMissing(true)}>待配图 {unbound.length}</button>
      </div>
      <Search value={query} onChange={setQuery}/>
    </div>}
    {!visible.length && <p role="status">{missing&&!unbound.length?"所有款式已配图":"没有匹配的款式"}</p>}
    {visible.map(children)}
  </>;
}
