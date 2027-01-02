import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useBeforeUnload, useBlocker } from "react-router";
import { ApiError, apiJson } from "../api";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { useTranslation } from "../i18n";
import { memberLabel } from "../memberLabel";
import { saveIdentityRule, type Rule, type RuleCatalog, type RuleConfig } from "./IdentityGroupApi";
import { RuleChoices, type Choice } from "./IdentityGroupChoices";
import { RuleConditions, RuleSelect } from "./IdentityGroupConditions";
import { RulePreview } from "./IdentityGroupPreview";
import { Assignment, RuleUpdate } from "./IdentityGroups.generated";
import { conditionDraft, ruleError, selectedCondition } from "./IdentityGroupRules";

type Props = {
  workspaceId: string; catalog: RuleCatalog; rule?: Rule;
  onClose: () => void; onSaved: (id: string) => void; onReload: () => void; onLostAccess: () => void;
};

export function IdentityGroupEditor({ workspaceId, catalog, rule, onClose, onSaved, onReload, onLostAccess }: Props) {
  const { t } = useTranslation();
  const readOnly = !!rule && !rule.actions.includes("edit");
  const form = useRef<HTMLFormElement>(null);
  const { providers, groups } = catalog;
  const [name, setName] = useState(rule?.name ?? "");
  const [providerId, setProviderId] = useState(rule?.providerId ?? (providers.length === 1 ? providers[0].id : ""));
  const provider = providers.find(p => p.id === providerId);
  const [draft, setDraft] = useState(() => conditionDraft(rule?.condition, provider));
  const condition = useMemo(() => selectedCondition(draft, provider), [draft, provider]);
  const [targets, setTargets] = useState<RuleConfig["targets"]>(rule?.targets ?? []);
  const [excluded, setExcluded] = useState<string[]>(rule?.excludedUserIds ?? []);
  const [members, setMembers] = useState<Choice[]>([]);
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<ReturnType<typeof ruleError>>();
  const [discard, setDiscard] = useState<"close" | "reload">();
  const input = JSON.stringify([name, providerId, draft, targets, excluded]);
  const [original] = useState(input);
  const dirty = !readOnly && input !== original;
  const lost = useRef(false);
  const blocker = useBlocker(() => dirty && !lost.current);
  useBeforeUnload(event => { if (dirty) event.preventDefault(); });

  const loadMembers = useCallback((signal?: AbortSignal) => {
    const path = `/api/workspaces/${encodeURIComponent(workspaceId)}/members`;
    setFailed(false);
    apiJson<{ members: Parameters<typeof memberLabel>[0][] }>(path, { signal })
      .then(data => {
        if (!signal?.aborted) setMembers(data.members.map(m => ({ id: m.userId, name: memberLabel(m) })));
      }).catch(reason => {
        if (signal?.aborted) return;
        if (reason instanceof ApiError && reason.message === "workspace_not_found") {
          lost.current = true;
          onLostAccess();
        } else setFailed(true);
      });
  }, [onLostAccess, workspaceId]);
  useEffect(() => {
    const controller = new AbortController();
    loadMembers(controller.signal);
    return () => controller.abort();
  }, [loadMembers]);

  useLayoutEffect(() => {
    if (!error || saving) return;
    const target = error.code === "identity_group_expression_invalid" ? '[contenteditable="true"]'
      : error.code === "identity_group_attribute_unavailable" ? "select" :
        error.code === "identity_group_user_invalid" ? ".identityRuleChoices:last-child button" : ".identityRulePicker";
    form.current?.querySelector<HTMLElement>(target)?.focus();
  }, [error, saving]);

  const shared = new Map(catalog.rules.filter(r => r.id !== rule?.id)
    .flatMap(r => r.targets.map(target => [target.groupId, target.exclusiveSet] as const)));
  const options = groups.map(g => ({ id: g.id, name: g.name, disabled: g.manualCount > 0 }));
  const names = new Map(groups.map(g => [g.id, g.name]));
  const nameValid = RuleUpdate.shape.name.safeParse(name.trim()).success;
  const setsValid = targets.every(item => Assignment.shape.exclusiveSet.safeParse(item.exclusiveSet).success);
  const canSave = !readOnly && condition && nameValid && setsValid && targets.length && !saving && !error?.refresh;

  function switchProvider(id: string) {
    setProviderId(id);
    const next = providers.find(p => p.id === id);
    setDraft({ ...draft, directoryGroupId: "", kind: next && !next.attributes.length ? "directory" :
      draft.kind === "directory" && !next?.directoryGroups.length ? "basic" : draft.kind });
  }

  async function save() {
    if (!canSave || !condition) return;
    setSaving(true);
    setError(undefined);
    try {
      const result = await saveIdentityRule(workspaceId, catalog.revision,
        { name: name.trim(), condition, providerId, targets, excludedUserIds: excluded }, rule?.id);
      onSaved(result.id);
    } catch (reason) {
      if (reason instanceof ApiError && reason.message === "workspace_not_found") {
        lost.current = true;
        return onLostAccess();
      }
      setError(ruleError(reason, catalog));
      setSaving(false);
    }
  }

  return <form ref={form} className="identityRuleForm" onSubmit={e => { e.preventDefault(); void save(); }}
    onChange={() => { if (error && !error.refresh) setError(undefined); }}>
    <fieldset disabled={saving || readOnly}>
      <div className="identityRuleHeading">
        <label>{t("identityGroups.name")}
          <input required autoFocus={!readOnly} value={name} onChange={e => setName(e.target.value)} />
          {name.trim() && !nameValid && <span role="alert">{t("identityGroups.invalidName")}</span>}
        </label>
        <label>{t("identityGroups.source")}
          <RuleSelect required value={providerId} onChange={e => switchProvider(e.target.value)}>
            <option value="">{t("identityGroups.select")}</option>
            {providerId && !provider && <option disabled value={providerId}>{providerId} · {t("identityGroups.unavailable")}</option>}
            {providers.map(p => <option key={p.id} value={p.id}>{p.displayName}</option>)}
          </RuleSelect>
        </label>
      </div>
      <RuleConditions draft={draft} provider={provider} readOnly={readOnly || saving}
        change={next => { setDraft(next); if (!error?.refresh) setError(undefined); }} />
      <RuleChoices label={t("identityGroups.assign")} options={options} readOnly={readOnly}
        selected={targets.map(target => target.groupId)}
        onChange={ids => setTargets(ids.map(id => targets.find(item => item.groupId === id)
          ?? rule?.targets.find(item => item.groupId === id)
          ?? { groupId: id, exclusiveSet: shared.get(id) ?? "" }))}>
        {!groups.length && <p>{t("identityGroups.noGroups")}</p>}
        {targets.map(({ groupId, exclusiveSet }) => <label key={groupId} className="identityRuleSet">
          <span>{names.get(groupId)}</span>
          <input value={exclusiveSet} readOnly={shared.has(groupId)}
            aria-label={t("identityGroups.setFor", { name: names.get(groupId) })}
            placeholder={t("identityGroups.exclusive")}
            onChange={e => setTargets(targets.map(item => item.groupId === groupId ?
              { groupId, exclusiveSet: e.target.value } : item))} />
        </label>)}
        {!setsValid && <p role="alert">{t("identityGroups.invalidSet")}</p>}
      </RuleChoices>
      <RuleChoices label={t("identityGroups.except")} options={[...members, ...excluded.filter(id => !members.some(m => m.id === id)).map(id => ({ id, name: id }))]} readOnly={readOnly}
        selected={excluded} onChange={setExcluded} />
    </fieldset>
    {failed && <p role="alert">{t("identityGroups.membersFailed")}
      <button type="button" onClick={() => loadMembers()}>{t("router.reloadPage")}</button>
    </p>}
    <RulePreview key={providerId + (draft.kind === "directory" ? ":directory" : ":attributes")}
      workspaceId={workspaceId} providerId={providerId} directory={draft.kind === "directory"}
      condition={condition} members={members} onLostAccess={() => { lost.current = true; onLostAccess(); }} />
    {error && <p role="alert">{error.message}
      {error.refresh && <button type="button" onClick={() => dirty ? setDiscard("reload") : onReload()}>{t("router.reloadPage")}</button>}
    </p>}
    <footer>
      <button type="button" disabled={saving} onClick={() => dirty ? setDiscard("close") : onClose()}>
        {t(readOnly ? "composerSources.back" : "agentRunRow.cancel")}
      </button>
      {!readOnly && <button className="shPrimaryButton" type="submit" disabled={!canSave}>{t("modelSettings.save")}</button>}
    </footer>
    <ConfirmDialog open={!!discard || blocker.state === "blocked"} title={t("identityGroups.discard")} message=""
      busy={saving} onCancel={() => { setDiscard(undefined); blocker.reset?.(); }}
      onConfirm={() => blocker.proceed ? blocker.proceed() : discard === "reload" ? onReload() : onClose()} />
  </form>;
}
