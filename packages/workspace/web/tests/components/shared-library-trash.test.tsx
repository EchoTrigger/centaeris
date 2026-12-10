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
const guide = { kind: "source", id: "guide", title: "Field guide", expiresAt };
// IDs are scoped by resource kind, including when both kinds appear in one page.
const file = { kind: "library", id: "guide", title: "Personal draft", expiresAt, location: { label: "My files" } };

function archive() {
  const catalog = "/w/research/library?view=knowledge";
  const router = createMemoryRouter([{ path, element: <SessionArchive workspace={{ id: "research" }} returnTo={catalog} /> }], {
    initialEntries: [{ pathname: path, search: "?view=deleted", state: { returnTo: catalog } }],
  });
  render(<RouterProvider router={router} />);
  return router;
}

function page(items: { id: string; title: string }[], nextCursor: string | null = null) {
  return Response.json({ items, hasMore: nextCursor !== null, nextCursor,
    filterOptions: { deletedBy: [], locations: [{ id: null, kind: "libraryRoot", scope: "privateLibrary", label: "My files" }] } });
}

function fakeApi(request: (url: URL, method: string) => Response | Promise<Response>) {
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
    const parsed = new URL(url);
    if (parsed.pathname === "/api/csrf") return Promise.resolve(Response.json({ csrfToken: "archive-csrf" }));
    return Promise.resolve(request(parsed, init?.method || "GET"));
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
  await user.type(list.getByRole("textbox", { name: "Search trash" }), " Field ");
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
  await user.type(screen.getByRole("textbox", { name: "Search trash" }), "Field");
  await waitFor(() => expect(searchStarted).toBe(true));
  await act(async () => restore.resolve(Response.json({ source: { id: guide.id, workspaceId: "research", name: guide.title, status: "ready" } })));
  await act(async () => search.resolve(page([guide, file])));
  expect(await screen.findByText(file.title)).toBeTruthy();
  expect(screen.queryByText(guide.title)).toBeNull();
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
  expect(attempts).toBe(0);
  const confirm = dialog.getByRole("button", { name: "Confirm" });
  await user.click(confirm);
  await dialog.findByRole("alert");
  await user.click(confirm);
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(screen.queryByText(guide.title)).toBeNull();
  expect(screen.getByText(file.title)).toBeTruthy();
});
