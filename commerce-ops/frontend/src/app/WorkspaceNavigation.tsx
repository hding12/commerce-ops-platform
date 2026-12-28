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
  finance?: boolean;
  market?: boolean;
};

export type WorkspaceRole = "admin" | "publisher" | "editor" | "viewer";

export type WorkspaceLink = {
  label: string;
  to: string;
  level: "primary" | "secondary";
  capability?: keyof WorkspaceCapabilities;
};

export const WORKSPACE_LINKS: WorkspaceLink[] = [
  { label: "商品库", to: "/products", level: "primary", capability: "catalog" },
  { label: "商品入库", to: "/intake", level: "primary", capability: "intake" },
  { label: "渠道", to: "/channel", level: "primary", capability: "channel" },
  { label: "账号", to: "/channel", level: "secondary", capability: "channel" },
  { label: "尺码表", to: "/channel/size-grids", level: "secondary", capability: "channel" },
  { label: "已发布文案", to: "/channel/content", level: "secondary", capability: "channel" },
  { label: "渠道库存", to: "/channel/inventory", level: "secondary", capability: "channel" },
  { label: "成本核算", to: "/channel/costing", level: "secondary", capability: "channel" },
  { label: "销售", to: "/sales", level: "primary", capability: "sales" },
  { label: "活动", to: "/promotions", level: "primary", capability: "promotions" },
  { label: "市场趋势", to: "/market", level: "primary", capability: "market" },
  { label: "广告", to: "/ads", level: "primary", capability: "ads" },
  { label: "财务", to: "/finance", level: "primary", capability: "finance" },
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

export function canViewApiUsage() {
  return workspaceIdentity().role === "admin";
}

export function canManageGrants() {
  return workspaceIdentity().role === "admin" &&
    document.querySelector<HTMLMetaElement>('meta[name="app-grants-enabled"]')?.content === "1";
}

export function readWorkspaceCapabilities(): WorkspaceCapabilities {
  const enabled = (name: string) => document.querySelector<HTMLMetaElement>(`meta[name="${name}"]`)?.content.trim() === "1";
  return {
    catalog: enabled("app-catalog-enabled"),
    intake: enabled("app-intake-enabled"),
    channel: enabled("app-channel-enabled"),
    sales: enabled("app-sales-enabled"),
    promotions: enabled("app-promotions-enabled"),
    market: enabled("app-market-enabled"),
    ads: enabled("app-ads-enabled"),
    finance: enabled("app-finance-enabled"),
  };
}

export function visibleWorkspaceLinks(capabilities: WorkspaceCapabilities, role: WorkspaceRole | null) {
  if (!role) return [];
  return WORKSPACE_LINKS.filter((item) => {
    if (item.capability && !capabilities[item.capability]) return false;
    if (item.to === "/sales" && role === "viewer") return false;
    if (item.to === "/finance" && role === "viewer") return false;
    return true;
  });
}

function isCurrentPath(pathname: string, item: WorkspaceLink) {
  if (item.level === "secondary" && item.to === "/channel") {
    return pathname === "/channel" || ["/channel/accounts/", "/channel/listings/", "/channel/plans/"].some((prefix) => pathname.startsWith(prefix));
  }
  return pathname === item.to || pathname.startsWith(`${item.to}/`);
}

export function WorkspaceNavigation({ capabilities = readWorkspaceCapabilities() }: { capabilities?: WorkspaceCapabilities }) {
  const location = useLocation();
  const identity = workspaceIdentity();
  const settings = location.pathname.startsWith("/settings/");
  const links = visibleWorkspaceLinks(capabilities, identity.role);
  const primaryLinks = links.filter((item) => item.level === "primary");
  const channelChildren = links.filter((item) => item.level === "secondary");

  return <header className="workspace-header">
    <div className="workspace-header__inner">
      <Link className="workspace-brand" to="/" aria-label="商品运营平台首页">商品运营平台</Link>
      {identity.role ? <nav className="workspace-nav" aria-label="主导航">
        {primaryLinks.map((item) => <Link key={item.to} to={item.to} aria-current={isCurrentPath(location.pathname, item) ? "page" : undefined}>{item.label}</Link>)}
      </nav> : <p className="workspace-nav__locked" role="status">身份未确认，业务入口已隐藏。</p>}
      <div className="workspace-identity" aria-label="当前身份">
        {canManageGrants() && !settings && <Link to="/settings/authorizations">应用授权</Link>}
        {canViewApiUsage() && <Link to="/settings/api-usage" aria-current={settings ? "location" : undefined}>系统管理</Link>}
        {identity.actor && <span className="workspace-identity__actor">{identity.actor}</span>}
        <span className="workspace-identity__role">{identity.roleLabel}</span>
      </div>
    </div>
    {settings && canViewApiUsage() && <nav className="workspace-subnav" aria-label="系统管理">
      <Link to="/settings/api-usage" aria-current={location.pathname === "/settings/api-usage" ? "page" : undefined}>API 用量</Link>
      {canManageGrants() && <Link to="/settings/authorizations" aria-current={location.pathname === "/settings/authorizations" ? "page" : undefined}>应用授权</Link>}
    </nav>}
    {identity.role && capabilities.channel && channelChildren.length > 0 && (location.pathname === "/channel" || location.pathname.startsWith("/channel/")) && <nav className="workspace-subnav" aria-label="渠道工具">
      {channelChildren.map((item) => <Link key={item.to} to={item.to} aria-current={isCurrentPath(location.pathname, item) ? "page" : undefined}>{item.label}</Link>)}
    </nav>}
  </header>;
}
