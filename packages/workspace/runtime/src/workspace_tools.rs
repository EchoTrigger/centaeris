use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;

use centaeris_core::tool::layer::{
    DynamicToolProvider, DynamicToolProviderRequest, DynamicToolProviderResponse, ToolExecutionFact,
};
use centaeris_core::tool::{DynamicToolContract, ToolTurnBehavior};
use serde::{Deserialize, Serialize};
use serde_json::json;
#[cfg(test)]
use serde_json::Value;

use crate::artifact_publication::{
    ArtifactPublicationOutcome, ArtifactPublicationReceipt, ArtifactPublicationRequest,
    PublicationFailure, PublicationUncertainty, WorkspaceArtifactPublicationPort,
    ARTIFACT_PUBLICATION_RESULT_SCHEMA,
};
pub(crate) const ARTIFACT_PROVIDER_ID: &str = "centaeris.artifact";
const PUBLISH_ARTIFACT_TOOL_NAME: &str = "publish_artifact";

pub(crate) fn workspace_tool_contracts() -> Vec<DynamicToolContract> {
    vec![publish_artifact_contract()]
}

fn publish_artifact_contract() -> DynamicToolContract {
    DynamicToolContract {
        name: PUBLISH_ARTIFACT_TOOL_NAME.to_string(),
        category: "runtime.output".to_string(),
        summary: "Publish one completed delivery file from /mnt/data. Call once per file only after writing is complete. Only a published result confirms delivery. If the result is failed or unconfirmed, follow nextAction and report the status accurately. Leave attachment links to Runtime, which appends confirmed attachments after the final Markdown.".to_string(),
        input_schema: json!({
            "type": "object",
            "properties": {
                "path": { "type": "string", "pattern": "^/mnt/data/.+", "description": "Canonical absolute path to one completed regular file inside /mnt/data." }
            },
            "required": ["path"],
            "additionalProperties": false
        }),
        provider_id: ARTIFACT_PROVIDER_ID.to_string(),
        scopes: vec![],
        concurrency_safe: false,
        turn_behavior: ToolTurnBehavior::ContinueTurn,
    }
}

pub(crate) struct WorkspaceArtifactToolProvider {
    port: Arc<WorkspaceArtifactPublicationPort>,
}

impl WorkspaceArtifactToolProvider {
    pub(crate) fn new(port: Arc<WorkspaceArtifactPublicationPort>) -> Self {
        Self { port }
    }
}

impl DynamicToolProvider for WorkspaceArtifactToolProvider {
    fn provider_id(&self) -> &str {
        ARTIFACT_PROVIDER_ID
    }

    fn execute<'a>(
        &'a self,
        request: DynamicToolProviderRequest,
    ) -> Pin<Box<dyn Future<Output = Result<DynamicToolProviderResponse, String>> + Send + 'a>>
    {
        let port = self.port.clone();
        Box::pin(async move {
            tokio::task::spawn_blocking(move || execute_publish_artifact(request, port.as_ref()))
                .await
                .map_err(|error| format!("workspace artifact provider task failed: {error}"))?
        })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PublishArtifactArgs {
    path: String,
}

fn execute_publish_artifact(
    request: DynamicToolProviderRequest,
    port: &WorkspaceArtifactPublicationPort,
) -> Result<DynamicToolProviderResponse, String> {
    execute_publish_artifact_with(request, |request| port.publish_artifact(request))
}

fn execute_publish_artifact_with(
    request: DynamicToolProviderRequest,
    publish: impl FnOnce(ArtifactPublicationRequest) -> ArtifactPublicationOutcome,
) -> Result<DynamicToolProviderResponse, String> {
    validate_provider_request(&request, PUBLISH_ARTIFACT_TOOL_NAME, ARTIFACT_PROVIDER_ID)?;
    let args = serde_json::from_str::<PublishArtifactArgs>(&request.args_json)
        .ok()
        .filter(|args| is_canonical_artifact_path(&args.path));
    let Some(args) = args else {
        return publication_response(
            ArtifactPublicationOutcome::Failed {
                publication_id: None,
                reason: PublicationFailure::InvalidPath,
            },
            &request.tool_call_id,
        );
    };
    let tool_call_id = request.tool_call_id;
    let outcome = publish(ArtifactPublicationRequest {
        tool_call_id: tool_call_id.clone(),
        path: args.path,
    });
    publication_response(outcome, &tool_call_id)
}

#[derive(Serialize)]
#[serde(
    tag = "status",
    rename_all = "camelCase",
    rename_all_fields = "camelCase"
)]
enum ModelPublicationResult<'a> {
    Published {
        schema: &'static str,
        #[serde(flatten)]
        receipt: &'a ArtifactPublicationReceipt,
        output_ref: &'a str,
    },
    Failed {
        schema: &'static str,
        #[serde(skip_serializing_if = "Option::is_none")]
        publication_id: Option<&'a str>,
        reason_code: &'static str,
        next_action: &'static str,
        message: &'static str,
    },
    Unconfirmed {
        schema: &'static str,
        publication_id: &'a str,
        reason_code: &'static str,
        next_action: &'static str,
        message: &'static str,
    },
}

