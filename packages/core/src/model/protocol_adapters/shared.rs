use super::*;
pub(super) use crate::runtime::contracts::ProviderTokenUsageV1;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(super) struct OpenAiTokenDetails {
    pub(super) cached_tokens: Option<i64>,
    pub(super) reasoning_tokens: Option<i64>,
}

impl OpenAiTokenDetails {
    pub(super) fn merge(current: &mut Option<Self>, update: Option<Self>) {
        if let Some(update) = update {
            let current = current.get_or_insert_default();
            current.cached_tokens = update.cached_tokens.or(current.cached_tokens);
            current.reasoning_tokens = update.reasoning_tokens.or(current.reasoning_tokens);
        }
    }
}

pub(super) fn parse_sse_json_frame(
    wire_api: &str,
    frame: &str,
    attempt: u32,
) -> Result<Value, ModelClientError> {
    serde_json::from_str(frame).map_err(|error| ModelClientError {
        request_timings: None,
        retry_after: None,
        kind: ModelClientErrorKind::InvalidResponse,
        message: format!(
            "malformed_sse_frame: wireApi={wire_api} frameBytes={} frameSha256=sha256:{:x} jsonLine={} jsonColumn={} attempt={attempt}",
            frame.len(),
            Sha256::digest(frame.as_bytes()),
            error.line(),
            error.column(),
        ),
        retryable: false,
        provider_code: Some("malformed_sse_frame".to_string()),
        provider_attempts: 0,
        usage: None,
        truncated_tool_calls: Box::default(),
        partial_content: Box::default(),
    })
}

pub(super) fn prepared_prompt_max_output_tokens(
    request: &ModelClientRequest,
    session_config: &ModelSessionConfig,
) -> Result<Option<u32>, ModelClientError> {
    request
        .prepared_prompt
        .validate()
        .map_err(invalid_openai_compatible_request)?;
    if let Some(configured_max_output_tokens) = session_config.max_output_tokens {
        if request.prepared_prompt.max_output_tokens > configured_max_output_tokens {
            return Err(invalid_openai_compatible_request(format!(
                "prepared_prompt_max_output_tokens_exceeded: prepared={} model={configured_max_output_tokens}",
                request.prepared_prompt.max_output_tokens
            )));
        }
    }
    Ok(Some(request.prepared_prompt.max_output_tokens))
}

/// Bind usage to the first response ID on this attempt. Some stream protocols
/// send the ID only on the first frame.
pub(super) fn matches_stream_id(current: &mut Option<String>, id: Option<&Value>) -> bool {
    let Some(id) = id else {
        return true;
    };
    let Some(id) = id.as_str().filter(|id| !id.trim().is_empty()) else {
        return false;
    };
    match current {
        Some(expected) => expected == id,
        None => {
            *current = Some(id.to_owned());
            true
        }
    }
}

pub(super) enum UsageFrame {
    Snapshot,
    Cumulative,
}

/// Keep cumulative wire fields separate from the counts computed from them.
/// An update may omit unchanged fields, including cache reads and writes.
pub(super) trait WireUsage: serde::de::DeserializeOwned + Default {
    fn merge(&mut self, update: Self);
    fn snapshot(&self) -> ProviderTokenUsageV1;

    /// Returns whether this frame itself carried complete counts.
    fn observe(
        &mut self,
        value: Option<&Value>,
        frame: UsageFrame,
        sink: &mut (dyn FnMut(ModelClientStreamEvent) + Send),
    ) -> bool {
        let Some(update) = value.and_then(|value| Self::deserialize(value).ok()) else {
            return false;
        };
        let reported = update.snapshot();
        if !reported.has_values() {
            return false;
        }
        let complete = reported.is_complete();
        match frame {
            UsageFrame::Snapshot => *self = update,
            UsageFrame::Cumulative => self.merge(update),
        }
        sink(ModelClientStreamEvent::Usage {
            usage: self.snapshot(),
        });
        complete
    }

    fn from_error_body(body: &str) -> ProviderTokenUsageV1 {
        #[derive(Deserialize)]
        struct Envelope<T> {
            usage: Option<T>,
        }

        serde_json::from_str::<Envelope<Self>>(body)
            .ok()
            .and_then(|envelope| envelope.usage)
            .unwrap_or_default()
            .snapshot()
    }
}

pub(super) fn token_count(value: Option<i64>) -> Option<u64> {
    value.and_then(|value| u64::try_from(value).ok())
}

pub(super) fn checked_token_sum(left: Option<i64>, right: Option<i64>) -> Option<i64> {
    left.filter(|n| *n >= 0)?
        .checked_add(right.filter(|n| *n >= 0)?)
}

pub(super) fn openai_usage(
    input: Option<i64>,
    output: Option<i64>,
    total: Option<i64>,
    cached: Option<i64>,
    miss: Option<i64>,
    reasoning: Option<i64>,
) -> ProviderTokenUsageV1 {
    let input_tokens = token_count(input);
    let prompt_cache_hit_tokens = token_count(cached);
    ProviderTokenUsageV1 {
        input_tokens,
        output_tokens: token_count(output),
        total_tokens: token_count(total),
        prompt_cache_hit_tokens,
        prompt_cache_miss_tokens: token_count(miss)
            .or_else(|| input_tokens?.checked_sub(prompt_cache_hit_tokens?)),
        reasoning_tokens: token_count(reasoning),
        ..Default::default()
    }
}
