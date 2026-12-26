use super::{GrantFailure, Pending};
use crate::postgres_store::PostgresRuntimeStore;
use centaeris_model_catalog::{model_catalog, DecisionApi, DecisionModelDefinition};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::sync::LazyLock;

static SQL: LazyLock<String> = LazyLock::new(|| {
    include_str!("../../../../api/app_core/material_rerank_authority.sql").replace(
        "/* model_execution_authority */",
        include_str!("../../../../api/app_core/model_execution_authority.sql"),
    )
});
const PROBE: &str = include_str!("../../../../api/app_core/model_adapter/material_probe.json");

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct Authority {
    kind: String,
    workspace_id: String,
    membership_id: String,
    #[serde(deserialize_with = "Option::deserialize")]
    agent_run_id: Option<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    authorization_digest: Option<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    lease_owner: Option<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    subagent_job_id: Option<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    subagent_lease_owner: Option<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    material_call_ref: Option<String>,
    revision: i64,
    provider_id: String,
    #[serde(deserialize_with = "Option::deserialize")]
    credential_id: Option<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    credential_version: Option<i32>,
    #[serde(deserialize_with = "Option::deserialize")]
    credential_template_id: Option<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    credential_api_base: Option<String>,
}

impl Authority {
    pub(super) fn bind(
        &self,
        pending: &Pending,
    ) -> Result<&'static DecisionModelDefinition, GrantFailure> {
        if self.workspace_id.trim().is_empty() || self.membership_id.trim().is_empty() {
            return Err(GrantFailure::Denied);
        }
        let execution = [
            self.agent_run_id.as_deref(),
            self.authorization_digest.as_deref(),
            self.lease_owner.as_deref(),
            self.material_call_ref.as_deref(),
        ];
        let child = [
            self.subagent_job_id.as_deref(),
            self.subagent_lease_owner.as_deref(),
        ];
        let present = |value: &Option<&str>| value.is_some_and(|id| !id.trim().is_empty());
        match self.kind.as_str() {
            "run"
                if self.revision > 0
                    && execution.iter().all(present)
                    && (child.iter().all(Option::is_none) || child.iter().all(present)) => {}
            "probe"
                if self.revision >= 0
                    && execution.iter().chain(&child).all(Option::is_none)
                    && probe_body(&pending.request.model)? == pending.batch.body => {}
            _ => return Err(GrantFailure::Denied),
        }

        let catalog = model_catalog();
        let route = catalog
            .decision_models
            .iter()
            .find(|route| {
                route.api == DecisionApi::SystemOne
                    && route.provider_id == self.provider_id
                    && route.endpoint == pending.batch.endpoint
                    && route.model == pending.request.model
            })
            .ok_or(GrantFailure::Denied)?;
        match (
            &self.credential_id,
            self.credential_version,
            &self.credential_template_id,
            &self.credential_api_base,
        ) {
            (None, None, None, None) => Ok(route),
            (Some(id), Some(1..), Some(template), Some(base))
                if !id.trim().is_empty()
                    && catalog.providers.iter().any(|provider| {
                        provider.provider_id == route.provider_id
                            && &provider.catalog_id == template
                            && &provider.api_base == base
                    }) =>
            {
                Ok(route)
            }
            _ => Err(GrantFailure::Denied),
        }
    }

    pub(super) fn current(
        &self,
        store: &PostgresRuntimeStore,
        route: &DecisionModelDefinition,
    ) -> Result<bool, String> {
        store.with_execution_control_client(|client| {
            client
                .query_one(
                    SQL.as_str(),
                    &[
                        &self.kind,
                        &self.workspace_id,
                        &self.membership_id,
                        &self.agent_run_id,
                        &self.revision,
                        &route.provider_id,
                        &route.endpoint,
                        &route.model,
                        &self.credential_id,
                        &self.credential_version,
                        &self.credential_template_id,
                        &self.credential_api_base,
                        &self.authorization_digest,
                        &self.lease_owner,
                        &self.subagent_job_id,
                        &self.subagent_lease_owner,
                        &self.material_call_ref,
                    ],
                )
                .and_then(|row| row.try_get(0))
                .map_err(|_| "material_rerank_unavailable".to_string())
        })
    }
}

// Probe authority is independent of the material audience. Match every byte
// including instructions and criteria, since the original body goes upstream.
pub(super) fn probe_body(model: &str) -> Result<String, GrantFailure> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Sample {
        query: String,
        passages: [String; 2],
        purpose: String,
        criteria: Criteria,
    }
    #[derive(Deserialize, Serialize)]
    #[serde(deny_unknown_fields)]
    struct Criteria {
        r#true: String,
        r#false: String,
    }
    #[derive(Serialize)]
    struct State {
        query: String,
        candidates: Vec<Value>,
    }
    #[derive(Serialize)]
    struct Question<'a> {
        r#type: &'static str,
        instructions: Value,
        criteria: &'a Criteria,
    }
    #[derive(Serialize)]
    struct Body<'a> {
        model: &'a str,
        state: String,
        questions: BTreeMap<String, Question<'a>>,
    }

    let sample: Sample = serde_json::from_str(PROBE).map_err(|_| GrantFailure::Denied)?;
    let mut candidates = Vec::new();
    let mut questions = BTreeMap::new();
    for (index, text) in sample.passages.iter().enumerate() {
        let id = format!("c{index}");
        candidates.push(json!({"ref": id, "text": text}));
        questions.insert(
            id.clone(),
            Question {
                r#type: "noul",
                instructions: json!({"candidateRef": id, "purpose": sample.purpose}),
                criteria: &sample.criteria,
            },
        );
    }
    let state = serde_json::to_string(&State {
        query: sample.query,
        candidates,
    })
    .map_err(|_| GrantFailure::Denied)?;
    serde_json::to_string(&Body {
        model,
        state,
        questions,
    })
    .map_err(|_| GrantFailure::Denied)
}
