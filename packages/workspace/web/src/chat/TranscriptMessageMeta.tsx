import { useEffect, useRef, useState } from "react";
import { Check, Copy } from "lucide-react";
import { useTranslation } from "../i18n";
import type { TranscriptContentRef } from "./transcriptContract";
import { loadTranscriptContentRange } from "./transcriptContentRanges";
import { copyAnswerText } from "./AnswerCitations";
import "./transcript-message-meta.css";

type CopySource = Readonly<{
  text: string | null;
  reference?: TranscriptContentRef | null;
  sessionId?: string | null;
  projectionGeneration?: string | null;
  answer?: boolean;
}>;

export function TranscriptCopyAction({ text, reference, sessionId, projectionGeneration, answer = false, assistant = answer }: CopySource & { assistant?: boolean }) {
  const { t } = useTranslation();
  const [result, setResult] = useState<"idle" | "copying" | "copied" | "failed">("idle");
  const controllerRef = useRef<AbortController | null>(null);
  const resetTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => () => {
    controllerRef.current?.abort();
    if (resetTimerRef.current !== null) clearTimeout(resetTimerRef.current);
  }, []);

  const label = answer ? t("agentRunRow.copyAnswer") : t("agentRunRow.copy");

  async function copy() {
    if (controllerRef.current !== null) return;
    const controller = new AbortController();
    controllerRef.current = controller;
    if (resetTimerRef.current !== null) clearTimeout(resetTimerRef.current);
    setResult("copying");
    try {
      let content = text;
      if (content === null) {
        if (!reference || !sessionId || !projectionGeneration) throw new Error("message content unavailable");
        const parts: string[] = [];
        let offset = "0";
        // Read the authoritative raw source to its declared byte length. The
        // visible reader may still have only a prefix (and a bounded cache).
        while (BigInt(offset) < BigInt(reference.byteLength)) {
          const page = await loadTranscriptContentRange({ sessionId, projectionGeneration, reference }, offset, controller.signal);
          if (BigInt(page.endOffset) <= BigInt(offset)) throw new Error("message content made no progress");
          parts.push(page.content);
          offset = page.endOffset;
        }
        content = parts.join("");
      }
      controller.signal.throwIfAborted();
      await navigator.clipboard.writeText(assistant ? copyAnswerText(content) : content);
      if (controller.signal.aborted) return;
      setResult("copied");
      resetTimerRef.current = setTimeout(() => { setResult("idle"); resetTimerRef.current = null; }, 1600);
    } catch {
      if (!controller.signal.aborted) setResult("failed");
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
    }
  }

  return <>
    <button type="button" onClick={() => void copy()} aria-label={label} title={label} aria-busy={result === "copying"} aria-disabled={result === "copying"}>
      {result === "copied" ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
    </button>
    {result === "copied" ? <span className="transcriptMessageCopyStatus" role="status">{t("transcriptBlockContent.copied")}</span> : null}
    {result === "failed" ? <span className="transcriptMessageCopyError" role="alert">{t("transcriptBlockContent.copyFailed")}</span> : null}
  </>;
}

export function TranscriptMessageMeta({ observedAtMs, user = false, ...copySource }: CopySource & Readonly<{
  observedAtMs?: number;
  user?: boolean;
}>) {
  const { t, i18n } = useTranslation();
  const [, refreshTime] = useState(0);
  const timestamp = Number.isSafeInteger(observedAtMs) && Number(observedAtMs) >= 0
    && Number(observedAtMs) <= 8_640_000_000_000_000 ? new Date(Number(observedAtMs)) : null;
  const age = timestamp ? Date.now() - timestamp.getTime() : Infinity;
  const recent = user && age >= 0 && age < 60_000;
  useEffect(() => {
    if (!recent) return;
    const timer = setTimeout(() => refreshTime(value => value + 1), 60_000 - age);
    return () => clearTimeout(timer);
  }, [age, recent]);
  const time = timestamp && new Intl.DateTimeFormat(i18n.language, { hour: "2-digit", minute: "2-digit", hour12: false }).format(timestamp);
  return <div className={`${user ? "workspaceUserMessageMeta" : "workspaceAssistantMessageMeta"} transcriptMessageMeta`}>
    {timestamp ? <time dateTime={timestamp.toISOString()} title={new Intl.DateTimeFormat(i18n.language, { dateStyle: "medium", timeStyle: "short" }).format(timestamp)}>{recent ? t("transcriptBlockContent.justNow") : time}</time> : null}
    {copySource.text || copySource.reference ? <TranscriptCopyAction {...copySource} assistant={!user} /> : null}
  </div>;
}
