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
const applications = vi.fn<() => Response>();
const decide = vi.fn<(url: string, body: unknown, csrf: string | null) => Response | Promise<Response>>();
const pending = base + "/manage/applications";
const request = {
  id: "00000000-0000-4000-9000-000000000001", providerId: provider.id, providerName: "Updated sign-in", workspaceId: "team", workspaceName: "Research",
  displayName: "Taylor", loginName: "taylor", subjectHint: "••••4321",
  createdAt: "2026-12-26T00:34:00Z", expiresAt: "2027-01-02T00:34:00Z",
};

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN");
  configureApi({ apiBaseUrl: window.location.origin });
  clearCsrfToken();
  read.mockReset().mockImplementation(() => Response.json({ providers: [provider] }));
  patch.mockReset();
  applications.mockReset().mockImplementation(() => Response.json({ applications: [] }));
  decide.mockReset();
  redirect.mockReset();
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("fetch", async (url: string, options: RequestInit) => {
    const path = new URL(url).pathname;
    if (path === "/api/csrf") return Response.json({ csrfToken: "test-csrf" });
    if (path === base && !options.method) return read();
    if (path === pending && !options.method) return applications();
    if (path.startsWith(pending + "/") && options.method === "POST") {
      return decide(path, JSON.parse(String(options.body)), new Headers(options.headers).get("X-CSRFToken"));
    }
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
  const workspace = { id: "team", name: "Team", role: "owner", featureItems: null };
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

test.each([["通过", "approve"], ["拒绝", "reject"]])("reviewers can %s a single applicant in context", async (label, decision) => {
  const user = userEvent.setup();
  applications.mockReturnValueOnce(Response.json({ applications: [request] }));
  const response = Promise.withResolvers<Response>();
  decide.mockReturnValueOnce(response.promise);
  render(<IdentityProviders redirect={redirect} />);
  const action = await screen.findByRole<HTMLButtonElement>("button", { name: label + " Taylor" });
  expect(screen.getByText("Research")).toBeTruthy();
  expect(screen.getByText("••••4321")).toBeTruthy();
  expect(screen.getByText("taylor")).toBeTruthy();
  expect(screen.getByRole("listitem").textContent).toContain("Updated sign-in");
  await user.dblClick(action);
  expect(action.disabled).toBe(true);
  expect(decide).toHaveBeenCalledExactlyOnceWith(pending + "/" + request.id + "/decision", { decision }, "test-csrf");
  response.resolve(Response.json({ ok: true }));
  await waitFor(() => expect(screen.queryByRole("listitem")).toBeNull());
  expect(screen.queryByText("待审批")).toBeNull();
  expect(patch).not.toHaveBeenCalled();
});

test("returning to an open page includes requests from providers enabled by a second administrator", async () => {
  read.mockReturnValueOnce(Response.json({ providers: [disabled] }));
  render(<IdentityProviders redirect={redirect} />);
  await waitFor(() => expect(applications).toHaveBeenCalledTimes(1));
  expect(screen.queryByText("待审批")).toBeNull();
  const second = {
    ...request, id: "00000000-0000-4000-9000-000000000002", providerId: "another", displayName: "Casey",
  };
  applications.mockReturnValueOnce(Response.json({ applications: [request, second] }));
  document.dispatchEvent(new Event("visibilitychange"));
  await screen.findByRole("button", { name: "通过 Casey" });
  expect(screen.getByRole("button", { name: "通过 Taylor" })).toBeTruthy();
  expect(screen.getByText("Updated sign-in (another)")).toBeTruthy();
  expect(screen.getByText("Updated sign-in (company)")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(decide).not.toHaveBeenCalled();
});

test("a stale decision refreshes without replaying a decision or showing the applicant twice", async () => {
  const user = userEvent.setup();
  applications.mockReturnValueOnce(Response.json({ applications: [request] }));
  decide.mockReturnValueOnce(Response.json({ error: "identity_application_unavailable" }, { status: 409 }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "通过 Taylor" }));
  await screen.findByText("申请已处理或已过期。");
  await waitFor(() => expect(applications).toHaveBeenCalledTimes(2));
  expect(screen.queryByText("Taylor")).toBeNull();
  expect(decide).toHaveBeenCalledTimes(1);
});

test("failed decisions refresh the pending list only on retry and do not replay the write", async () => {
  const user = userEvent.setup();
  applications.mockImplementation(() => Response.json({ applications: [request] }));
  decide.mockReturnValueOnce(Response.json({ error: "failed" }, { status: 500 }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "拒绝 Taylor" }));
  await screen.findByRole("alert");
  expect(screen.queryByText("Taylor")).toBeNull();
  await user.click(screen.getByRole("button", { name: "重试" }));
  await screen.findByText("Taylor");
  expect(decide).toHaveBeenCalledTimes(1);
});

test("unexpected application fields fail closed, and a revoked administrator leaves the page", async () => {
  const user = userEvent.setup();
  applications.mockReturnValueOnce(Response.json({ applications: [{ ...request, subject: "raw" }] }))
    .mockReturnValueOnce(Response.json({ error: "superuser_required" }, { status: 403 }));
  render(<IdentityProviders redirect={redirect} />);
  await screen.findByRole("alert");
  expect(screen.queryByText("Taylor")).toBeNull();
  await user.click(screen.getByRole("button", { name: "重试" }));
  await waitFor(() => expect(redirect).toHaveBeenCalledWith("/settings/security"));
  expect(decide).not.toHaveBeenCalled();
});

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
