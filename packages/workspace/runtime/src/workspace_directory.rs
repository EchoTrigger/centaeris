//! Linux workspace directories on one reflink-capable storage device.

use std::collections::{BTreeSet, HashMap};
use std::fs::{self, File, Metadata, OpenOptions, Permissions};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::mpsc::{self, Receiver, SyncSender};
use std::sync::{Arc, Condvar, LazyLock, Mutex};

const WORKSPACE_SYNC_WORKERS: usize = 4;
const DEVICE_SYNC_PERMITS: usize = 32;
const FICLONE: libc::c_ulong = 0x4004_9409;
const EMPTY_V2_MANIFEST: usize =
    br#"{"schema":"workspace.snapshot.v2","files":[],"directories":[],"symlinks":[]}"#.len();
const TAR_END_BYTES: u64 = 1024;

static DEVICES: LazyLock<Mutex<HashMap<u64, Arc<DeviceSync>>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

#[derive(Default)]
struct DeviceSync {
    active: Mutex<usize>,
    available: Condvar,
}

struct SyncPermit<'a>(&'a DeviceSync);

impl DeviceSync {
    fn for_device(device: u64) -> Arc<Self> {
        DEVICES
            .lock()
            .unwrap_or_else(|err| err.into_inner())
            .entry(device)
            .or_default()
            .clone()
    }

    fn acquire(&self) -> SyncPermit<'_> {
        let active = self.active.lock().unwrap_or_else(|err| err.into_inner());
        let mut active = self
            .available
            .wait_while(active, |count| *count == DEVICE_SYNC_PERMITS)
            .unwrap_or_else(|err| err.into_inner());
        *active += 1;
        SyncPermit(self)
    }

    fn sync(&self, file: &File) -> io::Result<()> {
        let _permit = self.acquire();
        file.sync_all()
    }
}

impl Drop for SyncPermit<'_> {
    fn drop(&mut self) {
        let mut active = self.0.active.lock().unwrap_or_else(|err| err.into_inner());
        *active -= 1;
        self.0.available.notify_one();
    }
}

#[derive(Clone, Copy)]
pub(crate) struct TreeOwner {
    pub uid: u32,
    pub gid: u32,
}

#[derive(Clone, Copy)]
pub(crate) struct TreeBudget {
    pub expanded_bytes: u64,
    pub nodes: u32,
}

#[derive(Debug, Default, Eq, PartialEq)]
pub(crate) struct TreeStats {
    pub expanded_bytes: u64,
    pub nodes: u32,
}

/// Clone a quiescent workspace into an exclusively owned, empty staging
/// directory. The caller assigns its XFS quota and publishes only on success.
/// No path supplied by the sandbox may act as a symlink during traversal.
pub(crate) fn clone_tree(
    source: &Path,
    staging: &Path,
    source_uid: u32,
    destination_owner: TreeOwner,
    protected_inputs: &BTreeSet<String>,
    budget: TreeBudget,
) -> io::Result<TreeStats> {
    let source = open_directory(source)?;
    let destination = open_directory(staging)?;
    let device = destination.metadata()?.dev();
    require_same_device(&source.metadata()?, device)?;
    if fs::read_dir(fd_path(&destination))?.next().is_some() {
        return Err(invalid("workspace clone staging directory is not empty"));
    }
    let sync = DeviceSync::for_device(device);
    std::thread::scope(|scope| {
        let (receipt, results) = mpsc::channel();
        let workers = std::array::from_fn(|_| {
            let (jobs, incoming) = mpsc::sync_channel::<File>(1);
            let receipt = receipt.clone();
            let sync = &sync;
            scope.spawn(move || {
                for file in incoming {
                    if receipt.send(sync.sync(&file)).is_err() {
                        break;
                    }
                }
            });
            jobs
        });
        drop(receipt);
        let mut clone = TreeClone {
            manifest_bytes: EMPTY_V2_MANIFEST,
            tar_payload_bytes: TAR_END_BYTES,
            device,
            source_uid,
            destination_owner,
            protected_inputs,
            budget,
            stats: TreeStats::default(),
            sync: &sync,
            workers,
            results,
            pending: 0,
            next_worker: 0,
        };
        clone.directory(&source, &destination, "")?;
        clone.finish_files()?;
        set_owner(&destination, destination_owner)?;
        sync.sync(&destination)?;
        Ok(clone.stats)
    })
}

