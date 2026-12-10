from django.db import migrations


def install_observation_index(_apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(
            "CREATE INDEX IF NOT EXISTS session_observation_records "
            "ON public.app_core_sessionevent (session_id, (payload->>'type'), sequence) "
            "WHERE payload->>'type' IN ('model_request_started','compaction')"
        )


def remove_observation_index(_apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("DROP INDEX IF EXISTS public.session_observation_records")


class Migration(migrations.Migration):
    dependencies = [
        ("app_core", "0072_merge_workspace_navigation_and_material_search"),
    ]
    operations = [migrations.RunPython(install_observation_index, remove_observation_index)]
