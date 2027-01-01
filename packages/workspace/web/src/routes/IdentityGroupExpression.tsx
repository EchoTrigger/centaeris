import { autocompletion, completeFromList, completionKeymap } from "@codemirror/autocomplete";
import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { bracketMatching, syntaxHighlighting } from "@codemirror/language";
import { StateEffect } from "@codemirror/state";
import { EditorView, keymap } from "@codemirror/view";
import { classHighlighter } from "@lezer/highlight";
import { useEffect, useEffectEvent, useId, useRef, useState } from "react";
import { loadCodePreviewLanguage } from "../chat/loadCodePreviewLanguage.mjs";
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
  const [unavailable, setUnavailable] = useState(false);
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
        EditorView.lineWrapping, history(), bracketMatching(), syntaxHighlighting(classHighlighter),
        EditorView.contentAttributes.of({ "aria-label": label, "aria-errormessage": errorId }),
        autocompletion({ override: [completeFromList([
          ...attributes.map(field => ({ label: access(field), type: "property" })),
          ...functions.map(name => ({ label: name, type: "function" })),
        ])] }),
        keymap.of([...completionKeymap, ...defaultKeymap, ...historyKeymap]),
        EditorView.updateListener.of(event => { if (event.docChanged) changed(event.state.doc.toString()); }),
      ],
    });
    view.current = editor;
    // Only color the common expression tokens. Completions use the provider's
    // allowlist and the server is the only authority on CEL syntax.
    loadCodePreviewLanguage("javascript").then(({ language }) => {
      if (view.current !== editor) return;
      editor.dispatch({ effects: StateEffect.appendConfig.of(language) });
      setUnavailable(false);
    }).catch(() => {
      if (view.current === editor) setUnavailable(true);
    });
    return () => { editor.destroy(); view.current = null; };
  }, [attributes, label, errorId]);

  useEffect(() => {
    view.current?.contentDOM.setAttribute("aria-invalid", String(Boolean(message)));
  }, [message]);

  function insert(field: string) {
    const editor = view.current;
    if (!editor) return;
    editor.dispatch(editor.state.replaceSelection(access(field)));
    editor.focus();
  }

  return <div className="igStack" data-path="rule.condition.expression">
    <div className="igInline igInsert">
      <span>{t("identityGroups.insert")}</span>
      {attributes.map(field => <button key={field} type="button" onClick={() => insert(field)}>{field}</button>)}
    </div>
    <div ref={host} className="igExpression" />
    {message && <span id={errorId} className="igError" role="alert">{message}</span>}
    {unavailable && <small role="status">{t("codePreview.syntaxHighlightingUnavailable")}</small>}
  </div>;
}
