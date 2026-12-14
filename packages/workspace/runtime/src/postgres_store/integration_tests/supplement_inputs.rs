use super::*;
use crate::product_inputs::{DeclaredInput, InputIdentityV1, DECLARED_INPUT_SCHEMA};
use centaeris_core::session::supplement::turn_supplement_message_digest;
use centaeris_core::session::turn_input::{DurableTurnInput, TurnInputPayload};

const RUN: &str = "run_supplement_inputs";
const SESSION: &str = "session_supplement_inputs";
const DIGEST: &str = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const JOB: &str = "agent_run.lifecycle:run_supplement_inputs";

fn fixture() -> (PostgresRuntimeStore, String) {
    let url = test_url();
    reset_store(&url);
    let store = PostgresRuntimeStore::new(&url).unwrap();
    let mut lifecycle = job(JOB, &format!("{JOB}:{DIGEST}"));
    lifecycle.job_kind = centaeris_core::session::reliability::AGENT_RUN_LIFECYCLE_JOB_KIND.into();
    lifecycle.session_id = Some(SESSION.into());
    lifecycle.payload_ref = Some(format!("record:agent_run:{RUN}"));
    store
        .schedule_runtime_job(ScheduleRuntimeJobRequest { job: lifecycle })
        .unwrap();
    let owner = store
        .claim_due_runtime_jobs(ClaimDueRuntimeJobsRequest {
            now_ms: 10,
            worker_id: "worker".into(),
            job_id: Some(JOB.into()),
            job_kind: None,
            session_id: None,
            limit: 1,
            // The fixture starts at t=10 while Core claims at wall-clock time.
            lease_ms: u64::try_from(crate::now_ms().unwrap() + 60_000).unwrap(),
        })
        .unwrap()
        .remove(0)
        .lease_owner
        .unwrap();
    store
        .start_runtime_job(StartRuntimeJobRequest {
            job_id: JOB.into(),
            lease_owner: owner.clone(),
            started_at_ms: 11,
        })
        .unwrap();
    (store, owner)
}

fn request(id: &str, message: &str) -> EnqueueTurnSupplementRequest {
    EnqueueTurnSupplementRequest {
        agent_run_id: RUN.into(),
        lifecycle_job_id: JOB.into(),
        session_id: SESSION.into(),
        authorization_digest: DIGEST.into(),
        supplement_id: id.into(),
        message: message.into(),
        created_at_ms: 12,
    }
}

fn claim(owner: &str) -> ClaimTurnSupplementsRequest {
    ClaimTurnSupplementsRequest {
        agent_run_id: RUN.into(),
        lifecycle_job_id: JOB.into(),
        session_id: SESSION.into(),
        authorization_digest: DIGEST.into(),
        lease_owner: owner.into(),
        claim_token: "claim".into(),
        now_ms: 13,
        close_if_empty: false,
        limit: 8,
    }
}

