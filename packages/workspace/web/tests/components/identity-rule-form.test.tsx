// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, expect, test, vi } from "vitest";
import { apiResponse } from "../../src/api";
import { i18n } from "../../src/i18n";
import { RuleEditor } from "../../src/routes/IdentityGroupEditor";
import { button, combo, edit, group, input, options, preview, ready, setup } from "./identity-group.fixture";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn(), apiResponse: vi.fn() }));
afterEach(() => { cleanup(); vi.resetAllMocks(); vi.restoreAllMocks(); });

async function fromGroup(initialTarget: string) {
  await i18n.changeLanguage("zh-CN");
  const router = createMemoryRouter([
    { path: "/", element: <RuleEditor context={{ workspaceId: "ws", onLostAccess: vi.fn() }} initial={options}
      initialTarget={initialTarget} cancel={() => { void router.navigate("/groups"); }} saved={vi.fn()} /> },
    { path: "/groups", element: <div>Groups</div> },
  ]);
  render(<RouterProvider router={router} />);
  return userEvent.setup();
}

test("a group selection does not make a draft dirty or allow editing a managed exclusive set", async () => {
  const user = await fromGroup(group.id);
  expect(button("移除 Target")).toBeTruthy();
  expect(screen.getByText(/互斥集.*category/)).toBeTruthy();
  expect(screen.queryByRole("textbox", { name: "初始互斥集" })).toBeNull();
  await user.click(button("取消"));
  await screen.findByText("Groups");
  expect(apiResponse).not.toHaveBeenCalled();
});

test("a manual group with members cannot be preselected from a stale link", async () => {
  await fromGroup("g2");
  expect(screen.queryByRole("button", { name: "移除 Manual" })).toBeNull();
  expect(screen.getByRole("alert").textContent).toContain("组内已有手动添加的成员");
  expect(button("保存").disabled).toBe(true);
  expect(apiResponse).not.toHaveBeenCalled();
});

test("a first activation's optional exclusive set travels on the target assignment", async () => {
  const user = await fromGroup("g3");
  const request = vi.mocked(apiResponse);
  request.mockImplementation(async () => Response.json({ ...preview, affectedGroupIds: ["g3"] }));
  expect(button("移除 Another")).toBeTruthy();
  await user.click(screen.getByText("初始互斥集"));
  await user.type(input("初始互斥集"), "materials");
  await user.type(input("名称"), "Access");
  await user.selectOptions(combo("身份源"), "main");
  await user.selectOptions(combo("字段"), "user");
  await user.selectOptions(combo("条件"), "exists");
  await ready("保存");
  const payload = JSON.parse(String(request.mock.lastCall?.[1]?.body));
  expect(payload.intent).toBe("save");
  expect(payload.rule.targets).toEqual([{ groupId: "g3", exclusiveSet: "materials" }]);
});

test("a different condition mode keeps the sample value but invalidates the previous result", async () => {
  const { user, check } = await setup(edit);
  await ready("试算");
  await user.type(input("user"), "00000001");
  await user.click(button("试算"));
  await screen.findByText("模拟 · 条件命中");
  await user.click(screen.getByLabelText("高级表达式"));
  expect(screen.queryByText("模拟 · 条件命中")).toBeNull();
  await user.click(screen.getByLabelText("基础条件"));
  expect(input("user").value).toBe("00000001");
  expect(screen.queryByText("模拟 · 条件命中")).toBeNull();
  expect(check.mock.calls.filter(([body]) => body.intent === "test")).toHaveLength(1);
});
