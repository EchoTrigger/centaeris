import { useState, type FormEvent } from "react";
import { useRevalidator } from "react-router";
import { apiJson, jsonOptions, requireWorkspaces, type WorkspaceSummary } from "../api";
import { useTranslation } from "../i18n";
import { WORKSPACE_NAVIGATION_ICONS } from "../shell/workspaceNavigationIcons";
import {
  DEFAULT_NAVIGATION_ITEMS, NAVIGATION_SETTINGS_GROUPS, type WorkspaceNavigationItemId,
} from "../shell/workspaceNavigationItems";

type NavigationSelection = WorkspaceSummary["navigationItems"];

function sameSelection(left: NavigationSelection, right: NavigationSelection): boolean {
  if (left === null || right === null) return left === right;
  return left.length === right.length && left.every((item) => right.includes(item));
}

export default function WorkspaceNavigationSettings({ workspace }: { workspace: WorkspaceSummary }) {
  const { t } = useTranslation();
  const revalidator = useRevalidator();
  const [draft, setDraft] = useState<NavigationSelection>();
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<"saved" | "failed">();
  const selection = draft === undefined ? workspace.navigationItems : draft;
  const items = selection ?? DEFAULT_NAVIGATION_ITEMS;
  const dirty = !sameSelection(selection, workspace.navigationItems);

  function changeSelection(next: NavigationSelection) {
    setDraft(next);
    setFeedback(undefined);
  }

  function toggleItem(item: WorkspaceNavigationItemId, checked: boolean) {
    changeSelection(checked ? [...items, item] : items.filter((id) => id !== item));
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!dirty || saving) return;
    setSaving(true);
    setFeedback(undefined);
    try {
      const path = `/api/workspaces/${encodeURIComponent(workspace.id)}/navigation`;
      const { workspace: result } = await apiJson<{ workspace: unknown }>(
        path, jsonOptions("PATCH", { navigationItems: selection }),
      );
      const [updated] = requireWorkspaces([result]);
      if (updated.id !== workspace.id) throw new Error("workspace_identity_invalid");
      await revalidator.revalidate();
      setDraft(undefined);
      setFeedback("saved");
    } catch {
      setFeedback("failed");
    } finally {
      setSaving(false);
    }
  }

  return <div className="preferenceSettings">
    <header className="settingsPageHeading">
      <h1>{t("workspaceNavigation.title")}</h1>
      <p className="workspaceNavigationDescription">{t("workspaceNavigation.description")}</p>
    </header>
    <form onSubmit={save} aria-busy={saving}>
      {NAVIGATION_SETTINGS_GROUPS.map(({ label, items: options }) => <section
        key={label} className="settingsPanel settingsListPanel workspaceNavigationOptions"
        aria-label={t(label)}
      >
        <h2>{t(label)}</h2>
        {options.map(({ id, label: itemLabel }) => {
          const Icon = WORKSPACE_NAVIGATION_ICONS[id];
          return <label key={id} className="settingsEditRow">
            <span><Icon aria-hidden="true" />{t(itemLabel)}</span>
            <input type="checkbox" checked={items.includes(id)} disabled={saving}
              onChange={(event) => toggleItem(id, event.currentTarget.checked)} />
          </label>;
        })}
      </section>)}
      <footer className="workspaceNavigationActions">
        <button className="secondary" type="button" disabled={saving || selection === null} onClick={() => changeSelection(null)}>
          {t("workspaceNavigation.restoreDefaults")}
        </button>
        <button className="primary" type="submit" disabled={saving || !dirty}>
          {t(saving ? "workspaceProfile.saving" : "workspaceNavigation.saveChanges")}
        </button>
      </footer>
      {feedback === "saved" ? <p className="workspaceNavigationFeedback" role="status">{t("workspaceNavigation.saved")}</p> : null}
      {feedback === "failed" ? <p className="workspaceNavigationFeedback" role="alert">{t("workspaceNavigation.saveFailed")}</p> : null}
    </form>
  </div>;
}
