use centaeris_core::runtime::subagent::{
    SubagentJobBinding, SUBAGENT_RUN_JOB_KIND, SUBAGENT_WORK_PACKET_METADATA_SCHEMA,
};
use rusqlite::{params, Connection, OptionalExtension};

use super::STORE_SCHEMA_VERSION;

const EXTERNAL_CONTEXT_OBJECTS_SQL: &str = "
CREATE TABLE external_context_objects (
    object_id TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL,
    object_kind TEXT NOT NULL,
    source_provider_id TEXT NOT NULL,
    source_tool_name TEXT NOT NULL,
    title TEXT NOT NULL,
    content BLOB NOT NULL,
    content_codec TEXT NOT NULL CHECK (content_codec IN ('identity_v1', 'zstd_v1')),
    content_uncompressed_bytes INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    inserted_at_ms INTEGER NOT NULL
)";
const EXTERNAL_CONTEXT_PROVIDER_INDEX_SQL: &str = "CREATE INDEX idx_external_context_objects_provider_updated ON external_context_objects(source_provider_id, source_tool_name, updated_at_ms DESC, object_id ASC)";
const EXTERNAL_CONTEXT_KIND_INDEX_SQL: &str = "CREATE INDEX idx_external_context_objects_kind_updated ON external_context_objects(object_kind, updated_at_ms DESC, object_id ASC)";

const SESSION_HISTORY_ENTRIES_SQL: &str = "CREATE TABLE session_message_history_entries (
    session_id TEXT NOT NULL,
    record_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    entry_json TEXT NOT NULL,
    PRIMARY KEY(session_id,record_id)
)";
const SESSION_HISTORY_HEADS_SQL: &str = "CREATE TABLE session_message_history_heads (
    session_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position > 0),
    current_record_id TEXT NOT NULL,
    is_original_user_request INTEGER NOT NULL CHECK(is_original_user_request IN (0,1)),
    retired INTEGER NOT NULL CHECK(retired IN (0,1)),
    PRIMARY KEY(session_id,message_id),
    UNIQUE(session_id,position),
    FOREIGN KEY(session_id,current_record_id) REFERENCES session_message_history_entries(session_id,record_id)
)";
const SESSION_HISTORY_RECENT_INDEX_SQL: &str = "CREATE INDEX idx_session_message_history_recent_user ON session_message_history_heads(session_id,is_original_user_request,retired,position DESC)";
const SESSION_HISTORY_IMMUTABLE_SQL: &str = "CREATE TRIGGER session_message_history_immutable BEFORE UPDATE ON session_message_history_entries BEGIN SELECT RAISE(ABORT, 'session message history is immutable'); END";

pub(super) fn ensure_schema(conn: &Connection) -> Result<(), String> {
    let empty_db = runtime_schema_user_table_count(conn)? == 0;
    if empty_db {
        create_schema(conn)?;
        validate_schema_shape(conn)?;
        return Ok(());
    }

    upgrade_lease_reclaim_budget(conn)?;
    upgrade_model_input_images(conn)?;
    upgrade_session_working_set(conn)?;
    upgrade_prompt_usage_anchors(conn)?;
    upgrade_subagent_job_bindings(conn)?;
    validate_schema_history(conn)?;
    validate_schema_shape(conn)
}

const SUBAGENT_JOB_BINDINGS_SQL: &str = "
CREATE TABLE subagent_job_bindings (
    job_id TEXT PRIMARY KEY NOT NULL REFERENCES runtime_jobs(job_id) ON DELETE CASCADE,
    parent_agent_run_id TEXT NOT NULL,
    child_session_id TEXT NOT NULL,
    cancel_on_parent_cancel INTEGER NOT NULL CHECK (cancel_on_parent_cancel IN (0,1))
)";
const SUBAGENT_JOB_PARENT_RUN_INDEX: &str =
    "CREATE INDEX idx_subagent_job_bindings_parent_run ON subagent_job_bindings(parent_agent_run_id)";
const SUBAGENT_JOB_CHILD_SESSION_INDEX: &str =
    "CREATE INDEX idx_subagent_job_bindings_child_session ON subagent_job_bindings(child_session_id)";

fn upgrade_subagent_job_bindings(conn: &Connection) -> Result<(), String> {
    let previous = (1..=8).collect::<Vec<_>>();
    if object_sql(conn, "table", "schema_migrations")?.is_none()
        || schema_versions(conn)? != previous
    {
        return Ok(());
    }
    let tx = rusqlite::Transaction::new_unchecked(conn, rusqlite::TransactionBehavior::Immediate)
        .map_err(|error| format!("begin subagent Job binding migration failed: {error}"))?;
    if schema_versions(&tx)? != previous {
        return Ok(());
    }
    validate_schema_shape(&tx)?;
    tx.execute_batch(&format!(
        "{SUBAGENT_JOB_BINDINGS_SQL};{SUBAGENT_JOB_PARENT_RUN_INDEX};{SUBAGENT_JOB_CHILD_SESSION_INDEX};"
    ))
    .map_err(|error| format!("create subagent Job binding schema failed: {error}"))?;
    {
        let mut statement = tx.prepare(
            "SELECT j.job_id,j.job_kind,j.status,j.run_at_ms,j.lease_owner,j.lease_expires_at_ms,
                    j.retry_count,j.max_retries,j.backoff_policy_json,j.idempotency_key,j.session_id,
                    j.branch_id,j.checkpoint_id,j.payload_ref,j.output_refs_json,j.last_error,
                    j.created_at_ms,j.updated_at_ms,j.heartbeat_at_ms,
                    w.schema_version,w.object_id,w.object_kind,w.source_provider_id,w.source_tool_name,
                    w.title,w.content,w.content_codec,w.content_uncompressed_bytes,w.content_sha256,
                    w.metadata_json,w.updated_at_ms
             FROM runtime_jobs AS j JOIN external_context_objects AS w ON w.object_id=j.payload_ref
             WHERE j.job_kind=?1
               AND CASE WHEN json_valid(w.metadata_json) THEN
                   json_extract(w.metadata_json,'$.schema')=?2
                   AND NOT EXISTS (
                       SELECT 1 FROM dead_letters AS dl
                       WHERE dl.original_job_id=json_extract(w.metadata_json,'$.runtimeJobId')
                         AND dl.original_job_id<>j.job_id AND dl.replayed_job_id=j.job_id
                         AND dl.status='replayed' AND dl.job_kind=j.job_kind
                         AND dl.payload_ref=j.payload_ref AND dl.session_id IS j.session_id
                         AND dl.branch_id IS j.branch_id AND dl.checkpoint_id IS j.checkpoint_id
                         AND dl.idempotency_key<>j.idempotency_key
                   )
               END",
        ).map_err(|error| format!("prepare historical subagent Job selection failed: {error}"))?;
        let mut rows = statement
            .query(params![
                SUBAGENT_RUN_JOB_KIND,
                SUBAGENT_WORK_PACKET_METADATA_SCHEMA
            ])
            .map_err(|error| format!("select historical subagent Jobs failed: {error}"))?;
        while let Some(row) = rows.next().map_err(|error| error.to_string())? {
            let job = super::sqlite_reliability::row_to_runtime_job(row)
                .map_err(|error| error.to_string())?;
            let object =
                super::sqlite_external_context::decode_external_context_object_row(row, 19)
                    .map_err(|error| error.to_string())?;
            let binding =
                SubagentJobBinding::from_work_packet(&job, &object)?.ok_or_else(|| {
                    format!("historical subagent Job binding missing: {}", job.job_id)
                })?;
            super::sqlite_reliability::record_subagent_job_binding(&tx, &binding)?;
        }
    }
    tx.execute(
        "INSERT INTO schema_migrations VALUES(9,CAST(strftime('%s','now') AS INTEGER)*1000)",
        [],
    )
    .map_err(|error| format!("record subagent Job binding migration failed: {error}"))?;
    validate_schema_shape(&tx)?;
    tx.commit()
        .map_err(|error| format!("commit subagent Job binding migration failed: {error}"))
}

