// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, apiJson } from "../../src/api";
import { i18n } from "../../src/i18n";
import ModelSettings from "../../src/routes/ModelSettings";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.resetAllMocks(); });

const base = "/api/workspaces/one";
const provider = { id: "direct", displayName: "Direct", scope: "workspace", writable: true, enabled: true,
  api: "openai-completions", apiBase: "https://example.test/v1", credentialVersion: 1 };
const template = { ...provider, id: "preset", displayName: "Preset", tier: "direct_api", models: [{}] };
const path = base + "/model-providers/direct";
const groups = [{ id: "research", name: "Research" }];
const nobody = { allMembers: false, groupIds: [] };
const model = { displayName: "Atlas", modelName: "atlas", configured: false, contextTokens: 8192, maxOutputTokens: 1024,
  thinkingMode: null, thinkingModes: [], snapshot: "atlas-snapshot" };
const partial = { ...model, displayName: "Orbit", modelName: "orbit", snapshot: "orbit-snapshot", maxOutputTokens: null };
const existing = { ...model, displayName: "Older", modelName: "older", snapshot: "older-snapshot", configured: true };
const disabled = { ...existing, id: "old", providerId: "direct", enabled: false, writable: true, scope: "workspace" };
const button = (name: string | RegExp) => screen.getByRole<HTMLButtonElement>("button", { name });
const dialog = () => within(screen.getByRole("dialog"));
const choice = (name: RegExp) => dialog().getByRole<HTMLInputElement>("checkbox", { name });
const save = () => dialog().getByRole<HTMLButtonElement>("button", { name: "Save" });

async function setup(language = "en", current = provider) {
  await i18n.changeLanguage(language);
  const changed = vi.fn();
  const discover = vi.fn().mockResolvedValue({ models: [existing, model, partial] });
  const commit = vi.fn().mockResolvedValue({ added: ["atlas"], existing: [] });
  const models = vi.fn().mockResolvedValue({ models: [disabled], groups });
  const providers = [current];
  const writes: unknown[] = [];
  vi.mocked(apiJson).mockImplementation(async (url, options = {}) => {
    if (!options.method) {
      if (url === base + "/model-providers") return { providers: [...providers] };
      if (url === base + "/model-provider-templates") return { templates: [template] };
      if (url === base + "/models") return models();
      if (url === base + "/material-ranking") return { ranking: { enabled: false }, bm25Enabled: true };
      if (url === base + "/model-defaults") return { defaults: { titleModelConfigRef: null, titleThinkingMode: "low" } };
    }
    const body = JSON.parse(String(options.body));
    writes.push([url, options.method, body]);
    if (url === base + "/model-provider-templates/preset/instantiate") {
      const saved = { ...provider, id: "connected", displayName: "Preset", templateId: "preset" };
      providers.push(saved);
      return { provider: saved };
    }
    if (url.endsWith("/discover")) return discover(options.signal);
    if (url.endsWith("/import")) return commit(body);
    throw new Error("Unexpected request");
  });
  const user = userEvent.setup();
  render(<ModelSettings workspace={{ id: "one", role: "admin" }} onModelsChanged={changed} />);
  await screen.findByRole("button", { name: "Direct" });
  const open = async () => {
    await user.click(button("Direct"));
    await user.click(button(language === "en" ? "Fetch models" : "获取模型"));
    return dialog();
  };
  return { user, open, discover, commit, models, changed, writes };
}