/// Synchronize the directory entry after installing or removing a completed tree.
pub(crate) fn sync_parent(path: &Path) -> io::Result<()> {
    let directory = open_directory(
        path.parent()
            .ok_or_else(|| invalid("workspace parent missing"))?,
    )?;
    DeviceSync::for_device(directory.metadata()?.dev()).sync(&directory)
}

struct TreeClone<'a> {
    device: u64,
    source_uid: u32,
    destination_owner: TreeOwner,
    protected_inputs: &'a BTreeSet<String>,
    budget: TreeBudget,
    stats: TreeStats,
    manifest_bytes: usize,
    tar_payload_bytes: u64,
    sync: &'a DeviceSync,
    workers: [SyncSender<File>; WORKSPACE_SYNC_WORKERS],
    results: Receiver<io::Result<()>>,
    pending: usize,
    next_worker: usize,
}

impl TreeClone<'_> {
    fn directory(&mut self, source: &File, destination: &File, prefix: &str) -> io::Result<()> {
        for entry in fs::read_dir(fd_path(source))? {
            let entry = entry?;
            let name = entry
                .file_name()
                .into_string()
                .map_err(|_| invalid("workspace path is not UTF-8"))?;
            let relative = if prefix.is_empty() {
                name.clone()
            } else {
                format!("{prefix}/{name}")
            };
            super::docker_execution_host::validate_workspace_snapshot_path(&relative)
                .map_err(invalid)?;
            let source_path = fd_path(source).join(&name);
            let destination_path = fd_path(destination).join(&name);
            let metadata = fs::symlink_metadata(&source_path)?;
            require_same_device(&metadata, self.device)?;
            if self.protected_inputs.contains(&relative) {
                if !metadata.is_file() || metadata.uid() != 0 || metadata.nlink() != 1 {
                    return Err(invalid("registered workspace input is unsafe"));
                }
                continue;
            }
            self.count_node()?;
            if metadata.is_dir() {
                self.reserve_portable(&relative, 0)?;
                let source_child = open_directory(&source_path)?;
                require_same_device(&source_child.metadata()?, self.device)?;
                fs::create_dir(&destination_path)?;
                let destination_child = open_directory(&destination_path)?;
                self.directory(&source_child, &destination_child, &relative)?;
                self.finish_files()?;
                destination_child.set_permissions(Permissions::from_mode(0o755))?;
                set_owner(&destination_child, self.destination_owner)?;
                self.sync.sync(&destination_child)?;
            } else if metadata.is_file() {
                self.file(&source_path, &destination_path, &relative)?;
            } else if metadata.file_type().is_symlink() {
                let target = fs::read_link(&source_path)?;
                let target_bytes = target.as_os_str().as_encoded_bytes();
                if target_bytes.is_empty() || target_bytes.len() > 4096 || target.to_str().is_none()
                {
                    return Err(invalid("workspace symlink target is invalid"));
                }
                let symlink = hosted_execution::protocol::SandboxWorkspaceSnapshotSymlink {
                    path: relative,
                    target: target
                        .to_str()
                        .ok_or_else(|| invalid("workspace symlink target is invalid"))?
                        .into(),
                };
                self.reserve_portable(&symlink, 0)?;
                std::os::unix::fs::symlink(&target, &destination_path)?;
                std::os::unix::fs::lchown(
                    &destination_path,
                    Some(self.destination_owner.uid),
                    Some(self.destination_owner.gid),
                )?;
            } else {
                return Err(invalid(
                    "workspace snapshot does not support this node type",
                ));
            }
        }
        Ok(())
    }

    fn file(&mut self, source: &Path, destination: &Path, relative: &str) -> io::Result<()> {
        let source = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(source)?;
        let metadata = source.metadata()?;
        require_same_device(&metadata, self.device)?;
        if !metadata.is_file() || metadata.uid() != self.source_uid || metadata.nlink() != 1 {
            return Err(invalid("workspace snapshot source is unsafe"));
        }
        self.stats.expanded_bytes = self
            .stats
            .expanded_bytes
            .checked_add(metadata.len())
            .filter(|bytes| *bytes <= self.budget.expanded_bytes)
            .ok_or_else(|| invalid("workspace snapshot byte budget exceeded"))?;
        let executable = metadata.mode() & 0o111 != 0;
        let entry = hosted_execution::protocol::SandboxWorkspaceSnapshotFile {
            path: relative.to_owned(),
            size_bytes: metadata.len(),
            sha256: format!("sha256:{:064x}", 0),
            executable,
        };
        let tar_path_bytes = ("workspace/".len() + relative.len()) as u64;
        let long_name = if tar_path_bytes > 100 {
            512 + tar_block_bytes(tar_path_bytes + 1)
        } else {
            0
        };
        self.reserve_portable(&entry, 512 + long_name + tar_block_bytes(metadata.len()))?;
        let output = OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(destination)?;
        reflink(&source, &output)?;
        let mode = if !executable { 0o644 } else { 0o755 };
        output.set_permissions(Permissions::from_mode(mode))?;
        set_owner(&output, self.destination_owner)?;
        self.workers[self.next_worker]
            .send(output)
            .map_err(|_| io::Error::other("workspace sync worker closed"))?;
        self.next_worker = (self.next_worker + 1) % WORKSPACE_SYNC_WORKERS;
        self.pending += 1;
        if self.pending == WORKSPACE_SYNC_WORKERS * 2 {
            self.finish_file()?;
        }
        Ok(())
    }

    fn reserve_portable(&mut self, node: &impl serde::Serialize, tar_bytes: u64) -> io::Result<()> {
        let node_bytes = serde_json::to_vec(node).map_err(io::Error::other)?.len();
        // Allow a comma for every node, including the first. The small
        // overestimate keeps archive validation a strict subset of capture.
        self.manifest_bytes += node_bytes + 1;
        self.tar_payload_bytes = self.tar_payload_bytes.saturating_add(tar_bytes);
        let limit = hosted_execution::host_supervisor::HELPER_STREAM_LIMIT;
        let archive_input = self
            .tar_payload_bytes
            .saturating_add(512 + tar_block_bytes(self.manifest_bytes as u64));
        if self.manifest_bytes > 1024 * 1024
            || self
                .stats
                .expanded_bytes
                .saturating_add(4 + self.manifest_bytes as u64)
                > limit
            || usize::try_from(archive_input).map_or(true, |bytes| {
                zstd::zstd_safe::compress_bound(bytes) as u64 > limit
            })
        {
            return Err(invalid(
                "workspace snapshot exceeds portable archive budget",
            ));
        }
        Ok(())
    }

    fn count_node(&mut self) -> io::Result<()> {
        self.stats.nodes = self
            .stats
            .nodes
            .checked_add(1)
            .filter(|count| *count <= self.budget.nodes)
            .ok_or_else(|| invalid("workspace snapshot node budget exceeded"))?;
        Ok(())
    }

    fn finish_file(&mut self) -> io::Result<()> {
        self.pending -= 1;
        self.results
            .recv()
            .map_err(|_| io::Error::other("workspace sync worker closed"))?
    }

    fn finish_files(&mut self) -> io::Result<()> {
        while self.pending != 0 {
            self.finish_file()?;
        }
        Ok(())
    }
}