fn upgrade_prompt_usage_anchors(conn: &Connection) -> Result<(), String> {
    if object_sql(conn, "table", "schema_migrations")?.is_none()
        || schema_versions(conn)? != (1..=7).collect::<Vec<_>>()
    {
        return Ok(());
    }
    let tx = rusqlite::Transaction::new_unchecked(conn, rusqlite::TransactionBehavior::Immediate)
        .map_err(|error| error.to_string())?;
    validate_schema_shape(&tx)?;
    let mut after = None::<String>;
    loop {
        let row = tx.query_row(
            "SELECT session_id,snapshot_json FROM session_runtime_snapshots WHERE (?1 IS NULL OR session_id>?1) ORDER BY session_id LIMIT 1",
            params![after], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        ).optional().map_err(|error| error.to_string())?;
        let Some((session_id, raw)) = row else { break };
        let upgraded =
            centaeris_core::session::history::migrate_prompt_usage_anchor_snapshot(&raw)?;
        let snapshot: centaeris_core::session::state::SessionStateSnapshot =
            serde_json::from_str(&upgraded).map_err(|error| error.to_string())?;
        if snapshot.session_id != session_id {
            return Err("usage_anchor_snapshot_identity_mismatch".into());
        }
        if upgraded != raw {
            tx.execute(
                "UPDATE session_runtime_snapshots SET snapshot_json=?2 WHERE session_id=?1",
                params![session_id, upgraded],
            )
            .map_err(|error| error.to_string())?;
        }
        after = Some(session_id);
    }
    tx.execute(
        "INSERT INTO schema_migrations VALUES(8,CAST(strftime('%s','now') AS INTEGER)*1000)",
        [],
    )
    .map_err(|error| error.to_string())?;
    tx.commit().map_err(|error| error.to_string())
}

fn upgrade_session_working_set(conn: &Connection) -> Result<(), String> {
    if object_sql(conn, "table", "schema_migrations")?.is_none()
        || schema_versions(conn)? != [1, 2, 3, 4, 5, 6]
    {
        return Ok(());
    }
    let tx = rusqlite::Transaction::new_unchecked(conn, rusqlite::TransactionBehavior::Immediate)
        .map_err(|error| error.to_string())?;
    validate_schema_shape(&tx)?;
    tx.execute_batch(&format!("{SESSION_HISTORY_ENTRIES_SQL};{SESSION_HISTORY_HEADS_SQL};{SESSION_HISTORY_RECENT_INDEX_SQL};{SESSION_HISTORY_IMMUTABLE_SQL};"))
        .map_err(|error| error.to_string())?;
    let mut after = None::<String>;
    loop {
        let row = tx.query_row(
            "SELECT session_id,snapshot_json FROM session_runtime_snapshots WHERE (?1 IS NULL OR session_id>?1) ORDER BY session_id LIMIT 1",
            params![after], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        ).optional().map_err(|error| error.to_string())?;
        let Some((session_id, raw)) = row else { break };
        let write = centaeris_core::session::history::migrate_legacy_session_snapshot(&raw)?;
        if write.session_id() != session_id {
            return Err("legacy_session_snapshot_identity_mismatch".into());
        }
        super::sqlite_runtime::persist_session_history_conn(&tx, &session_id, &write)?;
        tx.execute(
            "UPDATE session_runtime_snapshots SET snapshot_json=?2 WHERE session_id=?1",
            params![session_id, write.snapshot_json()],
        )
        .map_err(|error| error.to_string())?;
        after = Some(session_id);
    }
    tx.execute(
        "INSERT INTO schema_migrations VALUES(7,CAST(strftime('%s','now') AS INTEGER)*1000)",
        [],
    )
    .map_err(|error| error.to_string())?;
    validate_schema_shape(&tx)?;
    tx.commit().map_err(|error| error.to_string())
}

fn upgrade_lease_reclaim_budget(conn: &Connection) -> Result<(), String> {
    if object_sql(conn, "table", "schema_migrations")?.is_none()
        || schema_versions(conn)? != [1, 2, 3, 4]
    {
        return Ok(());
    }
    let tx = rusqlite::Transaction::new_unchecked(conn, rusqlite::TransactionBehavior::Immediate)
        .map_err(|error| format!("begin lease reclaim schema upgrade failed: {error}"))?;
    if schema_versions(&tx)? != [1, 2, 3, 4] {
        return Ok(());
    }
    validate_schema_shape_with_reclaim_budget(&tx, false)?;
    tx.execute_batch(
        "ALTER TABLE runtime_jobs ADD COLUMN lease_reclaim_count INTEGER NOT NULL DEFAULT 0 CHECK (lease_reclaim_count >= 0);
         ALTER TABLE runtime_jobs ADD COLUMN lease_reclaim_not_before_ms INTEGER;"
    ).map_err(|error| format!("add lease reclaim budget columns failed: {error}"))?;
    tx.execute("INSERT INTO schema_migrations(version,applied_at_ms) VALUES(5,CAST(strftime('%s','now') AS INTEGER)*1000)", [])
        .map_err(|error| format!("record lease reclaim schema upgrade failed: {error}"))?;
    validate_schema_shape_with_reclaim_budget(&tx, true)?;
    tx.commit()
        .map_err(|error| format!("commit lease reclaim schema upgrade failed: {error}"))
}

