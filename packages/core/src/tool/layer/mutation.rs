use std::collections::HashMap;
use std::fmt::Write;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use serde_json::json;
use sha2::{Digest, Sha256};
use similar::{DiffTag, TextDiff};

use super::outcome::{FileToolError, FileToolErrorKind, FileToolOutcome};
use super::{now_ms, FileMutationCommitRequest, ToolRuntimeContext};
use crate::execution::{
    ExecutionFileSystemOperation, ExecutionFileSystemOutput, ExecutionPathKind,
};
use crate::session::reliability::{
    AcquireResourceClaimDisposition, AcquireResourceClaimRequest, ReleaseResourceClaimRequest,
    ResourceClaimStorePort,
};
use crate::tool::WORKSPACE_MUTATION_MAX_BYTES;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum MutationKind {
    Edit,
    Write,
}

pub(super) struct PreparedMutation {
    pub content: Vec<u8>,
    pub diff: WriteDiffPreview,
}

pub(super) struct CommittedMutation {
    pub display_path: String,
    pub existed: bool,
    pub previous_file_hash: Option<String>,
    pub file_hash: String,
    pub bytes_written: usize,
    pub diff: WriteDiffPreview,
}

// Keep tool transformations separate from the shared write and record sequence.
pub(super) fn execute_file_mutation(
    raw_path: &str,
    runtime_context: &ToolRuntimeContext,
    kind: MutationKind,
    prepare: impl FnOnce(&str, Option<&[u8]>) -> Result<PreparedMutation, FileToolError>,
    finish: impl FnOnce(CommittedMutation) -> FileToolOutcome,
) -> Result<FileToolOutcome, FileToolError> {
    let tool_name = match kind {
        MutationKind::Edit => "edit",
        MutationKind::Write => "write",
    };
    let binding = runtime_context
        .execution_host_binding()
        .map_err(|message| {
            FileToolError::new(FileToolErrorKind::Io, message).with_model_path(raw_path)
        })?;
    let inspection = binding
        .run_file_system_operation(raw_path, ExecutionFileSystemOperation::InspectMutationPath)
        .map_err(|error| FileToolError::from_execution_host(error).with_model_path(raw_path))?;
    let ExecutionFileSystemOutput::InspectMutationPath(inspection) = inspection else {
        return Err(FileToolError::new(
            FileToolErrorKind::Io,
            format!(
                "execution host returned the wrong filesystem result for {tool_name} inspection"
            ),
        ));
    };
    if (inspection.exists && inspection.kind != Some(ExecutionPathKind::File))
        || (kind == MutationKind::Edit && !inspection.exists)
    {
        return Err(FileToolError::new(
            FileToolErrorKind::InvalidInput,
            match kind {
                MutationKind::Edit => format!(
                    "edit target is not an existing file: {}",
                    inspection.identity.display_path
                ),
                MutationKind::Write => format!(
                    "write target is not a file: {}",
                    inspection.identity.display_path
                ),
            },
        ));
    }
    let display_path = inspection.identity.display_path.clone();
    let path_identity = inspection.identity.key.clone();
    let _lease =
        acquire_file_write_guard(path_identity.as_str(), runtime_context).map_err(|message| {
            FileToolError::new(FileToolErrorKind::WriteConflict, message)
                .with_model_path(display_path.as_str())
        })?;
    let existed = inspection.exists;
    let (previous_file_hash, previous_content) = if existed {
        let read = binding
            .run_file_system_operation(
                raw_path,
                ExecutionFileSystemOperation::ReadFile {
                    max_bytes: WORKSPACE_MUTATION_MAX_BYTES,
                },
            )
            .map_err(|error| {
                FileToolError::from_execution_host(error).with_model_path(display_path.as_str())
            })?;
        let ExecutionFileSystemOutput::ReadFile(read) = read else {
            return Err(FileToolError::new(
                FileToolErrorKind::Io,
                format!("execution host returned the wrong filesystem result before {tool_name}"),
            ));
        };
        (Some(read.file_hash), Some(read.bytes))
    } else {
        (None, None)
    };
    let PreparedMutation { content, diff } = prepare(&display_path, previous_content.as_deref())?;
    let file_hash = sha256_bytes(&content);
    runtime_context
        .commit_file_mutation(FileMutationCommitRequest {
            schema: "file_mutation_pre_apply_commit_v1".to_string(),
            tool_call_id: runtime_context.current_tool_call_id().map_err(|message| {
                FileToolError::new(FileToolErrorKind::DurableCommitMissing, message)
            })?,
            tool_name: runtime_context.current_tool_name().map_err(|message| {
                FileToolError::new(FileToolErrorKind::DurableCommitMissing, message)
            })?,
            operation: match kind {
                MutationKind::Edit => "update",
                MutationKind::Write if existed => "overwrite",
                MutationKind::Write => "create",
            }
            .to_string(),
            path: display_path.clone(),
            target_path: None,
            previous_file_hash: previous_file_hash.clone(),
            read_snapshot_hash: None,
            file_hash: Some(file_hash.clone()),
            bytes_written: Some(content.len()),
            added_lines: Some(diff.added_lines),
            removed_lines: Some(diff.removed_lines),
            session_id: runtime_context.session_id.clone(),
            execution_owner: runtime_context.write_lease_owner().to_string(),
        })
        .map_err(|message| {
            FileToolError::new(FileToolErrorKind::DurableCommitFailed, message)
                .with_model_path(display_path.as_str())
        })?;
    let bytes_written = content.len();
    let written = binding
        .run_file_system_operation(
            raw_path,
            ExecutionFileSystemOperation::WriteFile {
                content,
                observed_file_hash: previous_file_hash.clone(),
                create_only: false,
            },
        )
        .map_err(|error| {
            FileToolError::from_execution_host(error).with_model_path(display_path.as_str())
        })?;
    let ExecutionFileSystemOutput::WriteFile(written) = written else {
        return Err(FileToolError::new(
            FileToolErrorKind::Io,
            format!("execution host returned the wrong filesystem result for {tool_name}"),
        ));
    };
    // Build the tool-specific outcome before releasing the write guard.
    Ok(finish(CommittedMutation {
        display_path,
        existed: !written.created,
        previous_file_hash,
        file_hash,
        bytes_written,
        diff,
    }))
}

