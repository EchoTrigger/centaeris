import { memo } from "react";
import {
  ArrowUp,
  CornerDownLeft,
  LoaderCircle,
  Square,
} from "lucide-react";
import { useTranslation } from "../i18n";
import { ModelPicker } from "../components/ModelSelectionPickers";
import { AttachmentCard, LocalAttachmentCard, localAttachmentKey } from "./AttachmentCard";
import { ComposerAdd, ComposerSourceChips } from "./ComposerSourcePicker";

export const WorkspaceComposer = memo(function WorkspaceComposer({
  formRef,
  fileInputRef,
  isHome,
  onSubmit,
  pendingAttachments,
  pendingUploadFiles,
  selectedSourceIds,
  onSourceIdsChange,
  composerSources,
  onPreviewAttachment,
  onRemoveAttachment,
  onRemoveUpload,
  draft,
  feedback,
  onDraftChange,
  enterStartsNewLine,
  sending,
  hasActiveAgentRun,
  queueOnSubmit = false,
  uploadingAttachment,
  onUploadAttachment,
  currentModel,
  thinkingMode,
  onThinkingModeChange,
  modelGroups,
  modelId,
  onModelIdChange,
  cancellingAgentRunId,
  controlBusy = false,
  onCancelActiveAgentRun,
}) {
  const { t } = useTranslation();
  const sendLabel = t(queueOnSubmit ? "chatQueue.add" : "appRoute.send");
  const placeholder = queueOnSubmit
    ? t(enterStartsNewLine ? "chatQueue.ctrlEnterToQueue" : "chatQueue.enterToQueue")
    : t(isHome ? "appRoute.skillsPlaceholder" : "appRoute.reply");
  const SendIcon = isHome || enterStartsNewLine ? ArrowUp : CornerDownLeft;
  return (
    <form ref={formRef} className={`workspaceComposer ${isHome ? "shComposerHero" : ""}`} onSubmit={onSubmit}>
      <div className="workspaceComposerSurface">
        {pendingAttachments.length || pendingUploadFiles.length ? (
          <div className="workspaceComposerAttachments" aria-label={t("appRoute.referenceMaterialsForThisConversation")}>
            {pendingAttachments.map((link) => (
              <AttachmentCard className="workspaceComposerAttachment" attachment={link} onPreview={() => onPreviewAttachment(link)} onRemove={() => onRemoveAttachment(link)} key={link.id} />
            ))}
            {pendingUploadFiles.map((file, index) => (
              <LocalAttachmentCard file={file} onRemove={() => onRemoveUpload(index)} key={localAttachmentKey(file)} />
            ))}
          </div>
        ) : null}
        {selectedSourceIds.length > 0 ? <ComposerSourceChips catalog={composerSources} ids={selectedSourceIds}
          disabled={sending} onChange={onSourceIdsChange} /> : null}
        <div className="workspaceComposerAdd">
          <ComposerAdd isHome={isHome} catalog={composerSources} ids={selectedSourceIds} onChange={onSourceIdsChange}
            disabled={sending} uploading={uploadingAttachment} fileInputRef={fileInputRef} />
          <input ref={fileInputRef} className="srOnly" type="file" multiple tabIndex={-1} aria-label={t("appRoute.selectOneOrMoreMaterials")} onChange={onUploadAttachment} />
        </div>
        <label className="srOnly" htmlFor="messageDraft">{t("appRoute.message")}</label>
        <textarea
          id="messageDraft"
          autoFocus={isHome}
          value={draft}
          onChange={(event) => onDraftChange(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
            const shouldSend = enterStartsNewLine ? event.metaKey || event.ctrlKey : !event.shiftKey;
            if (shouldSend) {
              event.preventDefault();
              event.currentTarget.form?.requestSubmit();
            }
          }}
          placeholder={placeholder}
        />
        <div className="workspaceComposerSendActions">
          {hasActiveAgentRun ? <button className="workspaceSendButton isStop" type="button"
            aria-label={t("appRoute.stop")} title={t("appRoute.stop")}
            aria-busy={controlBusy || Boolean(cancellingAgentRunId)} onClick={onCancelActiveAgentRun}>
            {cancellingAgentRunId ? <LoaderCircle className="statusIcon" aria-hidden="true" /> : <Square aria-hidden="true" />}
          </button> : null}
          {!hasActiveAgentRun || draft.trim() || pendingAttachments.length || pendingUploadFiles.length ? <button className="workspaceSendButton" type="submit"
            aria-label={sendLabel} title={sendLabel} aria-busy={controlBusy || sending}>
            {sending ? <LoaderCircle className="statusIcon" aria-hidden="true" /> : <SendIcon aria-hidden="true" />}
          </button> : null}
        </div>
        {feedback}
      </div>
      <div className="workspaceComposerFooter">
        <ModelPicker groups={modelGroups} model={currentModel} value={modelId} onChange={onModelIdChange}
          thinkingMode={thinkingMode} onThinkingModeChange={onThinkingModeChange}
          disabled={!modelGroups.length || sending} />
      </div>
    </form>
  );
});
