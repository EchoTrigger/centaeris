import { useEffect, useState } from "react";
import { apiJson } from "../api";
import { useTranslation } from "../i18n";
import { validateOperation } from "./sessionEvents";
import { isPresentationOperation } from "./workspacePresentationProtocol";
import { ToolCodePreview, toolLanguage } from "./ToolCodePreview";

export function operationDetailPath(sessionId: string, eventId: string) {
  return `/api/sessions/${encodeURIComponent(sessionId)}/presentation/operation?sourceEventId=${encodeURIComponent(eventId)}`;
}

export type DiffSource = { sessionId: string; eventId: string; index: number };

async function loadDiff({ sessionId, eventId, index }: DiffSource, preview: Record<string, unknown>, signal: AbortSignal) {
  const detail = await apiJson<unknown>(operationDetailPath(sessionId, eventId), { signal });
  if (!isPresentationOperation(detail) || detail.kind !== "result" || detail.sourceEventId !== eventId
    || detail.previewTruncated || detail.callId !== preview.callId || detail.toolName !== preview.toolName
    || detail.resultState !== preview.resultState) throw new Error("Invalid diff result");
  const full = validateOperation(detail.operations[index], detail.callId);
  if (full.toolName !== detail.toolName || full.resultState !== detail.resultState
    || full.path !== preview.path || full.added !== preview.added || full.removed !== preview.removed
    || typeof full.diffPreview !== "string") throw new Error("Invalid diff operation");
  return full.diffPreview;
}

export function DeferredDiff({ source, operation, path }: {
  source: DiffSource; operation: Record<string, unknown>; path: string;
}) {
  const { t } = useTranslation();
  const { sessionId, eventId, index } = source;
  const [content, setContent] = useState<string | null>();
  useEffect(() => {
    const controller = new AbortController();
    void loadDiff({ sessionId, eventId, index }, operation, controller.signal).then(
      diff => { if (!controller.signal.aborted) setContent(diff); },
      () => { if (!controller.signal.aborted) setContent(null); },
    );
    return () => controller.abort();
  }, [sessionId, eventId, index, operation]);

  if (content === undefined) return <span role="status">{t("transcriptBlockContent.loading")}</span>;
  if (content === null) return <span role="alert">{t("transcriptBlockContent.unableToLoadContent")}</span>;
  return <ToolCodePreview content={content} language={toolLanguage(path)} />;
}