test("keyboard selection, filtering, missing limits and separate audiences produce a single explicit import", async () => {
  // The shared dialog traps Tab only on visible controls. jsdom has no layout.
  vi.spyOn(HTMLElement.prototype, "getClientRects").mockImplementation(function(this: HTMLElement) {
    return (this.closest("[hidden]") ? [] : [new DOMRect(0, 0, 24, 24)]) as unknown as DOMRectList;
  });
  const { user, open, commit, writes, changed, models } = await setup();
  const list = await open();
  await list.findByRole("checkbox", { name: /Atlas/ });
  expect(choice(/Older/).disabled).toBe(true);
  expect(save().disabled).toBe(true);
  expect(document.body.textContent).not.toContain("atlas-snapshot");
  list.getByRole("searchbox").focus();
  await user.tab();
  expect(document.activeElement).toBe(choice(/Atlas/));
  await user.keyboard("[Space]");
  expect(save().disabled).toBe(false);
  expect(list.getAllByText("No members have access.")).toHaveLength(2);
  await user.type(list.getByRole("searchbox"), "orB{Enter}");
  expect(commit).not.toHaveBeenCalled();
  expect(list.queryByRole("checkbox", { name: /Atlas/ })).toBeNull();
  await user.click(choice(/Orbit/));
  expect(list.getByRole<HTMLInputElement>("textbox", { name: "Context window (tokens)" }).readOnly).toBe(true);
  const output = list.getByRole("textbox", { name: "Max output tokens" });
  expect(save().disabled).toBe(true);
  for (const invalid of ["0", "1.2", "1e2", "8192"]) {
    await user.type(output, invalid);
    expect(save().disabled).toBe(true);
    await user.clear(output);
  }
  await user.type(output, "512");
  await user.clear(list.getByRole("searchbox"));
  expect(choice(/Atlas/).checked).toBe(true);
  await user.click(within(list.getByRole("group", { name: "Chat" })).getByRole("checkbox", { name: "Research" }));
  const pending = Promise.withResolvers<unknown>();
  commit.mockReturnValueOnce(pending.promise);
  await user.click(save());
  expect(list.getByRole<HTMLButtonElement>("button", { name: "Cancel" }).disabled).toBe(true);
  await user.keyboard("{Escape}");
  expect(screen.getByRole("dialog")).toBeTruthy();
  expect(writes).toEqual([
    [path + "/discover", "POST", {}],
    [path + "/import", "POST", { models: [
      { modelName: "atlas", snapshot: "atlas-snapshot" },
      { modelName: "orbit", snapshot: "orbit-snapshot", maxOutputTokens: 512 },
    ], access: { chat: { allMembers: false, groupIds: ["research"] }, title: nobody } }],
  ]);
  models.mockResolvedValueOnce({ groups, models: [disabled, { ...model, id: "added", providerId: "direct" }] });
  pending.resolve({ added: ["atlas"], existing: ["orbit"] });
  await screen.findByText("Added 1 · Already configured 1");
  expect(button(/Atlas/)).toBeTruthy();
  expect(button(/Older/)).toBeTruthy();
  expect(changed).toHaveBeenCalledTimes(1);
  await waitFor(() => expect(document.activeElement).toBe(button("Fetch models")));
});

