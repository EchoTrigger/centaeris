//! Hosted HTTP transport. Domain validation stays in the protocol modules.
use super::*;
use axum::extract::State;

use axum::routing::{any, MethodFilter, MethodRouter};
use axum::Router;

pub(crate) mod agent_runs;
mod catalogs;
pub(crate) mod environment_maintenance;
mod environment_provision;
mod environment_retirement;
mod material_rerank;
mod model_discovery;
mod session_subagents;
mod sessions;

type Operation = fn(HttpServerState, Request<Bytes>) -> Result<Response<Body>, String>;

pub(super) fn router(state: HttpServerState) -> Router {
    let transcript_stream_slots = Arc::new(tokio::sync::Semaphore::new(
        transcript_protocol::content_stream::CONTENT_BUFFER_UNITS,
    ));
    Router::new()
        .route(
            "/internal/environments/observe",
            on_blocking(MethodFilter::POST, environment_provision::observe),
        )
        .route(
            "/internal/environments/provision",
            on_blocking(MethodFilter::POST, environment_provision::provision),
        )
        .route(
            "/internal/environments/maintenance/filesystem",
            on_blocking(MethodFilter::POST, environment_maintenance::filesystem),
        )
        .route(
            "/internal/environments/maintenance/task",
            on_blocking(MethodFilter::POST, environment_maintenance::task),
        )
        .route(
            "/internal/environments/retire",
            on_blocking(MethodFilter::POST, environment_retirement::retire),
        )
        .route(
            "/agent-runs/step",
            on_blocking(MethodFilter::POST, agent_runs::step),
        )
        .route(
            "/agent-runs/control",
            on_blocking(MethodFilter::POST, agent_runs::advance_control),
        )
        .route(
            "/agent-runs/cancel",
            on_blocking(MethodFilter::POST, agent_runs::cancel),
        )
        .route(
            "/internal/agent-runs/question-response",
            on_blocking(MethodFilter::POST, agent_runs::question_response),
        )
        .route(
            "/internal/agent-runs/supplement",
            on_blocking(MethodFilter::POST, agent_runs::supplement),
        )
        .route(
            "/agent-runs/finalize",
            on_blocking(MethodFilter::POST, agent_runs::finalization::advance),
        )
        .route(
            "/agent-runs/teardown",
            on_blocking(MethodFilter::POST, agent_runs::teardown),
        )
        .route(
            "/internal/agent-runs/cleanup-receipt",
            on_blocking(MethodFilter::POST, agent_runs::cleanup_receipt),
        )
        .route(
            "/internal/agent-runs/api-run-purge",
            on_blocking(MethodFilter::POST, agent_runs::agent_run_api_purge),
        )
        .route(
            "/internal/sessions/purge",
            on_blocking(MethodFilter::POST, sessions::purge),
        )
        .route(
            "/internal/sessions/subagents",
            on_blocking(MethodFilter::POST, session_subagents::list),
        )
        .route(
            "/internal/sessions/subagent",
            on_blocking(MethodFilter::POST, session_subagents::detail),
        )
        .route(
            "/internal/material-rerank/prepare",
            any(fallback).on(MethodFilter::POST, material_rerank::prepare),
        )
        .route(
            "/internal/material-rerank",
            any(fallback).on(MethodFilter::POST, material_rerank::dispatch),
        )
        .route(
            "/internal/model-discovery",
            any(fallback).on(MethodFilter::POST, model_discovery::discover),
        )
        .route(
            "/internal/model-catalog",
            on_blocking(MethodFilter::GET, catalogs::model_catalog),
        )
        .route(
            "/internal/execution-profile",
            on_blocking(MethodFilter::GET, catalogs::execution_profile),
        )
        .route(
            "/internal/host-event-input",
            on_blocking(MethodFilter::POST, catalogs::host_event_input),
        )
        .route(
            "/internal/plugins/inspect",
            on_blocking(MethodFilter::POST, catalogs::plugin_inspect),
        )
        .route(
            "/skills/catalog",
            on_blocking(MethodFilter::POST, catalogs::skills_catalog),
        )
        .route(
            "/skills/detail",
            on_blocking(MethodFilter::POST, catalogs::skill_detail),
        )
        .route(
            "/mcp/catalog",
            on_blocking(MethodFilter::POST, catalogs::mcp_catalog),
        )
        .route(
            "/hooks/catalog",
            on_blocking(MethodFilter::POST, catalogs::hooks_catalog),
        )
        .route(
            "/internal/workspace-snapshots/roots",
            post_job(postgres_store::workspace_snapshot_roots::resolve),
        )
        .route("/internal/jobs/schedule", post_job(job_protocol::schedule))
        .route("/internal/jobs/claim", post_job(job_protocol::claim))
        .route(
            "/internal/jobs/control/ready",
            post_job(job_protocol::control_ready),
        )
        .route(
            "/internal/jobs/control/claim",
            post_job(job_protocol::control_claim),
        )
        .route(
            "/internal/jobs/control/start",
            post_job(job_protocol::control_start),
        )
        .route(
            "/internal/jobs/control/retry-workspace-preservation",
            post_job(job_protocol::retry_workspace_preservation),
        )
        .route("/internal/jobs/wait", post_job(job_protocol::wait))
        .route("/internal/jobs/start", post_job(job_protocol::start))
        .route(
            "/internal/jobs/heartbeat",
            post_job(job_protocol::heartbeat),
        )
        .route("/internal/jobs/yield", post_job(job_protocol::yield_job))
        .route("/internal/jobs/complete", post_job(job_protocol::complete))
        .route("/internal/jobs/fail", post_job(job_protocol::fail))
        .route(
            "/internal/jobs/reconcile",
            post_job(job_protocol::reconcile),
        )
        .route(
            "/internal/job-outbox/pending",
            post_job(job_protocol::pending_outbox),
        )
        .route(
            "/internal/job-outbox/published",
            post_job(job_protocol::publish_outbox),
        )
        .route(
            "/internal/job-outbox/wake-waiter",
            post_job(job_protocol::wake_waiter),
        )
        .route(
            "/internal/job-outbox/reconcile-waiters",
            post_job(job_protocol::reconcile_waiters),
        )
        .route(
            "/internal/jobs/{*job_id}",
            on_blocking(MethodFilter::GET, |state, request| {
                job_response(job_protocol::get_job(
                    target(&request),
                    state.job_store.as_ref(),
                ))
            }),
        )
        .route(
            "/internal/transcript/page",
            post_transcript_read(transcript_protocol::ReadOperation::Page),
        )
        .route(
            "/internal/transcript/patches",
            post_transcript_read(transcript_protocol::ReadOperation::Patches),
        )
        .route(
            "/internal/transcript/content",
            post_transcript(transcript_protocol::content),
        )
        .route(
            "/internal/transcript/content-stream",
            any(fallback).on(MethodFilter::POST, move |state, request| {
                dispatch_transcript_content_stream(state, request, transcript_stream_slots.clone())
            }),
        )
        .fallback(fallback)
        .with_state(state)
}

