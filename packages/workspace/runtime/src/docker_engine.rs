//! Local Docker transport. Runtime semantics stay in the execution host.
mod exec;
pub(crate) mod prewarm;
pub(crate) use exec::{ExecChild, ExecReader, ExecStatus, ExecWriter};
use std::future::Future;
use std::sync::OnceLock;
use std::time::Duration;

use bollard::{
    errors::Error,
    models::{ContainerCreateBody, ContainerSummary},
    query_parameters::*,
    Docker,
};
use serde_json::Value;

const QUERY_TIMEOUT: Duration = Duration::from_secs(5);
const MUTATION_TIMEOUT: Duration = Duration::from_secs(30);
static ENGINE: OnceLock<Result<Engine, String>> = OnceLock::new();
static IO_RUNTIME: OnceLock<Result<tokio::runtime::Runtime, String>> = OnceLock::new();
static SANDBOX_DEPLOYMENT_ID: OnceLock<String> = OnceLock::new();
const SANDBOX_DEPLOYMENT_LABEL: &str = "centaeris.deployment_id";

pub(crate) fn bind_deployment(id: String) -> Result<(), String> {
    if !is_deployment_id(&id) {
        return Err("Postgres sandbox deployment identity invalid".into());
    }
    SANDBOX_DEPLOYMENT_ID
        .set(id)
        .map_err(|_| "Docker sandbox deployment is already bound".into())
}

fn is_deployment_id(id: &str) -> bool {
    id.len() == 36
        && id.bytes().enumerate().all(|(index, byte)| match index {
            8 | 13 | 18 | 23 => byte == b'-',
            _ => byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte),
        })
}

fn deployment_matches(expected: Option<&str>, actual: Option<&str>) -> Result<bool, String> {
    match (expected, actual) {
        (Some(_), Some(actual)) if !is_deployment_id(actual) => {
            Err("managed sandbox deployment label invalid".into())
        }
        (Some(expected), Some(actual)) => Ok(expected == actual),
        // Existing containers have immutable labels. Keep unlabeled containers
        // in reconciliation so the existing ledger checks establish ownership.
        _ => Ok(true),
    }
}

pub(crate) fn sandbox_deployment_matches(
    labels: &std::collections::HashMap<String, String>,
) -> bool {
    deployment_matches(
        SANDBOX_DEPLOYMENT_ID.get().map(String::as_str),
        labels.get(SANDBOX_DEPLOYMENT_LABEL).map(String::as_str),
    ) == Ok(true)
}

fn parse_create_limit(value: Option<&str>) -> Result<usize, String> {
    let Some(value) = value else { return Ok(4) };
    value
        .parse::<usize>()
        .ok()
        .filter(|value| (1..=16).contains(value))
        .ok_or_else(|| "DOCKER_CREATE_CONCURRENCY must be an integer between 1 and 16".to_string())
}

pub(crate) fn create_limit_from_env() -> Result<usize, String> {
    match std::env::var("DOCKER_CREATE_CONCURRENCY") {
        Ok(value) => parse_create_limit(Some(&value)),
        Err(std::env::VarError::NotPresent) => parse_create_limit(None),
        Err(_) => Err("DOCKER_CREATE_CONCURRENCY must be valid Unicode".to_string()),
    }
}

struct Engine {
    docker: Docker,
    runtime: &'static tokio::runtime::Runtime,
    creates: tokio::sync::Semaphore,
}

fn shared() -> Result<&'static Engine, String> {
    ENGINE
        .get_or_init(|| {
            if std::env::var("DOCKER_CONTEXT").is_ok_and(|value| !value.is_empty()) {
                return Err(
                    "Docker API requires an explicit local socket, not DOCKER_CONTEXT".to_string(),
                );
            }
            let docker = match std::env::var("DOCKER_HOST") {
                Err(std::env::VarError::NotPresent) => Docker::connect_with_socket_defaults(),
                Ok(address)
                    if address.starts_with("unix://") || address.starts_with("npipe://") =>
                {
                    Docker::connect_with_socket(&address, 30, bollard::API_DEFAULT_VERSION)
                }
                _ => {
                    return Err(
                        "Docker API supports only a local unix socket or named pipe".to_string()
                    );
                }
            }
            .map_err(|error| error.to_string())?;
            let runtime = IO_RUNTIME
                .get_or_init(|| {
                    tokio::runtime::Builder::new_multi_thread()
                        .worker_threads(2)
                        .enable_all()
                        .build()
                        .map_err(|error| error.to_string())
                })
                .as_ref()
                .map_err(Clone::clone)?;
            let mut engine = Engine {
                docker,
                runtime,
                creates: tokio::sync::Semaphore::new(create_limit_from_env()?),
            };
            engine.docker = engine.run(QUERY_TIMEOUT, async {
                engine
                    .docker
                    .clone()
                    .negotiate_version()
                    .await
                    .map_err(|error| error.to_string())
            })?;
            Ok(engine)
        })
        .as_ref()
        .map_err(Clone::clone)
}

