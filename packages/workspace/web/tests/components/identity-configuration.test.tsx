// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { LoaderFunctionArgs } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { clearCsrfToken, configureApi } from "../../src/api";
import { SsoFeedback } from "../../src/components/ExternalLogin";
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
  allowedAttributes: [], workspaceIds: ["one"], showLoginButton: false, provisioningMode: "linkOnly", targetWorkspaceId: null,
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
    if (!options.method && path === root + "/manage/applications") return Response.json({ applications: [] });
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

test("editing a login button retains provider-approved attributes", async () => {
  const user = userEvent.setup();
  const configured = { ...configuration, allowedAttributes: ["profile.category", "units"] };
  read.mockReturnValueOnce(Response.json({ providers: [provider] })).mockReturnValueOnce(Response.json({
    ...catalog, providers: [{ ...catalog.providers[0], configuration: configured }],
  }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  await user.click(await screen.findByLabelText("在登录页显示"));
  post.mockReturnValueOnce(Response.json({ provider, signedOut: false }));
  await user.click(button("保存"));
  await screen.findByRole("button", { name: "启用 Portal" });
  expect(post).toHaveBeenCalledExactlyOnceWith(root + "/manage/save", {
    id: provider.id, revision: provider.revision, configuration: { ...configured, showLoginButton: true },
  });
});

test("advanced settings validate and save only explicitly selected grouping fields", async () => {
  const user = userEvent.setup();
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  await user.click(await screen.findByText("高级设置"));
  const input = screen.getByLabelText("可用于分组的字段");
  for (const value of ["org.type, org.type", "roles..type", Array.from({ length: 33 }, (_, i) => "a" + i).join(",")]) {
    await user.clear(input);
    await user.type(input, value);
    await user.click(button("保存"));
    expect((await screen.findByRole("alert")).textContent).toContain("32");
    expect(post).not.toHaveBeenCalled();
  }
  await user.clear(input);
  await user.type(input, "org.type， roles");
  post.mockReturnValueOnce(Response.json({ provider, signedOut: false }));
  await user.click(button("保存"));
  await screen.findByRole("button", { name: "启用 Portal" });
  expect(post).toHaveBeenCalledExactlyOnceWith(root + "/manage/save", {
    id: provider.id, revision: provider.revision, configuration: { ...configuration, allowedAttributes: ["org.type", "roles"] },
  });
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

test.each(["automatic", "approval"])("the %s policy joins only the designated eligible workspace", async mode => {
  const user = userEvent.setup();
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  const join = await screen.findByLabelText<HTMLSelectElement>("加入方式");
  expect(join.value).toBe("linkOnly");
  expect(screen.queryByLabelText("加入工作区")).toBeNull();
  await user.selectOptions(join, mode);
  const target = screen.getByLabelText<HTMLSelectElement>("加入工作区");
  expect(target.value).toBe("one");
  expect((button("试登录") as HTMLButtonElement).disabled).toBe(true);
  await user.click(screen.getByRole("checkbox", { name: "Second" }));
  expect(target.value).toBe("one");
  await user.click(screen.getByRole("checkbox", { name: "First" }));
  expect(target.value).toBe("");
  await user.click(button("保存"));
  expect(post).not.toHaveBeenCalled();
  await user.selectOptions(target, "two");
  post.mockReturnValueOnce(Response.json({ provider, signedOut: false }));
  await user.click(button("保存"));
  await screen.findByRole("button", { name: "启用 Portal" });
  expect(post).toHaveBeenCalledExactlyOnceWith(root + "/manage/save", {
    id: provider.id, revision: provider.revision,
    configuration: { ...configuration, workspaceIds: ["two"], provisioningMode: mode, targetWorkspaceId: "two" },
  });
});

test("switching an approval policy back to linked accounts clears the join destination", async () => {
  const user = userEvent.setup();
  read.mockReturnValueOnce(Response.json({ providers: [provider] })).mockReturnValueOnce(Response.json({
    ...catalog, providers: [{ ...catalog.providers[0], configuration: {
      ...configuration, provisioningMode: "approval", targetWorkspaceId: "one",
    } }],
  }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  const mode = await screen.findByLabelText<HTMLSelectElement>("加入方式");
  expect(mode.value).toBe("approval");
  await user.selectOptions(mode, "linkOnly");
  expect(screen.queryByLabelText("加入工作区")).toBeNull();
  post.mockReturnValueOnce(Response.json({ provider, signedOut: false }));
  await user.click(button("保存"));
  await screen.findByRole("button", { name: "启用 Portal" });
  expect(post).toHaveBeenCalledExactlyOnceWith(root + "/manage/save", {
    id: provider.id, revision: provider.revision, configuration,
  });
});

test.each([
  { provisioningMode: "approval", targetWorkspaceId: "two" },
  { provisioningMode: "automatic", targetWorkspaceId: null },
  { provisioningMode: "linkOnly", targetWorkspaceId: "one" },
  { provisioningMode: "unknown", targetWorkspaceId: null },
  { allowedAttributes: ["name", "name"] },
  { allowedAttributes: ["profile..name"] },
  { allowedAttributes: [false] },
])("invalid joining settings are rejected before editing %o", async invalid => {
  const user = userEvent.setup();
  read.mockReturnValueOnce(Response.json({ providers: [provider] })).mockReturnValueOnce(Response.json({
    ...catalog, providers: [{ ...catalog.providers[0], configuration: { ...configuration, ...invalid } }],
  }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  await screen.findByRole("alert");
  expect(screen.queryByLabelText("加入方式")).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

test("provisioning outcomes show a local message and never echo callback details", () => {
  const { rerender } = render(<SsoFeedback search="?ssoError=sso_approval_pending&subject=private" />);
  expect(screen.getByRole("status").textContent).toBe("等待审批。");
  rerender(<SsoFeedback search="?ssoError=sso_approval_rejected&subject=private" />);
  expect(screen.getByRole("alert").textContent).toBe("加入申请未通过。");
  rerender(<SsoFeedback search="?ssoError=sso_provisioning_conflict&subject=private" />);
  expect(screen.getByRole("alert").textContent).toBe("请先登录已有账号，再关联此登录方式。");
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
    user: { id: "me", email: "member@example.test", displayName: "", canVerifyPassword: true, isStaff: false, isSuperuser: false, isExternalLogin: false },
  }));
  expect((await enter()).headers.get("Location")).toBe("/");
  expect(post).not.toHaveBeenCalled();
});
