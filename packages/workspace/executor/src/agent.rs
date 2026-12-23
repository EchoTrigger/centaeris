#[cfg(target_os = "linux")]
use std::collections::BTreeMap;
use std::collections::{BTreeSet, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, BufWriter, Read, Write};
use std::path::{Path, PathBuf};

use centaeris_core::execution::{
    run_direct_execution_file_system_operation, run_policy_scoped_execution_file_system_operation,
    ExecutionFileSystemError, ExecutionFileSystemErrorKind, ExecutionFileSystemOperation,
    ExecutionFileSystemOutput, ExecutionFileSystemRequest, MAX_EXECUTION_INPUT_BYTES,
    MAX_PUBLISHED_ARTIFACT_BYTES,
};
use serde::de::DeserializeOwned;
use sha2::{Digest, Sha256};
use unicode_normalization::UnicodeNormalization;

#[cfg(test)]
use centaeris_core::execution::WORKSPACE_DATA_ROOT;

mod snapshot_capture;
mod workspace;

use crate::memory::{is_memory_uri, run_memory_file_system_operation};
#[cfg(any(target_os = "linux", test))]
use crate::protocol::SANDBOX_WORKSPACE_GENERATION_SCHEMA;
use crate::protocol::{
    SandboxArtifactRequest, SandboxFileSystemRequest, SandboxFileSystemResult,
    SandboxInputInventory, SandboxInputRevokeRequest, SandboxMaterializedInput,
    SandboxWorkspaceGeneration, SandboxWorkspaceSnapshotFile, SandboxWorkspaceSnapshotManifest,
    SandboxWorkspaceSnapshotSymlink, SANDBOX_INPUT_INVENTORY_SCHEMA,
    SANDBOX_WORKSPACE_GENERATION_QUERY_LINE, SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA,
    SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA_V1,
};
#[cfg(target_os = "linux")]
use crate::protocol::{
    SandboxArtifactStreamHeader, SANDBOX_ARTIFACT_STREAM_HEADER_LIMIT,
    SANDBOX_ARTIFACT_STREAM_SCHEMA,
};

const STATE_ROOT: &str = "/run/centaeris";
const INPUT_INVENTORY_PATH: &str = "/run/centaeris/inputs.json";
#[cfg(target_os = "linux")]
const WORKSPACE_GENERATION_SOCKET: &str = "/run/centaeris/workspace-generation.sock";
const MAX_JSON_BYTES: usize = 1024 * 1024;
const PLUGIN_ROOT: &str = "/opt/centaeris/plugins";
const SYSTEM_SKILL_ROOT: &str = "/opt/centaeris/system-skills";
const SNAPSHOT_PATH_MAX_BYTES: usize = 4 * 1024;
const SNAPSHOT_PATH_MAX_DEPTH: usize = 64;
const SNAPSHOT_IO_BUFFER_BYTES: usize = 64 * 1024;
#[cfg(all(target_os = "linux", test))]
const AGENT_UID: u32 = 10_001;
#[cfg(all(target_os = "linux", test))]
const AGENT_GID: u32 = 10_001;

fn workspace_root() -> Result<&'static Path, String> {
    Ok(workspace::context()?.root.as_path())
}

pub fn run_prepare_workspace_once() -> Result<(), String> {
    require_root()?;
    workspace::prepare()?;
    secure_roots()
}

pub fn run_prepare_workspace_with_input_inventory_once() -> Result<(), String> {
    run_prepare_workspace_once()?;
    let prepared = crate::protocol::PreparedWorkspace {
        inventory: load_inventory()?,
        empty_workspace: workspace::observed_empty(workspace::context()?),
    };
    serde_json::to_writer(std::io::stdout(), &prepared)
        .map_err(|error| format!("encode workspace preparation failed: {error}"))
}

#[derive(Debug, serde::Serialize, serde::Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct AgentProcessState {
    active_process_count: usize,
}

pub fn run_agent_process_state_once() -> Result<(), String> {
    let state = observe_agent_process_state(agent_process_ids)?;
    serde_json::to_writer(std::io::stdout(), &state)
        .map_err(|error| format!("write agent process state failed: {error}"))
}

fn observe_agent_process_state(
    inspect: impl FnOnce() -> Result<Vec<i32>, String>,
) -> Result<AgentProcessState, String> {
    Ok(AgentProcessState {
        active_process_count: inspect()?.len(),
    })
}

pub fn run_filesystem_once() -> Result<(), String> {
    let request = crate::protocol::read_filesystem_request(&mut std::io::stdin().lock())?;
    let result = run_file_system_request(request);
    let mut stdout = std::io::stdout().lock();
    crate::protocol::write_filesystem_result(&mut stdout, SandboxFileSystemResult::from(result))?;
    stdout
        .flush()
        .map_err(|_| "write filesystem helper result failed".into())
}

fn run_file_system_request(
    request: ExecutionFileSystemRequest,
) -> Result<ExecutionFileSystemOutput, ExecutionFileSystemError> {
    if is_memory_uri(request.model_path.as_str()) {
        run_memory_file_system_operation(SandboxFileSystemRequest {
            path: request.model_path,
            operation: request.operation,
        })
    } else if request.model_path.contains("://") {
        Err(ExecutionFileSystemError::new(
            ExecutionFileSystemErrorKind::InvalidPath,
            "filesystem URI scheme is unsupported",
        ))
    } else if request.model_path == SYSTEM_SKILL_ROOT
        || request
            .model_path
            .starts_with(&format!("{SYSTEM_SKILL_ROOT}/"))
    {
        run_read_only_file_system_operation(
            SandboxFileSystemRequest {
                path: request.model_path,
                operation: request.operation,
            },
            SYSTEM_SKILL_ROOT,
            "System Skill",
        )
    } else if request.model_path == PLUGIN_ROOT
        || request.model_path.starts_with(&format!("{PLUGIN_ROOT}/"))
    {
        run_plugin_file_system_operation(SandboxFileSystemRequest {
            path: request.model_path,
            operation: request.operation,
        })
    } else {
        run_policy_scoped_execution_file_system_operation(request)
    }
}

fn run_plugin_file_system_operation(
    request: SandboxFileSystemRequest,
) -> Result<centaeris_core::execution::ExecutionFileSystemOutput, ExecutionFileSystemError> {
    run_read_only_file_system_operation(request, PLUGIN_ROOT, "activated Plugin package")
}

fn run_read_only_file_system_operation(
    request: SandboxFileSystemRequest,
    root: &str,
    label: &str,
) -> Result<centaeris_core::execution::ExecutionFileSystemOutput, ExecutionFileSystemError> {
    if !matches!(
        &request.operation,
        ExecutionFileSystemOperation::ReadFile { .. }
            | ExecutionFileSystemOperation::ListDirectory { .. }
    ) {
        return Err(ExecutionFileSystemError::new(
            ExecutionFileSystemErrorKind::PermissionDenied,
            format!("{label} is read-only"),
        ));
    }
    validate_read_only_path(request.path.as_str(), root, label)?;
    run_direct_execution_file_system_operation(ExecutionFileSystemRequest {
        operation_id: None,
        cwd: PathBuf::from(root),
        policy: centaeris_core::execution::ExecutionPolicy::read_only_no_network(root),
        model_path: request.path,
        operation: request.operation,
    })
}

fn validate_read_only_path(
    path: &str,
    root_path: &str,
    label: &str,
) -> Result<(), ExecutionFileSystemError> {
    if path != root_path {
        let relative = path.strip_prefix(&format!("{root_path}/")).ok_or_else(|| {
            ExecutionFileSystemError::new(
                ExecutionFileSystemErrorKind::InvalidPath,
                format!("{label} path is invalid"),
            )
        })?;
        if relative.contains('\\')
            || relative.chars().any(char::is_control)
            || relative
                .split('/')
                .any(|component| component.is_empty() || matches!(component, "." | ".."))
        {
            return Err(ExecutionFileSystemError::new(
                ExecutionFileSystemErrorKind::InvalidPath,
                format!("{label} path is invalid"),
            ));
        }
    }
    let root = Path::new(root_path).canonicalize().map_err(|error| {
        ExecutionFileSystemError::new(
            ExecutionFileSystemErrorKind::HostUnavailable,
            format!("{label} projection is unavailable"),
        )
        .with_diagnostic(error.to_string())
    })?;
    let target = Path::new(path).canonicalize().map_err(|error| {
        let kind = if error.kind() == std::io::ErrorKind::NotFound {
            ExecutionFileSystemErrorKind::NotFound
        } else {
            ExecutionFileSystemErrorKind::Io
        };
        ExecutionFileSystemError::new(kind, format!("{label} path is unavailable"))
            .with_diagnostic(error.to_string())
    })?;
    if !target.starts_with(root) {
        return Err(ExecutionFileSystemError::new(
            ExecutionFileSystemErrorKind::PermissionDenied,
            format!("{label} path escaped the read-only projection"),
        ));
    }
    Ok(())
}

pub fn run_input_inventory_once() -> Result<(), String> {
    require_root()?;
    secure_roots()?;
    let mut inventory = load_inventory()?;
    let body = read_stdin(MAX_JSON_BYTES)?;
    if !body.is_empty() {
        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct ExpectedInputs {
            inputs: Vec<SandboxMaterializedInput>,
        }
        let expected: ExpectedInputs =
            serde_json::from_slice(&body).map_err(|_| "input inspection invalid")?;
        if expected.inputs.len() > 64 {
            return Err("input inspection limit exceeded".into());
        }
        let mut changed = false;
        let mut requested = BTreeSet::new();
        for input in expected.inputs {
            requested.insert(input.input_ref.clone());
            validate_materialized_input(&input)?;
            if input.state.is_some() {
                return Err("input inspection must name an active identity".into());
            }
            if let Some(existing) = inventory
                .inputs
                .iter()
                .find(|value| value.input_ref == input.input_ref)
            {
                if existing.virtual_path != input.virtual_path
                    || existing.sha256 != input.sha256
                    || existing.size_bytes != input.size_bytes
                    || existing.source_version != input.source_version
                {
                    return Err("input inspection identity conflict".into());
                }
                if existing.state.is_none()
                    && !recover_protected_input(&data_target(&input.virtual_path)?, &input)?
                {
                    return Err("input inventory protected file missing".into());
                }
                continue;
            }
            let target = data_target(&input.virtual_path)?;
            if recover_protected_input(&target, &input)? {
                inventory.inputs.push(input);
                changed = true;
            }
        }
        if changed {
            inventory
                .inputs
                .sort_by(|left, right| left.input_ref.cmp(&right.input_ref));
            save_inventory(&inventory)?;
        }
        inventory = requested_input_inventory(inventory, &requested);
    }
    write_input_inventory(&inventory)
}

fn write_input_inventory(inventory: &SandboxInputInventory) -> Result<(), String> {
    serde_json::to_writer(std::io::stdout(), inventory)
        .map_err(|error| format!("encode input inventory failed: {error}"))
}

fn requested_input_inventory(
    mut inventory: SandboxInputInventory,
    requested: &BTreeSet<String>,
) -> SandboxInputInventory {
    inventory
        .inputs
        .retain(|input| requested.contains(&input.input_ref));
    inventory
}

#[cfg(unix)]
fn recover_protected_input(
    target: &Path,
    expected: &SandboxMaterializedInput,
) -> Result<bool, String> {
    create_symlink_free_directories(
        workspace_root()?,
        target.parent().ok_or("input inspection path invalid")?,
    )?;
    inspect_protected_input(target, expected)
}

#[cfg(unix)]
fn inspect_protected_input(
    target: &Path,
    expected: &SandboxMaterializedInput,
) -> Result<bool, String> {
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};

    let metadata = match fs::symlink_metadata(target) {
        Ok(value) => value,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(_) => return Err("input inspection unavailable".into()),
    };
    if !metadata.is_file()
        || metadata.uid() != 0
        || metadata.mode() & 0o7777 != 0o444
        || metadata.len() != expected.size_bytes
    {
        return Err("input inspection protected identity mismatch".into());
    }
    let mut file = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(target)
        .map_err(|_| "input inspection read failed")?;
    let before = file
        .metadata()
        .map_err(|_| "input inspection unavailable")?;
    if file_version(&metadata) != file_version(&before) {
        return Err("input inspection protected identity changed".into());
    }
    copy_verified_input(&mut file, &mut std::io::sink(), expected)
        .map_err(|_| "input inspection content mismatch")?;
    let after = fs::symlink_metadata(target).map_err(|_| "input inspection unavailable")?;
    if file_version(&before) != file_version(&after) {
        return Err("input inspection protected identity changed".into());
    }
    Ok(true)
}

#[cfg(not(unix))]
fn recover_protected_input(
    _target: &Path,
    _expected: &SandboxMaterializedInput,
) -> Result<bool, String> {
    Err("sandbox helper requires Linux".into())
}

pub fn run_materialize_input_once() -> Result<(), String> {
    require_root()?;
    secure_roots()?;
    let mut source = std::io::stdin().lock();
    let input: SandboxMaterializedInput = read_frame_metadata(&mut source)?;
    validate_materialized_input(&input)?;
    if input.state.is_some() {
        return Err("materialized input request must be active".to_string());
    }
    let mut inventory = load_inventory()?;
    let target = data_target(input.virtual_path.as_str())?;
    if let Some(existing) = inventory
        .inputs
        .iter()
        .find(|existing| existing.input_ref == input.input_ref)
    {
        if existing != &input {
            return Err("materialized input identity conflict".to_string());
        }
        copy_verified_input(&mut source, &mut std::io::sink(), &input)?;
        if !recover_protected_input(&target, &input)? {
            return Err("input inventory protected file missing".into());
        }
        return Ok(());
    }
    install_protected_input(&target, &input, &mut source)?;
    inventory.inputs.push(input);
    inventory
        .inputs
        .sort_by(|left, right| left.input_ref.cmp(&right.input_ref));
    save_inventory(&inventory)
}

pub fn run_revoke_input_once() -> Result<(), String> {
    require_root()?;
    secure_roots()?;
    let request: SandboxInputRevokeRequest = read_json(MAX_JSON_BYTES)?;
    let target = data_target(request.virtual_path.as_str())?;
    let mut inventory = load_inventory()?;
    let input = inventory
        .inputs
        .iter_mut()
        .find(|input| input.input_ref == request.input_ref)
        .ok_or_else(|| "sandbox input is not materialized".to_string())?;
    if input.virtual_path != request.virtual_path {
        return Err("sandbox input identity conflict".to_string());
    }
    match input.state {
        Some(state) if state == request.state => return Ok(()),
        Some(_) => return Err("sandbox input state conflict".to_string()),
        None => {}
    }
    install_tombstone(target.as_path())?;
    input.state = Some(request.state);
    save_inventory(&inventory)
}

pub fn run_read_artifact_once() -> Result<(), String> {
    require_root()?;
    secure_roots()?;
    let request: SandboxArtifactRequest = read_json(MAX_JSON_BYTES)?;
    if request.max_bytes == 0 || request.max_bytes > MAX_PUBLISHED_ARTIFACT_BYTES {
        return Err("artifact size limit is invalid".to_string());
    }
    let relative = normalized_data_path(request.path.as_str())?;
    if load_inventory()?
        .inputs
        .iter()
        .any(|input| input.state.is_none() && input.virtual_path == relative)
    {
        return Err("protected input cannot be published as an artifact".to_string());
    }
    let filename = Path::new(relative.as_str())
        .file_name()
        .and_then(|value| value.to_str())
        .filter(|value| !value.is_empty())
        .ok_or_else(|| "artifact filename is invalid".to_string())?
        .to_string();
    stream_artifact(
        relative.as_str(),
        filename,
        request.max_bytes,
        &mut std::io::stdout().lock(),
    )
}

#[derive(Default)]
struct SnapshotObservation {
    operation_id: Option<String>,
    scanned_entries: u64,
    source_read_bytes: u64,
}
impl SnapshotObservation {
    fn from_environment() -> Self {
        let operation_id = (std::env::var("WORKSPACE_PERF_OBSERVATIONS").as_deref() == Ok("1"))
            .then(|| std::env::var("WORKSPACE_PERF_OPERATION_ID").ok())
            .flatten()
            .filter(|id| {
                !id.is_empty()
                    && id.len() <= 160
                    && id
                        .bytes()
                        .all(|byte| byte.is_ascii_alphanumeric() || b"_.:-".contains(&byte))
            });
        Self {
            operation_id,
            ..Self::default()
        }
    }

    fn emit(&self, ok: bool) {
        self.emit_to(ok, &mut std::io::stderr().lock());
    }

    fn emit_to(&self, ok: bool, output: &mut impl Write) {
        let Some(operation_id) = &self.operation_id else {
            return;
        };
        for (metric, value) in [
            ("scannedEntries", self.scanned_entries),
            ("sourceReadBytes", self.source_read_bytes),
        ] {
            let event = serde_json::json!({"schema":"workspace.perf.v1", "source":"sandbox", "phase":"workspaceProtection",
                "operationId":operation_id, "metric":metric, "value":value, "outcome":if ok {"ok"} else {"error"}});
            let _ = writeln!(output, "{event}");
        }
    }

