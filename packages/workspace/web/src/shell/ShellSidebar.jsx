import { Menu } from "@centaeris/ui/primitives/menu";
import { useTranslation } from "../i18n";
import { memo, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useRouteLoaderData } from "react-router";
import { ChevronDown, ChevronRight, PanelLeft, Search, SquarePen } from "lucide-react";
import { apiResponse, clearCsrfToken } from "../api";
import { WorkspaceAvatar } from "../components/WorkspaceAvatar";
import { useNavigationScroll, useWorkspaceNavigation } from "./workspaceNavigationState";
import { clearWorkspaceIdentityCache } from "./workspaceIdentityCache";
import {
  canUseFeature, DEFAULT_NAVIGATION_ITEMS, PRIMARY_NAVIGATION_ITEMS, workspaceAgentPath,
} from "./workspaceNavigationItems";
import { WORKSPACE_NAVIGATION_ICONS } from "./workspaceNavigationIcons";

function WorkspaceHeader({ onNewConversation, workspace, workspaces, logoutBusy, logoutError, onLogout, onCollapse, search, returnTo, menuContainer }) {
  const { t } = useTranslation();
  const base = `/w/${encodeURIComponent(workspace.id)}`;
  const otherWorkspaces = workspaces.filter((item) => item.id !== workspace.id);

  return (
    <div className="shWs">
      <Menu.Root modal={false}>
        <Menu.Trigger className="shWsButton" aria-label={t("shellSidebar.valueWorkspaceMenu", { value1: workspace.name })}>
          <WorkspaceAvatar workspace={workspace} />
          <span className="shWsName">{workspace.name}</span>
          <ChevronDown aria-hidden="true" />
        </Menu.Trigger>
        <Menu.Portal container={menuContainer}>
          <Menu.Positioner align="start" sideOffset={3} className="shWsMenuPositioner">
            <Menu.Popup className="shWsMenuPopover" aria-label={t("shellSidebar.valueWorkspaceActions", { value1: workspace.name })}>
              <Menu.LinkItem className="shWsMenuItem" closeOnClick render={<Link to={`${base}/settings/preferences`} state={{ returnTo }} />}>
                {t("shellSidebar.settings")}
              </Menu.LinkItem>
              {otherWorkspaces.length ? <Menu.SubmenuRoot>
                <Menu.SubmenuTrigger className="shWsMenuItem shWsMenuSwitch" openOnHover={!menuContainer}>
                  {t("shellSidebar.switchWorkspace")}<ChevronRight aria-hidden="true" />
                </Menu.SubmenuTrigger>
                <Menu.Portal>
                  <Menu.Positioner side="right" align="start" sideOffset={7} alignOffset={-5} className="shWsMenuPositioner">
                    <Menu.Popup className="shWsMenuPopover shWsMenuWorkspaces" aria-label={t("shellSidebar.switchWorkspace")}>
                      {otherWorkspaces.map(item => <Menu.LinkItem key={item.id} className="shWsMenuItem shWsMenuWorkspace" closeOnClick
                        render={<Link to={workspaceAgentPath(item.id)} />}>
                        <WorkspaceAvatar workspace={item} />
                        <span>{item.name}</span>
                      </Menu.LinkItem>)}
                    </Menu.Popup>
                  </Menu.Positioner>
                </Menu.Portal>
              </Menu.SubmenuRoot> : null}
              <Menu.Separator className="shWsMenuDivider" />
              <Menu.Item className="shWsMenuItem" disabled={logoutBusy} closeOnClick={false} onClick={onLogout}>
                {logoutBusy ? t("shellSidebar.signingOut") : t("shellSidebar.signOut")}
              </Menu.Item>
              {logoutError ? <p className="shWsMenuError" role="alert">{logoutError}</p> : null}
            </Menu.Popup>
          </Menu.Positioner>
        </Menu.Portal>
      </Menu.Root>
      {search ? <button className="shSearchButton" type="button" ref={search.triggerRef} aria-pressed={search.open}
        aria-label={t(canUseFeature(workspace, "library") ? "searchOverlay.searchConversationsAndNotes" : "searchOverlay.conversations")} title={t("shellSidebar.searchCtrlK")} onClick={search.toggle}><Search aria-hidden="true" /></button> : null}
      <button className="shSearchButton" type="button" aria-label={t("shellSidebar.newConversation")} title={t("shellSidebar.newConversation")} onClick={onNewConversation}><SquarePen aria-hidden="true" /></button>
      {onCollapse ? <button className="shSidebarCollapse shAvatarToggle" type="button" aria-label={t("shellSidebar.hideSidebar")} title={t("shellSidebar.hideSidebar")} onClick={onCollapse}><PanelLeft aria-hidden="true" /></button> : null}
    </div>
  );
}

