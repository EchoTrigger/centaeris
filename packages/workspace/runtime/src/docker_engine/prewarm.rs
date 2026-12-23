//! Native Docker operations for a single-use, unassigned environment keeper.
use super::*;
use hosted_execution::prewarm::{claim_name, verified_labels};
use serde_json::json;

fn deployment() -> Result<&'static str, String> {
    SANDBOX_DEPLOYMENT_ID
        .get()
        .map(String::as_str)
        .ok_or_else(|| "missing sandbox deployment".into())
}
fn slot_name(slot: &str) -> String {
    format!("centaeris-standby-{slot}")
}
pub(super) fn is_idle_name(name: &str) -> bool {
    name.strip_prefix("/centaeris-standby-")
        .is_some_and(is_deployment_id)
}

#[cfg(test)]
pub(crate) fn has_claim(id: &str) -> Result<bool, String> {
    Ok(volume(id)?.is_some())
}

fn volume(id: &str) -> Result<Option<Value>, String> {
    let engine = shared()?;
    let name = claim_name(id)?;
    engine.run(QUERY_TIMEOUT, async {
        match engine.docker.inspect_volume(&name).await {
            Ok(v) => serde_json::to_value(v).map(Some).map_err(|e| e.to_string()),
            Err(Error::DockerResponseServerError {
                status_code: 404, ..
            }) => Ok(None),
            Err(e) => Err(e.to_string()),
        }
    })
}

pub(super) fn resolve(facts: &mut Value) -> Result<(), String> {
    let labels = &facts["Config"]["Labels"];
    if labels.get("centaeris.prewarm").is_none() {
        return Ok(());
    }
    if labels["centaeris.prewarm"] != "1" || labels[SANDBOX_DEPLOYMENT_LABEL] != deployment()? {
        return Err("prewarm deployment mismatch".into());
    }
    if facts["Name"].as_str().is_some_and(is_idle_name) {
        return Ok(());
    }
    let id = facts["Id"].as_str().ok_or("missing prewarm identity")?;
    let record = volume(id)?.ok_or("missing prewarm claim")?;
    facts["Config"]["Labels"] = verified_labels(facts, &record)?;
    Ok(())
}

/// Called under the host gate when the durable ledger has no slot. Only
/// discard late Docker creations in this deployment that never got a claim.
pub(crate) fn sweep_unclaimed() -> Result<(), String> {
    let deployment = deployment()?;
    for entry in list_all_managed()? {
        let Some(labels) = entry.labels else { continue };
        if labels.get(SANDBOX_DEPLOYMENT_LABEL).map(String::as_str) != Some(deployment)
            || labels.get("centaeris.prewarm").map(String::as_str) != Some("1")
        {
            continue;
        }
        let Some(name) = entry
            .names
            .as_ref()
            .and_then(|names| names.iter().find(|s| is_idle_name(s)))
        else {
            continue;
        };
        let id = entry.id.ok_or("missing standby physical id")?;
        if volume(&id)?.is_some() {
            return Err("unresolved standby claim".into());
        }
        discard(&name["/centaeris-standby-".len()..], Some(&id))?;
    }
    Ok(())
}

fn idle(slot: &str, expected: Option<&str>) -> Result<Option<Value>, String> {
    let name = slot_name(slot);
    let Some(facts) = raw_inspect(expected.unwrap_or(&name))? else {
        return Ok(None);
    };
    let labels = &facts["Config"]["Labels"];
    if !is_deployment_id(slot)
        || facts["Name"] != format!("/{name}")
        || expected.is_some_and(|id| facts["Id"] != id)
        || labels["centaeris.prewarm"] != "1"
        || labels["centaeris.managed"] != "true"
        || labels[SANDBOX_DEPLOYMENT_LABEL] != deployment()?
    {
        return Err("standby physical identity rejected".into());
    }
    Ok(Some(facts))
}

pub(crate) fn available(slot: &str, id: &str) -> Result<bool, String> {
    Ok(idle(slot, Some(id))?
        .is_some_and(|v| v["State"]["Running"] == true && v["State"]["Paused"] == false))
}