fn tar_block_bytes(bytes: u64) -> u64 {
    bytes.div_ceil(512).saturating_mul(512)
}

fn require_same_device(metadata: &Metadata, device: u64) -> io::Result<()> {
    if metadata.dev() != device {
        return Err(io::Error::from_raw_os_error(libc::EXDEV));
    }
    Ok(())
}

fn open_directory(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(path)
}

fn fd_path(file: &File) -> PathBuf {
    Path::new("/proc/self/fd").join(file.as_raw_fd().to_string())
}

fn set_owner(file: &File, owner: TreeOwner) -> io::Result<()> {
    let current = file.metadata()?;
    if (current.uid(), current.gid()) != (owner.uid, owner.gid) {
        std::os::unix::fs::fchown(file, Some(owner.uid), Some(owner.gid))?;
    }
    Ok(())
}

fn invalid(reason: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason.into())
}

const RECEIPT_LIMIT: u64 = 4096;
const DIRECTORY_RECEIPT_SCHEMA: &str = "runtime.workspace.directory.v1";

/// The sealed identity travels through the existing PostgreSQL publication fence.
/// The directory stays private to the trusted storage pool and is never mounted in
/// the sandbox. A restore always creates a new writable tree.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct VersionReceipt {
    schema: String,
    pool: String,
    version: String,
    pub expanded_size_bytes: u64,
    pub file_count: u32,
}

