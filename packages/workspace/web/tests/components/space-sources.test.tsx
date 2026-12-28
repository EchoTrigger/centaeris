// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiError, apiJson, configureApi } from "../../src/api";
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
const limits = { fileMaxBytes: 67108864, bodyMaxBytes: 134217728 };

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

test("shared libraries show the library name and access level", async () => {
  request.mockResolvedValue({ sources: [{ ...source, status: "ready" }] });
  openCatalog();
  const list = within(await screen.findByRole("table", { name: "Shared libraries" }));
  expect(list.getAllByRole("columnheader").map(header => header.textContent)).toEqual(["Name", "Access"]);
  expect(list.getAllByRole("cell").map(cell => cell.textContent)).toEqual(["Policies", i18n.t("space.access.control")]);
});

const secondFile = { ...wordObject, id: "doc-2", displayName: "Appendix.docx", displayPath: "Folder/Appendix.docx" };
const folder = { ...wordObject, id: "folder", objectType: "directory", displayName: "Folder", displayPath: "Folder" };
type TrashItem = Pick<typeof wordObject, "id" | "sourceVersion">;

function openFiles(state: { accessLevel: string; objects: typeof wordObject[] }, trash?: (items: TrashItem[]) => unknown) {
  request.mockImplementation(async (path, options) => {
    if (path === endpoint) return { sources: [{ ...source, accessLevel: state.accessLevel }] };
    if (path === `${sourceUrl}/objects`) return { objects: state.objects };
    if (path === `${sourceUrl}/objects/index`) return {
      objects: state.objects.map(item => ({ ...wordEntry, objectId: item.id, sourceVersion: item.sourceVersion })),
      nextCursor: null, processingSpecDigest: "spec",
    };
    if (path === `${sourceUrl}/grants`) return { grants: [] };
    if (path === `${sourceUrl}/audience`) return { revision: "a".repeat(64), groups: [], groupIds: [] };
    if (path === "/api/workspaces/one/groups") return { groups: [] };
    if (path === `${sourceUrl}/objects/trash` && options?.method === "POST" && trash) return trash(JSON.parse(String(options.body)).objects);
    throw new Error(`Unexpected request ${path}`);
  });
  openCatalog("&source=policies", "member");
}

test("readers select by keyboard and download only files without enabling deletion or changing preview links", async () => {
  const user = userEvent.setup();
  configureApi({ apiBaseUrl: window.location.origin });
  const downloads: string[][] = [];
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    downloads.push([this.pathname, this.download]);
  });
  try {
    openFiles({ accessLevel: "read", objects: [folder, wordObject, secondFile] });
    const first = await screen.findByRole("checkbox", { name: "Select Policy.docx" });
    expect(screen.queryByRole("group", { name: "Selected file actions" })).toBeNull();
    expect(screen.getAllByRole("checkbox")).toHaveLength(3);
    first.focus();
    await user.keyboard(" ");
    expect(screen.getByText("1 item selected")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Move to Recently deleted" })).toBeNull();
    await user.tab();
    expect(document.activeElement).toBe(screen.getByRole("link", { name: wordPath }));
    await user.click(screen.getByRole("checkbox", { name: "Select Folder/Appendix.docx" }));
    await user.click(screen.getByRole("button", { name: "Download" }));
    expect(downloads).toEqual([["/api/source-objects/doc/download", wordPath], ["/api/source-objects/doc-2/download", secondFile.displayName]]);
    await user.click(screen.getByRole("checkbox", { name: "Deselect all" }));
    expect(screen.queryByRole("button", { name: "Download" })).toBeNull();
  } finally {
    click.mockRestore();
  }
});

