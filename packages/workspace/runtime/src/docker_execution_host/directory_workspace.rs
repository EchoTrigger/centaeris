//! Workspace backing and native snapshot operations for a managed Docker target.

use super::*;
use crate::workspace_directory::{DirectoryVersions, TreeBudget, TreeOwner, VersionReceipt};
use std::collections::BTreeSet;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::PathBuf;

pub(super) const ROOT_ENV: &str = "CENTAERIS_WORKSPACE_DIRECTORY_ROOT";
const VOLUME_ENV: &str = "CENTAERIS_WORKSPACE_DIRECTORY_VOLUME";
const POOL_ENV: &str = "CENTAERIS_WORKSPACE_DIRECTORY_POOL";
pub(super) const BACKING: &str = "xfsDirectory";
pub(super) const ENCODING: &str = "directoryV1";
const SUBPATH_LABEL: &str = "centaeris.workspace_directory";
const MAX_NODES: u32 = SESSION_WORKSPACE_MANIFEST_LIMIT as u32 / 32;

struct Pool {
    root: PathBuf,
    volume: String,
    name: String,
}

impl Pool {
    fn configured() -> Result<Option<Self>, String> {
        let Ok(name) = env::var(POOL_ENV) else {
            return Ok(None);
        };
        if name.is_empty() {
            return Ok(None);
        }
        let root = env::var_os(ROOT_ENV)
            .filter(|value| !value.is_empty())
            .ok_or("workspace_directory_pool_required")?;
        let root = PathBuf::from(root);
        let metadata = fs::symlink_metadata(&root).map_err(|e| e.to_string())?;
        if !root.is_absolute()
            || metadata.uid() != 0
            || !metadata.is_dir()
            || metadata.mode() & 0o022 != 0
            || root.canonicalize().map_err(|e| e.to_string())? != root
        {
            return Err("workspace_directory_pool_untrusted".into());
        }
        Ok(Some(Self {
            root,
            volume: docker_volume_name_from_environment(VOLUME_ENV)?,
            name,
        }))
    }

    fn versions(&self) -> Result<DirectoryVersions, String> {
        DirectoryVersions::open(&self.root, &self.name).map_err(|err| err.to_string())
    }

    fn mount(&self, expected: &ContainerExpectation<'_>) -> Result<WorkspaceMount, String> {
        let profile = expected
            .environment_profile
            .ok_or("environment_profile_required")?;
        if profile.workspace_root == "/" {
            return Err("workspace_directory_requires_an_independent_guest_root".into());
        }
        let identity = serde_json::to_vec(&(expected.execution_id, expected.instance_id))
            .map_err(|_| "workspace_directory_identity_invalid")?;
        let subpath = format!("active-{:x}", Sha256::digest(identity));
        Ok(WorkspaceMount {
            path: self.root.join(&subpath),
            volume: self.volume.clone(),
            subpath,
            guest_root: profile.workspace_root.clone(),
            owner: identity_owner(profile)?,
        })
    }
}

pub(super) fn validate_startup() -> Result<(), String> {
    let Some(pool) = Pool::configured()? else {
        return Ok(());
    };
    let metadata = fs::metadata(&pool.root).map_err(|error| error.to_string())?;
    crate::environment_supervisor::validate_workspace_volume(
        &pool.volume,
        metadata.dev(),
        metadata.ino(),
    )?;
    pool.versions()?;
    crate::workspace_directory::probe_reflink(&pool.root, &pool.root.join(&pool.name))
        .map_err(|error| format!("workspace_directory_reflink_unavailable: {error}"))?;
    Ok(())
}

pub(super) struct WorkspaceMount {
    path: PathBuf,
    volume: String,
    subpath: String,
    guest_root: String,
    owner: TreeOwner,
}

fn identity_owner(profile: &EnvironmentProfile) -> Result<TreeOwner, String> {
    let (uid, gid) = profile
        .user
        .split_once(':')
        .ok_or("workspace_directory_owner_invalid")?;
    Ok(TreeOwner {
        uid: uid
            .parse()
            .map_err(|_| "workspace_directory_owner_invalid")?,
        gid: gid
            .parse()
            .map_err(|_| "workspace_directory_owner_invalid")?,
    })
}

