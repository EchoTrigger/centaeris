import { useEffect, useEffectEvent, useState } from "react";
import { ApiError } from "../api";
import type { useTranslation } from "../i18n";
import { readCitationDetail, type CitationDetail, type CitationLocator } from "./citationDetail";
import type { CitationSummary } from "./citationSnapshot";

type CitationFile = readonly [CitationSummary, ...CitationSummary[]];
type VerifiedLocation = { citation: CitationSummary; detail: CitationDetail };
type FileResult = VerifiedLocation | { error: "unavailable" | "failed" };

export function groupCitationFiles(citations: readonly CitationSummary[]) {
  // Each inputRef in this run binds a captured file version, not a filename.
  const files = new Map<string, [CitationSummary, ...CitationSummary[]]>();
  for (const citation of citations) {
    const file = files.get(citation.inputRef);
    if (file) file.push(citation);
    else files.set(citation.inputRef, [citation]);
  }
  return [...files.values()];
}

async function readFirstLocation(file: CitationFile, signal: AbortSignal): Promise<FileResult | undefined> {
  let failed = false;
  for (const citation of file) {
    if (signal.aborted) return;
    try {
      return { citation, detail: await readCitationDetail(citation, signal) };
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 404)) failed = true;
    }
  }
  return { error: failed ? "failed" : "unavailable" };
}

export function useCitationFiles(files: readonly CitationFile[], enabled: boolean, seed?: VerifiedLocation) {
  const [results, setResults] = useState(() => new Map<string, FileResult>(seed ? [[seed.citation.citationId, seed]] : []));
  const [attempt, setAttempt] = useState(0);
  const pending = useEffectEvent(() => files.filter(([first]) => !results.has(first.citationId)));
  useEffect(() => {
    if (!enabled) return;
    void attempt;
    const controller = new AbortController();
    const requests = pending();
    let next = 0;
    async function load() {
      while (!controller.signal.aborted && next < requests.length) {
        const file = requests[next++];
        const result = await readFirstLocation(file, controller.signal);
        if (result && !controller.signal.aborted) setResults(previous => new Map(previous).set(file[0].citationId, result));
      }
    }
    void Promise.all(Array.from({ length: Math.min(4, requests.length) }, load));
    return () => controller.abort();
  }, [attempt, enabled]);
  const hasFailure = [...results.values()].some(result => "error" in result);
  const retry = () => {
    setResults(previous => new Map([...previous].filter(([, result]) => !("error" in result))));
    setAttempt(value => value + 1);
  };
  return { results, loading: results.size < files.length, hasFailure, retry };
}

export function locatorLabels(locator: CitationLocator, t: ReturnType<typeof useTranslation>["t"]): string[] {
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
  return labels;
}

export function citationLocationKey(locator: CitationLocator) {
  if (!("kind" in locator)) return "pageStart" in locator
    ? JSON.stringify(["pages", locator.pageStart, locator.pageEnd])
    : JSON.stringify(["lines", locator.startLine, locator.endLine]);
  switch (locator.kind) {
    case "textSpan": return JSON.stringify([locator.kind, locator.pageStart, locator.pageEnd,
      locator.startLine, locator.endLine, locator.startByte, locator.endByte]);
    case "pageRegion": return JSON.stringify([locator.kind, locator.page, locator.bbox]);
    case "tableCell": return JSON.stringify([locator.kind, locator.page, locator.tableId,
      locator.startRow, locator.endRow, locator.startColumn, locator.endColumn]);
  }
}
