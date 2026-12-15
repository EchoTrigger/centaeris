import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { ChevronRight, MessageCircleQuestion } from "lucide-react";
import { useTranslation } from "../i18n";
import { formatWorkDuration } from "./workDuration";
import type { PresentationActivity } from "./workspacePresentationProtocol";

export type TranscriptActivityState = Exclude<PresentationActivity["activity"], "preserving"> | "stopping";

export function TranscriptActivity({ activity = "working", label, active = true, startedAtMs, expanded, onToggle }: Readonly<{
  activity?: TranscriptActivityState;
  label?: ReactNode;
  active?: boolean;
  startedAtMs?: number;
  expanded?: boolean;
  onToggle?(): void;
}>) {
  const { t } = useTranslation();
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!active || startedAtMs === undefined) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [active, startedAtMs]);
  const duration = active && startedAtMs !== undefined
    ? formatWorkDuration(now - startedAtMs) : "";
  const waiting = activity === "waitingInput";
  const status = waiting ? t("transcriptActivity.waitingInput")
    : activity === "retrying" ? "Retrying" : activity === "stopping" ? "Stopping"
    : activity === "thinking" ? "Thinking" : "Working";
  const quiet = !label && !onToggle && (activity === "working" || activity === "thinking");
  const title = useRef<HTMLSpanElement>(null);
  const previousTitle = useRef("");
  useLayoutEffect(() => {
    // A tool label can be a new React fragment on each stream update.
    const node = title.current;
    const text = node?.textContent ?? "";
    if (node && active && text !== previousTitle.current && typeof node.animate === "function"
      && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      node.animate([{ opacity: 0.12 }, { opacity: 1 }], { duration: 210, easing: "ease-out" });
    }
    previousTitle.current = text;
  });
  const content = <>
    {active ? waiting ? <MessageCircleQuestion aria-hidden="true" /> : <span className="workspaceActivityDots" aria-hidden="true"><i /><i /><i /><i /></span> : null}
    {!quiet ? <span ref={title} className="workspaceActivityTitle">{label ?? status}</span> : null}
    {duration ? <span className="workspaceActivityDuration" aria-hidden="true">{duration}</span> : null}
    {onToggle ? <ChevronRight className={`workspaceActivityGroupChevron${expanded ? " isExpanded" : ""}`} aria-hidden="true" /> : null}
  </>;
  return onToggle ? <button type="button" className="workspaceTranscriptActivity" aria-expanded={expanded} onClick={onToggle}>{content}</button>
    : <div className="workspaceTranscriptActivity" role="status" aria-label={quiet ? status : undefined}>{content}</div>;
}
