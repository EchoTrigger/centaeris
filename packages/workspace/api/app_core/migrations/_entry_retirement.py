"""Preflight checks shared by the entry retirement migrations.

Stop writers and drain execution and delivery before migrating. Keep the checked
rows stable until the transaction commits. Never call storage or a cleanup job.
"""

from django.db import migrations


def reject_rows(editor, query, reason):
    with editor.connection.cursor() as cursor:
        cursor.execute(f"SELECT EXISTS ({query})")
        if cursor.fetchone()[0]:
            raise RuntimeError(reason)


def check_sessions(editor, session_ids):
    editor.execute("""
        LOCK TABLE app_core_session, app_core_sessionenvironment, app_core_agentrun,
            app_core_agentrunauthorization, app_core_agentrunenvironmentrelease,
            app_core_modelrunlog, app_core_sessionassetlink, app_core_artifact, app_core_sessionevent,
            app_core_sourceobject, app_core_source, app_core_userlibraryobject,
            app_core_agentrunapioperation IN SHARE ROW EXCLUSIVE MODE NOWAIT
    """)
    # The historical settlement predicate checks delivery leases, all Run states,
    # controller release and release receipts, including pre-admission cancels.
    reject_rows(editor, f"""
        SELECT 1 FROM ({session_ids}) AS selected(id)
        WHERE NOT agent_run_api_session_settled(selected.id)
    """, "entry_retirement_execution_not_drained")
    reject_rows(editor, f"""
        SELECT 1 FROM app_core_agentrun r
        JOIN app_core_session s ON s.id=r.session_id
        LEFT JOIN app_core_modelrunlog l ON l."agentRunId"=r.id
        LEFT JOIN app_core_agentrunenvironmentrelease p ON p.agent_run_id=r.id
        LEFT JOIN app_core_agentrunauthorization g ON g.agent_run_id=r.id
        WHERE s.id IN ({session_ids}) AND (
            r.user_id<>s.owner_id OR r.workspace_id<>s.workspace_id OR l.status='pending'
            OR l."userId"<>r.user_id OR l."workspaceId"<>r.workspace_id
            OR p.environment_id<>r.environment_id OR p.authorization_digest<>g.digest
        )
    """, "entry_retirement_run_or_usage_unresolved")
    reject_rows(editor, f"""
        SELECT 1 FROM app_core_sessionevent e
        JOIN app_core_agentrun r ON r.id=e.agent_run_id
        WHERE (e.session_id IN ({session_ids}) OR r.session_id IN ({session_ids}))
          AND (e.workspace_id<>r.workspace_id OR e.session_id<>r.session_id)
    """, "entry_retirement_event_owner_invalid")
    reject_rows(editor, f"""
        SELECT 1 FROM app_core_artifact a
        JOIN app_core_agentrun r ON r.id=a.agent_run_id
        WHERE (a.session_id IN ({session_ids}) OR r.session_id IN ({session_ids}))
          AND (a.session_id<>r.session_id OR a.workspace_id<>r.workspace_id
               OR a."createdBy_id"<>r.user_id OR a.status='staging'
               OR (a."storageWriteStarted" AND a."storageVersionId" IS NULL))
    """, "entry_retirement_artifact_unresolved")
    reject_rows(editor, f"""
        SELECT 1 FROM app_core_sessionassetlink l
        JOIN app_core_session s ON s.id=l.session_id
        LEFT JOIN app_core_sourceobject o ON o.id=l."sourceObject_id"
        LEFT JOIN app_core_source src ON src.id=o.source_id
        LEFT JOIN app_core_userlibraryobject u ON u.id=l."userLibraryObject_id"
        LEFT JOIN app_core_artifact a ON a.id=l.artifact_id
        WHERE (s.id IN ({session_ids}) OR a.session_id IN ({session_ids}))
          AND (s.owner_id<>l."attachedBy_id" OR s.workspace_id<>l.workspace_id
               OR o.workspace_id<>s.workspace_id OR u.owner_id<>s.owner_id
               OR src.workspace_id<>s.workspace_id OR a.session_id<>s.id
               OR l."capturedOwnerId"<>COALESCE(o.id,u.id,a.id)
               OR l."capturedOwnerKind"<>CASE WHEN o.id IS NOT NULL THEN 'sourceObject'
                   WHEN u.id IS NOT NULL THEN 'userLibraryObject' ELSE 'artifact' END)
    """, "entry_retirement_attachment_owner_invalid")


def drop_tables(*names):
    # Django's PostgreSQL DeleteModel uses CASCADE. Refuse unknown dependents.
    tables = ", ".join("app_core_" + name.lower() for name in names)
    return migrations.RunSQL(
        f"DROP TABLE {tables} RESTRICT",
        state_operations=[migrations.DeleteModel(name) for name in names],
    )
