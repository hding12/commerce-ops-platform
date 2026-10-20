import { Link, Route, Routes } from "react-router-dom";

function PreviewHome() {
  const actor = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim();
  const role = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim();

  return (
    <main className="shell main" id="main" tabIndex={-1}>
      <header className="page-head">
        <span className="status status-preview">开发预览</span>
        <h1>React 前端工程基础</h1>
        <p>基础框架已加载。此预览不读取或展示商品、店铺及其他业务数据。</p>
      </header>
      <section className="card status-card" aria-labelledby="runtime-title">
        <h2 className="h-card" id="runtime-title">当前运行状态</h2>
        <dl className="runtime-list">
          <div><dt>页面来源</dt><dd>独立 Vite 开发入口</dd></div>
          <div><dt>业务 API</dt><dd>尚未接入，本页面不会发出业务请求</dd></div>
          <div><dt>服务端身份</dt><dd>{actor || "开发环境未提供"}</dd></div>
          <div><dt>角色</dt><dd>{role || "开发环境未提供"}</dd></div>
        </dl>
      </section>
      <p className="muted preview-note">此目录仅提供 React 源码与静态构建产物，尚未接入任何生产页面或路由。</p>
    </main>
  );
}

function NotFound() {
  return (
    <main className="shell main" id="main" tabIndex={-1}>
      <section className="card">
        <h1>开发预览路由不存在</h1>
        <Link to="/">返回预览首页</Link>
      </section>
    </main>
  );
}

export function App() {
  return (
    <>
      <a className="skip-link" href="#main">跳到主内容</a>
      <header className="site-header">
        <div className="shell header-content">
          <span className="brand">商品运营平台</span>
          <span className="badge badge-neutral">React 开发预览</span>
        </div>
      </header>
      <Routes>
        <Route path="/" element={<PreviewHome />} />
        <Route path="*" element={<NotFound />} />
      </Routes>
      <footer className="site-footer"><div className="shell">Commerce Ops Platform · 开发预览</div></footer>
    </>
  );
}