test("a refresh removes replaced versions from the selection and withdraws write-only actions", async () => {
  const user = userEvent.setup();
  const state = { accessLevel: "write", objects: [wordObject, secondFile] };
  openFiles(state);
  await user.click(await screen.findByRole("checkbox", { name: "Select all listed items" }));
  expect(screen.getByRole("button", { name: "Move to Recently deleted" })).toBeTruthy();
  state.accessLevel = "read";
  state.objects = [{ ...wordObject, sourceVersion: "2" }, secondFile];
  await user.click(screen.getByRole("button", { name: "Refresh status" }));
  await screen.findByText("1 item selected");
  expect(screen.getByRole("checkbox", { name: "Select Policy.docx", checked: false })).toBeTruthy();
  expect(screen.getByRole("checkbox", { name: "Select Folder/Appendix.docx", checked: true })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Move to Recently deleted" })).toBeNull();
  expect(screen.getByRole("button", { name: "Download" })).toBeTruthy();
});

test("partial deletion keeps failed versions selected and retries just those files after a request failure", async () => {
  const user = userEvent.setup();
  const state = { accessLevel: "write", objects: [folder, wordObject, secondFile] };
  const attempts: TrashItem[][] = [];
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  openFiles(state, async items => {
    attempts.push(items);
    if (attempts.length === 1) {
      await pending;
      state.objects = [folder, secondFile];
      return { deletedIds: ["doc"], failedIds: ["doc-2"] };
    }
    if (attempts.length === 2) throw new ApiError("unavailable", 503);
    state.objects = [folder];
    return { deletedIds: ["doc-2"], failedIds: [] };
  });
  await user.click(await screen.findByRole("checkbox", { name: "Select all listed items" }));
  const move = () => screen.getByRole<HTMLButtonElement>("button", { name: "Move to Recently deleted" });
  await user.click(move());
  expect(move().disabled).toBe(true);
  expect(screen.getByRole<HTMLInputElement>("checkbox", { name: "Select Policy.docx" }).disabled).toBe(true);
  await user.click(move());
  expect(attempts).toEqual([[{ id: "doc", sourceVersion: "1" }, { id: "doc-2", sourceVersion: "1" }]]);
  await act(async () => release());
  expect(screen.getByRole("alert").textContent).toContain("1 failed");
  expect(screen.queryByRole("link", { name: wordPath })).toBeNull();
  expect(screen.getByRole("checkbox", { name: "Select Folder/Appendix.docx", checked: true })).toBeTruthy();
  await user.click(move());
  await screen.findByText("Unable to move this item to Recently deleted.");
  await user.click(move());
  await waitFor(() => expect(screen.queryByRole("checkbox")).toBeNull());
  expect(screen.queryByRole("alert")).toBeNull();
  expect(attempts.slice(1)).toEqual([[{ id: "doc-2", sourceVersion: "1" }], [{ id: "doc-2", sourceVersion: "1" }]]);
});

test("a controller can retry a single file when the receipt does not acknowledge its versioned request", async () => {
  const user = userEvent.setup();
  const state = { accessLevel: "control", objects: [wordObject] };
  const attempts: TrashItem[][] = [];
  openFiles(state, items => {
    attempts.push(items);
    if (attempts.length === 1) return { deletedIds: ["unknown"], failedIds: [] };
    state.objects = [];
    return { deletedIds: ["doc"], failedIds: [] };
  });
  await user.click(await screen.findByRole("checkbox", { name: "Select Policy.docx" }));
  await user.click(screen.getByRole("button", { name: "Move to Recently deleted" }));
  await screen.findByText("Unable to move this item to Recently deleted.");
  expect(screen.getByRole("checkbox", { name: "Select Policy.docx", checked: true })).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Move to Recently deleted" }));
  await screen.findByText("No files in this library yet.");
  expect(attempts).toEqual([[{ id: "doc", sourceVersion: "1" }], [{ id: "doc", sourceVersion: "1" }]]);
});

test.each([1_000, 1_001])("a controller can trash %i selected files in batches of up to 1,000", async count => {
  const objects = Array.from({ length: count }, (_, i) => ({
    ...wordObject, id: String(i), displayName: `Policy-${i}.docx`, displayPath: `Policy-${i}.docx`, sourceVersion: String(i + 1),
  }));
  const state = { accessLevel: "control", objects };
  const attempts: TrashItem[][] = [];
  await act(async () => {
    openFiles(state, items => {
      attempts.push(items);
      state.objects = state.objects.slice(items.length);
      return { deletedIds: items.map(item => item.id), failedIds: [] };
    });
  });
  fireEvent.click(screen.getByLabelText("Select all listed items"));
  expect(screen.getByText(i18n.t("library.selected", { count }))).toBeTruthy();
  await act(async () => {
    fireEvent.click(screen.getByText("Move to Recently deleted"));
  });
  expect(screen.getByText("No files in this library yet.")).toBeTruthy();
  expect(attempts.map(items => items.length)).toEqual(count === 1_000 ? [1_000] : [1_000, 1]);
  expect(attempts.flat()).toEqual(objects.map(({ id, sourceVersion }) => ({ id, sourceVersion })));
}, 20_000);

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
    if (path === `${sourceUrl}/audience`) return { revision: "a".repeat(64), groups: [], groupIds: [] };
    if (path === "/api/workspaces/one/groups") return { groups: [] };
    throw new Error(`Unexpected request ${path}`);
  });
  openCatalog();
  const opener = await screen.findByRole("button", { name: "New library" });
  await user.click(opener);
  const dialog = screen.getByRole("dialog", { name: "New library" });
  expect(within(dialog).getByRole("textbox", { name: "Library name" })).toBe(document.activeElement);
  await user.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(opener));
  expect(screen.queryByRole("dialog")).toBeNull();
  await user.click(opener);
  const name = screen.getByRole("textbox", { name: "Library name" });
  expect(name).toBe(document.activeElement);
  expect((name as HTMLInputElement).required).toBe(true);
  expect((screen.getByRole("button", { name: "Create library" }) as HTMLButtonElement).disabled).toBe(true);
  const file = new File(["docx"], wordPath);
  await user.upload(screen.getByLabelText("Files (optional)"), file);
  await user.click(screen.getByRole("button", { name: "Clear file selection" }));
  await user.type(name, "Policies");
  await user.click(screen.getByRole("button", { name: "Create library" }));
  await screen.findByRole("heading", { name: "Policies" });
  expect(request.mock.calls.filter(([, options]) => options?.method === "POST").map(([path]) => path)).toEqual([endpoint]);
});

