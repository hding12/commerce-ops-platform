import { useEffect, useId, useRef, useState } from "react";
import { z } from "zod";
import { apiRequest } from "../../shared/api/client";

const nodeSchema = z.object({ category_id: z.string().min(1), name: z.string().min(1) });
const currentSchema = nodeSchema.extend({
  path_from_root: z.array(z.object({ id: z.string().min(1), name: z.string().min(1) })).min(1),
  is_selectable: z.boolean(),
});
const treeSchema = z.object({ data: z.object({
  site_id: z.string().min(1), current_category: currentSchema.nullable(),
  children: z.array(nodeSchema), retrieved_at: z.string().min(1),
}) });
type Tree = z.infer<typeof treeSchema>["data"];
type Choice = z.infer<typeof currentSchema> & { path_status: "verified" };
interface Props { account: string; disabled?: boolean; onChoose: (category: Choice) => void }

// Remount on account changes, so old responses and visible selections cannot cross accounts.
export function MercadoCategoryBrowser(props: Props) {
  return <BrowserPanel key={props.account} {...props} />;
}

function BrowserPanel({ account, disabled = false, onChoose }: Props) {
  const panelId = useId();
  const [open, setOpen] = useState(false);
  const [tree, setTree] = useState<Tree | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [requestedId, setRequestedId] = useState<string | null>(null);
  const request = useRef<{ seq: number; controller?: AbortController }>({ seq: 0 });
  useEffect(() => () => { request.current.seq += 1; request.current.controller?.abort(); }, []);

  async function browse(categoryId: string | null) {
    if (disabled || !account) return;
    request.current.controller?.abort();
    const controller = new AbortController();
    const seq = ++request.current.seq;
    request.current.controller = controller;
    setRequestedId(categoryId); setTree(null); setError(""); setLoading(true);
    const query = new URLSearchParams({ channel_account_key: account });
    if (categoryId) query.set("category_id", categoryId);
    try {
      const result = await apiRequest(`/api/v1/channel/mercado/categories/tree?${query}`, { schema: treeSchema, signal: controller.signal });
      if (controller.signal.aborted || seq !== request.current.seq) return;
      const data = result.data;
      if ((data.current_category?.category_id ?? null) !== categoryId) throw new Error("类目返回结果与当前路径不一致，请重试。");
      setTree(data);
    } catch (err: unknown) {
      if (!controller.signal.aborted && seq === request.current.seq) setError(err instanceof Error ? err.message : "类目读取失败，请重试。");
    } finally {
      if (!controller.signal.aborted && seq === request.current.seq) setLoading(false);
    }
  }
  const current = tree?.current_category;
  return <div>
    <button type="button" aria-expanded={open} aria-controls={panelId} disabled={disabled || !account}
      onClick={() => { setOpen(!open); if (!open && !tree && !loading) void browse(null); }}>按类目路径选择</button>
    {open && <div id={panelId} className="publish-category-paris" role="region" aria-label="ML 官方类目路径">
      <p className="publish-category-note">逐级浏览官方类目；浏览不会改变当前草稿，核对后再采用。</p>
      <nav className="publish-category-search" aria-label="类目路径">
        <button type="button" disabled={disabled || loading} onClick={() => void browse(null)}>全部类目</button>
        {current?.path_from_root.map((part) => <button type="button" key={part.id}
          aria-current={part.id === current.category_id ? "location" : undefined}
          disabled={disabled || loading || part.id === current.category_id}
          aria-label={`返回 ${part.name}`} onClick={() => void browse(part.id)}>{part.name}</button>)}
      </nav>
      {loading && <p role="status">正在读取官方类目…</p>}
      {error && <><p role="alert" className="publish-category-error">{error}</p><button type="button" disabled={disabled} onClick={() => void browse(requestedId)}>重试类目查询</button></>}
      {tree && <>
        {current && <p className="publish-category-path">{current.path_from_root.map((part) => part.name).join(" › ")} · {current.category_id}</p>}
        {tree.children.length > 0 ? <div className="publish-category-options"><ul aria-label="下级类目">{tree.children.map((child) =>
          <li key={child.category_id}><button type="button" disabled={disabled} aria-label={`浏览 ${child.name}`} onClick={() => void browse(child.category_id)}><strong>{child.name}</strong><small>{child.category_id}</small></button></li>)}</ul></div>
          : current?.is_selectable ? <button type="button" className="button-primary" disabled={disabled} onClick={() => onChoose({ ...current, path_status: "verified" })}>使用此类目</button>
          : <p role="status">{current ? "此类目暂不可用于发布，请返回上级选择其他类目。" : "此站点暂未返回类目，请稍后重试。"}</p>}
        <small className="publish-category-state">官方查询时间：{tree.retrieved_at}</small>
      </>}
    </div>}
  </div>;
}
