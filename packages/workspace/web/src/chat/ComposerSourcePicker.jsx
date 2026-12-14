import { Popover } from "@centaeris/ui/primitives/popover";
import { LibraryBig, LoaderCircle, Paperclip, Plus, Search, X } from "lucide-react";
import { useCallback, useId, useRef, useState } from "react";
import { useTranslation } from "../i18n";
import { MAX_CHAT_SOURCE_IDS } from "../shell/workspaceChatState";

function SourceChip({ label, disabled, onRemove }) {
  const { t } = useTranslation();
  return <li className="workspaceComposerSourceChip">
    <LibraryBig aria-hidden="true" />
    <span className="workspaceComposerSourceChipText" title={label}>{label}</span>
    <button type="button" disabled={disabled} onClick={onRemove} aria-label={t("composerSources.remove", { name: label })}>
      <X aria-hidden="true" />
    </button>
  </li>;
}

export function ComposerSourceChips({ catalog, ids, disabled, onChange }) {
  const { t } = useTranslation();
  function removeSource(event, id) {
    const row = event.currentTarget.closest("li");
    const sibling = row?.nextElementSibling ?? row?.previousElementSibling;
    const { form } = event.currentTarget;
    const trigger = form?.elements.namedItem("composerAdd");
    const next = sibling?.querySelector("button")
      ?? (trigger?.disabled ? form?.elements.namedItem("messageDraft") : trigger);
    onChange(ids.filter(selected => selected !== id));
    next?.focus();
  }

  return <ul className="workspaceComposerSources" aria-label={t("composerSources.selected")}>
    {ids.map(id => {
      const item = catalog.items?.get(id);
      const onRemove = event => removeSource(event, id);
      const state = catalog.items ? "unavailable" : catalog.error ? "unchecked" : "checkingAccess";
      return <SourceChip label={item?.status === "ready" ? item.name : t(`composerSources.${state}`)}
        key={id} disabled={disabled} onRemove={onRemove} />;
    })}
  </ul>;
}

export function ComposerAdd({ isHome, catalog, ids, disabled, uploading, fileInputRef, onChange }) {
  const { t } = useTranslation();
  const countId = useId();
  const uploadLabel = t("composerSources.uploadFiles");
  const sourcesLabel = t("composerSources.label");
  const [panel, setPanel] = useState(null);
  const returning = useRef(false);
  const triggerRef = useRef(null);
  const composerAnchor = useCallback(() => triggerRef.current?.closest(".workspaceComposerSurface") ?? null, []);

  const focusSourceSearch = useCallback(input => { input?.focus(); }, []);
  const restoreSourceAction = useCallback(button => {
    if (!button || !returning.current) return;
    returning.current = false;
    button.focus();
  }, []);

  if (disabled && panel) setPanel(null);

  function showSources() {
    catalog.refresh();
    setPanel("sources");
  }

  function showActions() {
    returning.current = true;
    setPanel("actions");
  }

  return <span className="workspaceComposerControl">
    <Popover.Root open={panel !== null && !disabled} onOpenChange={open => setPanel(open ? "actions" : null)}>
      <Popover.Trigger ref={triggerRef} className="workspaceComposerIconButton" type="button" name="composerAdd"
        disabled={disabled} aria-label={t("appRoute.add")} aria-busy={Boolean(uploading)}
        aria-describedby={ids.length ? countId : undefined}>
        {uploading ? <LoaderCircle className="statusIcon" aria-hidden="true" /> : <Plus aria-hidden="true" />}
      </Popover.Trigger>
      {ids.length > 0 && <span id={countId} className="srOnly">{t("composerSources.selectedCount", { count: ids.length })}</span>}
      <Popover.Portal>
        <Popover.Positioner anchor={composerAnchor} side={isHome ? "bottom" : "top"} align="start" sideOffset={7}
          collisionAvoidance={{ side: "none", align: "none", fallbackAxisSide: "none" }}
          className="workspaceComposerPickerPositioner workspaceComposerAddPositioner">
          <Popover.Popup className={panel === "sources" ? "workspaceComposerSourcePanel" : "workspaceComposerAddPanel"}
            aria-label={t(panel === "sources" ? "composerSources.label" : "appRoute.add")}>
            {panel === "sources" ? (
              <ComposerSourcePicker catalog={catalog} ids={ids} onChange={onChange}
                onBack={showActions} searchRef={focusSourceSearch} />
            ) : (
              <>
                <button type="button" disabled={uploading} aria-label={uploadLabel} aria-describedby={`${countId}-upload`} onClick={() => {
                  setPanel(null);
                  fileInputRef.current?.click();
                }}>
                  <Paperclip aria-hidden="true" />
                  <span className="workspaceComposerAddCopy">
                    <span>{uploadLabel}</span>
                    <small id={`${countId}-upload`}>{t("composerSources.uploadDescription")}</small>
                  </span>
                </button>
                <button type="button" ref={restoreSourceAction} aria-label={sourcesLabel} aria-describedby={`${countId}-sources`} onClick={showSources}>
                  <LibraryBig aria-hidden="true" />
                  <span className="workspaceComposerAddCopy">
                    <span>{sourcesLabel}</span>
                    <small id={`${countId}-sources`}>{t("composerSources.sourceDescription")}</small>
                  </span>
                </button>
              </>
            )}
          </Popover.Popup>
        </Popover.Positioner>
      </Popover.Portal>
    </Popover.Root>
  </span>;
}

