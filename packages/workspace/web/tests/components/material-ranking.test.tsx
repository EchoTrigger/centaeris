// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, apiJson } from "../../src/api";
import { i18n } from "../../src/i18n";
import ModelSettings from "../../src/routes/ModelSettings";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
afterEach(() => { cleanup(); vi.resetAllMocks(); });

const goat = { providerId: "command-code-goat.default", model: "typesafe/jev-1.14.0", displayName: "Jev 1.14.0",
  providerName: "Command Code GOAT", credentialProviderId: "linked" };
const direct = { providerId: "typesafe.default", model: "jev-1.14.0", displayName: "Jev 1.14.0",
  providerName: "TypeSafe", credentialProviderId: null };
const unconnected = { ...goat, providerId: "opencode-go.default", providerName: "OpenCode Go", credentialProviderId: null };
const groups = [{ id: "editors", name: "Editors" }, { id: "authors", name: "Authors" }];
const allMembers: { allMembers: boolean, groupIds: string[] } = { allMembers: true, groupIds: [] };
const empty = { audience: allMembers, requiresReview: false, enabled: false, providerId: null, model: null, credentialProviderId: null, hasApiKey: false, revision: 0, displayName: null };
const active = { audience: allMembers, requiresReview: false, enabled: true, providerId: goat.providerId, model: goat.model, credentialProviderId: "linked", hasApiKey: false, revision: 7, displayName: goat.displayName };
const workspace = { id: "workspace" };
const base = "/api/workspaces/workspace";
const button = (name: string | RegExp) => screen.getByRole("button", { name }) as HTMLButtonElement;
const field = (name: string) => screen.getByRole("combobox", { name }) as HTMLSelectElement;

async function setup(ranking = { ...empty } as typeof empty | typeof active, language = "en") {
  await i18n.changeLanguage(language);
  const getRanking = vi.fn().mockResolvedValue({ ranking, groups, bm25Enabled: true });
  const testRoute = vi.fn().mockResolvedValue({ ok: true });
  const save = vi.fn().mockResolvedValue({ ranking: active, groups, bm25Enabled: true });
  const loadModels = vi.fn().mockResolvedValue({ models: [direct, unconnected, goat] });
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (path === base + "/model-defaults") return { defaults: { titleModelConfigRef: null, titleThinkingMode: "low" } };
    if (path === base + "/model-providers") return { providers: [] };
    if (path === base + "/models") return { groups, models: [] };
    if (path === base + "/model-provider-templates") return { templates: [] };
    if (path === base + "/decision-models") return loadModels();
    if (path === base + "/material-ranking/test" && options.method === "POST") return testRoute(JSON.parse(String(options.body)), options.signal);
    if (path === base + "/material-ranking") return options.method === "PUT" ? save(JSON.parse(String(options.body))) : getRanking();
    throw new Error("Unexpected request");
  });
  const user = userEvent.setup();
  const show = () => render(<ModelSettings workspace={workspace} onModelsChanged={vi.fn()} />);
  const open = async () => {
    show();
    await user.click(await screen.findByRole("button", { name: /Retrieval enhancement BM25/ }));
  };
  return { show, open, user, getRanking, testRoute, save, loadModels };
}

