// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, apiJson } from "../../src/api";
import { i18n } from "../../src/i18n";
import WorkspaceGroupsRoute from "../../src/routes/WorkspaceGroupsRoute";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
const base = "/api/workspaces/w";
const all = { id: "all", name: "Everyone", kind: "all_members" };
const group = { id: "east", name: "East", kind: "custom" };
const member = { userId: "user1", displayName: "", email: "member@example.org", membershipId: "m1", role: "member" };
const empty = {
  revision: 0, priority: 0, modelConfigRef: null, allowModelSwitch: null, allowSourceSwitch: null, sourceIds: null, thinkingMode: null,
};
const result = {
  policy: empty, inheritedModelConfigRef: null,
  effective: { modelConfigRef: "m", allowModelSwitch: true, allowSourceSwitch: true, sourceIds: [], thinkingMode: "high" },
  models: [{ id: "m", displayName: "Model One", thinkingMode: "high", thinkingModes: ["low", "high"] }],
  sources: [{ id: "a", name: "Shared notes" }],
  issues: [],
};
const chat = (groupId: string) => base + "/groups/" + groupId + "/chat-policy";
const box = (name: string) => screen.getByRole<HTMLSelectElement>("combobox", { name });
const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });
const tab = (name: string) => screen.getByRole("tab", { name });
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

async function setup() {
  await i18n.changeLanguage("en");
  const read = vi.fn().mockResolvedValue(result);
  const write = vi.fn();
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (options.method) return write(path, options.method, JSON.parse(String(options.body)));
    if (path === base + "/groups") return { groups: [all, group] };
    if (path === base + "/members") return { members: [member, { ...member, membershipId: "m2", userId: "user2", email: "", displayName: "Lee" }] };
    if (path === base + "/groups/all/members" || path === base + "/groups/east/members") return { members: [member] };
    if (path.endsWith("/features")) return read(path, options.signal);
    if (path === chat("all") || path === chat("east")) return read(path, options.signal);
    throw new Error(path);
  });
  const user = userEvent.setup();
  const workspace = { id: "w", name: "Team", role: "admin", featureItems: null };
  const url = "/w/w/settings/groups";
  const router = createMemoryRouter([
    { path: url, id: "workspace", element: <WorkspaceGroupsRoute embedded />, loader: () => ({ workspace }) },
  ], { initialEntries: [url], hydrationData: { loaderData: { workspace: { workspace } } } });
  render(<RouterProvider router={router} />);
  await screen.findByText(member.email);
  const openChat = async () => {
    await user.click(tab("Chat"));
    return screen.findByRole<HTMLSelectElement>("combobox", { name: "Default model" });
  };
  const chooseGroup = async () => {
    await user.click(screen.getByRole("button", { name: /^East/ }));
    await screen.findByText(member.email);
  };
  return { user, openChat, chooseGroup, read, write };
}

test("the same passwordless member appears by name in the roster and policy preview", async () => {
  const { user, openChat, write } = await setup();
  expect(screen.getByText("Lee")).toBeTruthy();
  await openChat();
  write.mockResolvedValueOnce(result);
  await user.click(button("Preview"));
  const who = await screen.findByRole("combobox", { name: "Preview" });
  expect(within(who).getByRole<HTMLOptionElement>("option", { name: "Lee" }).value).toBe("m2");
  write.mockResolvedValueOnce(result);
  await user.selectOptions(who, "Lee");
  await waitFor(() => expect(write).toHaveBeenLastCalledWith(chat("all") + "/preview", "POST",
    expect.objectContaining({ membershipId: "m2" })));
});

test("out-of-range group priorities block both preview and save", async () => {
  const { user, openChat, chooseGroup, write } = await setup();
  await chooseGroup();
  await openChat();
  const field = screen.getByRole("spinbutton") as HTMLInputElement;
  for (const value of ["101", "-1", "2.5"]) {
    fireEvent.change(field, { target: { value } });
    expect(field.checkValidity()).toBe(false);
    await user.click(button("Preview"));
    await user.click(button("Save"));
    expect(write).not.toHaveBeenCalled();
  }
  for (const value of ["0", "100"]) {
    fireEvent.change(field, { target: { value } });
    expect(field.checkValidity()).toBe(true);
  }
});

