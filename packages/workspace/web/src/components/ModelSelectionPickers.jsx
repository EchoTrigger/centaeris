import { memo, useId } from "react";
import { Check, ChevronDown, ChevronRight } from "lucide-react";
import { Menu } from "@centaeris/ui/primitives/menu";
import { useTranslation } from "../i18n";
import { recommendedEffort } from "../modelEffort.js";

const effortLabels = new Map([
  ["none", "Off"], ["low", "Low"], ["medium", "Medium"],
  ["high", "High"], ["xhigh", "Extra"], ["max", "Max"],
]);

function Choice({ value, selected, onChange, label, description, recommended }) {
  const detailId = useId();
  return <Menu.RadioItem value={value} nativeButton closeOnClick render={<button type="button" />}
    label={label} aria-label={label} aria-describedby={description || recommended ? detailId : undefined}
    onClick={() => onChange(value)}>
    <span className="workspacePickerChoice">
      <span>{label}</span>
      {description ? <small id={detailId}>{description}</small> : null}
    </span>
    {recommended ? <span id={detailId} className="workspaceEffortBadge">Recommended</span> : null}
    {selected ? <Check aria-hidden="true" /> : null}
  </Menu.RadioItem>;
}

export const ModelPicker = memo(function ModelPicker({ groups, model, value, onChange, disabled,
  thinkingMode, onThinkingModeChange }) {
  const { t } = useTranslation();
  const modes = model?.thinkingModes ?? [];
  const recommendation = recommendedEffort(modes);
  const effort = modes.includes(thinkingMode) ? effortLabels.get(thinkingMode) ?? thinkingMode : "";
  return <div className="workspaceComposerPicker workspaceComposerModel">
    <Menu.Root modal={false}>
      <Menu.Trigger className="workspaceComposerPickerTrigger" disabled={disabled} aria-label={t("appRoute.aiModel")}>
        <span>{model?.displayName || (groups.length ? t("appRoute.selectModel") : t("appRoute.notConfigured"))}</span>
        {effort ? <span className="workspaceComposerEffort">{effort}</span> : null}<ChevronDown aria-hidden="true" />
      </Menu.Trigger>
      <Menu.Portal>
        <Menu.Positioner side="top" align="end" sideOffset={7} className="workspaceComposerPickerPositioner">
          <Menu.Popup className="workspaceComposerPickerPanel" aria-label={t("appRoute.selectAiModel")}>
            <Menu.RadioGroup value={value} className="workspaceModelChoices">
              {groups.flatMap(group => group.models.map(option => (
                <Choice key={option.id} value={option.id} selected={value === option.id} onChange={onChange}
                  label={option.displayName} description={[group.label, option.modelName].filter(Boolean).join(" · ")} />
              )))}
            </Menu.RadioGroup>
            {modes.length ? <Menu.SubmenuRoot>
              <Menu.SubmenuTrigger>
                <span>Effort</span><span className="workspaceComposerEffort">{effort}</span><ChevronRight aria-hidden="true" />
              </Menu.SubmenuTrigger>
              <Menu.Portal>
                <Menu.Positioner side="right" align="end" sideOffset={8} className="workspaceComposerPickerPositioner">
                  <Menu.Popup className="workspaceComposerPickerPanel" aria-label="Effort">
                    <Menu.RadioGroup value={thinkingMode}>
                      {modes.map(mode => <Choice key={mode} value={mode} selected={thinkingMode === mode}
                        onChange={onThinkingModeChange} label={effortLabels.get(mode) ?? mode}
                        recommended={recommendation === mode} />)}
                    </Menu.RadioGroup>
                  </Menu.Popup>
                </Menu.Positioner>
              </Menu.Portal>
            </Menu.SubmenuRoot> : null}
          </Menu.Popup>
        </Menu.Positioner>
      </Menu.Portal>
    </Menu.Root>
  </div>;
});
