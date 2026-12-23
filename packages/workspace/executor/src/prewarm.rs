//! A claimed sandbox has immutable physical labels and a separate Docker
//! volume carrying its allocation. Host and Runtime fetch both independently.
use crate::host_supervisor::{digest_id, hex_id};
use centaeris_core::execution::EnvironmentTaskOwner;
use serde_json::Value;
use sha2::{Digest, Sha256};

const INVALID: &str = "prewarm_claim_rejected";
const STATIC: [&str; 5] = [
    "centaeris.managed",
    "centaeris.deployment_id",
    "centaeris.environment_profile_digest",
    "centaeris.workspace_backing",
    "centaeris.data_budget",
];
const ALLOCATION: [&str; 7] = [
    "centaeris.container_id",
    "centaeris.execution_id",
    "centaeris.instance_id",
    "centaeris.environment_id",
    "centaeris.agent_run_id",
    "centaeris.allocation_owner",
    "centaeris.environment_authorization_digest",
];

pub fn claim_name(id: &str) -> Result<String, String> {
    if !hex_id(id) {
        return Err(INVALID.into());
    }
    Ok(format!("centaeris-claim-{id}"))
}

fn required<'a>(labels: &'a Value, key: &str) -> Result<&'a str, String> {
    labels[key]
        .as_str()
        .filter(|s| !s.trim().is_empty() && !s.chars().any(char::is_control))
        .ok_or_else(|| INVALID.into())
}

