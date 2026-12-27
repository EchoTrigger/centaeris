// @vitest-environment jsdom
import { useState } from "react";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { ModelPicker } from "../../src/components/ModelSelectionPickers";
import { ConfirmDialog } from "../../src/components/ConfirmDialog";
import { WorkspaceComposer } from "../../src/chat/WorkspaceComposer";
import { AttachmentPreviewHeader } from "../../src/chat/AttachmentCard";
import { TranscriptAttachments } from "../../src/chat/TranscriptAttachments";
import { configureApi } from "../../src/api";

vi.mock("../../src/i18n", () => {
  const labels: Record<string, string> = {
    "appRoute.aiModel": "AI model", "appRoute.selectAiModel": "Choose model",
    "agentRunRow.cancel": "Cancel",
    "confirmDialog.confirm": "Confirm",
  };
  const t = (key: string) => labels[key] ?? key;
  return { t, useTranslation: () => ({ t }) };
});

afterEach(cleanup);

const models = [
  { id: "a", displayName: "Model A", modelName: "model-a", thinkingModes: ["low", "high"] },
  { id: "b", displayName: "Model B", modelName: "model-b", thinkingMode: "low", thinkingModes: ["low", "high"] },
];
const groups = [{ provider: "provider", label: "Provider", models }];

const composerProps = {
  allowModelSwitch: true, allowSourceSwitch: true, resourcesReady: true,
  pendingAttachments: [], pendingUploadFiles: [], selectedSourceIds: [], draft: "", onDraftChange: () => {},
  composerSources: { items: new Map(), refresh: () => {} }, onSourceIdsChange: () => {},
  modelGroups: groups, modelId: "a", currentModel: models[0], thinkingMode: "high",
  fileInputRef: { current: null }, workspaceAvailable: true,
  sessionId: null,
};

test("send appears with content and remains reachable by mouse and keyboard during submission", async () => {
  const user = userEvent.setup(), submit = vi.fn();
  function Harness() {
    const [draft, setDraft] = useState("");
    return <WorkspaceComposer {...composerProps} draft={draft} onDraftChange={setDraft} sending loadingHistory
      controlBusy onSubmit={event => { event.preventDefault(); submit(); }} />;
  }
  render(<Harness />);
  expect(screen.queryByRole("button", { name: "appRoute.send" })).toBeNull();
  const draft = screen.getByRole("textbox", { name: "appRoute.message" }) as HTMLTextAreaElement;
  await user.type(draft, "Draft");
  const send = screen.getByRole("button", { name: "appRoute.send" });
  await user.click(send);
  send.focus(); await user.keyboard("{Enter}"); await user.keyboard(" ");
  expect(submit).toHaveBeenCalledTimes(3);
  expect(send.getAttribute("aria-busy")).toBe("true");
  expect(screen.queryByRole("status")).toBeNull();
  await user.clear(draft);
  expect(screen.queryByRole("button", { name: "appRoute.send" })).toBeNull();
  await user.type(draft, "Next draft");
  expect(draft.value).toBe("Next draft");
  await user.keyboard("{Enter}");
  expect(submit).toHaveBeenCalledTimes(4);
});

test("Stop remains reachable by mouse and keyboard while its identity or cancellation is pending", async () => {
  const user = userEvent.setup(), stop = vi.fn();
  const { rerender } = render(<WorkspaceComposer {...composerProps} hasActiveAgentRun activeAgentRunId=""
    controlBusy onCancelActiveAgentRun={stop} />);
  const button = screen.getByRole("button", { name: "appRoute.stop" });
  await user.click(button);
  button.focus(); await user.keyboard("{Enter}"); await user.keyboard(" ");
  expect(stop).toHaveBeenCalledTimes(3);
  rerender(<WorkspaceComposer {...composerProps} hasActiveAgentRun activeAgentRunId="run" cancellingAgentRunId="run"
    onCancelActiveAgentRun={stop} />);
  await user.click(button);
  expect(stop).toHaveBeenCalledTimes(4);
  expect(button.getAttribute("aria-busy")).toBe("true");
  expect(screen.queryByRole("status")).toBeNull();
});

