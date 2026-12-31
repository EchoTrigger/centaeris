import { useRef, useState } from "react";
import { z } from "zod";
import { useTranslation } from "../i18n";
import { type Context, usePreview } from "./IdentityGroupApi";
import { type Catalog, type Draft, type Member, type Preview, type Rule, groupName, numericValue } from "./IdentityGroupRules";
import { Conflicts, ErrorNotice, Picker, memberOptions } from "./IdentityGroupViews";

const sampleTypes = ["text", "integer", "textList", "integerList"] as const;
type Input = { type: typeof sampleTypes[number]; value: string };
const text = z.string().refine(value => !!value.trim() && !value.includes("\0"));
const sampleValue = z.union([text, z.int(), z.array(text).nonempty(), z.array(z.int()).nonempty()]);
function sample(input: Input) {
  const { value, type } = input;
  if (type === "integer") return numericValue(value);
  if (type === "textList") return value.split("\n");
  if (type === "integerList") return value.split("\n").map(numericValue);
  return value;
}

function Result({ catalog, rule, result, simulated }: {
  catalog: Catalog; rule: Rule; result: NonNullable<Preview["test"]>; simulated: boolean;
}) {
  const { t } = useTranslation();
  const groups = (ids: string[]) => ids.map(id => groupName(catalog, id)).join(", ") || "—";
  return <div className="igResult">
    <strong>{simulated && t("identityGroups.simulated") + " · "}{t("identityGroups." + result.reason)}</strong>
    {result.excluded && <p>{t("identityGroups.excluded")}</p>}
    {result.paused && <p>{t("identityGroups.paused")}</p>}
    {result.matched && !result.excluded && !result.paused &&
      <p>{t("identityGroups.candidates", { groups: groups(rule.targets.map(target => target.groupId)) })}</p>}
    {result.conflictingGroupIds.length > 0 &&
      <p>{t("identityGroups.collision", { groups: groups(result.conflictingGroupIds) })}</p>}
    {!simulated && <>
      <p>{t("identityGroups.effective", { groups: groups(result.effectiveGroupIds) })}</p>
      {result.verifiedAt && <p>{t("identityGroups.verified", { date: new Date(result.verifiedAt).toLocaleString() })}</p>}
    </>}
  </div>;
}

export function RuleTest({ context, catalog, rule, draft, generation = 0, ruleId, members, loadMembers, enabled }: {
  context: Context; catalog: Catalog; rule?: Rule; draft?: Draft; generation?: number; ruleId?: string; members?: Member[];
  loadMembers: () => void; enabled: boolean;
}) {
  const { t } = useTranslation();
  const mode = draft?.mode ?? rule?.condition.mode;
  const [existing, setExisting] = useState(mode === "directory");
  const [inputs, setInputs] = useState<Record<string, Input>>({});
  const [membershipId, setMembership] = useState("");
  const selected = members?.find(member => member.membershipId === membershipId);
  const [lastRun, setLastRun] = useState<number>();
  const ran = lastRun === generation;
  const [invalid, setInvalid] = useState("");
  const panel = useRef<HTMLElement>(null);
  const provider = catalog.providers.find(p => p.id === (draft?.providerId ?? rule?.providerId));
  const basic = draft?.fields ?? (rule?.condition.mode === "basic" ? rule.condition.conditions : []);
  const fields = mode === "basic" ? [...new Set(basic.map(row => row.attribute).filter(Boolean))] : provider?.attributes ?? [];
  const entries = fields.filter(key => Object.hasOwn(inputs, key) && inputs[key].value !== "")
    .map(key => [key, sample(inputs[key])] as const);
  const request = ran && enabled && rule && (!existing || selected)
    ? { revision: catalog.revision, intent: "test", rule, ruleId, ...(existing
      ? { membershipId } : { sampleAttributes: Object.fromEntries(entries) }) } : null;
  const preview = usePreview(context, request);

  function reset() {
    setLastRun(undefined);
    setInvalid("");
  }
  function test() {
    const bad = entries.find(([, value]) => !sampleValue.safeParse(value).success);
    if (!existing && bad) {
      setInvalid(bad[0]);
      panel.current?.querySelector<HTMLElement>('[data-attribute="' + bad[0] + '"]')?.focus();
      return;
    }
    if (ran) preview.reload();
    setLastRun(generation);
  }
  return <section ref={panel} className="igSection" aria-label={t("identityGroups.preview")}>
    <h3>{t("identityGroups.preview")}</h3>
    <div className="igStack">
      <div className="igInline">
        {mode !== "directory" && <label>
          <input type="radio" name="preview" checked={!existing} onChange={() => { reset(); setExisting(false); }} />
          {t("identityGroups.synthetic")}
        </label>}
        <label>
          <input type="radio" name="preview" checked={existing} onChange={() => { reset(); setExisting(true); loadMembers(); }} />
          {t("identityGroups.existing")}
        </label>
      </div>
      {existing ? <>
        {selected && <strong>{selected.ruleLabel}</strong>}
        <Picker label={t("identityGroups.findMember")} options={memberOptions(members, "membershipId")}
          start={loadMembers} pending={!members} choose={id => { reset(); setMembership(id); }} />
      </> : <>
        <p>{t("identityGroups.simulationHint")}</p>
        {fields.map(key => {
          const input: Input = Object.hasOwn(inputs, key) ? inputs[key] : { type: "text", value: "" };
          function update(change: Partial<Input>) {
            reset();
            setInputs({ ...inputs, [key]: { ...input, ...change } });
          }
          const props = {
            value: input.value, "data-attribute": key, "aria-label": key,
            "aria-invalid": invalid === key || preview.error?.field === "sampleAttributes." + key,
            onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => update({ value: event.target.value }),
          };
          return <div key={key} className="igSample">
            <span>{key}</span>
            <select aria-label={key + " · " + t("identityGroups.type")} value={input.type}
              onChange={event => update({ type: event.target.value as Input["type"] })}>
              {sampleTypes.map(kind => <option value={kind} key={kind}>{t("identityGroups." + kind)}</option>)}
            </select>
            {input.type.endsWith("List") ? <textarea {...props} placeholder={t("identityGroups.onePerLine")} /> : <input {...props} />}
          </div>;
        })}
        {invalid && <span className="igError" role="alert">{t("identityGroups.invalidSample")}</span>}
      </>}
      <div><button type="button" disabled={!enabled || !rule || (existing && !selected) || preview.loading}
        onClick={test}>{t("identityGroups.test")}</button></div>
      <div aria-live="polite">
        {preview.loading && t("identityGroups.checking")}
        <ErrorNotice error={preview.error} />
        <Conflicts catalog={catalog} preview={preview.data} />
        {preview.data?.test && rule && <Result catalog={catalog} rule={rule} result={preview.data.test} simulated={!existing} />}
      </div>
    </div>
  </section>;
}
