import { ChevronRight } from "lucide-react";
import { useState } from "react";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import { type Context, useDetails, useMembers, useMissing, usePreview, useTestOptions, useWrite } from "./IdentityGroupApi";
import type { Impact as MembershipImpact } from "./IdentityGroupContract";
import { type Action, type GroupRules, type Item, ruleGroups } from "./IdentityGroupRules";
import { Conflicts, ErrorNotice, Expiry, RuleChanges } from "./IdentityGroupViews";

export function actions(item: Item) {
  return item.availableActions.flatMap<Action>(intent =>
    intent === "edit" || intent === "test" ? [] : [{ intent, ruleId: item.ruleId }]);
}

function Impact({ impact, intent, unpublished, retention }: {
  retention: Item["retained"] | null; impact: MembershipImpact; intent: Action["intent"]; unpublished: { id: string; name: string }[];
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
    {!!retention?.count && <div className="igRetention">
      {t("identityGroups.kept", { total: retention.count })}
      <Expiry retention={retention} />
    </div>}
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

export function ActionDialog({ context, revision, action, item, group, name, onClose, onDone, refresh }: {
  context: Context; revision: string; action: Action; item?: Item; group?: GroupRules["group"]; name: string;
  onClose: () => void; onDone: () => void; refresh: () => void;
}) {
  const { t } = useTranslation();
  const [removeAssignments, setRemove] = useState(false);
  const { intent } = action;
  const preview = usePreview(context, action.intent === "delete"
    ? { intent: "delete", ruleId: action.ruleId, revision, removeAssignments }
    : action.intent === "changeExclusiveSet" ? { ...action, revision } : { intent: action.intent, ruleId: action.ruleId, revision }, 0, item);
  const detail = useDetails(context, intent === "activate" && item?.publication === "changed" ? item.ruleId : undefined);
  const options = useTestOptions(context, revision, intent === "activate");
  const targets = options.data && new Map(options.data.targets.map(group => [group.id, group]));
  const takeover = item?.candidateTargets.filter(group => targets?.get(group.id)?.managed === false) ?? [];
  const exclusions = detail.data?.candidate.excludedUserIds.length || detail.data?.published?.excludedUserIds.length;
  const members = useMembers(context, Boolean(exclusions));
  const write = useWrite(context);
  const stale = (detail.data && (detail.data.revision !== revision || !detail.data.summary.availableActions.includes("activate")))
    || (targets && item?.candidateTargets.some(group => !targets.has(group.id)));
  const error = write.error ?? preview.error ?? detail.error ?? members.error ?? options.error ?? (stale ? { message: t("identityGroups.changed"), stale: true } : undefined);
  useMissing(error, refresh);
  const result = preview.data?.kind === "impact" ? preview.data : undefined;
  const unpublished = intent === "revoke" && item?.publication === "changed" && result
    ? item.candidateTargets.filter(target => !result.impact.groups.some(row => row.groupId === target.id)) : [];
  const loading = preview.loading || detail.loading || members.loading || options.loading;
  const ready = result && !loading && !detail.error && !members.error && !options.error && !error?.stale;
  async function apply() {
    if (!ready || !result || write.busy) return;
    if (await write.submit({ action, preview: result, removeAssignments })) onDone();
  }
  function retry() {
    if (error?.stale) refresh();
    else if (detail.error) detail.reload();
    else if (members.error) members.reload();
    else if (options.error) options.reload();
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
        {group?.exclusiveSet || t("identityGroups.none")}
        <ChevronRight aria-hidden="true" />{action.exclusiveSet || t("identityGroups.none")}
      </strong>}
      <div aria-live="polite">
        {loading && <p>{t("identityGroups.checking")}</p>}
        {result && !error?.stale && takeover.length > 0 && <p>{t("identityGroups.takeover", {
          groups: takeover.map(group => group.name).join(t("identityGroups.separator")),
        })}</p>}
        <Conflicts groups={item ? ruleGroups(item) : group ? [group] : []} preview={preview.data} />
        {result && !error?.stale && <Impact impact={result.impact} retention={result.retention} intent={intent} unpublished={unpublished} />}
      </div>
      {detail.data && !error?.stale && <RuleChanges detail={detail.data} members={members.data} />}
      <ErrorNotice error={error} retry={write.error && !write.error.stale ? undefined : retry} />
    </div>
    <footer>
      <button type="button" autoFocus disabled={write.busy} onClick={onClose}>{t("agentRunRow.cancel")}</button>
      <button type="button" className={intent === "revoke" || intent === "delete" ? "isPermanentDelete" : "isPrimary"}
        disabled={!ready || write.busy} onClick={() => void apply()}>{write.busy ? t("confirmDialog.confirming") : t("confirmDialog.confirm")}</button>
    </footer>
  </WorkspaceDialog>;
}
