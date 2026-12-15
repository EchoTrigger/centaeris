//! Instance-private execution index. The caller holds the service's exclusive lock.
use super::*;
use rusqlite::{params, Connection, OptionalExtension};

const VERSION: i64 = 4;
fn db(root: &Path, initialize: bool) -> Result<Connection, String> {
    let path = root.join("history.sqlite");
    let exists = path.exists();
    if !exists && !initialize {
        return Err("task_index_unavailable".into());
    }
    if exists
        && fs::symlink_metadata(&path)
            .map_err(|_| "task_index_unavailable")?
            .file_type()
            .is_symlink()
    {
        return Err("task_index_invalid".into());
    }
    let connection = Connection::open(&path).map_err(|_| "task_index_unavailable")?;
    if !exists {
        connection.execute_batch("PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; PRAGMA temp_store=MEMORY; BEGIN;
            CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL) WITHOUT ROWID;
            CREATE TABLE tasks(id TEXT PRIMARY KEY,record TEXT NOT NULL,live INTEGER NOT NULL,hot INTEGER NOT NULL) WITHOUT ROWID;
            CREATE TABLE operations(key BLOB PRIMARY KEY,receipt TEXT NOT NULL,task_id BLOB) WITHOUT ROWID;
            CREATE TABLE owner_barriers(owner TEXT PRIMARY KEY,reason TEXT NOT NULL) WITHOUT ROWID;
            CREATE TABLE output_consumptions(id TEXT PRIMARY KEY,receipt TEXT NOT NULL,reclaimed INTEGER NOT NULL CHECK(reclaimed IN (0,1))) WITHOUT ROWID;
            PRAGMA user_version=4; COMMIT;").map_err(|_|"task_index_unavailable")?;
    }
    validate(&connection)?;
    connection
        .execute_batch("PRAGMA synchronous=FULL; PRAGMA temp_store=MEMORY;")
        .map_err(|_| "task_index_unavailable")?;
    Ok(connection)
}

fn validate(connection: &Connection) -> Result<(), String> {
    validate_version(connection, VERSION)
}
pub(super) fn validate_version(
    connection: &Connection,
    expected_version: i64,
) -> Result<(), String> {
    let mode: String = connection
        .pragma_query_value(None, "journal_mode", |row| row.get(0))
        .map_err(|_| "task_index_invalid")?;
    if mode != "delete" {
        return Err("task_index_unsupported_schema".into());
    }
    let version: i64 = connection
        .pragma_query_value(None, "user_version", |r| r.get(0))
        .map_err(|_| "task_index_invalid")?;
    if version != expected_version {
        return Err("task_index_unsupported_schema".into());
    }
    let owner_table = if expected_version == 1 {
        "closed_runs"
    } else {
        "owner_barriers"
    };
    let mut tables = vec![
        ("metadata", vec!["key", "value"]),
        ("tasks", vec!["id", "record", "live", "hot"]),
        ("operations", vec!["key", "receipt", "task_id"]),
        (
            owner_table,
            if expected_version == 1 {
                vec!["id"]
            } else {
                vec!["owner", "reason"]
            },
        ),
    ];
    if expected_version >= 3 {
        tables.push(("output_consumptions", vec!["id", "receipt", "reclaimed"]));
    }
    for (table, expected) in tables {
        let mut query = connection
            .prepare(&format!("PRAGMA table_info({table})"))
            .map_err(|_| "task_index_invalid")?;
        let names = query
            .query_map([], |r| {
                Ok((
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, i64>(3)?,
                    r.get::<_, i64>(5)?,
                ))
            })
            .map_err(|_| "task_index_invalid")?
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| "task_index_invalid")?;
        let expected = expected
            .iter()
            .enumerate()
            .map(|(index, name)| {
                (
                    name.to_string(),
                    if table == "operations" && (*name == "key" || *name == "task_id") {
                        "BLOB"
                    } else if *name == "live" || *name == "hot" || *name == "reclaimed" {
                        "INTEGER"
                    } else {
                        "TEXT"
                    }
                    .to_string(),
                    if table == "operations" && *name == "task_id" {
                        0i64
                    } else {
                        1i64
                    },
                    if index == 0 { 1i64 } else { 0i64 },
                )
            })
            .collect::<Vec<_>>();
        if names != expected {
            return Err("task_index_invalid".into());
        }
    }
    let mut tables=connection.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").map_err(|_|"task_index_invalid")?;
    let names = tables
        .query_map([], |r| r.get::<_, String>(0))
        .map_err(|_| "task_index_invalid")?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| "task_index_invalid")?;
    let mut expected_tables = vec![owner_table, "metadata", "operations", "tasks"];
    if expected_version >= 3 {
        expected_tables.push("output_consumptions");
    }
    expected_tables.sort_unstable();
    if names != expected_tables {
        return Err("task_index_invalid".into());
    }
    drop(tables);
    let unexpected:i64=connection.query_row("SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger','view','index') AND name NOT LIKE 'sqlite_%'",[],|r|r.get(0)).map_err(|_|"task_index_invalid")?;
    if unexpected != 0 {
        return Err("task_index_invalid".into());
    }
    let mut table_list = connection
        .prepare("PRAGMA table_list")
        .map_err(|_| "task_index_invalid")?;
    let tables = table_list
        .query_map([], |r| Ok((r.get::<_, String>(1)?, r.get::<_, i64>(4)?)))
        .map_err(|_| "task_index_invalid")?;
    for table in tables {
        let (name, without_rowid) = table.map_err(|_| "task_index_invalid")?;
        if [
            "metadata",
            "tasks",
            "operations",
            "output_consumptions",
            owner_table,
        ]
        .contains(&name.as_str())
            && without_rowid != 1
        {
            return Err("task_index_invalid".into());
        }
    }
    Ok(())
}

