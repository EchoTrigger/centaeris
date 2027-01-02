// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiError, apiJson, apiResponse } from "../../src/api";
import { i18n } from "../../src/i18n";
import WorkspaceGroupsRoute from "../../src/routes/WorkspaceGroupsRoute";

vi.mock("../../src/api", async original => ({
  ...await original<typeof import("../../src/api")>(), apiJson: vi.fn(), apiResponse: vi.fn(),
}));
vi.mock("../../src/shell/ShellPage", () => ({ ShellPage: ({ children }: { children: React.ReactNode }) => children }));

const endpoint = "/api/workspaces/ws/identity-groups";
const revision = "1".repeat(64);
const campus = { id: "main", displayName: "Campus", attributes: ["user", "type"], directoryGroups: [] };
const config = {
  revision, providers: [campus],
  groups: [{ id: "g1", name: "Staff", manualCount: 0 }, { id: "g2", name: "Students", manualCount: 1 },
    { id: "g3", name: "Teaching", manualCount: 0 }], rules: [],
};
const basic = { kind: "basic", match: "all", conditions: [{ attribute: "type", operator: "equals", values: [4] }] };
const rule = {
  id: "r1", name: "Faculty", providerId: "main", condition: basic, excludedUserIds: [],
  targets: [{ groupId: "g1", exclusiveSet: "category" }], status: "inactive", actions: ["edit", "activate", "delete"],
};
const active = { ...rule, status: "active", actions: ["view", "deactivate"] };
const requests = vi.mocked(apiResponse);
const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });
const select = (name: string) => screen.getByRole("combobox", { name });
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const noContent = () => new Response(null, { status: 204 });
const writes = () => requests.mock.calls.filter(([, options]) => options?.method);

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN");
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.mocked(apiJson).mockImplementation(async path => {
    if (path.endsWith("/groups")) return { groups: config.groups.map(g => ({ ...g, kind: "custom", identityManaged: g.id === "g1" })) };
    if (path.endsWith("/members")) return { members: [{ membershipId: "a", userId: "1", role: "member", displayName: "Lee", email: "" }] };
    throw new Error(path);
  });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); vi.resetAllMocks(); });

async function open(catalog: unknown = config, groups = false) {
  requests.mockImplementation(async path => {
    if (path === endpoint) return response(catalog);
    throw new Error(path);
  });
  const workspace = { id: "ws", name: "Workspace", role: "admin" };
  const url = "/w/ws/settings/groups";
  const router = createMemoryRouter([
    { path: url, id: "workspace", loader: () => ({ workspace }), element: <WorkspaceGroupsRoute embedded /> },
  ], { initialEntries: [groups ? url : url + "?tab=rules"], hydrationData: { loaderData: { workspace: { workspace } } } });
  render(<RouterProvider router={router} />);
  if (groups) await screen.findByText("Lee");
  else await waitFor(() => expect(screen.queryByText("正在加载…")).toBeNull());
  return userEvent.setup();
}

test("a managed group has a read-only roster and no delete action, manual groups keep both controls", async () => {
  const user = await open(config, true);
  expect((screen.getByRole("checkbox") as HTMLInputElement).disabled).toBe(true);
  expect(screen.queryByRole("button", { name: /删除.*Staff/ })).toBeNull();
  await user.click(screen.getByText("Students"));
  expect((await screen.findByRole("checkbox") as HTMLInputElement).disabled).toBe(false);
  expect(button("删除 Students")).toBeTruthy();
  await user.click(screen.getByRole("link", { name: "规则" }));
  await screen.findByText("暂无规则");
});

test("saves one typed rule with several targets and explicit exceptions, without a preview prerequisite", async () => {
  const user = await open();
  await user.click(button("添加规则"));
  await user.type(screen.getByLabelText("名称"), "Faculty");
  await user.selectOptions(select("字段"), "type");
  await user.selectOptions(select("值类型"), "integer");
  await user.type(screen.getByLabelText("值"), "4");
  await user.click(button("则分配到"));
  expect((await screen.findByRole<HTMLInputElement>("checkbox", { name: "Students" })).disabled).toBe(true);
  await user.click(screen.getByRole("checkbox", { name: "Staff" }));
  await user.click(screen.getByRole("checkbox", { name: "Teaching" }));
  await user.keyboard("{Escape}");
  await user.type(screen.getByLabelText("Staff 的互斥集合"), "category");
  await user.click(button("排除"));
  await user.click(await screen.findByRole("checkbox", { name: "Lee" }));
  await user.keyboard("{Escape}");
  requests.mockResolvedValueOnce(response({ id: "r1" }, 201))
    .mockResolvedValueOnce(response({ ...config, rules: [rule] }));
  await user.click(button("保存"));
  await screen.findByRole("button", { name: "Faculty" });
  expect(writes()).toHaveLength(1);
  const [path, options] = writes()[0];
  expect([path, options?.method]).toEqual([endpoint + "/rules", "POST"]);
  expect(JSON.parse(String(options?.body))).toEqual({
    revision, name: "Faculty", providerId: "main", condition: basic, excludedUserIds: ["1"],
    targets: [...rule.targets, { groupId: "g3", exclusiveSet: "" }],
  });
});

