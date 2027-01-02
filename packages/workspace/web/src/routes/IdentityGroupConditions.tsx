import { ChevronDown, Minus, Plus, X } from "lucide-react";
import { type ComponentProps, lazy, Suspense } from "react";
import { useTranslation } from "../i18n";
import { blankField, invalid, type ConditionDraft, type Field, type Provider } from "./IdentityGroupRules";

const Expression = lazy(() => import("./IdentityGroupExpression"));

export function RuleSelect(props: ComponentProps<"select">) {
  return <span className="identityRuleSelect"><select {...props} /><ChevronDown aria-hidden="true" /></span>;
}

function replace<T>(items: T[], index: number, next: T | null) {
  return next === null ? items.filter((_, i) => i !== index) : items.map((item, i) => i === index ? next : item);
}

function Condition({ field, attributes, update, remove }: {
  field: Field; attributes: string[]; update: (field: Field) => void; remove?: () => void;
}) {
  const { t } = useTranslation();
  const multi = field.operator === "in";
  function operator(value: Field["operator"]) {
    update({ ...field, operator: value, values: value === "exists" ? []
      : value === "in" && field.values.length ? field.values : [field.values[0] ?? ""] });
  }
  return <div className="identityGroupCondition">
    <label>{t("identityGroups.field")}
      <RuleSelect required value={field.attribute} onChange={e => update({ ...field, attribute: e.target.value })}>
        <option value="">{t("identityGroups.select")}</option>
        {field.attribute && !attributes.includes(field.attribute) &&
          <option disabled value={field.attribute}>{field.attribute} · {t("identityGroups.unavailable")}</option>}
        {attributes.map(a => <option key={a}>{a}</option>)}
      </RuleSelect>
    </label>
    <label>{t("identityGroups.operator")}
      <RuleSelect value={field.operator} onChange={e => operator(e.target.value as Field["operator"])}>
        {(["equals", "in", "contains", "exists"] as const).map(op =>
          <option key={op} value={op}>{t(`identityGroups.${op}`)}</option>)}
      </RuleSelect>
    </label>
    {field.operator !== "exists" && <>
      <label>{t("identityGroups.type")}
        <RuleSelect value={field.numeric ? "integer" : "text"} onChange={e => update({ ...field, numeric: e.target.value === "integer" })}>
          <option value="text">{t("identityGroups.text")}</option>
          <option value="integer">{t("identityGroups.integer")}</option>
        </RuleSelect>
      </label>
      <div className="identityGroupValues">
        {field.values.map((value, i) => <div key={i}>
          <label>{i === 0 && t("identityGroups.value")}
            <input required aria-label={t("identityGroups.value")} value={value}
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
    {field.values.every(v => v.trim()) && invalid(field) && <p role="alert" className="identityRuleError">{t("identityGroups.invalidValue")}</p>}
  </div>;
}

export function RuleConditions({ draft, provider, readOnly, change }: {
  draft: ConditionDraft; provider?: Provider; readOnly: boolean; change: (next: ConditionDraft) => void;
}) {
  const { t } = useTranslation();
  const attributes = provider?.attributes ?? [];
  const groups = provider?.directoryGroups ?? [];
  const modes = (["basic", "cel", "directory"] as const).filter(mode => mode === draft.kind ||
    (mode === "directory" ? groups.length : attributes.length || !provider));
  return <fieldset className="identityRuleConditions">
    <legend>{t("identityGroups.if")}</legend>
    <div className="identityRuleTools">
      {modes.map(kind => <label key={kind}>
        <input type="radio" name="condition" checked={draft.kind === kind}
          onChange={() => change({ ...draft, kind })} />
        {t(`identityGroups.${kind}`)}
      </label>)}
    </div>
    {draft.kind === "directory" ? <RuleSelect aria-label={t("identityGroups.directory")}
      required value={draft.directoryGroupId} onChange={e => change({ ...draft, directoryGroupId: e.target.value })}>
      <option value="">{t("identityGroups.select")}</option>
      {draft.directoryGroupId && !groups.some(g => g.id === draft.directoryGroupId) &&
        <option disabled value={draft.directoryGroupId}>{t("identityGroups.unavailable")}</option>}
      {groups.map(g => <option key={g.id} value={g.id}>{g.name}</option>)}
    </RuleSelect> : draft.kind === "cel" ? <Suspense fallback={<span>{t("agentChat.loading")}</span>}>
      <Expression attributes={attributes} value={draft.expression} readOnly={readOnly}
        onChange={expression => change({ ...draft, expression })} />
    </Suspense> : <>
      {draft.fields.map((field, index) => <Condition key={index} field={field} attributes={attributes}
        update={next => change({ ...draft, fields: replace(draft.fields, index, next) })}
        remove={draft.fields.length === 1 || readOnly ? undefined :
          () => change({ ...draft, fields: replace(draft.fields, index, null) })} />)}
      <div className="identityRuleTools">
        {draft.fields.length > 1 && <RuleSelect aria-label={t("identityGroups.match")} value={draft.match}
          onChange={e => change({ ...draft, match: e.target.value === "any" ? "any" : "all" })}>
          <option value="all">{t("identityGroups.all")}</option>
          <option value="any">{t("identityGroups.any")}</option>
        </RuleSelect>}
        {!readOnly && <button type="button" disabled={draft.fields.length >= 16}
          onClick={() => change({ ...draft, fields: [...draft.fields, blankField()] })}>
          <Plus aria-hidden="true" />{t("identityGroups.addCondition")}
        </button>}
      </div>
    </>}
  </fieldset>;
}
