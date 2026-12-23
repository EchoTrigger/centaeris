//! Bounded binary frames for fixed host helpers. Input is verified before launch.
use super::super::{
    HostHelperRequest, HostSupervisorResponse, HostSupervisorResult, TrustedHelperKind,
    HOST_SUPERVISOR_SCHEMA,
};
use centaeris_core::execution::EnvironmentTaskSnapshot;
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Seek, SeekFrom, Write},
    os::unix::fs::OpenOptionsExt,
    path::Path,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc,
    },
};

const INPUT_BUDGET: u64 = 2 * super::super::HELPER_STREAM_LIMIT;
static RESERVED_INPUT: AtomicU64 = AtomicU64::new(0);

/// The exact request and its verified, unlinked spool travel together to launch.
pub(crate) struct VerifiedHelperInput<'a> {
    request: &'a HostHelperRequest,
    file: File,
    permit: Arc<InputReservation>,
}

impl<'a> VerifiedHelperInput<'a> {
    pub(crate) fn into_parts(self) -> (&'a HostHelperRequest, File, Arc<dyn Send + Sync>) {
        (self.request, self.file, self.permit)
    }
}

struct InputReservation(u64);
impl Drop for InputReservation {
    fn drop(&mut self) {
        RESERVED_INPUT.fetch_sub(self.0, Ordering::AcqRel);
    }
}

fn reserve_input(root: &Path, bytes: u64) -> Result<u64, String> {
    use std::os::unix::ffi::OsStrExt;
    let path = std::ffi::CString::new(root.as_os_str().as_bytes())
        .map_err(|_| "host_helper_buffer_unavailable")?;
    let mut stats = std::mem::MaybeUninit::<libc::statvfs>::uninit();
    // SAFETY: path is NUL-terminated and the output has the platform statvfs layout.
    if unsafe { libc::statvfs(path.as_ptr(), stats.as_mut_ptr()) } != 0 {
        return Err("host_helper_buffer_unavailable".into());
    }
    // SAFETY: successful statvfs initialized the output.
    let stats = unsafe { stats.assume_init() };
    let available = stats.f_bavail.saturating_mul(stats.f_frsize);
    if bytes > 0 && bytes > available.saturating_sub(64 * 1024 * 1024) {
        return Err("host_helper_input_capacity".into());
    }
    RESERVED_INPUT
        .fetch_update(Ordering::AcqRel, Ordering::Acquire, |used| {
            used.checked_add(bytes).filter(|n| *n <= INPUT_BUDGET)
        })
        .map_err(|_| "host_helper_input_capacity".to_owned())?;
    Ok(bytes)
}