static FILE_WRITE_LEASES: OnceLock<Mutex<HashMap<String, String>>> = OnceLock::new();
fn file_write_leases() -> &'static Mutex<HashMap<String, String>> {
    FILE_WRITE_LEASES.get_or_init(|| Mutex::new(HashMap::new()))
}

#[derive(Debug)]
pub(super) struct FileWriteLease {
    path_identity: String,
}

impl Drop for FileWriteLease {
    fn drop(&mut self) {
        if let Ok(mut leases) = file_write_leases().lock() {
            leases.remove(self.path_identity.as_str());
        }
    }
}

pub(super) fn acquire_file_write_lease(
    path_identity: &str,
    owner: &str,
) -> Result<FileWriteLease, String> {
    let lease_path = normalize_file_write_lease_identity(path_identity)?;
    let mut leases = file_write_leases()
        .lock()
        .map_err(|_| "file write lease state lock poisoned".to_string())?;
    if let Some(existing_owner) = leases.get(lease_path.as_str()) {
        return Err(format!(
            "file write conflict: {lease_path} is already leased by {existing_owner}"
        ));
    }
    leases.insert(lease_path.clone(), owner.to_string());
    Ok(FileWriteLease {
        path_identity: lease_path,
    })
}

struct DurableResourceClaimGuard {
    store: Arc<dyn ResourceClaimStorePort + Send + Sync>,
    resource_kind: String,
    resource_key: String,
    owner: String,
}

impl Drop for DurableResourceClaimGuard {
    fn drop(&mut self) {
        let _ = self
            .store
            .release_resource_claim(ReleaseResourceClaimRequest {
                resource_kind: self.resource_kind.clone(),
                resource_key: self.resource_key.clone(),
                owner: self.owner.clone(),
                released_at_ms: now_ms(),
            });
    }
}

