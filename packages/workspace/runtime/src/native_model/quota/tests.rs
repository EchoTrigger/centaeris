//! Called from app_core.test_quota_dispatch against its disposable test database.
use super::super::{
    admission::Owner, AttemptOutcome, AttemptStatus, PostgresRuntimeStore, ProviderTokenUsageV1,
};
use super::*;
use serde::Deserialize;
use std::sync::{Arc, Barrier};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Actor {
    agent_run_id: String,
    workspace_id: String,
    user_id: String,
    model_config_ref: String,
    authorization_ref: String,
    authorization_digest: String,
    lease_owner: String,
    provider_id: String,
    digest: String,
}

fn host(url: &str, actor: Actor) -> (Authority, Arc<Owner>) {
    let owner = Arc::new(Owner {
        organization_id: "fixture".into(),
        agent_run_id: actor.agent_run_id.clone(),
        workspace_id: actor.workspace_id,
        user_id: actor.user_id,
        model_config_ref: actor.model_config_ref,
    });
    let authority = Authority {
        store: Arc::new(PostgresRuntimeStore::new(url).expect("initialize isolated Runtime")),
        agent_run_id: actor.agent_run_id,
        authorization_ref: actor.authorization_ref,
        authorization_digest: actor.authorization_digest,
        lease_owner: actor.lease_owner,
        provider_id: actor.provider_id,
        digest: actor.digest,
    };
    (authority, owner)
}

fn dispatch(owner: &Arc<Owner>, index: usize) -> Dispatch {
    Dispatch {
        id: format!("quota-attempt-{index}"),
        owner: owner.clone(),
        has_request_id: true,
        estimated_tokens: 150_000,
    }
}

#[test]
#[ignore = "requires the isolated migrated Django quota fixture"]
fn django_quota_dispatch() {
    let url = std::env::var("CENTAERIS_QUOTA_TEST_DATABASE").unwrap();
    assert!(url
        .parse::<postgres::Config>()
        .unwrap()
        .get_dbname()
        .unwrap()
        .starts_with("test_"));
    let actors: Vec<Actor> =
        serde_json::from_str(&std::env::var("CENTAERIS_QUOTA_TEST_ACTORS").unwrap()).unwrap();
    if actors.is_empty() {
        PostgresRuntimeStore::new(&url).expect("bootstrap isolated Runtime");
    } else {
        let hosts: Vec<_> = actors.into_iter().map(|actor| host(&url, actor)).collect();
        assert_eq!(hosts.len(), 2);
        burst(&hosts);
    }
    println!("quota-dispatch-ok");
}

