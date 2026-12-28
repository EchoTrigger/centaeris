use super::*;
use std::future::Future;
use std::ops::ControlFlow;
use std::pin::Pin;
use std::sync::Arc;

/// A JSON document encoded once; clones share the same owned text allocation.
#[derive(Clone, PartialEq, Eq)]
pub struct EncodedJsonBody(Arc<String>);

impl EncodedJsonBody {
    pub fn as_str(&self) -> &str {
        self.0.as_str()
    }
}
impl std::fmt::Debug for EncodedJsonBody {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("EncodedJsonBody")
            .field("bytes", &self.0.len())
            .finish()
    }
}
impl From<String> for EncodedJsonBody {
    fn from(value: String) -> Self {
        Self(Arc::new(value))
    }
}
impl From<&str> for EncodedJsonBody {
    fn from(value: &str) -> Self {
        value.to_owned().into()
    }
}
impl std::ops::Deref for EncodedJsonBody {
    type Target = str;
    fn deref(&self) -> &str {
        self.as_str()
    }
}
impl AsRef<[u8]> for EncodedJsonBody {
    fn as_ref(&self) -> &[u8] {
        self.as_str().as_bytes()
    }
}

/// Transport failures retain their category before model-protocol interpretation.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum TransportError {
    #[error("{0}")]
    Timeout(String),
    #[error("{0}")]
    Connection(String),
    #[error("{0}")]
    Network(String),
    #[error("{0}")]
    Build(String),
    #[error("{0}")]
    InvalidResponse(String),
    #[error("response body exceeds {max_bytes} bytes")]
    ResponseTooLarge { max_bytes: usize },
    #[error("{0}")]
    StreamInterrupted(String),
}
impl TransportError {
    fn model_kind(&self) -> FailureKind {
        match self {
            Self::Timeout(_) => FailureKind::Timeout,
            Self::Build(_) => FailureKind::InvalidRequest,
            Self::InvalidResponse(_) | Self::ResponseTooLarge { .. } => {
                FailureKind::InvalidResponse
            }
            Self::StreamInterrupted(_) => FailureKind::ProviderResponseInterrupted,
            Self::Connection(_) | Self::Network(_) => FailureKind::Network,
        }
    }

    pub(super) fn into_model_error(self) -> Failure {
        if self.model_kind() == FailureKind::InvalidResponse {
            return Failure::invalid_response(self.to_string());
        }
        let not_sent = matches!(self, Self::Build(_) | Self::Connection(_));
        let mut error = Failure::new(
            self.model_kind(),
            self.to_string(),
            matches!(self, Self::Connection(_)),
        );
        if not_sent {
            error.delivery = Delivery::NotSent;
        }
        error
    }
}

#[derive(Clone, PartialEq, Eq)]
pub struct JsonHttpRequest {
    pub method: String,
    pub url: String,
    pub headers: HashMap<String, String>,
    /// Total timeout for JSON requests and response-header timeout for SSE requests.
    pub timeout_ms: u64,
    /// Maximum silence between raw network chunks after an SSE response is established.
    pub sse_idle_timeout_ms: u64,
    pub body_json: EncodedJsonBody,
}

impl std::fmt::Debug for JsonHttpRequest {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("JsonHttpRequest")
            .field("body_bytes", &self.body_json.len())
            .field("timeout_ms", &self.timeout_ms)
            .finish_non_exhaustive()
    }
}

impl std::fmt::Debug for JsonHttpResponse {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("JsonHttpResponse")
            .field("status_code", &self.status_code)
            .field("body_bytes", &self.body_json.len())
            .finish_non_exhaustive()
    }
}

struct RequestTimings {
    started: tokio::time::Instant,
    data: AttemptTimings,
}
impl RequestTimings {
    fn new(started: tokio::time::Instant) -> Self {
        Self {
            started,
            data: AttemptTimings {
                prepare_ms: elapsed_ms(started),
                ..Default::default()
            },
        }
    }
    fn record(
        &mut self,
        started: tokio::time::Instant,
        result: &Result<JsonHttpResponse, TransportError>,
    ) {
        let (status_code, error_kind, transport) = match result {
            Ok(response) => (Some(response.status_code), None, response.timings),
            Err(error) => (None, Some(error.model_kind()), None),
        };
        self.data.http = Some(HttpAttemptTimings {
            elapsed_ms: elapsed_ms(started),
            status_code,
            error_kind,
            transport,
        });
    }
    fn snapshot(&self) -> AttemptTimings {
        AttemptTimings {
            total_ms: elapsed_ms(self.started),
            ..self.data.clone()
        }
    }
}
fn elapsed_ms(started: tokio::time::Instant) -> u64 {
    started.elapsed().as_millis() as u64
}
pub(super) fn preparation_failure(mut error: Failure, started: tokio::time::Instant) -> Failure {
    let elapsed = elapsed_ms(started);
    error.delivery = Delivery::NotSent;
    error.request_timings = Some(Box::new(AttemptTimings {
        prepare_ms: elapsed,
        total_ms: elapsed,
        ..Default::default()
    }));
    error
}

#[derive(Clone, PartialEq, Eq)]
pub struct JsonHttpResponse {
    pub timings: Option<HttpTimings>,
    pub status_code: u16,
    pub headers: HashMap<String, String>,
    pub body_json: String,
}

pub type JsonHttpFuture<'a> =
    Pin<Box<dyn Future<Output = Result<JsonHttpResponse, TransportError>> + Send + 'a>>;

