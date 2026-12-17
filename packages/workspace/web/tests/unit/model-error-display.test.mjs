import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { readFileSync } from "node:fs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createJsxSubjectLoader } from "./jsxSubject.mjs";
import { ApiError, environment, nodes, renderer, subjectLoader } from "./componentHarness.mjs";
import { MODEL_ERROR_KEYS, isRetryableModelFailure, localizedModelError, modelErrorText, modelFailureDetail } from "../../src/modelErrors.ts";
import { createTranscriptViewStore } from "../../src/chat/transcriptViewStore.ts";

test("local clients share the Web error wording", () => {
  const read = path => JSON.parse(readFileSync(new URL(path, import.meta.url), "utf8"));
  const english = read("../../src/locales/en.json");
  const catalog = read("../../../../../assets/run-error-messages.json");
  assert.deepEqual(Object.keys(catalog.messages).sort(), Object.keys(MODEL_ERROR_KEYS).sort());
  for (const [reason, entry] of Object.entries(catalog.messages)) {
    assert.equal(localizedModelError(reason, key => key), entry.translationKey);
    assert.equal(entry.english, english[entry.translationKey]);
  }
  for (const { reason, expected } of read("../../../../../tests/fixtures/run-error-display.json")) {
    assert.equal(modelFailureDetail(reason, key => english[key]), expected);
  }
});

const stub = code => `data:text/javascript;base64,${Buffer.from(code).toString("base64")}`;
const loader = createJsxSubjectLoader(new Map([
  ["../i18n", stub("export const t=key=>key; export const i18n={language:'en'}; export const useTranslation=()=>({t,i18n});")],
  ["./MarkdownContent", stub('import {createElement} from "' + import.meta.resolve("react") + '"; export const MarkdownContent=({text})=>createElement("span",null,text);')],
]));
const { TranscriptBlockRow } = await import(await loader(fileURLToPath(new URL("../../src/chat/TranscriptBlockContent.tsx", import.meta.url))));

function render(kind, sourceType, message = "model_quota_domain_required", reasonType, sourceRef = null) {
  const body = { kind, content: { inlineContent: message, sourceRef },
    ...(kind === "notice" ? { noticeType: "run_boundary", status: "completed" } : kind === "assistantText" ? { status: "completed" } : {}) };
  const block = { blockId: "failure", blockRevision: "1", orderKey: { sourceSequence: "1", ordinal: 0 }, body,
    presentation: sourceType ? { sourceType, agentRunId: "run", observedAtMs: 1000, displayTarget: null, durationMs: null, operation: null, ...(reasonType ? { reasonType } : {}) } : null };
  const store = createTranscriptViewStore();
  store.openTail({ schema: "transcript.page.v1", sessionId: "session", projectionVersion: "transcript.projection.v1", projectionGeneration: "generation",
    sourceHighWater: "1", blocks: [block], olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "1" }] });
  return renderToStaticMarkup(createElement(TranscriptBlockRow, { store, blockId: "failure" }));
}

test("historical quota failures use the safe fallback", () => {
  const html = render("notice", "agent_run_failed");
  assert.match(html, /modelErrors.failed/);
  assert.doesNotMatch(html, /model_quota_domain_required/);
});

test("failed and interrupted runs show the localized reason and only the public HTTP status", () => {
  for (const source of ["agent_run_failed", "agent_run_interrupted"]) {
    const html = render("notice", source, "exceeded retry limit after 6 attempts, last status: 429 Too Many Requests · provider_rate_limited", "provider_rate_limited");
    assert.match(html, /workspaceRunError/);
    assert.match(html, /role="status"/);
    assert.match(html, /aria-hidden="true"/);
    assert.match(html, /modelErrors.rateLimited · HTTP 429/);
    assert.doesNotMatch(html, /provider_rate_limited|Too Many Requests|attempts|exceeded retry/);
    assert.doesNotMatch(html, /workspaceStageSummary|workspaceTerminalAnswer|<details|<button/);
  }
});

test("status comes from a classified model failure, never from the reason alone or arbitrary diagnostics", () => {
  const display = (message, reason = "provider_rate_limited") => modelFailureDetail(message, key => key, reason);
  assert.equal(display("exceeded retry limit, last status: 429 Too Many Requests"), "modelErrors.rateLimited · HTTP 429");
  assert.equal(display("model request failed, status: 503 Service Unavailable · provider_unavailable", "provider_unavailable"),
    "modelErrors.serviceUnavailable · HTTP 503");
  assert.equal(display("model request failed, status: 401 Unauthorized · provider_authentication_failed", "provider_authentication_failed"),
    "modelErrors.authenticationFailed · HTTP 401");
  for (const message of [null, "provider_rate_limited", "private error HTTP 429", "exceeded retry limit after 6 attempts · provider_rate_limited",
    "model request failed, status: 200 OK · provider_rate_limited", "model request failed, status: 600 HTTP Error · provider_rate_limited",
    "model request failed, status: 429 Too Many Requests · provider_authentication_failed",
    "model request failed, status: 429 Too Many Requests · provider_rate_limited\nsecret"]) {
    assert.equal(display(message), "modelErrors.rateLimited");
  }
  assert.equal(display("model request failed, status: 502 Bad Gateway · provider_other", "provider_other"), "modelErrors.failed");
  assert.equal(display("model request failed, status: 502 Bad Gateway · workspace_snapshot_failed", "workspace_snapshot_failed"),
    "modelErrors.workspaceSnapshotFailed");
});