test("previews a JSON object without a name or target and ignores late responses", async () => {
  const user = await open();
  await user.click(button("添加规则"));
  await user.selectOptions(select("字段"), "user");
  await user.type(screen.getByLabelText("值"), "00123456");
  await user.click(screen.getByText("试算", { selector: "summary" }));
  const sample = screen.getByRole("textbox", { name: "样例 JSON" });
  const edit = (value: string) => fireEvent.change(sample, { target: { value } });
  edit("[]");
  await user.click(button("试算"));
  await screen.findByText("请检查 JSON 对象及字段类型。");
  expect(writes()).toHaveLength(0);
  edit('{"user":"00123456"}');
  let resolve!: (response: Response) => void;
  requests.mockReturnValueOnce(new Promise(done => { resolve = done; }));
  await user.click(button("试算"));
  const [path, options] = writes()[0];
  expect(path).toBe(endpoint + "/preview");
  expect(JSON.parse(String(options?.body))).toEqual({
    providerId: "main", condition: { kind: "basic", match: "all", conditions: [
      { attribute: "user", operator: "equals", values: ["00123456"] },
    ] }, attributes: { user: "00123456" },
  });
  edit('{"user":"001234567"}');
  expect(options?.signal?.aborted).toBe(true);
  requests.mockResolvedValueOnce(response({ result: "notMatched" }));
  await user.click(button("试算"));
  await screen.findByText("条件未命中");
  await act(async () => { resolve(response({ result: "matched" })); });
  expect(screen.queryByText("条件命中")).toBeNull();
  await user.clear(screen.getByLabelText("值"));
  expect(screen.queryByText("条件未命中")).toBeNull();
});

test("a rejected expression returns focus to the editable CEL field", async () => {
  const expression = 'size(attributes["user"])';
  const user = await open({ ...config, rules: [{ ...rule, condition: { kind: "cel", expression } }] });
  await user.click(button("Faculty"));
  await screen.findByLabelText("CEL");
  let reject!: (error: ApiError) => void;
  requests.mockReturnValueOnce(new Promise((_, fail) => { reject = fail; }));
  await user.click(button("保存"));
  await waitFor(() => expect(button("保存").disabled).toBe(true));
  await act(async () => { reject(new ApiError("identity_group_expression_invalid", 400)); });
  await screen.findByRole("alert");
  const editor = screen.getByLabelText("CEL");
  expect(editor.textContent).toBe(expression);
  await waitFor(() => expect(document.activeElement).toBe(editor));
});