pub(super) struct FileWriteGuard {
    _durable_claim: Option<DurableResourceClaimGuard>,
    _process_lease: FileWriteLease,
}

pub(super) fn acquire_file_write_guard(
    path_identity: &str,
    runtime_context: &ToolRuntimeContext,
) -> Result<FileWriteGuard, String> {
    // Reject a concurrent local writer before adopting a same-owner durable claim.
    // Otherwise its failed acquisition would release the active writer's claim.
    let process_lease =
        acquire_file_write_lease(path_identity, runtime_context.write_lease_owner())?;
    let durable_claim = acquire_durable_file_write_claim(path_identity, runtime_context)?;
    Ok(FileWriteGuard {
        _durable_claim: durable_claim,
        _process_lease: process_lease,
    })
}

fn acquire_durable_file_write_claim(
    path_identity: &str,
    runtime_context: &ToolRuntimeContext,
) -> Result<Option<DurableResourceClaimGuard>, String> {
    let Some(store) = runtime_context.resource_claim_store() else {
        return Ok(None);
    };
    let owner = runtime_context.write_lease_owner().to_string();
    let resource_key = normalize_file_write_lease_identity(path_identity)?;
    let result = store.acquire_resource_claim(AcquireResourceClaimRequest {
        resource_kind: "file".to_string(),
        resource_key: resource_key.clone(),
        owner: owner.clone(),
        owner_kind: "tool_runtime".to_string(),
        session_id: None,
        branch_id: None,
        now_ms: now_ms(),
        ttl_ms: runtime_context.resource_claim_ttl_ms(),
        metadata_json: json!({
            "schema": "file_write_claim_v1",
            "path": resource_key.as_str(),
        })
        .to_string(),
    })?;
    match result.disposition {
        AcquireResourceClaimDisposition::Acquired
        | AcquireResourceClaimDisposition::AlreadyOwned => Ok(Some(DurableResourceClaimGuard {
            store,
            resource_kind: "file".to_string(),
            resource_key,
            owner,
        })),
        AcquireResourceClaimDisposition::Conflict => Err(format!(
            "file write conflict: {} is already claimed by {}",
            result.claim.resource_key, result.claim.owner
        )),
    }
}

fn normalize_file_write_lease_identity(path_identity: &str) -> Result<String, String> {
    let normalized = path_identity.trim();
    if normalized.is_empty() {
        return Err("file path identity cannot be empty".to_string());
    }
    Ok(normalized.to_string())
}

pub(super) fn sha256_bytes(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut hex = String::with_capacity(64);
    for byte in digest {
        hex.push_str(format!("{byte:02x}").as_str());
    }
    format!("sha256:{hex}")
}

#[derive(Debug, PartialEq, Eq)]
pub(super) struct WriteDiffPreview {
    pub text: String,
    pub added_lines: usize,
    pub removed_lines: usize,
}

pub(super) fn write_diff_preview(
    path: &str,
    previous_content: Option<&[u8]>,
    content: &str,
) -> WriteDiffPreview {
    let old_path = if previous_content.is_some() {
        path
    } else {
        "/dev/null"
    };
    let mut text = format!("--- {old_path}\n+++ {path}\n");
    let previous = previous_content.unwrap_or_default();
    let Ok(previous_text) = std::str::from_utf8(previous) else {
        text.push_str("@@ binary content replaced @@\n-<previous content is not UTF-8>\n");
        for line in content.split_inclusive('\n') {
            text.push('+');
            text.push_str(line);
        }
        return WriteDiffPreview {
            text,
            added_lines: byte_line_count(content.as_bytes()),
            removed_lines: byte_line_count(previous),
        };
    };

    // Bound the search for a minimal edit script, never the resulting patch.
    let diff = TextDiff::configure()
        .timeout(Duration::from_millis(100))
        .diff_lines(previous_text, content);
    let mut added_lines = 0;
    let mut removed_lines = 0;
    for op in diff.ops() {
        if op.tag() != DiffTag::Equal {
            added_lines += op.new_range().len();
            removed_lines += op.old_range().len();
        }
    }
    write!(text, "{}", diff.unified_diff().context_radius(3)).expect("write to string");
    WriteDiffPreview {
        text,
        added_lines,
        removed_lines,
    }
}