impl Engine {
    fn run<T: Send>(
        &self,
        timeout: Duration,
        future: impl Future<Output = Result<T, String>> + Send,
    ) -> Result<T, String> {
        let run = || {
            self.runtime.block_on(async {
                tokio::time::timeout(timeout, future).await.map_err(|_| {
                    "Docker API deadline exceeded; operation outcome requires inspection"
                        .to_string()
                })?
            })
        };
        if let Ok(handle) = tokio::runtime::Handle::try_current() {
            if handle.runtime_flavor() == tokio::runtime::RuntimeFlavor::MultiThread {
                return tokio::task::block_in_place(run);
            }
            return std::thread::scope(|scope| {
                scope
                    .spawn(run)
                    .join()
                    .map_err(|_| "Docker API bridge panicked".to_string())?
            });
        }
        run()
    }
}

pub(crate) fn info() -> Result<Value, String> {
    let engine = shared()?;
    engine.run(QUERY_TIMEOUT, async {
        serde_json::to_value(engine.docker.info().await.map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())
    })
}

pub(crate) fn sandbox_info() -> Result<Value, String> {
    let info = info()?;
    crate::docker_storage::require_quota_backing(&info)?;
    Ok(info)
}

/// Download only the authorized subtree of an immutable container into an
/// anonymous bounded spool. An empty or failed HTTP response is never a snapshot.
pub(crate) fn download_archive(id: &str, path: &str, limit: u64) -> Result<std::fs::File, String> {
    download_archive_if_present(id, path, limit)?
        .ok_or_else(|| "Docker archive download failed".to_string())
}

/// Only an initial Docker 404 denotes an absent path. Partial streams and all
/// other transport failures retain their error outcome.
pub(crate) fn download_archive_if_present(
    id: &str,
    path: &str,
    limit: u64,
) -> Result<Option<std::fs::File>, String> {
    if id.len() != 64
        || !id.bytes().all(|byte| byte.is_ascii_hexdigit())
        || limit == 0
        || !path.starts_with('/')
        || path.len() > 4096
        || path.contains('\\')
        || path.chars().any(char::is_control)
        || (path != "/"
            && path
                .split('/')
                .skip(1)
                .any(|part| matches!(part, "" | "." | "..")))
    {
        return Err("Docker archive requires exact container identity, canonical absolute path and positive budget".into());
    }
    let engine = shared()?;
    engine.run(Duration::from_secs(60), async {
        let stream = engine
            .docker
            .download_from_container(id, Some(DownloadFromContainerOptions { path: path.into() }));
        futures::pin_mut!(stream);
        spool_archive_if_present(stream, limit).await
    })
}

async fn spool_archive_if_present(
    mut stream: impl futures::Stream<Item = Result<bytes::Bytes, Error>> + Unpin,
    limit: u64,
) -> Result<Option<std::fs::File>, String> {
    use futures::StreamExt;
    match stream.next().await {
        Some(Err(Error::DockerResponseServerError {
            status_code: 404, ..
        })) => Ok(None),
        Some(Ok(first)) => {
            let remaining =
                stream.map(|chunk| chunk.map_err(|_| "Docker archive download failed".to_string()));
            spool_archive_stream(futures::stream::iter([Ok(first)]).chain(remaining), limit)
                .await
                .map(Some)
        }
        Some(Err(_)) => Err("Docker archive download failed".into()),
        None => Err("Docker archive response was empty".into()),
    }
}

