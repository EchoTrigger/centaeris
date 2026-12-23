//! Resolve the signed workspace baseline from durable platform facts.
use std::sync::LazyLock;
use std::time::Duration;

use crate::native_run_execution_authority::{
    with_run_authority, NativeQueryError, NativeRunExecutionAuthority,
};

use super::{
    resolved_resolution, SessionWorkspace, SessionWorkspaceApiError, SessionWorkspaceLease,
    SessionWorkspaceResolution, SessionWorkspaceResolveResponse, SESSION_WORKSPACE_RESOLVED_SCHEMA,
};

static AUTHORITY_SQL: LazyLock<String> = LazyLock::new(|| {
    with_run_authority(include_str!(
        "../../../api/app_core/native_session_workspace_resolution.sql"
    ))
});

pub(super) fn resolve(
    authority: Option<&NativeRunExecutionAuthority>,
    lease: &SessionWorkspaceLease,
    frozen: &SessionWorkspace,
) -> Result<Option<SessionWorkspaceResolution>, SessionWorkspaceApiError> {
    let Some(authority) = authority else {
        return Ok(None);
    };
    if !authority.matches_lifecycle_lease(&lease.job_id, &lease.lease_owner) {
        return Err(rejected("session workspace lease binding mismatch"));
    }
    let rows = read_baseline(
        || authority.query(AUTHORITY_SQL.as_str(), &[]),
        std::thread::sleep,
    )?;
    let row = match rows.as_slice() {
        [row] => row,
        // The existing platform resolver owns classifications outside the
        // affirmative native witness, including revocation and cancellation.
        [] => return Ok(None),
        _ => return Err(rejected("native session workspace resolution is ambiguous")),
    };
    let disposition: &str = row
        .try_get(0)
        .map_err(|_| rejected("native session workspace disposition invalid"))?;
    let current: &str = row
        .try_get(1)
        .map_err(|_| rejected("native session workspace descriptor invalid"))?;
    let signed: &str = row
        .try_get(2)
        .map_err(|_| rejected("native session workspace grant invalid"))?;
    resolve_witness(disposition, current, signed, frozen).map(Some)
}

// A Session publication can briefly conflict with FOR SHARE NOWAIT. Each
// attempt reacquires its own connection and checks the full signed authority.
fn read_baseline<T>(
    mut query: impl FnMut() -> Result<T, NativeQueryError>,
    mut pause: impl FnMut(Duration),
) -> Result<T, SessionWorkspaceApiError> {
    let mut delays = [10, 30, 80, 160].into_iter();
    loop {
        match query() {
            Ok(rows) => return Ok(rows),
            Err(NativeQueryError::Contended) => match delays.next() {
                Some(delay) => pause(Duration::from_millis(delay)),
                None => return Err(SessionWorkspaceApiError::Contended),
            },
            Err(NativeQueryError::Unavailable(reason)) => {
                return Err(SessionWorkspaceApiError::Unavailable(reason));
            }
        }
    }
}

fn resolve_witness(
    disposition: &str,
    current: &str,
    signed: &str,
    frozen: &SessionWorkspace,
) -> Result<SessionWorkspaceResolution, SessionWorkspaceApiError> {
    let signed: SessionWorkspace = serde_json::from_str(signed)
        .map_err(|_| rejected("native session workspace grant invalid"))?;
    if &signed != frozen {
        return Err(rejected("session workspace signed baseline mismatch"));
    }
    match disposition {
        "baseline_unknown" => return Err(rejected("session_workspace_baseline_unavailable")),
        "baseline_conflict" => return Err(rejected("session_workspace_baseline_conflict")),
        _ => {}
    }
    let session_workspace = serde_json::from_str(current)
        .map_err(|_| rejected("native session workspace descriptor invalid"))?;
    resolved_resolution(
        &SessionWorkspaceResolveResponse {
            schema: SESSION_WORKSPACE_RESOLVED_SCHEMA.into(),
            disposition: disposition.into(),
            session_workspace,
        },
        frozen,
    )
}

