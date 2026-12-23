
import { useTranslation } from "../i18n";
import { Download, FileText, PanelRight, X } from "lucide-react";
import { useId, useLayoutEffect, useRef, useState } from "react";
import { apiUrl } from "../api";
import { DocumentPreview } from "./DocumentPreview";
import { TextFilePreview } from "./TextFilePreview";
import { CitationPassagePreview } from "./CitationPassagePreview";
import { CitationLocationPicker } from "../chat/CitationLocationPicker";
import { AgentGridMark } from "../chat/SessionSubagentPresentation";
import { SessionSubagentPreview } from "../chat/SessionSubagentPreview";

export function WorkspacePreviewToggle({ panelId, open, onToggle, ref }) {
  const { t } = useTranslation();
  const label = t(open ? "workspaceContextPanel.hideSidebar" : "workspaceContextPanel.showSidebar");
  return (
    <button ref={ref} className="workspacePanelToggle workspaceRightSidebarToggle" type="button"
      onClick={onToggle} aria-controls={panelId} aria-expanded={open} aria-label={label} title={label}>
      <PanelRight aria-hidden="true" />
    </button>
  );
}

function PreviewResizeHandle({ browserWidthPx, onBrowserWidthChange }) {
  const { t } = useTranslation();
  const [drag, setDrag] = useState(null);
  const handleRef = useRef(null);
  const [geometry, setGeometry] = useState({ width: browserWidthPx ?? 270, min: 270, max: 270 });
  useLayoutEffect(() => {
    const panel = handleRef.current.parentElement;
    const workbench = panel.closest(".workspaceWorkbench");
    const region = workbench?.querySelector(".workspaceChatColumn") || workbench;
    const measure = () => {
      const stacked = workbench && (getComputedStyle(workbench).display !== "grid" || getComputedStyle(panel).gridColumnStart !== "3");
      const available = stacked ? region.getBoundingClientRect().width - 32 : Math.min(window.innerWidth * 0.75, region ? region.getBoundingClientRect().width + panel.getBoundingClientRect().width - 320 : window.innerWidth * 0.75);
      const max = Math.max(0, Math.floor(available));
      const min = Math.min(max, 270);
      const width = panel.getBoundingClientRect().width;
      setGeometry(previous => previous.width === width && previous.min === min && previous.max === max ? previous : { width, min, max });
    };
    const observer = new ResizeObserver(measure);
    observer.observe(panel);
    if (workbench) observer.observe(workbench);
    if (region && region !== workbench) observer.observe(region);
    measure();
    return () => observer.disconnect();
  }, []);
  const changeWidth = width => onBrowserWidthChange(Math.min(geometry.max, Math.max(geometry.min, width)));
  const moveResizeHandle = event => {
    if (drag?.pointerId === event.pointerId) changeWidth(drag.widthPx + drag.clientX - event.clientX);
  };
  const endResize = event => {
    if (drag?.pointerId === event.pointerId) setDrag(null);
  };
  return (
    <div
      ref={handleRef}
      className="workspaceContextPanelResizeHandle"
      data-resizing={drag ? "" : undefined}
      role="separator"
      aria-label={t("workspaceContextPanel.resizePreviewPanel")}
      aria-orientation="vertical"
      aria-valuemin={geometry.min}
      aria-valuemax={geometry.max}
      aria-valuenow={geometry.width}
      tabIndex={0}
      onKeyDown={(event) => {
        if (event.key === "ArrowLeft") changeWidth(geometry.width + 16);
        else if (event.key === "ArrowRight") changeWidth(geometry.width - 16);
        else return;
        event.preventDefault();
      }}
      onPointerDown={(event) => {
        if (event.button !== 0 || drag) return;
        setDrag({ pointerId: event.pointerId, clientX: event.clientX, widthPx: geometry.width });
        event.currentTarget.setPointerCapture(event.pointerId);
      }}
      onPointerMove={moveResizeHandle}
      onPointerUp={(event) => {
        moveResizeHandle(event);
        endResize(event);
      }}
      onPointerCancel={endResize}
      onLostPointerCapture={endResize}
    />
  );
}

