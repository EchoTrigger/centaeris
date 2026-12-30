// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { apiJson } from "../../src/api";
import { i18n } from "../../src/i18n";
import ModelSettings from "../../src/routes/ModelSettings";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.resetAllMocks(); });

const base = "/api/workspaces/one";
const provider = { id: "direct", displayName: "Direct", scope: "workspace", writable: true, enabled: true,
  api: "openai-completions", apiBase: "https://example.test/v1", credentialVersion: 1 };
const template = { ...provider, id: "preset", displayName: "Preset", tier: "direct_api", models: [{}] };
const button = (name: string | RegExp) => screen.getByRole<HTMLButtonElement>("button", { name });
async function setup(language = "en", current = provider) {
  await i18n.changeLanguage(language);
  const changed = vi.fn();
  const writes: string[] = [];
  vi.mocked(apiJson).mockImplementation(async (url, options = {}) => {
    if (!options.method) {
      if (url === base + "/model-providers") return { providers: [current] };
      if (url === base + "/model-provider-templates") return { templates: [template] };
      if (url === base + "/models") return { models: [], groups: [] };
      if (url === base + "/material-ranking") return { ranking: { enabled: false }, bm25Enabled: true };
      if (url === base + "/model-defaults") return { defaults: { titleModelConfigRef: null, titleThinkingMode: "low" } };
    }
    writes.push(url);
    throw new Error("Unexpected request");
  });
  const user = userEvent.setup();
  render(<ModelSettings workspace={{ id: "one", role: "admin" }} onModelsChanged={changed} />);
  await screen.findByRole("button", { name: "Direct" });
  return { user, writes };
}

test("leaving a template without saving keeps it out of the provider list and available to add again", async () => {
  const { user, writes } = await setup();
  await user.click(button("Add provider"));
  await user.click(button(/Preset/));
  expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  await user.click(button("Back to models"));
  expect(screen.queryByRole("button", { name: "Preset" })).toBeNull();
  expect(button("Direct")).toBeTruthy();
  await user.click(button("Add provider"));
  await user.click(button(/Preset/));
  await user.type(screen.getByLabelText("API Key"), "unsaved");
  await user.click(button("Back to models"));
  await user.click(button("Add provider"));
  await user.click(button(/Preset/));
  expect(screen.getByLabelText<HTMLInputElement>("API Key").value).toBe("");
  expect(writes).toEqual([]);
});

test("a custom provider needs a nonblank key and cancel discards the draft", async () => {
  const { user, writes } = await setup();
  await user.click(button("Add provider"));
  await user.click(button(/Custom/));
  expect(button("Save").disabled).toBe(true);
  await user.type(screen.getByLabelText("API Key"), "   ");
  expect(button("Save").disabled).toBe(true);
  await user.type(screen.getByLabelText("API Key"), "unsaved");
  expect(button("Save").disabled).toBe(false);
  await user.click(button("Cancel"));
  expect(screen.queryByRole("button", { name: "new-provider" })).toBeNull();
  expect(button("Direct")).toBeTruthy();
  expect(writes).toEqual([]);
});