impl VersionReceipt {
    pub(crate) fn decode(path: impl io::Read) -> io::Result<Self> {
        let mut reader = path.take(RECEIPT_LIMIT + 1);
        let mut bytes = Vec::new();
        reader.read_to_end(&mut bytes)?;
        if bytes.len() as u64 > RECEIPT_LIMIT {
            return Err(invalid("workspace directory receipt exceeds its budget"));
        }
        let receipt: Self = serde_json::from_slice(&bytes).map_err(io::Error::other)?;
        if receipt.schema != DIRECTORY_RECEIPT_SCHEMA
            || !valid_component(&receipt.pool)
            || !valid_component(&receipt.version)
        {
            return Err(invalid("workspace directory receipt is invalid"));
        }
        Ok(receipt)
    }

    pub(crate) fn encode(&self) -> io::Result<Vec<u8>> {
        serde_json::to_vec(self).map_err(io::Error::other)
    }
}

#[derive(Clone)]
pub(crate) struct DirectoryVersions {
    root: PathBuf,
    pool: String,
}

pub(crate) struct SealedDirectoryVersion {
    pub receipt: VersionReceipt,
    pub pin: File,
}

impl DirectoryVersions {
    /// Both Runtime and API must address this same trusted, private XFS pool.
    pub(crate) fn open(root: &Path, pool: &str) -> io::Result<Self> {
        if !valid_component(pool)
            || !root.is_absolute()
            || root.canonicalize()? != root
            || root == Path::new("/")
        {
            return Err(invalid("workspace version pool is invalid"));
        }
        let directory = open_directory(root)?;
        let metadata = directory.metadata()?;
        if metadata.uid() != 0 || metadata.mode() & 0o022 != 0 {
            return Err(invalid(
                "workspace version pool is writable outside Runtime",
            ));
        }
        require_xfs(&directory)?;
        let root = root.join(pool);
        match fs::create_dir(&root) {
            Ok(()) => sync_parent(&root)?,
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => (),
            Err(error) => return Err(error),
        }
        let directory = open_directory(&root)?;
        let metadata = directory.metadata()?;
        if metadata.uid() != 0 || metadata.mode() & 0o022 != 0 {
            return Err(invalid(
                "workspace version pool is writable outside Runtime",
            ));
        }
        Ok(Self {
            root,
            pool: pool.to_owned(),
        })
    }

    /// Install an immutable directory and durable receipt. PostgreSQL still
    /// decides whether the caller can advance the Session head to this version.
    pub(crate) fn publish(
        &self,
        source: &Path,
        source_uid: u32,
        protected_inputs: &BTreeSet<String>,
        budget: TreeBudget,
        preservation_id: Option<&str>,
    ) -> io::Result<Option<SealedDirectoryVersion>> {
        let version = match preservation_id {
            Some(id) if valid_component(id) => id.to_owned(),
            Some(_) => return Err(invalid("invalid workspace preservation identity")),
            None => version_id()?,
        };
        let installed = self.root.join(&version);
        if preservation_id.is_some() {
            match self.reopen(&installed, &version) {
                Ok(version) => return Ok(Some(version)),
                Err(error) if error.kind() == io::ErrorKind::NotFound => (),
                Err(error) => return Err(error),
            }
        }
        let stage = tempfile::Builder::new()
            .prefix(".stage-")
            .tempdir_in(&self.root)?;
        let pin = open_directory(stage.path())?;
        pin_directory(&pin)?;
        let root_owner = TreeOwner { uid: 0, gid: 0 };
        let tree = stage.path().join("tree");
        fs::create_dir(&tree)?;
        open_directory(&tree)?.set_permissions(Permissions::from_mode(0o700))?;
        let stats = clone_tree(
            source,
            &tree,
            source_uid,
            root_owner,
            protected_inputs,
            budget,
        )?;
        if stats.nodes == 0 {
            return Ok(None);
        }
        let receipt = VersionReceipt {
            schema: DIRECTORY_RECEIPT_SCHEMA.to_owned(),
            pool: self.pool.clone(),
            version: version.clone(),
            expanded_size_bytes: stats.expanded_bytes,
            file_count: stats.nodes,
        };
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(stage.path().join("receipt"))?;
        file.write_all(&receipt.encode()?)?;
        let device = DeviceSync::for_device(file.metadata()?.dev());
        device.sync(&file)?;
        device.sync(&open_directory(stage.path())?)?;
        match rename_new(stage.path(), &installed) {
            Ok(()) => (),
            Err(error)
                if error.kind() == io::ErrorKind::AlreadyExists && preservation_id.is_some() =>
            {
                return self.reopen(&installed, &version).map(Some);
            }
            Err(error) => return Err(error),
        }
        sync_parent(&installed)?;
        Ok(Some(SealedDirectoryVersion { receipt, pin }))
    }

