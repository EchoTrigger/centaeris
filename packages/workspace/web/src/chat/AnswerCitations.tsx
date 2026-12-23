import { createContext, Fragment, useId, type ReactNode } from "react";
import type { Nodes } from "mdast";
import { useTranslation } from "../i18n";
import type { ShowCitation } from "./citationDetail";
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

function CitationLinks({ refs, answer }: { refs: string; answer: AnswerSources }) {
  const id = useId();
  const { t } = useTranslation();
  let previous: CitationSummary | undefined;
  const links = [...new Set(refs.split(","))].map(ref => {
    const row = answer.sources.find(row => row.reference?.ref === ref);
    if (!row?.reference) return null;
    const { reference, citation } = row;
    const elementId = `${id}-${reference.number}`;
    const labels = citation.passage ? locatorLabels(citation.passage, t) : [];
    const sameFile = citation.passage && previous?.inputRef === citation.inputRef;
    const samePage = sameFile && previous?.passage?.pageStart === citation.passage?.pageStart
      && previous?.passage?.pageEnd === citation.passage?.pageEnd;
    const visible = samePage ? labels.slice(-1) : labels;
    previous = citation;
    return <button key={ref} type="button" className="markdownCitation" id={elementId}
      aria-label={[citation.displayName, ...labels].join(" · ")} title={citation.displayName}
      onClick={() => answer.onShowCitation(citation, { elementId, inline: true })}>
      {!sameFile && <bdi>{citationTitle(citation.displayName)}</bdi>}
      {visible.map((label, i) => <span key={label}>{!sameFile || i > 0 ? " · " : ""}{label}</span>)}
    </button>;
  });
  return links.some(Boolean) ? <span className="markdownCitationLinks">{links}</span> : null;
}

export function answerProse(value: string, answer: AnswerSources | null, render: (plain: string) => ReactNode) {
  const parts = [];
  let start = 0;
  for (const match of value.matchAll(marker)) {
    const refs = match[1];
    const end = match.index + match[0].length;
    const punctuation = value.slice(end).match(/^[。！？.!?，,；;：:]+/)?.[0] ?? "";
    parts.push(<Fragment key={match.index}>
      {render(value.slice(start, match.index) + punctuation)}
      {answer && validRefs.test(refs) ? <CitationLinks refs={refs} answer={answer} /> : null}
    </Fragment>);
    start = end + punctuation.length;
  }
  if (!start) return render(value);
  return <>{parts}{render(value.slice(start))}</>;
}
