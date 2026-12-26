import { useEffect, useRef, useState } from "react";
import { ApiError, clearCsrfToken } from "../api";
import { useTranslation } from "../i18n";
import { type LoginSession, listLoginSessions, logoutUpstream, revokeAllLoginSessions, revokeLoginSession } from "../loginSessions";
import { clearWorkspaceIdentityCache } from "../shell/workspaceIdentityCache";
import { ConfirmDialog } from "./ConfirmDialog";

type Target = LoginSession | "all" | "upstream";
type Props = { reload: () => void; redirect?: (url: string) => void };

export function LoginSessions({ reload, redirect = url => window.location.replace(url) }: Props) {
  const { t, i18n } = useTranslation();
  const [sessions, setSessions] = useState<LoginSession[] | "failed" | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState<Target | null>(null);
  const [failed, setFailed] = useState<Target | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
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

  return <section className="settingsPanel settingsListPanel loginSessions" aria-labelledby="login-sessions-heading">
    <header className="settingsEditRow">
      <h2 id="login-sessions-heading" tabIndex={-1} ref={heading}>{t("loginSessions.title")}</h2>
      {Array.isArray(sessions) && <button className="secondary settingsEditButton" type="button" disabled={!!busy}
        onClick={() => { setFailed(null); setConfirming(true); }}>{t("loginSessions.signOutAll")}</button>}
    </header>
    {sessions === null ? <p className="settingsEditNotice" role="status">{t("agentChat.loading")}</p>
      : sessions === "failed" ? <div className="settingsEditRow">
        <p role="alert" className="error">{t("loginSessions.loadFailed")}</p>
        <button type="button" className="secondary settingsEditButton" onClick={reload}>{t("sso.retry")}</button>
      </div>
      : <ul>{sessions.map(session => {
        const device = session.deviceName ?? t("loginSessions.unknownDevice");
        const name = session.isCurrent ? t("loginSessions.current", { device }) : device;
        const upstream = session.isCurrent && session.canLogoutUpstream;
        return <li key={session.id} className="settingsEditRow">
          <div className="loginDevice">
            <strong>{name}</strong>
            <span>{session.providerName ?? session.providerId ?? t("loginForm.password")} · {session.authenticatedAt
              ? t("loginSessions.signedIn", { time: format(session.authenticatedAt) })
              : t("loginSessions.unknownTime")}</span>
            <span>{session.expiresAt ? t("loginSessions.expires", { time: format(session.expiresAt) }) : t("loginSessions.noExpiry")}
              {session.absoluteExpiresAt && session.absoluteExpiresAt !== session.expiresAt
                ? " · " + t("loginSessions.absoluteExpiry", { time: format(session.absoluteExpiresAt) }) : null}</span>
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
      })}</ul>}
    <ConfirmDialog open={confirming} title={t("loginSessions.confirmAll")} message={t("loginSessions.confirmScope")}
      confirmLabel={t("loginSessions.signOutAll")} busy={busy === "all"} error={failed === "all" ? signOutError : ""}
      onCancel={() => setConfirming(false)} onConfirm={() => void signOut("all")} />
  </section>;
}
