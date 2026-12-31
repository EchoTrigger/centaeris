import { useState } from "react";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import { ActionDialog } from "./IdentityGroupActions";
import { type Context, base, useRequest } from "./IdentityGroupApi";
import { type Action, type Catalog, type Member, canExclude, catalogSchema, contributorSchema, exclusiveSet } from "./IdentityGroupRules";
import { ErrorNotice } from "./IdentityGroupViews";

type Props = Context & {
  groupId: string; member?: Member; onClose: () => void;
  onSelect: (ruleId: string, member: Member) => void;
};

function Contributors({ context, catalog, member }: { context: Props; catalog: Catalog; member: Member }) {
  const { t } = useTranslation();
  const { workspaceId, groupId, onLostAccess, onClose, onSelect } = context;
  const result = useRequest(base(workspaceId) + "/groups/" + encodeURIComponent(groupId)
    + "/members/" + encodeURIComponent(member.membershipId) + "/rules", contributorSchema, onLostAccess);
  const rules = catalog.rules.filter(item => result.data?.ruleIds.includes(item.ruleId));
  return <WorkspaceDialog title={t("identityGroups.excludeMember")} description={member.ruleLabel} onClose={onClose} className="igDialog">
    <div className="ig igStack">
      <p>{t("identityGroups.contributors")}</p>
      <ErrorNotice error={result.error} retry={result.reload} />
      {result.loading && t("identityGroups.checking")}
      {rules.map(({ ruleId, rule, state }) => <button className="igName" type="button" key={ruleId}
        disabled={!canExclude(rule, member.userId)} onClick={() => onSelect(ruleId, member)}>
        {rule.name} · {catalog.providers.find(source => source.id === rule.providerId)?.displayName ?? rule.providerId}
        {" · "}{t("identityGroups." + state)}
        {!canExclude(rule, member.userId) && <small> · {t("identityGroups.exclusionLimit")}</small>}
      </button>)}
      {result.data && !rules.length && <p>{t("identityGroups.noContributor")}</p>}
      <small>{t("identityGroups.pauseHint")}</small>
    </div>
  </WorkspaceDialog>;
}

function GroupControls({ context, catalog, refresh }: { context: Props; catalog: Catalog; refresh: () => void }) {
  const { t } = useTranslation();
  const { groupId, member } = context;
  const group = catalog.groups.find(option => option.id === groupId);
  const [value, setValue] = useState(group?.exclusiveSet ?? "");
  const [dialog, setDialog] = useState<{ action: Action; name: string }>();
  if (!group?.managed) return <ErrorNotice error={{ message: t("identityGroups.changed") }} retry={refresh} />;
  return <>
    <div className="igInline">
      <label>{t("identityGroups.exclusive")}
        <input maxLength={64} placeholder={t("identityGroups.optional")} value={value} onChange={event => setValue(event.target.value)} />
      </label>
      <button type="button" disabled={group.exclusiveSet === value.trim() || !exclusiveSet.safeParse(value).success}
        onClick={() => setDialog({ action: { intent: "changeExclusiveSet", groupId, exclusiveSet: value.trim() }, name: group.name })}>
        {t("identityGroups.changeExclusiveSet")}
      </button>
    </div>
    {!!group.retainedRules.length && <div className="igStack">
      <h3>{t("identityGroups.deletedAssignments")}</h3>
      {group.retainedRules.map(entry => <div className="igInline" key={entry.ruleId}>
        <span>{entry.name} · {t("identityGroups.kept", { total: entry.count })}</span>
        <button type="button" onClick={() => setDialog({ action: { intent: "revoke", ruleId: entry.ruleId }, name: entry.name })}>
          {t("identityGroups.revoke")}
        </button>
      </div>)}
    </div>}
    {dialog && <ActionDialog context={context} catalog={catalog} action={dialog.action} name={dialog.name}
      refresh={refresh} onClose={() => setDialog(undefined)} onDone={() => { refresh(); context.onChanged?.(); }} />}
    {member && <Contributors context={context} catalog={catalog} member={member} />}
  </>;
}

export function IdentityManagedGroup(context: Props) {
  const { t } = useTranslation();
  const { data, error, loading, reload } = useRequest(base(context.workspaceId), catalogSchema, context.onLostAccess);
  return <div className="ig igManaged">
    {loading && t("identityGroups.checking")}
    <ErrorNotice error={error} retry={reload} />
    {data && <GroupControls context={context} catalog={data} refresh={reload} />}
  </div>;
}
