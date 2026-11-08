import { Link } from "react-router-dom";
import { readWorkspaceCapabilities, visibleWorkspaceLinks, workspaceIdentity, type WorkspaceCapabilities } from "./WorkspaceNavigation";

export function WorkspaceHome({ capabilities = readWorkspaceCapabilities() }: { capabilities?: WorkspaceCapabilities }) {
  const identity = workspaceIdentity();
  const links = visibleWorkspaceLinks(capabilities, identity.role);
  const homeLinks = links.filter((item) => !["/channel/size-grids", "/channel/content", "/channel/inventory", "/channel/costing"].includes(item.to));

  return <main className="workspace-home" id="main" tabIndex={-1}>
    <section className="workspace-home__intro" aria-labelledby="workspace-home-title">
      <h1 id="workspace-home-title">商品运营工作台</h1>
      {!identity.role ? <p className="workspace-home__locked" role="alert">无法确认当前身份。请重新登录后再进入业务页面。</p>
        : capabilities.catalog ? <Link className="workspace-home__primary" to="/products">打开商品库<span aria-hidden="true">→</span></Link>
          : <p className="workspace-home__unavailable" role="status">商品目录尚未装配，暂时无法进入商品库。</p>}
    </section>

    {identity.role && <nav className="workspace-home__links" aria-label="工作入口">
      {homeLinks.map((item) => <Link key={item.to} to={item.to}>{item.label}<span aria-hidden="true">↗</span></Link>)}
    </nav>}
  </main>;
}