impl WorkspaceMount {
    fn prepare(&self) -> Result<(), String> {
        match fs::create_dir(&self.path) {
            Ok(()) => {
                fs::set_permissions(&self.path, fs::Permissions::from_mode(0o755))
                    .and_then(|_| {
                        std::os::unix::fs::chown(
                            &self.path,
                            Some(self.owner.uid),
                            Some(self.owner.gid),
                        )
                    })
                    .and_then(|_| crate::workspace_directory::sync_parent(&self.path))
                    .map_err(|error| error.to_string())?;
            }
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => (),
            Err(error) => return Err(error.to_string()),
        }
        self.check_source()
    }

    fn check_source(&self) -> Result<(), String> {
        let metadata =
            fs::symlink_metadata(&self.path).map_err(|_| "workspace_directory_source_missing")?;
        if metadata.is_dir() && (metadata.uid(), metadata.gid()) == (self.owner.uid, self.owner.gid)
        {
            return Ok(());
        }
        Err("workspace_directory_source_identity_rejected".into())
    }

    fn append(&self, body: &mut serde_json::Value) -> Result<(), String> {
        let mounts = body["HostConfig"]["Mounts"]
            .as_array_mut()
            .ok_or("workspace_mounts_unavailable")?;
        if mounts.iter().any(|mount| {
            mount["Target"]
                .as_str()
                .is_some_and(|target| paths_overlap(target, &self.guest_root))
        }) {
            return Err("workspace_directory_conflicts_with_an_existing_mount".into());
        }
        mounts.push(serde_json::json!({
            "Type":"volume","Source":self.volume,"Target":self.guest_root,"ReadOnly":false,
            "VolumeOptions":{"Subpath":self.subpath,"NoCopy":true}
        }));
        body["Labels"][environment_container::WORKSPACE_BACKING_LABEL] = BACKING.into();
        body["Labels"][SUBPATH_LABEL] = self.subpath.clone().into();
        Ok(())
    }
}

fn paths_overlap(left: &str, right: &str) -> bool {
    left == right
        || left
            .strip_prefix(right)
            .is_some_and(|tail| tail.starts_with('/'))
        || right
            .strip_prefix(left)
            .is_some_and(|tail| tail.starts_with('/'))
}

pub(super) fn apply(
    expected: &ContainerExpectation<'_>,
    body: &mut serde_json::Value,
    prepare: bool,
) -> Result<(), String> {
    let Some(pool) = Pool::configured()? else {
        return Ok(());
    };
    let profile = expected
        .environment_profile
        .ok_or("environment_profile_required")?;
    let overlaps_mount = body["HostConfig"]["Mounts"]
        .as_array()
        .is_some_and(|mounts| {
            mounts.iter().any(|entry| {
                entry["Target"]
                    .as_str()
                    .is_some_and(|target| paths_overlap(target, &profile.workspace_root))
            })
        });
    if profile.workspace_root == "/" || overlaps_mount {
        return Ok(());
    }
    let mount = pool.mount(expected)?;
    if prepare {
        pool.versions()?;
        mount.prepare()?;
    }
    mount.append(body)
}

fn bound_workspace(
    runner: &DockerExecutionHostRunner,
) -> Result<Option<(Pool, WorkspaceMount)>, String> {
    let Some(pool) = Pool::configured()? else {
        return Ok(None);
    };
    let expected = runner.container_expectation();
    let facts = inspect_container(expected.name)?.ok_or("workspace_directory_container_missing")?;
    if facts
        .labels
        .get(environment_container::WORKSPACE_BACKING_LABEL)
        .map(String::as_str)
        != Some(BACKING)
    {
        return Ok(None);
    }
    let mount = pool.mount(&expected)?;
    if !mount_matches(&facts.raw, &mount) || !facts.matches_configuration(&expected) {
        return Err("workspace_directory_mount_identity_rejected".into());
    }
    mount.check_source()?;
    Ok(Some((pool, mount)))
}

