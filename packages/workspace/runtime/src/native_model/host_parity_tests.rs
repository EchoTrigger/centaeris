//! Exercise the real hosted API client and fenced HTTP path with a local authority.
#[path = "../../../../model-client/tests/support/host_parity.rs"]
mod host_parity;

use super::admission::tests::Admitted;
use super::*;
use crate::api_model_client::{ApiModelClient, ApiModelClientConfig};
use centaeris_core::model::ModelSessionConfigStore;
use host_parity::Case;
use serde_json::json;

const KEY: &str = "synthetic-hosted-parity-key";
const SESSION: &str = "probe-session";

#[derive(Default)]
struct Control {
    admitted: Admitted,
    receipts: Mutex<Vec<(Dispatch, AttemptOutcome)>>,
}

impl AttemptHost for Control {
    fn admit<'a>(
        &'a self,
        dispatch: &'a Dispatch,
        fingerprint: [u8; 32],
        child: Option<&'a SubagentDispatch>,
    ) -> futures::future::BoxFuture<'a, Result<(), String>> {
        assert!(child.is_none());
        assert_eq!(dispatch.owner.user_id, "fixture-member");
        Box::pin(async move { self.admitted.insert(dispatch, fingerprint) })
    }
    fn record(&self, dispatch: &Dispatch, outcome: &AttemptOutcome) -> Result<(), &'static str> {
        self.receipts
            .lock()
            .unwrap()
            .push((dispatch.clone(), outcome.clone()));
        Ok(())
    }
}

fn client(api: &str, base: &str, host: Arc<Control>) -> ApiModelClient {
    let grant: Grant = serde_json::from_value(json!({
        "api":api,"sessionId":SESSION,"providerTemplate":null,
        "schema":GRANT_SCHEMA,"authorityDigest":"fixture-digest","apiBase":base,
        "model":"fixture-model","maxOutputTokens":4096,"thinkingMode":"high",
        "providerTimeoutMs":5000,"bearerToken":KEY,
    }))
    .unwrap();
    let (registry, config) = grant.model_session("fixture-hosted").unwrap();
    let native = NativeModelClient(Arc::new(NativeRun {
        registry: Arc::new(registry),
        config,
        http: reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .no_proxy()
            .build()
            .unwrap(),
        api: grant.api,
        conversation_provider: conversation_provider(grant.provider_template.as_deref()),
        session_id: grant.session_id,
        bearer: format!("Bearer {}", grant.bearer_token),
        url: format!("{base}/{}", grant.api.path()),
        owner: Arc::new(Owner {
            organization_id: "fixture-org".into(),
            workspace_id: "fixture-workspace".into(),
            user_id: "fixture-member".into(),
            agent_run_id: "probe-run".into(),
            model_config_ref: "probe-model".into(),
        }),
        host,
    }));
    ApiModelClient::new(ApiModelClientConfig {
        api_internal_url: base.into(),
        internal_api_token: "mock-internal".into(),
        agent_run_id: "probe-run".into(),
        model_config_ref: "probe-model".into(),
        authorization_ref: "probe-auth".into(),
        authorization_digest: grant.authority_digest,
        thinking_mode: grant.thinking_mode,
        model_max_output_tokens: grant.max_output_tokens,
    })
    .with_native(Some(native))
}

#[tokio::test]
async fn main_client_records_each_provider_result_once() {
    for case in host_parity::cases() {
        let case = Case::start(case, KEY).await;
        let host = Arc::new(Control::default());
        let mut client = client(case.api, &case.base, host.clone());
        if case.is_turn() {
            client = client.with_shared_material_context(None, SESSION, "probe-lease");
        }
        let config = client.get_session_config(SESSION).unwrap().unwrap();
        let (success, usage) = case.check(&client, config, &client).await;
        let records = host.receipts.lock().unwrap();
        assert_eq!(records.len(), 1);
        let (dispatch, receipt) = &records[0];
        assert_eq!(dispatch.owner.agent_run_id, "probe-run");
        assert_eq!(
            receipt.status.label(),
            if success { "success" } else { "error" }
        );
        assert_eq!(receipt.usage, usage);
        assert!(!format!("{receipt:?}").contains(KEY));
    }
}
