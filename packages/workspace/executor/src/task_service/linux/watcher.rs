//! An instance-owned OCI sidecar with a supervisor-held lifetime pipe.
use super::{launcher::OciTarget, trusted::helper_process};
use crate::host_supervisor::{linux::commands, HostOciRuntime};
use crate::protocol::WORKSPACE_WATCH_READY_PREFIX;
use std::{
    fs::{self, OpenOptions},
    io::{self, Read},
    os::{
        fd::AsRawFd,
        unix::{fs::OpenOptionsExt, process::CommandExt},
    },
    process::{Command, Stdio},
    time::{Duration, Instant},
};

/// State under the instance's existing Start/helper admission fence.
#[derive(Default)]
pub(super) struct Admission {
    failed: bool,
}

impl Admission {
    pub(super) fn check(&self) -> Result<(), String> {
        if self.failed {
            return Err("workspace_watcher_startup_failed".into());
        }
        Ok(())
    }
}

/// Reuse the bounded request worker. Only the early receipt runs inside the
/// admission fence, so the first dispatch cannot race watcher installation.
pub(super) fn finish_preparation(
    mut admission: std::sync::MutexGuard<'_, Admission>,
    early_reply: bool,
    reply: impl FnOnce() -> Result<(), String>,
    start: impl FnOnce() -> Result<(), String>,
) -> Result<(), String> {
    let install = || match start() {
        Ok(()) => admission.failed = false,
        Err(reason) => {
            // Synchronous preparation preserves its conservative Unknown fallback.
            admission.failed |= early_reply;
            eprintln!("workspace generation watcher startup failed: {reason}");
        }
    };
    if early_reply {
        // A failed send still leaves the same instance-owned initialization
        // obligation. An idempotent retry must not race or launch another watcher.
        let result = reply();
        install();
        result
    } else {
        install();
        drop(admission);
        reply()
    }
}

pub(super) struct WorkspaceWatcher {
    child: commands::OwnedChild,
    epoch: String,
}

impl WorkspaceWatcher {
    pub(super) fn start(target: &OciTarget) -> Result<Self, String> {
        let binary = target
            .helper_binary
            .as_ref()
            .ok_or("host_helper_not_configured")?;
        let process = helper_process(
            &target.process,
            &["workspace-watch-supervised".into()],
            true,
        )?;
        let gate = commands::instance_gate(
            &target.runtime_path,
            &target.runtime_root,
            &target.container_id,
        );
        let _commands = gate.lock().map_err(|_| "host_command_failed")?;
        target.verify_identity()?;

        let spec = target.launch_root.join("workspace-watch.process.json");
        let mut file = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&spec)
            .map_err(|_| "workspace_watcher_process_spec_unavailable")?;
        let result = (|| {
            serde_json::to_writer(&mut file, &process)
                .map_err(|_| "workspace_watcher_process_spec_unavailable")?;
            let mut command = Command::new(&target.runtime_path);
            command
                .arg("--root")
                .arg(&target.runtime_root)
                .arg("exec")
                .arg("--process")
                .arg(&spec);
            match target.runtime {
                HostOciRuntime::Runsc => {
                    command.args(["--exec-fd", "3", "--pass-fd", "3:3"]);
                }
                HostOciRuntime::Runc => {
                    command.args(["--preserve-fds", "1"]);
                }
            }
            let fd = binary.file.as_raw_fd();
            // SAFETY: the verified sealed binary remains open throughout spawn.
            // Only async-signal-safe syscalls run between fork and exec.
            unsafe {
                command.pre_exec(move || {
                    if libc::dup2(fd, 3) < 0 || libc::fcntl(3, libc::F_SETFD, 0) < 0 {
                        return Err(io::Error::last_os_error());
                    }
                    Ok(())
                });
            }
            command
                .arg(&target.container_id)
                .env_clear()
                .env("PATH", "/usr/sbin:/usr/bin:/sbin:/bin")
                .stdin(Stdio::piped())
                .stdout(Stdio::piped());
            let mut child = commands::OwnedChild::spawn(&mut command)
                .map_err(|_| "workspace_watcher_launch_failed")?;
            let result = (|| {
                let output = child
                    .stdout
                    .take()
                    .ok_or("workspace_watcher_startup_unknown")?;
                let epoch = wait_for_ready(output, Instant::now() + Duration::from_secs(5))?;
                target.verify_identity()?;
                Ok(epoch)
            })();
            match result {
                Ok(epoch) => Ok(Self { child, epoch }),
                Err(reason) => {
                    child.stdin.take();
                    Err(reason)
                }
            }
        })();
        let _ = fs::remove_file(spec);
        result
    }

    pub(super) fn live_epoch(&mut self) -> Option<&str> {
        matches!(self.child.try_wait(), Ok(None)).then_some(self.epoch.as_str())
    }
}

impl Drop for WorkspaceWatcher {
    fn drop(&mut self) {
        // EOF revokes both the guest watcher and its socket. The child owner
        // keeps responsibility for reaping the attached OCI command.
        self.child.stdin.take();
    }
}

fn wait_for_ready(mut output: impl Read + AsRawFd, deadline: Instant) -> Result<String, String> {
    let mut ready = [0; WORKSPACE_WATCH_READY_PREFIX.len() + 36 + 1];
    let mut received = 0;
    while received < ready.len() {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err("workspace_watcher_startup_timeout".into());
        }
        let mut descriptor = libc::pollfd {
            fd: output.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: descriptor borrows the live pipe, and poll writes one pollfd.
        let result = unsafe { libc::poll(&mut descriptor, 1, remaining.as_millis().max(1) as i32) };
        if result < 0 && io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
            continue;
        }
        if result == 0 {
            return Err("workspace_watcher_startup_timeout".into());
        }
        if result < 0 {
            return Err("workspace_watcher_startup_unknown".into());
        }
        match output.read(&mut ready[received..]) {
            Ok(0) => return Err("workspace_watcher_exited_before_ready".into()),
            Ok(count) => received += count,
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => return Err("workspace_watcher_startup_unknown".into()),
        }
    }
    let epoch = ready
        .strip_prefix(WORKSPACE_WATCH_READY_PREFIX)
        .and_then(|rest| rest.strip_suffix(b"\n"))
        .and_then(|epoch| std::str::from_utf8(epoch).ok())
        .filter(|epoch| {
            epoch.bytes().enumerate().all(|(index, byte)| {
                if matches!(index, 8 | 13 | 18 | 23) {
                    byte == b'-'
                } else {
                    byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase()
                }
            })
        })
        .ok_or("workspace_watcher_startup_unknown")?;
    Ok(epoch.to_owned())
}
