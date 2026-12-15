export type ToolGroupOperationStatus = "running" | "completed" | "error";

export type ToolGroupOperation = Readonly<{
  toolName: string;
  description: string;
  target: string;
  status: ToolGroupOperationStatus;
  delivery?: string;
}>;

export type ToolGroupCategory =
  | "edit"
  | "publishArtifact"
  | "command"
  | "read"
  | "webSearch"
  | "agent"
  | "taskOutput";

type Translate = (key: string, options?: Record<string, unknown>) => string;

const TOOL_CATEGORIES: Record<string, ToolGroupCategory> = {
  bash: "command",
  read: "read",
  read_material: "read",
  write: "edit",
  edit: "edit",
  publish_artifact: "publishArtifact",
  web_search: "webSearch",
  agent: "agent",
  spawn_agent: "agent",
  followup_task: "agent",
  wait_agent: "taskOutput",
  task_output: "taskOutput",
};

type RecordedTool = Readonly<{
  callId: string;
  toolName: string;
  status: string;
  resultState?: string;
  operations: readonly Record<string, unknown>[];
}>;

const SUCCESS = new Set(["successWithOutput", "successNoOutput", "successNoMatches"]);

export function isSuccessfulOperation(op: Record<string, unknown>, callId: string, toolName: string) {
  return op.callId === callId && op.toolName === toolName && SUCCESS.has(String(op.resultState));
}

const AGENT_ACTION = { running: "Running agent", completed: "Ran agent", summary: "ran an agent" };

export const TOOL_ACTIONS = new Map<string, { running: string; completed: string; summary?: string }>([
  ["read", { running: "Reading", completed: "Read" }],
  ["write", { running: "Writing", completed: "Wrote" }],
  ["edit", { running: "Editing", completed: "Edited" }],
  ["bash", { running: "Running", completed: "Ran" }],
  ["grep", { running: "Searching", completed: "Searched", summary: "searched code" }],
  ["glob", { running: "Searching files", completed: "Searched files", summary: "searched for files" }],
  ["web_search", { running: "Searching the web", completed: "Searched the web", summary: "searched the web" }],
  ["search_materials", { running: "Searching materials", completed: "Searched materials", summary: "searched materials" }],
  ["list_materials", { running: "Listing materials", completed: "Listed materials", summary: "listed materials" }],
  ["read_material", { running: "Reading", completed: "Read material", summary: "read materials" }],
  ["publish_artifact", { running: "Publishing", completed: "Published", summary: "published artifacts" }],
  ["agent", AGENT_ACTION], ["spawn_agent", AGENT_ACTION], ["followup_task", AGENT_ACTION],
  ["wait_agent", { running: "Waiting for agent", completed: "Waited for agent", summary: "waited for agents" }],
  ["task_output", { running: "Reading task result", completed: "Read task result", summary: "read task results" }],
]);

function countNoun(count: number, noun: string) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