const MODEL_INPUT_IMAGES_SQL: &str = "CREATE TABLE session_model_input_images (
    session_id TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    content BLOB NOT NULL CHECK(length(content) BETWEEN 1 AND 10485760),
    PRIMARY KEY(session_id,content_digest)
)";
const MODEL_INPUT_IMAGES_TRIGGER: &str = "CREATE TRIGGER model_input_image_facts BEFORE UPDATE ON session_model_input_images BEGIN SELECT RAISE(ABORT, 'model input image is immutable'); END";

fn upgrade_model_input_images(conn: &Connection) -> Result<(), String> {
    if object_sql(conn, "table", "schema_migrations")?.is_none()
        || schema_versions(conn)? != [1, 2, 3, 4, 5]
    {
        return Ok(());
    }
    let tx = conn.unchecked_transaction().map_err(|e| e.to_string())?;
    validate_schema_shape_with_reclaim_budget(&tx, true)?;
    tx.execute_batch(&format!(
        "{MODEL_INPUT_IMAGES_SQL};{MODEL_INPUT_IMAGES_TRIGGER};"
    ))
    .map_err(|e| e.to_string())?;
    tx.execute(
        "INSERT INTO schema_migrations VALUES(6,CAST(strftime('%s','now') AS INTEGER)*1000)",
        [],
    )
    .map_err(|e| e.to_string())?;
    validate_schema_shape(&tx)?;
    tx.commit().map_err(|e| e.to_string())
}

fn validate_schema_history(conn: &Connection) -> Result<i64, String> {
    if object_sql(conn, "table", "schema_migrations")?.is_none() {
        return Err("runtime sqlite schema_migrations table is missing".to_string());
    }
    let versions = schema_versions(conn)?;
    let current_version = versions
        .last()
        .copied()
        .ok_or_else(|| "runtime sqlite schema_migrations history must not be empty".to_string())?;
    if current_version > STORE_SCHEMA_VERSION {
        return Err(format!(
            "runtime sqlite refuses schema downgrade: store version {current_version}, runtime version {STORE_SCHEMA_VERSION}"
        ));
    }
    if current_version != STORE_SCHEMA_VERSION {
        return Err(format!(
            "runtime sqlite unsupported schema version: expected {STORE_SCHEMA_VERSION}, got {current_version}"
        ));
    }
    let expected = (1..=current_version).collect::<Vec<_>>();
    if versions != expected {
        return Err(format!(
            "runtime sqlite schema migration history is not contiguous: expected {expected:?}, got {versions:?}"
        ));
    }
    Ok(current_version)
}

fn create_schema(conn: &Connection) -> Result<(), String> {
    let mut ddl = String::new();
    for table in REQUIRED_TABLES.iter().chain(TRANSCRIPT_TABLES) {
        ddl.push_str(table.sql);
        ddl.push_str(";\n");
    }
    for index in REQUIRED_INDEXES.iter().chain(TRANSCRIPT_INDEXES) {
        ddl.push_str(index.sql);
        ddl.push_str(";\n");
    }
    ddl.push_str(MODEL_INPUT_IMAGES_TRIGGER);
    ddl.push(';');
    ddl.push_str(SESSION_HISTORY_IMMUTABLE_SQL);
    ddl.push(';');
    let transaction = conn
        .unchecked_transaction()
        .map_err(|error| format!("begin runtime sqlite schema transaction failed: {error}"))?;
    transaction
        .execute_batch(ddl.as_str())
        .map_err(|err| format!("create runtime sqlite schema failed: {err}"))?;
    for version in 1..=STORE_SCHEMA_VERSION {
        transaction
            .execute(
                "
            INSERT INTO schema_migrations(version, applied_at_ms)
            VALUES(?1, CAST(strftime('%s','now') AS INTEGER) * 1000)
            ",
                params![version],
            )
            .map_err(|err| format!("record schema version failed: {err}"))?;
    }
    transaction
        .commit()
        .map_err(|error| format!("commit runtime sqlite schema failed: {error}"))
}

struct RequiredObject {
    name: &'static str,
    sql: &'static str,
}

