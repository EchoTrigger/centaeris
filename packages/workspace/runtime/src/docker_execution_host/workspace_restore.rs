//! Validate one authorized stored workspace and prepare its sealed helper input.
use super::*;
use crate::workspace_archive::{self, ArchiveLimits};
use hosted_execution::host_supervisor::HELPER_STREAM_LIMIT;
use reqwest::header::HeaderMap;

const ENCODING_HEADER: &str = "x-workspace-snapshot-encoding";
const ORIGINAL_SHA256: &str = "x-workspace-snapshot-original-sha256";
const ORIGINAL_SIZE: &str = "x-workspace-snapshot-original-size-bytes";
const DOWNLOAD_BINDING_ERROR: &str = "workspace_restore_download_binding_rejected";

fn single_header<'a>(
    headers: &'a HeaderMap,
    name: &'static str,
) -> Result<Option<&'a str>, String> {
    let mut values = headers.get_all(name).iter();
    let value = values.next();
    if values.next().is_some() {
        return Err(DOWNLOAD_BINDING_ERROR.into());
    }
    value
        .map(|value| value.to_str().map_err(|_| DOWNLOAD_BINDING_ERROR.into()))
        .transpose()
}

fn response_encoding(headers: &HeaderMap) -> Result<&str, String> {
    require_encoding(single_header(headers, ENCODING_HEADER)?)
}

fn require_encoding(encoding: Option<&str>) -> Result<&str, String> {
    match encoding {
        Some(value @ ("frameV1" | "tarZstdV1")) => Ok(value),
        #[cfg(target_os = "linux")]
        Some(value @ directory_workspace::ENCODING) => Ok(value),
        _ => Err("workspace_restore_encoding_rejected".into()),
    }
}

/// The API can serve a migrated checkpoint only after it has authorized the
/// original signed object. The headers bind that original to today's bytes.
pub(super) fn download_binding(
    headers: &HeaderMap,
    content_length: Option<u64>,
    authorized: &WorkspaceSnapshotDescriptor,
    allow_migrated_checkpoint: bool,
) -> Result<(String, WorkspaceSnapshotDescriptor), String> {
    let encoding = response_encoding(headers)?;
    let sha256 = single_header(headers, "x-content-sha256")?
        .filter(|value| is_workspace_sha256(value))
        .ok_or(DOWNLOAD_BINDING_ERROR)?;
    let size_bytes = content_length
        .filter(|size| *size != 0)
        .ok_or(DOWNLOAD_BINDING_ERROR)?;
    let original_sha256 = single_header(headers, ORIGINAL_SHA256)?;
    let original_size = single_header(headers, ORIGINAL_SIZE)?;
    match (original_sha256, original_size) {
        (None, None) if sha256 == authorized.sha256 && size_bytes == authorized.size_bytes => {}
        (Some(original_sha256), Some(original_size))
            if allow_migrated_checkpoint
                && encoding == "tarZstdV1"
                && original_sha256 == authorized.sha256
                && original_size == authorized.size_bytes.to_string() => {}
        _ => return Err(DOWNLOAD_BINDING_ERROR.into()),
    }
    Ok((
        encoding.into(),
        WorkspaceSnapshotDescriptor {
            sha256: sha256.into(),
            size_bytes,
            ..authorized.clone()
        },
    ))
}