// One adapter for synchronous domain operations. axum owns path/method routing;
// any(fallback) retains the existing 404 response without synthesizing Allow.
fn on_blocking<F>(method: MethodFilter, operation: F) -> MethodRouter<HttpServerState>
where
    F: FnOnce(HttpServerState, Request<Bytes>) -> Result<Response<Body>, String>
        + Clone
        + Send
        + Sync
        + 'static,
{
    any(fallback).on(method, move |state, request| {
        dispatch(state, request, Some(operation.clone()))
    })
}

fn post_job(
    operation: fn(&[u8], &PostgresRuntimeStore) -> job_protocol::ProtocolResult,
) -> MethodRouter<HttpServerState> {
    on_blocking(MethodFilter::POST, move |state, request| {
        job_response(operation(request.body(), state.job_store.as_ref()))
    })
}

fn post_transcript(
    operation: impl Fn(&[u8], &PostgresRuntimeStore) -> Result<(u16, Vec<u8>), String>
        + Clone
        + Send
        + Sync
        + 'static,
) -> MethodRouter<HttpServerState> {
    on_blocking(MethodFilter::POST, move |state, request| {
        operation(request.body(), state.job_store.as_ref())
            .map(|(status, body)| http_response(status, "application/json", body))
    })
}

async fn fallback(state: State<HttpServerState>, request: Request<Body>) -> Response<Body> {
    dispatch(state, request, None::<Operation>).await
}