async fn spool_archive_stream(
    mut stream: impl futures::Stream<Item = Result<bytes::Bytes, String>> + Unpin,
    limit: u64,
) -> Result<std::fs::File, String> {
    use futures::StreamExt;
    use std::io::{Seek, Write};
    let mut file = tempfile::tempfile().map_err(|_| "Docker archive spool unavailable")?;
    let mut size = 0_u64;
    while let Some(chunk) = stream.next().await {
        let chunk = chunk?;
        size = size
            .checked_add(chunk.len() as u64)
            .filter(|size| *size <= limit)
            .ok_or("Docker archive byte budget exceeded")?;
        file.write_all(&chunk)
            .map_err(|_| "Docker archive spool unavailable")?;
    }
    if size == 0 {
        return Err("Docker archive response was empty".into());
    }
    file.rewind()
        .map_err(|_| "Docker archive spool unavailable")?;
    Ok(file)
}
pub(crate) fn image_id(image: &str) -> Result<String, String> {
    let engine = shared()?;
    engine.run(QUERY_TIMEOUT, async {
        engine
            .docker
            .inspect_image(image)
            .await
            .map_err(|e| e.to_string())?
            .id
            .ok_or_else(|| "Docker image identity missing".to_string())
    })
}

pub(crate) fn inspect(id: &str) -> Result<Option<Value>, String> {
    let Some(mut facts) = raw_inspect(id)? else {
        return Ok(None);
    };
    prewarm::resolve(&mut facts)?;
    Ok(Some(facts))
}

fn raw_inspect(id: &str) -> Result<Option<Value>, String> {
    let engine = shared()?;
    engine.run(QUERY_TIMEOUT, async {
        decode_inspect(
            engine
                .docker
                .inspect_container(id, None::<InspectContainerOptions>)
                .await,
        )
    })
}

fn decode_inspect(
    result: Result<bollard::models::ContainerInspectResponse, Error>,
) -> Result<Option<Value>, String> {
    match result {
        Ok(value) => serde_json::to_value(value)
            .map(Some)
            .map_err(|e| e.to_string()),
        Err(Error::DockerResponseServerError {
            status_code: 404, ..
        }) => Ok(None),
        Err(error) => Err(error.to_string()),
    }
}

pub(crate) fn list_owned(agent_run_id: &str) -> Result<Vec<String>, String> {
    list_managed(Some(agent_run_id))
}

fn list_all_managed() -> Result<Vec<ContainerSummary>, String> {
    let engine = shared()?;
    engine.run(QUERY_TIMEOUT, async {
        let labels = vec!["centaeris.managed=true".to_string()];
        let options = ListContainersOptions {
            all: true,
            filters: Some(std::collections::HashMap::from([(
                "label".to_string(),
                labels,
            )])),
            ..Default::default()
        };
        let containers = engine
            .docker
            .list_containers(Some(options))
            .await
            .map_err(|e| e.to_string())?;
        Ok(containers)
    })
}

pub(crate) fn list_managed(agent_run_id: Option<&str>) -> Result<Vec<String>, String> {
    let containers = list_all_managed()?;
    let mut selected = Vec::new();
    for container in containers {
        let labels = container.labels.as_ref().ok_or("managed labels missing")?;
        if !deployment_matches(
            SANDBOX_DEPLOYMENT_ID.get().map(String::as_str),
            labels.get(SANDBOX_DEPLOYMENT_LABEL).map(String::as_str),
        )? {
            continue;
        }
        if labels.contains_key("centaeris.prewarm") {
            if labels["centaeris.prewarm"] != "1" {
                return Err("unknown prewarm marker".into());
            }
            // Idle keepers have no owner. Their separate durable reservation is
            // charged even while Docker is still starting the container.
            if container
                .names
                .as_ref()
                .is_some_and(|names| names.iter().any(|name| prewarm::is_idle_name(name)))
            {
                continue;
            }
            if let Some(run) = agent_run_id {
                let Some(facts) = inspect(container.id.as_deref().ok_or("missing prewarm id")?)?
                else {
                    continue;
                };
                if facts["Config"]["Labels"]["centaeris.agent_run_id"] != run {
                    continue;
                }
            }
        } else if agent_run_id.is_some_and(|run| {
            labels.get("centaeris.agent_run_id").map(String::as_str) != Some(run)
        }) {
            continue;
        }
        selected.push(container);
    }
    deployment_container_ids(selected, SANDBOX_DEPLOYMENT_ID.get().map(String::as_str))
}

fn deployment_container_ids(
    containers: Vec<ContainerSummary>,
    deployment: Option<&str>,
) -> Result<Vec<String>, String> {
    let mut ids = Vec::new();
    for container in containers {
        let label = container
            .labels
            .as_ref()
            .and_then(|labels| labels.get(SANDBOX_DEPLOYMENT_LABEL))
            .map(String::as_str);
        if deployment_matches(deployment, label)? {
            ids.push(container.id.ok_or("Docker list omitted container ID")?);
        }
    }
    Ok(ids)
}

