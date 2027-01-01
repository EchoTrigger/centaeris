// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, apiJson } from "../../src/api";
import { i18n } from "../../src/i18n";
import { type Catalog, type Item, type Preview, type Rule, catalogSchema, previewSchema } from "../../src/routes/IdentityGroupRules";
import WorkspaceGroupsRoute from "../../src/routes/WorkspaceGroupsRoute";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
afterEach(() => { cleanup(); vi.resetAllMocks(); vi.restoreAllMocks(); });

const endpoint = "/api/workspaces/ws/identity-groups";
const revision = "1".repeat(64);
const next = "2".repeat(64);
const ruleId = "40413199-9c04-467c-92a4-8be50f23a6d9";
const otherId = "42624736-36c0-4af3-8f3c-40d85da53ab7";
const directoryGroupId = "79da85e8-7bf8-493a-b2cb-e828627db3a8";
const member = { membershipId: "m1", userId: "9007199254740993", role: "member", email: "", displayName: "Lee",
  createdAt: "2026-03-09T18:06:13+00:00", identityGroupsPaused: false };
const rule: Rule = {
  name: "Short ID", providerId: "main", targets: [{ groupId: "g1", exclusiveSet: "category" }], excludedUserIds: [],
  condition: { mode: "basic", match: "all", conditions: [{ attribute: "user", operator: "lengthAtMost", values: [8] }] },
};
const item: Item = { ruleId, rule, state: "inactive", sourceAvailable: true, hasChanges: true, version: 0,
  retained: { count: 0, earliest: null, latest: null } };
const active: Item = { ...item, version: 1, hasChanges: false, state: "active" };
const group = { id: "g1", name: "Target", manualCount: 0, managed: true, exclusiveSet: "category", restrictedCount: 2, retainedRules: [] };
const catalog: Catalog = {
  revision, providers: [
    { id: "main", displayName: "Campus", attributes: ["user", "role"], directoryGroups: [] },
    { id: "directory", displayName: "Directory", attributes: [], directoryGroups: [{ id: directoryGroupId, name: "Research" }] },
  ],
  groups: [group, { ...group, id: "g2", name: "Manual", manualCount: 1, managed: false, restrictedCount: 0, exclusiveSet: "" },
    { ...group, id: "g3", name: "Another", managed: false, restrictedCount: 0, exclusiveSet: "" }], rules: [item],
};
const preview: Preview = { affectedGroupIds: ["g1"], conflicts: [], confirmation: null, impact: null, test: null };
const observation: Preview["test"] = { matched: true, reason: "matched", paused: false, excluded: false,
  effectiveGroupIds: [], conflictingGroupIds: [], verifiedAt: null };
type Impact = NonNullable<Preview["impact"]>;
const distribution = { added: 0, retained: 0, removed: 0, reissued: 0 };
const effective = { gained: 0, lost: 0, unchanged: 0 };
const metrics = { pending: 0, conflicts: 0, resolved: 0, independent: 0 };
const row: Impact["groups"][number] = {
  groupId: "g1", name: "Target", relation: "direct", restrictedCount: 0, distribution, effective, ...metrics,
};
const impact: Impact = { ...metrics, distribution, members: 0, assignments: 0, effectiveMembersChanged: 0, groups: [row] };
const activation: Impact = { ...impact, pending: null, groups: [{ ...row, pending: null }] };
const exclusive: Impact = { ...impact, distribution: null, groups: [{ ...row, distribution: null }] };
const removed = { ...distribution, removed: 3 };
const revocation: Impact = {
  ...impact, members: 3, assignments: 3, distribution: removed, effectiveMembersChanged: 2, resolved: 1, independent: 1,
  groups: [
    { ...row, name: "教学资料", distribution: removed, effective: { ...effective, lost: 1, unchanged: 1 }, independent: 1 },
    { ...row, groupId: "g3", name: "研究资料", relation: "related", restrictedCount: 2,
      distribution: null, effective: { ...effective, gained: 1 }, resolved: 1 },
  ],
};
function example(intent: string) {
  if (intent === "changeExclusiveSet") return exclusive;
  if (intent === "activate") return activation;
  if (intent === "revoke") return revocation;
  return impact;
}
const receipt = { revision: next, ruleId, impact: null };
const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });
const combo = (name: string) => screen.getByRole<HTMLSelectElement>("combobox", { name });
const input = (name: string) => screen.getByRole<HTMLInputElement>("textbox", { name });
const dialogButton = (name: string) => within(screen.getByRole("dialog")).getByRole<HTMLButtonElement>("button", { name });
const ready = (name: string) => waitFor(() => expect(button(name).disabled).toBe(false), { timeout: 2400 });
const edit = "?tab=rules&action=edit&ruleId=" + ruleId;
const view = "?tab=rules&ruleId=" + ruleId;

