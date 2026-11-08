import { Link, useLocation } from "react-router-dom";
import "./workspaceNavigation.css";

// Route metadata is intentionally shared with the home component in this module.
/* eslint-disable react-refresh/only-export-components */

export type WorkspaceCapabilities = {
  catalog: boolean;
  intake: boolean;
  channel: boolean;
  sales: boolean;
  promotions: boolean;
  ads: boolean;
};

export type WorkspaceRole = "admin" | "publisher" | "editor" | "viewer";

export type WorkspaceLink = {
  label: string;
  to: string;
  group: "商品" | "渠道" | "经营";
  description: string;
  capability?: keyof WorkspaceCapabilities;
};

export const WORKSPACE_LINKS: WorkspaceLink[] = [
  { label: "商品库", to: "/products", group: "商品", description: "查找商品并进入资料、结构、图片、库存和渠道链接。", capability: "catalog" },
  { label: "商品入库", to: "/intake", group: "商品", description: "创建入库会话，人工审核并完成商品入库。", capability: "intake" },
  { label: "渠道账号", to: "/channel", group: "渠道", description: "查看渠道账号、计划与已关联商品。", capability: "channel" },
  { label: "尺码表", to: "/channel/size-grids", group: "渠道", description: "查询、查看和维护渠道尺码表。", capability: "channel" },
  { label: "已发布文案", to: "/channel/content", group: "渠道", description: "查看并维护已发布商品的文案。", capability: "channel" },
  { label: "渠道库存", to: "/channel/inventory", group: "渠道", description: "按店铺查看和调整渠道可售数量。", capability: "channel" },
  { label: "成本核算", to: "/channel/costing", group: "渠道", description: "查看已关联商品的渠道成本估算。", capability: "channel" },
  { label: "销售", to: "/sales", group: "经营", description: "查看配货、订单与售后信息。", capability: "sales" },
  { label: "活动", to: "/promotions", group: "经营", description: "查看活动资格并处理活动计划。", capability: "promotions" },
  { label: "广告", to: "/ads", group: "经营", description: "查看广告表现、趋势并导出分析。", capability: "ads" },
];

const ROLE_LABELS: Record<WorkspaceRole, string> = {
  admin: "管理员",
  publisher: "发布者",
  editor: "编辑者",
  viewer: "查看者",
};

export function workspaceIdentity() {
  const roleValue = document.querySelector<HTMLMetaElement>('meta[name="app-role"]')?.content.trim().toLowerCase() ?? "";
  const knownRoles: WorkspaceRole[] = ["admin", "publisher", "editor", "viewer"];
  const actor = document.querySelector<HTMLMetaElement>('meta[name="app-actor"]')?.content.trim() ?? "";
  const knownRole = knownRoles.find((candidate) => candidate === roleValue) ?? null;
  const role = actor && knownRole ? knownRole : null;
  return { actor, role, roleLabel: role ? ROLE_LABELS[role] : "身份未确认" };
}

export function readWorkspaceCapabilities(): WorkspaceCapabilities {
  const enabled = (name: string) => document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content.trim() === "1";
  return {
    catalog: enabled("app-catalog-enabled"),
    intake: enabled("app-intake-enabled"),
    channel: enabled("app-channel-enabled"),
    sales: enabled("app-sales-enabled"),
    promotions: enabled("app-promotions-enabled"),
    ads: enabled("app-ads-enabled"),
  };
}

export function visibleWorkspaceLinks(capabilities: WorkspaceCapabilities, role: WorkspaceRole | null) {
  if (!role) return [];
  return WORKSPACE_LINKS.filter((item) => {
    if (item.capability && !capabilities[item.capability]) return false;
    if (item.to === "/sales" && role === "viewer") return false;
    return true;
  });
}

function isCurrentPath(pathname: string, item: WorkspaceLink) {
  if (pathname === item.to) return true;
  if (item.to === "/products") return pathname.startsWith("/products/");
  if (item.to === "/sales") return pathname.startsWith("/sales/");
  if (item.to === "/channel") return pathname.startsWith("/channel/");
  return false;
}

export function WorkspaceNavigation({ capabilities = readWorkspaceCapabilities() }: { capabilities?: WorkspaceCapabilities }) {
  const location = useLocation();
  const identity = workspaceIdentity();
  const links = visibleWorkspaceLinks(capabilities, identity.role);
  const primaryLinks = links.filter((item) => !["/channel/size-grids", "/channel/content", "/channel/inventory", "/channel/costing"].includes(item.to));
  const channelChildren = links.filter((item) => ["/channel/size-grids", "/channel/content", "/channel/inventory", "/channel/costing"].includes(item.to));

  return <header className="workspace-header">
    <div className="workspace-header__inner">
      <Link className="workspace-brand" to="/" aria-label="商品运营平台首页">商品运营平台</Link>
      {identity.role ? <nav className="workspace-nav" aria-label="主导航">
        {primaryLinks.map((item) => <Link key={item.to} to={item.to} aria-current={isCurrentPath(location.pathname, item) ? "page" : undefined}>{item.label}</Link>)}
      </nav> : <p className="workspace-nav__locked" role="status">身份未确认，业务入口已隐藏。</p>}
      <div className="workspace-identity" aria-label="当前身份">
        {identity.actor && <span className="workspace-identity__actor">{identity.actor}</span>}
        <span className="workspace-identity__role">{identity.roleLabel}</span>
      </div>
    </div>
    {identity.role && capabilities.channel && channelChildren.length > 0 && location.pathname.startsWith("/channel") && <nav className="workspace-subnav" aria-label="渠道工具">
      {channelChildren.map((item) => <Link key={item.to} to={item.to} aria-current={isCurrentPath(location.pathname, item) ? "page" : undefined}>{item.label}</Link>)}
    </nav>}
  </header>;
}