async fn dispatch<F>(
    state: State<HttpServerState>,
    request: Request<Body>,
    operation: Option<F>,
) -> Response<Body>
where
    F: FnOnce(HttpServerState, Request<Bytes>) -> Result<Response<Body>, String> + Send + 'static,
{
    dispatch_http_operation(state, request, move |state, request| {
        let path = request.uri().path();
        let job_scope =
            path.starts_with("/internal/jobs") || path.starts_with("/internal/job-outbox");
        // axum ignores query strings and implicitly accepts HEAD on GET. This API
        // has always matched the complete target and rejected HEAD operations.
        let supported = operation.is_some()
            && request.method() != "HEAD"
            && (request.uri().query().is_none()
                || (request.method() == "GET" && path.starts_with("/internal/jobs/")));
        if !job_scope && !supported {
            return Ok(http_response(404, "text/plain", b"not_found".to_vec()));
        }
        if let Some(response) = authorize_internal_request(&request, job_scope)? {
            return Ok(response);
        }
        if supported {
            return operation.expect("supported route")(state, request);
        }
        // GET also reads identities that coincide with POST paths, and the empty
        // suffix must reach the existing ID validator rather than a new 404.
        if request.method() == "GET" && path.starts_with("/internal/jobs/") {
            return job_response(job_protocol::get_job(
                target(&request),
                state.job_store.as_ref(),
            ));
        }
        json_error_response(404, "job_protocol_not_found")
    })
    .await
}

fn authorize_internal_request(
    request: &Request<Bytes>,
    require_nonempty: bool,
) -> Result<Option<Response<Body>>, String> {
    let token = match env::var("INTERNAL_API_TOKEN") {
        Ok(token) if !require_nonempty || !token.is_empty() => token,
        _ if require_nonempty => {
            return json_error_response(500, "internal_token_unavailable").map(Some)
        }
        _ => return Err("INTERNAL_API_TOKEN is required".to_string()),
    };
    if request
        .headers()
        .get("x-internal-token")
        .and_then(|value| value.to_str().ok())
        != Some(token.as_str())
    {
        return json_error_response(401, "unauthorized").map(Some);
    }
    Ok(None)
}

fn target(request: &Request<Bytes>) -> &str {
    request
        .uri()
        .path_and_query()
        .map_or(request.uri().path(), |value| value.as_str())
}

fn job_response(result: job_protocol::ProtocolResult) -> Result<Response<Body>, String> {
    match result {
        Ok(value) => Ok(http_response(
            200,
            "application/json",
            value.to_string().into_bytes(),
        )),
        Err((status, error)) => json_error_response(status, error),
    }
}

pub(super) async fn dispatch_http_operation<F>(
    State(state): State<HttpServerState>,
    request: Request<Body>,
    operation: F,
) -> Response<Body>
where
    F: FnOnce(HttpServerState, Request<Bytes>) -> Result<Response<Body>, String> + Send + 'static,
{
    let prepared = match prepare_http_operation(State(state), request, None).await {
        Ok(prepared) => prepared,
        Err(response) => return response,
    };
    let PreparedHttpOperation {
        state,
        request,
        deadline,
        lane,
        observed_request,
    } = prepared;
    let task = tokio::task::spawn_blocking(move || {
        let _context = observations::Context::enter(request.body());
        let _observed_request = observed_request;
        let _deadline = postgres_store::RequestDeadline::enter(deadline);
        if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
            return Ok(bounded_json_error_response(
                504,
                "request_deadline_exceeded",
            ));
        }
        let mut state = state;
        if lane.cleanup {
            state.job_store = Arc::new(state.job_store.cleanup_view());
        } else if lane.control {
            state.job_store = Arc::new(state.job_store.execution_control_view());
        }
        operation(state, request)
    });
    let result = if let Some(deadline) = deadline {
        match tokio::time::timeout_at(deadline.into(), task).await {
            Ok(result) => result,
            // Dropping a JoinHandle does not stop blocking work. The closure owns
            // blocking operation until it exits; timeout does not imply that an
            // uncertain write was rolled back.
            Err(_) => {
                return bounded_json_error_response(504, "request_deadline_exceeded");
            }
        }
    } else {
        task.await
    };
    if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
        return bounded_json_error_response(504, "request_deadline_exceeded");
    }
    match result {
        Ok(Ok(response)) => response,
        Ok(Err(error)) => {
            eprintln!("runtime request failed: {error}");
            bounded_json_error_response(500, "internal_error")
        }
        Err(error) => {
            eprintln!("runtime request task failed: {error}");
            bounded_json_error_response(500, "internal_error")
        }
    }
}