async function setup(query = "?tab=rules", data: Catalog = catalog, role = "admin", language = "zh-CN", roster = [member]) {
  await i18n.changeLanguage(language);
  const read = vi.fn().mockResolvedValue(data);
  const write = vi.fn().mockImplementation(async (path: string) => ({
    ...receipt,
    ruleId: path.endsWith("/exclusive-set") ? null : path.includes(otherId) ? otherId : ruleId,
    impact: path.endsWith("/rules") || path.endsWith(ruleId) ? null : example(path.endsWith("/exclusive-set") ? "changeExclusiveSet" : path.split("/").at(-1)!),
  }));
  const check = vi.fn().mockImplementation(async body => {
    if (body.intent === "save") return preview;
    if (body.intent === "test") return { ...preview, test: observation };
    const result = example(body.intent);
    return { ...preview, impact: result, affectedGroupIds: result.groups.map(g => g.groupId), confirmation: "confirm-" + body.intent };
  });
  const changed = vi.fn();
  const workspace = { id: "ws", name: "Workspace", role };
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    const body = options.body && JSON.parse(String(options.body));
    if (path === endpoint + "/preview" && options.method === "POST") return check(body, options.signal);
    if (options.method) return write(path, options.method, body);
    if (path === endpoint) return read();
    if (path === endpoint + "/rules/" + ruleId) return {
      revision: data.revision, item: data.rules[0], published: data.rules[0].version ? rule : null,
    };
    if (path === endpoint + "/groups/g1/members/m1/rules") return { ruleIds: [ruleId] };
    if (path.endsWith("/groups")) return { groups: data.groups.map(g => ({ id: g.id, name: g.name, kind: "custom", identityManaged: g.managed })) };
    if (path.endsWith("/members")) return { members: roster };
    if (path === "/api/workspaces") return { workspaces: [] };
    throw new Error(path);
  });
  const url = "/w/ws/settings/groups";
  const router = createMemoryRouter([
    { path: url, id: "workspace", loader: () => ({ workspace }),
      element: <WorkspaceGroupsRoute embedded onModelsChanged={changed} /> },
    { path: "/w/ws/app", element: <div>Home</div> },
    { path: "/workspaces", element: <div>Chooser</div> },
  ], { initialEntries: [url + query], hydrationData: { loaderData: { workspace: { workspace } } } });
  const user = userEvent.setup();
  render(<RouterProvider router={router} />);
  return { user, read, check, write, changed, router };
}

test("managed group rosters remain read-only and manual groups keep their controls", async () => {
  const { user } = await setup("");
  await screen.findByText("Lee");
  expect(screen.getByRole<HTMLInputElement>("checkbox").disabled).toBe(true);
  expect(screen.queryByRole("button", { name: "删除 Target" })).toBeNull();
  await user.click(screen.getByText("Manual"));
  expect((await screen.findByRole<HTMLInputElement>("checkbox")).disabled).toBe(false);
  expect(button("删除 Manual")).toBeTruthy();
});

test("new drafts use typed values, omit samples from saves, ignore double submission and remain inactive", async () => {
  const { user, read, check, write } = await setup("", { ...catalog, rules: [] });
  await user.click(screen.getByRole("link", { name: "规则" }));
  await user.click(await screen.findByRole("button", { name: "添加规则" }));
  await user.type(await screen.findByRole("textbox", { name: "名称" }), "Short ID");
  await user.selectOptions(combo("身份源"), "main");
  expect(screen.queryByRole("combobox", { name: "匹配方式" })).toBeNull();
  await user.selectOptions(combo("字段"), "user");
  await user.selectOptions(combo("条件"), "lengthAtMost");
  await user.type(input("值"), "8");
  await user.click(combo("搜索用户组"));
  expect(screen.getByRole("option", { name: /Manual/ }).getAttribute("aria-disabled")).toBe("true");
  await user.keyboard("{ArrowDown}{Enter}");
  await ready("保存");
  expect(check).toHaveBeenCalledWith({ intent: "save", revision, rule }, expect.any(AbortSignal));
  expect(check).toHaveBeenCalledTimes(1);
  await user.type(input("user"), "00000001");
  await user.click(button("试算"));
  expect(await screen.findByText("模拟 · 条件命中")).toBeTruthy();
  expect(check).toHaveBeenLastCalledWith({ intent: "test", rule, revision, sampleAttributes: { user: "00000001" } }, expect.anything());
  await user.type(input("user"), "1");
  expect(screen.queryByText("模拟 · 条件命中")).toBeNull();
  check.mockResolvedValueOnce({ ...preview, test: { ...observation, matched: false, reason: "not_matched" } });
  await user.click(button("试算"));
  await screen.findByText("模拟 · 条件未命中");
  expect(check).toHaveBeenLastCalledWith(expect.objectContaining({ sampleAttributes: { user: "000000011" } }), expect.anything());
  read.mockResolvedValue({ ...catalog, revision: next });
  await user.dblClick(button("保存"));
  await screen.findByText("已保存，尚未启用");
  expect(document.activeElement).toBe(button("Short ID"));
  expect(write).toHaveBeenCalledTimes(1);
  expect(write).toHaveBeenCalledWith(endpoint + "/rules", "POST", { revision, rule, requestId: expect.any(String) });
  await user.click(button("启用"));
  await screen.findByRole("dialog", { name: "启用" });
  expect(dialogButton("确认").disabled).toBe(false);
  expect(screen.getByText("待验证人数未知")).toBeTruthy();
  expect(screen.queryByText(/旧任务不会恢复/)).toBeNull();
  expect(write).toHaveBeenCalledTimes(1);
});

