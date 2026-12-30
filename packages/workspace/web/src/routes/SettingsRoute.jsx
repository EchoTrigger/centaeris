import { useTranslation } from "../i18n";
import { useRef, useState } from "react";
import { Archive, ArrowLeft, Building2, ChevronRight, Cpu, KeyRound, Network, Server, Settings, ShieldCheck, SlidersHorizontal, Users } from "lucide-react";
import { Link, Navigate, useLoaderData, useLocation, useNavigate, useOutletContext, useRouteLoaderData } from "react-router";
import { ApiError, apiJson, jsonOptions } from "../api";
import { LanguageSelector } from "../components/LanguageSelector";
import { ThemeSelector } from "../components/ThemeSelector";
import { ExternalIdentitySettings, SsoFeedback } from "../components/ExternalLogin";
import { IdentityProviders } from "../components/IdentityProviders";
import { LoginSessions } from "../components/LoginSessions";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useEnterStartsNewLine, writeEnterStartsNewLine } from "../preferences";
import ModelSettings from "./ModelSettings";
import { WorkspaceExtensions } from "./ExtensionsRoute";
import WorkspaceGroupsRoute from "./WorkspaceGroupsRoute";
import WorkspaceMembersRoute from "./WorkspaceMembersRoute";
import EnvironmentSettings from "./EnvironmentSettings";
import WorkspaceProfileSettings from "./WorkspaceProfileSettings";
import { SessionArchive } from "./SessionArchive";
import { useNavigationScroll, useWorkspaceNavigation } from "../shell/workspaceNavigationState";
import { canUseFeature, EXTENSIONS_NAVIGATION_ITEM, workspaceAgentPath } from "../shell/workspaceNavigationItems";
import { WORKSPACE_NAVIGATION_ICONS } from "../shell/workspaceNavigationIcons";

const ADMIN_ROLES = new Set(["owner", "admin"]);
const SECTIONS = (t) => ({
  preferences: { label: t("settingsRoute.preferences"), title: t("settingsRoute.preferences"), icon: SlidersHorizontal, group: t("settingsRoute.personal"), account: true },
  general: { label: t("pluginSettings.general"), title: t("pluginSettings.general"), icon: Settings, group: t("settingsRoute.personal"), account: true },
  security: { label: t("settingsRoute.security"), title: t("settingsRoute.security"), icon: ShieldCheck, group: t("settingsRoute.personal"), account: true },
  "identity-providers": { label: t("identityProviders.title"), title: t("identityProviders.title"), icon: KeyRound, group: t("settingsRoute.platform"), platform: true },
  "workspace-profile": { label: t("workspaceProfile.title"), title: t("workspaceProfile.title"), icon: Building2, group: t("settingsRoute.workspace") },
  plugins: {
    label: t(EXTENSIONS_NAVIGATION_ITEM.label), title: t(EXTENSIONS_NAVIGATION_ITEM.label), icon: WORKSPACE_NAVIGATION_ICONS[EXTENSIONS_NAVIGATION_ITEM.id],
    group: t("settingsRoute.workspace"), feature: "extensions",
  },
  members: { label: t("invitationActivationRoute.member"), title: t("settingsRoute.membersAndPermissions"), icon: Users, group: t("settingsRoute.workspace") },
  environment: { label: t("environmentSettings.title"), title: t("environmentSettings.title"), icon: Server, group: t("settingsRoute.workspace") },
  archive: { label: t("archive.title"), title: t("archive.title"), icon: Archive, workspaceMember: true },
  groups: { label: t("settingsRoute.groups"), title: t("settingsRoute.groups"), icon: Network, group: t("settingsRoute.workspace"), hiddenInNav: true },
  models: { label: t("appRoute.models"), title: t("appRoute.models"), icon: Cpu, group: t("settingsRoute.workspace"), resourceManagement: true },
});

