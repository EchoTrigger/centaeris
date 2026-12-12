use centaeris_core::runtime::contracts::current_timestamp_ms;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

pub(crate) const LAYOUT_SCHEMA_VERSION: u32 = 3;
static LAYOUT_MIGRATION_LOCK: Mutex<()> = Mutex::new(());

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct UserDataLayoutManifest {
    schema_version: u32,
    created_at_ms: i64,
    #[serde(default, skip_serializing_if = "is_false")]
    observation_migration_pending: bool,
}

fn is_false(value: &bool) -> bool {
    !value
}

pub(crate) fn ensure_user_data_layout() -> Result<(), String> {
    ensure_user_data_layout_at(&profile_root(), &sessions_dir_path(), false)
}

pub(crate) fn ensure_user_data_layout_on_start() -> Result<(), String> {
    ensure_user_data_layout_at(&profile_root(), &sessions_dir_path(), true)
}

/// A shared Runtime must upgrade under the exclusive profile writer lock.
pub(crate) fn layout_upgrade_required(data_root: &Path) -> Result<bool, String> {
    let path = data_root.join("layout.json");
    match read_layout_manifest(&path)? {
        None => Ok(true),
        Some((version, _)) => Ok(version < u64::from(LAYOUT_SCHEMA_VERSION)),
    }
}

/// Creates the profile directories needed before acquiring its writer lock.
pub fn ensure_runtime_directory(data_root: &Path) -> Result<(), String> {
    ensure_dir(data_root, "user data root")?;
    ensure_dir(data_root.join("runtime").as_path(), "runtime directory")
}

fn ensure_user_data_layout_at(
    data_root: &Path,
    sessions_dir: &Path,
    retry_pending: bool,
) -> Result<(), String> {
    ensure_dir(data_root, "user data root")?;
    for (path, label) in [
        (data_root.join("config"), "config directory"),
        (data_root.join("secrets"), "secrets directory"),
        (data_root.join("sessions"), "sessions directory"),
        (
            data_root.join("runtime").join("document"),
            "runtime document directory",
        ),
        (
            data_root.join("runtime").join("live-text"),
            "runtime live text journal directory",
        ),
        (
            data_root.join("runtime").join("inputs"),
            "runtime input directory",
        ),
        (
            data_root.join("runtime").join("operation-receipts"),
            "runtime operation receipt directory",
        ),
        (data_root.join("plugins"), "plugins directory"),
        (
            data_root.join("skills").join("system"),
            "system skills directory",
        ),
    ] {
        ensure_dir(path.as_path(), label)?;
    }
    crate::user_config::ensure_at(data_root.join("config.toml").as_path())?;
    ensure_layout_manifest_at(&data_root.join("layout.json"), sessions_dir, retry_pending)?;
    Ok(())
}

/// Resolves the existing local profile root and its environment override.
pub fn profile_root() -> PathBuf {
    if let Some(path_raw) = std::env::var_os("CENTAERIS_DESKTOP_DATA_DIR") {
        return PathBuf::from(path_raw);
    }
    if let Some(home_dir) = std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME")) {
        return PathBuf::from(home_dir).join(".centaeris");
    }
    panic!("CENTAERIS_DESKTOP_DATA_DIR or USERPROFILE/HOME is required to resolve .centaeris user data root")
}

pub(crate) fn profile_identity() -> Result<String, String> {
    profile_identity_for(profile_root().as_path())
}

/// Derives the identity of a local profile from its canonical path.
pub fn profile_identity_for(data_root: &Path) -> Result<String, String> {
    path_identity(data_root, "user data root")
}

pub(crate) fn runtime_store_identity() -> Result<String, String> {
    path_identity(runtime_store_db_path().as_path(), "runtime store")
}

fn path_identity(path: &Path, label: &str) -> Result<String, String> {
    let canonical = path
        .canonicalize()
        .map_err(|error| format!("canonicalize {label} {} failed: {error}", path.display()))?;
    let mut digest = Sha256::new();
    digest.update(canonical.to_string_lossy().as_bytes());
    let hex = format!("{:x}", digest.finalize());
    Ok(hex[..16].to_string())
}

pub(crate) fn user_config_file_path() -> PathBuf {
    if let Some(path_raw) = std::env::var_os("CENTAERIS_CONFIG_PATH") {
        return PathBuf::from(path_raw);
    }
    profile_root().join("config.toml")
}

