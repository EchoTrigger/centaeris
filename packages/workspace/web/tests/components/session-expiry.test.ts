// @vitest-environment jsdom
import { act } from "@testing-library/react";
import { matchRoutes } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { apiJson, clearCsrfToken, configureApi, csrfHeaders, jsonOptions } from "../../src/api";
import { createRouter } from "../../src/router";
import { safeReturnTo, watchLoginExpiry } from "../../src/sessionExpiry";
import { createChatDraft } from "../../src/shell/workspaceChatState";

const providerLogin = "https://identity.example/authorize?state=opaque";
const mountedUser = { id: "alice", email: "alice@example.test", displayName: "", canVerifyPassword: true, isStaff: false, isSuperuser: false, isExternalLogin: true };
const requests: string[] = [];
const redirect = vi.fn();
const prompt = vi.fn();
const authorize = vi.fn<(body: unknown, csrf: string | null) => Response | Promise<Response>>();
const me = vi.fn<() => Response>();
let dispose: (() => void) | undefined;
let csrfCount = 0;

function challenge(provider?: string) {
  return Response.json({ error: "authentication_required" }, {
    status: 401, headers: provider ? { "X-Centaeris-Expired-Provider": provider } : {},
  });
}

beforeEach(() => {
  configureApi({ apiBaseUrl: window.location.origin });
  clearCsrfToken();
  csrfCount = 0;
  requests.length = 0;
  redirect.mockReset();
  prompt.mockReset();
  me.mockReset().mockImplementation(() => challenge("school"));
  authorize.mockReset().mockImplementation(() => Response.json({ authorizationUrl: providerLogin }));
  window.history.replaceState(null, "", "/w/team/app?projectId=one&ticket=secret#draft");
  vi.stubGlobal("fetch", async (url: string, options: RequestInit) => {
    const path = new URL(url).pathname;
    requests.push(path);
    if (path === "/api/me") return me();
    if (path === "/api/install/status") return Response.json({ pending: false });
    if (path === "/api/csrf") return Response.json({ csrfToken: "csrf-" + ++csrfCount });
    if (path === "/api/sso/school/login" && options.method === "POST") {
      return authorize(JSON.parse(String(options.body)), new Headers(options.headers).get("X-CSRFToken"));
    }
    if (path === "/api/workspaces" || path === "/api/action" || path.startsWith("/api/account/login-sessions/")) {
      return challenge("ignore-other-headers");
    }
    throw new Error("Unexpected request " + path);
  });
});

