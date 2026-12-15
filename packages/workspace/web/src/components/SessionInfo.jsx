import { useEffect, useId, useRef, useState } from "react";
import { ChevronRight, CodeXml, FileText, Image as ImageIcon } from "lucide-react";
import { useTranslation } from "../i18n";
import { apiJson } from "../api";
import { codePreviewCanRender } from "../chat/codePreviewFormats.mjs";
import { filePresentation } from "../chat/filePresentation.mjs";
import { useRevisionRefresh } from "../chat/useRevisionRefresh";
import { isPublishedArtifact } from "../chat/useTranscriptTurnMetadata";

function formatTokens(value) {
  if (value < 1000) return String(value);
  return Number((value / 1000).toFixed(value >= 100000 ? 0 : 1)) + "K";
}

const localTime = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });

function OutputIcon({ filename }) {
  if (/\.(png|jpe?g|webp|gif|svg|avif|bmp|tiff?)$/i.test(filename)) return <ImageIcon aria-hidden="true" />;
  if (/\.(md|markdown|txt|log)$/i.test(filename)) return <FileText aria-hidden="true" />;
  if (codePreviewCanRender(filename)) return <CodeXml aria-hidden="true" />;
  const { Icon } = filePresentation(filename);
  return <Icon aria-hidden="true" />;
}

function LoadError({ retry }) {
  const { t } = useTranslation();
  return <div role="alert">{t("sessionInfo.failed")} <button type="button" onClick={retry}>{t("agentChat.retry")}</button></div>;
}

export function ContextUsage({ sessionId, contextRevision, activeRunId = null }) {
  const { t } = useTranslation();
  const [snapshot, setSnapshot] = useState(null);
  const [failed, setFailed] = useState(false);
  const retry = useRevisionRefresh(sessionId, contextRevision, true, async signal => {
    try {
      const result = await apiJson(`/api/sessions/${encodeURIComponent(sessionId)}/context-usage`, { signal });
      if (result.schema !== "session.context_usage.v1" || result.sessionId !== sessionId) {
        throw new Error("session_context_usage_identity_mismatch");
      }
      if (signal.aborted) return;
      setSnapshot(result);
      setFailed(false);
    } catch {
      if (!signal.aborted) setFailed(true);
    }
  });
  const current = snapshot?.sessionId === sessionId ? snapshot : null;
  const usage = current?.contextUsage;
  const breakdown = usage?.breakdown;
  const updated = activeRunId && Number.isSafeInteger(usage?.updatedAt) ? new Date(usage.updatedAt) : null;
  // The API includes reserved headroom in usedTokens. Show that reservation separately.
  const used = usage ? usage.usedTokens - (breakdown?.autoCompactBufferTokens ?? 0) : 0;
  const percentage = tokens => usage.maxContextTokens ? 100 * tokens / usage.maxContextTokens : 0;
  const usedPercent = usage ? percentage(used) : 0;
  const segments = breakdown ? [
    [t("context.Messages"), breakdown.messageTokens, "messages"],
    [t("context.System tools"), breakdown.systemToolTokens, "system-tools"],
    [t("context.MCP tools"), breakdown.mcpToolTokens, "mcp-tools"],
    [t("context.System prompt"), breakdown.systemPromptTokens, "system-prompt"],
    [t("context.Skills"), breakdown.skillsTokens, "skills"],
    [t("sessionInfo.buffer"), breakdown.autoCompactBufferTokens, "buffer"],
    [t("context.Free space"), breakdown.freeSpaceTokens, "free"],
  ] : [];
  return <section className="workspaceContextUsagePanel">
    <h3>{t("sessionInfo.context")}</h3>
    {failed && <LoadError retry={retry} />}
    {!usage && !failed && <span>{current ? t("contextUsagePicker.waitingForTheFirstRequest") : t("agentChat.loading")}</span>}
    {usage && <>
      <header><strong>{t("sessionInfo.used", { percent: usedPercent < 1 ? 0 : Math.round(usedPercent) })}</strong>
        <span>{formatTokens(used)} / {formatTokens(usage.maxContextTokens)}</span>
      </header>
      <div className="workspaceContextUsageBar" aria-hidden="true">
        {segments.map(([, tokens, kind]) => tokens > 0 && <i key={kind} className={`is-${kind}`} style={{ flexGrow: tokens }} />)}
      </div>
      <div className="workspaceContextUsageRows">
        {segments.map(([label, tokens, kind]) => <div key={kind}>
          <i className={`is-${kind}`} /><span>{label}</span>
          <span>{formatTokens(tokens)}</span><strong>{percentage(tokens).toFixed(1)}%</strong>
        </div>)}
      </div>
      {breakdown?.mcpTools.length > 0 && <details className="workspaceContextMcpTools">
        <summary><ChevronRight aria-hidden="true" />{t("context.MCP tools")}<span>{breakdown.mcpTools.length}</span></summary>
        {breakdown.mcpTools.map(tool => <p key={JSON.stringify([tool.providerId, tool.name])}>
          <span><span>{tool.providerId} · </span>{tool.name}</span><strong>{formatTokens(tool.tokens)}</strong>
        </p>)}
      </details>}
      {!failed && updated && <p className="workspaceContextUpdate" title={updated.toLocaleString()}>
        {t("sessionInfo.updated", { time: localTime.format(updated) })} {usage.isCompacting
          ? t("sessionInfo.compacting") : t("sessionInfo.refresh")}
      </p>}
    </>}
  </section>;
}

