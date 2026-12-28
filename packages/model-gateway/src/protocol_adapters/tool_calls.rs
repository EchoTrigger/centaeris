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

pub(super) fn invalid_provider_tool_call_identity(wire_api: &str) -> Failure {
    Failure {
        delivery: Delivery::Unknown,
        request_timings: None,
        retry_after: None,
        kind: FailureKind::InvalidResponse,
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
) -> Result<(String, String), Failure> {
    let call_id = call_id
        .filter(|value| !value.is_empty() && *value == value.trim())
        .ok_or_else(|| invalid_provider_tool_call_identity(wire_api))?;
    let tool_name = tool_name
        .filter(|value| is_bounded_canonical_tool_name(value))
        .ok_or_else(|| invalid_provider_tool_call_identity(wire_api))?;
    Ok((call_id.to_string(), tool_name.to_string()))
}

pub fn validate_provider_tool_call_arguments<'a>(
    wire_api: &str,
    tool_calls: impl IntoIterator<Item = impl Into<InputToolCall<'a>>>,
) -> Result<(), Failure> {
    let mut call_ids = std::collections::HashSet::new();
    for call in tool_calls {
        let call = call.into();
        if !call_ids.insert(call.id) {
            return Err(invalid_provider_tool_call_identity(wire_api));
        }
        if let Err(error) = serde_json::from_str::<serde_json::Map<String, Value>>(call.args_json) {
            let mut digest = Sha256::new();
            digest.update(call.args_json.as_bytes());
            return Err(Failure {
                delivery: Delivery::Unknown,
                request_timings: None,
                retry_after: None,
                kind: FailureKind::InvalidResponse,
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
