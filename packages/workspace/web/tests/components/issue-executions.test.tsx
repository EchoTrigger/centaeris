// @vitest-environment jsdom
import { webcrypto } from "node:crypto";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, MemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiError, apiJson } from "../../src/api";
import { IssueExecutions } from "../../src/work/IssueExecutions";
import { IssueConversationLink } from "../../src/work/IssueConversationLink";
import { i18n } from "../../src/i18n";
import { writePreferredModelIdentity } from "../../src/preferences";
import { ConversationDockContext } from "../../src/shell/ConversationDock";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
beforeEach(async () => { await i18n.changeLanguage("en"); sessionStorage.clear(); localStorage.clear(); vi.stubGlobal("crypto", webcrypto); });
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.unstubAllGlobals(); });
const issue = { id: "issue", version: 3, archivedAt: null };
function mount(path = "/issue", openSession = vi.fn()) {
  const router = createMemoryRouter([{ path: "/issue", element: <ConversationDockContext.Provider value={{ openSession }}><IssueExecutions workspaceId="one" userId="user" issue={issue} /></ConversationDockContext.Provider> }, { path: "/w/one/sessions/:id", element: <p>Conversation opened</p> }], { initialEntries: [path] });
  render(<RouterProvider router={router} />); return router;
}
test("Issue starts a real operation and opens its accepted conversation in the existing floating window", async () => {
  let submitted: Record<string, unknown> | undefined;
  const session = { id: "session", workspaceId: "one", title: "Research notes" };
  const openSession = vi.fn();
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (path.includes("/executions?")) return submitted ? { executions: [{ id: "execution", sessionId: "session", title: session.title, status: "running" }], total: 1 } : { executions: [], total: 0 };
    if (path === "/api/models?workspaceId=one") return { models: [{ id: "model", modelName: "Fast", providerId: "provider", thinkingMode: "low", thinkingModes: ["low", "high"] }] };
    if (options.method === "POST") { submitted = JSON.parse(String(options.body)); return { operationId: submitted!.operationId, command: "submitMessage", status: "accepted", sessionId: "session", agentRunId: "run", turnId: "turn" }; }
    if (path === "/api/sessions/session") return { session };
    throw new Error(path);
  });
  const router = mount("/issue", openSession); const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Delegate to Agent" }));
  await user.type(screen.getByRole("textbox", { name: "Instructions (optional)" }), "Inspect the public API");
  const select = await screen.findByRole("combobox", { name: "Model" });
  await waitFor(() => expect((select as HTMLSelectElement).disabled).toBe(false));
  await user.click(screen.getByText("Model"));
  expect(document.activeElement).not.toBe(select);
  await user.click(screen.getByRole("textbox", { name: "Instructions (optional)" }));
  await user.tab();
  expect(document.activeElement).toBe(select);
  await user.selectOptions(select, "model");
  const effort = screen.getByRole("combobox", { name: "Reasoning" }) as HTMLSelectElement;
  expect(effort.value).toBe("high");
  await user.click(screen.getByText("Reasoning"));
  expect(document.activeElement).not.toBe(effort);
  await user.selectOptions(effort, "low");
  await user.click(screen.getByRole("button", { name: "Start" }));
  await waitFor(() => expect(openSession).toHaveBeenCalledExactlyOnceWith(session));
  expect(submitted).toMatchObject({ version: 3, modelConfigRef: "model", thinkingMode: "low", instructions: "Inspect the public API" });
  expect(typeof submitted?.operationId).toBe("string");
  expect(router.state.location.pathname).toBe("/issue");
  expect(await screen.findByRole("button", { name: session.title })).toBeTruthy();
  expect(screen.queryByRole("textbox", { name: "Instructions (optional)" })).toBeNull();
  expect(vi.mocked(apiJson).mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(1);
});
const memberModel = { id: "allowed", modelName: "Member model", providerId: "provider", thinkingModes: ["low", "high"] };
const progress = { executions: [{ id: "execution", sessionId: "one", title: "Current task", status: "running" }], total: 1 };

