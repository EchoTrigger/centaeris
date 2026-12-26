// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, apiJson } from "../../src/api";
import { i18n } from "../../src/i18n";
import ModelSettings from "../../src/routes/ModelSettings";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
afterEach(() => { cleanup(); vi.resetAllMocks(); });

const base = "/api/workspaces/one";
const groups = [{ id: "editors", name: "Editors" }, { id: "research", name: "Research" }];
const allMembers = { allMembers: true, groupIds: [] };
const nobody = { allMembers: false, groupIds: [] };
const editors = { allMembers: false, groupIds: ["editors"] };
const provider = { id: "provider", templateId: null, displayName: "Local provider", api: "openai-completions",
  apiBase: "https://example.test/v1", credentialVersion: 2, scope: "workspace", writable: true };
const definition = { displayName: "Alpha", modelName: "alpha-id", apiOverride: null, contextTokens: 64000,
  maxOutputTokens: 4000, thinkingModes: ["low", "high"], thinkingMode: "high" };
const model = { ...definition, id: "model", providerId: provider.id, enabled: true, scope: "workspace", writable: true,
  access: { chat: editors, title: nobody, revision: 3, requiresReview: false } };
const template = { id: "preset", tier: "direct_api", displayName: "Preset provider",
  api: provider.api, apiBase: provider.apiBase, models: [definition, { ...definition, displayName: "Beta", modelName: "beta-id" }] };
const button = (name: string | RegExp) => screen.getByRole("button", { name });
function checkbox(purpose: string, name: string) {
  return within(screen.getByRole("group", { name: purpose })).getByRole<HTMLInputElement>("checkbox", { name });
}

async function setup(language = "en") {
  await i18n.changeLanguage(language);
  const providers = vi.fn().mockResolvedValue({ providers: [provider] });
  const models = vi.fn().mockResolvedValue({ groups, models: [model] });
  const write = vi.fn();
  const onModelsChanged = vi.fn();
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (options.method) return write(path, options.method, JSON.parse(String(options.body)));
    if (path === base + "/model-providers") return providers();
    if (path === base + "/models") return models();
    if (path === base + "/model-provider-templates") return { templates: [template] };
    if (path === base + "/model-defaults") return { defaults: { titleModelConfigRef: null, titleThinkingMode: "low" } };
    if (path === base + "/material-ranking") return { bm25Enabled: true, groups, ranking: {
      enabled: false, providerId: null, model: null, displayName: null, credentialProviderId: null, hasApiKey: false,
      revision: 0, audience: allMembers, requiresReview: false,
    } };
    throw new Error(path);
  });
  const user = userEvent.setup();
  const show = () => render(<ModelSettings workspace={{ id: "one" }} onModelsChanged={onModelsChanged} />);
  const openProvider = async () => {
    show();
    await user.click(await screen.findByRole("button", { name: provider.displayName }));
  };
  return { user, show, openProvider, models, providers, write, onModelsChanged };
}

test("a new model starts open for both uses, supports keyboard group selection and saves an empty audience", async () => {
  const { user, openProvider, models, write, onModelsChanged } = await setup();
  models.mockResolvedValueOnce({ groups, models: [] });
  await openProvider();
  await user.click(button("Add model"));
  const chat = (name: string) => checkbox("Chat access", name);
  const title = (name: string) => checkbox("Title generation access", name);
  expect(chat("All members").checked).toBe(true);
  expect(title("All members").checked).toBe(true);
  await user.type(screen.getByRole("textbox", { name: "ID *" }), model.modelName);
  chat("All members").focus();
  await user.tab();
  expect(document.activeElement).toBe(chat("Editors"));
  await user.keyboard("[Space]");
  expect(chat("All members").checked).toBe(false);
  await user.click(chat("Research"));
  expect(chat("Editors").checked).toBe(true);
  expect(chat("Research").checked).toBe(true);
  await user.click(chat("All members"));
  expect(chat("Editors").checked).toBe(false);
  expect(chat("Research").checked).toBe(false);
  await user.click(chat("Editors"));
  expect(title("All members").checked).toBe(true);
  await user.click(title("Research"));
  await user.click(title("Research"));
  expect(title("All members").checked).toBe(false);
  expect(screen.getByText("No members have access.")).toBeTruthy();
  write.mockResolvedValueOnce({ model });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenCalledExactlyOnceWith(base + "/models", "POST", expect.objectContaining({
    providerId: "provider", modelName: "alpha-id", access: { chat: editors, title: nobody },
  }));
  expect(onModelsChanged).toHaveBeenCalledTimes(1);
  expect(title("All members").checked).toBe(false);
});