test("Add offers keyboard navigation, dismisses outside, and opens the original file input", async () => {
  const user = userEvent.setup();
  render(<WorkspaceComposer {...composerProps} />);
  const add = screen.getByRole("button", { name: "appRoute.add" });
  add.focus();
  await user.keyboard("{Enter}");
  const actions = await screen.findByRole("dialog", { name: "appRoute.add" });
  const upload = within(actions).getByRole("button", { name: "composerSources.uploadFiles" });
  const sources = within(actions).getByRole("button", { name: "composerSources.label" });
  await waitFor(() => expect(document.activeElement).toBe(upload));
  await user.tab();
  expect(document.activeElement).toBe(sources);
  await user.keyboard("{Enter}");
  const picker = await screen.findByRole("dialog", { name: "composerSources.label" });
  await waitFor(() => expect(document.activeElement).toBe(within(picker).getByRole("searchbox")));
  await user.click(within(picker).getByRole("button", { name: "composerSources.back" }));
  const returned = await screen.findByRole("dialog", { name: "appRoute.add" });
  expect(document.activeElement).toBe(within(returned).getByRole("button", { name: "composerSources.label" }));
  await user.click(screen.getByRole("textbox", { name: "appRoute.message" }));
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "appRoute.add" })).toBeNull());
  const input = screen.getByLabelText("appRoute.selectOneOrMoreMaterials");
  const openFileDialog = vi.spyOn(input, "click");
  await user.click(add);
  await user.click(await screen.findByRole("button", { name: "composerSources.uploadFiles" }));
  expect(openFileDialog).toHaveBeenCalledOnce();
  expect(screen.queryByRole("dialog", { name: "appRoute.add" })).toBeNull();
});

test("preview actions keep their accessible names and only offer a download for saved files", async () => {
  const user = userEvent.setup(), close = vi.fn();
  const { rerender } = render(<AttachmentPreviewHeader name="photo.png" downloadUrl="/files/photo" onClose={close} />);
  expect(screen.getByRole("link", { name: "libraryObjectRoute.downloadFile" }).getAttribute("href")).toBe("/files/photo");
  await user.tab();
  expect(document.activeElement).toBe(screen.getByRole("link"));
  await user.tab();
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "attachmentCard.closePreview" }));
  await user.keyboard("{Enter}");
  expect(close).toHaveBeenCalledOnce();
  rerender(<AttachmentPreviewHeader name="local.png" onClose={close} />);
  expect(screen.queryByRole("link")).toBeNull();
  await user.click(screen.getByRole("button", { name: "attachmentCard.closePreview" }));
  expect(close).toHaveBeenCalledTimes(2);
});

test("sent images precede compact file links and each preview receives its own attachment", async () => {
  configureApi({ apiBaseUrl: "https://example.test" });
  const user = userEvent.setup(), preview = vi.fn();
  const asset = (id: string, displayName: string, contentType: string) => ({ id, displayName, contentType,
    assetKind: "userLibraryObject", asset: { id: `object-${id}`, contentType } });
  const document = asset("note", "notes.txt", "text/plain");
  const images = [asset("image-1", "first.png", "image/png"), asset("image-2", "second.png", "image/png")];
  render(<TranscriptAttachments attachments={[document, ...images]} onPreview={preview} />);
  const buttons = screen.getAllByRole("button");
  expect(buttons.map(button => button.querySelector("img")?.getAttribute("src") ?? button.textContent)).toEqual([
    expect.stringContaining("/api/library/object-image-1/preview"), expect.stringContaining("/api/library/object-image-2/preview"), expect.stringContaining("notes.txt"),
  ]);
  await user.click(buttons[2]);
  expect(preview).toHaveBeenCalledExactlyOnceWith(document);
});

