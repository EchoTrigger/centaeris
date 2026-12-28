use super::*;
use std::collections::{hash_map::Entry as MapEntry, HashMap};

use crate::api_model_client::SubagentDispatch;
use centaeris_core::runtime::contracts::ProviderTokenUsageV1;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::time::Instant;

struct Entry {
    dispatch: Dispatch,
    fingerprint: [u8; 32],
    admitted: Instant,
    tokens: u64,
    receipts: Vec<AttemptOutcome>,
}

// The trial limit is per member. A completed attempt replaces its reservation
// in the original window, even when its usage arrives later.
struct Receiver {
    limit: Result<Option<u64>, &'static str>,
    window: Duration,
    entries: Mutex<Vec<Entry>>,
    lose_first_ack: bool,
}

impl Receiver {
    fn new(limit: Result<Option<u64>, &'static str>, window: Duration) -> Self {
        Self {
            limit,
            window,
            entries: Mutex::default(),
            lose_first_ack: false,
        }
    }

    fn occupied(&self, entries: &[Entry], owner: &Owner) -> u64 {
        let now = Instant::now();
        entries
            .iter()
            .filter(|entry| {
                let other = &entry.dispatch.owner;
                other.organization_id == owner.organization_id
                    && other.workspace_id == owner.workspace_id
                    && other.user_id == owner.user_id
                    && now.duration_since(entry.admitted) < self.window
            })
            .map(|entry| entry.tokens)
            .sum()
    }

    async fn reserve(&self, dispatch: &Dispatch, digest: u8) -> Result<(), String> {
        self.admit(dispatch, [digest; 32], None).await
    }

    fn check(&self, member: &Dispatch, attempts: usize, tokens: u64) {
        let entries = self.entries.lock().unwrap();
        assert_eq!(entries.len(), attempts);
        assert_eq!(self.occupied(&entries, &member.owner), tokens);
    }
}

impl AttemptHost for Receiver {
    fn admit<'a>(
        &'a self,
        dispatch: &'a Dispatch,
        fingerprint: [u8; 32],
        _child: Option<&'a SubagentDispatch>,
    ) -> futures::future::BoxFuture<'a, Result<(), String>> {
        Box::pin(async move {
            let mut entries = self.entries.lock().unwrap();
            if let Some(previous) = entries
                .iter()
                .find(|entry| entry.dispatch.id == dispatch.id)
            {
                return Err(
                    if &previous.dispatch == dispatch && previous.fingerprint == fingerprint {
                        "duplicate"
                    } else {
                        "conflict"
                    }
                    .into(),
                );
            }
            if self
                .limit?
                .is_some_and(|limit| self.occupied(&entries, &dispatch.owner) >= limit)
            {
                return Err("limit".into());
            }
            entries.push(Entry {
                dispatch: dispatch.clone(),
                fingerprint,
                admitted: Instant::now(),
                tokens: dispatch.estimated_tokens,
                receipts: Vec::new(),
            });
            Ok(())
        })
    }

    fn record(&self, dispatch: &Dispatch, outcome: &AttemptOutcome) -> Result<(), &'static str> {
        let mut entries = self.entries.lock().unwrap();
        let entry = entries
            .iter_mut()
            .find(|entry| &entry.dispatch == dispatch)
            .ok_or("unbound")?;
        if entry.receipts.contains(outcome) {
            entry.receipts.push(outcome.clone());
            return Ok(());
        }
        if let Some(total) = outcome.usage.total_tokens {
            entry.tokens = total;
        } else if matches!(
            outcome.status,
            AttemptStatus::NotSent | AttemptStatus::UnmeteredRejection
        ) {
            entry.tokens = 0;
        }
        entry.receipts.push(outcome.clone());
        if self.lose_first_ack && entry.receipts.len() == 1 {
            return Err("native_model_log_unavailable");
        }
        Ok(())
    }
}

