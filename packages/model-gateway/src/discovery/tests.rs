use std::collections::VecDeque;
use std::sync::Mutex;

use serde_json::{json, Value};

use super::*;
use crate::{JsonHttpFuture, JsonHttpResponse};

const KEY: &str = "fake-discovery-secret";
const BASE: &str = "https://example.test/v1";

#[derive(Default)]
struct Server {
    replies: Mutex<VecDeque<JsonHttpResponse>>,
    requests: Mutex<Vec<JsonHttpRequest>>,
}

impl Server {
    fn reply(&self, status_code: u16, body: Value) {
        self.replies.lock().unwrap().push_back(JsonHttpResponse {
            status_code,
            body_json: body.to_string(),
            headers: HashMap::new(),
            timings: None,
        });
    }

    async fn custom(&self) -> Result<Vec<DiscoveredModel>, &'static str> {
        list_models(self, None, ModelApi::OpenAiCompletions, BASE, Some(KEY)).await
    }
}

impl JsonHttpTransport for Server {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        self.requests.lock().unwrap().push(request.clone());
        Box::pin(async {
            self.replies
                .lock()
                .unwrap()
                .pop_front()
                .ok_or_else(|| TransportError::Network(format!("upstream leaked {KEY}")))
        })
    }
}

#[tokio::test]
async fn responses_pages_use_only_an_encoded_cursor_and_return_distinct_raw_ids() {
    let server = Server::default();
    server.reply(
        200,
        json!({
            "data": [{"id":"Vendor/Model &X"}],
            "has_more":true, "last_id":"Vendor/Model &X", "next":"https://untrusted.test/"
        }),
    );
    server.reply(
        200,
        json!({
        "data":[{"id":"Vendor/Model &X"}, {"id":"vendor/model &x", "price": 7, "max_tokens": 8192}],
            "has_more":false
        }),
    );
    let models = list_models(
        &server,
        Some("openai"),
        ModelApi::OpenAiResponses,
        "https://api.openai.com/v1/",
        Some(KEY),
    )
    .await
    .unwrap();
    assert_eq!(models.len(), 2);
    assert_eq!(models[0].model, "Vendor/Model &X");
    let mut wire = serde_json::to_value(&models[1]).unwrap();
    assert_eq!(
        wire,
        json!({
            "model":"vendor/model &x", "displayName":"vendor/model &x", "contextTokens":null,
            "maxOutputTokens":null, "supportsVision":false, "thinkingMode":null, "thinkingModes":[]
        })
    );
    wire["display_name"] = json!("wrong");
    assert!(serde_json::from_value::<DiscoveredModel>(wire).is_err());
    let requests = server.requests.lock().unwrap();
    assert_eq!(requests[0].url, "https://api.openai.com/v1/models");
    assert_eq!(
        requests[1].url,
        "https://api.openai.com/v1/models?after=Vendor%2FModel+%26X"
    );
    for request in requests.iter() {
        assert_eq!(request.method, "GET");
        assert!(request.body_json.is_empty());
        assert_eq!(request.headers["authorization"], format!("Bearer {KEY}"));
        assert!(!format!("{request:?}").contains(KEY));
    }
}

#[tokio::test]
async fn anthropic_applies_the_version_once_and_never_guesses_a_combined_limit() {
    for base in ["https://example.test", BASE] {
        let server = Server::default();
        server.reply(
            200,
            json!({
                "data":[{"id":"a", "display_name":"A", "max_input_tokens":1000000,
                    "max_tokens":64000, "capabilities":{"image_input":{"supported":true},
                    "effort":{"supported":true,"high":{"supported":true}}}}],
                "has_more":true, "last_id":"a"
            }),
        );
        server.reply(200, json!({"data":[{"id":"old","lifecycle":"retired"}]}));
        let models = list_models(&server, None, ModelApi::AnthropicMessages, base, Some(KEY))
            .await
            .unwrap();
        assert_eq!(models.len(), 1);
        assert_eq!(models[0].display_name, "A");
        assert_eq!(models[0].context_tokens, None);
        assert_eq!(models[0].max_output_tokens, Some(64_000));
        assert_eq!(models[0].thinking_modes, ["high"]);
        assert!(models[0].supports_vision);
        let requests = server.requests.lock().unwrap();
        assert_eq!(requests[1].url, "https://example.test/v1/models?after_id=a");
        assert_eq!(requests[1].headers["x-api-key"], KEY);
        assert_eq!(requests[1].headers["anthropic-version"], "2023-06-01");
        assert!(!requests[1].headers.contains_key("authorization"));
    }
}

