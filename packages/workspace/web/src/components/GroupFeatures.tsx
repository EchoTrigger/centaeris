import { useEffect, useRef, useState, type FormEvent } from "react";
import { useRevalidator } from "react-router";
import { ApiError, apiJson, jsonOptions } from "../api";
import { useTranslation } from "../i18n";
import { WORKSPACE_NAVIGATION_ICONS } from "../shell/workspaceNavigationIcons";
import {
  PRIMARY_NAVIGATION_ITEMS, isWorkspaceFeatureItems, type WorkspaceFeatureId,
} from "../shell/workspaceNavigationItems";

type Selection = WorkspaceFeatureId[] | null;
type Policy = { items: Selection; revision: number };
type Props = {
  workspaceId: string;
  groupId: string;
  allMembersId: string;
  draft?: Policy;
  onDraft: (draft?: Policy) => void;
  onSaved: () => void;
  onLostAccess: () => void;
};

function readPolicy(value: Policy, custom: boolean) {
  if (!value || !Number.isSafeInteger(value.revision) || value.revision < 0 ||
      !isWorkspaceFeatureItems(value.items) ||
      (value.items === null && !custom)) {
    throw new Error("group_features_invalid");
  }
  return value;
}

function sameSelection(left: Selection, right: Selection) {
  if (!left || !right) return left === right;
  return left.length === right.length && left.every(item => right.includes(item));
}

export function GroupFeatures(props: Props) {
  const [revision, setRevision] = useState(0);
  return <FeatureForm key={revision} {...props} onReload={() => {
    props.onDraft();
    setRevision(value => value + 1);
  }} />;
}

function FeatureForm({ workspaceId, groupId, allMembersId, draft, onDraft, onSaved, onLostAccess, onReload }: Props & { onReload: () => void }) {
  const { t } = useTranslation();
  const revalidator = useRevalidator();
  const path = `/api/workspaces/${encodeURIComponent(workspaceId)}/groups/`;
  const endpoint = path + encodeURIComponent(groupId) + "/features";
  const custom = groupId !== allMembersId;
  const [policy, setPolicy] = useState<Policy>();
  const [inherited, setInherited] = useState<Selection>(null);
  const [saving, setSaving] = useState(false);
  const [failure, setFailure] = useState<"load" | "save" | "stale">();
  const pending = useRef<AbortController | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setPolicy(undefined);
    setFailure(undefined);
    Promise.all([
      apiJson<Policy>(endpoint, { signal }),
      custom ? apiJson<Policy>(path + encodeURIComponent(allMembersId) + "/features", { signal }) : null,
    ]).then(([current, baseline]) => {
      if (signal.aborted) return;
      if (baseline) setInherited(readPolicy(baseline, false).items);
      setPolicy(readPolicy(current, custom));
    }).catch(error => {
      if (signal.aborted) return;
      if (error instanceof ApiError && error.message === "workspace_not_found") onLostAccess();
      else setFailure("load");
    });
    return () => {
      controller.abort();
      pending.current?.abort();
    };
  }, [endpoint, path, allMembersId, custom, onLostAccess]);

  const selection = draft ?? policy;
  if (failure === "load" || failure === "stale" || (policy && selection?.revision !== policy.revision)) {
    return <p role="alert" className="chatPolicyError">
      {t(failure === "load" ? "groupFeatures.loadFailed" : "chatPolicy.changed")}{" "}
      <button type="button" onClick={onReload}>{t("agentRunRow.reload")}</button>
    </p>;
  }
  if (!policy || !selection) return <p role="status">{t("agentChat.loading")}</p>;
  const items = selection.items ?? inherited ?? [];
  const dirty = (!custom && policy.revision === 0) || !sameSelection(selection.items, policy.items);

  function change(items: Selection) {
    if (!policy) return;
    onDraft({ items, revision: policy.revision });
    setFailure(undefined);
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!selection || !dirty || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setSaving(true);
    setFailure(undefined);
    try {
      const saved = readPolicy(await apiJson<Policy>(endpoint, {
        ...jsonOptions("PUT", selection), signal: controller.signal,
      }), custom);
      if (controller.signal.aborted) return;
      if (saved.revision <= selection.revision || !sameSelection(saved.items, selection.items)) {
        setFailure("stale");
        return;
      }
      setPolicy(saved);
      onDraft();
      onSaved();
      void revalidator.revalidate();
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && error.message === "workspace_not_found") onLostAccess();
      else setFailure(error instanceof ApiError && error.status === 409 ? "stale" : "save");
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setSaving(false);
    }
  }

  return <div className="groupChatPolicy">
    <form onSubmit={save} aria-busy={saving}>
      {custom && <label className="chatPolicySources groupFeatureInheritance">
        <input type="checkbox" checked={selection.items === null} disabled={saving}
          onChange={event => change(event.currentTarget.checked ? null : inherited)} />
        {t("groupFeatures.inherit")}
      </label>}
      <section className="settingsPanel settingsListPanel workspaceNavigationOptions" aria-label={t("shellSidebar.mainView")}>
        {PRIMARY_NAVIGATION_ITEMS.map(({ id, label: itemLabel }) => {
          const Icon = WORKSPACE_NAVIGATION_ICONS[id];
          return <label key={id} className="settingsEditRow">
            <span><Icon aria-hidden="true" />{t(itemLabel)}</span>
            <input type="checkbox" checked={items.includes(id)} disabled={saving || selection.items === null || id === "agent"}
              onChange={event => change(event.currentTarget.checked ? [...items, id] : items.filter(item => item !== id))} />
          </label>;
        })}
      </section>
      {failure === "save" && <p className="chatPolicyError" role="alert">{t("groupFeatures.saveFailed")}</p>}
      <footer>
        <button type="submit" className="shPrimaryButton" disabled={saving || !dirty}>
          {t(saving ? "workspaceProfile.saving" : "modelSettings.save")}
        </button>
      </footer>
    </form>
  </div>;
}
