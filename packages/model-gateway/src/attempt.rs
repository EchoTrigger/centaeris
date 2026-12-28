use super::*;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ToolCall {
    pub id: String,
    pub name: String,
    pub args_json: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Generation {
    pub content: String,
    pub tool_calls: Vec<ToolCall>,
    pub reasoning_content: Option<String>,
    /// Provider-specific continuation state, separate from display reasoning. It may
    /// contain the exact signed blocks needed for a multi-step tool call.
    pub continuation_reasoning_content: Option<String>,
    pub usage: TokenUsage,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct TokenUsage {
    pub input_tokens: Option<u64>,
    pub output_tokens: Option<u64>,
    pub total_tokens: Option<u64>,
    pub prompt_cache_hit_tokens: Option<u64>,
    pub prompt_cache_miss_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cache_creation_input_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reasoning_tokens: Option<u64>,
}

impl TokenUsage {
    pub fn has_values(&self) -> bool {
        self.input_tokens.is_some()
            || self.output_tokens.is_some()
            || self.total_tokens.is_some()
            || self.prompt_cache_hit_tokens.is_some()
            || self.prompt_cache_miss_tokens.is_some()
            || self.cache_creation_input_tokens.is_some()
            || self.reasoning_tokens.is_some()
    }

    pub fn is_complete(&self) -> bool {
        self.input_tokens.is_some() && self.output_tokens.is_some() && self.total_tokens.is_some()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Progress {
    ProviderWaiting,
    Thinking,
}

#[derive(Debug, Clone)]
pub struct Response {
    pub finish_reason: Option<String>,
    /// Provider item identifiers keyed by the stable tool call ID.
    pub provider_item_ids: HashMap<String, String>,
    pub request_timings: Option<super::AttemptTimings>,
    pub generate_result: Generation,
    pub provider_request_id: Option<String>,
    /// Provider-supplied latency, distinct from locally observed request timing.
    pub provider_latency_ms: Option<u64>,
    pub provider_attempts: u32,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TruncatedToolCall {
    pub call_id: Option<String>,
    pub tool_name: Option<String>,
    pub args_bytes: usize,
    pub args_sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StreamEvent {
    /// Cumulative evidence for cancellation. Only the terminal result commits normal usage.
    Usage {
        usage: TokenUsage,
    },
    /// Full display snapshot for the current provider attempt; empty resets an attempt.
    Reasoning {
        text: String,
    },
    Token {
        content: String,
    },
    ReplaceContent {
        content: String,
    },
    Status {
        message: Option<String>,
        process_state: Progress,
    },
    ToolCallPreparing {
        name: String,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum FailureKind {
    Timeout,
    AuthFailed,
    ProviderBusyOrRateLimited,
    ProviderUnavailable,
    ProviderResponseInterrupted,
    OutputTokenLimit,
    LengthStop,
    ContextOverflow,
    IncompleteResponse,
    EmptyFinalResponse,
    InvalidResponse,
    ModelUnavailable,
    InvalidRequest,
    Network,
    Provider,
    Cancelled,
    Unknown,
}

impl FailureKind {
    pub fn is_output_token_limit(self) -> bool {
        matches!(self, Self::OutputTokenLimit | Self::LengthStop)
    }
}

/// Evidence about delivery of a failed generation. A generic transport
/// error or server failure cannot establish that generation never began.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Delivery {
    NotSent,
    Rejected,
    Unknown,
}

#[derive(Debug, Clone)]
pub struct Failure {
    pub delivery: Delivery,
    pub request_timings: Option<Box<super::AttemptTimings>>,
    pub retry_after: Option<Box<str>>,
    pub kind: FailureKind,
    pub message: String,
    pub retryable: bool,
    pub provider_code: Option<String>,
    pub provider_attempts: u32,
    pub truncated_tool_calls: Box<[TruncatedToolCall]>,
    /// Visible text received before an output limit ended the response.
    pub partial_content: Box<str>,
    /// Provider-reported usage from this failed request, when available.
    pub usage: Option<Box<TokenUsage>>,
}

impl Failure {
    pub fn new(kind: FailureKind, message: impl Into<String>, retryable: bool) -> Self {
        Self {
            delivery: Delivery::Unknown,
            kind,
            message: message.into(),
            retryable,
            provider_code: None,
            retry_after: None,
            request_timings: None,
            provider_attempts: 0,
            usage: None,
            truncated_tool_calls: Box::default(),
            partial_content: Box::default(),
        }
    }

    /// Builds the failure for a provider's normal finish with no answer or tool call.
    pub fn empty_final_response() -> Self {
        let mut error = Self::new(
            FailureKind::EmptyFinalResponse,
            "the model finished without an answer or tool call",
            false,
        );
        error.provider_code = Some("empty_final_response".into());
        error
    }

    /// Builds the failure for a malformed model protocol response.
    pub fn invalid_response(message: impl Into<String>) -> Self {
        let mut error = Self::new(FailureKind::InvalidResponse, message, false);
        error.provider_code = Some("provider_response_invalid".into());
        error
    }

    /// A structured provider rejection of the request's context.
    pub(super) fn context_overflow(message: impl Into<String>) -> Self {
        let mut error = Self::new(FailureKind::ContextOverflow, message, false);
        error.provider_code = Some("context_length_exceeded".into());
        error
    }

    pub(super) fn with_http_response(
        mut self,
        status: u16,
        headers: &HashMap<String, String>,
    ) -> Self {
        if status == 429 && self.kind == FailureKind::ProviderBusyOrRateLimited {
            self.delivery = Delivery::Rejected;
            self.retry_after = headers
                .iter()
                .find(|(key, _)| key.eq_ignore_ascii_case("retry-after"))
                .map(|(_, value)| value.as_str().into());
        }
        self.retryable =
            self.retryable && self.delivery == Delivery::Rejected && self.usage.is_none();
        self
    }

    pub fn with_request_timings(mut self, timings: super::AttemptTimings) -> Self {
        self.request_timings = Some(Box::new(timings));
        self
    }

    pub fn with_provider_attempts(mut self, provider_attempts: u32) -> Self {
        self.provider_attempts = provider_attempts;
        self
    }

    pub(super) fn with_usage(mut self, usage: TokenUsage) -> Self {
        if usage.has_values() {
            self.usage = Some(Box::new(usage));
        }
        self
    }

    pub fn with_truncated_tool_calls(mut self, tool_calls: Vec<TruncatedToolCall>) -> Self {
        self.truncated_tool_calls = tool_calls.into_boxed_slice();
        self
    }

    pub fn with_partial_content(mut self, content: String) -> Self {
        self.partial_content = content.into_boxed_str();
        self
    }
}

/// Local transport observations for one completed HTTP attempt. All values are elapsed milliseconds.
/// First event means a complete SSE data/comment event, not a semantic model token.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct HttpTimings {
    pub headers_wait_ms: u64,
    pub first_event_ms: Option<u64>,
    pub response_body_ms: u64,
    pub total_ms: u64,
}

/// One transport invocation, including failed invocations that received no HTTP status.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HttpAttemptTimings {
    pub elapsed_ms: u64,
    pub status_code: Option<u16>,
    pub error_kind: Option<FailureKind>,
    pub transport: Option<HttpTimings>,
}

/// One generation attempt, with preparation and the optional HTTP exchange.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AttemptTimings {
    pub prepare_ms: u64,
    pub total_ms: u64,
    pub http: Option<HttpAttemptTimings>,
}
