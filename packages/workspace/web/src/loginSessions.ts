import { apiJson, jsonOptions } from "./api";

const sessionsPath = "/api/account/login-sessions";

export type LoginSession = {
  id: string;
  isCurrent: boolean;
  deviceName: string | null;
  providerId: string | null;
  providerName: string | null;
  authenticatedAt: string | null;
  expiresAt: string | null;
  absoluteExpiresAt: string | null;
  canLogoutUpstream: boolean;
};

function hasFields(value: unknown, ...keys: string[]): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value)
    && Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
}

export function requireLoginUser(value: unknown) {
  if (!hasFields(value, "user") || !hasFields(value.user, "id", "email", "displayName", "canVerifyPassword", "isStaff", "isSuperuser", "isExternalLogin")) {
    throw new Error("login_response_invalid");
  }
  const { id, email, displayName, canVerifyPassword, isStaff, isSuperuser, isExternalLogin } = value.user;
  if (typeof id !== "string" || !id || typeof email !== "string" || typeof displayName !== "string"
    || typeof canVerifyPassword !== "boolean"
    || typeof isStaff !== "boolean" || typeof isSuperuser !== "boolean" || typeof isExternalLogin !== "boolean") {
    throw new Error("login_response_invalid");
  }
  return { id, email, displayName, canVerifyPassword, isStaff, isSuperuser, isExternalLogin };
}

const nullableText = (value: unknown) => value === null || (typeof value === "string" && value.trim() !== "");
const nullableDate = (value: unknown) => value === null || (typeof value === "string" && Number.isFinite(Date.parse(value)));

function isLoginSession(value: unknown): value is LoginSession {
  return hasFields(value, "id", "isCurrent", "deviceName", "providerId", "providerName", "authenticatedAt",
    "expiresAt", "absoluteExpiresAt", "canLogoutUpstream")
    && typeof value.id === "string" && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value.id)
    && typeof value.isCurrent === "boolean" && typeof value.canLogoutUpstream === "boolean"
    && nullableText(value.deviceName) && nullableText(value.providerId) && nullableText(value.providerName)
    && (value.providerId !== null || (!value.canLogoutUpstream && value.providerName === null))
    && nullableDate(value.authenticatedAt) && nullableDate(value.expiresAt) && nullableDate(value.absoluteExpiresAt);
}

export async function listLoginSessions(signal: AbortSignal): Promise<LoginSession[]> {
  const result = await apiJson<unknown>(sessionsPath, { signal });
  if (!hasFields(result, "sessions") || !Array.isArray(result.sessions) || !result.sessions.every(isLoginSession)
    || result.sessions.filter(session => session.isCurrent).length !== 1
    || new Set(result.sessions.map(session => session.id)).size !== result.sessions.length) {
    throw new Error("login_sessions_invalid");
  }
  return result.sessions;
}

export async function revokeLoginSession(id: string) {
  const result = await apiJson<unknown>(`${sessionsPath}/${encodeURIComponent(id)}/revoke`, jsonOptions("POST", {}));
  if (!hasFields(result, "ok", "signedOut") || result.ok !== true || typeof result.signedOut !== "boolean") {
    throw new Error("login_session_revocation_invalid");
  }
  return result.signedOut;
}

export async function revokeAllLoginSessions() {
  const result = await apiJson<unknown>(`${sessionsPath}/revoke-all`, jsonOptions("POST", { confirm: true }));
  if (!hasFields(result, "ok") || result.ok !== true) throw new Error("login_session_revocation_invalid");
}

export async function logoutUpstream() {
  const result = await apiJson<unknown>(`${sessionsPath}/logout-upstream`, jsonOptions("POST", {}));
  if (hasFields(result, "logoutUrl") && typeof result.logoutUrl === "string" && URL.canParse(result.logoutUrl)) {
    const url = new URL(result.logoutUrl);
    if (url.protocol === "https:" && !url.username && !url.password) return url.href;
  }
  // A successful response ends the local session even if the redirect is unusable.
  return "/login?ssoError=sso_logout_failed";
}
