"""Retire issue records without erasing the caller's interactive history."""

from django.db import migrations

from ._entry_retirement import check_sessions, drop_tables, reject_rows


RETIRED = {
    "inbox", "myIssues", "reviews", "favorites",
    "teamHome", "teamIssues", "teamProjects", "teamViews", "teamLoops",
}
KNOWN = RETIRED | {"agent", "library", "extensions"}


def retire_issues(apps, schema_editor):
    schema_editor.execute("""
        LOCK TABLE app_core_issue, app_core_issueexecution, app_core_issuematerial,
            app_core_issuedeliverable, app_core_issueevent, app_core_issuenotification,
            app_core_issuedeliverableresponse, app_core_workspaceissuetemplate,
            app_core_workspace, app_core_workspacefeaturepolicy, app_core_userworkspaceguidestate
        IN SHARE ROW EXCLUSIVE MODE NOWAIT
    """)
    check_sessions(schema_editor, "SELECT session_id FROM app_core_issueexecution")
    reject_rows(schema_editor, """
        SELECT 1 FROM app_core_issueexecution e
        JOIN app_core_issue i ON i.id=e.issue_id
        JOIN app_core_session s ON s.id=e.session_id
        JOIN app_core_agentrun r ON r.id=e.agent_run_id
        WHERE s.purpose<>'interactive' OR s.workspace_id<>i.workspace_id
           OR s.owner_id<>e.issuer_id OR r.session_id<>s.id
    """, "issue_execution_owner_invalid")
    reject_rows(schema_editor, """
        SELECT 1 FROM app_core_issuematerial m
        JOIN app_core_issue i ON i.id=m.issue_id
        LEFT JOIN app_core_sourceobject o ON m."assetKind"='sourceObject' AND o.id=m."assetId"
        LEFT JOIN app_core_source src ON src.id=o.source_id
        LEFT JOIN app_core_userlibraryobject u ON m."assetKind"='userLibraryObject' AND u.id=m."assetId"
        WHERE (o.id IS NULL AND u.id IS NULL) OR src.workspace_id<>i.workspace_id
           OR o.workspace_id<>i.workspace_id OR u.owner_id<>m."attachedBy_id"
    """, "issue_material_owner_invalid")
    reject_rows(schema_editor, """
        SELECT 1 FROM app_core_issuedeliverable d
        JOIN app_core_issueexecution e ON e.id=d.execution_id
        JOIN app_core_agentrun r ON r.id=d.agent_run_id
        WHERE e.issue_id<>d.issue_id OR e.session_id<>r.session_id OR d.author_id<>e.issuer_id
           OR EXISTS (
               SELECT 1 FROM jsonb_array_elements(d.artifacts) AS item
               LEFT JOIN app_core_artifact a ON a.id=item->>'artifactId'
               WHERE a.id IS NULL OR a.agent_run_id<>d.agent_run_id
           )
    """, "issue_deliverable_owner_invalid")

    alias = schema_editor.connection.alias
    for model, field in (("Workspace", "navigation_items"), ("WorkspaceFeaturePolicy", "items")):
        rows = apps.get_model("app_core", model).objects.using(alias)
        for pk, items in rows.exclude(**{field + "__isnull": True}).values_list("pk", field).iterator():
            if (not isinstance(items, list) or any(type(key) is not str or key not in KNOWN for key in items)
                    or len(set(items)) != len(items) or (field == "items" and "agent" not in items)):
                raise RuntimeError("workspace_navigation_invalid")
            remaining = [key for key in items if key not in RETIRED]
            if items != remaining:
                rows.filter(pk=pk).update(**{field: remaining})

    schema_editor.execute("""
        UPDATE app_core_userworkspaceguidestate SET "manualSteps"="manualSteps"-'issue'
        WHERE jsonb_typeof("manualSteps")='object' AND "manualSteps" ? 'issue'
    """)


class Migration(migrations.Migration):
    dependencies = [("app_core", "0111_workspace_model_quotas")]
    operations = [
        migrations.RunPython(retire_issues),
        drop_tables(
            "IssueDeliverableResponse", "IssueDeliverable", "IssueExecution", "IssueMaterial",
            "IssueNotification", "IssueEvent", "WorkspaceIssueTemplate", "Issue",
        ),
    ]
