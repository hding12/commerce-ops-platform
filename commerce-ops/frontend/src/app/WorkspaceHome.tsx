import { Link } from "react-router-dom";
import { readWorkspaceCapabilities, visibleWorkspaceLinks, workspaceIdentity, type WorkspaceCapabilities, type WorkspaceLink } from "./WorkspaceNavigation";

const GROUP_ORDER: WorkspaceLink["group"][] = ["商品", "渠道", "经营"];

export function WorkspaceHome({ capabilities = readWorkspaceCapabilities() }: { capabilities?: WorkspaceCapabilities }) {
  const identity = workspaceIdentity();
  const links = visibleWorkspaceLinks(capabilities, identity.role);
  const grouped = GROUP_ORDER.map((group) => ({ group, links: links.filter((item) => item.group === group && item.to !== "/products") }))
    .filter((section) => section.links.length > 0);

  return <main className="workspace-home" id="main" tabIndex={-1}>
    <section className="workspace-home__intro" aria-labelledby="workspace-home-title">
      <p className="workspace-home__eyebrow">COMMERCE OPS · 工作入口</p>
      <h1 id="workspace-home-title">商品运营工作台</h1>
      <p>{capabilities.catalog ? "从商品库查找商品，再进入资料、商品结构、图片、库存或渠道链接。" : "商品目录尚未装配，商品库入口暂不可用。其他已装配模块仍可从下方进入。"}</p>
      {identity.actor && <p className="workspace-home__identity">当前用户：<strong>{identity.actor}</strong><span>{identity.roleLabel}</span></p>}
      {!identity.role ? <p className="workspace-home__locked" role="alert">无法确认当前身份。请重新登录后再进入业务页面。</p>
        : capabilities.catalog ? <Link className="workspace-home__primary" to="/products">打开商品库<span aria-hidden="true">→</span></Link>
          : <p className="workspace-home__unavailable" role="status">商品目录尚未装配，暂时无法进入商品库。</p>}
    </section>

    {identity.role && <div className="workspace-home__groups">
      {grouped.map(({ group, links: groupLinks }) => <section className="workspace-home__group" key={group} aria-labelledby={`workspace-group-${group}`}>
        <header><p className="workspace-home__group-index">{group}</p><h2 id={`workspace-group-${group}`}>{group === "商品" ? "商品处理" : group === "渠道" ? "渠道运营" : "经营分析"}</h2></header>
        <ul>
          {groupLinks.map((item) => <li key={item.to}>
            <Link to={item.to}>
              <span className="workspace-home__link-title">{item.label}<span aria-hidden="true">↗</span></span>
              <span className="workspace-home__link-description">{item.description}</span>
            </Link>
          </li>)}
        </ul>
      </section>)}
    </div>}
    <p className="workspace-home__footnote">页面操作按当前身份和模块权限提供。</p>
  </main>;
}
