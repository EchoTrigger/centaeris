//! A bounded, verified runtime view bound to an unchanged canonical source.

use centaeris_core::session::state::SessionStateSnapshot;
use postgres::GenericClient;

pub(in crate::postgres_store) const DDL: &str = r#"
CREATE TABLE runtime.session_source_mutations(session_id text PRIMARY KEY,revision bigint NOT NULL CHECK(revision>0));
CREATE TABLE runtime.session_source_checkpoints(session_id text PRIMARY KEY,source_sequence bigint NOT NULL CHECK(source_sequence>0),mutation_revision bigint NOT NULL CHECK(mutation_revision>=0),snapshot_json text NOT NULL);
CREATE FUNCTION runtime.record_session_source_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='UPDATE' AND OLD IS NOT DISTINCT FROM NEW THEN RETURN NULL; END IF;
 IF TG_OP='UPDATE' AND TG_TABLE_NAME='app_core_sessionevent'
  AND (to_jsonb(OLD)-'projects_to_agent_run_stream'-'insertedAt') IS NOT DISTINCT FROM (to_jsonb(NEW)-'projects_to_agent_run_stream'-'insertedAt') THEN RETURN NULL; END IF;
 INSERT INTO runtime.session_source_mutations(session_id,revision) VALUES(OLD.session_id,1)
 ON CONFLICT(session_id) DO UPDATE SET revision=session_source_mutations.revision+1;
 IF TG_OP='UPDATE' AND NEW.session_id IS DISTINCT FROM OLD.session_id THEN
  INSERT INTO runtime.session_source_mutations(session_id,revision) VALUES(NEW.session_id,1)
  ON CONFLICT(session_id) DO UPDATE SET revision=session_source_mutations.revision+1;
 END IF;
 RETURN NULL;
END;
$$;
CREATE TRIGGER model_input_image_source_mutation AFTER UPDATE OR DELETE ON runtime.session_model_input_images FOR EACH ROW EXECUTE FUNCTION runtime.record_session_source_mutation();
"#;

pub(in crate::postgres_store) const LEGACY_DDL: &str = r#"
ALTER TABLE runtime.session_source_checkpoints ADD COLUMN observations_json text NOT NULL DEFAULT '{}';
CREATE TRIGGER model_observation_content_source_mutation AFTER UPDATE OR DELETE ON runtime.model_observation_contents FOR EACH ROW EXECUTE FUNCTION runtime.record_session_source_mutation();
CREATE TRIGGER model_observation_manifest_source_mutation AFTER UPDATE OR DELETE ON runtime.model_observation_manifests FOR EACH ROW EXECUTE FUNCTION runtime.record_session_source_mutation();
"#;

pub(in crate::postgres_store) const OBSERVATION_INDEX_DDL: &str = r#"
CREATE INDEX IF NOT EXISTS session_observation_records ON public.app_core_sessionevent(session_id, ((payload->>'type')), sequence)
WHERE payload->>'type' IN ('model_request_started','compaction');
"#;

pub(in crate::postgres_store) const CANONICAL_TRIGGER_DDL: &str = r#"
CREATE TRIGGER session_event_source_mutation AFTER UPDATE OR DELETE ON public.app_core_sessionevent FOR EACH ROW EXECUTE FUNCTION runtime.record_session_source_mutation();
CREATE INDEX session_tool_call_origins ON public.app_core_sessionevent(session_id,((payload->'payload')->>'callId')) WHERE payload->>'type'='tool_call';
"#;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct SessionSourceWitness {
    pub(crate) sequence: u64,
    pub(crate) mutation_revision: i64,
}

pub(in crate::postgres_store) fn revision(
    client: &mut impl GenericClient,
    session_id: &str,
) -> Result<i64, String> {
    client.query_one(
        "SELECT COALESCE((SELECT revision FROM runtime.session_source_mutations WHERE session_id=$1),0)",
        &[&session_id],
    ).map(|row| row.get(0)).map_err(|error| error.to_string())
}