test("members open first, all members sets the workspace default, and a switch restores the group's own draft", async () => {
  const { user, read, write, openChat, chooseGroup } = await setup();
  expect(tab("Members").getAttribute("aria-selected")).toBe("true");
  expect(read).not.toHaveBeenCalled();
  const model = await openChat();
  expect(read.mock.calls[0][0]).toBe(chat("all"));
  expect(screen.queryByRole("spinbutton")).toBeNull();
  expect(screen.queryByText("Use workspace settings")).toBeNull();
  await user.selectOptions(model, "Model One");
  await user.selectOptions(box("Thinking effort"), "low");
  await user.selectOptions(box("Allow members to switch models"), "false");
  await user.click(screen.getByRole("checkbox", { name: "Shared notes" }));
  await chooseGroup();
  expect(tab("Members").getAttribute("aria-selected")).toBe("true");
  expect((await openChat()).value).toBe("");
  expect(box("Allow members to switch models").value).toBe("");
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "Use workspace settings" }).checked).toBe(true);
  expect(button("Save").disabled).toBe(true);
  await user.click(screen.getByRole("button", { name: /^Everyone/ }));
  expect((await openChat()).value).toBe("m");
  const payload = { ...empty, modelConfigRef: "m", thinkingMode: "low", allowModelSwitch: false, sourceIds: ["a"] };
  write.mockResolvedValueOnce({ ...result, policy: { ...payload, revision: 1 } });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenCalledExactlyOnceWith(chat("all"), "PUT", payload);
  expect(button("Save").disabled).toBe(true);
});

test("preview includes unsaved changes and can be scoped to a current group member without granting access", async () => {
  const { user, openChat, chooseGroup, write } = await setup();
  await chooseGroup();
  await user.selectOptions(await openChat(), "m");
  await user.click(screen.getByRole("checkbox", { name: "Use workspace settings" }));
  const payload = { ...empty, modelConfigRef: "m", sourceIds: [] };
  write.mockResolvedValueOnce({ ...result, policy: payload });
  await user.click(button("Preview"));
  const who = await screen.findByRole("combobox", { name: "Preview" });
  expect(write).toHaveBeenCalledExactlyOnceWith(chat("east") + "/preview", "POST", payload);
  expect(within(who).getAllByRole("option").map(option => option.textContent)).toEqual(["East", member.email]);
  write.mockResolvedValueOnce({ ...result, policy: payload, effective: { ...result.effective, allowModelSwitch: false,
    modelConfigRef: "p" }, models: [{ id: "p", displayName: "Preview model", thinkingModes: [] }] });
  await user.selectOptions(who, member.email);
  await screen.findByText("Preview model");
  expect(write).toHaveBeenLastCalledWith(chat("east") + "/preview", "POST", { ...payload, membershipId: "m1" });
  expect(box("Default model").value).toBe("m");
  await user.selectOptions(box("Thinking effort"), "low");
  expect(screen.queryByText("Preview model")).toBeNull();
  expect(button("Save").disabled).toBe(false);
});

test("server conflicts identify both groups and stale writes keep edits until reload", async () => {
  const { user, openChat, chooseGroup, read, write } = await setup();
  await chooseGroup();
  await user.selectOptions(await openChat(), "m");
  write.mockRejectedValueOnce(new ApiError("chat_policy_invalid", 409, {
    issues: [{ code: "lock_conflict", groupIds: ["east", "all"] }],
  }));
  await user.click(button("Save"));
  const conflict = await screen.findByRole("alert");
  expect(conflict.textContent).toContain("Everyone");
  expect(conflict.textContent).toContain("East");
  await user.selectOptions(box("Allow members to switch models"), "false");
  expect(screen.queryByRole("alert")).toBeNull();
  write.mockRejectedValueOnce(new ApiError("chat_policy_changed", 409));
  await user.click(button("Save"));
  await screen.findByRole("alert");
  expect(box("Default model").value).toBe("m");
  expect(button("Save").disabled).toBe(true);
  read.mockResolvedValueOnce({ ...result, policy: { ...empty, revision: 2 } });
  await user.click(button("Reload"));
  await waitFor(() => expect(box("Default model").value).toBe(""));
  expect(write).toHaveBeenCalledTimes(2);
});

