import test from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, dirname, basename } from "node:path";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { runBrowser, waitFor } from "./browserHarness.mjs";

for (const width of [736, 320]) for (const theme of ["light", "dark"]) test(`error strip icon alignment (${width}px, ${theme})`, async () => {
  const profile = await mkdtemp(join(tmpdir(), "centaeris-error-strip-"));
  const server = await createServer({ root: fileURLToPath(new URL("../..", import.meta.url)), server: { port: 0, host: "127.0.0.1" } });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/model-error-strip.html?theme=${theme}`, { width }, profile, async ({ evaluate, frame }) => {
      await waitFor(() => evaluate('document.querySelectorAll(".workspaceRunError").length === 2'), "error strip render");
      await frame();
      const geometry = await evaluate(() => [...document.querySelectorAll(".workspaceRunError")].map(row => {
        const text = row.querySelector(".workspaceRunErrorText");
        const icon = row.querySelector("svg").getBoundingClientRect();
        const box = text.getBoundingClientRect();
        const lineHeight = parseFloat(getComputedStyle(text).lineHeight);
        return { offset: Math.abs(icon.y + icon.height / 2 - box.y - lineHeight / 2), iconWidth: icon.width, iconHeight: icon.height,
          fits: row.getBoundingClientRect().right <= innerWidth && row.scrollWidth <= row.clientWidth,
          wraps: box.height > lineHeight + 1, text: text.textContent };
      }));
      for (const item of geometry) {
        assert.ok(item.offset < 1, JSON.stringify(item));
        assert.ok(item.iconWidth > 0 && item.iconHeight > 0, "icon has visible geometry");
        assert.equal(item.iconWidth, item.iconHeight, "wrapping must not distort the icon");
        assert.ok(item.fits);
      }
      assert.equal(geometry[0].text, "The model took too long to respond. Retry the request.");
      assert.equal(geometry[1].text, "HTTP 429 · Rate limit reached for this model. Please wait 24 seconds and try again.\nRequest ID: req_" + "a".repeat(96));
      assert.ok(geometry[1].wraps);
      const layout = await evaluate(() => {
        const button = document.querySelector('[role="status"] button');
        const text = button.closest('[role="status"]').querySelector(".workspaceRunErrorText");
        const nodes = document.createTreeWalker(text, NodeFilter.SHOW_TEXT);
        const range = document.createRange();
        while (nodes.nextNode()) {
          const node = nodes.currentNode;
          const start = node.data.indexOf("Request ID:");
          if (start < 0) continue;
          range.setStart(node, start);
          range.setEnd(node, start + "Request ID: req_".length);
          const rects = [...range.getClientRects()];
          const bounds = button.getBoundingClientRect();
          return {
            labelWithValue: rects.every(rect => rect.y === rects[0].y),
            below: bounds.top >= text.getBoundingClientRect().bottom,
          };
        }
      });
      assert.ok(layout.labelWithValue, "Request ID must not be stranded on a line by itself");
      assert.equal(layout.below, width === 320, "only narrow strips move Retry below long text");
      const retry = await evaluate(() => {
        const buttons = document.querySelectorAll('[role="status"] button');
        const button = buttons[0];
        const row = button.closest('[role="status"]');
        const right = button.getBoundingClientRect().right;
        const gap = row.getBoundingClientRect().right - parseFloat(getComputedStyle(row).paddingRight) - right;
        button.click();
        return { count: buttons.length, label: button.textContent, aligned: Math.abs(gap) < 1, id: document.body.dataset.retried };
      });
      assert.deepEqual(retry, { count: 1, label: "Retry", aligned: true, id: "error-1" });
    });
  } finally {
    await server.close();
    const resolved = await realpath(profile);
    assert.equal(dirname(resolved).toLowerCase(), (await realpath(tmpdir())).toLowerCase());
    assert.ok(basename(resolved).startsWith("centaeris-error-strip-"));
    await rm(resolved, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});