export function formatCompletedActivity(entries: readonly RecordedTool[]) {
  const reads = new Set<string>();
  const edits = new Set<string>();
  const commands = new Set<string>();
  const categories = new Set<string>();
  const other = new Set<string>();
  const failed = new Set<string>();
  const interrupted = new Set<string>();
  for (const entry of entries) {
    if (entry.resultState && ["failed", "denied", "aborted"].includes(entry.resultState) && entry.status === "completed") {
      failed.add(entry.callId);
      continue;
    }
    if (entry.status !== "completed") {
      if (entry.status === "failed") failed.add(entry.callId);
      else if (entry.status === "interrupted") interrupted.add(entry.callId);
      else other.add(entry.callId);
      continue;
    }
    const summary = TOOL_ACTIONS.get(entry.toolName)?.summary;
    let counted = false;
    for (const operation of entry.operations) {
      if (!isSuccessfulOperation(operation, entry.callId, entry.toolName)) continue;
      const path = typeof operation.path === "string" ? operation.path : "";
      if (path && entry.toolName === "read" && Number.isSafeInteger(operation.totalLines)) {
        reads.add(path); counted = true;
      } else if (path && (entry.toolName === "edit" || entry.toolName === "write")
        && (Number.isSafeInteger(operation.added) || Number.isSafeInteger(operation.removed))) {
        edits.add(path); counted = true;
      } else if (entry.toolName === "bash" && operation.kind === "command" && operation.exitCode === 0) {
        commands.add(entry.callId); counted = true;
      } else if (summary) {
        categories.add(summary); counted = true;
      }
    }
    if (!entry.operations.length && summary) categories.add(summary);
    else if (!counted) other.add(entry.callId);
  }
  const clauses = [
    reads.size && `read ${countNoun(reads.size, "file")}`,
    edits.size && `edited ${countNoun(edits.size, "file")}`,
    commands.size && `ran ${countNoun(commands.size, "command")}`,
    ...categories,
    other.size && countNoun(other.size, "tool call"),
    failed.size && `${countNoun(failed.size, "tool call")} failed`,
    interrupted.size && `${countNoun(interrupted.size, "tool call")} interrupted`,
  ].filter(Boolean).join(", ");
  return clauses ? clauses.charAt(0).toUpperCase() + clauses.slice(1) : "Tool calls";
}

// Categories merge into a single clause and always render in this order, not in
// call order. Anything unrecognized is treated as a command (CLI or MCP tool).
export const TOOL_GROUP_CATEGORY_ORDER: readonly ToolGroupCategory[] = [
  "edit",
  "publishArtifact",
  "command",
  "read",
  "webSearch",
  "agent",
  "taskOutput",
];

function toolCategory(operation: ToolGroupOperation): ToolGroupCategory {
  if (operation.toolName === "read_material" && operation.delivery === "execution_file") return "command";
  return TOOL_CATEGORIES[operation.toolName] ?? "command";
}

// The group header icon is the first category present in display order.
export function toolGroupIconCategory(
  operations: readonly ToolGroupOperation[],
): ToolGroupCategory | null {
  const present = new Set(operations.map(toolCategory));
  return TOOL_GROUP_CATEGORY_ORDER.find((category) => present.has(category)) ?? null;
}

// Success and failure share one form; a running tool uses its progressive verb.
function verbStatus(status: ToolGroupOperationStatus): string {
  return status === "running" ? "running" : "completed";
}

// Mirrors the desktop tool card's grouped title copy, localized. Categories are
// merged, ordered by TOOL_GROUP_CATEGORY_ORDER, and counts always use digits.
export function formatToolGroupTitle(
  operations: readonly ToolGroupOperation[],
  t: Translate,
): string {
  if (operations.length === 0) return t("toolGroup.unknown");
  if (operations.length === 1) {
    const operation = operations[0];
    const category = toolCategory(operation);
    if (category === "command" && operation.description) return operation.description;
    if ((category === "read" || category === "edit") && operation.target) {
      return `${t(`toolGroup.${category}.${verbStatus(operation.status)}`)} ${operation.target}`;
    }
    if (category === "webSearch") {
      return t(`toolGroup.webSearch.${verbStatus(operation.status)}`);
    }
  }
  const groups = new Map<ToolGroupCategory, { count: number; status: ToolGroupOperationStatus }>();
  for (const operation of operations) {
    const category = toolCategory(operation);
    const existing = groups.get(category);
    if (existing === undefined) {
      groups.set(category, { count: 1, status: operation.status });
      continue;
    }
    existing.count += 1;
    if (operation.status === "running") existing.status = operation.status;
  }
  return TOOL_GROUP_CATEGORY_ORDER
    .filter((category) => groups.has(category))
    .map((category) => {
      const group = groups.get(category)!;
      if (category === "webSearch") {
        return t(`toolGroup.webSearch.${verbStatus(group.status)}`);
      }
      const verb = t(`toolGroup.${category}.${verbStatus(group.status)}`);
      const noun = t(`toolGroup.${category}.${group.count === 1 ? "one" : "other"}`);
      return `${verb} ${group.count} ${noun}`;
    })
    .join(t("toolGroup.join"));
}