test("a late response after Escape cannot replace a new result and Cancel never saves", async () => {
  const { user, open, discover, writes, changed } = await setup();
  const pending = Promise.withResolvers<unknown>();
  discover.mockReturnValueOnce(pending.promise);
  const list = await open();
  await list.findByText("Loading…");
  await waitFor(() => expect(screen.getByRole("dialog").contains(document.activeElement)).toBe(true));
  await user.keyboard("{Escape}");
  expect(discover.mock.calls[0][0].aborted).toBe(true);
  await user.click(button("Fetch models"));
  await dialog().findByRole("checkbox", { name: /Atlas/ });
  pending.resolve({ models: [] });
  await user.click(choice(/Atlas/));
  await user.click(dialog().getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(writes).toEqual([[path + "/discover", "POST", {}], [path + "/discover", "POST", {}]]);
  expect(changed).not.toHaveBeenCalled();
});

test("an expired snapshot requires a new selection, with no audience inherited on retry", async () => {
  const { user, open, discover, commit, changed } = await setup();
  commit.mockRejectedValueOnce(new ApiError("model_discovery_stale", 409));
  await open();
  await user.click(await dialog().findByRole("checkbox", { name: /Atlas/ }));
  await user.click(within(dialog().getByRole("group", { name: "Chat" })).getByRole("checkbox", { name: "All members" }));
  await user.click(save());
  expect((await dialog().findByRole("alert")).textContent).toContain("list expired");
  expect(dialog().queryByRole("checkbox")).toBeNull();
  expect(document.activeElement).toBe(dialog().getByRole("button", { name: "Fetch models" }));
  expect(changed).not.toHaveBeenCalled();
  expect(discover).toHaveBeenCalledTimes(1);
  discover.mockResolvedValueOnce({ models: [{ ...model, snapshot: "fresh" }] });
  await user.keyboard("{Enter}");
  await dialog().findByRole("checkbox", { name: /Atlas/ });
  expect(choice(/Atlas/).checked).toBe(false);
  await user.click(choice(/Atlas/));
  await user.click(save());
  await screen.findByText("Added 1 · Already configured 0");
  expect(commit).toHaveBeenLastCalledWith({ models: [{ modelName: "atlas", snapshot: "fresh" }],
    access: { chat: nobody, title: nobody } });
});

test("localized errors, malformed previews and an empty retry leave the provider untouched", async () => {
  const { user, open, discover, commit, changed } = await setup("zh-CN");
  discover.mockRejectedValueOnce(new ApiError("model_discovery_unauthorized", 502, { detail: "private-value" }))
    .mockResolvedValueOnce({ models: [{ ...model, unexpected: "private-value" }] })
    .mockResolvedValueOnce({ models: [] });
  await open();
  for (const reason of ["认证失败", "模型列表无效"]) {
    expect((await dialog().findByRole("alert")).textContent).toContain(reason);
    expect(document.body.textContent).not.toContain("private-value");
    await user.click(dialog().getByRole("button", { name: "获取模型" }));
  }
  await dialog().findByText("供应商未返回任何模型。");
  expect(dialog().queryByRole("button", { name: "保存" })).toBeNull();
  expect(commit).not.toHaveBeenCalled();
  expect(changed).not.toHaveBeenCalled();
});

test.each([true, false])("template connection without bundled models is explicit (%s)", async discoverOnly => {
  const { user, writes, changed } = await setup();
  await user.click(button("Add provider"));
  await user.click(button(/Preset/));
  await user.type(screen.getByLabelText("API Key"), " test-key ");
  await user.click(button(discoverOnly ? "Save connection and fetch models" : "Save"));
  const instantiate = base + "/model-provider-templates/preset/instantiate";
  if (discoverOnly) {
    await screen.findByRole("dialog", { name: "Models from Preset" });
    expect(writes).toEqual([[instantiate, "POST", { secret: "test-key", importModels: false }],
      [base + "/model-providers/connected/discover", "POST", {}]]);
    await user.click(dialog().getByRole("button", { name: "Cancel" }));
    expect(changed).not.toHaveBeenCalled();
    expect(button("Fetch models").disabled).toBe(false);
    await waitFor(() => expect(document.activeElement).toBe(button("Fetch models")));
    expect(screen.getByLabelText<HTMLInputElement>("API Key").value).toBe("");
  } else {
    await screen.findByText("Saved");
    expect(writes).toEqual([[instantiate, "POST", { secret: "test-key" }]]);
    expect(button("Fetch models")).toBeTruthy();
  }
});

test("clearing the selection also clears a grant before choosing a different model", async () => {
  const { user, open } = await setup();
  await open();
  await user.click(await dialog().findByRole("checkbox", { name: /Atlas/ }));
  await user.click(within(dialog().getByRole("group", { name: "Chat" })).getByRole("checkbox", { name: "All members" }));
  await user.click(choice(/Atlas/));
  await user.click(choice(/Orbit/));
  expect(dialog().getAllByText("No members have access.")).toHaveLength(2);
});

test("template imports grant only the new model access and leave its configuration read-only", async () => {
  const preset = { ...provider, templateId: template.id };
  const { user, open, models, writes } = await setup("en", preset);
  await open();
  await user.click(await dialog().findByRole("checkbox", { name: /Atlas/ }));
  expect(choice(/Older/).disabled).toBe(true);
  await user.click(within(dialog().getByRole("group", { name: "Title generation" }))
    .getByRole("checkbox", { name: "Research" }));
  const access = { chat: nobody, title: { allMembers: false, groupIds: ["research"] } };
  models.mockResolvedValueOnce({ groups, models: [disabled, {
    ...model, id: "added", providerId: preset.id, scope: "workspace", writable: true, access: { ...access, revision: 1 },
  }] });
  await user.click(save());
  await user.click(await screen.findByRole("button", { name: /Atlas/ }));
  expect(screen.getByPlaceholderText("model-id").matches(":disabled")).toBe(true);
  expect(button("Remove").matches(":disabled")).toBe(true);
  expect(button("Save").disabled).toBe(true);
  expect(button("Test").matches(":disabled")).toBe(false);
  expect(writes).toEqual([
    [path + "/discover", "POST", {}],
    [path + "/import", "POST", { models: [{ modelName: "atlas", snapshot: "atlas-snapshot" }], access }],
  ]);
});

test("manual entry remains available while unsaved connection edits block discovery", async () => {
  const { user, writes } = await setup();
  await user.click(button("Direct"));
  await user.type(screen.getByLabelText("API Key"), "replacement");
  expect(button("Fetch models").disabled).toBe(true);
  await user.clear(screen.getByLabelText("API Key"));
  expect(button("Fetch models").disabled).toBe(false);
  await user.type(screen.getByLabelText("Base URL"), "/changed");
  expect(button("Fetch models").disabled).toBe(true);
  await user.click(button("Add model"));
  expect(screen.getByPlaceholderText("model-id")).toBeTruthy();
  expect(writes).toEqual([]);
});

test("read-only providers have no discovery action", async () => {
  const { user, writes } = await setup("en", { ...provider, writable: false });
  await user.click(button("Direct"));
  expect(screen.queryByRole("button", { name: "Fetch models" })).toBeNull();
  expect(writes).toEqual([]);
});

test("both missing limits must fit a signed integer and a partial receipt cannot show success", async () => {
  const { user, open, discover, commit, changed } = await setup();
  discover.mockResolvedValueOnce({ models: [{ ...partial, contextTokens: null }] });
  commit.mockResolvedValueOnce({ added: [], existing: [] });
  await open();
  await user.click(await dialog().findByRole("checkbox", { name: /Orbit/ }));
  const context = dialog().getByRole("textbox", { name: "Context window (tokens)" });
  await user.type(context, "2147483648");
  await user.type(dialog().getByRole("textbox", { name: "Max output tokens" }), "1024");
  expect(save().disabled).toBe(true);
  await user.clear(context);
  await user.type(context, "2147483647");
  await user.click(save());
  expect(commit).toHaveBeenCalledWith({ models: [{ modelName: "orbit", snapshot: "orbit-snapshot",
    contextTokens: 2147483647, maxOutputTokens: 1024 }], access: { chat: nobody, title: nobody } });
  expect((await dialog().findByRole("alert")).textContent).toContain("Could not confirm");
  expect(changed).not.toHaveBeenCalled();
});

test.each([
  ["request failed", new Error("unavailable")],
  ["missing models", { groups: [] }],
  ["null models", { models: null, groups: [] }],
  ["malformed model", { models: [{ ...disabled, thinkingModes: "unexpected" }], groups: [] }],
])("failed refresh preserves the list after a single successful import (%s)", async (_, result) => {
  const { user, open, models, commit, changed } = await setup();
  await open();
  await user.click(await dialog().findByRole("checkbox", { name: /Atlas/ }));
  if (result instanceof Error) models.mockRejectedValueOnce(result);
  else models.mockResolvedValueOnce(result);
  await user.click(save());
  expect((await screen.findByRole("alert")).textContent).toBe("Models saved. Refresh the page to see the updated list.");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(button(/Older/)).toBeTruthy();
  expect(button("Fetch models").disabled).toBe(false);
  expect(changed).not.toHaveBeenCalled();
  expect(commit).toHaveBeenCalledTimes(1);
});
