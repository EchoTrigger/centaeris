//! Spool one portable workspace version behind the Host capture boundary.
use super::*;
use crate::workspace_archive::{self, ArchiveLimits, ArchiveSummary};
use hosted_execution::host_supervisor::HELPER_STREAM_LIMIT;

pub(crate) const ARCHIVE_INVALID: &str = "workspace_archive_invalid";
pub(crate) const ARCHIVE_BUDGET_EXCEEDED: &str = "workspace_archive_budget_exceeded";

pub(super) fn capture_ordered(
    source: &mut impl Read,
    workspace_limit: u64,
    observation: WorkspaceProtection,
) -> Result<ImmutableWorkspaceSnapshot, String> {
    let Some((manifest, _)) = read_snapshot_manifest(source)? else {
        return empty(observation);
    };
    spool(workspace_limit, observation, |output, limits| {
        workspace_archive::encode_ordered(&manifest, source, output, limits)
    })
}

pub(super) fn spool(
    workspace_limit: u64,
    observation: WorkspaceProtection,
    encode: impl FnOnce(
        &mut MeasuredWriter<&mut fs::File>,
        ArchiveLimits,
    ) -> std::io::Result<ArchiveSummary>,
) -> Result<ImmutableWorkspaceSnapshot, String> {
    let mut file = tempfile::tempfile().map_err(|_| "workspace_archive_spool_unavailable")?;
    let mut output = MeasuredWriter {
        inner: &mut file,
        written: 0,
    };
    let result = encode(
        &mut output,
        ArchiveLimits {
            compressed_bytes: workspace_limit.min(HELPER_STREAM_LIMIT),
            expanded_bytes: workspace_limit.min(HELPER_STREAM_LIMIT),
            file_count: i32::MAX as u32,
            manifest_bytes: SESSION_WORKSPACE_MANIFEST_LIMIT,
            window_log_max: workspace_archive::MAX_WINDOW_LOG,
        },
    )
    .and_then(|summary| {
        if summary.frame_bytes > HELPER_STREAM_LIMIT {
            return Err(std::io::Error::new(
                std::io::ErrorKind::FileTooLarge,
                "workspace exceeds the helper stream limit",
            ));
        }
        Ok(summary)
    });
    observation.count(
        ProtectionMetric::SpoolWrittenBytes,
        output.written,
        result.is_ok(),
    );
    let summary = result.map_err(|error| match error.kind() {
        std::io::ErrorKind::FileTooLarge => ARCHIVE_BUDGET_EXCEEDED.into(),
        std::io::ErrorKind::InvalidData => ARCHIVE_INVALID.into(),
        _ => format!("encode workspace archive failed: {error}"),
    })?;
    file.rewind()
        .map_err(|_| "workspace_archive_spool_unavailable")?;
    Ok(ImmutableWorkspaceSnapshot {
        encoding: "tarZstdV1",
        #[cfg(target_os = "linux")]
        _version_pin: None,
        descriptor: WorkspaceSnapshotDescriptor {
            size_bytes: summary.compressed_bytes,
            sha256: summary.compressed_sha256,
            expanded_size_bytes: summary.expanded_bytes,
            file_count: summary.file_count,
        },
        file,
        output_consumers: Vec::new(),
        observation,
        manifest: Some(summary.manifest),
    })
}

pub(super) fn empty(
    observation: WorkspaceProtection,
) -> Result<ImmutableWorkspaceSnapshot, String> {
    observation.count(ProtectionMetric::SpoolWrittenBytes, 0, true);
    Ok(ImmutableWorkspaceSnapshot {
        encoding: "frameV1",
        #[cfg(target_os = "linux")]
        _version_pin: None,
        file: tempfile::tempfile().map_err(|_| "workspace_archive_spool_unavailable")?,
        descriptor: WorkspaceSnapshotDescriptor::empty(),
        output_consumers: Vec::new(),
        observation,
        manifest: None,
    })
}