pub(super) fn closed(root: &Path, owner: &EnvironmentTaskOwner) -> Result<bool, String> {
    Ok(db(root, false)?
        .query_row(
            "SELECT 1 FROM owner_barriers WHERE owner=?1 AND reason='ended'",
            [encode(owner)?],
            |r| r.get::<_, i64>(0),
        )
        .optional()
        .map_err(|_| "task_index_unavailable")?
        .is_some())
}
pub(super) fn check_execution(root: &Path, owner: &EnvironmentTaskOwner) -> Result<(), String> {
    let reason: Option<String> = db(root, false)?
        .query_row(
            "SELECT reason FROM owner_barriers WHERE owner=?1",
            [encode(owner)?],
            |r| r.get(0),
        )
        .optional()
        .map_err(|_| "task_index_unavailable")?;
    match reason.as_deref() {
        None => Ok(()),
        Some("upgradeRequired") => Err("task_owner_upgrade_required".into()),
        Some("ended") => Err(match owner {
            EnvironmentTaskOwner::AgentRun { .. } => "task_run_closed",
            EnvironmentTaskOwner::MaintenanceOperation { .. } => "task_operation_closed",
        }
        .into()),
        _ => Err("task_index_invalid".into()),
    }
}

fn encode(value: &impl Serialize) -> Result<String, String> {
    serde_json::to_string(value).map_err(|_| "task_encoding_failed".into())
}
fn decode<T: serde::de::DeserializeOwned>(value: String) -> Result<T, String> {
    serde_json::from_str(&value).map_err(|_| "task_index_invalid".into())
}

pub(super) fn record_text(record: &Record) -> Result<String, String> {
    encode(&(
        &record.digest,
        &record.creator_owner,
        record.identity_version,
        record.creator_epoch,
        &record.snapshot.operation_id,
        record.snapshot.scope == EnvironmentTaskScope::Environment,
        &record.snapshot.state,
        record.snapshot.exit_code,
        snapshot_flags(&record.snapshot),
    ))
}

fn snapshot_flags(task: &EnvironmentTaskSnapshot) -> u8 {
    u8::from(task.cleanup_complete)
        | (u8::from(task.output_complete) << 1)
        | match task.timed_out {
            None => 0,
            Some(false) => 4,
            Some(true) => 12,
        }
}

fn timeout_from_flags(flags: u8) -> Result<Option<bool>, String> {
    if flags > 15 || flags & 12 == 8 {
        return Err("task_index_invalid".into());
    }
    Ok((flags & 4 != 0).then_some(flags & 8 != 0))
}
fn record_value(instance: &str, id: String, value: String) -> Result<Record, String> {
    let (
        digest,
        owner,
        identity_version,
        epoch,
        operation_id,
        environment,
        state,
        exit_code,
        flags,
    ): (
        String,
        EnvironmentTaskOwner,
        TaskIdentityVersion,
        u64,
        String,
        bool,
        EnvironmentTaskState,
        Option<i32>,
        u8,
    ) = decode(value)?;
    let timed_out = timeout_from_flags(flags)?;
    let scope = if environment {
        EnvironmentTaskScope::Environment
    } else {
        owner_scope(&owner)
    };
    let record = Record {
        digest,
        creator_owner: owner,
        identity_version,
        creator_epoch: epoch,
        snapshot: EnvironmentTaskSnapshot {
            task_id: id.clone(),
            operation_id,
            scope,
            state,
            exit_code,
            timed_out,
            cleanup_complete: flags & 1 != 0,
            output_complete: flags & 2 != 0,
        },
    };
    record.validate(instance, &id)?;
    Ok(record)
}

pub(super) fn load(root: &Path) -> Result<Option<Journal>, String> {
    let connection = db(root, true)?;
    let value: Option<String> = connection
        .query_row("SELECT value FROM metadata WHERE key='journal'", [], |r| {
            r.get(0)
        })
        .optional()
        .map_err(|_| "task_index_unavailable")?;
    let Some(value) = value else {
        let facts:i64=connection.query_row("SELECT (SELECT COUNT(*) FROM tasks)+(SELECT COUNT(*) FROM operations)+(SELECT COUNT(*) FROM owner_barriers)",[],|row|row.get(0)).map_err(|_|"task_index_invalid")?;
        if facts != 0 {
            return Err("task_index_invalid".into());
        }
        return Ok(None);
    };
    let mut journal: Journal = decode(value)?;
    journal.validate_import()?;
    if !journal.tasks.is_empty() || !journal.receipts.is_empty() {
        return Err("task_index_invalid".into());
    }
    journal.index_root = Some(root.to_owned());
    let mut statement = connection
        .prepare("SELECT id,record,hot,live FROM tasks ORDER BY id")
        .map_err(|_| "task_index_unavailable")?;
    let records = statement
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, i64>(2)?,
                r.get::<_, i64>(3)?,
            ))
        })
        .map_err(|_| "task_index_unavailable")?;
    for entry in records {
        let (id, value, hot, live) = entry.map_err(|_| "task_index_unavailable")?;
        let record = record_value(&journal.instance, id.clone(), value)?;
        if !(0..=1).contains(&hot)
            || live != i64::from(!record.snapshot.cleanup_complete)
            || (live == 1 && hot == 0)
        {
            return Err("task_index_invalid".into());
        }
        if hot == 1 {
            journal.tasks.insert(id, record);
        }
    }
    if journal.tasks.len() > ENVIRONMENT_TASK_MAX_RECORDS {
        return Err("task_index_invalid".into());
    }
    Ok(Some(journal))
}

