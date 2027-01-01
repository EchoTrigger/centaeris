import { useRef, useState } from "react";
import { RuleSelect } from "./IdentityGroupFields";
import { sampleValue } from "./IdentityGroupContract";
import { useTranslation } from "../i18n";
import { type Context, usePreview, useTestOptions } from "./IdentityGroupApi";
import { type Draft, type Member, type Preview, type PreviewInput, type Rule, type RuleDetails, type RuleOptions, groupName, ruleGroups, numericValue } from "./IdentityGroupRules";
import { Conflicts, ErrorNotice, Picker, memberOptions } from "./IdentityGroupViews";

const sampleTypes = ["text", "integer", "textList", "integerList"] as const;
type Input = { type: typeof sampleTypes[number]; value: string };
function sample(input: Input) {
  const { value, type } = input;
  if (type === "integer") return numericValue(value);
  if (type === "textList") return value.split("\n");
  if (type === "integerList") return value.split("\n").map(numericValue);
  return value;
}

function Result({ targets, rule, result }: {
  targets: RuleDetails["summary"]["candidateTargets"]; rule: Rule; result: Extract<Preview, { kind: "test" }>["result"];
}) {
  const { t } = useTranslation();
  const groups = (ids: string[]) => ids.map(id => groupName(targets, id)).join(", ") || "—";
  const member = result.kind === "member" ? result : undefined;
  return <div className="igResult">
    <strong>{!member && t("identityGroups.simulated") + " · "}{t("identityGroups." + result.reason)}</strong>
    {member?.excluded && <p>{t("identityGroups.excluded")}</p>}
    {member?.paused && <p>{t("identityGroups.paused")}</p>}
    {member && result.matched && !member.excluded && !member.paused &&
      <p>{t("identityGroups.candidates", { groups: groups(rule.targets.map(target => target.groupId)) })}</p>}
    {member && <>
      {member.currentConflictingGroupIds.length > 0 &&
        <p>{t("identityGroups.collision", { groups: groups(member.currentConflictingGroupIds) })}</p>}
      <p>{t("identityGroups.effective", { groups: groups(member.currentEffectiveGroupIds) })}</p>
      {member.verifiedAt && <small>{t("identityGroups.verified", { date: new Date(member.verifiedAt).toLocaleString() })}</small>}
    </>}
  </div>;
}