test("open from the keyboard, use a linked key, test separately and save without modifying the title model", async () => {
  const { show, user, testRoute, save, getRanking, loadModels } = await setup();
  show();
  const trigger = await screen.findByRole("button", { name: "Retrieval enhancement BM25" });
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Models");
  expect(field("Title generation").options.length).toBe(1);
  trigger.focus();
  await user.keyboard("{Enter}");
  expect(document.activeElement).toBe(button("Back to models"));
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Retrieval enhancement");
  expect(loadModels).toHaveBeenCalledTimes(1);
  await user.tab();
  expect(document.activeElement).toBe(field("Retrieval method"));
  await user.selectOptions(field("Retrieval method"), "BM25 + Jev");
  await screen.findByText("Command Code GOAT");
  expect(screen.queryByLabelText("Credential")).toBeNull();
  expect(screen.queryByRole("option", { name: "OpenCode Go" })).toBeNull();
  expect(field("Provider").value).toBe(goat.providerId);
  await user.click(screen.getByText("Provider"));
  expect(document.activeElement).not.toBe(field("Provider"));
  expect(screen.queryByText("Connected")).toBeNull();
  expect(screen.queryByLabelText("API Key")).toBeNull();
  expect(screen.queryByText(/search queries and candidate excerpts/)).toBeNull();
  const payload = { audience: allMembers, revision: 0, enabled: true, providerId: goat.providerId, model: goat.model, credentialProviderId: "linked", apiKey: null };
  await user.click(button("Test connection"));
  await screen.findByText("Connected");
  expect(testRoute.mock.calls[0][0]).toEqual(payload);
  expect(save).not.toHaveBeenCalled();
  await user.selectOptions(field("Provider"), "TypeSafe");
  expect(screen.queryByText("Connected")).toBeNull();
  expect(button("Save").disabled).toBe(true);
  await user.selectOptions(field("Provider"), "Command Code GOAT");
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(save).toHaveBeenCalledWith(payload);
  expect(button("Save").disabled).toBe(true);
  getRanking.mockResolvedValue({ ranking: active, groups, bm25Enabled: true });
  await user.click(button("Back to models"));
  await screen.findByRole("button", { name: "Retrieval enhancement BM25 + Jev 1.14.0" });
  await waitFor(() => expect(document.activeElement).toBe(button(/Retrieval enhancement/)));
});

test("dedicated credentials stay private, clear on route changes and can be reused after saving", async () => {
  const { open, user, testRoute, save } = await setup();
  await open();
  await user.selectOptions(field("Retrieval method"), "BM25 + Jev");
  await user.selectOptions(field("Provider"), "TypeSafe");
  expect(screen.queryByLabelText("Credential")).toBeNull();
  const apiKey = () => screen.getByLabelText("API Key") as HTMLInputElement;
  expect(apiKey().type).toBe("password");
  expect(button("Test connection").disabled).toBe(true);
  await user.type(apiKey(), "discarded");
  await user.selectOptions(field("Provider"), "Command Code GOAT");
  await user.selectOptions(field("Provider"), "TypeSafe");
  expect(apiKey().value).toBe("");
  await user.type(apiKey(), "private-key");
  testRoute.mockRejectedValueOnce(new Error("private-key"));
  await user.click(button("Test connection"));
  expect((await screen.findByRole("alert")).textContent).not.toContain("private-key");
  const payload = { audience: allMembers, revision: 0, enabled: true, providerId: direct.providerId, model: direct.model, credentialProviderId: null, apiKey: "private-key" };
  save.mockResolvedValueOnce({ ranking: { ...payload, apiKey: undefined, revision: 1, displayName: direct.displayName, hasApiKey: true, requiresReview: false }, groups, bm25Enabled: true });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(save).toHaveBeenCalledWith(payload);
  expect(apiKey().value).toBe("");
  await user.click(button("Test connection"));
  expect(testRoute.mock.calls[1][0]).toEqual({ ...payload, revision: 1, apiKey: null });
  await user.selectOptions(field("Retrieval method"), "BM25");
  await user.click(button("Save"));
  expect(save).toHaveBeenLastCalledWith({ revision: 1, enabled: false });
});

test("TypeSafe alone is selectable without linked providers and requires its own key", async () => {
  const { open, loadModels, user } = await setup();
  loadModels.mockResolvedValueOnce({ models: [unconnected, direct] });
  await open();
  await user.selectOptions(field("Retrieval method"), "BM25 + Jev");
  expect(Array.from(field("Provider").options, option => option.text)).toEqual(["TypeSafe"]);
  expect(screen.getByLabelText("API Key")).toBeTruthy();
  expect(button("Save").disabled).toBe(true);
});

