//! Share the signed Docker XFS project between rootfs and workspace.

use super::{command_json_with_budget, probe::ProbeBudget, protected, HostSupervisorConfig};
use serde::{Deserialize, Serialize};
use std::fs::{self, File, OpenOptions};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

/// Compare the Runtime's open volume with the configured daemon's backing filesystem.
pub(super) fn validate_volume(
    config: &HostSupervisorConfig,
    volume: &str,
    device: u64,
    inode: u64,
    budget: &ProbeBudget<'_>,
) -> Result<(), String> {
    let endpoint = format!("unix://{}", config.docker_socket);
    let daemon = command_json_with_budget(
        &config.docker_path,
        &["--host", &endpoint, "info", "--format", "{{json .}}"],
        Some(budget),
    )?;
    if daemon["Driver"] != "overlay2" {
        return Err("workspace_directory_docker_requires_overlay2".into());
    }
    let root = daemon["DockerRootDir"]
        .as_str()
        .ok_or("workspace_directory_docker_root_missing")?;
    let volumes = command_json_with_budget(
        &config.docker_path,
        &["--host", &endpoint, "volume", "inspect", volume],
        Some(budget),
    )?;
    let mount = &volumes[0];
    if mount["Name"] != volume || mount["Driver"] != "local" {
        return Err("workspace_directory_volume_not_local".into());
    }
    let source = mount["Mountpoint"]
        .as_str()
        .ok_or("workspace_directory_volume_mount_missing")?;
    protected(Path::new(root), true)?;
    protected(Path::new(source), true)?;
    let root = open_directory(Path::new(root))
        .and_then(|file| file.metadata())
        .map_err(|e| e.to_string())?;
    let mount = open_directory(Path::new(source))
        .and_then(|file| file.metadata())
        .map_err(|e| e.to_string())?;
    if (mount.dev(), mount.ino()) != (device, inode) {
        return Err("workspace_directory_runtime_mount_mismatch".into());
    }
    if root.dev() != device {
        return Err("workspace_directory_docker_cross_device".into());
    }
    let device = format!("{}:{}", libc::major(device), libc::minor(device));
    let mountinfo = fs::read_to_string("/proc/self/mountinfo").map_err(|e| e.to_string())?;
    if !project_quota_enabled(&mountinfo, &device) {
        return Err("workspace_directory_xfs_project_quota_required".into());
    }
    Ok(())
}

fn project_quota_enabled(mountinfo: &str, device: &str) -> bool {
    mountinfo.lines().any(|line| {
        let Some((mount, superblock)) = line.split_once(" - ") else {
            return false;
        };
        let mut fields = superblock.split_whitespace();
        mount.split_whitespace().nth(2) == Some(device)
            && fields.next() == Some("xfs")
            && fields
                .nth(1)
                .is_some_and(|options| options.split(',').any(|flag| flag == "prjquota"))
    })
}

#[cfg(test)]
mod startup_tests {
    use super::project_quota_enabled;

    #[test]
    fn project_quota_requires_xfs_on_the_attested_device_with_enforcement() {
        let quota = "22 1 8:18 / /data rw - xfs /dev/sdb2 rw,attr2,prjquota";
        assert!(project_quota_enabled(quota, "8:18"));
        assert!(!project_quota_enabled(quota, "8:19"));
        assert!(!project_quota_enabled(
            &quota.replace("prjquota", "pqnoenforce"),
            "8:18"
        ));
        assert!(!project_quota_enabled(
            &quota.replace("xfs", "ext4"),
            "8:18"
        ));
    }
}

const FS_IOC_FSGETXATTR: libc::c_ulong = 0x801c_581f;
const FS_IOC_FSSETXATTR: libc::c_ulong = 0x401c_5820;
const FS_XFLAG_PROJINHERIT: u32 = 0x0000_0200;
const XFS_PROJECT_TYPE: libc::c_int = 2;
const Q_XGETQUOTA: libc::c_int = 0x5803;

#[derive(Default)]
#[repr(C)]
struct FsXAttr {
    flags: u32,
    extent_size: u32,
    extent_count: u32,
    project: u32,
    cow_extent_size: u32,
    padding: [u8; 8],
}

// The kernel reads/writes the complete 112-byte fs_disk_quota. The block
// fields are 512-byte basic blocks, independent of the allocation unit.
#[derive(Default)]
#[repr(C)]
struct DiskQuota {
    version: i8,
    flags: i8,
    mask: u16,
    id: u32,
    block_hard: u64,
    block_soft: u64,
    inode_hard: u64,
    inode_soft: u64,
    blocks: u64,
    inodes: u64,
    unused: [u64; 7],
}

