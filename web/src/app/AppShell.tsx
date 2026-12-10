import { Link, NavLink, Outlet, useLocation } from "react-router-dom";
import { Suspense, useEffect, useMemo, useState } from "react";
import { Boxes, Database, MessageSquare, Network, Radio, Settings, Wrench } from "lucide-react";

import { APP_BRAND_LOGO_SRC, APP_BRAND_NAME } from "./brand";
import { MODULE_GROUPS, type ModuleItem } from "./navigation";
import { useAuth } from "../auth/AuthProvider";
import { useVisibleViewport } from "./useVisibleViewport";

function dispatchTertiaryNavigation(to: string) {
  const section = sectionFromNavigationTarget(to);
  if (!section) return;
  window.dispatchEvent(new CustomEvent("agent-hub:navigate-section", { detail: { section } }));
}

function sectionFromNavigationTarget(to: string): string | null {
  const query = to.split("?", 2)[1];
  if (!query) return null;
  const params = new URLSearchParams(query);
  for (const name of ["type", "section", "category", "status", "provider", "mode"]) {
    const value = params.get(name);
    if (value) return value;
  }
  return null;
}
export function AppShell() {
  useVisibleViewport();
  const auth = useAuth();
  const location = useLocation();
  const conversationWorkspace = location.pathname === "/";
  const navigationIcons: Record<string, typeof Boxes> = { workspace: MessageSquare, orchestration: Network,
    resources: Database, extensions: Wrench, channels: Radio, system: Settings };
  const [hoveredGroupId, setHoveredGroupId] = useState<string | null>(null);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [expandedMobileGroupId, setExpandedMobileGroupId] = useState<string | null>(null);
  const visibleGroups = MODULE_GROUPS.map((group) => ({
    ...group,
    modules: group.modules.flatMap((module) => {
      if (!hasPermission(auth.user?.permissions ?? [], module.permission)) return [];
      return [
        {
          ...module,
          children: module.children?.filter((child) => hasPermission(auth.user?.permissions ?? [], child.permission)),
        },
      ];
    }),
  })).filter((group) => group.modules.length > 0);
  const activeGroup = useMemo(
    () =>
      visibleGroups.find(
        (group) =>
          location.pathname === group.to ||
          group.modules.some((module) => moduleMatchesPath(module, location.pathname)),
      ) ?? visibleGroups[0],
    [location.pathname, visibleGroups],
  );
  const drawerGroup = visibleGroups.find((group) => group.id === hoveredGroupId) ?? activeGroup;

  useEffect(() => {
    const closeMobileNav = () => setMobileNavOpen(false);
    window.addEventListener("agent-hub:close-mobile-nav", closeMobileNav);
    return () => window.removeEventListener("agent-hub:close-mobile-nav", closeMobileNav);
  }, []);
  useEffect(() => {
    setMobileNavOpen(false);
    setExpandedMobileGroupId(activeGroup?.id ?? null);
  }, [activeGroup?.id, location.pathname]);

  useEffect(() => {
    if (!mobileNavOpen) return;
    const previousBodyOverflow = document.body.style.overflow;
    const previousHtmlOverflow = document.documentElement.style.overflow;
    document.body.style.overflow = "hidden";
    document.documentElement.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = previousBodyOverflow;
      document.documentElement.style.overflow = previousHtmlOverflow;
    };
  }, [mobileNavOpen]);

  return (
    <div className={`app-shell nav-floating${conversationWorkspace ? " is-conversation-workspace" : ""}${mobileNavOpen ? " mobile-nav-open" : ""}`}>
      <aside className="sidebar floating-sidebar">
        <div className="mobile-nav-bar">
          <button
            type="button"
            className="mobile-nav-trigger"
            aria-label={mobileNavOpen ? "关闭导航栏" : "打开导航栏"}
            aria-expanded={mobileNavOpen}
            onClick={() => {
              const next = !mobileNavOpen;
              if (next) window.dispatchEvent(new Event("agent-hub:close-history-drawer"));
              setMobileNavOpen(next);
            }}
          >
            <span className="mobile-nav-trigger-icon" aria-hidden="true">
              <span />
              <span />
              <span />
            </span>
          </button>
          <div className="mobile-nav-title">
            <span>{APP_BRAND_NAME}</span>
            <strong>{auth.user?.username ?? "当前用户"}</strong>
          </div>
        </div>
        <button
          type="button"
          className="mobile-nav-backdrop"
          aria-label="关闭导航栏"
          onClick={() => setMobileNavOpen(false)}
        />
        <div className="floating-nav-panel" onMouseLeave={() => setHoveredGroupId(null)}>
          <div className="floating-nav-rail">
            <div className="mobile-drawer-header">
              <span className="brand-lockup">
                <img src={APP_BRAND_LOGO_SRC} alt={APP_BRAND_NAME} />
                <strong>{APP_BRAND_NAME}</strong>
              </span>
              <button type="button" aria-label="关闭导航栏" onClick={() => setMobileNavOpen(false)}>
                ×
              </button>
            </div>
            <div className="brand-card compact-brand-card">
              <img src={APP_BRAND_LOGO_SRC} alt={APP_BRAND_NAME} />
              <span className="eyebrow">{APP_BRAND_NAME}</span>
              <h1>工作台</h1>
            </div>
            <nav aria-label="Main navigation" className="nav-list">
              {visibleGroups.map((item) => (
                <NavLink
                  key={item.to}
                  to={item.modules[0]?.to ?? item.to}
                  onFocus={() => setHoveredGroupId(item.id)}
                  onMouseEnter={() => setHoveredGroupId(item.id)}
                  className={({ isActive }) =>
                    `nav-link${isActive || item.id === activeGroup?.id ? " nav-link-active" : ""}`
                  }
                >
                  {createNavigationIcon(navigationIcons[item.id] ?? Boxes)}
                  {item.label}
                </NavLink>
              ))}
            </nav>
            <nav aria-label="手机版主导航" className="mobile-nav-groups">
              {visibleGroups.map((group) => {
                const expanded = expandedMobileGroupId === group.id;
                const submenuId = `mobile-nav-submenu-${group.id}`;
                return (
                  <section key={group.id} className="mobile-nav-group">
                    <button
                      type="button"
                      className={`mobile-nav-group-trigger${group.id === activeGroup?.id ? " mobile-nav-group-active" : ""}`}
                      aria-expanded={expanded}
                      aria-controls={submenuId}
                      aria-label={`${expanded ? "收起" : "展开"}${group.label}二级导航`}
                      onClick={() => setExpandedMobileGroupId(expanded ? null : group.id)}
                    >
                      <span>{group.label}</span>
                      <span className="mobile-nav-chevron" aria-hidden="true">
                        ›
                      </span>
                    </button>
                    <div id={submenuId} className="mobile-nav-submenu" hidden={!expanded}>
                      {group.modules.map((module) => (
                        <div key={module.to} className="mobile-nav-submenu-item">
                          <Link
                            to={module.to}
                            className="mobile-nav-submenu-link"
                            onClick={() => setMobileNavOpen(false)}
                          >
                            <strong>{module.label}</strong>
                            <span>{module.description}</span>
                          </Link>
                          {module.children && module.children.length > 0 ? (
                            <div className="mobile-nav-tertiary" aria-label={`${module.label}三级导航`}>
                              {module.children.map((child) => (
                                <Link
                                  key={`${child.to}-${child.label}`}
                                  to={child.to}
                                  onClick={() => {
                                    dispatchTertiaryNavigation(child.to);
                                    setMobileNavOpen(false);
                                  }}
                                >
                                  {child.label}
                                </Link>
                              ))}
                            </div>
                          ) : null}
                        </div>
                      ))}
                    </div>
                  </section>
                );
              })}
            </nav>
            <nav className="nav-session" aria-label="账号操作">
              <span>{auth.user?.username}</span>
              <button type="button" onClick={() => void auth.logout()}>
                退出当前账号
              </button>
            </nav>
          </div>
          {drawerGroup ? (
            <section className={`nav-drawer nav-drawer-${drawerGroup.tone}`} aria-label={`${drawerGroup.label}二级导航`}>
              <div>
                <p className="eyebrow">{drawerGroup.eyebrow}</p>
                <strong className="nav-drawer-title">{drawerGroup.label}</strong>
                <p>{drawerGroup.description}</p>
              </div>
              <div className="nav-drawer-links" role="list">
                {drawerGroup.modules.map((module) => (
                  <div key={module.to} className="nav-drawer-item" role="listitem">
                    <Link to={module.to} className="nav-drawer-link">
                      <strong>{module.label}</strong>
                      <span>{module.description}</span>
                    </Link>
                    {module.children && module.children.length > 0 ? (
                      <div className="nav-tertiary-links" aria-label={`${module.label}三级导航`}>
                        {module.children.map((child) => (
                          <Link key={`${child.to}-${child.label}`} to={child.to} onClick={() => dispatchTertiaryNavigation(child.to)}>
                            {child.label}
                          </Link>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ))}
              </div>
            </section>
          ) : null}
        </div>
      </aside>
      <div className="workspace">
        <header className="topbar">
          <div>
            <p className="eyebrow">工作台</p>
            <h2>{APP_BRAND_NAME}</h2>
          </div>
          <div className="user-chip">
            <span>{auth.user?.username}</span>
          </div>
        </header>
        <main className="page-surface">
          <Suspense fallback={<p role="status">正在加载页面…</p>}>
            <Outlet />
          </Suspense>
        </main>
      </div>
    </div>
  );
}

function createNavigationIcon(Icon: typeof Boxes) {
  return <Icon size={18} aria-hidden="true" />;
}

function moduleMatchesPath(module: ModuleItem, pathname: string): boolean {
  if (module.to === pathname || pathname.startsWith(`${module.to}/`)) return true;
  return Boolean(module.children?.some((child) => child.to.split("?")[0] === pathname));
}

function hasPermission(grants: string[], permission: string): boolean {
  if (grants.includes("*") || grants.includes(permission)) return true;
  const [namespace] = permission.split(":");
  return grants.includes(`${namespace}:*`);
}