test.each([false, true])("creates and uploads mixed document formats to one library (recovering from failed requests: %s)", async recover => {
  const user = userEvent.setup({ applyAccept: false });
  const files = [
    wordObject,
    { ...wordObject, id: "pdf", displayName: "Handbook.PDF", displayPath: "Handbook.PDF", contentType: "application/pdf" },
    { ...wordObject, id: "txt", displayName: "Contacts.txt", displayPath: "Contacts.txt", contentType: "text/plain" },
    { ...wordObject, id: "md", displayName: "Checklist.md", displayPath: "Checklist.md", contentType: "text/markdown" },
  ];
  const paths = files.map(item => item.displayPath);
  const index = files.map(item => ({ objectId: item.id, displayPath: item.displayPath, sourceVersion: item.sourceVersion, state: "pending" }));
  const importUrl = `${sourceUrl}/objects/import`;
  let creates = 0;
  let imports = 0;
  let created = false;
  let accepted = false;
  request.mockImplementation(async (path, options) => {
    if (path === "/api/upload-limits") return limits;
    if (path === endpoint && options?.method === "POST") {
      expect(JSON.parse(String(options.body))).toEqual({ name: "Policies", sourceType: "uploadedFile" });
      creates += 1;
      if (recover && creates === 1) throw new ApiError("unavailable", 503);
      created = true;
      return { source };
    }
    if (path === importUrl && options?.method === "POST") {
      expect(created).toBe(true);
      const body = options.body as FormData;
      expect(body.getAll("files").map(file => (file as File).name)).toEqual(paths);
      expect(body.getAll("displayPaths")).toEqual(paths);
      imports += 1;
      if (recover && imports === 1) throw new ApiError("material_processor_unavailable", 503);
      accepted = true;
      return { objects: index };
    }
    if (path === endpoint) return { sources: created ? [source] : [] };
    if (path === `${sourceUrl}/objects`) return { objects: accepted ? files : [] };
    if (path === `${sourceUrl}/objects/index`) return { objects: accepted ? index : [], nextCursor: null, processingSpecDigest: "spec" };
    if (path === `${sourceUrl}/grants`) return { grants: [] };
    if (path === `${sourceUrl}/audience`) return { revision: "a".repeat(64), groups: [], groupIds: [] };
    if (path === "/api/workspaces/one/groups") return { groups: [] };
    throw new Error(`Unexpected request ${path}`);
  });

  openCatalog();
  await user.click(await screen.findByRole("button", { name: "New library" }));
  const name = screen.getByRole("textbox", { name: "Library name" }) as HTMLInputElement;
  await user.type(name, "Policies");
  const picker = screen.getByLabelText("Files (optional)");
  await user.upload(picker, new File(["spreadsheet"], "Budget.xlsx"));
  expect(screen.getByText("Choose .doc, .docx, .pdf, .txt, or .md files.")).toBeTruthy();
  expect((screen.getByRole("button", { name: "Create and upload" }) as HTMLButtonElement).disabled).toBe(true);
  await user.upload(picker, paths.map(path => new File([path], path)));
  expect(within(screen.getByRole("list", { name: "Files to upload" })).getAllByRole("listitem").map(item => item.textContent)).toEqual(paths);
  await user.click(screen.getByRole("button", { name: "Create and upload" }));
  if (recover) {
    await screen.findByText("Unable to create the library. Try again.");
    expect(name.value).toBe("Policies");
    expect(within(screen.getByRole("list", { name: "Files to upload" })).getByText(wordPath)).toBeTruthy();
    expect(imports).toBe(0);
    await user.click(screen.getByRole("button", { name: "Create and upload" }));
    await screen.findByRole("heading", { name: "Policies" });
    await screen.findByText("Library created, but the upload failed.");
    expect(screen.getByText("Upload to Policies")).toBeTruthy();
    expect(within(screen.getByRole("list", { name: "Files to upload" })).getByText(wordPath)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Create and upload" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Retry upload" }));
  }
  await screen.findByRole("heading", { name: "Policies" });
  await screen.findByText("Upload accepted for 4 files. See their index status below.");
  expect(await screen.findAllByText("Queued")).toHaveLength(4);
  expect(screen.queryByRole("list", { name: "Files to upload" })).toBeNull();
  expect(request.mock.calls.filter(([, options]) => options?.method === "POST").map(([path]) => path)).toEqual(
    recover ? [endpoint, endpoint, importUrl, importUrl] : [endpoint, importUrl],
  );
});