test("template instantiation sends one audience per use and preset models allow access-only updates", async () => {
  const { user, show, providers, models, write } = await setup();
  const preset = { ...provider, templateId: template.id, displayName: template.displayName };
  providers.mockResolvedValueOnce({ providers: [] }).mockResolvedValue({ providers: [preset] });
  const second = { ...model, ...template.models[1], id: "second" };
  models.mockResolvedValueOnce({ groups, models: [] }).mockResolvedValue({ groups, models: [model, second] });
  write.mockResolvedValueOnce({ provider: preset });
  show();
  const add = button("Add provider");
  await waitFor(() => expect(add.matches(":disabled")).toBe(false));
  await user.click(add);
  await user.click(button(/Preset provider.*2 models/));
  expect(screen.getByRole("heading", { name: "Models 2" })).toBeTruthy();
  expect(checkbox("Chat access", "All members").checked).toBe(true);
  expect(checkbox("Title generation access", "All members").checked).toBe(true);
  await user.click(checkbox("Chat access", "Editors"));
  await user.click(checkbox("Title generation access", "All members"));
  await user.type(screen.getByLabelText("API Key"), " fixture-key ");
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenCalledExactlyOnceWith(base + "/model-provider-templates/preset/instantiate", "POST",
    { secret: "fixture-key", access: { chat: editors, title: nobody } });
  expect(screen.queryByRole("checkbox")).toBeNull();
  await user.click(button(/Alpha/));
  expect(screen.getByRole("textbox", { name: "ID *" }).matches(":disabled")).toBe(true);
  expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
  expect(checkbox("Chat access", "Editors").checked).toBe(true);
  expect(checkbox("Title generation access", "All members").checked).toBe(false);
  await user.click(checkbox("Title generation access", "All members"));
  const access = { ...model.access, revision: 4, title: allMembers };
  write.mockResolvedValueOnce({ model: { ...model, access } });
  models.mockResolvedValue({ groups, models: [{ ...model, access }, second] });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenLastCalledWith(base + "/models/model", "PATCH", { access: { chat: editors, title: allMembers, revision: 3 } });
});

test("a changed endpoint reloads paused models and reviewing unchanged access preserves the current model id", async () => {
  const { user, openProvider, providers, models, write } = await setup();
  await openProvider();
  const changed = { ...provider, apiBase: "https://example.test/v2" };
  const paused = { ...model, id: "replacement", access: { ...model.access, revision: 6, requiresReview: true } };
  providers.mockResolvedValue({ providers: [changed] });
  models.mockResolvedValue({ groups, models: [paused] });
  write.mockResolvedValueOnce({ provider: changed });
  const url = screen.getByRole("textbox", { name: "Base URL" });
  await user.clear(url);
  await user.type(url, changed.apiBase);
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenCalledExactlyOnceWith(base + "/model-providers/provider", "PATCH", { apiBase: changed.apiBase });
  expect(button("Test").matches(":disabled")).toBe(true);
  await user.click(button("Model providers"));
  await user.click(button(/Local provider.*Review required/));
  await user.click(button(/Alpha.*Review required/));
  expect(screen.getByText(/Requests are paused/)).toBeTruthy();
  expect(button("Test").matches(":disabled")).toBe(true);
  expect(checkbox("Chat access", "Editors").checked).toBe(true);
  expect(checkbox("Title generation access", "All members").checked).toBe(false);
  const reviewed = { ...paused, access: { ...model.access, revision: 7 } };
  write.mockResolvedValueOnce({ model: reviewed });
  models.mockResolvedValue({ groups, models: [reviewed] });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenLastCalledWith(base + "/models/replacement", "PATCH", { access: { revision: 6, chat: editors, title: nobody } });
  expect(screen.queryByText(/Requests are paused/)).toBeNull();
  expect(button("Test").matches(":disabled")).toBe(false);
});

