import { autocompletion, completeFromList, completionKeymap } from "@codemirror/autocomplete";
import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { EditorView, keymap } from "@codemirror/view";
import { useEffect, useEffectEvent, useId, useRef } from "react";
import { useTranslation } from "../i18n";

const functions = ["size", "startsWith", "endsWith", "contains", "matches"];
const access = (field: string) => "attributes[" + JSON.stringify(field) + "]";

export default function Expression({ expression, attributes, update, error }: {
  expression: string; attributes: string[]; error?: string; update: (expression: string) => void;
}) {
  const { t } = useTranslation();
  const label = t("identityGroups.expression");
  const errorId = useId();
  const message = error ?? ([...expression].length > 2048 ? t("identityGroups.invalidExpression") : "");
  const host = useRef<HTMLDivElement>(null);
  const view = useRef<EditorView>(null);
  const current = useEffectEvent(() => expression);
  const changed = useEffectEvent(update);
  useEffect(() => {
    if (!host.current) return;
    const editor = new EditorView({
      parent: host.current,
      doc: current(),
      extensions: [
        EditorView.lineWrapping, history(), EditorView.contentAttributes.of({ "aria-label": label, "aria-errormessage": errorId }),
        autocompletion({ override: [completeFromList([
          ...attributes.map(field => ({ label: access(field), type: "property" })),
          ...functions.map(name => ({ label: name, type: "function" })),
        ])] }),
        keymap.of([...completionKeymap, ...defaultKeymap, ...historyKeymap]),
        EditorView.updateListener.of(event => { if (event.docChanged) changed(event.state.doc.toString()); }),
      ],
    });
    view.current = editor;
    return () => { editor.destroy(); view.current = null; };
  }, [attributes, label, errorId]);

  function insert(field: string) {
    const editor = view.current;
    if (!editor) return;
    editor.dispatch(editor.state.replaceSelection(access(field)));
    editor.focus();
  }

  return <div className="igStack" data-path="rule.condition.expression">
    <div className="igInline">
      <span>{t("identityGroups.insert")}</span>
      {attributes.map(field => <button key={field} type="button" onClick={() => insert(field)}>{field}</button>)}
    </div>
    <div ref={host} className="igExpression" />
    {message && <span id={errorId} className="igError" role="alert">{message}</span>}
    <small>{t("identityGroups.functions")} · {functions.join(", ")}</small>
  </div>;
}
