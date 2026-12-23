import { apiJson } from "../api";
import { exact, type CitationSummary } from "./citationSnapshot";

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

export type InlineRange = { passage: CitationSummary["passage"]; citations: CitationSummary[] };

export type ShowCitation = (citation: CitationSummary, origin: { elementId: string; inline?: boolean; range?: InlineRange }, detail?: CitationDetail,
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

type PassageLine = { number: number; text: string; highlightStart: number | null; highlightEnd: number | null };

function validOffset(text: string, index: unknown): index is number {
  return typeof index === "number" && Number.isSafeInteger(index) && index >= 0 && index <= text.length
    && !/[\uDC00-\uDFFF]/.test(text.charAt(index));
}

export async function readCitationPassage(citation: CitationSummary, signal: AbortSignal): Promise<PassageLine[]> {
  const body = await apiJson<unknown>(`${citation.sourceUrl}/passage`, { signal, timeoutMs: 10000, cache: "no-store" });
  const passage = citation.passage;
  if (!passage || !exact(body, ["citationId", "lines"]) || body.citationId !== citation.citationId || !Array.isArray(body.lines)) {
    throw new Error("invalid citation passage");
  }
  let previous = 0;
  let first: number | undefined;
  let last: number | undefined;
  for (const line of body.lines) {
    if (!exact(line, ["number", "text", "highlightStart", "highlightEnd"])) throw new Error("invalid passage line");
    const { number, text, highlightStart, highlightEnd } = line;
    if (typeof text !== "string" || typeof number !== "number" || !Number.isSafeInteger(number) || number <= previous) {
      throw new Error("invalid passage line");
    }
    previous = number;
    if (highlightStart === null && highlightEnd === null) continue;
    if (!validOffset(text, highlightStart) || !validOffset(text, highlightEnd) || highlightStart >= highlightEnd) {
      throw new Error("invalid passage highlight");
    }
    first ??= number;
    last = number;
  }
  if (first !== passage.startLine || last !== passage.endLine) throw new Error("citation passage mismatch");
  return body.lines as PassageLine[];
}

export type PreviewLine = { number: number; text: string; highlights: [number, number][] };

export async function readInlinePassage(citation: CitationSummary, signal: AbortSignal, range?: InlineRange) {
  const citations = range?.citations ?? [citation];
  const rows = new Map<number, PreviewLine>();
  // Each request still verifies its own citation. Limit concurrent reads for dense answers.
  for (let i = 0; i < citations.length; i += 4) {
    signal.throwIfAborted();
    const windows = await Promise.all(citations.slice(i, i + 4).map(item => readCitationPassage(item, signal)));
    for (const lines of windows) {
      for (const { number, text, highlightStart, highlightEnd } of lines) {
        const row = rows.get(number) ?? { number, text, highlights: [] };
        rows.set(number, row);
        // Context can be clipped at a window boundary. Only use offsets on their own text.
        if (highlightStart === null || highlightEnd === null) continue;
        if (row.highlights.length && row.text !== text) throw new Error("inconsistent citation line");
        row.text = text;
        row.highlights.push([highlightStart, highlightEnd]);
      }
    }
  }
  const lines = [...rows.values()].sort((a, b) => a.number - b.number);
  return { kind: "passage", lines, passage: range?.passage ?? citation.passage };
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