test("model and effort keep separate choices and preserve the draft", async () => {
  const user = userEvent.setup();
  const chooseModel = vi.fn(), chooseEffort = vi.fn();
  function Harness() {
    const [id, setId] = useState("a"), [effort, setEffort] = useState("high");
    const [draft, setDraft] = useState("Keep this draft");
    const model = models.find(item => item.id === id)!;
    return <><label>Draft<input value={draft} onChange={event => setDraft(event.target.value)} /></label>
      <ModelPicker groups={groups} model={model} value={id} disabled={false} onChange={(next: string) => { chooseModel(next); setId(next); }}
        thinkingMode={effort} onThinkingModeChange={(next: string) => { chooseEffort(next); setEffort(next); }} />
    </>;
  }
  render(<Harness />);
  expect(chooseModel).not.toHaveBeenCalled();
  expect(chooseEffort).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "AI model" }));
  await screen.findByRole("menuitemradio", { name: "Model A", description: "Provider · model-a", checked: true });
  await user.click(screen.getByRole("menuitemradio", { name: "Model B", description: "Provider · model-b" }));
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  expect(chooseModel).toHaveBeenCalledExactlyOnceWith("b");
  expect(chooseEffort).not.toHaveBeenCalled();
  const trigger = screen.getByRole("button", { name: "AI model" });
  expect(trigger.textContent).toContain("Model B");
  expect(trigger.textContent).toContain("High");
  await user.click(trigger);
  const effortTrigger = await screen.findByRole("menuitem", { name: /Effort/ });
  effortTrigger.focus();
  await user.keyboard("{ArrowRight}");
  const effortMenu = await screen.findByRole("menu", { name: "Effort" });
  within(effortMenu).getByRole("menuitemradio", { name: "Low", checked: false, description: "" });
  within(effortMenu).getByRole("menuitemradio", { name: "High", checked: true, description: "Recommended" });
  await user.keyboard("{ArrowLeft}");
  await waitFor(() => expect(document.activeElement).toBe(effortTrigger));
  await user.keyboard("{ArrowRight}");
  within(effortMenu).getByRole("menuitemradio", { name: "Low" }).focus();
  await user.keyboard("{Enter}");
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  expect(chooseEffort).toHaveBeenCalledExactlyOnceWith("low");
  expect(chooseModel).toHaveBeenCalledOnce();
  expect((screen.getByRole("textbox", { name: "Draft" }) as HTMLInputElement).value).toBe("Keep this draft");
});

test.each([undefined, "max"])("Effort recommends High independently of a manual selection and unavailable default (%s)", async thinkingMode => {
  const user = userEvent.setup();
  const model = { ...models[0], thinkingMode };
  render(<ModelPicker groups={[{ ...groups[0], models: [model] }]} model={model} value="a"
    thinkingMode="low" onChange={vi.fn()} onThinkingModeChange={vi.fn()} />);
  await user.click(screen.getByRole("button", { name: "AI model" }));
  (await screen.findByRole("menuitem", { name: /Effort/ })).focus();
  await user.keyboard("{ArrowRight}");
  const menu = within(await screen.findByRole("menu", { name: "Effort" }));
  menu.getByRole("menuitemradio", { name: "Low", checked: true, description: "" });
  menu.getByRole("menuitemradio", { name: "High", checked: false, description: "Recommended" });
});

test("a model without supported modes has no Effort menu", async () => {
  const user = userEvent.setup();
  const model = { ...models[0], thinkingModes: [] };
  render(<ModelPicker groups={[{ ...groups[0], models: [model] }]} model={model} value="a" onChange={vi.fn()} />);
  await user.click(screen.getByRole("button", { name: "AI model" }));
  await screen.findByRole("menuitemradio", { name: "Model A" });
  expect(screen.queryByRole("menuitem", { name: /Effort/ })).toBeNull();
});

test("choosing the current model still reports the explicit choice and closes its menu", async () => {
  const user = userEvent.setup(), change = vi.fn();
  render(<ModelPicker groups={groups} model={models[0]} value="a" disabled={false} onChange={change} />);
  await user.click(screen.getByRole("button", { name: "AI model" }));
  await user.click(await screen.findByRole("menuitemradio", { name: "Model A" }));
  expect(change).toHaveBeenCalledExactlyOnceWith("a");
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
});