const REQUIRED_TABLES: &[RequiredObject] = &[
    RequiredObject {
        name: "session_message_history_entries",
        sql: SESSION_HISTORY_ENTRIES_SQL,
    },
    RequiredObject {
        name: "session_message_history_heads",
        sql: SESSION_HISTORY_HEADS_SQL,
    },
    RequiredObject {
        name: "session_model_input_images",
        sql: MODEL_INPUT_IMAGES_SQL,
    },
    RequiredObject {
        name: "schema_migrations",
        sql: "
        CREATE TABLE schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at_ms INTEGER NOT NULL
        )
        ",
    },
    RequiredObject {
        name: "checkpoints",
        sql: "
        CREATE TABLE checkpoints (
            checkpoint_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('wait', 'recovery')),
            session_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            status TEXT NOT NULL,
            done_reason TEXT,
            updated_at_ms INTEGER NOT NULL,
            payload_json TEXT NOT NULL
        )
        ",
    },
    RequiredObject {
        name: "session_runtime_snapshots",
        sql: "
        CREATE TABLE session_runtime_snapshots (
            session_id TEXT PRIMARY KEY,
            snapshot_json TEXT NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        ",
    },
    RequiredObject {
        name: "runtime_job_waiters",
        sql: "CREATE TABLE runtime_job_waiters (
            checkpoint_id TEXT NOT NULL REFERENCES checkpoints(checkpoint_id) ON DELETE CASCADE,
            tool_call_id TEXT NOT NULL,
            source_job_id TEXT NOT NULL,
            source_job_kind TEXT NOT NULL,
            session_id TEXT NOT NULL,
            agent_run_id TEXT NOT NULL,
            PRIMARY KEY(checkpoint_id,tool_call_id)
        )",
    },
    RequiredObject {
        name: "runtime_events",
        sql: "
        CREATE TABLE runtime_events (
            event_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            task_id TEXT,
            event_type TEXT NOT NULL,
            at_ms INTEGER NOT NULL,
            visibility TEXT NOT NULL,
            payload_json TEXT NOT NULL
        )
        ",
    },
    RequiredObject {
        name: "runtime_jobs",
        sql: "
        CREATE TABLE runtime_jobs (
            job_id TEXT PRIMARY KEY,
            job_kind TEXT NOT NULL,
            status TEXT NOT NULL,
            run_at_ms INTEGER NOT NULL,
            lease_owner TEXT,
            lease_expires_at_ms INTEGER,
            retry_count INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 0,
            backoff_policy_json TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            session_id TEXT,
            branch_id TEXT,
            checkpoint_id TEXT,
            payload_ref TEXT,
            output_refs_json TEXT NOT NULL DEFAULT '[]',
            last_error TEXT,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL,
            heartbeat_at_ms INTEGER,
            lease_reclaim_count INTEGER NOT NULL DEFAULT 0 CHECK (lease_reclaim_count >= 0),
            lease_reclaim_not_before_ms INTEGER,
            UNIQUE(job_kind, idempotency_key)
        )
        ",
    },
    RequiredObject {
        name: "subagent_job_bindings",
        sql: SUBAGENT_JOB_BINDINGS_SQL,
    },
    RequiredObject {
        name: "runtime_job_outbox",
        sql: "
        CREATE TABLE runtime_job_outbox (
            job_id TEXT NOT NULL REFERENCES runtime_jobs(job_id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            published_at_ms INTEGER,
            generation INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (job_id, event_type)
        )
        ",
    },
    RequiredObject {
        name: "runtime_turn_supplement_queues",
        sql: "
        CREATE TABLE runtime_turn_supplement_queues (
            agent_run_id TEXT PRIMARY KEY,
            lifecycle_job_id TEXT NOT NULL UNIQUE REFERENCES runtime_jobs(job_id) ON DELETE CASCADE,
            session_id TEXT NOT NULL,
            authorization_digest TEXT NOT NULL,
            revision INTEGER NOT NULL,
            next_sequence INTEGER NOT NULL,
            accepting INTEGER NOT NULL CHECK (accepting IN (0, 1)),
            entries_json TEXT NOT NULL,
            dedupe_json TEXT NOT NULL,
            closed_reason TEXT,
            updated_at_ms INTEGER NOT NULL
        )
        ",
    },
    RequiredObject {
        name: "resource_claims",
        sql: "
        CREATE TABLE resource_claims (
            resource_kind TEXT NOT NULL,
            resource_key TEXT NOT NULL,
            owner TEXT NOT NULL,
            owner_kind TEXT NOT NULL,
            session_id TEXT,
            branch_id TEXT,
            expires_at_ms INTEGER NOT NULL,
            metadata_json TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL,
            PRIMARY KEY (resource_kind, resource_key)
        )
        ",
    },
    RequiredObject {
        name: "dead_letters",
        sql: "
        CREATE TABLE dead_letters (
            dead_letter_id TEXT PRIMARY KEY,
            original_job_id TEXT NOT NULL,
            job_kind TEXT NOT NULL,
            status TEXT NOT NULL,
            session_id TEXT,
            branch_id TEXT,
            checkpoint_id TEXT,
            payload_ref TEXT,
            idempotency_key TEXT NOT NULL,
            failure_reason TEXT NOT NULL,
            last_error TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            first_failed_at_ms INTEGER NOT NULL,
            last_failed_at_ms INTEGER NOT NULL,
            replay_policy_json TEXT NOT NULL,
            replayed_job_id TEXT,
            dismissed_by TEXT,
            dismissed_reason TEXT,
            updated_at_ms INTEGER NOT NULL,
            UNIQUE(original_job_id)
        )
        ",
    },
    RequiredObject {
        name: "external_context_objects",
        sql: EXTERNAL_CONTEXT_OBJECTS_SQL,
    },
    RequiredObject {
        name: "external_context_links",
        sql: "
        CREATE TABLE external_context_links (
            session_id TEXT NOT NULL,
            object_id TEXT NOT NULL,
            turn_id TEXT NOT NULL DEFAULT '',
            tool_call_id TEXT NOT NULL DEFAULT '',
            source_provider_id TEXT NOT NULL,
            source_tool_name TEXT NOT NULL,
            linked_at_ms INTEGER NOT NULL,
            PRIMARY KEY (session_id, object_id, turn_id, tool_call_id)
        )
        ",
    },
];

const TRANSCRIPT_CURRENT_GENERATIONS_SQL: &str = "
CREATE TABLE transcript_projection_current_generations (
    session_id TEXT NOT NULL,
    projection_version TEXT NOT NULL,
    projection_generation TEXT NOT NULL,
    source_high_water INTEGER NOT NULL,
    PRIMARY KEY (session_id, projection_version),
    FOREIGN KEY (session_id, projection_version, projection_generation)
        REFERENCES transcript_projection_heads(session_id, projection_version, projection_generation)
        ON DELETE CASCADE
)";

const TRANSCRIPT_CURRENT_RECOVERIES_SQL: &str = "
CREATE TABLE transcript_projection_current_recoveries (
    session_id TEXT NOT NULL,
    projection_version TEXT NOT NULL,
    projection_generation TEXT NOT NULL,
    source_high_water INTEGER NOT NULL,
    checkpoint_json TEXT NOT NULL,
    frontier_json TEXT NOT NULL,
    PRIMARY KEY (session_id, projection_version, projection_generation),
    FOREIGN KEY (session_id, projection_version, projection_generation)
        REFERENCES transcript_projection_heads(session_id, projection_version, projection_generation)
        ON DELETE CASCADE
)";

