use super::*;
use centaeris_model_gateway::{JsonHttpFuture, JsonHttpRequest, JsonHttpResponse};
use serde_json::{json, Value};

// Python AESGCM fixtures with a synthetic signing key. The last three use
// cleartext HTTP, omit catalogId, and add an unexpected field respectively.
const VALID: &[u8] = br#"{"schema":"workspace.model_discovery.sealed.v1","nonce":"AAECAwQFBgcICQoL","ciphertext":"lmIdqJxUDKhVNZV9mUTH7leJDFmHlMwAlUv6qJ8kXmrYbWRBBIz8NVtFOo4NktzKLICKxaoOimlc6PCy3lP__7AEyaF_I314Y6nusho5tCVZDBsSMf3AULcaDBJMIaMhz1QUsxV0rpT8-fXShrD08HDPh2n95y3YskAIAG_A-hm9RjWWNuvEY2mq9DDE_s2SI7lbPSw"}"#;
const KEY: &[u8] = b"fixture-key";
const ISSUED: i64 = 2_000_000_000;

#[test]
fn only_fresh_named_connections_for_this_operation_are_accepted() {
    assert!(connection(VALID, KEY, ISSUED).is_some());
    assert!(connection(VALID, KEY, ISSUED - 6).is_none());
    assert!(connection(VALID, KEY, ISSUED + 21).is_none());
    assert!(connection(VALID, b"other", ISSUED).is_none());
    for body in [
        br#"{"schema":"workspace.model_discovery.sealed.v1","nonce":"AQIDBAUGBwgJCgsM","ciphertext":"5_6iHIBamusK0R9mLOHcH0wrDiojHOyTAiuy69taMx8JzCgacpZ4Ho-IwlL392tmr1d7roaufKVh97ajRWv8OLlPRsUxNtqF9EMlu_CbFywAuAXymk6RK5N_LLBZCAA7LGD8ELkwNG7B5DToGVyNXewpAcXqACshvzn3r-F8-0lmuLUCrx5GB6zoX-n0SP7MuaxK6g"}"#.as_slice(),
        br#"{"schema":"workspace.model_discovery.sealed.v1","nonce":"AgMEBQYHCAkKCwwN","ciphertext":"TAIQMros8iRsvU5dpdIjyRaTLqUWTpA2TFYuvCdNZqbzTjWcysUpmui17kLpNei2lElvxGDDFOfAPhP1HNWY_uDVPxRlJBOF9BgMiirGUBZx0imQvN48ja4bN19ZzEi5sWNt_lIqsQRgrp4g6nHKE7QejbeJemILO4C315u-xWG1C8Fu"}"#.as_slice(),
        br#"{"schema":"workspace.model_discovery.sealed.v1","nonce":"AwQFBgcICQoLDA0O","ciphertext":"1Cjuszi4kA01uLNYwHB0egtI0dppLdL1PqjwQ1kXLfg-fkqp7X4OAmhrGxOuUAyElqhyJ92S6j-iuzqxEBQfehiShus5cleUUdTNG176htaoWVLoGDBSYNoGiFcGf_V6gWfs_WMAoM-STJtcg83DYANXMw8FYMY8VfwjG638siNW9sp6-unAUD7eaod2fwr5cpke7obEUF_lRE8oguehG_kG"}"#.as_slice(),
        br#"["schema","nonce","ciphertext"]"#.as_slice(),
        br#"{"schema":"workspace.model_discovery.sealed.v1","nonce":"AA","ciphertext":"AA","other":true}"#.as_slice(),
    ] {
        assert!(connection(body, KEY, ISSUED).is_none());
    }
    let mut changed: Value = serde_json::from_slice(VALID).unwrap();
    changed["schema"] = json!("workspace.native_model_grant.sealed.v1");
    assert!(connection(&serde_json::to_vec(&changed).unwrap(), KEY, ISSUED).is_none());
}

struct Upstream(u16);

impl JsonHttpTransport for Upstream {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        assert_eq!(request.method, "GET");
        assert_eq!(request.url, "https://api.example.test/v1/models");
        assert_eq!(request.headers["authorization"], "Bearer synthetic-secret");
        Box::pin(async {
            Ok(JsonHttpResponse {
                status_code: self.0,
                headers: Default::default(),
                timings: None,
                body_json: if self.0 == 200 {
                    json!({"data":[{"id":"org/Example","context_window":131072}]}).to_string()
                } else {
                    "upstream failure with synthetic-secret".to_owned()
                },
            })
        })
    }
}

#[tokio::test]
async fn lists_without_generating_and_returns_only_the_public_contract() {
    for (upstream, expected, result) in [
        (
            200,
            200,
            json!({
                "schema":"runtime.model_discovery.result.v1",
                "models":[{"model":"org/Example","displayName":"org/Example",
                    "contextTokens":131072,"maxOutputTokens":null,
                    "thinkingMode":null,"thinkingModes":[],"supportsVision":false}],
            }),
        ),
        (401, 502, json!({"error":"model_discovery_unauthorized"})),
        (503, 502, json!({"error":"model_discovery_unavailable"})),
    ] {
        let route = connection(VALID, KEY, ISSUED).unwrap();
        let response = preview(&Upstream(upstream), route).await;
        assert_eq!(response.status().as_u16(), expected);
        let body = axum::body::to_bytes(response.into_body(), 2048)
            .await
            .unwrap();
        assert_eq!(serde_json::from_slice::<Value>(&body).unwrap(), result);
    }
}