fn byte_line_count(bytes: &[u8]) -> usize {
    let separators = bytes.iter().filter(|byte| **byte == b'\n').count();
    separators + usize::from(!bytes.is_empty() && !bytes.ends_with(b"\n"))
}

#[cfg(test)]
mod tests {
    use super::write_diff_preview;

    #[test]
    fn write_diff_keeps_entire_large_replacement() {
        let previous = format!("head\n{}tail\n", "old\n".repeat(2_000));
        let content = format!("head\n{}tail\n", "new\n".repeat(2_000));
        let diff = write_diff_preview("banana.txt", Some(previous.as_bytes()), &content);
        assert_eq!(
            diff.text,
            format!(
                "--- banana.txt\n+++ banana.txt\n@@ -1,2002 +1,2002 @@\n head\n{}{} tail\n",
                "-old\n".repeat(2_000),
                "+new\n".repeat(2_000)
            )
        );
        assert_eq!((diff.removed_lines, diff.added_lines), (2_000, 2_000));
    }

    #[test]
    fn write_diff_separates_distant_edits_with_three_context_lines() {
        let previous = "0\n1\n2\n3\n4\n5\n6\n7\n8\n9\n10\n11\n12\n13\n14\n15\n16\n17\n";
        let content = previous
            .replace("\n4\n", "\nA\nB\n")
            .replace("\n13\n", "\nC\n");
        let diff = write_diff_preview("a", Some(previous.as_bytes()), &content);
        assert_eq!((diff.removed_lines, diff.added_lines), (2, 3));
        assert_eq!(
            diff.text,
            concat!(
                "--- a\n+++ a\n",
                "@@ -2,7 +2,8 @@\n 1\n 2\n 3\n-4\n+A\n+B\n 5\n 6\n 7\n",
                "@@ -11,7 +12,7 @@\n 10\n 11\n 12\n-13\n+C\n 14\n 15\n 16\n"
            )
        );
    }

    #[test]
    fn write_diff_preserves_line_endings_and_unterminated_lines() {
        let diff = write_diff_preview("a", Some(b"same\r\nlast"), "same\r\nlast\n");
        assert_eq!((diff.removed_lines, diff.added_lines), (1, 1));
        assert_eq!(
            diff.text,
            "--- a\n+++ a\n@@ -1,2 +1,2 @@\n same\r\n-last\n\\ No newline at end of file\n+last\n"
        );
        let created = write_diff_preview("a", None, "你好  ");
        assert_eq!((created.removed_lines, created.added_lines), (0, 1));
        assert_eq!(
            created.text,
            "--- /dev/null\n+++ a\n@@ -0,0 +1 @@\n+你好  \n\\ No newline at end of file\n"
        );
    }

    #[test]
    fn write_diff_preserves_identity_without_textual_changes() {
        assert_eq!(
            write_diff_preview("a", None, "").text,
            "--- /dev/null\n+++ a\n"
        );
        let unchanged = write_diff_preview("a", Some(b"hello"), "hello");
        assert_eq!(unchanged.text, "--- a\n+++ a\n");
        assert_eq!((unchanged.removed_lines, unchanged.added_lines), (0, 0));
    }

    #[test]
    fn write_diff_does_not_decode_binary_input_as_text() {
        let diff = write_diff_preview("a", Some(b"\xff\n\xfe"), "ab\r\ncd\nef");
        assert_eq!((diff.removed_lines, diff.added_lines), (2, 3));
        assert_eq!(
            diff.text,
            "--- a\n+++ a\n@@ binary content replaced @@\n-<previous content is not UTF-8>\n+ab\r\n+cd\n+ef"
        );
    }
}
