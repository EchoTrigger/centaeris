import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { matchRoutes } from "react-router";
import { ApiError, button, deferred, environment, nodes, renderer, subjectLoader } from "./componentHarness.mjs";
import { createJsxSubjectLoader } from "./jsxSubject.mjs";

const load = subjectLoader();
const { default: EnvironmentSettings } = await import(await load(fileURLToPath(new URL("../../src/routes/EnvironmentSettings.jsx", import.meta.url))));
const toggle = tree => nodes(tree, node => node.props.role === "switch")[0];
const saveButton = tree => nodes(tree, node => node.type === "button" && node.props.type === "submit")[0];
const submit = subject => nodes(subject.tree, node => node.type === "form")[0].props.onSubmit({ preventDefault() {} });
const alert = tree => nodes(tree, node => node.props.role === "alert");
const status = tree => nodes(tree, node => node.props.role === "status");
const policy = (changes = {}) => ({ network: "disabled", sandboxStatus: "available", revision: 1, ...changes });
const enableInternet = async subject => {
  toggle(subject.tree).props.onChange({ target: { checked: true } });
  await subject.settle();
};

test("workspace environment settings URL resolves to the settings page", async () => {
  const module = source => `data:text/javascript;base64,${Buffer.from(source).toString("base64")}`;
  const overrides = new Map([
    ["react-router", module(`export * from ${JSON.stringify(import.meta.resolve("react-router"))}; export const createBrowserRouter=routes=>routes;`)],
    ["./api", new URL("../../src/api.ts", import.meta.url).href],
    ["./components/SessionExpiredDialog", module("export const SessionExpiredDialog=()=>null;")],
    ["./routes/InstallRoute", module("export default function InstallRoute(){} export const installLoader=()=>null, loginLoader=()=>null;")],
    ["./routes/providerLogin", module("export const providerLoginLoader=()=>null;")],
    ["./routes/PasswordResetRoute", module("export const ForgotPasswordRoute=()=>null, ResetPasswordRoute=()=>null;")],
  ]);
  for (const name of ["LibraryObjectRoute", "LibraryRoute", "ExtensionsRoute", "LoginRoute", "InvitationActivationRoute", "SettingsRoute", "WorkspaceChooserRoute", "WorkspaceHomeRoute", "TrashSessionRoute"]) {
    overrides.set(`./routes/${name}`, module(`export default function ${name}(){return null}`));
  }
  overrides.set("./work/WorkPrototypeRoute", module("export default function WorkPrototypeRoute(){return null}"));
  const { createRouter } = await import(await createJsxSubjectLoader(overrides)(fileURLToPath(new URL("../../src/router.tsx", import.meta.url))));
  const matches = matchRoutes(createRouter(), "/w/workspace/settings/environment");
  assert.ok(matches, "settings page must be reachable");
  assert.equal(matches.at(-1).route.Component.name, "SettingsRoute");
});

test("only internet access is editable and saves on explicit submit", async () => {
  const save = deferred();
  const writes = [];
  let stored = policy();
  const env = environment({ request: async (url, options) => {
    assert.equal(url, "/api/workspaces/workspace/environment-settings");
    if (options?.method === "PATCH") {
      const payload = JSON.parse(options.body);
      writes.push(payload);
      await save.promise;
      stored = { ...stored, ...payload, revision: stored.revision + 1 };
    }
    return { ...stored };
  } });
  const subject = renderer(EnvironmentSettings, { workspace: { id: "workspace" } }, env);
  await subject.settle();
  assert.deepEqual(nodes(subject.tree, node => node.type === "input"), [toggle(subject.tree)]);
  assert.equal(status(subject.tree).length, 0);
  assert.equal(toggle(subject.tree).props.checked, false);
  await enableInternet(subject);
  assert.deepEqual(writes, [], "changing the switch does not save");
  const pending = submit(subject);
  await subject.settle();
  assert.equal(toggle(subject.tree).props.disabled, true);
  assert.equal(saveButton(subject.tree).props.disabled, true);
  assert.deepEqual(writes, [{ network: "publicInternet" }]);
  assert.equal(status(subject.tree).length, 0, "a pending write is not a saved setting");
  save.resolve(); await pending; await subject.settle();
  assert.equal(toggle(subject.tree).props.checked, true);
  assert.equal(toggle(subject.tree).props.disabled, false);
  assert.equal(status(subject.tree)[0].props.children, "environmentSettings.saved");
  subject.unmount();

  const remounted = renderer(EnvironmentSettings, { workspace: { id: "workspace" } }, env);
  await remounted.settle();
  assert.equal(toggle(remounted.tree).props.checked, true);
  assert.equal(status(remounted.tree).length, 0);
  remounted.unmount();
});

