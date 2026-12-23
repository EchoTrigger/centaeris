import { createContext, Fragment, useId, type ReactNode } from "react";
import type { Nodes } from "mdast";
import { useTranslation } from "../i18n";
import type { InlineRange, ShowCitation } from "./citationDetail";
import { locatorLabels } from "./citationFiles";
import type { CitationSummary } from "./citationSnapshot";
import type { AnswerCitation } from "./transcriptCitations";
import { parseMarkdown } from "./markdown/parse";

export type AnswerSources = { sources: readonly AnswerCitation[]; onShowCitation: ShowCitation };
// Outside assistant prose Markdown is literal. An unbound answer hides markers
// while its snapshot is pending, unavailable, or has no selected sources.
export const AnswerCitations = createContext<AnswerSources | null | undefined>(undefined);

const marker = /\[\[cite:([^\[\]\r\n]*)\]\]/g;
const validRefs = /^S[1-9][0-9]*(?:,S[1-9][0-9]*)*$/;
const partialMarker = /(?:\[|\[\[(?:c|ci|cit|cite|cite:[^\[\]\r\n]*\]?)?)$/;

export function answerMarkdown(source: string, streaming: boolean) {
  const visible = streaming ? source.replace(partialMarker, "") : source;
  // Markdown emphasis and links can split malformed reserved text across
  // nodes. Remove those markers before parsing, preserving code examples.
  for (const [, refs] of visible.matchAll(marker)) {
    if (!validRefs.test(refs)) return stripMarkers(visible, true);
  }
  return visible;
}

export function pendingAnswerText(source: string) {
  return source.replace(marker, "");
}

export function copyAnswerText(source: string) {
  return stripMarkers(source, false);
}

function stripMarkers(source: string, keepValid: boolean) {
  if (!source.includes("[[cite:")) return source;
  const strip = (text: string) => text.replace(marker, (token, refs) => keepValid && validRefs.test(refs) ? token : "");
  if (!/[`~]|^(?: {4}|\t)/m.test(source)) return strip(source);
  let result = "";
  let start = 0;
  function visit(node: Nodes) {
    if ((node.type === "code" || node.type === "inlineCode") && node.position) {
      const from = node.position.start.offset!;
      const to = node.position.end.offset!;
      result += strip(source.slice(start, from)) + source.slice(from, to);
      start = to;
    } else if ("children" in node) node.children.forEach(visit);
  }
  visit(parseMarkdown(source).root);
  return result + strip(source.slice(start));
}

function citationTitle(displayName: string) {
  const stem = displayName.replace(/\.[a-z0-9]{1,8}$/i, "") || displayName;
  const chars = Array.from(stem);
  return chars.length <= 34 ? stem : `${chars.slice(0, 17).join("")}…${chars.slice(-13).join("")}`;
}

// A hard Markdown break between markers belongs to the citation run.
// Keep paragraph, list item, code and ordinary prose boundaries intact.
export function joinCitationBreaks(nodes: readonly Nodes[]) {
  const result: Nodes[] = [];
  for (let i = 0; i < nodes.length; i++) {
    const previous = result.at(-1);
    const next = nodes[i + 1];
    if (nodes[i].type === "break" && previous?.type === "text" && next?.type === "text"
      && /\[\[cite:[^\[\]\r\n]*\]\]$/.test(previous.value) && next.value.startsWith("[[cite:")) {
      result[result.length - 1] = { ...previous, value: previous.value + next.value };
      i++;
    } else result.push(nodes[i]);
  }
  return result;
}

function citationRanges(refs: string[], sources: readonly AnswerCitation[]) {
  const byRef = new Map(sources.map(row => [row.reference?.ref, row.citation]));
  const runs: CitationSummary[][] = [];
  for (const ref of new Set(refs)) {
    const citation = byRef.get(ref);
    if (!citation) continue;
    const run = runs.at(-1);
    if (citation.passage && run?.[0].passage && run[0].inputRef === citation.inputRef) run.push(citation);
    else runs.push([citation]);
  }
  return runs.flatMap(run => {
    const ranges: InlineRange[] = [];
    run.sort((a, b) => (a.passage?.startLine ?? 0) - (b.passage?.startLine ?? 0));
    for (const citation of run) {
      const last = ranges.at(-1);
      const next = citation.passage;
      if (next && last?.passage && next.pageStart === last.passage.pageStart && next.pageEnd === last.passage.pageEnd
        && next.startLine <= last.passage.endLine + 1) {
        last.passage.endLine = Math.max(last.passage.endLine, next.endLine);
        last.citations.push(citation);
      } else ranges.push({ passage: next && { ...next }, citations: [citation] });
    }
    return ranges;
  });
}

function CitationLinks({ refs, answer }: { refs: string[]; answer: AnswerSources }) {
  const id = useId();
  const { t } = useTranslation();
  const ranges = citationRanges(refs, answer.sources);
  const links = ranges.map((range, index) => {
    const { passage, citations } = range;
    const [citation] = citations;
    const previous = ranges[index - 1];
    const elementId = id + "-" + citation.citationId;
    const labels = passage ? locatorLabels(passage, t) : [];
    const sameFile = passage && previous?.passage && previous.citations[0].inputRef === citation.inputRef;
    const samePage = sameFile && previous.passage?.pageStart === passage.pageStart
      && previous.passage?.pageEnd === passage.pageEnd;
    const visible = samePage ? labels.slice(-1) : labels;
    return <button key={citation.citationId} type="button" className="markdownCitation" id={elementId}
      aria-label={[citation.displayName, ...labels].join(" · ")} title={citation.displayName}
      onClick={() => answer.onShowCitation(citation, { elementId, inline: true, range: citations.length > 1 ? range : undefined })}>
      {!sameFile && <bdi>{citationTitle(citation.displayName)}</bdi>}
      {visible.map((label, i) => <span key={label}>{!sameFile || i > 0 ? " · " : ""}{label}</span>)}
    </button>;
  });
  return <>{links}</>;
}

export function answerProse(value: string, answer: AnswerSources | null, render: (plain: string) => ReactNode) {
  const parts = [];
  let start = 0;
  const matches = [...value.matchAll(marker)];
  for (let i = 0; i < matches.length; i++) {
    const match = matches[i];
    const refs = validRefs.test(match[1]) ? match[1].split(",") : [];
    let end = match.index + match[0].length;
    while (i + 1 < matches.length && !value.slice(end, matches[i + 1].index).trim()) {
      const next = matches[++i];
      if (validRefs.test(next[1])) refs.push(...next[1].split(","));
      end = next.index + next[0].length;
    }
    const punctuation = value.slice(end).match(/^[。！？.!?，,；;：:]+/)?.[0] ?? "";
    parts.push(<Fragment key={match.index}>
      {render(value.slice(start, match.index) + punctuation)}
      {answer && <CitationLinks refs={refs} answer={answer} />}
    </Fragment>);
    start = end + punctuation.length;
  }
  if (!start) return render(value);
  return <>{parts}{render(value.slice(start))}</>;
}
