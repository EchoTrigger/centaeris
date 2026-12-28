// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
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
const post = vi.fn<(path: string, body: unknown) => Response | Promise<Response>>();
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
const oidc = { protocol: "oidc", issuer: "https://id.example", clientId: "public", logoutUrl: null };
const saml = { protocol: "saml", idpEntityId: "urn:example:idp", ssoUrl: "https://id.example/sso", sloUrl: null, logoutUrl: null };
const cas = { protocol: "cas", serverUrl: "https://id.example/cas/", logoutUrl: null };
const references = [
  ...catalog.secretRefs, { name: "tenant", ...oidc }, { name: "campus", ...cas }, { name: "company", ...saml },
];

async function startAdding() {
  const user = userEvent.setup();
  read.mockReturnValueOnce(Response.json({ providers: [] }))
    .mockReturnValueOnce(Response.json({ ...catalog, providers: [], secretRefs: references }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "添加登录方式" }));
  const protocol = await screen.findByLabelText<HTMLSelectElement>("认证协议");
  expect(protocol.value).toBe("oidc");
  expect(screen.queryByText("人员同步")).toBeNull();
  await user.type(screen.getByLabelText("登录方式名称"), "Portal");
  await user.type(screen.getByLabelText("来源标识"), "portal");
  await user.click(screen.getByLabelText("First"));
  return { protocol, user };
}

test("back leaves an unsaved sign-in method and restores the list and keyboard focus", async () => {
  const user = userEvent.setup();
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "添加登录方式" }));
  const name = await screen.findByLabelText("登录方式名称");
  expect(document.activeElement).toBe(screen.getByRole("heading", { name: "添加登录方式" }));
  expect(screen.queryByRole("button", { name: "设置 Portal" })).toBeNull();
  expect(screen.queryByRole("button", { name: "启用 Portal" })).toBeNull();
  await user.type(name, "Example");
  await user.click(button("返回统一认证"));
  expect(document.activeElement).toBe(button("添加登录方式"));
  expect(screen.queryByLabelText("登录方式名称")).toBeNull();
  await user.click(button("设置 Portal"));
  await screen.findByLabelText("认证协议");
  expect(document.activeElement).toBe(screen.getByRole("heading", { name: "Portal" }));
  await user.tab({ shift: true });
  expect(document.activeElement).toBe(button("返回统一认证"));
  await user.keyboard("{Enter}");
  expect(document.activeElement).toBe(button("设置 Portal"));
  expect(post).not.toHaveBeenCalled();
});