/// Exact supplied fields must survive the daemon's normalized inspect response.
/// Extra daemon defaults are allowed; no supplied security setting is skipped.
fn contains(actual: &Value, expected: &Value) -> bool {
    match expected {
        Value::Object(fields) => fields
            .iter()
            .all(|(key, value)| actual.get(key).is_some_and(|found| contains(found, value))),
        Value::Array(values) => actual.as_array().is_some_and(|found| {
            found.len() == values.len()
                && values
                    .iter()
                    .zip(found)
                    .all(|(expected, actual)| contains(actual, expected))
        }),
        _ => actual == expected,
    }
}

fn environment_contains(actual: &Value, expected: &Value) -> bool {
    let Some(expected) = expected.as_array() else {
        return false;
    };
    let mut requested = std::collections::BTreeMap::new();
    for value in expected {
        let Some((name, value)) = value.as_str().and_then(|text| text.split_once('=')) else {
            return false;
        };
        if name.is_empty() || requested.insert(name, value).is_some() {
            return false;
        }
    }
    if actual.is_null() && requested.is_empty() {
        return true;
    }
    let Some(actual) = actual.as_array() else {
        return false;
    };
    let mut matched = std::collections::BTreeSet::new();
    for entry in actual {
        let Some(text) = entry.as_str() else {
            return false;
        };
        let (name, value) = text.split_once('=').unwrap_or((text, ""));
        if let Some(expected) = requested.get(name) {
            if !text.contains('=') || !matched.insert(name) || value != *expected {
                return false;
            }
        }
    }
    matched.len() == requested.len()
}

pub(crate) fn verify_created(facts: &Value, request: &Value) -> Result<String, String> {
    // Engine omits Mount.ReadOnly when false. Normalize only that documented
    // mount default, never arbitrary missing fields or explicit null values.
    let mut normalized = facts.clone();
    if let Some(mounts) = normalized
        .pointer_mut("/HostConfig/Mounts")
        .and_then(Value::as_array_mut)
    {
        for mount in mounts {
            if let Some(fields) = mount.as_object_mut() {
                fields.entry("ReadOnly").or_insert(Value::Bool(false));
            }
        }
    }
    let facts = &normalized;
    for (key, expected) in request
        .as_object()
        .ok_or("Docker create body is not an object")?
    {
        let actual = if key == "HostConfig" {
            &facts[key]
        } else if key == "Image" {
            &facts["Image"]
        } else {
            &facts["Config"][key]
        };
        // Docker merges image defaults into Env and need not preserve the
        // request's ordering. Check requested names and exact values instead;
        // other arrays (commands, mounts, capabilities) keep their strict check.
        let matches = if key == "Env" {
            environment_contains(actual, expected)
        } else {
            contains(actual, expected)
        };
        if !matches {
            return Err(format!(
                "Docker container configuration mismatch: {key}; refusing adoption"
            ));
        }
    }
    facts["Id"]
        .as_str()
        .filter(|id| !id.is_empty())
        .map(str::to_string)
        .ok_or_else(|| "Docker container identity missing".to_string())
}

pub(crate) fn ensure_created(name: &str, request: Value) -> Result<String, String> {
    crate::observations::timed("dockerEnsureCreated", || {
        ensure_created_inner(name, request)
    })
}