afterEach(() => {
  dispose?.();
  dispose = undefined;
  vi.unstubAllGlobals();
  sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

async function loadProtectedPage() {
  window.history.replaceState(null, "", "/login");
  const router = createRouter();
  try {
    const path = "/settings/security?workspaceId=team&code=private";
    const matches = matchRoutes(router.routes, path);
    const loader = matches?.find(match => match.route.id === "authenticated")?.route.loader;
    if (typeof loader !== "function") throw new Error("Authenticated loader missing");
    try {
      await loader({ request: new Request(new URL(path, window.location.origin)), params: {}, context: {} });
    } catch (response) {
      if (response instanceof Response && response.status === 302) return response.headers.get("Location");
      throw response;
    }
    throw new Error("Expected a redirect");
  } finally {
    router.dispose();
  }
}

test("a protected deep link returns to the original provider only on natural expiry", async () => {
  expect(await loadProtectedPage()).toBe(providerLogin);
  expect(authorize.mock.calls).toEqual([[{ returnTo: "/settings/security?workspaceId=team", resume: true }, "csrf-1"]]);
  me.mockImplementation(() => challenge());
  const destination = await loadProtectedPage();
  expect(destination).toBe("/login?" + new URLSearchParams({ next: "/settings/security?workspaceId=team" }));
  expect(authorize).toHaveBeenCalledTimes(1);
});

test("a denied automatic attempt returns to manual login with no provider redirect loop", async () => {
  authorize.mockReturnValueOnce(Response.json({ error: "sso_state_invalid" }, { status: 400 }));
  const destination = new URL((await loadProtectedPage())!, window.location.origin);
  expect(destination.pathname).toBe("/login");
  expect(destination.searchParams.get("next")).toBe("/settings/security?workspaceId=team");
  expect(destination.searchParams.has("ssoError")).toBe(true);
  expect(authorize).toHaveBeenCalledTimes(1);
});

test("concurrent expiry starts once with fresh CSRF, preserving this tab's chat draft without replaying failed writes", async () => {
  await csrfHeaders("POST");
  createChatDraft("alice", "team", "composer").setDraft("Pending question");
  dispose = watchLoginExpiry(mountedUser, prompt, redirect);
  await Promise.all([
    expect(apiJson("/api/action", jsonOptions("POST", { changes: true }))).rejects.toThrow("authentication_required"),
    expect(apiJson("/api/workspaces")).rejects.toThrow("authentication_required"),
  ]);
  await vi.waitFor(() => expect(redirect).toHaveBeenCalledWith(providerLogin));
  expect(authorize.mock.calls).toEqual([[{ resume: true, returnTo: "/w/team/app?projectId=one#draft" }, "csrf-2"]]);
  expect(me).toHaveBeenCalledTimes(1);
  expect(requests.filter(path => path === "/api/action")).toHaveLength(1);
  expect(createChatDraft("alice", "team", "composer").getSnapshot()).toBe("Pending question");
  expect(createChatDraft("other", "team", "composer").getSnapshot()).toBe("");
  expect(prompt).not.toHaveBeenCalled();
});

test.each([
  { name: "a different signed-in account", user: { ...mountedUser, id: "bob", email: "bob@example.test" } },
  { name: "an incomplete current user", user: { id: mountedUser.id } },
])("a rejected write prompts for explicit login if the probe returns $name", async ({ user }) => {
  me.mockReturnValueOnce(Response.json({ user }));
  dispose = watchLoginExpiry(mountedUser, prompt, redirect);
  await expect(apiJson("/api/action", jsonOptions("POST", { changes: true }))).rejects.toThrow("authentication_required");
  await vi.waitFor(() => expect(prompt).toHaveBeenCalledTimes(1));
  expect(redirect).not.toHaveBeenCalled();
  expect(requests).toEqual(["/api/csrf", "/api/action", "/api/me"]);
});

test("a matching user keeps working after a stale 401 and can still be challenged later", async () => {
  me.mockReturnValueOnce(Response.json({ user: mountedUser })).mockReturnValueOnce(challenge());
  dispose = watchLoginExpiry(mountedUser, prompt, redirect);
  await act(async () => {
    await expect(apiJson("/api/action", jsonOptions("POST", { changes: true }))).rejects.toThrow("authentication_required");
  });
  expect(requests).toEqual(["/api/csrf", "/api/action", "/api/me"]);
  expect(prompt).not.toHaveBeenCalled();
  await expect(apiJson("/api/workspaces")).rejects.toThrow("authentication_required");
  await vi.waitFor(() => expect(prompt).toHaveBeenCalledTimes(1));
  expect(me).toHaveBeenCalledTimes(2);
  expect(redirect).not.toHaveBeenCalled();
});

test.each([true, false])("a revoked session prompts for explicit login without contacting a provider (external %s)", async external => {
  me.mockImplementation(() => challenge());
  dispose = watchLoginExpiry({ ...mountedUser, isExternalLogin: external }, prompt, redirect);
  await expect(apiJson("/api/workspaces")).rejects.toThrow("authentication_required");
  await vi.waitFor(() => expect(prompt).toHaveBeenCalledTimes(1));
  expect(me).toHaveBeenCalledTimes(external ? 1 : 0);
  expect(authorize).not.toHaveBeenCalled();
  expect(redirect).not.toHaveBeenCalled();
});

test("a rejected logout never sends the browser back to its provider", async () => {
  dispose = watchLoginExpiry(mountedUser, prompt, redirect);
  await expect(apiJson("/api/account/login-sessions/logout-upstream", jsonOptions("POST", {}))).rejects.toThrow("authentication_required");
  expect(prompt).toHaveBeenCalledTimes(1);
  expect(me).not.toHaveBeenCalled();
  expect(authorize).not.toHaveBeenCalled();
  expect(redirect).not.toHaveBeenCalled();
});

test("an unavailable provider prompts once and never auto-retries or follows malformed URLs", async () => {
  authorize.mockReturnValueOnce(Response.json({ authorizationUrl: "javascript:alert(1)" }));
  dispose = watchLoginExpiry(mountedUser, prompt, redirect);
  await expect(apiJson("/api/me")).rejects.toThrow("authentication_required");
  await vi.waitFor(() => expect(prompt).toHaveBeenCalledTimes(1));
  await expect(apiJson("/api/workspaces")).rejects.toThrow("authentication_required");
  expect(authorize).toHaveBeenCalledTimes(1);
  expect(redirect).not.toHaveBeenCalled();
});

test("return targets reject cross-site URLs and omit provider callback parameters", () => {
  expect(safeReturnTo("https://unrelated.example/work")).toBe("/");
  expect(safeReturnTo("//unrelated.example")).toBe("/");
  expect(safeReturnTo(window.location.origin + "//unrelated.example")).toBe("/");
  expect(safeReturnTo("/w/team/app?projectId=one&state=opaque&code=secret#access_token=secret")).toBe("/w/team/app?projectId=one");
});
