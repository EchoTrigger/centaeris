import http from "node:http";
import { chatPreferencesFixture } from "./fixtures/chatPreferences.mjs";

const preferences = chatPreferencesFixture();

const plugins = [
  { name: "banana", displayName: "Banana Extension", shortDescription: "Synthetic extension fixture.", capabilities: ["Synthetic capability"], version: "1.0.0", packageDigest: `sha256:${"a".repeat(64)}`, enabled: true, skills: [{ path: "skills/banana/SKILL.md", digest: `sha256:${"b".repeat(64)}` }], cli: [{ path: "bin/banana", digest: `sha256:${"c".repeat(64)}` }], mcpServers: [{ id: "banana-source", transport: { type: "streamableHttp", endpoint: "https://banana.invalid/mcp" }, auth: { type: "bearer", credentialRef: "banana-token", credentialConfigured: true }, tools: [] }], hooks: [] },
  { name: "data-workspace", displayName: "Data Workspace", shortDescription: "Query structured data from the workspace.", capabilities: ["SQL", "Data analysis"], version: "1.0.0", packageDigest: `sha256:${"f".repeat(64)}`, enabled: false, skills: [], cli: [], mcpServers: [{ id: "data-query", transport: { type: "stdio" }, auth: { type: "none", credentialConfigured: false }, tools: [] }], hooks: [] },
];
const skills = [
  { skillId: "plugin-banana-0:banana", name: "banana", description: "合成扩展说明", enabled: true, allowImplicitInvocation: true, allowedTools: ["read", "bash"] },
];
let preview = { role: "owner" };
const notes = new Map([["note_1", {
  id: "note_1",
  displayName: "个人笔记",
  markdown: "# 欢迎来到 Centaeris\n\n这是你的第一份私人文档。你可以直接改写、重命名或删除它。",
  objectKind: "note",
  contentType: "text/markdown",
  status: "ready",
  sizeBytes: 55,
  updatedAt: "2026-08-01T00:00:00Z",
}]]);

function readJson(request) {
  return new Promise((resolve, reject) => {
    let body = "";
    request.setEncoding("utf8");
    request.on("data", (chunk) => { body += chunk; });
    request.on("end", () => {
      try { resolve(body ? JSON.parse(body) : {}); } catch (error) { reject(error); }
    });
    request.on("error", reject);
  });
}

function json(response, status, body) {
  response.writeHead(status, { "Content-Type": "application/json; charset=utf-8" });
  response.end(JSON.stringify(body));
}

const server = http.createServer(async (request, response) => {
  const url = new URL(request.url, "http://localhost:8000");
  response.setHeader("Access-Control-Allow-Origin", "http://localhost:3000");
  response.setHeader("Access-Control-Allow-Credentials", "true");
  response.setHeader("Access-Control-Allow-Headers", "Content-Type, X-CSRFToken");
  response.setHeader("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS");

  if (request.method === "OPTIONS") return response.writeHead(204).end();
  if (url.pathname === "/__preview") {
    const role = url.searchParams.get("role");
    if (role && !["owner", "member"].includes(role)) return json(response, 400, { error: "banana_role" });
    preview = { role: role || preview.role };
    return json(response, 200, preview);
  }
  if (url.pathname === "/api/install/status") return json(response, 200, { pending: false });
  if (url.pathname === "/api/csrf") return json(response, 200, { csrfToken: "preview-csrf" });
  if (url.pathname === "/api/me" || (url.pathname === "/api/login" && request.method === "POST")) {
    return json(response, 200, { user: { id: "user_1", email: preview.role === "owner" ? "owner@example.com" : "member@example.com", displayName: "", canVerifyPassword: true, isStaff: false, isSuperuser: false, isExternalLogin: false } });
  }
  if (url.pathname === "/api/workspaces") return json(response, 200, { workspaces: [{ id: "ws_1", name: "Default", avatarUrl: null, featureItems: null, navigationItems: null, status: "active", role: preview.role }] });
  if (url.pathname === "/api/workspaces/ws_1/presentation/events") {
    response.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
    response.write(`data: ${JSON.stringify({schema:"workspace.presentation.v1", kind:"navigation", workspaceId:"ws_1", sessionId:null, snapshotId:"preview", offset:0, hasMore:false, sessions:[]})}\n\n`);
    return;
  }
  if (url.pathname.endsWith("/chat-preferences")) return json(response, 200,
    preferences(request.method === "PATCH" ? { method: "PATCH", body: JSON.stringify(await readJson(request)) } : undefined));
  if (url.pathname === "/api/models") return json(response, 200, { models: [{ id: "model_1", displayName: "Preview Model", providerId: "preview", providerDisplayName: "预览", modelName: "preview-model" }] });
  if (url.pathname === "/api/workspaces/ws_1/session-projects") return json(response, 200, { projects: [] });
  if (url.pathname === "/api/workspaces/ws_1/sessions") return json(response, 200, { sessions: [] });
  if (url.pathname === "/api/workspaces/ws_1/members") return json(response, 200, { members: [
    { membershipId: "membership_owner", userId: "user_1", email: "owner@example.com", role: "owner", createdAt: "2026-08-01T00:00:00Z" },
    { membershipId: "membership_member", userId: "user_2", email: "member@example.com", role: "member", createdAt: "2026-08-02T00:00:00Z" },
  ] });
  if (url.pathname === "/api/workspaces/ws_1/invitations") return json(response, 200, { invitations: [] });
  if (url.pathname === "/api/workspaces/ws_1/groups") return json(response, 200, { groups: [] });
  if (url.pathname === "/api/workspaces/ws_1/plugins") return json(response, 200, { plugins });
  const pluginMatch = url.pathname.match(/^\/api\/workspaces\/ws_1\/plugins\/([^/]+)$/);
  if (pluginMatch && request.method === "PATCH") {
    const plugin = plugins.find((item) => item.name === decodeURIComponent(pluginMatch[1]));
    if (!plugin) return json(response, 404, { error: "plugin_not_found" });
    plugin.enabled = Boolean((await readJson(request)).enabled);
    return json(response, 200, { plugin });
  }
  if (url.pathname === "/api/workspaces/ws_1/skills") return json(response, 200, { schema: "workspace.skill.catalog.result.v1", skills });
  if (url.pathname === "/api/library" && request.method === "GET") return json(response, 200, { objects: [...notes.values()].map(({ markdown: _markdown, ...note }) => note) });
  if (url.pathname === "/api/library/notes" && request.method === "POST") {
    const body = await readJson(request);
    const id = `note_${notes.size + 1}`;
    const note = { id, displayName: body.displayName, markdown: body.markdown, objectKind: "note", contentType: "text/markdown", status: "ready", sizeBytes: body.markdown.length, updatedAt: new Date().toISOString() };
    notes.set(id, note);
    const { markdown: _markdown, ...object } = note;
    return json(response, 201, { object });
  }
  const noteMatch = url.pathname.match(/^\/api\/library\/(note_\d+)(\/note)?$/);
  if (noteMatch && notes.has(noteMatch[1])) {
    const note = notes.get(noteMatch[1]);
    if (noteMatch[2] && request.method === "PUT") Object.assign(note, await readJson(request), { updatedAt: new Date().toISOString() });
    const { markdown, ...object } = note;
    return json(response, 200, noteMatch[2] ? { object, markdown } : { object });
  }
  if (url.pathname === "/api/logout" && request.method === "POST") return json(response, 200, { ok: true });
  return json(response, 404, { error: "not_found" });
});

server.listen(8000, "127.0.0.1", () => console.log("Workspace Web preview API: http://localhost:8000"));
