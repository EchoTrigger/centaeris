import { useEffect, useState } from "react";
import { apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { useSourceMutation } from "./spaceSourceRequests";
import "./SourceAudience.css";

function sameIds(left, right) {
  return left.length === right.length && left.every(id => right.includes(id));
}

function checkedAudience(data) {
  if (!data || Object.keys(data).length !== 3 || typeof data.revision !== "string" || !/^[a-f0-9]{64}$/.test(data.revision) ||
    !Array.isArray(data.groups) || !Array.isArray(data.groupIds) ||
    !data.groups.every(group => group && Object.keys(group).length === 2 &&
      typeof group.id === "string" && group.id && typeof group.name === "string" && group.name) ||
    new Set(data.groups.map(group => group.id)).size !== data.groups.length ||
    new Set(data.groupIds).size !== data.groupIds.length ||
    !data.groupIds.every(id => data.groups.some(group => group.id === id))) {
    throw new Error("source_audience_invalid");
  }
  return data;
}

export function useSourceAudience(endpoint, allowed, grants) {
  const [loaded, setLoaded] = useState(null);
  const [draft, setDraft] = useState(null);
  const [saved, setSaved] = useState(false);
  const { pending, error, mutate, clearError } = useSourceMutation();
  const url = `${endpoint}/audience`;

  useEffect(() => {
    setSaved(false);
    if (!allowed || !grants) {
      setLoaded(null);
      setDraft(null);
      return;
    }
    const controller = new AbortController();
    apiJson(url, { signal: controller.signal, cache: "no-store" }).then(checkedAudience).then(data => {
      if (!controller.signal.aborted) setLoaded({ grants, data });
    }).catch(() => {
      if (!controller.signal.aborted) setLoaded({ grants, failed: true });
    });
    return () => controller.abort();
  }, [allowed, grants, url]);

  const current = loaded?.grants === grants ? loaded : null;
  const data = current?.data;
  const selected = draft?.groupIds ?? data?.groupIds ?? [];
  const restricted = draft?.restricted ?? selected.length > 0;
  const changed = data && draft && (!sameIds(data.groupIds, draft.original) ||
    !selected.every(id => data.groups.some(group => group.id === id)));
  const stale = changed || error?.status === 409;
  const conflicts = restricted && selected.length && grants ? grants.filter(grant => !selected.includes(grant.workspaceGroupId)) : [];
  const dirty = data && !sameIds(selected, data.groupIds);
  const canSave = dirty && !pending && !stale && (!restricted || selected.length > 0) && !conflicts.length;

  function update(restricted, groupIds) {
    setSaved(false);
    clearError();
    setDraft({ restricted, groupIds, original: data.groupIds });
  }

  async function save() {
    if (!canSave) return;
    const response = await mutate(async signal => {
      const result = checkedAudience(await apiJson(url, {
        ...jsonOptions("PUT", { revision: data.revision, groupIds: selected }), signal,
      }));
      if (!sameIds(result.groupIds, selected)) throw new Error("source_audience_invalid");
      return result;
    });
    if (response) {
      setDraft(null);
      setSaved(true);
      setLoaded({ grants, data: response });
    }
  }

  function canGrant(id) {
    return !allowed || (data && !stale && (!data.groupIds.length || data.groupIds.includes(id))
      && (!restricted || selected.includes(id)));
  }

  return { allowed, data, failed: current?.failed, pending, error, selected, restricted, stale,
    conflicts, dirty, canSave, saved, save, canGrant, update, clearError };
}

export function SourceAudience({ audience, busy, groupName, reload }) {
  const { t } = useTranslation();
  const { allowed, data, selected, restricted, stale, conflicts, dirty, canSave, update } = audience;
  if (!allowed) return null;
  if (!data && !audience.failed) return <p role="status">{t("agentChat.loading")}</p>;
  if (audience.failed || stale) return <div className="spaceSourceActions">
    <p role="alert" className="spaceSourceError">{t(stale ? "space.audienceChanged" : "space.grantLoadFailed")}</p>
    <button type="button" className="workspacePageSecondaryButton" disabled={busy} onClick={reload}>{t("issues.reload")}</button>
  </div>;

  function select(id, checked) {
    update(true, checked ? [...selected, id] : selected.filter(value => value !== id));
  }

  return <div className="sourceAudience">
    <label><input type="checkbox" disabled={busy} checked={restricted}
      onChange={event => update(event.target.checked, event.target.checked ? data.groupIds : [])} />
      {t("space.audienceLimit")}
    </label>
    {restricted && (data.groups.length ? <div className="sourceAudienceChoices">
      {data.groups.map(group => <label key={group.id}>
        <input type="checkbox" checked={selected.includes(group.id)} disabled={busy}
          onChange={event => select(group.id, event.target.checked)} />
        <span>{group.name}</span>
      </label>)}
    </div> : <p className="catalogDescription">{t("space.audienceEmpty")}</p>)}
    {conflicts.length > 0 && <p role="alert" className="spaceSourceError">
      {t("space.audienceConflict", { names: conflicts.map(groupName).join(t("space.audienceSeparator")) })}
    </p>}
    {audience.error && <p className="spaceSourceError" role="alert">{t("space.audienceFailed")}</p>}
    {(dirty || (restricted && data.groups.length > 0 && !selected.length)) && <button type="button" className="workspacePageSecondaryButton" disabled={!canSave || busy}
      onClick={audience.save}>{t("space.saveChanges")}</button>}
    {audience.saved && <p role="status" className="spaceSourceFeedback">{t("space.audienceSaved")}</p>}
  </div>;
}
