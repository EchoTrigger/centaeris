import { type FormEvent, useEffect, useRef, useState } from "react";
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

const passwordRules = [
  ["password_too_short", "install.length"],
  ["password_entirely_numeric", "install.numeric"],
  ["password_too_similar", "install.similar"],
  ["password_too_common", "install.common"],
] as const;

function localChecks(value: string) {
  return { long: Array.from(value).length >= 15, mixed: /[^\p{Decimal_Number}]/u.test(value) };
}

function installationIssues(failure: unknown): string[] {
  if (!(failure instanceof ApiError)) return ["install.network"];
  if (failure.status === 429) return ["install.retryLater"];
  if (failure.status === 403) return ["install.refresh"];
  if (failure.status >= 500) return ["install.unavailable"];
  const data = failure.payload;
  if (failure.status === 400 && data && typeof data === "object" && "issues" in data && Array.isArray(data.issues)) {
    const known = data.issues.filter(code => code === "invalid_email" || passwordRules.some(([rule]) => rule === code));
    if (known.length) return known;
  }
  return ["install.failed"];
}

export default function InstallRoute() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const formRef = useRef<HTMLFormElement>(null);
  const [issues, setIssues] = useState<string[]>([]);
  const [expanded, setExpanded] = useState(false);
  const [checks, setChecks] = useState(() => localChecks(""));
  const [serverChecked, setServerChecked] = useState(false);
  const emailError = issues.includes("invalid_email");
  const mismatch = issues.includes("mismatch");
  const passwordInvalid = passwordRules.some(([code]) => issues.includes(code));
  const general = issues.find(code => code.startsWith("install."));

  const focusError = useRef(false);
  useEffect(() => {
    if (!busy && issues.length && focusError.current) {
      formRef.current?.querySelector<HTMLInputElement>('input[aria-invalid="true"]')?.focus();
      focusError.current = false;
    }
  }, [busy, issues]);

  function edit(field: string) {
    if (field !== "confirmation") setServerChecked(false);
    setIssues(previous => previous.filter(code => {
      if (code.startsWith("install.")) return false;
      if (code === "invalid_email") return field !== "email";
      if (code === "mismatch") return field === "email";
      return field !== "password" && !(field === "email" && code === "password_too_similar");
    }));
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const password = String(fields.get("password"));
    const problems = [];
    if (!form.querySelector<HTMLInputElement>("input[type=email]")?.validity.valid) problems.push("invalid_email");
    const local = localChecks(password);
    setChecks(local);
    if (!local.long) problems.push("password_too_short");
    if (password && !local.mixed) problems.push("password_entirely_numeric");
    if (password !== fields.get("confirmation")) problems.push("mismatch");
    if (problems.length) {
      focusError.current = true;
      setIssues(problems);
      return;
    }
    setBusy(true);
    setIssues([]);
    try {
      const result = await apiJson<Status>("/api/install", {
        ...jsonOptions("POST", { email: fields.get("email"), password }),
        cache: "no-store", redirect: "error", mode: "same-origin",
      });
      if (result?.pending !== false) throw new Error("installation_response_invalid");
    } catch (failure) {
      // Another tab may have finished, or the response may have been lost after commit.
      if (await pending().catch(() => true)) {
        focusError.current = true;
        const errors = installationIssues(failure);
        setServerChecked(errors.some(code => passwordRules.some(([rule]) => rule === code) || code === "invalid_email"));
        setIssues(errors);
        setBusy(false);
        return;
      }
    }
    form.reset();
    clearCsrfToken();
    await navigate("/login", { replace: true });
  }

  return <main className="login">
    <form noValidate ref={formRef} className="loginForm" onSubmit={submit} method="post" autoComplete="off">
      <LoginBrand heading={t("install.heading")} description="Centaeris Workspace" />
      <div className="field">
        <label htmlFor="install-email">{t("install.email")}</label>
        <input id="install-email" type="email" name="email" maxLength={150} autoComplete="username" required disabled={busy}
          aria-invalid={emailError} aria-describedby={emailError ? "email-error" : undefined} onChange={() => edit("email")} />
        {emailError && <small id="email-error" className="error" role="alert">{t("install.invalidEmail")}</small>}
      </div>
      <div className="field">
        <label htmlFor="install-password">{t("loginForm.password")}</label>
        <input id="install-password" type="password" name="password" autoComplete="new-password" minLength={15} maxLength={1024}
          required disabled={busy} aria-invalid={passwordInvalid} aria-describedby="password-help"
          onFocus={() => setExpanded(true)} onChange={event => {
            setChecks(localChecks(event.currentTarget.value));
            edit("password");
          }} />
        <small id="password-help" className="installRules" role={passwordInvalid ? "alert" : undefined}>
          {expanded || passwordInvalid ? passwordRules.map(([code, key]) => {
            const failed = issues.includes(code);
            const passed = code === "password_too_short" ? checks.long
              : code === "password_entirely_numeric" ? checks.mixed : serverChecked;
            return <span key={code} className={failed ? "error" : undefined}>
              <i aria-hidden="true" className={!failed && passed ? "passed" : undefined}>{failed ? "×" : passed ? "✓" : "·"}</i>
              {t(key)}
            </span>;
          }) : t("install.length")}
        </small>
      </div>
      <div className="field">
        <label htmlFor="install-confirm">{t("invitationActivationRoute.confirmPassword")}</label>
        <input id="install-confirm" type="password" name="confirmation" autoComplete="new-password" maxLength={1024} required disabled={busy}
          aria-invalid={mismatch} aria-describedby={mismatch ? "confirmation-error" : undefined} onChange={() => edit("confirmation")} />
        {mismatch && <small id="confirmation-error" className="error" role="alert">{t("invitationActivationRoute.thePasswordsDoNotMatch")}</small>}
      </div>
      {general && <div className="error" role="alert">{t(general)}</div>}
      <button type="submit" className="primary" disabled={busy}>{busy ? t("install.creating") : t("install.submit")}</button>
    </form>
    <OnboardingUtilities />
  </main>;
}
