// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { RouterProvider } from "react-router";
import { createRouter } from "../../src/router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { clearCsrfToken, configureApi, csrfHeaders } from "../../src/api";
import { LoginSessions } from "../../src/components/LoginSessions";
import { SessionExpiredDialog } from "../../src/components/SessionExpiredDialog";
import { i18n } from "../../src/i18n";
import { type LoginSession, requireLoginUser } from "../../src/loginSessions";
import { WORKSPACE_IDENTITY_CACHE_KEY } from "../../src/shell/workspaceIdentityCache";

const current: LoginSession = {
  id: "00000000-0000-4000-9000-000000000001", isCurrent: true, deviceName: "Firefox", providerId: "school", providerName: "University",
  authenticatedAt: "2026-12-24T01:02:03Z", expiresAt: "2026-12-25T01:02:03Z",
  absoluteExpiresAt: "2027-01-01T01:02:03Z", canLogoutUpstream: true,
};
const other: LoginSession = {
  id: "00000000-0000-4000-9000-000000000002", isCurrent: false, deviceName: "Phone", providerId: null, providerName: null,
  authenticatedAt: null, expiresAt: null, absoluteExpiresAt: null, canLogoutUpstream: false,
};
const redirect = vi.fn();
const list = vi.fn<() => Response | Promise<Response>>();
const post = vi.fn<(path: string, body: unknown, csrf: string | null) => Response | Promise<Response>>();
const base = "/api/account/login-sessions";
let csrfCount = 0;

function Devices() {
  const [revision, setRevision] = useState(0);
  return <LoginSessions key={revision} onBack={() => {}} reload={() => setRevision(value => value + 1)} redirect={redirect} />;
}