struct PreparedHttpOperation {
    state: HttpServerState,
    request: Request<Bytes>,
    deadline: Option<Instant>,
    lane: request_policy::RequestLane,
    observed_request: Option<observations::Request>,
}

async fn prepare_http_operation(
    State(state): State<HttpServerState>,
    request: Request<Body>,
    maximum_duration: Option<Duration>,
) -> Result<PreparedHttpOperation, Response<Body>> {
    let observed_route = observations::route(request.uri().path());
    let observed_lane =
        if request.method().as_str() == "POST" && request.uri().path() == "/internal/jobs/wait" {
            2
        } else {
            0
        };
    let admission_started = Instant::now();
    let lane = state
        .request_policy
        .lane(request.method().as_str(), request.uri().path());
    let observed_lane = if lane.control { 1 } else { observed_lane };
    let duration = match (lane.deadline, maximum_duration) {
        (Some(lane), Some(maximum)) => Some(lane.min(maximum)),
        (lane, maximum) => lane.or(maximum),
    };
    let deadline = duration.map(|duration| Instant::now() + duration);
    let observed_request =
        observations::Request::admitted(observed_route, observed_lane, admission_started);
    let read = read_axum_request(request);
    let read_result = if let Some(deadline) = deadline {
        match tokio::time::timeout_at(deadline.into(), read).await {
            Ok(result) => result,
            Err(_) => {
                return Err(bounded_json_error_response(408, "request_body_timeout"));
            }
        }
    } else {
        read.await
    };
    let request = match read_result {
        Ok(request) => request,
        Err(response) => return Err(response),
    };
    Ok(PreparedHttpOperation {
        state,
        request,
        deadline,
        lane,
        observed_request,
    })
}

fn post_transcript_read(
    operation: transcript_protocol::ReadOperation,
) -> MethodRouter<HttpServerState> {
    any(fallback).on(MethodFilter::POST, move |state, request| {
        dispatch_transcript_read(state, request, operation)
    })
}

async fn dispatch_transcript_read(
    state: State<HttpServerState>,
    request: Request<Body>,
    operation: transcript_protocol::ReadOperation,
) -> Response<Body> {
    let PreparedHttpOperation {
        state,
        request,
        deadline,
        observed_request: _observed_request,
        ..
    } = match prepare_transcript_read(state, request).await {
        Ok(prepared) => prepared,
        Err(response) => return response,
    };
    match operation
        .read(request.into_body(), state.job_store, deadline)
        .await
    {
        Ok((status, body)) => http_response(status, "application/json", body),
        Err(error) if error == transcript_protocol::REQUEST_DEADLINE_EXCEEDED => {
            bounded_json_error_response(504, "request_deadline_exceeded")
        }
        Err(error) => {
            eprintln!("runtime request failed: {error}");
            bounded_json_error_response(500, "internal_error")
        }
    }
}

async fn dispatch_transcript_content_stream(
    state: State<HttpServerState>,
    request: Request<Body>,
    slots: Arc<tokio::sync::Semaphore>,
) -> Response<Body> {
    use transcript_protocol::content_stream::{self, MAX_READ_TIMEOUT};
    let read_timeout = state
        .request_policy
        .lane(request.method().as_str(), request.uri().path())
        .deadline
        .unwrap_or(MAX_READ_TIMEOUT)
        .min(MAX_READ_TIMEOUT);
    match prepare_transcript_read(state, request).await {
        Ok(prepared) => content_stream::response(
            prepared.request.body(),
            prepared.state.job_store,
            slots,
            read_timeout,
            prepared.observed_request,
        ),
        Err(response) => response,
    }
}

async fn prepare_transcript_read(
    state: State<HttpServerState>,
    request: Request<Body>,
) -> Result<PreparedHttpOperation, Response<Body>> {
    // Hosted API reads time out after five seconds. Only these read routes use
    // the shorter deadline; ordinary, control and cleanup policies are unchanged.
    let prepared = prepare_http_operation(state, request, Some(Duration::from_secs(4))).await?;
    if prepared.request.uri().query().is_some() {
        return Err(http_response(404, "text/plain", b"not_found".to_vec()));
    }
    match authorize_internal_request(&prepared.request, false) {
        Ok(Some(response)) => Err(response),
        Ok(None) => Ok(prepared),
        Err(error) => {
            eprintln!("runtime request failed: {error}");
            Err(bounded_json_error_response(500, "internal_error"))
        }
    }
}
