from typing import Annotated, Literal

from ninja.responses import codes_4xx, codes_5xx
from pydantic import Field, JsonValue, model_validator

from app_core.feature_access import WorkspaceNavigationItem

from .model_access_schema import ChangeModelAccess
from .schema import ErrorResponse, ModelResponse, StrictSchema


COMMON_ERROR_RESPONSES = {
    codes_4xx: ErrorResponse,
    codes_5xx: ErrorResponse,
}


WorkspaceNavigationItems = Annotated[
    list[WorkspaceNavigationItem], Field(json_schema_extra={"uniqueItems": True})
] | None


class WorkspaceResponse(StrictSchema):
    id: str
    name: str
    avatar_url: str | None
    description: str
    status: str
    role: Literal["owner", "admin", "member"]
    navigation_items: WorkspaceNavigationItems
    feature_items: WorkspaceNavigationItems


class WorkspacesEnvelope(StrictSchema):
    workspaces: list[WorkspaceResponse]


class WorkspaceEnvelope(StrictSchema):
    workspace: WorkspaceResponse


class WorkspaceMemberResponse(StrictSchema):
    membership_id: str
    user_id: str
    email: str
    display_name: str
    role: Literal["owner", "admin", "member"]
    created_at: str


class WorkspaceMemberListItem(WorkspaceMemberResponse):
    identity_groups_paused: bool | None = None


class WorkspaceMembersEnvelope(StrictSchema):
    members: list[WorkspaceMemberListItem]


class WorkspaceMemberEnvelope(StrictSchema):
    member: WorkspaceMemberResponse


class WorkspaceGroupResponse(StrictSchema):
    id: str
    name: str
    kind: Literal["custom", "all_members"]
    identity_managed: bool
    created_at: str


class WorkspaceGroupEnvelope(StrictSchema):
    group: WorkspaceGroupResponse


class WorkspaceGroupsEnvelope(StrictSchema):
    groups: list[WorkspaceGroupResponse]


class WorkspaceGroupMemberListItem(WorkspaceMemberResponse):
    source_count: int | None = Field(default=None, ge=1)


class WorkspaceGroupMembersEnvelope(StrictSchema):
    members: list[WorkspaceGroupMemberListItem]


class WorkspaceOwnershipTransferredResponse(StrictSchema):
    owner: WorkspaceMemberResponse
    previous_owner: WorkspaceMemberResponse


class WorkspaceInvitationResponse(StrictSchema):
    id: str
    email: str
    role: Literal["admin", "member"]
    status: Literal["pending", "accepted", "revoked", "expired"]
    expires_at: str
    created_at: str


class WorkspaceInvitationEnvelope(StrictSchema):
    invitation: WorkspaceInvitationResponse
    invite_url: str


class WorkspaceInvitationsEnvelope(StrictSchema):
    invitations: list[WorkspaceInvitationResponse]


class WorkspaceInvitationPreviewResponse(StrictSchema):
    workspace_id: str
    workspace_name: str
    email: str
    role: Literal["admin", "member"]
    account_exists: bool
    expires_at: str


class WorkspaceInvitationAcceptedResponse(StrictSchema):
    workspace_id: str
    membership_id: str
    role: Literal["admin", "member"]
    user_created: bool


class PluginResourceResponse(StrictSchema):
    path: str
    digest: str


class WorkspaceMcpTransportResponse(StrictSchema):
    type: Literal["stdio", "streamableHttp"]
    endpoint: str | None


class WorkspaceMcpAuthResponse(StrictSchema):
    type: Literal["none", "bearer"]
    credential_ref: str | None
    credential_configured: bool | None


class WorkspaceMcpToolResponse(StrictSchema):
    source_name: str
    name: str
    description: str
    input_schema: dict[str, object]
    concurrency_safe: bool
    scopes: list[str]


class WorkspaceMcpToolDiscoveryResponse(StrictSchema):
    name_prefix: str
    concurrency_safe: bool
    scopes: list[str]