fn dispatch(id: &str, estimate: u64) -> Dispatch {
    Dispatch {
        id: id.into(),
        owner: Arc::new(Owner {
            organization_id: "org".into(),
            workspace_id: "workspace".into(),
            user_id: "alice".into(),
            agent_run_id: "run".into(),
            model_config_ref: "config".into(),
        }),
        estimated_tokens: estimate,
        has_request_id: true,
    }
}

fn outcome(total_tokens: Option<u64>) -> AttemptOutcome {
    AttemptOutcome {
        status: AttemptStatus::Success,
        error: "",
        usage: ProviderTokenUsageV1 {
            total_tokens,
            ..Default::default()
        },
    }
}

#[tokio::test]
async fn one_crossing_attempt_reserves_once_and_a_lost_ack_replays_only_usage() {
    let host = Arc::new(Receiver {
        lose_first_ack: true,
        ..Receiver::new(Ok(Some(200_000)), Duration::from_secs(5 * 3600))
    });
    let prior = dispatch("prior", 190_000);
    host.reserve(&prior, 1).await.unwrap();
    deliver(host.clone(), prior, outcome(Some(190_000)))
        .await
        .unwrap();
    let first = dispatch("first", 15_000);
    let next = dispatch("next", 15_000);
    host.check(&first, 1, 190_000);

    host.reserve(&first, 2).await.unwrap();
    host.check(&first, 2, 205_000);
    assert_eq!(host.reserve(&first, 2).await.unwrap_err(), "duplicate");
    assert_eq!(host.reserve(&first, 3).await.unwrap_err(), "conflict");
    assert_eq!(host.reserve(&next, 2).await.unwrap_err(), "limit");
    host.check(&first, 2, 205_000);

    deliver(host.clone(), first.clone(), outcome(Some(8_000)))
        .await
        .unwrap();
    host.check(&first, 2, 198_000);
    {
        let entries = host.entries.lock().unwrap();
        let receipts = &entries[1].receipts;
        assert_eq!(receipts.len(), 2);
        for receipt in receipts {
            assert_eq!(receipt.status, AttemptStatus::Success);
            assert_eq!(receipt.error, "");
            assert_eq!(receipt.usage, outcome(Some(8_000)).usage);
        }
    }
    host.reserve(&next, 2).await.unwrap();
    deliver(host.clone(), next, outcome(Some(8_000)))
        .await
        .unwrap();
    host.check(&first, 3, 206_000);
    assert_eq!(
        host.reserve(&dispatch("last", 15_000), 4)
            .await
            .unwrap_err(),
        "limit"
    );
}

#[tokio::test]
async fn uncertain_usage_keeps_the_reservation_and_late_evidence_replaces_it() {
    let host = Receiver::new(Ok(None), Duration::from_secs(45 * 60));
    let attempt = dispatch("uncertain", 15_000);
    host.reserve(&attempt, 1).await.unwrap();
    let mut failure = AttemptOutcome {
        status: AttemptStatus::Error,
        error: "provider_stream_interrupted",
        ..outcome(None)
    };
    failure.usage.output_tokens = Some(2);
    host.record(&attempt, &failure).unwrap();
    host.check(&attempt, 1, 15_000);
    assert_eq!(
        host.entries.lock().unwrap()[0].receipts[0].usage,
        failure.usage
    );
    for (total, used) in [
        (Some(8_000), 8_000),
        (None, 8_000),
        (Some(8_010), 8_010),
        (Some(8_010), 8_010),
        (Some(8_000), 8_010),
    ] {
        failure.usage.total_tokens = total;
        host.record(&attempt, &failure).unwrap();
        host.check(&attempt, 1, used);
    }

    let unsent = dispatch("unsent", 20_000);
    host.reserve(&unsent, 3).await.unwrap();
    host.check(&attempt, 2, 28_010);
    host.record(
        &unsent,
        &AttemptOutcome {
            status: AttemptStatus::NotSent,
            error: "provider_unreachable",
            ..outcome(None)
        },
    )
    .unwrap();
    host.check(&attempt, 2, 8_010);
}

