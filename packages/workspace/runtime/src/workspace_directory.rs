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
                self.file(&source_path, &destination_path)?;
            } else if metadata.file_type().is_symlink() {
                let target = fs::read_link(&source_path)?;
                let target_bytes = target.as_os_str().as_encoded_bytes();
                if target_bytes.is_empty() || target_bytes.len() > 4096 || target.to_str().is_none()
                {
                    return Err(invalid("workspace symlink target is invalid"));
                }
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

    fn file(&mut self, source: &Path, destination: &Path) -> io::Result<()> {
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
        let output = OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(destination)?;
        // SAFETY: both owned descriptors remain open for the Linux FICLONE ioctl.
        if unsafe { libc::ioctl(output.as_raw_fd(), FICLONE, source.as_raw_fd()) } == -1 {
            return Err(io::Error::last_os_error());
        }
        let mode = if metadata.mode() & 0o111 == 0 {
            0o644
        } else {
            0o755
        };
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
    ) -> io::Result<Option<VersionReceipt>> {
        let stage = tempfile::Builder::new()
            .prefix(".stage-")
            .tempdir_in(&self.root)?;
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
            version: version_id()?,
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
        let installed = self.root.join(&receipt.version);
        rename_new(stage.path(), &installed)?;
        sync_parent(&installed)?;
        Ok(Some(receipt))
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
        let stored = VersionReceipt::decode(
            OpenOptions::new()
                .read(true)
                .custom_flags(libc::O_NOFOLLOW)
                .open(fd_path(&opened).join("receipt"))?,
        )?;
        if stored != *receipt {
            return Err(invalid("workspace directory receipt mismatch"));
        }
        let _read_pin = DirectoryReadPin::lock(&opened)?;
        let stats = clone_tree(
            &fd_path(&opened).join("tree"),
            target,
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
        sync_parent(target)
    }
}

struct DirectoryReadPin<'a>(&'a File);

impl<'a> DirectoryReadPin<'a> {
    fn lock(directory: &'a File) -> io::Result<Self> {
        // SAFETY: directory is a live descriptor into the trusted immutable version.
        if unsafe { libc::flock(directory.as_raw_fd(), libc::LOCK_SH) } != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self(directory))
    }
}

impl Drop for DirectoryReadPin<'_> {
    fn drop(&mut self) {
        // SAFETY: the DirectoryReadPin borrows the live locked descriptor.
        unsafe { libc::flock(self.0.as_raw_fd(), libc::LOCK_UN) };
    }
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
