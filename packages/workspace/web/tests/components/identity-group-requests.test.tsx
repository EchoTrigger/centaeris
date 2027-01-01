// @vitest-environment jsdom
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { ApiError, apiJson, apiResponse } from "../../src/api";
import {
  activationPreview, active, button, details, dialogButton, distribution, edit, effective, endpoint, impact,
  index, input, item, member, memberResult, memberRules, next, options, otherId, preview, ready, revision, row, ruleId,
  setup, testPreview, view,
} from "./identity-group.fixture";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn(), apiResponse: vi.fn() }));
afterEach(() => { cleanup(); vi.resetAllMocks(); vi.restoreAllMocks(); });

test.each([1, 50])("the list uses one index request for %i summaries and honors the reported actions", async count => {
  const rules = Array.from({ length: count }, (_, i) => ({
    ...item, name: "Rule " + i, ruleId: ruleId.slice(0, -3) + String(i).padStart(3, "0"), availableActions: [],
  }));
  const { user, read } = await setup("?tab=rules", { index: {
    ...index, rules, availableActions: [], blockedActions: [{ action: "create", reason: "providerUnavailable" }],
  } });
  await user.click(await screen.findByRole("button", { name: "操作 · Rule 0" }));
  await screen.findByRole("menu");
  expect(screen.getAllByRole("menuitem")).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "添加规则" })).toBeNull();
  expect(screen.getByText("身份源不可用。")).toBeTruthy();
  expect(read).toHaveBeenCalledTimes(1);
  expect(vi.mocked(apiResponse).mock.calls.map(([path]) => path)).toEqual([endpoint]);
  expect(apiJson).not.toHaveBeenCalled();
});

test("the latest detail owns its actions, with no option or member read for view and deactivation", async () => {
  const { user, detail, check } = await setup();
  await screen.findByText(item.name);
  detail.mockResolvedValue({ ...details, summary: active, canChangeProvider: false, published: details.candidate, revision: next });
  await user.click(button(item.name));
  await screen.findByRole("button", { name: "停用" });
  expect(screen.queryByRole("button", { name: "编辑规则" })).toBeNull();
  const retained = { ...distribution, retained: 1 };
  const deadline = "2030-03-09T18:06:13Z";
  check.mockResolvedValueOnce({ ...activationPreview, revision: next, intent: "deactivate",
    retention: { count: 1, earliest: deadline, latest: "2030-03-09T18:06:13.000Z" },
    impact: { ...impact, members: 1, assignments: 1, distribution: retained,
      groups: [{ ...row, distribution: retained, effective: { ...effective, unchanged: 1 } }] } });
  await user.click(button("停用"));
  const modal = await screen.findByRole("dialog");
  await user.click(await within(modal).findByText("查看影响详情"));
  expect(within(modal).getByText("保留至 " + new Date(deadline).toLocaleString())).toBeTruthy();
  expect(dialogButton("确认").disabled).toBe(false);
  expect(vi.mocked(apiResponse).mock.calls.map(([path]) => path)).toEqual([
    endpoint, endpoint + "/rules/" + ruleId, endpoint + "/preview",
  ]);
  expect(apiJson).not.toHaveBeenCalled();
});

test("mismatched revisions re-read one pair, with no editing or automatic retries on continued churn", async () => {
  const { user, choices, check, detail } = await setup(edit, { options: { ...options, revision: next } });
  await screen.findByText(/配置或影响范围已变化/);
  expect(detail).toHaveBeenCalledTimes(2);
  expect(choices).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole("textbox", { name: "名称" })).toBeNull();
  expect(check).not.toHaveBeenCalled();
  detail.mockResolvedValue({ ...details, revision: next });
  await user.click(button("重新加载"));
  await ready("保存");
  expect(check.mock.lastCall?.[0].revision).toBe(next);
  await user.click(button("取消"));
  await user.click(await screen.findByRole("button", { name: item.name }));
  await user.click(await screen.findByRole("button", { name: "编辑规则" }));
  await screen.findByDisplayValue("8");
  expect(choices).toHaveBeenCalledTimes(3);
  expect(detail).toHaveBeenCalledTimes(5);
});

test("focus refreshes retained counts without a revision change, never replacing a draft", async () => {
  const { user, detail } = await setup(view);
  await screen.findByRole("button", { name: "编辑规则" });
  detail.mockResolvedValue({ ...details, summary: { ...item, retained: {
    count: 1, earliest: member.createdAt, latest: member.createdAt,
  } } });
  fireEvent.focus(window);
  await screen.findByText("保留 1 人");
  await user.click(button("编辑规则"));
  await user.type(await screen.findByRole("textbox", { name: "名称" }), " draft");
  fireEvent.focus(window);
  await ready("保存");
  expect(input("名称").value).toBe(item.name + " draft");
  expect(detail).toHaveBeenCalledTimes(3);
});