const TRANSCRIPT_TABLES: &[RequiredObject] = &[
    RequiredObject {
        name: "transcript_projection_heads",
        sql: "
        CREATE TABLE transcript_projection_heads (
            session_id TEXT NOT NULL,
            projection_version TEXT NOT NULL,
            projection_generation TEXT NOT NULL,
            source_high_water INTEGER NOT NULL,
            invalidation_reason TEXT,
            PRIMARY KEY (session_id, projection_version, projection_generation)
        )
        ",
    },
    RequiredObject {
        name: "transcript_projection_current_generations",
        sql: TRANSCRIPT_CURRENT_GENERATIONS_SQL,
    },
    RequiredObject {
        name: "transcript_projection_current_recoveries",
        sql: TRANSCRIPT_CURRENT_RECOVERIES_SQL,
    },
    RequiredObject {
        name: "transcript_block_identities",
        sql: "
        CREATE TABLE transcript_block_identities (
            session_id TEXT NOT NULL,
            projection_version TEXT NOT NULL,
            projection_generation TEXT NOT NULL,
            block_id TEXT NOT NULL,
            order_source_sequence INTEGER NOT NULL,
            order_ordinal INTEGER NOT NULL,
            PRIMARY KEY (session_id, projection_version, projection_generation, block_id),
            UNIQUE (session_id, projection_version, projection_generation, order_source_sequence, order_ordinal),
            FOREIGN KEY (session_id, projection_version, projection_generation)
                REFERENCES transcript_projection_heads(session_id, projection_version, projection_generation)
                ON DELETE CASCADE
        )
        ",
    },
    RequiredObject {
        name: "transcript_block_versions",
        sql: "
        CREATE TABLE transcript_block_versions (
            session_id TEXT NOT NULL,
            projection_version TEXT NOT NULL,
            projection_generation TEXT NOT NULL,
            block_id TEXT NOT NULL,
            applied_source_sequence INTEGER NOT NULL,
            block_revision INTEGER NOT NULL,
            block_json TEXT NOT NULL,
            PRIMARY KEY (session_id, projection_version, projection_generation, block_id, applied_source_sequence),
            UNIQUE (session_id, projection_version, projection_generation, block_id, block_revision),
            FOREIGN KEY (session_id, projection_version, projection_generation, block_id)
                REFERENCES transcript_block_identities(session_id, projection_version, projection_generation, block_id)
                ON DELETE CASCADE
        )
        ",
    },
    RequiredObject {
        name: "transcript_resume_cursors",
        sql: "
        CREATE TABLE transcript_resume_cursors (
            session_id TEXT NOT NULL,
            projection_version TEXT NOT NULL,
            projection_generation TEXT NOT NULL,
            stream_id TEXT NOT NULL,
            source_high_water INTEGER NOT NULL,
            cursor TEXT NOT NULL,
            PRIMARY KEY (session_id, projection_version, projection_generation, stream_id, source_high_water),
            FOREIGN KEY (session_id, projection_version, projection_generation)
                REFERENCES transcript_projection_heads(session_id, projection_version, projection_generation)
                ON DELETE CASCADE
        )
        ",
    },
    RequiredObject {
        name: "transcript_projection_frontiers",
        sql: "
        CREATE TABLE transcript_projection_frontiers (
            frontier_ref TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            projection_version TEXT NOT NULL,
            projection_generation TEXT NOT NULL,
            source_high_water INTEGER NOT NULL,
            frontier_json TEXT NOT NULL,
            UNIQUE (session_id, projection_version, projection_generation, source_high_water),
            FOREIGN KEY (session_id, projection_version, projection_generation)
                REFERENCES transcript_projection_heads(session_id, projection_version, projection_generation)
                ON DELETE CASCADE
        )
        ",
    },
    RequiredObject {
        name: "transcript_projection_checkpoints",
        sql: "
        CREATE TABLE transcript_projection_checkpoints (
            session_id TEXT NOT NULL,
            projection_version TEXT NOT NULL,
            projection_generation TEXT NOT NULL,
            source_high_water INTEGER NOT NULL,
            frontier_ref TEXT NOT NULL REFERENCES transcript_projection_frontiers(frontier_ref),
            checkpoint_json TEXT NOT NULL,
            PRIMARY KEY (session_id, projection_version, projection_generation, source_high_water),
            FOREIGN KEY (session_id, projection_version, projection_generation)
                REFERENCES transcript_projection_heads(session_id, projection_version, projection_generation)
                ON DELETE CASCADE
        )
        ",
    },
    RequiredObject {
        name: "transcript_projection_commits",
        sql: "
        CREATE TABLE transcript_projection_commits (
            commit_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            projection_version TEXT NOT NULL,
            projection_generation TEXT NOT NULL,
            expected_source_high_water INTEGER NOT NULL,
            source_high_water INTEGER NOT NULL,
            commit_json TEXT NOT NULL,
            FOREIGN KEY (session_id, projection_version, projection_generation)
                REFERENCES transcript_projection_heads(session_id, projection_version, projection_generation)
                ON DELETE CASCADE
        )
        ",
    },
];

const REQUIRED_INDEXES: &[RequiredObject] = &[
    RequiredObject {
        name: "idx_session_message_history_recent_user",
        sql: SESSION_HISTORY_RECENT_INDEX_SQL,
    },
    RequiredObject {
        name: "idx_runtime_job_waiters_source",
        sql: "CREATE INDEX idx_runtime_job_waiters_source ON runtime_job_waiters(source_job_id,checkpoint_id,tool_call_id)",
    },
    RequiredObject {
        name: "idx_checkpoints_session_updated",
        sql: "CREATE INDEX idx_checkpoints_session_updated ON checkpoints(session_id, updated_at_ms DESC, checkpoint_id DESC)",
    },
    RequiredObject {
        name: "idx_session_runtime_snapshots_updated",
        sql: "CREATE INDEX idx_session_runtime_snapshots_updated ON session_runtime_snapshots(updated_at_ms DESC, session_id ASC)",
    },
    RequiredObject {
        name: "idx_runtime_events_session_at",
        sql: "CREATE INDEX idx_runtime_events_session_at ON runtime_events(session_id, at_ms ASC, event_id ASC)",
    },
    RequiredObject {
        name: "idx_runtime_jobs_status_run_at",
        sql: "CREATE INDEX idx_runtime_jobs_status_run_at ON runtime_jobs(status, run_at_ms ASC, job_id ASC)",
    },
    RequiredObject {
        name: "idx_runtime_jobs_session_branch_run_at",
        sql: "CREATE INDEX idx_runtime_jobs_session_branch_run_at ON runtime_jobs(session_id, branch_id, run_at_ms ASC, job_id ASC)",
    },
    RequiredObject {
        name: "idx_runtime_jobs_lease_expiry",
        sql: "CREATE INDEX idx_runtime_jobs_lease_expiry ON runtime_jobs(lease_expires_at_ms ASC, job_id ASC)",
    },
    RequiredObject {
        name: "idx_subagent_job_bindings_parent_run",
        sql: SUBAGENT_JOB_PARENT_RUN_INDEX,
    },
    RequiredObject {
        name: "idx_subagent_job_bindings_child_session",
        sql: SUBAGENT_JOB_CHILD_SESSION_INDEX,
    },
    RequiredObject {
        name: "idx_runtime_job_outbox_pending",
        sql: "CREATE INDEX idx_runtime_job_outbox_pending ON runtime_job_outbox(published_at_ms ASC, job_id ASC, event_type ASC)",
    },
    RequiredObject {
        name: "idx_resource_claims_owner",
        sql: "CREATE INDEX idx_resource_claims_owner ON resource_claims(owner, resource_kind, updated_at_ms DESC)",
    },
    RequiredObject {
        name: "idx_resource_claims_expiry",
        sql: "CREATE INDEX idx_resource_claims_expiry ON resource_claims(expires_at_ms ASC, resource_kind, resource_key)",
    },
    RequiredObject {
        name: "idx_dead_letters_status_failed_at",
        sql: "CREATE INDEX idx_dead_letters_status_failed_at ON dead_letters(status, last_failed_at_ms DESC, dead_letter_id DESC)",
    },
    RequiredObject {
        name: "idx_dead_letters_session_job_kind",
        sql: "CREATE INDEX idx_dead_letters_session_job_kind ON dead_letters(session_id, job_kind, status, last_failed_at_ms DESC, dead_letter_id DESC)",
    },
    RequiredObject {
        name: "idx_external_context_objects_provider_updated",
        sql: EXTERNAL_CONTEXT_PROVIDER_INDEX_SQL,
    },
    RequiredObject {
        name: "idx_external_context_objects_kind_updated",
        sql: EXTERNAL_CONTEXT_KIND_INDEX_SQL,
    },
    RequiredObject {
        name: "idx_external_context_links_session_linked",
        sql: "CREATE INDEX idx_external_context_links_session_linked ON external_context_links(session_id, linked_at_ms DESC, object_id ASC)",
    },
    RequiredObject {
        name: "idx_external_context_links_object",
        sql: "CREATE INDEX idx_external_context_links_object ON external_context_links(object_id, linked_at_ms DESC, session_id ASC)",
    },
];