test("access errors keep the rejected draft and cancel restores the server's audiences", async () => {
  const { user, openProvider, write, onModelsChanged } = await setup("zh-CN");
  await openProvider();
  await user.click(button(/Alpha/));
  const control = () => checkbox("聊天权限", "Research");
  await user.click(control());
  write.mockRejectedValueOnce(new ApiError("model_access_changed", 409));
  await user.click(button("保存"));
  expect((await screen.findByRole("alert")).textContent).toMatch(/模型权限已变更/);
  expect(control().checked).toBe(true);
  expect(write).toHaveBeenCalledExactlyOnceWith(base + "/models/model", "PATCH", { access: {
    revision: 3, chat: { allMembers: false, groupIds: ["editors", "research"] }, title: nobody,
  } });
  await user.click(checkbox("聊天权限", "Editors"));
  expect(screen.queryByRole("alert")).toBeNull();
  write.mockRejectedValueOnce(new ApiError("model_access_invalid", 400));
  await user.click(button("保存"));
  expect((await screen.findByRole("alert")).textContent).toMatch(/请检查所选用户组/);
  expect(onModelsChanged).not.toHaveBeenCalled();
  await user.click(button("取消"));
  await user.click(button(/Alpha/));
  expect(control().checked).toBe(false);
  expect(checkbox("聊天权限", "Editors").checked).toBe(true);
  expect(checkbox("标题生成权限", "全员").checked).toBe(false);
});

test("a custom group named like the all-members option remains a distinct choice", async () => {
  const { user, openProvider, models, write } = await setup("zh-CN");
  models.mockResolvedValue({ groups: [...groups, { id: "custom", name: "全员" }], models: [model] });
  await openProvider();
  await user.click(button(/Alpha/));
  await user.click(checkbox("标题生成权限", "全员"));
  await user.click(checkbox("标题生成权限", "用户组「全员」"));
  expect(checkbox("标题生成权限", "全员").checked).toBe(false);
  write.mockRejectedValueOnce(new ApiError("model_access_changed", 409));
  await user.click(button("保存"));
  expect(write).toHaveBeenCalledExactlyOnceWith(base + "/models/model", "PATCH", { access: {
    revision: 3, chat: editors, title: { allMembers: false, groupIds: ["custom"] },
  } });
});

test("a server pause during an admin test protects the draft and requires an explicit review save", async () => {
  const { user, openProvider, write } = await setup();
  await openProvider();
  await user.click(button(/Alpha/));
  await user.click(checkbox("Title generation access", "Editors"));
  write.mockRejectedValueOnce(new ApiError("model_access_review_required", 409));
  await user.click(button("Test"));
  await screen.findByText(/Requests are paused/);
  expect(button("Test").matches(":disabled")).toBe(true);
  expect(checkbox("Title generation access", "Editors").checked).toBe(true);
  expect(write).toHaveBeenCalledExactlyOnceWith(base + "/models/model/test", "POST", {});
  const save = Promise.withResolvers<{ model: typeof model }>();
  write.mockReturnValueOnce(save.promise);
  await user.click(button("Save"));
  expect(checkbox("Chat access", "Editors").matches(":disabled")).toBe(true);
  expect(button("Cancel").matches(":disabled")).toBe(true);
  expect(write).toHaveBeenLastCalledWith(base + "/models/model", "PATCH", {
    access: { chat: editors, title: editors, revision: 3 },
  });
  save.reject(new ApiError("model_access_changed", 409));
  await screen.findByRole("alert");
  expect(button("Test").matches(":disabled")).toBe(true);
  expect(checkbox("Chat access", "Editors").matches(":disabled")).toBe(false);
});

test.each([
  undefined,
  { ...model.access, revision: 0 },
  { ...model.access, chat: { allMembers: false, groupIds: ["unknown"] } },
  { ...model.access, chat: { allMembers: true, groupIds: ["editors"] } },
])("invalid access metadata cannot become an all-members edit (%#)", async access => {
  const { show, models, write } = await setup();
  models.mockResolvedValue({ groups, models: [{ ...model, access }] });
  show();
  expect((await screen.findByRole("alert")).textContent).toMatch(/Check the selected groups/);
  expect(screen.queryByRole("button", { name: provider.displayName })).toBeNull();
  expect(write).not.toHaveBeenCalled();
});
