import { apiJson } from "../api";
import type { CitationSummary } from "./citationSnapshot";

type PageRange = { pageStart: number; pageEnd: number };
type LineRange = { startLine: number; endLine: number };

export type CitationLocator = PageRange | LineRange
  | ({ kind: "textSpan"; pageStart?: number | null; pageEnd?: number | null; startByte: number; endByte: number } & LineRange)
  | { kind: "pageRegion"; page: number; bbox: [number, number, number, number] }
  | { kind: "tableCell"; page: number; tableId: string; startRow: number; endRow: number; startColumn: number; endColumn: number };

export type CitationDetail = Readonly<{
  displayName: string;
  originLabel: string;
  locator: CitationLocator;
  previewUrl: string;
}>;

export type ShowCitation = (citation: CitationSummary, origin: { elementId: string }, detail?: CitationDetail,
  locations?: readonly CitationSummary[]) => void;

export type CitationNavigation = Readonly<{
  citations: readonly CitationSummary[];
  initial?: { citation: CitationSummary; detail: CitationDetail };
  allowDownload: boolean;
}>;

function isRange(start: unknown, end: unknown, minimum = 1) {
  return typeof start === "number" && typeof end === "number"
    && Number.isSafeInteger(start) && Number.isSafeInteger(end) && start >= minimum && end >= start;
}

function validLocator(locator: CitationLocator) {
  if (!locator || typeof locator !== "object") return false;
  if (!("kind" in locator)) {
    return "pageStart" in locator ? isRange(locator.pageStart, locator.pageEnd) : isRange(locator.startLine, locator.endLine);
  }
  switch (locator.kind) {
    case "textSpan":
      return isRange(locator.startLine, locator.endLine)
        && ((locator.pageStart == null && locator.pageEnd == null) || isRange(locator.pageStart, locator.pageEnd));
    case "pageRegion":
      return isRange(locator.page, locator.page) && Array.isArray(locator.bbox) && locator.bbox.length === 4
        && isRange(locator.bbox[0], locator.bbox[2], 0) && isRange(locator.bbox[1], locator.bbox[3], 0);
    case "tableCell":
      return isRange(locator.page, locator.page) && typeof locator.tableId === "string" && locator.tableId.length > 0
        && isRange(locator.startRow, locator.endRow, 0) && isRange(locator.startColumn, locator.endColumn, 0);
    default:
      return false;
  }
}

type CitationDetailResponse = CitationDetail & Pick<CitationSummary, "citationId" | "inputRef" | "sourceUrl"> & { downloadUrl?: string };

export async function readCitationDetail(citation: CitationSummary, signal: AbortSignal, { includeDownload = false } = {}): Promise<CitationDetail & { downloadUrl?: string }> {
  const { citation: detail } = await apiJson<{ citation: CitationDetailResponse }>(
    citation.sourceUrl, { signal, timeoutMs: 10000, cache: "no-store" },
  );
  if (detail?.citationId !== citation.citationId || detail.inputRef !== citation.inputRef
    || detail.sourceUrl !== citation.sourceUrl || detail.previewUrl !== `${citation.sourceUrl}/preview`
    || typeof detail.displayName !== "string" || !detail.displayName
    || typeof detail.originLabel !== "string" || !detail.originLabel || !validLocator(detail.locator)) {
    throw new Error("invalid citation detail");
  }
  const { displayName, originLabel, locator, previewUrl, downloadUrl } = detail;
  if (includeDownload && typeof downloadUrl === "string"
      && (downloadUrl === `${citation.sourceUrl}/download` || /^\/api\/(source-objects|artifacts)\/[^/?#]+\/download$/.test(downloadUrl))) {
    return { displayName, originLabel, locator, previewUrl, downloadUrl };
  }
  return { displayName, originLabel, locator, previewUrl };
}
