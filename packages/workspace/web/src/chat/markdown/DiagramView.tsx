import { Maximize2, Minus, Plus, Scan, X } from "lucide-react";
import { memo, useCallback, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "../../i18n";

type Size = { width: number; height: number };

const Drawing = memo(function Drawing({ svg, inline }: { svg: string; inline?: boolean }) {
  const { t } = useTranslation();
  const host = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (!svg) return;
    const image = host.current?.querySelector("svg");
    const width = image?.viewBox?.baseVal.width;
    if (!image || !width) return;
    // Preserve 12px out of Mermaid's 16px labels. Gantt axes already start at 12px.
    const grids = image.querySelectorAll(".grid");
    if (inline) image.style.minWidth = width * (grids.length ? 1 : 0.75) + "px";
    for (const grid of grids) {
      let right = -Infinity;
      const ticks = [...grid.querySelectorAll<SVGTextElement>(".tick text")];
      const bounds = ticks.map(tick => tick.getBoundingClientRect());
      for (const [index, tick] of ticks.entries()) {
        if (bounds[index].left < right) tick.style.visibility = "hidden";
        else right = bounds[index].right + 6;
      }
    }
  }, [svg, inline]);
  return <div ref={host} className={inline ? "markdownMermaid" : "diagramDrawing"} role="img" aria-label={t("markdown.diagram")} dangerouslySetInnerHTML={{ __html: svg }} />;
});

function DiagramViewer({ svg, size, onClose }: { svg: string; size: Size; onClose: () => void }) {
  const { t } = useTranslation();
  const dialog = useRef<HTMLDialogElement>(null);
  const viewport = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLDivElement>(null);
  const drag = useRef<{ x: number; y: number } | null>(null);
  const [percent, setPercent] = useState(100);

  const zoom = useCallback((target: number | "fit", x?: number, y?: number) => {
    const area = viewport.current!;
    const drawing = canvas.current!;
    const fit = Math.min(area.clientWidth / size.width, area.clientHeight / size.height);
    const scale = target === "fit" ? fit : Math.max(Math.min(fit, 0.1), Math.min(Math.max(5, fit), target));
    const frame = area.getBoundingClientRect();
    const old = drawing.getBoundingClientRect();
    const anchorX = x ?? frame.left + area.clientWidth / 2;
    const anchorY = y ?? frame.top + area.clientHeight / 2;
    const u = target === "fit" ? 0.5 : (anchorX - old.left) / old.width;
    const v = target === "fit" ? 0.5 : (anchorY - old.top) / old.height;
    drawing.style.width = size.width * scale + "px";
    drawing.style.height = size.height * scale + "px";
    const next = drawing.getBoundingClientRect();
    area.scrollBy(next.left + u * next.width - anchorX, next.top + v * next.height - anchorY);
    setPercent(Math.round(scale * 100));
  }, [size]);

  const zoomBy = useCallback((factor: number, x?: number, y?: number) => {
    zoom(canvas.current!.getBoundingClientRect().width / size.width * factor, x, y);
  }, [zoom, size.width]);

  useLayoutEffect(() => {
    const modal = dialog.current!;
    const area = viewport.current!;
    modal.showModal();
    const wheel = (event: WheelEvent) => {
      event.preventDefault();
      event.stopPropagation();
      if (event.deltaY) zoomBy(event.deltaY < 0 ? 1.2 : 1 / 1.2, event.clientX, event.clientY);
    };
    area.addEventListener("wheel", wheel, { passive: false });
    const resize = () => zoom("fit");
    window.addEventListener("resize", resize);
    zoom("fit");
    return () => {
      window.removeEventListener("resize", resize);
      area.removeEventListener("wheel", wheel);
      modal.close();
    };
  }, [zoom, zoomBy]);

  return createPortal(<dialog ref={dialog} className="diagramViewer" aria-label={t("markdown.diagram")} onCancel={event => { event.preventDefault(); onClose(); }}>
    <div className="diagramControls">
      <button type="button" aria-label={t("officePreview.zoomOut")} onClick={() => zoomBy(1 / 1.2)}><Minus /></button>
      <button type="button" title={t("markdown.actualSize")} aria-label={t("markdown.actualSize")} onClick={() => zoom(1)}>{percent}%</button>
      <button type="button" aria-label={t("officePreview.zoomIn")} onClick={() => zoomBy(1.2)}><Plus /></button>
      <button type="button" title={t("markdown.fitDiagram")} aria-label={t("markdown.fitDiagram")} onClick={() => zoom("fit")}><Scan /></button>
      <button type="button" aria-label={t("workspaceContextPanel.close")} onClick={onClose}><X /></button>
    </div>
    <div className="diagramViewport" ref={viewport}
      onPointerDown={event => {
        if (!event.isPrimary || event.button !== 0) return;
        const area = event.currentTarget;
        area.setPointerCapture(event.pointerId);
        drag.current = { x: event.clientX + area.scrollLeft, y: event.clientY + area.scrollTop };
      }}
      onPointerMove={event => {
        if (!drag.current || !event.currentTarget.hasPointerCapture(event.pointerId)) return;
        event.currentTarget.scrollTo(drag.current.x - event.clientX, drag.current.y - event.clientY);
      }}
      onLostPointerCapture={() => { drag.current = null; }}>
      <div ref={canvas}><Drawing svg={svg} /></div>
    </div>
  </dialog>, document.body);
}

export function DiagramView({ svg, toolbar }: { svg: string; toolbar: HTMLDivElement | null }) {
  const { t } = useTranslation();
  const host = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState<{ size: Size; space: Size; left: number; svg: string } | null>(null);
  const expand = () => {
    const image = host.current?.querySelector("svg");
    const box = image?.viewBox?.baseVal;
    if (!image || !box?.width || !box.height) return;
    const { width, height } = image.getBoundingClientRect();
    setExpanded({ size: { width: box.width, height: box.height }, space: { width, height }, left: image.parentElement!.scrollLeft, svg });
  };
  const scrollLeft = useRef(0);
  useLayoutEffect(() => {
    if (expanded) scrollLeft.current = expanded.left;
    else host.current!.firstElementChild!.scrollLeft = scrollLeft.current;
  }, [expanded]);
  return <div ref={host}>
    {toolbar && createPortal(<button type="button" className="markdownCodeAction" title={t("markdown.expandDiagram")} aria-label={t("markdown.expandDiagram")} onClick={expand}><Maximize2 aria-hidden="true" /></button>, toolbar)}
    {expanded ? <>
      <div className="markdownMermaid" aria-hidden="true"><div style={expanded.space} /></div>
      <DiagramViewer size={expanded.size} svg={expanded.svg} onClose={() => setExpanded(null)} />
    </> : <Drawing svg={svg} inline />}
  </div>;
}