test.each([
  { ref: "tenant", label: "OIDC 客户端", config: { ...oidc, scope: "openid profile", tokenEndpointAuthMethod: "client_secret_basic" } },
  { ref: "company", label: "SAML 配置", config: saml },
  { ref: "campus", label: "CAS 服务", config: { ...cas, casVersion: "3.0" } },
  { ref: "campus", label: "CAS 服务", config: { ...cas, casVersion: "2.0" } },
])("create, reload and edit $config.protocol with only its own options", async ({ ref, label, config }) => {
  const { protocol, user } = await startAdding();
  if (config.protocol !== "oidc") await user.selectOptions(protocol, config.protocol);
  expect(screen.queryByLabelText("用户标识字段")).toBeNull();
  const clients = screen.getByLabelText<HTMLSelectElement>(label);
  expect([...clients.options].map(option => option.value)).toEqual(["", ref]);
  await user.selectOptions(clients, ref);
  const metadata = screen.queryByLabelText<HTMLInputElement>("元数据地址");
  if (config.protocol === "saml") {
    expect(metadata?.readOnly).toBe(true);
    expect(metadata?.value).toBe(catalog.callbackBaseUrl + "portal/metadata");
  } else expect(metadata).toBeNull();
  if ("casVersion" in config) {
    const version = screen.getByLabelText<HTMLSelectElement>("CAS 版本");
    expect(version.value).toBe("3.0");
    await user.selectOptions(version, config.casVersion);
  }
  if (config.protocol !== "oidc") {
    expect(screen.queryByLabelText("授权范围")).toBeNull();
    expect(screen.queryByLabelText("客户端认证方式")).toBeNull();
  }
  const settings = {
    ...config, clientSecretRef: ref, displayName: "Portal", displayNameField: "name", allowedAttributes: [],
    provisioningMode: "linkOnly", targetWorkspaceId: null, workspaceIds: ["one"], sessionLifetimeSeconds: null, showLoginButton: true,
  };
  const update = { provider: { ...provider, protocol: config.protocol }, signedOut: false };
  post.mockImplementation(() => Response.json(update));
  await user.click(button("保存"));
  expect(post).toHaveBeenCalledExactlyOnceWith(root + "/manage/save", { id: "portal", revision: null, configuration: settings });
  read.mockReturnValueOnce(Response.json({ ...catalog, providers: [{ ...catalog.providers[0], configuration: settings }], secretRefs: references }));
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  const locked = await screen.findByLabelText<HTMLSelectElement>("认证协议");
  expect(locked.value).toBe(config.protocol);
  expect(locked.disabled).toBe(true);
  await user.click(screen.getByLabelText("在登录页显示"));
  await user.click(button("保存"));
  expect(post).toHaveBeenLastCalledWith(root + "/manage/save", {
    id: "portal", revision: provider.revision, configuration: { ...settings, showLoginButton: false },
  });
});