test("switching modes preserves unsaved inputs and sends only the active condition", async () => {
  const { user, check, write } = await setup(edit);
  await screen.findByDisplayValue("8");
  await user.click(button("添加条件"));
  await user.selectOptions(combo("匹配方式"), "any");
  await user.selectOptions(screen.getAllByRole("combobox", { name: "字段" })[1], "role");
  await user.selectOptions(screen.getAllByRole("combobox", { name: "条件" })[1], "exists");
  await ready("保存");
  expect(check.mock.lastCall?.[0].rule.condition).toMatchObject({ match: "any",
    conditions: [expect.anything(), { attribute: "role", operator: "exists", values: [] }] });
  await user.click(screen.getByLabelText("高级表达式"));
  const editor = await screen.findByRole("textbox", { name: "CEL 表达式" });
  await user.click(button("user"));
  expect(editor.textContent).toBe('attributes["user"]');
  await user.click(screen.getByLabelText("基础条件"));
  expect(combo("匹配方式").value).toBe("any");
  expect(input("值").value).toBe("8");
  await user.click(screen.getByLabelText("高级表达式"));
  expect((await screen.findByRole("textbox", { name: "CEL 表达式" })).textContent).toBe('attributes["user"]');
  check.mockRejectedValueOnce(new ApiError("identity_group_expression_invalid", 400));
  const warning = await screen.findByText(/请检查 CEL 表达式/);
  const invalidEditor = screen.getByRole("textbox", { name: "CEL 表达式" });
  expect(invalidEditor.getAttribute("aria-invalid")).toBe("true");
  expect(invalidEditor.getAttribute("aria-errormessage")).toBe(warning.id);
  expect(warning.getAttribute("role")).toBe("alert");
  expect(button("保存").disabled).toBe(true);
  expect(check.mock.lastCall?.[0].rule.condition).toEqual({ mode: "advanced", expression: 'attributes["user"]' });
  expect(write).not.toHaveBeenCalled();
});

test("source switches require confirmation and directory selections only submit the chosen stable id", async () => {
  const { user, write } = await setup(edit);
  await screen.findByDisplayValue("8");
  await user.selectOptions(combo("身份源"), "directory");
  await user.keyboard("{Escape}");
  expect(combo("身份源").value).toBe("main");
  await user.selectOptions(combo("身份源"), "directory");
  await user.click(dialogButton("确认"));
  await user.click(combo("搜索目录组"));
  await user.click(screen.getByRole("option", { name: "Research" }));
  expect(screen.queryByLabelText("合成样例")).toBeNull();
  await ready("保存");
  await user.click(button("保存"));
  expect(write).toHaveBeenCalledWith(endpoint + "/rules/" + ruleId, "PUT", {
    rule: { ...rule, providerId: "directory", condition: { mode: "directory", directoryGroupId } }, revision, requestId: expect.any(String),
  });
});

test("missing directory sources remain identifiable even after same-name recreation", async () => {
  const saved: Rule = { ...rule, providerId: "directory", condition: { mode: "directory", directoryGroupId: otherId } };
  const { user, write, check } = await setup(view, { ...catalog, rules: [{ ...item, rule: saved, sourceAvailable: false }] });
  await screen.findByText(new RegExp(otherId));
  expect(screen.queryByRole("button", { name: "启用" })).toBeNull();
  await user.click(button("删除规则"));
  await screen.findByRole("dialog");
  expect(check.mock.lastCall?.[0]).toEqual({ revision, ruleId, intent: "delete", removeAssignments: false });
  await user.click(dialogButton("确认"));
  expect(write).toHaveBeenCalledWith(endpoint + "/rules/" + ruleId + "/delete", "POST",
    { revision, confirmation: "confirm-delete", removeAssignments: false, requestId: expect.any(String) });
});