fn publication_response(
    outcome: ArtifactPublicationOutcome,
    tool_call_id: &str,
) -> Result<DynamicToolProviderResponse, String> {
    let mut facts = Vec::new();
    let result = match &outcome {
        ArtifactPublicationOutcome::Published(receipt) => {
            facts.push(ToolExecutionFact::ArtifactPublished(json!({
                "publicationId": receipt.publication_id,
                "artifactRef": receipt.artifact_ref,
                "toolCallId": tool_call_id,
                "filename": receipt.filename,
                "sizeBytes": receipt.size_bytes,
                "sha256": receipt.sha256,
            })));
            ModelPublicationResult::Published {
                schema: ARTIFACT_PUBLICATION_RESULT_SCHEMA,
                receipt,
                output_ref: &receipt.artifact_ref,
            }
        }
        ArtifactPublicationOutcome::Failed {
            publication_id,
            reason,
        } => {
            let (next_action, message) = match reason {
                PublicationFailure::InvalidPath => (
                    "correctPath",
                    "Use one canonical absolute path to a completed regular file inside /mnt/data.",
                ),
                PublicationFailure::ArtifactUnreadable => (
                    "checkFile",
                    "Runtime could not read and verify the file. Check that the path points to a readable regular file within the artifact size limit.",
                ),
                PublicationFailure::StorageUnavailable => (
                    "reportFailure",
                    "Artifact storage was unavailable before dispatch. The file was not published by this attempt.",
                ),
                PublicationFailure::StorageMisconfigured => (
                    "contactOperator",
                    "Artifact storage requires operator attention. The file was not published by this attempt.",
                ),
                PublicationFailure::NotAuthorized => (
                    "reportFailure",
                    "This run is no longer authorized to publish or verify this artifact.",
                ),
                PublicationFailure::IntegrityCheckFailed => (
                    "contactOperator",
                    "Runtime could not verify the stored artifact or its publication receipt.",
                ),
                PublicationFailure::PublicationRejected => (
                    "reportFailure",
                    "The Workspace rejected the publication request. Report that delivery failed.",
                ),
            };
            ModelPublicationResult::Failed {
                schema: ARTIFACT_PUBLICATION_RESULT_SCHEMA,
                publication_id: publication_id.as_deref(),
                reason_code: reason.code(),
                next_action,
                message,
            }
        }
        ArtifactPublicationOutcome::Unconfirmed {
            publication_id,
            reason,
        } => {
            let (reason_code, message) = match reason {
                PublicationUncertainty::Staging => (
                    "artifact_publication_staging",
                    "The original publication is still staging. Report that delivery is unconfirmed and do not publish it again.",
                ),
                PublicationUncertainty::AcknowledgementLost => (
                    "artifact_publication_acknowledgement_lost",
                    "Runtime could not confirm the original upload and no publication record was observed. Report that delivery is unconfirmed and do not publish it again.",
                ),
                PublicationUncertainty::StatusUnavailable => (
                    "artifact_publication_status_unavailable",
                    "Runtime could not check the original publication status. Report that delivery is unconfirmed and do not publish it again.",
                ),
            };
            ModelPublicationResult::Unconfirmed {
                schema: ARTIFACT_PUBLICATION_RESULT_SCHEMA,
                publication_id,
                reason_code,
                next_action: "reportUnconfirmed",
                message,
            }
        }
    };
    let is_error = !matches!(outcome, ArtifactPublicationOutcome::Published(_));
    let details = serde_json::to_value(result)
        .map_err(|error| format!("serialize artifact publication result: {error}"))?;
    Ok(DynamicToolProviderResponse {
        content: details.to_string(),
        details,
        is_error,
        facts,
        transition_reason: (!is_error).then(|| "workspace_artifact_publication".to_string()),
    })
}

