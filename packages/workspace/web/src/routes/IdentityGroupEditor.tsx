import { useEffect, useRef, useState } from "react";
import { useBeforeUnload, useBlocker } from "react-router";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { useTranslation } from "../i18n";
import { type Context, base, usePreview, useRequest, useWrite } from "./IdentityGroupApi";
import { Assignments, Conditions } from "./IdentityGroupFields";
import { type Catalog, type Draft, type Item, candidate, catalogSchema, draft, memberSchema } from "./IdentityGroupRules";
import { RuleTest } from "./IdentityGroupTest";
import { Conflicts, ErrorNotice, RuleComparison } from "./IdentityGroupViews";

type Props = {
  context: Context; initial: Catalog; item?: Item; exclude?: string;
  cancel: () => void; saved: (id: string) => void;
};

export function RuleEditor({ context, initial, item, exclude, cancel, saved }: Props) {
  const { t } = useTranslation();
  const [catalog, setCatalog] = useState(initial);
  const [form, setForm] = useState(() => {
    const initialDraft = draft(item?.rule);
    if (exclude && !initialDraft.excludedUserIds.includes(exclude)) {
      initialDraft.excludedUserIds = [...initialDraft.excludedUserIds, exclude];
    }
    return initialDraft;
  });
  const [source, setSource] = useState<string>();
  const [comparing, setComparing] = useState(false);
  const [load, setLoad] = useState(false);
  const [generation, setGeneration] = useState(0);
  const [sourceGeneration, setSourceGeneration] = useState(0);
  const page = useRef<HTMLDivElement>(null);
  const compareButton = useRef<HTMLButtonElement>(null);
  const saveButton = useRef<HTMLButtonElement>(null);
  const complete = useRef(false);
  const ruleId = item?.ruleId;
  const live = catalog.rules.find(r => r.ruleId === ruleId);
  const provider = catalog.providers.find(p => p.id === form.providerId);
  const rule = candidate(form);
  const write = useWrite(context);
  const dirty = JSON.stringify(form) !== JSON.stringify(draft(item?.rule));
  const blocker = useBlocker(() => (dirty || write.busy) && !complete.current);
  useBeforeUnload(event => {
    if (!complete.current && (dirty || write.busy)) event.preventDefault();
  });
  useEffect(() => {
    if (write.busy && blocker.state === "blocked") blocker.reset();
  }, [blocker, write.busy]);

  const latest = useRequest(comparing ? base(context.workspaceId) : null, catalogSchema, context.onLostAccess);
  const peer = latest.data?.rules.find(r => r.ruleId === ruleId);
  const canRetry = !item || (peer?.state === "inactive" && (!peer.version || peer.rule.providerId === form.providerId));
  const members = useRequest(load || form.excludedUserIds.length ? "/api/workspaces/" + encodeURIComponent(context.workspaceId) + "/members" : null,
    memberSchema, context.onLostAccess);
  const preview = usePreview(context, rule && provider && !comparing
    ? { intent: "save", rule, ruleId, revision: catalog.revision } : null, 300);
  const error = write.error ?? preview.error;
  const ready = !!preview.data && !preview.data.conflicts.length && !error?.stale && !comparing;
  const expressionError = form.mode === "advanced" && error?.field === "rule.condition.expression" && !error.stale
    ? error.message : undefined;
  const invalid = error?.field ?? (preview.data?.conflicts.length
    ? preview.data.conflicts[0].reason === "duplicate_name" ? "rule.name" : "rule.targets" : undefined);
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
      : field?.querySelector<HTMLElement>('input:not(:disabled), select, [contenteditable="true"]');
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
    const next = catalog.providers.find(p => p.id === id);
    const empty = draft();
    update({
      ...empty, name: form.name, targets: form.targets, excludedUserIds: form.excludedUserIds,
      providerId: id, mode: next && !next.attributes.length && next.directoryGroups.length ? "directory" : "basic",
    });
    setSource(undefined);
    setSourceGeneration(n => n + 1);
  }
  function useLatest() {
    if (!latest.data || !canRetry) return;
    setCatalog(latest.data);
    setComparing(false);
    update({ targets: form.targets.map(target => {
      const group = latest.data?.groups.find(g => g.id === target.groupId);
      return group?.managed ? { ...target, exclusiveSet: group.exclusiveSet } : target;
    }) });
  }
  async function save() {
    if (!ready || !rule || write.busy) return;
    const result = await write.submit(ruleId ? "/rules/" + ruleId : "/rules", ruleId ? "PUT" : "POST",
      { revision: catalog.revision, rule }, ruleId);
    if (result?.ruleId) {
      complete.current = true;
      saved(result.ruleId);
    }
  }

  return <div ref={page} className="igEditor" onKeyDown={event => {
    if (!event.defaultPrevented && event.key === "Escape" && !event.nativeEvent.isComposing &&
        source === undefined && blocker.state !== "blocked" && !write.busy) {
      event.preventDefault();
      cancel();
    }
  }}>
    <h2>{t(item ? "identityGroups.edit" : "identityGroups.addRule")}</h2>
    <fieldset disabled={write.busy} inert={write.busy}>
      <div className="igSection">
        <label htmlFor="igName">{t("identityGroups.name")}</label>
        <input required autoFocus data-path="rule.name" id="igName" maxLength={100} value={form.name}
          onChange={event => update({ name: event.target.value })} />
        <label htmlFor="igProvider">{t("identityGroups.source")}</label>
        <div>
          <select id="igProvider" required data-path="rule.providerId" value={form.providerId} disabled={!!live?.version}
            onChange={event => form.providerId ? setSource(event.target.value) : changeSource(event.target.value)}>
            <option disabled value="">{t("identityGroups.select")}</option>
            {form.providerId && !provider && <option disabled value={form.providerId}>{form.providerId} · {t("identityGroups.unavailable")}</option>}
            {catalog.providers.map(option => <option key={option.id} value={option.id}>{option.displayName}</option>)}
          </select>
          {(!catalog.providers.length || form.providerId && !provider) && <p>{t("identityGroups.noSources")}</p>}
        </div>
      </div>
      {provider && <Conditions draft={form} provider={provider} update={update} expressionError={expressionError} />}
      <Assignments draft={form} catalog={catalog} members={members.data?.members} loadMembers={() => setLoad(true)} update={update} />
      <ErrorNotice error={members.error} retry={members.reload} />
      {provider && <RuleTest key={sourceGeneration + form.mode} context={context} catalog={catalog}
        rule={rule} draft={form} generation={generation} ruleId={ruleId} members={members.data?.members}
        loadMembers={() => setLoad(true)} enabled={ready} />}
    </fieldset>
    <div aria-live="polite">
      {preview.loading && t("identityGroups.checking")}
      <Conflicts catalog={catalog} preview={preview.data} />
      {!comparing && !expressionError && <ErrorNotice error={error} retry={!write.error ? preview.reload : undefined} compare={() => setComparing(true)} compareRef={compareButton} />}
      {comparing && <div className="igStack">
        <ErrorNotice error={latest.error} retry={latest.reload} />
        {latest.loading && t("identityGroups.checking")}
        {latest.data && <>
          {rule && <RuleComparison catalog={latest.data} rule={rule} previous={peer?.rule} members={members.data?.members} local />}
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