    fn reopen(&self, directory: &Path, version: &str) -> io::Result<SealedDirectoryVersion> {
        let pin = open_directory(directory)?;
        pin_directory(&pin)?;
        let receipt = VersionReceipt::decode(
            OpenOptions::new()
                .read(true)
                .custom_flags(libc::O_NOFOLLOW)
                .open(fd_path(&pin).join("receipt"))?,
        )?;
        if receipt.pool != self.pool || receipt.version != version {
            return Err(invalid("workspace preservation receipt identity mismatch"));
        }
        sync_parent(directory)?;
        Ok(SealedDirectoryVersion { receipt, pin })
    }

    /// Clone the authenticated version into a new, empty, independently
    /// writable tree. The caller excludes agent execution until it can
    /// expose the complete result.
    pub(crate) fn restore(
        &self,
        receipt: &VersionReceipt,
        target: &Path,
        owner: TreeOwner,
        budget: TreeBudget,
    ) -> io::Result<()> {
        if receipt.pool != self.pool || !valid_component(&receipt.version) {
            return Err(io::Error::from_raw_os_error(libc::EXDEV));
        }
        let version = self.root.join(&receipt.version);
        let opened = open_directory(&version)?;
        pin_directory(&opened)?;
        let stored = VersionReceipt::decode(
            OpenOptions::new()
                .read(true)
                .custom_flags(libc::O_NOFOLLOW)
                .open(fd_path(&opened).join("receipt"))?,
        )?;
        if stored != *receipt {
            return Err(invalid("workspace directory receipt mismatch"));
        }
        if fs::read_dir(target)?.next().is_some() {
            return Err(invalid(
                "workspace reflink restore requires a fresh writable tree",
            ));
        }
        // Materialize inside the destination project before exposing any file.
        // The Runtime activity gate excludes guest reads and writes.
        let stage = tempfile::Builder::new()
            .prefix(".restore-")
            .tempdir_in(target)?;
        let stats = clone_tree(
            &fd_path(&opened).join("tree"),
            stage.path(),
            0,
            owner,
            &BTreeSet::new(),
            budget,
        )?;
        if stats.expanded_bytes != receipt.expanded_size_bytes || stats.nodes != receipt.file_count
        {
            return Err(invalid(
                "workspace directory contents do not match its receipt",
            ));
        }
        let mut installed = Vec::new();
        for entry in fs::read_dir(stage.path())? {
            let from = entry?.path();
            let name = from
                .file_name()
                .ok_or_else(|| invalid("workspace restore entry is invalid"))?;
            let destination = target.join(name);
            if let Err(error) = rename_new(&from, &destination) {
                for previous in installed.into_iter().rev() {
                    let previous: PathBuf = previous;
                    if let Some(name) = previous.file_name() {
                        fs::rename(&previous, stage.path().join(name))?;
                    }
                }
                return Err(error);
            }
            installed.push(destination);
        }
        stage.close()?;
        let target = open_directory(target)?;
        DeviceSync::for_device(target.metadata()?.dev()).sync(&target)
    }
}

