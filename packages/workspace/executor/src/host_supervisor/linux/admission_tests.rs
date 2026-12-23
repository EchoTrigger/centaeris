use super::*;
use std::sync::atomic::{AtomicU64, Ordering};

static NEXT: AtomicU64 = AtomicU64::new(0);

struct Fixture {
    root: PathBuf,
    host: Arc<Host>,
    workers: Vec<thread::JoinHandle<()>>,
    clients: Vec<UnixStream>,
    engine: UnixListener,
    pending: Vec<UnixStream>,
}
impl Fixture {
    fn new() -> Self {
        let root = std::env::temp_dir().join(format!(
            "host-admission-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&root).unwrap();
        let socket = root.join("engine");
        let engine = UnixListener::bind(&socket).unwrap();
        engine.set_nonblocking(true).unwrap();
        let config = HostSupervisorConfig {
            schema: HOST_SUPERVISOR_SCHEMA.into(),
            socket_path: root.join("socket").to_string_lossy().into(),
            control_root: root.join("control").to_string_lossy().into(),
            output_root: root.join("output").to_string_lossy().into(),
            oci_runtime: HostOciRuntime::Runsc,
            runtime_path: "/unused/runsc".into(),
            runtime_root: "/unused/runtime".into(),
            docker_path: "/unused/docker".into(),
            docker_socket: socket.to_string_lossy().into(),
            controller_uid: unsafe { libc::geteuid() },
            helper_path: None,
        };
        fs::create_dir(&config.control_root).unwrap();
        fs::create_dir(&config.output_root).unwrap();
        let host = Arc::new(Host {
            engine: docker_engine::Engine::new(&config.docker_socket).unwrap(),
            retirement: retirement::RetirementStore::new(&config),
            config,
            managers: Mutex::new(BTreeMap::new()),
            _lease: File::open(&root).unwrap(),
            helper_binary: None,
        });
        Self {
            root,
            host,
            workers: Vec::new(),
            clients: Vec::new(),
            engine,
            pending: Vec::new(),
        }
    }
    fn target(&self) -> HostLaunchTarget {
        HostLaunchTarget {
            environment_instance_id: format!("instance_{}", "a".repeat(64)),
            container_id: "b".repeat(64),
            environment_id: "env".into(),
            profile_digest: format!("sha256:{}", "c".repeat(64)),
            image_digest: format!("sha256:{}", "d".repeat(64)),
        }
    }
    fn connect_raw(&mut self, bytes: &[u8]) -> UnixStream {
        let (server, mut client) = UnixStream::pair().unwrap();
        client
            .set_read_timeout(Some(Duration::from_secs(2)))
            .unwrap();
        let worker = start_client(self.host.clone(), server, Instant::now()).unwrap();
        self.workers.push(worker);
        let _ = client.write_all(bytes);
        client
    }
    fn connect(&mut self, request: HostSupervisorRequest) -> UnixStream {
        let envelope = HostSupervisorEnvelope {
            schema: HOST_SUPERVISOR_SCHEMA.into(),
            request,
        };
        let mut bytes = serde_json::to_vec(&envelope).unwrap();
        bytes.push(b'\n');
        self.connect_raw(&bytes)
    }
    fn saturate(&mut self) {
        for _ in 0..8 {
            let client = self.connect(HostSupervisorRequest::Register {
                target: self.target(),
            });
            self.clients.push(client);
        }
        let deadline = Instant::now() + Duration::from_secs(3);
        loop {
            match self.engine.accept() {
                Ok((stream, _)) => {
                    self.pending.push(stream);
                    if self.pending.len() == 8 {
                        break;
                    }
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => (),
                Err(e) => panic!("Docker socket accept failed: {e}"),
            }
            assert!(
                Instant::now() < deadline,
                "eight requests did not enter their real attestation query"
            );
            thread::sleep(Duration::from_millis(5));
        }
    }
    fn reply(&self, client: UnixStream) -> serde_json::Value {
        let mut bytes = Vec::new();
        let result = BufReader::new(client).read_until(b'\n', &mut bytes);
        assert!(result.is_ok(), "expected a framed response, got {result:?}");
        assert!(
            !bytes.is_empty(),
            "accepted connection was closed without a response"
        );
        serde_json::from_slice(&bytes).unwrap()
    }
    fn release(&mut self) {
        self.pending.clear();
        for worker in self.workers.drain(..) {
            worker.join().unwrap();
        }
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        self.release();
        fs::remove_dir_all(&self.root).unwrap();
    }
}

#[test]
fn independent_request_progresses_while_other_host_operations_are_blocked() {
    let mut fixture = Fixture::new();
    fixture.saturate();
    let client = fixture.connect(HostSupervisorRequest::Inspect {
        environment_instance_id: fixture.target().environment_instance_id,
    });
    assert_eq!(fixture.reply(client)["error"], "host_path_unavailable");
    assert!(
        fixture.host.managers.lock().unwrap().is_empty(),
        "inspection changed unrelated registration state"
    );
}

#[test]
fn malformed_and_unsupported_headers_are_never_classified_as_busy() {
    let mut fixture = Fixture::new();
    fixture.saturate();
    for (bytes,expected) in [(b"not-json\n".as_slice(),"host_request_invalid"),(b"{\"schema\":\"unknown\",\"request\":{\"operation\":\"inspect\",\"environmentInstanceId\":\"instance_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\"}}\n".as_slice(),"host_schema_unsupported")] {
        let client=fixture.connect_raw(bytes);
        assert_eq!(fixture.reply(client)["error"],expected);
    }
}

#[test]
fn untrusted_peer_cannot_obtain_an_unaccepted_busy_proof() {
    let mut fixture = Fixture::new();
    Arc::get_mut(&mut fixture.host)
        .unwrap()
        .config
        .controller_uid ^= 1;
    let mut client = fixture.connect(HostSupervisorRequest::Inspect {
        environment_instance_id: fixture.target().environment_instance_id,
    });
    let mut bytes = Vec::new();
    let _ = client.read_to_end(&mut bytes);
    assert!(
        bytes.is_empty(),
        "unauthenticated peer received a protocol acceptance or busy response"
    );
}

#[test]
fn incomplete_headers_do_not_block_an_independent_authenticated_request() {
    let mut fixture = Fixture::new();
    for _ in 0..8 {
        let client = fixture.connect_raw(b"");
        fixture.clients.push(client);
    }
    let client = fixture.connect(HostSupervisorRequest::Inspect {
        environment_instance_id: fixture.target().environment_instance_id,
    });
    assert_eq!(fixture.reply(client)["error"], "host_path_unavailable");
    for client in &fixture.clients {
        client.shutdown(std::net::Shutdown::Write).unwrap();
    }
}

#[test]
fn slow_drip_header_cannot_extend_its_absolute_read_deadline() {
    let (server, mut peer) = UnixStream::pair().unwrap();
    let writer = thread::spawn(move || {
        for _ in 0..30 {
            if peer.write_all(b" ").is_err() {
                break;
            }
            thread::sleep(Duration::from_millis(20));
        }
    });
    let started = Instant::now();
    let mut reader = BufReader::new(server);
    assert_eq!(
        read_envelope(&mut reader, started + Duration::from_millis(100)).unwrap_err(),
        "host_request_invalid"
    );
    assert!(
        started.elapsed() < Duration::from_millis(500),
        "header timeout restarted on each byte"
    );
    drop(reader);
    writer.join().unwrap();
}

#[test]
fn helper_upload_ready_binds_the_exact_request_while_other_operations_are_blocked() {
    use centaeris_core::execution::{
        EnvironmentTaskControllerPurpose, EnvironmentTaskFence, EnvironmentTaskOwner,
        EnvironmentTaskScope,
    };
    let mut fixture = Fixture::new();
    fixture.saturate();
    let request = HostHelperRequest {
        fence: EnvironmentTaskFence {
            environment_instance_id: fixture.target().environment_instance_id,
            controller_owner: EnvironmentTaskOwner::AgentRun {
                run_id: "run-a".into(),
            },
            controller_epoch: 1,
            controller_purpose: EnvironmentTaskControllerPurpose::Execute,
        },
        operation_id: "1:materialize".into(),
        scope: EnvironmentTaskScope::Run {
            run_id: "run-a".into(),
        },
        kind: TrustedHelperKind::MaterializeInput,
        input_digest: format!("sha256:{:x}", Sha256::digest(b"synthetic upload")),
        input_length: 16,
    };
    let expected = serde_json::json!({"status":"success","schema":HOST_SUPERVISOR_SCHEMA,"result":{"kind":"helperInputReady","operationId":request.operation_id,"inputLength":request.input_length,"inputDigest":request.input_digest}});
    let client = fixture.connect(HostSupervisorRequest::Helper { helper: request });
    assert_eq!(fixture.reply(client), expected);
    assert_eq!(
        fs::read_dir(&fixture.host.config.control_root)
            .unwrap()
            .count(),
        0
    );
}

fn engine_request(listener: &UnixListener, path: &str) -> UnixStream {
    let deadline = Instant::now() + Duration::from_secs(2);
    let mut stream = loop {
        match listener.accept() {
            Ok((stream, _)) => break stream,
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock && Instant::now() < deadline => {
                thread::sleep(Duration::from_millis(1))
            }
            Err(e) => panic!("Docker query not received: {e}"),
        }
    };
    stream
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    let mut request = BufReader::new(&mut stream).lines();
    assert_eq!(
        request.next().unwrap().unwrap(),
        format!("GET /v1.45/{path} HTTP/1.1")
    );
    while !request.next().unwrap().unwrap().is_empty() {}
    stream
}

#[test]
fn each_registration_reads_fresh_docker_identity_and_redacts_errors() {
    let mut fixture = Fixture::new();
    let target = fixture.target();
    let path = format!("containers/{}/json", target.container_id);
    for (reply, expected) in [
        (
            "200 OK\r\n\r\n{\"Id\":\"other\"}",
            "host_target_identity_rejected",
        ),
        (
            "404 Not Found\r\n\r\nsensitive error",
            "host_command_failed",
        ),
        (
            "302 Found\r\nLocation: http://localhost/elsewhere\r\n\r\n",
            "host_command_failed",
        ),
        ("200 OK\r\n\r\nnot JSON", "host_command_response_invalid"),
        (
            "200 OK\r\nContent-Length: 1048577\r\n\r\n",
            "host_command_failed",
        ),
    ] {
        let client = fixture.connect(HostSupervisorRequest::Register {
            target: target.clone(),
        });
        let mut request = engine_request(&fixture.engine, &path);
        write!(request, "HTTP/1.1 {reply}").unwrap();
        drop(request);
        assert_eq!(fixture.reply(client)["error"], expected);
    }
    assert!(fixture.host.managers.lock().unwrap().is_empty());
}

#[test]
fn prewarm_attestation_rechecks_the_claim_and_the_registered_identity() {
    let mut fixture = Fixture::new();
    let target = fixture.target();
    let (facts, mut volume) = crate::prewarm::tests::claimed();
    // A valid claim reaches the next gate (missing PID in this fixture).
    for (environment, expected) in [
        ("env", "host_target_unknown"),
        ("other", "host_target_identity_rejected"),
    ] {
        let client = fixture.connect(HostSupervisorRequest::Register {
            target: target.clone(),
        });
        volume["Labels"]["centaeris.environment_id"] = serde_json::json!(environment);
        for (path, response) in [
            (format!("containers/{}/json", target.container_id), &facts),
            (
                format!("volumes/centaeris-claim-{}", target.container_id),
                &volume,
            ),
        ] {
            let mut request = engine_request(&fixture.engine, &path);
            write!(
                request,
                "HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{response}"
            )
            .unwrap();
        }
        assert_eq!(fixture.reply(client)["error"], expected);
    }
    assert!(fixture.host.managers.lock().unwrap().is_empty());
}

#[test]
fn peer_disconnect_aborts_pending_docker_response() {
    let fixture = Fixture::new();
    let (peer, server) = UnixStream::pair().unwrap();
    let host = fixture.host.clone();
    let worker = thread::spawn(move || {
        let budget = probe::ProbeBudget::new(
            Instant::now() + Duration::from_secs(3),
            Some(server.as_fd()),
        );
        host.engine.info(&budget)
    });
    let _pending = engine_request(&fixture.engine, "info");
    drop(peer);
    assert_eq!(worker.join().unwrap().unwrap_err(), "host_probe_cancelled");
}

#[test]
fn docker_volume_query_checks_size_even_without_content_length() {
    let fixture = Fixture::new();
    let host = fixture.host.clone();
    let worker = thread::spawn(move || {
        let budget = probe::ProbeBudget::new(Instant::now() + Duration::from_secs(3), None);
        host.engine.volume("workspace", Some(&budget))
    });
    let mut response = engine_request(&fixture.engine, "volumes/workspace");
    response
        .write_all(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{}")
        .unwrap();
    response.write_all(&vec![b' '; MAX_RESPONSE]).unwrap();
    drop(response);
    assert_eq!(worker.join().unwrap().unwrap_err(), "host_command_failed");
}