    #[cfg(any(target_os = "linux", test))]
    fn source_read(&mut self, count: usize) {
        if self.operation_id.is_some() {
            self.source_read_bytes = self.source_read_bytes.saturating_add(count as u64);
        }
    }

    fn scanned_entry(&mut self) {
        if self.operation_id.is_some() {
            self.scanned_entries = self.scanned_entries.saturating_add(1);
        }
    }
}

pub fn run_snapshot_collect_once() -> Result<(), String> {
    let mut observation = SnapshotObservation::from_environment();
    let result = (|| {
        require_root()?;
        secure_roots()?;
        let manifest = collect_snapshot_manifest(&load_inventory()?, &mut observation)?;
        if manifest.is_empty() {
            return Ok(());
        }
        write_snapshot_frame(&manifest, &mut observation)
    })();
    observation.emit(result.is_ok());
    result
}

pub fn run_snapshot_capture_once() -> Result<(), String> {
    snapshot_capture::run()
}

pub fn run_snapshot_restore_once() -> Result<(), String> {
    require_root()?;
    secure_roots()?;
    let mut stdin = std::io::stdin().lock();
    restore_snapshot_frame(&mut stdin, &load_inventory()?)
}

fn restore_snapshot_frame(
    input: &mut impl Read,
    inputs: &SandboxInputInventory,
) -> Result<(), String> {
    let mut length = [0_u8; 4];
    input
        .read_exact(&mut length)
        .map_err(|error| format!("read snapshot manifest length failed: {error}"))?;
    let manifest_length = u32::from_be_bytes(length) as usize;
    if manifest_length == 0 || manifest_length > MAX_JSON_BYTES {
        return Err("snapshot manifest length is invalid".to_string());
    }
    let mut manifest_bytes = vec![0_u8; manifest_length];
    input
        .read_exact(manifest_bytes.as_mut_slice())
        .map_err(|error| format!("read snapshot manifest failed: {error}"))?;
    let manifest =
        serde_json::from_slice::<SandboxWorkspaceSnapshotManifest>(manifest_bytes.as_slice())
            .map_err(|error| format!("decode snapshot manifest failed: {error}"))?;
    if canonical_snapshot_manifest_bytes(&manifest)? != manifest_bytes {
        return Err("snapshot manifest is not canonical".to_string());
    }
    let mut created_directories = BTreeSet::new();
    for directory in &manifest.directories {
        // Ancestor directories may already contain current protected inputs.
        // An old directory at or below an input cannot replace that authority.
        if inputs.inputs.iter().any(|input| {
            directory == &input.virtual_path
                || directory
                    .strip_prefix(&input.virtual_path)
                    .is_some_and(|suffix| suffix.starts_with('/'))
        }) {
            continue;
        }
        create_snapshot_directories(&workspace_root()?.join(directory), &mut created_directories)?;
    }
    for file in &manifest.files {
        if inputs
            .inputs
            .iter()
            .any(|input| snapshot_paths_conflict(file.path.as_str(), input.virtual_path.as_str()))
        {
            restore_snapshot_contents(input, &mut std::io::sink(), file)?;
            continue;
        }
        restore_snapshot_file(input, file, &mut created_directories)?;
    }
    // Links are created last. Neither a file nor a directory can traverse one
    // while this snapshot is being restored.
    for link in &manifest.symlinks {
        if inputs
            .inputs
            .iter()
            .any(|input| snapshot_paths_conflict(&link.path, &input.virtual_path))
        {
            continue;
        }
        restore_snapshot_symlink(link, &mut created_directories)?;
    }
    let mut trailing = [0_u8; 1];
    if input
        .read(&mut trailing)
        .map_err(|error| format!("read snapshot trailing bytes failed: {error}"))?
        != 0
    {
        return Err("snapshot frame has trailing bytes".to_string());
    }
    seal_snapshot_directories(&created_directories)?;
    Ok(())
}

fn restore_snapshot_contents(
    input: &mut impl Read,
    output: &mut impl Write,
    expected: &SandboxWorkspaceSnapshotFile,
) -> Result<(), String> {
    let mut digest = Sha256::new();
    let mut remaining = expected.size_bytes;
    let mut buffer = [0_u8; SNAPSHOT_IO_BUFFER_BYTES];
    while remaining != 0 {
        let wanted = buffer.len().min(remaining as usize);
        input
            .read_exact(&mut buffer[..wanted])
            .map_err(|error| format!("read snapshot file bytes failed: {error}"))?;
        output
            .write_all(&buffer[..wanted])
            .map_err(|error| format!("write snapshot restore target failed: {error}"))?;
        digest.update(&buffer[..wanted]);
        remaining -= wanted as u64;
    }
    if format!("sha256:{:x}", digest.finalize()) != expected.sha256 {
        return Err("snapshot restore file integrity mismatch".to_string());
    }
    Ok(())
}

pub fn run_workspace_watch() -> Result<(), String> {
    require_root()?;
    secure_roots()?;
    workspace_watch_loop(None)
}

/// Serve the private watcher socket while the supervisor holds the startup pipe.
pub fn run_supervised_workspace_watch() -> Result<(), String> {
    require_root()?;
    secure_roots()?;
    workspace_watch_loop(Some(std::io::stdin()))
}

pub fn run_workspace_generation_once() -> Result<(), String> {
    require_root()?;
    let generation = query_workspace_generation()?;
    generation.validate()?;
    serde_json::to_writer(std::io::stdout(), &generation)
        .map_err(|error| format!("encode workspace generation failed: {error}"))
}

pub fn run_workspace_generation_rpc() -> Result<(), String> {
    require_root()?;
    workspace_generation_rpc_loop(
        std::io::stdin(),
        std::io::stdout(),
        query_workspace_generation,
    )
}

/// Query the watcher epoch supplied by the Host Supervisor for this instance.
#[cfg(target_os = "linux")]
pub fn run_supervised_workspace_generation_once() -> Result<(), String> {
    require_workspace_generation_expectation()?;
    run_workspace_generation_once()
}

/// Serve generation queries bound to the epoch supplied by the Host Supervisor.
#[cfg(target_os = "linux")]
pub fn run_supervised_workspace_generation_rpc() -> Result<(), String> {
    require_workspace_generation_expectation()?;
    run_workspace_generation_rpc()
}

#[cfg(target_os = "linux")]
fn require_workspace_generation_expectation() -> Result<(), String> {
    std::env::var_os(crate::protocol::WORKSPACE_WATCH_EXPECTED_EPOCH)
        .map(|_| ())
        .ok_or_else(|| "workspace generation watcher expectation is missing".into())
}

fn workspace_generation_rpc_loop(
    input: impl Read,
    output: impl Write,
    mut query: impl FnMut() -> Result<SandboxWorkspaceGeneration, String>,
) -> Result<(), String> {
    let mut reader = BufReader::new(input);
    let mut writer = BufWriter::new(output);
    loop {
        let mut request = Vec::new();
        let read = reader
            .by_ref()
            .take(MAX_JSON_BYTES as u64 + 2)
            .read_until(b'\n', &mut request)
            .map_err(|error| format!("read workspace generation RPC request failed: {error}"))?;
        if read == 0 {
            return Ok(());
        }
        if request != SANDBOX_WORKSPACE_GENERATION_QUERY_LINE {
            return Err("workspace generation RPC request is invalid".to_string());
        }
        let generation = query()?;
        generation.validate()?;
        serde_json::to_writer(&mut writer, &generation)
            .map_err(|error| format!("encode workspace generation RPC response failed: {error}"))?;
        writer
            .write_all(b"\n")
            .and_then(|_| writer.flush())
            .map_err(|error| format!("write workspace generation RPC response failed: {error}"))?;
    }
}

pub fn run_quiesce_agent_processes_once() -> Result<(), String> {
    require_agent()?;
    quiesce_agent_processes()
}

fn collect_snapshot_manifest(
    inventory: &SandboxInputInventory,
    observation: &mut SnapshotObservation,
) -> Result<SandboxWorkspaceSnapshotManifest, String> {
    let protected_paths = inventory
        .inputs
        .iter()
        .map(|input| input.virtual_path.as_str())
        .collect::<BTreeSet<_>>();
    let mut paths = SnapshotPaths::default();
    collect_snapshot_paths(
        workspace_root()?,
        "",
        &protected_paths,
        &mut paths,
        observation,
    )?;
    paths.files.sort_unstable();
    paths.directories.sort_unstable();
    paths
        .symlinks
        .sort_unstable_by(|left, right| left.path.cmp(&right.path));
    let files = paths
        .files
        .iter()
        .map(|path| snapshot_file_metadata(path.as_str(), observation))
        .collect::<Result<Vec<_>, _>>()?;
    collected_snapshot_manifest(files, paths.directories, paths.symlinks)
}

fn collected_snapshot_manifest(
    files: Vec<SandboxWorkspaceSnapshotFile>,
    directories: Vec<String>,
    symlinks: Vec<SandboxWorkspaceSnapshotSymlink>,
) -> Result<SandboxWorkspaceSnapshotManifest, String> {
    let manifest = SandboxWorkspaceSnapshotManifest {
        schema: SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA.to_string(),
        files,
        directories,
        symlinks,
    };
    if manifest.is_empty() {
        return Ok(manifest);
    }
    canonical_snapshot_manifest_bytes(&manifest)?;
    Ok(manifest)
}

#[derive(Default)]
struct SnapshotPaths {
    files: Vec<String>,
    directories: Vec<String>,
    symlinks: Vec<SandboxWorkspaceSnapshotSymlink>,
}

fn collect_snapshot_paths(
    directory: &Path,
    prefix: &str,
    protected_paths: &BTreeSet<&str>,
    paths: &mut SnapshotPaths,
    observation: &mut SnapshotObservation,
) -> Result<(), String> {
    for entry in fs::read_dir(directory)
        .map_err(|error| format!("read workspace directory failed: {error}"))?
    {
        let entry = entry.map_err(|error| format!("read workspace entry failed: {error}"))?;
        observation.scanned_entry();
        let name = entry
            .file_name()
            .into_string()
            .map_err(|_| "workspace path is not valid UTF-8".to_string())?;
        validate_snapshot_component(name.as_str())?;
        let relative = if prefix.is_empty() {
            name
        } else {
            format!("{prefix}/{name}")
        };
        validate_snapshot_path(relative.as_str())?;
        let metadata = fs::symlink_metadata(entry.path())
            .map_err(|error| format!("inspect workspace entry failed: {error}"))?;
        if protected_paths.contains(relative.as_str()) {
            validate_registered_input_file(&metadata)?;
            continue;
        }
        if metadata.file_type().is_symlink() {
            let target = fs::read_link(entry.path())
                .map_err(|error| format!("read workspace link failed: {error}"))?
                .into_os_string()
                .into_string()
                .map_err(|_| "workspace link target is not valid UTF-8".to_string())?;
            validate_snapshot_symlink_target(&target)?;
            paths.symlinks.push(SandboxWorkspaceSnapshotSymlink {
                path: relative,
                target,
            });
            continue;
        }
        if metadata.is_dir() {
            paths.directories.push(relative.clone());
            collect_snapshot_paths(
                entry.path().as_path(),
                relative.as_str(),
                protected_paths,
                paths,
                observation,
            )?;
            continue;
        }
        if !metadata.is_file() {
            return Err("workspace snapshot does not support this node type".to_string());
        }
        paths.files.push(relative);
    }
    Ok(())
}

#[cfg(target_os = "linux")]
fn snapshot_file_metadata(
    relative_path: &str,
    observation: &mut SnapshotObservation,
) -> Result<SandboxWorkspaceSnapshotFile, String> {
    use std::os::unix::fs::MetadataExt;

    let mut file = open_artifact_beneath(relative_path)?;
    let before = file
        .metadata()
        .map_err(|_| "workspace snapshot source is unavailable".to_string())?;
    validate_snapshot_file_metadata(&before)?;
    let (size_bytes, sha256) = hash_snapshot_file(&mut file, observation)?;
    let after = file
        .metadata()
        .map_err(|_| "workspace snapshot source changed".to_string())?;
    if file_version(&before) != file_version(&after) || size_bytes != before.size() {
        return Err("workspace snapshot source changed".to_string());
    }
    Ok(SandboxWorkspaceSnapshotFile {
        path: relative_path.to_string(),
        size_bytes,
        sha256,
        executable: before.mode() & 0o111 != 0,
    })
}

#[cfg(not(target_os = "linux"))]
fn snapshot_file_metadata(
    _relative_path: &str,
    _observation: &mut SnapshotObservation,
) -> Result<SandboxWorkspaceSnapshotFile, String> {
    Err("sandbox helper requires Linux".to_string())
}

#[cfg(any(target_os = "linux", test))]
fn hash_snapshot_file(
    file: &mut impl Read,
    observation: &mut SnapshotObservation,
) -> Result<(u64, String), String> {
    let mut digest = Sha256::new();
    let mut size_bytes = 0_u64;
    let mut buffer = [0_u8; SNAPSHOT_IO_BUFFER_BYTES];
    loop {
        let count = file
            .read(&mut buffer)
            .map_err(|error| format!("read workspace snapshot source failed: {error}"))?;
        observation.source_read(count);
        if count == 0 {
            break;
        }
        size_bytes = size_bytes
            .checked_add(count as u64)
            .ok_or_else(|| "workspace snapshot size overflow".to_string())?;
        digest.update(&buffer[..count]);
    }
    Ok((size_bytes, format!("sha256:{:x}", digest.finalize())))
}

fn write_snapshot_frame(
    manifest: &SandboxWorkspaceSnapshotManifest,
    observation: &mut SnapshotObservation,
) -> Result<(), String> {
    let manifest_bytes = canonical_snapshot_manifest_bytes(manifest)?;
    verify_snapshot_nodes(manifest)?;
    let manifest_length = u32::try_from(manifest_bytes.len())
        .map_err(|_| "snapshot manifest is too large".to_string())?;
    let mut stdout = std::io::stdout().lock();
    stdout
        .write_all(&manifest_length.to_be_bytes())
        .and_then(|_| stdout.write_all(manifest_bytes.as_slice()))
        .map_err(|error| format!("write snapshot manifest failed: {error}"))?;
    for expected in &manifest.files {
        copy_snapshot_file(expected, &mut stdout, observation)?;
    }
    stdout
        .flush()
        .map_err(|error| format!("flush workspace snapshot failed: {error}"))
}

#[cfg(target_os = "linux")]
fn copy_snapshot_file(
    expected: &SandboxWorkspaceSnapshotFile,
    output: &mut (impl Write + ?Sized),
    observation: &mut SnapshotObservation,
) -> Result<(), String> {
    use std::os::unix::fs::MetadataExt;

    let mut file = open_artifact_beneath(expected.path.as_str())?;
    let before = file
        .metadata()
        .map_err(|_| "workspace snapshot source is unavailable".to_string())?;
    validate_snapshot_file_metadata(&before)?;
    if before.size() != expected.size_bytes || (before.mode() & 0o111 != 0) != expected.executable {
        return Err("workspace snapshot source changed".to_string());
    }
    copy_snapshot_content(&mut file, expected, output, observation)?;
    let after = file
        .metadata()
        .map_err(|_| "workspace snapshot source changed".to_string())?;
    if file_version(&before) != file_version(&after) {
        return Err("workspace snapshot source changed".to_string());
    }
    Ok(())
}

#[cfg(any(target_os = "linux", test))]
fn copy_snapshot_content(
    source: &mut impl Read,
    expected: &SandboxWorkspaceSnapshotFile,
    output: &mut (impl Write + ?Sized),
    observation: &mut SnapshotObservation,
) -> Result<(), String> {
    let (size_bytes, sha256) = copy_snapshot_contents(source, output, observation)?;
    if size_bytes != expected.size_bytes || sha256 != expected.sha256 {
        return Err("workspace snapshot source changed".to_string());
    }
    Ok(())
}

#[cfg(any(target_os = "linux", test))]
fn copy_snapshot_contents(
    file: &mut impl Read,
    output: &mut (impl Write + ?Sized),
    observation: &mut SnapshotObservation,
) -> Result<(u64, String), String> {
    let mut digest = Sha256::new();
    let mut size_bytes = 0_u64;
    let mut buffer = [0_u8; SNAPSHOT_IO_BUFFER_BYTES];
    loop {
        let count = file
            .read(&mut buffer)
            .map_err(|error| format!("read workspace snapshot source failed: {error}"))?;
        observation.source_read(count);
        if count == 0 {
            break;
        }
        output
            .write_all(&buffer[..count])
            .map_err(|error| format!("write workspace snapshot file failed: {error}"))?;
        size_bytes = size_bytes
            .checked_add(count as u64)
            .ok_or_else(|| "workspace snapshot size overflow".to_string())?;
        digest.update(&buffer[..count]);
    }
    Ok((size_bytes, format!("sha256:{:x}", digest.finalize())))
}

#[cfg(not(target_os = "linux"))]
fn copy_snapshot_file(
    _expected: &SandboxWorkspaceSnapshotFile,
    _output: &mut (impl Write + ?Sized),
    _observation: &mut SnapshotObservation,
) -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

