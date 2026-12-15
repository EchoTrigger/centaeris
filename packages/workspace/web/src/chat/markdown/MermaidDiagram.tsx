import { memo, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "../../i18n";
import { useResolvedTheme } from "../../theme";
import { HighlightedTranscriptText } from "../TranscriptSearchHighlight";
import { DiagramView } from "./DiagramView";
import { renderMermaid } from "./renderMermaid";

type Request = { code: string; dark: boolean; streaming: boolean; ganttWidth?: number };
type Result = Request & { svg: string | null };

export default memo(function MermaidDiagram({ code, streaming, toolbar }: { code: string; streaming: boolean; toolbar: HTMLDivElement | null }) {
  const host = useRef<HTMLDivElement>(null);
  const gantt = /^\s*gantt\b/im.test(code);
  const [width, setWidth] = useState(0);
  useLayoutEffect(() => {
    const container = host.current;
    if (!gantt || !container) return;
    const measure = () => setWidth(Math.max(640, container.clientWidth - 32));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(container);
    return () => observer.disconnect();
  }, [gantt]);
  const ganttWidth = gantt ? width : undefined;
  const { t } = useTranslation();
  const dark = useResolvedTheme() === "dark";
  const [result, setResult] = useState<Result | null>(null);
  const latest = useRef<Request | null>(null);
  const running = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; latest.current = null; };
  }, []);
  useEffect(() => {
    if (ganttWidth === 0) return;
    latest.current = { code, dark, streaming, ganttWidth };
    if (running.current) return;
    const drawLatest = async () => {
      running.current = true;
      try {
        while (mounted.current && latest.current) {
          const request = latest.current;
          try {
            const svg = await renderMermaid(request.code, request.dark, () => !mounted.current, request.ganttWidth);
            if (mounted.current && latest.current === request) setResult({ ...request, svg });
          } catch {
            if (mounted.current && latest.current === request) setResult(previous => request.streaming && previous?.svg && request.dark === previous.dark && request.code.startsWith(previous.code)
              ? previous : { ...request, svg: null });
          }
          if (latest.current === request) break;
        }
      } finally { running.current = false; }
    };
    void drawLatest();
  }, [code, dark, streaming, ganttWidth]);
  const current = result?.dark === dark && (result.code === code || (streaming && code.startsWith(result.code)));
  return <div ref={host} className="markdownDiagramHost">{current && result.svg
    ? <DiagramView svg={result.svg} toolbar={toolbar} />
    : <>
      <pre className="markdownCode"><code><HighlightedTranscriptText text={code} /></code></pre>
      {!streaming && current && result.svg === null ? <p className="markdownDiagramError" role="status">{t("markdown.mermaidError")}</p> : null}
    </>}</div>;
});
