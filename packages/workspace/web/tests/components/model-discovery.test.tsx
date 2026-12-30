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
const model = { displayName: "Atlas", modelName: "atlas", configured: false, contextTokens: 8192, maxOutputTokens: 1024,
  thinkingMode: null, thinkingModes: [], snapshot: "atlas-snapshot" };
const partial = { ...model, displayName: "Orbit", modelName: "orbit", snapshot: "orbit-snapshot", maxOutputTokens: null };
const existing = { ...model, displayName: "Older", modelName: "older", snapshot: "older-snapshot", configured: true };
const disabled = { ...existing, id: "old", providerId: "direct", enabled: false, writable: true, scope: "workspace" };
const button = (name: string | RegExp) => screen.getByRole<HTMLButtonElement>("button", { name });
const choice = (name: RegExp) => screen.getByRole<HTMLInputElement>("checkbox", { name });
const save = () => button(/Import selected/);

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
    return screen;
  };
  return { user, open, discover, commit, models, changed, writes };
}

test("search stays local, keeps selected models and imports once after explicit confirmation", async () => {
  const { user, open, discover, commit, writes, changed, models } = await setup();
  const list = await open();
  const search = await list.findByRole("searchbox");
  expect(document.activeElement).toBe(search);
  expect(choice(/Older/).disabled).toBe(true);
  expect(save().disabled).toBe(true);
  expect(document.body.textContent).not.toContain("atlas-snapshot");
  await user.tab();
  expect(document.activeElement).toBe(choice(/Atlas/));
  await user.keyboard("[Space]");
  expect(save().disabled).toBe(false);
  await user.type(search, "none{Enter}");
  expect(list.getByText("No matching models.")).toBeTruthy();
  expect(commit).not.toHaveBeenCalled();
  await user.clear(search);
  expect(choice(/Atlas/).checked).toBe(true);
  await user.type(search, "orB{Enter}");
  expect(commit).not.toHaveBeenCalled();
  expect(list.queryByRole("checkbox", { name: /Atlas/ })).toBeNull();
  await user.click(choice(/Orbit/));
  expect(list.getByRole("cell", { name: "8,192" })).toBeTruthy();
  expect(list.queryByRole("textbox", { name: "Context window (tokens)" })).toBeNull();
  const output = list.getByRole("textbox", { name: "Max output tokens" });
  expect(save().disabled).toBe(true);
  await user.type(output, "512{Enter}");
  expect(commit).not.toHaveBeenCalled();
  await user.click(button("Show selected (2)"));
  expect(choice(/Atlas/).checked).toBe(true);
  expect(choice(/Orbit/).checked).toBe(true);
  expect(list.queryByRole("checkbox", { name: /Older/ })).toBeNull();
  expect(discover).toHaveBeenCalledTimes(1);
  const pending = Promise.withResolvers<unknown>();
  commit.mockReturnValueOnce(pending.promise);
  await user.dblClick(save());
  expect(commit).toHaveBeenCalledTimes(1);
  await user.keyboard("{Escape}");
  expect(button("Cancel").disabled).toBe(true);
  expect(writes).toEqual([
    [path + "/discover", "POST", {}],
    [path + "/import", "POST", { models: [
      { modelName: "atlas", snapshot: "atlas-snapshot" },
      { modelName: "orbit", snapshot: "orbit-snapshot", maxOutputTokens: 512 },
    ] }],
  ]);
  models.mockResolvedValueOnce({ groups, models: [disabled, { ...model, id: "added", providerId: "direct" }] });
  pending.resolve({ added: ["atlas"], existing: ["orbit"] });
  await screen.findByText("Added 1 · Already configured 1");
  expect(button(/Atlas/)).toBeTruthy();
  expect(button(/Older/)).toBeTruthy();
  expect(changed).toHaveBeenCalledTimes(1);
  await waitFor(() => expect(document.activeElement).toBe(button("Fetch models")));
});

