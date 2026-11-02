import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { apiRequest } from "../../shared/api/client";

type Account = { channel_account_key: string; channel: string; display_name: string; status: string };
type Response = { data: { accounts: Account[] } };

export function ChannelOverviewPage() {
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const load = useCallback(async (signal: AbortSignal) => {
    setLoading(true); setError("");
    try {
      const result = await apiRequest<Response>("/api/v1/channel/accounts", { signal });
      if (!signal.aborted) setAccounts(result.data.accounts);
    } catch (cause) {
      if (!signal.aborted) setError(cause instanceof Error ? cause.message : "账号目录读取失败，请重试。");
    } finally { if (!signal.aborted) setLoading(false); }
  }, []);
  useEffect(() => { const controller = new AbortController(); void load(controller.signal); return () => controller.abort(); }, [attempt, load]);
  return <main className="shell main" id="main" tabIndex={-1}>
    <header className="page-head"><span className="status status-preview">本地目录</span><h1>渠道总览</h1><p>仅显示本地已配置的渠道账号目录；此页面不会执行实时渠道检查。</p></header>
    {loading && <p role="status">正在读取本地账号目录…</p>}
    {error && <section className="card"><p role="alert">账号目录读取失败：{error}</p><button type="button" onClick={() => setAttempt((value) => value + 1)}>重试</button></section>}
    {!loading && !error && accounts.length === 0 && <section className="card"><p>暂无已配置的渠道账号。</p></section>}
    {!loading && !error && accounts.length > 0 && <section className="card" aria-label="渠道账号目录"><ul>{accounts.map((account) => <li key={account.channel_account_key}>
      <h2><Link to={`/channel/accounts/${encodeURIComponent(account.channel_account_key)}`}>{account.display_name}</Link></h2>
      <p>账号键：<code>{account.channel_account_key}</code></p><p>渠道：{account.channel} · 状态：{account.status}</p>
    </li>)}</ul></section>}
  </main>;
}
