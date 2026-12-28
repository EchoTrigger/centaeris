//! A dispatch and its receipt share the trusted owner and the same attempt ID.
//! Neither the request payload nor the credentials enter the receipt.
use super::{
    AttemptOutcome, AttemptStatus, Authority, ModelClientError, ModelClientErrorKind,
    ModelClientRequest, ModelDelivery, SubagentDispatch,
};
use centaeris_core::model::ModelDispatchWitness;
use futures::future::BoxFuture;
use ring::rand::{SecureRandom, SystemRandom};
use sha2::{Digest, Sha256};
use std::sync::Arc;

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
    pub(super) has_request_id: bool,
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
        let has_request_id = receipt.as_ref().is_some_and(|id| !id.is_empty());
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
            has_request_id,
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
            let dispatch = dispatch.clone();
            let reservation = tokio::task::spawn_blocking(move || {
                authority.reserve(&dispatch, fingerprint, child.as_ref())?;
                Ok::<_, String>(Unclaimed(Some((authority, dispatch))))
            })
            .await
            .map_err(|_| "native_model_authority_unavailable")??;
            reservation.claim();
            Ok(())
        })
    }

    fn record(&self, dispatch: &Dispatch, outcome: &AttemptOutcome) -> Result<(), &'static str> {
        self.settle(dispatch, outcome)
    }
}

// A cancellation while the blocking admission is queued can outlive the caller.
// Only an unclaimed admission is known never to have reached the HTTP transport.
struct Unclaimed(Option<(Authority, Dispatch)>);

impl Unclaimed {
    fn claim(mut self) {
        self.0.take();
    }
}

impl Drop for Unclaimed {
    fn drop(&mut self) {
        if let Some((authority, dispatch)) = self.0.take() {
            let _delivery = deliver(
                Arc::new(authority),
                dispatch,
                AttemptOutcome {
                    status: AttemptStatus::NotSent,
                    error: "provider_cancelled_before_dispatch",
                    usage: Default::default(),
                },
            );
        }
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
pub(super) mod tests;