fn pin_directory(directory: &File) -> io::Result<()> {
    // SAFETY: the borrowed descriptor stays open for the flock operation
    // and afterwards for as long as the caller owns the version pin.
    if unsafe { libc::flock(directory.as_raw_fd(), libc::LOCK_SH) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn valid_component(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && value
            .bytes()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-')
}

fn version_id() -> io::Result<String> {
    use ring::rand::SecureRandom;
    let mut bytes = [0_u8; 16];
    ring::rand::SystemRandom::new()
        .fill(&mut bytes)
        .map_err(|_| io::Error::other("workspace version identity unavailable"))?;
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

pub(crate) fn probe_reflink(active: &Path, versions: &Path) -> io::Result<()> {
    let active_directory = open_directory(active)?;
    require_xfs(&active_directory)?;
    let versions_directory = open_directory(versions)?;
    require_same_device(
        &versions_directory.metadata()?,
        active_directory.metadata()?.dev(),
    )?;
    let mut source = tempfile::tempfile_in(fd_path(&active_directory))?;
    source.write_all(b"centaeris")?;
    let destination = tempfile::tempfile_in(fd_path(&versions_directory))?;
    reflink(&source, &destination)
}

fn reflink(source: &File, destination: &File) -> io::Result<()> {
    // SAFETY: both borrowed descriptors remain open, and FICLONE takes the source fd by value.
    if unsafe { libc::ioctl(destination.as_raw_fd(), FICLONE as _, source.as_raw_fd()) } == -1 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn require_xfs(file: &File) -> io::Result<()> {
    let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: fstatfs initializes the pointed-to struct on success.
    if unsafe { libc::fstatfs(file.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: a successful fstatfs populated the struct.
    if unsafe { stat.assume_init() }.f_type != libc::XFS_SUPER_MAGIC {
        return Err(invalid("workspace directory store requires XFS"));
    }
    Ok(())
}

fn rename_new(source: &Path, target: &Path) -> io::Result<()> {
    let source = std::ffi::CString::new(source.as_os_str().as_encoded_bytes())?;
    let target = std::ffi::CString::new(target.as_os_str().as_encoded_bytes())?;
    // SAFETY: both path buffers are NUL-terminated and remain live for renameat2.
    if unsafe {
        libc::renameat2(
            libc::AT_FDCWD,
            source.as_ptr(),
            libc::AT_FDCWD,
            target.as_ptr(),
            libc::RENAME_NOREPLACE,
        )
    } != 0
    {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn identity(path: &Path) -> TreeOwner {
        let metadata = path.metadata().unwrap();
        TreeOwner {
            uid: metadata.uid(),
            gid: metadata.gid(),
        }
    }

    #[test]
    fn refuses_destination_with_prior_files() {
        let source = tempfile::tempdir().unwrap();
        let staging = tempfile::tempdir().unwrap();
        fs::write(staging.path().join("already-published"), b"prior").unwrap();
        let owner = identity(staging.path());
        let outcome = clone_tree(
            source.path(),
            staging.path(),
            owner.uid,
            owner,
            &BTreeSet::new(),
            TreeBudget {
                expanded_bytes: 64,
                nodes: 16,
            },
        );
        assert_eq!(outcome.unwrap_err().kind(), io::ErrorKind::InvalidData);
        assert_eq!(
            fs::read(staging.path().join("already-published")).unwrap(),
            b"prior"
        );
    }

    #[test]
    #[ignore = "requires a disposable XFS directory and the root workspace controller"]
    fn quiescent_tree_clones_and_restores_on_xfs() {
        let root = std::env::var_os("CENTAERIS_VALIDATION_XFS_DIR")
            .expect("provide a disposable real XFS validation directory");
        let source = tempfile::tempdir_in(&root).unwrap();
        let version = tempfile::tempdir_in(&root).unwrap();
        let restore = tempfile::tempdir_in(&root).unwrap();
        let owner = identity(source.path());
        fs::create_dir(source.path().join("empty")).unwrap();
        let file = source.path().join("command");
        fs::write(&file, b"original").unwrap();
        fs::set_permissions(&file, Permissions::from_mode(0o700)).unwrap();
        std::os::unix::fs::symlink("command", source.path().join("link")).unwrap();
        fs::write(source.path().join("projected"), b"temporary").unwrap();
        let protected = BTreeSet::from(["projected".into()]);
        let budget = TreeBudget {
            expanded_bytes: 64,
            nodes: 16,
        };
        assert_eq!(
            clone_tree(
                source.path(),
                version.path(),
                owner.uid,
                owner,
                &protected,
                budget
            )
            .unwrap(),
            TreeStats {
                expanded_bytes: 8,
                nodes: 3
            },
        );
        sync_parent(version.path()).unwrap();
        fs::write(&file, b"changed!").unwrap();
        clone_tree(
            version.path(),
            restore.path(),
            owner.uid,
            owner,
            &BTreeSet::new(),
            budget,
        )
        .unwrap();
        assert_eq!(fs::read(restore.path().join("link")).unwrap(), b"original");
        assert_eq!(
            fs::metadata(restore.path().join("command")).unwrap().mode() & 0o777,
            0o755
        );
        assert!(restore.path().join("empty").is_dir());
        assert!(!restore.path().join("projected").exists());
    }
}