pub(super) fn task(root: &Path, id: &str) -> Result<Option<Record>, String> {
    let connection = db(root, false)?;
    let metadata: String = connection
        .query_row(
            "SELECT value FROM metadata WHERE key='journal'",
            [],
            |row| row.get(0),
        )
        .map_err(|_| "task_index_invalid")?;
    let journal: Journal = decode(metadata)?;
    journal.validate_import()?;
    let value: Option<String> = connection
        .query_row("SELECT record FROM tasks WHERE id=?1", [id], |row| {
            row.get(0)
        })
        .optional()
        .map_err(|_| "task_index_unavailable")?;
    value
        .map(|value| record_value(&journal.instance, id.to_owned(), value))
        .transpose()
}
#[derive(Serialize, Deserialize)]
enum StoredResult {
    Mutated(String, EnvironmentTaskState, Option<i32>, u8),
    RunEnded(Vec<String>, bool),
    OperationEnded(Vec<String>, bool),
}
fn receipt_text(receipt: &Receipt) -> Result<String, String> {
    let result = match &receipt.result {
        None => None,
        Some(EnvironmentTaskResult::Mutated { task }) => Some(StoredResult::Mutated(
            task.task_id.clone(),
            task.state.clone(),
            task.exit_code,
            snapshot_flags(task),
        )),
        Some(EnvironmentTaskResult::RunEnded {
            task_ids,
            cleanup_complete,
        }) => Some(StoredResult::RunEnded(task_ids.clone(), *cleanup_complete)),
        Some(EnvironmentTaskResult::OperationEnded {
            task_ids,
            cleanup_complete,
        }) => Some(StoredResult::OperationEnded(
            task_ids.clone(),
            *cleanup_complete,
        )),
        _ => return Err("task_receipt_invalid".into()),
    };
    encode(&(&receipt.digest, result))
}
fn operation_task(key: &str) -> Option<Vec<u8>> {
    let rest = key
        .strip_prefix("input:")
        .or_else(|| key.strip_prefix("terminate:"))?;
    Some(Sha256::digest(rest.split(':').next().unwrap_or(rest).as_bytes()).to_vec())
}
pub(super) fn receipt(root: &Path, key: &str) -> Result<Option<Receipt>, String> {
    let value: Option<String> = db(root, false)?
        .query_row(
            "SELECT receipt FROM operations WHERE key=?1",
            [Sha256::digest(key.as_bytes()).as_slice()],
            |r| r.get(0),
        )
        .optional()
        .map_err(|_| "task_index_unavailable")?;
    let Some(value) = value else { return Ok(None) };
    let (digest, result): (String, Option<StoredResult>) = decode(value)?;
    if digest.len() != 64
        || !digest
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    {
        return Err("task_receipt_invalid".into());
    }
    let result = match result {
        None => None,
        Some(StoredResult::RunEnded(task_ids, cleanup_complete)) => {
            if task_ids.len() > ENVIRONMENT_TASK_MAX_RECORDS {
                return Err("task_receipt_invalid".into());
            }
            Some(EnvironmentTaskResult::RunEnded {
                task_ids,
                cleanup_complete,
            })
        }
        Some(StoredResult::OperationEnded(task_ids, cleanup_complete)) => {
            if task_ids.len() > ENVIRONMENT_TASK_MAX_RECORDS {
                return Err("task_receipt_invalid".into());
            }
            Some(EnvironmentTaskResult::OperationEnded {
                task_ids,
                cleanup_complete,
            })
        }
        Some(StoredResult::Mutated(id, state, exit_code, flags)) => {
            let mut task = task(root, &id)?.ok_or("task_receipt_invalid")?.snapshot;
            task.state = state;
            task.exit_code = exit_code;
            task.timed_out = timeout_from_flags(flags)?;
            task.cleanup_complete = flags & 1 != 0;
            task.output_complete = flags & 2 != 0;
            Some(EnvironmentTaskResult::Mutated { task })
        }
    };
    Ok(Some(Receipt { digest, result }))
}

// Reconciliation must read the committed index, never an in-memory receipt
// whose completion persist may have failed. This lookup does not reserve work.
pub(super) fn input_receipt(
    root: &Path,
    key: &str,
    request_digest: &str,
    task_id: &str,
) -> Result<EnvironmentTaskResult, String> {
    let receipt = receipt(root, key)?.ok_or("task_operation_unknown")?;
    if receipt.digest != request_digest {
        return Err("task_operation_conflict".into());
    }
    match receipt.result {
        Some(ref result @ EnvironmentTaskResult::Mutated { ref task })
            if task.task_id == task_id =>
        {
            Ok(result.clone())
        }
        None => Err("task_operation_unknown".into()),
        _ => Err("task_receipt_invalid".into()),
    }
}

pub(super) fn live_bytes(root: &Path) -> Result<u64, String> {
    let connection = db(root, false)?;
    let pages: u64 = connection
        .pragma_query_value(None, "page_count", |row| row.get(0))
        .map_err(|_| "task_index_invalid")?;
    let free: u64 = connection
        .pragma_query_value(None, "freelist_count", |row| row.get(0))
        .map_err(|_| "task_index_invalid")?;
    let size: u64 = connection
        .pragma_query_value(None, "page_size", |row| row.get(0))
        .map_err(|_| "task_index_invalid")?;
    Ok(pages.saturating_sub(free).saturating_mul(size))
}
pub(super) fn bytes(root: &Path) -> Result<u64, String> {
    let mut total = 0u64;
    for entry in fs::read_dir(root).map_err(|_| "task_index_unavailable")? {
        let metadata = entry
            .map_err(|_| "task_index_unavailable")?
            .metadata()
            .map_err(|_| "task_index_unavailable")?;
        if metadata.is_file() {
            total = total
                .checked_add(charged_bytes(&metadata))
                .ok_or("task_journal_capacity")?;
        }
    }
    Ok(total)
}