test("the list shows reported limits and only asks for missing values on selected models", async () => {
  const { user, open, discover } = await setup();
  discover.mockResolvedValueOnce({ models: [model, { ...model, modelName: "nova", displayName: "Nova", contextTokens: null }] });
  const list = await open();
  await list.findByRole("columnheader", { name: "Context window (tokens)" });
  expect(list.getByRole("columnheader", { name: "Max output tokens" })).toBeTruthy();
  expect(list.getByRole("row", { name: /Atlas.*8,192.*1,024/ })).toBeTruthy();
  expect(list.getByRole("row", { name: /Nova.*—.*1,024/ })).toBeTruthy();
  expect(list.queryByRole("textbox")).toBeNull();
  const nova = choice(/Nova/);
  await user.click(nova);
  await user.tab();
  const context = list.getByRole("textbox", { name: "Context window (tokens)" });
  expect(document.activeElement).toBe(context);
  expect(list.queryByRole("textbox", { name: "Max output tokens" })).toBeNull();
  expect(save().disabled).toBe(true);
  await user.type(context, "4096");
  expect(save().disabled).toBe(false);
  await user.click(nova);
  expect(list.queryByRole("textbox")).toBeNull();
  expect(list.getByRole("row", { name: /Nova.*—.*1,024/ })).toBeTruthy();
});

test("a late response after Escape cannot replace a new result and Cancel never saves", async () => {
  const { user, open, discover, writes, changed } = await setup();
  const pending = Promise.withResolvers<unknown>();
  discover.mockReturnValueOnce(pending.promise);
  const list = await open();
  await list.findByText("Loading…");
  expect(document.activeElement).toBe(button("Back to Direct"));
  await user.keyboard("{Escape}");
  expect(discover.mock.calls[0][0].aborted).toBe(true);
  await user.click(button("Fetch models"));
  await screen.findByRole("checkbox", { name: /Atlas/ });
  pending.resolve({ models: [] });
  await user.click(choice(/Atlas/));
  await user.click(screen.getByRole("button", { name: "Cancel" }));
  expect(screen.queryByRole("searchbox")).toBeNull();
  expect(writes).toEqual([[path + "/discover", "POST", {}], [path + "/discover", "POST", {}]]);
  expect(changed).not.toHaveBeenCalled();
});

test("stale selection needs a fresh preview, a new selection and another confirmation", async () => {
  const { user, open, discover, commit, changed } = await setup();
  commit.mockRejectedValueOnce(new ApiError("model_discovery_stale", 409));
  await open();
  await user.click(await screen.findByRole("checkbox", { name: /Atlas/ }));
  await user.click(save());
  expect((await screen.findByRole("alert")).textContent).toContain("list expired");
  expect(screen.queryByRole("checkbox")).toBeNull();
  expect(document.activeElement).toBe(button("Retry"));
  expect(changed).not.toHaveBeenCalled();
  expect(discover).toHaveBeenCalledTimes(1);
  discover.mockResolvedValueOnce({ models: [{ ...model, snapshot: "fresh" }] });
  await user.keyboard("{Enter}");
  await screen.findByRole("checkbox", { name: /Atlas/ });
  expect(choice(/Atlas/).checked).toBe(false);
  await user.click(choice(/Atlas/));
  await user.click(save());
  await screen.findByText("Added 1 · Already configured 0");
  expect(commit).toHaveBeenLastCalledWith({ models: [{ modelName: "atlas", snapshot: "fresh" }] });
});

test("a failed load, malformed preview and empty list have distinct feedback", async () => {
  const { user, open, discover, commit } = await setup();
  discover.mockRejectedValueOnce(new ApiError("model_discovery_unavailable", 502))
    .mockResolvedValueOnce({ models: [model, model] }).mockResolvedValueOnce({ models: [] });
  await open();
  expect((await screen.findByRole("alert")).textContent).toContain("Check the connection");
  await user.click(button("Retry"));
  expect((await screen.findByRole("alert")).textContent).toContain("invalid model list");
  await user.click(button("Retry"));
  await screen.findByText("The provider returned no models.");
  expect(commit).not.toHaveBeenCalled();
});

