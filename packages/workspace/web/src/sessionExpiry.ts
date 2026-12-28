import { apiJson, clearCsrfToken, isAuthenticationRequired, setAuthenticationRequiredHandler } from "./api";
import { startExternalSignIn } from "./components/externalSignIn";
import { requireLoginUser } from "./loginSessions";

export function safeReturnTo(value: string | null) {
  if (!value || !URL.canParse(value, window.location.origin)) return "/";
  const url = new URL(value, window.location.origin);
  if (url.origin !== window.location.origin || !url.pathname.startsWith("/") || url.pathname.startsWith("//")) return "/";
  for (const key of ["ssoError", "ssoNotice", "code", "state", "ticket", "SAMLResponse", "RelayState", "access_token", "id_token"]) {
    url.searchParams.delete(key);
  }
  const hash = /(?:^#|&)(?:access_token|id_token|code|state)=/i.test(url.hash) ? "" : url.hash;
  const path = url.pathname + url.search + hash;
  return path.length <= 2048 ? path : "/";
}

export async function resumeExternalLogin(provider: string | null, returnTo: string, signal: AbortSignal) {
  if (!provider || !/^[a-z][a-z0-9_-]{0,63}$/.test(provider)) return null;
  clearCsrfToken();
  try {
    return await startExternalSignIn(provider, returnTo, true, signal);
  } catch {
    return null;
  }
}

export function watchLoginExpiry(
  mountedUser: ReturnType<typeof requireLoginUser>,
  prompt: () => void,
  redirect = (url: string) => window.location.replace(url),
) {
  const controller = new AbortController();
  const { signal } = controller;
  let handling = false;
  const remove = setAuthenticationRequiredHandler(async (error, path) => {
    if (handling) return;
    handling = true;
    if (!mountedUser.isExternalLogin || path === "/api/logout" || path.startsWith("/api/account/login-sessions/")) return prompt();

    // Only /api/me can distinguish natural expiry from an explicit revocation.
    let provider = error.expiredProviderId;
    if (path !== "/api/me") {
      try {
        const current = requireLoginUser(await apiJson("/api/me", { signal }));
        if (signal.aborted) return;
        if (current.id !== mountedUser.id) return prompt();
        handling = false;
        return;
      } catch (challenge) {
        if (isAuthenticationRequired(challenge)) provider = challenge.expiredProviderId;
      }
    }
    const destination = await resumeExternalLogin(provider, safeReturnTo(window.location.href), signal);
    if (signal.aborted) return;
    if (destination) redirect(destination);
    else prompt();
  });
  return () => {
    controller.abort();
    remove();
  };
}