fn canonical_snapshot_manifest_bytes(
    manifest: &SandboxWorkspaceSnapshotManifest,
) -> Result<Vec<u8>, String> {
    validate_snapshot_manifest(manifest)?;
    let bytes = serde_json::to_vec(manifest)
        .map_err(|error| format!("encode snapshot manifest failed: {error}"))?;
    if bytes.len() > MAX_JSON_BYTES {
        return Err("snapshot manifest is too large".to_string());
    }
    Ok(bytes)
}

fn validate_snapshot_manifest(manifest: &SandboxWorkspaceSnapshotManifest) -> Result<(), String> {
    if !matches!(
        manifest.schema.as_str(),
        SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA | SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA_V1
    ) || manifest.is_empty()
        || (manifest.schema == SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA_V1
            && (!manifest.directories.is_empty() || !manifest.symlinks.is_empty()))
    {
        return Err("snapshot manifest is invalid".to_string());
    }
    let mut previous = None;
    let mut expanded_size_bytes = 0_u64;
    for file in &manifest.files {
        validate_snapshot_path(file.path.as_str())?;
        validate_snapshot_sha256(file.sha256.as_str())?;
        if previous.is_some_and(|value: &str| value >= file.path.as_str())
            || previous.is_some_and(|value: &str| {
                file.path
                    .strip_prefix(value)
                    .is_some_and(|suffix| suffix.starts_with('/'))
            })
        {
            return Err("snapshot manifest paths are not sorted and unique".to_string());
        }
        expanded_size_bytes = expanded_size_bytes
            .checked_add(file.size_bytes)
            .ok_or_else(|| "snapshot expanded size overflow".to_string())?;
        previous = Some(file.path.as_str());
    }
    let mut paths = std::collections::BTreeMap::new();
    for file in &manifest.files {
        paths.insert(file.path.as_str(), false);
    }
    let mut previous = None;
    for directory in &manifest.directories {
        validate_snapshot_path(directory)?;
        if previous.is_some_and(|value: &str| value >= directory.as_str())
            || paths.insert(directory, true).is_some()
        {
            return Err("snapshot manifest paths are not sorted and unique".into());
        }
        previous = Some(directory.as_str());
    }
    let mut previous = None;
    for link in &manifest.symlinks {
        validate_snapshot_path(&link.path)?;
        validate_snapshot_symlink_target(&link.target)?;
        if previous.is_some_and(|value: &str| value >= link.path.as_str())
            || paths.insert(&link.path, false).is_some()
        {
            return Err("snapshot manifest paths are not sorted and unique".into());
        }
        previous = Some(link.path.as_str());
    }
    for path in paths.keys() {
        for (index, _) in path.match_indices('/') {
            if paths.get(&path[..index]) == Some(&false) {
                return Err("snapshot manifest parent is not a directory".into());
            }
        }
    }
    Ok(())
}

fn validate_snapshot_symlink_target(target: &str) -> Result<(), String> {
    // A target is literal link data, not a workspace path to resolve.
    if target.is_empty() || target.len() > SNAPSHOT_PATH_MAX_BYTES || target.contains('\0') {
        return Err("snapshot symlink target is invalid".into());
    }
    Ok(())
}

fn verify_snapshot_nodes(manifest: &SandboxWorkspaceSnapshotManifest) -> Result<(), String> {
    for directory in &manifest.directories {
        let metadata = fs::symlink_metadata(workspace_root()?.join(directory))
            .map_err(|_| "workspace snapshot source changed".to_string())?;
        if !metadata.is_dir() || metadata.file_type().is_symlink() {
            return Err("workspace snapshot source changed".into());
        }
    }
    for link in &manifest.symlinks {
        let path = workspace_root()?.join(&link.path);
        let metadata = fs::symlink_metadata(&path)
            .map_err(|_| "workspace snapshot source changed".to_string())?;
        if !metadata.file_type().is_symlink()
            || fs::read_link(path)
                .map_err(|_| "workspace snapshot source changed".to_string())?
                .as_os_str()
                != std::ffi::OsStr::new(&link.target)
        {
            return Err("workspace snapshot source changed".into());
        }
    }
    Ok(())
}

fn validate_snapshot_path(path: &str) -> Result<(), String> {
    let normalized = normalized_data_path(path)?;
    if normalized == "."
        || normalized != path
        || path.len() > SNAPSHOT_PATH_MAX_BYTES
        || path.split('/').count() > SNAPSHOT_PATH_MAX_DEPTH
        || path.nfc().collect::<String>() != path
    {
        return Err("snapshot path is invalid".to_string());
    }
    Ok(())
}

fn validate_snapshot_component(component: &str) -> Result<(), String> {
    if component.is_empty()
        || component == "."
        || component == ".."
        || component.contains(['/', '\\'])
        || component.chars().any(char::is_control)
        || component.nfc().collect::<String>() != component
    {
        return Err("workspace snapshot path is invalid".to_string());
    }
    Ok(())
}

fn validate_snapshot_sha256(value: &str) -> Result<(), String> {
    if value.len() != 71
        || !value.starts_with("sha256:")
        || !value[7..]
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    {
        return Err("snapshot SHA-256 is invalid".to_string());
    }
    Ok(())
}

#[cfg(target_os = "linux")]
fn validate_snapshot_file_metadata(metadata: &fs::Metadata) -> Result<(), String> {
    use std::os::unix::fs::MetadataExt;

    if !metadata.is_file() || metadata.nlink() != 1 || metadata.uid() != workspace::context()?.uid {
        return Err("workspace snapshot source is unsafe".to_string());
    }
    Ok(())
}

#[cfg(target_os = "linux")]
fn validate_registered_input_file(metadata: &fs::Metadata) -> Result<(), String> {
    use std::os::unix::fs::MetadataExt;

    if !metadata.is_file() || metadata.uid() != 0 || metadata.nlink() != 1 {
        return Err("registered sandbox input is unsafe".to_string());
    }
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn validate_registered_input_file(_metadata: &fs::Metadata) -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

fn snapshot_paths_conflict(left: &str, right: &str) -> bool {
    left == right
        || left
            .strip_prefix(right)
            .is_some_and(|suffix| suffix.starts_with('/'))
        || right
            .strip_prefix(left)
            .is_some_and(|suffix| suffix.starts_with('/'))
}

#[cfg(target_os = "linux")]
fn restore_snapshot_file(
    input: &mut impl Read,
    expected: &SandboxWorkspaceSnapshotFile,
    created_directories: &mut BTreeSet<PathBuf>,
) -> Result<(), String> {
    use std::ffi::CString;
    use std::os::fd::{AsRawFd, FromRawFd};
    use std::os::unix::fs::MetadataExt;

    let target = workspace_root()?.join(expected.path.as_str());
    let parent = target
        .parent()
        .ok_or_else(|| "snapshot target has no parent".to_string())?;
    let parent = create_snapshot_directories(parent, created_directories)?;
    let name = CString::new(expected.path.rsplit('/').next().unwrap())
        .map_err(|_| "snapshot restore target is invalid".to_string())?;
    // SAFETY: the parent descriptor is held and every component was opened
    // without following links. O_EXCL also rejects an existing final node.
    let descriptor = unsafe {
        libc::openat(
            parent.as_raw_fd(),
            name.as_ptr(),
            libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_CLOEXEC | libc::O_NOFOLLOW,
            0o600,
        )
    };
    if descriptor < 0 {
        return Err(format!(
            "create snapshot restore target failed: {}",
            std::io::Error::last_os_error()
        ));
    }
    // SAFETY: openat returned a new, owned descriptor.
    let mut output = unsafe { File::from_raw_fd(descriptor) };
    let mode = if expected.executable { 0o755 } else { 0o644 };
    if unsafe { libc::fchmod(output.as_raw_fd(), mode) } != 0 {
        return Err(format!(
            "seal snapshot restore target failed: {}",
            std::io::Error::last_os_error()
        ));
    }
    let identity = workspace::context()?;
    if unsafe { libc::fchown(output.as_raw_fd(), identity.uid, identity.gid) } != 0 {
        return Err(format!(
            "assign snapshot restore ownership failed: {}",
            std::io::Error::last_os_error()
        ));
    }
    restore_snapshot_contents(input, &mut output, expected)?;
    output
        .sync_all()
        .map_err(|error| format!("sync snapshot restore target failed: {error}"))?;
    let metadata = output
        .metadata()
        .map_err(|error| format!("inspect snapshot restore target failed: {error}"))?;
    if !metadata.is_file()
        || metadata.uid() != identity.uid
        || metadata.gid() != identity.gid
        || metadata.nlink() != 1
        || metadata.size() != expected.size_bytes
        || (metadata.mode() & 0o111 != 0) != expected.executable
    {
        return Err("snapshot restore file integrity mismatch".to_string());
    }
    parent
        .sync_all()
        .map_err(|error| format!("sync snapshot restore directory failed: {error}"))
}

#[cfg(not(target_os = "linux"))]
fn restore_snapshot_file(
    _input: &mut impl Read,
    _expected: &SandboxWorkspaceSnapshotFile,
    _created_directories: &mut BTreeSet<PathBuf>,
) -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

#[cfg(target_os = "linux")]
fn create_snapshot_directories(
    target: &Path,
    created_directories: &mut BTreeSet<PathBuf>,
) -> Result<File, String> {
    use std::ffi::CString;
    use std::os::fd::{AsRawFd, FromRawFd};
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};

    let root = workspace_root()?;
    if !target.starts_with(root) {
        return Err("snapshot restore parent escaped its workspace".to_string());
    }
    let mut current = root.to_path_buf();
    let mut directory = File::options()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_CLOEXEC | libc::O_NOFOLLOW)
        .open(root)
        .map_err(|error| format!("open snapshot workspace failed: {error}"))?;
    for component in target
        .strip_prefix(root)
        .map_err(|_| "snapshot restore parent escaped its workspace".to_string())?
        .components()
    {
        let std::path::Component::Normal(component) = component else {
            return Err("snapshot restore parent is invalid".into());
        };
        current.push(component);
        let name = CString::new(component.as_bytes())
            .map_err(|_| "snapshot restore parent is invalid".to_string())?;
        let flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC | libc::O_NOFOLLOW;
        // SAFETY: name is a single validated component and directory is held open.
        let mut descriptor = unsafe { libc::openat(directory.as_raw_fd(), name.as_ptr(), flags) };
        let mut created = false;
        if descriptor < 0 && std::io::Error::last_os_error().kind() == std::io::ErrorKind::NotFound
        {
            // SAFETY: creation is relative to the same anchored parent.
            if unsafe { libc::mkdirat(directory.as_raw_fd(), name.as_ptr(), 0o755) } != 0 {
                return Err(format!(
                    "create snapshot restore parent failed: {}",
                    std::io::Error::last_os_error()
                ));
            }
            created = true;
            // SAFETY: the new directory is reopened without following a link.
            descriptor = unsafe { libc::openat(directory.as_raw_fd(), name.as_ptr(), flags) };
        }
        if descriptor < 0 {
            return Err("snapshot restore parent contains an unsupported node".into());
        }
        // SAFETY: openat returned a new, owned descriptor.
        let next = unsafe { File::from_raw_fd(descriptor) };
        if created {
            // SAFETY: permissions apply only to this newly created descriptor.
            if unsafe { libc::fchmod(next.as_raw_fd(), 0o755) } != 0 {
                return Err("protect snapshot restore parent failed".into());
            }
            created_directories.insert(current.clone());
        }
        let metadata = next
            .metadata()
            .map_err(|error| format!("inspect snapshot restore parent failed: {error}"))?;
        if !metadata.is_dir()
            || metadata.uid() != 0
            || metadata.gid() != 0
            || metadata.mode() & 0o7777 != 0o755
        {
            return Err("snapshot restore parent contains an unsupported node".into());
        }
        directory = next;
    }
    Ok(directory)
}

#[cfg(not(target_os = "linux"))]
fn create_snapshot_directories(
    _target: &Path,
    _created_directories: &mut BTreeSet<PathBuf>,
) -> Result<File, String> {
    Err("sandbox helper requires Linux".into())
}

#[cfg(target_os = "linux")]
fn restore_snapshot_symlink(
    link: &SandboxWorkspaceSnapshotSymlink,
    created_directories: &mut BTreeSet<PathBuf>,
) -> Result<(), String> {
    use std::ffi::CString;
    use std::os::fd::AsRawFd;

    let target_path = workspace_root()?.join(&link.path);
    let parent = create_snapshot_directories(
        target_path.parent().ok_or("snapshot link has no parent")?,
        created_directories,
    )?;
    let name = CString::new(link.path.rsplit('/').next().unwrap())
        .map_err(|_| "snapshot link path is invalid")?;
    let target =
        CString::new(link.target.as_str()).map_err(|_| "snapshot link target is invalid")?;
    let identity = workspace::context()?;
    // SAFETY: link data is not resolved; the destination is one component
    // beneath a held no-follow parent descriptor. Existing nodes are rejected.
    if unsafe { libc::symlinkat(target.as_ptr(), parent.as_raw_fd(), name.as_ptr()) } != 0 {
        return Err(format!(
            "create snapshot restore link failed: {}",
            std::io::Error::last_os_error()
        ));
    }
    // SAFETY: AT_SYMLINK_NOFOLLOW assigns the link itself, never its target.
    if unsafe {
        libc::fchownat(
            parent.as_raw_fd(),
            name.as_ptr(),
            identity.uid,
            identity.gid,
            libc::AT_SYMLINK_NOFOLLOW,
        )
    } != 0
    {
        return Err(format!(
            "assign snapshot restore link ownership failed: {}",
            std::io::Error::last_os_error()
        ));
    }
    parent
        .sync_all()
        .map_err(|error| format!("sync snapshot restore directory failed: {error}"))
}

#[cfg(not(target_os = "linux"))]
fn restore_snapshot_symlink(
    _link: &SandboxWorkspaceSnapshotSymlink,
    _created_directories: &mut BTreeSet<PathBuf>,
) -> Result<(), String> {
    Err("sandbox helper requires Linux".into())
}