fn rejected(reason: &str) -> SessionWorkspaceApiError {
    SessionWorkspaceApiError::Rejected(reason.into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[ignore = "requires destructive dedicated Postgres test database"]
    fn postgres_workspace_baseline_observes_revocation_after_row_lock() {
        use crate::postgres_store::integration_tests::{reset_store, test_url, TEST_LOCK};
        use crate::postgres_store::PostgresRuntimeStore;

        let _guard = TEST_LOCK.lock().unwrap();
        let url = test_url();
        reset_store(&url);
        let store = PostgresRuntimeStore::new(&url).unwrap();
        let mut publisher = postgres::Client::connect(&url, postgres::NoTls).unwrap();
        publisher
            .batch_execute(
                "CREATE TABLE runtime.baseline_fixture (active boolean NOT NULL);
                 INSERT INTO runtime.baseline_fixture VALUES (true);",
            )
            .unwrap();
        publisher
            .batch_execute("BEGIN; UPDATE runtime.baseline_fixture SET active=false;")
            .unwrap();
        let mut retries = 0;
        let rows = read_baseline(
            || store.with_client_error(|client| {
                client.query("SELECT active FROM runtime.baseline_fixture WHERE active FOR SHARE NOWAIT", &[])
                    .map_err(NativeQueryError::from)
            }),
            |_| {
                retries += 1;
                publisher.batch_execute("COMMIT").unwrap();
            },
        ).unwrap();
        assert_eq!(retries, 1);
        assert!(
            rows.is_empty(),
            "must not reuse an authority revoked by the publisher"
        );
        publisher
            .batch_execute("DROP TABLE runtime.baseline_fixture")
            .unwrap();
    }

    #[test]
    fn workspace_baseline_rechecks_authority_after_contention_only() {
        let mut attempts = [Err(NativeQueryError::Contended), Ok(None::<u8>)].into_iter();
        let mut delays = Vec::new();
        let result = read_baseline(|| attempts.next().unwrap(), |delay| delays.push(delay));
        assert_eq!(result, Ok(None));
        assert_eq!(delays, [Duration::from_millis(10)]);

        delays.clear();
        let result = read_baseline::<()>(|| Err(NativeQueryError::Contended), |d| delays.push(d));
        assert_eq!(result, Err(SessionWorkspaceApiError::Contended));
        assert_eq!(delays, [10, 30, 80, 160].map(Duration::from_millis));

        let result = read_baseline::<()>(
            || Err(NativeQueryError::Unavailable("offline".into())),
            |_| panic!("unrelated failure must not retry"),
        );
        assert_eq!(
            result,
            Err(SessionWorkspaceApiError::Unavailable("offline".into()))
        );
    }

    #[test]
    fn native_workspace_resolution_checks_signed_baseline_and_same_generation_reply() {
        let empty = r#"{"generation":0,"snapshotSha256":"","snapshotSizeBytes":0,"expandedSizeBytes":0,"fileCount":0}"#;
        let next = r#"{"generation":1,"snapshotSha256":"","snapshotSizeBytes":0,"expandedSizeBytes":0,"fileCount":0}"#;
        let frozen = serde_json::from_str(empty).unwrap();

        assert_eq!(
            resolve_witness("empty", empty, empty, &frozen).unwrap(),
            SessionWorkspaceResolution::Empty,
        );
        assert_eq!(
            resolve_witness("advanced", next, empty, &frozen).unwrap(),
            SessionWorkspaceResolution::Advanced,
        );
        assert!(resolve_witness("empty", next, empty, &frozen).is_err());
        assert!(resolve_witness("empty", empty, next, &frozen).is_err());
        assert!(resolve_witness("advanced", empty, empty, &frozen).is_err());
        assert!(resolve_witness("baseline_unknown", empty, empty, &frozen).is_err());
    }
}
