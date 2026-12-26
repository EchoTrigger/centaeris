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
  allowModelSwitch,
  allowSourceSwitch,
  resourcesReady,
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
  const hasContent = Boolean(draft.trim() || pendingAttachments.length || pendingUploadFiles.length);
  const showStop = hasActiveAgentRun && (!hasContent || sending);
  const actionLabel = showStop ? t("appRoute.stop") : sendLabel;
  const pending = showStop ? Boolean(cancellingAgentRunId) : sending;
  const SendIcon = enterStartsNewLine ? ArrowUp : CornerDownLeft;
  return (
    <form ref={formRef} className={`workspaceComposer ${isHome ? "shComposerHero" : ""}`} onSubmit={onSubmit}>
      <div className="workspaceComposerSurface">
        {selectedSourceIds.length || pendingAttachments.length || pendingUploadFiles.length ? (
          <div className="workspaceComposerAttachments" aria-label={t("appRoute.referenceMaterialsForThisConversation")}>
            {selectedSourceIds.length > 0 ? <ComposerSourceChips catalog={composerSources} ids={selectedSourceIds}
              disabled={sending} onChange={onSourceIdsChange} /> : null}
            {pendingAttachments.map((link) => (
              <AttachmentCard className="workspaceComposerAttachment" attachment={link} onPreview={() => onPreviewAttachment(link)} onRemove={() => onRemoveAttachment(link)} key={link.id} />
            ))}
            {pendingUploadFiles.map((file, index) => (
              <LocalAttachmentCard file={file} onRemove={() => onRemoveUpload(index)} key={localAttachmentKey(file)} />
            ))}
          </div>
        ) : null}
        <div className="workspaceComposerAdd">
          <ComposerAdd allowSourceSwitch={allowSourceSwitch} isHome={isHome} catalog={composerSources} ids={selectedSourceIds} onChange={onSourceIdsChange}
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
          {hasContent || showStop ? (
            <button className="workspaceSendButton" type={showStop ? "button" : "submit"}
              aria-label={actionLabel} title={actionLabel} aria-busy={controlBusy || pending} disabled={!showStop && !resourcesReady}
              onClick={showStop ? onCancelActiveAgentRun : undefined}>
              {pending ? <LoaderCircle className="statusIcon" aria-hidden="true" /> : <>
                <SendIcon className="composerSendIcon" aria-hidden="true" />
                <Square className="composerStopIcon" fill="currentColor" aria-hidden="true" />
              </>}
            </button>
          ) : null}
        </div>
        {feedback}
      </div>
      {allowModelSwitch && <div className="workspaceComposerFooter">
        <ModelPicker groups={modelGroups} model={currentModel} value={modelId} onChange={onModelIdChange}
          thinkingMode={thinkingMode} onThinkingModeChange={onThinkingModeChange}
          disabled={!modelGroups.length || sending} />
      </div>}
    </form>
  );
});
