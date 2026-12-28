//! A dispatch and its receipt share the trusted owner and the same attempt ID.
//! Neither the request payload nor the credentials enter the receipt.
use super::{
    AttemptOutcome, Authority, ModelClientError, ModelClientErrorKind, ModelClientRequest,
    ModelDelivery, SubagentDispatch,
};
use centaeris_core::model::ModelDispatchWitness;
use futures::future::BoxFuture;
use ring::rand::{SecureRandom, SystemRandom};
use sha2::{Digest, Sha256};
use std::{
    collections::{hash_map::Entry as MapEntry, HashMap},
    sync::{Arc, Mutex, OnceLock},
    time::SystemTime,
};

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct Owner {
    pub organization_id: String,
    pub workspace_id: String,
    pub user_id: String,
    pub agent_run_id: String,
    pub model_config_ref: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Dispatch {
    pub(super) id: String,
    pub(super) owner: Arc<Owner>,
    pub(super) estimated_tokens: u64,
    pub(super) admitted_at: Arc<OnceLock<SystemTime>>,
}

impl Dispatch {
    pub(super) fn new(
        owner: Arc<Owner>,
        request: &ModelClientRequest,
        witness: Option<&ModelDispatchWitness>,
        child: Option<&SubagentDispatch>,
        ordinal: u32,
    ) -> Result<Self, ModelClientError> {
        let receipt = witness.and_then(ModelDispatchWitness::request_id);
        let logical_id = match receipt {
            Some(id) if !id.is_empty() => id,
            _ => {
                // A call without a durable witness can only be retried by its live owner.
                let mut nonce = [0u8; 16];
                SystemRandom::new().fill(&mut nonce).map_err(|_| {
                    let mut error = ModelClientError::new(
                        ModelClientErrorKind::ProviderUnavailable,
                        "native_model_dispatch_id_unavailable",
                        false,
                    );
                    error.delivery = ModelDelivery::NotSent;
                    error
                })?;
                format!("local-{:032x}", u128::from_be_bytes(nonce))
            }
        };
        Ok(Self {
            id: attempt_id(
                &owner,
                child,
                witness.map(|w| w.purpose().as_str()),
                &logical_id,
                ordinal,
            ),
            owner,
            admitted_at: Arc::default(),
            estimated_tokens: u64::from(request.context_token_estimate)
                + u64::from(request.prepared_prompt.max_output_tokens),
        })
    }
}

fn attempt_id(
    owner: &Owner,
    child: Option<&SubagentDispatch>,
    purpose: Option<&str>,
    receipt: &str,
    ordinal: u32,
) -> String {
    let key = serde_json::to_vec(&(
        &owner.organization_id,
        &owner.workspace_id,
        &owner.user_id,
        &owner.agent_run_id,
        child.map(|c| c.job_id.as_str()),
        purpose,
        receipt,
        ordinal,
    ))
    .expect("dispatch identity is a tuple of strings and integers");
    let digest = format!("{:x}", Sha256::digest(key));
    format!("model_run_{}", &digest[..32])
}

pub(super) trait AttemptHost: Send + Sync {
    fn admit<'a>(
        &'a self,
        dispatch: &'a Dispatch,
        fingerprint: [u8; 32],
        child: Option<&'a SubagentDispatch>,
    ) -> BoxFuture<'a, Result<(), String>>;
    fn record(&self, dispatch: &Dispatch, outcome: &AttemptOutcome) -> Result<(), &'static str>;
}

// Scoped to the live grant. No cross-process reservation or quota is implied.
#[derive(Default)]
pub(super) struct Admitted(Mutex<HashMap<String, [u8; 32]>>);
impl Admitted {
    pub(super) fn insert(&self, dispatch: &Dispatch, fingerprint: [u8; 32]) -> Result<(), String> {
        let mut seen = self
            .0
            .lock()
            .map_err(|_| "native_model_authority_unavailable")?;
        match seen.entry(dispatch.id.clone()) {
            MapEntry::Vacant(slot) => {
                slot.insert(fingerprint);
                Ok(())
            }
            MapEntry::Occupied(slot) if slot.get() == &fingerprint => {
                Err("native_model_dispatch_duplicate".into())
            }
            MapEntry::Occupied(_) => Err("native_model_dispatch_conflict".into()),
        }
    }
}

impl AttemptHost for Authority {
    fn admit<'a>(
        &'a self,
        dispatch: &'a Dispatch,
        fingerprint: [u8; 32],
        child: Option<&'a SubagentDispatch>,
    ) -> BoxFuture<'a, Result<(), String>> {
        Box::pin(async move {
            let authority = self.clone();
            let child = child.cloned();
            let admitted_at = tokio::task::spawn_blocking(move || authority.verify(child.as_ref()))
                .await
                .map_err(|_| "native_model_authority_unavailable")??;
            self.admitted.insert(dispatch, fingerprint)?;
            dispatch
                .admitted_at
                .set(admitted_at)
                .map_err(|_| "native_model_dispatch_duplicate".into())
        })
    }

    fn record(&self, dispatch: &Dispatch, outcome: &AttemptOutcome) -> Result<(), &'static str> {
        if outcome.not_sent && !outcome.usage.has_values() {
            return Ok(());
        }
        self.write_log(dispatch, outcome)
    }
}

pub(super) const RECEIPT_CONFLICT: &str = "native_model_receipt_conflict";

pub(super) fn deliver(
    host: Arc<dyn AttemptHost>,
    dispatch: Dispatch,
    outcome: AttemptOutcome,
) -> tokio::task::JoinHandle<()> {
    tokio::task::spawn_blocking(move || {
        // Only replay the receipt. The caller may already have received the model result.
        let result = match host.record(&dispatch, &outcome) {
            Err("native_model_log_unavailable") => host.record(&dispatch, &outcome),
            result => result,
        };
        if let Err(reason) = result {
            eprintln!("Native model receipt rejected; transitionReason={reason}");
        }
    })
}

#[cfg(test)]
mod tests;
