//! Provider protocol execution for a single model attempt.
//!
//! Callers own authorization, credentials, the network client and any decision
//! to retry. This crate consumes already prepared input.

use std::collections::HashMap;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

mod attempt;
pub mod discovery;
mod protocol_adapters;
mod request;
mod transport;
pub mod typed;

pub use attempt::*;
pub use centaeris_model_catalog::{ModelApi, ModelProviderKind};
pub use protocol_adapters::{encode, generate, validate_provider_tool_call_arguments};
pub use request::*;
use transport::{
    execute_json_model_response_once, execute_sse_once, preparation_failure, SseAttemptProgress,
};
pub use transport::{
    EncodedJsonBody, JsonHttpFuture, JsonHttpRequest, JsonHttpResponse, JsonHttpTransport,
    TransportError,
};

/// Comment frames in a provider's event stream signal progress without output.
pub const MODEL_PROVIDER_WAITING_STREAM_EVENT_TYPE: &str = "provider_waiting";