fn declaration(name: &str, mime: &str) -> DeclaredInput {
    DeclaredInput {
        schema: DECLARED_INPUT_SCHEMA.into(),
        input_ref: name.into(),
        display_name: name.into(),
        content_type: mime.into(),
        input_identity: InputIdentityV1 {
            owner_kind: "userLibraryObject".into(),
            owner_id: format!("owner_{name}"),
            generation: 1,
            sha256: format!("sha256:{}", "a".repeat(64)),
        },
        size_bytes: 12,
    }
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_turn_supplement_admission_binds_exact_inputs_until_run_cleanup() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let (store, owner) = fixture();
    let image = declaration("photo.png", "image/png");
    let file = declaration("data.txt", "text/plain");
    let both = [image.clone(), file.clone()];
    let message = request("send-now", "read these");
    let mut revised = image.clone();
    revised.input_identity.generation += 1;
    assert_eq!(
        store
            .enqueue_with_attachments(request(RUN, ""), &both, &[], 24)
            .unwrap_err(),
        TurnSupplementStoreError::Validation(
            centaeris_core::session::supplement::TurnSupplementValidationError::IdInvalid,
        )
    );
    assert!(store
        .enqueue_with_attachments(message.clone(), &both, &[], 23)
        .is_err());
    assert!(store
        .enqueue_with_attachments(message.clone(), &both, std::slice::from_ref(&revised), 50)
        .is_err());
    assert!(store
        .supplement_inputs(RUN, SESSION, DIGEST)
        .unwrap()
        .is_empty());
    assert!(store
        .claim_turn_supplements(claim(&owner))
        .unwrap()
        .is_empty());
    let first = store
        .enqueue_with_attachments(message.clone(), &both, &[], 24)
        .unwrap();
    assert_eq!(
        first.disposition,
        EnqueueTurnSupplementDisposition::Accepted
    );
    assert_eq!(first.queued_count, 1);
    let retry = store
        .enqueue_with_attachments(message.clone(), &[file.clone(), image.clone()], &[], 24)
        .unwrap();
    assert_eq!(
        retry.disposition,
        EnqueueTurnSupplementDisposition::Duplicate
    );
    assert_eq!(retry.revision, first.revision);
    for changed in [message.clone(), request("different", "read these")] {
        assert_eq!(
            store
                .enqueue_with_attachments(changed, &[revised.clone(), file.clone()], &[], 24)
                .unwrap_err(),
            TurnSupplementStoreError::IdempotencyConflict
        );
    }
    assert_eq!(
        store.enqueue_turn_supplement(message.clone()).unwrap_err(),
        TurnSupplementStoreError::IdempotencyConflict
    );
    let mut claimed = store.claim_turn_supplements(claim(&owner)).unwrap();
    assert_eq!(claimed.len(), 1);
    let input = DurableTurnInput::from(claimed.remove(0));
    let TurnInputPayload::UserSupplement {
        message: body,
        attachments,
        ..
    } = input.payload
    else {
        panic!("unexpected host event")
    };
    assert_eq!(body, "read these");
    assert_eq!(attachments.len(), 2);
    assert_eq!(attachments[0].input_ref, image.input_ref);
    assert_eq!(attachments[1].input_ref, file.input_ref);
    store
        .acknowledge_turn_supplements(AcknowledgeTurnSupplementsRequest {
            agent_run_id: RUN.into(),
            lifecycle_job_id: JOB.into(),
            session_id: SESSION.into(),
            authorization_digest: DIGEST.into(),
            lease_owner: owner.clone(),
            claim_token: "claim".into(),
            supplement_ids: vec!["send-now".into()],
            acknowledged_at_ms: 14,
        })
        .unwrap();
    let reopened = PostgresRuntimeStore::new(&test_url()).unwrap();
    assert_eq!(
        reopened.supplement_inputs(RUN, SESSION, DIGEST).unwrap(),
        [file, image]
    );
    assert!(reopened
        .supplement_inputs(RUN, "another", DIGEST)
        .unwrap()
        .is_empty());
    assert!(reopened
        .supplement_inputs(RUN, SESSION, "another")
        .unwrap()
        .is_empty());
    let duplicate = reopened
        .enqueue_with_attachments(message, &both, &[], 24)
        .unwrap();
    assert_eq!(
        duplicate.disposition,
        EnqueueTurnSupplementDisposition::Duplicate
    );
    assert_eq!(duplicate.queued_count, 0);
    assert_eq!(
        reopened
            .enqueue_with_attachments(request("file-only", ""), &both, &[], 24)
            .unwrap()
            .queued_count,
        1
    );
    reopened
        .close_turn_supplement_queue(CloseTurnSupplementQueueRequest {
            agent_run_id: RUN.into(),
            lifecycle_job_id: JOB.into(),
            session_id: SESSION.into(),
            authorization_digest: DIGEST.into(),
            lease_owner: Some(owner),
            reason: "terminal".into(),
            closed_at_ms: 15,
        })
        .unwrap();
    assert_eq!(
        reopened
            .enqueue_with_attachments(
                request("too-late", ""),
                &[declaration("late", "text/plain")],
                &[],
                100
            )
            .unwrap_err(),
        TurnSupplementStoreError::AdmissionClosed
    );
    assert_eq!(
        reopened
            .supplement_inputs(RUN, SESSION, DIGEST)
            .unwrap()
            .len(),
        2
    );
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_turn_supplement_migrates_v27_queued_and_claimed_text_and_preserves_retry_ids() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let (store, owner) = fixture();
    drop(store);
    let mut db = Client::connect(&test_url(), NoTls).unwrap();
    super::super::schema::restore_text_supplement_fixture(&mut db);
    let entries = r#"[{"supplementId":"one","sequence":1,"message":"first","createdAtMs":10,"claimToken":"prior","claimLeaseOwner":"old-owner"},{"supplementId":"two","sequence":2,"message":"second","createdAtMs":11,"claimToken":null,"claimLeaseOwner":null}]"#;
    let ledger = serde_json::json!({"one":turn_supplement_message_digest("first"),"two":turn_supplement_message_digest("second")}).to_string();
    db.execute("INSERT INTO runtime.runtime_turn_supplement_queues(agent_run_id,lifecycle_job_id,session_id,authorization_digest,revision,next_sequence,accepting,entries_json,dedupe_json,updated_at_ms) VALUES($1,$2,$3,$4,3,3,1,$5,$6,11)",&[&RUN,&JOB,&SESSION,&DIGEST,&entries,&ledger]).unwrap();
    let upgraded = PostgresRuntimeStore::new(&test_url()).unwrap();
    let retry = upgraded
        .enqueue_turn_supplement(request("one", "first"))
        .unwrap();
    assert_eq!(
        retry.disposition,
        EnqueueTurnSupplementDisposition::Duplicate
    );
    assert_eq!(retry.revision, 3);
    assert_eq!(
        upgraded
            .enqueue_with_attachments(
                request("one", "first"),
                &[declaration("pic.png", "image/png")],
                &[],
                128
            )
            .unwrap_err(),
        TurnSupplementStoreError::IdempotencyConflict
    );
    assert!(upgraded
        .supplement_inputs(RUN, SESSION, DIGEST)
        .unwrap()
        .is_empty());
    let claimed = upgraded.claim_turn_supplements(claim(&owner)).unwrap();
    assert_eq!(claimed.len(), 2);
    assert_eq!(claimed[0].message, "first");
    assert_eq!(claimed[1].message, "second");
    assert!(claimed.iter().all(|item| item.attachments.is_empty()));
}