/// Publish the private helper frame only once the full stored identity and all
/// manifest/file content verify. The API checkpoint keeps its original identity.
pub(super) fn prepare(
    source: &mut impl Read,
    stored: &WorkspaceSnapshotDescriptor,
    encoding: Option<&str>,
    expanded_limit: u64,
    observation: WorkspaceProtection,
) -> Result<ImmutableWorkspaceSnapshot, String> {
    let encoding = require_encoding(encoding)?;
    if stored.expanded_size_bytes > expanded_limit || stored.size_bytes > HELPER_STREAM_LIMIT {
        return Err("workspace_restore_budget_exceeded".into());
    }
    #[cfg(target_os = "linux")]
    if encoding == directory_workspace::ENCODING {
        return directory_workspace::prepare_receipt(source, stored, observation);
    }
    if encoding == "frameV1" {
        let artifact = capture_snapshot_artifact_observed(source, stored.size_bytes, observation)?;
        if &artifact.descriptor != stored {
            return Err("workspace_restore_stored_binding_rejected".into());
        }
        return Ok(artifact);
    }
    let mut file = tempfile::tempfile().map_err(|_| "workspace_restore_spool_unavailable")?;
    let mut output = workspace_archive::MeasuredWriter::new(&mut file, HELPER_STREAM_LIMIT);
    let decoded = workspace_archive::decode_to_v1(
        source,
        &mut output,
        ArchiveLimits {
            compressed_bytes: stored.size_bytes,
            expanded_bytes: stored.expanded_size_bytes,
            file_count: stored.file_count,
            manifest_bytes: SESSION_WORKSPACE_MANIFEST_LIMIT,
            window_log_max: workspace_archive::MAX_WINDOW_LOG,
        },
    );
    let bytes_written = output.bytes_written();
    observation.count(
        ProtectionMetric::SpoolWrittenBytes,
        bytes_written,
        decoded.is_ok(),
    );
    let decoded = decoded.map_err(|_| "workspace_restore_archive_rejected")?;
    if decoded.compressed_bytes != stored.size_bytes
        || decoded.compressed_sha256 != stored.sha256
        || decoded.expanded_bytes != stored.expanded_size_bytes
        || decoded.file_count != stored.file_count
    {
        return Err("workspace_restore_stored_binding_rejected".into());
    }
    let sha256 = output.finish();
    file.rewind()
        .map_err(|_| "workspace_restore_spool_unavailable")?;
    Ok(ImmutableWorkspaceSnapshot {
        encoding: "frameV1",
        #[cfg(target_os = "linux")]
        _version_pin: None,
        file,
        output_consumers: Vec::new(),
        descriptor: WorkspaceSnapshotDescriptor {
            sha256,
            size_bytes: bytes_written,
            expanded_size_bytes: decoded.expanded_bytes,
            file_count: decoded.file_count,
        },
        manifest: Some(decoded.manifest),
        observation,
    })
}
#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> (Vec<u8>, Vec<u8>, WorkspaceSnapshotDescriptor) {
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../../../../../tests/workspace/fixtures/workspace_archive/v1/valid.json"
        ))
        .unwrap();
        let bytes = |name: &str| -> Vec<u8> {
            let hex = fixture[name].as_str().unwrap();
            (0..hex.len())
                .step_by(2)
                .map(|index| u8::from_str_radix(&hex[index..index + 2], 16).unwrap())
                .collect()
        };
        let frame = bytes("frameV1Hex");
        let archive = bytes("tarZstdV1Hex");
        let descriptor = inspect_workspace_snapshot(&mut Cursor::new(&frame)).unwrap();
        (frame, archive, descriptor)
    }
    fn stored_archive(
        frame: &WorkspaceSnapshotDescriptor,
        archive: &[u8],
    ) -> WorkspaceSnapshotDescriptor {
        WorkspaceSnapshotDescriptor {
            sha256: format!("sha256:{:x}", Sha256::digest(archive)),
            size_bytes: archive.len() as u64,
            ..frame.clone()
        }
    }
    fn frame_bytes(mut artifact: ImmutableWorkspaceSnapshot) -> Vec<u8> {
        let mut bytes = Vec::new();
        artifact.file.read_to_end(&mut bytes).unwrap();
        bytes
    }

    #[test]
    fn shared_restore_adapter_keeps_stored_tar_identity_and_derives_exact_helper_frame() {
        let (frame, archive, frame_descriptor) = fixture();
        let stored = stored_archive(&frame_descriptor, &archive);
        let prepared = prepare(
            &mut Cursor::new(&archive),
            &stored,
            Some("tarZstdV1"),
            frame_descriptor.expanded_size_bytes,
            WorkspaceProtection::new(),
        )
        .expect("valid legacy tarZstdV1 must reach the helper as frameV1");
        assert_eq!(prepared.descriptor, frame_descriptor);
        assert_ne!(prepared.descriptor.sha256, stored.sha256);
        assert_eq!(
            frame_bytes(prepared),
            frame,
            "binary contents, long paths and executable flags survive translation"
        );
    }
    #[test]
    fn recovery_preparation_accepts_stored_tar_without_rebinding_the_checkpoint() {
        let (frame, archive, frame_descriptor) = fixture();
        let stored = stored_archive(&frame_descriptor, &archive);
        let snapshot = RecoveryWorkspaceSnapshotV1 {
            object_ref: Some("stored-legacy-object".into()),
            snapshot_sha256: stored.sha256.clone(),
            snapshot_size_bytes: stored.size_bytes,
            expanded_size_bytes: stored.expanded_size_bytes,
            file_count: stored.file_count,
        };
        let original = snapshot.clone();
        let mut artifact = prepare_recovery_restore_artifact(
            &mut Cursor::new(&archive),
            &WorkspaceSnapshotDescriptor::from(&snapshot),
            Some("tarZstdV1"),
            frame_descriptor.expanded_size_bytes,
            WorkspaceProtection::new(),
        )
        .expect("recovery preparation must not parse compressed archive bytes as a frame header");
        let mut bytes = Vec::new();
        artifact.file.read_to_end(&mut bytes).unwrap();
        assert_eq!(bytes, frame);
        assert_eq!(artifact.descriptor, frame_descriptor);
        assert_eq!(
            snapshot, original,
            "durable checkpoint references must not be rewritten during adaptation"
        );
    }
    #[test]
    fn frame_restore_preserves_its_existing_bytes_and_descriptor() {
        let (frame, _, stored) = fixture();
        let prepared = prepare(
            &mut Cursor::new(&frame),
            &stored,
            Some("frameV1"),
            stored.expanded_size_bytes,
            WorkspaceProtection::new(),
        )
        .unwrap();
        assert_eq!(prepared.descriptor, stored);
        assert_eq!(frame_bytes(prepared), frame);
    }
    #[test]
    fn missing_or_unknown_encoding_is_rejected_before_consuming_the_stored_object() {
        let (frame, _, stored) = fixture();
        for encoding in [
            None,
            Some(""),
            Some("FrameV1"),
            Some("frameV1 "),
            Some("zipV1"),
            Some("fileManifestV1"),
        ] {
            let mut source = Cursor::new(&frame);
            assert!(
                prepare(
                    &mut source,
                    &stored,
                    encoding,
                    stored.expanded_size_bytes,
                    WorkspaceProtection::new()
                )
                .is_err(),
                "unsupported {encoding:?}"
            );
            assert_eq!(
                source.position(),
                0,
                "encoding must be decided from the exact authenticated response header"
            );
        }
    }
    #[test]
    fn stored_integrity_is_verified_before_a_helper_frame_can_be_returned() {
        let (frame, archive, frame_descriptor) = fixture();
        for (bytes, encoding) in [(&frame, "frameV1"), (&archive, "tarZstdV1")] {
            let stored = if encoding == "frameV1" {
                frame_descriptor.clone()
            } else {
                stored_archive(&frame_descriptor, bytes)
            };
            for mismatch in ["hash", "short", "long"] {
                let mut expected = stored.clone();
                match mismatch {
                    "hash" => expected.sha256 = format!("sha256:{}", "0".repeat(64)),
                    "short" => expected.size_bytes -= 1,
                    "long" => expected.size_bytes += 1,
                    _ => unreachable!(),
                }
                assert!(
                    prepare(
                        &mut Cursor::new(bytes),
                        &expected,
                        Some(encoding),
                        stored.expanded_size_bytes,
                        WorkspaceProtection::new()
                    )
                    .is_err(),
                    "{encoding} {mismatch}"
                );
            }
        }
    }
    #[test]
    fn corrupt_truncated_or_over_expanded_archives_never_return_publishable_helper_input() {
        let (frame, archive, frame_descriptor) = fixture();
        for bytes in [
            archive[..archive.len() - 1].to_vec(),
            vec![0; archive.len()],
        ] {
            let stored = stored_archive(&frame_descriptor, &bytes);
            assert!(prepare(
                &mut Cursor::new(&bytes),
                &stored,
                Some("tarZstdV1"),
                frame_descriptor.expanded_size_bytes,
                WorkspaceProtection::new()
            )
            .is_err());
        }
        for (bytes, encoding) in [(&frame, "frameV1"), (&archive, "tarZstdV1")] {
            let stored = if encoding == "frameV1" {
                frame_descriptor.clone()
            } else {
                stored_archive(&frame_descriptor, bytes)
            };
            assert!(
                prepare(
                    &mut Cursor::new(bytes),
                    &stored,
                    Some(encoding),
                    stored.expanded_size_bytes - 1,
                    WorkspaceProtection::new()
                )
                .is_err(),
                "{encoding} logical budget"
            );
        }
        let mut stored = stored_archive(&frame_descriptor, &archive);
        stored.expanded_size_bytes -= 1;
        assert!(
            prepare(
                &mut Cursor::new(&archive),
                &stored,
                Some("tarZstdV1"),
                frame_descriptor.expanded_size_bytes,
                WorkspaceProtection::new()
            )
            .is_err(),
            "archive manifest may not expand beyond the authoritative stored descriptor"
        );
    }
    #[test]
    fn migrated_checkpoint_download_requires_both_original_fields_and_verifies_actual_archive() {
        let (frame, archive, frame_descriptor) = fixture();
        let mut authorized = frame_descriptor.clone();
        authorized.sha256 = format!("sha256:{}", "b".repeat(64));
        authorized.size_bytes += 1;
        let actual = stored_archive(&frame_descriptor, &archive);
        let mut headers = HeaderMap::new();
        headers.insert(ENCODING_HEADER, "tarZstdV1".parse().unwrap());
        headers.insert("x-content-sha256", actual.sha256.parse().unwrap());
        let content_length = Some(actual.size_bytes);
        assert!(download_binding(&headers, content_length, &authorized, true).is_err());

        headers.insert(ORIGINAL_SHA256, authorized.sha256.parse().unwrap());
        assert!(download_binding(&headers, content_length, &authorized, true).is_err());
        headers.insert(
            ORIGINAL_SIZE,
            authorized.size_bytes.to_string().parse().unwrap(),
        );
        assert!(download_binding(&headers, content_length, &authorized, false).is_err());
        let (encoding, received) =
            download_binding(&headers, content_length, &authorized, true).unwrap();
        assert_eq!(received, actual);
        let prepared = prepare(
            &mut archive.as_slice(),
            &received,
            Some(&encoding),
            authorized.expanded_size_bytes,
            WorkspaceProtection::new(),
        )
        .unwrap();
        assert_eq!(prepared.descriptor, frame_descriptor);
        assert_eq!(frame_bytes(prepared), frame);
        let corrupt = vec![0; archive.len()];
        assert!(prepare(
            &mut corrupt.as_slice(),
            &received,
            Some(&encoding),
            authorized.expanded_size_bytes,
            WorkspaceProtection::new(),
        )
        .is_err());

        let mut wrong = headers.clone();
        wrong.insert(ORIGINAL_SIZE, "1".parse().unwrap());
        assert!(download_binding(&wrong, content_length, &authorized, true).is_err());
        wrong = headers.clone();
        wrong.append(ORIGINAL_SHA256, authorized.sha256.parse().unwrap());
        assert!(download_binding(&wrong, content_length, &authorized, true).is_err());
        headers.insert(ENCODING_HEADER, "frameV1".parse().unwrap());
        assert!(download_binding(&headers, content_length, &authorized, true).is_err());
    }

    #[test]
    fn authenticated_download_encoding_header_is_exact_unique_and_required() {
        use reqwest::header::{HeaderMap, HeaderValue};
        let mut headers = HeaderMap::new();
        assert!(response_encoding(&headers).is_err());
        for encoding in ["frameV1", "tarZstdV1"] {
            headers.insert(ENCODING_HEADER, HeaderValue::from_static(encoding));
            assert_eq!(response_encoding(&headers).unwrap(), encoding);
        }
        for encoding in ["", "FrameV1", "frameV1 ", "zipV1", "fileManifestV1"] {
            headers.insert(ENCODING_HEADER, HeaderValue::from_static(encoding));
            assert!(response_encoding(&headers).is_err());
        }
        headers.insert(ENCODING_HEADER, HeaderValue::from_static("frameV1"));
        headers.append(ENCODING_HEADER, HeaderValue::from_static("tarZstdV1"));
        assert!(response_encoding(&headers).is_err());
    }
}
