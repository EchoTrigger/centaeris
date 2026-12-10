//! Read-only decoder for the released observation sidecars, used during Session migration.

use super::{
    decode_local_observations, decode_session_wires, parse_session_record_at, read_session_wires,
    read_state, validate_session_log_path,
};
use crate::atomic_file::sync_parent_directory;
use centaeris_core::session::observation_log::ObservationLog;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashSet};
use std::fs;
use std::path::{Path, PathBuf};

const CONTENT_DIGEST_DOMAIN: &[u8] = b"centaeris.model_observation_content.v1\0";
const MANIFEST_DIGEST_DOMAIN: &[u8] = b"centaeris.model_observation_manifest.v1\0";
const CONTENT_DIRECTORY_EXTENSION: &str = "observations";
const MANIFEST_FILE_PREFIX: &str = "manifest-";
#[derive(Clone, Debug, PartialEq, Eq)]
struct ObservationContent {
    kind: String,
    value: Value,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct ObservationReference {
    kind: String,
    digest: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct ObservationChange {
    index: usize,
    reference: ObservationReference,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct ObservationManifest {
    parent_digest: Option<String>,
    observation_count: usize,
    changes: Vec<ObservationChange>,
}

pub(super) fn migrate_document(path: &Path) -> Result<(), String> {
    let session_id = path
        .file_stem()
        .and_then(|name| name.to_str())
        .ok_or("invalid Session log path")?;
    validate_session_log_path(path, session_id)?;
    // Session catalog discovery can see directory links. Only touch a regular
    // dated Session path and its directly adjacent legacy directory.
    require_unlinked_path(path)?;
    let content_dir = path.with_extension(CONTENT_DIRECTORY_EXTENSION);
    let has_sidecar = legacy_directory_files(&content_dir)?.is_some();
    let (manifest, mut wires) = read_session_wires(path, Some(session_id), None)?;
    let has_legacy_references = wires.iter().any(is_legacy_wire);
    if !has_sidecar {
        return if has_legacy_references {
            Err("legacy Session observation files are missing".into())
        } else {
            Ok(())
        };
    }
    if has_legacy_references {
        let mut legacy = LegacyReader::default();
        let mut observations = ObservationLog::default();
        let mut ids = HashSet::new();
        let mut bytes = serde_json::to_vec(&manifest)
            .map_err(|error| format!("serialize migrated Session manifest failed: {error}"))?;
        bytes.push(b'\n');
        for (index, wire) in wires.iter_mut().enumerate() {
            let sequence = u64::try_from(index + 1).map_err(|_| "Session sequence overflow")?;
            legacy.hydrate_wire(&content_dir, session_id, wire)?;
            parse_session_record_at(wire, sequence, session_id, &mut ids)?;
            observations.encode(wire, sequence)?;
            serde_json::to_writer(&mut bytes, wire)
                .map_err(|error| format!("serialize migrated Session record failed: {error}"))?;
            bytes.push(b'\n');
        }
        crate::session_catalog::mark_dirty(path, &[])?;
        crate::atomic_file::replace_session_file_atomically(path, &bytes, "migrated Session log")?;
        read_state::invalidate(path);
    } else {
        let mut observations = ObservationLog::default();
        decode_session_wires(manifest, wires, |wire, sequence| {
            decode_local_observations(&mut observations, wire, sequence)
        })?;
    }

    // The synced JSONL must survive a crash before any external bytes are removed.
    sync_parent_directory(path, "migrated Session log parent")?;
    retire_legacy_directory(&content_dir)
}

fn path_is_link(metadata: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT;
        if metadata.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return true;
        }
    }
    metadata.file_type().is_symlink()
}

fn require_unlinked_path(path: &Path) -> Result<(), String> {
    for candidate in path.ancestors().take(5) {
        let metadata = fs::symlink_metadata(candidate)
            .map_err(|error| format!("stat Session migration path failed: {error}"))?;
        if path_is_link(&metadata) {
            return Err(format!(
                "Session migration path is a link: {}",
                candidate.display()
            ));
        }
    }
    Ok(())
}

pub(super) fn retire_orphan_directory(path: &Path) -> Result<(), String> {
    let log_path = path.with_extension("jsonl");
    let session_id = path
        .file_stem()
        .and_then(|name| name.to_str())
        .ok_or("invalid legacy Session observation directory name")?;
    validate_session_log_path(&log_path, session_id)?;
    match fs::symlink_metadata(&log_path) {
        Ok(_) => return Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => return Err(format!("stat legacy Session log failed: {error}")),
    }
    require_unlinked_path(path)?;
    retire_legacy_directory(path)
}

fn retire_legacy_directory(path: &Path) -> Result<(), String> {
    let Some(files) = legacy_directory_files(path)? else {
        return Ok(());
    };
    for file in files {
        fs::remove_file(file)
            .map_err(|error| format!("retire legacy Session observation failed: {error}"))?;
    }
    fs::remove_dir(path)
        .map_err(|error| format!("retire legacy Session observation directory failed: {error}"))?;
    sync_parent_directory(path, "retired Session observations parent")
}

fn legacy_directory_files(path: &Path) -> Result<Option<Vec<PathBuf>>, String> {
    match fs::symlink_metadata(path) {
        Ok(metadata) if path_is_link(&metadata) || !metadata.is_dir() => {
            return Err("legacy Session observations must be a real directory".to_string());
        }
        Ok(_) => {}
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(format!("stat legacy Session observations failed: {error}")),
    }
    let entries = fs::read_dir(path)
        .map_err(|error| format!("read legacy Session observations failed: {error}"))?;
    let mut files = Vec::new();
    for entry in entries {
        let entry = entry.map_err(|error| error.to_string())?;
        let kind = entry.file_type().map_err(|error| error.to_string())?;
        let name = entry.file_name();
        let name = name
            .to_str()
            .ok_or("legacy Session observation filename is not UTF-8")?;
        let valid_name = if let Some(hex) = name.strip_suffix(".json") {
            valid_digest_hex(hex.strip_prefix(MANIFEST_FILE_PREFIX).unwrap_or(hex))
        } else {
            legacy_temporary_name(name)
        };
        if !kind.is_file() || kind.is_symlink() || !valid_name {
            return Err(format!(
                "unexpected legacy Session observation entry: {}",
                entry.path().display()
            ));
        }
        files.push(entry.path());
    }
    Ok(Some(files))
}

fn legacy_temporary_name(name: &str) -> bool {
    let Some(body) = name
        .strip_prefix('.')
        .and_then(|name| name.strip_suffix(".tmp"))
    else {
        return false;
    };
    let mut fields = body.split('.');
    let (Some(digest), Some(process), Some(counter), None) =
        (fields.next(), fields.next(), fields.next(), fields.next())
    else {
        return false;
    };
    let decimal = |value: &str| {
        !value.is_empty()
            && (value.len() == 1 || !value.starts_with('0'))
            && value.bytes().all(|byte| byte.is_ascii_digit())
    };
    valid_digest_hex(digest)
        && decimal(process)
        && process.parse::<u32>().is_ok()
        && decimal(counter)
        && counter.parse::<u64>().is_ok()
}

fn is_legacy_wire(wire: &Value) -> bool {
    wire.get("type").and_then(Value::as_str) == Some("model_request_started")
        && wire
            .pointer("/payload/observations/manifestDigest")
            .is_some()
}

#[derive(Default)]
struct LegacyReader {
    manifests: BTreeMap<String, Vec<ObservationReference>>,
    contents: BTreeMap<String, ObservationContent>,
}

impl LegacyReader {
    fn hydrate_wire(
        &mut self,
        content_dir: &Path,
        session_id: &str,
        wire: &mut Value,
    ) -> Result<(), String> {
        if !is_legacy_wire(wire) {
            return Ok(());
        }
        require_wire_session(wire, session_id)?;
        let root = observation_manifest_digest(wire)?;
        let references = resolve_manifest_references(content_dir, &root, &mut self.manifests)?;
        self.manifests.retain(|digest, _| *digest == root);

        let needed: BTreeSet<_> = references
            .iter()
            .map(|reference| reference.digest.as_str())
            .collect();
        self.contents
            .retain(|digest, _| needed.contains(digest.as_str()));
        let mut observations = Vec::with_capacity(references.len());
        for reference in &references {
            let content = match self.contents.entry(reference.digest.clone()) {
                std::collections::btree_map::Entry::Occupied(entry) => entry.into_mut(),
                std::collections::btree_map::Entry::Vacant(entry) => {
                    let path = content_file_path(content_dir, &reference.digest)?;
                    let raw = fs::read_to_string(&path).map_err(|error| {
                        format!(
                            "read model observation content failed for {}: {error}",
                            path.display()
                        )
                    })?;
                    entry.insert(decode_content(&reference.digest, raw)?)
                }
            };
            if content.kind != reference.kind {
                return Err("stored model observation content kind conflict".to_string());
            }
            observations.push(content.value.clone());
        }
        wire.pointer_mut("/payload/observations")
            .ok_or("stored model request observations are missing")?
            .clone_from(&Value::Array(observations));
        Ok(())
    }
}

fn observation_manifest_digest(wire: &Value) -> Result<String, String> {
    let object = wire
        .pointer("/payload/observations")
        .and_then(Value::as_object)
        .ok_or_else(|| "stored model request observation manifest is required".to_string())?;
    if object.keys().map(String::as_str).collect::<BTreeSet<_>>()
        != BTreeSet::from(["manifestDigest"])
    {
        return Err("stored model request observation manifest fields mismatch".to_string());
    }
    let digest = object
        .get("manifestDigest")
        .and_then(Value::as_str)
        .ok_or_else(|| "stored model request observation manifestDigest is required".to_string())?;
    validate_digest(digest)?;
    Ok(digest.to_string())
}

fn resolve_manifest_references(
    content_dir: &Path,
    digest: &str,
    cache: &mut BTreeMap<String, Vec<ObservationReference>>,
) -> Result<Vec<ObservationReference>, String> {
    validate_digest(digest)?;
    if let Some(references) = cache.get(digest) {
        return Ok(references.clone());
    }
    let mut chain = Vec::new();
    let mut visiting = BTreeSet::new();
    let mut next = Some(digest.to_string());
    let mut references = Vec::new();
    while let Some(current) = next {
        if let Some(cached) = cache.get(current.as_str()) {
            references = cached.clone();
            break;
        }
        if !visiting.insert(current.clone()) {
            return Err("stored model observation manifest parent cycle".to_string());
        }
        let path = manifest_file_path(content_dir, current.as_str())?;
        let raw = fs::read_to_string(path.as_path()).map_err(|error| {
            format!(
                "read model observation manifest failed for {}: {error}",
                path.display()
            )
        })?;
        let manifest = decode_manifest(current.as_str(), raw)?;
        next = manifest.parent_digest.clone();
        chain.push(manifest);
    }
    for manifest in chain.into_iter().rev() {
        references = apply_manifest(&manifest, references)?;
    }
    cache.insert(digest.to_string(), references);
    cache
        .get(digest)
        .cloned()
        .ok_or_else(|| "stored model observation manifest is missing".to_string())
}

fn apply_manifest(
    manifest: &ObservationManifest,
    mut references: Vec<ObservationReference>,
) -> Result<Vec<ObservationReference>, String> {
    if manifest.parent_digest.is_none() && !references.is_empty() {
        return Err("root model observation manifest has a parent state".to_string());
    }
    references.truncate(manifest.observation_count);
    for change in &manifest.changes {
        if change.index < references.len() {
            if references[change.index] == change.reference {
                return Err("model observation manifest contains a redundant change".to_string());
            }
            references[change.index] = change.reference.clone();
        } else if change.index == references.len() {
            references.push(change.reference.clone());
        } else {
            return Err("model observation manifest append range has a hole".to_string());
        }
    }
    if references.len() != manifest.observation_count {
        return Err("model observation manifest count mismatch".to_string());
    }
    Ok(references)
}

fn decode_manifest(digest: &str, content_json: String) -> Result<ObservationManifest, String> {
    validate_digest(digest)?;
    if digest_manifest(content_json.as_str()) != digest {
        return Err("stored model observation manifest digest mismatch".to_string());
    }
    let value = serde_json::from_str::<Value>(content_json.as_str())
        .map_err(|error| format!("decode stored model observation manifest failed: {error}"))?;
    if serde_json::to_string(&value)
        .map_err(|error| format!("encode stored model observation manifest failed: {error}"))?
        != content_json
    {
        return Err("stored model observation manifest is not canonical JSON".to_string());
    }
    let object = value
        .as_object()
        .ok_or_else(|| "stored model observation manifest is invalid".to_string())?;
    if object.keys().map(String::as_str).collect::<BTreeSet<_>>()
        != BTreeSet::from(["changes", "observationCount", "parentDigest"])
    {
        return Err("stored model observation manifest fields mismatch".to_string());
    }
    let parent_digest = match object.get("parentDigest") {
        Some(Value::Null) => None,
        Some(Value::String(value)) => {
            validate_digest(value)?;
            if value == digest {
                return Err("stored model observation manifest self-parent".to_string());
            }
            Some(value.clone())
        }
        _ => return Err("stored model observation manifest parentDigest is invalid".to_string()),
    };
    let observation_count = object
        .get("observationCount")
        .and_then(Value::as_u64)
        .and_then(|value| usize::try_from(value).ok())
        .ok_or_else(|| "stored model observation manifest count is invalid".to_string())?;
    let change_values = object
        .get("changes")
        .and_then(Value::as_array)
        .ok_or_else(|| "stored model observation manifest changes are invalid".to_string())?;
    let mut changes = Vec::with_capacity(change_values.len());
    let mut previous_index = None;
    for value in change_values {
        let object = value
            .as_object()
            .ok_or_else(|| "stored model observation manifest change is invalid".to_string())?;
        if object.keys().map(String::as_str).collect::<BTreeSet<_>>()
            != BTreeSet::from(["contentDigest", "index", "kind"])
        {
            return Err("stored model observation manifest change fields mismatch".to_string());
        }
        let index = object
            .get("index")
            .and_then(Value::as_u64)
            .and_then(|value| usize::try_from(value).ok())
            .filter(|index| *index < observation_count)
            .ok_or_else(|| {
                "stored model observation manifest change index is invalid".to_string()
            })?;
        if previous_index.is_some_and(|previous| index <= previous) {
            return Err("stored model observation manifest changes are not ordered".to_string());
        }
        previous_index = Some(index);
        let kind = object.get("kind").and_then(Value::as_str).ok_or_else(|| {
            "stored model observation manifest change kind is invalid".to_string()
        })?;
        let reference_digest = object
            .get("contentDigest")
            .and_then(Value::as_str)
            .ok_or_else(|| {
                "stored model observation manifest change contentDigest is invalid".to_string()
            })?;
        validate_digest(reference_digest)?;
        changes.push(ObservationChange {
            index,
            reference: ObservationReference {
                kind: kind.to_string(),
                digest: reference_digest.to_string(),
            },
        });
    }
    if parent_digest.is_none()
        && changes
            .iter()
            .enumerate()
            .any(|(index, change)| change.index != index)
    {
        return Err("root model observation manifest append range has a hole".to_string());
    }
    Ok(ObservationManifest {
        parent_digest,
        observation_count,
        changes,
    })
}

fn decode_content(digest: &str, content_json: String) -> Result<ObservationContent, String> {
    validate_digest(digest)?;
    if digest_content(content_json.as_str()) != digest {
        return Err("stored model observation content digest mismatch".to_string());
    }
    let value = serde_json::from_str::<Value>(content_json.as_str())
        .map_err(|error| format!("decode stored model observation content failed: {error}"))?;
    if serde_json::to_string(&value)
        .map_err(|error| format!("encode stored model observation content failed: {error}"))?
        != content_json
    {
        return Err("stored model observation content is not canonical JSON".to_string());
    }
    let kind = value
        .get("kind")
        .and_then(Value::as_str)
        .ok_or_else(|| "stored model observation content kind is invalid".to_string())?
        .to_string();
    if !value.is_object() || value.get("contentDigest").is_some() {
        return Err("stored model observation content fields mismatch".to_string());
    }
    Ok(ObservationContent { kind, value })
}

fn require_wire_session(wire: &Value, expected_session_id: &str) -> Result<(), String> {
    if wire.get("sessionId").and_then(Value::as_str) != Some(expected_session_id) {
        return Err("stored model request sessionId mismatch".to_string());
    }
    Ok(())
}

fn digest_content(content_json: &str) -> String {
    let mut digest = Sha256::new();
    digest.update(CONTENT_DIGEST_DOMAIN);
    digest.update(content_json.as_bytes());
    format!("sha256:{:x}", digest.finalize())
}

fn digest_manifest(content_json: &str) -> String {
    let mut digest = Sha256::new();
    digest.update(MANIFEST_DIGEST_DOMAIN);
    digest.update(content_json.as_bytes());
    format!("sha256:{:x}", digest.finalize())
}

fn validate_digest(digest: &str) -> Result<(), String> {
    if digest
        .strip_prefix("sha256:")
        .is_none_or(|hex| !valid_digest_hex(hex))
    {
        return Err("model observation content digest is invalid".to_string());
    }
    Ok(())
}

fn valid_digest_hex(hex: &str) -> bool {
    hex.len() == 64
        && hex
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn content_file_path(content_dir: &Path, digest: &str) -> Result<PathBuf, String> {
    validate_digest(digest)?;
    Ok(content_dir.join(format!(
        "{}.json",
        digest.strip_prefix("sha256:").expect("validated digest")
    )))
}

fn manifest_file_path(content_dir: &Path, digest: &str) -> Result<PathBuf, String> {
    validate_digest(digest)?;
    Ok(content_dir.join(format!(
        "{MANIFEST_FILE_PREFIX}{}.json",
        digest.strip_prefix("sha256:").expect("validated digest")
    )))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn published_legacy_log_migrates_atomically_and_resumes_old_transcript_cursor() {
        let root = tempfile::tempdir().unwrap();
        let session_id = "session-1";
        let path = root.path().join("session-1.jsonl");
        let sidecar = path.with_extension(CONTENT_DIRECTORY_EXTENSION);
        fs::create_dir(&sidecar).unwrap();

        let observation = json!({"kind":"system_prompt","content":"published legacy instructions"});
        let content = serde_json::to_string(&observation).unwrap();
        let digest = digest_content(&content);
        let manifest = serde_json::to_string(&json!({
            "changes":[{"contentDigest":digest,"index":0,"kind":"system_prompt"}],
            "observationCount":1,
            "parentDigest":null
        }))
        .unwrap();
        let manifest_digest = digest_manifest(&manifest);
        let manifest_path = manifest_file_path(&sidecar, &manifest_digest).unwrap();
        fs::write(&manifest_path, &manifest).unwrap();

        let original = include_str!("../tests/fixtures/transcript/session.jsonl");
        let old_digest = "sha256:608038e10859b6eeaef30ed2702ab70bcaec9ea9b5d9cd044f5fa9313d0e854b";
        let original = original.replace(old_digest, &manifest_digest);
        fs::write(&path, &original).unwrap();
        let old_offset: usize = original.split_inclusive('\n').take(5).map(str::len).sum();
        let cursor =
            super::super::TranscriptSourceSliceCursorV1::decode(&format!("{old_offset}:5"))
                .unwrap();

        let error = super::super::migrate_legacy_observation_document(&path).unwrap_err();
        assert!(
            error.contains("read model observation content failed"),
            "{error}"
        );
        assert_eq!(fs::read_to_string(&path).unwrap(), original);
        assert_eq!(fs::read_to_string(&manifest_path).unwrap(), manifest);

        let blob = content_file_path(&sidecar, &digest).unwrap();
        fs::write(&blob, &content).unwrap();
        super::super::migrate_legacy_observation_document(&path).unwrap();
        assert!(!sidecar.exists());
        let migrated = fs::read(&path).unwrap();
        let destination = root.path().join("copy");
        fs::create_dir(&destination).unwrap();
        let copied = destination.join("session-1.jsonl");
        fs::copy(&path, &copied).unwrap();
        let restored = super::super::read_session_document(&copied).unwrap();
        assert_eq!(
            restored.records[3].payload["observations"],
            json!([observation])
        );
        let resumed =
            super::super::read_transcript_source_slice(&path, session_id, Some(&cursor)).unwrap();
        assert_eq!(resumed.records[0].sequence(), 5);
        assert!(matches!(&resumed.records[0],
            super::super::TranscriptSourceRecord::Record(record) if record.event.event_id == "evt-reasoning"
        ));

        // A prior publication can leave the sidecars in place until the next startup.
        fs::create_dir(&sidecar).unwrap();
        fs::write(&manifest_path, &manifest).unwrap();
        fs::write(&blob, &content).unwrap();
        super::super::migrate_legacy_observation_document(&path).unwrap();
        assert!(!sidecar.exists());
        assert_eq!(fs::read(&path).unwrap(), migrated);
    }
}