function ComposerSourcePicker({ catalog, ids, onChange, onBack, searchRef }) {
  const { t } = useTranslation();
  const [filter, setFilter] = useState("");
  const query = filter.trim().toLocaleLowerCase();
  const items = catalog.items && [...catalog.items.values()].filter(item => item.name.toLocaleLowerCase().includes(query));
  const selectedIds = new Set(ids);

  return <>
    <header className="workspaceComposerSourceHeader">
      <button type="button" onClick={onBack}>{t("composerSources.back")}</button>
      <h2>{t("composerSources.label")}</h2>
    </header>
    <div className="workspaceComposerSourceBody">
      <label className="workspaceComposerSourceFilter">
        <Search aria-hidden="true" />
        <input type="search" ref={searchRef} aria-label={t("composerSources.filter")} placeholder={t("composerSources.filter")}
          value={filter} onChange={event => setFilter(event.target.value)} />
      </label>
      {catalog.error ? <div className="workspaceComposerSourceMessage">
        <span role="alert">{t("composerSources.loadFailed")}</span>
        <button type="button" onClick={catalog.refresh}>{t("space.sourceRefresh")}</button>
      </div> : !items ? (
        <p className="workspaceComposerSourceMessage" role="status">{t("agentChat.loading")}</p>
      ) : catalog.items.size === 0 ? (
        <p className="workspaceComposerSourceMessage">{t("composerSources.empty")}</p>
      ) : items.length === 0 ? (
        <p className="workspaceComposerSourceMessage" role="status">{t("composerSources.noMatches")}</p>
      ) : (
        <ul className="workspaceComposerSourceOptions">
          {items.map(item => {
            const selected = selectedIds.has(item.id);
            return <li key={item.id}>
              <button type="button" aria-pressed={selected} disabled={item.status !== "ready" || (!selected && ids.length >= MAX_CHAT_SOURCE_IDS)}
                onClick={() => onChange(selected ? ids.filter(id => id !== item.id) : [...ids, item.id])}>
                <span>{item.name}{item.status !== "ready" && <small>{t("space.sourceNotSelectable")}</small>}</span>
                {selected && <span className="workspaceComposerSourceOptionMark" aria-hidden="true">{t("composerSources.selectedOption")}</span>}
              </button>
            </li>;
          })}
        </ul>
      )}
      {ids.length >= MAX_CHAT_SOURCE_IDS && <p className="workspaceComposerSourceMessage" role="status">
        {t("composerSources.limit", { count: MAX_CHAT_SOURCE_IDS })}
      </p>}
    </div>
  </>;
}