#[tokio::test]
async fn deepseek_accepts_new_capabilities_and_respects_reviewed_limits() {
    let server = Server::default();
    server.reply(
        200,
        json!({"data":[
            {"id":"ds/new", "name":"DS", "context_window":524288, "max_output_tokens":131072,
             "input_modalities":["text","image"], "output_modalities":["text"],
             "effort":{"supported_levels":["low","medium","high","future","max"],"default_level":"high"}},
            {"id":"deepseek-v4-pro", "input_modalities":["text","image"],
             "context_window":2000000, "max_output_tokens":64000},
            {"id":"deepseek-flash", "max_output_tokens":1500000}
        ]}),
    );
    let models = list_models(
        &server,
        Some("deepseek"),
        ModelApi::OpenAiCompletions,
        "https://api.deepseek.com",
        Some(KEY),
    )
    .await
    .unwrap();
    assert_eq!(
        server.requests.lock().unwrap()[0].url,
        "https://api.deepseek.com/models"
    );
    assert_eq!(models[0].display_name, "DS");
    assert_eq!(models[0].context_tokens, Some(524_288));
    assert_eq!(models[0].max_output_tokens, Some(131_072));
    assert!(models[0].supports_vision);
    assert_eq!(models[0].thinking_modes, ["low", "high", "max"]);
    assert_eq!(models[0].thinking_mode.as_deref(), Some("high"));
    assert_eq!(models[1].context_tokens, Some(1_000_000));
    assert_eq!(models[1].max_output_tokens, Some(64_000));
    assert!(!models[1].supports_vision);
    assert_eq!(models[2].context_tokens, Some(1_000_000));
    assert_eq!(models[2].max_output_tokens, Some(384_000));
}

#[tokio::test]
async fn effort_hints_must_be_encodable_on_the_selected_chat_route() {
    for (catalog, base, id, expected) in [
        (
            Some("zai_standard"),
            "https://api.z.ai/api/paas/v4",
            "glm-new",
            vec!["none", "high"],
        ),
        (
            Some("moonshot"),
            "https://api.moonshot.ai/v1",
            "k3",
            vec!["high"],
        ),
        (
            Some("moonshot"),
            "https://api.moonshot.ai/v1",
            "kimi-for-coding-highspeed",
            vec![],
        ),
        (None, BASE, "k3", vec!["none", "medium", "high", "xhigh"]),
    ] {
        let server = Server::default();
        server.reply(
            200,
            json!({"data":[{"id":id, "effort":{
                "supported_levels":["none","medium","high","xhigh","high"],
                "default_level":"medium"
            }}]}),
        );
        let models = list_models(&server, catalog, ModelApi::OpenAiCompletions, base, None)
            .await
            .unwrap();
        assert_eq!(models[0].thinking_modes, expected);
        assert_eq!(
            models[0].thinking_mode.as_deref(),
            expected.contains(&"medium").then_some("medium")
        );
    }
}