pub(crate) fn runtime_secret_file_path() -> PathBuf {
    secrets_dir_path().join("runtime-secrets.json")
}

pub(crate) fn mcp_credential_file_path() -> PathBuf {
    secrets_dir_path().join("mcp-credentials.json")
}

pub(crate) fn workspace_state_file_path() -> PathBuf {
    config_dir_path().join("workspace.json")
}

pub(crate) fn runtime_store_db_path() -> PathBuf {
    runtime_dir_path().join("runtime.sqlite3")
}

pub(crate) fn plugin_roots() -> Vec<PathBuf> {
    let mut roots = vec![plugins_dir_path()];
    if let Some(root) = bundled_native_plugin_root() {
        roots.push(root);
    }
    roots
}

fn bundled_native_plugin_root() -> Option<PathBuf> {
    let executable_dir = std::env::current_exe()
        .ok()
        .and_then(|path| path.parent().map(Path::to_path_buf))?;
    for directory in executable_dir.ancestors() {
        let packaged = directory.join("native-plugins");
        if packaged.is_dir() {
            return Some(packaged);
        }
    }
    None
}

pub(crate) fn find_session_log_file_path(session_id: &str) -> Result<Option<PathBuf>, String> {
    let _guard = crate::message_log::lock_session_logs_for_read()?;
    crate::session_catalog::path_unlocked(&sessions_dir_path(), session_id)
}

fn read_layout_manifest(file_path: &Path) -> Result<Option<(u64, String)>, String> {
    let raw = match fs::read_to_string(file_path) {
        Ok(raw) => raw,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => {
            return Err(format!(
                "read user data layout manifest failed for {}: {error}",
                file_path.display()
            ))
        }
    };
    let envelope: serde_json::Value = serde_json::from_str(&raw).map_err(|error| {
        format!(
            "parse user data layout manifest failed for {}: {error}",
            file_path.display()
        )
    })?;
    let schema_version = envelope
        .get("schemaVersion")
        .and_then(serde_json::Value::as_u64)
        .ok_or("user data layout schemaVersion must be an unsigned integer")?;
    Ok(Some((schema_version, raw)))
}

fn parse_layout_manifest(
    path: &Path,
    version: u64,
    raw: &str,
) -> Result<UserDataLayoutManifest, String> {
    serde_json::from_str(raw).map_err(|error| {
        format!(
            "parse user data layout v{version} manifest failed for {}: {error}",
            path.display()
        )
    })
}

fn persist_layout_manifest(path: &Path, manifest: &UserDataLayoutManifest) -> Result<(), String> {
    let mut encoded = serde_json::to_vec_pretty(manifest)
        .map_err(|error| format!("serialize user data layout manifest failed: {error}"))?;
    encoded.push(b'\n');
    crate::atomic_file::write_file_atomically(path, &encoded, "user data layout manifest")?;
    crate::atomic_file::sync_parent_directory(path, "user data layout manifest parent")
}

fn ensure_layout_manifest_at(
    file_path: &Path,
    sessions_dir: &Path,
    retry_pending: bool,
) -> Result<(), String> {
    let _guard = LAYOUT_MIGRATION_LOCK
        .lock()
        .map_err(|_| "layout migration lock poisoned")?;

    let mut manifest = match read_layout_manifest(file_path)? {
        None => UserDataLayoutManifest {
            schema_version: 0,
            created_at_ms: current_timestamp_ms(),
            observation_migration_pending: false,
        },
        Some((1, raw)) => migrate_layout_v1(file_path, &raw)?,
        Some((2, raw)) => parse_layout_manifest(file_path, 2, &raw)?,
        Some((version, raw)) if version == u64::from(LAYOUT_SCHEMA_VERSION) => {
            let manifest = parse_layout_manifest(file_path, version, &raw)?;
            if !manifest.observation_migration_pending || !retry_pending {
                return Ok(());
            }
            manifest
        }
        Some((version, _)) if version < u64::from(LAYOUT_SCHEMA_VERSION) => {
            return Err(format!(
                "no user data layout forward migration exists from schemaVersion {version} to {LAYOUT_SCHEMA_VERSION}"
            ));
        }
        Some((version, _)) => {
            return Err(format!(
                "refusing user data layout downgrade from schemaVersion {version} to {LAYOUT_SCHEMA_VERSION}"
            ));
        }
    };

    // Fence earlier Runtime binaries before any Session log is replaced.
    if manifest.schema_version != LAYOUT_SCHEMA_VERSION {
        manifest.schema_version = LAYOUT_SCHEMA_VERSION;
        manifest.observation_migration_pending = true;
        persist_layout_manifest(file_path, &manifest)?;
    }
    if crate::message_log::migrate_legacy_observation_logs(sessions_dir)? {
        manifest.observation_migration_pending = false;
        persist_layout_manifest(file_path, &manifest)?;
    }
    Ok(())
}

