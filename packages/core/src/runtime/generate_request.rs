use super::driver::AsyncGenerateDriverPromptCompactionCandidateProducer;
use super::request_preparation::RequestPreparationSpan;
use super::*;
use crate::execution::ExecutionFileSystemErrorKind;
use crate::tool::layer::ExecutionModelInputImageError;

type ResolvedModelInputImages = (
    Vec<ModelMessageV1>,
    Vec<ModelInputImageV1>,
    Vec<ModelInputImageObservationV1>,
);
enum ResolvedImageSource {
    Available(String, String, Vec<u8>),
    Unavailable(String),
}

struct GeneratePromptProjection {
    prepared_prompt: PreparedPromptV1,
    execution_tools: ToolLayer,
    tool_contracts: Vec<crate::tool::ToolContract>,
    session_config: Option<crate::model::ModelSessionConfig>,
    raw_input_token_estimate: u32,
    prompt_usage_basis: Option<super::prompt_usage::PromptUsageBasisV1>,
    context_was_compacted: bool,
    source_context_revision: String,
    input: TurnInput,
    observation_revision: Option<u64>,
    agents_instructions: Option<(String, String)>,
    skill_catalog_revision: String,
    image_observations: Vec<ModelInputImageObservationV1>,
    provider_prompt_cache_key: Option<String>,
    system_prompt_manifest_json: Option<String>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum GenerateCompactionMode {
    Automatic,
    ContextOverflow,
}

pub(super) struct PreparedAgentsInstructions {
    revision: Option<u64>,
    instructions: Option<(String, String)>,
}

pub(super) struct PreparedRequestInputs {
    pub agent_run_id: String,
    pub input_ids: Vec<String>,
}

type MainRequestIntake<'a> =
    dyn FnMut(&mut TurnInput) -> Result<Option<PreparedRequestInputs>, String> + Send + 'a;
use crate::model::prepared_prompt::{
    project_chat_message_to_model_message, project_session_messages_to_model_messages,
    ModelInputImageObservationV1, ModelInputImageRefV1, ModelInputImageSourceRefV1,
    ModelInputImageV1, ModelMessageRoleV1, ModelMessageV1, ModelToolCallV1, PreparedPromptV1,
};
use base64::Engine as _;

impl<
        S: RuntimeStore
            + ExternalContextStorePort
            + RuntimeJobStorePort
            + RuntimeStoreTransactionPort
            + AgentRuntimeSnapshotStorePort
            + Clone
            + Send
            + Sync
            + 'static,
    > AgentRuntime<S>
{
    pub(super) fn compaction_ack_snapshot(
        &self,
        commit: Option<&super::prompt_compaction_commit::PreparedCompactionCommit>,
        observed_main_request_id: &str,
    ) -> Result<Option<super::prompt_compaction_commit::CompactionAckSnapshot>, String> {
        let Some(commit) = commit else {
            return Ok(None);
        };
        if commit.acknowledged {
            return Ok(None);
        }
        let raw = self
            .runtime_store
            .load_agent_runtime_snapshot(&commit.event.session_id)?
            .ok_or_else(|| "compaction acknowledgment snapshot missing".to_string())?;
        Ok(Some(
            super::prompt_compaction_commit::CompactionAckSnapshot {
                raw,
                observed_main_request_id: observed_main_request_id.into(),
            },
        ))
    }

    pub(super) fn acknowledge_compaction_after_safe_point(
        &self,
        commit: Option<&super::prompt_compaction_commit::PreparedCompactionCommit>,
        expected: Option<&super::prompt_compaction_commit::CompactionAckSnapshot>,
    ) -> Result<(), String> {
        let Some(commit) = commit else { return Ok(()) };
        if commit.acknowledged {
            return Ok(());
        }
        let expected =
            expected.ok_or("compaction acknowledgment requires its pre-commit snapshot")?;
        let mut session: SessionStateSnapshot =
            serde_json::from_str(&expected.raw).map_err(|error| error.to_string())?;
        if super::prompt_compaction_commit::acknowledge_commit(&mut session, commit)? {
            let updated = serde_json::to_string(&session).map_err(|error| error.to_string())?;
            if !self.runtime_store.compare_and_save_agent_runtime_snapshot(
                &commit.event.session_id,
                Some(&expected.raw),
                &updated,
                now_ms(),
            )? {
                // A host may immediately replace the cache with the authoritative
                // just-committed main observations. Accept that exact projection
                // without writing old metadata back into the reconstructed state.
                if let Some(raw) = self
                    .runtime_store
                    .load_agent_runtime_snapshot(&commit.event.session_id)?
                {
                    let mut current: SessionStateSnapshot =
                        serde_json::from_str(&raw).map_err(|error| error.to_string())?;
                    if super::prompt_compaction_commit::active_commit(&current)?.is_none()
                        && super::prompt_compaction_commit::matches_reconstructed_main_proof(
                            &mut current,
                            &expected.observed_main_request_id,
                            commit,
                        )?
                    {
                        return Ok(());
                    }
                }
                return Err("compaction acknowledgment snapshot changed after safe point".into());
            }
        }
        Ok(())
    }

    pub(super) async fn compact_session_with_async_driver<D: AsyncGenerateDriver>(
        &self,
        session_id: &str,
        turn_id: &str,
        driver: &D,
        event_sink: &mut (dyn FnMut(RuntimeEventProjection) -> Result<(), String> + Send),
    ) -> Result<bool, String> {
        let expected_snapshot = self.runtime_store.load_agent_runtime_snapshot(session_id)?;
        let mut session = match expected_snapshot.as_deref() {
            Some(raw) => serde_json::from_str::<SessionStateSnapshot>(raw)
                .map_err(|error| format!("deserialize session state failed: {error}"))?,
            None => SessionStateSnapshot::new(session_id.to_string(), now_ms()),
        };
        if super::prompt_compaction_commit::active_commit(&session)?
            .is_some_and(|commit| !commit.acknowledged)
        {
            return Err(
                "manual compaction cannot replace an unacknowledged automatic summary".into(),
            );
        }
        clear_prompt_compaction_failure_metadata(&mut session);
        refresh_session_context_window(&mut session);
        let candidate_producer = AsyncGenerateDriverPromptCompactionCandidateProducer {
            driver,
            source_request: Mutex::new(None),
            resource_usage: Mutex::new(AgentRunResourceUsageV1::default()),
        };
        let result = self
            .apply_prompt_compaction_for_generate_request_async(
                &mut session,
                turn_id,
                PromptCompactionScopeV1::main(),
                None,
                true,
                Some(&candidate_producer),
            )
            .await?;
        let compacted = result.stats_json.as_deref().is_some_and(|raw| {
            serde_json::from_str::<Value>(raw)
                .ok()
                .and_then(|value| {
                    value
                        .get("decision")
                        .and_then(|decision| decision.get("action"))
                        .and_then(Value::as_str)
                        .map(|action| action == "compact")
                })
                .unwrap_or(false)
        });
        for mut event in result.runtime_events {
            if event.event_type == "PromptCompaction" && event.status == "done" {
                let observations = self.manual_compaction_context_observations(&session)?;
                event
                    .payload
                    .get_mut("compaction")
                    .and_then(Value::as_object_mut)
                    .ok_or("manual compaction event payload missing")?
                    .insert(
                        "contextObservations".into(),
                        serde_json::to_value(observations).map_err(|error| error.to_string())?,
                    );
            }
            event_sink(event)?;
        }
        let snapshot_json = serde_json::to_string(&session)
            .map_err(|error| format!("serialize session state failed: {error}"))?;
        if !self.runtime_store.compare_and_save_agent_runtime_snapshot(
            session_id,
            expected_snapshot.as_deref(),
            &snapshot_json,
            now_ms(),
        )? {
            return Err("manual compaction snapshot changed before cache commit".into());
        }
        Ok(compacted)
    }

    fn manual_compaction_context_observations(
        &self,
        session: &SessionStateSnapshot,
    ) -> Result<Vec<ModelObservationV1>, String> {
        let messages =
            project_session_messages_to_model_messages(session, &session.context_window)?;
        let mut observations = messages
            .into_iter()
            .map(|message| ModelObservationV1::ContextMessage { message })
            .collect::<Vec<_>>();
        for message in &session.context_window {
            let mut sources = Vec::new();
            if let Some(raw) = message
                .metadata
                .get(crate::runtime::keys::metadata::MODEL_INPUT_IMAGES)
            {
                let references: Vec<ModelInputImageRefV1> = serde_json::from_str(raw)
                    .map_err(|error| format!("decode model input image refs failed: {error}"))?;
                sources.extend(references.into_iter().map(|reference| {
                    ModelInputImageSourceRefV1::InputRef {
                        input_ref: reference.input_ref,
                        content_type: reference.content_type,
                        placeholder: reference.placeholder,
                    }
                }));
            }
            if let Some(raw) = message
                .metadata
                .get(crate::runtime::keys::metadata::MODEL_INPUT_IMAGE_SOURCES)
            {
                sources.extend(
                    serde_json::from_str::<Vec<ModelInputImageSourceRefV1>>(raw).map_err(
                        |error| format!("decode model input image sources failed: {error}"),
                    )?,
                );
            }
            observations.extend(
                sources
                    .into_iter()
                    .map(|source| ModelObservationV1::InputImage {
                        image: ModelInputImageObservationV1 {
                            message_id: message.message_id.clone(),
                            source,
                        },
                    }),
            );
        }
        Ok(observations)
    }

    pub(super) fn apply_system_prompt_template(
        &self,
        session: &mut SessionStateSnapshot,
    ) -> Result<Option<String>, String> {
        let Some(prompt) = self.system_prompt.as_ref().map_err(Clone::clone)? else {
            session.metadata.remove(SYSTEM_PROMPT_MANIFEST_META_KEY);
            return Ok(None);
        };
        session.metadata.insert(
            SYSTEM_PROMPT_MANIFEST_META_KEY.to_string(),
            prompt.manifest_json.clone(),
        );
        Ok(Some(prompt.manifest_json.clone()))
    }

    #[cfg(test)]
    pub(super) fn build_generate_tool_projection(
        &self,
        session: &SessionStateSnapshot,
    ) -> Result<(Vec<ModelToolDefinition>, String), String> {
        self.build_generate_tool_projection_with_tools(session, &self.tools_port)
    }

    pub(super) fn build_generate_tool_projection_with_tools(
        &self,
        session: &SessionStateSnapshot,
        tools: &ToolLayer,
    ) -> Result<(Vec<ModelToolDefinition>, String), String> {
        let (mut definitions, guidance) = tool_projection::build_generate_tool_projection(
            session,
            tools.dynamic_tool_registry().as_ref(),
            self.config.allowed_tools.as_deref(),
            tools.host_file_read_contract(),
        )?;
        if self.config.question_input == question::QuestionInputCapability::PersistentResponses
            && self.config.allowed_tools.is_none()
        {
            if definitions
                .iter()
                .any(|tool| tool.name == question::TOOL_NAME)
            {
                return Err("reserved_user_input_tool_collision".into());
            }
            definitions.push(question::tool_definition());
        }
        Ok((definitions, guidance))
    }

    #[cfg(test)]
    pub(super) fn build_generate_driver_request(
        &self,
        session_id: &str,
        turn_id: &str,
        user_message: &str,
        loop_index: u32,
    ) -> Result<GenerateDriverRequest, String> {
        let input = TurnInput::UserMessage(user_message.to_string());
        self.build_generate_driver_request_with_runtime_scope(
            session_id,
            turn_id,
            &input,
            loop_index,
            PromptCompactionScopeV1::main(),
        )
    }

    #[cfg(test)]
    pub(super) fn build_generate_driver_request_with_runtime_scope(
        &self,
        session_id: &str,
        turn_id: &str,
        input: &TurnInput,
        loop_index: u32,
        runtime_scope: PromptCompactionScopeV1,
    ) -> Result<GenerateDriverRequest, String> {
        let mut session = self.session_manager.load_or_create_session(session_id)?;
        if input.semantic_kind() == MESSAGE_SEMANTIC_USER_REQUEST {
            clear_prompt_compaction_failure_metadata(&mut session);
        }
        refresh_session_context_window(&mut session);
        let mut prepared_agents = None;
        let (mut projection, prompt_input_token_estimate) = self.prepare_generate_prompt(
            &session,
            session_id,
            turn_id,
            input,
            &mut prepared_agents,
            None,
            None,
        )?;

        let compaction_result = self.apply_prompt_compaction_for_generate_request(
            &mut session,
            turn_id,
            runtime_scope,
            Some(prompt_input_token_estimate),
            None,
        )?;
        if !compaction_result.runtime_events.is_empty() {
            prepared_agents = None;
        }
        session = self.session_manager.save_session_owned(session)?;
        let context_was_compacted = !compaction_result.runtime_events.is_empty()
            && projection.source_context_revision != session.context_revision()?;
        if context_was_compacted
            || (!compaction_result.runtime_events.is_empty()
                && !self.generate_projection_is_current(
                    &projection,
                    &session,
                    input,
                    &None,
                    turn_id,
                    &mut prepared_agents,
                )?)
        {
            projection = self.project_generate_prompt_from_session(
                &session,
                session_id,
                turn_id,
                input,
                &mut prepared_agents,
                None,
                None,
            )?;
        }
        projection.context_was_compacted = context_was_compacted;
        self.finish_generate_driver_request(
            session,
            projection,
            session_id,
            turn_id,
            input,
            loop_index,
            compaction_result.stats_json,
            None,
        )
    }

    #[cfg(test)]
    pub(super) async fn build_generate_driver_request_with_async_driver<D: AsyncGenerateDriver>(
        &self,
        session_id: &str,
        turn_id: &str,
        user_message: &str,
        loop_index: u32,
        driver: &D,
    ) -> Result<GenerateDriverRequest, String> {
        let session = self.session_manager.load_or_create_session(session_id)?;
        self.session_manager.save_session_owned(session)?;
        let mut input = TurnInput::UserMessage(user_message.to_string());
        self.build_generate_driver_request_with_async_driver_and_runtime_scope(
            session_id,
            turn_id,
            &mut input,
            loop_index,
            PromptCompactionScopeV1::main(),
            None,
            None,
            driver,
            None,
        )
        .await
    }

    #[expect(
        clippy::too_many_arguments,
        reason = "generate orchestration keeps runtime scope and sinks explicit"
    )]
    pub(super) async fn build_generate_driver_request_with_async_driver_and_runtime_scope<
        D: AsyncGenerateDriver,
    >(
        &self,
        session_id: &str,
        turn_id: &str,
        input: &mut TurnInput,
        loop_index: u32,
        runtime_scope: PromptCompactionScopeV1,
        agent_run_resource_usage: Option<&mut AgentRunResourceUsageV1>,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
        driver: &D,
        intake: Option<&mut MainRequestIntake<'_>>,
    ) -> Result<GenerateDriverRequest, String> {
        self.build_generate_driver_request_with_compaction_mode(
            session_id,
            turn_id,
            input,
            loop_index,
            runtime_scope,
            agent_run_resource_usage,
            tool_safe_point,
            driver,
            intake,
            GenerateCompactionMode::Automatic,
        )
        .await
    }

    #[expect(
        clippy::too_many_arguments,
        reason = "generate orchestration keeps frozen scope, intake and compaction cause explicit"
    )]
    pub(super) async fn build_generate_driver_request_with_compaction_mode<
        D: AsyncGenerateDriver,
    >(
        &self,
        session_id: &str,
        turn_id: &str,
        input: &mut TurnInput,
        loop_index: u32,
        runtime_scope: PromptCompactionScopeV1,
        agent_run_resource_usage: Option<&mut AgentRunResourceUsageV1>,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
        driver: &D,
        intake: Option<&mut MainRequestIntake<'_>>,
        compaction_mode: GenerateCompactionMode,
    ) -> Result<GenerateDriverRequest, String> {
        self.tools_port.refresh_dynamic_tool_catalogs().await?;
        let mut session = self.session_manager.load_or_create_session(session_id)?;
        if compaction_mode == GenerateCompactionMode::ContextOverflow {
            session.history.prompt_usage_anchor = None;
        }

        let pending_compaction = super::prompt_compaction_commit::active_commit(&session)?
            .filter(|commit| !commit.acknowledged);
        if let Some(commit) = pending_compaction.as_ref() {
            if driver.durable_agent_run_id() != Some(commit.source.agent_run_id.as_str()) {
                return Err("unacknowledged compaction receipt belongs to another AgentRun".into());
            }
        }

        if input.semantic_kind() == MESSAGE_SEMANTIC_USER_REQUEST {
            clear_prompt_compaction_failure_metadata(&mut session);
        }
        if matches!(
            input,
            TurnInput::UserMessage(_)
                | TurnInput::UserMessageBatch { .. }
                | TurnInput::HostEvent(_)
        ) {
            self.close_unpaired_tool_calls_for_new_turn(
                &mut session,
                session_id,
                turn_id,
                input,
                tool_safe_point,
            )
            .await?;
        }
        refresh_session_context_window(&mut session);
        let mut prepared_agents = None;
        let mut session_config = driver.trusted_session_model_config(session_id)?;
        let run_user_message_context =
            self.config
                .run_user_message_context
                .as_ref()
                .filter(|context| {
                    runtime_scope == PromptCompactionScopeV1::main()
                        && context.belongs_to(session_id, driver.durable_agent_run_id())
                });
        let (mut projection, prompt_input_token_estimate) = self.prepare_generate_prompt(
            &session,
            session_id,
            turn_id,
            input,
            &mut prepared_agents,
            session_config.clone(),
            run_user_message_context,
        )?;

        let candidate_producer = AsyncGenerateDriverPromptCompactionCandidateProducer {
            driver,
            source_request: Mutex::new(None),
            resource_usage: Mutex::new(
                agent_run_resource_usage
                    .as_deref()
                    .cloned()
                    .unwrap_or_default(),
            ),
        };
        let compaction_span = RequestPreparationSpan::new(
            self.request_preparation_observer.as_ref(),
            RequestPreparationStage::Compaction,
            turn_id,
        );
        let compaction_result = if pending_compaction.is_some() {
            PromptCompactionApplyResult {
                stats_json: session
                    .metadata
                    .get("prompt_compaction_stats_json")
                    .cloned(),
                runtime_events: Vec::new(),
            }
        } else {
            self.apply_prompt_compaction_for_generate_request_async(
                &mut session,
                turn_id,
                runtime_scope,
                Some(prompt_input_token_estimate),
                compaction_mode == GenerateCompactionMode::ContextOverflow,
                Some(&candidate_producer),
            )
            .await?
        };
        compaction_span.complete();
        if !compaction_result.runtime_events.is_empty() {
            prepared_agents = None;
        }
        let tracked_resource_usage = candidate_producer
            .resource_usage
            .into_inner()
            .map_err(|_| "root AgentRun resource usage lock poisoned after prompt compaction")?;
        if let Some(usage) = agent_run_resource_usage {
            *usage = tracked_resource_usage;
        }
        super::prompt_compaction_commit::remember_commit(
            &mut session,
            &compaction_result.runtime_events,
            candidate_producer
                .source_request
                .into_inner()
                .map_err(|_| "compaction source identity lock poisoned")?,
        )?;
        session = self.session_manager.save_session_owned(session)?;
        let compaction_changed_context = !compaction_result.runtime_events.is_empty()
            && projection.source_context_revision != session.context_revision()?;
        if compaction_mode == GenerateCompactionMode::ContextOverflow && !compaction_changed_context
        {
            return Err("model_context_overflow_compaction_did_not_change_context".into());
        }
        let had_intake = intake.is_some();
        let prepared_inputs = if let Some(intake) = intake {
            let intake_span = RequestPreparationSpan::new(
                self.request_preparation_observer.as_ref(),
                RequestPreparationStage::InputIntake,
                turn_id,
            );
            let prepared = intake(input)?;
            session = self.session_manager.load_or_create_session(session_id)?;
            session_config = driver.trusted_session_model_config(session_id)?;
            if compaction_changed_context
                || !self.generate_projection_is_current(
                    &projection,
                    &session,
                    input,
                    &session_config,
                    turn_id,
                    &mut prepared_agents,
                )?
            {
                projection = self.project_generate_prompt_from_session(
                    &session,
                    session_id,
                    turn_id,
                    input,
                    &mut prepared_agents,
                    session_config.clone(),
                    run_user_message_context,
                )?;
            }
            intake_span.complete();
            prepared
        } else {
            None
        };
        if !had_intake
            && (compaction_changed_context
                || (!compaction_result.runtime_events.is_empty()
                    && !self.generate_projection_is_current(
                        &projection,
                        &session,
                        input,
                        &session_config,
                        turn_id,
                        &mut prepared_agents,
                    )?))
        {
            projection = self.project_generate_prompt_from_session(
                &session,
                session_id,
                turn_id,
                input,
                &mut prepared_agents,
                session_config.clone(),
                run_user_message_context,
            )?;
        }
        projection.context_was_compacted = compaction_changed_context;
        self.finish_generate_driver_request(
            session,
            projection,
            session_id,
            turn_id,
            input,
            loop_index,
            compaction_result.stats_json,
            prepared_inputs,
        )
    }

    #[cfg(test)]
    #[expect(
        clippy::too_many_arguments,
        reason = "request preparation keeps frozen intake and compaction state explicit"
    )]
    pub(super) fn build_generate_driver_request_from_session(
        &self,
        session: SessionStateSnapshot,
        session_id: &str,
        turn_id: &str,
        input: &TurnInput,
        loop_index: u32,
        compression_stats_json: Option<String>,
        prepared_inputs: Option<PreparedRequestInputs>,
        prepared_agents: &mut Option<PreparedAgentsInstructions>,
    ) -> Result<GenerateDriverRequest, String> {
        let projection = self.project_generate_prompt_from_session(
            &session,
            session_id,
            turn_id,
            input,
            prepared_agents,
            None,
            None,
        )?;
        self.finish_generate_driver_request(
            session,
            projection,
            session_id,
            turn_id,
            input,
            loop_index,
            compression_stats_json,
            prepared_inputs,
        )
    }

    #[expect(
        clippy::too_many_arguments,
        reason = "request completion keeps its frozen projection and input membership explicit"
    )]
    fn finish_generate_driver_request(
        &self,
        mut session: SessionStateSnapshot,
        projection: GeneratePromptProjection,
        session_id: &str,
        turn_id: &str,
        input: &TurnInput,
        loop_index: u32,
        compression_stats_json: Option<String>,
        prepared_inputs: Option<PreparedRequestInputs>,
    ) -> Result<GenerateDriverRequest, String> {
        let GeneratePromptProjection {
            mut prepared_prompt,
            execution_tools,
            tool_contracts,
            session_config,
            mut raw_input_token_estimate,
            mut prompt_usage_basis,
            context_was_compacted,
            image_observations,
            provider_prompt_cache_key,
            system_prompt_manifest_json,
            ..
        } = projection;
        let resolved_images = !image_observations.is_empty();
        let (messages, images, image_observations) = self.resolve_model_input_images(
            session_id,
            prepared_prompt.messages,
            image_observations,
        )?;
        prepared_prompt.messages = messages;
        prepared_prompt.set_input_images(images)?;
        if resolved_images {
            prompt_usage_basis = Some(super::prompt_usage::PromptUsageBasisV1::from_prompt(
                &prepared_prompt,
                session_config.as_ref(),
            )?);
            raw_input_token_estimate = match &prompt_usage_basis {
                Some(basis) => basis.estimated_input_tokens(),
                None => estimate_prepared_prompt_input_tokens(&prepared_prompt)?,
            };
        }
        let context_token_estimate = raw_input_token_estimate;
        let admission_estimate = self.estimate_generate_prompt_admission_tokens(
            &session,
            prompt_usage_basis.as_ref(),
            raw_input_token_estimate,
        );
        let mut observations = Vec::new();
        if let Some(content) = prepared_prompt.system_prompt.clone() {
            observations.push(ModelObservationV1::SystemPrompt { content });
        }
        observations.extend(
            prepared_prompt
                .messages
                .iter()
                .cloned()
                .map(|message| ModelObservationV1::ContextMessage { message }),
        );
        observations.extend(
            image_observations
                .into_iter()
                .map(|image| ModelObservationV1::InputImage { image }),
        );
        if !prepared_prompt.tool_definitions.is_empty() {
            observations.push(ModelObservationV1::ToolCatalog {
                tool_definitions: prepared_prompt.tool_definitions.clone(),
            });
        }
        let prompt_compaction = super::prompt_compaction_commit::active_commit(&session)?;
        let context_was_compacted = context_was_compacted
            || prompt_compaction
                .as_ref()
                .is_some_and(|commit| commit.event.turn_id == turn_id);
        let request = GenerateDriverRequest {
            prompt_compaction,
            session_id: session_id.into(),
            turn_id: turn_id.into(),
            loop_index,
            provider_prompt_cache_key,
            provider_prompt_cache_retention: self.config.provider_prompt_cache_retention.clone(),
            system_prompt_manifest_json,
            compression_stats_json,
            context_token_estimate,
            tool_contracts,
            execution_tools,
            prepared_prompt,
            session_config,
            prompt_usage_basis,
            context_was_compacted,
            observations,
            live_content_prefix: input
                .output_token_recovery_partial()
                .unwrap_or_default()
                .into(),
        };
        validate_model_input_budget(
            admission_estimate,
            self.config.model_context_tokens,
            self.config.model_max_output_tokens,
        )?;
        if let Some(prepared) = &prepared_inputs {
            crate::session::turn_input::recovery::freeze_prepared(
                &mut session,
                &prepared.agent_run_id,
                turn_id,
                &prepared.input_ids,
            )?;
        }
        let input_changed =
            self.stage_generate_driver_input_messages(&mut session, session_id, turn_id, input)?;
        if input_changed || prepared_inputs.is_some() {
            // The immutable body and its intake membership share one snapshot write.
            self.session_manager.save_session_owned(session)?;
        }
        Ok(request)
    }

    #[expect(
        clippy::too_many_arguments,
        reason = "prompt preparation keeps session state and execution-only inputs explicit"
    )]
    fn prepare_generate_prompt(
        &self,
        session: &SessionStateSnapshot,
        session_id: &str,
        turn_id: &str,
        input: &TurnInput,
        prepared_agents: &mut Option<PreparedAgentsInstructions>,
        session_config: Option<crate::model::ModelSessionConfig>,
        run_user_message_context: Option<&RunUserMessageContext>,
    ) -> Result<(GeneratePromptProjection, u32), String> {
        let estimate_span = RequestPreparationSpan::new(
            self.request_preparation_observer.as_ref(),
            RequestPreparationStage::Estimate,
            turn_id,
        );
        validate_model_input_budget_config(
            self.config.model_context_tokens,
            self.config.model_max_output_tokens,
        )?;
        let result = self
            .project_generate_prompt_from_session(
                session,
                session_id,
                turn_id,
                input,
                prepared_agents,
                session_config,
                run_user_message_context,
            )
            .map(|projection| {
                let estimate = self.estimate_generate_prompt_admission_tokens(
                    session,
                    projection.prompt_usage_basis.as_ref(),
                    projection.raw_input_token_estimate,
                );
                (projection, estimate)
            });
        if result.is_ok() {
            estimate_span.complete();
        }
        result
    }

    #[expect(
        clippy::too_many_arguments,
        reason = "prompt preparation keeps session state and execution-only inputs explicit"
    )]
    fn project_generate_prompt_from_session(
        &self,
        session: &SessionStateSnapshot,
        session_id: &str,
        turn_id: &str,
        input: &TurnInput,
        prepared_agents: &mut Option<PreparedAgentsInstructions>,
        session_config: Option<crate::model::ModelSessionConfig>,
        run_user_message_context: Option<&RunUserMessageContext>,
    ) -> Result<GeneratePromptProjection, String> {
        let projection_span = RequestPreparationSpan::new(
            self.request_preparation_observer.as_ref(),
            RequestPreparationStage::Projection,
            turn_id,
        );
        let execution_tools = self.tools_port.clone();
        let answer_now = input.answer_now_intervention().is_some();
        let tool_contracts = if answer_now {
            Vec::new()
        } else {
            self.model_tool_contracts_for(&execution_tools)?
        };
        if self.config.question_input == question::QuestionInputCapability::PersistentResponses
            && self.config.allowed_tools.is_none()
            && tool_contracts
                .iter()
                .filter(|contract| contract.name == question::TOOL_NAME)
                .count()
                > 1
        {
            return Err("reserved_user_input_tool_collision".into());
        }
        let tool_definitions = tool_contracts
            .iter()
            .map(|contract| ModelToolDefinition {
                name: contract.name.clone(),
                description: contract.summary.clone(),
                input_schema: contract.input_schema.clone(),
            })
            .collect::<Vec<_>>();
        let base_prompt = self.system_prompt.as_ref().map_err(Clone::clone)?;
        crate::runtime::context_window::validate_model_context_window(
            session.context_window.as_slice(),
            &session.model_semantics,
        )?;
        crate::runtime::context_window::validate_context_window_materialization(session)?;
        let (mut context_messages, runtime_context_anchor_message_id) =
            build_model_context_messages(
                session_id,
                session.context_window.as_slice(),
                match input {
                    TurnInput::HostEvent(input) => Some(input.chat_message(session_id, now_ms())?),
                    TurnInput::CompletionDeliveryRepair { .. } => Some(
                        session
                            .context_window
                            .iter()
                            .rfind(|message| {
                                crate::runtime::context_window::is_reliable_tool_chain_user_anchor(
                                    message,
                                )
                            })
                            .cloned()
                            .ok_or("completion_delivery_user_anchor_missing")?,
                    ),
                    _ => input.user_message().map(|message| {
                        build_input_user_message(session_id, turn_id, input, message)
                    }),
                },
            )?;
        context_messages
            .retain(|message| !super::context_window::is_replaced_runtime_prompt_context(message));
        prompt_projection::normalize_legacy_host_context(
            &mut context_messages,
            self.config.host_prompt.as_ref(),
        );
        let model_messages = context_messages
            .iter()
            .map(|message| {
                let semantics = match session.model_semantics.get(&message.message_id) {
                    Some(semantics) => semantics,
                    None if matches!(message.role, MessageRole::System | MessageRole::User) => {
                        &ModelMessageSemanticsV1::Plain
                    }
                    None => {
                        return Err(format!(
                            "model_message_semantics_missing: messageId={}",
                            message.message_id,
                        ));
                    }
                };
                project_chat_message_to_model_message(message, semantics)
            })
            .collect::<Result<Vec<_>, String>>()?;
        let (mut model_messages, image_observations) =
            project_model_input_images(context_messages.as_slice(), model_messages)?;
        let insertion_index = model_messages
            .iter()
            .position(|message| message.message_id == runtime_context_anchor_message_id)
            .ok_or_else(|| "runtime_context_user_anchor_projection_missing".to_string())?;
        let host_prompt = self.config.host_prompt.as_ref();
        let execution_context = if let Some(cwd) = self
            .tools_port
            .cwd()
            .filter(|_| !answer_now || host_prompt.is_some())
        {
            Some(prompt_projection::build_execution_context_message(
                session_id,
                turn_id,
                cwd,
                self.tools_port.bash_description()?,
            ))
        } else {
            None
        };
        let system_prompt = prompt_projection::with_host_system_instructions(
            base_prompt.as_ref().map(|prompt| prompt.content.clone()),
            host_prompt,
            execution_context
                .as_ref()
                .map(|message| message.content.as_str()),
        );
        let mut runtime_context_messages = Vec::new();
        if host_prompt.is_none() {
            runtime_context_messages.extend(execution_context);
        }
        let legacy_agent_instructions = base_prompt
            .as_ref()
            .filter(|prompt| prompt.legacy)
            .and_then(|_| {
                prompt_projection::build_legacy_agent_instructions_message(
                    session_id,
                    turn_id,
                    &self.config.agent_instructions,
                )
            });
        let legacy_agent_instructions_hash = legacy_agent_instructions
            .as_ref()
            .map(|message| stable_text_hash(&message.content));
        runtime_context_messages.extend(legacy_agent_instructions);
        let revision = self.tools_port.context_observation_revision();
        let agents_instructions = if let Some(prepared) = prepared_agents
            .as_ref()
            .filter(|prepared| prepared.revision == revision)
        {
            let reuse_span = RequestPreparationSpan::new(
                self.request_preparation_observer.as_ref(),
                RequestPreparationStage::AgentsInstructionsReuse,
                turn_id,
            );
            let instructions = prepared.instructions.clone();
            if revision.is_none() {
                *prepared_agents = None;
            }
            reuse_span.complete();
            instructions
        } else {
            let read_span = RequestPreparationSpan::new(
                self.request_preparation_observer.as_ref(),
                RequestPreparationStage::AgentsInstructionsRead,
                turn_id,
            );
            let instructions = self.tools_port.read_agents_instructions()?;
            read_span.complete();
            *prepared_agents = revision
                .filter(|revision| {
                    Some(*revision) == self.tools_port.context_observation_revision()
                })
                .map(|revision| PreparedAgentsInstructions {
                    revision: Some(revision),
                    instructions: instructions.clone(),
                });
            instructions
        };
        let agents_observation = agents_instructions.clone();
        let agents_context_message = match (self.tools_port.cwd(), agents_instructions) {
            (Some(cwd), Some((instructions, _file_hash))) => {
                Some(prompt_projection::build_agents_context_message(
                    session_id,
                    turn_id,
                    cwd,
                    instructions.as_str(),
                ))
            }
            _ => None,
        };
        let agents_context_hash = agents_context_message
            .as_ref()
            .map(|message| stable_text_hash(message.content.as_str()));
        if let Some(message) = agents_context_message {
            runtime_context_messages.push(message);
        }
        let skill_catalog_message = if tool_contracts.iter().any(|contract| {
            contract.name == "read"
                && contract.provider_id.as_deref() == Some(crate::tool::BUILTIN_TOOL_PROVIDER_ID)
        }) {
            prompt_projection::build_skill_catalog_message(
                session_id,
                turn_id,
                self.tools_port.skill_index(),
                skill_catalog_prompt_budget_chars(self.config.model_context_tokens),
            )?
        } else {
            None
        };
        let skill_catalog_hash = skill_catalog_message
            .as_ref()
            .map(|_| self.tools_port.skill_index().snapshot().catalog_hash);
        if let Some(message) = skill_catalog_message {
            runtime_context_messages.push(message);
        }
        // Replayed main observations already contain these exact Core messages.
        // Keep their committed copy; conflicting identities still fail validation.
        runtime_context_messages.retain(|message| !model_messages.contains(message));
        if let Some(partial_content) = input.output_token_recovery_partial() {
            let rejected_tool_calls = input.output_token_recovery_tool_calls();
            if !partial_content.is_empty() || !rejected_tool_calls.is_empty() {
                runtime_context_messages.push(ModelMessageV1 {
                    message_id: format!("message:{turn_id}:output-token-recovery-assistant"),
                    role: ModelMessageRoleV1::Assistant,
                    content: partial_content.to_string(),
                    tool_calls: rejected_tool_calls
                        .iter()
                        .map(|call| ModelToolCallV1 {
                            id: call.call_id.clone(),
                            name: call.tool_name.clone(),
                            args_json: "{}".to_string(),
                        })
                        .collect(),
                    tool_call_id: None,
                    reasoning_content: None,
                });
            }
            runtime_context_messages.extend(rejected_tool_calls.iter().enumerate().map(
                |(index, call)| ModelMessageV1 {
                    message_id: format!(
                        "message:{turn_id}:output-token-recovery-tool-result:{}",
                        index + 1
                    ),
                    role: ModelMessageRoleV1::Tool,
                    content: format!(
                        "Tool call \"{}\" was not executed because the provider hit the output token limit and its arguments may be truncated. Re-issue the tool call with complete arguments.",
                        call.tool_name
                    ),
                    tool_calls: vec![],
                    tool_call_id: Some(call.call_id.clone()),
                    reasoning_content: None,
                },
            ));
        }
        model_messages.splice(insertion_index..insertion_index, runtime_context_messages);
        if let Some((anchor_id, message)) =
            run_user_message_context.and_then(|context| context.project(&context_messages))
        {
            let index = model_messages
                .iter()
                .position(|message| message.message_id == anchor_id)
                .ok_or("run_user_message_context_anchor_projection_missing")?;
            model_messages.insert(index, message);
        }
        let tool_choice = if tool_definitions.is_empty() {
            ModelToolChoice::None
        } else {
            ModelToolChoice::Auto
        };
        let prepared_prompt = PreparedPromptV1::new(
            system_prompt.clone(),
            model_messages,
            tool_definitions.clone(),
            tool_choice,
            self.config.model_max_output_tokens,
        )?;
        let provider_prompt_cache_key = build_provider_prompt_cache_key(
            system_prompt.as_deref(),
            tool_definitions.as_slice(),
            skill_catalog_hash.as_deref(),
            agents_context_hash.as_deref(),
            legacy_agent_instructions_hash.as_deref(),
            self.config.enable_system_prompt_template,
        )?;
        let prompt_usage_basis = super::prompt_usage::PromptUsageBasisV1::from_prompt_with_images(
            &prepared_prompt,
            session_config.as_ref(),
            &image_observations,
        )?;
        let raw_input_token_estimate = prompt_usage_basis.estimated_input_tokens();
        let prompt_usage_basis = Some(prompt_usage_basis);
        projection_span.complete();
        Ok(GeneratePromptProjection {
            prepared_prompt,
            execution_tools,
            tool_contracts,
            session_config,
            raw_input_token_estimate,
            prompt_usage_basis,
            context_was_compacted: false,
            source_context_revision: session.context_revision()?,
            input: input.clone(),
            observation_revision: revision,
            agents_instructions: agents_observation,
            skill_catalog_revision: self.tools_port.skill_index().snapshot().catalog_hash,
            image_observations,
            provider_prompt_cache_key,
            system_prompt_manifest_json: base_prompt
                .as_ref()
                .map(|prompt| prompt.manifest_json.clone()),
        })
    }

    fn estimate_generate_prompt_admission_tokens(
        &self,
        session: &SessionStateSnapshot,
        basis: Option<&super::prompt_usage::PromptUsageBasisV1>,
        raw_estimate: u32,
    ) -> u32 {
        if let (Some(anchor), Some(basis)) = (&session.history.prompt_usage_anchor, basis) {
            if let Some(estimate) = anchor.estimate(basis) {
                return estimate;
            }
        }
        u64::from(raw_estimate)
            .saturating_mul(u64::from(
                self.config.prompt_token_estimate_scale_basis_points,
            ))
            .saturating_add(9999)
            .checked_div(10000)
            .unwrap_or(u64::from(raw_estimate))
            .min(u64::from(u32::MAX)) as u32
    }

    fn generate_projection_is_current(
        &self,
        projection: &GeneratePromptProjection,
        session: &SessionStateSnapshot,
        input: &TurnInput,
        session_config: &Option<crate::model::ModelSessionConfig>,
        turn_id: &str,
        prepared_agents: &mut Option<PreparedAgentsInstructions>,
    ) -> Result<bool, String> {
        if projection.session_config != *session_config
            || projection.source_context_revision != session.history.context_revision
            || projection.input != *input
            || !Arc::ptr_eq(
                &projection.execution_tools.dynamic_tool_registry(),
                &self.tools_port.dynamic_tool_registry(),
            )
            || projection.skill_catalog_revision
                != self.tools_port.skill_index().snapshot().catalog_hash
        {
            return Ok(false);
        }
        let revision = self.tools_port.context_observation_revision();
        if projection.observation_revision != revision {
            return Ok(false);
        }
        if revision.is_some() {
            return Ok(true);
        }
        // Without a Host revision the source must be read again, but an unchanged
        // observation can still reuse the already constructed model projection.
        let read_span = RequestPreparationSpan::new(
            self.request_preparation_observer.as_ref(),
            RequestPreparationStage::AgentsInstructionsRead,
            turn_id,
        );
        let instructions = self.tools_port.read_agents_instructions()?;
        read_span.complete();
        let unchanged = instructions == projection.agents_instructions;
        if !unchanged {
            *prepared_agents = Some(PreparedAgentsInstructions {
                revision: None,
                instructions,
            });
        }
        Ok(unchanged)
    }

    fn resolve_model_input_images(
        &self,
        session_id: &str,
        mut messages: Vec<ModelMessageV1>,
        references: Vec<ModelInputImageObservationV1>,
    ) -> Result<ResolvedModelInputImages, String> {
        let mut images = Vec::with_capacity(references.len());
        let mut observations = Vec::with_capacity(references.len());
        for observation in references {
            match self.resolve_model_input_image_source(session_id, &observation.source)? {
                ResolvedImageSource::Available(content_type, placeholder, bytes) => {
                    images.push(ModelInputImageV1 {
                        message_id: observation.message_id.clone(),
                        content_type,
                        placeholder,
                        data_base64: base64::engine::general_purpose::STANDARD.encode(bytes),
                    });
                    observations.push(observation);
                }
                ResolvedImageSource::Unavailable(notice) => {
                    let message = messages
                        .iter_mut()
                        .find(|m| m.message_id == observation.message_id)
                        .ok_or("model_input_image_message_missing")?;
                    if observation.message_id.ends_with(":image-observation") {
                        let label = match &observation.source {
                            ModelInputImageSourceRefV1::InputRef { .. } => "attached input",
                            ModelInputImageSourceRefV1::ExecutionFile { image } => &image.path,
                        };
                        let line = format!("{} {label}", observation.source.placeholder());
                        message.content = message.content.replace(&line, &notice);
                    } else {
                        message.content.push_str(&format!("\n{notice}"));
                    }
                }
            }
        }
        Ok((messages, images, observations))
    }
    fn resolve_model_input_image_source(
        &self,
        session_id: &str,
        source: &ModelInputImageSourceRefV1,
    ) -> Result<ResolvedImageSource, String> {
        // Wire validity is separate from the availability of an external image.
        // Historical observations must not make the AgentRun depend on a mutable file.
        source.validate()?;
        let (content_type, placeholder, label, resolved) = match source {
            ModelInputImageSourceRefV1::InputRef {
                input_ref,
                content_type,
                placeholder,
            } => {
                let resolved = match self.model_input_image_resolver.as_ref() {
                    Some(resolver) => resolver
                        .resolve(input_ref.as_str(), content_type.as_str())
                        .and_then(|bytes| {
                            let (actual_content_type, _, _) =
                                crate::model::prepared_prompt::inspect_model_input_image(
                                    bytes.as_slice(),
                                )?;
                            if actual_content_type != content_type {
                                return Err("model_input_image_content_type_mismatch".to_string());
                            }
                            Ok(bytes)
                        }),
                    None => Err("model_input_image_resolver_missing".to_string()),
                };
                (content_type, placeholder, input_ref.as_str(), resolved)
            }
            ModelInputImageSourceRefV1::ExecutionFile { image } => {
                if let Some(bytes) = self
                    .runtime_store
                    .load_model_input_image(session_id, &image.sha256)?
                {
                    let (content_type, width, height) =
                        crate::model::prepared_prompt::inspect_model_input_image(&bytes)?;
                    if content_type != image.content_type
                        || width != image.width_px
                        || height != image.height_px
                        || bytes.len() as u64 != image.byte_length
                    {
                        return Err("model_input_image_stored_metadata_mismatch".into());
                    }
                    return Ok(ResolvedImageSource::Available(
                        image.content_type.clone(),
                        image.placeholder.clone(),
                        bytes,
                    ));
                }
                // Released references without retained pixels are reconstructed once
                // from their authoritative source, including its original digest.
                let resolved = match self.tools_port.resolve_execution_model_input_image(image) {
                    Ok(bytes) => {
                        self.runtime_store.save_model_input_image(
                            session_id,
                            &image.sha256,
                            &bytes,
                        )?;
                        Ok(bytes)
                    }
                    Err(error) => {
                        if matches!(&error, ExecutionModelInputImageError::FileSystem(failure)
                            if failure.kind == ExecutionFileSystemErrorKind::HostUnavailable)
                        {
                            // Host admission/transport failure is not a missing historical source.
                            // Do not send a model request with pixels omitted for this failure.
                            return Err(error.to_string());
                        }
                        Err(error.to_string())
                    }
                };
                (
                    &image.content_type,
                    &image.placeholder,
                    image.path.as_str(),
                    resolved,
                )
            }
        };
        Ok(match resolved {
            Ok(bytes) => {
                ResolvedImageSource::Available(content_type.clone(), placeholder.clone(), bytes)
            }
            Err(error) => ResolvedImageSource::Unavailable(format!(
                "{placeholder} Image observation unavailable: {label}. {error}. The original pixels are not included in this request; re-read the source if needed."
            )),
        })
    }

    fn stage_generate_driver_input_messages(
        &self,
        session: &mut SessionStateSnapshot,
        session_id: &str,
        turn_id: &str,
        input: &TurnInput,
    ) -> Result<bool, String> {
        if input.output_token_recovery_partial().is_some() {
            return Ok(false);
        }
        if let TurnInput::HostEvent(input) = input {
            let message = input.chat_message(session_id, now_ms())?;
            if let Some(existing) = session
                .messages
                .iter()
                .find(|m| m.message_id == message.message_id)
            {
                if crate::session::host_event_input::host_event_origin(session_id, existing)?
                    .as_ref()
                    != Some(input)
                {
                    return Err("host_event_input_identity_conflict".to_string());
                }
                return Ok(false);
            }
            session
                .model_semantics
                .insert(message.message_id.clone(), ModelMessageSemanticsV1::Plain);
            session.messages.push(message);
            refresh_session_context_window(session);
            return Ok(true);
        }
        let user_message = input.user_message();
        if user_message.is_none() {
            return Ok(false);
        }
        if model_input_already_persisted(session, session_id, turn_id) {
            return Ok(false);
        }
        let message = build_input_user_message(
            session_id,
            turn_id,
            input,
            user_message.expect("user message is checked above"),
        );
        session
            .model_semantics
            .insert(message.message_id.clone(), ModelMessageSemanticsV1::Plain);
        session.messages.push(message);
        refresh_session_context_window(session);
        Ok(true)
    }

    pub(super) async fn close_unpaired_tool_calls_for_new_turn(
        &self,
        session: &mut SessionStateSnapshot,
        session_id: &str,
        turn_id: &str,
        input: &TurnInput,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
    ) -> Result<usize, String> {
        let open_tool_call_ids =
            crate::runtime::context_window::trailing_unpaired_model_tool_call_ids(
                session.messages.as_slice(),
                &session.model_semantics,
            )?;
        if open_tool_call_ids.is_empty() {
            return Ok(0);
        }
        let open_call_by_id = open_tool_call_ids
            .iter()
            .map(|tool_call_id| {
                (
                    tool_call_id.clone(),
                    find_model_assistant_semantics_tool_call(session, tool_call_id.as_str()),
                )
            })
            .collect::<HashMap<_, _>>();
        let now = now_ms();
        let mut result_by_call_id = HashMap::<String, ToolExecutionResult>::new();
        for tool_call_id in &open_tool_call_ids {
            let call = open_call_by_id.get(tool_call_id).cloned().unwrap_or(None);
            if let Some((intent, effective_call, result)) = call
                .as_ref()
                .map(|call| self.recover_interrupted_tool_execution_result(session_id, call))
                .transpose()?
                .flatten()
            {
                if let Some(sink) = tool_safe_point {
                    let agent_run_id = intent
                        .agent_run_identity
                        .as_ref()
                        .ok_or_else(|| {
                            "interrupted tool recovery requires AgentRun identity".to_string()
                        })?
                        .agent_run_id
                        .clone();
                    sink.commit(ToolSafePoint::DurableToolCall {
                        session_id: intent.session_id.clone(),
                        turn_id: intent.turn_id.clone(),
                        agent_run_id: agent_run_id.clone(),
                        call: effective_call.clone(),
                        provider_id: intent.provider_id.clone(),
                        tool_contract_digest: intent.tool_contract_digest.clone(),
                        recorded_at_ms: intent.recorded_at_ms,
                    })?;
                    sink.commit(ToolSafePoint::DurableReceipt {
                        session_id: intent.session_id,
                        turn_id: intent.turn_id,
                        agent_run_id,
                        call: effective_call,
                        result: result.clone(),
                    })?;
                }
                result_by_call_id.insert(tool_call_id.clone(), result);
            }
        }
        for tool_call_id in open_tool_call_ids.iter() {
            if result_by_call_id.contains_key(tool_call_id) {
                continue;
            }
            let call = open_call_by_id.get(tool_call_id).cloned().unwrap_or(None);
            let permission = call.as_ref().map(|call| {
                self.evaluate_tool_permission_decision(
                    call.tool_name.as_str(),
                    Some(call.args_json.as_str()),
                )
            });
            result_by_call_id.insert(
                tool_call_id.clone(),
                unpaired_tool_call_closed_result(
                    session_id,
                    turn_id,
                    tool_call_id,
                    call.as_ref(),
                    permission.as_ref(),
                    matches!(input, TurnInput::HostEvent(_)),
                    now,
                ),
            );
        }
        let results = open_tool_call_ids
            .iter()
            .filter_map(|tool_call_id| result_by_call_id.remove(tool_call_id))
            .collect::<Vec<_>>();
        if results.is_empty() {
            return Ok(0);
        }
        let summary = tool_context_writer::write_tool_results_to_context(
            &self.message_handler,
            session,
            results.as_slice(),
        )?;
        Ok(summary.tool_messages_written)
    }

    /// Read-only admission plan for starting a new user turn. It rebuilds the
    /// durable history, finds trailing unpaired tool calls, reads their
    /// execution evidence, and decides how each one closes. It writes nothing:
    /// no receipt, no session record, no runtime event, no clock, no random
    /// identity.
    pub fn plan_new_user_turn_closures(
        &self,
        session_id: &str,
        session_records: &[crate::session::SessionLogRecord],
        trigger_agent_run_id: &str,
        trigger_turn_id: &str,
        expected_session_sequence: u64,
        now_ms: i64,
    ) -> Result<crate::runtime::contracts::NewUserTurnClosurePlanV1, String> {
        let snapshot = crate::session::restore_runtime_snapshot_from_session_records(
            session_id,
            session_records,
        )?;
        let origins = session_records
            .iter()
            .filter_map(|record| {
                crate::session::recovery::ToolCallRecoveryOrigin::from_record(record).transpose()
            })
            .collect::<Result<Vec<_>, _>>()?;
        self.plan_new_user_turn_closures_with_snapshot(
            session_id,
            &snapshot,
            &origins,
            (trigger_agent_run_id, trigger_turn_id),
            expected_session_sequence,
            now_ms,
        )
    }

    /// Admission planning from a streamed, canonical recovery result.
    pub fn plan_new_user_turn_closures_from_recovery(
        &self,
        session_id: &str,
        recovery: &crate::session::recovery::SessionRecoveryResult,
        trigger_agent_run_id: &str,
        trigger_turn_id: &str,
        expected_session_sequence: u64,
        now_ms: i64,
    ) -> Result<crate::runtime::contracts::NewUserTurnClosurePlanV1, String> {
        self.plan_new_user_turn_closures_with_snapshot(
            session_id,
            &recovery.snapshot,
            &recovery.tool_call_origins,
            (trigger_agent_run_id, trigger_turn_id),
            expected_session_sequence,
            now_ms,
        )
    }

    /// Plans admission using a verified working snapshot and original call records.
    /// Callers retain all matching origins, including closed or tombstoned calls,
    /// so reused call identities remain ambiguous rather than selecting one.
    #[expect(
        clippy::too_many_arguments,
        reason = "admission binds the verified snapshot and original call records to its trigger"
    )]
    pub fn plan_new_user_turn_closures_with_verified_snapshot(
        &self,
        session_id: &str,
        snapshot: &SessionStateSnapshot,
        tool_call_records: &[crate::session::SessionLogRecord],
        trigger_agent_run_id: &str,
        trigger_turn_id: &str,
        expected_session_sequence: u64,
        now_ms: i64,
    ) -> Result<crate::runtime::contracts::NewUserTurnClosurePlanV1, String> {
        if snapshot.session_id != session_id {
            return Err("closure_planner_snapshot_session_mismatch".into());
        }
        if tool_call_records.iter().any(|record| {
            record.event_type != crate::session::SessionRecordType::ToolCall
                || record.session_id != session_id
        }) {
            return Err("closure_planner_tool_call_source_mismatch".into());
        }
        let origins = tool_call_records
            .iter()
            .filter_map(|record| {
                crate::session::recovery::ToolCallRecoveryOrigin::from_record(record).transpose()
            })
            .collect::<Result<Vec<_>, _>>()?;
        self.plan_new_user_turn_closures_with_snapshot(
            session_id,
            snapshot,
            &origins,
            (trigger_agent_run_id, trigger_turn_id),
            expected_session_sequence,
            now_ms,
        )
    }

    fn plan_new_user_turn_closures_with_snapshot(
        &self,
        session_id: &str,
        snapshot: &crate::session::state::SessionStateSnapshot,
        tool_call_origins: &[crate::session::recovery::ToolCallRecoveryOrigin],
        trigger: (&str, &str),
        expected_session_sequence: u64,
        now_ms: i64,
    ) -> Result<crate::runtime::contracts::NewUserTurnClosurePlanV1, String> {
        let (trigger_agent_run_id, trigger_turn_id) = trigger;
        let open_tool_call_ids =
            crate::runtime::context_window::trailing_unpaired_model_tool_call_ids(
                snapshot.messages.as_slice(),
                &snapshot.model_semantics,
            )?;
        let mut evidence_preconditions = Vec::new();
        let mut closures = Vec::new();
        for tool_call_id in &open_tool_call_ids {
            let call = find_model_assistant_semantics_tool_call(snapshot, tool_call_id.as_str())
                .ok_or_else(|| {
                    format!("trailing unpaired tool call {tool_call_id} has no assistant semantics")
                })?;
            let (original_agent_run_id, original_turn_id, call_event_id) =
                locate_tool_call_record(tool_call_origins, tool_call_id.as_str())?;
            let evidence = self.read_unpaired_tool_call_evidence(session_id, &call)?;
            let effective_call = evidence
                .as_ref()
                .map(|evidence| evidence.effective_call.clone())
                .unwrap_or_else(|| crate::model::ToolCallEnvelope {
                    id: call.tool_call_id.clone(),
                    name: call.tool_name.clone(),
                    args_json: call.args_json.clone(),
                });
            let model_args_digest = super::tool_execution::sha256_digest(call.args_json.as_bytes());
            let precondition = match evidence.as_ref() {
                Some(evidence) => crate::runtime::contracts::ClosureEvidencePreconditionV1 {
                    call_id: tool_call_id.clone(),
                    source_turn_id: evidence.source_turn_id.clone(),
                    intent_event_id: evidence.intent_event_id.clone(),
                    receipt_event_id: evidence.receipt_event_id.clone(),
                    receipt_present: evidence.receipt.is_some(),
                    expected_receipt_event_id: evidence.receipt.is_none().then(|| {
                        super::tool_execution::tool_execution_receipt_event_id(
                            session_id,
                            evidence.source_turn_id.as_str(),
                            tool_call_id.as_str(),
                        )
                    }),
                    model_args_digest: evidence.intent.model_args_digest.clone(),
                },
                None => crate::runtime::contracts::ClosureEvidencePreconditionV1 {
                    call_id: tool_call_id.clone(),
                    source_turn_id: original_turn_id.clone(),
                    intent_event_id: String::new(),
                    receipt_event_id: None,
                    receipt_present: false,
                    expected_receipt_event_id: None,
                    model_args_digest,
                },
            };
            let (recovery, result) = match evidence.as_ref() {
                Some(evidence) if evidence.receipt.is_some() => {
                    let result = evidence
                        .receipt
                        .as_ref()
                        .expect("checked receipt")
                        .decode_result()?;
                    ("receipt".to_string(), result)
                }
                Some(evidence) => (
                    "indeterminate".to_string(),
                    super::tool_execution::indeterminate_tool_execution_result(&evidence.intent),
                ),
                None => {
                    let permission = self.evaluate_tool_permission_decision(
                        call.tool_name.as_str(),
                        Some(call.args_json.as_str()),
                    );
                    (
                        "not_executed".to_string(),
                        unpaired_tool_call_closed_result(
                            session_id,
                            trigger_turn_id,
                            tool_call_id.as_str(),
                            Some(&call),
                            Some(&permission),
                            false,
                            now_ms,
                        ),
                    )
                }
            };
            evidence_preconditions.push(precondition);
            closures.push(crate::runtime::contracts::UnpairedToolCallClosureV1 {
                recovery,
                session_id: session_id.to_string(),
                turn_id: original_turn_id,
                agent_run_id: original_agent_run_id,
                call: effective_call,
                result,
                call_event_id,
                trigger_agent_run_id: trigger_agent_run_id.to_string(),
                trigger_turn_id: trigger_turn_id.to_string(),
            });
        }
        Ok(crate::runtime::contracts::NewUserTurnClosurePlanV1 {
            session_id: session_id.to_string(),
            expected_session_sequence,
            trigger_agent_run_id: trigger_agent_run_id.to_string(),
            trigger_turn_id: trigger_turn_id.to_string(),
            evidence_preconditions,
            closures,
        })
    }
}