#[tokio::test]
async fn reviewed_capabilities_are_bound_to_one_catalog_route_and_exact_id() {
    for (catalog, base, limit) in [
        (
            Some("zai_coding_cn"),
            "https://open.bigmodel.cn/api/coding/paas/v4",
            Some(512_000),
        ),
        (
            Some("zai_standard"),
            "https://api.z.ai/api/paas/v4",
            Some(1_000_000),
        ),
        (None, "https://api.z.ai/api/paas/v4", None),
    ] {
        let server = Server::default();
        server.reply(
            200,
            json!({"data":[{"id":"glm-5.4"},{"id":"GLM-5.4"},{"id":"glm-5.4-beta"}]}),
        );
        let models = list_models(
            &server,
            catalog,
            ModelApi::OpenAiCompletions,
            base,
            Some(KEY),
        )
        .await
        .unwrap();
        assert_eq!(models[0].context_tokens, limit);
        assert_eq!(models[0].supports_vision, limit.is_some());
        assert_eq!(models[1].context_tokens, None);
        assert_eq!(models[2].context_tokens, None);
    }
}

#[tokio::test]
async fn empty_lists_are_successful_and_non_chat_models_are_not_offered() {
    let server = Server::default();
    server.reply(200, json!({"data":[]}));
    assert!(server.custom().await.unwrap().is_empty());
    server.reply(
        200,
        json!({"data":[
            {"id":"jev-1.14"}, {"id":"typesafe/jev-1.14.0"},
            {"id":"a", "type":"rerank"}, {"id":"b", "object":"embedding"},
            {"id":"text-embedding-3-small"}, {"id":"gpt-image-1"},
            {"id":"c","capabilities":{"completion_chat":false}},
            {"id":"e","input_modalities":["audio"],"output_modalities":["text"]},
            {"id":"d","output_modalities":["audio"]}
        ]}),
    );
    assert!(server.custom().await.unwrap().is_empty());
}

#[tokio::test]
async fn invalid_routes_and_keys_never_dispatch() {
    let server = Server::default();
    for (catalog, base, key) in [
        (Some("deepseek"), BASE, KEY),
        (Some("openai"), "https://api.openai.com/v1", KEY),
        (Some("unknown"), BASE, KEY),
        (None, "https://user:pass@example.test", KEY),
        (None, "https://example.test?key=hidden", KEY),
        (None, "https://example.test#bad", KEY),
        (None, "https://example.test:0", KEY),
        (None, "file:///tmp", KEY),
        (None, BASE, "bad\r\nheader"),
    ] {
        assert_eq!(
            list_models(
                &server,
                catalog,
                ModelApi::OpenAiCompletions,
                base,
                Some(key)
            )
            .await,
            Err(INVALID_PROVIDER)
        );
    }
    assert!(server.requests.lock().unwrap().is_empty());
}

#[tokio::test]
async fn repeated_ids_must_agree_on_chat_eligibility_in_either_page_order() {
    let active = json!({"id":"x"});
    for excluded in [
        json!({"id":"x", "lifecycle":"retired"}),
        json!({"id":"x", "capabilities":{"completion_chat":false}}),
    ] {
        for (first, second) in [(&active, &excluded), (&excluded, &active)] {
            let server = Server::default();
            server.reply(200, json!({"data":[first],"has_more":true,"last_id":"x"}));
            server.reply(200, json!({"data":[second]}));
            assert_eq!(server.custom().await, Err(INVALID_RESPONSE));
        }
        let server = Server::default();
        server.reply(
            200,
            json!({"data":[excluded],"has_more":true,"last_id":"x"}),
        );
        server.reply(200, json!({"data":[excluded,{"id":"y"}]}));
        let models = server.custom().await.unwrap();
        assert_eq!(models.len(), 1);
        assert_eq!(models[0].model, "y");
    }
}

