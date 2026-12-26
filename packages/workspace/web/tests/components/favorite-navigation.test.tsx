// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useSyncExternalStore } from "react";
import { FrontendProvider } from "@centaeris/ui/provider";
import { RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { i18n } from "../../src/i18n";
import type { streamWorkspacePresentation } from "../../src/chat/workspacePresentationTransport";
import type { TranscriptViewStore } from "../../src/chat/transcriptViewStore";
import { clearCsrfToken, configureApi, requireWorkspaces, type WorkspaceSummary } from "../../src/api";
import { createRouter } from "../../src/router";

const sessions = ["first", "second"].map(id => ({ id, workspaceId: "demo", status: "active", title: `${id} favorite`, isPinned: true, origin: "user", projectId: null, currentEnvironmentId: null, executionMode: null, deletedAt: null, isUnread: false, updatedAt: "2026-11-12T00:00:00Z", hasActiveAgentRun: false, latestAttentionSequence: "0", readThroughSequence: "0", attentionRevision: "0", isManuallyUnread: false }));
type Subscription = Parameters<typeof streamWorkspacePresentation>[0];
const fixture = vi.hoisted(() => ({
  subscriptions: [] as Subscription[], writes: [] as unknown[],
  workspace: {} as WorkspaceSummary, navigationWrites: [] as unknown[], failNavigationSave: false,
  bootstrapSessions: [] as typeof sessions,
}));
vi.mock("../../src/chat/workspacePresentationTransport", () => ({
  streamWorkspacePresentation: (options: Subscription) => {
    fixture.subscriptions.push(options);
    return new Promise<void>(resolve => options.signal.addEventListener("abort", () => resolve(), { once: true }));
  },
}));
vi.mock("../../src/chat/TranscriptBlockList", () => ({
  TranscriptBlockList({ store }: { store: TranscriptViewStore }) {
    const snapshot = useSyncExternalStore(store.subscribeList, store.getListSnapshot, store.getListSnapshot);
    return <section aria-label="Selected chat">{snapshot.blockIds.map(id => {
      const block = store.getBlockSnapshot(id);
      return <p key={id}>{block?.body.kind === "userText" ? block.body.content.inlineContent : null}</p>;
    })}</section>;
  },
}));
vi.mock("../../src/work/WorkPrototypeRoute", () => ({ default: () => <h1>Work page</h1> }));
const plugin = {
  name: "research", displayName: "Research tools", version: "1", packageDigest: "fixture", scope: "workspace", writable: true,
  enabled: true, errors: [], capabilities: ["skills"], hooks: [], mcpCredentialRefs: [], mcpServers: [{ id: "Search", transport: { type: "stdio" }, auth: { type: "none" }, tools: [] }],
};
const skill = { skillId: "plugin:research:review", name: "Evidence review", allowImplicitInvocation: true, allowedTools: [] };
beforeEach(async () => {
  await i18n.changeLanguage("en");
  configureApi({ apiBaseUrl: window.location.origin });
  clearCsrfToken();
  sessionStorage.clear(); localStorage.clear();
  fixture.workspace = { id: "demo", name: "Demo", role: "owner", avatarUrl: null, navigationItems: null };
  fixture.failNavigationSave = false;
  fixture.bootstrapSessions = sessions;
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("fetch", async (url: string, options?: RequestInit) => {
    const path = new URL(url).pathname;
    if (path === "/api/me") return Response.json({ user: { id: "owner", email: "owner@example.com", displayName: "", canVerifyPassword: true, isStaff: false, isSuperuser: false, isExternalLogin: false } });
    if (path === "/api/workspaces") return Response.json({ workspaces: [fixture.workspace] });
    if (path === "/api/workspaces/demo/navigation" && options?.method === "PATCH") {
      const payload = JSON.parse(String(options.body));
      fixture.navigationWrites.push(payload);
      if (fixture.failNavigationSave) return Response.json({ error: "unavailable" }, { status: 503 });
      fixture.workspace = { ...fixture.workspace, navigationItems: payload.navigationItems };
      return Response.json({ workspace: fixture.workspace });
    }
    if (path === "/api/models") return Response.json({ models: [] });
    if (path === "/api/workspaces/demo/plugins") return Response.json({ plugins: [plugin] });
    if (path === "/api/workspaces/demo/plugins/research") return Response.json({ plugin });
    if (path === "/api/workspaces/demo/skills") return Response.json({ skills: [skill] });
    if (decodeURIComponent(path) === `/api/workspaces/demo/skills/${skill.skillId}`) return Response.json({ skill, content: "Review the evidence before publishing." });
    if (path.endsWith("/session-projects")) return Response.json({ projects: [] });
    if (path === "/api/workspaces/demo/sessions") return Response.json({ sessions: fixture.bootstrapSessions });
    if (path.endsWith("/assets")) return Response.json({ assets: [] });
    if (path.endsWith("/active-agent-run")) return Response.json({ schema: "workspace.transcript.active_agent_run.v1", sessionId: path.split("/")[3], agentRun: null, pendingSupplements: [] });
    if (path.endsWith("/context-usage")) return Response.json({ schema: "session.context_usage.v1", sessionId: path.split("/")[3], contextUsage: null });
    if (path === "/api/csrf") return Response.json({ csrfToken: "test-token" });
    const session = sessions.find(item => path === `/api/sessions/${item.id}`);
    if (session) {
      if (options?.method === "PATCH") {
        const patch = JSON.parse(String(options.body)); fixture.writes.push(patch);
        return Response.json({ session: { ...session, ...patch } });
      }
      return Response.json({ session });
    }
    throw new Error(`Unexpected request ${path}`);
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  fixture.subscriptions.length = 0;
  fixture.writes.length = 0;
  fixture.navigationWrites.length = 0;
});
async function hydrate(sessionId: string | null) {
  await waitFor(() => expect(fixture.subscriptions.some(item => item.sessionId === sessionId && !item.signal.aborted)).toBe(true));
  const subscription = fixture.subscriptions.findLast(item => item.sessionId === sessionId && !item.signal.aborted)!;
  await act(async () => {
    await subscription.controller.acceptWithBackpressure({ cursor: null, item: { schema: "workspace.presentation.v1", workspaceId: "demo", sessionId, kind: "navigation", snapshotId: sessionId || "draft", offset: 0, hasMore: false, sessions } });
    if (sessionId) await subscription.controller.acceptWithBackpressure({ cursor: null, item: { schema: "workspace.presentation.v1", workspaceId: "demo", sessionId, kind: "snapshot", page: {
      schema: "transcript.page.v1", sessionId, projectionVersion: "transcript.projection.v1", projectionGeneration: "generation", sourceHighWater: "1", olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "1" }],
      blocks: [{ blockId: `${sessionId}-message`, blockRevision: "1", orderKey: { sourceSequence: "1", ordinal: 0 }, body: { kind: "userText", content: { inlineContent: `Content of ${sessionId}`, sourceRef: null } } }],
    } } });
  });
}
test("favorites open the selected chat content from work and another chat", async () => {
  window.history.replaceState(null, "", "/w/demo/work");
  const router = createRouter();
  const user = userEvent.setup();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  await hydrate(null);
  await user.click(await screen.findByRole("link", { name: "first favorite" }));
  await hydrate("first");
  expect(await screen.findByText("Content of first")).toBeTruthy();
  expect(router.state.location.pathname).toBe("/w/demo/work");
  await user.click(screen.getByRole("link", { name: "second favorite" }));
  await hydrate("second");
  expect(await screen.findByText("Content of second")).toBeTruthy();
  expect(screen.queryByText("Content of first")).toBeNull();
  expect(router.state.location.pathname).toBe("/w/demo/work");
  const first = screen.getByRole("link", { name: "first favorite" });
  expect(first.getAttribute("href")).toBe("/w/demo/sessions/first");
  let intercepted: boolean | undefined;
  const inspect = (event: MouseEvent) => { intercepted = event.defaultPrevented; event.preventDefault(); };
  document.addEventListener("click", inspect, { once: true });
  fireEvent.click(first, { ctrlKey: true });
  expect(intercepted).toBe(false);
  expect(screen.getByText("Content of second")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Unfavorite chat" }));
  await waitFor(() => expect(screen.queryByRole("link", { name: "second favorite" })).toBeNull());
  expect(fixture.writes).toEqual([{ isPinned: false }]);
  router.dispose();
});

test("a workspace owner saves, clears, and restores sidebar choices", async () => {
  fixture.bootstrapSessions = [];
  window.history.replaceState(null, "", "/");
  const router = createRouter();
  const user = userEvent.setup();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  const rail = () => screen.getByRole("navigation", { name: "Main view" });
  const railLinks = () => within(rail()).getAllByRole("link").map((link) => link.textContent);
  await screen.findByRole("navigation", { name: "Main view" });
  expect(router.state.location.pathname).toBe("/w/demo/app");
  expect(railLinks()).toEqual(["Agent", "Library"]);
  expect(within(rail()).queryByRole("button", { name: "Favorites" })).toBeNull();
  await hydrate(null);
  expect(railLinks()).toEqual(["Agent", "Library", "first favorite", "second favorite"]);

  async function openNavigationSettings() {
    const menu = await screen.findByRole("button", { name: "Demo workspace menu" });
    menu.focus();
    await user.keyboard("{Enter}");
    await user.click(await screen.findByRole("menuitem", { name: "Settings" }));
    await user.click(await screen.findByRole("link", { name: "Navigation" }));
    await screen.findByRole("heading", { name: "Navigation" });
  }

  await openNavigationSettings();
  const checked = (name: string) => (screen.getByRole("checkbox", { name }) as HTMLInputElement).checked;
  const save = () => user.click(screen.getByRole("button", { name: "Save changes" }));
  expect(await screen.findAllByRole("checkbox")).toHaveLength(12);
  expect(checked("Agent")).toBe(true);
  expect(checked("Library")).toBe(true);
  expect(checked("Favorites")).toBe(true);
  expect(checked("My issues")).toBe(false);
  for (const name of ["Agent", "Library", "Favorites", "My issues", "Loops"]) {
    await user.click(screen.getByRole("checkbox", { name }));
  }
  expect(fixture.navigationWrites).toEqual([]);
  fixture.failNavigationSave = true;
  await save();
  expect((await screen.findByRole("alert")).textContent).toContain("Unable to save navigation changes.");
  fixture.failNavigationSave = false;
  await save();
  await screen.findByText("Navigation updated.");
  expect(fixture.navigationWrites).toEqual([
    { navigationItems: ["myIssues", "teamLoops"] }, { navigationItems: ["myIssues", "teamLoops"] },
  ]);

  await user.click(screen.getByRole("link", { name: "Back to app" }));
  await waitFor(() => expect(railLinks()).toEqual(["My issues", "Loops"]));
  await user.click(within(rail()).getByRole("link", { name: "My issues" }));
  expect(await screen.findByRole("heading", { name: "Work page" })).toBeTruthy();
  expect(router.state.location.pathname).toBe("/w/demo/work");
  expect(within(rail()).getByRole("link", { name: "My issues" }).getAttribute("aria-current")).toBe("page");

  await openNavigationSettings();
  for (const name of ["My issues", "Loops"]) await user.click(screen.getByRole("checkbox", { name }));
  await save();
  await screen.findByText("Navigation updated.");
  expect(fixture.navigationWrites.at(-1)).toEqual({ navigationItems: [] });
  await user.click(screen.getByRole("link", { name: "Back to app" }));
  expect(await screen.findByRole("button", { name: "New chat" })).toBeTruthy();
  expect(screen.queryByRole("navigation", { name: "Main view" })).toBeNull();

  await openNavigationSettings();
  await user.click(screen.getByRole("button", { name: "Restore defaults" }));
  expect(checked("Agent")).toBe(true);
  expect(checked("Library")).toBe(true);
  expect(checked("Favorites")).toBe(true);
  expect(fixture.navigationWrites.at(-1)).toEqual({ navigationItems: [] });
  await save();
  await screen.findByText("Navigation updated.");
  expect(fixture.navigationWrites.at(-1)).toEqual({ navigationItems: null });
  await act(async () => { await router.navigate("/w/demo"); });
  expect(router.state.location.pathname).toBe("/w/demo/app");
  expect(railLinks().slice(0, 2)).toEqual(["Agent", "Library"]);
  router.dispose();
});

test("members can open Plugins inside Settings without showing Plugins in the main sidebar", async () => {
  fixture.workspace = { ...fixture.workspace, role: "member", navigationItems: ["agent"] };
  window.history.replaceState(null, "", "/w/demo/work?filter=open");
  const router = createRouter();
  const user = userEvent.setup();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  const mainNav = () => screen.getByRole("navigation", { name: "Main view" });
  await screen.findByRole("heading", { name: "Work page" });
  expect(within(mainNav()).queryByRole("link", { name: "Plugins" })).toBeNull();
  const menu = screen.getByRole("button", { name: "Demo workspace menu" });
  menu.focus();
  await user.keyboard("{Enter}");
  await user.click(await screen.findByRole("menuitem", { name: "Settings" }));
  const settings = within(await screen.findByRole("navigation", { name: "Settings" }));
  expect(settings.queryByRole("link", { name: "Navigation" })).toBeNull();
  await user.click(settings.getByRole("link", { name: "Plugins" }));
  const content = within(await screen.findByRole("main", { name: "Plugins" }));
  const open = async (name: string | RegExp, query: string) => {
    const destination = `/w/demo/settings/plugins${query}`;
    // Installed and Connections can both show the same plugin name during a tab switch.
    const link = await waitFor(() => {
      const current = content.getByRole("link", { name });
      expect(current.getAttribute("href")).toBe(destination);
      return current;
    });
    await user.click(link);
    await waitFor(() => {
      expect(router.state.location.pathname + router.state.location.search).toBe(destination);
      expect(settings.getByRole("link", { name: "Plugins" }).getAttribute("aria-current")).toBe("page");
      expect(screen.queryByRole("navigation", { name: "Main view" })).toBeNull();
    });
  };
  expect(content.queryByRole("button", { name: "Upload plugin / Skill ZIP" })).toBeNull();
  await open("Skills", "?view=skills");
  await open(/Evidence review/, `?${new URLSearchParams({ view: "skills", skill: skill.skillId })}`);
  expect(await content.findByText("Review the evidence before publishing.")).toBeTruthy();
  await open("Back to skills", "?view=skills");
  await open("Connections", "?view=connections");
  await open(/Research tools/, "?view=connections&plugin=research");
  await open("Back to connections", "?view=connections");
  await open("Installed", "");
  await open(/Research tools/, "?plugin=research");
  await open("Back to plugins", "");
  await user.click(screen.getByRole("link", { name: "Back to app" }));
  await screen.findByRole("heading", { name: "Work page" });
  expect(router.state.location.pathname + router.state.location.search).toBe("/w/demo/work?filter=open");
  expect(within(mainNav()).queryByRole("link", { name: "Plugins" })).toBeNull();
  await act(async () => { await router.navigate("/w/demo/settings/navigation"); });
  expect(router.state.location.pathname).toBe("/w/demo/app");
  expect(screen.queryByRole("checkbox", { name: "Agent" })).toBeNull();
  expect(fixture.navigationWrites).toEqual([]);
  router.dispose();
});

test("the enabled main sidebar opens the independent Plugins catalog", async () => {
  fixture.workspace = { ...fixture.workspace, role: "member", navigationItems: ["agent", "extensions"] };
  window.history.replaceState(null, "", "/w/demo/app");
  const router = createRouter();
  const user = userEvent.setup();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  const nav = within(await screen.findByRole("navigation", { name: "Main view" }));
  await user.click(nav.getByRole("link", { name: "Plugins" }));
  expect(await screen.findByRole("heading", { name: "Plugins" })).toBeTruthy();
  expect(nav.getByRole("link", { name: "Plugins" }).getAttribute("aria-current")).toBe("page");
  await user.click(screen.getByRole("link", { name: "Skills" }));
  expect(await screen.findByRole("link", { name: /Evidence review/ })).toBeTruthy();
  expect(router.state.location.pathname + router.state.location.search).toBe("/w/demo/extensions?view=skills");
  expect(screen.queryByRole("navigation", { name: "Settings" })).toBeNull();
  router.dispose();
});

test("workspace bootstrap distinguishes defaults from an explicitly empty list", () => {
  expect(requireWorkspaces([fixture.workspace])[0].navigationItems).toBeNull();
  expect(requireWorkspaces([{ ...fixture.workspace, navigationItems: [] }])[0].navigationItems).toEqual([]);
  for (const navigationItems of [undefined, ["unknown"], ["agent", "agent"], "agent"]) {
    expect(() => requireWorkspaces([{ ...fixture.workspace, navigationItems }])).toThrow("workspaces_invalid");
  }
});