mod model_boundary {
    use super::*;
    use base64::Engine;
    use centaeris_core::execution::*;
    use centaeris_core::model::{
        prepared_prompt::ModelInputImageResolverPort, EmptyModelSessionConfigStore, GenerateResult,
        ModelClient, ModelClientFuture, ModelClientRequest, ModelClientResponse,
    };
    use centaeris_core::runtime::{
        canonical_model_request_started_records, contracts::RuntimeAgentRunIdentityV1,
        AgentRunInitialInput, AgentRunRequest, AgentRunStop, AgentRuntime, AgentRuntimeConfig,
        DurableTurnControlBinding, ToolConcurrencyCoordinator, ToolSafePoint,
    };
    use centaeris_core::tool::inputs::{self, DeferredInputResolverPort, ResolvedInputState};
    use centaeris_core::tool::layer::{ToolInvocationRequest, ToolLayer};
    use sha2::{Digest, Sha256};
    use std::sync::{Arc, Mutex};

    const MESSAGE: &str = "Read the attached manifest and inspect its photo.";

    fn bytes(input_ref: &str) -> Vec<u8> {
        match input_ref {
            "manifest.txt" => b"dispatch 42".to_vec(),
            "photo.png" => base64::engine::general_purpose::STANDARD.decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC",
            ).unwrap(),
            _ => panic!("undeclared input"),
        }
    }

    struct Files(tempfile::TempDir);

    impl ExecutionHostRunner for Files {
        fn status(&self, _: &ExecutionPolicy) -> Result<ExecutionHostStatus, ExecutionError> {
            Ok(ExecutionHostStatus::transient_ready(false))
        }

        fn run_file_system_operation(
            &self,
            request: ExecutionFileSystemRequest,
        ) -> Result<ExecutionFileSystemOutput, ExecutionFileSystemError> {
            if request.model_path == "manifest.txt" {
                let ExecutionFileSystemOperation::ReadFile { max_bytes } = request.operation else {
                    panic!("expected a read-only document request");
                };
                let body = std::fs::read(self.0.path().join(&request.model_path)).unwrap();
                assert!(body.len() <= max_bytes);
                return Ok(ExecutionFileSystemOutput::ReadFile(
                    ExecutionFileReadOutput {
                        identity: ExecutionFileIdentity {
                            key: request.model_path.clone(),
                            display_path: request.model_path,
                        },
                        file_hash: format!("sha256:{:x}", Sha256::digest(&body)),
                        bytes: body,
                    },
                ));
            }
            Err(ExecutionFileSystemError::new(
                ExecutionFileSystemErrorKind::NotFound,
                "no workspace instruction files",
            ))
        }

        fn run_host_command(
            &self,
            _: Option<&str>,
            _: ExecutionCommandRequest,
            _: Option<&ExecutionCancellationProbe>,
        ) -> Result<ExecutionHostCommandOutput, ExecutionError> {
            panic!("read by input_ref must not run a command")
        }
    }

    impl DeferredInputResolverPort for Files {
        fn resolve_deferred_input(
            &self,
            input: &inputs::DeclaredInput,
        ) -> Result<inputs::ResolvedInput, inputs::DeferredInputResolutionError> {
            let body = bytes(&input.input_ref);
            std::fs::write(self.0.path().join(&input.input_ref), &body).unwrap();
            Ok(inputs::ResolvedInput {
                schema: inputs::RESOLVED_INPUT_SCHEMA.into(),
                input_ref: input.input_ref.clone(),
                source_ref: input.input_identity.source_ref.clone(),
                virtual_path: input.input_ref.clone(),
                display_name: input.display_name.clone(),
                content_type: input.content_type.clone(),
                size_bytes: body.len() as u64,
                sha256: format!("sha256:{:x}", Sha256::digest(body)),
                source_version: input.input_identity.revision.clone(),
            })
        }
    }

    struct Images(Arc<ResolvedInputState>);
    impl ModelInputImageResolverPort for Images {
        fn resolve(&self, input_ref: &str, content_type: &str) -> Result<Vec<u8>, String> {
            let file = self.0.resolve_input(input_ref).unwrap();
            assert_eq!(file.content_type, content_type);
            Ok(bytes(input_ref))
        }
    }

    struct BusyModel {
        store: Arc<PostgresRuntimeStore>,
        requests: Mutex<Vec<ModelClientRequest>>,
    }
    impl ModelClient for BusyModel {
        fn generate<'a>(
            &'a self,
            actual: &'a ModelClientRequest,
        ) -> ModelClientFuture<'a, ModelClientResponse> {
            Box::pin(async move {
                let first = self.requests.lock().unwrap().is_empty();
                self.requests.lock().unwrap().push(actual.clone());
                if first {
                    let mut batch = [
                        declaration("photo.png", "image/png"),
                        declaration("manifest.txt", "text/plain"),
                    ];
                    for input in &mut batch {
                        let body = bytes(&input.input_ref);
                        input.input_identity.sha256 = format!("sha256:{:x}", Sha256::digest(&body));
                        input.size_bytes = body.len() as u64;
                    }
                    for expected in [
                        EnqueueTurnSupplementDisposition::Accepted,
                        EnqueueTurnSupplementDisposition::Duplicate,
                    ] {
                        let receipt = self
                            .store
                            .enqueue_with_attachments(
                                request("send-now", MESSAGE),
                                &batch,
                                &[],
                                1024,
                            )
                            .unwrap();
                        assert_eq!(receipt.disposition, expected);
                        assert_eq!(receipt.queued_count, 1);
                    }
                }
                Ok(ModelClientResponse {
                    request_timings: None,
                    generate_result: GenerateResult {
                        content: "Answer".into(),
                        tool_calls: vec![],
                        continuation_reasoning_content: None,
                        reasoning_content: None,
                        input_tokens: None,
                        total_tokens: None,
                        prompt_cache_hit_tokens: None,
                        prompt_cache_miss_tokens: None,
                    },
                    provider_request_id: None,
                    provider_latency_ms: None,
                    provider_attempts: 1,
                })
            })
        }
    }

    #[test]
    #[ignore = "requires destructive dedicated Postgres test database"]
    fn postgres_turn_supplement_mixed_input_reaches_same_run_model_once() {
        let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let (store, owner) = fixture();
        let store = Arc::new(store);
        let files = Arc::new(Files(tempfile::tempdir().unwrap()));
        let state = Arc::new(
            ResolvedInputState::new(
                RUN.into(),
                DIGEST.into(),
                vec![],
                inputs::ResolvedInputManifest {
                    schema: inputs::RESOLVED_INPUT_MANIFEST_SCHEMA.into(),
                    agent_run_id: RUN.into(),
                    authorization_digest: DIGEST.into(),
                    inputs: vec![],
                },
                Some(files.clone()),
            )
            .unwrap(),
        );
        let materialized = Arc::new(Mutex::new(Vec::new()));
        let captured = materialized.clone();
        let control = crate::agent_inputs::turn_control(
            store.clone(),
            DurableTurnControlBinding {
                agent_run_id: RUN.into(),
                lifecycle_job_id: JOB.into(),
                session_id: SESSION.into(),
                authorization_digest: DIGEST.into(),
                lease_owner: owner.clone(),
                claim_token: "loop-claim".into(),
            },
            state.clone(),
            Arc::new(move |_, items| {
                captured.lock().unwrap().extend_from_slice(items);
                Ok(())
            }),
        )
        .unwrap();
        assert!(state.declared_inputs().is_empty());
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        let binding = ExecutionHostBinding::new(
            ExecutionHostMode::Remote,
            files.clone(),
            files.0.path().to_owned(),
            ExecutionPolicy::workspace_write_no_network(files.0.path()),
        )
        .unwrap();
        let tools = ToolLayer::try_new_with_skill_catalog_config_and_execution_host_binding(
            centaeris_core::extension::skills::SkillCatalogLoadConfig::default(),
            Arc::new(binding),
        )
        .unwrap()
        .with_session_id(SESSION)
        .with_resolved_input_manifest(state.clone())
        .with_resolved_input_root(files.0.path().to_owned())
        .unwrap();
        let engine = AgentRuntime::new(
            Arc::new(rt.block_on(async {
                centaeris_core::session::store::RuntimeStoreActor::start((*store).clone()).unwrap()
            })),
            (*store).clone(),
            tools.clone(),
            AgentRuntimeConfig {
                enable_prompt_compaction: false,
                ..Default::default()
            },
            ToolConcurrencyCoordinator::new(1),
        )
        .with_model_input_image_resolver(Arc::new(Images(state.clone())));
        let model = BusyModel {
            store: store.clone(),
            requests: Mutex::new(vec![]),
        };
        let mut records = Vec::new();
        let run = AgentRunRequest {
            session_id: SESSION.into(),
            initial_turn_id: "turn-supplement".into(),
            initial_input: AgentRunInitialInput::UserMessage("Begin".into()),
            agent_run_identity: Some(RuntimeAgentRunIdentityV1 {
                agent_run_id: RUN.into(),
                execution_id: "supplement-execution".into(),
                authorization_digest: DIGEST.into(),
            }),
            runtime_scope: centaeris_core::model::prompt::PromptCompactionScopeV1::main(),
            resume_from_turn_id: None,
            auto_continue_after_resume_wait: None,
        };
        let result = rt.block_on(
            engine.process_turn_loop_online_with_model_client_stream_controlled_and_tool_safe_point_async(
                run,
                &model,
                &EmptyModelSessionConfigStore::new(),
                &mut |_| {},
                &|| Ok(None),
                &control,
                &mut |point| {
                    if let ToolSafePoint::ModelRequestStarted(started) = point {
                        records.extend(canonical_model_request_started_records(RUN, &started, 42)?);
                    }
                    Ok(())
                },
            ),
        ).unwrap();
        assert_eq!(result.stop, AgentRunStop::Finalized);
        assert_eq!(materialized.lock().unwrap().len(), 1);
        let requests = model.requests.lock().unwrap();
        assert_eq!(requests.len(), 2);
        assert!(requests.iter().all(|r| r.session_id == SESSION));
        assert!(requests[0].prepared_prompt.input_images.is_empty());
        let actual = &requests[1].prepared_prompt;
        assert_eq!(actual.input_images.len(), 1);
        let image = &actual.input_images[0];
        assert_eq!(image.content_type, "image/png");
        assert_eq!(
            image.data_base64,
            base64::engine::general_purpose::STANDARD.encode(bytes("photo.png"))
        );
        let messages: Vec<_> = actual
            .messages
            .iter()
            .filter(|msg| msg.content.contains(MESSAGE))
            .collect();
        assert_eq!(messages.len(), 1);
        assert_eq!(messages[0].message_id, image.message_id);
        assert!(messages[0].content.contains(&image.placeholder));
        assert!(messages[0].content.contains("manifest.txt"));
        let read = rt.block_on(tools.execute_async(ToolInvocationRequest {
            tool_call_id: "read-manifest".into(),
            tool_name: "read".into(),
            args_json: serde_json::json!({"input_ref":"manifest.txt"}).to_string(),
        }));
        assert_eq!(read.status, "ok", "{read:?}");
        assert!(read.content.contains("dispatch 42"), "{read:?}");
        assert_eq!(
            records
                .iter()
                .filter_map(|record| record.payload["observations"].as_array())
                .flatten()
                .filter(|obs| obs["kind"] == "input_uptake"
                    && obs["inputIds"] == serde_json::json!(["send-now"]))
                .count(),
            1
        );
        assert!(store
            .claim_turn_supplements(claim(&owner))
            .unwrap()
            .is_empty());
    }
}