fn build_input_user_message(
    session_id: &str,
    turn_id: &str,
    input: &TurnInput,
    message: &str,
) -> ChatMessage {
    let mut current = prompt_projection::build_current_user_message(session_id, turn_id, message);
    current.metadata.insert(
        MESSAGE_SEMANTIC_KIND_META_KEY.into(),
        input.semantic_kind().into(),
    );
    if matches!(
        input,
        TurnInput::UserMessage(_)
            | TurnInput::UserMessageBatch { .. }
            | TurnInput::TurnSupplement { .. }
    ) {
        current.content = message.to_owned();
    }
    crate::session::turn_input::attachments::apply_user_input_attachments(
        &mut current,
        input.attachments(),
    );
    current
}

fn locate_tool_call_record(
    origins: &[crate::session::recovery::ToolCallRecoveryOrigin],
    tool_call_id: &str,
) -> Result<(String, String, Option<String>), String> {
    let mut found: Option<(&str, &str, &str)> = None;
    for origin in origins
        .iter()
        .filter(|origin| origin.call_id == tool_call_id)
    {
        if let Some((run, turn, _)) = found {
            if run != origin.agent_run_id || turn != origin.turn_id {
                return Err(format!(
                    "tool_call {tool_call_id} identity is ambiguous across session records"
                ));
            }
        }
        found = Some((&origin.agent_run_id, &origin.turn_id, &origin.event_id));
    }
    found
        .map(|(run, turn, event)| (run.into(), turn.into(), Some(event.into())))
        .ok_or_else(|| format!("tool_call {tool_call_id} has no durable session record"))
}