function Preferences({ userId }) {
  const { t } = useTranslation();
  const enterStartsNewLine = useEnterStartsNewLine(userId);

  function updateEnterBehavior(event) {
    const enabled = event.target.checked;
    writeEnterStartsNewLine(userId, enabled);
  }

  return <div className="preferenceSettings">
    <header className="settingsPageHeading"><h1>{t("settingsRoute.preferences")}</h1></header>
    <ThemeSelector />
    <div className="settingsPanel">
      <label className="preferenceRow">
        <span><strong>{t("settingsRoute.useEnterToStartANewLine")}</strong><small>{t("preferences.enterHint", { shortcut: "Cmd/Ctrl + Enter" })}</small></span>
        <input type="checkbox" role="switch" aria-label={t("settingsRoute.useEnterToStartANewLine")} checked={enterStartsNewLine} onChange={updateEnterBehavior} />
      </label>
    </div>
  </div>;
}

function GeneralSettings() {
  const { t } = useTranslation();
  return <div className="preferenceSettings">
    <header className="settingsPageHeading"><h1>{t("pluginSettings.general")}</h1></header>
    <div className="settingsPanel">
      <LanguageSelector />
    </div>
  </div>;
}

function AccountSecurity({ canVerifyPassword }) {
  const { t } = useTranslation();
  const location = useLocation();
  const [page, setPage] = useState("security");
  const [feedback, setFeedback] = useState(location.search);
  const returning = useRef(null);
  const [editing, setEditing] = useState(false);
  const [sessionRevision, setSessionRevision] = useState(0);
  const reloadSessions = () => setSessionRevision(revision => revision + 1);
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  function closeEditor() {
    setEditing(false);
    setCurrentPassword("");
    setNewPassword("");
    setConfirmation("");
    setError("");
  }

  function update(setter) {
    return (event) => {
      setter(event.target.value);
      setError("");
      setNotice("");
    };
  }

  async function submit(event) {
    event.preventDefault();
    if (busy || !currentPassword || !newPassword || !confirmation) return;
    if (newPassword !== confirmation) {
      setError(t("settingsRoute.theNewPasswordsDoNotMatch"));
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await apiJson("/api/account/password", jsonOptions("PATCH", { currentPassword, newPassword }));
      closeEditor();
      setNotice(t("settingsRoute.passwordUpdatedThisDeviceStaysSignedInOtherSessions"));
    } catch (requestError) {
      const messages = {
        account_current_password_invalid: t("settingsRoute.theCurrentPasswordIsIncorrect"),
        account_password_invalid: t("settingsRoute.theNewPasswordDoesNotMeetTheCurrentSecurity"),
        account_password_unchanged: t("settingsRoute.theNewPasswordMustDifferFromTheCurrentPassword"),
      };
      setError(requestError instanceof ApiError ? messages[requestError.message] || t("settingsRoute.unableToUpdateYourPasswordPleaseTryAgain") : t("settingsRoute.unableToUpdateYourPasswordPleaseTryAgain"));
    } finally {
      setBusy(false);
    }
  }

  function back() {
    returning.current = page;
    setPage("security");
  }

  function entry(target, title) {
    return <div className="settingsPanel settingsListPanel">
      <button type="button" className="managementRowButton settingsEditRow"
        ref={element => {
          if (element && returning.current === target) {
            returning.current = null;
            element.focus();
          }
        }}
        onClick={() => { setFeedback(""); setNotice(""); setPage(target); }}>
        <span>{title}</span>
        <span className="managementRowEnd">{t("settingsRoute.manage")}<ChevronRight aria-hidden="true" /></span>
      </button>
    </div>;
  }

  if (page === "devices") return <LoginSessions key={sessionRevision} reload={reloadSessions} onBack={back} />;
  const overview = page === "security";
  return <div className="preferenceSettings">
    {overview && <header className="settingsPageHeading"><h1>{t("settingsRoute.security")}</h1></header>}
    {overview && <SsoFeedback search={feedback} />}
    {overview && canVerifyPassword && <div className="settingsPanel settingsListPanel">
      <div className="settingsEditRow">
        <span>{t("loginForm.password")}</span>
        <button className="secondary settingsEditButton" type="button" onClick={() => { setNotice(""); setEditing(true); }}>{t("passwordResetRoute.updatePassword")}</button>
      </div>
      {notice ? <p className="settingsEditNotice" role="status">{notice}</p> : null}
    </div>}
    <ExternalIdentitySettings onBack={back} entry={overview ? entry("external", t("sso.title")) : null} />
    {overview && entry("devices", t("loginSessions.title"))}
    {canVerifyPassword && editing ? <WorkspaceDialog className="settingsEditDialog" title={t("passwordResetRoute.updatePassword")} error={error} busy={busy} onClose={closeEditor}>
      <form onSubmit={submit}>
        <label>{t("settingsRoute.currentPassword")}<input autoFocus autoComplete="current-password" type="password" value={currentPassword} onChange={update(setCurrentPassword)} required disabled={busy} /></label>
        <label>
          <span>{t("passwordResetRoute.newPassword")}</span>
          <input aria-label={t("passwordResetRoute.newPassword")} aria-describedby="new-password-hint" autoComplete="new-password" type="password" minLength={15} value={newPassword} onChange={update(setNewPassword)} required disabled={busy} />
          <small id="new-password-hint">{t("settingsRoute.atLeast15Characters")}</small>
        </label>
        <label>{t("settingsRoute.confirmNewPassword")}<input autoComplete="new-password" type="password" minLength={15} value={confirmation} onChange={update(setConfirmation)} required disabled={busy} /></label>
        <footer>
          <button className="secondary" type="button" disabled={busy} onClick={closeEditor}>{t("agentRunRow.cancel")}</button>
          <button className="isPrimary" type="submit" disabled={busy || !currentPassword || !newPassword || !confirmation}>{busy ? t("passwordResetRoute.updating") : t("passwordResetRoute.updatePassword")}</button>
        </footer>
      </form>
    </WorkspaceDialog> : null}
  </div>;
}