fn mount_matches(facts: &serde_json::Value, mount: &WorkspaceMount) -> bool {
    let active = &facts["Mounts"];
    active.as_array().is_some_and(|mounts| {
        mounts.iter().any(|observed| {
            observed["Type"] == "volume"
                && observed["Name"] == mount.volume
                && observed["Destination"] == mount.guest_root
                && observed["RW"] == true
                && observed["Source"].as_str().is_some_and(|source| {
                    Path::new(source).ends_with(&mount.subpath)
                        || Path::new(source).ends_with("_data")
                })
        })
    })
}

pub(super) fn capture(
    runner: &DockerExecutionHostRunner,
    observation: &WorkspaceProtection,
    terminal: bool,
) -> Result<Option<ImmutableWorkspaceSnapshot>, String> {
    let Some((pool, mount)) = bound_workspace(runner)? else {
        return Ok(None);
    };
    let inventory = runner.helper_inner("input-inventory", None, &[], HELPER_JSON_LIMIT)?;
    let protected = decode_input_inventory(&inventory)?
        .inputs
        .into_iter()
        .map(|input| input.virtual_path)
        .collect::<BTreeSet<_>>();
    // The terminal commit and later preservation of this quiesced allocation
    // must name the same version, including after a lost receipt.
    let preservation = if terminal {
        let allocated = runner
            .retained_allocation
            .as_ref()
            .ok_or("workspace_directory_identity_invalid")?;
        Some(preservation_identity(
            allocated
                .container_id
                .as_deref()
                .ok_or("workspace_directory_identity_invalid")?,
            &allocated.instance_id,
            &allocated.allocation_execution_id,
        )?)
    } else {
        None
    };
    capture_mount(
        &pool,
        &mount,
        &protected,
        runner.resources.workspace_bytes,
        observation,
        preservation.as_deref(),
    )
    .map(Some)
}

fn capture_mount(
    pool: &Pool,
    mount: &WorkspaceMount,
    protected: &BTreeSet<String>,
    workspace_budget: u64,
    observation: &WorkspaceProtection,
    preservation_id: Option<&str>,
) -> Result<ImmutableWorkspaceSnapshot, String> {
    let before =
        fs::symlink_metadata(&mount.path).map_err(|_| "workspace_directory_source_missing")?;
    let receipt = pool
        .versions()?
        .publish(
            &mount.path,
            mount.owner.uid,
            protected,
            TreeBudget {
                expanded_bytes: workspace_budget.min(
                    hosted_execution::host_supervisor::HELPER_STREAM_LIMIT
                        - 2 * SESSION_WORKSPACE_MANIFEST_LIMIT as u64,
                ),
                nodes: MAX_NODES,
            },
            preservation_id,
        )
        .map_err(|error| error.to_string())?;
    let after =
        fs::symlink_metadata(&mount.path).map_err(|_| "workspace_directory_source_missing")?;
    if (before.dev(), before.ino()) != (after.dev(), after.ino()) || !after.is_dir() {
        return Err("workspace_directory_source_changed".into());
    }
    let Some(reopened) = receipt else {
        return portable_snapshot::empty(observation.clone());
    };
    let receipt = reopened.receipt;
    let bytes = receipt.encode().map_err(|error| error.to_string())?;
    let descriptor = WorkspaceSnapshotDescriptor {
        size_bytes: bytes.len() as u64,
        sha256: format!("sha256:{:x}", Sha256::digest(&bytes)),
        expanded_size_bytes: receipt.expanded_size_bytes,
        file_count: receipt.file_count,
    };
    let mut artifact = prepare_receipt(&mut bytes.as_slice(), &descriptor, observation.clone())?;
    artifact._version_pin = Some(reopened.pin);
    Ok(artifact)
}