test("unsupported fields, mixed conditions and malformed responses do not reach the editor", async () => {
  for (const bad of [
    { ...rule, excluded_user_ids: [] }, { ...rule, condition: { ...rule.condition, directoryGroupId } },
    { ...rule, targets: [...rule.targets, ...rule.targets] }, { ...rule, excludedUserIds: ["9", "9"] },
    { ...rule, condition: { mode: "basic", match: "all", conditions: [{ attribute: "user", operator: "lengthAtMost", values: ["8"] }] } },
  ]) expect(catalogSchema.safeParse({ ...catalog, rules: [{ ...item, rule: bad }] }).success).toBe(false);
  const malformed = { ...catalog, rules: [{ ...item, unsupported: true }] };
  await setup(edit, malformed);
  await screen.findByRole("alert");
  expect(screen.queryByRole("textbox", { name: "名称" })).toBeNull();
});

test("a late response never validates a newer draft, and a conflicted save keeps the draft for comparison", async () => {
  const { user, read, check, write } = await setup(edit);
  const old = Promise.withResolvers<Preview>();
  check.mockReturnValueOnce(old.promise).mockResolvedValueOnce({ ...preview, conflicts: [{ groupId: "g1", reason: "duplicate_rule" }] });
  await waitFor(() => expect(check).toHaveBeenCalledTimes(1));
  const signal = check.mock.calls[0][1];
  await user.type(input("名称"), " A");
  expect(signal.aborted).toBe(true);
  await screen.findByText(/与其他规则重复/);
  await act(async () => { old.resolve(preview); });
  expect(button("保存").disabled).toBe(true);
  await user.type(input("名称"), "B");
  await ready("保存");
  write.mockRejectedValueOnce(new ApiError("identity_groups_changed", 409));
  await user.click(button("保存"));
  await screen.findByRole("alert");
  read.mockResolvedValue({ ...catalog, revision: next, rules: [{ ...item, rule: { ...rule, name: "Changed" } }] });
  await waitFor(() => expect(document.activeElement).toBe(button("重新加载并比较")));
  await user.keyboard("{Escape}");
  await screen.findByRole("dialog", { name: "放弃更改？" });
  await user.click(dialogButton("取消"));
  await user.click(button("重新加载并比较"));
  await screen.findByText("Changed");
  expect(input("名称").value).toBe("Short ID AB");
  expect(button("保存").disabled).toBe(true);
  await user.click(button("保留草稿，重新检查"));
  await ready("保存");
  expect(check.mock.lastCall?.[0].revision).toBe(next);
  expect(write).toHaveBeenCalledTimes(1);
});

test("failed CSRF and transport checks keep the draft, retry uses a stable id and ignores untrusted error details", async () => {
  const { user, write } = await setup(edit);
  await ready("保存");
  write.mockRejectedValueOnce(new ApiError("csrf_failed", 403, { error: "csrf_failed", diagnostic: "secret" }))
    .mockRejectedValueOnce(new Error("secret"));
  await user.click(button("保存"));
  await screen.findByText(/请求被拒绝/);
  await waitFor(() => expect(document.activeElement).toBe(button("保存")));
  await user.click(button("保存"));
  await screen.findByText(/未能确认更改/);
  expect(screen.queryByText(/secret/)).toBeNull();
  expect(input("名称").value).toBe("Short ID");
  expect(write.mock.calls[0][2].requestId).toBe(write.mock.calls[1][2].requestId);
});

test("active rules only allow viewing, member tests and deactivation, never an edit via the URL", async () => {
  const { user, check, write } = await setup(edit, { ...catalog, rules: [active] });
  await screen.findByRole("button", { name: "停用" });
  expect(screen.queryByRole("button", { name: "编辑规则" })).toBeNull();
  expect(screen.queryByRole("button", { name: "删除规则" })).toBeNull();
  await user.type(input("user"), "00001234");
  await user.click(screen.getByLabelText("已有成员"));
  await user.click(combo("搜索已有成员"));
  await user.click(await screen.findByRole("option", { name: "Lee" }));
  check.mockResolvedValueOnce({ ...preview, test: { ...observation, matched: null, reason: "needs_verification",
    paused: true, excluded: true, effectiveGroupIds: ["g1"], conflictingGroupIds: ["g1", "g3"], verifiedAt: member.createdAt } });
  await user.click(button("试算"));
  await screen.findByText("需下次验证");
  expect(check.mock.lastCall?.[0]).toEqual({ intent: "test", revision, ruleId, rule, membershipId: "m1" });
  expect(screen.getByText(/已排除/)).toBeTruthy();
  expect(screen.getByText(/自动分组已暂停/)).toBeTruthy();
  expect(screen.getByText(/当前有效组为 Target/)).toBeTruthy();
  expect(screen.getByText(/互斥冲突涉及 Target, Another/)).toBeTruthy();
  await user.click(button("停用"));
  await screen.findByText(/停止新增和更新成员/);
  await user.click(dialogButton("确认"));
  expect(write).toHaveBeenCalledWith(endpoint + "/rules/" + ruleId + "/deactivate", "POST",
    { revision, confirmation: "confirm-deactivate", requestId: expect.any(String) });
});

