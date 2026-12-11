//! Share the signed Docker XFS project between rootfs and workspace.

use super::protected;
use serde::{Deserialize, Serialize};
use std::fs::{self, File, OpenOptions};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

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