test("saving a CEL rule keeps the original expression and leaves a stale edit intact", async () => {
  const expression = 'size(attributes["user"]) <= 8';
  const user = await open({ ...config, rules: [{ ...rule, condition: { kind: "cel", expression } }] });
  await user.type(screen.getByRole("searchbox"), "size");
  await user.click(button("Faculty"));
  await screen.findByLabelText("CEL");
  await user.type(screen.getByLabelText("名称"), " 2");
  requests.mockRejectedValueOnce(new ApiError("identity_groups_changed", 409));
  await user.click(button("保存"));
  expect((await screen.findByRole("alert")).textContent).toContain("已更改");
  expect(button("保存").disabled).toBe(true);
  expect(screen.getByDisplayValue("Faculty 2")).toBeTruthy();
  expect(writes()[0][0]).toBe(endpoint + "/rules/r1");
  expect(JSON.parse(String(writes()[0][1]?.body)).condition).toEqual({ kind: "cel", expression });
  await user.click(button("重新加载"));
  const reload = await screen.findByRole("dialog");
  await user.click(within(reload).getByRole("button", { name: "取消" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(screen.getByDisplayValue("Faculty 2")).toBeTruthy();
  await user.click(button("取消"));
  const dialog = await screen.findByRole("dialog");
  await user.click(within(dialog).getByRole("button", { name: "确认" }));
  await screen.findByRole("button", { name: "Faculty" });
});

test("a mouse press with no pointer type toggles the row menu only once", async () => {
  const user = await open({ ...config, rules: [active] });
  const trigger = button("Faculty 的操作");
  fireEvent.pointerDown(trigger, { pointerType: "", button: 0 });
  fireEvent.mouseDown(trigger, { button: 0, detail: 1 });
  await screen.findByRole("menuitem", { name: "停用" });
  fireEvent.pointerUp(trigger, { pointerType: "", button: 0 });
  fireEvent.mouseUp(trigger, { button: 0, detail: 1 });
  fireEvent(trigger, new PointerEvent("click", { bubbles: true, detail: 1, pointerType: "" }));
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  await user.keyboard("{Escape}");
  await waitFor(() => expect(trigger.getAttribute("aria-expanded")).toBe("false"));
});

test("respects the returned actions and uses one confirmation only for deletion", async () => {
  const user = await open({ ...config, rules: [active] });
  await user.click(button("Faculty"));
  expect(screen.queryByRole("button", { name: "保存" })).toBeNull();
  await user.click(button("返回"));
  await user.click(button("Faculty 的操作"));
  expect(screen.queryByRole("menuitem", { name: "删除" })).toBeNull();
  requests.mockResolvedValueOnce(noContent()).mockResolvedValueOnce(response({ ...config, rules: [rule] }));
  await user.click(await screen.findByRole("menuitem", { name: "停用" }));
  await screen.findByText("已停用");
  await user.click(button("Faculty 的操作"));
  await user.click(await screen.findByRole("menuitem", { name: "删除" }));
  const dialog = await screen.findByRole("dialog");
  await waitFor(() => expect(document.activeElement).toBe(within(dialog).getByRole("button", { name: "取消" })));
  expect(writes()).toHaveLength(1);
  requests.mockResolvedValueOnce(noContent()).mockResolvedValueOnce(response(config));
  await user.click(within(dialog).getByRole("button", { name: "确认" }));
  await screen.findByText("暂无规则");
  await waitFor(() => expect(document.activeElement).toBe(button("添加规则")));
  expect(writes().map(([path, options]) => [path, options?.method])).toEqual([
    [endpoint + "/rules/r1/deactivate", "POST"], [endpoint + "/rules/r1?revision=" + revision, "DELETE"],
  ]);
});

test("an unavailable directory group does not bind by name, and switching sources clears the selection", async () => {
  const group = { id: "00000000-0000-4000-9000-000000000001", name: "Faculty" };
  const directory = { ...campus, attributes: [], directoryGroups: [group] };
  const other = { ...directory, id: "other", displayName: "Other" };
  const user = await open({ ...config, providers: [directory, other], rules: [
    { ...rule, condition: { kind: "directory", directoryGroupId: "00000000-0000-4000-9000-000000000002" } },
  ] });
  await user.click(button("Faculty"));
  expect(button("保存").disabled).toBe(true);
  await user.selectOptions(select("目录组"), group.id);
  expect(button("保存").disabled).toBe(false);
  await user.selectOptions(select("身份源"), "other");
  expect(button("保存").disabled).toBe(true);
  expect((select("目录组") as HTMLSelectElement).value).toBe("");
  await user.selectOptions(select("目录组"), group.id);
  await user.click(screen.getByText("试算", { selector: "summary" }));
  await user.selectOptions(select("选择测试成员"), "1");
  requests.mockResolvedValueOnce(response({ result: "unknown" }));
  await user.click(button("试算"));
  await screen.findByText(/缺少有效的目录绑定/);
  expect(JSON.parse(String(writes()[0][1]?.body))).toEqual({
    providerId: "other", condition: { kind: "directory", directoryGroupId: group.id }, userId: "1",
  });
});

test.each([
  { ...config, version: 3 },
  { ...config, rules: [{ ...rule, condition: { ...basic, directoryGroupId: "unexpected" } }] },
])("malformed catalogs cannot be edited", async data => {
  await open(data);
  expect((await screen.findByRole("alert")).textContent).toContain("无法加载");
  expect(button("添加规则").disabled).toBe(true);
});