test.each([false, true])("retains only outstanding shared files after a partial upload (new library: %s)", async create => {
  const user = userEvent.setup();
  const files = Array.from({ length: 51 }, (_, i) => new File([String(i)], `policy-${i}.txt`));
  const attempts: string[][] = [];
  let fail!: (reason: Error) => void;
  const pending = new Promise<never>((_, reject) => { fail = reject; });
  let creates = 0;
  let accessLevel = "write";
  request.mockImplementation(async (path, options) => {
    if (path === "/api/upload-limits") return limits;
    if (path === endpoint && options?.method === "POST") {
      creates += 1;
      return { source };
    }
    if (path === endpoint) return { sources: [{ ...source, accessLevel }] };
    if (path === `${sourceUrl}/objects`) return { objects: [] };
    if (path === `${sourceUrl}/objects/index`) return { objects: [], nextCursor: null, processingSpecDigest: "spec" };
    if (path === `${sourceUrl}/objects/import`) {
      const paths = (options?.body as FormData).getAll("displayPaths") as string[];
      attempts.push(paths);
      if (attempts.length === 2) return pending;
      return { objects: paths.map(displayPath => ({ ...wordEntry, displayPath, objectId: displayPath })) };
    }
    throw new Error(`Unexpected request ${path}`);
  });
  openCatalog(create ? "" : "&source=policies");
  await user.click(await screen.findByRole("button", { name: create ? "New library" : "Add files" }));
  if (create) await user.type(screen.getByRole("textbox", { name: "Library name" }), "Policies");
  const picker = screen.getByLabelText(create ? "Files (optional)" : "Choose files");
  const submit = () => screen.getByRole("button", { name: create ? "Create and upload" : "Upload files" });
  await user.upload(picker, files);
  submit().focus();
  await user.keyboard("{Enter}");
  await screen.findByText("50 / 51");
  expect((picker as HTMLInputElement).disabled).toBe(true);
  await act(async () => { fail(new ApiError("material_processor_unavailable", 503)); });
  const retry = await screen.findByRole("button", { name: "Retry upload" });
  expect(within(screen.getByRole("list", { name: "Files to upload" })).getAllByRole("listitem")
    .map(item => item.textContent)).toEqual(["policy-50.txt"]);
  expect(screen.getByText("50 / 51")).toBeTruthy();
  await user.click(retry);
  await screen.findByText("Upload accepted for 51 files. See their index status below.");
  expect(creates).toBe(create ? 1 : 0);
  expect(attempts).toEqual([files.slice(0, 50).map(file => file.name), ["policy-50.txt"], ["policy-50.txt"]]);
  accessLevel = "read";
  await user.click(screen.getByRole("button", { name: "Refresh status" }));
  await waitFor(() => expect(screen.queryByLabelText("Choose files")).toBeNull());
  accessLevel = "write";
  await user.click(screen.getByRole("button", { name: "Refresh status" }));
  await screen.findByLabelText("Choose files");
  expect(screen.queryByRole("list", { name: "Files to upload" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Retry upload" })).toBeNull();
});

test("shared file selection allows 1,000 files but blocks 1,001 before creating the library", async () => {
  request.mockResolvedValue({ sources: [] });
  const user = userEvent.setup();
  openCatalog();
  await user.click(await screen.findByRole("button", { name: "New library" }));
  await user.type(screen.getByRole("textbox", { name: "Library name" }), "Policies");
  const picker = screen.getByLabelText("Files (optional)");
  const files = Array.from({ length: 1001 }, (_, i) => new File([String(i)], `${i}.txt`));
  await user.upload(picker, files);
  expect(screen.getByRole("alert").textContent).toBe(i18n.t("space.importLimit"));
  const button = screen.getByRole("button", { name: "Create and upload" }) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
  await user.upload(picker, files.slice(0, 1000));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(button.disabled).toBe(false);
  expect(screen.getByText("999.txt")).toBeTruthy();
  expect(request.mock.calls.some(([, options]) => options?.method === "POST")).toBe(false);
});

test("an inaccessible source keeps its contents and management controls hidden", async () => {
  request.mockImplementation(async path => {
    if (path === endpoint) return { sources: [] };
    throw new ApiError("source_not_found", 404);
  });
  openCatalog("&source=policies", "member");
  await screen.findByText(/this library is unavailable/i);
  expect(screen.queryByRole("heading", { name: "Policies" })).toBeNull();
  expect(screen.queryByRole("button", { name: "New library" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Grant access" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Upload files" })).toBeNull();
});

test("grants one group access, retains a rejected Word selection, and reads the accepted versions across index pages", async () => {
  const user = userEvent.setup();
  const grantsUrl = `${sourceUrl}/grants`;
  const importUrl = `${sourceUrl}/objects/import`;
  const indexUrl = `${sourceUrl}/objects/index`;
  const appendix = { ...wordObject, id: "appendix", displayName: "Appendix.doc", displayPath: "Appendix.doc", contentType: "application/msword" };
  const appendixEntry = { objectId: appendix.id, displayPath: appendix.displayPath, sourceVersion: "1", state: "indexed" };
  let imports = 0;
  let currentVersionIndexed = false;
  request.mockImplementation(async (path, options) => {
    if (path === "/api/upload-limits") return limits;
    if (path === endpoint) return { sources: [{ ...source, status: "ready" }] };
    if (path === `${sourceUrl}/objects`) return { objects: imports < 2 ? [wordObject] : [{ ...wordObject, sourceVersion: "2" }, appendix] };
    if (path === "/api/workspaces/one/groups") return { groups: [{ id: "reader-group", name: "Policy readers" }, { id: "other-group", name: "Other" }] };
    if (path === grantsUrl && options?.method === "POST") {
      const grant = JSON.parse(String(options?.body));
      expect(grant).toEqual({ workspaceGroupId: "reader-group", accessLevel: "read" });
      return { grant: { id: "grant1", ...grant } };
    }
    if (path === grantsUrl) return { grants: [] };
    if (path === `${sourceUrl}/audience`) return { revision: "a".repeat(64), groups: [], groupIds: [] };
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

  const openUpload = screen.getByRole("button", { name: "Add files" });
  expect(openUpload.getAttribute("aria-expanded")).toBe("false");
  await user.click(openUpload);
  expect(openUpload.getAttribute("aria-expanded")).toBe("true");
  const picker = screen.getByLabelText("Choose files");
  await user.upload(picker, [new File(["docx"], wordPath), new File(["doc"], "Appendix.doc")]);
  const paths = screen.getByRole("list", { name: "Files to upload" });
  expect(within(paths).getByText("Replaces the current file").closest("li")?.textContent).toContain(wordPath);
  expect(screen.getByText("Upload to Policies")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Upload files" }));
  await screen.findByText("The document processor is unavailable. Try again later.");
  expect(within(paths).getAllByRole("listitem")).toHaveLength(2);

  await user.click(screen.getByRole("button", { name: "Retry upload" }));
  await screen.findByText("Upload accepted for 2 files. See their index status below.");
  expect(screen.getByRole("heading", { name: "Library files" })).toBeTruthy();
  expect(screen.queryByText("Available to select in Agent")).toBeNull();
  expect(screen.queryByRole("list", { name: "Files to upload" })).toBeNull();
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
    if (path === `${sourceUrl}/objects/index/retry` && options?.method === "POST") {
      retried = true;
      return { acceptedIds: ["doc"], failedIds: [] };
    }
    throw new Error(`Unexpected request ${path}`);
  });

  openCatalog("&source=policies", "member");
  await screen.findByText("The document processor could not convert this Word file.");
  expect(screen.queryByRole("region", { name: "Group access" })).toBeNull();
  expect(request.mock.calls.some(([path]) => path.endsWith("/grants") || path.endsWith("/groups"))).toBe(false);
  expect(screen.queryByRole("button", { name: "Library actions" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Reindex" })).toBeNull();
  await user.click(screen.getByRole("checkbox", { name: "Select Policy.docx" }));
  if (accessLevel === "read") {
    expect(screen.queryByRole("button", { name: "Add files" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reindex" })).toBeNull();
    revoked = true;
    await user.click(screen.getByRole("button", { name: "Refresh status" }));
    await screen.findByText(/this library is unavailable/i);
    expect(screen.queryByRole("link", { name: wordPath })).toBeNull();
  } else {
    expect(screen.getByRole("button", { name: "Add files" })).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Reindex" }));
    await screen.findByText("Queued");
    expect(screen.queryByRole("button", { name: "Reindex" })).toBeNull();
  }
});

test("Reindex only submits eligible selected versions, checks the receipt and retains failed files", async () => {
  const user = userEvent.setup();
  const states = ["unindexed", "failed", "indexed", "running", "pending", "unindexed", "unindexed"];
  const files = states.map((_, i) => ({ ...wordObject, id: String(i), displayPath: i + ".docx", sha256: i === 5 ? "" : wordObject.sha256 }));
  const attempts: unknown[] = [];
  const gate = Promise.withResolvers<void>();
  request.mockImplementation(async (path, options) => {
    if (path === endpoint) return { sources: [{ ...source, accessLevel: "write", status: "ready" }] };
    if (path === sourceUrl + "/objects") return { objects: files };
    if (path === sourceUrl + "/objects/index") return { processingSpecDigest: "current", nextCursor: null,
      objects: files.map((item, i) => ({ ...wordEntry, objectId: item.id, state: states[i], sourceVersion: i === 6 ? "stale" : "1" })) };
    if (path !== sourceUrl + "/objects/index/retry" || options?.method !== "POST") throw new Error(path);
    attempts.push(JSON.parse(String(options.body)));
    if (attempts.length === 1) {
      await gate.promise;
      states[0] = "pending";
      return { acceptedIds: ["0"], failedIds: ["1"] };
    }
    if (attempts.length === 2) return { acceptedIds: ["unexpected"], failedIds: [] };
    states[1] = "pending";
    return { acceptedIds: ["1"], failedIds: [] };
  });
  openCatalog("&source=policies", "member");
  const selectAll = await screen.findByRole("checkbox", { name: "Select all listed items" });
  expect(screen.queryByRole("button", { name: /index/i })).toBeNull();
  await user.click(screen.getByRole("checkbox", { name: "Select 2.docx" }));
  expect(screen.queryByRole("button", { name: "Reindex" })).toBeNull();
  await user.click(selectAll);
  const button = screen.getByRole<HTMLButtonElement>("button", { name: "Reindex" });
  button.focus();
  await user.keyboard("{Enter}");
  expect(button.disabled).toBe(true);
  expect(attempts).toEqual([{ processingSpecDigest: "current", objects: [{ id: "0", sourceVersion: "1" }, { id: "1", sourceVersion: "1" }] }]);
  await act(async () => gate.resolve());
  expect(screen.getByRole("alert").textContent).toContain("Failed: 1");
  expect(screen.getByText("1 item selected")).toBeTruthy();
  await user.click(await screen.findByRole("button", { name: "Reindex" }));
  await screen.findByText("Could not start indexing. Try again.");
  expect(screen.getByRole("checkbox", { name: "Select 1.docx", checked: true })).toBeTruthy();
  await user.click(await screen.findByRole("button", { name: "Reindex" }));
  await waitFor(() => expect(screen.queryByRole("group", { name: "Selected file actions" })).toBeNull());
  expect(attempts.slice(1)).toEqual(Array(2).fill({ processingSpecDigest: "current", objects: [{ id: "1", sourceVersion: "1" }] }));
});

test("renames a library and moves it to Recently deleted only after confirmation and acknowledgement", async () => {
  const user = userEvent.setup();
  let library = { ...source };
  let deleteAttempts = 0;
  request.mockImplementation(async (path, options) => {
    if (path === sourceUrl && options?.method === "PATCH") {
      expect(JSON.parse(String(options.body))).toEqual({ name: "Policies 2027" });
      library = { ...library, name: "Policies 2027" };
      return { source: library };
    }
    if (path === sourceUrl && options?.method === "DELETE") {
      deleteAttempts += 1;
      if (deleteAttempts === 1) throw new ApiError("unavailable", 503);
      return { ok: true };
    }
    if (path === endpoint) return { sources: deleteAttempts < 2 ? [library] : [] };
    if (path === `${sourceUrl}/objects`) return { objects: [] };
    if (path === `${sourceUrl}/objects/index`) return { objects: [], nextCursor: null, processingSpecDigest: "spec" };
    if (path === `${sourceUrl}/grants`) return { grants: [] };
    if (path === `${sourceUrl}/audience`) return { revision: "a".repeat(64), groups: [], groupIds: [] };
    if (path === "/api/workspaces/one/groups") return { groups: [] };
    throw new Error(`Unexpected request ${path}`);
  });

  openCatalog("&source=policies");
  const actions = await screen.findByRole("button", { name: "Library actions" });
  async function choose(name: string) {
    actions.focus();
    await user.keyboard("{Enter}");
    await user.click(await screen.findByRole("menuitem", { name }));
    return screen.findByRole("dialog");
  }
  const rename = await choose("Rename library");
  const name = within(rename).getByRole("textbox", { name: "Library name" }) as HTMLInputElement;
  expect(name.value).toBe("Policies");
  await user.clear(name);
  await user.type(name, "Policies 2027");
  await user.click(within(rename).getByRole("button", { name: "Save changes" }));
  await screen.findByRole("heading", { name: "Policies 2027" });
  await waitFor(() => expect(document.activeElement).toBe(actions));

  const cancelled = await choose("Move to Recently deleted");
  await user.click(within(cancelled).getByRole("button", { name: "Cancel" }));
  expect(deleteAttempts).toBe(0);
  await waitFor(() => expect(document.activeElement).toBe(actions));
  const confirmation = await choose("Move to Recently deleted");
  expect(within(confirmation).getByRole("heading", { name: "Move Policies 2027 to Recently deleted?" })).toBeTruthy();
  expect(within(confirmation).getByText(/Past answers stay.*links to originals.*30 days/)).toBeTruthy();
  const confirm = within(confirmation).getByRole("button", { name: "Confirm" });
  await user.click(confirm);
  await within(confirmation).findByRole("alert");
  await user.click(confirm);
  const notice = await screen.findByText("Policies 2027 moved to Recently deleted.");
  expect(within(notice).getByRole("link", { name: "View Recently deleted" }).getAttribute("href")).toBe("/w/one/settings/archive?view=deleted");
  expect(screen.queryByRole("dialog")).toBeNull();
  await screen.findByText("No shared libraries yet.");
});

function openAccess(role: string, grantEveryone = false, initialGroups = [{ id: "staff", name: "Staff" }, { id: "students", name: "Students" }]) {
  const groups = initialGroups;
  let revision = "a".repeat(64);
  let groupIds: string[] = [];
  const writes: unknown[] = [];
  let stale = false;
  request.mockImplementation(async (path, options) => {
    if (path === endpoint) return { sources: [{ ...source, status: "ready" }] };
    if (path === `${sourceUrl}/objects`) return { objects: [] };
    if (path === `${sourceUrl}/objects/index`) return { objects: [], nextCursor: null, processingSpecDigest: "spec" };
    if (path === "/api/workspaces/one/groups") return { groups: [{ id: "all", name: "Everyone" }, ...groups] };
    if (path === `${sourceUrl}/grants`) return {
      grants: grantEveryone ? [{ id: "g1", workspaceGroupId: "all", accessLevel: "read" }] : [],
    };
    if (path === `${sourceUrl}/grants/g1` && options?.method === "DELETE") {
      grantEveryone = false;
      revision = "b".repeat(64);
      return { ok: true };
    }
    if (path === `${sourceUrl}/audience`) {
      if (options?.method === "PUT") {
        const body = JSON.parse(String(options.body));
        writes.push(body);
        if (stale || body.revision !== revision) throw new ApiError("source_audience_changed", 409);
        groupIds = body.groupIds;
        revision = "c".repeat(64);
      }
      return { revision, groups, groupIds };
    }
    throw new Error(`Unexpected request ${path}`);
  });
  openCatalog("&source=policies", role);
  return { writes, change: () => { stale = true; groupIds = ["staff"]; } };
}

test("restrictions require an automatic group and cannot be saved with no choices", async () => {
  const user = userEvent.setup();
  const { writes } = openAccess("owner", false, []);
  await user.click(await screen.findByRole("checkbox", { name: "Restrict access" }));
  await screen.findByText(/Set up automatic groups/);
  expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
  await user.click(screen.getByRole("checkbox", { name: "Restrict access" }));
  expect(writes).toHaveLength(0);
});

test("owner limits access to multiple groups only after explicitly resolving existing grants", async () => {
  const user = userEvent.setup();
  const { writes } = openAccess("owner", true);
  const enable = await screen.findByRole("checkbox", { name: "Restrict access", checked: false });
  enable.focus();
  await user.keyboard("[Space]");
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Save changes" }).disabled).toBe(true);
  await user.click(screen.getByRole("checkbox", { name: "Students" }));
  await user.click(screen.getByRole("checkbox", { name: "Staff" }));
  expect(screen.getByRole("alert").textContent).toContain("Everyone");
  const save = () => screen.getByRole<HTMLButtonElement>("button", { name: "Save changes" });
  expect(save().disabled).toBe(true);
  expect(request.mock.calls.some(([, options]) => options?.method)).toBe(false);
  await user.click(screen.getByRole("button", { name: "Revoke access for Everyone" }));
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(save().disabled).toBe(false));
  await user.click(save());
  await screen.findByText("Access restrictions saved.");
  expect(writes).toEqual([{ revision: "b".repeat(64), groupIds: ["students", "staff"] }]);
  expect(screen.queryByRole("option", { name: "Everyone" })).toBeNull();
  await user.click(screen.getByRole("checkbox", { name: "Restrict access" }));
  expect(screen.queryByRole("option", { name: "Everyone" })).toBeNull();
  await user.click(save());
  await screen.findByRole("option", { name: "Everyone" });
  expect(writes[1]).toEqual({ revision: "c".repeat(64), groupIds: [] });
});

test("admins can reload a conflicting change without retrying a stale draft", async () => {
  const user = userEvent.setup();
  const { writes, change } = openAccess("admin");
  await user.click(await screen.findByRole("checkbox", { name: "Restrict access" }));
  await user.click(screen.getByRole("checkbox", { name: "Students" }));
  change();
  await user.click(screen.getByRole("button", { name: "Save changes" }));
  expect((await screen.findByRole("alert")).textContent).toContain("Access settings have changed");
  await user.click(screen.getByRole("button", { name: "Reload" }));
  await screen.findByRole("checkbox", { name: "Staff", checked: true });
  expect(screen.getByRole("checkbox", { name: "Students", checked: false })).toBeTruthy();
  expect(writes).toHaveLength(1);
});

test("a controller changes and revokes a workspace group grant", async () => {
  const user = userEvent.setup();
  const grant = { id: "grant1", workspaceGroupId: "editors", accessLevel: "read" };
  const editUrl = `${sourceUrl}/grants/${grant.id}`;
  let revoked = false;
  request.mockImplementation(async (path, options) => {
    if (path === editUrl && options?.method === "PATCH") {
      expect(JSON.parse(String(options.body))).toEqual({ accessLevel: "write" });
      return { grant: { ...grant, accessLevel: "write" } };
    }
    if (path === editUrl && options?.method === "DELETE") {
      revoked = true;
      return { ok: true };
    }
    if (path === endpoint) return { sources: [{ ...source, accessLevel: revoked ? "write" : "control" }] };
    if (path === `${sourceUrl}/objects`) return { objects: [] };
    if (path === `${sourceUrl}/objects/index`) return { objects: [], nextCursor: null, processingSpecDigest: "spec" };
    if (path === `${sourceUrl}/grants`) return { grants: [grant] };
    if (path === "/api/workspaces/one/groups") return { groups: [{ id: "editors", name: "Editors" }] };
    throw new Error(`Unexpected request ${path}`);
  });

  openCatalog("&source=policies", "member");
  await user.click(await screen.findByRole("button", { name: "Edit access for Editors" }));
  expect(screen.queryByRole("checkbox", { name: "Restrict access" })).toBeNull();
  expect(request.mock.calls.some(([path]) => path.endsWith("/audience"))).toBe(false);
  const edit = screen.getByRole("dialog", { name: "Edit access for Editors" });
  await user.selectOptions(within(edit).getByLabelText("Access"), "write");
  await user.click(within(edit).getByRole("button", { name: "Save changes" }));
  await screen.findByText("Group access updated.");
  const row = within(screen.getByRole("region", { name: "Group access" })).getByRole("listitem");
  expect(within(row).getByText("Can edit")).toBeTruthy();
  await user.click(within(row).getByRole("button", { name: "Revoke access for Editors" }));
  const confirmation = screen.getByRole("dialog", { name: "Revoke access for Editors" });
  expect(within(confirmation).getByText(/another group/)).toBeTruthy();
  await user.click(within(confirmation).getByRole("button", { name: "Confirm" }));
  await waitFor(() => expect(screen.queryByRole("region", { name: "Group access" })).toBeNull());
  expect(screen.queryByRole("button", { name: "Library actions" })).toBeNull();
  expect(screen.getByRole("button", { name: "Add files" })).toBeTruthy();
});

test("active indexing refreshes without overlapping requests and stops reading after leaving the source", async () => {
  vi.useFakeTimers();
  const indexUrl = `${sourceUrl}/objects/index`;
  let indexSignal: AbortSignal | null | undefined;
  let indexReads = 0;
  let releaseIndex!: () => void;
  const initialIndex = new Promise<void>(resolve => { releaseIndex = resolve; });
  request.mockImplementation(async (path, options) => {
    if (path === endpoint) return { sources: [{ ...source, status: "ready", accessLevel: "read" }] };
    if (path === `${sourceUrl}/objects`) return { objects: [wordObject] };
    if (path === indexUrl) {
      indexReads += 1;
      if (indexReads === 1) {
        await initialIndex;
        return { objects: [{ ...wordEntry, state: "running" }], nextCursor: null, processingSpecDigest: "spec" };
      }
      indexSignal = options?.signal;
      return new Promise((_resolve, reject) => indexSignal?.addEventListener("abort", () => reject(indexSignal?.reason), { once: true }));
    }
    throw new Error(`Unexpected request ${path}`);
  });
  const catalog = openCatalog("&source=policies", "member");
  await act(async () => { releaseIndex(); });
  expect(screen.getByText("Indexing")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  expect(indexReads).toBe(2);
  expect(indexSignal?.aborted).toBe(false);
  catalog.unmount();
  expect(indexSignal?.aborted).toBe(true);
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  expect(indexReads).toBe(2);
});
