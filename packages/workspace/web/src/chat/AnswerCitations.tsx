import { createContext, Fragment, useId, type ReactNode } from "react";
import type { Nodes } from "mdast";
import type { ShowCitation } from "./citationDetail";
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

function CitationNumbers({ refs, answer }: { refs: string; answer: AnswerSources }) {
  const id = useId();
  return <>{[...new Set(refs.split(","))].map(ref => {
    const row = answer.sources.find(row => row.reference?.ref === ref);
    if (!row?.reference) return null;
    const { reference, citation } = row;
    const elementId = `${id}-${reference.number}`;
    return <sup key={ref}><button type="button" className="markdownCitation" id={elementId}
      aria-label={`${reference.number} · ${citation.displayName}`} title={citation.displayName}
      onClick={() => answer.onShowCitation(citation, { elementId }, undefined,
        answer.sources.map(row => row.citation).filter(item => item.inputRef === citation.inputRef))}>
      {reference.number}
    </button></sup>;
  })}</>;
}

export function answerProse(value: string, answer: AnswerSources | null, render: (plain: string) => ReactNode) {
  const parts = [];
  let start = 0;
  for (const match of value.matchAll(marker)) {
    const refs = match[1];
    parts.push(<Fragment key={match.index}>
      {render(value.slice(start, match.index))}
      {answer && validRefs.test(refs) ? <CitationNumbers refs={refs} answer={answer} /> : null}
    </Fragment>);
    start = match.index + match[0].length;
  }
  if (!start) return render(value);
  return <>{parts}{render(value.slice(start))}</>;
}