pub(super) fn capture_stopped(
    facts: &serde_json::Value,
    profile: &EnvironmentProfile,
    protected: &BTreeSet<String>,
) -> Result<ImmutableWorkspaceSnapshot, String> {
    let pool = Pool::configured()?.ok_or("workspace_directory_pool_unavailable")?;
    let labels = &facts["Config"]["Labels"];
    let execution = labels["centaeris.execution_id"]
        .as_str()
        .ok_or("workspace_directory_identity_invalid")?;
    let instance = labels["centaeris.instance_id"]
        .as_str()
        .ok_or("workspace_directory_identity_invalid")?;
    let identity = serde_json::to_vec(&(execution, instance))
        .map_err(|_| "workspace_directory_identity_invalid")?;
    let subpath = format!("active-{:x}", Sha256::digest(identity));
    if labels[SUBPATH_LABEL] != subpath {
        return Err("workspace_directory_identity_invalid".into());
    }
    let mount = WorkspaceMount {
        path: pool.root.join(&subpath),
        volume: pool.volume.clone(),
        subpath,
        guest_root: profile.workspace_root.clone(),
        owner: identity_owner(profile)?,
    };
    if !mount_matches(facts, &mount) {
        return Err("workspace_directory_mount_identity_rejected".into());
    }
    mount.check_source()?;
    let container = facts["Id"]
        .as_str()
        .ok_or("workspace_directory_identity_invalid")?;
    let preservation = preservation_identity(container, instance, execution)?;
    capture_mount(
        &pool,
        &mount,
        protected,
        profile.resources.workspace_bytes,
        &WorkspaceProtection::new(),
        Some(&preservation),
    )
}

fn preservation_identity(
    container: &str,
    instance: &str,
    execution: &str,
) -> Result<String, String> {
    let identity = serde_json::to_vec(&("stopped-workspace-v1", container, instance, execution))
        .map_err(|_| "workspace_directory_identity_invalid")?;
    Ok(format!("{:x}", Sha256::digest(identity))[..32].to_owned())
}

pub(super) fn prepare_receipt(
    source: &mut impl Read,
    descriptor: &WorkspaceSnapshotDescriptor,
    observation: WorkspaceProtection,
) -> Result<ImmutableWorkspaceSnapshot, String> {
    const RECEIPT_LIMIT: u64 = 4096;
    if descriptor.size_bytes > RECEIPT_LIMIT {
        return Err("workspace_directory_receipt_invalid".into());
    }
    let mut bytes = Vec::new();
    source
        .take(descriptor.size_bytes + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| "workspace_directory_receipt_unavailable")?;
    let receipt = VersionReceipt::decode(bytes.as_slice()).map_err(|error| error.to_string())?;
    if bytes.len() as u64 != descriptor.size_bytes
        || format!("sha256:{:x}", Sha256::digest(&bytes)) != descriptor.sha256
        || receipt.expanded_size_bytes != descriptor.expanded_size_bytes
        || receipt.file_count != descriptor.file_count
    {
        return Err("workspace_directory_receipt_mismatch".into());
    }
    let mut file = tempfile::tempfile().map_err(|_| "workspace_directory_receipt_unavailable")?;
    file.write_all(&bytes)
        .and_then(|_| file.rewind())
        .map_err(|_| "workspace_directory_receipt_unavailable")?;
    observation.count(
        ProtectionMetric::SpoolWrittenBytes,
        bytes.len() as u64,
        true,
    );
    Ok(ImmutableWorkspaceSnapshot {
        file,
        encoding: ENCODING,
        _version_pin: None,
        output_consumers: Vec::new(),
        descriptor: descriptor.clone(),
        manifest: None,
        observation,
    })
}

pub(super) fn advertise(
    request: reqwest::blocking::RequestBuilder,
) -> reqwest::blocking::RequestBuilder {
    match env::var(POOL_ENV) {
        Ok(pool) if !pool.is_empty() => request.header("X-Workspace-Directory-Pool", pool),
        _ => request,
    }
}

