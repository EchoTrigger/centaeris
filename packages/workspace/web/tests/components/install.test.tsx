// @vitest-environment jsdom
import { FrontendProvider } from "@centaeris/ui/provider";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { RouterProvider } from "react-router";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { clearCsrfToken, configureApi } from "../../src/api";
import { i18n } from "../../src/i18n";
import { createRouter } from "../../src/router";

let router: ReturnType<typeof createRouter>;
let pending: boolean;
let posts: RequestInit[];
const submit = vi.fn<() => Response>();

beforeEach(async () => {
  await i18n.changeLanguage("en");
  clearCsrfToken();
  configureApi({ apiBaseUrl: window.location.origin });
  pending = true;
  posts = [];
  vi.stubGlobal("fetch", async (url: string, options: RequestInit) => {
    switch (new URL(url).pathname) {
      case "/api/me":
      case "/api/workspaces":
        return Response.json({ error: "installation_required" }, { status: 403 });
      case "/api/install/status":
        return Response.json({ pending });
      case "/api/csrf":
        return Response.json({ csrfToken: "csrf" });
      case "/api/install":
        posts.push(options);
        return submit();
      default:
        return Response.json({ providers: [] });
    }
  });
});

afterEach(() => {
  router.dispose();
  cleanup();
  vi.unstubAllGlobals();
});

function open(path: string) {
  window.history.replaceState(null, "", path);
  router = createRouter();
  render(<FrontendProvider><RouterProvider router={router} /></FrontendProvider>);
}

async function fill(confirmation = "Example password for tests") {
  const button = await screen.findByRole("button", { name: "Create administrator and workspace" });
  const fields = Array.from(document.querySelectorAll("form input"));
  expect(fields.map(input => input.getAttribute("name"))).toEqual(["email", "password", "confirmation"]);
  for (const [i, value] of ["name@example.test", "Example password for tests", confirmation].entries()) {
    fireEvent.change(fields[i], { target: { value } });
  }
  fireEvent.click(button);
  return fields as HTMLInputElement[];
}

test("pending root opens setup and submits only the expected fields with CSRF before normal login", async () => {
  open("/");
  submit.mockImplementationOnce(() => {
    pending = false;
    return Response.json({ pending });
  });
  await fill();
  await waitFor(() => expect(window.location.pathname).toBe("/login"));
  expect(posts).toHaveLength(1);
  expect(posts[0]).toMatchObject({ method: "POST", cache: "no-store", redirect: "error", mode: "same-origin" });
  expect(new Headers(posts[0].headers).get("X-CSRFToken")).toBe("csrf");
  expect(JSON.parse(String(posts[0].body))).toEqual({ email: "name@example.test", password: "Example password for tests" });
  expect(window.location.search).toBe("");
});

test("pending login validates confirmation and retains input without echoing the server error", async () => {
  open("/login");
  await fill("different");
  expect(posts).toHaveLength(0);
  expect((await screen.findByRole("alert")).textContent).toMatch(/do not match/);
  submit.mockImplementationOnce(() => Response.json({ error: "private-error" }, { status: 400 }));
  const fields = await fill();
  expect((await screen.findByRole("alert")).textContent).toMatch(/Setup failed/);
  expect(document.body.textContent).not.toContain("private-error");
  expect(fields.map(input => input.value)).toEqual(["name@example.test", "Example password for tests", "Example password for tests"]);
  expect(window.location.pathname).toBe("/install");
});

test("a completed installation closes the form even after a lost response", async () => {
  open("/install");
  submit.mockImplementationOnce(() => {
    pending = false;
    throw new Error("disconnected");
  });
  await fill();
  await waitFor(() => expect(window.location.pathname).toBe("/login"));
  await router.navigate("/install");
  expect(router.state.location.pathname).toBe("/login");
  expect(posts).toHaveLength(1);
});

test("a remote API cannot receive an installation secret", async () => {
  configureApi({ apiBaseUrl: "https://external.example" });
  open("/install");
  await screen.findByRole("alert");
  expect(document.querySelector("form")).toBeNull();
  expect(posts).toHaveLength(0);
});

test("a rate limited setup shows a retry message without logging in", async () => {
  open("/install");
  submit.mockImplementationOnce(() => Response.json({ error: "installation_rate_limited" }, { status: 429 }));
  await fill();
  expect((await screen.findByRole("alert")).textContent).toMatch(/Too many attempts/);
  expect(window.location.pathname).toBe("/install");
});

test("password focus shows requirements and local failures stay beside their fields", async () => {
  open("/install");
  const password = await screen.findByLabelText("Password");
  expect(screen.queryByText(/common password/)).toBeNull();
  fireEvent.focus(password);
  expect(screen.getByText(/common password/)).toBeTruthy();
  fireEvent.change(password, { target: { value: "123" } });
  fireEvent.click(screen.getByRole("button", { name: "Create administrator and workspace" }));
  expect(posts).toHaveLength(0);
  expect(screen.getAllByRole("alert").map(node => node.textContent)).toEqual([
    "Enter a valid email address.", expect.stringMatching(/×At least 15 characters×Cannot contain only numbers/), expect.stringMatching(/do not match/),
  ]);
  expect(document.activeElement).toBe(screen.getByLabelText("Administrator email"));
});

test("Django errors are localized and focus the password without exposing unknown details", async () => {
  open("/install");
  submit.mockImplementationOnce(() => Response.json({
    error: "installation_invalid", issues: ["password_too_similar", "password_too_common", "private-error"],
  }, { status: 400 }));
  const fields = await fill();
  await screen.findByRole("alert");
  expect(screen.getByText(/too similar/).textContent).toMatch(/^×/);
  expect(screen.getByText(/common password/)).toBeTruthy();
  expect(document.activeElement).toBe(fields[1]);
  expect(document.body.textContent).not.toContain("private-error");
});

test("only submission checks server rules and editing clears stale results", async () => {
  open("/install");
  const password = await screen.findByLabelText("Password");
  const marks = () => Array.from(document.querySelectorAll("#password-help i"), node => node.textContent).join("");
  fireEvent.focus(password);
  fireEvent.change(password, { target: { value: "123" } });
  expect(marks()).toBe("····");
  fireEvent.change(password, { target: { value: "123456789012345" } });
  expect(marks()).toBe("✓···");
  fireEvent.change(password, { target: { value: "Example password for tests" } });
  expect(marks()).toBe("✓✓··");
  expect(posts).toHaveLength(0);
  submit.mockImplementationOnce(() => Response.json({
    error: "installation_invalid", issues: ["password_too_similar"],
  }, { status: 400 }));
  await fill();
  await screen.findByRole("alert");
  expect(marks()).toBe("✓✓×✓");
  fireEvent.change(password, { target: { value: "Updated password for tests" } });
  expect(marks()).toBe("✓✓··");
  expect(posts).toHaveLength(1);
});
