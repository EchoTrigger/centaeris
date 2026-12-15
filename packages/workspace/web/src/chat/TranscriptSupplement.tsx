import type { ReactNode } from "react";
import { TranscriptCopyAction } from "./TranscriptMessageMeta";
import { useTranslation } from "../i18n";

export function TranscriptSupplement({ text, blockId, attachments }: Readonly<{
  text: string;
  blockId: string;
  attachments?: ReactNode;
}>) {
  const { t } = useTranslation();
  return <div className="workspaceTranscriptBlock workspaceTranscriptUser" data-block-id={blockId}>
    {attachments}
    {text ? <div className="workspaceUserMessage">{text}</div> : null}
    <div className="workspaceUserMessageMeta transcriptMessageMeta">
      <span role="status">{t("chatQueue.accepted")}</span>
      {text ? <TranscriptCopyAction text={text} /> : null}
    </div>
  </div>;
}
