import { useId, useState } from "react";
import { ChevronRight, Search } from "lucide-react";
import { t } from "../i18n";
import { memberLabel } from "../memberLabel";
import type { Failure } from "./IdentityGroupApi";
import { type Item, type Member, type Preview, type Rule, type RuleDetails, type RuleOptions, groupName, ruleGroups } from "./IdentityGroupRules";

type Option = { id: string; label: string; disabled?: boolean };

export function memberOptions(members: Member[] | undefined, by: "membershipId" | "userId") {
  return members?.map(member => ({ id: member[by], label: member.ruleLabel })) ?? [];
}

// Keep focus in the input while navigating. Only an option's stable id can be selected.
export function Picker({ label, options, choose, start, pending, disabled }: {
  label: string; options: Option[]; choose: (id: string) => void;
  start?: () => void; pending?: boolean; disabled?: boolean;
}) {
  const id = useId();
  const [search, setSearch] = useState("");
  const [open, setOpen] = useState(false);
  const [current, setCurrent] = useState("");
  const matches = options.filter(item => item.label.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()));
  const enabled = matches.filter(item => !item.disabled);
  const active = enabled.findIndex(item => item.id === current);
  const optionId = (key: string) => id + "-" + key;
  function select(key: string) {
    choose(key);
    setOpen(false);
    setSearch("");
    setCurrent("");
  }
  function show() {
    start?.();
    setOpen(true);
  }
  return <div className="igPicker">
    <Search aria-hidden="true" />
    <input role="combobox" autoComplete="off" placeholder={label} aria-label={label} value={search}
      disabled={disabled} aria-autocomplete="list" aria-expanded={open} aria-controls={id}
      aria-activedescendant={open && active >= 0 ? optionId(current) : undefined}
      onFocus={show} onClick={show} onBlur={() => setOpen(false)}
      onChange={event => { setSearch(event.target.value); setCurrent(""); show(); }}
      onKeyDownCapture={event => {
        if (event.nativeEvent.isComposing) return;
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          show();
          if (!enabled.length) return;
          const index = event.key === "ArrowDown" ? (active + 1) % enabled.length : active <= 0 ? enabled.length - 1 : active - 1;
          const next = enabled[index].id;
          setCurrent(next);
          requestAnimationFrame(() => document.getElementById(optionId(next))?.scrollIntoView?.({ block: "nearest" }));
        } else if (event.key === "Enter") {
          event.preventDefault();
          if (!open) show();
          else if (active >= 0) select(current);
          else if (enabled.length === 1) select(enabled[0].id);
        } else if (event.key === "Escape" && open) {
          event.preventDefault();
          event.stopPropagation();
          setOpen(false);
        }
      }} />
    {open && <div role="listbox" aria-label={label} id={id}>
      {matches.map(item => <div key={item.id} role="option" id={optionId(item.id)}
        aria-selected={current === item.id} aria-disabled={item.disabled}
        onMouseDown={event => event.preventDefault()} onClick={() => !item.disabled && select(item.id)}>{item.label}</div>)}
      {!matches.length && <small>{t(pending ? "identityGroups.checking" : "identityGroups.noResults")}</small>}
    </div>}
  </div>;
}

export function ErrorNotice({ error, retry, compare, compareRef }: {
  error?: Failure; retry?: () => void; compare?: () => void; compareRef?: React.Ref<HTMLButtonElement>;
}) {
  if (!error) return null;
  return <div className="igError" role="alert">
    {error.message}
    {error.stale && compare ? <button type="button" ref={compareRef} onClick={compare}>{t("identityGroups.compare")}</button>
      : retry && <button type="button" onClick={retry}>{t("router.reloadPage")}</button>}
  </div>;
}

export function Conflicts({ groups, preview }: { groups: Item["candidateTargets"]; preview?: Preview }) {
  if (preview?.kind !== "conflict") return null;
  return <div className="igError" role="alert">{preview.issues.map(issue => {
    const key = JSON.stringify(issue);
    if (issue.scope === "workspace") return <div key={key}>{t("identityGroups.target_limit", {
      limit: issue.limit, current: issue.current, requested: issue.requested,
    })}</div>;
    return <div key={key}>
      {issue.scope === "target" && <strong>{groupName(groups, issue.groupId)} · </strong>}
      {t("identityGroups." + issue.reason)}
    </div>;
  })}</div>;
}