fn unpaired_tool_call_closed_result(
    session_id: &str,
    trigger_turn_id: &str,
    tool_call_id: &str,
    call: Option<&crate::runtime::contracts::ToolCall>,
    permission: Option<&PermissionDecision>,
    is_host_event: bool,
    now_ms: i64,
) -> ToolExecutionResult {
    let tool_name = call
        .map(|call| call.tool_name.clone())
        .unwrap_or_else(|| "unknown".to_string());
    let normalized_input = permission
        .map(|decision| json!(decision.normalized_input))
        .unwrap_or(Value::Null);
    let permission_decision = permission
        .map(PermissionDecision::audit_json)
        .unwrap_or(Value::Null);
    let (reason, message) = if is_host_event {
        (
            "unpaired_tool_call_closed_by_host_event",
            "The previous tool call had no recorded tool result before a host event turn started; the tool call was not executed by this recovery step.",
        )
    } else {
        (
            "unpaired_tool_call_closed_by_new_user_turn",
            "The previous tool call had no recorded tool result before a new user turn started; the tool call was not executed by this recovery step.",
        )
    };
    ToolExecutionResult {
        tool_call_id: tool_call_id.to_string(),
        tool_name: tool_name.clone(),
        status: "blocked".to_string(),
        content:
            "The previous unpaired tool call was closed before execution; it was not replayed."
                .to_string(),
        details: json!({
            "schema": "tool_result_tombstone_v1",
            "status": "blocked",
            "reason": reason,
            "message": message,
            "sessionId": session_id,
            "turnId": trigger_turn_id,
            "toolCallId": tool_call_id,
            "toolName": tool_name,
            "normalizedInput": normalized_input,
            "permissionDecision": permission_decision,
        }),
        facts: Vec::new(),
        error: Some(ToolErrorInfo::new(
            ToolFailureKind::Cancelled,
            "unpaired tool call closed before execution",
            "Unpaired tool call closed before execution",
        )),
        started_at_ms: now_ms,
        completed_at_ms: now_ms,
        latency_ms: 0,
        parallel_group: None,
        transition_reason: Some(reason.to_string()),
    }
}