// Version two prevents pre-catalog Runtime binaries from writing logs without
// recording dirty intents. Only Host layout metadata changes; logs stay intact.
fn migrate_layout_v1(file_path: &Path, raw: &str) -> Result<UserDataLayoutManifest, String> {
    let mut manifest = parse_layout_manifest(file_path, 1, raw)?;
    let backup = file_path.with_file_name("layout.json.pre-v1-to-v2.backup");
    match fs::read(&backup) {
        Ok(bytes) if bytes == raw.as_bytes() => {}
        Ok(_) => return Err("layout migration backup differs from v1 source".into()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            crate::atomic_file::write_file_atomically(
                &backup,
                raw.as_bytes(),
                "layout migration backup",
            )?;
        }
        Err(error) => return Err(format!("read layout migration backup failed: {error}")),
    }
    manifest.schema_version = 2;
    persist_layout_manifest(file_path, &manifest)?;
    Ok(manifest)
}

fn config_dir_path() -> PathBuf {
    profile_root().join("config")
}

fn secrets_dir_path() -> PathBuf {
    profile_root().join("secrets")
}

pub(crate) fn sessions_dir_path() -> PathBuf {
    if let Some(path_raw) = std::env::var_os("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR") {
        return PathBuf::from(path_raw);
    }
    profile_root().join("sessions")
}

pub(crate) fn system_skills_dir() -> PathBuf {
    profile_root().join("skills").join("system")
}

fn runtime_dir_path() -> PathBuf {
    profile_root().join("runtime")
}

pub(crate) fn plugins_dir_path() -> PathBuf {
    profile_root().join("plugins")
}

pub(crate) fn runtime_live_text_journal_dir_path() -> PathBuf {
    runtime_dir_path().join("live-text")
}

pub(crate) fn runtime_inputs_dir_path() -> PathBuf {
    runtime_dir_path().join("inputs")
}

pub(crate) fn runtime_operation_receipts_dir_path() -> PathBuf {
    runtime_dir_path().join("operation-receipts")
}

