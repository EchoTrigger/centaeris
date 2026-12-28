import { useEffect, useRef, useState } from "react";
import { ChevronRight } from "lucide-react";
import { ApiError, clearCsrfToken } from "../api";
import { useTranslation } from "../i18n";
import { type LoginSession, listLoginSessions, logoutUpstream, revokeAllLoginSessions, revokeLoginSession } from "../loginSessions";
import { clearWorkspaceIdentityCache } from "../shell/workspaceIdentityCache";
import { ConfirmDialog } from "./ConfirmDialog";
import { SettingsBack } from "./SettingsBack";

type Target = LoginSession | "all" | "upstream";
type Props = { onBack: () => void; reload: () => void; redirect?: (url: string) => void };

export function LoginSessions({ onBack, reload, redirect = url => window.location.replace(url) }: Props) {
  const { t, i18n } = useTranslation();
  const [sessions, setSessions] = useState<LoginSession[] | "failed" | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [busy, setBusy] = useState<Target | null>(null);
  const [failed, setFailed] = useState<Target | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    heading.current?.focus();
    const controller = new AbortController();
    listLoginSessions(controller.signal).then(items => {
      if (!controller.signal.aborted) setSessions(items);
    }).catch(() => {
      if (!controller.signal.aborted) setSessions("failed");
    });
    return () => controller.abort();
  }, []);

  async function signOut(target: Target) {
    if (busy || !Array.isArray(sessions)) return;
    setBusy(target);
    setFailed(null);
    let destination = "/login";
    try {
      if (target === "all") {
        await revokeAllLoginSessions();
      } else if (target === "upstream") {
        destination = await logoutUpstream();
      } else if (!await revokeLoginSession(target.id)) {
        if (target.isCurrent) {
          reload();
          return;
        }
        setSessions(sessions.filter(item => item.id !== target.id));
        setBusy(null);
        heading.current?.focus();
        return;
      }
    } catch (error) {
      setBusy(null);
      if (error instanceof ApiError && error.status === 401) setConfirming(false);
      if (error instanceof ApiError && error.message === "login_session_not_found") {
        reload();
        return;
      }
      if (target === "upstream" && error instanceof ApiError && error.message === "sso_logout_unavailable") {
        setSessions(sessions.map(item => item.isCurrent ? { ...item, canLogoutUpstream: false } : item));
      }
      setFailed(target);
      return;
    }
    clearWorkspaceIdentityCache();
    clearCsrfToken();
    redirect(destination);
  }

  const format = (time: string) => new Date(time).toLocaleString(i18n.resolvedLanguage);
  const signOutError = t("shellSidebar.unableToSignOutPleaseTryAgain");

  const devices: LoginSession[] = [];
  const other: LoginSession[] = [];
  if (Array.isArray(sessions)) {
    for (const item of sessions) {
      if (item.isCurrent) devices.unshift(item);
      else if (item.deviceName || item.authenticatedAt) devices.push(item);
      else other.push(item);
    }
  }

  return <div className="preferenceSettings loginSessions">
    <SettingsBack label={t("settingsRoute.backToSecurity")} onClick={onBack} disabled={!!busy} />
    <header className="settingsPageHeading providerHeading">
      <h1 tabIndex={-1} ref={heading}>{t("loginSessions.title")}</h1>
      {Array.isArray(sessions) && <button className="secondary settingsEditButton" type="button" disabled={!!busy}
        onClick={() => { setFailed(null); setConfirming(true); }}>{t("loginSessions.signOutAll")}</button>}
    </header>
    <section className="settingsPanel settingsListPanel">
      {sessions === null ? <p className="settingsEditNotice" role="status">{t("agentChat.loading")}</p>
        : sessions === "failed" ? <div className="settingsEditRow">
          <p role="alert" className="error">{t("loginSessions.loadFailed")}</p>
          <button type="button" className="secondary settingsEditButton" onClick={reload}>{t("sso.retry")}</button>
        </div>
        : <>
          <ul>{devices.map(renderDevice)}</ul>
          {other.length > 0 && <details className="settingsDisclosure" onToggle={event => setExpanded(event.currentTarget.open)}>
            <summary>{t("loginSessions.other", { count: other.length })}<ChevronRight aria-hidden="true" /></summary>
            {expanded && <ul>{other.map(renderDevice)}</ul>}
          </details>}
        </>}
    </section>
    <ConfirmDialog open={confirming} title={t("loginSessions.confirmAll")} message={t("loginSessions.confirmScope")}
      confirmLabel={t("loginSessions.signOutAll")} busy={busy === "all"} error={failed === "all" ? signOutError : ""}
      onCancel={() => setConfirming(false)} onConfirm={() => void signOut("all")} />
  </div>;

  function renderDevice(session: LoginSession) {
    const device = session.deviceName ?? t("loginSessions.unknownDevice");
    const name = session.isCurrent ? t("loginSessions.current", { device }) : device;
    const upstream = session.isCurrent && session.canLogoutUpstream;
    return <li key={session.id} className="settingsEditRow">
      <div className="loginDevice">
        <strong>{name}</strong>
        <span>{session.providerName ?? session.providerId ?? t("loginForm.password")}
          {session.authenticatedAt && " · " + t("loginSessions.signedIn", { time: format(session.authenticatedAt) })}</span>
        {(session.expiresAt || session.absoluteExpiresAt) && <span>{[
          session.expiresAt && t("loginSessions.expires", { time: format(session.expiresAt) }),
          session.absoluteExpiresAt && session.absoluteExpiresAt !== session.expiresAt
            && t("loginSessions.absoluteExpiry", { time: format(session.absoluteExpiresAt) }),
        ].filter(Boolean).join(" · ")}</span>}
        {failed === session ? <span role="alert">{signOutError}</span> : null}
        {failed === "upstream" && session.isCurrent
          ? <span role="alert">{upstream ? signOutError : t("loginSessions.upstreamUnavailable")}</span> : null}
      </div>
      <div className="loginDeviceActions">
        {upstream && <button type="button" className="secondary settingsEditButton" disabled={!!busy} onClick={() => void signOut("upstream")}>
          {t(busy === "upstream" ? "shellSidebar.signingOut" : "loginSessions.signOutUpstream")}
        </button>}
        <button type="button" className="secondary settingsEditButton" disabled={!!busy}
          aria-label={t("loginSessions.signOutDevice", { device: name })} onClick={() => void signOut(session)}>
          {t(busy === session ? "shellSidebar.signingOut" : "shellSidebar.signOut")}
        </button>
      </div>
    </li>;
  }
}
