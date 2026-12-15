import { hasExactFields, isRecord } from "./sessionStreamProtocol.ts";
import type { TranscriptBlock } from "./transcriptContract.ts";

export type TaskPlan = Readonly<{
  explanation?: string;
  plan: readonly Readonly<{ step: string; status: "pending" | "in_progress" | "completed" }>[];
}>;

export type TaskPlanSnapshot = Readonly<{
  agentRunId: string;
  sourceSequence: string;
  latestUserSequence: string;
  taskPlan: TaskPlan;
}>;

function nonblank(value: unknown): value is string {
  return typeof value === "string" && Boolean(value.trim());
}

export function isTaskPlan(value: unknown): value is TaskPlan {
  if (!isRecord(value) || !Array.isArray(value.plan) || !value.plan.length || value.plan.length > 12) return false;
  if (Object.hasOwn(value, "explanation")) {
    if (!hasExactFields(value, ["explanation", "plan"]) || !nonblank(value.explanation)) return false;
  } else if (!hasExactFields(value, ["plan"])) return false;
  let active = false;
  for (const item of value.plan) {
    if (!isRecord(item) || !hasExactFields(item, ["step", "status"]) || !nonblank(item.step)) return false;
    if (item.status === "in_progress" && !active) active = true;
    else if (item.status !== "pending" && item.status !== "completed") return false;
  }
  return true;
}

function sequence(value: unknown): value is string {
  return typeof value === "string" && /^(0|[1-9][0-9]{0,19})$/.test(value) && BigInt(value) <= 18_446_744_073_709_551_615n;
}

export function isTaskPlanSnapshot(value: unknown): value is TaskPlanSnapshot {
  return isRecord(value) && hasExactFields(value, ["agentRunId", "sourceSequence", "latestUserSequence", "taskPlan"])
    && nonblank(value.agentRunId) && sequence(value.sourceSequence) && sequence(value.latestUserSequence)
    && isTaskPlan(value.taskPlan);
}

// Authoritative tool results replace the entire checklist. Only use metadata for a
// plan outside the loaded page, never to override a newer pushed result.
export function visibleTaskPlan(
  ids: readonly string[],
  read: (id: string) => TranscriptBlock | undefined | null,
  earlier?: TaskPlanSnapshot,
) {
  let newerMessage = false;
  let newerTurn = false;
  let answered = false;
  for (let index = ids.length - 1; index >= 0; index--) {
    const block = read(ids[index]);
    if (!block) continue;
    const { body, presentation } = block;
    if (body.kind === "assistantText") answered = true;
    if (body.kind === "userText") newerTurn = true;
    if (body.kind === "notice" && body.noticeType === "turn_supplement") newerMessage = true;
    if (body.kind !== "tool" || body.toolName !== "update_plan" || body.status !== "completed") continue;
    const operation = presentation?.operation;
    if (!isRecord(operation) || !isTaskPlan(operation.taskPlan)) return null;
    return display(operation.taskPlan, newerTurn || newerMessage, newerTurn, answered);
  }
  const first = ids.length ? read(ids[0]) : null;
  if (!earlier || !first || BigInt(earlier.sourceSequence) >= BigInt(first.orderKey.sourceSequence)) return null;
  return display(earlier.taskPlan, newerTurn || newerMessage || BigInt(earlier.latestUserSequence) > BigInt(earlier.sourceSequence),
    newerTurn || Boolean(first.presentation?.agentRunId && first.presentation.agentRunId !== earlier.agentRunId), answered);
}

function display(taskPlan: TaskPlan, previous: boolean, previousTurn: boolean, answered: boolean) {
  const finished = taskPlan.plan.every(item => item.status === "completed");
  if (finished && (answered || previousTurn)) return null;
  return { taskPlan, previous: previous && !finished, previousTurn };
}