test("catalog refresh clears revoked choices, keeps valid effort and retries without submitting", async () => {
  const refresh = Promise.withResolvers<{ models: typeof memberModel[] }>();
  const directory = vi.fn().mockResolvedValueOnce({ models: [memberModel] }).mockResolvedValueOnce({ models: [memberModel] })
    .mockReturnValueOnce(refresh.promise).mockRejectedValueOnce(new Error("sensitive detail")).mockResolvedValue({ models: [memberModel] });
  vi.mocked(apiJson).mockImplementation(async path => {
    if (path.includes("/executions?")) return progress;
    if (path === "/api/models?workspaceId=one") return directory();
    throw new Error(path);
  });
  writePreferredModelIdentity("user", "one", memberModel);
  mount();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "New Agent conversation" }));
  const model = screen.getByRole<HTMLSelectElement>("combobox", { name: "Model" });
  const start = screen.getByRole<HTMLButtonElement>("button", { name: "Start" });
  const reload = screen.getByRole("button", { name: "Refresh progress" });
  await waitFor(() => expect(model.value).toBe("allowed"));
  await user.selectOptions(screen.getByRole("combobox", { name: "Reasoning" }), "low");
  await user.click(reload);
  await waitFor(() => expect(screen.getByRole<HTMLSelectElement>("combobox", { name: "Reasoning" }).value).toBe("low"));
  await user.click(reload);
  expect(model.disabled).toBe(true);
  expect(start.disabled).toBe(true);
  expect(screen.queryByRole("option", { name: "Member model" })).toBeNull();
  expect(screen.queryByRole("combobox", { name: "Reasoning" })).toBeNull();
  refresh.resolve({ models: [] });
  await waitFor(() => expect(model.disabled).toBe(false));
  expect(model.value).toBe("");
  expect(start.disabled).toBe(true);
  await user.click(reload);
  expect((await screen.findByRole("alert")).textContent).toContain("Unable to refresh models");
  expect(screen.queryByText(/sensitive detail/)).toBeNull();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await screen.findByRole("option", { name: "Member model" });
  expect(screen.queryByRole("alert")).toBeNull();
  expect(vi.mocked(apiJson).mock.calls.every(([, options]) => !options?.method)).toBe(true);
});

test("a rejected model selection refreshes the member directory without resubmitting or discarding instructions", async () => {
  const directory = vi.fn().mockResolvedValueOnce({ models: [memberModel] })
    .mockResolvedValue({ models: [{ ...memberModel, id: "second", modelName: "Another model" }] });
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (path.includes("/executions?")) return { executions: [], total: 0 };
    if (path === "/api/models?workspaceId=one") return directory();
    if (options.method === "POST") throw new ApiError("model_not_found", 400);
    throw new Error(path);
  });
  mount();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Delegate to Agent" }));
  const instructions = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Instructions (optional)" });
  await user.type(instructions, "Review the material");
  const select = screen.getByRole<HTMLSelectElement>("combobox", { name: "Model" });
  await user.selectOptions(select, "allowed");
  const start = screen.getByRole<HTMLButtonElement>("button", { name: "Start" });
  await user.click(start);
  await screen.findByRole("option", { name: "Another model" });
  expect(screen.getByRole("alert").textContent).toContain("This model is no longer available");
  expect(instructions.value).toBe("Review the material");
  expect(screen.queryByRole("option", { name: "Member model" })).toBeNull();
  expect(select.value).toBe("");
  expect(start.disabled).toBe(true);
  await user.selectOptions(select, "second");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(start.disabled).toBe(false);
  expect(vi.mocked(apiJson).mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(1);
});

test("switching workspaces discards the previous catalog, including late responses", async () => {
  const late = Promise.withResolvers<{ models: typeof memberModel[] }>();
  const signals: AbortSignal[] = [];
  const directory = vi.fn().mockResolvedValueOnce({ models: [memberModel] }).mockReturnValueOnce(late.promise);
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (path.includes("/executions?")) return progress;
    if (path === "/api/models?workspaceId=one") {
      if (options.signal) signals.push(options.signal);
      return directory();
    }
    if (path === "/api/models?workspaceId=two%2Fthree") return { models: [{ ...memberModel, id: "next", modelName: "Workspace model" }] };
    throw new Error(path);
  });
  const page = (workspaceId: string) => <MemoryRouter>
    <IssueExecutions workspaceId={workspaceId} userId="user" issue={issue} />
  </MemoryRouter>;
  const { rerender } = render(page("one"));
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "New Agent conversation" }));
  const select = screen.getByRole<HTMLSelectElement>("combobox", { name: "Model" });
  await user.selectOptions(select, "allowed");
  await user.click(screen.getByRole("button", { name: "Refresh progress" }));
  rerender(page("two/three"));
  await screen.findByRole("option", { name: "Workspace model" });
  expect(signals[1].aborted).toBe(true);
  expect(select.value).toBe("");
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Start" }).disabled).toBe(true);
  await act(async () => { late.resolve({ models: [memberModel] }); await late.promise; });
  expect(screen.queryByRole("option", { name: "Member model" })).toBeNull();
  expect(screen.getByRole("option", { name: "Workspace model" })).toBeTruthy();
});

