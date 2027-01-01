import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { EditorState } from "@codemirror/state";
import { EditorView, keymap } from "@codemirror/view";
import { useEffectEvent, useLayoutEffect, useRef } from "react";
import { useTranslation } from "../i18n";

export default function IdentityGroupExpression({ value, attributes, readOnly, onChange }: {
  value: string; attributes: string[]; readOnly: boolean; onChange: (value: string) => void;
}) {
  const { t } = useTranslation();
  const container = useRef<HTMLDivElement>(null);
  const editor = useRef<EditorView | null>(null);
  const initial = useEffectEvent(() => value);
  const notify = useEffectEvent(onChange);
  useLayoutEffect(() => {
    const view = new EditorView({
      parent: container.current!, doc: initial(),
      extensions: [
        history(), keymap.of([...defaultKeymap, ...historyKeymap]), EditorView.lineWrapping,
        EditorView.contentAttributes.of({ "aria-label": "CEL", spellcheck: "false" }),
        EditorState.readOnly.of(readOnly), EditorView.editable.of(!readOnly),
        EditorView.updateListener.of(update => { if (update.docChanged) notify(update.state.doc.toString()); }),
      ],
    });
    editor.current = view;
    return () => { view.destroy(); editor.current = null; };
  }, [readOnly]);

  function insert(name: string) {
    const view = editor.current;
    if (!view) return;
    view.dispatch(view.state.replaceSelection(`attributes[${JSON.stringify(name)}]`));
    view.focus();
  }

  return <div className="identityExpression">
    <div ref={container} />
    {!readOnly && <div className="identityRuleTools">
      {attributes.map(a => <button key={a} type="button" onClick={() => insert(a)}>{a}</button>)}
    </div>}
    {Array.from(value).length > 2048 && <p role="alert">{t("identityGroups.expressionLong")}</p>}
  </div>;
}