function safeReturnTo(value, workspace) {
  if (typeof value !== "string" || !workspace) return null;
  return value.startsWith(`/w/${encodeURIComponent(workspace.id)}/`) ? value : null;
}

function focusSettingsContent(element) {
  element?.focus();
}

export default function SettingsPage() {
  const { t } = useTranslation();
  const { user } = useRouteLoaderData("authenticated");
  const workspaceData = useRouteLoaderData("workspace");
  const accountData = useLoaderData();
  const navigate = useNavigate();
  const location = useLocation();
  const chat = useOutletContext();
  const isAccountRoute = location.pathname.startsWith("/settings/");
  const section = location.pathname.split("/").at(-1);
  const navigationRef = useRef(null);
  const workspace = workspaceData?.workspace || (isAccountRoute ? accountData?.workspace : null);
  const navigation = useWorkspaceNavigation(user.id, workspace?.id ?? null);
  useNavigationScroll(navigationRef, navigation, "settings");
  const home = workspace ? workspaceAgentPath(workspace.id) : "/";
  const closeTo = safeReturnTo(location.state?.returnTo, workspace) || safeReturnTo(chat?.returnTo, workspace) || home;
  const canManageWorkspace = Boolean(workspace && ADMIN_ROLES.has(workspace.role));
  const canManageResources = Boolean(workspace && (canManageWorkspace || user?.isSuperuser));
  const sections = SECTIONS(t);
  const selected = sections[section];
  const allowedSections = Object.entries(sections).filter(([, item]) => (
    item.platform ? user.isSuperuser
      : item.feature ? workspace && canUseFeature(workspace, item.feature)
      : item.account || (item.workspaceMember ? Boolean(workspace) : item.resourceManagement ? canManageResources : canManageWorkspace)
  ));

  if (!selected) {
    return <Navigate replace to={isAccountRoute ? "/settings/preferences" : `${home.replace(/\/app$/, "")}/settings/general`} />;
  }
  if (!allowedSections.some(([key]) => key === section)) return <Navigate replace to={home} state={{ workspaceNotice: t("settingsRoute.youDoNotHaveAccessToWorkspaceSettings") }} />;

  const groups = [t("settingsRoute.personal"), t("settingsRoute.workspace"), t("settingsRoute.platform"), undefined].map((label) => ({
    label,
    entries: allowedSections.filter(([, item]) => item.group === label && !item.hiddenInNav),
  })).filter(({ entries }) => entries.length);

  function sectionPath(key) {
    if (!workspaceData && (sections[key].account || sections[key].platform)) {
      return `/settings/${key}${workspace ? `?${new URLSearchParams({ workspaceId: workspace.id })}` : ""}`;
    }
    return `/w/${encodeURIComponent(workspace.id)}/settings/${key}`;
  }

  const body = section === "preferences" ? <Preferences userId={user.id} />
    : section === "identity-providers" ? <IdentityProviders key={user.id} />
    : section === "security" ? <AccountSecurity key={JSON.stringify([user.id, location.search])} canVerifyPassword={user.canVerifyPassword} />
    : section === "workspace-profile" ? <WorkspaceProfileSettings key={workspace.id} workspace={workspace} />
    : section === "plugins" ? <WorkspaceExtensions workspace={workspace} isSuperuser={user.isSuperuser} returnTo={closeTo} />
    : section === "members" ? <WorkspaceMembersRoute embedded />
    : section === "archive" ? <SessionArchive key={workspace.id} workspace={workspace} returnTo={closeTo} />
    : section === "environment" ? <EnvironmentSettings key={workspace.id} workspace={workspace} />
      : section === "groups" ? <WorkspaceGroupsRoute key={workspace.id} embedded onModelsChanged={chat?.onModelsChanged} />
        : section === "models" ? <ModelSettings key={workspace.id} workspace={workspace} onModelsChanged={() => chat?.onModelsChanged?.()} />
          : <GeneralSettings />;
  return (
    <div className="workspaceSettingsPage">
      <aside className="workspaceSettingsNav">
        <Link className="workspaceSettingsBack" to={closeTo}>
          <ArrowLeft aria-hidden="true" />{t("settingsRoute.backToApp")}
        </Link>
        <nav ref={navigationRef} className="workspaceSettingsSections" aria-label={t("shellSidebar.settings")}>
          {groups.map(({ label, entries }) => <section key={label ?? "archive"}>
            {label && label !== t("settingsRoute.personal") ? <h2>{label}</h2> : null}
            {entries.map(([key, item]) => {
              const Icon = item.icon;
              const active = key === section || (key === "members" && section === "groups");
              return <Link aria-current={active ? "page" : undefined} to={sectionPath(key)} state={{ returnTo: closeTo }} key={key}><Icon aria-hidden="true" />{item.label}</Link>;
            })}
          </section>)}
        </nav>
        <select className="workspaceSettingsSectionPicker" aria-label={t("shellSidebar.settings")} value={section === "groups" ? "members" : section}
          onChange={event => navigate(sectionPath(event.target.value), { state: { returnTo: closeTo } })}>
          {groups.map(({ label, entries }) => label && label !== t("settingsRoute.personal") ? <optgroup key={label} label={label}>
            {entries.map(([key, item]) => <option key={key} value={key}>{item.label}</option>)}
          </optgroup> : entries.map(([key, item]) => <option key={key} value={key}>{item.label}</option>))}
        </select>
      </aside>
      <main className="workspaceSettingsContent" aria-label={selected.title}
        ref={focusSettingsContent} tabIndex={-1} key={section}>
        <div className="workspaceSettingsScroll">{body}</div>
      </main>
    </div>
  );
}