fn write_error(error: rusqlite::Error) -> String {
    if error.sqlite_error_code() == Some(rusqlite::ErrorCode::DiskFull) {
        "task_index_capacity".into()
    } else {
        "task_journal_write_failed".into()
    }
}
pub(super) fn save(root: &Path, journal: &Journal) -> Result<(), String> {
    let mut metadata = journal.clone();
    metadata.tasks.clear();
    metadata.receipts.clear();
    let value = encode(&metadata)?;
    if value.len() > CONTROL_JOURNAL_BYTES {
        return Err("task_journal_too_large".into());
    }
    let mut connection = db(root, false)?;
    // Cap the complete database, including free pages. Rollback journal growth is
    // separately reserved before admission; SQLite never spills temporary tables.
    connection
        .pragma_update(
            None,
            "max_page_count",
            INDEX_BYTES
                / connection
                    .pragma_query_value(None, "page_size", |r| r.get::<_, usize>(0))
                    .map_err(|_| "task_index_invalid")?,
        )
        .map_err(|_| "task_index_unavailable")?;
    let tx = connection
        .transaction()
        .map_err(|_| "task_index_unavailable")?;
    tx.execute("INSERT INTO metadata VALUES('journal',?1) ON CONFLICT(key) DO UPDATE SET value=excluded.value",[value])
        .map_err(write_error)?;
    if let Some(owner) = &journal.closed_owner {
        tx.execute("INSERT INTO owner_barriers VALUES(?1,'ended') ON CONFLICT(owner) DO UPDATE SET reason='ended'", [encode(owner)?])
            .map_err(write_error)?;
    }
    for owner in &journal.import_upgrade_owners {
        tx.execute(
            "INSERT OR IGNORE INTO owner_barriers VALUES(?1,'upgradeRequired')",
            [encode(owner)?],
        )
        .map_err(write_error)?;
    }
    for (id, record) in &journal.tasks {
        record.validate(&journal.instance, id)?;
        let previous: Option<String> = tx
            .query_row("SELECT record FROM tasks WHERE id=?1", [id], |row| {
                row.get(0)
            })
            .optional()
            .map_err(|_| "task_index_unavailable")?;
        if let Some(previous) = previous {
            let previous = record_value(&journal.instance, id.clone(), previous)?;
            if previous.digest != record.digest
                || previous.creator_owner != record.creator_owner
                || previous.identity_version != record.identity_version
                || previous.creator_epoch != record.creator_epoch
                || previous.snapshot.operation_id != record.snapshot.operation_id
                || previous.snapshot.scope != record.snapshot.scope
            {
                return Err("task_index_identity_changed".into());
            }
        }
        tx.execute("INSERT INTO tasks VALUES(?1,?2,?3,1) ON CONFLICT(id) DO UPDATE SET record=excluded.record,live=excluded.live,hot=1",params![id,record_text(record)?,!record.snapshot.cleanup_complete])
            .map_err(write_error)?;
    }
    for (key, receipt) in &journal.receipts {
        tx.execute("INSERT INTO operations VALUES(?1,?2,?3) ON CONFLICT(key) DO UPDATE SET receipt=excluded.receipt",params![Sha256::digest(key.as_bytes()).as_slice(),receipt_text(receipt)?,operation_task(key)])
            .map_err(write_error)?;
    }
    tx.commit().map_err(write_error)
}

pub(super) fn cool(root: &Path, id: &str) -> Result<(), String> {
    db(root, false)?
        .execute("UPDATE tasks SET hot=0 WHERE id=?1 AND live=0", [id])
        .map_err(|_| "task_index_unavailable")?;
    Ok(())
}