pub(crate) fn receive_input<'a>(
    root: &Path,
    request: &'a HostHelperRequest,
    reader: &mut impl Read,
) -> Result<VerifiedHelperInput<'a>, String> {
    request.validate()?;
    static NEXT: AtomicU64 = AtomicU64::new(1);
    let path = root.join(format!(
        ".helper-input-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC)
        .open(&path)
        .map_err(|_| "host_helper_buffer_unavailable")?;
    // Keep only a private descriptor. Interrupted uploads consume no persistent spool.
    fs::remove_file(&path).map_err(|_| "host_helper_buffer_unavailable")?;
    let mut prepared = VerifiedHelperInput {
        request,
        file,
        permit: Arc::new(InputReservation(reserve_input(root, request.input_length)?)),
    };
    let file = &mut prepared.file;
    let mut remaining = request.input_length;
    let mut digest = Sha256::new();
    let mut buffer = [0u8; 64 * 1024];
    while remaining > 0 {
        let wanted = remaining.min(buffer.len() as u64) as usize;
        reader
            .read_exact(&mut buffer[..wanted])
            .map_err(|_| "host_helper_input_incomplete")?;
        digest.update(&buffer[..wanted]);
        file.write_all(&buffer[..wanted])
            .map_err(|_| "host_helper_buffer_unavailable")?;
        remaining -= wanted as u64;
    }
    if format!("sha256:{:x}", digest.finalize()) != request.input_digest {
        return Err("host_helper_input_digest_mismatch".into());
    }
    file.seek(SeekFrom::Start(0))
        .map_err(|_| "host_helper_buffer_unavailable")?;
    Ok(prepared)
}

pub(super) fn dispatch_helper(
    manager: &crate::task_service::linux::NativeManager,
    input: VerifiedHelperInput<'_>,
    writer: &mut impl Write,
) -> Result<(), String> {
    use centaeris_core::execution::EnvironmentTaskResult;
    let request = input.request;
    let result = manager.start_helper(input)?;
    let task = match &result {
        EnvironmentTaskResult::Task { task, .. }
        | EnvironmentTaskResult::OutputConsumed { task, .. } => task.clone(),
        _ => return Err("host_helper_start_unconfirmed".into()),
    };
    if !request
        .fence
        .matches_start_receipt(&task, &request.operation_id, &request.scope)
    {
        return Err("host_helper_start_unconfirmed".into());
    }
    let response = HostSupervisorResponse::Success {
        schema: HOST_SUPERVISOR_SCHEMA.into(),
        result: HostSupervisorResult::Task {
            response: centaeris_core::execution::EnvironmentTaskResponse::from_result(Ok(result)),
        },
    };
    serde_json::to_writer(&mut *writer, &response)
        .map_err(|_| "host_helper_response_unavailable")?;
    writer
        .write_all(b"\n")
        .map_err(|_| "host_helper_response_unavailable".into())
}

/// Inspect only a small empty receipt. send_completed rewinds both streams.
pub(super) fn confirmed_empty_workspace(stdout: &mut impl Read) -> bool {
    use crate::protocol::{PreparedWorkspace, SANDBOX_INPUT_INVENTORY_SCHEMA};
    let mut bytes = Vec::new();
    if stdout.take(1025).read_to_end(&mut bytes).is_err() || bytes.len() > 1024 {
        return false;
    }
    serde_json::from_slice::<PreparedWorkspace>(&bytes).is_ok_and(|prepared| {
        prepared.empty_workspace
            && prepared.inventory.schema == SANDBOX_INPUT_INVENTORY_SCHEMA
            && prepared.inventory.inputs.is_empty()
    })
}

pub(super) fn send_completed(
    writer: &mut super::TrackedWriter<'_>,
    task: EnvironmentTaskSnapshot,
    stdout: &mut File,
    stderr: &mut File,
    kind: TrustedHelperKind,
    early_reply: bool,
) -> Result<(), String> {
    if !task.output_complete {
        return Err("host_helper_output_pending".into());
    }
    let stdout_length = stdout
        .metadata()
        .map_err(|_| "host_helper_output_unavailable")?
        .len();
    let stderr_length = stderr
        .metadata()
        .map_err(|_| "host_helper_output_unavailable")?
        .len();
    if stdout_length
        .checked_add(stderr_length)
        .is_none_or(|n| n > kind.output_limit())
    {
        return Err("host_helper_output_too_large".into());
    }
    let response = HostSupervisorResponse::Success {
        schema: HOST_SUPERVISOR_SCHEMA.into(),
        result: HostSupervisorResult::HelperFinished {
            task,
            stdout_length,
            stderr_length,
        },
    };
    serde_json::to_writer(&mut *writer, &response)
        .map_err(|_| "host_helper_response_unavailable")?;
    writer
        .write_all(b"\n")
        .map_err(|_| "host_helper_response_unavailable")?;
    for (file, length) in [(stdout, stdout_length), (stderr, stderr_length)] {
        file.seek(SeekFrom::Start(0))
            .map_err(|_| "host_helper_output_unavailable")?;
        let sent = std::io::copy(&mut file.take(length), writer)
            .map_err(|_| "host_helper_response_unavailable")?;
        if sent != length {
            return Err("host_helper_output_incomplete".into());
        }
    }
    writer
        .flush()
        .map_err(|_| "host_helper_response_unavailable")?;
    if early_reply {
        // Runtime checks EOF after the exact frame. The reader and peer
        // descriptors still share the socket until watcher startup finishes.
        writer
            .stream
            .shutdown(std::net::Shutdown::Write)
            .map_err(|_| "host_socket_failed")?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use centaeris_core::execution::*;

    fn request(bytes: &[u8]) -> HostHelperRequest {
        HostHelperRequest {
            fence: EnvironmentTaskFence {
                environment_instance_id: format!("instance_{}", "a".repeat(64)),
                controller_owner: EnvironmentTaskOwner::AgentRun {
                    run_id: "run".into(),
                },
                controller_epoch: 1,
                controller_purpose: EnvironmentTaskControllerPurpose::Execute,
            },
            operation_id: "1:input".into(),
            scope: EnvironmentTaskScope::Run {
                run_id: "run".into(),
            },
            kind: TrustedHelperKind::MaterializeInput,
            input_digest: format!("sha256:{:x}", Sha256::digest(bytes)),
            input_length: bytes.len() as u64,
        }
    }

    #[test]
    fn only_preparation_with_inventory_can_request_an_early_receipt() {
        use crate::host_supervisor::{HostSupervisorEnvelope, HostSupervisorRequest};
        let envelope = |kind| {
            let mut helper = request(b"");
            helper.kind = kind;
            HostSupervisorEnvelope {
                schema: HOST_SUPERVISOR_SCHEMA.into(),
                request: HostSupervisorRequest::HelperOutput {
                    helper,
                    task_id: "task".into(),
                    defer_watcher: true,
                },
            }
        };
        assert!(envelope(TrustedHelperKind::MaterializeInput)
            .validate()
            .is_err());
        assert!(envelope(TrustedHelperKind::PrepareWorkspace)
            .validate()
            .is_err());
        let mut unscoped = envelope(TrustedHelperKind::PrepareWorkspaceWithInputInventory);
        if let HostSupervisorRequest::HelperOutput { helper, .. } = &mut unscoped.request {
            helper.scope = EnvironmentTaskScope::Environment;
        }
        assert!(unscoped.validate().is_err());
        let valid = envelope(TrustedHelperKind::PrepareWorkspaceWithInputInventory);
        valid.validate().unwrap();
        let mut wire = serde_json::to_value(valid).unwrap();
        let fields = wire["request"].as_object_mut().unwrap();
        assert_eq!(fields.remove("deferWatcher"), Some(serde_json::json!(true)));
        assert!(serde_json::from_value::<HostSupervisorEnvelope>(wire).is_err());
    }

    #[test]
    fn only_an_empty_workspace_and_empty_valid_inventory_can_overlap_startup() {
        let receipt = serde_json::json!({
            "inventory": crate::protocol::SandboxInputInventory::default(),
            "emptyWorkspace": true,
        });
        let eligible = |value: serde_json::Value| {
            confirmed_empty_workspace(&mut serde_json::to_vec(&value).unwrap().as_slice())
        };
        assert!(eligible(receipt.clone()));
        for (key, value) in [
            ("/emptyWorkspace", serde_json::json!(false)),
            ("/inventory/schema", serde_json::json!("old")),
            (
                "/inventory/inputs",
                serde_json::json!([{
                    "inputRef":"input","virtualPath":"test","sizeBytes":1,
                    "sha256":"digest","sourceVersion":"version"
                }]),
            ),
        ] {
            let mut changed = receipt.clone();
            *changed.pointer_mut(key).unwrap() = value;
            assert!(!eligible(changed));
        }
        let mut oversized = serde_json::to_vec(&receipt).unwrap();
        oversized.resize(1025, b' ');
        assert!(!confirmed_empty_workspace(&mut oversized.as_slice()));
        assert!(!confirmed_empty_workspace(&mut &b"{"[..]));
    }

    #[test]
    fn early_receipt_delivers_the_whole_frame_and_eof_while_peer_handles_are_open() {
        use std::os::unix::net::UnixStream;
        let body = serde_json::to_vec(&crate::protocol::PreparedWorkspace {
            inventory: Default::default(),
            empty_workspace: true,
        })
        .unwrap();
        let stdout = request(&body);
        let stderr = request(b"");
        let root = std::env::temp_dir();
        let mut stdout = receive_input(&root, &stdout, &mut body.as_slice()).unwrap();
        let mut stderr = receive_input(&root, &stderr, &mut std::io::empty()).unwrap();
        assert!(confirmed_empty_workspace(&mut stdout.file));
        let (mut server, mut client) = UnixStream::pair().unwrap();
        let _peer = server.try_clone().unwrap();
        client
            .set_read_timeout(Some(std::time::Duration::from_secs(2)))
            .unwrap();
        let task = EnvironmentTaskSnapshot {
            task_id: "task".into(),
            operation_id: "1:prepare".into(),
            scope: EnvironmentTaskScope::Run {
                run_id: "run".into(),
            },
            state: EnvironmentTaskState::Exited,
            exit_code: Some(0),
            timed_out: None,
            cleanup_complete: true,
            output_complete: true,
        };
        send_completed(
            &mut super::super::TrackedWriter {
                stream: &mut server,
                written: 0,
            },
            task,
            &mut stdout.file,
            &mut stderr.file,
            TrustedHelperKind::PrepareWorkspaceWithInputInventory,
            true,
        )
        .unwrap();
        let mut frame = Vec::new();
        client.read_to_end(&mut frame).unwrap();
        let end = frame.iter().position(|b| *b == b'\n').unwrap();
        let header = serde_json::from_slice::<serde_json::Value>(&frame[..end]).unwrap();
        assert_eq!(header["result"]["stdoutLength"], body.len());
        assert_eq!(header["result"]["stderrLength"], 0);
        assert_eq!(frame[end + 1..], body);
    }

    #[test]
    fn helper_buffer_verifies_full_input_before_returning_an_executable_descriptor() {
        let root = std::env::temp_dir();
        let body = b"metadata\n\0binary\xff";
        let request = request(body);
        let mut prepared = receive_input(&root, &request, &mut body.as_slice()).unwrap();
        let mut actual = Vec::new();
        prepared.file.read_to_end(&mut actual).unwrap();
        assert_eq!(actual, body);
        let mut corrupt = body.to_vec();
        corrupt[0] ^= 1;
        assert!(
            matches!(receive_input(&root,&request,&mut corrupt.as_slice()),Err(e) if e=="host_helper_input_digest_mismatch")
        );
        assert!(receive_input(&root, &request, &mut &body[..4]).is_err());
    }

    #[test]
    fn helper_header_bounds_input_before_consuming_the_binary_stream() {
        struct NoRead;
        impl Read for NoRead {
            fn read(&mut self, _: &mut [u8]) -> std::io::Result<usize> {
                panic!("invalid header must not read input")
            }
        }
        let mut request = request(b"");
        request.kind = TrustedHelperKind::InputInventory;
        request.input_length = request.kind.input_limit() + 1;
        assert!(receive_input(&std::env::temp_dir(), &request, &mut NoRead).is_err());
        request.input_length = 0;
        request.fence.controller_purpose = EnvironmentTaskControllerPurpose::Cleanup;
        assert!(receive_input(&std::env::temp_dir(), &request, &mut NoRead).is_err());
    }
}