test("deletion starts with retention and an immediate revoke requires a fresh preview", async () => {
  const { user, check, write } = await setup(view);
  await user.click(await screen.findByRole("button", { name: "删除规则" }));
  await screen.findByRole("dialog", { name: "删除规则" });
  const box = screen.getByRole<HTMLInputElement>("checkbox", { name: "同时撤销已有分配" });
  expect(box.checked).toBe(false);
  expect(dialogButton("确认").disabled).toBe(false);
  const delayed = Promise.withResolvers<Preview>();
  check.mockReturnValueOnce(delayed.promise);
  await user.click(box);
  expect(dialogButton("确认").disabled).toBe(true);
  expect(check.mock.lastCall?.[0]).toEqual({ intent: "delete", revision, ruleId, removeAssignments: true });
  await act(async () => { delayed.resolve({ ...preview, impact, confirmation: "fresh" }); });
  await user.click(dialogButton("确认"));
  expect(write).toHaveBeenCalledWith(endpoint + "/rules/" + ruleId + "/delete", "POST",
    { revision, confirmation: "fresh", removeAssignments: true, requestId: expect.any(String) });
});

test("publication identifies newly excluded members and preserves their stable IDs", async () => {
  const edited = { ...item, version: 1, rule: { ...rule, excludedUserIds: [member.userId] } };
  const { user } = await setup("?tab=rules", { ...catalog, rules: [edited] });
  await user.click(await screen.findByRole("button", { name: "操作 · Short ID" }));
  await user.click(await screen.findByRole("menuitem", { name: "启用" }));
  const modal = await screen.findByRole("dialog");
  await within(modal).findByText("Lee · " + member.userId);
  expect(dialogButton("确认").disabled).toBe(false);
});

test("an exclusion limit is checked before suggesting deactivation, including after navigation", async () => {
  const full = { ...active, rule: { ...rule, excludedUserIds: Array.from({ length: 100 }, (_, i) => String(i + 1)) } };
  const first = await setup("", { ...catalog, rules: [full] });
  await first.user.click(await screen.findByRole("button", { name: "从规则排除" }));
  const choice = await screen.findByRole<HTMLButtonElement>("button", { name: /Short ID · Campus/ });
  expect(choice.disabled).toBe(true);
  expect(choice.textContent).toContain("已排除 100 人");
  expect(first.write).not.toHaveBeenCalled();
  cleanup();

  const { user, read, write } = await setup("", { ...catalog, rules: [active] });
  await user.click(await screen.findByRole("button", { name: "从规则排除" }));
  const available = await screen.findByRole("button", { name: /Short ID · Campus/ });
  read.mockResolvedValueOnce({ ...catalog, rules: [full] });
  await user.click(available);
  await screen.findByText(/已排除 100 人/);
  expect(screen.queryByRole("button", { name: "停用" })).toBeNull();
  expect(write).not.toHaveBeenCalled();
});

test("members who share a name and lack email can be distinguished and selected by account ID", async () => {
  const namesake = { ...member, userId: "12678", membershipId: "m2" };
  const { user, check } = await setup(edit, catalog, "admin", "zh-CN", [member, namesake]);
  await screen.findByRole("button", { name: "保存" });
  await user.type(combo("搜索要排除的成员"), "12678");
  await user.click(await screen.findByRole("option", { name: "Lee · 12678" }));
  expect(button("移除 Lee · 12678")).toBeTruthy();
  await ready("保存");
  expect(check.mock.lastCall?.[0].rule.excludedUserIds).toEqual(["12678"]);
  await user.click(screen.getByLabelText("已有成员"));
  await user.click(combo("搜索已有成员"));
  await user.click(await screen.findByRole("option", { name: "Lee · " + member.userId }));
  await user.click(button("试算"));
  await waitFor(() => expect(check.mock.lastCall?.[0].membershipId).toBe("m1"));
});

test("excluding from a managed roster goes through the contributing rule and explicit activation", async () => {
  const { user, read, write, check } = await setup("", { ...catalog, rules: [active] });
  await user.click(await screen.findByRole("button", { name: "从规则排除" }));
  const choice = await screen.findByRole("button", { name: /Short ID · Campus/ });
  await user.click(choice);
  await user.click(await screen.findByRole("button", { name: "停用" }));
  await screen.findByRole("dialog", { name: "停用" });
  const inactive: Item = { ...active, state: "inactive", retained: { count: 1, earliest: member.createdAt, latest: member.createdAt } };
  read.mockResolvedValueOnce({ ...catalog, rules: [inactive] });
  await user.click(dialogButton("确认"));
  await screen.findByRole("button", { name: "移除 Lee" });
  expect(combo("身份源").disabled).toBe(true);
  const excluded = { ...rule, excludedUserIds: [member.userId] };
  await ready("保存");
  expect(check.mock.lastCall?.[0].rule).toEqual(excluded);
  read.mockResolvedValueOnce({ ...catalog, rules: [{ ...inactive, rule: excluded, hasChanges: true }] });
  await user.click(button("保存"));
  await screen.findByText("已保存，尚未启用");
  expect(write.mock.calls.map(([url]) => url)).toEqual([endpoint + "/rules/" + ruleId + "/deactivate", endpoint + "/rules/" + ruleId]);
  await user.click(button("启用"));
  await screen.findByRole("dialog", { name: "启用" });
  await user.click(dialogButton("确认"));
  expect(write.mock.lastCall?.[0]).toBe(endpoint + "/rules/" + ruleId + "/activate");
});