function PreviewPanel({ panel, subagentsRevision, onCitationLocationChange, onClose }) {
  const { t } = useTranslation();
  const isSubagent = panel.mode === "subagentPreview";
  const tabId = useId();
  const contentId = useId();
  const previewBodyRef = useRef(null);
  useLayoutEffect(() => {
    if (panel.status !== "ready" || !panel.citationId) return;
    const body = previewBodyRef.current;
    if (panel.preview.kind === "passage") {
      const marks = body.querySelectorAll("mark");
      if (!marks.length) return;
      // A fast response may arrive before the opening panel has its final
      // width (or height on mobile). Follow reflow only during that transition.
      const observer = new ResizeObserver(center);
      function center() {
        const top = marks[0].getBoundingClientRect().top;
        const bottom = marks[marks.length - 1].getBoundingClientRect().bottom;
        const inset = Math.max(16, (body.clientHeight - (bottom - top)) / 2);
        body.scrollTop += top - body.getBoundingClientRect().top - inset;
        if (Number(getComputedStyle(body).getPropertyValue("--workspace-preview-progress")) >= 0.999) observer.disconnect();
      }
      observer.observe(body);
      center();
      return () => observer.disconnect();
    }
    if (panel.preview.kind !== "text") return;
    const mark = body?.querySelector(".documentTextPreview > pre > mark");
    if (mark) body.scrollTop += mark.getBoundingClientRect().top - body.getBoundingClientRect().top - 16;
  }, [panel]);
  return (
    <div className="workspaceFilePreviewPanel">
      <header className="workspaceContextPanelHeader">
        <div className="filePreviewTab">
          <div className="filePreviewTabs" role="tablist" aria-label={t(isSubagent ? "sessionSubagent.conversations" : "workspaceContextPanel.filePreview")}>
            <button type="button" id={tabId} role="tab" aria-selected="true" aria-controls={contentId} title={panel.displayName}
              aria-keyshortcuts="Delete" onKeyDown={(event) => {
                if (event.key === "Delete") {
                  event.preventDefault();
                  onClose();
                }
              }}>
              {isSubagent ? <AgentGridMark seed={panel.agent.childSessionId} /> : <FileText aria-hidden="true" />}
              <span>{panel.displayName}</span>
            </button>
          </div>
          <button className="filePreviewTabClose" type="button" onClick={onClose}
            aria-label={t("workspaceContextPanel.closeTabValue", { value1: panel.displayName })} title={t("workspaceContextPanel.closeTab")}>
            <X aria-hidden="true" />
          </button>
        </div>
        <div className="filePreviewActions">
          {panel.downloadUrl ? (
            <a href={apiUrl(panel.downloadUrl)} aria-label={t("workspaceContextPanel.downloadValue", { value1: panel.displayName })} title={t("workspaceContextPanel.download")}>
              <Download aria-hidden="true" />
            </a>
          ) : null}
        </div>
      </header>
      <div className="filePreviewLayout" id={contentId} role="tabpanel" aria-labelledby={tabId} tabIndex={0}>
        {panel.citationNavigation && onCitationLocationChange ? <CitationLocationPicker
          key={`${panel.origin.elementId}:${panel.citationNavigation.citations[0].citationId}`} navigation={panel.citationNavigation}
          currentId={panel.citationId} onChange={onCitationLocationChange} /> : null}
        {isSubagent ? <SessionSubagentPreview key={`${panel.sessionId}:${panel.agent.runtimeJobId}`}
          sessionId={panel.sessionId} agent={panel.agent} revision={subagentsRevision} /> : null}
        {panel.status === "loading" ? <div className="filePreviewState" role="status">{t("workspaceContextPanel.loadingReferenceFile")}</div> : null}
        {panel.status === "error" ? <div className="filePreviewState isError" role="alert">{panel.error}</div> : null}
        {panel.status === "ready" ? (
          <div className="filePreviewBody" ref={previewBodyRef}>
            {panel.preview.kind === "passage" ? <CitationPassagePreview title={panel.displayName}
              lines={panel.preview.lines} passage={panel.preview.passage} /> : null}
            {panel.preview.kind === "text" ? <TextFilePreview content={panel.preview.content} contentType={panel.preview.contentType} title={panel.displayName} locator={panel.locator} renderMarkdown={!panel.locator} /> : null}
            {panel.preview.kind === "pdf" ? <iframe src={panel.preview.src} title={panel.displayName} /> : null}
            {panel.preview.kind === "office" ? <DocumentPreview src={panel.preview.src} title={panel.displayName} /> : null}
            {panel.preview.kind === "image" ? <img src={panel.preview.src} alt={panel.displayName} /> : null}
            {panel.preview.kind === "unsupported" ? (
              <div className="filePreviewState">{t("workspaceContextPanel.inlinePreviewIsUnavailableForThisFileTypeUse")}</div>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

export function WorkspaceContextPanel({ id, panel, open, subagentsRevision = "0", browserWidthPx, onBrowserWidthChange, onCitationLocationChange = undefined, onClose }) {
  const { t } = useTranslation();
  return <aside id={id} className="workspaceContextPanel" aria-label={t(panel.mode === "subagentPreview" ? "sessionSubagent.conversations" : "workspaceContextPanel.filePreview")}
    inert={!open} aria-hidden={!open}>
    {panel.mode === "filePreview" || panel.mode === "subagentPreview" ? <>
      <PreviewResizeHandle browserWidthPx={browserWidthPx} onBrowserWidthChange={onBrowserWidthChange} />
      <PreviewPanel panel={panel} subagentsRevision={subagentsRevision} onCitationLocationChange={onCitationLocationChange} onClose={onClose} />
    </> : null}
  </aside>;
}
