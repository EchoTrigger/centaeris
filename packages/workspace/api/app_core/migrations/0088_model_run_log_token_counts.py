from django.db import migrations, models


EXISTING_COUNTS = (
    "promptTokens", "completionTokens", "totalTokens",
    "promptCacheHitTokens", "promptCacheMissTokens",
)


def change_count_type(sql_type):
    # Change all five columns in one PostgreSQL table rewrite.
    columns = ", ".join(f'ALTER COLUMN "{name}" TYPE {sql_type}' for name in EXISTING_COUNTS)
    return f"ALTER TABLE app_core_modelrunlog {columns}"


class Migration(migrations.Migration):
    dependencies = [("app_core", "0087_remove_installation_token")]

    operations = [
        migrations.RunSQL(
            change_count_type("bigint"),
            reverse_sql=change_count_type("integer"),
            state_operations=[
                migrations.AlterField(
                    model_name="modelrunlog", name=name,
                    field=models.BigIntegerField(blank=True, null=True),
                )
                for name in EXISTING_COUNTS
            ],
        ),
        migrations.AddField(
            model_name="modelrunlog", name="cacheCreationInputTokens",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="modelrunlog", name="reasoningTokens",
            field=models.BigIntegerField(blank=True, null=True),
        ),
    ]