fn skill_catalog_prompt_budget_chars(context_limit_tokens: u32) -> usize {
    let proportional = (context_limit_tokens as usize)
        .saturating_mul(2)
        .saturating_div(100)
        .saturating_mul(4);
    proportional.clamp(8_000, 65_536)
}

fn build_model_context_messages(
    session_id: &str,
    base_context_window: &[ChatMessage],
    current_input: Option<ChatMessage>,
) -> Result<(Vec<ChatMessage>, String), String> {
    let continuation_anchor = if current_input.is_none() {
        let (last_model_message_index, last_model_message) = base_context_window
            .iter()
            .enumerate()
            .rev()
            .find(|(_, message)| message.role != MessageRole::System)
            .ok_or_else(|| "tool_continuation_requires_transcript".to_string())?;
        if last_model_message.role != MessageRole::Tool {
            return Err(format!(
                "tool_continuation_requires_tool_result_tail: messageId={} role={:?}",
                last_model_message.message_id, last_model_message.role
            ));
        }
        if let Some(message) = base_context_window[last_model_message_index.saturating_add(1)..]
            .iter()
            .find(|message| !crate::runtime::context_window::is_lifecycle_hook_context(message))
        {
            return Err(format!(
                "tool_continuation_trailing_context_invalid: messageId={}",
                message.message_id
            ));
        }
        Some(
            base_context_window[..last_model_message_index]
                .iter()
                .rfind(|message| {
                    crate::runtime::context_window::is_reliable_tool_chain_user_anchor(message)
                })
                .map(|message| message.message_id.clone())
                .ok_or_else(|| "tool_continuation_reliable_user_anchor_missing".to_string())?,
        )
    } else {
        None
    };

    let mut context_messages = base_context_window.to_vec();
    if let Some(anchor_message_id) = continuation_anchor.as_deref() {
        let mut lifecycle_contexts = context_messages
            .iter()
            .rposition(|message| message.role == MessageRole::Tool)
            .map(|last_tool_index| context_messages.split_off(last_tool_index + 1))
            .unwrap_or_default();
        if !lifecycle_contexts.is_empty() {
            for message in &mut lifecycle_contexts {
                message.role = MessageRole::User;
            }
            let anchor_index = context_messages
                .iter()
                .position(|message| message.message_id == anchor_message_id)
                .expect("resolved continuation anchor remains in context");
            context_messages.splice(anchor_index..anchor_index, lifecycle_contexts);
        }
    }
    let anchor_message_id = if let Some(current) = current_input {
        let message_id = current.message_id.clone();
        match context_messages
            .iter()
            .find(|message| message.message_id == current.message_id)
        {
            Some(existing)
                if existing.role == current.role && existing.content == current.content => {}
            Some(_) => return Err("current_user_message_identity_conflict".to_string()),
            None => context_messages.push(current),
        }
        message_id
    } else {
        continuation_anchor.expect("tool continuation anchor is resolved above")
    };
    let anchor_message_id =
        project_admitted_user_inputs(session_id, &mut context_messages, anchor_message_id)?;
    Ok((context_messages, anchor_message_id))
}