test("existing execution links open the same persisted conversation", async () => {
  vi.mocked(apiJson).mockResolvedValue({ executions: [{ id: "execution", sessionId: "existing", agentRunId: "run", title: "审核资料", status: "completed", createdAt: "2026-11-13T01:00:00Z" }], total: 1 });
  const router = mount(); const user = userEvent.setup();
  await user.click(await screen.findByRole("link", { name: "Continue conversation" }));
  await screen.findByText("Conversation opened");
  expect(router.state.location.pathname).toBe("/w/one/sessions/existing");
});

test("a returned Issue opens the selected execution's latest results without submitting a deliverable", async () => {
  vi.mocked(apiJson).mockImplementation(async path => {
    if (path.includes("/executions?")) return { executions: [{ id: "execution", sessionId: "existing", title: "Check requirements", status: "completed", latestAgentRunId: "followup", waitingForInput: false }], total: 1 };
    if (path.includes("/executions/execution?")) return { runs: [{ id: "followup", status: "completed", summary: "Revised analysis", artifacts: [], activity: [] }], total: 1 };
    throw new Error(path);
  });
  mount("/issue?execution=execution");
  await screen.findByText("Revised analysis");
  expect(screen.queryByText("Completed", { exact: true })).toBeNull();
  expect(screen.queryByRole("textbox", { name: /Summary/ })).toBeNull();
  expect(vi.mocked(apiJson).mock.calls.every(([, options]) => !options?.method)).toBe(true);
});

test("waiting sessions send the user to the existing question and distinguish a new conversation", async () => {
  vi.mocked(apiJson).mockResolvedValue({ executions: [{ id: "execution", sessionId: "waiting", title: "Check requirements", status: "running", waitingForInput: true }], total: 1 });
  const router = mount(); const user = userEvent.setup();
  const answer = await screen.findByRole("link", { name: /Answer Agent.*Waiting for input/ });
  expect(screen.getByRole("button", { name: "New Agent conversation" })).toBeTruthy();
  await user.click(answer);
  await screen.findByText("Conversation opened");
  expect(router.state.location.pathname).toBe("/w/one/sessions/waiting");
});

test("conversation origins restore the linked Issue and selected execution after a refresh", async () => {
  vi.mocked(apiJson).mockResolvedValue({ origin: { issueId: "linked", executionId: "execution", title: "Check requirements" } });
  const router = createMemoryRouter([{ path: "/chat", element: <IssueConversationLink workspaceId="one" sessionId="session" /> }, { path: "/w/one/work/tasks/linked", element: <p>Issue opened</p> }], { initialEntries: ["/chat"] });
  render(<RouterProvider router={router} />);
  await userEvent.setup().click(await screen.findByRole("link", { name: "Back to issue" }));
  await screen.findByText("Issue opened");
  expect(router.state.location.search).toBe("?execution=execution");
});

test("an unrelated conversation or denied origin never retains the previous Issue link", async () => {
  vi.mocked(apiJson).mockResolvedValue({ origin: { issueId: "linked", executionId: "execution", title: "Check requirements" } });
  const { rerender } = render(<RouterProvider router={createMemoryRouter([{ path: "/", element: <IssueConversationLink workspaceId="one" sessionId="session" /> }])} />);
  await screen.findByRole("link", { name: "Back to issue" });
  vi.mocked(apiJson).mockRejectedValue(new ApiError("session_not_found", 404));
  rerender(<RouterProvider router={createMemoryRouter([{ path: "/", element: <IssueConversationLink workspaceId="one" sessionId="other" /> }])} />);
  await screen.findByRole("button", { name: "Retry issue link" });
  expect(screen.queryByRole("link", { name: "Back to issue" })).toBeNull();
  vi.mocked(apiJson).mockResolvedValue({ origin: null });
  await userEvent.setup().click(screen.getByRole("button", { name: "Retry issue link" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Retry issue link" })).toBeNull());
});
