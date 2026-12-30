"""Seal private histories, remove external credentials and restore immutable releases."""

from importlib import import_module

from django.db import migrations, models

from ._entry_retirement import check_sessions, drop_tables, reject_rows


def retire_private_sessions(apps, schema_editor):
    schema_editor.execute("""
        LOCK TABLE app_core_agentrunapicredential, app_core_agentrunapiconversation,
            app_core_workspacemembership IN SHARE ROW EXCLUSIVE MODE NOWAIT
    """)
    check_sessions(schema_editor, "SELECT id FROM app_core_session WHERE purpose='agentRunApi'")
    reject_rows(schema_editor, """
        SELECT 1 FROM app_core_agentrunapicredential c
        LEFT JOIN app_core_workspacemembership m ON m.id=c.membership_ref
        WHERE m.id IS NULL OR m.workspace_id<>c.workspace_id OR m.user_id<>c.user_id
           OR EXISTS (
               SELECT 1 FROM jsonb_array_elements_text(c."sourceObjectRefs") AS ref(id)
               LEFT JOIN app_core_sourceobject o ON o.id=ref.id
               LEFT JOIN app_core_source src ON src.id=o.source_id
               WHERE o.id IS NULL OR o.workspace_id<>c.workspace_id OR src.workspace_id<>c.workspace_id
           )
    """, "retired_credential_owner_invalid")

    # A disconnected stream can leave the receipt queued or running. The check
    # above requires the actual Run to have settled, even for a stale receipt.
    # Completed cleanup retains only a short-lived operation receipt. Credential
    # deletion can independently null both owner references before this upgrade.
    reject_rows(schema_editor, """
        SELECT 1 FROM app_core_agentrunapioperation o
        LEFT JOIN app_core_session s ON s.id=o."sessionId"
        LEFT JOIN app_core_agentrun r ON r.id=o."agentRunId"
        LEFT JOIN app_core_agentrunapicredential c ON c.id=o.credential_id
        LEFT JOIN app_core_agentrunapiconversation v ON v."sessionId"=o."sessionId"
        WHERE o."cleanupStatus" IN ('cleaning','failed')
           OR (o."cleanupStatus"='completed' AND o."runStatus" NOT IN ('completed','failed','cancelled'))
           OR (o."deliveryClosedAt" IS NULL AND
               (o."deliveryLeaseUntil" IS NULL OR o."deliveryLeaseUntil">CURRENT_TIMESTAMP))
           OR (o."cleanupStatus"='completed' AND (s.id IS NOT NULL OR r.id IS NOT NULL OR EXISTS (
               SELECT 1 FROM app_core_modelrunlog l WHERE l."agentRunId"=o."agentRunId" AND l.status='pending'
           )))
           OR (o."cleanupStatus"<>'completed' AND (
               s.id IS NULL OR s.purpose<>'agentRunApi' OR r.id IS NULL OR r.session_id<>s.id
               OR (o."runStatus" NOT IN ('queued','running') AND r.status<>o."runStatus")
               OR r.user_id<>c.user_id OR r.workspace_id<>c.workspace_id
               OR r.membership_ref<>c.membership_ref OR r."modelConfig_id"<>c."modelConfig_id"
               OR o."conversationId"<>COALESCE(v.id,'')
               OR (v.id IS NOT NULL AND v.credential_id IS DISTINCT FROM o.credential_id)
           ))
    """, "retired_operation_not_settled_or_invalid")
    reject_rows(schema_editor, """
        SELECT 1 FROM app_core_agentrunapiconversation v
        LEFT JOIN app_core_session s ON s.id=v."sessionId"
        WHERE (v."purgedAt" IS NULL AND (s.id IS NULL OR s.purpose<>'agentRunApi'))
           OR (v."purgedAt" IS NOT NULL AND s.id IS NOT NULL)
    """, "retired_conversation_owner_invalid")

    # Check both directions. A private authorization on an apparently interactive
    # session must never turn into visible history when its operation disappears.
    reject_rows(schema_editor, """
        SELECT 1 FROM app_core_session s
        LEFT JOIN app_core_agentrun r ON r.session_id=s.id
        LEFT JOIN app_core_agentrunauthorization a ON a.agent_run_id=r.id
        LEFT JOIN app_core_agentrunapioperation o ON o."agentRunId"=r.id
        WHERE (s.purpose='agentRunApi' AND (
            o.id IS NULL OR a.payload->>'schema' IS DISTINCT FROM 'workspace.agent_run_authorization.v3'
            OR a.payload#>>'{executionPolicy,purpose}' IS DISTINCT FROM 'agentRunApi'
            OR a.payload->>'sessionId' IS DISTINCT FROM s.id
            OR a.payload->>'agentRunId' IS DISTINCT FROM r.id
            OR a.payload->>'workspaceId' IS DISTINCT FROM s.workspace_id
            OR a.payload->>'userId' IS DISTINCT FROM s.owner_id::text
            OR a.payload->>'modelConfigRef' IS DISTINCT FROM r."modelConfig_id"
        )) OR (s.purpose='interactive' AND (
            a.payload->>'schema'='workspace.agent_run_authorization.v3'
            OR a.payload#>>'{executionPolicy,purpose}'='agentRunApi'
        ))
    """, "retired_session_provenance_invalid")

    # Only the purposes change. Keep signed grants, storage identities, usage
    # receipts and release records exactly as written.
    schema_editor.execute("UPDATE app_core_session SET purpose='retired' WHERE purpose='agentRunApi'")
    profile = import_module("app_core.migrations.0023_unified_environment_profile").GUARDS
    release = import_module("app_core.migrations.0018_environment_release_receipts").IMMUTABLE
    for guard in (profile, release):
        function = guard.split("CREATE TRIGGER", 1)[0]
        schema_editor.execute(function.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1), params=None)


class Migration(migrations.Migration):
    dependencies = [("app_core", "0112_retire_issues")]
    operations = [
        migrations.RemoveConstraint("session", "session_purpose_valid"),
        migrations.RunPython(retire_private_sessions),
        migrations.AddConstraint(
            "session",
            models.CheckConstraint(condition=models.Q(purpose__in=("interactive", "retired")),
                                   name="session_purpose_valid"),
        ),
        migrations.RunSQL("""
            CREATE FUNCTION protect_session_purpose() RETURNS trigger AS $$
            BEGIN
                IF (TG_OP='INSERT' AND NEW.purpose<>'interactive')
                   OR (TG_OP='UPDATE' AND NEW.purpose IS DISTINCT FROM OLD.purpose) THEN
                    RAISE EXCEPTION 'session_purpose_immutable' USING ERRCODE='23514';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
            CREATE TRIGGER session_purpose_immutable BEFORE INSERT OR UPDATE OF purpose
            ON app_core_session FOR EACH ROW EXECUTE FUNCTION protect_session_purpose();

            DROP FUNCTION agent_run_api_session_cleanup_allowed(text);
            DROP FUNCTION agent_run_api_session_cleanup_started(text);
            DROP FUNCTION agent_run_api_session_settled(text);
            DROP FUNCTION agent_run_api_session_retired(text);
        """),
        drop_tables("AgentRunApiOperation", "AgentRunApiConversation", "AgentRunApiCredential"),
    ]
