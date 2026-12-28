// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { clearCsrfToken, configureApi } from "../../src/api";
import { i18n } from "../../src/i18n";
import { SessionArchive } from "../../src/routes/SessionArchive";

const path = "/w/research/settings/archive";
const trashUrl = "/api/workspaces/research/trash";
const sourceUrl = "/api/workspaces/research/sources/guide";
const expiresAt = new Date(Date.now() + 4.5 * 86_400_000).toISOString();
const deletedAt = new Date(Date.now() - 25.5 * 86_400_000).toISOString();
const guide = { kind: "source", id: "guide", title: "Field guide", deletedAt, expiresAt };
// IDs are scoped by resource kind, including when both kinds appear in one page.
const file = { kind: "library", id: "guide", title: "Personal draft", deletedAt, expiresAt, location: { label: "My files" } };
const shared = { kind: "sourceObject", id: "guide", title: "docs/draft.pdf", sourceName: "Design", sourceId: "design", deletionGeneration: 3, expiresAt };

function archive() {
  const catalog = "/w/research/library?view=knowledge";
  const router = createMemoryRouter([{ path, element: <SessionArchive workspace={{ id: "research", featureItems: null }} returnTo={catalog} /> }], {
    initialEntries: [{ pathname: path, search: "?view=deleted", state: { returnTo: catalog } }],
  });
  render(<RouterProvider router={router} />);
  return router;
}

function page(items: { id: string; title: string }[], nextCursor: string | null = null) {
  return Response.json({ items, hasMore: nextCursor !== null, nextCursor,
    filterOptions: { deletedBy: [], locations: [{ id: null, kind: "libraryRoot", scope: "privateLibrary", label: "My files" }] } });
}

function fakeApi(request: (url: URL, method: string, init?: RequestInit) => Response | Promise<Response>) {
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
    const parsed = new URL(url);
    if (parsed.pathname === "/api/csrf") return Promise.resolve(Response.json({ csrfToken: "archive-csrf" }));
    return Promise.resolve(request(parsed, init?.method || "GET", init));
  });
}

beforeEach(async () => {
  await i18n.changeLanguage("en");
  configureApi({ apiBaseUrl: window.location.origin });
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("IntersectionObserver", class {
    constructor(private emit: (entries: { isIntersecting: boolean }[]) => void) {}
    observe() { this.emit([{ isIntersecting: true }]); }
    disconnect() {}
  });
});

afterEach(() => {
  cleanup();
  clearCsrfToken();
  vi.unstubAllGlobals();
});

test.each([
  ["en", "Permanently delete 1 item?", "Confirm", "Confirming…"],
  ["zh-CN", "永久删除 1 项？", "确认", "确认中…"],
])("shared file purge keeps the risk in the title and disables confirmation while pending (%s)", async (language, title, confirm, pending) => {
  await i18n.changeLanguage(language);
  const user = userEvent.setup();
  const response = Promise.withResolvers<Response>();
  fakeApi((url, method) => method === "GET" ? page([{ ...shared, canPurge: true }]) : response.promise);
  archive();
  await user.click(await screen.findByRole("button", { name: language === "en" ? "Permanently delete docs/draft.pdf" : "永久删除docs/draft.pdf" }));
  const dialog = within(await screen.findByRole("dialog", { name: title }));
  await user.click(dialog.getByRole("button", { name: confirm }));
  expect((await dialog.findByRole("button", { name: pending }) as HTMLButtonElement).disabled).toBe(true);
  await act(async () => { response.resolve(Response.json({ succeeded: [0], failed: [] })); });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(screen.queryByText(shared.title)).toBeNull();
});

test("one searchable list shows both kinds with the original row actions and filters", async () => {
  const user = userEvent.setup();
  const queries: string[] = [];
  fakeApi(url => {
    expect(url.pathname).toBe(trashUrl);
    queries.push(url.search);
    if (!url.search) return page([guide], "next page");
    if (url.searchParams.get("cursor") === "next page") return page([file]);
    if (url.searchParams.get("query") === "Field") return page([guide]);
    if (url.searchParams.get("locationKind") === "libraryRoot") return page([file]);
    throw new Error(`Unexpected request: ${url}`);
  });
  const router = archive();
  const list = within(screen.getByRole("region", { name: "Recently deleted" }));
  expect(await list.findByText(file.title)).toBeTruthy();
  expect(list.getByText(guide.title)).toBeTruthy();
  expect(list.getAllByRole("button", { name: /^Restore / }).map(button => button.getAttribute("aria-label"))).toEqual(["Restore Field guide", "Restore Personal draft"]);
  expect(list.queryByRole("navigation")).toBeNull();
  expect(list.getByRole("combobox", { name: "Deleted by" })).toBeTruthy();
  await user.selectOptions(list.getByRole("combobox", { name: "Original location" }), "My files");
  await waitFor(() => expect(list.queryByText(guide.title)).toBeNull());
  await user.selectOptions(list.getByRole("combobox", { name: "Original location" }), "All");
  await list.findByText(guide.title);
  await user.type(list.getByRole("textbox", { name: "Search Recently deleted" }), " Field ");
  await waitFor(() => expect(queries).toContain("?query=Field"));
  expect(await list.findByText(guide.title)).toBeTruthy();
  expect(list.queryByText(file.title)).toBeNull();
  expect(router.state.location.search).toBe("?view=deleted");
});