test("admins lock multiple libraries independently from model selection", async () => {
  const { user, openChat, chooseGroup, read, write } = await setup();
  await chooseGroup();
  const sources = [...result.sources, { id: "b", name: "Handbook" }];
  read.mockResolvedValueOnce({ ...result, sources });
  await openChat();
  const libraries = box("Allow members to switch libraries");
  expect(libraries.value).toBe("");
  await user.selectOptions(libraries, "false");
  expect(button("Save").disabled).toBe(false);
  expect(box("Allow members to switch models").value).toBe("");
  await user.click(screen.getByRole("checkbox", { name: "Use workspace settings" }));
  await user.click(screen.getByRole("checkbox", { name: "Shared notes" }));
  await user.click(screen.getByRole("checkbox", { name: "Handbook" }));
  const payload = { ...empty, allowSourceSwitch: false, sourceIds: ["a", "b"] };
  const effective = { ...result.effective, allowSourceSwitch: false, sourceIds: ["a", "b"] };
  write.mockResolvedValueOnce({ ...result, policy: payload, sources, effective });
  await user.click(button("Preview"));
  await screen.findByText("Shared notes / Handbook");
  expect(write).toHaveBeenLastCalledWith(chat("east") + "/preview", "POST", payload);
  write.mockResolvedValueOnce({ ...result, sources, effective, policy: { ...payload, revision: 1 } });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenLastCalledWith(chat("east"), "PUT", payload);
  expect(button("Save").disabled).toBe(true);
  await user.selectOptions(libraries, "");
  expect(button("Save").disabled).toBe(false);
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "Handbook" }).checked).toBe(true);
});

test("a deleted library can be removed and a seventeenth selection is prevented", async () => {
  const { user, openChat, read, write } = await setup();
  const sources = Array.from({ length: 17 }, (_, i) => ({ id: "s" + i, name: "Library " + i }));
  const ids = sources.slice(1, 16).map(source => source.id);
  read.mockResolvedValueOnce({ ...result, sources, policy: { ...empty, revision: 2, sourceIds: [...ids, "deleted"] },
    issues: [{ code: "source_unavailable", groupIds: ["all"] }] });
  await openChat();
  const library = screen.getByRole<HTMLInputElement>("checkbox", { name: "Library 0" });
  expect(library.disabled).toBe(true);
  await user.click(screen.getByRole("checkbox", { name: "Library unavailable" }));
  expect(library.disabled).toBe(false);
  await user.click(library);
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "Library 16" }).disabled).toBe(true);
  write.mockRejectedValueOnce(new ApiError("service_unavailable", 503));
  await user.click(button("Save"));
  await screen.findByRole("alert");
  expect(write).toHaveBeenCalledExactlyOnceWith(chat("all"), "PUT", { ...empty, revision: 2, sourceIds: [...ids, "s0"] });
  expect(library.checked).toBe(true);
  expect(button("Save").disabled).toBe(false);
});

test("the inherited model offers its own effort levels without pinning a model", async () => {
  const { user, openChat, chooseGroup, read, write } = await setup();
  await chooseGroup();
  read.mockResolvedValueOnce({ ...result, inheritedModelConfigRef: "m" });
  expect((await openChat()).value).toBe("");
  await user.selectOptions(box("Thinking effort"), "low");
  const payload = { ...empty, thinkingMode: "low" };
  write.mockResolvedValueOnce({ ...result, inheritedModelConfigRef: "m", policy: { ...payload, revision: 1 } });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenCalledExactlyOnceWith(chat("east"), "PUT", payload);
  expect(box("Default model").value).toBe("");
});

test("a CSRF rejection leaves the draft editable for a deliberate retry", async () => {
  const { user, openChat, write } = await setup();
  await user.selectOptions(await openChat(), "m");
  write.mockRejectedValueOnce(new ApiError("csrf_failed", 403));
  await user.click(button("Save"));
  await screen.findByRole("alert");
  expect(write).toHaveBeenCalledTimes(1);
  expect(box("Default model").value).toBe("m");
  const payload = { ...empty, modelConfigRef: "m" };
  write.mockResolvedValueOnce({ ...result, policy: { ...payload, revision: 1 } });
  await user.click(button("Save"));
  await screen.findByText("Saved");
  expect(write).toHaveBeenLastCalledWith(chat("all"), "PUT", payload);
});

