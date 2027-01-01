import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { ApiError, clearCsrfToken, configureApi } from "../../src/api";
import {
  changeIdentityRule, conflictGroupId, listIdentityRules, parseSample, previewIdentityRule, saveIdentityRule,
  type RuleConfig,
} from "../../src/routes/IdentityGroupApi";

const origin = "https://example.test";
const path = origin + "/api/workspaces/school/identity-groups";
const revision = "a".repeat(64);
const rule: RuleConfig = {
  name: "Short", providerId: "campus", condition: { kind: "cel", expression: 'size(attributes["user"]) <= 8' },
  targets: [{ groupId: "short", exclusiveSet: "" }], excludedUserIds: [],
};

beforeEach(() => {
  clearCsrfToken();
  configureApi({ apiBaseUrl: origin });
});
afterEach(() => { vi.unstubAllGlobals(); clearCsrfToken(); });

test("sends one rule per write using the existing session and revision", async () => {
  const requests = vi.fn(async (url: string, init: RequestInit) => {
    expect(init.credentials).toBe("include");
    if (url === origin + "/api/csrf") return Response.json({ csrfToken: "sample" });
    if (url === path) return Response.json({ revision, rules: [], providers: [], groups: [] });
    expect(new Headers(init.headers).get("X-CSRFToken")).toBe("sample");
    if (url === path + "/preview") {
      expect(JSON.parse(String(init.body))).toEqual({
        providerId: "campus", condition: rule.condition, attributes: { user: "00123456" },
      });
      return Response.json({ result: "matched" });
    }
    if (url === path + "/rules" || (url === path + "/rules/one" && init.method === "PUT")) {
      expect(JSON.parse(String(init.body))).toEqual({ ...rule, revision });
      return Response.json({ id: "one" }, { status: init.method === "POST" ? 201 : 200 });
    }
    if (init.method === "DELETE") {
      expect(url).toBe(path + "/rules/one?revision=" + revision);
      expect(init.body).toBeUndefined();
    } else {
      expect(JSON.parse(String(init.body))).toEqual({ revision });
    }
    return new Response(null, { status: 204 });
  });
  vi.stubGlobal("fetch", requests);
  expect((await listIdentityRules("school")).revision).toBe(revision);
  await expect(previewIdentityRule("school", {
    providerId: "campus", condition: { kind: "cel", expression: 'size(attributes["user"]) <= 8' },
    attributes: parseSample('{"user":"00123456"}'),
  })).resolves.toEqual({ result: "matched" });
  const saved = await saveIdentityRule("school", revision, rule);
  await saveIdentityRule("school", revision, rule, saved.id);
  for (const action of ["activate", "deactivate", "delete"] as const) {
    await changeIdentityRule("school", revision, saved.id, action);
  }
  expect(requests.mock.calls.slice(-3).map(([url, init]) => [url, init.method])).toEqual([
    [path + "/rules/one/activate", "POST"], [path + "/rules/one/deactivate", "POST"],
    [path + "/rules/one?revision=" + revision, "DELETE"],
  ]);
});

test("rejects unknown fields and malformed samples without converting strings or unsafe integers", async () => {
  for (const raw of ["null", "[]", '{"user":9007199254740992}', '{"roles":[1,"staff"]}']) {
    expect(() => parseSample(raw)).toThrow();
  }
  expect(parseSample('{"user":9}')).toEqual({ user: 9 });
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({ revision, rules: [], providers: [], groups: [], extra: 1 }));
  vi.stubGlobal("fetch", fetch);
  await expect(listIdentityRules("school")).rejects.toThrow();
  await expect(saveIdentityRule("school", revision, { ...rule, excludedUserIds: Array(101).fill("7") })).rejects.toThrow();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test("preserves validated server conflicts and rejects unexpected success statuses", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ csrfToken: "sample" }))
    .mockResolvedValueOnce(Response.json({ error: "identity_group_exclusive_set", groupId: "short" }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({ id: "one" }, { status: 200 }));
  vi.stubGlobal("fetch", fetch);
  const error = await saveIdentityRule("school", revision, rule).catch(reason => reason);
  expect(error).toBeInstanceOf(ApiError);
  expect(conflictGroupId(error)).toBe("short");
  await expect(saveIdentityRule("school", revision, rule)).rejects.toThrow("identity_group_response_invalid");
});