test.each([false, true])("a list failure renders no load-error action (pagination: %s)", async pagination => {
  const requested = Promise.withResolvers<void>();
  const failedPage = Promise.withResolvers<Response>();
  fakeApi(url => {
    expect(url.pathname).toBe(trashUrl);
    if (pagination && !url.search) return page([guide], "next");
    requested.resolve();
    return failedPage.promise;
  });
  archive();
  await requested.promise;
  await act(async () => failedPage.resolve(Response.json({ error: "unavailable" }, { status: 503 })));
  expect(Boolean(screen.queryByText(guide.title))).toBe(pagination);
  expect(screen.queryByRole("button", { name: /load|try again|retry/i })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText(/loading/i)).toBeNull();
  expect(screen.queryByLabelText(/loading/i)).toBeNull();
});

test("restoring a shared library keeps failed rows and fences out a stale search page", async () => {
  const user = userEvent.setup();
  let restoreAttempts = 0;
  let searchStarted = false;
  const search = Promise.withResolvers<Response>();
  const restore = Promise.withResolvers<Response>();
  fakeApi((url, method) => {
    if (url.pathname === trashUrl) {
      if (!url.search) return page([guide, file]);
      if (url.search === "?query=Field") {
        searchStarted = true;
        return search.promise;
      }
    }
    if (url.pathname === `${sourceUrl}/restore` && method === "POST") {
      if (++restoreAttempts === 1) return Response.json({ error: "service_unavailable" }, { status: 503 });
      return restore.promise;
    }
    throw new Error(`Unexpected ${method} request: ${url}`);
  });
  archive();
  const recover = await screen.findByRole("button", { name: "Restore Field guide" });
  await user.click(recover);
  await screen.findByRole("alert");
  expect(screen.getByText(guide.title)).toBeTruthy();
  await user.click(recover);
  await user.type(screen.getByRole("textbox", { name: "Search Recently deleted" }), "Field");
  await waitFor(() => expect(searchStarted).toBe(true));
  await act(async () => restore.resolve(Response.json({ source: { id: guide.id, workspaceId: "research", name: guide.title, status: "ready" } })));
  await act(async () => search.resolve(page([guide, file])));
  expect(await screen.findByText(file.title)).toBeTruthy();
  expect(screen.queryByText(guide.title)).toBeNull();
});