export const ShellSidebar = memo(function ShellSidebar({ workspace, agentPath, onStartNewChat, onCollapse, search, menuContainer, sessionProps, navigationVisible }) {
  const { user } = useRouteLoaderData("authenticated");
  const navigation = useWorkspaceNavigation(user.id, workspace.id);
  const { t } = useTranslation();
  const [logoutBusy, setLogoutBusy] = useState(false);
  const [logoutError, setLogoutError] = useState("");
  const { workspaces = [workspace] } = useRouteLoaderData("workspace");
  const location = useLocation();
  const navigate = useNavigate();
  const base = `/w/${encodeURIComponent(workspace.id)}`;
  const inSettings = location.pathname.startsWith(`${base}/settings/`);
  const isHome = location.pathname === `${base}/app`;
  const items = workspace.navigationItems ?? DEFAULT_NAVIGATION_ITEMS;
  const primaryItems = PRIMARY_NAVIGATION_ITEMS.filter(({ id }) =>
    id === "agent" || (items.includes(id) && canUseFeature(workspace, id)));

  const navRef = useRef(null);
  useNavigationScroll(navRef, navigation, "conversations", !inSettings && navigationVisible && sessionProps?.ready !== false);

  function newConversation() {
    if (isHome) {
      if (search?.open || onCollapse) {
        if (search?.open) search.close();
        else onCollapse();
        window.requestAnimationFrame(() => document.getElementById("messageDraft")?.focus());
      } else {
        document.getElementById("messageDraft")?.focus();
      }
      return;
    }
    if (onStartNewChat) onStartNewChat();
    else navigate(base + "/app?new=1");
  }

  async function logout() {
    if (logoutBusy) return;
    setLogoutBusy(true);
    setLogoutError("");
    try {
      await apiResponse("/api/logout", { method: "POST" });
      clearWorkspaceIdentityCache();
      clearCsrfToken();
      navigate("/login", { replace: true });
    } catch {
      setLogoutError(t("shellSidebar.unableToSignOutPleaseTryAgain"));
      setLogoutBusy(false);
    }
  }

  if (inSettings) return null;

  return (
    <aside className="workspaceSidebar shSidebar" aria-label={t("shellSidebar.conversationNavigation")}>
      <WorkspaceHeader onNewConversation={newConversation} workspace={workspace} workspaces={workspaces} logoutBusy={logoutBusy} logoutError={logoutError} onLogout={logout} menuContainer={menuContainer}
        search={search} onCollapse={onCollapse} returnTo={location.pathname + location.search + location.hash} />
      <nav ref={navRef} className="shPrimaryNav workPrimaryNav" aria-label={t("shellSidebar.mainView")}>
        <div className="shNavGroup">
          <SidebarLinks items={primaryItems} base={base} pathname={location.pathname} agentPath={agentPath} />
        </div>
      </nav>
    </aside>
  );
});


function SidebarLinks({ items, base, pathname, agentPath }) {
  const { t } = useTranslation();
  return items.map(({ id, label, path, descendants, activeBelow }) => {
    const Icon = WORKSPACE_NAVIGATION_ICONS[id];
    const href = base + path;
    const active = pathname === href || (descendants && pathname.startsWith(href + "/"))
      || (activeBelow && pathname.startsWith(base + activeBelow));
    return <Link key={id} className="shRow" to={id === "agent" && agentPath ? agentPath : href} aria-current={active ? "page" : undefined}>
      <Icon aria-hidden="true" /><span>{t(label)}</span>
    </Link>;
  });
}
