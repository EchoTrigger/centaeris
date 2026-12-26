// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, apiJson } from "../../src/api";
import { i18n } from "../../src/i18n";
import WorkspaceGroupsRoute from "../../src/routes/WorkspaceGroupsRoute";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.resetAllMocks(); });

const base = "/api/workspaces/one";
const groups = [{ id: "editors", name: "Editors" }, { id: "research", name: "Research" }];
const all = { allMembers: true, groupIds: [] };
const nobody = { allMembers: false, groupIds: [] };
const editors = { allMembers: false, groupIds: ["editors"] };
const model = { id: "alpha", displayName: "Alpha", modelName: "alpha-id", providerDisplayName: "Provider",
  access: { chat: editors, title: all, revision: 3 } };
const preset = { ...model, id: "preset", displayName: "Beta", modelName: "beta-id", access: { revision: 1, chat: all, title: all } };
const ranking = { enabled: false, providerId: null, model: null, displayName: null, credentialProviderId: null,
  hasApiKey: false, revision: 0, audience: all };
const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });
function checkbox(purpose: string, name: string) {
  return within(screen.getByRole("group", { name: purpose })).getByRole<HTMLInputElement>("checkbox", { name });
}

async function setup(role = "admin", language = "en") {
  await i18n.changeLanguage(language);
  const workspace = { id: "one", name: "Research space", role, avatarUrl: null, navigationItems: null };
  const models = vi.fn().mockResolvedValue({ groups, models: [model, preset] });
  const getRanking = vi.fn().mockResolvedValue({ groups, bm25Enabled: true, ranking });
  const write = vi.fn();
  const changed = vi.fn();
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (options.method) return write(path, options.method, JSON.parse(String(options.body)));
    if (path === base + "/groups") return { groups: groups.map(group => ({ ...group, kind: "custom" })) };
    if (path === base + "/members" || path === base + "/groups/editors/members") return { members: [] };
    if (path === base + "/models") return models(options.signal);
    if (path === base + "/material-ranking") return getRanking();
    if (path === "/api/workspaces") return { workspaces: [{ ...workspace, role: "member" }] };
    throw new Error(path);
  });
  const user = userEvent.setup();
  const url = "/w/one/settings/groups";
  const router = createMemoryRouter([
    { path: url, id: "workspace", loader: () => ({ workspace }), hydrateFallbackElement: null,
      element: <WorkspaceGroupsRoute embedded onModelsChanged={changed} /> },
    { path: "/w/one/app", element: <div>Workspace home</div> },
  ], { initialEntries: [url], hydrationData: { loaderData: { workspace: { workspace } } } });
  render(<RouterProvider router={router} />);
  const open = async () => {
    const name = language === "en" ? "Model permissions" : "模型权限";
    await waitFor(() => expect(button(name).disabled).toBe(false));
    await user.click(button(name));
    return screen.findByRole("dialog", { name });
  };
  return { user, models, write, changed, getRanking, open };
}

test("groups link back to members and grant chat independently of title generation", async () => {
  // jsdom has no layout. The shared dialog checks visibility before trapping Tab.
  vi.spyOn(HTMLElement.prototype, "getClientRects").mockImplementation(function(this: HTMLElement) {
    return (this.closest("[hidden]") ? [] : [new DOMRect(0, 0, 24, 24)]) as unknown as DOMRectList;
  });
  const { open, user, write, changed, models } = await setup();
  expect(screen.getByRole("link", { name: "Members and invitations" }).getAttribute("href")).toBe("/w/one/settings/members");
  expect(models).not.toHaveBeenCalled();
  await open();
  await screen.findByRole("option", { name: "Alpha · Provider" });
  const chat = (name: string) => checkbox("Chat", name);
  const title = (name: string) => checkbox("Title generation", name);
  expect(chat("Editors").checked).toBe(true);
  expect(title("All members").checked).toBe(true);
  expect(button("Save").disabled).toBe(true);
  chat("All members").focus();
  await user.tab();
  expect(document.activeElement).toBe(chat("Editors"));
  await user.keyboard("[Space]");
  expect(chat("All members").checked).toBe(false);
  expect(screen.getByText("No members have access.")).toBeTruthy();
  await user.click(chat("Research"));
  await user.click(chat("Editors"));
  await user.click(chat("All members"));
  expect(chat("Editors").checked).toBe(false);
  expect(chat("Research").checked).toBe(false);
  await user.click(chat("All members"));
  await user.click(title("Editors"));
  expect(title("All members").checked).toBe(false);
  write.mockResolvedValueOnce({ model: { ...model, access: { revision: 4, chat: nobody, title: editors } } });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenCalledExactlyOnceWith(base + "/models/alpha", "PATCH",
    { access: { revision: 3, chat: nobody, title: editors } });
  expect(changed).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("dialog")).toBeNull();
  await waitFor(() => expect(document.activeElement).toBe(button("Model permissions")));
});

test("owner selects a preset and edits only that model's audience", async () => {
  const { open, user, write } = await setup("owner");
  await open();
  await user.selectOptions(await screen.findByRole("combobox", { name: "Model" }), "Beta · Provider");
  expect(checkbox("Chat", "All members").checked).toBe(true);
  await user.click(checkbox("Chat", "Editors"));
  write.mockResolvedValueOnce({ model: { ...preset, access: { ...preset.access, chat: editors, revision: 2 } } });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenCalledExactlyOnceWith(base + "/models/preset", "PATCH",
    { access: { revision: 1, chat: editors, title: all } });
});

