import { createRoot } from "react-dom/client";
import { useRef, useState } from "react";
import { FrontendProvider } from "@centaeris/ui/provider";
import { Button } from "@centaeris/ui/button";
import { WorkspaceComposer } from "../../src/chat/WorkspaceComposer";
import { ChatTitle } from "../../src/shell/ChatTitle";
import { ConversationHistory } from "../../src/shell/ConversationHistory";
import { ConfirmDialog } from "../../src/components/ConfirmDialog";
import { i18n } from "../../src/i18n";
import { configureApi } from "../../src/api";
import "../../src/globals.css";

const parameters = new URLSearchParams(location.search);
document.documentElement.dataset.theme = parameters.get("theme") ?? "light";
await i18n.changeLanguage(parameters.get("language") ?? "en");
const floating = parameters.has("floating");
const longTitle = "Review the complete release materials and permissions across all departments before publication";
const choices: string[] = [], failures: string[] = [];
configureApi({ apiBaseUrl: location.origin });
window.fetch = async input => {
  if (String(input) === `${location.origin}/api/workspaces/synthetic/sessions/test/issue-origin`) return Response.json({ origin: null });
  throw new Error(`Unexpected frontend controls request: ${String(input)}`);
};
window.addEventListener("error", event => failures.push(event.message));
window.addEventListener("unhandledrejection", event => failures.push(String(event.reason)));
const models = [
  { id: "a", displayName: "Model A", modelName: "model-a", thinkingModes: ["low", "high"] },
  { id: "b", displayName: "Model B", modelName: "model-b-with-a-long-provider-specific-name", thinkingMode: "medium", thinkingModes: ["none", "low", "medium", "high", "xhigh", "max"] },
];
const noop = () => {};
const sources = { items: new Map([["rules", { id: "rules", name: "规章制度", status: "ready" }]]), refresh: noop };
function Fixture() {
  const input = useRef<HTMLInputElement>(null);
  const [modelId, setModelId] = useState("a"), [effort, setEffort] = useState("high");
  const [draft, setDraft] = useState("Retained Web draft"), [confirm, setConfirm] = useState(false);
  const [empty, setEmpty] = useState(false);
  const [running, setRunning] = useState(false);
  const [sourceIds, setSourceIds] = useState<string[]>([]);
  const [uploads, setUploads] = useState<File[]>([]);
  return <FrontendProvider iconStrokeWidth={2}>
    <main className={`workspaceWorkbench withoutSidebar${floating ? " isBrowsing isChatFloating" : ""}`}>
      <header className="workspaceTopbar"><div className="workspaceTopbarStart"><ChatTitle session={{ id: "test", workspaceId: "synthetic", title: longTitle }} actions={{ onTogglePin: noop }} titleControl={<ConversationHistory className="conversationSwitcher" sessionProps={{ sessions: [] }} workspaceId="synthetic" onStartNewChat={noop} onOpenSession={noop}><span title={longTitle}>{longTitle}</span></ConversationHistory>} /></div><div className="conversationWindowActions"><button className="workspacePanelToggle" aria-label="Expand chat">↗</button></div></header>
      <section className="workspaceChatColumn"><div className={`workspaceConversationPlane${empty ? " isEmpty" : ""}`}>
      <div className="workspaceMessages"><Button type="button" data-action="confirm" onClick={() => setConfirm(true)}>Open confirmation</Button><button type="button" data-action="toggle-empty" onClick={() => setEmpty(value => !value)}>Toggle empty conversation</button></div>
      <WorkspaceComposer allowModelSwitch allowSourceSwitch resourcesReady fileInputRef={input} isHome={empty} onSubmit={event => { event.preventDefault(); setDraft(""); setRunning(true); }}
        pendingAttachments={[]} pendingUploadFiles={uploads} onRemoveUpload={() => setUploads([])} selectedSourceIds={sourceIds} composerSources={sources} onSourceIdsChange={setSourceIds} draft={draft} onDraftChange={setDraft} enterStartsNewLine={false}
        workspaceName="Synthetic workspace" workspaceAvailable sending={false} loadingHistory={false} hasActiveAgentRun={running} queueOnSubmit={running}
        uploadingAttachment={false} onUploadAttachment={(event: React.ChangeEvent<HTMLInputElement>) => setUploads(Array.from(event.target.files ?? []))} currentModel={models.find(item => item.id === modelId)}
        thinkingMode={effort} onThinkingModeChange={value => { choices.push(value); setEffort(value); }}
        modelGroups={[{ provider: "synthetic", label: "Synthetic provider", models }]} modelId={modelId}
        onModelIdChange={value => { choices.push(value); setModelId(value); }} onCancelActiveAgentRun={() => setRunning(false)} />
    </div></section></main>
    <ConfirmDialog open={confirm} title={i18n.t("workspaceMembersRoute.removeMemberTitle", { email: "a".repeat(64) + "@example.test" })} message={i18n.t("workspaceMembersRoute.removeMemberHint")} onCancel={() => setConfirm(false)} onConfirm={() => setConfirm(false)} />
  </FrontendProvider>;
}
createRoot(document.getElementById("fixture")!).render(<Fixture />);
Object.assign(window, { frontendControlsFixture: { choices, failures } });
