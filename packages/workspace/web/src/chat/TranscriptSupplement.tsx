import type { ReactNode } from "react";
import { Redo2 } from "lucide-react";
import { useTranslation } from "../i18n";

export function TranscriptSupplement({ children, blockId, attachments }: Readonly<{
  children: ReactNode;
  blockId?: string;
  attachments?: ReactNode;
}>) {
  const { t } = useTranslation();
  return <div className="workspaceTranscriptBlock workspaceTranscriptUser workspaceSupplement" data-block-id={blockId}>
    <div className="workspaceSupplementHeading"><Redo2 aria-hidden="true" /><span>{t("chat.steer")}</span></div>
    {attachments}
    {children ? <div className="workspaceUserMessage">{children}</div> : null}
  </div>;
}