// Admission and the prepared input batch are two records of one user turn.
fn project_admitted_user_inputs(
    session_id: &str,
    messages: &mut Vec<ChatMessage>,
    mut anchor_message_id: String,
) -> Result<String, String> {
    let driver_prefix = format!("msg:{session_id}:");
    let drivers = messages
        .iter()
        .enumerate()
        .filter_map(|(index, driver)| {
            if driver.role != MessageRole::User
                || driver
                    .metadata
                    .get(MESSAGE_SEMANTIC_KIND_META_KEY)
                    .map(String::as_str)
                    != Some(MESSAGE_SEMANTIC_USER_REQUEST)
            {
                return None;
            }
            let source_id = if let Some(source_id) = driver
                .metadata
                .get(crate::runtime::keys::metadata::LEGACY_FORK_USER_INPUT_SOURCE)
            {
                source_id.clone()
            } else {
                let turn_id = driver
                    .message_id
                    .strip_prefix(&driver_prefix)?
                    .strip_suffix(":driver_user")?;
                format!("message:{turn_id}:user")
            };
            Some((source_id, index))
        })
        .collect::<HashMap<_, _>>();
    let mut replaced = HashSet::new();
    for index in 0..messages.len() {
        let source = &messages[index];
        if source.role != MessageRole::User {
            continue;
        }
        let Some(&driver_index) = drivers.get(&source.message_id) else {
            continue;
        };
        let source_id = source.message_id.clone();
        let source_images = read_message_image_sources(source)?;
        let driver = &mut messages[driver_index];
        if !source_images.is_empty() && !merge_admitted_user_images(driver, source_images)? {
            continue;
        }
        if source_id == anchor_message_id {
            anchor_message_id = driver.message_id.clone();
        }
        replaced.insert(source_id);
    }
    messages.retain(|message| !replaced.contains(&message.message_id));
    Ok(anchor_message_id)
}