beforeEach(async () => {
  await i18n.changeLanguage("en");
  clearCsrfToken();
  configureApi({ apiBaseUrl: window.location.origin });
  csrfCount = 0;
  redirect.mockReset();
  list.mockReset().mockImplementation(() => Response.json({ sessions: [current, other] }));
  post.mockReset();
  sessionStorage.setItem(WORKSPACE_IDENTITY_CACHE_KEY, "cached");
  vi.stubGlobal("fetch", async (url: string, options: RequestInit) => {
    const path = new URL(url).pathname;
    if (path === "/api/csrf") return Response.json({ csrfToken: "csrf-" + ++csrfCount });
    if (path === base && !options.method) return list();
    if (options.method === "POST") return post(path, JSON.parse(String(options.body)), new Headers(options.headers).get("X-CSRFToken"));
    throw new Error("Unexpected request " + path);
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

test("login and current-user responses must identify the authentication method", () => {
  const user = { id: "one", email: "one@example.test", displayName: "", canVerifyPassword: true, isStaff: false, isSuperuser: false };
  expect(() => requireLoginUser({ user })).toThrow("login_response_invalid");
  expect(() => requireLoginUser({ user: { ...user, is_external_login: true } })).toThrow("login_response_invalid");
  expect(() => requireLoginUser({ user: { ...user, isExternalLogin: true, extra: true } })).toThrow("login_response_invalid");
  expect(requireLoginUser({ user: { ...user, isExternalLogin: true } }).isExternalLogin).toBe(true);
  const external = { ...user, email: "", displayName: "Lin", canVerifyPassword: false, isExternalLogin: true };
  expect(requireLoginUser({ user: external })).toEqual(external);
  for (const invalid of [{ email: null }, { displayName: 42 }, { canVerifyPassword: "false" }]) {
    expect(() => requireLoginUser({ user: { ...external, ...invalid } })).toThrow("login_response_invalid");
  }
});

test("invalid device data offers retry and never renders untrusted fields or ambiguous current devices", async () => {
  const user = userEvent.setup();
  const pending = Promise.withResolvers<Response>();
  list.mockReturnValueOnce(pending.promise)
    .mockReturnValueOnce(Response.json({ sessions: [current, { ...other, isCurrent: true }] }))
    .mockReturnValueOnce(Response.json({ sessions: [{ ...other, isCurrent: true, deviceName: null }, { ...current, isCurrent: false }] }));
  render(<Devices />);
  expect(screen.getByRole("status").textContent).toBe("Loading…");
  pending.resolve(Response.json({ sessions: [{ ...current, sessionKey: "private-value" }] }));
  await screen.findByRole("alert");
  expect(document.body.textContent).not.toContain("private-value");
  expect(screen.queryByRole("list")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("alert");
  expect(screen.queryByRole("list")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("Unknown device (this device)")).toBeTruthy();
  expect(screen.getByText("Password")).toBeTruthy();
  expect(screen.queryByText(/Sign-in time unknown|No fixed expiry/)).toBeNull();
  expect(screen.queryByText(/Other sessions/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Single sign-out" })).toBeNull();
});

test("the current device stays first and anonymous history can be expanded and revoked individually", async () => {
  const user = userEvent.setup();
  const legacy = { ...other, deviceName: null, id: "00000000-0000-4000-9000-000000000003" };
  list.mockReturnValueOnce(Response.json({ sessions: [other, legacy, current] }));
  post.mockReturnValueOnce(Response.json({ ok: true, signedOut: false }));
  render(<Devices />);
  const summary = await screen.findByText("Other sessions (1)");
  expect(screen.getAllByRole("listitem")[0].textContent).toContain("Firefox (this device)");
  expect(screen.queryByRole("button", { name: "Sign out of Unknown device" })).toBeNull();
  await user.click(summary);
  await user.click(await screen.findByRole("button", { name: "Sign out of Unknown device" }));
  await waitFor(() => expect(screen.queryByText("Other sessions (1)")).toBeNull());
  expect(post.mock.calls).toEqual([[`${base}/${legacy.id}/revoke`, {}, "csrf-1"]]);
  expect(screen.getByText("Phone")).toBeTruthy();
  expect(screen.getByText("Firefox (this device)")).toBeTruthy();
  expect(redirect).not.toHaveBeenCalled();
});

test("a failed single revocation leaves the device available, then removes only that device and restores focus", async () => {
  const user = userEvent.setup();
  post.mockReturnValueOnce(Response.json({ error: "private-error" }, { status: 503 }))
    .mockReturnValueOnce(Response.json({ ok: true, signedOut: false }));
  render(<Devices />);
  const revoke = await screen.findByRole("button", { name: "Sign out of Phone" });
  expect(screen.getByText(/University · Signed in/).textContent).toContain(new Date(current.authenticatedAt!).toLocaleString("en"));
  const expiry = screen.getByText(/^Expires /).textContent;
  expect(expiry).toContain(new Date(current.expiresAt!).toLocaleString("en"));
  expect(expiry).toContain(new Date(current.absoluteExpiresAt!).toLocaleString("en"));
  revoke.focus();
  await user.keyboard("{Enter}");
  expect((await screen.findByRole("alert")).textContent).toBe("Unable to sign out. Please try again.");
  expect(screen.queryByRole("dialog")).toBeNull();
  await user.click(revoke);
  await waitFor(() => expect(screen.queryByText("Phone")).toBeNull());
  expect(post.mock.calls).toEqual(Array(2).fill([`${base}/${other.id}/revoke`, {}, "csrf-1"]));
  expect(screen.getByText("Firefox (this device)")).toBeTruthy();
  expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Signed-in devices" }));
  expect(sessionStorage.getItem(WORKSPACE_IDENTITY_CACHE_KEY)).toBe("cached");
  expect(redirect).not.toHaveBeenCalled();
});

test("a device already revoked elsewhere triggers a fresh list and keeps this browser signed in", async () => {
  const user = userEvent.setup();
  post.mockReturnValueOnce(Response.json({ error: "login_session_not_found" }, { status: 404 }));
  render(<Devices />);
  const revoke = await screen.findByRole("button", { name: "Sign out of Phone" });
  list.mockReturnValueOnce(Response.json({ sessions: [{ ...other, deviceName: "Tablet" }, current] }));
  await user.click(revoke);
  expect(await screen.findByText("Tablet")).toBeTruthy();
  expect(screen.queryByText("Phone")).toBeNull();
  expect(redirect).not.toHaveBeenCalled();
});

test("signing out here clears identity and CSRF and never requests provider logout", async () => {
  const user = userEvent.setup();
  post.mockReturnValueOnce(Response.json({ ok: true, signedOut: true }));
  render(<Devices />);
  await user.click(await screen.findByRole("button", { name: "Sign out of Firefox (this device)" }));
  expect(post.mock.calls).toEqual([[`${base}/${current.id}/revoke`, {}, "csrf-1"]]);
  expect(redirect).toHaveBeenCalledWith("/login");
  expect(sessionStorage.getItem(WORKSPACE_IDENTITY_CACHE_KEY)).toBeNull();
  expect(await csrfHeaders("POST")).toEqual({ "X-CSRFToken": "csrf-2" });
});

test("all devices requires confirmation, keeps failures in the dialog and blocks duplicate submission", async () => {
  const user = userEvent.setup();
  const pending = Promise.withResolvers<Response>();
  post.mockReturnValueOnce(Response.json({ error: "failed" }, { status: 500 })).mockReturnValueOnce(pending.promise);
  render(<Devices />);
  const all = await screen.findByRole("button", { name: "Sign out of all devices" });
  all.focus();
  await user.keyboard("{Enter}");
  const cancel = await screen.findByRole("button", { name: "Cancel" });
  await waitFor(() => expect(document.activeElement).toBe(cancel));
  await user.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(all));
  expect(post).not.toHaveBeenCalled();
  await user.keyboard("{Enter}");
  const dialog = within(await screen.findByRole("dialog", { name: "Sign out of all devices?" }));
  expect(dialog.getByText(/including this one/)).toBeTruthy();
  const confirm = dialog.getByRole("button", { name: "Sign out of all devices" });
  await user.click(confirm);
  await dialog.findByRole("alert");
  expect(redirect).not.toHaveBeenCalled();
  await user.dblClick(confirm);
  await user.keyboard("{Escape}");
  expect(screen.getByRole("dialog")).toBeTruthy();
  expect(post.mock.calls).toEqual(Array(2).fill([base + "/revoke-all", { confirm: true }, "csrf-1"]));
  pending.resolve(Response.json({ ok: true }));
  await waitFor(() => expect(redirect).toHaveBeenCalledWith("/login"));
  expect(sessionStorage.getItem(WORKSPACE_IDENTITY_CACHE_KEY)).toBeNull();
});

test("provider logout waits for local sign-out and uses only the server's HTTPS destination", async () => {
  const user = userEvent.setup();
  const pending = Promise.withResolvers<Response>();
  post.mockReturnValueOnce(pending.promise);
  await i18n.changeLanguage("zh-CN");
  render(<Devices />);
  await user.click(await screen.findByRole("button", { name: "统一退出" }));
  expect(redirect).not.toHaveBeenCalled();
  expect(sessionStorage.getItem(WORKSPACE_IDENTITY_CACHE_KEY)).toBe("cached");
  expect(post.mock.calls).toEqual([[base + "/logout-upstream", {}, "csrf-1"]]);
  pending.resolve(Response.json({ logoutUrl: "https://identity.example/logout" }));
  await waitFor(() => expect(redirect).toHaveBeenCalledWith("https://identity.example/logout"));
  expect(sessionStorage.getItem(WORKSPACE_IDENTITY_CACHE_KEY)).toBeNull();
});

test("a withdrawn provider capability leaves local sign-out available", async () => {
  const user = userEvent.setup();
  post.mockReturnValueOnce(Response.json({ error: "sso_logout_unavailable" }, { status: 409 }));
  render(<Devices />);
  await user.click(await screen.findByRole("button", { name: "Single sign-out" }));
  expect((await screen.findByRole("alert")).textContent).toContain("Single sign-out is unavailable");
  expect(screen.queryByRole("button", { name: "Single sign-out" })).toBeNull();
  expect(screen.getByRole("button", { name: "Sign out of Firefox (this device)" })).toBeTruthy();
  expect(redirect).not.toHaveBeenCalled();
  expect(sessionStorage.getItem(WORKSPACE_IDENTITY_CACHE_KEY)).toBe("cached");
});

test("an invalid logout destination returns to login after local sign-out", async () => {
  const user = userEvent.setup();
  post.mockReturnValueOnce(Response.json({ logoutUrl: "javascript:alert(1)" }));
  render(<Devices />);
  await user.click(await screen.findByRole("button", { name: "Single sign-out" }));
  expect(redirect.mock.calls).toEqual([["/login?ssoError=sso_logout_failed"]]);
  expect(sessionStorage.getItem(WORKSPACE_IDENTITY_CACHE_KEY)).toBeNull();
});

test.each([true, false])("password settings follow local verification capability (%s)", async canVerifyPassword => {
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("fetch", async (url: string) => {
    const path = new URL(url).pathname;
    if (path === "/api/me") return Response.json({ user: {
      id: "one", email: canVerifyPassword ? "one@example.test" : "", displayName: "Lee",
      canVerifyPassword, isStaff: false, isSuperuser: false, isExternalLogin: true,
    } });
    if (path === "/api/workspaces") return Response.json({ workspaces: [] });
    if (path === "/api/account/external-identities") return Response.json({ providers: [], canVerifyPassword });
    if (path === base) return list();
    throw new Error("Unexpected path " + path);
  });
  window.history.replaceState(null, "", "/settings/security");
  const router = createRouter();
  try {
    render(<RouterProvider router={router} />);
    const user = userEvent.setup();
    const manage = await screen.findByRole("button", { name: /^Signed-in devices\s*Manage$/ });
    expect(Boolean(screen.queryByRole("button", { name: "Update password" }))).toBe(canVerifyPassword);
    expect(list).not.toHaveBeenCalled();
    expect(screen.queryByText("External sign-in")).toBeNull();
    manage.focus();
    await user.keyboard("{Enter}");
    await screen.findByRole("button", { name: "Sign out of Firefox (this device)" });
    expect(list).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Back to security" }));
    expect(document.activeElement).toBe(screen.getByRole("button", { name: /^Signed-in devices\s*Manage$/ }));
    expect(screen.queryByText("Phone")).toBeNull();
  } finally {
    router.dispose();
  }
});

test("external sign-in opens on demand, keeps callback feedback and clears cancelled passwords", async () => {
  const user = userEvent.setup();
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("fetch", async (url: string) => {
    const path = new URL(url).pathname;
    if (path === "/api/me") return Response.json({ user: {
      id: "one", email: "one@example.test", displayName: "Lee", canVerifyPassword: true,
      isStaff: false, isSuperuser: false, isExternalLogin: false,
    } });
    if (path === "/api/workspaces") return Response.json({ workspaces: [] });
    if (path === "/api/account/external-identities") return Response.json({
      providers: [{ id: "school", displayName: "University", enabled: true, identity: null }], canVerifyPassword: true,
    });
    throw new Error("Unexpected path " + path);
  });
  window.history.replaceState(null, "", "/settings/security?ssoNotice=linked");
  const router = createRouter();
  try {
    render(<RouterProvider router={router} />);
    const manage = await screen.findByRole("button", { name: /^External sign-in\s*Manage$/ });
    expect(screen.getByText(/^Identity linked/)).toBeTruthy();
    expect(screen.queryByText("University")).toBeNull();
    await user.click(manage);
    expect(screen.getByText("University")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Link account" }));
    await user.type(screen.getByLabelText("Current password"), "cancelled password");
    await user.click(screen.getByRole("button", { name: "Back to security" }));
    const reopened = screen.getByRole("button", { name: /^External sign-in\s*Manage$/ });
    expect(document.activeElement).toBe(reopened);
    expect(screen.queryByText(/^Identity linked/)).toBeNull();
    await user.click(reopened);
    expect(screen.queryByLabelText("Current password")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Link account" }));
    expect((screen.getByLabelText("Current password") as HTMLInputElement).value).toBe("");
  } finally {
    router.dispose();
  }
});

test("revocation while changing settings keeps the external sign-in action available", async () => {
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  let expired = false;
  const challenge = Promise.withResolvers<Response>();
  vi.stubGlobal("fetch", async (url: string) => {
    const path = new URL(url).pathname;
    if (path === "/api/me") {
      if (expired) return challenge.promise;
      return Response.json({ user: { id: "one", email: "one@example.test", displayName: "", canVerifyPassword: true, isStaff: false, isSuperuser: false, isExternalLogin: true } });
    }
    if (path === "/api/workspaces" && !expired) return Response.json({ workspaces: [] });
    return Response.json({ error: "authentication_required" }, { status: 401 });
  });
  window.history.replaceState(null, "", "/settings/general");
  const router = createRouter();
  try {
    render(<RouterProvider router={router} />);
    await screen.findByRole("main", { name: "General" });
    expired = true;
    await userEvent.setup().click(screen.getByRole("link", { name: "Security" }));
    challenge.resolve(Response.json({ error: "authentication_required" }, { status: 401 }));
    expect(await screen.findByRole("button", { name: "Sign in again" })).toBeTruthy();
    expect(screen.queryByLabelText("Password")).toBeNull();
  } finally {
    router.dispose();
  }
});

test("expired external logins restart only on explicit action and preserve the local route without callback parameters", async () => {
  const user = userEvent.setup();
  window.history.replaceState(null, "", "/w/team/app?projectId=one&ticket=secret&ssoError=stale#draft");
  const props = { open: true, user: { id: "user", email: "user@example.test", isExternalLogin: true },
    onReauthenticated: vi.fn(), onContinue: vi.fn(), redirect };
  const view = render(<SessionExpiredDialog {...props} />);
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(redirect).not.toHaveBeenCalled();
  expect(screen.getByText(/may lose unsaved changes/)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Sign in again" }));
  expect(redirect.mock.calls).toEqual([["/login?" + new URLSearchParams({ next: "/w/team/app?projectId=one#draft" })]]);
  view.rerender(<SessionExpiredDialog {...props} user={{ ...props.user, isExternalLogin: false }} />);
  expect(screen.getByLabelText("Password")).toBeTruthy();
  expect(screen.getByText(/unsaved changes are still here/)).toBeTruthy();
  post.mockReturnValueOnce(Response.json({ user: { ...props.user, displayName: "", canVerifyPassword: true, isStaff: false, isSuperuser: false, isExternalLogin: false } }));
  await user.type(screen.getByLabelText("Password"), "test-password");
  await user.click(screen.getByRole("button", { name: "Sign in again" }));
  await screen.findByRole("heading", { name: "You are signed in again" });
  expect(props.onReauthenticated).toHaveBeenCalledTimes(1);
  expect(redirect).toHaveBeenCalledTimes(1);
});
