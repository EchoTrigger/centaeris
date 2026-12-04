from django.contrib.postgres.indexes import GinIndex, OpClass
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations
from django.db.models.expressions import RawSQL


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("app_core", "0068_run_material_scope_shared_sources")]

    operations = [
        AddIndexConcurrently(
            "knowledgesegment",
            GinIndex(
                OpClass(RawSQL('casefold("boundedText" COLLATE "pg_unicode_fast") COLLATE "C"', ()),
                        name="gin_bigm_ops"),
                name="knowledge_segment_search_bigm",
            ),
        ),
    ]
