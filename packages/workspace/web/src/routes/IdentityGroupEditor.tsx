import { useEffect, useRef, useState } from "react";
import { useBeforeUnload, useBlocker } from "react-router";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { useTranslation } from "../i18n";
import { type Context, useEditorData, useMembers, usePreview, useWrite } from "./IdentityGroupApi";
import { Assignments, Conditions, RuleSelect } from "./IdentityGroupFields";
import { type Draft, type RuleDetails, type RuleOptions, candidate, draft } from "./IdentityGroupRules";
import { RuleTest } from "./IdentityGroupTest";
import { Conflicts, ErrorNotice, RuleComparison } from "./IdentityGroupViews";
import "./IdentityRuleForm.css";

type Props = {
  context: Context; initial: RuleOptions; initialTarget?: string; detail?: RuleDetails; exclude?: string;
  cancel: () => void; saved: (id: string) => void;
};

export function RuleEditor({ context, initial, initialTarget, detail, exclude, cancel, saved }: Props) {
  const { t } = useTranslation();
  const [options, setOptions] = useState(initial);
  const [live, setLive] = useState(detail);
  const target = !detail && initial.targets.find(item => item.id === initialTarget);
  const [baseline] = useState(() => {
    const value = draft(detail?.candidate);
    if (target && !target.manualCount) value.targets = [{ groupId: target.id, exclusiveSet: target.exclusiveSet }];
    return value;
  });
  const [form, setForm] = useState(() => exclude && !baseline.excludedUserIds.includes(exclude)
    ? { ...baseline, excludedUserIds: [...baseline.excludedUserIds, exclude] } : baseline);
  const [source, setSource] = useState<string>();
  const [comparing, setComparing] = useState(false);
  const [load, setLoad] = useState(false);
  const [generation, setGeneration] = useState(0);
  const [sourceGeneration, setSourceGeneration] = useState(0);
  const page = useRef<HTMLDivElement>(null);
  const compareButton = useRef<HTMLButtonElement>(null);
  const saveButton = useRef<HTMLButtonElement>(null);
  const complete = useRef(false);
  const ruleId = detail?.summary.ruleId;
  const provider = options.providers.find(p => p.id === form.providerId);
  const rule = candidate(form);
  const unavailable = !detail && initialTarget && !baseline.targets.length
    ? target && target.manualCount ? "manual_members" : "unavailable"
    : undefined;
  const write = useWrite(context);
  const dirty = JSON.stringify(form) !== JSON.stringify(baseline);
  const blocker = useBlocker(() => (dirty || write.busy) && !complete.current);
  useBeforeUnload(event => {
    if (!complete.current && (dirty || write.busy)) event.preventDefault();
  });
  useEffect(() => {
    if (write.busy && blocker.state === "blocked") blocker.reset();
  }, [blocker, write.busy]);

  const latest = useEditorData(context, comparing, ruleId);
  const peer = latest.data?.detail;
  const canRetry = latest.data?.options && (!detail || (peer && (peer.canChangeProvider || peer.candidate.providerId === form.providerId)));
  const members = useMembers(context, load || form.excludedUserIds.length > 0);
  const preview = usePreview(context, rule && provider && !comparing
    ? { intent: "save", rule, ruleId, revision: options.revision } : null, 300, live?.summary);
  const error = write.error ?? preview.error;
  const ready = preview.data?.kind === "validation" && !error?.stale && !comparing;
  const expressionError = form.mode === "advanced" && error?.field === "rule.condition.expression" && !error.stale
    ? error.message : undefined;
  const issue = preview.data?.kind === "conflict" ? preview.data.issues[0] : undefined;
  const invalid = error?.field ?? (issue?.scope === "field" ? issue.field : issue?.scope === "target" ? "rule.targets" : undefined);
  useEffect(() => {
    if (!page.current || write.busy) return;
    if (write.error?.stale) {
      compareButton.current?.focus();
      return;
    }
    if (!invalid) {
      if (write.error) saveButton.current?.focus();
      return;
    }
    const fields = Array.from(page.current.querySelectorAll<HTMLElement>("[data-path]"));
    const field = fields.reverse().find(element => element.dataset.path &&
      (element.dataset.path === invalid || invalid.startsWith(element.dataset.path + ".")));
    const control = field?.matches("input, select") ? field
      : field?.querySelector<HTMLElement>('input:not(:disabled, [type=radio]), select:not(:disabled), [contenteditable="true"]');
    if (!control) {
      if (write.error) saveButton.current?.focus();
      return;
    }
    control.setAttribute("aria-invalid", "true");
    if (write.error) control.focus();
    return () => control.removeAttribute("aria-invalid");
  }, [invalid, write.error, write.busy]);

  function update(change: Partial<Draft>) {
    setForm(current => ({ ...current, ...change }));
    setGeneration(value => value + 1);
    write.clearError();
  }
  function changeSource(id: string) {
    const next = options.providers.find(p => p.id === id);
    const empty = draft();
    update({
      ...empty, name: form.name, targets: form.targets, excludedUserIds: form.excludedUserIds,
      providerId: id, mode: next && !next.attributes.length && next.directoryGroups.length ? "directory" : "basic",
    });
    setSource(undefined);
    setSourceGeneration(n => n + 1);
  }
  function useLatest() {
    if (!latest.data?.options || !canRetry) return;
    setOptions(latest.data.options);
    setLive(peer);
    setComparing(false);
    update({ targets: form.targets.map(target => {
      const group = latest.data?.options?.targets.find(g => g.id === target.groupId);
      return group?.managed ? { ...target, exclusiveSet: group.exclusiveSet } : target;
    }) });
  }
  async function save() {
    if (!ready || !rule || write.busy) return;
    const result = await write.submit({ revision: options.revision, rule, ruleId });
    if (typeof result === "string") {
      complete.current = true;
      saved(result);
    }
  }

  return <div ref={page} className="igEditor" onKeyDown={event => {
    if (!event.defaultPrevented && event.key === "Escape" && !event.nativeEvent.isComposing &&
        source === undefined && blocker.state !== "blocked" && !write.busy) {
      event.preventDefault();
      cancel();
    }
  }}>
    <h2>{t(detail ? "identityGroups.edit" : "identityGroups.addRule")}</h2>
    <fieldset disabled={write.busy} inert={write.busy}>
      <div className="igSection">
        <label htmlFor="igName">{t("identityGroups.name")}</label>
        <input required autoFocus data-path="rule.name" id="igName" value={form.name}
          onChange={event => update({ name: [...event.target.value].slice(0, 100).join("") })} />
        <label htmlFor="igProvider">{t("identityGroups.source")}</label>
        <div>
          <RuleSelect id="igProvider" required data-path="rule.providerId" value={form.providerId} disabled={live && !live.canChangeProvider}
            onChange={event => form.providerId ? setSource(event.target.value) : changeSource(event.target.value)}>
            <option disabled value="">{t("identityGroups.select")}</option>
            {form.providerId && !provider && <option disabled value={form.providerId}>{form.providerId} · {t("identityGroups.unavailable")}</option>}
            {options.providers.map(option => <option key={option.id} value={option.id}>{option.displayName}</option>)}
          </RuleSelect>
          {(!options.providers.length || form.providerId && !provider) && <p>{t("identityGroups.noSources")}</p>}
        </div>
      </div>
      {provider && <Conditions draft={form} provider={provider} update={update} expressionError={expressionError} />}
      <Assignments draft={form} options={options} unavailable={!form.targets.length ? unavailable : undefined} members={members.data} loadMembers={() => setLoad(true)} update={update} />
      <ErrorNotice error={members.error} retry={members.reload} />
      {provider && <RuleTest key={sourceGeneration} context={context} options={options}
        rule={rule} draft={form} generation={generation} ruleId={ruleId} members={members.data}
        loadMembers={() => setLoad(true)} enabled={ready} />}
    </fieldset>
    <div aria-live="polite">
      {preview.loading && <small className="igFormChecking">{t("identityGroups.checking")}</small>}
      <Conflicts groups={options.targets} preview={preview.data} />
      {!comparing && !expressionError && <ErrorNotice error={error} retry={!write.error ? preview.reload : undefined} compare={() => setComparing(true)} compareRef={compareButton} />}
      {comparing && <div className="igStack">
        <ErrorNotice error={latest.error} retry={latest.reload} />
        {latest.loading && t("identityGroups.checking")}
        {latest.data && <>
          {rule && <RuleComparison options={latest.data.options} detail={peer} rule={rule} previous={peer?.candidate} members={members.data} local />}
          {canRetry ? <div><button type="button" onClick={useLatest}>{t("identityGroups.recheck")}</button></div>
            : <p role="alert">{t("identityGroups.noRetry")}</p>}
        </>}
      </div>}
    </div>
    <footer>
      <button type="button" disabled={write.busy} onClick={cancel}>{t("agentRunRow.cancel")}</button>
      <button ref={saveButton} type="button" className="shPrimaryButton" disabled={!ready || write.busy}
        onClick={() => void save()}>{write.busy ? t("confirmDialog.confirming") : t("modelSettings.save")}</button>
    </footer>
    <ConfirmDialog open={source !== undefined} title={t("identityGroups.switchSource")}
      message={t("identityGroups.clearFields")} onCancel={() => setSource(undefined)} onConfirm={() => changeSource(source ?? "")} />
    <ConfirmDialog open={blocker.state === "blocked" && !write.busy} title={t("identityGroups.discard")}
      message={t("identityGroups.discardHint")} onCancel={() => blocker.reset?.()} onConfirm={() => blocker.proceed?.()} />
  </div>;
}