const TRANSCRIPT_INDEXES: &[RequiredObject] = &[
    RequiredObject {
        name: "idx_transcript_block_identities_page",
        sql: "CREATE INDEX idx_transcript_block_identities_page ON transcript_block_identities(session_id, projection_version, projection_generation, order_source_sequence DESC, order_ordinal DESC, block_id ASC)",
    },
    RequiredObject {
        name: "idx_transcript_block_versions_waterline",
        sql: "CREATE INDEX idx_transcript_block_versions_waterline ON transcript_block_versions(session_id, projection_version, projection_generation, block_id, applied_source_sequence DESC)",
    },
    RequiredObject {
        name: "idx_transcript_resume_cursors_waterline",
        sql: "CREATE INDEX idx_transcript_resume_cursors_waterline ON transcript_resume_cursors(session_id, projection_version, projection_generation, stream_id, source_high_water DESC)",
    },
    RequiredObject {
        name: "idx_transcript_projection_checkpoints_waterline",
        sql: "CREATE INDEX idx_transcript_projection_checkpoints_waterline ON transcript_projection_checkpoints(session_id, projection_version, projection_generation, source_high_water DESC)",
    },
    RequiredObject {
        name: "idx_transcript_projection_commits_session",
        sql: "CREATE INDEX idx_transcript_projection_commits_session ON transcript_projection_commits(session_id, projection_version, projection_generation, source_high_water ASC, commit_id ASC)",
    },
];

pub(super) fn runtime_schema_user_table_count(conn: &Connection) -> Result<i64, String> {
    conn.query_row(
        "
        SELECT COUNT(*)
        FROM sqlite_master
        WHERE type = 'table'
          AND name NOT LIKE 'sqlite_%'
        ",
        [],
        |row| row.get(0),
    )
    .map_err(|err| format!("count runtime schema tables failed: {err}"))
}

pub(super) fn validate_schema_shape(conn: &Connection) -> Result<(), String> {
    validate_schema_shape_with_reclaim_budget(conn, true)
}

fn validate_schema_shape_with_reclaim_budget(
    conn: &Connection,
    reclaim_budget: bool,
) -> Result<(), String> {
    for table_name in user_tables(conn)? {
        if REQUIRED_TABLES
            .iter()
            .chain(TRANSCRIPT_TABLES)
            .all(|required| required.name != table_name)
        {
            return Err(format!("runtime sqlite unknown table: {table_name}"));
        }
    }
    for index_name in user_indexes(conn)? {
        if REQUIRED_INDEXES
            .iter()
            .chain(TRANSCRIPT_INDEXES)
            .all(|required| required.name != index_name)
        {
            return Err(format!("runtime sqlite unknown index: {index_name}"));
        }
    }
    let versions = schema_versions(conn)?;
    for table in REQUIRED_TABLES.iter().chain(TRANSCRIPT_TABLES) {
        if table.name == "subagent_job_bindings" && !versions.contains(&9) {
            continue;
        }
        if table.name.starts_with("session_message_history_") && !versions.contains(&7) {
            continue;
        }
        if table.name == "session_model_input_images" && !versions.contains(&6) {
            continue;
        }
        let expected_sql = if table.name == "runtime_jobs" && !reclaim_budget {
            previous_runtime_jobs_sql(table.sql)
        } else {
            table.sql.to_string()
        };
        validate_object_sql(conn, "table", table.name, &expected_sql)?;
    }
    for index in REQUIRED_INDEXES.iter().chain(TRANSCRIPT_INDEXES) {
        if index.name.starts_with("idx_subagent_job_bindings_") && !versions.contains(&9) {
            continue;
        }
        if index.name == "idx_session_message_history_recent_user" && !versions.contains(&7) {
            continue;
        }
        validate_object_sql(conn, "index", index.name, index.sql)?;
    }
    if versions.contains(&6) {
        validate_object_sql(
            conn,
            "trigger",
            "model_input_image_facts",
            MODEL_INPUT_IMAGES_TRIGGER,
        )?;
    }
    if versions.contains(&7) {
        validate_object_sql(
            conn,
            "trigger",
            "session_message_history_immutable",
            SESSION_HISTORY_IMMUTABLE_SQL,
        )?;
    }
    Ok(())
}

fn previous_runtime_jobs_sql(sql: &str) -> String {
    sql.replace("            lease_reclaim_count INTEGER NOT NULL DEFAULT 0 CHECK (lease_reclaim_count >= 0),\n", "")
        .replace("            lease_reclaim_not_before_ms INTEGER,\n", "")
}

fn validate_object_sql(
    conn: &Connection,
    object_type: &str,
    name: &str,
    expected_sql: &str,
) -> Result<(), String> {
    let actual_sql = object_sql(conn, object_type, name)?
        .ok_or_else(|| format!("runtime sqlite required {object_type} missing: {name}"))?;
    // SQLite ALTER ADD COLUMN places new fields before table constraints and
    // preserves the old whitespace. Compare the same strict definition without
    // requiring the formatting of a newly-created table.
    let normalize = |sql: &str| {
        if name == "runtime_jobs" {
            sql.split_whitespace().collect::<String>()
        } else {
            normalize_sql(sql)
        }
    };
    let actual = normalize(actual_sql.as_str());
    let expected = normalize(expected_sql);
    if actual != expected {
        return Err(format!(
            "runtime sqlite {object_type} definition mismatch: {name}"
        ));
    }
    Ok(())
}