fn burst(hosts: &[(Authority, Arc<Owner>)]) {
    let gate = Barrier::new(32);
    let mut accepted = std::thread::scope(|scope| {
        let workers: Vec<_> = (0..32)
            .map(|index| {
                let (auth, owner) = &hosts[index % 2];
                let attempt = dispatch(owner, index);
                let gate = &gate;
                scope.spawn(move || {
                    gate.wait();
                    match auth.reserve(&attempt, [1; 32], None) {
                        Ok(()) => Some((auth, attempt)),
                        Err(reason) if reason == "model_quota_exhausted" => None,
                        Err(other) => panic!("unexpected decision: {other}"),
                    }
                })
            })
            .collect();
        workers
            .into_iter()
            .filter_map(|worker| worker.join().unwrap())
            .collect::<Vec<_>>()
    });
    // Six holds take 900,000 tokens. Only the seventh may cross 1,000,000.
    assert_eq!(accepted.len(), 7);
    let (auth, attempt) = accepted.pop().unwrap();
    assert_eq!(
        auth.reserve(&attempt, [1; 32], None).unwrap_err(),
        "native_model_dispatch_duplicate"
    );
    assert_eq!(
        auth.reserve(&attempt, [2; 32], None).unwrap_err(),
        "native_model_dispatch_conflict"
    );
    let (other, owner) = &hosts[usize::from(hosts[0].0.agent_run_id == auth.agent_run_id)];
    assert_eq!(
        auth.reserve(&dispatch(owner, 45), [1; 32], None)
            .unwrap_err(),
        "native_model_authority_denied"
    );
    // An explicit zero replaces the estimate. Replaying it cannot release
    // any of the other six holds.
    let db = &auth.store;
    let mut receipt = AttemptOutcome {
        status: AttemptStatus::Success,
        error: "",
        usage: ProviderTokenUsageV1 {
            input_tokens: Some(0),
            output_tokens: Some(0),
            total_tokens: Some(0),
            ..Default::default()
        },
    };
    auth.settle(&attempt, &receipt).unwrap();
    auth.settle(&attempt, &receipt).unwrap();
    receipt.usage.total_tokens = Some(1);
    assert_eq!(
        auth.settle(&attempt, &receipt),
        Err(super::super::admission::RECEIPT_CONFLICT)
    );

    // A confirmed non-send releases only its own hold.
    let next = dispatch(owner, 32);
    other.reserve(&next, [3; 32], None).unwrap();
    let last = dispatch(owner, 33);
    assert_eq!(
        other.reserve(&last, [4; 32], None).unwrap_err(),
        "model_quota_exhausted"
    );
    let mut failed = AttemptOutcome {
        status: AttemptStatus::NotSent,
        error: "provider_timeout",
        usage: Default::default(),
    };
    other.settle(&next, &failed).unwrap();
    other.reserve(&last, [4; 32], None).unwrap();
    // An interrupted stream without usage must retain its estimate, even on
    // another pool. Late evidence replaces that estimate exactly once.
    failed.status = AttemptStatus::Error;
    other.settle(&last, &failed).unwrap();
    let probe = dispatch(&attempt.owner, 34);
    assert_eq!(
        auth.reserve(&probe, [5; 32], None).unwrap_err(),
        "model_quota_exhausted"
    );
    failed.usage.input_tokens = Some(10_000);
    failed.usage.output_tokens = Some(0);
    failed.usage.total_tokens = Some(10_000);
    other.settle(&last, &failed).unwrap();
    db.with_client(|c| {
        c.execute(
            r#"UPDATE public.app_core_modelrunlog SET error='' WHERE id=$1"#,
            &[&last.id],
        )
        .map_err(|e| e.to_string())
    })
    .unwrap();
    other.settle(&last, &failed).unwrap();
    let preserved = db
        .with_client(|c| {
            c.query_one(
                r#"SELECT "totalTokens"=10000 AND error=''
                   FROM public.app_core_modelrunlog WHERE id=$1"#,
                &[&last.id],
            )
            .map(|r| r.get::<_, bool>(0))
            .map_err(|e| e.to_string())
        })
        .unwrap();
    assert!(preserved);
    // A definite unmetered rate limit must not block the other member.
    auth.reserve(&probe, [5; 32], None).unwrap();
    let retry = dispatch(owner, 35);
    assert_eq!(
        other.reserve(&retry, [6; 32], None).unwrap_err(),
        "model_quota_exhausted"
    );
    let rejected = AttemptOutcome {
        status: AttemptStatus::UnmeteredRejection,
        error: "provider_rate_limited",
        usage: Default::default(),
    };
    auth.settle(&probe, &rejected).unwrap();
    auth.settle(&probe, &rejected).unwrap();
    other.reserve(&retry, [6; 32], None).unwrap();

    // Input and output alone do not replace a missing total. Summing them
    // here would leave 962,000 tokens occupied and admit another attempt.
    receipt.usage = ProviderTokenUsageV1 {
        input_tokens: Some(50_000),
        output_tokens: Some(2_000),
        prompt_cache_hit_tokens: Some(10_000),
        prompt_cache_miss_tokens: Some(40_000),
        ..Default::default()
    };
    other.settle(&retry, &receipt).unwrap();
    assert_eq!(
        auth.reserve(&dispatch(&attempt.owner, 36), [7; 32], None)
            .unwrap_err(),
        "model_quota_exhausted"
    );
    let partial = receipt.clone();
    receipt.usage.total_tokens = Some(52_000);
    receipt.usage.prompt_cache_miss_tokens = Some(39_999);
    assert_eq!(
        other.settle(&retry, &receipt),
        Err(super::super::admission::RECEIPT_CONFLICT)
    );
    receipt.usage.prompt_cache_miss_tokens = Some(40_000);
    receipt.usage.cache_creation_input_tokens = Some(0);
    other.settle(&retry, &receipt).unwrap();
    other.settle(&retry, &receipt).unwrap();
    assert_eq!(
        other.settle(&retry, &partial),
        Err(super::super::admission::RECEIPT_CONFLICT)
    );
}