test("deployment-managed SAML exposes registration URLs and a trial without an editable configuration", async () => {
  const user = userEvent.setup();
  read.mockReturnValueOnce(Response.json({ providers: [{ ...provider, protocol: "saml" }] }))
    .mockReturnValueOnce(Response.json({
      ...catalog, providers: [{ ...catalog.providers[0], owner: "deployment", configuration: null }], secretRefs: [],
    }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  const metadata = await screen.findByLabelText<HTMLInputElement>("元数据地址");
  expect(metadata.value).toBe(catalog.callbackBaseUrl + "portal/metadata");
  expect(screen.getByLabelText<HTMLInputElement>("回调地址").value).toBe(catalog.callbackBaseUrl + "portal/callback");
  expect(screen.queryByLabelText("SAML 配置")).toBeNull();
  expect(screen.queryByRole("button", { name: "保存" })).toBeNull();
  post.mockReturnValueOnce(Response.json({ authorizationUrl: saml.ssoUrl }));
  await user.click(button("试登录"));
  await waitFor(() => expect(redirect).toHaveBeenCalledWith(saml.ssoUrl));
  expect(post).toHaveBeenCalledExactlyOnceWith(root + "/manage/test-login", { id: provider.id, revision: provider.revision });
});

test("switching protocol clears the old binding, connection result and incompatible values", async () => {
  const { protocol, user } = await startAdding();
  await user.selectOptions(screen.getByLabelText("OIDC 客户端"), "tenant");
  post.mockReturnValueOnce(Response.json({ ok: true }));
  await user.click(button("测试连接"));
  await screen.findByText("连接成功");
  await user.selectOptions(protocol, "oauth2");
  expect(screen.queryByText("连接成功")).toBeNull();
  expect((button("保存") as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByLabelText<HTMLInputElement>("授权范围").value).toBe("");
  protocol.focus();
  await user.tab();
  expect(document.activeElement).toBe(screen.getByLabelText("登录方式名称"));
  await user.selectOptions(protocol, "cas");
  await user.selectOptions(screen.getByLabelText("CAS 服务"), "campus");
  await user.click(screen.getByText("高级设置"));
  await user.type(screen.getByLabelText("可用于分组的字段"), "org.type");
  await user.click(button("保存"));
  expect((await screen.findByRole("alert")).textContent).toContain("CAS");
  expect(post).toHaveBeenCalledTimes(1);
});

test.each([
  { ...saml, spPrivateKey: "unexpected" }, { ...cas, clientId: "unexpected" }, { ...oidc, protocol: "unknown" },
  { ...oidc, tokenEndpointAuthMethod: "client_secret_post" }, { ...saml, sloUrl: false },
])("reject unknown or private fields in %o", async reference => {
  const user = userEvent.setup();
  read.mockReturnValueOnce(Response.json({ providers: [] })).mockReturnValueOnce(Response.json({
    ...catalog, providers: [], secretRefs: [{ name: "test", ...reference }],
  }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "添加登录方式" }));
  await screen.findByRole("alert");
  expect(screen.queryByLabelText("认证协议")).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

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
  await user.selectOptions(screen.getByLabelText("认证协议"), "oauth2");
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

const directoryPath = root + "/portal/directory";
const directory = {
  providerRevision: provider.revision, activationRevision: "a".repeat(64),
  revision: "1".repeat(64), baseUrl: "https://workspace.example/api/scim/v2", managed: false, hasToken: false,
  lastSyncAt: null, userCount: 0, groupCount: 0, linkedCount: 0, unmatchedCount: 0, conflictCount: 0,
};
const connected = { ...directory, activationRevision: "d".repeat(64), revision: "2".repeat(64), hasToken: true, userCount: 2,
  linkedCount: 1, groupCount: 1, lastSyncAt: "2026-01-19T12:00:00Z" };

async function openDirectory(data: unknown, protocol = "oidc", enabled = true) {
  const user = userEvent.setup();
  read.mockReturnValueOnce(Response.json({ providers: [{ ...provider, protocol, enabled }] }))
    .mockReturnValueOnce(Response.json({ ...catalog, providers: [
      { ...catalog.providers[0], owner: "deployment", configuration: null },
    ] }))
    .mockReturnValueOnce(Response.json(data));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  const summary = await screen.findByText("人员同步");
  expect(read).not.toHaveBeenCalledWith(directoryPath);
  await user.click(summary);
  await waitFor(() => expect(read).toHaveBeenCalledWith(directoryPath));
  return user;
}

test("a directory update blocks both exits until its result is known", async () => {
  const user = await openDirectory(directory);
  const update = Promise.withResolvers<Response>();
  post.mockReturnValueOnce(update.promise);
  await user.click(await screen.findByRole("button", { name: "生成令牌" }));
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
  const back = button("返回统一认证") as HTMLButtonElement;
  expect(back.disabled).toBe(true);
  await user.click(back);
  await user.click(button("取消"));
  expect(screen.queryByRole("button", { name: "设置 Portal" })).toBeNull();
  update.resolve(Response.json({ error: "directory_changed" }, { status: 409 }));
  await screen.findByRole("alert");
  expect(back.disabled).toBe(false);
  await user.click(back);
  expect(document.activeElement).toBe(button("设置 Portal"));
  expect(post).toHaveBeenCalledTimes(1);
});

test("directory credentials are scoped to the saved method and disappear on collapse", async () => {
  const user = await openDirectory(directory);
  const url = await screen.findByLabelText<HTMLInputElement>("SCIM 地址");
  expect(url.value).toBe(directory.baseUrl);
  expect(url.readOnly).toBe(true);
  await user.click(button("复制地址"));
  expect(await navigator.clipboard.readText()).toBe(directory.baseUrl);
  expect((button("启用目录管理") as HTMLButtonElement).disabled).toBe(true);
  const next = { ...directory, hasToken: true, revision: "2".repeat(64) };
  post.mockReturnValueOnce(Response.json({ directory: next, token: "issued-once" }));
  await user.click(button("生成令牌"));
  expect(post).toHaveBeenCalledExactlyOnceWith(directoryPath, { action: "rotate", revision: directory.revision });
  await user.click(await screen.findByRole("button", { name: "复制令牌" }));
  expect(await navigator.clipboard.readText()).toBe("issued-once");
  expect((button("启用目录管理") as HTMLButtonElement).disabled).toBe(true);
  const summary = screen.getByText("人员同步");
  await user.click(summary);
  await waitFor(() => expect(screen.queryByDisplayValue("issued-once")).toBeNull());
  read.mockReturnValueOnce(Response.json(next));
  await user.click(summary);
  await screen.findByRole("button", { name: "轮换令牌" });
  expect(screen.queryByDisplayValue("issued-once")).toBeNull();
  expect(post).toHaveBeenCalledTimes(1);
});

test.each(["返回统一认证", "取消"])("leaving a stale configuration with %s reloads and focuses its updated row", async action => {
  const user = userEvent.setup();
  const latest = { ...provider, displayName: "Updated", revision: "c".repeat(64) };
  read.mockReturnValueOnce(Response.json({ providers: [provider] }))
    .mockReturnValueOnce(Response.json({ ...catalog, providers: [{ ...catalog.providers[0], revision: latest.revision }] }))
    .mockReturnValueOnce(Response.json({ providers: [latest] }));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  expect((await screen.findByRole("alert")).textContent).toContain("登录方式已变更");
  await user.click(button(action));
  const updated = await screen.findByRole("button", { name: "设置 Updated" });
  expect(document.activeElement).toBe(updated);
  expect(post).not.toHaveBeenCalled();
});

test("opening the directory under a stale sign-in method cannot administer a new configuration", async () => {
  const replaced = { ...connected, providerRevision: "c".repeat(64) };
  const user = await openDirectory(replaced);
  expect((await screen.findByRole("alert")).textContent).toBe("登录方式已变更，请重新加载。");
  expect(screen.queryByLabelText("SCIM 地址")).toBeNull();
  expect(screen.queryByRole("button", { name: "启用目录管理" })).toBeNull();
  expect(screen.queryByRole("button", { name: "轮换令牌" })).toBeNull();
  expect(screen.queryByRole("button", { name: "重新读取" })).toBeNull();
  const latest = { ...provider, displayName: "Updated", protocol: "oidc", enabled: true, revision: replaced.providerRevision };
  read.mockReturnValueOnce(Response.json({ providers: [latest] }))
    .mockReturnValueOnce(Response.json({ ...catalog, providers: [
      { id: latest.id, revision: latest.revision, owner: "deployment", configuration: null },
    ] }))
    .mockReturnValueOnce(Response.json(replaced));
  await user.click(button("取消"));
  await user.click(await screen.findByRole("button", { name: "设置 Updated" }));
  await user.click(await screen.findByText("人员同步"));
  expect((await screen.findByRole<HTMLButtonElement>("button", { name: "启用目录管理" })).disabled).toBe(false);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

test("an update for another provider revision never displays the returned token", async () => {
  const user = await openDirectory(directory);
  post.mockReturnValueOnce(Response.json({
    directory: { ...connected, providerRevision: "e".repeat(64) }, token: "unexpected-secret",
  }));
  await user.click(await screen.findByRole("button", { name: "生成令牌" }));
  expect((await screen.findByRole("alert")).textContent).toBe("登录方式已变更，请重新加载。");
  expect(screen.queryByDisplayValue("unexpected-secret")).toBeNull();
  expect(screen.queryByRole("button", { name: "复制令牌" })).toBeNull();
  expect(screen.queryByRole("button", { name: "重新读取" })).toBeNull();
  expect(screen.queryByRole("button", { name: "生成令牌" })).toBeNull();
  expect(post).toHaveBeenCalledExactlyOnceWith(directoryPath, { action: "rotate", revision: directory.revision });
});

test.each([
  { providerRevision: "B".repeat(64) },
  { activationRevision: "A".repeat(64) },
  { activationRevision: undefined },
])("invalid directory revisions prevent editing %o", async invalid => {
  await openDirectory({ ...connected, ...invalid });
  expect((await screen.findByRole("alert")).textContent).toContain("无法读取人员同步设置");
  expect(screen.queryByRole("button", { name: "启用目录管理" })).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

test("a directory conflict alone blocks activation even when all accounts are linked", async () => {
  const user = await openDirectory({ ...connected, linkedCount: connected.userCount, unmatchedCount: 0, conflictCount: 1 });
  await screen.findByText("未关联 0 · 冲突 1");
  const enable = button("启用目录管理") as HTMLButtonElement;
  expect(enable.disabled).toBe(true);
  await user.click(enable);
  expect(post).not.toHaveBeenCalled();
});

test("a previously linked directory gates activation and asks before stopping management", async () => {
  const user = await openDirectory({ ...connected, activationRevision: "f".repeat(64), unmatchedCount: 1, conflictCount: 1 }, "saml");
  await screen.findByText("未关联 1 · 冲突 1");
  expect((button("启用目录管理") as HTMLButtonElement).disabled).toBe(true);
  read.mockReturnValueOnce(Response.json(connected));
  await user.click(button("重新读取"));
  const managed = { ...connected, managed: true, revision: "3".repeat(64) };
  post.mockReturnValueOnce(Response.json({ directory: managed, token: null }));
  await user.click(await screen.findByRole("button", { name: "启用目录管理" }));
  expect(post).toHaveBeenCalledExactlyOnceWith(directoryPath, { action: "enable", revision: connected.activationRevision });
  await user.click(await screen.findByRole("button", { name: "退出目录管理" }));
  expect((await screen.findByRole("dialog")).textContent).toContain("已停用的账号不会恢复");
  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(post).toHaveBeenCalledTimes(1);
  await user.click(button("退出目录管理"));
  post.mockReturnValueOnce(Response.json({ directory: { ...connected, hasToken: false }, token: null }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "退出目录管理" }));
  await screen.findByRole("button", { name: "生成令牌" });
  expect(post).toHaveBeenLastCalledWith(directoryPath, { action: "disable", revision: managed.revision });
  expect((button("启用目录管理") as HTMLButtonElement).disabled).toBe(true);
});

test("a removal from a managed directory no longer shows pre-activation blockers", async () => {
  await openDirectory({ ...connected, managed: true, linkedCount: 0, unmatchedCount: 1 });
  await screen.findByRole("button", { name: "退出目录管理" });
  expect(screen.queryByText(/未关联.*冲突/)).toBeNull();
});

test("a disabled provider can still revoke a token without ending directory management", async () => {
  const managed = { ...connected, managed: true };
  const user = await openDirectory(managed, "oidc", false);
  await user.click(await screen.findByRole("button", { name: "撤销令牌" }));
  expect(screen.queryByRole("button", { name: "轮换令牌" })).toBeNull();
  expect(post).not.toHaveBeenCalled();
  post.mockReturnValueOnce(Response.json({ directory: { ...managed, hasToken: false }, token: null }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "撤销令牌" }));
  await screen.findByText(/同步已暂停/);
  expect(post).toHaveBeenCalledExactlyOnceWith(directoryPath, { action: "revoke", revision: managed.revision });
  expect(screen.queryByRole("button", { name: "生成令牌" })).toBeNull();
  expect(button("退出目录管理")).toBeTruthy();
});

test("directory updates never save or replace edits to the sign-in method", async () => {
  const user = userEvent.setup();
  const saved = { ...configuration, ...oidc, scope: "openid profile",
    subjectField: undefined, authorizeUrl: undefined, tokenUrl: undefined, userinfoUrl: undefined };
  read.mockReturnValueOnce(Response.json({ providers: [{ ...provider, protocol: "oidc", enabled: true }] }))
    .mockReturnValueOnce(Response.json({ ...catalog, secretRefs: [{ name: "directory", ...oidc }],
      providers: [{ ...catalog.providers[0], configuration: saved }] }))
    .mockReturnValueOnce(Response.json(connected));
  render(<IdentityProviders redirect={redirect} />);
  await user.click(await screen.findByRole("button", { name: "设置 Portal" }));
  const name = await screen.findByLabelText<HTMLInputElement>("登录方式名称");
  await user.type(name, " edited");
  await user.click(screen.getByText("人员同步"));
  await user.click(await screen.findByRole("button", { name: "轮换令牌" }));
  post.mockReturnValueOnce(Response.json({ directory: { ...connected, revision: "3".repeat(64) }, token: "new-credential" }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "轮换令牌" }));
  const token = await screen.findByDisplayValue("new-credential");
  for (const field of [screen.getByLabelText("SCIM 地址"), token]) {
    await user.click(field);
    await user.keyboard("{Enter}");
  }
  expect(post).toHaveBeenCalledExactlyOnceWith(directoryPath, { action: "rotate", revision: connected.revision });
  expect(name.value).toBe("Portal edited");
  expect((button("保存") as HTMLButtonElement).disabled).toBe(false);

  read.mockReturnValueOnce(Response.json({ ...connected, providerRevision: "e".repeat(64) }));
  await user.click(button("重新读取"));
  expect((await screen.findByRole("alert")).textContent).toBe("登录方式已变更，请重新加载。");
  expect(screen.queryByRole("button", { name: "轮换令牌" })).toBeNull();
  expect(screen.queryByDisplayValue("new-credential")).toBeNull();
  expect(screen.getByLabelText<HTMLInputElement>("登录方式名称").value).toBe("Portal edited");
  expect((button("保存") as HTMLButtonElement).disabled).toBe(false);
  expect(screen.queryByRole("button", { name: "重新读取" })).toBeNull();
  expect(read.mock.calls.filter(([path]) => path === root)).toHaveLength(1);
  await user.type(name, " again");
  expect(name.value).toBe("Portal edited again");
  expect(screen.getByRole("alert").textContent).toContain("登录方式已变更");
  await user.click(button("取消"));
  await waitFor(() => expect(read.mock.calls.filter(([path]) => path === root)).toHaveLength(2));
  expect(post).toHaveBeenCalledTimes(1);
});

test("provider conflicts on write refresh the whole provider list only after cancellation", async () => {
  const user = await openDirectory(directory);
  post.mockReturnValueOnce(Response.json({ error: "identity_provider_changed" }, { status: 409 }));
  await user.click(await screen.findByRole("button", { name: "生成令牌" }));
  expect((await screen.findByRole("alert")).textContent).toContain("登录方式已变更");
  expect(screen.queryByRole("button", { name: "重新读取" })).toBeNull();
  expect(read.mock.calls.filter(([path]) => path === root)).toHaveLength(1);
  read.mockReturnValueOnce(Response.json({ providers: [] }));
  await user.click(button("取消"));
  await waitFor(() => expect(read.mock.calls.filter(([path]) => path === root)).toHaveLength(2));
  expect(screen.queryByRole("button", { name: "设置 Portal" })).toBeNull();
  expect(post).toHaveBeenCalledTimes(1);
});

test("a stale rotation cannot reveal response details or proceed with an old revision", async () => {
  const user = await openDirectory(connected);
  await user.click(await screen.findByRole("button", { name: "轮换令牌" }));
  expect(post).not.toHaveBeenCalled();
  post.mockReturnValueOnce(Response.json({ error: "directory_changed", token: "unexpected-secret" }, { status: 409 }));
  await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "轮换令牌" }));
  expect((await screen.findByRole("alert")).textContent).toContain("状态已更改");
  expect(screen.queryByRole("button", { name: "轮换令牌" })).toBeNull();
  expect(screen.queryByDisplayValue("unexpected-secret")).toBeNull();
  read.mockReturnValueOnce(Response.json({ ...directory, token: "unexpected-secret" }));
  await user.click(button("重新读取"));
  await screen.findByText("无法读取人员同步设置。");
  expect(screen.queryByDisplayValue("unexpected-secret")).toBeNull();
  expect(post).toHaveBeenCalledTimes(1);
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
