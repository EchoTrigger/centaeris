use super::*;
use crate::tool::task_plan::TOOL_NAME;

struct PlanClient {
    control: TurnControl,
    requests: Mutex<Vec<ModelClientRequest>>,
}

impl ModelClient for PlanClient {
    fn generate<'a>(
        &'a self,
        request: &'a ModelClientRequest,
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(async move {
            let mut requests = self.requests.lock().unwrap();
            requests.push(request.clone());
            let mut tool_calls = Vec::new();
            if requests.len() == 1 {
                self.control
                    .enqueue_supplement_with("Include Chinese examples".into(), || Ok(()))
                    .unwrap();
                tool_calls.push(ToolCallEnvelope {
                    id: "plan-first".into(),
                    name: TOOL_NAME.into(),
                    args_json: json!({
                        "plan": [{"step": "Check the tokenizer", "status": "in_progress"}]
                    })
                    .to_string(),
                });
            }
            Ok(ModelClientResponse {
                request_timings: None,
                generate_result: GenerateResult {
                    content: "Working on the examples".into(),
                    tool_calls,
                    reasoning_content: None,
                    continuation_reasoning_content: None,
                    input_tokens: None,
                    total_tokens: None,
                    prompt_cache_hit_tokens: None,
                    prompt_cache_miss_tokens: None,
                },
                provider_request_id: None,
                provider_latency_ms: None,
                provider_attempts: 1,
            })
        })
    }
}

#[tokio::test]
async fn task_plan_receipt_and_supplement_reach_the_same_follow_up_request() {
    let engine =
        AgentRuntime::new_for_test(AgentRuntimeTestStore::new(), AgentRuntimeConfig::default());
    let mut request = input_run("active-input");
    request.agent_run_identity = Some(input_identity());
    let model = PlanClient {
        control: TurnControl::new(),
        requests: Mutex::new(vec![]),
    };
    let mut receipts = vec![];
    let result = engine
        .process_turn_loop_online_with_model_client_stream_controlled_and_tool_safe_point_async(
            request,
            &model,
            &StaticModelSessionConfigStore {
                config: Some(ModelSessionConfig::default()),
            },
            &mut |_| {},
            &|| Ok(None),
            &model.control,
            &mut |point| {
                if let ToolSafePoint::DurableReceipt {
                    agent_run_id,
                    result,
                    ..
                } = point
                {
                    receipts.push((agent_run_id, result));
                }
                Ok(())
            },
        )
        .await
        .unwrap();
    assert_eq!(result.stop, AgentRunStop::Finalized);
    assert_eq!(receipts.len(), 1);
    let (run, receipt) = &receipts[0];
    assert_eq!(run, "input-run");
    assert_eq!(receipt.status, "ok");
    assert_eq!(
        receipt.details["taskPlan"]["plan"][0]["status"],
        "in_progress"
    );

    let requests = model.requests.lock().unwrap();
    assert_eq!(requests.len(), 2);
    assert!(requests[0]
        .prepared_prompt
        .tool_definitions
        .iter()
        .any(|tool| tool.name == TOOL_NAME));
    let messages = &requests[1].prepared_prompt.messages;
    let plan_call = messages
        .iter()
        .flat_map(|message| &message.tool_calls)
        .find(|call| call.id == receipt.tool_call_id)
        .unwrap();
    assert_eq!(plan_call.name, TOOL_NAME);
    assert_eq!(
        serde_json::from_str::<Value>(&plan_call.args_json).unwrap(),
        receipt.details["taskPlan"]
    );
    assert!(messages.iter().any(|message| {
        message.tool_call_id.as_deref() == Some("plan-first") && message.content == "Plan updated"
    }));
    assert!(messages
        .iter()
        .any(|message| message.content == "Include Chinese examples"));
}
