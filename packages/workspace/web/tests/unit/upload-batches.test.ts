import assert from "node:assert/strict";
import { test } from "node:test";
import { ApiError, configureApi } from "../../src/api.ts";
import { uploadInBatches } from "../../src/uploadBatches.ts";

function fixture(t, count, bodyMaxBytes = 1024 * 1024, fileMaxBytes = 65536) {
  configureApi({ apiBaseUrl: "http://localhost" });
  t.mock.method(globalThis, "fetch", async (url) => {
    assert.equal(url, "http://localhost/api/upload-limits");
    return Response.json({ fileMaxBytes, bodyMaxBytes });
  });
  const entries = Array.from({ length: count }, (_, i) => new File(["text"], `文件-${i}.txt`));
  const calls: File[][] = [];
  const progress: number[] = [];
  const controller = new AbortController();
  const options = {
    entries, signal: controller.signal, onProgress: n => progress.push(n),
    formData(files) {
      const body = new FormData();
      for (const file of files) {
        body.append("files", file);
        body.append("displayPaths", file.name);
      }
      return body;
    },
    async send(body, files) {
      calls.push(files);
      assert.deepEqual(body.getAll("displayPaths"), files.map(file => file.name));
      assert.ok((await new Response(body).blob()).size <= bodyMaxBytes);
    },
  };
  return { options, calls, progress, controller };
}

test("1,000 files keep order across 20 confirmed requests and 1,001 never start", async t => {
  const { options, calls, progress } = fixture(t, 1000);
  const result = await uploadInBatches(options);
  assert.deepEqual(result, { completed: 1000, remaining: [], error: null });
  assert.deepEqual(progress, Array.from({ length: 20 }, (_, i) => (i + 1) * 50));
  assert.deepEqual(calls.flat().map(f => f.name), options.entries.map(f => f.name));
  options.entries.push(new File(["extra"], "extra.txt"));
  assert.equal((await uploadInBatches(options)).remaining.length, 1001);
  assert.equal(calls.length, 20);
});

test("body budget includes multipart paths, and oversized files do not block other files", async t => {
  const { options, calls } = fixture(t, 8, 4096, 1200);
  options.entries = options.entries.map((file, i) => new File(["a".repeat(i === 1 ? 1201 : 1100)], file.name));
  const result = await uploadInBatches(options);
  assert.equal(result.completed, 7);
  assert.deepEqual(result.remaining.map(f => f.name), ["文件-1.txt"]);
  assert.deepEqual(calls.map(batch => batch.length), [1, 2, 2, 2]);
});

test("a rejected batch isolates the bad file and never resends a confirmed file", async t => {
  const { options, calls } = fixture(t, 6);
  const bad = options.entries[1];
  const result = await uploadInBatches({ ...options, async send(body, batch) {
    if (batch.includes(bad)) throw new ApiError("source_import_file_empty", 400);
    await options.send(body, batch);
  } });
  assert.deepEqual(result.remaining, [bad]);
  assert.equal(result.completed, 5);
  assert.deepEqual(calls.flat().map(f => f.name), options.entries.filter(f => f !== bad).map(f => f.name));
});

test("a lower upstream body cap splits on 413, then an uncertain result pauses the queue", async t => {
  const { options, calls, progress } = fixture(t, 80);
  const result = await uploadInBatches({ ...options, async send(body, batch) {
    if (batch.length > 25) throw new ApiError("request_failed:413", 413);
    if (calls.length) throw new Error("disconnected");
    await options.send(body, batch);
  } });
  assert.deepEqual(progress, [25]);
  assert.deepEqual(result.remaining.map(f => f.name), options.entries.slice(25).map(f => f.name));
  assert.equal(result.error.message, "disconnected");
});

test("aborting after a receipt prevents the next write", async t => {
  const { options, calls, controller } = fixture(t, 60);
  await assert.rejects(uploadInBatches({ ...options, onProgress: () => controller.abort() }), { name: "AbortError" });
  assert.equal(calls.length, 1);
});
