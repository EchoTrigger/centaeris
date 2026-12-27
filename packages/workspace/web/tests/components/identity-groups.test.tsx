// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiError } from "../../src/api";
import { i18n } from "../../src/i18n";
import WorkspaceGroupsRoute from "../../src/routes/WorkspaceGroupsRoute";

const fixture = vi.hoisted(() => ({
  request: vi.fn(), navigate: vi.fn(), workspace: { id: "ws", name: "Workspace", role: "admin" },
}));
vi.mock("../../src/api", async original => ({ ...await original<object>(), apiJson: fixture.request }));
vi.mock("react-router", async original => ({
  ...await original<object>(), useNavigate: () => fixture.navigate, useRouteLoaderData: () => ({ workspace: fixture.workspace }),
}));
vi.mock("../../src/shell/ShellPage", () => ({ ShellPage: ({ children }: { children: React.ReactNode }) => children }));

const endpoint = "/api/workspaces/ws/identity-groups";
const config = {
  revision: "1".repeat(64), providers: [{ id: "main", displayName: "Campus", attributes: ["type"] }],
  groups: [{ id: "g1", name: "Staff", manualCount: 0 }, { id: "g2", name: "Students", manualCount: 1 }], rules: [],
};
const rule = { groupId: "g1", providerId: "main", match: "all", exclusiveSet: "category",
  conditions: [{ attribute: "type", operator: "equals", values: [4] }] };
const preview = { affectedGroupIds: ["g1"], conflicts: [] };

beforeEach(async () => {
  await i18n.changeLanguage("zh-CN");
  fixture.request.mockReset().mockImplementation(async (path: string, options?: RequestInit) => {
    if (path.endsWith("/groups")) return { groups: config.groups.map(g => ({ ...g, kind: "custom", identityManaged: g.id === "g1" })) };
    if (path.endsWith("/members")) return { members: [{ membershipId: "a", role: "member", displayName: "Lee", email: "" }] };
    if (path === endpoint && options?.method === "PUT") return { ...config, rules: [rule] };
    if (path === endpoint) return config;
    if (path === endpoint + "/preview") return preview;
    throw new Error(path);
  });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

const button = (name: string) => screen.getByRole("button", { name }) as HTMLButtonElement;
const select = (name: string) => screen.getByRole("combobox", { name });

async function open() {
  const user = userEvent.setup();
  render(<MemoryRouter><WorkspaceGroupsRoute embedded /></MemoryRouter>);
  await screen.findByText("Lee");
  return user;
}

test("a managed group has a read-only roster and no delete action, manual groups keep both controls", async () => {
  const user = await open();
  expect((screen.getByRole("checkbox") as HTMLInputElement).disabled).toBe(true);
  expect(screen.queryByRole("button", { name: /删除.*Staff/ })).toBeNull();
  await user.click(screen.getByText("Students"));
  expect((await screen.findByRole("checkbox") as HTMLInputElement).disabled).toBe(false);
  expect(button("删除 Students")).toBeTruthy();
});

test("previews typed rules, blocks conflicting edits and saves the latest preview once", async () => {
  const user = await open();
  await user.click(button("自动分组"));
  await user.click(await screen.findByRole("button", { name: "添加规则" }));
  await user.selectOptions(select("用户组"), "g1");
  await user.selectOptions(select("登录方式"), "main");
  await user.selectOptions(select("字段"), "type");
  await user.selectOptions(select("值类型"), "integer");
  await user.type(screen.getByLabelText("互斥集合"), "category");
  fixture.request.mockResolvedValueOnce({ affectedGroupIds: ["g1"], conflicts: [{ groupId: "g1", reason: "manual_members" }] });
  await user.type(screen.getByLabelText("值"), "3");
  expect((await screen.findByRole("alert")).textContent).toContain("已有手动添加");
  expect(button("保存").disabled).toBe(true);
  await user.clear(screen.getByLabelText("值"));
  await user.type(screen.getByLabelText("值"), "4");
  expect(button("保存").disabled).toBe(true);
  await waitFor(() => expect(button("保存").disabled).toBe(false));
  await user.click(button("保存"));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  const writes = fixture.request.mock.calls.filter(([, options]) => options?.method === "PUT");
  expect(writes).toHaveLength(1);
  expect(writes[0][0]).toBe(endpoint);
  expect(JSON.parse(writes[0][1].body)).toEqual({ revision: config.revision, rules: [rule] });
});

test("removing an orphaned rule still requires a preview and a rejected write retains the draft", async () => {
  const user = await open();
  fixture.request.mockResolvedValueOnce({ ...config, providers: [], rules: [rule] });
  await user.click(button("自动分组"));
  await user.click(await screen.findByRole("button", { name: "移除规则" }));
  await screen.findByText(/受影响的组.*Staff/);
  fixture.request.mockRejectedValueOnce(new ApiError("identity_groups_changed", 409));
  await user.click(button("保存"));
  expect((await screen.findByRole("alert")).textContent).toContain("已更改");
  expect(button("保存").disabled).toBe(true);
  expect(screen.queryByRole("button", { name: "移除规则" })).toBeNull();
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("an unsupported server response cannot be edited", async () => {
  const user = await open();
  fixture.request.mockResolvedValueOnce({ ...config, version: 3 });
  await user.click(button("自动分组"));
  expect((await screen.findByRole("alert")).textContent).toContain("无法加载");
  expect(screen.queryByRole("button", { name: "保存" })).toBeNull();
});
