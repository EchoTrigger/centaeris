import { Popover } from "@centaeris/ui/primitives/popover";
import { ChevronDown } from "lucide-react";
import { type ReactNode, useRef, useState } from "react";
import { useTranslation } from "../i18n";

export type Choice = { id: string; name: string; disabled?: boolean };

export function RuleChoices({ label, options, selected, readOnly, onChange, children }: {
  label: string; options: Choice[]; selected: string[]; readOnly: boolean;
  onChange: (ids: string[]) => void; children?: ReactNode;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState("");
  const search = useRef<HTMLInputElement>(null);
  const shown = options.filter(item => item.name.toLowerCase().includes(query.trim().toLowerCase()));
  const names = new Map(options.map(item => [item.id, item.name]));
  const summary = selected.map(id => names.get(id) ?? id).join(", ");
  return <section className="identityRuleChoices" aria-label={label}>
    <span>{label}</span>
    {readOnly ? <div>{summary || "—"}</div> : <Popover.Root onOpenChange={open => { if (!open) setQuery(""); }}>
      <Popover.Trigger type="button" aria-label={label} className="identityRulePicker">
        <span>{summary || t("identityGroups.select")}</span><ChevronDown aria-hidden="true" />
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Positioner className="catalogMenuPositioner" sideOffset={4} align="start">
          <Popover.Popup className="identityRuleOptions" aria-label={label} initialFocus={search}>
            <input ref={search} type="search" value={query} aria-label={t("identityGroups.search")}
              placeholder={t("identityGroups.search")} onChange={e => setQuery(e.target.value)} />
            <div>
              {shown.map(item => <label key={item.id}>
                <input type="checkbox" checked={selected.includes(item.id)}
                  disabled={item.disabled || (selected.length >= 100 && !selected.includes(item.id))}
                  onChange={e => onChange(e.target.checked ? [...selected, item.id] : selected.filter(id => id !== item.id))} />
                {item.name}
              </label>)}
              {!shown.length && <p>{t("identityGroups.noResults")}</p>}
            </div>
          </Popover.Popup>
        </Popover.Positioner>
      </Popover.Portal>
    </Popover.Root>}
    {children}
  </section>;
}