pub(super) fn inspection(root: &Path, output: &Path) -> Result<serde_json::Value, String> {
    let mut connection = Connection::open_with_flags(
        root.join("history.sqlite"),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .map_err(|_| "task_index_unavailable")?;
    validate(&connection)?;
    let tx = connection
        .transaction()
        .map_err(|_| "task_index_unavailable")?;
    let value: String = tx
        .query_row("SELECT value FROM metadata WHERE key='journal'", [], |r| {
            r.get(0)
        })
        .map_err(|_| "task_index_invalid")?;
    let journal: Journal = decode(value)?;
    let mut query = tx
        .prepare("SELECT id,record,hot,live FROM tasks")
        .map_err(|_| "task_index_invalid")?;
    let mut rows = query.query([]).map_err(|_| "task_index_invalid")?;
    let (mut indexed, mut run, mut hot, mut active) = (0u64, 0u64, 0u64, 0u64);
    while let Some(row) = rows.next().map_err(|_| "task_index_invalid")? {
        let record = record_value(
            &journal.instance,
            row.get(0).map_err(|_| "task_index_invalid")?,
            row.get(1).map_err(|_| "task_index_invalid")?,
        )?;
        indexed += 1;
        hot += row.get::<_, u64>(2).map_err(|_| "task_index_invalid")?;
        active += row.get::<_, u64>(3).map_err(|_| "task_index_invalid")?;
        if journal
            .fence
            .as_ref()
            .is_some_and(|f| record.creator_owner == f.controller_owner)
        {
            run += 1;
        }
    }
    Ok(
        serde_json::json!({"schema":"environment.task.store.inspection.v2","instanceId":journal.instance,"controllerOwner":journal.fence.as_ref().map(|f|&f.controller_owner),"controllerEpoch":journal.fence.as_ref().map(|f|f.controller_epoch),"hotTasks":hot,"activeTasks":active,"indexedTasks":indexed,"indexedOwnerTasks":run,"controlDirectoryBytes":bytes(root)?,"outputDirectoryBytes":bytes(output)?}),
    )
}

/// A bounded scan: callers release each result before asking for the next one.
/// Only a closed Run with no uncertain input may lose its task-side replay data.
pub(super) fn next_closed(
    root: &Path,
    after: &str,
    current: &EnvironmentTaskOwner,
) -> Result<Option<(String, Record)>, String> {
    let connection = db(root, false)?;
    let metadata: String = connection
        .query_row(
            "SELECT value FROM metadata WHERE key='journal'",
            [],
            |row| row.get(0),
        )
        .map_err(|_| "task_index_invalid")?;
    let journal: Journal = decode(metadata)?;
    journal.validate_import()?;
    let mut query = connection
        .prepare("SELECT id,record FROM tasks WHERE id>?1 AND live=0 AND hot=0 ORDER BY id")
        .map_err(|_| "task_index_unavailable")?;
    let mut rows = query.query([after]).map_err(|_| "task_index_unavailable")?;
    while let Some(row) = rows.next().map_err(|_| "task_index_unavailable")? {
        let id: String = row.get(0).map_err(|_| "task_index_invalid")?;
        let record = record_value(
            &journal.instance,
            id.clone(),
            row.get(1).map_err(|_| "task_index_invalid")?,
        )?;
        if record.snapshot.scope == EnvironmentTaskScope::Environment {
            continue;
        }
        if &record.creator_owner == current || !closed(root, &record.creator_owner)? {
            continue;
        }
        let mut receipts = connection
            .prepare("SELECT receipt FROM operations WHERE task_id=?1")
            .map_err(|_| "task_index_unavailable")?;
        let entries = receipts
            .query_map([Sha256::digest(id.as_bytes()).as_slice()], |r| {
                r.get::<_, String>(0)
            })
            .map_err(|_| "task_index_unavailable")?;
        let mut uncertain = false;
        for value in entries {
            let (_, result): (String, Option<StoredResult>) =
                decode(value.map_err(|_| "task_index_invalid")?)?;
            uncertain |= result.is_none();
        }
        if !uncertain {
            return Ok(Some((id, record)));
        }
    }
    Ok(None)
}
/// A consumption marker is committed before any corresponding file is removed.
pub(super) struct OutputConsumption {
    pub(super) consumer_receipt_id: String,
    pub(super) reclaimed: bool,
}
pub(super) fn output_consumption(
    root: &Path,
    id: &str,
) -> Result<Option<OutputConsumption>, String> {
    let value: Option<(String, i64)> = db(root, false)?
        .query_row(
            "SELECT receipt,reclaimed FROM output_consumptions WHERE id=?1",
            [id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()
        .map_err(|_| "task_index_unavailable")?;
    value
        .map(|(consumer_receipt_id, reclaimed)| match reclaimed {
            0 | 1 => Ok(OutputConsumption {
                consumer_receipt_id,
                reclaimed: reclaimed == 1,
            }),
            _ => Err("task_index_invalid".into()),
        })
        .transpose()
}

pub(super) fn mark_output_reclaimed(root: &Path, id: &str) -> Result<(), String> {
    db(root, false)?
        .execute(
            "UPDATE output_consumptions SET reclaimed=1 WHERE id=?1 AND reclaimed=0",
            [id],
        )
        .map_err(write_error)?;
    Ok(())
}

pub(super) fn output_operations_complete(root: &Path, id: &str) -> Result<bool, String> {
    let connection = db(root, false)?;
    let mut statement = connection
        .prepare("SELECT receipt FROM operations WHERE task_id=?1")
        .map_err(|_| "task_index_unavailable")?;
    let entries = statement
        .query_map([Sha256::digest(id.as_bytes()).as_slice()], |row| {
            row.get::<_, String>(0)
        })
        .map_err(|_| "task_index_unavailable")?;
    for value in entries {
        let (_, result): (String, Option<StoredResult>) =
            decode(value.map_err(|_| "task_index_invalid")?)?;
        if result.is_none() {
            return Ok(false);
        }
    }
    Ok(true)
}

pub(super) fn consume_output(
    root: &Path,
    id: &str,
    consumer_receipt_id: &str,
) -> Result<(), String> {
    let mut connection = db(root, false)?;
    let page_size: usize = connection
        .pragma_query_value(None, "page_size", |row| row.get(0))
        .map_err(|_| "task_index_invalid")?;
    connection
        .pragma_update(None, "max_page_count", INDEX_BYTES / page_size)
        .map_err(write_error)?;
    let tx = connection.transaction().map_err(write_error)?;
    let existing: Option<String> = tx
        .query_row(
            "SELECT receipt FROM output_consumptions WHERE id=?1",
            [id],
            |row| row.get(0),
        )
        .optional()
        .map_err(|_| "task_index_unavailable")?;
    match existing {
        Some(existing) if existing != consumer_receipt_id => {
            return Err("task_output_consumption_conflict".into())
        }
        Some(_) => return Ok(()),
        None => {}
    }
    tx.execute(
        "INSERT INTO output_consumptions(id,receipt,reclaimed) VALUES(?1,?2,0)",
        params![id, consumer_receipt_id],
    )
    .map_err(write_error)?;
    tx.commit().map_err(write_error)
}

/// Scan no more than the hot-task bound per admission; later admissions continue.
pub(super) fn consumed_outputs(root: &Path, after: &str) -> Result<Vec<String>, String> {
    let connection = db(root, false)?;
    let mut statement = connection
        .prepare(
            "SELECT id FROM output_consumptions WHERE reclaimed=0 AND id>?1 ORDER BY id LIMIT ?2",
        )
        .map_err(|_| "task_index_unavailable")?;
    let ids = statement
        .query_map(params![after, ENVIRONMENT_TASK_MAX_RECORDS], |row| {
            row.get(0)
        })
        .map_err(|_| "task_index_unavailable")?
        .map(|row| row.map_err(|_| "task_index_invalid".into()))
        .collect();
    ids
}

pub(super) fn forget_closed(root: &Path, ids: &[String]) -> Result<(), String> {
    let mut connection = db(root, false)?;
    let tx = connection
        .transaction()
        .map_err(|_| "task_index_unavailable")?;
    {
        let mut consumptions = tx
            .prepare("DELETE FROM output_consumptions WHERE id=?1")
            .map_err(|_| "task_index_unavailable")?;
        let mut operations = tx
            .prepare("DELETE FROM operations WHERE task_id=?1")
            .map_err(|_| "task_index_unavailable")?;
        let mut tasks = tx
            .prepare("DELETE FROM tasks WHERE id=?1 AND live=0")
            .map_err(|_| "task_index_unavailable")?;
        for id in ids {
            consumptions
                .execute([id])
                .map_err(|_| "task_index_unavailable")?;
            operations
                .execute([Sha256::digest(id.as_bytes()).as_slice()])
                .map_err(|_| "task_index_unavailable")?;
            tasks.execute([id]).map_err(|_| "task_index_unavailable")?;
        }
    }
    tx.commit().map_err(|_| "task_index_unavailable".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn fixture() -> (PathBuf, Journal) {
        static SEQ: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let root = std::env::temp_dir().join(format!(
            "centaeris-index-test-{}-{}",
            std::process::id(),
            SEQ.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        fs::create_dir(&root).unwrap();
        let mut journal = Journal::open(&root, "instance").unwrap();
        journal
            .takeover(EnvironmentTaskFence {
                environment_instance_id: "instance".into(),
                controller_owner: EnvironmentTaskOwner::AgentRun {
                    run_id: "run".into(),
                },
                controller_epoch: 1,
                controller_purpose: EnvironmentTaskControllerPurpose::Execute,
            })
            .unwrap();
        journal.persist(&root).unwrap();
        (root, journal)
    }
    fn record(journal: &Journal, n: usize) -> Record {
        let fence = journal.fence.as_ref().unwrap();
        let operation = fence.operation_id(&format!("operation-{n}"));
        let id = task_identity(fence, &operation).unwrap();
        Record {
            digest: digest(&n).unwrap(),
            creator_owner: fence.controller_owner.clone(),
            identity_version: TaskIdentityVersion::OwnerV3,
            creator_epoch: 1,
            snapshot: EnvironmentTaskSnapshot {
                task_id: id,
                operation_id: operation,
                scope: EnvironmentTaskScope::Run {
                    run_id: fence.controller_owner.id().to_owned(),
                },
                state: EnvironmentTaskState::Exited,
                exit_code: Some(0),
                timed_out: None,
                cleanup_complete: true,
                output_complete: true,
            },
        }
    }
    #[test]
    fn timeout_observations_roundtrip_tasks_and_original_mutation_receipts() {
        let (root, mut journal) = fixture();
        for (n, observation) in [None, Some(false), Some(true)].into_iter().enumerate() {
            let mut record = record(&journal, n);
            record.snapshot.timed_out = observation;
            record.snapshot.exit_code = Some(124);
            let id = record.snapshot.task_id.clone();
            let original = record.snapshot.clone();
            journal.tasks.insert(id.clone(), record);
            journal.receipts.insert(
                format!("terminate:{id}:1:stop"),
                Receipt {
                    digest: "b".repeat(64),
                    result: Some(EnvironmentTaskResult::Mutated { task: original }),
                },
            );
        }
        journal.persist(&root).unwrap();
        let reopened = Journal::open(&root, "instance").unwrap();
        for (n, observation) in [None, Some(false), Some(true)].into_iter().enumerate() {
            let id = record(&reopened, n).snapshot.task_id;
            let stored = super::task(&root, &id).unwrap().unwrap().snapshot;
            assert_eq!(stored.timed_out, observation);
            assert_eq!(stored.exit_code, Some(124));
            let ack = receipt(&root, &format!("terminate:{id}:1:stop"))
                .unwrap()
                .unwrap()
                .result
                .unwrap();
            assert!(matches!(ack, EnvironmentTaskResult::Mutated { task }
                if task.timed_out == observation && task.exit_code == Some(124)));
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn version_three_timeout_migration_preserves_unknown_causes_and_exact_records() {
        for exit_code in [None, Some(124)] {
            let (root, mut journal) = fixture();
            let mut record = record(&journal, 0);
            record.snapshot.exit_code = exit_code;
            let id = record.snapshot.task_id.clone();
            let key = format!("terminate:{id}:1:stop");
            journal.tasks.insert(id.clone(), record.clone());
            journal.receipts.insert(
                key.clone(),
                Receipt {
                    digest: "b".repeat(64),
                    result: Some(EnvironmentTaskResult::Mutated {
                        task: record.snapshot.clone(),
                    }),
                },
            );
            journal.persist(&root).unwrap();
            let connection = Connection::open(root.join("history.sqlite")).unwrap();
            connection.execute_batch("PRAGMA user_version=3;").unwrap();
            let original_task: String = connection
                .query_row("SELECT record FROM tasks WHERE id=?1", [&id], |row| {
                    row.get(0)
                })
                .unwrap();
            let original_receipt: String = connection
                .query_row(
                    "SELECT receipt FROM operations WHERE key=?1",
                    [Sha256::digest(key.as_bytes()).as_slice()],
                    |row| row.get(0),
                )
                .unwrap();
            drop(connection);
            let reopened = Journal::open(&root, "instance").unwrap();
            assert_eq!(
                reopened.existing(&id, &record.digest).unwrap(),
                Some(record.snapshot.clone())
            );
            assert!(matches!(receipt(&root, &key).unwrap().unwrap().result,
                Some(EnvironmentTaskResult::Mutated { task })
                if task.timed_out.is_none() && task.exit_code == exit_code));
            let connection = Connection::open(root.join("history.sqlite")).unwrap();
            assert_eq!(
                connection
                    .pragma_query_value::<i64, _>(None, "user_version", |row| row.get(0))
                    .unwrap(),
                4
            );
            assert_eq!(
                connection
                    .query_row::<String, _, _>(
                        "SELECT record FROM tasks WHERE id=?1",
                        [&id],
                        |row| row.get(0),
                    )
                    .unwrap(),
                original_task
            );
            assert_eq!(
                connection
                    .query_row::<String, _, _>(
                        "SELECT receipt FROM operations WHERE key=?1",
                        [Sha256::digest(key.as_bytes()).as_slice()],
                        |row| row.get(0),
                    )
                    .unwrap(),
                original_receipt
            );
            drop(connection);
            fs::remove_dir_all(root).unwrap();
        }
    }

    #[test]
    fn legacy_json_timeout_import_preserves_unknown_task_and_receipt_causes() {
        let (root, mut journal) = fixture();
        let mut record = record(&journal, 0);
        record.snapshot.exit_code = Some(124);
        let id = record.snapshot.task_id.clone();
        let key = format!("terminate:{id}:1:stop");
        journal.tasks.insert(id.clone(), record.clone());
        journal.receipts.insert(
            key.clone(),
            Receipt {
                digest: "b".repeat(64),
                result: Some(EnvironmentTaskResult::Mutated {
                    task: record.snapshot,
                }),
            },
        );
        let mut legacy = serde_json::to_value(&journal).unwrap();
        legacy["tasks"][&id]["snapshot"]
            .as_object_mut()
            .unwrap()
            .remove("timedOut");
        legacy["receipts"][&key]["result"]["task"]
            .as_object_mut()
            .unwrap()
            .remove("timedOut");
        let imported = migration::read_journal(&serde_json::to_vec(&legacy).unwrap()).unwrap();
        assert_eq!(imported.tasks[&id].snapshot.timed_out, None);
        assert_eq!(imported.tasks[&id].snapshot.exit_code, Some(124));
        assert!(matches!(&imported.receipts[&key].result,
            Some(EnvironmentTaskResult::Mutated { task })
            if task.timed_out.is_none() && task.exit_code == Some(124)));
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn input_receipt_query_uses_only_committed_original_ack_and_never_writes() {
        let (root, mut journal) = fixture();
        let task = record(&journal, 0);
        let id = task.snapshot.task_id.clone();
        let key = input_identity(
            journal.fence.as_ref().unwrap(),
            &id,
            &journal.fence.as_ref().unwrap().operation_id("input"),
        )
        .unwrap();
        let request_digest = environment_task_input_digest(b"one input", false).unwrap();
        journal.tasks.insert(id.clone(), task.clone());
        journal.receipts.insert(
            key.clone(),
            Receipt {
                digest: request_digest.clone(),
                result: None,
            },
        );
        journal.persist(&root).unwrap();
        let mut ack = task.snapshot.clone();
        ack.state = EnvironmentTaskState::Running;
        ack.exit_code = None;
        ack.cleanup_complete = false;
        ack.output_complete = false;
        let result = EnvironmentTaskResult::Mutated { task: ack };
        journal.receipts.get_mut(&key).unwrap().result = Some(result.clone());
        let before = fs::read(root.join("history.sqlite")).unwrap();
        assert_eq!(
            input_receipt(&root, &key, &request_digest, &id).unwrap_err(),
            "task_operation_unknown"
        );
        assert_eq!(fs::read(root.join("history.sqlite")).unwrap(), before);
        journal.persist(&root).unwrap();
        let before = fs::read(root.join("history.sqlite")).unwrap();
        assert_eq!(
            input_receipt(&root, &key, &request_digest, &id).unwrap(),
            result
        );
        assert_eq!(
            input_receipt(&root, &key, &"a".repeat(64), &id).unwrap_err(),
            "task_operation_conflict"
        );
        assert_eq!(
            input_receipt(&root, &key, &request_digest, "another-task").unwrap_err(),
            "task_receipt_invalid"
        );
        assert_eq!(
            input_receipt(&root, "absent", &request_digest, &id).unwrap_err(),
            "task_operation_unknown"
        );
        assert_eq!(fs::read(root.join("history.sqlite")).unwrap(), before);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn malformed_constraints_and_unexpected_triggers_are_rejected_without_repair() {
        for change in [
            "DROP TABLE operations; CREATE TABLE operations(key BLOB,receipt TEXT,task_id BLOB)",
            "CREATE TRIGGER tamper AFTER INSERT ON metadata BEGIN DELETE FROM tasks; END",
        ] {
            let (root, _) = fixture();
            let db = Connection::open(root.join("history.sqlite")).unwrap();
            db.execute_batch(change).unwrap();
            drop(db);
            let before = fs::read(root.join("history.sqlite")).unwrap();
            assert!(Journal::open(&root, "instance").is_err());
            assert_eq!(fs::read(root.join("history.sqlite")).unwrap(), before);
            fs::remove_dir_all(root).unwrap();
        }
    }
    #[test]
    fn cold_corrupt_identity_is_rejected_instead_of_reinterpreted_or_repaired() {
        let (root, mut journal) = fixture();
        let mut task = record(&journal, 0);
        let id = task.snapshot.task_id.clone();
        journal.tasks.insert(id.clone(), task.clone());
        journal.persist(&root).unwrap();
        journal.retire_task(&id, 1, false);
        task.snapshot.operation_id = "1:another-operation".into();
        let db = Connection::open(root.join("history.sqlite")).unwrap();
        db.execute(
            "UPDATE tasks SET record=?1 WHERE id=?2",
            params![record_text(&task).unwrap(), id],
        )
        .unwrap();
        drop(db);
        assert!(super::task(&root, &id).is_err());
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn incomplete_output_quality_does_not_pin_finished_task_or_claim_complete_output() {
        let (root, mut journal) = fixture();
        let mut task = record(&journal, 0);
        task.snapshot.state = EnvironmentTaskState::Unknown;
        task.snapshot.output_complete = false;
        let id = task.snapshot.task_id.clone();
        journal.tasks.insert(id.clone(), task);
        journal.persist(&root).unwrap();
        assert!(!journal.retire_task(&id, 1, true));
        assert!(journal.retire_task(&id, 1, false));
        assert!(
            !super::task(&root, &id)
                .unwrap()
                .unwrap()
                .snapshot
                .output_complete
        );
        assert_eq!(inspection(&root, &root).unwrap()["activeTasks"], 0);
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn deleted_index_pages_restore_admission_without_a_second_database_copy() {
        let (root, journal) = fixture();
        let mut connection = db(&root, false).unwrap();
        let tx = connection.transaction().unwrap();
        for n in 0..30000 {
            let task = record(&journal, n);
            tx.execute(
                "INSERT INTO tasks VALUES(?1,?2,0,0)",
                params![task.snapshot.task_id, record_text(&task).unwrap()],
            )
            .unwrap();
            if n % 100 == 0 {
                let pages: u64 = tx
                    .pragma_query_value(None, "page_count", |row| row.get(0))
                    .unwrap();
                let size: u64 = tx
                    .pragma_query_value(None, "page_size", |row| row.get(0))
                    .unwrap();
                if pages * size > (INDEX_BYTES - CONTROL_COMPLETION_RESERVE_BYTES + 8192) as u64 {
                    break;
                }
            }
        }
        tx.commit().unwrap();
        assert_eq!(
            journal.preflight(4096).unwrap_err(),
            "task_journal_capacity"
        );
        let before = fs::metadata(root.join("history.sqlite")).unwrap().len();
        connection.execute("DELETE FROM tasks", []).unwrap();
        drop(connection);
        journal.preflight(4096).unwrap();
        assert_eq!(
            fs::metadata(root.join("history.sqlite")).unwrap().len(),
            before
        );
        assert!(!journal.poisoned);
        fs::remove_dir_all(root).unwrap();
    }
}

#[cfg(test)]
mod commit_tests {
    use super::*;
    fn fixture() -> (PathBuf, Journal) {
        let root = std::env::temp_dir().join(format!(
            "centaeris-index-commit-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&root).unwrap();
        let mut journal = Journal::open(&root, "instance").unwrap();
        journal
            .takeover(EnvironmentTaskFence {
                environment_instance_id: "instance".into(),
                controller_owner: EnvironmentTaskOwner::AgentRun {
                    run_id: "run".into(),
                },
                controller_epoch: 1,
                controller_purpose: EnvironmentTaskControllerPurpose::Execute,
            })
            .unwrap();
        journal.persist(&root).unwrap();
        (root, journal)
    }
    #[test]
    fn rejected_receipt_commit_does_not_publish_memory_intent_or_poison_controls() {
        let (root, mut journal) = fixture();
        let before = fs::read(root.join("history.sqlite")).unwrap();
        fs::create_dir(root.join("history.sqlite-journal")).unwrap();
        assert!(journal
            .reserve_receipt("input:task:rejected", &digest(&"input").unwrap())
            .is_err());
        assert!(journal.receipts.is_empty());
        assert!(!journal.poisoned);
        fs::remove_dir(root.join("history.sqlite-journal")).unwrap();
        assert_eq!(fs::read(root.join("history.sqlite")).unwrap(), before);
        assert!(journal
            .reserve_receipt("terminate:task", &digest(&"stop").unwrap())
            .is_ok());
        assert!(journal
            .reserve_receipt("endRun:run", &digest(&"end").unwrap())
            .is_ok());
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn sqlite_full_rolls_back_and_preserves_controls_without_poisoning_existing_journal() {
        let (root, mut journal) = fixture();
        let before = fs::read(root.join("history.sqlite")).unwrap();
        let mut candidate = journal.clone();
        candidate.receipts.insert(
            "endRun:oversized-storage-fault".into(),
            Receipt {
                digest: digest(&"fault").unwrap(),
                result: Some(EnvironmentTaskResult::RunEnded {
                    task_ids: vec!["x".repeat(69); 100000],
                    cleanup_complete: true,
                }),
            },
        );
        assert_eq!(candidate.persist(&root).unwrap_err(), "task_index_capacity");
        assert!(!candidate.poisoned);
        assert_eq!(fs::read(root.join("history.sqlite")).unwrap(), before);
        assert!(journal
            .reserve_receipt("terminate:task", &digest(&"stop").unwrap())
            .is_ok());
        assert!(journal
            .reserve_receipt("endRun:run", &digest(&"end").unwrap())
            .is_ok());
        fs::remove_dir_all(root).unwrap();
    }
}
#[cfg(test)]
mod output_consumption_migration_tests {
    use super::*;

    #[test]
    fn version_two_migration_preserves_task_receipts_and_unconsumed_output() {
        let root = crate::task_service::tests::root();
        let mut journal = Journal::open(&root, "instance").unwrap();
        let fence = EnvironmentTaskFence {
            environment_instance_id: "instance".into(),
            controller_owner: EnvironmentTaskOwner::AgentRun {
                run_id: "run".into(),
            },
            controller_epoch: 1,
            controller_purpose: EnvironmentTaskControllerPurpose::Execute,
        };
        journal.takeover(fence.clone()).unwrap();
        let operation = fence.operation_id("retained");
        let id = task_identity(&fence, &operation).unwrap();
        let record = Record {
            digest: "a".repeat(64),
            creator_owner: fence.controller_owner.clone(),
            identity_version: TaskIdentityVersion::OwnerV3,
            creator_epoch: 1,
            snapshot: EnvironmentTaskSnapshot {
                task_id: id.clone(),
                operation_id: operation,
                scope: owner_scope(&fence.controller_owner),
                state: EnvironmentTaskState::Exited,
                exit_code: Some(7),
                timed_out: None,
                cleanup_complete: true,
                output_complete: true,
            },
        };
        let key = format!("terminate:{id}:1:stop");
        journal.tasks.insert(id.clone(), record.clone());
        journal.receipts.insert(
            key.clone(),
            Receipt {
                digest: "b".repeat(64),
                result: Some(EnvironmentTaskResult::Mutated {
                    task: record.snapshot.clone(),
                }),
            },
        );
        journal.persist(&root).unwrap();
        let output = root.join("retained.output");
        fs::write(&output, b"unconsumed result").unwrap();
        let connection = Connection::open(root.join("history.sqlite")).unwrap();
        connection
            .execute_batch("DROP TABLE output_consumptions; PRAGMA user_version=2;")
            .unwrap();
        let original_task: String = connection
            .query_row("SELECT record FROM tasks WHERE id=?1", [&id], |row| {
                row.get(0)
            })
            .unwrap();
        let original_receipt: String = connection
            .query_row(
                "SELECT receipt FROM operations WHERE key=?1",
                [Sha256::digest(key.as_bytes()).as_slice()],
                |row| row.get(0),
            )
            .unwrap();
        drop(connection);
        let migrated = Journal::open(&root, "instance").unwrap();
        assert_eq!(
            migrated.existing(&id, &record.digest).unwrap(),
            Some(record.snapshot.clone())
        );
        assert!(output_consumption(&root, &id).unwrap().is_none());
        assert_eq!(fs::read(&output).unwrap(), b"unconsumed result");
        let connection = Connection::open(root.join("history.sqlite")).unwrap();
        assert_eq!(
            connection
                .pragma_query_value::<i64, _>(None, "user_version", |row| row.get(0))
                .unwrap(),
            4
        );
        assert_eq!(
            connection
                .query_row::<String, _, _>("SELECT record FROM tasks WHERE id=?1", [&id], |row| row
                    .get(0))
                .unwrap(),
            original_task
        );
        assert_eq!(
            connection
                .query_row::<String, _, _>(
                    "SELECT receipt FROM operations WHERE key=?1",
                    [Sha256::digest(key.as_bytes()).as_slice()],
                    |row| row.get(0)
                )
                .unwrap(),
            original_receipt
        );
        drop(connection);
        consume_output(&root, &id, "durable-result").unwrap();
        assert_eq!(
            output_consumption(&root, &id)
                .unwrap()
                .map(|consumption| consumption.consumer_receipt_id)
                .as_deref(),
            Some("durable-result")
        );
        assert!(consume_output(&root, &id, "another-result").is_err());
        assert!(output_operations_complete(&root, &id).unwrap());
        assert_eq!(
            consumed_outputs(&root, "").unwrap(),
            std::slice::from_ref(&id)
        );
        assert!(!output_consumption(&root, &id).unwrap().unwrap().reclaimed);
        mark_output_reclaimed(&root, &id).unwrap();
        assert!(consumed_outputs(&root, "").unwrap().is_empty());
        assert!(output_consumption(&root, &id).unwrap().unwrap().reclaimed);
        let reopened = Journal::open(&root, "instance").unwrap();
        assert_eq!(
            reopened.existing(&id, &record.digest).unwrap(),
            Some(record.snapshot)
        );
        assert!(matches!(
            receipt(&root, &key).unwrap().unwrap().result,
            Some(EnvironmentTaskResult::Mutated { .. })
        ));
        fs::remove_dir_all(root).unwrap();
    }
}
