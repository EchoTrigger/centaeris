import { lazy, Suspense } from "react";
import { ChevronDown, ChevronRight, Minus, Plus, X } from "lucide-react";
import { useTranslation } from "../i18n";
import { type RuleOptions, type Draft, type Field, type Member, type Provider, blankField, invalid, operators } from "./IdentityGroupRules";
import { Picker, memberOptions } from "./IdentityGroupViews";

const Expression = lazy(() => import("./IdentityGroupExpression"));
type Props = { draft: Draft; update: (change: Partial<Draft>) => void };

export function RuleSelect(props: React.ComponentProps<"select">) {
  return <span className="igSelect">
    <select {...props} />
    <ChevronDown aria-hidden="true" />
  </span>;
}

function replace<T>(items: T[], index: number, next: T | null) {
  return next === null ? items.filter((_, i) => i !== index) : items.map((item, i) => i === index ? next : item);
}

function Condition({ path, field, attributes, update, remove }: {
  path: string; field: Field; attributes: string[]; update: (field: Field) => void; remove?: () => void;
}) {
  const { t } = useTranslation();
  const multi = field.operator === "in";
  function operator(value: Field["operator"]) {
    update({ ...field, operator: value, numeric: value === "lengthAtMost" || (field.operator !== "lengthAtMost" && field.numeric), values: value === "exists" ? []
      : value === "in" && field.values.length ? field.values : [field.values[0] ?? ""] });
  }
  return <div className="igCondition">
    <label>{t("identityGroups.field")}
      <RuleSelect data-path={path + ".attribute"} required value={field.attribute} onChange={e => update({ ...field, attribute: e.target.value })}>
        <option value="">{t("identityGroups.select")}</option>
        {field.attribute && !attributes.includes(field.attribute) &&
          <option disabled value={field.attribute}>{field.attribute} · {t("identityGroups.unavailable")}</option>}
        {attributes.map(a => <option key={a}>{a}</option>)}
      </RuleSelect>
    </label>
    <label>{t("identityGroups.operator")}
      <RuleSelect data-path={path + ".operator"} value={field.operator} onChange={e => operator(e.target.value as Field["operator"])}>
        {operators.map(op =>
          <option key={op} value={op}>{t(`identityGroups.${op}`)}</option>)}
      </RuleSelect>
    </label>
    {field.operator !== "exists" && <>
      {field.operator !== "lengthAtMost" && <label>{t("identityGroups.type")}
        <RuleSelect value={field.numeric ? "integer" : "text"} onChange={e => update({ ...field, numeric: e.target.value === "integer" })}>
          <option value="text">{t("identityGroups.text")}</option>
          <option value="integer">{t("identityGroups.integer")}</option>
        </RuleSelect>
      </label>}
      <div className="igValues" data-path={path + ".values"}>
        {field.values.map((value, i) => <div key={i}>
          <label>{i === 0 && t("identityGroups.value")}
            <input required inputMode={field.numeric ? "numeric" : "text"} aria-label={t("identityGroups.value")} value={value}
              onChange={e => update({ ...field, values: replace(field.values, i, e.target.value) })} />
          </label>
          {multi && field.values.length > 1 && <button type="button" aria-label={t("identityGroups.removeValue")}
            onClick={() => update({ ...field, values: replace(field.values, i, null) })}><Minus /></button>}
        </div>)}
        {multi && field.values.length < 64 && <button type="button"
          onClick={() => update({ ...field, values: [...field.values, ""] })}>{t("identityGroups.addValue")}</button>}
      </div>
    </>}
    {remove && <button type="button" aria-label={t("identityGroups.removeCondition")} onClick={remove}><X /></button>}
    {field.attribute && field.values.every(v => v.trim()) && invalid(field) && <p role="alert" className="igError">{t("identityGroups.invalidValue")}</p>}
  </div>;
}

export function Conditions({ draft, provider, update, expressionError }: Props & { provider: Provider; expressionError?: string }) {
  const { t } = useTranslation();
  const { mode, fields, directoryGroupId } = draft;
  const { directoryGroups, attributes } = provider;
  const directory = directoryGroups.find(group => group.id === directoryGroupId);
  const hiddenInput = (mode !== "advanced" && draft.expression) || (mode !== "directory" && directoryGroupId)
    || (mode !== "basic" && fields.some(field => field.attribute || field.values.some(Boolean)));
  const modes = (["basic", "advanced", "directory"] as const).filter(value =>
    value === mode || (value === "directory" ? directoryGroups.length : attributes.length));
  return <section className="igSection" data-path="rule.condition">
    <h3>{t("identityGroups.if")}</h3>
    <div className="igStack">
      {modes.length > 1 && <div className="igChoice">
        {modes.map(option => <label key={option}>
          <input type="radio" name="mode" checked={mode === option} onChange={() => update({ mode: option })} />
          {t("identityGroups." + option)}
        </label>)}
      </div>}
      {hiddenInput && <small>{t("identityGroups.modeHint")}</small>}
      {mode === "directory" ? <>
        {directoryGroupId && <div>{directory?.name ?? t("identityGroups.unavailable")} · {directoryGroupId}</div>}
        <Picker label={t("identityGroups.findDirectory")} options={directoryGroups.map(group => ({ id: group.id, label: group.name }))}
          choose={id => update({ directoryGroupId: id })} />
      </> : !attributes.length ? <p>{t("identityGroups.noSources")}</p>
        : mode === "advanced" ? <Suspense fallback={<p>{t("identityGroups.checking")}</p>}>
          <Expression attributes={attributes} expression={draft.expression} error={expressionError}
            update={expression => update({ expression })} />
        </Suspense> : <>
          {fields.length > 1 && <div>
            <RuleSelect aria-label={t("identityGroups.match")} value={draft.match}
              onChange={event => update({ match: event.target.value as Draft["match"] })}>
              <option value="all">{t("identityGroups.all")}</option>
              <option value="any">{t("identityGroups.any")}</option>
            </RuleSelect>
          </div>}
          {fields.map((field, index) => <Condition key={index} path={"rule.condition.conditions." + index}
            field={field} attributes={attributes} update={row => update({ fields: replace(fields, index, row) })}
            remove={fields.length > 1 ? () => update({ fields: replace(fields, index, null) }) : undefined} />)}
          {fields.length < 16 && <div>
            <button type="button" onClick={() => update({ fields: [...fields, blankField()] })}>
              <Plus aria-hidden="true" />{t("identityGroups.addCondition")}
            </button>
          </div>}
        </>}
    </div>
  </section>;
}