test("provider wording stays plain text and never controls retry eligibility", () => {
  const original = "HTTP 429 · Your monthly quota is exhausted.\n请检查账户余额。";
  assert.equal(modelFailureDetail(original, key => key, "provider_rate_limited"), original);
  assert.equal(modelFailureDetail("Provider · quota épuisé", key => key, "provider_rate_limited"), "quota épuisé");
  assert.equal(modelFailureDetail(original, key => key, "workspace_snapshot_failed"), "modelErrors.workspaceSnapshotFailed");
  assert.ok(isRetryableModelFailure("provider_request_rejected", "HTTP 408 · Request timed out."));
  assert.equal(isRetryableModelFailure("provider_authentication_failed", "HTTP 401 · Try HTTP 429"), false);
  const html = render("notice", "agent_run_failed", "HTTP 429 · <b>quota</b>", "provider_rate_limited");
  assert.match(html, /HTTP 429 · &lt;b&gt;quota&lt;\/b&gt;/);
  assert.doesNotMatch(html, /<b>|modelErrors.rateLimited/);
});

test("manual retry is restricted to transient model failures", () => {
  for (const reason of ["provider_interrupted", "provider_response_interrupted", "provider_stream_interrupted", "provider_timeout",
    "timeout", "network", "provider_unreachable", "provider_rate_limited", "provider_busy_or_rate_limited", "provider_unavailable"]) {
    assert.ok(isRetryableModelFailure(reason), reason);
  }
  assert.ok(isRetryableModelFailure("provider_request_rejected", "model request failed, status: 408 Request Timeout · provider_request_rejected"));
  for (const reason of [null, undefined, "stopped", "cancelled", "shutdown", "provider_request_rejected", "provider_unknown",
    "provider_authentication_failed", "execution_output_unavailable", "execution_start_unknown", "workspace_snapshot_failed", "context_length_exceeded"]) {
    assert.equal(isRetryableModelFailure(reason), false, String(reason));
  }
  assert.equal(isRetryableModelFailure("provider_request_rejected", "private error HTTP 408"), false);
});

test("unclassified failures and referenced diagnostics use the safe fallback", () => {
  for (const reason of ["model_adapter_failed", "prepared_prompt_new_validation_failure", "exceeded retry limit, last status: 429 Too Many Requests"]) {
    const html = render("notice", "agent_run_failed", reason);
    assert.match(html, /modelErrors.failed/);
    assert.ok(!html.includes(reason));
  }
  const referenced = render("notice", "agent_run_failed", null, undefined, { refId: "diagnostic-ref", revision: "1", byteLength: "70000" });
  assert.match(referenced, /modelErrors.failed/);
  assert.doesNotMatch(referenced, /diagnostic-ref|70000/);
});

test("ordinary content never acquires system error strip semantics", () => {
  for (const kind of ["userText", "assistantText"]) {
    assert.doesNotMatch(render(kind, "agent_run_failed", "provider_rate_limited"), /workspaceRunError/);
  }
  assert.doesNotMatch(render("notice", null), /workspaceRunError/);
});
test("failed delivery explains whether the Agent omitted its reply or exhausted context", () => {
  const t = key => key;
  for (const [reason, key] of [
    ["completion_tool_delivery_required", "modelErrors.replyNotDelivered"],
    ["completion_delivery_repair_prompt_too_large", "modelErrors.replyContextLimit"],
  ]) {
    assert.equal(localizedModelError(reason, t), key);
    assert.ok(render("notice", "agent_run_failed", reason).includes(key));
    assert.ok(render("assistantText", "agent_run_failed", reason).includes(reason));
  }
});

test("workspace save failures identify the recovery boundary without exposing helper diagnostics", () => {
  const html = render("notice", "agent_run_failed", "private helper diagnostic", "workspace_snapshot_failed");
  assert.match(html, /modelErrors.workspaceSnapshotFailed/);
  assert.doesNotMatch(html, /private helper diagnostic/);
});
test("user, assistant and ordinary notice content is never rewritten as an error code", () => {
  for (const [kind, source] of [["userText", "agent_run_failed"], ["assistantText", "agent_run_failed"], ["notice", null]]) {
    assert.ok(render(kind, source).includes("model_quota_domain_required"));
  }
});

test("configuration reasons have useful product copy and unknown hosted codes have a translated fallback", () => {
  const t = key => key;
  assert.equal(localizedModelError("provider_request_rejected", t), "modelErrors.requestRejected");
  assert.equal(localizedModelError("model_thinking_mode_unsupported", t), "modelErrors.thinkingUnsupported");
  assert.equal(localizedModelError("prepared_prompt_new_validation_failure", t), "modelErrors.failed");
  const error = new ApiError("model_run_failed", 502);
  error.payload = { reasonType: "provider_authentication_failed" };
  assert.equal(modelErrorText(error, t), "modelErrors.authenticationFailed");
});

test("model settings displays the translated provider authentication error from the API", async () => {
  const { default: ModelSettings } = await import(await subjectLoader()(fileURLToPath(new URL("../../src/routes/ModelSettings.jsx", import.meta.url))));
  const error = new ApiError("provider_authentication_failed", 401);
  const subject = renderer(ModelSettings, { workspace: { id: "test-workspace" }, onModelsChanged() {} }, environment({ request: async () => { throw error; } }));
  await subject.settle();
  assert.ok(nodes(subject.tree, node => node.props.children === "modelErrors.authenticationFailed").length);
  subject.unmount();
});