#[tokio::test(start_paused = true)]
async fn missing_policy_differs_from_unavailable_policy_and_windows_are_per_member() {
    let window = Duration::from_secs(30 * 60);
    let first = dispatch("first", 210_000);
    let second = dispatch("second", 15_000);
    let unavailable = Receiver::new(Err("unavailable"), window);
    assert_eq!(
        unavailable.reserve(&first, 1).await.unwrap_err(),
        "unavailable"
    );
    unavailable.check(&first, 0, 0);
    let unlimited = Receiver::new(Ok(None), window);
    unlimited.reserve(&first, 1).await.unwrap();
    unlimited.reserve(&second, 2).await.unwrap();
    unlimited.check(&first, 2, 225_000);

    let limited = Receiver::new(Ok(Some(200_000)), window);
    limited.reserve(&first, 1).await.unwrap();
    let mut other = first.clone();
    Arc::make_mut(&mut other.owner).user_id = "bob".into();
    assert_eq!(limited.reserve(&other, 1).await.unwrap_err(), "conflict");
    assert_eq!(limited.record(&other, &outcome(Some(0))), Err("unbound"));
    other.id = "other".into();
    limited.reserve(&other, 1).await.unwrap();
    limited.record(&other, &outcome(Some(0))).unwrap();
    limited.check(&other, 2, 0);
    limited.check(&first, 2, 210_000);
    assert_eq!(limited.reserve(&second, 2).await.unwrap_err(), "limit");
    tokio::time::advance(window).await;
    limited.record(&first, &outcome(Some(201_000))).unwrap();
    limited.reserve(&second, 2).await.unwrap();
    limited.check(&first, 3, 15_000);
}

// The host-parity fixture uses local storage instead of PostgreSQL.
#[derive(Default)]
pub(in crate::native_model) struct Admitted(Mutex<HashMap<String, [u8; 32]>>);
impl Admitted {
    pub(in crate::native_model) fn insert(
        &self,
        dispatch: &Dispatch,
        fingerprint: [u8; 32],
    ) -> Result<(), String> {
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

#[test]
fn one_grant_allows_only_the_first_submission_of_a_dispatch() {
    let admitted = Admitted::default();
    let first = dispatch("stable", 15_000);
    let claims = std::thread::scope(|scope| {
        let workers = (0..8)
            .map(|_| scope.spawn(|| admitted.insert(&first, [1; 32])))
            .collect::<Vec<_>>();
        workers
            .into_iter()
            .map(|job| job.join().unwrap())
            .collect::<Vec<_>>()
    });
    assert_eq!(claims.iter().filter(|result| result.is_ok()).count(), 1);
    assert_eq!(
        claims
            .iter()
            .filter(|result| result.as_ref().err().map(String::as_str)
                == Some("native_model_dispatch_duplicate"))
            .count(),
        7
    );
    assert_eq!(
        admitted.insert(&first, [2; 32]).unwrap_err(),
        "native_model_dispatch_conflict"
    );
    admitted.insert(&dispatch("new", 15_000), [1; 32]).unwrap();
}

#[test]
fn receipt_and_ordinal_identify_an_attempt_within_the_granted_run() {
    let owner = dispatch("first", 15_000).owner;
    let id = |child: Option<&SubagentDispatch>, ordinal| {
        attempt_id(&owner, child, Some("main"), "receipt", ordinal)
    };
    assert_eq!(id(None, 1), id(None, 1));
    assert_ne!(id(None, 1), id(None, 2));
    let first = SubagentDispatch::new("child-a", "session", "lease");
    let second = SubagentDispatch::new("child-b", "session", "lease");
    assert_ne!(id(Some(&first), 1), id(Some(&second), 1));
    assert_ne!(id(None, 1), id(Some(&first), 1));
    assert_ne!(
        id(None, 1),
        attempt_id(&owner, None, Some("compaction"), "receipt", 1)
    );
}
