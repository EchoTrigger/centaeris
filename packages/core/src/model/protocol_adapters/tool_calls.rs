use super::*;

const MAX_PREPARING_TOOL_NAME_BYTES: usize = 128;

pub(super) fn is_bounded_canonical_tool_name(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= MAX_PREPARING_TOOL_NAME_BYTES
        && !value.starts_with('_')
        && !value.ends_with('_')
        && !value.contains("__")
        && value
            .bytes()
            .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_')
}

pub(super) fn truncated_tool_call(
    call_id: Option<&str>,
    tool_name: Option<&str>,
    args: &str,
) -> TruncatedToolCall {
    TruncatedToolCall {
        call_id: call_id
            .filter(|value| !value.is_empty() && *value == value.trim())
            .map(ToString::to_string),
        tool_name: tool_name
            .filter(|value| is_bounded_canonical_tool_name(value))
            .map(ToString::to_string),
        args_bytes: args.len(),
        args_sha256: format!("sha256:{:x}", Sha256::digest(args.as_bytes())),
    }
}

pub(super) fn invalid_provider_tool_call_identity(wire_api: &str) -> ModelClientError {
    ModelClientError {
        delivery: ModelDelivery::Unknown,
        request_timings: None,
        retry_after: None,
        kind: ModelClientErrorKind::InvalidResponse,
        message: format!("{wire_api} response contained an invalid tool call identity"),
        retryable: false,
        provider_code: Some("invalid_tool_call_identity".to_string()),
        provider_attempts: 0,
        usage: None,
        truncated_tool_calls: Box::default(),
        partial_content: Box::default(),
    }
}

pub(super) fn required_provider_tool_call_identity(
    wire_api: &str,
    call_id: Option<&str>,
    tool_name: Option<&str>,
) -> Result<(String, String), ModelClientError> {
    let call_id = call_id
        .filter(|value| !value.is_empty() && *value == value.trim())
        .ok_or_else(|| invalid_provider_tool_call_identity(wire_api))?;
    let tool_name = tool_name
        .filter(|value| is_bounded_canonical_tool_name(value))
        .ok_or_else(|| invalid_provider_tool_call_identity(wire_api))?;
    Ok((call_id.to_string(), tool_name.to_string()))
}

pub fn validate_provider_tool_call_arguments(
    wire_api: &str,
    tool_calls: &[ToolCallEnvelope],
) -> Result<(), ModelClientError> {
    let mut call_ids = std::collections::HashSet::new();
    for call in tool_calls {
        if !call_ids.insert(&call.id) {
            return Err(invalid_provider_tool_call_identity(wire_api));
        }
        if let Err(error) =
            serde_json::from_str::<serde_json::Map<String, Value>>(call.args_json.as_str())
        {
            let mut digest = Sha256::new();
            digest.update(call.args_json.as_bytes());
            return Err(ModelClientError {
                delivery: ModelDelivery::Unknown,
                request_timings: None,
                retry_after: None,
                kind: ModelClientErrorKind::InvalidResponse,
                message: format!(
                    "{wire_api} response contained malformed tool arguments: callId={} toolName={} argsBytes={} argsSha256=sha256:{:x} errorLine={} errorColumn={}",
                    call.id,
                    call.name,
                    call.args_json.len(),
                    digest.finalize(),
                    error.line(),
                    error.column(),
                ),
                retryable: false,
                provider_code: Some("malformed_tool_call_arguments".to_string()),
                provider_attempts: 0,
                usage: None,
                truncated_tool_calls: Box::default(),
                partial_content: Box::default(),
            });
        }
    }
    Ok(())
}

pub(super) fn normalize_tool_arguments_value(value: &Value) -> String {
    match value {
        Value::String(raw) => raw.trim().to_string(),
        _ => value.to_string(),
    }
}

pub(super) fn emit_stream_completion(
    sink: &mut (dyn FnMut(ModelClientStreamEvent) + Send),
    response: &ModelClientResponse,
    mut item_ids: HashMap<String, String>,
    finish_reason: Option<String>,
) {
    for call in &response.generate_result.tool_calls {
        sink(ModelClientStreamEvent::ToolCallReady {
            call_id: call.id.clone(),
            provider_item_id: item_ids.remove(&call.id),
            name: call.name.clone(),
            args_preview: preview_tool_arguments_json(&call.args_json),
            args_json: call.args_json.clone(),
        });
    }
    sink(ModelClientStreamEvent::Done { finish_reason });
}

pub(super) fn preview_tool_arguments(raw: &str) -> String {
    let normalized = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    if normalized.chars().count() <= 240 {
        return normalized;
    }
    let mut preview = normalized.chars().take(237).collect::<String>();
    preview.push_str("...");
    preview
}

pub(super) fn preview_tool_arguments_json(raw: &str) -> String {
    serde_json::from_str::<Value>(raw)
        .ok()
        .and_then(|value| serde_json::to_string(&value).ok())
        .map(|item| preview_tool_arguments(item.as_str()))
        .unwrap_or_else(|| preview_tool_arguments(raw))
}