pub trait JsonHttpTransport: Send + Sync {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a>;

    /// Streams SSE frames until EOF or the callback returns `ControlFlow::Break(())`.
    /// A callback-directed stop completes the HTTP attempt with its observed response.
    fn execute_sse<'a>(
        &'a self,
        request: &'a JsonHttpRequest,
        _on_data: &'a mut (dyn FnMut(String) -> ControlFlow<()> + Send),
    ) -> JsonHttpFuture<'a> {
        self.execute_json(request)
    }
}

pub(super) async fn execute_json_model_response_once<T, F>(
    transport: &T,
    request: &JsonHttpRequest,
    started: tokio::time::Instant,
    parse_response: F,
) -> Result<Response, Failure>
where
    T: JsonHttpTransport,
    F: FnOnce(JsonHttpResponse) -> Result<Response, Failure>,
{
    let mut clock = RequestTimings::new(started);
    let attempt_started = tokio::time::Instant::now();
    let result = transport.execute_json(request).await;
    clock.record(attempt_started, &result);
    let result = result
        .map_err(TransportError::into_model_error)
        .and_then(|response| {
            if response.status_code >= 400 {
                let status = response.status_code;
                let headers = response.headers.clone();
                parse_response(response).map_err(|error| error.with_http_response(status, &headers))
            } else {
                parse_response(response)
            }
        });
    match result {
        Ok(mut response) => {
            response.provider_attempts = 1;
            response.request_timings = Some(clock.snapshot());
            Ok(response)
        }
        Err(error) => Err(error
            .with_provider_attempts(1)
            .with_request_timings(clock.snapshot())),
    }
}

#[derive(Debug)]
pub(super) struct AttemptedHttpResponse {
    pub(super) response: JsonHttpResponse,
    pub(super) attempts: u32,
    pub(super) request_timings: AttemptTimings,
}

#[derive(Debug, Clone, Default)]
pub(super) struct SseAttemptProgress {
    pub(super) terminal: bool,
    pub(super) terminal_error: Option<Failure>,
    pub(super) stop_after_frame: bool,
    pub(super) await_terminal_usage: bool,
}

// A provider can keep sending comments after Chat finishes. An ordinary idle timeout
// would reset on every comment, delaying an otherwise complete answer indefinitely.
const FINAL_USAGE_GRACE: std::time::Duration = std::time::Duration::from_secs(1);

pub(super) async fn execute_sse_once<T: JsonHttpTransport>(
    transport: &T,
    request: &JsonHttpRequest,
    started: tokio::time::Instant,
    on_data: &mut (dyn FnMut(String) -> SseAttemptProgress + Send),
) -> Result<AttemptedHttpResponse, Failure> {
    let mut clock = RequestTimings::new(started);
    let mut terminal = false;
    let mut terminal_error = None;
    let mut await_terminal_usage = false;
    let attempt_started = tokio::time::Instant::now();
    let (notify, finishing) = tokio::sync::oneshot::channel();
    let mut notify = Some(notify);
    let mut deadline = None;
    let mut consume = |chunk| {
        if deadline.is_some_and(|at| tokio::time::Instant::now() >= at) {
            return ControlFlow::Break(());
        }
        if terminal_error.is_some() && !await_terminal_usage {
            return ControlFlow::Break(());
        }
        let progress = on_data(chunk);
        if progress.terminal {
            terminal = true;
            if terminal_error.is_none() {
                terminal_error = progress.terminal_error;
            }
            await_terminal_usage = progress.await_terminal_usage;
            if await_terminal_usage {
                if let Some(notify) = notify.take() {
                    let at = tokio::time::Instant::now() + FINAL_USAGE_GRACE;
                    deadline = Some(at);
                    let _ = notify.send(at);
                }
            }
        }
        if progress.stop_after_frame {
            ControlFlow::Break(())
        } else {
            ControlFlow::Continue(())
        }
    };
    let result = {
        let mut exchange = transport.execute_sse(request, &mut consume);
        tokio::select! {
            response = &mut exchange => response,
            Ok(at) = finishing => {
                tokio::time::timeout_at(at, exchange).await.unwrap_or_else(|_| Ok(completed_stream()))
            }
        }
    };
    clock.record(attempt_started, &result);
    let fail = |error: Failure| {
        error
            .with_provider_attempts(1)
            .with_request_timings(clock.snapshot())
    };
    if let Some(error) = terminal_error {
        return Err(fail(error));
    }
    let response = match result {
        Ok(response) if response.status_code < 400 && !terminal => {
            return Err(fail(
                TransportError::StreamInterrupted(
                    "SSE stream ended before a terminal response event".to_string(),
                )
                .into_model_error(),
            ));
        }
        Ok(response) => response,
        // A completed stream may lose the connection while waiting for trailing usage.
        Err(
            TransportError::StreamInterrupted(_)
            | TransportError::Network(_)
            | TransportError::Timeout(_),
        ) if terminal => completed_stream(),
        Err(error) => return Err(fail(error.into_model_error())),
    };
    Ok(AttemptedHttpResponse {
        response,
        attempts: 1,
        request_timings: clock.snapshot(),
    })
}

fn completed_stream() -> JsonHttpResponse {
    JsonHttpResponse {
        timings: None,
        status_code: 200,
        headers: HashMap::new(),
        body_json: String::new(),
    }
}

#[cfg(test)]
mod tests;