fn merge_admitted_user_images(
    driver: &mut ChatMessage,
    source_images: Vec<ModelInputImageSourceRefV1>,
) -> Result<bool, String> {
    use crate::runtime::keys::metadata::{MODEL_INPUT_IMAGES, MODEL_INPUT_IMAGE_SOURCES};

    let mut driver_images = read_message_image_sources(driver)?;
    let mut missing_placeholders = Vec::new();
    for image in source_images {
        if driver_images.contains(&image) {
            continue;
        }
        let placeholder = image.placeholder();
        // Keep the admission when the two records assign the same marker to
        // different images. Reusing that marker would discard one attachment.
        if driver_images
            .iter()
            .any(|other| other.placeholder() == placeholder)
        {
            return Ok(false);
        }
        match driver.content.match_indices(placeholder).count() {
            0 => missing_placeholders.push(placeholder.to_owned()),
            1 => {}
            _ => return Ok(false),
        }
        driver_images.push(image);
    }
    for placeholder in missing_placeholders {
        driver.content.push('\n');
        driver.content.push_str(&placeholder);
    }
    driver.metadata.remove(MODEL_INPUT_IMAGES);
    driver.metadata.insert(
        MODEL_INPUT_IMAGE_SOURCES.into(),
        serde_json::to_string(&driver_images).map_err(|error| error.to_string())?,
    );
    Ok(true)
}