export function RuleTest({ context, options, detail, rule, draft, generation = 0, ruleId, members, loadMembers, enabled, refresh }: {
  context: Context; rule?: Rule; generation?: number; ruleId?: string; members?: Member[];
  loadMembers: () => void; enabled: boolean;
} & ({ options: RuleOptions; draft: Draft; detail?: never; refresh?: never }
  | { detail: RuleDetails; refresh: () => void; options?: never; draft?: never })) {
  const { t } = useTranslation();
  const mode = draft?.mode ?? rule?.condition.mode;
  const [useMember, setUseMember] = useState(false);
  const existing = mode === "directory" || useMember;
  const [inputs, setInputs] = useState<Record<string, Input>>({});
  const [membershipId, setMembership] = useState("");
  const selected = members?.find(member => member.membershipId === membershipId);
  const [lastRun, setLastRun] = useState<number>();
  const ran = lastRun === generation;
  const [invalid, setInvalid] = useState<{ key: string; generation: number }>();
  const panel = useRef<HTMLElement>(null);
  const revision = detail ? detail.revision : options.revision;
  const needsOptions = !!detail && (existing || mode === "advanced");
  const extra = useTestOptions(context, revision, needsOptions);
  const targets = options?.targets ?? extra.data?.targets ?? (detail ? ruleGroups(detail.summary) : []);
  const provider = (options ?? extra.data)?.providers.find(p => p.id === (draft?.providerId ?? rule?.providerId));
  const basic = draft?.fields ?? (rule?.condition.mode === "basic" ? rule.condition.conditions : []);
  const fields = mode === "basic" ? [...new Set(basic.map(row => row.attribute).filter(Boolean))] : provider?.attributes ?? [];
  const entries = fields.filter(key => Object.hasOwn(inputs, key) && inputs[key].value !== "")
    .map(key => [key, sample(inputs[key])] as const);
  const canRun = enabled && (!needsOptions || extra.data) && (!existing || selected);
  const request: PreviewInput | null = ran && canRun && rule
    ? { revision, intent: "test", rule, ruleId, observation: existing
      ? { kind: "member", membershipId } : { kind: "sample", sampleAttributes: Object.fromEntries(entries) } } : null;
  const preview = usePreview(context, request);

  function reset() {
    setLastRun(undefined);
    setInvalid(undefined);
  }
  function test() {
    const bad = entries.find(([, value]) => !sampleValue.safeParse(value).success ||
      [value].flat().some(part => typeof part === "string" && (!part.trim() || part.includes("\0"))));
    if (!existing && bad) {
      setInvalid({ key: bad[0], generation });
      const controls = panel.current?.querySelectorAll<HTMLElement>("[data-attribute]");
      Array.from(controls ?? []).find(field => field.dataset.attribute === bad[0])?.focus();
      return;
    }
    if (ran) preview.reload();
    setLastRun(generation);
  }
  return <section ref={panel} className="igSection igTrial" aria-label={t("identityGroups.preview")}>
    <h3>{t("identityGroups.preview")}</h3>
    <div className="igStack">
      {mode !== "directory" && <div className="igChoice">
        <label>
          <input type="radio" name="preview" checked={!existing} onChange={() => { reset(); setUseMember(false); }} />
          {t("identityGroups.synthetic")}
        </label>
        <label>
          <input type="radio" name="preview" checked={existing} onChange={() => { reset(); setUseMember(true); loadMembers(); }} />
          {t("identityGroups.existing")}
        </label>
      </div>}
      {existing ? <>
        {selected && <strong>{selected.ruleLabel}</strong>}
        <Picker label={t("identityGroups.findMember")} options={memberOptions(members, "membershipId")}
          start={loadMembers} pending={!members} choose={id => { reset(); setMembership(id); }} />
      </> : <>
        {fields.map(key => {
          const input: Input = Object.hasOwn(inputs, key) ? inputs[key] : { type: "text", value: "" };
          function update(change: Partial<Input>) {
            reset();
            setInputs({ ...inputs, [key]: { ...input, ...change } });
          }
          const props = {
            value: input.value, "data-attribute": key, "aria-label": key,
            "aria-invalid": invalid?.generation === generation && invalid.key === key || preview.error?.field === "observation.sampleAttributes." + key,
            onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => update({ value: event.target.value }),
          };
          return <div key={key} className="igSample">
            <span>{key}</span>
            <RuleSelect aria-label={key + " · " + t("identityGroups.type")} value={input.type}
              onChange={event => update({ type: event.target.value as Input["type"] })}>
              {sampleTypes.map(kind => <option value={kind} key={kind}>{t("identityGroups." + kind)}</option>)}
            </RuleSelect>
            {input.type.endsWith("List") ? <textarea {...props} placeholder={t("identityGroups.onePerLine")} /> : <input {...props} />}
          </div>;
        })}
        {invalid?.generation === generation ? <span className="igError" role="alert">{t("identityGroups.invalidSample")}</span>
          : fields.length > 0 && !entries.length && !ran && <small>{t("identityGroups.simulationHint")}</small>}
      </>}
      <div><button type="button" disabled={!canRun || !rule || preview.loading}
        onClick={test}>{t("identityGroups.test")}</button></div>
      <div className="igTrialFeedback" aria-live="polite">
        {(extra.loading || preview.loading) && t("identityGroups.checking")}
        <ErrorNotice error={extra.error} retry={extra.error?.stale ? refresh : extra.reload} />
        <ErrorNotice error={preview.error} retry={preview.error?.stale ? refresh : undefined} />
        <Conflicts groups={targets} preview={preview.data} />
        {preview.data?.kind === "test" && rule && <Result targets={targets} rule={rule} result={preview.data.result} />}
      </div>
    </div>
  </section>;
}