/// The source table belongs to the platform and may be absent in store-only
/// databases. Any operation that reuses source verification requires its guard.
pub(in crate::postgres_store) fn require_source_guard(
    client: &mut impl GenericClient,
) -> Result<(), String> {
    let guarded: bool = client.query_one(
        "SELECT EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid='public.app_core_sessionevent'::regclass AND tgname='session_event_source_mutation' AND tgenabled='O' AND NOT tgisinternal AND tgtype=25 AND tgfoid='runtime.record_session_source_mutation()'::regprocedure)",
        &[],
    ).map_err(|error| error.to_string())?.get(0);
    if !guarded {
        return Err("canonical Session source mutation guard missing".into());
    }
    Ok(())
}

pub(super) fn observation_witness(
    client: &mut impl GenericClient,
    session_id: &str,
    sequence: i32,
) -> Result<Option<SessionSourceWitness>, String> {
    let mutation_revision: Option<i64> = client
        .query_one(
            "SELECT CASE WHEN EXISTS(
             SELECT 1 FROM pg_trigger WHERE tgrelid='public.app_core_sessionevent'::regclass
               AND tgname='session_event_source_mutation' AND tgenabled='O'
               AND NOT tgisinternal AND tgtype=25
               AND tgfoid='runtime.record_session_source_mutation()'::regprocedure
         ) THEN COALESCE(
             (SELECT revision FROM runtime.session_source_mutations WHERE session_id=$1),0
         ) END",
            &[&session_id],
        )
        .map_err(|error| error.to_string())?
        .get(0);
    Ok(
        mutation_revision.map(|mutation_revision| SessionSourceWitness {
            sequence: sequence as u64,
            mutation_revision,
        }),
    )
}

pub(in crate::postgres_store) fn load_checkpoint(
    client: &mut impl GenericClient,
    session_id: &str,
    sequence: u64,
) -> Result<Option<(SessionStateSnapshot, SessionSourceWitness)>, String> {
    require_source_guard(client)?;
    let sequence = i64::try_from(sequence).map_err(|_| "Session source sequence overflow")?;
    let row = client.query_opt(
        "SELECT c.snapshot_json,c.mutation_revision FROM runtime.session_source_checkpoints c WHERE c.session_id=$1 AND c.source_sequence=$2 AND c.mutation_revision=COALESCE((SELECT revision FROM runtime.session_source_mutations WHERE session_id=$1),0)",
        &[&session_id, &sequence],
    ).map_err(|error| error.to_string())?;
    let Some(row) = row else { return Ok(None) };
    (|| {
        let snapshot: SessionStateSnapshot =
            serde_json::from_str(&row.get::<_, String>(0)).map_err(|error| error.to_string())?;
        centaeris_core::session::history::validate_session_snapshot_history(&snapshot)?;
        if snapshot.session_id != session_id {
            return Err("source checkpoint Session mismatch".into());
        }
        Ok((
            snapshot,
            SessionSourceWitness {
                sequence: sequence as u64,
                mutation_revision: row.get(1),
            },
        ))
    })()
    .map(Some)
}

pub(in crate::postgres_store) fn save_checkpoint(
    client: &mut impl GenericClient,
    snapshot: &centaeris_core::session::history::SessionSnapshotWriteV1,
    witness: SessionSourceWitness,
) -> Result<(), String> {
    let sequence =
        i64::try_from(witness.sequence).map_err(|_| "Session source sequence overflow")?;
    client.execute(
        "INSERT INTO runtime.session_source_checkpoints(session_id,source_sequence,mutation_revision,snapshot_json) VALUES($1,$2,$3,$4) ON CONFLICT(session_id) DO UPDATE SET source_sequence=excluded.source_sequence,mutation_revision=excluded.mutation_revision,snapshot_json=excluded.snapshot_json",
        &[&snapshot.session_id(),&sequence,&witness.mutation_revision,&snapshot.snapshot_json()],
    ).map_err(|error| error.to_string())?;
    Ok(())
}
