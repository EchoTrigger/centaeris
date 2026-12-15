// @vitest-environment jsdom
import { useRef, useState } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { LibraryHistoryButtons, LibraryTextEditor } from "../../src/library/LibraryTextEditor";

afterEach(cleanup);

function Document({ save, initial = "" }: { save: (value: string) => void, initial?: string }) {
  const editorRef = useRef(null);
  const [value, setValue] = useState(initial);
  const [history, setHistory] = useState({ canUndo: false, canRedo: false });
  return <>
    <LibraryHistoryButtons editorRef={editorRef} history={history} undoLabel="Undo" redoLabel="Redo" />
    <LibraryTextEditor value={value} onChange={setValue} onSave={() => save(value)} fileName="sample.txt"
      label="File" placeholder="" editorRef={editorRef} onHistoryChange={setHistory} />
  </>;
}

const field = () => screen.getByRole<HTMLTextAreaElement>("textbox", { name: "File" });
const button = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });

test("typing is grouped across renders, save retains history, and editing after undo discards redo", async () => {
  const user = userEvent.setup();
  const save = vi.fn();
  const view = render(<Document save={save} />);
  expect(button("Undo").disabled).toBe(true);
  expect(button("Redo").disabled).toBe(true);
  await user.type(field(), "ab");
  await user.keyboard("{Control>}s{/Control}");
  expect(save).toHaveBeenCalledWith("ab");
  view.rerender(<Document save={save} initial="ab" />);
  await user.click(button("Undo"));
  expect(field().value).toBe("");
  expect(document.activeElement).toBe(field());
  await user.keyboard("{Control>}y{/Control}");
  expect(field().value).toBe("ab");
  await user.keyboard("{Control>}z{/Control}");
  await user.click(button("Redo"));
  expect(field().value).toBe("ab");
  await user.keyboard("{Meta>}z{/Meta}");
  expect(field().value).toBe("");
  await user.keyboard("{Meta>}{Shift>}z{/Shift}{/Meta}");
  expect(field().value).toBe("ab");
  await user.keyboard("{Control>}z{/Control}x");
  expect(field().value).toBe("x");
  expect(button("Redo").disabled).toBe(true);
  view.rerender(<Document key="other" save={save} initial="other" />);
  expect(field().value).toBe("other");
  expect(button("Undo").disabled).toBe(true);
});

test("replacing a selection restores its original contents and range", async () => {
  const user = userEvent.setup();
  render(<Document save={vi.fn()} initial={"first line\nsecond line"} />);
  await user.click(field());
  field().setSelectionRange(6, 10);
  await user.paste("word");
  expect(field().value).toBe("first word\nsecond line");
  await user.keyboard("{Control>}z{/Control}");
  expect(field().value).toBe("first line\nsecond line");
  expect([field().selectionStart, field().selectionEnd]).toEqual([6, 10]);
  await user.keyboard("{Control>}{Shift>}z{/Shift}{/Control}");
  expect(field().value).toBe("first word\nsecond line");
});

test("IME candidates do not leak into the undo history or trigger shortcuts while composing", () => {
  const save = vi.fn();
  render(<Document save={save} />);
  const input = field();
  fireEvent.input(input, { target: { value: "A" }, inputType: "insertText" });
  fireEvent.compositionStart(input);
  for (const value of ["Ah", "Ahan", "A汉"]) {
    fireEvent.input(input, { target: { value }, inputType: "insertCompositionText", isComposing: true });
  }
  fireEvent.keyDown(input, { key: "s", ctrlKey: true, isComposing: true });
  expect(save).not.toHaveBeenCalled();
  fireEvent.compositionEnd(input);
  fireEvent.keyDown(input, { key: "z", ctrlKey: true });
  expect(input.value).toBe("A");
  fireEvent.keyDown(input, { key: "Z", ctrlKey: true, shiftKey: true });
  expect(input.value).toBe("A汉");
});

test("native history commands use the same history as the toolbar, even for imported CRLF notes", () => {
  render(<Document save={vi.fn()} initial={"line 1\r\nline 2"} />);
  const input = field();
  fireEvent.input(input, { target: { value: "line 1\nline 2!" }, inputType: "insertText" });
  const nativeUndo = new InputEvent("beforeinput", { inputType: "historyUndo", cancelable: true });
  fireEvent(input, nativeUndo);
  expect(nativeUndo.defaultPrevented).toBe(true);
  expect(input.value).toBe("line 1\nline 2");
  fireEvent.click(button("Redo"));
  expect(input.value).toBe("line 1\nline 2!");
});
