// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { clearCsrfToken, configureApi } from "../../src/api";
import { IdentityProviders } from "../../src/components/IdentityProviders";
import { i18n } from "../../src/i18n";
import SettingsPage from "../../src/routes/SettingsRoute";
import { WORKSPACE_IDENTITY_CACHE_KEY } from "../../src/shell/workspaceIdentityCache";

const base = "/api/admin/identity-providers";
const provider = {
  id: "company", displayName: "Company", protocol: "oauth2", revision: "a".repeat(64),
  enabled: true, isCurrentLogin: false,
};
const disabled = { ...provider, enabled: false, revision: "b".repeat(64) };
const read = vi.fn<() => Response>();
const patch = vi.fn<(url: string, body: unknown, csrf: string | null) => Response>();
const redirect = vi.fn();

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN");
  configureApi({ apiBaseUrl: window.location.origin });
  clearCsrfToken();
  read.mockReset().mockImplementation(() => Response.json({ providers: [provider] }));
  patch.mockReset();
  redirect.mockReset();
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("fetch", async (url: string, options: RequestInit) => {
    const path = new URL(url).pathname;
    if (path === "/api/csrf") return Response.json({ csrfToken: "test-csrf" });
    if (path === base && !options.method) return read();
    if (options.method === "PATCH") {
      return patch(path, JSON.parse(String(options.body)), new Headers(options.headers).get("X-CSRFToken"));
    }
    throw new Error("Unexpected request " + path);
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  sessionStorage.clear();
  localStorage.clear();
});

function openSettings(isSuperuser: boolean, section: string) {
  const workspace = { id: "team", name: "Team", role: "owner" };
  const user = { id: "me", isSuperuser };
  const router = createMemoryRouter([{
    id: "authenticated", loader: () => ({ user }), children: [
      { path: "/w/team/settings/:section", id: "workspace", loader: () => ({ workspace }), element: <SettingsPage /> },
      { path: "/w/team/app", element: <p>Home</p> },
    ],
  }], { initialEntries: ["/w/team/settings/" + section],
    hydrationData: { loaderData: { authenticated: { user }, workspace: { workspace } } } });
  render(<RouterProvider router={router} />);
}

test("platform administrators can reach the same provider page from both navigation controls", async () => {
  openSettings(true, "identity-providers");
  await screen.findByRole("button", { name: "停用 Company" });
  expect(screen.getByRole("heading", { name: "平台" })).toBeTruthy();
  expect(screen.getByRole("link", { name: "统一认证" }).getAttribute("aria-current")).toBe("page");
  expect(screen.getByRole<HTMLOptionElement>("option", { name: "统一认证" }).selected).toBe(true);
});

test("a workspace owner cannot open platform settings by URL", async () => {
  openSettings(false, "identity-providers");
  await screen.findByText("Home");
  expect(read).not.toHaveBeenCalled();
});

test("cancel leaves the provider enabled and enabling needs no second confirmation", async () => {
  const user = userEvent.setup();
  render(<IdentityProviders redirect={redirect} />);
  const button = await screen.findByRole("button", { name: "停用 Company" });
  await user.click(button);
  const dialog = await screen.findByRole("dialog", { name: "停用「Company」？" });
  expect(within(dialog).getByText("通过此方式登录的设备都将退出 Centaeris。")).toBeTruthy();
  await user.click(within(dialog).getByRole("button", { name: "取消" }));
  expect(patch).not.toHaveBeenCalled();
  await user.click(button);
  patch.mockReturnValueOnce(Response.json({ provider: disabled, signedOut: false }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "停用" }));
  expect(patch).toHaveBeenCalledExactlyOnceWith(base + "/company", { revision: provider.revision, enabled: false }, "test-csrf");
  patch.mockReturnValueOnce(Response.json({ provider: { ...provider, revision: "c".repeat(64) }, signedOut: false }));
  await user.click(await screen.findByRole("button", { name: "启用 Company" }));
  await screen.findByRole("button", { name: "停用 Company" });
  expect(patch).toHaveBeenLastCalledWith(base + "/company", { revision: disabled.revision, enabled: true }, "test-csrf");
  expect(redirect).not.toHaveBeenCalled();
});

test("identical names identify the targeted source in the list, confirmation and request", async () => {
  const user = userEvent.setup();
  const other = { ...provider, id: "second" };
  read.mockReturnValueOnce(Response.json({ providers: [provider, other] }));
  patch.mockReturnValueOnce(Response.json({ provider: { ...disabled, id: "second" }, signedOut: false }));
  render(<IdentityProviders />);
  await user.click(await screen.findByRole("button", { name: "停用 Company (second)" }));
  const dialog = await screen.findByRole("dialog", { name: "停用「Company (second)」？" });
  await user.click(within(dialog).getByRole("button", { name: "停用" }));
  await screen.findByRole("button", { name: "启用 Company (second)" });
  expect(screen.getByRole("button", { name: "停用 Company (company)" })).toBeTruthy();
  expect(patch).toHaveBeenCalledExactlyOnceWith(base + "/second", { revision: other.revision, enabled: false }, "test-csrf");
});

test("disabling the current login warns once and clears local identity before leaving", async () => {
  const user = userEvent.setup();
  sessionStorage.setItem(WORKSPACE_IDENTITY_CACHE_KEY, "cached");
  read.mockReturnValueOnce(Response.json({ providers: [{ ...provider, isCurrentLogin: true }] }));
  patch.mockReturnValueOnce(Response.json({ provider: disabled, signedOut: true }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "停用 Company" }));
  const dialog = await screen.findByRole("dialog");
  expect(within(dialog).getByText("通过此方式登录的设备都将退出 Centaeris，包括当前设备。")).toBeTruthy();
  await user.click(within(dialog).getByRole("button", { name: "停用" }));
  await waitFor(() => expect(redirect).toHaveBeenCalledExactlyOnceWith("/login"));
  expect(sessionStorage.getItem(WORKSPACE_IDENTITY_CACHE_KEY)).toBeNull();
});

test("a stale confirmation requires a fresh read and never replays the change", async () => {
  const user = userEvent.setup();
  patch.mockReturnValueOnce(Response.json({ error: "identity_provider_changed" }, { status: 409 }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "停用 Company" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "停用" }));
  await screen.findByRole("alert");
  read.mockReturnValueOnce(Response.json({ providers: [] }));
  await user.click(screen.getByRole("button", { name: i18n.t("agentRunRow.reload") }));
  await screen.findByText("尚未配置登录方式。");
  expect(patch).toHaveBeenCalledTimes(1);
});

test("an unexpected public field is rejected, and losing platform access returns to security", async () => {
  const user = userEvent.setup();
  read.mockReturnValueOnce(Response.json({ providers: [{ ...provider, privateField: "forbidden" }] }));
  render(<IdentityProviders redirect={redirect} />);
  await screen.findByRole("alert");
  expect(screen.queryByText("Company")).toBeNull();
  read.mockReturnValueOnce(Response.json({ error: "superuser_required" }, { status: 403 }));
  await user.click(screen.getByRole("button", { name: "重试" }));
  await waitFor(() => expect(redirect).toHaveBeenCalledWith("/settings/security"));
});
