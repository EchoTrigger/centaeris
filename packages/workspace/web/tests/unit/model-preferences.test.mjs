import assert from "node:assert/strict";
import { test } from "node:test";
import { recommendedEffort } from "../../src/modelEffort.js";
import {
  readPreferredModelIdentity,
  writePreferredModelIdentity,
  readModelThinkingMode,
  writeModelThinkingMode,
} from "../../src/preferences.js";

test("model and effort choices persist per user, workspace, and model", () => {
  const values = new Map();
  globalThis.window = {
    localStorage: {
      getItem: (key) => values.get(key) ?? null,
      setItem: (key, value) => values.set(key, value),
    },
    dispatchEvent() {},
  };
  globalThis.Event = class Event {};
  const pro = {
    providerId: "google.default",
    modelName: "gemini-3.1-pro-preview",
    thinkingMode: "high",
    thinkingModes: ["low", "medium", "high"],
  };
  const flash = {
    ...pro,
    modelName: "gemini-3.8-flash",
    thinkingMode: "medium",
  };
  assert.equal(readModelThinkingMode("user-1", "workspace-1", pro), "high");
  writeModelThinkingMode("user-1", "workspace-1", pro, "low");
  writePreferredModelIdentity("user-1", "workspace-1", pro);
  assert.equal(readModelThinkingMode("user-1", "workspace-1", pro), "low");
  pro.thinkingMode = "medium";
  assert.equal(readModelThinkingMode("user-1", "workspace-1", pro), "low");
  assert.equal(readModelThinkingMode("user-1", "workspace-1", flash), "high");
  assert.equal(readModelThinkingMode("user-2", "workspace-1", pro), "high");
  assert.equal(readPreferredModelIdentity("user-1", "workspace-1"), JSON.stringify([pro.providerId, pro.modelName]));
  assert.equal(readPreferredModelIdentity("user-1", "workspace-2"), "");
  pro.thinkingModes = ["medium", "low"];
  pro.thinkingMode = "low";
  assert.equal(readModelThinkingMode("user-1", "workspace-1", pro), "low");
  pro.thinkingModes = ["medium", "xhigh"];
  pro.thinkingMode = "max";
  assert.equal(readModelThinkingMode("user-1", "workspace-1", pro), "medium");
  pro.thinkingModes = [];
  assert.equal(readModelThinkingMode("user-1", "workspace-1", pro), "");
  delete globalThis.window;
  delete globalThis.Event;
  assert.equal(readModelThinkingMode("user-1", "workspace-1", flash), "high");
  assert.equal(readModelThinkingMode("user-1", "workspace-1", { ...flash, thinkingMode: "" }), "high");
});

test("Effort prioritizes High, otherwise the lower middle of enabled modes", () => {
  for (const [modes, expected] of [
    [[], null], [["none"], null], [["low"], "low"],
    [["high", "max"], "high"], [["low", "medium", "high"], "high"],
    [["low", "high", "max"], "high"], [["low", "medium", "high", "xhigh", "max"], "high"],
    [["none", "low", "medium", "xhigh"], "medium"], [["none", "low", "medium"], "low"],
    [["a", "b", "c", "d"], "b"],
  ]) {
    assert.equal(recommendedEffort(modes), expected);
    assert.equal(readModelThinkingMode("u", "w", { thinkingModes: modes }), expected ?? (modes.length ? "none" : ""));
  }
});
