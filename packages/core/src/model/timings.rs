use std::collections::HashMap;

use super::ModelClientErrorKind;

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
    pub error_kind: Option<ModelClientErrorKind>,
    pub transport: Option<HttpTimings>,
}

/// The model-client call boundary, including preparation, all attempts and retry waits.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ModelRequestTimings {
    pub prepare_ms: u64,
    pub retry_wait_ms: u64,
    pub total_ms: u64,
    pub attempts: Vec<HttpAttemptTimings>,
}

/// Convert server retry advice to a deadline once, without sharing cooldown across requests.
#[derive(Debug, Clone, Copy)]
pub struct RetryAfter(Option<tokio::time::Instant>);
impl RetryAfter {
    pub fn parse(value: &str) -> Option<Self> {
        let value = value.trim();
        let delay = if !value.is_empty() && value.bytes().all(|byte| byte.is_ascii_digit()) {
            std::time::Duration::from_secs(value.parse().unwrap_or(u64::MAX))
        } else {
            httpdate::parse_http_date(value)
                .ok()?
                .duration_since(std::time::SystemTime::now())
                .unwrap_or_default()
        };
        Some(Self(tokio::time::Instant::now().checked_add(delay)))
    }
    pub fn from_headers(headers: &HashMap<String, String>) -> Option<Self> {
        let value = headers
            .iter()
            .find(|(name, _)| name.eq_ignore_ascii_case("retry-after"))?
            .1;
        Self::parse(value)
    }
    /// A valid delay beyond the clock range cannot fit a finite retry budget.
    pub fn deadline(self) -> Option<tokio::time::Instant> {
        self.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test(start_paused = true)]
    async fn retry_after_uses_the_original_deadline() {
        let advice = RetryAfter::parse("5").unwrap();
        tokio::time::advance(std::time::Duration::from_secs(3)).await;
        let started = tokio::time::Instant::now();
        tokio::time::sleep_until(advice.deadline().unwrap()).await;
        assert!(RetryAfter::parse("18446744073709551616")
            .unwrap()
            .deadline()
            .is_none());
        assert_eq!(started.elapsed(), std::time::Duration::from_secs(2));
    }
}
