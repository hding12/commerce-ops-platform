import { useEffect, useRef, useState, type FormEvent } from "react";
import { apiRequest, ApiError } from "../../shared/api/client";
import { secureMutationKey } from "../../shared/api/secureMutationKey";
import "./grants.css";

const api = "/api/v1/admin/authorizations";
type Grant = {
  grant_id: string; name: string; owner: string; scopes: string[];
  expires: number; revoked: number | null;
};
type Overview = {
  owners: { name: string; level: number }[];
  groups: { label: string; options: { scope: string; label: string; level: number }[] }[];
  grants: Grant[];
};
// 旧授权仍逐项显示。仅在服务端提供统一查询时收起旧选项。
const legacyProductReads = new Set([
  "catalog.read", "product.structure.read", "product.packaging.read", "product.facts.read",
]);
type Action = "create" | Grant;

function GrantDialog({ action, data, close, saved }: {
  action: Action; data: Overview; close: () => void; saved: (grant: Grant) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [owner, setOwner] = useState("");
  const [scopes, setScopes] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [token, setToken] = useState("");
  const [copied, setCopied] = useState(false);
  const [uncertain, setUncertain] = useState(false);
  const v2 = data.groups.some(g => g.options.some(o => o.scope === "product.read.v2"));
  const business = data.groups.find(g => g.label === "商品经营")?.options ?? [];
  const storeScopes = business.filter(o => !["product.stock.read", "product.cost.read"].includes(o.scope));
  const needsStore = storeScopes.some(o => scopes.includes(o.scope));
  const missingStore = needsStore && !scopes.some(s => s.startsWith("product.shop:"));
  function toggle(scope: string, checked: boolean) {
    const next = checked ? [...scopes, scope] : scopes.filter(s => s !== scope);
    if (!next.includes("product.read.v2")) {
      setScopes(next.filter(s => !business.some(o => o.scope === s) && !s.startsWith("product.shop:")));
    } else {
      const keep = storeScopes.some(o => next.includes(o.scope));
      setScopes(next.filter(s => keep || !s.startsWith("product.shop:")));
    }
  }
  const level = data.owners.find(item => item.name === owner)?.level ?? -1;
  useEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || uncertain || token) return;
    const form = new FormData(event.currentTarget);
    setBusy(true);
    setError("");
    try {
      const options = { method: "POST" as const, idempotencyKey: secureMutationKey() };
      if (action === "create") {
        const body = { name: String(form.get("name")).trim(), owner, days: Number(form.get("days")), scopes };
        const { data: result } = await apiRequest<{data: {grant: Grant; token: string}}>(api, { ...options, body });
        saved(result.grant);
        setToken(result.token);
      } else {
        const result = await apiRequest<{data: Grant}>(api + "/" + action.grant_id + "/revoke", options);
        saved(result.data);
        close();
      }
    } catch (e) {
      if (e instanceof ApiError && e.status && e.status < 500 && e.status !== 409) {
        setError(e.message);
      } else {
        setUncertain(true);
        setError("操作结果待核实，请刷新列表。若未收到凭证，请先撤销该授权。");
      }
    } finally {
      setBusy(false);
    }
  }

  return <dialog className="grant-dialog" ref={dialog} aria-labelledby="grant-title"
    onCancel={event => { event.preventDefault(); if (!busy && !uncertain) close(); }}>
    {token ? <>
      <h2 id="grant-title">授权已创建</h2>
      <p>凭证仅显示一次，请复制并安全保存。</p>
      <textarea aria-label="应用凭证" readOnly value={token} onFocus={e => e.target.select()} />
      <div className="grant-actions">
        <button onClick={close}>完成</button>
        <button className="button-primary" onClick={async () => {
          try { await navigator.clipboard.writeText(token); setCopied(true); setError(""); }
          catch { dialog.current?.querySelector("textarea")?.focus(); setError("请手动复制已选中的凭证。"); }
        }}>{copied ? "已复制" : "复制凭证"}</button>
      </div>
    </> : <form onSubmit={submit}>
      {action === "create" ? <>
        <h2 id="grant-title">新建授权</h2>
        <fieldset disabled={busy || uncertain}>
          <label>应用名称<input name="name" required maxLength={64} pattern="[\p{L}\p{N}_][\p{L}\p{N}_ .\-]*" title="请用文字、数字或下划线开头，可含空格、点和横线" /></label>
          <div className="grant-pair">
            <label>所属用户<select required value={owner} onChange={e => { setOwner(e.target.value); setScopes([]); }}>
              <option value="">选择用户</option>
              {data.owners.map(item => <option key={item.name}>{item.name}</option>)}
            </select></label>
            <label>有效期限<select name="days" defaultValue="30">
              {[7, 30, 90, 180, 365].map(days => <option key={days} value={days}>{days} 天</option>)}
            </select></label>
          </div>
          <div>业务权限{scopes.length > 0 && <small>已选 {scopes.length} 项</small>}</div>
          {!owner ? <span className="grant-muted">请先选择所属用户</span> : <div className="grant-groups">
            {data.groups.map(group => {
              if (group.label === "商品经营" && !scopes.includes("product.read.v2")) return null;
              if (group.label === "授权店铺" && !needsStore) return null;
              const available = group.options.filter(o => o.level <= level &&
                !(v2 && ["product.read", "product.source.read"].includes(o.scope)));
              const unified = available.some(o => ["product.read", "product.read.v2"].includes(o.scope));
              const options = available.filter(o => !unified || !legacyProductReads.has(o.scope));
              const count = options.filter(o => scopes.includes(o.scope)).length;
              return options.length > 0 && <details key={group.label} name="scope-group">
                <summary>{group.label}{count > 0 && <small>已选 {count} 项</small>}</summary>
                <div>{options.map(o => <label key={o.scope}>
                  <input type="checkbox" checked={scopes.includes(o.scope)} onChange={e =>
                    toggle(o.scope, e.target.checked)} />
                  {o.label}
                </label>)}</div>
              </details>;
            })}
          </div>}
          {missingStore && <small>请选择至少一家授权店铺</small>}
        </fieldset>
      </> : <>
        <h2 id="grant-title">撤销「{action.name}」的授权？</h2>
        <p>所属用户为 {action.owner}。撤销后，此授权立即失效。</p>
      </>}
      <div className="grant-actions">
        {uncertain ? <button type="button" onClick={() => location.reload()}>刷新列表</button> : <>
          <button type="button" disabled={busy} onClick={close}>取消</button>
          <button className={action === "create" ? "button-primary" : "grant-confirm"}
            disabled={busy || (action === "create" && (!scopes.length || missingStore))}>
            {busy ? "处理中…" : action === "create" ? "创建授权" : "确认撤销"}
          </button>
        </>}
      </div>
    </form>}
    {error && <p role="alert">{error}</p>}
  </dialog>;
}

