import { ChevronRight } from "lucide-react";
import { useState } from "react";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import { type Context, base, usePreview, useRequest, useWrite } from "./IdentityGroupApi";
import { type Action, type Catalog, type Item, type Preview, detailSchema, groupName, memberSchema } from "./IdentityGroupRules";
import { Conflicts, ErrorNotice, RuleComparison } from "./IdentityGroupViews";

export function actions(item: Item) {
  const choices: Exclude<Action, { groupId: string }>[] = [];
  const { ruleId } = item;
  if (item.state === "active") {
    choices.push({ intent: "deactivate", ruleId });
  } else {
    if (item.sourceAvailable) choices.push({ intent: "activate", ruleId });
    if (item.retained.count > 0) choices.push({ intent: "revoke", ruleId });
    choices.push({ intent: "delete", ruleId });
  }
  return choices;
}

type MembershipImpact = NonNullable<Preview["impact"]>;

function Impact({ impact, intent, unpublished }: {
  impact: MembershipImpact; intent: Action["intent"]; unpublished: { id: string; name: string }[];
}) {
  const { t } = useTranslation();
  const { distribution, effectiveMembersChanged, groups, pending } = impact;
  const changes = groups.filter(row => row.effective.lost || row.effective.gained || row.conflicts || row.pending !== 0);
  const reasons = groups.map(row => {
    const details = [];
    const d = row.distribution;
    if (d && intent !== "revoke") {
      for (const key of ["added", "removed", "retained"] as const) {
        if (d[key]) details.push(t("identityGroups." + key, { total: d[key] }));
      }
    }
    if (row.independent) details.push(t("identityGroups.independent", { total: row.independent }));
    if (row.resolved) details.push(t("identityGroups.resolved", { total: row.resolved }));
    if (row.restrictedCount) details.push(t("identityGroups.restrictedCount", { total: row.restrictedCount }));
    return { id: row.groupId, name: row.name, details };
  }).filter(row => row.details.length);
  return <>
    {!effectiveMembersChanged && <div className="igNoChange">{t("identityGroups.noChange")}</div>}
    {!!changes.length && <dl className="igDeltas">{changes.map(row => {
      const { lost, gained } = row.effective;
      return <div key={row.groupId}>
        <dt>{row.name}</dt>
        <dd>
          {!!lost && <span className="igLoss">{t("identityGroups.lost", { total: lost })}</span>}
          {!!gained && <span className="igGain">{t(row.resolved === gained ? "identityGroups.restored" : "identityGroups.gained", { total: gained })}</span>}
          {!!row.conflicts && <span className="igLoss">{t("identityGroups.conflicts", { total: row.conflicts })}</span>}
          {row.pending !== 0 && <span>{row.pending === null ? t("identityGroups.pendingUnknown")
            : t("identityGroups.pending", { total: row.pending })}</span>}
        </dd>
      </div>;
    })}</dl>}
    <details className="igImpact">
      <summary><ChevronRight aria-hidden="true" />{t("identityGroups.details")}</summary>
      <div>
        {distribution
          ? t(intent === "revoke" ? "identityGroups.revokedTotals" : "identityGroups.assignmentTotals",
            { assignments: impact.assignments, members: effectiveMembersChanged })
          : t("identityGroups.membersChanged", { members: effectiveMembersChanged })}
        {intent === "activate" && pending !== null && (groups.length > 1 || !pending) &&
          <p>{t("identityGroups.pending", { total: pending })}</p>}
        {!!distribution?.reissued && <p>{t("identityGroups.reassigned", { total: distribution.reissued })}</p>}
        <dl>
          {reasons.map(({ id, name, details }) => <div key={id}>
            <dt>{name}</dt><dd>{details.join(t("identityGroups.separator"))}</dd>
          </div>)}
          {unpublished.map(({ id, name }) => <div key={id}>
            <dt>{name}</dt><dd>{t("identityGroups.unpublished")}</dd>
          </div>)}
        </dl>
      </div>
    </details>
  </>;
}