/// Return normal allocation labels only after the immutable claim, physical
/// container and completed rename all agree. Never adopt an idle container.
pub fn verified_labels(facts: &Value, volume: &Value) -> Result<Value, String> {
    let id = required(facts, "Id")?;
    let name = claim_name(id)?;
    let physical = &facts["Config"]["Labels"];
    let labels = &volume["Labels"];
    if volume["Name"] != name
        || volume["Driver"] != "local"
        || !(volume["Options"].is_null()
            || volume["Options"].as_object().is_some_and(|v| v.is_empty()))
        || facts["Mounts"]
            .as_array()
            .ok_or(INVALID)?
            .iter()
            .any(|m| m["Name"] == name)
        || physical["centaeris.prewarm"] != "1"
        || physical["centaeris.managed"] != "true"
        || physical["centaeris.workspace_backing"] != "dockerOverlayfs"
        || physical.as_object().ok_or(INVALID)?.keys().any(|k| {
            k.starts_with("centaeris.") && k != "centaeris.prewarm" && !STATIC.contains(&k.as_str())
        })
        || labels.as_object().ok_or(INVALID)?.len() != STATIC.len() + ALLOCATION.len()
    {
        return Err(INVALID.into());
    }
    for key in STATIC {
        if required(physical, key)? != labels[key] {
            return Err(INVALID.into());
        }
    }
    for key in ALLOCATION {
        required(labels, key)?;
    }
    let execution = required(labels, "centaeris.execution_id")?;
    let digest = format!("{:x}", Sha256::digest(execution.as_bytes()));
    let owner: EnvironmentTaskOwner =
        serde_json::from_str(required(labels, "centaeris.allocation_owner")?)
            .map_err(|_| INVALID)?;
    if labels["centaeris.container_id"] != id
        || facts["Name"] != format!("/centaeris-agent-run-{}", &digest[..24])
        || !matches!(owner, EnvironmentTaskOwner::AgentRun { run_id } if run_id == labels["centaeris.agent_run_id"])
        || !required(labels, "centaeris.instance_id")?
            .strip_prefix("instance_")
            .is_some_and(hex_id)
        || !digest_id(required(labels, "centaeris.environment_profile_digest")?)
        || !digest_id(required(
            labels,
            "centaeris.environment_authorization_digest",
        )?)
        || !required(labels, "centaeris.data_budget")?
            .parse::<u64>()
            .is_ok_and(|n| n > 0)
    {
        return Err(INVALID.into());
    }
    let mut result = labels.clone();
    result
        .as_object_mut()
        .ok_or(INVALID)?
        .remove("centaeris.container_id");
    Ok(result)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use serde_json::json;

    pub(crate) fn claimed() -> (Value, Value) {
        let id = "b".repeat(64);
        let common = json!({
            "centaeris.managed": "true",
            "centaeris.deployment_id": "ab139ed8-84dd-4ef1-8c32-3dc63d2e64c3",
            "centaeris.environment_profile_digest": format!("sha256:{}", "c".repeat(64)),
            "centaeris.workspace_backing": "dockerOverlayfs",
            "centaeris.data_budget": "1048576"
        });
        let mut facts = json!({
            "Id": id,
            "Name": "/centaeris-agent-run-d0adf2115938a120184e1736",
            "Image": format!("sha256:{}", "d".repeat(64)),
            "Config": {"Labels":common},
            "State":{"Running":true},
            "HostConfig":{"Runtime":"runsc","Privileged":false},
            "Mounts":[]
        });
        facts["Config"]["Labels"]["centaeris.prewarm"] = json!("1");
        let mut volume = json!({
            "Name": format!("centaeris-claim-{id}"),
            "Driver":"local",
            "Options":null,
            "Labels":{
                "centaeris.container_id": id,
                "centaeris.execution_id":"execution-test",
                "centaeris.instance_id":format!("instance_{}", "a".repeat(64)),
                "centaeris.environment_id":"env",
                "centaeris.agent_run_id":"run",
                "centaeris.allocation_owner":r#"{"kind":"agentRun","runId":"run"}"#,
                "centaeris.environment_authorization_digest":format!("sha256:{}", "e".repeat(64))
            }
        });
        volume["Labels"]
            .as_object_mut()
            .unwrap()
            .extend(common.as_object().unwrap().clone());
        (facts, volume)
    }

    #[test]
    fn only_a_complete_claim_yields_logical_labels() {
        let (facts, mut volume) = claimed();
        let labels = verified_labels(&facts, &volume).unwrap();
        volume["Options"] = json!({});
        assert_eq!(labels, verified_labels(&facts, &volume).unwrap());
        volume["Labels"]
            .as_object_mut()
            .unwrap()
            .remove("centaeris.container_id");
        assert_eq!(labels, volume["Labels"]);
    }

    #[test]
    fn rejects_partial_renames_foreign_or_malformed_claims_without_echoing_secrets() {
        let (facts, volume) = claimed();
        for (path, value) in [
            ("/Name", json!("other")),
            ("/Driver", json!("foreign")),
            ("/Options", json!({"device":"sensitive"})),
            ("/Labels/centaeris.container_id", json!("a".repeat(64))),
            ("/Labels/centaeris.execution_id", json!("other")),
            ("/Labels/centaeris.agent_run_id", json!("other")),
            ("/Labels/centaeris.allocation_owner", json!("sensitive")),
            ("/Labels/centaeris.deployment_id", json!("other")),
            (
                "/Labels/centaeris.environment_profile_digest",
                json!("other"),
            ),
            (
                "/Labels/centaeris.environment_authorization_digest",
                Value::Null,
            ),
            ("/Labels/centaeris.environment_id", json!("")),
            ("/Labels/centaeris.instance_id", json!("bad")),
            ("/Labels/centaeris.data_budget", json!("1")),
        ] {
            let mut wrong = volume.clone();
            *wrong.pointer_mut(path).unwrap() = value;
            assert_eq!(
                verified_labels(&facts, &wrong).unwrap_err(),
                INVALID,
                "{path}"
            );
        }
        let mut unknown = volume.clone();
        unknown["Labels"]["extra"] = json!("sensitive");
        assert!(verified_labels(&facts, &unknown).is_err());
        assert!(claim_name("../sensitive").is_err());
    }

    #[test]
    fn rejects_idle_mounted_or_prebound_instances() {
        let (facts, volume) = claimed();
        let mut idle = facts.clone();
        idle["Name"] = json!("/centaeris-standby");
        assert!(verified_labels(&idle, &volume).is_err());
        let mut mounted = facts.clone();
        mounted["Mounts"] = json!([{"Name": volume["Name"]}]);
        assert!(verified_labels(&mounted, &volume).is_err());
        for key in ALLOCATION {
            let mut mixed = facts.clone();
            mixed["Config"]["Labels"][key] = volume["Labels"][key].clone();
            assert!(verified_labels(&mixed, &volume).is_err());
        }
    }
}