impl DiskQuota {
    fn request(&mut self, file: &File, command: libc::c_int, id: u32) -> io::Result<()> {
        let command = (command << 8) | XFS_PROJECT_TYPE;
        // SAFETY: the borrowed directory fd selects the device and the
        // initialized ABI record remains live for the syscall.
        if unsafe {
            libc::syscall(
                libc::SYS_quotactl_fd,
                file.as_raw_fd(),
                command,
                id,
                self as *mut Self,
            )
        } == -1
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    fn get(file: &File, id: u32) -> io::Result<Option<Self>> {
        let mut quota = Self::default();
        if let Err(error) = quota.request(file, Q_XGETQUOTA, id) {
            if matches!(error.raw_os_error(), Some(libc::ENOENT | libc::ESRCH)) {
                return Ok(None);
            }
            return Err(error);
        }
        if quota.version != 1 || quota.flags & 2 == 0 || quota.id != id {
            return Err(io::Error::other("invalid XFS project quota receipt"));
        }
        Ok(Some(quota))
    }
}

fn attributes(file: &File) -> io::Result<FsXAttr> {
    let mut attributes = FsXAttr::default();
    // SAFETY: the kernel writes an fsxattr into the initialized ABI record.
    if unsafe { libc::ioctl(file.as_raw_fd(), FS_IOC_FSGETXATTR as _, &mut attributes) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(attributes)
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct WorkspaceProject {
    path: PathBuf,
    dev: u64,
    inode: u64,
    project: u32,
}

impl WorkspaceProject {
    pub(super) fn observe(container: &serde_json::Value) -> Result<Option<Self>, String> {
        if container["Config"]["Labels"]["centaeris.workspace_backing"] != "xfsDirectory" {
            return Ok(None);
        }
        let invalid = || "workspace_xfs_project_attestation_failed".to_string();
        let subpath = container["Config"]["Labels"]["centaeris.workspace_directory"]
            .as_str()
            .and_then(|value| value.strip_prefix("active-"))
            .filter(|value| value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit()))
            .map(|hash| format!("active-{hash}"))
            .ok_or_else(invalid)?;
        let configured = container["HostConfig"]["Mounts"]
            .as_array()
            .and_then(|mounts| {
                mounts.iter().find(|mount| {
                    mount["Type"] == "volume" && mount["VolumeOptions"]["Subpath"] == subpath
                })
            })
            .ok_or_else(invalid)?;
        let observed = container["Mounts"]
            .as_array()
            .and_then(|mounts| {
                mounts.iter().find(|mount| {
                    mount["Type"] == "volume"
                        && mount["Name"] == configured["Source"]
                        && mount["Destination"] == configured["Target"]
                        && mount["RW"] == true
                })
            })
            .ok_or_else(invalid)?;
        let source = Path::new(observed["Source"].as_str().ok_or_else(invalid)?);
        let path = if source.ends_with(&subpath) {
            source.to_path_buf()
        } else if source.ends_with("_data") {
            source.join(&subpath)
        } else {
            return Err(invalid());
        };
        if !path.is_absolute() || container["GraphDriver"]["Name"] != "overlay2" {
            return Err(invalid());
        }
        protected(path.parent().ok_or_else(invalid)?, true)?;
        let source = open_directory(&path).map_err(|_| invalid())?;
        let source_metadata = source.metadata().map_err(|_| invalid())?;
        let upper = Path::new(
            container["GraphDriver"]["Data"]["UpperDir"]
                .as_str()
                .ok_or_else(invalid)?,
        );
        protected(upper, true)?;
        let upper = open_directory(upper).map_err(|_| invalid())?;
        if upper.metadata().map_err(|_| invalid())?.dev() != source_metadata.dev() {
            return Err("workspace_xfs_project_cross_device".into());
        }
        let upper_attrs = attributes(&upper).map_err(|_| invalid())?;
        let signed = container["HostConfig"]["StorageOpt"]["size"]
            .as_str()
            .and_then(|bytes| bytes.parse::<u64>().ok())
            .ok_or_else(invalid)?;
        let project = upper_attrs.project;
        let quota = DiskQuota::get(&upper, project)
            .map_err(|_| invalid())?
            .ok_or_else(invalid)?;
        if project == 0
            || signed < 512
            || quota.block_hard != signed / 512
            || quota.block_hard == 0
            || upper_attrs.flags & FS_XFLAG_PROJINHERIT == 0
        {
            return Err(invalid());
        }
        Ok(Some(Self {
            path,
            dev: source_metadata.dev(),
            inode: source_metadata.ino(),
            project,
        }))
    }

    pub(super) fn attach(&self) -> Result<(), String> {
        let invalid = || "workspace_xfs_project_attachment_failed".to_string();
        let directory = open_directory(&self.path).map_err(|_| invalid())?;
        let metadata = directory.metadata().map_err(|_| invalid())?;
        if (metadata.dev(), metadata.ino()) != (self.dev, self.inode) {
            return Err(invalid());
        }
        let mut attrs = attributes(&directory).map_err(|_| invalid())?;
        if attrs.project == self.project && attrs.flags & FS_XFLAG_PROJINHERIT != 0 {
            return Ok(());
        }
        if attrs.project != 0
            || fs::read_dir(&self.path)
                .map_err(|_| invalid())?
                .next()
                .is_some()
        {
            return Err(invalid());
        }
        attrs.project = self.project;
        attrs.flags |= FS_XFLAG_PROJINHERIT;
        // SAFETY: this descriptor refers to the attested empty workspace inode
        // and the initialized fsxattr remains live through the ioctl.
        if unsafe { libc::ioctl(directory.as_raw_fd(), FS_IOC_FSSETXATTR as _, &attrs) } != 0 {
            return Err(invalid());
        }
        let observed = attributes(&directory).map_err(|_| invalid())?;
        if observed.project != self.project || observed.flags & FS_XFLAG_PROJINHERIT == 0 {
            return Err(invalid());
        }
        directory.sync_all().map_err(|_| invalid())
    }
}

fn open_directory(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(path)
}
