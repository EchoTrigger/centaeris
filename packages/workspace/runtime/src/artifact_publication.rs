use std::io::{Cursor, Read};
use std::sync::Arc;
use std::time::Duration;

use centaeris_core::execution::MAX_PUBLISHED_ARTIFACT_BYTES;
use reqwest::blocking::{Client, Response};
use reqwest::StatusCode;
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};
use unicode_normalization::is_nfc;

use crate::api_model_client::SubagentDispatch;
use crate::docker_execution_host::DockerExecutionHostRunner;

const API_STATUS_SCHEMA: &str = "artifact.publication.status.v1";
const API_STAGING_SCHEMA: &str = "artifact.publication.staging.v1";
const API_METADATA_SCHEMA: &str = "artifact.publication.v1";
pub(crate) const ARTIFACT_PUBLICATION_RESULT_SCHEMA: &str = "artifact.publication.result.v1";
const MAX_ATTEMPTS: usize = 3;

#[derive(Debug)]
pub(crate) struct ArtifactPublicationRequest {
    pub(crate) tool_call_id: String,
    pub(crate) path: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct ArtifactPublicationReceipt {
    pub(crate) publication_id: String,
    pub(crate) artifact_ref: String,
    pub(crate) filename: String,
    pub(crate) content_type: String,
    pub(crate) size_bytes: u64,
    pub(crate) sha256: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum PublicationFailure {
    InvalidPath,
    ArtifactUnreadable,
    StorageUnavailable,
    StorageMisconfigured,
    NotAuthorized,
    IntegrityCheckFailed,
    PublicationRejected,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum PublicationUncertainty {
    Staging,
    AcknowledgementLost,
    StatusUnavailable,
}

#[derive(Debug)]
pub(crate) enum ArtifactPublicationOutcome {
    Published(ArtifactPublicationReceipt),
    Failed {
        publication_id: Option<String>,
        reason: PublicationFailure,
    },
    Unconfirmed {
        publication_id: String,
        reason: PublicationUncertainty,
    },
}

pub(crate) struct WorkspaceArtifactPublicationPort {
    sandbox: Arc<DockerExecutionHostRunner>,
    api: ArtifactPublicationApi,
}

#[derive(Clone)]
struct ArtifactPublicationApi {
    child: Option<SubagentDispatch>,
    api_url: String,
    api_token: String,
    agent_run_id: String,
    authorization_digest: String,
    client: Client,
}

#[derive(Debug)]
enum PublicationStatus {
    Absent,
    Staging,
    Published(ArtifactPublicationReceipt),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ApiError {
    Rejected(PublicationFailure),
    Unavailable,
}

impl WorkspaceArtifactPublicationPort {
    pub(crate) fn new(
        sandbox: Arc<DockerExecutionHostRunner>,
        api_url: String,
        api_token: String,
        agent_run_id: String,
        authorization_digest: String,
    ) -> Result<Self, String> {
        if api_url.is_empty()
            || api_url.trim_end_matches('/') != api_url
            || api_token.trim().is_empty()
            || agent_run_id.trim().is_empty()
            || authorization_digest.trim().is_empty()
        {
            return Err("artifact publication binding is invalid".to_string());
        }
        Ok(Self {
            sandbox,
            api: ArtifactPublicationApi {
                child: None,
                api_url,
                api_token,
                agent_run_id,
                authorization_digest,
                client: Client::builder()
                    .connect_timeout(Duration::from_secs(3))
                    .redirect(reqwest::redirect::Policy::none())
                    .build()
                    .map_err(|error| format!("build artifact publisher failed: {error}"))?,
            },
        })
    }

    pub(crate) fn for_child(
        &self,
        sandbox: Arc<DockerExecutionHostRunner>,
        child: &SubagentDispatch,
    ) -> Self {
        Self {
            sandbox,
            api: ArtifactPublicationApi {
                child: Some(child.clone()),
                ..self.api.clone()
            },
        }
    }

    pub(crate) fn publish_artifact(
        &self,
        request: ArtifactPublicationRequest,
    ) -> ArtifactPublicationOutcome {
        let publication_id = self.api.publication_id(&request.tool_call_id);
        let prior = match self
            .api
            .status(&publication_id, &request.tool_call_id, None)
        {
            Ok(PublicationStatus::Published(receipt)) => {
                return ArtifactPublicationOutcome::Published(receipt);
            }
            Ok(PublicationStatus::Staging) => Some(PublicationUncertainty::Staging),
            Ok(PublicationStatus::Absent) => None,
            Err(ApiError::Unavailable) => {
                return ArtifactPublicationOutcome::Unconfirmed {
                    publication_id,
                    reason: PublicationUncertainty::StatusUnavailable,
                };
            }
            Err(ApiError::Rejected(reason)) => {
                return ArtifactPublicationOutcome::Failed {
                    publication_id: Some(publication_id),
                    reason,
                };
            }
        };
        let artifact = match self.sandbox.read_artifact(&request.path) {
            Ok(artifact) => artifact,
            Err(_) => {
                log_publication_issue(&publication_id, "read_artifact", "artifact_unreadable");
                return match prior {
                    Some(reason) => ArtifactPublicationOutcome::Unconfirmed {
                        publication_id,
                        reason,
                    },
                    None => ArtifactPublicationOutcome::Failed {
                        publication_id: Some(publication_id),
                        reason: PublicationFailure::ArtifactUnreadable,
                    },
                };
            }
        };
        let metadata = ApiPublicationMetadata {
            schema: API_METADATA_SCHEMA,
            child: self.api.child.as_ref(),
            publication_id: &publication_id,
            agent_run_id: &self.api.agent_run_id,
            authorization_digest: &self.api.authorization_digest,
            tool_call_id: &request.tool_call_id,
            filename: &artifact.metadata.filename,
            size_bytes: artifact.metadata.size_bytes,
            sha256: &artifact.metadata.sha256,
        };
        self.api.upload(&metadata, || artifact.reader(), prior)
    }
}

impl ArtifactPublicationApi {
    fn publication_id(&self, call_id: &str) -> String {
        // Retries under a new lease must recover the original receipt.
        let Some(child) = self.child.as_ref() else {
            return stable_artifact_publication_id(&self.agent_run_id, call_id);
        };
        let encoded =
            serde_json::to_vec(&[self.agent_run_id.as_str(), child.job_id.as_str(), call_id])
                .expect("serialize delegated artifact publication identity");
        format!("pub_{:x}", Sha256::digest(encoded))
    }

    fn status(
        &self,
        publication_id: &str,
        tool_call_id: &str,
        expected: Option<&ApiPublicationMetadata<'_>>,
    ) -> Result<PublicationStatus, ApiError> {
        let query = ApiPublicationStatusQuery {
            schema: API_STATUS_SCHEMA,
            child: self.child.as_ref(),
            publication_id,
            agent_run_id: &self.agent_run_id,
            authorization_digest: &self.authorization_digest,
            tool_call_id,
        };
        for _ in 0..MAX_ATTEMPTS {
            match self
                .client
                .post(format!("{}/internal/artifacts/status", self.api_url))
                .header("X-Internal-Token", self.api_token.as_str())
                .json(&query)
                .timeout(Duration::from_secs(10))
                .send()
            {
                Ok(response) => {
                    let result = match response.status() {
                        StatusCode::OK => decode_receipt(response, publication_id, expected)
                            .map(PublicationStatus::Published),
                        StatusCode::ACCEPTED => decode_staging(response, publication_id),
                        status => {
                            let code = decode_error_code(response);
                            if (status, code.as_deref())
                                == (
                                    StatusCode::NOT_FOUND,
                                    Some("artifact_publication_not_found"),
                                )
                            {
                                return Ok(PublicationStatus::Absent);
                            }
                            Err(classify_api_error(status, code.as_deref()))
                        }
                    };
                    if !matches!(result, Err(ApiError::Unavailable)) {
                        return result;
                    }
                }
                Err(error) if error.is_builder() => {
                    return Err(ApiError::Rejected(PublicationFailure::StorageMisconfigured));
                }
                Err(_) => {}
            }
        }
        log_publication_issue(publication_id, "status", "status_unavailable");
        Err(ApiError::Unavailable)
    }

    fn upload<R: Read + Send + 'static>(
        &self,
        metadata: &ApiPublicationMetadata<'_>,
        reader: impl Fn() -> Result<R, String>,
        mut uncertainty: Option<PublicationUncertainty>,
    ) -> ArtifactPublicationOutcome {
        let publication_id = metadata.publication_id;
        let failed = |reason| ArtifactPublicationOutcome::Failed {
            publication_id: Some(publication_id.to_string()),
            reason,
        };
        let unconfirmed = |reason| ArtifactPublicationOutcome::Unconfirmed {
            publication_id: publication_id.to_string(),
            reason,
        };
        let Ok(metadata_bytes) = serde_json::to_vec(metadata) else {
            return failed(PublicationFailure::PublicationRejected);
        };
        let Ok(metadata_len) = u32::try_from(metadata_bytes.len()) else {
            return failed(PublicationFailure::PublicationRejected);
        };
        let mut prefix = Vec::with_capacity(4 + metadata_bytes.len());
        prefix.extend_from_slice(&metadata_len.to_be_bytes());
        prefix.extend_from_slice(&metadata_bytes);
        let length = prefix.len() as u64 + metadata.size_bytes;

        for _ in 0..MAX_ATTEMPTS {
            let reader = match reader() {
                Ok(reader) => reader,
                Err(_) => {
                    log_publication_issue(publication_id, "upload", "artifact_spool_unavailable");
                    return uncertainty.map_or_else(
                        || failed(PublicationFailure::ArtifactUnreadable),
                        unconfirmed,
                    );
                }
            };
            let body = Cursor::new(prefix.clone()).chain(reader);
            let error = match self
                .client
                .post(format!("{}/internal/artifacts/publish", self.api_url))
                .header("X-Internal-Token", self.api_token.as_str())
                .header("Content-Type", "application/octet-stream")
                .body(reqwest::blocking::Body::sized(body, length))
                .timeout(Duration::from_secs(45))
                .send()
            {
                Ok(response) if response.status() == StatusCode::CREATED => {
                    if let Ok(receipt) = decode_receipt(response, publication_id, Some(metadata)) {
                        return ArtifactPublicationOutcome::Published(receipt);
                    }
                    // The API acknowledged a commit. Resolve an invalid receipt
                    // through status only, because another upload cannot verify it.
                    let reason =
                        match self.status(publication_id, metadata.tool_call_id, Some(metadata)) {
                            Ok(PublicationStatus::Published(receipt)) => {
                                return ArtifactPublicationOutcome::Published(receipt);
                            }
                            Ok(PublicationStatus::Staging) => PublicationUncertainty::Staging,
                            Ok(PublicationStatus::Absent) => {
                                PublicationUncertainty::AcknowledgementLost
                            }
                            Err(_) => PublicationUncertainty::StatusUnavailable,
                        };
                    return unconfirmed(reason);
                }
                Ok(response) => {
                    let status = response.status();
                    let code = decode_error_code(response);
                    classify_api_error(status, code.as_deref())
                }
                Err(error) if error.is_connect() => {
                    ApiError::Rejected(PublicationFailure::StorageUnavailable)
                }
                Err(error) if error.is_builder() => {
                    ApiError::Rejected(PublicationFailure::StorageMisconfigured)
                }
                Err(_) => ApiError::Unavailable,
            };
            match error {
                ApiError::Rejected(reason) => {
                    log_publication_issue(publication_id, "upload", reason.code());
                    match reason {
                        PublicationFailure::StorageUnavailable if uncertainty.is_none() => continue,
                        PublicationFailure::StorageUnavailable
                        | PublicationFailure::StorageMisconfigured
                            if uncertainty.is_some() => {}
                        _ => return failed(reason),
                    }
                }
                ApiError::Unavailable => {
                    log_publication_issue(publication_id, "upload", "acknowledgement_unavailable");
                }
            }

            // The API may already have committed. Reconcile this exact identity
            // before the next bounded upload attempt can reuse it.
            uncertainty = match self.status(publication_id, metadata.tool_call_id, Some(metadata)) {
                Ok(PublicationStatus::Published(receipt)) => {
                    return ArtifactPublicationOutcome::Published(receipt);
                }
                Ok(PublicationStatus::Staging) => Some(PublicationUncertainty::Staging),
                Ok(PublicationStatus::Absent) => Some(PublicationUncertainty::AcknowledgementLost),
                Err(ApiError::Rejected(reason)) => return failed(reason),
                Err(ApiError::Unavailable) => {
                    return unconfirmed(PublicationUncertainty::StatusUnavailable);
                }
            };
        }

        uncertainty.map_or_else(
            || failed(PublicationFailure::StorageUnavailable),
            unconfirmed,
        )
    }
}

impl PublicationFailure {
    pub(crate) fn code(self) -> &'static str {
        match self {
            Self::InvalidPath => "artifact_path_invalid",
            Self::ArtifactUnreadable => "artifact_unreadable",
            Self::StorageUnavailable => "artifact_storage_unavailable_before_dispatch",
            Self::StorageMisconfigured => "artifact_storage_misconfigured",
            Self::NotAuthorized => "artifact_publication_not_authorized",
            Self::IntegrityCheckFailed => "artifact_integrity_mismatch",
            Self::PublicationRejected => "artifact_publication_rejected",
        }
    }
}

fn stable_artifact_publication_id(agent_run_id: &str, tool_call_id: &str) -> String {
    let encoded = serde_json::to_vec(&[agent_run_id, tool_call_id])
        .expect("serialize artifact publication identity");
    format!("pub_{:x}", Sha256::digest(encoded))
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ApiPublicationStatusQuery<'a> {
    #[serde(flatten)]
    child: Option<&'a SubagentDispatch>,
    schema: &'static str,
    publication_id: &'a str,
    agent_run_id: &'a str,
    authorization_digest: &'a str,
    tool_call_id: &'a str,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ApiPublicationMetadata<'a> {
    #[serde(flatten)]
    child: Option<&'a SubagentDispatch>,
    schema: &'static str,
    publication_id: &'a str,
    agent_run_id: &'a str,
    authorization_digest: &'a str,
    tool_call_id: &'a str,
    filename: &'a str,
    size_bytes: u64,
    sha256: &'a str,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ApiPublicationResult {
    schema: String,
    publication_id: String,
    artifact_ref: String,
    filename: String,
    content_type: String,
    size_bytes: u64,
    sha256: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ApiPublicationStaging {
    schema: String,
    publication_id: String,
}

fn decode_staging(response: Response, publication_id: &str) -> Result<PublicationStatus, ApiError> {
    let value = response
        .json::<ApiPublicationStaging>()
        .map_err(|_| ApiError::Unavailable)?;
    if value.schema != API_STAGING_SCHEMA || value.publication_id != publication_id {
        log_publication_issue(publication_id, "status", "staging_binding_mismatch");
        return Err(ApiError::Rejected(PublicationFailure::IntegrityCheckFailed));
    }
    Ok(PublicationStatus::Staging)
}

fn decode_receipt(
    response: Response,
    publication_id: &str,
    expected: Option<&ApiPublicationMetadata<'_>>,
) -> Result<ArtifactPublicationReceipt, ApiError> {
    let value = response
        .json::<ApiPublicationResult>()
        .map_err(|_| ApiError::Unavailable)?;
    let artifact_id = value
        .artifact_ref
        .strip_prefix("artifact:")
        .unwrap_or_default();
    let sha256 = value.sha256.strip_prefix("sha256:").unwrap_or_default();
    if value.schema != ARTIFACT_PUBLICATION_RESULT_SCHEMA
        || value.publication_id != publication_id
        || artifact_id.is_empty()
        || artifact_id.len() > 160
        || !artifact_id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-' | b':' | b'.'))
        || value.filename.is_empty()
        || value.filename.len() > 255
        || value.filename.trim() != value.filename
        || matches!(value.filename.as_str(), "." | "..")
        || value.filename.contains(['/', '\\'])
        || value.filename.chars().any(char::is_control)
        || !is_nfc(&value.filename)
        || value.content_type.is_empty()
        || value.content_type.len() > 160
        || value.content_type.chars().any(char::is_control)
        || value.size_bytes > MAX_PUBLISHED_ARTIFACT_BYTES
        || sha256.len() != 64
        || sha256
            .bytes()
            .any(|byte| !byte.is_ascii_digit() && !(b'a'..=b'f').contains(&byte))
        || expected.is_some_and(|metadata| {
            metadata.filename != value.filename
                || metadata.size_bytes != value.size_bytes
                || metadata.sha256 != value.sha256
        })
    {
        log_publication_issue(publication_id, "receipt", "receipt_binding_mismatch");
        return Err(ApiError::Rejected(PublicationFailure::IntegrityCheckFailed));
    }
    Ok(ArtifactPublicationReceipt {
        publication_id: value.publication_id,
        artifact_ref: value.artifact_ref,
        filename: value.filename,
        content_type: value.content_type,
        size_bytes: value.size_bytes,
        sha256: value.sha256,
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ApiErrorResponse {
    error: String,
}

fn decode_error_code(response: Response) -> Option<String> {
    response
        .json::<ApiErrorResponse>()
        .ok()
        .map(|value| value.error)
}

fn classify_api_error(status: StatusCode, code: Option<&str>) -> ApiError {
    use PublicationFailure::*;
    let reason = match (status, code) {
        (StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN, _)
        | (StatusCode::NOT_FOUND, Some("artifact_agent_run_not_found")) => NotAuthorized,
        (
            StatusCode::INTERNAL_SERVER_ERROR,
            Some("artifact_storage_unavailable_before_dispatch"),
        ) => StorageUnavailable,
        (StatusCode::INTERNAL_SERVER_ERROR, Some("artifact_storage_misconfigured")) => {
            StorageMisconfigured
        }
        (
            StatusCode::CONFLICT,
            Some(
                "artifact_integrity_mismatch"
                | "artifact_storage_integrity_mismatch"
                | "artifact_storage_missing"
                | "artifact_agent_run_authorization_invalid"
                | "artifact_publication_identity_mismatch"
                | "artifact_publication_idempotency_conflict"
                | "artifact_publication_state_conflict"
                | "artifact_publish_state_conflict",
            ),
        ) => IntegrityCheckFailed,
        (
            StatusCode::BAD_REQUEST,
            Some(
                "artifact_filename_invalid"
                | "artifact_size_invalid"
                | "artifact_sha256_invalid"
                | "artifact_publication_content_length_invalid"
                | "artifact_publication_metadata_length_invalid"
                | "artifact_publication_metadata_invalid"
                | "artifact_publication_content_length_mismatch"
                | "artifact_publication_body_truncated"
                | "artifact_publication_fields_mismatch"
                | "artifact_publication_schema_mismatch"
                | "artifact_publication_status_fields_mismatch"
                | "artifact_publication_status_schema_mismatch"
                | "artifact_publication_id_invalid"
                | "artifact_authorization_digest_invalid"
                | "artifact_agentRunId_invalid"
                | "artifact_toolCallId_invalid"
                | "invalid_json",
            ),
        )
        | (StatusCode::CONFLICT, Some("artifact_filename_conflict" | "artifact_run_terminal"))
        | (
            StatusCode::PAYLOAD_TOO_LARGE,
            Some(
                "artifact_size_limit_exceeded"
                | "artifact_count_limit_exceeded"
                | "artifact_total_size_limit_exceeded",
            ),
        )
        | (StatusCode::INTERNAL_SERVER_ERROR, Some("artifact_storage_write_rejected")) => {
            PublicationRejected
        }
        _ => return ApiError::Unavailable,
    };
    ApiError::Rejected(reason)
}

fn log_publication_issue(publication_id: &str, operation: &str, reason_code: &str) {
    eprintln!(
        "{}",
        json!({
            "event": "artifact_publication_issue",
            "publicationId": publication_id,
            "operation": operation,
            "reasonCode": reason_code,
        })
    );
}

#[cfg(test)]
mod tests {
    use std::cell::Cell;
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;
    use std::thread::{self, JoinHandle};

    use serde_json::Value;

    use super::*;

    const TOOL_CALL_ID: &str = "publish-call";
    const BYTES: &[u8] = b"report";
    const SHA256: &str = "sha256:845e91831319e89c4d656bdb80c278ac09a7230d61e5dfd2e1b1fbb436ac8917";

    struct Reply {
        path: &'static str,
        response: Option<(u16, Value)>,
    }

    fn scripted_api(replies: Vec<Reply>) -> (ArtifactPublicationApi, JoinHandle<()>) {
        scripted_api_for(None, replies)
    }

    fn scripted_api_for(
        child: Option<SubagentDispatch>,
        replies: Vec<Reply>,
    ) -> (ArtifactPublicationApi, JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let api = ArtifactPublicationApi {
            child: child.clone(),
            api_url: format!("http://{}", listener.local_addr().unwrap()),
            api_token: "fixture".into(),
            agent_run_id: "run-fixture".into(),
            authorization_digest: format!("sha256:{}", "a".repeat(64)),
            client: Client::builder().no_proxy().build().unwrap(),
        };
        let publication_id = api.publication_id(TOOL_CALL_ID);
        let observed = thread::spawn(move || {
            for Reply { path, response } in replies {
                let (connection, _) = listener.accept().unwrap();
                connection
                    .set_read_timeout(Some(Duration::from_secs(5)))
                    .unwrap();
                let mut reader = BufReader::new(connection);
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                assert_eq!(
                    line.trim_end(),
                    format!("POST /internal/artifacts/{path} HTTP/1.1")
                );
                let mut content_length = None;
                loop {
                    line.clear();
                    assert_ne!(reader.read_line(&mut line).unwrap(), 0);
                    if line == "\r\n" {
                        break;
                    }
                    if let Some((name, length)) = line.split_once(':') {
                        if name.eq_ignore_ascii_case("content-length") {
                            content_length = Some(length.trim().parse::<usize>().unwrap());
                        }
                    }
                }
                let mut body = vec![0; content_length.expect("known request length")];
                reader.read_exact(&mut body).unwrap();
                let metadata: Value = if path == "publish" {
                    let length = u32::from_be_bytes(body[..4].try_into().unwrap()) as usize;
                    assert_eq!(&body[4 + length..], BYTES);
                    serde_json::from_slice(&body[4..4 + length]).unwrap()
                } else {
                    serde_json::from_slice(&body).unwrap()
                };
                assert_eq!(metadata["publicationId"], publication_id);
                assert_eq!(metadata["toolCallId"], TOOL_CALL_ID);
                assert_eq!(metadata["agentRunId"], "run-fixture");
                if let Some(child) = &child {
                    assert_eq!(metadata["subagentJobId"], child.job_id);
                    assert_eq!(metadata["subagentLeaseOwner"], child.lease_owner);
                    assert!(metadata.get("sessionId").is_none());
                } else {
                    assert!(metadata.get("subagentJobId").is_none());
                    assert!(metadata.get("subagentLeaseOwner").is_none());
                }
                if let Some((status, value)) = response {
                    let payload = value.to_string();
                    write!(
                        reader.get_mut(),
                        "HTTP/1.1 {status} Fixture\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
                        payload.len()
                    )
                    .unwrap();
                }
            }
        });
        (api, observed)
    }

    fn upload_fixture(api: &ArtifactPublicationApi) -> ArtifactPublicationOutcome {
        upload_fixture_with_attempt_count(api).0
    }

    fn upload_fixture_with_attempt_count(
        api: &ArtifactPublicationApi,
    ) -> (ArtifactPublicationOutcome, usize) {
        let publication_id = api.publication_id(TOOL_CALL_ID);
        let attempts = Cell::new(0);
        let outcome = api.upload(
            &ApiPublicationMetadata {
                schema: API_METADATA_SCHEMA,
                child: api.child.as_ref(),
                publication_id: &publication_id,
                agent_run_id: &api.agent_run_id,
                authorization_digest: &api.authorization_digest,
                tool_call_id: TOOL_CALL_ID,
                filename: "report.txt",
                size_bytes: BYTES.len() as u64,
                sha256: SHA256,
            },
            || {
                attempts.set(attempts.get() + 1);
                Ok(Cursor::new(BYTES))
            },
            None,
        );
        (outcome, attempts.get())
    }

    fn fixture_receipt(publication_id: &str) -> Value {
        json!({
            "schema": ARTIFACT_PUBLICATION_RESULT_SCHEMA,
            "publicationId": publication_id,
            "artifactRef": "artifact:report",
            "filename": "report.txt",
            "contentType": "text/plain",
            "sizeBytes": BYTES.len(),
            "sha256": SHA256,
        })
    }

    #[test]
    fn child_upload_and_lost_ack_recovery_use_the_current_lease_and_a_stable_job_key() {
        let expected = format!(
            "pub_{:x}",
            Sha256::digest(br#"["run-fixture","job-a","publish-call"]"#)
        );
        for lease in ["lease-1", "lease-2"] {
            let (mut api, observed) = scripted_api_for(
                Some(SubagentDispatch::new("job-a", "branch-a", lease)),
                vec![
                    Reply {
                        path: "publish",
                        response: None,
                    },
                    Reply {
                        path: "status",
                        response: Some((200, fixture_receipt(&expected))),
                    },
                ],
            );
            assert_eq!(api.publication_id(TOOL_CALL_ID), expected);
            let (outcome, attempts) = upload_fixture_with_attempt_count(&api);
            assert!(matches!(outcome, ArtifactPublicationOutcome::Published(_)));
            assert_eq!(attempts, 1);
            observed.join().unwrap();
            api.child = Some(SubagentDispatch::new("job-b", "branch-b", lease));
            assert_ne!(api.publication_id(TOOL_CALL_ID), expected);
            api.child = None;
            assert_ne!(api.publication_id(TOOL_CALL_ID), expected);
        }
    }

    #[test]
    fn missing_http_acknowledgement_recovers_the_verified_receipt_without_reupload() {
        let publication_id = stable_artifact_publication_id("run-fixture", TOOL_CALL_ID);
        let (api, observed) = scripted_api(vec![
            Reply {
                path: "publish",
                response: None,
            },
            Reply {
                path: "status",
                response: Some((200, fixture_receipt(&publication_id))),
            },
        ]);
        let ArtifactPublicationOutcome::Published(receipt) = upload_fixture(&api) else {
            panic!("expected the verified receipt for the original publication");
        };
        assert_eq!(receipt.publication_id, publication_id);
        assert_eq!(receipt.content_type, "text/plain");
        observed.join().unwrap();
    }

    #[test]
    fn mismatched_upload_receipt_recovers_only_the_original_publication() {
        let publication_id = stable_artifact_publication_id("run-fixture", TOOL_CALL_ID);
        let foreign_id = stable_artifact_publication_id("another-run", TOOL_CALL_ID);
        let (api, observed) = scripted_api(vec![
            Reply {
                path: "publish",
                response: Some((201, fixture_receipt(&foreign_id))),
            },
            Reply {
                path: "status",
                response: Some((200, fixture_receipt(&publication_id))),
            },
        ]);
        let (outcome, attempts) = upload_fixture_with_attempt_count(&api);
        let ArtifactPublicationOutcome::Published(receipt) = outcome else {
            panic!("expected the verified receipt from the original publication status");
        };
        assert_eq!(attempts, 1, "the original bytes must be uploaded only once");
        assert_eq!(receipt.publication_id, publication_id);
        assert_eq!(receipt.size_bytes, BYTES.len() as u64);
        assert_eq!(receipt.sha256, SHA256);
        observed.join().unwrap();
    }

    #[test]
    fn unverified_upload_receipt_stays_unconfirmed_when_status_is_staging() {
        let publication_id = stable_artifact_publication_id("run-fixture", TOOL_CALL_ID);
        let mut wrong_receipt = fixture_receipt(&publication_id);
        wrong_receipt["sizeBytes"] = json!(BYTES.len() + 1);
        let (api, observed) = scripted_api(vec![
            Reply {
                path: "publish",
                response: Some((201, wrong_receipt)),
            },
            Reply {
                path: "status",
                response: Some((
                    202,
                    json!({"schema": API_STAGING_SCHEMA, "publicationId": publication_id}),
                )),
            },
        ]);
        let (outcome, attempts) = upload_fixture_with_attempt_count(&api);
        assert!(matches!(
            outcome,
            ArtifactPublicationOutcome::Unconfirmed {
                publication_id: id,
                reason: PublicationUncertainty::Staging,
            } if id == publication_id
        ));
        assert_eq!(
            attempts, 1,
            "an invalid receipt must only trigger a status check"
        );
        observed.join().unwrap();
    }

    #[test]
    fn storage_configuration_rejection_is_a_definite_failure() {
        let (api, observed) = scripted_api(vec![Reply {
            path: "publish",
            response: Some((500, json!({"error": "artifact_storage_misconfigured"}))),
        }]);
        assert!(matches!(
            upload_fixture(&api),
            ArtifactPublicationOutcome::Failed {
                publication_id: Some(id),
                reason: PublicationFailure::StorageMisconfigured,
            } if id == stable_artifact_publication_id("run-fixture", TOOL_CALL_ID)
        ));
        observed.join().unwrap();
    }

    #[test]
    fn unresolved_upload_distinguishes_staging_and_no_record() {
        let publication_id = stable_artifact_publication_id("run-fixture", TOOL_CALL_ID);
        for (status, expected) in [
            (
                (
                    202,
                    json!({"schema": API_STAGING_SCHEMA, "publicationId": publication_id}),
                ),
                PublicationUncertainty::Staging,
            ),
            (
                (404, json!({"error": "artifact_publication_not_found"})),
                PublicationUncertainty::AcknowledgementLost,
            ),
        ] {
            let mut replies = Vec::new();
            for _ in 0..MAX_ATTEMPTS {
                replies.push(Reply {
                    path: "publish",
                    response: Some((500, json!({"error": "artifact_storage_write_unresolved"}))),
                });
                replies.push(Reply {
                    path: "status",
                    response: Some(status.clone()),
                });
            }
            let (api, observed) = scripted_api(replies);
            assert!(matches!(
                upload_fixture(&api),
                ArtifactPublicationOutcome::Unconfirmed { publication_id: id, reason }
                    if id == publication_id && reason == expected
            ));
            observed.join().unwrap();
        }
    }

    #[test]
    fn status_reconciliation_does_not_treat_an_unrecognized_404_as_absent() {
        let publication_id = stable_artifact_publication_id("run-fixture", TOOL_CALL_ID);
        let mut replies = vec![Reply {
            path: "publish",
            response: Some((500, json!({"error": "unexpected_fixture_error"}))),
        }];
        for _ in 0..MAX_ATTEMPTS {
            replies.push(Reply {
                path: "status",
                response: Some((404, json!({"error": "unexpected_fixture_error"}))),
            });
        }
        let (api, observed) = scripted_api(replies);
        assert!(matches!(
            upload_fixture(&api),
            ArtifactPublicationOutcome::Unconfirmed {
                publication_id: id,
                reason: PublicationUncertainty::StatusUnavailable,
            } if id == publication_id
        ));
        observed.join().unwrap();
    }
}