test("unconfigured reranking can be restricted without changing credentials or enabling retrieval", async () => {
  const { open, user, write } = await setup("admin", "zh-CN");
  await open();
  await user.selectOptions(await screen.findByRole("combobox", { name: "模型" }), "资料重排");
  expect(screen.queryByRole("group", { name: "对话" })).toBeNull();
  expect(checkbox("资料重排", "全员").checked).toBe(true);
  await user.click(checkbox("资料重排", "Editors"));
  write.mockResolvedValueOnce({ groups, bm25Enabled: true, ranking: { ...ranking, revision: 1, audience: editors } });
  await user.click(button("保存"));
  await screen.findByText("已保存");
  expect(write).toHaveBeenCalledExactlyOnceWith(base + "/material-ranking", "PATCH", { revision: 0, audience: editors });
});

test("cancel abandons the draft and Escape cancels a pending load without showing stale choices", async () => {
  const { open, user, write, models } = await setup();
  await open();
  await screen.findByRole("combobox");
  await user.click(checkbox("Chat", "Research"));
  await user.click(button("Cancel"));
  const pending = Promise.withResolvers<unknown>();
  models.mockReturnValueOnce(pending.promise);
  await open();
  await screen.findByRole("status");
  await waitFor(() => expect(screen.getByRole("dialog").contains(document.activeElement)).toBe(true));
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(models.mock.calls.at(-1)?.[0].aborted).toBe(true);
  await open();
  await screen.findByRole("combobox");
  pending.resolve({ groups: [], models: [] });
  await waitFor(() => expect(checkbox("Chat", "Research").checked).toBe(false));
  expect(write).not.toHaveBeenCalled();
});

test.each(["model_access_changed", "material_ranking_changed"])("a stale %s edit stays visible until explicitly reloaded", async code => {
  const { open, user, write } = await setup();
  await open();
  const select = await screen.findByRole("combobox");
  const purpose = code === "model_access_changed" ? "Chat" : "Material reranking";
  if (purpose !== "Chat") await user.selectOptions(select, "Material reranking");
  await user.click(checkbox(purpose, "Research"));
  write.mockRejectedValueOnce(new ApiError(code, 409));
  await user.click(button("Save"));
  await screen.findByRole("alert");
  expect(checkbox(purpose, "Research").checked).toBe(true);
  expect(button("Save").disabled).toBe(true);
  await user.click(button("Reload"));
  await screen.findByRole("combobox");
  expect(checkbox(purpose, "Research").checked).toBe(false);
  expect(write).toHaveBeenCalledTimes(1);
});

test("failed writes keep the draft and an unrelated acknowledgement is not success", async () => {
  const { open, user, write, changed } = await setup();
  await open();
  await screen.findByRole("combobox");
  await user.click(checkbox("Chat", "Research"));
  write.mockRejectedValueOnce(new ApiError("service_unavailable", 503));
  await user.click(button("Save"));
  await screen.findByRole("alert");
  expect(checkbox("Chat", "Research").checked).toBe(true);
  expect(button("Save").disabled).toBe(false);
  write.mockResolvedValueOnce({ model: { ...preset, access: { ...model.access, revision: 4 } } });
  await user.click(button("Save"));
  await waitFor(() => expect(write).toHaveBeenCalledTimes(2));
  expect(screen.queryByText("Saved")).toBeNull();
  expect(changed).not.toHaveBeenCalled();
  expect(screen.getByRole("dialog")).toBeTruthy();
});

test("a named group remains distinct from all members, including in a workspace without chat models", async () => {
  const { open, getRanking, models } = await setup();
  models.mockResolvedValueOnce({ groups: [], models: [] });
  getRanking.mockResolvedValueOnce({ groups: [{ id: "same", name: "All members" }], bm25Enabled: false, ranking });
  await open();
  await screen.findByRole("combobox");
  expect(checkbox("Material reranking", "Group “All members”").checked).toBe(false);
  expect(checkbox("Material reranking", "All members").checked).toBe(true);
});

test("invalid audiences and failed reads offer a reload, never a permissive fallback", async () => {
  const { open, models, user, write } = await setup();
  models.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce({ groups, models: [
    { ...model, access: { ...model.access, title: { allMembers: true, groupIds: ["editors"] } } },
  ] });
  await open();
  for (let i = 0; i < 2; i++) {
    await screen.findByRole("alert");
    expect(screen.queryByRole("checkbox")).toBeNull();
    await user.click(button("Reload"));
  }
  await screen.findByRole("combobox");
  expect(checkbox("Chat", "Editors").checked).toBe(true);
  expect(write).not.toHaveBeenCalled();
});

test("members cannot load group or model administration", async () => {
  await setup("member");
  await screen.findByText("Workspace home");
  expect(apiJson).not.toHaveBeenCalled();
});

test("a lost administrative role during save dismisses the editor and returns to the workspace", async () => {
  const { open, user, write } = await setup();
  await open();
  await screen.findByRole("combobox");
  await user.click(checkbox("Chat", "Research"));
  const pending = Promise.withResolvers<unknown>();
  write.mockReturnValueOnce(pending.promise);
  await user.click(button("Save"));
  expect(button("Save").disabled).toBe(true);
  expect(button("Cancel").disabled).toBe(true);
  await user.keyboard("{Escape}");
  expect(screen.getByRole("dialog")).toBeTruthy();
  pending.reject(new ApiError("workspace_not_found", 404));
  await screen.findByText("Workspace home");
  expect(write).toHaveBeenCalledTimes(1);
});
