import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Minus, Plus, X } from "lucide-react";
import { ApiError, apiJson, jsonOptions } from "../api";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import {
  type Configuration, type Draft, type Field, type Preview,
  blankField, complete, configuration, draft, invalid, preview, serialize,
} from "./IdentityGroupRules";
import "./IdentityGroups.css";

type Props = { workspaceId: string; onClose: () => void; onSaved: () => void; onLostAccess: () => void };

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
      <select required value={field.attribute} onChange={e => update({ ...field, attribute: e.target.value })}>
        <option value="">{t("identityGroups.select")}</option>
        {field.attribute && !attributes.includes(field.attribute) &&
          <option disabled value={field.attribute}>{field.attribute} · {t("identityGroups.unavailable")}</option>}
        {attributes.map(a => <option key={a}>{a}</option>)}
      </select>
    </label>
    <label>{t("identityGroups.operator")}
      <select value={field.operator} onChange={e => operator(e.target.value as Field["operator"])}>
        {(["equals", "in", "contains", "exists"] as const).map(op =>
          <option key={op} value={op}>{t(`identityGroups.${op}`)}</option>)}
      </select>
    </label>
    {field.operator !== "exists" && <>
      <label>{t("identityGroups.type")}
        <select value={field.numeric ? "integer" : "text"} onChange={e => update({ ...field, numeric: e.target.value === "integer" })}>
          <option value="text">{t("identityGroups.text")}</option>
          <option value="integer">{t("identityGroups.integer")}</option>
        </select>
      </label>
      <div className="identityGroupValues">
        {field.values.map((value, i) => <div key={i}>
          <label>{i === 0 && t("identityGroups.value")}
            <input required aria-label={t("identityGroups.value")} maxLength={256} value={value}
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
    {field.values.every(v => v.trim()) && invalid(field) && <p role="alert" className="dialogError">{t("identityGroups.invalidValue")}</p>}
  </div>;
}

function RuleEditor({ rule, config, sets, change, remove }: {
  rule: Draft; config: Configuration; sets: string; change: (rule: Draft) => void; remove: () => void;
}) {
  const { t } = useTranslation();
  const provider = config.providers.find(p => p.id === rule.providerId);
  const list = useId();
  const directory = "directoryGroupId" in rule;
  const groups = provider?.directoryGroups ?? [];
  const selected = directory ? groups.find(group => group.id === rule.directoryGroupId) : undefined;
  const attributes = provider?.attributes ?? [];

  function selectSource(providerId: string, useDirectory?: boolean) {
    const source = config.providers.find(p => p.id === providerId);
    const target = { groupId: rule.groupId, exclusiveSet: rule.exclusiveSet, providerId };
    if (useDirectory ?? (source && source.directoryGroups.length && (directory || !source.attributes.length))) {
      change({ ...target, directoryGroupId: "" });
    } else if (directory) {
      change({ ...target, match: "all", conditions: [blankField()] });
    } else {
      change({ ...rule, providerId, conditions: rule.conditions.map(c => ({ ...c, attribute: "" })) });
    }
  }
  function setCondition(index: number, field: Field | null) {
    if (!directory) change({ ...rule, conditions: replace(rule.conditions, index, field) });
  }
  return <section className="identityGroupRule">
    <div className="identityGroupTarget">
      <label>{t("identityGroups.group")}
        <select required value={rule.groupId} onChange={e => change({ ...rule, groupId: e.target.value })}>
          <option value="">{t("identityGroups.select")}</option>
          {config.groups.map(group => <option key={group.id} value={group.id}>{group.name}</option>)}
        </select>
      </label>
      <label>{t("identityGroups.source")}
        <select required value={rule.providerId} onChange={e => selectSource(e.target.value)}>
          <option value="">{t("identityGroups.select")}</option>
          {rule.providerId && !provider && <option disabled value={rule.providerId}>{rule.providerId} · {t("identityGroups.unavailable")}</option>}
          {config.providers.map(p => <option key={p.id} value={p.id} disabled={!p.attributes.length && !p.directoryGroups.length}>{p.displayName}</option>)}
        </select>
      </label>
      <label>{t("identityGroups.exclusive")}
        <input list={sets} maxLength={64} value={rule.exclusiveSet} placeholder={t("identityGroups.optional")}
          onChange={e => change({ ...rule, exclusiveSet: e.target.value })} />
      </label>
    </div>
    {(directory ? attributes.length > 0 : groups.length > 0) &&
      <label>{t("identityGroups.basis")}
        <select value={directory ? "directory" : "profile"}
          onChange={e => selectSource(rule.providerId, e.target.value === "directory")}>
          <option value="profile" disabled={!attributes.length}>{t("identityGroups.profile")}</option>
          <option value="directory" disabled={!groups.length}>{t("identityGroups.directory")}</option>
        </select>
      </label>}
    {directory ? <label>{t("identityGroups.directory")}
      <input list={list} value={rule.search ?? selected?.name ?? ""} required={!rule.directoryGroupId}
        autoComplete="off" placeholder={t(rule.directoryGroupId && !selected ? "identityGroups.unavailable" : "identityGroups.search")}
        onChange={e => {
          const search = e.target.value;
          const group = groups.find(g => g.name === search);
          change({ ...rule, search, directoryGroupId: group?.id ?? "" });
        }} />
      <datalist id={list}>{groups.map(group => <option key={group.id} value={group.name} />)}</datalist>
    </label> : rule.conditions.map((field, index) => <Condition key={index} field={field} attributes={attributes}
      update={next => setCondition(index, next)} remove={rule.conditions.length === 1 ? undefined : () => setCondition(index, null)} />)}
    <div className="identityGroupTools">
      {!directory && rule.conditions.length > 1 && <select aria-label={t("identityGroups.match")} value={rule.match}
        onChange={e => change({ ...rule, match: e.target.value === "any" ? "any" : "all" })}>
        <option value="all">{t("identityGroups.all")}</option>
        <option value="any">{t("identityGroups.any")}</option>
      </select>}
      {!directory && <button type="button" disabled={rule.conditions.length >= 16}
        onClick={() => change({ ...rule, conditions: [...rule.conditions, blankField()] })}>{t("identityGroups.addCondition")}</button>}
      <button type="button" onClick={remove}>{t("identityGroups.removeRule")}</button>
    </div>
  </section>;
}

export function IdentityGroupsDialog({ workspaceId, onClose, onSaved, onLostAccess }: Props) {
  const { t } = useTranslation();
  const sets = useId();
  const endpoint = `/api/workspaces/${encodeURIComponent(workspaceId)}/identity-groups`;
  const [config, setConfig] = useState<Configuration>();
  const [rules, setRules] = useState<Draft[]>([]);
  const [result, setResult] = useState<Preview>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const feedback = useRef<HTMLParagraphElement>(null);
  const saving = useRef<AbortController | null>(null);
  const request = useMemo(() => {
    if (!config || !rules.every(complete)) return null;
    const next = rules.map(serialize);
    return JSON.stringify(next) === JSON.stringify(config.rules.map(draft).map(serialize)) ? null : { revision: config.revision, rules: next };
  }, [config, rules]);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    apiJson<Configuration>(endpoint, { signal }).then(configuration).then(data => {
      if (signal.aborted) return;
      setRules(data.rules.map(draft));
      setConfig(data);
    }).catch(e => {
      if (signal.aborted) return;
      if (e instanceof ApiError && e.message === "workspace_not_found") onLostAccess();
      else setError("identityGroups.loadFailed");
    });
    return () => { controller.abort(); saving.current?.abort(); };
  }, [endpoint, onLostAccess]);

  useEffect(() => {
    if (!request || !config) return;
    const controller = new AbortController();
    const signal = controller.signal;
    const timeout = window.setTimeout(() => {
      apiJson<Preview>(endpoint + "/preview", { ...jsonOptions("POST", request), signal })
        .then(data => preview(data, config.groups))
        .then(data => { if (!signal.aborted) setResult(data); })
        .catch(e => {
          if (signal.aborted) return;
          if (e instanceof ApiError && e.message === "workspace_not_found") onLostAccess();
          else setError(e instanceof ApiError && e.status === 409 ? "identityGroups.changed" : "identityGroups.previewFailed");
        });
    }, 300);
    return () => { window.clearTimeout(timeout); controller.abort(); };
  }, [config, endpoint, onLostAccess, request]);

  useEffect(() => {
    if (error && !busy) feedback.current?.focus();
  }, [busy, error]);

  function edit(next: Draft[]) {
    setResult(undefined);
    setError("");
    setRules(next);
  }

  function change(index: number, next: Draft) {
    const sameTarget = rules.find(r => r.groupId && r.groupId === next.groupId);
    if (rules[index].groupId !== next.groupId && sameTarget) next.exclusiveSet = sameTarget.exclusiveSet;
    edit(rules.map((r, i) => {
      if (i === index) return next;
      if (next.groupId && r.groupId === next.groupId) return { ...r, exclusiveSet: next.exclusiveSet };
      return r;
    }));
  }

  const canSave = request && result && !result.conflicts.length && error !== "identityGroups.changed";
  async function save() {
    if (!canSave || busy) return;
    const controller = new AbortController();
    saving.current = controller;
    setBusy(true);
    setError("");
    try {
      configuration(await apiJson<Configuration>(endpoint, { ...jsonOptions("PUT", request), signal: controller.signal }));
      if (!controller.signal.aborted) onSaved();
    } catch (e) {
      if (controller.signal.aborted) return;
      if (e instanceof ApiError && e.message === "workspace_not_found") onLostAccess();
      else setError(e instanceof ApiError && e.status === 409 ? "identityGroups.changed" : "identityGroups.saveFailed");
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  const blocker = config && (!config.groups.length ? "identityGroups.noGroups"
    : !config.providers.some(p => p.attributes.length || p.directoryGroups.length) ? "identityGroups.noSources" : "");
  const groupName = (id: string) => config?.groups.find(g => g.id === id)?.name;
  return <WorkspaceDialog wide title={t("identityGroups.title")} description="" className="identityGroupsDialog"
    onClose={onClose} busy={busy}>
    {!config && !error && <p role="status">{t("agentChat.loading")}</p>}
    <form onSubmit={e => { e.preventDefault(); void save(); }}>
      {config && <fieldset disabled={busy}>
        <datalist id={sets}>{[...new Set(rules.map(r => r.exclusiveSet).filter(Boolean))].map(s => <option key={s} value={s} />)}</datalist>
        {rules.map((rule, i) => <RuleEditor key={i} rule={rule} config={config} sets={sets}
          change={next => change(i, next)} remove={() => edit(replace(rules, i, null))} />)}
        {blocker ? <p>{t(blocker)}</p> : <button className="identityGroupAdd" type="button" disabled={rules.length >= 512}
          onClick={() => edit([...rules, { groupId: "", providerId: "", exclusiveSet: "", match: "all", conditions: [blankField()] }])}>
          <Plus aria-hidden="true" />{t("identityGroups.addRule")}
        </button>}
      </fieldset>}
      {error && <p ref={feedback} tabIndex={-1} role="alert" className="dialogError">{t(error)}
        {error === "identityGroups.previewFailed" && <button type="button"
          onClick={() => edit([...rules])}>{t("agentChat.retry")}</button>}
      </p>}
      {request && !result && !error && <p role="status">{t("identityGroups.checking")}</p>}
      {result && result.affectedGroupIds.length > 0 &&
        <p role="status">{t("identityGroups.affected")} · {result.affectedGroupIds.map(groupName).join("、")}</p>}
      {result?.conflicts.map(({groupId, reason}, index) =>
        <p key={index} role="alert" className="dialogError">{groupName(groupId)} · {t(`identityGroups.${reason}`)}</p>)}
      {config && (!blocker || config.rules.length > 0) && <footer>
        <button type="button" disabled={busy} onClick={onClose}>{t("agentRunRow.cancel")}</button>
        <button type="submit" className="isPrimary" disabled={busy || !canSave}>{t("modelSettings.save")}</button>
      </footer>}
    </form>
  </WorkspaceDialog>;
}
