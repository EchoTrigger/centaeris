import { useRef, useState } from "react";
import { Ellipsis, Pencil, Trash2 } from "lucide-react";
import { Menu } from "@centaeris/ui/primitives/menu";
import { apiJson, jsonOptions } from "../api";
import { ConfirmDialog } from "../components/ConfirmDialog";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { useTranslation } from "../i18n";
import { useSourceMutation } from "./spaceSourceRequests";

export function SpaceSourceManagement({ source, endpoint, onRenamed, onDeleted }) {
  const { t } = useTranslation();
  const trigger = useRef(null);
  const [action, setAction] = useState(null);
  const [name, setName] = useState("");
  const { pending, error, mutate, clearError } = useSourceMutation();
  const title = t("space.sourceRename");
  const canRename = name.trim() && name.trim() !== source.name;

  function open(next) {
    clearError();
    setName(source.name);
    setAction(next);
  }

  function close() {
    setAction(null);
    requestAnimationFrame(() => trigger.current?.focus({ preventScroll: true }));
  }

  async function rename(event) {
    event.preventDefault();
    if (!canRename) return;
    const receipt = await mutate(async signal => {
      const result = await apiJson(endpoint, { ...jsonOptions("PATCH", { name: name.trim() }), signal });
      if (result?.source?.id !== source.id || typeof result.source.name !== "string") throw new Error("source_rename_receipt_invalid");
      return result;
    });
    if (!receipt) return;
    onRenamed(receipt.source);
    close();
  }

  async function remove() {
    const receipt = await mutate(async signal => {
      const result = await apiJson(endpoint, { method: "DELETE", signal });
      if (result?.ok !== true) throw new Error("source_delete_receipt_invalid");
      return result;
    });
    if (receipt) onDeleted(source.name);
  }

  return <>
    <Menu.Root>
      <Menu.Trigger ref={trigger} className="workspacePageSecondaryButton spaceSourceMore" aria-label={t("space.sourceActions")}><Ellipsis aria-hidden="true" /></Menu.Trigger>
      <Menu.Portal><Menu.Positioner className="workMenuPositioner" side="bottom" align="end" sideOffset={6}>
        <Menu.Popup className="workMenu libraryCreateMenu">
          <Menu.Item className="workMenuItem" onClick={() => open("rename")}><Pencil aria-hidden="true" />{title}</Menu.Item>
          <Menu.Item className="workMenuItem" onClick={() => open("delete")}><Trash2 aria-hidden="true" />{t("space.sourceMoveToTrash")}</Menu.Item>
        </Menu.Popup>
      </Menu.Positioner></Menu.Portal>
    </Menu.Root>
    {action === "rename" && <WorkspaceDialog title={title} busy={pending} onClose={close}
      error={error ? t("space.sourceRenameFailed") : ""}>
      <form onSubmit={rename}>
        <label><span>{t("space.sourceName")}</span><input autoFocus required maxLength={255} value={name} disabled={pending}
          onChange={event => { setName(event.target.value); clearError(); }} /></label>
        <footer>
          <button type="button" disabled={pending} onClick={close}>{t("agentRunRow.cancel")}</button>
          <button className="isPrimary" type="submit" disabled={pending || !canRename}>{t("space.saveChanges")}</button>
        </footer>
      </form>
    </WorkspaceDialog>}
    <ConfirmDialog open={action === "delete"} title={t("space.sourceDeleteTitle", { name: source.name })}
      message={t("space.sourceDeleteMessage")} confirmLabel={t("space.sourceMoveToTrash")}
      error={error ? t("space.sourceDeleteFailed") : ""} busy={pending}
      onCancel={close} onConfirm={() => void remove()} />
  </>;
}