fn read_message_image_sources(
    message: &ChatMessage,
) -> Result<Vec<ModelInputImageSourceRefV1>, String> {
    use crate::runtime::keys::metadata::{MODEL_INPUT_IMAGES, MODEL_INPUT_IMAGE_SOURCES};

    let mut sources = Vec::new();
    if let Some(raw) = message.metadata.get(MODEL_INPUT_IMAGES) {
        let references: Vec<ModelInputImageRefV1> =
            serde_json::from_str(raw).map_err(|error| error.to_string())?;
        sources.extend(references.into_iter().map(|reference| {
            ModelInputImageSourceRefV1::InputRef {
                input_ref: reference.input_ref,
                content_type: reference.content_type,
                placeholder: reference.placeholder,
            }
        }));
    }
    if message.role != MessageRole::Tool {
        if let Some(raw) = message.metadata.get(MODEL_INPUT_IMAGE_SOURCES) {
            let observed: Vec<ModelInputImageSourceRefV1> =
                serde_json::from_str(raw).map_err(|error| error.to_string())?;
            sources.extend(observed);
        }
    }
    Ok(sources)
}

fn project_model_input_images(
    messages: &[ChatMessage],
    model_messages: Vec<ModelMessageV1>,
) -> Result<(Vec<ModelMessageV1>, Vec<ModelInputImageObservationV1>), String> {
    let mut observations = Vec::new();
    for message in messages {
        for source in read_message_image_sources(message)? {
            source.validate()?;
            observations.push(ModelInputImageObservationV1 {
                message_id: message.message_id.clone(),
                source,
            });
        }
    }
    let mut projected = Vec::with_capacity(model_messages.len());
    let mut pending = Vec::new();
    for (index, (message, model_message)) in messages.iter().zip(model_messages).enumerate() {
        projected.push(model_message);
        if message.role == MessageRole::Tool {
            if let Some(raw) = message
                .metadata
                .get(crate::runtime::keys::metadata::MODEL_INPUT_IMAGE_SOURCES)
            {
                let sources: Vec<ModelInputImageSourceRefV1> =
                    serde_json::from_str(raw).map_err(|e| e.to_string())?;
                pending.extend(sources);
            }
        }
        let batch_ends = message.role == MessageRole::Tool
            && messages
                .get(index + 1)
                .is_none_or(|next| next.role != MessageRole::Tool);
        if !batch_ends || pending.is_empty() {
            continue;
        }
        let message_id = format!("{}:image-observation", message.message_id);
        let mut content = String::from(
            "Model-visible image observations from the preceding tool result batch:\n",
        );
        for source in pending.drain(..) {
            source.validate()?;
            let label = match &source {
                ModelInputImageSourceRefV1::InputRef { .. } => "attached input",
                ModelInputImageSourceRefV1::ExecutionFile { image } => &image.path,
            };
            content.push_str(&format!("{} {label}\n", source.placeholder()));
            observations.push(ModelInputImageObservationV1 {
                message_id: message_id.clone(),
                source,
            });
        }
        projected.push(ModelMessageV1 {
            message_id,
            role: ModelMessageRoleV1::User,
            content: content.trim_end().into(),
            tool_calls: Vec::new(),
            tool_call_id: None,
            reasoning_content: None,
        });
    }
    Ok((projected, observations))
}

