import { type FormEvent, useState } from "react";
import { redirect, useNavigate } from "react-router";
import { ApiError, apiJson, apiUrl, clearCsrfToken, jsonOptions } from "../api";
import { LoginBrand } from "../components/LoginForm";
import { OnboardingUtilities } from "../components/OnboardingUtilities";
import { useTranslation } from "../i18n";

type Status = { pending: boolean };

async function pending(signal?: AbortSignal) {
  const status = await apiJson<Status>("/api/install/status", { signal, cache: "no-store" });
  if (typeof status?.pending !== "boolean") throw new Error("installation_status_invalid");
  return status.pending;
}

export async function installLoader({ request }: { request: Request }) {
  if (!(await pending(request.signal))) return redirect("/login");
  if (new URL(apiUrl("/api/install")).origin !== window.location.origin) throw new Error("installation_origin_invalid");
  return null;
}

export async function loginLoader({ request }: { request: Request }) {
  return await pending(request.signal) ? redirect("/install") : null;
}

export default function InstallRoute() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const password = fields.get("password");
    form.reset();
    if (password !== fields.get("confirmation")) {
      setError("invitationActivationRoute.thePasswordsDoNotMatch");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const result = await apiJson<Status>("/api/install", {
        ...jsonOptions("POST", { token: fields.get("token"), email: fields.get("email"), password }),
        cache: "no-store", redirect: "error", mode: "same-origin",
      });
      if (result?.pending !== false) throw new Error("installation_response_invalid");
    } catch (failure) {
      // Another tab may have finished, or the response may have been lost after commit.
      if (await pending().catch(() => true)) {
        setError(failure instanceof ApiError && failure.status === 429 ? "install.retryLater" : "install.failed");
        setBusy(false);
        return;
      }
    }
    clearCsrfToken();
    await navigate("/login", { replace: true });
  }

  return <main className="login">
    <form className="loginForm" onSubmit={submit} method="post" autoComplete="off">
      <LoginBrand heading={t("install.heading")} description="Centaeris Workspace" />
      <label className="field">
        <span>{t("install.token")}</span>
        <input type="password" name="token" maxLength={256} autoComplete="off" required disabled={busy} aria-describedby="token-help" />
        <small id="token-help">{t("install.tokenHelp")}</small>
      </label>
      <label className="field">
        <span>{t("install.email")}</span>
        <input type="email" name="email" maxLength={150} autoComplete="username" required disabled={busy} />
      </label>
      <label className="field">
        <span>{t("loginForm.password")}</span>
        <input type="password" name="password" autoComplete="new-password" minLength={15} maxLength={1024} required disabled={busy} aria-describedby="password-help" />
        <small id="password-help">{t("passwordResetRoute.useAtLeast15CharactersAndAvoidCommonOr")}</small>
      </label>
      <label className="field">
        <span>{t("invitationActivationRoute.confirmPassword")}</span>
        <input type="password" name="confirmation" autoComplete="new-password" minLength={15} maxLength={1024} required disabled={busy} />
      </label>
      {error ? <div className="error" role="alert">{t(error)}</div> : null}
      <button type="submit" className="primary" disabled={busy}>{busy ? t("install.creating") : t("install.submit")}</button>
    </form>
    <OnboardingUtilities />
  </main>;
}
