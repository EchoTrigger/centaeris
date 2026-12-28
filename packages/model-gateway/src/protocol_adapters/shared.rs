use super::*;

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(super) struct OpenAiTokenDetails {
    pub(super) cached_tokens: Option<i64>,
    pub(super) cache_write_tokens: Option<i64>,
    pub(super) reasoning_tokens: Option<i64>,
}

impl OpenAiTokenDetails {
    pub(super) fn merge(current: &mut Option<Self>, update: Option<Self>) {
        if let Some(update) = update {
            let current = current.get_or_insert_default();
            current.cached_tokens = update.cached_tokens.or(current.cached_tokens);
            current.cache_write_tokens = update.cache_write_tokens.or(current.cache_write_tokens);
            current.reasoning_tokens = update.reasoning_tokens.or(current.reasoning_tokens);
        }
    }
}

pub(super) fn parse_sse_json_frame(
    wire_api: &str,
    frame: &str,
    attempt: u32,
) -> Result<Value, Failure> {
    serde_json::from_str(frame).map_err(|error| Failure {
        delivery: Delivery::Unknown,
        request_timings: None,
        retry_after: None,
        kind: FailureKind::InvalidResponse,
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

pub(super) fn valid_response_id(id: &str) -> bool {
    !id.is_empty() && id.trim() == id
}

/// Bind output and usage to the first response ID on this attempt. Some stream protocols
/// send the ID only on the first frame.
pub(super) fn matches_stream_id(current: &mut Option<String>, id: Option<&Value>) -> bool {
    let Some(id) = id else {
        return true;
    };
    let Some(id) = id.as_str().filter(|id| valid_response_id(id)) else {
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

// Keep independent counts when an HTTP error repeats a field. Going through
// Value first would silently take the last (possibly contradictory) number.
struct ErrorCounts(Value);

impl<'de> Deserialize<'de> for ErrorCounts {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Counts;
        impl<'de> serde::de::Visitor<'de> for Counts {
            type Value = ErrorCounts;
            fn expecting(&self, fmt: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                fmt.write_str("a usage object")
            }
            fn visit_map<A: serde::de::MapAccess<'de>>(
                self,
                mut map: A,
            ) -> Result<Self::Value, A::Error> {
                #[derive(Deserialize)]
                #[serde(untagged)]
                enum Details {
                    Counts(ErrorCounts),
                    Other(serde::de::IgnoredAny),
                }
                let mut fields = serde_json::Map::new();
                while let Some(key) = map.next_key::<String>()? {
                    let value = match key.as_str() {
                        "input_tokens_details" | "prompt_tokens_details" => {
                            match map.next_value::<Details>()? {
                                Details::Counts(counts) => counts.0,
                                Details::Other(_) => Value::Null,
                            }
                        }
                        _ => map.next_value::<Value>()?,
                    };
                    if let Some(prior) = fields.get_mut(&key) {
                        *prior = Value::Null;
                    } else {
                        fields.insert(key, value);
                    }
                }
                Ok(ErrorCounts(Value::Object(fields)))
            }
        }
        deserializer.deserialize_map(Counts)
    }
}

// Two locations in one error describe the same attempt, not successive updates.
fn reconcile_counts(counts: &mut Value, other: Value) {
    if let (Some(fields), Value::Object(extra)) = (counts.as_object_mut(), other) {
        for (key, value) in extra {
            if let Some(prior) = fields.get_mut(&key) {
                if key.ends_with("_tokens_details") && prior.is_object() && value.is_object() {
                    reconcile_counts(prior, value);
                } else if prior != &value {
                    *prior = Value::Null;
                }
            } else {
                fields.insert(key, value);
            }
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
    fn snapshot(&self) -> TokenUsage;

    /// Returns whether this frame itself carried complete counts.
    fn observe(
        &mut self,
        value: Option<&Value>,
        frame: UsageFrame,
        sink: &mut (dyn FnMut(StreamEvent) + Send),
    ) -> bool {
        let Some(update) = value.and_then(Self::decode_counts) else {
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
        sink(StreamEvent::Usage {
            usage: self.snapshot(),
        });
        complete
    }

    // A malformed counter does not invalidate the independent fields on a receipt.
    fn decode_counts(raw: &Value) -> Option<Self> {
        let object = raw.as_object()?;
        if let Ok(usage) = Self::deserialize(raw) {
            return Some(usage);
        }
        let mut fields = object.clone();
        fields.retain(|name, value| {
            if name.ends_with("_tokens_details") {
                if let Some(details) = value.as_object_mut() {
                    details.retain(|_, count| count.is_i64());
                    return true;
                }
                return false;
            }
            // Messages distinguishes a malformed cache count from an omitted one.
            matches!(
                name.as_str(),
                "cache_creation_input_tokens" | "cache_read_input_tokens"
            ) || value.is_i64()
        });
        Self::deserialize(Value::Object(fields)).ok()
    }

    fn from_error_body(body: &str) -> TokenUsage {
        #[derive(Deserialize)]
        struct Envelope {
            usage: Option<ErrorCounts>,
            error: Option<Detail>,
        }
        #[derive(Deserialize)]
        #[serde(untagged)]
        enum Detail {
            WithUsage { usage: ErrorCounts },
            Other(serde::de::IgnoredAny),
        }

        let Ok(envelope) = serde_json::from_str::<Envelope>(body) else {
            return Default::default();
        };
        let mut counts = envelope
            .usage
            .map(|u| u.0)
            .unwrap_or_else(|| Value::Object(Default::default()));
        if let Some(Detail::WithUsage { usage: inner }) = envelope.error {
            reconcile_counts(&mut counts, inner.0);
        }
        Self::decode_counts(&counts).unwrap_or_default().snapshot()
    }
}

/// A quota or unrecognised rejection is not evidence of a temporary rate limit.
/// Explicit usage fields prevent a replay even when their counts cannot be decoded.
pub(super) fn is_unmetered_rate_limit(status: u16, body: &str) -> bool {
    if status != 429 {
        return false;
    }
    if body.trim().is_empty() {
        return true;
    }
    #[derive(Deserialize)]
    struct Rejection {
        code: Option<String>,
        #[serde(rename = "type")]
        kind: Option<String>,
        usage: Option<Value>,
    }
    #[derive(Deserialize)]
    struct Envelope {
        error: Option<Rejection>,
        code: Option<String>,
        #[serde(rename = "type")]
        kind: Option<String>,
        usage: Option<Value>,
    }
    let Ok(envelope) = serde_json::from_str::<Envelope>(body) else {
        return false;
    };
    let unmetered = |usage: Option<Value>| {
        usage.is_none_or(|usage| usage.as_object().is_some_and(|fields| fields.is_empty()))
    };
    let limited = |code: Option<String>| {
        matches!(
            code.as_deref(),
            None | Some("rate_limit_exceeded" | "rate_limit_error")
        )
    };
    unmetered(envelope.usage)
        && limited(envelope.code)
        && (envelope.kind.as_deref() == Some("error") || limited(envelope.kind))
        && envelope.error.is_none_or(|error| {
            unmetered(error.usage) && limited(error.code) && limited(error.kind)
        })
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
    write: Option<i64>,
    reasoning: Option<i64>,
) -> TokenUsage {
    let input_tokens = token_count(input);
    let prompt_cache_hit_tokens = token_count(cached);
    TokenUsage {
        input_tokens,
        output_tokens: token_count(output),
        total_tokens: token_count(total),
        prompt_cache_hit_tokens,
        prompt_cache_miss_tokens: token_count(miss)
            .or_else(|| input_tokens?.checked_sub(prompt_cache_hit_tokens?)),
        // Writes are a subset of misses, already included in the input count.
        cache_creation_input_tokens: token_count(write),
        reasoning_tokens: token_count(reasoning),
    }
}

pub(super) fn invalid_request(message: String) -> Failure {
    Failure::new(FailureKind::InvalidRequest, message, false)
}
