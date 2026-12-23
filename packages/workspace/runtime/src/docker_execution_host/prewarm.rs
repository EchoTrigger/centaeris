//! Only the neutral create body survives a successful authorized preparation.
//! No run identity, credentials, task input or directory mount enters the pool.
use super::*;
use serde_json::{json, Value};
use std::sync::{mpsc, OnceLock};
use std::time::Duration;

pub(crate) struct Template {
    pub body: Value,
    pub digest: String,
    pub host: String,
    pub limits: ResidentCapacity,
    pub resources: centaeris_core::execution::ResidentResourceUsage,
}

fn slots(value: Option<&str>) -> Result<bool, String> {
    match value {
        Some("0") => Ok(false),
        None | Some("1") => Ok(true),
        _ => Err("RUNTIME_PREWARM_SLOTS must be 0 or 1".into()),
    }
}
pub(super) fn enabled() -> Result<bool, String> {
    let value = env::var_os("RUNTIME_PREWARM_SLOTS");
    slots(value.as_ref().map(|v| v.to_str().unwrap_or("")))
}

fn neutral(mut body: Value) -> Option<Value> {
    for value in body["Env"].as_array()? {
        let (k, v) = value.as_str()?.split_once('=')?;
        match k {
            "CENTAERIS_WORKSPACE_ROOT" | "CENTAERIS_WORKSPACE_USER" | "NO_PROXY" | "no_proxy" => {}
            "http_proxy" | "https_proxy" | "HTTP_PROXY" | "HTTPS_PROXY" => {
                let url = reqwest::Url::parse(v).ok()?;
                if !url.username().is_empty()
                    || url.password().is_some()
                    || url.query().is_some()
                    || url.fragment().is_some()
                    || url.path() != "/"
                {
                    return None;
                }
            }
            _ => return None,
        }
    }
    let l = &body["Labels"];
    if l["centaeris.workspace_backing"] != "dockerOverlayfs" {
        return None;
    }
    body["Labels"] = json!({
        "centaeris.managed":"true","centaeris.prewarm":"1",
        "centaeris.workspace_backing":"dockerOverlayfs",
        "centaeris.environment_profile_digest":l["centaeris.environment_profile_digest"],
        "centaeris.data_budget":l["centaeris.data_budget"]
    });
    Some(body)
}

pub(super) fn template(
    expected: &ContainerExpectation<'_>,
    host: &str,
    limits: ResidentCapacity,
) -> Result<Option<Template>, String> {
    if !enabled()?
        || !expected.plugin_mounts.is_empty()
        || crate::runsc_rotation::Config::from_env()?.is_some_and(|c| c.max_running.is_some())
        || env::var_os("CENTAERIS_WORKSPACE_DIRECTORY_POOL").is_some_and(|v| !v.is_empty())
    {
        return Ok(None);
    }
    let Some(body) = neutral(container_create_body(expected)?) else {
        return Ok(None);
    };
    let digest = format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&body).map_err(|e| e.to_string())?)
    );
    Ok(Some(Template {
        body,
        digest,
        host: host.into(),
        limits,
        resources: declared_usage(expected.resources),
    }))
}