export function ActionDialog({ context, catalog, action, name, onClose, onDone, refresh }: {
  context: Context; catalog: Catalog; action: Action; name: string;
  onClose: () => void; onDone: () => void; refresh: () => void;
}) {
  const { t } = useTranslation();
  const [removeAssignments, setRemove] = useState(false);
  const { intent } = action;
  const revision = catalog.revision;
  const option = intent === "delete" ? { removeAssignments } : {};
  const preview = usePreview(context, { ...action, ...option, revision });
  const item = "ruleId" in action ? catalog.rules.find(r => r.ruleId === action.ruleId) : undefined;
  const detail = useRequest(intent === "activate" && item?.version && item.hasChanges ? base(context.workspaceId) + "/rules/" + item.ruleId : null,
    detailSchema, context.onLostAccess);
  const exclusions = detail.data?.item.rule.excludedUserIds.length || detail.data?.published?.excludedUserIds.length;
  const members = useRequest(exclusions ? "/api/workspaces/" + encodeURIComponent(context.workspaceId) + "/members" : null,
    memberSchema, context.onLostAccess);
  const write = useWrite(context);
  const stale = detail.data && (detail.data.revision !== revision || detail.data.item.ruleId !== item?.ruleId);
  const error = write.error ?? preview.error ?? detail.error ?? members.error ?? (stale ? { message: t("identityGroups.changed"), stale: true } : undefined);
  const impact = preview.data?.impact;
  const unpublished = intent === "revoke" && item?.hasChanges && impact
    ? item.rule.targets.filter(target => !impact.groups.some(row => row.groupId === target.groupId))
      .map(({ groupId }) => ({ id: groupId, name: groupName(catalog, groupId) })) : [];
  const confirmation = preview.data?.confirmation;
  const ready = confirmation && impact && preview.data?.conflicts.length === 0 && !detail.loading && !detail.error &&
    !members.loading && !members.error && !error?.stale;
  async function apply() {
    if (!ready || write.busy) return;
    const common = { revision, confirmation };
    const expected = { intent, impact };
    const result = action.intent === "changeExclusiveSet"
      ? await write.submit("/groups/" + encodeURIComponent(action.groupId) + "/exclusive-set", "PUT",
        { ...common, exclusiveSet: action.exclusiveSet }, null, expected)
      : await write.submit("/rules/" + action.ruleId + "/" + action.intent, "POST", { ...common, ...option }, action.ruleId, expected);
    if (result) onDone();
  }
  function retry() {
    if (error?.stale) refresh();
    else if (detail.error) detail.reload();
    else if (members.error) members.reload();
    else preview.reload();
  }
  const revoke = intent === "revoke";
  const title = revoke ? t("identityGroups.revokeTitle", { name }) : t("identityGroups." + intent);
  return <WorkspaceDialog title={title} description={revoke ? undefined : name} busy={write.busy} onClose={onClose}
    wide={Boolean(detail.data)} className="igDialog igActionDialog">
    <div className="ig igAction">
      {(intent === "deactivate" || intent === "delete") && <p>{t("identityGroups." + intent + "Hint")}</p>}
      {intent === "delete" && <label className="igInline">
        <input type="checkbox" checked={removeAssignments} disabled={write.busy}
          onChange={event => { setRemove(event.target.checked); write.clearError(); }} />
        {t("identityGroups.removeAssignments")}
      </label>}
      {intent === "changeExclusiveSet" && <strong>
        {catalog.groups.find(g => g.id === action.groupId)?.exclusiveSet || t("identityGroups.none")}
        <ChevronRight aria-hidden="true" />{action.exclusiveSet || t("identityGroups.none")}
      </strong>}
      {detail.data && !stale && <RuleComparison catalog={catalog} previous={detail.data.published}
        rule={detail.data.item.rule} members={members.data?.members} />}
      <div aria-live="polite">
        {(preview.loading || detail.loading || members.loading) && <p>{t("identityGroups.checking")}</p>}
        <Conflicts catalog={catalog} preview={preview.data} />
        {impact && !error?.stale && <Impact impact={impact} intent={intent} unpublished={unpublished} />}
      </div>
      <ErrorNotice error={error} retry={write.error && !write.error.stale ? undefined : retry} />
    </div>
    <footer>
      <button type="button" autoFocus disabled={write.busy} onClick={onClose}>{t("agentRunRow.cancel")}</button>
      <button type="button" className={intent === "revoke" || intent === "delete" ? "isPermanentDelete" : "isPrimary"}
        disabled={!ready || write.busy} onClick={() => void apply()}>{write.busy ? t("confirmDialog.confirming") : t("confirmDialog.confirm")}</button>
    </footer>
  </WorkspaceDialog>;
}