class WorkspaceMcpServerResponse(StrictSchema):
    id: str
    model_contract_digest: str | None
    tool_discovery: WorkspaceMcpToolDiscoveryResponse | None = None
    transport: WorkspaceMcpTransportResponse
    auth: WorkspaceMcpAuthResponse
    startup_timeout_ms: int
    tool_timeout_ms: int
    tools: list[WorkspaceMcpToolResponse]


class WorkspaceHookResponse(StrictSchema):
    id: str
    event: Literal[
        "UserPromptSubmit",
        "PreToolUse",
        "PermissionRequest",
        "PostToolUse",
        "PreCompact",
        "PostCompact",
        "SubagentStart",
        "SubagentStop",
    ]
    matcher: str | None
    timeout_ms: int


class WorkspacePluginResponse(StrictSchema):
    scope: Literal["workspace", "platform"] = "platform"
    writable: bool = False
    name: str
    display_name: str
    short_description: str
    capabilities: list[str]
    version: str
    package_digest: str
    enabled: bool
    skills: list[PluginResourceResponse]
    cli: list[PluginResourceResponse]
    mcp_servers: list[WorkspaceMcpServerResponse] | None
    mcp_credential_refs: list[str] | None
    hooks: list[WorkspaceHookResponse] | None
    errors: list[str]


class WorkspacePluginEnvelope(StrictSchema):
    plugin: WorkspacePluginResponse


class WorkspacePluginsEnvelope(StrictSchema):
    plugins: list[WorkspacePluginResponse]


class GlobalPluginResponse(StrictSchema):
    name: str
    display_name: str
    short_description: str
    capabilities: list[str]
    version: str
    enabled_workspace_count: int
    credential_count: int
    removable: bool
    errors: list[str]


class GlobalPluginEnvelope(StrictSchema):
    plugin: GlobalPluginResponse


class GlobalPluginsEnvelope(StrictSchema):
    plugins: list[GlobalPluginResponse]


class WorkspaceSkillResponse(StrictSchema):
    skill_id: str
    name: str
    description: str
    enabled: bool
    allow_implicit_invocation: bool
    allowed_tools: list[str]


class WorkspaceSkillsEnvelope(StrictSchema):
    schema_id: Literal["workspace.skill.catalog.result.v1"] = Field(alias="schema")
    skills: list[WorkspaceSkillResponse]


class WorkspaceSkillDetailEnvelope(StrictSchema):
    schema_id: Literal["workspace.skill.detail.result.v1"] = Field(alias="schema")
    skill: WorkspaceSkillResponse
    content: str


class ContextMcpToolResponse(StrictSchema):
    provider_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    tokens: int = Field(gt=0)


class ContextTokenBreakdownResponse(StrictSchema):
    system_prompt_tokens: int = Field(ge=0)
    system_tool_tokens: int = Field(ge=0)
    mcp_tool_tokens: int = Field(ge=0)
    message_tokens: int = Field(ge=0)
    mcp_tools: list[ContextMcpToolResponse]

    @model_validator(mode="after")
    def validate_tools(self):
        if (len({tool.name for tool in self.mcp_tools}) != len(self.mcp_tools)
                or sum(tool.tokens for tool in self.mcp_tools) != self.mcp_tool_tokens):
            raise ValueError("session_context_usage_mcp_tools_invalid")
        return self


class ContextUsageResponse(StrictSchema):
    used_tokens: int | None = Field(ge=0)
    max_context_tokens: int | None = Field(gt=0)
    breakdown: ContextTokenBreakdownResponse | None


class SessionContextUsageEnvelope(StrictSchema):
    schema_id: Literal["session.context_usage.v1"] = Field(alias="schema")
    session_id: str
    context_usage: ContextUsageResponse | None


class TranscriptContentRangeResponse(StrictSchema):
    schema_id: Literal["transcript.content.range.v1"] = Field(alias="schema")
    session_id: str
    projection_version: Literal["transcript.projection.v1"]
    projection_generation: str
    ref_id: str
    revision: Literal["2"]
    byte_length: str
    start_offset: str
    end_offset: str
    content: str
    has_more: bool


class InitialInputOriginResponse(StrictSchema):
    message_id: str
    agent_id: str
    agent_name: str