test("without a configured provider or a direct route, BM25 stays selected", async () => {
  const { open, loadModels, save } = await setup();
  loadModels.mockResolvedValueOnce({ models: [unconnected] });
  await open();
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  expect(field("Retrieval method").value).toBe("bm25");
  expect((screen.getByRole("option", { name: "BM25 + Jev" }) as HTMLOptionElement).disabled).toBe(true);
  expect(screen.queryByLabelText("Provider")).toBeNull();
  expect(save).not.toHaveBeenCalled();
});

test("revoked credentials require explicit reselection, failed tests and stale saves never show success", async () => {
  const { open, user, testRoute, save } = await setup({ ...active, credentialProviderId: "archived" });
  await open();
  await screen.findByText("Saved credential unavailable");
  expect(button("Test connection").disabled).toBe(true);
  await user.selectOptions(field("Provider"), "Command Code GOAT");
  testRoute.mockResolvedValue({ ok: false });
  await user.click(button("Test connection"));
  expect((await screen.findByRole("alert")).textContent).toContain("Connection failed");
  save.mockRejectedValueOnce(new ApiError("sensitive detail", 409));
  await user.click(button("Save"));
  expect((await screen.findByRole("alert")).textContent).toContain("Settings changed");
  expect(screen.queryByText("Connected")).toBeNull();
  expect(screen.queryByText("Saved")).toBeNull();
});

test("retry after loading errors and disable even with the catalog unavailable", async () => {
  const { show, user, getRanking, loadModels, save } = await setup(active, "zh-CN");
  getRanking.mockRejectedValueOnce(new Error("load"));
  loadModels.mockRejectedValueOnce(new Error("load"));
  show();
  await screen.findByRole("alert");
  await user.click(button(/检索增强/));
  await user.click(await screen.findByRole("button", { name: /检索增强 BM25/ }));
  await screen.findByRole("button", { name: /加载失败/ });
  await user.selectOptions(field("检索方式"), "BM25");
  await user.click(button("保存"));
  expect(save).toHaveBeenCalledWith({ enabled: false, revision: 7 });
});

test("reranking uses its own groups and clearing the last one never grants all members", async () => {
  const { open, user, testRoute, save } = await setup({ ...active, audience: { allMembers: false, groupIds: ["authors"] } });
  await open();
  await screen.findByRole("group", { name: "Material reranking access" });
  const check = (name: string) => screen.getByRole<HTMLInputElement>("checkbox", { name });
  expect(check("All members").checked).toBe(false);
  expect(check("Authors").checked).toBe(true);
  expect(button("Save").disabled).toBe(true);
  check("Authors").focus();
  await user.keyboard("[Space]");
  expect(check("All members").checked).toBe(false);
  expect(screen.getByText("No members have access.")).toBeTruthy();
  await user.click(button("Test connection"));
  expect(testRoute.mock.calls[0][0]).toMatchObject({ audience: { allMembers: false, groupIds: [] }, revision: 7 });
  save.mockRejectedValueOnce(new ApiError("model_access_invalid", 400));
  await user.click(button("Save"));
  expect((await screen.findByRole("alert")).textContent).toMatch(/Check the selected groups/);
  expect(check("All members").checked).toBe(false);
  await user.click(check("Editors"));
  expect(screen.queryByRole("alert")).toBeNull();
  const audience = { allMembers: false, groupIds: ["editors"] };
  save.mockResolvedValueOnce({ groups, bm25Enabled: true, ranking: { ...active, audience, revision: 8 } });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(save).toHaveBeenLastCalledWith({ enabled: true, revision: 7, providerId: goat.providerId,
    model: goat.model, credentialProviderId: "linked", apiKey: null, audience });
  expect(button("Save").disabled).toBe(true);
});

