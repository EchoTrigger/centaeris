import assert from "node:assert/strict";
import test from "node:test";
import { mkdtemp, realpath, rm } from "node:fs/promises";
import { basename, dirname, join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { createServer } from "vite";
import { runBrowser, waitFor } from "./browserHarness.mjs";

test("Web and shared unavailable controls use ordinary cursors", async () => {
  const profile = await mkdtemp(join(tmpdir(), "centaeris-control-cursors-"));
  const server = await createServer({ root: fileURLToPath(new URL("../..", import.meta.url)), cacheDir: join(profile, "vite-cache"), server: { host: "127.0.0.1", port: 0, strictPort: false } });
  try {
    await server.listen();
    await runBrowser(`${server.resolvedUrls.local[0]}tests/browser/control-cursors.html`, { width: 1280 }, profile, async ({ evaluate, send, press, frame }) => {
      await waitFor(() => evaluate("document.querySelectorAll('[data-cursor-sample]').length === 9"), "control samples");
      const click = async target => {
        const point = await evaluate(`(() => {
          const rect = document.querySelector('main ${target}').getBoundingClientRect();
          return { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 };
        })()`);
        for (const type of ["mousePressed", "mouseReleased"]) {
          await send("Input.dispatchMouseEvent", { type, ...point, button: "left", clickCount: 1 });
        }
        await frame();
      };
      await click("span");
      assert.equal(await evaluate("document.activeElement === document.querySelector('main select')"), false, "caption click leaves the picker closed and unfocused");
      if (await evaluate("CSS.supports('appearance: base-select')")) {
        await click("select");
        assert.equal(await evaluate("document.querySelector('main select').matches(':open')"), true);
        await press("Escape");
        assert.equal(await evaluate("document.querySelector('main select').matches(':open')"), false);
      }
      const cursors = await evaluate("Array.from(document.querySelectorAll('[data-cursor-sample]'), element => ({ sample: element.dataset.cursorSample, cursor: getComputedStyle(element).cursor }))");
      assert.deepEqual(cursors.filter(item => ["not-allowed", "no-drop"].includes(item.cursor)), []);
    });
  } finally {
    await server.close();
    const resolved = await realpath(profile);
    assert.equal(dirname(resolved).toLowerCase(), (await realpath(tmpdir())).toLowerCase());
    assert.ok(basename(resolved).startsWith("centaeris-control-cursors-"));
    await rm(resolved, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
  }
});