fn ensure_created_inner(name: &str, mut request: Value) -> Result<String, String> {
    if let Some(facts) = inspect(name)? {
        if !deployment_matches(
            SANDBOX_DEPLOYMENT_ID.get().map(String::as_str),
            facts["Config"]["Labels"][SANDBOX_DEPLOYMENT_LABEL].as_str(),
        )? {
            return Err("Docker sandbox belongs to another deployment; refusing adoption".into());
        }
        return verify_created(&facts, &request);
    }
    if let Some(deployment) = SANDBOX_DEPLOYMENT_ID.get() {
        request["Labels"][SANDBOX_DEPLOYMENT_LABEL] = Value::String(deployment.clone());
    }
    let engine = shared()?;
    let body: ContainerCreateBody =
        serde_json::from_value(request.clone()).map_err(|e| e.to_string())?;
    let encoded = serde_json::to_value(&body).map_err(|e| e.to_string())?;
    if !contains(&encoded, &request) {
        return Err(
            "Docker SDK cannot represent the requested container configuration".to_string(),
        );
    }
    let created = engine.run(MUTATION_TIMEOUT, async {
        let mut wait = crate::observations::Span::new("dockerCreatePermitWait");
        let permit = engine.creates.acquire().await;
        wait.finished(permit.is_ok());
        drop(wait);
        let _permit = permit.map_err(|e| e.to_string())?;
        let mut span = crate::observations::Span::new("dockerCreate");
        let result = engine
            .docker
            .create_container(
                Some(CreateContainerOptions {
                    name: Some(name.to_string()),
                    ..Default::default()
                }),
                body,
            )
            .await
            .map(|response| response.id)
            .map_err(|e| e.to_string());
        span.finished(result.is_ok());
        result
    });
    // Also inspect after an error: create may have committed before the socket
    // failed. Never issue another create or change the deterministic name here.
    let lookup = created.as_deref().unwrap_or(name);
    let facts = inspect(lookup)?.ok_or_else(|| {
        created
            .as_ref()
            .err()
            .cloned()
            .unwrap_or_else(|| "Docker created container disappeared".to_string())
    })?;
    let verified = verify_created(&facts, &request);
    if verified.is_err() {
        if let Ok(id) = &created {
            if facts["Id"].as_str() == Some(id.as_str())
                && request
                    .get("Labels")
                    .is_some_and(|labels| contains(&facts["Config"]["Labels"], labels))
            {
                remove(id, true).map_err(|cleanup| {
                    format!(
                        "{}; cleanup failed: {cleanup}",
                        verified.as_ref().unwrap_err()
                    )
                })?;
            }
        }
    }
    verified
}

pub(crate) fn start(id: &str) -> Result<(), String> {
    crate::observations::timed("dockerStart", || start_inner(id))
}

fn start_inner(id: &str) -> Result<(), String> {
    let facts = inspect(id)?.ok_or("Docker container missing before start")?;
    match facts["State"]["Status"].as_str() {
        Some("running" | "exited") => return Ok(()), // Never restart a completed process.
        Some("created") => {}
        _ => return Err("Docker container is not in a startable state".to_string()),
    }
    let engine = shared()?;
    let started = engine.run(MUTATION_TIMEOUT, async {
        let mut span = crate::observations::Span::new("dockerDaemonStart");
        let result = engine
            .docker
            .start_container(id, None::<StartContainerOptions>)
            .await
            .map_err(|e| e.to_string());
        span.finished(result.is_ok());
        result
    });
    let facts = inspect(id)?.ok_or("Docker container disappeared after start")?;
    if matches!(
        facts["State"]["Status"].as_str(),
        Some("running" | "exited")
    ) {
        Ok(())
    } else {
        Err(started
            .err()
            .unwrap_or_else(|| "Docker start was not confirmed".to_string()))
    }
}

/// Pause one already-authorized immutable container identity.
/// The execution host must inspect the resulting state before releasing a running slot.
pub(crate) fn pause(id: &str) -> Result<(), String> {
    crate::observations::timed("dockerPause", || power_change(id, true))
}

/// Resume one already-authorized immutable container identity.
/// This does not start or recreate an exited container.
pub(crate) fn unpause(id: &str) -> Result<(), String> {
    crate::observations::timed("dockerUnpause", || power_change(id, false))
}

fn power_change(id: &str, paused: bool) -> Result<(), String> {
    if id.len() != 64 || !id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err("Docker power changes require an immutable container ID".into());
    }
    let engine = shared()?;
    engine.run(MUTATION_TIMEOUT, async {
        if paused {
            engine
                .docker
                .pause_container(id)
                .await
                .map_err(|error| error.to_string())
        } else {
            engine
                .docker
                .unpause_container(id)
                .await
                .map_err(|error| error.to_string())
        }
    })
}
pub(crate) fn remove(id: &str, volumes: bool) -> Result<(), String> {
    crate::observations::timed("dockerRemove", || remove_inner(id, volumes, true))
}

pub(crate) fn remove_stopped(id: &str) -> Result<(), String> {
    crate::observations::timed("dockerRemove", || remove_inner(id, false, false))
}

