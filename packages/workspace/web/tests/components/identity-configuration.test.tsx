// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { LoaderFunctionArgs } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { clearCsrfToken, configureApi } from "../../src/api";
import { IdentityProviders } from "../../src/components/IdentityProviders";
import { i18n } from "../../src/i18n";
import { providerLoginLoader } from "../../src/routes/providerLogin";

const root = "/api/admin/identity-providers";
const provider = { id: "portal", displayName: "Portal", protocol: "oauth2", enabled: false, isCurrentLogin: false, revision: "b".repeat(64) };
const binding = {
  clientId: "client", authorizeUrl: "https://id.example/authorize", tokenUrl: "https://id.example/token",
  userinfoUrl: "https://id.example/profile", logoutUrl: null,
};
const configuration = {
  ...binding, clientSecretRef: "directory", displayName: "Portal", subjectField: "id", displayNameField: "name",
  scope: "", tokenEndpointAuthMethod: "client_secret_basic", sessionLifetimeSeconds: null,
  workspaceIds: ["one"], showLoginButton: false,
};
const catalog = {
  providers: [{ id: provider.id, revision: provider.revision, owner: "database", configuration }],
  workspaces: [{ id: "one", name: "First" }, { id: "two", name: "Second" }],
  secretRefs: [{ name: "directory", ...binding }], callbackBaseUrl: "https://workspace.example/api/sso/",
};
const post = vi.fn<(path: string, body: unknown) => Response>();
const redirect = vi.fn();
const read = vi.fn<(path: string) => Response>();

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN");
  configureApi({ apiBaseUrl: window.location.origin });
  clearCsrfToken();
  redirect.mockReset();
  post.mockReset();
  read.mockReset().mockImplementation(path => {
    if (path === root) return Response.json({ providers: [provider] });
    if (path === root + "/manage/configuration") return Response.json(catalog);
    if (path === "/api/install/status") return Response.json({ pending: false });
    if (path === "/api/me") return Response.json({ error: "authentication_required" }, { status: 401 });
    throw new Error("unexpected read " + path);
  });
  vi.stubGlobal("fetch", async (url: string, options: RequestInit) => {
    const path = new URL(url).pathname;
    if (path === "/api/csrf") return Response.json({ csrfToken: "form-token" });
    if (!options.method) return read(path);
    expect(options.method).toBe("POST");
    expect(new Headers(options.headers).get("X-CSRFToken")).toBe("form-token");
    return post(path, JSON.parse(String(options.body)));
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const button = (name: string) => screen.getByRole("button", { name });
test("adding a source defaults to visible and only sends the selected reference and workspaces", async () => {
  const user = userEvent.setup();
  read.mockReturnValueOnce(Response.json({ providers: [] }))
    .mockReturnValueOnce(Response.json({ ...catalog, providers: [] }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "添加登录方式" }));
  await user.type(await screen.findByLabelText("登录方式名称"), "Portal");
  await user.type(screen.getByLabelText("来源标识"), "portal");
  expect(screen.getByLabelText<HTMLInputElement>("专用登录链接").value).toBe("https://workspace.example/login/portal");
  expect(screen.getByLabelText<HTMLInputElement>("回调地址").value).toBe("https://workspace.example/api/sso/portal/callback");
  await user.selectOptions(screen.getByLabelText("OAuth 客户端"), "directory");
  await user.type(screen.getByLabelText("用户标识字段"), "id");
  const show = screen.getByLabelText<HTMLInputElement>("在登录页显示");
  expect(show.checked).toBe(true);
  await user.click(button("保存"));
  expect(post).not.toHaveBeenCalled();
  await screen.findByRole("alert");
  await user.click(screen.getByLabelText("First"));
  await user.click(show);
  const data = { id: "portal", revision: null, configuration };
  post.mockReturnValueOnce(Response.json({ ok: true }));
  await user.click(button("测试连接"));
  await screen.findByText("连接成功");
  expect(post).toHaveBeenCalledExactlyOnceWith(root + "/manage/test-connection", data);
  post.mockReturnValueOnce(Response.json({ provider, signedOut: false }));
  await user.click(button("保存"));
  await screen.findByRole("button", { name: "启用 Portal" });
  expect(post).toHaveBeenLastCalledWith(root + "/manage/save", data);
  expect(post).toHaveBeenCalledTimes(2);
});

test("edits retain a failed draft, never start a trial on unsaved settings, and can be cancelled", async () => {
  const user = userEvent.setup();
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  const show = await screen.findByLabelText<HTMLInputElement>("在登录页显示");
  expect(show.checked).toBe(false);
  await user.click(show);
  expect((button("试登录") as HTMLButtonElement).disabled).toBe(true);
  post.mockReturnValueOnce(Response.json({ error: "identity_provider_connection_failed" }, { status: 502 }));
  await user.click(button("保存"));
  await screen.findByRole("alert");
  expect(post).toHaveBeenCalledExactlyOnceWith(root + "/manage/save",
    { id: provider.id, revision: provider.revision, configuration: { ...configuration, showLoginButton: true } });
  expect(show.checked).toBe(true);
  await user.click(button("取消"));
  await user.click(button("设置 Portal"));
  expect((await screen.findByLabelText<HTMLInputElement>("在登录页显示")).checked).toBe(false);
  post.mockReturnValueOnce(Response.json({ authorizationUrl: binding.authorizeUrl }));
  await user.click(button("试登录"));
  await waitFor(() => expect(redirect).toHaveBeenCalledWith(binding.authorizeUrl));
  expect(post).toHaveBeenLastCalledWith(root + "/manage/test-login", { id: provider.id, revision: provider.revision });
});

test("the administrator form rejects unexpected configuration fields before displaying them", async () => {
  const user = userEvent.setup();
  read.mockReturnValueOnce(Response.json({ providers: [provider] })).mockReturnValueOnce(Response.json({
    ...catalog, secretRefs: [{ ...catalog.secretRefs[0], clientSecret: "unexpected" }],
  }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  await screen.findByRole("alert");
  expect(screen.queryByLabelText("OAuth 客户端")).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

function enter() {
  return providerLoginLoader({ request: new Request("https://workspace.example/login/portal?next=/login/portal"),
    params: { providerId: "portal" } } as LoaderFunctionArgs);
}

test("direct links start once and failures return to the ordinary login page without repeating the redirect", async () => {
  post.mockReturnValueOnce(Response.json({ authorizationUrl: binding.authorizeUrl }));
  expect((await enter()).headers.get("Location")).toBe(binding.authorizeUrl);
  expect(post).toHaveBeenCalledExactlyOnceWith("/api/sso/portal/login", { returnTo: "/" });
  post.mockReturnValueOnce(Response.json({ error: "sso_provider_unavailable" }, { status: 404 }));
  expect((await enter()).headers.get("Location")).toBe("/login?ssoError=sso_provider_unavailable");
  expect(post).toHaveBeenCalledTimes(2);
});

test("direct links respect installation and never sign an existing session into a second account", async () => {
  read.mockReturnValueOnce(Response.json({ pending: true }));
  expect((await enter()).headers.get("Location")).toBe("/install");
  read.mockReturnValueOnce(Response.json({ pending: false })).mockReturnValueOnce(Response.json({
    user: { id: "me", email: "member@example.test", isStaff: false, isSuperuser: false, isExternalLogin: false },
  }));
  expect((await enter()).headers.get("Location")).toBe("/");
  expect(post).not.toHaveBeenCalled();
});