test("revoked permission clears preview and selection", async () => {
  const { user, open, commit, changed } = await setup();
  commit.mockRejectedValueOnce(new ApiError("workspace_not_found", 404));
  await open();
  await user.click(await screen.findByRole("checkbox", { name: /Atlas/ }));
  await user.click(button("Show selected (1)"));
  await user.click(save());
  expect((await screen.findByRole("alert")).textContent).toContain("no longer have access");
  expect(screen.queryByRole("checkbox")).toBeNull();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  expect(changed).not.toHaveBeenCalled();
});

test("a saved preset offers Fetch models as its only model action and restores focus on return", async () => {
  const { user, writes, commit } = await setup();
  await user.click(button("Add provider"));
  await user.click(button(/Preset/));
  expect(screen.queryByRole("button", { name: "Fetch models" })).toBeNull();
  await user.type(screen.getByLabelText("API Key"), "fixture");
  await user.click(button("Save"));
  const fetch = await screen.findByRole("button", { name: "Fetch models" });
  const models = within(screen.getByRole("region", { name: "Models" }));
  expect(models.getAllByRole("button")).toEqual([fetch]);
  expect(writes).toEqual([[base + "/model-provider-templates/preset/instantiate", "POST", { secret: "fixture" }]]);
  await user.click(fetch);
  await user.click(await screen.findByRole("checkbox", { name: /Atlas/ }));
  await user.click(button("Clear selection"));
  expect(save().disabled).toBe(true);
  await user.click(button("Back to Preset"));
  await waitFor(() => expect(document.activeElement).toBe(button("Fetch models")));
  expect(writes[1]).toEqual([base + "/model-providers/connected/discover", "POST", {}]);
  expect(commit).not.toHaveBeenCalled();
});

test("template imports leave permissions separate and configuration read-only", async () => {
  const preset = { ...provider, templateId: template.id };
  const { user, open, models, writes } = await setup("en", preset);
  await open();
  await user.click(await screen.findByRole("checkbox", { name: /Atlas/ }));
  expect(choice(/Older/).disabled).toBe(true);
  models.mockResolvedValueOnce({ groups, models: [disabled, {
    ...model, id: "added", providerId: preset.id, scope: "workspace", writable: true,
  }] });
  await user.click(save());
  await user.click(await screen.findByRole("button", { name: /Atlas/ }));
  expect(screen.getByPlaceholderText("model-id").matches(":disabled")).toBe(true);
  expect(button("Remove").matches(":disabled")).toBe(true);
  expect(button("Save").disabled).toBe(true);
  expect(button("Test").matches(":disabled")).toBe(false);
  expect(writes).toEqual([
    [path + "/discover", "POST", {}],
    [path + "/import", "POST", { models: [{ modelName: "atlas", snapshot: "atlas-snapshot" }] }],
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
  await user.click(await screen.findByRole("checkbox", { name: /Orbit/ }));
  const context = screen.getByRole("textbox", { name: "Context window (tokens)" });
  await user.type(context, "2147483648");
  await user.type(screen.getByRole("textbox", { name: "Max output tokens" }), "1024");
  expect(save().disabled).toBe(true);
  await user.clear(context);
  await user.type(context, "2147483647");
  await user.click(save());
  expect(commit).toHaveBeenCalledWith({ models: [{ modelName: "orbit", snapshot: "orbit-snapshot",
    contextTokens: 2147483647, maxOutputTokens: 1024 }] });
  expect((await screen.findByRole("alert")).textContent).toContain("Could not confirm");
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
  await user.click(await screen.findByRole("checkbox", { name: /Atlas/ }));
  if (result instanceof Error) models.mockRejectedValueOnce(result);
  else models.mockResolvedValueOnce(result);
  await user.click(save());
  expect((await screen.findByRole("alert")).textContent).toBe("Models saved. Refresh the page to see the updated list.");
  expect(screen.queryByRole("searchbox")).toBeNull();
  expect(button(/Older/)).toBeTruthy();
  expect(button("Fetch models").disabled).toBe(false);
  expect(changed).not.toHaveBeenCalled();
  expect(commit).toHaveBeenCalledTimes(1);
});