class SessionResponse(StrictSchema):
    id: str
    workspace_id: str
    project_id: str | None
    current_environment_id: str
    execution_mode: Literal["perRun"]
    title: str
    origin: str
    status: Literal["active", "deleted"]
    deleted_at: str | None
    is_pinned: bool
    is_unread: bool
    is_manually_unread: bool
    attention_revision: str = Field(pattern=r"^(0|[1-9][0-9]*)$")
    latest_attention_sequence: str = Field(pattern=r"^(0|[1-9][0-9]*)$")
    read_through_sequence: str = Field(pattern=r"^(0|[1-9][0-9]*)$")
    has_active_agent_run: bool
    updated_at: str


class SessionEnvelope(StrictSchema):
    session: SessionResponse


class AgentRunEnvironmentResponse(StrictSchema):
    session_id: str
    agent_run_id: str
    environment_id: str
    execution_mode: Literal["perRun"]


class SessionsEnvelope(StrictSchema):
    sessions: list[SessionResponse]


class SessionSubagentResponse(StrictSchema):
    runtime_job_id: str
    call_id: str
    child_session_id: str
    parent_agent_run_id: str
    parent_turn_id: str
    description: str
    prompt: str
    status: Literal[
        "queued", "leased", "running", "succeeded", "failed", "dead_lettered", "cancelled"
    ]
    created_at_ms: int
    updated_at_ms: int


class SessionSubagentToolCallResponse(StrictSchema):
    id: str
    name: str
    args_json: str


class SessionSubagentMessageResponse(StrictSchema):
    message_id: str
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    created_at_ms: int
    reasoning_content: str | None
    tool_calls: list[SessionSubagentToolCallResponse]
    tool_call_id: str | None
    tool_name: str | None
    result_state: str | None


class SessionSubagentsEnvelope(StrictSchema):
    schema_id: Literal["workspace.session.subagents.v1"] = Field(alias="schema")
    session_id: str
    agents: list[SessionSubagentResponse]


class SessionSubagentEnvelope(StrictSchema):
    schema_id: Literal["workspace.session.subagent.v1"] = Field(alias="schema")
    session_id: str
    agent: SessionSubagentResponse
    messages: list[SessionSubagentMessageResponse]


class SessionSearchMatch(StrictSchema):
    kind: Literal["title", "user", "stage", "final"]
    snippet: str
    event_id: str | None
    message_id: str | None
    source_sequence: str | None


class SessionSearchResult(StrictSchema):
    session_id: str
    title: str
    updated_at: str
    match: SessionSearchMatch


class SessionSearchEnvelope(StrictSchema):
    matches: list[SessionSearchResult]
    next_cursor: str | None


class SessionProjectResponse(StrictSchema):
    id: str
    workspace_id: str
    name: str
    created_at: str


class SessionProjectEnvelope(StrictSchema):
    project: SessionProjectResponse


class SessionProjectsEnvelope(StrictSchema):
    projects: list[SessionProjectResponse]


class SessionTrashEnvelope(SessionsEnvelope):
    next_cursor: str | None
    has_more: bool


class DeletedResponse(StrictSchema):
    deleted: bool


class SourceResponse(StrictSchema):
    id: str
    workspace_id: str
    source_type: str
    name: str
    status: str
    failure_reason: str
    access_level: Literal["read", "write", "control"]


class SourceEnvelope(StrictSchema):
    source: SourceResponse


class SourcesEnvelope(StrictSchema):
    sources: list[SourceResponse]


class SourceObjectResponse(StrictSchema):
    id: str
    source_id: str
    object_type: str
    display_path: str
    display_name: str
    content_type: str
    size_bytes: int | None
    sha256: str
    source_version: str
    status: str
    failure_reason: str


class SourceObjectEnvelope(StrictSchema):
    object: SourceObjectResponse


class SourceObjectsEnvelope(StrictSchema):
    objects: list[SourceObjectResponse]


class SourceIndexEntry(StrictSchema):
    object_id: str
    display_path: str
    source_version: str
    content_generation: int
    state: Literal["unindexed", "pending", "running", "failed", "indexed"]
    attempt_count: int
    error_code: str | None


