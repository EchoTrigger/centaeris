import { useTranslation } from "../i18n";

export function newModelAccess() {
  return {
    chat: { allMembers: true, groupIds: [] },
    title: { allMembers: true, groupIds: [] },
  };
}

export function validGroups(groups) {
  return Array.isArray(groups) && groups.every(group => group && Object.keys(group).length === 2
    && typeof group.id === "string" && group.id && typeof group.name === "string")
    && new Set(groups.map(group => group.id)).size === groups.length;
}

export function validAudience(audience, groups) {
  if (!audience || typeof audience.allMembers !== "boolean" || !Array.isArray(audience.groupIds)) return false;
  const { allMembers, groupIds } = audience;
  return Object.keys(audience).length === 2 && (!allMembers || !groupIds.length)
    && new Set(groupIds).size === groupIds.length && groupIds.every(id => groups.some(group => group.id === id));
}

export function ModelAudience({ label, groups, value, onChange, disabled }) {
  const { t } = useTranslation();
  const selected = new Set(value.groupIds);
  const allMembers = t("modelSettings.allMembers");
  return <fieldset className="modelAudience" disabled={disabled}>
    <legend>{label}</legend>
    <div>
      <label><input type="checkbox" checked={value.allMembers}
        onChange={event => onChange({ allMembers: event.target.checked, groupIds: [] })} />
        <span>{allMembers}</span>
      </label>
      {groups.map(group => <label key={group.id}>
        <input type="checkbox" checked={selected.has(group.id)} onChange={event => onChange({
          allMembers: false,
          groupIds: event.target.checked ? [...value.groupIds, group.id] : value.groupIds.filter(id => id !== group.id),
        })} />
        <span>{group.name.trim().toLowerCase() === allMembers.toLowerCase()
          ? t("modelSettings.namedGroup", { name: group.name }) : group.name}</span>
      </label>)}
    </div>
    {!value.allMembers && !selected.size && <small role="status">{t("modelSettings.noMembers")}</small>}
  </fieldset>;
}

export function ModelAccessFields({ groups, access, onChange, disabled }) {
  const { t } = useTranslation();
  return <>
    <ModelAudience label={t("modelSettings.chatAccess")} groups={groups} value={access.chat}
      disabled={disabled} onChange={chat => onChange({ ...access, chat })} />
    <ModelAudience label={t("modelSettings.titleAccess")} groups={groups} value={access.title}
      disabled={disabled} onChange={title => onChange({ ...access, title })} />
  </>;
}
