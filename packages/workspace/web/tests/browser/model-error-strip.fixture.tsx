import { i18n } from "../../src/i18n";
import { createRoot } from "react-dom/client";
import { TranscriptBlockRow } from "../../src/chat/TranscriptBlockContent";
import { createTranscriptViewStore } from "../../src/chat/transcriptViewStore";

await i18n.changeLanguage("en");
document.documentElement.dataset.theme = new URLSearchParams(location.search).get("theme") || "light";
const store = createTranscriptViewStore();
store.openTail({
  schema: "transcript.page.v1", sessionId: "fixture", projectionVersion: "transcript.projection.v1", projectionGeneration: "fixture",
  sourceHighWater: "2", olderCursor: null, hasOlder: false, resumeCursors: [{ streamId: "workspace-transcript.v1", cursor: "2" }],
  blocks: ["provider_timeout", "HTTP 429 · Rate limit reached for this model. Please wait 24 seconds and try again.\nRequest ID: req_" + "a".repeat(96)].map((text, index) => ({
    blockId: `error-${index}`, blockRevision: "1", orderKey: { sourceSequence: String(index + 1), ordinal: 0 },
    body: { kind: "notice", noticeType: "run_boundary", status: "completed", content: { inlineContent: text, sourceRef: null } },
    presentation: { sourceType: "agent_run_failed", reasonType: index === 0 ? "provider_timeout" : "provider_rate_limited", agentRunId: "fixture", observedAtMs: 1000, displayTarget: null, durationMs: null, operation: null },
  })),
});
createRoot(document.getElementById("fixture")!).render(
  <div className="workspaceTranscriptBlocks">
    <TranscriptBlockRow store={store} blockId="error-0" />
    <TranscriptBlockRow store={store} blockId="error-1" onRetryModel={id => { document.body.dataset.retried = id; }} />
  </div>,
);