class SourceImportEnvelope(StrictSchema):
    objects: list[SourceIndexEntry]
    processing_spec_digest: str


class SourceIndexEnvelope(StrictSchema):
    objects: list[SourceIndexEntry]
    processing_spec_digest: str | None
    next_cursor: str | None


class SourceIndexRetryEnvelope(StrictSchema):
    object: SourceIndexEntry
    processing_spec_digest: str


class SourceGrantResponse(StrictSchema):
    id: str
    source_id: str
    workspace_group_id: str
    access_level: Literal["read", "write", "control"]


class SourceGrantEnvelope(StrictSchema):
    grant: SourceGrantResponse


class SourceGrantsEnvelope(StrictSchema):
    grants: list[SourceGrantResponse]


class LibraryObjectResponse(StrictSchema):
    id: str
    kind: str
    display_name: str
    object_kind: str
    content_type: str
    size_bytes: int | None
    sha256: str
    status: str
    failure_reason: str
    parent_folder_id: str | None
    deleted_at: str | None
    deletion_generation: int
    content_generation: int
    updated_at: str


class LibraryObjectEnvelope(StrictSchema):
    object: LibraryObjectResponse


class LibraryObjectsEnvelope(StrictSchema):
    objects: list[LibraryObjectResponse]


class UploadLimitsResponse(StrictSchema):
    file_max_bytes: int = Field(gt=0)
    body_max_bytes: int = Field(gt=0)


class TrashActorResponse(StrictSchema):
    user_id: str
    email: str
    display_name: str


class TrashLocationResponse(StrictSchema):
    kind: Literal["libraryRoot", "libraryFolder"]
    id: str | None
    label: str
    scope: Literal["privateLibrary"]


class TrashItemResponse(StrictSchema):
    id: str
    kind: Literal["library"]
    title: str
    deleted_at: str
    expires_at: str
    scope: Literal["privateLibrary"]
    location: TrashLocationResponse
    deleted_by: TrashActorResponse | None


class TrashFilterOptionsResponse(StrictSchema):
    deleted_by: list[TrashActorResponse]
    locations: list[TrashLocationResponse]


class SourceTrashItemResponse(StrictSchema):
    id: str
    kind: Literal["source"]
    title: str
    deleted_at: str
    expires_at: str


class SourceObjectTrashItemResponse(StrictSchema):
    id: str
    kind: Literal["sourceObject"]
    title: str
    source_id: str
    source_name: str
    deletion_generation: int = Field(ge=1)
    can_purge: bool
    deleted_at: str
    expires_at: str


class TrashEnvelope(StrictSchema):
    items: list[TrashItemResponse | SourceTrashItemResponse | SourceObjectTrashItemResponse]
    filter_options: TrashFilterOptionsResponse
    next_cursor: str | None
    has_more: bool


class LibraryTextEnvelope(LibraryObjectEnvelope):
    text: str


class LibraryNoteEnvelope(LibraryObjectEnvelope):
    markdown: str


class LibraryNoteSaveEnvelope(LibraryObjectEnvelope):
    save_id: str
    applied_generation: int


class LibraryNoteRevisionResponse(StrictSchema):
    generation: int
    display_name: str
    sha256: str
    size_bytes: int
    protected: bool
    created_at: str


class LibraryNoteHistoryEnvelope(StrictSchema):
    current_generation: int
    revisions: list[LibraryNoteRevisionResponse]


class ArtifactResponse(StrictSchema):
    id: str
    kind: str
    workspace_id: str
    session_id: str
    agent_run_id: str
    display_name: str
    content_type: str
    size_bytes: int
    sha256: str
    status: str
    download_url: str | None


class SessionAssetResponse(StrictSchema):
    id: str
    material_input_ref: str | None
    asset_kind: str
    display_name: str
    content_type: str
    asset: SourceObjectResponse | LibraryObjectResponse | ArtifactResponse


class SessionAssetEnvelope(StrictSchema):
    asset: SessionAssetResponse


class SessionAssetsEnvelope(StrictSchema):
    assets: list[SessionAssetResponse]


class SessionUploadEnvelope(StrictSchema):
    library_objects: list[LibraryObjectResponse]
    assets: list[SessionAssetResponse]