/// Stop an authorized original while retaining its writable layer for preservation.
pub(crate) fn stop(id: &str) -> Result<(), String> {
    if id.len() != 64 || !id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err("Docker stop requires an immutable container ID".into());
    }
    let engine = shared()?;
    crate::observations::timed("dockerStop", || {
        engine.run(MUTATION_TIMEOUT, async {
            engine
                .docker
                .stop_container(
                    id,
                    Some(StopContainerOptions {
                        t: Some(0),
                        ..Default::default()
                    }),
                )
                .await
                .map_err(|error| error.to_string())
        })
    })
}

pub(crate) fn finish_removed_workspace(id: &str) -> Result<(), String> {
    if id.len() != 64 || !id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err("Docker workspace retirement requires an immutable container ID".into());
    }
    #[cfg(target_os = "linux")]
    crate::docker_execution_host::directory_workspace::finish_retirement(id)?;
    prewarm::release_claim(id)
}

fn remove_inner(id: &str, volumes: bool, force: bool) -> Result<(), String> {
    // Callers verify ownership and pass the immutable ID, never a mutable name.
    if id.len() != 64 || !id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err("Docker removal requires an immutable container ID".to_string());
    }
    #[cfg(target_os = "linux")]
    crate::docker_execution_host::directory_workspace::journal_retirement(
        id,
        inspect(id)?.as_ref(),
    )?;
    let engine = shared()?;
    let removed = engine.run(MUTATION_TIMEOUT, async {
        let mut span = crate::observations::Span::new("dockerDaemonRemove");
        let result = engine
            .docker
            .remove_container(
                id,
                Some(RemoveContainerOptions {
                    force,
                    v: volumes,
                    ..Default::default()
                }),
            )
            .await
            .map_err(|e| e.to_string());
        span.finished(result.is_ok());
        result
    });
    if inspect(id)?.is_none() {
        finish_removed_workspace(id)
    } else {
        Err(removed
            .err()
            .unwrap_or_else(|| "Docker removal was not confirmed".to_string()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn power_mutations_reject_mutable_names_before_connecting_to_a_daemon() {
        for id in [
            "",
            "name",
            "short-id",
            "not-hex-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        ] {
            assert!(pause(id).is_err());
            assert!(unpause(id).is_err());
        }
    }

    #[test]
    fn create_limit_defaults_to_four_and_rejects_invalid_values() {
        assert_eq!(parse_create_limit(None).unwrap(), 4);
        for value in ["1", "2", "4", "16"] {
            assert_eq!(
                parse_create_limit(Some(value)).unwrap(),
                value.parse::<usize>().unwrap()
            );
        }
        for value in [
            "",
            "0",
            "17",
            "-1",
            "four",
            " 4",
            "999999999999999999999999",
        ] {
            assert!(parse_create_limit(Some(value)).is_err(), "{value}");
        }
    }
    #[test]
    fn mount_readonly_omission_is_writable_without_weakening_other_fields() {
        let request = json!({"HostConfig":{"ReadonlyRootfs":true,"Mounts":[{"Type":"volume","Source":"memory","Target":"/memory","ReadOnly":false,"VolumeOptions":{"Subpath":"tenant"}}]}});
        let mut facts = json!({"Id":"owned", "HostConfig":request["HostConfig"]});
        assert!(verify_created(&facts, &request).is_ok());
        facts["HostConfig"]["Mounts"][0]
            .as_object_mut()
            .unwrap()
            .remove("ReadOnly");
        assert!(verify_created(&facts, &request).is_ok());
        let mut readonly_request = request.clone();
        readonly_request["HostConfig"]["Mounts"][0]["ReadOnly"] = json!(true);
        assert!(verify_created(&facts, &readonly_request).is_err());
        for invalid in [json!(true), json!(null), json!("false")] {
            let mut changed = facts.clone();
            changed["HostConfig"]["Mounts"][0]["ReadOnly"] = invalid;
            assert!(verify_created(&changed, &request).is_err());
        }
        for field in ["Source", "Target", "VolumeOptions"] {
            let mut changed = facts.clone();
            changed["HostConfig"]["Mounts"][0]
                .as_object_mut()
                .unwrap()
                .remove(field);
            assert!(verify_created(&changed, &request).is_err());
        }
        facts["HostConfig"]
            .as_object_mut()
            .unwrap()
            .remove("ReadonlyRootfs");
        assert!(verify_created(&facts, &request).is_err());
        assert!(!contains(&json!({}), &json!({"OtherFlag":false})));
    }
    #[test]
    fn only_an_engine_404_means_missing_container() {
        assert!(decode_inspect(Err(Error::DockerResponseServerError {
            status_code: 404,
            message: "missing".to_string()
        }))
        .unwrap()
        .is_none());
        assert!(decode_inspect(Err(Error::DockerResponseServerError {
            status_code: 503,
            message: "unavailable".to_string()
        }))
        .is_err());
    }
    #[test]
    fn adoption_requires_every_requested_identity_and_security_field() {
        let request = json!({"Image":"sha256:abc", "Labels":{"owner":"ours"}, "HostConfig":{"ReadonlyRootfs":true,"CapDrop":["ALL"],"Mounts":[{"Type":"volume","Target":"/data","VolumeOptions":{"Subpath":"tenant"}}]}});
        let facts = json!({"Id":"container-id", "Image":"sha256:abc", "Config":{"Labels":{"owner":"ours"}}, "HostConfig":request["HostConfig"]});
        assert!(verify_created(&facts, &request).is_ok());
        for field in ["ReadonlyRootfs", "CapDrop", "Mounts"] {
            let mut changed = facts.clone();
            changed["HostConfig"][field] = Value::Null;
            assert!(verify_created(&changed, &request).is_err());
        }
        let mut foreign = facts;
        foreign["Config"]["Labels"]["owner"] = json!("foreign");
        assert!(verify_created(&foreign, &request).is_err());
    }

    #[test]
    fn adoption_accepts_image_environment_and_checks_each_requested_variable() {
        let request = json!({"Env":["HTTP_PROXY=http://proxy.test:7890", "VALUE=a=b", "EMPTY="], "Cmd":["keeper"], "Labels":{"owner":"ours"}});
        let facts = json!({"Id":"ours", "Config":{"Env":["PATH=/usr/local/bin:/usr/bin:/bin", "EMPTY=", "VALUE=a=b", "HTTP_PROXY=http://proxy.test:7890"], "Cmd":["keeper"], "Labels":{"owner":"ours"}}});
        assert_eq!(verify_created(&facts, &request).unwrap(), "ours");
        for environment in [
            json!(["PATH=/usr/bin", "VALUE=a=b", "EMPTY="]),
            json!(["HTTP_PROXY=http://other.test", "VALUE=a=b", "EMPTY="]),
            json!([
                "HTTP_PROXY=http://proxy.test:7890",
                "HTTP_PROXY=http://other.test",
                "VALUE=a=b",
                "EMPTY="
            ]),
            json!(["HTTP_PROXY=http://proxy.test:7890", "VALUE=a=b", "EMPTY"]),
        ] {
            let mut changed = facts.clone();
            changed["Config"]["Env"] = environment;
            assert!(verify_created(&changed, &request).is_err());
        }
        let mut changed = facts.clone();
        changed["Config"]["Cmd"] = json!(["keeper", "other"]);
        assert!(verify_created(&changed, &request).is_err());
        let mut invalid = request.clone();
        invalid["Env"] = json!(["EMPTY=", "EMPTY=other"]);
        assert!(verify_created(&facts, &invalid).is_err());
    }

    #[test]
    #[ignore = "requires an explicitly supplied local original task image and owned disposable Docker containers"]
    fn original_image_proxy_environment_survives_real_docker_creation_and_exec() {
        let image =
            std::env::var("CENTAERIS_DOCKER_TEST_IMAGE").expect("explicit original image required");
        assert!(
            image.strip_prefix("sha256:").is_some_and(
                |value| value.len() == 64 && value.bytes().all(|b| b.is_ascii_hexdigit())
            )
        );
        let name = format!(
            "centaeris-env-contract-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        );
        let request = serde_json::json!({"Image":image,"Labels":{"centaeris.test.environment":&name},"Entrypoint":["/bin/sh"],"Cmd":["-c","sleep 30"],"Env":["HTTP_PROXY=http://proxy.test:7890","http_proxy=http://proxy.test:7890"],"HostConfig":{"NetworkMode":"none","Memory":134217728,"PidsLimit":64}});
        let id = ensure_created(&name, request.clone()).unwrap();
        let result = (|| -> Result<(), String> {
            let facts = inspect(&id)?.ok_or("test container absent")?;
            verify_created(&facts, &request)?;
            assert!(facts["Config"]["Env"]
                .as_array()
                .unwrap()
                .iter()
                .any(|value| value.as_str().is_some_and(|text| text.starts_with("PATH="))));
            start(&id)?;
            let current = inspect(&id)?.ok_or("test container absent before observation")?;
            verify_created(&current, &request)?;
            if current["Config"]["Labels"]["centaeris.test.environment"].as_str()
                != Some(name.as_str())
            {
                return Err("test container owner mismatch".into());
            }
            let status = std::process::Command::new("docker")
                .args(["exec", &id, "/bin/sh", "-c", "test \"$HTTP_PROXY\" = http://proxy.test:7890 && test \"$http_proxy\" = http://proxy.test:7890 && test -n \"$PATH\""])
                .stdin(std::process::Stdio::null())
                .status()
                .map_err(|error| error.to_string())?;
            assert!(status.success());
            Ok(())
        })();
        remove(&id, true).unwrap();
        assert!(inspect(&id).unwrap().is_none());
        result.unwrap();
    }
}

#[cfg(test)]
mod archive_tests {
    use super::*;
    use std::io::Read;

    #[test]
    fn archive_target_requires_exact_id_absolute_root_and_positive_budget_before_connecting() {
        for (id, path, limit) in [
            ("name", "/app", 1024),
            ("short", "/app", 1024),
            (
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "relative",
                1024,
            ),
            (
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "/app/../etc",
                1024,
            ),
            (
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "/app",
                0,
            ),
        ] {
            assert!(download_archive(id, path, limit).is_err());
        }
    }
    #[test]
    fn only_an_initial_engine_404_means_missing_archive() {
        let absent = futures::stream::iter([Err(Error::DockerResponseServerError {
            status_code: 404,
            message: "missing path".into(),
        })]);
        assert!(
            futures::executor::block_on(spool_archive_if_present(absent, 1024))
                .unwrap()
                .is_none()
        );
        for status_code in [403, 500, 503] {
            let failed = futures::stream::iter([Err(Error::DockerResponseServerError {
                status_code,
                message: "missing path".into(),
            })]);
            assert!(futures::executor::block_on(spool_archive_if_present(failed, 1024)).is_err());
        }
        let partial = futures::stream::iter([
            Ok(bytes::Bytes::from_static(b"partial")),
            Err(Error::DockerResponseServerError {
                status_code: 404,
                message: "missing path".into(),
            }),
        ]);
        assert!(futures::executor::block_on(spool_archive_if_present(partial, 1024)).is_err());
        assert!(futures::executor::block_on(spool_archive_if_present(
            futures::stream::empty(),
            1024
        ))
        .is_err());
    }

    #[test]
    fn archive_stream_spools_exact_bytes_and_rejects_late_errors_empty_and_over_budget() {
        let chunks = vec![
            Ok(bytes::Bytes::from_static(b"abc")),
            Ok(bytes::Bytes::from_static(b"def")),
        ];
        let mut file =
            futures::executor::block_on(spool_archive_stream(futures::stream::iter(chunks), 6))
                .unwrap();
        let mut bytes = Vec::new();
        file.read_to_end(&mut bytes).unwrap();
        assert_eq!(bytes, b"abcdef");
        for chunks in [
            vec![],
            vec![Ok(bytes::Bytes::from_static(b"abcdefg"))],
            vec![
                Ok(bytes::Bytes::from_static(b"abc")),
                Err("download lost".into()),
            ],
        ] {
            assert!(futures::executor::block_on(spool_archive_stream(
                futures::stream::iter(chunks),
                6
            ))
            .is_err());
        }
    }
}
#[test]
fn inventory_keeps_local_and_legacy_sandboxes_and_excludes_another_deployment() {
    let current = "238663e5-9419-4ee2-a7f7-28cafc97ac77";
    let other = "959f57d9-cce1-4102-b467-7b4e83ceec63";
    let sandbox = |id: &str, deployment: Option<&str>| ContainerSummary {
        id: Some(id.into()),
        labels: deployment.map(|value| [(SANDBOX_DEPLOYMENT_LABEL.into(), value.into())].into()),
        ..Default::default()
    };
    assert_eq!(
        deployment_container_ids(
            vec![
                sandbox("other", Some(other)),
                sandbox("current", Some(current)),
                sandbox("legacy", None),
            ],
            Some(current),
        )
        .unwrap(),
        ["current", "legacy"]
    );
    assert!(
        deployment_container_ids(vec![sandbox("invalid", Some("malformed"))], Some(current))
            .is_err()
    );
}