test("focus inside the menu keeps it open; clicking the draft dismisses it without selection", async () => {
  const user = userEvent.setup(), change = vi.fn();
  render(<><input aria-label="Draft" defaultValue="Retained" />
    <ModelPicker groups={groups} model={models[0]} value="a" disabled={false} onChange={change} /></>);
  await user.click(screen.getByRole("button", { name: "AI model" }));
  (await screen.findByRole("menuitemradio", { name: "Model B" })).focus();
  expect(screen.getByRole("menu")).toBeTruthy();
  await user.click(screen.getByRole("textbox", { name: "Draft" }));
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  expect(change).not.toHaveBeenCalled();
  expect((screen.getByRole("textbox", { name: "Draft" }) as HTMLInputElement).value).toBe("Retained");
});

test("picker Escape returns focus to its own trigger and disabled choices stay unchanged", async () => {
  const user = userEvent.setup(), change = vi.fn();
  const { rerender } = render(<ModelPicker groups={groups} model={models[0]} value="a" disabled={false} onChange={change} />);
  const trigger = screen.getByRole("button", { name: "AI model" });
  // jsdom lacks the native summary tab stop provided by browsers.
  if (trigger.tagName === "SUMMARY") trigger.tabIndex = 0;
  await user.click(trigger);
  (await screen.findByText("Model B")).closest("button")!.focus();
  await user.keyboard("{Escape}");
  expect(document.activeElement).toBe(trigger);
  expect(change).not.toHaveBeenCalled();
  rerender(<ModelPicker groups={groups} model={models[0]} value="a" disabled onChange={change} />);
  await user.click(trigger);
  expect(change).not.toHaveBeenCalled();
  expect((trigger as HTMLButtonElement).disabled || trigger.getAttribute("aria-disabled") === "true").toBe(true);
});

test("confirmation keeps cancel focus, Escape, confirmation and the opener draft", async () => {
  const user = userEvent.setup(), confirm = vi.fn(), cancel = vi.fn();
  function Harness() {
    const [open, setOpen] = useState(false);
    return <><input aria-label="Draft" defaultValue="Retain my input" />
      <button onClick={() => setOpen(true)}>Remove</button>
      <ConfirmDialog open={open} title="Remove item?" message="This cannot be undone" confirmLabel="Remove item" cancelLabel="Cancel"
        onCancel={() => { cancel(); setOpen(false); }} onConfirm={() => { confirm(); setOpen(false); }} />
    </>;
  }
  render(<Harness />);
  const opener = screen.getByRole("button", { name: "Remove" });
  await user.click(opener);
  await screen.findByRole("dialog", { name: "Remove item?" });
  await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("button", { name: "Cancel" })));
  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await waitFor(() => expect(document.activeElement).toBe(opener));
  expect(cancel).toHaveBeenCalledOnce();
  expect(confirm).not.toHaveBeenCalled();
  await user.click(opener);
  await user.click(await screen.findByRole("button", { name: "Remove item" }));
  expect(confirm).toHaveBeenCalledOnce();
  expect((screen.getByRole("textbox", { name: "Draft" }) as HTMLInputElement).value).toBe("Retain my input");
});

test("a busy confirmation cannot dismiss through Escape or backdrop", async () => {
  const user = userEvent.setup(), cancel = vi.fn();
  render(<ConfirmDialog open busy title="Saving" message="Please wait" confirmLabel="Confirm" cancelLabel="Cancel" onCancel={cancel} onConfirm={() => {}} />);
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("dialog").parentElement!);
  expect(cancel).not.toHaveBeenCalled();
  expect(screen.getByRole("dialog", { name: "Saving" })).toBeTruthy();
  expect((screen.getByRole("button", { name: "Cancel" }) as HTMLButtonElement).disabled).toBe(true);
});