class ModelProviderResponse(StrictSchema):
    id: str
    display_name: str
    template_id: str | None
    api: str
    api_base: str
    enabled: bool
    credential_version: int
    updated_at: str


class ModelProviderEnvelope(StrictSchema):
    provider: ModelProviderResponse


class ModelProvidersEnvelope(StrictSchema):
    providers: list[ModelProviderResponse]


class ModelProviderTemplateModelResponse(StrictSchema):
    model_name: str
    display_name: str
    context_tokens: int
    max_output_tokens: int
    api_override: str | None = Field(default=None)
    thinking_mode: str | None = Field(default=None)
    thinking_modes: list[str] = Field(default_factory=list)


class ModelProviderTemplateResponse(StrictSchema):
    id: str
    display_name: str
    tier: str = "direct_api"
    logo_svg: str | None = Field(default=None)
    api: str
    api_base: str
    models: list[ModelProviderTemplateModelResponse]


class ModelProviderTemplatesEnvelope(StrictSchema):
    templates: list[ModelProviderTemplateResponse]


class ModelCatalogReconciliationEnvelope(StrictSchema):
    digest: str
    providers: list[dict]
    blocked: bool


class AdminModelResponse(ModelResponse):
    access: ChangeModelAccess
    api: str
    api_override: str | None
    api_base: str
    enabled: bool
    revision: int
    updated_at: str


class AdminModelEnvelope(StrictSchema):
    model: AdminModelResponse


class AdminModelsEnvelope(StrictSchema):
    models: list[AdminModelResponse]


class RunIdsErrorResponse(ErrorResponse):
    agent_run_ids: list[str]


class ModelTestResponse(StrictSchema):
    ok: bool
    http_status: int | None
    latency_ms: int
    output_preview: str | None
    error_keyword: str | None


class RuntimeJobResultRefResponse(StrictSchema):
    kind: str
    id: str


class RuntimeJobResponse(StrictSchema):
    id: str
    status: str
    progress_topic: str
    result_refs: list[RuntimeJobResultRefResponse]
    error: str | None


class RuntimeJobEnvelope(StrictSchema):
    job: RuntimeJobResponse


class CitationLineLocatorResponse(StrictSchema):
    start_line: int = Field(gt=0)
    end_line: int = Field(gt=0)


class CitationPageLocatorResponse(StrictSchema):
    page_start: int = Field(gt=0)
    page_end: int = Field(gt=0)


class CitationTextSpanLocatorResponse(StrictSchema):
    kind: Literal["textSpan"]
    page_start: int | None = Field(default=None, gt=0)
    page_end: int | None = Field(default=None, gt=0)
    start_byte: int = Field(ge=0)
    end_byte: int = Field(gt=0)
    start_line: int = Field(gt=0)
    end_line: int = Field(gt=0)


class CitationPageRegionLocatorResponse(StrictSchema):
    kind: Literal["pageRegion"]
    page: int = Field(gt=0)
    bbox: tuple[int, int, int, int]


class CitationTableCellLocatorResponse(StrictSchema):
    kind: Literal["tableCell"]
    page: int = Field(gt=0)
    table_id: str
    start_row: int = Field(ge=0)
    end_row: int = Field(ge=0)
    start_column: int = Field(ge=0)
    end_column: int = Field(ge=0)


class CitationResponse(StrictSchema):
    citation_id: str
    input_ref: str
    display_name: str
    evidence_kind: str
    locator: (
        CitationLineLocatorResponse
        | CitationPageLocatorResponse
        | CitationTextSpanLocatorResponse
        | CitationPageRegionLocatorResponse
        | CitationTableCellLocatorResponse
    )
    source_url: str
    preview_url: str
    download_url: str
    origin_label: str


class CitationEnvelope(StrictSchema):
    citation: CitationResponse


class CitationPassageLine(StrictSchema):
    number: int = Field(gt=0)
    text: str
    highlight_start: int | None = Field(ge=0)
    highlight_end: int | None = Field(gt=0)


class CitationPassageResponse(StrictSchema):
    citation_id: str
    lines: list[CitationPassageLine] = Field(min_length=1)