test("exclusive-set changes and early revocation of deleted rules are separate confirmed actions", async () => {
  const deleted = { ...group, retainedRules: [{ ruleId: otherId, name: "Legacy", count: 1 }] };
  const { user, write, check } = await setup("", { ...catalog, groups: [deleted] });
  await screen.findByText("已删除规则保留的分配");
  await user.clear(input("互斥集"));
  await user.type(input("互斥集"), "revised");
  await user.click(button("更改互斥集"));
  await screen.findByRole("dialog", { name: "更改互斥集" });
  expect(check.mock.lastCall?.[0]).toEqual({ revision, intent: "changeExclusiveSet", groupId: "g1", exclusiveSet: "revised" });
  await user.click(dialogButton("确认"));
  expect(write.mock.lastCall).toEqual([endpoint + "/groups/g1/exclusive-set", "PUT",
    { revision, confirmation: "confirm-changeExclusiveSet", exclusiveSet: "revised", requestId: expect.any(String) }]);
  await user.click(await screen.findByRole("button", { name: "撤销已有分配" }));
  const dialog = await screen.findByRole("dialog", { name: "撤销「Legacy」的全部分配" });
  expect(within(dialog).queryByRole("button", { name: "撤销已有分配" })).toBeNull();
  expect(check.mock.lastCall?.[0]).toEqual({ revision, intent: "revoke", ruleId: otherId });
  const delayed = Promise.withResolvers<unknown>();
  write.mockReturnValueOnce(delayed.promise);
  await user.click(dialogButton("确认"));
  expect(write.mock.lastCall).toEqual([endpoint + "/rules/" + otherId + "/revoke", "POST",
    { revision, confirmation: "confirm-revoke", requestId: expect.any(String) }]);
  expect(dialogButton("确认中…").disabled).toBe(true);
  await act(async () => { delayed.resolve({ ...receipt, ruleId: otherId, impact: revocation }); });
});

test("Escape dismisses a picker before prompting to discard, then returns focus to Add rule", async () => {
  const { user, write } = await setup();
  await user.click(await screen.findByRole("button", { name: "添加规则" }));
  await user.type(await screen.findByRole("textbox", { name: "名称" }), "Unsaved");
  await user.click(combo("搜索用户组"));
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.queryByRole("listbox")).toBeNull();
  await user.keyboard("{Escape}");
  await screen.findByRole("dialog", { name: "放弃更改？" });
  await user.click(dialogButton("确认"));
  await waitFor(() => expect(document.activeElement).toBe(button("添加规则")));
  expect(write).not.toHaveBeenCalled();
});

test("filters cover expressions, state and source, with keyboard access to only the current actions", async () => {
  const advanced: Rule = { ...rule, name: "Advanced", condition: { mode: "advanced", expression: 'size(attributes["user"]) <= 8' } };
  const { user } = await setup("?tab=rules", { ...catalog, rules: [item, { ...active, ruleId: otherId, rule: advanced }] }, "owner", "en");
  await screen.findByText("Advanced");
  await user.type(screen.getByRole("searchbox"), "size(");
  expect(screen.queryByText("Short ID")).toBeNull();
  await user.selectOptions(combo("Status"), "inactive");
  expect(screen.getByText("No matches")).toBeTruthy();
  await user.selectOptions(combo("Status"), "active");
  await user.selectOptions(combo("Identity source"), "directory");
  expect(screen.getByText("No matches")).toBeTruthy();
  await user.selectOptions(combo("Identity source"), "main");
  button("Actions for Advanced").focus();
  await user.keyboard("{Enter}");
  await screen.findByRole("menuitem", { name: "Deactivate" });
  expect(screen.queryByRole("menuitem", { name: "Edit rule" })).toBeNull();
  expect(screen.queryByRole("menuitem", { name: "Delete rule" })).toBeNull();
});