pub(super) fn estimate_prepared_prompt_input_tokens(
    prepared_prompt: &PreparedPromptV1,
) -> Result<u32, String> {
    crate::model::prepared_prompt::estimate_prepared_prompt_tokens(prepared_prompt, None)
        .map(|estimate| estimate.total_tokens())
}

fn validate_model_input_budget_config(
    model_context_tokens: u32,
    main_max_output_tokens: u32,
) -> Result<u32, String> {
    model_context_tokens
        .checked_sub(main_max_output_tokens)
        .filter(|tokens| *tokens > 0)
        .ok_or_else(|| {
            format!(
                "model_context_budget_invalid: modelContextTokens={model_context_tokens} mainMaxOutputTokens={main_max_output_tokens}"
            )
        })
}

fn validate_model_input_budget(
    estimated_tokens: u32,
    model_context_tokens: u32,
    main_max_output_tokens: u32,
) -> Result<u32, String> {
    let main_input_limit_tokens =
        validate_model_input_budget_config(model_context_tokens, main_max_output_tokens)?;
    if estimated_tokens > main_input_limit_tokens {
        return Err(format!(
            "model_context_budget_exceeded: estimatedTokens={estimated_tokens} mainInputLimitTokens={main_input_limit_tokens}"
        ));
    }
    Ok(estimated_tokens)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn query_loop_repair_tombstone_diagnostics_match_trigger() {
        for (is_host_event, trigger, expected_reason) in [
            (
                false,
                "a new user turn",
                "unpaired_tool_call_closed_by_new_user_turn",
            ),
            (
                true,
                "a host event turn",
                "unpaired_tool_call_closed_by_host_event",
            ),
        ] {
            let result = unpaired_tool_call_closed_result(
                "session",
                "turn",
                "call",
                None,
                None,
                is_host_event,
                42,
            );
            assert_eq!(result.details["schema"], "tool_result_tombstone_v1");
            assert_eq!(result.status, "blocked");
            assert_eq!(result.details["reason"], expected_reason);
            assert_eq!(result.transition_reason.as_deref(), Some(expected_reason));
            assert_eq!(
                result.details["message"],
                format!(
                    "The previous tool call had no recorded tool result before {trigger} started; the tool call was not executed by this recovery step."
                )
            );
        }
    }
}