class CitationPassageRange(StrictSchema):
    start_line: int = Field(gt=0)
    end_line: int = Field(gt=0)
    page_start: int | None = Field(gt=0)
    page_end: int | None = Field(gt=0)


class CitationSummaryResponse(StrictSchema):
    passage: CitationPassageRange | None
    citation_id: str
    input_ref: str
    display_name: str
    source_tool_call_id: str
    source_url: str


class AnswerCitationReference(StrictSchema):
    ref: str = Field(pattern=r"^S[1-9][0-9]*$")
    citation_id: str
    number: int = Field(ge=1)


class AnswerCitations(StrictSchema):
    source_sequence: str | None
    references: list[AnswerCitationReference]


class CitationSnapshotResponse(StrictSchema):
    schema_id: Literal["workspace.citations.v3"] = Field(alias="schema")
    agent_run_id: str
    session_id: str
    through_sequence: int = Field(ge=0)
    citations: list[CitationSummaryResponse]
    answer: AnswerCitations | None


class TranscriptCitationBinding(StrictSchema):
    source_sequence: str
    source_tool_call_id: str
    snapshot: CitationSnapshotResponse


class TranscriptCitationsResponse(StrictSchema):
    session_id: str
    bindings: list[TranscriptCitationBinding]


class HostedOperationResponse(StrictSchema):
    operation_id: str
    command: Literal["createSession", "submitMessage", "respondQuestion"]
    status: Literal["accepted"]
    session_id: str
    agent_run_id: str | None
    turn_id: str | None


class AgentRunCancellationResponse(StrictSchema):
    agent_run_id: str
    status: str
    disposition: str


class AgentRunSupplementResponse(StrictSchema):
    agent_run_id: str
    session_id: str
    supplement_id: str
    disposition: Literal["accepted", "duplicate"]
    queued_count: int = Field(ge=0, le=8)


class PendingTranscriptSupplement(StrictSchema):
    supplement_id: str
    message: str
    attachment_refs: list[str] = Field(max_length=50, json_schema_extra={"uniqueItems": True})


class ActiveTranscriptAgentRun(StrictSchema):
    agent_run_id: str
    status: Literal["queued", "running"]
    stream_cursor: str


class ActiveTranscriptAgentRunEnvelope(StrictSchema):
    schema_id: Literal["workspace.transcript.active_agent_run.v1"] = Field(alias="schema")
    session_id: str
    agent_run: ActiveTranscriptAgentRun | None
    pending_supplements: list[PendingTranscriptSupplement] = Field(max_length=8)


class TranscriptPublishedArtifact(StrictSchema):
    artifact_ref: str
    filename: str
    download_url: str


class SessionOutput(TranscriptPublishedArtifact):
    published_at: str = Field(json_schema_extra={"format": "date-time"})


class SessionOutputsEnvelope(StrictSchema):
    session_id: str
    outputs: list[SessionOutput] = Field(max_length=5)
    next_cursor: str | None


class TranscriptTurnMetadata(StrictSchema):
    anchor_sequence: str
    started_at_ms: int
    completed_at_ms: int | None
    artifacts: list[TranscriptPublishedArtifact]


class TranscriptTaskStep(StrictSchema):
    step: str = Field(min_length=1)
    status: Literal["pending", "in_progress", "completed"]


class TranscriptTaskPlan(StrictSchema):
    explanation: str | None = None
    plan: list[TranscriptTaskStep] = Field(min_length=1, max_length=12)


class LastTranscriptTaskPlan(StrictSchema):
    agent_run_id: str
    source_sequence: str
    latest_user_sequence: str
    task_plan: TranscriptTaskPlan


class TranscriptTurnMetadataResponse(StrictSchema):
    turns: list[TranscriptTurnMetadata]
    last_task_plan: LastTranscriptTaskPlan | None = None


class PresentationOperationResponse(StrictSchema):
    kind: Literal["call", "result"]
    call_id: str
    tool_name: str
    normalized_input: dict[str, JsonValue] | None
    result_state: str | None
    operations: list[JsonValue]
    preview_truncated: bool
    source_event_id: str
