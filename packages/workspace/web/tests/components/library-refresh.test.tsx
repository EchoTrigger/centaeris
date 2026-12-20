// @vitest-environment jsdom
import { createHash, webcrypto } from "node:crypto";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { apiJson } from "../../src/api";
import { i18n } from "../../src/i18n";
import LibraryPage from "../../src/routes/LibraryRoute";

vi.mock("../../src/api", async original => ({ ...await original<typeof import("../../src/api")>(), apiJson: vi.fn() }));
vi.mock("react-router", async original => ({ ...await original<typeof import("react-router")>(),
  useRouteLoaderData: (id: string) => id === "authenticated" ? { user: { id: "user" } } : { workspace: { id: "one", name: "Research", role: "owner" } },
}));
const file = { id: "report", displayName: "Report.pdf", objectKind: "file", contentType: "application/pdf", status: "ready", sizeBytes: 1200, updatedAt: "2026-11-12T00:00:00Z" };
beforeEach(async () => { await i18n.changeLanguage("en"); });
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.unstubAllGlobals(); });

const limits = { fileMaxBytes: 67108864, bodyMaxBytes: 134217728 };
const inputs = (count: number) => Array.from({ length: count }, (_, index) => new File(["x"], `file-${index}.txt`));

test.each(["x", "y"])("renamed and deduplicated library uploads require matching bytes (%s)", async returned => {
  vi.stubGlobal("crypto", webcrypto);
  const sha256 = "sha256:" + createHash("sha256").update(returned).digest("hex");
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (path === "/api/upload-limits") return limits;
    if (options.method === "POST") return { objects: [{ id: "first", displayName: "file-0(1).txt", sizeBytes: 1, sha256 }] };
    return { objects: [] };
  });
  render(<MemoryRouter initialEntries={["/w/one/library?upload=1"]}><LibraryPage embedded /></MemoryRouter>);
  const files = inputs(2).map(file => Object.assign(file, { arrayBuffer: async () => new TextEncoder().encode("x").buffer }));
  fireEvent.change(screen.getByLabelText("Choose files"), { target: { files } });
  fireEvent.click(screen.getByRole("button", { name: "Upload 2 files" }));
  if (returned === "x") await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  else expect(await screen.findByRole("button", { name: "Retry" })).toBeTruthy();
});

test("library multi-select keeps acknowledged batches and retries only unfinished files", async () => {
  const batches: string[][] = [];
  let rejectLast: (() => void) | undefined;
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (path === "/api/upload-limits") return limits;
    if (path !== "/api/library") throw new Error(`Unexpected library request: ${path}`);
    if (options.method !== "POST") return { objects: [] };
    const names = ((options.body as FormData).getAll("files") as File[]).map(file => file.name);
    batches.push(names);
    if (batches.length === 2) await new Promise((_, reject) => { rejectLast = () => reject(new Error("offline")); });
    return { objects: names.map(displayName => ({ id: displayName, displayName, sizeBytes: 1 })) };
  });
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={["/w/one/library?upload=1"]}><LibraryPage embedded /></MemoryRouter>);
  const files = inputs(51);
  await user.upload(screen.getByLabelText("Choose files"), files);
  await user.click(screen.getByRole("button", { name: "Upload 51 files" }));
  await screen.findByText("50 / 51");
  expect(screen.getByRole("button", { name: "Uploading" })).toHaveProperty("disabled", true);
  await act(async () => rejectLast?.());
  expect((await screen.findByRole("alert")).textContent).toBe("Upload failed.");
  expect(screen.queryByText("file-0.txt")).toBeNull();
  expect(screen.getByText("file-50.txt")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(batches).toEqual([files.slice(0, 50).map(file => file.name), ["file-50.txt"], ["file-50.txt"]]);
});

test("library drop limit and navigation abort prevent sending more batches", async () => {
  let uploads = 0;
  let signal: AbortSignal | null | undefined;
  let release: (() => void) | undefined;
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (path === "/api/upload-limits") return limits;
    if (options.method !== "POST") return { objects: [] };
    uploads++;
    signal = options.signal;
    await new Promise<void>(resolve => { release = resolve; });
    return { objects: inputs(50).map(file => ({ id: file.name, displayName: file.name, sizeBytes: 1 })) };
  });
  const { unmount } = render(<MemoryRouter initialEntries={["/w/one/library?upload=1"]}><LibraryPage embedded /></MemoryRouter>);
  const drop = screen.getByRole("button", { name: /Drag one or more files here/ });
  fireEvent.drop(drop, { dataTransfer: { files: inputs(1001) } });
  expect(screen.getByRole("alert").textContent).toContain("1000");
  fireEvent.drop(drop, { dataTransfer: { files: inputs(51) } });
  fireEvent.click(screen.getByRole("button", { name: "Upload 51 files" }));
  await waitFor(() => expect(uploads).toBe(1));
  unmount();
  expect(signal?.aborted).toBe(true);
  await act(async () => release?.());
  expect(uploads).toBe(1);
});

test("creating a folder keeps existing files visible during the directory refresh", async () => {
  let refreshing = false;
  let release: (() => void) | undefined;
  vi.mocked(apiJson).mockImplementation(async (path, options = {}) => {
    if (path === "/api/library/folders" && options.method === "POST") {
      expect(JSON.parse(String(options.body))).toEqual({ displayName: "New folder", parentFolderId: "" });
      refreshing = true;
      return { object: { id: "new-folder", objectKind: "folder", displayName: "New folder" } };
    }
    if (path === "/api/library") return refreshing ? new Promise(resolve => { release = () => resolve({ objects: [file] }); }) : { objects: [file] };
    throw new Error(`Unexpected library request: ${path}`);
  });
  const user = userEvent.setup();
  render(<MemoryRouter initialEntries={["/w/one/library"]}><LibraryPage embedded /></MemoryRouter>);
  await screen.findByRole("cell", { name: "Report.pdf" });
  await user.click(screen.getByRole("button", { name: "New", exact: true }));
  await user.click(await screen.findByRole("menuitem", { name: "Folder", exact: true }));
  await user.type(screen.getByPlaceholderText("Folder name"), "New folder");
  await user.click(screen.getByRole("button", { name: "Create", exact: true }));
  await waitFor(() => expect(release).toBeTypeOf("function"));
  expect(screen.getByRole("cell", { name: "Report.pdf" })).toBeTruthy();
  await act(async () => { release?.(); });
  expect(screen.getByRole("cell", { name: "Report.pdf" })).toBeTruthy();
});
