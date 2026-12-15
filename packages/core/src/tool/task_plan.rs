//! The main agent publishes a complete checklist on each successful call.
//! The tool receipt is authoritative; the handler has no separate mutable state.

use super::layer::{LocalToolError, LocalToolHandler, LocalToolOutput, ToolRuntimeContext};
use super::{ToolErrorInfo, ToolFailureKind};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{json, Value};

pub const TOOL_NAME: &str = "update_plan";
const MAX_STEPS: usize = 12;
const MAX_BYTES: usize = 4096;
pub(super) const DESCRIPTION: &str = "For complex multi-step work or when asked, show the user a short checklist in their language. Skip simple questions. Send the complete list each time (1-12 steps, at most 4096 UTF-8 bytes). Keep at most one step in_progress, mark finished steps completed promptly and update the list when the user changes scope. Explain revisions briefly if useful. Finish with all steps completed only when actually done. The user sees the checklist, so avoid repeating it in chat.";

pub(super) fn input_schema() -> Value {
    json!({
        "type": "object",
        "properties": {
            "explanation": { "type": "string", "description": "Optional reason for revising the plan." },
            "plan": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_STEPS,
                "items": {
                    "type": "object",
                    "properties": {
                        "step": { "type": "string", "description": "A short, concrete step." },
                        "status": { "type": "string", "enum": ["pending", "in_progress", "completed"] }
                    },
                    "required": ["step", "status"],
                    "additionalProperties": false
                }
            }
        },
        "required": ["plan"],
        "additionalProperties": false
    })
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StepStatus {
    Pending,
    InProgress,
    Completed,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanStep {
    pub step: String,
    pub status: StepStatus,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TaskPlan {
    #[serde(
        default,
        deserialize_with = "explanation",
        skip_serializing_if = "Option::is_none"
    )]
    pub explanation: Option<String>,
    #[serde(deserialize_with = "steps")]
    pub plan: Vec<PlanStep>,
}

fn explanation<'de, D: Deserializer<'de>>(input: D) -> Result<Option<String>, D::Error> {
    let text = String::deserialize(input)?;
    if text.trim().is_empty() {
        return Err(serde::de::Error::custom("empty explanation"));
    }
    Ok(Some(text))
}

fn steps<'de, D: Deserializer<'de>>(input: D) -> Result<Vec<PlanStep>, D::Error> {
    let items = Vec::<PlanStep>::deserialize(input)?;
    if !(1..=MAX_STEPS).contains(&items.len())
        || items.iter().any(|item| item.step.trim().is_empty())
        || items
            .iter()
            .filter(|item| item.status == StepStatus::InProgress)
            .count()
            > 1
    {
        return Err(serde::de::Error::custom("invalid checklist"));
    }
    Ok(items)
}

impl TaskPlan {
    pub fn parse(arguments: &str) -> Result<Self, String> {
        if arguments.len() > MAX_BYTES {
            return Err(format!(
                "update_plan arguments exceed {MAX_BYTES} UTF-8 bytes"
            ));
        }
        let invalid = || {
            format!("Invalid update_plan. Provide 1-{MAX_STEPS} nonempty steps with status pending, in_progress or completed. At most one may be in_progress. Only a nonempty explanation is optional.")
        };
        let snapshot: Self = serde_json::from_str(arguments).map_err(|_| invalid())?;
        // Serde also accepts positional arrays for structs and singleton maps for
        // unit variants. Only accept the public JSON shape we put on the receipt.
        let input: Value = serde_json::from_str(arguments).map_err(|_| invalid())?;
        if input != json!(snapshot) {
            return Err(invalid());
        }
        Ok(snapshot)
    }

    pub fn is_complete(&self) -> bool {
        self.plan
            .iter()
            .all(|item| item.status == StepStatus::Completed)
    }
}

pub(super) struct UpdatePlanHandler;

impl LocalToolHandler for UpdatePlanHandler {
    fn name(&self) -> &'static str {
        TOOL_NAME
    }

    fn invoke(
        &self,
        args_json: &str,
        _runtime_context: &ToolRuntimeContext,
    ) -> Result<LocalToolOutput, LocalToolError> {
        let plan = TaskPlan::parse(args_json).map_err(|message| {
            let error =
                ToolErrorInfo::new(ToolFailureKind::InvalidInput, &message, "Invalid task plan");
            LocalToolError::new(message, json!({}), error)
        })?;
        Ok(LocalToolOutput::success(
            "Plan updated",
            json!({ "taskPlan": plan }),
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tool::layer::{ToolInvocationRequest, ToolLayer};

    fn call(args_json: String) -> ToolInvocationRequest {
        ToolInvocationRequest {
            tool_call_id: "plan-call".into(),
            tool_name: TOOL_NAME.into(),
            args_json,
        }
    }

    #[tokio::test]
    async fn task_plan_runs_locally_and_only_the_receipt_contains_the_full_snapshot() {
        let layer = ToolLayer::new();
        let plan = json!({
            "explanation": "增加中文测试",
            "plan": [
                {"step":"选择样本","status":"completed"},
                {"step":"检查分词","status":"in_progress"},
                {"step":"比较结果","status":"pending"}
            ]
        });
        let result = layer.execute_async(call(plan.to_string())).await;
        assert_eq!(result.status, "ok");
        assert_eq!(result.content, "Plan updated");
        assert_eq!(result.details["taskPlan"], plan);
        assert!(!TaskPlan::parse(&plan.to_string()).unwrap().is_complete());
        assert!(
            TaskPlan::parse(r#"{"plan":[{"step":"Done","status":"completed"}]}"#)
                .unwrap()
                .is_complete()
        );
    }

    #[test]
    fn task_plan_rejects_invalid_snapshots_without_echoing_arguments() {
        let layer = ToolLayer::new();
        let active = json!({"step":"private","status":"in_progress"});
        for args in [
            json!({}),
            json!({"plan":[]}),
            json!({"plan":[active, active]}),
            json!({"plan":[active], "extra":true}),
            json!({"plan":[active], "explanation":null}),
            json!({"plan":[active], "explanation":" "}),
            json!(["private", [active]]),
            json!({"plan":[["private", "pending"]]}),
            json!({"plan":[{"step":"private","status":{"pending":null}}]}),
            json!({"plan":[{"step":" ","status":"pending"}]}),
            json!({"plan":[{"step":"private","status":"inProgress"}]}),
            json!({"plan":[{"step":"private","status":"pending","id":"x"}]}),
            json!({"plan":vec![json!({"step":"private","status":"pending"}); MAX_STEPS+1]}),
            json!({"plan":[active],"explanation":"字".repeat(MAX_BYTES/3)}),
        ] {
            let result = layer.execute(call(args.to_string()));
            assert_eq!(result.status, "error");
            assert_eq!(result.error.unwrap().kind, ToolFailureKind::InvalidInput);
            assert!(result.details.get("taskPlan").is_none());
            assert!(!result.content.contains("private"));
        }
    }
}