export default function GrantPage() {
  const [now, setNow] = useState(() => Date.now());
  const [data, setData] = useState<Overview>();
  const [error, setError] = useState("");
  const [action, setAction] = useState<Action>();
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 30000);
    const controller = new AbortController();
    apiRequest<{data: Overview}>(api, {signal: controller.signal}).then(result => setData(result.data))
      .catch(e => { if (!controller.signal.aborted) setError(e.message); });
    return () => { controller.abort(); window.clearInterval(timer); };
  }, []);
  const labels = new Map(data?.groups.flatMap(g => g.options.map(o => [o.scope, o.label] as const)));
  return <main className="shell main grant-page" id="main" tabIndex={-1}>
    <div className="grant-head"><h1>应用授权</h1>
      <button className="button-primary" disabled={!data} onClick={() => setAction("create")}>新建授权</button>
    </div>
    {error ? <p role="alert">{error}</p> : !data ? <p role="status">正在加载…</p> :
      !data.grants.length ? <div className="grant-empty">暂无应用授权</div> :
      <div className="grant-list"><table>
        <thead><tr>{["应用名称","所属用户","业务权限","到期时间","状态","操作"].map(h => <th key={h}>{h}</th>)}</tr></thead>
        <tbody>{data.grants.map(grant => {
          const state = grant.revoked !== null ? "已撤销" : grant.expires * 1000 <= now ? "已到期" : "有效";
          const permissions = grant.scopes.map(s => labels.get(s) ?? s);
          return <tr key={grant.grant_id}>
            <th scope="row">{grant.name}</th><td>{grant.owner}</td>
            <td>{permissions.length <= 3 ? permissions.join("、") :
              <details><summary>{permissions.length} 项权限</summary>{permissions.join("、")}</details>}</td>
            <td>{new Date(grant.expires * 1000).toLocaleString("zh-CN", {dateStyle:"medium", timeStyle:"short"})}</td>
            <td><span className={state === "有效" ? "grant-active" : "grant-muted"}>{state}</span></td>
            <td>{state === "有效" && <button className="grant-revoke" onClick={() => setAction(grant)}>撤销</button>}</td>
          </tr>;
        })}</tbody>
      </table></div>}
    {data && action && <GrantDialog action={action} data={data} close={() => setAction(undefined)}
      saved={grant => setData({...data, grants: action === "create" ? [grant, ...data.grants] : data.grants.map(g => g.grant_id === grant.grant_id ? grant : g)})} />}
  </main>;
}
