import assert from "node:assert/strict";
import test from "node:test";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { basename, dirname, join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { runBrowser, waitFor } from "./browserHarness.mjs";

test("shared controls retain Web composer proportions, floating menus, draft and confirmation", async () => {
  const server = await createServer({ root: fileURLToPath(new URL("../..", import.meta.url)), server: { host: "127.0.0.1", port: 0, strictPort: false } });
  const profiles = [];
  try {
    await server.listen();
    for (const scenario of [
      { width: 1280, theme: "light" }, { width: 1280, theme: "dark", language: "zh-CN" },
      { width: 1920, theme: "dark" }, { width: 390, theme: "dark", reduced: true },
      { width: 1280, theme: "light", floating: true }, { width: 390, theme: "dark", floating: true },
    ]) {
      const profile = await mkdtemp(join(tmpdir(), "centaeris-frontend-controls-"));
      profiles.push(profile);
      await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/frontend-controls.html?language=${scenario.language ?? "en"}&theme=${scenario.theme}${scenario.floating ? "&floating=1" : ""}`, scenario, profile, async ({ evaluate, frame, press, send }) => {
        const click = async selector => {
          const point = await evaluate(`(() => { const bounds=document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect(); return {x:bounds.left+bounds.width/2,y:bounds.top+bounds.height/2}; })()`);
          await send("Input.dispatchMouseEvent", { type: "mousePressed", button: "left", clickCount: 1, ...point });
          await send("Input.dispatchMouseEvent", { type: "mouseReleased", button: "left", clickCount: 1, ...point });
          await frame();
        };
        await waitFor(() => evaluate("Boolean(document.querySelector('.workspaceComposerModel button'))"), "composer controls");
        assert.deepEqual(await evaluate(() => {
          const selectionStyle = selector => getComputedStyle(document.querySelector(selector)).userSelect;
          return {
            topbar: selectionStyle(".workspaceTopbar"),
            toolbar: selectionStyle(".workspaceComposerFooter"),
            model: selectionStyle(".workspaceComposerModel button"),
            sharedButton: selectionStyle('[data-action="confirm"]'),
            draft: selectionStyle(".workspaceComposer textarea"),
          };
        }), { topbar: "none", toolbar: "none", model: "none", sharedButton: "none", draft: "text" });
        await evaluate(() => document.querySelector(".workspaceComposer textarea").focus());
        await press("Home");
        await press("End", "End", 8);
        assert.equal(await evaluate(() => {
          const draft = document.activeElement;
          return draft.value.slice(draft.selectionStart, draft.selectionEnd);
        }), "Retained Web draft", "the draft remains selectable with the keyboard");
        if (!scenario.floating) {
          await click('[data-action="toggle-empty"]');
          const welcome = await evaluate(() => {
            const bounds = selector => document.querySelector(selector).getBoundingClientRect();
            const draft = document.querySelector("textarea");
            const surface = bounds(".workspaceComposerSurface");
            const add = bounds('[name="composerAdd"]');
            const icon = bounds('[name="composerAdd"] svg');
            const send = bounds('.workspaceComposer button[type="submit"]');
            const text = draft.getBoundingClientRect();
            const style = getComputedStyle(draft);
            return {
              hint: draft.placeholder, height: surface.height, width: surface.width,
              inset: text.left - surface.left + parseFloat(style.paddingLeft),
              top: text.top - surface.top + parseFloat(style.paddingTop),
              separate: text.bottom <= Math.min(add.top, send.top) && text.right > send.left,
              centered: Math.abs(icon.left + icon.width / 2 - add.left - add.width / 2) < 0.5
                && Math.abs(icon.top + icon.height / 2 - add.top - add.height / 2) < 0.5,
              aligned: add.top === send.top && add.bottom === send.bottom
                && Math.abs(add.left - surface.left - (surface.right - send.right)) < 1,
            };
          });
          assert.equal(welcome.hint, "Type / for skills");
          assert(welcome.height >= 102 && welcome.height <= 105);
          assert(welcome.width <= Math.min(656, scenario.width));
          assert(welcome.inset === 15 && welcome.top <= 11);
          assert(welcome.separate && welcome.centered && welcome.aligned, JSON.stringify(welcome));
          await evaluate(() => {
            const files = new DataTransfer();
            files.items.add(new File(["hello"], "sample.txt", { type: "text/plain" }));
            const input = document.querySelector('input[type="file"]');
            input.files = files.files;
            input.dispatchEvent(new Event("change", { bubbles: true }));
          });
          await frame();
          assert(await evaluate(() => {
            const attachments = document.querySelector(".workspaceComposerAttachments").getBoundingClientRect();
            const text = document.querySelector("textarea").getBoundingClientRect();
            return attachments.bottom <= text.top && attachments.left === text.left;
          }), "welcome attachments sit above the full-width text area");
          await click('[name="composerAdd"]');
          await click('.workspaceComposerAddPanel button:last-child');
          await click('.workspaceComposerSourceOptions button');
          await press("Escape");
          const libraryBeforeFile = () => evaluate(() => {
            const library = document.querySelector('[title="规章制度"]').closest("li").getBoundingClientRect();
            const file = document.querySelector(".workspaceComposerAttachment").getBoundingClientRect();
            return library.right < file.left && library.top === file.top && library.height < file.height
              && file.right <= document.querySelector("form").getBoundingClientRect().right;
          });
          assert(await libraryBeforeFile(), "a selected library precedes the welcome attachment and stays compact");
          await click('[data-action="toggle-empty"]');
          assert(await libraryBeforeFile(), "the conversation also keeps the library and file on one row");
          await click('[data-action="toggle-empty"]');
          await click('.workspaceComposerSourceChip button');
          await waitFor(() => evaluate(() => !document.querySelector('[title="规章制度"]')), "library removed");
          const card = await evaluate(() => {
            const rect = document.querySelector(".workspaceComposerAttachment").getBoundingClientRect();
            return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
          });
          await send("Input.dispatchMouseEvent", { type: "mouseMoved", ...card });
          await frame();
          await click(".attachmentCardRemove");
          await waitFor(() => evaluate("!document.querySelector('.workspaceComposerAttachments')"), "file removed");
          await click('[name="composerAdd"]');
          await waitFor(() => evaluate("Boolean(document.querySelector('.workspaceComposerAddPanel'))"), "welcome add menu");
          await press("Escape");
          await click('[data-action="toggle-empty"]');
        }
        if (scenario.floating) {
          const originalHeight = await evaluate("document.querySelector('.workspaceChatColumn').getBoundingClientRect().height");
          await click('[data-action="toggle-empty"]');
          assert(await evaluate(`(() => {
            const header = document.querySelector('.workspaceTopbar').getBoundingClientRect();
            const panel = document.querySelector('.workspaceChatColumn').getBoundingClientRect();
            return Math.abs(panel.height - ${originalHeight}) < 1 && header.top >= 0 && panel.bottom <= innerHeight;
          })()`), "empty floating conversations retain their content height within the viewport");
          await click('[data-action="toggle-empty"]');
        }
        {
          const titleLayout = await evaluate(`(() => {
            const title = document.querySelector('.conversationSwitcher > span');
            const favorite = document.querySelector('.chatFavorite').getBoundingClientRect();
            const titleControl = document.querySelector('.conversationSwitcher').getBoundingClientRect();
            const heading = document.querySelector('.workspaceConversationHeading');
            const gap = parseFloat(getComputedStyle(heading).columnGap);
            const actions = document.querySelector('.conversationWindowActions').getBoundingClientRect();
            return { valid: title.scrollWidth > title.clientWidth && Math.abs(favorite.left - titleControl.right - gap) < 1 && favorite.right <= actions.left && actions.right <= innerWidth,
              titleWidth: title.clientWidth, titleScrollWidth: title.scrollWidth, favorite: favorite.toJSON(), titleControl: titleControl.toJSON(), actions: actions.toJSON(), gap,
              fontStatus: document.fonts.status, font: getComputedStyle(title).font, children: [...heading.children].map(child => ({ text: child.textContent, bounds: child.getBoundingClientRect().toJSON() })) };
          })()`);
          assert(titleLayout.valid, `chat actions stay beside truncated titles in full and floating layouts: ${JSON.stringify({ scenario, ...titleLayout })}`);
        }
        const proportions = await evaluate(() => {
          const box = selector => document.querySelector(selector).getBoundingClientRect();
          const surface = box(".workspaceComposerSurface");
          const add = box(".workspaceComposerIconButton");
          const send = box('.workspaceComposer button[type="submit"]');
          const draft = box(".workspaceComposer textarea");
          const model = box(".workspaceComposerModel button");
          return { width: surface.width, height: surface.height, leftInset: draft.left - surface.left,
            aligned: Math.abs(add.bottom - send.bottom) <= 1 && draft.bottom === send.bottom,
            footer: model.top >= surface.bottom && model.right <= surface.right };
        });
        assert.equal(proportions.height, 44, "a single line stays compact");
        assert.equal(proportions.leftInset, 44, "draft text clears the add control");
        assert(proportions.aligned && proportions.footer, "controls align on the last line, model and effort stay below it");
        assert(proportions.width <= Math.min(768, scenario.width));
        if (!scenario.floating && scenario.width === 1280) assert.equal(proportions.width, 768);
        if (scenario.theme === "dark") {
          const checkShadow = async selector => {
            const shadow = await evaluate(`getComputedStyle(document.querySelector(${JSON.stringify(selector)})).boxShadow`);
            assert(shadow === "none" || shadow.startsWith("rgba(0, 0, 0,"), `${selector} casts no light halo`);
          };
          if (scenario.floating) await checkShadow(".workspaceChatColumn");
          assert.equal(await evaluate(() => getComputedStyle(document.querySelector(".workspaceComposerSurface")).borderTopColor),
            "rgba(0, 0, 0, 0)", "the dark draft surface has no highlighted edge");
          for (const [trigger, popup] of [
            [".conversationSwitcher", ".conversationHistory"],
            ['.workspaceConversationHeading [aria-haspopup="menu"]', ".chatActionsMenu"],
          ]) {
            await click(trigger);
            const visible = `Boolean(document.querySelector(${JSON.stringify(popup)}))`;
            await waitFor(() => evaluate(visible), popup);
            await checkShadow(popup);
            if (popup === ".conversationHistory") {
              assert(await evaluate(() => {
                const menu = document.querySelector(".conversationHistory").getBoundingClientRect();
                const item = document.querySelector(".conversationHistoryNew").getBoundingClientRect();
                return Math.abs(item.top - menu.top - (menu.bottom - item.bottom)) < 1;
              }), "an empty history has equal padding above and below New chat");
            }
            await press("Escape");
            await waitFor(() => evaluate("!" + visible), `${popup} dismissal`);
          }
        }
        await click(".workspaceComposerModel button");
        await waitFor(() => evaluate("Boolean(document.querySelector('[role=menu]'))"), "model menu");
        const floating = await evaluate(`(() => {
          const trigger = document.querySelector('.workspaceComposerModel button').getBoundingClientRect();
          const menu = document.querySelector('[role=menu]').getBoundingClientRect();
          const option = document.querySelector('[role=menuitemradio]:last-child');
          const detail = document.getElementById(option.getAttribute('aria-describedby'));
          return { visible: menu.width === 240 && menu.height > 0, above: menu.bottom <= trigger.top,
            ellipsis: detail.scrollWidth > detail.clientWidth && getComputedStyle(detail).textOverflow === 'ellipsis',
            contained: menu.left >= 0 && menu.right <= innerWidth && menu.top >= 0 };
        })()`);
        assert.deepEqual(floating, { visible: true, above: true, ellipsis: true, contained: true });
        assert(await evaluate(`(() => {
          const choice = document.querySelector('[role=menuitemradio]:last-child');
          const rect = choice.getBoundingClientRect();
          return choice.contains(document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2));
        })()`), "model choice is visible and receives pointer input above the chat window");
        await click("[role=menuitemradio]:last-child");
        await waitFor(() => evaluate("!document.querySelector('[role=menu]')"), "choice closes only the model menu");
        await click(".workspaceComposerModel button");
        const effortTrigger = '[role=menuitem][aria-haspopup="menu"]';
        await waitFor(() => evaluate(`Boolean(document.querySelector(${JSON.stringify(effortTrigger)}))`), "effort submenu trigger");
        const submenuPoint = await evaluate(() => {
          const r = document.querySelector('[role=menuitem][aria-haspopup="menu"]').getBoundingClientRect();
          return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        });
        await send("Input.dispatchMouseEvent", { type: "mouseMoved", ...submenuPoint });
        const effortOption = '[role=menu][aria-label="Effort"] [role=menuitemradio][aria-checked="true"]';
        await waitFor(() => evaluate(`Boolean(document.querySelector(${JSON.stringify(effortOption)}))`), "selected effort in submenu");
        assert.deepEqual(await evaluate(() => Array.from(document.querySelectorAll('[role=menu][aria-label="Effort"] [role=menuitemradio]'), item => item.getAttribute("aria-label"))),
          ["Off", "Low", "Medium", "High", "Extra", "Max"]);
        const placement = await evaluate(() => {
          const panel = document.querySelector('[role=menu][aria-label="Effort"]');
          const menu = document.querySelector('[role=menu]').getBoundingClientRect();
          const bounds = panel.getBoundingClientRect();
          return { left: bounds.left, right: bounds.right, width: bounds.width, top: bounds.top, bottom: bounds.bottom,
            height: innerHeight, menuLeft: menu.left, menuRight: menu.right,
            firstOptionInset: panel.querySelector('[role="menuitemradio"]').getBoundingClientRect().top - bounds.top,
            clipsContent: panel.scrollWidth > panel.clientWidth,
            background: getComputedStyle(panel).backgroundColor };
        });
        assert(placement.left >= 0 && placement.right <= scenario.width && placement.top >= 0 && placement.bottom <= placement.height, JSON.stringify(placement));
        assert.equal(placement.width, placement.menuRight - placement.menuLeft);
        assert(placement.firstOptionInset < 10 && !placement.clipsContent, JSON.stringify(placement));
        if (scenario.width === 1920) assert(placement.left >= placement.menuRight);
        if (scenario.width === 1280) assert(placement.right <= placement.menuLeft);
        if (scenario.theme === "dark") assert.equal(placement.background, "rgb(48, 48, 48)");
        assert.equal(await evaluate(() => document.querySelector(".workspaceComposerEffort").textContent), "High");
        const effortFill = await evaluate(`getComputedStyle(document.querySelector(${JSON.stringify(effortOption)})).backgroundColor`);
        const effortPoint = await evaluate(`(() => {
          const r = document.querySelector(${JSON.stringify(effortOption)}).getBoundingClientRect();
          return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        })()`);
        await send("Input.dispatchMouseEvent", { type: "mouseMoved", ...effortPoint });
        await waitFor(() => evaluate(`getComputedStyle(document.querySelector(${JSON.stringify(effortOption)})).backgroundColor !== ${JSON.stringify(effortFill)}`), "hover fills the selected effort option");
        assert.equal(await evaluate(`getComputedStyle(document.querySelector(${JSON.stringify(effortOption)})).outlineStyle`), "none");
        if (scenario.theme === "dark") assert.equal(await evaluate(`getComputedStyle(document.querySelector(${JSON.stringify(effortOption)})).backgroundColor`), "rgb(69, 69, 69)");
        await press("Escape");
        await waitFor(() => evaluate(`document.activeElement === document.querySelector(${JSON.stringify(effortTrigger)})`), "focus returns to effort trigger");
        await press("Escape");
        await waitFor(() => evaluate("document.activeElement === document.querySelector('.workspaceComposerModel button')"), "focus returns to the composer");
        assert.deepEqual(await evaluate("frontendControlsFixture.choices"), ["b"]);
        assert.equal(await evaluate("document.querySelector('.workspaceComposer textarea').value"), "Retained Web draft");
        await click('[data-action="confirm"]');
        await waitFor(() => evaluate("Boolean(document.querySelector('[role=dialog]'))"), "confirmation");
        await frame();
        const dialog = await evaluate(`(() => {
          const panel = document.querySelector('[role=dialog]');
          const bounds = panel.getBoundingClientRect();
          return { visible: bounds.width > 0 && bounds.height > 0,
            centered: Math.abs(bounds.left + bounds.width / 2 - innerWidth / 2) <= 1,
            contained: bounds.left >= 0 && bounds.right <= innerWidth && panel.scrollWidth <= panel.clientWidth,
            named: panel.querySelector("h2").textContent.includes("a".repeat(64) + "@example.test") };
        })()`);
        assert.deepEqual(dialog, { visible: true, centered: true, contained: true, named: true });
        await press("Escape");
        await waitFor(() => evaluate("!document.querySelector('[role=dialog]')"), "confirmation dismissal");
        if (!scenario.floating) {
          const action = ".workspaceComposerSendActions button";
          const actions = () => evaluate(`Array.from(document.querySelectorAll("${action}"), button => button.type)`);
          const width = () => evaluate("document.querySelector('textarea').getBoundingClientRect().width");
          let conversationIcon;
          for (const page of ["conversation", "welcome"]) {
            if (page === "welcome") {
              await click('[data-action="toggle-empty"]');
              assert.deepEqual(await actions(), []);
              await click("textarea");
              await send("Input.insertText", { text: "Start" });
              await frame();
            }
            const before = await width();
            assert.deepEqual(await actions(), ["submit"]);
            const icon = await evaluate(() => {
              const button = document.querySelector(".workspaceComposerSendActions button");
              const svg = Array.from(button.querySelectorAll("svg")).find(node => getComputedStyle(node).opacity === "1");
              return { background: getComputedStyle(button).backgroundColor, color: getComputedStyle(svg).color,
                width: svg.getBoundingClientRect().width, height: svg.getBoundingClientRect().height };
            });
            assert.equal(icon.background, "rgba(0, 0, 0, 0)");
            if (page === "conversation") conversationIcon = icon;
            else assert.deepEqual(icon, conversationIcon);
            await click(action);
            assert.deepEqual(await actions(), ["button"]);
            await click("textarea");
            await evaluate(() => {
              window.fadingIcons = new Set();
              document.querySelector(".workspaceComposerSendActions button").addEventListener("transitionrun", event => {
                if (event.propertyName === "opacity") window.fadingIcons.add(event.target);
              });
            });
            await send("Input.insertText", { text: "Queue" });
            await frame();
            assert.deepEqual(await actions(), ["submit"]);
            if (!scenario.reduced) {
              await waitFor(() => evaluate("window.fadingIcons.size === 2"), "stop and queue crossfade");
            }
            assert.equal(await width(), before);
            await click(action);
            assert.deepEqual(await actions(), ["button"]);
            await click(action);
            assert.deepEqual(await actions(), []);
            assert.equal(await width(), before);
          }
        }
        assert.deepEqual(await evaluate("frontendControlsFixture.failures"), []);
      });
    }
  } finally {
    await server.close();
    for (const profile of profiles) {
      const resolved = await realpath(profile);
      assert.equal(dirname(resolved).toLowerCase(), (await realpath(tmpdir())).toLowerCase());
      assert.ok(basename(resolved).startsWith("centaeris-frontend-controls-"));
      await rm(resolved, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
    }
  }
});
