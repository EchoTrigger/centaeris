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

function Impact({ catalog, impact }: { catalog: Catalog; impact: NonNullable<Preview["impact"]> }) {
  const { t } = useTranslation();
  const changes = ["added", "retained", "removed", "pending"] as const;
  const totals = ["members", "assignments", "conflicts", "resolved", "independent"] as const;
  return <>
    <dl className="igTotals">{totals.map(key => <div key={key}>
      <dt>{t("identityGroups." + key)}</dt><dd>{impact[key]}</dd>
    </div>)}</dl>
    <div className="igTable"><table>
      <thead><tr><th scope="col">{t("identityGroups.group")}</th>
        {changes.map(key => <th key={key} scope="col">{t("identityGroups." + key)}</th>)}
      </tr></thead>
      <tbody>{impact.groups.map(row => {
        const restricted = catalog.groups.find(group => group.id === row.groupId)?.restrictedCount;
        return <tr key={row.groupId}>
          <th scope="row">{groupName(catalog, row.groupId)}
            {Boolean(restricted) && <small>{t("identityGroups.restricted", { total: restricted })}</small>}
          </th>
          {changes.map(key => <td key={key}>{row[key] ?? t("identityGroups.unknown")}</td>)}
        </tr>;
      })}</tbody>
      <tfoot><tr><th scope="row">{t("identityGroups.total")}</th>
        {changes.map(key => <td key={key}>{impact[key] ?? t("identityGroups.unknown")}</td>)}
      </tr></tfoot>
    </table></div>
    {impact.added + impact.retained + impact.removed > impact.assignments && <p>{t("identityGroups.reassigned")}</p>}
    {impact.pending === null && <p>{t("identityGroups.limited")}</p>}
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
  const item = intent === "activate" ? catalog.rules.find(r => r.ruleId === action.ruleId) : undefined;
  const detail = useRequest(item?.version && item.hasChanges ? base(context.workspaceId) + "/rules/" + item.ruleId : null,
    detailSchema, context.onLostAccess);
  const exclusions = detail.data?.item.rule.excludedUserIds.length || detail.data?.published?.excludedUserIds.length;
  const members = useRequest(exclusions ? "/api/workspaces/" + encodeURIComponent(context.workspaceId) + "/members" : null,
    memberSchema, context.onLostAccess);
  const write = useWrite(context);
  const stale = detail.data && (detail.data.revision !== revision || detail.data.item.ruleId !== item?.ruleId);
  const error = write.error ?? preview.error ?? detail.error ?? members.error ?? (stale ? { message: t("identityGroups.changed"), stale: true } : undefined);
  const otherGroups = preview.data?.affectedGroupIds.filter(id =>
    !preview.data?.impact?.groups.some(group => group.groupId === id)) ?? [];
  const confirmation = preview.data?.confirmation;
  const ready = confirmation && preview.data?.impact && !preview.data.conflicts.length && !detail.loading && !detail.error &&
    !members.loading && !members.error && !error?.stale;
  async function apply() {
    if (!ready || write.busy) return;
    const common = { revision, confirmation };
    const result = action.intent === "changeExclusiveSet"
      ? await write.submit("/groups/" + encodeURIComponent(action.groupId) + "/exclusive-set", "PUT",
        { ...common, exclusiveSet: action.exclusiveSet }, null)
      : await write.submit("/rules/" + action.ruleId + "/" + action.intent, "POST", { ...common, ...option }, action.ruleId);
    if (result) onDone();
  }
  function retry() {
    if (error?.stale) refresh();
    else if (detail.error) detail.reload();
    else if (members.error) members.reload();
    else preview.reload();
  }
  const title = t("identityGroups." + intent);
  return <WorkspaceDialog title={title} description={name} busy={write.busy} onClose={onClose} wide className="igDialog">
    <div className="ig igAction">
      <p>{t("identityGroups." + intent + "Hint")}</p>
      {intent === "delete" && <label className="igInline">
        <input type="checkbox" checked={removeAssignments} disabled={write.busy}
          onChange={event => { setRemove(event.target.checked); write.clearError(); }} />
        {t("identityGroups.removeAssignments")}
      </label>}
      {intent === "changeExclusiveSet" && <strong>
        {catalog.groups.find(g => g.id === action.groupId)?.exclusiveSet || t("identityGroups.none")}
        {" → "}{action.exclusiveSet || t("identityGroups.none")}
      </strong>}
      {detail.data && !stale && <RuleComparison catalog={catalog} previous={detail.data.published}
        rule={detail.data.item.rule} members={members.data?.members} />}
      <div aria-live="polite">
        {(preview.loading || detail.loading || members.loading) && <p>{t("identityGroups.checking")}</p>}
        <Conflicts catalog={catalog} preview={preview.data} />
        {preview.data?.impact && !error?.stale && <>
          <Impact catalog={catalog} impact={preview.data.impact} />
          {!!otherGroups.length && <p>{t("identityGroups.otherGroups", {
            groups: otherGroups.map(id => groupName(catalog, id)).join(", "),
          })}</p>}
        </>}
      </div>
      <ErrorNotice error={error} retry={write.error && !write.error.stale ? undefined : retry} />
    </div>
    <footer>
      <button type="button" disabled={write.busy} onClick={onClose}>{t("agentRunRow.cancel")}</button>
      <button type="button" className={intent === "revoke" || intent === "delete" ? "isPermanentDelete" : "isPrimary"}
        disabled={!ready || write.busy} onClick={() => void apply()}>{write.busy ? t("confirmDialog.confirming") : t("confirmDialog.confirm")}</button>
    </footer>
  </WorkspaceDialog>;
}
