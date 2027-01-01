import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { expect, vi } from "vitest";
import { apiJson, apiResponse } from "../../src/api";
import { i18n } from "../../src/i18n";
import type {
  GroupRules, Item, MemberRules, Rule, RuleDetails, RuleIndex, RuleOptions,
} from "../../src/routes/IdentityGroupRules";
import WorkspaceGroupsRoute from "../../src/routes/WorkspaceGroupsRoute";

import {
  endpoint, revision, next, ruleId, otherId, member, rule, item, group, index, details, options,
  groupRules, memberRules, preview, observation, testPreview, memberResult, activationPreview, receipt, example,
} from "./identity-group.samples";

const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });
const combo = (name: string) => screen.getByRole<HTMLSelectElement>("combobox", { name });
const input = (name: string) => screen.getByRole<HTMLInputElement>("textbox", { name });
const dialogButton = (name: string) => within(screen.getByRole("dialog")).getByRole<HTMLButtonElement>("button", { name });
const ready = (name: string) => waitFor(() => expect(button(name).disabled).toBe(false), { timeout: 2400 });
const edit = "?tab=rules&action=edit&ruleId=" + ruleId;
const view = "?tab=rules&ruleId=" + ruleId;

type Scenario = {
  rules?: Item[]; candidate?: Rule; groupRules?: GroupRules; memberRules?: MemberRules; options?: RuleOptions;
  detail?: RuleDetails; index?: RuleIndex; groupMembers?: (typeof member & { sourceCount?: number })[];
};

async function setup(query = "?tab=rules", data: Scenario = {}, role = "admin", language = "zh-CN", roster = [member]) {
  await i18n.changeLanguage(language);
  const rules = data.rules ?? index.rules;
  const read = vi.fn().mockResolvedValue(data.index ?? { ...index, rules });
  const detail = vi.fn().mockImplementation(async (id: string) => {
    const summary = rules.find(r => r.ruleId === id) ?? item;
    return data.detail ?? { ...details, summary, candidate: data.candidate ?? rule,
      published: summary.version ? rule : null, canChangeProvider: !summary.version };
  });
  const choices = vi.fn().mockResolvedValue(data.options ?? options);
  const source = vi.fn().mockResolvedValue(data.memberRules ?? memberRules);
  const search = vi.fn().mockResolvedValue({ revision, ruleIds: [] });
  const write = vi.fn().mockImplementation(async (path: string, _method: string, body) => {
    if (path.endsWith("/rules") || path.endsWith(ruleId)) return { ...receipt, requestId: body.requestId };
    const intent = path.endsWith("/exclusive-set") ? "changeExclusiveSet" : path.split("/").at(-1)!;
    const subject = intent === "changeExclusiveSet" ? { kind: "group", groupId: group.id }
      : { kind: "rule", ruleId: path.includes(otherId) ? otherId : ruleId };
    return { kind: "applied", intent, subject, revision: next, requestId: body.requestId, impact: example(intent) };
  });
  const check = vi.fn().mockImplementation(async body => {
    const { intent, revision } = body;
    if (intent === "save") return { ...preview, revision,
      affectedGroupIds: body.rule.targets.map((target: Rule["targets"][number]) => target.groupId) };
    if (intent === "test") return { ...testPreview, revision, result: body.observation.kind === "member" ? memberResult : observation };
    return { ...activationPreview, intent, revision, confirmation: "confirm-" + intent, impact: example(intent),
      retention: intent === "deactivate" || (intent === "delete" && !body.removeAssignments) ? item.retained : null,
      subject: body.groupId ? { kind: "group", groupId: body.groupId } : { kind: "rule", ruleId: body.ruleId } };
  });
  const changed = vi.fn();
  const workspace = { id: "ws", name: "Workspace", role };
  const respond = async (path: string, init: RequestInit) => {
    const body = init.body && JSON.parse(String(init.body));
    if (path === endpoint + "/preview" && init.method === "POST") return check(body, init.signal);
    if (path === endpoint + "/rules/search" && init.method === "POST") return search(body, init.signal);
    if (init.method) return write(path, init.method, body);
    if (path === endpoint) return read();
    if (path === endpoint + "/options") return choices();
    if (path.startsWith(endpoint + "/rules/")) return detail(path.slice(path.lastIndexOf("/") + 1));
    if (path === endpoint + "/groups/g1/members/m1/rules") return source();
    if (path === endpoint + "/groups/g1/rules") return data.groupRules ?? groupRules;
    throw new Error(path);
  };
  vi.mocked(apiResponse).mockImplementation(async (path, init = {}) => {
    const result = await respond(path, init);
    return Response.json(result, { status: path === endpoint + "/rules" && init.method === "POST" ? 201 : 200 });
  });
  vi.mocked(apiJson).mockImplementation(async path => {
    if (path.endsWith("/groups")) return { groups: (data.options ?? options).targets.map(g =>
      ({ id: g.id, name: g.name, kind: "custom", identityManaged: g.managed })) };
    if (path.endsWith("/groups/g1/members")) return { members: data.groupMembers ?? roster };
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
  return { user, read, check, write, changed, router, detail, choices, source, search };
}

export * from "./identity-group.samples";
export { button, combo, input, dialogButton, ready, edit, view, setup };