fn ensure_dir(path: &Path, label: &str) -> Result<(), String> {
    if path.exists() && !path.is_dir() {
        return Err(format!(
            "{label} path is not a directory: {}",
            path.display()
        ));
    }
    fs::create_dir_all(path).map_err(|error| format!("create {label} failed: {error}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn catalog_layout_migration_preserves_facts_and_blocks_legacy_writers() {
        let root = std::env::temp_dir().join(format!(
            "centaeris-layout-catalog-upgrade-{}-{}",
            std::process::id(),
            current_timestamp_ms()
        ));
        fs::create_dir_all(&root).unwrap();
        let manifest = root.join("layout.json");
        let old = br#"{"schemaVersion":1,"createdAtMs":42}"#;
        fs::write(&manifest, old).unwrap();
        let source = root.join("authoritative.jsonl");
        fs::write(&source, b"unchanged source").unwrap();
        ensure_layout_manifest_at(&manifest, &root.join("sessions"), true).unwrap();
        let upgraded: UserDataLayoutManifest =
            serde_json::from_slice(&fs::read(&manifest).unwrap()).unwrap();
        assert_eq!(upgraded.schema_version, 3);
        assert_eq!(upgraded.created_at_ms, 42);
        assert_eq!(
            fs::read(root.join("layout.json.pre-v1-to-v2.backup")).unwrap(),
            old
        );
        assert_eq!(fs::read(&source).unwrap(), b"unchanged source");
        let bytes = fs::read(&manifest).unwrap();
        ensure_layout_manifest_at(&manifest, &root.join("sessions"), true).unwrap();
        assert_eq!(fs::read(&manifest).unwrap(), bytes);
        // Resume a crash after backup publication but before manifest replacement.
        fs::write(&manifest, old).unwrap();
        ensure_layout_manifest_at(&manifest, &root.join("sessions"), true).unwrap();
        assert_eq!(fs::read(&manifest).unwrap(), bytes);
        fs::write(&manifest, old).unwrap();
        fs::write(root.join("layout.json.pre-v1-to-v2.backup"), b"conflict").unwrap();
        assert!(
            ensure_layout_manifest_at(&manifest, &root.join("sessions"), true)
                .unwrap_err()
                .contains("backup differs")
        );
        assert_eq!(fs::read(&manifest).unwrap(), old);
        fs::write(root.join("layout.json.pre-v1-to-v2.backup"), old).unwrap();
        // A v2 Runtime refuses to open the v3 profile.
        assert!(upgraded.schema_version > 2);
        fs::write(
            &manifest,
            br#"{"schemaVersion":1,"createdAtMs":42,"unknown":true}"#,
        )
        .unwrap();
        assert!(ensure_layout_manifest_at(&manifest, &root.join("sessions"), true).is_err());
        assert!(fs::read_to_string(&manifest).unwrap().contains("unknown"));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn ordered_layout_fences_and_resumes_migration_then_skips_session_discovery() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("layout.json");
        let sessions = root.path().join("sessions");
        fs::write(&path, br#"{"schemaVersion":2,"createdAtMs":42}"#).unwrap();
        assert!(layout_upgrade_required(root.path()).unwrap());

        // An interrupted scan keeps the v3 fence and remains resumable.
        fs::write(&sessions, b"temporarily not a directory").unwrap();
        assert!(ensure_layout_manifest_at(&path, &sessions, true).is_err());
        let pending: UserDataLayoutManifest =
            serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        assert_eq!(pending.schema_version, 3);
        assert!(pending.observation_migration_pending);
        assert!(!layout_upgrade_required(root.path()).unwrap());
        fs::remove_file(&sessions).unwrap();

        let day = sessions.join("26/12/10");
        fs::create_dir_all(&day).unwrap();
        let healthy = day.join("session-1.jsonl");
        let corrupt = day.join("session-2.jsonl");
        let healthy_sidecar = healthy.with_extension("observations");
        fs::create_dir(&healthy_sidecar).unwrap();
        let corrupt_sidecar = corrupt.with_extension("observations");
        let orphan_sidecar = day.join("deleted-session.observations");
        fs::create_dir(&orphan_sidecar).unwrap();
        let held_orphan = day.join("unrecognized.observations");
        fs::create_dir(&held_orphan).unwrap();
        fs::write(held_orphan.join(".notes.tmp"), b"user data").unwrap();
        let source = include_str!("tests/fixtures/transcript/session.jsonl");
        let corrupt_source = source.replace("session-1", "session-2");
        fs::write(&healthy, source).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(&healthy, fs::Permissions::from_mode(0o600)).unwrap();
        }
        fs::write(&corrupt, &corrupt_source).unwrap();
        let manifest_name =
            "manifest-608038e10859b6eeaef30ed2702ab70bcaec9ea9b5d9cd044f5fa9313d0e854b.json";
        let manifest_bytes = include_bytes!("tests/fixtures/transcript/session-1.observations/manifest-608038e10859b6eeaef30ed2702ab70bcaec9ea9b5d9cd044f5fa9313d0e854b.json");
        fs::write(healthy_sidecar.join(manifest_name), manifest_bytes).unwrap();
        fs::write(orphan_sidecar.join(manifest_name), manifest_bytes).unwrap();
        let temporary = format!(".{}.123.456.tmp", "a".repeat(64));
        fs::write(orphan_sidecar.join(temporary), b"unpublished").unwrap();
        fs::write(held_orphan.join(manifest_name), manifest_bytes).unwrap();

        ensure_layout_manifest_at(&path, &sessions, true).unwrap();
        assert!(!layout_upgrade_required(root.path()).unwrap());
        assert!(!healthy_sidecar.exists());
        assert!(!orphan_sidecar.exists());
        assert!(held_orphan.join(".notes.tmp").is_file());
        assert!(held_orphan.join(manifest_name).is_file());
        assert!(!corrupt_sidecar.exists());
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            assert_eq!(
                fs::metadata(&healthy).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }
        assert_eq!(fs::read_to_string(&corrupt).unwrap(), corrupt_source);
        let pending: UserDataLayoutManifest =
            serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        assert!(pending.observation_migration_pending);
        let diagnostics = crate::session_files::SessionFiles::new(sessions.clone())
            .diagnostics()
            .unwrap();
        assert_eq!(diagnostics.len(), 1);
        assert_eq!(diagnostics[0].session_id.as_deref(), Some("session-2"));
        assert_eq!(diagnostics[0].code, "session_file_invalid");

        let not_a_directory = root.path().join("not-a-directory");
        fs::write(&not_a_directory, b"prevents a discovery pass").unwrap();
        ensure_layout_manifest_at(&path, &not_a_directory, false).unwrap();

        // An incomplete sidecar must keep the durable retry witness.
        fs::create_dir(&corrupt_sidecar).unwrap();
        ensure_layout_manifest_at(&path, &sessions, true).unwrap();
        let pending: UserDataLayoutManifest =
            serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        assert!(pending.observation_migration_pending);
        assert!(corrupt_sidecar.is_dir());
        let diagnostics = crate::session_files::SessionFiles::new(sessions.clone())
            .diagnostics()
            .unwrap();
        assert_eq!(diagnostics.len(), 1);
        assert!(diagnostics[0]
            .message
            .contains("legacy model observation migration did not complete"));

        fs::write(corrupt_sidecar.join(manifest_name), manifest_bytes).unwrap();
        fs::remove_file(held_orphan.join(".notes.tmp")).unwrap();
        ensure_layout_manifest_at(&path, &sessions, true).unwrap();
        assert!(!corrupt_sidecar.exists());
        assert!(!held_orphan.exists());
        assert!(crate::session_files::SessionFiles::new(sessions)
            .diagnostics()
            .unwrap()
            .is_empty());

        // Completed upgrades do not scan, even on startup.
        ensure_layout_manifest_at(&path, &not_a_directory, true).unwrap();
        let installed: UserDataLayoutManifest =
            serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        assert_eq!(installed.created_at_ms, 42);
        assert!(!installed.observation_migration_pending);
    }

    #[test]
    fn layout_creates_distinct_plugin_and_skill_directories() {
        let root = std::env::temp_dir().join(format!(
            "centaeris-user-layout-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .expect("clock after epoch")
                .as_nanos()
        ));

        ensure_user_data_layout_at(&root, &root.join("sessions"), true)
            .expect("create user data layout");

        assert!(root.join("config").is_dir());
        assert!(root.join("plugins").is_dir());
        assert!(root.join("skills").is_dir());
        assert!(root.join("skills").join("system").is_dir());
        assert!(root.join("runtime").join("operation-receipts").is_dir());
        assert!(root.join("config.toml").is_file());
        assert_eq!(
            fs::read_dir(root.join("config"))
                .expect("read config directory")
                .count(),
            0
        );
        assert_eq!(
            fs::read_dir(root.join("skills"))
                .expect("read skills directory")
                .count(),
            1
        );

        fs::remove_dir_all(root).expect("remove test user data layout");
    }

    #[test]
    fn layout_schema_dispatch_rejects_unimplemented_upgrade_and_downgrade() {
        let root = std::env::temp_dir().join(format!(
            "centaeris-user-layout-schema-{}-{}",
            std::process::id(),
            current_timestamp_ms()
        ));
        fs::create_dir_all(root.as_path()).expect("create root");
        let manifest = root.join("layout.json");
        fs::write(&manifest, r#"{"schemaVersion":0,"createdAtMs":1}"#).expect("write old layout");
        assert!(
            ensure_layout_manifest_at(&manifest, &root.join("sessions"), true)
                .expect_err("old layout")
                .contains("no user data layout forward migration exists")
        );
        fs::write(&manifest, r#"{"schemaVersion":4,"createdAtMs":1}"#)
            .expect("write future layout");
        assert!(
            ensure_layout_manifest_at(&manifest, &root.join("sessions"), true)
                .expect_err("future layout")
                .contains("refusing user data layout downgrade")
        );
        fs::remove_dir_all(root).expect("remove root");
    }

    #[test]
    fn endpoint_layout_creates_only_data_root_and_runtime_directory() {
        let root = std::env::temp_dir().join(format!(
            "centaeris-runtime-endpoint-layout-{}-{}",
            std::process::id(),
            current_timestamp_ms()
        ));
        ensure_runtime_directory(root.as_path()).expect("endpoint layout");
        assert!(root.join("runtime").is_dir());
        assert!(!root.join("layout.json").exists());
        assert!(!root.join("config.toml").exists());
        assert!(!root.join("sessions").exists());
        fs::remove_dir_all(root).expect("remove root");
    }
}