test("stale expression search results cannot restore a filtered row after changing the query", async () => {
  const { search } = await setup();
  await screen.findByText(item.name);
  const late = Promise.withResolvers<unknown>();
  search.mockReturnValueOnce(late.promise);
  const filter = screen.getByRole("searchbox");
  fireEvent.change(filter, { target: { value: "size(" } });
  await waitFor(() => expect(search).toHaveBeenCalledTimes(1));
  fireEvent.change(filter, { target: { value: "role ==" } });
  await waitFor(() => expect(search).toHaveBeenCalledTimes(2));
  expect(search.mock.calls[0][1].aborted).toBe(true);
  await act(async () => late.resolve({ revision, ruleIds: [ruleId] }));
  expect(screen.queryByText(item.name)).toBeNull();
  expect(vi.mocked(apiResponse).mock.calls.map(([path]) => path)).toEqual([
    endpoint, endpoint + "/rules/search", endpoint + "/rules/search",
  ]);
});

test("field and workspace issues do not blame a group, and unrelated validation never opens save", async () => {
  const { user, check, write } = await setup(edit);
  const conflict = { kind: "conflict", intent: "save", revision };
  check.mockResolvedValueOnce({ ...conflict, issues: [{ scope: "field", field: "rule.name", reason: "duplicate_name" }] })
    .mockResolvedValueOnce({ ...conflict, issues: [{ scope: "workspace", reason: "target_limit", limit: 512, current: 511, requested: 2 }] })
    .mockResolvedValueOnce({ ...preview, affectedGroupIds: ["g2"] });
  await screen.findByText("已存在同名规则。");
  await waitFor(() => expect(input("名称").getAttribute("aria-invalid")).toBe("true"));
  await user.type(input("名称"), "a");
  await screen.findByText(/目标组上限为 512/);
  expect(screen.getByRole("alert").textContent).not.toContain("Target");
  expect(input("名称").getAttribute("aria-invalid")).toBeNull();
  await user.type(input("名称"), "b");
  await screen.findByText("无法检查分组规则。");
  expect(button("保存").disabled).toBe(true);
  expect(write).not.toHaveBeenCalled();
});

test("an unrelated member result may never be shown as a sample", async () => {
  const { user, check } = await setup(view);
  await screen.findByRole("button", { name: "试算" });
  check.mockResolvedValueOnce({ ...testPreview, result: memberResult });
  await user.click(button("试算"));
  await screen.findByText("无法检查分组规则。");
  expect(screen.queryByText("需下次验证")).toBeNull();
});

test("a mismatched member source cannot authorize an exclusion", async () => {
  const { user, write } = await setup("", { memberRules: { ...memberRules, userId: "1234" } });
  await user.click(await screen.findByRole("button", { name: /Lee.*查看来源/ }));
  await screen.findByText(/配置或影响范围已变化/);
  expect(screen.queryByRole("button", { name: /Short ID.*Campus/ })).toBeNull();
  expect(write).not.toHaveBeenCalled();
});

test.each([
  { revision: next }, { subject: { kind: "rule", ruleId: otherId } },
  { impact: { ...impact, groups: [{ ...row, groupId: "g2" }] } }, { retention: item.retained },
])("confirmation rejects previews for a different revision, subject, target or retention policy %#", async patch => {
  const { user, check, write } = await setup(view);
  check.mockResolvedValueOnce({ ...activationPreview, ...patch });
  await user.click(await screen.findByRole("button", { name: "启用" }));
  await screen.findByText("无法检查分组规则。");
  expect(dialogButton("确认").disabled).toBe(true);
  expect(write).not.toHaveBeenCalled();
});

test("lost responses reuse the full command, expired confirmations demand a new preview", async () => {
  const { user, write, check } = await setup(view);
  await user.click(await screen.findByRole("button", { name: "启用" }));
  await screen.findByText("当前成员资格不变");
  write.mockRejectedValueOnce(new Error("unknown"))
    .mockRejectedValueOnce(new ApiError("identity_groups_changed", 409, { error: "identity_groups_changed", reason: "confirmationExpired" }));
  await user.click(dialogButton("确认"));
  await screen.findByText(/未能确认更改/);
  await user.click(dialogButton("确认"));
  await screen.findByText(/配置或影响范围已变化/);
  expect(write.mock.calls[0]).toEqual(write.mock.calls[1]);
  expect(dialogButton("确认").disabled).toBe(true);
  await user.click(button("重新加载"));
  await user.click(await screen.findByRole("button", { name: "启用" }));
  await screen.findByText("当前成员资格不变");
  expect(check).toHaveBeenCalledTimes(2);
  expect(write).toHaveBeenCalledTimes(2);
});
