import { history, isolateHistory, redo, redoDepth, undo, undoDepth } from "@codemirror/commands";
import { syntaxHighlighting } from "@codemirror/language";
import { EditorState, StateEffect } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { classHighlighter } from "@lezer/highlight";
import { Redo2, Undo2 } from "lucide-react";
import { useEffectEvent, useImperativeHandle, useLayoutEffect, useRef, useState } from "react";
import { loadCodePreviewLanguage } from "../chat/loadCodePreviewLanguage.mjs";
import { useTranslation } from "../i18n";
import "./LibraryTextEditor.css";

export function LibraryHistoryButtons({ editorRef, history: availability, undoLabel, redoLabel }) {
  return <>
    <button type="button" className="libraryHistoryButton" aria-label={undoLabel} title={undoLabel}
      disabled={!availability?.canUndo} onClick={() => editorRef.current?.undo()}><Undo2 aria-hidden="true" /></button>
    <button type="button" className="libraryHistoryButton" aria-label={redoLabel} title={redoLabel}
      disabled={!availability?.canRedo} onClick={() => editorRef.current?.redo()}><Redo2 aria-hidden="true" /></button>
  </>;
}

function availability(state) {
  return { canUndo: undoDepth(state) > 0, canRedo: redoDepth(state) > 0 };
}

function selection(input) {
  return { anchor: input.selectionStart, head: input.selectionEnd };
}

// Keep the native textarea for prose. Feed only the changed range into the
// same transaction history as the structured editor, including IME updates.
function changedRange(previous, next, caret) {
  let from = 0;
  let end = next.length;
  let to = previous.length;
  while (end > caret && to && previous[to - 1] === next[end - 1]) { end--; to--; }
  while (from < to && from < end && previous[from] === next[from]) from++;
  return { from, to, insert: next.slice(from, end) };
}

function ProseEditor({ value, onChange, label, placeholder, editorRef, onHistoryChange }) {
  const input = useRef(null);
  const state = useRef(null);
  const composition = useRef(null);
  const reset = useEffectEvent(() => {
    state.current = EditorState.create({ doc: value, extensions: history() });
    onHistoryChange(availability(state.current));
  });
  useLayoutEffect(() => { reset(); }, []);

  function apply(command) {
    command({
      state: state.current,
      dispatch(transaction) {
        state.current = transaction.state;
        const area = input.current;
        area.focus();
        area.value = state.current.doc.toString();
        const range = state.current.selection.main;
        area.setSelectionRange(range.from, range.to);
        onChange(area.value);
        onHistoryChange(availability(state.current));
      },
    });
  }
  useImperativeHandle(editorRef, () => ({ undo: () => apply(undo), redo: () => apply(redo) }));

  useLayoutEffect(() => {
    const area = input.current;
    function captureSelection(event) {
      if (event.inputType === "historyUndo" || event.inputType === "historyRedo") {
        event.preventDefault();
        if (event.inputType === "historyUndo") editorRef.current.undo();
        else editorRef.current.redo();
        return;
      }
      const { anchor, head } = selection(area);
      const current = state.current.selection.main;
      if (current.from !== anchor || current.to !== head) {
        state.current = state.current.update({ selection: { anchor, head } }).state;
      }
    }
    area.addEventListener("beforeinput", captureSelection);
    return () => area.removeEventListener("beforeinput", captureSelection);
  }, [editorRef]);

  function edit(event) {
    const area = event.target;
    const type = event.nativeEvent.inputType || "";
    let userEvent = type.startsWith("delete") ? "delete" : "input.type";
    const separate = composition.current === "start" || ["insertFromPaste", "insertFromDrop", "deleteByCut"].includes(type);
    if (composition.current) {
      userEvent = composition.current === "start" ? "input.type.compose.start" : "input.type.compose";
      composition.current = "active";
    }
    state.current = state.current.update({
      changes: changedRange(value.replace(/\r\n?/g, "\n"), area.value, area.selectionEnd),
      selection: selection(area),
      userEvent,
      annotations: separate ? isolateHistory.of("full") : undefined,
    }).state;
    onChange(area.value);
    onHistoryChange(availability(state.current));
  }

  return <textarea ref={input} value={value} placeholder={placeholder} aria-label={label} onChange={edit}
    onCompositionStart={() => { composition.current = "start"; }}
    onCompositionEnd={() => { composition.current = null; }} />;
}

function StructuredEditor({ value, label, language, onChange, onHistoryChange, editorRef }) {
  const { t } = useTranslation();
  const mount = useRef(null);
  const editor = useRef(null);
  const [languageError, setLanguageError] = useState(false);
  const initialText = useEffectEvent(() => value);
  const notify = useEffectEvent(state => {
    onHistoryChange(availability(state));
    onChange(state.doc.toString());
  });
  const ready = useEffectEvent(state => onHistoryChange(availability(state)));

  useLayoutEffect(() => {
    const view = new EditorView({
      parent: mount.current, doc: initialText(),
      extensions: [
        history(), EditorView.lineWrapping, syntaxHighlighting(classHighlighter),
        EditorView.updateListener.of(update => { if (update.docChanged) notify(update.state); }),
      ],
    });
    editor.current = view;
    ready(view.state);
    loadCodePreviewLanguage(language).then(extension => {
      if (editor.current === view) view.dispatch({ effects: StateEffect.appendConfig.of(extension) });
    }).catch(() => {
      if (editor.current === view) setLanguageError(true);
    });
    return () => { view.destroy(); editor.current = null; };
  }, [language]);

  useLayoutEffect(() => { editor.current.contentDOM.setAttribute("aria-label", label); }, [label]);
  useImperativeHandle(editorRef, () => ({
    undo() { editor.current.focus(); undo(editor.current); },
    redo() { editor.current.focus(); redo(editor.current); },
  }));

  return <div className="codePreview libraryStructuredEditor">
    <div ref={mount} />
    {languageError && <div role="alert" className="codePreviewLanguageError">{t("codePreview.syntaxHighlightingUnavailable")}</div>}
  </div>;
}

export function LibraryTextEditor({ fileName, onSave, ...props }) {
  const extension = fileName?.match(/\.(jsonl?|ya?ml|toml|ini)$/i)?.[1].toLowerCase();
  function shortcut(event) {
    if (!(event.ctrlKey || event.metaKey) || event.altKey || event.nativeEvent.isComposing) return;
    const key = event.key.toLowerCase();
    if (key === "z") {
      event.preventDefault();
      if (event.shiftKey) props.editorRef.current.redo();
      else props.editorRef.current.undo();
    } else if (key === "y" && !event.shiftKey) {
      event.preventDefault();
      props.editorRef.current.redo();
    } else if (key === "s" && !event.shiftKey) {
      event.preventDefault();
      onSave();
    }
  }
  return <div onKeyDownCapture={shortcut}>
    {extension ? <StructuredEditor {...props} language={extension === "jsonl" ? "json" : extension} /> : <ProseEditor {...props} />}
  </div>;
}