fn normalize_sql(sql: &str) -> String {
    sql.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn object_sql(conn: &Connection, object_type: &str, name: &str) -> Result<Option<String>, String> {
    conn.query_row(
        "
        SELECT sql
        FROM sqlite_master
        WHERE type = ?1 AND name = ?2
        ",
        params![object_type, name],
        |row| row.get::<_, Option<String>>(0),
    )
    .optional()
    .map(|value| value.flatten())
    .map_err(|err| format!("load sqlite object sql failed: type={object_type} name={name}: {err}"))
}

fn schema_versions(conn: &Connection) -> Result<Vec<i64>, String> {
    let mut stmt = conn
        .prepare("SELECT version FROM schema_migrations ORDER BY version ASC")
        .map_err(|err| format!("prepare schema version query failed: {err}"))?;
    let rows = stmt
        .query_map([], |row| row.get::<_, i64>(0))
        .map_err(|err| format!("query schema versions failed: {err}"))?;
    let mut versions = Vec::new();
    for row in rows {
        versions.push(row.map_err(|err| format!("decode schema version failed: {err}"))?);
    }
    Ok(versions)
}

fn user_tables(conn: &Connection) -> Result<Vec<String>, String> {
    let mut stmt = conn
        .prepare(
            "
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name NOT LIKE 'sqlite_%'
            ORDER BY name ASC
            ",
        )
        .map_err(|err| format!("prepare user table query failed: {err}"))?;
    let rows = stmt
        .query_map([], |row| row.get::<_, String>(0))
        .map_err(|err| format!("query user tables failed: {err}"))?;
    let mut tables = Vec::new();
    for row in rows {
        tables.push(row.map_err(|err| format!("decode user table failed: {err}"))?);
    }
    Ok(tables)
}

fn user_indexes(conn: &Connection) -> Result<Vec<String>, String> {
    let mut stmt = conn
        .prepare(
            "
            SELECT name
            FROM sqlite_master
            WHERE type = 'index'
              AND sql IS NOT NULL
              AND name NOT LIKE 'sqlite_%'
            ORDER BY name ASC
            ",
        )
        .map_err(|err| format!("prepare user index query failed: {err}"))?;
    let rows = stmt
        .query_map([], |row| row.get::<_, String>(0))
        .map_err(|err| format!("query user indexes failed: {err}"))?;
    let mut indexes = Vec::new();
    for row in rows {
        indexes.push(row.map_err(|err| format!("decode user index failed: {err}"))?);
    }
    Ok(indexes)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn previous_schema(conn: &Connection) {
        for table in REQUIRED_TABLES.iter().chain(TRANSCRIPT_TABLES) {
            if matches!(
                table.name,
                "session_model_input_images" | "subagent_job_bindings"
            ) || table.name.starts_with("session_message_history_")
            {
                continue;
            }
            let sql = if table.name == "runtime_jobs" {
                previous_runtime_jobs_sql(table.sql)
            } else {
                table.sql.to_string()
            };
            conn.execute_batch(&sql).unwrap();
        }
        for index in REQUIRED_INDEXES.iter().chain(TRANSCRIPT_INDEXES) {
            if index.name == "idx_session_message_history_recent_user"
                || index.name.starts_with("idx_subagent_job_bindings_")
            {
                continue;
            }
            conn.execute_batch(index.sql).unwrap();
        }
        for version in 1..=4 {
            conn.execute("INSERT INTO schema_migrations VALUES(?1,1234)", [version])
                .unwrap();
        }
    }

    #[test]
    fn lease_reclaim_forward_migration_preserves_jobs_outbox_and_history() {
        let conn = Connection::open_in_memory().unwrap();
        previous_schema(&conn);
        conn.execute_batch("INSERT INTO runtime_jobs(job_id,job_kind,status,run_at_ms,retry_count,max_retries,backoff_policy_json,idempotency_key,created_at_ms,updated_at_ms,lease_owner,lease_expires_at_ms) VALUES('old-job','worker.noop','running',1,2,8,'{}','old-key',5,10,'old-lease',20); INSERT INTO runtime_job_outbox VALUES('old-job','runtime_job.terminal',NULL,2);").unwrap();
        ensure_schema(&conn).unwrap();
        let state = conn.query_row("SELECT status,retry_count,lease_owner,lease_expires_at_ms,lease_reclaim_count,lease_reclaim_not_before_ms FROM runtime_jobs", [], |row| Ok((
            row.get::<_, String>(0)?, row.get::<_, i64>(1)?, row.get::<_, String>(2)?,
            row.get::<_, i64>(3)?, row.get::<_, i64>(4)?, row.get::<_, Option<i64>>(5)?
        ))).unwrap();
        assert_eq!(
            state,
            ("running".into(), 2, "old-lease".into(), 20, 0, None)
        );
        assert_eq!(
            conn.query_row("SELECT generation FROM runtime_job_outbox", [], |row| row
                .get::<_, i64>(
                0
            ))
            .unwrap(),
            2
        );
        assert_eq!(
            conn.query_row(
                "SELECT COUNT(*) FROM schema_migrations WHERE version<=4 AND applied_at_ms=1234",
                [],
                |row| row.get::<_, i64>(0)
            )
            .unwrap(),
            4
        );
        assert_eq!(
            schema_versions(&conn).unwrap(),
            (1..=STORE_SCHEMA_VERSION).collect::<Vec<_>>()
        );
        ensure_schema(&conn).unwrap();
        assert!(conn
            .execute("UPDATE runtime_jobs SET lease_reclaim_count=-1", [])
            .is_err());
    }

    #[test]
    fn subagent_job_binding_upgrade_recovers_exact_parent_run_from_historical_work_packet() {
        use centaeris_core::runtime::subagent::{build_subagent_run_job, SubagentRunJobRequest};
        use centaeris_core::session::external_context::{
            ExternalContextObject, EXTERNAL_CONTEXT_SCHEMA_VERSION,
        };
        use centaeris_core::session::reliability::ParentRunSubagentScope;
        use serde_json::json;

        let conn = Connection::open_in_memory().unwrap();
        create_schema(&conn).unwrap();
        conn.execute_batch(
            "DROP TABLE subagent_job_bindings; DELETE FROM schema_migrations WHERE version=9;",
        )
        .unwrap();
        let job = build_subagent_run_job(SubagentRunJobRequest {
            session_id: "parent-session".into(),
            parent_turn_id: "earlier-turn".into(),
            tool_call_id: "agent-call".into(),
            subagent_id: "agent".into(),
            work_packet_ref: "work-packet".into(),
            checkpoint_id: None,
            run_at_ms: 1,
            created_at_ms: 1,
            max_retries: 0,
        });
        let cwd = std::env::current_dir().unwrap();
        let content = json!({
            "workPacket": {
                "run_context": {
                    "schema":"agent_run_context_v1","sessionId":"parent-session","branchId":"child-session",
                    "turnId":"child-turn","agentRunId":job.job_id,
                    "agentRef":{"agentId":"agent","agentRunId":job.job_id},
                    "parentAgentRef":{"agentId":"main","agentRunId":"parent-run"},"parentTurnId":"earlier-turn",
                    "depth":1,"cwd":cwd,"cancellationScopeId":"child-scope",
                    "parentCancellationScopeId":"parent-scope","cancelOnParentCancel":true,"createdAtMs":1
                },
                "task_brief":{"task_id":null,"objective":"Read a file","success_criteria":[],"constraints":[],"output_hint":null},
                "hot_view":{"summary":"","recent_message_ids":[],"state_kv":{}},"object_refs":[],
                "allowedTools":["read"],
                "delegatedToolContracts":[{"name":"read","providerId":"centaeris.core",
                    "contractDigest":format!("sha256:{}", "0".repeat(64)),"concurrencySafe":true}],
                "writablePathPrefixes":[],
                "output_contract":{"response_mode":"summary","expected_sections":[],
                    "require_artifact_refs":false,"max_summary_chars":null},
                "parent_checkpoint_id":null,"context_mode":"Borrow"
            }
        });
        let object = ExternalContextObject {
            schema_version: EXTERNAL_CONTEXT_SCHEMA_VERSION.into(),
            object_id: "work-packet".into(),
            object_kind: "subagent_work_packet".into(),
            source_provider_id: "centaeris.core".into(),
            source_tool_name: "agent".into(),
            title: "Read a file".into(),
            content: content.to_string(),
            metadata: json!({"schema":SUBAGENT_WORK_PACKET_METADATA_SCHEMA,
                "sessionId":"parent-session","parentTurnId":"earlier-turn","childTurnId":"child-turn",
                "toolCallId":"agent-call","childSessionId":"child-session","subagentId":"agent",
                "runtimeJobId":job.job_id}),
            updated_at_ms: 1,
        };
        super::super::sqlite_external_context::upsert_external_context_object_conn(&conn, &object)
            .unwrap();
        super::super::sqlite_reliability::insert_runtime_job(&conn, &job).unwrap();
        let replay = centaeris_core::session::reliability::RuntimeJobRecord {
            job_id: "runtime_job_replay:letter:manual".into(),
            idempotency_key: "dlq_replay:letter:manual".into(),
            ..job.clone()
        };
        super::super::sqlite_reliability::insert_runtime_job(&conn, &replay).unwrap();
        conn.execute(
            r#"INSERT INTO dead_letters(
                dead_letter_id,original_job_id,job_kind,status,session_id,branch_id,checkpoint_id,
                payload_ref,idempotency_key,failure_reason,last_error,attempts,first_failed_at_ms,
                last_failed_at_ms,replay_policy_json,replayed_job_id,updated_at_ms)
               SELECT 'letter',job_id,job_kind,'replayed',session_id,branch_id,checkpoint_id,
                      payload_ref,idempotency_key,'exhausted','timed out',1,2,2,
                      '{"maxReplays":1,"reuseIdempotencyKey":false,"forkOnConflict":false}',
                      'unrelated-replay',3
               FROM runtime_jobs WHERE job_id=?1"#,
            [&job.job_id],
        )
        .unwrap();

        assert!(ensure_schema(&conn)
            .unwrap_err()
            .contains("WorkPacket Run scope mismatch"));
        assert!(object_sql(&conn, "table", "subagent_job_bindings")
            .unwrap()
            .is_none());
        conn.execute(
            "UPDATE dead_letters SET replayed_job_id=?1 WHERE dead_letter_id='letter'",
            [&replay.job_id],
        )
        .unwrap();
        ensure_schema(&conn).unwrap();
        ensure_schema(&conn).unwrap();
        assert_eq!(
            super::super::sqlite_reliability::load_runtime_job_by_id(&conn, &replay.job_id)
                .unwrap(),
            Some(replay),
        );
        let cancellable = |agent_run_id: &str| {
            super::super::sqlite_reliability::list_cancellable_subagent_job_ids_conn(
                &conn,
                &ParentRunSubagentScope {
                    session_id: "parent-session".into(),
                    agent_run_id: agent_run_id.into(),
                },
            )
            .unwrap()
        };
        assert_eq!(cancellable("parent-run"), [job.job_id]);
        assert!(cancellable("another-run").is_empty());
    }

    #[test]
    fn lease_reclaim_migration_rejects_unknown_previous_shape_without_mutation() {
        let conn = Connection::open_in_memory().unwrap();
        previous_schema(&conn);
        conn.execute_batch("ALTER TABLE runtime_jobs ADD COLUMN unknown_field TEXT")
            .unwrap();
        let before = object_sql(&conn, "table", "runtime_jobs").unwrap();
        assert!(ensure_schema(&conn)
            .unwrap_err()
            .contains("definition mismatch"));
        assert_eq!(object_sql(&conn, "table", "runtime_jobs").unwrap(), before);
        assert_eq!(schema_versions(&conn).unwrap(), [1, 2, 3, 4]);
    }

    #[test]
    fn unsupported_schema_is_rejected_without_changing_stored_facts() {
        for version in (1..4).rev() {
            let conn = Connection::open_in_memory().unwrap();
            create_schema(&conn).unwrap();
            conn.execute(
                "DELETE FROM schema_migrations WHERE version > ?1",
                [version],
            )
            .unwrap();
            conn.execute_batch("INSERT INTO transcript_projection_heads VALUES('session-a','transcript.projection.v1','generation-a',1,NULL);").unwrap();
            let error = ensure_schema(&conn).expect_err("unsupported schema must fail");
            assert!(error.contains("unsupported"), "{error}");
            assert_eq!(
                schema_versions(&conn).unwrap(),
                (1..=version).collect::<Vec<_>>()
            );
            let reason: Option<String> = conn
                .query_row(
                    "SELECT invalidation_reason FROM transcript_projection_heads",
                    [],
                    |row| row.get(0),
                )
                .unwrap();
            assert_eq!(reason, None);
        }
    }
}
