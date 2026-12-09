import { ChevronDown } from "lucide-react";
import { useEffect, useEffectEvent, useId, useState } from "react";
import { ApiError } from "../api";
import { useTranslation } from "../i18n";
import { readCitationDetail, type CitationDetail, type CitationLocator, type ShowCitation } from "./citationDetail";
import type { CitationSummary } from "./citationSnapshot";

const DETAIL_REQUESTS_IN_FLIGHT = 4;

function locatorLabel(locator: CitationLocator, t: ReturnType<typeof useTranslation>["t"]): string {
  const pageStart = "page" in locator ? locator.page : "pageStart" in locator ? locator.pageStart : null;
  const pageEnd = "pageEnd" in locator ? locator.pageEnd : pageStart;
  const labels: string[] = [];
  if (pageStart != null && pageEnd != null) {
    labels.push(t(pageStart === pageEnd ? "answerSources.page" : "answerSources.pages", { start: pageStart, end: pageEnd }));
  }
  if ("startLine" in locator) {
    labels.push(t(locator.startLine === locator.endLine ? "answerSources.line" : "answerSources.lines", { start: locator.startLine, end: locator.endLine }));
  }
  if ("kind" in locator && locator.kind === "pageRegion") {
    const [left, top, right, bottom] = locator.bbox;
    labels.push(t("answerSources.region", { left, top, right, bottom }));
  }
  if ("kind" in locator && locator.kind === "tableCell") {
    labels.push(t("answerSources.tableCells", { ...locator }));
  }
  return labels.join(" · ");
}

type Sources = Readonly<{ citations: readonly CitationSummary[]; onShowCitation: ShowCitation }>;
type DetailResult = { detail: CitationDetail } | { error: "unavailable" | "failed" };

function AnswerSourceRows({ citations, onShowCitation, id }: Sources & { id: string }) {
  const { t } = useTranslation();
  const [results, setResults] = useState(() => new Map<string, DetailResult>());
  const [attempt, setAttempt] = useState(0);
  const pendingCitations = useEffectEvent(() => citations.filter(citation => !results.has(citation.citationId)));
  useEffect(() => {
    void attempt;
    const controller = new AbortController();
    const requests = pendingCitations();
    let next = 0;
    async function loadDetails() {
      while (!controller.signal.aborted && next < requests.length) {
        const citation = requests[next++];
        let result: DetailResult;
        try {
          result = { detail: await readCitationDetail(citation, controller.signal) };
        } catch (error) {
          result = { error: error instanceof ApiError && error.status === 404 ? "unavailable" : "failed" };
        }
        if (!controller.signal.aborted) setResults(previous => new Map(previous).set(citation.citationId, result));
      }
    }
    void Promise.all(Array.from({ length: Math.min(DETAIL_REQUESTS_IN_FLIGHT, requests.length) }, loadDetails));
    return () => controller.abort();
  }, [attempt]);

  const loading = results.size < citations.length;
  const hasFailure = [...results.values()].some(result => "error" in result);
  return <>
    {loading ? <p className="workspaceAnswerSourceStatus" role="status">{t("answerSources.loading")}</p> : null}
    <ul className="workspaceAnswerSourceList" aria-busy={loading}>
      {citations.map(citation => {
        const result = results.get(citation.citationId);
        if (!result) return null;
        const elementId = `${id}-${citation.citationId}`;
        if ("error" in result) return <li key={citation.citationId} className="workspaceAnswerSourceStatus">
          <span>{citation.displayName}</span><br />{t(`answerSources.${result.error}`)}
        </li>;
        const { detail } = result;
        const locator = locatorLabel(detail.locator, t);
        return <li key={citation.citationId}>
          <button type="button" className="workspaceAnswerSource" id={elementId} aria-labelledby={`${elementId}-name`}
            aria-describedby={`${elementId}-location`} onClick={() => onShowCitation(citation, { elementId }, detail)}>
            <span id={`${elementId}-name`}>{detail.displayName}</span>
            <span id={`${elementId}-location`} className="workspaceAnswerSourceMeta">{locator ? `${detail.originLabel} · ${locator}` : detail.originLabel}</span>
          </button>
        </li>;
      })}
    </ul>
    {hasFailure && !loading ? <button type="button" className="workspaceAnswerSourcesToggle" onClick={() => {
      setResults(previous => new Map([...previous].filter(([, result]) => "detail" in result)));
      setAttempt(value => value + 1);
    }}>{t("codePreview.retry")}</button> : null}
  </>;
}

export function TranscriptAnswerSources({ citations, onShowCitation }: Sources) {
  const { t } = useTranslation();
  const id = useId();
  const [expanded, setExpanded] = useState(false);
  return <div className="workspaceAnswerSources">
    <button type="button" className="workspaceAnswerSourcesToggle" aria-expanded={expanded} aria-controls={id} onClick={() => setExpanded(value => !value)}>
      {t("answerSources.consultedMaterials")}
      <ChevronDown aria-hidden="true" />
    </button>
    <div id={id} hidden={!expanded}>
      {expanded ? <AnswerSourceRows key={JSON.stringify(citations.map(citation => citation.citationId))} id={id} citations={citations} onShowCitation={onShowCitation} /> : null}
    </div>
  </div>;
}
