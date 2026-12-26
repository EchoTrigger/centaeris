import { apiJson, jsonOptions } from "../api";

export async function startExternalSignIn(providerId: string, returnTo: string, resume = false, signal?: AbortSignal) {
  const result = await apiJson<unknown>(`/api/sso/${encodeURIComponent(providerId)}/login`, {
    ...jsonOptions("POST", resume ? { returnTo, resume: true } : { returnTo }), signal,
  });
  return authorizationUrl(result);
}

export function authorizationUrl(result: unknown) {
  if (!result || typeof result !== "object" || Object.keys(result).length !== 1
    || !("authorizationUrl" in result) || typeof result.authorizationUrl !== "string") {
    throw new Error("sso_login_response_invalid");
  }
  const url = new URL(result.authorizationUrl);
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) throw new Error("sso_login_response_invalid");
  return url.href;
}
