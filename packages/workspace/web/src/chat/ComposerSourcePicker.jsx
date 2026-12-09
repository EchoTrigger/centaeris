import { Popover } from "@centaeris/ui/primitives/popover";
import { Check, LibraryBig, X } from "lucide-react";
import { useTranslation } from "../i18n";
import { MAX_CHAT_SOURCE_IDS } from "../shell/workspaceChatState";
import { useComposerWordIndex } from "./composerSources";

function SourceChip({ label, status, disabled, onRemove }) {
  const { t } = useTranslation();
  return <li className="workspaceComposerSourceChip">
    <span className="workspaceComposerSourceChipText">
      <span title={label}>{label}</span>
      {status && <small>{status}</small>}
    </span>
    <button type="button" disabled={disabled} onClick={onRemove} aria-label={t("composerSources.remove", { name: label })}>
      <X aria-hidden="true" />
    </button>
  </li>;
}

function ReadySourceChip({ workspaceId, source, disabled, onRemove }) {
  const { t } = useTranslation();
  const status = useComposerWordIndex(workspaceId, source.id);
  return <SourceChip label={status === "unavailable" ? t("composerSources.unavailable") : source.name}
    status={status === "unavailable" ? null : t(`composerSources.${status}`)} disabled={disabled} onRemove={onRemove} />;
}

export function ComposerSourceChips({ catalog, ids, disabled, onChange }) {
  const { t } = useTranslation();
  return <ul className="workspaceComposerSources" aria-label={t("composerSources.selected")}>
    {ids.map(id => {
      const item = catalog.items?.get(id);
      const onRemove = () => onChange(ids.filter(selected => selected !== id));
      if (item?.status === "ready") return <ReadySourceChip key={id} workspaceId={catalog.workspaceId}
        source={item} disabled={disabled} onRemove={onRemove} />;
      const state = catalog.items ? "unavailable" : catalog.error ? "unchecked" : "checkingAccess";
      return <SourceChip label={t(`composerSources.${state}`)} key={id} disabled={disabled} onRemove={onRemove} />;
    })}
  </ul>;
}

export function ComposerSourcePicker({ catalog, ids, disabled, onChange }) {
  const { t } = useTranslation();
  return <div className="workspaceComposerPicker workspaceComposerSourcePicker">
    <Popover.Root onOpenChange={open => { if (open) catalog.refresh(); }}>
      <Popover.Trigger className="workspaceComposerPickerTrigger" disabled={disabled} aria-label={t("composerSources.label")}>
        <LibraryBig aria-hidden="true" /><span>{t("composerSources.label")}</span>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Positioner side="top" align="start" sideOffset={7} className="workspaceComposerPickerPositioner">
          <Popover.Popup className="workspaceComposerSourcePanel" aria-label={t("composerSources.label")}>
            <p className="workspaceComposerSourceHint">{t("composerSources.help")}</p>
            {catalog.error ? <div className="workspaceComposerSourceMessage">
              <span role="alert">{t("composerSources.loadFailed")}</span>
              <button type="button" onClick={catalog.refresh}>{t("space.sourceRefresh")}</button>
            </div> : !catalog.items ? (
              <p className="workspaceComposerSourceMessage" role="status">{t("agentChat.loading")}</p>
            ) : catalog.items.size === 0 ? (
              <p className="workspaceComposerSourceMessage">{t("composerSources.empty")}</p>
            ) : (
              <ul className="workspaceComposerSourceOptions">
                {[...catalog.items.values()].map(item => {
                  const selected = ids.includes(item.id);
                  return <li key={item.id}>
                    <button type="button" aria-pressed={selected} disabled={disabled || item.status !== "ready" || (!selected && ids.length >= MAX_CHAT_SOURCE_IDS)}
                      onClick={() => onChange(selected ? ids.filter(id => id !== item.id) : [...ids, item.id])}>
                      <span>{item.name}{item.status !== "ready" && <small>{t("space.sourceNotSelectable")}</small>}</span>
                      {selected && <Check aria-hidden="true" />}
                    </button>
                  </li>;
                })}
              </ul>
            )}
            {ids.length >= MAX_CHAT_SOURCE_IDS && <p className="workspaceComposerSourceMessage" role="status">
              {t("composerSources.limit", { count: MAX_CHAT_SOURCE_IDS })}
            </p>}
          </Popover.Popup>
        </Popover.Positioner>
      </Popover.Portal>
    </Popover.Root>
  </div>;
}
