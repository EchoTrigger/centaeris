//! Exercise the CLI main-chat assembly without touching the invoking user's profile.

#[path = "../../../../model-client/tests/support/host_parity.rs"]
mod host_parity;

use std::{env, process::Command, sync::Arc};

use centaeris_core::model::ModelSessionConfigStore;
use serde_json::json;

use super::{main_model_client, ProcessProfile};
use crate::{
    runtime_config, runtime_rpc_transport::RuntimeServerClientHub,
    subagent_scheduler::queue_tests::Profile, user_data_layout,
};
use host_parity::{Case, Scenario};

const KEY: &str = "synthetic-cli-parity-key";
const SESSION: &str = "probe-session";
const CHILD: &str = "CENTAERIS_TEST_CLI_MODEL_PARITY";

#[test]
fn main_client_preserves_provider_results() {
    if let Ok(mode) = env::var(CHILD) {
        assert!(matches!(mode.as_str(), "default" | "single_response"));
        let profile = ProcessProfile::from_env().unwrap();
        assert_eq!(profile.is_single(), mode == "single_response");
        for sample in host_parity::cases() {
            let isolated = Profile::new();
            assert_eq!(user_data_layout::profile_root(), isolated.root);
            assert!(user_data_layout::user_config_file_path().starts_with(&isolated.root));
            assert!(user_data_layout::runtime_secret_file_path().starts_with(&isolated.root));
            user_data_layout::ensure_user_data_layout().unwrap();
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap()
                .block_on(check_main_client(sample, profile));
        }
        println!("CLI model parity passed for {mode}");
        return;
    }

    // Profile sets process-wide paths. Only the selected test runs in each child.
    for mode in ["default", "single_response"] {
        let temp = tempfile::tempdir().unwrap();
        let mut child = Command::new(env::current_exe().unwrap());
        child
            .args([
                "--exact",
                "agent_runtime::host_parity_tests::main_client_preserves_provider_results",
                "--nocapture",
                "--test-threads=1",
            ])
            .current_dir(temp.path())
            .env_clear()
            .env(CHILD, mode)
            .env("NO_PROXY", "127.0.0.1,localhost,::1");
        for name in ["HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR"] {
            child.env(name, temp.path());
        }
        for name in ["PATH", "SYSTEMROOT", "WINDIR"] {
            if let Some(value) = env::var_os(name) {
                child.env(name, value);
            }
        }
        if mode == "single_response" {
            child.env("CENTAERIS_PROCESS_PROFILE", mode);
        }
        let output = child.output().unwrap();
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !stdout.contains(KEY) && !stderr.contains(KEY),
            "CLI logged the provider credential"
        );
        assert!(
            output.status.success()
                && stdout.contains(&format!("CLI model parity passed for {mode}")),
            "{mode}: {stdout}\n{stderr}"
        );
    }
}

async fn check_main_client(sample: (&'static str, bool, Scenario), profile: ProcessProfile) {
    const PROVIDER: &str = "custom.probe";
    let case = Case::start(sample, KEY).await;
    let api = case.api;
    let set = |payload| runtime_config::set(serde_json::from_value(payload).unwrap()).unwrap();
    set(json!({
        "customModelProviders": [{
            "providerId": PROVIDER,
            "name": "Loopback fixture",
            "baseUrl": case.base,
            "api": api,
            "models": [{
                "model": "fixture-model",
                "contextTokens": "32k",
                "maxOutputTokens": "4k",
                "supportsVision": true
            }]
        }]
    }));
    set(json!({"modelProviderId": PROVIDER, "modelApiKey": KEY}));
    let config = set(json!({
        "modelProviderId": PROVIDER, "model": "fixture-model", "modelThinkingMode": "high"
    }));
    let hub = Arc::new(RuntimeServerClientHub::default());
    let (writer, _receiver) = hub.connect().unwrap().unwrap();
    let cancellation_probe = || Ok(None);
    let (client, store) =
        main_model_client(&writer, &config, SESSION, profile, &cancellation_probe).unwrap();
    let session = store.get_session_config(SESSION).unwrap().unwrap();
    assert_eq!(session.api_base.as_deref(), Some(case.base.as_str()));
    if let ProcessProfile::SingleResponse { timeout_ms } = profile {
        assert_eq!(session.timeout_ms, timeout_ms.get());
        assert_eq!(session.max_retries, 0);
    }
    case.check(&client, session, &store).await;
}