test("a removed preview member does not prevent the next group preview", async () => {
  const { user, openChat, chooseGroup, write } = await setup();
  await chooseGroup();
  await openChat();
  write.mockResolvedValueOnce(result);
  await user.click(button("Preview"));
  const who = await screen.findByRole("combobox", { name: "Preview" });
  write.mockRejectedValueOnce(new ApiError("workspace_member_not_found", 404));
  await user.selectOptions(who, member.email);
  await screen.findByRole("alert");
  write.mockResolvedValueOnce(result);
  await user.click(button("Preview"));
  await screen.findByRole("combobox", { name: "Preview" });
  expect(box("Preview").value).toBe("");
  expect(write).toHaveBeenLastCalledWith(chat("east") + "/preview", "POST", empty);
});

test("a late response from another group never populates the visible controls", async () => {
  const { user, read, chooseGroup, openChat } = await setup();
  const pending = Promise.withResolvers<unknown>();
  read.mockReturnValueOnce(pending.promise);
  await user.click(tab("Chat"));
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  await chooseGroup();
  expect(read.mock.calls[0][1].aborted).toBe(true);
  expect((await openChat()).value).toBe("");
  pending.resolve({ ...result, policy: { ...empty, modelConfigRef: "m" } });
  await waitFor(() => expect(box("Default model").value).toBe(""));
});

test("the first save activates the all members policy even when its menu is unchanged", async () => {
  const { user, write, read } = await setup();
  const items = ["agent", "library", "extensions"];
  read.mockResolvedValue({ items, revision: 0 });
  write.mockResolvedValue({ items, revision: 1 });
  await user.click(tab("Permissions"));
  const agent = await screen.findByRole<HTMLInputElement>("checkbox", { name: "Agent" });
  expect(agent.checked && agent.disabled).toBe(true);
  expect(screen.getAllByRole("checkbox")).toHaveLength(3);
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "Plugins" }).checked).toBe(true);
  expect(button("Save").disabled).toBe(false);
  await user.click(button("Save"));
  expect(write).toHaveBeenCalledWith(base + "/groups/all/features", "PUT", { items, revision: 0 });
  await waitFor(() => expect(button("Save").disabled).toBe(true));
});

test("a custom group inherits the baseline until edited and can return to inheritance", async () => {
  const { user, write, read, chooseGroup } = await setup();
  read.mockImplementation(async path => path === base + "/groups/all/features"
    ? { items: ["agent", "library"], revision: 3 } : { items: null, revision: 0 });
  await chooseGroup();
  await user.click(tab("Permissions"));
  const inherit = await screen.findByRole<HTMLInputElement>("checkbox", { name: "Inherit from all members" });
  const library = screen.getByRole<HTMLInputElement>("checkbox", { name: "Library" });
  expect(inherit.checked).toBe(true);
  expect(library.disabled && library.checked).toBe(true);
  await user.click(inherit);
  library.focus();
  await user.keyboard(" ");
  expect(library.checked).toBe(false);
  await user.click(tab("Members"));
  await user.click(tab("Permissions"));
  expect((await screen.findByRole<HTMLInputElement>("checkbox", { name: "Library" })).checked).toBe(false);
  write.mockRejectedValueOnce(new ApiError("unavailable", 503))
    .mockResolvedValueOnce({ items: ["agent"], revision: 1 }).mockResolvedValueOnce({ items: null, revision: 2 });
  await user.click(button("Save"));
  expect((await screen.findByRole("alert")).textContent).toContain("Could not save permissions.");
  await user.click(button("Save"));
  expect(write).toHaveBeenLastCalledWith(base + "/groups/east/features", "PUT", { items: ["agent"], revision: 0 });
  await waitFor(() => expect(button("Save").disabled).toBe(true));
  await user.click(screen.getByRole("checkbox", { name: "Inherit from all members" }));
  await user.click(button("Save"));
  expect(write).toHaveBeenLastCalledWith(base + "/groups/east/features", "PUT", { items: null, revision: 1 });
});