test("unauthorized visitors do not load the catalog and losing access clears a dirty editor", async () => {
  const { read } = await setup(view, catalog, "member");
  await screen.findByText("Home");
  expect(read).not.toHaveBeenCalled();
  cleanup();
  const { check } = await setup(edit);
  await screen.findByDisplayValue("8");
  check.mockRejectedValue(new ApiError("workspace_not_found", 404));
  fireEvent.change(input("名称"), { target: { value: "Changed" } });
  await screen.findByText("Chooser");
  expect(screen.queryByDisplayValue("Changed")).toBeNull();
});

test("empty samples, typed integers and lists are distinct from text, with no synthetic member context", async () => {
  const { user, check } = await setup(edit);
  await ready("试算");
  check.mockResolvedValueOnce({ ...preview, test: { ...observation, matched: false, reason: "missing" } });
  await user.click(button("试算"));
  await screen.findByText("模拟 · 缺少字段");
  expect(check.mock.lastCall?.[0]).toEqual({ revision, intent: "test", rule, ruleId, sampleAttributes: {} });
  await user.selectOptions(combo("user · 值类型"), "integer");
  await user.type(input("user"), "7");
  check.mockResolvedValueOnce({ ...preview, test: { ...observation, matched: false, reason: "invalid_type" } });
  await user.click(button("试算"));
  await screen.findByText("模拟 · 字段类型不符");
  expect(check.mock.lastCall?.[0].sampleAttributes).toEqual({ user: 7 });
  await user.selectOptions(combo("user · 值类型"), "integerList");
  await user.type(input("user"), "{Enter}11");
  check.mockResolvedValueOnce({ ...preview, test: { ...observation, matched: false, reason: "invalid_type" } });
  await user.click(button("试算"));
  expect(check.mock.lastCall?.[0].sampleAttributes).toEqual({ user: [7, 11] });
});

test("invalid preview shapes, evaluator outages and unrelated write receipts cannot report success", async () => {
  const { user, check, write } = await setup(edit);
  check.mockResolvedValueOnce({ ...preview, confirmation: "unrelated" })
    .mockRejectedValueOnce(new ApiError("identity_group_evaluator_unavailable", 503));
  await screen.findByText("无法检查分组规则。");
  expect(button("保存").disabled).toBe(true);
  await user.click(button("重新加载"));
  await screen.findByText(/暂时无法检查规则/);
  expect(button("保存").disabled).toBe(true);
  await user.click(button("重新加载"));
  await ready("保存");
  write.mockResolvedValueOnce({ ...receipt, ruleId: otherId });
  await user.click(button("保存"));
  await screen.findByText(/未能确认更改/);
  expect(input("名称").value).toBe("Short ID");
});

test("switching back to retain cannot reuse an earlier confirmation while the new preview is pending", async () => {
  const { user, check, write } = await setup(view);
  await user.click(await screen.findByRole("button", { name: "删除规则" }));
  const box = await screen.findByRole("checkbox", { name: "同时撤销已有分配" });
  const aborted = Promise.withResolvers<Preview>();
  const last = Promise.withResolvers<Preview>();
  check.mockReturnValueOnce(aborted.promise).mockReturnValueOnce(last.promise);
  await user.click(box);
  await user.click(box);
  await act(async () => { aborted.resolve({ ...preview, impact, confirmation: "wrong" }); });
  expect(dialogButton("确认").disabled).toBe(true);
  await act(async () => { last.resolve({ ...preview, impact, confirmation: "new" }); });
  await screen.findByText("当前成员资格不变");
  await user.click(dialogButton("确认"));
  expect(write.mock.lastCall?.[2]).toMatchObject({ confirmation: "new", removeAssignments: false });
});

test("a re-granted assignment is deduplicated in the total without implying that old tasks resume", async () => {
  const { user, check } = await setup(view);
  const delta = { added: 1, removed: 1, retained: 0, reissued: 1 };
  check.mockResolvedValueOnce({
    ...preview, confirmation: "reassign", impact: { ...impact, members: 1, assignments: 1, distribution: delta,
      groups: [{ ...row, distribution: delta, effective: { ...effective, unchanged: 1 } }] },
  });
  await user.click(await screen.findByRole("button", { name: "启用" }));
  const dialog = await screen.findByRole("dialog");
  expect(await within(dialog).findByText("当前成员资格不变")).toBeTruthy();
  await user.click(within(dialog).getByText("查看影响详情"));
  expect(within(dialog).getByText("0 人待验证")).toBeTruthy();
  expect(within(dialog).getByText(/1 份分配先撤销再重新签发.*旧任务不能使用新分配/)).toBeTruthy();
});