pub(super) fn schedule(store: Arc<PostgresRuntimeStore>, t: Template) {
    static QUEUE: OnceLock<mpsc::SyncSender<Template>> = OnceLock::new();
    let queue = QUEUE.get_or_init(|| {
        let (tx, rx) = mpsc::sync_channel::<Template>(1);
        let _ = std::thread::Builder::new()
            .name("sandbox-standby".into())
            .spawn(move || {
                let Ok(mut current) = rx.recv() else { return };
                loop {
                    if resolve_workspace_image_digest().is_ok_and(|id| id == current.body["Image"])
                    {
                        if let Err(error) = store.refill(&current) {
                            if error != crate::resident_capacity::RESIDENT_CAPACITY_WAIT {
                                eprintln!("standby refill failed");
                            }
                        }
                    }
                    match rx.recv_timeout(Duration::from_secs(5)) {
                        Ok(next) => current = next,
                        Err(mpsc::RecvTimeoutError::Timeout) => {}
                        Err(mpsc::RecvTimeoutError::Disconnected) => break,
                    }
                }
            });
        tx
    });
    let _ = queue.try_send(t);
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    #[ignore = "requires an isolated deployment UUID and disposable Docker keeper on a quota-backed host"]
    fn prewarm_real_keeper_is_claimed_once_and_retired() -> Result<(), String> {
        use crate::docker_engine::{self as docker, prewarm};
        let slot = env::var("CENTAERIS_TEST_STANDBY_UUID").map_err(|e| e.to_string())?;
        docker::bind_deployment(slot.clone())?;
        let image = resolve_workspace_image_digest()?;
        let helper = environment_container::helper_path()?;
        let runner = super::super::tests::retained_test_runner();
        let mut profile = runner.environment_profile.clone().unwrap();
        profile.image_digest = image.clone();
        profile.resources.memory_bytes = 512 * 1024 * 1024;
        profile.resources.cpu_milli = 1000;
        profile.resources.pids_limit = 256;
        profile.resources.workspace_bytes = 512 * 1024 * 1024;
        profile.resources.storage_bytes = 512 * 1024 * 1024;
        let run = format!("run-{slot}");
        let execution = format!("execution-{slot}");
        let instance = crate::postgres_store::execution_instances::instance_id(&execution);
        let name = container_name(&execution);
        let expected = ContainerExpectation {
            name: &name,
            agent_run_id: &run,
            execution_id: &execution,
            instance_id: &instance,
            environment_id: "environment-disposable",
            allocation_owner: None,
            environment_profile: Some(&profile),
            network: profile.network,
            image_digest: &image,
            benchmark_helper: Some(&helper),
            oci_runtime: OciRuntime::Runsc,
            resources: profile.resources.sandbox_resources(),
            plugin_mounts: &[],
            binding_digest: &format!("sha256:{}", "b".repeat(64)),
            ..runner.container_expectation()
        };
        let request = container_create_body(&expected)?;
        let body = neutral(request.clone()).ok_or("missing test template")?;
        let start = std::time::Instant::now();
        let id = match prewarm::fill(&slot, &body) {
            Ok(id) => id,
            Err(e) => {
                prewarm::discard(&slot, None)?;
                return Err(e);
            }
        };
        let fill = start.elapsed();
        let result = std::panic::catch_unwind(|| -> Result<(), String> {
            assert!(!docker::list_managed(None)?.contains(&id));
            assert!(docker::list_owned(&run)?.is_empty());
            let start = std::time::Instant::now();
            prewarm::claim(&slot, &id, &body, &request, &name)?;
            let elapsed = start.elapsed();
            let facts = inspect_container(&name)?.ok_or("claimed keeper missing")?;
            assert!(facts.matches(&expected));
            assert_eq!(facts.id, id);
            assert_eq!(docker::list_owned(&run)?, [id.clone()]);
            assert!(prewarm::claim(&slot, &id, &body, &request, &name).is_err());
            eprintln!("standby fill {fill:?}, claim {elapsed:?}");
            Ok(())
        });
        docker::remove(&id, false)?;
        assert!(docker::inspect(&id)?.is_none());
        assert!(!prewarm::has_claim(&id)?);
        result.unwrap()
    }

    #[test]
    fn prewarm_excludes_credentials_and_run_identity() {
        let body = json!({"Env":["HTTP_PROXY=http://proxy:8080"],"Labels":{"centaeris.workspace_backing":"dockerOverlayfs","centaeris.environment_profile_digest":"profile","centaeris.data_budget":"2000","centaeris.environment_id":"private","centaeris.allocation_owner":"private","centaeris.agent_run_id":"private"}});
        let safe = neutral(body.clone()).unwrap();
        assert!(!safe.to_string().contains("private"));
        assert_eq!(safe["Labels"]["centaeris.prewarm"], "1");
        for entry in [
            "TOKEN=secret",
            "HTTPS_PROXY=http://user:key@proxy",
            "HTTP_PROXY=http://proxy/?token=secret",
        ] {
            let mut request = body.clone();
            request["Env"] = json!([entry]);
            assert!(neutral(request).is_none());
        }
        assert_eq!(slots(None), Ok(true));
        assert_eq!(slots(Some("0")), Ok(false));
        assert!(slots(Some("2")).is_err());
    }
}