fn is_canonical_artifact_path(path: &str) -> bool {
    let Some(relative) = path.strip_prefix("/mnt/data/") else {
        return false;
    };
    path.trim() == path
        && !path.contains('\\')
        && unicode_normalization::is_nfc(path)
        && !path.chars().any(char::is_control)
        && relative
            .split('/')
            .all(|part| !part.is_empty() && !matches!(part, "." | ".."))
}

fn validate_provider_request(
    request: &DynamicToolProviderRequest,
    tool_name: &str,
    provider_id: &str,
) -> Result<(), String> {
    if request.tool_name != tool_name
        || request.contract.name != tool_name
        || request.contract.provider_id.as_deref() != Some(provider_id)
        || request
            .contract
            .schema_hash
            .as_deref()
            .is_none_or(str::is_empty)
        || !request.contract.dynamic
    {
        return Err("workspace dynamic tool identity mismatch".to_string());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use centaeris_core::tool::DynamicToolRegistry;

    fn assert_snake_case_properties(value: &Value) {
        match value {
            Value::Object(object) => {
                if let Some(properties) = object.get("properties").and_then(Value::as_object) {
                    for key in properties.keys() {
                        assert!(
                            key.chars().all(|character| {
                                character.is_ascii_lowercase()
                                    || character.is_ascii_digit()
                                    || character == '_'
                            }),
                            "model tool parameter is not lower_snake_case: {key}"
                        );
                    }
                }
                for nested in object.values() {
                    assert_snake_case_properties(nested);
                }
            }
            Value::Array(items) => {
                for nested in items {
                    assert_snake_case_properties(nested);
                }
            }
            _ => {}
        }
    }

    #[test]
    fn workspace_contracts_are_exact_and_exclude_retired_knowledge_search() {
        let contracts = workspace_tool_contracts();
        assert_eq!(contracts.len(), 1);
        assert_eq!(contracts[0].name, PUBLISH_ARTIFACT_TOOL_NAME);
        assert_eq!(contracts[0].provider_id, ARTIFACT_PROVIDER_ID);
        assert!(contracts
            .iter()
            .all(|contract| contract.input_schema["additionalProperties"] == json!(false)));
        for contract in &contracts {
            assert_snake_case_properties(&contract.input_schema);
        }
        assert!(!contracts
            .iter()
            .any(|contract| contract.name == "search_knowledge"));
    }

    #[test]
    fn artifact_path_rejects_non_canonical_workspace_paths() {
        assert!(is_canonical_artifact_path("/mnt/data/report.docx"));
        for path in [
            "report.docx",
            "/mnt/data/../report.docx",
            "/mnt/data//mnt/data/report.docx",
            "/mnt/data/report\\copy.docx",
            "/mnt/data/report.docx/",
        ] {
            assert!(!is_canonical_artifact_path(path), "accepted {path}");
        }
    }

    #[test]
    fn artifact_contract_produces_a_typed_publication_fact() {
        let registry = DynamicToolRegistry::from_contracts(vec![publish_artifact_contract()])
            .expect("artifact registry");
        let contract = registry
            .find_contract(PUBLISH_ARTIFACT_TOOL_NAME)
            .expect("artifact contract");
        let response = execute_publish_artifact_with(
            DynamicToolProviderRequest {
                tool_call_id: "call_publish".to_string(),
                tool_name: PUBLISH_ARTIFACT_TOOL_NAME.to_string(),
                args_json: r#"{"path":"/mnt/data/report.docx"}"#.to_string(),
                contract,
                cancellation_probe: None,
            },
            |request| {
                ArtifactPublicationOutcome::Published(ArtifactPublicationReceipt {
                    publication_id: format!("pub_{}", "a".repeat(64)),
                    artifact_ref: "artifact:report".to_string(),
                    filename: request
                        .path
                        .rsplit('/')
                        .next()
                        .expect("validated path")
                        .to_string(),
                    content_type:
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                            .to_string(),
                    size_bytes: 42,
                    sha256: format!("sha256:{}", "b".repeat(64)),
                })
            },
        )
        .expect("artifact response");
        assert!(!response.is_error);
        assert_eq!(response.details["status"], "published");
        assert_eq!(
            response.details["contentType"],
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        );
        assert_eq!(
            serde_json::from_str::<Value>(&response.content).unwrap(),
            response.details
        );
        let [ToolExecutionFact::ArtifactPublished(fact)] = response.facts.as_slice() else {
            panic!("expected one verified publication fact");
        };
        assert_eq!(
            *fact,
            json!({
                "publicationId": format!("pub_{}", "a".repeat(64)),
                "artifactRef": "artifact:report",
                "toolCallId": "call_publish",
                "filename": "report.docx",
                "sizeBytes": 42,
                "sha256": format!("sha256:{}", "b".repeat(64)),
            })
        );
    }

    #[test]
    fn unsuccessful_publication_reports_structured_status_and_no_fact() {
        let publication_id = format!("pub_{}", "a".repeat(64));
        let request = DynamicToolProviderRequest {
            tool_call_id: "call_publish".to_string(),
            tool_name: PUBLISH_ARTIFACT_TOOL_NAME.to_string(),
            args_json: r#"{"path":"/mnt/data/report.docx"}"#.to_string(),
            contract: DynamicToolRegistry::from_contracts(vec![publish_artifact_contract()])
                .expect("artifact registry")
                .find_contract(PUBLISH_ARTIFACT_TOOL_NAME)
                .expect("artifact contract"),
            cancellation_probe: None,
        };
        for (outcome, status, reason_code, action) in [
            (
                ArtifactPublicationOutcome::Failed {
                    publication_id: Some(publication_id.clone()),
                    reason: PublicationFailure::StorageMisconfigured,
                },
                "failed",
                "artifact_storage_misconfigured",
                "contactOperator",
            ),
            (
                ArtifactPublicationOutcome::Unconfirmed {
                    publication_id: publication_id.clone(),
                    reason: PublicationUncertainty::Staging,
                },
                "unconfirmed",
                "artifact_publication_staging",
                "reportUnconfirmed",
            ),
        ] {
            let response = execute_publish_artifact_with(request.clone(), |_| outcome).unwrap();
            assert!(response.is_error);
            assert!(response.facts.is_empty());
            assert_eq!(response.details["status"], status);
            assert_eq!(response.details["publicationId"], publication_id);
            assert_eq!(response.details["reasonCode"], reason_code);
            assert_eq!(response.details["nextAction"], action);
            assert!(response.details.get("artifactRef").is_none());
            assert!(response.details.get("outputRef").is_none());
            assert_eq!(
                serde_json::from_str::<Value>(&response.content).unwrap(),
                response.details
            );
        }
    }
}