#[cfg(target_os = "linux")]
fn seal_snapshot_directories(directories: &BTreeSet<PathBuf>) -> Result<(), String> {
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::MetadataExt;

    let identity = workspace::context()?;
    // Existing directories can contain protected inputs even when an ordinary
    // restored output shares their parent. Only seal directories we created.
    for path in directories.iter().rev() {
        let relative = path
            .strip_prefix(workspace_root()?)
            .map_err(|_| "snapshot restore parent escaped its workspace")?
            .to_str()
            .ok_or("snapshot restore parent is invalid")?;
        let directory = open_artifact_beneath(relative)?;
        let metadata = directory
            .metadata()
            .map_err(|error| format!("inspect snapshot restore parent failed: {error}"))?;
        if !metadata.is_dir()
            || metadata.file_type().is_symlink()
            || metadata.uid() != 0
            || metadata.gid() != 0
            || metadata.mode() & 0o7777 != 0o755
        {
            return Err("snapshot restore parent final ownership is invalid".to_string());
        }
        if unsafe { libc::fchown(directory.as_raw_fd(), identity.uid, identity.gid) } != 0 {
            return Err(format!(
                "assign snapshot restore parent ownership failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        let metadata = directory
            .metadata()
            .map_err(|error| format!("inspect snapshot restore parent failed: {error}"))?;
        if metadata.uid() != identity.uid
            || metadata.gid() != identity.gid
            || metadata.mode() & 0o7777 != 0o755
        {
            return Err("snapshot restore parent final ownership is invalid".to_string());
        }
        directory
            .sync_all()
            .map_err(|error| format!("sync snapshot restore parent failed: {error}"))?;
    }
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn seal_snapshot_directories(_directories: &BTreeSet<PathBuf>) -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

#[cfg(any(target_os = "linux", test))]
struct WorkspaceWatchState {
    instance_epoch: String,
    generation: u64,
    diagnostic: Option<String>,
}

#[cfg(any(target_os = "linux", test))]
impl WorkspaceWatchState {
    fn mark_change(&mut self) {
        if self.diagnostic.is_some() {
            return;
        }
        match self.generation.checked_add(1) {
            Some(generation) => self.generation = generation,
            None => self.mark_unknown("workspace generation counter overflow"),
        }
    }

    fn mark_unknown(&mut self, reason: impl Into<String>) {
        if self.diagnostic.is_none() {
            let reason = reason.into();
            eprintln!("workspace generation became unknown: {reason}; forceCollect=true");
            self.diagnostic = Some(reason);
        }
    }

    fn response(&self) -> SandboxWorkspaceGeneration {
        SandboxWorkspaceGeneration {
            schema: SANDBOX_WORKSPACE_GENERATION_SCHEMA.to_string(),
            generation: self.diagnostic.is_none().then(|| {
                centaeris_core::execution::ExecutionWorkspaceGenerationV1 {
                    instance_epoch: self.instance_epoch.clone(),
                    generation: self.generation,
                }
            }),
            diagnostic: self.diagnostic.clone(),
        }
    }
}

#[cfg(target_os = "linux")]
fn workspace_watch_loop(supervisor: Option<std::io::Stdin>) -> Result<(), String> {
    use std::os::fd::{AsRawFd, FromRawFd};

    if workspace::context()?.uid == 0 {
        return Err(ROOT_WORKLOAD_WATCH_DISABLED.into());
    }
    let descriptor = unsafe { libc::inotify_init1(libc::IN_NONBLOCK | libc::IN_CLOEXEC) };
    if descriptor < 0 {
        return Err(format!(
            "initialize workspace generation watcher failed: {}",
            std::io::Error::last_os_error()
        ));
    }
    let mut inotify = unsafe { File::from_raw_fd(descriptor) };
    let mut watches = BTreeMap::new();
    add_workspace_watches(inotify.as_raw_fd(), workspace_root()?, &mut watches)?;
    let root_watch = watches
        .iter()
        .find_map(|(watch, path)| (path == workspace_root().ok()?).then_some(*watch))
        .ok_or_else(|| "workspace root watcher is missing".to_string())?;

    let epoch = fs::read_to_string("/proc/sys/kernel/random/uuid")
        .map_err(|error| format!("read workspace watcher epoch failed: {error}"))?;
    let epoch = epoch.trim();
    if epoch.len() != 36
        || epoch.bytes().enumerate().any(|(index, byte)| {
            if matches!(index, 8 | 13 | 18 | 23) {
                byte != b'-'
            } else {
                !byte.is_ascii_hexdigit() || byte.is_ascii_uppercase()
            }
        })
    {
        return Err("workspace watcher epoch is invalid".to_string());
    }
    let mut state = WorkspaceWatchState {
        instance_epoch: epoch.to_string(),
        generation: 0,
        diagnostic: None,
    };

    let socket = WorkspaceWatchSocket::bind()?;
    if supervisor.is_some() {
        let mut stdout = std::io::stdout().lock();
        stdout
            .write_all(crate::protocol::WORKSPACE_WATCH_READY_PREFIX)
            .and_then(|_| writeln!(stdout, "{}", state.instance_epoch))
            .and_then(|_| stdout.flush())
            .map_err(|error| format!("acknowledge workspace watcher startup failed: {error}"))?;
    }

    let mut watching = true;
    loop {
        let mut descriptors = [
            libc::pollfd {
                fd: if watching { inotify.as_raw_fd() } else { -1 },
                events: libc::POLLIN,
                revents: 0,
            },
            libc::pollfd {
                fd: socket.listener.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            },
            libc::pollfd {
                fd: supervisor.as_ref().map_or(-1, AsRawFd::as_raw_fd),
                events: libc::POLLIN,
                revents: 0,
            },
        ];
        let result = unsafe { libc::poll(descriptors.as_mut_ptr(), descriptors.len() as _, -1) };
        if result < 0 {
            let error = std::io::Error::last_os_error();
            if error.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            state.mark_unknown(format!("poll workspace watcher failed: {error}"));
            watching = false;
            continue;
        }
        // The pipe carries no requests. Its closure (even on supervisor crash)
        // revokes the watch before any queued query can receive a token.
        if descriptors[2].revents != 0 {
            return Ok(());
        }
        if descriptors[0].revents & (libc::POLLERR | libc::POLLHUP | libc::POLLNVAL) != 0 {
            state.mark_unknown("workspace watcher descriptor failed");
            watching = false;
        } else if descriptors[0].revents & libc::POLLIN != 0 {
            drain_workspace_events(&mut inotify, root_watch, &mut watches, &mut state);
        }
        if descriptors[1].revents & libc::POLLIN == 0 {
            continue;
        }
        loop {
            let (mut stream, _) = match socket.listener.accept() {
                Ok(stream) => stream,
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => break,
                Err(error) => {
                    state
                        .mark_unknown(format!("accept workspace generation query failed: {error}"));
                    break;
                }
            };
            if watching {
                drain_workspace_events(&mut inotify, root_watch, &mut watches, &mut state);
            }
            let response = serde_json::to_vec(&state.response())
                .map_err(|error| format!("encode workspace generation failed: {error}"))?;
            if let Err(error) = stream.write_all(response.as_slice()) {
                eprintln!("write workspace generation response failed: {error}");
            }
        }
    }
}

#[cfg(target_os = "linux")]
struct WorkspaceWatchSocket {
    listener: std::os::unix::net::UnixListener,
    _lease: File,
}

#[cfg(target_os = "linux")]
impl WorkspaceWatchSocket {
    fn bind() -> Result<Self, String> {
        use std::os::fd::AsRawFd;
        use std::os::unix::fs::{FileTypeExt, OpenOptionsExt, PermissionsExt};
        use std::os::unix::net::{UnixListener, UnixStream};

        let lease = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(Path::new(STATE_ROOT).join("workspace-generation.lock"))
            .map_err(|error| format!("open workspace watcher lease failed: {error}"))?;
        // SAFETY: this protected file descriptor remains open for the socket's lifetime.
        if unsafe { libc::flock(lease.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
            return Err("workspace watcher lease unavailable".into());
        }
        match fs::symlink_metadata(WORKSPACE_GENERATION_SOCKET) {
            Ok(metadata) if metadata.file_type().is_socket() => {
                // Never unlink a live socket, including one from a prior helper
                // that predates the lease.
                match UnixStream::connect(WORKSPACE_GENERATION_SOCKET) {
                    Err(error) if error.kind() == std::io::ErrorKind::ConnectionRefused => {
                        fs::remove_file(WORKSPACE_GENERATION_SOCKET).map_err(|error| {
                            format!("remove stale workspace watcher socket failed: {error}")
                        })?;
                    }
                    _ => {
                        return Err(
                            "existing workspace watcher socket is active or inaccessible".into(),
                        )
                    }
                }
            }
            Ok(_) => return Err("workspace watcher socket path is occupied".into()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(format!("inspect workspace watcher socket failed: {error}")),
        }

        let listener = UnixListener::bind(WORKSPACE_GENERATION_SOCKET)
            .map_err(|error| format!("bind workspace generation socket failed: {error}"))?;
        let socket = Self {
            listener,
            _lease: lease,
        };
        fs::set_permissions(
            WORKSPACE_GENERATION_SOCKET,
            fs::Permissions::from_mode(0o600),
        )
        .map_err(|error| format!("protect workspace generation socket failed: {error}"))?;
        socket
            .listener
            .set_nonblocking(true)
            .map_err(|error| format!("configure workspace generation socket failed: {error}"))?;
        Ok(socket)
    }
}

#[cfg(target_os = "linux")]
impl Drop for WorkspaceWatchSocket {
    fn drop(&mut self) {
        let _ = fs::remove_file(WORKSPACE_GENERATION_SOCKET);
    }
}

#[cfg(not(target_os = "linux"))]
fn workspace_watch_loop(_supervisor: Option<std::io::Stdin>) -> Result<(), String> {
    Err("workspace generation watcher requires Linux".to_string())
}

#[cfg(target_os = "linux")]
fn add_workspace_watches(
    descriptor: i32,
    directory: &Path,
    watches: &mut BTreeMap<i32, PathBuf>,
) -> Result<(), String> {
    use std::ffi::CString;
    use std::os::unix::ffi::OsStrExt;

    let path = CString::new(directory.as_os_str().as_bytes())
        .map_err(|_| "workspace watcher path contains NUL".to_string())?;
    let mask = libc::IN_ATTRIB
        | libc::IN_CLOSE_WRITE
        | libc::IN_CREATE
        | libc::IN_DELETE
        | libc::IN_DELETE_SELF
        | libc::IN_MODIFY
        | libc::IN_MOVE_SELF
        | libc::IN_MOVED_FROM
        | libc::IN_MOVED_TO
        | libc::IN_UNMOUNT
        | libc::IN_ONLYDIR
        | libc::IN_DONT_FOLLOW;
    let watch = unsafe { libc::inotify_add_watch(descriptor, path.as_ptr(), mask) };
    if watch < 0 {
        let error = std::io::Error::last_os_error();
        // The parent watch already records a vanished descendant's change.
        // A missing root still fails the root-watch check during startup.
        if error.kind() == std::io::ErrorKind::NotFound {
            return Ok(());
        }
        return Err(format!("watch workspace directory failed: {error}"));
    }
    watches.insert(watch, directory.to_path_buf());
    let entries = match fs::read_dir(directory) {
        Ok(entries) => entries,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(format!("scan workspace watcher directory failed: {error}")),
    };
    for entry in entries {
        let entry =
            entry.map_err(|error| format!("scan workspace watcher entry failed: {error}"))?;
        let metadata = match fs::symlink_metadata(entry.path()) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => {
                return Err(format!("inspect workspace watcher entry failed: {error}"));
            }
        };
        if metadata.is_dir() && !metadata.file_type().is_symlink() {
            add_workspace_watches(descriptor, entry.path().as_path(), watches)?;
        }
    }
    Ok(())
}

#[cfg(target_os = "linux")]
fn drain_workspace_events(
    inotify: &mut File,
    root_watch: i32,
    watches: &mut BTreeMap<i32, PathBuf>,
    state: &mut WorkspaceWatchState,
) {
    use std::ffi::OsStr;
    use std::os::fd::AsRawFd;
    use std::os::unix::ffi::OsStrExt;

    let mut buffer = [0_u8; 64 * 1024];
    loop {
        let count = match inotify.read(&mut buffer) {
            Ok(0) => return,
            Ok(count) => count,
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => return,
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(error) => {
                state.mark_unknown(format!("read workspace watcher failed: {error}"));
                return;
            }
        };
        let mut offset = 0;
        while offset < count {
            let header_size = std::mem::size_of::<libc::inotify_event>();
            if count - offset < header_size {
                state.mark_unknown("workspace watcher returned a truncated event");
                return;
            }
            let event = unsafe {
                std::ptr::read_unaligned(buffer.as_ptr().add(offset).cast::<libc::inotify_event>())
            };
            let record_size = match header_size.checked_add(event.len as usize) {
                Some(size) if size <= count - offset => size,
                _ => {
                    state.mark_unknown("workspace watcher returned an invalid event");
                    return;
                }
            };
            state.mark_change();
            if event.mask & libc::IN_Q_OVERFLOW != 0 {
                state.mark_unknown("workspace watcher queue overflow");
            }
            if event.wd == root_watch
                && event.mask
                    & (libc::IN_DELETE_SELF
                        | libc::IN_MOVE_SELF
                        | libc::IN_UNMOUNT
                        | libc::IN_IGNORED)
                    != 0
            {
                state.mark_unknown("workspace root watcher was replaced or removed");
            }
            let base = watches.get(&event.wd).cloned();
            if event.mask & libc::IN_IGNORED != 0 {
                watches.remove(&event.wd);
            }
            if event.mask & libc::IN_ISDIR != 0
                && event.mask & (libc::IN_CREATE | libc::IN_MOVED_TO) != 0
            {
                let name = &buffer[offset + header_size..offset + record_size];
                let name = &name[..name
                    .iter()
                    .position(|byte| *byte == 0)
                    .unwrap_or(name.len())];
                match base.filter(|_| !name.is_empty()) {
                    Some(base) => {
                        let path = base.join(OsStr::from_bytes(name));
                        if let Err(error) =
                            add_workspace_watches(inotify.as_raw_fd(), path.as_path(), watches)
                        {
                            state.mark_unknown(error);
                        }
                    }
                    None => {
                        state.mark_unknown("workspace watcher could not bind a new directory event")
                    }
                }
            }
            offset += record_size;
        }
    }
}

#[cfg(target_os = "linux")]
const ROOT_WORKLOAD_WATCH_DISABLED: &str =
    "workspace generation watcher disabled for root workloads";

#[cfg(target_os = "linux")]
fn query_workspace_generation() -> Result<SandboxWorkspaceGeneration, String> {
    if workspace::context()?.uid == 0 {
        return Ok(unknown_workspace_generation(
            ROOT_WORKLOAD_WATCH_DISABLED.into(),
        ));
    }
    let expected_epoch = match std::env::var(crate::protocol::WORKSPACE_WATCH_EXPECTED_EPOCH) {
        Ok(epoch) if epoch.is_empty() => {
            return Ok(unknown_workspace_generation(
                "workspace generation watcher is unavailable or unowned".into(),
            ));
        }
        Ok(epoch) => Some(epoch),
        Err(std::env::VarError::NotPresent) => None,
        Err(_) => return Err("workspace generation watcher epoch is invalid".into()),
    };
    query_workspace_generation_when_quiescent(
        || {
            let processes = agent_process_ids()
                .map_err(|error| format!("verify workspace quiescence failed: {error}"))?;
            if processes.is_empty() {
                Ok(())
            } else {
                Err("workspace has active agent processes; collect must quiesce them".to_string())
            }
        },
        || {
            read_workspace_generation(
                Path::new(WORKSPACE_GENERATION_SOCKET),
                expected_epoch.as_deref(),
            )
        },
    )
}

#[cfg(any(target_os = "linux", test))]
fn query_workspace_generation_when_quiescent(
    mut require_quiescent: impl FnMut() -> Result<(), String>,
    read_generation: impl FnOnce() -> Result<SandboxWorkspaceGeneration, String>,
) -> Result<SandboxWorkspaceGeneration, String> {
    // inotify does not observe writes through a live MAP_SHARED mapping.
    // A user process must finish (and close its writable files) before its
    // generation can justify reusing a snapshot. Unknown remains query-local.
    if let Err(reason) = require_quiescent() {
        return Ok(unknown_workspace_generation(reason));
    }
    let generation = read_generation()?;
    if let Err(reason) = require_quiescent() {
        return Ok(unknown_workspace_generation(reason));
    }
    Ok(generation)
}

#[cfg(any(target_os = "linux", test))]
fn unknown_workspace_generation(reason: String) -> SandboxWorkspaceGeneration {
    SandboxWorkspaceGeneration {
        schema: SANDBOX_WORKSPACE_GENERATION_SCHEMA.to_string(),
        generation: None,
        diagnostic: Some(reason),
    }
}

#[cfg(target_os = "linux")]
fn read_workspace_generation(
    socket: &Path,
    expected_epoch: Option<&str>,
) -> Result<SandboxWorkspaceGeneration, String> {
    use std::io::ErrorKind;
    use std::os::unix::net::UnixStream;

    let stream = match UnixStream::connect(socket) {
        Ok(stream) => stream,
        Err(error) => {
            let reason = format!("connect workspace generation watcher failed: {error}");
            return match error.kind() {
                ErrorKind::NotFound | ErrorKind::ConnectionRefused => {
                    Ok(unknown_workspace_generation(reason))
                }
                _ => Err(reason),
            };
        }
    };
    stream
        .set_read_timeout(Some(std::time::Duration::from_secs(2)))
        .map_err(|error| format!("configure workspace generation query failed: {error}"))?;
    let mut bytes = Vec::new();
    if let Err(error) = stream
        .take(MAX_JSON_BYTES as u64 + 1)
        .read_to_end(&mut bytes)
    {
        let reason = format!("read workspace generation failed: {error}");
        return match error.kind() {
            ErrorKind::TimedOut | ErrorKind::WouldBlock | ErrorKind::ConnectionReset => {
                Ok(unknown_workspace_generation(reason))
            }
            _ => Err(reason),
        };
    }
    if bytes.is_empty() {
        return Ok(unknown_workspace_generation(
            "workspace generation watcher closed without a response".into(),
        ));
    }
    if bytes.len() > MAX_JSON_BYTES {
        return Err("workspace generation exceeds its bounded size".to_string());
    }
    let response: SandboxWorkspaceGeneration = serde_json::from_slice(bytes.as_slice())
        .map_err(|error| format!("decode workspace generation failed: {error}"))?;
    response.validate()?;
    Ok(confirm_workspace_watcher(response, expected_epoch))
}

#[cfg(target_os = "linux")]
fn confirm_workspace_watcher(
    response: SandboxWorkspaceGeneration,
    expected_epoch: Option<&str>,
) -> SandboxWorkspaceGeneration {
    if let (Some(expected), Some(actual)) = (expected_epoch, &response.generation) {
        if expected != actual.instance_epoch {
            return unknown_workspace_generation(
                "workspace generation watcher epoch does not match the supervisor".into(),
            );
        }
    }
    response
}

#[cfg(not(target_os = "linux"))]
fn query_workspace_generation() -> Result<SandboxWorkspaceGeneration, String> {
    Err("workspace generation watcher requires Linux".to_string())
}

#[cfg(target_os = "linux")]
fn quiesce_agent_processes() -> Result<(), String> {
    signal_agent_processes(libc::SIGTERM)?;
    if wait_for_agent_processes(1_000)? {
        return Ok(());
    }
    signal_agent_processes(libc::SIGKILL)?;
    if wait_for_agent_processes(1_000)? {
        Ok(())
    } else {
        Err("sandbox user processes did not quiesce".to_string())
    }
}

#[cfg(not(target_os = "linux"))]
fn quiesce_agent_processes() -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

#[cfg(target_os = "linux")]
fn signal_agent_processes(signal: i32) -> Result<(), String> {
    for pid in agent_process_ids()? {
        if unsafe { libc::kill(pid, signal) } != 0
            && std::io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH)
        {
            return Err(format!(
                "signal sandbox user process failed: {}",
                std::io::Error::last_os_error()
            ));
        }
    }
    Ok(())
}

#[cfg(target_os = "linux")]
fn wait_for_agent_processes(timeout_ms: u64) -> Result<bool, String> {
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(timeout_ms);
    loop {
        if agent_process_ids()?.is_empty() {
            return Ok(true);
        }
        if std::time::Instant::now() >= deadline {
            return Ok(false);
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
}

#[cfg(target_os = "linux")]
fn agent_process_ids() -> Result<Vec<i32>, String> {
    let uid = workspace::context()?.uid;
    let mut result = Vec::new();
    for entry in fs::read_dir("/proc").map_err(|error| format!("read /proc failed: {error}"))? {
        let entry = entry.map_err(|error| format!("read /proc entry failed: {error}"))?;
        let Some(name) = entry.file_name().to_str().map(str::to_string) else {
            continue;
        };
        let Ok(pid) = name.parse::<i32>() else {
            continue;
        };
        let status = match fs::read_to_string(entry.path().join("status")) {
            Ok(value) => value,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => return Err(format!("read sandbox process status failed: {error}")),
        };
        if is_other_agent_process(pid, std::process::id() as i32, status.as_str(), uid) {
            result.push(pid);
        }
    }
    Ok(result)
}

#[cfg(not(target_os = "linux"))]
fn agent_process_ids() -> Result<Vec<i32>, String> {
    Err("agent process state requires Linux".to_string())
}

#[cfg(any(target_os = "linux", test))]
fn is_other_agent_process(pid: i32, current_pid: i32, status: &str, uid: u32) -> bool {
    pid > 1 && pid != current_pid && is_agent_process_status(status, uid)
}

#[cfg(any(target_os = "linux", test))]
fn is_agent_process_status(status: &str, uid: u32) -> bool {
    let is_agent = status
        .lines()
        .find_map(|line| line.strip_prefix("Uid:"))
        .and_then(|line| line.split_whitespace().next())
        .and_then(|value| value.parse::<u32>().ok())
        == Some(uid);
    let is_zombie = status
        .lines()
        .find_map(|line| line.strip_prefix("State:"))
        .and_then(|line| line.split_whitespace().next())
        == Some("Z");
    is_agent && !is_zombie
}

#[cfg(target_os = "linux")]
fn require_agent() -> Result<(), String> {
    if unsafe { libc::geteuid() } != workspace::context()?.uid {
        return Err("sandbox quiesce helper requires agent identity".to_string());
    }
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn require_agent() -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

fn read_json<T: DeserializeOwned>(max_bytes: usize) -> Result<T, String> {
    let bytes = read_stdin(max_bytes)?;
    serde_json::from_slice(bytes.as_slice())
        .map_err(|error| format!("decode sandbox helper request failed: {error}"))
}

fn read_stdin(max_bytes: usize) -> Result<Vec<u8>, String> {
    let mut bytes = Vec::new();
    std::io::stdin()
        .take(max_bytes as u64 + 1)
        .read_to_end(&mut bytes)
        .map_err(|error| format!("read sandbox helper request failed: {error}"))?;
    if bytes.len() > max_bytes {
        return Err("sandbox helper request exceeds its bounded size".to_string());
    }
    Ok(bytes)
}

fn read_frame_metadata<T: DeserializeOwned>(source: &mut impl Read) -> Result<T, String> {
    let mut length = [0; 4];
    source
        .read_exact(&mut length)
        .map_err(|_| "sandbox helper frame is truncated")?;
    let metadata_len = u32::from_be_bytes(length) as usize;
    if metadata_len == 0 || metadata_len > MAX_JSON_BYTES {
        return Err("sandbox helper frame metadata is invalid".to_string());
    }
    let mut metadata = vec![0; metadata_len];
    source
        .read_exact(&mut metadata)
        .map_err(|_| "sandbox helper frame metadata is invalid")?;
    serde_json::from_slice(&metadata)
        .map_err(|error| format!("decode sandbox helper frame failed: {error}"))
}

fn load_inventory() -> Result<SandboxInputInventory, String> {
    let bytes = match fs::read(INPUT_INVENTORY_PATH) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Ok(SandboxInputInventory::default())
        }
        Err(error) => return Err(format!("read sandbox input inventory failed: {error}")),
    };
    if bytes.len() > MAX_JSON_BYTES {
        return Err("sandbox input inventory exceeds its bounded size".to_string());
    }
    let inventory = serde_json::from_slice::<SandboxInputInventory>(bytes.as_slice())
        .map_err(|error| format!("decode sandbox input inventory failed: {error}"))?;
    validate_inventory(&inventory)?;
    Ok(inventory)
}

fn save_inventory(inventory: &SandboxInputInventory) -> Result<(), String> {
    validate_inventory(inventory)?;
    let bytes = serde_json::to_vec(inventory)
        .map_err(|error| format!("encode sandbox input inventory failed: {error}"))?;
    let temporary = Path::new(STATE_ROOT).join(format!(".inputs-{}.tmp", std::process::id()));
    let mut file = File::options()
        .write(true)
        .create_new(true)
        .open(temporary.as_path())
        .map_err(|error| format!("create sandbox input inventory failed: {error}"))?;
    let result = (|| {
        file.write_all(bytes.as_slice())
            .map_err(|error| format!("write sandbox input inventory failed: {error}"))?;
        file.sync_all()
            .map_err(|error| format!("sync sandbox input inventory failed: {error}"))?;
        fs::rename(temporary.as_path(), INPUT_INVENTORY_PATH)
            .map_err(|error| format!("install sandbox input inventory failed: {error}"))?;
        File::open(STATE_ROOT)
            .and_then(|directory| directory.sync_all())
            .map_err(|error| format!("sync sandbox input inventory directory failed: {error}"))
    })();
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result
}

fn validate_inventory(inventory: &SandboxInputInventory) -> Result<(), String> {
    if inventory.schema != SANDBOX_INPUT_INVENTORY_SCHEMA {
        return Err("sandbox input inventory schema mismatch".to_string());
    }
    let mut refs = HashSet::new();
    let mut paths = HashSet::new();
    let mut previous = None;
    for input in &inventory.inputs {
        validate_materialized_input(input)?;
        if previous.is_some_and(|value: &str| value >= input.input_ref.as_str())
            || !refs.insert(input.input_ref.as_str())
            || !paths.insert(input.virtual_path.as_str())
        {
            return Err("sandbox input inventory is not sorted and unique".to_string());
        }
        previous = Some(input.input_ref.as_str());
    }
    Ok(())
}

fn validate_materialized_input(input: &SandboxMaterializedInput) -> Result<(), String> {
    if input.input_ref.trim().is_empty()
        || input.input_ref.len() > 160
        || input.source_version.trim().is_empty()
        || input.size_bytes > MAX_EXECUTION_INPUT_BYTES
        || input.sha256.len() != 71
        || !input.sha256.starts_with("sha256:")
        || !input.sha256[7..]
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
    {
        return Err("sandbox materialized input metadata is invalid".to_string());
    }
    normalized_data_path(input.virtual_path.as_str())?;
    Ok(())
}

fn normalized_data_path(path: &str) -> Result<String, String> {
    workspace::context()?.relative_path(path)
}

fn data_target(path: &str) -> Result<PathBuf, String> {
    let relative = normalized_data_path(path)?;
    if relative == "." {
        return Err("sandbox input cannot target its workspace root".to_string());
    }
    Ok(workspace_root()?.join(relative))
}

#[cfg(unix)]
fn require_root() -> Result<(), String> {
    if unsafe { libc::geteuid() } != 0 {
        return Err("sandbox input helper requires root".to_string());
    }
    Ok(())
}

#[cfg(not(unix))]
fn require_root() -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

#[cfg(unix)]
fn secure_roots() -> Result<(), String> {
    use std::os::unix::fs::MetadataExt;

    let data = fs::symlink_metadata(workspace_root()?)
        .map_err(|error| format!("inspect workspace failed: {error}"))?;
    let state = fs::symlink_metadata(STATE_ROOT)
        .map_err(|error| format!("inspect sandbox state root failed: {error}"))?;
    if !valid_workspace_root(&data, workspace::context()?.uid)
        || !state.is_dir()
        || state.file_type().is_symlink()
        || state.uid() != 0
        || state.mode() & 0o7777 != 0o700
    {
        return Err("sandbox data or state root permissions are invalid".to_string());
    }
    Ok(())
}

#[cfg(unix)]
fn valid_workspace_root(data: &fs::Metadata, uid: u32) -> bool {
    use std::os::unix::fs::MetadataExt;
    data.is_dir()
        && !data.file_type().is_symlink()
        && (data.uid() == 0 || data.uid() == uid)
        && (data.mode() & 0o002 == 0 || data.mode() & 0o1000 != 0)
}

#[cfg(not(unix))]
fn secure_roots() -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

#[cfg(unix)]
fn install_protected_input(
    target: &Path,
    input: &SandboxMaterializedInput,
    source: &mut impl Read,
) -> Result<(), String> {
    use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};

    let parent = target
        .parent()
        .ok_or_else(|| "sandbox input target has no parent".to_string())?;
    create_symlink_free_directories(workspace_root()?, parent)?;
    // A lost reply can leave a sealed original before inventory publication.
    // Replay still verifies both the existing file and the entire wire payload.
    if inspect_protected_input(target, input)? {
        return copy_verified_input(source, &mut std::io::sink(), input);
    }
    let staging = parent.join(format!(".centaeris-input-{}.tmp", std::process::id()));
    let mut file = File::options()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(staging.as_path())
        .map_err(|error| format!("create sandbox input failed: {error}"))?;
    let result = (|| {
        file.set_permissions(fs::Permissions::from_mode(0o600))
            .map_err(|error| format!("protect sandbox input staging failed: {error}"))?;
        copy_verified_input(source, &mut file, input)?;
        file.set_permissions(fs::Permissions::from_mode(0o444))
            .map_err(|error| format!("seal sandbox input failed: {error}"))?;
        file.sync_all()
            .map_err(|error| format!("sync sandbox input failed: {error}"))?;
        rename_noreplace(staging.as_path(), target)?;
        File::open(parent)
            .and_then(|directory| directory.sync_all())
            .map_err(|error| format!("sync sandbox input directory failed: {error}"))
    })();
    if result.is_err() {
        let _ = fs::remove_file(staging);
    }
    result
}

#[cfg(not(unix))]
fn install_protected_input(
    _target: &Path,
    _input: &SandboxMaterializedInput,
    _source: &mut impl Read,
) -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

fn copy_verified_input(
    source: &mut impl Read,
    target: &mut impl Write,
    input: &SandboxMaterializedInput,
) -> Result<(), String> {
    let mut digest = Sha256::new();
    let mut remaining = input.size_bytes;
    let mut buffer = [0_u8; 64 * 1024];
    while remaining != 0 {
        let chunk = remaining.min(buffer.len() as u64) as usize;
        let bytes = &mut buffer[..chunk];
        source
            .read_exact(bytes)
            .map_err(|_| "materialized input integrity mismatch")?;
        target
            .write_all(bytes)
            .map_err(|error| format!("write sandbox input failed: {error}"))?;
        digest.update(bytes);
        remaining -= chunk as u64;
    }
    match source.read_exact(&mut buffer[..1]) {
        Err(error) if error.kind() == std::io::ErrorKind::UnexpectedEof => {}
        _ => return Err("materialized input integrity mismatch".into()),
    }
    if format!("sha256:{:x}", digest.finalize()) != input.sha256 {
        return Err("materialized input integrity mismatch".into());
    }
    Ok(())
}

#[cfg(unix)]
fn create_symlink_free_directories(root: &Path, target: &Path) -> Result<(), String> {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};

    if !target.starts_with(root) {
        return Err("sandbox input parent escaped its workspace".to_string());
    }
    let mut current = root.to_path_buf();
    for component in target
        .strip_prefix(root)
        .map_err(|_| "sandbox input parent escaped its workspace".to_string())?
        .components()
    {
        current.push(component);
        match fs::symlink_metadata(current.as_path()) {
            Ok(metadata)
                if metadata.is_dir()
                    && !metadata.file_type().is_symlink()
                    && metadata.uid() == 0
                    && metadata.gid() == 0
                    && metadata.mode() & 0o7777 == 0o755 => {}
            Ok(_) => return Err("sandbox input parent contains an unsupported node".to_string()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                fs::create_dir(current.as_path())
                    .map_err(|error| format!("create sandbox input parent failed: {error}"))?;
                fs::set_permissions(current.as_path(), fs::Permissions::from_mode(0o755))
                    .map_err(|error| format!("protect sandbox input parent failed: {error}"))?;
                let metadata = fs::symlink_metadata(current.as_path())
                    .map_err(|error| format!("inspect sandbox input parent failed: {error}"))?;
                if metadata.uid() != 0 || metadata.gid() != 0 {
                    return Err("sandbox input parent ownership is invalid".to_string());
                }
            }
            Err(error) => return Err(format!("inspect sandbox input parent failed: {error}")),
        }
    }
    Ok(())
}

#[cfg(target_os = "linux")]
fn rename_noreplace(source: &Path, target: &Path) -> Result<(), String> {
    use std::ffi::CString;
    use std::os::unix::ffi::OsStrExt;

    let source = CString::new(source.as_os_str().as_bytes())
        .map_err(|_| "sandbox input path contains NUL".to_string())?;
    let target = CString::new(target.as_os_str().as_bytes())
        .map_err(|_| "sandbox input path contains NUL".to_string())?;
    if unsafe {
        // musl does not expose a renameat2 wrapper. Invoke the same Linux
        // operation directly so installation keeps atomic no-replace semantics.
        libc::syscall(
            libc::SYS_renameat2,
            libc::AT_FDCWD,
            source.as_ptr(),
            libc::AT_FDCWD,
            target.as_ptr(),
            libc::RENAME_NOREPLACE,
        )
    } == 0
    {
        Ok(())
    } else {
        Err(format!(
            "install sandbox input failed: {}",
            std::io::Error::last_os_error()
        ))
    }
}

#[cfg(all(unix, not(target_os = "linux")))]
fn rename_noreplace(_source: &Path, _target: &Path) -> Result<(), String> {
    Err("sandbox helper requires Linux renameat2".to_string())
}

#[cfg(unix)]
fn install_tombstone(target: &Path) -> Result<(), String> {
    use std::os::unix::fs::PermissionsExt;

    let parent = target
        .parent()
        .ok_or_else(|| "sandbox input target has no parent".to_string())?;
    let staging = parent.join(format!(".centaeris-revoked-{}.tmp", std::process::id()));
    let file = File::options()
        .write(true)
        .create_new(true)
        .open(staging.as_path())
        .map_err(|error| format!("create sandbox input tombstone failed: {error}"))?;
    file.sync_all()
        .map_err(|error| format!("sync sandbox input tombstone failed: {error}"))?;
    fs::set_permissions(staging.as_path(), fs::Permissions::from_mode(0o000))
        .map_err(|error| format!("seal sandbox input tombstone failed: {error}"))?;
    fs::rename(staging.as_path(), target)
        .map_err(|error| format!("install sandbox input tombstone failed: {error}"))?;
    File::open(parent)
        .and_then(|directory| directory.sync_all())
        .map_err(|error| format!("sync sandbox input directory failed: {error}"))
}

#[cfg(not(unix))]
fn install_tombstone(_target: &Path) -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

#[cfg(target_os = "linux")]
fn stream_artifact(
    relative_path: &str,
    filename: String,
    max_bytes: u64,
    output: &mut impl Write,
) -> Result<(), String> {
    use std::os::unix::fs::MetadataExt;

    let mut file = open_artifact_beneath(relative_path)?;
    let before = file
        .metadata()
        .map_err(|_| "artifact source is unavailable".to_string())?;
    if !before.is_file() || before.nlink() != 1 || before.uid() != 10_001 {
        return Err("artifact source is unsafe".to_string());
    }
    if before.size() > max_bytes {
        return Err("artifact is too large".to_string());
    }
    write_artifact_stream(&mut file, &before, filename, output)
}

#[cfg(target_os = "linux")]
fn write_artifact_stream(
    file: &mut File,
    before: &fs::Metadata,
    filename: String,
    output: &mut impl Write,
) -> Result<(), String> {
    let header = serde_json::to_vec(&SandboxArtifactStreamHeader {
        schema: SANDBOX_ARTIFACT_STREAM_SCHEMA.into(),
        filename,
        size_bytes: before.len(),
    })
    .map_err(|error| format!("encode artifact stream header failed: {error}"))?;
    if header.len() > SANDBOX_ARTIFACT_STREAM_HEADER_LIMIT {
        return Err("artifact stream header is too large".into());
    }
    output
        .write_all(&(header.len() as u32).to_be_bytes())
        .and_then(|_| output.write_all(&header))
        .map_err(|error| format!("write artifact stream header failed: {error}"))?;

    let mut digest = Sha256::new();
    let mut remaining = before.len();
    let mut buffer = [0_u8; 64 * 1024];
    while remaining > 0 {
        let wanted = remaining.min(buffer.len() as u64) as usize;
        file.read_exact(&mut buffer[..wanted]).map_err(|error| {
            if error.kind() == std::io::ErrorKind::UnexpectedEof {
                "artifact source changed".to_string()
            } else {
                format!("read artifact failed: {error}")
            }
        })?;
        output
            .write_all(&buffer[..wanted])
            .map_err(|error| format!("write artifact stream body failed: {error}"))?;
        digest.update(&buffer[..wanted]);
        remaining -= wanted as u64;
    }
    let extra = file
        .read(&mut buffer[..1])
        .map_err(|error| format!("read artifact failed: {error}"))?;
    let after = file
        .metadata()
        .map_err(|_| "artifact source changed".to_string())?;
    if extra != 0 || file_version(before) != file_version(&after) {
        return Err("artifact source changed".to_string());
    }
    output
        .write_all(&digest.finalize())
        .and_then(|_| output.flush())
        .map_err(|error| format!("write artifact stream digest failed: {error}"))
}

#[cfg(not(target_os = "linux"))]
fn stream_artifact(
    _relative_path: &str,
    _filename: String,
    _max_bytes: u64,
    _output: &mut impl Write,
) -> Result<(), String> {
    Err("sandbox helper requires Linux".to_string())
}

#[cfg(target_os = "linux")]
fn open_artifact_beneath(relative_path: &str) -> Result<File, String> {
    use std::ffi::CString;
    use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
    use std::os::unix::ffi::OsStrExt;

    let components = relative_path.split('/').collect::<Vec<_>>();
    if components.is_empty()
        || components
            .iter()
            .any(|component| component.is_empty() || matches!(*component, "." | ".."))
    {
        return Err("artifact source path is unsafe".to_string());
    }
    let root = CString::new(workspace_root()?.as_os_str().as_bytes())
        .map_err(|_| "artifact data root is invalid".to_string())?;
    let root_fd = unsafe {
        libc::open(
            root.as_ptr(),
            libc::O_PATH | libc::O_DIRECTORY | libc::O_CLOEXEC | libc::O_NOFOLLOW,
        )
    };
    if root_fd < 0 {
        return Err("artifact data root is unavailable".to_string());
    }
    let mut directory = unsafe { OwnedFd::from_raw_fd(root_fd) };
    for component in &components[..components.len() - 1] {
        let component =
            CString::new(*component).map_err(|_| "artifact source path is unsafe".to_string())?;
        let descriptor = unsafe {
            libc::openat(
                directory.as_raw_fd(),
                component.as_ptr(),
                libc::O_PATH | libc::O_DIRECTORY | libc::O_CLOEXEC | libc::O_NOFOLLOW,
            )
        };
        if descriptor < 0 {
            return Err("artifact source path is unsafe".to_string());
        }
        directory = unsafe { OwnedFd::from_raw_fd(descriptor) };
    }
    let filename = CString::new(components[components.len() - 1])
        .map_err(|_| "artifact source path is unsafe".to_string())?;
    let descriptor = unsafe {
        libc::openat(
            directory.as_raw_fd(),
            filename.as_ptr(),
            libc::O_RDONLY | libc::O_CLOEXEC | libc::O_NOFOLLOW,
        )
    };
    if descriptor < 0 {
        return Err("artifact source is unavailable or unsafe".to_string());
    }
    Ok(unsafe { File::from_raw_fd(descriptor) })
}

#[cfg(unix)]
fn file_version(metadata: &fs::Metadata) -> (u64, u64, u64, u64, i64, i64, i64, i64) {
    use std::os::unix::fs::MetadataExt;
    (
        metadata.dev(),
        metadata.ino(),
        metadata.nlink(),
        metadata.size(),
        metadata.mtime(),
        metadata.mtime_nsec(),
        metadata.ctime(),
        metadata.ctime_nsec(),
    )
}

#[cfg(test)]
mod tests {
    #[test]
    fn material_inventory_response_contains_only_its_requested_identities() {
        let original = SandboxMaterializedInput {
            input_ref: "requested".into(),
            virtual_path: "inputs/requested.zip".into(),
            size_bytes: 3,
            sha256: format!("sha256:{:x}", Sha256::digest(b"zip")),
            source_version: "1".into(),
            state: None,
        };
        let mut unrelated = original.clone();
        unrelated.input_ref = "unsettled-other".into();
        unrelated.virtual_path = "inputs/other.zip".into();
        let inventory = SandboxInputInventory {
            schema: SANDBOX_INPUT_INVENTORY_SCHEMA.into(),
            inputs: vec![original.clone(), unrelated],
        };
        let response =
            requested_input_inventory(inventory.clone(), &BTreeSet::from(["requested".into()]));
        assert_eq!(response.inputs, vec![original]);
        assert_eq!(
            inventory.inputs.len(),
            2,
            "the persistent inventory must retain the unrelated input"
        );
    }

    #[cfg(unix)]
    #[test]
    fn interrupted_protected_input_recovers_only_the_exact_original() {
        if std::env::var("CENTAERIS_INPUT_RECOVERY_FIXTURE").as_deref() == Ok("1") {
            use std::os::unix::fs::{MetadataExt, PermissionsExt};

            struct CheckPrivateStaging<'a> {
                target: &'a Path,
                bytes: &'a [u8],
            }

            impl Read for CheckPrivateStaging<'_> {
                fn read(&mut self, output: &mut [u8]) -> std::io::Result<usize> {
                    assert!(!self.target.exists());
                    let mut entries = fs::read_dir(self.target.parent().unwrap())?;
                    let metadata = entries.next().unwrap()?.metadata()?;
                    assert!(entries.next().is_none());
                    assert_eq!(metadata.uid(), 0);
                    assert_eq!(metadata.mode() & 0o7777, 0o600);
                    let chunk = output.len().min(3);
                    self.bytes.read(&mut output[..chunk])
                }
            }

            let root = workspace_root().unwrap();
            let target = root.join("inputs/original.zip");
            let bytes = b"original zip bytes".as_slice();
            let expected = SandboxMaterializedInput {
                input_ref: "original".into(),
                virtual_path: "inputs/original.zip".into(),
                size_bytes: bytes.len() as u64,
                sha256: format!("sha256:{:x}", Sha256::digest(bytes)),
                source_version: "1".into(),
                state: None,
            };
            for mut invalid in [
                &bytes[..bytes.len() - 1],
                b"original zip bytes!".as_slice(),
                b"changed! zip bytes".as_slice(),
            ] {
                assert!(install_protected_input(&target, &expected, &mut invalid).is_err());
                assert!(!target.exists());
                assert_eq!(fs::read_dir(target.parent().unwrap()).unwrap().count(), 0);
            }
            let metadata = serde_json::to_vec(&expected).unwrap();
            let prefix = (metadata.len() as u32).to_be_bytes();
            let mut frame =
                prefix
                    .as_slice()
                    .chain(metadata.as_slice())
                    .chain(CheckPrivateStaging {
                        target: &target,
                        bytes,
                    });
            let input = read_frame_metadata::<SandboxMaterializedInput>(&mut frame).unwrap();
            assert_eq!(input, expected);
            install_protected_input(&target, &input, &mut frame).unwrap();
            let installed = fs::metadata(&target).unwrap();
            assert_eq!(installed.uid(), 0);
            assert_eq!(installed.mode() & 0o7777, 0o444);
            // Replaying after installation but before inventory persistence must
            // preserve the sealed original rather than replace or reject it.
            let mut replay = bytes;
            install_protected_input(&target, &expected, &mut replay).unwrap();
            assert_eq!(installed.ino(), fs::metadata(&target).unwrap().ino());
            assert!(
                install_protected_input(&target, &expected, &mut &b"different bytes"[..]).is_err()
            );
            assert!(recover_protected_input(&target, &expected).unwrap());
            assert!(!recover_protected_input(&root.join("inputs/absent.zip"), &expected).unwrap());
            let mut changed = expected.clone();
            changed.sha256 = format!("sha256:{}", "0".repeat(64));
            assert!(recover_protected_input(&target, &changed).is_err());
            fs::set_permissions(&target, fs::Permissions::from_mode(0o4444)).unwrap();
            assert!(recover_protected_input(&target, &expected).is_err());
            return;
        }
        if unsafe { libc::geteuid() } != 0 {
            return; // The protected-input contract is exercised by the root helper.
        }
        let root = std::env::temp_dir().join(format!(
            "centaeris-input-recovery-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "agent::tests::interrupted_protected_input_recovers_only_the_exact_original",
                "--nocapture",
            ])
            .env("CENTAERIS_INPUT_RECOVERY_FIXTURE", "1")
            .env("CENTAERIS_WORKSPACE_ROOT", &root)
            .env("CENTAERIS_WORKSPACE_USER", "0:0")
            .output()
            .unwrap();
        fs::remove_dir_all(&root).unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stdout)
        );
    }

    use super::*;

    #[cfg(unix)]
    #[test]
    fn helper_accepts_an_existing_workspace_owned_by_its_profile_user() {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let root = std::env::temp_dir().join(format!(
            "centaeris-helper-root-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        fs::set_permissions(&root, fs::Permissions::from_mode(0o755)).unwrap();
        let metadata = fs::symlink_metadata(&root).unwrap();
        let accepted = valid_workspace_root(&metadata, metadata.uid());
        fs::remove_dir(&root).unwrap();
        assert!(
            accepted,
            "existing profile directory must not require replacing its permissions"
        );
    }

    #[test]
    fn helper_selected_workspace_child() {
        if std::env::var("CENTAERIS_HELPER_WORKSPACE_FIXTURE").as_deref() != Ok("1") {
            return;
        }
        assert_eq!(
            data_target("/project/inputs/a.txt").unwrap(),
            PathBuf::from("/project/inputs/a.txt")
        );
        assert!(data_target("/mnt/data/inputs/a.txt").is_err());
    }

    #[test]
    fn helper_input_paths_follow_the_host_selected_workspace() {
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "agent::tests::helper_selected_workspace_child",
                "--nocapture",
            ])
            .env("CENTAERIS_HELPER_WORKSPACE_FIXTURE", "1")
            .env("CENTAERIS_WORKSPACE_ROOT", "/project")
            .env("CENTAERIS_WORKSPACE_USER", "0:0")
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stdout)
        );
    }

    #[test]
    fn filesystem_helper_uses_request_workspace_and_rejects_escape() {
        let root = std::env::temp_dir().join(format!(
            "centaeris-environment-files-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        for name in ["ordinary", "custom"] {
            let workspace = root.join(name);
            let cwd = workspace.join("working-directory");
            fs::create_dir_all(&cwd).unwrap();
            fs::write(cwd.join("input.txt"), name.as_bytes()).unwrap();
            let request = ExecutionFileSystemRequest {
                operation_id: None,
                cwd,
                policy: centaeris_core::execution::ExecutionPolicy::workspace_write_no_network(
                    &workspace,
                ),
                model_path: "input.txt".into(),
                operation: ExecutionFileSystemOperation::ReadFile { max_bytes: 100 },
            };
            let wire = serde_json::to_value(&request).unwrap();
            let output = run_file_system_request(serde_json::from_value(wire).unwrap()).unwrap();
            let ExecutionFileSystemOutput::ReadFile(read) = output else {
                panic!("read expected")
            };
            assert_eq!(read.bytes, name.as_bytes());
            let mut parent = request.clone();
            parent.model_path = "../artifact.txt".into();
            parent.operation = ExecutionFileSystemOperation::WriteFile {
                content: b"output".to_vec(),
                observed_file_hash: None,
                create_only: true,
            };
            run_file_system_request(parent).unwrap();
            assert_eq!(fs::read(workspace.join("artifact.txt")).unwrap(), b"output");
            let mut outside = request.clone();
            outside.model_path = "../../outside.txt".into();
            outside.operation = ExecutionFileSystemOperation::WriteFile {
                content: b"outside".to_vec(),
                observed_file_hash: None,
                create_only: true,
            };
            assert!(run_file_system_request(
                serde_json::from_value(serde_json::to_value(outside).unwrap()).unwrap()
            )
            .is_err());
            assert!(!root.join("outside.txt").exists());
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn input_install_rename_never_replaces_an_existing_target() {
        let root = std::env::temp_dir().join(format!(
            "input-rename-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        let source = root.join("source");
        let target = root.join("target");
        fs::write(&source, b"new input").unwrap();
        fs::write(&target, b"existing input").unwrap();
        assert!(rename_noreplace(&source, &target).is_err());
        assert_eq!(fs::read(&source).unwrap(), b"new input");
        assert_eq!(fs::read(&target).unwrap(), b"existing input");
        fs::remove_file(&target).unwrap();
        rename_noreplace(&source, &target).unwrap();
        assert!(!source.exists());
        assert_eq!(fs::read(&target).unwrap(), b"new input");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn virtual_paths_stay_beneath_data_root() {
        assert_eq!(
            normalized_data_path("reports/a.txt").unwrap(),
            "reports/a.txt"
        );
        assert_eq!(
            normalized_data_path("/mnt/data/reports/a.txt").unwrap(),
            "reports/a.txt"
        );
        assert!(normalized_data_path("../secret").is_err());
        assert!(normalized_data_path("a\\b").is_err());
    }

    #[test]
    fn filesystem_router_rejects_unknown_uri_scheme() {
        let error = run_file_system_request(ExecutionFileSystemRequest {
            operation_id: None,
            cwd: PathBuf::from(WORKSPACE_DATA_ROOT),
            policy: centaeris_core::execution::ExecutionPolicy::workspace_write_no_network(
                WORKSPACE_DATA_ROOT,
            ),
            model_path: "banana://workspace/file.md".to_string(),
            operation: ExecutionFileSystemOperation::InspectMutationPath,
        })
        .expect_err("unknown URI scheme must loud-fail before workspace path handling");

        assert_eq!(error.kind, ExecutionFileSystemErrorKind::InvalidPath);
        assert_eq!(error.message, "filesystem URI scheme is unsupported");
    }

    #[test]
    fn read_root_system_catalog_mutations_rejected_before_dispatch() {
        for operation in [
            ExecutionFileSystemOperation::InspectMutationPath,
            ExecutionFileSystemOperation::WriteFile {
                content: vec![],
                observed_file_hash: None,
                create_only: true,
            },
            ExecutionFileSystemOperation::DeleteFile {
                expected_file_hash: format!("sha256:{}", "a".repeat(64)),
            },
        ] {
            let error = run_file_system_request(ExecutionFileSystemRequest {
                operation_id: None,
                cwd: PathBuf::from(WORKSPACE_DATA_ROOT),
                policy: centaeris_core::execution::ExecutionPolicy::workspace_write_no_network(
                    WORKSPACE_DATA_ROOT,
                ),
                model_path: SYSTEM_SKILL_ROOT.to_string(),
                operation,
            })
            .expect_err("catalog root must stay read-only");
            assert_eq!(error.kind, ExecutionFileSystemErrorKind::PermissionDenied);
            assert_eq!(error.message, "System Skill is read-only");
        }
    }

    #[test]
    fn read_root_projection_accepts_exact_catalog_root() {
        static NEXT_ROOT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let fixture = std::env::temp_dir().join(format!(
            "centaeris-readonly-catalog-{}-{}",
            std::process::id(),
            NEXT_ROOT.fetch_add(1, std::sync::atomic::Ordering::Relaxed),
        ));
        fs::create_dir(&fixture).expect("create owned projection fixture");
        let root = fixture.to_string_lossy();
        let result = validate_read_only_path(root.as_ref(), root.as_ref(), "System Skill");
        fs::remove_dir(&fixture).expect("remove owned empty fixture");
        result.expect("exact projection root must be a valid read target");
        for path in [
            "/opt/centaeris",
            "/opt/centaeris/system-skills/",
            "/opt/centaeris/system-skills/../private",
            "/opt/centaeris/system-skills//memory",
        ] {
            assert_eq!(
                validate_read_only_path(path, SYSTEM_SKILL_ROOT, "System Skill")
                    .unwrap_err()
                    .kind,
                ExecutionFileSystemErrorKind::InvalidPath
            );
        }
    }

    #[test]
    fn plugin_paths_require_the_read_only_projection_shape() {
        assert!(
            validate_read_only_path("/opt/centaeris/plugins/../secret", PLUGIN_ROOT, "Plugin",)
                .is_err()
        );
        assert!(validate_read_only_path(
            "/opt/centaeris/plugins/banana\\SKILL.md",
            PLUGIN_ROOT,
            "Plugin",
        )
        .is_err());
    }

    #[test]
    fn snapshot_restore_consumes_skipped_file_bytes_without_losing_alignment() {
        let file = SandboxWorkspaceSnapshotFile {
            path: "inputs/original.txt".into(),
            size_bytes: 3,
            sha256: format!("sha256:{:x}", Sha256::digest(b"one")),
            executable: false,
        };
        let mut stream = std::io::Cursor::new(b"onefollowing output");
        restore_snapshot_contents(&mut stream, &mut std::io::sink(), &file).unwrap();
        let mut remaining = Vec::new();
        stream.read_to_end(&mut remaining).unwrap();
        assert_eq!(remaining, b"following output");
        assert!(restore_snapshot_contents(&mut &b"on"[..], &mut std::io::sink(), &file).is_err());
        assert_eq!(
            restore_snapshot_contents(&mut &b"two"[..], &mut std::io::sink(), &file),
            Err("snapshot restore file integrity mismatch".into())
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn snapshot_restore_preserves_inputs_and_recovers_other_files() {
        use centaeris_core::execution::ExecutionInputState;
        use std::os::fd::AsRawFd;
        use std::os::unix::fs::{MetadataExt, PermissionsExt};

        if std::env::var("CENTAERIS_SNAPSHOT_RESTORE_FIXTURE").as_deref() == Ok("1") {
            let root = workspace_root().unwrap();
            fs::create_dir(root).unwrap();
            fs::set_permissions(root, fs::Permissions::from_mode(0o755)).unwrap();
            let directory = File::open(root).unwrap();
            // SAFETY: this is the test's newly created and opened workspace.
            assert_eq!(
                unsafe { libc::fchown(directory.as_raw_fd(), AGENT_UID, AGENT_GID) },
                0
            );
            let originals = [
                (
                    "branch",
                    "inputs/branch/original.txt",
                    b"branch original".as_slice(),
                ),
                ("exact", "inputs/exact.txt", b"current original".as_slice()),
                (
                    "revoked",
                    "inputs/revoked.txt",
                    b"revoked original".as_slice(),
                ),
            ];
            let inventory = SandboxInputInventory {
                schema: SANDBOX_INPUT_INVENTORY_SCHEMA.into(),
                inputs: originals
                    .iter()
                    .map(|(name, path, bytes)| {
                        let target = root.join(path);
                        let mut input = SandboxMaterializedInput {
                            input_ref: (*name).into(),
                            virtual_path: (*path).into(),
                            size_bytes: bytes.len() as u64,
                            sha256: format!("sha256:{:x}", Sha256::digest(bytes)),
                            source_version: "1".into(),
                            state: None,
                        };
                        let mut source = *bytes;
                        install_protected_input(&target, &input, &mut source).unwrap();
                        if *name == "revoked" {
                            install_tombstone(&target).unwrap();
                            input.state = Some(ExecutionInputState::AccessRevoked);
                        }
                        input
                    })
                    .collect(),
            };
            let before = originals.map(|(_, path, _)| fs::metadata(root.join(path)).unwrap());
            let frame = |files: &[(&str, &[u8], bool)]| {
                let manifest = SandboxWorkspaceSnapshotManifest {
                    schema: SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA.into(),
                    directories: vec![],
                    symlinks: vec![],
                    files: files
                        .iter()
                        .map(|(path, bytes, executable)| SandboxWorkspaceSnapshotFile {
                            path: (*path).into(),
                            size_bytes: bytes.len() as u64,
                            sha256: format!("sha256:{:x}", Sha256::digest(bytes)),
                            executable: *executable,
                        })
                        .collect(),
                };
                let metadata = canonical_snapshot_manifest_bytes(&manifest).unwrap();
                let mut frame = (metadata.len() as u32).to_be_bytes().to_vec();
                frame.extend_from_slice(&metadata);
                for (_, bytes, _) in files {
                    frame.extend_from_slice(bytes);
                }
                frame
            };
            let files: &[(&str, &[u8], bool)] = &[
                ("a-output.bin", b"\0first output\xff", false),
                ("inputs/branch", b"old ancestor content", false),
                ("inputs/exact.txt", b"current original", false),
                (
                    "inputs/ordinary.txt",
                    b"ordinary output under inputs",
                    false,
                ),
                ("inputs/revoked.txt", b"revoked original", false),
                ("reports/result.txt", b"report output", true),
                ("z-output.txt", b"last output after skipped bytes", false),
            ];
            restore_snapshot_frame(&mut std::io::Cursor::new(frame(files)), &inventory).unwrap();
            for index in [0, 3, 5, 6] {
                let (path, bytes, executable) = files[index];
                let target = root.join(path);
                assert_eq!(fs::read(&target).unwrap(), bytes, "restored {path}");
                let metadata = fs::metadata(target).unwrap();
                assert_eq!(metadata.uid(), AGENT_UID, "restored {path}");
                assert_eq!(metadata.gid(), AGENT_GID, "restored {path}");
                assert_eq!(metadata.mode() & 0o111 != 0, executable, "restored {path}");
            }
            // A stale version at the same protected path is still consumed and
            // checked; it does not replace current authority or revive a tombstone.
            restore_snapshot_frame(
                &mut std::io::Cursor::new(frame(&[
                    ("inputs/exact.txt", b"different older content", false),
                    ("inputs/revoked.txt", b"revoked original", false),
                ])),
                &inventory,
            )
            .unwrap();
            restore_snapshot_frame(
                &mut std::io::Cursor::new(frame(&[(
                    "inputs/exact.txt/child.txt",
                    b"old descendant content",
                    false,
                )])),
                &inventory,
            )
            .unwrap();
            for (index, (name, path, bytes)) in originals.iter().enumerate() {
                let target = root.join(path);
                let metadata = fs::metadata(&target).unwrap();
                assert_eq!(metadata.ino(), before[index].ino(), "protected {name}");
                assert_eq!(metadata.uid(), 0, "protected {name}");
                assert_eq!(metadata.gid(), 0, "protected {name}");
                assert_eq!(metadata.mode(), before[index].mode(), "protected {name}");
                let expected = if *name == "revoked" {
                    b"".as_slice()
                } else {
                    *bytes
                };
                assert_eq!(fs::read(target).unwrap(), expected, "protected {name}");
            }
            for parent in ["inputs", "inputs/branch"] {
                let metadata = fs::metadata(root.join(parent)).unwrap();
                assert_eq!(metadata.uid(), 0, "protected parent {parent}");
                assert_eq!(metadata.gid(), 0, "protected parent {parent}");
            }
            assert_eq!(fs::metadata(root.join("reports")).unwrap().uid(), AGENT_UID);
            let links = SandboxWorkspaceSnapshotManifest {
                schema: SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA.into(),
                files: vec![],
                directories: vec!["empty".into(), "links".into()],
                symlinks: [
                    ("inputs/exact.txt", "/etc/hostname"),
                    ("links/broken", "missing"),
                    ("links/cycle-a", "cycle-b"),
                    ("links/cycle-b", "cycle-a"),
                    ("links/external", "/etc/passwd"),
                ]
                .into_iter()
                .map(|(path, target)| SandboxWorkspaceSnapshotSymlink {
                    path: path.into(),
                    target: target.into(),
                })
                .collect(),
            };
            let metadata = canonical_snapshot_manifest_bytes(&links).unwrap();
            let mut metadata_frame = (metadata.len() as u32).to_be_bytes().to_vec();
            metadata_frame.extend_from_slice(&metadata);
            restore_snapshot_frame(&mut std::io::Cursor::new(metadata_frame), &inventory).unwrap();
            assert!(root.join("empty").is_dir());
            assert_eq!(
                fs::read(root.join("inputs/exact.txt")).unwrap(),
                b"current original"
            );
            for link in links.symlinks.iter().skip(1) {
                let path = root.join(&link.path);
                assert_eq!(fs::read_link(&path).unwrap(), PathBuf::from(&link.target));
                assert_eq!(fs::symlink_metadata(path).unwrap().uid(), AGENT_UID);
            }
            // Destination parents are opened component-by-component without
            // following an existing symlink, including for metadata-only nodes.
            let outside = root.parent().unwrap().join("outside");
            fs::create_dir(&outside).unwrap();
            std::os::unix::fs::symlink(&outside, root.join("escape-parent")).unwrap();
            let mut created = BTreeSet::new();
            let escaped = SandboxWorkspaceSnapshotFile {
                path: "escape-parent/output.txt".into(),
                size_bytes: 0,
                sha256: format!("sha256:{:x}", Sha256::digest(b"")),
                executable: false,
            };
            assert!(restore_snapshot_file(&mut &b""[..], &escaped, &mut created).is_err());
            assert!(
                create_snapshot_directories(&root.join("escape-parent/empty"), &mut created)
                    .is_err()
            );
            assert!(restore_snapshot_symlink(
                &SandboxWorkspaceSnapshotSymlink {
                    path: "escape-parent/link".into(),
                    target: "/etc/passwd".into(),
                },
                &mut created
            )
            .is_err());
            assert_eq!(fs::read_dir(&outside).unwrap().count(), 0);
            let repaired =
                collect_snapshot_manifest(&inventory, &mut SnapshotObservation::default()).unwrap();
            assert_eq!(
                repaired
                    .files
                    .iter()
                    .map(|file| file.path.as_str())
                    .collect::<Vec<_>>(),
                [
                    "a-output.bin",
                    "inputs/ordinary.txt",
                    "reports/result.txt",
                    "z-output.txt"
                ]
            );
            return;
        }
        // The production helper and this filesystem fixture both require root.
        // Non-root runs retain the portable stream-integrity regression above.
        if unsafe { libc::geteuid() } != 0 {
            return;
        }
        let parent = std::env::temp_dir().join(format!(
            "centaeris-snapshot-restore-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&parent).unwrap();
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "agent::tests::snapshot_restore_preserves_inputs_and_recovers_other_files",
                "--nocapture",
            ])
            .env("CENTAERIS_SNAPSHOT_RESTORE_FIXTURE", "1")
            .env("CENTAERIS_WORKSPACE_ROOT", parent.join("workspace"))
            .env("CENTAERIS_WORKSPACE_USER", "10001:10001")
            .output()
            .unwrap();
        fs::remove_dir_all(parent).unwrap();
        assert!(
            output.status.success(),
            "{}\n{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
    }

    #[test]
    fn snapshot_manifest_requires_canonical_non_overlapping_paths() {
        let hash = format!("sha256:{}", "a".repeat(64));
        let manifest = SandboxWorkspaceSnapshotManifest {
            schema: SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA_V1.to_string(),
            directories: vec![],
            symlinks: vec![],
            files: vec![SandboxWorkspaceSnapshotFile {
                path: "report.txt".to_string(),
                size_bytes: 0,
                sha256: hash.clone(),
                executable: false,
            }],
        };
        assert_eq!(
            String::from_utf8(canonical_snapshot_manifest_bytes(&manifest).expect("manifest"))
                .expect("utf8"),
            format!(
                "{{\"schema\":\"workspace.snapshot.v1\",\"files\":[{{\"path\":\"report.txt\",\"sizeBytes\":0,\"sha256\":\"{hash}\",\"executable\":false}}]}}"
            )
        );

        let mut overlapping = manifest.clone();
        overlapping.files.push(SandboxWorkspaceSnapshotFile {
            path: "report.txt/child".to_string(),
            size_bytes: 1,
            sha256: hash,
            executable: false,
        });
        assert!(validate_snapshot_manifest(&overlapping).is_err());
    }

    #[test]
    fn empty_collected_workspace_has_no_snapshot_frame() {
        let manifest = collected_snapshot_manifest(Vec::new(), Vec::new(), Vec::new())
            .expect("empty workspace");

        assert!(manifest.files.is_empty());
        assert!(canonical_snapshot_manifest_bytes(&manifest).is_err());
    }

    #[test]
    fn snapshot_node_paths_preserve_directory_ancestors_and_reject_link_traversal() {
        let mut manifest = SandboxWorkspaceSnapshotManifest {
            schema: SANDBOX_WORKSPACE_SNAPSHOT_SCHEMA.into(),
            files: vec![],
            directories: vec!["folder".into(), "folder/empty".into()],
            symlinks: vec![SandboxWorkspaceSnapshotSymlink {
                path: "folder/link".into(),
                target: "../../outside".into(),
            }],
        };
        assert!(canonical_snapshot_manifest_bytes(&manifest).is_ok());
        manifest.directories.push("folder/link/child".into());
        assert!(canonical_snapshot_manifest_bytes(&manifest).is_err());
        manifest.directories.pop();
        manifest.symlinks[0].path = "folder".into();
        assert!(canonical_snapshot_manifest_bytes(&manifest).is_err());
        manifest.symlinks[0].path = "folder/link".into();
        manifest.symlinks[0].target = "bad\0target".into();
        assert!(canonical_snapshot_manifest_bytes(&manifest).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn snapshot_scan_preserves_literal_links_without_reading_their_targets() {
        let root = std::env::temp_dir().join(format!(
            "snapshot-links-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        fs::create_dir(root.join("empty")).unwrap();
        for (path, target) in [
            ("external", "/etc/passwd"),
            ("broken", "missing"),
            ("cycle-a", "cycle-b"),
            ("cycle-b", "cycle-a"),
        ] {
            std::os::unix::fs::symlink(target, root.join(path)).unwrap();
        }
        let mut paths = SnapshotPaths::default();
        let mut observation = SnapshotObservation::default();
        let result =
            collect_snapshot_paths(&root, "", &BTreeSet::new(), &mut paths, &mut observation);
        fs::remove_dir_all(&root).unwrap();
        result.unwrap();
        assert!(paths.files.is_empty());
        assert_eq!(paths.directories, ["empty"]);
        paths
            .symlinks
            .sort_by(|left, right| left.path.cmp(&right.path));
        assert_eq!(
            paths
                .symlinks
                .iter()
                .map(|link| (link.path.as_str(), link.target.as_str()))
                .collect::<Vec<_>>(),
            [
                ("broken", "missing"),
                ("cycle-a", "cycle-b"),
                ("cycle-b", "cycle-a"),
                ("external", "/etc/passwd")
            ]
        );
        assert_eq!(observation.source_read_bytes, 0);
    }

    #[cfg(target_os = "linux")]
    fn artifact_test_file(bytes: &[u8]) -> File {
        use std::io::Seek;

        let path = std::env::temp_dir().join(format!(
            "artifact-stream-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let mut file = File::options()
            .read(true)
            .write(true)
            .create_new(true)
            .open(&path)
            .unwrap();
        fs::remove_file(path).unwrap();
        file.write_all(bytes).unwrap();
        file.rewind().unwrap();
        file
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn artifact_stream_writes_exact_header_body_and_raw_digest() {
        let binary = (0..=u8::MAX).cycle().take(70 * 1024).collect::<Vec<_>>();
        for bytes in [&[][..], binary.as_slice()] {
            let mut file = artifact_test_file(bytes);
            let before = file.metadata().unwrap();
            let mut output = Vec::new();
            write_artifact_stream(&mut file, &before, "报告.bin".into(), &mut output).unwrap();

            let header_len = u32::from_be_bytes(output[..4].try_into().unwrap()) as usize;
            let (header, rest) = output[4..].split_at(header_len);
            assert_eq!(
                serde_json::from_slice::<serde_json::Value>(header).unwrap(),
                serde_json::json!({
                    "schema": "sandbox.artifact.stream.v1",
                    "filename": "报告.bin",
                    "sizeBytes": bytes.len(),
                })
            );
            let (body, digest) = rest.split_at(bytes.len());
            assert_eq!(body, bytes);
            assert_eq!(digest, &Sha256::digest(bytes)[..]);
        }
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn artifact_stream_never_certifies_a_changed_file_or_failed_write() {
        use std::os::unix::fs::FileExt;

        struct MutateOnBody {
            file: File,
            bytes: Vec<u8>,
        }
        impl Write for MutateOnBody {
            fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
                if self.bytes.len() > 4 {
                    self.file.write_all_at(b"!", 0)?;
                    self.file
                        .set_times(fs::FileTimes::new().set_modified(std::time::UNIX_EPOCH))?;
                }
                self.bytes.write(bytes)
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }

        let bytes = b"original";
        let mut file = artifact_test_file(bytes);
        let before = file.metadata().unwrap();
        let mut output = MutateOnBody {
            file: file.try_clone().unwrap(),
            bytes: Vec::new(),
        };
        assert_eq!(
            write_artifact_stream(&mut file, &before, "report.bin".into(), &mut output),
            Err("artifact source changed".into())
        );
        let header_len = u32::from_be_bytes(output.bytes[..4].try_into().unwrap()) as usize;
        assert_eq!(&output.bytes[4 + header_len..], bytes);
        assert_eq!(file.metadata().unwrap().len(), before.len());

        let mut file = artifact_test_file(bytes);
        let before = file.metadata().unwrap();
        let mut short = vec![0; 4 + header_len + 2];
        let mut output = std::io::Cursor::new(short.as_mut_slice());
        assert!(
            write_artifact_stream(&mut file, &before, "report.bin".into(), &mut output).is_err()
        );
        assert_eq!(&short[4 + header_len..], &bytes[..2]);
    }

    #[test]
    fn snapshot_content_copy_preserves_hash_and_reports_partial_write_failure() {
        let bytes = b"synthetic checkpoint body";
        let expected = (
            bytes.len() as u64,
            format!("sha256:{:x}", Sha256::digest(bytes)),
        );
        let mut observation = SnapshotObservation::default();
        assert_eq!(
            hash_snapshot_file(&mut &bytes[..], &mut observation).unwrap(),
            expected
        );
        let mut output = Vec::new();
        assert_eq!(
            copy_snapshot_contents(&mut &bytes[..], &mut output, &mut observation).unwrap(),
            expected
        );
        assert_eq!(output, bytes);
        struct Partial {
            bytes: Vec<u8>,
        }
        impl Write for Partial {
            fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
                if !self.bytes.is_empty() {
                    return Err(std::io::Error::other("fixture write failure"));
                }
                self.bytes.extend_from_slice(&bytes[..3]);
                Ok(3)
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        let mut partial = Partial { bytes: Vec::new() };
        assert!(copy_snapshot_contents(&mut &bytes[..], &mut partial, &mut observation).is_err());
        assert_eq!(partial.bytes, &bytes[..3]);
    }

    #[test]
    fn snapshot_observations_measure_both_source_passes_and_failed_copy_reads() {
        let bytes = b"synthetic checkpoint body";
        let mut observation = SnapshotObservation {
            operation_id: Some("synthetic-observation".into()),
            ..Default::default()
        };
        hash_snapshot_file(&mut &bytes[..], &mut observation).unwrap();
        let mut output = Vec::new();
        copy_snapshot_contents(&mut &bytes[..], &mut output, &mut observation).unwrap();
        assert_eq!(observation.source_read_bytes, 2 * bytes.len() as u64);
        assert_eq!(output, bytes);
        let mut broken = std::io::Error::other("fixture write failure");
        struct Broken<'a>(&'a mut std::io::Error);
        impl Write for Broken<'_> {
            fn write(&mut self, _: &[u8]) -> std::io::Result<usize> {
                Err(std::io::Error::new(self.0.kind(), "fixture write failure"))
            }
            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }
        assert!(copy_snapshot_contents(
            &mut &bytes[..],
            &mut Broken(&mut broken),
            &mut observation
        )
        .is_err());
        assert_eq!(observation.source_read_bytes, 3 * bytes.len() as u64);
    }

    #[test]
    fn snapshot_observations_count_visited_directories_and_files_without_changing_selection() {
        static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let root = std::env::temp_dir().join(format!(
            "centaeris-snapshot-observation-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        fs::create_dir(&root).unwrap();
        fs::create_dir(root.join("nested")).unwrap();
        fs::write(root.join("first"), b"one").unwrap();
        fs::write(root.join("nested/second"), b"two").unwrap();
        let mut observation = SnapshotObservation {
            operation_id: Some("synthetic-observation".into()),
            ..Default::default()
        };
        let mut paths = SnapshotPaths::default();
        let result =
            collect_snapshot_paths(&root, "", &BTreeSet::new(), &mut paths, &mut observation);
        fs::remove_file(root.join("nested/second")).unwrap();
        fs::remove_file(root.join("first")).unwrap();
        fs::remove_dir(root.join("nested")).unwrap();
        fs::remove_dir(root).unwrap();
        result.unwrap();
        paths.files.sort();
        assert_eq!(paths.files, ["first", "nested/second"]);
        assert_eq!(paths.directories, ["nested"]);
        assert_eq!(observation.scanned_entries, 3);
    }

    #[test]
    fn agent_process_observer_reports_live_count_without_altering_processes() {
        let processes = vec![41, 42];
        let calls = std::cell::Cell::new(0);
        let state = observe_agent_process_state(|| {
            calls.set(calls.get() + 1);
            Ok(processes.clone())
        })
        .unwrap();
        assert_eq!(state.active_process_count, 2);
        assert_eq!(processes, [41, 42]);
        assert_eq!(calls.get(), 1);
    }

    #[test]
    fn agent_process_observer_propagates_unknown_state_instead_of_claiming_idle() {
        assert_eq!(
            observe_agent_process_state(|| Err("process inventory unavailable".into())),
            Err("process inventory unavailable".into())
        );
    }

    #[cfg(not(target_os = "linux"))]
    #[test]
    fn agent_process_state_rejects_unsupported_platform_without_claiming_idle() {
        assert_eq!(
            run_agent_process_state_once(),
            Err("agent process state requires Linux".into())
        );
    }

    #[test]
    fn agent_process_state_has_exact_camel_case_nonnegative_count_contract() {
        let state = AgentProcessState {
            active_process_count: 2,
        };
        assert_eq!(
            serde_json::to_value(&state).unwrap(),
            serde_json::json!({"activeProcessCount": 2})
        );
        for invalid in [
            serde_json::json!({"active_process_count": 2}),
            serde_json::json!({"activeProcessCount": 2, "other": 1}),
            serde_json::json!({"activeProcessCount": -1}),
        ] {
            assert!(serde_json::from_value::<AgentProcessState>(invalid).is_err());
        }
        assert_eq!(
            serde_json::from_value::<AgentProcessState>(serde_json::json!({
                "activeProcessCount": 0
            }))
            .unwrap()
            .active_process_count,
            0
        );
    }

    #[test]
    fn agent_process_observer_excludes_itself_other_users_and_zombies() {
        let live = "Name:\thelper\nState:\tS (sleeping)\nUid:\t10001\t10001\t10001\t10001\n";
        let root = "Name:\twatcher\nState:\tS (sleeping)\nUid:\t0\t0\t0\t0\n";
        let zombie = "Name:\thelper\nState:\tZ (zombie)\nUid:\t10001\t10001\t10001\t10001\n";
        assert!(!is_other_agent_process(41, 41, live, 10001));
        assert!(is_other_agent_process(42, 41, live, 10001));
        assert!(!is_other_agent_process(42, 41, root, 10001));
        assert!(!is_other_agent_process(42, 41, zombie, 10001));
        assert!(!is_other_agent_process(1, 41, root, 0));
        assert!(is_other_agent_process(42, 41, root, 0));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn agent_process_observer_keeps_a_real_agent_uid_child_alive() {
        use std::os::unix::process::CommandExt;
        if !matches!(unsafe { libc::geteuid() }, 0 | AGENT_UID) {
            eprintln!("real agent UID fixture requires root or agent UID");
            return;
        }
        struct OwnedChild(std::process::Child);
        impl Drop for OwnedChild {
            fn drop(&mut self) {
                let _ = self.0.kill();
                let _ = self.0.wait();
            }
        }
        let mut child = OwnedChild(
            std::process::Command::new("/bin/sleep")
                .arg("30")
                .gid(AGENT_GID)
                .uid(AGENT_UID)
                .spawn()
                .expect("start owned agent UID process"),
        );
        let state = observe_agent_process_state(agent_process_ids).unwrap();
        assert!(state.active_process_count >= 1);
        assert!(agent_process_ids()
            .unwrap()
            .contains(&(child.0.id() as i32)));
        assert!(child.0.try_wait().unwrap().is_none());
    }

    #[test]
    fn quiesce_recognizes_agent_process_status_only() {
        let agent = "Name:\tbash\nState:\tS (sleeping)\nUid:\t10001\t10001\t10001\t10001\n";
        let root = "Name:\tbash\nState:\tS (sleeping)\nUid:\t0\t0\t0\t0\n";
        let zombie = "Name:\tsleep\nState:\tZ (zombie)\nUid:\t10001\t10001\t10001\t10001\n";

        assert!(is_agent_process_status(agent, 10001));
        assert!(!is_agent_process_status(root, 10001));
        assert!(!is_agent_process_status(zombie, 10001));
        assert!(is_agent_process_status(root, 0));
    }

    #[test]
    fn workspace_generation_covers_write_revert_and_overflow() {
        let mut state = WorkspaceWatchState {
            instance_epoch: "watcher-1".to_string(),
            generation: 0,
            diagnostic: None,
        };

        state.mark_change(); // write
        state.mark_change(); // revert
        let changed = state.response();
        changed.validate().expect("trusted generation");
        assert_eq!(changed.generation.expect("known").generation, 2);

        state.mark_unknown("workspace watcher queue overflow");
        let overflow = state.response();
        overflow.validate().expect("explicit unknown generation");
        assert!(overflow.generation.is_none());
        assert_eq!(
            overflow.diagnostic.as_deref(),
            Some("workspace watcher queue overflow")
        );
        state.mark_change();
        assert!(state.response().generation.is_none());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn missing_workspace_watcher_preserves_its_diagnostic() {
        let socket = std::env::temp_dir().join(format!(
            "centaeris-missing-watcher-{}-{}.sock",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let response = read_workspace_generation(&socket, None).unwrap();
        response.validate().unwrap();
        assert!(response.generation.is_none());
        assert!(response
            .diagnostic
            .unwrap()
            .starts_with("connect workspace generation watcher failed:"));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn managed_generation_accepts_only_the_supervisor_watcher_epoch() {
        let response = WorkspaceWatchState {
            instance_epoch: "current".into(),
            generation: 5,
            diagnostic: None,
        }
        .response();
        assert_eq!(
            confirm_workspace_watcher(response.clone(), Some("current")),
            response
        );
        assert_eq!(confirm_workspace_watcher(response.clone(), None), response);

        let unowned = confirm_workspace_watcher(response, Some("previous"));
        assert!(unowned.generation.is_none());
        assert_eq!(
            unowned.diagnostic.as_deref(),
            Some("workspace generation watcher epoch does not match the supervisor"),
        );
    }

    #[test]
    fn workspace_generation_requires_quiescence_before_and_after_read_without_poisoning() {
        use std::cell::Cell;

        let state = WorkspaceWatchState {
            instance_epoch: "watcher-test".to_string(),
            generation: 7,
            diagnostic: None,
        };
        for blocked_check in [0, 1] {
            for reason in ["active agent process", "read /proc failed"] {
                let checks = Cell::new(0);
                let reads = Cell::new(0);
                let response = query_workspace_generation_when_quiescent(
                    || {
                        let index = checks.get();
                        checks.set(index + 1);
                        if index == blocked_check {
                            Err(reason.to_string())
                        } else {
                            Ok(())
                        }
                    },
                    || {
                        reads.set(reads.get() + 1);
                        Ok(state.response())
                    },
                )
                .expect("quiescence failure is an explicit query-local Unknown");
                response.validate().expect("valid Unknown");
                assert!(response.generation.is_none());
                assert_eq!(response.diagnostic.as_deref(), Some(reason));
                assert_eq!(checks.get(), blocked_check + 1);
                assert_eq!(reads.get(), blocked_check);
            }
        }

        let checks = Cell::new(0);
        let recovered = query_workspace_generation_when_quiescent(
            || {
                checks.set(checks.get() + 1);
                Ok(())
            },
            || Ok(state.response()),
        )
        .expect("quiescent foreground completion restores Known without restarting watcher");
        assert_eq!(checks.get(), 2);
        assert_eq!(recovered, state.response());
    }

    // A parallel test's fork can briefly inherit remove_dir_all's directory
    // descriptors until exec. A held descriptor delays the root DELETE_SELF
    // notification, so immediate root-removal assertions own a whole process.
    #[cfg(target_os = "linux")]
    fn isolated_workspace_watch_fixture(name: &str) -> bool {
        const FLAG: &str = "CENTAERIS_WORKSPACE_WATCH_FIXTURE";
        if std::env::var(FLAG).as_deref() == Ok(name) {
            return false;
        }
        let output = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                &format!("agent::tests::{name}"),
                "--nocapture",
                "--test-threads=1",
            ])
            .env(FLAG, name)
            .output()
            .unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        assert!(
            output.status.success() && stdout.contains("1 passed; 0 failed; 0 ignored"),
            "isolated workspace watcher fixture failed: stdout={stdout} stderr={}",
            String::from_utf8_lossy(&output.stderr)
        );
        true
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn workspace_generation_root_removal_notification_waits_for_directory_descriptor_release() {
        use std::os::fd::{AsRawFd, FromRawFd};

        if isolated_workspace_watch_fixture(
            "workspace_generation_root_removal_notification_waits_for_directory_descriptor_release",
        ) {
            return;
        }
        let root = std::env::temp_dir().join(format!(
            "centaeris-workspace-watch-held-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        let descriptor = unsafe { libc::inotify_init1(libc::IN_NONBLOCK | libc::IN_CLOEXEC) };
        assert!(descriptor >= 0);
        let mut inotify = unsafe { File::from_raw_fd(descriptor) };
        let mut watches = BTreeMap::new();
        add_workspace_watches(inotify.as_raw_fd(), &root, &mut watches).unwrap();
        let root_watch = *watches.keys().next().unwrap();
        let directory = File::open(&root).unwrap();
        assert_ne!(
            unsafe { libc::fcntl(directory.as_raw_fd(), libc::F_GETFD) } & libc::FD_CLOEXEC,
            0
        );
        let mut state = WorkspaceWatchState {
            instance_epoch: "held-directory-test".into(),
            generation: 0,
            diagnostic: None,
        };
        fs::remove_dir(&root).unwrap();
        assert_eq!(
            fs::symlink_metadata(&root).unwrap_err().kind(),
            std::io::ErrorKind::NotFound
        );
        drain_workspace_events(&mut inotify, root_watch, &mut watches, &mut state);
        assert!(state.response().generation.is_some());
        assert!(state.diagnostic.is_none());

        drop(directory);
        drain_workspace_events(&mut inotify, root_watch, &mut watches, &mut state);
        assert!(state.response().generation.is_none());
        assert_eq!(
            state.diagnostic.as_deref(),
            Some("workspace root watcher was replaced or removed")
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn workspace_generation_drains_vanished_directories_and_new_tree_writes() {
        use std::os::fd::{AsRawFd, FromRawFd};
        use std::os::unix::fs::symlink;

        if isolated_workspace_watch_fixture(
            "workspace_generation_drains_vanished_directories_and_new_tree_writes",
        ) {
            return;
        }
        let root = std::env::temp_dir().join(format!(
            "centaeris-workspace-watch-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        let descriptor = unsafe { libc::inotify_init1(libc::IN_NONBLOCK | libc::IN_CLOEXEC) };
        assert!(descriptor >= 0);
        let mut inotify = unsafe { File::from_raw_fd(descriptor) };
        let mut watches = BTreeMap::new();
        add_workspace_watches(inotify.as_raw_fd(), &root, &mut watches).unwrap();
        let root_watch = *watches.keys().next().unwrap();
        let mut state = WorkspaceWatchState {
            instance_epoch: "watcher-test".to_string(),
            generation: 0,
            diagnostic: None,
        };

        // All events wait for drain: CREATE must not require a directory that
        // has already disappeared by the time the foreground tool exits.
        let vanished = root.join("ephemeral");
        fs::create_dir(&vanished).unwrap();
        fs::write(vanished.join("file"), b"temporary").unwrap();
        fs::remove_file(vanished.join("file")).unwrap();
        fs::remove_dir(&vanished).unwrap();
        drain_workspace_events(&mut inotify, root_watch, &mut watches, &mut state);
        assert!(state.diagnostic.is_none(), "{:?}", state.diagnostic);
        assert!(state.generation > 0);

        let nested = root.join("new/nested");
        fs::create_dir_all(&nested).unwrap();
        fs::write(nested.join("file"), b"before drain").unwrap();
        let before_new_tree = state.generation;
        drain_workspace_events(&mut inotify, root_watch, &mut watches, &mut state);
        assert!(state.diagnostic.is_none(), "{:?}", state.diagnostic);
        assert!(state.generation > before_new_tree);
        assert!(watches.values().any(|path| path == &nested));

        let before_revert = state.generation;
        fs::write(nested.join("file"), b"changed").unwrap();
        fs::write(nested.join("file"), b"before drain").unwrap();
        drain_workspace_events(&mut inotify, root_watch, &mut watches, &mut state);
        assert!(state.diagnostic.is_none(), "{:?}", state.diagnostic);
        assert!(state.generation > before_revert);

        let link = root.join("replaced-directory");
        symlink(&nested, &link).unwrap();
        assert!(add_workspace_watches(inotify.as_raw_fd(), &link, &mut watches).is_err());
        assert!(!watches.values().any(|path| path == &link));

        fs::remove_dir_all(&root).unwrap();
        drain_workspace_events(&mut inotify, root_watch, &mut watches, &mut state);
        assert!(state.response().generation.is_none());
        assert_eq!(
            state.diagnostic.as_deref(),
            Some("workspace root watcher was replaced or removed")
        );
    }

    #[test]
    fn workspace_generation_rpc_serves_42_bounded_queries_and_fails_loudly() {
        let input = SANDBOX_WORKSPACE_GENERATION_QUERY_LINE.repeat(42);
        let mut output = Vec::new();
        let mut generation = 0_u64;
        workspace_generation_rpc_loop(input.as_slice(), &mut output, || {
            generation += 1;
            Ok(SandboxWorkspaceGeneration {
                schema: SANDBOX_WORKSPACE_GENERATION_SCHEMA.to_string(),
                generation: Some(centaeris_core::execution::ExecutionWorkspaceGenerationV1 {
                    instance_epoch: "watcher-test".to_string(),
                    generation,
                }),
                diagnostic: None,
            })
        })
        .expect("serve generation RPC queries");
        let responses = output
            .split(|byte| *byte == b'\n')
            .filter(|line| !line.is_empty())
            .map(|line| serde_json::from_slice::<SandboxWorkspaceGeneration>(line).unwrap())
            .collect::<Vec<_>>();
        assert_eq!(responses.len(), 42);
        assert_eq!(
            responses[41]
                .generation
                .as_ref()
                .expect("known generation")
                .generation,
            42
        );

        let mut query_called = false;
        let error = workspace_generation_rpc_loop(b"{}\n".as_slice(), Vec::new(), || {
            query_called = true;
            Err("must not run".to_string())
        })
        .expect_err("non-canonical RPC request must fail");
        assert_eq!(error, "workspace generation RPC request is invalid");
        assert!(!query_called);
    }
}
