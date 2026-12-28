import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { elements, createJsxSubjectLoader } from "./jsxSubject.mjs";

// Composition stays controlled by Web; mounted menu interactions are covered
// separately in tests/components/frontend-controls.test.tsx.
const pickers = `import { createElement } from ${JSON.stringify(import.meta.resolve("react"))};
  export const ModelPicker=props=>createElement('model-picker',props);`;
const sourcePicker = 'export const ComposerSourceChips = () => null; export const ComposerAdd = () => null;';
const load = createJsxSubjectLoader(new Map([
  ["../components/ModelSelectionPickers", pickers],
  ["./ComposerSourcePicker", sourcePicker],
].map(([name, code]) => [name, `data:text/javascript;base64,${Buffer.from(code).toString("base64")}`])));
const { WorkspaceComposer } = await import(await load(fileURLToPath(new URL("../../src/chat/WorkspaceComposer.jsx", import.meta.url))));
const model = { id: "model-exact", displayName: "Chosen model", thinkingModes: ["low", "high"] };
function subject(overrides = {}) {
  return WorkspaceComposer.type({ allowModelSwitch: true, allowSourceSwitch: true, resourcesReady: true,
    pendingAttachments: [], pendingUploadFiles: [], selectedSourceIds: [], composerSources: {}, draft: "Retained draft", modelGroups: [{ provider: "provider", label: "Provider", models: [model] }], modelId: model.id, currentModel: model, thinkingMode: "high", fileInputRef: { current: null }, ...overrides });
}
const control = (tree, kind) => elements(tree, node => node.type === `${kind}-picker`)[0];

test("the combined model picker is controlled and never chooses during render", () => {
  const choices = [];
  const tree = subject({ onModelIdChange: id => choices.push(id), onThinkingModeChange: mode => choices.push(mode) });
  assert.deepEqual(choices, []);
  assert.equal(control(tree, "model").props.value, model.id);
  assert.equal(control(tree, "model").props.model, model);
  assert.equal(control(tree, "model").props.thinkingMode, "high");
  assert.equal(elements(tree, node => node.type === "textarea")[0].props.value, "Retained draft");
});

test("locked or loading controls keep a draft editable and do not expose a model", () => {
  for (const resourcesReady of [true, false]) {
    const tree = subject({ allowModelSwitch: false, allowSourceSwitch: false, resourcesReady });
    assert.equal(control(tree, "model"), undefined);
    assert.equal(Boolean(elements(tree, node => node.type === "textarea")[0].props.disabled), false);
    const send = elements(tree, node => node.props["aria-label"] === "appRoute.send")[0];
    assert.equal(Boolean(send.props.disabled), !resourcesReady);
  }
});

test("ordinary Session model and effort choices retain separate callbacks", () => {
  const models = [], efforts = [];
  const tree = subject({ onModelIdChange: id => models.push(id), onThinkingModeChange: mode => efforts.push(mode) });
  control(tree, "model").props.onChange("model-next");
  assert.deepEqual(models, ["model-next"]);
  assert.deepEqual(efforts, []);
  control(tree, "model").props.onThinkingModeChange("low");
  assert.deepEqual(efforts, ["low"]);
});

test("model and effort remain configurable for a future turn while the current run is active", () => {
  assert.equal(Boolean(control(subject({ hasActiveAgentRun: true }), "model").props.disabled), false);
  assert.equal(control(subject({ sending: true }), "model").props.disabled, true);
  assert.equal(control(subject({ modelGroups: [], currentModel: undefined }), "model").props.disabled, true);
});


test("a known Run keeps an enabled Stop control during submission and history loading", () => {
  let stops=0;
  const tree=subject({draft:"",hasActiveAgentRun:true,activeAgentRunId:"queued-run",sending:true,loadingHistory:true,onCancelActiveAgentRun:()=>stops++});
  const stop=elements(tree,node=>node.type==="button" && node.props["aria-label"]==="appRoute.stop")[0];
  assert.ok(stop);
  assert.equal(Boolean(stop.props.disabled),false);
  stop.props.onClick();assert.equal(stops,1);
});

test("a pending cancellation remains actionable with the existing compact controls", () => {
  let stops = 0;
  const tree=subject({draft:"",hasActiveAgentRun:true,activeAgentRunId:"queued-run",cancellingAgentRunId:"queued-run", onCancelActiveAgentRun:()=>stops++});
  const stop=elements(tree,node=>node.type==="button" && node.props["aria-label"]==="appRoute.stop")[0];
  assert.equal(Boolean(stop.props.disabled),false);
  assert.equal(stop.props["aria-busy"],true);
  stop.props.onClick();
  assert.equal(stops,1);
  assert.equal(elements(tree,node=>node.props?.role==="status").length,0);
});

test("the composer offers only the action for the current Run and draft", () => {
  for (const isHome of [false, true]) {
    for (const active of [false, true]) {
      const actions = overrides => elements(subject({ isHome, draft: "  ", hasActiveAgentRun: active,
        queueOnSubmit: active, ...overrides }), node => node.type === "button").map(node => node.props["aria-label"]);
      const empty = active ? ["appRoute.stop"] : [];
      const ready = active ? ["chatQueue.add"] : ["appRoute.send"];
      assert.deepEqual(actions({}), empty);
      assert.deepEqual(actions({ selectedSourceIds: ["library"] }), empty);
      assert.deepEqual(actions({ draft: "Next" }), ready);
      assert.deepEqual(actions({ pendingAttachments: [{ id: "file" }] }), ready);
      assert.deepEqual(actions({ pendingUploadFiles: [new File(["x"], "file.txt")] }), ready);
    }
  }
});

test("send and draft remain actionable while validation or submission is pending", () => {
  for (const state of [{modelId:""}, {sending:true}, {loadingHistory:true}, {workspaceAvailable:false}]) {
    const tree=subject(state);
    const send=elements(tree,node=>node.type==="button" && node.props.type==="submit")[0];
    assert.equal(Boolean(send.props.disabled),false);
    assert.equal(Boolean(elements(tree,node=>node.type==="textarea")[0].props.disabled),false);
  }
});

test("a submission awaiting its Run identity still offers Stop", () => {
  let stops=0;
  const tree=subject({draft:"",hasActiveAgentRun:true,activeAgentRunId:"",controlBusy:true,onCancelActiveAgentRun:()=>stops++});
  const stop=elements(tree,node=>node.type==="button" && node.props["aria-label"]==="appRoute.stop")[0];
  assert.equal(Boolean(stop.props.disabled),false);
  assert.equal(stop.props["aria-busy"],true);
  stop.props.onClick();assert.equal(stops,1);
});
