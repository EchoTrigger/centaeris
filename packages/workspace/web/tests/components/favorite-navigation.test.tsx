// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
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
  subscriptions: [] as Subscription[], writes: [] as unknown[], requests: [] as string[],
  workspace: {} as WorkspaceSummary,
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
  fixture.workspace = { id: "demo", name: "Demo", role: "owner", avatarUrl: null, featureItems: null, navigationItems: null };
  fixture.bootstrapSessions = sessions;
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("fetch", async (url: string, options?: RequestInit) => {
    const path = new URL(url).pathname;
    fixture.requests.push(path);
    if (path === "/api/me") return Response.json({ user: { id: "owner", email: "owner@example.com", displayName: "", canVerifyPassword: true, isStaff: false, isSuperuser: false, isExternalLogin: false } });
    if (path === "/api/workspaces") return Response.json({ workspaces: [fixture.workspace] });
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
  fixture.requests.length = 0;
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
test("the workspace root opens Agent and pinned chats stay out of the main sidebar", async () => {
  fixture.workspace = { ...fixture.workspace, navigationItems: ["library", "extensions"] };
  window.history.replaceState(null, "", "/w/demo");
  const router = createRouter();
  const user = userEvent.setup();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  await hydrate(null);
  expect(router.state.location.pathname).toBe("/w/demo/app");
  expect(fixture.requests.some(path => /\/(issues|notifications|issue-origin)(\/|$)/.test(path))).toBe(false);
  const rail = within(screen.getByRole("navigation", { name: "Main view" }));
  expect(rail.getAllByRole("link").map(link => link.textContent)).toEqual(["Agent", "Library", "Plugins"]);
  for (const id of ["first", "second"]) {
    await act(async () => { await router.navigate("/w/demo/sessions/" + id); });
    await hydrate(id);
    expect(await screen.findByText("Content of " + id)).toBeTruthy();
    expect(rail.queryByRole("link", { name: id + " favorite" })).toBeNull();
  }
  expect(screen.queryByText("Content of first")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Unfavorite chat" }));
  await waitFor(() => expect(fixture.writes).toEqual([{ isPinned: false }]));
  router.dispose();
});

async function expectMissingPage(router: ReturnType<typeof createRouter>, url: string) {
  const alert = within(await screen.findByRole("alert"));
  expect(alert.getByRole("link").getAttribute("href")).toBe("/workspaces");
  expect(Object.values(router.state.errors ?? {})).toMatchObject([{ status: 404 }]);
  expect(window.location.pathname + window.location.search + window.location.hash).toBe(url);
  expect(screen.queryByRole("navigation", { name: "Main view" })).toBeNull();
}

test.each([
  "/w/demo/unknown",
  "/w/demo/work",
  "/w/demo/work/tasks/issue",
  "/w/demo/settings/developer?view=docs&topic=quickstart#example",
  "/w/demo/settings/developer/docs",
  "/w/demo/settings/navigation",
])("unknown and retired URLs use the same missing page without opening a workspace: %s", async url => {
  window.history.replaceState(null, "", url);
  const router = createRouter();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  await expectMissingPage(router, url);
  expect(fixture.requests).toEqual([]);
  expect(fixture.subscriptions).toEqual([]);
  router.dispose();
});

test("settings omit Developer and opening the retired page never requests credentials", async () => {
  window.history.replaceState(null, "", "/w/demo/settings/preferences");
  const router = createRouter();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  const settings = within(await screen.findByRole("navigation", { name: "Settings" }));
  expect(settings.queryByRole("link", { name: "Developer" })).toBeNull();
  expect(screen.queryByRole("option", { name: "Developer", hidden: true })).toBeNull();
  await act(async () => { await router.navigate("/w/demo/settings/developer"); });
  await expectMissingPage(router, "/w/demo/settings/developer");
  expect(fixture.requests.filter(path => path.includes("/api-credentials") || path.startsWith("/api/v1/agent/"))).toEqual([]);
  router.dispose();
});

test("an unconfigured workspace keeps the default sidebar even after pinned sessions arrive", async () => {
  fixture.bootstrapSessions = [];
  window.history.replaceState(null, "", "/");
  const router = createRouter();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  const rail = () => screen.getByRole("navigation", { name: "Main view" });
  const railLinks = () => within(rail()).getAllByRole("link").map((link) => link.textContent);
  await screen.findByRole("navigation", { name: "Main view" });
  expect(router.state.location.pathname).toBe("/w/demo/app");
  expect(railLinks()).toEqual(["Agent", "Library"]);
  expect(within(rail()).queryByRole("button", { name: "Favorites" })).toBeNull();
  await hydrate(null);
  expect(railLinks()).toEqual(["Agent", "Library"]);

  router.dispose();
});

test("an explicitly empty sidebar keeps Agent without restoring the default Library link", async () => {
  fixture.workspace = { ...fixture.workspace, navigationItems: [] };
  window.history.replaceState(null, "", "/w/demo/app");
  const router = createRouter();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  const rail = within(await screen.findByRole("navigation", { name: "Main view" }));
  expect(rail.getAllByRole("link").map(link => link.textContent)).toEqual(["Agent"]);
  router.dispose();
});

test("an Agent-only member cannot enter disabled catalogs from a saved URL or settings", async () => {
  fixture.workspace = { ...fixture.workspace, role: "member", navigationItems: ["agent"], featureItems: ["agent"] };
  window.history.replaceState(null, "", "/w/demo/library?view=knowledge");
  const router = createRouter();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  const rail = within(await screen.findByRole("navigation", { name: "Main view" }));
  await waitFor(() => expect(router.state.location.pathname).toBe("/w/demo/app"));
  expect(rail.getAllByRole("link").map(link => link.textContent)).toEqual(["Agent"]);
  expect(rail.queryByRole("button", { name: "Favorites" })).toBeNull();
  for (const path of ["library/file", "extensions", "settings/plugins"]) {
    await act(async () => { await router.navigate("/w/demo/" + path); });
    await waitFor(() => expect(router.state.location.pathname).toBe("/w/demo/app"));
  }
  await act(async () => { await router.navigate("/w/demo/settings/preferences"); });
  const settings = within(await screen.findByRole("navigation", { name: "Settings" }));
  expect(settings.queryByRole("link", { name: "Plugins" })).toBeNull();
  expect(settings.getByRole("link", { name: "Security" })).toBeTruthy();
  for (const path of ["work", "work/tasks/id", "settings/developer"]) {
    const url = "/w/demo/" + path;
    await act(async () => { await router.navigate(url); });
    await expectMissingPage(router, url);
  }
  router.dispose();
});

test("members can open Plugins inside Settings without showing Plugins in the main sidebar", async () => {
  fixture.workspace = { ...fixture.workspace, role: "member", navigationItems: ["agent"] };
  window.history.replaceState(null, "", "/w/demo/app?filter=open");
  const router = createRouter();
  const user = userEvent.setup();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
  const mainNav = () => screen.getByRole("navigation", { name: "Main view" });
  await screen.findByRole("navigation", { name: "Main view" });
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
  await screen.findByRole("navigation", { name: "Main view" });
  expect(router.state.location.pathname + router.state.location.search).toBe("/w/demo/app?filter=open");
  expect(within(mainNav()).queryByRole("link", { name: "Plugins" })).toBeNull();
  await act(async () => { await router.navigate("/w/demo/settings/navigation"); });
  await expectMissingPage(router, "/w/demo/settings/navigation");
  expect(screen.queryByRole("checkbox", { name: "Agent" })).toBeNull();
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
  for (const featureItems of [undefined, [], ["library"], ["agent", "unknown"], ["agent", "favorites"], ["agent", "agent"], "agent"]) {
    expect(() => requireWorkspaces([{ ...fixture.workspace, featureItems }])).toThrow("workspaces_invalid");
  }
  const retired = ["inbox", "myIssues", "reviews", "favorites", "teamHome", "teamIssues", "teamProjects", "teamViews", "teamLoops"];
  for (const navigationItems of [...retired.map(id => ["agent", id]), undefined, ["unknown"], ["agent", "agent"], "agent"]) {
    expect(() => requireWorkspaces([{ ...fixture.workspace, navigationItems }])).toThrow("workspaces_invalid");
  }
});