#[tokio::test]
async fn errors_do_not_expose_private_data_or_return_any_partial_candidates() {
    let page = json!({"data":[{"id":"first"}],"has_more":true,"last_id":"first"});
    for (status, code) in [
        (401, UNAUTHORIZED),
        (403, UNAUTHORIZED),
        (404, UNSUPPORTED),
        (429, UNAVAILABLE),
        (503, UNAVAILABLE),
        (307, UNAVAILABLE),
        (200, INVALID_RESPONSE),
    ] {
        let server = Server::default();
        server.reply(200, page.clone());
        server.reply(status, json!({"error":KEY, "data":[]}));
        assert_eq!(server.custom().await, Err(code));
    }
    for bad in [
        page.clone(),
        json!({"data":[{"id":"second"}],"has_more":true}),
        json!({"data":[],"has_more":true,"last_id":"cursor"}),
        json!({"data":[{"id":"first","name":"new"}]}),
        json!({"data":[{"id":KEY}]}),
        json!({"data":[{"id":"second","name":format!("echo {KEY}")}]}),
        json!({"data":[{"id":" first"}]}),
        json!({"data":[{"id":"corrupt\u{fffd}"}]}),
        json!({"data":[{"id":"second","context_window":65536,"max_output_tokens":131072}]}),
        json!({"data":[{"id":"second","context_window":2_147_483_648_u32}]}),
        json!({"data":[{"id":"second","max_output_tokens":2_147_483_648_u32}]}),
        json!({"data":[{"id":false}]}),
        json!({"data":[{"id":"ok"}],"has_more":"yes"}),
    ] {
        let server = Server::default();
        server.reply(200, page.clone());
        server.reply(200, bad);
        assert_eq!(server.custom().await, Err(INVALID_RESPONSE));
    }
    assert_eq!(Server::default().custom().await, Err(UNAVAILABLE));
}

#[tokio::test]
async fn page_and_item_budgets_include_filtered_and_duplicate_rows() {
    let server = Server::default();
    for i in 0..MAX_PAGES {
        server.reply(
            200,
            json!({"data":[{"id":"same"}], "has_more":true, "last_id":i.to_string()}),
        );
    }
    assert_eq!(server.custom().await, Err(INVALID_RESPONSE));
    assert_eq!(server.requests.lock().unwrap().len(), MAX_PAGES);
    let server = Server::default();
    server.reply(
        200,
        json!({"data":vec![json!({"id":"jev-1.14"}); MAX_MODELS+1]}),
    );
    assert_eq!(server.custom().await, Err(INVALID_RESPONSE));

    let server = Server::default();
    server.reply(
        200,
        json!({"data":vec![json!({"id":"jev-1.14"}); MAX_MODELS],
            "has_more":true,"last_id":"jev-1.14"}),
    );
    server.reply(200, json!({"data":[{"id":"next"}]}));
    assert_eq!(server.custom().await, Err(INVALID_RESPONSE));
    assert_eq!(server.requests.lock().unwrap().len(), 2);
}

#[tokio::test]
async fn aggregate_byte_limit_applies_across_successful_pages() {
    let server = Server::default();
    for (id, more) in [("a", true), ("b", false)] {
        server.reply(
            200,
            json!({"data":[{"id":id}], "has_more":more,
            "last_id":id, "unused":".".repeat(MAX_BYTES / 2)}),
        );
    }
    assert_eq!(server.custom().await, Err(INVALID_RESPONSE));
    assert_eq!(server.requests.lock().unwrap().len(), 2);
}

#[tokio::test(start_paused = true)]
async fn timeout_is_shared_across_pages() {
    struct Slow;
    impl JsonHttpTransport for Slow {
        fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
            Box::pin(async move {
                tokio::time::sleep(Duration::from_millis(TIMEOUT_MS / 2 + 1)).await;
                Ok(JsonHttpResponse {
                    status_code: 200,
                    body_json: json!({"data":[{"id":"one"}],"last_id":"one",
                        "has_more":!request.url.contains('?')})
                    .to_string(),
                    headers: HashMap::new(),
                    timings: None,
                })
            })
        }
    }
    assert_eq!(
        list_models(&Slow, None, ModelApi::OpenAiCompletions, BASE, None).await,
        Err(UNAVAILABLE)
    );
}
