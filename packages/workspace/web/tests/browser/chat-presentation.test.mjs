import test from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, dirname, basename } from "node:path";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { runBrowser, waitFor } from "./browserHarness.mjs";

for (const scenario of [{ width: 1280, theme: "dark" }, { width: 390, reduced: true, theme: "light" }]) {
  test(`active task plan stays above activity and closes after completion at ${scenario.width}px`, async () => {
    const profile = await mkdtemp(join(tmpdir(), "centaeris-plan-"));
    const server = await createServer({ root: fileURLToPath(new URL("../..", import.meta.url)), server: { port: 0, host: "127.0.0.1", strictPort: false } });
    try {
      await server.listen();
      const url = `${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html?chat=1&plan=1&theme=${scenario.theme}`;
      await runBrowser(url, scenario, profile, async ({ evaluate, frame, press }) => {
        await waitFor(() => evaluate(() => document.querySelector('section[aria-label="Task plan"] li[aria-current="step"]') !== null), "active plan");
        await frame();
        const layout = await evaluate(() => {
          const card = document.querySelector('section[aria-label="Task plan"]');
          const bounds = card.getBoundingClientRect();
          const timer = document.querySelector('[role="status"][aria-label="Thinking"]');
          const active = card.querySelector('[aria-current="step"]');
          return {
            count: card.querySelectorAll('li').length,
            width: bounds.width, fits: bounds.left >= 0 && bounds.right <= innerWidth && card.scrollWidth <= card.clientWidth,
            title: active.innerText.trim(), motion: active.querySelector('svg').getAnimations().length,
            beforeTimer: Boolean(timer && timer.getBoundingClientRect().top >= bounds.bottom),
            readOnly: !card.querySelector('a,button,input,[tabindex]'),
            noise: document.body.innerText.includes("update_plan"),
          };
        });
        assert.equal(layout.count, 3);
        assert.ok(layout.width >= Math.min(320, scenario.width) && layout.fits && layout.beforeTimer, JSON.stringify(layout));
        assert.match(layout.title, /Compare the supporting details/);
        assert.equal(layout.motion, scenario.reduced ? 0 : 1);
        assert.ok(layout.readOnly && !layout.noise);
        await evaluate(() => document.querySelector('textarea').focus());
        await press("Tab");
        assert.equal(await evaluate(() => Boolean(document.activeElement?.closest('section[aria-label="Task plan"]'))), false);
        await evaluate(() => sessionNavigationFixture.chatStep("answering"));
        await waitFor(() => evaluate(() => document.body.innerText.includes("The decision is recorded.")), "streaming answer");
        const writing = await evaluate(() => {
          const card = document.querySelector('section[aria-label="Task plan"]');
          const answer = Array.from(document.querySelectorAll("p")).find(p => p.textContent === "The decision is recorded.");
          const timers = document.querySelectorAll('[role="status"][aria-label="Working"]');
          return { count: timers.length, writingAbovePlan: answer?.getBoundingClientRect().bottom <= card?.getBoundingClientRect().top,
            planAboveTimer: card?.getBoundingClientRect().bottom <= timers[0]?.getBoundingClientRect().top,
            complete: Boolean(card && !card.querySelector('[aria-current="step"]')) };
        });
        assert.deepEqual(writing, { count: 1, writingAbovePlan: true, planAboveTimer: true, complete: true });
        await evaluate(() => sessionNavigationFixture.chatStep("done"));
        await waitFor(() => evaluate(() => document.body.innerText.includes("The original notes are unchanged.")), "final answer");
        await waitFor(() => evaluate(() => !document.querySelector('section[aria-label="Task plan"]')), "completed plan exits");
        assert.deepEqual(await evaluate(() => sessionNavigationFixture.failures), []);
      });
    } finally {
      await server.close();
      const actual = await realpath(profile);
      assert.equal(dirname(actual), await realpath(tmpdir()));
      assert.ok(basename(actual).startsWith("centaeris-plan-"));
      await rm(actual, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
    }
  });
}

for (const { width, locale } of [{ width: 1280, locale: "en-US" }, { width: 390, locale: "zh-CN" }]) for (const reduced of [false, true]) test(`chat presentation (${width}px, ${locale}, reduced motion: ${reduced})`, async () => {
  assert.ok(process.env.CHROME_BIN, "Set CHROME_BIN to a Chromium executable");
  const profile = await mkdtemp(join(tmpdir(), "centaeris-chat-ui-"));
  const server = await createServer({ root: fileURLToPath(new URL("../..", import.meta.url)), server: { port: 0, host: "127.0.0.1", strictPort: false } });
  try {
    await server.listen();
    const url = `${server.resolvedUrls.local[0]}tests/browser/chat-presentation.html?${new URLSearchParams({ locale })}`;
    await runBrowser(url, { width, reduced }, profile, async ({ evaluate }) => {
      const payload = await waitFor(() => evaluate('document.getElementById("results")?.textContent'), "chat presentation assertions");
      const results = JSON.parse(payload);
      assert.ok(results.length >= 95);
      assert.ok(results.some(result => result.name === "all chat presentation checks completed"));
      const failures = results.filter(result => JSON.stringify(result.actual) !== JSON.stringify(result.expected));
      assert.deepEqual(failures, []);
    });
  } finally {
    await server.close();
    const resolvedProfile = await realpath(profile);
    assert.equal(dirname(resolvedProfile).toLowerCase(), (await realpath(tmpdir())).toLowerCase());
    assert.ok(basename(resolvedProfile).startsWith("centaeris-chat-ui-"));
    await rm(resolvedProfile, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});

for (const { width, locale } of [{ width: 1280, locale: "en-US" }, { width: 390, locale: "zh-CN" }]) for (const theme of ["light", "dark"]) test(`Transcript user message metadata (${theme}, ${width}px, ${locale})`, async () => {
  const profile = await mkdtemp(join(tmpdir(), "centaeris-message-ui-"));
  const server = await createServer({ root: fileURLToPath(new URL("../..", import.meta.url)), server: { port: 0, host: "127.0.0.1", strictPort: false } });
  try {
    await server.listen();
    const language = locale === "en-US" ? "en" : "zh-CN";
    const url = `${server.resolvedUrls.local[0]}tests/browser/transcript-message-actions.html?${new URLSearchParams({ language, theme })}`;
    await runBrowser(url, { width, locale }, profile, async ({ evaluate, frame }) => {
      await waitFor(() => evaluate("window.messageActionsFixture?.ready"), "transcript message fixture");
      await evaluate("messageActionsFixture.messages()");
      await frame();
      const metrics = await evaluate(() => {
        const { row } = window.messageActionsFixture;
        const bubble = id => row(id).querySelector(".workspaceUserMessage");
        const text = bubble("timed");
        const meta = row("timed").querySelector(".transcriptMessageMeta");
        const timestamp = meta.querySelector("time");
        const message = text.getBoundingClientRect();
        const receipt = meta.getBoundingClientRect();
        const date = new Date(1791095700000);
        const title = new Intl.DateTimeFormat(new URLSearchParams(location.search).get("language"), { dateStyle: "medium", timeStyle: "short" }).format(date);
        return {
          outside: !text.contains(meta), gap: receipt.top - message.bottom, aligned: Math.abs(receipt.right - message.right) < 1,
          widthDifference: Math.abs(bubble("untimed").getBoundingClientRect().width - message.width),
          messageSize: getComputedStyle(text).fontSize, metaSize: getComputedStyle(meta).fontSize,
          timestamp: timestamp.dateTime, title: timestamp.title, expectedTitle: title,
          attachment: row("attachment").textContent, emptyBubble: Boolean(bubble("attachment")),
          fabricatedTime: Boolean(row("attachment").querySelector("time") || row("untimed").querySelector("time")),
          longFits: bubble("lengthy").scrollWidth <= bubble("lengthy").clientWidth,
          documentFits: document.documentElement.scrollWidth <= innerWidth,
        };
      });
      assert.deepEqual(metrics, {
        outside: true, gap: 8, aligned: true, widthDifference: 0, messageSize: "14px", metaSize: "12px",
        timestamp: new Date(1791095700000).toISOString(), title: metrics.expectedTitle, expectedTitle: metrics.expectedTitle,
        attachment: "notes.txt", emptyBubble: false, fabricatedTime: false, longFits: true, documentFits: true,
      });
    });
  } finally {
    await server.close();
    const resolved = await realpath(profile);
    assert.equal(dirname(resolved).toLowerCase(), (await realpath(tmpdir())).toLowerCase());
    assert.ok(basename(resolved).startsWith("centaeris-message-ui-"));
    await rm(resolved, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});

test("historical attachment identities and a new Send now stay with their own messages", async () => {
  const profile = await mkdtemp(join(tmpdir(), "centaeris-supplement-"));
  const server = await createServer({ root: fileURLToPath(new URL("../..", import.meta.url)), server: { port: 0, host: "127.0.0.1", strictPort: false } });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html?chat=1&alias=1`,
      { width: 1280 }, profile, async ({ evaluate, press, send }) => {
        const history = () => evaluate(() => document.querySelector('[data-block-id="chat-user"] .workspaceSentFiles')?.textContent);
        await waitFor(() => evaluate("window.sessionNavigationFixture?.ready()"), "active Run");
        await waitFor(history, "historical attachment by material input reference");
        assert.match(await history(), /notes\.txt/);
        await evaluate("window.beforeRefresh = true");
        await send("Page.reload", { ignoreCache: true });
        await waitFor(() => evaluate("!window.beforeRefresh && window.sessionNavigationFixture?.ready()").catch(() => false), "fresh session");
        await waitFor(() => history().catch(() => false), "historical attachment after reload");
        await evaluate(() => document.querySelector(".workspaceComposerModel button").click());
        await waitFor(() => evaluate(() => Boolean(document.querySelector("[role=menuitemradio]"))), "model choices");
        await evaluate(() => document.querySelector("[role=menuitemradio]").click());
        await evaluate(() => {
          const files = new DataTransfer();
          files.items.add(new File(["new text"], "new.txt", { type: "text/plain" }));
          const input = document.querySelector('input[type="file"]');
          input.files = files.files;
          input.dispatchEvent(new Event("change", { bubbles: true }));
        });
        await waitFor(() => evaluate("document.body.textContent.includes('new.txt')"), "upload complete");
        await evaluate("document.querySelector('#messageDraft').focus()");
        await send("Input.insertText", { text: "Supplement for the current Run" });
        await press("Enter", "Enter", 2);
        await waitFor(() => evaluate(() => [...document.querySelectorAll("button")].some(button => button.textContent === "Send now")), "chat queue");
        assert.deepEqual(await evaluate("sessionNavigationFixture.chatRequests"), []);
        await evaluate(() => [...document.querySelectorAll("button")].find(button => button.textContent === "Send now").focus());
        await press("Enter");
        await waitFor(() => evaluate("document.body.textContent.includes('Queued for this run')"), "admission");
        const requests = await evaluate("sessionNavigationFixture.chatRequests");
        assert.equal(requests.length, 1);
        assert.equal(requests[0].path, "/api/sessions/session-4/agent-runs/run/supplements");
        assert.deepEqual(requests[0].body.attachmentRefs, ["new-0-link"]);
        assert.equal(requests[0].body.message, "Supplement for the current Run");
        await evaluate("sessionNavigationFixture.chatStep('reading')");
        await waitFor(() => evaluate(() => document.querySelector('[data-block-id^="message:turn:supplement:"] .workspaceSentFiles')?.textContent.includes("new.txt")), "committed supplementary file");
        assert.equal(await evaluate("document.body.textContent.includes('Queued for this run')"), false);
        assert.equal(await evaluate("document.querySelectorAll('.workspaceSentFiles').length"), 2);
        assert.match(await history(), /notes\.txt/);
        assert.deepEqual(await evaluate("sessionNavigationFixture.failures"), []);
      });
  } finally {
    await server.close();
    const resolved = await realpath(profile);
    assert.equal(dirname(resolved).toLowerCase(), (await realpath(tmpdir())).toLowerCase());
    assert.ok(basename(resolved).startsWith("centaeris-supplement-"));
    await rm(resolved, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});

for (const width of [1280, 390]) {
  test(`a completed parent still shows its followup result at ${width}px`, async () => {
    const profile = await mkdtemp(join(tmpdir(), "centaeris-followup-"));
    const server = await createServer({ root: fileURLToPath(new URL("../..", import.meta.url)), server: { port: 0, host: "127.0.0.1" } });
    try {
      await server.listen();
      await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html?chat=1&child=1`,
        { width, reduced: true }, profile, async ({ evaluate, frame, press }) => {
          await waitFor(() => evaluate(() => window.sessionNavigationFixture?.ready()), "parent");
          await evaluate(() => sessionNavigationFixture.chatStep("done"));
          await waitFor(() => evaluate(() => document.body.innerText.includes("The original notes are unchanged.")), "parent answer");
          await waitFor(() => evaluate(() => [...document.querySelectorAll('button[aria-expanded="false"]')].some(button => button.innerText.includes("1 agent · 1 queued"))), "collapsed child status");
          await evaluate(() => [...document.querySelectorAll("button[aria-expanded]")].find(button => button.innerText.includes("1 agent · 1 queued")).focus());
          await press("Enter");
          await waitFor(() => evaluate(() => document.querySelector('[aria-label="Agent Check changes: Queued"]') !== null), "queued followup");
          await evaluate(() => document.querySelector('[aria-label="Agent Check changes: Queued"]').focus());
          await press("Enter");
          await waitFor(() => evaluate(() => document.querySelector('[role="tabpanel"] [role="alert"] button') !== null), "failed detail read");
          await evaluate(() => document.querySelector('[role="tabpanel"] [role="alert"] button').focus());
          await press("Enter");
          await waitFor(() => evaluate(() => !document.querySelector('[role="tabpanel"] [role="alert"]') &&
            document.querySelector('[role="tabpanel"] [aria-busy="false"]')?.innerText.includes("Queued")), "retried preview");
          await evaluate(() => sessionNavigationFixture.childStep("running"));
          await waitFor(() => evaluate(() => document.querySelector('[role="tabpanel"]')?.innerText.includes("Running")), "running preview");
          await evaluate(() => {
            sessionNavigationFixture.childStep("succeeded");
            sessionNavigationFixture.childStep("succeeded");
          });
          await waitFor(() => evaluate(() => document.querySelector('[role="tabpanel"]')?.innerText.includes("No regressions.")), "terminal answer");
          await frame();
          assert.deepEqual(await evaluate(() => {
            const panel = document.querySelector('[role="tabpanel"]');
            const bounds = panel.getBoundingClientRect();
            return { answered: panel.innerText.split("No regressions.").length - 1,
              fits: bounds.left >= 0 && bounds.right <= innerWidth && panel.scrollWidth <= panel.clientWidth,
              finished: document.querySelectorAll('[aria-label="Agent Check changes: Completed"]').length,
              failures: sessionNavigationFixture.failures };
          }), { answered: 1, fits: true, finished: 1, failures: [] });
        });
    } finally {
      await server.close();
      const actual = await realpath(profile);
      assert.equal(dirname(actual).toLowerCase(), (await realpath(tmpdir())).toLowerCase());
      assert.ok(basename(actual).startsWith("centaeris-followup-"));
      await rm(actual, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
    }
  });
}

for (const [width, language] of [[1280, "en"], [390, "zh-CN"]]) {
  test(`collapsed agent summary follows all eight jobs through same-revision SSE reconnect at ${width}px`, async () => {
    const profile = await mkdtemp(join(tmpdir(), "centaeris-child-summary-"));
    const server = await createServer({ root: fileURLToPath(new URL("../..", import.meta.url)), server: { port: 0, host: "127.0.0.1" } });
    try {
      await server.listen();
      const url = `${server.resolvedUrls.local[0]}tests/browser/session-navigation-continuity.html?chat=1&child=1&siblings=1&language=${language}`;
      await runBrowser(url, { width, reduced: true }, profile, async ({ evaluate, press }) => {
        await waitFor(() => evaluate(() => window.sessionNavigationFixture?.ready()), "parent");
        await evaluate(() => {
          sessionNavigationFixture.chatStep("done");
          sessionNavigationFixture.childStep("running");
        });
        await waitFor(() => evaluate(() => document.body.innerText.includes("5/8")), "collapsed followup progress");
        const summary = await evaluate(() => [...document.querySelectorAll('button[aria-expanded="false"]')]
          .find(button => button.innerText.includes("5/8"))?.innerText);
        assert.ok(summary.includes(language === "en" ? "4 agents · 5/8 tasks completed" : "4 个子 Agent · 5/8 个任务已完成"), summary);
        await evaluate(() => sessionNavigationFixture.disconnectChildren());
        await waitFor(() => evaluate(() => document.body.innerText.includes("8/8")), "silent reconnect");
        assert.deepEqual(await evaluate(() => {
          const summaries = [...document.querySelectorAll('button[aria-expanded="false"]')].filter(button => button.innerText.includes("8/8"));
          const button = summaries[0];
          button.focus();
          return { count: summaries.length, fits: button.scrollWidth <= button.clientWidth && button.getBoundingClientRect().right <= innerWidth,
            failures: sessionNavigationFixture.failures };
        }), { count: 1, fits: true, failures: [] });
        await press("Enter");
        await waitFor(() => evaluate(() => document.querySelectorAll('button[aria-label^="Agent Check "]').length === 8), "all distinct jobs");
      });
    } finally {
      await server.close();
      const actual = await realpath(profile);
      assert.equal(dirname(actual).toLowerCase(), (await realpath(tmpdir())).toLowerCase());
      assert.ok(basename(actual).startsWith("centaeris-child-summary-"));
      await rm(actual, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
    }
  });
}