test("revocation distinguishes real membership changes from rule assignments and includes related groups", async () => {
  const draft = { ...rule, name: "短编号核验", targets: [{ groupId: "g2", exclusiveSet: "" }] };
  const { user, write } = await setup(view, { ...catalog,
    groups: [group, { ...group, id: "g2", name: "教学服务" }, { ...group, id: "g3", name: "另一名称", restrictedCount: 9 }],
    rules: [{ ...item, version: 1, rule: draft, retained: { count: 3, earliest: null, latest: null } }],
  });
  await user.click(await screen.findByRole("button", { name: "撤销已有分配" }));
  const modal = await screen.findByRole("dialog", { name: "撤销「短编号核验」的全部分配" });
  const scope = within(modal);
  expect(document.activeElement).toBe(dialogButton("取消"));
  expect(await scope.findByText("1 人失去资格")).toBeTruthy();
  expect(scope.getByText("1 人恢复资格")).toBeTruthy();
  expect(scope.queryByText("另一名称")).toBeNull();
  expect(scope.queryByText(/9 项受限资料/)).toBeNull();
  const summary = scope.getByText("查看影响详情");
  expect(summary.closest("details")?.open).toBe(false);
  await user.click(summary);
  expect(summary.closest("details")?.open).toBe(true);
  expect(scope.getByText("撤销 3 份分配，2 人的资格会变化。")).toBeTruthy();
  expect(scope.getByText("1 人通过其他来源保留资格")).toBeTruthy();
  expect(scope.getByText("1 人解除互斥，关联 2 项受限资料")).toBeTruthy();
  expect(scope.getByText("教学服务")).toBeTruthy();
  expect(scope.getByText("尚未发布，不受影响")).toBeTruthy();
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(write).not.toHaveBeenCalled();
});

test("inconsistent, partial and obsolete impact data never enable confirmation", async () => {
  for (const bad of [
    { ...impact, members: 1 },
    { ...impact, groups: [row, row] },
    { ...impact, groups: [{ ...row, resolved: 1 }] },
    { ...impact, groups: [{ ...row, pending: undefined }] },
    { ...impact, groups: [{ ...row, restrictedCount: "0" }] },
    { ...impact, groups: [{ ...row, independent: -1 }] },
    { ...impact, groups: [{ ...row, groupId: "g2" }] },
    { ...impact, groups: [{ ...row, distribution: null }] },
    { ...impact, groups: [{ ...row, effective: { ...effective, lost: 1 } }] },
    { ...impact, distribution: { ...distribution, reissued: 1 } },
    { ...impact, added: 0 },
  ]) {
    expect(previewSchema.safeParse({ ...preview, confirmation: "fake", impact: bad }).success).toBe(false);
  }
  const { user, write, check } = await setup(view);
  check.mockResolvedValueOnce({ ...preview, impact: exclusive, confirmation: "wrong-intent" });
  await user.click(await screen.findByRole("button", { name: "启用" }));
  await within(screen.getByRole("dialog")).findByText("无法检查分组规则。");
  expect(dialogButton("确认").disabled).toBe(true);
  expect(write).not.toHaveBeenCalled();
});

test("an action replay refreshes only for the original request and never renders historical counts as live", async () => {
  const { user, write, read } = await setup(view);
  await user.click(await screen.findByRole("button", { name: "启用" }));
  const old = { added: 8, removed: 0, retained: 0, pending: null };
  const archived = { kind: "historical", action: "activate", revision: next, ruleId,
    historicalImpact: { ...old, members: 8, assignments: 8, conflicts: 0, resolved: 0, independent: 0,
      groups: [{ ...old, groupId: "g1" }] } };
  write.mockResolvedValueOnce({ ...archived, requestId: otherId });
  await user.click(dialogButton("确认"));
  await screen.findByText(/未能确认更改/);
  const { requestId } = write.mock.lastCall?.[2];
  write.mockResolvedValueOnce({ ...archived, requestId });
  await user.click(dialogButton("确认"));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(write.mock.lastCall?.[2].requestId).toBe(requestId);
  expect(read).toHaveBeenCalledTimes(2);
  expect(screen.queryByText(/新增 8 份分配/)).toBeNull();
});

test("dismissed menu actions and discarded edits return focus to the originating controls", async () => {
  const { user, write } = await setup();
  const opener = "操作 · Short ID";
  await user.click(await screen.findByRole("button", { name: opener }));
  await user.click(await screen.findByRole("menuitem", { name: "删除规则" }));
  const dialog = await screen.findByRole("dialog");
  await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));
  await user.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(button(opener)));
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("menuitem", { name: "编辑规则" }));
  await user.type(await screen.findByRole("textbox", { name: "名称" }), " draft");
  await user.click(button("取消"));
  await screen.findByRole("dialog", { name: "放弃更改？" });
  await user.click(dialogButton("确认"));
  await waitFor(() => expect(document.activeElement).toBe(button(opener)));
  await user.click(button("Short ID"));
  await user.click(await screen.findByRole("button", { name: "编辑规则" }));
  await user.click(await screen.findByRole("button", { name: "取消" }));
  await waitFor(() => expect(document.activeElement).toBe(button("编辑规则")));
  expect(write).not.toHaveBeenCalled();
});