test("switching reranking providers preserves access and pauses testing until the next review save", async () => {
  const audience = { allMembers: false, groupIds: ["editors"] };
  const { open, user, testRoute, save, getRanking } = await setup({ ...active, audience });
  await open();
  await user.selectOptions(await screen.findByRole("combobox", { name: "Provider" }), "TypeSafe");
  await user.type(screen.getByLabelText("API Key"), "fixture-key");
  expect(button("Test connection").disabled).toBe(true);
  const paused = { ...active, audience, providerId: direct.providerId, model: direct.model, hasApiKey: true,
    credentialProviderId: null, revision: 8, requiresReview: true };
  const response = { groups, bm25Enabled: true, ranking: paused };
  save.mockResolvedValueOnce(response);
  getRanking.mockResolvedValue(response);
  await user.click(button("Save"));
  await screen.findByText(/Requests are paused/);
  expect(save).toHaveBeenCalledExactlyOnceWith({ enabled: true, revision: 7, providerId: direct.providerId,
    model: direct.model, credentialProviderId: null, apiKey: "fixture-key", audience });
  expect(button("Test connection").disabled).toBe(true);
  await user.click(button("Back to models"));
  await user.click(await screen.findByRole("button", { name: "Retrieval enhancement Review required" }));
  await screen.findByRole("group", { name: "Material reranking access" });
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "Editors" }).checked).toBe(true);
  expect(button("Test connection").disabled).toBe(true);
  expect(button("Save").disabled).toBe(false);
  save.mockResolvedValueOnce({ ...response, ranking: { ...paused, requiresReview: false, revision: 9 } });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(save).toHaveBeenLastCalledWith({ enabled: true, revision: 8, providerId: direct.providerId,
    model: direct.model, credentialProviderId: null, apiKey: null, audience });
  expect(screen.queryByText(/Requests are paused/)).toBeNull();
  expect(button("Test connection").disabled).toBe(false);
  expect(button("Save").disabled).toBe(true);
  expect(testRoute).not.toHaveBeenCalled();
});

test("a direct key rejected for a new service URL must be re-entered without losing the saved audience", async () => {
  const saved = { ...active, providerId: direct.providerId, model: direct.model, hasApiKey: true,
    credentialProviderId: null, audience: { allMembers: false, groupIds: ["authors"] } };
  const { open, user, testRoute } = await setup(saved);
  await open();
  const input = await screen.findByLabelText("API Key");
  testRoute.mockRejectedValueOnce(new ApiError("decision_credential_required", 400));
  await user.click(button("Test connection"));
  expect((await screen.findByRole("alert")).textContent).toContain("Enter an API key for the current service URL");
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "Authors" }).checked).toBe(true);
  expect(button("Test connection").disabled).toBe(true);
  expect(button("Save").disabled).toBe(true);
  await user.type(input, "replacement");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(button("Save").disabled).toBe(false);
});

test("a concurrent pause reported by a ranking test is distinct from a stale settings save", async () => {
  const { open, user, testRoute, save } = await setup(active);
  await open();
  await screen.findByRole("group", { name: "Material reranking access" });
  testRoute.mockRejectedValueOnce(new ApiError("model_access_review_required", 409));
  await user.click(button("Test connection"));
  await screen.findByText(/Requests are paused/);
  expect(button("Test connection").disabled).toBe(true);
  expect(button("Save").disabled).toBe(false);
  expect(save).not.toHaveBeenCalled();
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(screen.queryByText(/Requests are paused/)).toBeNull();
  expect(button("Test connection").disabled).toBe(false);
});

test("leaving a pending test cancels its request and discards late feedback", async () => {
  const { open, user, testRoute } = await setup(active);
  let finish = () => {};
  testRoute.mockImplementation(() => new Promise(resolve => { finish = () => resolve({ ok: true }); }));
  await open();
  await screen.findByText("Command Code GOAT");
  await user.click(button("Test connection"));
  expect(field("Provider").matches(":disabled")).toBe(true);
  await user.click(button("Back to models"));
  expect(testRoute.mock.calls[0][1].aborted).toBe(true);
  finish();
  await user.click(await screen.findByRole("button", { name: /Retrieval enhancement BM25/ }));
  await screen.findByText("Command Code GOAT");
  expect(screen.queryByText("Connected")).toBeNull();
});
