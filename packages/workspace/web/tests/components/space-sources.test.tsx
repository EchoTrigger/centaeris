// @vitest-environment jsdom
import { act, cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiError, apiJson } from "../../src/api";
import { i18n } from "../../src/i18n";
import LibraryPage from "../../src/routes/LibraryRoute";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
vi.mock("../../src/work/WorkBreadcrumb", () => ({ WorkBreadcrumb: ({ current }: { current: string }) => <h1>{current}</h1> }));

const endpoint = "/api/workspaces/one/sources";
const sourceUrl = `${endpoint}/policies`;
const source = { id: "policies", name: "Policies", sourceType: "uploadedFile", accessLevel: "control", status: "processing" };
const wordPath = "Policy.docx";
const wordObject = { id: "doc", objectType: "file", displayName: wordPath, displayPath: wordPath, sourceVersion: "1", status: "ready", contentType: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", sha256: "sha256:policy" };
const wordEntry = { objectId: "doc", displayPath: wordPath, sourceVersion: "1", state: "indexed" };
const request = vi.mocked(apiJson);

function openCatalog(query = "", role = "owner") {
  const workspace = { id: "one", role };
  const router = createMemoryRouter([{
    id: "authenticated", loader: () => ({ user: { id: "user" } }), children: [{
      id: "workspace", path: "/w/:workspaceId", loader: () => ({ workspace }),
      children: [{ path: "library", element: <LibraryPage embedded /> }],
    }],
  }], { initialEntries: [`/w/one/library?view=knowledge${query}`] });
  return render(<RouterProvider router={router} />);
}

beforeEach(async () => { await i18n.changeLanguage("en"); });
afterEach(() => { cleanup(); vi.useRealTimers(); vi.resetAllMocks(); });

test("an owner creates an uploaded source and opens it without granting access automatically", async () => {
  const user = userEvent.setup();
  let created = false;
  request.mockImplementation(async (path, options) => {
    if (path === endpoint && options?.method === "POST") {
      expect(JSON.parse(String(options.body))).toEqual({ name: "Policies", sourceType: "uploadedFile" });
      created = true;
      return { source };
    }
    if (path === endpoint) return { sources: created ? [source] : [] };
    if (path === `${sourceUrl}/objects`) return { objects: [] };
    if (path === `${sourceUrl}/objects/index`) return { objects: [], nextCursor: null, processingSpecDigest: "spec" };
    if (path === `${sourceUrl}/grants`) return { grants: [] };
    if (path === "/api/workspaces/one/groups") return { groups: [] };
    throw new Error(`Unexpected request ${path}`);
  });
  openCatalog();
  await user.click(await screen.findByRole("button", { name: "New source" }));
  await user.type(screen.getByRole("textbox", { name: "Source name" }), "Policies");
  await user.click(screen.getByRole("button", { name: "Create source" }));
  await screen.findByRole("heading", { name: "Policies" });
  expect(request.mock.calls.filter(([, options]) => options?.method === "POST").map(([path]) => path)).toEqual([endpoint]);
});

test("an inaccessible source keeps its contents and management controls hidden", async () => {
  request.mockImplementation(async path => {
    if (path === endpoint) return { sources: [] };
    throw new ApiError("source_not_found", 404);
  });
  openCatalog("&source=policies", "member");
  await screen.findByText(/this source is unavailable/i);
  expect(screen.queryByRole("heading", { name: "Policies" })).toBeNull();
  expect(screen.queryByRole("button", { name: "New source" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Grant access" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Import files" })).toBeNull();
});

test("grants one group access, retains a rejected Word selection, and reads the accepted versions across index pages", async () => {
  const user = userEvent.setup();
  const grantsUrl = `${sourceUrl}/grants`;
  const importUrl = `${sourceUrl}/objects/import`;
  const indexUrl = `${sourceUrl}/objects/index`;
  const appendix = { ...wordObject, id: "appendix", displayName: "Appendix.doc", displayPath: "Appendix.doc", contentType: "application/msword" };
  const appendixEntry = { objectId: appendix.id, sourceVersion: "1", state: "indexed" };
  let imports = 0;
  let currentVersionIndexed = false;
  request.mockImplementation(async (path, options) => {
    if (path === endpoint) return { sources: [{ ...source, status: "ready" }] };
    if (path === `${sourceUrl}/objects`) return { objects: imports < 2 ? [wordObject] : [{ ...wordObject, sourceVersion: "2" }, appendix] };
    if (path === "/api/workspaces/one/groups") return { groups: [{ id: "reader-group", name: "Policy readers" }, { id: "other-group", name: "Other" }] };
    if (path === grantsUrl && options?.method === "POST") {
      const grant = JSON.parse(String(options?.body));
      expect(grant).toEqual({ workspaceGroupId: "reader-group", accessLevel: "read" });
      return { grant: { id: "grant1", ...grant } };
    }
    if (path === grantsUrl) return { grants: [] };
    if (path === importUrl) {
      expect(options?.method).toBe("POST");
      expect(options?.body).toBeInstanceOf(FormData);
      const body = options?.body as FormData;
      expect(body.getAll("files").map(file => (file as File).name)).toEqual([wordPath, "Appendix.doc"]);
      expect(body.getAll("displayPaths")).toEqual([wordPath, "Appendix.doc"]);
      imports += 1;
      if (imports === 1) throw new ApiError("material_processor_unavailable", 503);
      return { objects: [{ ...wordEntry, sourceVersion: "2", state: "pending" }, appendixEntry] };
    }
    if (path === indexUrl) return {
      objects: [currentVersionIndexed ? { ...wordEntry, sourceVersion: "2" } : wordEntry],
      nextCursor: imports < 2 ? null : "doc",
      processingSpecDigest: "spec",
    };
    if (path === `${indexUrl}?cursor=doc`) return { objects: [appendixEntry], nextCursor: null, processingSpecDigest: "spec" };
    throw new Error(`Unexpected request ${path}`);
  });

  openCatalog("&source=policies");
  const groupPanel = await screen.findByRole("region", { name: "Group access" });
  await user.selectOptions(await within(groupPanel).findByLabelText("Workspace group"), "reader-group");
  await user.click(within(groupPanel).getByRole("button", { name: "Grant access" }));
  await within(groupPanel).findByText("Group access granted.");
  expect(within(groupPanel).getByText("Policy readers").tagName).toBe("SPAN");

  const picker = screen.getByLabelText("Word files");
  await user.upload(picker, [new File(["docx"], wordPath), new File(["doc"], "Appendix.doc")]);
  const paths = screen.getByRole("list", { name: "Paths to import" });
  expect(within(paths).getByText("Replaces the current file").closest("li")?.textContent).toContain(wordPath);
  await user.click(screen.getByRole("button", { name: "Import files" }));
  await screen.findByText("The document processor is unavailable. Try again later.");
  expect(within(paths).getAllByRole("listitem")).toHaveLength(2);

  await user.click(screen.getByRole("button", { name: "Import files" }));
  await screen.findByText("Import accepted for 2 files. See their index status below.");
  expect(screen.getByText("Available to select in Agent")).toBeTruthy();
  expect(screen.queryByRole("list", { name: "Paths to import" })).toBeNull();
  const appendixRow = (await screen.findByRole("link", { name: "Appendix.doc" })).closest<HTMLElement>("[role=row]")!;
  const currentRow = screen.getByRole("link", { name: wordPath }).closest<HTMLElement>("[role=row]")!;
  expect(within(currentRow).getByText("Checking index status")).toBeTruthy();
  expect(within(currentRow).queryByText("Indexed")).toBeNull();
  expect(within(appendixRow).getByText("Indexed")).toBeTruthy();
  currentVersionIndexed = true;
  await user.click(screen.getByRole("button", { name: "Refresh status" }));
  await within(currentRow).findByText("Indexed");
  expect(within(currentRow).getByRole("link", { name: wordPath }).getAttribute("href")).toBe("/w/one/library?view=knowledge&source=policies&object=doc");
});

test.each(["read", "write"])("an ordinary member with %s access sees index errors and only allowed actions", async accessLevel => {
  const user = userEvent.setup();
  let retried = false;
  let revoked = false;
  request.mockImplementation(async (path, options) => {
    if (revoked) throw path === endpoint ? new ApiError("unavailable", 503) : new ApiError("source_not_found", 404);
    if (path === endpoint) return { sources: [{ ...source, accessLevel, status: "ready" }] };
    if (path === `${sourceUrl}/objects`) return { objects: [wordObject] };
    if (path === `${sourceUrl}/objects/index`) return { objects: [{ ...wordEntry, state: retried ? "pending" : "failed", errorCode: retried ? null : "material_office_conversion_failed" }], nextCursor: null, processingSpecDigest: "spec" };
    if (path === `${sourceUrl}/objects/doc/index/retry` && options?.method === "POST") {
      retried = true;
      return { object: { ...wordEntry, state: "pending" }, processingSpecDigest: "spec" };
    }
    throw new Error(`Unexpected request ${path}`);
  });

  openCatalog("&source=policies", "member");
  await screen.findByText("The document processor could not convert this Word file.");
  expect(screen.queryByRole("region", { name: "Group access" })).toBeNull();
  expect(request.mock.calls.some(([path]) => path.endsWith("/grants") || path.endsWith("/groups"))).toBe(false);
  if (accessLevel === "read") {
    expect(screen.queryByLabelText("Word files")).toBeNull();
    expect(screen.queryByRole("button", { name: /Retry indexing/ })).toBeNull();
    revoked = true;
    await user.click(screen.getByRole("button", { name: "Refresh status" }));
    await screen.findByText(/this source is unavailable/i);
    expect(screen.queryByRole("link", { name: wordPath })).toBeNull();
  } else {
    expect(screen.getByLabelText("Word files")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: `Retry indexing: ${wordPath}` }));
    await screen.findByText("Queued");
    expect(screen.queryByRole("button", { name: /Retry indexing/ })).toBeNull();
  }
});

test("active indexing refreshes without overlapping requests and stops reading after leaving the source", async () => {
  vi.useFakeTimers();
  const indexUrl = `${sourceUrl}/objects/index`;
  let indexSignal: AbortSignal | null | undefined;
  let indexReads = 0;
  request.mockImplementation(async (path, options) => {
    if (path === endpoint) return { sources: [{ ...source, status: "ready", accessLevel: "read" }] };
    if (path === `${sourceUrl}/objects`) return { objects: [wordObject] };
    if (path === indexUrl) {
      indexReads += 1;
      if (indexReads === 1) return { objects: [{ ...wordEntry, state: "running" }], nextCursor: null, processingSpecDigest: "spec" };
      indexSignal = options?.signal;
      return new Promise((_resolve, reject) => indexSignal?.addEventListener("abort", () => reject(indexSignal?.reason), { once: true }));
    }
    throw new Error(`Unexpected request ${path}`);
  });
  const catalog = openCatalog("&source=policies", "member");
  await act(async () => {});
  expect(screen.getByText("Indexing")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  expect(indexReads).toBe(2);
  expect(indexSignal?.aborted).toBe(false);
  catalog.unmount();
  expect(indexSignal?.aborted).toBe(true);
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  expect(indexReads).toBe(2);
});