test("sandbox status is read-only and never blocks the network setting", async () => {
  for (const sandboxStatus of ["available", "unavailable", "unknown"]) {
    const env = environment({ request: async () => policy({ sandboxStatus }) });
    const subject = renderer(EnvironmentSettings, { workspace: { id: "workspace" } }, env);
    await subject.settle();
    assert.equal(nodes(subject.tree, node => node.props.children === "environmentSettings.sandboxStatus").length, 1);
    assert.equal(nodes(subject.tree, node => node.props.children === `environmentSettings.${sandboxStatus}`).length, 1);
    assert.equal(toggle(subject.tree).props.disabled, false);
    assert.equal(saveButton(subject.tree).props.disabled, false);
    subject.unmount();
  }
});

test("old, unknown and invalid response fields are rejected without editable defaults", async () => {
  for (const value of [
    { network: "disabled" }, policy({ unknown: true }), policy({ network: "private" }),
    policy({ sandboxStatus: null }), policy({ sandboxStatus: "running" }), policy({ cpuMilli: 2000 }),
    policy({ memoryBytes: 1024 }), policy({ workspaceBytes: 1024 }),
    policy({ revision: 0 }), policy({ revision: "1" }),
  ]) {
    const subject = renderer(EnvironmentSettings, { workspace: { id: "workspace" } }, environment({ request: async () => value }));
    await subject.settle();
    assert.equal(alert(subject.tree)[0].props.children, "environmentSettings.loadError");
    assert.equal(toggle(subject.tree).props.disabled, true);
    assert.equal(saveButton(subject.tree).props.disabled, true);
    assert.equal(status(subject.tree).length, 0);
    subject.unmount();
  }
});

test("permission failures keep the form disabled and allow an authoritative retry", async () => {
  let reads = 0;
  const env = environment({ request: async () => {
    if (++reads === 1) throw new ApiError("forbidden", 403);
    return policy();
  } });
  const subject = renderer(EnvironmentSettings, { workspace: { id: "workspace" } }, env);
  await subject.settle();
  assert.equal(alert(subject.tree)[0].props.children, "environmentSettings.loadError");
  assert.equal(saveButton(subject.tree).props.disabled, true);
  assert.equal(status(subject.tree).length, 0);
  await button(subject.tree, "environmentSettings.retry").props.onClick(); await subject.settle();
  assert.equal(saveButton(subject.tree).props.disabled, false);
  assert.equal(alert(subject.tree).length, 0);
  subject.unmount();
});

test("a rejected update reloads stored settings and never reports a successful save", async () => {
  const env = environment({ request: async (_url, options) => {
    if (options?.method === "PATCH") throw new ApiError("forbidden", 403);
    return policy();
  } });
  const subject = renderer(EnvironmentSettings, { workspace: { id: "workspace" } }, env);
  await subject.settle();
  await enableInternet(subject);
  await submit(subject); await subject.settle();
  assert.equal(toggle(subject.tree).props.checked, false);
  assert.equal(saveButton(subject.tree).props.disabled, false);
  assert.equal(alert(subject.tree)[0].props.children, "environmentSettings.saveUnconfirmed");
  assert.equal(status(subject.tree).length, 0);
  subject.unmount();
});

