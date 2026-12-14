import { memo, useLayoutEffect, useRef, useState } from "react";
import { ArrowLeft, Check, ChevronDown, ChevronRight } from "lucide-react";
import { Menu } from "@centaeris/ui/primitives/menu";
import { useTranslation } from "../i18n";
import { ContextUsagePicker } from "./ContextUsagePicker";

function thinkingModeLabels(t) {
  return { none: t("composerModel.effortOff"), low: t("appRoute.low"), medium: t("appRoute.medium"),
    high: t("appRoute.high"), xhigh: t("appRoute.veryHigh"), max: t("appRoute.maximum") };
}

function Choice({ value, selected, onChange, children }) {
  return <Menu.RadioItem value={value} nativeButton closeOnClick render={<button type="button" aria-pressed={selected} />}
    onClick={() => onChange(value)}>
    <span>{children}</span>{selected ? <Check aria-hidden="true" /> : null}
  </Menu.RadioItem>;
}

export const ModelPicker = memo(function ModelPicker({ groups, model, value, onChange, disabled,
  thinkingMode, onThinkingModeChange, sessionId, contextRevision }) {
  const { t } = useTranslation();
  const [showContext, setShowContext] = useState(false);
  const backRef = useRef(null);
  const contextTriggerRef = useRef(null);
  const restoreContextFocus = useRef(false);
  const labels = thinkingModeLabels(t);
  const modes = model?.thinkingModes ?? [];
  const effort = modes.includes(thinkingMode) ? labels[thinkingMode] ?? thinkingMode : "";
  useLayoutEffect(() => {
    if (showContext) backRef.current?.focus();
    else if (restoreContextFocus.current) {
      contextTriggerRef.current?.focus();
      restoreContextFocus.current = false;
    }
  }, [showContext]);
  function showModels() {
    restoreContextFocus.current = true;
    setShowContext(false);
  }
  return <div className="workspaceComposerPicker workspaceComposerModel">
    <Menu.Root modal={false} onOpenChange={open => { if (!open) { restoreContextFocus.current = false; setShowContext(false); } }}>
      <Menu.Trigger className="workspaceComposerPickerTrigger" disabled={disabled} aria-label={t("appRoute.aiModel")}>
        <span>{model?.displayName || (groups.length ? t("appRoute.selectModel") : t("appRoute.notConfigured"))}</span>
        {effort ? <span className="workspaceComposerEffort">{effort}</span> : null}<ChevronDown aria-hidden="true" />
      </Menu.Trigger>
      <Menu.Portal>
        <Menu.Positioner side="top" align="end" sideOffset={7} className="workspaceComposerPickerPositioner">
          <Menu.Popup className={`workspaceComposerPickerPanel${showContext ? " is-context" : ""}`} aria-label={t("appRoute.selectAiModel")}
            onKeyDown={event => { if (event.key === "ArrowLeft" && showContext) { event.preventDefault(); showModels(); } }}>
            {showContext ? <>
              <Menu.Item ref={backRef} closeOnClick={false} onClick={showModels} aria-label={t("composerSources.back")}>
                <ArrowLeft aria-hidden="true" /><span>{t("context.Context window")}</span>
              </Menu.Item>
              <ContextUsagePicker sessionId={sessionId} contextRevision={contextRevision} inline />
            </> : <>
              <Menu.RadioGroup value={value}>
                {groups.map(group => <section key={group.provider}>
                  <small>{group.label}</small>
                  {group.models.map(option => <Choice value={option.id} selected={value === option.id} onChange={onChange} key={option.id}>{option.displayName}</Choice>)}
                </section>)}
              </Menu.RadioGroup>
              {modes.length ? <Menu.SubmenuRoot>
                <Menu.SubmenuTrigger>
                  <span>{t("appRoute.reasoningEffort")}</span><span className="workspaceComposerEffort">{effort}</span><ChevronRight aria-hidden="true" />
                </Menu.SubmenuTrigger>
                <Menu.Portal>
                  <Menu.Positioner side="left" align="start" sideOffset={10} className="workspaceComposerPickerPositioner">
                    <Menu.Popup className="workspaceComposerPickerPanel is-effort" aria-label={t("appRoute.reasoningEffort")}>
                      <Menu.RadioGroup value={thinkingMode}>
                        {modes.map(mode => <Choice value={mode} selected={thinkingMode === mode} onChange={onThinkingModeChange} key={mode}>{labels[mode] ?? mode}</Choice>)}
                      </Menu.RadioGroup>
                    </Menu.Popup>
                  </Menu.Positioner>
                </Menu.Portal>
              </Menu.SubmenuRoot> : null}
              {sessionId ? <Menu.Item ref={contextTriggerRef} closeOnClick={false} onClick={() => setShowContext(true)}>
                <span>{t("context.Context window")}</span><ChevronRight aria-hidden="true" />
              </Menu.Item> : null}
            </>}
          </Menu.Popup>
        </Menu.Positioner>
      </Menu.Portal>
    </Menu.Root>
  </div>;
});
