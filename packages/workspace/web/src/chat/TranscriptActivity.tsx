import { useEffect, useState, type ReactNode } from "react";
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
    ? formatWorkDuration(now - startedAtMs, t) : "";
  const waiting = activity === "waitingInput";
  const content = <>
    {active ? waiting ? <MessageCircleQuestion aria-hidden="true" /> : <span className="workspaceActivityDots" aria-hidden="true"><i /><i /><i /></span> : null}
    <span className="workspaceActivityTitle">{label || t(`transcriptActivity.${activity ?? "working"}`)}</span>
    {duration ? <span className="workspaceActivityDuration" aria-hidden="true">{duration}</span> : null}
    {onToggle ? <ChevronRight className={`workspaceActivityGroupChevron${expanded ? " isExpanded" : ""}`} aria-hidden="true" /> : null}
  </>;
  return onToggle ? <button type="button" className="workspaceTranscriptActivity" aria-expanded={expanded} onClick={onToggle}>{content}</button>
    : <div className="workspaceTranscriptActivity" role="status">{content}</div>;
}