pub(super) fn restore(
    runner: &DockerExecutionHostRunner,
    receipt_file: &mut fs::File,
) -> Result<(), String> {
    let (pool, mount) =
        bound_workspace(runner)?.ok_or("workspace_directory_restore_backing_unavailable")?;
    receipt_file
        .rewind()
        .map_err(|_| "workspace_directory_receipt_unavailable")?;
    let receipt = VersionReceipt::decode(receipt_file).map_err(|error| error.to_string())?;
    mount.begin_restore()?;
    pool.versions()?
        .restore(
            &receipt,
            &mount.path,
            mount.owner,
            TreeBudget {
                expanded_bytes: runner.resources.workspace_bytes,
                nodes: MAX_NODES,
            },
        )
        .map_err(|error| error.to_string())?;
    mount.mark_ready()?;
    mount.finish_restore()
}

pub(super) fn recover_unfinished_restore(runner: &DockerExecutionHostRunner) -> Result<(), String> {
    if let Some((_, mount)) = bound_workspace(runner)? {
        mount.recover_restore()?;
    }
    Ok(())
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct RestoreJournal {
    inode: (u64, u64),
    existing: BTreeMap<PathBuf, bool>,
}

fn record_existing(
    directory: &Path,
    prefix: &Path,
    existing: &mut BTreeMap<PathBuf, bool>,
) -> std::io::Result<()> {
    for entry in fs::read_dir(directory)? {
        let entry = entry?;
        if existing.len() >= MAX_NODES as usize {
            return Err(std::io::Error::other(
                "workspace restore journal exceeds node budget",
            ));
        }
        let relative = prefix.join(entry.file_name());
        if relative.components().count() > 64
            || relative.as_os_str().as_encoded_bytes().len() > 4096
        {
            return Err(std::io::Error::other(
                "workspace restore journal path exceeds its budget",
            ));
        }
        let directory = entry.file_type()?.is_dir();
        existing.insert(relative.clone(), directory);
        if directory {
            record_existing(&entry.path(), &relative, existing)?;
        }
    }
    Ok(())
}

fn discard_partial_restore(
    directory: &Path,
    prefix: &Path,
    existing: &BTreeMap<PathBuf, bool>,
) -> std::io::Result<()> {
    let mut changed = false;
    for entry in fs::read_dir(directory)? {
        let entry = entry?;
        let relative = prefix.join(entry.file_name());
        if relative.components().count() > 64
            || relative.as_os_str().as_encoded_bytes().len() > 4096
        {
            return Err(std::io::Error::other(
                "workspace restore journal path exceeds its budget",
            ));
        }
        let is_directory = entry.file_type()?.is_dir();
        match existing.get(&relative) {
            Some(expected) if *expected != is_directory => {
                return Err(std::io::Error::other(
                    "existing workspace node changed during restore",
                ));
            }
            Some(true) => discard_partial_restore(&entry.path(), &relative, existing)?,
            Some(false) => (),
            None => {
                if is_directory {
                    fs::remove_dir_all(entry.path())?;
                } else {
                    fs::remove_file(entry.path())?;
                }
                changed = true;
            }
        }
    }
    if changed {
        crate::workspace_directory::sync_parent(&directory.join("restore"))?;
    }
    Ok(())
}

impl WorkspaceMount {
    fn sibling_state(&self, kind: &str) -> Result<PathBuf, String> {
        Ok(self
            .path
            .parent()
            .ok_or("workspace_directory_pool_unavailable")?
            .join(format!(".{kind}-{}", self.subpath)))
    }

    fn restore_journal(&self) -> Result<PathBuf, String> {
        self.sibling_state("restore")
    }

    fn inode_identity(&self) -> Result<(u64, u64), String> {
        let metadata = fs::symlink_metadata(&self.path).map_err(|error| error.to_string())?;
        if !metadata.is_dir() {
            return Err("workspace directory identity rejected".into());
        }
        Ok((metadata.dev(), metadata.ino()))
    }

    fn mark_ready(&self) -> Result<(), String> {
        let ready = self.sibling_state("ready")?;
        let evidence =
            serde_json::to_vec(&self.inode_identity()?).map_err(|error| error.to_string())?;
        if fs::read(&ready).is_ok_and(|stored| stored == evidence) {
            return Ok(());
        }
        let mut file = tempfile::NamedTempFile::new_in(
            ready
                .parent()
                .ok_or("workspace_directory_pool_unavailable")?,
        )
        .map_err(|error| error.to_string())?;
        file.write_all(&evidence)
            .and_then(|_| file.as_file().sync_all())
            .map_err(|error| error.to_string())?;
        file.persist_noclobber(&ready)
            .map_err(|error| error.error.to_string())?;
        crate::workspace_directory::sync_parent(&ready).map_err(|error| error.to_string())
    }

    pub(super) fn complete_portable_restore(&self) -> Result<(), String> {
        self.mark_ready()?;
        self.finish_restore()
    }

    fn begin_restore(&self) -> Result<(), String> {
        if fs::read_dir(&self.path)
            .map_err(|error| error.to_string())?
            .next()
            .is_some()
        {
            return Err("workspace reflink restore requires a fresh writable tree".into());
        }
        self.install_restore_journal(BTreeMap::new())
    }

    fn begin_portable_restore(&self) -> Result<(), String> {
        let mut existing = BTreeMap::new();
        record_existing(&self.path, Path::new(""), &mut existing)
            .map_err(|error| error.to_string())?;
        self.install_restore_journal(existing)
    }

    fn install_restore_journal(&self, existing: BTreeMap<PathBuf, bool>) -> Result<(), String> {
        let evidence = RestoreJournal {
            inode: self.inode_identity()?,
            existing,
        };
        let journal = self.restore_journal()?;
        let mut pending = tempfile::NamedTempFile::new_in(
            journal
                .parent()
                .ok_or("workspace_directory_pool_unavailable")?,
        )
        .map_err(|error| error.to_string())?;
        serde_json::to_writer(&mut pending, &evidence).map_err(|error| error.to_string())?;
        pending
            .as_file()
            .sync_all()
            .map_err(|error| error.to_string())?;
        pending
            .persist_noclobber(&journal)
            .map_err(|error| error.error.to_string())?;
        crate::workspace_directory::sync_parent(&journal).map_err(|error| error.to_string())
    }

    fn recover_restore(&self) -> Result<(), String> {
        let journal = self.restore_journal()?;
        let prior = match fs::read(&journal) {
            Ok(data) => data,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(error) => return Err(error.to_string()),
        };
        let evidence: RestoreJournal = serde_json::from_slice(&prior)
            .map_err(|_| "workspace restore journal identity rejected")?;
        let metadata = fs::symlink_metadata(&self.path).map_err(|error| error.to_string())?;
        if (metadata.dev(), metadata.ino()) != evidence.inode || !metadata.is_dir() {
            return Err("workspace restore journal identity rejected".into());
        }
        let ready = self.sibling_state("ready")?;
        match fs::remove_file(&ready) {
            Ok(()) => crate::workspace_directory::sync_parent(&ready)
                .map_err(|error| error.to_string())?,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => (),
            Err(error) => return Err(error.to_string()),
        }
        discard_partial_restore(&self.path, Path::new(""), &evidence.existing)
            .map_err(|error| error.to_string())?;
        self.finish_restore()
    }

    fn finish_restore(&self) -> Result<(), String> {
        let journal = self.restore_journal()?;
        fs::remove_file(&journal).map_err(|error| error.to_string())?;
        crate::workspace_directory::sync_parent(&journal).map_err(|error| error.to_string())
    }
}

/// Compute the owned active path before deleting the immutable container.
/// The version pool never derives a deletion path from a sandbox-provided path.
fn retired_path(facts: &serde_json::Value) -> Result<Option<PathBuf>, String> {
    let labels = &facts["Config"]["Labels"];
    if labels["centaeris.managed"] != "true"
        || labels[environment_container::WORKSPACE_BACKING_LABEL] != BACKING
    {
        return Ok(None);
    }
    let pool = Pool::configured()?.ok_or("workspace_directory_pool_unavailable")?;
    let execution = labels["centaeris.execution_id"]
        .as_str()
        .ok_or("workspace_directory_identity_invalid")?;
    let instance = labels["centaeris.instance_id"]
        .as_str()
        .ok_or("workspace_directory_identity_invalid")?;
    let identity = serde_json::to_vec(&(execution, instance))
        .map_err(|_| "workspace_directory_identity_invalid")?;
    let subpath = format!("active-{:x}", Sha256::digest(identity));
    if labels[SUBPATH_LABEL] != subpath {
        return Err("workspace_directory_identity_invalid".into());
    }
    Ok(Some(pool.root.join(subpath)))
}

fn retire_path(path: &Path) -> Result<(), String> {
    match fs::symlink_metadata(path) {
        Ok(metadata) if metadata.is_dir() => {
            fs::remove_dir_all(path).map_err(|error| error.to_string())?;
            crate::workspace_directory::sync_parent(path).map_err(|error| error.to_string())
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        _ => Err("workspace_directory_retirement_identity_rejected".into()),
    }
}

pub(crate) fn journal_retirement(
    id: &str,
    facts: Option<&serde_json::Value>,
) -> Result<(), String> {
    let Some(path) = facts.map(retired_path).transpose()?.flatten() else {
        return Ok(());
    };
    let pool = path
        .parent()
        .ok_or("workspace_directory_pool_unavailable")?;
    let journal = pool.join(format!(".retire-{id}"));
    let component = path
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or("workspace_directory_identity_invalid")?;
    let mut pending = tempfile::NamedTempFile::new_in(pool).map_err(|error| error.to_string())?;
    pending
        .write_all(component.as_bytes())
        .and_then(|_| pending.as_file().sync_all())
        .map_err(|error| error.to_string())?;
    match pending.persist_noclobber(&journal) {
        Ok(_) => {
            crate::workspace_directory::sync_parent(&journal).map_err(|error| error.to_string())
        }
        Err(error)
            if error.error.kind() == std::io::ErrorKind::AlreadyExists
                && fs::read_to_string(&journal).is_ok_and(|value| value == component) =>
        {
            Ok(())
        }
        Err(error) => Err(error.error.to_string()),
    }
}

pub(crate) fn finish_retirement(id: &str) -> Result<(), String> {
    let Some(pool) = Pool::configured()? else {
        return Ok(());
    };
    let journal = pool.root.join(format!(".retire-{id}"));
    let relative = match fs::read_to_string(&journal) {
        Ok(relative) => relative,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.to_string()),
    };
    if !relative
        .strip_prefix("active-")
        .is_some_and(|hash| hash.len() == 64 && hash.bytes().all(|byte| byte.is_ascii_hexdigit()))
    {
        return Err("workspace_directory_retirement_identity_rejected".into());
    }
    retire_path(&pool.root.join(&relative))?;
    for kind in ["ready", "restore"] {
        match fs::remove_file(pool.root.join(format!(".{kind}-{relative}"))) {
            Ok(()) => (),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => (),
            Err(error) => return Err(error.to_string()),
        }
    }
    match fs::remove_file(&journal) {
        Ok(()) => {
            crate::workspace_directory::sync_parent(&journal).map_err(|error| error.to_string())
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error.to_string()),
    }
}

pub(super) fn advertise_for(
    runner: &DockerExecutionHostRunner,
    request: reqwest::blocking::RequestBuilder,
) -> reqwest::blocking::RequestBuilder {
    // Existing protected inputs and disrupted restorations use the portable
    // helper's established in-place replacement semantics.
    if bound_workspace(runner)
        .ok()
        .flatten()
        .is_some_and(|(_, mount)| {
            fs::read_dir(mount.path).is_ok_and(|mut entries| entries.next().is_none())
        })
    {
        return advertise(request);
    }
    request
}

pub(super) fn needs_initial_restore(runner: &DockerExecutionHostRunner) -> Result<bool, String> {
    let Some((_, mount)) = bound_workspace(runner)? else {
        return Ok(false);
    };
    if mount.restore_journal()?.exists() {
        return Ok(true);
    }
    let ready = mount.sibling_state("ready")?;
    let stored = match fs::read(&ready) {
        Ok(stored) => stored,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(true),
        Err(error) => return Err(error.to_string()),
    };
    let evidence = mount.inode_identity()?;
    let observed: (u64, u64) =
        serde_json::from_slice(&stored).map_err(|_| "workspace readiness identity rejected")?;
    if evidence != observed {
        return Err("workspace readiness identity rejected".into());
    }
    Ok(false)
}

pub(super) fn confirm_admission(runner: &DockerExecutionHostRunner) -> Result<(), String> {
    if let Some((_, mount)) = bound_workspace(runner)? {
        if mount.restore_journal()?.exists() {
            return Err("workspace restore is still in progress".into());
        }
        mount.mark_ready()?;
    }
    Ok(())
}

pub(super) fn begin_portable_restore(
    runner: &DockerExecutionHostRunner,
) -> Result<Option<WorkspaceMount>, String> {
    let Some((_, mount)) = bound_workspace(runner)? else {
        return Ok(None);
    };
    mount.begin_portable_restore()?;
    Ok(Some(mount))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn interrupted_restore_discards_partial_contents_and_readiness() {
        let pool = tempfile::tempdir().unwrap();
        let path = pool.path().join("active-test");
        fs::create_dir(&path).unwrap();
        let original = path.metadata().unwrap();
        let mount = WorkspaceMount {
            path: path.clone(),
            volume: "unused".into(),
            subpath: "active-test".into(),
            guest_root: "/workspace".into(),
            owner: TreeOwner {
                uid: original.uid(),
                gid: original.gid(),
            },
        };
        mount.begin_restore().unwrap();
        fs::write(path.join("partially-installed"), b"partial").unwrap();
        mount.mark_ready().unwrap();
        assert!(mount.restore_journal().unwrap().is_file());
        mount.recover_restore().unwrap();
        assert!(fs::read_dir(&path).unwrap().next().is_none());
        assert_eq!(path.metadata().unwrap().ino(), original.ino());
        assert!(!mount.restore_journal().unwrap().exists());
        assert!(!mount.sibling_state("ready").unwrap().exists());
    }

    #[test]
    fn fresh_restore_does_not_claim_a_workspace_with_existing_inputs() {
        let pool = tempfile::tempdir().unwrap();
        let path = pool.path().join("active-test");
        fs::create_dir(&path).unwrap();
        fs::write(path.join("existing-input"), b"authorized").unwrap();
        let original = path.metadata().unwrap();
        let mount = WorkspaceMount {
            path: path.clone(),
            volume: "unused".into(),
            subpath: "active-test".into(),
            guest_root: "/workspace".into(),
            owner: TreeOwner {
                uid: original.uid(),
                gid: original.gid(),
            },
        };
        assert!(mount.begin_restore().is_err());
        assert_eq!(
            fs::read(path.join("existing-input")).unwrap(),
            b"authorized"
        );
        assert!(!mount.restore_journal().unwrap().exists());
    }

    #[test]
    fn interrupted_portable_restore_keeps_existing_protected_entries() {
        let pool = tempfile::tempdir().unwrap();
        let path = pool.path().join("active-test");
        fs::create_dir(&path).unwrap();
        let parent = path.join("inputs");
        fs::create_dir(&parent).unwrap();
        fs::write(parent.join("protected"), b"authorized").unwrap();
        let original = path.metadata().unwrap();
        let mount = WorkspaceMount {
            path: path.clone(),
            volume: "unused".into(),
            subpath: "active-test".into(),
            guest_root: "/workspace".into(),
            owner: TreeOwner {
                uid: original.uid(),
                gid: original.gid(),
            },
        };
        mount.begin_portable_restore().unwrap();
        fs::write(parent.join("partial-sibling"), b"partial").unwrap();
        fs::create_dir(path.join("partial-directory")).unwrap();
        mount.recover_restore().unwrap();
        assert_eq!(fs::read(parent.join("protected")).unwrap(), b"authorized");
        assert!(!parent.join("partial-sibling").exists());
        assert!(!path.join("partial-directory").exists());
        assert!(!mount.restore_journal().unwrap().exists());
    }
}
