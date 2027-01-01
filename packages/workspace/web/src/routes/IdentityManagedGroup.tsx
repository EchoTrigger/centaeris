import { useState } from "react";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import { ActionDialog } from "./IdentityGroupActions";
import { type Context, useGroupRules, useMemberRules, useMissing } from "./IdentityGroupApi";
import { exclusiveSet } from "./IdentityGroupContract";
import type { Action, Member } from "./IdentityGroupRules";
import { ErrorNotice } from "./IdentityGroupViews";

type Props = Context & {
  groupId: string; member?: Member; onClose: () => void; onMissing: () => void;
  onSelect: (ruleId: string, member: Member) => void;
};

function Contributors({ context, member }: { context: Props; member: Member }) {
  const { t } = useTranslation();
  const { groupId, onClose, onSelect } = context;
  const result = useMemberRules(context, { ...member, groupId });
  useMissing(result.error, context.onMissing);
  return <WorkspaceDialog title={t("identityGroups.excludeMember")} description={member.ruleLabel} onClose={onClose} className="igDialog">
    <div className="ig igStack">
      <p>{t("identityGroups.contributors")}</p>
      <ErrorNotice error={result.error} retry={result.reload} />
      {result.loading && t("identityGroups.checking")}
      {result.data?.sources.map(({ ruleId, source, state, name, exclusionStatus, expiresAt }) =>
        <button className="igName" type="button" key={ruleId}
          disabled={exclusionStatus !== "available" && exclusionStatus !== "deactivateFirst"}
          onClick={() => onSelect(ruleId, member)}>
          {name} · {source.displayName} · {t("identityGroups." + state)}
          {state === "deletedRetention" && <small> · {new Date(expiresAt).toLocaleString()}</small>}
          {exclusionStatus === "limitReached" && <small> · {t("identityGroups.exclusionLimit")}</small>}
          {exclusionStatus === "excluded" && <small> · {t("identityGroups.excluded")}</small>}
        </button>)}
      {result.data && !result.data.sources.length && <p>{t("identityGroups.noContributor")}</p>}
      <small>{t("identityGroups.pauseHint")}</small>
    </div>
  </WorkspaceDialog>;
}

function GroupControls({ context }: { context: Props }) {
  const { t } = useTranslation();
  const { groupId, member } = context;
  const [value, setValue] = useState<string>();
  const [dialog, setDialog] = useState<{ action: Action; name: string }>();
  const result = useGroupRules(context, groupId, !member && !dialog && value === undefined);
  useMissing(result.error, context.onMissing);
  const rules = result.data;
  if (result.loading) return t("identityGroups.checking");
  if (!rules || !rules.group.managed) {
    return <ErrorNotice error={result.error ?? { message: t("identityGroups.changed") }} retry={result.reload} />;
  }
  const { group, revision, links, availableActions } = rules;
  const deleted = links.filter(entry => entry.kind === "deletedRetention");
  const current = value ?? group.exclusiveSet;
  function refresh() {
    setDialog(undefined);
    setValue(undefined);
    result.reload();
  }
  return <>
    {availableActions.includes("changeExclusiveSet") && <div className="igInline">
      <label>{t("identityGroups.exclusive")}
        <input placeholder={t("identityGroups.optional")} value={current}
          onChange={event => setValue([...event.target.value].slice(0, 64).join(""))} />
      </label>
      <button type="button" disabled={group.exclusiveSet === current.trim() || !exclusiveSet.safeParse(current).success}
        onClick={() => setDialog({ action: { intent: "changeExclusiveSet", groupId, exclusiveSet: current.trim() }, name: group.name })}>
        {t("identityGroups.changeExclusiveSet")}
      </button>
    </div>}
    {!!deleted.length && <div className="igStack">
      <h3>{t("identityGroups.deletedAssignments")}</h3>
      {deleted.map(entry => <div className="igInline" key={entry.ruleId}>
        <span>{entry.name} · {t("identityGroups.kept", { total: entry.retained.count })}</span>
        {entry.availableActions.includes("revoke") && <button type="button"
          onClick={() => setDialog({ action: { intent: "revoke", ruleId: entry.ruleId }, name: entry.name })}>
          {t("identityGroups.revoke")}
        </button>}
      </div>)}
    </div>}
    {dialog && <ActionDialog context={context} revision={revision} group={group} action={dialog.action} name={dialog.name}
      refresh={refresh} onClose={() => setDialog(undefined)} onDone={() => { refresh(); context.onChanged?.(); }} />}
    {member && <Contributors context={context} member={member} />}
  </>;
}

export default function IdentityManagedGroup(context: Props) {
  return <div className="ig igManaged"><GroupControls context={context} /></div>;
}