test("shared files show their source and only restore the listed deletion generation", async () => {
  const user = userEvent.setup();
  const calls: RequestInit[] = [];
  fakeApi((url, method, init) => {
    if (url.pathname === trashUrl) return page([file, guide, shared]);
    expect(method).toBe("POST");
    expect(url.pathname).toBe("/api/workspaces/research/sources/design/objects/guide/restore");
    if (!init) throw new Error("Restore requires a request body");
    calls.push(init);
    if (calls.length === 1) return Response.json({ error: "source_import_path_conflict" }, { status: 409 });
    if (calls.length === 2) return Response.json({ ok: false });
    return Response.json({ ok: true });
  });
  archive();
  const restore = await screen.findByRole("button", { name: "Restore docs/draft.pdf" });
  expect(screen.getByText(shared.sourceName)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Permanently delete docs/draft.pdf" })).toBeNull();
  await user.click(restore);
  expect((await screen.findByRole("alert")).textContent).toMatch(/already exists/);
  expect(JSON.parse(String(calls[0].body))).toEqual({ deletionGeneration: 3 });
  expect(new Headers(calls[0].headers).get("X-CSRFToken")).toBe("archive-csrf");
  await user.click(restore);
  expect((await screen.findByRole("alert")).textContent).toBe("Unable to restore.");
  await user.click(restore);
  await waitFor(() => expect(screen.queryByText(shared.title)).toBeNull());
  expect(screen.getByText(file.title)).toBeTruthy();
  expect(screen.getByText(guide.title)).toBeTruthy();
});

test("a stale generation refreshes the list and requires a new restore click", async () => {
  const user = userEvent.setup();
  const generations: number[] = [];
  fakeApi((url, _method, init) => {
    if (url.pathname === trashUrl) return page([{ ...shared, deletionGeneration: generations.length ? 4 : 3 }]);
    generations.push(JSON.parse(String(init?.body)).deletionGeneration);
    if (generations.length === 1) return Response.json({ error: "source_object_changed" }, { status: 409 });
    return Response.json({ ok: true });
  });
  archive();
  const restore = await screen.findByRole("button", { name: "Restore docs/draft.pdf" });
  await user.click(restore);
  await waitFor(() => expect(restore.isConnected).toBe(false));
  expect(generations).toEqual([3]);
  await user.click(await screen.findByRole("button", { name: "Restore docs/draft.pdf" }));
  await waitFor(() => expect(screen.queryByText(shared.title)).toBeNull());
  expect(generations).toEqual([3, 4]);
});

test("a revoked grant refreshes shared files without keeping stale names", async () => {
  const user = userEvent.setup();
  let revoked = false;
  fakeApi(url => {
    if (url.pathname === trashUrl) return page(revoked ? [file] : [shared, { ...shared, id: "other", title: "other.md" }]);
    revoked = true;
    return Response.json({ error: "source_forbidden" }, { status: 403 });
  });
  archive();
  await user.click(await screen.findByRole("button", { name: "Restore docs/draft.pdf" }));
  await screen.findByText(file.title);
  expect(screen.queryByText(shared.title)).toBeNull();
  expect(screen.queryByText("other.md")).toBeNull();
});

test("permanent deletion uses original row controls, confirms, and retains unrelated items", async () => {
  const user = userEvent.setup();
  let attempts = 0;
  fakeApi((url, method) => {
    if (url.pathname === trashUrl) return page([guide, file]);
    if (url.pathname === `${sourceUrl}/trash` && method === "DELETE") {
      if (++attempts === 1) return Response.json({ error: "service_unavailable" }, { status: 503 });
      return Response.json({ ok: true });
    }
    throw new Error(`Unexpected ${method} request: ${url}`);
  });
  archive();
  await user.click(await screen.findByRole("button", { name: "Permanently delete Field guide" }));
  const dialog = within(await screen.findByRole("dialog", { name: "Permanently delete Field guide?" }));
  expect(dialog.getByText("All files in this library will also be deleted.")).toBeTruthy();
  expect(attempts).toBe(0);
  const confirm = dialog.getByRole("button", { name: "Confirm" });
  await user.click(confirm);
  await dialog.findByRole("alert");
  await user.click(confirm);
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(screen.queryByText(guide.title)).toBeNull();
  expect(screen.getByText(file.title)).toBeTruthy();
});

test("Delete all freezes matching purgeable items across pages and retries just failed rows", async () => {
  vi.stubGlobal("IntersectionObserver", class { observe() {} disconnect() {} });
  const user = userEvent.setup();
  const requests: unknown[][] = [];
  const writable = { ...shared, id: "other", title: "other.md", canPurge: false };
  const managed = { ...shared, canPurge: true };
  fakeApi((url, method, init) => {
    if (url.pathname === trashUrl && !url.search) return page([file]);
    if (url.pathname === trashUrl && url.searchParams.get("query") === "field") {
      return url.searchParams.get("cursor") === "b" ? page([managed]) : page([guide, writable], "b");
    }
    expect(url.pathname).toBe(`${trashUrl}/purge`);
    expect(method).toBe("POST");
    expect(new Headers(init?.headers).get("X-CSRFToken")).toBe("archive-csrf");
    requests.push(JSON.parse(String(init?.body)).items);
    return Response.json(requests.length === 1
      ? { succeeded: [0], failed: [{ index: 1, error: "temporary_failure" }] }
      : { succeeded: [0], failed: [] });
  });
  archive();
  await screen.findByText(file.title);
  await user.type(screen.getByRole("textbox", { name: "Search Recently deleted" }), "field");
  const all = screen.getByRole("button", { name: "Delete all" });
  expect(all.hasAttribute("disabled")).toBe(true);
  await screen.findByText(guide.title);
  expect(screen.queryByText(managed.title)).toBeNull();
  await user.click(await screen.findByRole("button", { name: "Delete all" }));
  const dialog = await screen.findByRole("dialog", { name: "Permanently delete 2 items?" });
  expect(requests).toHaveLength(0);
  expect(within(dialog).getByText(/all files/i)).toBeTruthy();
  await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
  await screen.findByText("1 item selected");
  const ref = { kind: "sourceObject", id: shared.id, sourceId: shared.sourceId, deletionGeneration: 3 };
  expect(requests).toEqual([[{ kind: guide.kind, id: guide.id, deletedAt }, ref]]);
  expect(screen.queryByText(guide.title)).toBeNull();
  expect(screen.getByText(writable.title)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Delete permanently" }));
  const retry = await screen.findByRole("dialog", { name: "Permanently delete 1 item?" });
  await user.click(within(retry).getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(screen.queryByText(managed.title)).toBeNull());
  expect(requests).toEqual([[{ kind: guide.kind, id: guide.id, deletedAt }, ref], [ref]]);
  expect(screen.queryByRole("button", { name: "Delete all" })).toBeNull();
});

test("select all loads remaining pages and restores a mixed selection without exposing permanent deletion", async () => {
  vi.stubGlobal("IntersectionObserver", class { observe() {} disconnect() {} });
  const user = userEvent.setup();
  const requests: unknown[][] = [];
  fakeApi((url, method, init) => {
    if (url.pathname === trashUrl) return url.search ? page([shared]) : page([file, guide], "next");
    expect(url.pathname).toBe(`${trashUrl}/restore`);
    expect(method).toBe("POST");
    requests.push(JSON.parse(String(init?.body)).items);
    return Response.json({ succeeded: [1, 0], failed: [{ index: 2, error: "source_import_path_conflict" }] });
  });
  archive();
  const check = await screen.findByRole("checkbox", { name: "Select Personal draft" });
  check.focus();
  await user.keyboard("[Space]");
  const all = screen.getByRole("checkbox", { name: "Select all results" }) as HTMLInputElement;
  expect(all.indeterminate).toBe(true);
  expect(screen.queryByRole("button", { name: /Restore Personal/ })).toBeNull();
  await user.click(all);
  await screen.findByText("3 items selected");
  expect(all.checked).toBe(true);
  expect(screen.queryByRole("button", { name: /Delete/ })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Restore" }));
  await screen.findByText("1 item selected");
  expect(screen.getByText(/already exists/)).toBeTruthy();
  expect(requests).toEqual([[
    { kind: "library", id: file.id, deletedAt },
    { kind: "source", id: guide.id, deletedAt },
    { kind: "sourceObject", id: shared.id, sourceId: shared.sourceId, deletionGeneration: 3 },
  ]]);
  await user.click(screen.getByRole("button", { name: "Deselect all" }));
  expect(screen.queryByText("1 item selected")).toBeNull();
  expect(screen.getByRole("button", { name: "Restore docs/draft.pdf" })).toBeTruthy();
});

test("a failed refresh after revoked batch access hides stale names", async () => {
  const user = userEvent.setup();
  let reads = 0;
  let writes = 0;
  fakeApi((_url, method) => {
    if (method === "POST") {
      writes++;
      return Response.json({ succeeded: [], failed: [{ index: 0, error: "source_forbidden" }] });
    }
    reads++;
    if (reads === 1) return page([shared]);
    return Response.json({ error: "unavailable" }, { status: 503 });
  });
  archive();
  await user.click(await screen.findByRole("checkbox", { name: "Select docs/draft.pdf" }));
  await user.click(screen.getByRole("button", { name: "Restore" }));
  await screen.findByRole("alert");
  expect(screen.queryByText(shared.title)).toBeNull();
  expect(reads).toBe(2);
  expect(writes).toBe(1);
});

test("a failed continuation cannot turn Delete all into a partial deletion", async () => {
  vi.stubGlobal("IntersectionObserver", class { observe() {} disconnect() {} });
  const user = userEvent.setup();
  const calls: string[] = [];
  fakeApi((url, method) => {
    calls.push(method);
    return url.search ? Response.json({ error: "unavailable" }, { status: 503 }) : page([file], "next");
  });
  archive();
  await user.click(await screen.findByRole("button", { name: "Delete all" }));
  expect((await screen.findByRole("alert")).textContent).toMatch(/load all results/);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(calls.every(method => method === "GET")).toBe(true);
  expect(screen.getByText(file.title)).toBeTruthy();
});

test("permanent deletion of a single managed file rejects a malformed receipt and leaves a newer deletion unselected", async () => {
  const user = userEvent.setup();
  const generations: number[] = [];
  fakeApi((url, _method, init) => {
    if (url.pathname === trashUrl) return page([{ ...shared, deletionGeneration: generations.length ? 4 : 3, canPurge: true }]);
    generations.push(JSON.parse(String(init?.body)).items[0].deletionGeneration);
    return Response.json(generations.length === 1 ? { succeeded: [0, 0], failed: [] }
      : { succeeded: [], failed: [{ index: 0, error: "source_object_changed" }] });
  });
  archive();
  await user.click(await screen.findByRole("button", { name: "Permanently delete docs/draft.pdf" }));
  for (let i = 0; i < 2; i++) {
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Confirm" }));
    if (i === 0) {
      await screen.findByText("1 item selected");
      await user.click(screen.getByRole("button", { name: "Delete permanently" }));
    }
  }
  await screen.findByRole("button", { name: "Permanently delete docs/draft.pdf" });
  expect(screen.queryByText("1 item selected")).toBeNull();
  expect(generations).toEqual([3, 3]);
});