function isSessionOutput(item) {
  return isPublishedArtifact(item) && typeof item.publishedAt === "string"
    && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/.test(item.publishedAt)
    && Number.isFinite(Date.parse(item.publishedAt));
}

async function readOutputs(sessionId, cursor, signal) {
  const query = cursor ? "?" + new URLSearchParams({ cursor }) : "";
  const page = await apiJson(`/api/sessions/${encodeURIComponent(sessionId)}/outputs${query}`, { signal });
  if (page.sessionId !== sessionId || !Array.isArray(page.outputs) || !page.outputs.every(isSessionOutput)
    || (page.nextCursor !== null && (typeof page.nextCursor !== "string" || !page.nextCursor || page.nextCursor === cursor))) {
    throw new Error("invalid_session_outputs");
  }
  return page;
}

function SessionOutputs({ sessionId, activeRunId, onShowArtifact }) {
  const { t } = useTranslation();
  const id = useId();
  const [page, setPage] = useState(null);
  const [failed, setFailed] = useState(false);
  const [moreState, setMoreState] = useState("idle");
  const pending = useRef(null);
  useEffect(() => () => pending.current?.abort(), []);
  const retry = useRevisionRefresh(sessionId, activeRunId || "", true, async signal => {
    try {
      const first = await readOutputs(sessionId, null, signal);
      if (signal.aborted) return;
      pending.current?.abort();
      setMoreState("idle");
      setFailed(false);
      setPage(previous => {
        if (first.nextCursor && previous?.outputs.length > first.outputs.length
          && first.outputs.every((item, index) => previous.outputs[index].artifactRef === item.artifactRef)) return previous;
        return first;
      });
    } catch {
      if (signal.aborted) return;
      pending.current?.abort();
      setPage(null);
      setMoreState("idle");
      setFailed(true);
    }
  });
  async function loadMore() {
    const controller = new AbortController();
    pending.current = controller;
    setMoreState("loading");
    try {
      const next = await readOutputs(sessionId, page.nextCursor, controller.signal);
      if (controller.signal.aborted) return;
      setPage({ outputs: [...page.outputs, ...next.outputs], nextCursor: next.nextCursor });
      setMoreState("idle");
    } catch {
      if (!controller.signal.aborted) setMoreState("error");
    }
  }
  if (!failed && !page?.outputs.length) return null;
  return <section className="workspaceSessionOutputs">
    <h3>{t("sessionInfo.outputs")}</h3>
    {failed && <LoadError retry={retry} />}
    {page?.outputs.map(artifact => {
      const published = new Date(artifact.publishedAt);
      const buttonId = id + artifact.artifactRef;
      const timeId = id + "time:" + artifact.artifactRef;
      return <button key={artifact.artifactRef} id={buttonId} type="button" title={artifact.filename}
        aria-label={artifact.filename} aria-describedby={timeId}
        onClick={event => onShowArtifact(artifact, { elementId: event.currentTarget.id })}>
        <OutputIcon filename={artifact.filename} /><span>{artifact.filename}</span>
        <time id={timeId} dateTime={artifact.publishedAt} title={published.toLocaleString()}>
          {localTime.format(published)}
        </time>
      </button>;
    })}
    {moreState === "error" ? <LoadError retry={loadMore} /> : page?.nextCursor && <button
      type="button" disabled={moreState === "loading"} onClick={loadMore}>
      {moreState === "loading" ? t("agentChat.loading") : t("sessionInfo.more")}
    </button>}
  </section>;
}

export function SessionInfo({ id, sessionId, floating, contextRevision, activeRunId, onShowArtifact }) {
  const { t } = useTranslation();
  return <aside id={id} aria-label={t("sessionInfo.title")} className={`workspaceSessionInfo ${floating ? "isFloating" : "isDocked"}`}>
    <ContextUsage sessionId={sessionId} contextRevision={contextRevision} activeRunId={activeRunId} />
    <SessionOutputs sessionId={sessionId} activeRunId={activeRunId} onShowArtifact={onShowArtifact} />
  </aside>;
}
