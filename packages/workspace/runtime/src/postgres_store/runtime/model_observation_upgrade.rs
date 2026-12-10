//! Upgrade reader for released inline and content-addressed observation records.

use std::collections::{BTreeSet, HashMap, HashSet};

use centaeris_core::session::{observation_log::ObservationLog, parse_wire_record};
use postgres::{GenericClient, Transaction};
use serde_json::Value;
use sha2::{Digest, Sha256};

const MODEL_OBSERVATION_CONTENT_DIGEST_DOMAIN: &[u8] = b"centaeris.model_observation_content.v1\0";
const MODEL_OBSERVATION_MANIFEST_DIGEST_DOMAIN: &[u8] =
    b"centaeris.model_observation_manifest.v1\0";

#[derive(Clone, Debug, PartialEq, Eq)]
struct ModelObservationContent {
    digest: String,
    kind: String,
    content_json: String,
    content_bytes: i64,
}

#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ModelObservationReference {
    kind: String,
    content_digest: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct ModelObservationChange {
    index: usize,
    reference: ModelObservationReference,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct ModelObservationManifest {
    digest: String,
    parent_digest: Option<String>,
    observation_count: usize,
    dispatch_message_digest: Option<String>,
    changes: Vec<ModelObservationChange>,
}

fn sha256_json(domain: &[u8], json: &str) -> String {
    let mut digest = Sha256::new();
    digest.update(domain);
    digest.update(json.as_bytes());
    format!("sha256:{:x}", digest.finalize())
}

fn model_request_manifest_key(
    wire: &serde_json::Value,
) -> Result<Option<(String, String)>, String> {
    if wire.get("type").and_then(serde_json::Value::as_str) != Some("model_request_started") {
        return Ok(None);
    }
    let session_id = wire
        .get("sessionId")
        .and_then(serde_json::Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .ok_or_else(|| "stored model request sessionId is required".to_string())?;
    if wire["payload"]["observations"].is_array() {
        return Ok(None);
    }
    let manifest = wire
        .pointer("/payload/observations")
        .and_then(serde_json::Value::as_object)
        .ok_or_else(|| "stored model request observation manifest is required".to_string())?;
    if manifest.keys().map(String::as_str).collect::<BTreeSet<_>>()
        != BTreeSet::from(["manifestDigest"])
    {
        return Err("stored model request observation manifest fields mismatch".to_string());
    }
    let digest = manifest
        .get("manifestDigest")
        .and_then(serde_json::Value::as_str)
        .ok_or_else(|| "stored model request observation manifestDigest is required".to_string())?;
    validate_model_observation_digest(digest)?;
    Ok(Some((session_id.to_string(), digest.to_string())))
}

fn validate_model_observation_digest(digest: &str) -> Result<(), String> {
    if digest.strip_prefix("sha256:").is_none_or(|hex| {
        hex.len() != 64
            || !hex
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    }) {
        return Err("model observation storage digest is invalid".to_string());
    }
    Ok(())
}

fn decode_model_observation_manifest(
    digest: String,
    parent_column: Option<String>,
    manifest_json: String,
    manifest_bytes: i64,
) -> Result<ModelObservationManifest, String> {
    validate_model_observation_digest(digest.as_str())?;
    if manifest_bytes != i64::try_from(manifest_json.len()).unwrap_or(-1)
        || sha256_json(
            MODEL_OBSERVATION_MANIFEST_DIGEST_DOMAIN,
            manifest_json.as_str(),
        ) != digest
    {
        return Err("stored model observation manifest digest mismatch".to_string());
    }
    let value = serde_json::from_str::<serde_json::Value>(manifest_json.as_str())
        .map_err(|error| format!("decode stored model observation manifest failed: {error}"))?;
    if serde_json::to_string(&value)
        .map_err(|error| format!("encode stored model observation manifest failed: {error}"))?
        != manifest_json
    {
        return Err("stored model observation manifest is not canonical JSON".to_string());
    }
    let object = value
        .as_object()
        .ok_or_else(|| "stored model observation manifest is invalid".to_string())?;
    let mut fields = BTreeSet::from(["changes", "observationCount", "parentDigest"]);
    let dispatch_message_digest = if let Some(digest) = object.get("dispatchMessageDigest") {
        let digest = digest.as_str().ok_or_else(|| {
            "stored model observation manifest dispatchMessageDigest is invalid".to_string()
        })?;
        validate_model_observation_digest(digest)?;
        fields.insert("dispatchMessageDigest");
        Some(digest.to_owned())
    } else {
        None
    };
    if object.keys().map(String::as_str).collect::<BTreeSet<_>>() != fields {
        return Err("stored model observation manifest fields mismatch".to_string());
    }
    let parent_digest = match object.get("parentDigest") {
        Some(serde_json::Value::Null) => None,
        Some(serde_json::Value::String(value)) => {
            validate_model_observation_digest(value)?;
            if value == &digest {
                return Err("stored model observation manifest self-parent".to_string());
            }
            Some(value.clone())
        }
        _ => return Err("stored model observation manifest parentDigest is invalid".to_string()),
    };
    if parent_digest != parent_column {
        return Err("stored model observation manifest parent binding mismatch".to_string());
    }
    let observation_count = object
        .get("observationCount")
        .and_then(serde_json::Value::as_u64)
        .and_then(|value| usize::try_from(value).ok())
        .ok_or_else(|| "stored model observation manifest count is invalid".to_string())?;
    let change_values = object
        .get("changes")
        .and_then(serde_json::Value::as_array)
        .ok_or_else(|| "stored model observation manifest changes are invalid".to_string())?;
    let mut changes = Vec::with_capacity(change_values.len());
    let mut previous_index = None;
    for change in change_values {
        let object = change
            .as_object()
            .ok_or_else(|| "stored model observation manifest change is invalid".to_string())?;
        if object.keys().map(String::as_str).collect::<BTreeSet<_>>()
            != BTreeSet::from(["contentDigest", "index", "kind"])
        {
            return Err("stored model observation manifest change fields mismatch".to_string());
        }
        let index = object
            .get("index")
            .and_then(serde_json::Value::as_u64)
            .and_then(|value| usize::try_from(value).ok())
            .filter(|index| *index < observation_count)
            .ok_or_else(|| {
                "stored model observation manifest change index is invalid".to_string()
            })?;
        if previous_index.is_some_and(|previous| index <= previous) {
            return Err("stored model observation manifest changes are not ordered".to_string());
        }
        previous_index = Some(index);
        let kind = object
            .get("kind")
            .and_then(serde_json::Value::as_str)
            .filter(|kind| {
                matches!(
                    *kind,
                    "system_prompt"
                        | "message"
                        | "input_image"
                        | "tool_catalog"
                        | "compaction_prompt"
                        | "input_uptake"
                        | "required_completion_delivery"
                )
            })
            .ok_or_else(|| {
                "stored model observation manifest change kind is invalid".to_string()
            })?;
        let content_digest = object
            .get("contentDigest")
            .and_then(serde_json::Value::as_str)
            .ok_or_else(|| {
                "stored model observation manifest contentDigest is invalid".to_string()
            })?;
        validate_model_observation_digest(content_digest)?;
        changes.push(ModelObservationChange {
            index,
            reference: ModelObservationReference {
                kind: kind.to_string(),
                content_digest: content_digest.to_string(),
            },
        });
    }
    if parent_digest.is_none()
        && changes
            .iter()
            .enumerate()
            .any(|(index, change)| change.index != index)
    {
        return Err("root model observation manifest append range has a hole".to_string());
    }
    Ok(ModelObservationManifest {
        digest,
        parent_digest,
        observation_count,
        changes,
        dispatch_message_digest,
    })
}

fn apply_model_observation_manifest(
    manifest: &ModelObservationManifest,
    mut references: Vec<ModelObservationReference>,
) -> Result<Vec<ModelObservationReference>, String> {
    if manifest.parent_digest.is_none() && !references.is_empty() {
        return Err("root model observation manifest has a parent state".to_string());
    }
    references.truncate(manifest.observation_count);
    for change in &manifest.changes {
        if change.index < references.len() {
            if references[change.index] == change.reference {
                return Err("model observation manifest contains a redundant change".to_string());
            }
            references[change.index] = change.reference.clone();
        } else if change.index == references.len() {
            references.push(change.reference.clone());
        } else {
            return Err("model observation manifest append range has a hole".to_string());
        }
    }
    if references.len() != manifest.observation_count {
        return Err("model observation manifest count mismatch".to_string());
    }
    Ok(references)
}

fn resolve_model_observation_manifest(
    session_id: &str,
    digest: &str,
    manifests: &HashMap<(String, String), ModelObservationManifest>,
    cache: &mut HashMap<(String, String), Vec<ModelObservationReference>>,
) -> Result<Vec<ModelObservationReference>, String> {
    let root = (session_id.to_string(), digest.to_string());
    if let Some(references) = cache.get(&root) {
        return Ok(references.clone());
    }
    let mut chain = Vec::new();
    let mut visiting = HashSet::new();
    let mut next = Some(root.clone());
    let mut references = Vec::new();
    while let Some(key) = next {
        if let Some(cached) = cache.get(&key) {
            references = cached.clone();
            break;
        }
        if !visiting.insert(key.clone()) {
            return Err("stored model observation manifest parent cycle".to_string());
        }
        let manifest = manifests
            .get(&key)
            .ok_or_else(|| "stored model observation manifest is missing".to_string())?
            .clone();
        next = manifest
            .parent_digest
            .as_ref()
            .map(|parent| (session_id.to_string(), parent.clone()));
        chain.push(manifest);
    }
    for manifest in chain.into_iter().rev() {
        references = apply_model_observation_manifest(&manifest, references)?;
    }
    cache.insert(root.clone(), references);
    cache
        .get(&root)
        .cloned()
        .ok_or_else(|| "stored model observation manifest is missing".to_string())
}

fn load_model_observation_manifests<C: GenericClient>(
    client: &mut C,
    roots: &BTreeSet<(String, String)>,
) -> Result<HashMap<(String, String), ModelObservationManifest>, String> {
    if roots.is_empty() {
        return Ok(HashMap::new());
    }
    let session_ids = roots
        .iter()
        .map(|(session_id, _)| session_id.clone())
        .collect::<Vec<_>>();
    let manifest_digests = roots
        .iter()
        .map(|(_, digest)| digest.clone())
        .collect::<Vec<_>>();
    client
        .query(
            "WITH RECURSIVE requested(session_id,manifest_digest) AS (SELECT * FROM UNNEST($1::text[],$2::text[])), chain(session_id,manifest_digest,parent_digest,manifest_json,manifest_bytes) AS (SELECT manifest.session_id,manifest.manifest_digest,manifest.parent_digest,manifest.manifest_json,manifest.manifest_bytes FROM runtime.model_observation_manifests manifest JOIN requested USING(session_id,manifest_digest) UNION SELECT parent.session_id,parent.manifest_digest,parent.parent_digest,parent.manifest_json,parent.manifest_bytes FROM runtime.model_observation_manifests parent JOIN chain child ON parent.session_id=child.session_id AND parent.manifest_digest=child.parent_digest) SELECT session_id,manifest_digest,parent_digest,manifest_json,manifest_bytes FROM chain",
            &[&session_ids, &manifest_digests],
        )
        .map_err(|error| format!("load model observation manifests failed: {error}"))?
        .into_iter()
        .map(|row| {
            let session_id = row.get::<_, String>(0);
            let digest = row.get::<_, String>(1);
            let manifest = decode_model_observation_manifest(
                digest.clone(),
                row.get(2),
                row.get(3),
                row.get(4),
                )?;
            Ok(((session_id, digest), manifest))
        })
        .collect::<Result<HashMap<_, _>, String>>()
}

#[derive(Default)]
struct LegacyHydrator {
    root: Option<(String, String)>,
    dispatch_digest: Option<String>,
    references: Vec<ModelObservationReference>,
    legacy_run_turns: HashMap<(String, String), Option<String>>,
}

impl LegacyHydrator {
    fn hydrate_record<C: GenericClient>(
        &mut self,
        client: &mut C,
        wire: &mut serde_json::Value,
    ) -> Result<(), String> {
        let Some(key) = model_request_manifest_key(wire)? else {
            if wire["type"] == "model_request_started" {
                self.root = None;
                self.references.clear();
            }
            return recover_legacy_material_membership(client, &mut self.legacy_run_turns, wire);
        };
        if self.root.as_ref() != Some(&key) {
            // The common ordered-recovery case reads one compact delta, rather
            // than loading the ancestor chain again for every historical root.
            let row = client.query_opt(
                "SELECT parent_digest,manifest_json,manifest_bytes FROM runtime.model_observation_manifests WHERE session_id=$1 AND manifest_digest=$2",
                &[&key.0, &key.1],
            ).map_err(|error|format!("load recovery model observation manifest failed: {error}"))?
                .ok_or("stored model observation manifest is missing")?;
            let manifest = decode_model_observation_manifest(
                key.1.clone(),
                row.get(0),
                row.get(1),
                row.get(2),
            )?;
            let dispatch_digest = manifest.dispatch_message_digest.clone();
            let manifests = if self.can_extend(&key, &manifest) {
                HashMap::from([(key.clone(), manifest)])
            } else {
                load_model_observation_manifests(client, &BTreeSet::from([key.clone()]))?
            };
            self.resolve_loaded_root(&key, &manifests)?;
            self.dispatch_digest = dispatch_digest;
        }
        let keys = self
            .references
            .iter()
            .map(|reference| reference.content_digest.clone())
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect::<Vec<_>>();
        let rows = client.query(
            "SELECT content_digest,kind,content_json,content_bytes FROM runtime.model_observation_contents WHERE session_id=$1 AND content_digest=ANY($2)",
            &[&key.0,&keys],
        ).map_err(|error|format!("load recovery model observation contents failed: {error}"))?;
        let contents = rows
            .into_iter()
            .map(|row| {
                let content = ModelObservationContent {
                    digest: row.get(0),
                    kind: row.get(1),
                    content_json: row.get(2),
                    content_bytes: row.get(3),
                };
                ((key.0.clone(), content.digest.clone()), content)
            })
            .collect::<HashMap<_, _>>();
        if contents.len() != keys.len() {
            return Err("stored model observation content set is incomplete".into());
        }
        hydrate_model_request_wire(wire, &self.references, &contents)?;
        validate_legacy_dispatch_digest(wire, self.dispatch_digest.as_deref())?;
        recover_legacy_material_membership(client, &mut self.legacy_run_turns, wire)
    }

    fn can_extend(&self, key: &(String, String), manifest: &ModelObservationManifest) -> bool {
        self.root.as_ref().is_some_and(|(session, digest)| {
            session == &key.0 && manifest.parent_digest.as_ref() == Some(digest)
        })
    }

    fn resolve_loaded_root(
        &mut self,
        key: &(String, String),
        manifests: &HashMap<(String, String), ModelObservationManifest>,
    ) -> Result<(), String> {
        if self.root.as_ref() == Some(key) {
            return Ok(());
        }
        let manifest = manifests
            .get(key)
            .ok_or("stored model observation manifest is missing")?;
        let references = if self.can_extend(key, manifest) {
            apply_model_observation_manifest(manifest, self.references.clone())?
        } else {
            // This temporary cache contains only this requested root. It is
            // dropped before another record is hydrated, even after a branch.
            resolve_model_observation_manifest(&key.0, &key.1, manifests, &mut HashMap::new())?
        };
        self.root = Some(key.clone());
        self.references = references;
        Ok(())
    }
}

fn recover_legacy_material_membership(
    client: &mut impl GenericClient,
    turns: &mut HashMap<(String, String), Option<String>>,
    wire: &mut serde_json::Value,
) -> Result<(), String> {
    if wire["type"] != "model_request_started"
        || wire["payload"]["purpose"] != "main"
        || wire["payload"].get("requestOnlyMessageIds").is_some()
    {
        return Ok(());
    }
    let (Some(session), Some(run)) = (wire["sessionId"].as_str(), wire["agentRunId"].as_str())
    else {
        return Ok(());
    };
    let key = (session.to_owned(), run.to_owned());
    if !turns.contains_key(&key) {
        let turn = client
            .query_opt(
                "SELECT payload->>'turnId' FROM public.app_core_sessionevent \
              WHERE agent_run_id=$1 AND session_id=$2 AND NOT session_level \
              AND payload->>'type'='agent_run_started' ORDER BY agent_run_sequence LIMIT 1",
                &[&run, &session],
            )
            .map_err(|error| format!("load historical model observation Run failed: {error}"))?
            .map(|row| row.get(0));
        turns.insert(key.clone(), turn);
    }
    if let Some(turn) = &turns[&key] {
        crate::source_reconstruction::legacy_material_observation(wire, turn)?;
    }
    Ok(())
}

fn hydrate_model_request_wire(
    wire: &mut serde_json::Value,
    references: &[ModelObservationReference],
    contents: &HashMap<(String, String), ModelObservationContent>,
) -> Result<(), String> {
    let (session_id, _) = model_request_manifest_key(wire)?
        .ok_or_else(|| "stored model request manifest is missing".to_string())?;
    let observations = references
        .iter()
        .map(|reference| {
            let content = contents
                .get(&(session_id.clone(), reference.content_digest.clone()))
                .ok_or_else(|| "stored model observation content is missing".to_string())?;
            if content.kind != reference.kind
                || content.content_bytes != i64::try_from(content.content_json.len()).unwrap_or(-1)
                || sha256_json(
                    MODEL_OBSERVATION_CONTENT_DIGEST_DOMAIN,
                    content.content_json.as_str(),
                ) != reference.content_digest
            {
                return Err("stored model observation content binding mismatch".to_string());
            }
            let observation = serde_json::from_str::<serde_json::Value>(
                content.content_json.as_str(),
            )
            .map_err(|error| format!("decode stored model observation content failed: {error}"))?;
            if observation.get("kind").and_then(serde_json::Value::as_str)
                != Some(reference.kind.as_str())
                || !observation.is_object()
                || observation.get("contentDigest").is_some()
            {
                return Err("stored model observation content fields mismatch".to_string());
            }
            Ok(observation)
        })
        .collect::<Result<Vec<_>, String>>()?;
    wire.pointer_mut("/payload/observations")
        .ok_or_else(|| "stored model request observations are missing".to_string())?
        .clone_from(&serde_json::Value::Array(observations));
    Ok(())
}

pub(in crate::postgres_store) const DROP_LEGACY_DDL: &str = r#"
DROP TABLE runtime.model_observation_manifests, runtime.model_observation_contents;
ALTER TABLE runtime.session_source_checkpoints DROP COLUMN observations_json;
"#;

pub(in crate::postgres_store) fn migrate(tx: &mut Transaction<'_>) -> Result<(), String> {
    let canonical_exists: bool = tx
        .query_one(
            "SELECT to_regclass('public.app_core_sessionevent') IS NOT NULL",
            &[],
        )
        .map_err(|error| error.to_string())?
        .get(0);
    if !canonical_exists {
        let observations_exist: bool = tx
            .query_one(
                "SELECT EXISTS(SELECT 1 FROM runtime.model_observation_manifests)
                 OR EXISTS(SELECT 1 FROM runtime.model_observation_contents)",
                &[],
            )
            .map_err(|error| error.to_string())?
            .get(0);
        return if observations_exist {
            Err("canonical Session events are missing during observation upgrade".into())
        } else {
            Ok(())
        };
    }
    tx.batch_execute(
        "LOCK TABLE public.app_core_sessionevent, runtime.model_observation_manifests,
            runtime.model_observation_contents IN ACCESS EXCLUSIVE MODE",
    )
    .map_err(|error| format!("lock historical observation sources failed: {error}"))?;

    // Older databases can have store-only tables with no history. The initial
    // predicate also makes their empty source a no-op.
    let has_models: bool = tx.query_one(
        "SELECT EXISTS(SELECT 1 FROM public.app_core_sessionevent WHERE payload->>'type'='model_request_started')",
        &[],
    ).map_err(|error| error.to_string())?.get(0);
    if !has_models {
        return Ok(());
    }

    let mut after_session = None::<String>;
    let mut after_sequence = 0;
    let mut legacy = LegacyHydrator::default();
    let mut observations = ObservationLog::default();
    loop {
        let rows = tx.query(
            r#"SELECT session_id, sequence, "eventId", agent_run_id, "createdAtMs", payload::text
                FROM public.app_core_sessionevent
                WHERE payload->>'type' IN ('model_request_started','compaction')
                AND ($1::text IS NULL OR (session_id, sequence) > ($1, $2))
                ORDER BY session_id, sequence LIMIT 16"#,
            &[&after_session, &after_sequence],
        ).map_err(|error| format!("read historical observation records failed: {error}"))?;
        if rows.is_empty() {
            return Ok(());
        }
        for row in rows {
            let session: String = row.get(0);
            let sequence: i32 = row.get(1);
            let id: String = row.get(2);
            let run: String = row.get(3);
            let created_at_ms: i64 = row.get(4);
            let mut wire: Value = serde_json::from_str(&row.get::<_, String>(5))
                .map_err(|error| format!("decode historical observation record failed: {error}"))?;
            if after_session.as_ref() != Some(&session) {
                legacy = LegacyHydrator::default();
                observations = ObservationLog::default();
            }
            after_session = Some(session.clone());
            after_sequence = sequence;
            super::super::session_payload::decode(&mut wire)?;
            legacy.hydrate_record(tx, &mut wire)?;
            let record = parse_wire_record(&wire).map_err(|error| error.to_string())?;
            if record.event.session_id != session
                || record.event.event_id != id
                || record.event.agent_run_id.as_deref() != Some(&run)
                || record.event.created_at_ms != created_at_ms
                || i32::try_from(record.sequence).ok() != Some(sequence)
            {
                return Err("historical observation record binding mismatch".into());
            }
            observations.encode(&mut wire, record.sequence)?;
            if record.event.event_type
                == centaeris_core::session::SessionRecordType::ModelRequestStarted
            {
                let stored = super::super::session_payload::encode(&wire)?.to_string();
                let updated = tx
                    .execute(
                        r#"UPDATE public.app_core_sessionevent SET payload=$2::text::jsonb
                       WHERE "eventId"=$1"#,
                        &[&id, &stored],
                    )
                    .map_err(|error| {
                        format!("write upgraded observation record failed: {error}")
                    })?;
                if updated != 1 {
                    return Err("historical observation record disappeared during upgrade".into());
                }
            }
        }
    }
}

fn validate_legacy_dispatch_digest(wire: &Value, expected: Option<&str>) -> Result<(), String> {
    let Some(expected) = expected else {
        return Ok(());
    };
    let mut messages = Value::Array(
        wire["payload"]["observations"]
            .as_array()
            .ok_or("historical model observations are missing")?
            .iter()
            .filter(|observation| {
                matches!(
                    observation["kind"].as_str(),
                    Some("message" | "compaction_prompt")
                )
            })
            .map(|observation| observation["message"].clone())
            .collect(),
    );
    messages.sort_all_objects();
    let message_json = serde_json::to_string(&messages).map_err(|error| error.to_string())?;
    if sha256_json(b"workspace.model_dispatch_messages.v1\0", &message_json) != expected {
        return Err("historical model observation dispatch digest mismatch".into());
    }
    Ok(())
}

#[cfg(test)]
const LEGACY_DDL: &str = r#"
CREATE TABLE runtime.model_observation_contents(session_id text NOT NULL, content_digest text NOT NULL CHECK(content_digest ~ '^sha256:[0-9a-f]{64}$'), kind text NOT NULL CHECK(kind IN('system_prompt','message','input_image','tool_catalog','compaction_prompt','input_uptake','required_completion_delivery')), content_json text NOT NULL, content_bytes bigint NOT NULL CHECK(content_bytes >= 0), first_seen_at_ms bigint NOT NULL, PRIMARY KEY(session_id, content_digest));
CREATE TABLE runtime.model_observation_manifests(session_id text NOT NULL, manifest_digest text NOT NULL CHECK(manifest_digest ~ '^sha256:[0-9a-f]{64}$'), parent_digest text CHECK(parent_digest ~ '^sha256:[0-9a-f]{64}$'), manifest_json text NOT NULL, manifest_bytes bigint NOT NULL CHECK(manifest_bytes >= 0), first_seen_at_ms bigint NOT NULL, PRIMARY KEY(session_id, manifest_digest));
"#;

#[cfg(test)]
pub(in crate::postgres_store) mod fixtures {
    use super::*;
    struct LegacyFixtureContent {
        digest: String,
        kind: String,
        content_json: String,
        content_bytes: i64,
        first_seen_at_ms: i64,
    }

    struct LegacyFixtureManifest {
        digest: String,
        parent_digest: Option<String>,
        manifest_json: String,
        manifest_bytes: i64,
        first_seen_at_ms: i64,
    }

    pub(in crate::postgres_store) fn restore_source(
        tx: &mut impl GenericClient,
    ) -> Result<(), String> {
        tx.batch_execute(LEGACY_DDL)
            .map_err(|error| error.to_string())?;
        tx.batch_execute(super::super::session_source::LEGACY_DDL)
            .map_err(|error| error.to_string())?;
        let has_models: bool = tx.query_one(
            "SELECT CASE WHEN to_regclass('public.app_core_sessionevent') IS NULL THEN false ELSE true END",
            &[],
        ).map_err(|error| error.to_string())?.get(0);
        if !has_models {
            return Ok(());
        }
        let has_models: bool = tx.query_one(
            "SELECT EXISTS(SELECT 1 FROM public.app_core_sessionevent WHERE payload->>'type'='model_request_started')",
            &[],
        ).map_err(|error| error.to_string())?.get(0);
        if !has_models {
            return Ok(());
        }
        let rows = tx.query(
            r#"SELECT "eventId", session_id, payload::text, "createdAtMs"
            FROM public.app_core_sessionevent
            WHERE payload->>'type' IN ('model_request_started','compaction') ORDER BY session_id, sequence"#,
            &[],
        ).map_err(|error| error.to_string())?;
        let mut ordered = ObservationLog::default();
        let mut session = None;
        let mut parent = None;
        let mut references = Vec::new();
        for row in rows {
            let id: String = row.get(0);
            let owner: String = row.get(1);
            let mut wire: Value = serde_json::from_str(&row.get::<_, String>(2))
                .map_err(|error| error.to_string())?;
            super::super::super::session_payload::decode(&mut wire)?;
            if session.as_ref() != Some(&owner) {
                session = Some(owner.clone());
                ordered = ObservationLog::default();
                parent = None;
                references.clear();
            }
            let sequence = wire["sequence"]
                .as_u64()
                .ok_or("fixture sequence invalid")?;
            ordered.decode(&mut wire, sequence)?;
            if wire["type"] != "model_request_started" {
                continue;
            }
            let (contents, manifest, expanded) =
                compact_model_request_wire(&mut wire, row.get(3), parent, &references)?;
            for content in contents {
                tx.execute(
                    "INSERT INTO runtime.model_observation_contents VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING",
                    &[&owner,&content.digest,&content.kind,&content.content_json,&content.content_bytes,&content.first_seen_at_ms],
                ).map_err(|error| error.to_string())?;
            }
            tx.execute(
                "INSERT INTO runtime.model_observation_manifests VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING",
                &[&owner,&manifest.digest,&manifest.parent_digest,&manifest.manifest_json,&manifest.manifest_bytes,&manifest.first_seen_at_ms],
            ).map_err(|error| error.to_string())?;
            parent = Some(manifest.digest);
            references = expanded;
            let stored = super::super::super::session_payload::encode(&wire)?.to_string();
            tx.execute(
                r#"UPDATE public.app_core_sessionevent SET payload=$2::text::jsonb WHERE "eventId"=$1"#,
                &[&id, &stored],
            ).map_err(|error| error.to_string())?;
        }
        Ok(())
    }
    fn compact_model_observation(
        observation: &serde_json::Value,
        first_seen_at_ms: i64,
    ) -> Result<(LegacyFixtureContent, ModelObservationReference), String> {
        let kind = observation
            .get("kind")
            .and_then(serde_json::Value::as_str)
            .filter(|value| !value.trim().is_empty())
            .ok_or_else(|| "model observation storage kind is required".to_string())?
            .to_string();
        if !observation.is_object() {
            return Err("model observation storage payload is invalid".to_string());
        }
        let content_json = serde_json::to_string(observation)
            .map_err(|error| format!("encode model observation content failed: {error}"))?;
        let content_digest = sha256_json(MODEL_OBSERVATION_CONTENT_DIGEST_DOMAIN, &content_json);
        let content_bytes = i64::try_from(content_json.len())
            .map_err(|_| "model observation content size overflow".to_string())?;
        Ok((
            LegacyFixtureContent {
                digest: content_digest.clone(),
                kind: kind.clone(),
                content_json,
                content_bytes,
                first_seen_at_ms,
            },
            ModelObservationReference {
                kind,
                content_digest,
            },
        ))
    }

    fn compact_model_request_wire(
        wire: &mut serde_json::Value,
        first_seen_at_ms: i64,
        parent_digest: Option<String>,
        parent_references: &[ModelObservationReference],
    ) -> Result<
        (
            Vec<LegacyFixtureContent>,
            LegacyFixtureManifest,
            Vec<ModelObservationReference>,
        ),
        String,
    > {
        let observations = wire
            .pointer("/payload/observations")
            .and_then(serde_json::Value::as_array)
            .cloned()
            .ok_or_else(|| "model request storage observations are required".to_string())?;
        let mut contents = Vec::with_capacity(observations.len());
        let mut known_content_digests = parent_references
            .iter()
            .map(|reference| reference.content_digest.clone())
            .collect::<HashSet<_>>();
        let references = observations
            .iter()
            .map(|observation| {
                let (content, reference) =
                    compact_model_observation(observation, first_seen_at_ms)?;
                if known_content_digests.insert(content.digest.clone()) {
                    contents.push(content);
                }
                Ok(reference)
            })
            .collect::<Result<Vec<_>, String>>()?;
        let mut dispatch_messages = serde_json::Value::Array(
            observations
                .iter()
                .filter(|observation| {
                    matches!(
                        observation["kind"].as_str(),
                        Some("message" | "compaction_prompt")
                    )
                })
                .map(|observation| observation["message"].clone())
                .collect(),
        );
        dispatch_messages.sort_all_objects();
        let message_json = serde_json::to_string(&dispatch_messages)
            .map_err(|error| format!("encode model dispatch messages failed: {error}"))?;
        let dispatch_message_digest =
            sha256_json(b"workspace.model_dispatch_messages.v1\0", &message_json);
        let manifest = build_model_observation_manifest(
            parent_digest,
            parent_references,
            &references,
            &dispatch_message_digest,
            first_seen_at_ms,
        )?;
        let payload = wire
            .get_mut("payload")
            .and_then(serde_json::Value::as_object_mut)
            .ok_or_else(|| "model request storage payload is invalid".to_string())?;
        payload.insert(
            "observations".to_string(),
            serde_json::json!({"manifestDigest": manifest.digest}),
        );
        Ok((contents, manifest, references))
    }

    fn build_model_observation_manifest(
        parent_digest: Option<String>,
        parent: &[ModelObservationReference],
        references: &[ModelObservationReference],
        dispatch_message_digest: &str,
        first_seen_at_ms: i64,
    ) -> Result<LegacyFixtureManifest, String> {
        let changes = references
            .iter()
            .enumerate()
            .filter(|(index, reference)| parent.get(*index) != Some(*reference))
            .map(|(index, reference)| ModelObservationChange {
                index,
                reference: reference.clone(),
            })
            .collect::<Vec<_>>();
        let manifest_json = serde_json::to_string(&serde_json::json!({
            "parentDigest": parent_digest,
            "observationCount": references.len(),
            "dispatchMessageDigest": dispatch_message_digest,
            "changes": changes.iter().map(|change| serde_json::json!({
                "index": change.index,
                "kind": change.reference.kind,
                "contentDigest": change.reference.content_digest,
            })).collect::<Vec<_>>(),
        }))
        .map_err(|error| format!("encode model observation manifest failed: {error}"))?;
        Ok(LegacyFixtureManifest {
            digest: sha256_json(
                MODEL_OBSERVATION_MANIFEST_DIGEST_DOMAIN,
                manifest_json.as_str(),
            ),
            parent_digest,
            manifest_bytes: i64::try_from(manifest_json.len())
                .map_err(|_| "model observation manifest size overflow".to_string())?,
            manifest_json,
            first_seen_at_ms,
        })
    }
}