function conditionText(rule: Rule, directories: RuleDetails["directoryGroups"]) {
  const c = rule.condition;
  if (c.mode === "advanced") return c.expression;
  if (c.mode === "directory") {
    return t("identityGroups.directory") + " · " + groupName(directories, c.directoryGroupId);
  }
  const lines = c.conditions.map(row => [row.attribute, t("identityGroups." + row.operator),
    row.values.map(value => JSON.stringify(value)).join(", ")].join(" ").trim());
  return lines.length > 1 ? [t("identityGroups." + c.match), ...lines].join("\n") : lines[0];
}

export function Expiry({ retention: { earliest, latest } }: { retention: Item["retained"] }) {
  if (earliest && earliest === latest) {
    return <p>{t("identityGroups.retainedUntil", { time: new Date(earliest).toLocaleString() })}</p>;
  }
  return earliest && latest ? <p>{t("identityGroups.expiry", {
    start: new Date(earliest).toLocaleString(), end: new Date(latest).toLocaleString(),
  })}</p> : null;
}

export function Status({ item, compact = false }: { item: Item; compact?: boolean }) {
  return <div className="igStatus">
    <span data-state={item.state}>{t("identityGroups." + item.state)}</span>
    {!compact && item.publication === "neverPublished" && <small>{t("identityGroups.never")}</small>}
    {!compact && item.publication === "changed" && <small>{t("identityGroups.changes")}</small>}
    {!compact && item.source.status !== "available" && <small>{t("identityGroups." + item.source.status)}</small>}
    {!compact && item.retained.count > 0 && <small>{t("identityGroups.kept", { total: item.retained.count })}</small>}
  </div>;
}

export function RuleChanges({ detail, members }: { detail: RuleDetails; members?: Member[] }) {
  if (detail.summary.publication !== "changed" || !detail.published) return null;
  return <details className="igImpact">
    <summary><ChevronRight aria-hidden="true" />{t("identityGroups.reviewChanges")}</summary>
    <RuleComparison detail={detail} previous={detail.published} rule={detail.candidate} members={members} variant="changes" />
  </details>;
}

export function RuleComparison({ detail, options, rule, previous, members, local, variant }: {
  detail?: RuleDetails; options?: RuleOptions; rule: Rule; previous?: Rule | null; members?: Member[]; local?: boolean;
  variant?: "candidate" | "changes";
}) {
  const groups = options?.targets ?? (detail ? ruleGroups(detail.summary) : []);
  function cells(data: Rule) {
    const provider = options?.providers.find(p => p.id === data.providerId);
    const source = provider ?? (detail?.summary.source.id === data.providerId ? detail.summary.source : undefined);
    return [
      data.name,
      source && source.displayName !== source.id ? source.displayName + " · " + source.id : data.providerId,
      conditionText(data, provider?.directoryGroups ?? detail?.directoryGroups ?? []),
      data.targets.map(target => [groupName(groups, target.groupId), target.exclusiveSet].filter(Boolean).join(" · ")).join("\n"),
      data.excludedUserIds.map(id => {
        const member = members?.find(m => m.userId === id);
        return member ? memberLabel(member) + " · " + id : id;
      }).join("\n") || "—",
    ];
  }
  const before = previous && cells(previous);
  const labels = ["name", "source", "if", "assign", "exclude"];
  const current = cells(rule);
  if (variant === "candidate") return <dl className="igRuleFacts">
    {current.map((value, index) => {
      const changed = before && before[index] !== value;
      if (!changed && (labels[index] === "name" || (labels[index] === "exclude" && !rule.excludedUserIds.length))) return null;
      return <div key={labels[index]}>
        <dt>{t("identityGroups." + labels[index])}</dt>
        <dd>{changed ? <>
          <div><small>{t("identityGroups.published")}</small> {before[index]}</div>
          <div><small>{t("identityGroups.savedContent")}</small> <strong>{value}</strong></div>
        </> : value}</dd>
      </div>;
    })}
  </dl>;
  return <div className="igTable igRuleComparison">
    <table>
      <thead><tr><th aria-label={t("identityGroups.field")} />
        {before && <th>{t(local ? "identityGroups.latest" : "identityGroups.published")}</th>}
        <th>{t(local ? "identityGroups.local" : "identityGroups.savedContent")}</th>
      </tr></thead>
      <tbody>{current.map((value, index) => variant === "changes" && before?.[index] === value ? null : <tr key={labels[index]}>
        <th scope="row">{t("identityGroups." + labels[index])}</th>
        {before && <td>{before[index]}</td>}
        <td>{before && before[index] !== value ? <strong>{value}</strong> : value}</td>
      </tr>)}</tbody>
    </table>
  </div>;
}