function InitialSet({ value, name, update }: { value: string; name: string; update: (value: string) => void }) {
  const { t } = useTranslation();
  const label = t("identityGroups.initialSet");
  return <details className="igInitialSet">
    <summary aria-label={label + " · " + name}>
      <ChevronRight aria-hidden="true" />{label}{value && <strong>{value}</strong>}
    </summary>
    <input aria-label={label} placeholder={t("identityGroups.optional")} value={value}
      onChange={event => update([...event.target.value].slice(0, 64).join(""))} />
    <small>{t("identityGroups.initialSetHint")}</small>
  </details>;
}

export function Assignments({ draft, options, unavailable, members, loadMembers, update }: Props & {
  options: RuleOptions; unavailable?: "manual_members" | "unavailable"; members?: Member[]; loadMembers: () => void;
}) {
  const { t } = useTranslation();
  const { targets, excludedUserIds } = draft;
  const choices = options.targets.filter(group => !targets.some(row => row.groupId === group.id))
    .map(group => ({
      id: group.id, disabled: group.manualCount > 0, label: [group.name, group.exclusiveSet,
        group.manualCount ? t("identityGroups.manual_members") : "",
        group.restrictedCount ? t("identityGroups.restricted", { total: group.restrictedCount }) : "",
      ].filter(Boolean).join(" · "),
    }));

  return <>
    <section className="igSection" data-path="rule.targets">
      <h3>{t("identityGroups.assign")}</h3>
      <div className="igStack">
        {targets.map((target, index) => {
          const group = options.targets.find(item => item.id === target.groupId);
          const name = group?.name ?? target.groupId;
          return <div key={target.groupId} className="igTarget">
            <button className="igChip" type="button" aria-label={t("identityGroups.remove", { name })}
              onClick={() => update({ targets: replace(targets, index, null) })}>{name}<X aria-hidden="true" /></button>
            {!group ? <small>{t("identityGroups.unavailable")}</small>
              : group.manualCount ? <small>{t("identityGroups.manual_members")}</small>
              : !group.managed ? <InitialSet name={name} value={target.exclusiveSet}
                update={exclusiveSet => update({ targets: replace(targets, index, { ...target, exclusiveSet }) })} />
              : group.exclusiveSet && <small>{t("identityGroups.exclusive")} · {group.exclusiveSet}</small>}
            {group && !group.managed && !group.manualCount && <small>{t("identityGroups.manualTakeover")}</small>}
            {Boolean(group?.restrictedCount)} && <small>{t("identityGroups.restricted", { total: group?.restrictedCount })}</small>}
          </div>;
        })}
        {unavailable && <small role="alert">{t("identityGroups." + unavailable)}</small>}
        {options.targets.length ? <Picker label={t("identityGroups.findGroup")} options={choices} disabled={targets.length >= options.limits.targets}
          choose={groupId => update({ targets: [...targets, {
            groupId, exclusiveSet: options.targets.find(group => group.id === groupId)?.exclusiveSet ?? "",
          }] })} /> : <p>{t("identityGroups.noGroups")}</p>}
      </div>
    </section>
    <section className="igSection" data-path="rule.excludedUserIds">
      <h3>{t("identityGroups.exclude")}</h3>
      <div className="igStack">
        {!!excludedUserIds.length && <div className="igInline">
          {excludedUserIds.map(id => {
            const member = members?.find(item => item.userId === id);
            const name = member?.ruleLabel ?? id;
            return <button key={id} className="igChip" type="button" aria-label={t("identityGroups.remove", { name })}
              onClick={() => update({ excludedUserIds: excludedUserIds.filter(key => key !== id) })}>{name}<X aria-hidden="true" /></button>;
          })}
        </div>}
        <Picker label={t("identityGroups.findExclusion")} start={loadMembers} disabled={excludedUserIds.length >= options.limits.exclusions}
          pending={!members} options={memberOptions(members, "userId").filter(item => !excludedUserIds.includes(item.id))}
          choose={id => update({ excludedUserIds: [...excludedUserIds, id] })} />
        {excludedUserIds.length > 0 && <small>
          {t(excludedUserIds.length >= options.limits.exclusions ? "identityGroups.exclusionLimit" : "identityGroups.exclusionHint")}
        </small>}
      </div>
    </section>
  </>;
}
