import type { ReactNode } from "react";
import { X } from "lucide-react";
import { useTranslation } from "../i18n";
import type { QueuedMessage } from "../shell/workspaceChatState";
import { TranscriptCopyAction } from "./TranscriptMessageMeta";

export function TranscriptQueuedMessage({ item, attachments, canSendNow, canContinue, busy, onSendNow, onContinue, onRemove }: {
  item: QueuedMessage;
  attachments?: ReactNode;
  canSendNow: boolean;
  canContinue: boolean;
  busy: boolean;
  onSendNow?(item: QueuedMessage): void;
  onContinue?(item: QueuedMessage): void;
  onRemove?(id: string): void;
}) {
  const { t } = useTranslation();
  const removable = item.state === "queued" || item.state === "paused";
  const status = busy && !removable ? "sending" : removable ? (item.state === "paused" || canContinue ? "paused" : "queued") : "unconfirmed";
  return <div className="workspaceTranscriptBlock workspaceTranscriptUser workspaceQueuedMessage" data-block-id={`local:${item.id}`}>
      {attachments}
      {item.text ? <div className="workspaceUserMessage">{item.text}</div> : null}
      <div className="workspaceQueuedActions">
        <span role="status" className={status === "queued" ? "srOnly" : undefined}>{t(`chatQueue.${status}`)}</span>
        {removable ? <div className="workspaceQueuedHoverActions">
          {item.text ? <TranscriptCopyAction text={item.text} /> : null}
          <button type="button" disabled={busy} onClick={() => onRemove?.(item.id)}
            aria-label={t("chatQueue.remove")} title={t("chatQueue.remove")}><X aria-hidden="true" /></button>
        </div> : null}
        {canSendNow ? <button type="button" onClick={() => onSendNow?.(item)} disabled={busy}>{t("chatQueue.sendNow")}</button> : null}
        {canContinue ? <button type="button" onClick={() => onContinue?.(item)} disabled={busy}>{t(item.state === "submitting" ? "chatQueue.check" : "chatQueue.continue")}</button> : null}
        {item.state === "supplement" && !canSendNow ? <button type="button" disabled={busy} onClick={() => onRemove?.(item.id)}>{t("chatQueue.dismiss")}</button> : null}
      </div>
  </div>;
}