test("a lost save response reloads committed network settings without claiming success", async () => {
  let stored = policy();
  let reads = 0;
  const env = environment({ request: async (_url, options) => {
    if (options?.method === "PATCH") {
      stored = { ...stored, ...JSON.parse(options.body), revision: stored.revision + 1 };
      throw new Error("response lost");
    }
    reads++;
    return { ...stored };
  } });
  const subject = renderer(EnvironmentSettings, { workspace: { id: "workspace" } }, env);
  await subject.settle();
  await enableInternet(subject);
  await submit(subject); await subject.settle();
  assert.equal(reads, 2);
  assert.equal(toggle(subject.tree).props.checked, true);
  assert.equal(toggle(subject.tree).props.disabled, false);
  assert.equal(alert(subject.tree)[0].props.children, "environmentSettings.saveUnconfirmed");
  assert.equal(status(subject.tree).length, 0);
  subject.unmount();
});

test("failed reconciliation keeps every control disabled until an authoritative retry succeeds", async () => {
  let reads = 0;
  let stored = policy();
  const env = environment({ request: async (_url, options) => {
    if (options?.method === "PATCH") {
      stored = { ...stored, ...JSON.parse(options.body), revision: stored.revision + 1 };
      throw new Error("response lost");
    }
    if (++reads === 2) throw new Error("offline");
    return { ...stored };
  } });
  const subject = renderer(EnvironmentSettings, { workspace: { id: "workspace" } }, env);
  await subject.settle();
  await enableInternet(subject);
  await submit(subject); await subject.settle();
  assert.equal(toggle(subject.tree).props.disabled, true);
  assert.equal(saveButton(subject.tree).props.disabled, true);
  const retry = button(subject.tree, "environmentSettings.retry");
  assert.ok(retry);
  await retry.props.onClick(); await subject.settle();
  assert.equal(toggle(subject.tree).props.checked, true);
  assert.equal(toggle(subject.tree).props.disabled, false);
  subject.unmount();
});

test("a late workspace read is aborted and cannot replace the new workspace draft", async () => {
  const oldRead = deferred();
  let oldSignal;
  const props = { workspace: { id: "first" } };
  const env = environment({ request: async (url, options) => {
    if (url.includes("/first/")) { oldSignal = options.signal; return oldRead.promise; }
    assert.equal(url, "/api/workspaces/second/environment-settings");
    return policy({ sandboxStatus: "unavailable" });
  } });
  const subject = renderer(EnvironmentSettings, props, env);
  await subject.settle();
  props.workspace = { id: "second" }; await subject.settle();
  await enableInternet(subject);
  oldRead.resolve(policy()); await subject.settle();
  assert.equal(oldSignal.aborted, true);
  assert.equal(toggle(subject.tree).props.checked, true);
  assert.equal(nodes(subject.tree, node => node.props.children === "environmentSettings.unavailable").length, 1);
  assert.equal(saveButton(subject.tree).props.disabled, false);
  assert.equal(alert(subject.tree).length, 0);
  subject.unmount();
});

test("late workspace save outcomes cannot overwrite a new draft or reconcile the old workspace", async () => {
  for (const outcome of ["resolve", "reject"]) {
    const oldSave = deferred();
    let oldSignal;
    let oldReads = 0;
    const props = { workspace: { id: "first" } };
    const env = environment({ request: async (url, options) => {
      if (url.includes("/first/")) {
        if (options?.method === "PATCH") { oldSignal = options.signal; return oldSave.promise; }
        oldReads++;
        return policy();
      }
      assert.equal(url, "/api/workspaces/second/environment-settings");
      return policy({ sandboxStatus: "unavailable" });
    } });
    const subject = renderer(EnvironmentSettings, props, env);
    await subject.settle();
    await enableInternet(subject);
    const pending = submit(subject); await subject.settle();
    props.workspace = { id: "second" }; await subject.settle();
    await enableInternet(subject);
    if (outcome === "resolve") oldSave.resolve(policy());
    else oldSave.reject(new Error("response lost"));
    await pending; await subject.settle();
    assert.equal(oldSignal.aborted, true);
    assert.equal(oldReads, 1, "an aborted save must not start old-workspace reconciliation");
    assert.equal(toggle(subject.tree).props.checked, true);
    assert.equal(nodes(subject.tree, node => node.props.children === "environmentSettings.unavailable").length, 1);
    assert.equal(saveButton(subject.tree).props.disabled, false);
    assert.equal(status(subject.tree).length, 0);
    assert.equal(alert(subject.tree).length, 0);
    subject.unmount();
  }
});