pub(crate) fn discard_unbound(slot: &str, id: &str, execution: &str) -> Result<(), String> {
    let Some(facts) = raw_inspect(id)? else {
        return release_claim(id);
    };
    if facts["Name"] == format!("/{}", slot_name(slot)) {
        return discard(slot, Some(id));
    }
    // A completed rename must be retired via the normal execution ledger.
    let mut bound = facts;
    resolve(&mut bound)?;
    if bound["Id"] != id || bound["Config"]["Labels"]["centaeris.execution_id"] != execution {
        return Err("standby belongs to a different execution".into());
    }
    Ok(())
}

pub(crate) fn discard(slot: &str, expected: Option<&str>) -> Result<(), String> {
    if let Some(facts) = idle(slot, expected)? {
        let id = facts["Id"].as_str().ok_or("missing standby identity")?;
        remove(id, false)?;
    }
    Ok(())
}

fn verify_idle(facts: &Value, body: &Value) -> Result<String, String> {
    let id = verify_created(facts, body)?;
    if facts["State"]["Running"] != true
        || facts["State"]["Paused"] != false
        || facts["Mounts"].as_array().map(Vec::len)
            != body["HostConfig"]["Mounts"].as_array().map(Vec::len)
        || facts["HostConfig"]["Privileged"] != false
        || volume(&id)?.is_some()
    {
        return Err("standby keeper is not pristine".into());
    }
    Ok(id)
}

pub(crate) fn fill(slot: &str, body: &Value) -> Result<String, String> {
    sandbox_info()?;
    let name = slot_name(slot);
    if raw_inspect(&name)?.is_some() {
        return Err("duplicate prewarm slot".into());
    }
    let id = ensure_created(&name, body.clone())?;
    start(&id)?;
    verify_idle(&idle(slot, Some(&id))?.ok_or("standby disappeared")?, body)
}

pub(crate) fn claim(
    slot: &str,
    id: &str,
    body: &Value,
    request: &Value,
    name: &str,
) -> Result<(), String> {
    let facts = idle(slot, Some(id))?.ok_or("standby missing")?;
    verify_idle(&facts, body)?;
    let mut labels = request["Labels"].clone();
    labels[SANDBOX_DEPLOYMENT_LABEL] = json!(deployment()?);
    labels["centaeris.container_id"] = json!(id);
    let record = bollard::models::VolumeCreateRequest {
        name: Some(claim_name(id)?),
        driver: Some("local".into()),
        labels: Some(serde_json::from_value(labels.clone()).map_err(|e| e.to_string())?),
        ..Default::default()
    };
    let engine = shared()?;
    engine.run(MUTATION_TIMEOUT, async {
        let created = engine
            .docker
            .create_volume(record)
            .await
            .map_err(|e| e.to_string())?;
        let result = serde_json::to_value(created).map_err(|e| e.to_string())?;
        if result["Labels"] != labels {
            return Err("prewarm claim conflict".into());
        }
        engine
            .docker
            .rename_container(id, RenameContainerOptions { name: name.into() })
            .await
            .map_err(|e| e.to_string())
    })?;
    let bound = inspect(id)?.ok_or("prewarm claim disappeared")?;
    if verify_created(&bound, request)? != id
        || bound["State"]["Running"] != true
        || bound["State"]["Paused"] != false
    {
        return Err("prewarm claim verification failed".into());
    }
    Ok(())
}

pub(super) fn release_claim(id: &str) -> Result<(), String> {
    let Some(record) = volume(id)? else {
        return Ok(());
    };
    if record["Labels"]["centaeris.container_id"] != id
        || record["Labels"][SANDBOX_DEPLOYMENT_LABEL] != deployment()?
    {
        return Err("foreign claim rejected".into());
    }
    let engine = shared()?;
    let name = claim_name(id)?;
    engine.run(MUTATION_TIMEOUT, async {
        match engine
            .docker
            .remove_volume(&name, None::<RemoveVolumeOptions>)
            .await
        {
            Ok(())
            | Err(Error::DockerResponseServerError {
                status_code: 404, ..
            }) => Ok(()),
            Err(e) => Err(e.to_string()),
        }
    })
}
